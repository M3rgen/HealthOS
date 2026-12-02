"""Projection writer source bindings: namespaces, keys, receipts and legacy labels."""

from hashlib import sha256

import pytest

from app.core.plugin_types import LegacySourceBinding, ProjectionOutput
from app.services.archive import LegacyArchive, PluginArchiveError
from app.services.archive.plugin_adoption import LegacyRelation
from app.services.providers import plugin_sources as sources
from app.services.providers.plugin_projection_reading import ProjectionReader
from app.services.providers.plugin_sources import LegacyProjectionIdentity, PluginProjectionWriter

PLUGIN = "example.source"
RETAINED = LegacySourceBinding(PLUGIN, "RETAINED", "retained:", "RETAINED_SOURCE")
APPROVED = {"retained": RETAINED}


def _binding(**changes):
    values = {
        "plugin_id": PLUGIN,
        "provider": "RETAINED",
        "key_prefix": "retained:",
        "source_code": "RETAINED_SOURCE",
    }
    return LegacySourceBinding(**(values | changes))


def test_normalized_keys_keep_short_keys_and_digest_long_or_hash_keys():
    binding = _binding()
    assert sources.normalized_key(binding, "day-1") == "retained:day-1"
    digest = "retained:#" + sha256(b"#literal").hexdigest()
    assert sources.normalized_key(binding, "#literal") == digest
    long_key = "k" * 510
    assert sources.normalized_key(binding, long_key) == (
        "retained:#" + sha256(long_key.encode()).hexdigest()
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"provider": "GOOGLE"},
        {"provider": "DEMO"},
        {"provider": "PLUGIN:example.source"},
        {"provider": "p" * 41},
        {"source_code": ""},
        {"key_prefix": "retained"},
        {"key_prefix": "garmin:"},
        {"key_prefix": "\ud800:"},
    ],
    ids=["core", "demo", "plugin", "long", "source", "colon", "reserved", "surrogate"],
)
def test_legacy_namespaces_may_not_shadow_core_or_reserved_ones(changes):
    with pytest.raises(PluginArchiveError, match="projection_binding"):
        sources.validate_legacy_namespace(_binding(**changes), {})


@pytest.mark.parametrize(
    "other",
    [
        _binding(plugin_id="example.other", source_code="OTHER", key_prefix="other:"),
        _binding(plugin_id="example.other", provider="OTHER", key_prefix="other:"),
        _binding(plugin_id="example.other", provider="OTHER", source_code="O", key_prefix="ret"),
        _binding(
            plugin_id="example.other", provider="OTHER", source_code="O", key_prefix="retained:x:"
        ),
    ],
    ids=["provider", "source", "prefix-of", "prefixed-by"],
)
def test_legacy_namespaces_of_two_plugins_may_not_overlap(other):
    with pytest.raises(PluginArchiveError, match="projection_binding"):
        sources.validate_legacy_namespace(_binding(), {"other": other})


def test_a_namespace_may_be_approved_again_for_its_own_plugin():
    sources.validate_legacy_namespace(_binding(), {"retained": _binding()})


def test_writer_refuses_invalid_plugin_ids_and_foreign_legacy_archives():
    with pytest.raises(PluginArchiveError, match="projection_binding"):
        PluginProjectionWriter("Not_A_Plugin")
    other = LegacyArchive(_binding(plugin_id="example.other"), {})
    with pytest.raises(PluginArchiveError, match="projection_binding"):
        PluginProjectionWriter(PLUGIN, legacy_alias="retained", approved=APPROVED, legacy=other)
    with pytest.raises(PluginArchiveError, match="projection_binding"):
        PluginProjectionWriter(PLUGIN, legacy_identity=lambda record, output: None)
    writer = PluginProjectionWriter(PLUGIN, legacy_alias="retained", approved=APPROVED)
    assert writer.binding == RETAINED


async def test_writer_refuses_outputs_for_another_binding():
    writer = PluginProjectionWriter(PLUGIN)
    output = ProjectionOutput("steps", "k", "r", {})
    with pytest.raises(PluginArchiveError, match="projection_binding"):
        await writer(None, RETAINED, output)


async def test_adopted_receipts_need_a_legacy_archive():
    with pytest.raises(PluginArchiveError, match="archive_record_unknown"):
        await sources.raw_identity(None, RETAINED, "legacy:record:1", None)


async def test_unknown_native_receipts_are_refused(sessions):
    async with sessions() as session:
        with pytest.raises(PluginArchiveError, match="archive_record_unknown"):
            await sources.raw_identity(session, RETAINED, "missing-receipt", None)


RECORD = {"record_id": "r-1", "kind": "steps", "key": "k", "source_timezone": "UTC"}
OUTPUT = ProjectionOutput("steps", "k", "r-1", {})


def test_labels_default_to_the_output_key_and_raw_receipt():
    writer = PluginProjectionWriter(PLUGIN)
    assert writer.labels(RECORD, OUTPUT) == LegacyProjectionIdentity("k", "r-1", "UTC")


@pytest.mark.parametrize(
    "label",
    [
        LegacyProjectionIdentity("other", "id-1"),
        LegacyProjectionIdentity("k", ""),
        LegacyProjectionIdentity("k", "id-1", "z" * 129),
    ],
    ids=["key", "empty-id", "zone"],
)
def test_legacy_labels_must_keep_the_key_and_bounded_texts(label):
    writer = PluginProjectionWriter(
        PLUGIN, legacy_alias="retained", approved=APPROVED, legacy_identity=lambda r, o: label
    )
    with pytest.raises(PluginArchiveError, match="projection_legacy_identity"):
        writer.labels(RECORD, OUTPUT)


async def test_retained_label_needs_a_retained_record_relation():
    writer = PluginProjectionWriter(PLUGIN, legacy_alias="retained", approved=APPROVED)
    assert await writer.retained_label(None, RECORD, OUTPUT) is None
    writer.legacy = LegacyArchive(RETAINED, {"payload": LegacyRelation("old_packets", None)})
    assert await writer.retained_label(None, RECORD, OUTPUT) is None


def test_archive_context_binds_readers_and_the_writer():
    writer = PluginProjectionWriter(PLUGIN)
    context = writer.archive_context(None)
    assert context.projection_writer is writer
    assert context.daily_reader.__self__.binding == writer.binding
    assert context.record_reader.__func__ is ProjectionReader.query
