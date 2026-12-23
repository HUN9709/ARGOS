"""One advisory CPU training lease for ARGOS and its optional research CLI."""
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile


class ResearchBusy(ValueError):
    pass


@contextmanager
def observation_priority():
    """Signal priority to offline learners without ever blocking the observer."""
    try:
        marker = tempfile.NamedTemporaryFile(prefix="argos-observe-", suffix=".active")
    except OSError:
        yield
        return
    with marker:
        yield


@contextmanager
def research_lease():
    # Same protocol in both standalone repositories. The OS releases on process exit.
    path = Path(tempfile.gettempdir()) / "argos-research-v1.lock"
    if path.is_symlink() or (path.exists() and path.stat().st_nlink != 1):
        raise ResearchBusy("학습 잠금 파일을 확인하세요.")
    with path.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ResearchBusy("다른 연구 작업이 실행 중입니다.") from exc
        yield
