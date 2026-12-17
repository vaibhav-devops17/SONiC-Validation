# Snappi Soak (Long Duration) Test

`test_snappi_soak.py` runs continuous full-mesh traffic from a snappi/Ixia traffic generator through
the DUT for an explicit duration (set 259200 seconds for 72 hours) and checks DUT health while traffic is
running. At the end it decides PASS, REVIEW or FAIL and `generate_soak_report.py` turns the results into a
customer report (HTML + Markdown + graphs).

Keep the approved test plan and customer report with the run evidence outside the repository.

## What the test does

1. Builds a full mesh of IPv4 flows: every traffic generator port sends to every other port, so
   each DUT egress port receives `--soak_rate` % of line rate (default 85 %, IMIX frames).
2. Saves `snapshots/pre_*.txt` (version, interfaces, counters, platform, running config ...),
   clears port/queue/PFC counters, configures the test's Ixia session and verifies the DUT baseline.
   The soak does not request Ixia port preemption; the existing tests are unchanged.
3. Starts traffic and records a first live sample and then samples every `--soak_poll_interval`
   seconds (default 15 min):
   - per-flow Tx/Rx frames, loss, rate and latency (`traffic_metrics.csv`)
   - DUT CPU, load, memory, per-container memory/CPU, RSS of key processes,
     port counters, oper status, flap count, queue drops, transceiver DOM, temperatures,
     fans, PSUs, disk usage, core files and syslog ERR/CRIT lines (`dut_metrics.csv`)
   - events such as reboot, container restart, new core, link flap, error counters,
     temperature/fan/PSU alarms, flows not transmitting (`events.csv`)
4. Requests Ixia stop (`T_stop`), reads final counters until two reads 5 s apart match, takes
   post-test snapshots (including queue, PFC and PFC watchdog counters), copies the full-run syslog
   and attempts techsupport if enabled.
5. Evaluates the run (`summary.json`, 15 checks) against `files/soak_criteria.yaml`. The pytest result
   fails only on FAIL; REVIEW items are logged as warnings and listed in the report. No auto-recovery is performed. Detection of an issue during the run does not stop the
   traffic or pause the timer; another scheduled poll can observe recovery without clearing the failure.

Each sample is flushed to disk. The default run directory includes the DUT, planned duration and
timestamp. An explicit `--soak_output_dir` overrides that name. A 20-hour run has `01/` through `20/`;
the next folder is created only when that hour records its first data after the current hour is
checkpointed. A run stopped at any point therefore has folders only for hours that actually ran;
stop and teardown evidence never creates a new hour folder. A fractional final hour also gets
its own folder. A folder without `hour_summary.json` is a partial hour that did not finish.

| Evidence | Contents |
|---|---|
| `live_status.json` (run root) | Last update, current hour/attempt, checkpoint, flow counts, CPU/RAM/disk and latest event |
| `NN/hour_summary.json` | Completed hour verdict and timestamps; intermediate PASS is for **live checks only** |
| `NN/dut_resources.csv` | One timestamped DUT sample per row: CPU, load, used/available RAM, swap, uptime, cores and key mount usage. Blank means unavailable |
| `NN/dut_metrics.csv` | Detailed timestamped metrics, including CPU breakdown, disk capacities/inodes, container state/resources, watched RSS, per-PID lifetime CPU/RSS and platform/port metrics |
| `NN/raw_dut.txt`, `cpu.txt`, `memory.txt`, `disk.txt` | Original DUT collector stdout/stderr and convenient timestamped copies by resource |
| `NN/raw_ixia.txt`, `traffic_metrics.csv`, `events.csv`, `progress.log` | Original sampled Ixia responses, per-flow counters, events and human-readable progress |
| `attempts/NN/` | Whole-attempt copies of the evidence, `run_info.json`, `summary.json`, snapshots and optional techsupport |

Elapsed times in raw files and CSVs are relative to that attempt. `run_info.json` gives the attempt
offset, and timestamps include a timezone. The aggregate report uses elapsed traffic time.
Each attempt also stores `syslog_run.log`: every DUT syslog line between the `SOAK_RUN_START_*` and
`SOAK_RUN_END_*` markers, read across rotated files, and `syslog_errors.log` with the lines that the
evaluation flagged. `syslog_ignore.txt` lists known-benign patterns and `crash_patterns.txt` lists
patterns that always FAIL.

## Pass/review/fail criteria

All thresholds are in `files/soak_criteria.yaml` and are copied into `run_plan.json`, so a resumed
run keeps them. Memory start/end values are medians of the steady windows (after a 15 min settle
period, before `T_stop`), not single samples.

| Result | Meaning |
|---|---|
| PASS | Criterion met with complete evidence |
| REVIEW | Not a failure, but an engineer must explain it (for example small memory trend, PFC pause frames, unknown syslog error, missing samples) |
| FAIL | Criterion breached, or required evidence (final stable counters, post snapshots, full-run syslog) is missing |

| Check | FAIL when |
|---|---|
| Lost frames per flow (Tx - Rx, final stopped counters) | more than 0 frames, or final counters not stable |
| Memory growth (container or watched process) | growth reaches 50 MB **or** 20 % (either limit alone fails) |
| System memory | available memory below 15 % of total |
| DUT reboot, container restart, new core file, crash pattern in syslog | any |
| Link down / flap on test ports, RX/TX error counter increment | any |
| Drops on a lossless queue, traffic not on the expected queue (DSCP 8 -> UC0, DSCP 3 -> UC3) | any / below 99 % |
| Temperature at or above the critical threshold, fan or PSU not OK | any |
| Duration and evidence | run did not reach the planned duration or required evidence is missing |

Runs recorded before harness version 2 did not collect stable final reads, PFC watchdog counters or
the full-run syslog; those rows are REVIEW and the report says so.

## Options

| Option | Default | Description |
|---|---|---|
| `--soak_duration` | none (**mandatory**) | Traffic duration in seconds, `259200` = 72h. Without it the test is skipped, so running the whole `snappi_tests/` folder never starts a soak by accident |
| `--soak_poll_interval` | `900` (15 min) | Sampling interval in seconds |
| `--soak_rate` | `85` | Load per DUT egress port, % of line rate |
| `--soak_frame_size` | `imix` | `imix` (64B:7, 570B:4, 1518B:1) or a fixed size, e.g. `1024` |
| `--soak_traffic_class` | `auto` | `lossy`, `lossless`, `mixed` (lossy + lossless) or `auto` (= `mixed` if PFC is enabled on the DUT, else `lossy`) |
| `--soak_output_dir` | `logs/snappi_soak/<dut>_<duration>_<timestamp>` | New result directory; don't create it in advance |
| `--soak_resume` | none | Existing run directory; use the original duration and options, without `--soak_output_dir` |
| `--soak_criteria` | `files/soak_criteria.yaml` | PASS/REVIEW/FAIL thresholds file |
| `--soak_techsupport` | `yes` | Collect `show techsupport` at the end |

## Before you start (DUT ownership)

The DUT is shared. If another team has loaded a different topology (for example t0), do **not**
start the soak until they have released it. Then bring the DUT back to the snappi setup:

1. Agree a 4-5 day exclusive window for the DUT and its reserved Ixia ports. Confirm that other teams, including
   any remaining Snappi tests, are finished before any command below. The existing smoke test may preempt ports.
2. With the lab owner, back up the current handoff configuration and verify the approved Snappi L3/QoS setup.
   Restore it only if required, using the lab's approved procedure. Do not redeploy a minigraph blindly.
3. Check the test ports at 100G, L3 addresses/routes, matching FEC/link training, expected services,
   PFC/DSCP mapping, SONiC version, free disk space, clocks/NTP and Ixia licensing.
4. If a lossless priority is configured, run the basic traffic sanity below. Otherwise use the soak dry run
   in lossy mode. Check each required collector and the output files before the 72h go/no-go.

On the `vms-snappi-sonic` testbed the soak refuses to start unless the DUT and port wiring match:

| Container | DUT (`--host-pattern`) | DUT ports | Ixia ports |
|---|---|---|---|
| `sonic-5200_ixia` | `dc-sonic-qfx5200-32c-ub` | Ethernet0/4/8/12 | 7.2, 7.1, 7.3, 7.4 |
| `sonic-5130_ixia` | `crdc-revival-ft-01` | Ethernet0/8/16/24 | 8.1, 8.2, 8.3, 8.4 |

All four ports must be oper up, and every PSU must report `OK` at baseline except the known lab PSU
states listed under the pass/fail criteria.
For the QFX5130, use `sonic-5130_ixia` and `crdc-revival-ft-01` in the commands below.

## Run commands (only after handoff)

Start `tmux` on the test server so the session survives an SSH disconnect. For this lab, enter
the existing container from inside that session:

```bash
tmux new -s soak
docker exec -it -w /data/202511/tests sonic-5200_ixia bash
```

Then run the following inside the container:

```bash
source /opt/venv/bin/activate
mkdir -p logs/snappi_soak
set -o pipefail

# 1. Sanity: basic snappi traffic works on the testbed
python -m pytest --inventory ../ansible/snappi-sonic --host-pattern dc-sonic-qfx5200-32c-ub \
  --testbed vms-snappi-sonic --testbed_file ../ansible/testbed.yaml \
  --skip_sanity --disable_loganalyzer --log-cli-level=INFO -v snappi_tests/test_snappi.py

# 2. Dry run: 1 hour, sample every 5 minutes, no techsupport
python -m pytest --inventory ../ansible/snappi-sonic --host-pattern dc-sonic-qfx5200-32c-ub \
  --testbed vms-snappi-sonic --testbed_file ../ansible/testbed.yaml \
  --skip_sanity --disable_loganalyzer --log-cli-level=INFO -v \
  snappi_tests/soak/test_snappi_soak.py \
  --soak_duration=3600 --soak_poll_interval=300 --soak_techsupport=no \
  --soak_output_dir="logs/snappi_soak/dryrun_1h_$(date +%Y%m%d_%H%M%S)"

# 3. Real 72 hour soak
run_dir="logs/snappi_soak/qfx5200_72h_$(date +%Y%m%d_%H%M%S)"
printf 'Result directory: %s\n' "$run_dir"
python -m pytest --inventory ../ansible/snappi-sonic --host-pattern dc-sonic-qfx5200-32c-ub \
  --testbed vms-snappi-sonic --testbed_file ../ansible/testbed.yaml \
  --skip_sanity --disable_loganalyzer --log-cli-level=INFO -v \
  snappi_tests/soak/test_snappi_soak.py \
  --soak_duration=259200 --soak_output_dir="$run_dir" 2>&1 | tee "${run_dir}.log"
```

Detach from tmux with `Ctrl-b d`, re-attach with `tmux attach -t soak`.

Use the printed result directory as `run_dir` in any other terminal. Require `0 < poll interval <
duration` when selecting a shorter run. While the soak is running you can watch progress with:

```bash
watch -n 15 cat "$run_dir/live_status.json"
tail -F "${run_dir}.log"
```

To request an early stop and best-effort cleanup:

```bash
touch "$run_dir/STOP"
```

STOP may wait for an in-flight request. In an emergency or if stop isn't confirmed, have the Ixia owner
verify and stop traffic independently. A STOP, interrupted run, or required data gap is not a clean
72-hour pass. The live status is only refreshed when the collector reports back; if `updated_at` is
stale, check the console log and Ixia rather than assuming traffic is healthy.

## Resuming an interrupted run

1. Verify that the previous pytest process has exited, the old Ixia traffic/session is stopped, and
   the original DUT, image, port mapping, and lab reservation still apply. The resume command starts
   a new Ixia configuration; it does not attach to traffic left running by an old process.
2. Remove the `STOP` marker **only** if you intentionally stopped this run and it is safe to resume.
3. Pass only `--soak_resume="$run_dir"`. Duration, poll interval, rate, frame size, traffic class,
   criteria and techsupport are reloaded from `run_plan.json`; any other `--soak_*` value is ignored.
   A different `--soak_duration` or any `--soak_output_dir` is rejected. If the DUT, image, ports,
   flows or criteria changed, the resume is refused and the changed fields are listed.

```bash
set -o pipefail
python -m pytest --inventory ../ansible/snappi-sonic --host-pattern dc-sonic-qfx5200-32c-ub \
  --testbed vms-snappi-sonic --testbed_file ../ansible/testbed.yaml \
  --skip_sanity --disable_loganalyzer --log-cli-level=INFO -v \
  snappi_tests/soak/test_snappi_soak.py \
  --soak_resume="$run_dir" 2>&1 | tee -a "${run_dir}.log"
```

A run can be resumed as many times as needed. Only committed hours are retained as completed. If
the run stopped during hour 18, it restarts at hour 18, and the original partial evidence stays in
`attempts/<old-attempt>/partial-hour-18/`. A completed run cannot be resumed; start a new run.
No traffic timer runs during the interruption, and Ixia counters restart from zero. The report
shows each attempt and never certifies a resumed run as continuous, even if it completes the remaining
hours and the latest attempt passed. Start a separate uninterrupted run if qualification requires it.

## Generating the report

```bash
python snappi_tests/soak/generate_soak_report.py "$run_dir" \
  --customer "<customer name>" --prepared-by "<your name>" --notes my_observations.txt
```

Pass the **top-level run directory** for a single combined report across all hours and attempts.
You can generate it while traffic is running or after an early stop. It uses saved samples only:
completed hours keep their verdicts, a started hour with data is shown as incomplete, and unstarted
hours are not listed. Rerun the report command later to refresh the snapshot.
The same command also supports older, flat run directories. It writes `soak_report.html`,
`soak_report.md` and `graphs/*.png` (graphs need matplotlib). The HTML embeds every chart and can
be opened offline in a browser by itself; the Markdown needs the `graphs/` directory next to it.
`--notes` is an optional text file whose paragraphs are placed in the
"Observations and Conclusion" section. The report evaluates the persisted run status and available
data even if `summary.json` is missing; partial/older outputs
without required evidence cannot be promoted to PASS. Review/redact internal configuration, logs
and techsupport before sharing evidence. For an authorized internal handoff, archive the completed
run directory **and** its sibling console log together if using the `tee` command above:

```bash
(umask 077; tar -czf "${run_dir}.tar.gz" -C "$(dirname "$run_dir")" \
  "$(basename "$run_dir")" "$(basename "$run_dir").log")
```

## Unit tests

```bash
python3 -m pytest --noconftest snappi_tests/unit_tests/soak/ -v
```

