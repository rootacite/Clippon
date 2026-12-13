"""User-level manager for clippon instances.

clipponctl talks to this process. This process talks to the root helper
clippon-net, which owns the network namespaces. A foreground `clippon`
invocation does not come through here.
"""

from __future__ import annotations

import os
import signal
import socket
import sys
import time
from pathlib import Path

from clippon.artwork import socket_table
from clippon.config import DEFAULT_SINK, UDEV_RULE_PATH, VHID_SHIM_PATH, ClipponError, display_ok
from clippon.desktop import (
    capture_for_comm,
    discover_wayland_display,
    seat_routing_warnings,
    socket_comm,
)
from clippon.front import ensure_identity, instance_certificate, open_front, trust_instance
from clippon.instance import (
    DEFAULT_RC,
    DESKTOP_NAME,
    instance_dir,
    read_meta,
    state_home,
    sunshine_encoder,
    sunshine_rc,
    validate_name,
    write_instance,
)
from clippon.log import error, note, setup_logging
from clippon.ports import BASE_PORT, base_port_ok
from clippon.sunshine import managed_tray
from clippon.net_helper import alive
from clippon.protocol import HELPER_SOCK, daemon_sock, recv_obj, send_obj
from clippon.virtual_monitor import find_virtual_monitor, resolve_desktop_mode

ROOT = Path(__file__).resolve().parents[1]


def clippon_argv(name: str, command: list[str], resolution: str, verbose: bool) -> list[str]:
    argv = [sys.executable, str(ROOT / "bin" / "clippon"), "--instance", name]
    if verbose:
        argv.append("--verbose")
    argv.extend(["--res", resolution, "--", *command])
    return argv


def clippon_desktop_argv(
    display: str, verbose: bool = False, resolution: str = ""
) -> list[str]:
    """The child that creates the virtual monitor and runs Sunshine. No cage."""
    argv = [
        sys.executable,
        str(ROOT / "bin" / "clippon"),
        "--instance",
        DESKTOP_NAME,
        "--desktop",
        display,
    ]
    if resolution:
        argv.extend(["--res", resolution])
    if verbose:
        argv.append("--verbose")
    return argv


def listed_command(meta: dict[str, object]) -> list[str]:
    """What `clipponctl list` prints as the command.

    A desktop session has no program. Show the virtual output and mode when
    present, falling back to the socket name.
    """
    output = meta.get("output")
    resolution = meta.get("resolution")
    if isinstance(output, str) and output:
        if isinstance(resolution, str) and resolution:
            return ["desktop", output, resolution]
        return ["desktop", output]
    desktop = meta.get("desktop")
    if isinstance(desktop, str) and desktop:
        return ["desktop", desktop]
    command = meta.get("command")
    if isinstance(command, list) and all(isinstance(item, str) for item in command):
        return list(command)
    return []


class Daemon:
    def __init__(self, sock_path: Path | None = None) -> None:
        self.sock_path = sock_path or daemon_sock()
        self._stop = False
        self._helper_down = False
        self.front = None

    def serve(self) -> None:
        path = self.sock_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.unlink()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
        os.chmod(path, 0o600)
        server.listen(8)
        server.settimeout(2.0)
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        note("clip", "listening on %s", path)
        try:
            self.front = open_front()
        except (OSError, ClipponError) as exc:
            error("gate", "gateway did not start: %s", exc)
        try:
            while not self._stop:
                self._reap()
                try:
                    conn, _ = server.accept()
                except TimeoutError:
                    continue
                except OSError:
                    if self._stop:
                        break
                    raise
                self._client(conn)
        finally:
            server.close()
            path.unlink(missing_ok=True)

    def handle(self, request: dict[str, object]) -> dict[str, object]:
        op = request.get("op")
        if op == "list":
            return self.list_instances()
        if op == "hide":
            status = self._call({"op": "expose", "name": None})
            return {"ok": True, "message": "hidden", "lan": status.get("lan") or []}
        if op == "expose":
            name = _required_name(request)
            status = self._call({"op": "expose", "name": name})
            instances = status.get("instances")
            ip = ""
            if isinstance(instances, dict):
                rec = instances.get(name)
                if isinstance(rec, dict) and isinstance(rec.get("ip"), str):
                    ip = rec["ip"]
            lan = status.get("lan") if isinstance(status.get("lan"), list) else []
            return {
                "ok": True,
                "message": f"exposed {name} ({ip}); lan {_lan_text(lan)}",
                "name": name,
                "ip": ip,
                "lan": lan,
            }
        if op == "stop":
            name = _required_name(request)
            self.stop(name)
            return {"ok": True, "message": f"stopped {name}"}
        if op == "release":
            name = _required_name(request)
            if self.front is None:
                raise ClipponError("gateway is not running")
            dropped = self.front.release(name)
            return {"ok": True, "message": f"released {name} ({dropped} client session(s))"}
        if op == "start":
            return self.start(request)
        if op == "desktop-on":
            return self.desktop_on(request)
        if op == "desktop-off":
            return self.desktop_off()
        if op == "pin":
            pin = request.get("pin")
            if not isinstance(pin, str) or len(pin) != 4 or not pin.isdigit():
                raise ClipponError("PIN must be 4 digits")
            if self.front is None:
                raise ClipponError("gateway is not running")
            return {"ok": True, "message": self.front.submit_pin(pin)}
        raise ClipponError(f"unknown op {op!r}")

    def list_instances(self) -> dict[str, object]:
        status = self._call({"op": "status"})
        raw = status.get("instances")
        rows: list[dict[str, object]] = []
        if isinstance(raw, dict):
            for name, rec in sorted(raw.items()):
                if not isinstance(rec, dict):
                    continue
                meta = read_meta(instance_dir(state_home(), name))
                rows.append(
                    {
                        "name": name,
                        "ip": rec.get("ip") or "",
                        "port": rec.get("port") if base_port_ok(rec.get("port")) else BASE_PORT,
                        "pid": rec.get("pid"),
                        "exited": bool(rec.get("exited")),
                        "command": listed_command(meta),
                    }
                )
        return {
            "ok": True,
            "exposed": status.get("exposed"),
            "lan": status.get("lan") or [],
            "instances": rows,
        }

    def start(self, request: dict[str, object]) -> dict[str, object]:
        name = _required_name(request)
        if name == DESKTOP_NAME:
            raise ClipponError("desktop is reserved; use `clipponctl desktop on WAYLAND`")
        command = request.get("command")
        if not isinstance(command, list) or not command or not all(isinstance(item, str) for item in command):
            raise ClipponError("command must be a non-empty list of strings")
        resolution = request.get("resolution")
        if not isinstance(resolution, str):
            raise ClipponError("resolution must be a string")
        sink = request.get("sink") if isinstance(request.get("sink"), str) else DEFAULT_SINK
        audio = request.get("audio") if isinstance(request.get("audio"), str) else "enabled"
        requested = request.get("tray") if isinstance(request.get("tray"), str) else "auto"
        tray = managed_tray(requested)
        verbose = bool(request.get("verbose"))
        extra = _env_map(request.get("env"))
        encoder = _encoder(request.get("encoder", "vaapi"))
        rc = _rc(request.get("rc", DEFAULT_RC))
        status = self._call({"op": "status"})
        raw = status.get("instances")
        if isinstance(raw, dict) and name in raw:
            rec = raw[name]
            if isinstance(rec, dict) and isinstance(rec.get("pid"), int) and alive(rec["pid"]):
                raise ClipponError(f"{name} is already running as pid {rec['pid']}")
        directory = instance_dir(state_home(), name)
        identity = ensure_identity()
        shared = instance_certificate()
        cert, key = shared if shared is not None else (None, None)
        # The helper owns the port groups, so the config is written from what it
        # just handed out.
        created = self._call({"op": "create", "name": name})
        port = created.get("port")
        if not base_port_ok(port):
            port = BASE_PORT
        log_path = directory / "spawn.log"
        try:
            write_instance(
                directory,
                name,
                list(command),
                resolution,
                sink,
                audio,
                tray,
                verbose,
                cert=cert,
                key=key,
                port=port,
                encoder=encoder,
                rc=rc,
            )
            trust_instance(directory, identity, name)
            log_path.touch(exist_ok=True)
            spawned = self._call(
                {
                    "op": "spawn",
                    "name": name,
                    "argv": clippon_argv(name, list(command), resolution, verbose),
                    "env": _child_env(sink, audio, tray, extra),
                    "stdout": str(log_path),
                }
            )
        except (ClipponError, OSError):
            self._destroy_quiet(name)
            raise
        pid = spawned.get("pid")
        if not isinstance(pid, int):
            self._destroy_quiet(name)
            raise ClipponError("clippon-net did not return a pid")
        time.sleep(0.5)
        if not alive(pid):
            detail = _tail(log_path)
            self._destroy_quiet(name)
            message = f"{name} exited immediately"
            if detail:
                message = f"{message}\n{detail}"
            raise ClipponError(message)
        listed = self.list_instances()
        ip = ""
        for row in listed["instances"]:  # type: ignore[union-attr]
            if isinstance(row, dict) and row.get("name") == name:
                ip = str(row.get("ip") or "")
        lan = listed.get("lan") if isinstance(listed.get("lan"), list) else []
        return {
            "ok": True,
            "message": (
                f"started {name} pid {pid} at {ip}, ports from {port}, "
                f"encoder {encoder}, rc {rc}"
            ),
            "name": name,
            "pid": pid,
            "ip": ip,
            "port": port,
            "lan": lan,
        }

    def desktop_on(self, request: dict[str, object]) -> dict[str, object]:
        runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
        raw_display = request.get("display")
        if isinstance(raw_display, str) and raw_display:
            if not display_ok(raw_display):
                raise ClipponError("display must be a socket name such as wayland-0")
            display = raw_display
        else:
            display = discover_wayland_display(runtime)
        socket_path = runtime / display
        if not socket_path.is_socket():
            raise ClipponError(f"{socket_path} is not a Wayland socket")
        if find_virtual_monitor() is None:
            raise ClipponError(
                "clippon-virtual-monitor is missing; re-run install-daemon.py"
            )
        if not VHID_SHIM_PATH.is_file():
            raise ClipponError(
                f"{VHID_SHIM_PATH} is missing; desktop input cannot be tagged onto seat0"
            )
        warnings = seat_routing_warnings(UDEV_RULE_PATH)
        if warnings:
            raise ClipponError("\n".join(warnings))
        name = DESKTOP_NAME
        encoder = _encoder(request.get("encoder", "vaapi"))
        rc = _rc(request.get("rc", DEFAULT_RC))
        verbose = bool(request.get("verbose"))
        comm = socket_comm(runtime, display, socket_table())
        capture = capture_for_comm(comm)
        if capture != "kwin":
            raise ClipponError(
                f"virtual desktop mode requires KWin Wayland (socket {display} is owned by {comm or 'unknown'})"
            )
        raw_res = request.get("resolution") if isinstance(request.get("resolution"), str) else ""
        mode = resolve_desktop_mode(raw_res, display, runtime)
        requested_res = mode.format_res()
        note(
            "clip",
            "desktop %s owned by %s, creating virtual monitor %s",
            display,
            comm or "unknown",
            requested_res,
        )
        status = self._call({"op": "status"})
        raw = status.get("instances")
        if isinstance(raw, dict) and name in raw:
            rec = raw[name]
            if isinstance(rec, dict) and isinstance(rec.get("pid"), int) and alive(rec["pid"]):
                meta = read_meta(instance_dir(state_home(), name))
                current = meta.get("output") or meta.get("desktop")
                shown = current if isinstance(current, str) and current else "running"
                raise ClipponError(
                    f"desktop is already on ({shown} as pid {rec['pid']}); "
                    "clipponctl desktop off first"
                )
        directory = instance_dir(state_home(), name)
        identity = ensure_identity()
        shared = instance_certificate()
        cert, key = shared if shared is not None else (None, None)
        created = self._call({"op": "create", "name": name})
        port = created.get("port")
        if not base_port_ok(port):
            port = BASE_PORT
        log_path = directory / "spawn.log"
        try:
            write_instance(
                directory,
                name,
                ["desktop"],
                requested_res,
                "",
                "disabled",
                managed_tray("auto"),
                verbose,
                cert=cert,
                key=key,
                port=port,
                encoder=encoder,
                rc=rc,
                desktop=display,
                capture="kwin",
            )
            trust_instance(directory, identity, name)
            log_path.touch(exist_ok=True)
            spawned = self._call(
                {
                    "op": "spawn",
                    "name": name,
                    "argv": clippon_desktop_argv(display, verbose=verbose, resolution=requested_res),
                    "env": _child_env("", "disabled", managed_tray("auto"), {}),
                    "stdout": str(log_path),
                }
            )
        except (ClipponError, OSError):
            self._destroy_quiet(name)
            raise
        pid = spawned.get("pid")
        if not isinstance(pid, int):
            self._destroy_quiet(name)
            raise ClipponError("clippon-net did not return a pid")

        output_name = ""
        actual_res = requested_res
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            meta = read_meta(directory)
            found_output = meta.get("output")
            if isinstance(found_output, str) and found_output:
                output_name = found_output
                found_res = meta.get("resolution")
                if isinstance(found_res, str) and found_res:
                    actual_res = found_res
                break
            time.sleep(0.1)
            if not alive(pid):
                detail = _desktop_failure_detail(directory, log_path)
                self._destroy_quiet(name)
                message = "desktop exited immediately"
                if detail:
                    message = f"{message}\n{detail}"
                raise ClipponError(message)

        if not output_name:
            detail = _desktop_failure_detail(directory, log_path)
            self.stop(name)
            message = "desktop timed out waiting for virtual monitor"
            if detail:
                message = f"{message}\n{detail}"
            raise ClipponError(message)

        time.sleep(0.5)
        if not alive(pid):
            detail = _desktop_failure_detail(directory, log_path)
            self._destroy_quiet(name)
            message = "desktop exited immediately"
            if detail:
                message = f"{message}\n{detail}"
            raise ClipponError(message)

        listed = self.list_instances()
        ip = ""
        for row in listed["instances"]:  # type: ignore[union-attr]
            if isinstance(row, dict) and row.get("name") == name:
                ip = str(row.get("ip") or "")
        lan = listed.get("lan") if isinstance(listed.get("lan"), list) else []
        return {
            "ok": True,
            "message": (
                f"desktop on {output_name} ({actual_res}) via {display}, pid {pid} at {ip}, "
                f"ports from {port}, capture kwin, encoder {encoder}, rc {rc}; "
                f"application {name}, input seat0, session audio"
            ),
            "name": name,
            "pid": pid,
            "ip": ip,
            "port": port,
            "lan": lan,
            "display": display,
            "output": output_name,
            "resolution": actual_res,
            "capture": "kwin",
        }

    def desktop_off(self) -> dict[str, object]:
        status = self._call({"op": "status"})
        raw = status.get("instances")
        if not isinstance(raw, dict) or DESKTOP_NAME not in raw:
            return {"ok": True, "message": "desktop is off"}
        self.stop(DESKTOP_NAME)
        return {"ok": True, "message": "desktop off"}

    def stop(self, name: str) -> None:
        status = self._call({"op": "status"})
        raw = status.get("instances")
        pid = None
        if isinstance(raw, dict):
            rec = raw.get(name)
            if isinstance(rec, dict) and isinstance(rec.get("pid"), int):
                pid = rec["pid"]
        if pid is not None and alive(pid):
            os.kill(pid, signal.SIGTERM)
            if not _wait_dead(pid, 15.0):
                os.kill(pid, signal.SIGKILL)
                _wait_dead(pid, 3.0)
        self._call({"op": "destroy", "name": name})

    def _destroy_quiet(self, name: str) -> None:
        try:
            self._call({"op": "destroy", "name": name})
        except ClipponError as exc:
            error("clip", "cannot remove %s after a failed start: %s", name, exc)

    def _reap(self) -> None:
        try:
            status = self._call({"op": "status"})
        except ClipponError as exc:
            if not self._helper_down:
                note("clip", "clippon-net unavailable: %s", exc)
                self._helper_down = True
            return
        self._helper_down = False
        raw = status.get("instances")
        if not isinstance(raw, dict):
            return
        for name, rec in raw.items():
            if isinstance(rec, dict) and rec.get("exited"):
                note("clip", "instance %s exited; removing its network namespace", name)
                try:
                    self._call({"op": "destroy", "name": name})
                except ClipponError as exc:
                    error("clip", "cannot remove %s: %s", name, exc)

    def _call(self, request: dict[str, object]) -> dict[str, object]:
        try:
            response = _transact(HELPER_SOCK, request)
        except ClipponError:
            raise
        if not response.get("ok"):
            raise ClipponError(str(response.get("error") or "clippon-net failed"))
        return response

    def _client(self, conn: socket.socket) -> None:
        with conn:
            try:
                uid = _peer_uid(conn)
                if uid != os.geteuid():
                    send_obj(conn, {"ok": False, "error": "permission denied"})
                    return
                response = self.handle(recv_obj(conn))
            except Exception as exc:
                response = {"ok": False, "error": str(exc)}
            try:
                send_obj(conn, response)
            except OSError as exc:
                error("clip", "reply failed: %s", exc)

    def _on_signal(self, _signum: int, _frame: object) -> None:
        self._stop = True


def _encoder(value: object) -> str:
    """Map a start request's `--encoder` word onto Sunshine's config value."""
    if not isinstance(value, str):
        raise ClipponError("encoder must be a string")
    try:
        return sunshine_encoder(value)
    except ValueError as exc:
        raise ClipponError(str(exc)) from exc


def _rc(value: object) -> str:
    """Map a start request's `--rc` word onto Sunshine's `vaapi_rc` value."""
    if not isinstance(value, str):
        raise ClipponError("rc must be a string")
    try:
        return sunshine_rc(value)
    except ValueError as exc:
        raise ClipponError(str(exc)) from exc


def _child_env(sink: str, audio: str, tray: str, extra: dict[str, str]) -> dict[str, str]:
    """The environment the session runs with.

    *extra* is what `clipponctl start --env` asked for: it lands in the
    environment of the session's clippon process, which passes it on to cage
    and to the program cage starts. The STREAM_* names below are set after it,
    so the daemon keeps deciding the sink, the audio mode and the tray, and
    LD_PRELOAD is dropped so a caller cannot preload into the session.
    """
    env = dict(os.environ)
    env.update(extra)
    env["STREAM_SINK"] = sink
    env["STREAM_AUDIO"] = audio
    env["STREAM_TRAY"] = tray
    env.pop("LD_PRELOAD", None)
    return env


def _env_map(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ClipponError("env must be an object")
    found: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ClipponError("env keys and values must be strings")
        if not key or "\0" in key or "\0" in value:
            raise ClipponError("env contains an invalid name or value")
        found[key] = value
    return found


def _required_name(request: dict[str, object]) -> str:
    name = request.get("name")
    if not isinstance(name, str):
        raise ClipponError("name must be a string")
    try:
        validate_name(name)
    except ValueError as exc:
        raise ClipponError(str(exc)) from exc
    return name


def _lan_text(lan: object) -> str:
    if isinstance(lan, list) and all(isinstance(item, str) for item in lan) and lan:
        return ", ".join(lan)
    return "no global IPv4 address found"


def _wait_dead(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.1)
    return not alive(pid)


def _tail(path: Path) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-20:])


def _desktop_failure_detail(directory: Path, spawn_log: Path) -> str:
    parts: list[str] = []
    for label, path in (
        ("spawn", spawn_log),
        ("vmon", directory / "vmon-latest.log"),
        ("sunshine", directory / "sunshine-latest.log"),
    ):
        text = _tail(path)
        if text:
            parts.append(f"[{label}]\n{text}")
    return "\n".join(parts)


def _peer_uid(conn: socket.socket) -> int:
    import struct

    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid


def _transact(path: Path, request: dict[str, object]) -> dict[str, object]:
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(30)
        sock.connect(str(path))
    except FileNotFoundError as exc:
        raise ClipponError(f"{path} is missing; is clippon-net running?") from exc
    except OSError as exc:
        raise ClipponError(f"cannot connect to {path}: {exc}") from exc
    with sock:
        send_obj(sock, request)
        try:
            return recv_obj(sock)
        except (ValueError, OSError) as exc:
            raise ClipponError(f"bad reply from {path}: {exc}") from exc


def main() -> int:
    setup_logging(False)
    try:
        Daemon().serve()
    except ClipponError as exc:
        error("clip", "%s", exc)
        return 1
    return 0
