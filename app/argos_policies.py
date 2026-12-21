"""Resolve verified, source-bound Studio tables and replay isolated observation instances."""
from collections import deque
from copy import deepcopy
from decimal import Decimal, localcontext
import hashlib
import json
import sqlite3
from threading import Lock
from weakref import WeakKeyDictionary
import zlib

from app.argos_modules import load


artifacts = load("ai.policy_artifact")
signals = load("investment.policy_signal")
books = load("trading.policy_book")
sessions = load("data.sessions")
_RULE = dict(id="rule", name="가격·거래량 규칙", markets=["KR", "US"], intervals=list(signals.INTERVALS),
             algorithm="price-volume.v1", role="rule", features="price-volume.v1",
             actions=["keep", "enter", "exit"], run_id=None, model_id=None, seed=None,
             digest=None, training=None)
_BAD = "이 연구실에서 재생 검증한 정책과 초기값을 선택하세요."
_CACHE = WeakKeyDictionary()
_LOCK = Lock()


def _tables(studio, rid):
    """Under the Studio lock, cache tables only, never inference state, account data or reports."""
    if studio.closed or studio.corrupt or rid not in studio.verified:
        raise ValueError(_BAD)
    try:
        if studio.path is None:
            version = studio.memory.total_changes
        else:
            stat = studio.path.stat()
            version = stat.st_ino, stat.st_size, stat.st_mtime_ns
        key = (studio.head, studio.binding, version)
        with _LOCK:
            if studio not in _CACHE or _CACHE[studio][0] != key:
                _CACHE[studio] = key, {}
            runs = _CACHE[studio][1]
        if rid not in runs:
            with studio._db() as db:
                archive = studio._read(rid, db)
            report = dict(archive["report"], verified=True)
            rows = {}
            for seed in report["seeds"]:
                bundle = archive["models"][str(seed)]
                for role, (field, _) in artifacts.ROLES.items():
                    ref = artifacts.describe(report, bundle, seed, role)
                    rows[ref["id"]] = ref, bundle[field]
            if len(runs) >= 24:
                runs.pop(next(iter(runs)))
            runs[rid] = rows
        return runs[rid]
    except (ArithmeticError, ValueError, OSError, TypeError, IndexError, KeyError,
            AttributeError, sqlite3.Error, zlib.error):
        raise ValueError(_BAD) from None


def catalog(studio):
    """Show only selectable results from the same workspace as the research screen."""
    result = [deepcopy(_RULE)]
    if studio is not None:
        with studio.lock:
            for row in studio.state()["history"]:
                if row["verified"]:
                    try:
                        pairs = _tables(studio, row["run_id"])
                    except ValueError:
                        continue
                    result.extend(deepcopy(ref) for ref, _ in pairs.values())
    return result


def _resolve(studio, policy_id, market, interval):
    if policy_id == "rule":
        ref, model = _RULE, None
    else:
        rid, _, _ = artifacts.identify(policy_id)
        if studio is None:
            raise ValueError(_BAD)
        with studio.lock:
            studio.state()
            ref, model = _tables(studio, rid).get(policy_id, (None, None))
        if ref is None:
            raise ValueError(_BAD)
    if (market not in ref["markets"] or type(interval) is not int or interval not in ref["intervals"]):
        raise ValueError("정책의 시장, 통화 또는 판단 간격이 맞지 않습니다.")
    return ref, model


def validate(studio, policy_id, market, interval):
    ref, _ = _resolve(studio, policy_id, market, interval)
    return deepcopy(ref)


def _minutes(bars, market, code, currency):
    if type(bars) is not list:
        raise ValueError("시간순 마감 1분봉이 필요합니다.")
    zone = sessions.zone(market)
    try:
        for row in bars:
            if (type(row) is not dict or row.get("confirmed", True) is not True
                    or row.get("symbol", code) not in (code, market + ":" + code)
                    or row.get("currency", currency) != currency
                    or row.get("market", market) not in (("KR", "KRX") if market == "KR" else ("US",))):
                raise ValueError
            at = sessions.instant(row["at"]).astimezone(zone)
            prices = [row[k] for k in ("open", "high", "low", "close")]
            if market == "US":
                prices = [Decimal(sessions.amount(p)) for p in prices]
            elif not all(type(p) is int and 0 < p < 10**13 for p in prices):
                raise ValueError
            o, h, l, c = prices
            if not l <= min(o, c) <= max(o, c) <= h or not 0 <= row["volume"] < 10**13:
                raise ValueError
            yield at, c, row["volume"]
    except (ArithmeticError, KeyError, TypeError, ValueError):
        raise ValueError("종목, 통화 또는 마감 1분봉의 가격, 거래량과 시각을 확인하세요.") from None


def _label(choice):
    if choice["intent"] == "target":
        return "증액" if choice["target_bps"] else "청산"
    return "유지" if choice["intent"] == "keep" else "보류"


def evaluate(studio, policy_id, symbol, interval, bars, *, cost, capital):
    """One research book per symbol, rebuilt from immutable bars. Never train or write a ledger."""
    if type(symbol) is not str or symbol.count(":") != 1:
        raise ValueError("시장을 포함한 종목 ID를 확인하세요.")
    market, code, currency = sessions.identity(*symbol.split(":"))
    ref, model = _resolve(studio, policy_id, market, interval)
    book = books.Book(currency, capital, cost)
    rows = _minutes(bars, market, code, currency)
    history = deque(maxlen=20)
    last = valued_at = None
    decisions = gaps = unseen = 0
    with localcontext() as context:
        context.prec = 60
        for step in signals.windows(rows, interval):
            if not step.continuous:
                gaps += int(book.price is not None)
                last = None
            book.mark(step.close, step.volume, step.continuous)
            valued_at = step.at.isoformat()
            if len(step.bars) < (3 if model else 2):
                continue
            choice = signals.rule(step, book.held)
            if model:
                training = ref["training"]
                if training["source"] == "archive" and step.at.date().isoformat() <= training["through"]:
                    raise ValueError("학습 구간이 끝난 다음 거래일부터 관찰하세요.")
                choice = artifacts.decide(model, signals.q_view(step, code), book.snapshot(code), choice)
                unseen += int(choice["known"] is False)
            quantity = book.plan(choice["target_bps"])
            if choice["target_bps"] and not quantity:
                choice = dict(choice, intent="keep", target_bps=None,
                              reason="목표 비중과 수량 한도 내에 추가 매수 가능 수량 없음")
            decisions += 1
            last = dict(at=valued_at, signal=_label(choice), reason=choice["reason"],
                        target_bps=choice["target_bps"], known=choice.get("known"))
            history.append(dict(last, equity=book.summary()["equity"], held=book.held))
        summary = book.summary()
    if last is None:
        last = dict(at=None, signal="보류", reason="연속된 확정 봉 부족", target_bps=None, known=None)
        summary["return_pct"] = None
    body = json.dumps([symbol, bars], sort_keys=True, allow_nan=False, separators=(",", ":"))
    return dict(policy_id=policy_id, symbol=symbol, interval=interval, decisions=decisions, gaps=gaps,
                policy=deepcopy(ref), valued_at=valued_at,
                unseen=unseen, history=list(history), input_id=hashlib.sha256(body.encode()).hexdigest(),
                order_enabled=False, **last, **summary)
