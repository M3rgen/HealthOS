"""Count recognised position fields without loading or rewriting archived payloads."""

import json
import re

from .encode import ByteSource, JsonText

PAYLOAD_FIELDS = {
    "apple_payloads": ("body",),
    "apple_raw_records": ("body",),
    "garmin_api_responses": ("body",),
    "garmin_raw_records": ("body",),
    "plugin_payloads": ("body",),
    "plugin_projection_outputs": ("extra_fields",),
    "plugin_records": ("body",),
    "raw_api_responses": ("body", "request_body"),
    "raw_health_data": ("raw_json",),
    "raw_health_data_versions": ("raw_json",),
    "webhook_events": ("raw_json", "raw_body"),
    "webhook_notifications": ("raw_json",),
}
_COORDINATES = frozenset(
    {
        "latitude",
        "longitude",
        "lat",
        "lon",
        "lng",
        "startLatitude",
        "startLongitude",
        "endLatitude",
        "endLongitude",
        "latitudeInDegree",
        "longitudeInDegree",
    }
)
_PLACES = frozenset({"location", "locationName", "place", "placeName", "weatherStation"})
_MAX_KEY = 6 * max(map(len, _COORDINATES | _PLACES | {"coordinates"}))
_SPECIAL = re.compile(rb'\\[\s\S]|"')
_NONSPACE = re.compile(rb"[^ \t\r\n]")
_NUMBER_START = b"-0123456789"


def _key(token: bytes) -> str:
    if len(token) <= _MAX_KEY:
        try:
            return json.loads(b'"' + token + b'"')
        except (ValueError, UnicodeError):
            pass
    return ""


class _PositionScan:
    def __init__(self) -> None:
        self.started = False
        self.rejected = False
        self.quoted = False
        self.token = b""
        self.pending = b""
        self.field = ""
        self.value = ""
        self.place = False

    def _take(self, data: bytes, start: int, stop: int) -> None:
        self.token += data[start : min(stop, start + _MAX_KEY + 1 - len(self.token))]

    def _in_string(self, data: bytes, start: int) -> tuple[int, bool]:
        special = _SPECIAL.search(data, start)
        if special is None:
            stop = len(data) - int(data.endswith(b"\\"))
            self._take(data, start, stop)
            self.pending = data[stop:]
            return len(data), False
        if special[0] != b'"':
            self._take(data, start, special.end())
            return special.end(), False
        self._take(data, start, special.start())
        self.quoted = False
        if self.place:
            self.place = False
            self.field = ""
            return special.end(), bool(self.token.strip())
        self.field = _key(self.token)
        return special.end(), False

    def _outside_string(self, data: bytes, start: int) -> tuple[int, bool]:
        next_token = _NONSPACE.search(data, start)
        if next_token is None:
            return len(data), False
        pos = next_token.start()
        marker = data[pos]
        if not self.started:
            if marker not in b"{[":
                self.rejected = True
                return len(data), False
            self.started = True
        if marker == ord(":"):
            self.value, self.field = self.field, ""
            return pos + 1, False
        if self.value == "coordinates" and marker == ord("["):
            return pos + 1, False
        matched = marker in _NUMBER_START and (
            self.value in _COORDINATES or self.value == "coordinates"
        )
        self.place = self.value in _PLACES and marker == ord('"')
        self.value = ""
        quote = data.find(b'"', pos)
        if quote < 0:
            self.field = ""
            return len(data), matched
        self.quoted = True
        self.token = b""
        return quote + 1, matched

    def feed(self, chunk: bytes) -> bool:
        data, self.pending = self.pending + chunk, b""
        pos = 0
        while pos < len(data) and not self.rejected:
            if self.quoted:
                pos, found = self._in_string(data, pos)
            else:
                pos, found = self._outside_string(data, pos)
            if found:
                return True
        return False


async def has_position(value: object) -> bool:
    scan = _PositionScan()
    if isinstance(value, JsonText):
        return scan.feed(value.data)
    if isinstance(value, ByteSource):
        async for chunk in value.chunks():
            if scan.feed(chunk):
                return True
            if scan.rejected:
                return False
    return False
