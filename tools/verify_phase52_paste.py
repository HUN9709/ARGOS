"""Exercise the Windows mock-key dialog with disposable credentials and no clipboard access."""
import ctypes as ct
from ctypes import wintypes as wt
import os
from pathlib import Path
import secrets
import sys
from threading import Event, Thread
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.argos_keys import CredentialStore, KeyErrorLocal


WM_SETTEXT, WM_GETTEXT, WM_GETTEXTLENGTH = 0x000C, 0x000D, 0x000E
GWL_STYLE, ES_PASSWORD, BM_CLICK = -16, 0x20, 0x00F5
GWL_EXSTYLE, WS_EX_APPWINDOW, WS_EX_TOPMOST = -20, 0x40000, 0x8
SW_MINIMIZE, GA_ROOT, GA_ROOTOWNER = 6, 2, 3
IDOK, IDCANCEL, KEY, SECRET, STATUS = 1, 2, 101, 102, 103


def windows_api():
    user = ct.WinDLL("user32", use_last_error=True)
    user.GetClassNameW.argtypes = wt.HWND, wt.LPWSTR, ct.c_int
    user.GetWindowThreadProcessId.argtypes = wt.HWND, ct.POINTER(wt.DWORD)
    user.GetWindowThreadProcessId.restype = wt.DWORD
    user.IsWindowVisible.argtypes = (wt.HWND,)
    user.IsIconic.argtypes = (wt.HWND,)
    user.ShowWindowAsync.argtypes = wt.HWND, ct.c_int
    user.GetWindowRect.argtypes = wt.HWND, ct.POINTER(wt.RECT)
    user.WindowFromPoint.argtypes = (wt.POINT,)
    user.WindowFromPoint.restype = wt.HWND
    user.GetAncestor.argtypes = wt.HWND, wt.UINT
    user.GetAncestor.restype = wt.HWND
    user.GetDlgItem.argtypes = wt.HWND, ct.c_int
    user.GetDlgItem.restype = wt.HWND
    user.GetWindowLongW.argtypes = wt.HWND, ct.c_int
    user.SendMessageTimeoutW.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, ct.c_void_p,
                                         wt.UINT, wt.UINT, ct.POINTER(ct.c_size_t))
    user.SendMessageTimeoutW.restype = wt.LPARAM
    return user


def wait_dialog(user, worker):
    # Never search the desktop for other ARGOS windows, even when their titles match.
    callback = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    user.EnumThreadWindows.argtypes = wt.DWORD, callback, wt.LPARAM
    dialogs = []

    @callback
    def collect(hwnd, _):
        pid = wt.DWORD()
        tid = user.GetWindowThreadProcessId(hwnd, ct.byref(pid))
        if pid.value == os.getpid() and tid == worker.native_id and user.IsWindowVisible(hwnd):
            name = ct.create_unicode_buffer(64)
            user.GetClassNameW(hwnd, name, len(name))
            if name.value == "#32770":
                dialogs.append(hwnd)
        return True

    deadline = time.monotonic() + 8
    while worker.is_alive() and time.monotonic() < deadline:
        user.EnumThreadWindows(worker.native_id, collect, 0)
        if dialogs:
            assert len(dialogs) == 1, "multiple test dialogs appeared"
            return dialogs[0]
        time.sleep(.05)
    raise AssertionError("test process did not open its own credential dialog")


def uncovered(user, dialog):
    rect = wt.RECT()
    if not user.IsWindowVisible(dialog) or user.IsIconic(dialog):
        return False
    if not user.GetWindowRect(dialog, ct.byref(rect)):
        return False
    center = wt.POINT((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
    hit = user.WindowFromPoint(center)
    if user.GetAncestor(hit, GA_ROOT) != dialog:
        # The native password edit may show a Caps Lock balloon over the center.
        # Accept only this dialog's tooltip, never an unrelated or covering window.
        name = ct.create_unicode_buffer(64)
        user.GetClassNameW(hit, name, len(name))
        if name.value != "tooltips_class32" or user.GetAncestor(hit, GA_ROOTOWNER) != dialog:
            return False
    for control in (KEY, SECRET):
        item = user.GetDlgItem(dialog, control)
        if not item or not user.GetWindowRect(item, ct.byref(rect)):
            return False
        y = (rect.top + rect.bottom) // 2
        if not any(user.WindowFromPoint(wt.POINT(x, y)) == item
                   for x in ((rect.left + rect.right) // 2, rect.right - 12, rect.left + 12)):
            return False
    return True


def exercise(store, action, pair):
    user, stop, errors = windows_api(), Event(), []

    def register():
        try:
            store.paste(stop, account="test")
        except Exception as exc:
            errors.append(type(exc))

    def send(control, message, wparam=0, data=None):
        item = user.GetDlgItem(dialog, control)
        assert item, f"missing control {control}"
        result = ct.c_size_t()
        if not user.SendMessageTimeoutW(item, message, wparam, data, 2, 2000, ct.byref(result)):
            raise AssertionError(f"control {control} did not respond")
        return result.value

    def fill(key, secret):
        for control, value in ((KEY, key), (SECRET, secret)):
            ok = send(control, WM_SETTEXT, 0, ct.create_unicode_buffer(value))
            assert ok

    def read_text(control):
        text = ct.create_unicode_buffer(512)
        send(control, WM_GETTEXT, len(text), text)
        return text.value

    def wait_for(condition, failure):
        deadline = time.monotonic() + 3
        while worker.is_alive() and time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.05)
        raise AssertionError(failure)

    def check_visible():
        wait_for(lambda: uncovered(user, dialog), "credential dialog did not come into view")
        assert user.GetWindowLongW(dialog, GWL_EXSTYLE) & WS_EX_APPWINDOW, "missing taskbar style"
        time.sleep(1.5)  # Allow the temporary foreground boost to expire.
        assert not user.GetWindowLongW(dialog, GWL_EXSTYLE) & WS_EX_TOPMOST, "dialog stayed topmost"

    worker = Thread(target=register, daemon=True)
    worker.start()
    try:
        dialog = wait_dialog(user, worker)
        for control in (KEY, SECRET):
            assert user.GetWindowLongW(user.GetDlgItem(dialog, control), GWL_STYLE) & ES_PASSWORD
            assert send(control, WM_GETTEXTLENGTH) == 0, "credential field was prefilled"
        if action == "save":
            check_visible()
            initial = read_text(STATUS)
            fill(pair[0], pair[0])
            send(IDOK, BM_CLICK)
            notice = read_text(STATUS)
            assert notice and notice != initial and pair[0] not in notice
            assert worker.is_alive() and user.IsWindowVisible(dialog) and not store.exists()
            values = (" " + pair[0], pair[1] + " ")
            fill(*values)
            edits = tuple(user.GetDlgItem(dialog, control) for control in (KEY, SECRET))
            if not user.ShowWindowAsync(dialog, SW_MINIMIZE):
                raise AssertionError("could not request minimization")
            wait_for(lambda: user.IsIconic(dialog), "credential dialog did not minimize")
            store.show_paste()
            check_visible()
            assert wait_dialog(user, worker) == dialog, "credential dialog was replaced"
            assert tuple(user.GetDlgItem(dialog, control) for control in (KEY, SECRET)) == edits
            assert tuple(read_text(control) for control in (KEY, SECRET)) == values, "edits changed on restore"
            print("PASS taskbar style, visible center, same dialog and edits restored, no lasting topmost")
            send(IDOK, BM_CLICK)
        else:
            fill("new_" + pair[0], "new_" + pair[1])
            if action == "cancel":
                send(IDCANCEL, BM_CLICK)
            else:
                stop.set()
        worker.join(5)
        assert not worker.is_alive(), f"dialog still open after {action}"
        assert errors == ([] if action == "save" else [KeyErrorLocal]), errors
        assert store.read() == pair
    finally:
        stop.set()
        worker.join(3)


def run():
    store = CredentialStore("synthetic-" + secrets.token_hex(16), False)
    pair = tuple("synthetic_" + secrets.token_hex(16) for _ in range(2))
    assert not store.exists()
    try:
        exercise(store, "save", pair)
        print("PASS masked fields, rejected duplicate, saved and read trimmed synthetic keys")
        for action in ("cancel", "stop"):
            exercise(store, action, pair)
            print(f"PASS {action} closed the dialog and preserved the stored pair")
    finally:
        store.delete()
        assert not store.exists()
        print("PASS disposable credential removed")


if __name__ == "__main__":
    run()
