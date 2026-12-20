"""Real Windows application, isolated profile, local-only regular session research."""
from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from verify_history_ui import enter, expand, history, isolated, result
from verify_phase54_ui import api, click, expect, isolated_app, layout, sync_playwright
from app.argos_calendar import HEADER, EXAMPLE_CSV
from tools.verify_forward import verify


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
        expect(find("#fw-final")).to_be_disabled()
        find("#fw-confirm").check()
        click(page, "#fw-final", "/forward")
        final = result(page,"final",record)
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
