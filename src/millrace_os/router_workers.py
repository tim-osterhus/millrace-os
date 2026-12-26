"""Bounded ownership of every public call that could acquire Core's controller."""

from __future__ import annotations

import copy
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from .contracts import Error, RouterCallObservation, RouterCallObservationV2
from .router_client import FIRST_POLL, MAX_POLL, RouterUnavailable, request_digest

__all__ = ["RouterWorkers"]

LOCAL_REQUEST = "millrace-os-local-request/v1"
STOPS = {"pause_run", "cancel_run", "pause_plane", "cancel_plane"}
FOREGROUND = {
    "start_run",
    "recover_run",
    "resume_run",
    "accept_revision",
    "retry_invocation",
    "resume_plane",
    "redirect_plane",
}
# Controls of an existing run that can let its work continue after a stop.
CONTINUES = FOREGROUND - {"start_run", "recover_run"}


_CACHED = object()


def now():
    return datetime.now(UTC).isoformat()


@dataclass
class OwnedCall:
    home: str
    request: dict
    digest: str
    group: tuple
    slot: str
    thread: threading.Thread | None = None
    watcher: threading.Thread | None = None
    done: threading.Event = field(default_factory=threading.Event)
    receipt: dict | None = None
    error: Error | None = None
    error_status: int = 503
    release_admission: object = None
    started: bool = False
    joined: bool = False
    result: object = None
    finished_at: float | None = None
    instance_id: str | None = None
    run_id: str | None = None
    # Shutdown stops the runs of calls that own work, never of pure observers.
    owns_run: bool = True


class RouterWorkers:
    """Own bounded non-daemon calls through receipt observation and final join.

    Core decides actual controller ownership. A short ingress call is therefore
    tracked exactly like a foreground call: either may become the holder.
    """

    def __init__(self, client, *, capacity=8, observation_timeout=0.15):
        self.client = client
        self.capacity = capacity
        self.observation_timeout = observation_timeout
        self.observation_ttl = 300.0
        self._lock = threading.RLock()
        self._calls = {}
        self._closing = False
        self._sealed = False
        self._closing_calls = {}
        self._cancel = threading.Event()
        self.admission_guard = None

    def _key(self, home, request_id):
        return str(self.client.state_home(home)), request_id

    def _retire(self):
        for key, call in list(self._calls.items()):
            if call.done.is_set() and all(
                t is None or not t.is_alive() for t in (call.thread, call.watcher)
            ):
                for thread in (call.thread, call.watcher):
                    if thread is not None and thread is not threading.current_thread():
                        thread.join()
                call.joined = True
                if (
                    call.finished_at is not None
                    and time.monotonic() - call.finished_at > self.observation_ttl
                ):
                    del self._calls[key]
        # Only joined observations may be evicted. Active slots never expire.
        completed = [k for k, c in self._calls.items() if c.joined]
        for key in completed[:-128]:
            del self._calls[key]

    def submit(
        self,
        home,
        request,
        *,
        operation=None,
        bypass_guard=False,
        owns_run=True,
        take_run=False,
    ):
        """Admit one call. `take_run` moves the run's ownership from the call that
        submits this one, so that only the new call answers for the run."""
        request = copy.deepcopy(request)
        digest = request_digest(request)
        request_id = request.get("request_id")
        if (
            not isinstance(request_id, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", request_id) is None
        ):
            raise RouterUnavailable("invalid_request", 422)
        for name in ("instance_id", "run_id"):
            value = request.get(name)
            if value is not None and (
                not isinstance(value, str)
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", value) is None
            ):
                raise RouterUnavailable("invalid_request", 422)
        if not isinstance(request.get("operation"), str):
            raise RouterUnavailable("invalid_request", 422)
        key = self._key(home, request_id)
        op = request.get("operation")
        slot = (
            "stop" if op in STOPS else "foreground" if op in FOREGROUND else "control"
        )
        instance_id = request.get("instance_id")
        group = (
            str(self.client.state_home(home)),
            instance_id or ("request:" + request_id),
        )
        with self._lock:
            self._retire()
            old = self._calls.get(key)
            if old is not None:
                if old.digest != digest:
                    raise RouterUnavailable("request_id_reused", 409)
                return old
            if self._sealed or (self._closing and slot != "stop"):
                raise RouterUnavailable("router_closing", 503)
            active = [c for c in self._calls.values() if not c.joined]
            groups = {c.group for c in active}
            # A settled stop that is still active hosts Core's controller, perhaps
            # for another run. It must not keep a later stop from reaching Core.
            if (group not in groups and len(groups) >= self.capacity) or any(
                c.group == group
                and c.slot == slot
                and not (slot == "stop" and self._settled(c))
                for c in active
            ):
                raise RouterUnavailable("router_busy", 429)
            release = None
            if (
                self.admission_guard is not None
                and not bypass_guard
                and slot != "stop"
                and op != "reconcile_invocation"
            ):
                release = self.admission_guard(home, instance_id)
            call = OwnedCall(
                home,
                request,
                digest,
                group,
                slot,
                release_admission=release,
                instance_id=instance_id,
                run_id=request.get("run_id"),
                owns_run=owns_run,
            )
            self._calls[key] = call
            if take_run:
                for parent in self._calls.values():
                    if parent.thread is threading.current_thread():
                        parent.owns_run = False
            call.thread = threading.Thread(
                target=self._run,
                args=(call, operation),
                name="millrace-os-call-" + request_id,
                daemon=False,
            )
            call.watcher = threading.Thread(
                target=self._watch,
                args=(call,),
                name="millrace-os-observe-" + request_id,
                daemon=False,
            )
            call.thread.start()
            call.watcher.start()
            return call

    @staticmethod
    def _settled(call):
        return (call.receipt or {}).get("status") in {"applied", "refused"}

    def _hosted_runs(self, call):
        """Runs that this active call may execute for Core besides its own request.

        The call that holds Core's controller also serves controls queued by other
        calls, so it can execute a run that none of the tracked calls names. An
        active call proves nothing alone: it may replay a request that another
        service settled, or be about to queue behind that service's controller.
        """
        if not call.instance_id or (
            call.request.get("format") != "millrace-router-request/v2"
            and not call.owns_run
        ):
            # A local call that owns no run only observes. It never enters Core.
            return []
        if not self.client.holds_controller(call.home, call.instance_id):
            return []
        runs = [
            (call.home, call.instance_id, run["id"])
            for run in self.client.inspect_instance(call.home, call.instance_id)["runs"]
            if run["status"] in {"ready", "running", "paused"}
        ]
        # A call that returned had already released the controller.
        return [] if call.done.is_set() else runs

    def own_run(self):
        """Claim the current call's run before its first effect.

        A call admitted with `owns_run=False` may turn out to re-observe work that
        another service owns. Until it claims the run, shutdown only joins it.
        """
        with self._lock:
            for call in self._calls.values():
                if call.thread is threading.current_thread():
                    call.owns_run = True

    def _release(self, call):
        with self._lock:
            release = call.release_admission
            call.release_admission = None
        if release is not None:
            release()

    def _accept_receipt(self, call, receipt):
        if (
            not isinstance(receipt, dict)
            or receipt.get("request_id") != call.request["request_id"]
        ):
            return
        if receipt.get("request_digest") != call.digest:
            # A previous same-ID body is never trusted as this call's receipt.
            return
        with self._lock:
            if (
                receipt.get("status") == "queued"
                and call.receipt is not None
                and call.receipt.get("status") in {"applied", "refused"}
            ):
                # The physical call can return its older queued snapshot later.
                return
            call.receipt = copy.deepcopy(receipt)
            call.instance_id = receipt.get("instance_id") or call.instance_id
            call.run_id = receipt.get("run_id") or call.run_id
            if call.request["operation"] == "start_run" and self._settled(call):
                # A holding call first hears of starts that others queued earlier.
                call.run_id = receipt.get("run_id")
        self._release(call)

    def _run(self, call, operation):
        try:
            call.started = True

            def started(receipt):
                # A holding call also reports starts that other calls queued. Its
                # own target must stay, or its receipt could never be found.
                if call.request["operation"] != "start_run" or call.run_id is not None:
                    return
                with self._lock:
                    if self._settled(call):
                        return  # its own receipt already named its run, or none
                    call.instance_id = receipt.get("instance_id") or call.instance_id
                    call.run_id = receipt.get("run_id") or call.run_id
                self._accept_receipt(call, receipt)

            result = (
                operation()
                if operation is not None
                else self.client.execute_request(
                    call.home, call.request, on_started=started
                )
            )
            call.result = result
            self._accept_receipt(call, result)
        except Exception as exc:
            code = (
                exc.code if isinstance(exc, RouterUnavailable) else "router_call_failed"
            )
            call.error_status = (
                exc.status if isinstance(exc, RouterUnavailable) else 503
            )
            call.error = Error(
                code=code,
                category="availability",
                summary=code.replace("_", " "),
                retryable=False,
                actionable=True,
                correlation=call.request["request_id"],
            )
        finally:
            self._release(call)
            call.finished_at = time.monotonic()
            call.done.set()

    def _watch(self, call):
        if call.request.get("format") != "millrace-router-request/v2":
            return
        delay = FIRST_POLL
        while not call.done.is_set() or (
            call.request["operation"] == "start_run"
            and call.receipt is not None
            and call.receipt.get("status") == "queued"
        ):
            with self._lock:
                if call.receipt is not None and call.receipt.get("status") in {
                    "applied",
                    "refused",
                }:
                    return
            try:
                receipt = self.client.receipt(
                    call.home,
                    call.request["request_id"],
                    instance_id=call.instance_id,
                    run_id=call.run_id,
                )
                if receipt is not None:
                    self._accept_receipt(call, receipt)
            except RouterUnavailable:
                pass
            if call.done.is_set():
                time.sleep(delay)
            else:
                call.done.wait(delay)
            delay = min(delay * 2, MAX_POLL)

    def _observation(self, call, *, version=1, receipt=_CACHED):
        phase = (
            ("call_failed" if call.error else "call_returned")
            if call.done.is_set()
            else ("call_active" if call.started else "admission_pending")
        )
        model = RouterCallObservationV2 if version == 2 else RouterCallObservation
        joined = {"holder_joined": call.joined} if version == 2 else {}
        return model(
            **joined,
            home=call.home,
            request_id=call.request["request_id"],
            request_digest=call.digest,
            instance_id=call.instance_id,
            run_id=call.run_id,
            source="os_owned_call",
            phase=phase,
            core_receipt=copy.deepcopy(
                call.receipt if receipt is _CACHED else receipt
            ),
            observed_at=now(),
        )

    def observe(
        self,
        home,
        request_id,
        *,
        instance_id=None,
        run_id=None,
        version=1,
        bounded=False,
    ):
        if bounded:
            return self._strict_observe(home, request_id, instance_id, run_id, version)
        with self._lock:
            self._retire()
            call = self._calls.get(self._key(home, request_id))
            if call is not None:
                if (instance_id is not None and instance_id != call.instance_id) or (
                    run_id is not None and run_id != call.run_id
                ):
                    raise RouterUnavailable("observation_target_mismatch", 409)
        if call is not None:
            # A short ingress call can return a queued receipt while another
            # controller later applies it. Observation is a fresh public read,
            # never another execute/replay or a continued ownership claim.
            if call.receipt is not None and call.receipt.get("status") == "queued":
                receipt = self.client.receipt(
                    home, request_id, instance_id=call.instance_id, run_id=call.run_id
                )
                if receipt is not None:
                    self._accept_receipt(call, receipt)
            with self._lock:
                if version == 2:
                    self._retire()
                return self._observation(call, version=version)
        receipt = self.client.receipt(
            home, request_id, instance_id=instance_id, run_id=run_id
        )
        if receipt is None:
            raise RouterUnavailable("observation_unavailable", 404)
        model = RouterCallObservationV2 if version == 2 else RouterCallObservation
        joined = {"holder_joined": None} if version == 2 else {}
        return model(
            **joined,
            home=home,
            request_id=request_id,
            request_digest=receipt.get("request_digest"),
            instance_id=receipt.get("instance_id"),
            run_id=receipt.get("run_id"),
            source="core_receipt",
            phase="receipt_observed",
            core_receipt=receipt,
            observed_at=now(),
        )

    def _strict_observe(self, home, request_id, instance_id, run_id, version):
        """Strict view observation: the budgeted Core lookup precedes any cache.

        Core's typed refusal propagates before an owned or retired observation is
        returned. Only the exact target's own receipt is reported; the owned call
        is never updated, released or refreshed here, and nothing falls back to
        the legacy full inspection.
        """
        receipt = self.client.receipt(
            home, request_id, instance_id=instance_id, run_id=run_id, bounded=True
        )
        with self._lock:
            self._retire()
            call = self._calls.get(self._key(home, request_id))
            if call is not None:
                # A Core receipt with this call's digest confirms an identity
                # the call has not learned yet, such as a queued Start's run.
                confirmed = (
                    receipt is not None and receipt.get("request_digest") == call.digest
                )
                if not (
                    call.instance_id == instance_id
                    or (call.instance_id is None and confirmed)
                ) or not (
                    run_id is None
                    or call.run_id == run_id
                    or (call.run_id is None and confirmed)
                ):
                    raise RouterUnavailable("observation_target_mismatch", 409)
                return self._observation(
                    call, version=version, receipt=receipt if confirmed else None
                )
        if receipt is None:
            raise RouterUnavailable("observation_unavailable", 404)
        model = RouterCallObservationV2 if version == 2 else RouterCallObservation
        joined = {"holder_joined": None} if version == 2 else {}
        return model(
            **joined,
            home=home,
            request_id=request_id,
            request_digest=receipt.get("request_digest"),
            instance_id=receipt.get("instance_id"),
            run_id=receipt.get("run_id"),
            source="core_receipt",
            phase="receipt_observed",
            core_receipt=receipt,
            observed_at=now(),
        )

    def call_observation(self, call, *, version=1):
        """Return the owned-call observation without starting another Core read."""
        with self._lock:
            if version == 2:
                self._retire()
            return self._observation(call, version=version)

    def local_call(self, home, request_id):
        """Snapshot one OS-local call (catalog, Apply, repair) under the lock.

        A call that is absent, retired (300 s after finishing, or beyond the
        latest 128 joined) or that carries a Core request is unknown:
        `local_call_unavailable`. There is no Core fallback, replay or join.
        """
        with self._lock:
            self._retire()
            call = self._calls.get(self._key(home, request_id))
            if call is None or call.request.get("format") != LOCAL_REQUEST:
                raise RouterUnavailable("local_call_unavailable", 404)
            phase = (
                ("call_failed" if call.error else "call_returned")
                if call.done.is_set()
                else ("call_active" if call.started else "admission_pending")
            )
            result = None
            if phase == "call_returned":
                result = (
                    call.result.model_dump()
                    if hasattr(call.result, "model_dump")
                    else call.result
                )
            return {
                "home": call.home,
                "request_id": call.request["request_id"],
                "request_digest": call.digest,
                "operation": call.request["operation"],
                "instance_id": call.instance_id,
                "run_id": call.run_id,
                "phase": phase,
                "holder_joined": call.joined,
                "error": call.error,
                "result": copy.deepcopy(result),
            }

    def wait_receipt(self, call, *, queued_timeout):
        """Wait for a settled Core receipt or a failed call, never for the run.

        A call that returned `queued` left its request to another controller. That
        receipt is read again until it settles or `queued_timeout` seconds pass,
        because a killed controller settles nothing until a later one enters.
        """
        while not call.done.is_set() and not self._settled(call):
            call.done.wait(0.01)
        delay, deadline = FIRST_POLL, time.monotonic() + queued_timeout
        while (call.receipt or {}).get("status") == "queued":
            if time.monotonic() >= deadline:
                return
            time.sleep(delay)
            delay = min(delay * 2, MAX_POLL)
            try:
                receipt = self.client.receipt(
                    call.home,
                    call.request["request_id"],
                    instance_id=call.instance_id,
                    run_id=call.run_id,
                )
            except RouterUnavailable:
                continue
            if receipt is not None:
                self._accept_receipt(call, receipt)

    def wait_observation(self, call):
        call.done.wait(self.observation_timeout)
        return self.observe(call.home, call.request["request_id"])

    def snapshot(self):
        with self._lock:
            self._retire()
            return [
                {
                    "observation": self._observation(c).model_dump(),
                    "joined": c.joined,
                    "slot": c.slot,
                    "worker_error": c.error.model_dump() if c.error else None,
                }
                for c in self._calls.values()
            ]

    def reopen(self):
        """Reopen only after the previous service lifetime has drained and joined."""
        with self._lock:
            self._retire()
            if any(not call.joined for call in self._calls.values()):
                raise RouterUnavailable("router_busy", 429)
            self._closing = self._sealed = False
            self._closing_calls.clear()
            self._cancel.clear()

    def request_shutdown(self, *, cancel=False):
        with self._lock:
            self._retire()
            self._closing = True
            # Keep references beyond physical return/join. A queued start can
            # acquire its generated run identity between two coordinator scans.
            self._closing_calls.update(
                {
                    key: call
                    for key, call in self._calls.items()
                    if not call.joined and call.slot != "stop"
                }
            )
            if cancel:
                self._cancel.set()

    @staticmethod
    def _names_owned_run(call):
        """Whether shutdown has to look at the run that this call names."""
        return (
            call.slot != "stop" and call.owns_run and call.instance_id and call.run_id
        )

    def drain(self):
        """Resolve queued starts, stop their runs, and seal final ingress atomically."""
        requested = {}
        recovered = {}  # target: commands whose dead controller a stop replaced
        read_failures = set()

        def read_unsettled(exc, target):
            code = (
                exc.code if isinstance(exc, RouterUnavailable) else "core_read_failed"
            )
            if code in {"core_unknown_run", "core_invalid_id"}:
                # No such target exists; this does not bypass physical-call joins.
                return False
            failure = (target, code)
            if failure not in read_failures:
                read_failures.add(failure)
                logging.getLogger(__name__).warning(
                    "Core run read unavailable during shutdown (%s); "
                    "awaiting readable state",
                    code,
                )
            return True

        def refresh(stop):
            # A short known-target stop returned and freed its physical ingress
            # slot. Keep its exact identity while observing the actual receipt;
            # a later cancel can still enter that slot. A stop that failed may
            # still have reached Core before it could return its receipt.
            if (stop.receipt or {}).get("status") == "queued" or (
                stop.receipt is None and stop.joined
            ):
                observed = self.client.receipt(
                    stop.home,
                    stop.request["request_id"],
                    instance_id=stop.instance_id,
                    run_id=stop.run_id,
                )
                if observed is not None:
                    self._accept_receipt(stop, observed)

        def send(target):
            home, instance_id, run_id, op = target
            request = {
                "format": "millrace-router-request/v2",
                "operation": op,
                "instance_id": instance_id,
                "run_id": run_id,
                "plane_id": None,
                "request_id": uuid.uuid4().hex,
                "expected_state_version": None,
                "payload": {},
            }
            try:
                requested[target] = self.submit(home, request, bypass_guard=True)
            except RouterUnavailable as exc:
                if exc.code != "router_busy":
                    raise

        while True:
            with self._lock:
                self._retire()
                active = [call for call in self._calls.values() if not call.joined]
                tracked = list(self._closing_calls.values())
                local = {
                    (call.home, call.request["request_id"]): call
                    for call in [*self._calls.values(), *tracked]
                }
            unsettled = False
            for target, stop in list(requested.items()):
                # Settle every stop that was sent, even if this service no longer
                # executes its run. The reads below are then newer than its receipt.
                try:
                    refresh(stop)
                    if (stop.receipt or {}).get("status") != "queued":
                        continue
                    unsettled = True
                    if stop.joined and self.client.queue_is_abandoned(*target[:3]):
                        # Its controller died. Core settles the whole queue once the
                        # same stop enters again under a new request ID.
                        send(target)
                except Exception as exc:
                    unsettled |= read_unsettled(exc, target)
            checked_targets = set()
            # Runs that a holding call may execute. Once it returns, another
            # service may resume them, so earlier evidence never carries over.
            hosted = {}
            for call in active:
                try:
                    hosted.update(dict.fromkeys(self._hosted_runs(call)))
                except Exception as exc:
                    unsettled |= read_unsettled(exc, (call.home, call.instance_id))
            owned = {}
            for call in tracked:
                if self._names_owned_run(call):
                    key = (call.home, call.instance_id, call.run_id)
                    owned.setdefault(key, []).append(call)
            for home, instance_id, run_id in dict.fromkeys([*owned, *hosted]):
                op = "cancel_run" if self._cancel.is_set() else "pause_run"
                target = (home, instance_id, run_id, op)
                checked_targets.add(target)
                try:
                    run = self.client.inspect_run(home, instance_id, run_id)
                except Exception as exc:
                    unsettled |= read_unsettled(exc, target)
                    continue
                if run["status"] in {"succeeded", "failed", "cancelled"} and run.get(
                    "quiescent"
                ):
                    continue
                # Core lists controls in the order in which it applies them.
                order = {}  # request ID: position, for applied and refused controls
                own_stop = continued = -1
                own_continuation, undecided = True, False
                states = {}
                # The holder supervises every process that a command started, also
                # after the command itself exited.
                try:
                    here = self.client.holds_controller(home, instance_id)
                except Exception as exc:
                    unsettled |= read_unsettled(exc, target)
                    continue
                # It starts a ready run at once; a paused one only finishes commands.
                executing = here and (
                    run["status"] != "paused" or bool(run.get("inflight_invocations"))
                )
                for position, row in enumerate(run.get("controls", [])):
                    request_id = row["request_id"]
                    call = local.get((home, request_id))
                    own = call is not None and row.get("request_digest") == call.digest
                    if (
                        own
                        and not here
                        and row["status"] == "applied"
                        and row["operation"] in CONTINUES
                    ):
                        # Which controller applied it? No call here holds one now,
                        # so this call is returning: with `queued` if it left the
                        # request to another service's controller.
                        if not call.done.is_set():
                            undecided = True
                        elif (
                            isinstance(call.result, dict)
                            and call.result.get("status") == "queued"
                        ):
                            own = False
                    if own:
                        states[request_id] = row["status"]
                    if row["status"] == "queued":
                        continue
                    order[request_id] = position
                    if row["status"] != "applied":
                        continue
                    if row["operation"] in {"pause_run", "cancel_run"} and own:
                        own_stop = position
                    elif row["operation"] in CONTINUES:
                        continued, own_continuation = position, own
                if undecided:
                    unsettled = True
                    continue
                if continued > own_stop and not own_continuation and not executing:
                    # Another service continued the run after this service's last
                    # stop. Unless a call here executes it, a signal here must not
                    # stop that work.
                    continue
                # A continuation makes the run this service's work only once Core
                # applies it. Refused, it may name a foreign run. One that
                # returned while queued is left to the controller that took it.
                claims = set()
                for call in owned.get((home, instance_id, run_id), []):
                    other = call.request["operation"] not in CONTINUES
                    status = states.get(call.request["request_id"])
                    claims.add("applied" if other and status is None else status)
                if "applied" not in claims and not (
                    executing and (home, instance_id, run_id) in hosted
                ):
                    continue
                stop = requested.get(target)
                if stop is not None and (
                    order.get(stop.request["request_id"], continued) < continued
                ):
                    stop = None  # work that this service admitted continued the run
                if stop is not None and (
                    (stop.receipt or {}).get("retryable") is True
                    or (stop.receipt is None and stop.joined)
                ):
                    # A closing controller refused this stop for good, or the stop
                    # failed before Core recorded it. The run may still continue, so
                    # send the stop again under a new request ID.
                    if (
                        stop.finished_at is None
                        or time.monotonic() - stop.finished_at < MAX_POLL
                    ):
                        unsettled = True
                        continue
                    stop = None
                if stop is None:
                    send(target)
                    unsettled = True
                    continue
                if stop.receipt is None or stop.receipt.get("status") == "queued":
                    unsettled = True
                elif run.get("inflight_invocations"):
                    unsettled = True
                    inflight = run["inflight_invocations"]
                    try:
                        if (
                            stop.joined
                            and not here
                            and recovered.get(target) != inflight
                            and self.client.controller_is_gone(
                                home, instance_id, run_id, run["state_version"]
                            )
                        ):
                            # Its controller died after it applied this stop. The
                            # next one records the interrupted command as uncertain.
                            send(target)
                            if requested[target] is not stop:
                                recovered[target] = inflight
                    except Exception as exc:
                        read_unsettled(exc, target)  # the next pass tries again
                elif not run.get("quiescent"):
                    # Retained uncertain writers are Core truth, not live OS
                    # workers to invent or kill. They remain visible on restart.
                    unsettled |= any(
                        i.get("writer_state") == "running"
                        for i in run.get("invocations", [])
                    )
            with self._lock:
                self._retire()
                current_targets = {
                    (
                        c.home,
                        c.instance_id,
                        c.run_id,
                        "cancel_run" if self._cancel.is_set() else "pause_run",
                    )
                    for c in self._closing_calls.values()
                    if self._names_owned_run(c)
                }
                if (
                    not unsettled
                    and not active  # a joined call's last effect was read above
                    and current_targets <= checked_targets
                    and not any(not c.joined for c in self._calls.values())
                ):
                    # Receipt ID updates, target coverage, final empty-check,
                    # and ingress sealing share this same lock. A run learned
                    # after the scan must receive another coordinator pass.
                    # A later stop either entered before this seal and is joined,
                    # or refuses before creating any potential holder.
                    self._sealed = True
                    return
            if active:
                if active[0].done.is_set():
                    for thread in (active[0].thread, active[0].watcher):
                        if thread is not None:
                            thread.join(timeout=0.02)
                else:
                    active[0].done.wait(0.02)
            else:
                time.sleep(0.02)

    def wait_group(self, home, instance_id, *, exclude=None, exclude_thread=None):
        """Wait for final public-call return after Core's quiescence assertion."""
        while True:
            with self._lock:
                calls = [
                    c
                    for c in self._calls.values()
                    if c.home == home
                    and c.instance_id == instance_id
                    and c is not exclude
                    and c.thread is not exclude_thread
                    and not c.joined
                ]
            if not calls:
                return
            for call in calls:
                call.done.wait()
                for thread in (call.thread, call.watcher):
                    if thread is not None and thread is not threading.current_thread():
                        thread.join()
                with self._lock:
                    call.joined = True
