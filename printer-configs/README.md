# Printer Configs

Place your Klipper `printer.cfg` files here, **renamed to your desired printer name**.

The filename (without `.cfg`) becomes the printer name shown in KlipperScreen
and the name of the generated PrusaSlicer profile.

## Example

If you have a CR-10 S Pro V2 connected to Moonraker on port 7126:

1. Copy its `printer.cfg` to this directory as `CR10SProV2.cfg`
2. Run `install.sh` — it will parse the config and generate
   `~/creality-klipper-plugin/slicer-profiles/printer_CR10SProV2.ini`

## What the installer reads

| Klipper config key            | Used for                  |
|-------------------------------|---------------------------|
| `[stepper_x] position_max`    | Bed X dimension           |
| `[stepper_y] position_max`    | Bed Y dimension           |
| `[stepper_z] position_max`    | Max print height          |
| `[extruder] nozzle_diameter`  | Nozzle size               |
| `[bltouch]` / `[probe]` / `[bed_mesh]` present | Adds `G29` to start gcode |
| `[firmware_retraction]` present | Enables firmware retraction |

## Tips

- You can have multiple `.cfg` files here — one per printer.
- The files are only read at install time; they are not copied to the printer.
- After adding new printers, re-run `install.sh` to regenerate profiles.
