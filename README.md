# Stock

Windows에서 한 번 실행하는 로컬 주식 모의 앱이다. 개발은 독립된 6개 저장소에서 진행한다. 이 상위 저장소가 각 모듈의 커밋, 통합 실행, 공통 시나리오와 배포를 관리한다.

[단계별 개발 계획](DEVELOPMENT_PLAN.md) · [전체 구조](ARCHITECTURE.md) · [계약과 레시피](MODULES.md) · [안전 규칙](BROKER.md) · [장애 대응](OPS.md) · [검증 이력](RESOLUTION.md)

## 사용자 실행

1. 배포본의 **Stock.exe**를 한 번 실행한다. 기본 브라우저에서 같은 PC의 `http://127.0.0.1:47831`이 열린다. 창이 자동으로 열리지 않으면 이 주소를 연다. 사용자는 Git, Python, API 키를 준비할 필요가 없다.
2. 최초 상태는 **거래 꺼짐**이다. **모의투자**를 켜고 1주 매수·매도 버튼으로 현금, 보유 수량과 체결 내역을 확인한다. 시작 현금은 1,000만 원이고 예시 005930은 주당 9만 원, 최대 10주, 고정가 즉시 체결, 비용 0원이다. 모드를 끄면 잔고를 유지하고 신규 주문을 막는다.
3. 모의를 끄면 **실전 준비 화면**을 열고 닫을 수 있다. 현재 실계좌 인증과 주문 연동이 없어 실전 주문은 항상 거부된다. 실전 사용 선택, 계좌 확인과 실제 주문 승인을 분리하는 절차는 계획서 6~7단계에 있다.
4. 상단 **예시 대시보드**는 기존 정적 시안을 별도 탭에 연다. 이곳의 잔고·레시피·중지 버튼과 모듈별 독립 예제는 통합 앱의 모의 계좌를 바꾸지 않는다.
5. **앱 종료**를 누르면 세션과 가상 계좌가 사라진다. 운용 제어 탭에서 상태 요청이 15초 이상 중단되면 다음 요청 시 주문을 차단한다. 요청 없이 120초가 지나면 로컬 서버가 종료된다. 브라우저가 백그라운드 탭을 중지할 때도 같은 규칙을 따른다.

![모의 계좌에서 1주 매수 후 각 모듈의 독립 예제를 확인한 화면](app-preview.png)

## 모듈별 독립 개발

각 모듈의 저장소 루트에서 `python -B run.py`를 실행한다. 화면은 정적 대시보드를 열고 나머지는 외부 연결 없이 예제 결과를 JSON으로 출력한다. 통합 앱은 같은 모듈을 프로세스 안에서 호출하므로 별도 서버 6개를 켤 필요가 없다.

| 저장소 | 실행 안내 | 개발 지침 | 검증 시나리오 |
|---|---|---|---|
| interface | [화면과 제어](modules/interface/README.md) | [화면 계약](modules/interface/DEVELOPMENT.md) | [화면 시험](modules/interface/SCENARIOS.md) |
| controller | [모드와 감시](modules/controller/README.md) | [권한과 복구](modules/controller/DEVELOPMENT.md) | [복합 장애](modules/controller/SCENARIOS.md) |
| investment | [종목 선정](modules/investment/README.md) | [후보와 신호](modules/investment/DEVELOPMENT.md) | [시각 검증](modules/investment/SCENARIOS.md) |
| data | [시세와 구독](modules/data/README.md) | [시장과 호출 예산](modules/data/DEVELOPMENT.md) | [수집 시험](modules/data/SCENARIOS.md) |
| trading | [주문 원장](modules/trading/README.md) | [주문과 대조](modules/trading/DEVELOPMENT.md) | [미체결과 재시작](modules/trading/SCENARIOS.md) |
| ai | [모의 평가](modules/ai/README.md) | [학습과 평가](modules/ai/DEVELOPMENT.md) | [시점별 재생](modules/ai/SCENARIOS.md) |

## 소스 실행과 검증

상위 프로젝트에서 Python 3.13과 Node.js 24로 확인했다. Python 소스 실행은 표준 라이브러리만 사용한다. 전체 테스트에는 Node.js도 필요하다.

```powershell
python -B stock_app.py
python -B verify.py
```

실행 중인 앱을 종료한 후 검증하거나 별도 셸에서 검증한다. `python -B stock_app.py --headless --port 0`은 브라우저 없이 임의의 로컬 포트에서 시작하고 주소를 출력한다. 배포 파일은 Git에 넣지 않는다. Windows의 별도 빌드 환경에서 다음 명령으로 프로젝트 루트에 다시 만든다.

```powershell
python -m pip install pyinstaller==6.17.0
python -B build_windows.py
```

## Git 저장소 운영

현재 원본은 로컬에 있다. [Git 서브모듈](https://git-scm.com/docs/git-submodule)의 [상대 경로](.gitmodules)는 이 작업 공간을 원본으로 복제할 때 해당 폴더 안의 6개 저장소를 참조한다. 상위 저장소만 복사하거나 상위 커밋만 백업하면 모듈별 변경 이력이 누락될 수 있다. 로컬 원본을 복제할 때 아래 명령은 **직접 확인한 이 프로젝트 경로에서만** 사용한다. 파일 전송 허용은 이 명령 한 번에만 적용한다.

```powershell
git -c protocol.file.allow=always clone --recurse-submodules "E:/Backup/개인프젝/Stock" "Stock-copy"
git -C Stock-copy submodule status
```

개발자는 변경할 저장소에서 브랜치를 만든 뒤 독립 시험과 커밋을 마친다. 상위에서 전체 시험을 통과한 뒤 그 모듈의 경로만 스테이징해 커밋한다. 예를 들어 매매 모듈을 변경한 경우 다음 순서를 따른다.

```powershell
git -C modules/trading status
python -B verify.py
git diff --submodule=log
git add modules/trading
git commit -m "Update tested trading module"
```

새 복제본의 서브모듈은 상위가 고정한 커밋으로 체크아웃된다. 수정 전 해당 모듈에서 작업 브랜치를 만든다. 모듈 간 계약이 바뀌면 생산자와 소비자 양쪽의 테스트 및 문서를 먼저 맞춘다. 향후 원격 호스팅을 선택하면 각 모듈의 원격 저장소에 해당 커밋을 먼저 제공하고 `git submodule set-url`로 각 경로를 바꾼 다음 `git submodule sync --recursive`와 깨끗한 복제로 확인한다. 현재 외부 원격은 등록하지 않았다.
