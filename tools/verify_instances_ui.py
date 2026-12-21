"""Exercise the recipe workspace with a throwaway ARGOS profile and loopback requests only."""
from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
import shutil

from verify_phase1_ui import expect, isolated_app, sync_playwright
from verify_phase452_ui import api


def layout(page):
    for width in (320, 375, 768, 1024, 1380):
        page.set_viewport_size(dict(width=width, height=1024))
        assert page.locator("#instances-view").evaluate("""view =>
            document.documentElement.scrollWidth <= innerWidth &&
            view.scrollWidth <= view.clientWidth + 1 &&
            [...view.querySelectorAll('button,input,select')].every(item => !item.offsetWidth ||
              item.closest('.scroll') ||
              (item.getBoundingClientRect().left >= 0 && item.getBoundingClientRect().right <= innerWidth))"""), width


def exercise(page, restart, folder=None):
    origin = urlsplit(page.url)
    sent, denied, suggestions = [], [], []
    ai_fixture = None

    def restrict(route):
        request = route.request
        target = urlsplit(request.url)
        if (target.scheme, target.netloc) == (origin.scheme, origin.netloc):
            if target.path == "/instances/suggest":
                if ai_fixture and not suggestions and request.method == "POST":
                    suggestions.append(request.post_data_json)
                    return route.fulfill(status=202, json={"job_id": "ui-fixture"})
                if ai_fixture and request.method == "GET" and target.query == "id=ui-fixture":
                    suggestions.append(target.query)
                    if len(suggestions) == 2:
                        return route.fulfill(status=202, json={"busy": True})
                    return route.fulfill(json=ai_fixture)
                denied.append((request.method, target.path))
                return route.abort()
            if request.method == "GET":
                return route.continue_()
            if request.method == "POST" and target.path == "/studio":
                data = request.post_data_json
                if data["action"] == "verify" or (data["action"] == "train" and data["source"] == "synthetic"):
                    return route.continue_()
            if request.method == "POST" and target.path == "/instances":
                sent.append(request.post_data_json)
                return route.continue_()
        denied.append((request.method, target.path))
        route.abort()

    def save(button, action):
        with page.expect_response(lambda r: r.url.endswith("/instances") and r.request.method == "POST") as result:
            (find(button) if isinstance(button, str) else button).click()
        response = result.value
        data = response.json()
        assert response.ok and data["order_enabled"] is False, (action, response.status, data.get("error"))
        assert sent[-1]["action"] == action
        expect(find("#ix-work")).to_be_enabled()
        expect(find("#ix-error")).to_be_hidden()
        return data

    def shot(name):
        layout(page)
        if folder:
            folder.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=folder / (name + ".png"), full_page=True)

    find = page.locator
    page.route("**/*", restrict)
    try:
        initial = api(page, "/state")
        if not restart:
            find("#show-memory").click()
            find("#mem-text").fill("미국 양자컴퓨터 테마 만들어줘")
            find("#mem-theme").click()
            expect(find("#ix-text")).to_have_value("미국 양자컴퓨터 테마 만들어줘")
            assert not sent
            proposed = save("#ix-preview", "theme_draft")
            assert not proposed["watch"] and len(proposed["draft"]["waiting"]) == 1
            ai_fixture = proposed
            ai_fixture["draft"]["members"][0]["reason"] = "화면 시험용 로컬 AI 분류"
            find("#ix-suggest").click()
            expect(find("#ix-members")).to_contain_text("화면 시험용 로컬 AI 분류")
            assert len(suggestions) == 3 and suggestions[0]["action"] == "theme_draft"
            assert len(sent) == 1 and not api(page, "/instances")["watch"]
            ai_fixture = None
            print("PASS intercepted local AI draft, 202 then 200, no model call or automatic save", flush=True)
            find("#ix-exclude").fill("QUBT")
            expect(find("#ix-apply")).to_be_hidden()
            save("#ix-preview", "theme_draft")
            state = save("#ix-apply", "theme_save")
            assert len(state["watch"]) == 3 and len(state["themes"]) == 1
            find("#ix-text").fill("국내외 첨단기술")
            proposed = save("#ix-preview", "theme_draft")
            assert proposed["draft"]["shared"] == ["US:IONQ"]
            state = save("#ix-save", "theme_save")
            assert len(state["watch"]) == 3 and not state["themes"][-1]["applied"]
            latest = find("#ix-theme-list .ix-card").first
            state = save(latest.get_by_text("SOI 반영", exact=True), "theme_apply")
            shared = next(w for w in state["watch"] if w["symbol"] == "US:IONQ")
            assert len(shared["reasons"]) == 2 and sum(w["waiting"] for w in state["watch"]) == 1
            find("#ix-manual").fill("005930")
            state = save("#ix-add", "theme_manual")
            assert any(w["manual"] and w["symbol"] == "KR:005930" for w in state["watch"])
            shot("instance-themes")
            kr = save("#ix-sync-KR", "sync")["presets"]["KR"]["symbols"]
            us = save("#ix-sync-US", "sync")["presets"]["US"]["symbols"]
            find("#show-feed").click()
            find("#feed-risk").fill("005380")
            find("#feed-preset").click()
            expect(find("#feed-symbols")).to_have_value(", ".join(kr))
            expect(find("#feed-risk")).to_have_value("005380")
            find("#show-settings").click()
            find("#us-preset").click()
            expect(find("#us-symbols")).to_have_value(", ".join(us))
            assert api(page, "/us")["symbols"] != us
            print("PASS chat handoff, candidate preview, shared SOI, required opt-in collector presets", flush=True)

            find("#show-instances").click()
            first = find("#ix-theme-list .ix-card").last
            first.get_by_text("레시피 만들기").click()
            find("#ix-name").fill("양자 비교")
            find('#ix-overrides input[value="US:IONQ"]').check()
            find('[aria-label="US:IONQ 개별 주기"]').select_option("15")
            state = save("#ix-recipe-save", "recipe_save")
            first_recipe = state["recipes"][0]
            assert first_recipe["overrides"]["US:IONQ"]["interval"] == 15
            find("#ix-recipe-list").get_by_text("수정", exact=True).click()
            find("#ix-interval").select_option("1")
            state = save("#ix-recipe-save", "recipe_save")
            assert state["recipes"][-1]["id"].endswith("@2") and state["recipes"][0] == dict(first_recipe, latest=False)
            find("#ix-old-recipes").check()
            expect(find("#ix-recipe-list .ix-card")).to_have_count(2)
            shot("instance-recipes")
            find("#ix-recipe-list .ix-card").last.get_by_text("계좌 연결").click()
            find("#ix-account").select_option("paper-kiwoom")
            expect(find("#ix-start")).to_be_disabled()
            find("#ix-account").select_option("replay-kiwoom")
            find('#ix-symbols input[value="US:RGTI"]').uncheck()
            find("#ix-cost").fill("25")
            state = save("#ix-start", "start")
            run = state["instances"][0]
            assert run["recipe_id"] == first_recipe["id"] and run["cost_bps"] == 25 and len(run["symbols"]) == 2
            assert all(r["signal"] == "보류" and r["return_pct"] is None for r in run["results"])
            find("#ix-account").select_option("replay-alpaca")
            find("#ix-capital").fill("5000")
            find("#ix-cost").fill("1")
            state = save("#ix-start", "start")
            assert state["instances"][0] == run and state["instances"][1]["account_id"] == "replay-alpaca"
            assert state["instances"][1]["capital"] == 5000 and state["instances"][1]["cost_bps"] == 1
            expect(find("#ix-results table")).to_have_count(2)
            save(find("#ix-run-list .ix-card").first.get_by_text("저장 시세 재평가"), "refresh")
            shot("instance-observations")
            print("PASS recipe versions, per-symbol override, two isolated accounts, missing bars, five widths", flush=True)

            find("#ix-tab-themes").click()
            first.get_by_text("수정", exact=True).click()
            find("#ix-exclude").fill("QUBT, QBTS")
            save("#ix-preview", "theme_draft")
            state = save("#ix-apply", "theme_save")
            assert len(state["themes"][-1]["symbols"]) == 2 and state["instances"][0]["symbols"] == run["symbols"]
            assert any(w["symbol"] == "US:QBTS" for w in state["watch"])
            find("#ix-tab-runs").click()
            save(find("#ix-run-list .ix-card").last.get_by_text("중지", exact=True), "stop")
        else:
            find("#show-instances").click()
            expect(find("#ix-work")).to_be_enabled()
            find("#ix-tab-runs").click()
            expect(find("#ix-run-list")).to_contain_text("일시정지")
            state = api(page, "/instances")
            assert [i["status"] for i in state["instances"]] == ["stopped", "paused"]
            latest = find("#ix-run-list .ix-card").first
            state = save(latest.get_by_text("다시 시작"), "resume")
            assert [i["status"] for i in state["instances"]] == ["stopped", "running"]
            save(latest.get_by_text("중지", exact=True), "stop")
            state = save(latest.get_by_text("보관", exact=True), "archive")
            assert len(state["instances"]) == 1 and not any(w["symbol"] == "US:QBTS" for w in state["watch"])
            expect(find("#ix-run-list .ix-card")).to_have_count(1)
            print("PASS pinned targets, restart pause, isolated resume, stop and archive", flush=True)
            find("#show-studio").click()
            find("#rl-source").select_option("synthetic")
            find("#rl-epochs").fill("2")
            find("#rl-train").click()
            expect(find("#rl-verify")).to_be_enabled(timeout=35000)
            find("#rl-verify").click()
            expect(find("#rl-status")).to_have_text("재생 일치", timeout=30000)
            find("#show-instances").click()
            expect(find("#ix-work")).to_be_enabled()
            find("#ix-tab-themes").click()
            find("#ix-theme-list .ix-card").filter(has_text="첨단기술").get_by_text("레시피 만들기").click()
            expect(find("#ix-region")).to_have_value("KR")
            expect(find("#ix-policy option")).to_have_count(7)
            find("#ix-interval").select_option("1")
            expect(find("#ix-policy option")).to_have_count(1)
            find("#ix-interval").select_option("5")
            find("#ix-policy").select_option(index=1)
            find("#ix-policy-meta summary").click()
            expect(find("#ix-meta")).to_contain_text("학습 실행")
            expect(find("#ix-meta")).to_contain_text("산출물 해시")
            model = find("#ix-policy").input_value()
            assert model.startswith("q:")
            state = save("#ix-recipe-save", "recipe_save")
            assert state["recipes"][-1]["policy_id"] == model
            find("#ix-recipe-list .ix-card").first.get_by_text("계좌 연결").click()
            state = save("#ix-start", "start")
            assert all(r["policy_id"] == model for r in state["instances"][-1]["results"])
            print("PASS synthetic Studio train, verify, six Q choices on KR 5m, pinned model replay", flush=True)
        assert len({body["request_id"] for body in sent}) == len(sent)
        assert not denied, denied
        after = api(page, "/state")
        assert after["mode"] == "off" and all(initial[k] == after[k] for k in ("cash", "assets", "reserved", "count"))
    finally:
        page.unroute("**/*", restrict)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-recipes-ui-") as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe, Path(tmp) / "Argos.exe"))
        print("Argos.exe SHA256", sha256(binary.read_bytes()).hexdigest(), flush=True)
        db = Path(tmp) / "recipes-test.sqlite3"
        browser = pw.chromium.launch(channel="msedge", headless=True)
        try:
            for restarting in (False, True):
                with isolated_app(binary, browser, profile_args=("--db", str(db)), start_dashboard=True) as page:
                    exercise(page, restarting, args.screenshots)
        finally:
            browser.close()
