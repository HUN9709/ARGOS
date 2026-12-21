"""Two explicitly selected, independent Windows paper credential targets. No file import."""
import os
import re

from app import argos_keys as keys
from app.argos_scope import policy


class USKeys(keys.CredentialStore):
    def __init__(self, db, provider):
        if provider not in ("kiwoom", "alpaca"):
            raise ValueError()
        self.provider = provider
        binding = policy.fingerprint("paper.us.v1", provider, os.path.normcase(str(db)))
        super().__init__(binding, str(db) == ":memory:")
        self.target = "ARGOS/PaperUS/" + provider + "/" + binding

    def validate(self, key, secret, suffix):
        keys._validate(key, secret)
        if self.provider == "alpaca":
            valid = (re.fullmatch(r"PK[A-Z0-9]{16,30}", key)
                     and re.fullmatch(r"[A-Za-z0-9]{32,64}", secret)
                     and re.fullmatch(r"[A-Za-z0-9]{4}", suffix))
        else:
            valid = (re.fullmatch(r"[A-Za-z0-9_+=/-]{32,128}", key)
                     and re.fullmatch(r"[A-Za-z0-9_+=/-]{32,128}", secret)
                     and re.fullmatch(r"[0-9]{4}", suffix))
        if not valid:
            raise keys.KeyErrorLocal("미국 모의투자 등록 값을 확인하세요.")
        return key, secret, suffix.upper()

    def version(self):
        # Compare vault metadata, never the keys themselves, when refreshing the screen.
        return self.enabled and self._read(check=True,stamp=True)

    def read(self):
        packed, secret = super().read()
        return self.validate(packed[4:], secret, packed[:4])

    def write(self, key, secret, suffix):
        key, secret, suffix = self.validate(key, secret, suffix)
        super().write(suffix + key, secret)

    def register(self, stop):
        raise keys.KeyErrorLocal("미국 모의 키는 Windows 입력창에서만 등록합니다.")

    def paste(self, stop, account):
        self._api()
        if stop.is_set():
            raise keys.KeyErrorLocal(keys._CANCEL)
        values = keys._paste_dialog(stop, account, self._show, us=self.provider, validate=self.validate)
        if stop.is_set():
            raise keys.KeyErrorLocal(keys._CANCEL)
        self.write(*values)
