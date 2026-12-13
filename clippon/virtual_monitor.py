"""KWin virtual monitor lifecycle, mode discovery, and output configuration."""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from clippon.config import VIRTUAL_MONITOR_PATH, ClipponError
from clippon.log import note, warn
from clippon.proc import kill, reap, terminate, wait_gone

VIRTUAL_MONITOR_NAME = "clippon"
VIRTUAL_MONITOR_DESC = "Clippon Virtual Desktop"
SYSTEM_DESKTOP_FILE = Path("/usr/share/applications/clippon-virtual-monitor.desktop")

_RES_RE = re.compile(
    r"^([0-9]+)[xX]([0-9]+)(?:@([0-9]+(?:\.[0-9]+)?)(?:[Hh][Zz])?)?$"
)
_READY_RE = re.compile(r"^READY\s+output=(\S+)\s+node=(\d+)\s*$")


@dataclass(frozen=True)
class DesktopMode:
    width: int
    height: int
    refresh_hz: float

    @property
    def refresh_mhz(self) -> int:
        return round(self.refresh_hz * 1000)

    def format_res(self) -> str:
        hz = normalize_hz(self.refresh_hz)
        if abs(hz - round(hz)) < 1e-6:
            rate = str(int(round(hz)))
        else:
            rate = f"{hz:.2f}".rstrip("0").rstrip(".")
        return f"{self.width}x{self.height}@{rate}Hz"


def normalize_hz(hz: float) -> float:
    """Snap near-integer rates like 143.99899 to 144.0, else round to 2 decimals."""
    nearest = round(hz)
    if abs(hz - nearest) < 0.05:
        return float(nearest)
    return round(hz, 2)


def parse_desktop_res(text: str) -> tuple[int, int, float | None]:
    """Parse AxB[@C[Hz]] for virtual desktop mode selection."""
    stripped = text.strip()
    if not stripped:
        raise ClipponError(
            "--res requires WxH or WxH@Hz, e.g. 1920x1080@120Hz",
            code=2,
        )
    match = _RES_RE.fullmatch(stripped)
    if match is None:
        raise ClipponError(
            f"--res: expected WxH or WxH@Hz, e.g. 1920x1080 or 2560x1440@120Hz (got {text!r})",
            code=2,
        )
    width = int(match.group(1))
    height = int(match.group(2))
    hz = float(match.group(3)) if match.group(3) is not None else None
    if width <= 0 or height <= 0 or (hz is not None and hz <= 0):
        raise ClipponError(
            f"--res: width, height and refresh rate must be positive (got {text!r})",
            code=2,
        )
    return width, height, hz


def kscreen_env(display: str, runtime_dir: Path) -> dict[str, str]:
    """Environment for kscreen-doctor targeting one Wayland socket."""
    env = os.environ.copy()
    env["WAYLAND_DISPLAY"] = display
    env["XDG_RUNTIME_DIR"] = str(runtime_dir)
    env["QT_QPA_PLATFORM"] = "wayland"
    env.pop("DISPLAY", None)
    return env


def kscreen_outputs(display: str, runtime_dir: Path) -> list[dict[str, object]]:
    """Query KWin outputs via `kscreen-doctor -j`."""
    if shutil.which("kscreen-doctor") is None:
        return []
    try:
        proc = subprocess.run(
            ["kscreen-doctor", "-j"],
            env=kscreen_env(display, runtime_dir),
            check=False,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    outputs = data.get("outputs") if isinstance(data, dict) else None
    if not isinstance(outputs, list):
        return []
    return [item for item in outputs if isinstance(item, dict)]


def _output_active_mode(output: dict[str, object]) -> DesktopMode | None:
    current_id = output.get("currentModeId")
    modes = output.get("modes")
    if isinstance(modes, list):
        for entry in modes:
            if not isinstance(entry, dict):
                continue
            if current_id is not None and str(entry.get("id")) != str(current_id):
                continue
            mode = _mode_from_entry(entry)
            if mode is not None:
                return mode
    size = output.get("size")
    if isinstance(size, dict):
        w = size.get("width")
        h = size.get("height")
        if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
            return DesktopMode(w, h, 60.0)
    return None


def _mode_from_entry(entry: dict[str, object]) -> DesktopMode | None:
    size = entry.get("size")
    rate = entry.get("refreshRate")
    if not isinstance(size, dict) or not isinstance(rate, (int, float)):
        return None
    w = size.get("width")
    h = size.get("height")
    if not isinstance(w, int) or not isinstance(h, int) or w <= 0 or h <= 0 or rate <= 0:
        return None
    return DesktopMode(w, h, normalize_hz(float(rate)))


def primary_output_mode(outputs: list[dict[str, object]]) -> DesktopMode | None:
    """Return the active mode of the primary physical output, ignoring Virtual-*."""
    candidates: list[tuple[int, dict[str, object]]] = []
    for idx, output in enumerate(outputs):
        if output.get("enabled") is not True or output.get("connected") is not True:
            continue
        name = str(output.get("name") or "")
        if name.startswith("Virtual-"):
            continue
        prio = output.get("priority")
        rank = prio if isinstance(prio, int) and prio > 0 else 10_000 + idx
        candidates.append((rank, output))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: (pair[0], str(pair[1].get("name") or "")))
    return _output_active_mode(candidates[0][1])


def resolve_desktop_mode(
    res_arg: str,
    display: str,
    runtime_dir: Path,
    outputs: list[dict[str, object]] | None = None,
) -> DesktopMode:
    """Resolve virtual output width, height, and refresh rate."""
    if res_arg:
        width, height, hz = parse_desktop_res(res_arg)
        if hz is not None:
            return DesktopMode(width, height, normalize_hz(hz))
        listed = kscreen_outputs(display, runtime_dir) if outputs is None else outputs
        primary = primary_output_mode(listed)
        return DesktopMode(width, height, primary.refresh_hz if primary is not None else 60.0)

    listed = kscreen_outputs(display, runtime_dir) if outputs is None else outputs
    primary = primary_output_mode(listed)
    if primary is None:
        raise ClipponError(
            "no active primary display found; specify --res WxH[@Hz]"
        )
    return primary


def find_virtual_monitor(preferred: Path = VIRTUAL_MONITOR_PATH) -> Path | None:
    """Locate the compiled clippon-virtual-monitor binary."""
    candidates = (
        preferred,
        Path.home() / ".local" / "libexec" / "clippon-virtual-monitor",
    )
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


def desktop_entry_text(binary: Path) -> str:
    """Desktop entry granting KWin zkde_screencast_unstable_v1 access."""
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Exec={binary}\n"
        "X-KDE-Wayland-Interfaces=zkde_screencast_unstable_v1\n"
        "Name=Clippon Virtual Monitor\n"
        "Comment=Clippon KWin virtual output helper\n"
        "NoDisplay=true\n"
    )


def _entry_matches(path: Path, binary: Path) -> bool:
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return (
        f"Exec={binary}" in text
        and "X-KDE-Wayland-Interfaces=zkde_screencast_unstable_v1" in text
    )


def ensure_kwin_permission(
    binary: Path,
    system_file: Path = SYSTEM_DESKTOP_FILE,
    user_dir: Path | None = None,
) -> Path | None:
    """Ensure KWin recognizes `binary` as allowed to bind zkde_screencast_unstable_v1."""
    if _entry_matches(system_file, binary):
        return system_file
    apps_dir = user_dir or (Path.home() / ".local" / "share" / "applications")
    user_file = apps_dir / "clippon-virtual-monitor.desktop"
    if _entry_matches(user_file, binary):
        return user_file
    apps_dir.mkdir(parents=True, exist_ok=True)
    user_file.write_text(desktop_entry_text(binary), encoding="utf-8")
    if shutil.which("kbuildsycoca6") is not None:
        try:
            subprocess.run(
                ["kbuildsycoca6"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10.0,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    return user_file


def parse_ready_line(line: str) -> tuple[str, int] | None:
    """Parse `READY output=<name> node=<id>` emitted by clippon-virtual-monitor."""
    match = _READY_RE.match(line.strip())
    if match is None:
        return None
    return match.group(1), int(match.group(2))


def _find_output(outputs: list[dict[str, object]], name: str) -> dict[str, object] | None:
    for item in outputs:
        if item.get("name") == name:
            return item
    return None


def _matching_mode_id(output: dict[str, object], target: DesktopMode) -> str | None:
    modes = output.get("modes")
    if not isinstance(modes, list):
        return None
    for entry in modes:
        if not isinstance(entry, dict):
            continue
        parsed = _mode_from_entry(entry)
        if parsed is None:
            continue
        if (
            parsed.width == target.width
            and parsed.height == target.height
            and abs(parsed.refresh_hz - target.refresh_hz) <= 0.5
        ):
            mode_id = entry.get("id")
            if mode_id is not None:
                return str(mode_id)
    return None


def _run_kscreen(args: list[str], display: str, runtime_dir: Path) -> bool:
    if shutil.which("kscreen-doctor") is None:
        return False
    try:
        proc = subprocess.run(
            ["kscreen-doctor", *args],
            env=kscreen_env(display, runtime_dir),
            check=False,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def configure_virtual_output_mode(
    output_name: str,
    mode: DesktopMode,
    display: str,
    runtime_dir: Path,
) -> DesktopMode:
    """Ensure the newly created virtual output uses `mode`, touching only `output_name`."""
    if shutil.which("kscreen-doctor") is None:
        warn("vmon", "kscreen-doctor is missing; keeping default virtual output mode")
        return mode

    target: dict[str, object] | None = None
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        target = _find_output(kscreen_outputs(display, runtime_dir), output_name)
        if target is not None:
            break
        time.sleep(0.1)

    if target is None:
        warn("vmon", "output %s did not appear in kscreen-doctor", output_name)
        return mode

    active = _output_active_mode(target)
    if (
        active is not None
        and active.width == mode.width
        and active.height == mode.height
        and abs(active.refresh_hz - mode.refresh_hz) <= 0.5
    ):
        return active

    mode_id = _matching_mode_id(target, mode)
    if mode_id is not None:
        _run_kscreen([f"output.{output_name}.mode.{mode_id}"], display, runtime_dir)
    else:
        added = False
        for blanking in ("reduced", "full"):
            spec = (
                f"output.{output_name}.addCustomMode."
                f"{mode.width}.{mode.height}.{mode.refresh_mhz}.{blanking}"
            )
            if _run_kscreen([spec], display, runtime_dir):
                added = True
                break
        if added:
            poll_deadline = time.monotonic() + 2.0
            while time.monotonic() < poll_deadline:
                refreshed = _find_output(kscreen_outputs(display, runtime_dir), output_name)
                if refreshed is not None:
                    mode_id = _matching_mode_id(refreshed, mode)
                    if mode_id is not None:
                        _run_kscreen(
                            [f"output.{output_name}.mode.{mode_id}"],
                            display,
                            runtime_dir,
                        )
                        break
                time.sleep(0.1)

    final_output = _find_output(kscreen_outputs(display, runtime_dir), output_name)
    final_mode = _output_active_mode(final_output) if final_output is not None else None
    if final_mode is None:
        return mode
    if (
        final_mode.width != mode.width
        or final_mode.height != mode.height
        or abs(final_mode.refresh_hz - mode.refresh_hz) > 0.5
    ):
        warn(
            "vmon",
            "virtual output %s is at %s instead of requested %s",
            output_name,
            final_mode.format_res(),
            mode.format_res(),
        )
    return final_mode


class VirtualMonitor:
    """Managed subprocess for `clippon-virtual-monitor`."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen[bytes] | None = None
        self.output_name: str = ""
        self.node_id: int = 0

    @property
    def pid(self) -> int:
        assert self.proc is not None
        return self.proc.pid

    def poll(self) -> int | None:
        if self.proc is None:
            return None
        return self.proc.poll()

    def start(
        self,
        binary: Path,
        display: str,
        runtime_dir: Path,
        mode: DesktopMode,
        log_file: BinaryIO | None = None,
        instance: str = "desktop",
        timeout: float = 10.0,
    ) -> str:
        env = os.environ.copy()
        env["WAYLAND_DISPLAY"] = display
        env["XDG_RUNTIME_DIR"] = str(runtime_dir)
        env["CLIPPON_VMON_INSTANCE"] = instance
        env.pop("DISPLAY", None)

        argv = [
            str(binary),
            "--width",
            str(mode.width),
            "--height",
            str(mode.height),
            "--scale",
            "1.0",
            "--name",
            VIRTUAL_MONITOR_NAME,
            "--description",
            VIRTUAL_MONITOR_DESC,
        ]
        note("vmon", "starting %s (%s) on %s", binary.name, mode.format_res(), display)
        self.proc = subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=log_file if log_file is not None else subprocess.DEVNULL,
        )
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        buf = b""
        deadline = time.monotonic() + timeout

        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ClipponError(
                        "timed out waiting for clippon-virtual-monitor to create output"
                    )
                ready, _, _ = select.select([fd], [], [], min(remaining, 0.2))
                if ready:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        code = self.proc.poll()
                        raise ClipponError(
                            f"clippon-virtual-monitor exited before creating output (status {code})"
                        )
                    if log_file is not None:
                        log_file.write(chunk)
                    buf += chunk
                    while b"\n" in buf:
                        raw_line, buf = buf.split(b"\n", 1)
                        parsed = parse_ready_line(raw_line.decode("utf-8", "replace"))
                        if parsed is not None:
                            self.output_name, self.node_id = parsed
                            return self.output_name
                elif self.proc.poll() is not None:
                    code = self.proc.poll()
                    raise ClipponError(
                        f"clippon-virtual-monitor exited before creating output (status {code})"
                    )
        except Exception:
            self.stop()
            raise
        finally:
            if self.proc is not None and self.proc.stdout is not None:
                try:
                    self.proc.stdout.close()
                except OSError:
                    pass

    def stop(self) -> None:
        if self.proc is None:
            return
        if self.proc.stdout is not None:
            try:
                self.proc.stdout.close()
            except OSError:
                pass
        if self.proc.poll() is None:
            terminate(self.proc.pid)
            if not wait_gone(self.proc.pid, 3.0):
                kill(self.proc.pid)
        reap(self.proc, 1.0)
        self.proc = None
