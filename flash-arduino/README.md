# Arduino Flash Assistant

A headless Python terminal app for Jetson Ubuntu and other Linux systems. It wraps
`arduino-cli`, works over SSH, and uses only the Python standard library.

## Install on Jetson Ubuntu

Requirements: Python 3.6+, a normal user account with sudo access, internet for
initial installation, and a USB data cable. No desktop, pip, virtual environment,
questionary, or prompt_toolkit is required.

1. Copy `flash-arduino.zip` to the Jetson (for example using `scp`), then open an
   SSH session. Replace `YOUR_USER` and `JETSON_IP` with your own values:

   ```sh
   scp flash-arduino.zip YOUR_USER@JETSON_IP:~/
   ssh YOUR_USER@JETSON_IP
   ```

2. Install Ubuntu prerequisites and extract the package:

   ```sh
   sudo apt-get update
   sudo apt-get install -y python3 curl ca-certificates tar unzip nano psmisc sudo
   cd ~
   unzip flash-arduino.zip
   cd flash-arduino
   chmod +x install.sh flash_arduino.py
   ./install.sh --with-cli
   export PATH="$HOME/.local/bin:$PATH"
   ```

   `--with-cli` downloads Arduino's official installer over HTTPS and runs it as
   your normal user. It selects the host architecture (including Jetson ARM64).
   Existing `arduino-cli` installations are kept. Run `./install.sh` without the
   flag if you already manage Arduino CLI yourself. Nothing runs `sudo pip`.
   Add the `export PATH` line to `~/.profile` if not already present.

3. Allow serial access and initialize Arduino's package indexes:

   ```sh
   sudo usermod -aG dialout "$USER"
   arduino-cli core update-index
   exit
   ```

   Reconnect over SSH so the new group membership takes effect:

   ```sh
   ssh YOUR_USER@JETSON_IP
   export PATH="$HOME/.local/bin:$PATH"
   id -nG
   flash-arduino
   ```

   `id -nG` should include `dialout`. Never run the whole app with sudo.
   To start directly from another computer, allocate a terminal:

   ```sh
   ssh -t YOUR_USER@JETSON_IP '~/.local/bin/flash-arduino'
   ```

You can also run the source directly: `python3 flash_arduino.py`.
Use `python3 flash_arduino.py --help` to see path overrides.

## First flash

1. Select **Select port**. The app combines CLI discovery with Linux device and
   sysfs information, showing manufacturer, product, USB VID:PID, serial number,
   and any CLI board identification. Stable `/dev/serial/by-id/` paths are preferred.
   `/dev/arduino` aliases and manually entered `/dev/...` paths are supported.
2. Select **Select board**, then the exact board model. CH340/CP210x identifies a
   USB adapter, not an Uno/Nano/ESP board; the app does not guess from that alone.
3. Select **Select sketch** and choose a folder or enter its path. `Blink/` must
   contain `Blink.ino`. Quick choices scan immediate sketch folders under
   `~/Arduino`, `~/arduino`, and your current directory.
4. Choose **Compile + upload**. Accept the missing core/toolchain installation if
   offered. Compilation output remains visible. Confirm the displayed board,
   sketch, and port before uploading.
5. The busy-port check may ask for your Linux sudo password. This runs only a
   read-only process-owner check with elevated privileges; compilation and upload
   run as your normal user.

The menu remembers port, full FQBN including options, sketch, baud rate, and
additional package URLs. Enter `0` to go back or exit. Ctrl+C cancels a running
command; Ctrl+D exits at a prompt.

## Actions and boards

- **Compile** needs a board/core and sketch, but no connected serial device.
- **Upload last build** uploads only a successful build made by this assistant
  for the selected sketch and exact FQBN. Changed sketch files or a failed later
  compilation invalidate it. It does not silently recompile.
- **Serial monitor** uses Arduino CLI's monitor. Set baud in **Settings** to match
  `Serial.begin(...)`; Ctrl+C returns to the menu. Monitor baud does not change
  the bootloader's upload baud, which comes from the board definition.
- **Edit sketch in nano** lets you choose an `.ino`, `.h`, `.hpp`, `.c`, or `.cpp`
  file. In nano, Ctrl+O then Enter saves; Ctrl+X exits. Compile again after edits.
- **Board options / bootloader** loads actual options from the installed core,
  including CPU, flash size, and partitions when that board exposes them.
- **Install/check board core** installs a missing board core and the dependencies
  declared by its package. Failures are displayed without proceeding to upload.

| Preset | FQBN | Core |
|---|---|---|
| Uno | `arduino:avr:uno` | `arduino:avr` |
| Nano ATmega328P | `arduino:avr:nano:cpu=atmega328` | `arduino:avr` |
| Nano old bootloader | `arduino:avr:nano:cpu=atmega328old` | `arduino:avr` |
| Nano ATmega168 | `arduino:avr:nano:cpu=atmega168` | `arduino:avr` |
| Mega 2560 | `arduino:avr:mega:cpu=atmega2560` | `arduino:avr` |
| Leonardo | `arduino:avr:leonardo` | `arduino:avr` |
| Micro | `arduino:avr:micro` | `arduino:avr` |
| ESP32 Dev Module | `esp32:esp32:esp32` | `esp32:esp32` |
| ESP8266 NodeMCU 1.0 | `esp8266:esp8266:nodemcuv2` | `esp8266:esp8266` |
| Pico, Arduino Mbed | `arduino:mbed_rp2040:pico` | `arduino:mbed_rp2040` |

For classic Nano clones, select **Nano old bootloader** if appropriate for the
firmware already on the board. This selects the upload protocol settings; it
does not burn or replace a bootloader. Nano Every and Nano 33 are different boards:
use search rather than the classic Nano presets.

**Search installed boards** uses `board listall`. **Search Boards Manager** uses
`board search`, offers installation of the selected core, then resolves its
installed FQBN. You can also enter an FQBN directly. For a third-party vendor,
add its trusted HTTPS package-index URL in **Settings**, then refresh indexes
when searching. ESP32 and ESP8266 presets offer their vendor URLs automatically.
Only approve package sources you trust: toolchains contain executable software.

## Configuration and files

Default settings: `~/.config/flash-arduino/config.json`, honoring `XDG_CONFIG_HOME`.
The app creates this file when you first change a selection. Settings are written
atomically with user-only permissions. A malformed existing file is reported and
left untouched; repair or rename it before restarting. `config.example.json` is
an optional example; you do not need to copy it for normal use.

Builds and locks: `~/.cache/flash-arduino/`, honoring `XDG_CACHE_HOME`.
Arduino CLI retains its own normal configuration, package, and library locations.
Extra URLs are passed to CLI calls without rewriting its configuration file.
Only one assistant instance may use a state directory at a time.

```sh
flash-arduino --config ~/robot/flash-config.json
flash-arduino --cli ~/.local/bin/arduino-cli
```

The app refuses sketches with `sketch.yaml` profiles because they can override
board/port settings. Use a copy without that file. Build fingerprints cover the
sketch tree, not external libraries or installed toolchain versions: recompile
when either changes. Do not edit generated build artifacts.

## Busy ports and troubleshooting

The app locks the resolved port against its own operations, checks owners using
`sudo fuser`, and refuses to proceed when the device is busy, a serial lock file
exists, permission is denied, or the owner check is unavailable. It never kills
processes, stops ROS/services, removes lock files, or opens the port just to probe
it (which could reset a board). Close the competing program yourself and retry.

A process can still open the port between a check and Arduino CLI opening it;
Linux does not offer a universal hand-off lock honored by all serial programs.
Stop automatic reconnecting ROS nodes/monitors before flashing. Upload failures
are reported and never automatically retried. The app is intended to run on the
Jetson host, not inside a container with incomplete host process visibility.

- **No ports:** verify the USB data cable, reconnect the board, and inspect
  `ls -l /dev/serial/by-id/ /dev/ttyACM* /dev/ttyUSB*`. Missing paths are normal when
  no matching devices are connected. GPIO UARTs can be entered manually; ensure
  they are not the system console and that electrical levels are appropriate.
- **Permission denied:** confirm `dialout` after a full logout/login. Do not use
  world-writable device permissions as a workaround.
- **Busy:** `sudo fuser /dev/ttyUSB0` shows owning PIDs. Close the relevant monitor
  or ROS process. The app does not disable ModemManager or other services.
- **Missing library header:** inspect the compiler output and install the intended
  library, for example `arduino-cli lib install "Servo"`, then compile again.
  Arbitrary C++ includes cannot reliably identify a unique library; this app does
  not guess or auto-install sketch libraries.
- **Unsupported platform/toolchain:** a core must publish tools for your Jetson's
  Linux ARM architecture and Ubuntu runtime. Automatic core installation cannot
  make incompatible binaries work. Use a vendor-supported core/version or host.
  Errors such as missing Python packages or OS libraries need the vendor's setup
  instructions; the app does not install arbitrary packages as root.
- **Pico/native USB boards:** first flashing may require BOOTSEL/double-reset and
  a different port or upload mode. This assistant targets serial-connected CLI
  workflows, not a general UF2 mass-storage installer. Re-select the port after
  re-enumeration; do not assume the old device path remains correct.
- **Compile succeeds but upload fails:** check board identity, bootloader choice,
  cable, port, and any board-specific BOOT/RESET procedure. Success is printed only
  when the CLI exits successfully.
- **Offline use:** installed cores and libraries can be used without refreshing
  indexes. Initial package installation requires internet access.

## Verification

```sh
python3 -m unittest discover -s tests -v
```

Tests cover configuration persistence, corrupt config preservation, core install
choices, board search, Nano mapping, stale/failed builds, literal arguments, and
busy-port rejection. The terminal test needs a normal Linux host that permits
`fuser` to inspect processes; a restrictive sandbox may block it.

Validated with Arduino CLI 1.5.1 and real Uno/Nano-old-bootloader compilations using
AVR core 1.8.8 on Linux x86_64. Jetson execution and physical uploads/monitoring
require verification on your hardware; no physical board was flashed in testing.

## Uninstall

```sh
rm -f ~/.local/bin/flash-arduino
rm -rf ~/.local/share/flash-arduino
```

Keep config/cache for reinstall, or remove `~/.config/flash-arduino` and
`~/.cache/flash-arduino` yourself. Arduino CLI, installed cores, libraries, and
sketches are not removed. Adjust paths if you used XDG overrides.

## Official references

- [Arduino CLI installation](https://arduino.github.io/arduino-cli/dev/installation/)
- [Board search](https://arduino.github.io/arduino-cli/dev/commands/arduino-cli_board_search/)
- [Upload command](https://arduino.github.io/arduino-cli/dev/commands/arduino-cli_upload/)
- [Serial monitor](https://arduino.github.io/arduino-cli/dev/commands/arduino-cli_monitor/)
- [ESP32 installation and package index](https://docs.espressif.com/projects/arduino-esp32/en/latest/installing.html)
- [ESP8266 installation](https://arduino-esp8266.readthedocs.io/en/latest/installing.html)
