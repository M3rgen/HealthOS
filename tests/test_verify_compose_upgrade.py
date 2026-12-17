"""Exercise the old archive upgrade drill without starting Docker or PostgreSQL."""

import subprocess

import pytest

from scripts import verify_compose as verifier

SEED = "20261122_0047"
REFUSAL = "provision-app-role: managed deployments require a separate application role and password"
RUN = ("run", "--rm", "--no-deps", "-T")
LEGACY = (*RUN, "migrate", "python", "-m", "scripts.provision_app_role")


def legacy_result(command, seed, *, check, failure):
    if seed.startswith("INSERT INTO installed_plugins"):
        assert not check
        code = 0 if failure == "accepted" else 2
        return subprocess.CompletedProcess(command, code, "", "new install")
    assert check and seed.startswith("INSERT INTO plugin_payload_chunks")
    message = "" if failure == "unrecognized" else "existing install"
    return subprocess.CompletedProcess(command, 0, message, "")


@pytest.mark.parametrize(
    "service, result, failure",
    [
        ("", "", None),
        ("legacy", "accepted", "legacy provisioning accepted"),
        ("legacy", "unrecognized", "legacy provisioning did not recognize"),
        ("migrate", "accepted", "migrate did not refuse"),
        ("migrate", "wrong error", "migrate did not refuse"),
        ("migrate", "advanced", "migrate changed the archive revision"),
        ("provision-app-role", "accepted", "provision-app-role did not refuse"),
        ("app", "stale", "application role opt-in did not migrate the archive to head"),
    ],
)
def test_existing_install_drill_checks_schema_and_role_before_start(
    monkeypatch, service, result, failure
):
    commands = []
    revision = ""
    measurement_count = "0"
    role = ""

    def run(command, *, cwd, env, check, text, capture_output):
        nonlocal revision, measurement_count, role
        arguments = tuple(command[4:])
        commands.append(arguments)
        if not role and arguments[-1] != "app":
            assert env["POSTGRES_APP_USER"] == env["POSTGRES_APP_PASSWORD"] == ""
        status, stdout, stderr = 0, "", ""
        if arguments == (*RUN, "migrate", "alembic", "upgrade", SEED):
            revision = SEED
        elif arguments == LEGACY:
            assert revision == SEED and measurement_count == "0"
            failure = result if service == "legacy" else ""
            return legacy_result(command, commands[-2][-1], check=check, failure=failure)
        elif arguments in [(*RUN, name) for name in ("migrate", "provision-app-role")]:
            assert not check and measurement_count == "1"
            status, stderr = 2, REFUSAL
            if arguments[-1] == service:
                status, stderr = {
                    "accepted": (0, ""),
                    "wrong error": (2, "unrelated failure"),
                }.get(result, (status, stderr))
                if result == "advanced":
                    revision = verifier.EXPECTED_REVISION
        elif arguments[:3] == ("exec", "-T", "postgres"):
            sql = arguments[-1]
            if sql.startswith("INSERT INTO manual_measurements"):
                measurement_count = "1"
            stdout = {
                "SELECT version_num FROM alembic_version ORDER BY version_num": revision,
                "SELECT count(*) FROM manual_measurements": measurement_count,
                "SELECT count(*) FROM pg_roles WHERE rolname = 'healthos_app'": "0",
            }.get(sql, "")
        elif arguments[:1] == ("up",) and arguments[-1] == "app":
            assert env["POSTGRES_APP_USER"] == verifier.APP_ROLE
            assert env["POSTGRES_APP_PASSWORD"]
            role = env["POSTGRES_APP_USER"]
            if result != "stale":
                revision = verifier.EXPECTED_REVISION
        elif arguments == verifier.app_login_probe():
            stdout = role
        return subprocess.CompletedProcess(command, status, stdout, stderr)

    monkeypatch.setattr(verifier, "free_port", lambda: "23107")
    monkeypatch.setattr(verifier.subprocess, "run", run)
    if failure:
        with pytest.raises(RuntimeError, match=failure):
            verifier.run_existing_install_upgrade_drill(env={})
        if service != "app":
            assert not role
    else:
        verifier.run_existing_install_upgrade_drill(env={})
        runs = [command for command in commands if command[0] == "run"]
        assert runs == [
            (*RUN, "migrate", "alembic", "upgrade", SEED),
            LEGACY,
            LEGACY,
            (*RUN, "migrate"),
            (*RUN, "provision-app-role"),
        ]
        assert role == verifier.APP_ROLE
    assert commands[-1] == ("--profile", "backup", "down", "--volumes", "--remove-orphans")
