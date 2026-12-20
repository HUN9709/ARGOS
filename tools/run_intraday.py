"""One bounded 005930 observation. Default to offline, with no order or account service."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, time as wall_time, timedelta
from multiprocessing import get_context
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from argos_app import DEFAULT_PORT, default_database
from app.argos_feed import Feed, KST, tape
from app.argos_keys import CredentialStore
from app.argos_modules import load
from app.argos_observation import Observation
from tools.verify_intraday import existing_profile, verify


SYMBOL = "005930"
WAIT_MS = 2000
LIMIT = 18 * 60
BUSY = "기본 앱 또는 다른 검증이 실행 중입니다. 트레이에서 ARGOS 종료 후 다시 시도하세요."


class NotReady(Exception):
    """Only fixed public messages may be displayed."""


def _now():
    return datetime.now(KST)


def _window(stamp):
    local = stamp.astimezone(KST)
    # Leave room for 18 minutes before the closing auction. This is not a holiday calendar.
    return local.weekday() < 5 and wall_time(9) <= local.time() < wall_time(15)


def _account(day):
    # An explicit paper fixture. The profile is used for binding only, never for balances.
    return dict(day=day, cash=10_000_000, available=10_000_000, reserved=0, version=0,
                positions={}, sellable={}, open_orders=[])


@contextmanager
def _exclusive():
    # Take the same loopback port as the default desktop app. No listener or HTTP server.
    with socket.socket() as guard:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            guard.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            guard.bind(("127.0.0.1", DEFAULT_PORT))
        except OSError:
            raise NotReady(BUSY) from None
        yield


def _requirements(db):
    try:
        import websockets
        from websockets.sync.client import connect
        if websockets.__version__ != "15.0.1" or not callable(connect):
            raise ImportError
    except ImportError:
        raise NotReady("실시간 구독에는 websockets==15.0.1이 필요합니다.") from None
    scope, ledger_id = existing_profile(db)
    with closing(Feed(scope, ledger_id)) as feed:
        if not feed.vault.exists():
            raise NotReady("기본 프로필에 키움 모의 키를 먼저 등록하세요.")
    return scope, ledger_id


def check():
    """Local metadata only. In particular, never call CredentialStore.read or KiwoomMock."""
    stamp = _now()
    print("한국 시각", stamp.strftime("%Y-%m-%d %H:%M:%S"),
          "· 시작 가능 시간대" if _window(stamp) else "· 시작 시간대 밖")
    _requirements(default_database())
    print("기본 프로필 · Windows 모의 키 등록 · WebSocket 설치 확인. 키 유효성은 미확인입니다.")
    with _exclusive():
        print("기본 포트 사용 가능 · 외부 연결 없음")


def _join(worker, seconds):
    if worker is None:
        raise NotReady("검증 작업 시작 실패")
    worker.join(seconds)
    if worker.is_alive():
        raise NotReady("저장 또는 재생 시간 초과 · 통과 판정 보류")


def _enough(observed, rid):
    return bool(observed and observed["run_id"] == rid and not observed["complete"]
                and observed["observed_before_stop"] and observed["assessment"]["live"]
                and observed["assessment"]["ready"] and observed["evaluation"]["valid"]
                and not observed["order_enabled"] and not observed["external_requests"])


def _watch(feed, observer, account):
    until = monotonic() + LIMIT
    previous, next_update = None, 0
    try:
        while feed.thread.is_alive():
            now = monotonic()
            with feed.lock:
                live = feed.live.copy()
                snap = feed.report
            with observer.lock:
                report, error = observer.report, observer.error
            if error or live["order_enabled"]:
                raise NotReady("관찰 오류 또는 송신 잠금 확인 실패")
            if snap:
                rid = snap["run_id"]
                status = (live["subscribed"], bool(snap["stats"]["ticks"]), len(snap["decisions"]))
                if previous != status or now >= next_update:
                    print("실행", rid, "· 구독", "확인" if status[0] else "대기",
                          "· 수신 틱", snap["stats"]["ticks"], "· 마감", status[2],
                          "· 남은 초", max(0, int(until-now)), flush=True)
                    previous, next_update = status, now + 60
                if _enough(report, rid):
                    break
            if now >= until:
                print("관찰 시간 종료 · 확보된 근거만 대조합니다.")
                break
            sleep(.25)
    finally:
        # Normal stop lets the recorder seal its checkpoint and the observer drain its queue.
        with feed.lock:
            if feed.active == "stream":
                feed.command(account, dict(action="stop", revision=feed.revision))


def _record(feed, observer, account, *, offline):
    options = dict(revision=0, symbols=[SYMBOL], risk=[], capacity=1, wait_ms=WAIT_MS)
    action = dict(action="demo", scenario="normal") if offline else dict(action="stream")
    feed.command(account, dict(options, **action))
    try:
        if not offline:
            _watch(feed, observer, account)
    finally:
        # Drain sealed input even if the user interrupted the watch with Ctrl+C.
        _join(feed.thread, 20)
        _join(observer.thread, 35)
    snap, report = feed.report, observer.report
    if feed.error or observer.error or not snap or not report:
        raise NotReady("수집 또는 관찰 실패 · 모의 키, 허용 IP, 연결과 저장 공간을 확인하세요.")
    if (not snap["complete"] or not report["complete"] or snap["run_id"] != report["run_id"]
            or snap["last_seq"] != report["last_seq"] or report["external_requests"]
            or report["order_enabled"] or snap["plan"]["active"] != [SYMBOL]):
        raise NotReady("수집·관찰 저장 결과 또는 무주문 조건 불일치")
    return snap["run_id"]


def _replay(db, rid):
    """Run only after the collecting instance closed. Never look up credentials here."""
    try:
        scope, ledger_id = existing_profile(db)
        with closing(Feed(scope, ledger_id)) as feed, closing(Observation(scope, ledger_id, feed)) as obs:
            obs.command(_account(_now().date().isoformat()), dict(action="verify", revision=0, run_id=rid))
            _join(obs.thread, 65)
            if (obs.error or not obs.report or not obs.report["verified"]
                    or obs.report["run_id"] != rid or feed.client is not None):
                raise ValueError
    except Exception:
        raise SystemExit(1) from None


def _restart(db, rid):
    worker = get_context("spawn").Process(target=_replay, args=(db, rid))
    worker.start()
    try:
        worker.join(75)
        if worker.exitcode != 0:
            raise NotReady("새 프로세스의 시세·판단 재생 검증 실패")
    finally:
        if worker.is_alive():
            worker.terminate()
            worker.join()
        worker.close()
    result = verify(db, rid)
    if not (result["run_id"] == rid and result["complete"] and result["app_verified"]
            and result["verified"] and result["no_send"] and result["decision_differences"] == 0):
        raise NotReady("읽기 전용 대조 실패 · 통과 판정 보류")
    return result


def _execute(profile, *, offline):
    scope, ledger_id = profile
    start = _now()
    day = "2026-12-18" if offline else start.date().isoformat()
    vault = CredentialStore("offline", True) if offline else None
    if not offline:
        end = start + timedelta(seconds=LIMIT)
        print("한국 시각", start.strftime("%H:%M:%S"), "~", end.strftime("%H:%M:%S"),
              "· 두 봉과 유효 판단을 확보하면 조기 종료 · 중단 Ctrl+C")
    print("합성 연습" if offline else "키움 모의 0B", day, SYMBOL,
          "· 관심 종목 1개 · 입력 대기 2초 · 고정 가상 현금 1천만 원 · 주문 차단",
          "· feed.v2", load("investment.observation").VERSION, flush=True)
    with closing(Feed(scope, ledger_id, vault=vault)) as feed:
        with closing(Observation(scope, ledger_id, feed)) as obs:
            feed.observer = obs
            rid = _record(feed, obs, _account(day), offline=offline)
    print("저장 완료", rid, "· 새 프로세스에서 재생 중", flush=True)
    result = _restart(scope.db, rid)
    if (result["source"] != ("normal" if offline else "stream")
            or result["plan"] != tape.plan(symbols=[SYMBOL], capacity=1)
            or result["wait_ms"] != WAIT_MS
            or any(value != day for value in result["trading_days"])):
        raise NotReady("시세 출처, 구독 조건 또는 거래일이 다릅니다.")
    return result


def practice():
    with TemporaryDirectory(prefix="argos-intraday-") as directory:
        db = Path(directory) / "paper.sqlite3"
        with closing(load("trading.portfolio").Portfolio(db)):
            pass
        result = _execute(existing_profile(db), offline=True)
        if (result["live"] or result["phase523_passed"] or result["phase53_passed"]
                or result["pairs"] < 1 or result["valid"] < 1):
            raise NotReady("합성 연습 결과를 확인하세요.")
        return result


def run_mock():
    if not _window(_now()):
        raise NotReady("지금은 시작할 수 없습니다. 한국 시각 평일 09시부터 15시 전까지, 휴장일 제외.")
    with _exclusive():
        profile = _requirements(default_database())
        return _execute(profile, offline=False)


def _print_result(result, *, offline):
    print("틱", result["stats"]["ticks"], "· 연속 봉 쌍", result["pairs"], "· 유효 판단",
          result["valid"], "· 재생 차이", result["decision_differences"], "· 외부 주문",
          result["external_requests"])
    if offline:
        print("오프라인 연습 완료 · 5.2.3과 5.3 실수신 판정 제외")
        return 0
    latency = result["latency"]
    print("수신부터 판단까지", latency["count"], "표본 · 중앙값(ms)", latency["p50_ms"],
          "· 95백분위(ms)", latency["p95_ms"])
    print(result["time_note"])
    print("5.2.3", "통과" if result["phase523_passed"] else "미통과",
          "· 5.3", "통과" if result["phase53_passed"] else "미통과")
    if not (result["phase523_passed"] and result["phase53_passed"]):
        for reason in result["remaining"]:
            print("-", reason)
        return 2
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="ARGOS 장중 관찰 · 기본 실행은 오프라인 연습")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--menu", action="store_true", help="Windows 실행 메뉴")
    group.add_argument("--check", action="store_true", help="기본 프로필 등록 상태와 실행 환경만 확인")
    group.add_argument("--kiwoom-mock", action="store_true", help="키움 모의 005930 시세만 최대 18분 수집")
    args = parser.parse_args(argv)
    try:
        if args.menu:
            print("ARGOS   |   5.2.3 · 5.3 장중 검증   |   외부 주문 차단")
            print("Enter    오프라인 연습 · 임시 저장 후 재생")
            print("1        로컬 준비 상태 확인 · 키움 접속 없음")
            print("005930   키움 모의 시세 구독 · 삼성전자 한 종목 · 최대 18분")
            print("         기본 앱 종료 후 거래일에만 선택하세요. 키는 입력하지 마세요.")
            choice = input("선택 > ").strip()
            if choice not in ("", "1", SYMBOL):
                raise NotReady("선택 취소")
            args.check, args.kiwoom_mock = choice == "1", choice == SYMBOL
        if args.check:
            check()
            return 0
        result = run_mock() if args.kiwoom_mock else practice()
        return _print_result(result, offline=not args.kiwoom_mock)
    except NotReady as error:
        print("검증 보류 ·", error)
    except KeyboardInterrupt:
        print("사용자 중지 · 통과 판정 보류")
    except Exception:
        print("검증 실패 · 기본 프로필, 등록 상태와 저장소를 확인하세요.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
