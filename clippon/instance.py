"""Per-instance Sunshine config. One instance, one network namespace, one app."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path

from clippon.ports import BASE_PORT

# vb-<name> must fit in IFNAMSIZ-1 (15). "vb-" is three characters.
_NAME = re.compile(r"[a-z][a-z0-9-]{0,11}")

# The desktop session is one instance, addressed by `clipponctl desktop`. Its
# virtual devices are tagged @host, which the udev helper maps to seat0.
# "host" is therefore not an instance name: that tag would otherwise land a
# cage session's keyboard on the compositor the user is sitting at.
DESKTOP_NAME = "desktop"
HOST_VHID_TAG = "@host"
HOST_SEAT = "seat0"

# What `clipponctl start --encoder` accepts, and the name Sunshine's `encoder`
# key uses. "soft" is the CLI word; Sunshine calls that backend "software".
ENCODERS = {
    "vaapi": "vaapi",
    "vulkan": "vulkan",
    "soft": "software",
}
DEFAULT_ENCODER = "vaapi"

# What `--rc` accepts, and the name Sunshine's `vaapi_rc` key uses. Sunshine
# also understands cqp, icq, qvbr and avbr, but clippon only names the two the
# VAAPI path chooses between on its own.
RATE_CONTROLS = ("cbr", "vbr")
DEFAULT_RC = "cbr"


def sunshine_encoder(choice: str) -> str:
    """The Sunshine `encoder` value for one `--encoder` argument."""
    mapped = ENCODERS.get(choice)
    if mapped is None:
        names = ", ".join(ENCODERS)
        raise ValueError(f"encoder must be one of {names} (got {choice!r})")
    return mapped


def sunshine_rc(choice: str) -> str:
    """The Sunshine `vaapi_rc` value for one `--rc` argument."""
    if choice not in RATE_CONTROLS:
        names = ", ".join(RATE_CONTROLS)
        raise ValueError(f"rate control must be one of {names} (got {choice!r})")
    return choice


def validate_name(name: str) -> None:
    if name == "host":
        raise ValueError(
            "instance name 'host' is reserved; it is the seat tag for "
            "`clipponctl desktop on`"
        )
    if _NAME.fullmatch(name) is None:
        raise ValueError(
            "instance name must match [a-z][a-z0-9-]{0,11} "
            f"(got {name!r}); it is used as a network interface suffix"
        )


def seat_name(instance: str) -> str:
    """The libinput seat an instance's cage reads.

    Empty instance means the shared seat, which is what a plain single-instance
    run and any untagged device use.
    """
    return f"seat-cage-{instance}" if instance else "seat-cage"


def instance_seat(instance: str, vhid_shim: Path) -> str:
    """The seat to start this instance's cage on, or "" for the shared one.

    Without the name shim Sunshine cannot tag its devices, so a cage on a
    per-instance seat would find nothing at all. Falling back to the shared
    seat trades cross-talk for a working input path, which is what an instance
    started without the shim gets today.
    """
    if not instance or not vhid_shim.is_file():
        return ""
    return seat_name(instance)


def state_home(env: Mapping[str, str] | None = None) -> Path:
    values = os.environ if env is None else env
    chosen = values.get("XDG_STATE_HOME")
    if chosen:
        return Path(chosen)
    home = values.get("HOME") or str(Path.home())
    return Path(home) / ".local" / "state"


def instance_dir(state: Path, name: str) -> Path:
    return state / "clippon" / "instances" / name


def sunshine_conf(
    directory: Path,
    name: str,
    cert: Path | None = None,
    key: Path | None = None,
    port: int = BASE_PORT,
    encoder: str = "vaapi",
    capture: str = "",
    rc: str = DEFAULT_RC,
    output_name: str = "",
) -> str:
    """Absolute paths so two instances never share apps or state.

    The server certificate may be the gateway's, so Moonlight's pinned
    identity and the certificate inside pairing answers are the same one.
    *port* is this instance's own base port; the rest of its ports are offsets
    from it, which is what lets several instances listen at once. *encoder* is
    a Sunshine backend name (`vaapi`, `vulkan` or `software`), already mapped
    from the `--encoder` argument. *capture*, when set, is Sunshine's capture
    backend (`wlr` or `kwin`) so a desktop session follows the named Wayland
    socket instead of KMS. *rc* is the `--rc` word (`cbr` or `vbr`), written as
    `vaapi_rc`; Sunshine ignores it for the other encoders. *output_name*,
    when set, pins Sunshine to that output (used by virtual-monitor desktop).
    """
    apps = directory / "apps.json"
    state = directory / "sunshine_state.json"
    key = key or (directory / "pkey.pem")
    cert = cert or (directory / "cert.pem")
    log = directory / "sunshine.log"
    capture_line = f"capture = {capture}\n" if capture else ""
    output_line = f"output_name = {output_name}\n" if output_name else ""
    return (
        f"port = {port}\n"
        f"encoder = {encoder}\n"
        f"vaapi_rc = {rc}\n"
        f"{capture_line}"
        f"{output_line}"
        f"address_family = ipv4\n"
        f"upnp = disabled\n"
        f"sunshine_name = {name}\n"
        f"file_apps = {apps}\n"
        f"file_state = {state}\n"
        f"credentials_file = {state}\n"
        f"pkey = {key}\n"
        f"cert = {cert}\n"
        f"log_path = {log}\n"
    )


def apps_document(name: str) -> str:
    """One Desktop-style app: no cmd, so launch only starts the stream."""
    return json.dumps(
        {
            "env": {},
            "apps": [
                {
                    "name": name,
                    "image-path": "desktop.png",
                }
            ],
        },
        indent=2,
    ) + "\n"


def meta_document(
    command: list[str],
    resolution: str,
    sink: str,
    audio: str,
    tray: str,
    verbose: bool,
    port: int = BASE_PORT,
    encoder: str = "vaapi",
    desktop: str = "",
    capture: str = "",
    rc: str = DEFAULT_RC,
    output_name: str = "",
) -> str:
    body: dict[str, object] = {
        "command": command,
        "resolution": resolution,
        "sink": sink,
        "audio": audio,
        "tray": tray,
        "verbose": verbose,
        "port": port,
        "encoder": encoder,
        "rc": rc,
    }
    if desktop:
        body["desktop"] = desktop
    if capture:
        body["capture"] = capture
    if output_name:
        body["output"] = output_name
    return json.dumps(body, indent=2) + "\n"


def write_instance(
    directory: Path,
    name: str,
    command: list[str],
    resolution: str,
    sink: str,
    audio: str,
    tray: str,
    verbose: bool,
    cert: Path | None = None,
    key: Path | None = None,
    port: int = BASE_PORT,
    encoder: str = "vaapi",
    desktop: str = "",
    capture: str = "",
    rc: str = DEFAULT_RC,
    output_name: str = "",
) -> None:
    validate_name(name)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "sunshine.conf").write_text(
        sunshine_conf(directory, name, cert, key, port, encoder, capture, rc, output_name),
        encoding="utf-8",
    )
    (directory / "apps.json").write_text(apps_document(name), encoding="utf-8")
    (directory / "meta.json").write_text(
        meta_document(
            command,
            resolution,
            sink,
            audio,
            tray,
            verbose,
            port,
            encoder,
            desktop,
            capture,
            rc,
            output_name,
        ),
        encoding="utf-8",
    )


def set_instance_output(directory: Path, output_name: str, resolution: str = "") -> None:
    """Record the virtual output name (and optional resolution) in sunshine.conf and meta.json."""
    conf_path = directory / "sunshine.conf"
    if conf_path.is_file():
        lines = conf_path.read_text(encoding="utf-8").splitlines()
        updated: list[str] = []
        replaced = False
        for line in lines:
            if line.startswith("output_name =") or line.startswith("output_name="):
                updated.append(f"output_name = {output_name}")
                replaced = True
            else:
                updated.append(line)
        if not replaced:
            updated.append(f"output_name = {output_name}")
        conf_path.write_text("\n".join(updated) + "\n", encoding="utf-8")

    meta_path = directory / "meta.json"
    meta = read_meta(directory)
    if meta:
        meta["output"] = output_name
        if resolution:
            meta["resolution"] = resolution
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def ensure_backend_state(path: Path, unique_id: str, client_pem: str, client_uuid: str) -> None:
    """Let the gateway's client certificate call this Sunshine.

    An existing file keeps every other paired client. The gateway entry is
    added when its name is absent.
    """
    root: dict[str, object] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if isinstance(loaded, dict) and isinstance(loaded.get("root"), dict):
            root = loaded["root"]
    if not isinstance(root.get("uniqueid"), str):
        root["uniqueid"] = unique_id
    devices = root.get("named_devices")
    if not isinstance(devices, list):
        devices = []
    if not any(isinstance(item, dict) and item.get("name") == "clippon-gateway" for item in devices):
        devices.append(
            {
                "name": "clippon-gateway",
                "cert": client_pem,
                "uuid": client_uuid,
                "enabled": True,
            }
        )
    root["named_devices"] = devices
    path.write_text(json.dumps({"root": root}, indent=2) + "\n", encoding="utf-8")


def read_meta(directory: Path) -> dict[str, object]:
    path = directory / "meta.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return data
