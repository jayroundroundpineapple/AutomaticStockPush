#!/usr/bin/env bash
# AutoPush 常驻部署自检（macOS）
#
# 一次性检查：电源设置、时间同步、launchd 进程、主节点心跳、日志体积，输出红绿灯。
# 不修改任何系统设置，纯只读检查。
#
# 用法：
#   bash scripts/check-deploy.sh
#   bash scripts/check-deploy.sh --stale-minutes 15 --log-max-mb 50
#   bash scripts/check-deploy.sh --db state/saas_local.db   # 检查本地 SQLite 而非 Supabase
#
# 退出码：0 = 全部通过（可能有警告）；1 = 有致命项
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR" || exit 1

PLIST_LABEL="com.autopush.cn-intraday"
PLIST_PATH="$HOME/Library/LaunchAgents/${PLIST_LABEL}.plist"
LOG_DIR="$ROOT_DIR/logs"
STALE_MINUTES=15
LOG_MAX_MB=50
MARKET="cn"
DB_PATH=""

while [ $# -gt 0 ]; do
  case "$1" in
    --stale-minutes) STALE_MINUTES="${2:-15}"; shift 2 ;;
    --log-max-mb)    LOG_MAX_MB="${2:-50}";    shift 2 ;;
    --market)        MARKET="${2:-cn}";        shift 2 ;;
    --db)            DB_PATH="${2:-}";         shift 2 ;;
    -h|--help)
      sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

if [ -t 1 ] && [ "${NO_COLOR:-}" = "" ]; then
  C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_ERR=$'\033[31m'; C_DIM=$'\033[2m'; C_OFF=$'\033[0m'
else
  C_OK=""; C_WARN=""; C_ERR=""; C_DIM=""; C_OFF=""
fi

FAIL=0
WARN=0
ROWS=""

# row <级别> <检查项> <说明>
#   级别：ok / warn / fail / skip
row() {
  local level="$1" name="$2" detail="${3:-}"
  local icon color
  case "$level" in
    ok)   icon="[ OK ]"; color="$C_OK";;
    warn) icon="[WARN]"; color="$C_WARN"; WARN=$((WARN+1));;
    fail) icon="[FAIL]"; color="$C_ERR";  FAIL=$((FAIL+1));;
    *)    icon="[ -- ]"; color="$C_DIM";;
  esac
  ROWS="${ROWS}${color}${icon}${C_OFF} ${name}${detail:+  ${C_DIM}${detail}${C_OFF}}"$'\n'
}

echo
echo "AutoPush 部署自检  ·  $(date '+%Y-%m-%d %H:%M:%S %Z')"
echo "项目：$ROOT_DIR"
echo "主机：$(hostname -s 2>/dev/null || echo unknown)  系统：$(sw_vers -productVersion 2>/dev/null || uname -sr)  Python：$(python3 -V 2>&1 | awk '{print $2}')"
echo "----------------------------------------------------------------"

if [ "$(uname -s)" != "Darwin" ]; then
  row skip "平台" "非 macOS，跳过电源与 launchd 检查"
fi

# ---------------------------------------------------------------- 1. 电源
if [ "$(uname -s)" = "Darwin" ]; then
  PMSETA=$(pmset -g custom 2>/dev/null || pmset -g 2>/dev/null)
  if [ -z "$PMSETA" ]; then
    row warn "电源" "pmset 读取失败，无法判断"
  else
    # 只看 AC Power 段（Mac mini 无电池；笔记本合盖仍会睡，单独提示）
    AC_BLOCK=$(printf '%s\n' "$PMSETA" | awk '/^AC Power:/{f=1;next} /^Battery Power:/{f=0} f')
    [ -n "$AC_BLOCK" ] || AC_BLOCK="$PMSETA"

    pm_get() { printf '%s\n' "$AC_BLOCK" | awk -v k="$1" '$1==k{print $2; exit}'; }

    V_SLEEP=$(pm_get sleep)
    V_DISKSLEEP=$(pm_get disksleep)
    V_AUTORESTART=$(pm_get autorestart)
    V_WOMP=$(pm_get womp)

    if [ "$V_SLEEP" = "0" ]; then
      row ok "电源 sleep=0" "系统不会自动睡眠"
    else
      row fail "电源 sleep=${V_SLEEP:-未知}" "应为 0，否则盘中会被挂起：sudo pmset -a sleep 0 disksleep 0"
    fi

    if [ "$V_DISKSLEEP" = "0" ]; then
      row ok "电源 disksleep=0" "磁盘不休眠"
    else
      row warn "电源 disksleep=${V_DISKSLEEP:-未知}" "建议 0（SSD 影响小，但与 sleep 一起配置更稳）"
    fi

    if [ "$V_AUTORESTART" = "1" ]; then
      row ok "电源 autorestart=1" "断电恢复后自动开机"
    else
      row fail "电源 autorestart=${V_AUTORESTART:-未知}" "应为 1，否则停电后不会自启：sudo pmset -a autorestart 1"
    fi

    if [ "$V_WOMP" = "1" ]; then
      row ok "电源 womp=1" "支持网络唤醒"
    else
      row warn "电源 womp=${V_WOMP:-未知}" "建议 1：sudo pmset -a womp 1"
    fi

    if printf '%s\n' "$PMSETA" | grep -q '^Battery Power:'; then
      row warn "机型为笔记本" "合盖仍会休眠，caffeinate 挡不住；长期运行请用 Mac mini"
    fi
  fi
fi

# ---------------------------------------------------------------- 2. 时间同步
TIME_JSON=$(python3 - "$ROOT_DIR" <<'PY' 2>/dev/null
import json, socket, struct, subprocess, time

NTP_HOSTS = ("time.asia.apple.com", "cn.pool.ntp.org", "pool.ntp.org", "ntp.aliyun.com")

def ntp_offset(timeout=2.5):
    """Return (offset_seconds, host, error). Pure SNTP client, no root needed."""
    pkt = b"\x1b" + 47 * b"\0"
    last_err = "no host reachable"
    for host in NTP_HOSTS:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(timeout)
            t1 = time.time()
            s.sendto(pkt, (host, 123))
            data, _ = s.recvfrom(48)
            t4 = time.time()
            s.close()
        except Exception as exc:
            last_err = f"{host}: {type(exc).__name__}"
            continue
        if len(data) < 48:
            last_err = f"{host}: short reply"
            continue
        secs, frac = struct.unpack("!II", data[40:48])
        if secs == 0:
            last_err = f"{host}: zero timestamp"
            continue
        t3 = secs - 2208988800 + frac / 2**32
        return round(((t3 - t1) + (t3 - t4)) / 2, 3), host, None
    return None, None, last_err

# systemsetup 需要 root；timed 守护进程状态可作为侧面证据（不需要权限）
enabled = None
try:
    out = subprocess.run(["systemsetup", "-getusingnetworktime"], capture_output=True, text=True, timeout=5)
    txt = (out.stdout or "") + (out.stderr or "")
    if "On" in txt and "Off" not in txt:
        enabled = True
    elif "Off" in txt:
        enabled = False
except Exception:
    enabled = None

timed_running = False
try:
    r = subprocess.run(["launchctl", "print", "system/com.apple.timed"], capture_output=True, text=True, timeout=5)
    timed_running = "state = running" in (r.stdout or "")
except Exception:
    pass

offset, host, err = ntp_offset()
print(json.dumps({"enabled": enabled, "offset": offset, "host": host, "err": err, "timed_running": timed_running}))
PY
)

if [ -z "$TIME_JSON" ]; then
  row warn "时间同步" "无法执行检查脚本"
else
  eval "$(printf '%s' "$TIME_JSON" | python3 -c '
import json,sys,shlex
d=json.load(sys.stdin)
print("NTP_ENABLED=" + (str(d["enabled"]).lower() if d["enabled"] is not None else "none"))
print("NTP_OFFSET=" + (str(d["offset"]) if d["offset"] is not None else ""))
print("NTP_HOST=" + shlex.quote(str(d["host"] or "")))
print("NTP_ERR=" + shlex.quote(str(d["err"] or "")))
print("TIMED_RUNNING=" + ("1" if d.get("timed_running") else "0"))
' 2>/dev/null)"

  ABS_OFF=""
  if [ -n "${NTP_OFFSET:-}" ]; then
    ABS_OFF=$(python3 -c "print(abs(float('${NTP_OFFSET}')))" 2>/dev/null || echo "")
  fi

  # 时钟偏差会直接污染行情新鲜度判断（max_quote_age_minutes=10），这是最主要的风险
  if [ -n "${ABS_OFF:-}" ]; then
    if python3 -c "import sys; sys.exit(0 if float('${ABS_OFF}') <= 2 else 1)" 2>/dev/null; then
      case "${NTP_ENABLED:-none}" in
        false) row fail "时钟偏差 ${NTP_OFFSET}s 但网络授时已关闭" "系统设置 → 通用 → 日期与时间 → 打开「自动设置」" ;;
        *)     row ok "时钟偏差 ${NTP_OFFSET}s" "源 ${NTP_HOST:-?}，行情新鲜度判断可靠" ;;
      esac
    elif python3 -c "import sys; sys.exit(0 if float('${ABS_OFF}') <= 10 else 1)" 2>/dev/null; then
      row warn "时钟偏差 ${NTP_OFFSET}s" "超过 2s，可能把新鲜行情误判为过期；请确认已自动同步"
    else
      row fail "时钟偏差 ${NTP_OFFSET}s" "超过 10s，异动信号会被当成过期数据静默丢弃"
    fi
  else
    if [ "${TIMED_RUNNING:-0}" = "1" ]; then
      row warn "时钟偏差" "NTP 探测失败（${NTP_ERR:-网络受限}）；timed 守护进程在运行，建议人工确认时间准确"
    else
      row fail "时间同步" "NTP 探测失败且 timed 未运行（${NTP_ERR:-}）"
    fi
  fi
fi

# ---------------------------------------------------------------- 3. launchd
if [ "$(uname -s)" = "Darwin" ]; then
  if [ ! -f "$PLIST_PATH" ]; then
    row fail "launchd ${PLIST_LABEL}" "未安装。运行 bash scripts/install-cn-intraday-launchd-mac.sh"
  else
    LC_OUT=$(launchctl list "$PLIST_LABEL" 2>&1)
    if [ $? -ne 0 ]; then
      row fail "launchd ${PLIST_LABEL}" "已安装但未加载：launchctl load -w \"$PLIST_PATH\""
    else
      LC_PID=$(printf '%s\n' "$LC_OUT" | awk -F'= *' '/"PID"/{gsub(/[^0-9]/,"",$2); print $2}')
      LC_EXIT=$(printf '%s\n' "$LC_OUT" | awk -F'= *' '/"LastExitStatus"/{gsub(/[^0-9]/,"",$2); print $2}')
      if [ -n "${LC_PID:-}" ]; then
        PROG=$(ps -p "$LC_PID" -o command= 2>/dev/null | cut -c1-70)
        row ok "launchd ${PLIST_LABEL}" "运行中 PID=${LC_PID}  ${PROG}"
      else
        row fail "launchd ${PLIST_LABEL}" "已加载但无进程（LastExitStatus=${LC_EXIT:-?}），看 logs/cn-intraday.err.log"
      fi
    fi
  fi

  # 是否在错误的机器上装（笔记本 / 公司电脑）
  if system_profiler SPHardwareDataType 2>/dev/null | grep -qi "MacBook"; then
    row warn "当前为 MacBook" "合盖即休眠，此机不适合做常驻节点"
  fi
fi

# ---------------------------------------------------------------- 4. 心跳
HB_JSON=$(python3 - "$ROOT_DIR" "$MARKET" "${DB_PATH:-}" <<'PY' 2>/dev/null
import json, os, sys
from datetime import datetime, timezone
from pathlib import Path

root, market = sys.argv[1], sys.argv[2]
db_arg = sys.argv[3] if len(sys.argv) > 3 else ""
sys.path.insert(0, root)
try:
    from src.saas.store import load_local_env, open_saas_store, SqliteSaasStore
    load_local_env(Path(root))
    if db_arg:
        store = SqliteSaasStore(Path(db_arg), secret_key=os.getenv("SAAS_SECRET_KEY"))
    else:
        store = open_saas_store()
    hb = store.get_heartbeat("primary", market)
    backend = type(store).__name__
except Exception as exc:
    print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}))
    sys.exit(0)

if not hb:
    print(json.dumps({"backend": backend, "hb": None}))
    sys.exit(0)

raw = str(hb.get("updated_at") or "")
age = None
try:
    ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    age = round((datetime.now(timezone.utc) - ts).total_seconds() / 60, 1)
except Exception:
    pass

print(json.dumps({
    "backend": backend,
    "hb": {"batch_id": hb.get("batch_id"), "status": hb.get("status"), "updated_at": raw, "age_min": age},
}))
PY
)

if [ -z "$HB_JSON" ]; then
  row warn "主节点心跳" "读取失败（缺少依赖或异常）"
else
  eval "$(printf '%s' "$HB_JSON" | python3 -c '
import json,sys,shlex
d=json.load(sys.stdin)
if "error" in d:
    print("HB_ERR=" + shlex.quote(d["error"])); print("HB_STATE=error")
else:
    print("HB_BACKEND=" + shlex.quote(d.get("backend") or "?"))
    hb = d.get("hb")
    if not hb:
        print("HB_STATE=none")
    else:
        print("HB_STATE=present")
        print("HB_AGE=" + str(hb.get("age_min") if hb.get("age_min") is not None else ""))
        print("HB_BATCH=" + shlex.quote(str(hb.get("batch_id") or "")))
        print("HB_STATUS=" + shlex.quote(str(hb.get("status") or "")))
        print("HB_UPDATED=" + shlex.quote(str(hb.get("updated_at") or "")))
' 2>/dev/null)"

  # 判断当前是否交易时段（09:30-11:30 / 13:00-15:00 CST，周一至周五）
  IN_SESSION=$(python3 - <<'PY' 2>/dev/null
from datetime import datetime, timezone, timedelta
now = datetime.now(timezone(timedelta(hours=8)))
m = now.hour * 60 + now.minute
ok = now.weekday() < 5 and ((570 <= m <= 690) or (780 <= m <= 900))
print("1" if ok else "0")
PY
)
  SESSION_NOTE="盘后（心跳不活跃属正常）"
  [ "${IN_SESSION:-0}" = "1" ] && SESSION_NOTE="交易时段"

  case "${HB_STATE:-error}" in
    error)
      row fail "主节点心跳" "读取异常：${HB_ERR:-unknown}" ;;
    none)
      row warn "主节点心跳 [${HB_BACKEND:-?}]" "无 primary 记录 —— 尚未部署常驻节点，Actions 会直接执行分发（无服务器模式）" ;;
    present)
      if [ -z "${HB_AGE:-}" ]; then
        row fail "主节点心跳" "updated_at 无法解析：${HB_UPDATED:-空}"
      elif python3 -c "import sys; sys.exit(0 if float('${HB_AGE}') <= ${STALE_MINUTES} else 1)" 2>/dev/null; then
        row ok "主节点心跳 ${HB_AGE} 分钟前" "[${HB_BACKEND:-?}] batch=${HB_BATCH:-?} ${SESSION_NOTE}"
      elif [ "${IN_SESSION:-0}" = "1" ]; then
        row fail "主节点心跳 ${HB_AGE} 分钟前" "超过 ${STALE_MINUTES} 分钟阈值，盘中已失联；Actions 哨兵只会告警，不会补发"
      else
        row warn "主节点心跳 ${HB_AGE} 分钟前" "超过 ${STALE_MINUTES} 分钟阈值，当前${SESSION_NOTE}"
      fi ;;
  esac
fi

# ---------------------------------------------------------------- 5. 日志
if [ ! -d "$LOG_DIR" ]; then
  row skip "日志" "$LOG_DIR 不存在（尚未运行过）"
else
  LOG_SIZE_MB=0
  for f in "$LOG_DIR/cn-intraday.log" "$LOG_DIR/cn-intraday.err.log"; do
    [ -f "$f" ] || continue
    MB=$(python3 -c "import os,sys; print(round(os.path.getsize(sys.argv[1])/1048576, 2))" "$f" 2>/dev/null || echo 0)
    LOG_SIZE_MB=$(python3 -c "print(round($LOG_SIZE_MB + $MB, 2))" 2>/dev/null || echo "$MB")
    base=$(basename "$f")
    if python3 -c "import sys; sys.exit(0 if float('$MB') > ${LOG_MAX_MB} * 4 else 1)" 2>/dev/null; then
      row fail "日志 ${base}" "${MB}MB，已超过 ${LOG_MAX_MB}MB 的 4 倍，请立即轮转"
    elif python3 -c "import sys; sys.exit(0 if float('$MB') > ${LOG_MAX_MB} else 1)" 2>/dev/null; then
      row warn "日志 ${base}" "${MB}MB，超过 ${LOG_MAX_MB}MB 阈值，建议轮转（newsyslog 或 logrotate）"
    else
      row ok "日志 ${base}" "${MB}MB"
    fi
  done

  ERR_LOG="$LOG_DIR/cn-intraday.err.log"
  if [ -f "$ERR_LOG" ] && [ -s "$ERR_LOG" ]; then
    TB=$(tail -n 500 "$ERR_LOG" 2>/dev/null | grep -c "Traceback (most recent call last)" || true)
    LAST_TB=$(tail -n 500 "$ERR_LOG" 2>/dev/null | grep -A 3 "Traceback (most recent call last)" | head -4 | tr '\n' ' ')
    if [ "${TB:-0}" -gt 0 ]; then
      row warn "错误日志含 ${TB} 段 Traceback" "${LAST_TB:0:120}"
    else
      row ok "错误日志无 Traceback" "最近 500 行"
    fi
  fi
fi

# ---------------------------------------------------------------- 汇总
printf '%s' "$ROWS"
echo "----------------------------------------------------------------"
if [ "$FAIL" -gt 0 ]; then
  echo "${C_ERR}结论：${FAIL} 项失败${C_OFF}${WARN:+, ${WARN} 项警告} —— 按上面提示逐条修复后重跑本脚本"
  exit 1
elif [ "$WARN" -gt 0 ]; then
  echo "${C_WARN}结论：全部通过，但有 ${WARN} 项警告${C_OFF} —— 多数不影响运行，建议顺手处理"
  exit 0
else
  echo "${C_OK}结论：全部通过${C_OFF}"
  exit 0
fi
