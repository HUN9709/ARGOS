"""Local Windows UI and Credential Manager for a user-selected Kiwoom mock key pair.

No HTTP parameter can select a file, credential name, account number or endpoint.
"""
import ctypes as ct
from ctypes import wintypes as wt
from pathlib import Path
import re
import struct
import sys
import threading
import time


class KeyErrorLocal(Exception):
    """A fixed display message. Never wrap file paths or provider payloads."""


_CANCEL = "등록을 취소했습니다."
_INVALID = "같은 모의 계좌의 원본 appkey.txt와 secretkey.txt 또는 appsecret.txt 파일을 선택하세요."
_VAULT = "Windows 자격 증명 관리자를 확인하세요."
_GENERIC, _LOCAL_MACHINE, _NOT_FOUND = 1, 2, 1168


class _Credential(ct.Structure):
    _fields_ = [
        ("Flags", wt.DWORD), ("Type", wt.DWORD), ("TargetName", wt.LPWSTR),
        ("Comment", wt.LPWSTR), ("LastWritten", wt.FILETIME),
        ("CredentialBlobSize", wt.DWORD), ("CredentialBlob", ct.c_void_p),
        ("Persist", wt.DWORD), ("AttributeCount", wt.DWORD), ("Attributes", ct.c_void_p),
        ("TargetAlias", wt.LPWSTR), ("UserName", wt.LPWSTR),
    ]


class _Dialog(ct.Structure):
    _fields_ = [
        ("lStructSize", wt.DWORD), ("hwndOwner", wt.HWND), ("hInstance", wt.HINSTANCE),
        ("lpstrFilter", wt.LPCWSTR), ("lpstrCustomFilter", wt.LPWSTR),
        ("nMaxCustFilter", wt.DWORD), ("nFilterIndex", wt.DWORD),
        ("lpstrFile", wt.LPWSTR), ("nMaxFile", wt.DWORD),
        ("lpstrFileTitle", wt.LPWSTR), ("nMaxFileTitle", wt.DWORD),
        ("lpstrInitialDir", wt.LPCWSTR), ("lpstrTitle", wt.LPCWSTR),
        ("Flags", wt.DWORD), ("nFileOffset", wt.WORD), ("nFileExtension", wt.WORD),
        ("lpstrDefExt", wt.LPCWSTR), ("lCustData", wt.LPARAM), ("lpfnHook", ct.c_void_p),
        ("lpTemplateName", wt.LPCWSTR), ("pvReserved", ct.c_void_p),
        ("dwReserved", wt.DWORD), ("FlagsEx", wt.DWORD),
    ]


def _select(kind):
    text = ct.create_unicode_buffer(32768)
    dialog = _Dialog(lStructSize=ct.sizeof(_Dialog), lpstrTitle=f"ARGOS · 키움 모의투자 {kind} 파일 선택",
                     lpstrFilter="키움 발급 파일 (*.txt)\0*.txt\0\0",
                     lpstrFile=ct.cast(text, wt.LPWSTR), nMaxFile=len(text),
                     # Explorer, existing file/path, no current directory change or recent file list.
                     Flags=0x80000 | 0x1000 | 0x800 | 0x8 | 0x02000000)
    choose = ct.WinDLL("comdlg32").GetOpenFileNameW
    choose.argtypes, choose.restype = [ct.POINTER(_Dialog)], wt.BOOL
    if not choose(ct.byref(dialog)):
        raise KeyErrorLocal(_CANCEL)
    return Path(text.value)


def _validate(key, secret):
    if (key == secret or not all(isinstance(s, str) and re.fullmatch(r"[!-~]{8,1024}", s)
                                 for s in (key, secret))):
        raise KeyErrorLocal(_INVALID)
    return key, secret


def _paste_template(account, *, service=None, us=None):
    """Standard Win32 dialog template in dialog units, scaled with the system font."""
    static, edit, button = 0x82, 0x81, 0x80
    tab, password, edge = 0x10000, 0x20 | 0x80, 0x200
    controls = [
        # class, ID, style, extended style, x, y, width, height, caption
        (static, 104, 0, 0, 12, 10, 296, 13, f"키움 모의투자 전용   ·   ARGOS 계좌 별칭   {account}"),
        (static, 105, 0, 0, 12, 27, 296, 25,
         "‘모의투자 APP KEY 관리’에서 두 값을 각각 복사해 Ctrl+V로 붙여넣으세요.\r\n‘계좌 APP KEY 관리’에서 받은 실전용 키는 사용하지 마세요."),
        (static, 106, 0, 0, 12, 59, 296, 11, "App Key"),
        (edit, 101, tab | password, edge, 12, 72, 296, 17, ""),
        (static, 107, 0, 0, 12, 97, 296, 11, "App Secret"),
        (edit, 102, tab | password, edge, 12, 110, 296, 17, ""),
        (static, 103, 0, 0, 12, 136, 296, 24, "저장하면 Windows 자격 증명 관리자에 등록됩니다. 인증은 시세 조회 시 진행합니다."),
        (button, 1, tab | 1, 0, 185, 165, 58, 18, "저장"),
        (button, 2, tab, 0, 250, 165, 58, 18, "취소"),
    ]

    caption = "ARGOS · 키움 모의투자 키 등록"
    if us:
        alpaca = us == "alpaca"
        name = "Alpaca Paper" if alpaca else "키움 미국주식 모의투자"
        caption = "ARGOS · " + name + " 키 등록"
        controls = [
            (static, 104, 0, 0, 12, 7, 296, 12, name + " 전용   ·   " + account),
            (static, 105, 0, 0, 12, 21, 296, 22,
             ("Paper 계좌의 두 값만 입력하세요. Live 키는 금지됩니다." if alpaca else
              "해외주식 모의 계좌의 두 값만 복사해 넣으세요. 국내·실전 키는 사용하지 마세요.")),
            (static, 106, 0, 0, 12, 45, 296, 11, "Key ID" if alpaca else "App Key"),
            (edit, 101, tab | password, edge, 12, 57, 296, 16, ""),
            (static, 107, 0, 0, 12, 77, 296, 11, "Secret Key" if alpaca else "App Secret"),
            (edit, 102, tab | password, edge, 12, 89, 296, 16, ""),
            (static, 108, 0, 0, 12, 114, 186, 13, "미국 모의 계좌번호 끝 4자리"),
            (edit, 109, tab | password, edge, 204, 111, 104, 16, ""),
            (static, 103, 0, 0, 12, 135, 296, 26,
             "이 PC의 Windows 자격 증명 관리자에 저장합니다. 키 등록만으로 주문이나 조회를 시작하지 않습니다."),
            *controls[-2:],
        ]
    elif service:
        caption = f"ARGOS · {service} API 키 등록"
        controls = [
            (static, 104, 0, 0, 12, 10, 296, 13, ("호가" if service == "TypeSafe Jev" else "기업 뉴스") + f" 연구 전용   ·   프로필   {account}"),
            (static, 105, 0, 0, 12, 27, 296, 25,
             f"{service} 콘솔에서 발급한 API 키 하나를 붙여넣으세요.\r\n증권사 키, 계좌 정보, 로그인 비밀번호는 입력하지 마세요."),
            (static, 106, 0, 0, 12, 59, 296, 11, service + " API Key"),
            (edit, 101, tab | password, edge, 12, 72, 296, 17, ""),
            (static, 103, 0, 0, 12, 104, 296, 45,
             "Windows 자격 증명 관리자에 저장합니다. 등록 시에는 외부 요청이 없습니다. 분석 실행 시 비용이 발생할 수 있습니다."),
            *controls[-2:],
        ]

    def wide(s):
        return (s + "\0").encode("utf-16-le")

    # WS_POPUP | WS_CAPTION | WS_SYSMENU | DS_CENTER | DS_MODALFRAME | DS_SETFONT
    # WS_EX_APPWINDOW gives this unowned dialog a taskbar entry of its own.
    data = bytearray(struct.pack("<IIHhhhhHH", 0x80C808C0, 0x40000, len(controls), 0, 0, 320, 194, 0, 0))
    data += wide(caption) + struct.pack("<H", 10) + wide("맑은 고딕")
    for kind, cid, style, ex, x, y, width, height, label in controls:
        data += bytes(-len(data) % 4)  # Each DLGITEMTEMPLATE starts on a DWORD boundary.
        data += struct.pack("<IIhhhhHHH", 0x50000000 | style, ex, x, y, width, height, cid, 0xffff, kind)
        data += wide(label) + b"\0\0"
    return ct.create_string_buffer(bytes(data))


class _MonitorInfo(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("bounds", wt.RECT), ("work", wt.RECT), ("flags", wt.DWORD)]


def _present_dialog(user, hwnd):
    """Present this dialog on the pointer's monitor, including after a minimize or display change."""
    user.IsIconic.argtypes = [wt.HWND]
    user.ShowWindow.argtypes = [wt.HWND, ct.c_int]
    user.GetWindowRect.argtypes = [wt.HWND, ct.POINTER(wt.RECT)]
    user.GetCursorPos.argtypes = [ct.POINTER(wt.POINT)]
    user.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
    user.MonitorFromPoint.restype = wt.HANDLE
    user.GetMonitorInfoW.argtypes = [wt.HANDLE, ct.POINTER(_MonitorInfo)]
    user.SetForegroundWindow.argtypes = [wt.HWND]
    if user.IsIconic(hwnd):
        user.ShowWindow(hwnd, 9)  # SW_RESTORE
    cursor, rect = wt.POINT(), wt.RECT()
    info = _MonitorInfo(size=ct.sizeof(_MonitorInfo))
    x, y, flags = 0, 0, 0x0043  # SWP_SHOWWINDOW | SWP_NOMOVE | SWP_NOSIZE
    if (user.GetCursorPos(ct.byref(cursor)) and user.GetWindowRect(hwnd, ct.byref(rect))
            and user.GetMonitorInfoW(user.MonitorFromPoint(cursor, 2), ct.byref(info))):
        work = info.work
        x = work.left + max(0, (work.right - work.left - (rect.right - rect.left)) // 2)
        y = work.top + max(0, (work.bottom - work.top - (rect.bottom - rect.top)) // 2)
        flags &= ~0x0002
    # A request comes from the browser, so Windows can deny foreground activation.
    # Show above it briefly even then. Never keep it pinned while the user copies keys.
    user.SetWindowPos(hwnd, -1, x, y, 0, 0, flags)  # HWND_TOPMOST
    user.SetForegroundWindow(hwnd)


def _paste_dialog(stop, account, show, *, service=None, validate=_validate, us=None):
    """Only the local application sees the values. Windows handles Ctrl+V in the focused edit."""
    user = ct.WinDLL("user32", use_last_error=True)
    module = ct.WinDLL("kernel32").GetModuleHandleW
    module.argtypes, module.restype = [wt.LPCWSTR], wt.HMODULE
    callback = ct.WINFUNCTYPE(ct.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    user.DialogBoxIndirectParamW.argtypes = [wt.HINSTANCE, ct.c_void_p, wt.HWND, callback, wt.LPARAM]
    user.DialogBoxIndirectParamW.restype = ct.c_ssize_t
    user.EndDialog.argtypes = [wt.HWND, ct.c_ssize_t]
    user.SetTimer.argtypes = [wt.HWND, ct.c_size_t, wt.UINT, ct.c_void_p]
    user.SetTimer.restype = ct.c_size_t
    user.SendDlgItemMessageW.argtypes = [wt.HWND, ct.c_int, wt.UINT, wt.WPARAM, wt.LPARAM]
    user.SendDlgItemMessageW.restype = ct.c_ssize_t
    user.GetDlgItemTextW.argtypes = [wt.HWND, ct.c_int, wt.LPWSTR, ct.c_int]
    user.SetDlgItemTextW.argtypes = [wt.HWND, ct.c_int, wt.LPCWSTR]
    user.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.UINT]
    result = []
    fields = (101, 102, 109) if us else ((101,) if service else (101, 102))
    raised_until = 0.0

    def finish(hwnd, code):
        for field in fields:
            user.SetDlgItemTextW(hwnd, field, "")
        user.EndDialog(hwnd, code)
        return 1

    @callback
    def dialog(hwnd, msg, wp, lp):
        nonlocal raised_until
        try:
            if msg == 0x110:  # WM_INITDIALOG
                if not user.SetTimer(hwnd, 1, 100, None):
                    return finish(hwnd, -1)
                show.set()  # Present after the dialog manager has finished positioning the window.
                for field in fields:
                    # Keep overlong inputs invalid instead of truncating to the maximum valid size.
                    user.SendDlgItemMessageW(hwnd, field, 0xC5, 2048, 0)
                return 1
            command = wp & 0xffff if msg == 0x111 else 0  # WM_COMMAND
            if msg == 0x10 or command == 2 or (msg == 0x113 and stop.is_set()):
                return finish(hwnd, 2)
            timer = msg == 0x113 and wp == 1  # WM_TIMER
            if timer and show.is_set():
                show.clear()
                _present_dialog(user, hwnd)
                raised_until = time.monotonic() + .8
                return 1
            deactivated = msg == 0x06 and (wp & 0xffff) == 0  # WM_ACTIVATE / WA_INACTIVE
            if raised_until and (deactivated or (timer and time.monotonic() >= raised_until)):
                raised_until = 0.0
                user.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x13)  # HWND_NOTOPMOST, no activation
            if command == 1:
                buffers = [ct.create_unicode_buffer(2049) for _ in fields]
                try:
                    for field, buf in zip(fields, buffers):
                        user.GetDlgItemTextW(hwnd, field, buf, len(buf))
                    result.append(validate(*(buf.value.strip() for buf in buffers)))
                except KeyErrorLocal:
                    if us:
                        user.SetDlgItemTextW(hwnd, 103, "모의 키 두 값과 계좌 끝 4자리를 확인해 주세요.")
                        return 1
                    user.SetDlgItemTextW(hwnd, 103, f"{service} 전용 API 키 형식을 확인하세요." if service else
                                          "App Key와 App Secret을 확인하세요. 서로 다른 두 값을 각각 입력해 주세요.")
                    return 1
                finally:
                    for buf in buffers:
                        ct.memset(buf, 0, ct.sizeof(buf))
                return finish(hwnd, 1)
            return 0
        except Exception:
            # Do not let ctypes print exceptions from a native callback.
            return finish(hwnd, -1)

    template = _paste_template(account, us=us) if us else _paste_template(account, service=service)
    code = user.DialogBoxIndirectParamW(module(None), template, None, dialog, 0)
    if code == -1:
        raise KeyErrorLocal("Windows 키 등록 창을 열 수 없습니다.")
    if code != 1 or not result:
        raise KeyErrorLocal(_CANCEL)
    return result[0]


def read_pair(key_path, secret_path):
    """Check filename roles and pairing locally. Names cannot prove the server environment."""
    values, stems = [], []
    try:
        for path, role in ((key_path, "appkey"), (secret_path, "(?:appsecret|secretkey)")):
            match = re.fullmatch(r"([0-9-]{5,24})_" + role + r"(?: ?\(\d+\))?\.txt", path.name, re.I)
            if (not match or not path.is_absolute() or str(path).startswith("\\\\")
                    or path.is_symlink() or not path.is_file()):
                raise KeyErrorLocal(_INVALID)
            stems.append(match[1])
            with path.open("rb") as file:
                raw = file.read(2049)
            if len(raw) > 2048:
                raise KeyErrorLocal(_INVALID)
            values.append(raw.decode("utf-8-sig").strip())
        if stems[0] != stems[1]:
            raise KeyErrorLocal(_INVALID)
        return _validate(*values)
    except (OSError, UnicodeError):
        raise KeyErrorLocal(_INVALID) from None


class CredentialStore:
    def __init__(self, binding, temporary):
        self.enabled = sys.platform == "win32" and not temporary
        self.target = "ARGOS/KiwoomMock/" + binding
        self._show = threading.Event()

    def _api(self):
        if not self.enabled:
            raise KeyErrorLocal("Windows의 디스크 프로필에서만 키를 등록할 수 있습니다.")
        api = ct.WinDLL("advapi32", use_last_error=True)
        api.CredWriteW.argtypes = [ct.POINTER(_Credential), wt.DWORD]
        api.CredReadW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.POINTER(ct.POINTER(_Credential))]
        api.CredDeleteW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD]
        api.CredFree.argtypes = [ct.c_void_p]
        api.CredFree.restype = None
        return api

    def _read(self, *, check=False, stamp=False):
        api = self._api()
        ptr = ct.POINTER(_Credential)()
        if not api.CredReadW(self.target, _GENERIC, 0, ct.byref(ptr)):
            if ct.get_last_error() == _NOT_FOUND:
                if check:
                    return False
                raise KeyErrorLocal("키움 모의투자 키를 먼저 등록하세요.")
            raise KeyErrorLocal(_VAULT)
        try:
            if stamp:
                written = ptr.contents.LastWritten
                return (written.dwHighDateTime, written.dwLowDateTime)
            if check:
                return True
            buf = ptr.contents
            key, secret = ct.string_at(buf.CredentialBlob, buf.CredentialBlobSize).decode("ascii").split("\0")
            return _validate(key, secret)
        except ValueError:
            raise KeyErrorLocal(_VAULT) from None
        finally:
            api.CredFree(ptr)

    def exists(self):
        return self.enabled and self._read(check=True)

    def read(self):
        return self._read()

    def write(self, key, secret):
        api = self._api()
        raw = "\0".join(_validate(key, secret)).encode("ascii")
        data = ct.create_string_buffer(raw)
        record = _Credential(Type=_GENERIC, TargetName=self.target, UserName="ARGOS mock",
                             CredentialBlobSize=len(raw), CredentialBlob=ct.addressof(data),
                             Persist=_LOCAL_MACHINE)
        try:
            if not api.CredWriteW(ct.byref(record), 0):
                raise KeyErrorLocal(_VAULT)
        finally:
            ct.memset(data, 0, len(data))

    def register(self, stop):
        self._api()
        key = _select("App Key")
        if stop.is_set():
            raise KeyErrorLocal(_CANCEL)
        pair = read_pair(key, _select("App Secret"))
        if stop.is_set():
            raise KeyErrorLocal(_CANCEL)
        self.write(*pair)

    def paste(self, stop, account):
        self._api()
        if stop.is_set():
            raise KeyErrorLocal(_CANCEL)
        pair = _paste_dialog(stop, account, self._show)
        if stop.is_set():
            raise KeyErrorLocal(_CANCEL)
        self.write(*pair)

    def show_paste(self):
        """Ask the dialog's own thread to restore it. No credentials or HWND cross the HTTP boundary."""
        self._show.set()

    def delete(self):
        api = self._api()
        if not api.CredDeleteW(self.target, _GENERIC, 0) and ct.get_last_error() != _NOT_FOUND:
            raise KeyErrorLocal(_VAULT)
