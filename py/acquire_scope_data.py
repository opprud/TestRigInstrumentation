#!/usr/bin/env python3
import argparse
import json
import os
import time
import logging
import math
import asyncio
import threading
import subprocess
import sys
from datetime import datetime, UTC
from zoneinfo import ZoneInfo
from pathlib import Path

import numpy as np
import h5py

from scope_utils import ScopeManager


TZ = ZoneInfo("Europe/Copenhagen")
DEBUG = False


def now_pair():
    return datetime.now(TZ).isoformat(), datetime.now(UTC).isoformat()


# ---------------------------------------------------------------------------
# Unified run event log. Both the scope thread (acquire_loop) and the runner
# side (update_cb / scope-thread exception handler) append here, so ALL
# failures — scope wedges AND RS485/VFD/Modbus errors + the stop reason — land
# in one human-readable file (run_dir/acquire_scope.log).
# ---------------------------------------------------------------------------
_LOG_LOCK = threading.Lock()
_EVENT_LOG_PATH = None  # set once per run by acquire_loop


def _event_log(msg):
    line = f"[{now_pair()[0]}] {msg}"
    print(line, flush=True)
    p = _EVENT_LOG_PATH
    if not p:
        return
    try:
        with _LOG_LOCK:
            with open(p, "a", encoding="utf-8") as lf:
                lf.write(line + "\n")
    except Exception:
        pass


def W(scope, cmd, sleep=0.0, retries=5):
    last = None
    for attempt in range(retries):
        try:
            scope.write(cmd)
            if sleep:
                time.sleep(sleep)
            return
        except (ConnectionRefusedError, ConnectionResetError, TimeoutError, OSError) as e:
            last = e
            # exponential-ish backoff
            time.sleep(0.5 * (2 ** attempt))
    raise last


def Q(scope, cmd, sleep=0.0, retries=5):
    last = None
    for attempt in range(retries):
        try:
            result = scope.query(cmd)
            if sleep:
                time.sleep(sleep)
            return result
        except (ConnectionRefusedError, ConnectionResetError, TimeoutError, OSError) as e:
            last = e
            time.sleep(0.5 * (2 ** attempt))
    raise last
    

def read_ieee_block(scope, cmd, retries=5, base_sleep=0.5):
    """
    Bruger query_binary() fra SocketScope/VisaScope.
    Returnerer renset IEEE 488.2 blok (payload).

    Retry'er ved midlertidige socket-fejl (ConnectionRefused/Reset/Timeout/OSError).
    """
    last_exc = None

    for attempt in range(retries):
        try:
            data = scope.query_binary(cmd)
            break
        except (ConnectionRefusedError, ConnectionResetError, TimeoutError, OSError) as e:
            last_exc = e
            time.sleep(base_sleep * (2 ** attempt))
    else:
        # exhausted retries
        raise last_exc

    if not data:
        return data

    if data.startswith(b"#") and len(data) > 2:
        try:
            nd = int(chr(data[1]))
            nlen = int(data[2:2 + nd].decode())
            return data[2 + nd:2 + nd + nlen]
        except Exception:
            return data

    return data

def open_scope_with_pyvisa(config: dict):
    """
    Open scope exactly like UI/api_server.py does (PyVISA TCPIP::IP::INSTR).
    Reads IP from either:
      - config["scope_ip"]   (UI style)
      - config["scope"]["ip"/"host"/"scope_ip"] (nested style)
    """
    try:
        import pyvisa
    except Exception:
        return None

    scope_cfg = config.get("scope", {}) or {}

    ip = (
        config.get("scope_ip")  # <-- IMPORTANT: matches api_server.py
        or scope_cfg.get("ip")
        or scope_cfg.get("host")
        or scope_cfg.get("scope_ip")
    )
    if not ip:
        return None

    rm = pyvisa.ResourceManager("@py")
    inst = rm.open_resource(f"TCPIP::{ip}::INSTR")

    inst.timeout = int(scope_cfg.get("timeout_ms", 20000))
    inst.write_termination = "\n"
    inst.read_termination = "\n"

    try:
        inst.write("*CLS")
        inst.query("*OPC?")
    except Exception:
        pass

    try:
        print(inst.query("*IDN?").strip())
    except Exception:
        pass

    return inst

def visa_query_text(inst, cmd: str, timeout_ms: int = 15000, max_bytes: int = 8192) -> str:
    """
    Robust SCPI text query for PyVISA without using read_raw() (can throw VI_ERROR_IO on pyvisa-py).
    Uses read_bytes(..., break_on_termchar=True) so we stop on read_termination (\\n).
    """
    old_timeout = inst.timeout
    try:
        inst.timeout = timeout_ms

        # Ensure session uses newline terminations (you already set these on open)
        # inst.write_termination = "\n"
        # inst.read_termination = "\n"

        # Send query
        if not cmd.endswith("\n"):
            cmd += "\n"
        inst.write(cmd.rstrip("\n"))

        # Read until termination char (typically '\n')
        data = inst.read_bytes(max_bytes, break_on_termchar=True)

        # read_bytes can return bytearray/bytes
        if isinstance(data, bytearray):
            data = bytes(data)

        return data.decode(errors="ignore").strip()
    finally:
        inst.timeout = old_timeout
        
def open_scope_with_autodetect(config):
    scope_cfg = config.get("scope", {}) or {}

    # If scope_ip is present (UI style), ALWAYS use PyVISA on TCPIP::<ip>::INSTR
    ip = config.get("scope_ip")
    if ip:
        import pyvisa
        # rm = pyvisa.ResourceManager("@py")
        rm = pyvisa.ResourceManager()   # default (typisk @ivi hvis Keysight/NI-VISA er installeret)
        
        port = int(scope_cfg.get("preferred_port", 5025))
        inst = rm.open_resource(f"TCPIP::{ip}::{port}::SOCKET")

        inst.timeout = int(scope_cfg.get("timeout_ms", 20000))
        inst.write_termination = "\n"
        inst.read_termination = "\n"

        try:
            inst.write("*CLS")
            inst.query("*OPC?")
        except Exception:
            pass

        try:
            print(inst.query("*IDN?").strip())
        except Exception:
            pass

        return inst

    # Fallback: old autodetect (preferred_port 5025 / ScopeManager)
    preferred_port = scope_cfg.get("preferred_port", None)
    mgr = ScopeManager(preferred_port=preferred_port)

    if mgr.scope is None:
        raise RuntimeError("Kan ikke autodetektere scope.")

    print(mgr.idn())
    return mgr
    
def visa_query_number(inst, cmd: str, timeout_ms: int = 15000) -> str:
    old_timeout = inst.timeout
    try:
        inst.timeout = timeout_ms
        # inst.query() virker for *OPC? hos dig, så vi bruger den her.
        return inst.query(cmd).strip()
    finally:
        inst.timeout = old_timeout
        
def socket_query_line(ip: str, port: int, cmd: str, timeout_sec: float = 3.0) -> str:
    import socket
    s = socket.create_connection((ip, port), timeout=timeout_sec)
    s.settimeout(timeout_sec)
    try:
        s.sendall((cmd.strip() + "\n").encode("ascii", errors="ignore"))
        chunks = []
        while True:
            buf = s.recv(4096)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
        return b"".join(chunks).decode(errors="ignore").strip()
    finally:
        try:
            s.close()
        except Exception:
            pass

def socket_capture_waveform(ip: str, port: int, src: str, points: int, fmt: str, timeout_sec: float = 15.0,
                            points_mode: str = "RAW"):
    import socket
    import numpy as np
    import time

    def send(s, cmd):
        s.sendall((cmd + "\n").encode("ascii", errors="ignore"))

    def recv_first_then_drain(s, first_timeout: float, drain_timeout: float) -> bytes:
        """
        Read first bytes with longer timeout, then drain any remaining bytes
        with short timeout. Does NOT require newline to terminate.
        """
        # First chunk
        s.settimeout(first_timeout)
        first = s.recv(4096)
        if not first:
            return b""

        chunks = [first]

        # Drain
        s.settimeout(drain_timeout)
        while True:
            try:
                buf = s.recv(4096)
                if not buf:
                    break
                chunks.append(buf)
            except TimeoutError:
                break

        return b"".join(chunks)

    def query_text(s, cmd) -> str:
        send(s, cmd)
        data = recv_first_then_drain(s, first_timeout=timeout_sec, drain_timeout=0.2)
        return data.decode(errors="ignore").strip()

    def query_opc(s):
        # *OPC? should return quickly; still use robust read
        return query_text(s, "*OPC?")

    def recv_exact(s, n):
        chunks = []
        remaining = n
        while remaining > 0:
            buf = s.recv(min(65536, remaining))
            if not buf:
                raise ConnectionError("Socket closed during recv_exact")
            chunks.append(buf)
            remaining -= len(buf)
        return b"".join(chunks)

    def query_ieee_block_payload(s, cmd) -> bytes:
        """
        Send query that returns IEEE 488.2 definite-length block and return payload only.
        """
        send(s, cmd)

        # Read "#<nd>"
        s.settimeout(timeout_sec)
        first2 = recv_exact(s, 2)
        if not first2.startswith(b"#"):
            # not a block; best-effort drain
            rest = recv_first_then_drain(s, first_timeout=0.5, drain_timeout=0.2)
            return first2 + rest

        nd = int(chr(first2[1]))
        len_bytes = recv_exact(s, nd)
        nlen = int(len_bytes.decode("ascii"))
        payload = recv_exact(s, nlen)

        # optional trailing newline (best-effort)
        try:
            s.settimeout(0.2)
            _ = s.recv(2)
        except Exception:
            pass

        return payload

    s = socket.create_connection((ip, port), timeout=timeout_sec)
    s.settimeout(timeout_sec)
    try:
        # Fresh-state
        send(s, "*CLS")
        query_opc(s)

        # Digitize first — acquire into full memory
        send(s, ":DIGITIZE")
        query_opc(s)

        # Configure waveform readout AFTER acquisition
        send(s, f":WAV:SOUR {src}")
        send(s, f":WAV:POIN:MODE {points_mode}")
        send(s, f":WAV:POIN {points}")
        send(s, f":WAV:FORM {fmt}")

        if fmt == "WORD":
            send(s, ":WAV:UNS 0")
            send(s, ":WAV:BYT MSBFirst")
        else:
            send(s, ":WAV:UNS 1")

        # Preamble (robust read, no newline assumption)
        pre_line = query_text(s, ":WAV:PRE?")
        # Optional: if empty, ask error queue once (helps debug)
        if not pre_line:
            err = query_text(s, ":SYST:ERR?")
            raise RuntimeError(f"Empty PRE? response. SYST:ERR?={err}")

        pre = pre_line.split(",")
        xinc = float(pre[4])
        xorg = float(pre[5])
        xref = float(pre[6])
        yinc = float(pre[7])
        yorg = float(pre[8])
        yref = float(pre[9])

        # Data block
        payload = query_ieee_block_payload(s, ":WAV:DATA?")
        if fmt == "WORD":
            raw = np.frombuffer(payload, dtype=">i2")
        else:
            raw = np.frombuffer(payload, dtype=np.uint8)

        return raw, xinc, xorg, xref, yinc, yorg, yref

    finally:
        try:
            s.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Shared low-level SCPI socket helpers (used by socket_capture_sweep).
# Mirror the proven logic from socket_capture_waveform(), but at module level
# so a SINGLE TCP session + a SINGLE :DIGITIZE can serve a whole multi-channel
# sweep instead of digitizing once per channel.
# ---------------------------------------------------------------------------
def _scpi_send(s, cmd):
    s.sendall((cmd + "\n").encode("ascii", errors="ignore"))


def _scpi_recv_first_then_drain(s, first_timeout, drain_timeout=0.2):
    s.settimeout(first_timeout)
    first = s.recv(4096)
    if not first:
        return b""
    chunks = [first]
    s.settimeout(drain_timeout)
    while True:
        try:
            buf = s.recv(4096)
            if not buf:
                break
            chunks.append(buf)
        except TimeoutError:
            break
    return b"".join(chunks)


def _scpi_query_text(s, cmd, timeout_sec):
    _scpi_send(s, cmd)
    data = _scpi_recv_first_then_drain(s, first_timeout=timeout_sec, drain_timeout=0.2)
    return data.decode(errors="ignore").strip()


def _scpi_recv_exact(s, n):
    chunks = []
    remaining = n
    while remaining > 0:
        buf = s.recv(min(65536, remaining))
        if not buf:
            raise ConnectionError("Socket closed during recv_exact")
        chunks.append(buf)
        remaining -= len(buf)
    return b"".join(chunks)


def _scpi_query_ieee_block(s, cmd, timeout_sec):
    """Send a query returning an IEEE 488.2 definite-length block; return payload."""
    _scpi_send(s, cmd)
    s.settimeout(timeout_sec)
    first2 = _scpi_recv_exact(s, 2)
    if not first2.startswith(b"#"):
        rest = _scpi_recv_first_then_drain(s, first_timeout=0.5, drain_timeout=0.2)
        return first2 + rest
    nd = int(chr(first2[1]))
    len_bytes = _scpi_recv_exact(s, nd)
    nlen = int(len_bytes.decode("ascii"))
    payload = _scpi_recv_exact(s, nlen)
    try:
        s.settimeout(0.2)
        _ = s.recv(2)
    except Exception:
        pass
    return payload


def socket_capture_sweep(ip, port, sources, points, fmt, timeout_sec=30.0, points_mode="RAW",
                         read_fft=False):
    """
    Capture every channel from a SINGLE acquisition: one :DIGITIZE, then read
    each source from the same acquisition memory over one reused TCP connection.

    This is ~Nx lighter on the scope than digitizing per channel (one digitize
    and one socket instead of N), and all channels come from the same shot.

    Returns: { source: (raw_ndarray, xinc, xorg, xref, yinc, yorg, yref), ... }
    Raises on protocol/transport failure so the caller can retry/skip the sweep.

    read_fft: also read the scope's own FFT (math source FUNC) computed from the SAME
    :DIGITIZE, after the channels. Returned under key "FUNC" with the same tuple shape, but
    x is frequency (Hz) and y is the FFT's display unit (dBV on this scope). Its failure is
    reported as "_fft_error" and never fails the sweep: losing the scope's FFT for one sweep
    must not cost the waveforms it was computed from.
    """
    import socket
    import numpy as np

    step = "connect"
    s = None
    try:
        s = socket.create_connection((ip, port), timeout=timeout_sec)
        s.settimeout(timeout_sec)

        # Fresh state, then ONE digitize for all displayed channels
        step = "*CLS"
        _scpi_send(s, "*CLS")
        _scpi_query_text(s, "*OPC?", timeout_sec)
        step = "DIGITIZE"
        _scpi_send(s, ":DIGITIZE")
        step = "OPC-after-DIGITIZE"
        _scpi_query_text(s, "*OPC?", timeout_sec)

        # Readout format — set once for the connection (persists across sources)
        step = "config-readout"
        _scpi_send(s, f":WAV:POIN:MODE {points_mode}")
        _scpi_send(s, f":WAV:POIN {points}")
        _scpi_send(s, f":WAV:FORM {fmt}")
        if fmt == "WORD":
            _scpi_send(s, ":WAV:UNS 0")
            _scpi_send(s, ":WAV:BYT MSBFirst")
        else:
            _scpi_send(s, ":WAV:UNS 1")

        results = {}
        for src in sources:
            step = f"SOUR {src}"
            _scpi_send(s, f":WAV:SOUR {src}")

            # Preamble is per-channel (vertical scale differs)
            step = f"PRE? {src}"
            pre_line = _scpi_query_text(s, ":WAV:PRE?", timeout_sec)
            if not pre_line:
                err = _scpi_query_text(s, ":SYST:ERR?", timeout_sec)
                raise RuntimeError(f"Empty PRE? for {src}. SYST:ERR?={err}")
            pre = pre_line.split(",")
            xinc = float(pre[4]); xorg = float(pre[5]); xref = float(pre[6])
            yinc = float(pre[7]); yorg = float(pre[8]); yref = float(pre[9])

            step = f"DATA? {src}"
            payload = _scpi_query_ieee_block(s, ":WAV:DATA?", timeout_sec)
            if fmt == "WORD":
                raw = np.frombuffer(payload, dtype=">i2")
            else:
                raw = np.frombuffer(payload, dtype=np.uint8)

            results[src] = (raw, xinc, xorg, xref, yinc, yorg, yref)

        if read_fft:
            try:
                step = "SOUR FUNC"
                _scpi_send(s, ":WAV:SOUR FUNC")
                # RAW is a channel-memory mode; a math waveform is read in NORMal.
                _scpi_send(s, ":WAV:POIN:MODE NORM")
                _scpi_send(s, ":WAV:POIN MAX")
                step = "PRE? FUNC"
                pre_line = _scpi_query_text(s, ":WAV:PRE?", timeout_sec)
                if not pre_line:
                    raise RuntimeError("empty PRE? for FUNC")
                pre = pre_line.split(",")
                step = "DATA? FUNC"
                payload = _scpi_query_ieee_block(s, ":WAV:DATA?", timeout_sec)
                raw = (np.frombuffer(payload, dtype=">i2") if fmt == "WORD"
                       else np.frombuffer(payload, dtype=np.uint8))
                results["FUNC"] = (raw, float(pre[4]), float(pre[5]), float(pre[6]),
                                   float(pre[7]), float(pre[8]), float(pre[9]))
            except Exception as e:
                results["_fft_error"] = f"step={step}: {type(e).__name__}: {e}"

        return results
    except Exception as e:
        # Annotate which SCPI step failed so the caller's log pinpoints the cause
        raise RuntimeError(f"step={step}: {type(e).__name__}: {e}") from e
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass


def _raw_to_tv(raw, pre, src):
    """Convert raw samples + preamble (xinc,xorg,xref,yinc,yorg,yref) to (t, v, meta)."""
    xinc, xorg, xref, yinc, yorg, yref = pre
    v = (raw - yref) * yinc + yorg
    n = len(v)
    t = (np.arange(n) - xref) * xinc + xorg
    fs = 1.0 / xinc if xinc > 0 else None
    return t, v, {
        "x_increment": xinc,
        "x_origin": xorg,
        "x_reference": xref,
        "y_increment": yinc,
        "y_origin": yorg,
        "y_reference": yref,
        "sample_rate": fs,
        "points_reported": n,
        "source": src,
    }


def read_waveform(scope, channel_cfg, acq_cfg):
    src = channel_cfg["source"]
    pts_cfg = acq_cfg["points"]
    points = "MAX" if str(pts_cfg).upper() == "MAX" else int(pts_cfg)
    fmt = acq_cfg.get("waveform_format", "WORD").upper()
    points_mode = str(acq_cfg.get("points_mode", "RAW")).upper()

    scope_cfg = acq_cfg.get("_scope_cfg") or {}
    ip = scope_cfg.get("ip") or scope_cfg.get("scope_ip")
    port = int(scope_cfg.get("preferred_port", 5025))

    # socket-only capture (UI-sekvens på én TCP session)
    raw, xinc, xorg, xref, yinc, yorg, yref = socket_capture_waveform(
        ip=ip, port=port, src=src, points=points, fmt=fmt, timeout_sec=15.0,
        points_mode=points_mode
    )

    v = (raw - yref) * yinc + yorg
    n = len(v)
    t = (np.arange(n) - xref) * xinc + xorg
    fs = 1.0 / xinc if xinc > 0 else None

    return t, v, {
        "x_increment": xinc,
        "x_origin": xorg,
        "x_reference": xref,
        "y_increment": yinc,
        "y_origin": yorg,
        "y_reference": yref,
        "sample_rate": fs,
        "points_reported": n,
        "source": src,
    }
    
def timestamped_path(base, ts_local):
    root, ext = os.path.splitext(base)
    dt = datetime.fromisoformat(ts_local)
    stamp = dt.strftime("%Y%m%d_%H%M%S")
    return f"{root}_{stamp}{ext or '.h5'}"

def make_run_id() -> str:
    # Same timezone as the rest of the script
    return datetime.now(TZ).strftime("%Y%m%d_%H%M%S")


def _apply_profile_to_scope_cfg(scope_cfg: dict, profile_cfg: dict) -> dict:
    """
    Map test-profile.json -> acquire_scope_data acquisition config
    so scope sampling matches test duration + interval + scope_points.
    """
    out = json.loads(json.dumps(scope_cfg))  # simple deep copy

    duration_min = (
        profile_cfg.get("duration_minutes")
        or (profile_cfg.get("test_parameters", {}) or {}).get("duration_minutes")
        or 0
    )
    duration_sec = float(duration_min) * 60.0

    prof_acq = profile_cfg.get("acquisition", {}) or {}
    interval_sec = prof_acq.get("interval_sec")
    if interval_sec is None:
        interval_sec = out.get("acquisition", {}).get("interval_sec", 1.0)
    interval_sec = float(interval_sec) if float(interval_sec) > 0 else 1.0

    samples = 1
    if duration_sec > 0:
        samples = max(1, int(math.ceil(duration_sec / interval_sec)))

    out.setdefault("acquisition", {})
    out["acquisition"]["interval_sec"] = interval_sec
    out["acquisition"]["samples"] = samples

    if "scope_points" in prof_acq and prof_acq["scope_points"] is not None:
        sp = prof_acq["scope_points"]
        out["acquisition"]["points"] = "MAX" if str(sp).upper() == "MAX" else int(sp)

    if "waveform_format" in prof_acq and prof_acq["waveform_format"]:
        out["acquisition"]["waveform_format"] = str(prof_acq["waveform_format"])

    # Acquisition setup: a profile overrides config.json ONLY for the keys it
    # actually specifies. Keys absent from the profile keep the config.json
    # default (deep-copied into `out` at the top of this function).
    for key in ("points_mode", "acq_type", "trigger_sweep"):
        if prof_acq.get(key):
            out["acquisition"][key] = str(prof_acq[key])

    # acq_points (acquisition memory depth) may be an int or "MAX"
    if prof_acq.get("acq_points") is not None:
        out["acquisition"]["acq_points"] = prof_acq["acq_points"]

    return out
    
def open_scope_session(config):
    """
    Open a fresh PyVISA session to the scope (UI-like behavior: open -> use -> close per sweep).
    Uses scope_ip + preferred_port (5025) from config.
    """
    import pyvisa

    scope_cfg = config.get("scope", {}) or {}
    ip = config.get("scope_ip")
    if not ip:
        raise RuntimeError("scope_ip mangler i config.json")

    port = int(scope_cfg.get("preferred_port", 5025))

    rm = pyvisa.ResourceManager()  # will still be pyvisa-py in your env, but fresh session helps
    inst = rm.open_resource(f"TCPIP::{ip}::{port}::SOCKET")

    inst.timeout = int(scope_cfg.get("timeout_ms", 20000))
    inst.write_termination = "\n"
    inst.read_termination = "\n"

    # Fresh-state like API does
    try:
        inst.write("*CLS")
        inst.query("*OPC?")
    except Exception:
        pass

    return inst
    
def _query_scope_settings(ip: str, port: int, channels: list) -> dict:
    """
    Query scope for current hardware settings.
    Returns dict with timebase, trigger, acq and per-channel settings.
    """
    settings = {}
    try:
        # Timebase
        settings["timebase_range"]     = socket_query_line(ip, port, ":TIM:RANG?")
        settings["timebase_scale"]     = socket_query_line(ip, port, ":TIM:SCAL?")
        settings["timebase_position"]  = socket_query_line(ip, port, ":TIM:POS?")
        settings["timebase_reference"] = socket_query_line(ip, port, ":TIM:REF?")
        settings["timebase_mode"]      = socket_query_line(ip, port, ":TIM:MODE?")

        # Trigger
        settings["trigger_coupling"]   = socket_query_line(ip, port, ":TRIG:COUP?")
        settings["trigger_level"]      = socket_query_line(ip, port, ":TRIG:LEV?")
        settings["trigger_slope"]      = socket_query_line(ip, port, ":TRIG:SLOP?")

        # Acquisition
        settings["acq_type"]           = socket_query_line(ip, port, ":ACQ:TYPE?")
        settings["acq_mode"]           = socket_query_line(ip, port, ":ACQ:MODE?")
        try:
            settings["acq_sample_rate"] = socket_query_line(ip, port, ":ACQ:SRAT?")
        except Exception:
            pass
        settings["acq_points"]         = socket_query_line(ip, port, ":ACQ:POIN?")

    except Exception as e:
        if DEBUG:
            print(f"[scope_settings] Error querying global settings: {e}")

    # Per-channel settings
    ch_settings = {}
    for ch in channels:
        src = ch["source"]   # e.g. "CHAN1"
        alias = ch["name"]
        try:
            ch_settings[alias] = {
                "source":           src,
                # The sensor this alias actually is. Carried from config.json so an archived file
                # is self-describing: the aliases UL/AE/SP say nothing on their own, and they were
                # documented the WRONG WAY ROUND until 2026-10-21 (ticket 0049), so a reader of an
                # older file cannot tell which convention applied. Writing it per run removes the
                # guesswork for every run from here on.
                "sensor":           str(ch.get("notes") or ""),
                "bandwidth_limit":  socket_query_line(ip, port, f":{src}:BWL?"),
                "coupling":         socket_query_line(ip, port, f":{src}:COUP?"),
                "display":          socket_query_line(ip, port, f":{src}:DISP?"),
                "impedance":        socket_query_line(ip, port, f":{src}:IMP?"),
                "invert":           socket_query_line(ip, port, f":{src}:INV?"),
                "offset":           socket_query_line(ip, port, f":{src}:OFFS?"),
                "probe_attenuation":socket_query_line(ip, port, f":{src}:PROB?"),
                "range":            socket_query_line(ip, port, f":{src}:RANG?"),
                "scale":            socket_query_line(ip, port, f":{src}:SCAL?"),
                "units":            socket_query_line(ip, port, f":{src}:UNIT?"),
            }
        except Exception as e:
            if DEBUG:
                print(f"[scope_settings] Error querying {src}: {e}")
            ch_settings[alias] = {"source": src, "sensor": str(ch.get("notes") or "")}

    settings["channels"] = ch_settings
    return settings


def _scope_write(ip: str, port: int, cmd: str, timeout_sec: float = 3.0):
    """Send a write-only SCPI command (no response expected)."""
    import socket as _socket
    s = _socket.create_connection((ip, port), timeout=timeout_sec)
    s.settimeout(timeout_sec)
    try:
        if not cmd.endswith("\n"):
            cmd += "\n"
        s.sendall(cmd.encode("ascii", errors="ignore"))
        time.sleep(0.05)  # brief pause for scope to process
    finally:
        try:
            s.close()
        except Exception:
            pass


def _resolve_scope_fft(scope_cfg: dict, profile_cfg: dict, cli_fft: str = None) -> dict:
    """
    Resolve the scope's on-screen FFT (math function) for this run.

    Precedence: --fft on|off (CLI / dashboard)  >  profile scope_fft  >  config.json scope_fft.
    Nothing set anywhere -> {} -> the scope is left exactly as the front panel has it. That is
    the default on purpose: a run never sends *RST, so an FFT Kim switched on by hand survives
    a run untouched unless something here asks to change it.

    Accepted shapes:  "scope_fft": true | false
                      "scope_fft": {"enabled": true, "source": "UL", "window": "HANN",
                                    "center_hz": 50000, "span_hz": 100000}
    """
    def _norm(v):
        if v is None:
            return None
        if isinstance(v, bool):
            return {"enabled": v}
        if isinstance(v, dict):
            return dict(v)
        return None

    out = {}
    for layer in ((scope_cfg or {}).get("scope_fft"), (profile_cfg or {}).get("scope_fft")):
        n = _norm(layer)
        if n:
            out.update(n)
    if cli_fft and cli_fft.lower() in ("on", "off"):
        out["enabled"] = cli_fft.lower() == "on"
    if "enabled" not in out:
        return {}
    return out


def _apply_scope_fft(ip: str, port: int, channels: list, fft_cfg: dict):
    """
    Switch the scope's FFT math display on or off. Display only: the HDF5 still stores the
    channels' time-domain waveforms (:WAV:SOUR CHANx), and analysis computes its own FFTs.

    Never fatal -- an FFT that did not switch is a missing on-screen view, not bad data -- but
    never silent either: the state is read back and logged, and recorded in the metadata.
    """
    if not fft_cfg:
        return
    enabled = bool(fft_cfg.get("enabled"))
    name_to_source = {ch["name"]: ch["source"] for ch in channels}
    last_err = None
    for attempt in range(1, 4):
        try:
            if enabled:
                _scope_write(ip, port, ":FUNC:OPER FFT")
                src = fft_cfg.get("source")
                if src:
                    src = name_to_source.get(src, src)       # alias (UL) or raw (CHAN1)
                    _scope_write(ip, port, f":FUNC:SOUR1 {src}")
                if fft_cfg.get("window"):
                    _scope_write(ip, port, f":FUNC:WIND {fft_cfg['window']}")
                if fft_cfg.get("span_hz") is not None:
                    _scope_write(ip, port, f":FUNC:SPAN {fft_cfg['span_hz']}")
                if fft_cfg.get("center_hz") is not None:
                    _scope_write(ip, port, f":FUNC:CENT {fft_cfg['center_hz']}")
            _scope_write(ip, port, f":FUNC:DISP {'ON' if enabled else 'OFF'}")
            last_err = None
            break
        except Exception as e:
            last_err = e
            if attempt < 3:
                print(f"[scope_fft] attempt {attempt}/3 failed ({e!r}); retrying", flush=True)
                time.sleep(1.0 * attempt)
    if last_err is not None:
        msg = f"[scope_fft] Error setting FFT {'ON' if enabled else 'OFF'}: {last_err!r}"
        print(msg, flush=True)
        _event_log(msg)
        return
    # The first read right after the writes can come back empty (seen 2026-10-27), so retry.
    msg = f"[scope_fft] FFT {'ON' if enabled else 'OFF'} sent; readback empty"
    for _ in range(3):
        try:
            time.sleep(0.5)
            got = (socket_query_line(ip, port, ":FUNC:DISP?") or "").strip()
            if got:
                msg = f"[scope_fft] FFT requested={'ON' if enabled else 'OFF'} scope reports DISP={got}"
                break
        except Exception as e:
            msg = f"[scope_fft] FFT {'ON' if enabled else 'OFF'} sent; readback failed: {e!r}"
    print(msg, flush=True)
    _event_log(msg)


def _query_scope_fft(ip: str, port: int) -> dict:
    """Read the FFT/math state for /metadata/scope_settings/FFT. Best effort, per field."""
    out = {}
    for key, q in (("display", ":FUNC:DISP?"), ("operation", ":FUNC:OPER?"),
                   ("source", ":FUNC:SOUR1?"), ("window", ":FUNC:WIND?"),
                   ("center_hz", ":FUNC:CENT?"), ("span_hz", ":FUNC:SPAN?")):
        try:
            out[key] = socket_query_line(ip, port, q)
        except Exception:
            pass
    return out


def _verify_scope_channel(ip: str, port: int, src: str, settings: dict):
    """Raise if the scope does not report the probe/range/offset/coupling just written."""
    bad = []
    time.sleep(0.2)
    for key, q in (("probe", "PROB"), ("volt_range", "RANG"), ("volt_offset", "OFFS"),
                   ("coupling", "COUP")):
        if key not in settings:
            continue
        got = (socket_query_line(ip, port, f":{src}:{q}?") or "").strip()
        want = settings[key]
        if key == "coupling":
            ok = got.upper().startswith(str(want).upper()[:2])
        else:
            try:
                g, w = float(got), float(want)
                # The scope rounds ranges to its own steps; allow 2 % (or 1 mV near zero).
                ok = abs(g - w) <= max(0.02 * abs(w), 1e-3)
            except ValueError:
                ok = False
        if not ok:
            bad.append(f"{q} want {want} got {got!r}")
    if bad:
        raise RuntimeError(f"{src} read-back mismatch: " + "; ".join(bad))


def _apply_scope_channel_settings(ip: str, port: int, channels: list, profile_cfg: dict,
                                  strict: bool = False):
    """
    Apply scope channel settings from test profile scope_channels section.
    Only channels listed in scope_channels are adjusted.
    """
    scope_ch_cfg = (profile_cfg or {}).get("scope_channels", {})
    if not scope_ch_cfg:
        return

    name_to_source = {ch["name"]: ch["source"] for ch in channels}

    for alias, settings in scope_ch_cfg.items():
        src = name_to_source.get(alias)
        if not src:
            if DEBUG:
                print(f"[scope_channels] Unknown alias '{alias}', skipping")
            continue
        # Retry the whole per-channel block. The scope's LXI socket refuses connections
        # intermittently at startup (ticket 0029), and a single ConnectionRefused here used to
        # leave that channel at whatever range it happened to carry from the last session while
        # the run recorded the profile's numbers in its metadata. Seen 2026-09-01: the SP window
        # fix (8.0/4.5) never reached the scope, so SP still clipped at standstill through a run
        # whose profile said otherwise. The file looks entirely valid either way.
        last_err = None
        for attempt in range(1, 4):
          try:
            # Turn the channel ON first. ":DIGITIZE" with no argument digitises only the
            # channels the scope is currently *displaying*, and that display state is not
            # part of the profile -- it persists from whatever anyone last did at the front
            # panel. Found 2026-08-29 with CHAN1/CHAN2 switched off after someone looked at
            # CHAN3 alone: a run started then would have captured one sensor of three, and
            # the profile would still have claimed all three.
            _scope_write(ip, port, f":{src}:DISP ON")
            if "timebase_range" in settings:
                _scope_write(ip, port, f":TIM:RANG {settings['timebase_range']}")
            # Probe attenuation first: the scope re-scales RANGe and OFFSet when PROBe changes,
            # so volt_range / volt_offset are in probe-corrected volts (x10 probe on SP since
            # 2026-12-09). Absent from the profile = left as the front panel has it.
            if "probe" in settings:
                _scope_write(ip, port, f":{src}:PROB {settings['probe']}")
            if "volt_range" in settings:
                _scope_write(ip, port, f":{src}:RANG {settings['volt_range']}")
            if "volt_offset" in settings:
                _scope_write(ip, port, f":{src}:OFFS {settings['volt_offset']}")
            if "coupling" in settings:
                _scope_write(ip, port, f":{src}:COUP {settings['coupling']}")
            # Read every setting back and treat a mismatch as a failure, so the retry re-sends
            # it. A write can be accepted and silently dropped: on 2026-10-27 AE stayed at the
            # front panel's 0.16 V range (it clipped at 0.204 Vpp) through four runs whose
            # profile said 5.0, with nothing logged, while the same block worked when re-run by
            # hand. Only a read-back catches that.
            _verify_scope_channel(ip, port, src, settings)
            if DEBUG:
                print(f"[scope_channels] Applied {alias} ({src}): {settings}")
            last_err = None
            break
          except Exception as e:
            last_err = e
            if attempt < 3:
                print(f"[scope_channels] {alias} attempt {attempt}/3 failed ({e!r}); retrying",
                      flush=True)
                time.sleep(1.0 * attempt)
        if last_err is not None:
            e = last_err
            # Never DEBUG-gated and never silent: an unapplied channel setting means
            # the waveform is digitised at the wrong volts/div, and the resulting file
            # still looks perfectly valid afterwards.
            msg = f"[scope_channels] Error applying {alias}: {e!r}"
            print(msg, flush=True)
            _event_log(msg)
            if strict:
                raise RuntimeError(f"scope channel setup failed for {alias}: {e}") from e


def _apply_scope_acquisition_settings(ip: str, port: int, acq_cfg: dict,
                                      strict: bool = False):
    """
    Apply global acquisition settings to the scope from the resolved config.

    These affect HOW :DIGITIZE acquires, so they must be set before acquisition:
      - acq_type      -> :ACQ:TYPE   (NORM | AVER | HRES | PEAK)
      - trigger_sweep -> :TRIG:SWE   (AUTO | NORM)
      - acq_points    -> :ACQ:POIN   (acquisition memory depth; int or "MAX")

    Memory depth is the lever for "max points per channel": in a fixed time
    window, points_captured = sample_rate * timebase_range, capped by the memory
    depth. Left on auto the scope picks a modest depth; forcing it up raises the
    sample rate (and the data captured) for the same time/div.

    points_mode / waveform_format / points are waveform *readout* settings and
    are applied per-capture in socket_capture_waveform(), not here.

    Precedence is already resolved upstream (profile overrides config.json in
    _apply_profile_to_scope_cfg); in manual mode acq_cfg is config.json directly.
    """
    if not acq_cfg:
        return

    acq_type      = acq_cfg.get("acq_type")
    trigger_sweep = acq_cfg.get("trigger_sweep")
    acq_points    = acq_cfg.get("acq_points")

    # Retry the whole block, exactly as the per-channel path above does. That retry was
    # added 2026-09-01 for the channel settings and NOT here, even though the comment below
    # already said the consequence is worse -- and on 2026-09-23 the gap fired: a startup
    # ConnectionRefused took out the acquisition settings on the first attempt with nothing
    # to catch it, while the channel settings beside it recovered on attempt 2. The run then
    # captures at whatever depth the scope was left in and the file looks entirely valid.
    last_err = None
    for attempt in range(1, 4):
        try:
            if acq_type:
                _scope_write(ip, port, f":ACQ:TYPE {str(acq_type).upper()}")
            if trigger_sweep:
                _scope_write(ip, port, f":TRIG:SWE {str(trigger_sweep).upper()}")
            if acq_points:
                # A number is clamped by the scope to its max valid depth for the
                # active-channel count; "MAX" is accepted on some firmware. If the
                # scope rejects the value it simply stays on auto (no crash).
                _scope_write(ip, port, f":ACQ:POIN {str(acq_points).upper()}")
            last_err = None
            break
        except Exception as e:
            last_err = e
            if attempt < 3:
                print(f"[scope_acq] attempt {attempt}/3 failed ({e!r}); retrying", flush=True)
                time.sleep(1.0 * attempt)

    if last_err is not None:
        e = last_err
        # Never silent: if :ACQ:POIN never lands, the run captures at whatever memory
        # depth the scope happened to be left in -- and nothing downstream can tell.
        msg = f"[scope_acq] Error applying acquisition settings: {e!r}"
        print(msg, flush=True)
        _event_log(msg)
        if strict:
            raise RuntimeError(f"scope acquisition setup failed: {e}") from e
        return

    # Read the depth back. A write that is accepted and ignored looks identical to one that
    # worked, and this drive has form for exactly that (see CLAUDE.md on the VFD registers).
    # The number the scope reports is what the sweeps will actually be, so log THAT, not what
    # we asked for -- the scope legitimately clamps the request to its per-channel maximum.
    if acq_points:
        try:
            got = socket_query_line(ip, port, ":ACQ:POIN?")
            msg = f"[scope_acq] acquisition depth requested={acq_points} scope reports={got}"
            print(msg, flush=True)
            _event_log(msg)
        except Exception as e:
            msg = f"[scope_acq] could not read back :ACQ:POIN? ({e!r}) -- depth UNVERIFIED"
            print(msg, flush=True)
            _event_log(msg)
    if DEBUG:
        print(f"[scope_acq] Applied acq_type={acq_type}, trigger_sweep={trigger_sweep}, acq_points={acq_points}")


def _write_metadata(h5f, config: dict, scope_idn: str, ts_local: str, ts_utc: str,
                    scope_settings: dict):
    """
    Write full metadata structure to HDF5 file matching the expected layout:
      /metadata                  — root attrs (created, idn, project etc.)
      /metadata/bearing          — bearing specs
      /metadata/lubricant        — lubricant specs
      /metadata/scope_settings   — scope hw settings + per-channel subgroups
      /metadata/test_parameters  — test params
    """
    store_cfg  = config.get("store", {}) or {}
    store_attrs = store_cfg.get("attrs", {}) or {}

    meta_grp = h5f.create_group("metadata")
    meta_grp.attrs["created_local"] = ts_local
    meta_grp.attrs["created_utc"]   = ts_utc
    meta_grp.attrs["scope_idn"]     = scope_idn

    # Store-level attrs (project, operator, scope_model …)
    for k, v in store_attrs.items():
        meta_grp.attrs[k] = str(v)

    # --- bearing ---
    bearing_cfg = config.get("bearing", {}) or {}
    bg = meta_grp.create_group("bearing")
    for k, v in bearing_cfg.items():
        try:
            bg.attrs[k] = v
        except Exception:
            bg.attrs[k] = str(v)

    # --- lubricant ---
    lubricant_cfg = config.get("lubricant", {}) or {}
    lg = meta_grp.create_group("lubricant")
    for k, v in lubricant_cfg.items():
        try:
            lg.attrs[k] = v
        except Exception:
            lg.attrs[k] = str(v)

    # --- scope_settings ---
    ss_grp = meta_grp.create_group("scope_settings")
    ch_data = scope_settings.pop("channels", {})
    for k, v in scope_settings.items():
        if isinstance(v, dict):                 # e.g. "fft" -> its own subgroup
            sg = ss_grp.create_group(k)
            for kk, vv in v.items():
                try:
                    sg.attrs[kk] = float(vv)
                except (ValueError, TypeError):
                    sg.attrs[kk] = str(vv) if vv is not None else ""
            continue
        # Try to cast numerics
        try:
            ss_grp.attrs[k] = float(v)
        except (ValueError, TypeError):
            ss_grp.attrs[k] = str(v) if v is not None else ""

    for ch_alias, ch_vals in ch_data.items():
        cg = ss_grp.create_group(ch_alias)
        for k, v in ch_vals.items():
            try:
                cg.attrs[k] = float(v)
            except (ValueError, TypeError):
                cg.attrs[k] = str(v) if v is not None else ""

    # --- test_parameters ---
    tp_cfg = config.get("test_parameters", {}) or {}
    tpg = meta_grp.create_group("test_parameters")
    for k, v in tp_cfg.items():
        try:
            tpg.attrs[k] = v
        except Exception:
            tpg.attrs[k] = str(v)

    return meta_grp


def _arm_heater_guard(run_dir, profile_cfg):
    """
    Spawn the detached heater guard for this run (ticket 0008).

    The guarantee that the heater is switched off must not depend on anyone
    remembering to start a guard by hand — a run started without one leaves the
    heater energised, which is precisely what ticket 0004 exists to prevent.

    Detached (start_new_session) so it outlives this process being killed, which
    is the whole point: a crashed run is the case that needs the guard most.
    The script path is resolved next to this file, never a temporary directory —
    the guard shells out to shelly_control.py relative to its own location, and a
    /tmp cleanup overnight once left a guard unable to switch anything.
    """
    try:
        cfg_path = Path(__file__).resolve().parent / "shelly_config.json"
        shelly_cfg = {}
        if cfg_path.exists():
            shelly_cfg = json.loads(cfg_path.read_text()) or {}
        if not shelly_cfg.get("heater_guard_enabled", True):
            print("[heater-guard] disabled in shelly_config.json — run is UNGUARDED", flush=True)
            return None

        dur_s = float((profile_cfg or {}).get("duration_minutes", 0) or 0) * 60.0
        margin_s = max(45 * 60.0, 0.05 * dur_s)   # cover retries and overruns
        deadline = time.time() + dur_s + margin_s

        guard = Path(__file__).resolve().parent / "heater_guard.py"
        if not guard.exists():
            print(f"[heater-guard] {guard} missing — run is UNGUARDED", flush=True)
            return None

        ch_id = int(shelly_cfg.get("heater_channel_id", 0))
        ch = str(shelly_cfg.get("heater_channel_name", "heater"))
        stale_min = float(shelly_cfg.get("heater_guard_stale_min", 15))
        log_path = Path(run_dir) / "heater_guard.log"

        with open(log_path, "ab") as lf:
            proc = subprocess.Popen(
                [sys.executable, "-u", str(guard),
                 "--run", str(run_dir),
                 "--deadline", str(deadline),
                 "--channel-id", str(ch_id),
                 "--channel", ch,
                 "--stale-min", str(stale_min)],
                stdout=lf, stderr=lf, stdin=subprocess.DEVNULL,
                start_new_session=True)
        print(f"[heater-guard] armed pid={proc.pid} channel={ch_id}/{ch} "
              f"deadline={datetime.fromtimestamp(deadline).isoformat(timespec='seconds')} "
              f"log={log_path}", flush=True)
        _event_log(f"[heater-guard] armed pid={proc.pid} deadline={deadline:.0f}")
        return proc.pid
    except Exception as e:
        # Never take the run down over this, but never let it pass unnoticed either.
        print(f"[heater-guard] FAILED to arm ({e!r}) — run is UNGUARDED", flush=True)
        try:
            _event_log(f"[heater-guard] FAILED to arm: {e!r}")
        except Exception:
            pass
        return None


# OE sensor id -> short dataset alias, taken from the vendor's own test_configs filenames
# (03_mic_amb.json, 04_mic_mch.json, ...) rather than invented here, so the HDF5, config.json
# and the harness all call a channel the same thing. get_sensor_name() returns display strings
# like "Ambient Microphone" -- fine for a UI, awkward as an HDF5 key because of the spaces, and
# inconsistent with the scope channels next door, which use UL / AE / SP.
OE_SENSOR_ALIASES = {
    0: "battery",
    1: "temp_amb",
    2: "temp_mch",
    3: "mic_amb",
    4: "mic_mch",
    5: "adxl1002",
    6: "adxl362_x",
    7: "adxl362_y",
    8: "adxl362_z",
    9: "ism330_acc_x",
    10: "ism330_acc_y",
    11: "ism330_acc_z",
    12: "ism330_gyro_x",
    13: "ism330_gyro_y",
    14: "ism330_gyro_z",
    15: "mmc5603_x",
    16: "mmc5603_y",
    17: "mmc5603_z",
    18: "drv425",
}


def _oe_dataset_name(sensor_id, sensor_name):
    """Short, stable HDF5 key for an OE channel.

    Falls back to a slug of the display name for a sensor id we do not know, so a firmware that
    adds channels still produces something usable rather than a group full of "unknown".
    """
    try:
        alias = OE_SENSOR_ALIASES.get(int(sensor_id))
    except (TypeError, ValueError):
        alias = None
    if alias:
        return alias
    slug = "".join(c.lower() if c.isalnum() else "_" for c in str(sensor_name or "unknown"))
    while "__" in slug:
        slug = slug.replace("__", "_")
    return slug.strip("_") or "unknown"


def _drain_oe_queue(h5f, oe_queue, state, telemetry_store, sweep_idx, ds_kwargs, logr):
    """
    Move any finished OE captures from the sampler thread into /oe_samples.

    Called from the scope thread only, so the HDF5 file keeps a single writer.
    Non-blocking: it takes whatever is ready and returns — a slow BLE capture
    must never hold up a sweep.
    """
    if oe_queue is None:
        return
    while True:
        try:
            rec = oe_queue.get_nowait()
        except Exception:
            return  # queue.Empty (and anything else) => nothing more to do
        try:
            grp_root = state.get("grp")
            if grp_root is None:
                # Created lazily so a run with OE disabled keeps its old layout.
                grp_root = h5f.create_group("oe_samples")
                # State the accuracy in the file rather than only in a ticket: whoever opens
                # this in a year has the caveat in front of them, not in a repo they may not have.
                grp_root.attrs["tick_definition"] = (
                    "tick_start = run-relative seconds from the same origin as /sweeps tick. "
                    "Sample i is at tick_start + i / sample_rate_hz.")
                grp_root.attrs["tick_accuracy"] = (
                    "tick_start marks the host's sample() call, not the device's internal "
                    "record-start. A residual sub-second offset (BLE round-trip + firmware) "
                    "cannot be closed: the sensor returns no timestamp. Good to sub-second; "
                    "NOT valid for sample-level (10 us) waveform overlay.")
                state["grp"] = grp_root

            n = state.get("n", 0)
            g = grp_root.create_group(f"oe_{n:03d}")
            state["n"] = n + 1

            g.attrs["t_start"] = rec.get("t_start", "")
            g.attrs["t_stop"] = rec.get("t_stop", "")
            if rec.get("tick_start") is not None:
                try:
                    g.attrs["tick_start"] = float(rec["tick_start"])
                except (TypeError, ValueError):
                    pass
            g.attrs["device_name"] = str(rec.get("device_name", ""))
            g.attrs["device_address"] = str(rec.get("device_address", ""))
            g.attrs["mask"] = int(rec.get("mask", 0))
            g.attrs["sensors"] = [int(x) for x in (rec.get("sensors") or [])]
            # Tie the capture to the operating point it was taken at.
            g.attrs["near_sweep"] = int(sweep_idx)
            for k, v in dict(telemetry_store).items():
                if v is None:
                    continue
                try:
                    g.attrs[f"telem_{k}"] = v
                except Exception:
                    g.attrs[f"telem_{k}"] = str(v)

            for ch in rec.get("samples") or []:
                full_name = str(ch.get("sensor_name") or "unknown")
                sensor_id = ch.get("sensor_id")
                name = _oe_dataset_name(sensor_id, full_name)
                data = ch.get("data") or []
                try:
                    ds = g.create_dataset(name, data=data, **ds_kwargs)
                except Exception:
                    ds = g.create_dataset(name, data=[float(x) for x in data], **ds_kwargs)
                # Keep the vendor's display name and id on the dataset: the alias is for
                # analysis code, these are what tie a channel back to the harness.
                ds.attrs["sensor_name"] = full_name
                if sensor_id is not None:
                    try:
                        ds.attrs["sensor_id"] = int(sensor_id)
                    except (TypeError, ValueError):
                        pass
                # Without a sample rate a mic capture is an array with no time axis, and no
                # way to recover one later. The device does not send the rate with the data,
                # so it comes from config; the source is recorded alongside it so a wrong
                # number is traceable rather than silently authoritative.
                rate = (state.get("rates") or {}).get(str(sensor_id))
                if rate is None:
                    rate = (state.get("rates") or {}).get(sensor_id)
                if rate is not None:
                    try:
                        ds.attrs["sample_rate_hz"] = float(rate)
                        ds.attrs["sample_rate_source"] = str(
                            (state.get("rates") or {}).get("_source", "config.json oe.sample_rate_hz"))
                    except (TypeError, ValueError):
                        pass
            logr(f"[oe] stored capture oe_{n:03d} near sweep {sweep_idx}")
        except Exception as e:
            # Losing one OE capture must never take the run with it.
            logr(f"[oe] FAILED to store capture: {e!r}")


def _write_active_marker(out_path, h5f, last_sweep, samples, acq_cfg, profile_name, finished):
    """Auto-resume contract (Kim 2026-12-07): after every completed sweep, flush the HDF5 and
    atomically rewrite <run_dir>/active_run.json. A clean end sets finished:true. A power cut
    leaves finished:false, which the boot-time resume service reads (see TEAM/BUS.md)."""
    try:
        h5f.flush()
        run_dir = Path(out_path).parent
        payload = {
            "run_id": run_dir.name,
            "h5": str(Path(out_path).name),
            "profile": profile_name,
            "last_completed_sweep": int(last_sweep),
            "samples_planned": int(samples),
            "last_tick_sec": (round(time.monotonic() - acq_cfg["_run_tick_t0"], 3)
                              if acq_cfg.get("_run_tick_t0") is not None else None),
            "profile_path": acq_cfg.get("_profile_path"),
            "ts": datetime.now().isoformat(timespec="seconds"),
            "finished": bool(finished),
        }
        tmp = run_dir / "active_run.json.tmp"
        with open(tmp, "w") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, run_dir / "active_run.json")
    except Exception as e:  # never let the marker kill a run
        _event_log(f"[resume] active_run.json not written: {e!r}")


def acquire_loop(config):
    store_cfg = config["store"]
    acq_cfg   = config["acquisition"]
    channels  = [c for c in config["channels"] if c.get("enabled", True)]

    ts_local, ts_utc = now_pair()
    out_path = store_cfg["output_file"]

    if store_cfg.get("timestamped", True):
        out_path = timestamped_path(out_path, ts_local)

    # --- HDF5 compression settings from store config ---
    # Supported: "none", "gzip", "lzf"
    # gzip accepts compression_opts 1-9 (default 4)
    compress_mode = str(store_cfg.get("compress", "none")).strip().lower()
    ds_kwargs = {}  # extra kwargs for create_dataset()

    if compress_mode in ("gzip", "lzf"):
        ds_kwargs["compression"] = compress_mode
        ds_kwargs["chunks"] = True  # required for compression
        if compress_mode == "gzip":
            ds_kwargs["compression_opts"] = int(store_cfg.get("compression_level", 4))
        if DEBUG:
            print(f"[acquire_loop] HDF5 compression: {compress_mode} (opts={ds_kwargs.get('compression_opts', 'N/A')})")
    elif store_cfg.get("chunk", False):
        # Chunking without compression (allows resizing etc.)
        ds_kwargs["chunks"] = True
    if DEBUG and not ds_kwargs:
        print("[acquire_loop] HDF5 compression: none")

    # The per-channel "time" dataset is a pure ramp, (arange(n)-xref)*xinc + xorg, and
    # xinc/xorg/xref/sample_rate are already stored as channel attrs — omitting it is
    # lossless and roughly halves the sweep payload (Azure cost). Readers reconstruct
    # from the attrs (plot_waveform.load_waveform does this transparently).
    write_time_axis = bool(store_cfg.get("time_axis", True))
    if DEBUG and not write_time_axis:
        print("[acquire_loop] time axis: omitted (store.time_axis=false; reconstruct from attrs)")

    # Inject scope connection info (used by read_waveform/socket_capture_waveform)
    scope_cfg_inner = {
        "ip": config.get("scope_ip"),
        "scope_ip": config.get("scope_ip"),
        "preferred_port": (config.get("scope", {}) or {}).get("preferred_port", 5025),
    }
    acq_cfg["_scope_cfg"] = scope_cfg_inner

    ip   = scope_cfg_inner["ip"]
    port = int(scope_cfg_inner["preferred_port"])

    # Query IDN and scope settings once before opening HDF5
    scope_idn = ""
    try:
        scope_idn = socket_query_line(ip, port, "*IDN?", timeout_sec=3.0)
    except Exception:
        pass

    # Small delay to let scope finish IDN response before sending channel settings
    time.sleep(0.5)

    # Apply profile scope_channels FIRST, then query so HDF5 reflects actual settings
    try:
        _apply_scope_channel_settings(ip, port, channels, config.get("_profile_cfg"),
                                      strict=True)
    except Exception as e:
        if DEBUG:
            print(f"[acquire_loop] Could not apply scope channel settings: {e}")

    # Apply global acquisition settings (acq_type, trigger_sweep) from the
    # resolved config so they take effect on the scope AND so the settings
    # queried below for HDF5 metadata reflect the configured values.
    try:
        _apply_scope_acquisition_settings(ip, port, acq_cfg, strict=True)
    except Exception as e:
        if DEBUG:
            print(f"[acquire_loop] Could not apply scope acquisition settings: {e}")

    # On-screen FFT: only touched if config/profile/--fft asks (see _resolve_scope_fft).
    # Not re-applied in the recovery path: :STOP/*CLS do not change the math setup.
    _apply_scope_fft(ip, port, channels, config.get("scope_fft") or {})

    # Wait for scope to process settings before querying
    time.sleep(0.5)

    scope_settings = {}
    try:
        scope_settings = _query_scope_settings(ip, port, channels)
    except Exception as e:
        if DEBUG:
            print(f"[acquire_loop] Could not query scope settings: {e}")
    # Recorded whether or not this run changed it: a file should say what the screen showed.
    fft_state = _query_scope_fft(ip, port)
    if fft_state:
        scope_settings["fft"] = dict(fft_state)       # -> /metadata/scope_settings/fft

    # Shared telemetry dict — updated by test_runner via acq_cfg["_telemetry_store"];
    # acquire_loop reads the latest value per sweep and stamps it onto the sweep.
    #
    # This MUST keep the caller's object. It used to read `... or {}`, and an empty dict
    # is falsy: if the runner had not pushed its first tick by the time this line ran, the
    # shared reference was silently replaced by a fresh private dict, every later update
    # went to the *other* dict, and no sweep ever got a telem_* attribute again. The file
    # still looks completely valid — the waveforms are all there, the metadata is all there,
    # and only the per-sweep operating point is missing.
    #
    # It is a race, so it bit at random until ticket 0046 made the runner slow to start:
    # with the VFD powered down every Modbus connect times out at 3 s with retries, so the
    # first telemetry callback landed well after this line. Found 2026-09-30 by Kim asking
    # whether the block runs logged everything a normal run does. They did not.
    _ts = acq_cfg.get("_telemetry_store")
    telemetry_store: dict = _ts if _ts is not None else {}
    # OE BLE captures arrive on this queue from the sampler task (ticket 0001).
    oe_queue = acq_cfg.get("_oe_queue")
    # One origin for both streams (ticket 0025). Manual mode has no runner, so it simply starts
    # its own here; what matters is that scope and OE never compute separate ones.
    tick_t0 = acq_cfg.get("_run_tick_t0")
    if tick_t0 is None:
        tick_t0 = time.monotonic()
    oe_state: dict = {"grp": None, "n": 0,
                      "rates": acq_cfg.get("_oe_sample_rates") or {}}

    def _stop_requested():
        return "stop_event" in acq_cfg and acq_cfg["stop_event"].is_set()

    resuming = bool(acq_cfg.get("_resume_mode"))
    with h5py.File(out_path, "a" if resuming else "w") as h5f:
        if not resuming:
            _write_metadata(h5f, config, scope_idn, ts_local, ts_utc, scope_settings)

        # Record compression settings in file metadata
        h5f.attrs["compression"] = compress_mode
        if compress_mode == "gzip":
            h5f.attrs["compression_level"] = ds_kwargs.get("compression_opts", 4)

        sweeps_grp = h5f["sweeps"] if resuming else h5f.create_group("sweeps")

        samples  = int(acq_cfg["samples"])
        interval = float(acq_cfg["interval_sec"])

        # --- Capture parameters (resolved once) ---
        pts_cfg = acq_cfg["points"]
        cap_points = "MAX" if str(pts_cfg).upper() == "MAX" else int(pts_cfg)
        cap_fmt = acq_cfg.get("waveform_format", "WORD").upper()
        cap_points_mode = str(acq_cfg.get("points_mode", "RAW")).upper()
        cap_timeout = float(acq_cfg.get("read_timeout_sec", 30.0))
        max_retries = int(acq_cfg.get("sweep_retries", 2))
        cap_channels = [(ch["name"], ch["source"]) for ch in channels]
        cap_sources = [src for (_a, src) in cap_channels]
        # Store the scope's own FFT on every sweep whenever it is on screen at run start
        # (scope_fft.save: false opts out). Decided from the read-back state, not the request,
        # so a front-panel FFT nobody configured in software is captured too.
        cap_fft = (str((fft_state or {}).get("display", "0")).strip() in ("1", "ON")
                   and (config.get("scope_fft") or {}).get("save", True))
        fft_errors = 0

        # Unified per-run event log shared with the runner side (see _event_log):
        # scope failures AND RS485/VFD/Modbus errors + stop reason land together.
        global _EVENT_LOG_PATH
        _EVENT_LOG_PATH = str(Path(out_path).parent / "acquire_scope.log")
        _logr = _event_log

        def _recover_scope():
            # Un-wedge a stuck scope WITHOUT losing setup: :STOP halts acquisition
            # and *CLS clears status/errors — NEITHER changes timebase, volt/div,
            # memory depth or trigger. Then re-assert our settings so the retry is
            # guaranteed to capture at the intended config even if the scope state
            # was disturbed (NOT *RST / :SYST:PRES — those would reset to factory).
            try:
                import socket as _sock
                rs = _sock.create_connection((ip, port), timeout=5.0)
                rs.settimeout(5.0)
                try:
                    rs.sendall(b":STOP\n")
                    rs.sendall(b"*CLS\n")
                finally:
                    rs.close()
            except Exception as e:
                _logr(f"  recover: STOP/*CLS failed: {e!r}")
            try:
                _apply_scope_channel_settings(ip, port, channels, config.get("_profile_cfg"))
                _apply_scope_acquisition_settings(ip, port, acq_cfg)
            except Exception as e:
                _logr(f"  recover: re-apply settings failed: {e!r}")

        _logr(f"acquire start: {len(cap_sources)} ch {cap_sources} points={cap_points} "
              f"fmt={cap_fmt} mode={cap_points_mode} timeout={cap_timeout}s retries={max_retries} "
              f"scope_fft={'stored per sweep' if cap_fft else 'not stored'}")

        skipped = 0

        for i in range(int(acq_cfg.get("_resume_start_sweep") or 0), samples):

            if _stop_requested():
                _logr("Stopping acquisition early (stop_event set)")
                break

            sweep_t0 = time.monotonic()
            ts_local, ts_utc = now_pair()

            # --- Capture ALL channels in ONE acquisition (retry; skip on fail) ---
            # One :DIGITIZE + one reused TCP connection for every channel: far
            # lighter on the scope than digitizing per channel, and a transient
            # failure now costs a single sweep instead of aborting the whole run.
            captured = None
            for attempt in range(1, max_retries + 2):
                if _stop_requested():
                    break
                try:
                    captured = socket_capture_sweep(
                        ip, port, cap_sources, cap_points, cap_fmt,
                        timeout_sec=cap_timeout, points_mode=cap_points_mode,
                        read_fft=cap_fft,
                    )
                    break
                except Exception as e:
                    _logr(f"[sweep {i+1}/{samples}] capture attempt {attempt} failed: {e!r}")
                    if attempt <= max_retries:
                        _logr(f"[sweep {i+1}/{samples}] resetting scope before retry")
                        _recover_scope()
                    time.sleep(0.5)

            if captured is None:
                if _stop_requested():
                    _logr("Stopping acquisition early (stop_event set)")
                    break
                skipped += 1
                _logr(f"[sweep {i+1}/{samples}] SKIPPED (capture failed); continuing run")
                if i < samples - 1:
                    time.sleep(interval)
                continue

            # --- Write sweep ---
            sweep = sweeps_grp.create_group(f"sweep_{i:03d}")
            sweep.attrs["timestamp_local"] = ts_local
            sweep.attrs["timestamp_utc"]   = ts_utc
            # Run-relative seconds from the shared origin, so a sweep and an OE capture can be
            # placed on the same timeline. Wall-clock strings cannot do this: they are not
            # monotonic and drift against each other.
            sweep.attrs["tick"] = float(sweep_t0 - tick_t0)

            # Write latest telemetry snapshot as sweep attributes
            try:
                telem_snapshot = dict(telemetry_store)
                for k, v in telem_snapshot.items():
                    if v is None:
                        continue
                    try:
                        sweep.attrs[f"telem_{k}"] = v
                    except Exception:
                        sweep.attrs[f"telem_{k}"] = str(v)
            except Exception:
                pass

            for alias, src in cap_channels:
                tup = captured.get(src)
                if tup is None:
                    continue
                raw = tup[0]
                pre = tup[1:7]
                t, v, meta = _raw_to_tv(raw, pre, src)
                grp = sweep.create_group(alias)
                if write_time_axis:
                    grp.create_dataset("time", data=t, **ds_kwargs)
                grp.create_dataset("voltage", data=v, **ds_kwargs)
                for k, val in meta.items():
                    grp.attrs[k] = val

            # The scope's own FFT of this same shot -> /sweeps/sweep_NNN/FFT
            if cap_fft:
                ftup = captured.get("FUNC")
                if ftup is not None:
                    fx, fmag, fmeta = _raw_to_tv(ftup[0], ftup[1:7], "FUNC")
                    fg = sweep.create_group("FFT")
                    fg.create_dataset("frequency", data=fx, **ds_kwargs)
                    fg.create_dataset("magnitude", data=fmag, **ds_kwargs)
                    fmeta.pop("sample_rate", None)          # x is Hz here, not seconds
                    fmeta["x_unit"] = "Hz"
                    fmeta["y_unit"] = "scope FFT display unit (dBV by default)"
                    for k, val in fmeta.items():
                        fg.attrs[k] = val
                    for k, val in (fft_state or {}).items():
                        fg.attrs[f"scope_{k}"] = str(val)
                else:
                    fft_errors += 1
                    if fft_errors <= 5 or fft_errors % 100 == 0:
                        _logr(f"[sweep {i+1}/{samples}] scope FFT not stored "
                              f"({captured.get('_fft_error', 'no data')}); waveforms kept "
                              f"[{fft_errors} so far]")

            _msg = f"Sweep {i+1}/{samples}" + (f"  (skipped: {skipped})" if skipped else "")
            if (i + 1) % 25 == 0:
                _logr(_msg)                       # periodic checkpoint in the persistent log
            else:
                print(f"[{ts_local}] {_msg}", flush=True)

            # Fold in any OE captures that finished while this sweep ran.
            _drain_oe_queue(h5f, oe_queue, oe_state, telemetry_store, i, ds_kwargs, _logr)
            _write_active_marker(out_path, h5f, i, samples, acq_cfg,
                                 config.get("_profile_name"), finished=False)

            if i < samples - 1:
                if _stop_requested():
                    _logr("Stopping acquisition early (stop_event set)")
                    break
                # interval_sec is the sweep *period*, not an extra gap after the work.
                # Sleeping the full interval made the real cadence (work + interval),
                # so `samples` (= duration/interval) was never reachable and the
                # reported sweep_total always overstated what the run could do.
                time.sleep(max(0.0, interval - (time.monotonic() - sweep_t0)))

        # Last chance to store anything the sampler produced near the end.
        _drain_oe_queue(h5f, oe_queue, oe_state, telemetry_store,
                        max(0, samples - 1), ds_kwargs, _logr)
        if oe_state["n"]:
            _logr(f"acquire loop: stored {oe_state['n']} OE capture(s) in /oe_samples")

        if cap_fft:
            _logr(f"acquire loop: scope FFT missing on {fft_errors} sweep(s)")
        _logr(f"acquire loop ended — {skipped} sweep(s) skipped")
        _write_active_marker(out_path, h5f, max(0, samples - 1), samples, acq_cfg,
                             config.get("_profile_name"), finished=True)

    print(f"Gemte data i: {out_path}")
    
def _load_resume_marker(run_dir):
    """Read <run_dir>/active_run.json and refuse anything that is not an unfinished run."""
    p = Path(run_dir) / "active_run.json"
    if not p.is_file():
        raise SystemExit(f"[resume] no active_run.json in {run_dir}")
    m = json.loads(p.read_text(encoding="utf-8"))
    if m.get("finished"):
        raise SystemExit(f"[resume] {run_dir} finished cleanly - nothing to resume")
    if int(m.get("last_completed_sweep", -1)) < 0:
        raise SystemExit("[resume] no completed sweep recorded - start the run fresh instead")
    return m


def _resume_heater_on(run_dir):
    """A resumed run whose profile wants heat must re-energise the relay (CLI runs never do).
    The PV rise is still the only proof; this only logs what the relay reported."""
    try:
        r = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "shelly_control.py"),
                            "--on", "heater"], capture_output=True, text=True, timeout=60)
        _event_log(f"[resume] heater ON requested rc={r.returncode} {r.stdout.strip()[-120:]}")
    except Exception as e:
        _event_log(f"[resume] heater ON failed: {e!r} - check PV by hand")


def main():
    global DEBUG
    parser = argparse.ArgumentParser()
    parser.add_argument("config", help="config.json")
    parser.add_argument("profile", nargs="?", default=None, help="Optional test-profile.json (auto RPM+Temp)")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--resume", metavar="RUN_DIR", default=None,
                        help="Continue an unfinished run from its active_run.json (auto-resume).")
    parser.add_argument("--fft", choices=["on", "off", "keep"], default=None,
                        help="Scope on-screen FFT for this run; overrides scope_fft in "
                             "profile/config. Omitted or 'keep' = leave the scope as it is.")
    args = parser.parse_args()

    DEBUG = args.debug

    if args.resume and not args.profile:
        args.profile = _load_resume_marker(args.resume).get("profile_path")

    with open(args.config, "r") as f:
        scope_cfg = json.load(f)

    # --- Manual mode ---
    if not args.profile:
        scope_cfg["scope_fft"] = _resolve_scope_fft(scope_cfg, None, args.fft)
        acquire_loop(scope_cfg)
        return

    # --- Auto mode: runner + scope acquisition paired by run_id ---
    with open(args.profile, "r") as f:
        profile_cfg = json.load(f)
    scope_cfg["scope_fft"] = _resolve_scope_fft(scope_cfg, profile_cfg, args.fft)
    # Per-run metadata carried by the profile (bearing / lubricant / test_parameters) overrides config.json's,
    # so the HDF5 /metadata groups describe THIS run (lubricant matrix, clamp load, bias, slip_ring ...).
    for _blk in ("bearing", "lubricant", "test_parameters"):
        if isinstance(profile_cfg.get(_blk), dict):
            scope_cfg[_blk] = {**(scope_cfg.get(_blk) or {}), **profile_cfg[_blk]}

    resume_state = _load_resume_marker(args.resume) if args.resume else None
    if resume_state:
        run_id = resume_state["run_id"]
        run_dir = Path(args.resume).resolve()
    else:
        run_id = make_run_id()
        # Make a run directory next to output_file folder
        out_base = scope_cfg.get("store", {}).get("output_file", "output.h5")
        base_dir = Path(out_base).resolve().parent
        run_dir = base_dir / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

    # Announce the run folder up front. api_server parses this line from stdout to
    # populate run_folder; printing it only at the end of main() (as still happens
    # below) meant the dashboard could not link to the folder until the run was over.
    print(f"Run folder: {run_dir}", flush=True)

    # Arm the heater guard for this run before anything else can go wrong (ticket 0008).
    _arm_heater_guard(run_dir, profile_cfg)

    # Heartbeat for the VPS watchdog (ticket 0034): its absence is what makes the watchdog cut the heater.
    from heater_heartbeat import HeaterHeartbeat, profile_wants_heat
    heartbeat = HeaterHeartbeat(run_id, profile_wants_heat(profile_cfg),
                                log=lambda m: (print(m, flush=True), _event_log(m)))
    heartbeat.start()
    if resume_state and profile_wants_heat(profile_cfg):
        _resume_heater_on(run_dir)

    stop_event = asyncio.Event()
    scope_stop_event = threading.Event()

    # Shared telemetry dict: test_runner writes latest values, acquire_loop reads per sweep
    # Simple dict — Python GIL makes single-key assignments thread-safe enough here
    telemetry_store: dict = {}

    # Force scope output into run_dir with deterministic name (paired with run_id)
    scope_cfg = _apply_profile_to_scope_cfg(scope_cfg, profile_cfg)
    scope_cfg.setdefault("acquisition", {})
    scope_cfg["acquisition"]["stop_event"] = scope_stop_event
    scope_cfg["acquisition"]["_telemetry_store"] = telemetry_store
    # OE BLE sampler -> scope thread. Plain queue.Queue: the sampler is an asyncio
    # task in this thread, the scope loop is another thread, and the scope thread
    # stays the only HDF5 writer.
    import queue as _queue
    oe_queue = _queue.Queue()
    run_tick_t0 = time.monotonic()          # ticket 0025: one origin for scope + OE
    scope_cfg["acquisition"]["_run_tick_t0"] = run_tick_t0
    scope_cfg["acquisition"]["_oe_queue"] = oe_queue
    scope_cfg["acquisition"]["_oe_sample_rates"] = (scope_cfg.get("oe") or {}).get(
        "sample_rate_hz") or {}
    scope_cfg["_profile_cfg"] = profile_cfg  # for scope_channels settings
    scope_cfg["_profile_name"] = profile_cfg.get("name")  # active_run.json (auto-resume)
    scope_cfg["acquisition"]["_profile_path"] = str(Path(args.profile).resolve()) if args.profile else None
    if resume_state:
        scope_cfg["acquisition"]["_resume_mode"] = True
        scope_cfg["acquisition"]["_resume_start_sweep"] = int(resume_state["last_completed_sweep"]) + 1
        profile_cfg["_resume_offset_sec"] = float(resume_state.get("last_tick_sec") or 0)
        # Tick origin must keep the OLD run's clock (sweep tick and OE tick_start share it).
        run_tick_t0 = time.monotonic() - profile_cfg["_resume_offset_sec"]  # also used by the OE sampler
        scope_cfg["acquisition"]["_run_tick_t0"] = run_tick_t0
        _event_log(f"[resume] {run_id}: continuing at sweep {resume_state['last_completed_sweep'] + 1}, "
                   f"schedule offset {profile_cfg['_resume_offset_sec']:.1f}s")
    scope_cfg.setdefault("store", {})
    scope_cfg["store"]["timestamped"] = False
    scope_cfg["store"]["output_file"] = str(run_dir / f"scope_{run_id}.h5")

    stop_event = asyncio.Event()
    import signal

    def _handle_signal(signum, frame):
        print(f"[runner] Received signal {signum}, stopping...")
        try:
            stop_event.set()
            scope_stop_event.set()
        except Exception:
            pass

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    scope_err = {"exc": None}

    def scope_thread():
        try:
            acquire_loop(scope_cfg)
        except Exception as e:
            scope_err["exc"] = e
            try:
                import traceback
                _event_log(f"[scope] FATAL: {e!r}\n{traceback.format_exc()}")
            except Exception:
                pass
            # stop runner NOW if scope fails
            try:
                # stop_event is in outer scope
                loop = asyncio.get_running_loop()
                loop.call_soon_threadsafe(stop_event.set)
            except Exception:
                # no running loop in this thread; set directly is fine
                stop_event.set()
        finally:
            try:
                loop = asyncio.get_running_loop()
                loop.call_soon_threadsafe(stop_event.set)
            except Exception:
                pass
                
            scope_done.set()   
            
    scope_done = threading.Event()
    # t = threading.Thread(target=scope_thread, daemon=True)
    t = threading.Thread(target=scope_thread, daemon=False)
    
    t.start()

    async def run_profile():
        # Local imports so manual mode doesn't require these modules
        from test_runner import TestRunner
        from hardware_discovery import discover_serial_ports
        from omron_temp_poll import E5CCTool
        from rs510_vfd_control import RS510VFDController

        rs485_lock = asyncio.Lock()

        runner = TestRunner(
            rs485_lock=rs485_lock,
            data_dir=run_dir,                 # <-- JSONL into same run folder
            discover_serial_ports=discover_serial_ports,
            E5CCTool=E5CCTool,
            RS510VFDController=RS510VFDController,
            run_id=run_id,                    # <-- IMPORTANT: pairs file naming
        )

        _runner_seen = {"stop": None, "err": None}

        def update_cb(msg: dict):
            # Push latest telemetry values into shared store so acquire_loop
            # can stamp each sweep with current RPM, temperature etc.
            for key in ("rpm_target", "rpm_meas", "temp_target",
                        "omron_pv_c", "omron_sv_c",
                        "vfd_cmd_hz", "vfd_frequency_cmd_hz", "vfd_is_running",
                        "mass_g",
                        "elapsed_sec", "current_step", "total_steps"):
                if key in msg:
                    telemetry_store[key] = msg[key]

            # Surface RS485/VFD/runner errors + the stop reason into the shared
            # event log so failures are human-readable in acquire_scope.log
            # (not just buried per-sample in the telemetry JSONL).
            try:
                sr = msg.get("stop_reason")
                if sr and sr != _runner_seen["stop"]:
                    _runner_seen["stop"] = sr
                    _event_log(f"[runner] STOP reason={sr}")
                err = (msg.get("vfd_error") or msg.get("rpm_read_error")
                       or msg.get("omron_error") or msg.get("modbus_error"))
                if err and err != _runner_seen["err"]:
                    _runner_seen["err"] = err
                    _event_log(f"[runner] comm error: {err}")
            except Exception:
                pass

            # Always print [runner] line so api_server reader thread
            # can update live_telemetry for the UI (not gated on DEBUG)
            try:
                print("[runner]", json.dumps(msg, ensure_ascii=False), flush=True)
            except Exception:
                print("[runner]", msg, flush=True)

        # Optional OE BLE ultrasound-mic sampling (ticket 0001). Disabled unless the
        # config says otherwise, and never allowed to break the run.
        oe_task = None
        try:
            oe_cfg = (scope_cfg.get("oe") or {}) if isinstance(scope_cfg, dict) else {}
            if oe_cfg.get("enabled"):
                from oe_sampler import OeSampler
                sampler = OeSampler(oe_cfg, oe_queue, log=lambda m: print(m, flush=True),
                                    tick_t0=run_tick_t0)
                oe_task = asyncio.create_task(sampler.run(stop_event))
        except Exception as e:
            _event_log(f"[oe] sampler failed to start (continuing without it): {e!r}")
            print(f"[oe] sampler failed to start (continuing without it): {e!r}", flush=True)

        try:
            await runner.run(profile_cfg, update_cb=update_cb, stop_event=stop_event)
        finally:
            stop_event.set()
            scope_stop_event.set()  # Stop scope acquisition when runner finishes
            if oe_task is not None:
                try:
                    await asyncio.wait_for(oe_task, timeout=30)
                except Exception:
                    oe_task.cancel()

    try:
        asyncio.run(run_profile())
        # Wait for scope to finish all sweeps before exiting (prevents daemon thread from being killed early)
        scope_done.wait()
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        t.join(timeout=10.0)
        heartbeat.stop()

    if scope_err["exc"] is not None:
        raise scope_err["exc"]

    print(f"Run folder: {run_dir}")
    

if __name__ == "__main__":
    main()