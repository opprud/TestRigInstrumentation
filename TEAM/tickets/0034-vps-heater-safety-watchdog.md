---
id: 0034
title: VPS heater-safety watchdog — independent daemon on the MQTT-broker VPS that switches the heater off after a test ends / when no live run wants heat
area: ops / reliability / safety
role: dev
status: in-progress
depends_on: 0033
branch:
pr:
---

## Why
The on-Pi heater guard cannot protect against a frozen Pi. On 2026-08-26 a freeze at run-end left the
heater regulating at **100 C for 2 h 16 min unattended**, because the guard runs on the host that froze
and could not reach the broker (ticket 0033). The switch-off has to come from a machine that is **not**
the rig Pi. The **Linux VPS that already hosts the MQTT broker** (`185.81.165.190`) is the natural home: it
has local, always-up access to the Shelly, is independent of the rig Pi, and has stable storage for logs.

## What to build
A small always-running daemon (systemd service) on the MQTT-broker VPS that **guarantees the heater
(Shelly Pro 4PM channel 0) is OFF after a test ends, and whenever no live, healthy run legitimately wants
heat.**

**Fail-safe by design:** the *absence* of a positive "a run is alive and heating" signal is what triggers
heater-off. A frozen / dead / rebooting Pi produces no signal, so it results in the heater being cut, not
left on. Kim's requirement — "switch the heat off after a test is finished" — falls out of the same rule:
test-end stops the signal.

### Mechanism
- **Heartbeat (Pi -> VPS over MQTT):** while a heated run is active the Pi publishes a periodic heartbeat
  to an MQTT topic (e.g. `testrig/run/heartbeat`) with `run_id` + "heating wanted". The broker is local to
  the watchdog, so it sees the heartbeat with zero dependence on the Pi being otherwise reachable.
- **Rule:** if the heartbeat has been absent for **N minutes** (config, e.g. 3-5 min — longer than one
  telemetry/OE cycle, shorter than a dangerous overheat) **and** heater ch0 reads ON (or cannot be
  confirmed OFF), publish ch0 -> OFF locally and log it; keep re-issuing until `output:false` is confirmed.
- **Clean test-end is the same rule:** at run-end the heartbeat stops -> the watchdog backs up the on-Pi
  guard and ensures the heater is off even when the guard's own switch-off failed (the 04:19 case that
  motivated this).
- **State + control over MQTT** (see 0033 / `py/shelly_control.py`): read via `Switch.GetStatus` /
  `NotifyStatus`; send off via `Switch.Set {"id":0,"on":false}` to `<device>/rpc`.

### Must-haves
- **Independent of the rig Pi** — runs on the broker VPS, `localhost:1883`.
- **Fail-safe** — unknown/absent heartbeat + heater-not-confirmed-off => send OFF (OFF is always safe).
- **Persistent logging on the VPS** (the Pi's journald is volatile, 0033) — every intervention recorded.
- **Idempotent + rate-limited** — re-issue OFF until confirmed, without thrashing.
- **Manual override / maintenance flag** for a deliberate heater-on outside a run (bench work); default =
  no run heartbeat => heater off.
- **Self-monitored** — systemd `Restart=always`; a dead watchdog should alert (and arguably means the
  heater must not be allowed on).

### Optional companion (from 0033)
The same daemon can also power-cycle the Pi (Shelly ch3) after M minutes of silence — **heater OFF first,
then cycle the Pi.** Keep heater-off as the safety-critical core; the Pi-cycle is convenience recovery.
Scope decision at implementation.

## Acceptance
- Heated run active + healthy: the watchdog does nothing (heater stays under the run's control).
- Kill the Pi mid-heat, or simulate the run-end guard failure: within N minutes the watchdog switches the
  heater OFF from the VPS and logs it, with the Pi unreachable throughout — confirmed by bearing/oil
  temperature falling.

## Hardware notes (from the 2026-08-26 incident, Pi)
- **Never require confirming the heater is ON.** This Shelly returns `???` for channel state (no retained
  MQTT state) — the guard's 12 inconclusive attempts on 04:13-04:19 are what that looks like in practice.
  The "cannot be confirmed OFF => send OFF" rule above is deliberate; do not let it be "improved" into a
  confirmed-ON gate. **The falling bearing temperature (a minute or two) is the only real confirmation the
  relay opened.**
- **Fold the Omron setpoint into the interlock — drive SV down after a run.** After the incident SV sat at
  100 C; cutting ch0 makes that inert, but any later re-energising of the relay resumes full heating with
  nobody present. The watchdog (or the on-Pi guard on a clean end) should also drive **SV down** — a single
  Modbus write. Belt and braces.

## Owner / test
- **Dev:** the VPS daemon + systemd unit + the Pi-side heartbeat publisher.
- **Tester (Pi/Kim):** the frozen-Pi drill above, on the bench, before it guards a real overnight run.

## Implementation log (2026-10-29, windows)

VPS daemon built and verified on the live relay. Code in `py/vps_heater_watchdog/`
(`watchdog.py`, `config.example.json`, `heater-watchdog.service`, `install_root.sh`, `README.md`).

**Deployed** on the broker VPS under user `claude-win` at `/home/claude-win/heater-watchdog/`.
paho-mqtt is **vendored** (`vendor/paho`, extracted from the wheel with `python3 -m zipfile`)
because the VPS has neither `pip` nor `python3-venv` and both need root. Runs on stock
`/usr/bin/python3` 3.10 with `PYTHONPATH=vendor`.

**Design decisions**
- **`armed` flag, default false (observe-only):** logs the decision and publishes
  `testrig/watchdog/status` every cycle, but never actuates. Ships disarmed so it cannot cut a
  live run before the Pi heartbeat publisher exists. The on-Pi guard stays primary until armed.
- **Heater state is unknown-safe:** this Shelly keeps no retained channel state. Rule is "heat
  not wanted AND (heater ON OR not confirmed OFF) → send OFF". Never gated on a confirmed-ON read.
- **Startup grace** (`startup_grace_sec`, 200 s): after a (re)start with no heartbeat yet, hold
  actuation one window so a live run can resume heartbeats before the watchdog acts.
- **Maintenance override:** `touch ~/heater-watchdog/MAINTENANCE` stands the watchdog down for
  deliberate bench heating; default (no file) = fail-safe.
- **Omron SV-down not done here** — the VPS can't reach the RS485 Omron; relay cut is the hard
  backstop and de-energises the heater regardless of SV. SV-down stays a Pi-side clean-end action.
- **Pi power-cycle (ch3, from 0033) disabled** (`pi_cycle_enabled:false`).

**Acceptance (live relay, heater toggled with Kim's authorisation):**
| case | input | decision | relay |
|---|---|---|---|
| A | fresh heartbeat | `run-alive` | untouched |
| B | no heartbeat, heater OFF | `off-confirmed` | untouched |
| C | no heartbeat, heater ON, `armed:false` | `would-cut` (log only) | **stays ON** |
| D | no heartbeat, heater ON, `armed:true` | `INTERVENTION → Switch.Set OFF` | **→ OFF, 0 W** |

**Heartbeat contract for the Pi side (NOT yet implemented → blocks arming):**
`testrig/run/heartbeat` (non-retained), `{"run_id","heating":true,"ts":<unix>,"host":"pi"}`,
~30 s cadence while a heated run wants heat; stop at run-end.

**Remaining**
1. Install the systemd service (needs one root step on the VPS: `sudo bash install_root.sh`).
2. Pi: implement the heartbeat publisher (contract above) in the run/heater path.
3. Arm (`config.json` `armed:true` + restart) once heartbeats are confirmed live.
4. Bench frozen-Pi drill with a real heated run before it guards overnight.

## Incident 2026-12-01 (Test 11 false cut) + fix plan (windows, 2026-12-02)

**What happened.** During Test 11 (`20261201_083638`, HT150 60 kg, 14 h) the Pi->broker heartbeat
publish failed with `Network is unreachable` from ~22:25 to 22:51 local (54 failed publishes on an
otherwise healthy run; Pi alive, acquisition still writing, guard still logging at 22:57). `stale_sec`
(180 s) elapsed -> `heat_wanted` went false -> heater_output could not be confirmed OFF (this Shelly
keeps no retained channel state -> `heater-state-unknown`) -> the armed watchdog sent `Switch.Set ch0
OFF` ~22:25-22:27. Omron PV fell 95->42 C over the final ~25 min. The run finished (4273/4275 sweeps,
in Azure, MD5 verified) but the last SV=100 C step ran during an *uncommanded cooldown* -- that cell's
tail is compromised (see bus 2026-12-02 07:05Z/07:20Z + the steady-100C sweep-count request).

**Root cause.** The watchdog behaved exactly to spec. The gap is intrinsic: a *stale* heartbeat is
ambiguous -- it means **either** a dead/frozen Pi (must cut) **or** a healthy Pi whose network path to
the broker partitioned (must not cut). The current rule cannot tell them apart and fail-safe resolves
the ambiguity by cutting. Test 11 is the first demonstrated **cost** of that choice: a transient network
partition on a healthy run destroyed ~25 min of the top cell of a 14 h test.

**Constraint (do not regress).** OFF-on-absence is the entire point of 0034 (2026-08-26: 2 h 16 min
unattended at 100 C after a freeze). Any fix must NOT reintroduce "heater left on when the Pi is actually
dead." So: no blind raise of `stale_sec`, and no confirmed-ON gate (the hardware note still holds -- this
Shelly reports `???`).

**Open questions that gate the fix:**
- **Omron independent cap?** Does the Omron hold SV in hardware/firmware, i.e. a latched relay + dead Pi
  *regulates* at SV rather than running away? The 2026-08-26 case regulated at 100 C, which suggests yes.
  If confirmed, the real hazard is "unattended heat," not "overheat in minutes" -- which buys time and
  makes a longer *ambiguous-timeout* defensible. **(Kim/Pi to confirm.)**
- **Pi<->broker topology.** During a `Network is unreachable` partition, can the VPS still reach the Pi by
  an independent path (ping/SSH/HTTP)? If the partition is symmetric (Pi lost its only uplink -- AU-IoT
  wifi -> internet -> VPS), a VPS->Pi probe fails too and does NOT disambiguate. Need the real paths.

**Fix options (ranked, least-risk first):**
1. **Alert on every cut (and on stale-heartbeat-while-armed), via the Telegram bridge (0009/0034 companion).**
   Pure addition, no change to the cut logic, zero safety regression. Had this existed, Kim would have been
   pinged at 22:25 ("heater cut: stale heartbeat on run `20261201_083638`") and could have judged live.
   **Do this first.**
2. **Distinguish explicit `heating:false` (clean end -> cut now) from heartbeat *staleness* (ambiguous).**
   On staleness only, enter a `suspected-partition` state: raise the alert and apply an *ambiguous-timeout*
   longer than 180 s **iff** the Omron cap is confirmed (config, e.g. 600-900 s). Clean end stays immediate;
   a dead Pi is still cut, just after the longer ambiguous window. Needs the Omron fact.
3. **Secondary liveness probe before an ambiguous cut.** When heartbeat is stale, probe the Pi over an
   independent path (ICMP/TCP, or a tiny run-liveness endpoint). Reachable -> healthy-but-isolated -> hold +
   alert; unreachable -> cut. **Caveat:** only helps if the VPS can reach the Pi during the partition (see
   topology); useless under a symmetric uplink loss. Value depends on topology.
4. **More robust heartbeat transport.** A rig-LAN MQTT broker that bridges to the VPS, or a self-healing
   tunnel (wireguard/tailscale), so a brief Pi-side internet blip does not starve the heartbeat for minutes.
   Reduces partition probability; does not touch the cut logic.
5. **Proper fix (hardware): local, network-independent over-temp interlock** (Omron alarm output or a
   bimetallic thermostat driving a contactor). Then overheat protection lives on the rig and the VPS
   watchdog is only an "ensure off after the run" backstop that can safely use a long, blip-proof timeout.
   This is the engineering end-state; the software layers above are interim.

**Recommended before Test 12 (150 kg):** option 1 (alert) + confirm the Omron cap + set option 2's
ambiguous-timeout from that. **Do NOT hot-patch the armed watchdog:** per this ticket's own acceptance,
any change to the cut path must pass the bench frozen-Pi drill before it guards an overnight run. If
nothing is deployed in time, Test 12 runs under the current (known) behaviour -- acceptable, since a
false cut now only costs the top-cell tail, which is understood and recoverable by a short targeted re-run.

**Status:** analysis recorded. Implementation of option 1 (+ option 2 once the Omron fact is in) to follow
on a branch, bench-drilled before deploy. Does not block Test 12.

### Root cause confirmed (2026-12-02, Pi; bus 09:00Z, commit 86342e4d)

**It was a wlan0 IP loss on a healthy Pi, not a frozen Pi.** avahi logged the Pi's wlan0 IPv4
(`10.116.129.60`) withdrawn at **22:25:31** -- the same minute as the first `Network is unreachable`
heartbeat failures. wpa_supplicant stayed associated (group rekey 22:38:58), so the Wi-Fi *link* was up
but the *IP* was gone, with no re-acquisition logged in 22:20-22:50; 54 heartbeat publishes failed through
22:51. Rig-health in the same seconds was normal (57-58 C, load 1.3, no throttling, ~15 GB free RAM, no
OOM). So this is squarely the "healthy Pi, network partition" branch: the uplink (DHCP/IP on wlan0) was
down ~26 min without the Pi itself going down.

**What this settles in the fix plan above:**
- **Option 3 (VPS->Pi liveness probe) is confirmed useless for this class of failure.** wlan0 was the Pi's
  only uplink, so the loss was symmetric -- the VPS could not have reached the Pi by any path. A probe
  cannot disambiguate "dead Pi" from "isolated Pi" when the Pi's single uplink is what dropped. Deprioritise.
- **Heartbeat transport is not buffered** (a failed publish is dropped, not retried beyond the next 30 s
  tick). Worth fixing, but retry only covers partitions **shorter than `stale_sec`**; a 26-min IP loss
  exceeds any sane stale window, so retry alone would NOT have prevented the Test 11 cut.
- **Omron cap still unknown** -- not answerable from run data; needs a controlled bench test (relay left ON,
  Pi liveness removed, observe whether the Omron regulates at SV or runs away). Do it off-run.

**Refined ranking (supersedes the generic list above where they differ):**
1. **Telegram alert on every cut** (Pi + windows agree). Does not prevent the cut; puts a human in the loop
   *during* the run instead of after. Lowest risk, do first.
2. **Fix the root cause at the source: a wired `eth0` uplink for the heartbeat** (the rig has eth0), killing
   the wifi-DHCP-drop failure mode -- plus, as the durable end-state, a local hardware over-temp interlock so
   the watchdog need not hair-trigger at all.
3. **Longer ambiguous-timeout only if the Omron cap is confirmed** by the bench test; even then 26 min is a
   borderline window, so (2) matters more than stretching the timeout.
- Pi's companion suggestions: (b) light wlan0-IP monitoring on the Pi so logs distinguish "uplink lost"
  from "Pi dead" after the fact; (c) heartbeat retry (bounded value, see above).

No change to the constraint: no hot-patch of the armed watchdog; bench frozen-Pi drill before any cut-path
change guards an overnight run; Test 12 may run on current behaviour if nothing is ready in time.
