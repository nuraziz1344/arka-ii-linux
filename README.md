# Rexus Arka II (RX-107) for Linux

Unofficial, native Linux control tools for the **Rexus Arka II (RX-107) V1** wireless gaming mouse: a GTK4/libadwaita GUI and a command-line tool. No Wine and no vendor software needed.

> **Disclaimer:** not affiliated with Rexus. Independent project, provided as is, with no warranty. The tools write settings to your mouse, so use them at your own risk. Only the V1 hardware is tested (2.4 GHz receiver and USB-C cable). Other variants (for example V2) are not supported.

## Features

- Battery level and charging state
- DPI: 6 stages, set each stage's value and pick the active stage
- LED: off, steady, breathing, neon, wave, reactive, marquee, rainbow, with color, brightness and speed
- Polling rate: 125 / 250 / 500 / 1000 Hz
- The GUI follows the physical DPI/LED/profile buttons on the mouse
- Settings are kept locally in `~/.config/rexus-arka-ii/settings.json` (the mouse cannot be read back, so this file is the source of truth)

## Requirements

- Linux with `hidraw` support
- Python 3.9+
- For the GUI: GTK 4, libadwaita and PyGObject
  - Arch: `sudo pacman -S python-gobject gtk4 libadwaita`
  - Debian/Ubuntu: `sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1`
  - Fedora: `sudo dnf install python3-gobject gtk4 libadwaita`
- The CLI uses only the Python standard library

## Build and install

There is nothing to compile; "build" means checking and installing the Python sources.

```sh
git clone <this repository>
cd rexus-arka-ii-software

make check          # byte-compile the sources
make test           # run the unit tests
make udev-install   # allow your user to access the mouse (needs sudo)
make install        # install arka-ctl, arka-gui and a launcher to ~/.local
```

Make sure `~/.local/bin` is in your `PATH`. You can also run straight from the checkout with `make run` or `python3 arka_gui.py`. `make uninstall` and `make udev-uninstall` undo the installation.

After installing the udev rule, replug the receiver/cable (or log out and back in). The GUI can also install the rule for you from its banner.

## Usage

```sh
arka-gui                                   # graphical app

arka-ctl info                              # detected device and permissions
arka-ctl battery
arka-ctl dpi --help
arka-ctl led --mode breathing --color ff0000
arka-ctl pollrate --help
arka-ctl listen                            # watch DPI/LED button events
```

Add `--dry-run` to commands that write, to see what would be sent without touching the mouse. Use `arka-ctl <command> --help` for all options.

## How it works (high level)

The mouse is configured over a vendor-specific HID report on `/dev/hidraw*`. The tool sends a complete configuration (general, buttons, DPI, LED) in one short session and checks the mouse's acknowledgement of each packet. Button events from the mouse are read passively to keep the GUI in sync. Because the firmware cannot report its stored settings back, the app remembers the last settings you applied.

Protocol notes are intentionally not documented in this repository.

## Safety notes

- Sending malformed or experimental configurations can leave the mouse in a bad state (for example a dead scroll wheel) until it is reset or reconfigured. Stick to the provided commands.
- If something misbehaves, apply your settings again from the GUI, or unplug and replug the mouse.

## Tests

```sh
make test
```

The tests cover packet construction and parsing only, and do not need a mouse.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
