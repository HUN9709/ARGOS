# ARGOS Lab 0.13 환경 관리 검증

[설치와 복구](../../argos-lab/ENVIRONMENTS.md) · [알고리즘 개발](../../argos-lab/RL_ALGORITHM_GUIDE.md) · [단계별 계획](../plans/ARGOS_LAB_PLAN.md)

## 설치 조합

- 상위 ARGOS, 모듈 6개, Lab 총 8개 저장소에 기준 Python 3.13.9와 지원 범위를 선언했다. ARGOS와 argos-ai는 Python 3.13, Lab은 3.12~3.13, 나머지 모듈은 3.11~3.13을 선언한다. Windows x64에서 소스 환경은 3.13.9, Lab 설치본은 3.12.16으로 시험했다.
- 새 환경 16개에서 설치, pip check와 실행을 확인했다. 기본 8개, 개발 3개, 빌드 2개, CPU 학습 3개다. 기존 경로와 미지원 프로필 거절도 확인했다. safetensors.torch가 실제로 가져오는 packaging을 보완했다.
- 독립 Windows 설치본의 prepare.py에 로컬 휠을 지정해 Python 3.13.9와 PyTorch 2.11.0+cpu를 설치했다. 시스템 PATH와 사용자 홈 변수가 없는 조건에서 작업 공간을 지정하고 device와 PPO 프로젝트 검사를 통과했다.

## 회귀 시험

| 범위 | 통과 건수 | 확인한 내용 |
|---|---:|---|
| 모듈 6개 | 831 | 화면 167, 컨트롤러 30, 투자 99, 데이터 243, 매매 176, AI 116 |
| ARGOS 통합 | 722 | 상위 환경과 모듈 선언 정합성, 기존 운용 기능 |
| Lab 단위 | 251 | 코드 지문, 설치 승인, 환경별 버전, 실패·변조와 복구 |
| Lab 학습 | 25 | PPO, 순환 PPO, 단계별 학습, 체크포인트 재개와 동결 추론 |
| Lab 연동 | 28 | 시세 호스트 대역, 원본 접근 범위, ARGOS 무주문 판단 대조 |
| Lab Edge | 8 | 환경 검토·승인·재설치, 데이터셋, 비교와 재연결 |
| Windows 설치본 | 8 | 시스템 Python 없는 실행, 휠 설치, 이전 이력, 학습·재생 |
| Windows 트레이 | 6 | 기본 시작, 중복 실행, 메뉴와 종료, 재열기 |

상위에서 `python -B verify.py --with-rl`을 실행한다. Lab에서는 `python -B -m unittest discover -s tests`의 검색 폴더를 tests, integration, tensor_tests, ui_tests로 바꿔 각각 실행한다. tensor_tests에는 학습기를, ui_tests에는 Playwright와 Edge를 사용한다. Windows 검증에는 LAB_INSTALL, LAB_PREVIOUS, ARGOS_LAB_PYTHON을 지정하고 windows 아래 test_portable.py 및 test_tray*.py를 실행한다. 학습 작업은 시스템 임시 폴더 기준으로 잠금을 사용하므로 별도 시험을 병렬로 돌릴 때는 시험별로 TEMP와 TMP를 분리한다.

## 격리와 재현 확인

1. 두 Q 프로젝트에서 동일한 패키지의 서로 다른 버전을 가져왔다. 실제 packaging 26.2와 26.4를 오프라인에서 각각 설치하고 각 작업자의 경로와 버전을 검사했다. 두 실행은 각각 16개 판단을 재생했다.
2. PyPI에서 packaging 24.2를 승인 설치한 PPO를 확인했다. 로컬 휠로 packaging 26.2와 공통 NumPy 2.3.5를 쓰는 PPO도 CPU와 RTX 4070 Ti에서 학습하고 각각 16개 판단을 재생했다. CUDA 검증은 기존 PyTorch 2.11.0+cu128 환경을 사용했다.
3. 하위 휠 누락, 승인 만료·재사용, 공급원 변경, 설치 파일 변조를 시험했다. 변경된 환경은 실행을 거절하고 재승인·재설치 후 이전 판단과 대조했다. 서로 다른 프로젝트는 각자 설치 기록을 검증하고 실험의 공통 조건이 같을 때만 비교했다.
4. 브라우저 탭 종료 중 끊긴 연결에 응답을 재전송하는 문제를 수정했다. 최종 화면 시험에서 해당 오류가 재발하지 않았다.

시세·주문 대역과 합성 데이터만 사용했다. 외부 증권사 조회·주문, CUDA 신규 설치, 모든 Python 부버전의 조합 시험, 전략 수익성 평가는 수행하지 않았다. Python과 공통 Torch 런타임까지 모든 알고리즘에 복제하지 않는다. 사용자 코드와 패키지의 출처를 검토해야 한다.
