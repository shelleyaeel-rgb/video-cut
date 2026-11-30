"""Resolve the foreground Delta Force window for OBS window capture on Windows."""
import ctypes
from ctypes import wintypes
from functools import lru_cache
import ntpath
import sys


@lru_cache(maxsize=1)
def _window_apis():
    user = ctypes.WinDLL('user32')
    kernel = ctypes.WinDLL('kernel32')
    dwm = ctypes.WinDLL('dwmapi')
    hwnd, dword = wintypes.HWND, wintypes.DWORD
    for func, result, args in (
        (user.GetForegroundWindow, hwnd, []),
        (user.IsIconic, wintypes.BOOL, [hwnd]),
        (user.IsWindowVisible, wintypes.BOOL, [hwnd]),
        (user.GetClassNameW, ctypes.c_int, [hwnd, wintypes.LPWSTR, ctypes.c_int]),
        (user.GetWindowTextW, ctypes.c_int, [hwnd, wintypes.LPWSTR, ctypes.c_int]),
        (user.GetWindowThreadProcessId, dword, [hwnd, ctypes.POINTER(dword)]),
        (dwm.DwmGetWindowAttribute, ctypes.c_long, [hwnd, dword, ctypes.c_void_p, dword]),
        (kernel.OpenProcess, wintypes.HANDLE, [dword, wintypes.BOOL, dword]),
        (kernel.K32GetProcessImageFileNameW, dword, [wintypes.HANDLE, wintypes.LPWSTR, dword]),
        (kernel.CloseHandle, wintypes.BOOL, [wintypes.HANDLE]),
    ):
        func.restype, func.argtypes = result, args
    return user, dwm, kernel


def foreground_delta_window():
    """Return the live OBS source ID only while the verified game owns focus."""
    if sys.platform != 'win32':
        return None
    user, dwm, kernel = _window_apis()
    hwnd = user.GetForegroundWindow()
    if not hwnd or not user.IsWindowVisible(hwnd) or user.IsIconic(hwnd):
        return None
    window_class = ctypes.create_unicode_buffer(256)
    if not user.GetClassNameW(hwnd, window_class, len(window_class)) or window_class.value != 'UnrealWindow':
        return None
    title = ctypes.create_unicode_buffer(512)
    title_length = user.GetWindowTextW(hwnd, title, len(title))
    if not 0 < title_length < len(title) - 1 or title.value.strip().casefold() not in ('三角洲行动', 'delta force'):
        return None
    cloaked = wintypes.DWORD()
    dwm_cloaked = 14  # DWMWA_CLOAKED
    if dwm.DwmGetWindowAttribute(hwnd, dwm_cloaked, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) or cloaked.value:
        return None
    pid = wintypes.DWORD()
    if not user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or not pid.value:
        return None
    process = kernel.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    try:
        # Use the same image-name API and MAX_PATH limit as OBS 32.2.2.
        path = ctypes.create_unicode_buffer(260)
        length = kernel.K32GetProcessImageFileNameW(process, path, len(path))
        if not 0 < length < len(path):
            return None
        exe = ntpath.basename(path.value)
    finally:
        kernel.CloseHandle(process)
    if exe.casefold() != 'deltaforceclient-win64-shipping.exe' or user.GetForegroundWindow() != hwnd:
        return None
    # OBS escapes each component before joining; keep the game's trailing spaces.
    fields = (title.value, window_class.value, exe)
    obs_id = ':'.join(field.replace('#', '#22').replace(':', '#3A') for field in fields)
    return {'kind': 'window', 'id': obs_id, 'name': f'[{exe}]: {title.value}'}
