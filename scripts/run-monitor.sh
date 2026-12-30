#!/usr/bin/env bash
set -euo pipefail
market=$1
mode=$2
shift 2
args=(--mode "$mode" --prepare-only "$@")
case "$market" in
  us) module=src.main; args+=(--lookback-days "${LOOKBACK_DAYS:-3}") ;;
  cn) module=src.cn_main ;;
  dca) module=src.dca_monitor ;;
  *) echo "未知市场 $market" >&2; exit 2 ;;
esac

# Preview must never touch the index, fetch refs, commit state or drain an existing queue.
preview=${PREVIEW:-false}
ai=false
for arg in "$@"; do
  case "$arg" in
    --dry-run|--no-save-state|--ignore-seen) preview=true ;;
    --require-ai) ai=true ;;
  esac
done
if [[ "$preview" == true ]]; then
  if [[ "$market" != dca ]]; then
    args+=(--ignore-seen)
    if [[ "$ai" != true ]]; then args+=(--no-llm); fi
  fi
  exec python -m "$module" "${args[@]}" --dry-run
fi

# Scheduled checkouts may lag while queued. Only fast-forward a clean CI checkout.
if [[ -n "$(git status --porcelain)" ]]; then
  echo "有未提交改动，停止同步和投递。可用 PREVIEW=true 只读预览。" >&2
  exit 1
fi
if [[ "${GITHUB_ACTIONS:-}" == true ]]; then
  branch=${GITHUB_REF_NAME:-$(git branch --show-current)}
  git check-ref-format --branch "$branch" >/dev/null
  git fetch --quiet origin "refs/heads/$branch"
  git merge --ff-only --quiet FETCH_HEAD
fi
python -m "$module" "${args[@]}"
bash scripts/checkpoint.sh "$market"
python -m src.delivery "$market" --send --git-checkpoint
