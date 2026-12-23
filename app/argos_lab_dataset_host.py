"""ARGOS Lab's one-shot host for historical paper quotes on Windows.

Only the controller imports this adapter, after a reviewed plan is confirmed.
The default profile is resolved here. No browser input selects a local path,
account, credential target, endpoint or Python module.
"""
from contextlib import closing, contextmanager, ExitStack
import ctypes as ct
from ctypes import wintypes as wt
import os
from pathlib import Path
import re
import sqlite3
from threading import Event, RLock

from app import argos_lab_quotes as quotes
from app.argos_keys import CredentialStore, KeyErrorLocal
from app.argos_scope import open_scope, policy
from app.argos_us_keys import USKeys


class HostError(ValueError):
    """A stable category only. Never expose exceptions from the vault or ledger."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


@contextmanager
def _exclusive(provider):
    """One Lab collector per provider across portable copies in this Windows session."""
    if os.name != "nt":
        raise HostError("unavailable")
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ct.c_void_p, wt.BOOL, wt.LPCWSTR)
    kernel.CreateMutexW.restype = wt.HANDLE
    kernel.CloseHandle.argtypes = (wt.HANDLE,)
    kernel.CloseHandle.restype = wt.BOOL
    ct.set_last_error(0)
    handle = kernel.CreateMutexW(None, False, "Local\\ArgosLab.Quotes.v1." + provider)
    if not handle:
        raise HostError("unavailable")
    try:
        if ct.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            raise HostError("busy")
        yield
    finally:
        kernel.CloseHandle(handle)


def _vault(provider):
    # Match argos_app.default_database(), Feed and USDesk without starting
    # the trading app or opening its portfolio, archive or order services.
    local = os.environ.get("LOCALAPPDATA")
    if not local or not Path(local).is_absolute():
        raise HostError("profile")
    path = Path(local) / "ARGOS" / "paper.sqlite3"
    if path.is_symlink() or not path.is_file():
        raise HostError("profile")
    scope = open_scope(path, readonly=True)
    if provider != "kiwoom_kr":
        return USKeys(scope.db, "kiwoom" if provider == "kiwoom_us" else "alpaca")
    # The domestic vault target depends on the local paper ledger's UUID.
    # Do not read balances, positions, orders or any broker account number.
    with closing(sqlite3.connect(scope.db.as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
        row = db.execute("SELECT account_id FROM account WHERE id=1").fetchone()
    if not row or not isinstance(row[0], str) or not re.fullmatch("[0-9a-f]{32}", row[0]):
        raise HostError("profile")
    binding = policy.fingerprint("feed.v1", scope.context("feed").namespace("history"), row[0])
    return CredentialStore(binding, temporary=False)


class _Owner:
    """Minimal owner protocol used by quotes.approved, with no trading operations."""

    def __init__(self, provider, stop):
        self.lock, self.stop = RLock(), stop
        self.active, self.closed = "idle", False
        self.vault = _vault(provider)
        self.enabled = self.vault.enabled
        if provider == "kiwoom_kr":
            self.backfill = False
            self.factory = quotes.kr.kiwoom.KiwoomMock
            self.client = None
        else:
            self.context_busy = False
            self.adapters = ({"kiwoom": quotes.ku.KiwoomUS} if provider == "kiwoom_us"
                             else {"alpaca": quotes.ap.AlpacaUS})

    def _guard(self):
        return not self.closed and not self.stop.is_set()

    def _client(self, vendor, *, guard):
        if not guard() or vendor not in self.adapters:
            raise HostError("guard")
        key, secret, _ = self.vault.read()
        return self.adapters[vendor](key, secret, guard=guard)

    def close(self):
        self.closed = True
        self.client = self.vault = None


@contextmanager
def open_bridge(plan, *, fingerprint, cancel):
    """Enter only on explicit confirmation of this exact, freshly reviewed plan."""
    with ExitStack() as stack:
        try:
            if not isinstance(cancel, Event) or cancel.is_set():
                raise HostError("guard")
            scope = quotes._reviewed_scope(plan, True, fingerprint)
            provider = scope["provider"]
            stack.enter_context(_exclusive(provider))
            owner = stack.enter_context(closing(_Owner(provider, cancel)))
            bridge = stack.enter_context(quotes.approved(
                dict(scope, fingerprint=fingerprint), confirmed=True, fingerprint=fingerprint,
                feed=owner if provider == "kiwoom_kr" else None,
                us=owner if provider != "kiwoom_kr" else None, cancel=cancel))
        except HostError:
            raise
        except (KeyErrorLocal, quotes.kr.KiwoomError, quotes.ku.ProviderError, quotes.ap.ProviderError):
            raise HostError("auth") from None
        except (sqlite3.Error, OSError):
            raise HostError("profile") from None
        except (TypeError, ValueError, KeyError):
            raise HostError("guard") from None
        yield bridge
