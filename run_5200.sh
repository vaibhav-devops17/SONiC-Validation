#!/usr/bin/env bash
# Run 5200 single-DUT snappi tests one by one from a test-list file, with DUT cleanup between tests.
#
# Usage (from /data/202511/tests, best inside tmux):
#   ./run_5200.sh                       # runs tests from 5200_test_list.txt
#   ./run_5200.sh my_list.txt           # runs tests from another list file
#   ./run_5200.sh --from 5              # start from the 5th test in the list
#   ./run_5200.sh --dry-run             # only show what will run
#   ./run_5200.sh --no-cleanup          # no config reload between tests (not recommended)
#   Ctrl-C stops the current test and the runner (summary is still written).
#
# Output: every run gets its own new folder logs/5200/<YYYYmmdd-HHMMSS>/ containing:
#   01_<test>.log, 02_<test>.log, ...   full pytest log of each test (numbered in run order)
#   short-summary.txt                   ONE file: each test name with its pytest short summary below it
#   summary.csv                         one row per test for Excel
#   runner.log, cleanup.log             runner progress and DUT cleanup output
#   logs/5200/latest -> newest run folder

# Whole script is inside { ... } so bash reads it fully before running:
# editing/copying this file while a run is in progress cannot break that run.
{
set -u

DUT="dc-sonic-qfx5200-32c-ub"
TESTBED="vms-snappi-sonic"
INVENTORY="../ansible/snappi-sonic"
TESTBED_FILE="../ansible/testbed.yaml"
PYTHON="/opt/venv/bin/python"
DUT_PORTS="Ethernet0 Ethernet4 Ethernet8 Ethernet12"
BASELINE="/etc/sonic/config_db.json.runner_baseline"
PORT_UP_TIMEOUT=1800     # max wait for links/services after config reload or reboot
SETTLE_AFTER_READY=90    # extra settle time after links are up
DEFAULT_TIMEOUT_H=3

LIST_FILE="5200_test_list.txt"; FROM=1; DRY_RUN=0; CLEANUP=1
while [ $# -gt 0 ]; do
    case "$1" in
        --from) FROM="$2"; shift ;;
        --dry-run) DRY_RUN=1 ;;
        --no-cleanup) CLEANUP=0 ;;
        -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
        -*) echo "Unknown option: $1"; exit 2 ;;
        *) LIST_FILE="$1" ;;
    esac
    shift
done

cd "$(dirname "$(readlink -f "$0")")" || exit 1
export ANSIBLE_CONFIG=../ansible ANSIBLE_LIBRARY=../ansible
[ -f "$LIST_FILE" ] || { echo "Test list file not found: $LIST_FILE"; exit 1; }

# ---------- read test list ----------
TESTS=(); TMOS=()
while IFS= read -r line || [ -n "$line" ]; do
    line="${line%%#*}"
    path=$(echo "${line%%|*}" | xargs)
    [ -z "$path" ] && continue
    tmo=$(echo "$line" | awk -F'|' 'NF>1{gsub(/ /,"",$2); print $2}')
    TESTS+=("$path"); TMOS+=("${tmo:-$DEFAULT_TIMEOUT_H}")
done < "$LIST_FILE"
TOTAL=${#TESTS[@]}

suite_of() {
    local p="${1%%::*}"; p="${p#snappi_tests/}"
    case "$p" in */*) echo "${p%%/*}" ;; *) echo "sanity" ;; esac
}

if [ "$DRY_RUN" = 1 ]; then
    for i in "${!TESTS[@]}"; do
        n=$((i+1)); [ $n -lt "$FROM" ] && continue
        f="${TESTS[$i]%%::*}"; [ -f "$f" ] && ok="" || ok="  <-- FILE NOT FOUND"
        printf '%3d  %-7s %-80s %sh%s\n' "$n" "$(suite_of "${TESTS[$i]}")" "${TESTS[$i]}" "${TMOS[$i]}" "$ok"
    done
    exit 0
fi

# only one runner at a time for this DUT
exec 9>"/tmp/runner-$DUT.lock"
flock -n 9 || { echo "ERROR: another runner is already running for $DUT (check tmux sessions)"; exit 1; }

TS=$(date +%Y%m%d-%H%M%S)
RUN_DIR="logs/5200/$TS"
mkdir -p "$RUN_DIR"
ln -sfn "$TS" logs/5200/latest
RUNNER_LOG="$RUN_DIR/runner.log"
SHORT_ALL="$RUN_DIR/short-summary.txt"
CSV="$RUN_DIR/summary.csv"
cp "$LIST_FILE" "$RUN_DIR/test_list_used.txt"

log() { echo "[$(date '+%F %T')] $*" | tee -a "$RUNNER_LOG"; }
csv_esc() { local s=${1//\"/\"\"}; printf '"%s"' "$s"; }

# ---------- Ctrl-C handling ----------
PYTEST_PGID=""
STOPPED=0
DUT_READY="not checked"
on_interrupt() {
    STOPPED=1
    echo
    log "Ctrl-C received: stopping current test and runner"
    if [ -n "$PYTEST_PGID" ]; then
        kill -INT "$PYTEST_PGID" 2>/dev/null
        for _ in $(seq 1 60); do kill -0 -- -"$PYTEST_PGID" 2>/dev/null || break; sleep 1; done
        kill -KILL -- -"$PYTEST_PGID" 2>/dev/null
    fi
}
trap on_interrupt INT TERM

# ---------- DUT helpers ----------
dut_shell() {
    (cd ../ansible && timeout 600 ansible -i snappi-sonic "$DUT" -b -m shell -a "$1" 2>&1 | grep -v -E '^\[WARNING\]|^$')
}

DUT_CLEANUP_SCRIPT="$RUN_DIR/dut_cleanup.sh"
cat > "$DUT_CLEANUP_SCRIPT" <<EOS
#!/bin/bash
BASELINE="$BASELINE"
PORTS="$DUT_PORTS"
if [ -d /etc/sonic/orig_configs ]; then
    echo "Restoring stale /etc/sonic/orig_configs left by an interrupted reboot test"
    mv -f /etc/sonic/orig_configs/* /etc/sonic/ 2>/dev/null; rmdir /etc/sonic/orig_configs
fi
[ -f "\$BASELINE" ] || { echo "ERROR: baseline \$BASELINE missing"; exit 1; }
# wait until system is fully up (needed right after a reboot test)
for i in \$(seq 1 40); do systemctl is-system-running 2>/dev/null | grep -qE 'running|degraded' && break; sleep 15; done
cp -f "\$BASELINE" /etc/sonic/config_db.json
config reload -y -f
for i in \$(seq 1 $((PORT_UP_TIMEOUT / 15))); do
    sleep 15
    down=""
    for p in \$PORTS; do
        st=\$(show interfaces status \$p 2>/dev/null | awk -v p=\$p '\$1==p {print \$8}')
        [ "\$st" = "up" ] || down="\$down \$p"
    done
    svc_bad=""
    for s in swss syncd bgp pmon; do systemctl is-active -q \$s || svc_bad="\$svc_bad \$s"; done
    if [ -z "\$down" ] && [ -z "\$svc_bad" ]; then
        echo "DUT ready after \$((i*15))s: ports up, services active"
        sleep $SETTLE_AFTER_READY
        exit 0
    fi
done
echo "WARNING: DUT not ready in ${PORT_UP_TIMEOUT}s. Ports down:\$down Services inactive:\$svc_bad"
exit 3
EOS

dut_cleanup() {
    [ "$CLEANUP" = 1 ] || { log "  cleanup skipped (--no-cleanup)"; DUT_READY="not checked"; return 0; }
    [ "$STOPPED" = 1 ] && return 0
    log "  DUT cleanup ($1): baseline config + config reload + wait for links (max ${PORT_UP_TIMEOUT}s)"
    local out rc=1 i attempt
    for attempt in 1 2; do
        # wait (max 30 min) until DUT answers over ssh, e.g. after a reboot test
        for i in $(seq 1 30); do
            dut_shell "uptime" | grep -q "rc=0" && break
            [ "$STOPPED" = 1 ] && return 0
            log "    DUT not reachable yet ($i/30), waiting 60s"; sleep 60
        done
        out=$(cd ../ansible && timeout $((PORT_UP_TIMEOUT + 1200)) ansible -i snappi-sonic "$DUT" -b -m script -a "../tests/$DUT_CLEANUP_SCRIPT" 2>&1)
        rc=$?
        { echo "===== $(date '+%F %T') cleanup: $1 attempt $attempt (rc=$rc)"; echo "$out"; } >> "$RUN_DIR/cleanup.log"
        [ "$STOPPED" = 1 ] && return 0
        # cleanup script finished (ready or not) -> do not reload again.
        # Note: ansible always prints "Shared connection ... closed", that is not a drop.
        echo "$out" | grep -q -E 'DUT ready|WARNING: DUT not ready|ERROR: baseline' && break
        log "    ssh dropped during cleanup (attempt $attempt/2)"
    done
    # ansible prints each line twice (stdout + stdout_lines) with literal \r\n -> dedupe
    echo "$out" | grep -oE '(DUT ready|WARNING: DUT not ready|ERROR: baseline|Restoring stale)[^"\\]*' | awk '!seen[$0]++' | head -3 | while read -r l; do log "    $l"; done
    if echo "$out" | grep -q "DUT ready"; then
        DUT_READY="yes"
    else
        DUT_READY="NO: $(echo "$out" | grep -oE 'Ports down:[^"\\]*' | head -1)"
        log "  !!! DUT NOT READY (cleanup rc=$rc). Next test may fail because of DUT, check 'DUT ready' column in CSV"
    fi
}

# ---------- summary helpers ----------
# Writes the short summary (from last "-- Docs:" line to end of log) to $2 and prints
# "passed|failed|skipped|errors|warnings|final line" for the CSV.
extract_summary() {
    "$PYTHON" - "$1" "$2" "$3" <<'PY'
import re, sys
log, out, rc = sys.argv[1], sys.argv[2], sys.argv[3]
lines = open(log, errors="replace").read().splitlines()
start = None
for i in range(len(lines) - 1, -1, -1):
    if lines[i].startswith("-- Docs:"):
        start = i; break
if start is None:
    for i in range(len(lines) - 1, -1, -1):
        if "short test summary info" in lines[i]:
            start = i; break
if start is None:
    start = max(0, len(lines) - 25)
body = "\n".join(lines[start:])
with open(out, "w") as f:
    f.write(body + "\n\nPytest exit code: %s\nFull log: %s\n" % (rc, log))
final = ""
for l in reversed(lines):
    s = l.strip()
    if re.match(r"^=+ .*( in [\d.]+s.*|no tests ran.*)=+$", s):
        final = s.strip("=").strip(); break
def cnt(w):
    m = re.search(r"(\d+) " + w, final); return m.group(1) if m else "0"
reasons = [l.strip()[:250] for l in lines[start:] if re.match(r"^(FAILED|ERROR|SKIPPED) ", l)]
# first unique exception messages ("E   ..." lines) so the real cause is visible in Excel
errs = []
for l in lines:
    m = re.match(r"^E\s{2,}(\S.*)", l)
    if m and m.group(1).strip()[:200] not in errs:
        errs.append(m.group(1).strip()[:200])
    if len(errs) >= 3:
        break
if errs:
    reasons.append("Error: " + " | ".join(errs))
if any(("Port is in use by other user" in l or "forcefully taken by other user" in l) for l in lines):
    reasons.insert(0, "IXIA PORTS BUSY/TAKEN by another IxNetwork session (auto-retried once); check other Ixia users and rerun")
elif any(("is not DOD ready" in l or "No ports assigned to the Port Group" in l or "The Ixia port is not connected" in l) for l in lines):
    reasons.insert(0, "IXIA CHASSIS PORT NOT READY (not DUT/script issue, auto-retried once); reboot Ixia ports/chassis and rerun")
print("\x1f".join([cnt("passed"), cnt("failed"), cnt("skipped"), cnt("errors?"), cnt("warnings?"),
                   final, " ; ".join(reasons)[:3000]]))
PY
}

# ---------- preflight ----------
log "Run dir: $RUN_DIR | list: $LIST_FILE ($TOTAL tests) | from: $FROM"
if pgrep -f "python -m pytest .*--host-pattern $DUT" >/dev/null; then
    log "ERROR: another pytest is already running against $DUT:"
    pgrep -af "python -m pytest .*--host-pattern $DUT" | cut -c1-200 | tee -a "$RUNNER_LOG"
    exit 1
fi
log "Checking DUT reachability"
dut_shell "uptime" | grep -q "rc=0" || { log "ERROR: DUT $DUT not reachable via ansible"; exit 1; }
log "DUT baseline config: $BASELINE"
dut_shell "if [ ! -f $BASELINE ]; then cp /etc/sonic/config_db.json $BASELINE && echo CREATED from current config_db.json; else echo EXISTS; fi" | grep -E "CREATED|EXISTS" | tee -a "$RUNNER_LOG"

dut_cleanup "before first test"
[ "$STOPPED" = 1 ] && exit 130

# Port params for pfc/pfcwd/ecn tests come from these metadata files (needs --topology tgen,util,any).
log "Refreshing metadata/$TESTBED.json and metadata/snappi_tests/$TESTBED.json"
"$PYTHON" -m pytest --inventory "$INVENTORY" --host-pattern "$DUT" --testbed "$TESTBED" \
    --testbed_file "$TESTBED_FILE" --skip_sanity --disable_loganalyzer --color=no -q \
    --topology tgen,util,any \
    test_pretest.py::test_update_testbed_metadata test_pretest.py::test_update_snappi_testbed_metadata \
    > "$RUN_DIR/pretest_metadata.log" 2>&1
mrc=$?
if [ $mrc -eq 0 ]; then
    log "  metadata OK"
elif [ -s "metadata/snappi_tests/$TESTBED.json" ] && [ -s "metadata/$TESTBED.json" ]; then
    log "  WARNING: metadata refresh failed (rc=$mrc), using existing files. See $RUN_DIR/pretest_metadata.log"
else
    log "ERROR: metadata generation failed, see $RUN_DIR/pretest_metadata.log"; exit 1
fi

echo "No,Suite,Test,Result,Passed,Failed,Skipped,Errors,Warnings,Duration,Start time,Exit code,Pytest summary,Failed/Skipped cases and errors,DUT ready before test,Log file" > "$CSV"
{ echo "5200 run $TS   list: $LIST_FILE"; echo; } > "$SHORT_ALL"

# Ixia-side problems (port owned by another session, chassis port not ready): retry the test once.
IXIA_BUSY_RE="Port is in use by other user|forcefully taken by other user|is not DOD ready|No ports assigned to the Port Group|The Ixia port is not connected"
IXIA_RETRY_WAIT=${IXIA_RETRY_WAIT:-120}

# ---------- main loop ----------
for idx in "${!TESTS[@]}"; do
    [ "$STOPPED" = 1 ] && break
    n=$((idx+1)); [ $n -lt "$FROM" ] && continue
    path="${TESTS[$idx]}"; tmo="${TMOS[$idx]}"
    suite=$(suite_of "$path")
    file="${path%%::*}"
    name=$(basename "$file" .py); [ "$path" != "$file" ] && name="$name-${path##*::}"
    if [ ! -f "$file" ]; then
        log "[$n/$TOTAL] SKIP: file not found $file"
        echo "$n,$suite,$(csv_esc "$path"),FILE_NOT_FOUND,0,0,0,0,0,00:00:00,$(date '+%F %T'),,,,," >> "$CSV"
        continue
    fi

    tlog="$RUN_DIR/$(printf '%02d' "$n")_$name.log"
    tshort="$RUN_DIR/.short_summary.tmp"
    start=$(date '+%F %T'); t0=$(date +%s)
    ixia_try=1
    while :; do
    log "[$n/$TOTAL] START $path (timeout ${tmo}h)"
    log "        log: $tlog"

    # set -m: background job gets its own process group with normal SIGINT handling,
    # so Ctrl-C is handled by the trap above, which stops pytest cleanly.
    set -m
    timeout --foreground --signal=INT --kill-after=300 "$(awk -v h="$tmo" 'BEGIN{printf "%d", h*3600}')" \
        "$PYTHON" -m pytest --inventory "$INVENTORY" --host-pattern "$DUT" --testbed "$TESTBED" \
        --testbed_file "$TESTBED_FILE" --show-capture=all --log-cli-level=INFO --showlocals -ra \
        --allow_recover --skip_sanity --disable_loganalyzer --color=no -v "$path" > "$tlog" 2>&1 &
    PYTEST_PGID=$!
    set +m
    wait $PYTEST_PGID; rc=$?
    # wait is interrupted by Ctrl-C; collect the real exit code
    if [ "$STOPPED" = 1 ]; then wait $PYTEST_PGID 2>/dev/null; rc=130; fi
    PYTEST_PGID=""

    # Ixia port grabbed by another IxNetwork session/user: retry this test once with a fresh session.
    if [ "$STOPPED" != 1 ] && [ $ixia_try -lt 2 ] && [ $rc -ne 0 ] && \
       grep -qE "$IXIA_BUSY_RE" "$tlog"; then
        ixia_try=2
        mv -f "$tlog" "${tlog%.log}.ixia_try1.log"
        log "[$n/$TOTAL] Ixia problem ($(grep -oE "$IXIA_BUSY_RE" "${tlog%.log}.ixia_try1.log" | head -1)) -> DUT cleanup, wait ${IXIA_RETRY_WAIT}s, retry once"
        dut_cleanup "before Ixia retry of $name"
        sleep "$IXIA_RETRY_WAIT"
        continue
    fi
    break
    done

    el=$(( $(date +%s) - t0 )); dur=$(printf '%02d:%02d:%02d' $((el/3600)) $((el%3600/60)) $((el%60)))
    IFS=$'\x1f' read -r p f s er w final reasons <<< "$(extract_summary "$tlog" "$tshort" "$rc")"
    if [ "$STOPPED" = 1 ]; then result="STOPPED"
    elif [ $rc -eq 124 ] || [ $rc -eq 137 ]; then result="TIMEOUT"
    elif [ -z "$final" ]; then result="ABORTED"
    elif [ "$f" != 0 ] || [ "$er" != 0 ]; then result="FAIL"
    elif [ "$p" != 0 ]; then result="PASS"
    elif [ "$s" != 0 ]; then result="SKIP"
    else result="NO_TESTS"; fi

    {
        echo "################################################################################"
        echo "[$n/$TOTAL] $path   =>  $result   ($dur, started $start)"
        echo "################################################################################"
        cat "$tshort"
        echo
    } >> "$SHORT_ALL"
    rm -f "$tshort"
    echo "$n,$suite,$(csv_esc "$path"),$result,$p,$f,$s,$er,$w,$dur,$start,$rc,$(csv_esc "$final"),$(csv_esc "$reasons"),$(csv_esc "$DUT_READY"),$(csv_esc "$(readlink -f "$tlog")")" >> "$CSV"
    log "[$n/$TOTAL] END   $result ($dur)  $final"

    [ "$STOPPED" = 1 ] && break
    dut_cleanup "after $name"
done

# ---------- final table ----------
{
    echo "================================ RUN TOTALS ================================"
    "$PYTHON" - "$CSV" <<'PY'
import csv, sys
rows = list(csv.DictReader(open(sys.argv[1])))
for r in rows:
    print("%-3s %-7s %-62s %-8s P:%-3s F:%-3s S:%-3s E:%-3s W:%-5s %s" % (r["No"], r["Suite"], r["Test"].split("/")[-1][:62],
          r["Result"], r["Passed"], r["Failed"], r["Skipped"], r["Errors"], r["Warnings"], r["Duration"]))
t = lambda k: sum(int(r[k] or 0) for r in rows)
print("\nTest files: %d | PASS %d | FAIL %d | SKIP %d | other %d" % (len(rows),
      sum(r["Result"] == "PASS" for r in rows), sum(r["Result"] == "FAIL" for r in rows),
      sum(r["Result"] == "SKIP" for r in rows), sum(r["Result"] not in ("PASS", "FAIL", "SKIP") for r in rows)))
print("Test cases: passed %d | failed %d | skipped %d | errors %d | warnings %d" % (
      t("Passed"), t("Failed"), t("Skipped"), t("Errors"), t("Warnings")))
PY
} | tee -a "$SHORT_ALL" "$RUNNER_LOG"
log "DONE. Short summary: $SHORT_ALL | Excel: $CSV"
[ "$STOPPED" = 1 ] && exit 130
exit 0
}
