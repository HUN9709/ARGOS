"""ARGOS notification icon. Only the tray thread touches Win32 UI objects."""
import ctypes as C
from ctypes import wintypes as W
import os
import threading
import time


CLASS_NAME = "ARGOS.Paper.Tray"
CMD_OPEN, CMD_PAUSE, CMD_EXIT = 1001, 1002, 1003
_ACTIONS = {CMD_OPEN: "open", CMD_PAUSE: "pause", CMD_EXIT: "exit"}
_WM_ICON, _WM_STATUS = 0x8001, 0x8002
_WM_CLOSE, _WM_DESTROY, _WM_COMMAND = 0x0010, 0x0002, 0x0111
_ADD, _MODIFY, _DELETE = 0, 1, 2


class _IconData(C.Structure):
    _fields_ = [
        ("cbSize", W.DWORD), ("hWnd", W.HWND), ("uID", W.UINT),
        ("uFlags", W.UINT), ("uCallbackMessage", W.UINT), ("hIcon", W.HICON),
        ("szTip", W.WCHAR * 128), ("dwState", W.DWORD), ("dwStateMask", W.DWORD),
        ("szInfo", W.WCHAR * 256), ("uTimeout", W.UINT), ("szInfoTitle", W.WCHAR * 64),
        ("dwInfoFlags", W.DWORD), ("guidItem", C.c_ubyte * 16), ("hBalloonIcon", W.HICON),
    ]


def _bind(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.restype, fn.argtypes = result, args
    return fn


class Tray:
    def __init__(self, icon_path, on_action, *, label=""):
        self._title = "ARGOS · " + label if label else "ARGOS"
        self._icon_path = os.path.abspath(icon_path)
        self._on_action = on_action
        self._paper = False
        self._ready = threading.Event()
        self._closing = threading.Event()
        self._error = None
        self.hwnd = 0
        self._thread = threading.Thread(target=self._run, name="ARGOS tray", daemon=True)

    def start(self):
        if os.name != "nt":
            raise OSError("ARGOS 알림 영역은 Windows에서만 지원합니다.")
        self._thread.start()
        if not self._ready.wait(4):
            self._closing.set()
            self._post_message(_WM_CLOSE)
            raise OSError("ARGOS 알림 영역을 시작하지 못했습니다.")
        if self._error:
            raise OSError("ARGOS 알림 영역을 시작하지 못했습니다. " + str(self._error)) from self._error

    def _post_message(self, message):
        hwnd = self.hwnd
        if hwnd:
            self._post(hwnd, message, 0, 0)

    def set_status(self, paper: bool):
        if bool(paper) != self._paper:
            self._paper = bool(paper)
            self._post_message(_WM_STATUS)

    def close(self):
        self._closing.set()
        self._post_message(_WM_CLOSE)
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(2)

    def _run(self):
        try:
            self._pump()
        except Exception as exc:
            self._error = exc
            if self._ready.is_set() and not self._closing.is_set():
                self._on_action("exit")
        finally:
            self._ready.set()

    def _pump(self):
        user = C.WinDLL("user32", use_last_error=True)
        kernel = C.WinDLL("kernel32", use_last_error=True)
        shell = C.WinDLL("shell32", use_last_error=True)
        args = (W.HWND, W.UINT, W.WPARAM, W.LPARAM)
        wnd_proc = C.WINFUNCTYPE(C.c_ssize_t, *args)

        class WindowClass(C.Structure):
            _fields_ = [
                ("style", W.UINT), ("proc", wnd_proc), ("clsExtra", C.c_int),
                ("wndExtra", C.c_int), ("instance", W.HINSTANCE), ("icon", W.HICON),
                ("cursor", W.HANDLE), ("brush", W.HBRUSH), ("menu", W.LPCWSTR),
                ("name", W.LPCWSTR),
            ]

        instance = _bind(kernel, "GetModuleHandleW", W.HINSTANCE, W.LPCWSTR)(None)
        register = _bind(user, "RegisterClassW", W.ATOM, C.POINTER(WindowClass))
        unregister = _bind(user, "UnregisterClassW", W.BOOL, W.LPCWSTR, W.HINSTANCE)
        create = _bind(user, "CreateWindowExW", W.HWND, W.DWORD, W.LPCWSTR, W.LPCWSTR,
                       W.DWORD, C.c_int, C.c_int, C.c_int, C.c_int, W.HWND, W.HMENU,
                       W.HINSTANCE, W.LPVOID)
        destroy = _bind(user, "DestroyWindow", W.BOOL, W.HWND)
        default = _bind(user, "DefWindowProcW", C.c_ssize_t, *args)
        quit_loop = _bind(user, "PostQuitMessage", None, C.c_int)
        self._post = _bind(user, "PostMessageW", W.BOOL, *args)
        read = _bind(user, "GetMessageW", C.c_int, C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT)
        dispatch = _bind(user, "DispatchMessageW", C.c_ssize_t, C.POINTER(W.MSG))
        load_image = _bind(user, "LoadImageW", W.HANDLE, W.HINSTANCE, W.LPCWSTR, W.UINT,
                           C.c_int, C.c_int, W.UINT)
        free_icon = _bind(user, "DestroyIcon", W.BOOL, W.HICON)
        notify = _bind(shell, "Shell_NotifyIconW", W.BOOL, W.DWORD, C.POINTER(_IconData))
        taskbar_created = _bind(user, "RegisterWindowMessageW", W.UINT, W.LPCWSTR)("TaskbarCreated")
        menu_create = _bind(user, "CreatePopupMenu", W.HMENU)
        append = _bind(user, "AppendMenuW", W.BOOL, W.HMENU, W.UINT, C.c_size_t, W.LPCWSTR)
        track = _bind(user, "TrackPopupMenu", W.BOOL, W.HMENU, W.UINT, C.c_int,
                      C.c_int, C.c_int, W.HWND, W.LPVOID)
        free_menu = _bind(user, "DestroyMenu", W.BOOL, W.HMENU)
        cursor = _bind(user, "GetCursorPos", W.BOOL, C.POINTER(W.POINT))
        foreground = _bind(user, "SetForegroundWindow", W.BOOL, W.HWND)

        def popup(hwnd):
            point = W.POINT()
            if not cursor(C.byref(point)):
                return
            menu = menu_create()
            if not menu:
                return
            try:
                append(menu, 0, CMD_OPEN, "창 열기")
                append(menu, 0, CMD_PAUSE, "모의투자 중지")
                append(menu, 0x800, 0, None)  # MF_SEPARATOR
                append(menu, 0, CMD_EXIT, "ARGOS 종료")
                foreground(hwnd)
                track(menu, 0x02, point.x, point.y, 0, hwnd, None)  # TPM_RIGHTBUTTON
                self._post(hwnd, 0, 0, 0)  # Dismiss cleanly when clicking outside.
            finally:
                free_menu(menu)

        icon = _IconData(cbSize=C.sizeof(_IconData), uID=1, uFlags=7, uCallbackMessage=_WM_ICON)
        last_click = 0.0

        def update(operation):
            icon.szTip = self._title + " · " + ("모의투자 켜짐" if self._paper else "거래 꺼짐")
            return notify(operation, C.byref(icon))

        @wnd_proc
        def handle(hwnd, msg, wp, lp):
            nonlocal last_click
            if msg == _WM_COMMAND:
                action = _ACTIONS.get(wp & 0xffff)
                if action and not self._closing.is_set():
                    self._on_action(action)
            elif msg == _WM_ICON:
                event = lp & 0xffff
                if event in (0x205, 0x7b):  # WM_RBUTTONUP, WM_CONTEXTMENU
                    popup(hwnd)
                elif event in (0x202, 0x203, 0x400, 0x401):  # Left click or keyboard selection
                    now = time.monotonic()
                    if now - last_click > 0.5:
                        self._post(hwnd, _WM_COMMAND, CMD_OPEN, 0)
                    last_click = now
            elif msg == taskbar_created and icon.hWnd:
                update(_ADD)
            elif msg == _WM_STATUS:
                if not update(_MODIFY):
                    update(_ADD)
            elif msg == _WM_CLOSE:
                destroy(hwnd)
            elif msg == _WM_DESTROY:
                self.hwnd = 0
                update(_DELETE)
                quit_loop(0)
            else:
                return default(hwnd, msg, wp, lp)
            return 0

        klass = WindowClass(proc=handle, instance=instance, name=CLASS_NAME)
        if not instance or not taskbar_created or not register(C.byref(klass)):
            raise C.WinError(C.get_last_error())
        try:
            # Use a hidden top-level window so Explorer broadcasts reach it.
            icon.hIcon = load_image(None, self._icon_path, 1, 0, 0, 0x50)  # ICON, FILE | DEFAULTSIZE
            if not icon.hIcon:
                raise C.WinError(C.get_last_error())
            hwnd = create(0, CLASS_NAME, self._title, 0, 0, 0, 0, 0, None, None, instance, None)
            if not hwnd:
                raise C.WinError(C.get_last_error())
            self.hwnd = icon.hWnd = hwnd
            if not update(_ADD):
                raise OSError("Windows가 알림 아이콘을 등록하지 못했습니다.")
            self._ready.set()
            message = W.MSG()
            while not self._closing.is_set():
                result = read(C.byref(message), None, 0, 0)
                if result == -1:
                    raise C.WinError(C.get_last_error())
                if not result:
                    break
                dispatch(C.byref(message))
        finally:
            if self.hwnd:
                destroy(self.hwnd)
            if icon.hIcon:
                free_icon(icon.hIcon)
            unregister(CLASS_NAME, instance)
