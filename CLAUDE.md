# 프로젝트 안내 (에이전트용)

- 사용자와는 **한국어**로 대화한다.
- 이 저장소: 한국환경공단 전기차 충전소 API → GitHub Actions(`collect.py`) → Supabase 에 아파트 충전기 상태를 쌓는 수집기. 구성·데이터 흐름·테스트 방법은 `README.md` 에 있다.
- **공개 저장소다.** 코드뿐 아니라 Actions 로그도 누구나 볼 수 있다.

## 반드시 지킬 것
- 공공데이터 인증키, `SUPABASE_SERVICE_ROLE_KEY` 를 코드·커밋·로그에 남기지 않는다 (GitHub Secrets 만). 요청 URL 이 들어가는 오류 메시지는 `mask_key()` 를 거친다.
- 원본 표 `status_event`, `charging_session`, `status_interval` 은 지우지 않는다.
- `supabase/schema.sql` 은 운영 DB 에 여러 번 실행된다 → 멱등하게(`if not exists`, `create or replace`) 유지하고 파괴적 변경을 넣지 않는다.
- DB 스키마는 이 저장소에서만 관리한다. 이 DB 를 읽는 웹앱이 따로 있으므로 표·뷰·함수의 이름과 반환 컬럼을 바꿀 때 주의한다. 표를 추가하면 `supabase/web_reader.sql` 의 목록에도 넣는다.
- `schema.sql` 이나 `collect.py` 를 고치면 `README.md` '테스트' 의 스크립트로 검증한다.
