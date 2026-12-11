"""대화로 하는 업무 지시: 팀 현황 인지, 업무 지시 → 직원 업무 자동 등록, 등록 취소."""

from datetime import datetime

from conftest import wait_for
from test_workers import TERMINAL, mk, setup_ok, worker_body

from gyunexus.models import Worker, WorkerRun, WorkerTask

NOW = datetime(2026, 10, 23, 0, 0)  # UTC = 서울 09:00 (금)


def intake_plan(**kw):
    task = {"title": "AI 뉴스 아침 정리", "instructions": "위키에서 AI 관련 항목을 찾아 요약한다. 자료에 없는 내용은 지어내지 않는다.",
            "completion_criteria": ["항목마다 출처가 있다"], "required_sections": ["## 요약", "## 출처"],
            "tools": ["wiki.search"], "schedule": {"type": "daily", "time": "07:00"}, "requires_materials": False, "news_report": False}
    task |= kw.pop("task", {})
    return {"action": "register", "worker_id": None,
            "new_worker": {"name": "AI 소식 담당", "role": "AI 소식 정리", "description": "", "allowed_tools": ["wiki.search", "notes.write"]},
            "task": task, "run_now": False, "reply": "매일 아침 7시에 정리하도록 맡길게요."} | kw


def say(client, text, conversation_id=None):
    r = client.post("/api/chat", json={"message": text, "conversation_id": conversation_id})
    assert r.status_code == 200, r.text
    return r.json()


def test_instruction_registers_task_with_new_read_only_worker(client, provider):
    client.app_state.workers.now = lambda: NOW
    provider.overrides["task_intake"] = intake_plan()
    out = say(client, "매일 아침 7시에 AI 소식 정리 시켜줘")
    meta = out["reply"]["meta"]
    assert meta["kind"] == "task_registered" and meta["created_worker"] is True
    assert "AI 소식 담당" in out["reply"]["content"] and "매일 07:00" in out["reply"]["content"]
    assert "notes.write" in out["reply"]["content"]  # 쓰기 도구를 뺐다고 알린다
    assert "chat" not in provider.calls and "worker_draft" not in provider.calls  # 일반 대화·실행 없이 등록만
    with client.app_state.db.session() as s:
        w = s.get(Worker, meta["worker_id"])
        t = s.get(WorkerTask, meta["task_id"])
        assert w.permission_level == "read_only" and w.allowed_tools == ["wiki.search"]
        assert t.mode == "scheduled" and t.interval_minutes == 1440 and t.tools == ["wiki.search"]
        assert t.next_run_at == datetime(2026, 10, 23, 22, 0)  # 오늘 07:00(서울)은 지났으니 내일 07:00
        assert t.requires_approval is True and t.max_cost_usd <= 0.1
    # 기록은 대화에 남고, 다음 대화부터 GYUVIS가 이 업무를 안다
    say(client, "안녕", out["conversation_id"])
    assert "AI 소식 담당" in provider.last_chat_system and "AI 뉴스 아침 정리" in provider.last_chat_system
    assert "매일 07:00" in provider.last_chat_system


def test_existing_worker_tools_are_never_widened(client, provider):
    w = client.post("/api/workers", json=worker_body()).json()  # 허용 도구 없음
    provider.overrides["task_intake"] = intake_plan(worker_id=w["id"], new_worker=None, task={"schedule": {"type": "manual"}})
    out = say(client, "콘텐츠 담당한테 위키 정리 시켜")
    meta = out["reply"]["meta"]
    assert meta["worker_id"] == w["id"] and meta["created_worker"] is False
    assert "허용되지 않은 도구" in out["reply"]["content"]
    assert client.get(f"/api/workers/{w['id']}").json()["allowed_tools"] == []
    task = client.get(f"/api/workers/{w['id']}").json()["tasks"][0]
    assert task["tools"] == [] and task["mode"] == "manual"


def test_clarify_asks_back_and_creates_nothing(client, provider):
    provider.overrides["task_intake"] = {"action": "clarify", "question": "어떤 주제로 정리할까요?"}
    out = say(client, "매일 뭐 좀 정리하라고 직원한테 시켜")
    assert out["reply"]["content"] == "어떤 주제로 정리할까요?"
    assert client.get("/api/workers").json() == []


def test_not_an_instruction_falls_back_to_normal_chat(client, provider):
    out = say(client, "매일 운동하는 게 좋을까?")  # 키워드는 걸리지만 LLM이 none 으로 판단
    assert provider.calls.count("task_intake") == 1 and "chat" in provider.calls
    assert out["reply"]["content"] == "안녕하세요, 무엇을 도와드릴까요?"
    say(client, "너네 각자 뭐 하는지 말해봐")  # 업무 지시가 아닌 말은 접수 단계를 거치지 않는다
    assert provider.calls.count("task_intake") == 1
    assert "[우리 팀 현황]" in provider.last_chat_system and "등록된 직원 없음" in provider.last_chat_system


def test_invalid_draft_creates_nothing(client, provider):
    provider.overrides["task_intake"] = intake_plan(task={"title": ""})  # 제목 없는 업무는 검증에서 거부
    out = say(client, "매일 7시에 AI 소식 정리 시켜줘")
    assert out["reply"]["meta"] == {"kind": "task_intake", "state": "error"}
    assert client.get("/api/workers").json() == []  # 함께 만들던 직원도 남지 않는다


def test_undo_registration_removes_task_and_new_worker(client, provider):
    provider.overrides["task_intake"] = intake_plan()
    meta = say(client, "매일 아침 7시에 AI 소식 정리 시켜줘")["reply"]["meta"]
    r = client.delete(f"/api/workers/tasks/{meta['task_id']}", params={"remove_empty_worker": True})
    assert r.status_code == 200 and r.json()["worker_removed"] is True
    assert client.get("/api/workers").json() == []
    assert client.delete(f"/api/workers/tasks/{meta['task_id']}").status_code == 404


def test_task_with_history_cannot_be_deleted(client):
    _, t = mk(client)
    with client.app_state.db.session() as s:
        s.add(WorkerRun(task_id=t["id"], worker_id=t["worker_id"], status="failed", trigger="manual"))
    assert client.delete(f"/api/workers/tasks/{t['id']}").status_code == 409
    assert client.get(f"/api/workers/{t['worker_id']}").json()["tasks"]


def test_schedule_keeps_its_time_of_day(client, provider):
    setup_ok(provider)
    _, t = mk(client, tkw={"mode": "scheduled", "interval_minutes": 1440, "requires_approval": False})
    svc = client.app_state.workers
    with client.app_state.db.session() as s:
        s.get(WorkerTask, t["id"]).next_run_at = datetime(2026, 10, 20, 9, 0)  # 3일 전 18:00(서울) 슬롯
    svc.now = lambda: datetime(2026, 10, 23, 9, 0, 40)  # tick 이 40초 늦게 돌아도
    client.portal.call(svc.tick)
    with client.app_state.db.session() as s:
        assert s.get(WorkerTask, t["id"]).next_run_at == datetime(2026, 10, 24, 9, 0)  # 다음 슬롯은 정확히 내일 18:00
    runs = client.get("/api/workers/runs").json()
    assert len(runs) == 1  # 놓친 슬롯은 몰아서 실행하지 않는다
    wait_for(lambda: client.get(f"/api/workers/runs/{runs[0]['id']}").json()["status"] in TERMINAL)
