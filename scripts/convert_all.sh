#!/usr/bin/env bash
# Convert every downloaded model/variable pair into the default lead layout.
# Run from the repository root, after scripts/download_all.sh.
#
# The default prometeo layout is:
#   X = one field per lead (1-6), all targeting the current month
#   Z = one single field for the current month
# Outputs go to output/<model>/ automatically.
#
# Examples:
#   ./scripts/convert_all.sh
#   MODELS="ecmwf" VARIABLES="t2m" ./scripts/convert_all.sh
#   REGION=colombia OUTPUT_ROOT=./data ./scripts/convert_all.sh

set -euo pipefail

PYTHON="${PYTHON:-python3}"
MODELS="${MODELS:-ecmwf ukmo eccc}"
VARIABLES="${VARIABLES:-t2m tprate u10 v10 msnsrf}"
REGION="${REGION:-global}"
LEADS="${LEADS:-1-6}"
DEST="${DEST:-.}"
OUTPUT_ROOT="${OUTPUT_ROOT:-output}"

[[ -f prometeo ]] || { echo "Run from the ProMeteo repository root." >&2; exit 1; }

failures=()
for model in $MODELS; do
  mkdir -p "$OUTPUT_ROOT/$model"
  for variable in $VARIABLES; do
    echo
    echo "==> convert $model / $variable (region=$REGION, leads=$LEADS)"
    if ! "$PYTHON" prometeo convert \
        --model "$model" \
        --variables "$variable" \
        --leads "$LEADS" \
        --region "$REGION" \
        --dest "$DEST" \
        --output-dir "$OUTPUT_ROOT/$model"; then
      echo "FAILED: convert $model / $variable" >&2
      failures+=("convert/$model/$variable")
    fi
  done
done

echo
if (( ${#failures[@]} > 0 )); then
  echo "Finished with failures:" >&2
  printf '  - %s\n' "${failures[@]}" >&2
  exit 1
fi
echo "All conversions completed."
