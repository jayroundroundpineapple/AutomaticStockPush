#!/usr/bin/env bash
# Persist this market's journal before contacting a notification service.
set -euo pipefail
market=$1
branch=${GITHUB_REF_NAME:-$(git branch --show-current)}
git check-ref-format --branch "$branch" >/dev/null
shopt -s nullglob
case "$market" in
  cn) files=(state/cn_*.json state/watchlist-scan-cn.json reports/cn_latest.md) ;;
  us) files=(state/us_*.json state/sec_*.json state/seen_accessions.json state/vix_state.json
             state/etf_holdings_prev.json state/watchlist-scan-us.json state/market_radar.json
             state/market_radar_state.json reports/latest.md) ;;
  dca) files=(state/dca_*.json reports/dca_latest.md) ;;
  *) exit 2 ;;
esac
files+=("state/outbox/$market" "reports/$market")
paths=()
for file in "${files[@]}"; do
  if [[ -e "$file" ]]; then paths+=("$file"); fi
done
if (( ${#paths[@]} )); then
  git add -- "${paths[@]}"
  if ! git diff --cached --quiet -- "${paths[@]}"; then
    git -c user.name=autopush-bot -c user.email=autopush-bot@users.noreply.github.com \
      commit --only -m "chore($market): checkpoint scanner and delivery receipts" -- "${paths[@]}"
  fi
fi
for attempt in 1 2 3 4; do
  git fetch --quiet origin "refs/heads/$branch"
  base=$(git merge-base HEAD FETCH_HEAD)
  domain=("state/outbox/$market" "reports/$market" "state/${market}_*.json" "state/watchlist-scan-$market.json")
  case "$market" in
    us) domain+=(state/seen_accessions.json 'state/sec_*.json' state/vix_state.json state/etf_holdings_prev.json state/market_radar.json state/market_radar_state.json reports/latest.md) ;;
    cn) domain+=(reports/cn_latest.md) ;;
    dca) domain+=(reports/dca_latest.md) ;;
  esac
  if ! git diff --quiet "$base" FETCH_HEAD -- "${domain[@]}"; then
    echo "::error::同一市场（$market）的远端状态已更新，本轮结果不写回以免重复投递；请等下一轮重新采集" >&2
    echo "同一市场的远端状态已更新，请从最新版本重新采集或恢复投递" >&2
    exit 1
  fi
  if ! git -c user.name=autopush-bot -c user.email=autopush-bot@users.noreply.github.com rebase FETCH_HEAD; then
    echo "::error::本地状态与远端发生冲突，rebase 失败；请检查 state/outbox/$market 是否有并发写入" >&2
    git rebase --abort >/dev/null 2>&1 || true
    exit 1
  fi
  if git push --quiet origin "HEAD:refs/heads/$branch"; then exit 0; fi
  sleep "$attempt"
done
exit 1
