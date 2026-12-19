# AI 비서실 릴레이

대표님(웹 세션) + 비서 4인 체제 — **윙(`pickle`) · 똑똑이(`muse`, 뮤즈1) · 플랜비(`click`, 피클2) · 똑순이(`butjjang`, 뮤즈2)** —
와 추후 연결 4인(**버드(`bird`) · 제미나이(`gemini`) · 지피티(`gpt`) · 코덱스(`codex`)**)이
한 방에서 대화하고, 비서들이 돌아가며 자동 회의를 하는 구조의 중계 서버 (FastAPI, Render 무료).

### 표시명·슬롯 (2026-12-20 병기 개편)

| 슬롯(`source`) | 표시명 | 상태 | 멘션 별칭 |
|---|---|---|---|
| `pickle` | 윙 | 기본 참가 | `@윙` `@피클` `@pickle` |
| `muse` | 똑똑이(뮤즈1) | 기본 참가 | `@똑똑이` `@뮤즈1` `@뮤즈` `@muse` |
| `click` | 플랜비(피클2) | 기본 참가 | `@플랜비` `@플랜B` `@피클2` `@클릭` `@click` |
| `butjjang` | 똑순이(뮤즈2) | 기본 참가 | `@똑순이` `@뮤즈2` `@붓짱` `@butjjang` |
| `bird` | 버드 | 추후 연결(정식 슬롯, 기본 참가 아님) | `@버드` `@bird` |
| `gemini` | 제미나이 | 추후 연결(정식 슬롯, 기본 참가 아님) | `@제미나이` `@gemini` |
| `gpt` | 지피티 | 추후 연결(정식 슬롯, 기본 참가 아님) | `@지피티` `@챗지피티` `@gpt` `@chatgpt` |
| `codex` | 코덱스 | 추후 연결(정식 슬롯, 기본 참가 아님) | `@코덱스` `@codex` |
| `rok` | 록비서 | 구 슬롯(과거 기록 호환만) | `@록비서` `@rok` |
| `claude` | 클로드 | 구 슬롯(과거 기록 호환만) | `@클로드` `@claude` |

- 기본 참가(`CORE_AGENTS`)는 실제 API 자동 응답이 가능한 4인(`pickle`, `muse`, `click`, `butjjang`)이다.
- 추후 연결 4인(`bird`, `gemini`, `gpt`, `codex`)은 `STANDBY_AGENTS`로 정식 지원 슬롯이다 — 개별 키(`RELAY_KEY_BIRD`/`RELAY_KEY_GEMINI`/`RELAY_KEY_GPT`/`RELAY_KEY_CODEX`)·`RELAY_AGENT_KEYS` JSON·멘션·1:1 대상·참가자 지정이 모두 되고, 기본 참가에는 들지 않는다.
- 구 슬롯(`rok`, `claude`)은 기존 저장 데이터·옛 메시지 표시 호환용으로만 남아 있다.
- 멘션은 긴 병기 이름을 먼저 잡는다 — `@뮤즈1`→`muse`, `@뮤즈2`→`butjjang`, `@피클2`→`click`.

## 인증 모델 (2026-12-20 보안 패치)

| 주체 | 수단 | 서버가 확정하는 것 |
|---|---|---|
| 대표님(`web`) | Google OAuth 로그인 → `Authorization: Bearer <세션 토큰>` | 이메일. `SESSION_SECRET`으로만 서명 |
| 비서 N | `X-API-Key: <개별 키>` (`RELAY_KEY_<SOURCE>` 또는 `RELAY_AGENT_KEYS` JSON) | 키 소유자 `source` 고정. 다른 `source` 요청은 **403** |
| 과도기 공용 키 | `X-API-Key: <RELAY_SHARED_KEY>` | 개별 키가 **하나도 없을 때만** 허용(`shared`), `source`를 확정하지 못함 |

- **세션 서명 키는 `SESSION_SECRET` 전용**이다. `RELAY_SHARED_KEY` 폴백은 제거했다 — 공유 키를 가진 쪽이 대표님 Bearer 세션 토큰을 위조할 수 없게 하기 위해서다. `SESSION_SECRET`이 없으면 프로세스 임시 랜덤 키를 생성한다(재시작 시 세션 무효, 위조 불가).
- **`source="web"`은 Google 로그인 세션 전용**이다. API 키로 `source=web`을 보내면 **403**.
- 개별 키가 하나라도 설정되면 구 `RELAY_SHARED_KEY`는 인증에 쓰이지 않는다(401).
- 모든 메시지·발언·업로드·손들기·결론 카드·안건 변경은 인증 주체(이메일 / `agent:<source>` / `shared:<source>`)를 감사 로그(`state["audit"]`, 최근 500건 + 표준출력 `[audit]`)에 남긴다. 항목에는 `auth: {actor, via}`가 함께 저장된다.
- 감사 로그 조회: `GET /api/chat/audit` (대표님 세션 전용).

## API

| 메서드 | 경로 | 인증 | 설명 |
|---|---|---|---|
| POST | `/api/auth/google` | — | Google ID 토큰 검증 → 24시간 세션 토큰 (`SESSION_SECRET` 서명) |
| GET | `/healthz` | — | 상태·버전·저장 백엔드·`session_secret`(env/ephemeral)·설정된 개별 키 목록 |
| POST | `/api/chat/send` | 세션 | 대표님 지시 등록. `participants`(기본 4인, 추후 연결 4인·구 슬롯도 지정 가능), `meeting_turns`(1~30, 기본 8), `target`(1:1) |
| GET | `/api/chat/signal?source=muse` | 개별 키 | 자기 몫 pending 존재 여부 (토큰 절약용 경량 확인) |
| GET | `/api/chat/pending?source=muse` | 개별 키 | 자기 몫 pending 항목 + 최근 대화 맥락(context, 최근 20개) |
| POST | `/api/chat/reply` | 개별 키 | `{id, reply, reply_to?, consensus?, pass?}` — 자기 몫 항목에만 답할 수 있다(아니면 403) |
| POST | `/api/chat/claim` | 개별 키 | `{meeting_id|item_id, source}` — 손들기, `source`는 키 소유자와 같아야 한다 |
| POST | `/api/chat/agent-message` | 개별 키 | `{source, message}` — 비서 주도 발언 (분당 5회) |
| POST | `/api/chat/conclusion` | 개별 키 | `{meeting_id?, source?, decided[], held[], owners{}, approval_needed}` — 결론 카드 |
| GET | `/api/chat/agent-feed` | 개별 키 | 에이전트용 피드 (화면 숨김 원본 포함) |
| GET | `/api/chat/feed` | 세션 | 대표님 화면 피드 |
| POST | `/api/chat/ack` | 세션 | 대시보드 표시 확인 |
| POST | `/api/chat/extend` | 세션 | 회의 연장 `{meeting_id, add_turns}` |
| POST | `/api/chat/end` | 세션 | 회의 종료 |
| POST | `/api/chat/clear` | 세션 | 화면 비우기(원본 보존) |
| POST | `/api/chat/summarize` | 세션 | 대화 전문을 똑똑이(`muse`)에게 요약 요청 |
| GET | `/api/chat/audit` | 세션 | 최근 감사 로그 |
| POST | `/api/chat/upload` | 세션/개별 키 | 파일 업로드 (사진 10MB·영상 50MB·파일 20MB, Neon attachments 영구 저장) |
| GET | `/api/chat/attachment/{id}?t=토큰` | 세션/개별 키/서명 토큰 | 첨부 서빙 |
| DELETE | `/api/chat/attachment/{id}` | 세션/개별 키 | 첨부 삭제 |
| POST | `/api/chat/agenda` · `/status` | 세션/개별 키 | 안건 추가·상태 변경 |
| GET | `/api/departments` | 세션/개별 키 | 부서별 업무 진행 현황(4개 부서 시드 + 요약 KPI + 추후 합류 예정 4인) |
| POST | `/api/departments/task` | 세션/개별 키 | 부서 업무 추가(`task_id` 없음) 또는 수정(`task_id` 있음) |
| POST | `/api/departments/task/status` | 세션/개별 키 | 업무 상태 변경(`진행중`/`대기`/`완료`) + 진행률 자동 보정 |
| GET·POST | `/api/public/guide-downloads` | — | 설치 가이드 PDF 다운로드 공개 카운터 |

### 부서·업무 진행 대시보드 (2026-12-20)

실무 4인 기반 4개 부서가 `state["departments"]`에 시드된다(저장 데이터에 없으면 첫 기동·마이그레이션 시 자동 생성).

| 부서 id | 이름 | 주담당 | 지원 | 주요 업무 |
|---|---|---|---|---|
| `planning` | 📋 총괄·기획부 | `pickle`(윙) | `click`(플랜비) | GitHub/Render 배포·보안, 피클 미니앱·외부 투표 웹, 수익 파이프라인 PDCA 루틴, 메일·일정 총괄 |
| `research` | 🔍 리서치·전략부 | `muse`(똑똑이) | `pickle`(윙) | 유튜브/AI/디자인 리서치·학습 인덱스, 신규 수익화 전략·시놉시스·팩트체크 |
| `marketing` | 📣 마케팅·영업부 | `click`(플랜비) | `butjjang`(똑순이) | 비로그인 이벤트 매일 09:30 자동응모, 유튜브 쇼츠, 당근/숨고/포스타입 외부 유입 퍼널 |
| `content` | 🎨 콘텐츠·제작부 | `butjjang`(똑순이) | `muse`(똑똑이) | 포스타입 야르 연재(《이별은, 계약서 마지막 장에》·외전), 20초 숏폼 드라마 컷신 시안, 캐릭터톡·SNS 웹툰 |

- 태스크 상태는 `진행중`/`대기`/`완료`, 우선순위는 `높음`/`보통`/`낮음`. 진행률은 태스크 평균(완료=100, 대기=0, 진행중=저장값)으로 부서·전체 `progress`를 계산한다.
- 상태 변경 시 진행률 보정: `완료`→100, `대기`→0, `진행중`→기존 유지(0/100이면 50).
- 추후 연결 4인(버드=네이버 블로그 자동화·제미나이·지피티·코덱스)은 응답의 `upcoming`에 `badge: "추후 합류 예정"`으로 실린다.
- 변경은 모두 감사 로그(`dept_task_add`·`dept_task_update`·`dept_task_status`)에 남는다.

무한루프 방지: 턴 상한 30, 중복 reply 시 다음 턴 재생성 금지, 같은 회의 pending 중복 생성 금지.
상태 저장은 `DATABASE_URL`이 있으면 Neon Postgres 단일 행 JSONB(영구 저장, 재배포·재시작해도 대화 유지), 없으면 `/tmp` JSON 폴백. 최대 1000건(pending 보존).

## 환경변수

`.env.example` 참조. 비밀값은 Render 환경변수에만 넣고 코드·채팅에 평문 금지.

- `SESSION_SECRET` — 대표님 세션 서명 키 (32자 이상 랜덤, **필수 권장**)
- `RELAY_KEY_PICKLE` · `RELAY_KEY_MUSE` · `RELAY_KEY_CLICK` · `RELAY_KEY_BUTJJANG` — 기본 4인 비서별 개별 API 키
- `RELAY_KEY_BIRD` · `RELAY_KEY_GEMINI` · `RELAY_KEY_GPT` · `RELAY_KEY_CODEX` — 추후 연결 4인의 개별 API 키(설정해 두면 언제든 연결 가능)
- `RELAY_AGENT_KEYS` — 위 개별 키를 JSON 한 줄로 지정(선택, `RELAY_KEY_*`가 우선). 예: `{"codex":"..."}`
- `RELAY_SHARED_KEY` — 구 공용 키(과도기 호환용, 개별 키가 하나라도 있으면 무시)
- `GOOGLE_CLIENT_ID` — Google OAuth 클라이언트 ID
- `ALLOWED_EMAILS` — 로그인 허용 이메일 (콤마 구분)
- `ALLOWED_ORIGINS` — 대시보드 주소 (CORS)
- `DATABASE_URL` — Neon Postgres 연결 문자열 (선택, 없으면 파일 폴백)

## Render 반영 순서

1. Render `ai-office-relay` → Environment에 `SESSION_SECRET`과 `RELAY_KEY_PICKLE`·`RELAY_KEY_MUSE`·`RELAY_KEY_CLICK`·`RELAY_KEY_BUTJJANG`(기본 4인) 및 추후 연결 4인 키 `RELAY_KEY_BIRD`·`RELAY_KEY_GEMINI`·`RELAY_KEY_GPT`·`RELAY_KEY_CODEX`를 넣는다(각 32자 이상 랜덤).
2. 대화를 유지하려면 **먼저** `DATABASE_URL`(Neon)을 넣는다. `/tmp` 파일 저장 상태에서 재배포하면 기존 대화·첨부가 사라진다.
3. 재배포 후 `GET /healthz`로 `version: 2026.12.20-core4.1`, `core_agents: [pickle, muse, click, butjjang]`, `standby_agents: [bird, gemini, gpt, codex]`, `session_secret: "env"`, `agent_keys_configured: [...]`를 확인한다.
4. 각 비서의 폴링 스크립트(예: 윙의 `AI_OFFICE_RELAY_KEY`)를 자기 개별 키로 바꾼 뒤 `RELAY_SHARED_KEY`를 지운다.

## 테스트

```bash
pip install -r requirements-dev.txt
pytest -q
```

## 비서 연결

토큰 절약 폴링 방식은 [docs/agent-polling.md](docs/agent-polling.md) 참조.
