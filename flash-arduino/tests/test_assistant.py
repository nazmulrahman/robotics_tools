import contextlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('assistant', Path(__file__).resolve().parents[1] / 'flash_arduino.py')
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)


class AssistantTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sketch = self.root / 'Blink with spaces'
        self.sketch.mkdir()
        self.source = self.sketch / 'Blink with spaces.ino'
        self.source.write_text('void setup() {}\nvoid loop() {}\n')
        self.app = a.Assistant('arduino-cli', self.root / 'config.json', self.root / 'cache')
        self.app.config.update(sketch=str(self.sketch), fqbn='arduino:avr:uno', port='/dev/test')

    def test_nano_options_map_to_same_core(self):
        for label, fqbn in a.COMMON:
            if 'Nano' in label:
                self.assertEqual(a.core_id(fqbn), 'arduino:avr')
        self.assertIn(('Arduino Nano (ATmega328P, old bootloader)', 'arduino:avr:nano:cpu=atmega328old'), a.COMMON)

    def test_config_roundtrip(self):
        self.app.save()
        self.assertEqual(a.load_config(self.app.config_path), self.app.config)
        self.assertEqual(self.app.config_path.stat().st_mode & 0o777, 0o600)

    def test_invalid_config_not_overwritten(self):
        self.app.config_path.write_text('{broken')
        with self.assertRaises(a.AppError):
            a.load_config(self.app.config_path)
        self.assertEqual(self.app.config_path.read_text(), '{broken')

    def test_failed_compile_invalidates_previous_build(self):
        with patch.object(self.app, 'ensure_core'), patch.object(self.app, 'call'):
            self.app.compile()
        with patch.object(self.app, 'ensure_core'), patch.object(self.app, 'call', side_effect=a.AppError('compile failure')):
            with self.assertRaises(a.AppError):
                self.app.compile()
        with self.assertRaisesRegex(a.AppError, 'No successful'):
            self.app.upload()

    def test_changed_source_refuses_upload(self):
        with patch.object(self.app, 'ensure_core'), patch.object(self.app, 'call'):
            self.app.compile()
        self.source.write_text('changed')
        with self.assertRaisesRegex(a.AppError, 'changed'):
            self.app.upload()

    def test_changed_board_refuses_upload(self):
        with patch.object(self.app, 'ensure_core'), patch.object(self.app, 'call'):
            self.app.compile()
        self.app.config['fqbn'] = 'arduino:avr:nano:cpu=atmega328old'
        with self.assertRaisesRegex(a.AppError, 'No successful'):
            self.app.upload()

    def test_upload_uses_exact_build_and_literal_path(self):
        with patch.object(self.app, 'ensure_core'), patch.object(self.app, 'call'):
            self.app.compile()
        @contextlib.contextmanager
        def free(*args):
            yield '/dev/test'
        with patch.object(a, 'port_guard', free), patch.object(a, 'confirm', return_value=True), patch.object(self.app, 'call') as call:
            self.app.upload()
            cmd = call.call_args[0][0]
            self.assertEqual(cmd[0], 'upload')
            self.assertEqual(cmd[-1], str(self.sketch))
            self.assertIn('--input-dir', cmd)

    def test_busy_port_prevents_cli_upload(self):
        with patch.object(self.app, 'ensure_core'), patch.object(self.app, 'call'):
            self.app.compile()
        with patch.object(a, 'port_guard', side_effect=a.AppError('busy')), patch.object(a, 'confirm', return_value=True), patch.object(self.app, 'call') as call:
            with self.assertRaises(a.AppError):
                self.app.upload()
            call.assert_not_called()

    def test_missing_core_declined(self):
        with patch.object(self.app, 'call', return_value={'platforms': []}) as call, patch.object(a, 'confirm', return_value=False):
            with self.assertRaises(a.AppError):
                self.app.ensure_core()
            self.assertEqual(call.call_count, 1)

    def test_missing_core_installed_and_verified(self):
        results = [{'platforms': []}, None, None, {'platforms': [{'id': 'arduino:avr'}]}]
        with patch.object(self.app, 'call', side_effect=results) as call, patch.object(a, 'confirm', return_value=True):
            self.app.ensure_core()
            self.assertEqual(call.call_args_list[2][0][0], ['core', 'install', 'arduino:avr'])

    def test_board_search_installs_then_resolves_fqbn(self):
        results = [{'boards': [{'name': 'Uno', 'platform': {'metadata': {'id': 'arduino:avr'}}}]}, {'boards': [{'name': 'Uno', 'fqbn': 'arduino:avr:uno'}]}]
        with patch.object(a, 'choose', side_effect=[len(a.COMMON) + 1, 0, 0]), patch('builtins.input', return_value='Uno'), patch.object(a, 'confirm', return_value=False), patch.object(self.app, 'call', side_effect=results), patch.object(self.app, 'ensure_core') as install:
            self.app.select_board()
            install.assert_called_once_with('arduino:avr:placeholder')
            self.assertEqual(self.app.config['fqbn'], 'arduino:avr:uno')

    def test_guard_detects_real_open_terminal(self):
        # Linux PTY demonstrates a real open serial-like device without hardware.
        import pty
        master, slave = pty.openpty()
        try:
            with patch.object(a.os, 'geteuid', return_value=0):
                with self.assertRaisesRegex(a.AppError, 'busy'):
                    with a.port_guard(os.ttyname(slave), self.root):
                        self.fail('Busy terminal passed guard')
        finally:
            os.close(master)
            os.close(slave)

    def test_shell_characters_are_literal(self):
        cmd = self.app.command(['board', 'listall', '$(touch NO); Uno'])
        self.assertEqual(cmd[-1], '$(touch NO); Uno')

    def test_sketch_profiles_refused(self):
        (self.sketch / 'sketch.yaml').write_text('default_profile: other')
        with self.assertRaisesRegex(a.AppError, 'profiles'):
            self.app.sketch_path()


if __name__ == '__main__':
    unittest.main()
