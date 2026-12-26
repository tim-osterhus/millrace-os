"""Check the release handoff and lane coverage using local fixture data only."""

from __future__ import annotations

import copy
import io
import json
import re
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / ".github/ci"
if not CI.is_dir():
    # Release controls are omitted from the sdist, which must remain testable.
    pytest.skip("release controls are not in the sdist", allow_module_level=True)
sys.path.insert(0, str(CI))
try:
    import release_artifact as release
    import suite_report as suite
finally:
    sys.path.remove(str(CI))

VERSION = "0.23.4"
BRANCH = f"codex/v{VERSION}-os-release"
COMMIT = "a" * 40
WHEEL, SDIST = release.names(VERSION)


def lane_reports(wheel_sha):
    return {
        name: {
            "lane": name,
            "wheel_sha256": wheel_sha,
            "cases": lane.get("cases", 6),
            "passed": lane.get("cases", 6),
            "skipped": 0,
        }
        for name, lane in suite.LANES.items()
    }


class Producer:
    """One qualified run as the GitHub API reports it; tests break one fact."""

    def __init__(self):
        repo = {"id": 7, "full_name": "example/os"}
        self.identity = {
            "package": "millrace-os",
            "version": VERSION,
            "tag": f"v{VERSION}",
            "commit": COMMIT,
            "repository": repo["full_name"],
            "repository_id": repo["id"],
            "workflow": release.WORKFLOW,
            "event": "push",
            "ref": f"refs/heads/{BRANCH}",
        }
        self.workflow = {"id": 10, "path": release.WORKFLOW}
        self.run = {
            "id": 20,
            "run_attempt": 2,
            "workflow_id": 10,
            "path": release.WORKFLOW,
            "repository": copy.deepcopy(repo),
            "head_repository": copy.deepcopy(repo),
            "event": "push",
            "head_branch": BRANCH,
            "head_sha": COMMIT,
            "status": "completed",
            "conclusion": "success",
        }
        self.jobs = [
            {
                "name": name,
                "run_id": 20,
                "run_attempt": 2,
                "head_sha": COMMIT,
                "status": "completed",
                "conclusion": "success",
            }
            for name in release.JOBS
        ]
        self.artifact = {
            "id": 30,
            "name": "qualified-os-attempt-2",
            "expired": False,
            "workflow_run": {
                "id": 20,
                "repository_id": 7,
                "head_repository_id": 7,
                "head_branch": BRANCH,
                "head_sha": COMMIT,
            },
        }
        self.files = {WHEEL: b"wheel bytes", SDIST: b"sdist bytes"}
        archives = {name: release.sha256(data) for name, data in self.files.items()}
        self.manifest = {
            **self.identity,
            "run_id": 20,
            "run_attempt": 2,
            "archives": archives,
            "lanes": lane_reports(archives[WHEEL]),
        }
        self.runs = 1
        self.artifacts = 1
        self.later_attempt = None

    def resolve(self):
        zipped = io.BytesIO()
        with ZipFile(zipped, "w") as bundle:
            for name, data in self.files.items():
                bundle.writestr(name, data)
            bundle.writestr("qualification.json", json.dumps(self.manifest))
        raw = zipped.getvalue()
        self.artifact.setdefault("digest", "sha256:" + release.sha256(raw))
        run_reads = 0

        def fetch(path, *, archive=False):
            nonlocal run_reads
            if path == "/actions/workflows/ci.yml":
                return self.workflow
            if path.startswith("/actions/workflows/10/runs?"):
                assert f"branch=codex%2Fv{VERSION}-os-release" in path
                assert f"head_sha={COMMIT}" in path and "event=push" in path
                run_reads += 1
                run = self.run
                if self.later_attempt and run_reads > 1:
                    run = {**run, **self.later_attempt}
                return {"total_count": self.runs, "workflow_runs": [run] * self.runs}
            if path.startswith("/actions/runs/20/attempts/2/jobs?"):
                return {"total_count": len(self.jobs), "jobs": self.jobs}
            if path.startswith("/actions/runs/20/artifacts?"):
                assert "name=qualified-os-attempt-2" in path
                return {
                    "total_count": self.artifacts,
                    "artifacts": [self.artifact] * self.artifacts,
                }
            assert path == "/actions/artifacts/30/zip" and archive
            return raw

        return release.resolve_bundle(self.identity, fetch)


@pytest.fixture
def producer():
    return Producer()


def test_resolves_only_the_qualified_pair(producer):
    assert producer.resolve() == producer.files


@pytest.mark.parametrize(
    "field,wrong,reason",
    [
        ("head_sha", "b" * 40, "event, ref or commit"),
        ("head_branch", "codex/other", "event, ref or commit"),
        ("head_branch", "codex/v0.23.5-os-release", "event, ref or commit"),
        ("event", "pull_request", "event, ref or commit"),
        ("head_repository", {"id": 8, "full_name": "fork/os"}, "repository"),
        ("workflow_id", 11, "producer workflow"),
        ("path", ".github/workflows/other.yml", "producer workflow"),
        ("conclusion", "failure", "successfully"),
        ("conclusion", "cancelled", "successfully"),
        ("status", "in_progress", "successfully"),
    ],
)
def test_rejects_bad_producer_run(producer, field, wrong, reason):
    producer.run[field] = wrong
    with pytest.raises(ValueError, match=reason):
        producer.resolve()


def test_rejects_another_registered_workflow(producer):
    producer.workflow["path"] = ".github/workflows/publish-to-pypi.yml"
    with pytest.raises(ValueError, match="registered producer workflow"):
        producer.resolve()


@pytest.mark.parametrize("job", release.JOBS)
@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", None])
def test_rejects_an_unsuccessful_required_job(producer, job, conclusion):
    next(row for row in producer.jobs if row["name"] == job)["conclusion"] = conclusion
    with pytest.raises(ValueError, match=f"Required job {job}"):
        producer.resolve()


@pytest.mark.parametrize("change", ["missing", "extra", "duplicate", "older"])
def test_rejects_a_different_job_set(producer, change):
    if change == "missing":
        producer.jobs.pop(2)
    elif change == "extra":
        producer.jobs.append({**producer.jobs[0], "name": "unreviewed"})
    elif change == "duplicate":
        producer.jobs[1] = dict(producer.jobs[2])
    else:
        producer.jobs[2]["run_attempt"] = 1
    with pytest.raises(ValueError, match="producer jobs|another run"):
        producer.resolve()


@pytest.mark.parametrize("kind", ["runs", "artifacts"])
@pytest.mark.parametrize("count", [0, 2])
def test_rejects_missing_or_ambiguous_evidence(producer, kind, count):
    setattr(producer, kind, count)
    with pytest.raises(ValueError, match="exactly one"):
        producer.resolve()


@pytest.mark.parametrize(
    "field,wrong,reason",
    [
        ("expired", True, "expired"),
        ("name", "qualified-os-attempt-1", "attempt"),
        ("digest", None, "no SHA-256"),
        ("digest", "sha256:" + "2" * 64, "Actions archive digest"),
    ],
)
def test_rejects_bad_artifact_metadata(producer, field, wrong, reason):
    producer.artifact[field] = wrong
    with pytest.raises(ValueError, match=reason):
        producer.resolve()


def test_rejects_artifact_from_another_run(producer):
    producer.artifact["workflow_run"]["id"] = 21
    with pytest.raises(ValueError, match="belongs to another run"):
        producer.resolve()


@pytest.mark.parametrize(
    "later",
    [{"run_attempt": 3}, {"status": "in_progress", "conclusion": None}],
)
def test_rejects_a_rerun_during_download(producer, later):
    producer.later_attempt = later
    with pytest.raises(ValueError, match="changed during|successfully"):
        producer.resolve()


@pytest.mark.parametrize(
    "field,wrong",
    [("run_attempt", 1), ("tag", "v0.23.5"), ("commit", "b" * 40), ("run_id", "20")],
)
def test_rejects_different_manifest_identity(producer, field, wrong):
    producer.manifest[field] = wrong
    with pytest.raises(ValueError, match="wrong identity"):
        producer.resolve()


@pytest.mark.parametrize("name", [WHEEL, SDIST])
def test_rejects_changed_distribution_bytes(producer, name):
    producer.files[name] += b"changed"
    with pytest.raises(ValueError, match="distribution digest"):
        producer.resolve()


def test_rejects_missing_and_extra_bundle_files(producer):
    producer.files["extra.whl"] = b"unqualified"
    with pytest.raises(ValueError, match="Invalid qualification bundle"):
        producer.resolve()
    missing = Producer()
    del missing.files[SDIST]
    with pytest.raises(ValueError, match="Invalid qualification bundle"):
        missing.resolve()


@pytest.mark.parametrize(
    "change,reason",
    [
        (lambda lanes: lanes.pop("browser"), "set of tested lanes"),
        (lambda lanes: lanes["browser"].update(passed=45, skipped=1), "skipped cases"),
        (lambda lanes: lanes["browser"].update(cases=45, passed=45), "coverage"),
        (lambda lanes: lanes["browser"].update(cases=0, passed=0), "coverage"),
        (lambda lanes: lanes["macos"].update(wheel_sha256="3" * 64), "another wheel"),
        (lambda lanes: lanes["linux"].update(lane="macos"), "Invalid linux report"),
        (lambda lanes: lanes["linux"].update(cases=True), "coverage"),
    ],
)
def test_rejects_incomplete_lane_evidence(producer, change, reason):
    change(producer.manifest["lanes"])
    with pytest.raises(ValueError, match=reason):
        producer.resolve()


@pytest.mark.parametrize("publishing", [False, True], ids=["branch", "tag"])
def test_release_context_binds_the_checked_out_commit(monkeypatch, publishing):
    identity = Producer().identity
    ref = f"refs/tags/v{VERSION}" if publishing else identity["ref"]
    env = {
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": ref,
        "GITHUB_SHA": COMMIT,
        "GITHUB_REPOSITORY": identity["repository"],
        "GITHUB_REPOSITORY_ID": str(identity["repository_id"]),
        "GITHUB_WORKFLOW_REF": f"{identity['repository']}/{release.WORKFLOW}@{ref}",
        "GITHUB_WORKFLOW_SHA": COMMIT,
    }
    answers = {
        ("rev-parse", "HEAD"): COMMIT,
        ("rev-parse", f"{ref}^{{}}"): COMMIT,
        ("status", "--porcelain", "--untracked-files=all"): "",
    }
    monkeypatch.setattr(release, "git", lambda *args: answers[args])
    context = release.release_context
    assert context(env, VERSION, publishing=publishing) == identity

    def refused(reason, version=VERSION, **changed):
        with pytest.raises(ValueError, match=reason):
            context({**env, **changed}, version, publishing=publishing)

    refused("Wrong checkout", GITHUB_SHA="b" * 40)
    refused("Expected refs/", GITHUB_REF="refs/heads/main")
    refused("push event", GITHUB_EVENT_NAME="workflow_dispatch")
    refused("0.23.4 or newer", version="0.23.3")
    if publishing:
        answers["rev-parse", f"{ref}^{{}}"] = "b" * 40
        refused("Tag does not match")
    else:
        refused("workflow ref", GITHUB_WORKFLOW_REF="example/os/other.yml@" + ref)
        refused("workflow commit", GITHUB_WORKFLOW_SHA="b" * 40)
        answers["status", "--porcelain", "--untracked-files=all"] = "?? file"
        refused("Dirty")


# ---- lane coverage --------------------------------------------------------------


@pytest.fixture
def tree(tmp_path):
    """A small checkout with one browser, one MCP and one ordinary module."""
    for path, names in {
        "tests/browser/test_page.py": ("test_page",),
        "tests/mcp/test_tools.py": ("test_tools",),
        "tests/providers/test_tmux_real.py": ("test_tmux",),
        "tests/api/test_api.py": ("test_api", "test_other"),
    }.items():
        file = tmp_path / path
        file.parent.mkdir(parents=True)
        file.write_text("".join(f"def {name}(): ...\n" for name in names))
    return tmp_path


def case(module, name, tag=None, **attributes):
    inner = ""
    if tag:
        text = " ".join(f'{key}="{value}"' for key, value in attributes.items())
        inner = f"<{tag} {text}/>"
    return f'<testcase classname="{module}" name="{name}">{inner}</testcase>'


def uncollected(module, reason):
    return case("", module, "skipped", message="collection skipped").replace(
        "/></testcase>", f">Skipped: {reason}</skipped></testcase>"
    )


API = [case("tests.api.test_api", name) for name in ("test_api[a]", "test_other")]
TOOLS = case("tests.mcp.test_tools", "test_tools")
TMUX = case(
    suite.TMUX[0],
    "test_tmux",
    "skipped",
    type="pytest.skip",
    message=suite.TMUX[1],
)
MACOS = [*API, TOOLS, TMUX, uncollected("tests.browser", suite.BROWSER)]


def check(lane, tree, cases):
    report = tree / "report.xml"
    report.write_text(
        f"<testsuites><testsuite>{''.join(cases)}</testsuite></testsuites>"
    )
    return suite.check_report(lane, report, tree)


def test_lane_reports_count_only_complete_suites(tree):
    assert check("macos", tree, MACOS) == {"cases": 4, "passed": 3, "skipped": 1}


def test_the_browser_lane_needs_every_parameter_combination(tree, monkeypatch):
    monkeypatch.setitem(suite.LANES["browser"], "cases", 2)
    pages = [case("tests.browser.test_page", f"test_page[{key}]") for key in "abc"]
    assert check("browser", tree, pages[:2]) == {
        "cases": 2,
        "passed": 2,
        "skipped": 0,
    }
    for wrong in (pages[:1], pages):
        with pytest.raises(ValueError, match="browser ran . cases, not 2"):
            check("browser", tree, wrong)


def test_a_missing_browser_never_passes_the_browser_lane(tree):
    for cases in (
        [],
        [uncollected("tests.browser", suite.BROWSER)],
        [
            case(
                "tests.browser.test_page",
                "test_page",
                "skipped",
                type="pytest.skip",
                message=suite.BROWSER,
            )
        ],
        [case("tests.browser.test_page", "test_page", "error", message="no browser")],
    ):
        with pytest.raises(ValueError):
            check("browser", tree, cases)


@pytest.mark.parametrize(
    "cases,reason",
    [
        (MACOS[1:], "did not run .*test_api"),
        ([row for row in MACOS if row != TOOLS], "did not run .*test_tools"),
        ([*MACOS, API[0]], "Duplicate result"),
        ([*MACOS, uncollected("tests.mcp", suite.MCP)], "Uncollected in macos"),
        ([*MACOS, uncollected("tests.api.test_api", "why")], "Uncollected in macos"),
        (
            [
                *MACOS[1:],
                case("tests.api.test_api", "test_api", "failure", message="x"),
            ],
            "Unexpected outcome",
        ),
        (
            [
                *MACOS[1:],
                case(
                    "tests.api.test_api",
                    "test_api",
                    "skipped",
                    type="pytest.skip",
                    message=suite.TMUX[1],
                ),
            ],
            "Unexpected skip",
        ),
        (
            [
                *MACOS[1:],
                case(
                    "tests.api.test_api",
                    "test_api",
                    "skipped",
                    type="pytest.xfail",
                    message="",
                ),
            ],
            "Unexpected skip",
        ),
    ],
)
def test_lane_reports_refuse_missing_or_unlisted_results(tree, cases, reason):
    with pytest.raises(ValueError, match=reason):
        check("macos", tree, cases)


def test_every_lane_names_real_tests():
    for lane in suite.LANES:
        assert suite.expected_cases(lane)
    source = suite.expected_cases("macos")
    assert suite.NATIVE_CASES <= source
    assert any(module.startswith("tests.mcp.") for module, _ in source)
    assert not any(module.startswith("tests.browser.") for module, _ in source)


# ---- workflow wiring --------------------------------------------------------------


def workflow_jobs(name):
    text = (ROOT / ".github/workflows" / name).read_text()
    _, body = text.split("\njobs:\n")
    parts = re.split(r"(?m)^  ([a-z][\w-]*):\n", body)
    return text, dict(zip(parts[1::2], parts[2::2], strict=True))


def test_ci_builds_once_and_qualifies_every_job():
    text, jobs = workflow_jobs("ci.yml")
    assert tuple(jobs) == release.JOBS
    assert f"needs: [{', '.join(release.JOBS[:-1])}]" in jobs["qualification"]
    assert "continue-on-error" not in text and "workflow_call" not in text
    assert "id-token" not in text and "environment:" not in text
    assert text.count("uv build ") == 1 and "SOURCE_DATE_EPOCH: '1580601600'" in text
    for lane in suite.LANES:
        assert text.count(f"lane.sh {lane} ") == 1
    # A lane may not be conditional: a skipped job is not a successful one.
    for name in release.JOBS[:-1]:
        assert not re.search(r"(?m)^    if:", jobs[name])
    assert "macos" not in "".join(re.findall("runs-on: .*", jobs["browser"]))
    assert "playwright install --with-deps" in (CI / "lane.sh").read_text()


def test_publication_only_forwards_qualified_bytes():
    text, jobs = workflow_jobs("publish-to-pypi.yml")
    assert tuple(jobs) == ("validate", "publish")
    assert "uv build" not in text and "ci.yml" not in jobs["validate"]
    assert "actions: read" in jobs["validate"] and "id-token" not in jobs["validate"]
    assert jobs["publish"].count("id-token: write") == 1
    assert "environment: pypi" in jobs["publish"]
    assert "actions/checkout" not in jobs["publish"]
    assert "      - '!v0.23.3'\n" in text  # already published
    for uses in re.findall(r"uses: (\S+)", text + workflow_jobs("ci.yml")[0]):
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", uses), uses


def test_upstream_pins_match_the_lock():
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    wheels = release.check_lock(project, lock)
    assert set(wheels) == {"millrace-ai", "millrace-plus"}

    public = {}
    for name, (filename, url, digest) in wheels.items():
        row = {
            "filename": filename,
            "url": url,
            "yanked": False,
            "digests": {"sha256": digest},
        }
        public[f"https://pypi.org/pypi/{name}/{release.UPSTREAM[name][0]}/json"] = row
    with pytest.raises(ValueError, match="bytes differ"):
        release.check_public(
            wheels,
            lambda url: json.dumps({"urls": [public[url]]}) if url in public else b"x",
        )
    for row in public.values():
        row["yanked"] = True
    with pytest.raises(ValueError, match="yanked"):
        release.check_public(wheels, lambda url: json.dumps({"urls": [public[url]]}))

    changed = copy.deepcopy(lock)
    for package in changed["package"]:
        if package["name"] == "millrace-plus":
            package["source"] = {"path": "../plus"}
    with pytest.raises(ValueError, match="Wrong lock source"):
        release.check_lock(project, changed)
    with pytest.raises(ValueError, match="Local sources"):
        release.check_lock({"tool": {"uv": {"sources": {"x": 1}}}}, lock)
