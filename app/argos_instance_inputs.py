"""Local-only views of the existing account projections and verified minute archives."""
from datetime import datetime, timedelta, UTC
import time

from app.argos_feed import exposure, KST
from app.argos_scope import policy
from app.argos_us_store import sessions


def stamp():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def accounts(server):
    """Never sign in here. A verified account expires independently of replay availability."""
    ledger = server.account_view()
    namespace = server.scope.scope_id
    required, rows = {}, []
    for group, reason in zip(exposure(ledger), ("보유","미체결","상태 미확인")):
        for code in group:
            required.setdefault("KR:"+code, []).append(reason)
    report = server.feed.report
    if report and not report["complete"]:
        for code, reasons in report["plan"]["reasons"].items():
            if "risk" in reasons:
                required.setdefault("KR:"+code, []).append("위험 감시")

    def add(key, name, market, provider, identity, positions=None, reason="", asof=None):
        rows.append(dict(id=key, name=name, market=market, provider=provider,
                         available=bool(identity), reason="" if identity else reason,
                         binding=policy.fingerprint(namespace, key, identity) if identity else None,
                         positions=positions, asof=asof,
                         cost_bps=ledger["fee_bps"]*2+ledger["tax_bps"] if market == "KR" else 0))

    add("local-kr", "국내 · 로컬 연구", "KR", "local", ledger["account_id"], ledger["positions"])
    balance = server.mock_balance
    with balance.lock:
        kr = balance.values if balance.account and not balance.error else None
        if kr and (not 0 <= (datetime.now(UTC)-datetime.fromisoformat(kr["balance_at"])).total_seconds() < 300
                   or server.feed.active in ("paste","register","delete")
                   or balance.thread and balance.thread.is_alive()):
            kr = None
        if kr and kr["held"]:
            required.setdefault("KR:005930", []).append("키움 국내 모의 보유")
        add("paper-kr", "키움 국내 모의 · 보유 확인은 005930만", "KR", "kiwoom",
            [balance.account,balance.generation] if kr else None, {"005930":kr["held"]} if kr else None,
            "국내 모의 잔고를 먼저 확인하세요.", kr["balance_at"] if kr else None)

    us = server.us
    with us.lock:
        for p, title in (("kiwoom","키움 미국"),("alpaca","Alpaca IEX")):
            add("replay-"+p, title+" · 저장 자료 재생", "US", p, ledger["account_id"])
            account = us.accounts[p]
            if account and (time.monotonic() >= us.expires.get(p, 0)
                            or not us.versions.get(p) or us._version(p) != us.versions[p]):
                account = None
            identity = us.account_bindings.get(p) if account else None
            positions = {x["symbol"]:x["qty"] for x in account["positions"]} if identity else {}
            for code in positions:
                required.setdefault("US:"+code, []).append(title+" 모의 보유")
            add("paper-"+p, title+" · 모의 계좌", "US", p, identity, positions,
                "미국 모의 화면에서 잔고를 먼저 확인하세요.", account["at"] if identity else None)
    return rows, required


def symbols(server):
    """Expand the catalog with observed broker codes. No external lookup or holding metadata."""
    verified = {}
    for item in server.history.store.list():
        if item["source"] == "kiwoom_mock":
            for code in item["symbols"]:
                sessions.identity("KR", code)
                verified["KR:"+code] = code
        if len(verified) >= 500:
            break
    archive = server.us.archive
    with archive.lock:
        archive.load()
        if archive.db:
            for code, in archive.db.execute("SELECT DISTINCT symbol FROM candles ORDER BY symbol LIMIT 500"):
                sessions.identity("US",code)
                verified["US:"+code] = code
    return verified


def _bar(row, end):
    return dict(at=end, **{k:row[k] for k in ("open", "high", "low", "close", "volume")})


def _us(archive, provider, code):
    with archive.lock:
        archive.load()
        day = archive.db and archive.db.execute(
            "SELECT MAX(day) FROM candles WHERE provider=? AND symbol=?", (provider,code)).fetchone()[0]
        rows = archive.read(provider, code, day) if day else []
    return [_bar(r, (sessions.instant(r["at"])+timedelta(minutes=1)).isoformat()) for r in rows], (
        ("키움 미국" if provider == "kiwoom" else "Alpaca IEX") + " · " + (day or "저장 자료 없음"))


def _history(server, codes, provider):
    store = server.history.store
    remaining, found = set(codes), {}
    # A single research request never combines a corrected file with an older dataset.
    for item in sorted(store.list(), key=lambda d:d["end"], reverse=True):
        if not remaining:
            break
        if (item["interval"] != "1m" or item["basis"] != "raw"
                or provider == "kiwoom" and item["source"] != "kiwoom_mock"):
            continue
        targets = {code for code in remaining.intersection(item["symbols"])
                   if code not in found or found[code][0][-1]["at"][:10] < item["end"]}
        if not targets:
            continue
        days = {}
        for row in store.latest_minutes(item["id"], targets):
            code = row["symbol"]
            if code in targets and row["time"] < "15:30":
                if code not in days or days[code][0] < row["date"]:
                    days[code] = row["date"], []
                at = datetime.fromisoformat(row["date"]+"T"+row["time"]).replace(tzinfo=KST)
                days[code][1].append(_bar(row,(at+timedelta(minutes=1)).isoformat()))
        for code, (day, bars) in days.items():
            if code not in found or found[code][0][-1]["at"][:10] < day:
                found[code] = bars, f'{item["source"]} · {day} · {item["id"][:8]}'
            if day == item["end"]:
                remaining.remove(code)
    remaining.difference_update(found)
    if remaining:
        archive = server.feed.archive
        for report in archive.recent():
            if not remaining:
                break
            if report["source"] != "stream":
                continue
            raw = archive.read(report["run_id"])
            targets = remaining.intersection(raw["plan"]["active"])
            if not targets or not raw["complete"]:
                continue
            rows = archive.derive(report["run_id"], "1m")
            for code in targets:
                data = [r for r in rows if r["symbol"] == code and r["complete"]]
                if data:
                    found[code] = ([_bar(r,r["end"]) for r in data if r["day"] == data[-1]["day"]],
                                   "키움 수신 재생 · "+report["run_id"][:8])
                    remaining.remove(code)
    return found


def bars(server, account, symbols):
    codes = [s.split(":")[1] for s in symbols]
    provider = account["provider"]
    if account["market"] == "US":
        return {s:_us(server.us.archive, provider, code) for s, code in zip(symbols,codes)}
    found = _history(server, codes, provider)
    return {s:found.get(code, ([], "국내 원본 1분봉 없음")) for s, code in zip(symbols,codes)}
