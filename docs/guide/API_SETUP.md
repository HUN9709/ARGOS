# ARGOS 외부 서비스 등록 안내

미국 주식은 [키움 해외 모의·Alpaca Paper 발급과 등록](US_PAPER.md)을 따른다. 아래 국내 모의 키와는 분리한다.

**4단계 강화학습, 모의 계좌, 전략 재생, 모델 비교는 로그인 없이 실행된다.** Windows 앱의 **설정** 탭에서 키움 모의 전용 키를 등록할 수 있다. 다음 두 절차는 서로 독립적이다. 키, 로그인 비밀번호, 계좌번호, 인증번호와 다운로드한 파일은 채팅과 Git에 올리지 않는다.

**5.4 로컬 대조와 채팅·기억 시험에는 API 키가 필요 없다.** [4.5단계 로컬 시험](../plans/PHASE4_5_PROTOCOL.md)과 5.1의 증권사 어댑터·로컬 모의 서버는 가상 시계와 모의 응답으로 검증한다. 4.5.2 이후에는 채팅과 모델 전환 개발을 [증권사 연동](../plans/PHASE5_PROTOCOL.md)과 병행할 수 있다. 키움 연동에 유료 LLM 등록은 필요 없다.

## 키움증권 모의투자 준비

**5.2에서 사용자가 키움 연결을 선택할 때** 모의투자 전용 키를 준비한다. 5.2는 실제 시세 수집과 재생, 5.3은 주문을 보내지 않는 실시간 관찰이다. 5.4에서 안전 시험을 통과하고 사용자가 별도로 허용한 범위에서만 키움 모의 주문을 시험한다. 인증 전에도 로컬 모의 서버로 개발할 수 있으며 키움 연결 결과는 미검증으로 표시한다. 실전 계좌용 키는 사용하지 않는다.

1. 키움증권 계좌를 준비한다. 국내 모의투자는 [키움 모의투자 안내](https://openapi.kiwoom.com/intro/mockInvestInfo)에서 국내 모의투자 바로가기를 열고 참가 상태와 기간을 확인한다.
2. [키움 REST API 이용안내](https://openapi.kiwoom.com/intro/serviceInfo)를 열고 **API 사용신청**에서 로그인한다. 약관과 이용 조건을 읽고 신청을 완료한다.
3. [키움 API 신청·관리](https://openapi.kiwoom.com/mgmt/VOpenApiRegView)에서 **모의투자 APP KEY 관리**를 선택한다. **계좌 APP KEY 관리**는 실전용이다. 이 PC에서 접속할 공인 IP를 확인해 허용 목록에 등록한다. 인터넷 회선이나 VPN을 바꾸면 허용 IP도 다시 확인한다.
4. **계좌 등록하기**에서 모의 계좌 선택과 본인 인증을 마친다. 비밀번호와 SMS 인증번호는 키움 공식 페이지에만 입력한다.
5. **모의투자 APP KEY 관리**에서 같은 모의 계좌 행의 **App Key**와 **App Secret** 옆에 있는 **복사** 버튼을 확인한다. 다운로드나 임시 파일 작성은 필요 없다.

### 국내주식 모의 계좌가 여러 개일 때

영웅문S#의 **모의투자 → 계좌정보**에서 **상시모의투자**와 **국내주식**이 함께 표시된 카드의 번호를 확인한다. 개인공매도 모의거래 이수에도 국내주식 표시가 있고, 선물옵션에도 상시모의투자 표시가 있다. 대회명과 상품 구분을 모두 확인한다. 투자원금이나 추정예탁자산만으로 주문 가능액을 판단할 수 없다.

해당 번호를 키움의 **모의투자 APP KEY 관리** 목록과 대조한다. 목록에 없으면 **계좌 등록하기**에서 해당 계좌를 선택한다. Windows의 **설정 → 키 붙여넣기**에서 두 값을 함께 교체하고 **운영 현황 → 키움 모의 계좌 잔고 보기 → 키움 잔고 새로고침**으로 확인한다. 키 교체로 [이전 주문 검증](../verification/PHASE54_KIWOOM.md)이 재개되지는 않는다. 계좌가 바뀌면 기존 원장을 보존하고 새 계좌의 검증 범위를 별도로 정해야 한다.

### 어느 키로 시세를 조회하나

두 환경 모두 [국내 주식 분봉](https://openapi.kiwoom.com/m/guide/apiguide/07/ka10080)과 [실시간 주식체결](https://openapi.kiwoom.com/guide/apiGuideContents/14/0B)을 제공한다. 각 환경에서 발급받은 두 값으로 해당 서버의 [접근 토큰](https://openapi.kiwoom.com/m/guide/apiguide?jobTpCode=02)을 받아야 한다.

| 키움의 발급 탭 | 시세 서버 | ARGOS 5.2 |
|---|---|---|
| 모의투자 APP KEY 관리 | `mockapi.kiwoom.com` | 국내 주식 모의 시세 조회와 구독에 사용 |
| 계좌 APP KEY 관리 | `api.kiwoom.com` | 실전용. 이 탭의 값이나 파일을 등록하지 않는다. |

시세를 조회하기 위해 주문을 낼 필요는 없다. 5.2에는 키움 주문이나 실전 서버로 전환하는 기능이 없다.

### Windows 앱에 등록

1. `Argos.exe`의 **설정 → 키 붙여넣기**에서 계좌 별칭과 발급 탭을 확인한다. **시세 수집** 화면에서도 설정으로 이동할 수 있다.
2. Windows 입력 창이 열리면 키움에서 App Key 옆의 **복사**를 누르고 첫 칸에 `Ctrl+V`로 붙여넣는다. App Secret도 따로 복사해 둘째 칸에 붙여넣고 **저장**한다. 두 칸 모두 입력값이 가려진다. 교체할 때 **취소**하면 이전 값이 유지된다. 앱이 클립보드나 그 기록을 지우지 않으므로 남은 복사본은 직접 정리한다.
3. **등록됨**은 현재 Windows 사용자·PC의 [자격 증명 관리자](https://learn.microsoft.com/en-us/windows/win32/api/wincred/ns-wincred-credentialw)에 저장됐다는 뜻이다. 다른 별칭과 임시 계좌는 키를 공유하지 않는다. 키는 브라우저로 전송하지 않는다.
4. **설정 → 키움 5분봉 조회**로 인증과 조회를 시험한다. **시세 수집 → 키움 실시간 구독**으로 구독 응답과 실제 체결 수신을 확인한다. 체결이 없는 시간에는 구독에 성공해도 틱이 없을 수 있다. 앱을 종료한 뒤에는 자동으로 접속하지 않는다.
5. **등록 삭제**는 이 PC의 해당 프로필 저장값만 지운다. 키가 채팅·로그·저장소에 노출됐다면 키움에서 해당 키를 폐기하고 새로 발급한다. 새 값은 채팅에 보내지 않는다.

**입력 창이 보이지 않을 때** 설정 탭에서 **입력 창 다시 보기**를 누른다. 같은 창이 마우스 포인터가 있는 모니터로 돌아오고 입력한 값은 유지된다. `Alt+Tab`으로 **ARGOS · 키움 모의투자 키 등록**을 선택해도 된다. **입력 취소**를 확인하면 아직 저장하지 않은 두 값만 버리고 기존 등록은 유지한다. 두 버튼은 입력을 기다리는 동안에만 나타난다.

기존 모의용 파일이 있을 때만 **파일로 등록**을 사용한다. 같은 모의 계좌의 `*_appkey.txt`와 `*_secretkey.txt` 또는 `*_appsecret.txt`를 차례로 선택한다. 파일명과 키 형식만으로는 실전용인지 판별할 수 없다. 앱은 원본 파일을 이동하거나 지우지 않는다.

### 8030 또는 8031

[키움 공식 코드](https://github.com/Kiwoom-Securities/Kiwoom-REST-API/blob/main/kiwoom/core/errors.py)는 두 오류를 실전·모의 환경 불일치로 분류한다. **모의투자 APP KEY 관리** 탭에서 두 값을 확인하고 **키 붙여넣기**로 교체한다. 실전 서버로 자동 전환하지 않는다. 추가 절차는 [어댑터 안내](https://github.com/HUN9709/argos-data/blob/d41a1119207e0132ccb731e1566a58ce6e70db01/KIWOOM.md)를 참조한다.

## Windows 뉴스 분석용 AI 등록

**연구 → 뉴스 분석 → 분석 모델**에서 OpenAI 또는 Anthropic을 선택하고 **Windows에 키 등록**을 누른다. 별도의 마스킹 창에 해당 공급자 키 하나만 입력한다. 키움 모의 키와 AI 키는 서로 다른 곳에 등록한다. **모의 분석**과 공개 RSS 수집에는 AI 키가 필요 없다. [발급 주소와 호출 한도, Ollama 및 수동 결과 가져오기](NEWSROOM.md)를 먼저 확인한다.

## 명령행 연구용 OpenAI API 준비

아래 환경변수는 [3단계 연구용 명령](../verification/PHASE3_VERIFICATION.md)에서 OpenAI로 공개 사건을 분석할 때 사용한다. Windows 앱의 뉴스 분석은 별도 등록값을 쓴다. 채팅·기억과 15종목 모의 연구는 유료 API를 호출하지 않는다. [연구 인계와 비용 처리](../architecture/MEMORY.md)는 뉴스 분석과 독립적이다.

1. OpenAI 개발자 플랫폼에 로그인해 사용할 프로젝트와 [API 결제 설정](https://platform.openai.com/settings/organization/billing/overview)을 확인한다. [ChatGPT와 API 결제 관리](https://help.openai.com/en/articles/9039756-managing-billing-for-chatgpt-and-the-api-platform)는 분리돼 있다. 유료 호출 전 사용 가능한 잔액·요금과 모델 권한을 확인한다.
2. [API Keys](https://platform.openai.com/api-keys)에서 해당 프로젝트를 선택하고 **Create new secret key**로 전용 키를 만든다. [키 관리 안내](https://help.openai.com/en/articles/4936850-where-do-i-find-my-openai-api-key)를 참고해 안전하게 보관한다.
3. 연구용 명령을 실행할 PowerShell에서 아래처럼 입력한다. 키 문자열을 명령줄에 직접 쓰지 않는다. 아래 예제만 실행하면 외부 호출은 없다.

```powershell
$secret = Read-Host 'OpenAI API key' -AsSecureString
try {
    $env:OPENAI_API_KEY = [System.Net.NetworkCredential]::new('', $secret).Password
    # 필요한 경우 여기에 3단계 문서의 capture 명령을 넣는다.
} finally {
    $env:OPENAI_API_KEY = $null
    $secret.Dispose()
}
```

환경변수는 실행 중인 셸과 자식 프로세스에서 평문으로 읽을 수 있다. 필요한 명령만 실행하고 셸을 닫는다. [OpenAI 공식 시작 안내](https://developers.openai.com/api/docs/quickstart)도 환경변수 사용법을 설명한다. ARGOS에서 외부 전송은 `argos_research.py capture`에 `--send`를 명시할 때만 수행한다. 공개 가능한 입력인지 확인 후 사용한다. 키가 노출됐다면 해당 서비스에서 폐기하고 새로 발급한다.
