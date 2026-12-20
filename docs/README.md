# ARGOS 문서 안내

[처음 화면으로](../README.md)　·　[장 전 점검 순서](plans/PREMARKET.md)　·　[전체 개발 계획](plans/DEVELOPMENT_PLAN.md)

## 무엇을 확인할까요?

| 할 일 | 안내 |
|---|---|
| 설치하고 실행하기 | [Windows 앱과 소스 실행](guide/USAGE.md) · [트레이와 운영 제어](guide/OPS.md) · [백업·복구](guide/BACKUP.md) |
| 증권사 연결 준비하기 | [모의 키 설정](guide/API_SETUP.md) · [주문 연동](guide/BROKER.md) · [5단계 검증 절차](plans/PHASE5_PROTOCOL.md) |
| 종목과 전략 비교하기 | [뉴스 분석](guide/NEWSROOM.md) · [학습 실험실](guide/RL_STUDIO.md) · [4.6 합성 검증 결과](verification/PHASE46_OFFLINE.md) · [순차 검증 결과](verification/PHASE46_FORWARD.md) · [과거 시세 사용법](guide/HISTORY.md) · [G 검증 결과](verification/PHASE46_HISTORY.md) |
| 앱 구조 살펴보기 | [전체 구조](architecture/ARCHITECTURE.md) · [대화형 구조도](architecture/argos-architecture.html) · [모듈 계약](architecture/MODULES.md) |
| 설계 결정 추적하기 | [설계 검토](architecture/ARCHITECTURE_REVIEW.md) · [해결 방안](architecture/RESOLUTION.md) · [공유 기억](architecture/MEMORY.md) · [학습 데이터](architecture/TRAINING_DATA.md) |
| 실험 기준 확인하기 | [4단계](plans/PHASE4_PROTOCOL.md) · [4.5단계](plans/PHASE4_5_PROTOCOL.md) · [4.6단계](plans/PHASE46_PROTOCOL.md) · [선행연구와 근거](research/RESEARCH_EVIDENCE.md) |

대화형 구조도는 저장소를 내려받은 뒤 브라우저에서 여세요. GitHub에서는 [문서 내 구조도](architecture/ARCHITECTURE.md#46-전략-검증-구조)로 흐름을 볼 수 있습니다.

## 검증 기록

| 구간 | 결과 문서 |
|---|---|
| 초기 앱 | [1단계](verification/PHASE1_VERIFICATION.md) · [2단계](verification/PHASE2_VERIFICATION.md) · [3단계](verification/PHASE3_VERIFICATION.md) |
| 전략과 계좌 | [4단계](verification/PHASE4_VERIFICATION.md) · [4.5.1](verification/PHASE451_VERIFICATION.md) · [4.5.2](verification/PHASE452_VERIFICATION.md) · [4.6 합성 실험](verification/PHASE46_OFFLINE.md) |
| 모의 시세 | [5.1](verification/PHASE51_VERIFICATION.md) · [5.2](verification/PHASE52_VERIFICATION.md) · [5.2.1~2](verification/PHASE522_VERIFICATION.md) |
| 5.4 로컬 개발 | [기본 통합](verification/PHASE54_LOCAL_VERIFICATION.md) · [A~D](verification/PHASE54_ABCD.md) · [E~G](verification/PHASE54_EFG.md) |

각 검증 기록은 당시 빌드를 기준으로 합니다. 현재 단계와 남은 조건은 [개발 계획](plans/DEVELOPMENT_PLAN.md)을 확인하세요.
