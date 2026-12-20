"""ARGOS paper-only engine. All account changes run on the SQLite owner's thread."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import secrets
import sqlite3
import threading
import time

from app.argos_audit import PaperJournal
from app.argos_modules import load
from argos_replay import watch


ModeController = load("controller.modes").ModeController
Monitor = load("controller.monitor").Monitor
Portfolio = load("trading.portfolio").Portfolio
KST = load("trading.portfolio").KST
paper_quotes = load("data.market").paper_quotes
DEMOS = {name: load(name + ".run").demo
         for name in ("controller", "investment", "data", "trading", "ai")}
CAP = 10
DELAY = 30
ORDER_TTL = 5
# Hypothetical rates for an opt-in paper scenario, not a brokerage tariff.
COMMISSION_BPS, SALE_TAX_BPS = 10, 20
FIELDS = {
    "buy": {"symbol", "qty"}, "sell": {"symbol", "qty"},
    "unknown": {"side", "symbol", "qty"}, "external": {"side", "symbol", "qty"},
    "fill": {"request_id", "qty"}, "request_cancel": {"request_id"},
    "confirm_cancel": {"request_id"}, "cash": {"amount"},
    "quote": {"symbol", "price"}, "costs": {"enabled"},
}


def check_fields(action, args):
    if not isinstance(action, str):
        raise ValueError("명령을 확인하세요.")
    fields = set(args)
    if action in ("buy", "sell"):
        fields -= {"delay", "staged"}
    if fields != FIELDS.get(action, set()):
        raise ValueError("요청 항목을 확인하세요.")


@dataclass(frozen=True)
class Approval:
    account_id: str
    day: str
    run_id: str
    decision: int
    version: int
    recipe: int
    generation: int
    mode_generation: int
    mode: str
    deadline: float


@dataclass(frozen=True)
class PaperIntent:
    action: str
    symbol: str
    qty: int
    due: float
    due_at: str
    request_id: str
    approval: Approval


def _quantity(qty):
    if type(qty) is not int or not 1 <= qty <= CAP:
        raise ValueError(f"주문 수량은 1~{CAP}주 사이의 정수여야 합니다.")


class Session:
    """Volatile permissions and intents, persistent local account and broker events."""

    def __init__(self, db=":memory:", *, clock=time.monotonic, wall_clock=None):
        self.modes = ModeController()
        self.monitor = Monitor(clock=clock)
        self.revision = self.decision = 0
        self.review = self.exiting = self.tray = False
        self.pending = None
        self.notice = ""
        self.interrupt = threading.Event()
        self.clock = clock
        self.now = wall_clock or (lambda: datetime.now(KST))
        self.run_id = secrets.token_hex(16)
        self.quotes = paper_quotes()
        self.storage = "memory" if str(db) == ":memory:" else "disk"
        if self.storage == "disk":
            Path(db).parent.mkdir(parents=True, exist_ok=True)
        self.ledger = Portfolio(db, clock=self.now)
        try:
            self.audit = PaperJournal(self.ledger, {s: q.price for s, q in self.quotes.items()})
            self.account = self.ledger.snapshot()
            self._validate_account(self.account)
            self._stamp = self._data_version()
            self._check_statement()
            if not self.locked:
                self._rollover()
        except BaseException:
            self.ledger.close()
            raise

    @property
    def locked(self):
        return bool(self.audit.reason)

    @property
    def fee_bps(self):
        return COMMISSION_BPS if self.audit.costs else 0

    @property
    def tax_bps(self):
        return SALE_TAX_BPS if self.audit.costs else 0

    def _data_version(self):
        return self.ledger.db.execute("PRAGMA data_version").fetchone()[0]

    def _validate_account(self, account):
        symbols = set(account["positions"]) | {o["symbol"] for o in account["open_orders"]}
        prices = self.audit.prices
        if (not isinstance(prices, dict) or prices.keys() != self.quotes.keys()
                or symbols.difference(prices)
                or any(type(p) is not int or not 0 < p <= 100_000_000 for p in prices.values())):
            raise sqlite3.DatabaseError("모의 계좌와 시세 목록이 일치하지 않습니다.")

    def close(self):
        self.stop()
        self.ledger.close()

    def _buyable(self, symbol):
        s = self.account
        orders = [o for o in s["open_orders"] if o["symbol"] == symbol]
        if any(o["action"] == "sell" or o["owner"] == "external" or o["status"] != "OPEN"
               for o in orders):
            return 0
        room = CAP - s["positions"].get(symbol, 0) - sum(o["remaining"] for o in orders)
        for qty in range(room, 0, -1):
            gross = self.audit.prices[symbol] * qty
            if gross + gross * self.fee_bps // 10_000 <= s["available"]:
                return qty
        return 0

    def state(self):
        s = self.account
        buying = {o["symbol"] for o in s["open_orders"] if o["action"] == "buy"}
        assets = [dict(symbol=k, name=q.name, price=self.audit.prices[k], cap=CAP,
                       held=s["positions"].get(k, 0), cost=s["cost_basis"].get(k, 0),
                       buyable=self._buyable(k), sellable=0 if k in buying else s["sellable"].get(k, 0))
                  for k, q in self.quotes.items()]
        equity = s["cash"] + sum(row["held"] * row["price"] for row in assets)
        plan, roles, _ = watch(s, (), (), len(self.quotes))
        p = self.pending
        public = None if p is None else dict(symbol=p.symbol, action=p.action, qty=p.qty, due_at=p.due_at)
        fields = ("cash", "available", "reserved", "realized", "initial_cash", "fees", "count",
                  "receipts", "day", "previous_close", "daily_flow", "net_flow", "daily_fees",
                  "daily_taxes", "taxes", "withdrawable", "unsettled", "settlements", "movements",
                  "daily", "open_orders")
        return dict(self.modes.snapshot(), revision=self.revision, review=self.review,
                    pending=public, notice=self.notice, tray=self.tray, exiting=self.exiting,
                    storage=self.storage, assets=assets, equity=equity, events=self.audit.recent(),
                    soi=dict(plan, roles=roles),
                    fee_bps=self.fee_bps, tax_bps=self.tax_bps, locked=self.locked,
                    reason=self.audit.reason, day_profit=equity-s["previous_close"]-s["daily_flow"],
                    profit=equity-s["initial_cash"]-s["net_flow"], **{k: s[k] for k in fields})

    def stop(self, reason=""):
        if self.pending:
            reason = (reason + " " if reason else "") + "대기 중인 모의 주문을 취소했습니다."
        self.pending = None
        self.notice = reason
        self.monitor.pause()
        self.modes.set_mode("off")

    def _lock(self, reason):
        self.stop(reason)
        self.audit.mark(reason)
        self.revision += 1

    def _check_statement(self, *, acknowledge=False):
        """Never turn an unknown response into a retry, even on a clean restart."""
        try:
            pending = self.audit.verify()
            if pending and not acknowledge:
                self._lock("주문 결과 미확인 · 원장을 대조한 뒤 거래를 다시 켜세요.")
                return False
            if acknowledge:
                for key in sorted(pending):
                    self._record("confirm", dict(request_id=key, verified=True), "미확인 주문 접수 확인")
                if pending:
                    self.audit.verify()
                self.audit.mark("")
            return True
        except (ValueError, TypeError, KeyError, IndexError, OverflowError):
            self._lock("모의 거래 기록과 계좌가 일치하지 않습니다. 원장을 확인하세요.")
            return False

    def _record(self, method, payload, message, approval=None):
        allowed = None
        if approval is not None:
            def allowed():
                return self._permitted(approval, payload.get("symbol"))
        self.account = self.audit.execute(
            method, payload, message=message, version=self.account["version"],
            approval=vars(approval) if approval else None, allowed=allowed)
        self.notice = message

    def _advance_day(self, day=None):
        self.stop()
        if not self._check_statement():
            return
        self._record("advance_day", dict(prices=self.audit.prices, to_day=day), "모의 거래일 마감")
        if self._check_statement():
            self.notice = self.account["day"] + " · 잔고 및 결제 대조 완료. 모의투자를 다시 켜세요."
            self.audit.log("정산", self.notice)

    def _rollover(self):
        today = self.now().astimezone(KST).date()
        if not self.locked and today.weekday() < 5 and today.isoformat() > self.account["day"]:
            self._advance_day(today.isoformat())
            self.revision += 1

    def refresh(self):
        # Other local writers cannot silently change this session's order permissions.
        stamp = self._data_version()
        head = self.ledger.db.execute("SELECT version, account_id FROM account WHERE id=1").fetchone()
        if head is None:
            raise sqlite3.DatabaseError("계좌가 누락됐습니다.")
        if (stamp != self._stamp or head["version"] != self.account["version"]
                or head["account_id"] != self.account["account_id"]):
            self.audit.read_config()
            self.account = self.ledger.snapshot()
            self._validate_account(self.account)
            self._stamp = stamp
            self.stop("다른 실행 환경에서 계좌가 변경되어 거래를 중지했습니다.")
            self._check_statement()
            self.revision += 1
        self._rollover()

    def tick(self):
        """Heartbeat comes from the engine after its storage check, never from the UI."""
        if not self.modes.can_trade("paper"):
            self._rollover()
            return
        self.refresh()
        if not self.modes.can_trade("paper"):
            return
        self.monitor.heartbeat()
        if not all(self.monitor.can_send(s, self.monitor.generation) for s in self.quotes):
            self.stop("엔진 허가가 만료되어 거래를 중지했습니다.")
            self.audit.log("중지", self.notice)
            self.revision += 1
            return
        intent = self.pending
        if intent and self.clock() >= intent.due:
            self.pending = None
            self.revision += 1
            try:
                self._submit(intent, "delayed")
            except ValueError as exc:
                self.notice = "지연 주문 미체결 · " + str(exc)
                self.audit.log("보류", self.notice, approval=vars(intent.approval))

    def _approval(self, due=None):
        self.decision += 1
        a = self.account
        return Approval(a["account_id"], a["day"], self.run_id, self.decision, a["version"],
                        self.audit.recipe, self.monitor.generation, self.modes.generation,
                        self.modes.mode, (self.clock() if due is None else due) + ORDER_TTL)

    def _permitted(self, approval, symbol):
        return (not self.locked and not self.interrupt.is_set()
                and approval.mode == "paper" and self.modes.can_trade("paper")
                and approval.mode_generation == self.modes.generation
                and approval.generation == self.monitor.generation
                and approval.run_id == self.run_id and approval.decision == self.decision
                and approval.account_id == self.account["account_id"]
                and approval.day == self.account["day"] and approval.version == self.account["version"]
                and approval.recipe == self.audit.recipe and self.clock() < approval.deadline
                and all(self.monitor.can_send(k, approval.generation)
                        for k in ([symbol] if symbol else self.quotes)))

    def _symbol(self, symbol):
        if not isinstance(symbol, str) or symbol not in self.quotes:
            raise ValueError("목록에 있는 종목을 선택하세요.")
        return symbol

    def _order(self, action, symbol, qty, *, delay=0, staged=False, side=None):
        self._symbol(symbol)
        _quantity(qty)
        if (type(delay) is not int or delay not in (0, DELAY) or type(staged) is not bool
                or (staged and delay)):
            raise ValueError("주문 체결 방식을 확인하세요.")
        kind = action if action in ("unknown", "external") else (
            "delayed" if delay else "staged" if staged else "instant")
        direction = action if side is None else side
        if direction not in ("buy", "sell"):
            raise ValueError("주문 방향을 확인하세요.")
        if any(o["symbol"] == symbol and (o["owner"] == "external" or o["status"] != "OPEN")
               for o in self.account["open_orders"]):
            raise ValueError("외부 주문 또는 취소 대기 주문이 남아 있습니다.")
        due = self.clock() + delay
        approval = self._approval(due)
        key = f"{self.run_id}-{self.decision}"
        intent = PaperIntent(direction, symbol, qty, due,
                             (self.now() + timedelta(seconds=delay)).isoformat(), key, approval)
        if delay:
            if direction == "buy" and qty > self._buyable(symbol):
                raise ValueError("매수 가능 수량을 초과했습니다.")
            if direction == "sell" and (qty > self.account["sellable"].get(symbol, 0)
                    or any(o["symbol"] == symbol and o["action"] == "buy" for o in self.account["open_orders"])):
                raise ValueError("매도 가능 수량을 확인하세요.")
            self.notice = "30초 뒤 한 번 주문합니다. 실행 직전에 잔고와 허가를 다시 확인합니다."
            self.audit.log("예약", f"{symbol} {qty}주 · " + self.notice, approval=vars(approval))
            self.pending = intent
        else:
            self._submit(intent, kind)

    def _submit(self, intent, kind):
        if self.clock() < intent.due or not self._permitted(intent.approval, intent.symbol):
            raise ValueError("모의 주문 허가가 만료되거나 변경됐습니다.")
        price = self.audit.prices[intent.symbol]
        payload = dict(symbol=intent.symbol, action=intent.action, qty=intent.qty, price=price,
                       request_id=intent.request_id, cap=CAP, fee_bps=self.fee_bps,
                       tax_bps=self.tax_bps, owner="external" if kind == "external" else "strategy")
        side = "매수" if intent.action == "buy" else "매도"
        label = f"{intent.symbol} {intent.qty}주 모의 {side}"
        if kind in ("instant", "delayed"):
            message = ("예약 " if kind == "delayed" else "") + label + f" 체결 · {price * intent.qty:,}원"
            self._record("trade", payload, message, intent.approval)
        else:
            payload["unknown"] = kind == "unknown"
            message = ("외부 " if kind == "external" else "") + label + " 접수 · 미체결"
            self._record("reserve", payload, message, intent.approval)
            if kind == "unknown":
                self._lock("주문 결과 미확인 · 재전송하지 않고 대조를 기다립니다.")

    def _update_order(self, action, request_id, qty=None):
        order = next((o for o in self.account["open_orders"] if o["request_id"] == request_id), None)
        if not order:
            raise ValueError("대기 중인 주문을 확인하세요.")
        approval = self._approval()
        symbol = order["symbol"]
        payload = dict(request_id=request_id)
        if action == "fill":
            _quantity(qty)
            payload.update(qty=qty, price=self.audit.prices[symbol],
                           fill_id=f"{self.run_id}-{self.decision}")
            message = f"{symbol} {qty}주 체결 · 잔량 {order['remaining'] - qty}주"
            self._record("fill", payload, message, approval)
            return
        if order["owner"] != "strategy":
            raise ValueError("외부 모의 주문은 직접 취소할 수 없습니다.")
        if action == "request_cancel" and order["status"] == "OPEN":
            self._record("request_cancel", payload, f"{symbol} 취소 요청 · 확인 전까지 예약 유지", approval)
        elif action == "confirm_cancel" and order["status"] == "CANCELLING":
            self._record("cancel", payload, f"{symbol} 잔량 {order['remaining']}주 취소 확정", approval)
        else:
            raise ValueError("취소 요청과 확인 순서를 확인하세요.")

    def _configure(self, action, args):
        prices = self.audit.prices.copy()
        enabled = self.audit.costs
        if action == "costs":
            enabled = args["enabled"]
            if type(enabled) is not bool:
                raise ValueError("비용 설정을 확인하세요.")
            message = "새 모의 주문에 예시 비용 적용" if enabled else "새 모의 주문의 예시 비용 해제"
        else:
            symbol = self._symbol(args["symbol"])
            price = args["price"]
            if type(price) is not int or not 1 <= price <= 100_000_000:
                raise ValueError("모의 시세는 1원부터 1억 원까지 정수로 입력하세요.")
            prices[symbol] = price
            message = f"{symbol} 모의 시세 변경 · {price:,}원"
        self.audit.configure(prices, enabled, message)
        self.notice = message

    def _dispatch(self, action, args):
        if action in ("off", "exit"):
            self.stop()
            self.review = False
            self.exiting = action == "exit"
            self.audit.log("종료" if self.exiting else "중지", self.notice or "사용자 요청으로 거래 중지")
            return
        if action == "live":
            self.modes.set_mode("live")  # This build has no live execution capability.
            return
        if self.pending and action != "cancel":
            raise ValueError("대기 중인 모의 주문을 먼저 취소하세요.")
        if action == "reconcile":
            self.stop()
            self.review = False
            if not self._check_statement(acknowledge=True):
                raise ValueError(self.audit.reason)
            self.notice = "주문·체결·잔고 대조 완료 · 거래를 다시 켜세요."
            self._rollover()
            return
        if self.locked:
            raise ValueError(self.audit.reason)
        if self.review:
            raise ValueError("실전 준비 화면을 먼저 닫으세요.")
        if action == "review":
            if self.modes.mode != "off":
                raise ValueError("모의투자를 먼저 끄세요.")
            self.review = True
            self.notice = ""
        elif action == "paper":
            if not self.modes.can_trade("paper"):
                if not self._check_statement():
                    raise ValueError(self.audit.reason)
                self.monitor.heartbeat()
                if self.interrupt.is_set() or not self.monitor.resume():
                    raise ValueError("운영 허가를 확인하세요.")
                self.modes.set_mode("paper")
                self.notice = ""
                self.audit.log("모의", "사용자가 모의투자를 켰습니다.")
        elif action in ("quote", "costs"):
            self._configure(action, args)
        elif action == "cash":
            amount = args["amount"]
            if type(amount) is not int or not 0 < abs(amount) <= 1_000_000_000:
                raise ValueError("모의 입출금액은 1원부터 10억 원까지 정수로 입력하세요.")
            text = "입금" if amount > 0 else "출금"
            self._record("move_cash", dict(amount=amount, request_id=secrets.token_hex(16)),
                         f"모의 {text} {abs(amount):,}원")
        elif action == "next_day":
            self._advance_day()
        elif action == "cancel":
            if self.pending is None:
                raise ValueError("취소할 대기 주문이 없습니다.")
            self.pending = None
            self.notice = "대기 중인 모의 주문을 취소했습니다."
            self.audit.log("예약 취소", self.notice)
        elif not self.modes.can_trade("paper"):
            raise ValueError("모의투자를 켠 뒤 주문할 수 있습니다.")
        elif action in ("buy", "sell", "unknown", "external"):
            self._order(action, **args)
        elif action in ("fill", "request_cancel", "confirm_cancel"):
            self._update_order(action, **args)
        else:
            raise ValueError("등록되지 않은 요청입니다.")

    def command(self, action, revision, **args):
        if self.exiting or type(revision) is not int or revision != self.revision:
            raise ValueError("상태가 변경됐습니다. 최신 상태를 확인하세요.")
        check_fields(action, args)
        if action in DEMOS:
            return dict(state=self.state(), demo=DEMOS[action]())
        try:
            self._dispatch(action, args)
        except ValueError as exc:
            self.audit.log("보류", str(exc))
            raise
        self.revision += 1
        return dict(state=self.state())
