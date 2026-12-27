import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.runtime import MaaRuntime, RuntimeErrorMessage
from app.main import AutomationWindow


class AdbDiscoveryTests(unittest.TestCase):
    def discover(self, before, after, open_ports=(), configured=(16416,)):
        with tempfile.TemporaryDirectory() as tmp:
            adb = Path(tmp) / 'adb.exe'
            adb.touch()
            with patch.object(MaaRuntime, '_mumu_config_ports', return_value=set(configured)), \
                 patch.object(MaaRuntime, '_adb_device_states', side_effect=[before, after]), \
                 patch.object(MaaRuntime, '_port_is_open', side_effect=lambda port: port in open_ports), \
                 patch('app.runtime.subprocess.run') as run:
                result = MaaRuntime.discover_emulator_addresses(adb)
                calls = [call.args[0] for call in run.call_args_list]
        return result, calls

    def test_ldplayer_serial_survives_mumu_config(self):
        states = {'emulator-5554': 'device', '127.0.0.1:16416': 'device'}
        devices, calls = self.discover(states, states)
        self.assertEqual(devices, ['emulator-5554', '127.0.0.1:16416'])
        self.assertFalse(any('connect' in call for call in calls))

    def test_new_ldplayer_tcp_endpoint(self):
        devices, calls = self.discover({}, {'127.0.0.1:5557': 'device'}, (5557,))
        self.assertEqual(devices, ['127.0.0.1:5557'])
        self.assertTrue(any(call[1:] == ['connect', '127.0.0.1:5557'] for call in calls))

    def test_duplicate_serial_and_tcp_are_one_device(self):
        states = {'emulator-5554': 'device', '127.0.0.1:5555': 'device', 'localhost:5555': 'device'}
        self.assertEqual(self.discover(states, states)[0], ['emulator-5554'])

    def test_same_guest_on_multiple_ports_prefers_configured_port(self):
        states = {'127.0.0.1:5555': 'device', '127.0.0.1:7555': 'device', '127.0.0.1:16416': 'device'}
        with patch.object(MaaRuntime, '_device_boot_id', return_value='same-guest'):
            self.assertEqual(self.discover(states, states)[0], ['127.0.0.1:16416'])

    def test_distinct_guests_keep_distinct_ports(self):
        states = {'emulator-5554': 'device', '127.0.0.1:16416': 'device'}
        with patch.object(MaaRuntime, '_device_boot_id', side_effect=lambda adb, addr: addr):
            self.assertEqual(self.discover(states, states)[0], list(states))

    def test_offline_disappearing_remote_and_usb_not_listed(self):
        before = {'emulator-5554': 'device'}
        after = {'emulator-5554': 'offline', '127.0.0.1:5557': 'unauthorized',
                 '192.168.1.8:5555': 'device', 'phone-serial': 'device'}
        self.assertEqual(self.discover(before, after)[0], [])

    def test_custom_loopback_port_is_retained(self):
        states = {'127.0.0.1:61234': 'device'}
        self.assertEqual(self.discover(states, states)[0], list(states))

    def test_registered_serial_does_not_call_adb_connect(self):
        runtime = MaaRuntime(Path('.'), Path('adb.exe'), 'emulator-5554', Path('resource'))
        with patch.object(MaaRuntime, '_adb_device_states', return_value={'emulator-5554': 'device'}), \
             patch('app.runtime.subprocess.run') as run:
            runtime._ensure_adb_connection()
            run.assert_not_called()

    def test_offline_serial_does_not_call_adb_connect(self):
        runtime = MaaRuntime(Path('.'), Path('adb.exe'), 'emulator-5554', Path('resource'))
        with patch.object(MaaRuntime, '_adb_device_states', return_value={}), \
             patch('app.runtime.subprocess.run') as run:
            with self.assertRaises(RuntimeErrorMessage):
                runtime._ensure_adb_connection()
            run.assert_not_called()

    def test_ldplayer_installation_adb_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'leidian' / 'LDPlayer9'
            root.mkdir(parents=True)
            adb = root / 'adb.exe'
            adb.touch()
            with patch.object(MaaRuntime, '_emulator_install_dirs', return_value=[root]), \
                 patch('app.runtime.shutil.which', return_value=None):
                self.assertEqual(MaaRuntime.find_adb_path(), adb)
                self.assertEqual(MaaRuntime.find_adb_path(adb), adb)

    def test_missing_explicit_adb_does_not_silently_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeErrorMessage):
                MaaRuntime.find_adb_path(Path(tmp) / 'missing.exe')

    def connect_selection(self, requested, detected):
        window = SimpleNamespace(settings={}, app_dir=Path('.'), runtime=None)
        with patch('app.main.MaaRuntime') as runtime_type:
            runtime_type.find_adb_path.return_value = Path('adb.exe')
            runtime_type.discover_emulator_addresses.return_value = detected
            AutomationWindow._connect(window, requested, None)
            return runtime_type.call_args.args[2]

    def test_manual_ldplayer_selection_not_overridden_by_mumu(self):
        self.assertEqual(self.connect_selection('127.0.0.1:5555', ['127.0.0.1:16416']), '127.0.0.1:5555')

    def test_auto_requires_selection_when_multiple_devices(self):
        with self.assertRaises(RuntimeErrorMessage):
            self.connect_selection('auto', ['emulator-5554', '127.0.0.1:16416'])

    def test_auto_selects_single_device(self):
        self.assertEqual(self.connect_selection('auto', ['emulator-5554']), 'emulator-5554')


if __name__ == '__main__':
    unittest.main()
