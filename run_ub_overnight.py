#!/usr/bin/env python3
"""Run an editable list of pytest files sequentially on one reserved SONiC T0 DUT.

Usage:
    python3 run_ub_overnight.py --check-only
    python3 run_ub_overnight.py --reserved
    python3 run_ub_overnight.py --reserved --recover
    python3 run_ub_overnight.py --list my-tests.txt --reserved

Set DUT and TESTBED below; use the existing test-case-name.txt beside this file.
Every listed file runs, in order. After each file the DUT health is checked
(containers, SWSS, critical processes, ports, BGP). With --recover, a DUT that
became unhealthy is cold-rebooted once and the runner waits (up to 15 minutes)
for it to be healthy before the next file. No service restarts are performed.
If the DUT was already unhealthy at the start, tests run anyway and it is not
rebooted until it has been seen healthy. Health problems, new cores and config
drift are recorded in the reports and never stop the batch.
SWSS counts as ready under SONiC's own "config reload" rule: active for more
than 120 seconds.
Reports show the DUT and its running SONiC image before each test file. The
short summary mirrors the console footer; failure reasons are only for failures.
"""

# Change these two values when moving to another reserved single-DUT T0 testbed.
DUT = "vc-qfx5200-32c-02"
TESTBED = "vms-qfx5200-t0"

import argparse
import csv
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile


COUNT_FIELDS = ("passed", "failed", "skipped", "warnings", "errors")
FILE_FIELDS = [
    "order", "test_file", "dut_name", "dut_image", "test_result", "status", "pytest_exit_code", *COUNT_FIELDS,
    "duration_seconds", "failure_reason", "original_test_status", "health_before",
    "health_after", "new_core_files", "config_check_failed",
    "recovery", "recovery_logs", "recovery_core_files",
    "short_summary", "console_log", "pytest_log", "junit_xml", "html_report",
]
CASE_FIELDS = [
    "order", "test_file", "dut_name", "dut_image", "classname", "testcase", "status",
    "duration_seconds", "failure_type", "failure_reason", "junit_xml",
]
HEALTH_SOURCE = '''import ipaddress
import json
import os
from pathlib import Path
import re
import time

import pytest

from tests.common.utilities import wait_until
from tests.common.reboot import reboot

pytestmark = [pytest.mark.disable_loganalyzer]


def check_target(dut):
    expected = os.environ["SONIC_OVERNIGHT_DUT"]
    if dut.hostname != expected:
        pytest.fail("Wrong DUT: expected {}, got {}".format(expected, dut.hostname))


def save_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
    temporary.replace(path)


def test_overnight_health(duthosts, rand_one_dut_hostname):
    dut = duthosts[rand_one_dut_hostname]
    check_target(dut)
    path = Path(os.environ["SONIC_OVERNIGHT_HEALTH_JSON"])
    snapshot = {"hostname": dut.hostname, "cores": [], "up_ports": [], "missing_ports": []}
    save_json(path, snapshot)
    timeout = int(os.environ["SONIC_OVERNIGHT_HEALTH_TIMEOUT"])
    deadline = time.monotonic() + timeout

    def ready(callback, *args):
        snapshot["stage"] = callback.__name__
        save_json(path, snapshot)
        remaining = deadline - time.monotonic()
        assert remaining > 0, "Shared health-readiness timeout exhausted"
        return wait_until(max(1, int(remaining)), 10, 0, callback, *args)

    def collect_cores():
        return sorted(dut.shell(
            "find /var/core -maxdepth 1 -type f -name '*.core*' -printf '%f\\\\n'"
        )["stdout"].splitlines())

    snapshot["cores"] = collect_cores()
    save_json(path, snapshot)
    swss_units = [
        "swss.service" if name == "swss" else "swss@{}.service".format(name[4:])
        for name in dut.critical_services if re.fullmatch(r"swss[0-9]*", name)
    ]

    def swss_issue(unit):
        # Same rule as "config reload": swss must be active for more than 120 seconds.
        result = dut.shell(
            "systemctl show {} -p LoadState -p ActiveState -p ActiveEnterTimestampMonotonic;"
            " cut -d' ' -f1 /proc/uptime".format(unit),
            module_ignore_errors=True,
        )
        if not isinstance(result, dict) or result.get("rc") != 0:
            return "{} state could not be read".format(unit)
        lines = result.get("stdout", "").splitlines()
        props = dict(line.split("=", 1) for line in lines if "=" in line)
        if props.get("LoadState") in ("not-found", "masked"):
            return ""
        if props.get("ActiveState") != "active":
            return "{} is {}".format(unit, props.get("ActiveState", "unknown"))
        try:
            age = float(lines[-1]) - int(props["ActiveEnterTimestampMonotonic"]) / 1e6
        except (KeyError, ValueError, IndexError):
            return "{} uptime could not be read".format(unit)
        if age <= 125:
            return "{} active for only {:.0f}s; waiting for 125s".format(unit, age)
        return ""

    def critical_containers_ready():
        issue = "" if dut.critical_services_fully_started() else (
            "SONiC reports that not all critical containers have started"
        )
        for unit in swss_units:
            issue = issue or swss_issue(unit)
        if snapshot.get("container_readiness_issue") != issue:
            snapshot["container_readiness_issue"] = issue
            save_json(path, snapshot)
        return not issue

    assert ready(critical_containers_ready), (
        "Critical containers did not become ready: {}; see preceding Ansible output".format(
            snapshot.get("container_readiness_issue") or "no successful readiness probe"
        )
    )

    def critical_processes_ready():
        statuses = dut.all_critical_process_status()
        assert isinstance(statuses, dict) and statuses, (
            "Empty or invalid critical-process response: {}".format(statuses)
        )
        for container, result in statuses.items():
            assert isinstance(result, dict) and isinstance(result.get("status"), bool), (
                "Unexpected critical-process response for {}: {}".format(container, result)
            )
        return all(result["status"] for result in statuses.values())

    assert ready(critical_processes_ready), (
        "Critical processes did not become healthy; see preceding Ansible errors"
    )
    facts = dut.config_facts(host=dut.hostname, source="running")["ansible_facts"]
    peers = facts["BGP_NEIGHBOR"]
    metadata = facts["DEVICE_METADATA"]["localhost"]
    if str(metadata.get("frr_mgmt_framework_config", "false")).lower() == "true":
        peers = peers["default"]
    assert isinstance(peers, dict) and peers, "No BGP neighbors in T0 configuration"
    for peer in peers:
        ipaddress.ip_address(peer)

    required_ports = set(json.loads(os.environ["SONIC_OVERNIGHT_REQUIRED_PORTS"]))

    def ports_ready():
        statuses = dut.show_interface(command="status")["ansible_facts"]["int_status"]
        up_ports = {
            port for port, state in statuses.items()
            if re.fullmatch(r"Ethernet[0-9]+", port)
            and state.get("admin_state") == state.get("oper_state") == "up"
        }
        snapshot["up_ports"] = sorted(up_ports)
        snapshot["missing_ports"] = sorted(required_ports - up_ports)
        save_json(path, snapshot)
        return bool(up_ports) and not snapshot["missing_ports"]

    assert ready(ports_ready), (
        "Expected front-panel ports are not up: {}".format(snapshot["missing_ports"])
        if required_ports else "No admin-up and oper-up front-panel Ethernet ports"
    )
    assert ready(dut.check_bgp_session_state, list(peers)), (
        "Configured BGP sessions did not return to Established"
    )
    assert ports_ready(), "Port status regressed while waiting for BGP"
    snapshot["cores"] = collect_cores()
    image = dut.shell("timeout 10 sudo -n sonic_installer list", module_ignore_errors=True)
    if image.get("rc") == 0:
        current = re.search(r"^[ \\t]*Current:[ \\t]*(\\S[^\\r\\n]*)", image.get("stdout", ""), re.MULTILINE)
        if current:
            snapshot["dut_image"] = current[1].strip()
        else:
            snapshot["image_error"] = "sonic_installer list did not report a Current image"
    else:
        snapshot["image_error"] = "sonic_installer list returned rc={}".format(image.get("rc"))
    save_json(path, snapshot)


def test_overnight_recovery(duthosts, rand_one_dut_hostname, localhost):
    dut = duthosts[rand_one_dut_hostname]
    check_target(dut)
    path = Path(os.environ["SONIC_OVERNIGHT_RECOVERY_JSON"])
    evidence = {"hostname": dut.hostname, "action": "reboot", "status": "requested"}
    save_json(path, evidence)
    reboot(dut, localhost, reboot_type="cold")
    evidence["status"] = "reboot helper completed; health recheck required"
    save_json(path, evidence)
'''


def say(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S") + " " + message, flush=True)


def excel_text(value):
    text = "" if value is None else str(value)
    if text.lstrip().startswith(("=", "+", "-", "@")):
        text = "'" + text
    return text


def write_csv(path, fields, rows):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: excel_text(row.get(key, "")) for key in fields})
    temporary.replace(path)


def write_excel(path, file_rows, case_rows):
    """Write order and counts as integers, and log text as safe inline strings."""
    namespace = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    sheets = []
    for fields, rows in ((FILE_FIELDS, file_rows), (CASE_FIELDS, case_rows)):
        worksheet = ET.Element("worksheet", xmlns=namespace)
        data = ET.SubElement(worksheet, "sheetData")
        for number, values in enumerate(
            [fields] + [[row.get(key, "") for key in fields] for row in rows], 1
        ):
            row = ET.SubElement(data, "row", r=str(number))
            for field, value in zip(fields, values):
                if (field == "order" or field in COUNT_FIELDS) and type(value) is int:
                    cell = ET.SubElement(row, "c", t="n")
                    ET.SubElement(cell, "v").text = str(value)
                    continue
                text = "" if value is None else str(value)
                text = "".join(
                    char for char in text
                    if char in "\t\n\r" or "\x20" <= char <= "\ud7ff"
                    or "\ue000" <= char <= "\ufffd" or "\U00010000" <= char <= "\U0010ffff"
                )
                if len(text.encode("utf-16-le")) // 2 > 32767:
                    text = text.encode("utf-16-le")[:64000].decode("utf-16-le", errors="ignore")
                    text += "\n[Excel cell truncated; see full console log / short_summaries.txt]"
                cell = ET.SubElement(row, "c", t="inlineStr")
                inline = ET.SubElement(cell, "is")
                ET.SubElement(inline, "t", {"{http://www.w3.org/XML/1998/namespace}space": "preserve"}).text = text
        sheets.append(ET.tostring(worksheet, encoding="utf-8", xml_declaration=True))
    temporary = path.with_suffix(".xlsx.tmp")
    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '</Types>'
        ))
        archive.writestr("_rels/.rels", (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'
        ))
        archive.writestr("xl/workbook.xml", (
            '<workbook xmlns="' + namespace + '" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="File summary" sheetId="1" r:id="rId1"/>'
            '<sheet name="Testcases" sheetId="2" r:id="rId2"/></sheets></workbook>'
        ))
        archive.writestr("xl/_rels/workbook.xml.rels", (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
            '</Relationships>'
        ))
        for number, sheet in enumerate(sheets, 1):
            archive.writestr("xl/worksheets/sheet{}.xml".format(number), sheet)
    temporary.replace(path)


def load_test_list(path):
    files = []
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        if item.startswith("-") or item.count(".py") != 1 or not item.endswith(".py"):
            raise ValueError("List line {}: use one .py file path per line, not options or concatenated paths".format(number))
        if item not in files:
            files.append(item)
        else:
            say("Duplicate ignored at line {}: {}".format(number, item))
    if not files:
        raise ValueError("Test list is empty")
    return files


def read_junit(path):
    root = ET.parse(path).getroot()
    counts = dict(passed=0, failed=0, errors=0, skipped=0)
    cases = []
    for case in root.iter("testcase"):
        errors = case.findall("error")
        failures = case.findall("failure")
        skipped = case.findall("skipped")
        counts["errors"] += bool(errors)
        counts["failed"] += bool(failures)
        counts["skipped"] += bool(skipped)
        passed = not (errors or failures or skipped)
        counts["passed"] += passed
        cases.append({
            "classname": case.get("classname", ""),
            "testcase": case.get("name", ""),
            "status": "FAILED" if failures else "ERROR" if errors else "SKIPPED" if skipped else "PASSED",
            "duration_seconds": case.get("time", ""),
            "failure_type": "; ".join(p.get("type", "") for p in failures),
            "failure_reason": "\n\n".join(
                message for p in failures if (message := p.get("message", "").strip())
            ),
        })
    return counts, cases


FOOTER = re.compile(
    r"(?:=+\s+)?(?P<stats>.+?)\s+in\s+\d+(?:\.\d+)?s"
    r"(?:\s+\(\d+:\d+:\d+(?:\.\d+)?\))?(?:\s+=+)?"
)
FOOTER_ITEM = re.compile(r"(\d+)\s+([a-z]+(?:[ -][a-z]+)*)")
FOOTER_LABELS = {"error": "errors", "warning": "warnings"}
OTHER_OUTCOMES = {"deselected", "xfailed", "xpassed", "rerun", "reruns"}


def parse_footer(line):
    match = FOOTER.fullmatch(line.strip())
    if not match:
        return None
    labels = [part.strip() for part in match["stats"].split(",")]
    recognized = labels[0] == "no tests ran"
    if recognized:
        labels.pop(0)
    counts = dict.fromkeys(COUNT_FIELDS, 0)
    for label in labels:
        entry = FOOTER_ITEM.fullmatch(label)
        if not entry:
            return None
        count, name = entry.groups()
        name = FOOTER_LABELS.get(name, name)
        recognized = recognized or name in counts or name in OTHER_OUTCOMES
        if name in counts:
            counts[name] += int(count)
    return counts if recognized else None


def console_report(path):
    docs = None
    fallback = None
    footer = ""
    counts = {}
    ansi = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
    with path.open(encoding="utf-8", errors="replace") as stream:
        for raw in stream:
            line = ansi.sub("", raw)
            if line.lstrip().startswith("-- Docs:"):
                docs = []
                fallback = None
            elif docs is None and re.fullmatch(r"=+\s+short test summary info\s+=+", line.strip()):
                fallback = []
            parsed = parse_footer(line)
            if parsed is not None:
                counts = parsed
                footer = line
            if docs is not None:
                docs.append(line)
            elif fallback is not None:
                fallback.append(line)
    return counts, ("".join(docs or fallback or ()) or footer).rstrip("\r\n")


def record_console(row, path, cases=()):
    counts, summary = console_report(path)
    row.update(counts)
    if "passed" in row:
        row["test_result"] = (
            "FAILED" if row["failed"] else "PASSED" if row["passed"] else "NO_PASS_FAIL"
        )
    failures = [
        "{} {}::{}\n{}".format(
            "FAILED", case["classname"], case["testcase"], case["failure_reason"]
        )
        for case in cases if case["failure_reason"]
    ]
    if not failures:
        failures = [
            line for line in summary.splitlines()
            if line.startswith("FAILED ") and " - " in line
        ]
    row["failure_reason"] = "\n\n".join(failures)
    row["short_summary"] = summary


def reported_core_failure(paths):
    pattern = re.compile(
        r"""core_dump_check_failed["']?\s*:\s*true\b|"""
        r""""core_dump_check"\s*:\s*\{\s*"failed"\s*:\s*true\b""",
        re.IGNORECASE,
    )
    for path in paths:
        if path.is_file():
            with path.open(encoding="utf-8", errors="replace") as stream:
                if any(pattern.search(line) for line in stream):
                    return True
    return False


def reported_config_failure(paths):
    pattern = re.compile(
        r"""config_db_check_failed["']?\s*:\s*true\b|"""
        r""""config_db_check"\s*:\s*\{\s*"failed"\s*:\s*true\b""",
        re.IGNORECASE,
    )
    for path in paths:
        if path.is_file():
            with path.open(encoding="utf-8", errors="replace") as stream:
                if any(pattern.search(line) for line in stream):
                    return True
    return False


def stop_process(process):
    for sig, seconds in ((signal.SIGINT, 90), (signal.SIGTERM, 20), (signal.SIGKILL, 10)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            process.poll()
            return
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            process.poll()
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.25)
    raise RuntimeError("Could not terminate timed-out pytest process group")


def execute(command, cwd, env, console, timeout):
    with console.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            command, cwd=cwd, env=env, stdout=output,
            stderr=subprocess.STDOUT, start_new_session=True,
        )
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            output.write("\nOVERNIGHT RUNNER: timeout; interrupting pytest before DUT health/recovery handling.\n")
            output.flush()
            stop_process(process)
            return 124
        except KeyboardInterrupt:
            stop_process(process)
            raise


def validate(tests_dir, test_files, env):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", DUT):
        raise ValueError("DUT must be a single inventory hostname, not a host pattern")
    if tests_dir.name != "tests" or not (tests_dir / "conftest.py").is_file():
        raise ValueError("--tests-dir must be the SONiC tests directory containing conftest.py")
    missing = [item for item in test_files if not (tests_dir / item).is_file()]
    if missing:
        raise ValueError("Missing test files; correct the list before running:\n" + "\n".join(missing))
    for item in test_files:
        if not (tests_dir / item).resolve().is_relative_to(tests_dir):
            raise ValueError("Test path is outside the tests directory: " + item)
    for module in ("pytest", "pytest_html", "yaml"):
        if importlib.util.find_spec(module) is None:
            raise ValueError("Missing existing project dependency: " + module + "; use the project test environment")
    import yaml
    ansible_dir = tests_dir.parent / "ansible"
    for name in ("lab", "veos", "testbed.yaml"):
        if not (ansible_dir / name).is_file():
            raise ValueError("Missing Ansible input: " + str(ansible_dir / name))
    with (ansible_dir / "testbed.yaml").open(encoding="utf-8") as stream:
        beds = yaml.safe_load(stream)
    if not isinstance(beds, list):
        raise ValueError("Unexpected testbed.yaml structure; expected a list")
    matches = [bed for bed in beds if bed.get("conf-name") == TESTBED]
    if len(matches) != 1 or matches[0].get("dut") != [DUT]:
        raise ValueError(
            "STOP: {} must map exclusively to {}; inspect testbed.yaml in this container".format(TESTBED, DUT)
        )
    if matches[0].get("topo") != "t0":
        raise ValueError("STOP: this runner expects the reserved T0 topology")
    result = subprocess.run(
        ["ansible", "-i", str(ansible_dir / "lab"), "-i", str(ansible_dir / "veos"),
         DUT, "--list-hosts"],
        cwd=tests_dir, env=env, capture_output=True, text=True, timeout=60,
    )
    hosts = [line.strip() for line in result.stdout.splitlines()]
    if result.returncode or "hosts (1):" not in hosts or DUT not in hosts:
        raise ValueError("Single-DUT inventory lookup failed:\n" + result.stdout + result.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tests-dir", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--list", type=Path, default=Path(__file__).with_name("test-case-name.txt"))
    parser.add_argument("--check-only", action="store_true", help="Validate paths, target mapping and inventory without running tests")
    parser.add_argument("--reserved", action="store_true", help="Confirm exclusive reservation and working console/recovery access")
    parser.add_argument("--recover", action="store_true", help="If the DUT becomes unhealthy after a test, cold-reboot it once and wait for it to be healthy before the next test")
    parser.add_argument("--file-timeout", type=int, default=10800, help="Seconds per test file; default 10800 (3 hours)")
    parser.add_argument("--health-timeout", type=int, default=900, help="Seconds to wait for the DUT to be healthy after a reboot (default 900); other health checks wait at most 300 seconds")
    args = parser.parse_args()
    tests_dir = args.tests_dir.resolve()
    if args.file_timeout <= 0:
        parser.error("--file-timeout must be positive")
    if args.health_timeout <= 0:
        parser.error("--health-timeout must be positive")
    if not args.check_only and not args.reserved:
        parser.error("Use --reserved only after confirming exclusive reservation and console access")
    test_files = load_test_list(args.list)
    env = os.environ.copy()
    env["SONIC_OVERNIGHT_DUT"] = DUT
    if env.get("PYTEST_ADDOPTS", "").strip():
        raise ValueError("PYTEST_ADDOPTS is set; inspect and unset it to avoid hidden selection/sanity options")
    ansible_dir = tests_dir.parent / "ansible"
    for key, subdir in {
        "ANSIBLE_LIBRARY": "library",
        "ANSIBLE_CONNECTION_PLUGINS": "plugins/connection",
        "ANSIBLE_CLICONF_PLUGINS": "cliconf_plugins",
        "ANSIBLE_TERMINAL_PLUGINS": "terminal_plugins",
    }.items():
        env[key] = str(ansible_dir / subdir)
    if (ansible_dir / "ansible.cfg").is_file():
        env["ANSIBLE_CONFIG"] = str(ansible_dir / "ansible.cfg")
    validate(tests_dir, test_files, env)
    for number, item in enumerate(test_files, 1):
        say("{:02d} RUN {}".format(number, item))
    if args.check_only:
        say("Preflight passed. No DUT tests were executed.")
        return 0
    say(
        "Recovery ENABLED: if the DUT becomes unhealthy after a test, cold reboot it once and wait for health before the next test"
        if args.recover else
        "Recovery DISABLED: an unhealthy DUT is recorded but not rebooted; use --recover to enable the reboot"
    )
    routine_timeout = min(300, args.health_timeout)
    say("Health waits: up to {}s per check, up to {}s after a reboot".format(routine_timeout, args.health_timeout))

    output_root = tests_dir / "logs" / "overnight"
    output_root.mkdir(parents=True, exist_ok=True)
    lock_path = output_root / (DUT + ".lock")
    with lock_path.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another overnight runner holds the local lock for " + DUT)
        run_id = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
        run_dir = output_root / run_id
        run_dir.mkdir()
        health_test = run_dir / "test_overnight_health.py"
        health_test.write_text(HEALTH_SOURCE, encoding="utf-8")
        rows = [
            dict(order=n, test_file=item, dut_name=DUT, status="NOT_RUN", reason="Not reached yet")
            for n, item in enumerate(test_files, 1)
        ]
        case_rows = []
        required_ports = None
        current_image = ""
        summary_path = run_dir / "short_summaries.txt"
        summary_path.write_text(
            "SONiC overnight run: {}\nDUT: {}\nTestbed: {}\n"
            "Sequential execution in list order. No files automatically excluded.\n"
            "Cold-reboot recovery enabled: {}. Original failures retained. Health problems never stop the batch.\n\n".format(
                run_id, DUT, TESTBED, args.recover
            ), encoding="utf-8",
        )
        (run_dir / "manifest.json").write_text(json.dumps({
            "dut": DUT, "testbed": TESTBED, "tests_dir": str(tests_dir),
            "files": test_files, "file_timeout": args.file_timeout, "recover": args.recover,
            "health_timeout": args.health_timeout,
            "routine_health_timeout": routine_timeout,
        }, indent=2), encoding="utf-8")

        def persist():
            write_csv(run_dir / "summary.csv", FILE_FIELDS, rows)
            write_csv(run_dir / "testcases.csv", CASE_FIELDS, case_rows)
            write_excel(run_dir / "results.xlsx", rows, case_rows)

        def pytest_command(node, prefix, helper=False):
            command = [
                sys.executable, "-m", "pytest", str(node),
                "--inventory", str(ansible_dir / "lab") + "," + str(ansible_dir / "veos"),
                "--host-pattern", DUT, "--dpu-pattern", "None",
                "--testbed", TESTBED, "--testbed_file", str(ansible_dir / "testbed.yaml"),
                "--kube_master", "unset", "--log-cli-level", "info",
                "--log-file-level", "info", "--color=no", "--tb=short", "-ra",
                "--log-file=" + str(prefix) + ".log",
                "--junitxml=" + str(prefix) + ".xml",
            ]
            if helper:
                command.append("--skip_sanity")
            else:
                command.extend(("--html=" + str(prefix) + ".html", "--self-contained-html"))
            return command

        def health_check(label, wait=None):
            nonlocal required_ports, current_image
            prefix = run_dir / label
            snapshot = prefix.with_suffix(".snapshot.json")
            timeout = wait or routine_timeout
            health_env = dict(
                env, SONIC_OVERNIGHT_HEALTH_JSON=str(snapshot),
                SONIC_OVERNIGHT_HEALTH_TIMEOUT=str(timeout),
                SONIC_OVERNIGHT_REQUIRED_PORTS=json.dumps(required_ports or []),
            )
            code = execute(
                pytest_command(str(health_test) + "::test_overnight_health", prefix, helper=True), tests_dir,
                health_env, prefix.with_suffix(".console.log"), timeout + 180,
            )
            if code not in (0, 1, 124) or not snapshot.is_file():
                return False, set(), "Health helper could not run (exit {}); see {}.console.log".format(code, prefix)
            data = json.loads(snapshot.read_text(encoding="utf-8"))
            if data.get("hostname") != DUT or any(
                not isinstance(data.get(key), list) or not all(isinstance(item, str) for item in data[key])
                for key in ("cores", "up_ports", "missing_ports")
            ):
                raise ValueError("Invalid health snapshot: " + str(snapshot))
            cores = set(data["cores"])
            if code:
                details = "stage: {}".format(data.get("stage", "unknown"))
                if data.get("container_readiness_issue"):
                    details += "; " + data["container_readiness_issue"]
                if data["missing_ports"]:
                    details += "; missing ports: " + ", ".join(data["missing_ports"])
                return False, cores, "Health gate failed (exit {}; {}); see {}.console.log".format(
                    code, details, prefix
                )
            counts, _ = read_junit(prefix.with_suffix(".xml"))
            if counts != dict(passed=1, failed=0, errors=0, skipped=0):
                raise RuntimeError("Health gate did not execute exactly one passing check: " + label)
            if not data["up_ports"] or data["missing_ports"]:
                raise RuntimeError("Passing health gate did not verify front-panel ports: " + label)
            current_image = data.get("dut_image", "")
            if not current_image:
                say("IMAGE {}: {}; DUT image column will be blank".format(
                    label, data.get("image_error", "No current SONiC image in health snapshot"),
                ))
            if required_ports is None:
                required_ports = data["up_ports"]
                say("Baseline: tracking {} operational front-panel ports".format(len(required_ports)))
            return True, cores, ""

        def recover(label, row, before_cores):
            say("RECOVERY {}: one cold reboot, then waiting up to {}s for the DUT to be healthy".format(label, args.health_timeout))
            prefix = run_dir / (label + "_reboot")
            snapshot = prefix.with_suffix(".recovery.json")
            code = execute(
                pytest_command(str(health_test) + "::test_overnight_recovery", prefix, helper=True),
                tests_dir, dict(env, SONIC_OVERNIGHT_RECOVERY_JSON=str(snapshot)),
                prefix.with_suffix(".console.log"), 1800,
            )
            row["recovery"] = "cold reboot helper exit {}".format(code)
            row["recovery_logs"] = "\n".join((str(prefix) + ".console.log", str(snapshot)))
            persist()
            if snapshot.is_file():
                evidence = json.loads(snapshot.read_text(encoding="utf-8"))
                if evidence.get("hostname") != DUT or evidence.get("action") != "reboot":
                    raise ValueError("Invalid recovery evidence: " + str(snapshot))
            if code != 0:
                return False, before_cores, "Reboot helper failed (exit {}); see {}.console.log".format(code, prefix)
            healthy, cores, reason = health_check(label + "_reboot_check", args.health_timeout)
            row["recovery_core_files"] = "\n".join(sorted(cores - before_cores))
            row["recovery"] += "; health " + ("PASSED" if healthy else "FAILED")
            persist()
            if not healthy:
                say("HEALTH after reboot: " + reason)
            return healthy, before_cores | cores, "" if healthy else reason

        blocked = ""
        current = None
        persist()
        say("Reports: " + str(run_dir))
        try:
            say("Checking baseline health (containers, critical processes, ports, BGP)")
            healthy, baseline_cores, baseline_reason = health_check("health_000_baseline")
            dut_known_bad = not healthy
            if not healthy:
                say("HEALTH baseline failed: " + baseline_reason)
                say("Baseline is unhealthy; running all tests anyway. No reboot until the DUT is seen healthy.")
            if baseline_cores:
                say("Existing core files recorded as baseline: {}".format(len(baseline_cores)))
            for row in rows:
                current = row
                row["health_before"] = "FAILED" if dut_known_bad else "PASSED"
                number = row["order"]
                prefix = run_dir / "{:03d}_{}".format(number, Path(row["test_file"]).stem)
                for field, suffix in {
                    "console_log": ".console.log", "pytest_log": ".log",
                    "junit_xml": ".xml", "html_report": ".html",
                }.items():
                    row[field] = str(prefix) + suffix
                row.update(status="RUNNING", reason="", dut_image=current_image)
                persist()
                say("START {:02d}: {}".format(number, row["test_file"]))
                started = time.monotonic()
                code = execute(
                    pytest_command(row["test_file"], prefix), tests_dir, env,
                    Path(row["console_log"]), args.file_timeout,
                )
                row["pytest_exit_code"] = code
                row["duration_seconds"] = round(time.monotonic() - started, 2)
                xml_path = Path(row["junit_xml"])
                counts, cases = {}, []
                if not xml_path.is_file():
                    report_error = "Pytest produced no JUnit report: " + str(xml_path)
                else:
                    try:
                        counts, cases = read_junit(xml_path)
                        report_error = ""
                    except ET.ParseError as error:
                        report_error = "Malformed JUnit report: " + str(error)
                row.update(counts)
                for case in cases:
                    case_rows.append(dict(
                        case, order=number, test_file=row["test_file"], dut_name=DUT,
                        dut_image=row["dut_image"], junit_xml=str(xml_path),
                    ))
                paths = [Path(row["console_log"]), Path(row["pytest_log"])]
                record_console(row, paths[0], cases)
                if code == 124:
                    row.update(status="TIMED_OUT", reason="Pytest interrupted at file timeout; cleanup may be incomplete")
                elif code not in (0, 1, 5):
                    row.update(status="ERROR", reason="Pytest interrupted/internal/usage error (exit {})".format(code))
                elif report_error:
                    row.update(status="ERROR", reason=report_error)
                elif code == 5:
                    row.update(status="NO_TESTS", reason="Pytest collected no tests")
                elif row["failed"] or row["errors"] or code == 1:
                    row.update(
                        status="FAILED" if row["failed"] else "ERROR" if row["errors"] else "FAILED",
                        reason="See short_summary and per-testcase details",
                    )
                elif not cases and not row["passed"] and not row["skipped"]:
                    report_error = "Exit 0 but no JUnit testcases: " + str(xml_path)
                    row.update(status="ERROR", reason=report_error)
                else:
                    row["status"] = "PASSED" if row["passed"] else "SKIPPED"
                if report_error and report_error not in row["reason"]:
                    row["reason"] = "; ".join(filter(None, (row["reason"], report_error)))
                row["original_test_status"] = row["status"]
                core_check_failed = reported_core_failure(paths)
                config_check_failed = reported_config_failure(paths)
                row["config_check_failed"] = config_check_failed
                row["health_after"] = "CHECKING"
                persist()
                say("CHECK {:02d}: DUT health after {} (pytest exit {})".format(number, row["status"], code))
                if report_error:
                    say("REPORT {:02d}: {}".format(number, report_error))
                was_bad = dut_known_bad
                healthy, after_cores, reason = health_check(
                    "health_{:03d}_after".format(number), min(60, routine_timeout) if was_bad else None,
                )
                new_cores = sorted(after_cores - baseline_cores)
                row["new_core_files"] = "\n".join(new_cores)
                issues = []
                if reason:
                    say("HEALTH {:02d}: {}".format(number, reason))
                    if not was_bad:
                        issues.append(reason)
                if new_cores or core_check_failed:
                    issues.append(
                        "New cores detected after {}: {}".format(row["test_file"], ", ".join(new_cores))
                        if new_cores else "The test reported a core-dump check failure; inspect its collected cores"
                    )
                if config_check_failed:
                    issues.append("Config check reported drift after {}; configuration was not restored".format(row["test_file"]))
                row["health_after"] = "FAILED" if not healthy else "NEW_CORES" if new_cores or core_check_failed else "PASSED"
                if issues:
                    if row["status"] in ("PASSED", "SKIPPED", "NO_TESTS"):
                        row["status"] = "ERROR"
                    row["reason"] = "; ".join([row.get("reason", "")] + issues).strip("; ")
                persist()
                baseline_cores.update(after_cores)
                if new_cores or core_check_failed:
                    say("New cores recorded for {}; continuing.".format(row["test_file"]))
                if (code == 124 or not healthy) and not was_bad and args.recover:
                    healthy, recovered_cores, recovery_reason = recover(
                        "recovery_{:03d}_after".format(number), row, baseline_cores,
                    )
                    baseline_cores.update(recovered_cores)
                    row["health_after"] = "RECOVERED" if healthy else "RECOVERY_FAILED"
                    if not healthy:
                        row["reason"] = "; ".join(filter(None, (row["reason"], recovery_reason)))
                        say("Reboot did not restore health; continuing with the next test.")
                elif not healthy and was_bad:
                    say("DUT was already unhealthy before this test; not rebooting again.")
                elif not healthy:
                    say("DUT is unhealthy; run with --recover to reboot it between tests.")
                dut_known_bad = not healthy
                with summary_path.open("a", encoding="utf-8") as stream:
                    stream.write("\n{}\n{:02d}. {} [{}]\n{}\n".format(
                        "=" * 90, number, row["test_file"], row["status"], "=" * 90
                    ))
                    stream.write((row["short_summary"] or "No pytest footer available; inspect the console log.") + "\n")
                say("END {:02d}: {} (health {})".format(number, row["status"], row["health_after"]))
                persist()
                current = None
        except KeyboardInterrupt:
            blocked = "Runner interrupted by operator; no further tests executed"
            if current is not None:
                if current.get("original_test_status"):
                    if current["status"] in ("PASSED", "SKIPPED", "NO_TESTS"):
                        current["status"] = "ERROR"
                    current["reason"] = "; ".join(part for part in (current.get("reason"), blocked) if part)
                    current["health_after"] = "INTERRUPTED"
                else:
                    current.update(status="INTERRUPTED", reason=blocked, health_after="NOT_CHECKED")
            say(blocked)
        except (OSError, ValueError, RuntimeError, ET.ParseError, subprocess.SubprocessError) as error:
            blocked = "{}: {}".format(type(error).__name__, error)
            if current is not None:
                if current.get("original_test_status"):
                    if current["status"] in ("PASSED", "SKIPPED", "NO_TESTS"):
                        current["status"] = "ERROR"
                    current["reason"] = "; ".join(part for part in (current.get("reason"), blocked) if part)
                    current["health_after"] = "HELPER_ERROR"
                else:
                    current.update(status="RUNNER_ERROR", reason=blocked)
            say("STOP: " + blocked)
        finally:
            for row in rows:
                console = Path(row["console_log"]) if row.get("console_log") else None
                if console is not None and console.is_file() and "short_summary" not in row:
                    record_console(row, console)
                    with summary_path.open("a", encoding="utf-8") as stream:
                        stream.write("\n{}. {} [{}]\n{}\n".format(
                            row["order"], row["test_file"], row["status"], row["short_summary"]
                        ))
                if row["status"] == "NOT_RUN":
                    row["reason"] = blocked or "Not executed"
            persist()
            with summary_path.open("a", encoding="utf-8") as stream:
                stream.write("\nFINAL FILE STATUS\n")
                for row in rows:
                    stream.write("{:02d} {:12s} {}{}\n".format(
                        row["order"], row["status"], row["test_file"],
                        " -- " + row["reason"] if row.get("reason") else ""
                    ))
                if blocked:
                    stream.write("\nSTOP REASON: " + blocked + "\n")
            health_test.unlink(missing_ok=True)
        say("Finished. Excel workbook: " + str(run_dir / "results.xlsx"))
        say("File summary CSV: " + str(run_dir / "summary.csv"))
        say("Per-testcase results: " + str(run_dir / "testcases.csv"))
        say("Combined pytest footers: " + str(summary_path))
        return 1 if blocked or any(
            row["status"] not in ("PASSED", "SKIPPED") for row in rows
        ) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print("ERROR: {}".format(error), file=sys.stderr)
        sys.exit(2)

