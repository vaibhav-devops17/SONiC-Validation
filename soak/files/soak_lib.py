"""Dependency-free helpers for the snappi soak test.

This module only uses the Python standard library so that it can be imported by
the pytest soak test, by the offline report generator and by unit tests.

Output directory layout written by the soak test:
    run_info.json        static information about the run (DUT, traffic, criteria)
    traffic_metrics.csv  one row per flow per poll (snappi flow metrics)
    dut_metrics.csv      long format: timestamp, elapsed_s, category, item, metric, value
    events.csv           INFO/WARN/FAIL events detected while the soak was running
    syslog_run.log       full DUT syslog from T_base to the end of the run (rotation safe)
    syslog_errors.log    ERR/CRIT/ALERT/EMERG lines of syslog_run.log
    syslog_crash_hits.log / syslog_review_hits.log   lines that make the syslog check FAIL / REVIEW
    snapshots/           pre (after counter clear) and post CLI outputs
    summary.json         final PASS / REVIEW / FAIL verdict written by the test
"""

import ast
import csv
import json
import math
import os
import re
import statistics
from datetime import datetime, timezone

TRAFFIC_CSV = "traffic_metrics.csv"
DUT_CSV = "dut_metrics.csv"
EVENTS_CSV = "events.csv"
RUN_INFO_JSON = "run_info.json"
SUMMARY_JSON = "summary.json"
SYSLOG_RUN_LOG = "syslog_run.log"
SYSLOG_ERRORS_LOG = "syslog_errors.log"
SYSLOG_CRASH_LOG = "syslog_crash_hits.log"
SYSLOG_REVIEW_LOG = "syslog_review_hits.log"
# Per-poll ERR/CRIT sample used only for the live hourly health.
SYSLOG_INTERVAL_LOG = "syslog_interval_errors.log"
STOP_FILE = "STOP"

FILES_DIR = os.path.dirname(os.path.abspath(__file__))
CRITERIA_FILE = os.path.join(FILES_DIR, "soak_criteria.yaml")
CRASH_PATTERNS_FILE = os.path.join(FILES_DIR, "crash_patterns.txt")
SYSLOG_IGNORE_FILE = os.path.join(FILES_DIR, "syslog_ignore.txt")

# 2: counters cleared before the pre snapshot, full-run syslog, PFC watchdog and stable final read.
HARNESS_VERSION = 2

PASS, REVIEW, FAIL = "PASS", "REVIEW", "FAIL"
RESULT_RANK = {PASS: 0, REVIEW: 1, FAIL: 2}
REQUIRED_POST_SNAPSHOTS = ("interfaces_counters", "queue_counters", "pfc_counters", "pfcwd_stats")

TRAFFIC_FIELDS = ["timestamp", "elapsed_s", "flow", "tx_port", "rx_port", "traffic_class",
                  "transmit", "frames_tx", "frames_rx", "frames_lost", "loss_pct",
                  "tx_rate_fps", "rx_rate_fps", "tx_rate_bps", "rx_rate_bps", "latency_min_ns",
                  "latency_avg_ns", "latency_max_ns", "phase"]
DUT_FIELDS = ["timestamp", "elapsed_s", "category", "item", "metric", "value"]
RESOURCE_FIELDS = ["timestamp", "elapsed_s", "cpu_pct", "cpu_user_pct", "cpu_system_pct", "cpu_iowait_pct",
                   "load1", "load5", "load15", "memory_used_mib", "memory_available_mib", "memory_total_mib",
                   "memory_used_pct", "swap_used_mib", "uptime_s", "core_files",
                   "root_used_pct", "log_used_pct", "host_used_pct"]
RESOURCE_CSV = "dut_resources.csv"
EVENT_FIELDS = ["timestamp", "elapsed_s", "severity", "category", "message"]

SEVERITY_INFO = "INFO"
SEVERITY_WARN = "WARN"
SEVERITY_FAIL = "FAIL"

SECTION_MARK = "### SOAK_SECTION "

DEFAULT_WATCH_PROCESSES = ["syncd", "orchagent", "redis-server", "bgpd", "zebra", "fpmsyncd",
                           "portsyncd", "neighsyncd", "intfmgrd", "portmgrd", "buffermgrd",
                           "vlanmgrd", "teamd", "teamsyncd", "lldpd", "snmpd", "pmon",
                           "xcvrd", "thermalctld", "sflowmgrd", "rsyslogd", "dockerd",
                           "containerd"]

# Port counters that must never increase while the soak is running.
PORT_ERROR_COUNTERS = ["RX_ERR", "TX_ERR"]
# Port counters whose increase is reported as a warning.
PORT_DROP_COUNTERS = ["RX_DRP", "TX_DRP", "RX_OVR", "TX_OVR"]

# FAIL event categories and the pass/fail check they map to.
EVENT_CHECKS = [
    ("reboot", "No DUT reboot"),
    ("container", "No container crash or restart"),
    ("core", "No new core file"),
    ("link", "No link down or flap on test ports"),
    ("port_errors", "No RX/TX error counter increment"),
    ("platform", "No temperature, fan or PSU alarm"),
    ("traffic", "All flows transmitted for the whole run"),
    ("evidence", "No gaps in required monitoring evidence"),
]

# Raw DUT data (free -b, /proc/meminfo, ps RSS, docker stats) is stored in MiB as reported by Linux.
# The evaluation and the report present memory in MB (1 MB = 1,000,000 bytes).
MB_PER_MIB = 1.048576


def mb(mib, digits=1):
    return None if mib is None else round(float(mib) * MB_PER_MIB, digits)


def mib_to_mb(points):
    return [(elapsed, value * MB_PER_MIB) for elapsed, value in points]


DEFAULT_CRITERIA = {
    "windows": {"settle_min": 15, "start_window_min": 15, "end_window_min": 15, "min_steady_samples": 6},
    "final_counter_read": {"interval_s": 5, "timeout_s": 60},
    "evidence": {"max_missing_samples_pct": 5, "max_sample_gap_min": 10},
    "traffic": {"max_lost_frames": 0},
    "memory": {"fail_growth_mb": 50, "fail_growth_pct": 20, "review_rate_mb_per_h": 5,
               "system_min_available_pct": 15, "system_review_rate_mb_per_h": 20},
    "queues": {"dscp_to_queue": {3: 3, 8: 0}, "lossless_queues": [3], "min_mapped_share_pct": 99},
}


def normalize_criteria(criteria):
    """Runs recorded before the MB change stored memory limits as *_mib; read them as the same MB numbers."""
    memory = criteria.get("memory") or {}
    for old, new in (("fail_growth_mib", "fail_growth_mb"), ("review_rate_mib_per_h", "review_rate_mb_per_h"),
                     ("system_review_rate_mib_per_h", "system_review_rate_mb_per_h")):
        if old in memory:
            memory.setdefault(new, memory.pop(old))
    for key, value in DEFAULT_CRITERIA["memory"].items():
        memory.setdefault(key, value)
    criteria["memory"] = memory
    return criteria


def load_criteria(path=CRITERIA_FILE):
    """Return DEFAULT_CRITERIA overridden by the YAML file (PyYAML is optional)."""
    criteria = json.loads(json.dumps(DEFAULT_CRITERIA))
    try:
        import yaml
    except ImportError:
        return criteria
    with open(path or CRITERIA_FILE) as f:
        loaded = yaml.safe_load(f) or {}
    for section, values in loaded.items():
        criteria.setdefault(section, {}).update(values or {})
    return criteria


def load_patterns(path):
    """Return compiled case-insensitive regular expressions, skipping comments and blank lines."""
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [re.compile(line.strip(), re.IGNORECASE) for line in f
                if line.strip() and not line.lstrip().startswith("#")]


def port_label(port, hwsku=None):
    """SONiC name with the Juniper front-panel name, e.g. 'Ethernet4 (et-0/0/1)'."""
    match = re.fullmatch(r"Ethernet(\d+)", port or "")
    if not match or "juniper" not in (hwsku or "").lower():
        return port
    lanes = 8 if "5130" in hwsku else 4
    return "{} (et-0/0/{})".format(port, int(match.group(1)) // lanes)


def now_str():
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S%z")


def to_int(value):
    """Convert a SONiC CLI counter ('1,234', 'N/A', '') to int, or None."""
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    try:
        return int(text)
    except ValueError:
        number = to_float(text)
        return int(number) if number is not None and number.is_integer() else None


def to_float(value):
    if value is None:
        return None
    text = str(value).strip().replace(",", "").rstrip("%").strip()
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


# Lab DUTs with a known PSU state that is accepted only if it was already present at baseline.
BASELINE_PSU_EXCEPTIONS = {
    "crdc-revival-ft-01": {"PSU1": "NOT OK", "PSU2": "NOT PRESENT"},
}


def is_expected_absent_psu(hostname, name, status, baseline_status):
    """Allow only a known lab PSU state that has been unchanged since baseline."""
    allowed = BASELINE_PSU_EXCEPTIONS.get(hostname, {}).get(name)
    return (allowed is not None and status.strip().upper() == allowed and
            baseline_status is not None and baseline_status.strip().upper() == allowed)


# --------------------------------------------------------------------------------------
# Parsers for DUT command output
# --------------------------------------------------------------------------------------

def split_sections(raw):
    """Split combined script output into {section_name: text}."""
    sections = {}
    name = None
    lines = []
    for line in raw.splitlines():
        if line.startswith(SECTION_MARK):
            if name is not None:
                sections[name] = "\n".join(lines).strip("\n")
            name = line[len(SECTION_MARK):].strip()
            lines = []
        elif name is not None:
            lines.append(line)
    if name is not None:
        sections[name] = "\n".join(lines).strip("\n")
    return sections


def _strip_to_json(raw):
    """Drop any banner lines (e.g. 'Last cached time was ...') before the JSON body."""
    idx = raw.find("{")
    if idx < 0:
        return None
    try:
        return json.loads(raw[idx:])
    except ValueError:
        return None


def parse_portstat_json(raw):
    """Parse 'portstat -j' output into {port: {counter: int or str}}."""
    data = _strip_to_json(raw or "")
    if not isinstance(data, dict):
        return {}
    result = {}
    for port, counters in data.items():
        if not isinstance(counters, dict):
            continue
        parsed = {}
        for key, value in counters.items():
            if key == "STATE":
                parsed[key] = str(value)
                continue
            num = to_int(value)
            if num is not None:
                parsed[key] = num
        result[port] = parsed
    return result


def parse_queuestat_drops(raw, port):
    """Return total dropped packets over all queues of a port from 'queuestat -jp <port>'."""
    data = _strip_to_json(raw or "")
    if not isinstance(data, dict) or not isinstance(data.get(port), dict):
        return None
    total = 0
    found = False
    for queue_stats in data[port].values():
        if not isinstance(queue_stats, dict):
            continue
        drops = to_int(queue_stats.get("droppacket"))
        if drops is not None:
            total += drops
            found = True
    return total if found else None


def parse_free_bytes(raw):
    """Parse 'free -b' output into MiB values."""
    for line in (raw or "").splitlines():
        if line.startswith("Mem:"):
            parts = line.split()
            mib = 1024.0 * 1024.0
            return {key: value / mib for key, part in zip(("total_mib", "used_mib", "available_mib"),
                                                          (parts[1:3] + parts[6:7]))
                    if (value := to_int(part)) is not None}
    return {}


def parse_loadavg(raw):
    return {key: value for key, part in zip(("load1", "load5", "load15"), (raw or "").split())
            if (value := to_float(part)) is not None}


def parse_cpu_util(raw):
    """Parse the '%Cpu(s): ... 97.0 id, ...' line of top and return CPU utilisation in %."""
    match = re.search(r"([\d.]+)\s*id", raw or "")
    if not match:
        return None
    return round(100.0 - float(match.group(1)), 2)


def parse_cpu_breakdown(raw):
    keys = {"us": "user", "sy": "system", "ni": "nice", "id": "idle", "wa": "iowait",
            "hi": "irq", "si": "softirq", "st": "steal"}
    return {"cpu_{}_pct".format(keys[key]): float(value)
            for value, key in re.findall(r"([\d.]+)\s*(us|sy|ni|id|wa|hi|si|st)\b", raw or "")}


def parse_memory_details(raw):
    mib = 1024 * 1024
    data = {}
    for line in (raw or "").splitlines():
        parts = line.split()
        if parts and parts[0] == "Mem:" and len(parts) >= 7:
            data.update((key, int(value) / mib) for key, value in zip(
                ("free_mib", "shared_mib", "cache_mib"), parts[3:6]) if value.isdecimal())
        if parts and parts[0] == "Swap:":
            data.update((key, int(value) / mib) for key, value in zip(
                ("swap_total_mib", "swap_used_mib", "swap_free_mib"), parts[1:4]) if value.isdecimal())
    return data


def parse_uptime(raw):
    parts = (raw or "").split()
    return to_float(parts[0]) if parts else None


_SIZE_UNITS = {"b": 1.0 / (1024 * 1024), "kib": 1.0 / 1024, "kb": 1.0 / 1024, "mib": 1.0,
               "mb": 1.0, "gib": 1024.0, "gb": 1024.0, "tib": 1024.0 * 1024}


def size_to_mib(text):
    match = re.match(r"\s*([\d.]+)\s*([a-zA-Z]+)", text or "")
    if not match:
        return None
    unit = match.group(2).lower()
    if unit not in _SIZE_UNITS:
        return None
    return float(match.group(1)) * _SIZE_UNITS[unit]


def parse_docker_stats(raw):
    """Parse 'docker stats --no-stream --format "{{.Name}}|{{.MemUsage}}|{{.CPUPerc}}"'."""
    result = {}
    for line in (raw or "").splitlines():
        parts = line.strip().split("|")
        if len(parts) != 3:
            continue
        name, mem_usage, cpu = parts
        result[name] = {"mem_mib": size_to_mib(mem_usage.split("/")[0]), "cpu_pct": to_float(cpu)}
    return result


def parse_docker_state(raw):
    """Parse 'docker inspect -f "{{.Name}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.State.Status}}"'."""
    result = {}
    for line in (raw or "").splitlines():
        parts = line.strip().split("|")
        if len(parts) != 4:
            continue
        name = parts[0].lstrip("/")
        result[name] = {"started_at": parts[1], "restart_count": to_int(parts[2]) or 0,
                        "status": parts[3]}
    return result


def parse_process_rss(raw, watch=None):
    """Sum RSS (MiB) per command name from 'ps -eo rss=,comm=' for the watched processes."""
    watch = set(watch or DEFAULT_WATCH_PROCESSES)
    result = {}
    for line in (raw or "").splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        comm = parts[1].strip()
        if comm in watch:
            result[comm] = result.get(comm, 0.0) + int(parts[0]) / 1024.0
    return result


def parse_redis_hash(raw):
    """Parse 'sonic-db-cli <DB> HGETALL <key>' output (a Python dict literal)."""
    text = (raw or "").strip()
    if not text.startswith("{"):
        return {}
    try:
        value = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return {}
    return value if isinstance(value, dict) else {}


def parse_dom(raw):
    """Return numeric DOM sensor values (temperature, voltage, rx/tx power, bias)."""
    result = {}
    for key, value in parse_redis_hash(raw).items():
        if key.startswith(("temperature", "voltage", "rx", "tx")):
            num = to_float(value)
            if num is not None:
                result[key] = num
    return result


def parse_disk(raw):
    """Parse 'df -Pk' rows into available capacity and utilization."""
    result = {}
    for line in (raw or "").splitlines():
        parts = line.split()
        if len(parts) >= 6 and parts[4].endswith("%"):
            metrics = {"used_pct": to_float(parts[4])}
            for key, value in zip(("total_mib", "used_mib", "available_mib"), parts[1:4]):
                size = to_int(value)
                if size is not None:
                    metrics[key] = round(size / 1024, 2)
            result[" ".join(parts[5:])] = metrics
    return result


def parse_show_table(raw):
    """Generic parser for SONiC 'show' tables with a dashed separator line."""
    lines = (raw or "").splitlines()
    sep_idx = None
    for idx, line in enumerate(lines):
        if line.strip() and set(line.strip()) <= set("- ") and "-" in line:
            sep_idx = idx
            break
    if sep_idx is None or sep_idx == 0:
        return []
    header = lines[sep_idx - 1]
    spans = [(m.start(), m.end()) for m in re.finditer(r"-+", lines[sep_idx])]
    names = [header[s:e if i < len(spans) - 1 else None].strip().lower()
             for i, (s, e) in enumerate(spans)]
    rows = []
    for line in lines[sep_idx + 1:]:
        if not line.strip():
            continue
        row = {}
        for i, (start, end) in enumerate(spans):
            stop = spans[i + 1][0] if i < len(spans) - 1 else None
            row[names[i]] = line[start:stop].strip()
        rows.append(row)
    return rows


def parse_show_tables(raw):
    """Rows of every dashed-separator table in the output (e.g. one table per port)."""
    lines = (raw or "").splitlines()
    rows = []
    idx = 1
    while idx < len(lines):
        sep = lines[idx].strip()
        if not (sep and set(sep) <= set("- ") and "-" in sep and lines[idx - 1].strip()):
            idx += 1
            continue
        header = lines[idx - 1]
        spans = [(m.start(), m.end()) for m in re.finditer(r"-+", lines[idx])]
        names = [header[s:e if i < len(spans) - 1 else None].strip().lower() for i, (s, e) in enumerate(spans)]
        idx += 1
        while idx < len(lines) and lines[idx].strip():
            line = lines[idx]
            rows.append({names[i]: line[start:spans[i + 1][0] if i < len(spans) - 1 else None].strip()
                         for i, (start, _) in enumerate(spans)})
            idx += 1
    return rows


def parse_queue_counters(raw):
    """'show queue counters' -> {port: {queue: {"pkts": int, "drop_pkts": int}}}."""
    result = {}
    for row in parse_show_tables(raw):
        port, queue = row.get("port"), row.get("txq")
        if port and queue:
            result.setdefault(port, {})[queue] = {"pkts": to_int(row.get("counter/pkts")),
                                                  "drop_pkts": to_int(row.get("drop/pkts"))}
    return result


def parse_pfc_counters(raw):
    """'show pfc counters' -> {port: {"rx": [PFC0..PFC7], "tx": [...]}}."""
    result = {}
    for row in parse_show_tables(raw):
        for direction in ("rx", "tx"):
            port = row.get("port " + direction)
            if port:
                result.setdefault(port, {})[direction] = [to_int(row.get("pfc{}".format(i))) for i in range(8)]
    return result


def parse_pfcwd_storms(raw):
    """'show pfcwd stats' -> {"port:queue": storms detected}; empty when the watchdog is not configured."""
    result = {}
    for row in parse_show_tables(raw):
        column = next((k for k in row if "storm" in k and "detected" in k), None)
        if column:
            name = "{}:{}".format(row.get("port", "?"), row.get("queue", "?"))
            result[name] = to_int((row[column] or "").split("/")[0]) or 0
    return result


def parse_platform_temperature(raw):
    """Return {sensor: {"temp_c", "high_th_c", "crit_high_th_c": float or None, "warning": bool}}."""
    result = {}
    for row in parse_show_table(raw):
        sensor = row.get("sensor") or row.get("name")
        if not sensor:
            continue
        result[sensor] = {"temp_c": to_float(row.get("temperature")),
                          "high_th_c": to_float(row.get("high th")),
                          "crit_high_th_c": to_float(row.get("crit high th")),
                          "warning": {"true": True, "false": False}.get(row.get("warning", "").lower())}
    return result


def parse_status_table(raw, name_keys, status_key="status"):
    """Return {name: status} from 'show platform fan' / 'show platform psustatus'."""
    result = {}
    for row in parse_show_table(raw):
        name = next((row[k] for k in name_keys if row.get(k)), None)
        if name and row.get(status_key):
            result[name] = row[status_key]
    return result


def parse_syslog_errors(raw):
    """First line is the error count, the remaining lines are a sample of the errors."""
    lines = (raw or "").splitlines()
    if not lines:
        return None, []
    return to_int(lines[0]), lines[1:]


# --------------------------------------------------------------------------------------
# Recorder
# --------------------------------------------------------------------------------------

class SoakRecorder(object):
    """Append-only CSV writer. Every row is flushed so data survives an aborted run."""

    def __init__(self, output_dir, start_monotonic):
        self.output_dir = output_dir
        self.start_monotonic = start_monotonic
        os.makedirs(output_dir, mode=0o700)
        os.mkdir(os.path.join(output_dir, "snapshots"))
        for name, fields in ((TRAFFIC_CSV, TRAFFIC_FIELDS), (DUT_CSV, DUT_FIELDS),
                             (EVENTS_CSV, EVENT_FIELDS), (RESOURCE_CSV, RESOURCE_FIELDS)):
            path = os.path.join(output_dir, name)
            with open(path, "w", newline="") as f:
                csv.writer(f).writerow(fields)

    def _append(self, name, rows):
        with open(os.path.join(self.output_dir, name), "a", newline="") as f:
            writer = csv.writer(f)
            for row in rows:
                writer.writerow(row)

    def elapsed(self, now_monotonic):
        return int(now_monotonic - self.start_monotonic)

    def add_traffic(self, timestamp, elapsed_s, rows):
        self._append(TRAFFIC_CSV, [[timestamp, elapsed_s] + [r.get(k) for k in TRAFFIC_FIELDS[2:]]
                                   for r in rows])

    def add_dut_metrics(self, timestamp, elapsed_s, metrics):
        """metrics: iterable of (category, item, metric, value)."""
        metrics = list(metrics)
        self._append(DUT_CSV, [[timestamp, elapsed_s, c, i, m, v] for c, i, m, v in metrics
                               if v is not None])
        values = {m: v for c, _, m, v in metrics if c == "system"}
        values.update(("memory_" + k, values.get(k)) for k in ("used_mib", "available_mib", "total_mib", "used_pct"))
        mounts = {"/": "root", "/var/log": "log", "/host": "host"}
        values.update((mounts[i] + "_used_pct", v) for c, i, m, v in metrics
                      if c == "disk" and i in mounts and m == "used_pct")
        self._append(RESOURCE_CSV, [[timestamp, elapsed_s] + [values.get(k) for k in RESOURCE_FIELDS[2:]]])

    def add_event(self, timestamp, elapsed_s, severity, category, message):
        self._append(EVENTS_CSV, [[timestamp, elapsed_s, severity, category, message]])

    def append_text(self, name, text):
        with open(os.path.join(self.output_dir, name), "a") as f:
            f.write(text if text.endswith("\n") else text + "\n")

    def write_snapshot(self, name, text):
        with open(os.path.join(self.output_dir, "snapshots", name), "w") as f:
            f.write(text or "")

    def write_json(self, name, data):
        write_json(os.path.join(self.output_dir, name), data)


def write_json(path, data):
    path = os.fspath(path)
    with open(path + ".tmp", "w") as f:
        json.dump(data, f, indent=2, sort_keys=True, default=str)
    os.replace(path + ".tmp", path)


# --------------------------------------------------------------------------------------
# Loading and evaluation (used both at the end of the test and by the report generator)
# --------------------------------------------------------------------------------------

def load_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def load_json(path):
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def series(dut_rows, category, item=None, metric=None):
    """Return {(item, metric): [(elapsed_s, value), ...]} for a DUT metric category."""
    result = {}
    for row in dut_rows:
        if row["category"] != category:
            continue
        if item is not None and row["item"] != item:
            continue
        if metric is not None and row["metric"] != metric:
            continue
        value = to_float(row["value"])
        if value is None:
            continue
        result.setdefault((row["item"], row["metric"]), []).append((int(row["elapsed_s"]), value))
    return result


def final_traffic(traffic_rows):
    """Return the final stopped counters, never substitute a live sample."""
    return {r["flow"]: r for r in traffic_rows if r.get("phase") == "final" and r["transmit"] == "stopped"}


def slope_per_hour(points):
    """Least-squares slope of [(elapsed_s, value)] in value units per hour, or None."""
    if len(points) < 2:
        return None
    xs = [elapsed / 3600.0 for elapsed, _ in points]
    ys = [value for _, value in points]
    mean_x, mean_y = sum(xs) / len(xs), sum(ys) / len(ys)
    denominator = sum((x - mean_x) ** 2 for x in xs)
    if not denominator:
        return None
    return sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denominator


def run_windows(run_info, criteria):
    """Attempt-relative analysis windows in seconds after T0 (traffic start)."""
    windows = criteria["windows"]
    settle = windows["settle_min"] * 60
    stop = run_info.get("stop_elapsed_s")
    if stop is None:
        stop = run_info.get("actual_duration_s") or run_info.get("traffic", {}).get("duration_s", 0)
    stop = int(stop)
    start_end = settle + windows["start_window_min"] * 60
    return {"settle_end_s": settle, "stop_s": stop, "start": (settle, start_end),
            "end": (max(settle, stop - windows["end_window_min"] * 60), stop)}


def in_steady(elapsed, windows):
    return windows["settle_end_s"] <= elapsed < windows["stop_s"]


def mem_stats(points, windows, criteria, system=False):
    """Start/End medians, Peak, Growth and linear Rate (MB/h) over the steady window; points are in MB."""
    memory = criteria["memory"]
    steady = sorted((e, v) for e, v in points if in_steady(e, windows))
    start = [v for e, v in steady if windows["start"][0] <= e < windows["start"][1]]
    end = [v for e, v in steady if windows["end"][0] <= e < windows["end"][1]]
    stats = {"samples": len(steady), "start_mb": None, "end_mb": None, "growth_mb": None, "growth_pct": None,
             "peak_mb": round(max(v for _, v in steady), 1) if steady else None, "rate_mb_h": None}
    minimum = criteria["windows"]["min_steady_samples"]
    if len(steady) < minimum or not start or not end:
        stats.update(result=REVIEW, reason="{} steady-window samples (at least {} needed)".format(len(steady), minimum))
        return stats
    first, last = statistics.median(start), statistics.median(end)
    rate = slope_per_hour(steady)
    stats.update(start_mb=round(first, 1), end_mb=round(last, 1), growth_mb=round(last - first, 1),
                 growth_pct=round((last - first) * 100.0 / first, 2) if first else None,
                 rate_mb_h=None if rate is None else round(rate, 2), result=PASS, reason="")
    growth_mb, growth_pct = last - first, stats["growth_pct"]
    if system:
        if rate is not None and rate > memory["system_review_rate_mb_per_h"]:
            stats.update(result=REVIEW, reason="trend {:.1f} MB/h > {} MB/h".format(
                rate, memory["system_review_rate_mb_per_h"]))
    elif growth_mb >= memory["fail_growth_mb"] or (growth_pct is not None and growth_pct >= memory["fail_growth_pct"]):
        stats.update(result=FAIL, reason="grew {:.1f} MB ({}%)".format(growth_mb, growth_pct))
    elif rate is not None and rate > memory["review_rate_mb_per_h"]:
        stats.update(result=REVIEW, reason="trend {:.1f} MB/h > {} MB/h".format(
            rate, memory["review_rate_mb_per_h"]))
    return stats


PORT_COUNTERS = [("rx_ok", "RX_OK"), ("tx_ok", "TX_OK"), ("rx_err", "RX_ERR"), ("tx_err", "TX_ERR"),
                 ("rx_drp", "RX_DRP"), ("tx_drp", "TX_DRP"), ("queue_drops", "QUEUE_DROPS"),
                 ("flap_count", "FLAP_COUNT")]


def port_counter_changes(dut_rows, ports):
    """{port: {COUNTER: (start, end, change)}} from the first (after clear) and last DUT sample."""
    data = series(dut_rows, "port")
    result = {}
    for port in ports:
        for metric, label in PORT_COUNTERS:
            points = sorted(data.get((port, metric), []))
            if points:
                result.setdefault(port, {})[label] = (points[0][1], points[-1][1], points[-1][1] - points[0][1])
    return result


def read_snapshot(output_dir, prefix, name):
    path = os.path.join(output_dir, "snapshots", "{}_{}.txt".format(prefix, name))
    if not os.path.exists(path):
        return None
    with open(path) as f:
        text = f.read()
    return None if not text.strip() or "\nFAILED:" in text else text


def snapshot_changes(output_dir, legacy):
    """Post minus pre queue and PFC counters. Legacy runs took 'pre' before the clear, so post is the change."""
    def change(parse, name):
        post = read_snapshot(output_dir, "post", name)
        if post is None:
            return None
        pre = None if legacy else read_snapshot(output_dir, "pre", name)
        return parse(post), parse(pre) if pre else {}

    queues = None
    data = change(parse_queue_counters, "queue_counters")
    if data:
        post, pre = data
        queues = {port: {queue: {key: (value or 0) - ((pre.get(port, {}).get(queue) or {}).get(key) or 0)
                                 for key, value in counters.items()}
                         for queue, counters in port_queues.items()}
                  for port, port_queues in post.items()}
    pfc = None
    data = change(parse_pfc_counters, "pfc_counters")
    if data:
        post, pre = data
        pfc = {port: {direction: [(v or 0) - ((pre.get(port, {}).get(direction) or [0] * 8)[i] or 0)
                                  for i, v in enumerate(values)]
                      for direction, values in directions.items()}
               for port, directions in post.items()}
    return queues, pfc


def classify_syslog(lines, crash_patterns=None, ignore_patterns=None):
    """Return {"errors", "crash", "review", "ignored"} line lists."""
    crash_patterns = load_patterns(CRASH_PATTERNS_FILE) if crash_patterns is None else crash_patterns
    ignore_patterns = load_patterns(SYSLOG_IGNORE_FILE) if ignore_patterns is None else ignore_patterns
    result = {"errors": [], "crash": [], "review": [], "ignored": []}
    for line in lines:
        line = line.rstrip("\n")
        is_error = bool(SYSLOG_SEVERITY.search(line))
        if is_error:
            result["errors"].append(line)
        if any(p.search(line) for p in crash_patterns):
            result["crash"].append(line)
        elif is_error:
            result["ignored" if any(p.search(line) for p in ignore_patterns) else "review"].append(line)
    return result


SYSLOG_SEVERITY = re.compile(r" (ERR|CRIT|ALERT|EMERG) ")


def write_syslog_views(output_dir):
    """(Re)write the derived syslog files from syslog_run.log; returns the classification or None."""
    path = os.path.join(output_dir, SYSLOG_RUN_LOG)
    if not os.path.exists(path):
        return None
    with open(path, errors="replace") as f:
        result = classify_syslog(f)
    for name, key in ((SYSLOG_ERRORS_LOG, "errors"), (SYSLOG_CRASH_LOG, "crash"), (SYSLOG_REVIEW_LOG, "review")):
        with open(os.path.join(output_dir, name), "w") as f:
            f.write("".join(line + "\n" for line in result[key]))
    return result


def _short(items, limit=5):
    items = list(items)
    return "; ".join(items[:limit]) + (" (+{} more)".format(len(items) - limit) if len(items) > limit else "")


def evaluate(output_dir, criteria=None):
    """Compute the PASS / REVIEW / FAIL verdict of one attempt from its output directory."""
    run_info = load_json(os.path.join(output_dir, RUN_INFO_JSON))
    criteria = criteria or run_info.get("criteria") or load_criteria()
    if "windows" not in criteria:
        criteria = load_criteria()
    criteria = normalize_criteria(json.loads(json.dumps(criteria)))
    legacy = int(run_info.get("harness_version") or 1) < HARNESS_VERSION
    old_harness = "not collected by the earlier harness version"
    traffic_rows = load_csv(os.path.join(output_dir, TRAFFIC_CSV))
    dut_rows = load_csv(os.path.join(output_dir, DUT_CSV))
    events = load_csv(os.path.join(output_dir, EVENTS_CSV))
    traffic = run_info.get("traffic", {})
    ports = run_info.get("test_ports") or sorted({f["rx_port"] for f in traffic.get("flows", []) if "rx_port" in f})
    windows = run_windows(run_info, criteria)
    checks = []

    def add(number, name, result, detail):
        checks.append({"id": number, "check": name, "result": result, "detail": detail or "-"})

    by_category = {}
    for event in events:
        if event["severity"] in (SEVERITY_FAIL, SEVERITY_WARN):
            by_category.setdefault(event["category"], []).append(event)

    def event_result(*categories):
        found = [e for c in categories for e in by_category.pop(c, [])]
        fails = [e["message"] for e in found if e["severity"] == SEVERITY_FAIL]
        warns = [e["message"] for e in found if e["severity"] == SEVERITY_WARN]
        return (FAIL if fails else REVIEW if warns else PASS), fails, warns

    # 1. Loss on final stopped counters.
    expected_flows = {f["name"] for f in traffic.get("flows", [])}
    flows = final_traffic(traffic_rows)
    missing_flows = sorted(expected_flows - flows.keys())
    total_tx = sum(to_int(r["frames_tx"]) or 0 for r in flows.values())
    total_rx = sum(to_int(r["frames_rx"]) or 0 for r in flows.values())
    max_lost = criteria["traffic"]["max_lost_frames"]
    lossy, invalid = [], False
    for name, row in sorted(flows.items()):
        tx, rx = to_int(row["frames_tx"]), to_int(row["frames_rx"])
        bad = tx is None or rx is None or tx <= 0 or rx < 0
        invalid |= bad
        if bad or tx - rx > max_lost:
            lossy.append("{} lost {}".format(name, "unknown" if bad else "{:,}".format(tx - rx)))
    stable = run_info.get("final_counters_stable")
    complete_flows = bool(expected_flows) and not missing_flows
    if not complete_flows or lossy or invalid or stable is False:
        result = FAIL
    elif stable is None:
        result = REVIEW
    else:
        result = PASS
    add(1, "Lost frames = {} on every flow (Tx frames - Rx frames, final stopped counters)".format(max_lost), result,
        "{} / {} flows; Tx {:,}, Rx {:,}, lost {:,}{}{}{}".format(
            len(flows), len(expected_flows), total_tx, total_rx, total_tx - total_rx,
            "; missing: " + ", ".join(missing_flows) if missing_flows else "",
            "; " + _short(lossy) if lossy else "",
            "; final counters unstable" if stable is False else
            "; repeated final read " + ("not done (" + old_harness + ")" if stable is None else "matched")))
    overall_loss = ((total_tx - total_rx) * 100.0 / total_tx) if complete_flows and not invalid and total_tx else None

    # 2. Every flow transmits for the whole run.
    live_flows = {r["flow"] for r in traffic_rows if r.get("phase") == "running" and r["transmit"] == "started"
                  and (to_int(r["frames_tx"]) or 0) > 0}
    result, fails, warns = event_result("traffic", "traffic_loss")
    if expected_flows - live_flows:
        result, fails = FAIL, fails + ["no live Tx sample for " + ", ".join(sorted(expected_flows - live_flows))]
    add(2, "Every flow made Tx progress at every sample", result,
        _short(fails + warns) or "{} flows started and kept transmitting".format(len(expected_flows)))

    # 3. Duration and status.
    planned = int(traffic.get("duration_s", 0) or 0)
    actual = int(run_info.get("actual_duration_s") or 0)
    status = run_info.get("status", "unknown")
    result, fails, warns = event_result("execution", "operator")
    if not (planned > 0 and actual >= planned and status == "complete"):
        result = FAIL
    add(3, "Ran the full planned duration and completed normally", result,
        "planned {}, traffic ran {}, status {}{}".format(fmt_duration(planned), fmt_duration(actual), status,
                                                        "; " + _short(fails + warns) if fails or warns else ""))

    # 4. Evidence completeness.
    result, fails, warns = event_result("evidence", "coverage", "snapshot")
    missing_post = [n for n in REQUIRED_POST_SNAPSHOTS if read_snapshot(output_dir, "post", n) is None]
    if missing_post:
        if legacy and missing_post == ["pfcwd_stats"]:
            warns.append("post pfcwd_stats " + old_harness)
        else:
            fails.append("post snapshots missing: " + ", ".join(missing_post))
    if not complete_flows:
        fails.append("final traffic counters missing")
    syslog_info = run_info.get("syslog") or {}
    if not os.path.exists(os.path.join(output_dir, SYSLOG_RUN_LOG)):
        (warns if legacy else fails).append("full-run syslog " + (old_harness if legacy else "missing"))
    elif syslog_info.get("complete") is False:
        fails.append("full-run syslog incomplete: " + syslog_info.get("detail", "start marker not found"))
    poll = int(traffic.get("poll_interval_s") or 0)
    sample_times = sorted({int(r["elapsed_s"]) for r in dut_rows if r["category"] == "system"
                           and r["metric"] == "uptime_s" and int(r["elapsed_s"]) <= windows["stop_s"]})
    if poll and windows["stop_s"]:
        expected_samples = windows["stop_s"] // poll + 1
        missing_pct = max(0, expected_samples - len(sample_times)) * 100.0 / expected_samples
        gaps = [b - a for a, b in zip([0] + sample_times, sample_times + [windows["stop_s"]])]
        max_gap = max(gaps) if gaps else windows["stop_s"]
        if missing_pct > criteria["evidence"]["max_missing_samples_pct"] or \
                max_gap > criteria["evidence"]["max_sample_gap_min"] * 60:
            warns.append("{} of {} DUT samples, largest gap {}".format(
                len(sample_times), expected_samples, fmt_duration(max_gap)))
    else:
        max_gap = None
    result = FAIL if fails else REVIEW if warns else PASS
    add(4, "Evidence complete (final counters, pre/post snapshots, syslog, regular samples)", result,
        _short(fails + warns) or "{} DUT samples, largest gap {}, all snapshots and syslog present".format(
            len(sample_times), fmt_duration(max_gap or 0)))

    # 5./6. Memory.
    oom = None
    syslog = write_syslog_views(output_dir)
    if syslog is not None:
        oom = [line for line in syslog["crash"] if re.search(r"out of memory|killed process", line, re.I)]
    memory = []
    for category, metric in (("container", "mem_mib"), ("process", "rss_mib")):
        for (item, _), points in sorted(series(dut_rows, category, metric=metric).items()):
            memory.append(dict(mem_stats(mib_to_mb(points), windows, criteria), category=category, item=item))
    worst = max((RESULT_RANK[m["result"]] for m in memory), default=RESULT_RANK[REVIEW])
    result = [PASS, REVIEW, FAIL][worst] if memory else REVIEW
    notes = ["{} {}: {}".format(m["category"], m["item"], m["reason"]) for m in memory if m["result"] != PASS]
    if oom:
        result, notes = FAIL, ["OOM kill in syslog: " + oom[0][:160]] + notes
    limits = criteria["memory"]
    add(5, "No container or process memory leak", result,
        _short(notes) or "{} containers/processes; largest growth {} MB".format(
            len(memory), max((m["growth_mb"] for m in memory if m["growth_mb"] is not None), default="n/a")))

    system = series(dut_rows, "system", "dut")
    used = system.get(("dut", "used_mib"), [])
    sys_stats = dict(mem_stats(mib_to_mb(used), windows, criteria, system=True), category="system", item="memory used")
    memory.insert(0, sys_stats)
    notes = [sys_stats["reason"]] if sys_stats["result"] != PASS else []
    result = sys_stats["result"]
    total = system.get(("dut", "total_mib"), [])
    available = [v for e, v in system.get(("dut", "available_mib"), []) if e <= windows["stop_s"]]
    min_available_pct = None
    if total and available:
        min_available_pct = round(min(available) * 100.0 / total[0][1], 1)
        if min_available_pct < limits["system_min_available_pct"]:
            result = FAIL
            notes.append("available memory fell to {}% of total".format(min_available_pct))
    else:
        result = max(result, REVIEW, key=RESULT_RANK.get)
        notes.append("available memory samples missing")
    swap = sorted((e, v) for e, v in system.get(("dut", "swap_used_mib"), []) if e <= windows["stop_s"])
    if swap and swap[-1][1] > swap[0][1]:
        result = FAIL
        notes.append("swap grew {:.1f} -> {:.1f} MB".format(swap[0][1] * MB_PER_MIB, swap[-1][1] * MB_PER_MIB))
    disk_result, disk_fails, disk_warns = event_result("disk")
    if disk_warns or disk_fails:
        result = max(result, disk_result, key=RESULT_RANK.get)
        notes.extend(disk_fails + disk_warns)
    sys_stats["min_available_pct"] = min_available_pct
    add(6, "System memory healthy (available memory, swap, trend)", result,
        _short(notes) or "used {} -> {} MB, trend {} MB/h, lowest available {}% of total, swap unchanged".format(
            sys_stats["start_mb"], sys_stats["end_mb"], sys_stats["rate_mb_h"], min_available_pct))

    # 7.-10. Reboot/restart/core, links and port counters.
    result, fails, warns = event_result("reboot", "container", "core")
    add(7, "No reboot, container restart or new core file", result, _short(fails + warns) or "none detected")
    changes = port_counter_changes(dut_rows, ports)
    flaps = ["{} flap count +{:g}".format(p, c["FLAP_COUNT"][2]) for p, c in changes.items()
             if c.get("FLAP_COUNT", (0, 0, 0))[2] > 0]
    result, fails, warns = event_result("link")
    if flaps:
        result, fails = FAIL, flaps + fails
    add(8, "No link down or flap on test ports", result, _short(fails + warns) or "no flap, all test ports stayed up")
    errors = ["{} {} +{:,.0f}".format(p, k, c[k][2]) for p, c in changes.items() for k in ("RX_ERR", "TX_ERR")
              if k in c and c[k][2] > 0]
    result, fails, warns = event_result("port_errors")
    missing = [p for p in ports if "RX_ERR" not in changes.get(p, {})]
    if errors or missing:
        result = FAIL
    add(9, "RX_ERR / TX_ERR change = 0 on test ports", result,
        _short(errors + fails + ["no counters for " + ", ".join(missing)] if missing else errors + fails) or
        "no error counter increase")
    drops = ["{} {} +{:,.0f}".format(p, k, c[k][2]) for p, c in changes.items() for k in ("RX_DRP", "TX_DRP")
             if k in c and c[k][2] > 0]
    result, fails, warns = event_result("port_drops")
    if drops:
        result = max(result, REVIEW, key=RESULT_RANK.get)
    add(10, "RX_DRP / TX_DRP change = 0 on test ports", result, _short(drops) or "no drop counter increase")

    # 11.-13. Queues and PFC from the pre/post snapshots.
    queues, pfc = snapshot_changes(output_dir, legacy)
    lossless = {"UC{}".format(q) for q in criteria["queues"]["lossless_queues"]}
    result, fails, warns = event_result("queue_drops")
    notes = []
    if queues is None:
        result, notes = FAIL, ["queue counter snapshots missing"]
    else:
        for port in ports:
            for queue, counters in sorted(queues.get(port, {}).items()):
                if counters.get("drop_pkts", 0) > 0:
                    severity = FAIL if queue in lossless else REVIEW
                    result = max(result, severity, key=RESULT_RANK.get)
                    notes.append("{} {} dropped {:,}".format(port, queue, counters["drop_pkts"]))
    add(11, "No queue drops (lossless queue drop = FAIL, other queue drop = REVIEW)", result,
        _short(notes) or "no queue drops on test ports" + ("" if not legacy else " (post snapshot = change since clear)"))

    storms = None
    pfcwd = read_snapshot(output_dir, "post", "pfcwd_stats")
    if pfcwd is not None:
        storms = parse_pfcwd_storms(pfcwd)
    notes = []
    result = PASS
    pauses = {}
    if pfc is None:
        result, notes = FAIL, ["PFC counter snapshots missing"]
    else:
        for port in ports:
            for direction, values in pfc.get(port, {}).items():
                if sum(values) > 0:
                    pauses["{} {}".format(port, direction.upper())] = sum(values)
        if pauses:
            result = REVIEW
            notes.append("pause frames: " + ", ".join("{} {:,}".format(k, v) for k, v in sorted(pauses.items())))
    if storms:
        storm_ports = [k for k, v in storms.items() if v > 0]
        if storm_ports:
            result = FAIL
            notes.append("PFC watchdog storm on " + ", ".join(storm_ports))
    elif storms is None:
        result = max(result, REVIEW, key=RESULT_RANK.get)
        notes.append("show pfcwd stats " + (old_harness if legacy else "missing"))
    watchdog = ("PFC watchdog not configured on the DUT (show pfcwd stats is empty); with 0 pause frames no storm "
                "is possible" if storms == {} else "no watchdog storm")
    add(12, "No PFC watchdog storm (FAIL); no PFC pause frames (else REVIEW)", result,
        _short(notes) or "0 PFC pause frames Rx/Tx on test ports; " + watchdog)

    mapping = {str(k): v for k, v in criteria["queues"]["dscp_to_queue"].items()}
    share = criteria["queues"]["min_mapped_share_pct"]
    notes, result, mapped = [], PASS, []
    if queues is None or not complete_flows:
        result, notes = FAIL, ["queue counters or final flow counters missing"]
    else:
        flow_info = {f["name"]: f for f in traffic.get("flows", [])}
        for cls in traffic.get("traffic_classes", []):
            queue = mapping.get(str(cls["dscp"]))
            if queue is None:
                result = FAIL
                notes.append("DSCP {} has no expected queue in the criteria".format(cls["dscp"]))
                continue
            for port in ports:
                expected = sum(to_int(r["frames_rx"]) or 0 for n, r in flows.items()
                               if flow_info.get(n, {}).get("rx_port") == port
                               and flow_info.get(n, {}).get("traffic_class") == cls["name"])
                counted = queues.get(port, {}).get("UC{}".format(queue), {}).get("pkts", 0)
                if expected and counted < expected * share / 100.0:
                    result = FAIL
                    notes.append("{} DSCP {}: {:,} of {:,} frames on UC{}".format(
                        port, cls["dscp"], counted, expected, queue))
            mapped.append("DSCP {} -> UC{}".format(cls["dscp"], queue))
    add(13, "Traffic used the expected egress queue ({})".format(", ".join(mapped) or "per criteria"), result,
        _short(notes) or "at least {}% of each class's received frames counted on its queue on every test port".format(
            share))

    # 14. Syslog.
    if syslog is None:
        interval = series(dut_rows, "syslog", "dut", "error_lines").get(("dut", "error_lines"), [])
        count = int(sum(v for _, v in interval))
        add(14, "Syslog: no crash pattern (FAIL); no unexpected ERR/CRIT/ALERT/EMERG (else REVIEW)",
            REVIEW if legacy else FAIL,
            "full-run syslog {}; sampled intervals showed {} ERR/CRIT line(s)".format(
                old_harness if legacy else "missing", count))
        by_category.pop("syslog", None)
    else:
        result = FAIL if syslog["crash"] else REVIEW if syslog["review"] else PASS
        by_category.pop("syslog", None)
        add(14, "Syslog: no crash pattern (FAIL); no unexpected ERR/CRIT/ALERT/EMERG (else REVIEW)", result,
            "{} crash-pattern line(s), {} unexpected error line(s), {} ignored by syslog_ignore.txt{}".format(
                len(syslog["crash"]), len(syslog["review"]), len(syslog["ignored"]),
                "; first: " + (syslog["crash"] or syslog["review"])[0][:160]
                if syslog["crash"] or syslog["review"] else ""))

    # 15. Platform.
    result, fails, warns = event_result("platform", "temperature")
    temps = {}
    thresholds = parse_platform_temperature(read_snapshot(output_dir, "pre", "platform_temperature") or "")
    temperature = series(dut_rows, "temperature")
    for (sensor, metric), points in temperature.items():
        if metric == "temp_c":
            entry = temps.setdefault(sensor, {})
            entry["peak_c"] = max(v for _, v in points)
            entry["start_c"], entry["end_c"] = sorted(points)[0][1], sorted(points)[-1][1]
    for sensor, entry in temps.items():
        for key in ("high_th_c", "crit_high_th_c"):
            sampled = temperature.get((sensor, key))
            entry[key] = sampled[-1][1] if sampled else thresholds.get(sensor, {}).get(key)
        if entry["crit_high_th_c"] is not None and entry["peak_c"] >= entry["crit_high_th_c"]:
            result = FAIL
            fails.append("{} reached {} °C (critical {} °C)".format(sensor, entry["peak_c"], entry["crit_high_th_c"]))
        elif entry["high_th_c"] is not None and entry["peak_c"] >= entry["high_th_c"]:
            result = max(result, REVIEW, key=RESULT_RANK.get)
            warns.append("{} reached {} °C (high {} °C)".format(sensor, entry["peak_c"], entry["high_th_c"]))
    for kind in ("fan", "psu"):
        absent = {name for (name, _), _ in series(dut_rows, kind, metric="expected_absent").items()}
        for (name, _), points in series(dut_rows, kind, metric="status_ok").items():
            if name not in absent and any(not v for _, v in points):
                result = FAIL
                fails.append("{} {} not OK".format(kind.upper(), name))
    if not temps:
        result = max(result, REVIEW, key=RESULT_RANK.get)
        warns.append("no temperature samples")
    hottest = max(temps.items(), key=lambda kv: kv[1]["peak_c"], default=None)
    ok_detail = ("hottest {} at {} °C; all fans and PSUs OK".format(hottest[0], hottest[1]["peak_c"])
                 if hottest else "-")
    add(15, "Temperature below switch thresholds; all fans and PSUs OK", result, _short(fails + warns) or ok_detail)

    for category, found in sorted(by_category.items()):
        fails = [e["message"] for e in found if e["severity"] == SEVERITY_FAIL]
        if fails:
            add(len(checks) + 1, "No {} failures".format(category), FAIL, _short(fails))

    verdict = max((c["result"] for c in checks), key=RESULT_RANK.get, default=FAIL)
    return {
        "verdict": verdict,
        "checks": checks,
        "planned_duration_s": planned,
        "actual_duration_s": actual,
        "total_frames_tx": total_tx,
        "total_frames_rx": total_rx,
        "overall_loss_pct": overall_loss,
        "memory": memory,
        "port_counters": {p: {k: list(v) for k, v in c.items()} for p, c in changes.items()},
        "queues": queues,
        "pfc": pfc,
        "pfcwd_storms": storms,
        "temperatures": temps,
        "syslog_counts": None if syslog is None else {k: len(v) for k, v in syslog.items()},
        "windows": windows,
        "legacy_harness": legacy,
        "fail_event_count": sum(e["severity"] == SEVERITY_FAIL for e in events),
        "warn_event_count": sum(e["severity"] == SEVERITY_WARN for e in events),
        "generated_at": now_str(),
    }


def fmt_duration(seconds):
    seconds = int(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return "{}h {:02d}m {:02d}s".format(hours, minutes, secs)
