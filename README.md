# OpenCreator Send

An OrcaSlicer plugin for the Creator 5 and Creator 5 Pro on OpenCreator CFW. It opens a setup window when you send a sliced plate to the printer, then lets Orca's normal upload carry on.

It needs OrcaSlicer 2.5 or newer, with plugins. The window follows Orca's dark mode.

## What the window does

| Section | What it changes | How long it lasts |
| --- | --- | --- |
| **Filament mapping** | One card per filament the plate was sliced with: its colour and material on top, the nozzle temperature under the head, and the AFC lane that will feed it at the bottom, sent with `SET_MAP`. The lane menu shows each lane's colour, material and remaining weight, and won't offer a lane holding a different material or an empty one. **Auto match** goes by material first, then colour, and avoids a lane Spoolman says is too light to finish the tool; where two lanes fit a tool equally it keeps the one used last. Your last-used mapping is remembered per printer | Stays on the printer, like the printer screen's mapping |
| **Bed leveling**, **Timelapse**, **Notower** | The three switches worth seeing without opening anything. On a multi-tool print, **Notower** purges into the bucket after each tool change instead of a prime tower: it writes `; poop=<grams>` at the top of the file (0.05 g by default) and `POOP`, `DENSITY`, `RETRACT` and `FLOW` (per tool) on the `C5_PRINT_START` line, remembered per printer. It needs a poop bucket fitted on the printer; a nozzle wiper is recommended, and the window says so under the Notower switch while it is on. **Timelapse** adds `TIMELAPSE_TAKE_FRAME` at each layer change in this file, or removes it | This print, except timelapse: if the printer's timelapse is off or not in layer mode, selecting it turns that on, and that stays |
| **Print options** | Bed, chamber (on the Pro) and a nozzle temperature for every tool the print uses, written as `BED`, `CHAMBER` and `HOTEND0…3` and validated before anything changes; then purge, prime line, prime line for every tool, purge wipe, keep printing after a runout, host pressure advance (when the printer has it) and the build plate check, as [`C5_PRINT_START` parameters](https://opencreator.readthedocs.io/en/latest/toggle-features/#for-one-print-only). The boxes start at the printer's switches, and each one says what it does on hover | This print. The switches aren't touched |

**Apply & send** changes the printer first and the file last, so a failure leaves the file as Orca made it. It's refused while the printer is printing, paused or running a macro, or when AFC has an error. **Send unchanged** skips setup, and works during a print. Queueing is Moonraker's own: with `queue_gcode_uploads: True` under `[file_manager]`, an **Upload and Print** that can't start joins its job queue, and the window tells you when that will happen. With `automatic_transition` off under `[job_queue]`, start the next job from Fluidd or Mainsail. **Cancel send** stops the send.

The name at the top right is the printer preset you picked in Orca to get here, not the Moonraker hostname, which is `flashforge` on every stock Creator 5 and so names nothing.

File exports and other printers' profiles don't open the window. If the window can't open, the send carries on unchanged.

## Install

1. Copy `opencreator_send_any.py` to `orca_plugins/opencreator_send_any.py/` in Orca's data folder (Help > Show Configuration Folder) — the folder is named after the file, and the file goes inside it. Then restart Orca and enable it under File > Plugins.
   The `_any` ending is the target OS suffix Orca Cloud asks for: the plugin is plain Python and runs on every OS.
2. In your Creator 5 print preset, add **OpenCreator Send** to the slicing pipeline plugin setting (`slicing_pipeline_plugin`), under Others.
3. Set the printer's connection to your Moonraker address. Orca asks for network and thread permission on first use.
4. Turn off **Use 3MF instead of G-code** under Printer settings > Basic information, and keep **Use printer agents instead of print hosts** off in Preferences. The window only opens on Orca's plain G-code upload; with Use 3MF on, the plugin says so and the print is sent unchanged.

To see what it did on a send, read `opencreator_send.log` next to the plugin.

## How options reach the printer

When an option differs from its switch, the plugin puts a `C5_PRINT_START` line at the top of the file, because an explicit line replaces the one the firmware generates. `start_command` builds it the same way, then adds the options. If `creator5_start_command` in Kalico's `virtual_sdcard.py` changes, change this too; the test below compares them. The bed leveling checkbox selects a fresh mesh when checked and the saved default mesh when unchecked. Refresh keeps your selection. If a start command is present or needed, the plugin writes that selection explicitly. It also fills in a missing first-layer height from Orca's trailing settings when available. Otherwise, unchanged files keep the firmware's automatic start.

## Tests

```sh
python3 tests/test_send.py path/to/kalico/klippy/extras/virtual_sdcard.py
python3 tests/test_entry.py
```
