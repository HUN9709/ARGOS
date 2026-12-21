"""Profile-scoped Jev key and per-run responses for local depth research."""
import json
import re
from threading import Lock

from app.argos_keys import CredentialStore, KeyErrorLocal, _paste_dialog
from app.argos_modules import load


jev = load("ai.jev")
LIMIT = 10
_BAD = "비교 모델과 저장 응답의 시각, 판단, 지연 시간을 확인하세요."
_KEY = "Windows 자격 증명 관리자에 TypeSafe Jev 전용 키를 등록하세요."
_FAILURE = "Jev 연구 호출에 실패했습니다. 등록 상태와 응답을 확인하세요."


class JevKey:
    """The app supplies its default profile binding. The browser never receives the key."""
    _marker = "ARGOS-jev-research-v1"

    def __init__(self, binding):
        if type(binding) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", binding):
            raise KeyErrorLocal(_KEY)
        self._vault = CredentialStore(binding, False)
        self._vault.target = "ARGOS/Research/Jev/" + binding

    @classmethod
    def _validate(cls, key):
        if (type(key) is not str or not re.fullmatch(r"[!-~]{8,512}", key)
                or key == cls._marker):
            raise KeyErrorLocal(_KEY)
        return key

    def exists(self):
        return self._vault.exists()

    def read(self):
        try:
            key, marker = self._vault.read()
            if marker == self._marker:
                return self._validate(key)
        except (KeyErrorLocal, OSError, ValueError):
            pass
        raise KeyErrorLocal(_KEY)

    def paste(self, stop):
        if stop.is_set():
            return
        self._vault._api()
        key = _paste_dialog(stop, "default", self._vault._show, service="TypeSafe Jev",
                            validate=self._validate)
        if not stop.is_set():
            self._vault.write(self._validate(key), self._marker)

    def show_paste(self):
        self._vault.show_paste()

    def delete(self):
        self._vault.delete()


def _unique(items):
    row = dict(items)
    if len(row) != len(items):
        raise ValueError
    return row


def _timestamp(stamp):
    if type(stamp) is not int or not 0 < stamp < 2**53:
        raise ValueError(_BAD)
    return stamp


def _result(row):
    if (type(row) is not dict or row.keys() != {"action", "latency_ms"}
            or type(row["action"]) is not str or row["action"] not in ("BUY", "SELL", "HOLD")
            or type(row["latency_ms"]) is not int or not 0 <= row["latency_ms"] <= 60_000):
        raise ValueError(_BAD)
    return row.copy()


def _parse(text):
    if type(text) is not str or len(text) > 256 * 1024:
        raise ValueError(_BAD)
    try:
        rows = json.loads(text, object_pairs_hook=_unique) if text.strip() else []
        if type(rows) is not list or len(rows) > 1_000:
            raise ValueError
        result = {}
        for row in rows:
            if type(row) is not dict:
                raise ValueError
            stamp = _timestamp(row.pop("ts"))
            if stamp in result:
                raise ValueError
            result[stamp] = _result(row)
        return result
    except (KeyError, ValueError, RecursionError):
        pass
    raise ValueError(_BAD)


class Responses:
    """Create once per authorized single-symbol replay. Never reuse across experiments."""
    def __init__(self, model, answers, key_reader=None):
        self._saved = _parse(answers)
        if (model not in ("rule", "jev", "replay")
                or model != "replay" and self._saved
                or model == "jev" and not callable(key_reader)):
            raise ValueError(_BAD)
        self._model = model
        self._key_reader = key_reader if model == "jev" else None
        self._lock = Lock()
        self._calls = 0
        self._used = {}

    @property
    def calls(self):
        return self._calls

    @property
    def answers(self):
        with self._lock:
            return [dict(ts=ts, **answer) for ts, answer in self._used.items()]

    def _request(self, frame):
        try:
            key = self._key_reader()
            self._calls += 1
            return _result(jev.predict(key, frame))
        except Exception:
            pass
        raise ValueError(_FAILURE)

    def __call__(self, frame):
        if self._model == "rule":
            return None
        if type(frame) is not dict:
            raise ValueError(_BAD)
        ts = _timestamp(frame.get("ts"))
        with self._lock:
            if ts in self._used:
                return self._used[ts].copy()
            if self._model == "replay":
                result = self._saved.get(ts)
                if result is None:
                    return None
            elif self._calls >= LIMIT:
                return None
            else:
                result = self._request(frame)
            self._used[ts] = result
            return result.copy()
