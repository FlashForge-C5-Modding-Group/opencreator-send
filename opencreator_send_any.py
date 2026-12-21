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
import itertools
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
# Each option is the key the window uses, the C5_PRINT_START parameter it sets, its
# label, and what it does. The wording of the last one is the printer's own: these come
# from the macro descriptions in printer.misc.cfg and printer.creator5.cfg, so the window
# cannot drift from what the firmware actually does.
# Each option is the key the window uses, the C5_PRINT_START parameter it sets, its
# Each option is the key the window uses, the C5_PRINT_START parameter it sets, its
# label, and what the option is, shown on hover in the window. The hover line follows
# the firmware's own description of the matching C5_MISC_<name>_ON macro in
# printer.misc.cfg, so the window and the printer's own menus say the same thing, with
# two changes: it states what happens rather than "enable ...", and it calls the line
# in front of the print a prime line, the name the window's own label uses. Host
# pressure advance has no macro yet, so its line is written to match.
OPTIONS = (
    ("purge", "PURGE", "Purge",
     "Purges each tool before the print"),
    ("purge_line", "PURGE_LINE", "Prime line",
     "Draws a prime line in front of the print"),
    ("purge_line_all_tools", "PURGE_LINE_ALL_TOOLS", "Prime line for every tool",
     "Draws a prime line for every tool"),
    ("bed_leveling", "BED_LEVELING", "Bed leveling",
     "Runs a new bed mesh before the print"),
    ("purge_wipe", "PURGE_WIPE", "Purge wipe",
     "Wipes the nozzle after each purge. Needs a wiper by the purge bucket"),
    ("runout_delay", "RUNOUT_DELAY", "Keep printing after a runout",
     "Prints 592 mm past the runout sensor, leaving 130 mm to pull out"),
    # The firmware calls this one host_pressure_advance, because the host runs the
    # test rather than FlashForge's eBoard. The window drops "host": the label names
    # what it does, and the key and parameter still match the firmware's switch.
    ("host_pressure_advance", "HOST_PRESSURE_ADVANCE", "Pressure advance test",
     "Runs the test at print start. Experimental"),
)
BUSY_STATES = {"printing", "paused"}
# auto match: the base polymers a material name can sit on, longest prefix first,
# and the pairs that print alike enough to stand in for each other
MATERIAL_BASES = ("PETG", "PCTG", "PLA", "PET", "ABS", "ASA", "TPU", "TPE", "PVA",
                  "HIPS", "PPS", "PP", "PEEK", "PC", "PA")
MATERIAL_ALIKE = {"ABS", "ASA"}
BLOCK_WEIGHT = 1e6  # a lane holding a different polymer loses every comparison
UNKNOWN_COLOUR = 100.0  # dE for a lane or filament with no colour: black to white
MATERIAL_WEIGHT = 1000.0  # a material step always outweighs any colour difference
SHORT_WEIGHT = 500.0  # ...but running out of filament outweighs the colour too
# A lane the user picked last time keeps the tool unless another lane is a clearly
# better colour, so a remembered choice survives a reload. A different material or a
# spool too light to finish still wins, because those stop the print looking right.
STAY_WEIGHT = 25.0
MAX_ASSIGNMENTS = 65536  # above this, score lanes one tool at a time instead
CLOSE_COLOUR = 25.0  # dE up to which two colours still read as the same colour
SAME_COLOUR = 5.0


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
    """The DENSITY<n>=... RETRACT<n>=... FLOW<n>=... POOP=<grams> tail of C5_PRINT_START
    for a notower print."""
    density = _slot_list(r"filament_density", *sources)
    _, slots = _tool_slots(*sources)
    parameters = {"DENSITY%d" % index: _tool_value(density, slots, index) for index in tools
                  if _tool_value(density, slots, index) > 0}
    for index, value in sorted(toolchange_retracts(tools, slots, *sources).items()):
        parameters["RETRACT%d" % index] = value
    for index, value in sorted(volumetric_speeds(tools, slots, *sources).items()):
        parameters["FLOW%d" % index] = value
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


def volumetric_speeds(tools, slots, *sources):
    """Each used tool's filament volumetric speed limit in mm3/s (the slicer's
    filament_max_volumetric_speed): notower purges at it, so the purge never asks for
    more than the filament was set up to melt."""
    limits = _slot_list(r"filament_max_volumetric_speed", *sources)
    return {index: _tool_value(limits, slots, index) for index in tools
            if _tool_value(limits, slots, index) > 0}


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
    tool_selects = 0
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
                        tool_selects += 1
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
        # the first T line selects a tool rather than changing from one
        "tool_changes": max(0, tool_selects - 1),
        "grams": sum(tool["grams"] for tool in tools),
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

    def control(self, action):
        """Pause, resume or cancel the print already on the printer. Nothing here
        touches the file being sent: it acts on the job the printer is running."""
        if action not in ("pause", "resume", "cancel"):
            raise SetupError("Unknown print control.")
        self._call("/printer/print/" + action, {}, timeout=20)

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
        pins = {switch: "output_pin " + switch for switch, _, _, _ in OPTIONS if "output_pin " + switch in objects}
        wanted = ["webhooks", "print_stats", "idle_timeout", "display_status", "AFC"]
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
                hexes = lane_info.get("multi_color_hexes") or []
                lanes.append({
                    "name": lane,
                    "extruder": lane_info.get("extruder") or "",
                    "material": lane_info.get("material") or "",
                    "colour": lane_info.get("color") or "",
                    "colours": [hexes] if isinstance(hexes, str) else list(hexes),
                    "filament": lane_info.get("filament_name") or "",
                    "vendor": lane_info.get("spool_vendor") or "",
                    "weight": lane_info.get("weight") or 0.0,
                    "status": lane_info.get("filament_status") or "",
                    "in_tool": bool(lane_info.get("tool_loaded")),
                    "filled": bool(lane_info.get("prep") or lane_info.get("load") or lane_info.get("tool_loaded")),
                    "maps": [maps] if isinstance(maps, str) else list(maps),
                })
        running = status.get("print_stats") or {}
        elapsed = float(running.get("print_duration") or 0.0)
        progress = float((status.get("display_status") or {}).get("progress") or 0.0)
        return {
            "job": {
                "file": running.get("filename") or "",
                "state": running.get("state") or "",
                "progress": progress,
                "elapsed": elapsed,
                # Moonraker has no ETA of its own: the rate so far is the honest guess
                "left": (elapsed / progress - elapsed) if progress > 0.02 else 0.0,
            },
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


def _lab(colour):
    """sRGB hex to CIELAB, where equal steps look about equally different."""
    rgb = _rgb(colour)
    if rgb is None:
        return None
    channel = lambda v: (v / 255.0 / 12.92 if v <= 10.3 else ((v / 255.0 + 0.055) / 1.055) ** 2.4)
    red, green, blue = (channel(float(value)) for value in rgb)
    x = (0.4124 * red + 0.3576 * green + 0.1805 * blue) / 0.95047
    y = 0.2126 * red + 0.7152 * green + 0.0722 * blue
    z = (0.0193 * red + 0.1192 * green + 0.9505 * blue) / 1.08883
    curve = lambda t: t ** (1.0 / 3) if t > 216.0 / 24389 else t * 841.0 / 108 + 4.0 / 29
    fx, fy, fz = curve(x), curve(y), curve(z)
    return (116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz))


def _distance(a, b):
    """How different two colours look (CIE76 dE), not how far apart their bytes are:
    about 2 is the smallest difference an eye can pick out, 100 is black to white."""
    a, b = _lab(a), _lab(b)
    if a is None or b is None:
        return UNKNOWN_COLOUR
    return sum((x - y) ** 2 for x, y in zip(a, b)) ** 0.5


def _family(value):
    """The base polymer a material name sits on: PLA SILK and PLA-CF are both PLA."""
    text = re.sub(r"[^A-Z0-9]", "", (value or "").upper())
    for base in MATERIAL_BASES:
        if text.startswith(base):
            return base
    return text


def material_cost(wanted, loaded):
    """0 the same material, 1 the same polymer, 2 one that prints like it, 3 neither."""
    a = re.sub(r"[^A-Z0-9]", "", (wanted or "").upper())
    b = re.sub(r"[^A-Z0-9]", "", (loaded or "").upper())
    if not a or not b:
        return 3
    if a == b:
        return 0
    if _family(a) == _family(b):
        return 1
    return 2 if {_family(a), _family(b)} <= MATERIAL_ALIKE else 3


def material_clash(tool, lane):
    """True when the loaded filament is a different polymer from the one sliced for.
    Only the base polymer is compared, so PLA SILK or PLA-CF stands in for PLA; a
    material neither side reports is never called a clash, because nothing is known to
    differ and refusing the lane would lock out every printer that keeps quiet."""
    wanted = (tool.get("material") or "").strip()
    loaded = (lane.get("material") or "").strip()
    if not wanted or not loaded or wanted.upper() == "UNKNOWN":
        return False
    return _family(wanted) != _family(loaded)


def lane_short(lane, tool):
    """True when Spoolman knows the spool holds less than this tool prints."""
    left = lane.get("weight") or 0.0
    return bool(left and tool.get("grams") and left < tool["grams"])


def lane_fit(tool, lane, prefer=False):
    """One number for how well a lane suits a tool, so whole assignments compare.
    The material outranks running short, which outranks any colour difference."""
    return ((BLOCK_WEIGHT if material_clash(tool, lane) else 0.0)
            + material_cost(tool["material"], lane["material"]) * MATERIAL_WEIGHT
            + (SHORT_WEIGHT if lane_short(lane, tool) else 0.0)
            + _distance(tool["colour"], lane["colour"])
            - (STAY_WEIGHT if prefer else 0.0))


def auto_mapping(snap, tools, prefer=None):
    """A loaded lane for every tool, scored over the assignment as a whole so no tool
    takes a lane another one needs more. Ties go to the lane that already feeds it."""
    free = [lane for lane in snap["lanes"] if lane["filled"]]
    mapping = current_mapping(snap, tools)
    if not free or not tools:
        return mapping
    prefer = prefer or {}
    score = lambda tool, lane: lane_fit(tool, lane, prefer.get(str(tool["tool"])) == lane["name"])
    if snap["share"]:  # one lane may feed several tools, so each tool picks alone
        for tool in tools:
            lane = min(free, key=lambda lane: score(tool, lane))
            mapping[str(tool["tool"])] = None if material_clash(tool, lane) else lane["name"]
        return mapping
    # A plate may be sliced with more filaments than the printer has loaded extruders. Only
    # as many tools as there are lanes can be placed, and the rest are left with no lane
    # at all: keeping the printer's current map for them would hand a tool a lane that
    # another tool has just been given, which the UI then reports as used twice.
    width = min(len(tools), len(free))
    for tool in tools:
        mapping[str(tool["tool"])] = None
    if len(free) ** width <= MAX_ASSIGNMENTS:
        best = min(itertools.permutations(free, width),
                   key=lambda pick: sum(score(tool, lane) for tool, lane in zip(tools, pick)))
        for tool, lane in zip(tools, best):
            # a tool is left unplaced rather than handed a polymer it was not sliced for
            if not material_clash(tool, lane):
                mapping[str(tool["tool"])] = lane["name"]
        return mapping
    spare = list(free)  # too many lanes to weigh every assignment: best first
    for tool in sorted(tools, key=lambda t: -(t.get("grams") or 0.0)):
        if not spare:
            break
        fits = [lane for lane in spare if not material_clash(tool, lane)]
        if not fits:
            continue
        lane = min(fits, key=lambda lane: score(tool, lane))
        mapping[str(tool["tool"])] = lane["name"]
        spare.remove(lane)
    return mapping


def plan_mapping(snap, tools, mapping):
    """SET_MAP commands to reach the mapping, and anything that blocks the print."""
    if not snap["afc"] or snap["bypass"]:
        return [], []
    lanes = {lane["name"]: lane for lane in snap["lanes"]}
    errors = []
    chosen = {}
    if not any(lane["filled"] for lane in snap["lanes"]):
        errors.append("No filament is loaded in any extruder. Load one on the printer first.")
    for tool in tools:
        name = mapping.get(str(tool["tool"]))
        if name not in lanes:
            errors.append("Pick an extruder for T%d." % tool["tool"])
        elif not lanes[name]["filled"]:
            errors.append("Nothing is loaded in %s, so T%d has nothing to print with."
                          % (name, tool["tool"]))
        elif material_clash(tool, lanes[name]):
            errors.append("%s has %s loaded and T%d is sliced for %s, so it can't print it."
                          % (name, lanes[name]["material"], tool["tool"], tool["material"]))
        elif name in chosen and not snap["share"]:
            errors.append("%s can't print both T%d and T%d. The printer has "
                          "enable_multiple_mapping off, so an extruder takes one filament."
                          % (name, chosen[name], tool["tool"]))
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
    for switch, parameter, _, _ in OPTIONS:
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


def fit_table(snap, tools):
    """How every lane suits every tool, so the window can label a mapping the user
    changes without asking the printer again. Scored here, so there is one answer."""
    return {str(tool["tool"]): {lane["name"]: {
                "material": material_cost(tool["material"], lane["material"]),
                "block": material_clash(tool, lane),
                "colour": round(_distance(tool["colour"], lane["colour"]), 1),
                "short": lane_short(lane, tool),
            } for lane in snap["lanes"]} for tool in tools}


def view_state(snap, job, prefs=None):
    settings = snap["timelapse"]
    saved_options = (prefs.get("options") if prefs else {}) or {}
    options = []
    for switch, _, label, help_text in OPTIONS:
        if switch in snap["switches"]:
            on = saved_options.get(switch, snap["switches"][switch])
            options.append({"id": switch, "label": label, "help": help_text,
                            "on": bool(on), "printer": snap["switches"][switch]})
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
    # auto match every time the window reads the printer: the last-used mapping only
    # breaks a tie between lanes that suit a tool equally well
    saved_mapping = (prefs.get("mapping") if prefs else {}) or {}
    mapping = auto_mapping(snap, job["tools"], saved_mapping)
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
        "job": snap.get("job") or {},
        "afc": snap["afc"],
        "bypass": snap["bypass"],
        "chamber": snap["chamber"],
        "share": snap["share"],
        "lanes": snap["lanes"],
        "mapping": mapping,
        "auto": auto_mapping(snap, job["tools"]),
        "fit": fit_table(snap, job["tools"]),
        "colour_limits": {"same": SAME_COLOUR, "close": CLOSE_COLOUR},
        "temperatures": temperatures,
        "options": options,
        "timelapse": timelapse_state,
        "notower": notower,
    }


# --- the window

PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><style>
*{box-sizing:border-box}[hidden]{display:none!important}
/* two tones, not one: --orca-page is what the window is painted with and --orca-bg is
   what sits on it (cards, menus, buttons). They are the same variable's job in light
   mode only because white on near-white barely shows; on a dark page a card has to be
   lighter than the page or it disappears. */
body{margin:0;padding:0;font:14px/1.45 Inter,ui-sans-serif,system-ui,-apple-system,Segoe UI,sans-serif;background:var(--orca-page,var(--orca-bg,#f2f5fa));color:var(--orca-fg,#202938);display:flex;flex-direction:column;min-height:100vh}
body:before{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;background:radial-gradient(circle at 8% 0%,color-mix(in srgb,var(--orca-accent,#5865e8) 14%,transparent),transparent 38%),radial-gradient(circle at 100% 24%,color-mix(in srgb,#20b8a6 10%,transparent),transparent 34%)}
.wrap{width:min(1080px,100%);margin:0 auto;padding:22px 20px 12px;flex:1}
h1{font-size:22px;line-height:1.2;margin:0 0 4px;overflow-wrap:anywhere;font-weight:750;letter-spacing:-.03em}
h2{font-size:11.5px;margin:0;opacity:.72;letter-spacing:.12em;text-transform:uppercase;font-weight:750}
.dim{opacity:.74;font-size:12.5px;line-height:1.5}
.top{display:flex;gap:16px;align-items:center}
.art{flex:0 0 auto;display:grid;place-items:center;width:88px;height:88px;border-radius:16px;color:var(--orca-accent,#5865e8);background:color-mix(in srgb,var(--orca-accent,#5865e8) 10%,transparent);border:1px solid color-mix(in srgb,currentColor 10%,transparent)}
.art svg{width:60px;height:60px}.art img{width:88px;height:88px;object-fit:contain;border-radius:15px}
.who{flex:1;min-width:0}
.to{text-align:right;flex:0 0 auto}
.to .name{font-weight:750;font-size:15px}
.pill{display:inline-flex;align-items:center;gap:7px;font-size:12px;font-weight:700;opacity:.85}
.pill:before{content:"";width:7px;height:7px;border-radius:50%;background:currentColor;box-shadow:0 0 0 3px color-mix(in srgb,currentColor 16%,transparent)}
.pill.ready{color:#1a9c7e}.pill.busy{color:#b86e00}.pill.off{color:#8792a2}
.band-head{display:flex;align-items:center;justify-content:center;gap:12px;margin:22px 0 12px}
.band-head:before,.band-head:after{content:"";height:1px;flex:1;background:color-mix(in srgb,currentColor 10%,transparent)}
.strip{position:relative}
/* the slots stay on one line: a plate with more colours than fit scrolls sideways
   rather than wrapping, so the row reads left to right like the plate does. Every card
   is the same width on every plate, and a short row sits in the middle. "safe" keeps
   the centring from hiding the first card once the row is long enough to scroll. */
.cards{display:flex;gap:11px;overflow-x:auto;padding-bottom:2px;justify-content:safe center;
 overscroll-behavior-x:contain;scrollbar-width:none}
/* the system's own bar is hidden and the page draws its own, because macOS only shows
   the real one once you are already scrolling - which is no use for saying "there is
   more over here" to someone who hasn't tried yet */
.cards::-webkit-scrollbar{display:none}
.rail{position:relative;height:9px;margin:10px auto 0;border-radius:5px;cursor:pointer;
 background:color-mix(in srgb,currentColor 12%,transparent)}
.rail-thumb{position:absolute;top:0;bottom:0;border-radius:5px;background:var(--orca-accent,#5865e8);opacity:.8}
.rail:hover .rail-thumb,.rail.dragging .rail-thumb{opacity:1}
/* a fade and an arrow at whichever end still has cards behind it */
.strip:before,.strip:after{content:"";position:absolute;top:0;bottom:20px;width:52px;pointer-events:none;z-index:2;opacity:0;transition:opacity .15s}
.strip:before{left:0;background:linear-gradient(90deg,var(--orca-page,var(--orca-bg,#f2f5fa)),transparent)}
.strip:after{right:0;background:linear-gradient(270deg,var(--orca-page,var(--orca-bg,#f2f5fa)),transparent)}
.strip.more-left:before,.strip.more-right:after{opacity:1}
.nudge{position:absolute;top:calc(50% - 28px);z-index:3;width:36px;height:36px;padding:0;display:grid;place-items:center;border-radius:50%;box-shadow:0 4px 14px #18213a33;background:var(--orca-bg,#fff)}
.nudge.left{left:-6px}.nudge.right{right:-6px}
.nudge .chev{width:14px;height:14px;opacity:.85}
.nudge.left .chev{transform:rotate(90deg)}.nudge.right .chev{transform:rotate(-90deg)}
.head-card{--tool:#8792a2;flex:0 0 184px;display:flex;flex-direction:column;border:1px solid color-mix(in srgb,currentColor 10%,transparent);border-radius:15px;background:color-mix(in srgb,var(--orca-bg,#fff) 88%,transparent);box-shadow:0 6px 20px #18213a0d}
/* the slot band is the only square-cornered child, so it clips itself instead of the
   card: an open extruder menu has to be able to hang past the bottom edge */
.head-card>.slot:first-child{border-radius:14px 14px 0 0}
.head-card.flagged{border-color:color-mix(in srgb,#d08400 45%,transparent)}
/* a slot with no extruder yet: the card stays, but the art is dark until one is picked */
.head-card.off .head-art{opacity:.3;filter:saturate(.25)}
.slot{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:9px 12px;font-weight:750;font-size:13px;background:var(--slot,#8792a2);color:var(--slot-ink,#fff);box-shadow:inset 0 0 0 1px #0000001f,inset 0 -1px 0 #00000014}
.slot .tag{display:inline-flex;align-items:center;gap:7px}
.slot .tnum{font-size:11px;font-weight:800;padding:1px 6px;border-radius:5px;background:#00000026;letter-spacing:.02em}
.head-art .deg{margin-top:4px;text-align:center;min-height:30px}
.head-art .deg .k{display:block;font-size:9.5px;font-weight:750;letter-spacing:.1em;text-transform:uppercase;opacity:.55}
.head-art .deg b{display:block;font-size:17px;font-weight:800;line-height:1.1}
.slot .used{font-weight:650;opacity:.95;font-size:12.5px;white-space:nowrap}
/* the hotend is a black object, so it needs something to sit on: a panel a touch
   lighter than whatever is behind it. On a white card that is invisible, on a dark one
   it is what stops the toolhead disappearing into the card. */
.head-art{display:grid;place-items:center;margin:8px 8px 0;padding:8px 0;border-radius:12px;
 background:color-mix(in srgb,#fff 9%,transparent)}
.head-art img{height:86px;width:auto;display:block;filter:drop-shadow(0 3px 6px #0b11203d)}
.head-shot{display:inline-block}
/* the spool on the extruder: a colour disc, no number to decode */
/* the spool on the extruder, same rule as .dot: a solid shaded body behind a firm ring, so
   white filament still reads as a white object rather than as a hole in the card */
.headnum{width:28px;height:28px;border-radius:50%;margin-top:7px;
 background:var(--swatch,#8792a2);border:2.5px solid var(--orca-bg,#fff);
 box-shadow:0 0 0 1.5px color-mix(in srgb,currentColor 62%,transparent),0 2px 7px #0b11203d,
  inset 0 -4px 6px #00000026,inset 0 2px 4px #ffffff4d}
.headnum.none{background:none;box-shadow:0 0 0 1.5px color-mix(in srgb,currentColor 30%,transparent)}
.head-art svg{width:78px;height:106px;display:block}
.head-art .shell{fill:color-mix(in srgb,currentColor 82%,transparent)}
.head-art .accent{fill:color-mix(in srgb,currentColor 42%,transparent)}
.head-art .cut{fill:color-mix(in srgb,var(--orca-bg,#fff) 88%,transparent)}
/* a filament the same colour as the extruder body still has to show */
.head-art .edge{stroke:color-mix(in srgb,currentColor 62%,transparent);fill:none}
.head-art .edged{stroke:color-mix(in srgb,currentColor 62%,transparent);stroke-width:1.6}
/* the top padding is what keeps the extruder button off the art panel above it: with
   none, the two rounded boxes met on the same line and read as one overlapping the
   other. The sides match the panel's own margin so the two line up. */
.pick{padding:8px 8px 12px;display:flex;flex-direction:column;gap:8px}
.picker{position:relative}
.picker-btn,.opt{display:flex;align-items:center;gap:9px;width:100%;text-align:left;font:inherit;color:inherit;
 border:0;background:none;cursor:pointer;padding:8px 9px;border-radius:11px}
/* the tint is mixed into a faintly shaded base, never straight into the page colour:
   a white filament would otherwise tint the button to exactly the card behind it */
.picker-btn{border:1px solid color-mix(in srgb,var(--tool) 40%,color-mix(in srgb,currentColor 16%,transparent));
 background:color-mix(in srgb,var(--tool) 13%,color-mix(in srgb,currentColor 5%,var(--orca-bg,#fff)));
 transition:border-color .12s,box-shadow .12s}
.picker-btn:hover{border-color:color-mix(in srgb,var(--tool) 65%,transparent)}
.picker-btn:focus-visible,.opt:focus-visible{outline:2px solid var(--orca-accent,#5865e8);outline-offset:1px}
.picker.open .picker-btn{border-color:var(--orca-accent,#5865e8);box-shadow:0 0 0 3px color-mix(in srgb,var(--orca-accent,#5865e8) 13%,transparent)}
.picker-btn[disabled]{cursor:default;opacity:.6}
/* White filament is the hard case: a pale disc with a pale ring reads as an empty
   radio button. So a loaded disc is always a solid object - firm dark ring, shaded
   body - and an empty bay is never a disc at all, just a dashed outline with a slash.
   The difference is in the shape, not in the brightness, so no colour can borrow it. */
.dot{flex:0 0 auto;width:22px;height:22px;border-radius:50%;background:var(--swatch,#8792a2);
 box-shadow:0 0 0 1.5px color-mix(in srgb,currentColor 58%,transparent),
  inset 0 -3px 5px #00000024,inset 0 2px 3px #ffffff4d}
.dot.none{background:none;box-shadow:none;border:1.5px dashed color-mix(in srgb,currentColor 38%,transparent);
 position:relative}
.dot.none:after{content:"";position:absolute;left:50%;top:1px;bottom:1px;width:1.5px;margin-left:-.75px;
 background:color-mix(in srgb,currentColor 38%,transparent);transform:rotate(45deg)}
.who{min-width:0;flex:1;line-height:1.25}
.who b{display:block;font-weight:750;font-size:13.5px;letter-spacing:-.01em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.who i{display:block;font-style:normal;font-size:12.5px;opacity:.74;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.chev{flex:0 0 auto;width:11px;height:11px;opacity:.5;transition:transform .15s}
.picker.open .chev{transform:rotate(180deg)}
/* the open menu hangs in front of the page rather than inside the card, because the
   card row scrolls sideways and a scrolling box clips whatever grows out of it */
.menu{position:fixed;z-index:40;padding:5px;
 border:1px solid color-mix(in srgb,currentColor 12%,transparent);border-radius:13px;
 background:var(--orca-bg,#fff);box-shadow:0 14px 34px #0b112029,0 2px 6px #0b112014}
.opt:hover{background:color-mix(in srgb,currentColor 7%,transparent)}
.opt.on{background:color-mix(in srgb,var(--orca-accent,#5865e8) 12%,transparent)}
.opt .mark{flex:0 0 auto;width:14px;font-weight:800;color:var(--orca-accent,#5865e8);opacity:0}
.opt.on .mark{opacity:1}
/* lights off: an empty extruder stays listed in its place but reads as unavailable */
.opt.off{cursor:default;opacity:.55;background:repeating-linear-gradient(135deg,color-mix(in srgb,currentColor 5%,transparent) 0 6px,transparent 6px 12px)}
.opt.off:hover{background:repeating-linear-gradient(135deg,color-mix(in srgb,currentColor 5%,transparent) 0 6px,transparent 6px 12px)}
.arrow{text-align:center;font-size:10.5px;font-weight:750;letter-spacing:.09em;text-transform:uppercase;opacity:.45;margin:-2px 0 2px}
.source{display:inline-flex;align-items:center;gap:5px;font-size:11px;font-weight:700;padding:2px 8px;border-radius:999px;align-self:flex-start}
.source.auto{background:color-mix(in srgb,var(--orca-accent,#5865e8) 15%,transparent);color:color-mix(in srgb,var(--orca-accent,#5865e8) 72%,var(--orca-fg,#202938))}
.source.kept{background:color-mix(in srgb,#8792a2 20%,transparent);opacity:.85}
.source.mine{background:color-mix(in srgb,#1a9c7e 18%,transparent);color:#15806a}
.swap{font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;opacity:.5;margin-bottom:-4px}
.lane{display:flex;align-items:center;gap:10px;min-width:0}
.swatch{flex:0 0 auto;width:26px;height:26px;border-radius:50%;border:1px solid color-mix(in srgb,currentColor 30%,transparent);box-shadow:inset 0 1px 2px #0000002e}
.swatch.none{background:repeating-linear-gradient(135deg,#8792a233 0 5px,#8792a20d 5px 10px)}
.lane-text{min-width:0}
.lane-name{font-weight:750;font-size:13.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lane-sub{font-size:12.5px;opacity:.74;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.flag{font-size:12.5px;line-height:1.4;display:flex;gap:6px;align-items:flex-start}
.flag.ok{color:#1a9c7e;opacity:.9}.flag.warn{color:#b06e00}.flag.bad{color:#cf3030}
.flag:before{content:"\2713";font-size:11px;font-weight:800;line-height:1.35;flex:0 0 auto}
.flag.warn:before,.flag.bad:before{content:"▲";font-size:9px}
.pick select{font-size:14px;font-weight:700;padding:9px 10px;background:color-mix(in srgb,var(--tool) 13%,var(--orca-bg,#fff));border-color:color-mix(in srgb,var(--tool) 36%,transparent)}
select{width:100%;padding:8px 9px;background:var(--orca-bg,#fff);color:inherit;border:1px solid color-mix(in srgb,currentColor 14%,transparent);border-radius:9px;font-size:12.5px;outline:none}
select:focus,input:focus{border-color:var(--orca-accent,#5865e8);box-shadow:0 0 0 3px color-mix(in srgb,var(--orca-accent,#5865e8) 13%,transparent)}
/* the bed temperature gets a tile of its own at the top, beside the file it belongs to:
   a value the eye lands on rather than a grey word in a list of file facts */
.bedtile{flex:0 0 auto;align-self:center;text-align:center;padding:7px 15px;border-radius:13px;
 border:1px solid color-mix(in srgb,currentColor 12%,transparent);
 background:color-mix(in srgb,currentColor 4%,var(--orca-bg,#fff));box-shadow:0 2px 6px #18213a0f}
.bedtile .k{display:block;font-size:10.5px;font-weight:750;letter-spacing:.1em;text-transform:uppercase;opacity:.6}
.bedtile b{display:block;font-size:20px;font-weight:800;line-height:1.15}
.under{display:flex;gap:10px;align-items:center;justify-content:center;flex-wrap:wrap;margin-top:14px}
/* Auto match and Refresh act on the cards above them, so they read as buttons rather
   than as part of the page: a shaded face, a firmer edge and a lift under the cursor */
.under button{padding:10px 18px;font-size:13.5px;font-weight:700;border-radius:11px;
 border:1px solid color-mix(in srgb,currentColor 18%,transparent);
 background:color-mix(in srgb,currentColor 7%,var(--orca-bg,#fff));
 box-shadow:0 1px 2px #18213a14,inset 0 1px 0 #ffffff80}
.under button:hover{background:color-mix(in srgb,currentColor 12%,var(--orca-bg,#fff));
 border-color:color-mix(in srgb,currentColor 26%,transparent);transform:translateY(-1px);
 box-shadow:0 4px 10px #18213a1f,inset 0 1px 0 #ffffff80}
.under button:active{transform:translateY(0);box-shadow:inset 0 2px 4px #18213a1f}
/* Print options leads the row below the cards: temperatures and the rarer switches are
   read before the per-send ones are chosen, and it owns the width so it is the thing
   you reach for, not a trailing afterthought. */
.quick{display:flex;flex-direction:column;gap:10px;align-items:stretch;margin-top:14px;padding-top:14px;border-top:1px solid color-mix(in srgb,currentColor 9%,transparent)}
.quick .gap{flex:1}
/* hangs under the Notower switch, out of the flow, so Print options stays where it is */
.chip.nt{position:relative}.chip .ntwarn{position:absolute;top:100%;right:0;max-width:100%;width:max-content;margin-top:3px;font-size:10.5px;font-weight:600;line-height:1.3;text-align:right;pointer-events:none}
/* equal cells, so four switches read as one list rather than four pills of random
   length: the labels line up and the whole row is one glance */
.switches{display:grid;grid-template-columns:repeat(auto-fit,minmax(136px,1fr));gap:8px}
.chip{display:flex;align-items:center;gap:8px;min-height:40px;padding:5px 12px;border:1px solid color-mix(in srgb,currentColor 13%,transparent);border-radius:10px;font-size:12.5px;font-weight:650;cursor:pointer;background:color-mix(in srgb,currentColor 2%,transparent);min-width:0}
.chip:hover{border-color:color-mix(in srgb,var(--orca-accent,#5865e8) 40%,transparent)}
.chip input{width:13px;height:13px;margin:0}
.chip.on{background:color-mix(in srgb,var(--orca-accent,#5865e8) 13%,transparent);border-color:color-mix(in srgb,var(--orca-accent,#5865e8) 34%,transparent)}
/* the label gets the line, its value sits under it: nothing competes for the width,
   so a switch never reads as "Noto...". One-line and two-line switches share a height
   so the row still scans as one list. */
.chip-text{flex:1 1 auto;min-width:0;line-height:1.25}
.chip-text>span{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.chip .note{font-weight:600;opacity:.72;font-size:12px}
button.more{flex:0 0 auto;align-self:center;order:2;border-radius:12px;padding:11px 20px;font-size:14.5px;font-weight:700;display:inline-flex;align-items:center;gap:12px;white-space:nowrap}
button.more .count.edited{color:#b06e00;opacity:1;font-weight:750}
button.more .count{font-size:13.5px;font-weight:650;opacity:.8;padding-left:12px;border-left:1px solid color-mix(in srgb,currentColor 14%,transparent)}
button.more .chev{width:11px;height:11px;transform:rotate(-90deg);opacity:.45}
.sheet{position:fixed;inset:0;z-index:5;display:grid;place-items:center;padding:22px;background:#0a0f1a5c;backdrop-filter:blur(3px)}
.sheet-box{width:min(620px,100%);max-height:100%;overflow:auto;border-radius:18px;padding:20px;background:var(--orca-bg,#fff);border:1px solid color-mix(in srgb,currentColor 12%,transparent);box-shadow:0 24px 60px #0a0f1a40}
.sheet-box h3{font-size:16px;font-weight:750;margin:0 0 2px;letter-spacing:-.02em}
.sheet-foot{display:flex;justify-content:flex-end;gap:9px;margin-top:16px;padding-top:14px;border-top:1px solid color-mix(in srgb,currentColor 9%,transparent)}
.group{margin-top:16px}.group>h2{margin-bottom:8px}
#options{display:block}
/* the qualifier sits under the switch it qualifies, stepped in behind a hairline */
#options .opt-row{padding:0}
/* the label shrinks to the checkbox and its words, so the hover bubble only
   answers over the text and not over the empty half of the row */
#options label,.quick label{display:inline-flex;width:auto}
/* the qualifier sits under the switch it qualifies, stepped in behind a hairline */
#options .opt-row.sub{margin-left:11px;padding-left:14px;border-left:2px solid color-mix(in srgb,currentColor 12%,transparent)}
/* one bubble, reused: it waits out a short hover, sits under the label and never
   pushes the page around */
#tip{position:fixed;z-index:60;max-width:34ch;padding:7px 10px;border-radius:9px;
 font-size:12.5px;line-height:1.4;pointer-events:none;
 color:inherit;background:var(--orca-bg,#fff);
 border:1px solid color-mix(in srgb,currentColor 14%,transparent);
 box-shadow:0 6px 18px #18213a1f}
.card{border:1px solid color-mix(in srgb,currentColor 8%,transparent);border-radius:15px;padding:16px;margin-top:14px;background:color-mix(in srgb,var(--orca-bg,#fff) 88%,transparent);box-shadow:0 8px 24px #18213a09}
label{display:flex;align-items:center;gap:8px;padding:6px 0;cursor:pointer;font-size:13px}label input{vertical-align:-1px}input[type=checkbox]{width:15px;height:15px;accent-color:var(--orca-accent,#5865e8)}
.tempgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(104px,1fr));gap:8px;margin:10px 0 12px}
.tempgrid label{display:block;padding:7px 10px;border:1px solid color-mix(in srgb,currentColor 8%,transparent);border-radius:11px;background:color-mix(in srgb,currentColor 2.5%,transparent);font-size:12px;font-weight:650;opacity:.9}
.tempgrid input{width:100%;margin-top:3px;padding:5px 7px;background:var(--orca-bg,#fff);color:inherit;border:1px solid color-mix(in srgb,currentColor 12%,transparent);border-radius:7px;font-size:14px;font-weight:700;outline:none}
.warn{color:#b06e00}.bad{color:#cf3030}#message{min-height:18px;margin-top:12px;font-size:13px;line-height:1.55}
.live{position:sticky;bottom:0;z-index:3;border-top:1px solid color-mix(in srgb,currentColor 8%,transparent);background:color-mix(in srgb,var(--orca-bg,#fff) 92%,transparent);backdrop-filter:blur(16px)}
.live-row{display:flex;align-items:center;gap:11px;padding:9px 20px}.live-row .gap{flex:1}
.live-name{font-weight:650;font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:40%}
.live-num{white-space:nowrap}
.live-track{height:4px;background:color-mix(in srgb,currentColor 10%,transparent)}
.live-fill{height:100%;width:0;background:linear-gradient(90deg,var(--orca-accent,#5865e8),#20b8a6);transition:width .4s}
.live button{padding:5px 11px;font-size:12px}
.live button.danger{color:#cf3030;border-color:color-mix(in srgb,#cf3030 40%,transparent)}
/* three columns with the send button in the middle one and an empty column mirroring
   the way-out buttons, so the thing you came here to press sits in the centre of the
   window however long the other labels are */
.feet{display:grid;grid-template-columns:1fr auto 1fr;gap:9px;padding:14px 20px;align-items:center;border-top:1px solid color-mix(in srgb,currentColor 8%,transparent);background:color-mix(in srgb,var(--orca-bg,#fff) 86%,transparent);backdrop-filter:blur(16px);position:sticky;bottom:0}
.feet .side{display:flex;gap:9px;align-items:center;min-width:0}
#apply{padding:13px 40px;font-size:15.5px;font-weight:750;border-radius:12px}
button{padding:9px 15px;cursor:pointer;border:1px solid color-mix(in srgb,currentColor 12%,transparent);border-radius:9px;background:var(--orca-bg,#fff);color:inherit;font-size:13px;font-weight:650;transition:transform .12s,filter .12s,box-shadow .12s}
button.main{padding:10px 22px;background:linear-gradient(135deg,var(--orca-accent,#5865e8),color-mix(in srgb,var(--orca-accent,#5865e8) 70%,#20b8a6));color:#fff;border:0;box-shadow:0 5px 14px color-mix(in srgb,var(--orca-accent,#5865e8) 24%,transparent)}
button.main:disabled{opacity:.45;box-shadow:none}button:disabled{opacity:.45;cursor:default}button:not(:disabled):hover{filter:brightness(1.06);transform:translateY(-1px)}
.notower{display:flex;align-items:center;column-gap:14px;flex-wrap:wrap}.notower .poop{opacity:.85;flex-basis:100%;padding:2px 0 4px 23px}.notower .poop input{width:72px;padding:5px 7px;background:var(--orca-bg,#fff);color:inherit;border:1px solid color-mix(in srgb,currentColor 12%,transparent);border-radius:7px;font-size:13px;outline:none}.notower .warn{flex-basis:100%;font-size:12px;padding:0 0 6px 23px}
@media(max-width:620px){.wrap{padding:14px 12px 8px}.top{gap:12px}.art,.art img{width:64px;height:64px}.art svg{width:44px;height:44px}h1{font-size:19px}.to{text-align:left}.top{flex-wrap:wrap}.to{width:100%}.card{padding:14px}
 /* no room for three columns: the send button takes the top line on its own and the
    way-out buttons sit under it */
 .feet{grid-template-columns:1fr;padding:12px}.feet .side:empty{display:none}
 #apply{order:-1;padding:13px 20px}}
/* Nothing hands this window a theme, so the page answers the system itself - the same
   switch Orca follows. The whole sheet is built from three colours and currentColor,
   so the dark theme is mostly those three. The shadows are restated because a
   translucent navy lift is invisible on a dark page: there, depth has to be black.
   color-scheme makes the checkboxes and number fields come up dark too. */
@media(prefers-color-scheme:dark){
 :root{color-scheme:dark;--orca-page:#171a21;--orca-bg:#232832;--orca-fg:#e7ebf3}
 .head-card{box-shadow:0 6px 20px #00000059}
 .card{box-shadow:0 8px 24px #00000047}
 .menu{box-shadow:0 14px 34px #0000007a,0 2px 6px #00000047}
 .sheet-box{box-shadow:0 24px 60px #000000a6}
 .nudge{box-shadow:0 4px 14px #00000066}
 #tip{box-shadow:0 6px 18px #00000073}
 .bedtile{box-shadow:0 2px 6px #00000047}
 .under button{box-shadow:0 1px 2px #0000003d,inset 0 1px 0 #ffffff12}
 .under button:hover{box-shadow:0 4px 10px #00000052,inset 0 1px 0 #ffffff1a}
 .under button:active{box-shadow:inset 0 2px 4px #00000052}
}
</style></head><body>
<div class="wrap">
<div class="top">
 <div class="art"><img id="thumb" hidden alt=""><svg id="art-fallback" viewBox="0 0 80 80" aria-hidden="true"><path d="M40 8 68 23v34L40 72 12 57V23z" fill="none" stroke="currentColor" stroke-width="4" stroke-linejoin="round"/><path d="M40 40 68 23M40 40v32M40 40 12 23" fill="none" stroke="currentColor" stroke-width="3" opacity=".5"/></svg></div>
 <div class="who"><h1 id="name"></h1><div class="dim" id="facts"></div><div class="dim" id="counts"></div></div>
 <div class="bedtile" id="bedtile" hidden><span class="k">Bed</span><b id="bedtemp"></b></div>
 <div class="to"><div class="name" id="device"></div><div class="pill off" id="status">Reading the printer</div></div>
</div>
<div id="mapbox" hidden>
 <div class="band-head"><h2>Filament mapping</h2></div>
 <div class="strip" id="strip"><button class="nudge left" id="nleft" type="button" title="Earlier slots" hidden></button><div id="cards" class="cards"></div><button class="nudge right" id="nright" type="button" title="More slots" hidden></button><div class="rail" id="rail" hidden><div class="rail-thumb" id="railthumb"></div></div></div>
 <div class="under"><button id="auto">Auto match</button><button id="refresh">Refresh</button></div>
</div>
<div class="quick" id="quick"><div class="switches" id="switches"></div></div>
</div>
<div id="tip" hidden></div>
<div id="sheet" class="sheet" hidden><div class="sheet-box">
 <h3>Print options</h3><div class="dim">These apply to this print only. The printer's own switches aren't changed.</div>
 <div class="group"><h2>Temperatures</h2><div id="temperatures" class="tempgrid"></div></div>
 <div class="group"><h2>Start options</h2><div id="options"></div>
 <div class="opt-row"><label id="plate" data-help="Won't start if the plate isn't on the bed."><input type="checkbox" id="buildplate_check" checked> Build plate check</label></div></div>
 <div class="group" id="nt" hidden><h2>Notower</h2>
  <div class="notower"><label class="poop"><input type="number" id="poop" min="0.01" max="100" step="0.01"> g per tool change</label><div class="warn">Needs a poop bucket fitted on the printer; a nozzle wiper is recommended.</div></div></div>
 <div class="sheet-foot"><button id="done" class="main">Done</button></div>
</div></div>
<div class="wrap" style="flex:0;padding-top:0">
<div id="message"></div>
</div>
<div id="live" class="live" hidden><div class="live-row"><span class="pill busy" id="live-state">Printing</span><span class="live-name" id="live-name"></span><span class="live-num dim" id="live-num"></span><span class="gap"></span><button id="hold">Pause</button><button id="stop">Cancel print</button></div><div class="live-track"><div class="live-fill" id="live-fill"></div></div></div>
<div class="feet"><div class="side"><button id="cancel">Cancel send</button><button id="skip">Send unchanged</button></div><button id="apply" class="main" disabled>Apply &amp; send</button><div class="side"></div></div>
<script>
const job=__JOB__;const $=id=>document.getElementById(id);let view=null,mapping={},busy=false,picked={};
// the switches worth a click on every send; the rest live behind Print options
const QUICK=['bed_leveling'];
// a switch in the row gets a short label and keeps its full wording in Print options,
// where there is room to say what it does
const SHORT={};
// a switch that only qualifies another one, so it is listed under it rather than beside it
const SUB={purge_line_all_tools:'purge_line'};
const send=m=>window.orca.postMessage(m);
const text=(tag,value,cls)=>{const e=document.createElement(tag);e.textContent=value;if(cls)e.className=cls;return e};
const rgb=c=>{let t=(c||'').replace(/^#/,'');if(t.length==3)t=[...t].map(x=>x+x).join('');return /^[0-9a-f]{6}$/i.test(t)?[0,2,4].map(i=>parseInt(t.slice(i,i+2),16)):null};
const paint=c=>{const v=rgb(c);return v?'rgb('+v.join(',')+')':''};
// dark text on a light filament, light text on a dark one, so the slot band always reads
const ink=c=>{const v=rgb(c);if(!v)return '#fff';return (0.299*v[0]+0.587*v[1]+0.114*v[2])/255>0.62?'#15181f':'#fff'};
const grams=g=>g?(g<10?g.toFixed(1):Math.round(g))+' g':'';
const HEAD_IMAGE='data:image/png;base64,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';
$('name').textContent=job.name;
$('facts').textContent=[job.time,grams(job.grams)].filter(Boolean).join(' \u00b7 ');
$('counts').textContent=[job.layer_marks?job.layer_marks+' layers':'',job.tool_changes?job.tool_changes+' tool changes':''].filter(Boolean).join(' \u00b7 ');
$('device').textContent=job.device||'';
$('art-fallback').toggleAttribute('hidden',!!job.thumbnail);
if(job.thumbnail){$('thumb').src='data:image/png;base64,'+job.thumbnail;$('thumb').hidden=false}
const loaded=()=>view?view.lanes.filter(l=>l.filled):[];
function laneOf(tool){return view?view.lanes.find(l=>l.name===mapping[tool]):null}
function fitOf(tool,name){const row=view&&view.fit&&view.fit[tool];return (row&&row[name])||null}
// Only what would spoil the print. Colour is left to the eye: the band carries the
// sliced colour and the badge the loaded one, so a mismatch is already on screen.
function note(tool,lane){
 // the button already says to pick one, so the card only takes the outline, not a line
 // of text repeating it
 if(!lane)return{level:'bad',text:''};
 if(!lane.filled)return{level:'bad',text:'Nothing loaded in it.'};
 const f=fitOf(tool.tool,lane.name);if(!f)return{level:'ok',text:''};
 if(f.material)return{level:'warn',text:(lane.material||'no material')+', not '+(tool.material||'?')};
 if(f.short)return{level:'warn',text:grams(lane.weight)+' left, needs '+grams(tool.grams)};
 return{level:'ok',text:''};
}
function chip(input,label,note,title){const l=text('label','','chip');if(title)l.title=title;
 const col=text('span','','chip-text');col.append(text('span',label,''));
 if(note)col.append(note instanceof Node?note:text('span',note,'note'));
 l.append(input,col);
 const sync=()=>l.classList.toggle('on',input.checked);input.addEventListener('change',sync);sync();return l}
function tick(id,on){const i=document.createElement('input');i.type='checkbox';i.id=id;i.checked=!!on;return i}
// One card per sliced filament, however many the plate has. The slots are the thing
// that varies - a plate can carry more colours than the printer has extruders - so the
// cards follow the slots and the four extruders live in the menu instead.
function card(tool){
 const box=text('div','','head-card'),lane=laneOf(tool.tool);
 const slot=text('div','','slot');
 slot.style.setProperty('--slot',paint(tool.colour)||'#8792a2');
 slot.style.setProperty('--slot-ink',ink(tool.colour));
 const tag=text('span','','tag');tag.append(text('span','T'+tool.tool,'tnum'),text('span',tool.material||'filament',''));
 // the nozzle temperature belongs on the slot it heats: a range on a button cannot say
 // which tool runs what, and this is the one place the question is answerable at a glance
 slot.append(tag,text('span',grams(tool.grams),'used'));
 const tint=lane&&lane.filled?filamentPaint(lane):'';
 box.style.setProperty('--tool',lane&&lane.filled?(paint(lane.colour)||'#8792a2'):'#8792a2');
 const art=text('div','','head-art'),frame=text('div','','head-shot');
 const shot=document.createElement('img');shot.src=HEAD_IMAGE;shot.alt='Creator 5 hotend';
 const spool=text('span','','headnum'+(tint?'':' none'));
 if(tint)spool.style.setProperty('--swatch',tint);
 frame.append(shot);
 art.append(frame,spool);
 // the nozzle temperature sits under the toolhead it heats, so the card answers
 // "what will this one run at" without opening anything
 const deg=text('div','','deg');deg.dataset.shows='hotend'+tool.tool;art.append(deg);
 if(!lane)box.classList.add('off');
 const pick=text('div','','pick');
 const n=note(tool,lane);
 if(n.level!='ok'){box.classList.add('flagged');if(n.text)pick.append(text('div',n.text,'flag '+n.level))}
 pick.append(picker(tool,lane));
 box.append(slot,art,pick);return box;
}
// A lane can hold a multi-colour spool, so the swatch is a gradient of its hexes and
// a plain fill only when there is one colour to show.
function filamentPaint(lane){
 const many=(lane.colours||[]).map(paint).filter(Boolean);
 if(many.length>1)return 'linear-gradient(135deg,'+many.join(',')+')';
 return many[0]||paint(lane.colour)||'#8792a2';
}
function laneLine(lane){return [lane.material||'no material',grams(lane.weight)].filter(Boolean).join(' \u00b7 ')}
function chevron(){const s=document.createElementNS('http://www.w3.org/2000/svg','svg');
 s.setAttribute('viewBox','0 0 12 12');s.setAttribute('class','chev');
 const p=document.createElementNS('http://www.w3.org/2000/svg','path');
 p.setAttribute('d','M2 4.5 6 8.5 10 4.5');p.setAttribute('fill','none');
 p.setAttribute('stroke','currentColor');p.setAttribute('stroke-width','2');
 p.setAttribute('stroke-linecap','round');p.setAttribute('stroke-linejoin','round');
 s.append(p);return s}
// A row in the extruder menu: the loaded filament's colour, the extruder's name and its spool.
function face(lane,cls){const row=text('span','',cls||'');
 const d=text('span','','dot'+(lane&&lane.filled?'':' none'));
 if(lane&&lane.filled)d.style.setProperty('--swatch',filamentPaint(lane));
 const who=text('span','','who');
 who.append(text('b',lane?lane.name:'Pick an extruder',''),
  text('i',lane?(lane.filled?laneLine(lane):'empty'):'',''));
 row.append(d,who);return row}
// The extruder chooser: a colour-led button that opens the printer's extruders. A native select
// cannot show the loaded filament, and that colour is the whole point here.
function picker(tool,lane){
 const wrap=text('div','','picker');
 const btn=document.createElement('button');btn.type='button';btn.className='picker-btn';
 btn.append(...face(lane).childNodes,chevron());
 if(!loaded().length){btn.disabled=true;wrap.append(btn);return wrap}
 const menu=text('div','','menu');menu.hidden=true;
 // every extruder the printer has, always in the same order, so the list is a picture of
 // the machine: an empty bay keeps its place with the lights off rather than vanishing
 for(const l of view.lanes){
  // An extruder holding a different polymer cannot print this slot, so it is listed in
  // its place and refused rather than quietly offered. Only the base polymer counts:
  // PLA SILK prints a PLA slot, PETG does not.
  const f=fitOf(tool.tool,l.name),clash=!!(f&&f.block),open=l.filled&&!clash;
  const o=document.createElement('button');o.type='button';
  o.className='opt'+(mapping[tool.tool]===l.name?' on':'')+(open?'':' off');
  o.append(...face(l).childNodes);
  if(!clash)o.append(text('span','\u2713','mark'));
  if(open)o.onclick=()=>{close();chooseLane(tool.tool,l.name)};
  else o.disabled=true;
  menu.append(o)}
 // the menu is parked on the page itself while it is open, so the scrolling card row
 // cannot cut it off. It takes the button's width and sits under it, flipping above
 // when the window has no room below.
 const place=()=>{const a=btn.getBoundingClientRect();
  menu.style.width=a.width+'px';menu.style.left=a.left+'px';
  const h=menu.getBoundingClientRect().height;
  menu.style.top=(a.bottom+5+h>innerHeight-8?Math.max(8,a.top-5-h):a.bottom+5)+'px'};
 const close=()=>{menu.hidden=true;menu.remove();wrap.classList.remove('open');
  document.removeEventListener('pointerdown',away,true);
  document.removeEventListener('keydown',esc,true);
  removeEventListener('resize',follow);document.removeEventListener('scroll',follow,true);
  if(openMenu===close)openMenu=null};
 // scrolling or resizing moves the button, so the menu is put back under it rather than
 // shut: it only gives up once the card has been scrolled out of the row
 const follow=()=>{const a=btn.getBoundingClientRect(),c=$('cards').getBoundingClientRect();
  if(a.right<c.left+4||a.left>c.right-4)return close();
  place()};
 const away=e=>{if(!wrap.contains(e.target)&&!menu.contains(e.target))close()};
 const esc=e=>{if(e.key=='Escape'){close();btn.focus()}};
 btn.onclick=()=>{if(!menu.hidden)return close();
  if(openMenu)openMenu();
  document.body.append(menu);menu.hidden=false;place();
  wrap.classList.add('open');openMenu=close;
  document.addEventListener('pointerdown',away,true);
  document.addEventListener('keydown',esc,true);
  addEventListener('resize',follow);document.addEventListener('scroll',follow,true)};
 wrap.append(btn);return wrap;
}
// Only one extruder menu stands open at a time, and a redraw closes it with the card.
let openMenu=null;
// Taking an extruder off another slot hands that slot this one's extruder in exchange, so a
// swap never leaves a slot with nothing to print from.
function chooseLane(tool,lane){
 if(!view.share)for(const k in mapping)if(k!=tool&&mapping[k]==lane)mapping[k]=mapping[tool];
 mapping[tool]=lane;draw()}
function problems(){const out=[];if(!view)return['-'];if(view.blocked)out.push(view.blocked);
 if(view.afc&&!view.bypass){const seen={};for(const t of job.tools){const n=mapping[t.tool],l=view.lanes.find(x=>x.name==n);
  if(!l)out.push('Pick an extruder for T'+t.tool+'.');else if(!l.filled)out.push('Nothing is loaded in '+n+', so T'+t.tool+' has nothing to print with.');
  else if(seen[n]&&!view.share)out.push(n+' is used twice.');seen[n]=1}}return out}
function drawCards(){if(openMenu)openMenu();
 const box=$('cards');box.textContent='';for(const t of job.tools)box.append(card(t));
 // the cards are rebuilt on every redraw, so their temperatures are filled in after the
 // rebuild rather than when the sheet was first built
 showTemps();stripEdges()}
// The arrows and the fades answer one question: is there a card that way? They are wired
// once and asked again whenever the row moves or the window changes shape.
function stripEdges(){const box=$('cards'),strip=$('strip');
 const slack=box.scrollWidth-box.clientWidth,x=box.scrollLeft;
 const more=slack>2,left=more&&x>2,right=more&&x<slack-2;
 strip.classList.toggle('more-left',left);strip.classList.toggle('more-right',right);
 $('nleft').hidden=!left;$('nright').hidden=!right;
 // the rail is a picture of the row: how much of it you can see, and where in it you are
 $('rail').hidden=!more;
 if(more){const f=box.clientWidth/box.scrollWidth;
  $('rail').style.width=box.clientWidth+'px';
  $('railthumb').style.width=(f*100)+'%';
  $('railthumb').style.left=(x/box.scrollWidth*100)+'%'}}
function wireStrip(){const box=$('cards'),rail=$('rail');
 // one card plus its gap, so a push lands on a card edge rather than halfway through one
 const step=()=>(box.firstChild?box.firstChild.getBoundingClientRect().width:184)+11;
 $('nleft').append(chevron());$('nright').append(chevron());
 $('nleft').onclick=()=>box.scrollBy({left:-step(),behavior:'smooth'});
 $('nright').onclick=()=>box.scrollBy({left:step(),behavior:'smooth'});
 // the rail is draggable and takes a click anywhere along it: the point under the
 // pointer becomes the middle of what you can see
 const to=e=>{const r=rail.getBoundingClientRect();
  box.scrollLeft=((e.clientX-r.left)/r.width)*box.scrollWidth-box.clientWidth/2};
 rail.addEventListener('pointerdown',e=>{rail.setPointerCapture(e.pointerId);
  rail.classList.add('dragging');to(e)});
 rail.addEventListener('pointermove',e=>{if(rail.hasPointerCapture(e.pointerId))to(e)});
 rail.addEventListener('pointerup',e=>{rail.releasePointerCapture(e.pointerId);
  rail.classList.remove('dragging')});
 box.addEventListener('scroll',stripEdges);addEventListener('resize',stripEdges)}
function draw(){if(!view)return;
 $('mapbox').hidden=!view.afc||view.bypass||!job.tools.length;if(!$('mapbox').hidden)drawCards();
 const live=view.job&&['printing','paused'].includes(view.job.state);
 const bad=problems().filter(x=>!(live&&x==view.blocked));const m=$('message');m.textContent='';
 if(bad.length)m.append(text('div',bad.join(' '),'bad'));
 if(view.printing&&!view.queue_uploads)m.append(text('div','Moonraker has queue_gcode_uploads off, so this file will be stored but not queued or printed.','warn'));
 else if(view.printing)m.append(text('div','Upload and Print adds this file to Moonraker\u2019s print queue.','dim'));
 drawLive();
 $('apply').disabled=busy||bad.length>0;for(const id of ['refresh','auto','cancel','skip'])$(id).disabled=busy}
const clock=s=>{s=Math.max(0,Math.round(s));const h=Math.floor(s/3600),m=Math.round(s%3600/60);
 return h?h+'h '+m+'m':m+'m'};
let armed=false;  // Cancel print asks a second time before it stops a running print
function drawLive(){const j=(view&&view.job)||{},on=!!j.state&&['printing','paused'].includes(j.state);
 $('live').hidden=!on;if(!on){armed=false;return}
 const pc=Math.round((j.progress||0)*100);
 $('live-state').textContent=j.state=='paused'?'Paused':'Printing';
 $('live-state').className='pill '+(j.state=='paused'?'off':'busy');
 $('live-name').textContent=j.file||'the current print';
 $('live-num').textContent=[pc+'%',j.left?clock(j.left)+' left':''].filter(Boolean).join(' \u00b7 ');
 $('live-fill').style.width=pc+'%';
 $('hold').textContent=j.state=='paused'?'Resume':'Pause';
 $('stop').textContent=armed?'Stop the print':'Cancel print';
 $('stop').className=armed?'danger':'';
 $('hold').disabled=$('stop').disabled=busy}
$('hold').onclick=()=>{armed=false;busy=true;draw();send({action:'control',control:view.job.state=='paused'?'resume':'pause'})};
$('stop').onclick=()=>{if(!armed){armed=true;drawLive();return}armed=false;busy=true;draw();send({action:'control',control:'cancel'})};
function addTemp(box,key,label,value,min,max){const l=document.createElement('label');l.textContent=label+' (\u00b0C)';const i=document.createElement('input');i.type='number';i.min=min;i.max=max;i.step=1;i.value=value;i.dataset.temp=key;l.append(i);box.append(l)}
function load(state){
 const old=document.querySelector('[data-option="bed_leveling"]');const prev=old?old.checked:undefined;
 view=state;mapping=Object.assign({},state.mapping);
 // the name is the Orca preset's, set before the printer was even asked, so there is
 // nothing to put here when the state arrives
 const pill=$('status');pill.textContent=state.blocked?(state.printing?'Printing':'Not ready'):'Ready';
 pill.className='pill '+(state.blocked?(state.printing?'busy':'off'):'ready');
 const box=$('options');box.textContent='';const quick=$('switches');quick.textContent='';
 const grid=$('temperatures'),temps=state.temperatures;grid.textContent='';
 addTemp(grid,'bed','Bed',temps.bed,0,120);if(state.chamber)addTemp(grid,'chamber','Chamber',temps.chamber,0,100);
 for(const t of job.tools)addTemp(grid,'hotend'+t.tool,'T'+t.tool+' nozzle',temps.hotends[t.tool],50,320);
 for(const o of state.options){const i=document.createElement('input');i.type='checkbox';i.dataset.option=o.id;
  i.checked=o.id==='bed_leveling'&&prev!==undefined?prev:o.on;
  if(QUICK.includes(o.id)){
   if(o.id==='bed_leveling'){
    const info=text('span','','note');info.setAttribute('aria-live','polite');
    const c=chip(i,SHORT[o.id]||o.label,info,o.help||o.label);
    const explain=()=>{const t=(i.checked?'Probe a fresh mesh':'Use the saved default mesh if available')+
     (job.first_layer?' \u00b7 First layer '+job.first_layer+' mm':' \u00b7 First layer unspecified')+
     (i.checked!==o.printer?' \u00b7 Overrides printer setting':'');
     info.textContent=t;c.title=(o.help?o.help+'. ':'')+t};
    i.addEventListener('change',explain);explain();
    quick.append(c);
   }else quick.append(chip(i,SHORT[o.id]||o.label,'',o.help||o.label));
  }else{const wrap=text('div','','opt-row'+(SUB[o.id]?' sub':''));
   const l=document.createElement('label');l.append(i,' '+o.label);
   if(o.help)l.dataset.help=o.help;
   wrap.append(l);box.append(wrap)}}
 for(const id in SUB){const kid=box.querySelector('[data-option='+id+']'),
   parent=box.querySelector('[data-option='+SUB[id]+']');
  if(!kid||!parent)continue;
  const follow=()=>{kid.closest('.opt-row').hidden=!parent.checked;
   if(!parent.checked)kid.checked=false};
  parent.addEventListener('change',follow);follow()}
 const t=state.timelapse;
 if(t)quick.append(chip(tick('timelapse',t.on),'Timelapse',
  !t.enabled||t.mode!='layermacro'?'+printer':''));
 const n=state.notower;$('nt').hidden=!n;
 if(n){$('poop').value=n.grams;
  // the switch sits in the row and the gram figure is set in Print options, so the small
  // line under the label follows the input as it is typed rather than showing the old value
  const gram=text('span','','note');
  const nt=chip(tick('notower',n.on),'Notower',gram,'Notower \u2014 purge per tool change');
  const warn=text('span','\u25b2 Needs a poop bucket; nozzle wiper recommended','warn ntwarn');
  nt.classList.add('nt');nt.append(warn);quick.append(nt);
  // once it is on, say where the figure is set: the input lives in the sheet, not the row;
  // the bucket warning hangs under the switch, where it is seen without opening the sheet
  const tell=()=>{const on=$('notower').checked;warn.hidden=!on;
   gram.textContent=poopNote()+(on?' \u00b7 configurable in Print options':'')};
  // the grams stay editable with the switch off: the switch sits behind the sheet, so a
  // field that only unlocked when it was ticked read as one that can't be set
  $('notower').onchange=tell;$('poop').oninput=tell;tell()}
 const more=text('button','','more');more.id='more';
 const count=text('span','','count');
 // the bed is one number for the whole plate, so it reads well on the button; the
 // per-tool nozzles live on the cards. An override turns the line amber.
 const retell=()=>{const t=tempNote(temps);count.textContent=t;count.hidden=!t;showTemps()};
 retell();$('temperatures').oninput=retell;
 more.append(text('span','Print options',''),count,chevron());
 more.onclick=()=>{$('sheet').hidden=false};
 $('quick').prepend(more);
 draw()}
// A range like 210-250 tells you nothing you can act on - which tool runs which
// temperature is only readable in the sheet itself. What the button has to answer is
// whether there is any reason to open it, so it reports the plate's own temperatures
// against anything changed since. The printer is sent only the changed ones anyway.
// the bucket purge is only ever a figure the user set, so the line carries the figure
// and the sheet carries the unit it is charged in
function poopNote(){const g=Number($('poop').value);
 return (isFinite(g)&&g>0?+g.toFixed(2):'\u2014')+' g'}
// Card temperatures read the sheet's own inputs rather than the file, so an override
// appears on the slot it applies to without waiting for a redraw.
function liveTemp(key){const i=document.querySelector('[data-temp='+key+']');
 const v=i?Math.round(Number(i.value)):NaN;return isFinite(v)?v:null}
function showTemps(){document.querySelectorAll('[data-shows]').forEach(el=>{
 const v=liveTemp(el.dataset.shows);el.textContent='';
 if(v!==null)el.append(text('span','Nozzle','k'),text('b',v+'\u00b0',''))});
 const bed=liveTemp('bed');$('bedtemp').textContent=bed===null?'':bed+'\u00b0';$('bedtile').hidden=bed===null}
function tempNote(seed){let n=0;
 document.querySelectorAll('[data-temp]').forEach(i=>{const k=i.dataset.temp;
  const was=k.startsWith('hotend')?seed.hotends[k.slice(6)]:seed[k];
  if(Math.round(Number(i.value))!==Math.round(Number(was)))n++});
 return n?n+' changed':'';
}
// Every switch carries its own id, wherever it ended up living - the four in the row,
// the rest inside Print options - so they are read back off the page in one sweep
// rather than from a list that has to be kept in step with the layout.
function options(){const out={buildplate_check:$('buildplate_check').checked};
 document.querySelectorAll('[data-option]').forEach(i=>out[i.dataset.option]=i.checked);return out}
function temperatures(){const out={hotends:{}};document.querySelectorAll('[data-temp]').forEach(i=>{const key=i.dataset.temp;if(key.startsWith('hotend'))out.hotends[key.slice(6)]=Number(i.value);else out[key]=Number(i.value)});return out}
window.orca.onMessage(d=>{busy=false;if(d.kind=='state'){picked={};load(d)}else if(d.kind=='mapping'){mapping=d.mapping;picked={};draw()}
 else if(d.kind=='error'){if(!view){$('status').textContent='Not reachable';$('status').className='pill off'}$('message').textContent='';$('message').append(text('div',d.message,'bad'));$('apply').disabled=!view;for(const id of ['refresh','auto','cancel','skip'])$(id).disabled=false}});
// The bubble is wired once, on the document, so every [data-help] added later is
// covered. It waits out a short hover before showing, sits under the label instead of
// chasing the pointer, and is taken down by anything that could leave it stranded.
const tip=$('tip');
let hoverEl=null,hoverTimer=0;
const hideTip=()=>{clearTimeout(hoverTimer);hoverEl=null;tip.hidden=true};
const showTip=el=>{tip.textContent=el.dataset.help;tip.hidden=false;
 const a=el.getBoundingClientRect(),b=tip.getBoundingClientRect();
 let x=a.left,y=a.bottom+8;
 if(x+b.width>innerWidth-8)x=innerWidth-8-b.width;
 if(y+b.height>innerHeight-8)y=a.top-8-b.height;
 tip.style.left=Math.max(8,x)+'px';tip.style.top=Math.max(8,y)+'px'};
document.addEventListener('mouseover',e=>{const t=e.target.closest('[data-help]');
 if(t===hoverEl)return;
 clearTimeout(hoverTimer);tip.hidden=true;hoverEl=t;
 if(t)hoverTimer=setTimeout(()=>{if(hoverEl===t&&t.isConnected)showTip(t)},450)});
document.addEventListener('mouseleave',hideTip);
addEventListener('blur',hideTip);
document.addEventListener('click',hideTip,true);
document.addEventListener('scroll',hideTip,true);
const shutSheet=()=>{hideTip();$('sheet').hidden=true;draw()};
$('done').onclick=shutSheet;
// only the backdrop itself, never a click that started inside the panel
$('sheet').onclick=e=>{if(e.target===$('sheet'))shutSheet()};
document.addEventListener('keydown',e=>{if(e.key=='Escape'&&!$('sheet').hidden)shutSheet()});
wireStrip();
$('refresh').onclick=()=>{busy=true;draw();send({action:'read'})};$('auto').onclick=()=>{send({action:'auto'})};
$('cancel').onclick=()=>send({action:'cancel'});$('skip').onclick=()=>send({action:'skip'});
// The message is built before anything is greyed out: if reading the page ever fails,
// the window stays usable instead of sitting there with every button dead.
$('apply').onclick=()=>{const msg={action:'apply',mapping,options:options(),
 temperatures:temperatures(),timelapse:view.timelapse?$('timelapse').checked:null,
 notower:view.notower?{on:$('notower').checked,grams:Number($('poop').value)}:null};
 busy=true;draw();send(msg)};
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
        elif action == "control":
            threading.Thread(target=self._control, args=(message,), daemon=True).start()
        elif action in ("read", "apply"):
            threading.Thread(target=self._work, args=(message,), daemon=True).start()

    def _control(self, message):
        """Pause, resume or cancel the print the printer is already running. The
        window asks twice before cancelling, and this never runs on its own."""
        if not self.working.acquire(blocking=False):
            return
        try:
            self.client.control(message.get("control"))
            self.last_snapshot = self.client.snapshot()
            self.post(view_state(self.last_snapshot, self.job, self.prefs))
        except (SetupError, OSError, ValueError, KeyError, TypeError) as error:
            self.post({"kind": "error", "message": str(error)})
        finally:
            self.working.release()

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
                # The printer's own preset name, which is what you picked in Orca to get
                # here. Moonraker's hostname is the other candidate and it is the factory
                # one - 'flashforge' on every stock Creator 5 - so it names nothing.
                job["device"] = (str(get("printer_settings_id") or "").strip()
                                 or urllib.parse.urlsplit(address if "://" in address else "http://" + address).hostname
                                 or address)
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
