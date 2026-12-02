"""Helper-side authorization for removal of executable releases after a fenced restart."""

from uuid import UUID

from sqlalchemy import Connection, text

from scripts.plugin_migration_protocol import DIGEST, HelperError, RetirementRequest

OWNER = text("""
    SELECT o.candidate, s.candidate AS slot_candidate
    FROM public.plugin_activation_slot s
    JOIN public.plugin_operations o ON o.id=s.operation_id
    JOIN public.installed_plugins p ON p.id=o.plugin_id AND p.operation_id=o.id
    WHERE s.id=1 AND o.id=:operation AND p.id=:plugin AND p.generation=:generation
      AND o.desired_generation=p.generation AND s.boot_generation=:boot AND s.fencing_token=:token
      AND o.status='running' AND o.action='remove' AND o.stage='starting'
      AND p.state='starting' AND p.desired_version IS NULL
""")

RELEASES = text("""
    SELECT v.archive_sha256, min(v.manifest_sha256), max(v.manifest_sha256),
           bool_or(p.id <> :plugin AND v.version IN (p.current_version, p.desired_version))
    FROM public.plugin_versions v
    JOIN public.installed_plugins p ON p.id=v.plugin_id
    WHERE v.archive_sha256 IN (
        SELECT archive_sha256 FROM public.plugin_versions WHERE plugin_id=:plugin
    )
    GROUP BY v.archive_sha256 ORDER BY v.archive_sha256
""")


def executable_inventory(
    conn: Connection, request: RetirementRequest
) -> tuple[tuple[str, str], ...]:
    """Caller holds the global activation and owner fences for the entire storage operation."""
    owner = (
        conn.execute(
            OWNER,
            {
                "operation": UUID(request.operation_id),
                "plugin": request.plugin_id,
                "generation": request.generation,
                "boot": request.boot_generation,
                "token": request.fencing_token,
            },
        )
        .mappings()
        .one_or_none()
    )
    if owner is None:
        raise HelperError("stale_operation")
    slot, candidate = owner["slot_candidate"], owner["candidate"]
    if not isinstance(slot, dict) or not isinstance(candidate, dict):
        raise HelperError("stale_operation")
    restart = slot.get("restart_boot_generation")
    before = {"before_pointer", "before_state", "restart_boot_generation", "drain_failed"}
    if (
        type(restart) is not int
        or not 0 <= restart < request.boot_generation
        or {k: v for k, v in slot.items() if k not in before} != candidate
        or "archive_digest" in candidate
        or "version" in candidate
    ):
        raise HelperError("stale_operation")
    releases = []
    for archive, manifest, last_manifest, shared in conn.execute(
        RELEASES, {"plugin": request.plugin_id}
    ):
        # Every retained version of the same immutable archive must attest to the same manifest.
        if (
            manifest != last_manifest
            or not DIGEST.fullmatch(archive)
            or not DIGEST.fullmatch(manifest)
        ):
            raise HelperError("quarantine_required")
        if not shared:
            releases.append((archive, manifest))
    return tuple(releases)
