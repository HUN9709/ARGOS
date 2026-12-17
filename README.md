# ARGOS

ARGOS는 Windows용 로컬 모의투자 앱이다. **모의 계좌**에서는 두 종목을 직접 주문한다. **전략 재생**에서는 6개 종목의 가상 데이터로 5분봉 규칙을 비교한다. 실시간 시세, 증권사 연결과 AI 자동주문은 아직 지원하지 않는다.

[단계별 개발 계획](DEVELOPMENT_PLAN.md) · [1단계 검증 결과](PHASE1_VERIFICATION.md) · [2단계 검증 결과](PHASE2_VERIFICATION.md) · [구조도 열기](argos-architecture.html) · [전체 구조](ARCHITECTURE.md) · [계약과 레시피](MODULES.md) · [안전 규칙](BROKER.md) · [장애 대응](OPS.md) · [검증 이력](RESOLUTION.md)

## 기존 앱을 업데이트할 때

먼저 트레이에서 **ARGOS 종료**를 선택한다. 브라우저만 닫으면 앱이 계속 실행된다. 새 버전을 처음 실행하기 전에 기존 `%LOCALAPPDATA%\ARGOS\paper.sqlite3` 파일을 다른 위치에 복사해 둔다. `--db`로 계좌 파일을 지정했다면 그 파일을 백업한다. 실행 파일을 교체해야 한다면 이전 앱이 종료된 뒤 새 `Argos.exe`를 같은 위치에 넣는다.

첫 실행 시 1판 원장을 2판으로 자동 변환한다. 이전 주문·체결·보유량을 유지하며 과거 종가가 없는 날은 종목별 마지막 체결가로 마감 자산을 계산한다. 변환 오류가 나면 원본과 백업을 보존하고 [복구 절차](OPS.md)를 확인한다.

## 전략 재생

1. `Argos.exe`를 실행하고 상단에서 **전략 재생**을 선택한다. 모의투자를 따로 켤 필요가 없다. 모의 계좌의 기존 예약과 거래 상태는 화면을 바꿔도 유지된다.
2. **기본 시세**, **신규 후보 누락 후 복구**, **보유 종목 지연 후 복구** 중 하나를 고른다. 동시 구독 수와 관심 종목을 지정하고 **다시 재생**을 누른다. 매번 별도 메모리 계좌에 가상 현금 1,000만 원으로 시작한다.
3. **10:05**를 선택해 구독 순위와 주문 차단 범위를 확인한다. 종목을 누르면 판단 당시 이용 가능했던 확정 봉과 뉴스, 실제 재생 체결가와 비용이 나온다. **10:10**에는 데이터 복구 여부를 확인할 수 있다. **자동 진행**은 이미 계산된 시점을 순서대로 보여 준다.
4. **기록 저장**으로 입력과 판단 내역을 JSON으로 저장한다. 디스크 계좌라면 기본 경로는 `%LOCALAPPDATA%\ARGOS\paper.sqlite3.replay.sqlite3`이며 거래 계좌와 별도로 결과를 보관한다. `--db :memory:`에서는 자동 저장하지 않는다. [재검증 방법](PHASE2_VERIFICATION.md)에 사용자 입력 파일의 규격과 재현 명령이 있다.

![신규 후보의 체결 누락과 종목별 판단 근거](replay-preview.png)

## 모의 계좌 실행

1. Windows에서 **Argos.exe**를 실행하면 작업 표시줄의 알림 영역(트레이)에 ARGOS 아이콘이 생기고 기본 브라우저에서 `http://127.0.0.1:47831`이 열린다. 배포본 사용에는 Git, Python, API 키가 필요 없다.
2. **거래 꺼짐**으로 시작한다. 새 계좌는 현금 1,000만 원, 삼성전자(`005930`) 9만 원, SK하이닉스(`000660`) 20만 원으로 시작한다. **시세 변경**을 열고 가상 현재가를 입력한 뒤 **적용**하면 보유분 평가액과 이후 체결에 반영된다.
3. 모의투자를 켜고 종목과 수량을 선택한다. 주문당 1~10주, 종목별 최대 10주다. 거래를 켜는 것만으로 주문이 발생하지 않는다. 실전 주문은 잠겨 있고 **예시 대시보드**와 모듈별 독립 예제는 계좌를 바꾸지 않는다.

| 체결 방식 | 사용법 |
|---|---|
| **즉시** | **모의 매수** 또는 **모의 매도**를 누르면 가상 현재가에 전량 체결한다. |
| **직접 체결** | **매수 접수** 또는 **매도 접수**를 누르면 현금이나 주식을 예약한다. **미체결 주문**에서 지정가 조건이 맞을 때 **1주 체결** 또는 **잔량 체결**을 선택한다. **취소 요청** 후에도 추가 체결이 가능하며 **취소 확정**으로 남은 예약을 해제한다. |
| **30초 예약** | **매수 예약** 또는 **매도 예약**을 누르면 30초 뒤 한 번만 실행한다. 실행 전에는 자금을 묶지 않는다. 대기는 한 건까지이며 **예약 취소**로 해제한다. 허가·잔고·한도를 재검사하고 예정 시각부터 5초가 지나면 만료한다. |

**트레이 실행 중**에는 브라우저를 닫아도 30초 예약이 실행된다. 거래를 끄거나 앱을 종료하면 실행 전인 30초 예약은 사라진다. 이미 접수한 미체결 주문과 해당 자금·수량 예약은 다음 실행까지 보존한다.

### 손익과 복구 확인

- **모의 시나리오 → 거래비용**에서 기본 0원 또는 수수료 0.1%와 매도세 0.2%를 선택한다. 새 주문부터 적용하며 체결마다 원 미만을 버린다. 실제 증권사 요율과 무관한 예시다.
- **입출금**에서 가상 현금을 넣거나 뺀다. **결제 예정**에서 주말만 제외한 두 번째 평일에 결제할 금액을 확인한다. 매도 대금은 바로 주문에 쓸 수 있지만 결제 전에는 출금할 수 없다.
- **모의 시나리오 → 다음 모의 거래일**로 마감하고 다음 평일로 이동한다. 날짜는 되돌릴 수 없다. 한국 시간의 평일 날짜가 저장된 거래일보다 늦으면 앱이 자동으로 마감한다. 두 경우 모두 거래가 꺼지며 미체결은 유지된다. **일별 손익**에는 입출금을 제외한 순손익이 남는다.
- **외부 주문 반영**과 **미확인 주문 생성**은 사용 중인 모의 계좌를 변경한다. 외부 주문은 전략이 취소할 수 없다. 미확인 주문은 **계좌 대조**로 로컬 기록을 확인한 뒤 **모의투자 재개**를 선택한다. 대조가 실패하면 잠금을 유지한다. 별도로 시험하려면 `.\Argos.exe --db :memory: --port 47832`로 임시 계좌를 연다.

### Windows 트레이 사용

- **다시 열기** 아이콘을 왼쪽 클릭하거나 오른쪽 클릭 메뉴에서 **창 열기**를 선택한다. 기본 포트로 실행 중인 경우 `Argos.exe`를 다시 실행해도 기존 앱 화면이 열린다.
- **거래 중지** 오른쪽 클릭 메뉴에서 **모의투자 중지**를 선택한다. 30초 예약만 취소하고 앱과 계좌는 유지한다.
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

소스 실행 환경은 Python 3.13을 권장한다. 표준 라이브러리의 SQLite `serialize()`와 `deserialize()`가 필요하다. 전체 테스트에는 Node.js 20 이상도 필요하다.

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
