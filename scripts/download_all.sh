#!/usr/bin/env bash
# Download every C3S model/variable pair (hindcast + forecast).
# Run from the repository root. Safe to rerun: valid cache entries are reused.
#
# Examples:
#   ./scripts/download_all.sh
#   MODELS="ecmwf" VARIABLES="t2m" REGION=global ./scripts/download_all.sh
#   DRY_RUN=1 ./scripts/download_all.sh
#   DEST=./data ./scripts/download_all.sh

set -euo pipefail

PYTHON="${PYTHON:-python3}"
MODELS="${MODELS:-ecmwf ukmo eccc}"
VARIABLES="${VARIABLES:-t2m tprate u10 v10 msnsrf}"
REGION="${REGION:-global}"
LEADS="${LEADS:-1-6}"
DEST="${DEST:-.}"
TIMEOUT="${TIMEOUT:-600}"
RETRIES="${RETRIES:-5}"
DRY_RUN="${DRY_RUN:-0}"

[[ -f prometeo ]] || { echo "Run from the ProMeteo repository root." >&2; exit 1; }

if [[ "$REGION" == "global" ]]; then
  cat >&2 <<'WARN'
WARNING: a global download of all models and variables is very large
(hundreds of GB and many hours). Start small, for example:
  MODELS="ecmwf" VARIABLES="t2m" REGION="global" ./scripts/download_all.sh
WARN
fi

DRY_ARGS=()
[[ "$DRY_RUN" == "1" ]] && DRY_ARGS=(--dry-run)

failures=()
for model in $MODELS; do
  for variable in $VARIABLES; do
    echo
    echo "==> download $model / $variable (region=$REGION, leads=$LEADS)"
    if ! "$PYTHON" prometeo download \
        --model "$model" \
        --variables "$variable" \
        --only both \
        --leads "$LEADS" \
        --region "$REGION" \
        --dest "$DEST" \
        --timeout "$TIMEOUT" \
        --retries "$RETRIES" \
        ${DRY_ARGS[@]+"${DRY_ARGS[@]}"}; then
      echo "FAILED: download $model / $variable" >&2
      failures+=("download/$model/$variable")
    fi
  done
done

echo
if (( ${#failures[@]} > 0 )); then
  echo "Finished with failures:" >&2
  printf '  - %s\n' "${failures[@]}" >&2
  exit 1
fi

echo "All downloads completed."
for model in $MODELS; do
  [[ -d "$DEST/$model" ]] && du -sh "$DEST/$model" 2>/dev/null || true
done
