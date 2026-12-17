"""Long duration (soak) data plane test with a snappi traffic generator.

Continuous full-mesh traffic is sent between all traffic generator ports connected to the
DUT for an explicit --soak_duration (set to 259200 seconds for 72h). The test periodically
records traffic statistics and DUT health (CPU, memory, containers, port counters, optics,
temperature, fans, PSUs, syslog errors, core files) into CSV files and raises events on
degradations. At the end the run is evaluated against the pass/fail criteria and a summary is
written. Use tests/snappi_tests/soak/generate_soak_report.py to build the customer report.

Create a file named STOP in the output directory to end the soak early and gracefully.
"""

import logging
import os
import time
import uuid
from datetime import datetime

import pytest

from tests.common.fixtures.conn_graph_facts import conn_graph_facts, fanout_graph_facts  # noqa: F401
from tests.common.helpers.assertions import pytest_assert, pytest_require
from tests.common.snappi_tests.qos_fixtures import prio_dscp_map, lossless_prio_list  # noqa: F401
from tests.common.snappi_tests.snappi_fixtures import (  # noqa: F401
    snappi_api_serv_ip, snappi_api_serv_port, snappi_api, snappi_testbed_config, is_pfc_enabled)
from tests.common.snappi_tests.snappi_helpers import wait_for_arp
from tests.snappi_tests.soak.files import soak_lib as lib
from tests.snappi_tests.soak.files import soak_run
from tests.snappi_tests.soak.files.soak_helper import (
    SoakMonitor, build_soak_traffic, clear_dut_counters, collect_techsupport, set_traffic_state,
    syslog_collect, syslog_start, take_snapshots, wait_for_flows_stopped)

logger = logging.getLogger(__name__)

pytestmark = [pytest.mark.topology("snappi"), pytest.mark.sanity_check(skip_sanity=True)]

WARMUP_SEC = 30
PROGRESS_LOG_SEC = 10
# Each lab container has its own 'vms-snappi-sonic' testbed; pin the DUT ports to the reserved Ixia ports.
SNAPPI_SONIC_PORT_MAPS = {
    "dc-sonic-qfx5200-32c-ub": {"Ethernet0": "7;2", "Ethernet4": "7;1", "Ethernet8": "7;3", "Ethernet12": "7;4"},
    "crdc-revival-ft-01": {"Ethernet0": "8;1", "Ethernet8": "8;2", "Ethernet16": "8;3", "Ethernet24": "8;4"},
}


def _ixia_card_port(location):
    """Return card;port for chassis/card.port and chassis;card;port locations."""
    _, separator, card_port = location.partition("/")
    if separator:
        return card_port.replace(".", ";")
    return location.split(";", 1)[-1]


def _select_traffic_classes(mode, prio_map, lossless_prios):
    """Return [(class_name, priority, dscp)] for the requested traffic class mode."""
    lossless = sorted(lossless_prios or [])
    if mode == "auto":
        mode = "mixed" if lossless else "lossy"
    pytest_require(mode == "lossy" or lossless,
                   "--soak_traffic_class={} needs PFC enabled on the DUT".format(mode))

    prio_map = prio_map or {}

    def dscp_of(prio):
        return min(prio_map[prio]) if prio_map.get(prio) else prio

    classes = []
    if mode in ("lossy", "mixed"):
        lossy = sorted(p for p in (prio_map or {0: [0]}) if p not in lossless)
        pytest_assert(lossy, "No lossy priority available on the DUT")
        classes.append(("lossy", lossy[0], dscp_of(lossy[0])))
    if mode in ("lossless", "mixed"):
        classes.append(("lossless", lossless[0], dscp_of(lossless[0])))
    return mode, classes


def _dut_date(duthost):
    value = duthost.shell("date '+%Y-%m-%d %H:%M:%S'", verbose=False)["stdout"].strip()
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S")


@pytest.mark.disable_loganalyzer
def test_snappi_soak(request,
                     tbinfo,
                     snappi_api,                    # noqa: F811
                     snappi_api_serv_ip,            # noqa: F811
                     snappi_testbed_config,         # noqa: F811
                     conn_graph_facts,              # noqa: F811
                     fanout_graph_facts,            # noqa: F811
                     duthosts,
                     rand_one_dut_hostname,
                     prio_dscp_map,                 # noqa: F811
                     lossless_prio_list):           # noqa: F811
    """
    Run continuous full-mesh traffic through the DUT for a long duration and verify that
    there is no packet loss, no reboot/crash/restart, no link flap, no port errors,
    no memory leak and no platform (temperature/fan/PSU) alarm.
    """
    opt = request.config.getoption
    duration = opt("soak_duration")
    poll_interval = opt("soak_poll_interval")
    duthost = duthosts[rand_one_dut_hostname]
    testbed_config, port_config_list = snappi_testbed_config
    pytest_require(len(port_config_list) >= 2, "Soak test requires at least 2 traffic generator ports")
    if tbinfo.get("conf-name") == "vms-snappi-sonic":
        port_map = {p.peer_port: _ixia_card_port(testbed_config.ports[p.id].location)
                    for p in port_config_list}
        expected = SNAPPI_SONIC_PORT_MAPS.get(duthost.hostname)
        pytest_assert(expected is not None and len(port_config_list) == len(expected) and port_map == expected and
                      testbed_config.layer1[0].speed == "speed_100_gbps",
                      "Expected {} on 100G, got {} / {}".format(expected, duthost.hostname, port_map))

    mode, traffic_classes = _select_traffic_classes(opt("soak_traffic_class"), prio_dscp_map,
                                                    lossless_prio_list)

    testbed_config.options.port_options.location_preemption = False
    resume = opt("soak_resume")
    output_dir = resume or opt("soak_output_dir") or os.path.join(
        "logs", "snappi_soak", "{}_{}_{}".format(
            duthost.hostname, soak_run.duration_label(duration), datetime.now().strftime("%Y%m%d_%H%M%S")))
    output_dir = os.path.abspath(output_dir)

    flow_info = build_soak_traffic(testbed_config, port_config_list, opt("soak_rate"),
                                   opt("soak_frame_size"), traffic_classes)
    test_ports = sorted({p.peer_port for p in port_config_list},
                        key=lambda p: int("".join(filter(str.isdigit, p)) or 0))

    run_info = {
        "testbed": tbinfo.get("conf-name"),
        "dut": {
            "hostname": duthost.hostname,
            "mgmt_ip": duthost.mgmt_ip,
            "hwsku": duthost.facts.get("hwsku"),
            "platform": duthost.facts.get("platform"),
            "asic_type": duthost.facts.get("asic_type"),
            "os_version": duthost.os_version,
        },
        "tgen": {
            "api_server": snappi_api_serv_ip,
            "port_map": [{"dut_port": p.peer_port, "tgen_port": testbed_config.ports[p.id].location,
                          "ipv4": p.ip, "gateway": p.gateway} for p in sorted(port_config_list, key=lambda x: x.id)],
            "speed": testbed_config.layer1[0].speed,
        },
        "traffic": {
            "pattern": "full mesh (every port to every other port), IPv4, continuous",
            "rate_pct_per_rx_port": opt("soak_rate"),
            "frame_size": opt("soak_frame_size"),
            "traffic_class_mode": mode,
            "traffic_classes": [{"name": n, "priority": p, "dscp": d} for n, p, d in traffic_classes],
            "flow_count": len(flow_info),
            "flows": flow_info,
            "duration_s": duration,
            "poll_interval_s": poll_interval,
        },
        "criteria": lib.load_criteria(opt("soak_criteria") or lib.CRITERIA_FILE),
        "harness_version": lib.HARNESS_VERSION,
        "test_ports": test_ports,
        "collect_techsupport": opt("soak_techsupport"),
        "options": {name: opt(name) for name in soak_run.RESUME_OPTIONS},
    }
    with soak_run.SoakRun(output_dir, bool(resume)) as run:
        recorder, run_info = run.start_attempt(run_info, time.monotonic())
        logger.info("Soak evidence: %s, attempt %s, resuming at %s",
                    output_dir, run.attempt, lib.fmt_duration(run.offset))
        _run_traffic(testbed_config, duthost, snappi_api, flow_info, test_ports, recorder, run_info)


def _run_traffic(testbed_config, duthost, api, flow_info, test_ports, recorder, run_info):
    run = recorder.run
    duration = run_info["traffic"]["duration_s"]
    poll_interval = run_info["traffic"]["poll_interval_s"]
    monitor = SoakMonitor(duthost, api, flow_info, test_ports, recorder, uuid.uuid4().hex[:8])
    stop_file = run.path / lib.STOP_FILE
    traffic_attempted = False
    start = None
    status = "interrupted"
    syslog_info = None
    try:
        # T_base: counters are cleared first, so the pre snapshot is the zero point of every Change.
        clear_dut_counters(duthost)
        run_info["t_base"] = lib.now_str()
        dut_start_time = _dut_date(duthost)
        syslog_info = syslog_start(duthost, monitor.run_id)
        run_info["syslog"] = dict(syslog_info, complete=None)
        logger.info("Collecting pre-test snapshots (after counter clear)")
        take_snapshots(duthost, recorder, "pre")

        api.set_config(testbed_config)
        wait_for_arp(api, max_attempts=30, poll_interval_sec=2)
        monitor.poll_dut(0)
        recorder.live("starting", 0, expected_flows=len(flow_info))
        pytest_assert(not monitor.has_failures, "DUT baseline is unhealthy or incomplete; see events.csv")
        pytest_assert(not os.path.exists(stop_file), "Operator requested STOP before traffic start")

        logger.info("Starting %d flows for %s", len(flow_info), lib.fmt_duration(duration))
        traffic_attempted = True
        set_traffic_state(api, start=True)
        start = time.monotonic()
        recorder.start_monotonic = start
        run_info.update({"start_time": lib.now_str(), "dut_start_time": dut_start_time, "status": "running"})
        recorder.write_json(lib.RUN_INFO_JSON, run_info)
        recorder.live("running", 0, expected_flows=len(flow_info))

        deadline = start + duration
        next_poll = start + min(WARMUP_SEC, poll_interval)
        while True:
            now = time.monotonic()
            if os.path.exists(stop_file):
                status = "stopped"
                recorder.close_hours()
                recorder.add_event(lib.now_str(), recorder.elapsed(now), lib.SEVERITY_WARN, "operator",
                                   "Operator requested STOP; run not accepted as complete")
                break
            boundary = start + run.boundary
            if now >= deadline and boundary >= deadline:
                status = "complete"
                break
            if now >= min(next_poll, boundary):
                elapsed = recorder.elapsed(now)
                hour_end = now >= boundary
                if hour_end and now >= min(boundary + poll_interval, deadline):
                    raise RuntimeError("Missed the hour {} checkpoint sample".format(run.hour_name))
                if next_poll < boundary and now >= next_poll + poll_interval:
                    recorder.add_event(lib.now_str(), elapsed, lib.SEVERITY_FAIL, "evidence",
                                       "The sampler woke after a scheduled collection interval was missed")
                rows = monitor.poll_traffic(elapsed)
                monitor.poll_dut(elapsed)
                started = sum(row["transmit"] == "started" for row in rows)
                after_poll = time.monotonic()
                # Restart the polling cadence at the committed hour boundary, without changing traffic.
                origin = boundary if hour_end else start + (run.hour_number - 1) * soak_run.HOUR - run.offset
                step = int((now - origin) // poll_interval) + 1
                next_poll = origin + step * poll_interval
                limit = min(next_poll, start + min(run.boundary + (soak_run.HOUR if hour_end else 0), duration))
                if limit < deadline and after_poll >= limit:
                    recorder.add_event(lib.now_str(), recorder.elapsed(after_poll), lib.SEVERITY_FAIL, "evidence",
                                       "A scheduled poll was missed because the previous collection overran")
                while next_poll <= after_poll:
                    next_poll += poll_interval
                health = recorder.health()
                progress = ("Soak progress: {} / {} | hour {} | flows {}/{} | {} | CPU {}% | memory used {} MB".format(
                    lib.fmt_duration(run.offset + elapsed), lib.fmt_duration(run.total), run.hour_name,
                    started, len(flow_info), health, recorder.latest.get("cpu_pct"),
                    recorder.latest.get("memory_used_mb")))
                logger.info("%s", progress)
                recorder.append_text("progress.log", "{} | {}".format(lib.now_str(), progress))
                recorder.live("running", elapsed, started, len(flow_info))
                if hour_end:
                    last_dut, last_event = recorder.latest, recorder.last_event
                    item = recorder.checkpoint(monitor.has_failures)
                    run.update_live("running", elapsed, health=health, started_flows=started,
                                    expected_flows=len(flow_info), latest_dut=last_dut, last_event=last_event)
                    logger.info("Hour %s: %s (%s)", item["hour"], item["verdict"], item["scope"])
                continue
            time.sleep(max(0, min(PROGRESS_LOG_SEC, min(next_poll, boundary) - time.monotonic())))
    except Exception as exc:
        recorder.close_hours()
        elapsed = recorder.elapsed(time.monotonic()) if start is not None else 0
        recorder.add_event(lib.now_str(), elapsed, lib.SEVERITY_FAIL, "execution",
                           "Run interrupted by {}: {}".format(type(exc).__name__, exc))
        raise
    finally:
        recorder.close_hours()
        elapsed = recorder.elapsed(time.monotonic()) if start is not None else 0
        run_info.update({"end_time": lib.now_str(), "status": "interrupted", "actual_duration_s": elapsed,
                         "stop_time": lib.now_str(), "stop_elapsed_s": elapsed})
        try:
            recorder.live("stopping", elapsed, expected_flows=len(flow_info))
            if traffic_attempted:
                logger.info("Stopping traffic")
                try:
                    set_traffic_state(api, start=False)
                    final_read = run_info["criteria"]["final_counter_read"]
                    stopped, stable = wait_for_flows_stopped(api, flow_info, final_read["timeout_s"],
                                                             final_read["interval_s"])
                    run_info["final_counters_stable"] = stable
                    if not stopped:
                        raise RuntimeError("Not all flows reported 'stopped' within the polling timeout")
                    if not stable:
                        raise RuntimeError("final counters unstable: two reads {}s apart never matched in {}s".format(
                            final_read["interval_s"], final_read["timeout_s"]))
                except Exception as exc:
                    logger.exception("Traffic stop not confirmed; verify the Ixia session manually")
                    recorder.add_event(lib.now_str(), elapsed, lib.SEVERITY_FAIL, "evidence",
                                       "Traffic stop not confirmed: {}".format(exc))
                else:
                    monitor.poll_traffic(elapsed, running=False)
                monitor.poll_dut(elapsed)

                logger.info("Collecting post-test snapshots")
                take_snapshots(duthost, recorder, "post", elapsed)
            if syslog_info:
                try:
                    run_info["syslog"] = syslog_collect(duthost, recorder.output_dir, dict(syslog_info))
                    lib.write_syslog_views(recorder.output_dir)
                except Exception as exc:
                    logger.exception("Full-run syslog collection failed")
                    run_info["syslog"] = dict(syslog_info, complete=False, detail=str(exc))
                    recorder.add_event(lib.now_str(), elapsed, lib.SEVERITY_FAIL, "evidence",
                                       "Full-run syslog collection failed: {}".format(exc))
            if traffic_attempted:
                if run_info["collect_techsupport"] == "yes":
                    try:
                        dump = collect_techsupport(duthost, recorder.output_dir, dut_start_time)
                        run_info["techsupport"] = os.path.basename(dump)
                    except Exception as exc:
                        logger.warning("Failed to collect techsupport: %s", exc)
                        recorder.add_event(lib.now_str(), elapsed, lib.SEVERITY_WARN, "techsupport",
                                           "Failed to collect techsupport: {}".format(exc))
            run_info["status"] = status
        finally:
            recorder.write_json(lib.RUN_INFO_JSON, run_info)
            summary = lib.evaluate(recorder.output_dir)
            recorder.write_json(lib.SUMMARY_JSON, summary)
            if run_info["status"] == "complete":
                item = recorder.checkpoint(summary["verdict"] == lib.FAIL, final=True,
                                           review=summary["verdict"] == lib.REVIEW)
                logger.info("Hour %s: %s (%s)", item["hour"], item["verdict"], item["scope"])
            summary = soak_run.combined_summary(run.path)
            lib.write_json(run.path / lib.SUMMARY_JSON, summary)
            run.update_live(run_info["status"], elapsed, verdict=summary["verdict"])
    for check in summary["checks"]:
        logger.info("[%s] %s: %s", check["result"], check["check"], check["detail"])
    logger.info("Soak verdict: %s (results in %s)", summary["verdict"], run.path)

    review = ["{}: {}".format(c["check"], c["detail"]) for c in summary["checks"] if c["result"] == lib.REVIEW]
    if review:
        logger.warning("Soak REVIEW items (explain each one in the report):\n%s", "\n".join(review))
    failed = ["{}: {}".format(c["check"], c["detail"]) for c in summary["checks"]
              if c["result"] not in (lib.PASS, lib.REVIEW)]
    pytest_assert(not failed, "Soak test failed:\n" + "\n".join(failed))
