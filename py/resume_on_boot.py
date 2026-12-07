#!/usr/bin/env python3
"""Boot-time auto-resume (Kim 2026-12-07: resume WITHOUT a human ack).

Finds the newest run folder under py/data/runs/ whose active_run.json says finished:false,
and restarts acquire_scope_data.py with --resume on it. Does nothing if:
  - no unfinished run exists (normal boot), or
  - an acquisition process is already running (never start a second writer), or
  - the marker is marked finished (clean end).

The heater comes back under normal run control via acquire_scope_data.py (see _resume_heater_on).
Exit codes: 0 = nothing to do or resumed run finished, non-zero = resume failed (systemd retries).
"""
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNS = HERE / "data" / "runs"
PY = HERE / ".venv" / "bin" / "python"
CONFIG = HERE / "config.json"


def acquisition_running() -> bool:
    r = subprocess.run(["pgrep", "-f", "acquire_scope_data.py"], capture_output=True, text=True)
    return r.returncode == 0


def find_unfinished():
    best = None
    for m in RUNS.glob("*/active_run.json"):
        try:
            d = json.loads(m.read_text(encoding="utf-8"))
        except Exception:
            continue
        if d.get("finished"):
            continue
        if best is None or m.stat().st_mtime > best[0].stat().st_mtime:
            best = (m, d)
    return best


def main() -> int:
    found = find_unfinished()
    if not found:
        print("[resume-on-boot] no unfinished run - nothing to do")
        return 0
    marker, state = found
    run_dir = marker.parent
    if acquisition_running():
        print(f"[resume-on-boot] acquisition already running - not resuming {run_dir.name}")
        return 0
    if not state.get("profile_path"):
        print(f"[resume-on-boot] {run_dir.name}: no profile_path in marker - cannot resume")
        return 2
    print(f"[resume-on-boot] resuming {run_dir.name} from sweep {state.get('last_completed_sweep', -1) + 1}")
    cmd = [str(PY), str(HERE / "acquire_scope_data.py"), str(CONFIG), state["profile_path"],
           "--resume", str(run_dir)]
    return subprocess.run(cmd, cwd=str(HERE)).returncode


if __name__ == "__main__":
    sys.exit(main())
