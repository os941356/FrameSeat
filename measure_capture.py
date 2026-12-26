"""Observe DirectShow packets before decode. Does not record video or open audio."""
import argparse
import json
import math
import multiprocessing as mp
from pathlib import Path
import statistics
import time

from capture_modes import (Mode, FORMATS, ALIASES, discover, dshow_options, ffmpeg_listing,
                           rate_value, video_names)


def assess(mode, observed, delivery):
    expected = "mjpeg" if mode.codec == "mjpeg" else "rawvideo"
    if (observed["width"], observed["height"]) != mode.size or observed["codec"] != expected:
        return "format_mismatch"
    if expected == "rawvideo" and ALIASES.get(observed["pixel_format"], observed["pixel_format"]) != mode.codec:
        return "format_mismatch"
    return "rate_mismatch" if abs(delivery / mode.fps - 1) > .02 else "matched"


def collect(device, mode, seconds, pipe):
    import av
    opts = {**dshow_options(mode), "rtbufsize": "64M", "fflags": "nobuffer"}
    stage = "open"
    try:
        with av.open("video=" + device, format="dshow", options=opts) as source:
            stream = source.streams.video[0]
            cc = stream.codec_context
            actual = dict(width=cc.width, height=cc.height, codec=cc.name,
                          pixel_format=cc.pix_fmt, nominal_rate=str(stream.average_rate or "unknown"))
            pipe.send({"negotiated": actual})
            stage = "receive"
            stamps = []
            sizes = []
            start = None
            for packet in source.demux(stream):
                if not packet.size:
                    continue
                now = time.perf_counter()
                if start is None:
                    start = now
                if now - start < 1:
                    continue
                sizes.append(packet.size)
                stamps.append(now)
                if now - stamps[0] >= seconds:
                    break
            if len(stamps) < 2 or stamps[-1] - stamps[0] < seconds:
                pipe.send({"status": "short_read", "packets": len(stamps)})
                return
            dt = stamps[-1] - stamps[0]
            fps = (len(stamps) - 1) / dt
            gaps = sorted((b-a)*1000 for a, b in zip(stamps, stamps[1:]))
            pipe.send(dict(status=assess(mode, actual, fps), seconds=round(dt, 3),
                           packets=len(stamps), packets_per_second=round(fps, 3),
                           bytes_per_packet_median=statistics.median(sizes),
                           interval_ms={f"p{q}": round(gaps[math.ceil(len(gaps)*q/100)-1], 3)
                                        for q in (50, 95, 99)}))
    except Exception as exc:
        # Avoid embedding a device path or machine-specific FFmpeg diagnostics.
        pipe.send({"status": stage + "_failed", "error": type(exc).__name__,
                   "errno": getattr(exc, "errno", None)})
    finally:
        pipe.close()


def measure(device, mode, seconds):
    result = dict(api="PyAV / DirectShow demux", requested=dshow_options(mode),
                  scope="Packet delivery only. Unique frame rate and bus encoding unknown.")
    reader, writer = mp.Pipe(duplex=False)
    worker = mp.Process(target=collect, args=(device, mode, seconds, writer))
    worker.start()
    writer.close()
    try:
        deadline = time.monotonic() + seconds + 12
        while "status" not in result and reader.poll(max(0, deadline - time.monotonic())):
            try:
                result.update(reader.recv())
            except EOFError:
                result["status"] = "worker_exited"
        result.setdefault("status", "timeout")
    finally:
        reader.close()
        worker.join(1)
        if worker.is_alive():
            worker.terminate()
            worker.join()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", help="DirectShow name. Omit to list video inputs.")
    parser.add_argument("--list", action="store_true", help="List candidate modes only.")
    parser.add_argument("--size", default="3840x2160")
    parser.add_argument("--fps", type=rate_value, default=120)
    parser.add_argument("--format", choices=FORMATS, default="nv12")
    parser.add_argument("--seconds", type=int, default=10, choices=range(2, 301), metavar="2..300")
    parser.add_argument("--out", type=Path, help="New JSON file. Existing reports are never overwritten.")
    args = parser.parse_args()
    if not args.device:
        names = video_names(ffmpeg_listing("-list_devices", "dummy"))
        if not names:
            parser.error("No DirectShow video inputs found. Check FFmpeg and your device.")
        print("\n".join(names))
        return 0
    if args.list:
        candidates = discover(args.device)
        for m in candidates:
            print(f"{m.width}x{m.height} {m.fps:g} {m.codec}")
        return 0 if candidates else 1
    try:
        w, h = map(int, args.size.lower().split("x"))
        if not (0 < w <= 16384 and 0 < h <= 16384):
            raise ValueError
    except ValueError:
        parser.error("Invalid --size. Use WIDTHxHEIGHT.")
    if args.out and args.out.exists():
        parser.error("Choose a new --out file.")
    result = measure(args.device, Mode(w, h, args.fps, args.format), args.seconds)
    report = json.dumps(result, indent=2)
    print(report)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("x", encoding="utf-8") as handle:
            handle.write(report + "\n")
    return 0 if result["status"] == "matched" else 1


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
