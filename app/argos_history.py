"""Historical prices for research. Local ingestion, explicit mock-only reads and immutable selection."""
from copy import deepcopy
from datetime import date
import re
import threading

from app import argos_history_kiwoom as kiwoom, argos_history_tape as tape
from app import argos_calendar as cal, argos_regular_tape as regular, argos_liquidity as liquidity
from app.argos_history_bulk import Bulk
from app.argos_history_store import Store, parse_csv
from app.argos_studio import _rid
from app.argos_keys import KeyErrorLocal
from argos_replay import _digest


def _require(ok, message="시세 버전과 요청 조건을 다시 확인하세요."):
    if not ok:
        raise ValueError(message)


def _day(s):
    try:
        return type(s) is str and date.fromisoformat(s).isoformat()==s
    except ValueError:
        return False


def engine(m):
    return regular if m.get("version") == regular.VERSION else tape


def check_market(m):
    """Only inert identifiers, dates and declared assumptions may enter the registration."""
    _require(type(m) is dict)
    source = engine(m)
    extras = {"calendar","interval_minutes","liquidity"} if source is regular else set()
    _require(set(m)==extras | {"id","source","basis","interval","symbols","start","end",
        "version","dates","day_digests","snapshot","execution","skipped_days","zero_minutes"})
    _require(_rid(m["id"]) and m["source"] in ("demo","csv","kiwoom_mock")
             and m["basis"]=="raw" and m["interval"]=="1m" and m["execution"]==source.EXECUTION
             and m["version"]==source.VERSION and _day(m["start"]) and _day(m["end"]))
    syms, dates, digests = m["symbols"],m["dates"],m["day_digests"]
    _require(type(syms) is list and 1<=len(syms)<=6 and all(type(s) is str and re.fullmatch("[0-9]{6}",s) for s in syms)
             and syms==sorted(set(syms)) and type(dates) is list and 4<=len(dates)<=1260
             and all(_day(d) and m["start"]<=d<=m["end"] for d in dates) and dates==sorted(set(dates))
             and type(digests) is list and len(digests)==len(dates)
             and all(type(x) is str and re.fullmatch("[0-9a-f]{64}",x) for x in [*digests,m["snapshot"]])
             and all(type(m[k]) is int and m[k]>=0 for k in ("skipped_days","zero_minutes")))
    if source is regular:
        _require(type(m["interval_minutes"]) is int and m["interval_minutes"] in regular.INTERVALS
                 and m["liquidity"] == liquidity.settings(m["liquidity"]))
        cal.check(m["calendar"])
        schedule = cal.plan(m["calendar"],symbols=syms,start=m["start"],end=m["end"])
        _require(not schedule["blocked"] and set(dates) <= {s["date"] for s in schedule["sessions"]}
                 and m["skipped_days"] == len(schedule["sessions"])-len(dates))


def subset(rows, market, n):
    """Do not forward unused symbols, late-session bars, gaps or holdout prices to the learner."""
    dates, symbols = set(market["dates"][:n]),set(market["symbols"])
    if engine(market) is regular:
        sessions = cal.plan(market["calendar"], symbols=market["symbols"],
                            start=market["start"], end=market["end"])["sessions"]
        windows = {s["date"]:s for s in sessions if s["date"] in dates}
        return [r for r in rows if r["date"] in windows and r["symbol"] in symbols
                and (windows[r["date"]]["start"] <= r["time"] < windows[r["date"]]["end"]
                     or r["time"] == windows[r["date"]]["end"] == "15:30")]
    return [r for r in rows if r["date"] in dates and r["symbol"] in symbols and "09:00"<=r["time"]<"09:55"]


def book_for(schedule, market, rows, final):
    check_market(market)
    n = len(market["dates"]) if final else schedule["final"]["test"][0]
    days = market["dates"][:n]
    source = engine(market)
    options = {}
    if source is regular:
        options = dict(compact=True, calendar=market["calendar"], execution=market["liquidity"],
                       interval_minutes=market["interval_minutes"])
        _require(len(subset(rows,market,n))==len(rows))
    else:
        _require(len(rows)==len(market["symbols"])*n*55)
    data = source.prepare(rows,symbols=market["symbols"],start=days[0],end=days[-1],**options)
    _require(data["dates"]==days and data["day_digests"]==market["day_digests"][:n],
             "등록한 날짜별 가격 지문과 입력 자료가 다릅니다.")
    return source.Sealed(schedule,data)


class History:
    def __init__(self, owner, feed):
        self.store = Store(owner)
        self.bulk = Bulk(self.store)
        self.jobs = None
        self.feed = feed
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self.thread = self.datasets = self.last = self.selection = self.quality = None
        self.active = "idle"
        self.closed = False
        self.revision = self.progress = 0
        self.error = self.message = ""

    def _load(self):
        if self.datasets is None:
            self.datasets = self.store.list()
        if self.jobs is None:
            self.jobs = self.bulk.list()

    def state(self):
        with self.lock:
            self._load()
            return deepcopy(dict(revision=self.revision,busy=self.active!="idle",active=self.active,
                datasets=self.datasets,jobs=self.jobs,last=self.last,selection=self.selection,quality=self.quality,
                progress=self.progress,error=self.error,message=self.message,order_enabled=False))

    def freeze(self,token):
        with self.lock:
            _require(self.active=="idle" and self.selection and _digest(self.selection)==token,
                     "자료 선택이 바뀌었습니다. 과거 시세에서 다시 검사하세요.")
            check_market(self.selection)
            return deepcopy(self.selection)

    def selected_rows(self,record,final):
        material=record["plan"]["market"]
        check_market(material)
        item=self.store.read(material["id"])
        _require(item["summary"]["digest"]==material["snapshot"])
        n=len(material["dates"]) if final else record["plan"]["schedule"]["final"]["test"][0]
        return subset(item["rows"],material,n)

    def export(self, rid):
        with self.lock:
            _require(_rid(rid) and self.active=="idle" and not self.closed)
        return self.store.export(rid)

    def _settings(self,body):
        action = body["action"]
        args = {k:v for k,v in body.items() if k not in ("action","revision")}
        if action=="bulk":
            return self.bulk.validate(args)
        if action=="prepare":
            options=args.pop("regular",None)
            _require(set(args)=={"dataset_id","symbols","start","end"} and _rid(args["dataset_id"]))
            info = next((d for d in self.datasets if d["id"]==args["dataset_id"]),None)
            symbols=args["symbols"]
            _require(info and info["interval"]=="1m" and info["basis"]=="raw",
                     "순차 검증에는 원주가 1분봉만 사용할 수 있습니다.")
            _require(type(symbols) is list and 1<=len(symbols)<=6 and all(type(s) is str and s in info["symbols"] for s in symbols)
                     and len(set(symbols))==len(symbols) and _day(args["start"]) and _day(args["end"])
                     and info["start"]<=args["start"]<=args["end"]<=info["end"])
            args["symbols"]=sorted(symbols)
            if "regular" in body:
                _require(type(options) is dict and set(options)=={"interval_minutes","calendar_csv","liquidity"}
                         and type(options["interval_minutes"]) is int and options["interval_minutes"] in regular.INTERVALS
                         and type(options["calendar_csv"]) is str and type(options["liquidity"]) is dict)
                args["regular"]=dict(interval_minutes=options["interval_minutes"],calendar_csv=options["calendar_csv"],
                                     liquidity=liquidity.settings(options["liquidity"]))
        elif action in ("demo","demo_full"):
            _require(not args)
        else:
            parent=args.pop("parent",None)
            _require(parent is None or (_rid(parent) and any(d["id"]==parent for d in self.datasets)))
            if action=="csv":
                _require(set(args)=={"csv","basis","replace"} and args["basis"] in ("raw","adjusted")
                         and type(args["csv"]) is str and 0<len(args["csv"])<=64*1024*1024
                         and type(args["replace"]) is bool and (parent or not args["replace"]))
            elif action=="kiwoom":
                _require(set(args)=={"symbols","start","end","interval","max_pages","confirmed"}
                         and args.pop("confirmed") is True, "키움 모의 분봉 조회 동의가 필요합니다.")
                kiwoom.validate(**args)
            else:
                _require(False)
            if parent:
                base=next(d for d in self.datasets if d["id"]==parent)
                _require(base["source"]==("kiwoom_mock" if action=="kiwoom" else "csv")
                         and base["basis"]==args.get("basis","raw") and base["interval"]==args.get("interval",base["interval"]),
                         "출처와 가격 기준 및 봉 주기가 일치해야 이어 받을 수 있습니다.")
            args["parent"]=parent
        return args

    def command(self,body):
        with self.lock:
            _require(not self.closed and type(body) is dict and type(body.get("revision")) is int
                     and body["revision"]==self.revision and type(body.get("action")) is str)
            action=body["action"]
            if action=="cancel":
                _require(set(body)=={"action","revision"} and self.active not in ("idle","saving"))
                self.cancel.set()
                self.message="중지 요청 · 확정된 페이지는 보존합니다." if self.active=="bulk" else "중지 요청 · 저장 전 자료는 폐기합니다."
                self.revision+=1
                return self.state()
            _require(self.active=="idle","실행 중인 시세 작업을 먼저 마치세요.")
            self._load()
            args=self._settings(body)
            if action in ("kiwoom","bulk"):
                with self.feed.lock:
                    _require(self.feed.active=="idle" and not self.feed.closed and not self.feed.backfill,
                             "다른 시세 작업이 진행 중입니다.")
                    self.feed.backfill=True
            self.cancel.clear()
            self.active=action
            self.message,self.error,self.last="자료 확인 중","",None
            self.selection=self.quality=None
            self.progress=0
            self.revision+=1
            self.thread=threading.Thread(target=self._run,args=(action,args),name="ARGOS-history",daemon=True)
            try:
                self.thread.start()
            except RuntimeError:
                self.active="idle"
                if action in ("kiwoom","bulk"):
                    with self.feed.lock:
                        self.feed.backfill=False
                raise ValueError("시세 작업을 시작할 수 없습니다.") from None
            return self.state()

    def _progress(self,percent,msg):
        with self.lock:
            if not self.cancel.is_set():
                self.progress,self.message=percent,msg
                if self.active=="bulk" and percent==95:
                    self.active="saving"

    def _prepare(self,args):
        self._progress(12,"보관한 가격과 거래량 지문 확인 중")
        item=self.store.read(args.pop("dataset_id"))
        info=item["summary"]
        self._progress(40,"시각별 1분봉과 종목별 공통 거래일 대조 중")
        options=args.pop("regular",None)
        extra={}
        if options:
            calendar=cal.parse_csv(options["calendar_csv"])
            calendar_plan=cal.plan(calendar,**args)
            if calendar_plan["blocked"]:
                calendar_plan.pop("sessions")
                with self.lock:
                    self.quality=dict(calendar_plan, token="", usable_days=0, missing_dates=[],
                                      incomplete_dates=[], missing=[], missing_minutes=0, absent_minutes=0,
                                      zero_volume_minutes=0, decisions=0)
                    self.progress,self.message=100, calendar_plan["reason"]
                return
            extra=dict(calendar=calendar,interval_minutes=options["interval_minutes"],liquidity=options["liquidity"])
            result=regular.prepare(item["rows"],**args,calendar=calendar,compact=True,
                                   interval_minutes=options["interval_minutes"],execution=options["liquidity"])
        else:
            result=tape.prepare(item["rows"],**args)
        diag=result["diagnostics"]
        dates=result["dates"]
        selected=None
        if len(dates)>=4:
            selected=dict(**args,**extra,version=result["version"],id=info["id"],source=info["source"],
                          snapshot=info["digest"],interval=info["interval"],basis=info["basis"],
                          execution=result["execution"],dates=dates,day_digests=result["day_digests"],
                          skipped_days=len(diag["missing_dates"])+len(diag["incomplete_dates"]),
                          zero_minutes=diag["zero_volume_minutes"])
            check_market(selected)
        # Return bounded examples of missing minutes, never full time series via state.
        quality={k:v for k,v in diag.items() if k!="missing"}
        quality["missing"]=diag["missing"][:10]
        quality["token"]=_digest(selected) if selected else ""
        with self.lock:
            if self.cancel.is_set():
                return
            self.selection,self.quality=selected,quality
            self.message=f"공통 거래일 {len(dates)}일 확인 · "+("검증 설정으로 보낼 수 있습니다." if selected else "최소 4일이 필요합니다.")
            self.progress=100

    def _run(self,action,args):
        try:
            if action=="prepare":
                self._prepare(args)
                return
            parent=args.get("parent") if action=="bulk" else args.pop("parent",None)
            source,basis,replace,collection=action,"raw",False,{}
            if action in ("demo","demo_full"):
                source="demo"
                rows=regular.demo_rows() if action=="demo_full" else tape.demo_rows()
            elif action=="csv":
                self._progress(12,"CSV 형식과 값 확인 중")
                rows=parse_csv(args.pop("csv"))
                basis,replace=args["basis"],args["replace"]
            else:
                source="kiwoom_mock"
                with self.feed.lock:
                    if self.feed.client is None:
                        self.feed.client=self.feed.factory(*self.feed.vault.read())
                    client=self.feed.client
                if action=="bulk":
                    result=self.bulk.run(client,**args,cancel=self.cancel,progress=self._progress)
                    with self.lock:
                        self.last=dict(summary=result["summary"],collection={},job=result["job"])
                        self.progress=100
                        self.message=("대량 조회 완료" if result["job"]["status"]=="complete"
                                      else "중단 지점 저장 완료") + " · " + result["job"]["reason"]
                    return
                collection=kiwoom.collect(client,**args,cancel=self.cancel,progress=self._progress)
                rows=collection.pop("rows")
            with self.lock:
                if self.cancel.is_set():
                    return
                if not rows:
                    self.last=dict(collection=collection,summary=None)
                    self.message="저장할 확정 봉이 없습니다. 기간과 수신 상태를 확인하세요."
                    return
                self.active="saving"
                self.message="봉 중복과 충돌 검사 후 새 버전 저장 중"
                self.progress=95
            coverage=None
            if collection:
                coverage=dict(start=args["start"],end=args["end"],symbols=args["symbols"],
                              complete=collection["complete"],pages=collection["pages"],
                              missing=sum(b["missing_slots"] for b in collection["boundaries"]))
            info=self.store.save(rows,source=source,basis=basis,parent=parent,replace=replace,coverage=coverage)
            datasets=self.store.list()
            with self.lock:
                self.datasets=datasets
                self.progress=100
                self.last=dict(summary=info,collection=collection)
                self.message="이미 보관된 동일 자료입니다." if info.get("unchanged") else "시세 버전 저장 완료"
        except KeyErrorLocal:
            self.error="설정에서 키움 모의 키 등록을 확인하세요."
        except kiwoom.KiwoomError as exc:
            self.error=str(exc)
        except (ValueError,TypeError) as exc:
            message=str(exc)
            self.error=message if re.fullmatch(r"[가-힣0-9 ,.·~()]{1,130}",message) else "입력 형식, 중복, 가격 또는 시세 기록을 확인하세요."
        except Exception:
            self.error="과거 시세 처리 실패 · 원본과 저장 공간을 확인하세요."
        finally:
            with self.lock:
                if action in ("kiwoom","bulk"):
                    with self.feed.lock:
                        self.feed.backfill=False
                if action=="bulk":
                    self.datasets=self.jobs=None
                if self.cancel.is_set() and self.active!="saving":
                    self.message=("중지 완료 · 확정된 페이지는 보존합니다." if action=="bulk"
                                  else "중지 완료 · 새 자료를 저장하지 않았습니다.")
                elif self.error:
                    self.message="요청을 다시 보내지 않았습니다."
                self.active="idle"
                self.revision+=1

    def close(self):
        with self.lock:
            self.closed=True
            self.cancel.set()
        if self.thread:
            self.thread.join(15)
