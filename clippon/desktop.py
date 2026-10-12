"""Stream the compositor the user is sitting at.

`clippon desktop on wayland-N` asks clippond for one instance named desktop.
That instance does not start cage or a private audio stack. Sunshine captures
the named Wayland socket, its virtual input is tagged @host so udev puts it on
seat0, and it connects to the session's PipeWire.
"""

from __future__ import annotations

import sys
from pathlib import Path

from clippon.artwork import parse_sockets
from clippon.config import ClipponError, display_ok
from clippon.ctl import transact
from clippon.instance import sunshine_encoder
from clippon.log import error, note, setup_logging
from clippon.protocol import daemon_sock

SEAT_TAG_INSTALL = Path("/usr/local/libexec/clippon-seat-tag")
# The installed rule still forcing this sends the desktop pointer at cage's
# headless output. The repo copy leaves WL_OUTPUT to the helper.
_STALE_OUTPUT = 'ENV{WL_OUTPUT}="HEADLESS-1"'

HELP = """\
Usage: clippon desktop on [--verbose] [--encoder vaapi|vulkan|soft] WAYLAND
       clippon desktop off

on streams the Wayland compositor that owns WAYLAND (a socket name such as
wayland-0, under $XDG_RUNTIME_DIR). The session is the instance named desktop,
so Moonlight lists it as an application of that name and reaches it through
the gateway like any other instance.

Input from the client is tagged onto seat0, which is the seat the compositor
you are sitting at already reads. Audio uses that session's PipeWire. Cage is
not started, and neither is a private audio stack.

off stops that instance. A second on while one is running is refused; turn it
off first to point it at a different socket.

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
            f"unknown desktop command {action!r}; try clippon desktop --help",
            code=2,
        )
    verbose = False
    encoder = "vaapi"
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
        "verbose": verbose,
    }


def main(argv: list[str] | None = None) -> int:
    setup_logging(False)
    args = list(sys.argv[1:] if argv is None else argv)
    # `clippon desktop ...` arrives here without the leading word. Calling
    # main from cli passes argv[1:]. A direct call keeps that shape.
    if args and args[0] == "desktop":
        args = args[1:]
    try:
        request = parse_desktop(args)
        response = transact(daemon_sock(), request)
    except ClipponError as exc:
        error("desk", "%s", exc)
        if exc.code == 2:
            print(HELP, end="", file=sys.stderr)
        return exc.code
    if not response.get("ok"):
        error("desk", "%s", response.get("error") or "failed")
        return 1
    message = response.get("message")
    note("desk", "%s", message if isinstance(message, str) else "ok")
    return 0
