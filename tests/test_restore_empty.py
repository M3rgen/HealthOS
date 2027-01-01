"""Offline cold admission, reservation and handoff contracts."""

import copy
import json
import os
import subprocess
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import recovery_handoff as handoff
from scripts import restore_archive as restore
from scripts.recovery_resources import PGDATA, Attempt, Journals, Receipt, RecoveryError

PROJECT = "fixture-cold"
OWNER = "4ac2a43aa76f89255eeeeb4f33c10dac"
APP = "366f36664c89c44f00d23e777adc6971"
ID = "a" * 64
IMAGE = "sha256:" + ID


class Engine:
    id = "fixture-daemon"
    endpoint = SimpleNamespace(host="unix:///fixture.sock", tls=())
    seed = None

    def __init__(self, selection):
        self.selection = selection
        self.calls = []
        self.objects = {}
        self.mounts = {}
        self.base = model(selection)

    def image(self, reference, **kwargs):
        self.calls.append(("inspect-image", reference))
        return IMAGE

    def names(self, kind, *filters):
        self.calls.append(("ls", kind, *filters))
        if filters and filters[0].startswith("volume="):
            return self.mounts.get(filters[0][7:], set())
        if filters == ("label=com.docker.compose.project.working_dir",):
            return set(self.objects.get((kind, "working_dir"), ()))
        if filters:
            return set(self.objects.get((kind, "labelled"), ()))
        return set(self.objects.get(kind, ()))

    def inspect(self, kind, name):
        self.calls.append(("inspect", kind, name))
        return self.objects[(kind, name)]

    def run(self, *args):
        self.calls.append(args)
        assert args[0] == "compose"
        effective = isinstance(args[args.index("--file") + 1], str)
        assert effective and args[:7] == (
            "compose",
            "--project-directory",
            str(self.selection.install),
            "--project-name",
            PROJECT,
            "--env-file",
            str(self.selection.env_file),
        )
        assert args[-5:] == ("--profile", "*", "config", "--format", "json")
        result = copy.deepcopy(self.base)
        if args.count("--file") == 2:
            override = json.loads(Path(args[-6]).read_text())
            result["volumes"].update(override["volumes"])
        return json.dumps(result).encode()


def model(selection):
    owner = f"postgresql+asyncpg://health:{OWNER}@postgres:5432/health"
    runtime = f"postgresql+asyncpg://healthos_app:{APP}@postgres:5432/health"
    pg = restore._postgres_image()
    services = {
        "app": {
            "build": {"context": str(selection.install)},
            "environment": {"DATABASE_URL": runtime},
            "image": selection.app_ref,
        },
        "postgres": {
            "networks": {"database": None},
            "image": pg,
            "environment": {
                "POSTGRES_DB": "health",
                "POSTGRES_USER": "health",
                "POSTGRES_PASSWORD": OWNER,
            },
        },
        "migrate": {"environment": {"DATABASE_URL": owner}, "image": selection.app_ref},
        "provision-app-role": {
            "environment": {
                "DATABASE_URL": owner,
                "POSTGRES_APP_USER": "healthos_app",
                "POSTGRES_APP_PASSWORD": APP,
            },
            "image": selection.app_ref,
        },
        "plugin-migrations": {"image": selection.app_ref},
        "backup": {
            "image": pg,
            "environment": {
                "PGHOST": "postgres",
                "PGUSER": "health",
                "PGDATABASE": "health",
                "PGPASSWORD": OWNER,
            },
        },
        "caddy": {"image": "fixture-caddy"},
    }
    return {
        "name": PROJECT,
        "services": services,
        "networks": {"database": {"name": PROJECT + "_database", "internal": True}},
        "volumes": {
            key: {"name": PROJECT + "_" + key} for key in (*handoff.VOLUMES, "plugin_state")
        },
    }


@pytest.fixture
def cold(tmp_path, monkeypatch):
    install = tmp_path / "install"
    install.mkdir()
    monkeypatch.setattr(handoff, "state_root", lambda _: tmp_path / "private" / "recovery")
    (install / handoff.BASE).write_bytes((restore.ROOT / handoff.BASE).read_bytes())
    selection = handoff.select_install(install, PROJECT, None)
    selection.env_file.write_text("COMPOSE_FILE=docker-compose.yml\n")
    selection.env_file.chmod(0o600)
    dump = install / "- literal $ ' \" ;.dump"
    dump.write_bytes(b"PGDMP synthetic")
    engine = Engine(selection)
    monkeypatch.setattr(handoff, "cold_engine", lambda *_, **_kw: (engine.endpoint, engine))
    cli = ["--install-dir", str(install), "--project", PROJECT]
    return SimpleNamespace(
        selection=selection,
        dump=dump,
        engine=engine,
        cli=cli,
        command=["into-empty", *cli, "--", str(dump)],
    )


def tree(path):
    return {
        entry.relative_to(path): entry.read_bytes() if entry.is_file() else None
        for entry in path.rglob("*")
    }


@pytest.mark.parametrize(
    ("kind", "name", "labelled"),
    [
        ("container", "stopped-orphan", True),
        ("container", PROJECT + "-app-1", False),
        ("container", PROJECT + "_backup_run_a1b2", False),
        ("volume", PROJECT + "_plugin_state", False),
        ("volume", "unattached", True),
        ("network", PROJECT + "_database", False),
        ("network", "standalone", True),
    ],
)
def test_occupied_project_refuses_without_state_or_database_probe(
    cold, tmp_path, kind, name, labelled
):
    cold.engine.objects[kind] = {name}
    if labelled:
        cold.engine.objects[kind, "labelled"] = {name}
    before = tree(tmp_path)
    assert restore.main(cold.command) == 2
    assert tree(tmp_path) == before
    assert {call[0] for call in cold.engine.calls} == {"compose", "ls"}


@pytest.mark.parametrize(
    "setting",
    [
        "COMPOSE_FILE=docker-compose.yml:extra.yml",
        "COMPOSE_ENV_FILES=/other/settings",
        "COMPOSE_PROJECT_NAME=wrong",
        "DOCKER_HOST=unix:///other.sock",
        "DATABASE_URL=postgresql://elsewhere/health",
        "PGHOST=elsewhere",
    ],
)
def test_installer_selection_is_required_and_refusal_redacts(cold, tmp_path, setting, capsys):
    cold.selection.env_file.write_text(setting + "\n")
    before = tree(tmp_path)
    assert restore.main(cold.command) == 2
    assert setting not in capsys.readouterr().err
    assert tree(tmp_path) == before
    assert not cold.engine.calls


@pytest.mark.parametrize("override", [*handoff.CONVENTIONAL, "unsafe.yml"])
def test_override_never_reaches_compose(cold, override):
    path = cold.selection.install / override
    path.write_text("services:\n  migrate:\n    environment:\n      PGHOST: another\n")
    cli = (
        cold.command
        if override != "unsafe.yml"
        else [
            *cold.command[:-2],
            "--compose-file",
            handoff.BASE,
            "--compose-file",
            override,
            *cold.command[-2:],
        ]
    )
    assert restore.main(cli) == 2
    assert not cold.engine.calls
    assert not cold.selection.state.exists()


@pytest.mark.parametrize(
    "bad_model", ["destination", "mount", "external", "port", "network", "missing"]
)
def test_unexpected_resolved_model_is_rejected(cold, bad_model):
    services = cold.engine.base["services"]
    if bad_model == "destination":
        services["migrate"]["environment"]["DATABASE_URL"] += "?host=elsewhere"
    elif bad_model == "mount":
        services["postgres"]["volumes"] = [
            {"type": "bind", "source": "/other/target", "target": PGDATA, "read_only": False}
        ]
    elif bad_model == "external":
        cold.engine.base["volumes"]["postgres_data"]["external"] = True
    elif bad_model == "port":
        services["postgres"]["ports"] = [{"target": 5432}]
    elif bad_model == "network":
        cold.engine.base["networks"]["database"]["internal"] = False
    else:
        services.pop("backup")
    assert restore.main(cold.command) == 2
    assert [call[0] for call in cold.engine.calls] == ["compose"]
    assert not cold.selection.state.exists()


def prepare_attempt(target):
    attempt = target.attempt
    attempt.target_identity = ("4567", "health", "16384")
    attempt.source_identity = ("1234", "health")
    attempt.revisions = ("fixture-old",)
    for role, name in zip(handoff.VOLUMES.values(), ("b" * 64, "c" * 64), strict=True):
        attempt.receipts[role] = Receipt(ID, name)
        target.engine.mounts[name] = {attempt.plan.name(role)}
        target.engine.objects["volume", name] = {
            "Name": name,
            "Driver": "local",
            "Scope": "local",
            "Mountpoint": f"/test/{name}",
            "CreatedAt": "2031-01-02T03:04:05Z",
        }


UNREPRODUCIBLE_LINE = "Records not reproducible / Yeniden üretilemeyen kayıtlar: "


@pytest.mark.parametrize(
    ("unreproducible", "extra"),
    [
        pytest.param(0, [], id="none"),
        pytest.param(2, [UNREPRODUCIBLE_LINE + "2"], id="counted"),
        pytest.param(None, [UNREPRODUCIBLE_LINE + "unknown / bilinmiyor"], id="unknown"),
    ],
)
def test_private_transfer_preserves_exact_storage_and_no_status(
    cold, monkeypatch, capsys, unreproducible, extra
):
    @contextmanager
    def isolated(root, *, endpoint):
        assert root == cold.selection.state and endpoint == cold.engine.endpoint
        yield cold.engine

    monkeypatch.setattr(restore, "docker_engine", isolated)
    # The shell check below compares these with the handoff: start from a clean shell
    # (a Colima user often exports DOCKER_HOST).
    for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "COMPOSE_PATH_SEPARATOR"):
        monkeypatch.delenv(key, raising=False)

    def reserve(target):
        plan = target.attempt.plan
        name = plan.name("reservation")
        target.attempt.receipts["reservation"] = Receipt(ID)
        cold.engine.objects["container", "labelled"] = {name}
        cold.engine.objects["container", name] = {
            "Id": ID,
            "Name": "/" + name,
            "Image": IMAGE,
            "State": {"Status": "created"},
            "Config": {"Labels": plan.labels("reservation")},
        }

    monkeypatch.setattr(restore.Target, "reserve", reserve)
    monkeypatch.setattr(restore.Target, "check", lambda self: ID)

    def perform(target, backup, args, summary, *, credentials):
        assert backup.archive.read() == b"PGDMP synthetic"
        assert backup.name == cold.dump.name
        assert credentials.owner == OWNER and credentials.runtime == APP
        prepare_attempt(target)
        # What the core verification read from `healthos verify` (restore.verify_core).
        summary.unreproducible = unreproducible

    def detach(self, engine, *, transfer=False):
        assert transfer
        assert (cold.selection.state / handoff.HANDOFF).is_file()
        assert not (cold.selection.state / handoff.READY).exists()
        self.receipts = {"reservation": self.receipts["reservation"]}
        engine.mounts.clear()

    monkeypatch.setattr(restore, "_perform", perform)
    monkeypatch.setattr(Attempt, "cleanup", detach)
    for key in ("COMPOSE_FILE", "COMPOSE_PROJECT_NAME", "COMPOSE_ENV_FILES", "POSTGRES_PASSWORD"):
        monkeypatch.setenv(key, "unrelated-caller")
    assert restore.main(cold.command) == 0
    receipt = json.loads((cold.selection.state / handoff.HANDOFF).read_bytes())
    assert receipt["content"] == "restored_unverified"
    assert receipt["target"] == ["4567", "health", "16384"]
    assert receipt["source"] == ["1234", "health"]
    assert receipt["before_migration"] == ["fixture-old"]
    assert receipt["reservation"] == ID
    assert receipt["backup"]["path"] == str(cold.dump)
    assert not (cold.selection.install / "backup-status").exists()
    for path in (cold.selection.state / handoff.HANDOFF, cold.selection.state / handoff.OVERRIDE):
        assert path.stat().st_mode & 0o777 == 0o600
        assert OWNER not in path.read_text()
        assert APP not in path.read_text()
    out = capsys.readouterr().out
    assert "not verified" in out
    # Printed after the plugin line only when not 0; the receipt above is the same either way.
    lines = out.splitlines()
    plugin = next(i for i, line in enumerate(lines) if line.startswith("Plugin recovery / "))
    assert [line for line in lines if line.startswith(UNREPRODUCIBLE_LINE)] == extra
    assert lines[plugin + 1 : plugin + 1 + len(extra)] == extra
    assert lines[plugin + 1 + len(extra)].startswith("Duration / Süre: ")
    assert restore.main(cold.command) == 2

    checked = ["check-handoff", *cold.cli]
    assert restore.main(checked) == 2
    cold.selection.env_file.write_text(
        f"COMPOSE_PROJECT_NAME={PROJECT}\nCOMPOSE_FILE={':'.join(receipt['files'])}\n"
    )
    for key in ("COMPOSE_FILE", "COMPOSE_PROJECT_NAME"):
        monkeypatch.delenv(key)
    assert restore.main(["check-handoff", *cold.cli, "--action", "start-postgres"]) == 2
    assert not any("up" in call for call in cold.engine.calls)
    monkeypatch.delenv("COMPOSE_ENV_FILES")
    assert restore.main(checked) == 0
    key = receipt["storage"]["postgres_data"]["Name"]
    cold.engine.mounts[key] = {"foreign-stopped"}
    assert restore.main(checked) == 2
    cold.engine.mounts.clear()
    (cold.selection.state / handoff.READY).unlink()
    assert restore.main(checked) == 2


def test_modified_checkout_cannot_validate_its_own_base(cold, monkeypatch):
    base = cold.selection.install / handoff.BASE
    base.write_bytes(base.read_bytes() + b"\n# fixture edit\n")
    monkeypatch.setattr(restore, "ROOT", cold.selection.install)
    assert restore.main(cold.command) == 2
    assert not cold.engine.calls
    assert not cold.selection.state.exists()


def test_postgres_start_uses_checked_files_then_rechecks_the_running_target(cold, monkeypatch):
    override = cold.selection.state / handoff.OVERRIDE
    expected = handoff.CheckedHandoff({}, None, cold.engine.base, (override,))
    running_checks = []

    def check(_engine, _model, *, running, **_kwargs):
        running_checks.append(running)
        return expected

    calls = []
    monkeypatch.setattr(cold.engine, "run", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(handoff, "check_handoff", check)
    args = SimpleNamespace(
        action="start-postgres",
        running=False,
        backup_config=None,
        spool_dir=None,
        time_limit_factor=1,
    )
    assert (
        restore._dispatch_handoff(
            args, cold.engine, handoff.ColdModel(cold.selection, cold.engine.base), -1, ()
        )
        == 0
    )
    assert running_checks == [False, True]
    assert calls == [
        (
            "compose",
            "--project-directory",
            str(cold.selection.install),
            "--project-name",
            PROJECT,
            "--env-file",
            str(cold.selection.env_file),
            "--file",
            str(cold.selection.files[0]),
            "--file",
            str(override),
            "up",
            "-d",
            "--wait",
            "--no-deps",
            "--no-recreate",
            "--no-build",
            "--pull",
            "never",
            "postgres",
        )
    ]


def test_other_project_in_installation_refuses_before_mutation(cold):
    cold.engine.objects["container", "working_dir"] = {"foreign"}
    cold.engine.objects["container", "foreign"] = {
        "Config": {
            "Labels": {
                handoff.PROJECT_LABEL: "other-project",
                "com.docker.compose.project.working_dir": str(cold.selection.install),
            }
        },
    }
    assert restore.main(cold.command) == 2
    assert not cold.selection.state.exists()


def test_listed_container_that_vanished_is_not_an_occupant(cold, monkeypatch):
    # Another project's `compose run --rm` one-off disappears between listing and inspection.
    listed = {"other-one-off"}
    cold.engine.objects["container", "working_dir"] = listed
    cold.engine.base["services"]["app"]["ports"] = [
        {"host_ip": "127.0.0.1", "published": "18433", "protocol": "tcp"}
    ]
    cold.engine.objects["container"] = listed
    inspect = cold.engine.inspect

    def vanished(kind, name):
        if name == "other-one-off":
            listed.clear()
            raise subprocess.CalledProcessError(1, ["docker", kind, "inspect", name])
        return inspect(kind, name)

    monkeypatch.setattr(cold.engine, "inspect", vanished)
    monkeypatch.setattr(handoff.socket, "socket", _Bindable)
    model = handoff.ColdModel(cold.selection, cold.engine.base)
    model.occupancy(cold.engine)
    listed.add("other-one-off")
    model.ports_available(cold.engine)
    # Still listed but not inspectable: refuse, never guess.
    monkeypatch.setattr(
        cold.engine,
        "inspect",
        lambda kind, name: (_ for _ in ()).throw(subprocess.CalledProcessError(1, ["docker"])),
    )
    listed.add("other-one-off")
    with pytest.raises(subprocess.CalledProcessError):
        model.occupancy(cold.engine)
    listed.add("other-one-off")
    with pytest.raises(subprocess.CalledProcessError):
        model.ports_available(cold.engine)


class _Bindable:
    def __init__(self, *_args):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def setsockopt(self, *_args):
        pass

    def bind(self, *_args):
        pass


def test_docker_port_reservation_refuses_before_binding(cold, monkeypatch, capsys):
    cold.engine.base["services"]["app"]["ports"] = [
        {"host_ip": "127.0.0.1", "published": "18432", "protocol": "tcp"}
    ]
    cold.engine.objects["container"] = {"foreign"}
    cold.engine.objects["container", "foreign"] = {
        "NetworkSettings": {"Ports": {"8000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "18432"}]}},
    }
    monkeypatch.setattr(
        handoff.socket, "socket", lambda *_: pytest.fail("Docker already owns the port")
    )
    assert restore.main(cold.command) == 2
    assert not cold.selection.state.exists()
    assert handoff.PORT_IN_USE in capsys.readouterr().err


def test_held_application_port_refuses_and_names_the_port(cold, capsys):
    # The installer's default port, held by an unrelated process on the same host.
    import socket

    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        cold.engine.base["services"]["app"]["ports"] = [
            {"host_ip": "127.0.0.1", "published": str(holder.getsockname()[1]), "protocol": "tcp"}
        ]
        assert restore.main(cold.command) == 2
    assert not cold.selection.state.exists()
    assert handoff.PORT_IN_USE in capsys.readouterr().err
    assert not any(call and call[0] == "compose" and "up" in call for call in cold.engine.calls)


def test_wrong_plugin_ciphertext_never_reaches_decryptor(cold, monkeypatch):
    def decrypt(*_args, **_kwargs):
        pytest.fail("Changed ciphertext reached the decryptor")

    monkeypatch.setattr(restore.subprocess, "run", decrypt)
    with cold.dump.open("rb") as stream, ExitStack() as stack:
        backup = restore.Backup(-1, cold.dump.name, stream, None)
        with pytest.raises(RecoveryError, match="inventory_invalid"):
            restore._pinned_plaintext(stack, backup, "0" * 64, cold.dump.parent)


def test_final_overlay_cannot_alter_provisioning_route(cold, monkeypatch):
    copy = cold.selection.install / "docker-compose.map.yml"
    copy.write_bytes((restore.ROOT / copy.name).read_bytes())
    unsafe = model(cold.selection)
    unsafe["services"]["provision-app-role"]["command"] = ["unexpected-command"]
    monkeypatch.setattr(cold.engine, "run", lambda *_: json.dumps(unsafe).encode())
    with pytest.raises(RecoveryError, match="target_changed"):
        handoff.final_model(
            cold.engine,
            cold.selection,
            model(cold.selection),
            (cold.selection.state / handoff.OVERRIDE, copy),
            {},
        )


def test_plugin_mappings_cannot_be_reused_with_another_handoff(cold):
    with handoff.cold_state(cold.selection, create=True) as directory:
        handoff.record_plugins(directory, {"attempt": "original"}, {})
        with pytest.raises(RecoveryError, match="target_changed"):
            handoff.checked_plugin_override(
                cold.engine, cold.selection, {"attempt": "different"}, recovery=True
            )
    assert not cold.engine.calls


def test_cold_failure_after_restore_keeps_private_stage_receipt(cold, monkeypatch, capsys):
    @contextmanager
    def isolated(*_args, **_kw):
        yield cold.engine

    monkeypatch.setattr(restore, "docker_engine", isolated)
    monkeypatch.setattr(restore.Target, "reserve", lambda self: None)
    stopped = []

    def fail(target, backup, args, summary, *, credentials):
        target.attempt.advance("restore_committed")
        raise RecoveryError("role_failed")

    monkeypatch.setattr(restore, "_perform", fail)
    monkeypatch.setattr(handoff, "stop_staged", lambda *args: stopped.append(args))
    assert restore.main(cold.command) == 1
    assert len(stopped) == 1
    assert "already be committed" in capsys.readouterr().err
    (journal,) = (cold.selection.state / "attempts").glob("*.json")
    assert json.loads(journal.read_text())["phase"] == "restore_committed"
    assert not (cold.selection.state / handoff.HANDOFF).exists()
    assert restore.main(cold.command) == 2


def test_cold_time_limit_is_named_on_the_terminal_and_in_the_private_journal(
    cold, monkeypatch, capsys
):
    @contextmanager
    def isolated(*_args, **_kw):
        yield cold.engine

    monkeypatch.setattr(restore, "docker_engine", isolated)
    monkeypatch.setattr(restore.Target, "reserve", lambda self: None)
    seen = []

    def fail(target, backup, args, summary, *, credentials):
        seen.extend([target.factor, backup.factor])
        with restore.stage("restore_failed"):
            raise restore.StepTimeout(restore.step_limit("restore", factor=target.factor))

    monkeypatch.setattr(restore, "_perform", fail)
    monkeypatch.setattr(handoff, "stop_staged", lambda *args: None)
    command = [cold.command[0], "--time-limit-factor", "3", *cold.command[1:]]
    assert restore.main(command) == 1
    assert seen == [3, 3]
    err = capsys.readouterr().err
    assert "database restore did not finish in 10800 s" in err
    assert restore.MESSAGES["restore_failed"] in err
    (journal,) = (cold.selection.state / "attempts").glob("*.json")
    document = json.loads(journal.read_text())
    assert document["reason"] == "restore_failed"
    assert document["detail"] == err.splitlines()[:2]


def test_cold_failure_before_restore_says_no_rows_were_loaded(cold, monkeypatch, capsys):
    @contextmanager
    def isolated(*_args, **_kw):
        yield cold.engine

    monkeypatch.setattr(restore, "docker_engine", isolated)
    monkeypatch.setattr(restore.Target, "reserve", lambda self: None)

    def fail(target, backup, args, summary, *, credentials):
        target.attempt.advance("starting_postgres")
        raise RecoveryError("restore_failed")

    monkeypatch.setattr(restore, "_perform", fail)
    monkeypatch.setattr(handoff, "stop_staged", lambda *args: None)
    assert restore.main(cold.command) == 1
    err = capsys.readouterr().err
    assert "no rows were restored" in err and "hiçbir satır" in err
    assert "already be committed" not in err
    assert not (cold.selection.state / handoff.HANDOFF).exists()
    assert restore.main(cold.command) == 2


def test_staged_engine_finds_compose_where_admission_found_it(monkeypatch, tmp_path):
    import scripts.recovery_resources as resources

    # Homebrew's documented layout: Compose is only reachable through cliPluginsExtraDirs.
    client = tmp_path / "home" / ".docker"
    client.mkdir(parents=True)
    (client / "config.json").write_text(
        json.dumps(
            {
                "cliPluginsExtraDirs": ["/opt/example/lib/docker/cli-plugins", "relative", 7],
                "auths": {"registry.example": {"auth": "c3ludGhldGlj"}},
                "proxies": {"default": {"httpProxy": "http://proxy.example"}},
                "credsStore": "example",
            }
        )
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    seen = []
    monkeypatch.setattr(
        resources,
        "Engine",
        lambda endpoint, config: seen.append(json.loads((config / "config.json").read_text())),
    )
    with resources.docker_engine(tmp_path, endpoint=resources.Endpoint("unix:///fixture.sock")):
        pass
    # Only the plugin folders travel; credentials, proxies and helpers stay behind.
    folders = [str(client / "cli-plugins"), "/opt/example/lib/docker/cli-plugins"]
    assert seen == [{"cliPluginsExtraDirs": folders}]
    (client / "config.json").write_text("not json")
    seen.clear()
    with resources.docker_engine(tmp_path, endpoint=resources.Endpoint("unix:///fixture.sock")):
        pass
    assert seen == [{"cliPluginsExtraDirs": [str(client / "cli-plugins")]}]


def test_publish_never_clobbers_existing_override(cold):
    with handoff.cold_state(cold.selection, create=True) as directory:
        handoff.publish(directory, handoff.OVERRIDE, {"first": True})
        with pytest.raises(FileExistsError):
            handoff.publish(directory, handoff.OVERRIDE, {"first": False})
    assert json.loads((cold.selection.state / handoff.OVERRIDE).read_text()) == {"first": True}


# What a parent `make` exports to its recipes. Under one (`make coverage` runs this suite) the
# child below is a sub-make, and GNU make 4 then prints "Entering directory" lines on stdout. The
# operator starts `make restore-empty` from a shell: so does this test, on any make.
PARENT_MAKE = ("MAKEFLAGS", "MAKELEVEL", "MAKEOVERRIDES", "MFLAGS")


def operator_env(tmp_path, **values):
    """The caller's environment as a shell has it, the fake python3 first on PATH."""
    env = {name: value for name, value in os.environ.items() if name not in PARENT_MAKE}
    return {**env, "PATH": f"{tmp_path}:{os.environ['PATH']}", **values}


def test_make_passes_project_and_files_literally(tmp_path):
    fake = tmp_path / "python3"
    fake.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    fake.chmod(0o700)
    filename = "- a \" ' $$(touch extra);.dump.age"
    env = operator_env(
        tmp_path,
        HEALTHOS_RESTORE_PROJECT=PROJECT,
        HEALTHOS_RESTORE_FILE=filename,
        BACKUP_AGE_IDENTITY="private key $1",
    )
    run = subprocess.run(
        ["make", "restore-empty"],
        cwd=restore.ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert run.stdout.splitlines() == [
        "-m",
        "scripts.restore_archive",
        "into-empty",
        "--install-dir",
        ".",
        "--project=" + PROJECT,
        "--identity-file=private key $1",
        "--",
        filename,
    ]
    assert (
        restore.main(["into-empty", "--install-dir", ".", "--project", "Bad!", "--", filename]) == 2
    )


@pytest.mark.parametrize(
    ("declared", "option"), [("none", "--no-plugins"), ("present", "--plugins-present")]
)
def test_make_declares_plugin_state_before_the_file(tmp_path, declared, option):
    # Without this the wrapper leaves plugins "not checked", which blocks backup and writers.
    fake = tmp_path / "python3"
    fake.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    fake.chmod(0o700)
    env = operator_env(
        tmp_path,
        HEALTHOS_RESTORE_PROJECT=PROJECT,
        HEALTHOS_RESTORE_FILE="-- a.dump",
        HEALTHOS_RESTORE_PLUGINS=declared,
    )
    run = subprocess.run(
        ["make", "restore-empty"], cwd=restore.ROOT, env=env, capture_output=True, text=True
    )
    assert run.returncode == 0
    assert run.stdout.splitlines()[-3:] == [option, "--", "-- a.dump"]
    parsed = restore._options(run.stdout.splitlines()[2:])
    assert parsed.no_plugins == (declared == "none")
    assert parsed.plugins_present == (declared == "present")


@pytest.mark.parametrize("declared", ["yes", "none $(touch extra)", "--no-plugins"])
def test_make_refuses_other_plugin_declarations(tmp_path, declared):
    fake = tmp_path / "python3"
    fake.write_text("#!/bin/sh\nexit 9\n")
    fake.chmod(0o700)
    env = operator_env(
        tmp_path,
        HEALTHOS_RESTORE_PROJECT=PROJECT,
        HEALTHOS_RESTORE_FILE="a.dump",
        HEALTHOS_RESTORE_PLUGINS=declared,
    )
    run = subprocess.run(
        ["make", "-C", str(restore.ROOT), "restore-empty"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert run.returncode != 0 and "none or present" in run.stderr
    assert not (tmp_path / "extra").exists() and not (restore.ROOT / "extra").exists()


def test_transfer_cleanup_detaches_only_recorded_resources(cold):
    with Journals.open(cold.selection.state) as journals:
        plan = restore.Plan(
            "1" * 32,
            cold.engine.id,
            PROJECT,
            IMAGE,
            IMAGE,
            restore.timestamp(),
            str(cold.selection.install),
            False,
        )
        attempt = handoff.ColdAttempt(journals, plan)
        volume = "b" * 64
        reservation = "d" * 64
        attempt.receipts["reservation"] = Receipt(reservation)
        attempt.receipts["pgdata"] = Receipt(ID, volume)
        cold.engine.objects["volume"] = {volume}
        cold.engine.objects["container", "labelled"] = {plan.name("pgdata")}
        cold.engine.objects["container", plan.name("pgdata")] = {
            "Id": ID,
            "Name": "/" + plan.name("pgdata"),
            "Image": IMAGE,
            "Config": {"Labels": plan.labels("pgdata")},
            "HostConfig": {
                "NetworkMode": "none",
                "RestartPolicy": {"Name": "no"},
                "LogConfig": {"Type": "none"},
            },
            "NetworkSettings": {"Networks": {}},
            "State": {"Status": "created"},
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": volume,
                    "Driver": "local",
                    "RW": True,
                    "Destination": PGDATA,
                }
            ],
        }
        cold.engine.objects["container", ID] = cold.engine.objects["container", plan.name("pgdata")]
        cold.engine.objects["container", plan.name("reservation")] = {
            **cold.engine.objects["container", ID],
            "Id": reservation,
            "Name": "/" + plan.name("reservation"),
            "Config": {"Labels": plan.labels("reservation")},
            "Mounts": [],
        }
        cold.engine.objects["container", reservation] = cold.engine.objects[
            "container", plan.name("reservation")
        ]

        def detach(*argv):
            assert argv == ("container", "rm", "--force", "--", ID)
            cold.engine.objects["container", "labelled"].clear()

        def names(kind, *filters):
            if filters and filters[-1] == "label=org.healthos.recovery.role=reservation":
                return {plan.name("reservation")}
            return Engine.names(cold.engine, kind, *filters)

        cold.engine.run = detach
        cold.engine.names = names
        attempt.cleanup(cold.engine, transfer=True)
        assert attempt.receipts == {"reservation": Receipt(reservation)}
        assert cold.engine.names("volume") == {volume}


def test_privileged_cold_job_streams_credentials_without_daemon_config(cold, monkeypatch):
    with Journals.open(cold.selection.state) as journals:
        plan = restore.Plan(
            "1" * 32,
            cold.engine.id,
            PROJECT,
            IMAGE,
            IMAGE,
            restore.timestamp(),
            str(cold.selection.install),
            False,
        )
        attempt = handoff.ColdAttempt(journals, plan)
        target = restore.Target(cold.engine, attempt)
        monkeypatch.setattr(target, "check", lambda: ID)
        monkeypatch.setattr(attempt, "check", lambda *args: None)

        def create(job):
            assert job.environment is None
            assert OWNER not in repr(job)
            assert job.program == restore.PYTHON
            assert job.arguments == ("-c", restore.LOAD_JOB_ENV, "/fixture", "verify")
            cold.engine.objects["container", ID] = {
                "Config": {
                    "Entrypoint": [job.program],
                    "Cmd": list(job.arguments),
                    "User": job.user,
                    "Env": ["PATH=/bin"],
                },
            }
            return ID

        def start(*argv, data, timeout):
            assert argv == ("container", "start", "--attach", "--interactive", ID)
            assert json.loads(data) == {"DATABASE_URL": OWNER}
            assert timeout == restore.step_limit("helper").seconds == 3600
            return b"verified"

        monkeypatch.setattr(target, "_container", create)
        monkeypatch.setattr(cold.engine, "run", start)
        job = restore.Job("verify", "/fixture", ("verify",), {"DATABASE_URL": OWNER})
        assert target.job(job) == b"verified"


def test_cold_transport_ignores_ambient_socket_and_context(monkeypatch, tmp_path):
    import scripts.recovery_resources as resources

    monkeypatch.setenv("DOCKER_CONTEXT", "unexpected-context")
    monkeypatch.setenv("DOCKER_HOST", "unix:///unexpected.sock")
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "unexpected-config"))

    def invoke(argv, env, **kwargs):
        assert argv == ["docker", "context", "inspect", "--", "explicit"]
        assert {"DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_CONFIG"}.isdisjoint(env)
        return SimpleNamespace(
            stdout=json.dumps(
                [{"Name": "explicit", "Endpoints": {"docker": {"Host": "unix:///fixture.sock"}}}]
            ).encode()
        )

    monkeypatch.setattr(resources, "_process", invoke)
    monkeypatch.setattr(handoff, "Engine", lambda endpoint, config: (endpoint, config))
    endpoint, (_, config) = handoff.cold_engine("explicit")
    assert endpoint.host == "unix:///fixture.sock"
    assert config == Path.home() / ".docker"
    endpoint, _ = handoff.cold_engine(None, host="unix:///chosen.sock")
    assert endpoint.host == "unix:///chosen.sock"


def test_documented_backup_configuration_passes_the_handoff_selector_check():
    runbook = (Path(__file__).resolve().parents[1] / "docs/RUNBOOK.md").read_text()
    step = runbook[runbook.index("handoff --action backup --backup-config") :]
    block = step[step.index("```dotenv\n") + len("```dotenv\n") :]
    documented = block[: block.index("```")].encode()
    selection = handoff.Selection(
        Path("/srv/example"), "example-recovery", (Path("/srv/example/docker-compose.yml"),)
    )
    override = (Path("/private/recovery/example/recovery.volumes.yml"),)
    selection.check_selectors(handoff._selectors(documented, backup=True), extra=override)
    # Encryption settings alone are refused after handoff: the timer reads this file later.
    with pytest.raises(handoff.ColdRefusal, match="Compose file list differs"):
        selection.check_selectors(
            handoff._selectors(b"BACKUP_AGE_RECIPIENT=age1example\n", backup=True),
            extra=override,
        )


def _refusal_error(*_args, **_kwargs):
    raise OSError("fixture-only secret at /outside-installation/private")


@pytest.fixture
def pinned(cold, monkeypatch):
    for name in os.environ:
        if name.startswith(("COMPOSE_", "DOCKER_", "BUILDX_")):
            monkeypatch.delenv(name)
    selection = cold.selection
    override = selection.state / handoff.OVERRIDE
    files = [str(selection.files[0]), str(override)]
    receipt = {
        "version": 2,
        "engine": cold.engine.id,
        "project": selection.project,
        "endpoint": cold.engine.endpoint.host,
        "tls": [],
        "files": files,
        "reservation": ID,
        "attempt": "fixture-attempt",
        "images": handoff.pin_images(cold.engine, handoff.ColdModel(selection, cold.engine.base)),
        "storage": {key: {"Name": role} for key, role in handoff.VOLUMES.items()},
        "plugin": "none_declared",
    }
    volumes = {
        key: {"external": True, "name": item["Name"]} for key, item in receipt["storage"].items()
    }
    receipt["model_sha256"] = handoff._digest(handoff._with_volumes(cold.engine.base, volumes))
    with handoff.cold_state(selection, create=True) as directory:
        handoff.publish(directory, handoff.HANDOFF, receipt)
        handoff.mark_ready(directory, receipt)
        handoff.publish(directory, handoff.OVERRIDE, {"volumes": volumes})
    selection.env_file.write_text(
        f"COMPOSE_PROJECT_NAME={PROJECT}\nCOMPOSE_FILE={':'.join(files)}\n"
    )
    name = handoff.reservation_name(receipt)
    cold.engine.objects["container", name] = {
        "Id": ID,
        "Name": "/" + name,
        "Image": IMAGE,
        "State": {"Status": "created"},
        "Config": {
            "Labels": {
                handoff.PROJECT_LABEL: PROJECT,
                handoff.NONCE_LABEL: receipt["attempt"],
                handoff.ROLE_LABEL: "reservation",
            }
        },
    }
    return SimpleNamespace(
        command=["check-handoff", *cold.cli], receipt=receipt, override=override, reservation=name
    )


@pytest.mark.parametrize(
    ("check", "message"),
    [
        ("installation", "Recovery installation selection failed / Kurtarma kurulumu seçilemedi"),
        ("pin", "PostgreSQL image pin could not be read / PostgreSQL imaj sabitlemesi okunamadı"),
        ("lock", "Recovery installation could not be locked / Kurtarma kurulumu kilitlenemedi"),
        ("docker", "Docker daemon could not be selected / Docker sunucusu seçilemedi"),
        ("env", "Installer .env check failed / Kurulumun .env denetimi başarısız"),
        (
            "project",
            "Compose project in .env or backup configuration differs / "
            ".env ya da yedek yapılandırmasındaki Compose projesi uyuşmuyor",
        ),
        (
            "separator",
            "Compose path separator check failed / Compose yol ayırıcısı denetimi başarısız",
        ),
        (
            "base",
            "Bundled Compose input check failed / Paketle gelen Compose girdisi doğrulanamadı",
        ),
        ("model", "Base Compose model check failed / Temel Compose modeli doğrulanamadı"),
        (
            "occupancy",
            "Docker project occupancy check failed / Docker projesindeki kaynaklar denetlenemedi",
        ),
        ("ports", "Application port check failed / Uygulama bağlantı noktaları denetlenemedi"),
        ("images", "Recovery image check failed / Kurtarma imajları doğrulanamadı"),
        (
            "spool",
            "Recovery spool directory could not be selected / "
            "Kurtarma geçici dosya dizini seçilemedi",
        ),
        (
            "input",
            "Restore dump or decryption file check failed / "
            "Kurtarma dökümü ya da şifre çözme dosyası doğrulanamadı",
        ),
        ("state", "Private recovery state could not be opened / Özel kurtarma durumu açılamadı"),
    ],
)
def test_cold_refusal_names_check(cold, tmp_path, monkeypatch, capsys, check, message):
    if check == "env":
        cold.selection.env_file.write_text("DOCKER_HOST=unix:///outside-installation/private\n")
    elif check == "project":
        cold.selection.env_file.write_text("COMPOSE_PROJECT_NAME=fixture-wrong-project\n")
    elif check == "separator":
        cold.selection.env_file.write_text("COMPOSE_PATH_SEPARATOR=fixture-wrong-separator\n")
    elif check == "base":
        cold.selection.files[0].unlink()
    elif check == "model":
        cold.engine.base["services"]["migrate"]["environment"]["DATABASE_URL"] += "?host=elsewhere"
    elif check == "ports":
        cold.engine.base["services"]["app"]["ports"] = [{"published": "8100"}]
        monkeypatch.setattr(
            handoff, "socket", SimpleNamespace(socket=_refusal_error, AF_INET=0, SOCK_STREAM=0)
        )
    elif check == "spool":
        monkeypatch.setattr(restore, "tempfile", SimpleNamespace(gettempdir=_refusal_error))
    elif check == "input":
        cold.dump.unlink()
    else:
        module, name = {
            "installation": (handoff, "select_install"),
            "pin": (restore, "_postgres_image"),
            "lock": (restore, "directory_lock"),
            "docker": (handoff, "cold_engine"),
            "occupancy": (handoff.ColdModel, "occupancy"),
            "images": (handoff, "pin_images"),
            "state": (handoff, "assert_new"),
        }[check]
        monkeypatch.setattr(module, name, _refusal_error)

    before = tree(tmp_path)
    assert restore.main(cold.command) == 2
    assert tree(tmp_path) == before
    assert capsys.readouterr().err == message + "\n"


@pytest.mark.parametrize(
    ("check", "message"),
    [
        ("state", "Private recovery state could not be opened / Özel kurtarma durumu açılamadı"),
        ("receipt", "Handoff receipt could not be read / Devir makbuzu okunamadı"),
        ("ready", "Handoff ready marker could not be read / Devir hazır işareti okunamadı"),
        (
            "reservation",
            "Recovery reservation could not be inspected / Kurtarma rezervasyonu denetlenemedi",
        ),
        ("storage", "Handoff storage check failed / Devir depolaması doğrulanamadı"),
        ("model", "Handoff Compose model check failed / Devrin Compose modeli doğrulanamadı"),
        ("backup-config", "Backup configuration check failed / Yedek yapılandırması doğrulanamadı"),
        ("postgres", "Running PostgreSQL check failed / Çalışan PostgreSQL doğrulanamadı"),
    ],
)
def test_pinned_refusal_names_check(cold, pinned, tmp_path, monkeypatch, capsys, check, message):
    command = pinned.command
    if check == "state":
        command = ["check-handoff", *cold.cli[:-1], "fixture-no-state"]
    elif check == "receipt":
        (cold.selection.state / handoff.HANDOFF).unlink()
    elif check == "ready":
        (cold.selection.state / handoff.READY).unlink()
    elif check == "reservation":
        checked = handoff.CheckedHandoff(pinned.receipt, ID, cold.engine.base, (pinned.override,))
        original = cold.engine.run

        def run(*args, **kwargs):
            if args == ("container", "rm", "--", ID):
                cold.engine.objects.pop(("container", pinned.reservation))
                return b""
            if "up" in args:
                return b""
            return original(*args, **kwargs)

        with monkeypatch.context() as writers:
            writers.setattr(cold.engine, "run", run)
            writers.setattr(handoff, "check_handoff", lambda *_args, **_kwargs: checked)
            assert restore.main([*command, "--action", "start-writers"]) == 0
        assert ("container", pinned.reservation) not in cold.engine.objects
    elif check == "storage":
        pinned.override.unlink()
    elif check == "model":
        original = cold.engine.run

        def run(*args):
            if str(pinned.override) in args:
                _refusal_error()
            return original(*args)

        monkeypatch.setattr(cold.engine, "run", run)
    elif check == "backup-config":
        command += ["--backup-config", str(tmp_path / "private-backup.env")]
    elif check == "postgres":
        command += ["--running"]

    before = tree(tmp_path)
    assert restore.main(command) == 2
    assert tree(tmp_path) == before
    assert capsys.readouterr().err == message + "\n"


def test_target_changed_message_survives_cold_check(cold, capsys):
    cold.engine.objects["container"] = {PROJECT + "-app-1"}
    assert restore.main(cold.command) == 2
    assert capsys.readouterr().err == restore.MESSAGES["target_changed"] + "\n"


def test_missing_plugin_volume_names_storage_check(cold, pinned, capsys):
    selection = cold.selection
    plugins = selection.state / handoff.PLUGINS
    volume = "gone-plugin-volume"
    with handoff.cold_state(selection) as directory:
        handoff.record_plugins(
            directory, pinned.receipt, {"plugin_state": {"Name": volume, "Driver": "local"}}
        )
        handoff.publish(
            directory,
            handoff.PLUGINS,
            {"volumes": {"plugin_state": {"external": True, "name": volume}}},
        )
    files = [*pinned.receipt["files"], str(plugins)]
    selection.env_file.write_text(
        f"COMPOSE_PROJECT_NAME={PROJECT}\nCOMPOSE_FILE={':'.join(files)}\n"
    )

    assert restore.main([*pinned.command, "--action", "start-writers"]) == 2
    assert ("inspect", "volume", volume) in cold.engine.calls
    assert capsys.readouterr().err == handoff.STORAGE_CHECK + "\n"


def test_invalid_backup_compose_output_names_backup_check(
    cold, pinned, tmp_path, monkeypatch, capsys
):
    backup_config = tmp_path / "private-backup.env"
    backup_config.write_text(
        f"COMPOSE_PROJECT_NAME={PROJECT}\nCOMPOSE_FILE={':'.join(pinned.receipt['files'])}\n"
    )
    backup_config.chmod(0o600)
    original = cold.engine.run

    def run(*args):
        if str(backup_config) in args:
            return b"fixture-only invalid Compose JSON"
        return original(*args)

    monkeypatch.setattr(cold.engine, "run", run)
    assert restore.main([*pinned.command, "--backup-config", str(backup_config)]) == 2
    assert capsys.readouterr().err == handoff.BACKUP_CONFIG_CHECK + "\n"


def test_unreadable_postgres_identity_names_running_check(cold, pinned, monkeypatch, capsys):
    monkeypatch.setattr(handoff, "_normal_postgres", lambda *_: (PROJECT + "-postgres-1", ID))
    original = cold.engine.run

    def run(*args):
        if args[:4] == ("exec", "-i", ID, "psql"):
            return b"\xff"
        return original(*args)

    monkeypatch.setattr(cold.engine, "run", run)
    assert restore.main([*pinned.command, "--running"]) == 2
    assert capsys.readouterr().err == handoff.RUNNING_POSTGRES_CHECK + "\n"


@pytest.mark.parametrize(
    ("action", "check", "message"),
    [
        (
            "start-postgres",
            "start",
            "PostgreSQL startup command failed / PostgreSQL başlatma komutu başarısız",
        ),
        (
            "restore-plugins",
            "replay",
            "Pinned plugin replay failed / Eklentiler sabitlenmiş yedekten geri yüklenemedi",
        ),
        (
            "backup",
            "backup",
            "Replacement backup check or creation failed / "
            "Yeni kurtarma yedeği oluşturulamadı ya da doğrulanamadı",
        ),
        (
            "start-writers",
            "start",
            "Writer startup command failed / Yazma yapan servislerin başlatma komutu başarısız",
        ),
        (
            "start-writers",
            "release",
            "Recovery reservation removal command failed / "
            "Kurtarma rezervasyonunu kaldırma komutu başarısız",
        ),
    ],
)
def test_pinned_action_refusal_names_check(
    cold, pinned, tmp_path, monkeypatch, capsys, action, check, message
):
    command = [*pinned.command, "--action", action]
    if action in ("restore-plugins", "backup"):
        command += ["--identity-file", str(tmp_path / "key")]
    checked = handoff.CheckedHandoff(pinned.receipt, ID, cold.engine.base, (pinned.override,))
    monkeypatch.setattr(handoff, "check_handoff", lambda *_args, **_kwargs: checked)
    if check in ("replay", "backup"):
        name = "_restore_pinned_plugins" if check == "replay" else "_backup_handoff"
        monkeypatch.setattr(restore, name, _refusal_error)
    else:
        original = cold.engine.run

        def run(*args, **kwargs):
            if (check == "start" and "up" in args) or (
                check == "release" and args[:2] == ("container", "rm")
            ):
                _refusal_error()
            if "up" in args:
                return b""
            return original(*args, **kwargs)

        monkeypatch.setattr(cold.engine, "run", run)

    before = tree(tmp_path)
    assert restore.main(command) == 2
    assert tree(tmp_path) == before
    assert capsys.readouterr().err == message + "\n"
