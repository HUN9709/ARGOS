<div align="center">

# ARGOS

**국내 주식 전략을 모의 실험하고 미국 모의 계좌의 시세와 거래 비용을 비교하는 Windows 앱**

[시작하기](docs/guide/USAGE.md)　·　[장 전 점검](docs/plans/PREMARKET.md)　·　[구조도](docs/architecture/ARCHITECTURE.md)　·　[개발 계획](docs/plans/DEVELOPMENT_PLAN.md)　·　[전체 문서](docs/README.md)

</div>

## 현재 단계

| 구분 | 진행 상황 | 확인할 내용 |
| :--- | :--- | :--- |
| **PPO 실험** | [4.6-M~O 강화학습 비교](docs/guide/RL_EXPERIMENTS.md) | PPO·Recurrent PPO와 Kronos를 선택해 비용 차감 결과를 비교합니다. [Windows 검증과 모델 크기 시험](docs/verification/PHASE46_MNO.md)은 합성 자료 기준입니다. |
| **호가 연구·저장 관리** | [5.7.8~5.7.14 체결·호가 수집과 전략 비교](docs/guide/DEPTH.md) | 30GB 기본 상한과 시간순 자동 정리 옵션을 설정합니다. [실수신·복원과 통합 시험](docs/verification/PHASE5714.md)에서 모의 수신과 외부 모델 검증 범위를 구분합니다. |
| **운용 레시피** | [5.7.5~5.7.7 테마·SOI와 계좌별 관찰](docs/guide/INSTANCES.md) | [검증한 연구 정책](docs/verification/PHASE577.md)을 선택하고 저장 시세로 실행별 비용과 판단을 비교합니다. 주문은 보내지 않습니다. |
| **시장 환경** | [5.7.4 지수·ETF·환율](docs/guide/MARKET_CONTEXT.md) | 운영 현황에서 국내 지수와 업종, 미국 추종 ETF, ECB 참고 환율을 확인합니다. [실제 수집 결과와 구독 제한](docs/verification/PHASE574.md)을 확인하세요. |
| **미국 주식** | [5.5~5.7 미국 모의 조회](docs/guide/US_PAPER.md) | [양사 모의 잔고·AAPL 390분 대조](docs/verification/PHASE55_57.md)를 마쳤습니다. 미국 정규장 실시간 수신은 대기 중입니다. 주문 없이 수수료와 환산액을 비교할 수 있습니다. |
| **국내 운영** | [5.4 키움 모의 주문·대조 통과](docs/verification/PHASE54_KIWOOM.md) | [5.2.3 실수신·5.3.1 무주문 재생](docs/verification/PHASE52_VERIFICATION.md#장중-실수신과-무주문-판단)을 통과했습니다. [5.3.2 트레이 운영과 작업 격리](docs/verification/PHASE532_VERIFICATION.md)도 통과했습니다. 거래 전에 [4.5.5 안전 재시험](docs/verification/PHASE455_RETEST.md)을 마쳤습니다. 모의 매수 1주 체결과 별도 1주의 정정·취소를 확인했고, 비용과 잔고를 대조했습니다. |
| **전략 연구** | 4.6 후속 A~L 로컬 검증 완료 | [분봉 수집·보관](docs/verification/PHASE46_HISTORY.md), [순차 검증](docs/verification/PHASE46_FORWARD.md), [이어받기·달력·정규장·분할 체결](docs/verification/PHASE46_HK.md), [현금과 5개 전략 비교](docs/verification/PHASE46_L.md)를 연결했습니다. 실자료 성과 판정은 보류했습니다. |
| **주문** | 일반 실행 시 거래 꺼짐 | 키움 모의 주문은 별도 승인한 검증 실행으로 제한합니다. **운영 현황 → 키움 모의 계좌 잔고 보기 → 키움 잔고 새로고침**에서 잔액과 대조 결과를 확인할 수 있습니다. 실전 주문은 잠겨 있습니다. |

## Python 환경

[기준 버전](.python-version)은 Windows x64 CPython 3.13.9이며 [지원 범위](pyproject.toml)는 3.13이다. 저장소 루트에서 PowerShell 7으로 `.\setup.ps1`을 실행하면 [기본 의존성](requirements.txt)을 새 `.venv`에 설치하고 검사한다. 다른 인터프리터는 `-PythonExe D:\Python313\python.exe`로 지정한다. 기존 경로는 변경하지 않는다. 별도 경로는 `-Environment D:\venvs\argos`, 오프라인 휠 폴더는 `-Wheelhouse D:\wheels`로 선택한다.

스크립트를 실행할 수 없다면 `py -3.13 -m venv .venv` 후 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`를 실행한다. 아래 예시의 `python` 자리에 가상환경의 `.\.venv\Scripts\python.exe`를 사용한다.

`-Profile dev`는 [개발·시험](requirements-dev.txt)용 `.venv-dev`를 만든다. `-Profile build`는 [빌드](requirements-build.txt)용 `.venv-build`를 만든다. 전체 검증에는 Node.js 20 이상이 필요하다.

학습 환경은 `.\setup.ps1 -Profile cpu` 또는 `.\setup.ps1 -Profile cu128`로 따로 만든다. 기본 대상 경로는 `local\rl-env`다. `verify.py --with-rl`이 이 경로를 사용한다. [Kronos 파일과 기존 환경 점검](modules/argos-ai/RL_INSTALL.md)은 별도 절차다. 직접 설치한다면 새 가상환경에서 [공통 패키지](requirements-rl.txt)를 먼저 설치한 뒤 [CPU](requirements-rl-cpu.txt) 또는 [CUDA 12.8](requirements-rl-cu128.txt) 중 한 파일만 선택해 별도 `pip install -r` 명령으로 설치한다. PyTorch 전용 인덱스와 PyPI 설치를 분리한다.

## 빠른 시작

Git과 Python 3.13이 있는 Windows에서 실행하세요. 합성 실험에는 API 키가 필요 없습니다.

```powershell
git clone --recurse-submodules https://github.com/HUN9709/ARGOS.git
Set-Location ARGOS
.\setup.ps1
.\.venv\Scripts\python.exe -B argos_app.py
```

위 명령은 공개 저장소인 운용 모듈 6개와 [ARGOS Lab](https://github.com/HUN9709/argos-lab)을 함께 받습니다. 로그인 없이 복제할 수 있습니다. [소스 검증과 Windows 빌드 방법](docs/guide/USAGE.md#소스-실행과-검증)도 제공합니다.

기존 복제본에서는 작업 중인 변경을 먼저 보관한 뒤 상위 `main`을 갱신하고 `git submodule update --init --recursive --checkout`을 실행하세요. 이전 설정이 Lab을 건너뛰던 경우에도 고정된 버전을 받습니다. [Lab 설치 방법](https://github.com/HUN9709/argos-lab/blob/2899d6d3e68b7eefa3373233ee91d737c8c8f3e5/README.md)을 따라 별도 연구 환경을 준비할 수 있습니다.

Lab에서 새 정책을 작성할 때는 [강화학습 알고리즘 개발 지침](https://github.com/HUN9709/argos-lab/blob/2899d6d3e68b7eefa3373233ee91d737c8c8f3e5/RL_ALGORITHM_GUIDE.md)을 참고하세요. Q·PPO 보상 교체, Z-score 처리 순서와 `Execute()` 입력을 설명합니다. [단일 종목 일봉 PPO 실습](https://github.com/HUN9709/argos-lab/blob/2899d6d3e68b7eefa3373233ee91d737c8c8f3e5/DEVELOPMENT.md#단일-종목-일봉-ppo-인수-시험)에서는 학습 후 단건 추론과 기간 재생을 대조합니다. Windows 실행본은 `ArgosLab.exe --tray`로 알림 영역에서 시작할 수 있습니다. [트레이와 학습 검증 결과](docs/verification/ARGOS_LAB_03_10.md)도 확인할 수 있습니다.

### 처음 해볼 실험

**AI 스튜디오 → 학습 실험실 → [순차 검증 실험실](docs/guide/RL_STUDIO.md#순차-검증-실험실)**에서 84일 예시로 시작하세요. 시드별 매매, 체결 전후 계좌, 같은 노출에서의 하방 위험을 비교할 수 있습니다. **기준 전략 비교**에서 현금과 단순 보유 대비 비용 차감 수익률을 확인하세요. 최종 구간은 별도로 한 번만 열 수 있습니다. [화면 보기](docs/images/forward-preview.png)

저장된 시세를 쓰려면 **학습 실험실 → [과거 시세](docs/guide/HISTORY.md)**에서 예제 생성, CSV 반입, 키움 모의 분봉 조회 중 하나를 고르세요. **공통 거래일 검사 → 순차 검증에 사용**을 누르면 실제로 확보한 일수에 맞춰 실험 기간을 채웁니다. 키움 조회에는 등록된 모의 키와 매회 동의가 필요합니다.

**예제 · 정규장 전체**를 고르면 키 없이 가상 3종목의 24일치 1분봉을 생성합니다. [정규장 연구](docs/guide/HISTORY.md#정규장-연구)에서 판단 간격, 분당 거래량 참여율과 체결 한도를 바꿔 미체결 잔량과 비용을 비교하세요. [H~O 개발 순서](docs/plans/DEVELOPMENT_PLAN.md#46-후속-ho)를 따릅니다.

기존 6일 비교를 재현하려면 다음 순서로 진행하세요.

1. **AI 스튜디오 → 학습 실험실 → 4.6 전략 검증**에서 당일 청산 또는 익일 이월을 고릅니다.
2. **조건 등록 → 전략 검증 실행**을 누릅니다. 네 전략의 잔량, 비용과 손익을 같은 시드끼리 비교해 보세요.
3. **결과 저장**으로 받은 JSON을 [독립적으로 재계산](docs/guide/RL_STUDIO.md#46-전략-검증)할 수 있습니다.

<details>
<summary>합성 6거래일 검증 화면 보기</summary>

![두 거래일로는 판정할 수 없는 이유와 시드별 원장, 비용 비교](docs/images/study46-preview.png)

</details>

## 저장소 안내

| 경로 | 역할 |
| :--- | :--- |
| [app/](app) | 데스크톱 앱, 연구 작업, 로컬 저장·복구 |
| [modules/](modules) | [인터페이스·운영 제어·투자·데이터·매매·AI](docs/guide/USAGE.md#모듈별-독립-개발) 독립 저장소 6개 |
| [docs/](docs/README.md) | 사용법, 설계, 단계별 계획과 검증 기록 |
| [research/](research/20261220) | [연구 73건의 근거](docs/research/RESEARCH_EVIDENCE.md)와 합성 비교 자료 |
| [tests/](tests) · [tools/](tools) | 자동 시험, 장중 점검, 재현과 복구 도구 |

실행 진입점은 [argos_app.py](argos_app.py), 전체 시험은 [verify.py](verify.py), 배포 빌드는 [build_windows.py](build_windows.py)입니다. 실행 파일과 계좌 기록, 자격 증명은 저장소에 포함하지 않습니다.
