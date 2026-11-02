#!/usr/bin/env python3
"""Dependency-free Arduino CLI assistant for Linux / SSH (Python 3.6+)."""
import argparse
import contextlib
import fcntl
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

COMMON = [
    ('Arduino Uno', 'arduino:avr:uno'),
    ('Arduino Nano (ATmega328P)', 'arduino:avr:nano:cpu=atmega328'),
    ('Arduino Nano (ATmega328P, old bootloader)', 'arduino:avr:nano:cpu=atmega328old'),
    ('Arduino Nano (ATmega168)', 'arduino:avr:nano:cpu=atmega168'),
    ('Arduino Mega 2560', 'arduino:avr:mega:cpu=atmega2560'),
    ('Arduino Leonardo', 'arduino:avr:leonardo'),
    ('Arduino Micro', 'arduino:avr:micro'),
    ('ESP32 Dev Module', 'esp32:esp32:esp32'),
    ('ESP8266 NodeMCU 1.0', 'esp8266:esp8266:nodemcuv2'),
    ('Raspberry Pi Pico (Arduino Mbed core)', 'arduino:mbed_rp2040:pico'),
]
INDEXES = {
    'esp32:esp32': 'https://espressif.github.io/arduino-esp32/package_esp32_index.json',
    'esp8266:esp8266': 'https://arduino.esp8266.com/stable/package_esp8266com_index.json',
}
DEFAULTS = {'port': '', 'fqbn': '', 'sketch': '', 'baud': 115200, 'additional_urls': []}


class AppError(Exception):
    pass


def confirm(message):
    return input(message + ' [y/N]: ').strip().lower() in ('y', 'yes')


def choose(title, labels):
    print('\n' + title)
    for n, label in enumerate(labels, 1):
        print('  {:2}. {}'.format(n, label))
    print('   0. Back')
    while True:
        value = input('Select: ').strip()
        if value.isdigit() and 0 <= int(value) <= len(labels):
            return int(value) - 1
        print('Enter a listed number.')


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w') as handle:
            json.dump(data, handle, indent=2)
            handle.write('\n')
        os.replace(name, str(path))
    finally:
        if os.path.exists(name):
            os.unlink(name)


def load_config(path):
    result = dict(DEFAULTS, additional_urls=[])
    if path.exists():
        try:
            data = json.loads(path.read_text())
            if not isinstance(data, dict):
                raise ValueError('expected a JSON object')
            for key in ('port', 'fqbn', 'sketch'):
                if key in data and not isinstance(data[key], str):
                    raise ValueError(key + ' must be a string')
            baud = data.get('baud', 115200)
            if type(baud) is not int or not 1 <= baud <= 4000000:
                raise ValueError('invalid baud')
            urls = data.get('additional_urls', [])
            if not isinstance(urls, list) or any(not isinstance(u, str) or not u.startswith('https://') for u in urls):
                raise ValueError('additional_urls must be a list of HTTPS URLs')
            result.update({k: data[k] for k in DEFAULTS if k in data})
        except (ValueError, OSError) as exc:
            raise AppError('Cannot read {}: {}. Repair or rename it; it was not overwritten.'.format(path, exc))
    return result


def core_id(fqbn):
    if not re.fullmatch(r'[\w.-]+:[\w.-]+:[\w.-]+(?::[\w.=,+-]+)?', fqbn, flags=re.ASCII):
        raise AppError('Invalid FQBN. Expected vendor:architecture:board[:option=value,...].')
    return ':'.join(fqbn.split(':')[:2])


def platform_id(platform):
    return platform.get('id') or platform.get('metadata', {}).get('id', '')


def items(data, key):
    value = data if isinstance(data, list) else data.get(key, [])
    if not isinstance(value, list):
        raise AppError('Unexpected Arduino CLI JSON format for ' + key)
    return value


def run_process(command, capture=False, timeout=None):
    # No shell: paths, board names and search text are always literal arguments.
    process = subprocess.Popen(command, stdout=subprocess.PIPE if capture else None,
                               stderr=subprocess.PIPE if capture else None, universal_newlines=True)
    try:
        out, err = process.communicate(timeout=timeout)
    except (KeyboardInterrupt, subprocess.TimeoutExpired):
        process.terminate()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
        raise AppError('Command cancelled or timed out; success was not assumed.')
    if process.returncode:
        raise AppError((err or out or 'Command failed (exit {}). See output above.'.format(process.returncode)).strip())
    return out


def usb_metadata(port):
    result = {}
    node = Path('/sys/class/tty') / Path(os.path.realpath(port)).name / 'device'
    if node.exists():
        for parent in [node.resolve()] + list(node.resolve().parents):
            for name, key in [('manufacturer', 'vendor'), ('product', 'product'),
                              ('serial', 'serial'), ('idVendor', 'vid'), ('idProduct', 'pid')]:
                try:
                    if key not in result:
                        result[key] = (parent / name).read_text().strip()
                except OSError:
                    pass
    return result


@contextlib.contextmanager
def port_guard(port, state_dir):
    """Never open the tty just to probe it (opening may toggle DTR/reset a board)."""
    real = os.path.realpath(port)
    if not port or not real.startswith('/dev/') or not os.path.exists(real):
        raise AppError('Select a connected /dev serial port first.')
    if not stat.S_ISCHR(os.stat(real).st_mode):
        raise AppError('Selected port is not a character device.')
    if not os.access(real, os.R_OK | os.W_OK):
        raise AppError('Port permission denied. Add your user to dialout, then log out and reconnect.')
    if not shutil.which('fuser'):
        raise AppError('Busy-port check unavailable. Install psmisc: sudo apt-get install psmisc')
    locks = state_dir / 'locks'
    locks.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(real.encode()).hexdigest() + '.lock'
    with (locks / name).open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AppError('Another assistant operation holds this port.')
        try:
            # Ubuntu's ordinary fuser may miss other users' processes. Inspect as
            # root, requiring a cached credential or explicit interactive sudo.
            command = ['fuser', real]
            if os.geteuid() != 0:
                if not shutil.which('sudo'):
                    raise AppError('sudo is required for a complete cross-user busy-port check.')
                print('Checking port owners with sudo (read-only; may ask for your Linux password).')
                auth = subprocess.run(['sudo', '-v'])
                if auth.returncode:
                    raise AppError('Cannot verify port owners; operation refused.')
                command = ['sudo', '-n'] + command
            check = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            if check.returncode == 0:
                raise AppError('Port is busy (PID(s): {}). Close the monitor/ROS node first. No process was stopped.'.format(check.stdout.strip()))
            if check.returncode != 1 or check.stderr.strip():
                raise AppError('Cannot verify port availability: ' + check.stderr.strip())
            for directory in ('/var/lock', '/run/lock'):
                if (Path(directory) / ('LCK..' + Path(real).name)).exists():
                    raise AppError('Serial lock file exists; resolve it before using this port.')
            yield real
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


class Assistant:
    def __init__(self, cli, config_path, state_dir):
        self.cli = cli
        self.config_path = config_path
        self.state = state_dir
        self.config = load_config(config_path)

    def save(self):
        atomic_json(self.config_path, self.config)

    def command(self, args):
        command = [self.cli, '--no-color']
        urls = self.config['additional_urls']
        if urls:
            command += ['--additional-urls', ','.join(urls)]
        return command + args

    def call(self, args, capture=False):
        out = run_process(self.command(args + (['--json'] if capture else [])), capture,
                          timeout=90 if capture else None)
        if capture:
            try:
                return json.loads(out)
            except ValueError as exc:
                raise AppError('Arduino CLI did not return valid JSON: ' + str(exc))

    def ports(self):
        found = {}
        try:
            for entry in items(self.call(['board', 'list'], True), 'detected_ports'):
                p = entry.get('port', {})
                address = p.get('address', '')
                if address.startswith('/dev/') and p.get('protocol', 'serial') == 'serial':
                    found[os.path.realpath(address)] = {'path': address, 'boards': entry.get('matching_boards', []), 'label': p.get('label', '')}
        except AppError as exc:
            print('CLI discovery unavailable; using Linux devices: ' + str(exc))
        paths = []
        for pattern in ('/dev/ttyACM*', '/dev/ttyUSB*', '/dev/serial/by-id/*', '/dev/arduino*'):
            paths.extend(glob.glob(pattern))
        for address in sorted(paths):
            real = os.path.realpath(address)
            row = found.setdefault(real, {'path': address, 'boards': [], 'label': ''})
            if '/by-id/' in address:
                row['path'] = address
        rows = sorted(found.values(), key=lambda p: p['path'])
        labels = []
        for row in rows:
            meta = usb_metadata(row['path'])
            labels.append('{}\n      {} | VID:PID {}:{} | serial {}\n      {}'.format(
                row['path'], ' '.join(meta.get(k, '') for k in ('vendor', 'product')) or row['label'] or 'Unknown USB device',
                meta.get('vid', '?'), meta.get('pid', '?'), meta.get('serial', '?'),
                ', '.join(b.get('name', '?') for b in row['boards']) or 'Board unknown; select manually (USB bridge is not a board identity).'))
        selected = choose('Serial ports', labels + ['Enter a /dev path manually'])
        if selected < 0:
            return
        port = input('Port path: ').strip() if selected == len(rows) else rows[selected]['path']
        if not port.startswith('/dev/') or not Path(port).exists():
            raise AppError('That /dev path does not exist.')
        self.config['port'] = port
        self.save()

    def ensure_core(self, fqbn=None):
        core = core_id(fqbn or self.config['fqbn'])
        if core in INDEXES and INDEXES[core] not in self.config['additional_urls']:
            if not confirm('Use board package index ' + INDEXES[core] + '?'):
                raise AppError('Board index setup cancelled.')
            self.config['additional_urls'].append(INDEXES[core])
            self.save()
        platforms = items(self.call(['core', 'list'], True), 'platforms')
        if any(platform_id(p) == core for p in platforms):
            return
        if not confirm('Install missing core {} and its toolchain dependencies?'.format(core)):
            raise AppError('Core installation cancelled.')
        self.call(['core', 'update-index'])
        self.call(['core', 'install', core])
        if not any(platform_id(p) == core for p in items(self.call(['core', 'list'], True), 'platforms')):
            raise AppError('Core installation could not be verified.')

    def select_board(self):
        selected = choose('Boards (choose the exact hardware)', [x[0] for x in COMMON] +
                          ['Search installed boards', 'Search Boards Manager / install a core', 'Enter FQBN manually'])
        if selected < 0:
            return
        fqbn = ''
        if selected < len(COMMON):
            fqbn = COMMON[selected][1]
        elif selected == len(COMMON) + 2:
            fqbn = input('FQBN: ').strip()
        else:
            query = input('Board search text: ').strip()
            if not query:
                return
            if selected == len(COMMON) + 1:
                if confirm('Refresh package indexes first (internet required)?'):
                    self.call(['core', 'update-index'])
                boards = items(self.call(['board', 'search', query], True), 'boards')
                i = choose('Boards Manager results', ['{} [{}]'.format(b.get('name', '?'), platform_id(b.get('platform', {})) or '?') for b in boards])
                if i < 0:
                    return
                core = platform_id(boards[i].get('platform', {}))
                if not core:
                    raise AppError('Search result lacks a core ID. Use manual FQBN or update Arduino CLI.')
                self.ensure_core(core + ':placeholder')
            boards = items(self.call(['board', 'listall', query], True), 'boards')
            i = choose('Available board definitions', ['{} [{}]'.format(b.get('name', '?'), b.get('fqbn', '?')) for b in boards])
            if i >= 0:
                fqbn = boards[i]['fqbn']
        if fqbn:
            core_id(fqbn)
            self.config['fqbn'] = fqbn
            self.save()
            print('Selected ' + fqbn + '. Use Board options for CPU/flash/partition settings.')

    def board_options(self):
        self.ensure_core()
        base = ':'.join(self.config['fqbn'].split(':')[:3])
        details = self.call(['board', 'details', '--fqbn', self.config['fqbn']], True)
        current = {}
        if self.config['fqbn'].count(':') == 3:
            current = dict(x.split('=', 1) for x in self.config['fqbn'].split(':')[3].split(','))
        for option in details.get('config_options', []):
            values = option.get('values', [])
            i = choose(option.get('option_label', option['option']) + ' (Back keeps current)',
                       [v.get('value_label', v['value']) + (' [default]' if v.get('selected') else '') for v in values])
            if i >= 0:
                current[option['option']] = values[i]['value']
        self.config['fqbn'] = base + (':' + ','.join(k + '=' + v for k, v in current.items()) if current else '')
        self.save()

    def sketch_path(self):
        if not self.config['sketch']:
            raise AppError('Select a sketch first.')
        path = Path(self.config['sketch']).expanduser().resolve()
        if not path.is_dir() or not (path / (path.name + '.ino')).is_file():
            raise AppError('Sketch directory must contain {}.ino'.format(path.name))
        if (path / 'sketch.yaml').exists():
            raise AppError('This sketch has sketch.yaml profiles which can override CLI settings. Use a copy without sketch.yaml for this assistant.')
        return path

    def select_sketch(self):
        paths = set()
        for root in (Path.home() / 'Arduino', Path.home() / 'arduino', Path.cwd()):
            for entry in root.glob('*/*.ino'):
                if entry.stem == entry.parent.name:
                    paths.add(str(entry.parent.resolve()))
        choices = sorted(paths)
        i = choose('Sketch directory', choices + ['Enter a directory or .ino path'])
        if i < 0:
            return
        value = input('Sketch path: ').strip() if i == len(choices) else choices[i]
        path = Path(value).expanduser().resolve()
        if path.suffix == '.ino':
            path = path.parent
        old = self.config['sketch']
        self.config['sketch'] = str(path)
        try:
            self.sketch_path()
        except AppError:
            self.config['sketch'] = old
            raise
        self.save()

    def fingerprint(self, path):
        digest = hashlib.sha256()
        for entry in sorted(path.rglob('*')):
            if entry.is_file() and '.git' not in entry.relative_to(path).parts:
                digest.update(str(entry.relative_to(path)).encode())
                digest.update(entry.read_bytes())
        return digest.hexdigest()

    def build_dir(self, path):
        key = hashlib.sha256((str(path) + '\0' + self.config['fqbn']).encode()).hexdigest()
        return self.state / 'builds' / key

    def compile(self):
        path = self.sketch_path()
        self.ensure_core()
        build = self.build_dir(path)
        build.mkdir(parents=True, exist_ok=True)
        marker = build / 'assistant-build.json'
        if marker.exists():
            marker.unlink()
        before = self.fingerprint(path)
        self.call(['compile', '--fqbn', self.config['fqbn'], '--build-path', str(build), str(path)])
        if before != self.fingerprint(path):
            raise AppError('Sketch changed during compilation; compile again before uploading.')
        atomic_json(marker, {'fqbn': self.config['fqbn'], 'sketch': str(path), 'fingerprint': before})
        print('Compile succeeded.')

    def upload(self):
        path = self.sketch_path()
        build = self.build_dir(path)
        try:
            saved = json.loads((build / 'assistant-build.json').read_text())
        except (OSError, ValueError):
            raise AppError('No successful assistant build for this sketch and board. Compile first.')
        expected = {'fqbn': self.config['fqbn'], 'sketch': str(path), 'fingerprint': self.fingerprint(path)}
        if saved != expected:
            raise AppError('Sketch changed since compilation. Compile again first.')
        print('\nUpload: {}\nBoard: {}\nPort: {}'.format(path, self.config['fqbn'], self.config['port']))
        if not confirm('Upload this compiled firmware?'):
            return
        with port_guard(self.config['port'], self.state) as port:
            self.call(['upload', '--fqbn', self.config['fqbn'], '--port', port, '--input-dir', str(build), str(path)])
        print('Upload succeeded.')

    def monitor(self):
        self.ensure_core()
        print('Serial monitor: Ctrl+C to return. Baud: ' + str(self.config['baud']))
        with port_guard(self.config['port'], self.state) as port:
            self.call(['monitor', '--port', port, '--fqbn', self.config['fqbn'], '--config', 'baudrate=' + str(self.config['baud'])])

    def edit(self):
        path = self.sketch_path()
        if not shutil.which('nano'):
            raise AppError('Install the editor: sudo apt-get install nano')
        files = sorted(p for p in path.rglob('*') if p.is_file() and p.suffix in ('.ino', '.h', '.hpp', '.c', '.cpp'))
        i = choose('Edit file in nano', [str(p.relative_to(path)) for p in files])
        if i >= 0:
            run_process(['nano', '--', str(files[i])])

    def settings(self):
        i = choose('Settings', ['Serial monitor baud', 'Add a vendor HTTPS board index'])
        if i == 0:
            value = input('Baud (e.g. 57600 or 115200): ').strip()
            if not value.isdigit() or not 1 <= int(value) <= 4000000:
                raise AppError('Invalid baud rate.')
            self.config['baud'] = int(value)
        elif i == 1:
            value = input('Trusted vendor package index HTTPS URL: ').strip()
            if not value.startswith('https://') or ',' in value:
                raise AppError('Enter one HTTPS URL.')
            if value not in self.config['additional_urls']:
                self.config['additional_urls'].append(value)
        self.save()

    def menu(self):
        while True:
            print('\n=== Arduino Flash Assistant ===\nPort: {}\nBoard: {}\nSketch: {}'.format(
                self.config['port'] or '(select)', self.config['fqbn'] or '(select)', self.config['sketch'] or '(select)'))
            try:
                i = choose('Actions', ['Select port', 'Select board', 'Board options / bootloader',
                           'Select sketch', 'Compile', 'Compile + upload', 'Upload last build',
                           'Serial monitor', 'Edit sketch in nano', 'Settings', 'Install/check board core'])
                if i < 0:
                    break
                if i == 5:
                    self.compile()
                    self.upload()
                else:
                    [self.ports, self.select_board, self.board_options, self.select_sketch,
                     self.compile, None, self.upload, self.monitor, self.edit, self.settings, self.ensure_core][i]()
            except (AppError, OSError, ValueError) as exc:
                print('\nStopped: ' + str(exc))
                print('If compilation reported a missing library, install the named library with arduino-cli lib install "Name".')
            except KeyboardInterrupt:
                print('\nCancelled; returning to menu.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cli', default=shutil.which('arduino-cli') or str(Path.home() / '.local/bin/arduino-cli'))
    parser.add_argument('--config', type=Path, default=Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config'))) / 'flash-arduino/config.json')
    parser.add_argument('--state-dir', type=Path, default=Path(os.environ.get('XDG_CACHE_HOME', str(Path.home() / '.cache'))) / 'flash-arduino')
    args = parser.parse_args()
    try:
        if not sys.stdin.isatty():
            raise AppError('Interactive terminal required. Use ssh -t user@jetson flash-arduino')
        if not shutil.which(args.cli):
            raise AppError('arduino-cli not found. Run ./install.sh --with-cli first, or supply --cli /path/to/arduino-cli')
        state = args.state_dir.expanduser().resolve()
        state.mkdir(parents=True, exist_ok=True)
        with (state / 'session.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise AppError('Another assistant is running with this state directory. Close it first.')
            Assistant(args.cli, args.config.expanduser().resolve(), state).menu()
    except (AppError, OSError) as exc:
        print('Error: ' + str(exc), file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print('\nGoodbye.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
