"""Windows-only smoke test of native file selection and a disposable mock credential."""
from ctypes import wintypes as wt
import ctypes as ct
import os
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.argos_keys import CredentialStore


def select(role, path):
    # Constrain everything to a dialog owned by this temporary test process.
    user = ct.WinDLL("user32", use_last_error=True)
    user.FindWindowExW.argtypes = wt.HWND, wt.HWND, wt.LPCWSTR, wt.LPCWSTR
    user.FindWindowExW.restype = wt.HWND
    user.GetWindowThreadProcessId.argtypes = wt.HWND, ct.POINTER(wt.DWORD)
    user.PostMessageW.argtypes = wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM
    user.SendMessageW.argtypes = wt.HWND, wt.UINT, wt.WPARAM, wt.LPCWSTR
    title = f"ARGOS · 키움 모의투자 {role} 파일 선택"
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        hwnd = None
        while hwnd := user.FindWindowExW(None, hwnd, "#32770", title):
            pid = wt.DWORD()
            user.GetWindowThreadProcessId(hwnd, ct.byref(pid))
            if pid.value == os.getpid():
                time.sleep(.35)
                enum = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
                user.EnumChildWindows.argtypes = wt.HWND, enum, wt.LPARAM
                user.GetClassNameW.argtypes = wt.HWND, wt.LPWSTR, ct.c_int
                user.GetDlgCtrlID.argtypes = (wt.HWND,)
                boxes = []
                @enum
                def child(item, data):
                    classname = ct.create_unicode_buffer(100)
                    user.GetClassNameW(item, classname, len(classname))
                    if classname.value == "Edit" and user.GetDlgCtrlID(item) in (1148, 1152):
                        boxes.append(item)
                    return True
                user.EnumChildWindows(hwnd, child, 0)
                assert len(boxes) == 1, [user.GetDlgCtrlID(b) for b in boxes]
                assert user.SendMessageW(boxes[0], 0x000C, 0, str(path))
                time.sleep(.2)
                user.PostMessageW(hwnd, 0x0111, 1, 0)
                return
        time.sleep(.05)
    raise AssertionError("test file selector unavailable")


def run():
    store = CredentialStore("synthetic-" + secrets.token_hex(16), False)
    with TemporaryDirectory(prefix="argos-vault-test-") as directory:
        files = [Path(directory) / ("00000000_" + role + ".txt") for role in ("appkey", "secretkey")]
        pair = tuple("synthetic_" + secrets.token_hex(12) for _ in files)
        for path, value in zip(files, pair):
            path.write_text(value, encoding="utf-8")
        assert not store.exists()
        try:
            worker = Thread(target=store.register, args=(Event(),), daemon=True)
            worker.start()
            select("App Key", files[0])
            select("App Secret", files[1])
            worker.join(5)
            assert not worker.is_alive() and store.exists() and store.read() == pair
            print("PASS two native file dialogs, disposable credential write and read")
        finally:
            store.delete()
            assert not store.exists()
            print("PASS disposable credential removed")


if __name__ == "__main__":
    run()
