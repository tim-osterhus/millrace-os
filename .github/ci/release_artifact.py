"""Bind OS release distributions to the successful CI run that tested them.

CI builds the wheel and sdist once. Every lane tests those bytes, and the
qualification job packs them with a manifest. A release tag then publishes that
exact pair or nothing: it never rebuilds and never reruns the suites.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tomllib
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import ZipFile

from suite_report import LANES

WORKFLOW = ".github/workflows/ci.yml"
PACKAGE = "millrace-os"
MANIFEST = "qualification.json"
MIN_RELEASE = (0, 23, 4)
# Every job of the CI workflow. All must succeed in the qualifying attempt.
JOBS = ("prepare", "linux", "browser", "macos", "qualification")
# The exact public dependencies this source is qualified with.
UPSTREAM = {
    "millrace-ai": (
        "0.23.4",
        "3f97837755f25658454d1fe416a6868411ba0b8baec6628f48b9d1bec8692238",
    ),
    "millrace-plus": (
        "0.23.6",
        "896702f63eeba6e8076590b1cf88958b2d16a82e49343f6b6aeddd94564e0f8e",
    ),
}


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def is_digest(value):
    return (
        isinstance(value, str)
        and re.fullmatch("[0-9a-f]{64}", value)
        and value != "0" * 64
    )


def require(condition, message):
    if not condition:
        raise ValueError(message)


def names(version):
    return (
        f"millrace_os-{version}-py3-none-any.whl",
        f"millrace_os-{version}.tar.gz",
    )


def version_parts(version):
    require(
        re.fullmatch(
            r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version
        ),
        f"Invalid final release version {version!r}",
    )
    return tuple(map(int, version.split(".")))


def package_version():
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    require(project["name"] == PACKAGE, "Wrong project name")
    version_parts(project["version"])
    return project["version"]


def branch_for(version):
    return f"codex/v{version}-os-release"


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


# ---- inputs: locked dependencies and the one build ----------------------------


def check_lock(project, lock):
    """Return the selected upstream wheels from an exact public-registry lock."""
    require(not project.get("tool", {}).get("uv", {}).get("sources"), "Local sources")
    version = project["project"]["version"]
    versions = {PACKAGE: version, **{name: pin[0] for name, pin in UPSTREAM.items()}}
    selected = {}
    for package in lock["package"]:
        name, source = package["name"], package["source"]
        expected = (
            {"editable": "."}
            if name == PACKAGE
            else {"registry": "https://pypi.org/simple"}
        )
        require(source == expected, f"Wrong lock source for {name}")
        if name in versions:
            require(name not in selected, f"Duplicate lock entry for {name}")
            require(
                package["version"] == versions[name], f"Wrong locked version of {name}"
            )
            selected[name] = package
    require(selected.keys() == versions.keys(), "Lock misses a selected package")
    wheels = {}
    for name, (pinned, digest) in UPSTREAM.items():
        filename = f"{name.replace('-', '_')}-{pinned}-py3-none-any.whl"
        rows = [
            wheel
            for wheel in selected[name]["wheels"]
            if wheel["url"].endswith("/" + filename)
        ]
        require(
            len(rows) == 1 and rows[0]["hash"] == f"sha256:{digest}",
            f"Lock does not hold the pinned {name} wheel",
        )
        wheels[name] = (filename, rows[0]["url"], digest)
    return wheels


def check_public(wheels, fetch):
    """The pinned upstream wheels must still be public, unyanked and unchanged."""
    for name, (filename, url, digest) in wheels.items():
        release = json.loads(
            fetch(f"https://pypi.org/pypi/{name}/{UPSTREAM[name][0]}/json")
        )
        rows = [item for item in release["urls"] if item["filename"] == filename]
        require(
            len(rows) == 1
            and rows[0]["yanked"] is False
            and rows[0]["url"] == url
            and rows[0]["digests"]["sha256"] == digest,
            f"Public {name} wheel is missing, yanked or different",
        )
        require(sha256(fetch(url)) == digest, f"Public {name} bytes differ")


def fetch_public(url):
    with urlopen(url, timeout=60) as response:
        return response.read()


def archive_hashes(directory, version):
    """Hash exactly one wheel and one sdist, free of publication controls."""
    wheel, sdist = names(version)
    require(
        {path.name for path in directory.iterdir()} == {wheel, sdist}
        and not any(path.is_symlink() for path in directory.iterdir()),
        "Invalid distribution set",
    )
    with ZipFile(directory / wheel) as archive:
        members = archive.namelist()
    with tarfile.open(directory / sdist) as archive:
        source = archive.getnames()
    require(any(name.endswith("/uv.lock") for name in source), "sdist has no lock")
    require(
        not any(
            "/.github/" in f"/{name}/" or name.endswith("/.gitignore")
            for name in members + source
        ),
        "Publication controls in a distribution",
    )
    return {name: sha256((directory / name).read_bytes()) for name in (wheel, sdist)}


# ---- identity and evidence -----------------------------------------------------


def release_context(env, version, *, publishing=False):
    require(
        version_parts(version) >= MIN_RELEASE,
        "Publication requires OS 0.23.4 or newer",
    )
    require(
        env["GITHUB_EVENT_NAME"] == "push", "Release evidence requires a push event"
    )
    tag = f"v{version}"
    branch = branch_for(version)
    expected_ref = f"refs/tags/{tag}" if publishing else f"refs/heads/{branch}"
    require(env["GITHUB_REF"] == expected_ref, f"Expected {expected_ref}")
    commit = git("rev-parse", "HEAD")
    require(
        re.fullmatch("[0-9a-f]{40}", commit) and commit == env["GITHUB_SHA"],
        "Wrong checkout",
    )
    if publishing:
        require(
            git("rev-parse", expected_ref + "^{}") == commit,
            "Tag does not match checkout",
        )
    else:
        ref = f"{env['GITHUB_REPOSITORY']}/{WORKFLOW}@{expected_ref}"
        require(env["GITHUB_WORKFLOW_REF"] == ref, "Wrong workflow ref")
        require(env["GITHUB_WORKFLOW_SHA"] == commit, "Wrong workflow commit")
        require(
            not git("status", "--porcelain", "--untracked-files=all"),
            "Dirty release source",
        )
    return {
        "package": PACKAGE,
        "version": version,
        "tag": tag,
        "commit": commit,
        "repository": env["GITHUB_REPOSITORY"],
        "repository_id": int(env["GITHUB_REPOSITORY_ID"]),
        "workflow": WORKFLOW,
        "event": "push",
        "ref": f"refs/heads/{branch}",
    }


def artifact_name(attempt):
    return f"qualified-os-attempt-{attempt}"


def is_count(value):
    return type(value) is int and value >= 0


def check_lanes(lanes, wheel_sha):
    """Every lane passed on this exact wheel, in full and without unlisted skips."""
    require(lanes.keys() == LANES.keys(), "Wrong set of tested lanes")
    for name, row in lanes.items():
        require(
            row.keys() == {"lane", "wheel_sha256", "cases", "passed", "skipped"}
            and row["lane"] == name,
            f"Invalid {name} report",
        )
        require(row["wheel_sha256"] == wheel_sha, f"{name} tested another wheel")
        require(
            all(is_count(row[key]) for key in ("cases", "passed", "skipped"))
            and row["passed"] > 0
            and row["cases"] == row["passed"] + row["skipped"]
            and row["cases"] == LANES[name].get("cases", row["cases"]),
            f"Invalid {name} coverage",
        )
        require(
            row["skipped"] == 0 or LANES[name].get("skips"),
            f"{name} skipped cases",
        )
    return lanes


def read_lanes(reports, wheel_sha):
    files = {path.name: path for path in reports.iterdir()}
    require(
        files.keys() == {f"{lane}.json" for lane in LANES}, "Wrong set of lane reports"
    )
    lanes = {name: json.loads(files[f"{name}.json"].read_text()) for name in LANES}
    return check_lanes(lanes, wheel_sha)


def same_repo(repo, identity):
    return (repo["id"], repo["full_name"]) == (
        identity["repository_id"],
        identity["repository"],
    )


def producer_id(run, identity, workflow_id):
    branch = branch_for(identity["version"])
    allowed_paths = {
        WORKFLOW,
        f"{WORKFLOW}@{branch}",
        f"{WORKFLOW}@refs/heads/{branch}",
    }
    require(
        run["workflow_id"] == workflow_id and run["path"] in allowed_paths,
        "Wrong producer workflow",
    )
    require(
        same_repo(run["repository"], identity)
        and same_repo(run["head_repository"], identity),
        "Wrong producer repository",
    )
    require(
        (run["event"], run["head_branch"], run["head_sha"])
        == ("push", branch, identity["commit"]),
        "Wrong producer event, ref or commit",
    )
    require(
        (run["status"], run["conclusion"]) == ("completed", "success"),
        "Producer attempt has not completed successfully",
    )
    run_id, attempt = run["id"], run["run_attempt"]
    require(
        all(type(value) is int and value > 0 for value in (run_id, attempt)),
        "Invalid producer run or attempt",
    )
    return run_id, attempt


def check_jobs(response, identity):
    """Require the exact job set. A partial rerun keeps earlier successes, and
    GitHub lists those again under the newer attempt."""
    rows = response["jobs"]
    require(
        response["total_count"] == len(rows)
        and sorted(row["name"] for row in rows) == sorted(JOBS),
        "Wrong set of producer jobs",
    )
    for row in rows:
        require(
            (row["run_id"], row["run_attempt"], row["head_sha"])
            == (identity["run_id"], identity["run_attempt"], identity["commit"]),
            f"Job {row['name']} belongs to another run",
        )
        require(
            (row["status"], row["conclusion"]) == ("completed", "success"),
            f"Required job {row['name']} did not succeed",
        )


def one(response, key):
    rows = response[key]
    require(
        response["total_count"] == 1 and len(rows) == 1, f"Expected exactly one {key}"
    )
    return rows[0]


def select_artifact(artifact, identity):
    require(artifact["expired"] is False, "Qualified release artifact expired")
    require(
        artifact["name"] == artifact_name(identity["run_attempt"]),
        "Wrong artifact attempt",
    )
    run = artifact["workflow_run"]
    require(
        (
            run["id"],
            run["repository_id"],
            run["head_repository_id"],
            run["head_branch"],
            run["head_sha"],
        )
        == (
            identity["run_id"],
            identity["repository_id"],
            identity["repository_id"],
            branch_for(identity["version"]),
            identity["commit"],
        ),
        "Qualified release artifact belongs to another run",
    )
    digest = artifact["digest"]
    require(
        isinstance(digest, str)
        and digest.startswith("sha256:")
        and is_digest(digest[7:]),
        "Qualified artifact has no SHA-256 digest",
    )
    require(type(artifact["id"]) is int and artifact["id"] > 0, "Wrong artifact ID")
    return artifact["id"], digest[7:]


def unique_fields(pairs):
    result = {}
    for name, value in pairs:
        require(name not in result, f"Duplicate manifest field {name}")
        result[name] = value
    return result


def validate_manifest(manifest, identity):
    require(
        manifest.keys() == identity.keys() | {"archives", "lanes"}
        and all(
            type(manifest[field]) is type(value) and manifest[field] == value
            for field, value in identity.items()
        ),
        "Qualification manifest has the wrong identity",
    )
    archives = manifest["archives"]
    wheel, sdist = names(identity["version"])
    require(archives.keys() == {wheel, sdist}, "Invalid manifest file set")
    require(
        all(is_digest(digest) for digest in archives.values()),
        "Unfrozen archive digest",
    )
    check_lanes(manifest["lanes"], archives[wheel])
    return archives


def checked_bundle(raw, expected_digest, identity):
    require(sha256(raw) == expected_digest, "Qualified Actions archive digest mismatch")
    with ZipFile(io.BytesIO(raw)) as bundle:
        members = (*names(identity["version"]), MANIFEST)
        require(
            sorted(bundle.namelist()) == sorted(members), "Invalid qualification bundle"
        )
        manifest = json.loads(bundle.read(MANIFEST), object_pairs_hook=unique_fields)
        expected = validate_manifest(manifest, identity)
        files = {name: bundle.read(name) for name in expected}
    require(
        {name: sha256(data) for name, data in files.items()} == expected,
        "Qualified distribution digest mismatch",
    )
    return files


def fetch_github(env, path, *, archive=False):
    request = Request(f"https://api.github.com/repos/{env['GITHUB_REPOSITORY']}{path}")
    # Artifact downloads redirect to short-lived object storage. Send the
    # repository token only on the initial GitHub API request.
    request.add_unredirected_header("Authorization", f"Bearer {env['GH_TOKEN']}")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    request.add_header("Accept", "application/vnd.github+json")
    with urlopen(request, timeout=60) as response:
        return response.read() if archive else json.load(response)


def resolve_bundle(identity, fetch):
    workflow = fetch(f"/actions/workflows/{Path(WORKFLOW).name}")
    require(workflow["path"] == WORKFLOW, "Wrong registered producer workflow")
    workflow_id = workflow["id"]
    query = urlencode(
        {
            "branch": branch_for(identity["version"]),
            "event": "push",
            "head_sha": identity["commit"],
            "per_page": 100,
        }
    )
    runs = f"/actions/workflows/{workflow_id}/runs?{query}"
    run_id, attempt = producer_id(
        one(fetch(runs), "workflow_runs"), identity, workflow_id
    )
    identity = {**identity, "run_id": run_id, "run_attempt": attempt}
    check_jobs(
        fetch(f"/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"), identity
    )
    query = urlencode({"name": artifact_name(attempt), "per_page": 100})
    artifact = one(fetch(f"/actions/runs/{run_id}/artifacts?{query}"), "artifacts")
    artifact_id, digest = select_artifact(artifact, identity)
    files = checked_bundle(
        fetch(f"/actions/artifacts/{artifact_id}/zip", archive=True), digest, identity
    )
    # Re-read the selection in case a rerun or a second push started during download.
    require(
        producer_id(one(fetch(runs), "workflow_runs"), identity, workflow_id)
        == (run_id, attempt),
        "Producer attempt changed during validation",
    )
    print(
        f"Qualified CI run {run_id} attempt {attempt}, "
        f"artifact {artifact_id} (sha256:{digest})"
    )
    return files


# ---- commands ------------------------------------------------------------------


def audit(version, inputs, reports):
    """Recheck the built bytes and every lane's report on them."""
    approved = archive_hashes(inputs / "dist", version)
    require(
        json.loads((inputs / "archives.json").read_text()) == approved,
        "Build changed after preparation",
    )
    return approved, read_lanes(reports, approved[names(version)[0]])


def pack(version, inputs, reports, output):
    identity = release_context(os.environ, version)
    identity["run_id"] = int(os.environ["GITHUB_RUN_ID"])
    identity["run_attempt"] = int(os.environ["GITHUB_RUN_ATTEMPT"])
    approved, lanes = audit(version, inputs, reports)
    manifest = {**identity, "archives": approved, "lanes": lanes}
    validate_manifest(manifest, identity)
    output.mkdir()
    for name in approved:
        shutil.copyfile(inputs / "dist" / name, output / name)
    (output / MANIFEST).write_text(
        json.dumps(manifest, sort_keys=True, indent=2) + "\n"
    )


def resolve(version, output):
    env = os.environ
    identity = release_context(env, version, publishing=True)
    files = resolve_bundle(
        identity, lambda *args, **kwargs: fetch_github(env, *args, **kwargs)
    )
    output.mkdir()
    for name, data in files.items():
        (output / name).write_bytes(data)
    with Path(env["GITHUB_OUTPUT"]).open("a") as stream:
        wheel, sdist = names(version)
        for key, value in {
            "wheel": wheel,
            "sdist": sdist,
            "wheel_sha": sha256(files[wheel]),
            "sdist_sha": sha256(files[sdist]),
        }.items():
            print(f"{key}={value}", file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, fields in {
        "version": (),
        "candidate": (),
        "upstream": (),
        "hashes": ("dist",),
        "audit": ("inputs", "reports"),
        "pack": ("inputs", "reports", "output"),
        "resolve": ("output",),
    }.items():
        command = commands.add_parser(name)
        for field in fields:
            command.add_argument(field, type=Path)
    args = parser.parse_args()
    version = package_version()
    if args.command == "version":
        print(version)
    elif args.command == "candidate":
        candidate = (
            version_parts(version) >= MIN_RELEASE
            and os.environ["GITHUB_EVENT_NAME"] == "push"
            and os.environ["GITHUB_REF"] == f"refs/heads/{branch_for(version)}"
        )
        print(f"candidate={str(candidate).lower()}")
    elif args.command == "upstream":
        project = tomllib.loads(Path("pyproject.toml").read_text())
        lock = tomllib.loads(Path("uv.lock").read_text())
        wheels = check_lock(project, lock)
        check_public(wheels, fetch_public)
        print(json.dumps({name: row[2] for name, row in wheels.items()}))
    elif args.command == "hashes":
        print(json.dumps(archive_hashes(args.dist, version), sort_keys=True))
    elif args.command == "audit":
        approved, lanes = audit(version, args.inputs, args.reports)
        print(json.dumps({"archives": approved, "lanes": lanes}, indent=2))
    elif args.command == "pack":
        pack(version, args.inputs, args.reports, args.output)
    elif args.command == "resolve":
        resolve(version, args.output)


if __name__ == "__main__":
    main()
