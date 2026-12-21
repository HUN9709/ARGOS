"""Explicit, single-flight balance reads. No automatic sign-in from a GET, poll or restart."""
from threading import Thread, Lock
from time import monotonic

from app.argos_mock54 import Book, credential_tag, empty, public, stamp
from app.argos_modules import load


class Balance:
    def __init__(self, scope, ledger_id, feed):
        self.scope, self.ledger_id, self.feed = scope, ledger_id, feed
        self.lock = Lock()
        self.thread = None
        self.ready = 0
        self.generation = 0
        self.reset()

    def reset(self):
        with self.lock:
            self.generation += 1
            self.values = self.account = None
            self.error = False

    def state(self):
        with self.lock:
            generation = self.generation
            values, account, error = self.values, self.account, self.error
            active = bool(self.thread and self.thread.is_alive())
        view = empty()
        try:
            if self.scope.db != ":memory:" and (self.scope.owner, self.scope.account) == ("local", "default"):
                record = Book(self.scope, self.ledger_id).read()
                prior = ((record or {}).get("before") or {}).get("account")
                tag = (record or {}).get("credential_tag")
                if values and not error:
                    if prior and prior == account:
                        view = public(record)
                    view.update(values, account_state="switched" if prior and prior != account else "verified")
                elif record:
                    if (not error and tag and self.feed.active not in ("paste", "register", "delete")
                            and self.feed.vault.exists() and credential_tag(self.feed.vault.read()) == tag):
                        view = public(record)
                    else:
                        view.update(account_state="unverified")
        except Exception:
            error = True
            view = dict(empty(), account_state="unverified", status="blocked")
        with self.lock:
            if generation != self.generation or self.feed.active in ("paste", "register", "delete"):
                view = dict(empty(), account_state="unverified")
        view.update(balance_busy=active, balance_error=error)
        return view

    def refresh(self):
        with self.feed.lock:
            if (self.scope.db == ":memory:" or (self.scope.owner, self.scope.account) != ("local", "default")
                    or self.feed.closed or self.feed.active != "idle" or self.feed.backfill
                    or monotonic() < self.ready):
                raise ValueError
            self.feed.backfill = True
            self.ready = monotonic() + 3
            self.thread = Thread(target=self._read, args=(self.generation,), name="mock54-balance", daemon=True)
            try:
                self.thread.start()
            except Exception:
                self.feed.backfill = False
                self.thread = None
                raise

    def _read(self, generation):
        try:
            with self.feed.lock:
                if self.feed.client is None:
                    self.feed.client = self.feed.factory(*self.feed.vault.read())
                client = self.feed.client
            wire = load("trading.kiwoom_mock54").KiwoomMock54.from_client(client)
            data = wire.balances()
            amounts = {k: data[k] for k in ("deposit", "cash", "available", "held", "sellable")}
            with self.lock:
                if generation == self.generation:
                    self.values = dict(amounts, balance_at=stamp())
                    self.account = data["account"]
                    self.error = False
        except Exception:
            with self.lock:
                if generation == self.generation:
                    self.values = self.account = None
                    self.error = True
        finally:
            with self.feed.lock:
                self.feed.backfill = False

    def close(self):
        if self.thread and self.thread.is_alive():
            self.thread.join(2)
