# /// script
# requires-python = ">=3.10"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "OpenCreator Send"
# description = "Print setup for the Creator 5 / 5 Pro on OpenCreator CFW: map filaments to AFC lanes and set print start options and timelapse for one print."
# author = "OpenCreator"
# version = "0.1.0"
# ///
import json
import os
import re
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

try:
    import orca
except ImportError:
    orca = None

MAX_JOB_BYTES = 1024 * 1024 * 1024
WINDOW_BYTES = 65536  # how much of each end of a file the firmware reads
TOOL_COUNT = 4
FRAME_COMMAND = "TIMELAPSE_TAKE_FRAME"
NOTE = "; OpenCreator Send: options for this print"
# switch, C5_PRINT_START parameter, label
OPTIONS = (
    ("flow_calibration", "FLOW_CALIBRATION", "Flow calibration"),
    ("purge", "PURGE", "Purge into bucket"),
    ("purge_line", "PURGE_LINE", "Purge line"),
    ("purge_line_all_tools", "PURGE_LINE_ALL_TOOLS", "Purge line for every tool"),
    ("bed_leveling", "BED_LEVELING", "Bed leveling"),
    ("host_pressure_advance", "HOST_PRESSURE_ADVANCE", "Host pressure advance"),
)
BUSY_STATES = {"printing", "paused"}


class SetupError(RuntimeError):
    pass


def log(message):
    """opencreator_send.log, next to the plugin. Orca's own log leaves this out by default."""
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "opencreator_send.log")
        if os.path.exists(path) and os.path.getsize(path) > 1024 * 1024:
            os.remove(path)
        with open(path, "a", encoding="utf-8") as out:
            out.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except OSError:
        pass


# --- remembered preferences (per printer)


class Prefs:
    """Remembers the last-used timelapse and option switches per printer address,
    in opencreator_send.prefs.json next to the plugin. Last send wins."""
    def __init__(self, address):
        self.address = address or ""
        self.path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "opencreator_send.prefs.json")
        self.data = {}
        try:
            with open(self.path, encoding="utf-8") as stream:
                self.data = json.load(stream).get(self.address, {})
        except (OSError, ValueError):
            self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def save(self, **values):
        self.data.update(values)
        try:
            existing = {}
            with open(self.path, encoding="utf-8") as stream:
                existing = json.load(stream)
        except (OSError, ValueError):
            pass
        existing[self.address] = self.data
        try:
            with open(self.path, "w", encoding="utf-8") as stream:
                json.dump(existing, stream, indent=1)
        except OSError:
            pass


# --- the file


def _slot_list(key, *sources):
    for source in sources:
        found = None
        for found in re.finditer(r"^[ \t]*;[ \t]*" + key + r"[ \t]*=[ \t]*([^\r\n]*)", source, re.M):
            pass
        if found:
            values = []
            for value in found.group(1).split(","):
                try:
                    values.append(float(value))
                except ValueError:
                    values.append(0.0)
            return values
    return []


def start_command(header, footer=""):
    """The C5_PRINT_START the firmware would generate for this file. It has to stay
    in step with creator5_start_command in Kalico's virtual_sdcard.py."""
    tool = 0
    tool_seen = False
    hotend = bed = preheat = first_layer = chamber = None
    for raw in header.splitlines():
        meta = re.match(r"^\s*;\s*first_layer_height\s*=\s*([0-9.]+)", raw, re.I)
        if meta and first_layer is None:
            first_layer = float(meta.group(1))
        line = raw.split(";", 1)[0].strip()
        match = re.match(r"^T([0-3])(?:\s|$)", line, re.I)
        if match and not tool_seen:
            tool, tool_seen = int(match.group(1)), True
        match = re.match(r"^AFC_SELECT_TOOL\s+TOOL=extruder([0-3]?)\b", line, re.I)
        if match and not tool_seen:
            tool, tool_seen = int(match.group(1) or 0), True
        match = re.match(r"^M(104|109|140|190)\b.*?\bS\s*([0-9.]+)", line, re.I)
        if match and match.group(1) in ("104", "109"):
            value = float(match.group(2))
            if value > 0:
                if match.group(1) == "109" and hotend is None:
                    hotend = value
                elif match.group(1) == "104" and preheat is None:
                    preheat = value
        elif match and bed is None and match.group(1) in ("140", "190"):
            value = float(match.group(2))
            if value > 0:
                bed = value
        match = re.match(r"^M(141|191)\b.*?\bS\s*([0-9.]+)", line, re.I)
        if match and chamber is None and float(match.group(2)) > 0:
            chamber = float(match.group(2))
    if hotend is None:
        hotend = preheat
    material_header = header
    if len(header) >= WINDOW_BYTES and not header.endswith(("\n", "\r")):
        material_header = header.rpartition("\n")[0]
    # Fall back to Orca's per-filament first-layer nozzle temperatures in the
    # footer instead of erroring when there's no M104/M109 in the start G-code.
    if hotend is None:
        temps = _slot_list(r"nozzle_temperature_initial_layer", footer, material_header)
        if tool < len(temps) and temps[tool] > 0:
            hotend = temps[tool]
    if hotend is None:
        raise SetupError("No hotend temperature found near the start of the G-code.")
    materials = ()
    for source in (footer, material_header):
        found = None
        for found in re.finditer(r"^[ \t]*;[ \t]*filament_type[ \t]*=[ \t]*([^\r\n]*)", source, re.M):
            pass
        if found:
            materials = found.group(1).split(";", 4)
            break
    command = "C5_PRINT_START TOOL=%d HOTEND=%g BED=%g" % (tool, hotend, bed or 0.0)
    if first_layer is not None:
        command += " FIRST_LAYER_HEIGHT=%g" % first_layer
    for index in range(TOOL_COUNT):
        material = "UNKNOWN"
        if index < len(materials):
            value = materials[index].strip()
            if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                value = value[1:-1].strip()
            if re.fullmatch(r"[A-Za-z0-9+_./-]+", value):
                material = value.upper()
        command += " MATERIAL%d=%s" % (index, material)
    used = _slot_list(r"filament used \[mm\]", footer, material_header)
    tools = [index for index, value in enumerate(used[:TOOL_COUNT]) if value > 0]
    if tools:
        command += " USED_TOOLS=%s" % ",".join(map(str, tools))
    temps = _slot_list(r"nozzle_temperature_initial_layer", footer, material_header)
    for index in tools:
        if index != tool and index < len(temps) and temps[index] > 0:
            command += " HOTEND%d=%g" % (index, temps[index])
    idle = _slot_list(r"idle_temperature", footer, material_header)
    for index, value in enumerate(idle[:TOOL_COUNT]):
        if value > 0:
            command += " IDLE%d=%g" % (index, value)
    if chamber is None:
        temps = _slot_list(r"chamber_temperature", footer, material_header)
        active = _slot_list(r"activate_chamber_temp_control", footer, material_header)
        chamber = max([temps[index] for index in (tools or [tool])
                       if index < len(temps) and (index >= len(active) or active[index] > 0)] or [0.0])
    if chamber > 0:
        command += " CHAMBER=%g" % chamber
    return command


def with_parameters(command, overrides):
    for name, value in overrides.items():
        command = re.sub(r"\s+" + name + r"=\S+", "", command, flags=re.I)
        command += " %s=%d" % (name, value)
    return command


def read_ends(path):
    with open(path, "rb") as stream:
        header = stream.read(WINDOW_BYTES).decode("utf-8", "replace")
        size = os.path.getsize(path)
        offset = max(0, size - WINDOW_BYTES)
        stream.seek(max(0, offset - 1))
        at_line_start = not offset or stream.read(1) == b"\n"
        footer = stream.read(WINDOW_BYTES).decode("utf-8", "replace")
    if not at_line_start:
        footer = footer.partition("\n")[2]
    return header, footer


def _split_list(value, separator=None):
    if value is None:
        return []
    parts = value.split(separator) if separator else re.split(r"[;,]", value)
    return [part.strip().strip("\"'") for part in parts]


def _number(values, index):
    try:
        return float(values[index])
    except (IndexError, ValueError):
        return 0.0


def read_job(path, name=""):
    """What the setup window shows, from the slicer's comments in the working file."""
    if os.path.getsize(path) > MAX_JOB_BYTES:
        raise SetupError("The G-code is too large to set up.")
    stats = {}
    tool_lines = set()
    has_frames = False
    layer_marks = 0
    thumbnail, thumb_area, collecting, area = None, 0, None, 0
    with open(path, "r", encoding="utf-8", errors="replace") as stream:
        for line in stream:
            text = line.strip()
            if not text:
                continue
            if text[0] != ";":
                upper = text.split(";", 1)[0].strip().upper()
                if upper == FRAME_COMMAND:
                    has_frames = True
                else:
                    match = re.match(r"^T([0-9]+)$", upper)
                    if match:
                        tool_lines.add(int(match.group(1)))
                continue
            begin = re.match(r"^;\s*thumbnail begin (\d+)[x ](\d+)", text)
            if begin:
                area = int(begin.group(1)) * int(begin.group(2))
                collecting = [] if area > thumb_area else None
                continue
            if re.match(r"^;\s*thumbnail end", text):
                if collecting is not None:
                    thumbnail, thumb_area = "".join(collecting), area
                collecting = None
                continue
            if collecting is not None:
                collecting.append(text[1:].strip())
                continue
            if re.match(r"^;\s*(?:LAYER_CHANGE|CHANGE_LAYER)\s*$", text):
                layer_marks += 1
            match = re.match(r"^;\s*([^=]{1,80}?)\s*=\s*(.*)$", text)
            if match:
                stats[match.group(1)] = match.group(2).strip()
    types = _split_list(stats.get("filament_type"), ";")
    colours = _split_list(stats.get("filament_colour") or stats.get("extruder_colour"), ";")
    lengths = _split_list(stats.get("filament used [mm]"), ",")
    grams = _split_list(stats.get("filament used [g]"), ",")
    used = [i for i in range(len(lengths)) if _number(lengths, i) > 0] or sorted(tool_lines) or [0]
    tools = [{
        "tool": i,
        "material": types[i] if i < len(types) else "",
        "colour": colours[i] if i < len(colours) else "",
        "grams": _number(grams, i),
    } for i in used if i < TOOL_COUNT]
    return {
        "name": name or os.path.basename(path),
        "tools": tools,
        "time": stats.get("estimated printing time (normal mode)") or stats.get("model printing time") or "",
        "thumbnail": thumbnail,
        "has_frames": has_frames,
        "layer_marks": layer_marks,
    }


def rewrite_job(source, target, overrides, timelapse):
    """Copies source to target with the print's start options, adding (timelapse True)
    or removing (False) the layer frames. None leaves frames as they are."""
    header, footer = read_ends(source)
    explicit = re.search(r"^\s*C5_PRINT_START\b", header, re.I | re.M) is not None
    prefix = None
    if overrides and not explicit:
        prefix = NOTE + "\n" + with_parameters(start_command(header, footer), overrides) + "\n"
    mark = None
    if timelapse:
        mark = b";LAYER_CHANGE" if re.search(rb"^;\s*LAYER_CHANGE\s*$", _all_marks(source), re.M) else b"; CHANGE_LAYER"
    edit_start = bool(overrides and explicit)
    with open(source, "rb") as reader, open(target, "wb") as writer:
        if prefix:
            writer.write(prefix.encode())
        for line in reader:
            stripped = line.strip()
            if edit_start and re.match(rb"^C5_PRINT_START\b", stripped, re.I):
                edit_start = False
                ending = line[len(line.rstrip(b"\r\n")):]
                line = with_parameters(stripped.decode("utf-8", "replace"), overrides).encode() + ending
            elif timelapse is False and stripped.split(b";", 1)[0].strip().upper() == FRAME_COMMAND.encode():
                continue
            elif mark and re.sub(rb"\s", b"", stripped) == re.sub(rb"\s", b"", mark):
                writer.write(FRAME_COMMAND.encode() + (b"\r\n" if line.endswith(b"\r\n") else b"\n"))
            writer.write(line)


def _all_marks(path):
    found = []
    with open(path, "rb") as reader:
        for line in reader:
            if line.startswith(b";") and b"CHANGE" in line and len(line) < 40:
                found.append(line.strip())
    return b"\n".join(found)


def replace_contents(path, prepared):
    """Orca keeps using this path, so it's written over rather than swapped."""
    with open(path, "rb") as source:
        original = source.read()
    with open(prepared, "rb") as source:
        replacement = source.read()
    with open(path, "r+b") as target:
        try:
            target.write(replacement)
            target.truncate()
        except OSError:
            target.seek(0)
            target.write(original)
            target.truncate()
            raise


# --- the printer


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # the API key stays with this host
        return None


class Moonraker:
    def __init__(self, address, api_key=""):
        address = address.strip().strip('"').rstrip("/")
        if "://" not in address:
            address = "http://" + address
        parts = urllib.parse.urlsplit(address)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise SetupError("The printer address isn't valid: " + address)
        self.base = address
        self.api_key = api_key.strip()
        self.opener = urllib.request.build_opener(_NoRedirect)

    def _call(self, path, body=None, timeout=6):
        request = urllib.request.Request(self.base + path, method="POST" if body is not None else "GET")
        if self.api_key:
            request.add_header("X-Api-Key", self.api_key)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            request.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(request, data, timeout=timeout) as response:
                return json.loads(response.read().decode()).get("result")
        except urllib.error.HTTPError as error:
            detail = ""
            try:
                detail = json.loads(error.read().decode())["error"]["message"]
            except (ValueError, KeyError, TypeError):
                pass
            raise SetupError(detail or "The printer answered HTTP %d." % error.code)
        except (OSError, ValueError) as error:
            raise SetupError("Can't reach the printer: %s" % error)

    def query(self, names):
        path = "/printer/objects/query?" + "&".join(urllib.parse.quote(name) for name in names)
        return self._call(path)["status"]

    def script(self, lines):
        if lines:
            self._call("/printer/gcode/script", {"script": "\n".join(lines)}, timeout=30)

    def timelapse(self):
        try:
            return self._call("/machine/timelapse/settings")
        except SetupError:
            return None

    def queues_uploads(self):
        try:
            config = self._call("/server/config")["config"]
            return bool(config["file_manager"]["queue_gcode_uploads"])
        except (SetupError, KeyError, TypeError):
            return False

    def enable_timelapse(self):
        self._call("/machine/timelapse/settings?enabled=True&mode=layermacro", {})

    def snapshot(self):
        objects = self._call("/printer/objects/list")["objects"]
        pins = {switch: "output_pin " + switch for switch, _, _ in OPTIONS if "output_pin " + switch in objects}
        wanted = ["webhooks", "print_stats", "idle_timeout", "AFC"]
        status = self.query([name for name in wanted if name in objects] + list(pins.values()))
        afc = status.get("AFC")
        lanes = []
        if afc:
            names = {}
            for lane in afc.get("lanes") or []:
                for prefix in ("AFC_lane ", "AFC_stepper "):
                    if prefix + lane in objects:
                        names[lane] = prefix + lane
                        break
            details = self.query(list(names.values())) if names else {}
            for lane, obj in names.items():
                info = details.get(obj) or {}
                maps = info.get("map") or []
                lanes.append({
                    "name": lane,
                    "extruder": info.get("extruder") or "",
                    "material": info.get("material") or "",
                    "colour": info.get("color") or "",
                    "filled": bool(info.get("prep") or info.get("load") or info.get("tool_loaded")),
                    "maps": [maps] if isinstance(maps, str) else list(maps),
                })
        return {
            "klippy": (status.get("webhooks") or {}).get("state", ""),
            "state": (status.get("print_stats") or {}).get("state", ""),
            "busy": (status.get("idle_timeout") or {}).get("state") == "Printing",
            "afc": afc is not None,
            "afc_error": bool(afc and afc.get("error_state")),
            "bypass": bool(afc and afc.get("bypass_state")),
            "share": bool(afc and afc.get("multiple_tool_mapping")),
            "lanes": lanes,
            "switches": {switch: float((status.get(obj) or {}).get("value", 0)) >= 0.5
                         for switch, obj in pins.items()},
            "timelapse": self.timelapse(),
            "queue_uploads": self.queues_uploads(),
        }


def is_printing(snap):
    return snap["state"] in BUSY_STATES or snap["busy"]


def blocked_reason(snap):
    if snap["klippy"] != "ready":
        return "Klipper isn't ready. Wait for it to connect, or restart it on the printer."
    if is_printing(snap):
        return "The printer is busy. Send this file once the current print finishes."
    if snap["afc_error"]:
        return "AFC has an error. Clear it on the printer first."
    return ""


def lane_for_tool(snap, tool):
    for lane in snap["lanes"]:
        if "T%d" % tool in lane["maps"]:
            return lane["name"]
    return None


def current_mapping(snap, tools):
    return {str(t["tool"]): lane_for_tool(snap, t["tool"]) for t in tools}


def _rgb(colour):
    text = (colour or "").lstrip("#")
    if len(text) == 3:
        text = "".join(c * 2 for c in text)
    try:
        return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def _distance(a, b):
    a, b = _rgb(a), _rgb(b)
    if a is None or b is None:
        return 500.0
    return sum((x - y) ** 2 for x, y in zip(a, b)) ** 0.5


def _same_material(a, b):
    family = lambda value: re.sub(r"[^A-Z0-9]", "", (value or "").upper())
    return family(a) == family(b)


def auto_mapping(snap, tools):
    """The closest loaded lane for each tool: the material first, then the colour."""
    free = [lane for lane in snap["lanes"] if lane["filled"]]
    mapping = current_mapping(snap, tools)
    for tool in tools:
        if not free:
            break
        best = min(free, key=lambda lane: (not _same_material(tool["material"], lane["material"]),
                                           _distance(tool["colour"], lane["colour"])))
        mapping[str(tool["tool"])] = best["name"]
        if not snap["share"]:
            free.remove(best)
    return mapping


def plan_mapping(snap, tools, mapping):
    """SET_MAP commands to reach the mapping, and anything that blocks the print."""
    if not snap["afc"] or snap["bypass"]:
        return [], []
    lanes = {lane["name"]: lane for lane in snap["lanes"]}
    errors = []
    chosen = {}
    if not any(lane["filled"] for lane in snap["lanes"]):
        errors.append("No filament is loaded in any lane. Load a lane on the printer first.")
    for tool in tools:
        name = mapping.get(str(tool["tool"]))
        if name not in lanes:
            errors.append("T%d has no lane." % tool["tool"])
        elif not lanes[name]["filled"]:
            errors.append("T%d: %s has no filament." % (tool["tool"], name))
        elif name in chosen and not snap["share"]:
            errors.append("%s can't feed both T%d and T%d." % (name, chosen[name], tool["tool"]))
        chosen.setdefault(name, tool["tool"])
    if errors:
        return [], errors
    # SET_MAP swaps when a lane can only hold one tool, so each step sees the last
    state = {lane["name"]: list(lane["maps"]) for lane in snap["lanes"]}
    lines = []
    for tool in tools:
        wanted = mapping[str(tool["tool"])]
        tag = "T%d" % tool["tool"]
        if tag in state[wanted]:
            continue
        lines.append("SET_MAP LANE=%s MAP=%s" % (wanted, tag))
        holder = next((name for name, maps in state.items() if tag in maps), None)
        if holder and not snap["share"]:
            state[holder] = list(state[wanted])
            state[wanted] = [tag]
        else:
            if holder:
                state[holder].remove(tag)
            state[wanted].append(tag)
    return lines, []


def job_overrides(snap, options):
    """Only what differs from the printer's switches, plus the one option without one."""
    overrides = {}
    for switch, parameter, _ in OPTIONS:
        if switch in snap["switches"] and switch in options and bool(options[switch]) != snap["switches"][switch]:
            overrides[parameter] = 1 if options[switch] else 0
    if options.get("buildplate_check") is False:
        overrides["BUILDPLATE_CHECK"] = 0
    return overrides


def apply_setup(client, job, path, request):
    """Everything on the printer goes first, and the file changes last, so a failure
    leaves the job as Orca made it. Map changes stay on the printer, as they do from
    the printer's own mapping screen."""
    snap = client.snapshot()
    reason = blocked_reason(snap)
    if reason:
        raise SetupError(reason)
    tools = job["tools"]
    mapping = request.get("mapping") or {}
    lines, errors = plan_mapping(snap, tools, mapping)
    if errors:
        raise SetupError(" ".join(errors))
    overrides = job_overrides(snap, request.get("options") or {})
    wanted = request.get("timelapse")
    timelapse = None
    settings = snap["timelapse"]
    if settings is not None and wanted is not None:
        if wanted and not job["has_frames"]:
            if not job["layer_marks"]:
                raise SetupError("This file has no layer change markers for a timelapse.")
            timelapse = True
        elif not wanted and job["has_frames"]:
            timelapse = False
    prepared = None
    try:
        if overrides or timelapse is not None:
            handle, prepared = tempfile.mkstemp(suffix=".gcode", dir=os.path.dirname(path) or None)
            os.close(handle)
            rewrite_job(path, prepared, overrides, timelapse)
        if settings is not None and wanted and not (settings.get("enabled") and settings.get("mode") == "layermacro"):
            client.enable_timelapse()
        client.script(lines)
        if lines:
            after = client.snapshot()
            for tool in tools:
                if lane_for_tool(after, tool["tool"]) != mapping[str(tool["tool"])]:
                    raise SetupError("The printer didn't take the mapping for T%d. Nothing was changed in the file." % tool["tool"])
        if prepared:
            replace_contents(path, prepared)
    finally:
        if prepared and os.path.exists(prepared):
            os.remove(prepared)


def view_state(snap, job, prefs=None):
    settings = snap["timelapse"]
    saved_options = (prefs.get("options") if prefs else {}) or {}
    options = []
    for switch, _, label in OPTIONS:
        if switch in snap["switches"]:
            on = saved_options.get(switch, snap["switches"][switch])
            options.append({"id": switch, "label": label, "on": bool(on)})
    timelapse_state = None
    if settings is not None:
        on = bool(job["has_frames"] and settings.get("enabled"))
        if prefs and prefs.get("timelapse") is not None:
            on = bool(prefs.get("timelapse"))
        timelapse_state = {
            "on": on,
            "enabled": bool(settings.get("enabled")),
            "mode": settings.get("mode") or "",
        }
    return {
        "kind": "state",
        "blocked": blocked_reason(snap),
        "printing": is_printing(snap),
        "queue_uploads": snap["queue_uploads"],
        "state": snap["state"],
        "afc": snap["afc"],
        "bypass": snap["bypass"],
        "share": snap["share"],
        "lanes": snap["lanes"],
        "mapping": current_mapping(snap, job["tools"]),
        "options": options,
        "timelapse": timelapse_state,
    }


# --- the window

PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><style>
*{box-sizing:border-box}
body{margin:0;padding:0;font:14px system-ui,sans-serif;background:var(--orca-bg,#fff);color:var(--orca-fg,#222);display:flex;flex-direction:column;min-height:100vh}
.wrap{padding:18px 18px 8px;flex:1}
h1{font-size:19px;margin:0 0 3px;overflow-wrap:anywhere;font-weight:600;letter-spacing:-.01em}
h2{font-size:11px;margin:0 0 10px;opacity:.6;letter-spacing:.07em;text-transform:uppercase;font-weight:600}
.top{display:flex;gap:16px;align-items:center;margin-bottom:6px}
.top img{width:84px;height:84px;object-fit:contain;border-radius:8px;border:1px solid #0001}
.dim{opacity:.66;font-size:12px;line-height:1.5}
.card{border:1px solid #0001;border-radius:10px;padding:14px 16px;margin-top:14px;background:color-mix(in srgb,currentColor 3%,transparent)}
table{width:100%;border-collapse:collapse}
td{padding:7px 6px;vertical-align:middle}
tr+tr td{border-top:1px solid #0001}
.dot{display:inline-block;width:14px;height:14px;border-radius:50%;border:1px solid #8888;vertical-align:-2px;margin-right:5px}
select{width:100%;padding:6px 8px;background:var(--orca-bg,#fff);color:inherit;border:1px solid #0002;border-radius:5px;font-size:13px}
label{display:flex;align-items:center;gap:7px;padding:5px 0;cursor:pointer;font-size:13px}
label input{vertical-align:-1px}
.pill{display:inline-block;padding:2px 9px;border-radius:20px;font-size:11px;font-weight:600;margin-top:6px;background:color-mix(in srgb,var(--orca-accent,#2a7) 18%,transparent);color:var(--orca-accent,#2a7)}
.warn{color:#b86e00}.bad{color:#d03030}#message{min-height:20px;margin-top:12px;font-size:13px;line-height:1.55}
#status{font-weight:500}
.feet{display:flex;gap:8px;padding:12px 18px;justify-content:flex-end;flex-wrap:wrap;border-top:1px solid #0001;background:color-mix(in srgb,currentColor 2%,transparent);position:sticky;bottom:0}
.feet .gap{flex:1}
button{padding:8px 15px;cursor:pointer;border:1px solid #0002;border-radius:6px;background:var(--orca-bg,#fff);color:inherit;font-size:13px;font-weight:500}
button.main{background:var(--orca-accent,#2a7);color:#fff;border:0}
button.main:disabled{opacity:.45}
button:disabled{opacity:.5;cursor:default}
button:not(:disabled):hover{filter:brightness(1.07)}
.toolname{font-weight:500}
.grams{opacity:.6;font-size:12px}
</style></head><body>
<div class="wrap">
<div class="top"><img id="thumb" hidden alt=""><div><h1 id="name"></h1><div class="dim" id="facts"></div><div class="pill" id="status">Reading the printer...</div></div></div>
<div id="mapbox" class="card" hidden><h2>Filament to lane</h2><table id="map"></table></div>
<div class="card"><h2>This print only</h2><div id="options"></div>
<label id="plate"><input type="checkbox" id="buildplate_check" checked> Build plate check</label>
<label id="tl" hidden><input type="checkbox" id="timelapse"> Timelapse <span class="dim" id="tlnote"></span></label></div>
<div id="message"></div>
</div>
<div class="feet"><button id="refresh">Refresh</button><button id="auto">Auto match</button><span class="gap"></span>
<button id="cancel">Cancel send</button><button id="skip">Send unchanged</button><button id="apply" class="main" disabled>Apply &amp; send</button></div>
<script>
const job=__JOB__;const $=id=>document.getElementById(id);let view=null,mapping={},busy=false;
const send=m=>window.orca.postMessage(m);
const text=(tag,value,cls)=>{const e=document.createElement(tag);e.textContent=value;if(cls)e.className=cls;return e};
const dot=c=>{const s=document.createElement('span');s.className='dot';if(/^#?[0-9a-f]{3,8}$/i.test(c||''))s.style.background=c[0]=='#'?c:'#'+c;return s};
$('name').textContent=job.name;
$('facts').textContent=[job.time,job.tools.map(t=>'T'+t.tool+' '+t.material).join(', ')].filter(Boolean).join(' | ');
if(job.thumbnail){$('thumb').src='data:image/png;base64,'+job.thumbnail;$('thumb').hidden=false}
function problems(){const out=[];if(!view)return ['-'];if(view.blocked)out.push(view.blocked);
 if(view.afc&&!view.bypass){const seen={};for(const t of job.tools){const n=mapping[t.tool],l=view.lanes.find(x=>x.name==n);
  if(!l)out.push('T'+t.tool+' has no lane.');else if(!l.filled)out.push('T'+t.tool+': '+n+' has no filament.');
  else if(seen[n]&&!view.share)out.push(n+' is used twice.');seen[n]=1}}return out}
function warnings(){const out=[];if(!view||!view.afc||view.bypass)return out;for(const t of job.tools){const l=view.lanes.find(x=>x.name==mapping[t.tool]);
 if(l&&l.material&&t.material&&l.material.replace(/\W/g,'').toUpperCase()!=t.material.replace(/\W/g,'').toUpperCase())out.push('T'+t.tool+' was sliced for '+t.material+', '+l.name+' has '+l.material+'.')}return out}
function drawMap(){const table=$('map');table.textContent='';for(const t of job.tools){const r=table.insertRow();
 const a=r.insertCell();a.className='toolname';a.append(dot(t.colour),' T'+t.tool+' '+t.material);
 const g=r.insertCell();g.className='grams';g.textContent=t.grams?t.grams.toFixed(1)+' g':'';
 r.insertCell().textContent='to';const c=r.insertCell();const s=document.createElement('select');
 for(const l of view.lanes){const o=document.createElement('option');o.value=l.name;o.textContent=l.name+' ('+l.extruder+') '+(l.filled?l.material||'unset':'empty');s.append(o)}
 s.value=mapping[t.tool]||'';s.onchange=()=>choose(t.tool,s.value);c.append(s);
 const l=view.lanes.find(x=>x.name==mapping[t.tool]);r.insertCell().append(dot(l?l.colour:''))}}
function choose(tool,lane){if(!view.share)for(const k in mapping)if(k!=tool&&mapping[k]==lane)mapping[k]=mapping[tool];mapping[tool]=lane;draw()}
function draw(){if(!view)return;$('mapbox').hidden=!view.afc||view.bypass||!job.tools.length;if(!$('mapbox').hidden)drawMap();
 const bad=problems(),warn=warnings(),m=$('message');m.textContent='';if(bad.length)m.append(text('div',bad.join(' '),'bad'));if(warn.length)m.append(text('div',warn.join(' '),'warn'));
 if(view.printing)m.append(text('div',view.queue_uploads?'The printer is printing. With Upload and Print, Moonraker adds this file to its print queue.':'The printer is printing, and Moonraker has queue_gcode_uploads off, so this file will be stored but not queued or printed.','warn'));
 $('apply').disabled=busy||bad.length>0;for(const id of ['refresh','auto','cancel','skip'])$(id).disabled=busy;
 $('auto').hidden=$('mapbox').hidden}
function load(state){view=state;mapping=Object.assign({},state.mapping);
 $('status').textContent='Printer: '+(state.state||'unknown');const box=$('options');box.textContent='';
 for(const o of state.options){const l=document.createElement('label'),i=document.createElement('input');i.type='checkbox';i.dataset.option=o.id;i.checked=o.on;l.append(i,' '+o.label);box.append(l)}
 const t=state.timelapse;$('tl').hidden=!t;if(t){$('timelapse').checked=t.on;
  $('tlnote').textContent=!t.enabled||t.mode!='layermacro'?'(ticking this turns on layer timelapse on the printer)':''}
 draw()}
function options(){const out={buildplate_check:$('buildplate_check').checked};document.querySelectorAll('[data-option]').forEach(i=>out[i.dataset.option]=i.checked);return out}
window.orca.onMessage(d=>{busy=false;if(d.kind=='state')load(d);else if(d.kind=='mapping'){mapping=d.mapping;draw()}
 else if(d.kind=='error'){if(!view){$('status').textContent='';}$('message').textContent='';$('message').append(text('div',d.message,'bad'));$('apply').disabled=!view;for(const id of ['refresh','auto','cancel','skip'])$(id).disabled=false}});
$('refresh').onclick=()=>{busy=true;draw();send({action:'read'})};$('auto').onclick=()=>{send({action:'auto'})};
$('cancel').onclick=()=>send({action:'cancel'});$('skip').onclick=()=>send({action:'skip'});
$('apply').onclick=()=>{busy=true;draw();send({action:'apply',mapping,options:options(),timelapse:view.timelapse?$('timelapse').checked:null})};
send({action:'read'});
</script></body></html>"""


def page_html(job):
    return PAGE.replace("__JOB__", json.dumps(job).replace("<", "\\u003c"))


USE_3MF_NOTE = ("This print is being sent unchanged, without the setup window, because the printer "
                "profile has \"Use 3MF instead of G-code\" on.\n\nTurn it off under Printer settings > "
                "Basic information, save the profile, then slice and send again.")


def is_3mf_send(path, output_name):
    """With Use 3MF on, Orca reports a send as a File export, but its target is a temp
    bundle beside the working G-code. A real export goes where the user chose."""
    if not output_name or not str(output_name).lower().endswith(".3mf"):
        return False
    return os.path.normcase(os.path.dirname(os.path.abspath(path))) == \
        os.path.normcase(os.path.dirname(os.path.abspath(str(output_name))))


def is_creator5(config_value):
    identity = "%s %s" % (config_value("printer_model") or "", config_value("printer_settings_id") or "")
    return re.search(r"creator\s*5", identity, re.I) is not None


def printer_address(config_value):
    address = str(config_value("print_host") or "").strip().strip('"')
    port = str(config_value("printhost_port") or "").strip().strip('"')
    if address and port:
        parts = urllib.parse.urlsplit(address if "://" in address else "http://" + address)
        if parts.port is None:
            address = urllib.parse.urlunsplit((parts.scheme, parts.netloc + ":" + port, parts.path, parts.query, parts.fragment))
    return address


class SetupSession:
    """One window: its messages arrive on the UI thread, so printer calls get a thread."""

    def __init__(self, client, job, path):
        self.client = client
        self.job = job
        self.path = path
        self.window = None
        self.done = threading.Event()
        self.result = "cancel"
        self.working = threading.Lock()
        self.last_snapshot = None
        self.prefs = Prefs(client.base)

    def post(self, payload):
        if self.window is not None and not self.done.is_set():
            self.window.post(payload)

    def finish(self, result):
        self.result = result
        self.done.set()

    def on_message(self, message):
        action = message.get("action") if isinstance(message, dict) else None
        if action == "cancel":
            self.finish("cancel")
        elif action == "skip":
            self.finish("continue")
        elif action == "auto":
            if self.last_snapshot:
                self.post({"kind": "mapping", "mapping": auto_mapping(self.last_snapshot, self.job["tools"])})
        elif action in ("read", "apply"):
            threading.Thread(target=self._work, args=(message,), daemon=True).start()

    def _work(self, message):
        if not self.working.acquire(blocking=False):
            return
        try:
            if message["action"] == "read":
                self.last_snapshot = self.client.snapshot()
                self.post(view_state(self.last_snapshot, self.job, self.prefs))
            else:
                apply_setup(self.client, self.job, self.path, message)
                self.prefs.save(timelapse=message.get("timelapse"),
                                options=message.get("options") or {})
                self.finish("continue")
        except (SetupError, OSError, ValueError, KeyError, TypeError) as error:
            self.post({"kind": "error", "message": str(error)})
        finally:
            self.working.release()


if orca is not None:
    class OpenCreatorSend(orca.slicing.SlicingPipelineCapabilityBase):
        def get_name(self):
            return "OpenCreator Send"

        def on_load(self):
            log("loaded")

        def execute(self, ctx):
            if ctx.step != orca.slicing.Step.psGCodePostProcess:
                return orca.ExecutionResult.skipped()
            get = ctx.config_value
            path = os.fspath(ctx.gcode_path) if ctx.gcode_path else ""
            address = printer_address(get)
            log("post-process: host=%r model=%r settings=%r address=%r file=%r" % (
                ctx.host, get("printer_model"), get("printer_settings_id"), address, path))
            if not is_creator5(get):
                return orca.ExecutionResult.skipped("Not a Creator 5 profile.")
            if str(ctx.host or "File").strip().lower() == "file":
                if is_3mf_send(path, ctx.output_name):
                    # Orca runs this send on the UI thread, where waiting for a window hangs it
                    orca.host.ui.message(USE_3MF_NOTE, "OpenCreator Send")
                return orca.ExecutionResult.skipped("File export: no printer.")
            if not path or not os.path.isfile(path) or not address:
                return orca.ExecutionResult.skipped("No working file or printer address.")
            try:
                job = read_job(path, ctx.output_name or "")
                session = SetupSession(Moonraker(address, str(get("printhost_apikey") or "")), job, path)
                session.window = orca.host.ui.create_window(
                    html=page_html(job), title="OpenCreator Send", width=640, height=620,
                    on_message=session.on_message, on_close=lambda: session.finish(session.result),
                    style=orca.host.ui.WINDOW_MODAL)
            except Exception as error:  # a setup problem must not stop an ordinary send
                log(traceback.format_exc())
                try:
                    orca.host.ui.message("Setup couldn't open, so this print is being sent unchanged.\n\n%s" % error,
                                         "OpenCreator Send")
                except Exception:
                    log(traceback.format_exc())
                return orca.ExecutionResult.success("Setup unavailable (%s). Sending unchanged." % error)
            log("window open")
            try:
                while not session.done.wait(0.15):
                    if ctx.cancelled():
                        session.finish("cancel")
            finally:
                if session.window.is_open():
                    session.window.close()
                with session.working:  # a file edit in progress finishes first
                    pass
            log("window closed: " + session.result)
            if session.result == "cancel":
                return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, "Send cancelled.")
            return orca.ExecutionResult.success("Print setup done.")

    @orca.plugin
    class OpenCreatorSendPlugin(orca.base):
        def register_capabilities(self):
            orca.register_capability(OpenCreatorSend)
