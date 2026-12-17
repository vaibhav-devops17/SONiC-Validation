import json
import math
import os
from pathlib import Path

import pytest

SOAK_TEST = Path(__file__).with_name("test_snappi_soak.py")


def pytest_addoption(parser):
    group = parser.getgroup("snappi soak")
    group.addoption("--soak_duration", type=int, default=None,
                    help="Traffic duration of the soak test in seconds, e.g. 259200 = 72h. "
                         "Mandatory: the soak test is skipped when it is not given")
    group.addoption("--soak_poll_interval", type=int, default=900,
                    help="Seconds between two DUT/traffic samples (default: 900 = 15 min)")
    group.addoption("--soak_rate", type=float, default=85.0,
                    help="Offered load per DUT egress port in %% of line rate (default: 85)")
    group.addoption("--soak_frame_size", default="imix",
                    help="'imix' (64:7, 570:4, 1518:1) or a fixed frame size in bytes (default: imix)")
    group.addoption("--soak_traffic_class", default="auto",
                    choices=["auto", "lossy", "lossless", "mixed"],
                    help="Traffic classes to send. 'auto' = mixed when PFC is enabled on the DUT, else lossy")
    group.addoption("--soak_output_dir", default=None,
                    help="New directory for soak results (default: logs/snappi_soak/<dut>_<duration>_<timestamp>)")
    group.addoption("--soak_resume", default=None,
                    help="Existing run directory to resume from its last hour; reuse the original duration/options")
    group.addoption("--soak_criteria", default=None,
                    help="PASS/REVIEW/FAIL thresholds YAML (default: soak/files/soak_criteria.yaml)")
    group.addoption("--soak_techsupport", default="yes", choices=["yes", "no"],
                    help="Collect 'show techsupport' from the DUT at the end of the soak (default: yes)")


def _apply_resume_options(config, resume):
    """Resume with the options saved by the original run so the remaining hours match its plan."""
    if config.getoption("soak_output_dir"):
        raise pytest.UsageError("--soak_resume cannot be combined with --soak_output_dir")
    try:
        with open(os.path.join(resume, "run_plan.json")) as f:
            options = json.load(f)["configuration"].get("options")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise pytest.UsageError("--soak_resume needs an existing hourly run directory ({})".format(exc))
    if not options:
        if config.getoption("soak_duration") is None:
            raise pytest.UsageError("This older run has no saved options; repeat its original --soak_* options")
        return
    duration = config.getoption("soak_duration")
    if duration is not None and duration != options["soak_duration"]:
        raise pytest.UsageError("--soak_duration={} differs from the original {}; omit it when resuming".format(
            duration, options["soak_duration"]))
    for name, value in options.items():
        setattr(config.option, name, value)


def pytest_itemcollected(item):
    if item.path != SOAK_TEST:
        return
    config = item.config
    resume = config.getoption("soak_resume")
    if resume:
        _apply_resume_options(config, resume)
    duration = config.getoption("soak_duration")
    if duration is None:
        item.add_marker(pytest.mark.skip(reason="Soak test requires an explicit --soak_duration"))
        return
    interval = config.getoption("soak_poll_interval")
    if not 0 < interval < duration:
        raise pytest.UsageError("Soak requires 0 < --soak_poll_interval < --soak_duration")
    criteria = config.getoption("soak_criteria")
    if criteria and not os.path.isfile(criteria):
        raise pytest.UsageError("--soak_criteria file not found: {}".format(criteria))
    for option, low, high in (("soak_rate", 0, 100),):
        value = config.getoption(option)
        if not math.isfinite(value) or not low <= value <= high or (option == "soak_rate" and value == 0):
            raise pytest.UsageError("Invalid --{}: {}".format(option, value))
    frame_size = config.getoption("soak_frame_size").lower()
    if frame_size != "imix" and not (frame_size.isascii() and frame_size.isdigit() and int(frame_size) >= 64):
        raise pytest.UsageError("--soak_frame_size must be 'imix' or an integer of at least 64 bytes")
    output = config.getoption("soak_output_dir")
    if output and os.path.lexists(output):
        raise pytest.UsageError("--soak_output_dir must be a new directory: {}".format(output))
