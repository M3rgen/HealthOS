"""What a recipient of Umay replies can compute, for the P07/P08 keyed-selection tests.

Everything here sees only what a reply carries plus public code (the recipient knows the
code). All values are invented. ``plain_*`` helpers rebuild the stored, unkeyed form a guess
would produce; a search succeeds only if one of them equals a delivered value."""

import hashlib
import re
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field

from app.apple.records import body_digest
from app.core.config import Settings
from app.core.normalization import payload_hash
from app.core.plugin_evidence_codec import evidence_for
from app.core.plugin_health_contract import Selection
from app.services.dashboard_views.selected_read import traced_session_id
from app.services.umay.codex_health import read_health

INVENTED_PK = 987_654_321
ACCOUNT_MEMBER = "userProfilePK"
HEX64 = re.compile(r"[0-9a-f]{64}")
DIRECT = re.compile(r"raw\.(garmin|apple)\.([1-9][0-9]*)\.([0-9a-f]{64})")


def keyed_settings(marker: bytes = b"synthetic p07p08 evidence", **values) -> Settings:
    """Token-keyed settings; the token is derived at run time from an invented marker."""
    material = hashlib.sha256(marker).hexdigest()
    options = {"healthos_sources": "google,garmin,apple"} | values
    return Settings(_env_file=None, app_env="test", app_ui_token=material, **options)


def strings(value, path: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from strings(item, f"{path}.{key}")
    elif isinstance(value, list):
        for item in value:
            yield from strings(item, f"{path}[]")
    elif isinstance(value, str):
        yield path, value


def delivered(reply: dict, *suffixes: str) -> set[str]:
    """Every delivered string (or only those at paths ending in one of ``suffixes``), with the
    64-hex tail of each member-shaped string and each ``s.`` session id added on its own."""
    found = set()
    for path, text in strings(reply):
        if suffixes and not path.endswith(suffixes):
            continue
        found.add(text)
        if (match := DIRECT.fullmatch(text)) is not None:
            found.add(match[3])
        if text.startswith("s.") and HEX64.fullmatch(text[2:]):
            found.add(text[2:])
    return found


def direct_ids(reply: dict, provider: str = "garmin") -> set[int]:
    return {
        int(match[2])
        for _, text in strings(reply)
        if (match := DIRECT.fullmatch(text)) is not None and match[1] == provider
    }


async def archive_bodies(
    sessions, settings: Settings, provider: str, first: str, last: str, data_type=None
) -> dict[int, dict]:
    """The filtered bodies the archive pages deliver, by integer raw id."""
    request = {
        "action": "records",
        "archive_protocol": "bounded/1",
        "start_date": first,
        "end_date": last,
        "provider": provider,
        "limit": 200,
    } | ({"data_type": data_type} if data_type else {})
    page = await read_health(sessions, request, settings=settings)
    assert "records" in page, page
    bodies = {}
    for record in page["records"]:
        _, _, identifier, _ = record["evidence_id"].split(".")
        bodies[int(identifier)] = record["payload"]
    return bodies


@dataclass
class Guess:
    """The plain stored forms one guessed hidden value implies for every known raw record."""

    provider: str
    bodies: dict[int, dict]
    restore: Callable[[dict, object], dict]
    digest: Callable[[object], str] = payload_hash
    members: dict[int, str] = field(default_factory=dict)

    def apply(self, candidate) -> "Guess":
        self.members = {
            identifier: f"raw.{self.provider}.{identifier}."
            + self.digest(self.restore(body, candidate))
            for identifier, body in self.bodies.items()
        }
        return self

    def plain(self, text: str) -> str:
        match = DIRECT.fullmatch(text)
        if match is None or match[1] != self.provider:
            return text
        return self.members.get(int(match[2]), text)


def garmin_guess(bodies: dict[int, dict]) -> Guess:
    return Guess("garmin", bodies, lambda body, value: body | {ACCOUNT_MEMBER: value})


def apple_guess(bodies: dict[int, dict]) -> Guess:
    """Puts a guessed path back into each FileReference the archive page stripped."""

    def restore(body: dict, value) -> dict:
        children = [
            child | {"path": value} if child.get("tag") == "FileReference" else child
            for child in body.get("children", [])
        ]
        return body | {"children": children}

    return Guess("apple", bodies, restore, body_digest)


@dataclass(frozen=True)
class Search:
    found: object
    tried: int
    seconds: float


def search(candidates: Iterable, test: Callable[[object], bool]) -> Search:
    start, tried = time.perf_counter(), 0
    for candidate in candidates:
        tried += 1
        if test(candidate):
            return Search(candidate, tried, time.perf_counter() - start)
    return Search(None, tried, time.perf_counter() - start)


def around(value: int, radius: int) -> range:
    return range(value - radius, value + radius + 1)


def plain_groups(guess: Guess, groups: Iterable[Iterable[str]]) -> set[str]:
    """Set digests of the delivered member groups, rebuilt with the guessed plain members."""
    digests = set()
    for group in groups:
        members = [guess.plain(text) for text in group]
        if members:
            digests.add(evidence_for(members).digest)
    return digests


def plain_session(guess: Guess, interval: dict, ids: list[str], selected=None) -> str:
    chosen = selected or interval.get("selected") or interval
    digest = evidence_for(guess.plain(text) for text in ids).digest
    return traced_session_id(
        Selection(chosen["source"], chosen["provider"]),
        interval["start"],
        interval["end"],
        digest,
        interval["method_version"],
    )


def plainify(guess: Guess, value):
    """The reply as the server held it before egress, if the guess were right."""
    if isinstance(value, list):
        return [plainify(guess, item) for item in value]
    if isinstance(value, str):
        return guess.plain(value)
    if not isinstance(value, dict):
        return value
    result = {key: plainify(guess, item) for key, item in value.items()}
    if isinstance(result.get("ids"), list) and "digest" in result:
        if result.get("count") == len(result["ids"]):
            result["digest"] = evidence_for(result["ids"]).digest
    if isinstance(result.get("evidence"), list) and "evidence_digest" in result:
        # A baseline's digest covers its own day's records; its list also holds comparison days.
        own = [row["record"] for row in result["evidence"] if row.get("date") == result.get("date")]
        if own:
            result["evidence_digest"] = evidence_for(own).digest
    return result


def evidence_groups(reply: dict) -> list[list[str]]:
    """Every delivered member list that a digest in the same reply could cover."""
    groups: list[list[str]] = []

    def walk(value):
        if isinstance(value, dict):
            if isinstance(value.get("ids"), list):
                groups.append(value["ids"])
            for key in ("x_records", "y_records", "evidence_members"):
                if isinstance(value.get(key), list):
                    groups.append(value[key])
            if isinstance(value.get("evidence"), list):
                groups.append([row["record"] for row in value["evidence"] if "record" in row])
            for key in ("record", "evidence_id"):
                if isinstance(value.get(key), str):
                    groups.append([value[key]])
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(reply)
    return groups
