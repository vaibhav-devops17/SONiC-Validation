#!/usr/bin/env python3
"""Build a client facing soak report (Markdown + HTML, optional PNG graphs) from a soak run.

Usage:
    python3 generate_soak_report.py <soak_output_dir> [--customer NAME] [--prepared-by NAME]
                                    [--title TITLE] [--notes FILE]

Only the Python standard library is required. Graphs are added when matplotlib is installed.
The verdict is re-evaluated from the saved evidence every time, so the report can be regenerated
safely; it overwrites soak_report.md, soak_report.html and graphs/.
"""

import argparse
import base64
import html
import json
import os
import re
import sys
from collections import Counter, OrderedDict
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "files"))
import soak_lib as lib  # noqa: E402
import soak_run as run  # noqa: E402

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
except ImportError:      # pragma: no cover - graphs are optional
    plt = None

MAX_EVENT_ROWS = 100
TOP_ITEMS = 6
RESULT_CLASSES = ("PASS", "REVIEW", "FAIL", "INCOMPLETE")
SCOPE_NOTE = ("This traffic profile (85% load, full mesh, no oversubscription) creates no congestion, so lossless "
              "(PFC) behaviour under congestion is not covered by this test.")
GLOSSARY = [
    ["MB", "Megabyte = 1,000,000 bytes. Every memory value, threshold and graph in this report is in MB."],
    ["Gbps", "Gigabits per second (L2 = Ethernet frame bits, without preamble and inter-frame gap)."],
    ["ns", "Nanosecond = one billionth of a second; 1,000 ns = 1 microsecond (µs)."],
    ["°C", "Degrees Celsius."],
    ["dBm", "Optical power relative to 1 milliwatt (0 dBm = 1 mW)."],
    ["mA", "Milliampere, the laser bias current of a transceiver."],
    ["W", "Watt, electrical power delivered by a power supply."],
    ["%", "Percent. CPU % is the share of total CPU time that was busy."],
    ["T_base", "Time the DUT counters were cleared and the pre-test snapshots were taken."],
    ["T0", "Traffic start. All elapsed times in this report are measured from T0."],
    ["T_stop", "Time traffic was stopped. Samples after T_stop are excluded from trends."],
    ["Settle period", "First minutes after T0 while traffic and buffers stabilise; not used for trends."],
    ["Steady window", "From the end of the settle period to T_stop; used for memory Start, End, Peak and Rate."],
    ["DSCP", "Differentiated Services Code Point: the IP header field that selects the traffic class."],
    ["UCn", "Unicast egress queue n of a switch port."],
    ["PFC", "Priority Flow Control (IEEE 802.1Qbb): pause frames that make a queue lossless."],
    ["PFC watchdog", "SONiC feature that detects a queue stuck by PFC pause frames (a 'PFC storm')."],
    ["DOM", "Digital Optical Monitoring: temperature, power and bias read from a transceiver."],
    ["RSS", "Resident Set Size: physical memory used by one process."],
]


class Doc(object):
    """Minimal document model rendered to both Markdown and HTML."""

    def __init__(self):
        self.blocks = []
        self.shading = None

    def h(self, level, text):
        self.blocks.append(("h", level, text))

    def p(self, text):
        self.blocks.append(("p", text))

    def note(self, text):
        self.blocks.append(("note", text))

    def ul(self, items):
        self.blocks.append(("ul", list(items)))

    def table(self, header, rows, empty="None recorded."):
        self.blocks.append(("table", header, [[("-" if c is None else str(c)) for c in r] for r in rows], empty))

    def img(self, path, caption):
        self.blocks.append(("img", path, caption))

    def markdown(self):
        out = []
        for block in self.blocks:
            kind = block[0]
            if kind == "h":
                out.append("{} {}\n".format("#" * block[1], block[2]))
            elif kind == "p":
                out.append(block[1] + "\n")
            elif kind == "note":
                out.append("_{}_\n".format(block[1]))
            elif kind == "ul":
                out.append("\n".join("- " + i for i in block[1]) + "\n")
            elif kind == "table":
                header, rows = block[1], block[2]
                if not rows:
                    out.append("_{}_\n".format(block[3]))
                    continue
                esc = [[c.replace("|", "\\|") for c in r] for r in rows]
                out.append("| " + " | ".join(header) + " |")
                out.append("|" + "|".join("---" for _ in header) + "|")
                out.extend("| " + " | ".join(r) + " |" for r in esc)
                out.append("")
            elif kind == "img":
                out.append("![{}]({})\n".format(block[2], block[1]))
        return "\n".join(out)

    def html(self, title, output_dir):
        sections = [b[2] for b in self.blocks if b[:2] == ("h", 2)]
        out = ["<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
               "<meta name='viewport' content='width=device-width, initial-scale=1'>"
               "<title>{}</title>".format(html.escape(title)),
               "<style>body{font:16px/1.5 system-ui,sans-serif;margin:0;color:#182a42;background:#edf2f8}"
               "main{max-width:1180px;margin:auto;padding:clamp(12px,4vw,36px)}"
               "h1{padding:1rem 1.4rem;background:#17365d;color:white;border-radius:12px}"
               "h2{color:#19497a;border-bottom:1px solid #c6d6e8;margin-top:2rem}"
               "nav,.table,figure{background:white;border:1px solid #d5e0ec;border-radius:8px}"
               "nav{padding:.75rem;display:flex;flex-wrap:wrap;gap:.45rem 1rem}"
               "nav a{color:#19497a} .table{overflow:auto;margin:8px 0 18px}"
               "table{width:100%;border-collapse:collapse;font-size:.86rem}"
               "th,td{border-bottom:1px solid #e1e9f2;padding:8px 10px;text-align:left;vertical-align:top}"
               "th{background:#e2ebf5}tr:nth-child(even){background:#f7faff}"
               ".PASS{background:#dcf4e3;color:#075b34;font-weight:bold}"
               ".REVIEW{background:#fff0c0;color:#6b4a00;font-weight:bold}"
               ".FAIL,.INCOMPLETE{background:#ffe5e2;color:#8f2922;font-weight:bold}"
               ".note{color:#3f536b;font-style:italic;margin:4px 0 12px}"
               "figure{padding:12px;margin:12px 0}"
               "img{display:block;width:100%;height:auto}figcaption{color:#3f536b;margin-top:6px}"
               "</style></head><body><main>"]
        section = 0
        for block in self.blocks:
            kind = block[0]
            if kind == "h":
                if block[1] == 2:
                    section += 1
                anchor = " id='section-{}'".format(section) if block[1] == 2 else ""
                out.append("<h{0}{1}>{2}</h{0}>".format(block[1], anchor, html.escape(block[2])))
                if block[1] == 1:
                    out.append("<nav aria-label='Report sections'>" + "".join(
                        "<a href='#section-{}'>{}</a>".format(i, html.escape(name))
                        for i, name in enumerate(sections, 1)) + "</nav>")
            elif kind == "p":
                out.append("<p>{}</p>".format(_inline_html(block[1])))
            elif kind == "note":
                out.append("<p class='note'>{}</p>".format(_inline_html(block[1])))
            elif kind == "ul":
                out.append("<ul>" + "".join("<li>{}</li>".format(_inline_html(i)) for i in block[1]) + "</ul>")
            elif kind == "table":
                header, rows = block[1], block[2]
                if not rows:
                    out.append("<p><i>{}</i></p>".format(html.escape(block[3])))
                    continue
                out.append("<div class='table'><table><tr>" +
                           "".join("<th scope='col'>{}</th>".format(html.escape(h)) for h in header) + "</tr>")
                for row in rows:
                    out.append("<tr>" + "".join("<td class='{}'>{}</td>".format(
                        cell if cell in RESULT_CLASSES else "", html.escape(cell)) for cell in row) + "</tr>")
                out.append("</table></div>")
            elif kind == "img":
                encoded = base64.b64encode((Path(output_dir) / block[1]).read_bytes()).decode("ascii")
                caption = html.escape(block[2])
                out.append("<figure><img alt='{0}' src='data:image/png;base64,{1}'>"
                           "<figcaption>{0}</figcaption></figure>".format(caption, encoded))
        out.append("</main></body></html>")
        return "\n".join(out)


def _inline_html(text):
    text = html.escape(text)
    parts = text.split("**")
    return "".join("<b>{}</b>".format(p) if i % 2 else p for i, p in enumerate(parts))


def _num(value, digits=1):
    num = lib.to_float(value)
    if num is None:
        return "-"
    if num.is_integer() and abs(num) >= 100:
        return "{:,}".format(int(num))
    return "{:,.{}f}".format(num, digits)


def _count(value):
    counter = lib.to_int(value)
    return "-" if counter is None else "{:,}".format(counter)


def _plot(doc, output_dir, name, title, ylabel, lines, reference=None):
    """lines: {label: [(elapsed_s, value), ...]}. Returns the relative image path or None."""
    if plt is None or not any(lines.values()):
        return None
    graph_dir = os.path.join(output_dir, "graphs")
    os.makedirs(graph_dir, exist_ok=True)
    fig, ax = plt.subplots(figsize=(11, 4))
    for label, points in lines.items():
        if points:
            points = sorted(points)
            ax.plot([x / 3600.0 for x, _ in points], [y for _, y in points], label=label,
                    linewidth=1.45, marker="o" if len(points) <= 30 else None, markersize=3)
    if reference:
        ax.axhline(reference[1], color="#555555", linestyle="--", linewidth=1, label=reference[0])
    shading = doc.shading or {}
    if shading.get("settle"):
        ax.axvspan(shading["settle"][0] / 3600.0, shading["settle"][1] / 3600.0, color="#c9d6e6", alpha=0.45,
                   label="settle period (not used for trends)")
    if shading.get("post"):
        ax.axvspan(shading["post"] / 3600.0, ax.get_xlim()[1], color="#f2d7c9", alpha=0.45,
                   label="after traffic stop")
    for restart in shading.get("restarts", ()):
        ax.axvline(restart / 3600.0, color="#b65324", linewidth=1.3, linestyle=":")
    ax.set_title(title)
    ax.set_xlabel("Elapsed time since traffic start (hours)")
    ax.set_ylabel(ylabel)
    ax.grid(True, linestyle="--", alpha=0.28)
    ax.legend(fontsize=8, loc="best", ncol=2)
    fig.tight_layout()
    path = os.path.join(graph_dir, name + ".png")
    fig.savefig(path, dpi=110)
    plt.close(fig)
    return os.path.join("graphs", name + ".png")


def _chart(doc, output_dir, name, title, units, lines, explanation, limit=None, reference=None):
    lines = {k: v for k, v in lines.items() if v}
    if limit is not None:
        lines = OrderedDict(sorted(lines.items(), key=lambda item: -max(v for _, v in item[1]))[:limit])
    image = _plot(doc, output_dir, name, title, units, lines, reference)
    if image:
        doc.img(image, title)
        doc.note(explanation)


def _report_evidence(folder):
    """Return original run data or a checkpoint-aware view of the hourly layout."""
    plan = lib.load_json(Path(folder) / run.PLAN)
    if not plan:
        info = lib.load_json(Path(folder) / lib.RUN_INFO_JSON)
        data_files = (lib.TRAFFIC_CSV, lib.DUT_CSV, lib.EVENTS_CSV)
        return (info, lib.evaluate(folder), [lib.load_csv(Path(folder) / name) for name in data_files], [],
                [(dict(info, attempt=1, offset_s=0), None)])

    entries = list(run.attempts(folder))
    hours = list(run.checkpoints(folder))
    info = dict(plan["configuration"], status="starting")
    traffic, dut, events = [], [], []
    details = []
    for path, attempt in entries:
        number = attempt["attempt"]
        is_latest = path == entries[-1][0]
        offset = attempt["offset_s"]
        # A partial hour can be replayed. Keep its original raw evidence but don't plot it twice.
        hour_dirs = [Path(folder) / h["hour"] for h in hours if h["attempt"] == number]
        for name, output in ((lib.TRAFFIC_CSV, traffic), (lib.DUT_CSV, dut), (lib.EVENTS_CSV, events)):
            sources = [path] if is_latest or name == lib.EVENTS_CSV else hour_dirs
            for source in sources:
                for entry in lib.load_csv(source / name):
                    entry["elapsed_s"] = int(entry["elapsed_s"]) + offset
                    entry["attempt"] = number
                    output.append(entry)
        details.append((attempt, path))
    if entries:
        last = entries[-1][1]
        info.update({k: v for k, v in last.items() if k not in ("status",)})
        info.update(start_time=entries[0][1].get("start_time"), end_time=last.get("end_time"),
                    status=last["status"] if len(entries) == 1 else "resumed / " + last["status"])
    return info, run.combined_summary(folder, entries, hours), [traffic, dut, events], hours, details


def _speed_gbps(speed):
    match = re.search(r"(\d+)_?gbps", str(speed or "").lower())
    return int(match.group(1)) if match else None


def _avg_frame_bytes(frame):
    if str(frame).lower() == "imix":
        return (64 * 7 + 570 * 4 + 1518) / 12.0
    return lib.to_float(frame)


def _sensor_description(name):
    if re.match(r"et-\d+/\d+/\d+", name):
        return "Optical/copper transceiver in front-panel port " + name
    if name.upper().startswith("SSD"):
        return "Internal SSD (system disk)"
    if name.upper().startswith("PSU"):
        return "Power supply internal temperature"
    if name.upper().startswith("CPU") or "core" in name.lower():
        return "Control-plane CPU"
    match = re.search(r"\((\d+)-00([0-9a-f]{2})\)", name, re.I)
    if match:
        return "Switch board sensor (I2C bus {}, address 0x{})".format(match.group(1), match.group(2))
    return "Switch platform sensor"


def _natural(text):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", str(text))]


def _result_cell(result):
    return result if result in RESULT_CLASSES else (result or "-")


def build_report(output_dir, customer=None, prepared_by=None, title=None, notes=None):
    run_info, summary, rows, hours, attempts = _report_evidence(output_dir)
    traffic_rows, dut_rows, events = rows
    resumed = len(attempts) > 1
    latest_info, latest_path = attempts[-1] if attempts else ({}, None)
    if latest_path is not None:
        latest_info = lib.load_json(Path(latest_path) / lib.RUN_INFO_JSON) or latest_info

    dut = run_info.get("dut", {})
    hwsku = dut.get("hwsku")
    tgen = run_info.get("tgen", {})
    traffic = run_info.get("traffic", {})
    criteria = latest_info.get("criteria") if "windows" in (latest_info.get("criteria") or {}) else lib.load_criteria()
    criteria = lib.normalize_criteria(json.loads(json.dumps(criteria)))
    windows = summary.get("windows") or lib.run_windows(latest_info, criteria)
    offset = attempts[-1][0].get("offset_s", 0) if attempts else 0
    label = lambda port: lib.port_label(port, hwsku)  # noqa: E731
    title = title or "{} Soak Test Report - {}".format(
        run.duration_label(traffic.get("duration_s", 0)), hwsku or dut.get("hostname", "DUT"))
    verdict = summary.get("verdict", "UNKNOWN")

    graph_dir = Path(output_dir) / "graphs"
    for stale in graph_dir.glob("*.png") if graph_dir.is_dir() else ():
        stale.unlink()
    doc = Doc()
    doc.shading = {"settle": (offset, offset + windows["settle_end_s"]), "post": offset + windows["stop_s"],
                   "restarts": [a["offset_s"] for a, _ in attempts[1:]]}
    doc.h(1, title)
    meta = []
    if customer:
        meta.append("**Customer:** " + customer)
    if prepared_by:
        meta.append("**Prepared by:** " + prepared_by)
    meta.append("**Image under test:** {}".format(dut.get("os_version") or "-"))
    meta.append("**Report generated:** " + lib.now_str())
    doc.ul(meta)

    # 1. Executive summary
    checks = summary.get("checks", [])
    doc.h(2, "1. Executive Summary")
    doc.p("**Overall result: {}**".format(verdict))
    doc.p("PASS = every criterion met. REVIEW = no failure, but an item needs an engineer's explanation "
          "(listed below). FAIL = at least one criterion not met. INCOMPLETE = the run has not finished.")
    loss = summary.get("overall_loss_pct")
    if verdict == "INCOMPLETE":
        sampled = max((int(r["elapsed_s"]) for r in traffic_rows + dut_rows), default=None)
        doc.p("Partial report from saved samples. Evidence recorded through {} of {} planned. "
              "This is not a full-duration result.".format(
                  lib.fmt_duration(sampled) if sampled is not None else "no samples yet",
                  lib.fmt_duration(summary.get("planned_duration_s", 0))))
    doc.p("Traffic ran {} of {} planned. Final stopped counters: {} frames sent, {} received, {} lost{}.".format(
        lib.fmt_duration(summary.get("actual_duration_s", 0)), lib.fmt_duration(summary.get("planned_duration_s", 0)),
        _count(summary.get("total_frames_tx")), _count(summary.get("total_frames_rx")),
        _count((summary.get("total_frames_tx") or 0) - (summary.get("total_frames_rx") or 0))
        if summary.get("total_frames_tx") is not None else "-",
        "" if loss is None else " ({:.8g}%)".format(loss)))
    doc.table(["Time point", "Value"], [
        ["T_base (counters cleared, pre-test snapshots)", latest_info.get("t_base") or "not recorded (earlier harness)"],
        ["T0 (traffic start)", latest_info.get("start_time")],
        ["T_stop (traffic stop)", latest_info.get("stop_time") or "T0 + {}".format(
            lib.fmt_duration(windows["stop_s"]))],
        ["Settle period (excluded from trends)", "T0 to T0 + {}".format(lib.fmt_duration(windows["settle_end_s"]))],
        ["Memory Start window", "T0 + {} to T0 + {}".format(*map(lib.fmt_duration, windows["start"]))],
        ["Memory End window", "T0 + {} to T_stop".format(lib.fmt_duration(windows["end"][0]))],
    ])
    doc.note(SCOPE_NOTE)
    doc.table(["#", "Criterion", "Result", "Measured"],
              [[c.get("id", i), c["check"], _result_cell(c["result"]), c["detail"]] for i, c in enumerate(checks, 1)])
    review = [c for c in checks if c["result"] == lib.REVIEW]
    if review:
        doc.p("**Items to review:**")
        doc.ul(["#{} {}: {}".format(c.get("id", "-"), c["check"], c["detail"]) for c in review])
    if summary.get("legacy_harness"):
        doc.note("This run was recorded by an earlier harness version. Evidence that version did not collect "
                 "(full-run syslog, PFC watchdog statistics, repeated final counter read) is marked REVIEW, not FAIL.")

    if hours:
        doc.h(3, "Hourly checkpoints")
        doc.note("A checkpoint closes every hour of traffic. Hour PASS means the live checks in that hour passed; "
                 "zero loss is confirmed only once, on the final stopped counters.")
        hour_rows = []
        latest_attempt = attempts[-1][0].get("attempt") if attempts else None
        for h in hours:
            # Samples taken after T_stop (post-traffic) are not part of any traffic hour.
            samples = [s for s in lib.load_csv(Path(output_dir) / h["hour"] / lib.RESOURCE_CSV)
                       if h["attempt"] != latest_attempt or int(s["elapsed_s"]) < windows["stop_s"]]
            cpu = [v for s in samples if (v := lib.to_float(s.get("cpu_pct"))) is not None]
            mem = [lib.mb(v) for s in samples if (v := lib.to_float(s.get("memory_used_mib"))) is not None]
            hour_rows.append([h["hour"], "{} - {}".format(lib.fmt_duration(h["start_s"]), lib.fmt_duration(h["end_s"])),
                              _result_cell(h["verdict"]), h["dut_samples"], h["fail_events"], h["warn_events"],
                              _num(max(cpu)) if cpu else "-", _num(max(mem)) if mem else "-"])
        partial = Path(output_dir) / "{:02d}".format(len(hours) + 1)
        samples = lib.load_csv(partial / lib.RESOURCE_CSV) if verdict == "INCOMPLETE" else []
        if samples:
            severities = Counter(e["severity"] for e in lib.load_csv(partial / lib.EVENTS_CSV))
            cpu = [v for s in samples if (v := lib.to_float(s.get("cpu_pct"))) is not None]
            mem = [lib.mb(v) for s in samples if (v := lib.to_float(s.get("memory_used_mib"))) is not None]
            hour_rows.append([partial.name, "Partial hour; saved samples only", "INCOMPLETE", len(samples),
                              severities[lib.SEVERITY_FAIL], severities[lib.SEVERITY_WARN],
                              _num(max(cpu)) if cpu else "-", _num(max(mem)) if mem else "-"])
        doc.table(["Hour", "Elapsed", "Result", "DUT samples", "FAIL events", "WARN events", "Peak CPU (%)",
                   "Peak memory used (MB)"], hour_rows)
    if resumed:
        doc.p("**Interrupted and resumed.** Completed hours are kept; counters reset at each restart, so this run "
              "is not a continuous qualification.")
        doc.table(["Attempt", "Offset", "Start", "End", "State"],
                  [[a["attempt"], lib.fmt_duration(a["offset_s"]), a.get("start_time"), a.get("end_time"),
                    a.get("status")] for a, _ in attempts])

    # 2. Objective and method
    doc.h(2, "2. Objective and Method")
    doc.p("Verify that the switch forwards sustained traffic without loss and stays healthy for the whole run. "
          "A soak test finds problems that only appear over time: memory leaks, process or container crashes, "
          "reboots, link flaps, error counters, queue drops and thermal problems.")
    doc.p("Method: continuous full-mesh traffic in the style of RFC 2889 section 5.1 (fully meshed throughput) with "
          "a long-duration service test in the style of ITU-T Y.1564. The pass/fail thresholds are "
          "project-defined (section 5).")
    doc.ul([
        "T_base: clear DUT port, queue and PFC counters, write a start marker into syslog, save pre-test snapshots.",
        "T0: start traffic. Every {} read per-flow Ixia counters and DUT health (CPU, memory per container and "
        "process, ports, queues, optics, temperatures, fans, PSUs, cores, container restarts, uptime).".format(
            lib.fmt_duration(traffic.get("poll_interval_s", 0))),
        "T_stop: stop traffic, read the final Ixia counters until two reads {} s apart match, save post-test "
        "snapshots and copy the complete syslog between the start and end markers.".format(
            criteria["final_counter_read"]["interval_s"]),
    ])

    # 3. Setup
    doc.h(2, "3. Test Setup")
    doc.table(["Item", "Value"], [
        ["Testbed", run_info.get("testbed")],
        ["DUT hostname", dut.get("hostname")],
        ["Hardware SKU", hwsku],
        ["Platform", dut.get("platform")],
        ["ASIC vendor", dut.get("asic_type")],
        ["SONiC image / build", dut.get("os_version")],
        ["Port speed", "{} Gbps".format(_speed_gbps(tgen.get("speed"))) if _speed_gbps(tgen.get("speed"))
         else tgen.get("speed")],
        ["Techsupport dump", run_info.get("techsupport") or "Not collected"],
    ])
    doc.p("Connectivity (each DUT port is cabled directly to a traffic generator port):")
    doc.table(["DUT port (SONiC name and front-panel name)", "Traffic generator card/port"],
              [[label(p.get("dut_port")), "/".join(p["tgen_port"].split(";")[-2:]) if p.get("tgen_port") else None]
               for p in tgen.get("port_map", [])])

    # 4. Traffic profile
    doc.h(2, "4. Traffic Profile")
    frame = traffic.get("frame_size", "")
    frame_desc = "IMIX (64 B x7, 570 B x4, 1518 B x1)" if str(frame).lower() == "imix" else "{} bytes".format(frame)
    speed = _speed_gbps(tgen.get("speed"))
    ports = run_info.get("test_ports") or []
    avg = _avg_frame_bytes(frame)
    rate = lib.to_float(traffic.get("rate_pct_per_rx_port"))
    expected_gbps = (rate / 100.0 * speed * len(ports) * avg / (avg + 20)
                     if speed and avg and rate and ports else None)
    doc.table(["Parameter", "Value"], [
        ["Pattern", traffic.get("pattern")],
        ["Offered load per DUT egress port", "{}% of line rate".format(traffic.get("rate_pct_per_rx_port"))],
        ["Frame size", frame_desc],
        ["Traffic classes", ", ".join("{} (DSCP {}, priority {}, expected queue UC{})".format(
            c["name"], c["dscp"], c["priority"], criteria["queues"]["dscp_to_queue"].get(
                c["dscp"], criteria["queues"]["dscp_to_queue"].get(str(c["dscp"]), "?")))
            for c in traffic.get("traffic_classes", []))],
        ["Number of flows", traffic.get("flow_count")],
        ["Expected aggregate L2 receive rate", "{:.2f} Gbps".format(expected_gbps) if expected_gbps else "-"],
        ["Planned duration", lib.fmt_duration(traffic.get("duration_s", 0))],
        ["Sampling interval", lib.fmt_duration(traffic.get("poll_interval_s", 0))],
    ])

    # 5. Criteria
    doc.h(2, "5. Pass / Review / Fail Criteria")
    mem = criteria["memory"]
    doc.table(["#", "Criterion", "PASS", "REVIEW", "FAIL"], [
        [1, "Frame loss (final stopped counters)", "Lost frames = {} on every flow".format(
            criteria["traffic"]["max_lost_frames"]), "-", "Any flow lost a frame, or final counters missing/unstable"],
        [2, "Traffic continuity", "Every flow transmits at every sample", "Live loss seen in an interval",
         "A flow stopped transmitting"],
        [3, "Duration", "Full planned duration, normal completion", "-", "Stopped early or aborted"],
        [4, "Evidence", "All samples, snapshots, final counters and syslog present",
         "> {}% samples missing or gap > {} min".format(criteria["evidence"]["max_missing_samples_pct"],
                                                         criteria["evidence"]["max_sample_gap_min"]),
         "Final counters, pre/post snapshots or syslog missing"],
        [5, "Container / process memory", "Growth below both limits",
         "Steady trend > {} MB/h".format(mem["review_rate_mb_per_h"]),
         "Growth ≥ {} MB OR ≥ {}% (either one alone fails), or OOM kill".format(
             mem["fail_growth_mb"], mem["fail_growth_pct"])],
        [6, "System memory", "Available memory ≥ {}% of total, swap unchanged".format(mem["system_min_available_pct"]),
         "Used-memory trend > {} MB/h".format(mem["system_review_rate_mb_per_h"]),
         "Available memory < {}% of total, or swap grew".format(mem["system_min_available_pct"])],
        [7, "Stability", "No reboot, container restart or new core file", "-", "Any of these"],
        [8, "Links", "Test ports stay up, flap count unchanged", "-", "Any link down or flap"],
        [9, "Port errors", "RX_ERR and TX_ERR change = 0", "-", "Any increase"],
        [10, "Port drops", "RX_DRP and TX_DRP change = 0", "Any increase", "-"],
        [11, "Queue drops", "No queue drops", "Drops on a lossy queue", "Drops on a lossless queue (UC{})".format(
            ", UC".join(str(q) for q in criteria["queues"]["lossless_queues"]))],
        [12, "PFC", "0 pause frames, no PFC watchdog storm", "Pause frames seen", "PFC watchdog storm"],
        [13, "Queue mapping", "≥ {}% of each class counted on its expected queue".format(
            criteria["queues"]["min_mapped_share_pct"]), "-", "Traffic on the wrong queue"],
        [14, "Syslog", "No unexpected ERR/CRIT/ALERT/EMERG line", "Unexpected error line",
         "Crash pattern (segfault, OOM kill, kernel panic, SAI failure, orchagent/syncd exit)"],
        [15, "Platform", "Temperatures below high threshold, fans and PSUs OK", "Temperature ≥ high threshold",
         "Temperature ≥ critical threshold, fan or PSU fault"],
    ])
    doc.note("Memory Start and End are medians of the samples in the Start and End windows (section 1); Rate is the "
             "least-squares slope over the steady window. 1 MB = 1,000,000 bytes.")

    # 6. Traffic results
    doc.h(2, "6. Traffic Results")
    final = lib.final_traffic(traffic_rows)
    flows = {f["name"]: f for f in traffic.get("flows", [])}
    doc.p("Final counters read after traffic stopped. Latency is in ns (nanoseconds; 1,000 ns = 1 µs).")
    doc.table(["Flow", "Tx port -> Rx port", "Class", "Tx frames", "Rx frames", "Lost frames",
               "Latency min (ns)", "Latency avg (ns)", "Latency max (ns)"],
              [[name, "{} -> {}".format(label(flows.get(name, {}).get("tx_port")),
                                        label(flows.get(name, {}).get("rx_port"))),
                flows.get(name, {}).get("traffic_class", "-"), _count(r["frames_tx"]), _count(r["frames_rx"]),
                _count((lib.to_int(r["frames_tx"]) or 0) - (lib.to_int(r["frames_rx"]) or 0)),
                _num(r["latency_min_ns"], 0), _num(r["latency_avg_ns"], 0), _num(r["latency_max_ns"], 0)]
               for name, r in sorted(final.items())], empty="Final stopped counters are missing.")
    samples = {}
    for row in traffic_rows:
        if row.get("phase") == "running":
            samples.setdefault((row.get("attempt", 1), int(row["elapsed_s"])), {})[row["flow"]] = row
    rx_gbps, latency = {}, {}
    for (attempt, elapsed), sample in samples.items():
        if not flows or sample.keys() != flows.keys():
            continue
        rates = [lib.to_float(r.get("rx_rate_bps")) for r in sample.values()]
        if None not in rates:
            rx_gbps.setdefault("measured", []).append((elapsed, sum(rates) / 1e9))
        latencies = [lib.to_float(r.get("latency_avg_ns")) for r in sample.values()]
        if None not in latencies:
            latency.setdefault("highest flow average", []).append((elapsed, max(latencies)))
    _chart(doc, output_dir, "throughput", "Aggregate L2 receive rate at the traffic generator (Gbps)", "Gbps",
           rx_gbps, "Sum of the receive rate of all flows at each sample. A flat line at the expected rate shows the "
           "switch forwarded the full offered load for the whole run; a dip would mean loss or a link problem.",
           reference=("expected {:.2f} Gbps".format(expected_gbps), expected_gbps) if expected_gbps else None)
    _chart(doc, output_dir, "latency", "Highest per-flow average latency (ns)", "ns", latency,
           "For each sample, the average latency of the slowest flow. A flat line shows no queue build-up "
           "(no congestion) during the run.")

    # 7. Port counters
    doc.h(2, "7. DUT Port Counters (test ports)")
    doc.note("Counters were cleared at T_base, so Start is the first sample after the clear and Change = End - Start.")
    port_rows = []
    for port, counters in sorted(summary.get("port_counters", {}).items(), key=lambda kv: lib.to_int(
            re.sub(r"\D", "", kv[0]) or 0)):
        for name, (first, last, change) in counters.items():
            port_rows.append([label(port), name, _count(first), _count(last), _count(change)])
    doc.table(["Port", "Counter", "Start", "End", "Change"], port_rows)
    doc.note("RX_OK/TX_OK = frames received/sent; RX_ERR/TX_ERR = errored frames; RX_DRP/TX_DRP = frames dropped by "
             "the port; QUEUE_DROPS = drops on any egress queue; FLAP_COUNT = link down/up transitions.")

    # 8. Queues and PFC
    doc.h(2, "8. Egress Queues and PFC")
    queues, pfc = summary.get("queues"), summary.get("pfc")
    mapping = {str(k): v for k, v in criteria["queues"]["dscp_to_queue"].items()}
    lossless = set(criteria["queues"]["lossless_queues"])
    doc.p("Expected mapping on the DUT: " + "; ".join(
        "DSCP {} -> queue UC{} ({})".format(d, q, "lossless, PFC enabled" if q in lossless else "lossy")
        for d, q in sorted(mapping.items(), key=lambda kv: int(kv[0]))) + ".")
    queue_rows = []
    if queues:
        for port in ports:
            for cls in traffic.get("traffic_classes", []):
                queue = "UC{}".format(mapping.get(str(cls["dscp"]), "?"))
                sent = sum(lib.to_int(r["frames_rx"]) or 0 for n, r in final.items()
                           if flows.get(n, {}).get("rx_port") == port and flows.get(n, {}).get("traffic_class")
                           == cls["name"])
                counters = queues.get(port, {}).get(queue, {})
                queue_rows.append([label(port), "{} (DSCP {})".format(cls["name"], cls["dscp"]), queue, _count(sent),
                                   _count(counters.get("pkts")), _count(counters.get("drop_pkts"))])
    doc.table(["Port", "Traffic class", "Queue", "Frames received by Ixia from this port",
               "Packets counted on queue", "Queue drops"], queue_rows, empty="Queue counter snapshots are missing.")
    doc.note("Queue packets equal to (or slightly above, because of control traffic) the frames Ixia received prove "
             "each class used its expected queue. Values are post-test minus pre-test snapshot.")
    pfc_rows = [[label(port), _count(sum(pfc[port].get("rx", []))), _count(sum(pfc[port].get("tx", [])))]
                for port in ports if port in (pfc or {})]
    doc.table(["Port", "PFC pause frames received (all priorities)", "PFC pause frames sent (all priorities)"],
              pfc_rows, empty="PFC counter snapshots are missing.")
    storms = summary.get("pfcwd_storms")
    doc.note("PFC watchdog: " + ("not configured on this DUT (show pfcwd stats is empty). With 0 pause frames no "
                                 "storm is possible." if storms == {} else "statistics not collected."
                                 if storms is None else "{} storm(s) detected.".format(sum(storms.values()))))

    # 9. CPU and memory
    doc.h(2, "9. DUT CPU and Memory")
    memory = summary.get("memory", [])
    doc.table(["Type", "Name", "Start (MB)", "End (MB)", "Peak (MB)", "Growth (MB)", "Growth (%)",
               "Rate (MB/h)", "Result"],
              [[m["category"], m["item"], _num(m["start_mb"]), _num(m["end_mb"]), _num(m["peak_mb"]),
                _num(m["growth_mb"]), _num(m["growth_pct"], 2), _num(m["rate_mb_h"], 2),
                _result_cell(m["result"]) + (" - " + m["reason"] if m.get("reason") else "")]
               for m in sorted(memory, key=lambda m: (m["category"] != "system", -lib.RESULT_RANK.get(m["result"], 0),
                                                      -(m["end_mb"] or 0)))])
    doc.note("container = memory of one SONiC Docker container; process = RSS of one key daemon; system = memory "
             "used by the whole switch OS. Values are in MB.")
    system = lib.series(dut_rows, "system", "dut")
    _chart(doc, output_dir, "cpu", "DUT CPU utilisation (%)", "% of total CPU",
           {"CPU busy": system.get(("dut", "cpu_pct"), [])},
           "Share of total CPU time that was busy. Traffic is forwarded by the switch ASIC, not the CPU, so a low "
           "and flat line is expected; steady growth would point to a runaway process.")
    _chart(doc, output_dir, "memory", "DUT system memory (MB)", "MB",
           {"used": lib.mib_to_mb(system.get(("dut", "used_mib"), [])),
            "available": lib.mib_to_mb(system.get(("dut", "available_mib"), []))},
           "Memory used by the switch OS and memory still available. Flat lines in the steady window show no "
           "system-level leak.")
    containers = {item: lib.mib_to_mb(points)
                  for (item, _), points in lib.series(dut_rows, "container", metric="mem_mib").items()}
    _chart(doc, output_dir, "container_memory", "Container memory, {} largest (MB)".format(TOP_ITEMS), "MB",
           containers, "Memory of the largest SONiC containers. Flat lines mean no container leaks memory; the "
           "full list with Growth and Rate is in the table above.", limit=TOP_ITEMS)
    processes = {item: lib.mib_to_mb(points)
                 for (item, _), points in lib.series(dut_rows, "process", metric="rss_mib").items()}
    _chart(doc, output_dir, "process_memory", "Key daemon memory (RSS), {} largest (MB)".format(TOP_ITEMS), "MB",
           processes, "Physical memory of the key SONiC daemons (syncd, orchagent, redis-server, ...). Flat lines "
           "mean no daemon leaks memory.", limit=TOP_ITEMS)

    # 10. Platform
    doc.h(2, "10. Switch Platform Health (temperature, fans, power supplies)")
    doc.p("Read from the DUT with show platform temperature / fan / psustatus at every sample. All temperatures "
          "are in °C (degrees Celsius); thresholds are the switch's own high (warning) and critical limits.")
    temps = summary.get("temperatures", {})
    rated = [(s, t) for s, t in temps.items() if t.get("high_th_c") is not None]
    test_optics = {"et-0/0/{}".format(int(re.sub(r"\D", "", p) or 0) // (8 if "5130" in (hwsku or "") else 4))
                   for p in ports}
    shown = rated + [(s, t) for s, t in temps.items() if t.get("high_th_c") is None and
                     (s in test_optics or not s.startswith("et-"))]
    doc.table(["Sensor", "What it measures", "Start (°C)", "Peak (°C)", "End (°C)", "High threshold (°C)",
               "Critical threshold (°C)", "Margin to high threshold (°C)"],
              [[s, _sensor_description(s), _num(t.get("start_c")), _num(t.get("peak_c")), _num(t.get("end_c")),
                _num(t.get("high_th_c")), _num(t.get("crit_high_th_c")),
                _num(t["high_th_c"] - t["peak_c"]) if t.get("high_th_c") is not None else "no threshold"]
               for s, t in sorted(shown, key=lambda st: (st[1].get("high_th_c") is None, _natural(st[0])))],
              empty="No temperature samples.")
    doc.note("Transceivers in unused ports are not listed. Sensors without a threshold are reported by the platform "
             "without a limit and are shown for information only.")
    temp_series = lib.series(dut_rows, "temperature", metric="temp_c")
    _chart(doc, output_dir, "temperature", "Hottest {} sensors (°C)".format(TOP_ITEMS), "°C",
           {k[0]: v for k, v in temp_series.items()}, "Temperature of the hottest sensors over the run. Flat lines "
           "well below the thresholds in the table above show stable cooling under full load.", limit=TOP_ITEMS)
    fan_rows = []
    for (name, _), points in sorted(lib.series(dut_rows, "fan", metric="status_ok").items(),
                                    key=lambda kv: _natural(kv[0][0])):
        bad = sum(1 for _, v in points if not v)
        speed = [v for _, v in lib.series(dut_rows, "fan", name, "speed_pct").get((name, "speed_pct"), [])]
        fan_rows.append([name, "OK in all {} samples".format(len(points)) if not bad else
                         "NOT OK in {} sample(s)".format(bad),
                         "{} - {}".format(_num(min(speed), 0), _num(max(speed), 0)) if speed else "not reported"])
    doc.table(["Fan", "Status", "Speed (% of maximum), min - max"], fan_rows, empty="No fan samples.")
    psu_rows = []
    for (name, _), points in sorted(lib.series(dut_rows, "psu", metric="status_ok").items()):
        absent = lib.series(dut_rows, "psu", name, "expected_absent").get((name, "expected_absent"), [])
        bad = sum(1 for _, v in points if not v) - len(absent)
        power = [v for _, v in lib.series(dut_rows, "psu", name, "power_w").get((name, "power_w"), [])]
        psu_rows.append([name, "NOT OK in {} sample(s)".format(bad) if bad else
                         "Accepted as absent (baseline)" if absent else "OK in all {} samples".format(len(points)),
                         "{} / {} / {}".format(_num(min(power)), _num(sum(power) / len(power)), _num(max(power)))
                         if power else "not reported"])
    doc.table(["Power supply", "Status", "Output power (W) min / avg / max"], psu_rows, empty="No PSU samples.")

    # 11. DOM
    doc.h(2, "11. Transceiver Optics (test ports)")
    dom = lib.series(dut_rows, "dom")
    dom_rows = []
    for port in ports:
        row = [label(port)]
        for metric in ("temperature", "rx1power", "tx1power", "tx1bias"):
            values = [v for _, v in dom.get((port, metric), [])]
            row.append("{} / {}".format(_num(min(values), 2), _num(max(values), 2)) if values else "-")
        dom_rows.append(row)
    doc.table(["Port", "Module temperature (°C) min / max", "Rx power lane 1 (dBm) min / max",
               "Tx power lane 1 (dBm) min / max", "Tx bias lane 1 (mA) min / max"], dom_rows,
              empty="No optics data.")
    doc.note("Small min/max spread shows the optics stayed stable for the whole run.")

    # 12. Syslog
    doc.h(2, "12. Syslog")
    counts = summary.get("syslog_counts")
    if counts is None:
        interval = lib.series(dut_rows, "syslog", "dut", "error_lines").get(("dut", "error_lines"), [])
        doc.p("Full-run syslog was not collected by this harness version. ERR/CRIT lines found in the sampled "
              "intervals: {}.".format(int(sum(v for _, v in interval)) if interval else "not verified"))
    else:
        doc.table(["Category", "Lines", "File"], [
            ["All ERR/CRIT/ALERT/EMERG lines", counts["errors"], lib.SYSLOG_ERRORS_LOG],
            ["Crash patterns (FAIL)", counts["crash"], lib.SYSLOG_CRASH_LOG],
            ["Unexpected errors (REVIEW)", counts["review"], lib.SYSLOG_REVIEW_LOG],
            ["Known/ignored (syslog_ignore.txt, each with a reason)", counts["ignored"], "-"],
        ])
        doc.note("Complete syslog from T_base to T_stop, including rotated files, is in {}.".format(lib.SYSLOG_RUN_LOG))

    # 13. Events
    doc.h(2, "13. Events")
    notable = [e for e in events if e["severity"] in (lib.SEVERITY_FAIL, lib.SEVERITY_WARN)]
    if notable:
        doc.table(["Severity", "Category", "Count"],
                  [[s, c, n] for (s, c), n in sorted(Counter((e["severity"], e["category"]) for e in notable).items())])
        doc.table(["Time", "Elapsed", "Severity", "Category", "Message"],
                  [[e["timestamp"], lib.fmt_duration(int(e["elapsed_s"])), e["severity"], e["category"], e["message"]]
                   for e in notable[:MAX_EVENT_ROWS]])
    else:
        doc.p("No warning or failure events detected during the run.")

    # 14. Conclusion
    doc.h(2, "14. Conclusion")
    if notes:
        with open(notes) as f:
            for para in f.read().split("\n\n"):
                if para.strip():
                    doc.p(para.strip())
    else:
        doc.p("The soak test result is **{}**. {}".format(verdict, {
            lib.PASS: "All criteria in section 5 were met.",
            lib.REVIEW: "No criterion failed; the REVIEW items listed in section 1 are explained there.",
        }.get(verdict, "See the criteria table in section 1 and the events in section 13.")))

    # 15. Appendix
    doc.h(2, "15. Appendix - Evidence Files and Glossary")
    doc.table(["File", "Content"], [
        [run.PLAN + ", " + lib.SUMMARY_JSON, "Run plan with the thresholds used; final verdict"],
        ["attempts/NN/" + lib.RUN_INFO_JSON, "Setup, T_base/T0/T_stop, criteria, syslog capture status"],
        [lib.TRAFFIC_CSV, "Per-flow Ixia samples and final stopped counters"],
        [lib.DUT_CSV + ", " + lib.RESOURCE_CSV, "DUT health samples"],
        [lib.EVENTS_CSV, "Warnings and failures detected during the run"],
        ["snapshots/pre_*.txt, snapshots/post_*.txt", "DUT CLI output at T_base and after T_stop "
         "(interfaces, queues, PFC, PFC watchdog, platform, versions)"],
        [lib.SYSLOG_RUN_LOG, "Complete syslog of the run"],
        ["NN/ (01, 02, ...)", "Evidence per hour of traffic, with hour_summary.json"],
        ["raw_dut.txt, raw_ixia.txt", "Unparsed collector output for audit"],
    ])
    doc.table(["Term", "Meaning"], GLOSSARY)

    md_path = os.path.join(output_dir, "soak_report.md")
    html_path = os.path.join(output_dir, "soak_report.html")
    with open(md_path, "w") as f:
        f.write(doc.markdown())
    with open(html_path, "w") as f:
        f.write(doc.html(title, output_dir))
    return md_path, html_path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("output_dir", help="Soak test output directory")
    parser.add_argument("--customer", help="Customer name shown in the report")
    parser.add_argument("--prepared-by", help="Author shown in the report")
    parser.add_argument("--title", help="Report title")
    parser.add_argument("--notes", help="Text file with observations to include in the conclusion")
    args = parser.parse_args(argv)
    if not os.path.isdir(args.output_dir):
        parser.error("{} is not a directory".format(args.output_dir))
    if not any((Path(args.output_dir) / name).is_file() for name in (lib.RUN_INFO_JSON, run.PLAN)):
        parser.error("{} does not contain a run plan or legacy run_info.json".format(args.output_dir))
    if args.notes and not os.path.isfile(args.notes):
        parser.error("{} is not a notes file".format(args.notes))
    md_path, html_path = build_report(args.output_dir, args.customer, args.prepared_by, args.title, args.notes)
    print("Report written to:\n  {}\n  {}".format(md_path, html_path))
    if plt is None:
        print("matplotlib not installed: graphs were skipped")


if __name__ == "__main__":
    main()
