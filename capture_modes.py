"""DirectShow mode discovery. A driver listing is a hint, never a measurement."""
from dataclasses import dataclass
from fractions import Fraction
import re
import subprocess

FORMATS = {
    "nv12": "NV12", "yuyv422": "YUY2", "uyvy422": "UYVY",
    "yuv420p": "I420", "bgr24": "BGR24", "rgb24": "RGB24",
    "bgr0": "BGRX", "bgra": "BGRA", "mjpeg": "MJPEG", "p010": "P010 · 10-bit"
}
ALIASES = {"yuy2": "yuyv422", "uyvy": "uyvy422", "i420": "yuv420p",
           "mjpg": "mjpeg", "p010le": "p010"}
RATE_STEPS = (15, 24, 25, 30, 50, 60, 90, 100, 120, 144, 165, 200, 240, 360)
NTSC = (24000, 30000, 60000, 120000, 240000)
LINE = re.compile(r"(?:pixel_format|vcodec)=(\w+).*?min s=(\d+)x(\d+) fps=([\d./]+)"
                  r"\s+max s=(\d+)x(\d+) fps=([\d./]+)", re.I)


def is_gc553g2(name):
    return any(text in name.lower() for text in ("live gamer ultra 2.1", "gc553g2"))


def rate_value(text):
    rate = float(Fraction(str(text)))
    if not 0 < rate <= 1000:
        raise ValueError("Invalid capture rate")
    for n in NTSC:
        if abs(rate - n / 1001) < .002:
            return round(n / 1001, 3)
    return round(rate) if abs(rate - round(rate)) < .01 else round(rate, 4)


def rate_string(fps):
    for n in NTSC:
        if abs(fps - n / 1001) < .002:
            return f"{n}/1001"
    return f"{fps:g}"


@dataclass(frozen=True)
class Mode:
    width: int
    height: int
    fps: float
    codec: str

    @property
    def size(self):
        return self.width, self.height

    @property
    def priority(self):
        # Start near 1080p60, preferring raw video when rates and sizes match.
        return (self.codec == "p010", abs(self.height - 1080), abs(self.width - 1920),
                abs(self.fps - 60), list(FORMATS).index(self.codec), -self.fps)


def parse_modes(log):
    modes = set()
    for line in log.splitlines():
        match = LINE.search(line)
        if not match:
            continue
        fmt, w, h, low, w2, h2, high = match.groups()
        fmt = ALIASES.get(fmt.lower(), fmt.lower())
        if fmt not in FORMATS:
            continue
        try:
            low, high = rate_value(low), rate_value(high)
        except (ValueError, ZeroDivisionError):
            continue
        if (w, h) == (w2, h2):
            # A range may have gaps. Keep candidates tied to this format and size.
            rates = {low, high, *(n for n in RATE_STEPS if low <= n <= high)}
            modes.update(Mode(int(w), int(h), n, fmt) for n in rates)
        else:
            modes.add(Mode(int(w), int(h), low, fmt))
            modes.add(Mode(int(w2), int(h2), high, fmt))
    return sorted(modes, key=lambda m: m.priority)


def ffmpeg_listing(option, source, timeout=5):
    try:
        return subprocess.run(
            ["ffmpeg", "-hide_banner", "-f", "dshow", option, "true", "-i", source],
            capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        ).stderr or ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def discover(device):
    return parse_modes(ffmpeg_listing("-list_options", "video=" + device))


def video_names(log):
    return re.findall(r'"([^"]+)"\s*\(video\)', log)


def manual_modes():
    # No usable driver report. These candidates are explicitly labelled as manual.
    return sorted((Mode(w, h, f, c)
                   for w, h in ((1920, 1080), (1280, 720), (3840, 2160), (2560, 1440), (640, 480))
                   for f in (30, 60, 120, 25, 50, 29.97, 59.94)
                   for c in ("mjpeg", "yuyv422", "nv12", "uyvy422", "bgr24", "yuv420p")),
                  key=lambda m: m.priority)


def alternatives(modes, first):
    """Bounded automatic retry list, excluding HDR unless explicitly selected."""
    choices = [m for m in modes if m.codec != "p010" and m != first]
    result = []
    for codec in ("mjpeg", "yuyv422", "nv12"):
        candidate = next((m for m in choices if m.codec == codec and m.fps <= 60
                          and m.height <= 1080 and m.codec != first.codec), None)
        if candidate:
            result.append(candidate)
    for target in (1080, 720):
        candidate = next((m for m in choices if m.height == target and m.fps <= 30), None)
        if candidate and candidate not in result:
            result.append(candidate)
    return (result or choices)[:4]


def dshow_options(mode):
    result = {"video_size": f"{mode.width}x{mode.height}", "framerate": rate_string(mode.fps)}
    if mode.codec in ("mjpeg", "mjpeg_gpu"):
        result["vcodec"] = "mjpeg"
    else:
        result["pixel_format"] = "p010le" if mode.codec == "p010" else mode.codec
    return result
