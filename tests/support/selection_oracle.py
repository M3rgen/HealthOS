"""An independent expected side for Umay's keyed selection evidence (P07/P08, review N5).

It shares no code with ``app/services/umay/selection_witness.py``: tags come from
``support.archive_evidence`` (an HMAC computed here from the test's own key derivation and the
documented message), and replies are walked by the documented field names. A test whose
expected side uses this oracle goes red if the production mapping were the identity, or if it
left a documented field unmapped."""

import re

from support.archive_evidence import protected_witness, selection_tag

_DIRECT = re.compile(r"raw\.(garmin|apple)\.([0-9]+)\.([0-9a-f]{64})")
_SET = re.compile(r"evidence\.([0-9a-f]{64})")
_MEMBER_LISTS = {"ids", "evidence_members", "x_records", "y_records"}
_RECORDS = {"record", "evidence_id"}
_DIGESTS = {"digest", "evidence_digest", "x_evidence_digest", "y_evidence_digest"}
_SESSIONS = {"session_id", "main_session_id"}


class KeyedOracle:
    def __init__(self, settings):
        self.settings = settings

    def record(self, value):
        if not isinstance(value, str):
            return value
        if match := _SET.fullmatch(value):
            return "evidence." + selection_tag("set", match[1], settings=self.settings)
        if match := _DIRECT.fullmatch(value):
            provider, identifier, digest = match.groups()
            return protected_witness(
                provider, "direct", int(identifier), digest, settings=self.settings
            )
        return value

    def members(self, values):
        return [self.record(value) for value in values]

    def digest(self, value):
        return None if value is None else selection_tag("set", value, settings=self.settings)

    def session(self, value):
        if value is None:
            return None
        return "s." + selection_tag("session", value.removeprefix("s."), settings=self.settings)

    def keyed(self, value):
        """Any plain structure, mapped by field name the way the documents describe."""
        if isinstance(value, list):
            return [self.keyed(item) for item in value]
        if not isinstance(value, dict):
            return value
        mapped = {}
        for key, item in value.items():
            if key in _MEMBER_LISTS and isinstance(item, list):
                mapped[key] = self.members(item)
            elif key in _RECORDS:
                mapped[key] = self.record(item)
            elif key in _DIGESTS and isinstance(item, str):
                mapped[key] = self.digest(item)
            elif key in _SESSIONS:
                mapped[key] = self.session(item)
            else:
                mapped[key] = self.keyed(item)
        return mapped

    # The names the pinned tests call.
    evidence = keyed

    def choice(self, local):
        if local is None:
            return None
        return "sleep." + selection_tag("sleep-choice", local[6:], settings=self.settings)[:32]

    @staticmethod
    def input_size(size):
        if size is None:
            return None
        buckets, remainder = divmod(size, 65_536)
        return (buckets + bool(remainder)) * 65_536

    def daily_disclosures(self, result):
        """Project only the new fields of an otherwise already mapped result."""
        result = dict(result)
        if "input_bytes" in result:
            result["input_bytes"] = self.input_size(result["input_bytes"])
        if result.get("sleep") is not None:
            result["sleep"] = self._sleep_choices(result["sleep"], "key")
        return result

    def derived_day(self, item):
        mapped = self.keyed(item)
        if mapped.get("result") is not None:
            mapped["result"] = self.daily_disclosures(mapped["result"])
        return mapped

    def selected_sleep(self, reply):
        mapped = self.keyed(reply)
        if "summaries" in mapped:
            mapped["summaries"] = [
                self.selected_sleep_disclosures(row) for row in mapped["summaries"]
            ]
        return mapped

    def selected_sleep_disclosures(self, row):
        return self._sleep_choices(row, "session_key") if row["kind"] == "selected_sleep" else row

    def _sleep_choices(self, value, interval_field):
        mapped = dict(value)
        if "main_session_key" in mapped:
            mapped["main_session_key"] = self.choice(mapped["main_session_key"])
        if "sessions" in mapped:
            mapped["sessions"] = [
                row | {interval_field: self.choice(row[interval_field])}
                if interval_field in row
                else row
                for row in mapped["sessions"]
            ]
        return mapped

    def daily_selection(self, cells):
        return self.keyed(cells)
