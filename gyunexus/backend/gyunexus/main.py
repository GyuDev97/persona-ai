import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .activity import Activity
from .agents.orchestrator import AgentOrchestrator
from .api import router
from .autonomy import AutonomyService
from .autonomy_api import router as autonomy_router
from .config import ROOT, Settings
from .context import ContextManager
from .conversation import ConversationEngine
from .db import Database
from .devtools import DevService
from .events import EventBus
from .intake import TaskIntake
from .llm import BudgetExceeded, LLMError, LLMGateway, LLMNotConfigured, LLMProvider, build_gateway
from .memory import MemoryManager
from .policy import Policy
from .projects_api import router as projects_router
from .proactive import ProactiveEngine
from .routing import ConversationRouter
from .scheduler import Scheduler
from .tools import ToolRegistry, build_registry
from .workers import WorkerService
from .workers_api import router as workers_router
from .workflows import WorkflowService
from .workflows_api import router as workflows_router

FRONTEND_DIST = ROOT / "frontend" / "dist"


@dataclass
class Services:
    settings: Settings
    db: Database
    bus: EventBus
    activity: Activity
    llm: LLMGateway
    tools: ToolRegistry
    policy: Policy
    memory: MemoryManager
    context: ContextManager
    conversation: ConversationEngine
    orchestrator: AgentOrchestrator
    proactive: ProactiveEngine
    scheduler: Scheduler
    workers: WorkerService
    workflows: WorkflowService
    autonomy: AutonomyService
    dev: DevService
    background: set = field(default_factory=set)
    intake: TaskIntake | None = None  # 대화로 하는 업무 지시(팀 현황 + 업무 등록)


def build_services(
    settings: Settings, provider: LLMProvider | None = None, http_transport: httpx.AsyncBaseTransport | None = None
) -> Services:
    db = Database(settings.db_url)
    bus = EventBus()
    activity = Activity(db, bus)
    llm = build_gateway(settings, db, provider)
    tools = build_registry(settings, http_transport)
    dev = DevService(settings, db, activity)
    dev.register(tools)  # project.* / code.* / terminal.run / git.* : 기존 Tool Registry 에 등록(프로젝트 권한은 도구가 직접 검사)
    policy = Policy(tools, db, bus, activity)
    memory = MemoryManager(db, llm, activity, settings.memory_top_k)
    context = ContextManager(db, settings)
    orchestrator = AgentOrchestrator(settings, db, llm, memory, policy, tools, bus, activity)
    router = ConversationRouter(db, llm, settings, activity)
    router.tools = tools  # 사전에 없는 지명(산·전망대 등)은 geo.search 로 좌표를 찾는다
    conversation = ConversationEngine(
        db, llm, memory, context, policy, router, bus, activity, settings, on_new_memories=orchestrator.on_new_memories
    )
    proactive = ProactiveEngine(settings, db, llm, memory, context, policy, conversation, activity)
    conversation.proactive_hook = proactive.on_user_message
    workers = WorkerService(settings, db, llm, policy, tools, bus, activity)
    workers.notifier = proactive.on_worker_event  # 직원 업무 결과를 GYUVIS가 알린다
    workers.dev = dev
    proactive.workers = workers
    workflows = WorkflowService(settings, db, llm, workers, bus, activity)
    autonomy = AutonomyService(settings, db, workflows, workers, policy, bus, activity)
    proactive.on_delivered = autonomy.on_proactive  # 능동 제안 전달을 상시 자율 운영의 트리거로 쓴다
    scheduler = Scheduler(settings, db, llm, orchestrator, proactive, activity, workers, workflows, autonomy)
    intake = TaskIntake(settings, db, llm, workers, bus, activity)
    conversation.team_context = intake.team_snapshot  # GYUVIS가 직원·업무 현황을 알고 대화한다
    return Services(
        settings, db, bus, activity, llm, tools, policy, memory, context, conversation, orchestrator, proactive, scheduler, workers, workflows, autonomy, dev,
        intake=intake,
    )


def create_app(
    settings: Settings | None = None,
    provider: LLMProvider | None = None,
    run_scheduler: bool = True,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = settings or Settings()
    svc = build_services(settings, provider, http_transport)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        svc.db.create_all()
        svc.orchestrator.register_agents()
        svc.orchestrator.recover()  # 진행 중(의견 대기 포함)이던 토론은 이어갈 수 없으므로 실패로 정리
        svc.workers.recover()  # 이전 실행이 중단된 채 남은 업무 실행을 정리(자동 재실행하지 않음)
        svc.workflows.recover()  # 실행 중이던 워크플로의 단계 상태를 실행 기록에 맞춰 복구
        svc.autonomy.recover()  # 시작 도중 끊긴 자율 발동 정리(같은 발동을 다시 실행하지 않는다)
        task = asyncio.create_task(svc.scheduler.run()) if run_scheduler else None
        svc.activity.record(
            "system", "startup", llm_configured=svc.llm.configured, model=svc.llm.model, autonomous=svc.scheduler.autonomous_enabled()
        )
        yield
        if task:
            task.cancel()

    app = FastAPI(title="GyuNexus", version="0.1.0", lifespan=lifespan)
    app.state.svc = svc
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["*"], allow_headers=["*"])

    @app.exception_handler(LLMNotConfigured)
    async def _not_configured(_: Request, e: LLMNotConfigured):
        return JSONResponse({"detail": "OPENAI_API_KEY is not set"}, status_code=503)

    @app.exception_handler(BudgetExceeded)
    async def _budget(_: Request, e: BudgetExceeded):
        return JSONResponse({"detail": str(e)}, status_code=429)

    @app.exception_handler(LLMError)
    async def _llm_error(_: Request, e: LLMError):
        return JSONResponse({"detail": str(e)}, status_code=502)

    app.include_router(router)
    app.include_router(workers_router)
    app.include_router(workflows_router)
    app.include_router(autonomy_router)
    app.include_router(projects_router)
    if FRONTEND_DIST.is_dir():
        app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="frontend")
    return app
