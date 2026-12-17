"""Hourly evidence and restart checkpoints for a continuous soak."""

import errno
import fcntl
import json
import math
from pathlib import Path

if __package__:
    from . import soak_lib as lib
else:
    import soak_lib as lib

HOUR = 3600
PLAN = "run_plan.json"
LIVE = "live_status.json"
HOUR_SUMMARY = "hour_summary.json"
# Saved in run_plan.json so --soak_resume alone continues with the original options.
RESUME_OPTIONS = ("soak_duration", "soak_poll_interval", "soak_rate", "soak_frame_size", "soak_traffic_class",
                  "soak_criteria", "soak_techsupport")


def duration_label(seconds):
    hours, seconds = divmod(seconds, HOUR)
    minutes, seconds = divmod(seconds, 60)
    return "".join("{}{}".format(n, unit) for n, unit in
                   ((hours, "h"), (minutes, "m"), (seconds, "s")) if n)


def checkpoints(root):
    """Only contiguous, committed hours count towards a resume."""
    plan = lib.load_json(Path(root) / PLAN)
    if not plan:
        return
    total = plan["configuration"]["traffic"]["duration_s"]
    for number in range(1, math.ceil(total / HOUR) + 1):
        name = "{:02d}".format(number)
        folder = Path(root) / name
        checkpoint = lib.load_json(folder / HOUR_SUMMARY)
        if not checkpoint:
            break
        if checkpoint["hour"] != name or checkpoint["end_s"] != min(total, number * HOUR):
            raise ValueError("Invalid checkpoint: {}".format(folder))
        yield checkpoint


def attempts(root):
    numbered = (p for p in (Path(root) / "attempts").glob("*") if p.is_dir() and p.name.isdigit())
    for folder in sorted(numbered, key=lambda p: int(p.name)):
        info = lib.load_json(folder / lib.RUN_INFO_JSON)
        if info:
            yield folder, info


def combined_summary(root, entries=None, hours=None):
    """Keep the original verdict for one attempt; never certify a resumed run as continuous."""
    root = Path(root)
    entries = list(attempts(root)) if entries is None else entries
    hours = list(checkpoints(root)) if hours is None else hours
    planned = lib.load_json(root / PLAN)["configuration"]["traffic"]["duration_s"]
    if not entries:
        return {"verdict": "INCOMPLETE", "checks": [], "planned_duration_s": planned, "actual_duration_s": 0}
    _, info = entries[-1]
    complete = bool(hours) and hours[-1]["end_s"] == planned
    results = [lib.evaluate(folder) for folder, _ in entries]
    summary = results[-1]
    summary["planned_duration_s"] = planned
    summary["actual_duration_s"] = (hours[-1]["end_s"] if len(entries) > 1 and hours
                                    else summary["actual_duration_s"])
    if not complete or info["status"] != "complete":
        summary["verdict"] = "INCOMPLETE"
    if len(entries) > 1:
        summary["total_frames_tx"] = None
        summary["total_frames_rx"] = None
        summary["overall_loss_pct"] = None
        summary["fail_event_count"] = sum(s["fail_event_count"] for s in results)
        summary["warn_event_count"] = sum(s["warn_event_count"] for s in results)
        summary["checks"] = [
            {"check": "Uninterrupted traffic for the planned duration", "result": "FAIL",
             "detail": "{} attempts; counters and monitoring baselines reset on each restart.".format(len(entries))},
            {"check": "Checkpointed duration", "result": "PASS" if complete else "FAIL",
             "detail": "{} / {} seconds".format(summary["actual_duration_s"], planned)},
        ]
        if complete:
            summary["verdict"] = "FAIL"
    failed_hours = [h["hour"] for h in hours if h["verdict"] == lib.FAIL]
    # Hourly REVIEW (warnings) is shown per hour; the final evaluation already rates every warning source.
    if failed_hours:
        summary["checks"].append({"id": len(summary["checks"]) + 1, "check": "No hourly monitoring failures",
                                  "result": lib.FAIL, "detail": "hour(s) " + ", ".join(failed_hours)})
        if complete:
            summary["verdict"] = lib.FAIL
    return summary


class SoakRun:
    """Maintain the run directory and an exclusive writer lock across attempts."""

    def __init__(self, path, resume):
        self.path = Path(path)
        self.resume = resume

    def __enter__(self):
        if not self.resume:
            self.path.mkdir(mode=0o700, parents=True)
        lock = (self.path / ".writer.lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lock.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise RuntimeError("This soak already has an active writer: {}".format(self.path)) from exc
            raise
        self.lock = lock
        return self

    def __exit__(self, *_):
        self.lock.close()

    def start_attempt(self, info, clock):
        # Compare in the same JSON form that is saved in run_plan.json.
        info = json.loads(json.dumps(info, default=str))
        total = info["traffic"]["duration_s"]
        saved = lib.load_json(self.path / PLAN)
        if self.resume:
            original = (saved or {}).get("configuration", {})
            if original != info:
                changed = sorted(k for k in set(original) | set(info) if original.get(k) != info.get(k))
                raise ValueError("Resume requires the original duration, DUT/image, testbed, traffic and criteria; "
                                 "changed: {}".format(", ".join(changed)))
            if (self.path / lib.STOP_FILE).exists():
                raise ValueError("Remove the old STOP file after confirming it is safe to resume")
        else:
            lib.write_json(self.path / PLAN, {"configuration": info, "created_at": lib.now_str()})

        self.finished = list(checkpoints(self.path))
        self.hour_number = len(self.finished) + 1
        self.offset = self.finished[-1]["end_s"] if self.finished else 0
        if self.offset >= total:
            raise ValueError("No uncompleted hours remain; generate the report instead")
        self.total = total
        self.number_of_hours = math.ceil(total / HOUR)
        attempts_dir = self.path / "attempts"
        attempts_dir.mkdir(exist_ok=True)
        previous = sorted(int(p.name) for p in attempts_dir.iterdir() if p.is_dir() and p.name.isdigit())
        self.attempt = previous[-1] + 1 if previous else 1
        attempt_dir = attempts_dir / "{:02d}".format(self.attempt)
        if previous:
            partial = self.path / self.hour_name
            if partial.exists():
                previous_dir = attempts_dir / "{:02d}".format(previous[-1])
                partial.rename(previous_dir / ("partial-hour-" + self.hour_name))
        recorder = HourlyRecorder(attempt_dir, clock, self)
        attempt_info = dict(info, traffic=dict(info["traffic"], duration_s=total - self.offset),
                            attempt=self.attempt, offset_s=self.offset, status="starting",
                            created_at=lib.now_str())
        recorder.write_json(lib.RUN_INFO_JSON, attempt_info)
        self.update_live("starting", 0)
        return recorder, attempt_info

    @property
    def hour_name(self):
        return "{:02d}".format(self.hour_number)

    @property
    def boundary(self):
        return min(self.total, self.hour_number * HOUR) - self.offset

    def update_live(self, state, elapsed, **details):
        data = {
            "updated_at": lib.now_str(), "status": state, "attempt": self.attempt,
            "hour": min(self.hour_number, self.number_of_hours), "total_hours": self.number_of_hours,
            "elapsed_traffic_s": min(self.offset + elapsed, self.total), "planned_s": self.total,
            "checkpoint_s": self.finished[-1]["end_s"] if self.finished else 0,
            "last_hour": self.finished[-1] if self.finished else None,
        }
        lib.write_json(self.path / LIVE, dict(data, **details))


class HourlyRecorder(lib.SoakRecorder):
    """Keep attempt-wide evidence and the same evidence partitioned by hour."""

    def __init__(self, output_dir, clock, run):
        super().__init__(output_dir, clock)
        self.run = run
        self.attempt_failed = False
        self.closing = False
        self._open_hour()

    def _open_hour(self):
        # The folder is created by the first record of the hour, so a stop exactly at a
        # boundary never leaves an empty folder for an hour that did not run.
        self._hour = None
        self.hour_events = {lib.SEVERITY_FAIL: 0, lib.SEVERITY_WARN: 0}
        self.last_event = None
        self.samples = 0
        self.resource_gaps = set()
        self.latest = {}

    def hour_recorder(self, create=True):
        if self._hour is None and create:
            self._hour = lib.SoakRecorder(self.run.path / self.run.hour_name, self.start_monotonic)
        return self._hour

    def close_hours(self):
        """After stop/interrupt, teardown evidence must not open a new hour folder."""
        self.closing = True

    def _mirror(self):
        return self.hour_recorder(create=not self.closing)

    def _append(self, name, rows):
        super()._append(name, rows)
        hour = self._mirror()
        if hour:
            hour._append(name, rows)

    def add_event(self, timestamp, elapsed_s, severity, category, message):
        super().add_event(timestamp, elapsed_s, severity, category, message)
        if severity == lib.SEVERITY_FAIL:
            self.attempt_failed = True
        if severity in self.hour_events:
            self.hour_events[severity] += 1
            self.last_event = {"severity": severity, "category": category, "message": message,
                               "timestamp": timestamp}

    def add_dut_metrics(self, timestamp, elapsed_s, metrics):
        super().add_dut_metrics(timestamp, elapsed_s, metrics)
        self.samples += 1
        self.latest = {
            "cpu_pct": next((v for c, _, m, v in metrics if c == "system" and m == "cpu_pct"), None),
            "memory_used_mb": lib.mb(next((v for c, _, m, v in metrics if c == "system" and m == "used_mib"), None)),
            "disk_used_pct": {i: v for c, i, m, v in metrics if c == "disk" and m == "used_pct"},
        }
        for field in ("cpu_pct", "memory_used_mb"):
            if self.latest[field] is None:
                self.resource_gaps.add(field)
        if self.latest["disk_used_pct"].get("/") is None:
            self.resource_gaps.add("root disk")

    def health(self):
        if self.attempt_failed:
            return "FAIL"
        if self.hour_events[lib.SEVERITY_WARN]:
            return "WARN"
        return "OK" if self.samples else "PENDING"

    def live(self, state, elapsed, started_flows=None, expected_flows=None):
        self.run.update_live(state, elapsed, health=self.health(), started_flows=started_flows,
                             expected_flows=expected_flows, latest_dut=self.latest, last_event=self.last_event)

    def append_text(self, name, text):
        super().append_text(name, text)
        hour = self._mirror()
        if hour:
            hour.append_text(name, text)

    def write_snapshot(self, name, text):
        super().write_snapshot(name, text)
        hour = self._mirror()
        if hour:
            hour.write_snapshot(name, text)

    def checkpoint(self, failed, final=False, review=False):
        end = self.run.offset + self.run.boundary
        unhealthy = failed or self.attempt_failed or not self.samples or self.resource_gaps
        item = {
            "hour": self.run.hour_name, "attempt": self.run.attempt, "end_s": end,
            "start_s": (self.run.hour_number - 1) * HOUR, "closed_at": lib.now_str(),
            "verdict": lib.FAIL if unhealthy else (
                lib.REVIEW if review or self.hour_events[lib.SEVERITY_WARN] else lib.PASS),
            "scope": "final checks" if final else "live checks (zero loss is confirmed only at the end)",
            "dut_samples": self.samples, "fail_events": self.hour_events[lib.SEVERITY_FAIL],
            "warn_events": self.hour_events[lib.SEVERITY_WARN],
            "missing_resources": sorted(self.resource_gaps),
        }
        self.append_text("progress.log", "{} | hour {} | {} | {}".format(
            item["closed_at"], item["hour"], item["verdict"], item["scope"]))
        self.hour_recorder().write_json(HOUR_SUMMARY, item)
        self.run.finished.append(item)
        if not final:
            self.run.hour_number += 1
            self._open_hour()
        return item
