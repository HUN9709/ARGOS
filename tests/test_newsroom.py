"""Desktop research pipeline with synthetic feeds, keys and model output only."""
import json
import threading
import unittest
from unittest.mock import patch

from app.argos_keys import KeyErrorLocal, _paste_template
from app.argos_newsroom import Newsroom, ModelKey, PAID, MEMORY, LIMIT, feeds, models
from app.argos_scope import open_scope


class FakeVault:
    enabled = True

    def __init__(self):
        self.registered = False
        self.shown = False

    def exists(self):
        return self.registered

    def credential(self):
        if not self.registered:
            raise KeyErrorLocal
        return "synthetic-credential"

    def paste(self, stop, account):
        if not stop.wait(3):
            raise AssertionError

    def show_paste(self):
        self.shown = True

    def delete(self):
        self.registered = False


REPLY = dict(eligible=True, score=.25, reason="합성 근거")


class NewsroomTests(unittest.TestCase):
    def setUp(self):
        self.scope = open_scope(":memory:")
        self.vaults = {k: FakeVault() for k in PAID}
        self.room = Newsroom(self.scope, "test", vaults=self.vaults)
        self.addCleanup(self.room.close)

    def invoke(self, action, **kwargs):
        return self.room.command(dict(kwargs, action=action, revision=self.room.revision))

    def idle(self):
        if self.room.thread:
            self.room.thread.join(3)
        state = self.room.state()
        self.assertFalse(state["busy"])
        return state

    def finish(self, action, **kwargs):
        self.invoke(action, **kwargs)
        return self.idle()

    def collect(self):
        return self.finish("collect", source="demo")["stories"]

    def test_starts_offline_and_rejects_credentials_in_http_payloads(self):
        with patch.object(feeds, "fetch") as network, patch.object(models, "fetch_once") as llm:
            self.assertFalse(self.room.state()["order_enabled"])
            self.assertEqual(self.room.state()["stories"], [])
            for data in [dict(action="collect", source="https://example.com/"),
                         dict(action="collect", source="demo", key="abc"),
                         dict(action="paste", provider="openai", secret="abc"),
                         dict(action="paste", provider="mock"), dict(action="buy")]:
                with self.assertRaises(ValueError):
                    self.invoke(**data)
            self.assertEqual(len(self.collect()), 4)
            network.assert_not_called()
            llm.assert_not_called()

    def test_registered_state_is_local_and_no_provider_fallback(self):
        rid = self.collect()[0]["id"]
        with patch.object(models, "fetch_once") as llm:
            for confirmed in (True, False, 1):
                with self.assertRaises(ValueError):
                    self.invoke("analyze", provider="openai", story_id=rid, confirmed=confirmed)
            self.vaults["openai"].registered = True
            for confirmed in (False, 1):
                with self.assertRaises(ValueError):
                    self.invoke("analyze", provider="openai", story_id=rid, confirmed=confirmed)
            self.assertEqual(self.room.state()["budget"]["used"], 0)
            llm.assert_not_called()
            self.finish("delete", provider="openai")
            self.assertFalse(self.vaults["openai"].registered)

    def test_demo_and_expiry_at_boundary(self):
        demo = self.collect()
        state = self.finish("analyze", story_id=demo[0]["id"], provider="mock", confirmed=False)
        row = state["results"][0]
        self.assertTrue(row["eligible"])
        self.assertEqual(row["symbol"], "005930")
        self.assertEqual(row["score"], 0)
        self.assertLess(row["available_at"], row["forecast_end"])
        with patch("app.argos_newsroom._now", return_value=row["expires_at"]):
            expired = self.room.state()["results"][0]
            self.assertTrue(expired["expired"])
            self.assertFalse(expired["eligible"])
        state = self.finish("analyze", story_id=demo[2]["id"], provider="mock", confirmed=False)
        self.assertFalse(state["results"][0]["eligible"])
        self.assertFalse(state["order_enabled"])

    def test_unlinked_has_no_prompt_and_remapped_id_is_distinct(self):
        article = self.collect()[-1]
        self.assertEqual(article["prompt"], "")
        with self.assertRaises(ValueError):
            self.invoke("analyze", provider="mock", story_id=article["id"], confirmed=False)
        with self.assertRaises(ValueError):
            self.invoke("link", story_id=article["id"], symbol="123456")
        chosen = self.finish("link", story_id=article["id"], symbol="005930")["stories"][-1]
        self.assertNotEqual(article["id"], chosen["id"])
        self.assertEqual(chosen["symbol"], "005930")
        self.assertIn(chosen["id"], chosen["prompt"])
        with self.assertRaises(ValueError):
            self.invoke("link", story_id=chosen["id"], symbol="000660")

    def test_manual_tool_round_trip_only_accepts_one_bound_answer(self):
        article = self.collect()[0]
        rid = article["id"]
        answer = json.dumps(dict(REPLY, story_id=rid))
        for provider in ("codex", "claude_code"):
            state = self.finish("import", story_id=rid, provider=provider, answer=answer)
            self.assertFalse(state["error"])
            self.assertEqual(state["results"][0]["provider"], provider)
            self.assertIsNone(state["results"][0]["cost_usd"])
        for bad in ("", "x"*4097, answer[:-1] + ', "score": 1}', answer.replace(rid, "0"*32),
                    json.dumps(dict(REPLY, story_id=rid, reason="sk-" + "f"*32))):
            with self.assertRaises(ValueError):
                self.invoke("import", provider="codex", story_id=rid, answer=bad)
        for invalid in (dict(score=5), dict(score=True), dict(buy=True), dict(reason="  ")):
            result = self.finish("import", provider="codex", story_id=rid,
                                 answer=json.dumps(dict(REPLY, story_id=rid, **invalid)))
            self.assertTrue(result["error"])
            self.assertEqual(len(result["results"]), 2)

    def test_failed_feed_keeps_previous_stories_and_throttles_same_source(self):
        prior = self.collect()
        with patch.object(feeds, "fetch", side_effect=OSError("private-text")) as network:
            state = self.finish("collect", source="news")
            self.assertTrue(state["error"])
            self.assertNotIn("private-text", str(state))
            self.assertEqual(state["stories"], prior)
            with self.assertRaises(ValueError):
                self.invoke("collect", source="news")
            network.assert_called_once_with(feeds.FEEDS["news"][1], rss=True)

    def test_cross_provider_budget_reserves_before_work_and_survives_clear(self):
        rid = self.collect()[0]["id"]
        for vault in self.vaults.values():
            vault.registered = True

        def reply(spec, event, *, send, credential, meter):
            if spec["provider"] == "openai":
                raise TimeoutError(credential)
            meter.update(cost_usd=.123, input_tokens=11, output_tokens=22)
            return json.dumps(REPLY), None

        with patch.object(models, "fetch_once", side_effect=reply) as llm:
            for i, name in enumerate(("openai", "anthropic", "openai"), 1):
                state = self.invoke("analyze", provider=name, story_id=rid, confirmed=True)
                self.assertEqual(state["budget"]["used"], i)
                self.assertTrue(state["busy"])
                state = self.idle()
                self.assertEqual(bool(state["error"]), name == "openai")
                self.assertNotIn("synthetic-credential", str(state))
            self.assertEqual(state["results"][0]["cost_usd"], .123)
            self.assertEqual(state["budget"]["attempts"][0]["status"], "failed")
            self.assertIsNone(state["budget"]["attempts"][0]["cost_usd"])
            self.assertEqual(self.finish("clear")["budget"]["remaining"], 0)
            rid = self.collect()[0]["id"]
            with self.assertRaises(ValueError):
                self.invoke("analyze", provider="anthropic", story_id=rid, confirmed=True)
            self.assertEqual(llm.call_count, LIMIT)

    def test_busy_or_duplicate_command_never_duplicates_payment(self):
        rid = self.collect()[0]["id"]
        self.vaults["openai"].registered = True
        command = dict(action="analyze", revision=self.room.revision, story_id=rid, provider="openai",
                       confirmed=True)
        release = threading.Event()

        def reply(*args, **kwargs):
            release.wait(2)
            return json.dumps(REPLY), None

        with patch.object(models, "fetch_once", side_effect=reply) as llm:
            self.room.command(command)
            with self.assertRaises(ValueError):
                self.room.command(command)
            with self.assertRaises(ValueError):
                self.invoke("clear")
            release.set()
            self.idle()
            with self.assertRaises(ValueError):
                self.room.command(command)
            llm.assert_called_once()
            self.assertEqual(self.room.state()["budget"]["used"], 1)

    def test_local_result_does_not_automatically_send_memory_elsewhere(self):
        story = self.collect()[0]
        with patch.object(models, "ollama_once", return_value=(json.dumps(REPLY), None)) as local:
            state = self.finish("analyze", story_id=story["id"], provider="ollama", confirmed=False)
            local.assert_called_once()
            self.assertEqual(state["results"][0]["cost_usd"], 0)
        for _ in range(MEMORY):
            state = self.finish("analyze", story_id=story["id"], provider="mock", confirmed=False)
        self.assertEqual(state["memory"], dict(scope="session", count=MEMORY, limit=MEMORY, external=False))
        self.assertTrue(all(row["provider"] == "mock" for row in state["results"]))
        self.assertNotIn(REPLY["reason"], state["stories"][0]["prompt"])
        state = self.finish("clear")
        self.assertEqual((state["results"], state["stories"]), ([], []))

    def test_cancel_a_dialog_only_for_the_selected_provider(self):
        self.invoke("paste", provider="openai")
        with self.assertRaises(ValueError):
            self.invoke("cancel_paste", provider="anthropic")
        self.invoke("show_paste", provider="openai")
        self.assertTrue(self.vaults["openai"].shown)
        self.invoke("cancel_paste", provider="openai")
        self.assertFalse(self.idle()["error"])
        self.assertFalse(self.vaults["openai"].registered)

    def test_model_keys_bound_to_provider_and_profile(self):
        left = ModelKey(self.scope, "a", "openai")
        right = ModelKey(self.scope, "a", "anthropic")
        other = ModelKey(self.scope, "b", "openai")
        self.assertEqual(len({left.target, right.target, other.target}), 3)
        self.assertFalse(left.enabled)
        for manager, prefix, wrong in [(left, "sk-", right), (right, "sk-ant-", left)]:
            value = prefix + "t"*24
            self.assertEqual(manager.validate(value), value)
            with self.assertRaises(KeyErrorLocal):
                wrong.validate(value)
            template = _paste_template("test", service=PAID[manager.provider]).raw
            self.assertNotIn("App Secret".encode("utf-16le"), template)
            self.assertIn(PAID[manager.provider].encode("utf-16le"), template)

    def test_closing_disables_further_work(self):
        self.room.close()
        with self.assertRaises(ValueError):
            self.invoke("collect", source="demo")
