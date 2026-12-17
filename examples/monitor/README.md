# 장애 대응과 신규 송신 허가 시연

[운영 설계](../../OPS.md)의 한 계좌를 표준 라이브러리로 모의 재생한다. 사건마다 조치 제안과 `state`를 출력한다. 네트워크, 실주문, 자동 재접속, 파일 감시, 백그라운드 실행은 없다.

## 한 줄씩 사건 재생

프로젝트 루트의 PowerShell에서 실행한다.

```powershell
@'
{"type":"order_unknown","incident_id":"o1","seq":1}
{"type":"feed_disconnected","incident_id":"f1","seq":1,"symbol":"005930"}
{"type":"ledger_error","incident_id":"l1","seq":1}
{"type":"feed_reconciled","incident_id":"f1","seq":2,"symbol":"005930"}
'@ | python -B examples/monitor/monitor.py --diagnostics

python -B -m unittest discover -s examples/monitor -v
```

마지막 줄에서 시세 사건만 `awaiting_approval=true`가 된다. 미확인 주문과 원장 장애는 미해결 상태다. 입력 스트림은 조회 전용으로 시작한다. 외부 입력으로 운영 허가를 갱신하거나 재개할 수 없다.

| 발생 → 복구 확인 | 적용 범위 |
|---|---|
| `order_unknown` → `order_reconciled` | 미확인 주문별로 기록한다. 하나라도 미해결이면 계좌 신규 송신을 막고 재전송하지 않는다. |
| `ledger_error` → `ledger_reconciled` | 원장 장애나 계좌 불일치 시 계좌 전체를 막는다. |
| `risk_error` → `risk_recovered` | 위험 관리 모델 실패 시 계좌 전체를 막는다. |
| `feed_disconnected` → `feed_reconciled` | 해당 종목을 막는다. 실패 통지마다 1초, 2초, 4초 뒤 재시도를 제안하고 이후 운영자에게 알린다. |
| `trading_error` → `trading_recovered` | 해당 종목의 매매 판단이 유효해질 때까지 해당 종목을 막는다. |
| `selection_error` → `selection_recovered` | 새 후보 등록을 막는다. 기존 후보는 자격과 필수 신호가 유효할 때만 별도 심사한다. |
| `diagnosis_error` | 운영자에게 알린다. 추가 진단을 요청하지 않는다. |

- `incident_id`는 한 사건의 발생·재시도·복구에 같은 값을 쓰고, 종료 후 재사용하지 않는다. 영문자·숫자·밑줄·하이픈 1~48자다. 실제 계좌·주문번호를 넣지 않는다.
- `seq`는 사건 안에서 증가하는 양의 정수다. 종목 범위 사건에만 숫자 6자리 문자열 `symbol`을 붙인다. 모듈과 범위는 코드로 결정한다. 같은 ID의 유형·종목 변경, 중복 JSON 키, 추가 필드, 과거의 모호한 `model_error`는 거부하고 계좌를 잠근다.
- 중복·과거 순번, 발생 기록 없는 복구, 종료된 사건은 무시한다. 복구 입력은 해당 원본 데이터 대조가 끝났다는 가정이다. 대조 자체를 수행하지 않는다. `--diagnostics`는 사건당 한 번 고정된 모듈·오류 코드·예시 레시피 버전·재시도 횟수만 로컬에 보여 준다.

## 모의 운영자와 최종 허가 확인

```python
from examples.monitor.monitor import Monitor

m = Monitor()
m.heartbeat()                       # 모의 감시기 허가를 15초간 유지
assert m.resume()                   # 최초 명시적 시작
old = m.generation
m.pause()                           # 사용자 중지
assert m.resume()
assert not m.can_send("005930", old)  # 이전 대기 명령은 다시 살리지 않는다

m.propose('{"type":"order_unknown","incident_id":"o1","seq":1}')
assert not m.can_send("005930", m.generation)
m.propose('{"type":"order_reconciled","incident_id":"o1","seq":2}')
assert not m.can_send("005930", m.generation)
assert m.resume()
assert m.can_send("005930", m.generation)
```

`resume()`은 허가가 유효하고 미해결 계좌 장애가 없을 때 대조 완료된 잠금만 해제한다. 미해결 종목과 신규 후보 등록 제한은 남을 수 있다. 최종 송신 검사에는 승인 시점에 저장한 세대를 사용한다. 허가 만료 후에는 다시 `heartbeat()`와 `resume()`이 필요하다. 잘못된 입력은 누락 구간 대조를 가정한 `confirm_input_review()`까지 필요하다.

모든 상태는 단일 프로세스 메모리에만 남는다. 실제 연동에는 영속 원장, 재시작 시 이전 명령 폐기 및 대조, 독립 감시기, 입력 출처·운영자 권한 검증, 전송 직전 원자적 검사와 증권사 호출 한도 처리가 필요하다.
