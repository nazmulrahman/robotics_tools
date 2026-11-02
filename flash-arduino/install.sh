#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" != "" && "${1:-}" != "--with-cli" ]]; then
  echo 'Usage: ./install.sh [--with-cli]' >&2
  exit 2
fi
if [[ "$EUID" -eq 0 ]]; then
  echo 'Run this installer as your normal user, without sudo.' >&2
  exit 1
fi
command -v python3 >/dev/null || { echo 'Install Python: sudo apt-get install python3'; exit 1; }
python3 -c 'import sys; assert sys.version_info >= (3,6), "Python 3.6+ required"'
source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
app_dir="${XDG_DATA_HOME:-$HOME/.local/share}/flash-arduino"
bin_dir="$HOME/.local/bin"
mkdir -p "$app_dir" "$bin_dir"
if [[ "${1:-}" == '--with-cli' ]] && ! command -v arduino-cli >/dev/null && [[ ! -x "$bin_dir/arduino-cli" ]]; then
  command -v curl >/dev/null || { echo 'Install curl: sudo apt-get install curl ca-certificates'; exit 1; }
  download_dir="$(mktemp -d)"
  trap 'rm -rf -- "$download_dir"' EXIT
  curl --fail --location --proto '=https' --tlsv1.2 https://raw.githubusercontent.com/arduino/arduino-cli/master/install.sh -o "$download_dir/install-cli.sh"
  # Arduino's upstream installer chooses Linux ARM64/ARM/x86_64 automatically.
  BINDIR="$bin_dir" sh "$download_dir/install-cli.sh"
fi
install -m 755 "$source_dir/flash_arduino.py" "$app_dir/flash_arduino.py"
install -m 644 "$source_dir/README.md" "$app_dir/README.md"
# Generate a launcher with proper quoting even if HOME contains spaces.
python3 - "$bin_dir/flash-arduino" "$app_dir/flash_arduino.py" <<'PY'
import pathlib, shlex, sys
path = pathlib.Path(sys.argv[1])
path.write_text('#!/bin/sh\nexec python3 ' + shlex.quote(sys.argv[2]) + ' "$@"\n')
path.chmod(0o755)
PY
printf '\nInstalled. Run: %s/flash-arduino\n' "$bin_dir"
printf 'Add this to ~/.profile if needed: export PATH="$HOME/.local/bin:$PATH"\n'
for tool in nano fuser sudo; do
  command -v "$tool" >/dev/null || printf 'Missing system tool: %s (see README)\n' "$tool"
done
