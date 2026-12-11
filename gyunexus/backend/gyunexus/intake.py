"""대화로 하는 업무 지시: GYUVIS가 팀(AI 직원) 현황을 알고, 업무 지시를 받으면 직원 업무로 바로 등록한다.

LLM은 업무 초안(JSON)만 쓴다. 직원·도구·주기·비용·권한은 코드가 검증하고 기존 WorkerService 경로로만 등록한다.
새 직원은 항상 읽기 전용으로 만들고, 기존 직원의 권한·허용 도구는 대화로 넓히지 않는다.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from .activity import Activity
from .config import Settings
from .db import Database
from .events import EventBus
from .llm import LLMError, LLMGateway
from .models import Agent, Approval, Conversation, Message, Worker, WorkerRun, WorkerTask, row_dict, utcnow
from .workers import TEMPLATES, WorkerError, WorkerService

logger = logging.getLogger("gyunexus")

# 업무 지시처럼 보이는 말만 LLM 초안 단계로 보낸다(잡담·질문에는 추가 호출이 없다). 애매하면 LLM이 none 으로 돌려보낸다.
INSTRUCTION_RE = re.compile(
    r"(매일|매주|매달|매월|평일마다|주말마다|\d+\s*(분|시간|일)\s*마다|아침마다|저녁마다|밤마다|정기적|주기적|"
    r"시켜|맡겨|맡길|배정|업무\s*(로|를)?\s*(등록|추가|만들)|등록해|담당\s*(한테|에게)|직원\s*(한테|에게)|한테\s*.{0,30}(하라고|해\s*달라고))"
)
WEEKDAYS = "월화수목금토일"
NEWS_TEMPLATE = next(t for t in TEMPLATES if t["id"] == "news-researcher")
MAX_TASK_COST = 0.1  # 대화로 등록하는 업무 1회 실행의 비용 상한(USD). 더 큰 상한은 직원 화면에서 직접 정한다

INTAKE_SYSTEM = """당신은 GyuNexus의 업무 접수 담당입니다. 사용자의 말이 AI 직원에게 일을 맡기는 '업무 지시'인지 판단하고, 맞으면 업무 초안을 만듭니다.
- action:
  none: 업무 지시가 아님(질문, 잡담, 상태·결과 문의, 날씨를 지금 물어보는 것 등). 애매하면 none.
  clarify: 업무 지시는 맞지만 무엇을 해야 하는지 알 수 없음. question에 짧은 질문 하나.
  register: 등록할 수 있음.
- 담당: [직원 목록]에서 맞는 직원이 있으면 worker_id. 없으면 new_worker(name은 'OO 담당'처럼 짧게, allowed_tools는 [새 직원이 쓸 수 있는 도구]에서만).
- tools: 그 직원의 허용 도구 안에서 업무에 꼭 필요한 것만. 도구가 필요 없으면 [].
- schedule: {"type":"manual"} | {"type":"daily","time":"HH:MM"} | {"type":"weekly","weekday":0~6(월=0),"time":"HH:MM"} | {"type":"interval","minutes":정수}
  사용자가 시각을 말하지 않고 '매일'만 말하면 daily에 적당한 시각을 고르고 reply에 그 시각을 밝힙니다. 주기를 말하지 않으면 manual.
- instructions: 직원이 따를 구체적 단계(3~6줄). 자료나 도구 결과에 없는 내용은 지어내지 말라는 지시를 포함합니다.
- completion_criteria: 결과물에서 확인할 수 있는 문장 2~4개. required_sections: 결과물에 들어갈 '## 제목' 2~5개.
- requires_materials: 사용자가 직접 줘야 하는 자료(개발 기록, 문서 등)가 없으면 할 수 없는 업무면 true.
- news_report: 최신 뉴스를 수집해 보고서로 만드는 업무면 true.
- run_now: 사용자가 '지금 한 번 해봐'처럼 즉시 실행을 요청했을 때만 true.
- reply: 사용자에게 할 말 1~2문장(무엇을 누가 언제 하는지). 등록 자체는 시스템이 하므로 "등록할게요/등록했어요" 정도로만.
JSON만 출력:
{"action":"register","question":"","worker_id":null,"new_worker":{"name":"","role":"","description":"","allowed_tools":[]},
 "task":{"title":"","instructions":"","completion_criteria":[""],"required_sections":["## "],"tools":[],"schedule":{"type":"manual"},
 "requires_materials":false,"news_report":false},"run_now":false,"reply":""}"""


def _list(v) -> list:
    return v if isinstance(v, list) else []


class TaskIntake:
    def __init__(self, settings: Settings, db: Database, llm: LLMGateway, workers: WorkerService, bus: EventBus, activity: Activity):
        self.settings, self.db, self.llm, self.workers, self.bus, self.activity = settings, db, llm, workers, bus, activity
        self.tz = ZoneInfo(settings.timezone)

    # ------------------------------------------------------------ 팀 현황(대화 프롬프트용, DB 사실만)

    def schedule_label(self, t: WorkerTask) -> str:
        if t.mode != "scheduled" or not t.interval_minutes:
            return "수동(필요할 때 실행)"
        nxt = t.next_run_at.replace(tzinfo=timezone.utc).astimezone(self.tz) if t.next_run_at else None
        m = t.interval_minutes
        if m == 1440 and nxt:
            base = f"매일 {nxt:%H:%M}"
        elif m == 10080 and nxt:
            base = f"매주 {WEEKDAYS[nxt.weekday()]}요일 {nxt:%H:%M}"
        elif m % 60 == 0:
            base = f"{m // 60}시간마다"
        else:
            base = f"{m}분마다"
        return base + (f" (다음 {nxt:%m/%d %H:%M})" if nxt else "")

    def team_snapshot(self) -> str:
        with self.db.session() as s:
            workers = list(s.scalars(select(Worker).order_by(Worker.id)))
            tasks = list(s.scalars(select(WorkerTask).order_by(WorkerTask.id)))
            last_runs = {}
            for r in s.scalars(select(WorkerRun).order_by(WorkerRun.id.desc()).limit(200)):
                last_runs.setdefault(r.task_id, r)
            pending = s.scalar(select(func.count()).select_from(Approval).where(Approval.status == "pending")) or 0
            agents = list(s.scalars(select(Agent).order_by(Agent.id)))
        status_ko = {"pending": "대기", "running": "실행 중", "reviewing": "검토 중", "awaiting_approval": "승인 대기", "completed": "완료",
                     "failed": "실패", "cancelled": "취소", "rejected": "반려", "needs_input": "자료 필요"}
        perm_ko = {"read_only": "읽기 전용", "write_with_approval": "승인 후 쓰기", "developer": "개발자"}
        lines = []
        for w in workers:
            lines.append(f"- {w.name} ({w.role}; {perm_ko.get(w.permission_level, w.permission_level)}{'' if w.enabled else '; 비활성'}; "
                         f"도구 {', '.join(w.allowed_tools) or '없음'})")
            mine = [t for t in tasks if t.worker_id == w.id]
            for t in mine:
                r = last_runs.get(t.id)
                last = f"최근 실행 #{r.id} {status_ko.get(r.status, r.status)}" + (f"({r.error_kind})" if r.error_kind else "") if r else "아직 실행 안 함"
                lines.append(f"    · 업무 '{t.title}': {self.schedule_label(t)}, {'일시정지' if t.status == 'paused' else '활성'}, {last}")
            if not mine:
                lines.append("    · 배정된 업무 없음")
        team = "\n".join(lines) or "- (등록된 직원 없음)"
        tools = [f"{t.name}: {t.description[:50]}" for t in self.workers.tools.all() if self.workers.tool_status(t.name, "read_only")[0]]
        agent_line = ", ".join(f"{a.name}({a.role})" for a in agents) or "없음"
        return (
            "[우리 팀 현황] (DB에서 읽은 사실. 팀·직원·업무에 대한 질문에는 이것만 근거로 답하고, 없는 직원·업무·실행 결과를 지어내지 않는다)\n"
            f"AI 직원:\n{team}\n승인 대기: {pending}건\n토론 에이전트(토론 화면에서 주제를 주면 함께 토론): {agent_line}\n"
            "새 직원이 쓸 수 있는 도구: " + ("; ".join(tools) or "없음") + "\n"
            "사용자가 '○○한테 매일 9시에 ~ 시켜'처럼 말하면 이 대화에서 바로 업무로 등록된다(등록은 시스템이 하므로, 등록하지 않은 업무를 등록했다고 말하지 않는다). "
            "어떤 일을 맡길 수 있는지 물으면 위 도구로 할 수 있는 일을 예로 들어 설명한다."
        )

    # ------------------------------------------------------------ 업무 접수

    @staticmethod
    def wants(text: str) -> bool:
        t = text.strip()
        return t.startswith("/업무") or bool(INSTRUCTION_RE.search(t))

    def _catalog(self) -> str:
        with self.db.session() as s:
            workers = list(s.scalars(select(Worker).order_by(Worker.id)))
            tasks = list(s.scalars(select(WorkerTask)))
        ws = "\n".join(
            f"- worker_id={w.id} {w.name} ({w.role}; 권한 {w.permission_level}{'' if w.enabled else '; 비활성'}; 허용 도구 {w.allowed_tools}; "
            f"기존 업무 {[t.title for t in tasks if t.worker_id == w.id]})" for w in workers) or "(없음)"
        tools = "\n".join(f"- {t.name}: {t.description[:80]}" for t in self.workers.tools.all() if self.workers.tool_status(t.name, "read_only")[0])
        now = datetime.now(self.tz)
        return f"지금: {now:%Y-%m-%d %H:%M} ({WEEKDAYS[now.weekday()]}요일)\n[직원 목록]\n{ws}\n[새 직원이 쓸 수 있는 도구]\n{tools or '(없음)'}"

    def _history(self, conversation_id: int | None, n: int = 6) -> list[dict]:
        if not conversation_id:
            return []
        with self.db.session() as s:
            rows = list(s.scalars(select(Message).where(Message.conversation_id == conversation_id).order_by(Message.id.desc()).limit(n)))[::-1]
        return [{"role": m.role, "content": m.content[:800]} for m in rows]

    async def handle(self, text: str, conversation_id: int | None) -> dict | None:
        """업무 지시면 등록하고 대화 기록을 저장해 응답을 돌려준다. 업무 지시가 아니면 None(일반 대화로 넘긴다)."""
        if conversation_id is not None:
            with self.db.session() as s:
                if s.get(Conversation, conversation_id) is None:
                    raise KeyError(conversation_id)
        body = re.sub(r"^/업무\s*", "", text.strip())
        msgs = [{"role": "system", "content": INTAKE_SYSTEM}, {"role": "user", "content": self._catalog()},
                *self._history(conversation_id), {"role": "user", "content": body}]
        try:
            data, _ = await self.llm.json("task_intake", msgs, max_tokens=1500)
        except LLMError as e:
            self.activity.record("gyuvis", "intake.failed", level="warn", error=str(e))
            return None  # 접수 실패는 대화를 막지 않는다
        action = data.get("action")
        if action == "clarify" and str(data.get("question", "")).strip():
            self.activity.record("gyuvis", "intake.clarify")
            return self._save(conversation_id, text, str(data["question"]).strip(), {"kind": "task_intake", "state": "clarify"})
        if action != "register":
            return None
        try:
            result = await self._register(data)
        except WorkerError as e:
            self.activity.record("gyuvis", "intake.rejected", level="warn", error=str(e))
            return self._save(conversation_id, text, f"업무로 등록하지 못했어요. 아무것도 만들지 않았습니다.\n사유: {e}",
                              {"kind": "task_intake", "state": "error"})
        reply = (str(data.get("reply", "")).strip() or "업무로 등록했어요.") + "\n" + result["summary"]
        meta = {"kind": "task_registered", "worker_id": result["worker_id"], "task_id": result["task_id"], "created_worker": result["created_worker"],
                "run_id": result.get("run_id")}
        out = self._save(conversation_id, text, reply, meta)
        self.activity.record("gyuvis", "intake.registered", worker_id=result["worker_id"], task_id=result["task_id"],
                             created_worker=result["created_worker"], schedule=result["schedule"])
        return out

    # ------------------------------------------------------------ 검증·등록(코드)

    def _next_at(self, sched: dict) -> tuple[int | None, datetime | None, str]:
        """(interval_minutes, 첫 실행 UTC, 사람이 읽는 주기). manual 이면 (None, None, ...)."""
        kind = sched.get("type") if isinstance(sched, dict) else None
        now_local = self.workers.now().replace(tzinfo=timezone.utc).astimezone(self.tz)
        if kind in ("daily", "weekly"):
            m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(sched.get("time", "")).strip())
            if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
                raise WorkerError("validation", "실행 시각을 HH:MM 으로 알 수 없습니다")
            at = now_local.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
            if kind == "weekly":
                wd = sched.get("weekday")
                if not isinstance(wd, int) or isinstance(wd, bool) or not 0 <= wd <= 6:
                    raise WorkerError("validation", "요일을 알 수 없습니다")
                at += timedelta(days=(wd - at.weekday()) % 7)
                step, label = timedelta(days=7), f"매주 {WEEKDAYS[wd]}요일 {at:%H:%M}"
            else:
                step, label = timedelta(days=1), f"매일 {at:%H:%M}"
            if at <= now_local:
                at += step
            return int(step.total_seconds() // 60), at.astimezone(timezone.utc).replace(tzinfo=None), label
        if kind == "interval":
            mins = sched.get("minutes")
            if not isinstance(mins, int) or isinstance(mins, bool):
                raise WorkerError("validation", "반복 주기(분)를 알 수 없습니다")
            label = f"{mins // 60}시간마다" if mins % 60 == 0 else f"{mins}분마다"
            return mins, None, label  # 최소 주기 검사는 업무 검증이 한다
        return None, None, "수동(필요할 때 실행)"

    async def _register(self, data: dict) -> dict:
        task_in = data.get("task") if isinstance(data.get("task"), dict) else {}
        interval, first_at, sched_label = self._next_at(task_in.get("schedule") or {})
        news = bool(task_in.get("news_report"))
        notes: list[str] = []

        # 담당 직원: 기존 직원(권한·허용 도구는 그대로) 또는 새 읽기 전용 직원
        worker, created = None, False
        wid = data.get("worker_id")
        if isinstance(wid, int) and not isinstance(wid, bool):
            with self.db.session() as s:
                worker = s.get(Worker, wid)
        nw = data.get("new_worker") if isinstance(data.get("new_worker"), dict) else None
        if worker is None and nw and str(nw.get("name", "")).strip():
            with self.db.session() as s:  # 같은 이름의 직원이 이미 있으면 그 직원에게 배정한다
                worker = s.scalars(select(Worker).where(Worker.name == str(nw["name"]).strip()[:80])).first()
        if worker is None:
            if not nw:
                raise WorkerError("validation", "담당 직원을 정하지 못했습니다")
            wanted = [n for n in _list(nw.get("allowed_tools")) + _list(task_in.get("tools")) if isinstance(n, str)]
            allowed = [n for n in dict.fromkeys(wanted) if self.workers.tool_status(n, "read_only")[0]]
            dropped = [n for n in dict.fromkeys(wanted) if n not in allowed]
            if dropped:
                notes.append(f"읽기 전용 직원이 쓸 수 없는 도구는 뺐어요: {', '.join(dropped)}")
            worker = self.workers.create_worker({
                "name": str(nw.get("name", "")).strip()[:80], "role": str(nw.get("role", "")).strip()[:200] or "대화로 맡긴 업무 담당",
                "description": str(nw.get("description", ""))[:4000], "allowed_tools": allowed, "permission_level": "read_only",
                "max_cost_usd": MAX_TASK_COST,
            })
            created = True
        if not worker.enabled:
            raise WorkerError("disabled", f"직원 '{worker.name}'이(가) 비활성 상태입니다")

        tools = [n for n in dict.fromkeys(x for x in _list(task_in.get("tools")) if isinstance(x, str))]
        outside = [n for n in tools if n not in worker.allowed_tools]
        if outside:  # 대화로는 기존 직원의 허용 도구를 넓히지 않는다
            notes.append(f"'{worker.name}'에게 허용되지 않은 도구는 뺐어요(직원 화면에서 허용할 수 있어요): {', '.join(outside)}")
            tools = [n for n in tools if n in worker.allowed_tools]
        news = news and any(n in ("rss.fetch", "news.search") for n in tools)
        sections = [s.strip() for s in _list(task_in.get("required_sections")) if isinstance(s, str) and s.strip().startswith("## ") and len(s) <= 60][:5]
        criteria = [c.strip()[:300] for c in _list(task_in.get("completion_criteria")) if isinstance(c, str) and c.strip()][:4]
        task = {
            "title": str(task_in.get("title", "")).strip()[:200], "instructions": str(task_in.get("instructions", "")).strip()[:8000],
            "completion_criteria": criteria, "checks": {"min_chars": 300, **({"required_sections": sections} if sections else {})},
            "mode": "scheduled" if interval else "manual", "interval_minutes": interval, "tools": tools,
            "max_cost_usd": round(min(MAX_TASK_COST, worker.max_cost_usd), 4), "output_type": "markdown", "requires_approval": True,
            "requires_materials": bool(task_in.get("requires_materials")), "max_seconds": 180, "max_tool_calls": 4 if tools else 1,
        }
        if news:  # 뉴스 보고서는 코드가 URL·날짜·검증 상태를 기록하는 전용 파이프라인과 그 검사 기준을 쓴다
            nt = NEWS_TEMPLATE["task"]
            task |= {"report_kind": "news", "checks": dict(nt["checks"]), "completion_criteria": list(nt["completion_criteria"]),
                     "max_tool_calls": nt["max_tool_calls"], "tool_rounds": nt["tool_rounds"], "max_seconds": nt["max_seconds"],
                     "max_cost_usd": round(min(MAX_TASK_COST, worker.max_cost_usd, nt["max_cost_usd"]), 4)}
        try:
            t = self.workers.create_task(worker.id, task)
        except WorkerError:
            if created:  # 업무 등록에 실패하면 함께 만든 직원도 남기지 않는다
                self.workers.delete_worker(worker.id)
            raise
        if first_at is not None:
            with self.db.session() as s:
                s.get(WorkerTask, t.id).next_run_at = first_at
        run_id = None
        if data.get("run_now") is True:
            try:
                run_id = await self.workers.start(t.id, "manual")
            except WorkerError as e:
                notes.append(f"지금 실행은 하지 못했어요: {e}")
        lines = [f"· 담당: {worker.name}{' (새로 만든 읽기 전용 직원)' if created else ''}", f"· 업무: {t.title}", f"· 실행: {sched_label}",
                 f"· 도구: {', '.join(tools) or '없음'} · 1회 비용 상한 ${t.max_cost_usd:.2f} · 결과물은 승인 후 확정"]
        if t.requires_materials:
            lines.append("· 자료가 있어야 하는 업무예요. 직원 화면의 '입력 파일'에 자료를 올려 주세요")
        if run_id:
            lines.append(f"· 지금 한 번 실행을 시작했어요 (실행 #{run_id})")
        lines += [f"· {n}" for n in notes]
        return {"worker_id": worker.id, "task_id": t.id, "created_worker": created, "run_id": run_id, "schedule": sched_label, "summary": "\n".join(lines)}

    def _save(self, conversation_id: int | None, user_text: str, reply: str, meta: dict) -> dict:
        with self.db.session() as s:
            if conversation_id is None:
                conv = Conversation(title=user_text.strip()[:30])
                s.add(conv)
                s.flush()
                conversation_id = conv.id
            u = Message(conversation_id=conversation_id, role="user", content=user_text)
            r = Message(conversation_id=conversation_id, role="assistant", content=reply, meta=meta)
            s.add_all([u, r])
            s.get(Conversation, conversation_id).updated_at = utcnow()
            s.flush()
            return {"conversation_id": conversation_id, "user_message": row_dict(u), "reply": row_dict(r)}
