"""Record a synthetic session through Feed, then replay it in an isolated Windows build."""
from argparse import ArgumentParser
from contextlib import closing
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from verify_phase522 import offline, rows, CODE, at, ACCOUNT
from verify_phase52_ui import isolated_app, enter, request, api, expect, sync_playwright


def record(path):
    feed, client = offline(path)
    calls = []
    stamp = [at(-500)]

    def stream(symbols, stop):
        calls.append(symbols)
        for event in rows():
            # Use the actual idle timer and stop command for the two final events.
            if event["kind"] == "clock":
                stamp[0] = event["collected"]
                client.ready.set()
                stop.wait(15)
                return
            yield event

    with closing(feed), patch.object(client, "stream", stream), patch("app.argos_feed.now", lambda: stamp[0]):
        feed.command(ACCOUNT, dict(action="stream", revision=0, wait_ms=2000, capacity=1, symbols=[CODE], risk=[]))
        assert client.ready.wait(45)
        for _ in range(100):
            state = feed.state(ACCOUNT)
            if len(state["report"]["decisions"]) == 78:
                break
            time.sleep(.05)
        assert state["busy"] and state["connected"] and calls == [[CODE]]
        decisions = state["report"]["decisions"]
        assert len(decisions) == 78 and all(d["eligible"] for d in decisions)
        stamp[0] = at(23403000)
        feed.command(ACCOUNT, dict(action="stop", revision=state["revision"]))
        feed.thread.join(5)
        end = feed.state(ACCOUNT)["report"]
        assert end["last_seq"] == 117009 and end["segments"] == 2 and end["complete"]
        print("PASS exact segment transition with 1 subscription and 78 decisions before stop", flush=True)
        return end


def run(binary, browser):
    path = binary.parent / "ARGOS" / "paper.sqlite3"
    path.parent.mkdir()
    end = record(path)
    with isolated_app(binary, browser) as page:
        status = enter(page)
        assert status["report"] == end and not status["connected"] and not status["live"]["order_enabled"]
        expect(page.locator("#feed-decisions tr")).to_have_count(78)
        expect(page.locator("#feed-apply")).to_be_enabled()
        assert request(page, "replay") == dict(end, verified=True)
        page.locator("#feed-apply").click()
        expect(page.locator("#feed-wait")).to_have_value("110")
        assert api(page, "/feed")["report"]["wait_ms"] == 2000
        assert api(page, "/state")["mode"] == "off"
        print("PASS Windows 117009 events replay / 78 decisions / 110ms applied only to next session", flush=True)


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--exe", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-day522-") as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe, Path(tmp) / "Argos.exe"))
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            run(binary, edge)
        finally:
            edge.close()
