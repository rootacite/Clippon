#!/usr/bin/env python3
"""How many realtime encodes this GPU can hold at one resolution and frame rate.

Each stream is an ffmpeg process. A short synthetic clip (testsrc2) is looped
and paced at the target rate, then encoded with the chosen hardware encoder
and thrown away. A count passes when every stream, after a warmup, delivers
at least ``fps * (1 - tolerance)`` frames per wall-clock second and ffmpeg
reports no dropped frames. Below that, a live capture at this rate would
have to drop frames or fall behind.

Latency is the wall-clock delay from the moment ffmpeg takes a frame in to
the moment the encoded packet is ready (ffmpeg ``-debug_ts`` total). It
includes the encoder's in-flight queue, so it grows with ``--async-depth``
by about one frame period per extra frame in flight. It is reported for the
load that still holds the target rate. ``--max-latency-ms`` turns a latency
ceiling into another pass condition.

The clip is synthetic. The number is encode capacity, not the cost of
rendering a game.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

FAMILIES = ("vaapi", "vulkan", "amf", "nvenc", "qsv", "software")
CODECS = ("h264", "hevc", "av1")
UPLOAD_FAMILIES = frozenset({"vaapi", "vulkan", "qsv"})
LATENCY_RE = re.compile(r"latency\(total:([0-9.]+)(us|ms|s)")


class BenchError(Exception):
    """The benchmark cannot run with this configuration."""


@dataclass
class Config:
    family: str
    codec: str
    ffmpeg_encoder: str
    width: int
    height: int
    fps: float
    bitrate: int
    bufsize: int
    rc: str
    qp: int
    bf: int
    gop: int
    async_depth: int
    bit_depth: int
    pix_fmt: str
    device: str
    gpu: int
    duration: float
    warmup: float
    tolerance: float
    max_latency_ms: float | None
    streams: int | None
    max_streams: int
    user_args: list[str]
    source_seconds: float
    verbose: bool
    json_path: Path | None

    @property
    def target_fps(self) -> float:
        return self.fps * (1.0 - self.tolerance)


@dataclass
class Stream:
    index: int
    proc: subprocess.Popen[bytes]
    started: threading.Event = field(default_factory=threading.Event)
    samples: list[tuple[float, int, int]] = field(default_factory=list)
    latencies: list[tuple[float, float]] = field(default_factory=list)
    stderr_tail: list[str] = field(default_factory=list)
    stdout_thread: threading.Thread | None = None
    stderr_thread: threading.Thread | None = None


@dataclass
class StreamStats:
    fps: float
    drops: int
    latency_p50_ms: float | None
    latency_p95_ms: float | None
    error: str | None


@dataclass
class Trial:
    streams: int
    ok: bool
    stats: list[StreamStats]
    reason: str
    config_error: bool = False


def parse_bitrate(text: str) -> int:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([kKmMgG])?", text.strip())
    if match is None:
        raise argparse.ArgumentTypeError(f"not a bitrate: {text}")
    value = float(match.group(1))
    unit = match.group(2)
    scale = {None: 1, "k": 1_000, "K": 1_000, "m": 1_000_000, "M": 1_000_000, "g": 1_000_000_000, "G": 1_000_000_000}
    bits = int(value * scale[unit])
    if bits <= 0:
        raise argparse.ArgumentTypeError("bitrate must be positive")
    return bits


def parse_resolution(text: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+)x(\d+)", text.strip())
    if match is None:
        raise argparse.ArgumentTypeError("resolution must look like 1920x1080")
    width, height = int(match.group(1)), int(match.group(2))
    if width < 16 or height < 16 or width % 2 or height % 2:
        raise argparse.ArgumentTypeError("resolution must be even and at least 16 pixels on each side")
    return width, height


def positive_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(text) from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return value


def non_negative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(text) from exc
    if value < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Measure how many realtime encodes the current GPU can sustain.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python benchmark.py --encoder vaapi --codec hevc --res 1920x1080 --fps 120\n"
            "  python benchmark.py --encoder vulkan --codec av1 --res 2560x1440 --fps 60 --bitrate 40M --streams 4\n"
            "  python benchmark.py --encoder software --codec h264 --res 1280x720 --fps 60 --max-streams 4\n"
            "\n"
            "Extra encoder flags go through --opt key=value and override the ones this script sets."
        ),
    )
    parser.add_argument("--encoder", default="vaapi", help="vaapi, vulkan, amf, nvenc, qsv, software (soft), or an ffmpeg encoder name such as hevc_vaapi")
    parser.add_argument("--codec", choices=CODECS, default="hevc")
    parser.add_argument("--res", type=parse_resolution, default=(1920, 1080), help="WxH")
    parser.add_argument("--fps", type=positive_float, default=120)
    parser.add_argument("--bitrate", type=parse_bitrate, default=parse_bitrate("20M"), help="target bitrate, for example 20M or 8000k")
    parser.add_argument("--bufsize", type=parse_bitrate, default=None, help="rate-control buffer; defaults to one second of --bitrate")
    parser.add_argument("--rc", choices=("cbr", "vbr", "cqp"), default="cbr")
    parser.add_argument("--qp", type=int, default=28, help="quantizer used when --rc cqp")
    parser.add_argument("--bf", type=non_negative_int, default=0, help="B-frames. 0 keeps the stream low latency")
    parser.add_argument("--gop", type=int, default=None, help="keyframe interval in frames; defaults to one second")
    parser.add_argument("--async-depth", type=int, default=2, help="encoder frames in flight. Each extra frame adds about one frame of latency")
    parser.add_argument("--bit-depth", type=int, choices=(8, 10), default=8)
    parser.add_argument("--device", default="/dev/dri/renderD128", help="DRM render node for VAAPI, Vulkan and QSV")
    parser.add_argument("--gpu", type=int, default=0, help="GPU index for Vulkan, NVENC and QSV")
    parser.add_argument("--duration", type=positive_float, default=8, help="seconds measured, after warmup")
    parser.add_argument("--warmup", type=positive_float, default=2, help="seconds ignored at the start of each trial")
    parser.add_argument("--tolerance", type=float, default=0.02, help="fraction a stream may fall short of --fps and still pass")
    parser.add_argument("--max-latency-ms", type=positive_float, default=None, help="also fail a trial whose worst p95 latency exceeds this")
    parser.add_argument("--streams", type=int, default=None, help="measure this many streams instead of searching")
    parser.add_argument("--max-streams", type=int, default=16, help="stop the search here")
    parser.add_argument("--source-seconds", type=positive_float, default=1.0, help="length of the looped synthetic clip")
    parser.add_argument("--opt", action="append", default=[], metavar="KEY=VALUE", help="extra ffmpeg encoder option, repeatable")
    parser.add_argument("--json", type=Path, default=None, help="write the trials and the summary to this file")
    parser.add_argument("--verbose", action="store_true")
    return parser


def resolve_encoder(name: str, codec: str) -> tuple[str, str]:
    """Return (family, ffmpeg encoder name)."""
    aliases = {"soft": "software", "libx264": "software", "libx265": "software"}
    raw = aliases.get(name, name)
    if raw in FAMILIES:
        table = {
            ("software", "h264"): "libx264",
            ("software", "hevc"): "libx265",
            ("software", "av1"): "libsvtav1",
        }
        return raw, table.get((raw, codec), f"{codec}_{raw}")
    if raw.startswith("lib") or "_" in raw:
        for family in FAMILIES:
            if family != "software" and raw.endswith("_" + family):
                return family, raw
        if raw.startswith("lib"):
            return "software", raw
    raise BenchError(f"unknown encoder {name!r}; use one of {', '.join(FAMILIES)} or an ffmpeg name like hevc_vaapi")


def pixel_format(family: str, bit_depth: int) -> str:
    if bit_depth == 10:
        return "p010le" if family != "software" else "yuv420p10le"
    if family == "software":
        return "yuv420p"
    return "nv12"


def user_options(pairs: list[str]) -> list[str]:
    args: list[str] = []
    for item in pairs:
        if "=" not in item:
            raise BenchError(f"--opt must look like key=value, got {item!r}")
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise BenchError(f"--opt must look like key=value, got {item!r}")
        flag = key if key.startswith("-") else f"-{key}"
        args.extend([flag, value])
    return args


def config_from_args(args: argparse.Namespace) -> Config:
    if args.streams is not None and args.streams < 1:
        raise BenchError("--streams must be at least 1")
    if args.max_streams < 1:
        raise BenchError("--max-streams must be at least 1")
    if not 0 <= args.tolerance < 1:
        raise BenchError("--tolerance must be in [0, 1)")
    if args.async_depth < 1:
        raise BenchError("--async-depth must be at least 1")
    if args.qp < 0:
        raise BenchError("--qp must be >= 0")
    family, encoder = resolve_encoder(args.encoder, args.codec)
    if args.bit_depth == 10 and args.codec == "h264" and family in {"vaapi", "software", "amf", "qsv"}:
        raise BenchError(f"{family} H.264 in this benchmark is 8-bit; use --codec hevc or av1 for 10-bit")
    width, height = args.res
    gop = args.gop if args.gop is not None else max(1, round(args.fps))
    if gop < 1:
        raise BenchError("--gop must be at least 1")
    bitrate = args.bitrate
    return Config(
        family=family,
        codec=args.codec,
        ffmpeg_encoder=encoder,
        width=width,
        height=height,
        fps=args.fps,
        bitrate=bitrate,
        bufsize=args.bufsize if args.bufsize is not None else bitrate,
        rc=args.rc,
        qp=args.qp,
        bf=args.bf,
        gop=gop,
        async_depth=args.async_depth,
        bit_depth=args.bit_depth,
        pix_fmt=pixel_format(family, args.bit_depth),
        device=args.device,
        gpu=args.gpu,
        duration=args.duration,
        warmup=args.warmup,
        tolerance=args.tolerance,
        max_latency_ms=args.max_latency_ms,
        streams=args.streams,
        max_streams=args.max_streams,
        user_args=user_options(args.opt),
        source_seconds=args.source_seconds,
        verbose=args.verbose,
        json_path=args.json,
    )


def rate_args(cfg: Config) -> list[str]:
    bitrate = str(cfg.bitrate)
    bufsize = str(cfg.bufsize)
    if cfg.family == "vaapi":
        if cfg.rc == "cqp":
            return ["-rc_mode", "CQP", "-qp", str(cfg.qp)]
        mode = "CBR" if cfg.rc == "cbr" else "VBR"
        args = ["-rc_mode", mode, "-b:v", bitrate, "-maxrate", bitrate]
        if cfg.rc == "cbr":
            args += ["-bufsize", bufsize]
        return args
    if cfg.family == "vulkan":
        if cfg.rc == "cqp":
            return ["-rc_mode", "cqp", "-qp", str(cfg.qp)]
        mode = "cbr" if cfg.rc == "cbr" else "vbr"
        args = ["-rc_mode", mode, "-b:v", bitrate]
        if cfg.rc == "cbr":
            args += ["-maxrate", bitrate, "-bufsize", bufsize]
        return args
    if cfg.family == "nvenc":
        if cfg.rc == "cqp":
            return ["-rc", "constqp", "-qp", str(cfg.qp)]
        return ["-rc", cfg.rc, "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize]
    if cfg.family == "amf":
        if cfg.rc == "cqp":
            return ["-rc", "cqp", "-qp_i", str(cfg.qp), "-qp_p", str(cfg.qp)]
        mode = "cbr" if cfg.rc == "cbr" else "vbr_latency"
        return ["-rc", mode, "-b:v", bitrate]
    if cfg.family == "qsv":
        if cfg.rc == "cqp":
            return ["-global_quality", str(cfg.qp)]
        args = ["-b:v", bitrate]
        if cfg.rc == "cbr":
            args += ["-maxrate", bitrate, "-bufsize", bufsize]
        return args
    if cfg.rc == "cqp":
        return ["-qp", str(cfg.qp)]
    return ["-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize]


def family_args(cfg: Config) -> list[str]:
    """Low-latency defaults for a live stream. Later --opt values override these."""
    if cfg.family == "nvenc":
        args = ["-preset", "p1", "-tune", "ull", "-zerolatency", "1", "-delay", "0", "-gpu", str(cfg.gpu)]
        if cfg.bit_depth == 10 and cfg.codec == "hevc":
            args += ["-profile", "main10"]
        return args
    if cfg.family == "amf":
        return ["-usage", "ultralowlatency", "-quality", "speed", "-async_depth", str(cfg.async_depth)]
    if cfg.family == "vulkan":
        args = ["-tune", "ull", "-usage", "stream", "-content", "rendered", "-async_depth", str(cfg.async_depth)]
        if cfg.bit_depth == 10 and cfg.codec == "hevc":
            args += ["-profile", "main10"]
        return args
    if cfg.family == "vaapi":
        args = ["-async_depth", str(cfg.async_depth)]
        if cfg.bit_depth == 10 and cfg.codec == "hevc":
            args += ["-profile", "main10"]
        return args
    if cfg.family == "qsv":
        return ["-preset", "veryfast", "-scenario", "gamestreaming", "-look_ahead", "0", "-async_depth", str(cfg.async_depth)]
    if cfg.ffmpeg_encoder == "libx264":
        return ["-preset", "ultrafast", "-tune", "zerolatency"]
    if cfg.ffmpeg_encoder == "libx265":
        return ["-preset", "ultrafast", "-tune", "zerolatency"]
    if cfg.ffmpeg_encoder == "libsvtav1":
        return ["-preset", "12"]
    return []


def ffmpeg_command(cfg: Config, clip: Path) -> list[str]:
    rate = f"{cfg.fps:.6g}"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "info", "-nostats", "-debug_ts",
        "-readrate", "1", "-readrate_initial_burst", "0.001",
        "-stream_loop", "-1",
        "-f", "rawvideo",
        "-pixel_format", cfg.pix_fmt,
        "-video_size", f"{cfg.width}x{cfg.height}",
        "-framerate", rate,
        "-i", str(clip),
    ]
    if cfg.family == "vaapi":
        cmd += ["-init_hw_device", f"vaapi=enc:{cfg.device}", "-filter_hw_device", "enc"]
    elif cfg.family == "vulkan":
        cmd += ["-init_hw_device", f"vulkan=enc:{cfg.gpu}", "-filter_hw_device", "enc"]
    elif cfg.family == "qsv":
        cmd += ["-init_hw_device", f"qsv=enc:{cfg.device}", "-filter_hw_device", "enc"]
    if cfg.family in UPLOAD_FAMILIES:
        cmd += ["-vf", f"format={cfg.pix_fmt},hwupload"]
    cmd += ["-c:v", cfg.ffmpeg_encoder]
    if cfg.family not in UPLOAD_FAMILIES:
        cmd += ["-pix_fmt", cfg.pix_fmt]
    cmd += rate_args(cfg)
    cmd += ["-bf", str(cfg.bf), "-g", str(cfg.gop)]
    cmd += family_args(cfg)
    cmd += cfg.user_args
    cmd += ["-fps_mode", "passthrough", "-progress", "pipe:1", "-stats_period", "0.25", "-f", "null", "-"]
    return cmd


def require_ffmpeg() -> None:
    if shutil.which("ffmpeg") is None:
        raise BenchError("ffmpeg is not on PATH")


def gpu_name(device: str) -> str:
    if shutil.which("vainfo"):
        try:
            done = subprocess.run(
                ["vainfo", "--display", "drm", "--device", device],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            done = None
        if done is not None:
            for line in (done.stdout + done.stderr).splitlines():
                match = re.search(r"\bfor (.+?) \(", line)
                if match:
                    return match.group(1).strip()
    if shutil.which("lspci"):
        try:
            done = subprocess.run(["lspci", "-nn"], capture_output=True, text=True, timeout=8, check=False)
        except (OSError, subprocess.TimeoutExpired):
            done = None
        if done is not None:
            for line in done.stdout.splitlines():
                if re.search(r"VGA|3D|Display", line):
                    return line.split(": ", 1)[-1].strip()
    return device


def prepare_clip(cfg: Config, directory: Path) -> Path:
    # 8-bit 4:2:0 is 1.5 bytes per pixel. 10-bit p010 / yuv420p10 is 3 bytes per pixel.
    if cfg.bit_depth == 8:
        frame_size = cfg.width * cfg.height * 3 // 2
    else:
        frame_size = cfg.width * cfg.height * 3
    seconds = cfg.source_seconds
    limit = 512 * 1024 * 1024
    frames = max(2, round(cfg.fps * seconds))
    if frame_size * frames > limit:
        frames = max(2, limit // frame_size)
        seconds = frames / cfg.fps
        print(f"source clip shortened to {frames} frames ({seconds:.2f}s) to stay under 512 MiB", flush=True)
    path = directory / "source.raw"
    print(
        f"preparing {frames}-frame {cfg.pix_fmt} clip at {cfg.width}x{cfg.height}",
        flush=True,
    )
    done = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi",
            "-i", f"testsrc2=size={cfg.width}x{cfg.height}:rate={cfg.fps:.6g}:duration={frames / cfg.fps:.6g},format={cfg.pix_fmt}",
            "-f", "rawvideo", str(path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if done.returncode != 0 or not path.exists():
        detail = (done.stderr or "").strip().splitlines()
        tail = detail[-1] if detail else "ffmpeg failed"
        raise BenchError(f"could not build the source clip: {tail}")
    size = path.stat().st_size
    if size != frame_size * frames and size % frame_size == 0:
        frames = size // frame_size
    if size < frame_size * 2 or size % frame_size != 0:
        raise BenchError(f"source clip is {size} bytes, not a whole number of {frame_size}-byte frames")
    return path


def to_ms(value: float, unit: str) -> float:
    if unit == "us":
        return value / 1000.0
    if unit == "s":
        return value * 1000.0
    return value


def read_progress(stream: Stream) -> None:
    assert stream.proc.stdout is not None
    block: dict[str, str] = {}
    for raw in stream.proc.stdout:
        line = raw.decode("utf-8", "replace").strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        block[key] = value
        if key != "progress":
            continue
        try:
            frames = int(block.get("frame", "0"))
        except ValueError:
            frames = 0
        try:
            drops = int(block.get("drop_frames", "0"))
        except ValueError:
            drops = 0
        stream.samples.append((time.monotonic(), frames, drops))
        if frames > 0:
            stream.started.set()
        block = {}


def read_stderr(stream: Stream) -> None:
    assert stream.proc.stderr is not None
    for raw in stream.proc.stderr:
        line = raw.decode("utf-8", "replace").rstrip()
        stream.stderr_tail.append(line)
        if len(stream.stderr_tail) > 40:
            del stream.stderr_tail[: len(stream.stderr_tail) - 40]
        match = LATENCY_RE.search(line)
        if match:
            stream.latencies.append((time.monotonic(), to_ms(float(match.group(1)), match.group(2))))


def start_stream(cfg: Config, clip: Path, index: int) -> Stream:
    cmd = ffmpeg_command(cfg, clip)
    if cfg.verbose and index == 0:
        print(" ".join(cmd), flush=True)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    stream = Stream(index=index, proc=proc)
    stream.stdout_thread = threading.Thread(target=read_progress, args=(stream,), daemon=True)
    stream.stderr_thread = threading.Thread(target=read_stderr, args=(stream,), daemon=True)
    stream.stdout_thread.start()
    stream.stderr_thread.start()
    return stream


def stop_stream(stream: Stream) -> None:
    proc = stream.proc
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGINT)
        except ProcessLookupError:
            pass
        else:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=2)
    if stream.stdout_thread is not None:
        stream.stdout_thread.join(timeout=2)
    if stream.stderr_thread is not None:
        stream.stderr_thread.join(timeout=2)


def rate_over(samples: list[tuple[float, int, int]], t0: float, t1: float) -> tuple[float, int]:
    before = [sample for sample in samples if sample[0] <= t0]
    inside = [sample for sample in samples if t0 < sample[0] <= t1]
    if not inside:
        return 0.0, 0
    left = before[-1] if before else inside[0]
    right = inside[-1]
    span = right[0] - left[0]
    if span <= 0:
        return 0.0, 0
    return (right[1] - left[1]) / span, max(0, right[2] - left[2])


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _stderr_lines(stream: Stream) -> list[str]:
    return [
        line
        for line in stream.stderr_tail
        if line and not line.startswith("bench:") and "latency(total:" not in line and not line.startswith("frame=")
    ]


def stream_error(stream: Stream) -> str | None:
    if stream.started.is_set():
        return None
    lines = _stderr_lines(stream)
    hints = ("error", "failed", "cannot", "unable", "invalid", "no capable", "not found")
    errors = [line for line in lines if any(hint in line.lower() for hint in hints)]
    noise = ("task finished", "terminating thread", "nothing was written", "conversion failed", "error sending", "error while opening")
    specific = [line for line in errors if not any(item in line.lower() for item in noise)]
    chosen = specific or errors or lines
    if chosen:
        return chosen[0]
    return f"ffmpeg exited {stream.proc.returncode} before producing a frame"


def run_trial(cfg: Config, clip: Path, count: int) -> Trial:
    print(f"\n{count} stream{'s' if count != 1 else ''}: {cfg.warmup:.0f}s warmup + {cfg.duration:.0f}s measure", flush=True)
    streams = [start_stream(cfg, clip, index) for index in range(count)]
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if all(stream.started.is_set() or stream.proc.poll() is not None for stream in streams):
                break
            time.sleep(0.05)
        if not any(stream.started.is_set() for stream in streams):
            for stream in streams:
                stop_stream(stream)
            detail = next((stream_error(stream) for stream in streams if stream_error(stream)), "encoder failed to start")
            return Trial(count, False, [], detail, config_error=True)

        time.sleep(cfg.warmup)
        t0 = time.monotonic()
        time.sleep(cfg.duration)
        t1 = time.monotonic()
    finally:
        for stream in streams:
            stop_stream(stream)

    stats: list[StreamStats] = []
    for stream in streams:
        error = stream_error(stream)
        fps, drops = rate_over(stream.samples, t0, t1)
        window = [latency for wall, latency in stream.latencies if t0 <= wall <= t1]
        stats.append(
            StreamStats(
                fps=fps,
                drops=drops,
                latency_p50_ms=percentile(window, 0.50),
                latency_p95_ms=percentile(window, 0.95),
                error=error,
            )
        )
    ok, reason = judge(cfg, stats)
    return Trial(count, ok, stats, reason, config_error=False)


def judge(cfg: Config, stats: list[StreamStats]) -> tuple[bool, str]:
    if not stats:
        return False, "no streams"
    problems: list[str] = []
    for index, item in enumerate(stats):
        if item.error:
            problems.append(f"stream {index} did not start: {item.error}")
            continue
        if item.fps > cfg.fps * 1.2:
            problems.append(
                f"stream {index} ran at {item.fps:.1f} fps, above the realtime pace; the input was not held at {cfg.fps:.6g}"
            )
        elif item.fps < cfg.target_fps:
            problems.append(f"stream {index} ran at {item.fps:.1f} fps, below {cfg.target_fps:.1f}")
        if item.drops:
            problems.append(f"stream {index} dropped {item.drops} frames")
        if cfg.max_latency_ms is not None and item.latency_p95_ms is not None and item.latency_p95_ms > cfg.max_latency_ms:
            problems.append(f"stream {index} p95 latency {item.latency_p95_ms:.1f} ms exceeds {cfg.max_latency_ms:.1f} ms")
    if problems:
        return False, "; ".join(problems)
    return True, "every stream held the target rate"


def bitrate_text(bits: int) -> str:
    if bits % 1_000_000 == 0:
        return f"{bits // 1_000_000}M"
    if bits % 1_000 == 0:
        return f"{bits // 1_000}k"
    return str(bits)


def describe(cfg: Config, name: str) -> None:
    print(
        f"gpu: {name}\n"
        f"encoder: {cfg.ffmpeg_encoder}  {cfg.width}x{cfg.height} @ {cfg.fps:.6g} fps  "
        f"{cfg.rc} {bitrate_text(cfg.bitrate)}b/s  bf={cfg.bf} gop={cfg.gop}"
        + (f" async_depth={cfg.async_depth}" if cfg.family in {"vaapi", "vulkan", "qsv", "amf"} else "")
        + f"  {cfg.bit_depth}-bit {cfg.pix_fmt}\n"
        f"pass: each stream stays at or above {cfg.target_fps:.2f} fps "
        f"({cfg.tolerance:.0%} below {cfg.fps:.6g}) with no dropped frames"
        + (f", and p95 latency stays at or below {cfg.max_latency_ms:.1f} ms" if cfg.max_latency_ms is not None else ""),
        flush=True,
    )


def fmt_ms(value: float | None) -> str:
    if value is None:
        return "  n/a"
    return f"{value:5.1f}"


def print_trial(trial: Trial) -> None:
    if trial.config_error:
        print(f"  encoder failed to start: {trial.reason}", flush=True)
        return
    if not trial.stats:
        print(f"  {trial.reason}", flush=True)
        return
    fps = min(item.fps for item in trial.stats)
    drops = sum(item.drops for item in trial.stats)
    p50 = [item.latency_p50_ms for item in trial.stats if item.latency_p50_ms is not None]
    p95 = [item.latency_p95_ms for item in trial.stats if item.latency_p95_ms is not None]
    worst_p50 = max(p50) if p50 else None
    worst_p95 = max(p95) if p95 else None
    label = "pass" if trial.ok else "fail"
    print(
        f"  {label}  worst {fps:6.1f} fps   latency p50 {fmt_ms(worst_p50)} ms  p95 {fmt_ms(worst_p95)} ms   drops {drops}",
        flush=True,
    )
    if not trial.ok:
        print(f"  {trial.reason}", flush=True)


def trial_record(trial: Trial) -> dict[str, object]:
    return {
        "streams": trial.streams,
        "ok": trial.ok,
        "reason": trial.reason,
        "config_error": trial.config_error,
        "streams_detail": [
            {
                "fps": round(item.fps, 3),
                "drops": item.drops,
                "latency_p50_ms": None if item.latency_p50_ms is None else round(item.latency_p50_ms, 3),
                "latency_p95_ms": None if item.latency_p95_ms is None else round(item.latency_p95_ms, 3),
                "error": item.error,
            }
            for item in trial.stats
        ],
    }


def search(cfg: Config, clip: Path) -> tuple[int, list[Trial]]:
    trials: list[Trial] = []
    if cfg.streams is not None:
        trial = run_trial(cfg, clip, cfg.streams)
        print_trial(trial)
        trials.append(trial)
        if trial.config_error:
            raise BenchError(trial.reason)
        return (cfg.streams if trial.ok else 0), trials

    best = 0
    failed_at: int | None = None
    count = 1
    seen: set[int] = set()
    while count <= cfg.max_streams and count not in seen:
        seen.add(count)
        trial = run_trial(cfg, clip, count)
        print_trial(trial)
        trials.append(trial)
        if trial.config_error:
            if best == 0:
                raise BenchError(trial.reason)
            failed_at = count
            break
        if trial.ok:
            best = count
            doubled = count * 2
            if doubled <= cfg.max_streams:
                count = doubled
                continue
            if count < cfg.max_streams:
                count = cfg.max_streams
                continue
            break
        failed_at = count
        break

    if failed_at is not None and best + 1 <= failed_at - 1:
        low = best + 1
        high = failed_at - 1
        while low <= high:
            mid = (low + high) // 2
            if mid in seen:
                break
            seen.add(mid)
            trial = run_trial(cfg, clip, mid)
            print_trial(trial)
            trials.append(trial)
            if trial.ok:
                best = mid
                low = mid + 1
            else:
                high = mid - 1
    return best, trials


def summary_record(cfg: Config, name: str, maximum: int, trials: list[Trial]) -> dict[str, object]:
    passed = [trial for trial in trials if trial.ok]
    best = max(passed, key=lambda trial: trial.streams) if passed else None
    return {
        "gpu": name,
        "encoder": cfg.ffmpeg_encoder,
        "family": cfg.family,
        "codec": cfg.codec,
        "width": cfg.width,
        "height": cfg.height,
        "fps": cfg.fps,
        "bitrate": cfg.bitrate,
        "bufsize": cfg.bufsize,
        "rc": cfg.rc,
        "bf": cfg.bf,
        "gop": cfg.gop,
        "async_depth": cfg.async_depth,
        "bit_depth": cfg.bit_depth,
        "pix_fmt": cfg.pix_fmt,
        "device": cfg.device,
        "duration": cfg.duration,
        "warmup": cfg.warmup,
        "tolerance": cfg.tolerance,
        "max_latency_ms": cfg.max_latency_ms,
        "max_realtime_streams": maximum,
        "best": None if best is None else trial_record(best),
        "trials": [trial_record(trial) for trial in trials],
    }


def print_summary(maximum: int, trials: list[Trial], cfg: Config) -> None:
    print(flush=True)
    if cfg.streams is not None:
        state = "pass" if maximum else "fail"
        noun = "stream" if cfg.streams == 1 else "streams"
        print(f"{cfg.streams} {noun}: {state}", flush=True)
    else:
        capped = maximum == cfg.max_streams
        print(
            f"max realtime streams: {maximum}"
            + (f" (search stopped at --max-streams {cfg.max_streams})" if capped else ""),
            flush=True,
        )
    passed = [trial for trial in trials if trial.ok and trial.streams == maximum]
    if not passed:
        return
    best = passed[-1]
    fps = min(item.fps for item in best.stats)
    p50 = [item.latency_p50_ms for item in best.stats if item.latency_p50_ms is not None]
    p95 = [item.latency_p95_ms for item in best.stats if item.latency_p95_ms is not None]
    latency = ""
    if p50 and p95:
        latency = f", latency p50 {max(p50):.1f} ms, p95 {max(p95):.1f} ms"
    print(f"at that load the slowest stream encoded at {fps:.1f} fps{latency}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        cfg = config_from_args(args)
        require_ffmpeg()
    except BenchError as exc:
        print(f"benchmark: {exc}", file=sys.stderr)
        return 2

    name = gpu_name(cfg.device)
    describe(cfg, name)
    directory = tempfile.TemporaryDirectory(prefix="clippon-bench-")
    try:
        try:
            clip = prepare_clip(cfg, Path(directory.name))
            maximum, trials = search(cfg, clip)
        except BenchError as exc:
            print(f"benchmark: {exc}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            print("\ninterrupted", file=sys.stderr)
            return 130
        print_summary(maximum, trials, cfg)
        if cfg.json_path is not None:
            payload = summary_record(cfg, name, maximum, trials)
            cfg.json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            print(f"wrote {cfg.json_path}", flush=True)
    finally:
        directory.cleanup()
    if cfg.streams is not None:
        return 0 if maximum else 1
    return 0 if maximum else 1


if __name__ == "__main__":
    sys.exit(main())
