"""Bounded KRX mock-only exercise. Only an explicit local launch can start it.

One daily batch. Journal every mutation before I/O. Never infer acceptance from a
balance change, never resubmit an unknown command, and never load a past signal.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

from app.argos_feed import KST, adapter
from app.argos_modules import load

SYMBOL = "005930"
STRATEGY = "price-volume.5m.v1"
PRICE_LIMIT, QTY_LIMIT, TOTAL_LIMIT = 200000, 2, 400000
# Single-purpose acceptance test. This approval is never renewed by a restart.
END = datetime(2026, 12, 21, 15, tzinfo=KST)
APPROVAL = "domestic-v2/default/005930/2/200000/400000/2026-12-21T15:00+09:00"
RESTING_ONLY = APPROVAL + "/amend-test-only"
MESSAGES = {
    "empty": "아직 키움 모의 주문 검증 기록이 없습니다.",
    "watching": "새 장중 판단 대기 중 · 이전 주문안 사용 금지",
    "pending": "요청을 기록했습니다. 응답과 잔고를 확인하고 있습니다.",
    "blocked": "접수 또는 잔고 대조 미완료 · 신규 송신 차단",
    "matched": "주문과 체결, 비용과 잔고 일치 · 추가 송신 잠금",
    "stopped": "관찰 종료 · 신규 송신 잠금",
    "partial": "일부 경로만 확인 · 추가 송신 잠금",
    "inspect": "모의 잔고 조회 완료 · 주문 기능 꺼짐",
}


def now():
    return datetime.now(KST)


def stamp():
    return now().isoformat(timespec="milliseconds")


class Halt(RuntimeError):
    pass


def require(ok, message="check"):
    if not ok:
        raise Halt(message)


def window(at):
    return END.replace(hour=9) <= at < END


def mask(value):
    return "****" + str(value)[-3:] if value else None


def empty():
    return dict(environment="kiwoom-mock", account="default", symbol=SYMBOL, strategy=STRATEGY,
                locked=True, status="empty", reason=MESSAGES["empty"], updated=None, last_ok=None,
                max_qty=QTY_LIMIT, max_price=PRICE_LIMIT, max_total=TOTAL_LIMIT,
                expires_at=END.isoformat(), reserved=None, fees=None, filled=0,
                held=None, available=None, orders=[], deposit=None, cash=None, sellable=None,
                balance_busy=False, balance_error=False, balance_at=None)


def public(data):
    view = empty()
    if data:
        if data.get("credential_tag"):
            view.update(account_state="verified")
        for key in ("status", "updated", "last_ok", "reserved", "fees", "filled", "held", "available"):
            view[key] = data.get(key, view[key])
        view["reason"] = MESSAGES["inspect" if data.get("inspection") else data["status"]]
        amounts = data.get("after") or data.get("before") or {}
        view.update(cash=amounts.get("cash"), sellable=amounts.get("sellable"), balance_at=data.get("last_ok"))
        if data.get("rejection_checked"):
            view["reason"] = "모의 주문 거절 · 접수와 체결 없음 · 잔고 일치 · 추가 송신 차단"
            if any(o.get("reason_code") == "RC5006" for o in data["orders"]):
                view["reason"] = "개인공매도 이수 전용 모의 계좌 · 국내주식 모의 계좌 설정 확인 필요"
        for row in data["orders"]:
            item = {k: row[k] for k in ("operation", "status", "qty", "price", "filled",
                                        "decision_id", "request_id")}
            item.update(order_id=mask(row.get("order_id")), fill_id=mask(row.get("fill_id")))
            item.update(execution=row.get("execution"), sent_at=row.get("sent_at"))
            view["orders"].append(item)
    return view


def pack(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


class Book:
    """Separate from rollback of paper balances. SQLite CAS excludes competing writers."""
    def __init__(self, scope, ledger_id):
        self.path = Path(scope.db).parent / ".argos-mock54" / (scope.scope_id + ".sqlite3")
        self.binding = hashlib.sha256((scope.scope_id + "/" + str(ledger_id)).encode()).hexdigest()

    @contextmanager
    def connect(self, write=False):
        path = self.path
        require(not path.is_symlink() and not path.parent.is_symlink() and
                (not path.exists() or path.stat().st_nlink == 1), "journal")
        if write:
            path.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(path.as_uri() + ("?mode=rwc" if write else "?mode=ro"),
                                     uri=True, timeout=.5)) as db:
            if write:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("CREATE TABLE IF NOT EXISTS journal (rev INTEGER PRIMARY KEY, "
                           "binding TEXT NOT NULL, data TEXT NOT NULL, digest TEXT NOT NULL)")
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()

    def read(self):
        if not self.path.exists():
            return None
        with self.connect() as db:
            row = db.execute("SELECT * FROM journal ORDER BY rev DESC LIMIT 1").fetchone()
        return self.decode(row)

    def decode(self, row):
        require(row and row[1] == self.binding and
                row[3] == hashlib.sha256(row[2].encode()).hexdigest(), "journal")
        data = json.loads(row[2])
        require(data["rev"] == row[0], "journal")
        return data

    def save(self, data):
        item = dict(data, rev=data["rev"] + 1, updated=stamp())
        body = pack(item)
        with self.connect(True) as db:
            row = db.execute("SELECT rev, binding FROM journal ORDER BY rev DESC LIMIT 1").fetchone()
            require((row or (0, self.binding)) == (data["rev"], self.binding), "concurrent")
            db.execute("INSERT INTO journal VALUES(?,?,?,?)",
                       (item["rev"], self.binding, body, hashlib.sha256(body.encode()).hexdigest()))
        data.update(item)


def credential_tag(pair):
    """Local-only comparison for the dashboard. Never authorize orders on this alone."""
    return hashlib.sha256(b"argos.mock54.display.v1\0" + b"\0".join(
        value.encode("ascii") for value in pair)).hexdigest()


def checked_rejection(book, latest):
    """Only retire a stopped batch after an explicit rejection and verified zero exposure."""
    require(latest and latest["status"] == "stopped" and
            not latest.get("transition") and not latest.get("fault") and
            latest["reserved"] == latest["filled"] == 0 and
            latest.get("after") == latest["before"] and latest["before"] and
            len(latest["orders"]) == 1, "old-scope")
    order, = latest["orders"]
    require(order["operation"] == "submit" and order["status"] == "rejected" and
            not order["order_id"] and not order["filled"] and order["qty"] == 1, "rejected")
    # A subsequent watch may have ended before a signal. Look back to the original
    # reconciliation of the same rejected request, without changing any prior revision.
    with book.connect() as db:
        for row in db.execute("SELECT * FROM journal ORDER BY rev DESC"):
            prior = book.decode(row)
            # Early records stored run_id once on the batch, before the second watch.
            if len(prior["orders"]) == 1 and "run_id" not in prior["orders"][0]:
                prior["orders"][0]["run_id"] = prior.get("run_id")
            require(not prior.get("transition") and prior["before"] == latest["before"] and
                    len(prior["orders"]) == 1 and prior["orders"][0] == order and
                    not prior["reserved"] and not prior["filled"], "old-reconciliation")
            if prior.get("rejection_checked") and prior["status"] == "partial":
                require(prior["before"] == prior["after"], "old-reconciliation")
                return
    raise Halt("old-reconciliation")


def inspect_replacement(book, wire, suffix, tag):
    """Read-only at Kiwoom. Append a new inspection exactly once, after all checks pass."""
    old = book.read()
    require(window(now()) and re.fullmatch(r"[0-9]{4}", suffix), "selection")
    checked_rejection(book, old)
    selected = wire.account(expected_suffix=suffix)
    snapshot = wire.query()
    require(snapshot["account"] != old["before"]["account"] and
            snapshot["account"] == selected, "binding")
    account_from(snapshot)
    require(not snapshot["history"] and not snapshot["held"] and
            wire.cash_capacity(PRICE_LIMIT) >= QTY_LIMIT, "initial")
    prices(wire.quote())
    require(window(now()), "time")
    state = dict(rev=old["rev"], transition=old["rev"], status="stopped", orders=[],
                 reserved=0, filled=0, fees=None, started=stamp(), last_ok=stamp(),
                 inspection=True, before=balance(snapshot), available=snapshot["available"],
                 held=snapshot["held"], credential_tag=tag, session=secrets.token_hex(16))
    book.save(state)
    return state


def display(scope, ledger_id):
    if scope.db == ":memory:" or (scope.owner, scope.account) != ("local", "default"):
        return empty()
    try:
        return public(Book(scope, ledger_id).read())
    except Exception:
        return dict(empty(), status="blocked", reason=MESSAGES["blocked"])


def prices(quote):
    last, low, high = (quote[k] for k in ("price", "lower", "upper"))
    require(0 < low <= last <= high and last <= PRICE_LIMIT, "price")
    # Whole thousand won increments fit the KRX tick grid at this price.
    fill = min((last // 1000 + 1) * 1000, PRICE_LIMIT, high // 1000 * 1000)
    resting = (last * 9 // 10000) * 1000
    require(low <= resting - 1000 < resting < last <= fill <= high and
            fill + resting <= TOTAL_LIMIT, "limits")
    return fill, resting


def fresh(report, run_id, start, at):
    if not report or report["run_id"] != run_id or report["complete"]:
        return None
    ev = report["evaluation"]
    if not (report["assessment"]["live"] and report["assessment"]["ready"]
            and not report["missed"] and not report["gaps"] and not report["external_requests"]
            and not report["order_enabled"] and ev["strategy"] == STRATEGY and ev["rows"]):
        return None
    row = ev["rows"][-1]
    if not (row["valid"] and row["action"] == "buy" and row["candidate"] and row["approved"] >= 2
            and row["symbol"] == SYMBOL and row["input_reason"] == "eligible"
            and 0 < row["price"] <= PRICE_LIMIT and row["completed_at"]):
        return None
    deadline = datetime.fromisoformat(row["deadline"])
    expires = datetime.fromisoformat(row["expires_at"])
    if (start < datetime.fromisoformat(row["occurred"]) < deadline <=
            datetime.fromisoformat(row["completed_at"]) <= at <= expires
            and expires == deadline + timedelta(seconds=5)):
        return row
    return None


def balance(snapshot):
    return {k: snapshot[k] for k in ("account", "cash", "available", "held", "sellable")}


def unused_resting_leg(data):
    """After a confirmed first-leg rejection, the distinct amend test is still unused."""
    if not (data and not data.get("transition") and data.get("rejection_checked") and data["status"] == "partial"
            and not data["reserved"] and not data["filled"] and data["after"] == data["before"]
            and len(data["orders"]) == 1 and not data.get("resting_only")):
        return False
    first = data["orders"][0]
    return bool(first["operation"] == "submit" and first["status"] == "rejected"
                and not first["order_id"] and not first.get("reason_code")
                and first["qty"] == 1 and window(datetime.fromisoformat(first["sent_at"])))


def reconcile(data, snapshot):
    """Rebuild cumulative amounts from unique fills instead of applying deltas again."""
    base, orders = data["before"], data["orders"]
    require(snapshot["account"] == base["account"], "binding")
    if orders and all(o["status"] == "rejected" and o["operation"] == "submit"
                      and not o["order_id"] for o in orders):
        require(not snapshot["pending"] and not snapshot["history"] and
                balance(snapshot) == base, "rejected-drift")
        data.update(status="partial", rejection_checked=True, last_ok=stamp(), fees=0,
                    gross=0, filled=0, reserved=0, after=balance(snapshot))
        return
    if data.get("resting_only"):
        require(orders[0]["status"] == "rejected" and not orders[0]["order_id"], "first")
        orders = orders[1:]
    require(orders and all(o["order_id"] and o["status"] not in ("pending", "unknown", "rejected")
                           for o in orders), "unacknowledged")
    by_id = {o["order_id"]: o for o in orders}
    require(len(by_id) == len(orders), "duplicate")
    events, seen, fills = {}, set(), {}
    for row in snapshot["history"]:
        key = row["order"]
        if key not in by_id:
            continue
        item = by_id[key]
        require(row["symbol"] == SYMBOL and row["side"] == "buy" and row["qty"] == 1 and
                row["operation"] == item["operation"] and
                (not item["parent"] or item["parent"] == row["original"]) and
                (item["operation"] == "cancel" or row["price"] == item["price"]), "history")
        seen.add(key)
        if row["units"]:
            require(item["operation"] != "cancel" and row["units"] == 1 and
                    0 < row["execution"] <= item["price"] and row["fill"] and
                    int(row["fill"]) > 0, "execution")
            uid = (key, row["fill"])
            require(uid not in events or events[uid] == row, "duplicate")
            events[uid] = row
            require(key not in fills or fills[key] == row, "multi-fill")
            fills[key] = row
    require(seen == set(by_id) and not snapshot["pending"], "outstanding")
    children = {o["parent"]: o for o in orders if o["parent"]}
    require(len(children) == sum(bool(o["parent"]) for o in orders), "branch")
    for key, item in by_id.items():
        if item["operation"] == "cancel":
            item["status"] = "accepted"
        elif key in fills:
            require(key not in children, "overlap")
            item.update(status="filled", fill_id=fills[key]["fill"], filled=1,
                        execution=fills[key]["execution"])
        else:
            require(key in children, "missing-fill")
            item["status"] = "cancelled" if children[key]["operation"] == "cancel" else "amended"
    count = len(fills)
    gross = sum(r["execution"] for r in fills.values())
    fees = base["cash"] - snapshot["cash"] - gross
    require(count <= QTY_LIMIT and gross <= TOTAL_LIMIT and 0 <= fees <= gross // 100
            and snapshot["held"] - base["held"] == count
            and snapshot["sellable"] - base["sellable"] == count
            and snapshot["available"] - base["available"] == -(gross + fees), "balance")
    # Use the settlement delta when per-fill fees are absent from the mock response.
    if all(r["fee"] is not None and r["tax"] is not None for r in fills.values()):
        require(sum(r["fee"] + r["tax"] for r in fills.values()) == fees, "fees")
    complete = (len(orders) == 4 and count == 1 and orders[0]["status"] == "filled" and
                orders[1]["status"] == "amended" and orders[2]["status"] == "cancelled"
                and orders[3]["operation"] == "cancel")
    data.update(reserved=0, filled=count, fees=fees, held=snapshot["held"], available=snapshot["available"],
                last_ok=stamp(), status="matched" if complete else "partial", fault=None,
                after=balance(snapshot), gross=gross)


def safe_error(exc):
    if isinstance(exc, Halt):
        return str(exc)
    code = str(getattr(exc, "code", ""))
    tr = str(getattr(exc, "tr", ""))
    return "/".join((type(exc).__name__, tr if re.fullmatch("[ak][tu][0-9]{5}", tr) else "-",
                     code if re.fullmatch("[a-z_]{1,32}|-?[0-9]{1,6}", code) else "-"))


def account_from(snapshot):
    qty = snapshot["held"]
    available = min(snapshot["available"], snapshot["cash"])
    require(not snapshot["pending"] and 0 <= snapshot["sellable"] <= qty and
            available >= TOTAL_LIMIT + TOTAL_LIMIT // 100, "initial")
    return dict(cash=available, available=available, reserved=0, day=now().date().isoformat(), version=0,
                positions={SYMBOL: qty} if qty else {}, sellable={SYMBOL: snapshot["sellable"]},
                open_orders=[], fee_bps=100, tax_bps=0, cap=10, locked=False)


class Exercise:
    """A worker owned by the supervised app. HTTP cannot create this worker."""
    def __init__(self, server, mode):
        self.server, self.mode = server, mode
        self.book = Book(server.scope, server.app.account["account_id"])
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name="mock54")
        self.account = self.state = self.row = self.wire = None
        self.started = now()
        self.clock = time.monotonic()
        self.run_id = None

    def launch(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread.ident is not None:
            self.thread.join(25)

    def enabled(self):
        s = self.server
        return (self.mode in (APPROVAL, RESTING_ONLY) and window(now()) and s.tray is not None
                and s.guard.channel is not None and s.guard.ready and not s.guard.restart
                and not s.guard.is_set() and not self.stop.is_set()
                and not s.app.locked and not s.app.exiting and not s.gateway.enabled
                and not s.app.modes.can_trade("paper")
                and abs((now()-self.started).total_seconds()-(time.monotonic()-self.clock)) < 2)

    def signal(self):
        feed, watch = self.server.feed, self.server.observation
        with feed.lock:
            if (not self.enabled() or feed.active != "stream" or feed.cancel.is_set() or feed.error
                    or not feed.connected or not feed.live["subscribed"] or not feed.report
                    or feed.report["run_id"] != self.run_id or feed.report["plan"]["active"] != [SYMBOL]
                    or not feed.live["last_tick_at"] or feed.report["gaps"]
                    or not 0 <= (now()-datetime.fromisoformat(feed.live["last_tick_at"])).total_seconds() < 5):
                return None
        with watch.lock:
            if watch.active == "watch" and not watch.error and not watch.stop_event.is_set():
                return fresh(watch.report, self.run_id, self.started, now())
        return None

    def issue(self, op, price, parent=None, root=None):
        orders = self.state["orders"]
        require(self.mode in (APPROVAL, RESTING_ONLY) and window(now()) and self.row and
                self.state["before"]["account"] == self.checked_account, "scope")
        if op == "submit":
            if self.mode == RESTING_ONLY:
                require(len(orders) == 1 and self.state.get("resting_only") and
                        orders[0]["status"] == "rejected" and not orders[0]["order_id"] and
                        self.row["decision_id"] != orders[0]["decision_id"] and
                        price == self.resting_price and price < self.row["price"], "resting-leg")
            else:
                require(all(o["status"] == "accepted" for o in orders), "acceptance")
            require(len(orders) < 2 and not parent and not root and
                    self.signal() == self.row and 0 < price <= PRICE_LIMIT and
                    price + sum(o["price"] for o in orders) <= TOTAL_LIMIT, "submit")
        else:
            require(op in ("amend", "cancel") and parent and root and
                    any(o["order_id"] == parent and o["operation"] != "cancel" for o in orders) and
                    any(o["order_id"] == root and o["operation"] == "submit" for o in orders)
                    and not any(o["parent"] == parent for o in orders), "parent")
            if op == "amend":
                require(self.enabled() and len(orders) == 2 and orders[1]["order_id"] == root == parent
                        and 0 < price < orders[1]["price"], "amend")
            else:
                require(price == 0, "cancel")
        item = dict(operation=op, status="pending", qty=1, price=price, filled=0, parent=parent,
                    run_id=self.run_id,
                    decision_id=self.row["decision_id"], request_id=secrets.token_hex(16),
                    order_id=None, sent_at=stamp())
        orders.append(item)
        if op == "submit":
            self.state["reserved"] += price
        self.state["status"] = "pending"
        self.book.save(self.state)

        def allowed():
            # Cancellation can only reduce an acknowledged one-share open order.
            if not window(now()) or self.book.read() != self.state:
                return False
            if op == "cancel":
                return True
            if not self.enabled():
                return False
            return op == "amend" or (self.signal() == self.row and
                                     time.monotonic() - self.checked < 5)

        try:
            require(allowed(), "expired")
            number = self.wire.send(op, "buy", SYMBOL, 1, price,
                                    original=parent, root=root, allowed=allowed)
            require(number and number not in {r["order_id"] for r in orders}, "duplicate")
            item.update(status="accepted", order_id=number)
        except Exception as exc:
            item["status"] = "rejected" if isinstance(exc, self.api.Rejected) else "unknown"
            if item["status"] == "rejected":
                item["broker_code"] = exc.code
                item["reason_code"] = exc.reason_code
            raise
        finally:
            self.book.save(self.state)
        return number

    def outstanding(self, order):
        # Read again if the order has not yet appeared. Never repeat a mutation.
        for _ in range(3):
            for row in self.wire.pending():
                if row["order"] == order:
                    require(row["symbol"] == SYMBOL and row["side"] == "buy" and
                            row["qty"] == row["remaining"] == 1, "pending")
                    return True
        return False

    def finish_orders(self):
        # Only follow our own acknowledgement chain, never a symbol-wide cancel.
        for order in list(reversed(self.state["orders"])):
            number = order["order_id"]
            if not number or order["operation"] == "cancel":
                continue
            if any(o["parent"] == number for o in self.state["orders"]):
                continue
            if self.outstanding(number):
                root = order["parent"] or number
                self.issue("cancel", 0, number, root)

    def execute(self, quote):
        fill, resting = prices(quote)
        self.state.update(decision_id=self.row["decision_id"], run_id=self.run_id,
                          cutoff=self.row["cutoff_seq"], expires=self.row["expires_at"])
        try:
            if self.mode == APPROVAL:
                self.issue("submit", fill)
            self.resting_price = resting
            second = self.issue("submit", resting)
            if self.outstanding(second) and self.enabled():
                self.issue("amend", resting-1000, second, second)
        finally:
            self.finish_orders()

    def compare(self):
        for attempt in range(4):
            if attempt:
                time.sleep(1.2)
            snapshot = self.wire.query()
            trial = json.loads(pack(self.state))
            try:
                reconcile(trial, snapshot)
                if trial.get("rejection_checked"):
                    time.sleep(1.1)
                    reconcile(trial, self.wire.query())
            except Halt:
                if attempt == 3:
                    raise
            else:
                self.state = trial
                self.book.save(self.state)
                return

    def watch(self, snapshot):
        s = self.server
        self.account = account_from(snapshot)
        require(self.enabled() and now() < END - timedelta(minutes=11), "time")
        s.feed.sync(self.account)
        s.feed.command(self.account, dict(action="stream", revision=s.feed.revision, symbols=[SYMBOL],
                                         risk=[], capacity=1, wait_ms=2000))
        try:
            while self.enabled() and now() < END - timedelta(seconds=90):
                with s.feed.lock:
                    require(s.feed.active == "stream" and not s.feed.error, "stream")
                    if not self.run_id and s.feed.report:
                        self.run_id = s.feed.report["run_id"]
                        self.state["run_id"] = self.run_id
                        self.book.save(self.state)
                if not self.run_id:
                    self.stop.wait(.1)
                    continue
                self.row = self.signal()
                if not self.row:
                    self.stop.wait(.1)
                    continue
                # Re-read the broker immediately before allocating the two child limits.
                current = self.wire.query()
                self.checked = time.monotonic()
                self.checked_account = current["account"]
                require(not current["pending"] and balance(current) == self.state["before"]
                        and current["history"] == snapshot["history"], "drift")
                quote = self.wire.quote()
                if self.signal() != self.row:
                    self.stop.wait(.5)
                    continue
                try:
                    self.execute(quote)
                except self.api.Rejected as exc:
                    self.state["fault"] = safe_error(exc)
                    if not all(o["status"] == "rejected" for o in self.state["orders"]):
                        raise
                self.compare()
                return
            self.state.update(status="stopped")
            self.book.save(self.state)
        finally:
            with s.feed.lock:
                if s.feed.active == "stream":
                    s.feed.command(self.account, dict(action="stop", revision=s.feed.revision))
            s.feed.thread.join(15)
            s.observation.thread.join(15)
            require(not s.feed.error and not s.observation.error and not s.feed.unsaved and
                    s.feed.active == s.observation.active == "idle", "seal")

    def run(self):
        try:
            self.api = load("trading.kiwoom_mock54")
            s = self.server
            old = self.book.read()
            active = self.mode in (APPROVAL, RESTING_ONLY)
            require(self.mode in ("inspect", "reconcile", APPROVAL, RESTING_ONLY) and
                    (not active or self.enabled()), "permission")
            if self.mode == "reconcile":
                require(old and old["orders"], "no-orders")
            elif self.mode == RESTING_ONLY:
                raise Halt("retired-approval")
            elif old and old["orders"]:
                raise Halt("reconcile-only")
            if self.mode == APPROVAL:
                require(old and old.get("transition") and old.get("session") and
                        old.get("inspection") and old["status"] == "stopped" and "before" in old and
                        window(datetime.fromisoformat(old["last_ok"])), "inspect-first")
            pair = s.feed.vault.read()
            tag = credential_tag(pair)
            if old and old.get("transition"):
                require(tag == old["credential_tag"], "key-changed")
            s.feed.client = client = adapter.KiwoomMock(*pair)
            client.authenticate()
            self.wire = self.api.KiwoomMock54.from_client(client)
            self.wire.connect()
            if self.mode == "reconcile":
                require(self.wire.account() == old["before"]["account"], "binding")
                self.state = old
                self.compare()
            else:
                if old and old.get("transition"):
                    require(old.get("inspection"), "consumed")
                snapshot = self.wire.query()
                require(snapshot["account"] == self.wire.account(), "account")
                if old and old.get("before"):
                    require(snapshot["account"] == old["before"]["account"], "binding")
                if old and old.get("transition"):
                    require(balance(snapshot) == old["before"] and not snapshot["history"]
                            and not snapshot["pending"] and
                            self.wire.cash_capacity(PRICE_LIMIT) >= QTY_LIMIT, "drift")
                self.state = dict(rev=old["rev"] if old else 0, status="watching", orders=[],
                                  reserved=0, filled=0, fees=None, started=stamp(),
                                  credential_tag=tag)
                if old and old.get("transition"):
                    self.state.update(transition=old["transition"], session=old["session"])
                self.state.update(before=balance(snapshot), available=snapshot["available"],
                                  held=snapshot["held"], last_ok=stamp())
                if self.mode == "inspect":
                    prices(self.wire.quote())
                    self.state.update(status="stopped", inspection=True)
                self.book.save(self.state)
                if self.mode == APPROVAL:
                    self.watch(snapshot)
        except Exception as exc:
            if self.state:
                self.state.update(status="blocked", inspection=False, fault=safe_error(exc))
                self.book.save(self.state)
        finally:
            self.server.enqueue("exit")
