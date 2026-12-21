"""Explicit, reproducible installation of public Kronos safetensors. No API key or runtime downloads."""
import argparse
from hashlib import sha256
from importlib import import_module
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "argos-ai"))
kronos = import_module("rl_kronos")
MODELS = ROOT / "local" / "rl-models"


class PublicCDN(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        if (url.scheme != "https" or url.port not in (None, 443) or url.username or url.password
                or not (url.hostname == "huggingface.co" or url.hostname.endswith((".huggingface.co", ".hf.co")))):
            raise ValueError("공식 모델 배포 경로를 벗어난 다운로드입니다.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def install(name, filename):
    revision, files = kronos.ASSETS[name]
    size, digest = files[filename]
    target = MODELS / name / filename
    if target.resolve() != target.absolute() or target.is_symlink():
        raise ValueError(kronos.BAD_ASSETS)
    if target.exists():
        kronos._verified(MODELS, name, filename)
        print("Verified", name, filename)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    url = f"https://huggingface.co/NeoQuasar/{name}/resolve/{revision}/{filename}"
    check = sha256()
    count = 0
    print("Installing", name, revision, filename, size, flush=True)
    with NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        staging = Path(tmp.name)
    try:
        request = Request(url, headers={"User-Agent":"ARGOS-local-Kronos/1.0", "Accept-Encoding":"identity"})
        with build_opener(PublicCDN()).open(request,timeout=90) as src, staging.open("wb") as out:
            while block := src.read(1024*1024):
                count += len(block)
                if count > size:
                    raise ValueError(kronos.BAD_ASSETS)
                out.write(block)
                check.update(block)
        if count != size or check.hexdigest() != digest:
            raise ValueError(kronos.BAD_ASSETS)
        if target.exists() or target.is_symlink() or target.resolve() != target.absolute():
            raise ValueError(kronos.BAD_ASSETS)
        staging.rename(target)
        print("Verified", name, filename, digest, flush=True)
    finally:
        staging.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model",choices=("small","base","both"),default="small")
    choice = parser.parse_args().model
    variants = ("small","base") if choice == "both" else (choice,)
    for name in [kronos.TOKENIZER, *("Kronos-"+v for v in variants)]:
        for filename in kronos.ASSETS[name][1]:
            install(name,filename)


if __name__ == "__main__":
    main()
