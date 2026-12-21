"""One explicit market context capture at a time. No account, order or model client."""
from datetime import UTC, datetime, timedelta
from threading import Event, RLock, Thread
import time
from uuid import uuid4

from app.argos_context_store import ContextStore,market,check,instant
from app.argos_keys import KeyErrorLocal
from app.argos_modules import load

PUBLIC = "ecb"
DOMESTIC = "kiwoom-kr"
GLOBAL = load("data.global_indices")
ADAPTERS = {DOMESTIC:load("data.kr_indices").KRIndices, "kiwoom-etf":load("data.kiwoom_us").KiwoomUS,
            "alpaca-etf":load("data.alpaca_us").AlpacaUS,"alpaca-index":GLOBAL.AlpacaIndices}
MESSAGES = dict(tls="공급자 인증서 검증에 실패했습니다.",auth="모의 키와 허용 IP를 확인하세요.",
                rate="조회 제한입니다. 잠시 후 다시 시도하세요.",network="자료 제공처에 연결하지 못했습니다.",
                closed="정규장 밖입니다.",timeout="시세 응답 시간이 초과됐습니다.",
                pagination="연속 조회가 완전하지 않습니다.",exchange="종목 거래소를 확인하지 못했습니다.",
                subscription="시세 구독 또는 사용 권한을 확인하세요.",dependency="실시간 모듈을 확인하세요.")


def now():
    return datetime.now(UTC)


class Busy(Exception):
    pass


class MarketContext:
    def __init__(self,scope,ledger,feed,us):
        self.store = ContextStore(scope,ledger)
        self.feed,self.us = feed,us
        self.lock = RLock()
        self.stop_event = Event()
        self.thread = None
        self.closed = False
        self.active = "idle"
        self.message = self.error = ""
        self.revision = 0
        self.preview = {}
        self.next_request = {}

    def _vault(self,source):
        if source==DOMESTIC:
            return self.feed.vault
        return self.us.vaults[source.split("-")[0]]

    def _enabled(self,source):
        try:
            return self.us.enabled and (source==PUBLIC or bool(self._vault(source).exists()))
        except (OSError,KeyErrorLocal):
            return False

    def state(self):
        with self.lock:
            stamp = now()
            choices = []
            for source,(label,names,actions) in market.SOURCES.items():
                if source in ("demo","csv"):
                    continue
                opened,day = market.clock(source,stamp)
                choices.append(dict(source=source,label=label,enabled=self._enabled(source),actions=list(actions),
                                    items=[dict(code=k,name=v) for k,v in names.items()],open=opened,day=day))
            live = [dict(q,stale=not market.fresh(q,stamp)) for q in self.preview.values()]
            rows = [r for r in self.store.rows(stamp) if (r["source"],r["code"],r["interval"]) not in self.preview]
            return dict(choices=choices,rows=live+rows,asof=stamp.isoformat(),revision=self.revision,
                        active=self.active,busy=self.active!="idle",message=self.message,error=self.error,
                        order_enabled=False)

    def _guard(self):
        return not self.closed and not self.stop_event.is_set()

    def command(self,body):
        check(type(body) is dict and type(body.get("action")) is str and type(body.get("revision")) is int)
        action = body["action"]
        required = {"action","revision"}
        if action=="import":
            required.update(("csv","confirmed"))
        elif action in ("daily","current","history","stream"):
            required.update(("source","codes","confirmed"))
            if action=="stream" and "seconds" in body:
                check(type(body["seconds"]) is int and 1<=body["seconds"]<=60)
                required.add("seconds")
            if action in ("history","daily"):
                required.add("day")
        else:
            check(action in ("demo","stop"))
        check(set(body)==required and body.get("confirmed",True) is True)
        with self.lock:
            if self.closed or body["revision"]!=self.revision:
                raise Busy("시장 환경을 새로 확인하세요.")
            if action=="stop":
                self.stop()
                return
            if self.active!="idle":
                raise Busy("이미 수집 중입니다.")
            self.stop_event.clear()
            stamp = now()
            if action in ("demo","import"):
                if action=="import":
                    groups = market.import_daily(body["csv"],stamp)
                    batches = [market.series("csv",code,action,points,stamp) for code,points in groups.items()]
                else:
                    batches = market.demo(stamp)
                self.store.save(batches,self._guard)
                self.message = "합성 예제를 저장했습니다." if action=="demo" else "일별 CSV를 저장했습니다."
            else:
                self._start(action,body,stamp)
            self.error = ""
            self.revision += 1

    def _start(self,action,body,stamp):
        source,codes = body["source"],body["codes"]
        check(type(source) is str and source in market.SOURCES and action in market.SOURCES[source][2])
        check(type(codes) is list and 1 <= len(codes) <= 3 and all(type(c) is str for c in codes)
              and len(set(codes))==len(codes))
        for code in codes:
            market.identity(source,code)
        opened,latest = market.clock(source,stamp)
        if action=="stream" and not opened:
            raise Busy("실시간 관찰은 해당 시장의 정규장에만 가능합니다.")
        if action in ("history","daily"):
            day = body["day"]
            d = market.day_value(day)
            check(day<=latest)
            if source==PUBLIC:
                check((market.day_value(latest)-d).days<=45)
            else:
                check(market.kr_session(day) if source==DOMESTIC else market.sessions.session(day))
        if not self._enabled(source):
            raise Busy("Windows 기본 프로필과 모의 키 등록을 확인하세요.")
        if source==DOMESTIC:
            with self.feed.lock:
                if self.feed.closed or self.feed.active!="idle" or self.feed.backfill:
                    raise Busy("먼저 국내 모의 연결 작업을 마치세요.")
                self.feed.backfill = True
        elif source!=PUBLIC:
            with self.us.lock:
                if self.us.closed or self.us.active!="idle" or self.us.context_busy:
                    raise Busy("먼저 미국 모의 연결 작업을 마치세요.")
                self.us.context_busy = True
        self.seconds = body.get("seconds",60)
        self.active = action
        self.message = "시장 환경을 수집하고 있습니다."
        try:
            self.thread = Thread(target=self._work,args=(source,tuple(codes),action,body.get("day")),
                                 daemon=True,name="market-context")
            self.thread.start()
        except RuntimeError:
            self._release(source)
            self.active = "idle"
            raise Busy("수집을 시작하지 못했습니다.") from None

    def _release(self,source):
        if source==DOMESTIC:
            with self.feed.lock:
                self.feed.backfill = False
        elif source!=PUBLIC:
            with self.us.lock:
                self.us.context_busy = False

    def _stream(self,client,source,codes):
        pending = {code:[] for code in codes}
        ids = {code:uuid4().hex for code in codes}

        def capture(code,event):
            if event.get("kind")=="quote" or not self._guard():
                return
            check(code in pending)
            stamp = now()
            point = market.quote(source,code,event,stamp)
            rows = pending[code]
            if rows and instant(rows[-1]["at"])>instant(point["at"]):
                return
            if rows and rows[-1]["at"]==point["at"] and source==DOMESTIC:
                # Keep the previously observable version until the breadth event actually arrives.
                if rows[-1].get("advances") is not None and point.get("advances") is None:
                    return
            check(len(rows)<20000)
            rows.append(point)
            with self.lock:
                preview = market.summary(dict(source=source,code=code,interval="tick",action="stream",
                                              points=[point]),ids[code])
                self.preview[source,code,"tick"] = dict(preview,count=len(rows),exportable=False)

        if source.endswith("-etf"):
            client.stream(codes,self.seconds,lambda event:capture(event["symbol"],event))
        else:
            client.stream(codes,self.seconds,capture)
        check(all(pending.values()))
        return [market.series(source,c,"stream",rows,now()) for c,rows in pending.items()]

    def _collect(self,source,codes,action,day):
        if source==PUBLIC:
            data = GLOBAL.daily("USDKRW",day,guard=self._guard)
            stamp = now()
            daily = [market.daily_point("USDKRW",r["day"],r["price"],stamp) for r in data]
            return [market.series(source,"USDKRW",action,daily,stamp)]
        def permitted():
            return self._guard() and (action!="stream" or market.clock(source,now())[0])
        provider = source.split("-")[0]
        pause = max(0,self.next_request.get(provider,0)-time.monotonic())
        if pause:
            self.stop_event.wait(pause)
        check(permitted())
        key,secret = self._vault(source).read()[:2]
        client = ADAPTERS[source](key,secret,guard=permitted)
        if action=="stream":
            return self._stream(client,source,codes)
        batches = []
        for code in codes:
            check(permitted())
            if action=="current":
                raw = client.current(code)
                stamp = now()
                points = [market.quote(source,code,raw,stamp)]
            else:
                raw = client.bars(code,day)
                stamp = now()
                points = market.minute_points(source,code,day,raw,stamp)
            batches.append(market.series(source,code,action,points,stamp))
        return batches

    def _work(self,source,codes,action,day):
        error = ""
        try:
            batches = self._collect(source,codes,action,day)
            self.store.save(batches,self._guard)
            count = sum(len(b["points"]) for b in batches)
            message = f"{len(batches)}개 항목 · {count:,}건 저장 완료"
        except Exception as exc:
            message = ""
            code = getattr(exc,"code",None)
            error = MESSAGES.get(code,"응답과 수집 범위를 확인하세요. 이번 요청의 자료는 저장하지 않았습니다.")
            if source=="alpaca-index" and code=="subscription":
                error = "Alpaca 지수 구독 권한이 부족합니다. 원하면 추종 ETF를 별도로 선택하세요."
        finally:
            self._release(source)
            with self.lock:
                self.next_request[source.split("-")[0]] = time.monotonic()+1.1
                self.preview.clear()
                if self.stop_event.is_set():
                    message,error = "수집을 중지했습니다.",""
                self.message,self.error = message,error
                self.active = "idle"
                self.revision += 1

    def stop(self):
        self.stop_event.set()
        with self.lock:
            self.preview.clear()
            self.revision += 1

    def close(self):
        self.closed = True
        self.stop()
        if self.thread and self.thread.is_alive():
            self.thread.join(2)
        self.store.close()
