"""Manual 4.5.5 #13 check: python -B tools/verify_phase51_delay.py (~33 seconds).

Run three LocalApp loops on isolated in-memory accounts, with no browser,
tray GUI or HTTP client. Only the Lab experiment response is simulated.
The paper order timer, both monitor leases and the tray queue are real.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from argos_app import LocalApp
from app.argos_engine import DELAY


def delayed_response(scenario, *, progress):
    """Called by the normal ARGOS-lab worker. Never contact a model provider."""
    start = time.monotonic()
    progress(5, "모의 AI 응답 대기 중")
    time.sleep(32)
    return {"summary": {"run_id": "delay-probe", "elapsed": time.monotonic() - start}}


class Probe(LocalApp):
    def __init__(self, case):
        super().__init__(0, db=":memory:")
        self.case = case
        self.healthy = case == "normal"
        self.timeout = .2
        self.started = time.monotonic()
        self.intent = None
        self.probed = False
        self.result = {"case": case}

    def check(self, condition, message):
        if not condition:
            raise AssertionError(f"{self.case} · {message}")

    def send(self, action, **values):
        return self.gateway.command(dict(action=action, revision=self.gateway.revision, **values))

    def probe_submission(self):
        """Exercise the same valid local mock command after each interruption."""
        app, gateway = self.app, self.gateway
        self.check(app.modes.can_trade("paper") == gateway.enabled == self.healthy,
                   "엔진 또는 모의 서버 송신 허가 불일치")
        self.check((app.pending is not None) == self.healthy, "예약 취소 상태 불일치")
        self.check(app.monitor.can_send("005930", self.intent.approval.generation) == self.healthy
                   and gateway.monitor.can_send("005930", self.gateway_generation) == self.healthy,
                   "기존 허가 세대 처리 오류")
        if self.case == "expired":
            self.check("만료" in app.notice, "감시 허가 만료 기록 누락")
        if self.case == "pause":
            self.check(not app.interrupt.is_set(), "트레이 중지 처리 미완료")
        try:
            order, = self.send("submit", side="BUY", symbol="005930", qty=1,
                               price=90_000, scenario="normal")["orders"]
        except ValueError:
            if self.healthy:
                raise
        else:
            self.check(self.healthy, "중지 후 신규 주문이 송신됨")
            self.send("advance", seconds=1)
            self.send("fill", request_id=order["request_id"], qty=1)
        self.probed = True

    def handle_timeout(self):
        """HTTPServer calls this on its SQLite owner thread when no request arrives."""
        self.check(time.monotonic() - self.started < 45, "시험 시간 초과")
        lab = self.lab.status()
        self.check(lab["status"] != "failed", "모의 응답 처리 실패")
        if lab["status"] == "idle":
            self.lab.start("delay")
            return
        if self.intent is None:
            if not lab["progress"]:
                return
            self.app.command("paper", self.app.revision)
            self.gateway.state()  # Open the isolated account before selecting its revision.
            self.check(self.send("enable")["can_send"], "초기 모의 서버 송신 허가 실패")
            self.gateway_generation = self.gateway.generation
            self.app.command("buy", self.app.revision, symbol="005930", qty=1, delay=DELAY)
            self.intent = self.app.pending
            self.check(self.intent is not None and DELAY == 30, "30초 예약 실패")
            return

        now = time.monotonic()
        elapsed = now - (self.intent.due - DELAY)
        if self.case == "expired" and "gap_s" not in self.result:
            # Let both leases lapse by withholding actual engine iterations.
            # Do not read or mutate monitor state before the next normal tick.
            time.sleep(max(self.app.monitor.lease_seconds, self.gateway.monitor.lease_seconds) + 1)
            self.result["gap_s"] = round(time.monotonic() - now, 3)
            return
        if self.case == "pause" and elapsed >= 15 and "pause_s" not in self.result:
            self.check(self.app.pending is not None and self.gateway.enabled, "중지 전 허가 누락")
            self.enqueue("pause")
            self.result["pause_s"] = round(elapsed, 3)
            return
        if elapsed >= 18 and not self.probed:
            self.check(lab["status"] == "running", "AI 응답 지연 누락")
            self.probe_submission()

        if self.app.account["count"] and "fill_s" not in self.result:
            self.check(self.healthy and now >= self.intent.due and lab["status"] == "running",
                       "응답 대기 중 예약 시각 위반")
            self.result["fill_s"] = round(elapsed, 3)
        if lab["status"] != "done" or elapsed < 32:
            return

        self.check(self.probed and lab["report"]["elapsed"] >= 32, "응답 지연 시험 누락")
        account = self.app.ledger.snapshot()
        broker = self.gateway.state()
        sent, fills = broker["counts"]["sent"], broker["counts"]["fills"]
        self.check(account["count"] == sent == fills == int(self.healthy), "송신 또는 체결 수 오류")
        self.check([r["request_id"] for r in account["receipts"]] ==
                   ([self.intent.request_id] if self.healthy else []), "예약과 체결 ID 불일치")
        self.check(self.app.pending is None and not self.app.audit.verify(), "예약 또는 미확인 주문 잔존")
        self.check(self.app.modes.can_trade("paper") == broker["can_send"] == self.healthy,
                   "지연된 응답 후 송신 허가 변경")
        self.check(account["reserved"] == broker["reserved"] == 0, "예약액 잔존")
        self.result.update(ai_s=round(lab["report"]["elapsed"], 3), paper_fills=account["count"],
                           gateway_sent=sent, gateway_fills=fills, enabled=broker["enabled"])
        self.enqueue("exit")


def run(case):
    with Probe(case) as server:
        server.run(browser=False)
        server.check("paper_fills" in server.result, "시험 도중 종료")
        return server.result


if __name__ == "__main__":
    with patch("argos_lab.experiment", new=delayed_response), ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(run, ("normal", "pause", "expired")))
    print(json.dumps(results, indent=2))
