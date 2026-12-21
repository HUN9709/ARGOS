# 5.7.5~5.7.7 · 운용 레시피 통합 시험

2026-12-21 Windows 격리 프로필에서 로컬 검증을 마쳤다. [사용법](../guide/INSTANCES.md) · [구현 경계](../architecture/INSTANCE_RECIPES.md) · [개발 계획](../plans/DEVELOPMENT_PLAN.md)

## 결과

| 구분 | 결과 | 범위 |
|---|---:|---|
| 모듈 단독 | 717/717 | 인터페이스 141, 운영 제어 30, 투자 69, 데이터 225, 매매 176, AI 76 |
| 앱 자동 시험 | 645/645 | HTTP, SQLite, 작업자, 백업·복구 및 기존 회귀 포함 |
| Windows 실행 파일 | 13/13 시나리오 묶음 | 운용 레시피 5, 대시보드·뉴스·연구실 4, 미국 모의 화면 2, 시장 환경 2 |
| 실제 외부 서비스 | 미실행 | Ollama 응답과 미국 모의 잔고는 시험 대역을 썼다. 브로커 인증·실시간 수신·주문, 과금 API 호출은 없었다. |

자동 시험 1,362건에 실행 파일 시험을 중복해 합산하지 않았다. 5.7.4까지의 외부 연결 실적은 이번 시험의 근거에 포함하지 않았다.

- **5.7.5** 미국 양자컴퓨터 예시 4개 중 3개 배정, 1개 대기. 두 테마의 IONQ가 하나의 SOI로 합쳐졌다. 제외와 직접 등록, 초안 중복 저장, 이전 버전 재적용, 요청 중 설정 변경을 대조했다. 후보 보완은 로컬 모델 통신 대역, 앱의 비동기 응답, 화면의 202 대기와 200 초안 표시를 각각 시험했다.
- **5.7.6** 같은 레시피로 공급자별 저장 자료와 두 모의 계좌의 확인본을 분리했다. 계좌 연결 변경·만료 때 해당 실행만 멈췄다. 분봉이 없는 경우 수익률을 비웠다. 계좌 원본과 인증값을 저장하지 않고 독립 원금과 비용을 유지했다. 예전 CSV를 나중에 반입해도 더 최근 거래일을 사용했다. DB 손상·백업 대조·복구·다른 프로필·재시작을 시험했다.
- **5.7.7** [연구실 통합 시험](../../tests/test_instances_studio.py)에서 합성 1분봉 90행과 실제 학습 작업자를 사용했다. 검증 후 3개 시드와 두 역할의 Q 6개가 표시됐다. 종목당 5분 Q는 7회, 1분 개별 규칙은 44회 판단했다. 재검증 중 Q를 차단하고 완료 후 같은 입력의 결과를 재현했다. 연구 성과로 모델 승격을 결정하지 않았다.
- **실행 파일** 새 메뉴를 포함한 15개 화면과 320·375·768·1024·1380px 배치를 확인했다. 수집기 입력을 불러와도 자동으로 계좌 조회나 구독을 시작하지 않았다.

## 재현 명령

프로젝트 최상위에서 기존 Python 빌드 환경과 Node.js, Edge를 사용한다.

```powershell
python -B verify.py
python -B build_windows.py --output build/phase577
python -B tools/verify_instances_ui.py --exe build/phase577/Argos.exe
python -B tools/verify_efg_ui.py --exe build/phase577/Argos.exe
python -B tools/verify_us_ui.py --exe build/phase577/Argos.exe
python -B tools/verify_context_ui.py --exe build/phase577/Argos.exe
```

검증한 파일과 최상위 `Argos.exe`의 SHA-256은 `991e8cf3b112da8bbf2a84ac22ca8fb36e26a0c6ee95c3f115c9e362cc4a4412`로 일치했다. 직전 실행 파일은 `build/previous/Argos-pre577-c2e809f1.exe`에 보관했다. 트레이에서 기존 앱을 종료하고 다시 실행한다. 별도 데이터 변환은 필요 없다.
