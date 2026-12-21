<div align="center">

# ARGOS

**국내 주식 전략을 모의 계좌에서 실험하고, 같은 시세로 매매 판단을 다시 확인하는 Windows 앱**

[시작하기](docs/guide/USAGE.md)　·　[장 전 점검](docs/plans/PREMARKET.md)　·　[구조도](docs/architecture/ARCHITECTURE.md)　·　[개발 계획](docs/plans/DEVELOPMENT_PLAN.md)　·　[전체 문서](docs/README.md)

</div>

## 현재 단계

| 구분 | 진행 상황 | 확인할 내용 |
| :--- | :--- | :--- |
| **운영** | [5.4 키움 모의 주문·대조 통과](docs/verification/PHASE54_KIWOOM.md) | [5.2.3 실수신·5.3.1 무주문 재생](docs/verification/PHASE52_VERIFICATION.md#장중-실수신과-무주문-판단)을 통과했습니다. [5.3.2 트레이 운영과 작업 격리](docs/verification/PHASE532_VERIFICATION.md)도 통과했습니다. 거래 전에 [4.5.5 안전 재시험](docs/verification/PHASE455_RETEST.md)을 마쳤습니다. 모의 매수 1주 체결과 별도 1주의 정정·취소를 확인했고, 비용과 잔고를 대조했습니다. |
| **전략 연구** | 4.6 후속 A~K 로컬 검증 완료 | [분봉 수집·보관](docs/verification/PHASE46_HISTORY.md), [순차 검증](docs/verification/PHASE46_FORWARD.md), [이어받기·달력·정규장·분할 체결](docs/verification/PHASE46_HK.md)을 연결했습니다. 실자료 성과 판정은 보류했습니다. |
| **주문** | 일반 실행 시 거래 꺼짐 | 키움 모의 주문은 별도 승인한 검증 실행으로 제한합니다. **운영 현황 → 키움 모의 계좌 잔고 보기 → 키움 잔고 새로고침**에서 잔액과 대조 결과를 확인할 수 있습니다. 실전 주문은 잠겨 있습니다. |

## 빠른 시작

Git과 Python 3.13이 있는 Windows에서 실행하세요. 합성 실험에는 API 키가 필요 없습니다.

```powershell
git clone --recurse-submodules https://github.com/HUN9709/ARGOS.git
Set-Location ARGOS
python -B argos_app.py
```

이미 복제했다면 프로젝트 폴더에서 `git submodule update --init --recursive`로 여섯 모듈을 받으세요. [소스 검증과 Windows 빌드 방법](docs/guide/USAGE.md#소스-실행과-검증)도 제공합니다.

### 처음 해볼 실험

**AI 스튜디오 → 학습 실험실 → [순차 검증 실험실](docs/guide/RL_STUDIO.md#순차-검증-실험실)**에서 84일 예시로 시작하세요. 시드별 매매, 체결 전후 계좌, 같은 노출에서의 하방 위험을 비교할 수 있습니다. 최종 구간은 별도로 한 번만 열 수 있습니다. [화면 보기](docs/images/forward-preview.png)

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
