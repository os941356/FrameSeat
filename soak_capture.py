"""Repeated real MF start/read/stop benchmark. No pixel data is written."""

import argparse
import ctypes as C
from ctypes import wintypes
import json
from pathlib import Path
import time

import numpy as np
from p010_capture import P010Capture, _live_callbacks
from probe_hdr import DEVICE, percentiles


class ProcessMemory(C.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
        (k, C.c_size_t)
        for k in (
            "peak_rss",
            "rss",
            "peak_paged",
            "paged",
            "peak_nonpaged",
            "nonpaged",
            "page",
            "peak_page",
            "private",
        )
    ]


def private_mib():
    m = ProcessMemory()
    m.cb = C.sizeof(m)
    if not C.windll.psapi.GetProcessMemoryInfo(C.c_void_p(-1), C.byref(m), m.cb):
        raise C.WinError()
    return m.private / (1024**2)


def run(seconds):
    t0 = time.perf_counter()
    report = {
        "epochs": [],
        "errors": [],
        "duration_s": 0,
        "purpose": "Capture-only hardware lifecycle; no HDR display/FG/A/V assertions.",
    }
    retained = []
    while time.perf_counter() - t0 < seconds:
        n = len(report["epochs"])
        w, h, fps = [(2560, 1440, 60), (3840, 2160, 30)][n % 2]
        start = time.perf_counter()
        ts = []
        host_to_owned_ms = []
        timeouts = 0
        bit_errors = 0
        row = {"width": w, "height": h, "requested_fps": fps}
        try:
            f = None
            with P010Capture(DEVICE, w, h, fps) as cap:
                opened = time.perf_counter()
                until = min(opened + 25, t0 + seconds)
                while time.perf_counter() < until:
                    f = cap.read(0.15)
                    if f is None:
                        timeouts += 1
                        continue
                    ts.append(f.arrival_seconds)
                    host_to_owned_ms.append((time.perf_counter() - f.arrival_seconds) * 1000)
                    if len(ts) % fps == 0:
                        y = f.planes[0]
                        a = np.ctypeslib.as_array(
                            (C.c_uint16 * (y.line_size * h // 2)).from_address(
                                y.buffer_ptr
                            )
                        ).reshape(h, -1)
                        bit_errors += int(np.count_nonzero(a[::48, :w:64] & 63))
                    # Retain a prior sample across new callbacks just like a UI
                    # consumer that misses a deadline, then release both owners.
                    retained.append(f)
                    if len(retained) > 1:
                        retained.pop(0).close()
                retained.clear()
            # A user can keep the latest frame during a capture mode switch.
            # Read a word after MF teardown, then release the frame explicitly.
            if f is not None:
                held_frame_valid = C.c_uint16.from_address(f.planes[0].buffer_ptr).value & 63 == 0
                f.close()
            else:
                held_frame_valid = None
            row.update(
                held_frame_valid_after_shutdown=held_frame_valid,
                callback_to_owned_host_frame_ms=percentiles(host_to_owned_ms),
                open_ms=(opened - start) * 1000,
                inputs=len(ts),
                sample_timeouts=timeouts,
                p010_nonzero_low6_sampled=bit_errors,
                elapsed_s=time.perf_counter() - start,
                measured_fps=(len(ts) - 1) / (ts[-1] - ts[0]) if len(ts) > 1 else 0,
                interval_ms=percentiles(np.diff(ts) * 1000),
                private_mib=private_mib(),
                remaining_callback_objects=len(_live_callbacks),
            )
        except Exception as exc:
            report["errors"].append(str(exc))
            break
        report["epochs"].append(row)
        print(n, w, h, len(ts), row["private_mib"], flush=True)
    report["duration_s"] = time.perf_counter() - t0
    return report


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--seconds", type=float, default=180)
    p.add_argument("--output", type=Path, default=Path("evidence/soak_capture.json"))
    args = p.parse_args()
    if args.seconds <= 0:
        p.error("seconds must be positive")
    result = run(args.seconds)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")
    raise SystemExit(int(bool(result["errors"])))
