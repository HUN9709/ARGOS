"""Exercise the frozen reinforcement learning lab in Edge with a disposable paper account."""
from argparse import ArgumentParser
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

from verify_phase1_ui import ROOT, command, isolated_app
from verify_phase2_ui import capture
from verify_phase3_ui import verify_paper


def result(page, scenario):
    find = page.locator
    find(f'#lab-result[data-scenario="{scenario}"]:visible, #lab-error:visible').first.wait_for(
        state="visible", timeout=120000)
    expect(find("#lab-error")).to_be_hidden()
    expect(find("#lab-working")).to_be_hidden()
    expect(find("#lab-download")).to_be_enabled()
    state = json.loads(page.evaluate("""async () => {
        const token = document.querySelector('meta[name="argos-session"]').content;
        const response = await fetch('/lab', {headers: {'X-Argos-Session':token}});
        if (!response.ok) throw new Error('Lab HTTP ' + response.status);
        return response.text();
    }"""))
    assert state["status"] == "done" and state["progress"] == 100
    report = state["report"]
    assert report["scenario"] == scenario and report["gaps"] == (9 if scenario == "gap" else 0)
    assert report["source"] == "synthetic" and report["llm"] == "fixture"
    assert report["gate"]["promoted"] is False
    assert [len(report["periods"][key]) for key in ("train", "validation", "test")] == [3, 1, 2]
    assert len(report["seeds"]) == 3 and len(report["runs"]) == 36
    expect(find("#lab-result")).to_have_attribute("data-run-id", report["run_id"])
    expect(find("#lab-scenario")).to_have_value(scenario)
    expect(find("#lab-decision")).to_have_text(report["gate"]["decision"])
    expect(find("#lab-criteria li")).to_have_count(len(report["gate"]["criteria"]))
    expect(find("#lab-training tr")).to_have_count(3)
    expect(find("#lab-rows tr")).to_have_count(6)
    expect(find("#lab-chart polyline.series")).to_have_count(6)
    if scenario == "gap":
        expect(find("#lab-gap")).to_be_visible()
        expect(find("#lab-chart .gap-mark").first).to_be_visible()
    else:
        expect(find("#lab-gap")).to_be_hidden()
        expect(find("#lab-chart .gap-mark")).to_have_count(0)
    return report


def verify_download(page, report, path):
    with page.expect_download(timeout=35000) as event:
        page.locator("#lab-download").click()
    event.value.save_as(path)
    saved = json.loads(path.read_bytes())
    checksum = saved.pop("checksum")
    raw = json.dumps(saved, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
    assert hashlib.sha256(raw.encode()).hexdigest() == checksum
    assert saved["summary"] == report
    sessions = saved["dataset"]["sessions"]
    # Each day also includes a final valuation frame after its last decision.
    assert len(sessions) == 6 and len(saved["inputs"]) == sum(len(s["times"]) + 1 for s in sessions)
    assert set(saved["checkpoints"]) == {str(seed) for seed in report["seeds"]}
    assert len(saved["logs"]) == len(report["runs"])
    for run in report["runs"]:
        log = saved["logs"][f"{run['period']}-{run['seed']}-{run['strategy']}"]
        assert len(log) == len(run["trace"]) == len(run["curve"]) - 1
        assert run["metrics"]["ai_cost"] == 0
        gaps = [step for step in log if step["end"] == "gap"]
        assert bool(gaps) == (report["scenario"] == "gap")
        for step in gaps:
            assert step["terminal"] and step["next_id"] is None and step["reward"] is None
        for step in log:
            for row in step["rows"]:
                if row["status"] == "filled":
                    assert not step["blocked"] and row["ready"] and 0 < row["qty"] <= 10
                    assert row["side"] != "buy" or row["candidate"]


def inspect_run(page, report, period, seed, strategy):
    find = page.locator
    find("#lab-period").select_option(period)
    find("#lab-seed").select_option(str(seed))
    button = find(f'#lab-legend button[data-strategy="{strategy}"]')
    button.click()
    expect(button).to_have_attribute("aria-pressed", "true")
    expect(find("#lab-chart polyline.current")).to_have_attribute("data-strategy", strategy)
    expect(find("#lab-rows tr.selected")).to_have_attribute("data-strategy", strategy)
    expect(find("#lab-scope")).to_contain_text("검증" if period == "validation" else "최종 평가")
    model = next(item for item in report["training"] if item["seed"] == seed)
    for key in ("model_id", "risk_id"):
        expect(find("#lab-ids")).to_contain_text(model[key])
    run = next(item for item in report["runs"] if item["period"] == period
               and item["seed"] == seed and item["strategy"] == strategy)
    expect(find("#lab-trace tr")).to_have_count(len(run["trace"]))
    index = next((i for i, t in enumerate(run["trace"]) if t["reward"] is None), 1)
    find("#lab-trace button").nth(index).click()
    expect(find("#lab-reason")).to_contain_text(run["trace"][index]["decision_id"])
    if report["scenario"] == "gap":
        expect(find("#lab-reason")).to_contain_text("연속 구간 종료")


def run(exe, browser, preview):
    with isolated_app(exe, browser) as page:
        for asset in ("lab.js", "lab.css"):
            with urlopen(page.url + asset, timeout=3) as response:
                assert response.read() == (ROOT/"modules"/"argos-interface"/asset).read_bytes(), asset
        find = page.locator
        command(page, "#paper")
        find("#staged").check()
        paper = command(page, "[data-action=buy]")
        assert paper["reserved"] > 0
        find("#show-lab").click()
        normal = result(page, "normal")
        verify_download(page, normal, exe.parent/"normal.json")
        if preview:
            capture(page, preview)
        for width in (1024, 768, 375):
            page.set_viewport_size({"width": width, "height": 820})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        if preview:
            capture(page, preview.with_name("mobile-phase4.png"))
        page.set_viewport_size({"width": 1380, "height": 1024})
        inspect_run(page, normal, "validation", normal["seeds"][-1], "E")
        verify_paper(page, paper)
        print("PASS normal training, 36 comparisons, validation trace, export checksum and widths")

        find("#show-lab").click()
        expect(find("#lab-run")).to_be_enabled()
        find("#lab-scenario").select_option("gap")
        find("#lab-run").click()
        gap = result(page, "gap")
        assert gap["run_id"] != normal["run_id"] and gap["data_digest"] != normal["data_digest"]
        inspect_run(page, gap, "test", gap["seeds"][0], "C")
        verify_download(page, gap, exe.parent/"gap.json")
        verify_paper(page, paper)
        print("PASS gap training, chart markers, terminal transitions and unchanged paper reservation")

    with isolated_app(exe, browser) as page:
        page.locator("#show-lab").click()
        assert result(page, "gap") == gap
        verify_download(page, gap, exe.parent/"restored.json")
        assert (exe.parent/"gap.json").read_bytes() == (exe.parent/"restored.json").read_bytes()
        verify_paper(page, paper, restarted=True)
    print("PASS restart, identical persisted archive and paper balances with trading off")
    for name in ("normal.json", "gap.json"):
        subprocess.run([sys.executable, "-B", str(ROOT/"argos_lab.py"), "--verify", str(exe.parent/name)],
                       check=True, timeout=45)
    print("PASS retraining from both Windows downloads")


def upgrade(previous, binary, browser):
    """Install two builds against the same disposable account, never the user's files."""
    folder = binary.parent/"upgrade"
    folder.mkdir()
    old = Path(shutil.copyfile(previous, folder/"Phase3.exe"))
    new = Path(shutil.copyfile(binary, folder/"Phase4.exe"))
    with isolated_app(old, browser) as page:
        command(page, "#paper")
        page.locator("#staged").check()
        paper = command(page, "[data-action=buy]")
        assert paper["reserved"] > 0
    with isolated_app(new, browser) as page:
        verify_paper(page, paper, restarted=True)
        page.locator("#show-lab").click()
        result(page, "normal")
        verify_paper(page, paper, restarted=True)
    print("PASS phase 3 to 4 upgrade with pending paper order and trading off")


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--exe", type=Path, default=ROOT/"Argos.exe")
    parser.add_argument("--preview", type=Path)
    parser.add_argument("--previous", type=Path, help="Optional phase 3 executable for upgrade test")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-p4-ui-") as tmp, sync_playwright() as pw:
        exe = Path(shutil.copyfile(args.exe, Path(tmp)/"Argos.exe"))
        print("Argos.exe SHA256", hashlib.sha256(exe.read_bytes()).hexdigest(), flush=True)
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            run(exe, edge, args.preview)
            if args.previous:
                upgrade(args.previous, exe, edge)
        finally:
            edge.close()
