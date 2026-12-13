"""Stream the compositor the user is sitting at.

`clipponctl desktop on wayland-N` asks clippond for one instance named desktop.
That instance is one Application in the list Moonlight sees. It does not start
cage or a private audio stack. Sunshine captures the named Wayland socket, its
virtual input is tagged @host so udev puts it on seat0, and it connects to the
session's PipeWire. `desktop off` stops the instance, and the Application goes
with it.
"""

from __future__ import annotations

from pathlib import Path

from clippon.artwork import parse_sockets
from clippon.config import ClipponError, display_ok
from clippon.instance import DEFAULT_RC, sunshine_encoder, sunshine_rc

SEAT_TAG_INSTALL = Path("/usr/local/libexec/clippon-seat-tag")
# The installed rule still forcing this sends the desktop pointer at cage's
# headless output. The repo copy leaves WL_OUTPUT to the helper.
_STALE_OUTPUT = 'ENV{WL_OUTPUT}="HEADLESS-1"'

HELP = """\
Usage: clipponctl desktop on [--verbose] [--encoder vaapi|vulkan|soft]
                             [--rc cbr|vbr] WAYLAND
       clipponctl desktop off

on streams the Wayland compositor that owns WAYLAND (a socket name such as
wayland-0, under $XDG_RUNTIME_DIR) and adds one Application named desktop.
Moonlight reaches it through the gateway like any other application. off
removes that Application by stopping the instance.

Input from the client is tagged onto seat0, which is the seat the compositor
you are sitting at already reads. Audio uses that session's PipeWire. Cage is
not started, and neither is a private audio stack.

A second on while one is running is refused; turn it off first to point it at
a different socket.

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
    display = ""
    index = 1
    while index < len(argv):
        item = argv[index]
        if item == "--verbose":
            verbose = True
            index += 1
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
            raise ClipponError("desktop on takes one Wayland socket name", code=2)
        display = item
        index += 1
    if not display_ok(display):
        raise ClipponError(
            "desktop on needs the main desktop's socket, e.g. wayland-0",
            code=2,
        )
    return {
        "op": "desktop-on",
        "display": display,
        "encoder": encoder,
        "rc": rc,
        "verbose": verbose,
    }
