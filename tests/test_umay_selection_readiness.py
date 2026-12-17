"""``healthos umay-readiness`` checks exactly the record types a reply can send
(equality, not inclusion).

Two sides, both taken from the readers' own code: the raw types a selection or interpretation
read loads (``_input_kinds`` over every action, data type, metric and basis, plus the derived
day's kinds), and the types a reader makes into a ``record`` (the derived day's summaries, steps
and sleep; the measurement catalogues; ``exercise`` in sessions; intraday's kinds). A type loaded
but never made into a record (``muscle``: no measurement catalogue holds it) is named here."""

from itertools import product
from types import SimpleNamespace

from app.services.interpretation.archive_query import ArchiveQuery
from app.services.interpretation.canonical_daily import DAILY_FIELDS
from app.services.interpretation.health_interpretation import (
    _accepted_data_types,
    _input_kinds,
)
from app.services.interpretation.interpretation_measures import PHYSIOLOGY, QUANTITIES
from app.services.interpretation.interpretation_series import DAILY_KINDS
from app.services.interpretation.interpretation_types import ACTIONS
from app.services.umay.selection_readiness import RECORD_DATA_TYPES

WINDOW = {"start_date": "2026-09-01", "end_date": "2026-09-02", "timezone": "UTC"}
LOADED_NEVER_A_RECORD = {"muscle": "no measurement catalogue (PHYSIOLOGY, QUANTITIES) holds it"}


def queries():
    for action in sorted(ACTIONS):
        types = [None, *sorted(_accepted_data_types(SimpleNamespace(action=action)))]
        metrics = [None, *sorted(DAILY_KINDS)]
        for data_type, metric, basis in product(types, metrics, (None, "selected", "streams")):
            arguments = {"action": action, **WINDOW}
            if data_type is not None:
                arguments["data_type"] = data_type
            if metric is not None:
                arguments["metric"] = metric
            if basis is not None:
                arguments["basis"] = basis
            try:
                yield ArchiveQuery.model_validate(arguments)
            except ValueError:
                continue


def loaded_types() -> set[str]:
    loaded = set(DAILY_FIELDS) | {"steps", "sleep"}  # the derived daily day (canonical_daily)
    for query in queries():
        loaded |= _input_kinds(query)
    return loaded


def test_readiness_types_equal_the_types_a_reader_makes_into_a_record():
    emitting = (
        set(DAILY_FIELDS)
        | {"steps", "sleep"}  # canonical_daily._intervals
        | set(PHYSIOLOGY)
        | set(QUANTITIES)  # interpretation_measures catalogues
        | {"exercise"}  # interpretation_sessions._session_rows
        | set(_accepted_data_types(SimpleNamespace(action="intraday")))
    )
    assert RECORD_DATA_TYPES == emitting
    loaded = loaded_types()
    assert len(loaded) == 21
    assert loaded == RECORD_DATA_TYPES | set(LOADED_NEVER_A_RECORD)
    assert not {kind for kind in RECORD_DATA_TYPES if kind.startswith("garmin-fit")}
