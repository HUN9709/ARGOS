# ARGOS 5단계 · 병행 작업 A~D

**2026년 12월 20일 로컬 통합 검증.** [5.4 사전 개발](PHASE54_LOCAL_VERIFICATION.md) 이후 추가한 작업이다. 5.2.3 실제 장중 수신과 5.3 실시간 판단·재생은 대기 중이다. 외부 증권사 접속과 외부 주문은 각각 0건이다. 자동 실행 예약은 없다.

## 실행과 데이터

기존 앱을 트레이의 **ARGOS 종료**로 끝낸 뒤 `build/phase54-ready/Argos.exe`를 실행한다. 기본 프로필 경로와 별칭은 그대로 사용한다. 수동 데이터 변환은 없다. 이 빌드의 SHA-256은 `48cea94e7b7625581f8511788b59f39df6fe3dc250c0f0fe2e5d675a0245ad7f`이다. 루트의 이전 실행 파일은 보존했다.

| 작업 | 사용 위치 | 확인할 내용 |
|---|---|---|
| A [감시와 복구](../guide/OPS.md#독립-감시와-알림) | 대시보드 → 독립 감시·감시 알림 | 앱의 CPU·메모리, 디스크 여유, 마지막 응답과 복구 횟수. 트레이 실행 시 자동으로 감시한다. |
| B [계좌별 백업](../guide/BACKUP.md) | 대시보드 → 로컬 백업 | 정상 종료 후 변경 시 저장한다. 자동 사본은 최근 5개를 유지한다. 복구는 명령행으로 새 폴더에서 검증한다. |
| C [학습 자료](../architecture/TRAINING_DATA.md) | 매매 관찰 → 완료된 실행 → 자료 검증 → JSON 저장 | 후보와 보류를 포함한 판단 ID에 시점별 입력, 위험 심사, 연습 체결, 이후 가격과 가정 손익을 연결한다. |
| D [키움 규격 연습](https://github.com/HUN9709/argos-trading/blob/a9b592e6971c2494a436b207cb6280efe8e35183/DEVELOPMENT.md) | 매매 관찰 → 시나리오 선택 → 키움 규격 시험 | 합성 시세와 임시 계좌를 사용한다. 매수·정정·취소·조회는 이 PC에서만 처리한다. 매도는 모듈 시험에 포함했다. |

**보관 주의** 로컬 백업의 대화·모의 계좌 기록과 내려받은 JSON은 암호화되지 않는다. Windows에 등록한 증권사 키는 백업하지 않는다. 백업은 같은 디스크에 저장되며 디스크 전체 유실이나 모든 사본을 한꺼번에 과거로 되돌리는 상황은 감지하지 못한다. 다른 기기로 자동 전송하지 않는다.

## 시험 결과

[오프라인 전체 시험](../../verify.py) 700건 통과. 모듈 합계 434건과 상위 앱·도구 266건이다. 아래 감시·백업·학습·주문 대상 시험은 이 합계에 포함했다. 별도의 로컬 WebSocket 1건과 Windows 4종은 합계에 더하지 않았다.

| 범위 | 결과 |
|---|---|
| 모듈 단독 | 인터페이스 81, 운영 제어 26, 투자 58, 데이터 101, 매매 125, AI 43건 통과 |
| [감시](../../tests/test_watchdog.py) | 7건. 최초 장애 후 예약금 90,000원 보존, 거래·구독 꺼짐, 대기 주문 재개 0건. 두 번째 장애와 정상 종료 시 재시작하지 않았다. |
| [백업](../../tests/test_backup.py) | 14건. 기본·별칭 프로필 각각 10개 SQLite 파일을 대조했다. 손상·계좌 혼합·공간 부족·쓰기 중단과 기억 철회를 검사했다. |
| [학습](../../tests/test_training_data.py) | 15건. 합성 하루 117,009건으로 판단 78건을 추출했다. 77건 유효, 1건 보류, 이후 5분·15분·60분 가격 각각 77·75·66건 확인. 다음 거래일 자료는 없어 0건이었다. 실수신 학습 가능 0건. |
| [주문 규격](https://github.com/HUN9709/argos-trading/blob/a9b592e6971c2494a436b207cb6280efe8e35183/test_kiwoom_orders.py) | 16건. 주문·정정·취소, 체결 통지와 잔고, 중복 처리, 가상 시각에서 토큰 갱신 및 호출 간격, 응답 유실 후 조회·대조를 확인했다. |
| [로컬 WebSocket](https://github.com/HUN9709/argos-trading/blob/a9b592e6971c2494a436b207cb6280efe8e35183/verify_kiwoom_ws.py) | 1건. 임시 로그인과 등록, 중복 체결 통지를 로컬 소켓으로 전달했다. 앱의 규격 시험은 REST에 로컬 HTTP를 쓰고 주문체결 통지는 같은 프로세스의 합성 메시지로 처리한다. |
| [Windows A~D](../../tools/verify_abcd_ui.py) | Edge 폭 320·375·768·1024·1380에서 확인했다. 10주 중 2주 체결·8주 취소, 중복 통지 1건 제외, 예약금 0원. 판단 6건, 사후 5분 가격 4건과 연습 체결 2건을 JSON에서 확인했다. 재시작 후 연습 주문을 추가하지 않았다. |
| [이전 버전 호환](../../tools/verify_phase54_ui.py) | 5.4 로컬 빌드에서 만든 가짜 키와 임시 프로필 복원, 네 화면과 다섯 너비, 대화 삭제·요약 및 작업 인계 검증 |
| [복합 장애](../../tools/verify_phase54_recovery.py) | 대화 저장소 잠금 중에도 관찰을 유지했다. 재시작 후 연구 15건 중 5건만 재개, 응답 유실 주문 재전송 0건, 1주 체결·400,400원 예약 확인 |
| [트레이](../../tools/verify_windows.py) | 별도 임시 계좌에서 화면 요청 없이 매수 후 122초, 매도 후 122초 동안 모의 거래를 유지했다. 일시정지 후 늦은 체결 1회 반영, 중복 통지 무시, 실전 요청 거절과 종료 시 미실행 예약 취소를 확인했다. 트레이 없는 비교 앱은 유휴 120.9초에 종료했다. |

## 검증 경계

- 감시기는 반응이 없는 기존 앱과 같은 원장을 여는 프로세스를 동시에 실행하지 않는다. 기존 프로세스가 끝날 때까지 기다리며 무기한 정지에는 수동 점검이 필요하다. 경고는 앱 기록과 트레이의 Windows 경고음으로 제공한다.
- 시점별 1분·5분·15분·일봉은 필요한 체결과 마감 증거가 있을 때만 제공한다. 사후 가격은 주문 체결 성과와 구분한다. LLM 호출과 외부 주문이 없는 실행의 해당 값은 비워 둔다. 모델 훈련·승격은 이번 작업에 포함하지 않는다.
- [주문체결 형식](https://openapi.kiwoom.com/m/guide/apiguide/14/00)과 [계좌 평가 잔고](https://openapi.kiwoom.com/m/guide/apiguide/08/kt00018)를 참고해 국내 현금 지정가 사례를 구현했다. 가상 시계·고정 비용·단일 연습 계좌를 쓴다. 실제 토큰, 호출 제한, 통지 순서, 거래 비용과 계좌 대조는 외부 시험이 필요하다.
- [장중 검증](PHASE54_LOCAL_VERIFICATION.md#다음-장중-검증)을 먼저 실행한다. 단기 검증은 두 봉이 확정되면 끝날 수 있어 유효 판단 이후 5분 가격까지 필요한 학습 표본이 없을 수 있다. 장기 자료는 매매 관찰과 시세 수집을 더 오래 유지해 확보한다. 외부 모의 주문은 [5단계 계획](../plans/PHASE5_PROTOCOL.md)의 안전 재시험과 별도 승인을 거친다.

## 재현

아래 명령은 프로젝트 루트와 Windows 빌드용 Python 환경을 기준으로 한다. 브라우저 시험은 Playwright와 Edge, 트레이 시험은 대화형 Windows가 필요하다. 이전 호환 시험은 이전 실행 파일 사본을 사용한다.

```powershell
python -B verify.py
python -B modules/argos-trading/verify_kiwoom_ws.py -v
python -B build_windows.py --output build/phase54-ready
python -B tools/verify_abcd_ui.py --exe build/phase54-ready/Argos.exe
python -B tools/verify_phase54_ui.py --exe build/phase54-ready/Argos.exe --previous build/phase54/Argos.exe
python -B tools/verify_phase54_recovery.py --exe build/phase54-ready/Argos.exe
python -B tools/verify_windows.py build/phase54-ready/Argos.exe
```
