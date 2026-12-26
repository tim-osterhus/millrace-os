from __future__ import annotations

import fcntl
import os
import subprocess
import sys
from dataclasses import replace

import pytest

from millrace_os import process


@pytest.fixture
def identity():
    """A synthetic OS serve identity for the stop policy.

    These cases patch `observe_identity`, the policy's only route to native
    observation, so they need no native primitive and run on every platform.
    """
    return process.ProcessIdentity(
        pid=os.getpid(),
        uid=os.getuid(),
        parent_pid=os.getppid(),
        executable="/venv/bin/millrace-os",
        arguments="/venv/bin/millrace-os serve",
        start_time="1:000001",
    )


@pytest.mark.skipif(
    sys.platform != "darwin",
    reason="native daemon identity is qualified on macOS only; "
    "other platforms fail closed (see test_unsupported_platform_fails_closed)",
)
def test_native_birth_is_stable_and_microsecond_precision():
    first = process.ProcessIdentity.current()
    assert first == process.ProcessIdentity.current()
    assert first.pid == os.getpid()
    seconds, micros = first.start_time.split(":")
    assert int(seconds) > 0
    assert len(micros) == 6


@pytest.mark.parametrize("kind", ["reused", "unowned", "external"])
def test_refusal_never_signals(monkeypatch, identity, kind):
    observed = identity
    if kind == "reused":
        observed = replace(identity, start_time="1:000002")
    elif kind == "unowned":
        observed = replace(identity, uid=os.getuid() + 1)
        identity = observed
    else:
        identity = observed = replace(identity, arguments="python provider.py")
    monkeypatch.setattr(process, "observe_identity", lambda _: observed)
    signals = []
    monkeypatch.setattr(process.os, "kill", lambda *args: signals.append(args))
    with pytest.raises(process.ProcessIdentityError):
        process.stop_verified(identity)
    assert signals == []


def test_observation_failure_at_deadline_is_not_exit(monkeypatch, identity):
    def fail(_):
        raise process.ProcessIdentityError("inspection failed")

    monkeypatch.setattr(process, "observe_identity", fail)
    with pytest.raises(process.ProcessIdentityError):
        process.wait_for_exit(identity, timeout=0)


def test_stop_timeout_is_not_success(monkeypatch, identity):
    monkeypatch.setattr(process, "observe_identity", lambda _: identity)
    monkeypatch.setattr(process.os, "kill", lambda *args: None)
    with pytest.raises(process.ProcessStopError):
        process.stop_verified(identity, timeout=0)


def test_unsupported_platform_fails_closed(monkeypatch):
    monkeypatch.setattr(process.sys, "platform", "unsupported")
    with pytest.raises(process.ProcessIdentityError, match="unsupported"):
        process.ProcessIdentity.current()


def test_only_the_lock_holder_reports_that_it_holds_it(tmp_path) -> None:
    path = tmp_path / "lock"
    assert not process.holds_lock(path)
    held = (
        "import fcntl, sys; lock = open(sys.argv[1], 'a'); "
        "fcntl.flock(lock, fcntl.LOCK_EX"
    )
    with open(path, "a") as lock, open(path, "a") as other:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert process.holds_lock(path)
        # The check neither released the lock nor passed it to the other file.
        with pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        refused = subprocess.run(
            [sys.executable, "-c", held + " | fcntl.LOCK_NB)", str(path)],
            capture_output=True,
        )
        assert b"BlockingIOError" in refused.stderr
    assert not process.holds_lock(path)
    child = subprocess.Popen(
        [sys.executable, "-c", held + "); print(1, flush=True); input()", str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline()
        with open(path):  # open here, but held by the other process
            assert not process.holds_lock(path)
    finally:
        child.communicate("\n", timeout=10)


def test_controller_query_uses_legacy_probe_only_when_absent(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from millrace_os import router_client

    client = router_client.RouterClient({"main": tmp_path})
    instance = "a" * 32
    execution = SimpleNamespace()
    monkeypatch.setattr(client, "_control", lambda: None)
    monkeypatch.setitem(sys.modules, "millrace.router.execution", execution)
    legacy = []

    def old_probe(home, target):
        assert client._exclusion.locked()
        legacy.append((home, target))
        return True

    monkeypatch.setattr(router_client, "legacy_holds_controller", old_probe)
    assert client.holds_controller("main", instance)
    assert legacy == [(tmp_path, instance)]
    legacy.clear()

    def query(target, *, state_home):
        assert (state_home, target) == (tmp_path, instance)
        return False

    execution.holds_controller = query
    assert client.holds_controller("main", instance) is False
    execution.holds_controller = lambda *a, **kw: "false"
    with pytest.raises(router_client.RouterUnavailable):
        client.holds_controller("main", instance)
    assert not legacy
