"""Durable paper confirmations, replay and local configuration for one account."""
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

from app.argos_modules import load

Portfolio = load("trading.portfolio").Portfolio

# Only recorded domain events can be replayed, and only in a scratch ledger.
METHODS = {"trade", "reserve", "fill", "request_cancel", "cancel", "confirm",
           "advance_day", "move_cash"}


def _encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, sort_keys=True)


class PaperJournal:
    """A failed transaction cannot leave an accepted command without its ledger entry."""

    def __init__(self, ledger, prices):
        self.ledger = ledger
        self.db = ledger.db
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='paper_config'").fetchone():
                # Preserve all pre-upgrade history as the replay starting point, not just
                # the latest fifty receipts shown by the UI. Never rebase on mismatch.
                if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='paper_activity'").fetchone():
                    raise sqlite3.DatabaseError("모의 주문 기록의 시작 잔고가 누락됐습니다.")
                baseline = self.db.serialize()
                self.db.execute("""CREATE TABLE paper_config(
                    id INTEGER PRIMARY KEY CHECK(id=1), baseline BLOB NOT NULL,
                    prices TEXT NOT NULL, costs INTEGER NOT NULL DEFAULT 0,
                    recipe INTEGER NOT NULL DEFAULT 1, reason TEXT NOT NULL DEFAULT '')""")
                self.db.execute("""CREATE TABLE paper_activity(
                    id INTEGER PRIMARY KEY, timestamp TEXT NOT NULL, kind TEXT NOT NULL,
                    message TEXT NOT NULL, version INTEGER UNIQUE, command TEXT, approval TEXT)""")
                self.db.execute("INSERT INTO paper_config(id,baseline,prices) VALUES(1,?,?)",
                                (baseline, _encode(prices)))
        self.read_config()

    def read_config(self):
        row = self.db.execute("SELECT prices,costs,recipe,reason FROM paper_config WHERE id=1").fetchone()
        if row is None:
            raise sqlite3.DatabaseError("모의 계좌 설정이 누락됐습니다.")
        try:
            self.prices = json.loads(row["prices"])
        except (ValueError, TypeError) as exc:
            raise sqlite3.DatabaseError("저장된 모의 시세를 읽을 수 없습니다.") from exc
        self.costs = bool(row["costs"])
        self.recipe = row["recipe"]
        self.reason = row["reason"]

    def configure(self, prices, costs, message):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            changed = self.db.execute(
                "UPDATE paper_config SET prices=?,costs=?,recipe=recipe+1 WHERE id=1 AND recipe=?",
                (_encode(prices), int(costs), self.recipe))
            if not changed.rowcount:
                raise ValueError("다른 창에서 모의 설정을 변경했습니다.")
            self.log("설정", message)
        self.read_config()

    def log(self, kind, message, *, version=None, command=None, approval=None):
        self.db.execute("""INSERT INTO paper_activity(timestamp,kind,message,version,command,approval)
                           VALUES(?,?,?,?,?,?)""",
                        (datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                         kind, message, version, _encode(command) if command else None,
                         _encode(approval) if approval else None))

    def recent(self):
        return [dict(row) for row in self.db.execute(
            "SELECT timestamp,kind,message FROM paper_activity ORDER BY id DESC LIMIT 30")]

    def mark(self, reason):
        if self.reason == reason:
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("UPDATE paper_config SET reason=? WHERE id=1", (reason,))
            self.log("잠금" if reason else "대조", reason or "원장 대조 완료 · 거래 꺼짐")
        self.reason = reason

    def execute(self, method, payload, *, version, message, approval=None, allowed=None):
        """Persist the broker event and approval inside the account write transaction."""
        if method not in METHODS:
            raise ValueError("지원하지 않는 모의 원장 명령입니다.")
        params = dict(payload, expected_version=version)
        if method in ("trade", "reserve"):
            params["allowed"] = allowed

        def commit(state):
            row = self.db.execute("SELECT recipe,reason FROM paper_config WHERE id=1").fetchone()
            if row["recipe"] != self.recipe or (row["reason"] and method != "confirm"):
                raise ValueError("모의 계좌 설정 또는 잠금 상태가 변경됐습니다.")
            if approval and (approval["account_id"] != state["account_id"]
                             or approval["day"] != state["day"]
                             or approval["version"] + 1 != state["version"]):
                raise ValueError("승인 후 계좌, 거래일 또는 원장 버전이 변경됐습니다.")
            if allowed is not None and allowed() is not True:
                raise ValueError("주문 허가가 만료되거나 변경됐습니다.")
            self.log("원장", message, version=state["version"],
                     command={"method": method, "payload": payload}, approval=approval)

        self.ledger.before_commit = commit
        try:
            return getattr(self.ledger, method)(**params)
        finally:
            self.ledger.before_commit = None

    def verify(self):
        """Rebuild the local counterparty from the opening account and every receipt.

        This has no submit path to a live or a paper broker. An injected missing reply
        means the simulator accepted an open order but the app missed its ACK.
        """
        with self.db, closing(Portfolio(":memory:")) as replay:
            self.db.execute("BEGIN")
            baseline = self.db.execute("SELECT baseline FROM paper_config WHERE id=1").fetchone()
            if baseline is None:
                raise ValueError("시작 잔고 누락")
            replay.db.deserialize(baseline[0])
            opening = replay.snapshot()
            account = self.db.execute("SELECT account_id,version FROM account WHERE id=1").fetchone()
            if account["account_id"] != opening["account_id"]:
                raise ValueError("계좌 식별자 불일치")
            seq = broker_version = opening["version"]
            unresolved = set()
            rows = self.db.execute(
                "SELECT version,command,approval FROM paper_activity WHERE version IS NOT NULL ORDER BY id")
            for row in rows:
                seq += 1
                if row["version"] != seq:
                    raise ValueError("주문·체결 기록 순번 불일치")
                event = json.loads(row["command"])
                method, params = event["method"], event["payload"]
                if method not in METHODS:
                    raise ValueError("기록 형식 오류")
                if method in ("trade", "reserve", "fill", "request_cancel", "cancel"):
                    checked = json.loads(row["approval"])
                    if (checked["account_id"] != opening["account_id"] or
                            checked["version"] != seq - 1 or checked["mode"] != "paper"):
                        raise ValueError("과거 승인 정보 불일치")
                if method == "confirm":
                    unresolved.remove(params["request_id"])
                    continue
                if method == "reserve" and params.pop("unknown", False):
                    unresolved.add(params["request_id"])
                if method in ("trade", "reserve"):
                    params["allowed"] = lambda: True
                result = getattr(replay, method)(expected_version=broker_version, **params)
                broker_version = result["version"]
            local_unknown = {r[0] for r in self.db.execute(
                "SELECT request_id FROM paper_orders WHERE status='UNKNOWN'")}
            if seq != account["version"] or local_unknown != unresolved:
                raise ValueError("미확인 주문 또는 원장 순번 불일치")
            expected = replay.statement()
            actual = self.ledger.statement(normalize_unknown=True)
            if expected["digest"] != actual["digest"]:
                raise ValueError("주문·체결·잔고 또는 일별 정산 불일치")
            return unresolved
