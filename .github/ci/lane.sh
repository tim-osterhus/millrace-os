#!/usr/bin/env bash
# Run one test lane against the prepared wheel, then prove it ran completely:
#   lane.sh LANE PYTHON INPUTS REPORTS "EXTRA ..." PYTEST_ARGUMENT...
# The dependencies come from the lock and Millrace OS from the prepared wheel.
set -euo pipefail
lane=$1 version=$2 inputs=$3 reports=$4 extras=$5
shift 5

export UV_PROJECT_ENVIRONMENT="$RUNNER_TEMP/env-$lane"
python="$UV_PROJECT_ENVIRONMENT/bin/python"
if [ -n "$extras" ]; then
  flags=(--extra dev)
  for extra in $extras; do flags+=(--extra "$extra"); done
  uv sync --frozen --no-install-project "${flags[@]}" --python "$version"
  uv pip install --python "$python" --no-deps "$inputs"/dist/*.whl
else
  # The base package alone, without any optional component.
  uv venv --python "$version" "$UV_PROJECT_ENVIRONMENT"
  uv pip install --python "$python" "$inputs"/dist/*.whl pytest==9.0.2
  "$python" -c 'import importlib.util as u; assert not any(map(u.find_spec, ("millrace", "millrace_plus", "mcp")))'
fi
if [ "$lane" = browser ]; then
  "$python" -m playwright install --with-deps --only-shell chromium
fi

report="$RUNNER_TEMP/$lane.xml"
env -u PYTHONPATH "$python" -m pytest -q -o pythonpath= --junitxml="$report" "$@"
"$python" .github/ci/suite_report.py "$lane" "$inputs/dist" "$report" "$reports"
