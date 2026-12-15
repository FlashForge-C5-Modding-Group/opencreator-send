# /// script
# requires-python = ">=3.10"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "OpenCreator Send"
# description = "Print setup for the Creator 5 / 5 Pro on OpenCreator CFW: map filaments to AFC lanes and set print start options and timelapse for one print."
# author = "OpenCreator"
# version = "0.3.1"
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
# Kalico's creator5_poop line: notower bucket purge grams after each tool change
POOP_LINE = re.compile(r"^[ \t]*;?[ \t]*poop[ \t]*=[ \t]*([0-9]*\.?[0-9]+)?[ \t]*$", re.I | re.M)
POOP_GRAMS = 0.05
# switch, C5_PRINT_START parameter, label
OPTIONS = (
    ("purge", "PURGE", "Purge into bucket"),
    ("purge_line", "PURGE_LINE", "Purge line"),
    ("purge_line_all_tools", "PURGE_LINE_ALL_TOOLS", "Purge line for every tool"),
    ("bed_leveling", "BED_LEVELING", "Bed leveling"),
    ("purge_wipe", "PURGE_WIPE", "Purge wipe"),
    ("runout_delay", "RUNOUT_DELAY", "Print past the runout sensor"),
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


def _tool_slots(*sources):
    """The tools a print uses, and the filament slot each tool prints. Orca's
    filament_nozzle_map gives each slot's tool (0-based); filament_map (1-based)
    when it's missing, since that one can be all 1s for the Creator 5. Without
    either, slot n is tool n. Like creator5_tool_slots in Kalico's virtual_sdcard.py."""
    used = _slot_list(r"filament used \[mm\]", *sources)
    mapping = ([v + 1 for v in _slot_list(r"filament_nozzle_map", *sources)]
               or _slot_list(r"filament_map", *sources))
    if not mapping:
        return [i for i, v in enumerate(used[:TOOL_COUNT]) if v > 0], {i: i for i in range(TOOL_COUNT)}
    tool_of = [int(v) - 1 for v in mapping]
    order = [i for i, v in enumerate(used) if v > 0]
    slots = {}
    for slot in order + list(range(len(tool_of))):
        if slot < len(tool_of) and 0 <= tool_of[slot] < TOOL_COUNT:
            slots.setdefault(tool_of[slot], slot)
    tools = sorted({tool_of[s] for s in order if s < len(tool_of) and 0 <= tool_of[s] < TOOL_COUNT})
    return tools, slots


def _tool_value(values, slots, tool):
    """A per-filament number for the slot the tool prints, 0 when it has none."""
    slot = slots.get(tool)
    return values[slot] if slot is not None and slot < len(values) else 0.0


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
    material_header = header
    if len(header) >= WINDOW_BYTES and not header.endswith(("\n", "\r")):
        material_header = header.rpartition("\n")[0]
    tools, slots = _tool_slots(footer, material_header)
    if not tool_seen and tools:
        tool = tools[0]
    temps = _slot_list(r"nozzle_temperature_initial_layer", footer, material_header)
    if hotend is None:
        hotend = preheat
    # Orca's per-filament first-layer nozzle temperature when the start G-code has no M104/M109
    if hotend is None and _tool_value(temps, slots, tool) > 0:
        hotend = _tool_value(temps, slots, tool)
    if hotend is None:
        raise SetupError("No hotend temperature found near the start of the G-code.")
    materials = ()
    for source in (footer, material_header):
        found = None
        for found in re.finditer(r"^[ \t]*;[ \t]*filament_type[ \t]*=[ \t]*([^\r\n]*)", source, re.M):
            pass
        if found:
            materials = found.group(1).split(";")
            break
    command = "C5_PRINT_START TOOL=%d HOTEND=%g BED=%g" % (tool, hotend, bed or 0.0)
    if first_layer is not None:
        command += " FIRST_LAYER_HEIGHT=%g" % first_layer
    for index in range(TOOL_COUNT):
        material = "UNKNOWN"
        slot = slots.get(index)
        if slot is not None and slot < len(materials):
            value = materials[slot].strip()
            if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                value = value[1:-1].strip()
            if re.fullmatch(r"[A-Za-z0-9+_./-]+", value):
                material = value.upper()
        command += " MATERIAL%d=%s" % (index, material)
    if tools:
        command += " USED_TOOLS=%s" % ",".join(map(str, tools))
    for index in tools:
        if index != tool and _tool_value(temps, slots, index) > 0:
            command += " HOTEND%d=%g" % (index, _tool_value(temps, slots, index))
    # After the first layer: what notower heats a tool to for its purge, so it
    # doesn't purge at the hotter first-layer temperature and cool back down
    print_temps = _slot_list(r"nozzle_temperature", footer, material_header)
    for index in tools:
        if _tool_value(print_temps, slots, index) > 0:
            command += " PRINT_TEMP%d=%g" % (index, _tool_value(print_temps, slots, index))
    idle = _slot_list(r"idle_temperature", footer, material_header)
    for index in range(TOOL_COUNT):
        if _tool_value(idle, slots, index) > 0:
            command += " IDLE%d=%g" % (index, _tool_value(idle, slots, index))
    if chamber is None:
        temps = _slot_list(r"chamber_temperature", footer, material_header)
        active = _slot_list(r"activate_chamber_temp_control", footer, material_header)
        chamber = max([temps[slots[index]] for index in (tools or [tool])
                       if slots.get(index) is not None and slots[index] < len(temps)
                       and (slots[index] >= len(active) or active[slots[index]] > 0)] or [0.0])
    if chamber > 0:
        command += " CHAMBER=%g" % chamber
    poop = file_poop(header, footer)
    if poop is not None:
        for name, value in notower_parameters(poop, tools or [tool], footer, material_header).items():
            command += " %s=%g" % (name, value)
    return command


def file_poop(*sources):
    """Grams from the first 'poop=<grams>' line, 0.05 without a number, None without the
    line or for 0, like creator5_poop in Kalico's virtual_sdcard.py."""
    for source in sources:
        match = POOP_LINE.search(source)
        if match:
            grams = float(match.group(1)) if match.group(1) else POOP_GRAMS
            return grams if grams > 0 else None
    return None


def notower_parameters(grams, tools, *sources):
    """The DENSITY<n>=... RETRACT<n>=... POOP=<grams> tail of C5_PRINT_START for a
    notower print."""
    density = _slot_list(r"filament_density", *sources)
    _, slots = _tool_slots(*sources)
    parameters = {"DENSITY%d" % index: _tool_value(density, slots, index) for index in tools
                  if _tool_value(density, slots, index) > 0}
    for index, value in sorted(toolchange_retracts(tools, slots, *sources).items()):
        parameters["RETRACT%d" % index] = value
    parameters["POOP"] = grams
    return parameters


def toolchange_retracts(tools, slots, *sources):
    """Each used tool's tool-change retraction, which Orca pushes back out after a
    tool change; notower pulls back the same so the push only refills the nozzle.
    The filament's override, else the extruder's. Like creator5_toolchange_retracts
    in Kalico's virtual_sdcard.py."""
    override = _slot_list(r"filament_retract_length_toolchange", *sources)
    extruder = _slot_list(r"retract_length_toolchange", *sources)
    retracts = {}
    for index in tools:
        value = _tool_value(override, slots, index)
        if value <= 0 and index < len(extruder):
            value = extruder[index]
        if value > 0:
            retracts[index] = value
    return retracts


def notower_grams(job, requested):
    """Validated purge grams when notower is ticked on a multi-tool print, else None."""
    if not requested or not requested.get("on") or len(job["tools"]) < 2:
        return None
    try:
        grams = round(float(requested.get("grams")), 2)
    except (TypeError, ValueError):
        grams = 0.0
    if not 0 < grams <= 100:  # also keeps %g out of exponent form, which Kalico can't read
        raise SetupError("Notower purge must be more than 0 and at most 100 g.")
    return grams


def job_temperatures(command, tools):
    """Current bed/chamber/nozzle values from the generated start command."""
    def parameter(name, default=0.0):
        match = re.search(r"(?:^|\s)" + name + r"=([0-9.]+)(?:\s|$)", command, re.I)
        return float(match.group(1)) if match else default
    shared = parameter("HOTEND")
    return {
        "bed": parameter("BED"),
        "chamber": parameter("CHAMBER"),
        "hotends": {str(tool["tool"]): parameter("HOTEND%d" % tool["tool"], shared)
                    for tool in tools},
    }


def temperature_overrides(job, requested):
    """Validate window values and return only temperatures that actually changed."""
    if not requested:
        return {}
    current = job["temperatures"]
    overrides = {}
    for name, maximum in (("bed", 120), ("chamber", 100)):
        value = float(requested.get(name, current[name]))
        if not 0 <= value <= maximum:
            raise SetupError("%s temperature must be between 0 and %d C." % (name.capitalize(), maximum))
        if value != current[name]:
            overrides[name.upper()] = value
    hotends = requested.get("hotends") or {}
    for tool in job["tools"]:
        key = str(tool["tool"])
        value = float(hotends.get(key, current["hotends"][key]))
        if not 50 <= value <= 320:
            raise SetupError("Nozzle temperature for T%d must be between 50 and 320 C." % tool["tool"])
        if value != current["hotends"][key]:
            overrides["HOTEND%d" % tool["tool"]] = value
    return overrides


def with_parameters(command, overrides):
    for name, value in overrides.items():
        command = re.sub(r"\s+" + name + r"=\S+", "", command, flags=re.I)
        command += " %s=%s" % (name, ("%g" % value) if isinstance(value, (int, float)) else value)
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
    # The tool each slot prints on: Orca's filament_nozzle_map (0-based), else
    # filament_map (1-based; it can be all 1s for the Creator 5)
    nozzles = _split_list(stats.get("filament_nozzle_map"), ",")
    maps = ([str(int(_number(nozzles, i)) + 1) for i in range(len(nozzles))]
            or _split_list(stats.get("filament_map"), ","))
    by_tool = {}
    for slot in [i for i in range(len(lengths)) if _number(lengths, i) > 0]:
        tool = int(_number(maps, slot)) - 1 if maps else slot
        if 0 <= tool < TOOL_COUNT:
            by_tool.setdefault(tool, []).append(slot)
    if not by_tool:
        by_tool = {i: [i] for i in sorted(tool_lines) if i < TOOL_COUNT} or {0: [0]}
    tools = [{
        "tool": tool,
        "material": types[slots[0]] if slots[0] < len(types) else "",
        "colour": colours[slots[0]] if slots[0] < len(colours) else "",
        "grams": sum(_number(grams, slot) for slot in slots),
    } for tool, slots in sorted(by_tool.items())]
    header, footer = read_ends(path)
    explicit = re.search(r"^\s*(C5_PRINT_START\b[^\r\n]*)", header, re.I | re.M)
    command = explicit.group(1) if explicit else start_command(header, footer)
    return {
        "name": name or os.path.basename(path),
        "tools": tools,
        "temperatures": job_temperatures(command, tools),
        "time": stats.get("estimated printing time (normal mode)") or stats.get("model printing time") or "",
        "thumbnail": thumbnail,
        "has_frames": has_frames,
        "layer_marks": layer_marks,
    }


def rewrite_job(source, target, overrides, timelapse, poop=None):
    """Copies source to target with the print's start options, adding (timelapse True)
    or removing (False) the layer frames. None leaves frames as they are. With poop
    grams, a '; poop=<grams>' line goes on top, replacing any the file had."""
    header, footer = read_ends(source)
    explicit = re.search(r"^\s*C5_PRINT_START\b", header, re.I | re.M) is not None
    prefix = ""
    start_overrides = dict(overrides)
    if poop is not None:
        poop_line = "; poop=%g" % poop
        prefix = poop_line + "\n"
        old_lines = re.compile(POOP_LINE.pattern + r"\n?", re.I | re.M)
        footer = old_lines.sub("", footer)
        header = (prefix + old_lines.sub("", header))[:WINDOW_BYTES]
        if explicit:  # the firmware reads the poop line only for the command it generates
            tools, _ = _tool_slots(footer, header)
            start_overrides.update(notower_parameters(poop, tools, footer, header))
    if overrides and not explicit:
        prefix += NOTE + "\n" + with_parameters(start_command(header, footer), overrides) + "\n"
    mark = None
    if timelapse:
        mark = b";LAYER_CHANGE" if re.search(rb"^;\s*LAYER_CHANGE\s*$", _all_marks(source), re.M) else b"; CHANGE_LAYER"
    edit_start = bool(start_overrides and explicit)
    old_poop = re.compile(POOP_LINE.pattern.encode(), re.I) if poop is not None else None
    with open(source, "rb") as reader, open(target, "wb") as writer:
        if prefix:
            writer.write(prefix.encode())
        for line in reader:
            stripped = line.strip()
            if old_poop and old_poop.match(line.rstrip(b"\r\n")):
                continue
            if edit_start and re.match(rb"^C5_PRINT_START\b", stripped, re.I):
                edit_start = False
                ending = line[len(line.rstrip(b"\r\n")):]
                line = with_parameters(stripped.decode("utf-8", "replace"), start_overrides).encode() + ending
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

    def info(self):
        """Klipper's own info: hostname is the name Fluidd and Mainsail show."""
        try:
            return self._call("/printer/info") or {}
        except SetupError:
            return {}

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
        info = self.info()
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
                lane_info = details.get(obj) or {}
                maps = lane_info.get("map") or []
                lanes.append({
                    "name": lane,
                    "extruder": lane_info.get("extruder") or "",
                    "material": lane_info.get("material") or "",
                    "colour": lane_info.get("color") or "",
                    "filled": bool(lane_info.get("prep") or lane_info.get("load") or lane_info.get("tool_loaded")),
                    "maps": [maps] if isinstance(maps, str) else list(maps),
                })
        return {
            "device": info.get("hostname") or urllib.parse.urlsplit(self.base).hostname or "",
            "klippy": (status.get("webhooks") or {}).get("state", ""),
            "state": (status.get("print_stats") or {}).get("state", ""),
            "busy": (status.get("idle_timeout") or {}).get("state") == "Printing",
            "afc": afc is not None,
            "afc_error": bool(afc and afc.get("error_state")),
            "bypass": bool(afc and afc.get("bypass_state")),
            "chamber": "heater_generic chamber_heater" in objects,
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
        return "The printer is busy."
    if snap["afc_error"]:
        return "AFC has an error. Clear it on the printer first."
    return ""


def lane_for_tool(snap, tool):
    for lane in snap["lanes"]:
        if "T%d" % tool in lane["maps"]:
            return lane["name"]
    return None


def current_mapping(snap, tools):
    """The lane each tool is on now. An empty lane doesn't count: the tool is left unchosen."""
    filled = {lane["name"] for lane in snap["lanes"] if lane["filled"]}
    mapping = {}
    for tool in tools:
        name = lane_for_tool(snap, tool["tool"])
        mapping[str(tool["tool"])] = name if name in filled else None
    return mapping


def _rgb(colour):
    text = (colour or "").lstrip("#")
    if len(text) == 3:
        text = "".join(c * 2 for c in text)
    try:
        return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def _lab(colour):
    """sRGB to CIE L*a*b* (D65), so distances match what the eye sees."""
    rgb = _rgb(colour)
    if rgb is None:
        return None

    def linear(value):
        value /= 255.0
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    r, g, b = (linear(v) for v in rgb)
    x = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883

    def f(t):
        return t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116

    fx, fy, fz = f(x), f(y), f(z)
    return (116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz))


def _distance(a, b):
    """CIE76 colour difference. Unknown colours count as far apart."""
    la, lb = _lab(a), _lab(b)
    if la is None or lb is None:
        return 500.0
    return sum((x - y) ** 2 for x, y in zip(la, lb)) ** 0.5


def _same_material(a, b):
    family = lambda value: re.sub(r"[^A-Z0-9]", "", (value or "").upper())
    return family(a) == family(b)


def auto_mapping(snap, tools):
    """The best loaded lane for each tool: the same material first, then the closest colour.
    When a lane can feed only one tool, the whole set is compared, not one tool at a time."""
    from itertools import permutations

    free = [lane for lane in snap["lanes"] if lane["filled"]]
    mapping = current_mapping(snap, tools)
    if not free:
        return mapping

    def cost(tool, lane):
        return (0 if _same_material(tool["material"], lane["material"]) else 1000) + \
            _distance(tool["colour"], lane["colour"])

    if snap["share"] or len(free) < len(tools):
        for tool in tools:
            if not free:
                break
            best = min(free, key=lambda lane: cost(tool, lane))
            mapping[str(tool["tool"])] = best["name"]
            if not snap["share"]:
                free.remove(best)
        return mapping

    best_total, best_pick = None, None
    for pick in permutations(free, len(tools)):
        total = sum(cost(tool, lane) for tool, lane in zip(tools, pick))
        if best_total is None or total < best_total:
            best_total, best_pick = total, pick
    for tool, lane in zip(tools, best_pick):
        mapping[str(tool["tool"])] = lane["name"]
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


def settle_mapping(client, tools, mapping, tries=6, pause=0.5):
    """SET_MAP is applied by the printer a moment later, so read again for a short while
    before deciding the mapping didn't take."""
    snap = client.snapshot()
    for _ in range(tries):
        if all(lane_for_tool(snap, tool["tool"]) == mapping[str(tool["tool"])] for tool in tools):
            return snap
        time.sleep(pause)
        snap = client.snapshot()
    return snap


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
    overrides.update(temperature_overrides(job, request.get("temperatures")))
    poop = notower_grams(job, request.get("notower"))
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
        if overrides or timelapse is not None or poop is not None:
            handle, prepared = tempfile.mkstemp(suffix=".gcode", dir=os.path.dirname(path) or None)
            os.close(handle)
            rewrite_job(path, prepared, overrides, timelapse, poop)
        if settings is not None and wanted and not (settings.get("enabled") and settings.get("mode") == "layermacro"):
            client.enable_timelapse()
        client.script(lines)
        if lines:
            after = settle_mapping(client, tools, mapping)
            for tool in tools:
                if lane_for_tool(after, tool["tool"]) != mapping[str(tool["tool"])]:
                    raise SetupError("The printer didn't take the mapping for T%d. Nothing was changed in the file." % tool["tool"])
        if prepared:
            replace_contents(path, prepared)
    finally:
        if prepared and os.path.exists(prepared):
            os.remove(prepared)


def view_state(snap, job, prefs=None, printer=None):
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
    mapping = current_mapping(snap, job["tools"])
    saved_mapping = (prefs.get("mapping") if prefs else {}) or {}
    available = {lane["name"] for lane in snap["lanes"]}
    for tool in job["tools"]:
        key = str(tool["tool"])
        if saved_mapping.get(key) in available:
            mapping[key] = saved_mapping[key]
    temperatures = job.get("temperatures", {"bed": 0.0, "chamber": 0.0, "hotends": {}})
    # temperatures are never restored from prefs: they come from the file each time
    notower = None
    if len(job["tools"]) > 1:  # only a tool change has something to purge
        saved_notower = (prefs.get("notower") if prefs else {}) or {}
        notower = {"on": bool(saved_notower.get("on")), "grams": saved_notower.get("grams") or POOP_GRAMS}
    return {
        "kind": "state",
        "device": snap.get("device") or "",
        "blocked": blocked_reason(snap),
        "printing": is_printing(snap),
        "queue_uploads": snap["queue_uploads"],
        "state": snap["state"],
        "afc": snap["afc"],
        "bypass": snap["bypass"],
        "chamber": snap["chamber"],
        "share": snap["share"],
        "lanes": snap["lanes"],
        "mapping": mapping,
        "temperatures": temperatures,
        "options": options,
        "buildplate_check": bool(prefs.get("buildplate_check", True)) if prefs else True,
        "printer": printer or {},
        "timelapse": timelapse_state,
        "notower": notower,
    }


# --- the window

PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><style>
*{box-sizing:border-box}
:root{--bg:#0e0e0e;--panel:#1b1b1b;--card:#1b1b1b;--card2:#232323;--line:#2c2c2c;--text:#f4f4f2;--muted:#8d8d8d;--lime:#c3ff2f;--ink:#0e0e0e;--bad:#ff8a7a;--warn:#f2c14e}
html,body{height:100%}
body{margin:0;padding:0;font:14px/1.45 "Outfit",system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--bg);color:var(--text);display:flex;flex-direction:column;height:100vh;overflow:hidden}
.wrap{padding:20px 32px 4px;flex:1 1 auto;min-height:0;overflow-y:auto}
.head h1{font-size:26px;font-weight:700;letter-spacing:-.02em;margin:0}
.head .sub{color:var(--muted);font-size:13px;margin:0 0 12px}
.card.job{display:flex;gap:14px;align-items:center;background:var(--card);border-radius:18px;padding:12px}
.thumbbox{width:88px;height:88px;border-radius:14px;background:#fff;display:grid;place-items:center;flex:none;overflow:hidden;color:#9aa3b5;font-size:28px}
.thumbbox img{width:100%;height:100%;object-fit:contain}
.info{min-width:0;flex:1}
.jobname{font-size:17px;font-weight:600;overflow-wrap:anywhere}
.chips{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}
.chip{border-radius:999px;background:var(--card2);padding:5px 12px;font-size:12px;color:var(--text)}
.chip.lime{background:var(--lime);color:var(--ink);font-weight:600}
.sec{margin-top:12px}
.sechead{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:8px}
.sechead h2{margin:0;font-size:13px;font-weight:600;color:var(--muted);flex:none}
.link{background:none;border:0;color:var(--lime);font:inherit;font-size:13px;font-weight:600;cursor:pointer;padding:0}
.prow{display:flex;gap:10px}
.pcard{flex:1;display:flex;align-items:center;gap:12px;background:var(--card);border-radius:18px;padding:10px 16px}
.pcard b{display:block;font-size:15px;font-weight:600}
.pcard small{color:var(--muted);font-size:12px}
.dot{width:10px;height:10px;border-radius:50%;background:var(--lime);box-shadow:0 0 0 4px #c3ff2f22;flex:none}
.badge{margin-left:auto;font-size:12px;font-weight:600;background:var(--card2);color:var(--text);border-radius:999px;padding:6px 12px}
.ic{width:44px;height:44px;border-radius:999px;border:0;background:var(--card2);color:var(--text);font:inherit;font-size:18px;cursor:pointer;padding:0;flex:none}
.machine{display:flex;gap:6px;margin-left:auto;margin-right:12px}
.head-slot{display:flex;flex-direction:column;align-items:center;min-width:46px;padding:4px 6px;border-radius:10px;color:var(--muted);opacity:.45;border:1px solid var(--line)}
.head-slot.used{opacity:1;color:var(--text);border-color:var(--tool,#8792a2);background:color-mix(in srgb,var(--tool,#8792a2) 14%,transparent)}
.head-slot .head-id{font-size:11px;font-weight:700}
.head-slot .head-lane{font-size:9px;max-width:60px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;opacity:.8}
.fil{display:flex;gap:12px;background:var(--card);border-radius:18px;padding:10px 12px;flex-wrap:wrap}
.col{position:relative;display:flex;flex-direction:column;align-items:center;width:112px}
.slot{width:112px;border-radius:16px;overflow:hidden;background:var(--card2);border:0;padding:0;color:var(--text);font:inherit;cursor:pointer;display:block;position:relative}
.slot:focus-visible{outline:2px solid var(--lime);outline-offset:2px}
.mat{height:34px;display:flex;align-items:center;justify-content:center;font-size:13px;font-weight:700}
.sid{height:44px;display:flex;align-items:center;justify-content:center;gap:6px;font-weight:700;font-size:16px}
.gr{text-align:center;font-size:12px;color:var(--muted);margin-top:8px}
.menu{position:absolute;top:calc(100% + 8px);left:0;width:230px;max-height:300px;overflow-y:auto;z-index:20;background:#202020;border-radius:16px;padding:8px;box-shadow:0 14px 40px #000a;display:none}
.menu.open{display:block}
.menu.right{left:auto;right:0}
.item{display:flex;align-items:center;gap:10px;width:100%;padding:9px 10px;border-radius:12px;border:0;background:none;color:var(--text);font:inherit;text-align:left;cursor:pointer}
.item:hover:not(:disabled){background:#2c2c2c}
.item.cur{background:var(--lime);color:var(--ink)}
.item.cur small{color:var(--ink)}
.item:disabled{opacity:.4;cursor:not-allowed;background:transparent!important}
.item .dot{width:16px;height:16px;border:1px solid #ffffff40;box-shadow:none}
.item small{margin-left:auto;color:var(--muted);font-size:12px}
.temps{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:10px}
.temps label{display:flex;flex-direction:column;gap:4px;background:var(--card);border-radius:14px;padding:8px 12px;font-size:12px;color:var(--muted)}
.temps input,.poop input{background:var(--card2);border:1px solid var(--line);border-radius:10px;color:var(--text);padding:8px 10px;font:inherit;font-size:15px;width:100%;outline:none}
.temps input:focus,.poop input:focus{border-color:var(--lime)}
.ogroup{display:grid;grid-template-columns:1fr 1fr;gap:8px 14px}
.osep{height:1px;background:var(--line);margin:12px 0}
.opt{display:flex;align-items:center;justify-content:space-between;gap:10px;background:var(--card);border-radius:999px;padding:4px 4px 4px 16px;font-size:13px}
.seg{display:inline-flex;background:var(--card2);border-radius:999px;padding:3px}
.seg button{background:none;border:0;color:var(--muted);padding:5px 13px;border-radius:999px;font:inherit;font-size:12px;cursor:pointer}
.seg button.on{background:var(--lime);color:var(--ink);font-weight:700}
.opt input{width:84px;background:var(--card2);border:1px solid var(--line);border-radius:999px;color:var(--text);padding:6px 10px;font:inherit;font-size:13px;outline:none}
.opt input:focus{border-color:var(--lime)}
.notower .note{margin-top:8px;font-size:12px;color:var(--muted)}
.msgbar{flex:none;padding:0 32px;font-size:12px;line-height:1.5;max-height:96px;overflow-y:auto}
.msgbar:empty{display:none}
.msgbar>div{margin-top:6px}
.bad{color:var(--bad)}.warnmsg{color:var(--warn)}
.feet{flex:none;display:flex;gap:10px;align-items:center;justify-content:flex-end;padding:16px 32px;border-top:1px solid var(--line);background:var(--bg)}
.btn{height:44px;padding:0 20px;border-radius:999px;border:1px solid var(--line);background:transparent;color:var(--text);font:inherit;font-weight:600;cursor:pointer}
.btn.pri{background:var(--lime);border-color:var(--lime);color:var(--ink)}
.btn:disabled{opacity:.45;cursor:default}
.sk{background:linear-gradient(90deg,#1b1b1b 25%,#262626 50%,#1b1b1b 75%);background-size:200% 100%;animation:shimmer 1.2s linear infinite;border-radius:14px;margin-bottom:14px}
.sk-head{height:40px;width:260px;border-radius:10px;margin-bottom:10px}
.sk-line{height:12px;width:120px;border-radius:6px;margin:22px 0 10px}
.sk-line.short{width:90px}
.sk-card{height:104px}.sk-card.small{height:64px}.sk-grid{height:150px}
@keyframes shimmer{0%{background-position:100% 0}100%{background-position:-100% 0}}
body.loading .wrap>*:not(#skel){display:none}
body:not(.loading) #skel{display:none}
body.loading .feet button{visibility:hidden}
</style></head><body>
<div class="wrap">
  <div id="skel" aria-hidden="true">
    <div class="sk sk-head"></div><div class="sk sk-line"></div>
    <div class="sk sk-card"></div>
    <div class="sk sk-line short"></div><div class="sk sk-card small"></div>
    <div class="sk sk-line short"></div><div class="sk sk-card small"></div>
    <div class="sk sk-line short"></div><div class="sk sk-grid"></div>
  </div>
  <div class="head"><h1>Send print job</h1><div class="sub" id="device">Flashforge · OpenCreator</div></div>
  <div class="card job"><div class="thumbbox"><img id="thumb" hidden alt=""><span id="thumbph" aria-hidden="true">&#9635;</span></div>
    <div class="info"><div class="jobname" id="name"></div><div class="chips"><span class="chip" id="facts"></span><span class="chip lime" id="ready">Reading</span></div></div></div>

  <div class="sec"><div class="sechead"><h2>Printer</h2></div>
    <div class="prow"><div class="pcard"><span class="dot"></span><div><b id="pname">Printer</b><small id="paddr"></small></div><span class="badge" id="pstate">-</span></div>
    <button class="ic" id="refresh" aria-label="Refresh printer">↻</button></div>
  </div>

  <div class="sec" id="mapbox"><div class="sechead"><h2>Filaments</h2><div class="machine" id="machine" aria-label="Toolchanger"></div><button class="link" id="auto">Auto match</button></div>
    <div class="fil" id="fil"></div>
  </div>

  <div class="sec"><div class="sechead"><h2>Temperatures (°C)</h2></div><div id="temperatures" class="temps"></div></div>

  <div class="sec"><div class="sechead"><h2>This print only</h2></div>
    <div class="ogroup" id="optA"></div>
    <div class="osep"></div>
    <div class="ogroup" id="optB"></div>
  </div>
</div>
<div class="msgbar" id="message"></div>
<div class="feet"><button id="skip" class="btn">Send unchanged</button><button id="cancel" class="btn">Cancel</button><button id="apply" class="btn pri" disabled>Send</button></div>
<script>
document.body.classList.add('loading');
const job=__JOB__;const $=id=>document.getElementById(id);let view=null,mapping={},busy=false,opts={buildplate_check:true},tempsBuilt=false,ntBuilt=false;
const send=m=>window.orca.postMessage(m);
const text=(tag,value,cls)=>{const e=document.createElement(tag);e.textContent=value;if(cls)e.className=cls;return e};
function extruderLabel(e){const m=/^extruder(\d+)$/i.exec(e||'');return m?'Extruder '+(+m[1]+1):(e||'Extruder')}
function rgb(c){let t=(c||'').replace('#','');if(t.length===3)t=t.split('').map(x=>x+x).join('');if(!/^[0-9a-f]{6}$/i.test(t))return null;return[0,2,4].map(i=>parseInt(t.substr(i,2),16))}
function ink(c){const v=rgb(c);if(!v)return'#fff';return(0.299*v[0]+0.587*v[1]+0.114*v[2])>150?'#141821':'#fff'}
function sameMat(a,b){const f=s=>(s||'').replace(/[^A-Za-z0-9]/g,'').toUpperCase();return f(a)===f(b)}
function mismatch(t,l){return !!(l&&l.filled&&!sameMat(t.material,l.material))}
$('name').textContent=job.name;
$('facts').textContent=job.time||'';
if(job.thumbnail){$('thumb').src='data:image/png;base64,'+job.thumbnail;$('thumb').hidden=false;$('thumbph').hidden=true}
function problems(){const out=[];if(!view)return['-'];if(view.blocked)out.push(view.blocked);
 if(view.afc&&!view.bypass){const seen={};for(const t of job.tools){const n=mapping[t.tool],l=view.lanes.find(x=>x.name==n);
  if(!l)out.push('Extruder '+(t.tool+1)+' has no lane.');else if(!l.filled)out.push('Extruder '+(t.tool+1)+': lane '+n+' is empty.');
  else if(seen[n]&&!view.share)out.push(n+' is assigned twice.');seen[n]=1}}return out}
function warnings(){const out=[];if(!view||!view.afc||view.bypass)return out;for(const t of job.tools){const l=view.lanes.find(x=>x.name==mapping[t.tool]);
 if(mismatch(t,l))out.push('Extruder '+(t.tool+1)+' was sliced as '+t.material+', but lane '+l.name+' has '+l.material+'.')}return out}
function drawMachine(){const box=$('machine');box.textContent='';
 for(let i=0;i<4;i++){const t=job.tools.find(x=>x.tool===i),l=t&&view.lanes.find(x=>x.name===mapping[i]);
  const slot=text('div','','head-slot'+(t?' used':''));const colour=(t&&(t.colour||(l&&l.colour)))||'#8792a2';
  slot.style.setProperty('--tool',colour[0]=='#'?colour:'#'+colour);
  slot.append(text('span','#'+(i+1),'head-id'),text('span',t?(mapping[i]||'unmapped'):'not used','head-lane'));box.append(slot)}}
function drawFil(){const box=$('fil');box.textContent='';
 for(const t of job.tools){const lane=view.lanes.find(x=>x.name==mapping[t.tool]);const col=document.createElement('div');col.className='col';
  const slot=document.createElement('button');slot.type='button';slot.className='slot';
  slot.setAttribute('aria-haspopup','listbox');slot.setAttribute('aria-expanded','false');
  const mat=document.createElement('div');mat.className='mat';mat.textContent=t.material||'-';mat.style.background=t.colour||'#555';mat.style.color=ink(t.colour);
  const sid=document.createElement('div');sid.className='sid';const laneCol=lane&&lane.filled?lane.colour:'#0b0b0b';
  sid.style.background=laneCol||'#0b0b0b';sid.style.color=ink(laneCol);sid.textContent=(t.tool+1)+' ⌄';
  slot.onclick=e=>{e.stopPropagation();toggleMenu(col,slot)};
  const menu=document.createElement('div');menu.className='menu';menu.setAttribute('role','listbox');
  for(const l of view.lanes){const b=document.createElement('button');b.type='button';b.className='item'+(l.name==mapping[t.tool]?' cur':'');b.setAttribute('role','option');
   b.disabled=!l.filled;
   const d=document.createElement('span');d.className='dot';d.style.background=l.filled?l.colour:'#0b0b0b';
   b.append(d,text('b',extruderLabel(l.extruder)),text('small',l.filled?(l.material||'no material'):'disabled'));
   b.onclick=e=>{e.stopPropagation();closeMenus();choose(t.tool,l.name)};menu.append(b)}
  slot.append(mat,sid);col.append(slot,menu,text('div',t.grams?t.grams.toFixed(1)+' g':'','gr'));box.append(col)}}
function closeMenus(){document.querySelectorAll('.menu.open').forEach(m=>m.classList.remove('open'));document.querySelectorAll('.slot[aria-expanded=true]').forEach(b=>b.setAttribute('aria-expanded','false'))}
function toggleMenu(col,slot){const m=col.querySelector('.menu');const was=m.classList.contains('open');closeMenus();if(!was){m.classList.add('open');slot.setAttribute('aria-expanded','true');
 m.classList.toggle('right',col.getBoundingClientRect().left>document.body.clientWidth/2)}}
document.addEventListener('click',e=>{if(!e.target.closest('.col'))closeMenus()});
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeMenus()});
function choose(tool,lane){if(!view.share)for(const k in mapping)if(k!=tool&&mapping[k]==lane)mapping[k]=mapping[tool];mapping[tool]=lane;draw()}
function segRow(id,label,on,handler){const row=document.createElement('div');row.className='opt';const l=document.createElement('span');l.textContent=label;
 const seg=document.createElement('div');seg.className='seg';const yes=document.createElement('button'),no=document.createElement('button');
 yes.textContent='Yes';no.textContent='No';yes.className=on?'on':'';no.className=on?'':'on';
 yes.onclick=()=>handler(true);no.onclick=()=>handler(false);seg.append(yes,no);row.append(l,seg);return row}
function drawOptions(){const a=$('optA'),b=$('optB');a.textContent='';b.textContent='';
 const put=(box,id,label)=>box.append(segRow(id,label,!!opts[id],v=>{opts[id]=v;draw()}));
 // what the plugin offers comes from the server, so no switch is shown that it doesn't handle
 const offered=new Set(view.options.map(o=>o.id));
 if(offered.has('bed_leveling'))put(a,'bed_leveling','Bed leveling');
 put(a,'buildplate_check','Build plate check');if(view.timelapse)put(a,'timelapse','Timelapse');
 for(const o of view.options){if(o.id==='bed_leveling')continue;put(b,o.id,o.label)}
 drawNotower(b)}
function drawNotower(box){const n=view.notower;if(!n)return;
 const row=segRow('notower','Notower (purge into bucket)',!!opts.notower,v=>{opts.notower=v;draw()});
 row.title='Needs a poop bucket fitted on the printer; a nozzle brush is recommended. For prints without a prime tower.';box.append(row);
 if(opts.notower){const g=document.createElement('div');g.className='opt';g.append(text('span','Grams per tool change'));
  const i=document.createElement('input');i.type='number';i.min='0.01';i.max='100';i.step='0.01';i.value=opts.poop;i.id='poop';
  i.oninput=e=>{opts.poop=Number(e.target.value)};g.append(i);box.append(g)}}
function addTemp(box,key,label,value,min,max){const l=document.createElement('label');l.textContent=label;const i=document.createElement('input');i.type='number';i.min=min;i.max=max;i.step=1;i.value=value;i.dataset.temp=key;l.append(i);box.append(l)}
function buildTemps(state){const grid=$('temperatures');grid.textContent='';const temps=state.temperatures;
 addTemp(grid,'bed','Bed',temps.bed,0,120);if(state.chamber)addTemp(grid,'chamber','Chamber',temps.chamber,0,100);
 for(const t of job.tools)addTemp(grid,'hotend'+t.tool,'Extruder '+(t.tool+1),temps.hotends[t.tool],50,320)}
function temperatures(){const out={hotends:{}};document.querySelectorAll('[data-temp]').forEach(i=>{const key=i.dataset.temp;if(key.startsWith('hotend'))out.hotends[key.slice(6)]=Number(i.value);else out[key]=Number(i.value)});return out}
function problemsOk(){return problems().length===0}
function draw(){if(!view)return;$('mapbox').hidden=!view.afc||view.bypass||!job.tools.length;
 if(!$('mapbox').hidden){drawFil();drawMachine()}
 $('auto').hidden=$('mapbox').hidden;drawOptions();
 const bad=problems(),warn=warnings(),m=$('message');m.textContent='';if(bad.length)m.append(text('div',bad.join(' '),'bad'));if(warn.length)m.append(text('div',warn.join(' '),'warnmsg'));
 if(view.printing)m.append(text('div',view.queue_uploads?'The printer is printing. With Send, Moonraker adds this file to its queue.':'The printer is printing and Moonraker has queue_gcode_uploads off: the file will be saved but not queued.','warnmsg'));
 $('apply').disabled=busy||bad.length>0;for(const id of['refresh','auto','cancel','skip'])$(id).disabled=busy}
function stateLabel(st,blocked){const v=(st||'').toLowerCase();
 if(v==='printing'||v==='paused')return'Busy';if(v==='error')return'Error';
 if(['standby','ready','idle','complete','cancelled'].includes(v))return blocked?'Not ready':'Ready';
 return st||'Unknown'}
function load(state){const first=!view;const before=mapping;view=state;
 const lanes=new Set(state.lanes.map(l=>l.name));const kept={};
 if(!first)for(const k in before)if(lanes.has(before[k]))kept[k]=before[k];
 mapping=Object.assign({},state.mapping,kept);document.body.classList.remove('loading');
 if(state.device)$('device').textContent=state.device;
 $('pstate').textContent=stateLabel(state.state,state.blocked);if(state.printer){$('pname').textContent=state.printer.name||'Printer';$('paddr').textContent=state.printer.address||''}
 if(!('initialized' in opts)){for(const o of state.options)opts[o.id]=o.on;opts.buildplate_check=state.buildplate_check!==false;if(state.timelapse)opts.timelapse=state.timelapse.on;
  if(state.notower){opts.notower=!!state.notower.on;opts.poop=state.notower.grams}opts.initialized=true}
 if(!tempsBuilt){buildTemps(state);tempsBuilt=true}
 $('ready').textContent=state.blocked?'Not ready':'Ready';draw()}
function options(){const out=Object.assign({},opts);delete out.initialized;delete out.notower;delete out.poop;delete out.timelapse;return out}
window.orca.onMessage(d=>{if(d.kind=='progress'){$('message').textContent='';$('message').append(text('div',d.message,'warnmsg'));return}busy=false;if(d.kind=='state')load(d);else if(d.kind=='mapping'){mapping=d.mapping;draw()}
 else if(d.kind=='error'){document.body.classList.remove('loading');$('message').textContent='';$('message').append(text('div',d.message,'bad'));$('apply').disabled=!view;for(const id of['refresh','auto','cancel','skip'])$(id).disabled=false}});
$('refresh').onclick=()=>{busy=true;draw();send({action:'read'})};$('auto').onclick=()=>send({action:'auto'});
$('cancel').onclick=()=>send({action:'cancel'});$('skip').onclick=()=>send({action:'skip'});
document.addEventListener('keydown',e=>{if(e.key==='Enter'&&e.target.matches('input[data-temp]'))e.target.blur()});
$('apply').onclick=()=>{busy=true;draw();send({action:'apply',mapping,options:options(),temperatures:temperatures(),
 timelapse:view.timelapse?!!opts.timelapse:null,
 notower:view.notower?{on:!!opts.notower,grams:Number(opts.poop)}:null})};
send({action:'read'});
</script></body></html>
"""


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

    def __init__(self, client, job, path, printer_name=""):
        self.client = client
        self.printer = {"name": printer_name or "Printer",
                        "address": re.sub(r"^https?://", "", client.base or "")}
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
        self.working.acquire()
        try:
            if message["action"] == "read":
                self.last_snapshot = self.client.snapshot()
                self.post(view_state(self.last_snapshot, self.job, self.prefs, self.printer))
            else:
                self.post({"kind": "progress", "message": "Sending to the printer..."})
                apply_setup(self.client, self.job, self.path, message)
                # temperatures are deliberately not remembered: they belong to the
                # filament and the file, so each send starts from the sliced values
                saved = message.get("options") or {}
                remembered = {"timelapse": message.get("timelapse"),
                              "options": {k: v for k, v in saved.items() if k != "buildplate_check"},
                              "buildplate_check": saved.get("buildplate_check", True),
                              "mapping": message.get("mapping") or {}}
                if message.get("notower") is not None:  # single-tool sends don't offer it
                    remembered["notower"] = message["notower"]
                self.prefs.save(**remembered)
                self.finish("continue")
        except (SetupError, OSError, ValueError, KeyError, TypeError) as error:
            log("send failed: %s" % error)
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
                job["device"] = urllib.parse.urlsplit(address if "://" in address else "http://" + address).hostname or address
                session = SetupSession(Moonraker(address, str(get("printhost_apikey") or "")), job, path,
                                       str(get("printer_settings_id") or get("printer_model") or ""))
                session.window = orca.host.ui.create_window(
                    html=page_html(job), title="OpenCreator Send", width=640, height=760,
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
