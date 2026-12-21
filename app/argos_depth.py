"""Read-only depth research desk. No account, order or execution capability."""
from collections import defaultdict
from contextlib import closing
from itertools import groupby
import json
import os
from queue import Queue, Full
import re
import threading
from time import monotonic
from uuid import uuid4

from app.argos_jev import JevKey, Responses, jev
from app.argos_keys import KeyErrorLocal
from app.argos_modules import load
from app.argos_storage import CORRUPT, Conflict, Storage, _protected, now, require, settings, selected, tape

lab = load("investment.microstructure")
book_feed = load("data.book_feed")
kiwoom = load("data.kiwoom")
FIELDS = dict(demo="", settings="settings", stream="symbols seconds confirmed", stop="",
              folder="", backup="", verify="", prune="confirmed", show="run_id",
              pin="ids pinned", analyze="ids config model answers confirmed", save_recipe="run_id name",
              jev_key="", jev_delete="confirmed", **{"import":"text"})

_STORAGE = "저장 위치와 여유 공간, 시세 파일 및 연구 엔진을 확인하세요."
_VAULT = "Windows 전용 키의 등록 및 접근 상태를 확인하세요."
_FALLBACK = {
    "folder": "이 PC의 고정 드라이브와 폴더 접근 권한을 확인하세요.",
    "jev_key": _VAULT, "jev_delete": _VAULT,
    "stream": "국내 모의 키와 체결·호가 연결, 저장 공간을 확인하세요.",
    "analyze": "선택한 기록과 비교 모델, 저장 응답을 확인하세요.",
    "import": "한 종목·하루의 체결 및 호가 JSONL 형식과 시간 순서를 확인하세요.",
}
# Only exact, reviewed diagnostics can cross the desktop boundary. OS errors, paths,
# credentials and provider payloads may occur even in a plain ValueError.
_DIAGNOSTICS = frozenset((
    "정리 가능한 시세가 부족합니다. 보호 기록과 백업은 유지하고 저장을 중단했습니다.",
    CORRUPT, "저장 설정과 기록 선택을 확인하세요.", "저장소가 변경됐습니다. 화면을 새로 고치세요.",
    "화면을 새로 고친 뒤 다시 시도하세요.", "진행 중인 작업을 먼저 마치세요.", "이미 저장된 이름입니다.",
    "기본 프로필에서 Jev 전용 키를 등록하세요.", "국내 연속매매 시간에만 모의 체결·호가를 받을 수 있습니다.",
    "다른 국내 모의 시세 작업을 먼저 마치세요.", "실험을 중지했습니다.",
    "저장 응답의 시각과 유효 판단 시각이 일치하지 않습니다.", "수신한 체결·호가가 없습니다.",
    "디스크 기록 지연으로 수집을 중단했습니다. 저장 간격을 늘리세요.",
    "최소 여유 공간을 유지하기 위해 저장을 중단했습니다.", "시세 저장 상한을 넘습니다. 설정과 보관 자료를 확인하세요.",
    "같은 종목·출처·호가 단계·저장 간격의 자료를 선택하세요.",
    "수신 구간이 겹치는 기록입니다. 같은 시간의 자료는 하나만 선택하세요.",
    "보관 기한으로 원본 일부가 정리된 기록입니다.", "체결과 호가가 모두 있는 자료가 필요합니다.",
    "한 번에 체결·호가 30만 건까지 분석할 수 있습니다. 더 짧은 구간을 선택하세요.",
    "Jev 연구 호출에 실패했습니다. 등록 상태와 응답을 확인하세요.",
    "비교 모델과 저장 응답의 시각, 판단, 지연 시간을 확인하세요.",
    "봉의 종류·크기와 연구 설정 범위를 확인하세요.", "등록되지 않은 호가 연구 설정입니다.",
))


def _diagnostic(job, exc):
    if type(exc) is kiwoom.KiwoomError:
        # Rebuild from the adapter's allowlisted codes, ignoring any appended text.
        return str(kiwoom.KiwoomError(exc.code, exc.provider_code))
    if isinstance(exc, KeyErrorLocal):
        return _VAULT
    if (type(exc) in (ValueError, Conflict) and len(exc.args) == 1
            and type(exc.args[0]) is str and exc.args[0] in _DIAGNOSTICS):
        return exc.args[0]
    return _FALLBACK.get(job, _STORAGE)


def _unique(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result))
    return result


def _from_text(text):
    require(isinstance(text,str) and 0 < len(text.encode("utf8")) <= 4*1024**2)
    try:
        rows = [json.loads(line,object_pairs_hook=_unique) for line in text.splitlines() if line.strip()]
        tape.validate(rows)
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ValueError(_FALLBACK["import"]) from None
    return rows


def _present(b, protected):
    files = b["files"]
    return dict({k:v for k,v in b.items() if k!="files"},
                ticks=files.get("tick",{}).get("count",0), books=files.get("book",{}).get("count",0),
                bytes=sum(f["bytes"] for f in files.values()), protected=b["id"] in protected,
                pruned=bool(b.get("pruned")))


def _exists(vault):
    try:
        return bool(vault and vault.exists())
    except Exception:
        return False


class Depth:
    def __init__(self, server, default):
        self.store = Storage(server.scope, server.app.account["account_id"])
        self.feed, self.instances = server.feed, server.instances
        self.default = default and os.name == "nt"
        self.key = JevKey(self.store.binding) if self.default else None
        self.lock = threading.RLock()
        self.thread = None
        self.stop = threading.Event()
        self.closed = False
        self.active, self.message, self.error = "idle", "", ""
        self.run_id = None
        self.progress = dict(ticks=0,books=0)

    def close(self):
        if not self.closed:
            self.closed = True
            self.stop.set()
            if self.thread:
                self.thread.join(12)
            if not self.thread or not self.thread.is_alive():
                self.store.close()

    def state(self):
        try:
            return self._state()
        except Exception:
            pass
        raise RuntimeError(_STORAGE)

    def _state(self):
        with self.lock:
            data = self.store.load()
            protected = _protected(data)
            runs = data["runs"][::-1]
            current = next((r for r in runs if r["run_id"]==self.run_id), runs[0] if runs else None)
            watch = self.instances.preset("KR")
            return dict(revision=data["revision"],busy=self.active!="idle",active=self.active,
                        message=self.message,error=self.error,order_enabled=False,
                        enabled=self.default and _exists(self.feed.vault),
                        jevenabled=_exists(self.key),can_key=self.key is not None,
                        settings=data["settings"],storage=self.store.view(data),
                        symbols=(watch or {}).get("symbols",["005930"])[:20],
                        batches=[_present(b,protected) for b in reversed(data["batches"])],
                        result=current,progress=self.progress.copy(),presets=data["presets"],
                        runs=[dict(id=r["run_id"],symbol=r["symbol"],model=r["model"],
                                   created_at=r["created_at"]) for r in runs])

    def command(self, body):
        # Preserve conflict and validation status without retaining nested exceptions.
        try:
            return self._command(body)
        except Exception as exc:
            job = body.get("action") if type(body) is dict else None
            message = _diagnostic(job if type(job) is str else None, exc)
            kind = Conflict if isinstance(exc, Conflict) else (
                ValueError if isinstance(exc, (ValueError, TypeError, KeyError, KeyErrorLocal)) else RuntimeError)
        raise kind(message)

    def _command(self, body):
        require(type(body) is dict and type(body.get("action")) is str)
        job = body["action"]
        require(job in FIELDS and set(body)=={"revision","action",*FIELDS[job].split()}
                and type(body["revision"]) is int)
        with self.lock:
            data = self.store.load()
            if self.closed or body["revision"] != data["revision"]:
                raise Conflict("화면을 새로 고친 뒤 다시 시도하세요.")
            if job == "stop" and self.active == "stream":
                self.stop.set()
                self.message = "수집을 중지하고 수신분을 저장합니다."
                return
            if self.active != "idle":
                raise Conflict("진행 중인 작업을 먼저 마치세요.")
            self.message = self.error = ""
            self.progress = dict(ticks=0,books=0)
            if job == "settings":
                data["settings"] = settings(body["settings"])
                self.store.save(data)
                self.message = "새로 수집하는 자료부터 저장 설정을 적용합니다."
                return
            if job == "pin":
                require(type(body["pinned"]) is bool)
                for b in selected(data,body["ids"]):
                    b["pinned"] = body["pinned"]
                self.store.save(data)
                self.message = "보호 설정을 변경했습니다. 실험에 쓴 자료는 계속 보존합니다."
                return
            if job in ("show","save_recipe"):
                run = next((r for r in data["runs"] if r["run_id"]==body["run_id"]),None)
                require(run)
                self.run_id = run["run_id"]
                if job=="save_recipe":
                    name = body["name"]
                    require(type(name) is str and name.isprintable() and 1<=len(name.strip())<=32)
                    require(all(p["name"]!=name.strip() for p in data["presets"]),"이미 저장된 이름입니다.")
                    data["presets"].append(dict(id=uuid4().hex,name=name.strip(),config=run["config"],
                                                symbol=run["symbol"],run_id=self.run_id))
                    self.store.save(data)
                    self.message = "연구 설정을 저장했습니다."
                return
            if job=="jev_delete":
                require(self.key and body["confirmed"] is True)
                self.key.delete()
                self.message = "Jev 전용 키를 삭제했습니다."
                return
            require(job!="stop")
            if job=="prune":
                require(body["confirmed"] is True)
            if job=="folder":
                require(self.store.view(data)["can_choose"])
            if job=="jev_key":
                require(self.key)
            if job=="import":
                require(type(body["text"]) is str and 0<len(body["text"].encode())<=4*1024**2)
            if job=="analyze":
                selected(data,body["ids"])
                lab.validate(body["config"])
                external = body["model"]=="jev"
                require(body["confirmed"] is external and isinstance(body["answers"],str)
                        and len(body["answers"].encode())<=200000)
                require(not external or _exists(self.key),"기본 프로필에서 Jev 전용 키를 등록하세요.")
                Responses(body["model"],body["answers"],self.key.read if external else None)
                if external:
                    self.store.save(data)
            if job=="stream":
                self._reserve(body,data)
            self.stop.clear()
            self.active = job
            try:
                self.thread = threading.Thread(target=self._work,args=(job,body,data),daemon=True)
                self.thread.start()
            except BaseException:
                self.active = "idle"
                if job=="stream":
                    self._release()
                raise

    def _reserve(self, body, data):
        codes = body["symbols"]
        require(self.default and _exists(self.feed.vault) and body["confirmed"] is True
                and type(codes) is list and 1 <= len(codes) <= 20
                and all(type(c) is str and re.fullmatch("[0-9]{6}",c) for c in codes)
                and len(set(codes)) == len(codes)
                and type(body["seconds"]) is int and 10<=body["seconds"]<=23400)
        require(book_feed.remaining(kiwoom._now())>0,"국내 연속매매 시간에만 모의 체결·호가를 받을 수 있습니다.")
        self.store.preflight(data)
        with self.feed.lock:
            if self.feed.closed or self.feed.active!="idle" or self.feed.backfill:
                raise Conflict("다른 국내 모의 시세 작업을 먼저 마치세요.")
            self.store.save(data)
            self.feed.backfill = True

    def _release(self):
        with self.feed.lock:
            self.feed.backfill = False

    def _work(self, job, body, data):
        message = error = ""
        try:
            if job=="stream":
                message = self._stream(body,data)
            elif job in ("demo","import"):
                groups = ([list(part) for _,part in groupby(lab.demo(), lambda r:tape.day(r["ts"]))]
                          if job=="demo" else [_from_text(body["text"])])
                result = self.store.append(data,groups,job)
                with self.lock:
                    self.progress = {k+"s":sum(b["files"].get(k,{}).get("count",0) for b in result)
                                     for k in ("tick","book")}
                message = f"{len(result)}개 기록을 저장하고 원본과 대조했습니다."
            elif job=="folder":
                from app.argos_depth_folder import choose
                path = choose(self.stop)
                if path:
                    data["folder"] = str(path)
                    self.store._capacity(data)
                    self.store.save(data)
                    message = "저장 위치를 설정했습니다."
                else:
                    message = "폴더 선택을 취소했습니다."
            elif job=="prune":
                message = f"만료 파일 {self.store.prune(data)}개를 정리했습니다."
            elif job in ("backup","verify"):
                count, copied = self.store.verify(data,backup=job=="backup")
                message = f"파일 {count}개 무결성 확인" + (f" · {copied}개 추가 백업" if job=="backup" else "")
            elif job=="jev_key":
                self.key.paste(self.stop)
                message = "Jev 키 등록 창을 닫았습니다."
            elif job=="analyze":
                message = self._analyze(body,data)
        except Exception as exc:
            error = _diagnostic(job, exc)
        finally:
            if job=="stream":
                self._release()
            with self.lock:
                self.message,self.error,self.active = message,error,"idle"

    def _analyze(self, body, data):
        rows = self.store.read(data,body["ids"])
        model = body["model"]
        adapter = Responses(model,body["answers"], self.key.read if model=="jev" else None)

        def predict(frame):
            require(not self.stop.is_set(),"실험을 중지했습니다.")
            return adapter(frame)

        run = lab.run(rows,body["config"],predict=None if model=="rule" else predict)
        if model=="replay":
            require(adapter.answers and len(adapter.answers)==len(json.loads(body["answers"])),
                    "저장 응답의 시각과 유효 판단 시각이 일치하지 않습니다.")
        run.update(run_id=uuid4().hex,created_at=now(),model=model,answers=adapter.answers,
                   calls=adapter.calls,batch_ids=body["ids"],version=jev.MODEL if model=="jev" else "depth.v1")
        data["runs"].append(run)
        self.store.save(data)
        with self.lock:
            self.run_id = run["run_id"]
        return "연구 결과와 사용한 입력 기록을 저장했습니다. 주문 전송은 없습니다."

    def _stream(self, body, data):
        # A bounded queue separates network receipt from compression. Never retry on overflow.
        client = self.feed.factory(*self.feed.vault.read())
        client.authenticate()
        queue, failures = Queue(maxsize=4), []

        def writer():
            while True:
                group = queue.get()
                if group is None:
                    return
                if not failures:
                    try:
                        self.store.append(data,group,"kiwoom")
                    except Exception as exc:
                        failures.append(exc)
                        self.stop.set()

        deadline = monotonic()+body["seconds"]
        timer = threading.Timer(body["seconds"],self.stop.set)
        timer.daemon = True
        worker = threading.Thread(target=writer,daemon=True)
        worker.start()
        timer.start()
        buffer, start, count = defaultdict(list), monotonic(), 0
        try:
            with closing(book_feed.stream(client,body["symbols"],self.stop)) as events:
                for row in events:
                    if self.stop.is_set() or monotonic() >= deadline:
                        break
                    if count and (count>=15000 or monotonic()-start>=60) and row["ts"]>last_ts:
                        try:
                            queue.put_nowait(list(buffer.values()))
                        except Full:
                            raise ValueError("디스크 기록 지연으로 수집을 중단했습니다. 저장 간격을 늘리세요.")
                        buffer, start, count = defaultdict(list), monotonic(), 0
                    last_ts = row["ts"]
                    buffer[row["symbol"]].append(row)
                    count += 1
                    with self.lock:
                        self.progress[row["kind"]+"s"] += 1
        finally:
            timer.cancel()
            self.stop.set()
            if buffer:
                queue.put(list(buffer.values()))
            queue.put(None)
            worker.join()
        if failures:
            raise failures[0]
        require(any(self.progress.values()),"수신한 체결·호가가 없습니다.")
        return "모의 수집을 마치고 수신 자료를 저장했습니다."
