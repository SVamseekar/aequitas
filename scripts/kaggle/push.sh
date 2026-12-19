#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 3 && $# -ne 4 ]] ||
   [[ $# -eq 3 && $1 != upload ]] ||
   [[ $# -eq 4 && ! $1 =~ ^(create|version|kernel|warehouse)$ ]]; then
  echo "Usage: $0 upload STAGE OWNER/DATASET" >&2
  echo "       $0 {create|version|kernel|warehouse} STAGE OWNER/DATASET OWNER/KERNEL" >&2
  exit 2
fi
mode=$1
stage=$(cd -- "$2" && pwd)
dataset=$3
kernel=${4:-}
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
for ref in "$dataset" ${kernel:+"$kernel"}; do
  if [[ ! $ref =~ ^[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9-]{2,45}$ ]]; then
    echo "Expected OWNER/SLUG with a 3–46 character slug: $ref" >&2
    exit 2
  fi
done
bundle_type=reach
if [[ -f "$stage/WAREHOUSE.json" ]]; then
  bundle_type=warehouse
fi
if [[ $mode == warehouse && $bundle_type != warehouse ]] ||
   [[ $bundle_type == warehouse && ! $mode =~ ^(warehouse|upload)$ ]]; then
  echo "Use warehouse or upload for a warehouse bundle, and the reach commands for reach bundles." >&2
  exit 2
fi

if [[ $mode == warehouse ]]; then
  temp=$(mktemp -d)
  trap 'rm -rf -- "$temp"' EXIT
  uv run --no-sync python -m scripts.kaggle.rerun prepare-warehouse \
    "$stage" "$dataset" "$kernel" "$temp/kernel"
fi

# Resolve staged paths and reject surprises before providing the folder to the CLI.
parts=$(uv run --no-sync python - "$stage" "$mode" <<'PY'
import hashlib
import re
import sys
from pathlib import Path

stage = Path(sys.argv[1])
expected = {Path("MANIFEST.sha256")}
parts = set()
for line in (stage / "MANIFEST.sha256").read_text().splitlines():
    digest, name = line.split("  ", 1)
    if name.startswith("shared/"):
        continue  # lives in an already-uploaded dataset
    if not re.fullmatch(r"(?:part-[0-9]{2}/)?[A-Za-z0-9_-][A-Za-z0-9_.-]*", name):
        raise SystemExit(f"Invalid manifest path: {name}")
    relative = Path(name)
    if len(relative.parts) == 2:
        parts.add(relative.parts[0])
    target = stage / relative
    if not target.is_file():
        raise SystemExit(f"Missing staged file: {relative}")
    if sys.argv[2] in {"upload", "warehouse"}:
        with target.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise SystemExit(f"Staged file changed: {relative}")
    expected.add(relative)
for folder in (stage, *(stage / part for part in parts)):
    for path in folder.iterdir():
        if path.relative_to(stage) not in expected and path.name not in parts:
            if path.name == "dataset-metadata.json" and not path.is_symlink():
                continue
            raise SystemExit(f"Unexpected staged entry: {path}")
print(" ".join(sorted(parts)))
PY
)

folders=("$stage")
datasets=("$dataset")
for part in $parts; do
  folders+=("$stage/$part")
  datasets+=("$dataset-p${part#part-}")
done

dataset_state() {
  kaggle datasets status "$1" --format json
}

wait_for_dataset() {
  local ref=$1 minimum=$2 response state current
  for ((attempt = 0; attempt < 120; attempt++)); do
    if response=$(dataset_state "$ref"); then
      read -r state current <<< "$(uv run --no-sync python -c \
        'import json, sys; d = json.load(sys.stdin); print(d["status"], d["current_version_number"])' \
        <<< "$response")"
      echo "$ref $state (version $current)"
      case "$state" in
        ready) if (( current >= minimum )); then return 0; fi ;;
        error|failed) return 1 ;;
      esac
    fi
    sleep 15
  done
  echo "Timed out waiting for $ref" >&2
  return 1
}

for i in "${!datasets[@]}"; do
  ref=${datasets[$i]}
  folder=${folders[$i]}
  minimum=1
  case "$mode" in
    create|version|upload|warehouse)
      uv run --no-sync python - "$folder" "$ref" "$bundle_type" <<'PY'
import json
import sys
from pathlib import Path

folder, ref, bundle_type = sys.argv[1:]
metadata = {
    "id": ref,
    "title": (f"France {bundle_type} " + ref.split("/")[1])[:50],
    "description": "Private Aequitas inputs. Source files retain their original terms.",
    "licenses": [{"name": "other"}],
}
(Path(folder) / "dataset-metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
PY
      if [[ $mode != version ]]; then
        response=$(kaggle datasets create -p "$folder" --dir-mode skip --keep-tabular)
        printf '%s\n' "$response"
        if [[ $response == *"Dataset creation error:"* ]]; then
          exit 1
        fi
      else
        current=$(dataset_state "$ref" | uv run --no-sync python -c \
          'import json, sys; print(json.load(sys.stdin)["current_version_number"])')
        minimum=$(( current + 1 ))
        kaggle datasets version -p "$folder" --dir-mode skip --keep-tabular -m "France reach inputs"
      fi
      ;;
  esac
  wait_for_dataset "$ref" "$minimum"
done

if [[ $mode == upload ]]; then
  exit 0
fi

if [[ $mode == warehouse ]]; then
  response=$(kaggle kernels push -p "$temp/kernel" --timeout 43200)
  printf '%s\n' "$response"
  if [[ $response != *"successfully pushed"* || $response == *"not valid dataset sources"* ]]; then
    exit 1
  fi
  printf 'Poll: kaggle kernels status %s\nFetch: kaggle kernels output %s -p ./kaggle-results\n' \
    "$kernel" "$kernel"
  exit 0
fi

temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
if [[ -n ${REGIONS_OVERRIDE:-} ]]; then
  sed "s/^REGIONS_OVERRIDE: list\[str\] | None = None.*/REGIONS_OVERRIDE = ${REGIONS_OVERRIDE}/" \
    "$script_dir/kernel/run_reach.py" > "$temp/run_reach.py"
  grep -q "^REGIONS_OVERRIDE = \[" "$temp/run_reach.py" || { echo "override not applied" >&2; exit 3; }
else
  ln -s "$script_dir/kernel/run_reach.py" "$temp/run_reach.py"
fi
uv run --no-sync python - "$script_dir/kernel/kernel-metadata.json" "$temp" "$kernel" \
  "${datasets[@]}" ${EXTRA_DATASETS:-} <<'PY'
import json
import sys
from pathlib import Path

template, folder, kernel, *datasets = sys.argv[1:]
metadata = json.loads(Path(template).read_text())
metadata.update(id=kernel, title=kernel.split("/")[1].replace("-", " "), dataset_sources=datasets)
(Path(folder) / "kernel-metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
PY
kaggle kernels push -p "$temp"
printf 'Poll: kaggle kernels status %s\nFetch: kaggle kernels output %s -p ./kaggle-results\n' \
  "$kernel" "$kernel"
