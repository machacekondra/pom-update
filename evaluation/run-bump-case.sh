#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: $0 <40-character-commit>.json" >&2
  echo "Example: $0 0305beafdecb0b28f7c94264ed20cdc4e41ff067.json" >&2
}

if [[ $# -ne 1 ]]; then
  usage
  exit 2
fi

case_file=$1
if [[ "$case_file" == */* || "$case_file" != *.json ]]; then
  echo "Pass only the BUMP JSON filename, without a URL or directory." >&2
  usage
  exit 2
fi

commit=${case_file%.json}
if [[ ${#commit} -ne 40 || ! "$commit" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Expected a lowercase 40-character commit SHA followed by .json." >&2
  usage
  exit 2
fi

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_root=$(cd -- "$script_dir/.." && pwd)
python="$repo_root/.venv/bin/python"

if [[ ! -x "$python" ]]; then
  echo "The project virtual environment is missing. Create .venv and install the project first." >&2
  exit 1
fi
if ! command -v curl >/dev/null 2>&1; then
  echo "curl is required to download the BUMP case JSON." >&2
  exit 1
fi

temp_dir=$(mktemp -d "${TMPDIR:-/tmp}/update-workflow-case.XXXXXX")
cleanup() {
  rm -rf "$temp_dir"
}
trap cleanup EXIT

benchmark_dir="$temp_dir/benchmark"
mkdir -p "$benchmark_dir"
case_json="$benchmark_dir/$case_file"
case_url="https://raw.githubusercontent.com/chains-project/bump/main/data/benchmark/$case_file"

echo "Downloading $case_url"
curl -fsSL --retry 3 --connect-timeout 15 "$case_url" -o "$case_json"

"$python" - "$case_json" "$commit" <<'PY'
import json
import sys

path, expected_commit = sys.argv[1:]
try:
    with open(path, encoding="utf-8") as case_file:
        record = json.load(case_file)
except (OSError, json.JSONDecodeError) as error:
    print(f"Could not read the downloaded benchmark JSON: {error}", file=sys.stderr)
    sys.exit(1)

if record.get("breakingCommit") != expected_commit:
    print("The JSON breakingCommit does not match its filename.", file=sys.stderr)
    sys.exit(1)
if record.get("failureCategory") not in ("COMPILATION_FAILURE", "TEST_FAILURE"):
    category = record.get("failureCategory", "missing failureCategory")
    print(
        f"This batch runner accepts COMPILATION_FAILURE and TEST_FAILURE cases; got {category}.",
        file=sys.stderr,
    )
    sys.exit(1)

dependency = record.get("updatedDependency", {})
print(
    "Case: "
    f"{record.get('project', 'unknown project')} — "
    f"{dependency.get('dependencyGroupID', '?')}:{dependency.get('dependencyArtifactID', '?')} "
    f"{dependency.get('previousVersion', '?')} -> {dependency.get('newVersion', '?')}"
)
PY

# The batch runner calls `docker` directly. Use Podman through a temporary
# Docker-compatible wrapper when Docker is not installed.
if ! command -v docker >/dev/null 2>&1; then
  podman_bin=$(command -v podman || true)
  if [[ -z "$podman_bin" ]]; then
    echo "Neither Docker nor Podman was found in PATH." >&2
    exit 1
  fi

  docker_bin_dir="$temp_dir/docker-bin"
  mkdir -p "$docker_bin_dir"
  export PODMAN_BIN="$podman_bin"
  printf '%s\n' '#!/bin/sh' 'exec "$PODMAN_BIN" "$@"' > "$docker_bin_dir/docker"
  chmod +x "$docker_bin_dir/docker"
  export PATH="$docker_bin_dir:$PATH"
fi

run_id="$(date +%Y%m%d-%H%M%S)-$$"
projects_path="$repo_root/projects/single-case-$commit-$run_id"
output_path="$repo_root/output/single-case-$commit-$run_id"
java_exclusions="$temp_dir/java-version-exclusions.txt"
: > "$java_exclusions"

export BENCHMARK_PATH="$benchmark_dir"
export SPECIFIC_FILE="$commit"
export PROJECTS_PATH="$projects_path"
export OUTPUT_PATH="$output_path"
export JAVA_VERSION_INCOMPATIBILITY_FILE="$java_exclusions"
export BATCH_WORKERS="${BATCH_WORKERS:-1}"

echo "Running benchmark case $commit"
# Run from the repository root: the harness is not installed, so `-m` finds
# it via the working directory rather than site-packages.
cd "$repo_root"
"$python" -m evaluation.batch

echo "Benchmark output: $output_path"
echo "Project snapshot: $projects_path"
