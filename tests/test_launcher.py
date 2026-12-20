"""Exercise each isolated entry point, cross-repository contracts and local session."""
import json
import subprocess
import sys
import unittest

from app.argos_modules import directory, load
from argos_app import DEMOS, Session, unique_fields

ui_demo = load("interface.run").demo


class Composition(unittest.TestCase):
    def test_standalone_matches_integrated(self):
        for name, demo in dict(DEMOS, interface=ui_demo).items():
            with self.subTest(name=name):
                args = [sys.executable, "-B", "run.py"]
                if name == "interface":
                    args.append("--check")
                actual = subprocess.check_output(args, cwd=directory(name),
                                                 stdin=subprocess.DEVNULL, timeout=20)
                self.assertEqual(json.loads(actual), json.loads(json.dumps(demo())))

    def test_recipe_exports_match_investment_fixtures(self):
        script = """const R=require('./recipes.js');
        console.log(JSON.stringify(['openai','anthropic'].map((provider,index)=>
          R.recipe('selection',{provider,ttl_seconds:300},index+1))))"""
        actual = subprocess.check_output(["node", "-e", script], cwd=directory("interface"))
        for item, filename in zip(json.loads(actual), ("recipe.json", "recipe-claude.json")):
            fixture = directory("investment") / filename
            self.assertEqual(item, json.loads(fixture.read_text(encoding="utf-8")))


class Modes(unittest.TestCase):
    def setUp(self):
        self.app = Session()
        self.addCleanup(self.app.close)

    def run_action(self, action):
        args = dict(symbol="005930", qty=1) if action in ("buy", "sell") else {}
        return self.app.command(action, self.app.revision, **args)["state"]

    def test_paper_stop_and_start_again(self):
        self.assertEqual(self.app.state()["mode"], "off")
        with self.assertRaises(ValueError):
            self.run_action("buy")
        self.run_action("paper")
        self.assertEqual(self.run_action("buy")["cash"], 9910000)
        self.assertEqual(self.run_action("off")["assets"][0]["held"], 1)
        with self.assertRaises(ValueError):
            self.run_action("sell")
        self.run_action("paper")
        self.assertEqual(self.run_action("sell")["cash"], 10000000)
        self.assertTrue(self.run_action("exit")["exiting"])
        new = Session()
        self.addCleanup(new.close)
        self.assertEqual((new.state()["mode"], new.state()["count"]), ("off", 0))

    def test_live_never_routes_and_modes_are_exclusive(self):
        self.run_action("review")
        for action in ("paper", "buy", "live"):
            with self.assertRaises(ValueError):
                self.run_action(action)
        self.run_action("off")
        self.run_action("paper")
        for action in ("live", "review"):
            with self.assertRaises(ValueError):
                self.run_action(action)
        self.assertFalse(self.app.state()["live_enabled"])
        self.assertEqual(self.app.ledger.snapshot()["count"], 0)

    def test_no_duplicate_or_out_of_bounds_orders(self):
        self.run_action("paper")
        with self.assertRaises(ValueError):
            self.run_action("sell")
        rev = self.app.revision
        self.run_action("buy")
        with self.assertRaises(ValueError):
            self.app.command("buy", rev, symbol="005930", qty=1)
        for _ in range(9):
            self.run_action("buy")
        with self.assertRaises(ValueError):
            self.run_action("buy")
        self.assertEqual(self.app.state()["assets"][0]["held"], 10)
        self.assertEqual(self.app.state()["count"], 10)
        with self.assertRaises(ValueError):
            json.loads('{"action":"buy","action":"sell"}', object_pairs_hook=unique_fields)

    def test_module_previews_do_not_change_account(self):
        before = self.app.state()
        for name in DEMOS:
            self.assertEqual(self.run_action(name), before)
