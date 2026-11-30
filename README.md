# 12월의 배경화면 — 데일리 메일 발송기

매일 아침 7시쯤(KST), `images/12-01/` 같은 날짜 폴더 안의 이미지(여러 장 가능)를 구독자 전원에게 메일로 보냅니다.
GitHub Actions에서 돌아가므로 서버나 켜둔 PC가 필요 없습니다.

```
images/12-01/ ... 12-31/          ← 날짜별 폴더. 안에 이미지 여러 장 (jpg/png/webp)
captions.csv                     ← (선택) 날짜별 제목·한마디
sent_log/2026-12-01.csv          ← 발송 기록 (시각, 받는 사람, 성공/실패, 테스트 여부)
templates/email.html             ← 메일 본문 디자인 (HTML)
templates/subject.txt            ← 메일 제목
templates/email.txt              ← 텍스트 전용 메일 앱용 본문
send_daily.py                    ← 발송 스크립트
.github/workflows/daily.yml      ← 매일 06:40 KST 자동 실행
```

메일 구성: 본문에 미리보기(가벼운 버전), **첨부파일로 원본 화질**. 구독자는 첨부를 눌러 저장하면 됩니다.

---

## 오늘 밤 체크리스트 (약 30분)

### 1. 이미지 넣기 (5분)
`images/12-01/` ~ `images/12-31/` 폴더가 미리 만들어져 있습니다. 각 폴더에 그날 보낼 이미지를 넣으세요.
- 한 장이든 여러 장이든 OK. 메일에는 **파일명 순서**대로 들어갑니다 → 순서가 중요하면 `01.jpg`, `02.jpg`처럼 이름 붙이기
- 메일 1통은 **24MB 이하**여야 합니다 (Gmail 한도 25MB). 이미지가 본문+첨부로 두 번 들어가고 인코딩으로 약 37% 늘어서, 원본 합계의 약 2.7배가 됩니다.
  넘으면 본문 이미지를 자동으로 축소하고, 그래도 넘으면 그날 발송이 멈춥니다. `--check`로 날짜별 메일 크기를 미리 확인하세요

넣은 뒤 점검:
```bash
pip install -r requirements.txt
python send_daily.py --check
```
날짜별 장수·원본 용량·예상 메일 크기와 함께 빈 폴더, 한도 초과, 가로 이미지, 저해상도를 알려줍니다.
아이폰 HEIC 사진은 jpg로 변환해서 넣으세요.

### 2. Gmail 앱 비밀번호 (5분)
1. 보낼 Gmail 계정에 2단계 인증 켜기
2. https://myaccount.google.com/apppasswords 에서 앱 비밀번호 생성 (16자리)

### 3. 구독 신청 받기 — Tally (10분)
https://tally.so 에서 구독 폼을 만듭니다. 스크립트가 **Tally API로 응답을 직접 읽으므로** 구글 시트 연결은 필요 없습니다.

- 질문: *Email* 블록 하나, 필수
- 체크박스: 개인정보 수집·이용 동의 (필수) — 수집 항목: 이메일 / 목적: 배경화면 발송 / 보유기간: 서비스 종료 후 파기
- 폼 ID: 공유 링크 `https://tally.so/r/w7Xb9Q`의 마지막 부분 (`w7Xb9Q`)
- API 키: Tally 설정 > *API keys* > Create API key (한 번만 보이니 바로 복사)

> 완료된 응답만 읽고, Email 질문의 답을 구독자로 씁니다. 같은 주소가 여러 번 신청해도 한 번만 보냅니다.

**구독 취소 처리**: 메일 하단에 "그만 받고 싶다면 답장해 주세요"가 들어가고, 메일 앱의 *구독 취소* 버튼도 보낸 주소로 메일이 오게 되어 있습니다.
요청이 오면 **Tally 응답 목록에서 그 사람의 응답을 삭제**하세요. 다음 발송부터 빠집니다.

<details><summary>Tally 대신 구글 시트 / CSV (선택)</summary>

- 구글 시트: `SHEET_ID`, `GOOGLE_SERVICE_ACCOUNT_JSON` 등록 (서비스 계정에 시트 공유). `TALLY_API_KEY`가 있으면 Tally가 우선입니다.
- CSV: `subscribers.csv`(첫 줄 `이메일 주소`)에 직접 적어서 커밋. 반드시 **비공개 저장소**에서만.
</details>

### 4. GitHub 저장소 (10분)
1. **Private** 저장소 생성 후 이 폴더 전체 push (default 브랜치에 있어야 스케줄이 돕니다)
2. Settings > Secrets and variables > Actions

| 종류 | 이름 | 값 |
|---|---|---|
| Secret | `SMTP_USER` | 보내는 Gmail 주소 |
| Secret | `SMTP_PASSWORD` | 앱 비밀번호 16자리 (공백 없이) |
| Secret | `FROM_EMAIL` | 보내는 Gmail 주소 |
| Secret | `TALLY_API_KEY` | Tally API 키 |
| Variable | `TALLY_SUBSCRIBE_FORM_ID` | 구독 폼 ID |
| Variable | `SERVICE_NAME` | (선택) 서비스 이름. 기본 `12월의 배경화면` |
| Variable | `FROM_NAME` | (선택) 보낸사람 표시 이름 |


3. Settings > Actions > General > Workflow permissions → **Read and write** (발송 기록 커밋용)

### 5. 테스트 발송 (5분)
Actions 탭 > daily-wallpaper > **Run workflow**
- `test_to`: 내 이메일, `date`: `2026-12-01` → 나에게만 발송 (로그 기록 안 함)
- 휴대폰에서 열어서 첨부 저장 → 배경화면 설정까지 직접 해보기

로컬에서 미리보기만 보려면: `python send_daily.py --preview --date 2026-12-01` → `preview/12-01.html`을 브라우저로 열기

이제 매일 06:40 KST에 자동 실행됩니다. GitHub 스케줄은 5~20분 늦어질 수 있어서 7시 전에 시작하도록 잡았습니다.

---

## 메일 내용 바꾸기

| 바꾸고 싶은 것 | 고칠 파일 |
|---|---|
| 날짜별 제목·한마디 | `captions.csv` (`date,title,message`, date는 `12-01` 형식) |
| 메일 제목 형식 | `templates/subject.txt` |
| 본문 디자인·문구 | `templates/email.html` |

`email.html` 맨 위 주석에 쓸 수 있는 값(`{{title}}`, `{{day}}`, `{{message}}` …)과 조건/반복 문법이 정리돼 있습니다.
주석은 메일에 포함되지 않습니다. 메일 앱 호환을 위해 CSS는 `style=""` 인라인으로 쓰세요.

고친 뒤 브라우저로 미리보기:
```bash
python send_daily.py --preview --date 2026-12-01   # → preview/12-01.html
```
실제 메일 앱에서 어떻게 보이는지는 Actions에서 `test_to`로 나에게 보내서 확인하세요 (특히 Gmail 앱, 네이버 메일).

## 운영 중 참고

- **발송 기록**: `sent_log/YYYY-MM-DD.csv`. 실행할 때마다 한 줄씩 추가되고 Actions가 자동 커밋합니다.
  `mode`가 `test`면 test_to 테스트 발송, `send`면 구독자 발송. 기록만 할 뿐 중복 발송을 막지는 않습니다.

- **이미지 교체**: `images/12-15/` 폴더 내용을 바꿔서 push하면 그날 발송에 반영
- **발송 실패 시**: Actions에서 *Run workflow*로 `date`를 넣어 다시 실행. 이미 받은 사람에게도 **다시 발송**되니 주의
- **놓친 날 수동 발송**: Run workflow에서 `test_to`는 비우고 `date`만 입력 (전체 구독자에게 발송됨)
- **12월 이후**: 스크립트가 기간 밖이면 자동으로 아무것도 안 보냄. 기간은 `START_DATE`/`END_DATE` 환경변수로 변경 가능

## 구독자가 많아지면

개인 Gmail은 하루 발송 약 **500건**이 한도이고, 대량 발송은 스팸 분류 위험이 커집니다.
구독자가 300~400명을 넘을 것 같으면 SMTP 서비스로 바꾸세요. 코드 수정 없이 Variables만 바꾸면 됩니다.

| 서비스 | SMTP_HOST | SMTP_PORT |
|---|---|---|
| Resend | `smtp.resend.com` | `465` |
| AWS SES (서울) | `email-smtp.ap-northeast-2.amazonaws.com` | `465` |
| Brevo | `smtp-relay.brevo.com` | `587` |

이 경우 본인 도메인 인증(SPF/DKIM)이 필요합니다.

## 카카오톡으로 확장하려면

친구톡은 2025년 말 종료되었고, 이미지 발송은 **브랜드 메시지**로 해야 합니다.
카카오톡 채널 개설 → 비즈니스 채널 인증 → 발송 대행사(솔라피 등) 연동 → 채널 친구 + 마케팅 수신 동의자에게 발송 순서이며,
준비에 며칠 걸리므로 1월 이후 시즌에 검토하는 걸 권장합니다.

## 법적 메모 (변호사 아님)

무료로 배경화면만 보내는 건 일반적으로 광고성 정보로 보기 어렵지만, 상품 홍보·판매 링크가 들어가면
정보통신망법상 광고성 정보가 되어 제목 앞 `(광고)` 표기, 사전 수신 동의, 수신거부 방법 안내 등이 필요합니다.
