"""Launch the local, isolated 4.6 worker. No executable, path or shell from the HTTP API."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic,sleep

from app.argos_modules import directory
from app.argos_research_lock import ResearchBusy, research_lease
from app.argos_rl_data import require,pack,comparison


def idle_usage():
    return dict(cpu_pct=None,ram_gb=None,gpu_pct=None,vram_gb=None,peak_vram_gb=0,peak_ram_gb=0,elapsed_s=0)


MESSAGES = {
    "busy":"다른 연구 작업이 끝나면 이어 하기를 선택하세요.",
    "paused":"요청에 따라 학습을 중지했습니다.",
    "ram":"학습 작업의 RAM 상한에 도달했습니다. 최근 완료한 회차까지 보존합니다.",
    "vram":"GPU 메모리가 부족합니다. 다른 GPU 작업을 종료하거나 설정을 조정하세요.",
    "cuda":"선택한 CUDA 장치를 사용할 수 없습니다. 드라이버와 학습 환경을 확인하세요.",
    "weights":"선택한 Kronos 가중치와 토크나이저의 크기·버전을 확인하세요.",
    "invalid":"학습 자료, 모델 또는 저장된 체크포인트의 내용이 일치하지 않습니다.",
    "environment":"전용 Python 환경과 학습 폴더의 권한을 확인하세요.",
    "monitor":"학습 자원 감시가 중단되어 작업을 멈췄습니다.",
    "training":"학습 프로세스가 완료되지 않았습니다. 이전 모델은 보존됩니다.",
}


class Halt(Exception):
    def __init__(self,code):
        self.code = code if code in MESSAGES else "training"
        super().__init__(MESSAGES[self.code])


def _env(threads):
    keys = ("SystemRoot","WINDIR","SystemDrive","TEMP","TMP","USERPROFILE","LOCALAPPDATA",
            "APPDATA","ProgramData","ProgramFiles","ProgramW6432","ProgramFiles(x86)",
            "CommonProgramFiles","CommonProgramFiles(x86)","CommonProgramW6432","USERNAME","COMSPEC","NUMBER_OF_PROCESSORS","PROCESSOR_ARCHITECTURE","LANG")
    env = {k:os.environ[k] for k in keys if k in os.environ}
    if os.name=="nt":
        base = env.get("SystemRoot","C:/Windows")
        env["PATH"] = os.pathsep.join((str(Path(base)/"System32"),base))
    else:
        env["PATH"] = os.defpath
    env.update(OMP_NUM_THREADS=str(threads),MKL_NUM_THREADS=str(threads),OPENBLAS_NUM_THREADS=str(threads),
               CUBLAS_WORKSPACE_CONFIG=":4096:8",HF_HUB_OFFLINE="1",TRANSFORMERS_OFFLINE="1")
    return env


def _read(path):
    try:
        return json.loads(path.read_bytes())
    except (PermissionError,FileNotFoundError):
        return None


class Runtime:
    def __init__(self,base=None):
        root = Path(sys.executable).resolve().parent if getattr(sys,"frozen",False) else Path(__file__).resolve().parents[1]
        local = (Path(base).resolve() if base else root)/"local"
        self.python = local/"rl-env"/("Scripts/python.exe" if os.name=="nt" else "bin/python")
        self.script = directory("ai")/"rl_runner.py"
        self.models = local/"rl-models"
        self.flags = getattr(subprocess,"CREATE_NO_WINDOW",0)
        self.info = None

    def _cmd(self,*args):
        return [str(self.python),"-I","-B","-u",str(self.script),*map(str,args)]

    def probe(self,refresh=False):
        if self.info and not refresh:
            return self.info
        try:
            raw = subprocess.check_output(self._cmd("probe",self.models),env=_env(1),
                stdin=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=self.flags,timeout=5)
            self.info = json.loads(raw)
        except (ValueError,subprocess.SubprocessError,OSError):
            self.info = dict(ready=False,reason="프로젝트의 전용 학습 환경을 준비하세요. 저장 결과는 계속 볼 수 있습니다.",
                             cores=os.cpu_count() or 1,ram_gb=0,gpu="",vram_gb=0,cuda=False,small=False,base=False)
        return self.info

    def check(self,cfg):
        info = self.probe(refresh=True)
        require(info["ready"],"전용 학습 환경을 확인하세요.")
        require(cfg["threads"]<=info["cores"] and cfg["ram_gb"]<=info["ram_gb"],
                "사용 가능한 CPU 스레드 또는 RAM 범위를 초과했습니다.")
        require(cfg["device"]!="cuda" or info["cuda"] and cfg["vram_gb"]<=info["vram_gb"],MESSAGES["cuda"])
        require(cfg["kronos"]=="off" or info[cfg["kronos"]],MESSAGES["weights"])

    def run(self,payload,dest,update,stop):
        try:
            with research_lease():
                return self._run(payload,dest,update,stop)
        except ResearchBusy as exc:
            raise Halt("busy") from exc

    def _run(self,payload,dest,update,stop):
        with TemporaryDirectory(prefix="argos-rl-run-") as folder:
            work = Path(folder)
            (work/"input.json").write_bytes(pack(payload))
            cfg = payload["config"]
            with subprocess.Popen(self._cmd(work,self.models,dest,os.getpid()),env=_env(cfg["threads"]),
                    cwd=folder,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                    creationflags=self.flags) as child:
                try:
                    self._follow(child,work,update,stop)
                finally:
                    if child.poll() is None:
                        child.terminate()
                        child.wait(timeout=5)
            value = _read(work/"result.json")
            if not value:
                raise Halt("training")
            if value.get("error"):
                raise Halt(value["error"])
            report = comparison(payload,value["report"])
            update(100,"검증 결과 저장",value["usage"])
            return report

    @staticmethod
    def _follow(child,work,update,stop):
        stopping = None
        heartbeat = monotonic()
        previous = None
        while child.poll() is None:
            pulse = _read(work/"pulse.json")
            if pulse and pulse!=previous:
                heartbeat = monotonic()
                previous = pulse
                update(pulse["progress"],pulse["message"],pulse["usage"])
            if stop() and stopping is None:
                stopping = monotonic()
                (work/"stop").touch()
            if stopping and monotonic()-stopping>6:
                raise Halt("paused")
            if monotonic()-heartbeat>60:
                raise Halt("monitor")
            sleep(.15)
