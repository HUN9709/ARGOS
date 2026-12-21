"""Native Windows directory picker for the local market-data store."""
import ctypes as ct
from ctypes import wintypes as wt
from pathlib import Path
import re
import stat
import sys

from app.argos_keys import _present_dialog


_ERROR = "Windows에서 시세 저장 폴더 선택 창을 열 수 없습니다."
_LOCATION = "이 PC의 고정 드라이브에서 연결 지점이 없는 폴더를 선택하세요."


def _local_directory(text, drive_type):
    # Check the root before touching the filesystem. Refuse UNC, devices and mapped drives.
    if not re.fullmatch(r"[a-zA-Z]:\\[^:]*", text) or drive_type(text[:3]) != 3:  # DRIVE_FIXED
        return None
    path = Path(text)
    if ".." in path.parts:
        return None
    try:
        # Walk from the root so a junction cannot redirect the next lookup onto a share.
        for item in (*reversed(path.parents), path):
            info = item.lstat()
            if (not stat.S_ISDIR(info.st_mode)
                    or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return None
    except OSError:
        return None
    return path


def choose(stop):
    """Run on a UI worker thread. Cancellation, including app shutdown, returns None."""
    if stop.is_set():
        return None
    if sys.platform != "win32":
        raise ValueError(_ERROR)
    try:
        ole = ct.WinDLL("ole32")
        ole.CoInitializeEx.argtypes, ole.CoInitializeEx.restype = [ct.c_void_p, wt.DWORD], wt.LONG
        ole.CoUninitialize.argtypes, ole.CoUninitialize.restype = [], None
        ole.CoTaskMemFree.argtypes, ole.CoTaskMemFree.restype = [ct.c_void_p], None
        if ole.CoInitializeEx(None, 2) < 0:  # COINIT_APARTMENTTHREADED
            raise ValueError(_ERROR)
        try:
            return _browse(stop, ole)
        finally:
            ole.CoUninitialize()
    except (AttributeError, OSError, ct.ArgumentError):
        raise ValueError(_ERROR) from None


def _browse(stop, ole):
    shell, user = ct.WinDLL("shell32"), ct.WinDLL("user32")
    drive_type = ct.WinDLL("kernel32").GetDriveTypeW
    drive_type.argtypes, drive_type.restype = [wt.LPCWSTR], wt.UINT
    callback = ct.WINFUNCTYPE(ct.c_int, wt.HWND, wt.UINT, wt.LPARAM, wt.LPARAM)
    timer_proc = ct.WINFUNCTYPE(None, wt.HWND, wt.UINT, ct.c_size_t, wt.DWORD)

    class BrowseInfo(ct.Structure):
        _fields_ = [("owner", wt.HWND), ("root", ct.c_void_p), ("name", wt.LPWSTR),
                    ("title", wt.LPCWSTR), ("flags", wt.UINT), ("notify", callback),
                    ("param", wt.LPARAM), ("image", ct.c_int)]

    shell.SHBrowseForFolderW.argtypes, shell.SHBrowseForFolderW.restype = [ct.POINTER(BrowseInfo)], ct.c_void_p
    shell.SHGetPathFromIDListEx.argtypes = [ct.c_void_p, wt.LPWSTR, wt.DWORD, wt.DWORD]
    shell.SHGetPathFromIDListEx.restype = wt.BOOL
    user.SetTimer.argtypes = [wt.HWND, ct.c_size_t, wt.UINT, timer_proc]
    user.SetTimer.restype = ct.c_size_t
    user.KillTimer.argtypes = [wt.HWND, ct.c_size_t]
    user.SendMessageW.argtypes = user.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user.SendMessageW.restype = ct.c_ssize_t
    user.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.UINT]
    failed = False
    presented = False

    def directory(pidl):
        text = ct.create_unicode_buffer(32768)
        if pidl and shell.SHGetPathFromIDListEx(pidl, text, len(text), 0):
            return _local_directory(text.value, drive_type)
        return None

    def close(hwnd):
        user.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE

    @timer_proc
    def poll(hwnd, message, timer_id, instant):
        nonlocal presented, failed
        try:
            if stop.is_set() or failed:
                user.KillTimer(hwnd, timer_id)
                close(hwnd)
            elif presented is False:
                presented = True
                _present_dialog(user, hwnd)
            elif presented is True:
                # Restore normal z-order after the initial foreground request.
                user.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x13)
                presented = None
        except Exception:
            failed = True
            close(hwnd)

    @callback
    def notify(hwnd, message, value, param):
        nonlocal failed
        try:
            if message == 1:  # BFFM_INITIALIZED
                if stop.is_set():
                    close(hwnd)
                elif not user.SetTimer(hwnd, 0xA705, 100, poll):
                    failed = True
                    close(hwnd)
            elif message == 2:  # BFFM_SELCHANGED
                valid = directory(value) is not None
                user.SendMessageW(hwnd, 0x0400 + 101, 0, int(valid))  # BFFM_ENABLEOK
        except Exception:
            failed = True
            close(hwnd)
        return 0

    # BIF_RETURNONLYFSDIRS, BIF_DONTGOBELOWDOMAIN, BIF_NEWDIALOGSTYLE and BIF_NOTRANSLATETARGETS.
    name = ct.create_unicode_buffer(32768)
    info = BrowseInfo(name=ct.cast(name, wt.LPWSTR), flags=0x443, notify=notify,
                      title="ARGOS · 시세 저장 폴더 선택\n이 PC의 고정 드라이브에서 폴더를 선택하세요.")
    if stop.is_set():
        return None
    pidl = shell.SHBrowseForFolderW(ct.byref(info))
    try:
        if failed:
            raise ValueError(_ERROR)
        if stop.is_set() or not pidl:
            return None
        selected = directory(pidl)
        if selected is None:
            raise ValueError(_LOCATION)
        return selected
    finally:
        if pidl:
            ole.CoTaskMemFree(pidl)
