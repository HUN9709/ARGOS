"""Simultaneous chat, unknown local order and automatic observation in a disposable Windows profile."""
from argparse import ArgumentParser
from contextlib import closing
import hashlib
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory

import verify_phase51_ui as broker
import verify_phase52_ui as feed
from verify_phase54_ui import api, click, expect, isolated_app, observe, sync_playwright
from verify_intraday import verify


def run(binary, browser):
    db = binary.parent / "ARGOS" / "paper.sqlite3"
    assert not db.exists()
    with isolated_app(binary, browser) as page:
        find = page.locator
        assert not broker.enter(page)["enabled"]
        broker.click(page, "send")
        find("#broker-symbol").select_option("000660")
        find("#broker-qty").fill("3")
        find("#broker-ack").select_option("lost_partial")
        broker.click(page, "buy")
        initial = broker.click(page, "advance")
        assert initial["orders"][0]["status"] == "UNKNOWN" and initial["reserved"] == 600600

        find("#show-memory").click()
        find("#mem-text").fill("양자컴퓨터 관련주도 찾아보자")
        click(page, "#mem-send", "/memory")
        job = click(page, "#mem-research", "/memory")["job"]
        assert job["completed"] == 10
        with closing(sqlite3.connect(str(db)+".memory.sqlite3", timeout=.5)) as locked:
            locked.execute("BEGIN EXCLUSIVE")
            try:
                assert api(page, "/memory") in (409,503)
                assert not api(page, "/gateway")["can_send"]
                assert api(page, "/state")["mode"] == "off"
                assert not feed.enter(page)["registered"]
                raw = feed.request(page, "sample")
                find("#feed-inspect").click()
                expect(find("#observation-view")).to_be_visible()
                expect(find("#obs-result")).to_have_attribute("data-run-id", raw["run_id"], timeout=12000)
                expect(find("#obs-verify")).to_be_enabled()
            finally:
                locked.rollback()
        snapshot = api(page,"/observation")
        assert len(snapshot["recent"]) == 1 and snapshot["report"]["complete"]
        assert snapshot["report"]["evaluation"]["valid"] > 0
        assert not snapshot["order_enabled"] and snapshot["report"]["rehearsal"] is None
        assert api(page, "/memory")["job"]["completed"] == 10
        print("PASS locked memory while collecting synthetic feed, automatic observation, one unknown order", flush=True)

    with isolated_app(binary, browser) as page:
        find = page.locator
        assert api(page, "/state")["mode"] == "off"
        reopened = broker.enter(page)
        assert reopened["needs_reconcile"] and not reopened["enabled"]
        assert reopened["reserved"] == 600600 and reopened["orders"] == initial["orders"]
        find("#show-memory").click()
        expect(find("#mem-count")).to_contain_text("10 / 15")
        find("#mem-handoff").check()
        click(page, "#mem-apply", "/memory")
        resumed = click(page, "#mem-resume", "/memory")["job"]
        assert resumed["results"][:10] == job["results"] and resumed["completed"] == 15
        find("#show-observation").click()
        restored = observe(page, "verify")
        assert restored["evaluation"] == snapshot["report"]["evaluation"]
        assert len(api(page,"/observation")["recent"]) == 1
        broker.enter(page)
        broker.click(page, "reconcile")
        final = broker.click(page, "advance")
        assert final["counts"]["sent"] == 1 and final["counts"]["fills"] == 1
        assert final["positions"]["000660"] == 1 and final["reserved"] == 400400
        assert not final["enabled"] and api(page, "/state")["count"] == 0
        print("PASS restart, research resumed 5, no order resubmission, 1 fill, reserved 400400", flush=True)

    report = verify(db, raw["run_id"])
    assert report["verified"] and report["app_verified"] and report["no_send"]
    assert not report["phase523_passed"] and not report["phase53_passed"]
    print("PASS read-only replay of packaged run with live credit denied", flush=True)


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--exe", required=True, type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-54-recovery-") as folder, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe, Path(folder) / "Argos.exe"))
        print("Argos.exe SHA256", hashlib.sha256(binary.read_bytes()).hexdigest(), flush=True)
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            run(binary, edge)
        finally:
            edge.close()
