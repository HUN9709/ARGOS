"""Theme, policy and account composition for read-only, locally replayed observations."""
from copy import deepcopy
import json
import re

from app import argos_instance_inputs as inputs, argos_policies as policies, argos_themes as themes
from app.argos_instance_store import Conflict, Workspace
from app.argos_modules import load
from app.argos_scope import policy
from app.argos_theme_job import Suggestion

control = load("controller.recipes")
require = control.require


def _public(row, hidden):
    return {k:v for k,v in row.items() if k not in hidden}


def _signature(body):
    require(type(body) is dict and type(body.get("revision")) is int and body["revision"] >= 0
            and type(body.get("action")) is str and type(body.get("request_id")) is str
            and re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", body["request_id"]))
    return policy.fingerprint(body["request_id"]), policy.fingerprint(
        json.dumps(body, sort_keys=True, allow_nan=False, separators=(",",":")))


def _watch(state, required):
    return themes.view(state, required, control.running(state["instances"]))


def _preset(watch, market):
    rows = [r for r in watch if r["symbol"].startswith(market+":")]
    require(not any(r["waiting"] and r["required"] for r in rows), "필수 감시 종목이 한도를 초과합니다.")
    codes = [r["symbol"].split(":")[1] for r in rows if not r["waiting"]]
    require(codes, "이 시장에 배정된 관심 종목이 없습니다.")
    if market == "US":
        return dict(symbols=codes)
    return dict(symbols=codes, capacity=20,
                risk=[r["symbol"][3:] for r in rows if r["required"]])


class Instances:
    def __init__(self, server):
        self.server = server
        self.workspace = Workspace(server.scope, server.app.account["account_id"])
        self.restarted = True
        self.job = None

    def close(self):
        self.job = None
        self.workspace.close()

    def preset(self, market):
        # Ordinary market screens must work even when this optional workspace is unavailable.
        state = self.workspace.load()
        preset = state["presets"].get(market)
        if not preset:
            return None
        accounts, required = inputs.accounts(self.server)
        control.pause_invalid(state["instances"], accounts, self.restarted)
        try:
            active = _preset(_watch(state, required)["watch"], market)
        except ValueError:
            return None
        return active if active == preset else None

    def _load(self):
        state = self.workspace.load()
        accounts, required = inputs.accounts(self.server)
        if control.pause_invalid(state["instances"], accounts, self.restarted):
            self.workspace.save(state)
        self.restarted = False
        state["verified_symbols"] = inputs.symbols(self.server)
        return state, accounts, required

    def _view(self, state, accounts, required):
        public = []
        for src in state["instances"]:
            if src["archived"]:
                continue
            row = deepcopy(_public(src, {"binding"}))
            account = control.select(accounts, row["account_id"])
            if account["binding"] == src["binding"] and account["positions"] is not None:
                for result in row["results"]:
                    code = result["symbol"].split(":")[1]
                    result["account_held"] = account["positions"].get(code, None if account["id"] == "paper-kr" else 0)
                    result["account_asof"] = account["asof"]
            public.append(row)
        view = _watch(state, required)
        observed = {}
        for row in public:
            for result in row["results"]:
                at = result.get("valued_at") or result.get("at")
                if at:
                    symbol = result["symbol"]
                    observed[symbol] = max(at, observed.get(symbol, ""))
        for item in view["watch"]:
            item["last_at"] = observed.get(item["symbol"])
        presets = {}
        for market, saved in state["presets"].items():
            try:
                if saved == _preset(view["watch"], market):
                    presets[market] = saved
            except ValueError:
                pass
        return dict(revision=state["revision"], order_enabled=False, presets=presets,
                    accounts=[_public(a, {"binding","positions"}) for a in accounts],
                    policies=policies.catalog(self.server.studio), recipes=state["recipes"],
                    instances=public, **view)

    def state(self):
        return self._view(*self._load())

    def _evaluate(self, row, recipe, account):
        # The controller uses the same immutable policy ID and input snapshot for every replay.
        # Each symbol gets a separate part of the research budget, never broker buying power.
        generation = row["generation"]
        data = inputs.bars(self.server, account, row["symbols"])
        amount, extra = divmod(row["capital"], len(row["symbols"]))
        results = []
        for index, symbol in enumerate(row["symbols"]):
            setting = recipe["overrides"].get(symbol, recipe)
            bars, source = data[symbol]
            result = policies.evaluate(self.server.studio, setting["policy_id"], symbol, setting["interval"],
                                       bars, cost=row["cost_bps"], capital=amount+int(index < extra))
            result.update(source=source, account_held=None, account_asof=None)
            results.append(result)
        fresh = control.select(inputs.accounts(self.server)[0], account["id"])
        if (fresh["binding"] != row["binding"] or fresh["asof"] != account["asof"]
                or row["generation"] != generation or row["status"] != "running"):
            raise Conflict("처리 중 계좌 또는 실행이 바뀌어 결과를 폐기했습니다.")
        row["updated_at"] = inputs.stamp()
        row["results"] = results
        row["reason"] = "확정 봉이 부족한 종목은 보류합니다." if any(not r["at"] for r in results) else ""
        entry = dict(at=row["updated_at"], generation=generation, inputs=[
            {k:r[k] for k in ("symbol","input_id","source","signal","return_pct","at")} for r in results])
        row["evaluations"] = (row.get("evaluations", []) + [entry])[-20:]

    def _apply(self, state, body, accounts, required):
        action = body["action"]
        recipes, instances = state["recipes"], state["instances"]
        if action.startswith("theme_"):
            themes.command(state, body, required, control.running(instances))
        elif action == "sync":
            control.check_fields(body, "market")
            market = body["market"]
            require(market in ("US","KR"))
            state["presets"][market] = _preset(_watch(state, required)["watch"], market)
        elif action == "recipe_save":
            def validate(*args):
                return policies.validate(self.server.studio, *args)
            recipe = control.make_recipe(recipes, state.get("themes",[]), body, validate)
            recipes.append(recipe)
        elif action == "recipe_archive":
            control.check_fields(body, "recipe_id")
            record = control.select(recipes, body["recipe_id"])
            record["archived"] = True
        elif action == "start":
            recipe = control.select(recipes, body.get("recipe_id"))
            control.select(state["themes"], recipe["theme_id"])
            account = control.select(accounts, body.get("account_id"))
            row = control.start(recipe, account, body, inputs.stamp())
            self._evaluate(row, recipe, account)
            instances.append(row)
        elif action in ("refresh","stop","resume","archive"):
            control.check_fields(body, "instance_id")
            row = control.select(instances, body["instance_id"])
            account = control.select(accounts, row["account_id"])
            control.lifecycle(row, action, account)
            if row["status"] == "running":
                self._evaluate(row, control.select(recipes, row["recipe_id"], archived=True), account)
            else:
                row["updated_at"] = inputs.stamp()
        else:
            raise ValueError("관찰 전용 기능에서는 해당 작업을 지원하지 않습니다.")

    def suggest(self, body):
        key, digest = _signature(body)
        require(body["action"] == "theme_draft")
        if self.job and self.job.key == key:
            if self.job.digest != digest:
                raise Conflict("같은 요청 ID에 다른 설정이 들어왔습니다.")
            self.job.check()
            return dict(job_id=self.job.id)
        if self.job and self.job.thread.is_alive():
            raise Conflict("다른 후보 요청이 진행 중입니다.")
        state, accounts, required = self._load()
        if body["revision"] != state["revision"] or any(x["key"] == key for x in state["requests"]):
            raise Conflict("최신 테마에서 다시 시도하세요.")
        themes.command(state, body, required, control.running(state["instances"]))
        # Never send a holding, the account alias, exclusions, pasted text or conversation to a model.
        market = state["theme_draft"]["candidate"]["market"]
        names = {}
        for source in (themes.catalog.NAMES, state["verified_symbols"]):
            for code, name in source.items():
                if len(names) >= 200:
                    break
                if market == "both" or code.startswith(market+":"):
                    names.setdefault(code, name)
        self.job = Suggestion(key, digest, state["theme_draft"], names)
        return dict(job_id=self.job.id)

    def poll(self, job_id):
        job = self.job
        if not job or job.id != job_id:
            raise Conflict("후보 요청이 변경됐습니다.")
        job.check()
        if job.thread.is_alive():
            return dict(busy=True)
        state, accounts, required = self._load()
        if any(x["key"] == job.key for x in state["requests"]):
            if state.get("theme_draft", {}).get("id") != job.draft["id"] or state["revision"] != job.draft["expected_revision"]:
                raise Conflict("다른 초안이 적용되었습니다. 이전 요청을 다시 적용하지 않습니다.")
            return self._view(state, accounts, required)
        if state["revision"]+1 != job.draft["expected_revision"]:
            raise Conflict("요청 중 설정이 바뀌어 이전 제안을 폐기했습니다.")
        state["theme_draft"] = deepcopy(job.draft)
        themes.enrich(state, job.symbols, required, control.running(state["instances"]))
        return self._commit(state, accounts, required, job.key, job.digest)

    def command(self, body):
        key, digest = _signature(body)
        if self.job and self.job.key == key:
            raise Conflict("후보 보완에 사용한 요청 ID입니다.")
        state, accounts, required = self._load()
        for saved in state["requests"]:
            if saved["key"] == key:
                if digest != saved["digest"]:
                    raise Conflict("같은 요청 ID에 다른 설정이 들어왔습니다.")
                return self._view(state, accounts, required)
        if body["revision"] != state["revision"]:
            raise Conflict("설정이 변경됐습니다. 최신 화면에서 다시 확인하세요.")
        self._apply(state, body, accounts, required)
        return self._commit(state, accounts, required, key, digest)

    def _commit(self, state, accounts, required, key, digest):
        names = state.pop("verified_symbols", {})
        state["requests"] = (state["requests"] + [dict(key=key, digest=digest)])[-128:]
        self.workspace.save(state)
        state["verified_symbols"] = names
        return self._view(state, accounts, required)
