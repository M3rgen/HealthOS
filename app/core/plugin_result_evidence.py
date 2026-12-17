"""Evidence the host issued to one Umay read-tool call, for the result check at the Umay boundary.

The plugin API is frozen: a read tool receives plain evidence ids (``raw.garmin.<id>.<stored body
SHA-256>`` and the other member forms), plain set digests and plain sleep session ids
(``s.<hex>``). Each of these ends in, or is, a 64-hex value a recipient could test guesses
against. Before a tool result goes to Umay, ``PluginTools.dispatch`` asks whether the serialized
result holds any of those 64-hex values, in any letter case and anywhere inside a longer string.

What this cannot see: a value the plugin transformed (hashed, re-encoded, split, truncated) and a
value it obtained outside this call (stored earlier from a job or a metric run). Those are trusted
plugin behaviour, as the documents say; a stronger guarantee would need reviewed output schemas.

The rule and its fixed refusal live here, in the plugin contract layer, so the host's Umay
dispatch and the plugin test kit (``healthos_plugin_testkit.host.PluginHost.read_tool``) apply the
same check: for the same issued evidence and an otherwise valid plain-JSON result within the
64 KiB budget, both return the same refusal. That is the only parity claimed here; the installed
worker's result codec has checks the kit does not run (for example on dictionary subclasses).
"""

import re
from collections.abc import Iterable

from .plugin_evidence_codec import Evidence
from .plugin_health_contract import CoverageRead, HealthResponse, Sleep

_HEX_RUN = re.compile(r"[0-9a-f]{64,}")
_CORE = 64

# Round 3, B1: a read tool's result that holds evidence the host issued to that same call (a plain
# member id or its stored-body digest, a set digest, a sleep session id; in any letter case, also
# inside a longer string) is refused, never sent. Shaped like the selection refusal
# ``evidence_form_unsupported`` (codex_health): a fixed code and a fixed bilingual text, no value.
PLUGIN_RESULT_EVIDENCE = "plugin_result_evidence_refused"
PLUGIN_RESULT_EVIDENCE_REFUSAL = {
    "code": PLUGIN_RESULT_EVIDENCE,
    "reason_codes": [PLUGIN_RESULT_EVIDENCE],
    "error": (
        "Eklenti aracının sonucu, bu çağrıda okuduğu arşiv kanıtını (kayıt kimliği, özet ya da "
        "uyku oturumu kimliği) olduğu gibi içeriyordu; sonuç gönderilmedi. The plugin tool's "
        "result held archive evidence it read in this call (a record id, digest or sleep "
        "session id) as issued; the result was not sent."
    ),
}


class IssuedEvidence:
    """The 64-hex cores of every member, set digest and session id one call received."""

    def __init__(self) -> None:
        self._cores: set[str] = set()

    def __bool__(self) -> bool:
        return bool(self._cores)

    def add(self, response: HealthResponse) -> None:
        if isinstance(response, CoverageRead):
            self._evidence(response.evidence)
            return
        for row in response.rows:
            self._evidence(row.evidence)
            if isinstance(row, Sleep):
                self._value(row.session_id)

    def _evidence(self, evidence: Evidence) -> None:
        self._value(evidence.digest)
        for member in evidence.ids:
            self._value(member)

    def _value(self, value: str) -> None:
        for run in _HEX_RUN.findall(value.lower()):
            self._cores.update(_windows(run))

    def found_in(self, text: str) -> bool:
        """Whether ``text`` holds any issued core, also inside a longer hex run or upper-cased."""
        if not self._cores:
            return False
        return any(
            core in self._cores for run in _HEX_RUN.findall(text.lower()) for core in _windows(run)
        )


def _windows(run: str) -> Iterable[str]:
    return (run[start : start + _CORE] for start in range(len(run) - _CORE + 1))


def holds_issued_evidence(issued: IssuedEvidence | None, output: bytes) -> bool:
    """Whether a read tool's serialized (ASCII JSON) result echoes evidence issued to its call.

    Asked only of a result that is otherwise valid and within its output budget."""
    return issued is not None and issued.found_in(output.decode("ascii"))


def evidence_refusal() -> dict:
    """A fresh copy of the fixed, value-free refusal that replaces such a result: its
    ``reason_codes`` list is new too, so a caller that changes one reply cannot change the next."""
    return PLUGIN_RESULT_EVIDENCE_REFUSAL | {"reason_codes": [PLUGIN_RESULT_EVIDENCE]}


def issued_evidence(context: object) -> IssuedEvidence | None:
    """The tracker of a read-tool context's health port; ``None`` where the call reads no health."""
    issued = getattr(getattr(context, "health", None), "issued", None)
    return issued if isinstance(issued, IssuedEvidence) else None
