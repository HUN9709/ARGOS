"""Offline contracts across the intent, candidate, catalog and workspace adapters."""
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from app import argos_themes as api
from app.argos_instance_store import Workspace, empty
from app.argos_scope import open_scope


class Themes(unittest.TestCase):
    def setUp(self):
        self.state = empty()
        self.required = {}
        self.running = {}

    def view(self):
        return api.view(self.state, self.required, self.running)

    def act(self, action, **values):
        body = dict(action="theme_" + action, request_id="request-" + str(self.state["revision"]),
                    revision=self.state["revision"], **values)
        api.command(self.state, body, self.required, self.running)
        self.state["revision"] += 1
        return self.view()

    def save(self, text="미국 주식 중에서 양자컴퓨터 테마 하나 만들어줘", apply=True, **kw):
        preview = self.act("draft", text=text, **kw)["draft"]
        return self.act("save", draft_id=preview["id"], apply=apply)["themes"][-1]

    def test_chat_draft_save_only_then_apply(self):
        draft = self.act("draft", text="미국 양자컴퓨터 테마 만들어줘", market="", name="",
                         include=[], exclude=[], base="")["draft"]
        self.assertEqual(draft["added"], ["US:IONQ","US:RGTI","US:QBTS","US:QUBT"])
        self.assertEqual(draft["waiting"], ["US:QUBT"])
        self.assertEqual(self.view()["watch"], [])
        theme = self.act("save", draft_id=draft["id"], apply=False)["themes"][0]
        self.assertEqual(self.view()["watch"], [])
        self.assertIsNone(self.view()["draft"])
        watch = self.act("apply", theme=theme["id"], apply=True)["watch"]
        self.assertEqual([r["symbol"] for r in watch], theme["symbols"])
        self.assertEqual(sum(r["waiting"] for r in watch), 1)
        self.assertFalse(self.view()["watch_blocked"])

    def test_replacement_has_no_effect_until_explicit_apply(self):
        one = self.save()
        draft = self.act("draft", text="양자컴퓨터", base=one["id"], exclude=["QUBT"])["draft"]
        self.assertEqual(draft["removed"], ["US:QUBT"])
        result = self.act("save", draft_id=draft["id"], apply=False)
        first, second = result["themes"]
        self.assertTrue(first["applied"] and not first["latest"])
        self.assertEqual(first["symbols"], one["symbols"])
        self.assertEqual(second["id"], one["id"].split("@")[0] + "@2")
        self.assertFalse(second["applied"])
        self.assertEqual(len(result["watch"]), 4)
        self.assertEqual(len(self.act("apply", theme=second["id"], apply=True)["watch"]), 3)
        self.assertEqual(len(self.act("apply", theme=first["id"], apply=True)["watch"]), 4)
        with self.assertRaises(ValueError):
            self.act("draft", text="양자컴퓨터", base=first["id"])

    def test_excluded_symbol_does_not_reappear_on_refresh(self):
        one = self.save("미국 QUBT 제외하고 양자컴퓨터 테마 만들어줘", include=["QUBT"])
        two = self.save("양자컴퓨터", base=one["id"])
        self.assertNotIn("US:QUBT", two["symbols"])
        self.assertEqual(two["exclude"], ["US:QUBT"])
        self.assertEqual(two["include"], ["US:QUBT"])

    def test_two_themes_running_and_manual_have_independent_reasons(self):
        first = self.save()
        second = self.save("미국 첨단기술")
        self.running = {"US:IONQ":["obs-1","obs-2"]}
        result = self.act("manual", symbol="ionq", apply=True)
        ionq = next(r for r in result["watch"] if r["symbol"] == "US:IONQ")
        self.assertEqual(len(ionq["reasons"]), 5)
        self.act("archive", theme=first["id"])
        self.act("apply", theme=second["id"], apply=False)
        self.assertTrue(self.view()["watch"][0]["manual"])
        watch = self.act("manual", symbol="ionq", apply=False)["watch"]
        self.assertEqual(watch[0]["reasons"], ["관찰 obs-1","관찰 obs-2"])
        self.running.clear()
        self.assertFalse(self.view()["watch"])

    def test_disappearing_theme_does_not_remove_protected_watch(self):
        first = self.save("국내 반도체")
        self.required = {"KR:005930":["보유","미체결","위험 감시"], "KR:123456":["상태 미확인"]}
        result = self.act("archive", theme=first["id"])
        self.assertEqual({r["symbol"] for r in result["watch"]}, set(self.required))
        self.assertTrue(all(r["required"] for r in result["watch"]))
        self.assertTrue(result["themes"][0]["archived"])
        with self.assertRaises(ValueError):
            self.act("apply", theme=first["id"], apply=True)

    def test_required_missing_blocks_without_dropping_reasons(self):
        self.required = {"US:"+c:["보유"] for c in ("A","B","C","D")}
        result = self.view()
        self.assertTrue(result["watch_blocked"])
        self.assertEqual(len(result["watch"]), 4)
        self.assertEqual([r["symbol"] for r in result["watch"] if r["waiting"]], ["US:D"])

    def test_old_revision_clone_is_independent(self):
        first = self.save("국내 반도체")
        latest = self.save("반도체", base=first["id"], name="새 테마", exclude=["000660"])
        clone = self.act("clone", theme=first["id"], name="메모리")["themes"][-1]
        self.assertFalse(clone["applied"])
        self.assertEqual(clone["topic"], first["topic"])
        self.assertEqual(clone["symbols"], first["symbols"])
        with self.assertRaises(ValueError):
            self.act("archive", theme=first["id"])
        result = self.act("archive", theme=latest["id"])
        self.assertEqual([t["archived"] for t in result["themes"]], [True,True,False])
        self.assertEqual(len(self.act("apply", theme=clone["id"], apply=True)["watch"]), 3)

    def test_custom_names_and_unconfirmed_candidates(self):
        proposal = self.act("draft", text="관심주", market="US", include=["ABCD","005930"])["draft"]
        self.assertEqual(len(proposal["held"]), 2)
        self.assertFalse(proposal["symbols"])
        with self.assertRaises(ValueError):
            self.act("save", draft_id=proposal["id"], apply=True)
        with self.assertRaises(ValueError):
            self.act("manual", symbol="ABCD", apply=True)
        saved = self.save("관심주", market="US", include=["AAPL","US:AAPL","ABCD"])
        self.assertEqual(saved["symbols"], ["US:AAPL"])
        self.assertTrue(saved["members"][0]["manual"])

    def test_old_drafts_and_duplicate_save_are_rejected(self):
        first = self.act("draft", text="국내 반도체")["draft"]
        second = self.act("draft", text="미국 반도체")["draft"]
        with self.assertRaises(ValueError):
            self.act("save", draft_id=first["id"], apply=True)
        self.act("save", draft_id=second["id"], apply=True)
        with self.assertRaises(ValueError):
            self.act("save", draft_id=second["id"], apply=True)
        self.assertEqual(len(self.view()["themes"]), 1)

    def test_verified_symbols_are_supplied_by_server_only(self):
        self.state["verified_symbols"] = {"US:ABCD":"자료 확인", "KR:005930":"005930"}
        saved = self.save("직접 지정", market="both", include=["ABCD", "005930"])
        self.assertEqual([m["name"] for m in saved["members"]], ["자료 확인", "삼성전자"])
        with self.assertRaises(ValueError):
            self.act("draft", text="미국 나의 테마", verified_symbols={"US:ZZZZ":"비공식"})

    def test_other_actions_or_live_changes_invalidate_preview(self):
        draft = self.act("draft", text="미국 양자컴퓨터")["draft"]
        self.required = {"US:TSLA":["보유"]}
        with self.assertRaises(ValueError):
            self.act("save", draft_id=draft["id"], apply=True)
        self.required.clear()
        self.state["revision"] += 1
        self.assertIsNone(self.view()["draft"])
        with self.assertRaises(ValueError):
            self.act("save", draft_id=draft["id"], apply=True)

    def test_unrecognized_fields_and_invalid_types_do_not_mutate_state(self):
        first = self.save("국내 반도체")
        invalid = (("draft",dict(text="미국 AI", api_key="fake")), ("manual",dict(symbol="US:IONQ",apply=1)),
                   ("draft",dict(text="국내 반도체")), ("draft",dict(text="국내 테스트", name="12345678")),
                   ("archive",dict(theme=first["id"], account="other")), ("order",{}),
                   ("clone",dict(theme=first["id"], name=[])))
        for action, fields in invalid:
            before = deepcopy(self.state)
            with self.assertRaises(ValueError):
                self.act(action, **fields)
            self.assertEqual(self.state, before)
        with self.assertRaises(ValueError):
            api.command(self.state, dict(action="theme_archive", revision=0, theme=first["id"]), {}, {})

    def test_persisted_preview_and_interests_survive_reopen(self):
        with TemporaryDirectory() as root:
            scope = open_scope(Path(root) / "ledger.sqlite3", account="recipe-test")
            with closing(Workspace(scope, "local-ledger")) as db:
                state = db.load()
                api.command(state, dict(action="theme_draft", request_id="preview-1", revision=0,
                                        text="국내 반도체"), {}, {})
                db.save(state)
            with closing(Workspace(scope, "local-ledger")) as db:
                state = db.load()
                draft = api.view(state, {}, {})["draft"]
                api.command(state, dict(action="theme_save", request_id="save-001", revision=1,
                                        draft_id=draft["id"], apply=True), {}, {})
                db.save(state)
            with closing(Workspace(scope, "local-ledger")) as db:
                self.assertEqual(api.view(db.load(), {}, {}), api.view(state, {}, {}))
                self.assertEqual(len(api.view(state, {}, {})["watch"]), 3)

    def test_all_local_topics_reference_catalogued_instruments(self):
        for topic in self.view()["topics"]:
            draft = self.act("draft", text=topic, market="both")["draft"]
            self.assertTrue(draft["members"])
            self.assertFalse(draft["held"])
            self.assertTrue(all(m["known_at"] and m["reason"] for m in draft["members"]))

    def test_model_additions_preserve_manual_and_local_candidates(self):
        api.command(self.state, dict(action="theme_draft", text="미국 양자컴퓨터", revision=0,
                                     include=["AAPL"], exclude=["QUBT"]), {}, {})
        api.enrich(self.state, ["US:QUBT","US:IONQ","US:AAPL","US:IBM"], {}, {})
        self.state["revision"] += 1
        draft = self.view()["draft"]
        self.assertEqual(draft["added"], ["US:IONQ","US:RGTI","US:QBTS","US:AAPL","US:IBM"])
        self.assertEqual(draft["waiting"], ["US:AAPL","US:IBM"])
        self.assertIn("qwen3:4b", draft["members"][-1]["reason"])
        self.assertTrue(draft["members"][-2]["manual"])
        self.assertIn("예시", draft["members"][0]["reason"])
        self.assertFalse(self.view()["watch"])
        self.assertEqual(len(self.act("save", draft_id=draft["id"], apply=True)["watch"]), 5)

    def test_model_does_not_inherit_held_and_running_assets_outside_catalog(self):
        required = {"US:AAAA":["보유"]}
        running = {"US:BBBB":["obs-1"]}
        api.command(self.state, dict(action="theme_draft", text="미국 기술주", revision=0), required, running)
        before = deepcopy(self.state)
        for bad in (["US:AAAA"], ["US:BBBB"], ["KR:005930"], ["US:IONQ","US:IONQ"],
                    ["US:IONQ","US:ZZZZ"], ["AAPL"], None, [{}], ["US:AAPL"]*11):
            with self.assertRaises(ValueError):
                api.enrich(self.state, bad, required, running)
            self.assertEqual(self.state, before)
        api.enrich(self.state, ["US:IBM"], required, running)
        self.state["revision"] += 1
        self.assertEqual(self.view()["draft"]["symbols"], ["US:IBM"])
        with self.assertRaises(ValueError):
            api.enrich(self.state, ["US:IONQ"], {}, {})
