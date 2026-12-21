"""US paper accounts and quotes. No trading commands, persistent balances, or auto-resume."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import re
from threading import Event, RLock, Thread
import time

from app.argos_keys import KeyErrorLocal
from app.argos_modules import load
from app.argos_us_keys import USKeys
from app.argos_us_store import Archive, book, sessions


SOURCES = sessions.SOURCES
ADAPTERS = {"kiwoom":load("data.kiwoom_us").KiwoomUS, "alpaca":load("data.alpaca_us").AlpacaUS}
fees = load("trading.us_fees")
FIELDS = dict(paste="provider", delete="provider", show="", stop="", clear="",
              watch="symbols", fx="rate fee_bps", fees="price qty kiwoom alpaca",
              balance="provider suffix confirmed", history="provider day confirmed",
              stream="provider confirmed")
ERRORS = dict(auth="모의 키와 허용 IP를 확인하세요.", rate="조회 제한입니다. 잠시 후 다시 시도하세요.",
              account_mismatch="등록 계좌와 모의 계좌가 다릅니다.", closed="미국 정규장 밖입니다.",
              exchange="종목의 거래소를 확인할 수 없습니다.", timeout="응답 시간이 초과됐습니다.",
              dependency="실시간 수신 모듈을 확인하세요.", network="모의 서버와 연결할 수 없습니다.",
              account="모의 잔고를 확인할 수 없습니다.", pagination="연속 조회가 완전하지 않습니다.")


class Conflict(Exception):
    """Only fixed messages may cross the HTTP boundary."""


def now():
    return datetime.now(UTC)


def check(ok):
    if not ok:
        raise ValueError


def targets(provider):
    return SOURCES if provider == "both" else (provider,)


def comparison(archive, settings):
    bars, pairs = [], []
    if settings["day"]:
        for symbol in settings["symbols"]:
            batches = [archive.read(p,symbol,settings["day"]) for p in SOURCES]
            bars.extend(sessions.summary(batch) for batch in batches if batch)
            if all(batches) and (gap := sessions.compare(*batches)):
                gap["reference_price"] = next(x["close"] for x in reversed(batches[0]) if x["at"] == gap["at"])
                pairs.append(gap)
    return bars,pairs


class USDesk:
    def __init__(self, scope, ledger_id, default_profile, *, vaults=None, adapters=None):
        self.archive = Archive(scope, ledger_id)
        self.alias = scope.account
        self.vaults = vaults or {p:USKeys(scope.db,p) for p in SOURCES}
        self.enabled = default_profile and all(v.enabled for v in self.vaults.values())
        self.adapters = adapters or ADAPTERS
        self.lock = RLock()
        self.cancel = Event()
        self.thread = self.provider = self.cache = None
        self.active = "idle"
        self.closed = False
        self.context_busy = False
        self.revision = 0
        self.accounts = dict.fromkeys(SOURCES)
        self.expires = {}
        self.versions = {}
        self.account_bindings = {}
        self.events = {}
        self.cooldown = {}
        self.message = self.error = ""
        self.fees = None

    def _version(self, p):
        try:
            return self.enabled and self.vaults[p].version()
        except (KeyErrorLocal, OSError):
            return False

    def state(self, domestic=None):
        with self.lock:
            settings = self.archive.load()
            if self.cache is None:
                self.cache = comparison(self.archive, settings)
            bars,pairs = self.cache
            stamp = now()
            market, latest = sessions.market_state(stamp)
            versions = {p:self._version(p) for p in SOURCES}
            registered = {p:bool(versions[p]) for p in SOURCES}
            for p in SOURCES:
                if (not registered[p] or versions[p] != self.versions.get(p)
                        or time.monotonic() >= self.expires.get(p,0)):
                    self.accounts[p] = None
            quotes = []
            for (p,symbol),kinds in sorted(self.events.items()):
                last = max(row["at"] for row in kinds.values())
                current = {k:r for k,r in kinds.items()
                           if r["at"] == last or 0 <= (stamp-sessions.instant(r["at"])).total_seconds() <= 5}
                quote = current.get("quote",{})
                age = (stamp-sessions.instant(last)).total_seconds()
                quotes.append(dict(provider=p,symbol=symbol,at=last,stale=not 0 <= age <= 5 or not market["open"],
                                   price=current.get("trade",{}).get("price"),bid=quote.get("bid"),ask=quote.get("ask")))
            return dict(revision=self.revision, enabled=self.enabled, registered=registered,
                        active=self.active,busy=self.active!="idle",message=self.message,error=self.error,
                        symbols=settings["symbols"],day=settings["day"] or latest or market["day"],latest=latest,
                        market=market,fx=settings["fx"],accounts=self.accounts.copy(),fees=self.fees,
                        total=book.totals(self.accounts,settings["fx"],domestic),
                        bars=bars,comparisons=pairs,quotes=quotes,order_enabled=False)

    def export(self, provider, symbol, day):
        with self.lock:
            check(provider in SOURCES and sessions.session(day))
            sessions.identity("US",symbol)
            self.archive.load()
            return self.archive.export(provider,symbol,day)

    def command(self, body):
        check(type(body) is dict and type(body.get("action")) is str)
        action = body["action"]
        check(action in FIELDS and set(body) == {"action","revision",*FIELDS[action].split()}
              and type(body["revision"]) is int)
        with self.lock:
            if self.closed or body["revision"] != self.revision:
                raise Conflict("미국 모의 화면을 새로 확인하세요.")
            if action == "stop":
                self.stop()
                return
            if action == "show" and self.active == "paste":
                self.vaults[self.provider].show_paste()
                return
            if self.active != "idle" or action == "show":
                raise Conflict("현재 작업을 확인하세요.")
            settings = self.archive.load()
            if action == "watch":
                self.archive.commit(dict(settings,symbols=sessions.watch(body["symbols"])))
                self.events.clear()
                self.cache = None
                self.fees = None
            elif action == "fx":
                fx = book.convert(body["rate"],body["fee_bps"],now().isoformat())
                self.archive.commit(dict(settings,fx=fx))
            elif action == "fees":
                self.fees = fees.calculate(body["price"],body["qty"],body["kiwoom"],body["alpaca"])
            elif action == "clear":
                self.accounts = dict.fromkeys(SOURCES)
                self.events.clear()
                self.fees = None
            else:
                self._start(action, body, settings)
            self.revision += 1
            self.error = ""
            self.message = "요청을 처리하고 있습니다." if self.active != "idle" else "화면에 반영했습니다."

    def _start(self, action, body, settings):
        if self.context_busy:
            raise Conflict("먼저 미국 시장 환경 수집을 마치세요.")
        p = body["provider"]
        check(p in SOURCES or (p == "both" and action in ("history","stream")))
        if not self.enabled:
            raise Conflict("Windows 기본 프로필에서만 연결할 수 있습니다.")
        if action != "paste" and not all(self._version(k) for k in targets(p)):
            raise Conflict("선택한 모의 키를 등록하세요.")
        if action not in ("paste","delete"):
            check(body["confirmed"] is True)
            market, latest = sessions.market_state(now())
            if action == "history":
                day = body["day"]
                check(sessions.session(day) and day <= latest)
            if action == "stream" and not market["open"]:
                raise Conflict("미국 정규장에만 관찰할 수 있습니다.")
            if action == "balance":
                check(type(body["suffix"]) is str and re.fullmatch("[A-Z0-9]{4}",body["suffix"]))
        if action in ("balance","paste","delete"):
            self.accounts[p] = None
        if action in ("stream","paste","delete"):
            self.events.clear()
        self.active,self.provider = action,p
        self.cancel.clear()
        self.thread = Thread(target=self._work,args=(action,p,body,settings,self.archive.version),daemon=True,name="us-paper")
        try:
            self.thread.start()
        except RuntimeError:
            self.active = "idle"
            raise Conflict("조회 작업을 시작할 수 없습니다.") from None

    def _guard(self):
        return not self.closed and not self.cancel.is_set()

    def _client(self, p, suffix=None, guard=None):
        delay = self.cooldown.get(p,0) - time.monotonic()
        if delay > 0:
            self.cancel.wait(delay)
        check(self._guard())
        key,secret,registered = self.vaults[p].read()
        if suffix is not None and suffix != registered:
            raise Conflict(ERRORS["account_mismatch"])
        return self.adapters[p](key,secret,guard=guard or self._guard)

    def _capture(self, p, symbols, event):
        symbol,kind = event["symbol"],event["kind"]
        check(symbol in symbols and kind in ("trade","quote"))
        at = sessions.instant(event["at"])
        fields = ("price",) if kind=="trade" else ("bid","ask")
        values = {k:sessions.amount(event[k]) for k in fields}
        stamp = now()
        bounds = sessions.session(sessions.market_state(stamp)[0]["day"])
        if not bounds or not bounds[0] <= at < bounds[1] or (at-stamp).total_seconds() > 1:
            return
        with self.lock:
            if self._guard():
                row = self.events.setdefault((p,symbol),{})
                if kind not in row or sessions.instant(row[kind]["at"]) <= at:
                    row[kind] = dict(at=at.isoformat(timespec="microseconds"),**values)

    def _observe(self, providers, symbols):
        failed = Event()
        market = sessions.market_state(now())[0]
        if not market["open"]:
            raise Conflict(ERRORS["closed"])
        start,end = sessions.session(market["day"])
        deadline = time.monotonic()+60

        def remaining():
            return min(deadline-time.monotonic(),(end-now()).total_seconds())

        def allowed():
            return self._guard() and not failed.is_set() and start <= now() and remaining() > 0

        def stream(p):
            try:
                client = self._client(p,guard=allowed)
                seconds = remaining()
                if seconds > 0 and allowed():
                    client.stream(symbols,seconds,lambda e:self._capture(p,symbols,e) if allowed() else None)
            except Exception as exc:
                if remaining() <= 0 and getattr(exc,"code",None) in ("cancelled","guard","closed"):
                    return
                failed.set()
                raise
        with ThreadPoolExecutor(max_workers=len(providers)) as pool:
            futures = [pool.submit(stream,p) for p in providers]
            for f in futures:
                f.result()
        return "관찰 종료 · 수신 내역을 확인하세요." if self.events else "관찰 종료 · 수신한 시세가 없습니다."

    def _work(self, action, p, body, settings, version):
        message,error = "모의 조회를 완료했습니다.",""
        try:
            check(self._guard())
            if action == "paste":
                self.vaults[p].paste(self.cancel,self.alias)
                message = "Windows에 모의 키를 저장했습니다."
            elif action == "delete":
                self.vaults[p].delete()
                message = "이 공급자의 모의 키를 삭제했습니다."
            elif action == "balance":
                written = self._version(p)
                suffix = body["suffix"]
                raw = self._client(p,suffix).account(expected_suffix=suffix)
                projection = book.snapshot(p,raw,suffix,now().isoformat())
                with self.lock:
                    check(self._guard() and written and written == self._version(p))
                    self.versions[p] = written
                    self.account_bindings[p] = load("controller.scope").fingerprint(
                        self.archive.binding, p, raw["account"], written)
                    self.accounts[p] = projection
                    self.expires[p] = time.monotonic()+300
            elif action == "history":
                batches = []
                for vendor in targets(p):
                    client = self._client(vendor)
                    for symbol in settings["symbols"]:
                        raw = client.bars(symbol,body["day"])
                        batches.append(sessions.normalize(vendor,symbol,body["day"],raw))
                with self.lock:
                    check(self._guard())
                    self.archive.commit(dict(settings,day=body["day"]),batches,self._guard,version)
                    self.cache = self.fees = None
                message = "정규장 1분봉을 출처별로 저장했습니다."
            elif action == "stream":
                message = self._observe(targets(p),settings["symbols"])
        except Conflict as exc:
            error = str(exc)
        except KeyErrorLocal:
            error = "Windows 모의 키 등록을 취소했거나 저장소를 확인할 수 없습니다."
        except Exception as exc:
            error = ERRORS.get(getattr(exc,"code",None),"모의 응답 또는 기존 저장 자료를 확인하세요.")
        finally:
            with self.lock:
                if action in ("balance","history","stream"):
                    for vendor in targets(p):
                        self.cooldown[vendor] = time.monotonic()+1.1
                if self.cancel.is_set():
                    message,error = "작업을 중지했습니다.",""
                if error and action == "stream":
                    self.events.clear()
                self.message,self.error = "" if error else message,error
                self.active,self.provider = "idle",None
                self.revision += 1

    def stop(self):
        self.cancel.set()
        with self.lock:
            self.accounts = dict.fromkeys(SOURCES)
            self.events.clear()
            self.revision += 1

    def close(self):
        self.closed = True
        self.stop()
        if self.thread and self.thread.is_alive():
            self.thread.join(2)
        self.archive.close()
