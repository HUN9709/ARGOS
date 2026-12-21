"""Local Windows launcher. Optional, explicitly scoped Kiwoom mock acceptance run."""
if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import secrets
import sqlite3
import re
import zlib
import sys
import threading
import time
import webbrowser

from app.argos_engine import DEMOS, Session, check_fields
from app.argos_modules import directory
from argos_replay import replay
from argos_compare import Comparisons
from argos_lab import Lab
from app.argos_scope import open_scope
from argos_diagnostics import Diagnostics
from app.argos_gateway import Gateway
from app.argos_feed import Feed
from app.argos_memory import Memory
from app.argos_observation import Observation
from app.argos_workers import cancel_computation
from app import argos_watchdog as watchdog
from app.argos_export import Export
from app.argos_newsroom import Newsroom
from app.argos_studio import Studio
from app.argos_study46 import Study
from app.argos_registry import Registry
from app.argos_rl import ResearchQueue, Conflict as RLConflict, RequestError as RLRequestError
from app.argos_history import History
from app.argos_mock_balance import Balance
from app.argos_us import USDesk, Conflict as USConflict
from app.argos_context import MarketContext, Busy as ContextBusy
from app.argos_depth import Depth, Conflict as DepthConflict
from app.argos_instances import Instances, Conflict as InstanceConflict


BASE = directory("interface")
STUDY_BASE = Path(__file__).resolve().parent / "app" / "study46"
STUDY_FILES = ("panel.html", "panel.css", "panel.js", "forward.html", "forward.css", "forward.js",
               "history.html", "history.css", "history.js")
RESEARCH = ("/newsroom", "/studio", "/study46", "/forward", "/history")
EXPORTS = ("/studio/export", "/study46/export", "/forward/export", "/history/export")
FILES = ("index.html", "app.css", "app.js", "dashboard.html", "recipes.js", "studio.js", "studio.css",
         "replay.js", "replay.css", "compare.js", "compare.css", "lab.js", "lab.css",
         "shadow.js", "shadow.css", "broker.js", "broker.css", "feed.js", "feed.css",
         "operations.js", "operations.css", "us.js", "context.js", "memory.js", "newsroom.html", "studio-panel.html",
         "research-panels.js", "research-panels.css", "instances-panel.html", "instances.js", "instances.css",
         "depth-panel.html", "depth.js", "depth.css", "rl-panel.html", "rl.js", "rl.css")
FRAGMENTS = {b"<!--ARGOS_RL-->":"rl-panel.html", b"<!--ARGOS_DEPTH-->":"depth-panel.html", b"<!--ARGOS_INSTANCES-->":"instances-panel.html", b"<!--ARGOS_NEWSROOM-->":"newsroom.html", b"<!--ARGOS_STUDIO-->":"studio-panel.html"}
TYPES = {".css": "text/css", ".html": "text/html", ".js": "text/javascript"}
DEFAULT_PORT = 47831


def default_database():
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return base / "ARGOS" / "paper.sqlite3"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, payload, mime="application/json"):
        data = payload if isinstance(payload, bytes) else json.dumps(
            payload, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def reject_research(self):
        self.reply(403,{})
        # A Windows close with unconsumed POST bytes may reset the socket before
        # the client sees its 403. Discard small bodies only, without JSON parsing.
        if self.command != "POST" or not self.close_connection:
            return
        try:
            size = int(self.headers.get("Content-Length","0"))
            if 0 < size <= 16384:
                deadline = time.monotonic()+.05
                while size:
                    remaining = deadline-time.monotonic()
                    if remaining <= 0:
                        break
                    self.connection.settimeout(remaining)
                    part = self.rfile.read1(size)
                    if not part:
                        break
                    size -= len(part)
        except (ValueError,OSError):
            pass

    def authorized(self, purpose, operation):
        token = self.headers.get("X-Argos-Session", "")
        return (self.headers.get("Host") == self.server.host and token.isascii()
                and secrets.compare_digest(token, self.server.token)
                and self.server.scope.permits(purpose, operation))

    def do_GET(self):
        if self.headers.get("Host") != self.server.host:
            return self.reply(403, {})
        route, _, query = self.path.partition("?")
        if self.path == "/depth":
            return self.depth_view()
        if route in ("/rl","/rl/export"):
            return self.rl_view()
        if self.path == "/instances" or route == "/instances/suggest":
            return self.instance_view()
        if route in RESEARCH or route in EXPORTS:
            return self.research(route)
        if self.path == "/mock54":
            if not self.authorized("paper", "read"):
                return self.reply(403, {})
            return self.reply(200, self.server.mock_balance.state())
        if self.path == "/operations":
            if not self.authorized("paper", "read"):
                return self.reply(403, {})
            from app.argos_backup import status
            return self.reply(200, dict(watch=self.server.guard.state(),
                                        backup=status(self.server.scope, enabled=self.server.auto_backup)))
        if route in ("/training", "/training/download"):
            return self.training()
        if route in ("/memory", "/observation"):
            return self.local_tool(route[1:])
        if route in ("/context","/context/bars.csv"):
            return self.market_context()
        if route in ("/us", "/us/bars.csv"):
            return self.us_paper()
        if route == "/feed":
            return self.market_feed()
        if self.path == "/gateway":
            return self.broker_exercise()
        if self.path == "/scope":
            if not self.authorized("paper","read"):
                return self.reply(403, {})
            info = self.server.scope.public()
            if self.server.mock54:
                info["mock54"] = True
            return self.reply(200, info)
        if route in ("/shadow", "/shadow/export"):
            return self.diagnostics()
        if route in ("/lab", "/lab/export"):
            return self.laboratory()
        if self.path == "/compare":
            return self.comparison()
        if route == "/replay":
            if not self.authorized("research","experiment"):
                return self.reply(403, {})
            try:
                report = replay(query, self.server.db)
            except ValueError:
                return self.reply(400, dict(error="시나리오, 구독 한도와 관심 종목을 확인하세요."))
            except (OSError, sqlite3.Error):
                return self.reply(503, dict(error="전략 재생 기록을 열거나 대조할 수 없습니다."))
            self.server.last = time.monotonic()
            return self.reply(200, report)
        if self.path == "/state":
            if not self.authorized("paper","read"):
                return self.reply(403, {})
            try:
                self.server.touch()
            except sqlite3.Error:
                return self.storage_failure()
            return self.reply(200, self.server.app.state())
        name = "index.html" if self.path == "/" else self.path[1:]
        if name == "favicon.ico":
            return self.reply(200, (Path(__file__).parent / "app" / "argos.ico").read_bytes(), "image/x-icon")
        if name in ("study46/panel.css", "study46/panel.js", "study46/forward.css", "study46/forward.js",
                    "study46/history.css", "study46/history.js"):
            asset = STUDY_BASE / name.partition("/")[2]
            return self.reply(200, asset.read_bytes(), TYPES[asset.suffix])
        if name not in FILES:
            return self.reply(404, {})
        file = BASE / name
        content = file.read_bytes()
        if name == "index.html":
            for tag, fragment in FRAGMENTS.items():
                content = content.replace(tag, (BASE / fragment).read_bytes())
            anchor = b'<p id="rl-error" class="ops-error" role="alert"></p>'
            panels = b"".join((STUDY_BASE / part).read_bytes() for part in ("history.html","forward.html","panel.html"))
            content = content.replace(anchor, anchor + panels, 1)
            content = content.replace(b"<!--ARGOS_EXTRA_HEAD-->",
                                      b'<link rel="stylesheet" href="research-panels.css">'
                                      b'<script src="research-panels.js" defer></script>'
                                      b'<link rel="stylesheet" href="study46/panel.css">'
                                      b'<script src="study46/panel.js" defer></script>'
                                      b'<link rel="stylesheet" href="study46/forward.css">'
                                      b'<script src="study46/forward.js" defer></script>'
                                      b'<link rel="stylesheet" href="study46/history.css">'
                                      b'<script src="study46/history.js" defer></script>')
            content = content.replace(b'content="offline"', b'content="' + self.server.token.encode() + b'"')
        elif name == "dashboard.html":
            # Offer a same-origin shortcut without giving the example dashboard a session token.
            content = content.replace(b'data-launcher="standalone"', b'data-launcher="app"', 1)
        self.reply(200, content, TYPES[file.suffix])

    def do_POST(self):
        if self.server.mock54 and self.path != "/observation":
            # The only browser control during acceptance is stopping observation.
            return self.reply(403, {})
        if self.path == "/mock54/balance":
            if (not self.authorized("feed", "collect") or not self.authorized("paper", "read")
                    or self.headers.get("Origin") != self.server.url
                    or self.headers.get("Content-Type") != "application/json"
                    or str(self.server.db) != str(default_database())):
                return self.reply(403, {})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if (not 0 < size <= 96 or json.loads(self.rfile.read(size), object_pairs_hook=unique_fields)
                        != {"action": "refresh"}):
                    return self.reply(400, {})
                self.server.mock_balance.refresh()
                return self.reply(202, self.server.mock_balance.state())
            except (ValueError, TypeError, OSError, RuntimeError):
                return self.reply(409, {})
        if self.path == "/depth":
            return self.depth_view()
        if self.path == "/rl":
            return self.rl_view()
        if self.path in ("/instances","/instances/suggest"):
            return self.instance_view()
        if self.path in RESEARCH:
            return self.research(self.path)
        if self.path == "/training":
            return self.training()
        if self.path in ("/memory", "/observation"):
            return self.local_tool(self.path[1:])
        if self.path == "/context":
            return self.market_context()
        if self.path == "/us":
            return self.us_paper()
        if self.path == "/feed":
            return self.market_feed()
        if self.path == "/gateway":
            return self.broker_exercise()
        if self.path == "/shadow":
            return self.diagnostics()
        if self.path == "/lab":
            return self.laboratory()
        if self.path == "/compare":
            return self.comparison()
        if (not self.authorized("paper","command") or self.headers.get("Origin") != self.server.url
                or self.headers.get("Content-Type") != "application/json" or self.path != "/command"):
            return self.reply(403, {})
        app = self.server.app
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 512:
                raise ValueError
            body = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields)
            if type(body) is not dict or "revision" not in body:
                raise ValueError
            check_fields(body.get("action"), set(body) - {"action", "revision"})
        except ValueError:
            return self.reply(400, {})
        try:
            self.server.touch()
            result = app.command(**body)
            if body["action"] in ("off", "exit"):
                self.server.pause_gateway()
        except sqlite3.Error:
            return self.storage_failure()
        except ValueError as exc:
            return self.reply(409, dict(error=str(exc), state=app.state()))
        self.reply(200, result)

    def research(self, route):
        post = self.command == "POST"
        if (not self.authorized("research", "experiment" if post else "read")
                or post and (self.headers.get("Origin") != self.server.url
                             or self.headers.get("Content-Type") != "application/json")):
            return self.reject_research()
        worker = getattr(self.server, route.split("/")[1])
        exporting = route in EXPORTS
        if exporting:
            match = re.fullmatch(r"/(?:studio|study46|forward|history)/export\?run_id=([a-f0-9]{32})", self.path)
            if not match:
                return self.reply(400, {})
        elif self.path != route:
            return self.reply(400, {})
        if post:
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= (68*1024*1024 if route=="/history" else 16384):
                    raise ValueError
                body = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields,
                                  parse_constant=reject_constant)
                if type(body) is not dict:
                    raise ValueError
            except (ValueError, RecursionError):
                return self.reply(400, dict(error="연구 요청 항목을 확인하세요."))
        self.server.last = time.monotonic()
        try:
            if exporting:
                if route=="/history/export":
                    return self.reply(200, worker.export(match[1]).encode("utf-8-sig"), "text/csv")
                return self.reply(200, worker.export(match[1]))
            if post and route=="/history" and body.get("action") in ("kiwoom","bulk") and not self.authorized("feed","collect"):
                return self.reply(403, {})
            result = worker.command(body) if post else worker.state()
            if result.get("order_enabled") is not False:
                raise ValueError
            return self.reply(202 if post and result["busy"] else 200, result)
        except ValueError as exc:
            message = str(exc)
            if not re.fullmatch(r"[가-힣0-9 ,·.()~]{1,130}", message):
                message = "연구 설정과 최신 상태를 확인하세요. 요청은 재전송되지 않았습니다."
            return self.reply(409, dict(error=message))
        except (sqlite3.Error, OSError, KeyError, IndexError, TypeError, OverflowError, zlib.error):
            return self.reply(503, dict(error="연구 기록과 연결 상태를 확인하세요."))

    def training(self):
        post = self.command == "POST"
        if (not self.authorized("research", "experiment")
                or post and (self.headers.get("Origin") != self.server.url
                             or self.headers.get("Content-Type") != "application/json")):
            return self.reply(403, {})
        export = self.server.export
        self.server.last = time.monotonic()
        if post:
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 128:
                    raise ValueError
                body = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields)
                if type(body) is not dict or set(body) != {"run_id"}:
                    raise ValueError
                rid = body["run_id"]
            except (ValueError, RecursionError):
                return self.reply(400, {})
            try:
                export.start(rid)
                return self.reply(202, export.state(rid))
            except ValueError:
                return self.reply(409, dict(error="디스크 프로필과 진행 중인 작업을 확인하세요."))
        query = re.fullmatch(r"/training(/download)?\?run_id=([a-f0-9]{32})", self.path)
        if not query:
            return self.reply(400, {})
        try:
            return self.reply(200, export.state(query[2], download=bool(query[1])))
        except ValueError:
            return self.reply(404, {})

    def local_tool(self, purpose):
        post = self.command == "POST"
        operation = "observe" if purpose == "observation" else "research"
        if (not self.authorized(purpose, operation if post else "read")
                or post and (self.headers.get("Origin") != self.server.url
                             or self.headers.get("Content-Type") != "application/json")):
            return self.reply(403, {})
        self.server.last = time.monotonic()
        if post:
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= (16384 if purpose == "memory" else 512):
                    raise ValueError
                body = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields)
                if type(body) is not dict:
                    raise ValueError
            except (ValueError, RecursionError):
                return self.reply(400, dict(error="명령 항목을 확인하세요."))
        try:
            if purpose == "memory":
                if self.path != "/memory":
                    return self.reply(400, {})
                memory = self.server.memory
                return self.reply(200, memory.command(body) if post else memory.state())
            query = re.fullmatch(r"/observation(?:\?run_id=([a-f0-9]{32}))?", self.path)
            if not query:
                return self.reply(400, {})
            observer = self.server.observation
            if not post:
                return self.reply(200, observer.state(query[1]))
            if self.server.mock54:
                if not isinstance(body, dict) or body.get("action") != "stop":
                    return self.reply(403, {})
                self.server.mock54.stop.set()
            result = observer.command(self.server.account_view(), body)
            return self.reply(202 if result["busy"] else 200, result)
        except ValueError as exc:
            message = str(exc)
            if not message or not re.fullmatch(r"[가-힣0-9 .,·]+", message):
                message = "저장 기록과 요청 조건을 확인하세요."
            return self.reply(409, dict(error=message))
        except (sqlite3.Error, OSError, KeyError, TypeError, OverflowError, zlib.error):
            return self.reply(503, dict(error="해당 기능의 저장소를 열 수 없습니다. 기존 기록을 보존하세요."))

    def instance_view(self):
        post = self.command == "POST"
        if (self.server.mock54 or not self.authorized("research","experiment" if post else "read")
                or not self.server.scope.permits("paper","read")
                or not self.server.scope.permits("feed","read")
                or post and (self.headers.get("Origin") != self.server.url
                             or self.headers.get("Content-Type") != "application/json")):
            return self.reply(403, {})
        self.server.last = time.monotonic()
        try:
            desk = self.server.instances
            if post:
                size = int(self.headers.get("Content-Length","0"))
                if not 0 < size <= 16384:
                    raise ValueError
                body = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields,
                                  parse_constant=reject_constant)
                if self.path == "/instances/suggest":
                    return self.reply(202,desk.suggest(body))
                data = desk.command(body)
            elif self.path != "/instances":
                match = re.fullmatch(r"/instances/suggest\?id=([a-f0-9]{32})",self.path)
                if not match:
                    raise ValueError
                data = desk.poll(match[1])
                if data.get("busy"):
                    return self.reply(202,data)
            else:
                data = desk.state()
            return self.reply(200, data)
        except InstanceConflict as exc:
            return self.reply(409, dict(error=str(exc)))
        except (sqlite3.Error, OSError, zlib.error):
            return self.reply(503, dict(error="운용 기록과 계좌별 저장소를 확인하세요."))
        except (ValueError, TypeError, OverflowError, KeyError, RecursionError) as exc:
            message = str(exc) if type(exc) is ValueError else ""
            if not message or not re.match("[가-힣]", message):
                message = "운용 레시피의 설정과 자료를 확인하세요."
            return self.reply(400, dict(error=message))

    def instance_preset(self, market):
        if self.server.mock54:
            return None
        try:
            return self.server.instances.preset(market)
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError):
            return None

    def rl_view(self):
        post = self.command == "POST"
        if (self.server.mock54 or not self.authorized("research","experiment" if post else "read")
                or post and (self.headers.get("Origin") != self.server.url
                             or self.headers.get("Content-Type") != "application/json")):
            return self.reject_research()
        desk = self.server.rl
        self.server.last = time.monotonic()
        try:
            if self.path != "/rl":
                match = re.fullmatch(r"/rl/export\?id=([a-f0-9]{32})",self.path)
                if not match or post:
                    raise ValueError
                return self.reply(200,desk.export(match[1]))
            if post:
                size = int(self.headers.get("Content-Length","0"))
                if not 0 < size <= 4096:
                    raise ValueError
                body = json.loads(self.rfile.read(size),object_pairs_hook=unique_fields,parse_constant=reject_constant)
                desk.command(body)
            return self.reply(202 if post else 200,desk.state())
        except RLConflict as exc:
            return self.reply(409,dict(error=str(exc)))
        except RLRequestError as exc:
            return self.reply(400,dict(error=str(exc)))
        except (TypeError,ValueError,KeyError,RecursionError,ArithmeticError):
            return self.reply(400,dict(error="학습 조건과 자료를 확인하세요."))
        except (OSError,sqlite3.Error,RuntimeError,zlib.error):
            return self.reply(503,dict(error="학습 환경과 저장소를 확인하세요."))

    def depth_view(self):
        post = self.command == "POST"
        if (self.server.mock54 or not self.authorized("research","experiment" if post else "read")
                or not self.server.scope.permits("feed","collect" if post else "read")
                or post and (self.headers.get("Origin") != self.server.url
                             or self.headers.get("Content-Type") != "application/json")):
            return self.reject_research()
        desk = self.server.depth
        self.server.last = time.monotonic()
        try:
            if post:
                size = int(self.headers.get("Content-Length","0"))
                if not 0 < size <= 6*1024*1024:
                    raise ValueError
                body = json.loads(self.rfile.read(size),object_pairs_hook=unique_fields,parse_constant=reject_constant)
                desk.command(body)
            state = desk.state()
            return self.reply(202 if post and state["busy"] else 200,state)
        except DepthConflict as exc:
            return self.reply(409,dict(error=str(exc)))
        except (TypeError,ValueError,KeyError,RecursionError,ArithmeticError) as exc:
            detail = str(exc) if type(exc) is ValueError and str(exc)[:1] and "가" <= str(exc)[0] <= "힣" else ""
            return self.reply(400,dict(error=detail or "저장·연구 설정과 자료 형식을 확인하세요."))
        except (OSError,sqlite3.Error,RuntimeError):
            return self.reply(503,dict(error="시세 저장소와 키 등록 상태를 확인하세요."))

    def market_context(self):
        post = self.command=="POST"
        if (self.server.mock54 or not self.authorized("feed","collect" if post else "read")
                or post and (self.headers.get("Origin")!=self.server.url
                             or self.headers.get("Content-Type")!="application/json")):
            return self.reply(403,{})
        context = self.server.context
        self.server.last = time.monotonic()
        try:
            if self.path!="/context":
                match = re.fullmatch(r"/context/bars\.csv\?id=([0-9a-f]{32})",self.path)
                if post or not match:
                    raise ValueError
                return self.reply(200,context.store.export(match[1]),"text/csv")
            if post:
                size = int(self.headers.get("Content-Length","0"))
                if not 0 < size <= 272*1024:
                    raise ValueError
                context.command(json.loads(self.rfile.read(size),object_pairs_hook=unique_fields,
                                           parse_constant=reject_constant))
            state = context.state()
            return self.reply(202 if post and state["busy"] else 200,state)
        except ContextBusy as exc:
            return self.reply(409,dict(error=str(exc)))
        except (TypeError,ValueError,KeyError,OverflowError,RecursionError,ArithmeticError):
            return self.reply(400,dict(error="시장 자료의 출처, 코드, 시각과 입력 형식을 확인하세요."))
        except (OSError,sqlite3.Error):
            return self.reply(503,dict(error="시장 환경 저장소를 확인하세요."))

    def us_paper(self):
        post = self.command == "POST"
        if (self.server.mock54 or not self.authorized("feed", "collect" if post else "read")
                or not self.server.scope.permits("paper", "read")
                or post and (self.headers.get("Origin") != self.server.url
                             or self.headers.get("Content-Type") != "application/json")):
            return self.reply(403, {})
        desk = self.server.us
        self.server.last = time.monotonic()
        try:
            if self.path != "/us":
                query = re.fullmatch(r"/us/bars\.csv\?provider=(kiwoom|alpaca)&symbol=([A-Z.-]{1,7})&day=([0-9-]{10})",
                                     self.path)
                if not query or post:
                    raise ValueError
                return self.reply(200, desk.export(*query.groups()), "text/csv")
            if post:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 2048:
                    raise ValueError
                desk.command(json.loads(self.rfile.read(size), object_pairs_hook=unique_fields,
                                        parse_constant=reject_constant))
            state = desk.state(self.server.app.state()["equity"])
            state["preset"] = self.instance_preset("US")
            return self.reply(202 if post and state["busy"] else 200, state)
        except USConflict as exc:
            return self.reply(409, dict(error=str(exc)))
        except (ValueError, TypeError, RecursionError, KeyError, OverflowError):
            return self.reply(400, dict(error="미국 모의 요청과 저장 자료를 확인하세요."))
        except (sqlite3.Error, OSError):
            return self.reply(503, dict(error="미국 모의 자료를 열 수 없습니다."))

    def market_feed(self):
        post = self.command == "POST"
        if (not self.authorized("feed", "collect" if post else "read")
                or post and (self.headers.get("Origin") != self.server.url
                             or self.headers.get("Content-Type") != "application/json")):
            return self.reply(403, {})
        query = re.fullmatch(r"/feed(?:\?run_id=([a-f0-9]{32}))?", self.path)
        if not query:
            return self.reply(400, {})
        feed = self.server.feed
        self.server.last = time.monotonic()
        if post:
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 1024:
                    raise ValueError
                body = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields)
            except (ValueError, RecursionError):
                return self.reply(400, dict(error="시세 요청을 확인하세요."))
        try:
            account = self.server.account_view()
            if not post:
                return self.reply(200, dict(feed.state(account, query[1]), preset=self.instance_preset("KR")))
            try:
                state = feed.command(account, body)
                if body["action"] in ("paste", "register", "delete"):
                    self.server.mock_balance.reset()
            except ValueError as error:
                return self.reply(409, dict(error=str(error), state=feed.state(account)))
            return self.reply(202 if state["busy"] else 200, state)
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
            return self.reply(503, dict(error="시세 기록을 확인할 수 없습니다."))

    def broker_exercise(self):
        post = self.command == "POST"
        if (not self.authorized("gateway", "simulate" if post else "read")
                or post and (self.headers.get("Origin") != self.server.url
                             or self.headers.get("Content-Type") != "application/json")):
            return self.reply(403, {})
        gateway = self.server.gateway
        self.server.last = time.monotonic()
        if post:
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 512:
                    raise ValueError
                payload = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields)
            except ValueError:
                return self.reply(400, dict(error="시험 요청을 확인하세요."))
        try:
            try:
                result = gateway.command(payload) if post else gateway.state()
            except ValueError as error:
                return self.reply(409, dict(error=str(error), state=gateway.state()))
        except sqlite3.Error:
            return self.reply(503, dict(error="증권사 시험 기록을 열 수 없어 송신을 중지했습니다."))
        return self.reply(200, result)

    def diagnostics(self):
        if not self.authorized("research","experiment" if self.command == "POST" else "read"):
            return self.reply(403, {})
        worker = self.server.diagnostics
        self.server.last = time.monotonic()
        if self.command == "GET":
            query = re.fullmatch(r"/shadow(?:\?run_id=([a-f0-9]{32}))?", self.path)
            if query:
                return self.reply(200, worker.status(query[1]))
            match = re.fullmatch(r"/shadow/export\?run_id=([a-f0-9]{32})", self.path)
            if not match:
                return self.reply(400, {})
            try:
                payload = worker.export(match[1])
            except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, zlib.error):
                return self.reply(404, dict(error="진단 원본을 확인할 수 없습니다."))
            return self.reply(200, payload)
        if (self.headers.get("Origin") != self.server.url
                or self.headers.get("Content-Type") != "application/json"):
            return self.reply(403, {})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 256:
                raise ValueError
            options = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields)
            state = worker.start(options)
        except ValueError:
            return self.reply(400, dict(error="실험 조건을 확인하세요."))
        return self.reply(202,state) if state else self.reply(409,worker.status())

    def laboratory(self):
        if not self.authorized("research","experiment" if self.command == "POST" else "read"):
            return self.reply(403, {})
        self.server.last = time.monotonic()
        lab = self.server.lab
        if self.command == "GET":
            query = re.fullmatch(r"/lab(?:\?run_id=([a-f0-9]{32}))?", self.path)
            if query:
                state = lab.status()
                if state["status"] != "running":
                    try:
                        state["recent"] = lab.recent()
                        if query[1]:
                            report = lab.read_summary(query[1])
                            if not report:
                                return self.reply(404, {})
                            state.update(status="done", report=report, progress=100,
                                         message="저장된 실험", error="")
                    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError):
                        if query[1]:
                            return self.reply(404, dict(error="이전 실험을 읽을 수 없습니다."))
                        state["recent"] = []
                return self.reply(200, state)
            match = re.fullmatch(r"/lab/export\?run_id=([a-f0-9]{32})", self.path)
            if not match:
                return self.reply(400, {})
            try:
                payload = lab.export(match[1])
            except (ValueError, OSError, sqlite3.Error, zlib.error, KeyError, TypeError):
                return self.reply(404, dict(error="실험 기록을 확인할 수 없습니다."))
            return self.reply(200, payload)
        if (self.headers.get("Origin") != self.server.url
                or self.headers.get("Content-Type") != "application/json"):
            return self.reply(403, {})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 256:
                raise ValueError
            body = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields)
            if (not isinstance(body, dict) or set(body) not in ({"scenario"}, {"scenario", "timing"})
                    or not isinstance(body.get("timing", {}), dict)):
                raise ValueError
            state = lab.start(body["scenario"], body.get("timing"))
        except ValueError:
            return self.reply(400,dict(error="실험 조건을 확인하세요."))
        return self.reply(202,state) if state else self.reply(409,lab.status())

    def comparison(self):
        if not self.authorized("research","experiment" if self.command == "POST" else "read"):
            return self.reply(403, {})
        body = None
        if self.command == "POST":
            if (self.headers.get("Origin") != self.server.url
                    or self.headers.get("Content-Type") != "application/json"):
                return self.reply(403, {})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 512:
                    raise ValueError
                body = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields)
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self.reply(400, dict(error="비교 요청 형식을 확인하세요."))
        try:
            result = self.server.comparisons.request(body)
        except ValueError as exc:
            return self.reply(409, dict(error=str(exc)))
        except sqlite3.Error:
            return self.reply(503, dict(error="모델 변경 기록을 확인할 수 없습니다. 기존 기록을 보존하세요."))
        self.server.last = time.monotonic()
        self.reply(200, result)

    def storage_failure(self):
        self.server.app.stop()
        self.server.app.revision += 1
        self.reply(503, dict(error="계좌 저장소를 확인할 수 없어 거래를 중지했습니다."))


def reject_constant(value):
    raise ValueError


def unique_fields(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError
    return obj


class LocalApp(HTTPServer):
    """One request at a time. Keep the SQLite owner on the same thread."""
    allow_reuse_address = False

    def __init__(self, port, db=":memory:", *, owner="local", account="default",
                 channel=None, restart=0, auto_backup=False, rl_runtime_dir=None):
        super().__init__(("127.0.0.1", port), Handler)
        self.host = "127.0.0.1:" + str(self.server_port)
        self.url = "http://" + self.host
        self.timeout = 0.5
        self.token = secrets.token_urlsafe(32)
        self.last = time.monotonic()
        self.actions = SimpleQueue()
        self.tray = None
        self.mock54 = None
        try:
            self.scope = open_scope(db, owner=owner, account=account)
            self.db = self.scope.db
            self.app = Session(self.db)
            self.auto_backup = auto_backup
            self.guard = watchdog.Guard(channel, self.db, restart)
            if channel is not None:
                self.app.interrupt = self.guard
                channel.send(("profile", str(self.db), self.scope.scope_id))
            self.export = Export(self.scope, self.app.account["account_id"])
            self.newsroom = Newsroom(self.scope, self.app.account["account_id"])
            self.studio = Studio(self.scope, self.app.account["account_id"])
            self.study46 = Study(self.studio)
            self.forward = Registry(self.studio)
            self.gateway = Gateway(self.scope, self.app.account["account_id"], self.app.interrupt)
            self.feed = Feed(self.scope, self.app.account["account_id"])
            self.mock_balance = Balance(self.scope, self.app.account["account_id"], self.feed)
            self.us = USDesk(self.scope, self.app.account["account_id"], self.db == default_database().resolve())
            self.context = MarketContext(self.scope,self.app.account["account_id"],self.feed,self.us)
            self.history = History(self.studio, self.feed)
            self.forward.history_source = self.history
            self.comparisons = Comparisons(self.db)
            self.lab = Lab(self.db)
            self.diagnostics = Diagnostics(self.scope, self.app.account["account_id"])
            self.memory = Memory(self.scope, self.app.account["account_id"])
            self.observation = Observation(self.scope, self.app.account["account_id"], self.feed)
            self.feed.observer = self.observation
            self.instances = Instances(self)
            self.depth = Depth(self,self.db == default_database().resolve())
            self.rl = ResearchQueue(self,rl_runtime_dir)
            self.observation.research_active = lambda: any(
                worker.thread and worker.thread.is_alive()
                for worker in (self.lab, self.diagnostics, self.studio, self.study46, self.forward, self.history))
        except BaseException:
            self.server_close()
            raise

    def account_view(self):
        if self.mock54 and self.mock54.account is not None:
            return self.mock54.account
        return dict(self.app.account, fee_bps=self.app.fee_bps, tax_bps=self.app.tax_bps, locked=self.app.locked)

    def server_close(self):
        self.close_research()
        if hasattr(self, "depth"):
            self.depth.close()
        if hasattr(self, "instances"):
            self.instances.close()
        if hasattr(self, "context"):
            self.context.close()
        if hasattr(self, "us"):
            self.us.close()
        if hasattr(self, "mock_balance"):
            self.mock_balance.close()
        if hasattr(self, "export"):
            self.export.close()
        if hasattr(self, "observation"):
            self.observation.close()
        if hasattr(self, "memory"):
            self.memory.close()
        super().server_close()

    def close_research(self):
        if not getattr(self, "research_closed", False):
            for name in ("rl", "newsroom", "forward", "history", "study46", "studio"):
                if hasattr(self, name):
                    getattr(self, name).close()
            self.research_closed = True

    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(1.5)
        return conn, addr

    def touch(self):
        self.app.refresh()
        self.last = time.monotonic()

    def enqueue(self, action):
        # Tray callbacks run on the Win32 thread. Never hand it a DB connection.
        if action in ("pause", "exit"):
            self.app.interrupt.set()
            self.us.cancel.set()
            self.context.stop_event.set()
            self.depth.stop.set()
            if self.mock54:
                self.mock54.stop.set()
        self.actions.put(action)

    def _process_tray(self):
        while True:
            try:
                action = self.actions.get_nowait()
            except Empty:
                return
            if action == "open":
                webbrowser.open(self.url)
            elif action in ("pause", "exit"):
                self.pause_gateway()
                self.app.command("exit" if action == "exit" else "off", self.app.revision)
                if action == "exit":
                    return
                self.app.interrupt.clear()

    def pause_gateway(self):
        self.depth.stop.set()
        try:
            self.rl.pause()
        except (OSError,sqlite3.Error,ValueError):
            self.rl.error = "저장 공간과 학습 기록을 확인하세요."
        self.context.stop()
        self.us.stop()
        self.observation.stop()
        try:
            self.gateway.pause("앱에서 송신 중지")
        except sqlite3.Error:
            self.gateway.stop()

    def _start_tray(self):
        from app.argos_tray import Tray
        label = ""
        if str(self.db) != str(default_database()):
            label = f"{self.scope.owner} / {self.scope.account} · {self.scope.scope_id[:6]}"
        tray = Tray((Path(__file__).parent / "app" / "argos.ico"), self.enqueue, label=label)
        try:
            tray.start()
        except OSError:
            tray.close()
            return False
        self.tray = tray
        self.app.tray = True
        return True

    def run(self, browser, *, tray=False):
        channel = self.guard.channel
        try:
            if tray and not self._start_tray():
                if self.mock54:
                    return
                browser = True  # A tray-only start must never leave the user locked out.
            if browser:
                webbrowser.open(self.url)
            if sys.stdout:
                print(self.url, flush=True)
            while not self.app.exiting and (self.tray or time.monotonic() - self.last < 120):
                issue = "storage" if self.feed.error or self.observation.error else (
                    "offline" if self.feed.active == "stream" and self.feed.live["paused_reason"] else None)
                if not self.guard.pulse(issue):
                    self.app.interrupt.set()
                    self.app.stop("독립 감시 중단 · 거래 꺼짐")
                    self.pause_gateway()
                    if channel:
                        try:
                            channel.send(("lost",))
                        except OSError:
                            pass
                    return
                self._process_tray()
                if self.app.exiting:
                    break
                try:
                    self.app.tick()
                except sqlite3.Error:
                    self.pause_gateway()
                    self.app.stop("모의 계좌 조회 오류로 거래를 중지했습니다.")
                    self.app.revision += 1
                try:
                    self.gateway.tick()
                except sqlite3.Error:
                    self.gateway.stop()
                if self.mock54 and self.mock54.thread.ident is None and not self.mock54.stop.is_set():
                    self.mock54.launch()
                self.feed.sync(self.account_view() if self.mock54 else self.app.account)
                if self.tray:
                    self.tray.set_status(self.app.modes.can_trade("paper") or self.gateway.enabled
                                         or bool(self.mock54 and self.mock54.enabled()))
                self.handle_request()
            if channel:
                channel.send(("closing",))
        finally:
            if self.mock54:
                self.mock54.close()
            self.depth.close()
            self.context.close()
            self.us.close()
            self.close_research()
            self.export.close()
            self.observation.stop()
            cancel_computation(self.lab.thread)
            cancel_computation(self.diagnostics.thread)
            self.observation.close()
            self.memory.close()
            self.feed.close()
            self.gateway.close()
            self.comparisons.close()
            self.app.close()
            if self.tray:
                self.tray.close()
            self.lab.close()
            self.diagnostics.close()
        if self.auto_backup:
            from app.argos_backup import automatic
            workers = (self.rl.thread, self.depth.thread, self.context.thread, self.us.thread, self.feed.thread, self.observation.thread, self.export.thread, self.studio.thread,
                       self.study46.thread, self.forward.thread, self.history.thread,
                       getattr(self.newsroom, "thread", None))
            result = (dict(status="failed") if any(t and t.is_alive() for t in workers)
                      else automatic(self.scope))
            if channel:
                channel.send(("backup", result["status"]))


def show_existing(silent=False):
    """Another double-click on the default launcher reopens the existing window."""
    import ctypes
    from ctypes import wintypes
    from app.argos_tray import CLASS_NAME, CMD_OPEN

    user = ctypes.WinDLL("user32")
    user.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
    user.FindWindowW.restype = wintypes.HWND
    hwnd = user.FindWindowW(CLASS_NAME, "ARGOS")
    if not hwnd:
        return False
    user.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    return silent or bool(user.PostMessageW(hwnd, 0x0111, CMD_OPEN, 0))


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--headless", action="store_true", help="Run without a browser or system tray.")
    mode.add_argument("--tray", action="store_true", help="Start in the Windows tray only.")
    mode.add_argument("--no-tray", action="store_true", help="Use only the browser.")
    parser.add_argument("--port", type=int)
    parser.add_argument("--no-auto-backup", action="store_true", help="Skip the clean shutdown snapshot.")
    parser.add_argument("--watchdog", action="store_true", help="Also supervise headless or browser-only runs.")
    parser.add_argument("--mock54", help="One supervised Windows mock acceptance session. No auto-resume.")
    parser.add_argument("--owner", default="local", help="Local profile alias. Not a login or key.")
    parser.add_argument("--account", default="default", help="Paper account alias, not a broker account number.")
    parser.add_argument("--db", default=default_database(),
                        help="Path to the local ARGOS paper account, or :memory: to discard it on exit.")
    parser.add_argument("--rl-runtime-dir",type=Path,help="Use an existing ARGOS root for isolated headless tests.")
    args = parser.parse_args()
    default_profile = ((args.owner, args.account) == ("local", "default")
                       and str(args.db) == str(default_database()))
    if args.rl_runtime_dir and (not args.headless or default_profile or args.mock54):
        parser.error("An alternate training runtime requires an isolated headless profile.")
    if args.port is None:
        args.port = DEFAULT_PORT if (args.owner, args.account) == ("local", "default") else 0
    tray = sys.platform == "win32" and not (args.headless or args.no_tray)
    if args.mock54 is not None:
        from app.argos_mock54 import APPROVAL, now, window
        if (not tray or not args.tray or not default_profile or args.port != DEFAULT_PORT
                or not default_database().is_file()
                or args.mock54 not in ("inspect", "reconcile", APPROVAL)
                or (args.mock54 == APPROVAL and not window(now()))):
            parser.error("Invalid mock acceptance scope")
    config = dict(port=args.port, db=args.db, owner=args.owner, account=args.account, tray=tray,
                  headless=args.headless, browser=not args.headless and not (tray and args.tray),
                  default_profile=default_profile, auto_backup=not args.no_auto_backup, mock54=args.mock54,
                  rl_runtime_dir=args.rl_runtime_dir)
    if tray or args.watchdog:
        raise SystemExit(watchdog.supervise(watchdog.launch, config))
    serve(config)


def serve(config, channel=None, restart=0):
    tray = config["tray"]
    if config.get("mock54") and (restart or not channel):
        return
    try:
        with LocalApp(config["port"], config["db"], owner=config["owner"], account=config["account"],
                      channel=channel, restart=restart, auto_backup=config["auto_backup"],
                      rl_runtime_dir=config.get("rl_runtime_dir")) as server:
            if config.get("mock54"):
                from app.argos_mock54 import Exercise
                server.mock54 = Exercise(server, config["mock54"])
            server.run(config["browser"] and not (restart and tray), tray=tray)
    except (OSError, sqlite3.Error, ValueError) as exc:
        if config.get("mock54") or config["headless"] or sys.platform != "win32" or restart or channel and "server" in locals():
            raise
        if (tray and config["default_profile"] and config["port"] == DEFAULT_PORT and getattr(exc, "winerror", None) == 10048
                and show_existing(not config["browser"])):
            return
        import ctypes
        message = ("모의 계좌 파일을 열 수 없습니다. 파일과 저장 위치를 확인하세요."
                   if isinstance(exc, sqlite3.Error) else "앱 실행 상태, 저장 폴더와 로컬 포트를 확인하세요.")
        if isinstance(exc, ValueError):
            message = "프로필 별칭과 계좌 저장 경로를 확인하세요."
        ctypes.windll.user32.MessageBoxW(0, message, "ARGOS", 48)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
