# Copyright (c) 2026 TechStory Ltd
# MIT License, see the LICENSE file in the repository root

"""Camera Motion Studio -> Unreal Engine: one-script setup.

Run it inside the editor (Output Log: ``py "<path>/livetracker_setup.py"``, or Tools > Execute Python Script).
Needs only the built-in **Python Editor Script Plugin**; the script enables the other plugins it needs.

What it does, in order (each step reports what it did and is safe to run again):

1. Checks the plugins (Live Link, Live Link Camera, and Live Link FreeD or Live Link OpenTrackIO, whichever protocol is chosen). If one is off it turns it on in the project file and asks you to
   restart the editor once.
2. Adds a **Live Link FreeD source** listening on the FreeD port (or, with ``--protocol opentrackio``, an **OpenTrackIO source**), if there is not one already.
3. Builds a **camera rig** in the open level: a ``LiveTracker_Origin`` target point and a ``LiveTracker_Camera`` Cine
   Camera Actor under it, with a Live Link Component Controller pointed at the FreeD / OpenTrackIO subject ("Camera <id>").
4. Starts a **command listener** for the phone's OSC buttons (``/livetracker/cmd``): play, stop, record, go to
   start / end, step. Custom button text can be handled with :func:`register_command`.
5. Optionally (``--phone-ip``) starts a **marker sender**: every actor tagged ``TrackerMarker`` is sent to the phone's
   marker link, in the phone's axes and units (see unreal/UNREAL_GUIDE.md, section 4).

The OSC traffic uses a plain Python UDP socket, so the OSC plugin is not needed in the editor. Everything that is
not Unreal-specific (the OSC codec, the axis conversion, the de-duplication) is importable in plain Python and is
unit-tested in ``test_livetracker_setup.py``.

Usage::

    py "livetracker_setup.py"                          # defaults
    py "livetracker_setup.py" --freed-port 40001 --osc-port 8001 --camera-id 2
    py "livetracker_setup.py" --phone-ip 192.168.1.40  # also send markers to the phone
    py "livetracker_setup.py" --stop                   # stop the listener and the marker sender

In the editor's Python console, ``import livetracker_setup`` (the folder must be on ``sys.path``) gives you
``start(...)``, ``stop()``, ``status()`` and ``register_command(name, fn)``.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import queue
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field, fields, replace
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

try:  # only inside Unreal Engine; plain Python can still import the codec and the maths
    import unreal  # type: ignore
except ImportError:  # pragma: no cover - exercised by the unit tests
    unreal = None  # type: ignore

__all__ = [
    "Config", "start", "stop", "status", "status_text", "register_command", "autostart", "install_menu",
    "load_settings", "save_settings", "with_marker_tag", "without_marker_tags", "tag_selection",
    "encode_message", "decode_packet", "CommandDeduper", "unreal_to_wire", "wire_yaw",
    "roles_message", "with_role_tag", "with_roles_tag", "set_role_on_selection", "toggle_role_on_selection", "plan_role_change",
    "send_roles_again", "marker_heading",
]

# --------------------------------------------------------------------------------------------------------------------
# Defaults (every one can be changed on the command line, or by passing a Config to start()).
# --------------------------------------------------------------------------------------------------------------------

DEFAULT_FREED_PORT = 40000          # Unreal's own default for the FreeD source
DEFAULT_OTIO_PORT = 55555           # the OpenTrackIO spec's port (multicast, and the phone's default for unicast)
PROTOCOL_FREED = "freed"
PROTOCOL_OPENTRACKIO = "opentrackio"
DEFAULT_OSC_PORT = 8000             # the phone's Settings > Stream > OSC port
DEFAULT_LINK_PORT = 4001            # the phone's marker link port
DEFAULT_CAMERA_ID = 1
ORIGIN_LABEL = "LiveTracker_Origin"
CAMERA_LABEL = "LiveTracker_Camera"
MARKER_TAG = "TrackerMarker"        # an actor with this tag is sent to the phone as a marker

CMD_ADDRESS = "/livetracker/cmd"
STATE_ATTR = "_livetracker_setup_state"   # kept on the `unreal` module so a re-run can stop the previous run
_EDITOR_STARTED_ATTR = "_camera_motion_link_editor_started"

_DEDUPE_SECONDS = 5.0               # the phone repeats a press for ~100 ms; remember a press this long
_MAX_MARKERS = 16                   # the phone ignores a seventeenth


@dataclass
class Config:
    freed_ip: str = "0.0.0.0"
    freed_port: int = DEFAULT_FREED_PORT
    protocol: str = PROTOCOL_FREED  # which Live Link source feeds the camera: "freed" or "opentrackio"
    otio_port: int = DEFAULT_OTIO_PORT
    otio_multicast: bool = False    # OpenTrackIO: join 239.135.1.<camera id> instead of listening for unicast
    osc_ip: str = "0.0.0.0"
    osc_port: int = DEFAULT_OSC_PORT
    camera_id: int = DEFAULT_CAMERA_ID
    phone_ip: str = ""              # blank = no marker sender
    link_port: int = DEFAULT_LINK_PORT
    marker_rate_hz: float = 30.0
    ref_follow: str = "position"    # what the Ref marker passes on to the phone's camera: "position" or "heading"
    look_at: int = -1               # the phone's look-at strength 0..100, or -1 to leave it to the operator
    edit_project: bool = True       # allow enabling plugins in the .uproject
    allow_throttle: bool = False    # leave "Use Less CPU when in Background" on (commands then arrive late)
    build_rig: bool = True
    build_source: bool = True


# --------------------------------------------------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------------------------------------------------

def _log(msg: str) -> None:
    if unreal is not None:
        unreal.log("[LiveTracker] " + msg)
    else:
        print("[LiveTracker] " + msg)


def _warn(msg: str) -> None:
    if unreal is not None:
        unreal.log_warning("[LiveTracker] " + msg)
    else:
        print("[LiveTracker] WARNING " + msg)


def _error(msg: str) -> None:
    if unreal is not None:
        unreal.log_error("[LiveTracker] " + msg)
    else:
        print("[LiveTracker] ERROR " + msg)


# --------------------------------------------------------------------------------------------------------------------
# OSC 1.0 codec (just what the app speaks: i, f, h, s). See OSC_PROTOCOL.md section 2.5 and 10.
# --------------------------------------------------------------------------------------------------------------------

Arg = Tuple[str, object]   # (type tag, value) - 'i' int32, 'h' int64, 'f' float32, 's' string


def _osc_string(text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00"
    return raw + b"\x00" * (-len(raw) % 4)


def encode_message(address: str, args: Sequence[Arg] = ()) -> bytes:
    """One OSC message. The type tags are written from ``args``, in order."""
    out = bytearray(_osc_string(address))
    out += _osc_string("," + "".join(tag for tag, _ in args))
    for tag, value in args:
        if tag == "i":
            out += struct.pack(">i", int(value))
        elif tag == "h":
            out += struct.pack(">q", int(value))
        elif tag == "f":
            out += struct.pack(">f", float(value))
        elif tag == "s":
            out += _osc_string(str(value))
        else:
            raise ValueError("unsupported OSC type tag %r" % tag)
    return bytes(out)


def _read_string(data: bytes, pos: int) -> Tuple[str, int]:
    end = data.index(b"\x00", pos)
    text = data[pos:end].decode("utf-8", "replace")
    return text, pos + ((end - pos + 1 + 3) & ~3)


def _decode_one(data: bytes) -> Optional[Tuple[str, str, List[object]]]:
    try:
        address, pos = _read_string(data, 0)
        if not address.startswith("/"):
            return None
        tags, pos = _read_string(data, pos) if pos < len(data) else (",", pos)
        if not tags.startswith(","):
            return None
        args: List[object] = []
        for tag in tags[1:]:
            if tag == "i":
                args.append(struct.unpack_from(">i", data, pos)[0]); pos += 4
            elif tag == "h":
                args.append(struct.unpack_from(">q", data, pos)[0]); pos += 8
            elif tag == "f":
                args.append(struct.unpack_from(">f", data, pos)[0]); pos += 4
            elif tag == "d":
                args.append(struct.unpack_from(">d", data, pos)[0]); pos += 8
            elif tag == "s":
                text, pos = _read_string(data, pos)
                args.append(text)
            elif tag in "TFN":
                args.append({"T": True, "F": False, "N": None}[tag])
            else:  # a type this reader does not know: stop, keep what was read
                break
        return address, tags, args
    except (ValueError, struct.error, IndexError):
        return None


def decode_packet(data: bytes, _depth: int = 0) -> List[Tuple[str, str, List[object]]]:
    """Every message in a datagram: a message, or a ``#bundle`` (nested up to 3 deep). Never raises."""
    if data.startswith(b"#bundle\x00"):
        if _depth >= 3:
            return []
        out: List[Tuple[str, str, List[object]]] = []
        pos = 16  # "#bundle\0" + 8-byte time tag
        while pos + 4 <= len(data):
            (size,) = struct.unpack_from(">i", data, pos)
            pos += 4
            if size <= 0 or pos + size > len(data):
                break
            out += decode_packet(data[pos:pos + size], _depth + 1)
            pos += size
        return out
    one = _decode_one(data)
    return [one] if one else []


# --------------------------------------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------------------------------------

class CommandDeduper:
    """The phone sends each press three times with one ``seq``; act on the first copy of each (camera, seq, sender).

    A press is remembered for a few seconds only, never as a high-water mark: ``seq`` starts again at 0 whenever the
    app is launched.
    """

    def __init__(self, ttl: float = _DEDUPE_SECONDS) -> None:
        self._ttl = ttl
        self._seen: Dict[Tuple[int, int, str], float] = {}

    def accept(self, camera_id: int, seq: int, sender: str, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        for key in [k for k, t in self._seen.items() if now - t > self._ttl]:
            del self._seen[key]
        key = (camera_id, seq, sender)
        if key in self._seen:
            return False
        self._seen[key] = now
        return True


@dataclass
class Command:
    camera_id: int
    seq: int
    text: str
    sender: str


class CommandListener:
    """Receives ``/livetracker/cmd`` on a UDP port (on a thread) and queues each press once.

    Unreal's API is not thread-safe, so the queue is drained from the editor's tick (see :func:`_tick`).
    """

    def __init__(self, bind_ip: str, port: int, camera_id: Optional[int] = None) -> None:
        self.bind_ip, self.port, self.camera_id = bind_ip, port, camera_id
        self.queue: "queue.Queue[Command]" = queue.Queue()
        self.received = 0           # datagrams that were a command (repeats included)
        self.dropped_repeats = 0
        self.ignored_camera = 0
        self._dedupe = CommandDeduper()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._running = False

    def start(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((self.bind_ip, self.port))
        sock.settimeout(0.25)
        self._sock = sock
        self._running = True
        self._thread = threading.Thread(target=self._run, name="LiveTrackerOscListener", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        while self._running:
            try:
                data, addr = self._sock.recvfrom(2048)  # type: ignore[union-attr]
            except socket.timeout:
                continue
            except OSError:
                return
            for address, tags, args in decode_packet(data):
                if address != CMD_ADDRESS or tags != ",iis":
                    continue
                self.received += 1
                camera_id, seq, text = int(args[0]), int(args[1]), str(args[2])
                if self.camera_id is not None and camera_id != self.camera_id:
                    self.ignored_camera += 1
                    continue
                if not self._dedupe.accept(camera_id, seq, addr[0]):
                    self.dropped_repeats += 1
                    continue
                self.queue.put(Command(camera_id, seq, text, addr[0]))


# --------------------------------------------------------------------------------------------------------------------
# Markers: Unreal -> the phone's stream frame (OSC_PROTOCOL.md section 10.3)
# --------------------------------------------------------------------------------------------------------------------

def unreal_to_wire(x_cm: float, y_cm: float, z_cm: float) -> Tuple[float, float, float]:
    """A position in the origin's space (Unreal: X forward, Y right, Z up, centimetres, left-handed) to the phone's
    stream frame (X right, Y forward, Z up, metres, right-handed). The phone works in metres and its Space scale is a gain that is
    already in the world the camera moves in, so a marker is just centimetres over 100 whatever the Space scale."""
    return (y_cm / 100.0, x_cm / 100.0, z_cm / 100.0)


def wire_yaw(unreal_yaw_deg: float) -> float:
    """An Unreal yaw (clockwise from above, from forward) to the phone's heading (counter-clockwise from its +X)."""
    deg = 90.0 - unreal_yaw_deg
    return (deg + 180.0) % 360.0 - 180.0


SHAPES = {"point": 0, "box": 1, "sphere": 2, "capsule": 3}
ANCHORS = {"base": 0, "centre": 1, "center": 1, "top": 2}
ROLES = ("focus", "aim", "ref")      # TrackerRole:Focus / Aim / Ref (DEV_PLAN_SCENE_SYNC.md 21)
TILT_LIMIT_DEG = 5.0                 # an actor tilted more than this is sent as the box round it in world axes, no heading


def upright(pitch_deg: float, roll_deg: float) -> bool:
    """An actor standing up straight enough to send its own box and heading (a marker only turns about the vertical)."""
    return abs(pitch_deg) <= TILT_LIMIT_DEG and abs(roll_deg) <= TILT_LIMIT_DEG


def marker_heading(origin_yaw_deg: float, actor_yaw_deg: Optional[float] = None) -> float:
    """The heading of a marker's own X axis (Unreal's right of the actor) in the phone's frame, the origin's frame: the actor's yaw
    relative to the origin's, or the world axes' when ``actor_yaw_deg`` is None (a box round the actor in world axes)."""
    return wire_yaw(90.0 - origin_yaw_deg + (actor_yaw_deg or 0.0))


def turned_half_extent(half_forward: float, half_right: float, yaw_deg: float) -> Tuple[float, float]:
    """The world X and Y half extents of a box with these half sizes along its own forward (X) and right (Y), turned by ``yaw_deg``."""
    a = math.radians(yaw_deg)
    c, s_ = abs(math.cos(a)), abs(math.sin(a))
    return c * half_forward + s_ * half_right, s_ * half_forward + c * half_right


def follow_code(ref_follow: str) -> int:
    return 1 if str(ref_follow).strip().lower() == "heading" else 0


@dataclass
class Marker:
    key: str
    name: str
    shape: int = 1
    color: int = 0
    width: float = 0.5      # metres, along the marker's own X
    depth: float = 0.5      # metres, along its Y (a box only)
    height: float = 1.0     # metres, up from the base
    anchor: int = 1
    visible: bool = True
    roles: Tuple[str, ...] = ()   # any of "focus", "aim", "ref" (OSC_PROTOCOL.md 10.10: one marker may hold several)

    def definition(self) -> bytes:
        return encode_message("/livetracker/marker/def", [
            ("s", self.key), ("s", self.name), ("i", self.shape), ("i", self.color),
            ("f", self.width), ("f", self.depth), ("f", self.height), ("i", self.anchor), ("i", 1 if self.visible else 0),
        ])


def marker_list_message(keys: Sequence[str]) -> bytes:
    return encode_message("/livetracker/marker/list", [("i", len(keys))] + [("s", k) for k in keys])


def markers_message(scene_time_us: int, seq: int, positions: Sequence[Tuple[float, float, float, float]]) -> bytes:
    """``positions`` are (x, y, z, yawDeg) in the order of the latest key list."""
    args: List[Arg] = [("h", scene_time_us), ("i", seq), ("i", len(positions))]
    for index, (x, y, z, yaw) in enumerate(positions):
        args += [("i", index), ("f", x), ("f", y), ("f", z), ("f", yaw)]
    return encode_message("/livetracker/markers", args)


def bye_message() -> bytes:
    return encode_message("/livetracker/marker/bye")


def roles_message(rev: int, focus: str = "", aim: str = "", ref: str = "", ref_follow: int = 0, look_at: int = -1) -> bytes:
    """``/livetracker/marker/roles`` (OSC_PROTOCOL.md 10.10): the keys for Focus, Aim and Ref ("" for none), what the Ref passes
    on (0 position, 1 + heading) and the look-at (0..100, -1 the operator's). ``rev`` goes up on "Send roles to phone"."""
    return encode_message("/livetracker/marker/roles", [
        ("i", rev), ("s", focus), ("s", aim), ("s", ref), ("i", ref_follow), ("i", look_at),
    ])


def marker_roles(markers: Sequence["Marker"]) -> Tuple[str, str, str]:
    """(focus, aim, ref) keys: the first marker with each role has it. A marker may hold any combination of the roles, so one key
    can come out in two or three of the slots."""
    found = {role: "" for role in ROLES}
    for m in markers:
        for role in m.roles:
            if role in found and not found[role]:
                found[role] = m.key
    return found["focus"], found["aim"], found["ref"]


def parse_roles(value: str) -> Tuple[str, ...]:
    """The roles named in one ``TrackerRole`` tag value, in ROLES order: ``Ref`` or ``Focus, Ref`` (a comma or a plus between them);
    names that are not roles are ignored."""
    names = {part.strip().lower() for part in value.replace("+", ",").split(",")}
    return tuple(role for role in ROLES if role in names)


def parse_marker_tags(tags: Iterable[str], index: Optional[int]) -> Dict[str, object]:
    """Per-actor options from tags: ``TrackerShape:capsule``, ``TrackerColor:3``, ``TrackerAnchor:top``,
    ``TrackerName:The Actor``, ``TrackerSize:0.5,0.5,1.8`` (metres: width, depth, height), ``TrackerRole:Ref``. A marker may hold
    several roles: one ``TrackerRole`` tag each, or ``TrackerRole:Focus,Ref``; they come out as ``roles``, in ROLES order."""
    out: Dict[str, object] = {"color": index % 8} if index is not None else {}
    for tag in tags:
        head, _, value = str(tag).partition(":")
        head, value = head.strip().lower(), value.strip()
        if head == "trackershape" and value.lower() in SHAPES:
            out["shape"] = SHAPES[value.lower()]
        elif head == "trackercolor" and value.isdigit():
            out["color"] = max(0, min(7, int(value)))
        elif head == "trackeranchor" and value.lower() in ANCHORS:
            out["anchor"] = ANCHORS[value.lower()]
        elif head == "trackername" and value:
            out["name"] = value
        elif head == "trackerrole":
            named = parse_roles(value)
            if named:
                out["roles"] = tuple(r for r in ROLES if r in set(out.get("roles", ())) | set(named))  # type: ignore[arg-type]
        elif head == "trackersize":
            try:
                w, d, h = (float(p) for p in value.split(","))
                out["size"] = (w, d, h)
            except ValueError:
                pass
    return out


_OPTION_TAG_HEADS = ("trackershape", "trackercolor", "trackeranchor", "trackername", "trackersize", "trackerrole")


def with_roles_tag(tags: Iterable[str], roles: Iterable[str]) -> List[str]:
    """``tags`` with its ``TrackerRole:...`` tags replaced by one per role in ``roles`` (ROLES order; none takes them all off), and
    ``TrackerMarker`` added when there is a role (a role only means something on a marker)."""
    wanted = set(roles)
    out = [str(t) for t in tags if str(t).partition(":")[0].strip().lower() != "trackerrole"]
    named = [r for r in ROLES if r in wanted]
    if named:
        out = with_marker_tag(out)
        out.extend("TrackerRole:%s" % r.capitalize() for r in named)
    return out


def with_role_tag(tags: Iterable[str], role: str) -> List[str]:
    """``tags`` with its roles replaced by the one ``role`` (one of ROLES; "" takes them all off): ``with_roles_tag`` for one role."""
    return with_roles_tag(tags, (role,) if role else ())


def plan_role_change(level: Sequence[Tuple[object, str, Sequence[str]]], selected: Sequence[object], role: str, mode: str):
    """What to change in the tags to give or take a role on the selection (pure, so it is tested without the engine).

    ``level`` is every actor as (actor, label, tags); ``selected`` the chosen actors; ``mode`` is ``"give"`` (the role is added to
    the first selected actor, keeping its other roles, and taken off every other actor: one actor per role), ``"take"`` (the role is
    taken off the selection; ``role`` "" takes all of its roles off) or ``"toggle"`` (take it if every selected actor has it, else
    give it). Returns (edits, notes, gave): the (actor, new tags) pairs whose tags change, what is worth telling the user, and
    whether the role was given (False: taken)."""
    def roles_in(tags: Sequence[str]) -> Tuple[str, ...]:
        return tuple(parse_marker_tags(tags, 0).get("roles", ()))  # type: ignore[arg-type]

    chosen = []   # the selected actors' entries, in the order they were selected (the first one gets a given role)
    for pick in selected:
        entry = next((e for e in level if e[0] is pick or e[0] == pick), None)
        if entry is not None and entry not in chosen:
            chosen.append(entry)
    if mode == "toggle":
        mode = "take" if role and chosen and all(role in roles_in(tags) for _a, _l, tags in chosen) else "give"
    edits: List[Tuple[object, List[str]]] = []
    notes: List[str] = []
    if mode == "give" and role:
        if len(chosen) > 1:
            notes.append("A role belongs to one actor: %s has it" % chosen[0][1])
            chosen = chosen[:1]
        for actor, label, tags in level:
            if any(actor is c[0] for c in chosen):
                continue
            have = roles_in(tags)
            if role in have:
                edits.append((actor, with_roles_tag(tags, [r for r in have if r != role])))
                notes.append("%s no longer has it" % label)
        for actor, _label, tags in chosen:
            have = roles_in(tags)
            if role not in have:
                edits.append((actor, with_roles_tag(tags, set(have) | {role})))
        return edits, notes, True
    for actor, _label, tags in chosen:
        have = roles_in(tags)
        keep = [r for r in have if role and r != role]
        if len(keep) != len(have):
            edits.append((actor, with_roles_tag(tags, keep)))
    return edits, notes, False


def with_marker_tag(tags: Iterable[str]) -> List[str]:
    """``tags`` plus ``TrackerMarker`` (once), everything else untouched and in order."""
    out = [str(t) for t in tags]
    if MARKER_TAG not in out:
        out.append(MARKER_TAG)
    return out


def without_marker_tags(tags: Iterable[str]) -> List[str]:
    """``tags`` without ``TrackerMarker`` and without its option tags (``TrackerShape:...`` and so on)."""
    out = []
    for tag in (str(t) for t in tags):
        if tag == MARKER_TAG or tag.partition(":")[0].strip().lower() in _OPTION_TAG_HEADS:
            continue
        out.append(tag)
    return out


# --------------------------------------------------------------------------------------------------------------------
# Plain helpers
# --------------------------------------------------------------------------------------------------------------------

def lan_address() -> str:
    """This machine's LAN address, for the phone's Target IP (the address a UDP socket would leave from)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("10.255.255.255", 9))   # no packet is sent
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


# Live Link (the client), Live Link Camera (the controller that drives a Cine Camera) and the source plugin:
# Live Link FreeD, or Live Link OpenTrackIO (Unreal 5.6 and newer; it needs Live Link Lens, which the engine turns on).
_REQUIRED_PLUGINS = ("LiveLink", "LiveLinkCamera", "LiveLinkFreeD")
_REQUIRED_PLUGINS_OTIO = ("LiveLink", "LiveLinkCamera", "LiveLinkOpenTrackIO")


def required_plugins(cfg: "Config") -> Tuple[str, ...]:
    return _REQUIRED_PLUGINS_OTIO if cfg.protocol == PROTOCOL_OPENTRACKIO else _REQUIRED_PLUGINS


def source_name(cfg: "Config") -> str:
    return "OpenTrackIO" if cfg.protocol == PROTOCOL_OPENTRACKIO else "FreeD"


def stream_port(cfg: "Config") -> int:
    """The UDP port the phone sends to for the chosen protocol."""
    return cfg.otio_port if cfg.protocol == PROTOCOL_OPENTRACKIO else cfg.freed_port


def multicast_group(camera_id: int) -> str:
    """The OpenTrackIO spec's group for a source number (the phone's Camera ID)."""
    return "239.135.1.%d" % camera_id


def enable_plugins_in_project(project_file: str, plugins: Iterable[str] = _REQUIRED_PLUGINS) -> List[str]:
    """Turn the plugins on in the .uproject. Returns the names that were changed (a backup is written first)."""
    with open(project_file, "r", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    entries = data.setdefault("Plugins", [])
    changed: List[str] = []
    for name in plugins:
        entry = next((e for e in entries if e.get("Name") == name), None)
        if entry is None:
            entries.append({"Name": name, "Enabled": True})
            changed.append(name)
        elif not entry.get("Enabled", False):
            entry["Enabled"] = True
            changed.append(name)
    if changed:
        with open(project_file + ".bak", "w", encoding="utf-8") as backup:
            with open(project_file, "r", encoding="utf-8-sig") as original:
                backup.write(original.read())
        with open(project_file, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent="\t")
    return changed


# --------------------------------------------------------------------------------------------------------------------
# Unreal-specific: plugins, the FreeD source, the camera rig
# --------------------------------------------------------------------------------------------------------------------

_FACTORY_PATH = "/Script/LiveLinkFreeD.LiveLinkFreeDSourceFactory"
_SETTINGS_PATH = "/Script/LiveLinkFreeD.LiveLinkFreeDSourceSettings"
_OTIO_FACTORY_PATH = "/Script/LiveLinkOpenTrackIO.LiveLinkOpenTrackIOSourceFactory"
_OTIO_SETTINGS_PATH = "/Script/LiveLinkOpenTrackIO.LiveLinkOpenTrackIOSourceSettings"
_CAMERA_CONTROLLER_PATH = "/Script/LiveLinkCamera.LiveLinkCameraController"


def _plugins_ready(protocol: str = PROTOCOL_FREED) -> bool:
    factory = _OTIO_FACTORY_PATH if protocol == PROTOCOL_OPENTRACKIO else _FACTORY_PATH
    try:
        return (bool(unreal.load_class(None, factory)) and bool(unreal.load_class(None, _CAMERA_CONTROLLER_PATH))
                and hasattr(unreal, "LiveLinkComponentController"))
    except Exception:
        return False


def _console(command: str) -> None:
    unreal.SystemLibrary.execute_console_command(None, command)


def _connection_string(ip: str, port: int) -> str:
    return '(IPAddress="%s",UDPPortNumber=%d)' % (ip, port)


def freed_source_ids(port: int, probe=None) -> set:
    probe = unreal.new_object(unreal.LiveLinkPreset) if probe is None else probe
    probe.build_from_client()
    matches = set()
    for source in probe.get_editor_property("sources"):
        settings = source.get_editor_property("settings")
        if settings is not None and settings.get_class().get_name() == "LiveLinkFreeDSourceSettings":
            text = settings.get_editor_property("connection_string")
            if re.search(r"\bUDPPortNumber\s*=\s*%d\b" % port, text):
                matches.add(str(source.get_editor_property("guid")))
    return matches


def _has_freed_source(port: int) -> bool:
    return bool(freed_source_ids(port))


def ensure_freed_source(ip: str, port: int) -> str:
    """Find the FreeD source, or create it when running a headless commandlet."""
    if _has_freed_source(port):
        return "FreeD source already configured on port %d" % port
    if not _is_commandlet():
        # Unreal blocks console Set in the interactive editor and Python cannot write the protected preset fields.
        raise RuntimeError("In Live Link, choose + Source > LiveLinkFreeD Source and set IP %s, port %d."
                           % (ip, port))

    # In commandlets, populate the protected fields via console Set and verify the source was registered.
    preset = unreal.new_object(unreal.LiveLinkPreset)
    settings = unreal.new_object(unreal.load_class(None, _SETTINGS_PATH), outer=preset)
    settings.set_editor_property("connection_string", _connection_string(ip, port))
    path = settings.get_path_name()
    _console("Set LiveLinkFreeDSourceSettings Factory %s" % _FACTORY_PATH)
    _console("Set LiveLinkPreset Sources ((Guid=%s,Settings=LiveLinkFreeDSourceSettings'%s'))" % (_new_guid_text(), path))
    if not preset.add_to_client() or not _has_freed_source(port):
        raise RuntimeError("Live Link refused the source")
    return "added a FreeD source on %s:%d" % (ip, port)


def otio_subject(camera_id: int) -> str:
    """The Live Link subject the rig follows. The OpenTrackIO source is given this name instead of "Auto" (which would
    name it after the phone's camera label and source number), so the rig and the panel find it as for FreeD."""
    return "Camera %d" % camera_id


def _otio_connection_string(camera_id: int, port: int, multicast: bool) -> str:
    """The text Unreal's own source dialog stores for FLiveLinkOpenTrackIOConnectionSettings."""
    return ('(SubjectName="%s",Protocol=%s,MulticastGroup="%s",MulticastPort=%d,LocalInterface="0.0.0.0",UnicastPort=%d)'
            % (otio_subject(camera_id), "Multicast" if multicast else "Unicast", multicast_group(camera_id),
               DEFAULT_OTIO_PORT if multicast else port, port))


def otio_source_ids(port: int, camera_id: int, multicast: bool, probe=None) -> set:
    """Guids of OpenTrackIO sources that already listen the way this setup wants."""
    probe = unreal.new_object(unreal.LiveLinkPreset) if probe is None else probe
    probe.build_from_client()
    matches = set()
    kind = "Multicast" if multicast else "Unicast"
    for source in probe.get_editor_property("sources"):
        settings = source.get_editor_property("settings")
        if settings is None or settings.get_class().get_name() != "LiveLinkOpenTrackIOSourceSettings":
            continue
        text = settings.get_editor_property("connection_string")
        wanted = (re.search(r"\bProtocol\s*=\s*%s\b" % kind, text) is not None
                  and re.search(r"\bUnicastPort\s*=\s*%d\b" % port, text) is not None) if not multicast else (
            re.search(r"\bProtocol\s*=\s*Multicast\b", text) is not None
            and re.search(r'\bMulticastGroup\s*=\s*"%s"' % re.escape(multicast_group(camera_id)), text) is not None)
        if wanted:
            matches.add(str(source.get_editor_property("guid")))
    return matches


def ensure_opentrackio_source(camera_id: int, port: int, multicast: bool) -> str:
    """Find the OpenTrackIO source, or create it when running a headless commandlet."""
    where = "multicast %s:%d" % (multicast_group(camera_id), DEFAULT_OTIO_PORT) if multicast else "unicast port %d" % port
    if otio_source_ids(port, camera_id, multicast):
        return "OpenTrackIO source already configured (%s)" % where
    if not _is_commandlet():
        raise RuntimeError("In Live Link, choose + Source > OpenTrackIO Source, set Protocol %s, %s, and Subject Name \"%s\"."
                           % ("Multicast" if multicast else "Unicast",
                              "group %s" % multicast_group(camera_id) if multicast else "Unicast Port %d" % port,
                              otio_subject(camera_id)))
    preset = unreal.new_object(unreal.LiveLinkPreset)
    settings = unreal.new_object(unreal.load_class(None, _OTIO_SETTINGS_PATH), outer=preset)
    settings.set_editor_property("connection_string", _otio_connection_string(camera_id, port, multicast))
    path = settings.get_path_name()
    _console("Set LiveLinkOpenTrackIOSourceSettings Factory %s" % _OTIO_FACTORY_PATH)
    _console("Set LiveLinkPreset Sources ((Guid=%s,Settings=LiveLinkOpenTrackIOSourceSettings'%s'))" % (_new_guid_text(), path))
    if not preset.add_to_client() or not otio_source_ids(port, camera_id, multicast):
        raise RuntimeError("Live Link refused the source")
    return "added an OpenTrackIO source (%s)" % where


def ensure_source(cfg: "Config") -> str:
    if cfg.protocol == PROTOCOL_OPENTRACKIO:
        return ensure_opentrackio_source(cfg.camera_id, cfg.otio_port, cfg.otio_multicast)
    return ensure_freed_source(cfg.freed_ip, cfg.freed_port)


def source_ids(cfg: "Config", probe=None) -> set:
    if cfg.protocol == PROTOCOL_OPENTRACKIO:
        return otio_source_ids(cfg.otio_port, cfg.camera_id, cfg.otio_multicast, probe)
    return freed_source_ids(cfg.freed_port, probe)


def _new_guid_text() -> str:
    import uuid
    return uuid.uuid4().hex.upper()


def _find_actor(actors, label: str, cls=None):
    for actor in actors:
        try:
            if actor.get_actor_label() == label and (cls is None or isinstance(actor, cls)):
                return actor
        except Exception:
            continue
    return None


def ensure_rig(camera_id: int) -> Tuple[object, object, str]:
    """Origin + camera + Live Link controller in the open level. Returns (origin, camera, status line)."""
    eas = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    actors = eas.get_all_level_actors()
    notes: List[str] = []

    origin = _find_actor(actors, ORIGIN_LABEL, unreal.TargetPoint)
    if origin is None:
        origin = eas.spawn_actor_from_class(unreal.TargetPoint, unreal.Vector(0, 0, 0))
        origin.set_actor_label(ORIGIN_LABEL)
        notes.append("created %s" % ORIGIN_LABEL)

    camera = _find_actor(actors, CAMERA_LABEL, unreal.CineCameraActor)
    if camera is None:
        camera = eas.spawn_actor_from_class(unreal.CineCameraActor, unreal.Vector(0, 0, 0))
        camera.set_actor_label(CAMERA_LABEL)
        keep = unreal.AttachmentRule.KEEP_RELATIVE
        camera.attach_to_actor(origin, "", keep, keep, keep, False)
        camera.set_actor_relative_location(unreal.Vector(0, 0, 0), False, False) if hasattr(
            camera, "set_actor_relative_location") else None
        notes.append("created %s under %s" % (CAMERA_LABEL, ORIGIN_LABEL))

    controller = camera.get_component_by_class(unreal.LiveLinkComponentController)
    if controller is None:
        subsystem = unreal.get_engine_subsystem(unreal.SubobjectDataSubsystem)
        handles = subsystem.k2_gather_subobject_data_for_instance(camera)
        params = unreal.AddNewSubobjectParams(parent_handle=handles[0], new_class=unreal.LiveLinkComponentController)
        _handle, failure = subsystem.add_new_subobject(params)
        if str(failure):
            raise RuntimeError("could not add a Live Link controller: %s" % failure)
        controller = camera.get_component_by_class(unreal.LiveLinkComponentController)
        notes.append("added a Live Link Component Controller")

    subject = "Camera %d" % camera_id
    role = unreal.LiveLinkCameraRole.static_class()
    representation = unreal.LiveLinkSubjectRepresentation()
    representation.set_editor_property("subject", unreal.LiveLinkSubjectName(subject))
    representation.set_editor_property("role", role)
    # The property setter is not what builds the controllers: the component's Blueprint setter is, and Python's
    # property assignment does not call it, so call it by name.
    controller.call_method("SetSubjectRepresentation", args=(representation,))
    if hasattr(controller, "set_controlled_component"):   # not in every engine version; the controller finds the
        controller.set_controlled_component(role, camera.get_cine_camera_component())  # camera component by itself
    camera_controller = controller.get_editor_property("controller_map")[role]
    if camera_controller is None:
        raise RuntimeError("Live Link did not create a controller for the Camera role.")
    # Python can wrap this instance as LiveLinkControllerBase, so use the reflected C++ property name.
    if not camera_controller.get_editor_property("bUseCameraRange"):
        camera_controller.modify()
        camera_controller.set_editor_property("bUseCameraRange", True)
    notes.append("controller follows subject \"%s\"" % subject)
    return origin, camera, "; ".join(notes)


# --------------------------------------------------------------------------------------------------------------------
# Unreal-specific: what the buttons do
# --------------------------------------------------------------------------------------------------------------------

CommandHandler = Callable[[], Optional[str]]
_custom_commands: Dict[str, Callable[[], Optional[str]]] = {}


def register_command(name: str, handler: Callable[[], Optional[str]]) -> None:
    """Make a custom button do something: ``register_command("blackout", lambda: unreal.log("blackout"))``.
    The name is the text on the wire (Settings > OSC buttons > command). It overrides a built-in of the same name."""
    _custom_commands[name.strip()] = handler


def _sequencer():
    return unreal.LevelSequenceEditorBlueprintLibrary


def _need_sequence():
    sequence = _sequencer().get_current_level_sequence()
    if sequence is None:
        raise RuntimeError("no Level Sequence is open in Sequencer")
    return sequence


def _cmd_play() -> str:
    _need_sequence()
    _sequencer().play()
    return "playing"


def _cmd_stop() -> str:
    parts = []
    take = unreal.TakeRecorderBlueprintLibrary
    if take.is_recording():
        take.stop_recording()
        parts.append("recording stopped")
    if _sequencer().get_current_level_sequence() is not None:
        _sequencer().pause()
        parts.append("playback paused")
    return ", ".join(parts) or "nothing was running"


def _cmd_record() -> str:
    take = unreal.TakeRecorderBlueprintLibrary
    if take.is_recording():
        return "already recording"
    panel = take.open_take_recorder_panel()
    if panel is None:
        raise RuntimeError("the Take Recorder panel could not be opened (is the Take Recorder plugin on?)")
    panel.start_recording()
    return "recording started"


def _cmd_goto_start() -> str:
    sequence = _need_sequence()
    _sequencer().set_current_time(unreal.MovieSceneSequenceExtensions.get_playback_start(sequence))
    return "at the start"


def _cmd_goto_end() -> str:
    sequence = _need_sequence()
    _sequencer().set_current_time(unreal.MovieSceneSequenceExtensions.get_playback_end(sequence))
    return "at the end"


def _step(delta: int) -> Callable[[], str]:
    def run() -> str:
        _need_sequence()
        _sequencer().set_current_time(_sequencer().get_current_time() + delta)
        return "stepped %+d frame" % delta
    return run


BUILT_IN_COMMANDS: Dict[str, Callable[[], str]] = {
    "play": _cmd_play,
    "stop": _cmd_stop,
    "record": _cmd_record,
    "goto_start": _cmd_goto_start,
    "goto_end": _cmd_goto_end,
    "step_forward": _step(+1),
    "step_back": _step(-1),
}


def run_command(text: str) -> str:
    """Runs one command by name and returns a one-line result. Errors are returned, not raised."""
    handler = _custom_commands.get(text) or BUILT_IN_COMMANDS.get(text)
    if handler is None:
        return "unknown command %r (use register_command to handle it)" % text
    try:
        return str(handler() or "done")
    except Exception as exc:  # a failing button must never stop the listener
        return "failed: %s" % exc


# --------------------------------------------------------------------------------------------------------------------
# Unreal-specific: the marker sender
# --------------------------------------------------------------------------------------------------------------------

_ROLES_REV = [1]   # goes up on "Send roles to phone": the phone then gives every role back to the ones set here


def send_roles_again() -> None:
    """The phone takes every role back from the operator's choices to the tags set here, at the next send (within a second)."""
    _ROLES_REV[0] += 1


_EMPTY_LIST_SENDS = 3    # how many times (once a second) an empty key list is sent after the last marker goes


class MarkerSender:
    """Sends every tagged actor to the phone's marker link: definitions and the key list once a second, positions
    on every tick (``rate_hz``) and at least twice a second."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._origin_actor = None
        self.errors = 0
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._dest = (cfg.phone_ip, cfg.link_port)
        self._started = time.monotonic()
        self._seq = 0
        self._last_defs = 0.0
        self._last_pos = 0.0
        self._markers: List[Marker] = []
        self._actors: list = []
        self.sent = 0
        self._empty_lists = _EMPTY_LIST_SENDS   # nothing to retract until a marker has been sent

    @staticmethod
    def _box(actor):
        """(world centre, half sizes along the marker's own X / Y / Z in cm, the actor's yaw or None). An upright actor whose root
        is a primitive covering its whole bounds gives its own box and heading; anything else the box round it in world axes."""
        centre, extent = actor.get_actor_bounds(False)
        rot = actor.get_actor_rotation()
        comp = actor.root_component
        if upright(rot.pitch, rot.roll) and isinstance(comp, unreal.PrimitiveComponent):
            try:
                lo, hi = comp.get_local_bounds()
                xf = comp.get_world_transform()
                sc = xf.scale3d
                half_forward = abs(hi.x - lo.x) / 2 * abs(sc.x)
                half_right = abs(hi.y - lo.y) / 2 * abs(sc.y)
                half_up = abs(hi.z - lo.z) / 2 * abs(sc.z)
                wx, wy = turned_half_extent(half_forward, half_right, rot.yaw)
                # the root alone must account for the actor's bounds, or other components stick out of the box it gives
                if extent.x <= wx * 1.1 + 5 and extent.y <= wy * 1.1 + 5 and extent.z <= half_up * 1.1 + 5:
                    local_centre = unreal.Vector((lo.x + hi.x) / 2, (lo.y + hi.y) / 2, (lo.z + hi.z) / 2)
                    return xf.transform_location(local_centre), (half_right, half_forward, half_up), rot.yaw
            except Exception:
                pass
        return centre, (extent.y, extent.x, extent.z), None

    def _scan(self) -> None:
        eas = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        found = []
        actors = eas.get_all_level_actors()
        self._origin_actor = _find_actor(actors, ORIGIN_LABEL, unreal.TargetPoint)
        for actor in actors:
            try:
                tags = [str(t) for t in actor.tags]
            except Exception:
                continue
            if MARKER_TAG in tags:
                found.append((actor, tags))
        found.sort(key=lambda pair: pair[0].get_actor_label())
        self._actors, self._markers = [], []
        for index, (actor, tags) in enumerate(found[:_MAX_MARKERS]):
            opts = parse_marker_tags(tags, index)
            _, half, _ = self._box(actor)
            if "size" in opts:
                width, depth, height = opts["size"]  # type: ignore[misc]
            else:
                # The marker's own X is Unreal's right (the phone's X): width along the right, depth along forward.
                width, depth, height = half[0] * 2 / 100.0, half[1] * 2 / 100.0, half[2] * 2 / 100.0
            shape = opts.get("shape", 1 if max(width, depth, height) > 0.01 else 0)
            self._markers.append(Marker(
                key=actor.get_actor_label()[:32], name=str(opts.get("name", actor.get_actor_label())),
                shape=int(shape), color=int(opts["color"]),  # type: ignore[arg-type]
                width=width, depth=depth, height=max(height, 0.0), anchor=int(opts.get("anchor", 1)),  # type: ignore[arg-type]
                roles=tuple(opts.get("roles", ())),  # type: ignore[arg-type]
            ))
            self._actors.append(actor)

    def _positions(self) -> List[Tuple[float, float, float, float]]:
        origin = self._origin_actor
        xf = origin.get_actor_transform() if origin is not None else unreal.Transform()
        origin_yaw = origin.get_actor_rotation().yaw if origin is not None else 0.0
        out = []
        for actor in self._actors:
            centre, half, yaw = self._box(actor)
            base = unreal.Vector(centre.x, centre.y, centre.z - half[2])   # the middle of the base
            local = xf.inverse_transform_location(base)
            x, y, z = unreal_to_wire(local.x, local.y, local.z)
            # The marker's own X axis is the actor's right: its heading is the actor's yaw relative to the origin (a Ref with
            # "heading" turns the phone's camera with it); a box round the actor in world axes has the origin's heading.
            out.append((x, y, z, marker_heading(origin_yaw, yaw)))
        return out

    def tick(self) -> None:
        now = time.monotonic()
        if now - self._last_defs >= 1.0:
            self._last_defs = now
            try:
                self._scan()
            except Exception as exc:   # no level open yet, or it is changing: try again next second
                self._markers, self._actors = [], []
                self.errors += 1
                if self.errors == 1:
                    _warn("marker scan failed (%s); will keep trying" % exc)
            if self._markers:
                self._empty_lists = 0
                for marker in self._markers:
                    self._send(marker.definition())
                self._send(marker_list_message([m.key for m in self._markers]))
                # the roles go after the keys, so they never name a marker the phone has not heard of yet
                focus, aim, ref = marker_roles(self._markers)
                self._send(roles_message(_ROLES_REV[0], focus, aim, ref, follow_code(self.cfg.ref_follow),
                                         max(-1, min(100, int(self.cfg.look_at)))))
            elif self._empty_lists < _EMPTY_LIST_SENDS:
                # The last marker was removed: the phone forgets a marker that is not in the list (OSC_PROTOCOL.md), so say
                # "none" a few times (UDP may lose one) instead of leaving the old scene in its Live scene.
                self._empty_lists += 1
                self._send(marker_list_message([]))
        if self._markers and (now - self._last_pos >= 1.0 / self.cfg.marker_rate_hz):
            self._last_pos = now
            self._seq += 1
            micros = int((now - self._started) * 1_000_000)
            try:
                self._send(markers_message(micros, self._seq, self._positions()))
            except Exception:           # an actor was deleted between scans
                self.errors += 1

    def _send(self, packet: bytes) -> None:
        try:
            self._sock.sendto(packet, self._dest)
            self.sent += 1
        except OSError:
            pass

    def close(self, notify: bool = True) -> None:
        if notify:
            for _ in range(2):
                self._send(bye_message())
        self._sock.close()


# --------------------------------------------------------------------------------------------------------------------
# Running it
# --------------------------------------------------------------------------------------------------------------------

@dataclass
class _State:
    cfg: Config
    listener: Optional[CommandListener] = None
    markers: Optional[MarkerSender] = None
    tick_handle: object = None
    origin: object = None
    commands_run: int = 0
    last_result: str = ""
    last_press_at: float = 0.0
    recent: List[str] = field(default_factory=list)   # the last few presses, newest first


def _get_state() -> Optional[_State]:
    return getattr(unreal, STATE_ATTR, None) if unreal is not None else None


def _tick(_delta: float) -> None:
    state = _get_state()
    if state is None:
        return
    if state.listener is not None:
        for _ in range(16):   # a press and its repeats are already merged, so this is at most a few
            try:
                cmd = state.listener.queue.get_nowait()
            except queue.Empty:
                break
            result = run_command(cmd.text)
            state.commands_run += 1
            state.last_result = "%s -> %s" % (cmd.text, result)
            state.last_press_at = time.monotonic()
            state.recent = ["%s -> %s" % (cmd.text, result)] + state.recent[:4]
            _log("button '%s' (camera %d, press %d, from %s): %s" % (cmd.text, cmd.camera_id, cmd.seq, cmd.sender, result))
    if state.markers is not None:
        try:
            state.markers.tick()
        except Exception as exc:
            _error("marker sender stopped: %s" % exc)
            state.markers.close()
            state.markers = None


def stop() -> None:
    """Stops the command listener and the marker sender (the Live Link source and the rig stay)."""
    state = _get_state()
    if state is None:
        return
    if state.tick_handle is not None:
        unreal.unregister_slate_post_tick_callback(state.tick_handle)
    if state.listener is not None:
        state.listener.stop()
    if state.markers is not None:
        state.markers.close()
    setattr(unreal, STATE_ATTR, None)
    _log("stopped")


def status() -> str:
    state = _get_state()
    if state is None:
        return "not running"
    lis = state.listener
    parts = ["listening on %s:%d" % (lis.bind_ip, lis.port) if lis else "no listener",
             "%d button presses run" % state.commands_run]
    if lis:
        parts.append("%d datagrams, %d repeats dropped" % (lis.received, lis.dropped_repeats))
    if state.markers:
        parts.append("markers -> %s:%d (%d markers, %d packets)" % (
            state.markers._dest[0], state.markers._dest[1], len(state.markers._markers), state.markers.sent))
    if state.last_result:
        parts.append("last: " + state.last_result)
    return "; ".join(parts)


def status_text() -> str:
    """Diagnostics for the panel and Python console."""
    state = _get_state()
    recent = state.recent if state is not None else []
    return "\n".join([status(), *recent])


def _relax_background_throttle() -> None:
    """The editor ticks about 3 times a second while it is not the foreground window, so a button press would wait. This
    turns the 'Use Less CPU when in Background' preference off for this session only (it is not saved)."""
    try:
        _console("Set EditorPerformanceSettings bThrottleCPUWhenNotForeground False")
    except Exception:
        pass


def start(cfg: Optional[Config] = None, *, listen: bool = True) -> List[str]:
    """Runs the whole setup (see the module docstring). Returns the report lines, which are also logged."""
    if unreal is None:
        raise RuntimeError("start() runs inside the Unreal Editor")
    cfg = cfg or Config()
    report: List[str] = []

    def say(line: str) -> None:
        report.append(line)
        _log(line)

    stop()  # a re-run replaces the previous listener instead of fighting it for the port

    # 1. Plugins ------------------------------------------------------------------------------------------------
    name = source_name(cfg)
    if not _plugins_ready(cfg.protocol):
        project = unreal.Paths.get_project_file_path()
        if cfg.edit_project and project and os.path.exists(project):
            changed = enable_plugins_in_project(project, required_plugins(cfg))
            say("Plugins were off. Enabled %s in %s (a .bak copy was kept)." % (", ".join(changed) or "(already listed)", os.path.basename(project)))
        else:
            say("Plugins Live Link, Live Link Camera and Live Link %s are off. Enable them in Edit > Plugins." % name)
        say("RESTART THE EDITOR, then run this script again.")
        return report
    say("Plugins: Live Link, Live Link Camera and Live Link %s are on." % name)

    # 2. Live Link source (FreeD or OpenTrackIO) -------------------------------------------------------------------------------------------
    if cfg.build_source:
        try:
            say("Live Link: " + ensure_source(cfg))
        except Exception as exc:
            say("Live Link source unavailable: %s" % exc)

    # 3. Camera rig ---------------------------------------------------------------------------------------------
    state = _State(cfg=cfg)
    if cfg.build_rig:
        try:
            state.origin, _camera, line = ensure_rig(cfg.camera_id)
            say("Rig: " + line)
        except Exception as exc:
            say("Rig NOT built (%s). Open a level first, then run again." % exc)

    # 4. Command listener ---------------------------------------------------------------------------------------
    if listen:
        try:
            state.listener = CommandListener(cfg.osc_ip, cfg.osc_port, cfg.camera_id)
            state.listener.start()
            say("Buttons: listening for /livetracker/cmd on UDP %s:%d (camera %d)." % (cfg.osc_ip, cfg.osc_port, cfg.camera_id))
        except OSError as exc:
            state.listener = None
            say("Buttons: could not listen on port %d (%s). Is another program, or an old run, using it?" % (cfg.osc_port, exc))

    # 5. Marker sender ------------------------------------------------------------------------------------------
    if cfg.phone_ip:
        state.markers = MarkerSender(cfg)
        say("Markers: sending actors tagged '%s' to %s:%d." % (MARKER_TAG, cfg.phone_ip, cfg.link_port))

    if not cfg.allow_throttle:
        _relax_background_throttle()
    setattr(unreal, STATE_ATTR, state)
    state.tick_handle = unreal.register_slate_post_tick_callback(_tick)

    # What to type on the phone -----------------------------------------------------------------------------------
    ip = lan_address()
    if cfg.protocol == PROTOCOL_OPENTRACKIO and cfg.otio_multicast:
        say("On the phone (Settings > Stream): Protocol OpenTrackIO, Send mode Multicast, Target IP %s, Port %d, Camera ID %d, OSC port %d."
            % (multicast_group(cfg.camera_id), DEFAULT_OTIO_PORT, cfg.camera_id, cfg.osc_port))
    else:
        say("On the phone (Settings > Stream): Protocol %s, Target IP %s, Port %d, Camera ID %d, OSC port %d."
            % (name, ip, stream_port(cfg), cfg.camera_id, cfg.osc_port))
    if not cfg.phone_ip:
        say("Markers are off. Re-run with --phone-ip <the phone's address> and turn on Settings > Stream > Scene link.")
    return report


# --------------------------------------------------------------------------------------------------------------------
# Settings file, menu and auto-start (the plugin form of this script: see init_unreal.py)
# --------------------------------------------------------------------------------------------------------------------

def default_settings_path() -> str:
    """``<Project>/Saved/LiveTracker/settings.json``: yours to edit; Start / Restart in the menu re-reads it."""
    if unreal is not None:
        base = unreal.Paths.convert_relative_path_to_full(unreal.Paths.project_saved_dir())
    else:
        base = os.path.join(os.path.expanduser("~"), ".livetracker")
    return os.path.normpath(os.path.join(base, "LiveTracker", "settings.json"))


def load_settings(path: Optional[str] = None) -> Tuple[Config, bool]:
    """The saved Config and whether to auto-start. A missing file, or a value of the wrong type, gives the default."""
    cfg, auto = Config(), True
    try:
        with open(path or default_settings_path(), "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return cfg, auto
    if not isinstance(data, dict):
        return cfg, auto
    if isinstance(data.get("auto_start"), bool):
        auto = data["auto_start"]
    for f in fields(Config):
        if f.name not in data:
            continue
        value, default = data[f.name], getattr(cfg, f.name)
        if isinstance(default, bool):
            ok = isinstance(value, bool)
        elif isinstance(default, (int, float)):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            value = type(default)(value) if ok else value
        else:
            ok = isinstance(value, str)
        if ok:
            setattr(cfg, f.name, value)
    return cfg, auto


def save_settings(cfg: Config, auto_start: bool, path: Optional[str] = None) -> str:
    target = path or default_settings_path()
    directory = os.path.dirname(os.path.abspath(target))
    os.makedirs(directory, exist_ok=True)
    data = {"auto_start": auto_start}
    data.update(asdict(cfg))
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as handle:
            temporary_path = handle.name
            json.dump(data, handle, indent=2)
        os.replace(temporary_path, target)
        temporary_path = None
    finally:
        if temporary_path is not None:
            os.unlink(temporary_path)
    return target


def _dialog(title: str, text: str) -> None:
    _log(text.replace("\n", " | "))
    try:
        unreal.EditorDialog.show_message(unreal.Text(title), unreal.Text(text), unreal.AppMsgType.OK)
    except Exception:   # no UI (a commandlet): the log line above is all there is
        pass


_SETTINGS_WIDGET = "/CameraMotionLink/Editor/CameraLinkSettings.CameraLinkSettings"
_bound_settings_widget = None
_bound_panel = None


def _marker_endpoint(address: str, port_text: str) -> Tuple[str, int]:
    address = address.strip()
    if address:
        try:
            address = str(ipaddress.IPv4Address(address))
        except ipaddress.AddressValueError:
            raise ValueError("Enter the phone's IPv4 address, without a port.") from None
    port_text = port_text.strip()
    if not re.fullmatch(r"[0-9]{1,5}", port_text) or not 1 <= int(port_text) <= 65535:
        raise ValueError("Enter a marker link port from 1 to 65535.")
    return address, int(port_text)


def set_command_listener(enabled: bool) -> None:
    """Change only the OSC command listener, leaving camera tracking and marker sending active."""
    state = _get_state()
    if not enabled:
        if state is not None and state.listener is not None:
            state.listener.stop()
            state.listener = None
        return

    state = state or _State(cfg=load_settings()[0])
    if state.listener is not None:
        return
    cfg = state.cfg
    listener = CommandListener(cfg.osc_ip, cfg.osc_port, cfg.camera_id)
    try:
        listener.start()
        if state.tick_handle is None:
            state.tick_handle = unreal.register_slate_post_tick_callback(_tick)
    except Exception:
        listener.stop()
        raise
    state.listener = listener
    setattr(unreal, STATE_ATTR, state)


def apply_panel_settings(freed_port: str, osc_port: str, camera_id: str,
                         phone_ip: str, link_port: str, auto_start: bool,
                         protocol: str = "", multicast: Optional[bool] = None) -> None:
    """``freed_port`` is the stream port of the chosen protocol: the FreeD port, or the OpenTrackIO unicast port."""
    def number(value: str, label: str, minimum: int, maximum: int) -> int:
        value = value.strip()
        if not re.fullmatch(r"[0-9]{1,5}", value) or not minimum <= int(value) <= maximum:
            raise ValueError("Enter %s from %d to %d." % (label, minimum, maximum))
        return int(value)

    address, port = _marker_endpoint(phone_ip, link_port)
    protocol = protocol or load_settings()[0].protocol
    if protocol not in (PROTOCOL_FREED, PROTOCOL_OPENTRACKIO):
        raise ValueError("Choose FreeD or OpenTrackIO.")
    stream = number(freed_port, "a %s port" % ("UDP" if protocol == PROTOCOL_OPENTRACKIO else "FreeD"), 1, 65535)
    changes = dict(protocol=protocol, osc_port=number(osc_port, "an OSC command port", 1, 65535),
                   camera_id=number(camera_id, "a camera ID", 0, 255), phone_ip=address, link_port=port)
    if protocol == PROTOCOL_OPENTRACKIO:
        changes["otio_port"] = stream
        if multicast is not None:
            changes["otio_multicast"] = bool(multicast)
    else:
        changes["freed_port"] = stream
    saved = replace(load_settings()[0], **changes)
    state = _get_state() or _State(cfg=saved)
    live = replace(state.cfg, **changes)
    old_listener, old_sender = state.listener, state.markers
    listener, sender, tick_handle = old_listener, old_sender, None
    try:
        if old_listener is not None and live.osc_port != old_listener.port:
            listener = CommandListener(live.osc_ip, live.osc_port, live.camera_id)
            listener.start()
        if not address:
            sender = None
        elif old_sender is None or (address, port) != (state.cfg.phone_ip, state.cfg.link_port):
            sender = MarkerSender(live)
        if (listener is not None or sender is not None) and state.tick_handle is None:
            tick_handle = unreal.register_slate_post_tick_callback(_tick)
        save_settings(saved, auto_start)
    except Exception:
        if tick_handle is not None:
            unreal.unregister_slate_post_tick_callback(tick_handle)
        if listener is not None and listener is not old_listener:
            listener.stop()
        if sender is not None and sender is not old_sender:
            sender.close(notify=False)
        raise

    if old_listener is not None and listener is not old_listener:
        old_listener.stop()
    if listener is not None and listener.camera_id != live.camera_id:
        listener.camera_id = live.camera_id
    if old_sender is not None and sender is not old_sender:
        old_sender.close()
    state.cfg, state.listener, state.markers = live, listener, sender
    if tick_handle is not None:
        state.tick_handle = tick_handle
    if state.tick_handle is not None or _get_state() is not None:
        setattr(unreal, STATE_ATTR, state)


def _bind_widget_event(control, event: str, callback: Callable):
    delegate = control.get_editor_property(event)
    delegate.clear()
    delegate.add_callable(callback)
    return delegate


_PANEL_MARKER_OPTIONS = (
    ("ShapePicker", "TrackerShape", {"Auto": None, "Box": "box", "Sphere": "sphere", "Capsule": "capsule", "Point": "point"}),
    ("ColorPicker", "TrackerColor", {"Auto": None, **{name: str(index) for index, name in enumerate(
        ("Orange", "Blue", "Green", "Purple", "Yellow", "Red", "White", "Teal"))}}),
    ("AnchorPicker", "TrackerAnchor", {"Auto": None, "Base": "base", "Centre": "centre", "Top": "top"}),
)


def _marker_property_tags(tags: Sequence[str], choices: Sequence[str], dimensions: Sequence[str]) -> List[str]:
    overrides = {head: options[choice] for (_, head, options), choice in zip(_PANEL_MARKER_OPTIONS, choices)}
    if any(dimensions):
        try:
            sizes = [float(value) for value in dimensions]
        except ValueError:
            raise ValueError("Enter a positive width, depth and height, or leave all three blank for Auto.") from None
        if not all(0 < size <= 3.4e38 for size in sizes):
            raise ValueError("Width, depth and height must be positive, finite values in metres.")
        overrides["TrackerSize"] = ",".join(str(size) for size in sizes)
    else:
        overrides["TrackerSize"] = None
    replaced = {head.lower() for head in overrides}
    result = [tag for tag in tags if tag.partition(":")[0].strip().lower() not in replaced]
    result.extend("%s:%s" % (head, value) for head, value in overrides.items() if value is not None)
    return result


def _panel_asset():
    asset = unreal.load_asset(_SETTINGS_WIDGET)
    if asset is None:
        raise RuntimeError("The Camera Motion Link panel asset could not be loaded.")
    defaults = unreal.get_default_object(asset.generated_class())
    defaults.set_editor_property("tab_display_name", unreal.Text("Camera Motion Link"))
    return asset


def _bind_current_settings_widget(widget) -> None:
    global _bound_settings_widget, _bound_panel
    if widget == _bound_settings_widget:
        return
    panel = None
    if widget is not None:
        from camera_link_panel import CameraLinkPanel
        panel = CameraLinkPanel(widget)
    _bound_settings_widget, _bound_panel = widget, panel


def _watch_settings_tab() -> None:
    asset = _panel_asset()
    subsystem = unreal.get_editor_subsystem(unreal.EditorUtilitySubsystem)
    last_check = 0.0
    last_error = None

    def check(_delta: float) -> None:
        nonlocal last_check, last_error
        now = time.monotonic()
        if now - last_check < 0.5:
            return
        last_check = now
        try:
            # A map change or editor layout restore can create a new widget.
            _bind_current_settings_widget(subsystem.find_utility_widget_from_blueprint(asset))
            if _bound_panel is not None:
                _bound_panel.refresh()
            last_error = None
        except Exception as exc:
            if str(exc) != last_error:
                last_error = str(exc)
                _warn("Could not update the Camera Motion Link panel: %s" % exc)

    unreal.register_slate_post_tick_callback(check)


def menu_settings() -> None:
    try:
        asset = _panel_asset()
        subsystem = unreal.get_editor_subsystem(unreal.EditorUtilitySubsystem)
        widget = subsystem.spawn_and_register_tab(asset)
        if widget is None:
            raise RuntimeError("Unreal could not open the Camera Motion Link tab.")
        _bind_current_settings_widget(widget)
    except Exception as exc:
        _dialog("Camera Motion Link", str(exc))


def menu_open_settings() -> None:
    path = default_settings_path()
    try:
        if not os.path.exists(path):
            save_settings(Config(), True, path)
        if sys.platform == "win32":
            notepad = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "notepad.exe")
            command = [notepad, path]
        elif sys.platform == "darwin":
            command = ["open", "-t", path]
        else:
            command = ["xdg-open", path]
        subprocess.Popen(command)
    except OSError as exc:
        _dialog("Camera Link - Open settings file", "Could not open settings:\n%s\n\n%s" % (path, exc))


def _transaction(label: str):
    """An undoable step (Ctrl+Z) when the engine offers one; a no-op context otherwise."""
    import contextlib
    try:
        return unreal.ScopedEditorTransaction(label)
    except Exception:
        return contextlib.nullcontext()


def _set_actor_tags(actor, tags: Sequence[str]) -> None:
    actor.modify()
    actor.set_editor_property("tags", [unreal.Name(t) for t in tags])


def tag_selection(add: bool, actors: Optional[Sequence] = None) -> Tuple[List[str], List[str]]:
    """Adds ``TrackerMarker`` to (or removes it, with its option tags, from) the selected actors, as one undo step.
    ``actors`` replaces the editor's selection (used by tests). Returns (labels changed, notes about what was skipped
    or is worth knowing)."""
    eas = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    selected = list(actors) if actors is not None else list(eas.get_selected_level_actors())
    changed: List[str] = []
    notes: List[str] = []
    if not selected:
        return changed, ["Nothing is selected: select actors in the level (or the Outliner) first."]
    with _transaction("Mark actors for the phone" if add else "Unmark actors for the phone"):
        for actor in selected:
            label = actor.get_actor_label()
            if label in (ORIGIN_LABEL, CAMERA_LABEL):
                notes.append("%s is the camera rig: skipped" % label)
                continue
            before = [str(t) for t in actor.get_editor_property("tags")]
            after = with_marker_tag(before) if add else without_marker_tags(before)
            if after != before:
                _set_actor_tags(actor, after)
                changed.append(label)
    if add:
        labels = [a.get_actor_label() for a in eas.get_all_level_actors()
                  if MARKER_TAG in [str(t) for t in a.get_editor_property("tags")]]
        if len(labels) > _MAX_MARKERS:
            notes.append("%d actors are marked but the phone shows %d: the rest are not sent"
                         % (len(labels), _MAX_MARKERS))
        duplicates = sorted({l for l in labels if labels.count(l) > 1})
        if duplicates:
            notes.append("Same name on several marked actors (%s): a marker's key is its name, so rename them"
                         % ", ".join(duplicates))
        if any(len(l) > 32 for l in labels):
            notes.append("A name longer than 32 characters is cut to 32 for the phone")
    return changed, notes


def _marker_report(verb: str, changed: List[str], notes: List[str]) -> str:
    if changed:
        shown = ", ".join(changed[:8]) + (" and %d more" % (len(changed) - 8) if len(changed) > 8 else "")
        lines = ["%s %d actor%s: %s" % (verb, len(changed), "" if len(changed) == 1 else "s", shown)]
    else:
        lines = ["No actor was changed."]
    return "\n".join(lines + notes)


def change_roles_on_selection(role: str, mode: str, actors: Optional[Sequence] = None) -> Tuple[List[str], List[str], bool]:
    """Gives or takes a Focus, Aim or Ref role on the selected actors as one undo step (see ``plan_role_change`` for the modes):
    one actor per role, any combination of roles on an actor. ``actors`` replaces the editor's selection (tests). Returns (labels
    changed, notes, whether the role was given)."""
    eas = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    selected = list(actors) if actors is not None else list(eas.get_selected_level_actors())
    selected = [a for a in selected if a.get_actor_label() not in (ORIGIN_LABEL, CAMERA_LABEL)]
    if not selected:
        return [], ["Nothing is selected: select an actor in the level (or the Outliner) first."], True
    level = [(a, a.get_actor_label(), [str(t) for t in a.get_editor_property("tags")]) for a in eas.get_all_level_actors()]
    edits, notes, gave = plan_role_change(level, selected, role, mode)
    changed: List[str] = []
    label = "Clear marker roles" if not role else ("Toggle marker role" if mode == "toggle" else "Set marker role")
    with _transaction(label):
        for actor, tags in edits:
            _set_actor_tags(actor, tags)
            if any(actor is a or actor == a for a in selected):
                changed.append(actor.get_actor_label())
    return changed, notes, gave


def set_role_on_selection(role: str, actors: Optional[Sequence] = None) -> Tuple[List[str], List[str]]:
    """Gives the selected actor the Focus, Aim or Ref role in addition to any it has (``role`` "" takes all of its roles off the
    selection), as one undo step. One actor per role: the role is taken off every other actor."""
    changed, notes, _gave = change_roles_on_selection(role, "give" if role else "take", actors)
    return changed, notes


def toggle_role_on_selection(role: str, actors: Optional[Sequence] = None) -> Tuple[List[str], List[str], bool]:
    """Takes the role off the selected actors if every one has it, else gives it to the first (one actor per role). Other roles on
    the actor stay. Returns (labels changed, notes, whether the role was given)."""
    return change_roles_on_selection(role, "toggle", actors)


_MENU_OWNER = "CameraMotionLink"
def install_menu(window_menu) -> None:
    entry = unreal.ToolMenuEntry(name="CameraMotionLink.OpenPanel", type=unreal.MultiBlockType.MENU_ENTRY)
    entry.set_label("Camera Motion Link")
    entry.set_tool_tip("Open camera setup, scene markers and settings")
    entry.set_string_command(unreal.ToolMenuStringCommandType.PYTHON, "",
                             "import livetracker_setup as _lt; _lt.menu_settings()")
    window_menu.add_menu_entry("CameraMotionLink", entry)


def _install_menu_when_ready() -> None:
    """The level editor's menu bar does not exist yet while init_unreal.py runs: wait for it, a tick at a time."""
    ticks = [0]
    handle: List[object] = [None]

    def attempt(_delta: float) -> None:
        ticks[0] += 1
        menus = unreal.ToolMenus.get()
        main = menus.find_menu("LevelEditor.MainMenu.Window")
        if main is None and ticks[0] < 1200:
            return
        unreal.unregister_slate_post_tick_callback(handle[0])
        if main is None:
            _warn("the Camera Motion Link Window entry could not be added (no Window menu)")
            return
        try:
            install_menu(main)
            _watch_settings_tab()
            if hasattr(menus, "refresh_all_widgets"):
                menus.refresh_all_widgets()
        except Exception as exc:
            _warn("the Camera Motion Link Window entry could not be added: %s" % exc)

    handle[0] = unreal.register_slate_post_tick_callback(attempt)


def _is_commandlet() -> bool:
    try:
        return "-run=" in unreal.SystemLibrary.get_command_line().lower()
    except Exception:
        return False


def autostart() -> None:
    """Install the panel and start configured marker and command services."""
    if unreal is None or _is_commandlet():
        return          # not an interactive editor (cooking, a build agent, a test run)
    if getattr(unreal, _EDITOR_STARTED_ATTR, False):
        return
    cfg, auto = load_settings()
    if not os.path.exists(default_settings_path()):
        try:
            save_settings(cfg, auto)
        except OSError:
            pass
    _install_menu_when_ready()
    cfg.build_rig = False       # The panel can create the rig once the requested level is open.
    cfg.build_source = False    # The editor's Live Link window owns interactive source creation.
    cfg.edit_project = False    # The plugin declares the dependencies it needs.
    for line in start(cfg, listen=auto):
        _log(line)
    setattr(unreal, _EDITOR_STARTED_ATTR, True)


# --------------------------------------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------------------------------------

def _parse(argv: Sequence[str], base: Optional[Config] = None) -> Tuple[Config, bool]:
    """Options override ``base`` (the settings file in the editor; the built-in defaults otherwise)."""
    parser = argparse.ArgumentParser(prog="livetracker_setup.py", description="Camera Motion Link setup for Unreal Engine")
    parser.add_argument("--freed-port", type=int)
    parser.add_argument("--protocol", choices=(PROTOCOL_FREED, PROTOCOL_OPENTRACKIO), help="the Live Link source to set up")
    parser.add_argument("--otio-port", type=int, help="OpenTrackIO unicast port (default 55555)")
    parser.add_argument("--otio-multicast", action="store_true", help="OpenTrackIO: join 239.135.1.<camera id>")
    parser.add_argument("--freed-ip", help="address the FreeD source listens on (0.0.0.0 = any)")
    parser.add_argument("--osc-port", type=int, help="the phone's OSC port (button commands)")
    parser.add_argument("--osc-ip")
    parser.add_argument("--camera-id", type=int)
    parser.add_argument("--phone-ip", help="send tagged actors to this phone as markers")
    parser.add_argument("--link-port", type=int)
    parser.add_argument("--no-edit-project", action="store_true", help="do not enable plugins in the .uproject")
    parser.add_argument("--no-rig", action="store_true")
    parser.add_argument("--no-source", action="store_true")
    parser.add_argument("--allow-throttle", action="store_true", help="keep 'Use Less CPU when in Background' on")
    parser.add_argument("--stop", action="store_true", help="stop a running listener / marker sender and exit")
    # Unknown options are ignored, so an old command line with --space-scale (the setting is gone: markers do not use it) still runs.
    args, _unknown = parser.parse_known_args(list(argv))
    cfg = base or Config()
    for name in ("protocol", "otio_port", "freed_ip", "freed_port", "osc_ip", "osc_port", "camera_id", "phone_ip", "link_port"):
        value = getattr(args, name)
        if value is not None:
            setattr(cfg, name, value)
    if args.otio_multicast:
        cfg.otio_multicast = True
    if args.no_edit_project:
        cfg.edit_project = False
    if args.allow_throttle:
        cfg.allow_throttle = True
    if args.no_rig:
        cfg.build_rig = False
    if args.no_source:
        cfg.build_source = False
    return cfg, args.stop


def main(argv: Optional[Sequence[str]] = None) -> None:
    base = load_settings()[0] if unreal is not None else None
    cfg, stop_only = _parse(sys.argv[1:] if argv is None else argv, base)
    if stop_only:
        stop()
        return
    start(cfg)


if unreal is not None and __name__ == "__main__":
    main()
