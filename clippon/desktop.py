"""Stream a dedicated virtual monitor on the host KWin session.

`clipponctl desktop on` asks clippond for one instance named desktop. It
auto-detects the host KWin Wayland socket (or uses an explicitly named one),
creates an isolated virtual output via `zkde_screencast_unstable_v1` (without
starting a VNC server or altering the physical primary monitor), and launches
Sunshine targeting only that virtual output (`capture = kwin`, `output_name =
<virtual_output>`). Virtual input is tagged @host so udev puts it on seat0, and
audio connects to the session's PipeWire. `desktop off` stops Sunshine first and
then removes the virtual monitor.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

from clippon.artwork import parse_sockets, socket_table
from clippon.config import ClipponError, display_ok
from clippon.instance import DEFAULT_RC, sunshine_encoder, sunshine_rc
from clippon.virtual_monitor import parse_desktop_res

SEAT_TAG_INSTALL = Path("/usr/local/libexec/clippon-seat-tag")
# The installed rule still forcing this sends the desktop pointer at cage's
# headless output. The repo copy leaves WL_OUTPUT to the helper.
_STALE_OUTPUT = 'ENV{WL_OUTPUT}="HEADLESS-1"'

HELP = """\
Usage: clipponctl desktop on [--verbose] [--res AxB[@C[Hz]]]
                             [--encoder vaapi|vulkan|soft] [--rc cbr|vbr]
                             [WAYLAND]
       clipponctl desktop off

on creates an isolated KWin virtual monitor (leaving the physical primary
monitor untouched) and adds one Application named desktop. WAYLAND is optional:
by default the host KWin Wayland socket under $XDG_RUNTIME_DIR is detected
automatically.

--res AxB[@C[Hz]] sets the virtual monitor's resolution and refresh rate (for
example 1920x1080@120Hz). When omitted, it defaults to the primary monitor's
current resolution and refresh rate. If only AxB is given, the primary
monitor's refresh rate is used (falling back to 60Hz).

Input from the client is tagged onto seat0, and audio uses the session's
PipeWire. Cage is not started. off stops Sunshine and removes the virtual
monitor. A second on while one is running is refused.

--rc chooses the VA-API rate control (`cbr`, the default, or `vbr`) and is
written into this instance's sunshine.conf as vaapi_rc.

clippond must already be running (systemd --user unit clippond.service).
The udev helper and rule have to be the ones from this tree: @host is seat0,
and WL_OUTPUT=HEADLESS-1 is only applied to cage seats.
"""


def capture_for_comm(comm: str) -> str:
    """Sunshine's capture backend for the process that owns the socket.

    KWin does not speak wlroots screencopy. Everything else we start against a
    named Wayland socket is asked for wlr, which is what sway, cage and the
    other wlroots compositors implement. KMS is not selected: it would ignore
    the socket the user named.
    """
    if comm == "kwin_wayland" or comm.startswith("kwin_"):
        return "kwin"
    return "wlr"


def socket_comm(runtime: Path, display: str, table: str) -> str:
    """`comm` of a process listening on runtime/display, from `ss -xlp` text."""
    suffix = f"/{display}"
    runtime_text = str(runtime)
    for path, pids in parse_sockets(table):
        if not path.endswith(suffix) or runtime_text not in path:
            continue
        for pid in pids:
            try:
                return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip()
            except OSError:
                continue
    return ""


def seat_routing_warnings(rule: Path, helper: Path = SEAT_TAG_INSTALL) -> list[str]:
    """What is wrong with the installed seat tagging, if desktop input would miss seat0."""
    found: list[str] = []
    try:
        rule_text = rule.read_text(encoding="utf-8", errors="replace")
    except OSError:
        rule_text = ""
    if not rule.is_file() or "clippon-seat-tag" not in rule_text:
        found.append(f"{rule} does not call clippon-seat-tag; desktop input stays off seat0")
    elif _STALE_OUTPUT in rule_text:
        found.append(
            f"{rule} still pins WL_OUTPUT=HEADLESS-1; the desktop pointer may not map. "
            "Reinstall the udev rule."
        )
    try:
        helper_text = helper.read_text(encoding="utf-8", errors="replace")
    except OSError:
        helper_text = ""
    if "seat0" not in helper_text:
        found.append(f"{helper} does not map @host to seat0; reinstall clippon-seat-tag")
    return found


def _systemd_user_env() -> str:
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout


def _env_value(text: str, key: str) -> str:
    prefix = f"{key}="
    for line in text.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return ""


def discover_wayland_display(
    runtime: Path,
    environ: Mapping[str, str] | None = None,
    systemd_env: str | None = None,
    table: str | None = None,
) -> str:
    """Auto-detect the host KWin Wayland socket under *runtime*."""
    env = os.environ if environ is None else environ
    sys_text = _systemd_user_env() if systemd_env is None else systemd_env
    sock_table = socket_table() if table is None else table

    def _usable(name: str) -> bool:
        if not display_ok(name):
            return False
        if not (runtime / name).is_socket():
            return False
        return socket_comm(runtime, name, sock_table) != "cage"

    for candidate in (_env_value(sys_text, "WAYLAND_DISPLAY"), env.get("WAYLAND_DISPLAY", "")):
        if candidate and _usable(candidate):
            return candidate

    runtime_text = str(runtime)
    for path, _pids in parse_sockets(sock_table):
        if runtime_text not in path:
            continue
        name = Path(path).name
        if not display_ok(name) or not (runtime / name).is_socket():
            continue
        comm = socket_comm(runtime, name, sock_table)
        if capture_for_comm(comm) == "kwin":
            return name

    raise ClipponError(
        "cannot find host KWin Wayland socket; pass WAYLAND explicitly or check that Plasma Wayland is running"
    )


def parse_desktop(argv: list[str]) -> dict[str, object]:
    if not argv or argv[0] in ("-h", "--help"):
        print(HELP, end="")
        raise SystemExit(0)
    action = argv[0]
    if action == "off":
        if len(argv) != 1:
            raise ClipponError("desktop off takes no arguments", code=2)
        return {"op": "desktop-off"}
    if action != "on":
        raise ClipponError(
            f"unknown desktop command {action!r}; try clipponctl desktop --help",
            code=2,
        )
    verbose = False
    encoder = "vaapi"
    rc = DEFAULT_RC
    res = ""
    display = ""
    index = 1
    while index < len(argv):
        item = argv[index]
        if item == "--verbose":
            verbose = True
            index += 1
            continue
        if item == "--res" or item.startswith("--res="):
            if item == "--res":
                if index + 1 >= len(argv):
                    raise ClipponError(
                        "--res requires WxH or WxH@Hz, e.g. 1920x1080@120Hz",
                        code=2,
                    )
                raw = argv[index + 1]
                index += 2
            else:
                raw = item[len("--res=") :]
                index += 1
            parse_desktop_res(raw)
            res = raw
            continue
        if item == "--encoder" or item.startswith("--encoder="):
            if item == "--encoder":
                if index + 1 >= len(argv):
                    raise ClipponError("--encoder needs one of vaapi, vulkan, soft", code=2)
                raw = argv[index + 1]
                index += 2
            else:
                raw = item[len("--encoder=") :]
                index += 1
            try:
                sunshine_encoder(raw)
            except ValueError as exc:
                raise ClipponError(str(exc), code=2) from exc
            encoder = raw
            continue
        if item == "--rc" or item.startswith("--rc="):
            if item == "--rc":
                if index + 1 >= len(argv):
                    raise ClipponError("--rc needs one of cbr, vbr", code=2)
                raw = argv[index + 1]
                index += 2
            else:
                raw = item[len("--rc=") :]
                index += 1
            try:
                sunshine_rc(raw)
            except ValueError as exc:
                raise ClipponError(str(exc), code=2) from exc
            rc = raw
            continue
        if item.startswith("-"):
            raise ClipponError(f"unknown option: {item}", code=2)
        if display:
            raise ClipponError("desktop on takes at most one Wayland socket name", code=2)
        display = item
        index += 1
    if display and not display_ok(display):
        raise ClipponError(
            f"expected a Wayland socket name such as wayland-0 (got {display!r})",
            code=2,
        )
    return {
        "op": "desktop-on",
        "display": display,
        "resolution": res,
        "encoder": encoder,
        "rc": rc,
        "verbose": verbose,
    }
