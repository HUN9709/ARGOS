# ARGOS 3단계 검증 결과

2026-12-17 · **LLM 종목 선정과 모델 교체의 로컬 통합 검증 완료**. Windows 배포본의 모델 비교 탭은 합성 응답을 사용한다. 외부 모델 호출, 실제 시장 피드의 접속과 공급자 인증은 시험하지 않았다.

검증한 `Argos.exe`의 SHA-256은 `1E3FD4151F5A790E8B5B1E7B3CEAE9CCCDE6F47696ACD6D482A80261B4139F15`이다. [화면 예시](../images/compare-preview.png)에서 입력 근거·조율·비용을 확인할 수 있다.

## 무엇을 검증했나

| 범위 | 구현과 결과 |
|---|---|
| 출처와 사건 | [수집기](https://github.com/HUN9709/argos-data/blob/d41a1119207e0132ccb731e1566a58ce6e70db01/sources.py)가 공개 자료를 종목·출처·발생·수집·이용 가능 시각으로 구분한다. 같은 사건의 공시·뉴스·SNS 세 건을 하나로 묶고 원문 근거를 보존했다. 10:01에 이용할 수 있게 된 자료는 10:00 판단에서 제외했다. |
| 공급자 교체 | [어댑터](https://github.com/HUN9709/argos-ai/blob/46237f8af9d9dfbb1f5aea2b9a2107b65ef854a3/providers.py)가 두 종류의 응답에서 본문을 추출한다. [선정 모듈](https://github.com/HUN9709/argos-investment/blob/9fac5d0423f5e377da7acc1caa198230c89a50d4/selection.py)이 후보 자격과 방향 점수를 별도로 검증한다. 모델 ID와 프롬프트 해시, 보정 ID, 예측 구간 300초, 신호 300초, 후보 자격 600초를 버전에 고정했다. |
| 순차 판단 | 후보를 선정한 뒤 확정 5분봉과 보유량으로 매매를 제안한다. 보유 감축은 별도 검사를 거치고, 후보 제외만으로 청산하지 않는다. |
| 비교 모델 격리 | 같은 사건을 두 응답 형식으로 평가했다. Claude 형식을 주 모델로 둘 때 SK하이닉스가 비교 모델의 관심 목록에만 있어도 구독은 유지했고 매수는 0건이었다. |
| 가중 조율 | 동일 종목·기준 시각·예측 구간·보정 기준만 합산했다. 매매 제안이 유지라면 선정 100%에서도 주문을 만들지 않는다. 원래의 현금·비용·10주 한도를 유지한다. |
| 장애 | 시간 초과·형식 오류·후보 만료 때 해당 진입을 보류했다. 방향 신호의 보정 기준이 다르면 가중 심사를 보류했다. 비교 응답은 다른 공급자에 재시도하거나 실패한 주 모델을 대신하는 데 사용하지 않았다. |
| 버전·복구 | 미리 보기로 적용본이 변경되지 않았다. GPT 형식 1판에서 Claude 형식 2판으로 바꿔 재시작하고, 직전 조합을 3판으로 복원했다. 오래된 요청과 손상된 이전 기록은 거부됐다. |

## 10시 삼성전자 판단

기본 순차에서는 선정 방향과 무관하게 후보 자격을 확인한다. 매매 모델은 가격과 거래량이 동반 상승하면 목표 비중 10%를 제안한다. 가중 실험의 매매 방향 +0.60, 선정 방향 −0.80, 심사 기준 +0.20은 시험을 위해 고정한 수치다. 통계적으로 보정한 확률이 아니다.

| 선정 비중 | 매매 비중 | 합산 점수 | 결과 |
|---:|---:|---:|---|
| 30% | 70% | +0.18 | 신규 진입 보류, 0주 |
| 20% | 80% | +0.32 | 한도 검사 후 10:00:01에 90,100원으로 10주 체결 |

## 자동 시험과 배포본 시험

| 자동 시험 | 통과 |
|---|---:|
| 인터페이스 | 26 |
| 운영 제어 | 13 |
| 투자 | 35 |
| 데이터 | 37 |
| 매매 | 52 |
| AI | 18 |
| 상위 통합 | 52 |
| **합계** | **233** |

[3단계 통합 시험](../../tests/test_phase3.py)은 공급자 2개, 심사 방식 2개, 입력 시나리오 5개, 비중 4개의 80개 조합과 400개 판단 시점을 검사한다. 이 조합 수는 위 시험 수에 따로 더하지 않았다. JSON 공시와 RSS 기사, Atom 게시물을 읽고 늦은 자료를 제외한 뒤 가짜 모델 응답을 과거 시장 재생에 연결하는 시험도 통과했다.

- **[모델 비교 화면](../../tools/verify_phase3_ui.py)**. Edge의 1,380px 화면에서 근거, 두 점수, 주문 결과, 오류 4종, 교체와 복원, 내보낸 JSON을 확인했다. 1,024·768·375px에서도 가로 넘침이 없었다. 사용 중인 모의 계좌를 재생과 분리한 임시 환경에서 시험했으며 기존 미체결과 예약금이 유지됐다.
- **[계좌](../../tools/verify_phase1_ui.py)와 [전략 재생](../../tools/verify_phase2_ui.py)**. 2단계 실행 파일로 만든 임시 계좌를 새 실행 파일에서 열고 다시 시작했다. 현금 9,620,000원, 보유 2주·1주, 체결 2건, 거래 꺼짐이 유지됐고 2단계 누락 시나리오의 재생 결과가 동일했다. 부분 체결·취소·정산·복구도 통과했다.
- **[Windows 트레이](../../tools/verify_windows.py)**. 매수·매도 각각 122초 동안 브라우저 요청이 없는 상태에서 SQLite에 1건씩 반영됐다. 트레이 중지·종료, 대기 취소, 실전 주문 거부를 확인했다. 별도 헤드리스 프로세스는 120.4초 후 종료됐다.

## 기록과 재검증

상위 폴더에서 실행한다. `verify.py`에는 Python과 Node.js가 필요하며 Edge 화면 시험에는 Python용 Playwright 1.56.0을 사용했다.

```powershell
python -B verify.py
Get-FileHash .\Argos.exe -Algorithm SHA256
python -B tools/verify_phase3_ui.py --exe .\Argos.exe
python -B tools/verify_phase2_ui.py --exe .\Argos.exe
python -B tools/verify_phase1_ui.py --exe .\Argos.exe
python -B tools/verify_windows.py .\Argos.exe
```

**모델 비교 → 기록 저장**으로 받은 파일을 `comparison.json`으로 둔 경우 다음 명령으로 입력부터 결과까지 다시 계산해 비교한다. 파일의 출처나 작성자를 인증하는 절차는 포함하지 않는다.

```powershell
python -B argos_research.py verify .\comparison.json
```

디스크 계좌에서는 원장 경로 뒤에 `.models.sqlite3`를 붙인 별도 파일에 적용본과 검증 결과를 보관한다. 화면에는 최근 20개 버전이 표시된다. 미리 보기 결과는 직접 내보낼 수 있다. 메모리 계좌의 이력은 프로세스 종료 시 사라진다.

## 별도 연구 명령

[자료 가져오기](https://github.com/HUN9709/argos-data/blob/d41a1119207e0132ccb731e1566a58ce6e70db01/README.md)에 따라 출처·종목이 분명한 JSON, JSONL, RSS, Atom 자료를 표준 JSON 배열로 가져온다. 명시적으로 지정한 공개 HTTPS 피드를 한 번 가져오는 기능도 있다. 상시 크롤러나 전 종목 자동 매핑은 포함하지 않는다.

[연구용 명령](../../argos_research.py)의 `capture`만 외부 모델 요청을 보낸다. 아래 예시는 **비용이 발생할 수 있는 명시적 전송**이다. 공개 가능한 자료인지 확인 후 선택한 공급자의 키를 프로세스 환경변수 `OPENAI_API_KEY` 또는 `ANTHROPIC_API_KEY`로 설정한다. 키를 JSON이나 저장소에 넣지 않는다. 입력 배열에서 선택한 사건의 종목코드, 자료 유형, 공개 제목, 발생 시각이 프롬프트와 함께 전송된다. 계좌 데이터는 전송하지 않는다.

```powershell
python -B argos_research.py capture --records .\records.json --event-id EVENT_ID --provider openai --output .\answer.json --send
```

`EVENT_ID`는 입력의 실제 사건 식별자로 바꾼다. `--provider anthropic`은 별도 호출이다. 각 명령은 단일 공급자에 한 번만 전송한다. [OpenAI Responses](https://developers.openai.com/api/reference/resources/responses/methods/create)와 [Anthropic Messages](https://platform.claude.com/docs/en/api/messages/create) 규격을 참고했다. 등록된 모델 ID는 [어댑터](https://github.com/HUN9709/argos-ai/blob/46237f8af9d9dfbb1f5aea2b9a2107b65ef854a3/providers.py)에 있다. 실서비스 키 유효성, 계정별 모델 접근, 과금과 실제 응답 호환성은 검증하지 않았다.

다음 재생 명령은 네트워크 없이 실행한다. [2단계 시장 자료](PHASE2_VERIFICATION.md)의 `dataset` 객체와 저장된 응답을 사용하며 기록된 수신 시각을 기준으로 판단한다. 과거 사건을 오늘 외부에서 분석해 과거 시점 결과로 사용하는 방식은 허용하지 않는다.

> **이전 형식의 한계** 3단계 캡처는 초 미만을 버려 마감 직후 같은 초에 받은 응답이 정각 판단에 포함될 수 있었다. [4.5.1 검증](PHASE451_VERIFICATION.md)에서 새 캡처에 마이크로초까지 보존하고, 구버전의 수신 순서를 확인할 수 없는 구간은 엄격 평가에서 제외했다.

```powershell
python -B argos_research.py replay --market .\dataset.json --responses .\answer.json --provider openai --output .\recorded.json
python -B argos_research.py verify .\recorded.json
```

## 남은 검증

현재 실험은 입력 처리와 주문 통제의 정확성을 검증한다. 실시간 공개 피드, 실제 모델의 수익성·지연·비용·보정, 키움 모의·실전 API 연결은 별도 검증 대상이다. 합성 응답의 손익 차이로 공급자 우위를 판단할 수 없다.
