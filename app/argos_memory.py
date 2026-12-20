"""Local-only ARGOS chat and synthetic research. No broker, credentials or network adapter."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
import secrets
import sqlite3
import threading
import time

from app.argos_modules import load
from app.argos_scope import guard_archive


ai = load("ai.memory")
control = load("controller.research_work")
selection = load("investment.selection")
fixtures = load("ai.providers")
_LOCKED = "대화와 작업의 계좌 범위 또는 철회 이력을 확인할 수 없어 기억을 잠갔습니다."
_STALE = "대화가 변경되었습니다. 새로 조회한 뒤 다시 시도하세요."
_STORAGE = "대화 또는 작업 저장소를 확인할 수 없습니다. 다시 조회하세요."
_TOO_LONG = "입력 한도를 초과했습니다. 대화 범위를 줄이거나 새 대화 또는 요약을 선택하세요."
_TARGETS = tuple(str(900001+i) for i in range(15))
_ACTIONS = {"chat": {"text"}, "settings": ai.DEFAULTS.keys(), "summarize": set(), "clear": set(),
            "delete": {"id"}, "forget": {"id"}, "research": set(), "resume": set(), "stop": set()}


def _iso(epoch):
    return datetime.fromtimestamp(epoch, ai.KST).isoformat()


def _db(path):
    if path != ":memory:":
        p = Path(path)
        if p.is_symlink() or p.resolve() != p or (p.exists() and p.stat().st_nlink != 1):
            raise ValueError(_LOCKED)
    conn = sqlite3.connect(path, timeout=.25, check_same_thread=False)
    try:
        guard_archive(conn, path, create=True)
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA secure_delete=ON")
        return conn
    except BaseException:
        conn.close()
        raise


def _create_tables(db, temporary):
    prefix = "CREATE TEMP TABLE" if temporary else "CREATE TABLE"
    name = "volatile_" if temporary else ""
    db.execute(f"""{prefix} {name}turns(
        id INTEGER PRIMARY KEY, question TEXT, answer TEXT, model TEXT, at REAL, seq INTEGER,
        draft TEXT, candidate TEXT, answered REAL)""")
    db.execute(f"{prefix} {name}summaries(seq INTEGER PRIMARY KEY, content TEXT)")
    db.execute(f"""{prefix} {name}analysis(
        job TEXT, symbol TEXT, source INTEGER, content TEXT, PRIMARY KEY(job,symbol))""")


def _usage(model, inputs, outputs):
    # Synthetic units only. The ceiling is calculated using the full reserved output.
    rate, delay = (1, 12) if model == "A" else (2, 27)
    return (rate*((inputs+511)//512+(outputs+63)//64), inputs, outputs, delay)


def _signal(request, now):
    """Exercise the real three-field validator with public fixture data. Never blend scores."""
    model = request["model"]
    recipe = fixtures.recipe("openai" if model == "A" else "anthropic", 1)
    symbol = request["symbol"]
    at = _iso(request["as_of"])
    event = dict(symbol=symbol, event_id="fixture-"+symbol, source=request["dataset"],
                 occurred=at, collected=at, available=at)
    raw = fixtures.fixture(recipe, True, (int(symbol[-2:]) - 8)/10, "고정 합성 사건 · 연구용")
    signal = selection.normalize(event, recipe, raw, at, available=_iso(now))
    if signal["status"] != "ok":
        raise ValueError("합성 사건 응답 검증 실패")
    return dict(symbol=symbol, model=model, evidence=event["event_id"], as_of=request["as_of"],
                dataset=event["source"], analyzed_at=signal["available_at"], score=signal["score"],
                calibration=signal["calibration_id"], horizon=signal["horizon_seconds"])


class Memory:
    """One fixed account, one general conversation and its non-order research queue."""

    def __init__(self, scope, ledger_id, *, clock=time.time):
        if (not scope.permits("memory", "research") or not scope.permits("memory", "read")
                or not scope.permits("research", "draft") or not ledger_id):
            raise ValueError(_LOCKED)
        self.binding = load("controller.scope").fingerprint(
            "memory.v1", scope.context("research", conversation="general").namespace("raw"), ledger_id)
        self.paths = tuple(":memory:" if str(scope.db) == ":memory:" else str(scope.db)+suffix
                           for suffix in (".memory.sqlite3", ".work.sqlite3"))
        self.temporary = self.paths[0] == ":memory:"
        self.clock = clock
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="argos-summary")
        self.notice = "로컬 모의 전용 · 외부 전송과 주문은 차단됩니다."
        self.closed = False
        self.db = self.queue = None

    def _open(self):
        if self.closed:
            raise ValueError("종료한 대화입니다.")
        if self.db is not None:
            return
        existing = [not self.temporary and Path(p).exists() for p in self.paths]
        if existing[0] != existing[1]:
            raise ValueError(_LOCKED)
        fresh = not existing[0]
        db = queue = None
        try:
            db = _db(self.paths[0])
            queue = _db(self.paths[1])
            with db, queue:
                db.execute("BEGIN IMMEDIATE")
                queue.execute("BEGIN IMMEDIATE")
                if fresh:
                    epoch = secrets.token_hex(24)
                    db.execute("CREATE TABLE profile(binding TEXT PRIMARY KEY, epoch TEXT, revision INTEGER,"
                               "version INTEGER, policy TEXT, seq INTEGER, next_id INTEGER)")
                    db.execute("INSERT INTO profile VALUES(?,?,0,1,?,0,1)",
                               (self.binding, epoch, json.dumps(ai.DEFAULTS)))
                    queue.execute("CREATE TABLE marker(binding TEXT PRIMARY KEY, epoch TEXT)")
                    queue.execute("INSERT INTO marker VALUES(?,?)", (self.binding, epoch))
                    _create_tables(db, False)
                _create_tables(db, True)
                self.work = control.Work(queue, self.clock, create=fresh)
            self.db, self.queue = db, queue
            self._profile()
            self.work.recover()
            self._project()
        except BaseException:
            for conn in (db, queue):
                if conn:
                    conn.close()
            self.db = self.queue = None
            raise

    def close(self):
        with self.lock:
            self.closed = True
        self.pool.shutdown(wait=True, cancel_futures=True)
        with self.lock:
            for conn in (self.db, self.queue):
                if conn:
                    conn.close()
            self.db = self.queue = None

    @contextmanager
    def _access(self):
        with self.lock:
            try:
                self._open()
                yield
            except (sqlite3.Error, OSError, json.JSONDecodeError):
                raise ValueError(_STORAGE) from None

    def _profile(self):
        rows = self.db.execute("SELECT binding,epoch,revision,version,policy FROM profile").fetchall()
        if (len(rows) != 1 or rows[0][0] != self.binding or not rows[0][1]
                or self.queue.execute("SELECT * FROM marker").fetchall() != [rows[0][:2]]):
            raise ValueError(_LOCKED)
        _, _, revision, version, policy = rows[0]
        policy = json.loads(policy)
        if type(policy) is not dict or policy.keys() != ai.DEFAULTS.keys():
            raise ValueError(_LOCKED)
        return revision, version, ai.settings(policy)

    @staticmethod
    def _prefix(policy):
        return "" if policy["retain"] else "volatile_"

    def _read(self, policy):
        prefix = self._prefix(policy)
        rows, interests, draft = [], {}, None
        now = self.clock()
        for i, text, answer, model, at, seq, proposed, item, answered in self.db.execute(
                f"SELECT * FROM {prefix}turns ORDER BY id"):
            proposal = json.loads(proposed)
            if proposal:
                draft = dict(proposal, source_id=i)
            rows.extend([dict(id=i, role="user", text=text, draft=proposal, at=at, seq=seq, version=1),
                         dict(id=i+1, role="assistant", text=answer, model=model, at=answered, seq=seq+1, version=1)])
            if policy["read"] and item:
                candidate = json.loads(item)
                if (candidate == ai.candidate(text, at) and
                        (not candidate["expires"] or datetime.fromisoformat(candidate["expires"]).timestamp() > now)):
                    interests[candidate["topic"], candidate["kind"]] = dict(candidate, source_id=i, id=i)
        summaries = [json.loads(s) for s, in self.db.execute(f"SELECT content FROM {prefix}summaries ORDER BY seq")]
        return rows, list(interests.values()), summaries, draft

    @staticmethod
    def _context(rows, memories, summaries, policy, text=""):
        parts = ai.context(rows, summaries, policy)
        mandatory = (ai.tokens(text) if text else 0) + sum(ai.tokens(m["topic"] + m["kind"] +
                    (m["expires"] or "")) for m in memories)
        return parts, dict(limit=ai.budget(policy["model"], mandatory),
                           used=sum(ai.tokens(p["text"]) for p in parts))

    def state(self):
        with self._access():
            revision, _, policy = self._profile()
            rows, memories, summaries, draft = self._read(policy)
            _, budget = self._context(rows, memories, summaries, policy)
            return dict(revision=revision, settings=policy, messages=rows, memories=memories,
                        summaries=summaries, draft=draft, budget=budget, notice=self.notice,
                        job=self.work.job(), cost=self.work.cost(), temporary=self.temporary,
                        by_mode={k: self.work.cost(k) for k in ("off", "auto", "turn")},
                        external_calls=0, orders=0)

    def _charge(self, kind, model, policy, inputs, output_limit, version):
        if inputs > ai.budget(model):
            raise ValueError(_TOO_LONG)
        with self._access():
            if self._profile()[1] != version:
                raise ValueError(_STALE)
            return self.work.reserve(kind, model, _usage(model, inputs, output_limit)[0], policy)

    def _summarize(self, block, policy, version):
        model = policy["summary_model"]
        inputs = sum(ai.tokens(r["text"]) for r in block)
        attempt = self._charge("summary", model, policy, inputs, 128, version)
        try:
            result = ai.validated_summary(ai.summarize(block), block)
            outputs = ai.tokens(result["text"])
            if outputs > 128:
                raise ValueError("요약 응답 한도 초과")
        except Exception:
            with self._access():
                self.work.settle(attempt, *_usage(model, inputs, 128), code="invalid")
            raise ValueError("요약 검증 실패 · 원문을 유지합니다.") from None
        with self._access(), self.db as db:
            self.work.settle(attempt, *_usage(model, inputs, outputs))
            db.execute("BEGIN IMMEDIATE")
            if self._profile()[1] != version:
                raise ValueError(_STALE)
            rows = self._read(policy)[0]
            if block != [r for r in rows if result["start"] <= r["id"] <= result["end"]]:
                raise ValueError(_STALE)
            seq = db.execute("SELECT seq+1 FROM profile").fetchone()[0]
            result.update(model=model, seq=seq, at=self.clock())
            table = self._prefix(policy)+"summaries"
            db.execute(f"DELETE FROM {table} WHERE json_extract(content,'$.start') <= ? "
                       "AND json_extract(content,'$.end') >= ?", (result["end"], result["start"]))
            db.execute(f"INSERT INTO {table} VALUES(?,?)", (seq, json.dumps(result)))
            db.execute("UPDATE profile SET seq=?", (seq,))

    def _background(self, block, policy, version):
        try:
            self._summarize(block, policy, version)
        except ValueError:
            with self.lock:
                if not self.closed:
                    self.notice = "자동 요약 취소 또는 실패 · 허용한 원문만 사용합니다."

    def _chat(self, text, revision, version, policy):
        with self._access():
            rows, memories, summaries, _ = self._read(policy)
            parts, budget = self._context(rows, memories, summaries, policy, text)
        summary_error = False
        if budget["limit"] < 0:
            raise ValueError(_TOO_LONG)
        try:
            for block in ai.chunks(rows, policy, parts, budget["limit"]):
                self._summarize(block, policy, version)
        except ValueError:
            summary_error = True
        with self._access():
            if self._profile()[0] != revision:
                raise ValueError(_STALE)
            rows, memories, summaries, _ = self._read(policy)
            parts, budget = self._context(rows, memories, summaries, policy, text)
            model = policy["model"]
            inputs = ai.budget(model) - budget["limit"] + budget["used"]
            attempt = self._charge("chat", model, policy, inputs, 128, version)
        now = self.clock()
        try:
            reply = ai.validated_reply(ai.reply(text, now, memories, history=parts), text, now, memories)
        except Exception:
            with self._access():
                self.work.settle(attempt, *_usage(model, inputs, 128), code="invalid")
            raise ValueError("대화 응답 검증 실패") from None
        with self._access():
            self.work.settle(attempt, *_usage(model, inputs, ai.tokens(reply["text"])))
            with self.db as db:
                db.execute("BEGIN IMMEDIATE")
                if self._profile()[0] != revision:
                    raise ValueError(_STALE)
                i, seq = db.execute("SELECT next_id,seq+1 FROM profile").fetchone()
                item = reply["candidates"][0] if policy["save"] and reply["candidates"] else None
                db.execute(f"INSERT INTO {self._prefix(policy)}turns VALUES(?,?,?,?,?,?,?,?,?)",
                           (i, text, reply["text"], model, now, seq, json.dumps(reply["draft"]),
                            json.dumps(item) if item else None, max(now, self.clock())))
                db.execute("UPDATE profile SET next_id=next_id+2,seq=seq+2,revision=revision+1")
            self.notice = ("요약 실패 · 원문으로 처리했습니다." if summary_error
                           else "로컬 모의 응답 · 운영 설정과 주문에는 반영되지 않습니다.")
            if policy["mode"] == "turn":
                self.pool.submit(self._background, self._read(policy)[0][-2:], policy, version)

    def _revoke(self, policy, action, item_id=None):
        """Invalidate the pair and descendants. A stale backup must fail the independent marker."""
        db = self.db
        prefix = self._prefix(policy)
        if action == "clear":
            self.work.stop()
            for name in ("turns", "analysis"):
                db.execute(f"DELETE FROM {prefix}{name}")
        else:
            rows, memories, _, _ = self._read(policy)
            if action == "forget":
                item = next((m for m in memories if m["id"] == item_id), None)
                if not item:
                    raise ValueError(_STALE)
                ids = [r["id"] for r in rows if r["role"] == "user" and
                       item["topic"] in r["text"]]
            else:
                ids = [r["id"]-(r["role"] == "assistant") for r in rows if r["id"] == item_id]
            if not ids:
                raise ValueError(_STALE)
            for source in ids:
                self.work.stop(source=source)
                db.execute(f"DELETE FROM {prefix}turns WHERE id=?", (source,))
                db.execute(f"DELETE FROM {prefix}analysis WHERE source=?", (source,))
        db.execute(f"DELETE FROM {prefix}summaries")
        epoch = secrets.token_hex(24)
        db.execute("UPDATE profile SET epoch=?", (epoch,))
        with self.work.write() as queue:
            queue.execute("UPDATE marker SET epoch=?", (epoch,))

    def _project(self):
        """A crash before acknowledgement can repeat this insert without duplicating it."""
        _, version, policy = self._profile()
        prefix = self._prefix(policy)
        if not policy["save"]:
            return
        for job, symbol, source, result, approved in self.work.pending():
            if approved != version:
                continue
            with self.db as db:
                db.execute("BEGIN IMMEDIATE")
                if self._profile()[1] != approved:
                    continue
                if not db.execute(f"SELECT 1 FROM {prefix}turns WHERE id=? AND draft!='null'",
                                  (source,)).fetchone():
                    continue
                db.execute(f"INSERT OR IGNORE INTO {prefix}analysis VALUES(?,?,?,?)",
                           (job, symbol, source, result))
            self.work.acknowledge(job, symbol)

    def _run(self, job_id):
        while True:
            with self._access():
                _, version, policy = self._profile()
                request = self.work.request(job_id, version, policy, 8)
                if not request:
                    job = self.work.job()
                    self.notice = job["reason"] or "모의 연구 완료 · 종목별 결과를 개별 보관합니다."
                    return
            try:
                result = _signal(request, self.clock())
                code = "ok"
            except (ValueError, OSError) as exc:
                result = None
                code = {PermissionError:"auth", BlockingIOError:"quota", TimeoutError:"timeout",
                        ConnectionError:"transient"}.get(type(exc), "invalid")
            with self._access():
                accepted = self.work.finish(request, self._profile()[1], result,
                                            *_usage(request["model"], 100, 48), code=code)
                if accepted:
                    self._project()

    def command(self, body):
        if (type(body) is not dict or type(body.get("action")) is not str
                or body["action"] not in _ACTIONS or type(body.get("revision")) is not int):
            raise ValueError("대화 명령과 버전을 확인하세요.")
        action = body["action"]
        args = {k: v for k, v in body.items() if k not in ("action", "revision")}
        if (args.keys() - _ACTIONS[action] or (action != "settings" and args.keys() != _ACTIONS[action])
                or ("id" in args and type(args["id"]) is not int)):
            raise ValueError("대화 명령 항목을 확인하세요.")
        if action == "chat":
            text = ai.check_text(args["text"])
        with self._access(), self.db as db:
            db.execute("BEGIN IMMEDIATE")
            revision, version, policy = self._profile()
            if body["revision"] != revision:
                raise ValueError(_STALE)
            if action == "settings":
                updated = ai.settings(policy, args)
                if updated["retain"] != policy["retain"]:
                    self._revoke(policy, "clear")
                elif updated["read"] != policy["read"]:
                    db.execute(f"DELETE FROM {self._prefix(policy)}summaries")
                self.work.stop(paused=True)
                db.execute("UPDATE profile SET policy=?,version=version+1", (json.dumps(updated),))
                self.notice = "로컬 대화 설정을 적용했습니다."
            elif action in ("clear", "delete", "forget"):
                self._revoke(policy, action, args.get("id"))
                db.execute("UPDATE profile SET version=version+1")
                self.notice = "지정한 대화와 연결된 기억 및 파생 요약을 삭제했습니다."
            elif action == "summarize":
                rows, memories, summaries, _ = self._read(policy)
                parts, budget = self._context(rows, memories, summaries, policy)
                blocks = ai.chunks(rows, policy, parts, budget["limit"], manual=True)
                if not blocks:
                    raise ValueError("새로 요약할 대화가 없습니다.")
            elif action in ("research", "resume"):
                rows, _, _, draft = self._read(policy)
                if action == "research":
                    if not draft:
                        raise ValueError("대화에서 연구 초안을 먼저 작성하세요.")
                    job = self.work.start(draft["source_id"], version, _TARGETS, policy)
                else:
                    previous = self.work.job()
                    if not previous or not any(r["id"] == previous["source"] for r in rows):
                        raise ValueError("연구 근거를 확인할 수 없습니다.")
                    job = self.work.resume(version, policy)
            elif action == "stop":
                self.work.stop()
                self.notice = "모의 연구를 중지했습니다."
            if action != "chat":
                db.execute("UPDATE profile SET revision=revision+1")
        if action == "chat":
            self._chat(text, revision, version, policy)
        elif action == "summarize":
            for block in blocks:
                self._summarize(block, policy, version)
            self.notice = "요약을 저장했습니다."
        elif action in ("research", "resume"):
            self._run(job)
        return self.state()
