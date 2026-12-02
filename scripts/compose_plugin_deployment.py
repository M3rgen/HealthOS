"""Inspect the running isolation boundary and authenticate the actual migration socket."""

import json
from pathlib import PurePosixPath

if __package__:
    from . import compose_plugin_worker
else:
    import compose_plugin_worker

ROOT = "/var/lib/healthos"
PATHS = {
    "plugin_code": (f"{ROOT}/plugins/code", 10002, 0o750),
    "plugin_state": (f"{ROOT}/plugins/state", 10001, 0o700),
    "plugin_secrets": (f"{ROOT}/plugins/secrets", 10001, 0o700),
    "plugin_socket": ("/run/healthos-plugins", 10002, 0o750),
    "plugin_credential": (f"{ROOT}/plugin-helper", 10002, 0o700),
}
MOUNTS = {
    "app": {
        "plugin_code": False,
        "plugin_state": True,
        "plugin_secrets": True,
        "plugin_socket": False,
    },
    "plugin-migrations": {"plugin_code": True, "plugin_socket": True, "plugin_credential": False},
    "provision-app-role": {"plugin_credential": True},
}


def verify(env, *, project, compose, docker, verify_runtime):
    for service, expected in MOUNTS.items():
        cid = compose("ps", "--all", "--quiet", service, env=env, capture=True).stdout.strip()
        inspection = json.loads(docker("inspect", cid, env=env, capture=True).stdout)[0]
        verify_runtime(service, inspection)
        targets = {
            mount["Destination"]: (mount.get("Name"), mount["RW"])
            for mount in inspection["Mounts"]
            if mount.get("Type") != "tmpfs"
        }
        for volume, (path, _, _) in PATHS.items():
            if volume in expected:
                if targets.get(path) != (project + "_" + volume, expected[volume]):
                    raise RuntimeError(f"{service}: incorrect live mount at {path}")
            elif path in targets:
                raise RuntimeError(f"{service}: unexpected private mount at {path}")
        if service == "app":
            targets.pop("/run/healthos-backup", None)
        if set(targets) != {PATHS[key][0] for key in expected}:
            raise RuntimeError(f"{service}: unexpected live bind or volume")
        if service == "provision-app-role":
            continue
        actual = {
            item.partition("=")[0]: item.partition("=")[2] for item in inspection["Config"]["Env"]
        }
        if env["POSTGRES_PASSWORD"] in "".join(actual.values()):
            raise RuntimeError(f"{service}: owner credential in runtime")
        if service == "plugin-migrations":
            if set(actual) & {"DATABASE_URL", "APP_UI_TOKEN", "BACKUP_KEY_FILE"}:
                raise RuntimeError("web or backup credentials in helper environment")
            if inspection["HostConfig"].get("PortBindings"):
                raise RuntimeError("helper publishes a host port")
        else:
            if "HEALTHOS_PLUGIN_MIGRATION_DSN_FILE" in actual:
                raise RuntimeError("helper credential configured in web runtime")
        code = ["import os, stat", "from pathlib import Path"]
        for key in expected:
            path, uid, mode = PATHS[key]
            code += [
                f"s=Path({path!r}).stat()",
                f"assert s.st_uid == {uid} and stat.S_IMODE(s.st_mode) == {mode}",
            ]
        if service == "app":
            code += [
                "from app.core.plugin_helper_protocol import verified_helper",
                "assert os.getuid() == 10001",
                "path=Path(os.environ['HEALTHOS_PLUGIN_MIGRATION_SOCKET'])",
                "with verified_helper(path, 10002): pass",
            ]
        else:
            path = str(PurePosixPath(PATHS["plugin_credential"][0]) / "connection")
            code += [
                "assert os.getuid() == 10002",
                f"s=Path({path!r}).stat()",
                "assert s.st_uid == 10002 and stat.S_IMODE(s.st_mode) == 0o600",
            ]
        compose("exec", "-T", service, "python", "-c", "\n".join(code), env=env, capture=True)

    compose_plugin_worker.verify_empty(env, compose=compose, docker=docker)
