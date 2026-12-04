#!/usr/bin/env bash
set -euo pipefail
market=$1
mode=$2
shift 2 || true
args=(--mode "$mode" --prepare-only "$@")

# GitHub 的 schedule 事件可能排队数十分钟到数小时，事件里带的 commit 会停留在触发那一刻。
# 若直接用过期提交采集，一来跑的是旧代码，二来 checkpoint.sh 会发现远端状态已更新并直接失败。
# 所以在采集前先把工作区对齐到分支最新提交（仅当 HEAD 是其祖先时，避免丢掉本地提交）。
sync_to_latest() {
  local branch="${GITHUB_REF_NAME:-}"
  if [[ -z "$branch" ]]; then
    branch=$(git branch --show-current 2>/dev/null || true)
  fi
  [[ -n "$branch" ]] || return 0
  git fetch --quiet origin "refs/heads/$branch" 2>/dev/null || return 0
  git merge-base --is-ancestor HEAD FETCH_HEAD 2>/dev/null || return 0
  if git diff --quiet HEAD FETCH_HEAD -- src scripts config .github 2>/dev/null; then
    if ! git diff --quiet HEAD FETCH_HEAD 2>/dev/null; then
      echo "::warning::检出提交已过期（调度延迟），仅状态变动，同步到 $branch 最新版本"
      git reset --hard --quiet FETCH_HEAD
    fi
    return 0
  fi
  echo "::warning::检出提交已过期（调度延迟），代码已更新，切换到 $branch 最新版本后重新采集"
  git reset --hard --quiet FETCH_HEAD
}
sync_to_latest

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
