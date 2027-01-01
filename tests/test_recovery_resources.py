"""Model Docker ownership separately from the real Compose gate."""

import copy
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import recovery_resources as resources
from scripts import restore_archive as restore
from scripts.recovery_drill_status import (
    DRILL_FILE,
    drill_is_active,
    read_recovery_drill,
    record_drill,
)
from scripts.recovery_limits import StepTimeout, explain


class DockerLedger:
    def __init__(self, plan):
        self.id = plan.engine
        self.plan = plan
        self.objects = {kind: {} for kind in resources.KINDS}
        self.calls = []
        self.serial = 0

    def add(self, role, *, foreign=False):
        self.serial += 1
        identifier = f"{self.serial:064x}"
        plan = self.plan
        name, kind = plan.name(role), plan.kind(role)
        labels = {} if foreign else plan.labels(role)
        if kind == "network":
            info = {
                "Id": identifier,
                "Name": name,
                "Labels": labels,
                "Driver": "bridge",
                "Internal": True,
            }
        else:
            mounts = []
            dest = {"pgdata": resources.PGDATA, "helper": resources.HELPER}.get(role)
            if dest is not None:
                volume = f"{self.serial + 100:064x}"
                self.objects["volume"][volume] = {"Name": volume, "Labels": {}}
                mounts.append(
                    {
                        "Type": "volume",
                        "Driver": "local",
                        "Name": volume,
                        "Destination": dest,
                        "RW": True,
                    }
                )
            info = {
                "Id": identifier,
                "Name": "/" + name,
                "Config": {"Labels": labels},
                "Image": plan.image(role),
                "Mounts": mounts,
                "HostConfig": {
                    "NetworkMode": "none",
                    "RestartPolicy": {"Name": "no"},
                    "LogConfig": {"Type": "none"},
                },
                "NetworkSettings": {"Networks": {}},
                "State": {"Status": "created"},
            }
        self.objects[kind][name] = info
        return identifier

    def names(self, kind, *filters):
        self.calls.append(("list", kind, *filters))
        filters = [item.split("=", 2)[1:] for item in filters]
        found = set()
        for name, info in self.objects[kind].items():
            labels = info.get("Config", info).get("Labels", {})
            if all(labels.get(key) == value for key, value in filters):
                found.add(name)
        return found

    def inspect(self, kind, identifier):
        self.calls.append(("inspect", kind, identifier))
        for name, obj in self.objects[kind].items():
            if identifier in (name, obj.get("Id")):
                return copy.deepcopy(obj)
        raise ValueError("object not present")

    def run(self, *args):
        self.calls.append(args)
        kind, action, *options, identifier = args
        assert action == "rm" and "--" in options
        for name, obj in list(self.objects[kind].items()):
            if obj.get("Id") != identifier:
                continue
            del self.objects[kind][name]
            if "--volumes" in options:
                for mount in obj["Mounts"]:
                    del self.objects["volume"][mount["Name"]]
            return b""
        raise ValueError("object not present")


@pytest.fixture
def owned(tmp_path):
    plan = resources.Plan(
        "b" * 32,
        "engine-1",
        "healthos-drill-unit",
        "sha256:" + "a" * 64,
        "sha256:" + "b" * 64,
        "2031-01-02T03:04:05Z",
        str(tmp_path / "public"),
        True,
    )
    root = tmp_path.resolve() / "recovery" / "installation"
    with resources.Journals.open(root) as journals:
        yield DockerLedger(plan), resources.Attempt(journals, plan)


@pytest.mark.parametrize("kind", resources.KINDS)
@pytest.mark.parametrize("labelled", [True, False])
def test_preflight_sees_label_only_and_exact_name_collisions(owned, kind, labelled):
    engine, attempt = owned
    name = "other" if labelled else attempt.plan.name("pgdata")
    labels = {resources.PROJECT_LABEL: attempt.plan.project} if labelled else {}
    engine.objects[kind][name] = {"Labels": labels}
    with pytest.raises(resources.RecoveryError, match="target_changed"):
        attempt.plan.check_occupancy(engine)
    assert all(call[0] == "list" for call in engine.calls)


def test_lost_create_receipt_recovers_only_the_matching_keeper_and_volume(owned):
    engine, attempt = owned
    attempt.save()
    attempt.begin("network")
    network = engine.add("network")
    attempt.accept(engine, "network", network)
    attempt.begin("pgdata")
    keeper = engine.add("pgdata")
    attempt.begin("helper")
    foreign = engine.add("helper", foreign=True)  # Name was won after the preflight.
    previous = attempt.journals.read(attempt.plan.nonce)
    previous.cleanup(engine)
    removal = [call for call in engine.calls if call[1] == "rm"]
    assert removal == [
        ("container", "rm", "--force", "--volumes", "--", keeper),
        ("network", "rm", "--", network),
    ]
    assert engine.inspect("container", foreign)["Id"] == foreign
    assert len(engine.objects["volume"]) == 1
    assert not attempt.journals.read(attempt.plan.nonce).receipts


def test_replacement_and_engine_changes_preserve_journal_and_resources(owned):
    engine, attempt = owned
    attempt.begin("pgdata")
    keeper = engine.add("pgdata")
    attempt.accept(engine, "pgdata", keeper)
    old_engine = engine.id
    engine.id = "different-engine"
    calls_before = list(engine.calls)
    with pytest.raises(resources.RecoveryError, match="cleanup_failed"):
        attempt.cleanup(engine)
    assert engine.calls == calls_before
    engine.id = old_engine
    foreign = engine.add("pgdata", foreign=True)
    with pytest.raises(resources.RecoveryError, match="cleanup_failed"):
        attempt.cleanup(engine)
    assert engine.inspect("container", foreign)["Id"] == foreign
    assert attempt.journals.read(attempt.plan.nonce).get("pgdata").id == keeper
    assert all(call[1] != "rm" for call in engine.calls)


def test_crash_after_removal_does_not_remove_a_reused_volume_name(owned):
    engine, attempt = owned
    attempt.begin("pgdata")
    keeper = engine.add("pgdata")
    owned_volume = attempt.accept(engine, "pgdata", keeper).volume
    attempt.removing = "pgdata"
    attempt.save()
    engine.run("container", "rm", "--force", "--volumes", "--", keeper)
    engine.objects["volume"][owned_volume] = {"Labels": {}, "Name": owned_volume}
    previous = attempt.journals.read(attempt.plan.nonce)
    with pytest.raises(resources.RecoveryError, match="cleanup_failed"):
        previous.cleanup(engine)
    assert owned_volume in engine.objects["volume"]
    assert not any(call[:2] == ("volume", "rm") for call in engine.calls)


@pytest.mark.parametrize("legacy", [False, True])
def test_ordinary_drill_finishes_interrupted_retained_cleanup(owned, monkeypatch, legacy):
    engine, attempt = owned
    attempt.outcome = restore._outcome(restore.Summary(inventory={}), 1, None)
    attempt.retained = True
    for role in ("pgdata", "helper"):
        attempt.begin(role)
        attempt.accept(engine, role, engine.add(role))
    status = Path(attempt.plan.status_dir)
    record_drill(status, "backup_restore", attempt.outcome)
    assert restore.reconcile(attempt.journals, engine, status) is None
    assert len(engine.objects["volume"]) == 2

    run = engine.run

    def interrupt(*args):
        run(*args)
        assert drill_is_active(status)
        raise restore.Interrupted()

    with monkeypatch.context() as patch:
        patch.setattr(engine, "run", interrupt)
        with pytest.raises(restore.Interrupted):
            restore._cleanup_retained(attempt.journals, engine, attempt.plan.nonce)

    assert len(engine.objects["volume"]) == 1
    assert attempt.journals.read(attempt.plan.nonce).cleanup_requested_at is not None
    if legacy:
        # Older writers saved the role being removed, without a cleanup phase or marker.
        import json

        path = attempt.journals.root / "attempts" / (attempt.plan.nonce + ".json")
        document = json.loads(path.read_text())
        del document["cleanup_requested_at"]
        attempt.journals.write(attempt.plan.nonce, document)
        restore.clear_drill_active(status)

    assert restore.reconcile(attempt.journals, engine, status) == 1
    assert not engine.objects["volume"]
    assert not attempt.journals.ids()
    assert not drill_is_active(status)
    kind = read_recovery_drill(status / DRILL_FILE)["kinds"]["backup_restore"]
    assert kind["last_attempt"]["reason"] == "interrupted"
    assert kind["last_passed_at"] == attempt.outcome["finished_at"]


def test_state_rejects_symlink_linked_and_permissive_journals(owned, tmp_path):
    _, attempt = owned
    attempt.save()
    file = attempt.journals.root / "attempts" / (attempt.plan.nonce + ".json")
    os.link(file, tmp_path / "another-link")
    with pytest.raises(ValueError, match="unsafe recovery journal"):
        attempt.journals.read(attempt.plan.nonce)
    (tmp_path / "another-link").unlink()
    file.chmod(0o644)
    with pytest.raises(ValueError, match="unsafe recovery journal"):
        attempt.journals.read(attempt.plan.nonce)
    file.unlink()
    file.symlink_to(tmp_path / "unavailable")
    with pytest.raises(OSError):
        attempt.journals.read(attempt.plan.nonce)


def test_docker_children_bind_endpoint_and_drop_ambient_selectors(tmp_path, monkeypatch):
    calls = []

    def process(argv, env, **kwargs):
        calls.append((argv, env))
        value = b"engine-old\n" if len(calls) == 1 else b"engine-new\n"
        return subprocess.CompletedProcess(argv, 0, stdout=value)

    monkeypatch.setenv("DOCKER_CONTEXT", "wrong-context")
    monkeypatch.setenv("DOCKER_HOST", "unix:///wrong")
    monkeypatch.setenv("COMPOSE_FILE", "private-config")
    monkeypatch.setenv("APP_UI_TOKEN", "private-token")
    monkeypatch.setattr(resources, "_process", process)
    engine = resources.Engine(resources.Endpoint("unix:///chosen"), Path(tmp_path))
    with pytest.raises(resources.RecoveryError, match="target_changed"):
        engine.run("container", "rm", "unreachable")
    for argv, environment in calls:
        assert argv[3:5] == ["--host", "unix:///chosen"]
        assert argv[5] == "info"
        assert (
            not {"DOCKER_CONTEXT", "DOCKER_HOST", "COMPOSE_FILE", "APP_UI_TOKEN"}
            & environment.keys()
        )


def test_next_wrapper_removes_scratch_a_killed_wrapper_left(tmp_path):
    root = tmp_path.resolve() / "recovery" / "installation"
    with resources.Journals.open(root):
        pass
    # What a SIGKILL leaves: the Docker client configuration and the Compose model.
    docker_dir, model = root / "docker-ab_c1234", root / "model-xyz98765"
    docker_dir.mkdir(mode=0o700)
    (docker_dir / "config.json").write_text("{}")
    model.mkdir(mode=0o700)
    (model / "compose.json").write_text("{}")
    (model / "empty.env").touch()
    # Anything else in the state root is not the drill's scratch and stays.
    foreign = root / "docker-unknown1"
    foreign.mkdir()
    (foreign / "private.key").write_text("synthetic")
    linked = root / "model-linked12"
    linked.mkdir()
    (linked / "compose.json").symlink_to(tmp_path / "outside")
    (tmp_path / "outside").write_text("kept")
    (root / "docker-notadir").write_text("kept")
    with resources.Journals.open(root):
        assert not docker_dir.exists() and not model.exists()
        assert (foreign / "private.key").read_text() == "synthetic"
        assert (linked / "compose.json").is_symlink()
        assert (root / "docker-notadir").is_file()
        assert (tmp_path / "outside").read_text() == "kept"


def test_scratch_in_use_survives_a_competing_wrapper(tmp_path):
    root = tmp_path.resolve() / "recovery" / "installation"
    with resources.Journals.open(root):
        in_use = root / "docker-inuse123"
        in_use.mkdir(mode=0o700)
        (in_use / "config.json").write_text("{}")
        with pytest.raises(BlockingIOError), resources.Journals.open(root):
            pass
        assert (in_use / "config.json").is_file()


@pytest.fixture
def late(owned, monkeypatch):
    """A Docker client that runs into its limit; the daemon finishes the create later."""
    engine, attempt = owned
    engine.argv = lambda *args: ["docker", *args]
    engine.env = {}
    attempt.save()
    waits = []
    state = {"appears": None}

    def timed_out(argv, *, timeout, **_kwargs):
        assert timeout == restore.step_limit("create").seconds
        raise subprocess.TimeoutExpired(["docker", "private-argument"], timeout)

    def wait(_seconds):
        waits.append(_seconds)
        if len(waits) == state["appears"]:
            state["id"] = state["add"]()

    monkeypatch.setattr(restore.subprocess, "run", timed_out)
    monkeypatch.setattr(resources, "sleep", wait)
    # Each look costs one pause, without waiting for it.
    monkeypatch.setattr(resources, "monotonic", lambda: len(waits) * resources.SETTLE_PAUSE)
    return SimpleNamespace(
        engine=engine, attempt=attempt, state=state, target=restore.Target(engine, attempt)
    )


def _removals(engine):
    return [call for call in engine.calls if call[1] == "rm"]


def test_container_created_after_the_limit_is_found_and_removed(late):
    late.state.update(appears=8, add=lambda: late.engine.add("pgdata"))
    with pytest.raises(StepTimeout) as caught:
        late.target._container(restore.Job("pgdata", "/bin/false"))
    assert _removals(late.engine) == [
        ("container", "rm", "--force", "--volumes", "--", late.state["id"])
    ]
    assert not late.engine.objects["container"] and not late.engine.objects["volume"]
    # Nothing is left to own, so the ordinary cleanup and its journal stay as they were.
    assert not late.attempt.journals.read(late.attempt.plan.nonce).receipts
    late.attempt.cleanup(late.engine)
    lines = explain(caught.value)
    assert "container creation did not finish in 300 s" in lines[0]
    assert late.attempt.plan.name("pgdata") + " appeared late and was removed" in lines[-1]
    assert "private-argument" not in repr(lines)


def test_unseen_late_container_keeps_the_journal_for_the_next_run(late):
    with pytest.raises(StepTimeout, match="container creation"):
        late.target._container(restore.Job("pgdata", "/bin/false"))
    with pytest.raises(resources.RecoveryError, match="cleanup_failed"):
        late.attempt.cleanup(late.engine)
    assert not _removals(late.engine)
    # It appears after this process gave up: the next one still knows the role and removes it.
    keeper = late.engine.add("pgdata")
    later = late.attempt.journals.read(late.attempt.plan.nonce)
    assert later.receipts == {"pgdata": None}
    later.cleanup(late.engine)
    assert _removals(late.engine) == [("container", "rm", "--force", "--volumes", "--", keeper)]
    assert not later.receipts


def test_foreign_container_with_the_late_name_is_not_removed(late):
    late.state.update(appears=1, add=lambda: late.engine.add("pgdata", foreign=True))
    with pytest.raises(StepTimeout):
        late.target._container(restore.Job("pgdata", "/bin/false"))
    assert not _removals(late.engine)
    assert late.engine.inspect("container", late.state["id"])["Id"] == late.state["id"]


def test_interruption_while_looking_for_a_late_container_is_not_swallowed(late, monkeypatch):
    def interrupt(*_args):
        raise restore.Interrupted()

    monkeypatch.setattr(late.engine, "names", interrupt)
    with pytest.raises(restore.Interrupted):
        late.target._container(restore.Job("pgdata", "/bin/false"))
    assert late.attempt.unsettled == {"pgdata"}


@pytest.mark.parametrize("change", ["none", "network", "running", "alias"])
def test_unstarted_postgres_is_removed_only_with_its_own_network(owned, change):
    engine, attempt = owned
    attempt.begin("network")
    attempt.accept(engine, "network", engine.add("network"))
    attempt.begin("pgdata")
    volume = attempt.accept(engine, "pgdata", engine.add("pgdata")).volume
    attempt.begin("postgres")
    identifier = engine.add("postgres")
    name = attempt.plan.name("network")
    obj = engine.objects["container"][attempt.plan.name("postgres")]
    # What Docker 29 reports between the create and the first start.
    obj["NetworkSettings"]["Networks"] = {
        name: {"NetworkID": "", "Aliases": ["postgres", attempt.plan.name("postgres")]}
    }
    obj["Mounts"] = [
        {
            "Type": "volume",
            "Driver": "local",
            "Name": volume,
            "Destination": resources.PGDATA,
            "RW": True,
        }
    ]
    if change == "network":
        obj["NetworkSettings"]["Networks"][name]["NetworkID"] = "f" * 64
    elif change == "running":
        obj["State"]["Status"] = "running"
    elif change == "alias":
        obj["NetworkSettings"]["Networks"][name]["Aliases"].append("other")
    # Never usable as a target, whatever its state.
    with pytest.raises(resources.RecoveryError, match="target_changed"):
        attempt.check(engine, "postgres", identifier)
    if change == "none":
        attempt.cleanup(engine)
        assert not any(engine.objects.values())
    else:
        with pytest.raises(resources.RecoveryError, match="target_changed"):
            attempt.cleanup(engine)
        assert not _removals(engine)


def test_child_errors_are_read_line_by_line_and_dropped_without_a_reader(tmp_path, monkeypatch):
    script = tmp_path / "docker.py"
    script.write_text(
        "import sys\n"
        "sys.stdout.write('counts')\n"
        "for n in range(50_000):\n"
        "    sys.stderr.write(f'line {n}\\n')\n"
        "sys.stderr.write('x' * 20_000 + '\\nlast')\n"
        "raise SystemExit(int(sys.argv[1]))\n"
    )
    engine = object.__new__(resources.Engine)
    engine.id, engine.env = "engine", resources.child_env()
    engine.command = [sys.executable, str(script)]
    monkeypatch.setattr(engine, "_identity", lambda: "engine")
    lines = []
    with pytest.raises(subprocess.CalledProcessError) as caught:
        engine.run("1", errors=lines.append)
    assert caught.value.stdout == b"counts" and caught.value.stderr is None
    assert len(lines) == 50_002
    assert max(map(len, lines)) == resources.LINE_BYTES and lines[-1] == b"last"
    assert engine.run("0") == b"counts"
