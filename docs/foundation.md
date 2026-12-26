# Independent OS service foundation

Python 3.12, FastAPI 0.116.1, Pydantic 2.11.9 and uvicorn 0.35.0 are the
foundation stack for Millrace OS 0.23.3. The base service has no Core or Plus dependency. Install `millrace-os[router]==0.23.3` for the optional public controls.
The wheel includes OS migration resources and needs no source checkout.

After the exact Core 0.23.3 and Plus 0.23.5 wheels are available on PyPI, refresh
`uv.lock` from public PyPI with those upstream versions fixed. The OS project is
the editable root in the lock. `UPSTREAM` in `.github/ci/release_artifact.py` pins
both versions and wheel hashes, and CI compares them with the lock and with the
public registry.

Builds use the fixed `SOURCE_DATE_EPOCH=1580601600`. Build with `uv build --force-pep517`.

CI builds the wheel and sdist once on Linux. Every test lane installs that exact
wheel, and `.github/ci/suite_report.py` refuses a lane that misses a test, has an
unlisted skip or ran against other bytes:

| Job | Runs |
| --- | --- |
| `prepare` | Lock and upstream checks, stock frontend rebuild, the one build |
| `linux` | Whole suite without the MCP profile, lint, base installation of both archives |
| `browser` | Whole browser suite in the pinned Chromium: the exact case count, zero skips |
| `macos` | Whole suite with the MCP profile, that profile on Python 3.13, native process identity |
| `qualification` | Rechecks every lane; on a release branch, packs the qualified archives |

To release a version, push its commit to `codex/vX.Y.Z-os-release` and wait for CI
to succeed there. Then tag that same commit `vX.Y.Z`. The publication workflow
accepts only the archives that the branch's one successful CI run qualified. It
neither rebuilds nor reruns tests, and refuses missing, expired, changed or
ambiguous evidence. Qualified archives are kept for 30 days. If a job is cancelled
or fails for a reason outside the source, rerun the failed jobs of that run. Do
not delete and push the branch again: a second run for the commit is ambiguous.

`millrace-os serve` starts the foreground service on a configured loopback
host and nonzero port (default 127.0.0.1:8731). If that port is in use, startup
fails. On Linux, use `millrace-os serve --no-pid-file` and Ctrl+C in the
serving terminal to start shutdown. `health` returns minimal public liveness.
Authenticated state, recovery, schema, and router reads use the local trust boundary described in `api-foundations.md`.

`stop` requires the owner-only JSON daemon identity record. On supported macOS,
libproc supplies native process birth seconds and microseconds, fenced around
command inspection. UID, PID, parent, command and birth identity must match an OS
serve command before SIGTERM. Observation failures and changed identity are errors;
success requires observed exit within the configured observation timeout (five seconds by default). Other platforms fail closed.
Service shutdown owns its bounded Core call workers and drains them before closing HTTP and local storage. Unrelated provider-hosted processes retain their own lifecycle.

Configured lexical ancestors and targets reject symlinks, foreign ownership and
unsafe writable parents before mutation. Existing files are never chmodded.
State schema and migrations are validated in memory before writable opening.
Corrupt, incompatible and failed-migration stores remain unchanged. Existing
SQLite sidecars are conservatively refused for offline recovery, without opening
or changing them; this foundation does not implement crash-WAL recovery. It does
not restore old bytes over concurrent writers. Runtime directories must remain
owned by the operator; these checks are not a defense against an adversarial
process running with the same UID and racing filesystem or signal operations.

The retained foundation and headless router mapping have separate verification evidence. The historical Release 1 ledger does not qualify the current router release, all native providers, or the historical 89 integration gates. See [router operation](router-operation.md) for current controls.
