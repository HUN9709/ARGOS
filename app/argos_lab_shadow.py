"""Explicit, isolated Lab policy comparison. Only the synthetic validation slice.

    python -B -m app.argos_lab_shadow --workspace PATH inspect RUN_ID
    python -B -m app.argos_lab_shadow --workspace PATH step RUN_ID --recipe FILE --step 0

No imports into the desktop application from Lab, no algorithm.py execution,
no policy activation and no external order path. A legacy export can only be
inspected. A version upgrade must deliberately refresh the reviewed pins below.
"""

import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory


_ROOT = Path(__file__).resolve().parents[1]
_LAB = _ROOT / "argos-lab"
_PINS = {
    # Manifest + source digest of the reviewed, declaration-only PPO subclasses.
    "ppo": "912f71762ae11a73777085c92e7b843703cee9199199fd9639409eaa5a50f1f0",
    "recurrent_ppo": "d67b373bd916399699d42bc28565d6289c07d46ed232f0a741f6c6783d0c2dd8",
    "staged_ppo": "a61957c591778993beb76eb0a375cb2e08ae7db9f7d5f627f4fc7827e78700eb",
}


def _check(ok):
    if not ok:
        raise ValueError("무주문 대조 규격이 올바르지 않습니다.")


def _unique(pairs):
    value = dict(pairs)
    _check(len(value) == len(pairs))
    return value


def _send(request):
    runtime = Path(sys.executable)
    if request.get("recipe", {}).get("project") in _PINS:
        dedicated = _ROOT / "local" / "rl-env" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if dedicated.is_file():
            runtime = dedicated
    request["controller"] = sys.version.split()[0]
    data = json.dumps(request, allow_nan=False).encode("ascii")
    _check(len(data) <= 32 * 1024 * 1024)
    with TemporaryDirectory(prefix="argos-shadow-") as temporary:
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "SystemDrive") if k in os.environ}
        env.update(TEMP=temporary, TMP=temporary, TMPDIR=temporary, CUDA_VISIBLE_DEVICES="")
        try:
            proc = subprocess.run([str(runtime), "-I", "-B", str(Path(__file__).resolve()), "--shadow-worker"],
                                  cwd=temporary, env=env, input=data, capture_output=True, timeout=90,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            raise ValueError("무주문 대조용 Python을 확인하세요.") from None
        if proc.returncode:
            raise ValueError("정책·실행 이력·합성 입력·직전 메모리 또는 실행 버전을 확인하세요.")
        return json.loads(proc.stdout, object_pairs_hook=_unique)


def inspect(workspace, run_id):
    return _send(dict(action="inspect", workspace=str(Path(workspace).absolute()), id=run_id))


def inspect_legacy(path):
    """Check an existing ARGOS v2 export, without migrating or loading its Q policy."""
    return _send(dict(action="legacy", path=str(Path(path).absolute())))


def _json_file(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(32 * 1024 * 1024 + 1)
    _check(len(raw) <= 32 * 1024 * 1024)
    return json.loads(raw, object_pairs_hook=_unique)


def step(workspace, run_id, recipe, step=0, *, snapshot=None):
    if isinstance(recipe, (str, Path)):
        recipe = _json_file(recipe)
    _check(type(recipe) is dict and type(step) is int and step >= 0)
    _check(isinstance(recipe.get("project", "shared_q"), str))
    return _send(dict(action="step", workspace=str(Path(workspace).absolute()), id=run_id,
                      recipe=recipe, step=step, snapshot=snapshot))


def _job(request):
    from argos_research_lab.artifacts import digest, MAX_BYTES
    from argos_research_lab.projects import _check_path, _read
    from argos_research_lab.registry import _Ledger

    root, rid = Path(request["workspace"]), request["id"]
    _check(isinstance(rid, str) and re.fullmatch("[a-f0-9]{32}", rid))
    db_path = root / "registry.sqlite3"
    _check_path(db_path, directory=False)
    # Never instantiate a task manager. It could perform startup recovery.
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        job = _Ledger(db).get(rid)
    _check(job["status"] == "succeeded")
    raw = _read(root / "artifacts" / f"{rid}.policy.json", MAX_BYTES)
    _check(sha256(raw).hexdigest() == job["detail"]["policy"])
    envelope = json.loads(raw, object_pairs_hook=_unique)
    payload = envelope.pop("payload")
    _check(envelope == dict(schema=1, id=rid, kind="policy", spec=digest(job["spec"])))
    return job, payload


def _compatible(job, payload, controller):
    from argos_research_lab import dataset, projects
    from argos_research_lab.artifacts import digest
    from argos_research_lab.learning import _validated_weights

    spec = job["spec"]
    project = spec["project"]
    name = project["id"]
    if (spec.get("recipe") != "portfolio.v1" or project.get("version") != "1.0.0"
            or spec.get("features") or payload.get("schema") != 1):
        return False
    if name == "shared_q":
        if project != {"id": "shared_q", "version": "1.0.0"} or "policy" in payload:
            return False
    elif name in _PINS:
        directory = _LAB / "projects" / name
        files = {k: projects._read(directory / k, 256 * 1024) for k in ("manifest.json", "algorithm.py")}
        normalized = {k: data.replace(b"\r\n", b"\n") for k, data in files.items()}
        if (projects._digest(normalized) != _PINS[name]
                or project != dict(projects._parse(files["manifest.json"]), digest=projects._digest(files))
                or spec["training"]["device"] != "cpu"):
            return False
        policy = payload["policy"]
        _check(digest(policy) == job["detail"]["learned"]
               and set(policy) == {"schema", "kind", "model", "spec", "sha256"}
               and type(policy["schema"]) is int and policy["schema"] == 1 and policy["kind"] == "policy"
               and policy["sha256"] == digest({k: v for k, v in policy.items() if k != "sha256"}))
        _check(policy["spec"]["recurrent"] == (name == "recurrent_ppo")
               and policy["spec"]["account"] == spec["account"] and spec["inputs"] == project["inputs"])
    else:
        return False
    engine = digest({p.name: p.read_text(encoding="utf-8")
                     for p in (_LAB / "argos_research_lab").glob("*.py")})
    env = spec["environment"]
    if env["engine"] != engine or env["platform"] != sys.platform or env["python"] != controller:
        return False
    _validated_weights(payload["weights"])
    _check(digest(dataset._unfreeze(payload["preprocessing"])) == spec["preprocessing"])
    return True


def _step(request, job, payload):
    from argos_research_lab import dataset, inference, portfolio, study
    from argos_research_lab.artifacts import digest

    spec, recipe, index = job["spec"], request["recipe"], request["step"]
    project, source = spec["project"], recipe.get("source", {})
    study._keys(recipe, ("source", "selection", "inputs", "account", "training", "budget", "project", "limits"))
    _check(source.get("type", "synthetic") == "synthetic" and recipe.get("project", "shared_q") == project["id"])
    _check(type(index) is int and index >= 0)
    account = portfolio.normalize_config(recipe.get("account"))
    selection = dict(recipe.get("selection", {}))
    selection.setdefault("intraday", account["session_mode"] == "intraday")
    _check(account == spec["account"] and selection == spec["selection"])
    _check(recipe.get("inputs", project.get("inputs")) == spec["inputs"])
    for key in ("training", "limits"):
        _check(all(spec[key][k] == v for k, v in recipe.get(key, {}).items()))
    with study.data_source(None, source) as (rows, _):
        _check(digest(rows) == spec["data"])
        data = dataset.build(rows, selection, spec["inputs"], frozen=payload["preprocessing"], replay=True)
    frames = data["validation"]
    _check(data["summary"]["selection"]["market"] == spec["market"])
    _check(spec["spans"]["validation"] == dict(start=frames[0]["ts"], end=frames[-1]["ts"], count=len(frames)))
    active = [i for i, f in enumerate(frames) if not f["warmup"]]
    _check(index < len(active) - 1)
    if project["id"] == "shared_q":
        def factory():
            return inference.SharedQ(payload["weights"], account)
    else:
        import torch
        from argos_research_lab import tensor
        runtime = spec["environment"]["runtime"]
        _check(runtime["python"] == sys.version.split()[0] and runtime["torch"] == str(torch.__version__))
        torch.set_num_threads(spec["training"]["threads"])
        algorithm = tensor.PPOAlgorithm()
        algorithm.recurrent = project["id"] == "recurrent_ppo"
        algorithm.input_spec = project["inputs"]

        def factory():
            return tensor.predictor(algorithm, payload["policy"], device="cpu")

    def pack(n, state):
        value = dict(id=job["id"], data=spec["data"], step=n, timestamp=frames[active[n]]["ts"], state=state)
        return {**value, "sha256": digest(value)}

    snapshot = request["snapshot"]
    state, start = None, 0
    if snapshot is not None:
        _check(index > 0)
        start = active[index - 1] + 1
        # A checksum alone does not authenticate a supplied account or memory.
        original = inference.step_through(frames[:start], factory(), account)
        _check(digest(pack(index - 1, original["state"])) == digest(snapshot))
        state = snapshot["state"]
    decision = inference.step_through(frames[start:active[index] + 1], factory(), account, state)
    next_snapshot = pack(index, decision.pop("state"))
    return dict(step=index, decision=decision, snapshot=next_snapshot)


def _worker(request):
    _check(sys.flags.isolated)

    def boundary(event, args):
        if event.startswith(("socket.", "subprocess.", "os.system", "os.exec", "os.spawn", "os.startfile")):
            raise PermissionError
        if event == "import" and args[0].split(".")[0] in ("app", "modules", "projects", "algorithm"):
            raise PermissionError
        if event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
            _check(Path(args[0]).resolve().is_relative_to(Path.cwd()))

    sys.addaudithook(boundary)
    sys.path.insert(0, str(_LAB))
    try:
        from argos_research_lab import legacy
    finally:
        sys.path.pop(0)
    if request["action"] == "legacy":
        return dict(legacy._receipt(Path(request["path"])), compatible=False, mode="read_only",
                    version="argos-lab.v2", orders_enabled=False)
    job, payload = _job(request)
    compatible = _compatible(job, payload, request["controller"])
    if request["action"] == "inspect":
        project = job["spec"]["project"]
        return dict(id=job["id"], project=project["id"], version=project["version"], compatible=compatible,
                    mode="shadow" if compatible else "read_only", policy=job["detail"]["policy"],
                    preprocessing=job["spec"].get("preprocessing"), orders_enabled=False)
    _check(request["action"] == "step" and compatible)
    return _step(request, job, payload)


def main():
    if sys.argv[1:] == ["--shadow-worker"]:
        value = _worker(json.loads(sys.stdin.buffer.read(), object_pairs_hook=_unique))
    else:
        parser = argparse.ArgumentParser(description="격리된 합성 검증 구간의 무주문 대조")
        parser.add_argument("--workspace", type=Path, required=True)
        commands = parser.add_subparsers(required=True, dest="action")
        commands.add_parser("inspect").add_argument("id")
        run = commands.add_parser("step")
        run.add_argument("id")
        run.add_argument("--recipe", type=Path, required=True)
        run.add_argument("--step", type=int, default=0)
        run.add_argument("--snapshot", type=Path)
        args = parser.parse_args()
        if args.action == "inspect":
            value = inspect(args.workspace, args.id)
        else:
            value = step(args.workspace, args.id, args.recipe, args.step,
                         snapshot=_json_file(args.snapshot) if args.snapshot else None)
    print(json.dumps(value, allow_nan=False, separators=(",", ":")))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit("ARGOS shadow comparison refused")
