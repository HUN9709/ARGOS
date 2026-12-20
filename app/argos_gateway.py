"""Offline broker exercise. Commands never originate from callbacks, recovery or replay."""
from copy import deepcopy
from datetime import datetime, timedelta
import hashlib
import json
import sqlite3
import time

from app.argos_modules import load
from app.argos_scope import guard_archive

portfolio = load("trading.portfolio")
broker = load("trading.broker")
market = load("data.market")
Monitor = load("controller.monitor").Monitor
QUOTES = market.paper_quotes()
START = datetime(2026, 1, 5, 9, tzinfo=portfolio.KST)
ACTIONS = {
    "enable": (), "pause": (), "advance": ("seconds",), "duplicate": (),
    "submit": ("symbol", "side", "qty", "price", "scenario"),
    "amend": ("request_id", "price"), "cancel": ("request_id",),
    "fill": ("request_id", "qty"), "fault": ("code",), "reconnect": (), "reconcile": (),
    "watch": ("symbols", "risk", "capacity"),
}
FAULTS = {"offline": "연결 단절", "expired": "인증 만료", "limited": "호출 제한",
          "slow": "조회 지연", "incomplete": "조회 누락"}
LOCKED = "로컬 증권사 시험 기록을 확인할 수 없습니다. 원본과 백업을 확인하세요."


def require(condition, message="요청 내용을 확인하세요."):
    if not condition:
        raise ValueError(message)


def validate(body):
    action = body.get("action") if type(body) is dict else None
    require(type(action) is str and action in ACTIONS
            and set(body) == {"action", "revision", *ACTIONS[action]}
            and type(body["revision"]) is int)
    for field, cap in (("qty", 10), ("price", 1_000_000)):
        if field in body:
            require(type(body[field]) is int and 1 <= body[field] <= cap,
                    "수량은 1~10주, 지정가는 1~1,000,000원 정수로 입력하세요.")
    if "request_id" in body:
        require(type(body["request_id"]) is str)
    if action == "submit":
        require(body["symbol"] in tuple(QUOTES) and body["side"] in ("BUY", "SELL"))
        require(body["scenario"] in ("normal", "lost_open", "lost_partial", "lost_absent"))
        require(body["scenario"] != "lost_partial" or body["qty"] >= 2, "부분 체결은 2주 이상 입력하세요.")
    if action == "advance":
        require(type(body["seconds"]) is int and body["seconds"] in (1, 2, 10))
    if action == "fault":
        require(body["code"] in tuple(FAULTS))
    if action == "watch":
        for key in ("symbols", "risk"):
            symbols = body[key]
            require(type(symbols) is list and all(s in tuple(QUOTES) for s in symbols)
                    and len(set(symbols)) == len(symbols))
        require(type(body["capacity"]) is int and 0 <= body["capacity"] <= len(QUOTES))


def coverage(account, settings):
    held = [s for s, qty in account["positions"].items() if qty]
    pending = [o["symbol"] for o in account["open_orders"]]
    mandatory = sorted(set(held + pending + settings["risk"]))
    plan = market.plan_soi(held, pending, settings["risk"], (), settings["symbols"], settings["capacity"])
    return dict(settings, required=mandatory, subscribed=plan["active"], missing=plan["missing"])


class Exercise:
    """One independent server, incoming journal and local Portfolio. Only the clock is shared."""

    def __init__(self, data=None, image=None):
        self.data = data or dict(commands={}, received=[], history=[], duplicates=0, pending=None,
                                 query=None, lock="", last_good=0,
                                 watch=dict(symbols=list(QUOTES), risk=[], capacity=len(QUOTES)))
        self.server = broker.MockBroker(state=self.data.pop("server", None))
        self.ledger = portfolio.Portfolio(":memory:", clock=lambda: START + timedelta(seconds=self.now))
        if image is not None:
            try:
                self.ledger.db.deserialize(image)
                self.ledger.snapshot()
            except BaseException:
                self.close()
                raise

    def close(self):
        self.ledger.close()

    @property
    def now(self):
        return self.server.health()["now"]

    def log(self, kind, message):
        self.data["history"].append(dict(at=self.now, kind=kind, message=message))

    def lock(self, reason):
        self.data["lock"] = reason
        self.log("lock", reason)

    def dispatch(self, action, args, allowed):
        """The only path from an explicit user command to an outbound order."""
        account = self.ledger.snapshot()
        cid = f'R{len(self.data["commands"]) + 1:04d}'
        rid = args.get("request_id", cid)
        if action == "submit":
            symbol = args["symbol"]
            require(symbol in coverage(account, self.data["watch"])["subscribed"], "시세 구독을 확인하세요.")
            side = args["side"].lower()
            qty, price = args["qty"], args["price"]
            self.ledger.reserve(symbol, side, qty, price, request_id=cid, expected_version=account["version"],
                                allowed=allowed, unknown=True, fee_bps=10, tax_bps=20)
            require(allowed(), "신규 송신 허가가 만료됐습니다.")
            self.server.submit(cid, symbol, side, qty, price, fee_bps=10, tax_bps=20,
                               outcome=args["scenario"])
            label = "매수" if side == "buy" else "매도"
            detail = f"{symbol} {label} {qty}주 × {price:,}원"
        else:
            order = next((o for o in account["open_orders"] if o["request_id"] == rid), None)
            require(order and order["status"] == "OPEN", "정정·취소할 미체결 주문을 확인하세요.")
            if action == "cancel":
                self.ledger.request_cancel(rid)
                require(allowed(), "신규 송신 허가가 만료됐습니다.")
                self.server.cancel(rid, cid)
                detail = f"{rid} 잔량 취소"
            else:
                price = args["price"]
                require(price != order["price"], "기존 지정가와 다른 가격을 입력하세요.")
                if order["action"] == "buy":
                    def hold(p):
                        value = p * order["remaining"]
                        return value + value * 10 // 10_000
                    require(hold(price) - hold(order["price"]) <= account["available"], "정정할 현금이 부족합니다.")
                require(allowed(), "신규 송신 허가가 만료됐습니다.")
                self.server.amend(rid, cid, price)
                detail = f"{rid} 잔량 {price:,}원으로 정정"
        delay = 1 if action == "submit" else 2
        self.data["commands"][cid] = dict(action=action, request_id=rid, args=args,
                                          due=self.now + delay, result=None, broker_id=None)
        self.data["pending"] = cid
        self.log("send", f"{cid} · {detail} 요청")

    def receive(self, e):
        """Compare the entire previously applied prefix, including the economics of each fill."""
        journal = self.data["received"]
        seq, kind = e["seq"], e["kind"]
        require(type(seq) is int and 1 <= seq <= len(journal) + 1)
        if seq <= len(journal):
            require(journal[seq - 1] == e)
            if kind == "fill":
                self.data["duplicates"] += 1
                self.log("duplicate", f'{e["fill_id"]} · 이미 반영한 체결')
            return
        rid, cid = e["request_id"], e["command_id"]
        original = self.data["commands"][rid]
        order = self.ledger.db.execute("SELECT * FROM paper_orders WHERE request_id=?", (rid,)).fetchone()
        require(order and all(order[k] == e[k] for k in ("symbol", "action", "fee_bps", "tax_bps")))
        require(all(type(e[k]) is int for k in ("at", "qty", "price", "remaining", "cumulative_qty",
                                                "fee_bps", "tax_bps")))
        require(0 <= e["at"] <= self.now and (not journal or journal[-1]["at"] <= e["at"]))
        require(type(e["order_id"]) is str and e["order_id"])
        if kind == "fill":
            require(rid == cid and original["broker_id"] == e["order_id"]
                    and not any(old.get("fill_id") == e["fill_id"] for old in journal))
            require(order["qty"] - e["remaining"] == e["cumulative_qty"]
                    and order["remaining"] - e["qty"] == e["remaining"])
            state = self.ledger.fill(rid, e["qty"], e["price"], fill_id=e["fill_id"], fee=e["fee"], tax=e["tax"])
            require(state["cash"] == e["cash_after"] and state["positions"][e["symbol"]] == e["held"])
            text = f'{rid} · {e["fill_id"]} · {e["qty"]}주 체결 · 잔량 {e["remaining"]}주'
        else:
            command = self.data["commands"][cid]
            require(cid == self.data["pending"] and command["request_id"] == rid and e["op"] == command["action"])
            require(not any(c["broker_id"] == e["order_id"] for c in self.data["commands"].values()))
            require(e["original_order_id"] == original["broker_id"])
            if kind == "accepted":
                a = command["args"]
                require(cid == rid and e["remaining"] == a["qty"] and not e["cumulative_qty"]
                        and (a["symbol"], a["side"].lower(), a["qty"], a["price"]) ==
                        (e["symbol"], e["action"], e["qty"], e["price"]))
                self.ledger.confirm(rid, verified=True)
                text = f'{rid} · 증권사 번호 {e["order_id"]} 접수'
            elif kind == "amended":
                require(e["op"] == "amend" and e["qty"] == order["remaining"] == e["remaining"]
                        and e["cumulative_qty"] == 0
                        and command["args"]["price"] == e["price"])
                self.ledger.replace(rid, replacement_id=cid, price=e["price"], verified=True)
                text = f'{rid} → {cid} · 잔량 {e["qty"]}주 정정 확정'
            elif kind == "cancelled":
                require(e["op"] == "cancel" and e["remaining"] == 0
                        and type(e["cancelled_qty"]) is int and e["cancelled_qty"] == order["remaining"]
                        and e["qty"] == order["qty"] and e["price"] == order["price"]
                        and e["qty"] - e["cancelled_qty"] == e["cumulative_qty"])
                self.ledger.cancel(rid)
                text = f"{rid} · 잔량 취소 확정"
            else:
                require(kind == "rejected")
                if e["op"] == "submit":
                    self.ledger.reject_unknown(rid, verified=True)
                else:
                    require(not any(o["request_id"] == rid for o in self.ledger.snapshot()["open_orders"]))
                text = f"{cid} · 요청 거절"
            command.update(result=kind, broker_id=e["order_id"])
            self.data["pending"] = None
        journal.append(e)
        self.log(kind, text)

    def reconcile(self, report):
        """Inside one transaction. A missing page or balance mismatch rolls back all inferred changes."""
        data = self.data
        events = report["events"]
        prefix = data["received"]
        require(report["complete"] is True and not report["in_flight"]
                and len(events) == report["seq"] and events[:len(prefix)] == prefix
                and len(report["processed"]) == len(data["commands"])
                and set(report["processed"]) == set(data["commands"]))
        for event in events[len(prefix):]:
            self.receive(event)
        require(events == data["received"])
        pending = data["pending"]
        if pending:
            command = data["commands"][pending]
            require(command["action"] == "submit" and pending in report["absent"])
            self.ledger.reject_unknown(pending, verified=True)
            command["result"] = "absent"
            data["pending"] = None
            self.log("rejected", f"{pending} · 미접수 확정 · 예약 해제")
        require(sorted(report["absent"]) ==
                sorted(k for k, cmd in data["commands"].items() if cmd["result"] == "absent"))
        account = self.ledger.snapshot()
        for field in ("cash", "reserved", "available", "positions", "sellable", "fees", "taxes"):
            require(account[field] == report[field])
        fields = ("request_id", "symbol", "action", "qty", "price", "remaining", "fee_bps", "tax_bps")
        def key(order):
            return tuple(order[k] for k in fields)
        require(sorted(map(key, account["open_orders"])) == sorted(map(key, report["open_orders"])))
        for order in report["open_orders"]:
            require(data["commands"][order["request_id"]]["broker_id"] == order["order_id"])
            require(order["qty"] == order["remaining"] + order["cumulative_qty"])
        require(report["at"] == report["quote_at"] and not self.server.health()["fault"])
        require(report["quotes"] == {s: q.price for s, q in QUOTES.items()})
        require(not coverage(account, data["watch"])["missing"])
        data.update(lock="", last_good=report["at"])
        self.log("reconciled", f'{report["query_id"]} · 시세·주문·체결·잔고 일치 · 체결 {account["count"]}건')

    def deliver(self, event):
        query = event["kind"] == "account"
        if query:
            if self.data["query"] != event["query_id"]:
                return  # Invalidated by a connection change or a restart.
            self.data["query"] = None
        previous = deepcopy(self.data)
        try:
            with self.ledger.transaction():
                if query:
                    self.reconcile(event)
                else:
                    self.receive(event)
                    if not self.server.health()["fault"]:
                        self.data["last_good"] = max(self.data["last_good"], event["at"])
        except (KeyError, TypeError, ValueError):
            self.data = previous
            self.lock("조회 누락 또는 시세·주문·잔고 불일치 · 복구 후 다시 대조하세요.")

    def advance(self, seconds):
        # Batch stepping preserves the original event and timeout timestamps.
        for _ in range(seconds):
            for event in self.server.advance(1):
                self.deliver(event)
            pending = self.data["pending"]
            if pending and self.data["commands"][pending]["due"] <= self.now and not self.data["lock"]:
                self.lock(f"{pending} 응답 유실 · 재전송 금지 · 계좌를 대조하세요.")

    def simulate(self, action, args):
        if action == "advance":
            self.advance(args["seconds"])
        elif action == "duplicate":
            require(self.server.health()["can_duplicate"], "다시 보낼 체결 통지가 없습니다.")
            self.deliver(self.server.duplicate())
        elif action == "fill":
            rid = args["request_id"]
            order = next((o for o in self.ledger.snapshot()["open_orders"] if o["request_id"] == rid), None)
            require(order and order["status"] != "UNKNOWN" and args["qty"] <= order["remaining"],
                    "접수된 주문과 잔량을 확인하세요.")
            self.server.schedule_fill(rid, args["qty"])
            self.advance(1)
        elif action == "watch":
            self.data["watch"] = args
            self.log("control", f'시세 구독 한도 {args["capacity"]}개 · 관심·위험 감시 변경')
            if coverage(self.ledger.snapshot(), args)["missing"]:
                self.lock("필수 시세 누락 · 구독 한도를 복구한 뒤 대조하세요.")
        elif action in ("fault", "reconnect"):
            code = args.get("code")
            self.server.set_fault(code)
            self.data["query"] = None
            self.lock(FAULTS[code] + " · 재연결과 대조 필요" if code else "재연결 · 시세와 계좌를 대조하세요.")
        elif action == "reconcile":
            require(not self.data["query"], "이미 조회 중입니다.")
            require(self.server.health()["fault"] not in ("offline", "expired", "limited"), "먼저 재연결하세요.")
            self.data["query"] = self.server.query()
            self.data["lock"] = "조회 중 · 가상 시계를 진행하세요."
            self.log("query", f'{self.data["query"]} · 시세와 계좌 조회 요청')

    def orders(self, can_send):
        commands = self.data["commands"]
        pending = commands.get(self.data["pending"])
        replaced = {c["request_id"] for c in commands.values() if c["result"] == "amended"}
        rows = []
        for o in self.ledger.db.execute("SELECT * FROM paper_orders"):
            rid = o["request_id"]
            cmd = commands[rid]
            status = o["status"]
            remaining = o["remaining"]
            filled = o["qty"] - remaining
            active = status in ("OPEN", "CANCELLING")
            if cmd["result"] in ("rejected", "absent"):
                status = "REJECTED"
            elif rid in replaced:
                status = "REPLACED"
            elif status == "UNKNOWN" and self.now < cmd["due"]:
                status = "PENDING"
            elif active and pending and pending["request_id"] == rid and pending["action"] == "amend":
                status = "AMENDING"
            elif status == "OPEN" and filled:
                status = "PARTIAL"
            rows.append(dict(request_id=rid, broker_id=cmd["broker_id"], status=status,
                             parent_id=cmd["request_id"] if cmd["action"] == "amend" else None,
                             symbol=o["symbol"], side=o["action"].upper(), qty=o["qty"], price=o["price"],
                             remaining=0 if status in ("CANCELLED", "REPLACED", "REJECTED") else remaining,
                             filled=filled, can_cancel=active and can_send, can_amend=active and can_send,
                             can_fill=active))
        return rows[::-1]


class Gateway:
    """Single owner per archive. No trading authority, leases or pending queries survive launch."""

    def __init__(self, scope, account_id, interrupt, *, clock=time.monotonic):
        self.path = ":memory:" if scope.db == ":memory:" else str(scope.db) + ".gateway.sqlite3"
        self.binding = scope.context("gateway").namespace("history") + "/" + account_id
        self.interrupt = interrupt
        self.monitor = Monitor(clock=clock)
        self.generation = None
        self.db = None
        self.exercise = None
        self.revision = 0
        self.failed = False

    @property
    def enabled(self):
        return self.generation is not None

    def stop(self):
        self.generation = None
        self.monitor.pause()

    def close(self):
        self.stop()
        if self.exercise:
            self.exercise.close()
            self.exercise = None
        if self.db:
            self.db.close()
            self.db = None

    def _fail(self):
        self.close()
        self.failed = True
        raise sqlite3.DatabaseError(LOCKED)

    def _open(self):
        if self.failed:
            raise sqlite3.DatabaseError(LOCKED)
        if self.db:
            return
        try:
            self.db = sqlite3.connect(self.path, timeout=.25)
            guard_archive(self.db, self.path, create=True)
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not tables - {"argos_archive"}:
                    self.db.execute("""CREATE TABLE exercise (
                        id INTEGER PRIMARY KEY CHECK(id=1), binding TEXT, revision INTEGER,
                        payload TEXT, ledger BLOB, digest TEXT)""")
                    self.exercise = Exercise()
                else:
                    self.exercise = self._load()
                    self.exercise.data["query"] = None
                    self.exercise.lock("재시작 · 시세와 계좌를 대조한 뒤 송신을 켜세요.")
                self._save()
        except (sqlite3.Error, ValueError, OSError, KeyError, TypeError):
            self._fail()

    def _load(self):
        binding, revision, payload, image, digest = self.db.execute(
            "SELECT binding, revision, payload, ledger, digest FROM exercise WHERE id=1").fetchone()
        require(binding == self.binding and digest == self._digest(revision, payload, image))
        self.revision = revision
        return Exercise(json.loads(payload), image)

    def _digest(self, revision, payload, image):
        return hashlib.sha256(f"{self.binding}/{revision}/{payload}".encode() + image).hexdigest()

    def _save(self):
        ex = self.exercise
        payload = json.dumps(dict(ex.data, server=ex.server.state), separators=(",", ":"))
        image = ex.ledger.db.serialize()
        revision = self.revision + 1
        digest = self._digest(revision, payload, image)
        self.db.execute("INSERT OR REPLACE INTO exercise VALUES(1,?,?,?,?,?)",
                        (self.binding, revision, payload, image, digest))
        self.revision = revision
        self.digest = digest

    def _check_head(self):
        row = self.db.execute("SELECT binding,revision,digest FROM exercise WHERE id=1").fetchone()
        if row != (self.binding, self.revision, self.digest):
            raise sqlite3.DatabaseError(LOCKED)

    def _allowed(self):
        return (self.enabled and not self.interrupt.is_set()
                and all(self.monitor.can_send(s, self.generation) for s in QUOTES))

    def tick(self):
        """Called by the engine after health checks, independent of the browser."""
        if not self.enabled:
            return
        try:
            self._check_head()
            self.monitor.heartbeat()
            if not self._allowed():
                self.pause("감시 허가 만료 또는 중지 요청")
        except sqlite3.Error:
            self._fail()

    def pause(self, reason="트레이에서 송신 중지"):
        if not self.enabled:
            return
        self.stop()
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self._check_head()
                self.exercise.log("control", reason)
                self._save()
        except sqlite3.Error:
            self._fail()

    def state(self):
        self._open()
        if self.enabled and not self._allowed():
            self.pause("감시 허가 만료 또는 중지 요청")
        try:
            self._check_head()
            ex = self.exercise
            data = ex.data
            health = ex.server.health()
            account = ex.ledger.snapshot()
            watch = coverage(account, data["watch"])
            pending, fault = data["pending"], health["fault"]
            locked = bool(data["lock"] or fault or watch["missing"])
            ready = not (locked or pending or self.interrupt.is_set())
            can_send = self.enabled and ready
            reason = data["lock"]
            if not reason:
                if pending:
                    reason = f"{pending} 응답 대기 · 가상 시계를 진행하세요."
                elif self.enabled:
                    reason = "로컬 서버에만 송신합니다."
                else:
                    reason = "송신 중지 · 기존 주문의 통지와 조회는 계속 받습니다."
            return dict(environment="local-mock", revision=self.revision, enabled=self.enabled,
                        can_enable=not self.enabled and ready, can_send=can_send,
                        now=health["now"], last_good=data["last_good"], fault=fault or "none",
                        reason=reason, needs_reconcile=locked, query_pending=bool(data["query"]),
                        watch=watch, quotes={s: dict(name=q.name, price=q.price) for s, q in QUOTES.items()},
                        orders=ex.orders(can_send), history=data["history"][-100:][::-1],
                        counts=dict(sent=health["sent"], fills=account["count"], duplicates=data["duplicates"],
                                    queries=health["queries"]), can_duplicate=health["can_duplicate"],
                        **{k: account[k] for k in ("cash", "available", "reserved", "positions",
                                                   "sellable", "fees", "taxes")})
        except (sqlite3.Error, ValueError, KeyError, TypeError):
            self._fail()

    def command(self, body):
        validate(body)
        state = self.state()
        action = body["action"]
        args = {k: body[k] for k in ACTIONS[action]}
        require(body["revision"] == self.revision, "상태가 변경됐습니다. 최신 상태를 확인하세요.")
        ex = self.exercise
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self._check_head()
                if action == "enable":
                    require(state["can_enable"], "미확인 요청과 시세·계좌 대조 상태를 확인하세요.")
                    self.monitor.heartbeat()
                    require(not self.interrupt.is_set() and self.monitor.resume(), "감시 허가를 확인하세요.")
                    self.generation = self.monitor.generation
                    ex.log("control", "로컬 모의 송신 시작")
                elif action == "pause":
                    self.stop()
                    ex.log("control", "로컬 모의 송신 중지")
                elif action in ("submit", "amend", "cancel"):
                    require(state["can_send"], "송신 잠금 또는 대기 중인 요청을 확인하세요.")
                    ex.dispatch(action, args, self._allowed)
                else:
                    ex.simulate(action, args)
                if ex.data["lock"] or action == "reconcile":
                    self.stop()
                self._save()
        except (ValueError, broker.BrokerUnavailable) as error:
            # A local reservation and the simulated server always commit or roll back together.
            ex.close()
            try:
                self._check_head()
                self.exercise = self._load()
            except (sqlite3.Error, ValueError, TypeError, KeyError):
                self._fail()
            raise ValueError(str(error)) from None
        except sqlite3.Error:
            self._fail()
        return self.state()
