"""Traffic, DUT monitoring and snapshot helpers for the snappi soak test."""

import base64
import gzip
import logging
import os
import shutil
import time

from tests.common.snappi_tests.snappi_fixtures import gen_data_flow_dest_ip
from tests.common.snappi_tests.variables import pfcQueueValueDict
from tests.snappi_tests.soak.files import soak_lib as lib

logger = logging.getLogger(__name__)

IMIX_WEIGHT_PAIRS = ((64, 7), (570, 4), (1518, 1))

# Interval loss larger than this (frames and % of interval Tx) is reported as a warning.
INTERVAL_LOSS_MIN_FRAMES = 100
INTERVAL_LOSS_MIN_PCT = 0.0001

DISK_WARN_PCT = 90.0

SNAPSHOT_COMMANDS = [
    ("show_version", "show version"),
    ("platform_summary", "show platform summary"),
    ("interfaces_status", "show interfaces status"),
    ("ip_interfaces", "show ip interfaces"),
    ("ip_route_summary", "show ip route summary"),
    ("interfaces_counters", "show interfaces counters"),
    ("interfaces_counters_errors", "show interfaces counters errors"),
    ("queue_counters", "show queue counters"),
    ("pfc_counters", "show pfc counters"),
    ("pfcwd_stats", "show pfcwd stats"),
    ("pfcwd_config", "show pfcwd config"),
    ("transceiver_presence", "show interfaces transceiver presence"),
    ("platform_temperature", "show platform temperature"),
    ("platform_fan", "show platform fan"),
    ("platform_psustatus", "show platform psustatus"),
    ("system_health", "show system-health summary"),
    ("services", "docker ps -a"),
    ("memory", "free -m"),
    ("disk", "df -h"),
    ("uptime", "uptime"),
    ("cores", "ls -l /var/core/"),
    ("running_config", "show runningconfiguration all"),
]

_COLLECT_TEMPLATE = r"""
S() { echo "### SOAK_SECTION $1"; }
export LC_ALL=C
logger -t soak_test "__CUR_MARK__"
sleep 2
S uptime; cat /proc/uptime
S boot_id; cat /proc/sys/kernel/random/boot_id
S loadavg; cat /proc/loadavg
S cpu; top -bn2 -d1 | grep -i 'cpu(s)' | tail -1
S free; free -b
S meminfo; cat /proc/meminfo
S docker_stats; timeout 90 docker stats --no-stream --format '{{.Name}}|{{.MemUsage}}|{{.CPUPerc}}'
S docker_state; docker inspect -f '{{.Name}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.State.Status}}' $(docker ps -aq)
S ps; ps -eo rss=,comm=
S process_stats; ps -eo pcpu=,rss=,pid=,comm= --sort=-pcpu
S portstat; timeout 90 portstat -j
for p in __PORTS__; do
    S port_table:$p; sonic-db-cli APPL_DB HGETALL "PORT_TABLE:$p"
    S queuestat:$p; timeout 90 queuestat -jp $p
    S dom:$p; sonic-db-cli STATE_DB HGETALL "TRANSCEIVER_DOM_SENSOR|$p"
done
S cores; ls -1 /var/core && echo __SOAK_CORES_END__
S df; df -Pk; df -Pk / /var/log /host
S inodes; df -Pi
S temperature; timeout 90 show platform temperature
S fan; timeout 90 show platform fan
S psu; timeout 90 show platform psustatus
S syslog
if [ -n "__PREV_MARK__" ]; then
    zcat -f $(ls -dv /var/log/syslog.[0-9]* 2>/dev/null | tac) /var/log/syslog 2>/dev/null \
        | awk -v a="__PREV_MARK__" -v b="__CUR_MARK__" '
            index($0,a) { found=1; next }
            index($0,b) && found { complete=1; exit }
            found && / (ERR|CRIT|ALERT|EMERG) / { lines[++count % 200]=$0 }
            END {
                if (!complete) { print "UNAVAILABLE"; exit }
                print count+0
                for (i=(count>200 ? count-199 : 1); i<=count; i++) print lines[i % 200]
            }'
fi
true
"""


# --------------------------------------------------------------------------------------
# Traffic
# --------------------------------------------------------------------------------------

def build_soak_traffic(testbed_config, port_config_list, rate_pct, frame_size, traffic_classes):
    """Add a full-mesh of continuous flows to testbed_config.

    Every Rx port receives traffic from all other ports, so the offered load per Rx port is
    rate_pct of line rate, split evenly across source ports and traffic classes.

    Args:
        testbed_config: snappi config returned by snappi_testbed_config
        port_config_list: port config list returned by snappi_testbed_config
        rate_pct (float): offered load per Rx port, % of line rate
        frame_size (str): 'imix' or a fixed frame size in bytes
        traffic_classes (list): [(class_name, priority, dscp), ...]

    Returns:
        list of flow description dicts (name, tx_port, rx_port, traffic_class, priority, dscp)
    """
    ports = sorted(port_config_list, key=lambda p: p.id)
    flow_rate = rate_pct / (len(ports) - 1) / len(traffic_classes)
    flows = []

    for tx in ports:
        for rx in ports:
            if tx.id == rx.id:
                continue
            same_subnet = tx.gateway == rx.gateway and tx.prefix_len == rx.prefix_len
            dst_mac = rx.mac if same_subnet else tx.gateway_mac
            for class_name, priority, dscp in traffic_classes:
                name = "Soak {} {}->{}".format(class_name, tx.peer_port, rx.peer_port)
                flow = testbed_config.flows.flow(name=name)[-1]
                flow.tx_rx.port.tx_name = testbed_config.ports[tx.id].name
                flow.tx_rx.port.rx_name = testbed_config.ports[rx.id].name

                eth, ipv4 = flow.packet.ethernet().ipv4()
                eth.src.value = tx.mac
                eth.dst.value = dst_mac
                eth.pfc_queue.value = pfcQueueValueDict[priority]
                ipv4.src.value = tx.ip
                ipv4.dst.value = gen_data_flow_dest_ip(rx.ip)
                ipv4.priority.choice = ipv4.priority.DSCP
                ipv4.priority.dscp.phb.value = dscp
                ipv4.priority.dscp.ecn.value = ipv4.priority.dscp.ecn.CAPABLE_TRANSPORT_1

                if str(frame_size).lower() == "imix":
                    for size, weight in IMIX_WEIGHT_PAIRS:
                        flow.size.weight_pairs.custom.add(size=size, weight=weight)
                else:
                    flow.size.fixed = int(frame_size)
                flow.rate.percentage = flow_rate
                flow.duration.continuous.gap = 12

                flow.metrics.enable = True
                flow.metrics.loss = True
                flow.metrics.latency.enable = True
                flow.metrics.latency.mode = flow.metrics.latency.CUT_THROUGH

                flows.append({"name": name, "tx_port": tx.peer_port, "rx_port": rx.peer_port,
                              "traffic_class": class_name, "priority": priority, "dscp": dscp,
                              "rate_pct": round(flow_rate, 4)})
    return flows


def set_traffic_state(snappi_api, start):
    cs = snappi_api.control_state()
    cs.traffic.flow_transmit.state = (cs.traffic.flow_transmit.START if start
                                      else cs.traffic.flow_transmit.STOP)
    snappi_api.set_control_state(cs)


def fetch_flow_rows(snappi_api, flow_info, capture=None):
    """Return traffic CSV rows (dicts) for all soak flows."""
    request = snappi_api.metrics_request()
    request.flow.flow_names = [f["name"] for f in flow_info]
    response = snappi_api.get_metrics(request)
    if capture is not None:
        capture(response)
    metrics = {}
    for metric in response.flow_metrics:
        if metric.name in metrics:
            raise ValueError("Duplicate flow metrics for '{}'".format(metric.name))
        metrics[metric.name] = metric
    rows = []
    for info in flow_info:
        m = metrics.get(info["name"])
        if m is None:
            continue
        tx = lib.to_int(m.frames_tx)
        rx = lib.to_int(m.frames_rx)
        lost = tx - rx if tx is not None and rx is not None else None
        latency = getattr(m, "latency", None)
        rows.append({
            "flow": info["name"], "tx_port": info["tx_port"], "rx_port": info["rx_port"],
            "traffic_class": info["traffic_class"], "transmit": m.transmit,
            "frames_tx": tx, "frames_rx": rx, "frames_lost": lost,
            "loss_pct": lost * 100.0 / tx if lost is not None and tx else None,
            "tx_rate_fps": m.frames_tx_rate, "rx_rate_fps": m.frames_rx_rate,
            "tx_rate_bps": getattr(m, "tx_rate_bps", None), "rx_rate_bps": getattr(m, "rx_rate_bps", None),
            "latency_min_ns": getattr(latency, "minimum_ns", None) if latency else None,
            "latency_avg_ns": getattr(latency, "average_ns", None) if latency else None,
            "latency_max_ns": getattr(latency, "maximum_ns", None) if latency else None,
        })
    return rows


def wait_for_flows_stopped(snappi_api, flow_info, timeout_s=60, interval_s=5):
    """Wait until every flow is stopped and two reads interval_s apart return identical Tx/Rx counters.

    Returns (stopped, stable).
    """
    deadline = time.monotonic() + timeout_s
    previous = None
    stopped = False
    while time.monotonic() < deadline:
        rows = fetch_flow_rows(snappi_api, flow_info)
        if rows and len(rows) == len(flow_info) and all(r["transmit"] == "stopped" for r in rows):
            stopped = True
            current = {r["flow"]: (r["frames_tx"], r["frames_rx"]) for r in rows}
            if current == previous:
                return True, True
            previous = current
            time.sleep(interval_s)
        else:
            time.sleep(2)
    return stopped, False


_SYSLOG_START = r"""
logger -t soak_test "__MARK__"
sleep 2
stat -c %i /var/log/syslog
date -u '+%Y-%m-%d %H:%M:%S+0000'
"""

_SYSLOG_COLLECT = r"""
logger -t soak_test "__END__"
sleep 2
out=/tmp/__FILE__
zcat -f $(ls -dv /var/log/syslog.[0-9]* 2>/dev/null | tac) /var/log/syslog 2>/dev/null \
    | awk -v a="__START__" -v b="__END__" '
        index($0,a) { found=1 }
        found { print }
        found && index($0,b) { done=1; exit }
        END { exit (done ? 0 : 3) }' > $out
rc=$?
gzip -f $out
echo "rc=$rc inode=$(stat -c %i /var/log/syslog) files=$(ls /var/log/syslog* | wc -l)"
"""


def syslog_start(duthost, run_id):
    """Write the T_base marker into syslog and return where the full-run capture starts."""
    marker = "SOAK_RUN_START_{}_".format(run_id)
    lines = run_dut_script(duthost, _SYSLOG_START.replace("__MARK__", marker), lambda _: None, 60).split()
    return {"start_marker": marker, "start_inode": lines[0] if lines else None,
            "start_time": " ".join(lines[1:3]) if len(lines) >= 3 else None}


def syslog_collect(duthost, output_dir, info):
    """Copy every syslog line between the start marker and a new end marker, across rotations."""
    end = "SOAK_RUN_END_{}".format(info["start_marker"][len("SOAK_RUN_START_"):])
    name = "soak_syslog_{}.log".format(info["start_marker"].strip("_").lower())
    script = (_SYSLOG_COLLECT.replace("__START__", info["start_marker"]).replace("__END__", end)
              .replace("__FILE__", name))
    status = run_dut_script(duthost, script, lambda _: None, 900).strip().splitlines()[-1]
    fields = dict(item.split("=", 1) for item in status.split())
    info.update(end_marker=end, end_inode=fields.get("inode"), syslog_files_on_dut=lib.to_int(fields.get("files")),
                complete=fields.get("rc") == "0",
                detail="start and end markers found" if fields.get("rc") == "0" else
                "start marker not found in retained syslog files (rc={})".format(fields.get("rc")))
    remote = "/tmp/{}.gz".format(name)
    local = os.path.join(output_dir, lib.SYSLOG_RUN_LOG + ".gz")
    duthost.fetch(src=remote, dest=local, flat=True, verbose=False)
    duthost.shell("rm -f {}".format(remote), module_ignore_errors=True, verbose=False)
    with gzip.open(local, "rb") as src, open(os.path.join(output_dir, lib.SYSLOG_RUN_LOG), "wb") as dst:
        shutil.copyfileobj(src, dst)
    os.remove(local)
    return info


# --------------------------------------------------------------------------------------
# DUT
# --------------------------------------------------------------------------------------

def run_dut_script(duthost, script, capture, timeout_s=180):
    """Run a bash script on the DUT without Ansible/Jinja templating getting in the way."""
    encoded = base64.b64encode(script.encode()).decode()
    result = duthost.shell("echo {} | base64 -d | timeout {} bash".format(encoded, timeout_s),
                           module_ignore_errors=True, verbose=False)
    capture(result or {})
    if not result or result.get("failed") or result.get("rc") != 0:
        raise RuntimeError("DUT collector did not complete (rc={})".format((result or {}).get("rc")))
    return result["stdout"]


def collect_dut_sections(duthost, ports, prev_mark, cur_mark, capture):
    script = (_COLLECT_TEMPLATE.replace("__PORTS__", " ".join(ports))
              .replace("__PREV_MARK__", prev_mark or "")
              .replace("__CUR_MARK__", cur_mark))
    return lib.split_sections(run_dut_script(duthost, script, capture))


def take_snapshots(duthost, recorder, prefix, elapsed=0):
    for name, cmd in SNAPSHOT_COMMANDS:
        try:
            res = duthost.shell("timeout 30 " + cmd, module_ignore_errors=True, verbose=False)
            text = "$ {}\n{}\n{}".format(cmd, res.get("stdout", ""), res.get("stderr", ""))
            error = "rc={}".format(res.get("rc")) if res.get("failed") or res.get("rc") != 0 else None
        except Exception as e:     # noqa: B902
            text = "$ {}\nFAILED: {}".format(cmd, e)
            error = type(e).__name__
        if error:
            message = "{} snapshot '{}' unavailable ({})".format(prefix, name, error)
            logger.warning(message)
            recorder.add_event(lib.now_str(), elapsed, lib.SEVERITY_WARN, "snapshot", message)
        recorder.write_snapshot("{}_{}.txt".format(prefix, name), text)


def clear_dut_counters(duthost):
    for cmd in ("sonic-clear counters", "sonic-clear queuecounters", "sonic-clear pfccounters"):
        result = duthost.shell("timeout 30 " + cmd, module_ignore_errors=True, verbose=False)
        if not result or result.get("failed") or result.get("rc") != 0:
            raise RuntimeError("Could not clear DUT counters with '{}' (rc={})".format(
                cmd, (result or {}).get("rc")))


def collect_techsupport(duthost, output_dir, since):
    """Generate a techsupport dump on the DUT and copy it into output_dir."""
    res = duthost.shell('timeout 1800 show techsupport --since "{}"'.format(since),
                        module_ignore_errors=True, verbose=False)
    if not res or res.get("failed") or res.get("rc") != 0:
        raise RuntimeError("Techsupport command failed (rc={})".format((res or {}).get("rc")))
    lines = [ln.strip() for ln in res.get("stdout", "").splitlines() if ln.strip().endswith(".tar.gz")]
    if not lines:
        raise RuntimeError("Techsupport did not report a dump file")
    dump = lines[-1].split()[-1]
    duthost.fetch(src=dump, dest=os.path.join(output_dir, ""), flat=True, verbose=False)
    local = os.path.join(output_dir, os.path.basename(dump))
    if not os.path.isfile(local):
        raise RuntimeError("Techsupport archive was not copied to the output directory")
    return local


# --------------------------------------------------------------------------------------
# Monitor
# --------------------------------------------------------------------------------------

class SoakMonitor(object):
    """Collects DUT and traffic metrics every poll and raises events on degradations."""

    def __init__(self, duthost, snappi_api, flow_info, ports, recorder, run_id):
        self.duthost = duthost
        self.snappi_api = snappi_api
        self.flow_info = flow_info
        self.ports = ports
        self.recorder = recorder
        self.run_id = run_id
        self.poll_index = 0
        self.prev_mark = None
        self.prev = {}
        self.baseline_containers = {}
        self.baseline_cores = None
        self.flow_prev = {}
        self.reported = set()
        self.has_failures = False

    # ---- event helpers ----
    def _event(self, elapsed, severity, category, message, dedupe_key=None):
        if dedupe_key is not None:
            if dedupe_key in self.reported:
                return
            self.reported.add(dedupe_key)
        self.has_failures |= severity == lib.SEVERITY_FAIL
        log = logger.error if severity == lib.SEVERITY_FAIL else (
            logger.warning if severity == lib.SEVERITY_WARN else logger.info)
        log("[soak] %s %s: %s", severity, category, message)
        self.recorder.add_event(lib.now_str(), elapsed, severity, category, message)

    def _clear(self, dedupe_key):
        self.reported.discard(dedupe_key)

    # ---- traffic ----
    def poll_traffic(self, elapsed, running=True):
        timestamp = lib.now_str()

        def capture(response):
            self.recorder.append_text("raw_ixia.txt", "\n=== {} | elapsed={}s | {} ===\n{}".format(
                timestamp, elapsed, "live" if running else "final", response.serialize()))

        try:
            rows = fetch_flow_rows(self.snappi_api, self.flow_info, capture)
        except Exception as e:      # noqa: B902
            self._event(elapsed, lib.SEVERITY_FAIL, "evidence", "Failed to read flow metrics: {}".format(e))
            return []
        for row in rows:
            row["phase"] = "running" if running else "final"
        self.recorder.add_traffic(timestamp, elapsed, rows)
        seen = set()
        for row in rows:
            seen.add(row["flow"])
            expected = "started" if running else "stopped"
            if row["transmit"] != expected:
                self._event(elapsed, lib.SEVERITY_FAIL, "traffic",
                            "Flow '{}' is '{}' instead of '{}'".format(row["flow"], row["transmit"], expected),
                            dedupe_key=("transmit", row["flow"], expected))
            tx, rx = row["frames_tx"], row["frames_rx"]
            if tx is None or rx is None or tx < 0 or rx < 0:
                self._event(elapsed, lib.SEVERITY_FAIL, "evidence",
                            "Flow '{}' is missing valid Tx/Rx counters".format(row["flow"]))
                continue
            prev = self.flow_prev.get(row["flow"])
            if running and (tx == 0 or (prev is not None and tx == prev["frames_tx"])):
                self._event(elapsed, lib.SEVERITY_FAIL, "traffic",
                            "Flow '{}' has no Tx progress".format(row["flow"]))
            if prev is not None:
                d_tx = tx - prev["frames_tx"]
                d_lost = row["frames_lost"] - prev["frames_lost"]
                if d_tx < 0 or rx < prev["frames_rx"]:
                    self._event(elapsed, lib.SEVERITY_FAIL, "evidence",
                                "Flow '{}' counters went backwards; loss evidence is invalid".format(row["flow"]))
                elif running and d_tx > 0 and d_lost > INTERVAL_LOSS_MIN_FRAMES and \
                        d_lost * 100.0 / d_tx > INTERVAL_LOSS_MIN_PCT:
                    self._event(elapsed, lib.SEVERITY_WARN, "traffic_loss",
                                "Flow '{}' lost {} frames in the last interval ({:.6f}%)".format(
                                    row["flow"], d_lost, d_lost * 100.0 / d_tx))
            self.flow_prev[row["flow"]] = row
        for info in self.flow_info:
            if info["name"] not in seen:
                self._event(elapsed, lib.SEVERITY_FAIL, "evidence",
                            "No metrics returned for flow '{}'".format(info["name"]))
        return rows

    # ---- DUT ----
    def poll_dut(self, elapsed):
        timestamp = lib.now_str()
        # Trailing '_' keeps mark N from being a prefix of mark N0 when searching syslog.
        cur_mark = "SOAK_MARK_{}_{}_".format(self.run_id, self.poll_index)
        self.poll_index += 1

        def capture(result):
            self.recorder.append_text("raw_dut.txt", "\n=== {} | elapsed={}s | rc={} ===\n{}\n{}".format(
                timestamp, elapsed, result.get("rc"), result.get("stdout", ""),
                result.get("stderr", "")))

        try:
            sections = collect_dut_sections(self.duthost, self.ports, self.prev_mark, cur_mark, capture)
        except Exception as e:      # noqa: B902
            self._event(elapsed, lib.SEVERITY_FAIL, "evidence", "Failed to collect DUT data: {}".format(e),
                        dedupe_key="dut_access")
            return
        for name, keys in (("cpu", ("cpu", "loadavg", "process_stats")),
                           ("memory", ("free", "meminfo", "docker_stats")),
                           ("disk", ("df", "inodes"))):
            self.recorder.append_text(name + ".txt", "\n=== {} | elapsed={}s ===\n{}".format(
                timestamp, elapsed, "\n".join("{}:\n{}".format(k, sections.get(k) or "(unavailable)") for k in keys)))
        if lib.parse_uptime(sections.get("uptime")) is None:
            self._event(elapsed, lib.SEVERITY_FAIL, "evidence", "DUT returned no valid uptime",
                        dedupe_key="dut_access")
            return
        if "dut_access" in self.reported:
            self._event(elapsed, lib.SEVERITY_INFO, "dut_access", "DUT polling resumed; earlier gap remains")
            self._clear("dut_access")

        metrics = []
        self._check_system(elapsed, sections, metrics)
        self._check_containers(elapsed, sections, metrics)
        self._check_ports(elapsed, sections, metrics)
        self._check_platform(elapsed, sections, metrics)
        self._check_syslog(elapsed, sections, metrics)
        self.recorder.add_dut_metrics(timestamp, elapsed, metrics)
        self.prev_mark = cur_mark

    def _check_system(self, elapsed, sections, metrics):
        uptime = lib.parse_uptime(sections.get("uptime"))
        prev_uptime = self.prev.get("uptime")
        boot_id = sections.get("boot_id")
        prev_boot_id = self.prev.get("boot_id")
        if not boot_id:
            self._event(elapsed, lib.SEVERITY_FAIL, "evidence", "DUT boot ID unavailable")
        if boot_id and prev_boot_id and boot_id != prev_boot_id:
            self._event(elapsed, lib.SEVERITY_FAIL, "reboot", "DUT boot ID changed")
        elif prev_uptime is not None and uptime < prev_uptime:
            self._event(elapsed, lib.SEVERITY_FAIL, "reboot",
                        "DUT rebooted (uptime {:.0f}s < previous {:.0f}s)".format(uptime, prev_uptime))
        if boot_id:
            self.prev["boot_id"] = boot_id
        self.prev["uptime"] = uptime
        metrics.append(("system", "dut", "uptime_s", uptime))
        cpu = lib.parse_cpu_util(sections.get("cpu"))
        metrics.append(("system", "dut", "cpu_pct", cpu))
        metrics.extend(("system", "dut", k, v) for k, v in lib.parse_cpu_breakdown(sections.get("cpu")).items())
        for key, value in lib.parse_loadavg(sections.get("loadavg")).items():
            metrics.append(("system", "dut", key, value))
        memory = lib.parse_free_bytes(sections.get("free"))
        if "used_mib" not in memory:
            self._event(elapsed, lib.SEVERITY_FAIL, "evidence", "DUT used-memory sample unavailable")
        if memory.get("total_mib") and "used_mib" in memory:
            memory["used_pct"] = 100 * memory["used_mib"] / memory["total_mib"]
        memory.update(lib.parse_memory_details(sections.get("free")))
        for key, value in memory.items():
            metrics.append(("system", "dut", key, round(value, 1)))
        disk = lib.parse_disk(sections.get("df"))
        for section in ("cpu", "disk"):
            missing = cpu is None if section == "cpu" else not disk
            if missing:
                self._event(elapsed, lib.SEVERITY_WARN, "coverage", "{} sample unavailable".format(section.upper()))
        for mount, stats in disk.items():
            metrics.extend(("disk", mount, k, v) for k, v in stats.items())
            pct = stats["used_pct"]
            if mount in ("/", "/var/log", "/host") and pct is not None and pct >= DISK_WARN_PCT:
                self._event(elapsed, lib.SEVERITY_WARN, "disk", "{} is {}% full".format(mount, pct),
                            dedupe_key=("disk", mount))
        metrics.extend(("disk", mount, "inode_used_pct", stats["used_pct"])
                       for mount, stats in lib.parse_disk(sections.get("inodes")).items())

        cores = set((sections.get("cores") or "").splitlines())
        if "__SOAK_CORES_END__" not in cores:
            self._event(elapsed, lib.SEVERITY_FAIL, "evidence", "DUT core directory could not be read")
            return
        cores.remove("__SOAK_CORES_END__")
        if self.baseline_cores is None:
            self.baseline_cores = cores
        for core in sorted(cores - self.baseline_cores):
            self._event(elapsed, lib.SEVERITY_FAIL, "core", "New core file: {}".format(core),
                        dedupe_key=("core", core))
        metrics.append(("system", "dut", "core_files", len(cores)))

    def _check_containers(self, elapsed, sections, metrics):
        docker_stats = lib.parse_docker_stats(sections.get("docker_stats"))
        for name, stats in docker_stats.items():
            metrics.append(("container", name, "mem_mib",
                            round(stats["mem_mib"], 2) if stats["mem_mib"] is not None else None))
            metrics.append(("container", name, "cpu_pct", stats["cpu_pct"]))
        for name, rss in lib.parse_process_rss(sections.get("ps")).items():
            metrics.append(("process", name, "rss_mib", round(rss, 2)))
        for line in (sections.get("process_stats") or "").splitlines():
            fields = line.split(maxsplit=3)
            if len(fields) == 4:
                # ps reports CPU averaged over the process lifetime, not the last sample interval.
                cpu, rss, pid, name = fields
                label = "{} ({})".format(name, pid)
                metrics.append(("process_pid", label, "cpu_lifetime_pct", lib.to_float(cpu)))
                rss_kib = lib.to_int(rss)
                if rss_kib is not None:
                    metrics.append(("process_pid", label, "rss_mib", round(rss_kib / 1024, 2)))

        state = lib.parse_docker_state(sections.get("docker_state"))
        for name, current in state.items():
            metrics.append(("container", name, "running", int(current["status"] == "running")))
            metrics.append(("container", name, "restart_count", current["restart_count"]))
        if not state:
            self._event(elapsed, lib.SEVERITY_FAIL, "evidence", "No DUT container state returned")
            return
        if not self.baseline_containers:
            self.baseline_containers = {n: s for n, s in state.items() if s["status"] == "running"}
            if not self.baseline_containers:
                self._event(elapsed, lib.SEVERITY_FAIL, "container", "No running container at baseline")
        for name in self.baseline_containers:
            if docker_stats.get(name, {}).get("mem_mib") is None:
                self._event(elapsed, lib.SEVERITY_FAIL, "evidence",
                            "Memory sample unavailable for baseline container {}".format(name))
        for name, base in list(self.baseline_containers.items()):
            cur = state.get(name)
            if cur is None or cur["status"] != "running":
                self._event(elapsed, lib.SEVERITY_FAIL, "container",
                            "Container {} is {}".format(name, cur["status"] if cur else "missing"),
                            dedupe_key=("container_down", name))
                continue
            self._clear(("container_down", name))
            if (cur["started_at"], cur["restart_count"]) != (base["started_at"], base["restart_count"]):
                self._event(elapsed, lib.SEVERITY_FAIL, "container",
                            "Container {} restarted (started at {})".format(name, cur["started_at"]))
                self.baseline_containers[name] = cur

    def _check_ports(self, elapsed, sections, metrics):
        portstat = lib.parse_portstat_json(sections.get("portstat"))
        prev_counters = self.prev.setdefault("portstat", {})
        prev_flaps = self.prev.setdefault("flaps", {})
        prev_qdrops = self.prev.setdefault("qdrops", {})
        for port in self.ports:
            counters = portstat.get(port, {})
            state = counters.get("STATE")
            if state is not None and state != "U":
                self._event(elapsed, lib.SEVERITY_FAIL, "link", "{} state is {}".format(port, state),
                            dedupe_key=("state", port))
            elif state == "U":
                self._clear(("state", port))
            missing_errors = [key for key in lib.PORT_ERROR_COUNTERS if key not in counters]
            if missing_errors:
                self._event(elapsed, lib.SEVERITY_FAIL, "evidence",
                            "{} missing port counters: {}".format(port, ", ".join(missing_errors)))
            for key in ["RX_OK", "TX_OK"] + lib.PORT_ERROR_COUNTERS + lib.PORT_DROP_COUNTERS:
                if key in counters:
                    metrics.append(("port", port, key.lower(), counters[key]))
            prev = prev_counters.setdefault(port, {})
            for key in lib.PORT_ERROR_COUNTERS + lib.PORT_DROP_COUNTERS:
                if key not in counters or key not in prev:
                    continue
                delta = counters[key] - prev[key]
                is_error = key in lib.PORT_ERROR_COUNTERS
                if delta < 0 and is_error:
                    self._event(elapsed, lib.SEVERITY_FAIL, "evidence",
                                "{} {} counter went backwards".format(port, key))
                elif delta > 0:
                    self._event(elapsed, lib.SEVERITY_FAIL if is_error else lib.SEVERITY_WARN,
                                "port_errors" if is_error else "port_drops",
                                "{} {} increased by {}".format(port, key, delta))
            prev.update(counters)

            port_table = lib.parse_redis_hash(sections.get("port_table:" + port))
            oper = port_table.get("oper_status")
            if not state and not oper:
                self._event(elapsed, lib.SEVERITY_FAIL, "evidence", "{} link state unavailable".format(port))
            if oper is not None:
                metrics.append(("port", port, "oper_up", 1 if oper == "up" else 0))
                if oper != "up":
                    self._event(elapsed, lib.SEVERITY_FAIL, "link", "{} oper_status is {}".format(port, oper),
                                dedupe_key=("oper", port))
                else:
                    self._clear(("oper", port))
            flaps = lib.to_int(port_table.get("flap_count"))
            if flaps is not None:
                metrics.append(("port", port, "flap_count", flaps))
                if port in prev_flaps and flaps > prev_flaps[port]:
                    self._event(elapsed, lib.SEVERITY_FAIL, "link",
                                "{} flapped {} time(s)".format(port, flaps - prev_flaps[port]))
                elif port in prev_flaps and flaps < prev_flaps[port]:
                    self._event(elapsed, lib.SEVERITY_FAIL, "evidence",
                                "{} flap count went backwards".format(port))
                prev_flaps[port] = flaps
                self._clear(("flap_missing", port))
            else:
                self._event(elapsed, lib.SEVERITY_WARN, "coverage", "{} flap count unavailable".format(port),
                            dedupe_key=("flap_missing", port))

            qdrops = lib.parse_queuestat_drops(sections.get("queuestat:" + port), port)
            if qdrops is not None:
                metrics.append(("port", port, "queue_drops", qdrops))
                if port in prev_qdrops and qdrops > prev_qdrops[port]:
                    self._event(elapsed, lib.SEVERITY_WARN, "queue_drops",
                                "{} queue drops increased by {}".format(port, qdrops - prev_qdrops[port]))
                prev_qdrops[port] = qdrops

            for key, value in lib.parse_dom(sections.get("dom:" + port)).items():
                metrics.append(("dom", port, key, value))

    def _check_platform(self, elapsed, sections, metrics):
        temperatures = lib.parse_platform_temperature(sections.get("temperature"))
        self._check_platform_coverage(elapsed, "temperature", temperatures)
        for sensor, info in temperatures.items():
            for metric in ("temp_c", "high_th_c", "crit_high_th_c", "warning"):
                if info[metric] is not None:
                    metrics.append(("temperature", sensor, metric, info[metric]))
            key = ("temp_warning", sensor)
            temp, critical = info["temp_c"], info["crit_high_th_c"]
            if info["warning"] is None:
                self._event(elapsed, lib.SEVERITY_FAIL, "evidence",
                            "Temperature warning status unavailable for {}".format(sensor))
            elif temp is not None and critical is not None and temp >= critical:
                self._event(elapsed, lib.SEVERITY_FAIL, "platform", "{} at {} °C reached its critical threshold "
                            "{} °C".format(sensor, temp, critical), dedupe_key=key)
            elif info["warning"]:
                self._event(elapsed, lib.SEVERITY_WARN, "temperature", "{} at {} °C is above its high threshold "
                            "{} °C".format(sensor, temp, info["high_th_c"]), dedupe_key=key)
            else:
                self._clear(key)
        for kind, raw, keys in (("fan", sections.get("fan"), ("fan", "drawer")),
                                ("psu", sections.get("psu"), ("psu",))):
            statuses = lib.parse_status_table(raw, keys)
            for row in lib.parse_show_table(raw):
                name = next((row.get(k) for k in keys if row.get(k)), None)
                if not name:
                    continue
                for column, metric in (("voltage (v)", "voltage_v"), ("current (a)", "current_a"),
                                       ("power (w)", "power_w"), ("speed", "speed_pct")):
                    value = lib.to_float(row.get(column))
                    if value is not None:
                        metrics.append((kind, name, metric, value))
            if kind == "psu":
                baseline_statuses = self.prev.setdefault("psu_status_baseline", dict(statuses))
            else:
                baseline_statuses = {}
            self._check_platform_coverage(elapsed, kind, statuses)
            for name, status in statuses.items():
                ok = status.strip().upper() == "OK"
                expected_absent = kind == "psu" and lib.is_expected_absent_psu(
                    self.duthost.hostname, name, status, baseline_statuses.get(name))
                metrics.append((kind, name, "status_ok", 1 if ok else 0))
                metrics.append((kind, name, "status", status))
                if expected_absent:
                    metrics.append((kind, name, "expected_absent", 1))
                key = (kind, name)
                if not ok and not expected_absent:
                    self._event(elapsed, lib.SEVERITY_FAIL, "platform",
                                "{} {} status changed to '{}'".format(kind.upper(), name, status), dedupe_key=key)
                elif ok:
                    self._clear(key)

    def _check_platform_coverage(self, elapsed, kind, reading):
        expected = self.prev.setdefault(kind + "_baseline", set(reading))
        missing = expected - reading.keys()
        if not reading or missing:
            self._event(elapsed, lib.SEVERITY_FAIL, "evidence",
                        "Missing {} readings: {}".format(kind, ", ".join(sorted(missing)) or "no valid rows"))

    def _check_syslog(self, elapsed, sections, metrics):
        if not self.prev_mark:
            return
        count, lines = lib.parse_syslog_errors(sections.get("syslog"))
        if count is None:
            self._event(elapsed, lib.SEVERITY_WARN, "coverage", "Syslog markers unavailable; interval not verified",
                        dedupe_key="syslog_gap")
            return
        self._clear("syslog_gap")
        metrics.append(("syslog", "dut", "error_lines", count))
        if count:
            self._event(elapsed, lib.SEVERITY_WARN, "syslog",
                        "{} ERR/CRIT syslog line(s) since last poll".format(count))
            self.recorder.append_text(lib.SYSLOG_INTERVAL_LOG,
                                      "# poll at {} (elapsed {}s), {} line(s)\n{}".format(
                                          lib.now_str(), elapsed, count, "\n".join(lines)))
