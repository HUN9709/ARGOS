# ARGOS 외부 서비스 등록 안내

**4단계 강화학습, 모의 계좌, 전략 재생, 모델 비교는 로그인 없이 실행된다.** Windows 앱에 외부 API 키를 입력하는 곳은 없다. 다음 두 절차는 서로 독립적이다. 키, 로그인 비밀번호, 계좌번호, 인증번호와 다운로드한 파일은 채팅과 Git에 올리지 않는다.

## 키움증권 모의투자 준비

5단계에서 키움 서버에 실제로 연결할 때 **모의투자 전용** 키가 필요하다. 키 등록 화면과 로컬 보관 기능은 아직 개발 전이다. 지금 발급을 서두를 필요는 없다.

1. 키움증권 계좌를 준비한다. 국내 모의투자는 [키움 모의투자 안내](https://openapi.kiwoom.com/intro/mockInvestInfo)에서 국내 모의투자 바로가기를 열고 참가 상태와 기간을 확인한다.
2. [키움 REST API 이용안내](https://openapi.kiwoom.com/intro/serviceInfo)를 열고 **API 사용신청**에서 로그인한다. 약관과 이용 조건을 읽고 신청을 완료한다.
3. **모의투자 App Key 관리**를 선택한다. 실전용과 모의용 키는 따로 발급된다. 이 PC에서 접속할 공인 IP를 확인해 허용 목록에 등록한다. 인터넷 회선이나 VPN을 바꾸면 허용 IP도 다시 확인한다.
4. **계좌 등록하기**에서 모의 계좌 선택과 본인 인증을 마친다. 비밀번호와 SMS 인증번호는 키움 공식 페이지에만 입력한다.
5. 신청 현황에서 **App Key**와 **App Secret**을 각각 내려받는다. 키움 안내에 따르면 각 파일은 한 번만 다운로드할 수 있다. 공유·동기화 폴더를 피하고 본인만 읽을 수 있는 안전한 곳에 보관한다. 파일명에 계좌번호가 들어갈 수 있다.

실제 연결 시험을 시작할 때는 모의 환경, 사용 가능한 시장, 키 등록 위치와 시험할 주문 범위를 따로 확인한다. 현재 ARGOS는 이 파일을 자동으로 찾거나 증권사에 요청을 보내지 않는다.

## OpenAI API 준비

[3단계 연구용 명령](PHASE3_VERIFICATION.md)에서 실제 공개 사건을 분석할 때만 필요하다. 키움 연동과는 별개다.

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
