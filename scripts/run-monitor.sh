#!/usr/bin/env bash
set -euo pipefail
market=$1
mode=$2
args=(--mode "$mode" --prepare-only)
if [[ "$market" == us ]]; then
  args+=(--lookback-days "$LOOKBACK_DAYS")
  module=src.main
elif [[ "$market" == cn ]]; then
  module=src.cn_main
else
  module=src.dca_monitor
fi
if [[ "${PREVIEW:-false}" == true ]]; then
  args+=(--dry-run)
  if [[ "$market" != dca ]]; then args+=(--ignore-seen --no-llm); fi
  python -m "$module" "${args[@]}"
  exit 0
fi
python -m "$module" "${args[@]}"
bash scripts/checkpoint.sh "$market"
python -m src.delivery "$market" --send --git-checkpoint
