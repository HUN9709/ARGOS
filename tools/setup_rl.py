"""Windows용 ARGOS 전용 학습 환경을 준비하거나 오프라인으로 검사합니다."""
import argparse
from importlib import metadata
import os
from pathlib import Path
import subprocess
import sys
import sysconfig


ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / "local" / "rl-env"
PYTHON = ENV / "Scripts" / "python.exe"
BUILDS = {"cuda": "cu128", "cpu": "cpu"}
# PyTorch for Windows and the ARGOS worker, including the dependencies of Jinja2 and SymPy.
PACKAGES = {
    "numpy": "2.3.5", "safetensors": "0.6.2", "psutil": "7.1.3", "packaging": "26.4",
    "setuptools": "80.9.0", "filelock": "4.7.0", "typing-extensions": "4.16.0",
    "sympy": "1.14.0", "mpmath": "1.3.0", "networkx": "3.7",
    "jinja2": "3.1.6", "markupsafe": "3.0.4", "fsspec": "2026.9.0",
}


def require_windows_python():
    if (sys.platform != "win32" or sys.implementation.name != "cpython"
            or sys.version_info[:2] != (3, 13) or sysconfig.get_platform() != "win-amd64"
            or sysconfig.get_config_var("Py_GIL_DISABLED")):
        raise SystemExit("Windows x64용 일반 CPython 3.13이 필요합니다.")


def prepare(check):
    cfg = ENV / "pyvenv.cfg"
    for path in (ENV, cfg, PYTHON, ENV / "Lib" / "site-packages"):
        if path.resolve() != path or path.is_symlink():
            raise SystemExit("local/rl-env의 연결 경로를 확인하세요.")
    if not ENV.exists():
        if check:
            raise SystemExit("local/rl-env가 없습니다. 검사는 환경을 만들지 않습니다.")
        require_windows_python()
        ENV.mkdir(parents=True, exist_ok=False)
        subprocess.run([sys.executable, "-I", "-B", "-m", "venv", str(ENV)], check=True)
    if (not PYTHON.is_file() or not cfg.is_file()
            or "include-system-site-packages = false" not in cfg.read_text(encoding="utf-8").splitlines()):
        raise SystemExit("기존 local/rl-env의 구성을 확인하세요. 자동으로 재생성하지 않습니다.")


def pip(*args):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PIP_")}
    env["PIP_CONFIG_FILE"] = os.devnull
    subprocess.run([str(PYTHON), "-I", "-B", "-m", "pip", "--isolated",
                    "--disable-pip-version-check", "--no-input", *args], env=env, check=True)


def packages(device, check):
    build = BUILDS[device]
    pins = dict(PACKAGES, torch="2.11.0+" + build)
    missing, conflicts = [], []
    for name, expected in pins.items():
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            missing.append(name)
        else:
            if installed != expected:
                conflicts.append(f"{name} {installed} (요청 {expected})")
    if conflicts:
        raise SystemExit("버전 충돌로 기존 환경을 유지합니다. " + ", ".join(conflicts))
    if check and missing:
        raise SystemExit("필수 패키지 누락. " + ", ".join(missing))
    if missing:
        options = ("install", "--no-deps", "--only-binary=:all:", "--index-url")
        other = [f"{name}=={pins[name]}" for name in missing if name != "torch"]
        if other:
            pip(*options, "https://pypi.org/simple", *other)
        if "torch" in missing:
            pip(*options, "https://download.pytorch.org/whl/" + build, "torch==" + pins["torch"])
        return packages(device, True)
    pip("check")


def smoke_test(device):
    import numpy
    import psutil
    import safetensors.torch
    import torch
    if device == "cuda" and (torch.version.cuda != "12.8" or not torch.cuda.is_available()):
        raise SystemExit("CUDA 12.8 및 NVIDIA 드라이버를 확인하세요. CPU로 전환하지 않습니다.")
    x = torch.from_numpy(numpy.ones((2, 2), dtype=numpy.float32)).to(device)
    if x.device.type != device or (x @ x).sum().item() != 8:
        raise SystemExit("선택한 장치에서 텐서 계산에 실패했습니다.")
    name = torch.cuda.get_device_name(0) if device == "cuda" else "CPU"
    print(f"PASS  torch {torch.__version__}  {name}  RAM {psutil.virtual_memory().total/2**30:.1f} GiB")


def models(choice, check):
    if choice == "none":
        return
    if not check:
        subprocess.run([str(PYTHON), "-I", "-B", str(ROOT / "tools" / "setup_kronos.py"),
                        "--model", choice], check=True)
        return
    sys.path.insert(0, str(ROOT / "modules" / "argos-ai"))
    import rl_kronos
    choices = ("small", "base") if choice == "both" else (choice,)
    for name in [rl_kronos.TOKENIZER, *("Kronos-" + variant for variant in choices)]:
        for filename in rl_kronos.ASSETS[name][1]:
            rl_kronos._verified(ROOT / "local" / "rl-models", name, filename)
        print("PASS  SHA-256", name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=BUILDS, required=True, help="설치 또는 검사할 PyTorch 빌드")
    parser.add_argument("--model", choices=("none", "small", "base", "both"), default="none",
                        help="Kronos 가중치 선택 (기본 none)")
    parser.add_argument("--check", action="store_true", help="설치와 다운로드 없이 검사만 실행")
    args = parser.parse_args()
    prepare(args.check)
    if Path(sys.executable) != PYTHON or not sys.flags.isolated or not sys.dont_write_bytecode:
        # Always inspect packages inside the exact worker interpreter, never the calling Python.
        raise SystemExit(subprocess.call([str(PYTHON), "-I", "-B", "-X", "utf8", __file__, *sys.argv[1:]]))
    require_windows_python()
    if Path(sys.prefix) != ENV or sys.prefix == sys.base_prefix:
        raise SystemExit("프로젝트 전용 가상 환경을 확인하세요.")
    packages(args.device, args.check)
    smoke_test(args.device)
    models(args.model, args.check)
    print("PASS  ARGOS RL", args.device, args.model)


if __name__ == "__main__":
    try:
        main()
    except (ImportError, OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"ARGOS RL 준비 실패. {exc}") from None
