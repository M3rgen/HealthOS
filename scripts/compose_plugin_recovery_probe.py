"""Pair the disposable Compose database drill with the plugin files and projection ACLs."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKUP_TOOL = str(ROOT / "scripts/plugin_volume_backup.py")
SEED_CODE = """
import gzip, hashlib, io, json, tarfile, tempfile
from pathlib import Path
from app.core.plugin_code import tree_inventory
from scripts.plugin_migration_worker import publish
root = Path('/var/lib/healthos/plugins/code')
with tempfile.TemporaryDirectory(dir=root) as scratch:
    candidate = Path(scratch) / 'candidate'
    candidate.mkdir()
    (candidate / 'healthos-plugin.toml').write_text('id = "recovery.demo"\\n')
    (candidate / 'first.py').write_text('revision = "first"\\n')
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        archive.add(candidate, arcname="release")
    archive_hash = hashlib.sha256(gzip.compress(raw.getvalue(), mtime=0)).hexdigest()
    files = tree_inventory(candidate, seal=True)
    publish(root, candidate, archive_hash, files)
print(json.dumps([archive_hash, files['healthos-plugin.toml'], files['first.py']]))
"""
SEED_SETTINGS = """
import hashlib, os, secrets
from pathlib import Path
os.umask(0o077)
root = Path('/var/lib/healthos/plugins')
(root / 'state/recovery-demo.json').write_bytes(b'{"enabled":false}')
secret = secrets.token_bytes(32)
(root / 'secrets/recovery-demo.token').write_bytes(secret)
print(hashlib.sha256(secret).hexdigest())
"""
VERIFY_FILES = """
import hashlib, os, stat, sys
from pathlib import Path
from app.core.plugin_code import installed_tree
root = Path('/var/lib/healthos/plugins')
archive, manifest, revision, secret = sys.argv[1:]
with installed_tree(root/'code', archive, manifest, 10002) as (_, entries):
    assert entries['first.py'] == revision
for name, val in [('state/recovery-demo.json', None), ('secrets/recovery-demo.token', secret)]:
    path = root/name
    s = path.stat()
    assert s.st_uid == s.st_gid == 10001 and stat.S_IMODE(s.st_mode) == 0o600
    assert path.parent.stat().st_uid == 10001 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    if val:
        assert hashlib.sha256(path.read_bytes()).hexdigest() == val
    else:
        assert path.read_bytes() == b'{"enabled":false}'
assert '/var/lib/healthos/plugin-helper ' not in Path('/proc/self/mountinfo').read_text()
assert not os.access('/var/lib/healthos/plugin-helper/connection', os.R_OK)
"""

# Reproduce the distinct grants made by plugin_migration_runner.grant_projections.
PROJECTION = """
SET ROLE healthos_plugin_ddl;
CREATE TABLE healthos_plugins.plg_recovery__demo_metrics
    (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, value integer NOT NULL);
CREATE TABLE healthos_plugins.plg_recovery__demo_version
    (version_num varchar(32) PRIMARY KEY);
INSERT INTO healthos_plugins.plg_recovery__demo_metrics(value) VALUES(37);
INSERT INTO healthos_plugins.plg_recovery__demo_version VALUES('first');
GRANT SELECT, INSERT, UPDATE, DELETE ON healthos_plugins.plg_recovery__demo_metrics TO healthos_app;
GRANT USAGE, SELECT ON SEQUENCE healthos_plugins.plg_recovery__demo_metrics_id_seq TO healthos_app;
GRANT SELECT ON healthos_plugins.plg_recovery__demo_version TO healthos_app;
"""

INSPECT = """
SELECT v.archive_sha256,v.manifest_sha256,r.sha256,a.version_num,
  s.values->>'interval', x.version_num, m.value,
  (SELECT count(*)=3 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
   WHERE n.nspname='healthos_plugins' AND c.relname IN
     ('plg_recovery__demo_metrics','plg_recovery__demo_metrics_id_seq','plg_recovery__demo_version')
   AND c.relowner='healthos_plugin_ddl'::regrole),
  has_sequence_privilege('healthos_app','healthos_plugins.plg_recovery__demo_metrics_id_seq','USAGE')
   AND NOT has_sequence_privilege(
      'healthos_app','healthos_plugins.plg_recovery__demo_metrics_id_seq','UPDATE'),
  has_table_privilege('healthos_app','healthos_plugins.plg_recovery__demo_version','SELECT')
   AND NOT has_table_privilege('healthos_app','healthos_plugins.plg_recovery__demo_version',
                               'INSERT,UPDATE,DELETE,TRUNCATE,MAINTAIN'),
  (SELECT bool_and(has_table_privilege(
       'healthos_app','healthos_plugins.plg_recovery__demo_metrics',priv))
   FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE']) priv)
   AND NOT has_table_privilege(
          'healthos_app','healthos_plugins.plg_recovery__demo_metrics','TRUNCATE')
FROM public.plugin_versions v JOIN public.plugin_applied_revisions r USING (plugin_id)
JOIN public.plugin_settings s USING (plugin_id) CROSS JOIN public.alembic_version a
CROSS JOIN healthos_plugins.plg_recovery__demo_version x
CROSS JOIN healthos_plugins.plg_recovery__demo_metrics m
WHERE v.plugin_id='recovery.demo' AND r.revision=x.version_num
"""


def tool(env, project, *args):
    return subprocess.check_output(
        [sys.executable, BACKUP_TOOL, *map(str, args)],
        cwd=ROOT,
        env={**env, "COMPOSE_PROJECT_NAME": project},
        text=True,
    ).strip()


def restore_plugin_projection(env, project, dump, target):
    tool(env, project, "restore-projection", dump, "--database", target)


def seed_projection(query, digests):
    archive, manifest, revision = digests
    query(
        "health",
        f"""
        INSERT INTO installed_plugins (id,state,registry_identity)
          VALUES('recovery.demo','disabled','fixture');
        INSERT INTO plugin_versions (plugin_id,version,repository,tag,"commit",
          archive_sha256,manifest_sha256,
          manifest,migrations,publisher,directory_generation,checker_version)
          VALUES('recovery.demo','1.0.0','https://github.com/example/recovery','v1.0.0',
          repeat('0',40),
          '{archive}','{manifest}','{{}}','[]','{{}}',1,'1');
        INSERT INTO plugin_operations (id,plugin_id,actor,action,idempotency_key,
          request_sha256,candidate,
          before_generation,desired_generation,stage,status)
          VALUES('00000000-0000-4000-8000-000000000018',
          'recovery.demo','operator','install','fixture',repeat('1',64),'{{}}',0,1,'ready','succeeded');
        INSERT INTO plugin_settings (plugin_id,schema_version,values,generation)
          VALUES('recovery.demo',1,'{{"interval":7}}',1);
        {PROJECTION}
        INSERT INTO public.plugin_applied_revisions
          (plugin_id,revision,parents,path,sha256,operation_id)
          VALUES('recovery.demo','first','[]','first.py','{revision}','00000000-0000-4000-8000-000000000018');
    """,
    )
    inventory = query("health", INSPECT).split("|")
    if (
        inventory[:3] != digests
        or not inventory[3]
        or inventory[4:] != ["7", "first", "37", "t", "t", "t", "t"]
    ):
        raise RuntimeError("plugin database recovery seed failed")
    return inventory


def drill_digest_queries():
    # The plugin versions and projection are seeded by seed_projection above.
    return {
        table: (
            "SELECT coalesce(string_agg(to_jsonb(seed_row)::text, E'\\n' "
            "ORDER BY to_jsonb(seed_row)::text COLLATE \"C\"), '') FROM " + table + " AS seed_row"
        )
        for table in (
            "public.manual_measurements",
            "public.plugin_versions",
            "healthos_plugins.plg_recovery__demo_metrics",
        )
    }


def verify_restored_files(env, project, restored, digests, secret):
    mounts = []
    for part, path in (
        ("plugin_code", "code"),
        ("plugin_state", "state"),
        ("plugin_secrets", "secrets"),
    ):
        if not re.fullmatch("[0-9a-f]{64}", restored[part]):
            raise RuntimeError("invalid scratch volume")
        mounts.extend(
            [
                "--mount",
                f"type=volume,source={restored[part]},destination=/var/lib/healthos/plugins/{path},readonly,volume-nocopy",
            ]
        )
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--user",
            "10001:10001",
            "--cap-drop",
            "ALL",
            "--entrypoint",
            "python",
            *mounts,
            project + "-app:latest",
            "-c",
            VERIFY_FILES,
            *digests,
            secret,
        ],
        env=env,
        check=True,
    )


def verify_restored_projection(query, inventory, *, target="health_restore"):
    if query(target, INSPECT).split("|") != inventory:
        raise RuntimeError("restored plugin inventory, revisions or database rights differ")
    query(
        target,
        """
        BEGIN;
        SET LOCAL ROLE healthos_app;
        INSERT INTO healthos_plugins.plg_recovery__demo_metrics(value) VALUES (44);
        UPDATE healthos_plugins.plg_recovery__demo_metrics SET value=45 WHERE value=44;
        DELETE FROM healthos_plugins.plg_recovery__demo_metrics WHERE value=45;
        RESET ROLE;
        SET LOCAL ROLE healthos_plugin_ddl;
        ALTER TABLE healthos_plugins.plg_recovery__demo_metrics ADD COLUMN source_label text;
        ROLLBACK;
    """,
    )
    if target == "health":
        try:
            query(
                target,
                "BEGIN; SET LOCAL ROLE healthos_app; "
                "UPDATE healthos_plugins.plg_recovery__demo_version SET version_num='forbidden'; "
                "ROLLBACK;",
            )
        except subprocess.CalledProcessError as exc:
            if "permission denied" not in (exc.stderr or ""):
                raise
        else:
            raise RuntimeError("Cold runtime login could write a projection revision")


@dataclass(frozen=True)
class BackupChecks:
    backup_restore: Callable
    cold_restore: Callable

    def __call__(self, env, *, owned_drill=False):
        return self.backup_restore(env, owned_drill=owned_drill)


def verify_plugin_recovery(env, *, project, compose, backup_restore):
    if not re.fullmatch(r"healthos-smoke-[0-9]+-[0-9a-f]{8}", project):
        raise ValueError("this recovery drill requires the disposable Compose smoke stack")
    compose("stop", "app", "plugin-migrations", env=env, capture=True)

    def seed(service, source):
        return compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--entrypoint",
            "python",
            service,
            "-c",
            source,
            env=env,
            capture=True,
        ).stdout.strip()

    def query(db, sql):
        return compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-XAtq",
            "-U",
            "health",
            "-d",
            db,
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            sql,
            env=env,
            capture=True,
        ).stdout.strip()

    digests = json.loads(seed("plugin-migrations", SEED_CODE))
    secret = seed("app", SEED_SETTINGS)
    if len(digests) != 3 or not all(re.fullmatch("[0-9a-f]{64}", d) for d in [*digests, secret]):
        raise RuntimeError("recovery seed inventory is incomplete")
    inventory = seed_projection(query, digests)
    # Existing encrypted pg_dump and restore.sh run with both writers still stopped.
    backup_env = backup_restore(env, owned_drill=True)
    (dump,) = (ROOT / backup_env["BACKUP_HOST_DIR"]).glob("health-*.dump.*")
    sidecar = Path(tool(backup_env, project, "save", dump))
    restored = {}
    try:
        restored = json.loads(tool(backup_env, project, "restore", dump))
        verify_restored_files(env, project, restored, digests, secret)
        restore_plugin_projection(backup_env, project, dump, "health_restore")
        verify_restored_projection(query, inventory)
        if isinstance(backup_restore, BackupChecks):
            backup_restore.cold_restore(backup_env, dump, (inventory, digests, secret))
    finally:
        if restored:
            subprocess.run(
                ["docker", "volume", "rm", *restored.values()],
                env=env,
                check=True,
                stdout=subprocess.DEVNULL,
            )
        sidecar.unlink()
    print(
        "Paired encrypted recovery passed: helper-published code, state, private secret, "
        "settings, revisions and projection ownership/ACLs."
    )
    return backup_env
