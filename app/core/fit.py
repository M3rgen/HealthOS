"""Namespaced file-import records; never part of Google's fetched type registry.

``garmin-fit-*`` names are a stable internal namespace, not a manufacturer label;
the dataSource and provider/source code identify Garmin or another FIT manufacturer.
"""

from app.core.records import RecordType

FIT_FILE = RecordType("garmin-fit-file")
FIT_EXERCISE = RecordType("garmin-fit-exercise")
FIT_HEART_RATE = RecordType("garmin-fit-heart-rate")
FIT_NORMALIZED = {FIT_EXERCISE.name: "exercise", FIT_HEART_RATE.name: "heart-rate"}
FIT_SOURCE = "garmin-fit"
FIT_RECORD_PREFIX = "fit:"
# Where a parsed FIT record names its device: an unkeyed hash of manufacturer, product and serial.
FIT_DEVICE_NAME = ("dataSource", "application", "packageName")
RESERVED_TYPE_MESSAGE = (
    "EXTRA_DATA_TYPES: {name} is reserved for FIT file imports (the garmin-fit namespace); "
    "a configured data type cannot use it"
)


def fit_reserved(name: str) -> bool:
    """Whether a data type name lies in the FIT path's namespace (``garmin-fit`` and every
    ``garmin-fit-*`` name): FIT import owns those raw types, and their records are FIT
    evidence, never ordinary records of a configured type. The single list of such names."""
    return name == FIT_SOURCE or name.startswith(FIT_SOURCE + "-")


def reserved_extras(names: list[str]) -> list[str]:
    """The configured extra data type names the FIT path reserves, in order."""
    return [name for name in names if fit_reserved(name)]


# dataSource.platform of a parsed FIT record (app/services/providers/fit_records.py:_source).
_FIT_PLATFORMS = frozenset({"FIT", "GARMIN"})
_HEX = frozenset("0123456789abcdef")


def fit_body_shaped(name: str, body: object) -> bool:
    """Whether a raw body stored under the FIT-reserved ``name`` has the shape FIT import writes.

    ``garmin-fit-file``: ``{"garminFitFile": {"sha256": <64 hex>, "encoding": "base64",
    "body": <text>, ...}, ...}``. ``garmin-fit-exercise`` and ``garmin-fit-heart-rate``: a
    ``dataSource`` whose platform is ``FIT`` or ``GARMIN`` and, under the type's JSON key, the
    fields the writer always emits (fit_records.parse_fit): an ``interval`` object and an
    ``exerciseType`` text, or a ``sampleTime`` object and a numeric ``beatsPerMinute``. FIT import
    writes no other name of the namespace, so any other is never shaped. Shape only: whether the
    file's bytes match its digest is the FIT evidence checks' question.
    """
    if not isinstance(body, dict):
        return False
    if name == FIT_FILE.name:
        file = body.get(FIT_FILE.json_key)
        if not isinstance(file, dict):
            return False
        digest = file.get("sha256")
        return (
            isinstance(digest, str)
            and len(digest) == 64
            and set(digest) <= _HEX
            and file.get("encoding") == "base64"
            and isinstance(file.get("body"), str)
        )
    if name in FIT_NORMALIZED:
        source = body.get("dataSource")
        platform = source.get("platform") if isinstance(source, dict) else None
        record = body.get(RecordType(name).json_key)
        return (
            isinstance(platform, str)
            and platform in _FIT_PLATFORMS
            and isinstance(record, dict)
            and _fit_record_shaped(name, record)
        )
    return False


def _fit_record_shaped(name: str, record: dict) -> bool:
    if name == FIT_EXERCISE.name:
        return isinstance(record.get("interval"), dict) and isinstance(
            record.get("exerciseType"), str
        )
    beats = record.get("beatsPerMinute")
    return (
        isinstance(record.get("sampleTime"), dict)
        and isinstance(beats, int | float)
        and not isinstance(beats, bool)
    )


MAX_FIT_BYTES = 8 * 1024 * 1024
MAX_FIT_MESSAGES = 100_000
MAX_FIT_RECORDS = 50_000
