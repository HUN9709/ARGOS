"""Theme proposals, immutable membership revisions and logical interests in a workspace.

Storage, optimistic concurrency and request deduplication belong to the caller's transaction.
This adapter never opens a broker connection and accepts no order or account identifiers.
"""
from copy import deepcopy
from datetime import UTC, datetime
import secrets

from app.argos_modules import load


intent = load("ai.theme_intent")
investment = load("investment.theme_candidates")
catalog = load("data.theme_catalog")
_FIELDS = {
    "theme_draft": {"text", "market", "include", "exclude", "base", "name"},
    "theme_save": {"draft_id", "apply"},
    "theme_apply": {"theme", "apply"},
    "theme_clone": {"theme", "name"},
    "theme_archive": {"theme"},
    "theme_manual": {"symbol", "apply"},
}


def _check(ok, message="테마 요청 항목을 확인하세요."):
    if not ok:
        raise ValueError(message)


def _family(theme):
    return theme["id"].split("@")[0]


def _lookup(themes, key, latest=False):
    match = next((t for t in themes if t["id"] == key and not t["archived"]), None)
    _check(match and (match["latest"] or not latest), "사용 가능한 테마 버전을 다시 선택하세요.")
    return match


def _unique(themes, name, base=None):
    _check(not any(t["name"].casefold() == name.casefold() and not t["archived"]
                   and (base is None or _family(t) != _family(base)) for t in themes),
           "같은 이름의 테마가 있습니다. 다른 이름을 지정하거나 해당 테마를 수정하세요.")


def _apply(themes, selected, enabled):
    # Old revisions are addressable. Only one revision of each family contributes a watch reason.
    if enabled:
        for row in themes:
            if _family(row) == _family(selected):
                row["applied"] = False
    selected["applied"] = enabled


def _names(state, required, running):
    names = catalog.NAMES.copy()
    for key, name in state.get("verified_symbols", {}).items():
        if catalog.symbol(key) == key and type(name) is str and name:
            names.setdefault(key, name)
    for key in (*required, *running):
        names.setdefault(key, key.split(":")[-1])
    return names


def _watch(state, required, running, proposed=None):
    applied = [t for t in state.get("themes", ()) if t["applied"] and not t["archived"]]
    if proposed:
        applied = [t for t in applied if _family(t) != _family(proposed)] + [proposed]
    return catalog.plan(required, running, state.get("manual", ()), applied)


def _changes(state, required, running, candidate):
    before = {row["symbol"] for row in _watch(state, required, running)}
    after = _watch(state, required, running, candidate)
    symbols = candidate["symbols"]
    return dict(added=[s for s in symbols if s not in before],
                shared=[s for s in symbols if s in before],
                removed=sorted(before - {r["symbol"] for r in after}),
                waiting=[r["symbol"] for r in after if r["waiting"]])


def _draft(state, body, required, running):
    themes = state.get("themes", ())
    base_id = body.get("base", "")
    base = None if base_id == "" else _lookup(themes, base_id, latest=True)
    previous = base or {}
    parsed = intent.parse(body["text"], body.get("market", previous.get("market", "")))
    name = body.get("name", "")
    name = intent.label(name) if name != "" else previous.get("name", parsed["topic"])
    _unique(themes, name, base)
    include = catalog.codes(body.get("include", previous.get("include", [])))
    exclude = catalog.codes(body.get("exclude", previous.get("exclude", [])))
    exclude = catalog.codes(exclude + parsed["exclude"])
    stamp = datetime.now(UTC).isoformat()
    members, held = investment.propose(parsed["topic"], parsed["market"], include, exclude,
                                        _names(state, required, running), stamp)
    # The version is assigned only on save. A draft ID cannot be used to start an instance.
    version = int(base_id.split("@")[1]) + 1 if base else 1
    family = _family(base) if base else "t-" + secrets.token_hex(8)
    candidate = dict(id=f"{family}@{version}", topic=parsed["topic"], name=name,
                     market=parsed["market"], members=members, symbols=[m["symbol"] for m in members],
                     include=include, exclude=exclude, held=held, created_at=stamp,
                     archived=False, latest=True, applied=False)
    return dict(id="d-" + secrets.token_hex(8), base=base_id, candidate=candidate,
                changes=_changes(state, required, running, candidate),
                expected_revision=state["revision"] + 1)


def enrich(state, symbols, required, running):
    """Add validated local proposals to an uncommitted draft. No automatic watch changes."""
    draft = state.get("theme_draft")
    _check(draft and draft["expected_revision"] == state["revision"] + 1,
           "초안이 변경됐습니다. 최신 화면에서 다시 요청하세요.")
    candidate = deepcopy(draft["candidate"])
    market = candidate["market"]
    # The model only saw the catalog, never account or observer-specific instruments.
    allowed = _names(state, {}, {})
    _check(type(symbols) is list and len(symbols) <= 10
           and all(type(key) is str and key in allowed
                   and (market == "both" or key.startswith(market + ":")) for key in symbols)
           and len(set(symbols)) == len(symbols), "로컬 모델이 제안한 종목을 확인할 수 없습니다.")
    stamp = datetime.now(UTC).isoformat()
    for key in symbols:
        if key in candidate["exclude"] or key in candidate["symbols"]:
            continue
        candidate["members"].append(dict(symbol=key, name=allowed[key], known_at=stamp, manual=False,
                                         reason="로컬 Ollama · qwen3:4b 제안 · 사용자 확인 필요"))
        candidate["symbols"].append(key)
    candidate["held"] = [h for h in candidate["held"] if h["symbol"] not in candidate["symbols"]]
    draft.update(candidate=candidate, changes=_changes(state, required, running, candidate))


def view(state, required, running):
    names = _names(state, required, running)
    watch = _watch(state, required, running)
    for row in watch:
        row["name"] = names.get(row["symbol"], row["name"])
    saved = state.get("theme_draft")
    draft = None
    if saved and saved["expected_revision"] == state["revision"]:
        draft = {**saved["candidate"], **saved["changes"], "id": saved["id"], "base": saved["base"]}
    return dict(themes=deepcopy(state.get("themes", [])), draft=deepcopy(draft),
                watch=watch, watch_blocked=any(r["required"] and r["waiting"] for r in watch),
                catalog=[dict(symbol=key, name=name) for key, name in names.items()],
                topics=list(investment.EXAMPLES))


def command(state, body, required, running):
    """Mutate the transaction-local state only after resolving and validating all inputs."""
    _check(type(body) is dict and type(body.get("action")) is str and body["action"] in _FIELDS)
    action = body["action"]
    _check(type(body.get("revision")) is int and body["revision"] == state["revision"],
           "다른 변경이 있습니다. 최신 화면에서 다시 시도하세요.")
    saved = state.get("theme_draft")
    if action == "theme_save":
        _check(saved and saved["expected_revision"] == state["revision"]
               and saved["id"] == body.get("draft_id"), "초안이 바뀌었습니다. 다시 미리 보세요.")
    fields = body.keys() - {"action", "revision", "request_id"}
    if action == "theme_draft":
        _check("text" in fields and fields <= _FIELDS[action])
        state["theme_draft"] = _draft(state, body, required, running)
        return
    _check(fields == _FIELDS[action] and ("apply" not in fields or type(body["apply"]) is bool))
    themes = state.get("themes", [])
    if action == "theme_save":
        candidate = saved["candidate"]
        _check(candidate["symbols"], "확인된 종목이 없습니다. 종목표에서 선택해 다시 미리 보세요.")
        _check(saved["changes"] == _changes(state, required, running, candidate),
               "관심 목록이나 구독 계획이 변경됐습니다. 다시 미리 보세요.")
        if saved["base"]:
            _lookup(themes, saved["base"], latest=True)["latest"] = False
        themes.append(candidate)
        if body["apply"]:
            _apply(themes, candidate, True)
        state["themes"] = themes
    elif action == "theme_manual":
        key = catalog.symbol(body["symbol"])
        manual = state.get("manual", [])
        if body["apply"]:
            _check(key in _names(state, required, running), "로컬 종목표에 없는 종목입니다.")
            if key not in manual:
                manual.append(key)
        elif key in manual:
            manual.remove(key)
        state["manual"] = manual
    else:
        selected = _lookup(themes, body["theme"], latest=action == "theme_archive")
        if action == "theme_apply":
            _apply(themes, selected, body["apply"])
        elif action == "theme_clone":
            name = intent.label(body["name"])
            _unique(themes, name)
            clone = deepcopy(selected)
            clone.update(id="t-" + secrets.token_hex(8) + "@1", name=name, latest=True, applied=False,
                         cloned_from=selected["id"], created_at=datetime.now(UTC).isoformat())
            themes.append(clone)
        elif action == "theme_archive":
            for row in themes:
                if _family(row) == _family(selected):
                    row.update(applied=False, archived=True)
    state.pop("theme_draft", None)
