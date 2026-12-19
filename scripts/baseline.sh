#!/usr/bin/env bash
# Reproducible per-stage timing baseline for one git rev.
#
#   scripts/baseline.sh <git-rev> <country>...      countries: england ireland netherlands france
#
# - checks out <git-rev> in a temp git worktree (removed on exit)
# - runs with AEQUITAS_DATA_DIR=<tmp>/data, a fresh dir: the repo's data/ is never written
# - raw/ comes from the repo's data/raw. Default RAW_MODE=clone: copy-on-write clone
#   (cp -c, APFS) so pipeline caches/manifests written next to raw files stay in the temp dir.
#   RAW_MODE=symlink links raw/ directly: faster, but pipelines may write caches INTO the repo's data/raw.
# - ireland/netherlands/france run with --skip-download; england runs `run` (never downloads)
# - copies timing JSONs + full logs to docs/perf/baseline-<short-rev>/
#   (revs without StageTimer: durations are parsed from the log by scripts/parse_stage_times.py)
#
# Env: RAW_MODE=clone|symlink  KEEP_TMP=1 (skip cleanup, for debugging)  UV_CACHE_DIR (honoured)

set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "usage: $0 <git-rev> <country>..." >&2
  exit 2
fi

REV="$1"; shift
COUNTRIES=("$@")
for c in "${COUNTRIES[@]}"; do
  case "$c" in
    england|ireland|netherlands|france) ;;
    *) echo "unknown country: $c" >&2; exit 2 ;;
  esac
done

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RAW_SRC="$REPO/data/raw"
RAW_MODE="${RAW_MODE:-clone}"
[ -d "$RAW_SRC" ] || { echo "missing $RAW_SRC" >&2; exit 1; }

FULL_REV="$(git -C "$REPO" rev-parse --verify "$REV^{commit}")"
SHORT_REV="$(git -C "$REPO" rev-parse --short=10 "$FULL_REV")"
OUT="$REPO/docs/perf/baseline-$SHORT_REV"

TMP="$(mktemp -d "${TMPDIR:-/tmp}/aequitas-baseline.XXXXXX")"
WT="$TMP/wt"
DATA="$TMP/data"
WT_ADDED=0

cleanup() {
  local rc=$?
  if [ "${KEEP_TMP:-0}" = "1" ]; then
    echo "KEEP_TMP=1: leaving $TMP (worktree registered: $WT_ADDED)" >&2
    return $rc
  fi
  if [ "$WT_ADDED" = "1" ]; then
    git -C "$REPO" worktree remove --force "$WT" >/dev/null 2>&1 || true
  fi
  git -C "$REPO" worktree prune >/dev/null 2>&1 || true
  # rm -rf does not follow symlinks, so a symlinked raw/ is only unlinked.
  rm -rf "$TMP"
  return $rc
}
trap cleanup EXIT INT TERM

git -C "$REPO" worktree add --detach "$WT" "$FULL_REV" >/dev/null
WT_ADDED=1

mkdir -p "$DATA"
case "$RAW_MODE" in
  clone)
    cp -cR "$RAW_SRC" "$DATA/raw" || {
      echo "cp -c (clone) failed; use RAW_MODE=symlink (pipelines may then write caches into $RAW_SRC)" >&2
      exit 1
    }
    ;;
  symlink) ln -s "$RAW_SRC" "$DATA/raw" ;;
  *) echo "RAW_MODE must be clone|symlink" >&2; exit 2 ;;
esac

mkdir -p "$OUT"
{
  echo "rev: $FULL_REV"
  echo "countries: ${COUNTRIES[*]}"
  echo "raw_mode: $RAW_MODE"
  echo "started_utc: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "host: $(uname -srm)"
} > "$OUT/meta.txt"

# Use the repo's existing venv (no sync); the worktree's src shadows the editable install.
export UV_PROJECT_ENVIRONMENT="${UV_PROJECT_ENVIRONMENT:-$REPO/.venv}"
export PYTHONPATH="$WT/src"
export AEQUITAS_DATA_DIR="$DATA"

run_cli() {
  (cd "$WT" && uv run --no-sync python -c 'from aequitas.pipeline.cli import main; main()' "$@")
}

FAILED=0
for c in "${COUNTRIES[@]}"; do
  LOG="$OUT/$c.log"
  case "$c" in
    england) ARGS=(run) ;;
    *) ARGS=("$c" --skip-download) ;;
  esac
  echo "== $c: ${ARGS[*]} (log: $LOG)"
  set +e
  run_cli "${ARGS[@]}" 2>&1 | tee "$LOG"
  rc=${PIPESTATUS[0]}
  set -e
  echo "exit_code: $c $rc" >> "$OUT/meta.txt"
  [ "$rc" -eq 0 ] || FAILED=1

  found=0
  for f in "$DATA"/logs/timings/"$c"-*.json; do
    [ -e "$f" ] || continue
    cp "$f" "$OUT/"
    found=1
  done
  if [ "$found" = "0" ]; then
    python3 -I "$REPO/scripts/parse_stage_times.py" --country "$c" --log "$LOG" --out "$OUT/$c-parsed.json" \
      || echo "parse failed for $c" >&2
  fi
done

echo "baseline written to $OUT"
exit "$FAILED"
