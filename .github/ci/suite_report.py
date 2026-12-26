"""Prove that a CI lane ran its complete suite against the exact built wheel.

A lane passes only if every test function in its files ran, every skip is one
listed here, and the installed package has the wheel's exact bytes. A missing
browser, an uncollected module or a new skip therefore fails the lane.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.metadata
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
OUTCOMES = {"skipped", "failure", "error"}
PROCESS = "tests.foundation.test_process"
NATIVE_CASES = {
    (PROCESS, "test_native_birth_is_stable_and_microsecond_precision"),
    (PROCESS, "test_refusal_never_signals"),
    (PROCESS, "test_observation_failure_at_deadline_is_not_exit"),
    (PROCESS, "test_stop_timeout_is_not_success"),
}
BROWSER = "the optional browser extra is not installed"
MCP = "the optional MCP profile is not installed"
TMUX = ("tests.providers.test_tmux_real", "pinned stock tmux is not installed")
NATIVE = (PROCESS, "native daemon identity is qualified on macOS only")

# Each lane names its files, the modules another lane must run instead, and the
# remaining skips it may report as (module, reason). `cases` is the exact number of
# results, including every parameter combination; update it with the tests.
LANES = {
    "linux": {
        "paths": ("tests",),
        "elsewhere": {"tests.browser": BROWSER, "tests.mcp": MCP},
        "skips": (TMUX, NATIVE),
    },
    "browser": {"paths": ("tests/browser",), "cases": 46},
    "macos": {
        "paths": ("tests",),
        "elsewhere": {"tests.browser": BROWSER},
        "skips": (TMUX,),
    },
    "macos-mcp-3.13": {"paths": ("tests/mcp", "tests/foundation/test_packaging.py")},
    "macos-native": {"only": NATIVE_CASES, "cases": 6},
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def within(module, package):
    return module == package or module.startswith(package + ".")


def expected_cases(lane, root=ROOT):
    """Read test functions from source, so a failed import cannot hide them."""
    config = LANES[lane]
    if "only" in config:
        return set(config["only"])
    cases = set()
    for item in config["paths"]:
        path = root / item
        files = sorted(path.rglob("test_*.py")) if path.is_dir() else [path]
        require(files, f"No test files under {item}")
        for file in files:
            module = ".".join(file.relative_to(root).with_suffix("").parts)
            if any(within(module, other) for other in config.get("elsewhere", {})):
                continue
            for node in ast.parse(file.read_text()).body:
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    if node.name.startswith("test"):
                        cases.add((module, node.name))
                elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                    raise ValueError(f"Test classes are not supported: {module}")
    require(cases, f"No expected cases for {lane}")
    return cases


def check_report(lane, report, root=ROOT):
    config = LANES[lane]
    seen, ids = set(), set()
    passed = skipped = 0
    for case in ET.parse(report).getroot().iter("testcase"):
        module, name = case.get("classname", ""), case.get("name", "")
        label = f"{module}::{name}"
        require((module, name) not in ids, f"Duplicate result {label}")
        ids.add((module, name))
        outcomes = [child for child in case if child.tag in OUTCOMES]
        function = (module, name.split("[", 1)[0])
        if not outcomes:
            passed += 1
            seen.add(function)
            continue
        require(
            [child.tag for child in outcomes] == ["skipped"],
            f"Unexpected outcome for {label}",
        )
        kind, message = outcomes[0].get("type"), outcomes[0].get("message", "")
        reason = f"{message} {outcomes[0].text or ''}"
        # pytest reports a skipped folder or module by name, without a class.
        # Another lane must then run it; single skips need their own entry.
        if not module and message == "collection skipped":
            allowed = config.get("elsewhere", {}).get(name)
            require(allowed and allowed in reason, f"Uncollected in {lane}: {reason}")
            continue
        require(
            kind == "pytest.skip"
            and any(
                module == where and why in reason
                for where, why in config.get("skips", ())
            ),
            f"Unexpected skip in {lane}: {label}: {reason}",
        )
        skipped += 1
        seen.add(function)
    missing = expected_cases(lane, root) - seen
    require(not missing, f"{lane} did not run {sorted(missing)}")
    require(passed > 0, f"{lane} passed nothing")
    require(
        config.get("cases", passed + skipped) == passed + skipped,
        f"{lane} ran {passed + skipped} cases, not {config.get('cases')}",
    )
    return {"cases": passed + skipped, "passed": passed, "skipped": skipped}


def check_installed(wheel):
    """Require the installed package to hold exactly the wheel's files."""
    site = Path(str(importlib.metadata.distribution("millrace-os").locate_file("")))
    with ZipFile(wheel) as archive:
        expected = {
            name: archive.read(name)
            for name in archive.namelist()
            if name.startswith("millrace_os/") and not name.endswith("/")
        }
    package = site / "millrace_os"
    actual = {
        path.relative_to(site).as_posix(): path.read_bytes()
        for path in package.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    require(expected and actual == expected, "Installed package differs from the wheel")


def one_wheel(dist):
    (wheel,) = dist.glob("*.whl")
    return wheel


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane", choices=LANES)
    parser.add_argument("dist", type=Path)
    parser.add_argument("report", type=Path, help="pytest JUnit report")
    parser.add_argument("output", type=Path, help="folder for the lane summary")
    args = parser.parse_args()
    wheel = one_wheel(args.dist)
    check_installed(wheel)
    summary = {
        "lane": args.lane,
        "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
        **check_report(args.lane, args.report),
    }
    args.output.mkdir(exist_ok=True)
    text = json.dumps(summary, sort_keys=True)
    (args.output / f"{args.lane}.json").write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
