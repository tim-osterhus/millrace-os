"""OS draft files and a cooperating-client publication guard, never graph semantics."""

from __future__ import annotations

import base64
import binascii
import fcntl
import hashlib
import json
import os
import re
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from .contracts import DraftApplyInput, DraftFile, DraftRead, strict_json
from .paths import ensure_directory, open_new_file, validate_file_target
from .router_client import FIRST_POLL, MAX_POLL, RouterUnavailable, request_digest

__all__ = ["WorkflowDrafts"]

TERMINAL = {"succeeded", "cancelled", "failed"}
# Publication marker keys (repair's admitted set) and the shapes each file takes.
MARKER = frozenset(
    {
        "format",
        "home",
        "instance_id",
        "run_id",
        "base_state_version",
        "draft_id",
        "frozen_token",
        "files_sha256",
        "request_id",
        "receipts",
        "candidate_id",
        "run_state_version",
        "pause_request",
        "submit_request",
    }
)
IN_PROGRESS = (MARKER, MARKER | {"terminal_candidate_id"})
COMPLETED = (
    MARKER | {"status"},
    MARKER | {"status", "terminal_candidate_id", "terminal_evidence"},
)
FILE_READ_LIMIT = 1048576  # base64 characters of one draft-file read
FILE_READ_BYTES = 3 * (FILE_READ_LIMIT // 4)  # the raw bytes that encode within it
APPLY_FORMAT = "millrace-os-apply-intent/v1"
PROGRESS_WAIT = 1.0  # seconds a short continued run may take to settle in the report
CONTROLLER_WAIT = 30.0  # seconds another service's paused controller may take to exit
CONTROL_ATTEMPTS = 3  # distinct requests when a closing controller refuses one


def _name(raw):
    if not isinstance(raw, str) or not raw or "\\" in raw or "\x00" in raw:
        raise RouterUnavailable("invalid_draft_path", 422)
    path = PurePosixPath(raw)
    if (
        not path.parts
        or path.is_absolute()
        or str(path) != raw
        or any(p in {".", ".."} for p in path.parts)
        or any(p.casefold() == ".millrace-router-owner" for p in path.parts)
    ):
        raise RouterUnavailable("invalid_draft_path", 422)
    return raw


def _aliases(names):
    seen = {}
    files = set(names)
    for name in names:
        parts = PurePosixPath(name).parts
        for count in range(1, len(parts) + 1):
            prefix = "/".join(parts[:count])
            folded = prefix.casefold()
            if folded in seen and seen[folded] != prefix:
                raise RouterUnavailable("duplicate_draft_path", 422)
            if count < len(parts) and prefix in files:
                raise RouterUnavailable("invalid_draft_path", 422)
            seen[folded] = prefix


def _decode(files):
    result = {}
    aliases = set()
    for entry in files:
        name = _name(entry.path if isinstance(entry, DraftFile) else entry["path"])
        if name.casefold() in aliases:
            raise RouterUnavailable("duplicate_draft_path", 422)
        aliases.add(name.casefold())
        try:
            content = (
                entry.content_base64
                if isinstance(entry, DraftFile)
                else entry["content_base64"]
            )
            result[name] = base64.b64decode(content, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise RouterUnavailable("invalid_draft_encoding", 422) from exc
    _aliases(result)
    return result


def _hash(files):
    encoded = {
        name: base64.b64encode(raw).decode() for name, raw in sorted(files.items())
    }
    return hashlib.sha256(
        json.dumps(encoded, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _write(path, raw):
    """Replace one safe regular file; tests may interrupt this publication seam."""
    ensure_directory(path.parent)
    target, _ = validate_file_target(path, owner_only=False)
    temporary = target.with_name(".os-publish-" + uuid.uuid4().hex)
    fd, temporary = open_new_file(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        # Check the destination again immediately before replacing it.
        validate_file_target(target, owner_only=False)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _read_at_most(path, limit):
    """Read no more than `limit` bytes of one already validated file."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        raw = bytearray()
        while len(raw) < limit and (chunk := os.read(fd, limit - len(raw))):
            raw.extend(chunk)
        return bytes(raw)
    finally:
        os.close(fd)


def _json(path, value):
    _write(path, _json_bytes(value))


def _json_bytes(value):
    return (
        json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n"
    ).encode()


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _receipt_matches(receipt, request):
    return isinstance(receipt, dict) and (
        receipt.get("request_digest") == request_digest(request)
        and all(
            key in receipt and receipt[key] == request[key]
            for key in ("request_id", "operation", "instance_id", "run_id", "plane_id")
        )
    )


def _public_record(record):
    return (
        {key: value for key, value in record.items() if key != "frozen_token"}
        if record is not None
        else None
    )


class WorkflowDrafts:
    """Keep mutable authoring separate from immutable in-progress publication."""

    def __init__(self, state_dir, client, workers):
        self.root = Path(state_dir) / "drafts"
        self.client = client
        self.workers = workers
        self._lock = threading.RLock()

    def _folder(self, draft_id):
        if (
            not isinstance(draft_id, str)
            or len(draft_id) != 32
            or any(c not in "0123456789abcdef" for c in draft_id)
        ):
            raise RouterUnavailable("draft_not_found", 404)
        return self.root / draft_id

    def _metadata(self, home, draft_id):
        self.client.state_home(home)
        path = self._folder(draft_id) / "draft.json"
        target, exists = validate_file_target(path)
        if not exists:
            raise RouterUnavailable("draft_not_found", 404)
        try:
            value = json.loads(target.read_bytes())
            if value != {"draft_id": draft_id, "home": home}:
                raise ValueError
            return value
        except (ValueError, TypeError) as exc:
            raise RouterUnavailable("draft_evidence_invalid", 409) from exc

    def _files(self, root):
        files = {}
        if not root.exists():
            return files
        # Every component is checked by existing owner/path helpers; never follow
        # a directory symlink encountered during enumeration.
        ensure_directory(root)
        for parent, dirs, names in os.walk(root, followlinks=False):
            for name in dirs:
                ensure_directory(Path(parent) / name)
            for name in names:
                path = Path(parent) / name
                validate_file_target(path)
                rel = _name(path.relative_to(root).as_posix())
                if rel.casefold() in {key.casefold() for key in files}:
                    raise RouterUnavailable("duplicate_draft_path", 422)
                files[rel] = path.read_bytes()
        return files

    def create(self, home, files):
        self.client.state_home(home)
        contents = _decode(files)
        draft_id = uuid.uuid4().hex
        folder = self._folder(draft_id)
        with self._lock:
            ensure_directory(folder / "files")
            _json(folder / "draft.json", {"draft_id": draft_id, "home": home})
            for name, raw in contents.items():
                _write(folder / "files" / name, raw)
        return self.read(home, draft_id)

    def read(self, home, draft_id):
        with self._lock:
            self._metadata(home, draft_id)
            files = self._files(self._folder(draft_id) / "files")
        return DraftRead(
            home=home,
            draft_id=draft_id,
            files=[
                DraftFile(path=n, content_base64=base64.b64encode(v).decode())
                for n, v in sorted(files.items())
            ],
            sha256=_hash(files),
        )

    def put(self, home, draft_id, files, *, replace=False):
        contents = _decode(files)
        with self._lock:
            self._metadata(home, draft_id)
            root = self._folder(draft_id) / "files"
            current = self._files(root)
            existing = {name.casefold(): name for name in current}
            if any(
                name.casefold() in existing and existing[name.casefold()] != name
                for name in contents
            ):
                raise RouterUnavailable("duplicate_draft_path", 422)
            _aliases(current.keys() | contents.keys())
            for name, raw in contents.items():
                _write(root / name, raw)
            if replace:
                for name in current.keys() - contents.keys():
                    target, _ = validate_file_target(root / name)
                    target.unlink()
        return self.read(home, draft_id)

    def manifest(self, home, draft_id, *, limit=50, cursor=None):
        """A page of file digests. The cursor binds the whole-draft digest."""
        with self._lock:
            self._metadata(home, draft_id)
            files = self._files(self._folder(draft_id) / "files")
        digest = _hash(files)
        names = sorted(files)
        prefix = "d" + digest[:40] + "_"
        offset = 0
        if cursor is not None:
            match = re.fullmatch(r"d([0-9a-f]{40})_([1-9][0-9]*)", cursor)
            if match is None:
                raise RouterUnavailable("invalid_request", 422)
            if match.group(1) != digest[:40]:
                raise RouterUnavailable("draft_changed", 409)
            offset = int(match.group(2))
            if offset >= len(names):
                raise RouterUnavailable("invalid_request", 422)
        end = offset + limit
        return {
            "home": home,
            "draft_id": draft_id,
            "sha256": digest,
            "items": [
                {
                    "path": name,
                    "sha256": hashlib.sha256(files[name]).hexdigest(),
                    "size": len(files[name]),
                }
                for name in names[offset:end]
            ],
            "next_cursor": prefix + str(end) if end < len(names) else None,
        }

    def read_file(self, home, draft_id, path):
        """One draft file under the existing path and owner guards; nothing runs."""
        name = _name(path)
        with self._lock:
            self._metadata(home, draft_id)
            target, exists = validate_file_target(
                self._folder(draft_id) / "files" / name
            )
            if not exists:
                raise RouterUnavailable("draft_file_not_found", 404)
            if 4 * ((target.stat().st_size + 2) // 3) > FILE_READ_LIMIT:
                raise RouterUnavailable("draft_file_too_large", 409)  # early
            # The bytes actually read stay bounded even if the file grew.
            raw = _read_at_most(target, FILE_READ_BYTES + 1)
        content = base64.b64encode(raw).decode()
        if len(content) > FILE_READ_LIMIT:
            raise RouterUnavailable("draft_file_too_large", 409)
        return {
            "home": home,
            "draft_id": draft_id,
            "path": name,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size": len(raw),
            "content_base64": content,
        }

    def workflow_file(self, home, draft_id):
        self._metadata(home, draft_id)
        path = self._folder(draft_id) / "files" / "workflow.json"
        _, exists = validate_file_target(path)
        if not exists:
            raise RouterUnavailable("draft_workflow_missing", 409)
        return path

    def validate(self, home, draft_id, instance_id, run_id=None):
        return self.client.validate_revision(
            home,
            instance_id,
            run_id=run_id,
            workflow_file=self.workflow_file(home, draft_id),
        )

    def _publication(self, home, instance_id):
        if (
            not isinstance(instance_id, str)
            or len(instance_id) != 32
            or any(c not in "0123456789abcdef" for c in instance_id)
        ):
            raise RouterUnavailable("invalid_instance_id", 422)
        return self.client.state_home(home) / "os-client" / "publications" / instance_id

    def acquire(self, home, instance_id, *, repair=False):
        if instance_id is None:
            return lambda: None
        folder = self._publication(home, instance_id)
        ensure_directory(folder)
        target, _ = validate_file_target(folder / ".lock")
        fd = os.open(
            target, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            marker, exists = validate_file_target(folder / "in-progress.json")
            if exists and not repair:
                raise RouterUnavailable("publication_incomplete", 409)
        except BlockingIOError as exc:
            os.close(fd)
            raise RouterUnavailable("publication_busy", 429) from exc
        except BaseException:
            os.close(fd)
            raise
        released = False

        def release():
            nonlocal released
            if not released:
                released = True
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

        return release

    def _request(self, operation, instance_id, run_id, request_id, version=None):
        return {
            "format": "millrace-router-request/v2",
            "operation": operation,
            "instance_id": instance_id,
            "run_id": run_id,
            "plane_id": None,
            "request_id": request_id,
            "expected_state_version": version,
            "payload": {},
        }

    def _exact_receipt(self, home, request):
        result = self.client.receipt(
            home,
            request["request_id"],
            instance_id=request["instance_id"],
            run_id=request["run_id"],
        )
        if result is None:
            # Repair is an explicit intent to complete this recorded operation.
            # A known queued receipt is observed rather than replayed.
            result = self.client.execute_request(home, request)
        delay, deadline = FIRST_POLL, time.monotonic() + CONTROLLER_WAIT
        while True:
            if not _receipt_matches(result, request):
                raise RouterUnavailable("publication_receipt_mismatch", 409)
            if result.get("status") != "queued":
                return result
            if self.client.queue_is_abandoned(
                home, request["instance_id"], request["run_id"]
            ):
                # Its controller died. The same request enters again as the holder,
                # and Core settles the queue in its recorded order.
                result = self.client.execute_request(home, request)
                continue
            if time.monotonic() >= deadline:
                # The marker keeps this exact request for a later repair.
                raise RouterUnavailable("publication_controller_busy", 409)
            time.sleep(delay)
            delay = min(delay * 2, MAX_POLL)
            observed = self.client.receipt(
                home,
                request["request_id"],
                instance_id=request["instance_id"],
                run_id=request["run_id"],
            )
            if observed is not None:
                result = observed

    @staticmethod
    def _refused(record, operation):
        """Controls that Core settled as refused, so their effect never happened."""
        return [
            receipt
            for receipt in record["receipts"]
            if receipt.get("operation") == operation
            and receipt.get("status") == "refused"
        ]

    def _admit(self, record, field, operation, version=None, *, repair=False):
        """Settle one control, replacing a request that Core definitively refused.

        Core never replays a settled request ID. Its closing controller refuses new
        work for good, marked `retryable`, so the same step needs a new ID. Repair
        has just revalidated the step and may also replace one earlier refusal.
        """
        for attempt in range(CONTROL_ATTEMPTS):
            try:
                self._control(record, field, operation, version)
                return
            except RouterUnavailable as exc:
                refused = self._refused(record, operation)
                if (
                    exc.code != "publication_core_refused"
                    or attempt + 1 == CONTROL_ATTEMPTS
                    or not refused
                    or refused[-1]["request_id"] != record[field]["request_id"]
                    or not (
                        refused[-1].get("retryable") is True
                        or (repair and attempt == 0)
                    )
                ):
                    raise
            if version is None:
                time.sleep(MAX_POLL)  # a stop may address a run that still executes
            else:
                current = self._cleared(
                    record["home"], record["instance_id"], record["run_id"]
                )
                if current["state_version"] != version or current["status"] in TERMINAL:
                    raise RouterUnavailable("stale_state_version", 409)
            record[field] = None

    def _control(self, record, field, operation, version=None):
        folder = self._publication(record["home"], record["instance_id"])
        request = record[field]
        if request is None:
            request = self._request(
                operation,
                record["instance_id"],
                record["run_id"],
                record["request_id"]
                if operation == "submit_revision"
                and not self._refused(record, operation)
                else uuid.uuid4().hex,
                version,
            )
            record[field] = request
            # The exact body survives a crash before, during, or after dispatch.
            _json(folder / "in-progress.json", record)
        receipt = self._exact_receipt(record["home"], request)
        previous = next(
            (r for r in record["receipts"] if r["request_id"] == request["request_id"]),
            None,
        )
        if previous is None:
            record["receipts"].append(receipt)
        elif previous != receipt:
            raise RouterUnavailable("publication_receipt_mismatch", 409)
        _json(folder / "in-progress.json", record)
        if receipt.get("status") != "applied":
            raise RouterUnavailable("publication_core_refused", 409)
        return receipt

    def _quiescent(self, home, instance_id, run_id):
        delay = FIRST_POLL
        while True:
            run = self.client.inspect_run(home, instance_id, run_id)
            if (
                run.get("quiescent")
                and not run.get("inflight_invocations")
                and all(
                    i.get("writer_state") == "stopped"
                    for i in run.get("invocations", [])
                )
            ):
                break
            # Unknown/effective live writers require explicit reconciliation.
            if not run.get("inflight_invocations"):
                raise RouterUnavailable("publication_writer_unresolved", 409)
            if delay >= MAX_POLL and self.client.controller_is_gone(
                home, instance_id, run_id, run["state_version"]
            ):
                # The controller died, so Core never records how its command ends.
                raise RouterUnavailable("publication_writer_unresolved", 409)
            time.sleep(delay)
            delay = min(delay * 2, MAX_POLL)
        self.workers.wait_group(
            home, instance_id, exclude_thread=threading.current_thread()
        )
        return self._cleared(home, instance_id, run_id)

    def _cleared(self, home, instance_id, run_id):
        """Wait until no service's controller remains, then read the settled run.

        `wait_group` joins only this service's calls. Core can already report a
        quiescent run while another service's controller is still closing, and that
        controller refuses every later submit.
        """
        delay, deadline = FIRST_POLL, time.monotonic() + CONTROLLER_WAIT
        while True:
            run = self.client.inspect_run(home, instance_id, run_id)
            if self.client.controller_is_clear(
                home, instance_id, run_id, run["state_version"]
            ):
                return run
            if time.monotonic() >= deadline:
                raise RouterUnavailable("publication_controller_busy", 409)
            time.sleep(delay)
            delay = min(delay * 2, MAX_POLL)

    def _intent_path(self, home, request_id):
        self._folder(request_id)
        return (
            self.client.state_home(home)
            / "os-client"
            / "apply-requests"
            / (request_id + ".json")
        )

    def _check_apply_target(self, record, intent):
        if any(
            record[key] != intent[key]
            for key in intent
            if key not in {"continue_after_apply", "state_home"}
        ):
            raise RouterUnavailable("request_id_reused", 409)

    def _read_apply(self, home, request_id):
        try:
            path, exists = validate_file_target(self._intent_path(home, request_id))
            if not exists:
                return None
            saved = strict_json(path.read_bytes())
            intent = saved["intent"]
            body = {
                key: value
                for key, value in intent.items()
                if key not in {"draft_id", "state_home"}
            }
            if (
                set(saved)
                != {"format", "intent", "staged", "accept", "reason", "sha256"}
                or saved["format"] != APPLY_FORMAT
                or saved["sha256"]
                != request_digest(
                    {key: value for key, value in saved.items() if key != "sha256"}
                )
                or DraftApplyInput.model_validate(body).model_dump() != body
                or intent["request_id"] != request_id
                or intent["state_home"] != str(self.client.state_home(home).resolve())
                or not isinstance(saved["reason"], str)
                or not saved["reason"]
            ):
                raise ValueError
            self._folder(intent["draft_id"])
            staged = saved["staged"]
            if staged is not None:
                self._completed_marker(staged, intent["home"], intent["instance_id"])
                self._check_apply_target(staged, intent)
            request = saved["accept"]
            if request is not None:
                if not intent["continue_after_apply"] or staged is None:
                    raise ValueError
                self._folder(request["request_id"])
                submit = staged["submit_request"]
                receipt = staged["receipts"][-1]
                if (
                    not _receipt_matches(receipt, submit)
                    or request
                    != self._accept_request(
                        staged, request["request_id"], receipt["state_version"]
                    )
                    or request["request_id"]
                    in {submit["request_id"], staged["pause_request"]["request_id"]}
                ):
                    raise ValueError
            return saved
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            RouterUnavailable,
        ) as exc:
            raise RouterUnavailable("publication_evidence_invalid", 409) from exc

    def _save_apply(self, saved, *, create=False):
        intent = saved["intent"]
        path = self._intent_path(intent["home"], intent["request_id"])
        saved.pop("sha256", None)
        saved["sha256"] = request_digest(saved)
        if not create:
            _json(path, saved)
            _sync_directory(path.parent)
            return

        ensure_directory(path.parent)
        temporary = path.with_name(".claim-" + uuid.uuid4().hex)
        try:
            _write(temporary, _json_bytes(saved))
            # Publish the full intent atomically without replacing another claim.
            validate_file_target(path)
            os.link(temporary, path, follow_symlinks=False)
            for directory in (
                path.parent,
                path.parent.parent,
                path.parent.parent.parent,
            ):
                _sync_directory(directory)
        except FileExistsError as exc:
            raise RouterUnavailable("request_id_reused", 409) from exc
        finally:
            temporary.unlink(missing_ok=True)

    def _checked_run(self, home, instance_id, run_id):
        run = self.client.inspect_run(home, instance_id, run_id)
        if (run.get("instance_id"), run.get("id")) != (instance_id, run_id):
            raise RouterUnavailable("observation_target_mismatch", 409)
        return run

    def _reobserve_apply(self, intent, saved):
        if saved["intent"] != intent:
            raise RouterUnavailable("request_id_reused", 409)
        if intent["continue_after_apply"]:
            return self._merged(intent, *self._observe_settled(saved)[2:])
        if saved["staged"] is not None:
            return saved["staged"]
        raise RouterUnavailable("publication_incomplete", 409)

    def apply(
        self,
        home,
        draft_id,
        instance_id,
        run_id,
        base_state_version,
        request_id,
        *,
        continue_after_apply=False,
    ):
        intent = {
            "home": home,
            "state_home": str(self.client.state_home(home).resolve()),
            "draft_id": draft_id,
            "instance_id": instance_id,
            "run_id": run_id,
            "base_state_version": base_state_version,
            "request_id": request_id,
            "continue_after_apply": continue_after_apply,
        }
        self._publication(home, instance_id)
        saved = self._read_apply(home, request_id)
        if saved is not None:
            return self._reobserve_apply(intent, saved)
        release = self.acquire(home, instance_id)
        try:
            saved = self._read_apply(home, request_id)
            if saved is not None:
                return self._reobserve_apply(intent, saved)
            _, prior = self._publication_records(home, instance_id, request_id)
            if prior is not None:
                self._check_apply_target(prior, intent)
                if continue_after_apply:
                    raise RouterUnavailable("request_id_reused", 409)
                return prior
            before = self._checked_run(home, instance_id, run_id)
            if any(r["request_id"] == request_id for r in before["controls"]) or (
                self.client.receipt(home, request_id, instance_id=instance_id)
                is not None
            ):
                raise RouterUnavailable("request_id_reused", 409)
            if before["state_version"] != base_state_version:
                raise RouterUnavailable("stale_state_version", 409)
            if before["status"] in TERMINAL:
                raise RouterUnavailable("publication_terminal_run", 409)
            reason = self._preflight(before) if continue_after_apply else None
            if (
                continue_after_apply
                and reason != "guarded_accept_unavailable"
                and (
                    self.client.receipt(
                        home, request_id, instance_id=instance_id, bounded=True
                    )
                    is not None
                )
            ):
                raise RouterUnavailable("request_id_reused", 409)
            with self._lock:
                self._metadata(home, draft_id)
            saved = {
                "format": APPLY_FORMAT,
                "intent": intent,
                "staged": None,
                "accept": None,
                "reason": reason or "publication_incomplete",
            }
            self._save_apply(saved, create=True)
            if reason is not None:
                return self._observe_apply(saved)
            # From here this call changes the run, so shutdown must stop it.
            self.workers.own_run()
            completed, call, failure = self._stage_apply(saved, before)
        finally:
            release()
        if completed is not None:
            return completed
        # Exact acceptance is settled, so publication admission is already open.
        # The continued execution keeps its own foreground owner.
        if call is not None:
            call.done.wait(PROGRESS_WAIT)
        return self._observe_apply(saved, failure=failure)

    def _stage_apply(self, saved, before):
        """Publish, then return (ordinary result, accept call, opt-in failure)."""
        intent = saved["intent"]
        home, instance_id, run_id, draft_id, request_id = (
            intent[key]
            for key in ("home", "instance_id", "run_id", "draft_id", "request_id")
        )
        opt_in = intent["continue_after_apply"]
        try:
            with self._lock:
                files = self._files(self._folder(draft_id) / "files")
                token = uuid.uuid4().hex
                frozen = self._folder(draft_id) / "frozen" / token
                ensure_directory(frozen)
                for name, raw in files.items():
                    _write(frozen / name, raw)
            record = {
                "format": "millrace-os-publication/v1",
                "home": home,
                "instance_id": instance_id,
                "run_id": run_id,
                "base_state_version": intent["base_state_version"],
                "draft_id": draft_id,
                "frozen_token": token,
                "files_sha256": _hash(files),
                "request_id": request_id,
                "receipts": [],
                "candidate_id": None,
                "run_state_version": None,
                "pause_request": None,
                "submit_request": None,
            }
            folder = self._publication(home, instance_id)
            _json(folder / "in-progress.json", record)
            completed = self._publish(record, saved, opt_in=opt_in)
            if not opt_in:
                return completed, None, None
            return None, self._continue_apply(saved, before), None
        except (RouterUnavailable, OSError) as exc:
            if not opt_in:
                raise
            reason = (
                exc.code if isinstance(exc, RouterUnavailable) else "publication_io"
            )
            if saved["accept"] is None:
                # Best effort: the original reason should outlive this service.
                saved["reason"] = reason
                try:
                    self._save_apply(saved)
                except (RouterUnavailable, OSError):
                    pass
            return None, None, reason

    def _publish(self, record, saved=None, *, opt_in=False, repair=False):
        home, instance_id, run_id = (
            record["home"],
            record["instance_id"],
            record["run_id"],
        )
        folder = self._publication(home, instance_id)
        frozen = self._folder(record["draft_id"]) / "frozen" / record["frozen_token"]
        files = self._files(frozen)
        if _hash(files) != record["files_sha256"] or "workflow.json" not in files:
            raise RouterUnavailable("publication_evidence_invalid", 409)
        run = self.client.inspect_run(home, instance_id, run_id)
        terminal = run["status"] in TERMINAL
        if terminal and record["submit_request"] is not None:
            # Cancellation can follow a submit whose local completion write
            # failed. Preserve that actual receipt, without submitting anything
            # to a terminal run when no admission ever occurred.
            request = record["submit_request"]
            receipt = self.client.receipt(
                home, request["request_id"], instance_id=instance_id, run_id=run_id
            )
            if receipt is not None:
                receipt = self._exact_receipt(home, request)
                if not any(
                    r["request_id"] == request["request_id"] for r in record["receipts"]
                ):
                    record["receipts"].append(receipt)
                    _json(folder / "in-progress.json", record)
        if not terminal:
            self._admit(record, "pause_request", "pause_run", repair=repair)
            run = self._quiescent(home, instance_id, run_id)
            terminal = run["status"] in TERMINAL
        request = record["submit_request"]
        if (
            not terminal
            and not opt_in
            and saved
            and saved["intent"]["continue_after_apply"]
            and request
            and (admitted := self._observed_receipt(home, request)) is not None
            and admitted.get("status") != "refused"
        ):
            # This submit was already admitted. Verify the published candidate
            # before finishing the marker.
            receipt = self._control(record, "submit_request", "submit_revision")
            published = self.client.validate_revision(home, instance_id, run_id=run_id)
            if not (
                published["valid"]
                and published["draft_revision"]["candidate_id"]
                == record["candidate_id"]
                and receipt.get("candidate_id") == record["candidate_id"]
            ):
                raise RouterUnavailable("publication_hash_mismatch", 409)
            return self._finish_publication(record, saved, terminal=False)
        if terminal and record["candidate_id"] is not None:
            retained_context = self.client.validate_revision(
                home, instance_id, run_id=run_id, workflow_file=frozen / "workflow.json"
            )
            retained_candidate = retained_context.get("draft_revision", {}).get(
                "candidate_id"
            )
            if retained_candidate != record["candidate_id"]:
                raise RouterUnavailable("publication_candidate_changed", 409)
        validation = self.client.validate_revision(
            home,
            instance_id,
            run_id=None if terminal else run_id,
            workflow_file=frozen / "workflow.json",
        )
        if not validation["valid"]:
            raise RouterUnavailable("publication_validation_failed", 409)
        candidate_id = validation["draft_revision"]["candidate_id"]
        version = validation["validation_context"].get("run_state_version")
        if (
            not terminal
            and record["candidate_id"] is not None
            and record["candidate_id"] != candidate_id
        ):
            raise RouterUnavailable("publication_candidate_changed", 409)
        if terminal:
            # Instance validation has advisory workspace context. Preserve the
            # original run candidate and record this distinct fresh-run target.
            record["terminal_candidate_id"] = candidate_id
        else:
            record.update(candidate_id=candidate_id, run_state_version=version)
        _json(folder / "in-progress.json", record)
        current = self.client.inspect_run(home, instance_id, run_id)
        if not terminal and current["state_version"] != version:
            raise RouterUnavailable("stale_state_version", 409)
        if not terminal and opt_in:
            if not self._writers_known(current) or current.get("quiescent") is not True:
                raise RouterUnavailable("publication_writer_unresolved", 409)
            if (current.get("run_gate") or {}).get(
                "reason"
            ) != "operator_pause" or current.get("cancel_requested") is not False:
                raise RouterUnavailable("publication_run_stopped", 409)
        instance = self.client.inspect_instance(home, instance_id)
        destination = Path(instance["workflow_file"]).parent
        # Public catalog's ownership check also protects in-place publication.
        self.client.catalog(
            home,
            "check_ownership",
            workflow_file=Path(instance["workflow_file"]),
            project_root=Path(instance["project_root"]),
        )
        for name, raw in sorted(files.items()):
            _write(destination / name, raw)
        published = self.client.validate_revision(
            home, instance_id, run_id=None if terminal else run_id
        )
        if (
            not published["valid"]
            or published["draft_revision"]["candidate_id"] != candidate_id
        ):
            raise RouterUnavailable("publication_hash_mismatch", 409)
        if not terminal:
            if published["validation_context"]["run_state_version"] != version:
                raise RouterUnavailable("stale_state_version", 409)
            self._admit(
                record, "submit_request", "submit_revision", version, repair=repair
            )
        else:
            record["terminal_evidence"] = {
                "status": current["status"],
                "state_version": current["state_version"],
            }
        return self._finish_publication(record, saved, terminal=terminal)

    def _finish_publication(self, record, saved, *, terminal):
        folder = self._publication(record["home"], record["instance_id"])
        record["status"] = "terminal_files_ready" if terminal else "paused_pending"
        _json(folder / "completed.json", record)
        if saved is not None:
            saved["staged"] = record
            self._save_apply(saved)
        marker, _ = validate_file_target(folder / "in-progress.json")
        marker.unlink()
        return record

    def repair(self, home, instance_id):
        release = self.acquire(home, instance_id, repair=True)
        try:
            path = self._publication(home, instance_id) / "in-progress.json"
            target, exists = validate_file_target(path)
            if not exists:
                raise RouterUnavailable("publication_not_found", 404)
            try:
                record = strict_json(target.read_bytes())
                self._marker(record, home, instance_id, IN_PROGRESS)
            except (ValueError, TypeError, KeyError) as exc:
                raise RouterUnavailable("publication_evidence_invalid", 409) from exc
            saved = self._read_apply(home, record["request_id"])
            if saved is not None:
                self._check_apply_target(record, saved["intent"])
                if saved["intent"]["continue_after_apply"]:
                    # Saved only once staging completes; repair never accepts.
                    saved["reason"] = "accept_not_dispatched"
                _, completed = self._publication_records(
                    home, instance_id, record["request_id"]
                )
                if completed is not None:
                    saved["staged"] = completed
                    self._save_apply(saved)
                    target.unlink()
                    return completed
            return self._publish(record, saved, repair=True)
        finally:
            release()

    def _marker(self, record, home, instance_id, allowed):
        """Strictly check one publication marker; shared by repair and status.

        ValueError, TypeError or KeyError means invalid evidence. A draft or
        frozen token that is not ID-shaped refuses `draft_not_found`, as repair
        always has.
        """
        if (
            set(record) not in allowed
            or record["format"] != "millrace-os-publication/v1"
            or record["home"] != home
            or record["instance_id"] != instance_id
        ):
            raise ValueError
        self._folder(record["draft_id"])
        self._folder(record["frozen_token"])
        if not isinstance(record["receipts"], list) or any(
            not isinstance(r, dict) or not isinstance(r.get("request_id"), str)
            for r in record["receipts"]
        ):
            raise ValueError
        for field, operation in (
            ("pause_request", "pause_run"),
            ("submit_request", "submit_revision"),
        ):
            request = record[field]
            if request is None:
                continue
            expected_version = request["expected_state_version"]
            if (operation == "pause_run" and expected_version is not None) or (
                operation == "submit_revision"
                and (type(expected_version) is not int or expected_version < 1)
            ):
                raise ValueError
            expected = self._request(
                operation,
                instance_id,
                record["run_id"],
                request["request_id"],
                expected_version,
            )
            if request != expected or (
                operation == "submit_revision"
                and request["request_id"] != record["request_id"]
                # Only a refusal of the Apply's own ID allows a replacement submit.
                and record["request_id"]
                not in {r["request_id"] for r in self._refused(record, operation)}
            ):
                raise ValueError

    def _completed_marker(self, record, home, instance_id):
        self._marker(record, home, instance_id, COMPLETED)
        terminal = "terminal_evidence" in record
        evidence = record.get("terminal_evidence")
        if record["status"] != (
            "terminal_files_ready" if terminal else "paused_pending"
        ) or (
            terminal
            and not (
                type(evidence) is dict
                and evidence.keys() == {"status", "state_version"}
                and evidence["status"] in TERMINAL
                and type(evidence["state_version"]) is int
            )
        ):
            raise ValueError

    def _publication_records(self, home, instance_id, request_id):
        """Read both markers; refuse a disagreement only when it is stable.

        They are separate reads, so an advancing Apply can complete between them.
        Its earlier progress then disagrees with the newer completed record.
        """
        conflict = None
        while True:
            found = self._read_markers(home, instance_id, request_id)
            progress, completed = found
            if not (
                progress
                and completed
                and any(
                    key not in completed or completed[key] != value
                    for key, value in progress.items()
                )
            ):
                return found
            if found == conflict:
                raise RouterUnavailable("publication_evidence_invalid", 409)
            conflict = found
            time.sleep(FIRST_POLL)

    def _read_markers(self, home, instance_id, request_id):
        folder = self._publication(home, instance_id)
        found = {}
        for name in ("in-progress.json", "completed.json"):
            target, exists = validate_file_target(folder / name)
            if not exists:
                continue
            try:
                record = strict_json(target.read_bytes())
                if name == "completed.json":
                    self._completed_marker(record, home, instance_id)
                else:
                    self._marker(record, home, instance_id, IN_PROGRESS)
            except FileNotFoundError:
                # Completion may unlink the progress marker during this read.
                continue
            except (ValueError, TypeError, KeyError) as exc:
                raise RouterUnavailable("publication_evidence_invalid", 409) from exc
            if record["request_id"] == request_id:
                found[name] = record
        return found.get("in-progress.json"), found.get("completed.json")

    @staticmethod
    def _writers_known(run):
        return (
            isinstance(run.get("invocations"), list)
            and isinstance(run.get("inflight_invocations"), list)
            and all(
                row.get("writer_state") == "stopped"
                or (
                    row.get("writer_state") == "running"
                    and row.get("id") in run["inflight_invocations"]
                )
                for row in run["invocations"]
            )
        )

    def _preflight(self, run):
        if not self.client.supports_guarded_accept():
            return "guarded_accept_unavailable"
        if run.get("mode") != "live":
            return "edit_mode_ineligible"
        if not self._writers_known(run):
            return "publication_writer_unresolved"
        gate = run.get("run_gate")
        if (
            "run_gate" not in run
            or run.get("cancel_requested") is not False
            or (gate is not None and gate.get("reason") != "operator_pause")
        ):
            return "publication_run_stopped"
        if any(row.get("status") == "queued" for row in run["controls"]):
            return "controls_pending"
        return None

    def _accept_request(self, record, request_id, version):
        request = self._request(
            "accept_revision",
            record["instance_id"],
            record["run_id"],
            request_id,
            version,
        )
        request["payload"] = {
            "candidate_id": record["candidate_id"],
            "expected_previous_request_id": record["submit_request"]["request_id"],
        }
        return request

    def _continue_apply(self, saved, before):
        record = saved["staged"]
        run = self._checked_run(record["home"], record["instance_id"], record["run_id"])
        reason = self._accept_blocker(record, before, run)
        if reason is None:
            saved["accept"] = self._accept_request(
                record, uuid.uuid4().hex, run["state_version"]
            )
            saved["reason"] = "accept_receipt_unavailable"
        else:
            saved["reason"] = reason
        self._save_apply(saved)
        if saved["accept"] is None:
            return None
        # Only the original uninterrupted Apply can dispatch this exact body. Core
        # keeps executing inside the accepting call, so it needs the same tracked
        # foreground owner as an explicit accept_revision. This Apply already holds
        # publication admission and keeps it until the exact receipt is settled.
        try:
            call = self.workers.submit(
                record["home"], saved["accept"], bypass_guard=True, take_run=True
            )
        except RouterUnavailable:
            # Refused before any owner existed: Core never saw this request.
            saved.update(accept=None, reason="accept_not_dispatched")
            self._save_apply(saved)
            return None
        self.workers.wait_receipt(call, queued_timeout=CONTROLLER_WAIT)
        return call

    def _accept_blocker(self, record, before, run):
        if run["status"] in TERMINAL or run.get("cancel_requested") is not False:
            return "publication_run_stopped"
        if run.get("mode") != "live":
            return "edit_mode_ineligible"
        if before.get("run_gate") is not None:
            return "preexisting_run_gate"
        if (
            not self._writers_known(run)
            or run.get("quiescent") is not True
            or (run["inflight_invocations"])
        ):
            return "publication_writer_unresolved"
        pause = record["pause_request"]
        if pause is None or run.get("run_gate") != {
            "reason": "operator_pause",
            "request_id": pause["request_id"],
        }:
            return "apply_gate_unconfirmed"
        replaced = [
            *self._refused(record, "pause_run"),
            *self._refused(record, "submit_revision"),
        ]
        settled = [row for row in record["receipts"] if row not in replaced]
        if len(settled) != 2:
            return "publication_receipt_mismatch"
        pause_receipt, submit_receipt = settled
        if not (
            _receipt_matches(pause_receipt, pause)
            and pause_receipt.get("status") == "applied"
            and pause_receipt.get("action") == "paused"
            # Core requires a null version for stops. Verify that the exact
            # pause changed the Apply version before clearing its gate.
            and pause_receipt.get("state_version") == before["state_version"] + 1
        ):
            return "apply_gate_unconfirmed"
        submit = record["submit_request"]
        candidate = record["candidate_id"]
        if not (
            _receipt_matches(submit_receipt, submit)
            and submit_receipt.get("status") == "applied"
            and submit_receipt.get("action") == "submitted"
            and submit_receipt.get("candidate_id") == candidate
            and (run.get("pending_revision") or {}).get("candidate_id") == candidate
        ):
            return "pending_candidate_unconfirmed"
        if run.get("controls") != [*before["controls"], *record["receipts"]]:
            return "controls_changed"
        version = submit_receipt.get("state_version")
        if (
            type(version) is not int
            or version <= submit["expected_state_version"]
            or run["state_version"] != version
        ):
            return "stale_state_version"
        return None

    def _observe_apply(self, saved, *, failure=None):
        """Report from the Apply's own call, whose in-memory intent is current."""
        return self._merged(
            saved["intent"], *self._observation(saved, failure=failure)[2:]
        )

    @staticmethod
    def _merged(intent, record, continuation):
        return {
            **(
                _public_record(record)
                or {
                    key: value
                    for key, value in intent.items()
                    if key not in {"continue_after_apply", "state_home"}
                }
            ),
            "continuation": continuation,
        }

    def _observe_settled(self, saved):
        """Observe durable evidence, repeating while another call advances it.

        The intent, the markers and Core are separate reads. An intent that is
        unchanged after all of them describes the same moment as they do. Each
        Apply saves its intent only a few times, so this ends.
        """
        intent = saved["intent"]
        while True:
            failure = observed = None
            try:
                observed = self._observation(saved)
            except RouterUnavailable as exc:
                failure = exc
            latest = self._read_apply(intent["home"], intent["request_id"])
            if latest is not None and latest != saved:
                saved = latest
                continue
            if failure is not None:
                raise failure
            return observed

    def _observation(self, saved, *, failure=None):
        """Return (in-progress marker, completed marker, record, continuation)."""
        intent = saved["intent"]
        home, instance_id, run_id, request_id = (
            intent[key] for key in ("home", "instance_id", "run_id", "request_id")
        )
        progress, completed = self._publication_records(home, instance_id, request_id)
        if (
            saved["staged"] is not None
            and completed is not None
            and (saved["staged"] != completed)
        ):
            raise RouterUnavailable("publication_evidence_invalid", 409)
        record = completed or saved["staged"] or progress
        if record is not None:
            self._check_apply_target(record, intent)
        request = saved["accept"]
        receipt = submit = run = None
        reason = failure or saved["reason"]
        if (completed or saved["staged"]) and reason == "publication_incomplete":
            # Staged, but the Apply has not recorded what it did next. It may be
            # about to accept, or its service may have ended here.
            reason = "accept_dispatch_unconfirmed"
        status = "blocked"
        if reason in {
            "accept_dispatch_unconfirmed",
            "publication_incomplete",
            "publication_io",
            "publication_writer_unresolved",
            "accept_receipt_unavailable",
            "publication_receipt_mismatch",
        }:
            status = "uncertain"
        observation_error = None
        try:
            if request is not None:
                receipt = self._observed_receipt(home, request)
            if record is not None and record["submit_request"] is not None:
                submit = self._observed_receipt(home, record["submit_request"])
        except (OSError, RouterUnavailable) as exc:
            observation_error = exc
        try:
            run = self._checked_run(home, instance_id, run_id)
        except (OSError, RouterUnavailable) as exc:
            observation_error = observation_error or exc
        witness = None
        if observation_error is not None:
            code = getattr(observation_error, "code", None)
            status = "uncertain"
            reason = (
                code
                if code
                in {"publication_receipt_mismatch", "observation_target_mismatch"}
                else "continuation_observation_unavailable"
            )
        elif request is not None:
            witness = self._revision_progress(receipt, run)
            status, reason = self._accept_status(receipt, run, witness)
        if request is not None:
            step = "Inspect the accept receipt and current run before another control."
        elif reason == "guarded_accept_unavailable":
            step = "Use Core with guarded acceptance and a new Apply request ID."
        elif reason == "publication_writer_unresolved":
            step = (
                "Verify and reconcile the exact writer before repair or continuation."
            )
        elif progress is not None:
            # Even beside a completed record, this marker blocks later work.
            step = "Inspect the publication and writers before repair-publication."
        elif reason == "accept_dispatch_unconfirmed":
            step = (
                "Observe again. If no Apply is active, inspect the run before an "
                "explicit accept."
            )
        else:
            step = (
                "Inspect the run and its gates before a new Apply or explicit control."
            )
        continuation = {
            "status": status,
            "reason": reason,
            "next_step": step,
            "observed_at": datetime.now(UTC).isoformat(),
            "accept_request_id": request["request_id"] if request else None,
            "accept_receipt": receipt,
            "submit_receipt": submit,
            "progress": witness,
            "run": self._run_observation(run) if run is not None else None,
        }
        return progress, completed, record, continuation

    def _observed_receipt(self, home, request):
        receipt = self.client.receipt(
            home,
            request["request_id"],
            instance_id=request["instance_id"],
            run_id=request["run_id"],
        )
        if receipt is not None and not _receipt_matches(receipt, request):
            raise RouterUnavailable("publication_receipt_mismatch", 409)
        return receipt

    def _accept_status(self, receipt, run, witness):
        if receipt is None or receipt.get("status") == "queued":
            return "uncertain", "accept_receipt_unavailable"
        if receipt.get("status") == "refused":
            return "blocked", receipt.get("code") or "accept_refused"
        if receipt.get("status") != "applied":
            return "uncertain", "accept_receipt_unconfirmed"
        if receipt.get("action") == "candidate_superseded":
            return "blocked", "candidate_superseded"
        revision = receipt.get("revision_id")
        version = receipt.get("state_version")
        if not (
            receipt.get("action") == "revision_accepted"
            and receipt.get("accepted_revision") is True
            and isinstance(revision, str)
            and type(version) is int
        ):
            return "uncertain", "accept_receipt_unconfirmed"
        if not self._writers_known(run):
            return "uncertain", "publication_writer_unresolved"
        if run.get("cancel_requested") or run.get("run_gate") is not None:
            return "blocked", "run_gated_after_acceptance"
        if run.get("active_revision") != revision:
            return "accepted", "active_revision_changed"
        if witness is not None:
            return "progress_observed", "accepted_revision_progress"
        return "accepted", "progress_unconfirmed"

    @staticmethod
    def _revision_progress(receipt, run):
        receipt = receipt or {}
        revision = receipt.get("revision_id")
        version = receipt.get("state_version")
        if not (
            receipt.get("status") == "applied"
            and receipt.get("accepted_revision") is True
            and receipt.get("action") == "revision_accepted"
            and isinstance(revision, str)
            and type(version) is int
        ):
            return None
        for field, kind, identity, earlier in (
            ("invocations", "invocation", "id", version + 1),
            ("transitions", "transition", "completion_id", version),
        ):
            for row in reversed(run.get(field, [])):
                if row.get("revision_id") == revision and row["version"] >= earlier:
                    return {
                        "kind": kind,
                        "invocation_id": row[identity],
                        **{
                            key: row[key]
                            for key in ("plane_id", "node", "revision_id", "version")
                        },
                    }
        return None

    @staticmethod
    def _run_observation(run):
        return {
            **{
                key: run.get(key)
                for key in (
                    "status",
                    "mode",
                    "state_version",
                    "run_gate",
                    "active_revision",
                    "quiescent",
                    "cancel_requested",
                )
            },
            "pending_candidate_id": (run.get("pending_revision") or {}).get(
                "candidate_id"
            ),
            "planes": {
                plane_id: {key: plane.get(key) for key in ("status", "pause_reason")}
                for plane_id, plane in run.get("planes", {}).items()
            },
            "writer_states": sorted(
                {
                    row.get("writer_state") or "unknown"
                    for row in run.get("invocations", [])
                }
            ),
        }

    def publication_status(self, home, instance_id, request_id):
        """Read the exact publication, including durable opt-in observations.

        Target validation precedes any evidence read, so a malformed target is
        never reported as damaged or mismatched publication evidence.
        """
        self._publication(home, instance_id)
        saved = self._read_apply(home, request_id)
        if saved is not None and saved["intent"]["continue_after_apply"]:
            intent = saved["intent"]
            if (home, instance_id) != (intent["home"], intent["instance_id"]):
                raise RouterUnavailable("observation_target_mismatch", 409)
            progress, completed, record, continuation = self._observe_settled(saved)
            if completed is None and record is not progress:
                # A later Apply replaced the marker. The intent retains this one.
                completed = record
        else:
            continuation = None
            progress, completed = self._publication_records(
                home, instance_id, request_id
            )
            if progress is None and completed is None:
                raise RouterUnavailable("publication_not_found", 404)

        return {
            "home": home,
            "instance_id": instance_id,
            "request_id": request_id,
            "in_progress": _public_record(progress),
            "completed": _public_record(completed),
            "continuation": continuation,
        }
