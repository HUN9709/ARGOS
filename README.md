# ARGOS

ARGOS는 Windows에서 실행하는 로컬 주식 모의투자 앱이다. **현재 1단계 개발 중**으로 두 종목이 한 계좌의 가상 현금을 공유한다. 증권사 연결과 AI 자동주문은 아직 지원하지 않는다.

[단계별 개발 계획](DEVELOPMENT_PLAN.md) · [구조도 열기](argos-architecture.html) · [전체 구조](ARCHITECTURE.md) · [계약과 레시피](MODULES.md) · [안전 규칙](BROKER.md) · [장애 대응](OPS.md) · [검증 이력](RESOLUTION.md)

## 사용자 실행

1. Windows에서 **Argos.exe**를 실행하면 작업 표시줄의 알림 영역(트레이)에 ARGOS 아이콘이 생기고 기본 브라우저에서 `http://127.0.0.1:47831`이 열린다. 배포본 사용에는 Git, Python, API 키가 필요 없다.
2. 매번 **거래 꺼짐**으로 시작한다. **모의투자**를 켜고 종목과 수량을 선택해 매수·매도한다. 새 계좌의 현금은 1,000만 원이다. 한 번에 1~10주까지 주문할 수 있고 종목별 최대 보유량은 10주다.
3. 삼성전자(`005930`)는 9만 원, SK하이닉스(`000660`)는 20만 원으로 고정한 예시 가격이다. 주문 실행 시 표시가에 체결되고 거래비용은 0원이다. 현금, 종목별 보유량과 최근 체결 50건을 확인할 수 있다.
4. 모의를 끄면 신규 주문을 막고 **실전 준비 화면**을 열 수 있다. 실전 주문은 항상 거부된다. **예시 대시보드**와 모듈별 독립 예제는 이 계좌를 변경하지 않는다.
5. **트레이 실행 중** 표시가 있으면 브라우저를 닫아도 앱과 모의투자 상태가 유지된다. 엔진 자체 점검이 15초간 끊기거나 계좌 오류가 발생하면 거래를 중지한다.

### 30초 뒤 한 번 주문하기

모의투자를 켜고 종목과 수량을 고른다. **30초 후 모의 주문**을 체크한 뒤 **매수 예약** 또는 **매도 예약**을 누른다. **트레이가 켜져 있으면 화면을 닫아도 실행된다.** AI가 종목을 고르거나 같은 주문을 반복하는 기능은 아직 없다.

- 한 번에 한 건만 대기할 수 있다. 다른 주문을 내려면 기존 예약이 끝날 때까지 기다리거나 **예약 취소**를 누른다.
- 등록 시 현금을 미리 차감하지 않는다. 실행할 때 거래 허가, 가용 현금, 매도 가능 수량과 보유 한도를 다시 확인한다. 예정 시각부터 5초가 지나면 미실행 주문은 만료된다.
- 모의투자를 중지하거나 앱을 종료하면 대기 주문은 취소된다. 재시작해도 다시 실행되지 않는다.

### Windows 트레이 사용

- **다시 열기** 아이콘을 왼쪽 클릭하거나 오른쪽 클릭 메뉴에서 **창 열기**를 선택한다. 기본 포트로 실행 중인 경우 `Argos.exe`를 다시 실행해도 기존 앱 화면이 열린다.
- **거래 중지** 오른쪽 클릭 메뉴에서 **모의투자 중지**를 선택한다. 대기 주문을 취소하고 앱과 계좌는 유지한다.
- **완전히 종료** 오른쪽 클릭 메뉴에서 **ARGOS 종료**를 선택하거나 화면의 **앱 종료**를 누른다. 다음 실행 시 기본 원장 `%LOCALAPPDATA%\ARGOS\paper.sqlite3`에서 잔고와 체결 내역을 복원한다. 거래는 다시 켜야 한다.

| PowerShell에서 실행 | 시작 동작 |
|---|---|
| `.\Argos.exe` | 트레이와 브라우저를 함께 연다. |
| `.\Argos.exe --tray` | 트레이만 시작하고 브라우저는 나중에 연다. |
| `.\Argos.exe --no-tray` | 브라우저만 연다. |
| `.\Argos.exe --headless` | 트레이와 브라우저 없이 로컬 서버만 시작한다. |

트레이 없이 실행하면 상태 요청이나 명령이 120초간 없을 때 서버가 종료된다. Windows 이외의 환경이나 트레이 초기화에 실패한 경우에도 같은 기준이 적용된다. Windows 로그인 시 자동 시작은 등록하지 않는다.

![ARGOS 모의 계좌 화면](app-preview.png)

## 모듈별 독립 개발

상위 저장소 `ARGOS`가 아래 6개 Git 서브모듈의 커밋, 통합 시험과 배포를 관리한다. 각 모듈의 저장소 루트에서 `python -B run.py`를 실행하면 인터페이스는 예시 대시보드를 열고 나머지는 예제 결과를 JSON으로 출력한다. 통합 앱은 같은 프로세스에서 모듈을 호출한다.

| 저장소 | 실행 안내 | 개발 지침 | 검증 시나리오 |
|---|---|---|---|
| argos-interface | [화면과 제어](modules/argos-interface/README.md) | [화면 계약](modules/argos-interface/DEVELOPMENT.md) | [화면 시험](modules/argos-interface/SCENARIOS.md) |
| argos-controller | [모드와 감시](modules/argos-controller/README.md) | [권한과 복구](modules/argos-controller/DEVELOPMENT.md) | [복합 장애](modules/argos-controller/SCENARIOS.md) |
| argos-investment | [종목 선정](modules/argos-investment/README.md) | [후보와 신호](modules/argos-investment/DEVELOPMENT.md) | [시각 검증](modules/argos-investment/SCENARIOS.md) |
| argos-data | [시세와 구독](modules/argos-data/README.md) | [시장과 호출 예산](modules/argos-data/DEVELOPMENT.md) | [수집 시험](modules/argos-data/SCENARIOS.md) |
| argos-trading | [주문 원장](modules/argos-trading/README.md) | [주문과 대조](modules/argos-trading/DEVELOPMENT.md) | [미체결과 재시작](modules/argos-trading/SCENARIOS.md) |
| argos-ai | [모의 평가](modules/argos-ai/README.md) | [학습과 평가](modules/argos-ai/DEVELOPMENT.md) | [시점별 재생](modules/argos-ai/SCENARIOS.md) |

## 소스 실행과 검증

상위 프로젝트에서 Python 3.13과 Node.js 24로 확인했다. Python 소스 실행은 표준 라이브러리만 사용한다. 전체 테스트에는 Node.js도 필요하다.

```powershell
python -B argos_app.py
python -B verify.py
```

실행 파일과 소스 양쪽 모두 위의 실행 옵션과 `--db PATH`를 지원한다. `--db :memory:`로 실행하면 종료 시 해당 계좌가 사라지고 기본 원장은 바뀌지 않는다. `python -B argos_app.py --headless --port 0 --db :memory:`는 트레이와 브라우저 없이 임시 계좌와 임의의 로컬 포트로 시작하고 주소를 출력한다.

배포 파일은 Git에 넣지 않는다. Windows의 별도 빌드 환경에서 다음 명령으로 프로젝트 루트에 다시 만든다.

```powershell
python -m pip install pyinstaller==6.17.0
python -B build_windows.py
```

## Git 저장소 운영

현재 원본은 로컬에 있다. [Git 서브모듈](https://git-scm.com/docs/git-submodule)의 [상대 경로](.gitmodules)는 이 작업 공간을 원본으로 복제할 때 해당 폴더 안의 6개 저장소를 참조한다. 상위 저장소만 복사하거나 상위 커밋만 백업하면 모듈별 변경 이력이 누락될 수 있다. 로컬 원본을 복제할 때 아래 명령은 **직접 확인한 이 프로젝트 경로에서만** 사용한다. 파일 전송 허용은 이 명령 한 번에만 적용한다.

```powershell
git -c protocol.file.allow=always clone --recurse-submodules . ../ARGOS-copy
git -C ../ARGOS-copy submodule status
```

개발자는 변경할 저장소에서 브랜치를 만든 뒤 독립 시험과 커밋을 마친다. 상위에서 전체 시험을 통과한 뒤 그 모듈의 경로만 스테이징해 커밋한다. 예를 들어 매매 모듈을 변경한 경우 다음 순서를 따른다.

```powershell
git -C modules/argos-trading status
python -B verify.py
git diff --submodule=log
git add modules/argos-trading
git commit -m "Update tested argos-trading module"
```

새 복제본의 서브모듈은 상위가 고정한 커밋으로 체크아웃된다. 수정 전 해당 모듈에서 작업 브랜치를 만든다. 모듈 간 계약이 바뀌면 생산자와 소비자 양쪽의 테스트 및 문서를 먼저 맞춘다. 향후 원격 호스팅을 선택하면 각 모듈의 원격 저장소에 해당 커밋을 먼저 제공하고 `git submodule set-url`로 각 경로를 바꾼 다음 `git submodule sync --recursive`와 깨끗한 복제로 확인한다. 현재 외부 원격은 등록하지 않았다.
