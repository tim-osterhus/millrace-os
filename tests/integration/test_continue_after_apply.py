"""Ownership, admission and status of execution continued by an opted-in Apply."""

import errno
import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from uuid import uuid4

import pytest
from test_workflow_drafts import draft, expanded, finished_apply, opt_in_body

V2 = {"Accept": "application/vnd.millrace.router-call.v2+json"}


def held(files, name):
    """Make the archive node announce itself, then run until it is released."""
    files = expanded(files)
    files["archive.py"] = (
        "from pathlib import Path\nimport time\n"
        f"with open('{name}.runs', 'a') as log: log.write('x')\n"
        f"while not Path('{name}.finish').exists(): time.sleep(.01)\n"
        + files["archive.py"].replace("archived 42", f"{name} 42")
    )
    return files


@pytest.fixture
def continued(router_harness, workflow_files):
    """A live run whose first revision is accepted and whose new node is running."""
    h = router_harness
    workflow, project = h.flow(wait=True)
    instance = h.create(workflow, project)
    run = h.start_run(instance, mode="live")["run_id"]
    h.until(lambda: (project / "started").exists())
    identity = draft(h, held(workflow_files(wait=True), "first"))
    body = opt_in_body(instance, run, h.read(instance, run)["state_version"])
    endpoint = f"/api/v1/router/drafts/{identity}/apply"
    assert h.http.post(endpoint, json=body).status_code == 202
    h.until(lambda: h.read(instance, run)["run_gate"])
    (project / "release").touch()
    h.until(lambda: (project / "first.runs").exists())
    try:
        yield h, workflow, project, instance, run, endpoint, body
    finally:
        for name in ("first", "second"):
            (project / f"{name}.finish").touch()


def publication(h, instance, body):
    response = h.http.get(
        f"/api/v1/router/publications/{instance}",
        params={"home": "default", "request_id": body["request_id"]},
    )
    assert response.status_code == 200, response.text
    return response.json()


def controls(state, operation):
    return [r for r in state["controls"] if r["operation"] == operation]


def accepts(state):
    return controls(state, "accept_revision")


def running(h, instance, run, node):
    """Wait until the named node is the one physically executing."""

    def current():
        state = h.read(instance, run)
        active = state["inflight_invocations"]
        return state if active and state["invocations"][-1]["node"] == node else None

    return h.until(current)


def test_running_continuation_is_foreground_and_allows_another_live_edit(
    continued, workflow_files
):
    h, workflow, project, instance, run, endpoint, body = continued
    first = finished_apply(h, endpoint, body)["continuation"]
    assert first["status"] == "progress_observed", first
    # The revised route may be seen before the node it reserves.
    assert first["progress"]["node"] in {"review", "archive"}
    active = running(h, instance, run, "archive")

    # The execution has its own owner, which reports that it is still active.
    observed = h.http.get(
        f"/api/v1/router/requests/{first['accept_request_id']}",
        params={"home": "default"},
        headers=V2,
    ).json()
    assert observed["source"] == "os_owned_call"
    assert observed["phase"] == "call_active" and observed["holder_joined"] is False
    assert observed["core_receipt"] == first["accept_receipt"]
    owned = [r for r in h.service.router_workers.snapshot() if not r["joined"]]
    assert [row["slot"] for row in owned] == ["foreground"]
    h.service.workflow_drafts.acquire("default", instance)()

    # A second opted-in edit is admitted while the first is still executing, and
    # its added node continues from the running node's eventual result.
    files = held(workflow_files(wait=True), "first")
    graph = json.loads(files["workflow.json"])
    nodes = graph["planes"]["main"]["nodes"]
    nodes["extra"] = {
        **nodes["archive"],
        "invoke": {**nodes["archive"]["invoke"], "config": {"script": "extra.py"}},
    }
    nodes["archive"]["on"] = {"ACCEPT": {"goto": "extra"}}
    graph["control_files"].append("extra.py")
    files["workflow.json"] = json.dumps(graph)
    files["extra.py"] = held(workflow_files(), "second")["archive.py"]
    again = opt_in_body(instance, run, active["state_version"])
    second_endpoint = f"/api/v1/router/drafts/{draft(h, files)}/apply"
    assert h.http.post(second_endpoint, json=again).status_code == 202
    h.until(lambda: h.read(instance, run)["run_gate"])
    (project / "first.finish").touch()
    second = finished_apply(h, second_endpoint, again)["continuation"]
    assert second["status"] == "progress_observed", second
    assert second["progress"]["node"] in {"archive", "extra"}
    running(h, instance, run, "extra")
    (project / "second.finish").touch()
    final = h.settled(instance, run, "succeeded")
    for name in ("first", "second"):
        assert (project / f"{name}.runs").read_text() == "x"
    assert accepts(final) == [first["accept_receipt"], second["accept_receipt"]]
    assert [row["node"] for row in final["invocations"]] == [
        "work",
        "review",
        "archive",
        "extra",
    ]


def test_other_service_can_publish_during_continued_execution(
    continued, router_factory
):
    h, _, project, instance, run, endpoint, body = continued
    finished_apply(h, endpoint, body)
    other = router_factory("cooperating", homes={"default": h.home})
    assert other.read(instance, run)["inflight_invocations"]
    # The shared cross-process lock is free while the revised node still runs.
    other.service.workflow_drafts.acquire("default", instance)()
    (project / "first.finish").touch()
    h.settled(instance, run, "succeeded")


@pytest.mark.parametrize("operation", ["pause_run", "cancel_run"])
def test_stop_controls_reach_continued_execution(continued, operation):
    h, _, project, instance, run, endpoint, body = continued
    finished_apply(h, endpoint, body)
    receipt = h.send(h.request(operation, instance, run))
    assert receipt["status"] == "applied", receipt
    (project / "first.finish").touch()
    status = "paused" if operation == "pause_run" else "cancelled"
    state = h.settled(instance, run, status)
    assert (project / "first.runs").read_text() == "x"
    assert len(accepts(state)) == 1


def test_service_stop_drains_continued_execution_without_replay(continued):
    h, _, project, instance, run, endpoint, body = continued
    first = finished_apply(h, endpoint, body)["continuation"]
    h.service.router_workers.request_shutdown()
    closed = h.http.post(endpoint, json=body | {"request_id": uuid4().hex})
    assert closed.status_code == 503 and closed.json()["code"] == "router_closing"
    (project / "first.finish").touch()
    h.stop()
    h.start()
    state = h.read(instance, run)
    assert state["quiescent"] and not state["inflight_invocations"]
    status = h.http.get(
        f"/api/v1/router/publications/{instance}",
        params={"home": "default", "request_id": body["request_id"]},
    )
    assert status.status_code == 200, status.text
    seen = status.json()["continuation"]
    assert seen["accept_receipt"] == first["accept_receipt"]
    h.http.post(endpoint, json=body)
    h.until(lambda: all(r["joined"] for r in h.service.router_workers.snapshot()))
    assert h.read(instance, run) == state
    assert (project / "first.runs").read_text() == "x"


def test_acceptance_refused_by_closing_service_is_known_undispatched(
    router_harness, workflow_files, monkeypatch
):
    h = router_harness
    workflow, project = h.flow(pause=True)
    instance = h.create(workflow, project)
    run = h.start_run(instance, mode="live")["run_id"]
    before = h.settled(instance, run, "paused")
    drafts, workers = h.service.workflow_drafts, h.service.router_workers
    proceed = drafts._continue_apply

    def close_first(*args):
        workers.request_shutdown()
        return proceed(*args)

    monkeypatch.setattr(drafts, "_continue_apply", close_first)
    identity = draft(h, expanded(workflow_files(pause=True)))
    body = opt_in_body(instance, run, before["state_version"])
    result = finished_apply(h, f"/api/v1/router/drafts/{identity}/apply", body)
    assert result["status"] == "paused_pending"
    seen = result["continuation"]
    assert (seen["status"], seen["reason"]) == ("blocked", "accept_not_dispatched")
    assert seen["accept_request_id"] is None and seen["accept_receipt"] is None
    state = h.read(instance, run)
    assert not accepts(state) and state["run_gate"]["reason"] == "operator_pause"


@pytest.mark.parametrize("saved", [False, True], ids=["no-evidence", "saved-apply"])
def test_publication_status_validates_target_before_evidence(
    router_harness, workflow_files, saved
):
    h = router_harness
    workflow, project = h.flow(pause=True)
    instance = h.create(workflow, project)
    run = h.start_run(instance, mode="live")["run_id"]
    before = h.settled(instance, run, "paused")
    body = opt_in_body(instance, run, before["state_version"])
    identity = draft(h, expanded(workflow_files(pause=True)))
    endpoint = f"/api/v1/router/drafts/{identity}/apply"
    if saved:
        finished_apply(h, endpoint, body)

    def status(home, target):
        response = h.http.get(
            f"/api/v1/router/publications/{target}",
            params={"home": home, "request_id": body["request_id"]},
        )
        return response.status_code, response.json().get("code")

    assert status("missing", instance) == (422, "unknown_router_home")
    for malformed in ("invalid", "A" * 32, "0" * 31):
        assert status("default", malformed) == (422, "invalid_instance_id")
    # A well-formed target that this evidence does not name stays distinct.
    assert status("default", uuid4().hex) == (
        (409, "observation_target_mismatch")
        if saved
        else (404, "publication_not_found")
    )
    assert status("default", instance) == (
        (200, None) if saved else (404, "publication_not_found")
    )
    refused = h.http.post(endpoint, json=body | {"instance_id": "invalid"})
    if not saved:
        assert refused.status_code == 422
        assert refused.json()["code"] == "invalid_instance_id"
    else:  # this identity still belongs to the retained owned call
        assert refused.status_code == 409


def test_interrupted_reason_survives_restart_and_names_repair(
    router_harness, workflow_files
):
    h = router_harness
    workflow, project = h.flow(pause=True)
    instance = h.create(workflow, project)
    run = h.start_run(instance, mode="live")["run_id"]
    before = h.settled(instance, run, "paused")
    invalid = workflow_files(pause=True)
    invalid["workflow.json"] = '{"format":"millrace-router/v3","planes":{}}'
    body = opt_in_body(instance, run, before["state_version"])
    endpoint = f"/api/v1/router/drafts/{draft(h, invalid)}/apply"
    fields = ("status", "reason", "next_step")
    first = finished_apply(h, endpoint, body)["continuation"]
    assert first["status"] == "blocked"
    assert first["reason"] == "publication_validation_failed"
    assert "repair-publication" in first["next_step"]
    h.stop()
    h.start()
    again = finished_apply(h, endpoint, body)["continuation"]
    assert {k: again[k] for k in fields} == {k: first[k] for k in fields}


def test_completed_apply_with_leftover_marker_names_repair(
    router_harness, workflow_files, monkeypatch
):
    """The marker still blocks other work after a crash before its removal."""
    from pathlib import Path

    h = router_harness
    workflow, project = h.flow(pause=True)
    instance = h.create(workflow, project)
    run = h.start_run(instance, mode="live")["run_id"]
    before = h.settled(instance, run, "paused")
    identity = draft(h, expanded(workflow_files(pause=True)))
    body = opt_in_body(instance, run, before["state_version"])
    endpoint = f"/api/v1/router/drafts/{identity}/apply"
    unlink = Path.unlink

    def crash(path, *args, **kwargs):
        if path.name == "in-progress.json":
            raise OSError("interrupted before marker removal")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", crash)
    seen = finished_apply(h, endpoint, body)["continuation"]
    monkeypatch.setattr(Path, "unlink", unlink)
    assert seen["accept_request_id"] is None
    assert "repair-publication" in seen["next_step"], json.dumps(seen)
    both = publication(h, instance, body)
    assert both["in_progress"]["request_id"] == both["completed"]["request_id"]
    assert "status" not in both["in_progress"]
    assert both["completed"]["status"] == "paused_pending"
    repaired = h.post(
        "repair-publication", {"home": "default", "instance_id": instance}
    )
    assert repaired["data"]["status"] == "paused_pending"
    h.stop()
    h.start()
    after = finished_apply(h, endpoint, body)["continuation"]
    assert (after["status"], after["reason"]) == ("blocked", "accept_not_dispatched")
    assert "repair-publication" not in after["next_step"]
    assert not accepts(h.read(instance, run))


def test_waiting_apply_backs_off_and_reads_one_projection(
    router_harness, workflow_files, monkeypatch
):
    h = router_harness
    workflow, project = h.flow(wait=True)
    instance = h.create(workflow, project)
    run = h.start_run(instance, mode="live")["run_id"]
    active = running(h, instance, run, "work")
    client, drafts = h.service.router_client, h.service.workflow_drafts
    waiting, polls, inspect = drafts._quiescent, [], client.inspect_run

    def quiescent(*args):
        thread = threading.get_ident()
        monkeypatch.setattr(
            client,
            "inspect_run",
            lambda *a: (
                polls.append(time.monotonic())
                if threading.get_ident() == thread
                else None,
                inspect(*a),
            )[1],
        )
        return waiting(*args)

    monkeypatch.setattr(drafts, "_quiescent", quiescent)
    body = opt_in_body(instance, run, active["state_version"])
    identity = draft(h, expanded(workflow_files(wait=True)))
    endpoint = f"/api/v1/router/drafts/{identity}/apply"
    assert h.http.post(endpoint, json=body).status_code == 202
    h.until(lambda: polls)
    time.sleep(1)
    assert 3 <= len(polls) <= 9  # every 20 ms would be up to 50 full replays
    (project / "release").touch()
    finished_apply(h, endpoint, body)

    state, reads = h.settled(instance, run, "succeeded"), []
    monkeypatch.setattr(client, "inspect_run", inspect)
    whole = client.inspect_instance
    monkeypatch.setattr(
        client, "inspect_instance", lambda *a: (reads.append(a), whole(*a))[1]
    )
    accepted = accepts(state)[0]
    found = client.receipt(
        "default", accepted["request_id"], instance_id=instance, run_id=run
    )
    assert found == accepted and not reads
    assert client.receipt("default", "0" * 32, instance_id=instance, run_id=run) is None
    assert len(reads) == 1


@pytest.fixture
def closing(router_factory, workflow_files, monkeypatch):
    """One service's controller held at its exit while another service edits.

    Core already reports the run quiescent here, and refuses every new control.
    """
    from millrace.router.controller import Controller

    owner = router_factory("owner")
    held_open, reached = threading.Event(), threading.Event()
    leave = Controller.release_terminal_hold

    def hold(controller):
        queue = json.loads(
            (controller.store.config.state_dir / ".queue.json").read_text()
        )
        if queue["state"] == "closing" and not reached.is_set():
            reached.set()
            assert held_open.wait(20)
        return leave(controller)

    monkeypatch.setattr(Controller, "release_terminal_hold", hold)
    editor = router_factory("editor", homes={"default": owner.home})

    def begin(**options):
        _, project = owner.flow(**options)
        instance = owner.create(owner.root / "workflow/workflow", project)
        run = owner.start_run(instance, mode="live")["run_id"]
        identity = draft(editor, expanded(workflow_files(**options)))
        version = owner.read(instance, run)["state_version"]
        body = opt_in_body(instance, run, version)
        return project, instance, run, f"/api/v1/router/drafts/{identity}/apply", body

    try:
        yield owner, editor, begin, reached, held_open
    finally:
        held_open.set()


def refusals(state, operation):
    return [r for r in controls(state, operation) if r["status"] == "refused"]


def test_apply_waits_for_another_services_closing_controller(closing):
    owner, editor, begin, reached, leave = closing
    project, instance, run, endpoint, body = begin(wait=True)
    owner.until(lambda: (project / "started").exists())
    body["base_state_version"] = owner.read(instance, run)["state_version"]
    assert editor.http.post(endpoint, json=body).status_code == 202
    owner.until(lambda: owner.read(instance, run)["run_gate"])
    (project / "release").touch()
    assert reached.wait(5)
    time.sleep(0.5)
    waiting = editor.read(instance, run)
    assert waiting["quiescent"] and not controls(waiting, "submit_revision")
    leave.set()
    seen = finished_apply(editor, endpoint, body)["continuation"]
    assert seen["status"] == "progress_observed", seen
    final = editor.settled(instance, run, "succeeded")
    assert [r["status"] for r in final["controls"][-3:]] == ["applied"] * 3
    assert (project / "archive.txt").read_text() == "archived 42\n"


@pytest.mark.parametrize("operation", ["pause_run", "submit_revision"])
def test_control_refused_by_a_closing_controller_is_replaced(
    closing, monkeypatch, operation
):
    owner, editor, begin, reached, leave = closing
    waits = operation == "submit_revision"
    project, instance, run, endpoint, body = begin(wait=waits, pause=not waits)
    client = editor.service.router_client
    clear = client.controller_is_clear
    if waits:
        owner.until(lambda: (project / "started").exists())
        # The wait can miss a controller that only just began closing.
        monkeypatch.setattr(client, "controller_is_clear", lambda *a: True)
    else:
        assert reached.wait(5)
    body["base_state_version"] = owner.read(instance, run)["state_version"]
    execute = client.execute_request

    def release_after_refusal(home, request, **kwargs):
        receipt = execute(home, request, **kwargs)
        if receipt["status"] == "refused":
            assert receipt["code"] == "busy" and receipt["retryable"] is True
            monkeypatch.setattr(client, "controller_is_clear", clear)
            leave.set()
        return receipt

    monkeypatch.setattr(client, "execute_request", release_after_refusal)
    assert editor.http.post(endpoint, json=body).status_code in (200, 202)
    if waits:
        owner.until(lambda: owner.read(instance, run)["run_gate"])
        (project / "release").touch()
    applied = finished_apply(editor, endpoint, body)
    seen = applied["continuation"]
    assert seen["accept_receipt"]["status"] == "applied", seen
    state = editor.read(instance, run)
    assert len(refusals(state, operation)) == 1
    assert len(controls(state, operation)) == 2
    assert len(accepts(state)) == 1
    submitted = applied["submit_request"]["request_id"]
    assert (submitted == body["request_id"]) is not waits
    retained = publication(editor, instance, body)["completed"]
    assert retained["submit_request"] == applied["submit_request"]


def test_repair_replaces_a_refused_submit(closing, monkeypatch):
    owner, editor, begin, reached, leave = closing
    project, instance, run, endpoint, body = begin(wait=True)
    owner.until(lambda: (project / "started").exists())
    body["base_state_version"] = owner.read(instance, run)["state_version"]
    client = editor.service.router_client
    with monkeypatch.context() as patch:
        patch.setattr(client, "controller_is_clear", lambda *a: True)
        assert editor.http.post(endpoint, json=body).status_code == 202
        owner.until(lambda: owner.read(instance, run)["run_gate"])
        (project / "release").touch()
        seen = finished_apply(editor, endpoint, body)["continuation"]
    assert (seen["status"], seen["reason"]) == ("blocked", "publication_core_refused")
    assert "repair-publication" in seen["next_step"]
    refused = refusals(editor.read(instance, run), "submit_revision")
    assert len(refused) == 3  # bounded, and each identity is settled for good
    leave.set()
    # A slow repair may answer 202; the publication status reports its completion.
    editor.post("repair-publication", {"home": "default", "instance_id": instance})

    def repaired():
        status = publication(editor, instance, body)
        return status if status["in_progress"] is None else None

    status = editor.until(repaired)
    assert status["completed"]["status"] == "paused_pending"
    assert status["continuation"]["reason"] == "accept_not_dispatched"
    state = editor.read(instance, run)
    assert refusals(state, "submit_revision") == refused
    candidate = status["completed"]["candidate_id"]
    assert state["pending_revision"]["candidate_id"] == candidate
    assert not accepts(state)


def test_controller_wait_is_bounded(closing, monkeypatch):
    import millrace_os.workflow_drafts as writes

    owner, editor, begin, reached, leave = closing
    project, instance, run, endpoint, body = begin(wait=True)
    owner.until(lambda: (project / "started").exists())
    monkeypatch.setattr(writes, "CONTROLLER_WAIT", 0.2)
    body["base_state_version"] = owner.read(instance, run)["state_version"]
    assert editor.http.post(endpoint, json=body).status_code == 202
    owner.until(lambda: owner.read(instance, run)["run_gate"])
    (project / "release").touch()
    seen = finished_apply(editor, endpoint, body)["continuation"]
    assert seen["reason"] == "publication_controller_busy"
    assert "repair-publication" in seen["next_step"]
    assert not controls(editor.read(instance, run), "submit_revision")


@pytest.mark.parametrize("cancel", [False, True], ids=["pause", "cancel"])
def test_observing_service_shutdown_leaves_the_run_alone(
    continued, router_factory, monkeypatch, cancel
):
    h, _, project, instance, run, endpoint, body = continued
    finished_apply(h, endpoint, body)
    before = running(h, instance, run, "archive")
    observer = router_factory("observer", homes={"default": h.home})
    drafts, release = observer.service.workflow_drafts, threading.Event()
    observe = drafts._reobserve_apply
    monkeypatch.setattr(
        drafts, "_reobserve_apply", lambda *a: (release.wait(10), observe(*a))[1]
    )
    assert observer.http.post(endpoint, json=body).status_code == 202
    [call] = observer.service.router_workers.snapshot()
    assert call["joined"] is False
    if cancel:
        observer.service.router_workers.request_shutdown(cancel=True)
    stopping = threading.Thread(target=observer.service.stop)
    stopping.start()
    time.sleep(0.5)
    assert h.read(instance, run)["controls"] == before["controls"]
    release.set()
    stopping.join(10)
    assert not stopping.is_alive()
    assert h.read(instance, run)["controls"] == before["controls"]
    (project / "first.finish").touch()
    assert h.settled(instance, run, "succeeded")["controls"] == before["controls"]


def test_status_read_during_acceptance_is_never_a_false_refusal(
    router_factory, workflow_files, monkeypatch
):
    h = router_factory("applying")
    workflow, project = h.flow(pause=True)
    instance = h.create(workflow, project)
    run = h.start_run(instance, mode="live")["run_id"]
    before = h.settled(instance, run, "paused")
    drafts = h.service.workflow_drafts
    proceed, staged, resume = (
        drafts._continue_apply,
        threading.Event(),
        threading.Event(),
    )

    def paused_before_accept(*args):
        staged.set()
        assert resume.wait(10)
        return proceed(*args)

    monkeypatch.setattr(drafts, "_continue_apply", paused_before_accept)
    identity = draft(h, expanded(workflow_files(pause=True)))
    body = opt_in_body(instance, run, before["state_version"])
    endpoint = f"/api/v1/router/drafts/{identity}/apply"
    reader = router_factory("reading", homes={"default": h.home})
    try:
        assert h.http.post(endpoint, json=body).status_code == 202
        assert staged.wait(5)
        # Staged and undecided: another service cannot know whether it accepts.
        between = publication(reader, instance, body)
        assert between["in_progress"] is None
        assert between["completed"]["status"] == "paused_pending"
        seen = between["continuation"]
        assert (seen["status"], seen["reason"]) == (
            "uncertain",
            "accept_dispatch_unconfirmed",
        )
        # The Apply now accepts between this read's intent and its markers.
        observer = reader.service.workflow_drafts
        records, torn = observer._publication_records, []

        def advance(*args):
            found = records(*args)
            if not torn:
                torn.append(True)
                resume.set()
                h.until(lambda: accepts(h.read(instance, run)))
            return found

        monkeypatch.setattr(observer, "_publication_records", advance)
        after = publication(reader, instance, body)["continuation"]
    finally:
        resume.set()
    assert torn and after["status"] in {"accepted", "progress_observed"}, after
    assert after["accept_receipt"] == accepts(h.read(instance, run))[0]


def test_refused_preflight_has_no_markers_to_report(router_harness, workflow_files):
    h = router_harness
    workflow, project = h.flow(pause=True)
    instance = h.create(workflow, project)
    run = h.start_run(instance)["run_id"]  # locked
    before = h.settled(instance, run, "paused")
    body = opt_in_body(instance, run, before["state_version"])
    identity = draft(h, expanded(workflow_files(pause=True)))
    endpoint = f"/api/v1/router/drafts/{identity}/apply"
    applied = finished_apply(h, endpoint, body)["continuation"]
    status = publication(h, instance, body)
    assert status["in_progress"] is None and status["completed"] is None
    seen = status["continuation"]
    assert (seen["status"], seen["reason"]) == ("blocked", "edit_mode_ineligible")
    assert seen["reason"] == applied["reason"]
    assert h.read(instance, run) == before


@pytest.fixture(params=["finished"])
def hosted(router_harness, workflow_files, monkeypatch, request):
    """A pause of a finished or unknown run holds the controller of a later run."""
    from millrace.router.controller import Controller

    h = router_harness
    h.service.router_workers.observation_timeout = 2
    workflow, project = h.flow(wait=True)
    instance = h.create(workflow, project)
    (project / "release").touch()
    old = h.start_run(instance, mode="live")["run_id"]
    h.settled(instance, old, "succeeded")
    (project / "release").unlink()
    (project / "started").unlink()
    entered, serve = threading.Event(), threading.Event()
    begin = Controller.release_terminal_hold
    target = old if request.param == "finished" else uuid4().hex
    pause = h.request("pause_run", instance, target)

    def hold(controller):
        if threading.current_thread().name.endswith(pause["request_id"]):
            entered.set()
            assert serve.wait(20)
        return begin(controller)

    monkeypatch.setattr(Controller, "release_terminal_hold", hold)

    def behind_pause(send):
        """Queue one control behind the pause, which then executes its run."""
        h.service.router_workers.submit("default", pause, bypass_guard=True)
        assert entered.wait(5)
        try:
            return send()
        finally:
            if "accept_held" not in begin_with:
                serve.set()

    begin_with = {"serve": serve, "entered": entered}

    def start():
        version = h.read(instance)["state_version"]
        request = h.request(
            "start_run", instance, version=version, payload={"edit_mode": "live"}
        )
        behind_pause(lambda: h.send(request, wait=False))
        run = h.send(request)["run_id"]
        h.until(lambda: (project / "started").exists())
        return run, "release"

    def accept():
        run = h.start_run(instance, mode="live")["run_id"]
        h.until(lambda: (project / "started").exists())
        client = h.service.router_client
        execute = client.execute_request

        def queued(home, request, **kwargs):
            if request["operation"] != "accept_revision":
                return execute(home, request, **kwargs)
            return behind_pause(lambda: execute(home, request, **kwargs))

        monkeypatch.setattr(client, "execute_request", queued)
        body = opt_in_body(instance, run, h.read(instance, run)["state_version"])
        identity = draft(h, held(workflow_files(wait=True), "first"))
        endpoint = f"/api/v1/router/drafts/{identity}/apply"
        assert h.http.post(endpoint, json=body).status_code == 202
        h.until(lambda: h.read(instance, run)["run_gate"])
        (project / "release").touch()
        if "accept_held" in begin_with:
            h.until(lambda: accepts(h.read(instance, run)))
            return run, endpoint, body
        h.until(lambda: (project / "first.runs").exists())
        return run, "first.finish"

    begin_with.update(start=start, accept=accept)
    try:
        yield h, project, instance, pause, begin_with
    finally:
        serve.set()
        for name in ("release", "first.finish"):
            (project / name).touch()


def holding(h, pause):
    """The pause itself is settled, and its call still executes the later run."""
    rows = h.service.router_workers.snapshot()
    [row] = [r for r in rows if r["observation"]["request_id"] == pause["request_id"]]
    receipt = row["observation"]["core_receipt"] or {}
    return row["joined"] is False and receipt.get("status") in {"applied", "refused"}


def active_calls(h):
    rows = h.service.router_workers.snapshot()
    return [r["observation"]["request_id"] for r in rows if not r["joined"]]


@pytest.mark.parametrize("hosted", ["finished", "unknown"], indirect=True)
@pytest.mark.parametrize("control", ["start", "accept"])
def test_cancel_reaches_a_run_hosted_by_an_earlier_pause(hosted, control):
    h, project, instance, pause, begin = hosted
    run, finish = begin[control]()
    h.until(lambda: holding(h, pause))
    receipt = h.send(h.request("cancel_run", instance, run))
    assert receipt["status"] == "applied", receipt
    (project / finish).touch()
    h.settled(instance, run, "cancelled")


@pytest.mark.parametrize("cancel", [False, True], ids=["pause", "cancel"])
@pytest.mark.parametrize("hosted", ["finished", "unknown"], indirect=True)
@pytest.mark.parametrize("control", ["start", "accept"])
def test_shutdown_stops_a_run_hosted_by_an_earlier_pause(hosted, control, cancel):
    h, project, instance, pause, begin = hosted
    run, finish = begin[control]()
    h.until(lambda: holding(h, pause))
    before = h.read(instance, run)
    h.service.router_workers.request_shutdown(cancel=cancel)
    stopping = threading.Thread(target=h.service.stop)
    stopping.start()
    client = h.service.router_client
    operation = "cancel_run" if cancel else "pause_run"
    seen = len(controls(before, operation))

    def stopped():
        state = client.inspect_run("default", instance, run)
        found = controls(state, operation)
        return found[-1] if len(found) > seen else None

    try:
        assert h.until(stopped)["status"] in {"applied", "queued"}
    finally:
        (project / finish).touch()
    stopping.join(20)
    assert not stopping.is_alive()
    state = client.inspect_run("default", instance, run)
    assert state["status"] == ("cancelled" if cancel else "paused")
    assert state["quiescent"] and not state["inflight_invocations"]


def fail_next_stop(monkeypatch, client):
    """Let the next stop end with an error before Core records it."""
    execute, failed = client.execute_request, threading.Event()

    def fail_once(home, request, **kwargs):
        if request["operation"] == "pause_run" and not failed.is_set():
            failed.set()
            raise OSError(errno.EMFILE, "too many open files")
        return execute(home, request, **kwargs)

    monkeypatch.setattr(client, "execute_request", fail_once)
    return failed


@pytest.mark.parametrize("fails", [False, True], ids=["sent", "failed_once"])
@pytest.mark.parametrize("control", ["start", "accept"])
def test_shutdown_stops_hosted_work_before_its_next_command(
    hosted, monkeypatch, control, fails
):
    """The run is ready, and the holding call is about to execute it."""
    from millrace.router import controller

    h, _, instance, pause, begin = hosted
    ready, execute = threading.Event(), threading.Event()
    engine = controller.run_engine

    def run_engine(*args, **kwargs):
        if threading.current_thread().name.endswith(pause["request_id"]):
            ready.set()
            assert execute.wait(20)
        return engine(*args, **kwargs)

    if control == "accept":
        begin["accept_held"] = True
        run, endpoint, body = begin["accept"]()
        monkeypatch.setattr(controller, "run_engine", run_engine)
        begin["serve"].set()
        assert ready.wait(5)
        finished_apply(h, endpoint, body)
    else:
        monkeypatch.setattr(controller, "run_engine", run_engine)
        version = h.read(instance)["state_version"]
        start = h.request(
            "start_run", instance, version=version, payload={"edit_mode": "live"}
        )
        h.service.router_workers.submit("default", pause, bypass_guard=True)
        assert begin["entered"].wait(5)
        h.send(start, wait=False)
        begin["serve"].set()
        assert ready.wait(5)
        run = h.send(start)["run_id"]
    h.until(lambda: active_calls(h) == [pause["request_id"]])
    client = h.service.router_client
    before = client.inspect_run("default", instance, run)
    assert before["status"] in {"ready", "running"}
    assert not before["inflight_invocations"]
    stops = len(controls(before, "pause_run"))
    failed = fail_next_stop(monkeypatch, client) if fails else None
    h.service.request_shutdown()

    def stopped():
        state = client.inspect_run("default", instance, run)
        return len(controls(state, "pause_run")) > stops

    try:
        h.until(stopped)
        assert failed is None or failed.is_set()
    finally:
        execute.set()
    h.service.stop()
    state = client.inspect_run("default", instance, run)
    assert state["status"] == "paused"
    assert len(state["invocations"]) == len(before["invocations"])


EXECUTE = """
import json, pathlib, sys
from millrace_plus.router.control import execute_request

home, request = pathlib.Path(sys.argv[1]), json.loads(sys.argv[2])
execute_request(request, state_home=home)
"""

# The same controller on a slow machine: its command is already running, but Core
# records that start only once the `record` file exists.
LATE_RECORD = """
import pathlib, sys, time
from millrace.router.store import Store

project, recorded = pathlib.Path(sys.argv[3]), Store.active

def active(*args):
    while not (project / "record").exists():
        time.sleep(0.01)
    recorded(*args)

Store.active = active
"""


@pytest.mark.parametrize("operation", ["pause_run", "cancel_run"])
def test_replayed_stop_never_claims_another_services_run(
    router_harness, monkeypatch, operation
):
    """Core settled this stop long ago; another process executes the current run."""
    h = router_harness
    workflow, project = h.flow(wait=True)
    instance = h.create(workflow, project)
    (project / "release").touch()
    old = h.start_run(instance)["run_id"]
    h.settled(instance, old, "succeeded")
    stop = h.request(operation, instance, old)
    assert h.send(stop)["status"] == "applied"
    h.stop()
    h.start()  # a new service lifetime has no record of that call
    for name in ("release", "started"):
        (project / name).unlink()  # stopping the harness also releases its projects
    begin = h.request(
        "start_run",
        instance,
        version=h.read(instance)["state_version"],
        payload={"edit_mode": "locked"},
    )
    other = subprocess.Popen(
        [sys.executable, "-c", EXECUTE, str(h.home), json.dumps(begin)]
    )
    client, workers = h.service.router_client, h.service.router_workers
    entering, execute = threading.Event(), client.execute_request

    def slow_entry(home, request, **kwargs):
        if request["request_id"] == stop["request_id"]:
            entering.wait(20)
        return execute(home, request, **kwargs)

    monkeypatch.setattr(client, "execute_request", slow_entry)
    stopping = threading.Thread(target=h.service.stop)
    try:
        h.until(lambda: (project / "started").exists())
        [run] = [
            row["id"] for row in h.read(instance)["runs"] if row["status"] == "running"
        ]
        before = client.inspect_run("default", instance, run)
        workers.submit("default", stop, bypass_guard=True)
        h.until(lambda: holding(h, stop))
        workers.request_shutdown(cancel=True)
        stopping.start()
        time.sleep(0.5)
        during = client.inspect_run("default", instance, run)
        assert during["controls"] == before["controls"]
        assert during["inflight_invocations"] == before["inflight_invocations"] != []
        entering.set()
        stopping.join(10)
        assert not stopping.is_alive()
    finally:
        entering.set()
        (project / "release").touch()
        assert other.wait(20) == 0
    final = client.inspect_run("default", instance, run)
    assert final["status"] == "succeeded"
    assert final["controls"] == before["controls"]


@pytest.mark.parametrize("hosted", ["finished", "unknown"], indirect=True)
def test_cancel_escalates_after_an_external_pause_of_a_hosted_run(hosted):
    """The pause applies at once, while the hosted command keeps running."""
    h, project, instance, pause, begin = hosted
    run, finish = begin["start"]()
    h.until(lambda: holding(h, pause))
    assert h.send(h.request("pause_run", instance, run))["status"] == "applied"
    client, workers = h.service.router_client, h.service.router_workers

    def read():
        return client.inspect_run("default", instance, run)

    assert read()["status"] == "paused" and read()["inflight_invocations"]
    # Only the holding call remains, so no other call names this run.
    h.until(lambda: active_calls(h) == [pause["request_id"]])
    workers.request_shutdown()
    stopping = threading.Thread(target=h.service.stop)
    stopping.start()
    workers.request_shutdown(cancel=True)
    try:
        h.until(lambda: controls(read(), "cancel_run"))
    finally:
        (project / finish).touch()
    stopping.join(20)
    assert not stopping.is_alive()
    assert read()["status"] == "cancelled"


def slow_review(h):
    """Make the second node wait too, so a resumed run has work to execute."""
    review = h.root / "workflow/workflow/review.py"
    review.write_text(
        "import time\nfrom pathlib import Path\n"
        "Path('reviewing').touch()\n"
        "end = time.monotonic() + 8\n"
        "while not Path('reviewed').exists() and time.monotonic() < end:\n"
        "    time.sleep(.01)\n" + review.read_text()
    )


@pytest.mark.parametrize("own", ["started", "unobserved", "hosted"])
def test_escalation_leaves_a_run_that_another_service_resumed(hosted, own, monkeypatch):
    """This service's holder has returned, but it still drains unrelated work."""
    h, project, instance, pause, begin = hosted
    slow_review(h)
    if own == "hosted":
        run, finish = begin["start"]()
        h.until(lambda: active_calls(h) == [pause["request_id"]])
    else:
        run, finish = h.start_run(instance, mode="live")["run_id"], "release"
        h.until(lambda: (project / "started").exists())
    client, workers = h.service.router_client, h.service.router_workers
    inspect, scan, unrelated = client.inspect_run, threading.Event(), threading.Event()

    def read():
        return inspect("default", instance, run)

    if own == "unobserved":
        # The coordinator never sees the paused state between its two scans.
        def delayed(*args):
            if threading.current_thread().name == "millrace-os-drain" and (
                controls(read(), "pause_run")
            ):
                assert scan.wait(20)
            return inspect(*args)

        monkeypatch.setattr(client, "inspect_run", delayed)
    local = {
        "format": "millrace-os-local-request/v1",
        "operation": "catalog",
        "request_id": uuid4().hex,
    }
    workers.submit("default", local, operation=lambda: unrelated.wait(20))
    workers.request_shutdown()
    stopping = threading.Thread(target=h.service.stop)
    stopping.start()
    other = None
    try:
        h.until(lambda: controls(read(), "pause_run"))
        (project / finish).touch()
        h.until(lambda: active_calls(h) == [local["request_id"]])
        paused = read()
        assert paused["status"] == "paused" and paused["quiescent"]
        resume = h.request("resume_run", instance, run, version=paused["state_version"])
        other = subprocess.Popen(
            [sys.executable, "-c", EXECUTE, str(h.home), json.dumps(resume)]
        )
        h.until(lambda: (project / "reviewing").exists())
        workers.request_shutdown(cancel=True)
        scan.set()
        time.sleep(0.5)
        resumed = read()
        assert not controls(resumed, "cancel_run")
        assert resumed["inflight_invocations"] and not resumed["cancel_requested"]
    finally:
        unrelated.set()
        scan.set()
        for name in ("reviewed", finish):
            (project / name).touch()
    stopping.join(20)
    assert not stopping.is_alive()
    assert other.wait(20) == 0
    assert read()["status"] == "succeeded"


def test_shutdown_stops_its_own_resume_that_applies_after_the_pause(
    hosted, monkeypatch
):
    """Another process applies the resume that this service had already admitted."""
    h, project, instance, _, _ = hosted
    slow_review(h)
    run = h.start_run(instance, mode="live")["run_id"]
    h.until(lambda: (project / "started").exists())
    assert h.send(h.request("pause_run", instance, run))["status"] == "applied"
    (project / "release").touch()
    paused = h.settled(instance, run, "paused")
    client, workers = h.service.router_client, h.service.router_workers
    resume = h.request("resume_run", instance, run, version=paused["state_version"])
    entering, execute = threading.Event(), client.execute_request

    def slow_entry(home, request, **kwargs):
        if request["request_id"] == resume["request_id"]:
            assert entering.wait(20)
        return execute(home, request, **kwargs)

    def read():
        return client.inspect_run("default", instance, run)

    monkeypatch.setattr(client, "execute_request", slow_entry)
    workers.submit("default", resume)
    workers.request_shutdown()
    stopping = threading.Thread(target=h.service.stop)
    stopping.start()
    other = None
    try:
        time.sleep(0.3)
        assert read()["controls"] == paused["controls"]  # nothing to stop yet
        other = subprocess.Popen(
            [sys.executable, "-c", EXECUTE, str(h.home), json.dumps(resume)]
        )
        h.until(lambda: (project / "reviewing").exists())
        entering.set()
        h.until(lambda: read()["controls"][-1]["operation"] == "pause_run")
        assert stopping.is_alive()  # its admitted work is still executing
        (project / "reviewed").touch()
        stopping.join(20)
        assert not stopping.is_alive()
    finally:
        entering.set()
        (project / "reviewed").touch()
        assert other is None or other.wait(20) == 0
    final = read()
    assert not final["inflight_invocations"]
    assert [row["operation"] for row in final["controls"]] == [
        "pause_run",
        "resume_run",
        "pause_run",
    ]


def paused_before_review(h, project, instance):
    """A run paused after its first node; a resume then runs its second one."""
    slow_review(h)
    run = h.start_run(instance, mode="live")["run_id"]
    h.until(lambda: (project / "started").exists())
    assert h.send(h.request("pause_run", instance, run))["status"] == "applied"
    (project / "release").touch()
    state = h.settled(instance, run, "paused")
    return run, h.request("resume_run", instance, run, version=state["state_version"])


def test_returned_queued_resume_belongs_to_the_controller_that_took_it(
    hosted, router_factory
):
    """The other service applies and executes it, before or after this shutdown."""
    h, project, instance, pause, begin = hosted
    run, resume = paused_before_review(h, project, instance)
    other = router_factory("other", homes={"default": h.home})
    other.service.router_workers.submit("default", pause, bypass_guard=True)
    assert begin["entered"].wait(5)
    call = h.service.router_workers.submit("default", resume)
    assert call.done.wait(5) and call.receipt["status"] == "queued"
    h.until(lambda: not active_calls(h))
    h.service.router_workers.request_shutdown(cancel=True)
    stopping = threading.Thread(target=h.service.stop)
    stopping.start()
    stopping.join(5)
    assert not stopping.is_alive()
    begin["serve"].set()
    (project / "reviewed").touch()
    final = other.settled(instance, run, "succeeded")
    assert [row["operation"] for row in final["controls"]] == [
        "pause_run",
        "resume_run",
    ]


def test_shutdown_replaces_a_stop_that_a_closing_controller_refused(closing):
    owner, _, begin, reached, leave = closing
    project, instance, run, _, _ = begin(wait=True)
    owner.until(lambda: (project / "started").exists())
    owner.send(owner.request("pause_run", instance, run))
    (project / "release").touch()
    assert reached.wait(5)  # the start call still holds the closing controller
    client = owner.service.router_client

    def pauses():
        rows = controls(client.inspect_run("default", instance, run), "pause_run")
        return [row["status"] for row in rows]

    owner.service.router_workers.request_shutdown()
    stopping = threading.Thread(target=owner.service.stop)
    stopping.start()
    try:
        owner.until(lambda: "refused" in pauses())
    finally:
        leave.set()
    stopping.join(20)
    assert not stopping.is_alive()
    assert pauses().count("applied") == 2 and pauses().count("refused") < 8
    final = client.inspect_run("default", instance, run)
    assert final["quiescent"] and final["status"] == "paused"


@pytest.fixture
def foreign(router_harness, request, monkeypatch):
    """Another process executes a run that this service did not start.

    The run is ready once Core has recorded its started command. The command itself
    runs a little earlier, and the record still advances the run's state version.
    """
    late = getattr(request, "param", None) == "late_record"
    h = router_harness
    workflow, project = h.flow(wait=True)
    instance = h.create(workflow, project)
    begin = h.request(
        "start_run",
        instance,
        version=h.read(instance)["state_version"],
        payload={"edit_mode": "live"},
    )
    script = LATE_RECORD + EXECUTE if late else EXECUTE
    other = subprocess.Popen(
        [sys.executable, "-c", script, str(h.home), json.dumps(begin), str(project)]
    )

    def recorded():
        [row] = h.read(instance, run)["invocations"]
        return row["status"] == "active" and row["pid"] is not None

    try:
        h.until(lambda: (project / "started").exists())
        [run] = [row["id"] for row in h.read(instance)["runs"]]
        if late:
            # Core records the start right after the first read of the run, so that
            # whoever took that read holds a stale state version.
            client, record = h.service.router_client, project / "record"

            def read(*args, inspect=client.inspect_run):
                state = inspect(*args)
                if not record.exists():
                    record.touch()
                    version = state["state_version"]
                    h.until(lambda: inspect(*args)["state_version"] > version)
                return state

            monkeypatch.setattr(client, "inspect_run", read)
        h.until(recorded)
        yield h, project, instance, run, other
    finally:
        (project / "release").touch()
        other.kill()
        other.wait(20)


def freeze(h, instance, other):
    """Stop a controller process while it holds only Core's controller lock.

    Frozen inside one of Core's short command or store locks, it would block every
    other caller, which is not the state that these tests are about.
    """
    state = h.home / "instances" / instance
    while True:
        other.send_signal(signal.SIGSTOP)
        os.waitpid(other.pid, os.WUNTRACED)
        store = sqlite3.connect(state / "state.sqlite3", timeout=0)
        try:
            with open(state / ".commands.lock") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                store.execute("BEGIN IMMEDIATE")
                store.rollback()
            return
        except (BlockingIOError, sqlite3.OperationalError):
            other.send_signal(signal.SIGCONT)
            time.sleep(0.01)
        finally:
            store.close()


def test_refused_resume_does_not_claim_the_run_it_named(foreign):
    h, project, instance, run, other = foreign
    client, workers = h.service.router_client, h.service.router_workers
    version = client.inspect_run("default", instance, run)["state_version"]
    call = workers.submit(
        "default", h.request("resume_run", instance, run, version=version + 5)
    )

    def refused():
        rows = client.inspect_run("default", instance, run)["controls"]
        return rows and rows[-1]["status"] == "refused"

    h.until(refused)
    workers.request_shutdown(cancel=True)
    with workers._lock:  # the same timing with a call that has not joined yet
        workers._closing_calls[("default", call.request["request_id"])] = call
    h.service.stop()
    state = client.inspect_run("default", instance, run)
    assert not controls(state, "cancel_run") and state["inflight_invocations"]
    (project / "release").touch()
    assert other.wait(20) == 0
    assert client.inspect_run("default", instance, run)["status"] == "succeeded"


def test_shutdown_settles_its_stop_whose_controller_was_killed(foreign):
    """Nothing else enters Core here, so shutdown has to settle its own queue."""
    h, project, instance, run, other = foreign
    client, workers = h.service.router_client, h.service.router_workers
    applying = threading.Event()
    local = {
        "format": "millrace-os-local-request/v1",
        "operation": "apply",
        "instance_id": instance,
        "run_id": run,
        "request_id": uuid4().hex,
    }
    workers.submit("default", local, operation=lambda: applying.wait(20))
    freeze(h, instance, other)
    stopping = threading.Thread(target=h.service.stop)
    stopping.start()

    def pauses():
        rows = controls(client.inspect_run("default", instance, run), "pause_run")
        return [row["status"] for row in rows]

    h.until(lambda: pauses() == ["queued"])
    time.sleep(0.5)
    assert pauses() == ["queued"]  # a live controller is only waited for
    applying.set()
    other.kill()
    other.wait(20)
    (project / "release").touch()
    stopping.join(20)
    assert not stopping.is_alive()
    assert "queued" not in pauses() and len(pauses()) == 2


HOLD = """
import json, pathlib, sys, time
from millrace.router.controller import Controller
from millrace_plus.router.control import execute_request

home, request, folder = pathlib.Path(sys.argv[1]), json.loads(sys.argv[2]), sys.argv[3]
begin = Controller.release_terminal_hold

def hold(controller):
    pathlib.Path(folder, "holding").touch()
    while not pathlib.Path(folder, "serve").exists():
        time.sleep(0.01)
    return begin(controller)

Controller.release_terminal_hold = hold
execute_request(request, state_home=home)
"""


@pytest.fixture
def holder(router_harness):
    """Another process that holds the controller, then serves what is queued."""
    h = router_harness
    workflow, project = h.flow(wait=True)
    instance = h.create(workflow, project)
    (project / "release").touch()
    old = h.start_run(instance, mode="live")["run_id"]
    h.settled(instance, old, "succeeded")
    for name in ("release", "started"):
        (project / name).unlink()
    processes = []

    def hold():
        request = json.dumps(h.request("pause_run", instance, old))
        processes.append(
            subprocess.Popen(
                [sys.executable, "-c", HOLD, str(h.home), request, str(project)]
            )
        )
        h.until(lambda: (project / "holding").exists())
        return processes[0]

    try:
        yield h, project, instance, hold
    finally:
        for name in ("serve", "release", "reviewed", "first.finish"):
            (project / name).touch()
        for process in processes:
            process.wait(20)


@pytest.mark.parametrize("slow", [False, True], ids=["returned", "returning"])
def test_apply_hands_the_run_over_with_its_queued_accept(
    holder, workflow_files, monkeypatch, slow
):
    h, project, instance, hold = holder
    client, workers = h.service.router_client, h.service.router_workers
    run = h.start_run(instance, mode="live")["run_id"]
    h.until(lambda: (project / "started").exists())
    execute, returning = client.execute_request, threading.Event()

    def queued(home, request, **kwargs):
        accept = request["operation"] == "accept_revision"
        if accept:
            hold()
        result = execute(home, request, **kwargs)
        if accept and slow:
            assert returning.wait(20)
        return result

    monkeypatch.setattr(client, "execute_request", queued)
    body = opt_in_body(instance, run, h.read(instance, run)["state_version"])
    identity = draft(h, held(workflow_files(wait=True), "first"))
    endpoint = f"/api/v1/router/drafts/{identity}/apply"
    assert h.http.post(endpoint, json=body).status_code == 202
    h.until(lambda: h.read(instance, run)["run_gate"])
    (project / "release").touch()
    h.until(lambda: accepts(h.read(instance, run)))
    if not slow:
        h.until(lambda: active_calls(h) == [body["request_id"]])
    workers.request_shutdown(cancel=True)
    stopping = threading.Thread(target=h.service.stop)
    stopping.start()
    time.sleep(0.5)
    assert stopping.is_alive()  # the Apply still observes its accept
    (project / "serve").touch()
    h.until(lambda: (project / "first.runs").exists())
    if slow:
        time.sleep(1)  # the other service already executes the run
        returning.set()
    stopping.join(10)
    assert not stopping.is_alive()
    state = client.inspect_run("default", instance, run)
    assert not controls(state, "cancel_run") and state["inflight_invocations"]
    (project / "first.finish").touch()
    h.until(
        lambda: client.inspect_run("default", instance, run)["status"] == "succeeded"
    )


def test_resume_handed_over_during_shutdown_is_not_stopped(holder, monkeypatch):
    """Its call was still active when shutdown began, then returned `queued`."""
    h, project, instance, hold = holder
    client, workers = h.service.router_client, h.service.router_workers
    run, resume = paused_before_review(h, project, instance)
    hold()
    returning, unrelated, execute = (
        threading.Event(),
        threading.Event(),
        client.execute_request,
    )

    def slow_return(home, request, **kwargs):
        result = execute(home, request, **kwargs)
        if request["request_id"] == resume["request_id"]:
            assert returning.wait(20)
        return result

    monkeypatch.setattr(client, "execute_request", slow_return)
    local = {
        "format": "millrace-os-local-request/v1",
        "operation": "catalog",
        "request_id": uuid4().hex,
    }
    workers.submit("default", local, operation=lambda: unrelated.wait(20))
    call = workers.submit("default", resume)
    h.until(lambda: (call.receipt or {}).get("status") == "queued")
    workers.request_shutdown(cancel=True)
    stopping = threading.Thread(target=h.service.stop)
    stopping.start()
    (project / "serve").touch()
    h.until(lambda: (project / "reviewing").exists())
    time.sleep(1)  # the other service already executes the run
    returning.set()
    time.sleep(0.5)
    state = client.inspect_run("default", instance, run)
    assert not controls(state, "cancel_run") and state["inflight_invocations"]
    unrelated.set()
    stopping.join(10)
    assert not stopping.is_alive()
    (project / "reviewed").touch()
    h.until(
        lambda: client.inspect_run("default", instance, run)["status"] == "succeeded"
    )


@pytest.mark.parametrize(
    ("foreign", "dies"),
    [(None, True), (None, False), ("late_record", False)],
    indirect=["foreign"],
    ids=["dead", "stalled", "stalled_late_record"],
)
def test_apply_pause_behind_a_lost_controller_ends(
    foreign, workflow_files, monkeypatch, dies
):
    from millrace_os import workflow_drafts

    h, project, instance, run, other = foreign
    if not dies:
        monkeypatch.setattr(workflow_drafts, "CONTROLLER_WAIT", 0.5)
    client = h.service.router_client
    version = client.inspect_run("default", instance, run)["state_version"]
    body = opt_in_body(instance, run, version)
    identity = draft(h, expanded(workflow_files(wait=True)))
    endpoint = f"/api/v1/router/drafts/{identity}/apply"
    freeze(h, instance, other)
    assert h.http.post(endpoint, json=body).status_code == 202
    h.until(lambda: controls(h.read(instance, run), "pause_run"))
    if dies:
        other.kill()
        other.wait(20)
        (project / "release").touch()
    seen = finished_apply(h, endpoint, body)["continuation"]
    [pause] = controls(h.read(instance, run), "pause_run")
    if dies:
        assert pause["status"] == "applied"
        assert seen["reason"] == "publication_writer_unresolved"
    else:
        assert pause["status"] == "queued"
        assert seen["reason"] == "publication_controller_busy"
        other.send_signal(signal.SIGCONT)
    assert publication(h, instance, body)["in_progress"]["pause_request"]
    assert "repair" in seen["next_step"] or dies
    stopping = threading.Thread(target=h.service.stop)
    stopping.start()
    stopping.join(10)
    assert not stopping.is_alive()


def test_apply_ends_when_the_controller_dies_during_a_command(foreign, workflow_files):
    """Its pause is applied, but nobody is left to record how the command ends."""
    h, project, instance, run, other = foreign
    client = h.service.router_client
    version = client.inspect_run("default", instance, run)["state_version"]
    body = opt_in_body(instance, run, version)
    identity = draft(h, expanded(workflow_files(wait=True)))
    endpoint = f"/api/v1/router/drafts/{identity}/apply"
    assert h.http.post(endpoint, json=body).status_code == 202

    def paused():
        [pause] = controls(h.read(instance, run), "pause_run") or [{}]
        return pause.get("status") == "applied"

    h.until(paused)
    time.sleep(1)
    assert active_calls(h) == [body["request_id"]]  # it waits for the command
    other.kill()
    other.wait(20)
    seen = finished_apply(h, endpoint, body)["continuation"]
    assert seen["reason"] == "publication_writer_unresolved"
    assert publication(h, instance, body)["in_progress"]["pause_request"]
    assert not controls(h.read(instance, run), "submit_revision")


@pytest.mark.parametrize("fails", [False, True], ids=["sent", "failed_once"])
def test_shutdown_ends_when_the_controller_dies_after_its_pause(
    foreign, workflow_files, monkeypatch, fails
):
    h, project, instance, run, other = foreign
    client = h.service.router_client
    version = client.inspect_run("default", instance, run)["state_version"]
    body = opt_in_body(instance, run, version)
    identity = draft(h, expanded(workflow_files(wait=True)))
    endpoint = f"/api/v1/router/drafts/{identity}/apply"
    assert h.http.post(endpoint, json=body).status_code == 202

    def applied(count):
        rows = controls(client.inspect_run("default", instance, run), "pause_run")
        return [row["status"] for row in rows] == ["applied"] * count

    h.until(lambda: applied(1))  # the Apply's own
    h.service.request_shutdown()
    stopping = threading.Thread(target=h.service.stop)
    stopping.start()
    h.until(lambda: applied(2))  # and the one that shutdown sent
    failed = fail_next_stop(monkeypatch, client) if fails else None
    other.kill()
    other.wait(20)
    stopping.join(10)
    assert not stopping.is_alive()
    state = client.inspect_run("default", instance, run)
    assert applied(3) and not state["inflight_invocations"]
    assert failed is None or failed.is_set()
    assert state["invocations"][-1]["status"] == "uncertain"


def test_failed_controller_probe_does_not_end_the_drain(foreign, monkeypatch):
    h, project, instance, run, other = foreign
    client, workers = h.service.router_client, h.service.router_workers
    gone, failed = client.controller_is_gone, threading.Event()

    def fail_once(*args):
        if not failed.is_set():
            failed.set()
            raise OSError(errno.EMFILE, "too many open files")
        return gone(*args)

    monkeypatch.setattr(client, "controller_is_gone", fail_once)
    applying = threading.Event()
    local = {
        "format": "millrace-os-local-request/v1",
        "operation": "apply",
        "instance_id": instance,
        "run_id": run,
        "request_id": uuid4().hex,
    }
    workers.submit("default", local, operation=lambda: applying.wait(20))
    h.service.request_shutdown()
    assert failed.wait(5)
    time.sleep(0.2)
    assert h.service._shutdown_thread.is_alive()
    (project / "release").touch()
    assert other.wait(20) == 0
    applying.set()
    h.service.stop()
    [pause] = controls(client.inspect_run("default", instance, run), "pause_run")
    assert pause["status"] == "applied"


def test_shutdown_stops_work_that_outlives_its_command(router_harness, workflow_files):
    """Core supervises the whole process group, also after its root exited."""
    h = router_harness
    workflow, project = h.flow(wait=True)
    instance = h.create(workflow, project)
    run = h.start_run(instance, mode="live")["run_id"]
    h.until(lambda: (project / "started").exists())
    files = expanded(workflow_files(wait=True))
    helper = (
        "from pathlib import Path\nimport time\nPath('helping').touch()\n"
        "time.sleep(20)\nPath('effect').touch()\n"
    )
    files["archive.py"] = (
        "import subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', {helper!r}])\n" + files["archive.py"]
    )
    body = opt_in_body(instance, run, h.read(instance, run)["state_version"])
    endpoint = f"/api/v1/router/drafts/{draft(h, files)}/apply"
    assert h.http.post(endpoint, json=body).status_code == 202
    h.until(lambda: h.read(instance, run)["run_gate"])
    (project / "release").touch()
    h.until(lambda: (project / "helping").exists())
    accept = finished_apply(h, endpoint, body)["continuation"]["accept_request_id"]
    h.until(lambda: active_calls(h) == [accept])
    [root] = [
        row["pid"]
        for row in h.read(instance, run)["invocations"]
        if row["status"] == "active"
    ]

    def exited():
        try:
            os.kill(root, 0)
        except ProcessLookupError:
            return True

    h.until(exited)
    h.service.router_workers.request_shutdown(cancel=True)
    stopping = threading.Thread(target=h.service.stop)
    stopping.start()
    stopping.join(5)
    assert not stopping.is_alive()
    state = h.service.router_client.inspect_run("default", instance, run)
    assert controls(state, "cancel_run") and state["status"] == "cancelled"
    assert not (project / "effect").exists()


def test_slow_controller_is_not_mistaken_for_a_dead_one(foreign):
    h, project, instance, run, other = foreign
    client, workers = h.service.router_client, h.service.router_workers
    version = client.inspect_run("default", instance, run)["state_version"]
    freeze(h, instance, other)
    try:
        assert not client.queue_is_abandoned("default", instance, run)
        resume = h.request("resume_run", instance, run, version=version + 5)
        call = workers.submit("default", resume)
        assert call.done.wait(5) and call.receipt["status"] == "queued"
        assert not client.queue_is_abandoned("default", instance, run)
        workers.request_shutdown(cancel=True)
        h.service.stop()
    finally:
        other.send_signal(signal.SIGCONT)
    (project / "release").touch()
    assert other.wait(20) == 0
    final = client.inspect_run("default", instance, run)
    assert final["status"] == "succeeded"
    assert [row["status"] for row in final["controls"]] == ["refused"]


def test_returned_resume_of_an_unknown_run_blocks_nothing(foreign, monkeypatch):
    """Even when the instance is too large for the bounded receipt lookup."""
    from millrace_os.router_client import RouterUnavailable

    h, project, instance, _, other = foreign
    client, workers = h.service.router_client, h.service.router_workers

    def too_large(*args, **kwargs):
        raise RouterUnavailable("core_inspection_too_large", 409)

    monkeypatch.setattr(client, "_view", too_large)
    request = h.request("resume_run", instance, uuid4().hex, version=1)
    call = workers.submit("default", request)
    assert call.done.wait(5)
    waiting = threading.Thread(target=workers.wait_group, args=("default", instance))
    waiting.start()
    waiting.join(5)
    assert not waiting.is_alive()
    stopping = threading.Thread(target=h.service.stop)
    stopping.start()
    stopping.join(5)
    assert not stopping.is_alive()
    (project / "release").touch()
    assert other.wait(20) == 0


def test_returned_queued_resumes_keep_no_threads(foreign):
    h, _, instance, run, other = foreign
    client, workers = h.service.router_client, h.service.router_workers
    version = client.inspect_run("default", instance, run)["state_version"]
    freeze(h, instance, other)
    try:
        for _ in range(4):
            request = h.request("resume_run", instance, run, version=version)
            assert workers.submit("default", request).done.wait(5)
            h.until(lambda: not active_calls(h))
        names = [thread.name for thread in threading.enumerate()]
        assert not [name for name in names if name.startswith("millrace-os-observe")]
    finally:
        other.send_signal(signal.SIGCONT)


def test_refused_start_does_not_keep_an_earlier_queued_runs_id(
    router_harness, monkeypatch
):
    """The holding call first hears of a start that another call had queued."""
    from millrace_os.router_client import request_digest

    h = router_harness
    instance = h.create(*h.flow())
    request = h.request("start_run", instance, version=1)

    def refuse(home, body, on_started):
        on_started({"instance_id": instance, "run_id": "1" * 32})
        return {
            "request_id": body["request_id"],
            "request_digest": request_digest(body),
            "instance_id": instance,
            "run_id": None,
            "status": "refused",
        }

    monkeypatch.setattr(h.service.router_client, "execute_request", refuse)
    call = h.service.router_workers.submit("default", request)
    assert call.done.wait(5)
    assert call.receipt["status"] == "refused" and call.run_id is None


def test_later_start_does_not_name_a_refused_starts_run(router_harness, monkeypatch):
    """The refusal is observed first; the same holder then starts another run."""
    from millrace_os.router_client import request_digest

    h = router_harness
    instance = h.create(*h.flow())
    request = h.request("start_run", instance, version=1)
    refused = {
        "request_id": request["request_id"],
        "request_digest": request_digest(request),
        "instance_id": instance,
        "run_id": None,
        "status": "refused",
    }
    client, workers = h.service.router_client, h.service.router_workers
    observed, started, leave = (threading.Event() for _ in range(3))

    def refuse(home, body, on_started):
        assert observed.wait(5)
        on_started({"instance_id": instance, "run_id": "1" * 32})
        started.set()
        assert leave.wait(5)
        return refused

    monkeypatch.setattr(client, "receipt", lambda *args, **kwargs: refused)
    monkeypatch.setattr(client, "execute_request", refuse)
    call = workers.submit("default", request)
    h.until(lambda: call.receipt)
    observed.set()
    assert started.wait(5)
    assert call.run_id is None
    leave.set()
    assert call.done.wait(5) and call.run_id is None


@pytest.mark.parametrize("later", ["new_run", "resumed_run"])
def test_returning_holder_does_not_claim_another_services_run(
    router_harness, monkeypatch, later
):
    """Core releases the controller shortly before the holding call returns."""
    from millrace.router.store import Store

    h = router_harness
    workflow, project = h.flow(wait=True)
    slow_review(h)
    instance = h.create(workflow, project)
    client, workers = h.service.router_client, h.service.router_workers
    start = h.request(
        "start_run",
        instance,
        version=h.read(instance)["state_version"],
        payload={"edit_mode": "live"},
    )
    armed, released, leave = threading.Event(), threading.Event(), threading.Event()
    close = Store.close

    def slow_close(store):
        mine = threading.current_thread().name.endswith(start["request_id"])
        if mine and armed.is_set():
            released.set()
            assert leave.wait(20)
        return close(store)

    monkeypatch.setattr(Store, "close", slow_close)
    run = h.send(start)["run_id"]
    h.until(lambda: (project / "started").exists())
    armed.set()
    if later == "resumed_run":
        assert h.send(h.request("pause_run", instance, run))["status"] == "applied"
    else:
        (project / "reviewed").touch()
    (project / "release").touch()
    other = stopping = None
    try:
        assert released.wait(10)
        for name in ("release", "started", "reviewed"):
            (project / name).unlink(missing_ok=True)
        if later == "resumed_run":
            version = client.inspect_run("default", instance, run)["state_version"]
            request = h.request("resume_run", instance, run, version=version)
        else:
            version = client.inspect_instance("default", instance)["state_version"]
            request = {
                **start,
                "request_id": uuid4().hex,
                "expected_state_version": version,
            }
        (project / "reviewing").unlink(missing_ok=True)
        other = subprocess.Popen(
            [sys.executable, "-c", EXECUTE, str(h.home), json.dumps(request)]
        )
        busy = "reviewing" if later == "resumed_run" else "started"
        h.until(lambda: (project / busy).exists())
        [current] = [
            row["id"]
            for row in client.inspect_instance("default", instance)["runs"]
            if row["status"] == "running"
        ]
        assert (current == run) == (later == "resumed_run")
        workers.request_shutdown(cancel=True)
        stopping = threading.Thread(target=h.service.stop)
        stopping.start()
        time.sleep(0.5)
        state = client.inspect_run("default", instance, current)
        assert not controls(state, "cancel_run")
        assert state["inflight_invocations"]
    finally:
        leave.set()
        for name in ("release", "reviewed"):
            (project / name).touch()
        assert other is None or other.wait(20) == 0
    stopping.join(20)
    assert not stopping.is_alive()
    assert client.inspect_run("default", instance, current)["status"] == "succeeded"


def test_apply_keeps_admission_until_a_queued_accept_settles(hosted):
    """Another controller took the accept, so the accepting call returned early."""
    from millrace_os.router_client import RouterUnavailable

    h, project, instance, _, begin = hosted
    begin["accept_held"] = True
    run, endpoint, body = begin["accept"]()
    assert [r["status"] for r in accepts(h.read(instance, run))] == ["queued"]
    time.sleep(0.5)
    with pytest.raises(RouterUnavailable, match="publication_busy"):
        h.service.workflow_drafts.acquire("default", instance)
    begin["serve"].set()
    seen = finished_apply(h, endpoint, body)["continuation"]
    assert seen["accept_receipt"]["status"] == "applied", seen
    assert seen["status"] in {"accepted", "progress_observed"}
    h.service.workflow_drafts.acquire("default", instance)()
    (project / "first.finish").touch()
    h.settled(instance, run, "succeeded")


def test_wait_for_an_abandoned_accept_is_bounded(hosted, monkeypatch):
    from millrace_os import workflow_drafts

    monkeypatch.setattr(workflow_drafts, "CONTROLLER_WAIT", 0.5)
    h, project, instance, _, begin = hosted
    begin["accept_held"] = True
    run, endpoint, body = begin["accept"]()
    seen = finished_apply(h, endpoint, body)["continuation"]
    assert (seen["status"], seen["reason"]) == (
        "uncertain",
        "accept_receipt_unavailable",
    )
    assert seen["accept_receipt"]["status"] == "queued"
    h.service.workflow_drafts.acquire("default", instance)()
    begin["serve"].set()
    (project / "first.finish").touch()
    h.settled(instance, run, "succeeded")
    # Observing again reports what the other controller settled in the meantime.
    status = publication(h, instance, body)["continuation"]
    assert status["accept_receipt"]["status"] == "applied"


@pytest.mark.parametrize("advances", [True, False], ids=["completing", "stable"])
def test_marker_disagreement_is_refused_only_when_stable(
    router_harness, workflow_files, monkeypatch, advances
):
    h = router_harness
    workflow, project = h.flow(pause=True)
    instance = h.create(workflow, project)
    run = h.start_run(instance, mode="live")["run_id"]
    before = h.settled(instance, run, "paused")
    body = opt_in_body(instance, run, before["state_version"])
    body.pop("continue_after_apply")
    identity = draft(h, expanded(workflow_files(pause=True)))
    finished_apply(h, f"/api/v1/router/drafts/{identity}/apply", body)
    drafts = h.service.workflow_drafts
    folder = drafts._publication("default", instance)
    completed = json.loads((folder / "completed.json").read_text())
    earlier = {k: v for k, v in completed.items() if k != "status"}
    marker = folder / "in-progress.json"
    marker.write_text(json.dumps({**earlier, "receipts": earlier["receipts"][:1]}))
    marker.chmod(0o600)
    check = drafts._marker

    def advance(record, *args):
        check(record, *args)
        if advances and "status" not in record:
            marker.unlink()  # the Apply completes between the two marker reads

    monkeypatch.setattr(drafts, "_marker", advance)
    response = h.http.get(
        f"/api/v1/router/publications/{instance}",
        params={"home": "default", "request_id": body["request_id"]},
    )
    if advances:
        assert response.status_code == 200, response.text
        assert response.json()["in_progress"] is None
        assert response.json()["completed"]["status"] == "paused_pending"
    else:
        assert response.status_code == 409, response.text
        assert "publication_evidence_invalid" in response.text
    marker.unlink(missing_ok=True)
