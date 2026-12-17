#!/usr/bin/env python3
"""Verify a HealthOS v1 archive offline with this file and the standard library.

Exit 0 reports a matching supplied manifest digest.
Exit 1 reports damage or inability to verify. Exit 2 reports invalid CLI arguments.
Exit 3 reports a self-consistent package verified without a supplied manifest digest.

What a successful verification proves
- ZIP member checksums, supported schemas, table counts and digests, and binary extents.
- Archive references, retained source evidence, and declared exclusions and limitations.
- Daily coverage, quarantine decisions, and replay keys and inputs where present.
- A match to the supplied manifest digest in pinned mode.

What it does not prove
- The package's origin or identity without an independently trusted manifest digest.
- That every derived value will rebuild identically. The import compares rebuilt values.
- The contents of original uploads or responses that the package records as unavailable.

Rows, nesting stacks and canonical object keys spill to private disk. The
256 KiB primitive-token budget leaves room beyond PostgreSQL's 131,072 digits
before and 16,383 after a numeric point.
Auxiliary materialization has an 8 MiB per-row budget (the writer's metadata
budget), with wide quarantine text streamed and SDK recipe values bounded by
their own producer contract. Materialized signed webhook batches use the
16 MiB ingress ceiling. Sample recipes use IANA time zone data for named zones.
Verifier safety limits have a distinct diagnostic.
"""

from __future__ import annotations

import argparse
import base64
import codecs
import errno
import hashlib
import hmac
import io
import json
import math
import os
import random
import re
import shutil
import sqlite3
import stat
import struct
import sys
import tempfile
import zlib
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import product, zip_longest
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BLOCK = 64 * 1024
METADATA_BYTES = 8 * 1024**2
MAX_MEMBERS = 32_768
PART_BYTES = 1024**3
WEBHOOK_BODY_BYTES = 16 * 1024**2
MODULUS = 1 << 256
SHA256 = re.compile(r"[0-9a-f]{64}")
HEADS = (
    "20261203_0055_apple_packages",
    "20261203_0056_context_journal",
    "20261203_0057_plugin_read_src",
    "20261204_0058_selected_dirty",
    "20261204_0059_selected_inputs",
    "20261208_0060_no_replace",
    "20261208_0061_package_imports",
    "20261211_0062_plugin_no_replace",
    "20261213_0063_daily_validity",
)
# The digest pins the ordered columns (including storage types, scales and nullability)
# and foreign keys of each PostgreSQL projection. The class is checked separately.
SCHEMAS = {
    "raw": {
        "apple_payloads": "0023646719a77dd18adb6ab33a736d452cfdfdf5223a5ce585f83ec301c9adab",
        "apple_raw_records": "3a5be9e521cf553976baccbe8e1be91ca6d7c2cbc3b6c8a8c9d3eaaaecc6b707",
        "garmin_activity_file_results": (
            "9c0cc357664d8bee6d3f0981e631d73a85cf3dbb4c1cdc82c1a6ba217863882e"
        ),
        "garmin_activity_files": "6a448365f33a5025f404bd14325241d2b6083ea5544c2ee9253aa455a200cbe4",
        "garmin_activity_results": (
            "578e4f9a1e0ffe45116f5238949ed8d1416f9d8503e85cb532c62d9c16f4fb46"
        ),
        "garmin_api_responses": (  # Keep the schema digest on its own line for Gitleaks.
            "1a86d5f9611e40c5008960b777e0821055890167cd8dec3348d6a40f8b24a613"
        ),
        "garmin_daily_projections": (
            "9acd401d96b90f0a7b5b3a77ed4149c01679642ea175d30d724daf641c7774ab"
        ),
        "garmin_day_times": "5bc2239c846ce3aa7ac8d046d0f6c80754a35a033d4bfb30a374abc71d9436d4",
        "garmin_heart_members": "8a4682e89b5ab563f35523e2c2c28247f8e4214de94cc529f9a288696b5509b6",
        "garmin_heart_sets": "e9e12efb869eb9949bce570fbda164c3fddf2d8df884a41ebbfb76665ec5b9dc",
        "garmin_raw_records": "af4bf82cdd944c1bcffdbb0c241d461a2f5a3a46efd76af968ba806c753e0f7b",
        "garmin_record_observations": (
            "236e49bc1003212e49a7fdb5aa381c17772912563a9c0326e4f54668b583665f"
        ),
        "garmin_time_evidence": "8de42367207767ac11d58c378a0ed2dd16ceba016da8801afca5448d233be1ed",
        "plugin_legacy_archives": (
            "6531671eb12a485a57dc1d6669608c5b500d6c81a3dc8904f3bf80c27ea20cdd"
        ),
        "plugin_observations": "c508a251107ec673db53eb36b41fe395f654fd29c59d65f09fbf6e5a79db49bd",
        "plugin_payload_chunks": "396f365ae5ac8f6280ee68758c83947e6e7866ef20f9f86398a9585b45157642",
        "plugin_payloads": "82156c471d42a559ada3357ea425881aa20f1f3658dc0cdb46c1e43d13c9f569",
        "plugin_records": "a83a4303f8b3813720c52aac64ed101c4963fd411b7be6a4e2efa8ba173b9cc4",
        "raw_api_responses": (  # Keep the schema digest on its own line for Gitleaks.
            "c66c242fcc297d65af5ff57302374be2661d78b03b4b1c63c18a1f691e0e60bd"
        ),
        "raw_health_data": "f750b92411d71ede254a0d3d710831b1078615c1389f778cbf18a4622e3f4d6f",
        "raw_health_data_events": (
            "66ba92c565340e5566c737d32947fd8aea596db2bb8dba02fa732ddca71d30c6"
        ),
        "raw_health_data_rejections": (
            "b19dfe24091594744d28cab0f32afb910734ebeb781908ae2c8a55dec4984126"
        ),
        "raw_health_data_versions": (
            "c2f9814379566d48ef142f09598d4e87a1d49735f1ca5e34388cf34f06c02f29"
        ),
        "webhook_batch_items": "f835b7671f1b9120cc43c58e4c082fb59c1c4ef254dc9c02ef2e846bb2862ef4",
        "webhook_events": "ecf6f3bfc2ee8bfbb0798c023f29dcd38d43a527fb02668b4c38bb326af1d314",
        "webhook_notifications": "53bebde3b034bdf85784f419ab5ec3c2e8fa197fed7687c5d1d330b3fab19fc5",
    },
    "provenance": {
        "package_imports": "040a1953b0d9702bf02b14503c4dfb5c658958e59291ecf08b7dc3ff031f0fcd",
        "apple_import_package_members": (
            "522aa7d439a7a9888bcb45499ba628c347561f09bb6050f05e5101a1c0c453f1"
        ),
        "apple_import_packages": "6cb1cc97a55e39348d0da3588bc6907dc72ed6e751eafe8d3d0577a6086fb39f",
        "apple_imports": "489d0f7f5c28e1de54a5351aadc3b6204e6f4d86c4bcbeb0e2820b03fa92cbcc",
        "apple_sources": "8bef016392dae02a0dfd5413b397b05efeb1c9ee4148c58f372ca9116a043102",
        "identity_deferred_deletions": (
            "9decc0d5c6582c95c5189a3b825a47c57565b0d394e0c8fa076218f9b0f3cbde"
        ),
        "identity_reconcile_state": (
            "34a846817fa1253e4d83906621ef15456758e81c18ddb5a70fe4a19238dd0eac"
        ),
        "plugin_import_operations": (
            "749e73bb3cdd5b13844af617eeef7578106fbeb108c1817e5cf26692044d334a"
        ),
        "plugin_webhook_deliveries": (
            "2b931b9c3e559079a799364393264a48f7c734189b4d9bab7cd4fcf9a0947faf"
        ),
        "raw_health_data_identity": (
            "5578c56799da7699c3e7ea3347d2fc8b213e18685ee8e97854507ffd0743ec75"
        ),
        "raw_health_data_pending_misses": (
            "f7a2328eba4defbd409846e144642a0c2526d9b160ae5eff2488f7e889b5b85f"
        ),
        "raw_health_data_seen": "9ae7cb6fe84c0428e46fe2d2c9bbf8d0c88eb2b7cc964786fe95a3d77398e219",
        "raw_health_data_supersessions": (
            "b1d3b63b0f73c5259c0f92391d22069a0f62810de9492cf36158c49999c41fff"
        ),
        "raw_source_agreements": "acc68ec05d82ab7965eb4132821b2c11f95bc240986562e9f05eaa4c55930190",
        "raw_source_chain_events": (
            "0c0777f40022fd7f72eba997edb28d9ad7a6643c32656cd2e9597b8f6a1df212"
        ),
        "raw_source_chains": "15d9683dd6b1fe8e57bb87bb676bb578e7c5015f9a84e45de30129cbcabd1b8e",
        "raw_source_devices": "ff5e5c5bbb28a7beec9c77225d29c73b4d8b15e383a47380ebfd0f09f040a906",
        "raw_source_pairs": "2b258d69898433ef5c5bc55ac34a3f6306059ca6f2adc28480c8c3af2f64a697",
        "raw_source_sightings": "f38c8927759843a4402786c50124f0f45dc18229d4f6233fcf2f270d9e1dfefc",
        "reconciliation_results": (
            "76117837fe9abe46b7c6a5ab2c0ac5c698ab0725faaaf34b72022e03db123842"
        ),
        "reconciliation_runs": "fdaf22a0e23c228d9b46a32462e5406f0048b14e24680531814732bca571b45a",
        "retrieval_event_rejections": (
            "ab4bcdc9e0be778b37dcff96ae64d9da62d7fb7edeea9a9c8193039a9e9ee23c"
        ),
        "retrieval_events": "3c3689795d459142b479b4f4d1416410c4e3579893b7642b626725b6195b85f3",
        "retrieval_receipts": "2f83b544842ae3c02af6c70ec214d93fe6c5960847511dcbc29aabc46a54ab4c",
    },
    "owner_input": {
        "context_journal_entries": (
            "11ad691254635f798cafd8cd0c9c434515ab9987327cde16ae9d7f5de4467abd"
        ),
        "context_journal_labels": (
            "955a8bb874652da1c4667f384c8a7b34aa67d5be9fb998f9c66fc5fc45234ef1"
        ),
        "manual_measurement_flag_events": (
            "0017f69c2a01d81f5441c5ca5c580541b593f02786d154024844d0f3fb276f09"
        ),
        "manual_measurements": "ed1d9eda9b1f48ddc73d6d099bb9e38dad716e41de96468a634c80204ab7e49a",
        "manual_workouts": "0e833c7187911dc0521d691f9e478913caecc5632ee64f8cd2c7604ebf87d445",
        "plan_state": "6ea7756fee22c0f71ba088387fa64b09c20a3fb3f753f648b6c2d9aa5eb80354",
        "plan_versions": "c55e0eb62c7ddd8630b8849c505a2cb157c00004c1061a5d63c5c2c68d2c39f2",
        "raw_rejection_acks": "c13df6fee8328018e62e27758ae828670f89c95a0cabdccac15a1ad7dd54509f",
        "raw_source_decisions": "2944381f389cd822f1659845b06a8059e38cd236f15ec155a5a7ec961c9dcfb6",
        "sleep_main_choice_events": (
            "a5913ecffcca04b4cc8b7b74b6092d5902b0fc57689af8829fd242e6673edc62"
        ),
        "user_profile": "6f2effa20722036f648890a1e4ddf1d5e007e8fabef8f963dfd6eeabe7883f9c",
    },
    "plugin_result": {
        "plugin_metric_results": "0940240a1811104d399b19d889c4b631afad69303f4dd52a58fad8c605b03d74",
    },
    "derived": {
        "active_zone_minutes": "420cfaa1c52ae0fef7aed3f74a2d99188794b00acd8f7ea9952503c063221ec5",
        "coverage_hours": "018761df985abb77a47b1ad39f87307dd4d84d408d6fc891f3ac9fc9bd74d0b9",
        "coverage_sources": "4fec2e38d0bd0c303dd3c606104677a73e8b4ee5727b5c39c587892c92f32613",
        "derived_days": "868e518e244969fb1a2c3dae4fdfea63fb0775e8b6758e64c4aa8611408c55b5",
        "distance": "fc6197671d32a2627d43b7441e0dce20ac56f97d5ca7eabb4d815654253c34f6",
        "energy_expenditure": "33daafc917a4b3c0d2102d25a80bfb446c47578df9d82b12cdd5ab23475df106",
        "exercise_sessions": "a06ef2d90e1dba5884251ff16efec5c9ea307fc3586fddd8c54cb2ef908e6ffe",
        "garmin_track_sessions": "f9c9d8dcc5344fba528b07233cf291055e9561828cb684727fcefa48f3953a61",
        "garmin_tracks": "600912b2229452e802e5e1c016c9f5e562141eb08b8706c7c0fd32d75eae4152",
        "google_heart_hours": "55c2b6fc8ed484c028b78916b055d3cda59cbee915ca22ed350c2dab9c537f77",
        "google_step_hours": "1bc0f18d64259815086182e51bfbccb1db76fd55ab069c0f119a86314d2a6849",
        "heart_rate": "abe39a973efc7c1db93890f3bc5e2963d37d1736f0ff9fcdd387eeccdcff02e4",
        "heart_rate_variability": (
            "2261886b1e23b2dcef88d42624c2ac9caeeb2ef7feb2db8a317c195dd02dd85c"
        ),
        "oxygen_saturation": "26f5cba7b20f61ec62221ba65380552c601a2a977c00a4dd85b4f8b315ce6225",
        "plugin_projection_outputs": (
            "25a1fcc8f5fe5de4a79299b2d141a77afd74f60a4ada5bcdfc7147772872d21a"
        ),
        "respiratory_rate": "d64019bd19307cb2df4e9e908e5dc1f40f03b8909763e361b047951fb959d841",
        "resting_heart_rate": "e5d789443f3238721250c3315c52d8a9b82fa1425faeb3f55ef084ddaeac465a",
        "scalar_metrics": "57a319d6460e786b0c8cd461fea0bab322f08680dcf706d52dfc39496345ff65",
        "sleep_sessions": "72f785fd9f92008eb57420e4ded75a9b377c288a6b00c6426a79f5c7dcb0d950",
        "steps": "33f4042f6eede7a53cff934674c1ff807ba7dc1b29171ee19b010001aa5b50e0",
        "temperature": "290d9496bf358cdbfdaa0fc22864cd35c381dff9346c9ec4861f3fc385d65532",
        "vo2_max": "ad8c41a5b8d6473a8b855b13e373ecf437ee358c97988d325d94fd1c8999f2d1",
        "weight": "07095655566d0b643eada0cf7bd2300d004b939c1c83e49b93291a0723a38b94",
    },
}
EXCLUDED_TABLES = {
    "operational": frozenset(
        (
            "alembic_version",
            "appearance_settings",
            "backfill_jobs",
            "coverage_dirty",
            "coverage_projection_state",
            "derived_day_pending",
            "display_preferences",
            "fetch_rounds",
            "garmin_normalization_state",
            "garmin_pull_state",
            "google_heart_pending",
            "google_heart_projection_state",
            "google_step_pending",
            "google_step_projection_state",
            "google_summary_discordant_days",
            "installed_plugins",
            "plugin_activation_slot",
            "plugin_applied_revisions",
            "plugin_audit",
            "plugin_catalog_snapshots",
            "plugin_event_cursors",
            "plugin_event_deliveries",
            "plugin_event_outbox",
            "plugin_job_runs",
            "plugin_operations",
            "plugin_read_source_grants",
            "plugin_restart_sessions",
            "plugin_runtime_capacity",
            "plugin_send_deliveries",
            "plugin_send_grants",
            "plugin_settings",
            "plugin_versions",
            "reliability_state",
            "retrieval_checkpoints",
            "sync_state",
            "webhook_status_events",
        )
    ),
    "secret": frozenset(
        (
            "google_account_rebind_events",
            "oauth_credential_versions",
            "oauth_tokens",
        )
    ),
}
NORMALIZED = frozenset(
    (
        "active_zone_minutes",
        "distance",
        "energy_expenditure",
        "exercise_sessions",
        "heart_rate",
        "heart_rate_variability",
        "oxygen_saturation",
        "respiratory_rate",
        "resting_heart_rate",
        "scalar_metrics",
        "sleep_sessions",
        "steps",
        "temperature",
        "vo2_max",
        "weight",
    )
)
WHOLE_LOCATION = {"garmin_activity_files", "garmin_tracks", "garmin_track_sessions"}
RETAINABLE = {
    "derived_days",
    "google_heart_hours",
    "google_step_hours",
    "plugin_projection_outputs",
    "garmin_tracks",
}
OWNER = "schema/plugin-owners.jsonl"
QUARANTINE = "tables/provenance/normalized_quarantine.jsonl"
DAILY = "checks/daily.jsonl"
PLUGIN_INPUTS = "checks/plugin-projection-inputs.jsonl"
SAMPLE = "checks/sample-recipe.jsonl"
REBUILD = "checks/rebuild-keys.jsonl"
DERIVED = "checks/derived-digests.jsonl"
REPLAY = {PLUGIN_INPUTS, SAMPLE, REBUILD, DERIVED}
DOCUMENTS = {"README.txt", "schema/tables.json", "MANIFEST.json"}
AUXILIARY = {OWNER, QUARANTINE, DAILY} | REPLAY
IDENTIFIER = re.compile(r"[A-Za-z0-9._-]+")
SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
MESSAGES = {
    "zip": "Invalid ZIP / Geçersiz ZIP",
    "limit": "Cannot verify: exceeds the verifier's limit / Doğrulayıcı sınırı aşıldı",
    "space": "Insufficient private scratch space / Özel geçici alan yetersiz",
    "scratch": "Private disk directory required / Özel disk dizini gerekli",
    "manifest": "Invalid manifest / Geçersiz bildirim",
    "manifest_digest": "Manifest SHA-256 differs / Bildirim SHA-256 özeti farklı",
    "schema": "Unsupported or inconsistent schema / Desteklenmeyen veya tutarsız şema",
    "member": (
        "Member length, CRC or SHA-256 differs / Dosya boyutu, CRC veya SHA-256 özeti farklı"
    ),
    "row": "Invalid JSON Lines row or column / Geçersiz JSON Lines satırı veya sütunu",
    "table_digest": "Table count or digest differs / Tablo sayısı veya özeti farklı",
    "pk": "Duplicate primary key / Yinelenen birincil anahtar",
    "fk": "Unresolved archive reference / Arşiv başvurusu çözülemedi",
    "body": "Invalid binary extent or digest / Geçersiz ikili veri aralığı veya özeti",
    "source": (
        "Source evidence differs from its stored digest / Kaynak kanıtı kayıtlı özetten farklı"
    ),
    "scope": "Inconsistent package scope / Tutarsız paket kapsamı",
    "checks": "Invalid offline check record / Geçersiz çevrimdışı denetim kaydı",
    "io": "Package or scratch I/O failed / Paket veya geçici alan okunamadı",
}


class VerificationError(ValueError):
    """Fixed diagnostic. Arguments from the package never enter the message."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(MESSAGES[code])


def require(condition, code):
    if not condition:
        raise VerificationError(code)


def compact(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def digest_text(value):
    return isinstance(value, str) and SHA256.fullmatch(value) is not None


def counter(value):
    return type(value) is int and 0 <= value < 1 << 63


def fields(value, names):
    return isinstance(value, dict) and value.keys() == set(names.split())


def unique_object(items):
    result = dict(items)
    require(len(items) == len(result), "manifest")
    return result


def metadata(data):
    def invalid(_value):
        raise VerificationError("manifest")

    return json.loads(data.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid)


def _at(file, position, size):
    require(position >= 0 and size >= 0, "zip")
    file.seek(position)
    data = file.read(size)
    require(len(data) == size, "zip")
    return data


def _directory(file, length):
    require(length >= 22, "zip")
    # The v1 writer uses no archive comment or prefix.
    end = length - 22
    sig, disk, first_disk, local, count, size, offset, comment = struct.unpack(
        "<4s4H2LH", _at(file, end, 22)
    )
    require(sig == b"PK\x05\x06" and not (disk or first_disk or comment) and local == count, "zip")
    if end >= 20 and _at(file, end - 20, 4) == b"PK\x06\x07":
        end, count, size, offset = _zip64_directory(file, end, (count, size, offset))
    require(count <= MAX_MEMBERS and size <= METADATA_BYTES, "limit")
    require(0 < count and offset + size == end, "zip")
    _count_entries(file, offset, end, count)
    return offset


def _zip64_directory(file, end, legacy):
    disk, record, disks = struct.unpack("<LQL", _at(file, end - 16, 16))
    require(disk == 0 and disks == 1 and record == end - 76, "zip")
    sig, size, _, _, disk, first_disk, local, count, length, offset = struct.unpack(
        "<4sQ2H2L4Q", _at(file, record, 56)
    )
    require(sig == b"PK\x06\x06" and size == 44 and not (disk or first_disk), "zip")
    require(local == count, "zip")
    for old, actual, maximum in zip(
        legacy, (count, length, offset), (65535, 2**32 - 1, 2**32 - 1), strict=True
    ):
        require(old == min(actual, maximum), "zip")
    return record, count, length, offset


def _count_entries(file, offset, end, count):
    for _ in range(count):
        require(offset + 46 <= end, "zip")
        fixed = _at(file, offset, 46)
        name, extra, comment, disk = struct.unpack_from("<4H", fixed, 28)
        require(fixed[:4] == b"PK\x01\x02" and not (disk or comment) and 0 < name <= 160, "zip")
        require(re.fullmatch(rb"[A-Za-z0-9_./-]+", _at(file, offset + 46, name)), "zip")
        offset += 46 + name + extra
    require(offset == end, "zip")


def _extra(data):
    result = {}
    while data:
        require(len(data) >= 4, "zip")
        kind, size = struct.unpack_from("<HH", data)
        require(kind == 1 and kind not in result and 4 + size <= len(data), "zip")
        result[kind] = data[4 : 4 + size]
        data = data[4 + size :]
    return result.get(1, b"")


@dataclass(frozen=True)
class Entry:
    offset: int
    packed: int
    size: int
    crc: int
    method: int


def _local(file, info, end):
    offset = info.header_offset
    require(offset >= 0 and offset + 30 <= end, "zip")
    sig, version, flags, method, _, _, crc, packed, size, name, extra = struct.unpack(
        "<4s5H3L2H", _at(file, offset, 30)
    )
    start = offset + 30 + name + extra
    require(start + info.compress_size <= end and sig == b"PK\x03\x04", "zip")
    require(flags == info.flag_bits and flags & ~0x808 == 0, "zip")
    require(method == info.compress_type and method in (0, 8) and version <= 45, "zip")
    require(info.filename.encode("ascii") == _at(file, offset + 30, name), "zip")
    require(stat.S_IFMT(info.external_attr >> 16) in (0, stat.S_IFREG), "zip")
    require(not (info.external_attr & 0x18), "zip")
    require(counter(info.file_size) and counter(info.compress_size), "limit")
    _extra(info.extra)
    large = _extra(_at(file, offset + 30 + name, extra))
    if large:
        require(len(large) == 16 and (size, packed) == (2**32 - 1, 2**32 - 1), "zip")
        size, packed = struct.unpack("<QQ", large)
    entry = Entry(start, info.compress_size, info.file_size, info.CRC, method)
    require(method != 0 or entry.packed == entry.size, "zip")
    if flags & 8:
        require((crc, packed, size) == (0, 0, 0), "zip")
        descriptor = struct.pack(
            "<4sL" + ("QQ" if large else "LL"), b"PK\x07\x08", entry.crc, entry.packed, entry.size
        )
        require(start + entry.packed + len(descriptor) == end, "zip")
        require(_at(file, start + entry.packed, len(descriptor)) == descriptor, "zip")
    else:
        require((crc, packed, size) == (entry.crc, entry.packed, entry.size), "zip")
        require(start + entry.packed == end, "zip")
    return entry


def _entries(file, length):
    directory = _directory(file, length)
    with ZipFile(file) as archive:
        infos = archive.infolist()
    require(infos and infos[0].header_offset == 0, "zip")
    entries = {}
    for index, info in enumerate(infos):
        end = infos[index + 1].header_offset if index + 1 < len(infos) else directory
        require(info.filename not in entries and info.filename == info.orig_filename, "zip")
        entries[info.filename] = _local(file, info, end)
    require(next(reversed(entries)) == "MANIFEST.json" and DOCUMENTS <= entries.keys(), "zip")
    return entries


def _inflate(file, entry):
    position = entry.offset
    remaining = entry.packed
    decoder = zlib.decompressobj(-15) if entry.method == 8 else None
    while remaining:
        file.seek(position)
        block = file.read(min(remaining, BLOCK))
        require(block, "member")
        remaining -= len(block)
        position += len(block)
        if decoder is None:
            yield block
            continue
        while block:
            data = decoder.decompress(block, BLOCK)
            require(not decoder.unused_data, "member")
            yield data
            block = decoder.unconsumed_tail
    if decoder is not None:
        # A max-length call can leave pending output even after consuming its input.
        while data := decoder.decompress(b"", BLOCK):
            yield data
        require(decoder.eof, "member")


class Archive:
    def __init__(self, file, length):
        self.file = file
        self.entries = _entries(file, length)
        self.digests = {}

    def blocks(self, name):
        entry = self.entries[name]
        crc = seen = 0
        digest = hashlib.sha256()
        for data in _inflate(self.file, entry):
            seen += len(data)
            require(seen <= entry.size, "member")
            crc = zlib.crc32(data, crc)
            digest.update(data)
            yield data
        require(seen == entry.size and crc == entry.crc, "member")
        if name in self.digests:
            require(digest.hexdigest() == self.digests[name], "member")

    def document(self, name):
        require(self.entries[name].size <= METADATA_BYTES, "limit")
        return b"".join(self.blocks(name))


def _part_name(stem, index, extension):
    return f"{stem}{index:04d}.{extension}"


def _auxiliary_names(present, base):
    head = base.removesuffix(".jsonl") + ".part-"
    extra = sorted(
        (name for name in present if name.startswith(head)),
        key=lambda name: (len(name), name),
    )
    require(base in present or not extra, "manifest")
    require(
        all(name == _part_name(head, i, "jsonl") for i, name in enumerate(extra, 2)), "manifest"
    )
    return ([base] + extra) if base in present else []


def _member_list(archive, manifest):
    members = manifest["members"]
    require(isinstance(members, list), "manifest")
    names = list(archive.entries)[:-1]
    require(len(names) == len(members), "manifest")
    require(names[:2] == ["README.txt", "schema/tables.json"], "manifest")
    for name, spec in zip(names, members, strict=True):
        require(fields(spec, "name size sha256") and spec["name"] == name, "manifest")
        require(counter(spec["size"]) and spec["size"] == archive.entries[name].size, "member")
        require(digest_text(spec["sha256"]), "manifest")
        archive.digests[name] = spec["sha256"]
    oversized = [
        name
        for name in names
        if name.endswith(".jsonl") and archive.entries[name].size > PART_BYTES
    ]
    require(manifest["oversized_members"] == oversized, "manifest")


def _head(manifest):
    app = manifest["application"]
    require(fields(app, "version alembic_heads plugin_revisions"), "manifest")
    heads = app["alembic_heads"]
    require(isinstance(heads, list) and len(heads) == 1 and heads[0] in HEADS, "schema")
    require(
        isinstance(app["version"], str) and isinstance(app["plugin_revisions"], list), "manifest"
    )
    return HEADS.index(heads[0])


def _timestamp(value):
    return (
        isinstance(value, str)
        and value == datetime.fromisoformat(value).isoformat(timespec="microseconds")
        and value.endswith("+00:00")
    )


def _manifest(archive, expected):
    data = archive.document("MANIFEST.json")
    actual = hashlib.sha256(data).hexdigest()
    require(expected is None or hmac.compare_digest(actual, expected), "manifest_digest")
    value = metadata(data)
    required = set(
        "format format_version created_at snapshot application database source_precedence "
        "provider_scope read_context options excluded not_held_at_source residual_location "
        "omit_gps_help tables members oversized_members".split()
    )
    require(isinstance(value, dict) and required <= value.keys(), "manifest")
    require(
        value.keys() <= required | {"replay_inputs", "replay_limitations", "recovery_limit"},
        "manifest",
    )
    require(
        type(value["format_version"]) is int
        and value["format_version"] == 1
        and value["format"] == "healthos-export",
        "manifest",
    )
    snapshot, database, options = value["snapshot"], value["database"], value["options"]
    require(
        fields(snapshot, "began_at isolation")
        and snapshot["began_at"] == value["created_at"]
        and snapshot["isolation"] == "repeatable read, read only"
        and _timestamp(value["created_at"]),
        "manifest",
    )
    require(
        fields(database, "engine server_version")
        and database["engine"] == "postgresql"
        and isinstance(database["server_version"], str),
        "manifest",
    )
    require(
        fields(options, "derived omit_gps_files_and_tracks")
        and all(type(flag) is bool for flag in options.values()),
        "manifest",
    )
    require(
        all(
            isinstance(value[key], dict)
            for key in ("read_context", "source_precedence", "provider_scope")
        ),
        "manifest",
    )
    require(
        isinstance(value["not_held_at_source"], list)
        and all(isinstance(item, str) for item in value["not_held_at_source"])
        and isinstance(value["omit_gps_help"], str),
        "manifest",
    )
    _member_list(archive, value)
    return value, actual


def _catalogue(head, options):
    classes = {name: kind for kind, entries in SCHEMAS.items() for name in entries}
    for kind, entries in EXCLUDED_TABLES.items():
        classes.update(dict.fromkeys(entries, kind))
    if head == 0:
        classes.pop("context_journal_entries")
        classes.pop("context_journal_labels")
    if head < 2:
        classes.pop("plugin_read_source_grants")
    if head < 6:
        classes.pop("package_imports")
    if head < 8:
        classes.pop("google_summary_discordant_days")
    selected = classes.keys() - set().union(*EXCLUDED_TABLES.values())
    if options["omit_gps_files_and_tracks"]:
        selected -= WHOLE_LOCATION
    if not options["derived"]:
        selected -= SCHEMAS["derived"].keys() - NORMALIZED
    return classes, selected


def _exclusions(manifest, classes, selected, tables):
    derived = manifest["options"]["derived"]
    location = manifest["options"]["omit_gps_files_and_tracks"]
    rows = manifest["excluded"]
    require(isinstance(rows, list), "scope")
    seen = set()
    for entry in rows:
        basic = fields(entry, "name class reason")
        require(basic or fields(entry, "name class reason switch rows"), "scope")
        name, switch = entry["name"], entry.get("switch")
        kind = classes.get(
            name, {"plugin_volumes": "operational", QUARANTINE: "provenance"}.get(name)
        )
        require(kind is not None and kind == entry["class"], "scope")
        require(isinstance(entry["reason"], str) and entry["reason"], "scope")
        require((name, switch) not in seen, "scope")
        seen.add((name, switch))
        if not basic:
            require(counter(entry["rows"]), "scope")
            require(
                (switch == "derived" and not derived and kind == "derived")
                or (
                    switch == "omit_gps_files_and_tracks"
                    and location
                    and name in LOCATION_TABLES
                    and (name in selected or name in WHOLE_LOCATION or name == QUARANTINE)
                ),
                "scope",
            )
        else:
            require(
                name in EXCLUDED_TABLES.get(kind, ())
                or name
                in {
                    "plugin_volumes",
                    "garmin_api_responses",
                    "plugin_webhook_deliveries",
                },
                "scope",
            )
    required = {(name, None) for name, kind in classes.items() if kind in EXCLUDED_TABLES}
    required |= {
        (name, None)
        for name in ("plugin_volumes", "garmin_api_responses", "plugin_webhook_deliveries")
    }
    require(required <= seen, "scope")
    if not derived:
        require(all((name, "derived") in seen for name in SCHEMAS["derived"]), "scope")
    if location:
        for name in WHOLE_LOCATION:
            switch = (
                "omit_gps_files_and_tracks"
                if derived or name == "garmin_activity_files"
                else "derived"
            )
            require((name, switch) in seen and name not in tables, "scope")


@dataclass(frozen=True)
class Table:
    name: str
    columns: dict
    primary: tuple
    foreign: list
    members: list
    count: int
    digest: str


def _table_members(archive, name, category, members):
    require(isinstance(members, list), "schema")
    prefix = "derived" if category == "derived" else f"tables/{category}"
    segments = parts = 0
    for member in members:
        require(isinstance(member, str) and member in archive.digests, "schema")
        if member.startswith("bodies/"):
            segments += 1
            require(not parts and archive.entries[member].method == 0, "body")
            require(archive.entries[member].size <= 256 * 1024**2, "body")
            expected = _part_name(f"bodies/{name}/segment-", segments, "bin")
        else:
            parts += 1
            expected = _part_name(f"{prefix}/{name}/part-", parts, "jsonl")
            require(archive.entries[member].size > 0, "schema")
        require(member == expected, "schema")


def _table(archive, table, record, classes, derived):
    require(fields(table, "name class columns foreign_keys"), "schema")
    require(fields(record, "name class rows content_digest members"), "schema")
    name = table["name"]
    kind = classes.get(name)
    category = "provenance" if not derived and name in NORMALIZED else kind
    require(table["class"] == category == record["class"] and record["name"] == name, "schema")
    expected = SCHEMAS.get(kind, {}).get(name)
    require(expected is not None, "schema")
    shape = {"name": name, "columns": table["columns"], "foreign_keys": table["foreign_keys"]}
    require(hashlib.sha256(compact(shape)).hexdigest() == expected, "schema")
    require(counter(record["rows"]) and digest_text(record["content_digest"]), "schema")
    _table_members(archive, name, category, record["members"])
    columns = {column["name"]: column for column in table["columns"]}
    primary = tuple(
        column["name"]
        for column in sorted(
            (column for column in columns.values() if column["pk_position"] is not None),
            key=lambda column: column["pk_position"],
        )
    )
    return Table(
        name,
        columns,
        primary,
        table["foreign_keys"],
        record["members"],
        record["rows"],
        record["content_digest"],
    )


def _declared_scope(manifest, tables, auxiliary, options):
    replay = "replay_inputs" in manifest
    require(bool(REPLAY & auxiliary.keys()) == replay, "scope")
    if replay:
        require(
            REPLAY <= auxiliary.keys()
            and isinstance(manifest["replay_inputs"], dict)
            and manifest["replay_inputs"].keys() == REPLAY
            and all(isinstance(item, str) for item in manifest["replay_inputs"].values()),
            "scope",
        )
        _read_context(manifest["read_context"], manifest["created_at"])
    require(("recovery_limit" in manifest) == (not options["derived"] and not replay), "scope")
    require(
        "recovery_limit" not in manifest or isinstance(manifest["recovery_limit"], str), "scope"
    )
    limitations = manifest.get("replay_limitations", [])
    require(isinstance(limitations, list) and (replay or not limitations), "scope")
    seen = set()
    retained = defaultdict(int)
    for item in limitations:
        require(fields(item, "table rows reason description"), "scope")
        name, reason = item["table"], item["reason"]
        require(
            name in SCHEMAS["derived"]
            and isinstance(reason, str)
            and IDENTIFIER.fullmatch(reason)
            and isinstance(item["description"], str)
            and counter(item["rows"])
            and item["rows"],
            "scope",
        )
        require((name, reason) not in seen, "scope")
        seen.add((name, reason))
        retained[name] += item["rows"]
    if not options["derived"]:
        require(
            all(
                (tables[name].count if name in tables else 0) == retained[name]
                for name in RETAINABLE
            ),
            "scope",
        )
    residual = manifest["residual_location"]
    if options["omit_gps_files_and_tracks"]:
        require(
            isinstance(residual, dict)
            and residual.keys() <= POSITION_FIELDS.keys() | {PLUGIN_INPUTS},
            "scope",
        )
        for name, count in residual.items():
            require(counter(count) and count > 0, "scope")
            if name in tables:
                require(count <= tables[name].count, "scope")
    else:
        require(residual is None, "scope")


def _read_context(context, began_at):
    require(
        all(
            isinstance(context.get(key), str) and context[key]
            for key in ("timezone", "as_of", "scope_version")
        )
        and type(context.get("apple_selected")) is bool
        and type(context.get("include_source_deleted")) is bool,
        "scope",
    )
    readers, methods = context.get("reader_ids"), context.get("methods")
    require(
        isinstance(readers, list)
        and all(isinstance(reader, str) for reader in readers)
        and len(readers) == len(set(readers))
        and context["apple_selected"] == ("apple" in readers)
        and isinstance(methods, dict)
        and all(isinstance(value, str) for value in methods.values()),
        "scope",
    )
    require(datetime.fromisoformat(context["as_of"]) == datetime.fromisoformat(began_at), "scope")


def _schemas(archive, manifest):
    head = _head(manifest)
    options = manifest["options"]
    classes, selected = _catalogue(head, options)
    schema = metadata(archive.document("schema/tables.json"))
    require(fields(schema, "tables") and isinstance(schema["tables"], list), "schema")
    records = manifest["tables"]
    require(isinstance(records, list) and len(records) == len(schema["tables"]), "schema")
    tables = {}
    claimed = {"README.txt", "schema/tables.json"}
    for row, record in zip(schema["tables"], records, strict=True):
        table = _table(archive, row, record, classes, options["derived"])
        require(table.name not in tables and not claimed.intersection(table.members), "schema")
        tables[table.name] = table
        claimed.update(table.members)
    optional = RETAINABLE if not options["derived"] and "replay_inputs" in manifest else set()
    if options["omit_gps_files_and_tracks"]:
        optional = optional - WHOLE_LOCATION
    require(selected <= tables.keys() <= selected | optional, "scope")
    _exclusions(manifest, classes, selected, tables)
    present = archive.digests.keys() - claimed
    auxiliary = {base: parts for base in AUXILIARY if (parts := _auxiliary_names(present, base))}
    require({OWNER, QUARANTINE, DAILY} <= auxiliary.keys(), "scope")
    require(present == {name for parts in auxiliary.values() for name in parts}, "manifest")
    _declared_scope(manifest, tables, auxiliary, options)
    return tables, auxiliary


# Rows can exceed the writer's normal part size. Keep only a block and scalar
# metadata in memory, and spool wide rows to a private file.
def _lines(blocks, directory):
    line = io.BytesIO()
    try:
        for block in blocks:
            offset = 0
            while offset < len(block):
                end = block.find(b"\n", offset)
                fragment = block[offset : end if end >= 0 else len(block)]
                if isinstance(line, io.BytesIO) and line.tell() + len(fragment) > BLOCK:
                    with line:
                        data = line.getvalue()
                    line = tempfile.TemporaryFile(dir=directory)
                    line.write(data)
                line.write(fragment)
                if end < 0:
                    break
                require(line.tell() > 0, "row")
                yield line, line.tell()
                line.close()
                line = io.BytesIO()
                offset = end + 1
        require(line.tell() == 0, "row")
    finally:
        line.close()


STRING_EVENT = re.compile(rb'["\\\x00-\x1f]')
PRIMITIVE_END = re.compile(rb'[][{}:," \t\r\n]')
NUMBER = re.compile(rb"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
HEX = re.compile(rb"[0-9a-fA-F]{4}")
JSON_TYPES = {"json", "jsonb"}
TOKEN_LIMIT = 256 * 1024
STACK_BUFFER = 256
BYTE_FRAME = struct.Struct("c")
CANONICAL_FRAME = struct.Struct("<cqqqq")


@dataclass(frozen=True)
class Span:
    start: int
    end: int

    @property
    def size(self):
        return self.end - self.start


class SpillStack:
    def __init__(self, file, record):
        self.file = file
        self.record = record

    def __bool__(self):
        return bool(self.file.tell())

    def push(self, *frame):
        self.file.write(self.record.pack(*frame))

    def pop(self):
        position = self.file.tell() - self.record.size
        self.file.seek(position)
        frame = self.record.unpack(self.file.read(self.record.size))
        self.file.seek(position)
        return frame


class JsonRow:
    def __init__(self, file, size, directory):
        self.file = file
        self.size = size
        self.buffer = b""
        self.offset = 0
        self.pos = 0
        self.directory = directory

    def _buffer(self):
        if not self.offset <= self.pos < self.offset + len(self.buffer):
            self.file.seek(self.pos)
            self.buffer = self.file.read(min(BLOCK, self.size - self.pos))
            self.offset = self.pos
        return self.pos - self.offset

    def peek(self):
        index = self._buffer()
        return self.buffer[index : index + 1]

    def take(self, expected):
        require(self.peek() == expected, "row")
        self.pos += 1

    def blocks(self, span):
        start = span.start
        require(0 <= start <= span.end <= self.size, "row")
        while start < span.end:
            self.file.seek(start)
            data = self.file.read(min(BLOCK, span.end - start))
            require(data, "io")
            start += len(data)
            yield data

    def data(self, span, limit=TOKEN_LIMIT):
        require(span.size <= limit, "limit")
        return b"".join(self.blocks(span))

    def scalar(self, span, limit=TOKEN_LIMIT, parse_float=None):
        return json.loads(self.data(span, limit).decode("utf-8"), parse_float=parse_float)

    def _escape(self):
        marker = self.peek()
        require(marker and marker in b'"\\/bfnrtu', "row")
        self.pos += 1
        if marker != b"u":
            return json.loads(b'"\\' + marker + b'"')
        text = self.data(Span(self.pos, self.pos + 4), 4)
        require(HEX.fullmatch(text), "row")
        self.pos += 4
        value = int(text, 16)
        if 0xD800 <= value <= 0xDBFF and self.pos + 6 <= self.size:
            pair = self.data(Span(self.pos, self.pos + 6), 6)
            if pair.startswith(b"\\u") and HEX.fullmatch(pair[2:]):
                low = int(pair[2:], 16)
                if 0xDC00 <= low <= 0xDFFF:
                    self.pos += 6
                    value = 0x10000 + (value - 0xD800) * 1024 + (low - 0xDC00)
        return chr(value)

    def string_parts(self):
        self.take(b'"')
        decoder = codecs.getincrementaldecoder("utf-8")()
        while self.peek():
            index = self.pos - self.offset
            match = STRING_EVENT.search(self.buffer, index)
            stop = match.start() if match else len(self.buffer)
            if stop > index:
                self.pos += stop - index
                yield decoder.decode(self.buffer[index:stop])
            if match:
                self.pos += 1
                yield decoder.decode(b"", final=True)
                if match[0] == b'"':
                    return
                require(match[0] == b"\\", "row")
                yield self._escape()
                decoder.reset()
        raise VerificationError("row")

    def _primitive(self):
        start = self.pos
        while self.peek():
            match = PRIMITIVE_END.search(self.buffer, self.pos - self.offset)
            self.pos = self.offset + (match.start() if match else len(self.buffer))
            require(self.pos - start <= TOKEN_LIMIT, "limit")
            if match:
                break
        token = self.data(Span(start, self.pos))
        require(
            token in {b"null", b"false", b"true"} or NUMBER.fullmatch(token),
            "row",
        )
        return token

    def items(self, *, object_):
        start, end = (b"{", b"}") if object_ else (b"[", b"]")
        self.take(start)
        if self.peek() != end:
            while True:
                key = None
                if object_:
                    first = self.pos
                    for _ in self.string_parts():
                        pass
                    key = Span(first, self.pos)
                    self.take(b":")
                yield key, self.value()
                if self.peek() != b",":
                    break
                self.pos += 1
        self.take(end)

    def _atom(self):
        marker = self.peek()
        if marker == b'"':
            for _ in self.string_parts():
                pass
        else:
            self._primitive()

    def value(self):
        start = self.pos
        if self.peek() in (b"{", b"["):
            with tempfile.SpooledTemporaryFile(max_size=STACK_BUFFER, dir=self.directory) as file:
                self._container(SpillStack(file, BYTE_FRAME))
        else:
            self._atom()
        return Span(start, self.pos)

    def _container(self, stack):
        end = b"\0"
        while True:
            marker = self.peek()
            if marker in (b"{", b"["):
                closing = b"}" if marker == b"{" else b"]"
                self.pos += 1
                if self.peek() != closing:
                    stack.push(end)
                    end = closing
                    self._before_child(end)
                    continue
                self.pos += 1
            else:
                self._atom()
            while stack and self.peek() == end:
                self.pos += 1
                (end,) = stack.pop()
            if not stack:
                return
            self.take(b",")
            self._before_child(end)

    def _before_child(self, end):
        if end == b"}":
            for _ in self.string_parts():
                pass
            self.take(b":")

    def columns(self, span=None, *, ordered=True, allowed=None):
        self.pos = 0 if span is None else span.start
        parsed = {}
        last = ""
        for key, value in self.items(object_=True):
            name = self.scalar(key, BLOCK)
            require(allowed is None or name in allowed, "checks")
            require(len(parsed) < 128, "limit")
            require(name not in parsed and (not ordered or name > last), "row")
            last = name
            parsed[name] = value
        require(self.pos == (self.size if span is None else span.end), "row")
        return parsed


class ObjectOrder:
    """Sort decoded keys by Unicode code point using fixed-size disk reads."""

    def __init__(self, store, file, *, strict=False):
        self.store = store
        self.file = file
        self.end = 0
        # Retained text: a repeated key is refused. Otherwise (semantic JSON v1) the last
        # value of a repeated key replaces the earlier ones.
        self.insert = "INSERT" if strict else "INSERT OR REPLACE"
        self.strict = strict

    def compare(self, left, right):
        a, a_size = map(int, left.split(":"))
        b, b_size = map(int, right.split(":"))
        for offset in range(0, min(a_size, b_size), BLOCK):
            size = min(BLOCK, min(a_size, b_size) - offset)
            self.file.seek(a + offset)
            first = self.file.read(size)
            self.file.seek(b + offset)
            second = self.file.read(size)
            if first != second:
                return 1 if first > second else -1
        return (a_size > b_size) - (a_size < b_size)

    def index(self, row, parent):
        row.pos = parent
        for key, child in row.items(object_=True):
            resume = row.pos
            row.pos = key.start
            start = self.end
            self.file.seek(start)
            for text in row.string_parts():
                require(not self.strict or not _UNWRITTEN_TEXT.search(text), "source")
                self.end += self.file.write(text.encode("utf-8", "surrogatepass"))
            try:
                self.store.execute(
                    f"{self.insert} INTO object_items VALUES (?, ?, ?, ?)",
                    (parent, f"{start}:{self.end - start}", key.start, child.start),
                )
            except sqlite3.IntegrityError:
                raise VerificationError("source") from None
            row.pos = resume
        return row.pos

    def next(self, parent, offset, length):
        columns = "SELECT name, key_start, start FROM object_items WHERE parent=? "
        where, values = (
            ("", (parent,)) if offset < 0 else ("AND name>? ", (parent, f"{offset}:{length}"))
        )
        return self.store.execute(columns + where + "ORDER BY name LIMIT 1", values).fetchone()


def _emit_string(row, emit, errors, strict=None):
    emit(b'"')
    for text in row.string_parts():
        require(strict is None or not _UNWRITTEN_TEXT.search(text), "source")
        emit(json.dumps(text, ensure_ascii=False)[1:-1].encode("utf-8", errors))
    emit(b'"')


@dataclass
class _Strict:
    """A streamed pass reading retained text by retained_json's rules.

    ``spool`` (optional) keeps the canonical bytes the pass emits, ``size`` counts them, and
    ``candidates`` holds, for each number jsonb may have respelled (one more than the bound at
    most), its offset in that output, its emitted bytes and its writer spelling's bytes.
    """

    spool: object = None
    size: int = 0
    candidates: list = dataclass_field(default_factory=list)

    def emit(self, data):
        if self.spool is not None:
            self.spool.write(data)
        self.size += len(data)


# Retained stored text: what no writer stores. Every writer refuses U+0000 and unpaired
# surrogates before storing a body (jsonb cannot hold them), so a key or string holding one is
# no writer's text. Raw surrogates cannot reach a str decoded from UTF-8; escaped ones can.
_UNWRITTEN_TEXT = re.compile("[\x00\ud800-\udfff]")
_ESCAPED_UNWRITTEN = re.compile(r"\\u(?:0000|[dD][89a-fA-F][0-9a-fA-F]{2})")
# The same without U+0000, which a SQLite archive from before jsonb may hold (historical text).
_UNWRITTEN_SURROGATE = re.compile("[\ud800-\udfff]")
_ESCAPED_SURROGATE = re.compile(r"\\u[dD][89a-fA-F][0-9a-fA-F]{2}")
# A read-back body tries at most this many numbers both ways (2**N digests); past it, unresolved.
RESPELLING_POSITIONS = 8


def _exact_float(token):
    """A writer's float: only the exact value of a double's shortest spelling (else ValueError).

    A decimal that merely rounds to a double (1.0000000000000003 for 1.0000000000000002) is no
    text a writer produced; decoded, it would hash as the writer's body. jsonb keeps the
    shortest spelling's exact decimal value (1e-07 as 0.0000001), which is accepted.
    """
    value = float(token)
    if repr(value) == token:
        return value
    try:
        exact = math.isfinite(value) and Decimal(token) == Decimal(repr(value))
    except ArithmeticError:
        exact = False
    if not exact:
        raise ValueError("A stored number is not the value a writer's double spells")
    return value


def _unique_members(pairs):
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("A stored object repeats a member")
    return members


def _no_constant(token):
    raise ValueError(f"A stored body holds {token}")


def _written_strings(value, unwritten=_UNWRITTEN_TEXT):
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if unwritten.search(item):
                return False
        elif isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return True


def retained_json(text, *, historical=False):
    """The one strict reading of retained stored JSON text; ValueError for any other text.

    Every retained-digest check reads stored text this way before hashing or classifying it,
    the streamed canonical digest by the same rules token by token. Refused: invalid JSON
    (leading zeros, trailing content), NaN and Infinity, a floating-point token that is not
    exactly the decimal value of a double's shortest spelling, a member name repeated after
    unescaping, and a key or string holding U+0000 or an unpaired surrogate (a valid pair is a
    character). Order, whitespace, escapes and an equal decimal spelling (1.50) are values the
    writer's text could take in storage. Absent text (SQL NULL) is no document at all.

    ``historical`` accepts U+0000, which only a SQLite archive from before jsonb holds, to tell
    such a body apart from corruption; it never makes a body verified.
    """
    if text is None:
        raise ValueError("A stored body is absent")
    raw, escaped = (
        (_UNWRITTEN_SURROGATE, _ESCAPED_SURROGATE)
        if historical
        else (_UNWRITTEN_TEXT, _ESCAPED_UNWRITTEN)
    )
    if raw.search(text):
        raise ValueError("A stored body holds text no writer stores")
    value = json.loads(
        text,
        parse_float=_exact_float,
        parse_constant=_no_constant,
        object_pairs_hook=_unique_members,
    )
    if escaped.search(text) and not _written_strings(value, raw):
        raise ValueError("A stored body holds text no writer stores")
    return value


def writer_spelling(value):
    """The other value a writer may have sent for a number jsonb reads back as ``value``."""
    if type(value) is float and value == 0.0 and math.copysign(1.0, value) > 0:
        return -0.0
    if type(value) is int and abs(value) >= 10**16:
        try:
            written = float(value)
        except OverflowError:
            return None
        # json writes the float as repr(); jsonb keeps that text's exact decimal value.
        return written if Decimal(repr(written)) == value else None
    return None


def reproduced_by_respelling(body, reproduces):
    """Whether a body jsonb could have read back as ``body`` satisfies ``reproduces``.

    jsonb keeps numbers as values: a writer's ``-0.0`` reads back as ``0.0`` and a float written
    with an exponent (``1e+16``) as the integer of the same value. Each such number is tried
    both ways, every other value as read: at most 2**RESPELLING_POSITIONS - 1 alternatives.
    ``None`` when more than RESPELLING_POSITIONS numbers would have to be tried. ``body`` is
    changed while trying and restored before returning.
    """
    if (whole := writer_spelling(body)) is not None:
        return reproduces(whole)
    positions = []
    pending = [body]
    while pending:
        container = pending.pop()
        if isinstance(container, dict | list):
            members = container.items() if isinstance(container, dict) else enumerate(container)
            for key, value in members:
                if isinstance(value, dict | list):
                    pending.append(value)
                elif (written := writer_spelling(value)) is not None:
                    positions.append((container, key, value, written))
                    if len(positions) > RESPELLING_POSITIONS:
                        return None
    try:
        for choice in product((False, True), repeat=len(positions)):
            if any(choice):
                for written, (container, key, value, other) in zip(choice, positions, strict=True):
                    container[key] = other if written else value
                if reproduces(body):
                    return True
        return False
    finally:
        for container, key, value, _ in positions:
            container[key] = value


def _canonical(row, span, order, digest, policy):
    finite, errors, storage, strict = policy
    emit = digest.update
    if strict is not None:

        def emit(data):
            digest.update(data)
            strict.emit(data)

    row.pos = span.start
    with tempfile.SpooledTemporaryFile(max_size=BLOCK, dir=row.directory) as file:
        stack = SpillStack(file, CANONICAL_FRAME)
        frame = None
        while True:
            if frame is None:
                frame = _canonical_start(
                    row, order, emit, finite=finite, errors=errors, storage=storage, strict=strict
                )
            if frame is not None:
                continuation = _canonical_child(row, order, emit, frame, errors, strict)
                if continuation is not None:
                    stack.push(*continuation)
                    frame = None
                    continue
            if not stack:
                break
            frame = stack.pop()
    require(row.pos == span.end, "row")


def _canonical_start(row, order, emit, *, finite, errors, storage, strict):
    marker = row.peek()
    if marker == b"{":
        start = row.pos
        emit(marker)
        return marker, start, order.index(row, start), -1, 0
    if marker == b"[":
        row.pos += 1
        emit(marker)
        return marker, 0, 0, -1, 0
    if marker == b'"':
        _emit_string(row, emit, errors, strict)
    else:
        token = row._primitive()
        if storage and token[:1] in b"-0123456789":
            emit(_storage_number(Decimal(token.decode("ascii"))))
        elif strict is not None:
            value = _strict_number(token)
            data = compact(value)
            written = writer_spelling(value)
            if written is not None and len(strict.candidates) <= RESPELLING_POSITIONS:
                strict.candidates.append((strict.size, len(data), compact(written)))
            emit(data)
        else:
            value = json.loads(token)
            require(not finite or not isinstance(value, float) or math.isfinite(value), "source")
            emit(compact(value))
    return None


def _strict_number(token):
    try:
        return json.loads(token, parse_float=_exact_float)
    except ValueError:
        raise VerificationError("source") from None


def _canonical_child(row, order, emit, frame, errors, strict=None):
    marker, parent, end, offset, length = frame
    if marker == b"[":
        if row.peek() == b"]":
            row.pos += 1
            emit(b"]")
            return None
        if offset >= 0:
            row.take(b",")
            emit(b",")
        return marker, 0, 0, 0, 0
    child = order.next(parent, offset, length)
    if child is None:
        order.store.execute("DELETE FROM object_items WHERE parent=?", (parent,))
        row.pos = end
        emit(b"}")
        return None
    name, key, start = child
    if offset >= 0:
        emit(b",")
    row.pos = key
    _emit_string(row, emit, errors, strict)
    emit(b":")
    row.pos = start
    offset, length = map(int, name.split(":"))
    return marker, parent, end, offset, length


def _storage_number(value):
    sign, digits, exponent = value.as_tuple()
    coefficient = "".join(map(str, digits)).rstrip("0")
    if not coefficient:
        return b"0"
    return (
        f"{'-' if sign else ''}{coefficient}e{exponent + len(digits) - len(coefficient)}".encode()
    )


def _canonical_digest(row, span, store, *, finite=False, surrogate=False, storage=False):
    errors = "surrogatepass" if surrogate else "strict"
    if span.size <= BLOCK and not storage:
        try:
            data = json.dumps(
                row.scalar(span),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=not finite,
            ).encode("utf-8", errors)
        except RecursionError:
            pass
        else:
            return hashlib.sha256(data).hexdigest()
    return _streamed_digest(row, span, store, (finite, errors, storage, None))


def _streamed_digest(row, span, store, policy):
    digest = hashlib.sha256()
    with tempfile.TemporaryFile(dir=row.directory) as file:
        order = ObjectOrder(store, file, strict=policy[3] is not None)
        with store.decoded_keys.lent(order):
            try:
                _canonical(row, span, order, digest, policy)
            finally:
                store.execute("DELETE FROM object_items")
    return digest.hexdigest()


def _canonical_text(value, finite=False):
    """Every retained digest's text: sorted keys, no whitespace, non-ASCII kept."""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=not finite
    )


def _value_digest(value, finite):
    return hashlib.sha256(_canonical_text(value, finite).encode("utf-8")).hexdigest()


def canonical_digest(value):
    """SHA-256 of _canonical_text: payload_hash, body_digest and content_hash alike."""
    return _value_digest(value, False)


# A candidate's place in the canonical text while it is serialized once. Writer text holds no
# U+0000 (retained_json refuses it), so the marker cannot collide with a value.
_MARK = re.compile(r'"\\u0000([0-9]+)\\u0000"')


def _alternative_match(pieces, expected):
    """Whether hashing ``pieces`` with any writer choice but the all-direct one gives ``expected``.

    ``pieces`` yields ``(data, None)`` for canonical bytes and ``(direct, written)`` at each
    candidate, in output order. One pass keeps one hash state per choice made so far (at most
    2**RESPELLING_POSITIONS): each candidate splits every state in two, and every other piece
    updates each state once. Nothing but those states and the current piece is held.
    """
    states = [(hashlib.sha256(), False)]
    for data, written in pieces:
        if written is not None:
            split = []
            for state, _ in states:
                other = state.copy()
                other.update(written)
                split.append((other, True))
            for state, _ in states:
                state.update(data)
            states.extend(split)
        else:
            for state, _ in states:
                state.update(data)
    return any(respelled and state.hexdigest() == expected for state, respelled in states)


def respelled_digest_match(body, expected):
    """Whether a bounded writer spelling of jsonb's numbers in ``body`` gives ``expected``.

    The same alternatives as reproduced_by_respelling, for the digest every retained check uses
    (SHA-256 of _canonical_text). The body is serialized once, split at its candidate numbers;
    each alternative only rehashes those bytes. None past RESPELLING_POSITIONS candidates.
    """
    if (whole := writer_spelling(body)) is not None:
        return _value_digest(whole, False) == expected
    positions = []
    pending = [body]
    while pending:
        container = pending.pop()
        if isinstance(container, dict | list):
            members = container.items() if isinstance(container, dict) else enumerate(container)
            for key, value in members:
                if isinstance(value, dict | list):
                    pending.append(value)
                elif (written := writer_spelling(value)) is not None:
                    positions.append((container, key, value, written))
                    if len(positions) > RESPELLING_POSITIONS:
                        return None
    if not positions:
        return False
    try:
        for index, (container, key, _, _) in enumerate(positions):
            container[key] = f"\x00{index}\x00"
        parts = _MARK.split(_canonical_text(body))
    finally:
        for container, key, value, _ in positions:
            container[key] = value
    segments = [part.encode("utf-8") for part in parts[::2]]
    tokens = [
        (compact(positions[int(index)][2]), compact(positions[int(index)][3]))
        for index in parts[1::2]
    ]
    pieces = [(segments[0], None)]
    for token, segment in zip(tokens, segments[1:], strict=True):
        pieces.extend((token, (segment, None)))
    return _alternative_match(pieces, expected)


def _spooled_match(spool, size, candidates, expected):
    """respelled_digest_match over a streamed pass's spooled canonical bytes, read once."""
    return _alternative_match(_spool_pieces(spool, size, candidates), expected)


def _spool_pieces(spool, size, candidates):
    """The spool's canonical bytes in BLOCK-sized pieces, split at each candidate number."""
    position = 0
    for offset, length, written in [*candidates, (size, 0, None)]:
        spool.seek(position)
        while position < offset:
            data = spool.read(min(BLOCK, offset - position))
            require(data, "io")
            position += len(data)
            yield data, None
        if written is not None:
            yield spool.read(length), written
            position += length


def _retained_value(row, span):
    """retained_json of an inline body; None when it nests too deep to decode here."""
    try:
        return retained_json(row.data(span, BLOCK).decode("utf-8"))
    except RecursionError:
        return None
    except ValueError:
        raise VerificationError("source") from None


def retained_digest(row, span, store, *, finite=False):
    """The canonical digest of retained stored text read the one strict way (`source` if not)."""
    if span.size <= BLOCK and (value := _retained_value(row, span)) is not None:
        return _value_digest(value, finite)
    return _streamed_digest(row, span, store, (finite, "strict", False, _Strict()))


def retained_match(row, span, store, expected, *, finite=False, respells=False):
    """Whether retained text reproduces ``expected``: False directly, True after respelling.

    With ``respells`` (a jsonb column), a direct miss tries the bounded writer alternatives;
    only a matching digest passes. Anything else is `source`.
    """
    if span.size <= BLOCK and (value := _retained_value(row, span)) is not None:
        if _value_digest(value, finite) == expected:
            return False
        require(respells and respelled_digest_match(value, expected) is True, "source")
        return True
    # One streamed pass spools its canonical bytes; the alternatives rehash them.
    with tempfile.TemporaryFile(dir=row.directory) as spool:
        strict = _Strict(spool)
        if _streamed_digest(row, span, store, (finite, "strict", False, strict)) == expected:
            return False
        candidates = strict.candidates
        require(respells and 0 < len(candidates) <= RESPELLING_POSITIONS, "source")
        require(_spooled_match(spool, strict.size, candidates, expected), "source")
    return True


def _date(value):
    return isinstance(value, str) and date.fromisoformat(value).isoformat() == value


def _uuid(value):
    return isinstance(value, str) and str(UUID(value)) == value


def _decimal(value, column):
    if not isinstance(value, str):
        return False
    if value in ("NaN", "Infinity", "-Infinity"):
        return True
    scale = column["scale"]
    pattern = r"-?(?:0|[1-9][0-9]*)" + (rf"\.[0-9]{{{scale}}}" if scale else "")
    return re.fullmatch(pattern, value) and len(value.lstrip("-").replace(".", "")) <= (
        column["precision"]
        + int(column["precision"] == scale and value.lstrip("-").startswith("0."))
    )


def _typed(value, column):
    kind = column["type"]
    if kind == "decimal":
        return _decimal(value, column)
    if kind == "timestamp":
        return _timestamp(value)
    if kind == "date":
        return _date(value)
    if kind == "uuid":
        return _uuid(value)
    if kind == "integer":
        return type(value) is int and -(1 << 63) <= value < 1 << 63
    if kind == "boolean":
        return type(value) is bool
    if kind == "float":
        return (
            type(value) is float
            and math.isfinite(value)
            or value in ("NaN", "Infinity", "-Infinity")
        )
    return False


@dataclass(frozen=True)
class Body:
    identifier: int
    size: int
    digest: str


@dataclass
class Totals:
    rows: int = 0
    garmin_originals_unavailable: int = 0
    apple_uploads_unavailable: int = 0
    webhook_originals_unavailable: int = 0
    unfinished_plugin_streams: int = 0
    incomplete_plugin_receipts: int = 0
    daily_rows: int = 0
    # Records whose digest only a bounded writer spelling of jsonb's numbers reproduced.
    respelled: int = 0


class DecodedKeys:
    """The index's one `decoded_key` collation; each canonical digest lends it its key order.

    SQLite refuses to replace a collation while any statement on the connection is still
    stepping, as the webhook batch and item walks are when they digest an element. So the
    collation is registered once, when the index opens, and never replaced.
    """

    def __init__(self):
        self.order = None

    def __call__(self, left, right):
        if self.order is None:
            return (left > right) - (left < right)
        return self.order.compare(left, right)

    @contextmanager
    def lent(self, order):
        previous, self.order = self.order, order
        try:
            yield
        finally:
            self.order = previous


class Index(sqlite3.Connection):
    """The verifier's private disk index."""

    decoded_keys: DecodedKeys


def _index(directory, free):
    # Created here, exclusively and private, whatever the process's umask: SQLite would create
    # it with the mask's mode, or open a file already at this name. (Windows has no NOFOLLOW.)
    path = Path(directory) / "index"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    os.close(os.open(path, flags, 0o600))
    db = sqlite3.connect(path, factory=Index)
    try:
        db.decoded_keys = DecodedKeys()
        db.create_collation("decoded_key", db.decoded_keys)
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA cache_size=-4096")
        db.execute("PRAGMA temp_store=FILE")
        db.execute(f"PRAGMA max_page_count={min(free // 8192, 2**31 - 1)}")
        db.executescript("""
            CREATE TABLE keys (kind TEXT, key BLOB, PRIMARY KEY (kind, key)) WITHOUT ROWID;
            CREATE TABLE refs (kind TEXT, key BLOB, PRIMARY KEY (kind, key)) WITHOUT ROWID;
            CREATE TABLE checked_refs (
                kind TEXT, key BLOB, code TEXT, PRIMARY KEY (kind, key, code)
            ) WITHOUT ROWID;
            CREATE TABLE bodies (id INTEGER PRIMARY KEY, size INTEGER, digest TEXT, parts INTEGER);
            CREATE TABLE spans (
                segment TEXT, offset INTEGER, size INTEGER, id INTEGER, part INTEGER, digest TEXT,
                PRIMARY KEY (segment, offset, size, id)
            ) WITHOUT ROWID;
            CREATE UNIQUE INDEX body_parts ON spans (id, part);
            CREATE TABLE receipts (
                id TEXT PRIMARY KEY, owner TEXT, channel TEXT, size INTEGER, digest TEXT,
                complete INTEGER
            ) WITHOUT ROWID;
            CREATE TABLE chunks (
                id TEXT, ordinal INTEGER, owner TEXT, channel TEXT, body INTEGER,
                PRIMARY KEY (id, ordinal)
            ) WITHOUT ROWID;
            CREATE TABLE object_items (
                parent INTEGER, name TEXT COLLATE decoded_key, key_start INTEGER,
                start INTEGER,
                PRIMARY KEY (parent, name)
            ) WITHOUT ROWID;
            CREATE TABLE apple_members (
                package INTEGER, position INTEGER, kind TEXT,
                PRIMARY KEY (package, position)
            ) WITHOUT ROWID;
            CREATE TABLE coverage_physical (
                key BLOB, source TEXT, PRIMARY KEY (key, source)
            ) WITHOUT ROWID;
            CREATE TABLE webhook_batches (
                digest TEXT PRIMARY KEY, elements INTEGER, body INTEGER, size INTEGER
            ) WITHOUT ROWID;
            CREATE TABLE webhook_items (
                batch TEXT, ordinal INTEGER, element TEXT, PRIMARY KEY (batch, ordinal)
            ) WITHOUT ROWID;
            CREATE TABLE webhook_notifications (
                element TEXT PRIMARY KEY, exact TEXT, stored TEXT
            ) WITHOUT ROWID;
            CREATE TABLE projection_receipt_labels (
                binding BLOB PRIMARY KEY, labels BLOB
            ) WITHOUT ROWID;
            CREATE TABLE projection_ledgers (
                kind TEXT, key TEXT, row_id TEXT, binding BLOB, PRIMARY KEY (kind, key)
            ) WITHOUT ROWID;
            CREATE TABLE raw_recovery (
                kind TEXT, key BLOB, rows INTEGER, PRIMARY KEY (kind, key)
            ) WITHOUT ROWID;
        """)
        return db
    except BaseException:
        db.close()
        raise


def _key_kind(table, names):
    return table + "/" + ",".join(names)


def _foreign_targets(tables):
    targets = defaultdict(set)
    for table in tables.values():
        for key in table.foreign:
            targets[key["target_table"]].add(tuple(key["target_columns"]))
    return targets


def _ref(db, kind, value):
    db.execute("INSERT OR IGNORE INTO refs VALUES (?, ?)", (kind, compact(value)))


def _key(db, kind, values, *, unique=False):
    result = db.execute("INSERT OR IGNORE INTO keys VALUES (?, ?)", (kind, compact(values)))
    require(not unique or result.rowcount == 1, "pk")


def _checked_ref(db, kind, value, code):
    db.execute("INSERT OR IGNORE INTO checked_refs VALUES (?, ?, ?)", (kind, compact(value), code))


def _column_type(row, span, column, sql_null):
    kind = column["type"]
    row.pos = span.start
    marker = row.peek()
    is_null = marker == b"n"
    if kind in JSON_TYPES:
        require(not sql_null or (column["nullable"] and is_null), "row")
        return
    require(not sql_null, "row")
    if is_null:
        require(column["nullable"], "row")
    elif kind == "text":
        require(marker == b'"', "row")
    elif kind == "bytes":
        require(marker == b"{", "body")
    else:
        require(_typed(row.scalar(span), column), "row")


class TableRow:
    def __init__(self, row, table):
        self.row = row
        self.table = table
        self.spans = row.columns()
        null_marker = self.spans.pop("$sql_null", None)
        sql_null = row.scalar(null_marker, BLOCK) if null_marker else []
        require(
            isinstance(sql_null, list) and all(isinstance(item, str) for item in sql_null), "row"
        )
        require(sql_null == sorted(set(sql_null)) and (null_marker is None or sql_null), "row")
        require(
            self.spans.keys() == table.columns.keys() and set(sql_null) <= self.spans.keys(), "row"
        )
        self.bodies = {}
        self.sql_null = set(sql_null)
        for name, column in table.columns.items():
            _column_type(row, self.spans[name], column, name in self.sql_null)

    def get(self, name):
        return self.row.scalar(self.spans[name], BLOCK)

    def logical_digest(self):
        digest = hashlib.sha256()
        start = 0
        for name, body in sorted(self.bodies.items(), key=lambda item: self.spans[item[0]].start):
            span = self.spans[name]
            for data in self.row.blocks(Span(start, span.start)):
                digest.update(data)
            digest.update(compact({"$bytes": {"size": body.size, "sha256": body.digest}}))
            start = span.end
        for data in self.row.blocks(Span(start, self.row.size)):
            digest.update(data)
        return int.from_bytes(digest.digest(), "big")


def _body_parts(token):
    if fields(token, "$body"):
        part = token["$body"]
        require(fields(part, "segment offset size sha256"), "body")
        return [part], part["size"], part["sha256"]
    require(fields(token, "$body_parts size sha256"), "body")
    parts = token["$body_parts"]
    require(isinstance(parts, list) and 2 <= len(parts) <= MAX_MEMBERS, "body")
    return parts, token["size"], token["sha256"]


def _store_body(db, token, segments):
    parts, size, digest = _body_parts(token)
    require(counter(size) and digest_text(digest), "body")
    body = db.execute(
        "INSERT INTO bodies (size, digest, parts) VALUES (?, ?, ?)", (size, digest, len(parts))
    ).lastrowid
    total = 0
    previous = None
    for ordinal, part in enumerate(parts):
        require(fields(part, "segment offset size sha256"), "body")
        segment, offset, length, checksum = (
            part[key] for key in ("segment", "offset", "size", "sha256")
        )
        require(
            isinstance(segment, str)
            and segment in segments
            and counter(offset)
            and counter(length)
            and digest_text(checksum),
            "body",
        )
        index, capacity = segments[segment]
        require(offset + length <= capacity and (length > 0 or len(parts) == 1), "body")
        if previous is not None:
            require(index == previous + 1 and offset == 0, "body")
        if ordinal + 1 < len(parts):
            require(offset + length == capacity, "body")
        previous = index
        db.execute(
            "INSERT INTO spans VALUES (?, ?, ?, ?, ?, ?)",
            (segment, offset, length, body, ordinal, checksum),
        )
        total += length
    require(total == size, "body")
    return Body(body, size, digest)


BODY_DIGESTS = {
    "raw_api_responses": ("body", "body_sha256", "body_size"),
    "apple_payloads": ("body", "body_sha256", "body_size"),
    "garmin_activity_files": ("body", "sha256", "size"),
    "raw_health_data_rejections": ("element_json", "element_sha256", None),
    "webhook_events": ("raw_body", "payload_hash", None),
    "plugin_payload_chunks": ("body", "sha256", "size_bytes"),
}
CANONICAL_DIGESTS = {
    "raw_health_data": ("raw_json", "payload_hash"),
    "raw_health_data_versions": ("raw_json", "payload_hash"),
    "apple_raw_records": ("body", "body_sha256"),
    "garmin_raw_records": ("body", "body_sha256"),
    "plugin_records": ("body", "content_hash"),
}
# Stored as jsonb, which respells a writer's -0.0 and 1e+16; plugin bodies are json (kept text).
JSONB_RECORDS = frozenset(
    {"raw_health_data", "raw_health_data_versions", "apple_raw_records", "garmin_raw_records"}
)
GARMIN_PLACEHOLDERS = {
    (len(data), hashlib.sha256(data).hexdigest())
    for data in (b"[redacted: garmin bearer token]", b"[garmin activity file: metadata only]")
}
GARMIN_TOKEN_METADATA = {"id", "fetched_at", "status_code", "body_size", "body_sha256"}
FIT_TABLES = {
    "raw_health_data",
    "raw_health_data_versions",
    "raw_health_data_events",
    "raw_health_data_identity",
    "raw_health_data_supersessions",
    "raw_source_chains",
    "raw_source_chain_events",
    "raw_source_devices",
    "raw_source_pairs",
    "raw_source_agreements",
    "raw_source_sightings",
    "identity_reconcile_state",
    "identity_deferred_deletions",
    "raw_health_data_pending_misses",
}
LOCATION_TABLES = (
    FIT_TABLES
    | WHOLE_LOCATION
    | {
        QUARANTINE,
        "distance",
        "energy_expenditure",
        "exercise_sessions",
        "garmin_activity_file_results",
        "heart_rate",
        "heart_rate_variability",
        "oxygen_saturation",
        "plugin_legacy_archives",
        "plugin_observations",
        "plugin_projection_outputs",
        "plugin_records",
        "raw_health_data_seen",
        "respiratory_rate",
        "resting_heart_rate",
        "scalar_metrics",
        "sleep_sessions",
        "steps",
        "temperature",
        "vo2_max",
        "weight",
    }
)


POSITION_FIELDS = {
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
    "webhook_batch_items": ("raw_json",),
    "webhook_notifications": ("raw_json", "raw_body"),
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


def _position_key(token: bytes) -> str:
    if len(token) <= _MAX_KEY:
        try:
            return json.loads(b'"' + token + b'"')
        except (ValueError, UnicodeError):
            pass
    return ""


class PositionScan:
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
        self.field = _position_key(self.token)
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


def _fit_digest(row, span):
    parsed = row.columns(span, ordered=False)
    require("garminFitFile" in parsed, "source")
    file = row.columns(parsed["garminFitFile"], ordered=False)
    require({"body", "encoding", "sha256"} <= file.keys(), "source")
    expected = row.scalar(file["sha256"], BLOCK)
    require(digest_text(expected) and row.scalar(file["encoding"], BLOCK) == "base64", "source")
    digest = hashlib.sha256()
    row.pos = file["body"].start
    tail = b""
    padded = False
    for chunk in row.string_parts():
        if not chunk:
            continue
        require(not padded, "source")
        data = tail + chunk.encode("ascii")
        aligned = len(data) - len(data) % 4
        text, tail = data[:aligned], data[aligned:]
        digest.update(base64.b64decode(text, validate=True))
        padded = b"=" in text
    require(not tail and digest.hexdigest() == expected, "source")
    return expected


def _evidence(db, row, totals, scope):
    name = row.table.name
    if name in BODY_DIGESTS:
        column, stored, length = BODY_DIGESTS[name]
        if (body := row.bodies.get(column)) is not None:
            require(
                body.digest == row.get(stored) and (length is None or body.size == row.get(length)),
                "source",
            )
    if name in {"webhook_events", "webhook_batch_items", "webhook_notifications"}:
        _webhook_evidence(db, row, totals)
    if name in CANONICAL_DIGESTS:
        column, stored = CANONICAL_DIGESTS[name]
        expected = row.get(stored)
        require(digest_text(expected), "source")
        if retained_match(
            row.row,
            row.spans[column],
            db,
            expected,
            finite=name == "plugin_records",
            respells=name in JSONB_RECORDS,
        ):
            totals.respelled += 1
    if name == "garmin_api_responses":
        _garmin_exchange(row, totals)
    if name == "apple_import_packages":
        _apple_package(db, row)
        totals.apple_uploads_unavailable += 1
    if name == "apple_import_package_members":
        _apple_member(db, row)
    if name == "plugin_webhook_deliveries":
        require(row.get("status") not in {"nonce", "pending"}, "scope")
    _fit_scope(db, row, scope)


def _webhook_evidence(db, row, totals):
    if row.table.name == "webhook_events":
        digest, count = row.get("payload_hash"), row.get("element_count")
        require(digest_text(digest) and counter(count), "source")
        body = row.bodies.get("raw_body")
        if body is None:
            require("raw_json" not in row.sql_null, "source")
            totals.webhook_originals_unavailable += 1
        db.execute(
            "INSERT INTO webhook_batches VALUES (?, ?, ?, ?)",
            (digest, count, body.identifier if body else None, body.size if body else None),
        )
    elif row.table.name == "webhook_batch_items":
        db.execute(
            "INSERT INTO webhook_items VALUES (?, ?, ?)",
            (row.get("batch_hash"), row.get("ordinal"), row.get("element_hash")),
        )
    else:
        element = row.get("element_hash")
        require(digest_text(element), "source")
        exact = stored = None
        if "raw_json" in row.sql_null:
            require(not row.get("is_valid"), "source")
        else:
            span = row.spans["raw_json"]
            exact = retained_digest(row.row, span, db)
            stored = _canonical_digest(row.row, span, db, surrogate=True, storage=True)
        db.execute("INSERT INTO webhook_notifications VALUES (?, ?, ?)", (element, exact, stored))


def _webhook_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


def _webhook_elements(archive, db, body, directory):
    require(body.size <= WEBHOOK_BODY_BYTES, "limit")
    try:
        payload = json.loads(
            b"".join(_body_blocks(archive, db, body)), object_pairs_hook=_webhook_object
        )
    except (ValueError, RecursionError, OverflowError):
        yield hashlib.sha256(f"unparsed:{body.digest}".encode()).hexdigest(), None
        return
    for item in payload if isinstance(payload, list) else [payload]:
        data = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        raw = data.encode("utf-8", "surrogatepass")
        digest = hashlib.sha256(raw).hexdigest()
        stored = None
        if _webhook_storable(item):
            row = JsonRow(io.BytesIO(raw), len(raw), directory)
            stored = _canonical_digest(row, Span(0, len(raw)), db, storage=True)
        yield digest, stored


def _webhook_storable(value):
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str) and re.search(r"[\x00\ud800-\udfff]", item):
            return False
        if isinstance(item, float) and not math.isfinite(item):
            return False
        if isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return True


def _webhook_batches(archive, db, directory):
    for digest, declared, body, size in db.execute("SELECT * FROM webhook_batches"):
        items = db.execute(
            "SELECT i.ordinal, i.element, n.stored FROM webhook_items i "
            "JOIN webhook_notifications n ON n.element=i.element "
            "WHERE i.batch=? ORDER BY i.ordinal",
            (digest,),
        )
        count = 0
        if body is None or not declared:
            for count, (ordinal, _, _) in enumerate(items, 1):
                require(ordinal == count, "source")
        else:
            originals = _webhook_elements(archive, db, Body(body, size, digest), directory)
            for count, (item, original) in enumerate(zip_longest(items, originals), 1):
                require(
                    item is not None and original is not None and item == (count, *original),
                    "source",
                )
                _key(db, "webhook_original", [item[1]])
        require(count == declared, "source")
    for element, exact in db.execute("SELECT element, exact FROM webhook_notifications"):
        if exact is not None and exact != element:
            require(
                db.execute(
                    "SELECT 1 FROM keys WHERE kind='webhook_original' AND key=?",
                    (compact([element]),),
                ).fetchone()
                is not None,
                "source",
            )


def _apple_member(db, row):
    kind, position = row.get("kind"), row.get("position")
    require(
        kind in {"main", "route", "ecg", "other"}
        and all(
            counter(value)
            for value in (position, row.get("compressed_size"), row.get("uncompressed_size"))
        ),
        "source",
    )
    saved = db.execute(
        "INSERT OR IGNORE INTO apple_members VALUES (?, ?, ?)",
        (row.get("package_id"), position, kind),
    )
    require(saved.rowcount == 1, "source")


def _apple_package(db, row):
    status, format_, total, listed = (
        row.get(key) for key in ("member_list", "format", "member_count", "members_listed")
    )
    require(
        digest_text(row.get("sha256")) and counter(row.get("byte_size")) and counter(listed),
        "source",
    )
    actual, last, main, last_main = db.execute(
        "SELECT count(*), max(position), count(CASE WHEN kind='main' THEN 1 END), "
        "max(CASE WHEN kind='main' THEN position END) FROM apple_members WHERE package=?",
        (row.get("id"),),
    ).fetchone()
    require(listed == actual and main <= 1, "source")
    if status in {"complete", "capped"}:
        require(format_ == "zip" and counter(total), "source")
        skipped = row.get("skipped_members")
        require(
            fields(skipped, "route ecg other")
            and all(counter(count) for count in skipped.values()),
            "source",
        )
        observed = dict(
            db.execute(
                "SELECT kind, count(*) FROM apple_members "
                "WHERE package=? AND kind!='main' GROUP BY kind",
                (row.get("id"),),
            )
        )
        require(
            all(observed.get(kind, 0) <= count for kind, count in skipped.items())
            and total - sum(skipped.values()) in {main, 1}
            and (status != "complete" or total - sum(skipped.values()) == main),
            "source",
        )
        if status == "complete":
            require(total == listed and (last is None or last == listed - 1), "source")
        else:
            require(total >= listed and total > 0 and (last is None or last < total), "source")
            if last is not None and last != listed - 1:
                require(last == last_main, "source")
                earlier = db.execute(
                    "SELECT max(position) FROM apple_members WHERE package=? AND position<?",
                    (row.get("id"), last),
                ).fetchone()[0]
                require(earlier is None or earlier == listed - 2, "source")
            elif total == listed:
                require(main == 1 and last == last_main, "source")
    else:
        require(
            total is None
            and not listed
            and (
                (format_, status) == ("xml", "none")
                or format_ == "zip"
                and status in {"unreadable", "too_large"}
            ),
            "source",
        )


def _garmin_exchange(row, totals):
    size, digest, kind = (row.get(key) for key in ("body_size", "body_sha256", "kind"))
    require(counter(size) and digest_text(digest), "source")
    if kind is None:
        for key in row.spans.keys() - GARMIN_TOKEN_METADATA - {"body"}:
            require(row.get(key) is None, "scope")
        require("body" not in row.bodies, "scope")
    else:
        require(kind and kind != "token", "scope")
        require(_garmin_request_digest(row) == row.get("request_sha256"), "source")
        body = row.bodies.get("body")
        require(body is not None, "source")
        if (body.size, body.digest) not in GARMIN_PLACEHOLDERS:
            require((body.size, body.digest) == (size, digest), "source")
            return
    totals.garmin_originals_unavailable += 1


def _garmin_request_digest(row):
    digest = hashlib.sha256()
    for column, separator in (("method", b""), ("path", b" "), ("query", b"?")):
        span = row.spans[column]
        row.row.pos = span.start
        if column == "query" and (row.row.peek() == b"n" or span.size == 2):
            continue
        require(row.row.peek() == b'"', "source")
        digest.update(separator)
        for text in row.row.string_parts():
            digest.update(text.encode())
    return digest.hexdigest()


def _fit_scope(db, row, scope):
    name = row.table.name
    omit = scope.options["omit_gps_files_and_tracks"]
    if name in FIT_TABLES and row.get("data_type") == "garmin-fit-file":
        require(not omit, "scope")
        if name in CANONICAL_DIGESTS:
            digest = _fit_digest(row.row, row.spans["raw_json"])
            _key(db, "fit_history", [digest])
            if name == "raw_health_data":
                _key(db, "fit_manual", [digest])
                _key(db, "fit_track", [digest])
    if name == "garmin_activity_files":
        _key(db, "fit_history", [row.get("sha256")])
        _key(db, "fit_track", [row.get("sha256")])
    if name in ("garmin_tracks", "garmin_track_sessions"):
        role = "fit_history"
        if scope.replay:
            role = "fit_manual" if name == "garmin_track_sessions" else "fit_track"
        _checked_ref(db, role, [row.get("source_sha256")], "source")
    if name == "garmin_activity_file_results" and omit:
        require(row.get("file_id") is None, "scope")
    if name == "scalar_metrics" and omit:
        require(
            row.get("data_type") != "garmin-fit-file"
            or row.get("provider") not in {"GOOGLE", "GARMIN", "FIT"},
            "scope",
        )


def _plugin_receipt(db, row, totals):
    name = row.table.name
    if name == "plugin_payloads":
        stream = row.get("stream_id")
        size, digest, complete = (row.get(key) for key in ("body_size", "body_sha256", "complete"))
        require(counter(size) and digest_text(digest), "source")
        body = row.bodies.get("body")
        if stream is None:
            require(body is not None and (body.size, body.digest) == (size, digest), "source")
        else:
            require(body is None and stream == row.get("id"), "source")
            require(
                db.execute(
                    "INSERT OR IGNORE INTO receipts VALUES (?, ?, ?, ?, ?, ?)",
                    (stream, row.get("plugin_id"), row.get("channel"), size, digest, complete),
                ).rowcount
                == 1,
                "source",
            )
        totals.incomplete_plugin_receipts += not complete
    elif name == "plugin_payload_chunks":
        stream, ordinal, owner, channel = (
            row.get(key) for key in ("stream_id", "ordinal", "plugin_id", "channel")
        )
        require(counter(ordinal), "source")
        db.execute(
            "INSERT INTO chunks VALUES (?, ?, ?, ?, ?)",
            (stream, ordinal, owner, channel, row.bodies["body"].identifier),
        )


def _row_keys(db, row, targets):
    table = row.table
    for names in targets | ({table.primary} if table.primary else set()):
        values = [row.get(name) for name in names]
        if all(value is not None for value in values):
            _key(db, _key_kind(table.name, names), values, unique=names == table.primary)
    for key in table.foreign:
        values = [row.get(name) for name in key["columns"]]
        if all(value is not None for value in values):
            _ref(db, _key_kind(key["target_table"], key["target_columns"]), values)
    if (
        table.name == "raw_health_data_rejections"
        and (response := row.get("response_id")) is not None
    ):
        _ref(db, "raw_api_responses/id", [response])


LEGACY = {
    ("record", "raw_health_data"): "payload_hash",
    ("record", "raw_health_data_versions"): "payload_hash",
    ("record", "garmin_raw_records"): "body_sha256",
    ("record", "apple_raw_records"): "body_sha256",
    ("payload", "garmin_activity_files"): "sha256",
}


def _legacy_keys(db, row):
    name = row.table.name
    if stored := LEGACY.get(("payload" if name == "garmin_activity_files" else "record", name)):
        key = str(row.get("id"))
        digest = row.get(stored)
        _key(
            db,
            "legacy/" + name,
            [key.replace("-", "") if name == "raw_health_data" else key, digest],
        )
        if name == "raw_health_data_versions":
            _key(db, "legacy/raw_health_data", [row.get("raw_id").replace("-", ""), digest])
    if name == "plugin_legacy_archives":
        role = row.get("evidence_type")
        name, key, digest = (
            row.get(field) for field in ("legacy_table", "legacy_pk", "content_hash")
        )
        require(
            (role, name) in LEGACY
            and digest_text(digest)
            and digest_text(row.get("verified_sha256"))
            and counter(row.get("verified_count")),
            "source",
        )
        _ref(
            db,
            "legacy/" + name,
            [key.replace("-", "") if name == "raw_health_data" else key, digest],
        )
        _key(
            db,
            "record_binding",
            [
                row.get(field)
                for field in (
                    "plugin_id",
                    "canonical_record_id",
                    "channel",
                    "kind",
                    "source_key",
                    "content_hash",
                )
            ],
        )
    elif name == "plugin_records":
        binding = [
            row.get(field)
            for field in ("plugin_id", "id", "channel", "kind", "source_key", "content_hash")
        ]
        _key(db, "record_binding", binding)
        label = row.get("source_name")
        if not label:
            device = row.row.scalar(row.spans["device"], PROJECTION_BYTES)
            if isinstance(device, dict):
                label = device.get("name") or device.get("model")
        labels = [label if _projection_text(label, 255) else None, row.get("source_timezone")]
        db.execute(
            "INSERT INTO projection_receipt_labels VALUES (?, ?)",
            (compact(binding), compact(labels)),
        )


@dataclass(frozen=True)
class ReadScope:
    options: dict
    context: dict
    replay: bool
    limits: dict
    targets: dict
    residual: dict


def _body_blocks(archive, db, body):
    for name, offset, length in db.execute(
        "SELECT segment, offset, size FROM spans WHERE id=? ORDER BY part", (body.identifier,)
    ):
        entry = archive.entries[name]
        require(entry.method == 0 and offset + length <= entry.size, "body")
        archive.file.seek(entry.offset + offset)
        while length:
            data = archive.file.read(min(length, BLOCK))
            require(data, "body")
            length -= len(data)
            yield data


def _residual_row(archive, db, row, scope):
    name = row.table.name
    if not scope.options["omit_gps_files_and_tracks"]:
        return
    # The producer inventories regular projections before adding retained-only tables.
    if name == "plugin_projection_outputs" and not scope.options["derived"]:
        return
    for field in POSITION_FIELDS.get(name, ()):
        if field in row.bodies:
            blocks = _body_blocks(archive, db, row.bodies[field])
        elif field in row.spans and row.table.columns[field]["type"] in JSON_TYPES:
            blocks = row.row.blocks(row.spans[field])
        else:
            continue
        scan = PositionScan()
        if any(map(scan.feed, blocks)):
            scope.residual[name] += 1
            break


def _read_table(archive, db, table, directory, scope, totals):
    segments = {
        name: (index, archive.entries[name].size)
        for index, name in enumerate(name for name in table.members if name.endswith(".bin"))
    }
    count = digest = 0
    for name in table.members:
        if name in segments:
            continue
        part_count = 0
        for line, size in _lines(archive.blocks(name), directory):
            count += 1
            part_count += 1
            require(count <= table.count, "table_digest")
            row = TableRow(JsonRow(line, size, directory), table)
            for column, span in row.spans.items():
                if (
                    table.columns[column]["type"] == "bytes"
                    and row.row.data(Span(span.start, span.start + 1), 1) != b"n"
                ):
                    row.bodies[column] = _store_body(
                        db, row.row.scalar(span, METADATA_BYTES), segments
                    )
            _row_keys(db, row, scope.targets.get(table.name, set()))
            _evidence(db, row, totals, scope)
            _residual_row(archive, db, row, scope)
            _plugin_receipt(db, row, totals)
            if table.name in NORMALIZED:
                _physical_quarantine(db, row)
                _projection_target(db, row, scope)
            elif table.name == "plugin_projection_outputs":
                _projection_ledger(db, row, scope)
            if scope.replay:
                _legacy_keys(db, row)
                _physical_rebuild(db, row)
                if table.name == "raw_health_data" and not scope.options["derived"]:
                    _raw_recovery(db, row)
            digest = (digest + row.logical_digest()) % MODULUS
        require(
            part_count > 0 and (archive.entries[name].size <= PART_BYTES or part_count == 1), "row"
        )
    require((count, f"{digest:064x}") == (table.count, table.digest), "table_digest")
    totals.rows += count


class Segment:
    def __init__(self, blocks):
        self.blocks = iter(blocks)
        self.block = b""
        self.pos = 0

    def consume(self, size, whole):
        digest = hashlib.sha256()
        while size:
            if self.pos == len(self.block):
                self.block = next(self.blocks, b"")
                self.pos = 0
            length = min(size, len(self.block) - self.pos)
            require(length > 0, "body")
            data = self.block[self.pos : self.pos + length]
            digest.update(data)
            whole.update(data)
            self.pos += length
            size -= length
        return digest.hexdigest()

    def finish(self):
        require(self.pos == len(self.block) and all(not block for block in self.blocks), "body")


def _scan_segment(archive, db, name, pending):
    segment = Segment(archive.blocks(name))
    offset, count = 0, 0
    for start, size, body, part, digest, entire, parts in db.execute(
        "SELECT s.offset, s.size, s.id, s.part, s.digest, b.digest, b.parts "
        "FROM spans s JOIN bodies b ON b.id=s.id WHERE segment=? ORDER BY s.offset, s.size, s.id",
        (name,),
    ):
        require(start == offset, "body")
        count += 1
        if not part:
            whole = hashlib.sha256()
        else:
            require(pending is not None and pending[:2] == (body, part), "body")
            whole = pending[2]
            pending = None
        require(segment.consume(size, whole) == digest, "body")
        offset += size
        if part + 1 == parts:
            require(whole.hexdigest() == entire, "body")
        else:
            require(pending is None, "body")
            pending = (body, part + 1, whole)
    require(count and offset == archive.entries[name].size, "body")
    segment.finish()
    return pending


def _binary_members(archive, db, tables):
    for table in tables.values():
        pending = None
        for name in table.members:
            if name.endswith(".bin"):
                pending = _scan_segment(archive, db, name, pending)
        require(pending is None, "body")


def _repeat_body(archive, db, body, digest):
    size = 0
    for name, offset, length, expected in db.execute(
        "SELECT segment, offset, size, digest FROM spans WHERE id=? ORDER BY part", (body,)
    ):
        entry = archive.entries[name]
        require(entry.method == 0 and offset + length <= entry.size, "body")
        archive.file.seek(entry.offset + offset)
        size += length
        part = hashlib.sha256()
        while length:
            data = archive.file.read(min(length, BLOCK))
            require(data, "body")
            digest.update(data)
            part.update(data)
            length -= len(data)
        require(part.hexdigest() == expected, "body")
    return size


def _streams(archive, db, totals):
    streams = db.execute(
        "SELECT id, owner, channel, size, digest FROM receipts "
        "UNION ALL SELECT id, owner, channel, NULL, NULL FROM chunks c WHERE ordinal=0 "
        "AND NOT EXISTS (SELECT 1 FROM receipts r WHERE r.id=c.id)"
    )
    for stream, owner, channel, size, checksum in streams:
        digest, actual = hashlib.sha256(), 0
        for index, (ordinal, chunk_owner, chunk_channel, body) in enumerate(
            db.execute(
                "SELECT ordinal, owner, channel, body FROM chunks WHERE id=? ORDER BY ordinal",
                (stream,),
            )
        ):
            require((ordinal, chunk_owner, chunk_channel) == (index, owner, channel), "source")
            actual += _repeat_body(archive, db, body, digest)
        if size is None:
            totals.unfinished_plugin_streams += 1
        else:
            require((size, checksum) == (actual, digest.hexdigest()), "source")
    require(
        db.execute(
            "SELECT 1 FROM chunks c WHERE NOT EXISTS "
            "(SELECT 1 FROM chunks first WHERE first.id=c.id AND first.ordinal=0) LIMIT 1"
        ).fetchone()
        is None,
        "source",
    )


def _owner_token(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) and value not in {".", ".."}


def _owner(db, value, replay):
    require(fields(value, "plugin_id version archive_sha256 manifest_sha256"), "checks")
    name, version = value["plugin_id"], value["version"]
    require(_owner_token(name) if replay else isinstance(name, str), "checks")
    digests = (value["archive_sha256"], value["manifest_sha256"])
    require(
        (version is None and digests == (None, None))
        or (
            isinstance(version, str)
            and (not replay or SEMVER.fullmatch(version))
            and all(isinstance(item, str) for item in digests)
            and (not replay or all(map(digest_text, digests)))
        ),
        "checks",
    )
    _key(db, "owner_release", [name, version], unique=True)
    _key(db, "installed_plugins/id", [name])


def _quarantine(db, value, options):
    require(isinstance(value, dict) and value.get("table") in NORMALIZED, "checks")
    names = "table provider google_data_point_id is_quarantined quarantine_reason"
    require(
        fields(value, names + (" data_type" if value["table"] == "scalar_metrics" else "")),
        "checks",
    )
    require(
        all(isinstance(value[key], str) for key in ("provider", "google_data_point_id"))
        and type(value["is_quarantined"]) is bool,
        "checks",
    )
    reason = value["quarantine_reason"]
    require(reason is None or isinstance(reason, str), "checks")
    require(value["is_quarantined"] or reason is not None, "checks")
    if "data_type" in value:
        require(isinstance(value["data_type"], str), "checks")
        if options["omit_gps_files_and_tracks"]:
            require(
                value["data_type"] != "garmin-fit-file"
                or value["provider"] not in {"GOOGLE", "GARMIN", "FIT"},
                "scope",
            )
    table = value["table"]
    key = {name: value[name] for name in REBUILD_COLUMNS[table]}
    decision = [key, value["is_quarantined"], reason]
    _key(db, "quarantine_key/" + table, key, unique=True)
    _key(db, "quarantine/" + table, decision)
    if options["derived"]:
        _checked_ref(db, "physical_quarantine/" + table, decision, "checks")
    elif db.execute(
        "SELECT 1 FROM keys WHERE kind=? AND key=?",
        ("quarantine_physical_key/" + table, compact(key)),
    ).fetchone():
        _checked_ref(db, "physical_quarantine/" + table, decision, "checks")


def _quarantine_reason(row, span):
    if _marker(row, span) == b"n":
        return None
    digest = hashlib.sha256()
    _emit_string(row, digest.update, "strict")
    return digest.hexdigest()


def _physical_quarantine(db, row):
    table = row.table.name
    key = {name: row.get(name) for name in REBUILD_COLUMNS[table]}
    _key(db, "quarantine_physical_key/" + table, key)
    flagged = row.get("is_quarantined")
    reason = _quarantine_reason(row.row, row.spans["quarantine_reason"])
    if flagged or reason is not None:
        decision = [key, flagged, reason]
        _key(db, "physical_quarantine/" + table, decision)
        _checked_ref(db, "quarantine/" + table, decision, "checks")


DAILY_METRICS = {"steps", "sleep_seconds", "resting_bpm", "hrv_ms", "spo2"}


class DailyCoverage:
    def __init__(self, context):
        ranges = context.get("unrepresentable_days")
        if (
            context.get("scope_id") == "daily"
            and context.get("plugin_daily") == "unavailable_offline"
        ):
            require(
                isinstance(ranges, list) and context.get("core_daily_complete") is (not ranges),
                "checks",
            )
        self.complete = ranges is not None or context.get("core_daily_complete") is True
        self.previous = 0
        self.ranges = []
        require(ranges is None or isinstance(ranges, list), "checks")
        for item in ranges or []:
            require(
                fields(item, "first last reason")
                and item["reason"] == "civil_day_unrepresentable"
                and _date(item["first"])
                and _date(item["last"])
                and item["first"] <= item["last"],
                "checks",
            )
        for item in sorted(ranges or [], key=lambda item: item["first"]):
            first, last = (date.fromisoformat(item[key]).toordinal() for key in ("first", "last"))
            if self.ranges and first <= self.ranges[-1][1] + 1:
                first, previous_end = self.ranges.pop()
                last = max(last, previous_end)
            self.ranges.append((first, last))
        self.index = 0

    def check(self, day, status):
        current = date.fromisoformat(day).toordinal()
        require(current > self.previous, "checks")
        while self.index < len(self.ranges) and self.ranges[self.index][1] < self.previous + 1:
            self.index += 1
        if self.complete and self.previous and current > self.previous + 1:
            require(self._covers(self.previous + 1, current - 1), "checks")
        while self.index < len(self.ranges) and self.ranges[self.index][1] < current:
            self.index += 1
        require((status == "incomplete") == self._covers(current, current), "checks")
        self.previous = current

    def _covers(self, start, stop):
        if self.index == len(self.ranges):
            return False
        left, right = self.ranges[self.index]
        return left <= start <= stop <= right


def _daily(value, context, coverage):
    expected = DAILY_METRICS | {"date", "timezone", "status", "scope"}
    require(
        isinstance(value, dict) and value.keys() in (expected, expected | {"$sql_null"}), "checks"
    )
    day = value["date"]
    require(
        _date(day) and value["timezone"] == context.get("timezone") and value["scope"] == "daily",
        "checks",
    )
    require(value["status"] in {"empty", "partial", "complete", "missing", "incomplete"}, "checks")
    coverage.check(day, value["status"])
    marker = value.get("$sql_null", [])
    require(
        isinstance(marker, list)
        and all(isinstance(item, str) for item in marker)
        and marker == sorted(set(marker))
        and set(marker) <= DAILY_METRICS,
        "checks",
    )
    for metric in DAILY_METRICS:
        measured = value[metric]
        require(
            measured is None
            or (
                metric not in marker
                and (type(measured) is int or type(measured) is float and math.isfinite(measured))
            ),
            "checks",
        )


def _marker(row, span):
    row.pos = span.start
    return row.peek()


def _daily_sources(row, span, value):
    require(_marker(row, span) == b"{", "checks")
    sources = row.columns(span, allowed=DAILY_METRICS)
    require(sources.keys() == DAILY_METRICS, "checks")
    for metric, proof in sources.items():
        require(_marker(row, proof) == b"{", "checks")
        proof = row.columns(proof, allowed={"selected", "alternatives"})
        require(proof.keys() == {"selected", "alternatives"}, "checks")
        require(_marker(row, proof["alternatives"]) == b"[", "checks")
        selected = proof["selected"]
        if value[metric] is None:
            require(_marker(row, selected) == b"n", "checks")
        else:
            require(_marker(row, selected) == b"{", "checks")
            fields = {"provider", "source", "evidence_ids", "method", "definition"}
            require(row.columns(selected, allowed=fields).keys() == fields, "checks")


REBUILD_COLUMNS = {
    **dict.fromkeys(NORMALIZED, ("provider", "google_data_point_id")),
    "scalar_metrics": ("provider", "google_data_point_id", "data_type"),
    "derived_days": ("day", "timezone", "method"),
    "google_heart_hours": ("bucket",),
    "google_step_hours": ("bucket",),
    "coverage_hours": ("data_type", "bucket"),
    "coverage_sources": ("digest",),
    "garmin_tracks": ("source_sha256", "method_version"),
    "garmin_track_sessions": ("source_record_id", "source_sha256"),
    "plugin_projection_outputs": ("kind", "normalized_key"),
}
NATIVE_REPLAY_TYPES = {
    "heart_rate": ("heart-rate", "garmin-fit-heart-rate"),
    "heart_rate_variability": ("heart-rate-variability", "daily-heart-rate-variability"),
    "oxygen_saturation": ("oxygen-saturation", "daily-oxygen-saturation"),
    "sleep_sessions": ("sleep",),
    "steps": ("steps",),
    "exercise_sessions": ("exercise", "garmin-fit-exercise"),
    "resting_heart_rate": ("daily-resting-heart-rate",),
    "vo2_max": ("vo2-max", "daily-vo2-max", "run-vo2-max"),
    "temperature": ("core-body-temperature", "daily-sleep-temperature-derivations"),
    "respiratory_rate": ("daily-respiratory-rate", "respiratory-rate-sleep-summary"),
    "active_zone_minutes": ("active-zone-minutes",),
    "distance": ("distance",),
    "energy_expenditure": ("active-energy-burned", "total-calories"),
    "weight": ("weight",),
}


def _raw_recovery(db, row):
    kind, identifier = row.get("data_type"), row.get("google_data_point_id")
    keys = [
        (
            "scalar_metrics",
            {"provider": "GOOGLE", "google_data_point_id": identifier, "data_type": kind},
        )
    ]
    providers = (
        ("FIT", "GARMIN")
        if kind in {"garmin-fit-heart-rate", "garmin-fit-exercise"}
        else ("GOOGLE",)
    )
    keys.extend(
        (name, {"provider": provider, "google_data_point_id": identifier})
        for name, types in NATIVE_REPLAY_TYPES.items()
        if kind in types
        for provider in providers
    )
    db.executemany(
        "INSERT INTO raw_recovery VALUES (?, ?, 1) "
        "ON CONFLICT(kind, key) DO UPDATE SET rows=rows+1",
        (("recover/" + table, compact(key)) for table, key in keys),
    )


def _physical_rebuild(db, row):
    table = row.table.name
    if table not in REBUILD_COLUMNS:
        return
    key = {name: row.get(name) for name in REBUILD_COLUMNS[table]}
    _key(db, "physical/" + table, key)
    if table in NORMALIZED or table == "plugin_projection_outputs":
        _key(db, "recover/" + table, key)
    _checked_ref(db, "rebuild/" + table, key, "checks")
    if table == "coverage_hours":
        db.execute(
            "INSERT INTO coverage_physical VALUES (?, ?)", (compact(key), row.get("source_digest"))
        )
    elif table in NORMALIZED:
        if key["provider"] == "DEMO":
            _key(db, "demo/" + table, key)
            _key(
                db,
                "demo_identity/" + table,
                [
                    key,
                    row.get("id"),
                    row.get("source_record_id"),
                    row.get("source_timezone"),
                    row.get("created_at"),
                ],
            )
    elif table == "plugin_projection_outputs":
        kind = key["kind"]
        require(kind in NORMALIZED, "checks")
        _key(db, "projection_target/" + kind, key)


def _rebuild_key(db, value, counts, limits_seen, scope):
    required = {"table", "key", "method", "source_readiness"}
    require(
        isinstance(value, dict)
        and required <= value.keys() <= required | {"physical", "replay_input_unavailable"},
        "checks",
    )
    table = value["table"]
    require(table in SCHEMAS["derived"], "checks")
    require(not scope.options["omit_gps_files_and_tracks"] or table not in WHOLE_LOCATION, "scope")
    require(
        isinstance(value["key"], dict)
        and value["key"].keys() == set(REBUILD_COLUMNS[table])
        and isinstance(value["method"], str),
        "checks",
    )
    require(
        value["source_readiness"] in {"recorded", "ready", "stale", "error", "retained"}, "checks"
    )
    key = value["key"]
    if table == "coverage_hours":
        _coverage_key(db, value, scope)
    else:
        require("physical" not in value, "checks")
    if table in {"garmin_tracks", "garmin_track_sessions"}:
        role = "fit_manual" if table == "garmin_track_sessions" else "fit_track"
        _checked_ref(db, role, [key["source_sha256"]], "source")
    if reason := value.get("replay_input_unavailable"):
        require((table, reason) in scope.limits, "scope")
        limits_seen[table, reason] += 1
        _checked_ref(db, "physical/" + table, key, "scope")
    elif scope.options["derived"] and table != "coverage_hours":
        _checked_ref(db, "physical/" + table, key, "checks")
    elif table in NORMALIZED or table == "plugin_projection_outputs":
        _checked_ref(db, "recover/" + table, key, "checks")
    _key(db, "rebuild/" + table, key, unique=True)
    counts[table] += 1


def _coverage_key(db, value, scope):
    proof = value.get("physical")
    require(
        fields(proof, "source_count sources_sha256")
        and counter(proof["source_count"])
        and digest_text(proof["sources_sha256"]),
        "checks",
    )
    if scope.options["derived"]:
        sources = db.execute(
            "SELECT source FROM coverage_physical WHERE key=? ORDER BY source",
            (compact(value["key"]),),
        )
        digest, count = hashlib.sha256(), 0
        for (source,) in sources:
            digest.update(
                hashlib.sha256(b"s" + json.dumps(source, ensure_ascii=True).encode()).digest()
            )
            count += 1
        require(
            (proof["source_count"], proof["sources_sha256"]) == (count, digest.hexdigest()),
            "checks",
        )


SAMPLE_KINDS = {
    "steps": "steps",
    "heart_rate": "heart-rate",
    "resting_heart_rate": "resting-heart-rate",
    "heart_rate_variability": "hrv",
    "oxygen_saturation": "spo2",
    "sleep_sessions": "sleep",
    "exercise_sessions": "activity",
    "weight": "weight",
}
SAMPLE_WORKOUTS = {
    0: (time(7), 35),
    2: (time(18, 30), 45),
    3: (time(7, 10), 42),
    5: (time(9, 30), 80),
    6: (time(16), 60),
}


def _sample_at(day, moment, zone):
    return datetime.combine(day, moment, zone).astimezone(UTC)


def _sample_key(value):
    kind = SAMPLE_KINDS[value["table"]]
    day = date.fromisoformat(value["first_day"])
    cutoff = datetime.fromisoformat(value["as_of"])
    try:
        zone = UTC if value["timezone"] == "UTC" else ZoneInfo(value["timezone"])
    except (ValueError, ZoneInfoNotFoundError):
        raise VerificationError("checks") from None
    identifier = value["key"]["google_data_point_id"]
    start = _sample_at(day, time.min, zone)
    if kind == "heart-rate":
        stop = min(_sample_at(day + timedelta(days=1), time.min, zone), cutoff)
        while start < stop:
            if identifier == f"demo:heart-rate:{int(start.timestamp() * 1000)}":
                return
            start += timedelta(minutes=10)
        raise VerificationError("checks")
    suffix = ":1" if kind == "activity" else ""
    require(identifier == f"demo:{kind}:{day.isoformat()}{suffix}", "checks")
    require(_sample_available(kind, day, zone, cutoff), "checks")


def _sample_available(kind, day, zone, cutoff):
    if kind == "steps":
        return cutoff > _sample_at(day, time.min, zone)
    seed = f"healthos-sample-v1:{day.isoformat()}"
    plan = random.Random(seed + ":plan")
    plan.uniform(-1.5, 1.5)  # Resting heart rate is drawn before the workout.
    workout_end = None
    if (workout := SAMPLE_WORKOUTS.get(day.weekday())) is not None and plan.random() > 0.15:
        moment, duration = workout
        begin = _sample_at(day, moment, zone) + timedelta(minutes=plan.randint(-20, 25))
        workout_end = begin + timedelta(minutes=duration + plan.randint(-6, 10))
    if kind == "activity":
        return workout_end is not None and workout_end <= cutoff
    late = 35 if day.weekday() in {5, 6} else 0
    bed = _sample_at(day - timedelta(days=1), time(23, 5), zone)
    wake = bed + timedelta(minutes=late + plan.randint(-35, 40) + round(plan.gauss(432, 32)))
    if kind != "weight":
        return wake <= cutoff
    daily = random.Random(seed + ":daily")
    for _ in range(5):  # Awake, deep, REM, HRV and SpO2 each draw one uniform value.
        daily.random()
    return wake <= cutoff and (daily.random() < 0.4 or day.weekday() == 0)


def _replay_record(db, base, value, proofs, scope, directory):
    counts, compared, limits_seen = proofs
    if base == REBUILD:
        _rebuild_key(db, value, counts, limits_seen, scope)
    elif base == DERIVED:
        require(
            fields(value, "table comparison_version eligible_key_count semantic_digest"), "checks"
        )
        table, count = value["table"], value["eligible_key_count"]
        require(table in SCHEMAS["derived"] and table not in compared, "checks")
        require(
            value["comparison_version"] == "healthos-derived/2"
            and counter(count)
            and digest_text(value["semantic_digest"]),
            "checks",
        )
        require(
            count == counts[table] or table == "coverage_hours" and count <= counts[table], "checks"
        )
        require(count != 0 or value["semantic_digest"] == "0" * 64, "checks")
        compared.add(table)
    elif base == SAMPLE:
        require(
            fields(value, "generator seed timezone first_day last_day as_of table key row_id"),
            "checks",
        )
        require(
            value["generator"] == "demo/1"
            and value["seed"] == "healthos-sample-v1"
            and value["table"] in SAMPLE_KINDS
            and _uuid(value["row_id"])
            and _date(value["first_day"])
            and _date(value["last_day"])
            and value["first_day"] == value["last_day"]
            and _timestamp(value["as_of"])
            and isinstance(value["timezone"], str)
            and fields(value["key"], "provider google_data_point_id")
            and value["key"]["provider"] == "DEMO"
            and isinstance(value["key"]["google_data_point_id"], str),
            "checks",
        )
        table, key = value["table"], value["key"]
        row_id = value["row_id"]
        identifier, anchor = key["google_data_point_id"], value["as_of"]
        require(
            row_id == str(uuid5(NAMESPACE_URL, f"healthos:demo/1:{identifier}:{anchor}")), "checks"
        )
        _sample_key(value)
        _key(db, "sample/" + table, key, unique=True)
        _key(db, "recover/" + table, key)
        _checked_ref(db, "rebuild/" + table, key, "checks")
        if scope.options["derived"]:
            source = f"{SAMPLE_KINDS[table]}:{value['first_day']}"
            _checked_ref(
                db,
                "demo_identity/" + table,
                [key, row_id, source, value["timezone"], anchor],
                "checks",
            )
    else:
        _projection_input(db, value, scope, directory)


# API 1 projection types and limits, applied to saved data without importing a plugin.
PROJECTION_NUMBERS = {
    "steps": ("count", 20, 3),
    "distance": ("m", 18, 5),
    "energy_expenditure": ("kcal", 18, 5),
    "heart_rate": ("bpm", 10, 3),
    "resting_heart_rate": ("bpm", 10, 3),
    "heart_rate_variability": ("ms", 12, 4),
    "oxygen_saturation": ("percent", 8, 4),
    "respiratory_rate": ("breaths/min", 10, 4),
    "vo2_max": ("ml/kg/min", 12, 4),
    "weight": ("kg", 12, 5),
    "temperature": ("degC", 10, 4),
    "scalar_metrics": (None, 24, 8),
}
SLEEP_FIELDS = {
    "duration_seconds",
    "deep_sleep_seconds",
    "light_sleep_seconds",
    "rem_sleep_seconds",
    "awake_seconds",
    "efficiency",
}
SUMMARY_FIELDS = {"metrics", "scalar_summary", "activity_summary", "attributes"}
PROJECTION_BYTES = 1024**2
PROJECTION_FIELDS = set(
    "plugin_id provider source_code channel raw_kind source_key content_hash normalized_key "
    "kind key record_id values".split()
)
PROJECTION_COLUMNS = {
    "steps": "count",
    "distance": "meters",
    "energy_expenditure": "kcal",
    "heart_rate": "bpm",
    "resting_heart_rate": "bpm",
    "heart_rate_variability": "rmssd",
    "oxygen_saturation": "spo2",
    "respiratory_rate": "breaths_per_minute",
    "vo2_max": "ml_per_kg_min",
    "weight": "kilograms",
    "temperature": "celsius",
    "scalar_metrics": "value",
}
PROJECTION_INTERVALS = {
    "steps",
    "distance",
    "energy_expenditure",
    "scalar_metrics",
    "sleep_sessions",
    "exercise_sessions",
}
LEDGER_FIELDS = ("plugin_id", "provider", "source_code", "channel", "raw_kind", "source_key")
EXERCISE_FIELDS = ("exercise_type", "duration_seconds", "calories_kcal", "distance_meters")
PROJECTION_DEFAULTS = {
    "heart_rate": {"motion_context": None},
    "resting_heart_rate": {"calculation_method": None},
    "vo2_max": {"fitness_level": None},
    "temperature": {"baseline_celsius": None},
}


def _projection_target(db, row, scope):
    kind, provider = row.table.name, row.get("provider")
    key = [provider, row.get("google_data_point_id"), row.get("id")]
    _key(db, "normalized/" + kind, key)
    if not scope.replay or not provider.startswith("PLUGIN:"):
        return
    fields = {}
    excluded = {
        "id",
        "created_at",
        "updated_at",
        "is_quarantined",
        "quarantine_reason",
        "provider",
        "google_data_point_id",
    }
    for name in row.spans.keys() - excluded:
        column = row.table.columns[name]["type"]
        if column in JSON_TYPES:
            fields[name] = _canonical_digest(row.row, row.spans[name], db, storage=True)
        else:
            value = row.get(name)
            if column == "decimal" and value not in (None, "NaN", "Infinity", "-Infinity"):
                value = _storage_number(Decimal(value)).decode()
            fields[name] = value
    _key(db, "projection_measurement/" + kind, [*key, _projection_fingerprint(fields)])


def _projection_ledger(db, row, scope):
    kind, normalized, provider = (row.get(name) for name in ("kind", "normalized_key", "provider"))
    require(kind in NORMALIZED, "checks")
    row_id = row.get("row_id")
    _checked_ref(db, "normalized/" + kind, [provider, normalized, row_id], "checks")
    if scope.replay:
        fields = [row.get(name) for name in LEDGER_FIELDS]
        fields += [row.get("record_id"), row.get("output_key"), row.get("source_record_id")]
        extra = _canonical_digest(row.row, row.spans["extra_fields"], db, storage=True)
        db.execute(
            "INSERT INTO projection_ledgers VALUES (?, ?, ?, ?)",
            (kind, normalized, row_id, compact([fields, extra])),
        )


def _projection_fingerprint(fields):
    return hashlib.sha256(compact(fields)).hexdigest()


def _storage_value(db, value, directory):
    data = compact(value)
    row = JsonRow(io.BytesIO(data), len(data), directory)
    return _canonical_digest(row, Span(0, len(data)), db, storage=True)


def _projection_fields(value, labels):
    kind, values = value["kind"], value["values"]
    fields = PROJECTION_DEFAULTS.get(kind, {}) | labels
    start = datetime.fromisoformat(values["start_time"]).astimezone(UTC)
    end = (
        datetime.fromisoformat(values["end_time"]).astimezone(UTC) if "end_time" in values else None
    )
    extra = {}
    if kind in PROJECTION_INTERVALS:
        fields.update(
            start_time=start.isoformat(timespec="microseconds"),
            end_time=end.isoformat(timespec="microseconds") if end else None,
        )
    else:
        fields["timestamp"] = start.isoformat(timespec="microseconds")
        if end:
            extra["end_time"] = end.isoformat()
    if column := PROJECTION_COLUMNS.get(kind):
        fields[column] = _projection_decimal(values.get("value"), PROJECTION_NUMBERS[kind][2])
    if kind == "scalar_metrics":
        fields.update(
            unit=values["unit"],
            data_type=values["metric_type"],
            attributes=values.get("attributes", {}),
        )
    elif kind in {"vo2_max", "temperature", "respiratory_rate"}:
        fields["metric_type"] = values.get("metric_type", kind)
    elif kind == "heart_rate_variability":
        fields["metrics"] = values.get("metrics", {})
    elif kind == "sleep_sessions":
        fields.update((name, _projection_decimal(values.get(name), 3)) for name in SLEEP_FIELDS)
        extra["stage"] = values["stage"]
    elif kind == "exercise_sessions":
        fields["exercise_type"] = values.get("exercise_type")
        fields.update(
            (name, _projection_decimal(values.get(name), scale))
            for name, scale in zip(EXERCISE_FIELDS[1:], (3, 4, 4), strict=True)
        )
        extra.update(
            (name, values[name])
            for name in ("metrics", "scalar_summary", "activity_summary")
            if name in values
        )
    return fields, extra


def _projection_decimal(value, scale):
    if value is None:
        return None
    number = Decimal(str(value)).quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
    return _storage_number(number).decode()


def _projection_shape(kind, values):
    times = {"start_time", "end_time"}
    if kind == "sleep_sessions":
        return times | {"stage"} | SLEEP_FIELDS, times | {"stage"}, SLEEP_FIELDS
    if kind == "exercise_sessions":
        measures = {"calories_kcal", "distance_meters"}
        allowed = (
            times
            | measures
            | {"exercise_type", "duration_seconds"}
            | (SUMMARY_FIELDS - {"attributes"})
        )
        return allowed, times, measures
    allowed = times | {"value", "unit"}
    required = {"start_time", "value", "unit"}
    nullable = set()
    if kind in {"steps", "distance", "energy_expenditure"}:
        required.add("end_time")
    if kind in {"scalar_metrics", "temperature", "respiratory_rate", "vo2_max"}:
        allowed.add("metric_type")
    if kind == "scalar_metrics":
        required.add("metric_type")
        allowed.add("attributes")
        nullable = {"value", "unit"}
    if kind == "heart_rate_variability":
        allowed.add("metrics")
        if "value" not in values:
            required = {"start_time", "metrics"}
    return allowed, required, nullable


def _projection_number(value, precision=None, scale=None):
    require(
        type(value) is int
        and value.bit_length() <= 256
        or type(value) is float
        and math.isfinite(value),
        "checks",
    )
    if precision is not None:
        maximum = Decimal("9" * (precision - scale) + "." + "9" * scale)
        require(Decimal(str(value)).copy_abs() <= maximum, "checks")


def _projection_text(value, width):
    return isinstance(value, str) and 0 < len(value) <= width and "\0" not in value


def _projection_value(kind, key, value):
    if key.endswith("_time"):
        require(isinstance(value, str), "checks")
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            raise VerificationError("checks") from None
        require(parsed.utcoffset() is not None, "checks")
        return parsed
    if key == "value":
        _projection_number(value, *PROJECTION_NUMBERS[kind][1:])
    elif key in SLEEP_FIELDS or key in {"calories_kcal", "distance_meters"}:
        precision, scale = {
            "efficiency": (8, 3),
            "calories_kcal": (14, 4),
            "distance_meters": (16, 4),
        }.get(key, (14, 3))
        _projection_number(value, precision, scale)
    elif key in SUMMARY_FIELDS:
        require(isinstance(value, dict), "checks")
    else:
        widths = {
            "unit": 64 if kind == "scalar_metrics" else 512,
            "metric_type": 64 if kind == "vo2_max" else 128,
            "exercise_type": 128,
        }
        require(_projection_text(value, widths.get(key, 512)), "checks")
    return None


def _projection_budget(document):
    remaining_nodes, remaining_bytes = 10_000, PROJECTION_BYTES
    stack = [(document, 0)]
    while stack:
        value, depth = stack.pop()
        require(depth <= 32 and remaining_nodes > 0, "checks")
        remaining_nodes -= 1
        remaining_bytes -= 2
        if isinstance(value, dict):
            require(len(value) <= 10_000, "checks")
            stack.extend((entry, depth + 1) for pair in value.items() for entry in pair)
        elif isinstance(value, list):
            require(len(value) <= 10_000, "checks")
            stack.extend((entry, depth + 1) for entry in value)
        elif isinstance(value, str):
            try:
                require("\0" not in value and len(value.encode()) <= 8192, "checks")
                remaining_bytes -= len(compact(value))
            except UnicodeError:
                raise VerificationError("checks") from None
        elif type(value) in (int, float):
            _projection_number(value)
            remaining_bytes -= len(repr(value))
        else:
            remaining_bytes -= 5
        require(remaining_bytes >= 0, "checks")


def _validate_projection(kind, value):
    require(kind in PROJECTION_NUMBERS.keys() | {"sleep_sessions", "exercise_sessions"}, "checks")
    values = value["values"]
    require(isinstance(values, dict), "checks")
    allowed, required, nullable = _projection_shape(kind, values)
    require(required <= values.keys() <= allowed, "checks")
    times = {}
    for key, entry in values.items():
        if entry is not None or key not in nullable:
            parsed = _projection_value(kind, key, entry)
            if parsed is not None:
                times[key] = parsed
    _projection_budget(
        {
            "key": value["key"],
            "record_id": value["record_id"],
            "values": {
                key: times[key].isoformat() if key in times else entry
                for key, entry in values.items()
            },
        }
    )
    if "end_time" in times:
        require(times["start_time"] <= times["end_time"], "checks")
    if kind in PROJECTION_NUMBERS and (unit := PROJECTION_NUMBERS[kind][0]) is not None:
        require(values.get("unit", unit) == unit, "checks")
    if kind == "oxygen_saturation":
        require(0 <= values["value"] <= 100, "checks")
    if kind == "heart_rate_variability" and "metrics" in values:
        _projection_number(values["metrics"].get("sdnn_ms"))
    if kind == "sleep_sessions":
        require(
            values["stage"]
            in {
                "awake",
                "asleep",
                "core",
                "deep",
                "rem",
                "in_bed",
                "unknown",
                "night",
            },
            "checks",
        )


def _projection_input(db, value, scope, directory):
    require(value.keys() in (PROJECTION_FIELDS, PROJECTION_FIELDS | {"legacy_labels"}), "checks")
    require(
        all(isinstance(value[key], str) for key in PROJECTION_FIELDS - {"values"})
        and digest_text(value["content_hash"])
        and _projection_text(value["key"], 512)
        and _projection_text(value["record_id"], 512),
        "checks",
    )
    kind = value["kind"]
    _validate_projection(kind, value)
    plugin_id, key = value["plugin_id"], value["key"]
    prefix = f"plugin:{plugin_id}:"
    suffix = (
        "#" + hashlib.sha256(key.encode()).hexdigest()
        if (key.startswith("#") or len(prefix) + len(key) > 512)
        else key
    )
    normalized = prefix + suffix
    require(
        (value["provider"], value["source_code"], value["normalized_key"])
        == (f"PLUGIN:{plugin_id}", plugin_id, normalized),
        "checks",
    )
    logical = {"provider": value["provider"], "google_data_point_id": normalized}
    if kind == "scalar_metrics":
        logical["data_type"] = value["values"]["metric_type"]
    _checked_ref(db, "rebuild/" + kind, logical, "checks")
    _key(db, "recover/" + kind, logical)
    ledger = {"kind": kind, "normalized_key": normalized}
    _checked_ref(db, "rebuild/plugin_projection_outputs", ledger, "checks")
    _key(db, "recover/plugin_projection_outputs", ledger)
    _key(db, "recipe_ledger", ledger, unique=True)
    binding = [
        value[key]
        for key in ("plugin_id", "record_id", "channel", "raw_kind", "source_key", "content_hash")
    ]
    _ref(db, "record_binding", binding)
    labels = value.get("legacy_labels")
    require(("legacy_labels" in value) == value["record_id"].startswith("legacy:"), "checks")
    if "legacy_labels" in value:
        require(
            fields(labels, "source_record_id source_timezone device")
            and all(entry is None or isinstance(entry, str) for entry in labels.values()),
            "checks",
        )
    if scope.options["derived"]:
        _check_projection_measurement(db, value, binding, directory)
    if scope.options["omit_gps_files_and_tracks"] and PositionScan().feed(compact(value["values"])):
        scope.residual[PLUGIN_INPUTS] += 1


def _check_projection_measurement(db, value, binding, directory):
    kind, normalized, provider = (value[name] for name in ("kind", "normalized_key", "provider"))
    labels = value.get("legacy_labels")
    if labels is None:
        record = db.execute(
            "SELECT labels FROM projection_receipt_labels WHERE binding=?", (compact(binding),)
        ).fetchone()
        require(record is not None, "checks")
        device, zone = json.loads(record[0])
        labels = {"device": device, "source_timezone": zone, "source_record_id": value["record_id"]}
    fields, extra = _projection_fields(value, labels)
    for name in ("metrics", "attributes"):
        if name in fields:
            fields[name] = _storage_value(db, fields[name], directory)
    ledger_fields = [value[name] for name in LEDGER_FIELDS]
    ledger_fields += [value["record_id"], value["key"], labels["source_record_id"]]
    ledger = db.execute(
        "SELECT row_id, binding FROM projection_ledgers WHERE kind=? AND key=?",
        (kind, normalized),
    ).fetchone()
    require(
        ledger is not None
        and ledger[1] == compact([ledger_fields, _storage_value(db, extra, directory)]),
        "checks",
    )
    _checked_ref(
        db,
        "projection_measurement/" + kind,
        [provider, normalized, ledger[0], _projection_fingerprint(fields)],
        "checks",
    )


AUXILIARY_FIELDS = {
    OWNER: set("plugin_id version archive_sha256 manifest_sha256".split()),
    QUARANTINE: set(
        "table provider google_data_point_id is_quarantined quarantine_reason data_type".split()
    ),
    DAILY: DAILY_METRICS | {"date", "timezone", "status", "scope", "sources", "$sql_null"},
    PLUGIN_INPUTS: PROJECTION_FIELDS | {"legacy_labels"},
    SAMPLE: set("generator seed timezone first_day last_day as_of table key row_id".split()),
    REBUILD: set("table key method source_readiness physical replay_input_unavailable".split()),
    DERIVED: set("table comparison_version eligible_key_count semantic_digest".split()),
}


def _recipe_values(row, span):
    # The wire uses microseconds even when the SDK budget counted whole-second timestamps.
    require(span.size <= PROJECTION_BYTES + 32, "checks")
    try:

        def unique(items):
            result = dict(items)
            require(len(items) == len(result), "checks")
            return result

        return json.loads(row.data(span, PROJECTION_BYTES + 32), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise VerificationError("checks") from None


def _auxiliary_value(row, base):
    spans = row.columns(allowed=AUXILIARY_FIELDS[base])
    sources = spans.pop("sources", None) if base == DAILY else None
    if base == DAILY:
        require(sources is not None, "checks")
    recipe = spans.pop("values", None) if base == PLUGIN_INPUTS else None
    reason = spans.pop("quarantine_reason", None) if base == QUARANTINE else None
    if reason is not None:
        require(_marker(row, reason) in {b'"', b"n"}, "checks")
    require(sum(span.size for span in spans.values()) <= METADATA_BYTES, "limit")
    value = {key: row.scalar(span, METADATA_BYTES) for key, span in spans.items()}
    if recipe is not None:
        value["values"] = _recipe_values(row, recipe)
    if reason is not None:
        value["quarantine_reason"] = _quarantine_reason(row, reason)
    if sources is not None:
        _daily_sources(row, sources, value)
    return value


def _count_unmatched(db, kind, other):
    return db.execute(
        "SELECT count(*) FROM keys k WHERE k.kind=? AND NOT EXISTS "
        "(SELECT 1 FROM keys r WHERE r.kind=? AND r.key=k.key)",
        (kind, other),
    ).fetchone()[0]


def _check_limits(db, scope, seen):
    for item, number in seen.items():
        require(scope.limits.get(item) == number, "scope")
    remaining = defaultdict(int)
    for (table, reason), number in scope.limits.items():
        if (table, reason) not in seen:
            if table in NORMALIZED and reason.startswith("sample_"):
                table = "demo/" + table
            remaining[table] += number
    ledger = "plugin_projection_outputs"
    require(
        remaining.pop(ledger, 0) == _count_unmatched(db, "physical/" + ledger, "recipe_ledger"),
        "scope",
    )
    for table in NORMALIZED:
        require(
            remaining.pop(table, 0)
            == _count_unmatched(db, "projection_target/" + table, "recipe_ledger"),
            "scope",
        )
        require(
            remaining.pop("demo/" + table, 0)
            == _count_unmatched(db, "demo/" + table, "sample/" + table),
            "scope",
        )
    require(not remaining, "scope")


def _auxiliary(archive, db, names, directory, scope, totals):
    coverage = DailyCoverage(scope.context)
    proofs = defaultdict(int), set(), defaultdict(int)
    for base in (OWNER, QUARANTINE, DAILY, PLUGIN_INPUTS, SAMPLE, REBUILD, DERIVED):
        for name in names.get(base, ()):
            count = 0
            for line, size in _lines(archive.blocks(name), directory):
                row = JsonRow(line, size, directory)
                value = _auxiliary_value(row, base)
                if base == OWNER:
                    _owner(db, value, scope.replay)
                elif base == QUARANTINE:
                    _quarantine(db, value, scope.options)
                elif base == DAILY:
                    _daily(value, scope.context, coverage)
                    totals.daily_rows += 1
                else:
                    _replay_record(db, base, value, proofs, scope, directory)
                count += 1
            require(archive.entries[name].size <= PART_BYTES or count == 1, "checks")
    if scope.replay:
        expected = SCHEMAS["derived"].keys() - (
            WHOLE_LOCATION if scope.options["omit_gps_files_and_tracks"] else set()
        )
        require(proofs[1] == expected, "checks")
        _check_limits(db, scope, proofs[2])
    return proofs[0]


def _check_revision_owners(db, application, replay):
    for revision in application["plugin_revisions"]:
        require(fields(revision, "plugin_id revision sha256"), "manifest")
        require(
            all(isinstance(revision[key], str) for key in revision)
            and (
                not replay
                or (
                    digest_text(revision["sha256"])
                    and _owner_token(revision["plugin_id"])
                    and _owner_token(revision["revision"])
                )
            ),
            "manifest",
        )
        _key(db, "plugin_revision", [revision["plugin_id"], revision["revision"]], unique=True)
        _ref(db, "installed_plugins/id", [revision["plugin_id"]])


def _verify_contents(archive, db, manifest, directory):
    tables, auxiliary = _schemas(archive, manifest)
    archive.document("README.txt").decode("utf-8")
    totals = Totals()
    scope = ReadScope(
        manifest["options"],
        manifest["read_context"],
        "replay_inputs" in manifest,
        {
            (item["table"], item["reason"]): item["rows"]
            for item in manifest.get("replay_limitations", [])
        },
        _foreign_targets(tables),
        defaultdict(int),
    )
    for table in tables.values():
        _read_table(archive, db, table, directory, scope, totals)
    rebuild_counts = _auxiliary(archive, db, auxiliary, directory, scope, totals)
    _check_revision_owners(db, manifest["application"], scope.replay)
    if scope.options["omit_gps_files_and_tracks"]:
        require(scope.residual == manifest["residual_location"], "scope")
    if scope.replay and not scope.options["derived"]:
        # The writer subtracts retained rows from each normalized table's exclusion count.
        # Raw evidence can cover only the declared omitted rows, never a missing retained row.
        for entry in manifest["excluded"]:
            name = entry["name"]
            if entry.get("switch") == "derived" and name in NORMALIZED:
                require(tables[name].count + entry["rows"] == rebuild_counts[name], "checks")
        db.execute("INSERT OR IGNORE INTO keys SELECT kind, key FROM raw_recovery WHERE rows=1")
    missing = db.execute(
        "SELECT code FROM checked_refs r WHERE NOT EXISTS "
        "(SELECT 1 FROM keys k WHERE k.kind=r.kind AND k.key=r.key) ORDER BY code LIMIT 1"
    ).fetchone()
    if missing is not None:
        raise VerificationError(missing[0])
    require(
        db.execute(
            "SELECT 1 FROM refs r WHERE NOT EXISTS "
            "(SELECT 1 FROM keys k WHERE k.kind=r.kind AND k.key=r.key) LIMIT 1"
        ).fetchone()
        is None,
        "fk",
    )
    _binary_members(archive, db, tables)
    _webhook_batches(archive, db, directory)
    _streams(archive, db, totals)
    return totals


def _disk_backed(directory):
    if not sys.platform.startswith("linux"):
        return True
    # Compare the real path against the most specific mount, including bind mounts.
    chosen = ("", "")
    with open("/proc/self/mountinfo", encoding="utf-8") as mounts:
        for line in mounts:
            mount, filesystem = line.split(" - ", 1)
            path = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), mount.split()[4])
            if directory == path or directory.startswith(path.rstrip("/") + "/"):
                if len(path) >= len(chosen[0]):
                    chosen = (path, filesystem.split()[0])
    return bool(chosen[0]) and chosen[1] not in {"tmpfs", "ramfs", "devtmpfs"}


@contextmanager
def _scratch(path):
    if path is not None:
        path = Path(path).resolve()
        status = path.stat()
        require(
            stat.S_ISDIR(status.st_mode)
            and (
                os.name == "nt"
                or (stat.S_IMODE(status.st_mode) == 0o700 and status.st_uid == os.getuid())
            ),
            "scratch",
        )
    directory = os.path.realpath(path if path is not None else tempfile.gettempdir())
    require(_disk_backed(directory), "scratch")
    with tempfile.TemporaryDirectory(prefix="healthos-verify-", dir=directory) as work:
        yield work, shutil.disk_usage(work).free


@dataclass(frozen=True)
class VerificationResult:
    manifest_sha256: str
    members: int
    totals: Totals
    derived: bool
    omit_gps_files_and_tracks: bool
    comparison_version: str | None
    manifest_digest_matched: bool


def _identity(status):
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns


def _verify(file, expected, scratch_directory):
    status = os.fstat(file.fileno())
    require(stat.S_ISREG(status.st_mode), "io")
    archive = Archive(file, status.st_size)
    manifest, digest = _manifest(archive, expected)
    with _scratch(scratch_directory) as (directory, free):
        require(sum(entry.size for entry in archive.entries.values()) <= free, "space")
        with closing(_index(directory, free)) as db:
            totals = _verify_contents(archive, db, manifest, directory)
    require(_identity(status) == _identity(os.fstat(file.fileno())), "io")
    return VerificationResult(
        digest,
        len(archive.entries),
        totals,
        manifest["options"]["derived"],
        manifest["options"]["omit_gps_files_and_tracks"],
        "healthos-derived/2" if "replay_inputs" in manifest else None,
        expected is not None,
    )


def _open_file(path, flags):
    if os.name == "nt":
        require(stat.S_ISREG(os.stat(path).st_mode), "io")
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def verify_package(file, expected_manifest_sha256=None, *, scratch_directory=None):
    """Verify a path or an already-open regular file. An independent SHA-256 pins the manifest.

    Pass a private disk directory as scratch_directory when running in a container.
    On POSIX, the verifier checks its owner and mode 0700.
    The verifier creates and removes its own subdirectory and leaves caller files open.
    """
    require(
        expected_manifest_sha256 is None or digest_text(expected_manifest_sha256), "manifest_digest"
    )
    try:
        if isinstance(file, (str, bytes, os.PathLike)):
            with open(file, "rb", opener=_open_file) as source:
                return _verify(source, expected_manifest_sha256, scratch_directory)
        return _verify(file, expected_manifest_sha256, scratch_directory)
    except VerificationError:
        raise
    except (BadZipFile, NotImplementedError, struct.error, zlib.error):
        raise VerificationError("zip") from None
    except sqlite3.Error as error:
        code = "space" if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL else "io"
        raise VerificationError(code) from None
    except OSError as error:
        raise VerificationError("space" if error.errno == errno.ENOSPC else "io") from None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise VerificationError("row") from None


class Arguments(argparse.ArgumentParser):
    def _print_message(self, message, file=None):
        if message:
            _console(message, file or sys.stderr, end="")

    def error(self, _message):
        self.exit(2, "Invalid command arguments / Geçersiz komut seçenekleri\n")


def _console(message, file=None, *, end="\n"):
    file = sys.stdout if file is None else file
    if encoding := getattr(file, "encoding", None):
        message = message.encode(encoding, errors="replace").decode(encoding)
    print(message, file=file, end=end)


def main(argv=None):
    parser = Arguments(
        description="Verify a HealthOS archive offline / HealthOS arşivini çevrimdışı doğrula",
        epilog="Exit codes / Çıkış kodları: 0 supplied digest matched / verilen özet eşleşti, "
        "1 verification failed / doğrulanamadı, 2 invalid arguments / geçersiz seçenekler, "
        "3 self-consistent without a supplied digest / ayrı özet olmadan kendi içinde tutarlı.",
    )
    parser.add_argument("file", help="Package ZIP / Paket ZIP dosyası")
    parser.add_argument(
        "--manifest-sha256",
        metavar="HEX",
        help="Separately trusted manifest digest / Ayrı saklanan güvenilir özet",
    )
    parser.add_argument(
        "--scratch-directory",
        metavar="DIR",
        help="Private disk directory (0700 on Unix) / Özel disk dizini (Unix'te 0700)",
    )
    args = parser.parse_args(argv)
    try:
        result = verify_package(
            args.file, args.manifest_sha256, scratch_directory=args.scratch_directory
        )
    except VerificationError as error:
        _console(f"{error.code} | {error}", sys.stderr)
        return 1
    report(result)
    return 0 if result.manifest_digest_matched else 3


def report(result: VerificationResult) -> None:
    if result.manifest_digest_matched:
        _console(
            f"Verified against the supplied manifest digest {result.manifest_sha256[:12]} / "
            f"Verilen bildirim özetiyle doğrulandı {result.manifest_sha256[:12]}"
        )
    else:
        _console(
            "Self-consistent; no manifest digest supplied, so this does not prove the package "
            "is the one that was exported / Paket kendi içinde tutarlı. Ayrı bildirim özeti "
            "verilmediği için dışa aktarılan paketle aynı olduğu kanıtlanmadı."
        )
    _console(f"SHA-256 {result.manifest_sha256}")
    totals = result.totals
    _console(
        f"Members / Dosyalar {result.members} | Rows / Satırlar {totals.rows} | "
        f"Daily checks / Günlük denetimler {totals.daily_rows}"
    )
    _console(
        f"Derived snapshots enabled / Türetilmiş kopyalar etkin {int(result.derived)} | "
        f"GPS files and tracks omitted / GPS dosyaları ve rotalar çıkarıldı "
        f"{int(result.omit_gps_files_and_tracks)}"
    )
    if result.comparison_version:
        _console(
            "Rebuild comparison format / Yeniden üretim karşılaştırma biçimi "
            f"{result.comparison_version}"
        )
    _console(
        "Garmin originals unavailable / Garmin özgün gövdeleri yok "
        f"{totals.garmin_originals_unavailable} | "
        "Apple uploads unavailable / Apple özgün yüklemeleri yok "
        f"{totals.apple_uploads_unavailable} | "
        "Webhook bodies unavailable / Webhook özgün gövdeleri yok "
        f"{totals.webhook_originals_unavailable}"
    )
    _console(
        "Unfinished plugin streams / Son makbuzu bulunmayan eklenti akışları "
        f"{totals.unfinished_plugin_streams} | "
        "Incomplete plugin receipts / Eksik eklenti makbuzları "
        f"{totals.incomplete_plugin_receipts}"
    )
    if totals.respelled:
        _console(
            "Records verified after respelling / Yeniden yazımla doğrulanan kayıtlar "
            f"{totals.respelled}"
        )


if __name__ == "__main__":
    sys.exit(main())
