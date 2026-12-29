# 디스코드 주식 게임 봇

디스코드 서버에서 가상 주식 게임을 하는 봇이에요. 주가는 일정 시간마다 변동하고, 호재·악재 소식이 나와요.
데이터는 Supabase에 저장돼서 재시작·업데이트해도 유지돼요. 추천 웹사이트(`/dash`)도 들어 있어요.

## 주요 기능

- **주식 게임**: `/주식목록` `/주식소식` `/주식그래프` `/주가` `/매수` `/매도` `/내주식` `/주식순위` `/주식지원금` `/송금`
- **주가 알고리즘**: 추세·모멘텀, 종목 성향, 업종 연동, 호재·악재 이벤트
- **관리자**: `/종목추가` `/종목삭제` `/업종설정` `/돈주기` `/돈빼기` `/돈설정` `/주식초기화` `/백업`
- **기타**: 역할 패널, 룰렛, 운세, 주사위, 번역, 삭제 메시지 로그, 경고 알림
- **픽시 자전거**: `/자전거`(커스텀 창) `/프레임매입` `/휠매입` `/핸들바매입` `/프레임판매` `/휠판매` `/핸들바판매` `/대차` `/속도계산` (주식 게임과 같은 돈을 써요. 시세는 개발자 패널에서 수정)
- **추천 웹사이트** (`https://<내 주소>/dash/`): 디스코드 로그인, 내 자산, 매수/매도 타이밍 추천, 추천 거래(여러 건 동시), 업종별 소식

## 구성

| 파일 | 설명 |
| --- | --- |
| `bot.py` | 봇 본체, 주가 알고리즘, Flask keep-alive |
| `db.py`, `schema.sql` | Supabase 저장 계층과 테이블 |
| `migrate_to_supabase.py` | 예전 JSON 데이터를 Supabase로 옮기는 스크립트 |
| `webapp.py`, `advisor.py`, `web/` | 추천 웹사이트와 점수 계산 |
| `bike.py`, `bike_discord.py` | 픽시 부품·그림 합성·속도 계산, 디스코드 화면. 부품 사진은 실행 중에 쇼핑몰에서 받아와요(저장소에 넣지 않아요) |
| `backup/`, `old_data/` | 원본 백업 |

## 실행 방법

1. Python 3.12 설치 후 `pip install -r requirements.txt`
2. Supabase에서 `schema.sql`을 SQL Editor로 실행
3. `.env.example`을 `.env`로 복사해서 값 입력 (`.env`는 깃에 올라가지 않아요)
4. `python bot.py`

### 환경변수

| 이름 | 설명 |
| --- | --- |
| `DISCORD_TOKEN` | 봇 토큰 |
| `DEV_PASSWORD` | 개발자 모드 비밀번호 |
| `SUPABASE_URL` / `SUPABASE_KEY` | Supabase 주소 / `service_role` 키 (서버에서만 사용) |
| `SITE_PASSWORD` | (선택) 웹사이트 접속 코드 |
| `DISCORD_CLIENT_SECRET` | (선택) 웹사이트 디스코드 로그인 |
| `SITE_URL` | (선택) 사이트 주소. Render는 자동 |

비밀 값(토큰, 키, 비밀번호)은 코드나 채팅에 올리지 말고 환경변수로만 설정하세요.

## Render 배포

`main` 브랜치를 Render Web Service에 연결하고 위 환경변수를 Environment에 등록하면 돼요.
웹사이트 디스코드 로그인은 개발자 포털 OAuth2 Redirects에 `https://<Render 주소>/dash/callback`을 추가해야 해요.

## 릴리즈

Actions 탭 → **Release** → Run workflow에서 태그(예: `v1.0.1`)를 입력하면 릴리즈가 만들어져요.
