#!/usr/bin/env bash
# Visible Claude console for the rig Pi, started by the labwc autostart after login/boot (Kim 2026-12-07).
# Monitor-only: it reports rig state and asks Kim before touching hardware. Nothing resumes a run at
# boot (resume_on_boot.py is a no-op since 2026-12-08, option B); a run is resumed by hand.
cd /home/aau/projects/ForeverBearing/sw/TestRigInstrumentation || exit 1
PROMPT='You were started automatically after a boot of the rig Pi. Do not start or stop the motor, the VFD or the heater. Nothing resumes a run automatically at boot; an unfinished run is resumed by hand after Kim says so. Your job: read CLAUDE.md, the tail of TEAM/BUS.md, and the newest py/data/runs/*/active_run.json plus any NEEDS_HUMAN.txt. Then report to Kim in Danish, in two or three short lines: is a run unfinished or running, what sweep, is the heater believed on or off, and whether anything needs a human. Ask before acting on hardware.'
exec claude "$PROMPT"
