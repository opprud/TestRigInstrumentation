#!/usr/bin/env python3
"""Boot-time resume is OFF (Kim 2026-12-08, option B).

A power cut is recovered by hand: a human or Claude resumes the run with
`acquire_scope_data.py <config> <profile> --resume <run_dir>` after checking that the heater is
on and PV is rising. This script starts nothing and exits at once, so a boot never moves the
motor or the heater on its own.
"""
import sys

print("[resume-on-boot] disabled (option B): nothing resumed; resume by hand after checking the rig.")
sys.exit(0)
