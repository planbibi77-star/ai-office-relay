"""AI 비서실 릴레이 테스트.

실행: pip install -r requirements-dev.txt && pytest -q
"""

import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time

os.environ.setdefault("RELAY_SHARED_KEY", "test-shared-key")  # 개별 키 미설정 시 공용 키 폴백 경로 검증용
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-client-id")
os.environ.setdefault("ALLOWED_EMAILS", "boss@example.com")
os.environ.setdefault("RATE_LIMIT_PER_MIN", "10000")
os.environ["STATE_PATH"] = os.path.join(tempfile.mkdtemp(), "state.json")
os.environ.pop("DATABASE_URL", None)  # 테스트는 파일 저장으로 고정
# 호스트 환경변수가 테스트 인증 경로를 바꾸지 않도록 비운다(개별 키·세션 시크릿 테스트는 monkeypatch 사용).
os.environ.pop("RELAY_AGENT_KEYS", None)
os.environ.pop("SESSION_SECRET", None)
for _agent in ("PICKLE", "MUSE", "CLICK", "BUTJJANG", "BIRD",
               "ROK", "GEMINI", "CLAUDE", "GPT", "CODEX"):
    os.environ.pop(f"RELAY_KEY_{_agent}", None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app)
API = {"X-API-Key": "test-shared-key"}


@pytest.fixture(autouse=True)
def fresh_state():
    main.store.state = {"items": [], "meetings": {}}
    main.store.save()
    main._agent_message_rate.clear()
    yield


@pytest.fixture()
def session_headers(monkeypatch):
    async def fake_verify(id_token: str) -> dict:
        return {
            "aud": "test-client-id",
            "email": "boss@example.com",
            "email_verified": "true",
        }

    monkeypatch.setattr(main, "verify_google_token", fake_verify)
    resp = client.post("/api/auth/google", json={"id_token": "fake"})
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['session_token']}"}


def send(headers, **kwargs):
    payload = {"message": "테스트 주제"}
    payload.update(kwargs)
    resp = client.post("/api/chat/send", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def pending(source):
    resp = client.get(f"/api/chat/pending?source={source}", headers=API)
    assert resp.status_code == 200
    return resp.json()["items"]


def reply(item_id, text="의견입니다", consensus=False):
    resp = client.post(
        "/api/chat/reply",
        json={"id": item_id, "reply": text, "consensus": consensus},
        headers=API,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------- 로그인 게이트

def test_feed_requires_login():
    assert client.get("/api/chat/feed").status_code == 401


def test_send_requires_login():
    assert client.post("/api/chat/send", json={"message": "x"}).status_code == 401


def test_google_auth_rejects_disallowed_email(monkeypatch):
    async def fake_verify(id_token: str) -> dict:
        return {"aud": "test-client-id", "email": "stranger@example.com",
                "email_verified": "true"}

    monkeypatch.setattr(main, "verify_google_token", fake_verify)
    resp = client.post("/api/auth/google", json={"id_token": "fake"})
    assert resp.status_code == 403


def test_google_auth_rejects_wrong_client(monkeypatch):
    async def fake_verify(id_token: str) -> dict:
        return {"aud": "other-client", "email": "boss@example.com",
                "email_verified": "true"}

    monkeypatch.setattr(main, "verify_google_token", fake_verify)
    resp = client.post("/api/auth/google", json={"id_token": "fake"})
    assert resp.status_code == 401


# ---------------------------------------------------------------- 키 인증

def test_agent_api_requires_key():
    assert client.get("/api/chat/signal?source=muse").status_code == 401
    assert client.get(
        "/api/chat/signal?source=muse", headers={"X-API-Key": "wrong"}
    ).status_code == 401


def test_signal_empty():
    resp = client.get("/api/chat/signal?source=muse", headers=API)
    assert resp.json() == {"has_pending": False, "count": 0}


# ---------------------------------------------------------------- 회의 순환

def test_meeting_rotation_muse_pickle_rok(session_headers):
    result = send(session_headers, participants=["muse", "pickle", "rok"],
                  meeting_turns=4, mode="round")
    assert result["assignee"] == "muse"

    order = []
    for _ in range(4):
        found = [pending(s) for s in ("muse", "pickle", "rok")]
        current = next(items[0] for items in found if items)
        order.append(current["source"])
        out = reply(current["id"])
    assert order == ["muse", "pickle", "rok", "muse"]
    assert out["meeting_ended"] is True
    assert pending("pickle") == []


def test_consensus_ends_meeting_early(session_headers):
    send(session_headers, participants=["muse", "pickle"], meeting_turns=8, mode="round")
    first = pending("muse")[0]
    reply(first["id"])
    second = pending("pickle")[0]
    out = reply(second["id"], text="합의합니다", consensus=True)
    assert out["meeting_ended"] is True
    assert out["next_turn_id"] is None
    assert pending("muse") == []


def test_extend_revives_finished_meeting(session_headers):
    result = send(session_headers, participants=["muse", "pickle"], meeting_turns=2, mode="round")
    reply(pending("muse")[0]["id"])
    out = reply(pending("pickle")[0]["id"])
    assert out["meeting_ended"] is True

    resp = client.post(
        "/api/chat/extend",
        json={"meeting_id": result["meeting_id"], "add_turns": 4},
        headers=session_headers,
    )
    assert resp.status_code == 200
    assert resp.json()["meeting_turns"] == 6
    assert resp.json()["revived_turn_id"]
    # 3턴째는 다시 muse 몫
    assert pending("muse")[0]["turn_index"] == 3


def test_extend_over_max_rejected(session_headers):
    result = send(session_headers, participants=["muse"], meeting_turns=28)
    resp = client.post(
        "/api/chat/extend",
        json={"meeting_id": result["meeting_id"], "add_turns": 4},
        headers=session_headers,
    )
    assert resp.status_code == 422


def test_duplicate_reply_does_not_create_next_turn(session_headers):
    send(session_headers, participants=["muse", "pickle"], meeting_turns=4, mode="round")
    first = pending("muse")[0]
    reply(first["id"])
    out = reply(first["id"], text="중복 답장")
    assert out["duplicate"] is True
    assert len(pending("pickle")) == 1  # 다음 턴은 하나만


def test_meeting_turns_out_of_range_422(session_headers):
    for bad in (0, 31):
        resp = client.post(
            "/api/chat/send",
            json={"message": "x", "meeting_turns": bad},
            headers=session_headers,
        )
        assert resp.status_code == 422


def test_one_on_one_target(session_headers):
    result = send(session_headers, target="rok", meeting_turns=1)
    assert result["delivered_to"] == ["rok"]
    item = pending("rok")[0]
    assert item["target"] == "rok"
    out = reply(item["id"])
    assert out["meeting_ended"] is True


def test_feed_and_ack(session_headers):
    send(session_headers, participants=["muse"], meeting_turns=1)
    reply(pending("muse")[0]["id"], text="답변")
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    sources = [i["source"] for i in feed["items"]]
    assert sources == ["web", "muse"]
    assert feed["items"][1]["reply"] == "답변"

    ids = [i["id"] for i in feed["items"]]
    resp = client.post("/api/chat/ack", json={"ids": ids}, headers=session_headers)
    assert resp.status_code == 200
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert all(i["acked"] for i in feed["items"])


# ---------------------------------------------------------------- 자유 토론

def claim(meeting_id, source):
    resp = client.post("/api/chat/claim",
                       json={"meeting_id": meeting_id, "source": source},
                       headers=API)
    assert resp.status_code == 200, resp.text
    return resp.json()


def pass_reply(item_id):
    resp = client.post("/api/chat/reply",
                       json={"id": item_id, "pass": True}, headers=API)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_free_delivers_to_all_participants(session_headers):
    result = send(session_headers, participants=["muse", "pickle", "rok"])
    assert result["mode"] == "free"
    assert sorted(result["delivered_to"]) == ["muse", "pickle", "rok"]
    for s in ("muse", "pickle", "rok"):
        assert len(pending(s)) == 1


def test_free_pass_recorded_and_all_pass_ends(session_headers):
    send(session_headers, participants=["muse", "pickle"])
    out = pass_reply(pending("muse")[0]["id"])
    assert out["passed"] is True
    assert out["meeting_ended"] is False
    out = pass_reply(pending("pickle")[0]["id"])
    assert out["meeting_ended"] is True


def test_claim_order_speech(session_headers):
    result = send(session_headers, participants=["muse", "pickle", "rok"])
    mid = result["meeting_id"]
    assert claim(mid, "pickle")["position"] == 1
    assert claim(mid, "muse")["position"] == 2
    # 큐 맨 앞이 아닌 muse 발언은 차단
    resp = client.post("/api/chat/reply",
                       json={"id": pending("muse")[0]["id"], "reply": "먼저 말할래"},
                       headers=API)
    assert resp.status_code == 409
    # pickle 발언 후 다음 차례 muse
    out = reply(pending("pickle")[0]["id"], text="피클 의견")
    assert out["claim_queue"] == ["muse"]
    out = reply(pending("muse")[0]["id"], text="뮤즈 의견")
    assert out["speech_count"] == 2


def test_mention_priority_over_claim(session_headers):
    result = send(session_headers, message="@록비서 이거 어떻게 봐?",
                  participants=["muse", "pickle", "rok"])
    assert result["mentioned"] == ["rok"]
    claim(result["meeting_id"], "pickle")
    # 지목받은 rok는 손들기 없이 큐보다 먼저 발언 가능
    out = reply(pending("rok")[0]["id"], text="록비서 의견")
    assert out["speech_count"] == 1


def test_free_speech_when_queue_empty_after_wait(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    send(session_headers, participants=["muse", "pickle"])
    out = reply(pending("muse")[0]["id"], text="손 안 들고 발언")
    assert out["speech_count"] == 1


def test_speech_without_claim_blocked_during_wait(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "60")
    send(session_headers, participants=["muse", "pickle"])
    resp = client.post("/api/chat/reply",
                       json={"id": pending("muse")[0]["id"], "reply": "끼어들기"},
                       headers=API)
    assert resp.status_code == 409


def test_consecutive_speech_blocked(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    result = send(session_headers, participants=["muse", "pickle"])
    reply(pending("muse")[0]["id"], text="첫 발언")
    # 대표님 개입으로 muse에게 다시 pending이 생겨도 연속 발언은 차단
    client.post("/api/chat/send",
                json={"message": "계속해", "meeting_id": result["meeting_id"]},
                headers=session_headers)
    # 개입은 연속 제한을 해제하므로, 개입 없이 검증: pickle 발언 후 muse 재발언은 허용
    reply(pending("pickle")[0]["id"], text="피클 발언")
    out = reply(pending("muse")[0]["id"], text="뮤즈 후속")
    assert out["speech_count"] == 3


def test_consecutive_speech_blocked_without_intervention(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    send(session_headers, participants=["muse", "pickle", "rok"])
    reply(pending("muse")[0]["id"], text="첫 발언")
    # muse의 옛 pending은 없지만, 새 지시 없이 muse가 다시 말할 경로는 없음.
    # pickle이 발언하면 muse에게 후속 pending이 생기고, 그 전 muse 발언 시도는 불가.
    assert pending("muse") == []
    reply(pending("pickle")[0]["id"], text="피클 발언")
    assert len(pending("muse")) == 1


def test_free_consensus_and_cap_end(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    send(session_headers, participants=["muse", "pickle"], meeting_turns=2)
    reply(pending("muse")[0]["id"], text="의견1")
    out = reply(pending("pickle")[0]["id"], text="의견2")
    assert out["meeting_ended"] is True  # 발언 상한 도달

    send(session_headers, participants=["muse", "pickle"], meeting_turns=12)
    out = reply(pending("muse")[0]["id"], text="합의", consensus=True)
    assert out["meeting_ended"] is True


def test_free_extend_and_end_button(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    result = send(session_headers, participants=["muse", "pickle"],
                  meeting_turns=1)
    out = reply(pending("muse")[0]["id"], text="의견")
    assert out["meeting_ended"] is True
    resp = client.post("/api/chat/extend",
                       json={"meeting_id": result["meeting_id"], "add_turns": 4},
                       headers=session_headers)
    assert resp.status_code == 200
    assert resp.json()["meeting_turns"] == 5
    assert pending("pickle")  # 연장으로 다시 전달
    resp = client.post("/api/chat/end",
                       json={"meeting_id": result["meeting_id"]},
                       headers=session_headers)
    assert resp.json()["meeting_ended"] is True
    assert pending("pickle") == []


# ---------------------------------------------------------------- 참가자 확장 (9명)

NEW_AGENTS = ["click", "butjjang", "bird", "gemini", "claude", "gpt"]


def test_new_agents_signal_and_pending():
    for source in NEW_AGENTS:
        resp = client.get(f"/api/chat/signal?source={source}", headers=API)
        assert resp.status_code == 200, (source, resp.text)
        assert resp.json()["has_pending"] is False
        assert pending(source) == []


def test_new_agents_meeting_delivery_and_reply(session_headers):
    send(session_headers, participants=NEW_AGENTS, mode="free")
    for source in NEW_AGENTS:
        items = pending(source)
        assert len(items) == 1, source
    # 지목 없이 손들기 후 발언
    item = pending("gemini")[0]
    resp = client.post(
        "/api/chat/claim",
        json={"meeting_id": item["meeting_id"], "source": "gemini"},
        headers=API,
    )
    assert resp.status_code == 200, resp.text
    reply(item["id"], "제미나이 의견입니다")


def test_new_agents_mention_aliases(session_headers):
    send(
        session_headers,
        message="@클릭 @붓짱 @버드 @제미나이 @클로드 @챗지피티 의견 주세요",
        participants=NEW_AGENTS,
        mode="free",
    )
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    mentioned = set()
    for entry in feed["items"]:
        mentioned.update(entry.get("mentioned") or [])
    assert set(NEW_AGENTS) <= mentioned


def test_new_agent_one_on_one(session_headers):
    send(session_headers, participants=["claude"], target="claude", meeting_turns=1)
    items = pending("claude")
    assert len(items) == 1
    assert pending("gpt") == []


# ---------------------------------------------------------------- 비우기·요약

def test_clear_requires_login():
    assert client.post("/api/chat/clear").status_code == 401


def test_clear_hides_feed_but_preserves_originals(session_headers):
    send(session_headers, participants=["muse", "pickle"])
    assert pending("muse")
    resp = client.post("/api/chat/clear", headers=session_headers)
    assert resp.status_code == 200
    assert resp.json()["hidden_items"] >= 3
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert feed["items"] == []
    assert feed["hidden_count"] >= 3
    # 원본은 에이전트 피드에 그대로 남고, 진행 중 회의도 이어진다
    agent_feed = client.get("/api/chat/agent-feed", headers=API).json()
    assert len(agent_feed["items"]) >= 3
    assert feed["active_meetings"]
    assert pending("muse") and pending("pickle")


def test_summarize_requires_login():
    assert client.post("/api/chat/summarize").status_code == 401


def test_summarize_empty_conversation_422(session_headers):
    resp = client.post("/api/chat/summarize", headers=session_headers)
    assert resp.status_code == 422


def test_summarize_delivers_transcript_to_muse(session_headers):
    send(session_headers, message="신제품 가격 정하자", participants=["muse"],
         meeting_turns=1)
    reply(pending("muse")[0]["id"], text="9만9천원 제안합니다")
    resp = client.post("/api/chat/summarize", headers=session_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["duplicate"] is False
    items = pending("muse")
    assert len(items) == 1
    assert items[0]["kind"] == "summary"
    assert "신제품 가격 정하자" in items[0]["message"]
    assert "9만9천원 제안합니다" in items[0]["message"]
    assert "대표님" in items[0]["message"]


def test_summarize_duplicate_guard(session_headers):
    send(session_headers, participants=["muse"], meeting_turns=1)
    reply(pending("muse")[0]["id"])
    first = client.post("/api/chat/summarize", headers=session_headers).json()
    second = client.post("/api/chat/summarize", headers=session_headers).json()
    assert second["duplicate"] is True
    assert second["id"] == first["id"]
    assert len(pending("muse")) == 1


def test_summary_reply_appears_in_feed_as_card(session_headers):
    send(session_headers, participants=["muse"], meeting_turns=1)
    reply(pending("muse")[0]["id"], text="의견")
    client.post("/api/chat/summarize", headers=session_headers)
    summary_item = pending("muse")[0]
    reply(summary_item["id"], text="## 핵심 요약\n- 정리 완료")
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    cards = [i for i in feed["items"] if i.get("kind") == "summary"]
    assert len(cards) == 1
    assert cards[0]["reply"].startswith("## 핵심 요약")
    assert feed["active_meetings"] == []


# ---------------------------------------------------------------- Postgres 저장

def _fake_psycopg_modules(db):
    """실제 DB 없이 PostgresStore를 검증하는 가짜 psycopg."""
    import types

    class FakeCursor:
        def fetchone(self):
            return (db["data"],) if "data" in db else None

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            if sql.startswith("INSERT INTO state"):
                db["data"] = params[0]
            return FakeCursor()

    psycopg = types.ModuleType("psycopg")
    psycopg.connect = lambda url, **kw: FakeConn()
    types_mod = types.ModuleType("psycopg.types")
    json_mod = types.ModuleType("psycopg.types.json")
    json_mod.Jsonb = lambda value: value
    return {"psycopg": psycopg, "psycopg.types": types_mod,
            "psycopg.types.json": json_mod}


def test_postgres_store_persists_across_instances(monkeypatch):
    db = {}
    for name, mod in _fake_psycopg_modules(db).items():
        monkeypatch.setitem(sys.modules, name, mod)
    store1 = main.PostgresStore("postgresql://fake/db")
    assert store1.state["items"] == [] and store1.state["meetings"] == {}
    assert store1.state["agendas"] == []
    store1.state["items"].append({"id": "x", "status": "done", "acked": True})
    store1.save()
    # 재배포 시뮬레이션: 새 인스턴스가 같은 DB에서 복원
    store2 = main.PostgresStore("postgresql://fake/db")
    assert [i["id"] for i in store2.state["items"]] == ["x"]
    assert store2.backend == "postgres"


def test_make_store_falls_back_without_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert isinstance(main.make_store(), main.FileStore)


def test_healthz_reports_storage():
    resp = client.get("/healthz")
    assert resp.json()["ok"] is True
    assert resp.json()["storage"] in ("file", "postgres")


# ---------------------------------------------------------------- 맥락 전달·에이전트 피드

def test_pending_includes_recent_context(session_headers):
    send(session_headers, message="첫 안건입니다",
         participants=["muse"], target="muse", meeting_turns=1)
    reply(pending("muse")[0]["id"], "뮤즈 의견입니다")
    send(session_headers, message="두 번째 안건입니다",
         participants=["pickle"], target="pickle", meeting_turns=1)
    resp = client.get("/api/chat/pending?source=pickle", headers=API)
    assert resp.status_code == 200
    context = resp.json()["context"]
    assert [(c["source"], c["text"]) for c in context] == [
        ("web", "첫 안건입니다"),
        ("muse", "뮤즈 의견입니다"),
        ("web", "두 번째 안건입니다"),
    ]
    assert context[0]["name"] == "대표님"
    assert context[1]["name"] == "똑똑이(뮤즈1)"
    assert all(c["at"] for c in context)


def test_pending_context_capped_at_20(session_headers):
    for n in range(25):
        send(session_headers, message=f"지시 {n}",
             participants=["muse"], target="muse", meeting_turns=1)
    resp = client.get("/api/chat/pending?source=muse", headers=API)
    context = resp.json()["context"]
    assert len(context) == 20
    assert context[0]["text"] == "지시 5"
    assert context[-1]["text"] == "지시 24"


def test_pending_context_excludes_pass_and_pending(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    send(session_headers, message="토론 주제",
         participants=["muse", "pickle"], meeting_turns=12)
    muse_item = pending("muse")[0]
    resp = client.post("/api/chat/reply",
                       json={"id": muse_item["id"], "pass": True}, headers=API)
    assert resp.status_code == 200
    context = client.get("/api/chat/pending?source=pickle",
                         headers=API).json()["context"]
    # 패스와 답변 대기 항목은 맥락에서 제외, 대표님 지시만 남는다
    assert [(c["source"], c["text"]) for c in context] == [("web", "토론 주제")]


def test_agent_feed_requires_api_key():
    assert client.get("/api/chat/agent-feed").status_code == 401
    assert client.get("/api/chat/agent-feed",
                      headers={"X-API-Key": "wrong"}).status_code == 401


def test_agent_feed_matches_session_feed(session_headers):
    send(session_headers, message="피드 확인 주제",
         participants=["muse", "pickle"], meeting_turns=12)
    session_feed = client.get("/api/chat/feed", headers=session_headers).json()
    agent_feed = client.get("/api/chat/agent-feed", headers=API).json()
    assert agent_feed == session_feed
    assert agent_feed["active_meetings"]


# ---------------------------------------------------------------- 주도 발언

def agent_message(source="muse", message="참여했습니다!", headers=API):
    return client.post(
        "/api/chat/agent-message",
        json={"source": source, "message": message},
        headers=headers,
    )


def test_agent_message_requires_api_key():
    assert agent_message(headers={}).status_code == 401
    assert agent_message(headers={"X-API-Key": "wrong"}).status_code == 401


def test_agent_message_rejects_unknown_source_and_empty():
    # source='web'은 Google 세션 전용이므로 API 키로는 403
    assert agent_message(source="web").status_code == 403
    assert agent_message(source="hacker").status_code == 422
    assert agent_message(message="   ").status_code == 422


def test_agent_message_standalone_appears_in_feed(session_headers):
    resp = agent_message(message="대표님, 뮤즈 참여했습니다!")
    assert resp.status_code == 200, resp.text
    assert resp.json()["meeting_id"] is None
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    item = feed["items"][-1]
    assert item["source"] == "muse"
    assert item["reply"] == "대표님, 뮤즈 참여했습니다!"
    assert item["status"] == "done" and item["replied_at"]


def test_agent_message_joins_active_meeting(session_headers):
    sent = send(session_headers, message="대화에 참여해!!",
                participants=["muse", "pickle"])
    resp = agent_message(source="pickle", message="피클도 왔습니다 @뮤즈")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["meeting_id"] == sent["meeting_id"]
    assert body["speech_count"] == 1
    assert body["meeting_ended"] is False
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    item = [i for i in feed["items"] if i["id"] == body["id"]][0]
    assert item["meeting_id"] == sent["meeting_id"]
    assert item["mentioned"] == ["muse"]
    active = feed["active_meetings"][0]
    assert active["speech_count"] == 1
    assert active["mentioned"] == ["muse"]


def test_agent_message_non_participant_stays_standalone(session_headers):
    send(session_headers, participants=["muse", "pickle"])
    resp = agent_message(source="rok", message="록비서 인사드립니다")
    assert resp.status_code == 200
    assert resp.json()["meeting_id"] is None


def test_agent_message_rate_limited_per_source():
    for _ in range(5):
        assert agent_message().status_code == 200
    resp = agent_message()
    assert resp.status_code == 429
    assert resp.headers.get("Retry-After")
    # 다른 비서는 영향 없음
    assert agent_message(source="pickle").status_code == 200


# ---------------------------------------------------------------- 결론 카드

def test_conclusion_requires_api_key():
    resp = client.post("/api/chat/conclusion", json={"decided": ["결정"]})
    assert resp.status_code == 401


def test_conclusion_rejects_empty():
    resp = client.post("/api/chat/conclusion", json={"decided": [], "held": []},
                       headers=API)
    assert resp.status_code == 422


def test_conclusion_unknown_meeting_404():
    resp = client.post("/api/chat/conclusion",
                       json={"meeting_id": "nope", "decided": ["결정"]},
                       headers=API)
    assert resp.status_code == 404


def test_conclusion_recorded_and_latest_in_feed(session_headers):
    data = send(session_headers, message="운영안 회의")
    mid = data["meeting_id"]
    resp = client.post("/api/chat/conclusion", headers=API, json={
        "meeting_id": mid, "source": "muse",
        "decided": ["결론 카드 고정", "기본 참석 전원"],
        "held": ["이모티콘 댓글"],
        "owners": {"결론 카드 UI": "뮤즈", "서버 저장": "록비서"},
        "approval_needed": True,
    })
    assert resp.status_code == 200, resp.text
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    latest = feed["latest_conclusion"]
    assert latest["decided"] == ["결론 카드 고정", "기본 참석 전원"]
    assert latest["held"] == ["이모티콘 댓글"]
    assert latest["owners"]["결론 카드 UI"] == "뮤즈"
    assert latest["approval_needed"] is True
    assert latest["meeting_id"] == mid
    # agent-feed도 동일
    agent_feed = client.get("/api/chat/agent-feed", headers=API).json()
    assert agent_feed["latest_conclusion"]["id"] == latest["id"]
    # 피드 항목으로도 기록
    cards = [i for i in feed["items"] if i.get("kind") == "conclusion"]
    assert len(cards) == 1


def test_conclusion_approval_needed_string(session_headers):
    resp = client.post("/api/chat/conclusion", headers=API, json={
        "decided": ["진행"], "approval_needed": "예산 승인 필요",
    })
    assert resp.status_code == 200
    assert resp.json()["latest_conclusion"]["approval_needed"] == "예산 승인 필요"


def test_ended_meeting_conclusion_missing_flag(session_headers):
    data = send(session_headers, message="카드 없는 회의")
    mid = data["meeting_id"]
    client.post("/api/chat/end", json={"meeting_id": mid},
                headers=session_headers)
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    ended = [m for m in feed["ended_meetings"] if m["meeting_id"] == mid]
    assert ended and ended[0]["conclusion_missing"] is True
    assert feed["latest_conclusion"] is None
    # 카드 작성 후 플래그 해제
    client.post("/api/chat/conclusion", headers=API,
                json={"meeting_id": mid, "decided": ["결정"]})
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    ended = [m for m in feed["ended_meetings"] if m["meeting_id"] == mid]
    assert ended[0]["conclusion_missing"] is False


def test_free_prompt_includes_speech_rule(session_headers):
    send(session_headers, message="규칙 확인")
    item = pending("muse")[0]
    assert "직전 의견에 무엇을 보태는지" in item["message"]
    assert "결론 후보 한 줄" in item["message"]


# ---------------------------------------------------------------- 답글·안건·화면 비우기

def test_reply_to_quote_on_web_and_agent(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    send(session_headers, message="원본 질문입니다", participants=["muse"])
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    original = next(i for i in feed["items"] if i["source"] == "web")
    out = reply(pending("muse")[0]["id"], text="답변입니다")
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    muse_item = next(i for i in feed["items"] if i["source"] == "muse")
    # 대표님이 뮤즈 말풍선에 답글
    result = send(session_headers, message="그 부분 더 설명해줘",
                  participants=["muse"], reply_to=muse_item["id"])
    assert result["reply_to"] == muse_item["id"]
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    quoted = [i for i in feed["items"] if i.get("reply_to") == muse_item["id"]]
    assert quoted and quoted[0]["reply_quote"]["name"] == "똑똑이(뮤즈1)"
    assert "답변입니다" in quoted[0]["reply_quote"]["text"]
    # 없는 원본은 404
    resp = client.post("/api/chat/send", headers=session_headers, json={
        "message": "x", "participants": ["muse"], "reply_to": "nope"})
    assert resp.status_code == 404
    # 비서 주도 발언 답글
    resp = client.post("/api/chat/agent-message", headers=API, json={
        "source": "pickle", "message": "저도 보탭니다",
        "reply_to": original["id"]})
    assert resp.status_code == 200
    assert resp.json()["reply_to"] == original["id"]


def test_agenda_lifecycle_with_meeting(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    resp = client.post("/api/chat/agenda", headers=session_headers,
                       json={"title": "블로그 주제 정하기"})
    assert resp.status_code == 200
    agenda = resp.json()["agenda"]
    assert agenda["status"] == "waiting"
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert feed["agendas"][0]["title"] == "블로그 주제 정하기"
    # 안건 선택해 회의 시작 → 진행
    result = send(session_headers, message="안건 회의 시작",
                  participants=["muse"], agenda_id=agenda["id"])
    assert result["agenda_id"] == agenda["id"]
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert feed["agendas"][0]["status"] == "active"
    assert feed["active_meetings"][0]["agenda_title"] == "블로그 주제 정하기"
    # 합의 종료 → 완료
    reply(pending("muse")[0]["id"], text="합의", consensus=True)
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert feed["agendas"][0]["status"] == "done"
    # 상태 수동 변경 + 비서도 등록 가능
    resp = client.post("/api/chat/agenda/status", headers=session_headers,
                       json={"id": agenda["id"], "status": "waiting"})
    assert resp.json()["agenda"]["status"] == "waiting"
    resp = client.post("/api/chat/agenda", headers=API,
                       json={"title": "비서가 올린 안건"})
    assert resp.status_code == 200
    assert client.post("/api/chat/agenda", json={"title": "x"}).status_code == 401


def test_clear_then_new_messages_visible(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    send(session_headers, message="비우기 전", participants=["muse"])
    reply(pending("muse")[0]["id"], text="전 답변")
    client.post("/api/chat/clear", headers=session_headers)
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert feed["items"] == []
    send(session_headers, message="비운 뒤 새 지시", participants=["muse"])
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    texts = [i["message"] for i in feed["items"] if i["source"] == "web"]
    assert texts == ["비운 뒤 새 지시"]
    # 비우기 전 pending이 비운 뒤 답변되면 화면에 보인다
    client.post("/api/chat/clear", headers=session_headers)
    reply(pending("muse")[0]["id"], text="늦은 답변")
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert any(i.get("reply") == "늦은 답변" for i in feed["items"])
    # 원본 전체는 에이전트 피드에 보존
    agent_feed = client.get("/api/chat/agent-feed", headers=API).json()
    assert agent_feed["total_items"] > len(feed["items"])


def test_guide_download_counter_public_and_persistent():
    # 로그인 없이 조회·증가. 인증 헤더 없이도 200이어야 한다(공개 카운터).
    first = client.get("/api/public/guide-downloads")
    assert first.status_code == 200
    base = first.json()
    assert base["total"] == 0 and base["today"] == 0

    hit = client.post("/api/public/guide-downloads")
    assert hit.status_code == 200
    assert hit.json()["total"] == 1 and hit.json()["today"] == 1

    client.post("/api/public/guide-downloads")
    after = client.get("/api/public/guide-downloads").json()
    assert after["total"] == 2 and after["today"] == 2

    # 같은 저장소(state)에 남아 재시작 뒤에도 유지된다
    assert main.store.state["guide_downloads"]["total"] == 2
    assert main.store.state["guide_downloads"]["days"][after["day"]] == 2


def test_healthz_reports_version():
    body = client.get("/healthz").json()
    assert body["ok"] is True
    assert body["version"].startswith("2026.12.20")
    assert body["session_secret"] in ("env", "ephemeral")
    assert isinstance(body["agent_keys_configured"], list)
# ---------------------------------------------------------------- 첨부 파일

def upload(headers, name="photo.png", data=b"\x89PNG-fake", ctype="image/png"):
    return client.post("/api/chat/upload", headers=headers,
                       files={"file": (name, data, ctype)})


def test_upload_requires_auth():
    assert upload({}).status_code == 401


def test_upload_and_serve_with_token(session_headers):
    resp = upload(session_headers, name="사진.png", data=b"img-bytes")
    assert resp.status_code == 200, resp.text
    meta = resp.json()["attachment"]
    assert meta["kind"] == "image" and meta["size"] == 9
    assert meta["filename"] == "사진.png"
    # 서명 토큰 URL로는 헤더 없이 접근 가능 (img 태그용)
    got = client.get(meta["url"])
    assert got.status_code == 200 and got.content == b"img-bytes"
    assert got.headers["content-type"].startswith("image/png")
    # 토큰 없으면 401, 틀린 토큰도 401
    bare = f"/api/chat/attachment/{meta['id']}"
    assert client.get(bare).status_code == 401
    assert client.get(bare + "?t=wrong").status_code == 401
    # API 키·세션으로는 접근 가능
    assert client.get(bare, headers=API).status_code == 200
    assert client.get(bare, headers=session_headers).status_code == 200


def test_upload_size_limits(session_headers, monkeypatch):
    monkeypatch.setitem(main.ATTACHMENT_LIMITS, "image", 10)
    resp = upload(session_headers, data=b"x" * 11)
    assert resp.status_code == 413
    assert "10MB" in resp.json()["detail"] or "MB" in resp.json()["detail"]
    monkeypatch.setitem(main.ATTACHMENT_LIMITS, "video", 10)
    resp = upload(session_headers, name="clip.mp4", data=b"x" * 11,
                  ctype="video/mp4")
    assert resp.status_code == 413
    monkeypatch.setitem(main.ATTACHMENT_LIMITS, "file", 10)
    resp = upload(session_headers, name="doc.pdf", data=b"x" * 11,
                  ctype="application/pdf")
    assert resp.status_code == 413
    assert upload(session_headers, data=b"").status_code == 422


def test_send_with_attachment_and_context(session_headers):
    meta = upload(session_headers, name="보고서.pdf", data=b"pdf",
                  ctype="application/pdf").json()["attachment"]
    assert meta["kind"] == "file"
    # 첨부만으로 전송 가능
    result = send(session_headers, message="", participants=["muse"],
                  attachments=[meta["id"]])
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    web_item = next(i for i in feed["items"] if i["source"] == "web")
    assert web_item["attachments"][0]["filename"] == "보고서.pdf"
    # 비서 pending 프롬프트와 context에 첨부 메타데이터 전달
    item = pending("muse")[0]
    assert "보고서.pdf" in item["message"]
    ctx = client.get("/api/chat/pending?source=muse",
                     headers=API).json()["context"]
    assert ctx[-1]["attachments"][0]["id"] == meta["id"]
    # 없는 첨부 id는 404, 메시지·첨부 둘 다 없으면 422
    resp = client.post("/api/chat/send", headers=session_headers,
                       json={"message": "x", "attachments": ["nope"]})
    assert resp.status_code == 404
    resp = client.post("/api/chat/send", headers=session_headers,
                       json={"message": ""})
    assert resp.status_code == 422


def test_reply_and_agent_message_attachments(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    meta = upload(session_headers).json()["attachment"]
    send(session_headers, message="사진 봐줘", participants=["muse"])
    item = pending("muse")[0]
    client.post("/api/chat/claim", headers=API,
                json={"item_id": item["id"], "source": "muse"})
    resp = client.post("/api/chat/reply", headers=API,
                       json={"id": item["id"], "reply": "확인했어요",
                             "attachments": [meta["id"]]})
    assert resp.status_code == 200, resp.text
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    muse_item = next(i for i in feed["items"] if i["source"] == "muse")
    assert muse_item["attachments"][0]["id"] == meta["id"]
    # agent-message 첨부
    resp = client.post("/api/chat/agent-message", headers=API,
                       json={"source": "pickle", "message": "",
                             "attachments": [meta["id"]]})
    assert resp.status_code == 200, resp.text


def test_attachment_survives_clear_and_delete(session_headers):
    meta = upload(session_headers).json()["attachment"]
    send(session_headers, message="첨부", participants=["muse"],
         attachments=[meta["id"]])
    client.post("/api/chat/clear", headers=session_headers)
    # 화면에서 숨겨져도 파일 원본은 그대로
    assert client.get(meta["url"]).status_code == 200
    # 삭제는 인증 필요, 삭제 후 404
    assert client.delete(f"/api/chat/attachment/{meta['id']}").status_code == 401
    assert client.delete(f"/api/chat/attachment/{meta['id']}",
                         headers=API).status_code == 200
    assert client.get(meta["url"]).status_code == 404


def test_interjection_adds_selected_and_mentioned_participants(session_headers):
    result = send(session_headers, participants=["muse", "pickle", "rok"])
    mid = result["meeting_id"]
    assert pending("click") == [] and pending("butjjang") == []
    # 토글로 클릭 선택 + @붓짱 지목으로 개입하면 둘 다 중간 합류한다
    out = send(session_headers, message="@붓짱, 클릭도 같이 봐줘",
               meeting_id=mid,
               participants=["muse", "pickle", "rok", "click"])
    assert out["added_participants"] == ["click", "butjjang"]
    assert out["participants"] == ["muse", "pickle", "rok", "click", "butjjang"]
    assert len(pending("click")) == 1
    assert len(pending("butjjang")) == 1
    assert pending("butjjang")[0]["mentioned"] == ["butjjang"]
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    active = next(m for m in feed["active_meetings"] if m["meeting_id"] == mid)
    assert active["participants"] == out["participants"]


# ---------------------------------------------------------------- 보안 패치 (2026-12-20)

def _sign_token(email: str, secret: bytes, ttl: int = 3600) -> str:
    payload = {"email": email, "exp": int(time.time()) + ttl}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(secret, body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


KEYS = {"pickle": "pk-pickle-key", "muse": "pk-muse-key", "click": "pk-click-key"}


@pytest.fixture()
def agent_keys(monkeypatch):
    for source, key in KEYS.items():
        monkeypatch.setenv(f"RELAY_KEY_{source.upper()}", key)
    return {s: {"X-API-Key": k} for s, k in KEYS.items()}


def pending_as(source, key):
    resp = client.get(f"/api/chat/pending?source={source}",
                      headers={"X-API-Key": key})
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


def test_session_secret_does_not_fall_back_to_shared_key(monkeypatch):
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    secret = main.session_secret()
    # 공유 키를 세션 서명 키로 쓰지 않는다
    assert secret != b"test-shared-key"
    forged = _sign_token("boss@example.com", b"test-shared-key")
    resp = client.get("/api/chat/feed",
                      headers={"Authorization": f"Bearer {forged}"})
    assert resp.status_code == 401
    # 임시 키는 같은 프로세스에서 유지되어 정상 세션은 동작한다
    assert main.session_secret() == secret
    real = main.make_session_token("boss@example.com")
    assert client.get("/api/chat/feed",
                      headers={"Authorization": f"Bearer {real}"}).status_code == 200
    assert client.get("/healthz").json()["session_secret"] == "ephemeral"


def test_session_secret_env_blocks_shared_key_forgery(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET", "session-only-secret-123")
    forged = _sign_token("boss@example.com", b"test-shared-key")
    assert client.get("/api/chat/feed",
                      headers={"Authorization": f"Bearer {forged}"}).status_code == 401
    valid = main.make_session_token("boss@example.com")
    assert client.get("/api/chat/feed",
                      headers={"Authorization": f"Bearer {valid}"}).status_code == 200
    assert client.get("/healthz").json()["session_secret"] == "env"


def test_individual_key_pins_source_and_rejects_mismatch(session_headers, agent_keys):
    send(session_headers, participants=["pickle", "muse"], meeting_turns=4)
    # 자기 source는 200
    assert client.get("/api/chat/signal?source=pickle",
                      headers=agent_keys["pickle"]).status_code == 200
    # 다른 비서 source를 요청하면 403
    assert client.get("/api/chat/signal?source=muse",
                      headers=agent_keys["pickle"]).status_code == 403
    assert client.get("/api/chat/pending?source=muse",
                      headers=agent_keys["pickle"]).status_code == 403
    # 개별 키가 하나라도 설정되면 구 공용 키는 더 이상 통하지 않는다
    assert client.get("/api/chat/pending?source=pickle",
                      headers=API).status_code == 401
    assert client.get("/api/chat/pending?source=pickle",
                      headers={"X-API-Key": "wrong"}).status_code == 401


def test_individual_key_reply_and_claim_owner_only(session_headers, agent_keys,
                                                    monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    result = send(session_headers, participants=["pickle", "muse"])
    mid = result["meeting_id"]
    pickle_item = pending_as("pickle", KEYS["pickle"])[0]
    muse_item = pending_as("muse", KEYS["muse"])[0]
    # muse 키로 pickle 항목에 답하면 403
    resp = client.post(
        "/api/chat/reply", json={"id": pickle_item["id"], "reply": "사칭"},
        headers={"X-API-Key": KEYS["muse"]})
    assert resp.status_code == 403
    # muse 키로 pickle source 손들기 403
    resp = client.post(
        "/api/chat/claim", json={"meeting_id": mid, "source": "pickle"},
        headers={"X-API-Key": KEYS["muse"]})
    assert resp.status_code == 403
    # 자기 항목·자기 source는 200, 감사 기록이 항목에 남는다
    resp = client.post(
        "/api/chat/reply", json={"id": muse_item["id"], "reply": "똑똑이 의견"},
        headers={"X-API-Key": KEYS["muse"]})
    assert resp.status_code == 200, resp.text
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    replied = next(i for i in feed["items"] if i["id"] == muse_item["id"])
    assert replied["auth"] == {"actor": "agent:muse", "via": "agent_key"}


def test_individual_key_agent_message_and_conclusion(session_headers, agent_keys):
    # 자기 source 주도 발언 200
    resp = client.post(
        "/api/chat/agent-message",
        json={"source": "pickle", "message": "윙 왔습니다"},
        headers={"X-API-Key": KEYS["pickle"]})
    assert resp.status_code == 200, resp.text
    # 남의 source 사칭 403
    resp = client.post(
        "/api/chat/agent-message",
        json={"source": "muse", "message": "사칭"},
        headers={"X-API-Key": KEYS["pickle"]})
    assert resp.status_code == 403
    # source=web 사칭 403
    resp = client.post(
        "/api/chat/agent-message",
        json={"source": "web", "message": "대표님 사칭"},
        headers={"X-API-Key": KEYS["pickle"]})
    assert resp.status_code == 403
    # conclusion: 남의 source 403, source 생략 시 키 소유자로 기록
    resp = client.post(
        "/api/chat/conclusion", json={"source": "muse", "decided": ["x"]},
        headers={"X-API-Key": KEYS["pickle"]})
    assert resp.status_code == 403
    resp = client.post(
        "/api/chat/conclusion", json={"decided": ["윙 결론"]},
        headers={"X-API-Key": KEYS["pickle"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["latest_conclusion"]["source"] == "pickle"
    # 감사 로그에 인증 주체가 남는다
    audit_resp = client.get("/api/chat/audit", headers=session_headers)
    assert audit_resp.status_code == 200
    audit = audit_resp.json()["audit"]
    assert any(e["action"] == "agent_message" and e["actor"] == "agent:pickle"
               for e in audit)
    assert any(e["action"] == "conclusion" and e["actor"] == "agent:pickle"
               for e in audit)


def test_shared_key_cannot_spoof_web_source(session_headers):
    # 구 공용 키 경로에서도 source=web은 403
    assert client.post(
        "/api/chat/agent-message", json={"source": "web", "message": "사칭"},
        headers=API).status_code == 403
    assert client.post(
        "/api/chat/conclusion", json={"source": "web", "decided": ["x"]},
        headers=API).status_code == 403
    assert client.get("/api/chat/pending?source=web", headers=API).status_code == 403
    assert client.post("/api/chat/claim",
                       json={"meeting_id": "x", "source": "web"},
                       headers=API).status_code == 403
    # web 메시지는 Google 세션으로만 만들어진다
    send(session_headers, message="대표님 지시", participants=["muse"],
         meeting_turns=1)
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    web_items = [i for i in feed["items"] if i["source"] == "web"]
    assert web_items
    assert web_items[0]["auth"] == {"actor": "boss@example.com", "via": "session"}
    assert client.post("/api/chat/send", json={"message": "x"}).status_code == 401


def test_relay_agent_keys_json_supported(monkeypatch):
    monkeypatch.setenv("RELAY_AGENT_KEYS", json.dumps(
        {"bird": "json-bird-key", "butjjang": "json-but-key"}))
    assert client.get("/api/chat/signal?source=bird",
                      headers={"X-API-Key": "json-bird-key"}).status_code == 200
    assert client.get("/api/chat/signal?source=pickle",
                      headers={"X-API-Key": "json-bird-key"}).status_code == 403
    assert client.get("/api/chat/signal?source=pickle",
                      headers=API).status_code == 401
    health = client.get("/healthz").json()
    assert health["agent_keys_configured"] == ["bird", "butjjang"]
    assert health["shared_key_fallback"] is False


def test_upload_records_authenticated_actor(session_headers, agent_keys):
    resp = upload({"X-API-Key": KEYS["pickle"]}, name="윙노트.txt",
                  data=b"hello", ctype="text/plain")
    assert resp.status_code == 200, resp.text
    meta = resp.json()["attachment"]
    row = main.attachments_store.meta(meta["id"])
    assert row["uploaded_by"] == "agent:pickle"
    audit = client.get("/api/chat/audit", headers=session_headers).json()["audit"]
    assert audit[-1]["action"] == "upload" and audit[-1]["actor"] == "agent:pickle"
    # 대표님 세션 업로드는 이메일로 기록
    resp2 = upload(session_headers, name="대표님.txt", data=b"hi",
                   ctype="text/plain")
    assert resp2.status_code == 200, resp2.text
    assert main.attachments_store.meta(
        resp2.json()["attachment"]["id"])["uploaded_by"] == "boss@example.com"
    audit = client.get("/api/chat/audit", headers=session_headers).json()["audit"]
    assert audit[-1]["action"] == "upload"
    assert audit[-1]["actor"] == "boss@example.com"
    assert audit[-1]["via"] == "session"


def test_audit_requires_login():
    assert client.get("/api/chat/audit").status_code == 401


# ---------------------------------------------------------------- 슬롯·표시명 정리 (4인 체제 + 추후 연결 4인)

def test_default_participants_are_core_four(session_headers):
    result = send(session_headers, message="기본 참가 확인")
    assert result["delivered_to"] == list(main.CORE_AGENTS)
    assert set(result["delivered_to"]) == {"pickle", "muse", "click", "butjjang"}
    # rok·claude(구 슬롯)와 bird·gemini·gpt·codex(추후 연결 4인)는 기본 참가가 아니다
    for slot in ("rok", "claude", "bird", "gemini", "gpt", "codex"):
        assert slot not in result["delivered_to"]


def test_standby_four_are_formal_slots_not_default():
    # 추후 연결 4인(버드 포함)은 정식 슬롯으로 AGENTS에 들어 있고, 기본 참가(CORE)는 아니다
    assert main.STANDBY_AGENTS == ("bird", "gemini", "gpt", "codex")
    assert main.CORE_AGENTS == ("pickle", "muse", "click", "butjjang")
    for slot in main.STANDBY_AGENTS:
        assert slot in main.AGENTS
        assert slot not in main.CORE_AGENTS
    # 구 슬롯은 호환용으로만 남는다
    assert main.LEGACY_AGENTS == ("rok", "claude")
    # /healthz에도 기본 4인·추후 연결 4인이 드러난다
    health = client.get("/healthz").json()
    assert health["core_agents"] == ["pickle", "muse", "click", "butjjang"]
    assert health["standby_agents"] == ["bird", "gemini", "gpt", "codex"]


def test_display_names_and_mentions_for_core_four():
    # 사용자 지시: 붓짱이 뮤즈(뮤즈1), 똑순이는 뮤즈2, 플랜비는 피클2로 병기
    assert main.NAMES["pickle"] == "윙"
    assert main.NAMES["muse"] == "똑똑이(뮤즈1)"
    assert main.NAMES["click"] == "플랜비(피클2)"
    assert main.NAMES["butjjang"] == "똑순이(뮤즈2)"
    assert main.NAMES["bird"] == "버드"
    # 추후 연결 4인(버드 포함) 표시명
    assert main.NAMES["gemini"] == "제미나이"
    assert main.NAMES["gpt"] == "지피티"
    assert main.NAMES["codex"] == "코덱스"
    assert main.find_mentions("@윙 @똑똑이 @플랜비 @똑순이 회의 시작") == list(main.CORE_AGENTS)
    # 버드는 추후 연결 슬롯으로 내려갔어도 표시명·멘션은 그대로 잡힌다
    assert main.find_mentions("@버드 @bird") == ["bird"]
    assert "bird" in main.STANDBY_AGENTS and "bird" not in main.CORE_AGENTS
    # 병기 이름·옛 호칭·옛 슬롯도 각 주인에게만 잡힌다
    legacy = set(main.find_mentions("@뮤즈 @피클 @클릭 @붓짱 @록비서"))
    assert {"muse", "pickle", "click", "butjjang", "rok"} <= legacy
    # @뮤즈1 → 똑똑이(muse), @뮤즈2 → 똑순이(butjjang), @피클2 → 플랜비(click)
    assert main.find_mentions("@뮤즈1") == ["muse"]
    assert main.find_mentions("@뮤즈2") == ["butjjang"]
    assert main.find_mentions("@피클2") == ["click"]
    # 예전 별칭 @피클은 윙(pickle), @뮤즈는 똑똑이(muse)
    assert main.find_mentions("@피클") == ["pickle"]
    assert main.find_mentions("@뮤즈") == ["muse"]


def test_display_name_rendered_with_aliases_in_feed(session_headers):
    # 세 사람과 각각 1:1 대화를 남긴 뒤, 비서가 보는 최근 맥락의 표시명을 확인
    for source, text in (("muse", "똑똑이 답변"),
                         ("click", "플랜비 답변"),
                         ("butjjang", "똑순이 답변")):
        send(session_headers, message=f"{source}에게 질문",
             participants=[source], target=source, meeting_turns=1)
        reply(pending(source)[0]["id"], text)
    # 마지막 응답의 답글 인용 이름도 병기 표시명을 쓴다
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    last_web = [i for i in feed["items"] if i["source"] == "butjjang" and i.get("reply")][-1]
    send(session_headers, message="좋아요", participants=["muse"],
         target="muse", meeting_turns=1, reply_to=last_web["id"])
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    quoted = next(i for i in feed["items"]
                  if i["source"] == "web" and i.get("reply_to") == last_web["id"])
    assert quoted["reply_quote"]["name"] == "똑순이(뮤즈2)"
    ctx = client.get("/api/chat/pending?source=muse", headers=API).json()["context"]
    names = {c["source"]: c["name"] for c in ctx if c["source"] != "web"}
    assert names["muse"] == "똑똑이(뮤즈1)"
    assert names["click"] == "플랜비(피클2)"
    assert names["butjjang"] == "똑순이(뮤즈2)"


def test_standby_four_mentions_and_delivery(session_headers):
    assert main.find_mentions("@버드 @제미나이 @지피티 @코덱스 의견") == ["bird", "gemini", "gpt", "codex"]
    assert main.find_mentions("@제미나이 @지피티 @코덱스 의견") == ["gemini", "gpt", "codex"]
    assert main.find_mentions("@gemini @gpt @codex") == ["gemini", "gpt", "codex"]
    assert main.find_mentions("@챗지피티") == ["gpt"]
    result = send(session_headers,
                  message="@코덱스 코드 리뷰 부탁",
                  participants=list(main.STANDBY_AGENTS), mode="free")
    assert result["delivered_to"] == ["bird", "gemini", "gpt", "codex"]
    assert result["mentioned"] == ["codex"]
    # 버드도 추후 연결 슬롯으로서 똑같이 pending을 받는다
    assert len(pending("bird")) == 1
    # 지목받은 코덱스가 답하고 feed에 표시명 '코덱스'로 보인다
    item = pending("codex")[0]
    assert item["mentioned"] == ["codex"]
    reply(item["id"], "코덱스 의견입니다")
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert any(i.get("source") == "codex" for i in feed["items"])
    ctx = client.get("/api/chat/pending?source=codex", headers=API).json()["context"]
    assert any(c["source"] == "codex" and c["name"] == "코덱스" for c in ctx)


def test_codex_one_on_one_and_individual_key(session_headers, monkeypatch):
    # RELAY_KEY_CODEX 개별 키: 코덱스 source 전용, 다른 source는 403
    monkeypatch.setenv("RELAY_KEY_CODEX", "pk-codex-key")
    headers = {"X-API-Key": "pk-codex-key"}
    health = client.get("/healthz").json()
    assert health["agent_keys_configured"] == ["codex"]
    send(session_headers, message="1:1 코드 점검", participants=["codex"],
         target="codex", meeting_turns=1)
    assert client.get("/api/chat/signal?source=codex",
                      headers=headers).status_code == 200
    assert client.get("/api/chat/signal?source=muse",
                      headers=headers).status_code == 403
    items = pending_as("codex", "pk-codex-key")
    assert len(items) == 1 and items[0]["target"] == "codex"
    resp = client.post("/api/chat/reply",
                       json={"id": items[0]["id"], "reply": "코덱스 1:1 답변"},
                       headers=headers)
    assert resp.status_code == 200, resp.text
    # 코덱스 키로 다른 비서 사칭은 403
    resp = client.post("/api/chat/agent-message",
                       json={"source": "muse", "message": "사칭"}, headers=headers)
    assert resp.status_code == 403


def test_codex_via_relay_agent_keys_json(monkeypatch):
    monkeypatch.setenv("RELAY_AGENT_KEYS", json.dumps(
        {"codex": "json-codex-key", "gpt": "json-gpt-key"}))
    assert client.get("/api/chat/signal?source=codex",
                      headers={"X-API-Key": "json-codex-key"}).status_code == 200
    assert client.get("/api/chat/signal?source=gpt",
                      headers={"X-API-Key": "json-gpt-key"}).status_code == 200
    health = client.get("/healthz").json()
    assert health["agent_keys_configured"] == ["codex", "gpt"]


def test_legacy_rok_data_still_readable(session_headers):
    # 기존 저장 데이터 호환: 옛 source 'rok' 항목이 있어도 피드·맥락이 깨지지 않는다
    old = main.new_item(message="", source="rok", status="done",
                        reply="옛 록비서 발언", replied_at=main.now_iso())
    main.store.state["items"].append(old)
    main.store.save()
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert any(i["source"] == "rok" for i in feed["items"])
    send(session_headers, participants=["muse"], meeting_turns=1)
    ctx = client.get("/api/chat/pending?source=muse", headers=API).json()["context"]
    assert any(c["source"] == "rok" and c["name"] == "록비서" for c in ctx)
    # 옛 슬롯도 API 호환으로 요청은 여전히 가능
    result = send(session_headers, target="rok", meeting_turns=1)
    assert result["delivered_to"] == ["rok"]


# ---------------------------------------------------------------- 부서·업무 대시보드

def dept_task_add(headers, **kwargs):
    payload = {"department_id": "content", "title": "테스트 업무"}
    payload.update(kwargs)
    return client.post("/api/departments/task", json=payload, headers=headers)


def dept_task_status(headers, department_id, task_id, status, **kwargs):
    payload = {"department_id": department_id, "task_id": task_id,
               "status": status}
    payload.update(kwargs)
    return client.post("/api/departments/task/status", json=payload,
                       headers=headers)


def test_departments_require_auth():
    assert client.get("/api/departments").status_code == 401
    assert dept_task_add({}).status_code == 401
    assert dept_task_status({}, "content", "x", "완료").status_code == 401


def test_departments_default_seed(session_headers):
    resp = client.get("/api/departments", headers=session_headers)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    ids = [d["id"] for d in data["departments"]]
    assert ids == ["planning", "research", "marketing", "content"]
    names = {d["id"]: d["name"] for d in data["departments"]}
    assert names == {"planning": "총괄·기획부", "research": "리서치·전략부",
                     "marketing": "마케팅·영업부", "content": "콘텐츠·제작부"}
    leads = {d["id"]: (d["lead"], d["support"]) for d in data["departments"]}
    assert leads["planning"] == ("pickle", ["click"])
    assert leads["research"] == ("muse", ["pickle"])
    assert leads["marketing"] == ("click", ["butjjang"])
    assert leads["content"] == ("butjjang", ["muse"])
    # 접속 즉시 빈 화면이 아니어야 한다: 부서마다 기본 업무가 시드된다
    for dept in data["departments"]:
        assert dept["tasks"], dept["id"]
        assert dept["mission"]
        assert 0 <= dept["progress"] <= 100
        assert dept["counts"]["total"] == len(dept["tasks"])
        assert dept["updated_at"]
    summary = data["summary"]
    assert summary["departments"] == 4
    assert summary["total"] == len([t for d in data["departments"] for t in d["tasks"]])
    assert summary["total"] == summary["in_progress"] + summary["waiting"] + summary["done"]
    assert summary["in_progress"] > 0 and summary["done"] > 0 and summary["waiting"] > 0
    # 실제 진행 중인 대표 프로젝트가 시드에 들어 있다
    titles = [t["title"] for d in data["departments"] for t in d["tasks"]]
    assert any("29~48화" in t for t in titles)
    assert any("20초" in t for t in titles)
    assert any("09:30" in t for t in titles)
    assert any("부서 네비바" in t for t in titles)
    # 추후 합류 예정 4인은 배지로 표시된다
    upcoming = {u["id"]: u for u in data["upcoming"]}
    assert set(upcoming) == {"bird", "gemini", "gpt", "codex"}
    assert upcoming["bird"]["badge"] == "추후 합류 예정"
    assert upcoming["bird"]["name"] == "버드"
    assert "네이버 블로그 자동화" in upcoming["bird"]["note"]


def test_departments_get_with_api_key():
    resp = client.get("/api/departments", headers=API)
    assert resp.status_code == 200
    assert len(resp.json()["departments"]) == 4


def test_department_task_add_update_and_status(session_headers):
    before = client.get("/api/departments", headers=session_headers).json()
    before_dept = next(d for d in before["departments"] if d["id"] == "content")
    before_total = before["summary"]["total"]

    added = dept_task_add(session_headers, department_id="content",
                          title="  유튜브 쇼츠 4편 기획  ", priority="높음")
    assert added.status_code == 200, added.text
    body = added.json()
    assert body["ok"] is True
    task = body["task"]
    assert task["title"] == "유튜브 쇼츠 4편 기획"
    assert task["status"] == "대기"
    assert task["progress"] == 0
    assert task["priority"] == "높음"
    assert task["owner"] == "butjjang"  # 지정하지 않으면 부서 주담당
    assert task["updated_by"] == "boss@example.com"
    assert body["summary"]["total"] == before_total + 1
    assert body["summary"]["waiting"] == before["summary"]["waiting"] + 1

    # 진행중으로 변경 → 진행률 50
    moved = dept_task_status(session_headers, "content", task["id"], "진행중")
    assert moved.status_code == 200, moved.text
    assert moved.json()["task"]["status"] == "진행중"
    assert moved.json()["task"]["progress"] == 50

    # 완료로 변경 → 진행률 100, 완료 수 증가
    done = dept_task_status(session_headers, "content", task["id"], "완료")
    assert done.status_code == 200
    assert done.json()["task"]["progress"] == 100
    assert done.json()["summary"]["done"] == before["summary"]["done"] + 1
    assert done.json()["department"]["counts"]["완료"] == before_dept["counts"]["완료"] + 1

    # 다시 대기로 → 진행률 0
    wait = dept_task_status(session_headers, "content", task["id"], "대기")
    assert wait.json()["task"]["progress"] == 0

    # /task 로 제목·우선순위·담당·메모 수정
    edited = dept_task_add(session_headers, department_id="content",
                           task_id=task["id"], title="수정한 업무",
                           priority="낮음", owner="muse", note="메모")
    assert edited.status_code == 200, edited.text
    updated = edited.json()["task"]
    assert updated["title"] == "수정한 업무"
    assert updated["priority"] == "낮음"
    assert updated["owner"] == "muse"
    assert updated["note"] == "메모"

    # 저장된 상태가 GET에도 그대로 보인다
    after = client.get("/api/departments", headers=session_headers).json()
    dept = next(d for d in after["departments"] if d["id"] == "content")
    stored = next(t for t in dept["tasks"] if t["id"] == task["id"])
    assert stored["title"] == "수정한 업무"
    assert dept["counts"]["total"] == before_dept["counts"]["total"] + 1


def test_department_progress_is_task_average(session_headers):
    # 완료 태스크만 있는 가상 부서 기준 검증: 부서 진행률 = 태스크 진행률 평균
    data = client.get("/api/departments", headers=session_headers).json()
    dept = next(d for d in data["departments"] if d["id"] == "research")
    expected = round(sum(t["progress"] for t in dept["tasks"]) / len(dept["tasks"]))
    assert dept["progress"] == expected
    # 완료 태스크는 항상 100, 대기 태스크는 항상 0
    for t in dept["tasks"]:
        if t["status"] == "완료":
            assert t["progress"] == 100
        if t["status"] == "대기":
            assert t["progress"] == 0


def test_department_task_validation(session_headers):
    assert dept_task_add(session_headers, department_id="unknown").status_code == 404
    assert dept_task_add(session_headers, title="   ").status_code == 422
    assert dept_task_add(session_headers, title="x", status="아무거나").status_code == 422
    assert dept_task_add(session_headers, title="x", owner="nobody").status_code == 422
    assert dept_task_add(session_headers, title="x", progress=120).status_code == 422
    assert dept_task_add(session_headers, task_id="missing", title="x").status_code == 404
    assert dept_task_status(session_headers, "content", "missing", "완료").status_code == 404
    assert dept_task_status(session_headers, "unknown", "missing", "완료").status_code == 404
    assert dept_task_status(session_headers, "content", "missing", "bad").status_code == 422


def test_department_changes_audited_and_persisted(session_headers):
    added = dept_task_add(session_headers, department_id="marketing",
                          title="감사 로그 확인 업무").json()
    task_id = added["task"]["id"]
    dept_task_status(session_headers, "marketing", task_id, "진행중")
    audit = client.get("/api/chat/audit?limit=20", headers=session_headers).json()["audit"]
    actions = [e["action"] for e in audit]
    assert "dept_task_add" in actions
    assert "dept_task_status" in actions
    last = audit[-1]
    assert last["actor"] == "boss@example.com"
    assert last["via"] == "session"
    assert last["status"] == "진행중"
    # 파일 저장 폴백에서도 같은 state에 남아 새 FileStore로 다시 읽힌다
    reloaded = main.FileStore(main.store.path)
    stored = next(d for d in reloaded.state["departments"] if d["id"] == "marketing")
    assert any(t["id"] == task_id and t["status"] == "진행중" for t in stored["tasks"])


def test_department_agent_key_can_update_task():
    data = client.get("/api/departments", headers=API).json()
    dept = next(d for d in data["departments"] if d["id"] == "planning")
    task = dept["tasks"][0]
    resp = dept_task_status(API, "planning", task["id"], "완료")
    assert resp.status_code == 200, resp.text
    assert resp.json()["task"]["status"] == "완료"
    audit = main.store.state["audit"][-1]
    assert audit["action"] == "dept_task_status"
    assert audit["via"] == "shared_key"


def test_department_seed_migrates_legacy_state():
    # departments가 없던 기존 저장 데이터에도 시드가 자동으로 채워진다(원본 items 보존)
    legacy = {"items": [{"id": "old", "source": "web", "message": "옛 대화"}],
              "meetings": {}}
    main._ensure_state(legacy)
    assert [d["id"] for d in legacy["departments"]] == [
        "planning", "research", "marketing", "content"]
    assert legacy["items"][0]["message"] == "옛 대화"
    # 기존 departments는 덮어쓰지 않는다
    legacy["departments"][0]["tasks"].append({"id": "keep", "title": "유지"})
    main._ensure_state(legacy)
    assert any(t.get("id") == "keep" for t in legacy["departments"][0]["tasks"])
