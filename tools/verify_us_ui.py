"""Exercise the US panel with an isolated Windows build and local-only browser requests."""
from argparse import ArgumentParser
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from verify_phase1_ui import expect, isolated_app, sync_playwright
from verify_phase452_ui import api


def layout(page):
    for width in (320, 375, 768, 1024, 1380):
        page.set_viewport_size(dict(width=width, height=1024))
        assert page.locator("#us-panel").evaluate("""box =>
            document.documentElement.scrollWidth <= innerWidth &&
            box.scrollWidth <= box.clientWidth + 1 &&
            [...box.querySelectorAll('button, input, select')].every(el =>
              !el.offsetWidth || el.closest('.scroll') ||
              (el.getBoundingClientRect().left >= 0 && el.getBoundingClientRect().right <= innerWidth))"""), width


def fixture(state):
    """Simulated read-only view. No registration or provider request is ever submitted."""
    at = datetime.now(timezone.utc).isoformat()
    day = state["day"]
    account = dict(suffix="0X12", cash="400.15", available=None, equity="500.15", at=at,
                   estimated=True, positions=[dict(symbol="AAPL", qty="0.5", avg="196", price="200")])
    bar = dict(symbol="AAPL", day=day, count=389, missing=1, close="200", volume=2022)
    return dict(state, revision=state["revision"] + 1, enabled=True,
                registered=dict(kiwoom=True, alpaca=True), accounts=dict(kiwoom=None, alpaca=account),
                market=dict(state["market"], open=False, label="정규장 종료"),
                total=dict(usd="500.15", krw="650195", fee="650", net="649545", providers=1,
                           local_krw="10000000", combined_krw="10650195"),
                fx=dict(rate="1300", fee_bps=10, at=at),
                quotes=[dict(provider="alpaca", symbol="AAPL", at=at, price="200.02",
                             bid=None, ask="200.03", stale=True)],
                bars=[dict(bar, provider="kiwoom"), dict(bar, provider="alpaca", close="200.02", volume=2019)],
                comparisons=[dict(symbol="AAPL", day=day, minutes=389, price_gap_bps="1",
                                  reference_price="200", volume_gap=-3)])


def local_session(page, restart, screenshot):
    origin = urlsplit(page.url)
    sent, blocked = [], []
    sample = None

    def route_request(route):
        request = route.request
        target = urlsplit(request.url)
        if (target.scheme, target.netloc) == (origin.scheme, origin.netloc):
            if request.method == "GET":
                if target.path == "/us" and sample is not None:
                    route.fulfill(json=sample)
                else:
                    route.continue_()
                return
            if not restart and request.method == "POST" and target.path == "/us":
                action = request.post_data_json.get("action")
                if action in ("watch", "fx", "fees"):
                    sent.append(action)
                    route.continue_()
                    return
        blocked.append((request.method, target.path))
        route.abort()

    def save(action):
        with page.expect_response(lambda r: r.url.endswith("/us") and r.request.method == "POST") as event:
            find("#us-" + action).click()
        assert event.value.ok, (action, event.value.status)
        result = event.value.json()
        assert not result["order_enabled"] and not result["busy"] and not result["error"]
        return result

    page.route("**/*", route_request)
    try:
        find = page.locator
        paper = api(page, "/state")
        find("#show-settings").click()
        expect(find("#us-symbols")).to_be_enabled()
        expect(find("#us-panel input[type=password]")).to_have_count(0)
        expect(find("#us-error")).to_be_hidden()
        initial = api(page, "/us")
        assert not initial["enabled"] and not initial["order_enabled"] and not initial["busy"]
        assert not any(initial["registered"].values()) and not any(initial["accounts"].values())
        for action in ("kiwoom-paste", "alpaca-paste", "kiwoom-balance", "alpaca-balance", "history", "stream"):
            expect(find("#us-" + action)).to_be_disabled()
        if not restart:
            for invalid in ("AAPL, aapl", "AAPL, MSFT, NVDA, META", "005930"):
                find("#us-symbols").fill(invalid)
                expect(find("#us-watch")).to_be_disabled()
            find("#us-symbols").fill("aapl, msft, meta")
            saved = save("watch")
            assert saved["symbols"] == ["AAPL", "MSFT", "META"]
            find("#us-rate").fill("-1")
            expect(find("#us-fx")).to_be_disabled()
            find("#us-rate").fill("1300.1234")
            find("#us-fee").fill("1001")
            expect(find("#us-fx")).to_be_disabled()
            find("#us-fee").fill("10")
            saved = save("fx")
            assert saved["fx"]["rate"] == "1300.1234" and saved["fx"]["fee_bps"] == 10
            find("#us-qty").fill("0")
            expect(find("#us-fees")).to_be_disabled()
            find("#us-qty").fill("1")
            rows = save("fees")["fees"]["rows"]
            assert [(r["provider"], r["total"], r["breakeven_bps"]) for r in rows] == [
                ("kiwoom", "1.00", "50.0000"), ("alpaca", "0.00", "0.0000")]
            expect(find("#us-fees-result")).to_be_visible()
            find("#us-alpaca-minimum").fill("0.60")
            find("#us-alpaca-per_share").fill("0.01")
            find("#us-alpaca-extras").fill("0.03")
            expect(find("#us-fees-result")).to_be_hidden()
            custom = save("fees")["fees"]["rows"][1]
            assert (custom["buy"], custom["sell"], custom["total"]) == ("0.60", "0.63", "1.23")
            expect(find("#us-fee-rows")).to_contain_text("1.23")
            layout(page)
            print("PASS isolated US settings, watch, FX, default and edited fee schedules, five widths", flush=True)
        else:
            expect(find("#us-symbols")).to_have_value("AAPL, MSFT, META")
            expect(find("#us-rate")).to_have_value("1300.1234")
            expect(find("#us-fee")).to_have_value("10")
            assert initial["fees"] is None
            expect(find("#us-fees-result")).to_be_hidden()
            sample = fixture(initial)
            find("#us-refresh").click()
            expect(find("#us-combined")).to_contain_text("10,650,195원")
            expect(find("#us-total")).to_contain_text("649,545원")
            expect(find("#us-alpaca-summary")).to_contain_text("추산")
            expect(find("#us-positions")).to_contain_text("0.5")
            expect(find("#us-quotes")).to_contain_text("지연")
            expect(find("#us-warning")).to_contain_text("누락")
            expect(find("#us-bars [data-us-csv]")).to_have_count(2)
            expect(find("#us-comparisons")).to_contain_text("-3")
            expect(find("#us-reference-info")).to_contain_text("AAPL")
            find("#us-provider").select_option("both")
            expect(find("#us-history")).to_be_disabled()
            find("#us-consent").check()
            expect(find("#us-history")).to_be_enabled()
            expect(find("#us-stream")).to_be_disabled()
            find("#us-provider").select_option("alpaca")
            expect(find("#us-consent")).not_to_be_checked()
            layout(page)
            if screenshot:
                screenshot.parent.mkdir(parents=True, exist_ok=True)
                find("#us-panel").screenshot(path=screenshot)
            find("#show-dashboard").click()
            expect(find("#us-positions tr")).to_have_count(0)
            print("PASS restart, synthetic balances, gaps, delayed quotes, consent and five widths", flush=True)
        after = api(page, "/state")
        assert after["mode"] == "off" and all(after[k] == paper[k] for k in ("cash", "assets", "reserved", "count"))
        assert sent == ([] if restart else ["watch", "fx", "fees", "fees"]) and not blocked, (sent, blocked)
    finally:
        # The shared harness must be able to send its own explicit exit command.
        page.unroute("**/*", route_request)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-us-ui-") as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe, Path(tmp) / "Argos.exe"))
        print("Argos.exe SHA256", sha256(binary.read_bytes()).hexdigest(), flush=True)
        db = Path(tmp) / "us-test.sqlite3"
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            for restart in (False, True):
                with isolated_app(binary, edge, profile_args=("--db", str(db)), start_dashboard=True) as page:
                    local_session(page, restart, args.screenshot)
        finally:
            edge.close()
