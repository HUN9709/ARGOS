"""Real Windows application, isolated profile, local-only regular session research."""
from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
import shutil
from statistics import median
from tempfile import TemporaryDirectory

from verify_history_ui import enter, expand, history, isolated, result
from verify_phase54_ui import api, click, expect, isolated_app, layout, sync_playwright
from app.argos_calendar import HEADER, EXAMPLE_CSV
from tools.verify_forward import verify


def benchmark(page, report, market):
    state = api(page, "/forward")
    assert state["selected"] == report["run_id"] and state["report"] == report
    data = state["benchmark"]
    assert data["source"] == "demo" and data["data_id"] == market["id"]
    assert data["days"] == report["days"] and data["symbols"] == market["symbols"]
    assert data["start"] == report["folds"][0]["test"][0] and data["end"] == report["folds"][-1]["test"][1]
    assert data["skipped_days"] == market["skipped_days"]
    labels = dict(cash="현금 (무이자)", hold="단순 보유", rule="고정 규칙",
                  trade_q="매매 Q", scaled="단순 축소", risk_q="위험 Q")
    assert len(data["rows"]) == 6 and {r["strategy"] for r in data["rows"]} == set(labels)
    hold = {a["seed"]:a["return_pct"] for a in report["rows"] if a["strategy"] == "hold"}
    assert set(hold) == {7, 19, 43}
    returns = page.locator('#fw-tabs [data-fw-view="returns"]')
    expect(returns).to_have_attribute("aria-pressed", "true")
    page.locator("#fw-benchmark-tab").click()
    box = page.locator("#fw-benchmark")
    expect(box).to_be_visible()
    for text in ("합성 예제", data["start"], data["end"], market["id"][:8], *data["symbols"]):
        expect(box).to_contain_text(text)
    expect(box).not_to_contain_text("키움 모의")
    expect(box.locator(".fw-warnings li")).to_have_text(data["warnings"])
    for term in ("누락", "생존"):
        expect(box.locator(".fw-warnings")).to_contain_text(term)
    expect(box.locator("tbody tr")).to_have_count(6)
    cells = box.locator("tbody tr").evaluate_all("rows => rows.map(row => Array.from(row.cells, c => c.textContent))")
    for r, row in zip(data["rows"], cells):
        key = r["strategy"]
        if key == "cash":
            assert r["seeds"] == r["idle_seeds"] == 1
            assert all(r[k] == 0 for k in ("return_pct", "low_pct", "high_pct", "max_drawdown_pct", "costs", "fills"))
            edge = -median(hold.values())
        else:
            accounts = [a for a in report["rows"] if a["strategy"] == key]
            assert len(accounts) == r["seeds"] == 3 and {a["seed"] for a in accounts} == set(hold)
            assert r["idle_seeds"] == sum(a["fills"] == 0 for a in accounts)
            for k in ("return_pct", "max_drawdown_pct", "costs", "fills"):
                assert abs(r[k] - median(a[k] for a in accounts)) < 1e-6, (key, k)
            values = [a["return_pct"] for a in accounts]
            assert abs(r["low_pct"]-min(values)) < 1e-6 and abs(r["high_pct"]-max(values)) < 1e-6
            edge = median(a["return_pct"]-hold[a["seed"]] for a in accounts)
        assert abs(r["excess_hold_pp"]-edge) < 1e-6
        assert len(row) == 8 and row[0] == labels[key] and row[-1] == f"{r['idle_seeds']} / {r['seeds']}"
        low, high = row[2].split(" ~ ")
        for value, field, unit in ((row[1], "return_pct", "%"), (low, "low_pct", "%"), (high, "high_pct", "%"),
                                   (row[3], "excess_hold_pp", "%p"), (row[4], "max_drawdown_pct", "%"),
                                   (row[5], "costs", "원"), (row[6], "fills", "건")):
            assert value.endswith(unit) and abs(float(value.removesuffix(unit).replace(",", ""))-r[field]) <= 0.000501, (key, field, value)
    for width in (320, 375, 768, 1024, 1380):
        page.set_viewport_size(dict(width=width, height=1024))
        assert box.evaluate("""box => document.documentElement.scrollWidth <= innerWidth &&
            [box, ...box.querySelectorAll('.fw-scroll, td')].every(n => n.scrollWidth <= n.clientWidth + 1)"""), width
    returns.click()
    expect(returns).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#fw-detail tbody tr")).to_have_count(15)
    print("PASS", report["phase"], "benchmark: 6 strategies, seed metrics, warnings, five widths, returns restored", flush=True)
    return data


def run(binary, edge, screenshot):
    with isolated_app(binary, edge, start_dashboard=True) as page:
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        paper = api(page, "/state")
        requests = enter(page)
        find = page.locator
        find("#hs-source").select_option("bulk")
        expect(find("#hs-job")).to_be_visible()
        expect(find("#hs-consent")).not_to_be_checked()
        expect(find("#hs-collect")).to_be_disabled()
        layout(page)
        find("#hs-source").select_option("demo_full")
        click(page, "#hs-demo-full", "/history")
        expect(find("#hs-dataset option")).to_have_count(1, timeout=30000)
        assert history(page)["datasets"][0]["count"] == 28080
        expect(find("#hs-mode")).to_have_value("regular")
        with page.expect_download() as example:
            find("#hs-calendar-example").click()
        assert example.value.path().read_text(encoding="utf-8-sig").strip() == EXAMPLE_CSV.strip()
        find("#hs-calendar-text").fill(HEADER+"\n2022-01-04,980001,split,,,2022-01-01T10:00,FIXTURE")
        click(page,"#hs-prepare","/history")
        expect(find("#hs-quality")).to_contain_text("권리변동일")
        expect(find("#hs-attach")).to_be_disabled()
        assert history(page)["quality"]["blocked"]
        # Dates and events below are fictional, for generated prices only.
        calendar = "\n".join([HEADER, "2022-01-04,*,special,10:00,15:30,2022-01-01T12:00,FIXTURE",
                              "2022-01-05,*,closed,,,2022-01-01T12:00,FIXTURE",
                              "2022-01-06,980002,halt,09:20,09:25,2022-01-01T12:00,FIXTURE"])
        find("#hs-calendar").set_input_files(dict(name="sessions.csv",mimeType="text/csv",
                                                    buffer=calendar.encode()))
        expect(find("#hs-calendar-text")).to_have_value(calendar)
        find("#hs-decision").select_option("5")
        find("#hs-slice").fill("0")
        expect(find("#hs-prepare")).to_be_disabled()
        find("#hs-slice").fill("2")
        find("#hs-range").fill("1250")
        click(page, "#hs-prepare", "/history")
        expect(find("#hs-attach")).to_be_enabled(timeout=30000)
        state = history(page)
        market = state["selection"]
        quality = state["quality"]
        assert market["execution"] == "minute_volume_proxy" and market["interval_minutes"] == 5
        assert market["liquidity"] == dict(participation_bps=100, max_slice=2, range_bps=1250)
        assert len(market["dates"]) == 22 and quality["decisions"] == 22*75-12
        assert quality["special_dates"] == ["2022-01-04"] and quality["halt_dates"] == ["2022-01-06"]
        assert quality["closed_dates"] == ["2022-01-05"]
        find("#hs-decision").select_option("15")
        expect(find("#hs-attach")).to_be_disabled()
        find("#hs-decision").select_option("5")
        expect(find("#hs-attach")).to_be_enabled()
        layout(page)
        if screenshot:
            screenshot.parent.mkdir(parents=True, exist_ok=True)
            find("#hs-panel").screenshot(path=screenshot)
        print("PASS full 28080 rows, 22 days, 1638 decisions, calendars, blocking and five widths", flush=True)
        find("#hs-attach").click()
        expand(page, "#fw-register")
        expect(find("#fw-source")).to_contain_text("정규장 5분")
        record = click(page,"#fw-register","/forward")["registration"]
        assert record["plan"]["market"] == market
        click(page, "#fw-walk", "/forward")
        walk = result(page,"walk",record)
        benchmark(page, walk, market)
        expect(find("#fw-final")).to_be_disabled()
        find("#fw-confirm").check()
        click(page, "#fw-final", "/forward")
        final = result(page,"final",record)
        final_benchmark = benchmark(page, final, market)
        assert final["selection_id"] == walk["selection_id"]
        for report in (walk, final):
            assert all(r["requested_qty"] == r["filled_qty"]+r["unfilled_qty"] for r in report["rows"])
            assert sum(r["partial_orders"] for r in report["rows"]) > 0
            print("PASS",report["phase"],report["days"],"days, 15 accounts, requested, filled, unfilled, partial",
                  [sum(r[k] for r in report["rows"]) for k in ("requested_qty","filled_qty","unfilled_qty","partial_orders")],
                  flush=True)
        expect(find("#fw-detail")).to_contain_text("미체결")
        layout(page)
        with page.expect_download() as report:
            find("#fw-export").click()
        expand(page, "#hs-source")
        with page.expect_download() as data:
            find("#hs-download").click()
        assert verify(report.value.path(),data.value.path()) == final
        isolated(page, requests, paper)
        assert not errors, errors
        print("PASS exported JSON + full CSV independently trained, matched final result", flush=True)
    with isolated_app(binary, edge, start_dashboard=True) as page:
        requests = enter(page)
        expand(page, "#fw-register")
        assert result(page, "final", record) == final
        assert benchmark(page, final, market) == final_benchmark
        assert history(page)["datasets"] == state["datasets"] and not history(page)["jobs"]
        isolated(page,requests,paper)
        print("PASS restart and locked orders, no external requests", flush=True)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-regular-") as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe, Path(tmp)/"Argos.exe"))
        print("Argos.exe SHA256",sha256(binary.read_bytes()).hexdigest(),flush=True)
        edge = pw.chromium.launch(channel="msedge",headless=True)
        try:
            run(binary,edge,args.screenshot)
        finally:
            edge.close()
