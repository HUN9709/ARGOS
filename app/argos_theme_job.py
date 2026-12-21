"""One user-requested loopback suggestion at a time. Only the controller commits a draft."""
from threading import Thread
from time import monotonic
from uuid import uuid4

from app.argos_modules import load
from app.argos_instance_store import Conflict


class Suggestion:
    lifetime = 90

    def __init__(self, key, digest, draft, names):
        self.id = uuid4().hex
        self.key, self.digest, self.draft = key, digest, draft
        self.started = monotonic()
        self.symbols, self.error = None, ""
        candidate = draft["candidate"]
        topic, market = candidate["topic"], candidate["market"]
        selected = {s:n for s,n in names.items() if market == "both" or s.startswith(market+":")}
        self.thread = Thread(target=self._generate, args=(topic, market, selected), daemon=True,
                             name="theme-suggestion")
        self.thread.start()

    def _generate(self, topic, market, names):
        try:
            self.symbols = load("ai.theme_suggest").suggest(topic, market, names)
        except Exception:
            # Do not return model text, process information or transport details to the browser.
            self.error = "로컬 AI 응답을 확인할 수 없습니다. Ollama와 qwen3:4b 설치 상태를 확인하세요."

    def check(self):
        if self.started + self.lifetime <= monotonic():
            raise Conflict("후보 요청이 만료됐습니다. 테마를 다시 확인하세요.")
        if self.error:
            raise Conflict(self.error)
