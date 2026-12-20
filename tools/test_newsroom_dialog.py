"""Windows smoke test. Touch only our own two dialogs. No clipboard, vault or network."""
import ctypes as ct
import secrets
import sys

from verify_phase52_paste import (windows_api, wait_dialog, KEY, SECRET, WM_SETTEXT, ES_PASSWORD,
                                  GWL_STYLE, BM_CLICK, IDOK)
from app.argos_newsroom import ModelKey, Newsroom, PAID
from app.argos_scope import open_scope


class DisposableKey(ModelKey):
    def _api(self):
        raise AssertionError("Credential Manager is not used in this test")

    def exists(self):
        return self.written

    def paste(self, stop, account):
        # Use the real dialog path with all vault access replaced.
        from app.argos_keys import _paste_dialog
        value = _paste_dialog(stop, account, self._show, service=PAID[self.provider], validate=self.validate)
        if value != self.synthetic:
            raise AssertionError("unexpected dialog input")
        self.written = True


def verify():
    scope = open_scope(":memory:")
    stores = {p: DisposableKey(scope, secrets.token_hex(8), p) for p in PAID}
    for key in stores.values():
        key.enabled, key.written = True, False
        prefix = "sk-ant-" if key.provider == "anthropic" else "sk-"
        key.synthetic = prefix + secrets.token_hex(18)
    room = Newsroom(scope, "test", vaults=stores)
    user = windows_api()
    try:
        for provider, store in stores.items():
            def run(action):
                return room.command(dict(provider=provider, action=action, revision=room.revision))

            for cancel in (True, False):
                assert run("paste")["busy"]
                hwnd = wait_dialog(user, room.thread)
                field = user.GetDlgItem(hwnd, KEY)
                assert field and user.GetWindowLongW(field, GWL_STYLE) & ES_PASSWORD
                assert not user.GetDlgItem(hwnd, SECRET)
                if cancel:
                    run("show_paste")
                    run("cancel_paste")
                else:
                    response = ct.c_size_t()
                    args = (2, 2000, ct.byref(response))
                    data = ct.create_unicode_buffer(store.synthetic)
                    assert user.SendMessageTimeoutW(field, WM_SETTEXT, 0, data, *args) and response.value
                    assert user.SendMessageTimeoutW(user.GetDlgItem(hwnd, IDOK), BM_CLICK, 0, None, *args)
                room.thread.join(3)
                state = room.state()
                assert not state["busy"] and not state["error"]
                assert store.written == (not cancel) and store.synthetic not in str(state)
            print(provider, "masked single field, cancel, synthetic entry: OK")
    finally:
        room.close()


if __name__ == "__main__":
    if sys.platform != "win32" or not __debug__:
        raise SystemExit("Run with regular CPython on Windows")
    verify()
