"""한 계좌의 주문 허가와 사건별 잠금을 재생한다. 외부 동작은 없다."""

import argparse
from dataclasses import dataclass
import json
import math
import re
import sys
import time


# 발생 코드 → 모듈, 차단 범위, 대조 완료 코드
RULES = {
    "order_unknown": ("orders", "account", "order_reconciled"),
    "ledger_error": ("ledger", "account", "ledger_reconciled"),
    "risk_error": ("risk", "account", "risk_recovered"),
    "feed_disconnected": ("market_data", "symbol", "feed_reconciled"),
    "trading_error": ("trading", "symbol", "trading_recovered"),
    "selection_error": ("selection", "candidates", "selection_recovered"),
    "diagnosis_error": ("diagnostics", "none", None),
}
RECOVERY = {r: code for code, (_, _, r) in RULES.items() if r}
BACKOFF_SECONDS = (1, 2, 4)
SYMBOL = re.compile(r"[0-9]{6}")


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def parse(line):
    data = json.loads(line, object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        raise ValueError
    code, key, seq = data.get("type"), data.get("incident_id"), data.get("seq")
    if not isinstance(code, str) or not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", key):
        raise ValueError
    if type(seq) is not int or not 1 <= seq < 2**53:
        raise ValueError
    cause = RECOVERY.get(code, code)
    if cause not in RULES:
        raise ValueError
    fields = {"type", "incident_id", "seq"}
    symbol = data.get("symbol")
    if RULES[cause][1] == "symbol":
        fields.add("symbol")
        if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol):
            raise ValueError
    if set(data) != fields:
        raise ValueError
    return code, cause, key, seq, symbol


@dataclass
class Incident:
    cause: str
    symbol: str
    seq: int = 0
    attempts: int = 0
    reviewed: bool = False

    @property
    def scope(self):
        return RULES[self.cause][1]


class Monitor:
    def __init__(self, diagnostics=False, clock=time.monotonic, lease_seconds=15):
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("invalid lease")
        self.diagnostics = diagnostics
        self.clock = clock
        self.lease_seconds = lease_seconds
        self._deadline = None
        self._generation = 0
        self._paused = True
        self._invalid = False
        self._active = {}
        self._closed = set()

    def _check_lease(self):
        now = self.clock()
        if self._deadline is not None and not now < self._deadline:
            self._deadline = None
            self.pause()
        return now

    @property
    def generation(self):
        self._check_lease()
        return self._generation

    def heartbeat(self):
        # 늦은 신호로 이전 허가가 되살아나지 않도록 먼저 만료를 처리한다.
        self._deadline = self._check_lease() + self.lease_seconds

    def pause(self):
        self._paused = True
        self._generation += 1

    def confirm_input_review(self):
        """입력 오류 구간을 대조했다는 모의 확인. 재개는 별도이다."""
        self._invalid = False

    def resume(self):
        self._check_lease()
        if self._invalid or self._deadline is None:
            return False
        if any(i.scope == "account" and not i.reviewed for i in self._active.values()):
            return False
        for key, incident in list(self._active.items()):
            if incident.reviewed:
                self._closed.add(key)
                del self._active[key]
        self._paused = False
        self._generation += 1
        return True

    def can_send(self, symbol, generation):
        """이 세대의 신규 주문이 감시 검사를 통과하는지만 판정한다."""
        self._check_lease()
        return (isinstance(symbol, str) and SYMBOL.fullmatch(symbol) is not None
                and type(generation) is int and generation == self._generation
                and not self._paused and not self._invalid and self._deadline is not None
                and not any(i.scope == "account" or i.symbol == symbol for i in self._active.values()))

    def snapshot(self):
        self._check_lease()
        return {
            "generation": self._generation,
            "paused": self._paused,
            "lease_valid": self._deadline is not None,
            "input_error": self._invalid,
            "candidates_blocked": any(i.scope == "candidates" for i in self._active.values()),
            "locks": [{"cause": i.cause, "scope": i.scope, "symbol": i.symbol,
                       "awaiting_approval": i.reviewed} for i in self._active.values()],
        }

    def propose(self, line):
        output = {"mode": "preview"}
        try:
            code, cause, key, seq, symbol = parse(line)
            output["type"] = code
            output["actions"] = self._apply(output, code, cause, key, seq, symbol)
        except (ValueError, RecursionError):
            self._invalid = True
            self.pause()
            output.update(type="invalid", actions=["BLOCK_NEW_ORDERS", "ALERT_OPERATOR"])
        output["state"] = self.snapshot()
        return output

    def _apply(self, output, code, cause, key, seq, symbol):
        current = self._active.get(key)
        module, scope, _ = RULES[cause]
        output.update(module=module, scope=scope)
        if key in self._closed:
            return ["IGNORE_CLOSED"]
        if current and (current.cause != cause or current.symbol != symbol):
            raise ValueError
        if current and seq == current.seq and current.reviewed != (code in RECOVERY):
            # 같은 순번이 발생과 복구를 동시에 가리키면 대조가 필요하다.
            raise ValueError
        if current and seq <= current.seq:
            return ["IGNORE_STALE"]
        if code in RECOVERY:
            if not current:
                return ["IGNORE_UNMATCHED"]
            current.seq = seq
            current.reviewed = True
            return ["REVIEW_RECOVERY"]
        if cause == "diagnosis_error":
            self._closed.add(key)
            return ["ALERT_OPERATOR"]

        first = current is None
        if first:
            current = self._active[key] = Incident(cause, symbol)
        if first or current.reviewed:
            self._generation += 1
        current.reviewed = False
        current.seq = seq
        actions = ["HOLD_NEW_CANDIDATES" if scope == "candidates" else "BLOCK_NEW_ORDERS"]
        if cause == "feed_disconnected" and current.attempts < len(BACKOFF_SECONDS):
            output["delay_seconds"] = BACKOFF_SECONDS[current.attempts]
            current.attempts += 1
            actions.append("RETRY_FEED")
        elif cause == "order_unknown":
            actions.extend(["RECONCILE_ORDERS", "ALERT_OPERATOR"])
        elif scope != "candidates":
            actions.append("ALERT_OPERATOR")

        # 진단 요청은 외부 식별자나 원문을 포함하지 않는다.
        if self.diagnostics and first:
            output["diagnosis"] = {
                "module": module,
                "error_code": cause,
                "recipe_version": "demo-v1",
                "retry_count": current.attempts,
            }
            actions.append("REQUEST_DIAGNOSIS")
        return actions


def stream(source, sink, diagnostics=False):
    monitor = Monitor(diagnostics)
    for line in source:
        print(json.dumps(monitor.propose(line)), file=sink, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diagnostics", action="store_true", help="비식별 진단 요청 미리보기")
    stream(sys.stdin.buffer, sys.stdout, parser.parse_args().diagnostics)
