"""Collect native P010 layouts, metadata, timings, and locally enumerated capture modes.

Run on Windows with the GC553 G2 available: python probe_hdr.py --seconds 10
Native sample timestamps, host callbacks and unique image estimates are reported
separately. Never assume colorimetry or source motion from P010 or negotiated fps.
"""

import argparse
import ctypes as C
import json
from importlib import metadata
from pathlib import Path
import subprocess
import tempfile
import time

import numpy as np
from p010_capture import P010Capture, guid

DEVICE = "Live Gamer Ultra 2.1-Video"


def percentiles(values):
    if not len(values):
        return None
    return dict(
        zip(
            ("p50", "p95", "p99"),
            np.round(np.percentile(values, [50, 95, 99]), 3).tolist(),
        )
    )


def capture(width, height, fps, seconds):
    times, stamps, changes, sampled_min, sampled_max = [], [], [], 1023, 0
    prev = None
    with P010Capture(DEVICE, width, height, fps) as cap:
        began = time.perf_counter()
        while time.perf_counter() - began < seconds + 1:
            frame = cap.read()
            if frame is None:
                continue
            try:
                if frame.arrival_seconds - began < 1:
                    continue
                y, uv = frame.planes
                a = np.ctypeslib.as_array(
                    (C.c_uint16 * (y.line_size // 2 * height)).from_address(
                        y.buffer_ptr
                    )
                ).reshape(height, -1)
                probe = (
                    a[:: max(1, height // 54), : width : max(1, width // 96)] >> 6
                ).astype(np.int16)
                sampled_min = min(sampled_min, int(probe.min()))
                sampled_max = max(sampled_max, int(probe.max()))
                if prev is not None:
                    changes.append(float(np.abs(probe - prev).mean()))
                prev = probe
                times.append(frame.arrival_seconds)
                stamps.append(frame.timestamp_seconds)
            finally:
                frame.close()
        report = dict(
            width=width,
            height=height,
            requested_fps=fps,
            received=len(times),
            metadata_mf=cap.metadata,
            all_native_types=cap.modes,
            low6_packing="MSB-aligned P010",
            verified_hdmi_hdr=None,
        )
        if len(times) < 2:
            raise RuntimeError("No post-warmup camera sample within capture interval")
        report.update(
            strides=[y.line_size, uv.line_size],
            plane_offset_bytes=uv.buffer_ptr - y.buffer_ptr,
            luma_sampled_range=[sampled_min, sampled_max],
            sample_time_units="MF 100ns converted to seconds",
            source_sample_times_s=stamps,
            callback_times_s=times,
            delivered_fps=(len(times) - 1) / (times[-1] - times[0]),
            arrival_gap_ms=percentiles(np.diff(times) * 1000),
            sample_timestamp_gap_ms=percentiles(np.diff(stamps) * 1000),
            sampled_luma_mad_codes=percentiles(changes),
            fraction_sampled_grid_exactly_repeated=changes.count(0) / len(changes),
            controller_to_photon_ms=None,
        )
        return report


def usb_link():
    # Match the physical video USB composite device, then query its actual hub port.
    ps = """$d=Get-PnpDevice -PresentOnly | Where-Object {$_.InstanceId -like 'USB\\VID_07CA&PID_2553\\*'} | Select-Object -First 1
if(!$d){exit 1}
$p=Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName DEVPKEY_Device_Parent,DEVPKEY_Device_Address
@{parent=($p|Where-Object KeyName -eq DEVPKEY_Device_Parent).Data;address=($p|Where-Object KeyName -eq DEVPKEY_Device_Address).Data}|ConvertTo-Json -Compress"""
    parent = json.loads(
        subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps], timeout=25
        )
    )
    cfg, kernel = C.windll.cfgmgr32, C.WinDLL("kernel32", use_last_error=True)
    hub = guid("f18a0e88-c30c-11d0-8815-00a0c906bed8")
    count = C.c_uint32()
    rc = cfg.CM_Get_Device_Interface_List_SizeW(
        C.byref(count), C.byref(hub), parent["parent"], 0
    )
    if rc:
        raise RuntimeError(f"Hub path size: {rc}")
    buf = C.create_unicode_buffer(count.value)
    rc = cfg.CM_Get_Device_Interface_ListW(
        C.byref(hub), parent["parent"], buf, count.value, 0
    )
    if rc or not buf.value:
        raise RuntimeError(f"Hub path lookup: {rc}")
    kernel.CreateFileW.restype = C.c_void_p
    handle = kernel.CreateFileW(buf.value, 0, 3, None, 3, 0, None)
    if handle == C.c_void_p(-1).value:
        raise C.WinError(C.get_last_error())
    try:
        req = (C.c_uint32 * 4)(parent["address"], 16, 4, 0)
        returned = C.c_uint32()
        ok = kernel.DeviceIoControl(
            C.c_void_p(handle), 0x22045C, req, 16, req, 16, C.byref(returned), None
        )
        if not ok:
            raise C.WinError(C.get_last_error())
        return dict(
            port=req[0],
            supported_protocols=req[2],
            flags=req[3],
            operating_super_speed=bool(req[3] & 1),
            operating_super_speed_plus=bool(req[3] & 4),
        )
    finally:
        kernel.CloseHandle(C.c_void_p(handle))


def inventory():
    result = {}
    ff = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-list_options",
            "true",
            "-f",
            "dshow",
            "-i",
            f"video={DEVICE}",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    result["dshow_media_types"] = [
        line.split("] ", 1)[-1].strip()
        for line in ff.stderr.splitlines()
        if "min s=" in line
    ]
    result["gpu"] = subprocess.check_output(
        [
            "nvidia-smi",
            "--query-gpu=name,driver_version,memory.total",
            "--format=csv,noheader",
        ],
        text=True,
    ).strip()
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "dxdiag.txt"
        subprocess.run(["dxdiag", "/whql:off", "/t", str(path)], timeout=75, check=True)
        raw = path.read_bytes()
        lines = raw.decode(
            "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf8",
            errors="replace",
        ).splitlines()
        keep = {
            "Card name",
            "Current Mode",
            "HDR Support",
            "Display Color Space",
            "Color Primaries",
            "Display Luminance",
            "Monitor Model",
            "Monitor Capabilities",
            "Advanced Color",
            "Active Color Mode",
            "Feature Levels",
            "DDI Version",
        }
        cards = []
        for line in lines:
            k, _, v = line.strip().partition(":")
            if k == "Card name":
                cards.append({})
            if cards and k in keep:
                cards[-1][k] = v.strip()
        result["dxdiag_displays"] = cards
    try:
        result["usb"] = usb_link()
    except Exception as e:
        result["usb"] = {"error": str(e)}
    for name in [
        "av",
        "PyNvVideoCodec",
        "nvidia-cuda-runtime-cu12",
        "cuda-python",
        "tensorrt",
        "PySide6",
        "numpy",
        "PyOpenGL",
        "sounddevice",
    ]:
        try:
            result[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            result[name] = None
    for dll, sym in [
        ("d3d11.dll", "D3D11CreateDevice"),
        ("nvofapi64.dll", "NvOFAPICreateInstanceD3D11"),
        ("nvcuda.dll", "cuInit"),
        ("d3dcompiler_47.dll", "D3DCompile"),
    ]:
        try:
            result[sym + "_export_present"] = bool(getattr(C.WinDLL(dll), sym))
        except (OSError, AttributeError):
            result[sym + "_export_present"] = False
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--seconds", type=float, default=6)
    p.add_argument("--output", type=Path, default=Path("evidence/hardware_probe.json"))
    args = p.parse_args()
    result = {
        "device": DEVICE,
        "tested_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "captures": [],
    }
    for w, h, fps in [(2560, 1440, 60), (3840, 2160, 30)]:
        try:
            obj = capture(w, h, fps, args.seconds)
            result["mf_native_types"] = obj.pop("all_native_types")
            print(w, h, obj["delivered_fps"], obj["metadata_mf"], flush=True)
        except Exception as exc:
            obj = {"width": w, "height": h, "error": str(exc)}
            print(obj, flush=True)
        result["captures"].append(obj)
    result["inventory"] = inventory()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")
