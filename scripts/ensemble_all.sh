#!/usr/bin/env bash
# Build the multi-model ensemble for every variable from the CPT files.
# Run from the repository root, after scripts/convert_all.sh.
#
# prometeo auto-detects the layout:
#   X = multi-field leads -> averages each lead independently
#   Z = single field       -> averages the target month
# The output is written to output/ensemble/ automatically.
#
# Examples:
#   ./scripts/ensemble_all.sh
#   MODELS="ecmwf ukmo" VARIABLES="t2m" ./scripts/ensemble_all.sh
#   PARTITIONS="x" ./scripts/ensemble_all.sh

set -euo pipefail
shopt -s nullglob

PYTHON="${PYTHON:-python3}"
MODELS="${MODELS:-ecmwf ukmo eccc}"
VARIABLES="${VARIABLES:-t2m tprate u10 v10 msnsrf}"
OUTPUT_ROOT="${OUTPUT_ROOT:-output}"
PARTITIONS="${PARTITIONS:-x z}"

[[ -f prometeo ]] || { echo "Run from the ProMeteo repository root." >&2; exit 1; }

failures=()
for variable in $VARIABLES; do
  for partition in $PARTITIONS; do
    inputs=()
    missing=0
    for model in $MODELS; do
      matches=("$OUTPUT_ROOT/$model/${model}_${variable}_${partition}_"*.cpt)
      if (( ${#matches[@]} == 0 )); then
        echo "MISSING: $model / $variable / $partition" >&2
        missing=1
        break
      fi
      # If several files match (e.g. old runs), use the newest.
      inputs+=("$(ls -1t "${matches[@]}" | sed -n '1p')")
    done

    if (( missing )); then
      failures+=("ensemble/$variable/$partition")
      continue
    fi

    joined=$(IFS=,; echo "${inputs[*]}")
    echo
    echo "==> ensemble $variable / $partition"
    if ! "$PYTHON" prometeo ensemble --inputs "$joined"; then
      echo "FAILED: ensemble $variable / $partition" >&2
      failures+=("ensemble/$variable/$partition")
    fi
  done
done

echo
if (( ${#failures[@]} > 0 )); then
  echo "Finished with failures:" >&2
  printf '  - %s\n' "${failures[@]}" >&2
  exit 1
fi
echo "All ensembles completed."
