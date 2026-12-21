# 미국 모의투자 조회 설계 · 5.5~5.7

[사용자 가이드](../guide/US_PAPER.md) · [개발 계획](../plans/DEVELOPMENT_PLAN.md) · [5단계 검증 절차](../plans/PHASE5_PROTOCOL.md)

미국주식 경로는 모의 계좌 두 곳의 자료를 출처별로 유지하고 같은 조건에서 비교한다. 국내 연습 원장에서는 평가액만 읽는다. **미국 모의 주문·정정·취소, 실계좌 연결, 실제 환전과 학습 정책의 자동 실행은 이 범위에 없다.** 5.4 국내 모의 주문 권한을 미국 경로에 넘기지 않는다.

| 단계 | 목표 | 구현 경계 |
|---|---|---|
| 5.5 | 시장·종목·거래일·비용 규칙 | [거래일과 시세 검증](../../modules/argos-data/sessions.py), [달러 수수료](../../modules/argos-trading/us_fees.py) |
| 5.6 | 미국 모의 조회와 공급자 비교 | [키움 미국 모의](../../modules/argos-data/kiwoom_us.py), [Alpaca Paper](../../modules/argos-data/alpaca_us.py), [분봉 보관](../../app/argos_us_store.py) |
| 5.7 | 달러 자산·환산 비용·통합 평가 | [계좌 요약과 환산](../../modules/argos-trading/us_book.py), [미국 모의투자 화면](../../modules/argos-interface/us.js) |

## 요청과 상태 관리

[로컬 HTTP 서버](../../argos_app.py)가 [USDesk](../../app/argos_us.py) 한 인스턴스에 미국 모의 작업을 전달한다. 브라우저는 로컬 서버에만 요청하고 공급자 연결은 Python 어댑터가 맡는다. 외부 연결과 키 등록은 Windows 기본 프로필로 제한한다. 별도 5.4 검증 실행에서는 미국 경로를 차단한다.

| 경로 | 처리 |
|---|---|
| `GET /us` | 로컬 등록 상태, 진행 중인 작업, 거래일, 만료 전 잔고, 최근 시세와 저장된 분봉 요약을 반환한다. 외부 조회를 시작하지 않는다. |
| `POST /us` | 세션·권한·Origin·JSON 형식·본문 크기와 허용된 필드를 검사한다. `action`과 `revision`이 필요하다. 작업 중이면 202, 상태가 맞지 않으면 409를 돌려준다. |
| `GET /us/bars.csv` | `provider`, `symbol`, `day` 조합으로 읽은 저장본을 다시 검증하고 UTF-8 BOM이 있는 CSV로 반환한다. |

- 로컬 설정과 계산은 `watch`, `fx`, `fees`, 표시 정리는 `clear`로 처리한다. `paste`, `show`, `delete`는 각각 Windows 등록창 열기, 창 다시 표시, 해당 등록 삭제다. `order_enabled`는 항상 `false`다.
- `balance`, `history`, `stream`은 각각 한 번의 명시적 동의가 필요하다. 한 요청의 범위는 선택한 공급자와 저장된 종목 목록이다. `both`는 과거 분봉과 실시간 관찰에만 쓸 수 있다. 잔고는 한 계좌씩 확인한다.
- 동시에 하나의 작업을 진행한다. 두 공급자의 실시간 관찰은 한 작업 안에서 병렬로 실행한다. 한쪽이 실패하면 다른 쪽도 다음 권한 검사에서 중단한다. `stop`은 취소 신호를 설정하고 잔고와 최근 시세를 지운다. 진행 중인 통신은 응답이나 제한 시간까지 기다릴 수 있다. 종료·중단 후 외부 작업을 자동 재개하지 않는다.

## 키와 계좌의 경계

[USKeys](../../app/argos_us_keys.py)는 Windows 자격 증명 관리자에 공급자·원장 경로별 등록 하나를 둔다. 각 등록은 그 모의 계좌의 키 한 쌍과 끝 네 자리로 구성한다. 국내 키와 미국 키는 별도다. 실제 계좌번호 전체, 키, 시크릿과 접근 토큰은 시세 DB·CSV·브라우저 상태에 포함하지 않는다.

1. 잔고 요청 시 사용자가 다시 입력한 끝 네 자리를 저장한 값과 비교한다. 이 단계에서 다르면 외부 요청을 보내지 않는다.
2. 키움은 `ka00001`로 반환된 번호의 앞 8자리 중 뒤 네 숫자, Alpaca는 `account_number`의 끝 네 영숫자를 확인한다. 불일치하면 후속 보유 종목 조회를 차단한다. 접미사 대조는 등록 실수를 줄이는 검사이며 공급자 인증은 해당 키 한 쌍으로 수행한다.
3. `snapshot`에서 통화와 계좌를 다시 확인하고 허용 필드만 남긴다. 잔고는 공급자별로 최대 300초 동안 표시한다. 등록 변경·삭제, 새 조회 시작, 중지 또는 만료 시 이전 잔고를 합계에서 뺀다.

## 정규장 시세와 비교

[키움 모의투자](https://openapi.kiwoom.com/intro/mockInvestInfo?dummyVal=0)는 NYSE·NASDAQ·AMEX 상장 종목을 대상으로 한다. [Alpaca Paper Only](https://docs.alpaca.markets/us/docs/paper-trading)는 IEX 시세를 제공한다. 두 경로 모두 인증과 조회에 필요한 요청만 허용하고 HTTP 리다이렉트를 따라가지 않는다.

| 구분 | 키움 미국 모의 | Alpaca Paper |
|---|---|---|
| 연결 대상 | `mockapi.kiwoom.com`의 모의 REST와 미국 WebSocket | 계좌·거래일은 `paper-api.alpaca.markets`, 분봉은 `data.alpaca.markets`, 스트림은 `stream.data.alpaca.markets` |
| 잔고 | 달러 예수금·주문 가능액·보유 종목. 주식 평가 합계를 순자산으로 쓰지 않는다. | [계좌](https://docs.alpaca.markets/us/reference/getaccount-1)와 [포지션](https://docs.alpaca.markets/us/reference/getallopenpositions). 신용을 포함할 수 있는 매수력을 현금 주문 가능액으로 표시하지 않는다. |
| 1분봉 | [키움 명세](https://github.com/Kiwoom-Securities/Kiwoom-REST-API)에 따라 거래소 확인 후 `usa06011` 연속 조회 | [거래일](https://docs.alpaca.markets/us/reference/legacycalendar) 확인 후 [IEX 분봉](https://docs.alpaca.markets/us/reference/stockbarsingle-1)을 `1Min`·`raw` 조건으로 연속 조회 |
| 실시간 | FE 체결과 해당 시점의 양쪽 호가 | [IEX WebSocket](https://docs.alpaca.markets/us/docs/real-time-stock-pricing-data)의 체결·호가 채널 |

국내는 `KR`·6자리 종목코드·KRW, 미국은 `US`·대문자 티커·USD로 식별한다. 미국 관심 종목은 중복 없이 1~3개다. 뉴욕 날짜는 `America/New_York`로 결정하고 UTC로 시각을 정렬한다. 정규장 개장은 포함하고 폐장은 제외한다. 2016~2028년 범위에서 주말·공휴일·특별 휴장과 조기 폐장을 적용한다. 범위를 늘릴 때는 [NYSE 일정](https://www.nyse.com/trade/hours-calendars)과 [회귀 시험](../../modules/argos-data/test_sessions.py)을 함께 갱신한다.

**과거 시세**는 이미 마감한 뉴욕 거래일 한 날을 대상으로 한다. 1분봉의 `at`은 UTC 시작 시각이다. 정규장 밖의 봉을 제외하고 가격 범위·거래량·종목·거래일·출처를 검사한다. 같은 분에 같은 내용이 반복되면 한 건으로 줄이고 값이 충돌하면 거부한다. 수집 수를 보통 390분, 단축 시 210분에서 빼서 누락 수를 구한다. 비어 있는 분에 다른 공급자의 값을 채우지 않는다.

**교차 비교**는 양쪽에 실제로 존재하는 동일 종목·거래일·UTC 분의 교집합만 쓴다. 마지막 공통 분에서 `(Alpaca 종가 / 키움 종가 − 1) × 10,000`bp를 구한다. 거래량 차이는 공통 분의 Alpaca 거래량에서 키움 거래량을 뺀 합이다. 공통 분이 없으면 비교 결과를 비운다. 서로 다른 거래소 범위에서 생긴 차이만으로 데이터 오류를 확정하지 않는다.

**실시간 관찰**은 정규장에 최장 60초간 수행한다. 공급자·종목별 최근 체결과 호가를 메모리에 분리하고 늦게 온 과거 값으로 같은 종류의 최신 값을 덮어쓰지 않는다. 마지막 시각과 5초 넘게 떨어진 값을 묶지 않는다. 장외이거나 최신 값이 5초보다 오래되면 지연으로 표시한다. 이 관찰은 전체 틱을 보관하거나 학습 자료로 자동 편입하지 않는다.

## 저장과 재현

미국 보관 파일은 기존 원장 파일명에 `.us.sqlite3`를 붙인다. [저장 모듈](../../app/argos_us_store.py)은 프로필의 연구 자료 범위와 원장 ID로 자료를 구분한다. `profile`에 관심 종목·수동 환율과 비용·기준 시각·마지막 수집일을, `candles`에 공급자·종목·뉴욕 거래일별 정규화된 분봉을 저장한다.

선택한 모든 시세 묶음을 먼저 검증한다. 한 트랜잭션에서 저장 버전·기존 자료·취소 상태를 확인한다. 동일한 조회 결과는 중복 저장하지 않으며 기존 분봉과 다르면 전체 반영을 취소한다. 다시 읽거나 [백업을 확인할 때](../../app/argos_backup.py) 저장한 식별값과 내용을 검증한다. CSV 열은 `market, provider, symbol, currency, day, at, open, high, low, close, volume` 순서다.

## 비용과 평가

**거래 비용**은 같은 가격으로 한 번 매수하고 한 번 매도하는 가정이다. 계산에는 십진수와 사사오입을 사용한다. 기본 예시는 [키움 미국 모의 0.25%](https://einfomax.kiwoom.com/etc/kw/index.html)와 [Alpaca Paper](https://docs.alpaca.markets/us/docs/paper-trading) 0bp다. Alpaca Paper가 모형에 넣지 않는 규제 수수료, 실계좌별 우대, 슬리피지와 환전 비용은 자동 적용하지 않는다.

```text
원금 = 주당 가격 × 수량
편도 기본 비용 = max(주문당 최소 비용, 원금 × 편도 bp / 10000 + 수량 × 주당 비용)
매수 비용 = 센트 반올림(편도 기본 비용)
매도 비용 = 센트 반올림(편도 기본 비용 + 매도 기타 비용 합계)
왕복 비용 = 매수 비용 + 매도 비용
원금 대비 비용(bp) = 왕복 비용 × 10000 / 원금
```

**달러 자산**은 각 공급자의 유효한 순자산을 합한다. 순자산이 없으면 `현금 + Σ(보유 수량 × 현재가)`를 계산해 추산 여부를 남긴다. 계좌별 평가액은 센트 단위로 반올림한다. 미확인 금액은 `null`을 유지하며 어느 계좌도 확인되지 않으면 합계를 만들지 않는다.

**원화 평가**는 수동 원/달러 환율과 0~1,000bp의 환전 비용을 사용한다. 환산액과 비용은 각각 원 단위로 반올림하고 차감 후 금액을 따로 표시한다. 비용 계산은 반올림 전 환산액의 절댓값을 기준으로 한다. 국내·미국 연구용 합계에는 국내 로컬 연습 계좌 평가액과 비용 차감 전 미국 환산액을 더한다. 국내 키움 모의 잔고를 중복 합산하지 않는다. 이 계산은 어느 원장의 현금도 변경하지 않는다.

## 검증 경계

[5.5~5.7 통합 및 두 모의 서버 검증 결과](../verification/PHASE55_57.md)

[데이터 모듈 시험](../../modules/argos-data/SCENARIOS.md), [비용 시험](../../modules/argos-trading/test_us_fees.py), [자산 시험](../../modules/argos-trading/test_us_book.py), [화면 시험](../../modules/argos-interface/tests/us.test.js)은 합성 자료와 대체 응답으로 검증한다. 실제 공급자별 잔고 확인, 과거 분봉 대조와 장중 시세 수신은 각각 다른 확인 항목이다. 어느 항목도 5.8 이후의 미국 모의 주문이나 실전 연결을 허용하지 않는다.
