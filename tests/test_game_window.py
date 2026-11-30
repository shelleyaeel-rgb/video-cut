import unittest
from unittest.mock import Mock, patch

from native.capture_host import Host
from videocut import game_window


class ForegroundGameWindowTests(unittest.TestCase):
    def setUp(self):
        self.user, self.dwm, self.kernel = Mock(), Mock(), Mock()
        self.user.GetForegroundWindow.return_value = 345
        self.user.IsWindowVisible.return_value = True
        self.user.IsIconic.return_value = False
        self.title = '三角洲行动  '
        self.window_class = 'UnrealWindow'
        self.exe = r'\Device\HarddiskVolume3\Game\DeltaForceClient-Win64-Shipping.exe'
        def write_text(value, buffer):
            buffer.value = value
            return len(value)
        self.user.GetClassNameW.side_effect = lambda hwnd, buf, size: write_text(self.window_class, buf)
        self.user.GetWindowTextW.side_effect = lambda hwnd, buf, size: write_text(self.title, buf)
        def thread_id(hwnd, pid):
            pid._obj.value = 456
            return 567
        self.user.GetWindowThreadProcessId.side_effect = thread_id
        self.dwm.DwmGetWindowAttribute.return_value = 0
        self.kernel.OpenProcess.return_value = 234
        self.kernel.K32GetProcessImageFileNameW.side_effect = lambda proc, buf, size: write_text(self.exe, buf)
        platform = patch.object(game_window.sys, 'platform', 'win32')
        platform.start()
        self.addCleanup(platform.stop)
        apis = patch.object(game_window, '_window_apis', return_value=(self.user, self.dwm, self.kernel))
        apis.start()
        self.addCleanup(apis.stop)

    def test_uses_game_executable_and_preserves_exact_obs_window_title(self):
        source = game_window.foreground_delta_window()
        self.assertEqual(source, {'kind': 'window',
                                  'id': '三角洲行动  :UnrealWindow:DeltaForceClient-Win64-Shipping.exe',
                                  'name': '[DeltaForceClient-Win64-Shipping.exe]: 三角洲行动  '})
        self.kernel.OpenProcess.assert_called_once_with(0x1000, False, 456)
        self.kernel.CloseHandle.assert_called_once_with(234)

    def test_desktop_unrelated_window_and_unverified_process_are_not_recordable(self):
        self.window_class = 'Chrome_WidgetWin_1'
        self.assertIsNone(game_window.foreground_delta_window())
        self.kernel.OpenProcess.assert_not_called()
        self.window_class, self.title = 'UnrealWindow', 'Some other game'
        self.assertIsNone(game_window.foreground_delta_window())
        self.kernel.OpenProcess.assert_not_called()
        self.title, self.exe = 'Delta Force', r'C:\unrelated.exe'
        self.assertIsNone(game_window.foreground_delta_window())
        self.kernel.CloseHandle.assert_called_once()
        self.kernel.OpenProcess.return_value = 0
        self.assertIsNone(game_window.foreground_delta_window())
        self.kernel.CloseHandle.assert_called_once()

    def test_minimized_cloaked_or_changed_focus_never_resolves_a_target(self):
        self.user.IsIconic.return_value = True
        self.assertIsNone(game_window.foreground_delta_window())
        self.user.IsIconic.return_value = False
        def cloaked(hwnd, attribute, flag, size):
            flag._obj.value = 1
            return 0
        self.dwm.DwmGetWindowAttribute.side_effect = cloaked
        self.assertIsNone(game_window.foreground_delta_window())
        self.kernel.OpenProcess.assert_not_called()
        self.dwm.DwmGetWindowAttribute.side_effect = None
        self.user.GetForegroundWindow.side_effect = [345, 999]
        self.assertIsNone(game_window.foreground_delta_window())

    def test_delta_wgc_uses_executable_priority_and_ordinary_windows_keep_original_matching(self):
        host = Host.__new__(Host)
        host.source = Mock(side_effect=StopIteration)
        for source, priority in [(game_window.foreground_delta_window(), 2),
                                 ({'id': 'X:UnrealWindow:other.exe', 'kind': 'window'}, 0)]:
            with self.assertRaises(StopIteration):
                host._setup_sources({'source': source})
            name, _, settings = host.source.call_args.args
            self.assertEqual(name, 'window_capture')
            self.assertEqual((settings['window'], settings['priority']), (source['id'], priority))
