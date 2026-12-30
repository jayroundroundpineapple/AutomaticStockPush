#!/bin/bash
# macOS Bash 3.2. All inspection stays on this Mac.
set -o pipefail

computer=$(/usr/sbin/scutil --get ComputerName 2>/dev/null) || computer=$(/bin/hostname -s)
uid=$(/usr/bin/id -u)
loaded=0
installed=0
running=0
seen_pids=" "

show_directory() {
    local directory=$1 sha
    if [ -z "$directory" ]; then
        printf '  工作目录未提供\n'
        return
    fi
    printf '  工作目录  %s\n' "$directory"
    sha=$(GIT_OPTIONAL_LOCKS=0 /usr/bin/git -C "$directory" rev-parse --verify HEAD 2>/dev/null) || sha=
    printf '  当前目录 Git SHA  %s\n' "${sha:-无法读取}"
}

process_cwd() {
    /usr/sbin/lsof -nP -a -p "$1" -d cwd -Fn 2>/dev/null |
        /usr/bin/awk '/^n\// {print substr($0,2); exit}'
}

inspect_job() {
    local domain=$1 label=$2 plist=$3 fields workdir pid cwd
    # Read only the direct job fields. Never display arguments or environment variables.
    if fields=$(/bin/launchctl print "$domain/$label" 2>/dev/null |
         /usr/bin/awk '/^\tworking directory = / {sub(/^\tworking directory = /,""); print "D" $0}
                       /^\tpid = [0-9]+$/ {print "P" $NF}'); then
        loaded=$((loaded+1))
        workdir=$(printf '%s\n' "$fields" | /usr/bin/sed -n 's/^D//p')
        pid=$(printf '%s\n' "$fields" | /usr/bin/sed -n 's/^P//p')
        if [ -n "$pid" ]; then
            printf '\n已加载，进程运行中  %s (%s, PID %s)\n' "$label" "$domain" "$pid"
            seen_pids="$seen_pids$pid "
            running=$((running+1))
        else
            printf '\n已加载，检查时未见运行进程  %s (%s)\n' "$label" "$domain"
        fi
        if [ -z "$workdir" ] && [ -f "$plist" ]; then
            workdir=$(/usr/bin/plutil -extract WorkingDirectory raw -o - "$plist" 2>/dev/null)
        fi
        show_directory "$workdir"
        if [ -n "$pid" ]; then
            cwd=$(process_cwd "$pid")
            [ -z "$cwd" ] || printf '  进程实际目录  %s\n' "$cwd"
        fi
        return 0
    fi
    return 1
}

printf 'AutoPush 本机节点检查\n电脑名称  %s\n' "$computer"
shopt -s nullglob
# Include the project's standard labels, custom AutoPush plists, and loaded tasks without a plist.
job_labels() {
    {
        printf 'com.autopush.%s\n' cn-intraday us-intraday us-daily index-brief policy-wire
        /bin/launchctl list 2>/dev/null | /usr/bin/awk 'tolower($3) ~ /autopush/ {print $3}'
        for plist in "$HOME"/Library/LaunchAgents/*[Aa]uto[Pp]ush*.plist /Library/Launch{Agents,Daemons}/*[Aa]uto[Pp]ush*.plist; do
            name=${plist##*/}
            printf '%s\n' "${name%.plist}"
        done
    } | LC_ALL=C /usr/bin/sort -u
}
while IFS= read -r label; do
    gui_plist=
    for plist in "$HOME/Library/LaunchAgents/$label.plist" "/Library/LaunchAgents/$label.plist"; do
        [ -f "$plist" ] && { gui_plist=$plist; break; }
    done
    if ! inspect_job "gui/$uid" "$label" "$gui_plist" && ! inspect_job "user/$uid" "$label" "$gui_plist"; then
        if [ -n "$gui_plist" ]; then
            installed=$((installed+1))
            printf '\n有配置，当前账户未检测到已加载任务  %s\n' "$label"
            show_directory "$(/usr/bin/plutil -extract WorkingDirectory raw -o - "$gui_plist" 2>/dev/null)"
        fi
    fi
    plist="/Library/LaunchDaemons/$label.plist"
    if ! inspect_job system "$label" "$plist" && [ -f "$plist" ]; then
        installed=$((installed+1))
        printf '\n有系统配置，未检测到已加载任务  %s\n' "$label"
        show_directory "$(/usr/bin/plutil -extract WorkingDirectory raw -o - "$plist" 2>/dev/null)"
    fi
done < <(job_labels)

# pgrep returns PIDs only. Check the repository layout before identifying a standalone process.
for module in saas.runner saas.web_portal admin main cn_main dca_monitor delivery; do
    dotted=${module//./[.]}
    script=${module//./\/}
    pattern="(^|[[:space:]])(-m[[:space:]]+src[.]$dotted|([^[:space:]]*/)?src/$script[.]py)([[:space:]]|$)"
    while IFS= read -r pid; do
        case "$seen_pids" in *" $pid "*) continue ;; esac
        executable=$(/bin/ps -p "$pid" -o comm= 2>/dev/null)
        case "${executable##*/}" in [Pp]ython*) ;; *) continue ;; esac
        cwd=$(process_cwd "$pid")
        [ -f "$cwd/src/saas/runner.py" ] && [ -f "$cwd/src/dca_monitor.py" ] || continue
        running=$((running+1))
        seen_pids="$seen_pids$pid "
        printf '\n发现独立运行的 AutoPush 进程  src.%s (PID %s)\n' "$module" "$pid"
        show_directory "$cwd"
    done < <(/usr/bin/pgrep -f "$pattern" 2>/dev/null)
done

printf '\n已加载任务 %s，未加载配置 %s，发现运行进程 %s。\n' "$loaded" "$installed" "$running"
if [ "$loaded" -eq 0 ] && [ "$running" -eq 0 ]; then
    printf '本次未发现这台 Mac 当前账户或可见系统任务正在运行 AutoPush。\n'
fi
printf 'src.saas.runner 用于扫描及投递。仅有 src.admin 或 src.saas.web_portal 表明工作台或门户正在运行。\n'
printf '其他电脑需分别运行本脚本，才能了解各自当前可见的任务。\n'
if [ -t 0 ] && [ -t 1 ]; then
    printf '\n按回车键关闭。'
    IFS= read -r _
fi
exit 0
