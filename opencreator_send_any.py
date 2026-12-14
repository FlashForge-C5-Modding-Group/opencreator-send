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
    command, separator, comment = command.partition(";")
    command = command.rstrip()
    for name, value in overrides.items():
        command = re.sub(r"\s+" + name + r"=\S+", "", command, flags=re.I)
        command += " %s=%s" % (name, ("%g" % value) if isinstance(value, (int, float)) else value)
    return command + (" ;" + comment if separator else "")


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
    command = explicit.group(1).split(";", 1)[0] if explicit else start_command(header, footer)
    # Orca can put the height only in the trailing settings, beyond the
    # firmware's header window. Preserve a height already set by the slicer.
    height = re.search(r"(?:^|\s)FIRST_LAYER_HEIGHT=(\S+)", command, re.I)
    first_layer = None
    for value in (height[1] if height else "", stats.get("first_layer_height", ""),
                  stats.get("initial_layer_print_height", "")):
        if re.fullmatch(r"[0-9]*\.?[0-9]+", value) and 0 < float(value) <= 2:
            first_layer = float(value)
            break
    return {
        "name": name or os.path.basename(path),
        "tools": tools,
        "temperatures": job_temperatures(command, tools),
        "explicit_start": bool(explicit),
        "first_layer": first_layer,
        "missing_height": not height and first_layer is not None,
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
    start_pattern = re.compile(rb"^C5_PRINT_START\b", re.I)
    start_seen = bool(overrides and not explicit)
    with open(source, "rb") as reader, open(target, "wb") as writer:
        if prefix:
            writer.write(prefix.encode())
        for line in reader:
            stripped = line.strip()
            if old_poop and old_poop.match(line.rstrip(b"\r\n")):
                continue
            if start_pattern.match(stripped):
                if start_seen:
                    raise SetupError("Multiple print starts detected. Check the start G-code before sending.")
                start_seen = True
            if edit_start and start_seen:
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
    options = request.get("options") or {}
    overrides = job_overrides(snap, options)
    overrides.update(temperature_overrides(job, request.get("temperatures")))
    if "bed_leveling" in options:
        if "bed_leveling" not in snap["switches"] or type(options["bed_leveling"]) is not bool:
            raise SetupError("Bed leveling is unavailable. Refresh and check the selection.")
        # A file parameter takes precedence over the printer switch. Keep the
        # firmware's automatic start when no rewrite is needed.
        if job.get("missing_height"):
            overrides["FIRST_LAYER_HEIGHT"] = job["first_layer"]
        if overrides or job.get("explicit_start"):
            overrides["BED_LEVELING"] = int(options["bed_leveling"])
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
            options.append({"id": switch, "label": label, "on": bool(on),
                            "printer": snap["switches"][switch]})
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
        "timelapse": timelapse_state,
        "notower": notower,
    }


# --- the window

PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><style>
*{box-sizing:border-box}[hidden]{display:none!important}
body{margin:0;padding:0;font:14px/1.45 Inter,ui-sans-serif,system-ui,-apple-system,Segoe UI,sans-serif;background:var(--orca-bg,#f2f5fa);color:var(--orca-fg,#202938);display:flex;flex-direction:column;min-height:100vh}
body:before{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;background:radial-gradient(circle at 8% 0%,color-mix(in srgb,var(--orca-accent,#5865e8) 16%,transparent),transparent 36%),radial-gradient(circle at 100% 30%,color-mix(in srgb,#20b8a6 12%,transparent),transparent 34%)}
.wrap{width:min(1080px,100%);margin:0 auto;padding:24px 20px 12px;flex:1}
h1{font-size:25px;line-height:1.15;margin:0 0 6px;overflow-wrap:anywhere;font-weight:750;letter-spacing:-.035em}
.eyebrow{font-size:11px;font-weight:750;letter-spacing:.11em;text-transform:uppercase;opacity:.6;margin:0 0 5px;overflow-wrap:anywhere}
h2{font-size:11px;margin:0;opacity:.58;letter-spacing:.11em;text-transform:uppercase;font-weight:750}
.hero{display:flex;gap:20px;align-items:center;padding:22px;border:1px solid color-mix(in srgb,var(--orca-accent,#5865e8) 18%,transparent);border-radius:20px;background:linear-gradient(135deg,color-mix(in srgb,var(--orca-accent,#5865e8) 13%,transparent),color-mix(in srgb,currentColor 3%,transparent));box-shadow:0 14px 38px #18213a12}
.hero-art{flex:0 0 auto;display:grid;place-items:center;width:106px;height:106px;border-radius:18px;color:var(--orca-accent,#5865e8);background:color-mix(in srgb,var(--orca-accent,#5865e8) 10%,transparent)}
.hero-art svg{width:76px;height:76px}.hero img{width:106px;height:106px;object-fit:contain;border-radius:14px;border:1px solid #0001;background:#fff}
.dim{opacity:.64;font-size:12px;line-height:1.55}.hero .dim{font-size:13px}
.card{border:1px solid color-mix(in srgb,currentColor 8%,transparent);border-radius:16px;padding:18px;margin-top:16px;background:color-mix(in srgb,var(--orca-bg,#fff) 88%,transparent);box-shadow:0 8px 24px #18213a09;backdrop-filter:blur(12px)}
.section-head{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:14px}
.machine{display:flex;align-items:flex-end;justify-content:flex-end;gap:8px;padding:3px 0}
.head-slot{--tool:#8792a2;display:flex;flex-direction:column;align-items:center;min-width:50px;padding:5px 4px;border-radius:10px;color:#8792a2;opacity:.48;transition:transform .18s,opacity .18s,background .18s}
.head-slot svg{width:38px;height:48px}.head-slot.used{opacity:1;color:var(--tool);background:color-mix(in srgb,var(--tool) 10%,transparent);transform:translateY(-3px)}
.head-slot .head-id{margin-top:-3px;font-size:11px;font-weight:800;color:var(--orca-fg,#202938)}
.head-slot .head-lane{max-width:62px;overflow:hidden;text-overflow:ellipsis;font-size:9px;white-space:nowrap;opacity:.72}
.lane-grid{display:grid;gap:10px}.lane-row{display:grid;grid-template-columns:minmax(140px,1fr) auto auto minmax(210px,1.25fr) auto;align-items:center;gap:12px;padding:11px 12px;border:1px solid color-mix(in srgb,currentColor 7%,transparent);border-radius:12px;background:color-mix(in srgb,currentColor 2.5%,transparent)}
.lane-tool{display:flex;align-items:center;gap:8px;font-weight:700}.lane-material{font-size:11px;opacity:.58}.lane-arrow{opacity:.35}
.dot{display:inline-block;flex:0 0 auto;width:12px;height:12px;border-radius:50%;border:1px solid #0002;box-shadow:0 0 0 3px color-mix(in srgb,currentColor 5%,transparent)}
select{width:100%;padding:9px 10px;background:var(--orca-bg,#fff);color:inherit;border:1px solid color-mix(in srgb,currentColor 13%,transparent);border-radius:9px;font-size:13px;outline:none}
select:focus,input:focus{border-color:var(--orca-accent,#5865e8);box-shadow:0 0 0 3px color-mix(in srgb,var(--orca-accent,#5865e8) 13%,transparent)}
label{display:flex;align-items:center;gap:8px;padding:6px 0;cursor:pointer;font-size:13px}label input{vertical-align:-1px}input[type=checkbox]{width:15px;height:15px;accent-color:var(--orca-accent,#5865e8)}
.tempgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(125px,1fr));gap:10px;margin:0 0 12px}
.tempgrid label{display:block;padding:10px 11px;border:1px solid color-mix(in srgb,currentColor 7%,transparent);border-radius:11px;background:color-mix(in srgb,currentColor 2.5%,transparent);font-size:11px;font-weight:650;opacity:.8}
.tempgrid input{width:100%;margin-top:5px;padding:7px 8px;background:var(--orca-bg,#fff);color:inherit;border:1px solid color-mix(in srgb,currentColor 12%,transparent);border-radius:8px;font-size:16px;font-weight:650;outline:none}
.pill{display:inline-flex;align-items:center;gap:6px;padding:4px 11px;border-radius:20px;font-size:12px;font-weight:750;margin-top:10px;background:color-mix(in srgb,var(--orca-accent,#2a7) 16%,transparent);color:color-mix(in srgb,var(--orca-accent,#2a7) 60%,var(--orca-fg,#202938))}
.pill:before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor;box-shadow:0 0 0 3px color-mix(in srgb,currentColor 12%,transparent)}
.warn{color:#b86e00}.bad{color:#d03030}#message{min-height:20px;margin-top:12px;font-size:13px;line-height:1.55}#status{font-weight:650}
.feet{display:flex;gap:9px;padding:14px 20px;justify-content:flex-end;align-items:center;flex-wrap:wrap;border-top:1px solid color-mix(in srgb,currentColor 8%,transparent);background:color-mix(in srgb,var(--orca-bg,#fff) 86%,transparent);backdrop-filter:blur(16px);position:sticky;bottom:0}.feet .gap{flex:1}
button{padding:9px 16px;cursor:pointer;border:1px solid color-mix(in srgb,currentColor 12%,transparent);border-radius:9px;background:var(--orca-bg,#fff);color:inherit;font-size:13px;font-weight:650;transition:transform .12s,filter .12s,box-shadow .12s}
button.main{padding:10px 20px;background:linear-gradient(135deg,var(--orca-accent,#5865e8),color-mix(in srgb,var(--orca-accent,#5865e8) 72%,#20b8a6));color:#fff;border:0;box-shadow:0 5px 14px color-mix(in srgb,var(--orca-accent,#5865e8) 24%,transparent)}
button.main:disabled{opacity:.45;box-shadow:none}button:disabled{opacity:.45;cursor:default}button:not(:disabled):hover{filter:brightness(1.06);transform:translateY(-1px)}
.toolname{font-weight:700}.grams{opacity:.55;font-size:11px;white-space:nowrap}
.notower{display:flex;align-items:center;column-gap:14px;flex-wrap:wrap}.notower .poop{opacity:.85;flex-basis:100%;padding:2px 0 4px 23px}.notower .poop input{width:72px;padding:5px 7px;background:var(--orca-bg,#fff);color:inherit;border:1px solid color-mix(in srgb,currentColor 12%,transparent);border-radius:7px;font-size:13px;outline:none}.notower .warn{flex-basis:100%;font-size:12px;padding:0 0 6px 23px}
@media(max-width:700px){.wrap{padding:14px 12px 8px}.hero{padding:16px;gap:14px}.hero-art,.hero img{width:76px;height:76px}.hero-art svg{width:56px;height:56px}h1{font-size:21px}.section-head{align-items:flex-start;flex-direction:column}.machine{align-self:center}.lane-row{grid-template-columns:1fr auto auto;gap:8px}.lane-row>.lane-tool{grid-column:1;grid-row:1}.lane-row>.grams{grid-column:2;grid-row:1}.lane-row>.dot{grid-column:3;grid-row:1}.lane-row>.lane-arrow{display:none}.lane-row>div:nth-child(4){grid-column:1/-1;grid-row:2}.card{padding:14px}.feet{padding:12px}.feet .gap{display:none}}
</style></head><body>
<div class="wrap">
<div class="hero"><div class="hero-art"><img id="thumb" hidden alt=""><svg id="hero-tool" viewBox="0 0 80 80" aria-hidden="true"><path d="M22 10h36v12H22z" fill="currentColor" opacity=".32"/><path d="M27 22h26v25l-7 11h-12l-7-11z" fill="none" stroke="currentColor" stroke-width="4" stroke-linejoin="round"/><path d="M34 58h12l-6 14z" fill="currentColor"/><path d="M15 31h8M57 31h8M17 42h7M56 42h7" stroke="currentColor" stroke-width="3" stroke-linecap="round" opacity=".55"/><circle cx="40" cy="34" r="5" fill="currentColor" opacity=".5"/></svg></div><div><div class="eyebrow" id="device"></div><h1 id="name"></h1><div class="dim" id="facts"></div><div class="pill" id="status">Reading the printer...</div></div></div>
<div id="mapbox" class="card" hidden><div class="section-head"><h2>Filament to lane</h2><div class="machine" id="machine" aria-label="Toolchanger"></div></div><div id="map" class="lane-grid"></div></div>
<div class="card"><h2>This print only</h2><div id="temperatures" class="tempgrid"></div><div id="options"></div>
<label id="plate"><input type="checkbox" id="buildplate_check" checked> Build plate check</label>
<div id="nt" class="notower" hidden title="For prints sliced without a prime tower: after each tool change, the new tool purges this much filament into the bucket."><label><input type="checkbox" id="notower"> Notower: purge into the bucket after each tool change (no prime tower)</label><label class="poop"><input type="number" id="poop" min="0.01" max="100" step="0.01"> g per tool change</label><div class="warn">Needs a poop bucket fitted on the printer; a nozzle brush is recommended.</div></div>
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
$('name').textContent=job.name;$('device').textContent=job.device||'';
$('facts').textContent=[job.time,job.tools.map(t=>'T'+t.tool+' '+t.material).join(', ')].filter(Boolean).join(' | ');
$('hero-tool').toggleAttribute('hidden',!!job.thumbnail);if(job.thumbnail){$('thumb').src='data:image/png;base64,'+job.thumbnail;$('thumb').hidden=false}
function problems(){const out=[];if(!view)return ['-'];if(view.blocked)out.push(view.blocked);
 if(view.afc&&!view.bypass){const seen={};for(const t of job.tools){const n=mapping[t.tool],l=view.lanes.find(x=>x.name==n);
  if(!l)out.push('T'+t.tool+' has no lane.');else if(!l.filled)out.push('T'+t.tool+': '+n+' has no filament.');
  else if(seen[n]&&!view.share)out.push(n+' is used twice.');seen[n]=1}}return out}
function warnings(){const out=[];if(!view||!view.afc||view.bypass)return out;for(const t of job.tools){const l=view.lanes.find(x=>x.name==mapping[t.tool]);
 if(l&&l.material&&t.material&&l.material.replace(/\W/g,'').toUpperCase()!=t.material.replace(/\W/g,'').toUpperCase())out.push('T'+t.tool+' was sliced for '+t.material+', '+l.name+' has '+l.material+'.')}return out}
function drawMachine(){const box=$('machine');box.textContent='';for(let i=0;i<4;i++){const t=job.tools.find(x=>x.tool===i),l=t&&view.lanes.find(x=>x.name===mapping[i]);
 const slot=text('div','','head-slot'+(t?' used':''));slot.dataset.tool=i;const colour=(t&&(t.colour||(l&&l.colour)))||'#8792a2';slot.style.setProperty('--tool',colour[0]=='#'?colour:'#'+colour);
 slot.innerHTML='<svg viewBox="0 0 44 58" aria-hidden="true"><path d="M9 3h26v9H9z" fill="currentColor" opacity=".3"/><path d="M12 12h20v23l-5 8h-10l-5-8z" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linejoin="round"/><path d="M19 43h6l-3 11z" fill="currentColor"/><path d="M16 21h12M16 27h12" stroke="currentColor" stroke-width="2" opacity=".45"/></svg>';
 const id=text('span','T'+i,'head-id'),lane=text('span',t?(mapping[i]||'unmapped'):'parked','head-lane');slot.append(id,lane);box.append(slot)}}
function drawMap(){const grid=$('map');grid.textContent='';for(const t of job.tools){const r=text('div','','lane-row');
 const a=text('div','T'+t.tool+' '+t.material,'lane-tool');a.prepend(dot(t.colour));
 const g=text('div',t.grams?t.grams.toFixed(1)+' g':'','grams');
 const arrow=text('span','→','lane-arrow');const c=document.createElement('div'),s=document.createElement('select');s.dataset.tool=t.tool;
 for(const l of view.lanes){const o=document.createElement('option');o.value=l.name;o.textContent=l.name+' ('+l.extruder+') '+(l.filled?l.material||'unset':'empty');s.append(o)}
 s.value=mapping[t.tool]||'';s.onchange=()=>choose(t.tool,s.value);c.append(s);
 const l=view.lanes.find(x=>x.name===mapping[t.tool]);r.append(a,g,arrow,c,dot(l?l.colour:''));grid.append(r)}}
function choose(tool,lane){if(!view.share)for(const k in mapping)if(k!=tool&&mapping[k]==lane)mapping[k]=mapping[tool];mapping[tool]=lane;draw()}
function draw(){if(!view)return;$('mapbox').hidden=!view.afc||view.bypass||!job.tools.length;if(!$('mapbox').hidden){drawMap();drawMachine()}
 const bad=problems(),warn=warnings(),m=$('message');m.textContent='';if(bad.length)m.append(text('div',bad.join(' '),'bad'));if(warn.length)m.append(text('div',warn.join(' '),'warn'));
 if(view.printing)m.append(text('div',view.queue_uploads?'The printer is printing. With Upload and Print, Moonraker adds this file to its print queue.':'The printer is printing, and Moonraker has queue_gcode_uploads off, so this file will be stored but not queued or printed.','warn'));
 $('apply').disabled=busy||bad.length>0;for(const id of ['refresh','auto','cancel','skip'])$(id).disabled=busy;
 $('auto').hidden=$('mapbox').hidden}
function addTemp(box,key,label,value,min,max){const l=document.createElement('label');l.textContent=label+' (°C)';const i=document.createElement('input');i.type='number';i.min=min;i.max=max;i.step=1;i.value=value;i.dataset.temp=key;l.append(i);box.append(l)}
function load(state){
 const prev=document.querySelector('[data-option="bed_leveling"]')?.checked;
 view=state;mapping=Object.assign({},state.mapping);if(state.device)$('device').textContent=state.device;
 $('status').textContent='Printer: '+(state.state||'unknown');const box=$('options');box.textContent='';
 const grid=$('temperatures'),temps=state.temperatures;grid.textContent='';
 addTemp(grid,'bed','Bed',temps.bed,0,120);if(state.chamber)addTemp(grid,'chamber','Chamber',temps.chamber,0,100);
 for(const t of job.tools)addTemp(grid,'hotend'+t.tool,'T'+t.tool+' nozzle',temps.hotends[t.tool],50,320);
 for(const o of state.options){const l=document.createElement('label'),i=document.createElement('input');i.type='checkbox';i.dataset.option=o.id;i.checked=o.id==='bed_leveling'?(prev??o.on):o.on;l.append(i,' '+o.label);box.append(l);
 if(o.id==='bed_leveling'){
   const info=text('div','','dim');info.id='meshInfo';info.style.cssText='margin:0 0 8px 24px;font-size:12px;line-height:1.5';
   i.setAttribute('aria-describedby',info.id);info.setAttribute('aria-live','polite');box.append(info);
   const explain=()=>{info.textContent=(i.checked?'Probe a fresh mesh':'Use the saved default mesh if available')+
     (job.first_layer?' · First layer '+job.first_layer+' mm':' · First layer unspecified')+
     (i.checked!==o.printer?' · Overrides printer setting':'');};
   i.onchange=explain;explain();
 }}
 const t=state.timelapse;$('tl').hidden=!t;if(t){$('timelapse').checked=t.on;
  $('tlnote').textContent=!t.enabled||t.mode!='layermacro'?'(ticking this turns on layer timelapse on the printer)':''}
 const n=state.notower;$('nt').hidden=!n;if(n){$('notower').checked=n.on;$('poop').value=n.grams}$('poop').disabled=!$('notower').checked;
 draw()}
$('notower').onchange=()=>{$('poop').disabled=!$('notower').checked};
function options(){const out={buildplate_check:$('buildplate_check').checked};document.querySelectorAll('[data-option]').forEach(i=>out[i.dataset.option]=i.checked);return out}
function temperatures(){const out={hotends:{}};document.querySelectorAll('[data-temp]').forEach(i=>{const key=i.dataset.temp;if(key.startsWith('hotend'))out.hotends[key.slice(6)]=Number(i.value);else out[key]=Number(i.value)});return out}
window.orca.onMessage(d=>{busy=false;if(d.kind=='state')load(d);else if(d.kind=='mapping'){mapping=d.mapping;draw()}
 else if(d.kind=='error'){if(!view){$('status').textContent='';}$('message').textContent='';$('message').append(text('div',d.message,'bad'));$('apply').disabled=!view;for(const id of ['refresh','auto','cancel','skip'])$(id).disabled=false}});
$('refresh').onclick=()=>{busy=true;draw();send({action:'read'})};$('auto').onclick=()=>{send({action:'auto'})};
$('cancel').onclick=()=>send({action:'cancel'});$('skip').onclick=()=>send({action:'skip'});
$('apply').onclick=()=>{busy=true;draw();send({action:'apply',mapping,options:options(),temperatures:temperatures(),timelapse:view.timelapse?$('timelapse').checked:null,
 notower:view.notower?{on:$('notower').checked,grams:Number($('poop').value)}:null})};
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
                # temperatures are deliberately not remembered: they belong to the
                # filament and the file, so each send starts from the sliced values
                remembered = {"timelapse": message.get("timelapse"),
                              "options": message.get("options") or {},
                              "mapping": message.get("mapping") or {}}
                if message.get("notower") is not None:  # single-tool sends don't offer it
                    remembered["notower"] = message["notower"]
                self.prefs.save(**remembered)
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
                job["device"] = urllib.parse.urlsplit(address if "://" in address else "http://" + address).hostname or address
                session = SetupSession(Moonraker(address, str(get("printhost_apikey") or "")), job, path)
                session.window = orca.host.ui.create_window(
                    html=page_html(job), title="OpenCreator Send", width=860, height=900,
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
