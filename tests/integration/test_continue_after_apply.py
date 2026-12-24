"""Ownership, admission and status of execution continued by an opted-in Apply."""

import json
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


def accepts(state):
    return [r for r in state["controls"] if r["operation"] == "accept_revision"]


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
    seen = status.json()["completed"]["continuation"]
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
