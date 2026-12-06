import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .agent_canvas import (
    CanvasPatchError,
    apply_canvas_patch,
    compile_canvas_patch,
    is_canvas_operation_request,
)
from .agent_context import build_agent_context
from .agent_questions import resolve_question_answers
from .agent_runtime import (
    AgentRuntime,
    AgentState,
    create_agent_runtime,
    parse_confirmation_request,
)
from .agent_tools import tool_exchange
from .config import get_settings
from .credits_service import (
    InsufficientCreditsError,
    calculate_agent_run_cost,
    calculate_generation_cost,
    freeze_credits,
    refund_credits,
    settle_credits,
)
from .database import SessionLocal
from .db_models import (
    AgentApproval,
    AgentApprovalStatus,
    AgentEvent,
    AgentInterrupt,
    AgentInterruptStatus,
    AgentMessage,
    AgentMessageRole,
    AgentRun,
    AgentRunStatus,
    AgentThread,
    Generation,
    GenerationStatus,
    Shot,
    User,
    Workflow,
)
from .schemas import AgentApprovalRead, AgentInterruptRead
from .tasks import generate_shot
from .workflows import load_workflow


def build_provider_messages(session: Session, messages: list[AgentMessage]) -> list[dict[str, Any]]:
    """Expand resolved calls atomically, even when the history window dropped the question.

    UI decision messages remain human-readable; they are not duplicated as user
    messages in the model transcript. Only persisted server-side interrupts are used.
    """
    decisions: dict[uuid.UUID, AgentInterrupt] = {}
    for message in messages:
        if message.message_type != "decision":
            continue
        raw_id = message.message_metadata.get("interrupt_id")
        try:
            interrupt = session.get(AgentInterrupt, uuid.UUID(str(raw_id)))
        except ValueError:
            continue
        if (interrupt is not None and interrupt.run_id == message.run_id
                and interrupt.status == AgentInterruptStatus.RESOLVED
                and interrupt.payload.get("protocol") == "tool_calling"):
            decisions[message.id] = interrupt
    paired = {str(item.id) for item in decisions.values()}
    result = []
    for message in messages:
        metadata_interrupt = message.message_metadata.get("interrupt", {})
        if (message.role == AgentMessageRole.ASSISTANT and isinstance(metadata_interrupt, dict)
                and str(metadata_interrupt.get("id")) in paired):
            continue
        if message.id in decisions:
            interrupt = decisions[message.id]
            result.extend(tool_exchange(interrupt.payload, interrupt.response))
        else:
            result.append({"role": message.role.value, "content": message.content})
    return result


def append_agent_event(
    session: Session,
    run: AgentRun,
    event_type: str,
    payload: dict[str, object] | None = None,
) -> AgentEvent:
    last_sequence = session.scalar(
        select(func.max(AgentEvent.sequence)).where(AgentEvent.run_id == run.id)
    )
    event = AgentEvent(
        run_id=run.id,
        sequence=int(last_sequence or 0) + 1,
        event_type=event_type,
        payload=payload or {},
    )
    session.add(event)
    return event


def requires_visual_style_choice(message: str) -> bool:
    normalized = message.strip().lower()
    asset_terms = ("角色及场景", "角色和场景", "角色设计", "场景设计", "美术资产")
    action_terms = ("生成", "创建", "设计", "制作")
    return any(term in normalized for term in asset_terms) and any(
        term in normalized for term in action_terms
    )


def requires_node_generation_confirmation(
    message: str,
    selected_node_ids: list[str],
) -> bool:
    """Recognize explicit execution requests without confusing them with node creation."""

    if not selected_node_ids:
        return False
    normalized = "".join(message.strip().lower().split())
    explicit_phrases = (
        "生成当前节点",
        "运行当前节点",
        "执行当前节点",
        "生成选中节点",
        "运行选中节点",
        "执行选中节点",
        "生成这个节点",
        "运行这个节点",
        "执行这个节点",
    )
    return any(phrase in normalized for phrase in explicit_phrases) or normalized in {
        "开始生成",
        "开始运行",
        "执行生成",
    }


def requires_creative_direction_choice(
    message: str,
    selected_node_ids: list[str],
) -> bool:
    """Ask for a small, structured choice before planning a new canvas.

    This keeps first-time users from having to understand node types. The
    decision is deliberately limited to broad creation intent; detailed
    prompts and canvas actions remain handled by the Agent conversation.
    """

    if selected_node_ids:
        return False
    normalized = "".join(message.strip().lower().split())
    if not normalized or normalized.startswith("我选择"):
        return False
    if any(term in normalized for term in ("怎么", "如何", "为什么", "分析", "建议")):
        return False
    return any(term in normalized for term in ("制作视频", "生成视频", "做视频", "视频"))


def requires_reference_preference_choice(
    message: str,
    selected_node_ids: list[str],
) -> bool:
    if selected_node_ids:
        return False
    normalized = "".join(message.strip().lower().split())
    return any(term in normalized for term in ("参考图", "参考图片", "素材引用", "首帧", "尾帧"))


def create_creative_direction_interrupt(
    session: Session,
    run: AgentRun,
    thread: AgentThread,
) -> AgentInterrupt:
    options = [
        {
            "id": "text_to_video",
            "label": "文字生成视频",
            "caption": "从一句创意开始，Agent 帮你拆成镜头",
            "tone": "amber",
            "value": "text",
        },
        {
            "id": "image_to_video",
            "label": "图片生成视频",
            "caption": "上传参考图，让主体自然动起来",
            "tone": "cyan",
            "value": "image",
        },
        {
            "id": "first_last_frame",
            "label": "首尾帧视频",
            "caption": "用开始和结束图片控制镜头变化",
            "tone": "steel",
            "value": "keyframe",
        },
    ]
    last_sequence = session.scalar(
        select(func.max(AgentInterrupt.sequence)).where(AgentInterrupt.run_id == run.id)
    )
    interrupt = AgentInterrupt(
        run_id=run.id,
        sequence=int(last_sequence or 0) + 1,
        kind="single_select",
        decision_key="creative_direction",
        title="先选择视频方式",
        description="选一个最接近的方向，Agent 会据此准备镜头和提示词。",
        payload={
            "presentation": "creative_direction",
            "selection_mode": "single",
            "options": options,
            "confirm_label": "确认并继续",
        },
    )
    session.add(interrupt)
    session.flush()
    interrupt_payload = AgentInterruptRead.model_validate(interrupt).model_dump(mode="json")
    message = AgentMessage(
        thread_id=thread.id,
        run_id=run.id,
        role=AgentMessageRole.ASSISTANT,
        content="为了帮你快速开始，先选择一种视频制作方式。",
        message_type="interrupt",
        message_metadata={"interrupt": interrupt_payload},
    )
    session.add(message)
    session.flush()
    run.status = AgentRunStatus.WAITING_USER
    run.current_step = "wait_for_creative_direction"
    _append_completed_message_event(session, run, message)
    append_agent_event(session, run, "interrupt.created", {"interrupt": interrupt_payload})
    _settle_agent_run_credits(session, run, thread)
    session.commit()
    return interrupt


def create_reference_preference_interrupt(
    session: Session,
    run: AgentRun,
    thread: AgentThread,
) -> AgentInterrupt:
    options = [
        {"id": "subject_identity", "label": "保持主体一致", "caption": "人物、角色或产品外观不变", "tone": "cyan"},
        {"id": "scene_style", "label": "保持场景风格", "caption": "环境、材质和色彩基调不变", "tone": "amber"},
        {"id": "composition", "label": "参考构图关系", "caption": "沿用主体位置、景别和空间关系", "tone": "steel"},
        {"id": "lighting", "label": "参考光影氛围", "caption": "延续光线方向、天气和情绪", "tone": "magenta"},
    ]
    last_sequence = session.scalar(
        select(func.max(AgentInterrupt.sequence)).where(AgentInterrupt.run_id == run.id)
    )
    interrupt = AgentInterrupt(
        run_id=run.id,
        sequence=int(last_sequence or 0) + 1,
        kind="multi_select",
        decision_key="reference_preferences",
        title="选择参考图要保留的内容",
        description="可多选。Agent 会把这些要求写入后续视频提示词。",
        payload={
            "presentation": "reference_preferences",
            "selection_mode": "multi",
            "options": options,
            "confirm_label": "确认并继续",
        },
    )
    session.add(interrupt)
    session.flush()
    interrupt_payload = AgentInterruptRead.model_validate(interrupt).model_dump(mode="json")
    message = AgentMessage(
        thread_id=thread.id,
        run_id=run.id,
        role=AgentMessageRole.ASSISTANT,
        content="我看到你提供了参考素材。请选择希望优先保留的内容，可多选。",
        message_type="interrupt",
        message_metadata={"interrupt": interrupt_payload},
    )
    session.add(message)
    session.flush()
    run.status = AgentRunStatus.WAITING_USER
    run.current_step = "wait_for_reference_preferences"
    _append_completed_message_event(session, run, message)
    append_agent_event(session, run, "interrupt.created", {"interrupt": interrupt_payload})
    _settle_agent_run_credits(session, run, thread)
    session.commit()
    return interrupt


def create_node_generation_interrupt(
    session: Session,
    run: AgentRun,
    thread: AgentThread,
) -> AgentInterrupt:
    """Pause before a potentially billable model invocation."""

    snapshot = run.context_snapshot
    shot_id = snapshot.get("shot_id")
    selected_node_ids = [str(value) for value in snapshot.get("selected_node_ids", [])]
    if not shot_id or not selected_node_ids:
        raise CanvasPatchError("生成节点前，请先在当前镜头中选中一个生成节点")
    workflow = load_workflow(session, uuid.UUID(str(shot_id)))
    if workflow is None:
        raise CanvasPatchError("当前镜头还没有可执行的画布")
    selected_id = selected_node_ids[0]
    node = next((item for item in workflow.nodes if str(item.id) == selected_id), None)
    if node is None or node.type != "generator":
        raise CanvasPatchError("当前选中的不是可执行生成节点")
    config = node.config if isinstance(node.config, dict) else {}
    mode = str(config.get("mode") or "")
    if mode not in {"text", "image", "video"}:
        raise CanvasPatchError("当前节点尚未配置文本、图片或视频生成类型")
    prompt = str(config.get("prompt") or "").strip()
    shot = session.get(Shot, workflow.shot_id)
    prompt_preview = (prompt or (shot.visual_prompt if shot else "")).strip()
    if not prompt_preview:
        raise CanvasPatchError("当前节点还没有可用于生成的 Prompt")

    provider = str(config.get("provider") or "自动选择")
    model = str(config.get("model") or "服务端默认模型")
    tool_message = AgentMessage(
        thread_id=thread.id,
        run_id=run.id,
        role=AgentMessageRole.TOOL,
        content=f"已读取当前{mode}节点配置：{provider} · {model}",
        message_type="tool_result",
        message_metadata={
            "tool_name": "read_selected_node",
            "status": "succeeded",
            "node_id": selected_id,
            "mode": mode,
        },
    )
    session.add(tool_message)
    session.flush()
    append_agent_event(
        session,
        run,
        "tool.started",
        {"tool_name": "read_selected_node", "node_id": selected_id},
    )
    _append_completed_message_event(session, run, tool_message)
    append_agent_event(
        session,
        run,
        "tool.completed",
        {"tool_name": "read_selected_node", "node_id": selected_id, "status": "succeeded"},
    )

    last_sequence = session.scalar(
        select(func.max(AgentInterrupt.sequence)).where(AgentInterrupt.run_id == run.id)
    )
    interrupt = AgentInterrupt(
        run_id=run.id,
        sequence=int(last_sequence or 0) + 1,
        kind="single_select",
        decision_key="generate_selected_node",
        title="确认启动模型生成",
        description="Agent 已读取当前节点配置。启动后可能产生模型调用费用，请确认是否继续。",
        payload={
            "presentation": "generation_confirmation",
            "node_id": selected_id,
            "mode": mode,
            "provider": provider,
            "model": model,
            "prompt_preview": prompt_preview[:280],
            "options": [
                {
                    "id": "confirm",
                    "label": "开始生成",
                    "caption": f"使用 {provider} · {model}",
                    "tone": "cyan",
                },
                {
                    "id": "cancel",
                    "label": "暂不生成",
                    "caption": "保留当前节点配置，不创建任务",
                    "tone": "slate",
                },
            ],
            "confirm_label": "确认选择",
        },
    )
    session.add(interrupt)
    session.flush()
    interrupt_payload = AgentInterruptRead.model_validate(interrupt).model_dump(mode="json")
    message = AgentMessage(
        thread_id=thread.id,
        run_id=run.id,
        role=AgentMessageRole.ASSISTANT,
        content="节点已准备就绪。确认后我会创建生成任务，并把进度交还给画布跟踪。",
        message_type="interrupt",
        message_metadata={"interrupt": interrupt_payload},
    )
    session.add(message)
    session.flush()
    run.status = AgentRunStatus.WAITING_USER
    run.current_step = "wait_for_generation_confirmation"
    _append_completed_message_event(session, run, message)
    append_agent_event(session, run, "interrupt.created", {"interrupt": interrupt_payload})
    _settle_agent_run_credits(session, run, thread)
    session.commit()
    return interrupt


def create_visual_style_interrupt(
    session: Session,
    run: AgentRun,
    thread: AgentThread,
) -> AgentInterrupt:
    options = [
        {
            "id": "cinematic",
            "label": "影视质感",
            "caption": "克制色彩、自然光比、电影镜头语言",
            "tone": "slate",
        },
        {
            "id": "saturated_realism",
            "label": "高饱和写实",
            "caption": "强烈色彩、清晰主体、商业大片冲击力",
            "tone": "amber",
        },
        {
            "id": "western_realism",
            "label": "欧美写实",
            "caption": "冷峻肤质、纪实布光、硬朗环境细节",
            "tone": "steel",
        },
        {
            "id": "retro_dv",
            "label": "复古 DV",
            "caption": "低保真颗粒、手持视角、年代化偏色",
            "tone": "cyan",
        },
        {
            "id": "wong_kar_wai",
            "label": "王家卫电影",
            "caption": "霓虹色偏、拖影快门、情绪化构图",
            "tone": "magenta",
        },
        {
            "id": "clean_realism",
            "label": "唯美写实",
            "caption": "柔和肤色、通透空气感、精致商业光线",
            "tone": "ivory",
        },
    ]
    last_sequence = session.scalar(
        select(func.max(AgentInterrupt.sequence)).where(AgentInterrupt.run_id == run.id)
    )
    interrupt = AgentInterrupt(
        run_id=run.id,
        sequence=int(last_sequence or 0) + 1,
        kind="single_select",
        decision_key="visual_style",
        title="确定视觉画风",
        description="先锁定角色与场景的共同视觉基准，再继续生成画布节点。",
        payload={
            "presentation": "visual_style",
            "options": options,
            "confirm_label": "确认画风",
        },
    )
    session.add(interrupt)
    session.flush()
    interrupt_payload = AgentInterruptRead.model_validate(interrupt).model_dump(mode="json")
    message = AgentMessage(
        thread_id=thread.id,
        run_id=run.id,
        role=AgentMessageRole.ASSISTANT,
        content="在创建角色和场景节点前，先确定这组资产的统一视觉画风。",
        message_type="interrupt",
        message_metadata={"interrupt": interrupt_payload},
    )
    session.add(message)
    session.flush()
    run.status = AgentRunStatus.WAITING_USER
    run.current_step = "wait_for_visual_style"
    append_agent_event(
        session,
        run,
        "skill.loaded",
        {"skill": "visual_style_design", "label": "画风设计"},
    )
    _append_completed_message_event(session, run, message)
    append_agent_event(session, run, "interrupt.created", {"interrupt": interrupt_payload})
    _settle_agent_run_credits(session, run, thread)
    session.commit()
    return interrupt


def create_llm_confirmation_interrupt(
    session: Session,
    run: AgentRun,
    request: dict[str, object],
) -> AgentInterrupt:
    """Persist a model-authored question as the same durable UI interrupt.

    The model only supplies presentation data. It cannot mutate the canvas;
    the selected response is persisted as a user decision and fed into the
    next run, which is the seam that can later map to LangGraph interrupt/resume.
    """

    last_sequence = session.scalar(
        select(func.max(AgentInterrupt.sequence)).where(AgentInterrupt.run_id == run.id)
    )
    payload = {
        "presentation": "llm_confirmation",
        "selection_mode": "multi" if request.get("kind") == "multi_select" else "single",
        "options": request.get("options", []),
        "confirm_label": request.get("confirm_label") or "确认选择",
    }
    if request.get("kind") == "question_form":
        questions = request.get("questions")
        # A malformed/legacy model response must never create an empty card.
        # Convert it to a single open question so the user still has a clear
        # way to provide direction and resume the run.
        if not isinstance(questions, list) or not questions:
            questions = [{
                "id": "fallback_direction",
                "title": str(request.get("title") or "请补充创作要求"),
                "description": str(request.get("description") or "请补充你的想法，回答后继续。"),
                "kind": "text",
                "options": [],
            }]
        payload = {"presentation": "question_form", "questions": questions}
        if request.get("protocol") == "tool_calling":
            payload.update({key: request[key] for key in (
                "protocol", "schema_version", "form_id", "tool_name", "tool_call_id",
                "tool_arguments", "message",
            )})
    elif not isinstance(payload["options"], list) or not payload["options"]:
        # Keep compatibility with old single/multi-select interrupts that
        # were persisted without options. They are normalized by the pending
        # endpoint as well, but this protects newly created interrupts.
        payload = {
            "presentation": "question_form",
            "questions": [{
                "id": "fallback_direction",
                "title": str(request.get("title") or "请补充创作要求"),
                "description": str(request.get("description") or "请补充你的想法，回答后继续。"),
                "kind": "text",
                "options": [],
            }],
        }
        request = {**request, "kind": "question_form"}
    interrupt = AgentInterrupt(
        run_id=run.id,
        sequence=int(last_sequence or 0) + 1,
        kind=str(request["kind"]),
        decision_key=str(request.get("decision_key") or "llm_confirmation"),
        title=str(request.get("title") or "请确认下一步"),
        description=str(request.get("description") or "请选择一个方案后继续。"),
        payload=payload,
    )
    session.add(interrupt)
    session.flush()
    run.status = AgentRunStatus.WAITING_USER
    run.current_step = "wait_for_confirmation"
    return interrupt


def normalize_pending_interrupt(interrupt: AgentInterrupt) -> bool:
    """Repair empty legacy selection interrupts before sending them to Web."""
    if interrupt.status != AgentInterruptStatus.PENDING:
        return False
    if interrupt.kind not in {"single_select", "multi_select"}:
        return False
    options = interrupt.payload.get("options")
    if isinstance(options, list) and options:
        return False
    interrupt.kind = "question_form"
    interrupt.decision_key = "llm_questions"
    interrupt.payload = {
        "presentation": "question_form",
        "questions": [{
            "id": f"fallback_{interrupt.id.hex[:12]}",
            "title": interrupt.title or "请补充创作要求",
            "description": interrupt.description or "请补充你的想法，回答后继续。",
            "kind": "text",
            "options": [],
        }],
    }
    return True


def prepare_canvas_approval(
    session: Session,
    run: AgentRun,
    thread: AgentThread,
    runtime: AgentRuntime,
    state: AgentState,
) -> None:
    """The single real planning boundary for chat and resumed question turns.

    No model prose is published here until a non-empty, allowlisted patch and
    its pending approval are persisted together. This does not execute a node
    or dispatch any image/video generation job.
    """
    session.refresh(run)
    if run.status != AgentRunStatus.THINKING:
        return
    run.status = AgentRunStatus.PLANNING
    run.current_step = "compile_canvas_patch"
    append_agent_event(session, run, "plan.started", {"step": run.current_step})
    session.commit()

    snapshot = run.context_snapshot
    shot_id = snapshot.get("shot_id")
    if not shot_id:
        raise CanvasPatchError("画布变更需要明确的镜头上下文")
    workflow = load_workflow(session, uuid.UUID(str(shot_id)))
    if workflow is None:
        workflow = Workflow(shot_id=uuid.UUID(str(shot_id)), schema_version="1.0")
        session.add(workflow)
        session.flush()
    plan_state = {**state, "status": run.status.value, "current_step": run.current_step}
    for attempt in range(2):
        result = runtime.plan(plan_state)
        # A cancelled run must not publish a late approval, including on repair.
        session.refresh(run)
        if run.status != AgentRunStatus.PLANNING:
            return
        # Re-read after a slow provider call; compiling is read-only and does
        # not apply the rejected plan or silently retarget an existing node.
        session.expire(workflow)
        current_canvas_version = workflow.updated_at.isoformat()
        try:
            patch = compile_canvas_patch(
                result.actions,
                workflow=workflow,
                selected_node_ids=[str(value) for value in snapshot.get("selected_node_ids", [])],
                base_canvas_version=current_canvas_version,
                base_revision=workflow.revision,
                canvas_center=snapshot.get("canvas_center"),
            )
            break
        except CanvasPatchError as exc:
            if attempt == 1:
                raise CanvasPatchError(f"画布计划自动修复后仍无效：{exc}。未修改画布，请重试。") from None
            append_agent_event(session, run, "plan.repair", {"reason": str(exc)})
            session.commit()
            plan_state = {**plan_state, "context_text": state["context_text"] + (
                f"\n上一份计划未通过服务端校验：{exc}。没有执行任何操作。"
                "请根据原始目标与已提交答案重新输出完整计划，不要要求用户重复回答。"
                "当前没有选中节点时禁止 update_node_config 或使用 selected 端点；"
                "如果用户要新建内容，用 create_node 和临时节点 ID；"
                "如果用户确实要修改但无法确定目标，不能擅自新建或修改其他节点。"
            )}
    approval = AgentApproval(
        run_id=run.id,
        summary=result.summary[:2000],
        risk_level=result.risk_level,
        patch=patch.model_dump(mode="json"),
    )
    session.add(approval)
    run.canvas_version = current_canvas_version
    run.provider = result.provider
    run.model = result.model
    run.status = AgentRunStatus.WAITING_APPROVAL
    run.current_step = "wait_for_approval"
    assistant_message = AgentMessage(
        thread_id=thread.id,
        run_id=run.id,
        role=AgentMessageRole.ASSISTANT,
        content=(
            f"已准备 {len(patch.operations)} 项画布变更，请在下方审批卡中确认。"
            "批准后将应用变更并启动符合条件的生成任务，真实模型调用可能产生费用。"
        ),
        message_type="approval_request",
        message_metadata={
            "provider": result.provider,
            "model": result.model,
            "provider_job_id": result.provider_job_id,
            "partial": False,
        },
    )
    session.add(assistant_message)
    session.flush()
    approval_payload = AgentApprovalRead.model_validate(approval).model_dump(mode="json")
    assistant_message.message_metadata = {
        **assistant_message.message_metadata, "approval_id": str(approval.id),
    }
    _append_completed_message_event(session, run, assistant_message)
    append_agent_event(session, run, "approval.required", {"approval": approval_payload})
    _settle_agent_run_credits(session, run, thread)
    thread.updated_at = datetime.now(UTC)
    session.commit()


def execute_agent_run(run_id: str) -> None:
    settings = get_settings()
    with SessionLocal() as session:
        run = session.get(AgentRun, uuid.UUID(run_id))
        if run is None or run.status != AgentRunStatus.THINKING:
            return
        thread = session.get(AgentThread, run.thread_id)
        if thread is None:
            return

        try:
            append_agent_event(session, run, "run.started", {"step": "load_context"})
            session.commit()

            snapshot = run.context_snapshot
            context_text = build_agent_context(
                session,
                project_id=uuid.UUID(str(snapshot["project_id"])),
                shot_id=(
                    uuid.UUID(str(snapshot["shot_id"])) if snapshot.get("shot_id") else None
                ),
                selected_node_ids=[str(value) for value in snapshot.get("selected_node_ids", [])],
                mentions=[item for item in snapshot.get("mentions", []) if isinstance(item, dict)],
                skill_id=str(snapshot.get("skill_id")) if snapshot.get("skill_id") else None,
                skill_prompt=str(snapshot.get("skill_prompt")) if snapshot.get("skill_prompt") else None,
            )
            run.current_step = "compose_response"
            append_agent_event(
                session,
                run,
                "context.loaded",
                {
                    "shot_id": snapshot.get("shot_id"),
                    "selected_node_ids": snapshot.get("selected_node_ids", []),
                },
            )
            session.commit()

            recent_messages = list(
                session.scalars(
                    select(AgentMessage)
                    .where(
                        AgentMessage.thread_id == thread.id,
                        AgentMessage.role.in_([
                            AgentMessageRole.USER,
                            AgentMessageRole.ASSISTANT,
                        ]),
                    )
                    .order_by(AgentMessage.created_at.desc())
                    .limit(settings.agent_history_messages)
                )
            )
            ordered_messages = list(reversed(recent_messages))
            # The exact resumed message ID avoids SQLite timestamp ties and
            # selecting the first answer again on a second question round.
            resume_message_id = snapshot.get("resume_message_id")
            current_user_message = (
                session.get(AgentMessage, uuid.UUID(str(resume_message_id)))
                if resume_message_id else None
            )
            if current_user_message is None:
                current_user_message = next(
                    (
                        message
                        for message in reversed(ordered_messages)
                        if message.role == AgentMessageRole.USER
                        and str(message.run_id) == str(run.id)
                    ),
                    None,
                )
            if current_user_message is not None:
                ordered_messages = [
                    message for message in ordered_messages if message.id != current_user_message.id
                ] + [current_user_message]
            messages = [
                {"role": message.role.value, "content": message.content}
                for message in ordered_messages
            ]
            answered_titles = []
            answered_keys = []
            answered_ids = []
            # A short follow-up starts a new run, but answers still in this
            # conversation's history remain authoritative for the same shot.
            history_run_ids = {message.run_id for message in ordered_messages
                               if message.message_type == "decision"}
            history_run_ids.add(run.id)
            for resolved in session.scalars(select(AgentInterrupt).where(
                AgentInterrupt.run_id.in_(history_run_ids),
                AgentInterrupt.status == AgentInterruptStatus.RESOLVED,
            ).order_by(AgentInterrupt.sequence)):
                source_run = session.get(AgentRun, resolved.run_id)
                if (source_run is None or source_run.thread_id != thread.id
                        or source_run.context_snapshot.get("shot_id") != snapshot.get("shot_id")):
                    continue
                response = resolved.response or {}
                if resolved.kind == "question_form":
                    answered_ids.extend(str(answer["question_id"]) for answer in response.get("answers", []))
                    answered_titles.extend(
                        str(answer["title"]) for answer in response.get("answers", [])
                    )
                    if resolved.payload.get("form_id"):
                        answered_keys.extend(
                            f"{resolved.payload['form_id']}/{answer['question_id']}"
                            for answer in response.get("answers", [])
                        )
                    context_text += "\n已提交的问题答案（跳过不代表同意，不要重新询问）：\n" + str(response.get("label", ""))
            state: AgentState = {
                "thread_id": str(thread.id),
                "run_id": str(run.id),
                "messages": messages,
                "provider_messages": build_provider_messages(session, ordered_messages),
                "context": {**snapshot, "answered_question_titles": answered_titles,
                            "answered_question_keys": answered_keys, "answered_question_ids": answered_ids},
                "context_text": context_text,
                "status": run.status.value,
                "current_step": run.current_step,
                "pending_actions": [],
                "tool_calls": [],
                "errors": [],
            }
            latest_message = messages[-1]["content"]
            selected_node_ids = [str(value) for value in snapshot.get("selected_node_ids", [])]
            is_question_answer = bool(current_user_message and current_user_message.message_type == "decision")
            if not is_question_answer and requires_visual_style_choice(latest_message):
                create_visual_style_interrupt(session, run, thread)
                return

            if not is_question_answer and requires_node_generation_confirmation(latest_message, selected_node_ids):
                create_node_generation_interrupt(session, run, thread)
                return

            runtime = create_agent_runtime(settings)
            if not is_question_answer and is_canvas_operation_request(latest_message, selected_node_ids, messages):
                prepare_canvas_approval(session, run, thread, runtime, state)
                return

            # The production runtime validates a whole protocol turn before any
            # text is published. Legacy runtime adapters still use stream().
            result = runtime.respond(state) if hasattr(runtime, "respond") else runtime.stream(state)
            session.refresh(run)
            if run.status == AgentRunStatus.CANCELLED:
                return
            if result.fallback_reason:
                append_agent_event(session, run, "protocol.fallback", {
                    "protocol": result.protocol, "fallback_reason": result.fallback_reason,
                })
            if result.structured and result.next_action == "plan_canvas":
                if result.confirmation is not None:
                    raise CanvasPatchError("还有待答问题，不能同时创建审批计划")
                # In particular, question answers are allowed to reach this
                # boundary. They no longer fall through to a chat-only turn.
                prepare_canvas_approval(session, run, thread, runtime, state)
                return
            run.provider = result.provider
            run.model = result.model
            protocol_metadata = {"protocol": result.protocol}
            if result.tool_call_id:
                protocol_metadata.update({"tool_call_id": result.tool_call_id, "tool_name": "ask_user",
                                          "form_id": result.confirmation["form_id"]})
            if result.fallback_reason:
                protocol_metadata["fallback_reason"] = result.fallback_reason
            append_agent_event(
                session,
                run,
                "message.started",
                {"role": "assistant", "provider": result.provider, "model": result.model, **protocol_metadata},
            )
            session.commit()

            content_parts: list[str] = []
            assistant_message: AgentMessage | None = None
            for chunk in result.chunks:
                session.refresh(run)
                if run.status == AgentRunStatus.CANCELLED:
                    if assistant_message is not None:
                        assistant_message.message_metadata = {
                            **assistant_message.message_metadata,
                            "partial": True,
                            "cancelled": True,
                        }
                        session.commit()
                    return
                content_parts.append(chunk)
                content = "".join(content_parts)
                if assistant_message is None:
                    assistant_message = AgentMessage(
                        thread_id=thread.id,
                        run_id=run.id,
                        role=AgentMessageRole.ASSISTANT,
                        content=content,
                        message_type="text",
                        message_metadata={
                            "provider": result.provider,
                            "model": result.model,
                            "provider_job_id": result.provider_job_id,
                            "partial": True,
                        },
                    )
                    session.add(assistant_message)
                    session.flush()
                else:
                    assistant_message.content = content
                append_agent_event(
                    session,
                    run,
                    "message.delta",
                    {
                        "message_id": str(assistant_message.id),
                        "role": "assistant",
                        "delta": chunk,
                        "content_length": len(content),
                    },
                )
                session.commit()

            session.refresh(run)
            if run.status == AgentRunStatus.CANCELLED:
                if assistant_message is not None:
                    assistant_message.message_metadata = {
                        **assistant_message.message_metadata,
                        "partial": True,
                        "cancelled": True,
                    }
                    session.commit()
                return
            content = "".join(content_parts).strip()
            if not content or assistant_message is None:
                raise RuntimeError("Chat Agent 返回了空内容")

            confirmation = result.confirmation if result.structured else parse_confirmation_request(content)
            if confirmation is not None:
                # Strip the protocol envelope from what the user sees. The
                # actual options are rendered from message_metadata and can be
                # resumed through the durable interrupt endpoint.
                assistant_message.content = str(confirmation["message"])
                assistant_message.message_type = "interrupt"
                interrupt = create_llm_confirmation_interrupt(session, run, confirmation)
                interrupt_payload = AgentInterruptRead.model_validate(interrupt).model_dump(
                    mode="json"
                )
                assistant_message.message_metadata = {
                    "provider": result.provider,
                    "model": result.model,
                    "provider_job_id": result.provider_job_id,
                    "partial": False,
                    "interrupt": interrupt_payload,
                    **protocol_metadata,
                }
                append_agent_event(
                    session,
                    run,
                    "message.completed",
                    {
                        "message_id": str(assistant_message.id),
                        "role": assistant_message.role.value,
                        "content": assistant_message.content,
                        "message_type": assistant_message.message_type,
                        "message_metadata": assistant_message.message_metadata,
                        "created_at": assistant_message.created_at.isoformat()
                        if assistant_message.created_at
                        else datetime.now(UTC).isoformat(),
                    },
                )
                append_agent_event(session, run, "interrupt.created", {"interrupt": interrupt_payload, **protocol_metadata})
                _settle_agent_run_credits(session, run, thread)
                session.commit()
                return

            assistant_message.content = content
            assistant_message.message_metadata = {
                "provider": result.provider,
                "model": result.model,
                "provider_job_id": result.provider_job_id,
                "partial": False,
                **protocol_metadata,
            }
            run.status = AgentRunStatus.COMPLETED
            run.current_step = "completed"
            run.completed_at = datetime.now(UTC)
            thread.updated_at = datetime.now(UTC)
            _settle_agent_run_credits(session, run, thread)
            append_agent_event(
                session,
                run,
                "message.completed",
                {
                    "message_id": str(assistant_message.id),
                    "role": assistant_message.role.value,
                    "content": assistant_message.content,
                    "message_type": assistant_message.message_type,
                    "message_metadata": assistant_message.message_metadata,
                    "created_at": assistant_message.created_at.isoformat()
                    if assistant_message.created_at
                    else datetime.now(UTC).isoformat(),
                },
            )
            append_agent_event(session, run, "run.completed", {"status": run.status.value})
            session.commit()
        except Exception as exc:  # noqa: BLE001 - background runs must persist every failure
            session.rollback()
            run = session.get(AgentRun, uuid.UUID(run_id))
            if run is None:
                return
            if run.status == AgentRunStatus.CANCELLED:
                return
            run.status = AgentRunStatus.FAILED
            run.current_step = "failed"
            run.error = str(exc)
            run.completed_at = datetime.now(UTC)
            _refund_agent_run_credits(session, run)
            append_agent_event(session, run, "run.failed", {"error": str(exc)})
            session.commit()


def resolve_agent_approval(
    session: Session,
    run: AgentRun,
    *,
    decision: str,
    feedback: str | None,
) -> tuple[AgentApproval, str | None, int | None]:
    approval = run.approval
    if approval is None:
        raise CanvasPatchError("该运行没有待确认的画布变更")
    if run.status != AgentRunStatus.WAITING_APPROVAL or approval.status != AgentApprovalStatus.PENDING:
        raise CanvasPatchError("该画布变更已经处理")

    now = datetime.now(UTC)
    approval.decision_feedback = feedback
    approval.resolved_at = now
    if decision == "reject":
        approval.status = AgentApprovalStatus.REJECTED
        run.status = AgentRunStatus.COMPLETED
        run.current_step = "approval_rejected"
        run.completed_at = now
        message = AgentMessage(
            thread_id=run.thread_id,
            run_id=run.id,
            role=AgentMessageRole.ASSISTANT,
            content="已取消本次画布变更，没有修改任何节点。",
            message_type="operation_result",
            message_metadata={"decision": "rejected"},
        )
        session.add(message)
        session.flush()
        append_agent_event(
            session,
            run,
            "approval.resolved",
            {"approval_id": str(approval.id), "decision": "reject"},
        )
        _append_completed_message_event(session, run, message)
        append_agent_event(session, run, "run.completed", {"status": run.status.value})
        session.commit()
        return approval, None, None

    run.status = AgentRunStatus.EXECUTING
    run.current_step = "apply_canvas_patch"
    append_agent_event(
        session,
        run,
        "approval.resolved",
        {"approval_id": str(approval.id), "decision": "approve"},
    )
    workflow = apply_canvas_patch(session, approval)
    approval.status = AgentApprovalStatus.APPROVED
    run.status = AgentRunStatus.COMPLETED
    run.current_step = "completed"
    run.completed_at = now
    canvas_version = workflow.updated_at.isoformat()
    operation_count = len(approval.patch.get("operations", []))
    message = AgentMessage(
        thread_id=run.thread_id,
        run_id=run.id,
        role=AgentMessageRole.ASSISTANT,
        content=f"已应用 {operation_count} 项画布变更。",
        message_type="operation_result",
        message_metadata={
            "decision": "approved",
            "canvas_version": canvas_version,
            "canvas_revision": workflow.revision,
        },
    )
    session.add(message)
    session.flush()
    append_agent_event(
        session,
        run,
        "canvas.patch.applied",
        {
            "approval_id": str(approval.id),
            "operation_count": operation_count,
            "shot_id": str(workflow.shot_id),
            "canvas_version": canvas_version,
            "canvas_revision": workflow.revision,
        },
    )
    _append_completed_message_event(session, run, message)
    append_agent_event(session, run, "run.completed", {"status": run.status.value})
    session.commit()
    return approval, canvas_version, workflow.revision


def fail_agent_approval(session: Session, run_id: uuid.UUID, error: str) -> None:
    session.rollback()
    run = session.get(AgentRun, run_id)
    if run is None:
        return
    if run.approval is not None:
        run.approval.status = AgentApprovalStatus.REJECTED
        run.approval.decision_feedback = error
        run.approval.resolved_at = datetime.now(UTC)
    run.status = AgentRunStatus.FAILED
    run.current_step = "canvas_patch_failed"
    run.error = error
    run.completed_at = datetime.now(UTC)
    append_agent_event(session, run, "canvas.patch.failed", {"error": error})
    append_agent_event(session, run, "run.failed", {"error": error})
    session.commit()


def resolve_agent_interrupt(
    session: Session,
    run: AgentRun,
    interrupt_id: uuid.UUID,
    response: dict[str, object],
) -> AgentInterrupt:
    interrupt = session.get(AgentInterrupt, interrupt_id)
    if interrupt is None or interrupt.run_id != run.id:
        raise CanvasPatchError("待确认的问题不存在")
    if (
        run.status != AgentRunStatus.WAITING_USER
        or interrupt.status != AgentInterruptStatus.PENDING
    ):
        raise CanvasPatchError("该选择已经处理")
    # A client may resume an older interrupt before it has fetched the
    # sanitized pending-interrupt response. Repair it at the mutation boundary
    # as well, so empty legacy cards can never dead-end the conversation.
    normalize_pending_interrupt(interrupt)
    options = interrupt.payload.get("options", [])
    if interrupt.kind == "question_form":
        try:
            resolved_response = resolve_question_answers(interrupt.payload.get("questions", []), response)
        except (ValueError, ValidationError):
            raise CanvasPatchError("回答格式无效，请为每题选择选项、填写答案或明确跳过") from None
    elif interrupt.kind == "multi_select":
        raw_option_ids = response.get("option_ids")
        if not isinstance(raw_option_ids, list) or not raw_option_ids:
            raise CanvasPatchError("请至少选择一个选项")
        option_ids = [str(item) for item in raw_option_ids]
        selected_options = [
            option for option in options
            if isinstance(option, dict) and str(option.get("id")) in option_ids
        ]
        if len(selected_options) != len(set(option_ids)):
            raise CanvasPatchError("请选择有效选项")
        resolved_response = {
            "option_ids": option_ids,
            "labels": [str(option.get("label") or option.get("id")) for option in selected_options],
            "values": [option.get("value", option.get("id")) for option in selected_options],
        }
        resolved_response["label"] = "、".join(resolved_response["labels"])
    elif interrupt.kind == "single_select":
        option_id = str(response.get("option_id") or "")
        selected = next(
            (
                option
                for option in options
                if isinstance(option, dict) and str(option.get("id")) == option_id
            ),
            None,
        )
        if selected is None:
            raise CanvasPatchError("请选择有效选项")
        resolved_response = {
            "option_id": option_id,
            "label": str(selected.get("label") or option_id),
            "value": selected.get("value", option_id),
        }
    else:
        raise CanvasPatchError("当前问题类型不受支持")
    # Claim this pause once, even when two tabs submit at the same time.
    claimed = session.execute(
        update(AgentRun).where(
            AgentRun.id == run.id, AgentRun.status == AgentRunStatus.WAITING_USER,
        ).values(status=AgentRunStatus.PLANNING, current_step="resume_interrupt")
    )
    if claimed.rowcount != 1:
        raise CanvasPatchError("该选择已经处理，请刷新对话查看最新状态")
    interrupt.response = resolved_response
    interrupt.status = AgentInterruptStatus.RESOLVED
    interrupt.resolved_at = datetime.now(UTC)

    messages = list(
        session.scalars(
            select(AgentMessage)
            .where(
                AgentMessage.run_id == run.id,
                AgentMessage.message_type == "interrupt",
            )
            .order_by(AgentMessage.created_at.desc())
        )
    )
    interrupt_payload = AgentInterruptRead.model_validate(interrupt).model_dump(mode="json")
    for message in messages:
        metadata_interrupt = message.message_metadata.get("interrupt", {})
        if isinstance(metadata_interrupt, dict) and metadata_interrupt.get("id") == str(interrupt.id):
            message.message_metadata = {**message.message_metadata, "interrupt": interrupt_payload}
            break

    if interrupt.kind == "question_form":
        decision_content = "我的回答：\n" + str(resolved_response["label"])
    elif interrupt.decision_key == "visual_style":
        decision_content = f"我选择“{resolved_response['label']}”画风"
    elif interrupt.decision_key == "generate_selected_node":
        decision_content = (
            "我确认开始生成当前节点"
            if resolved_response.get("option_id") == "confirm"
            else "我选择暂不生成当前节点"
        )
    else:
        decision_content = f"我选择“{resolved_response['label']}”"

    decision_message = AgentMessage(
        thread_id=run.thread_id,
        run_id=run.id,
        role=AgentMessageRole.USER,
        content=decision_content,
        message_type="decision",
        message_metadata={
            "interrupt_id": str(interrupt.id),
            "decision_key": interrupt.decision_key,
            "response": resolved_response,
        },
    )
    session.add(decision_message)
    session.flush()
    run.context_snapshot = {**run.context_snapshot, "resume_message_id": str(decision_message.id)}
    run.status = AgentRunStatus.PLANNING
    run.current_step = "resume_interrupt"
    append_agent_event(
        session,
        run,
        "interrupt.resolved",
        {
            "interrupt_id": str(interrupt.id),
            "decision_key": interrupt.decision_key,
            "response": resolved_response,
        },
    )
    append_agent_event(
        session,
        run,
        "message.created",
        {"message_id": str(decision_message.id), "role": "user"},
    )
    session.commit()
    return interrupt


def _resume_selected_node_generation(
    session: Session,
    run: AgentRun,
    thread: AgentThread,
    interrupt: AgentInterrupt,
) -> Generation | None:
    response = interrupt.response or {}
    if response.get("option_id") == "cancel":
        now = datetime.now(UTC)
        run.status = AgentRunStatus.COMPLETED
        run.current_step = "generation_cancelled_by_user"
        run.completed_at = now
        message = AgentMessage(
            thread_id=thread.id,
            run_id=run.id,
            role=AgentMessageRole.ASSISTANT,
            content="已保留当前节点配置，没有创建生成任务。",
            message_type="operation_result",
            message_metadata={"tool_name": "generate_selected_node", "status": "cancelled"},
        )
        session.add(message)
        session.flush()
        append_agent_event(
            session,
            run,
            "tool.cancelled",
            {"tool_name": "generate_selected_node", "reason": "user_cancelled"},
        )
        _append_completed_message_event(session, run, message)
        append_agent_event(session, run, "run.completed", {"status": run.status.value})
        return None
    if response.get("option_id") != "confirm":
        raise CanvasPatchError("请选择是否启动当前节点生成")

    snapshot = run.context_snapshot
    shot_id = snapshot.get("shot_id")
    selected_node_ids = [str(value) for value in snapshot.get("selected_node_ids", [])]
    if not shot_id or not selected_node_ids:
        raise CanvasPatchError("生成节点前，请先选中当前镜头中的生成节点")
    workflow = load_workflow(session, uuid.UUID(str(shot_id)))
    if workflow is None:
        raise CanvasPatchError("当前镜头还没有可执行的画布")
    node = next(
        (item for item in workflow.nodes if str(item.id) == selected_node_ids[0]),
        None,
    )
    if node is None or node.type != "generator":
        raise CanvasPatchError("准备生成的节点已不存在")
    shot = session.get(Shot, workflow.shot_id)
    if shot is None:
        raise CanvasPatchError("当前镜头已不存在")

    active_generation = session.scalar(
        select(Generation).where(
            Generation.shot_id == shot.id,
            Generation.status.in_([GenerationStatus.QUEUED, GenerationStatus.RUNNING]),
        )
    )
    if active_generation is not None:
        raise CanvasPatchError("当前镜头已有生成任务在执行，请等待完成后再试")

    settings = get_settings()
    config = node.config if isinstance(node.config, dict) else {}
    mode = str(config.get("mode") or "")
    provider, model = _resolve_agent_generation_provider(settings, mode, config)
    prompt = str(config.get("prompt") or shot.visual_prompt or "").strip()
    if not prompt:
        raise CanvasPatchError("当前节点还没有可用于生成的 Prompt")
    upstream_ids = [
        str(edge.source) for edge in workflow.edges if str(edge.target) == str(node.id)
    ]
    parameters = _agent_generation_parameters(mode, config, upstream_ids, node.id)
    output_length = str(config.get("output_length") or "中等")
    max_tokens = 1200 if output_length == "简短" else 4000 if output_length == "详细" else 2400
    generation = Generation(
        shot_id=shot.id,
        provider=provider,
        kind=mode,
        node_id=str(node.id),
        model=model,
        input_text=prompt,
        temperature=_number_value(config.get("temperature"), 0.7),
        max_tokens=max_tokens,
        parameters=parameters,
    )
    cost = calculate_generation_cost(mode, provider, model, parameters)
    user = thread.project.user if hasattr(thread.project, "user") else session.get(User, thread.project.user_id)
    if cost > 0 and user is not None:
        try:
            freeze_credits(
                session=session,
                user=user,
                amount=cost,
                biz_type=f"{mode}_generation",
                biz_id=str(generation.id),
                description=f"Agent 触发 {mode} 生成任务预扣积分",
            )
        except InsufficientCreditsError as exc:
            raise CanvasPatchError(str(exc))
    generation.cost_credits = cost
    session.add(generation)
    session.flush()

    run.provider = provider
    run.model = model
    run.status = AgentRunStatus.COMPLETED
    run.current_step = "generation_created"
    run.completed_at = datetime.now(UTC)
    append_agent_event(
        session,
        run,
        "tool.started",
        {
            "tool_name": "generate_selected_node",
            "node_id": str(node.id),
            "generation_id": str(generation.id),
        },
    )
    message = AgentMessage(
        thread_id=thread.id,
        run_id=run.id,
        role=AgentMessageRole.ASSISTANT,
        content=f"已创建{mode}生成任务，画布会继续显示任务进度与结果。",
        message_type="operation_result",
        message_metadata={
            "tool_name": "generate_selected_node",
            "status": "submitted",
            "node_id": str(node.id),
            "generation_id": str(generation.id),
            "provider": provider,
            "model": model,
        },
    )
    session.add(message)
    session.flush()
    append_agent_event(
        session,
        run,
        "generation.created",
        {
            "generation_id": str(generation.id),
            "shot_id": str(shot.id),
            "node_id": str(node.id),
            "kind": mode,
            "provider": provider,
            "model": model,
            "status": generation.status.value,
        },
    )
    append_agent_event(
        session,
        run,
        "tool.completed",
        {
            "tool_name": "generate_selected_node",
            "generation_id": str(generation.id),
            "status": "submitted",
        },
    )
    _append_completed_message_event(session, run, message)
    append_agent_event(session, run, "run.completed", {"status": run.status.value})
    return generation


def _resolve_agent_generation_provider(
    settings: Any,
    mode: str,
    config: dict[str, Any],
) -> tuple[str, str | None]:
    configured_provider = str(config.get("provider") or "").strip()
    configured_model = str(config.get("model") or "").strip() or None
    if mode == "text":
        provider = configured_provider or (
            "qwen" if settings.qwen_api_key.strip() else
            "openai_compatible" if settings.text_api_key.strip() else
            "mock"
        )
        if provider not in {"mock", "qwen", "openai_compatible"}:
            raise CanvasPatchError("当前文本节点使用了不支持的 Provider")
        if provider == "qwen" and not settings.qwen_api_key.strip():
            raise CanvasPatchError("QWEN_API_KEY 尚未配置")
        if provider == "openai_compatible" and not settings.text_api_key.strip():
            raise CanvasPatchError("TEXT_API_KEY 尚未配置")
        model = configured_model or (
            settings.qwen_text_model if provider == "qwen" else
            settings.text_model if provider == "openai_compatible" else
            "mock-text"
        )
        return provider, model
    if mode == "image":
        provider = configured_provider or (
            "qwen" if settings.qwen_api_key.strip() else
            settings.image_provider if settings.image_api_key.strip() else
            "mock"
        )
        if provider not in {
            "mock", "qwen", "openai_compatible", "ark_seedream", "google_genai"
        }:
            raise CanvasPatchError("当前图片节点使用了不支持的 Provider")
        if provider == "qwen" and not settings.qwen_api_key.strip():
            raise CanvasPatchError("QWEN_API_KEY 尚未配置")
        if provider not in {"mock", "qwen"}:
            if not settings.image_api_key.strip():
                raise CanvasPatchError("IMAGE_API_KEY 尚未配置")
            if provider != settings.image_provider:
                raise CanvasPatchError("当前图片节点 Provider 与服务端配置不一致")
        model = configured_model or (
            settings.qwen_image_model if provider == "qwen" else
            settings.image_model if provider != "mock" else
            "mock-image"
        )
        return provider, model
    if mode == "video":
        provider = configured_provider or (
            "local_h3" if settings.local_video_base_url.strip() else "mock"
        )
        if provider not in {"mock", "local_h3"}:
            raise CanvasPatchError("当前视频节点使用了不支持的 Provider")
        if provider == "local_h3" and not settings.local_video_base_url.strip():
            raise CanvasPatchError("LOCAL_VIDEO_BASE_URL 尚未配置")
        return provider, configured_model or (
            settings.local_video_model if provider == "local_h3" else "mock-video"
        )
    raise CanvasPatchError("当前节点尚未配置文本、图片或视频生成类型")


def _agent_generation_parameters(
    mode: str,
    config: dict[str, Any],
    upstream_ids: list[str],
    node_id: uuid.UUID,
) -> dict[str, Any]:
    if mode == "text":
        return {"context_source_node_ids": upstream_ids}
    uploaded_assets = config.get("uploaded_assets", [])
    safe_uploads = uploaded_assets if isinstance(uploaded_assets, list) else []
    if mode == "image":
        return {
            "size": str(config.get("resolution") or "2K"),
            "aspect_ratio": str(config.get("aspect_ratio") or "16:9"),
            "count": int(_number_value(config.get("count"), 1)),
            "seed": int(_number_value(config.get("seed"), -1)),
            "negative_prompt": str(config.get("negative_prompt") or ""),
            "prompt_extend": True,
            "context_source_node_ids": upstream_ids,
            "uploaded_assets": safe_uploads,
        }
    return {
        "preset": str(config.get("preset") or "custom"),
        "width": int(_number_value(config.get("width"), 256)),
        "height": int(_number_value(config.get("height"), 256)),
        "duration_seconds": int(_number_value(config.get("duration_seconds"), 1)),
        "steps": int(_number_value(config.get("steps"), 4)),
        "seed": int(_number_value(config.get("seed"), 42)),
        "camera_motion": str(config.get("camera_motion") or "自动"),
        "output_name": f"ai-video-studio-{str(node_id)[:8]}",
        "video_reference_mode": str(config.get("video_reference_mode") or "text"),
        "first_frame_node_id": str(config.get("first_frame_node_id") or ""),
        "last_frame_node_id": str(config.get("last_frame_node_id") or ""),
        "reference_image_node_ids": config.get("reference_image_node_ids", []),
        "reference_bindings": config.get("reference_bindings", []),
        "prompt_schema": config.get("prompt_schema"),
        "intent_prompt": config.get("intent_prompt"),
        "context_source_node_ids": upstream_ids,
        "uploaded_assets": safe_uploads,
    }


def _number_value(value: Any, fallback: float) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else fallback


def _dispatch_agent_generation(session: Session, generation: Generation) -> None:
    settings = get_settings()
    generation_id = generation.id
    if generation.provider == "local_h3" and settings.celery_task_always_eager:
        generation.celery_task_id = f"agent-background-{generation_id}"
        session.commit()
        generate_shot.run(str(generation_id))
        return
    try:
        task_result = generate_shot.delay(str(generation_id))
    except Exception as exc:  # noqa: BLE001 - queue failures belong to the Generation record
        session.expire_all()
        failed = session.get(Generation, generation_id)
        if failed is not None:
            failed.status = GenerationStatus.FAILED
            failed.error = f"Task dispatch failed: {exc}"
            session.commit()
        return
    session.expire_all()
    refreshed = session.get(Generation, generation_id)
    if refreshed is not None:
        refreshed.celery_task_id = task_result.id
        session.commit()


def resume_agent_run(run_id: str) -> None:
    """P1 resume adapter; later maps directly to LangGraph Command(resume=...)."""

    settings = get_settings()
    with SessionLocal() as session:
        run = session.get(AgentRun, uuid.UUID(run_id))
        if (
            run is None
            or run.status != AgentRunStatus.PLANNING
            or run.current_step != "resume_interrupt"
        ):
            return
        thread = session.get(AgentThread, run.thread_id)
        if thread is None:
            return
        try:
            interrupt = session.scalar(
                select(AgentInterrupt)
                .where(
                    AgentInterrupt.run_id == run.id,
                    AgentInterrupt.status == AgentInterruptStatus.RESOLVED,
                )
                .order_by(AgentInterrupt.sequence.desc())
            )
            if interrupt is None:
                raise CanvasPatchError("无法恢复未知的确认步骤")
            if interrupt.decision_key == "generate_selected_node":
                generation = _resume_selected_node_generation(session, run, thread, interrupt)
                session.commit()
                if generation is not None:
                    _dispatch_agent_generation(session, generation)
                return
            if interrupt.decision_key in {"creative_direction", "reference_preferences"} or interrupt.decision_key.startswith("llm_"):
                # The selected option is persisted as a decision message. Run
                # the normal Agent turn again so it can use that choice when
                # drafting the first shot and canvas plan.
                run.status = AgentRunStatus.THINKING
                run.current_step = "load_context"
                session.commit()
                execute_agent_run(run_id)
                return
            if interrupt.decision_key != "visual_style":
                raise CanvasPatchError("无法恢复未知的确认步骤")
            response = interrupt.response or {}
            style_label = str(response.get("label") or "统一写实")
            snapshot = run.context_snapshot
            shot_id = snapshot.get("shot_id")
            if not shot_id:
                raise CanvasPatchError("创建视觉资产需要镜头上下文")
            workflow = load_workflow(session, uuid.UUID(str(shot_id)))
            if workflow is None:
                raise CanvasPatchError("当前镜头还没有可修改的画布")
            original_message = session.scalar(
                select(AgentMessage)
                .where(
                    AgentMessage.run_id == run.id,
                    AgentMessage.role == AgentMessageRole.USER,
                    AgentMessage.message_type == "text",
                )
                .order_by(AgentMessage.created_at)
                .limit(1)
            )
            goal = original_message.content if original_message is not None else "当前镜头"
            actions = [
                {
                    "type": "create_node",
                    "temp_id": "character_asset",
                    "node_type": "generator",
                    "mode": "image",
                    "prompt": f"{style_label}风格，角色资产设计：{goal}",
                    "description": f"新增角色设计图片节点 · {style_label}",
                },
                {
                    "type": "create_node",
                    "temp_id": "scene_asset",
                    "node_type": "generator",
                    "mode": "image",
                    "prompt": f"{style_label}风格，场景资产设计：{goal}",
                    "description": f"新增场景设计图片节点 · {style_label}",
                },
            ]
            current_canvas_version = workflow.updated_at.isoformat()
            run.canvas_version = current_canvas_version
            run.current_step = "compile_canvas_patch"
            append_agent_event(
                session,
                run,
                "run.resumed",
                {"interrupt_id": str(interrupt.id), "decision_key": interrupt.decision_key},
            )
            append_agent_event(session, run, "plan.started", {"step": run.current_step})
            patch = compile_canvas_patch(
                actions,
                workflow=workflow,
                selected_node_ids=[
                    str(value) for value in snapshot.get("selected_node_ids", [])
                ],
                base_canvas_version=current_canvas_version,
                base_revision=workflow.revision,
                canvas_center=snapshot.get("canvas_center"),
            )
            approval = AgentApproval(
                run_id=run.id,
                summary=f"已按“{style_label}”画风准备角色与场景两个图片节点。",
                risk_level="low",
                patch=patch.model_dump(mode="json"),
            )
            session.add(approval)
            run.provider = "orchestrator"
            run.model = settings.agent_model or "rule-based-resume"
            run.status = AgentRunStatus.WAITING_APPROVAL
            run.current_step = "wait_for_approval"
            message = AgentMessage(
                thread_id=thread.id,
                run_id=run.id,
                role=AgentMessageRole.ASSISTANT,
                content=approval.summary,
                message_type="approval_request",
                message_metadata={
                    "provider": run.provider,
                    "model": run.model,
                    "partial": False,
                },
            )
            session.add(message)
            session.flush()
            approval_payload = AgentApprovalRead.model_validate(approval).model_dump(mode="json")
            _append_completed_message_event(session, run, message)
            append_agent_event(
                session,
                run,
                "approval.required",
                {"approval": approval_payload},
            )
            session.commit()
        except Exception as exc:  # noqa: BLE001 - resume failures must remain observable
            session.rollback()
            run = session.get(AgentRun, uuid.UUID(run_id))
            if run is None:
                return
            run.status = AgentRunStatus.FAILED
            run.current_step = "resume_failed"
            run.error = str(exc)
            run.completed_at = datetime.now(UTC)
            _refund_agent_run_credits(session, run, "Chat Agent 恢复失败，积分已返还")
            append_agent_event(session, run, "run.failed", {"error": str(exc)})
            session.commit()


def _settle_agent_run_credits(
    session: Session,
    run: AgentRun,
    thread: AgentThread | None = None,
) -> None:
    settings = get_settings()
    agent_cost = calculate_agent_run_cost(settings.agent_provider)
    project = (
        thread.project
        if thread is not None and thread.project is not None
        else (run.thread.project if run.thread and run.thread.project else None)
    )
    if agent_cost > 0 and project is not None and project.user_id is not None:
        settle_credits(
            session=session,
            user_id=project.user_id,
            amount=agent_cost,
            biz_type="agent_run",
            biz_id=str(run.id),
            description="Chat Agent 对话完成结算 (-1 积分)",
        )


def _refund_agent_run_credits(
    session: Session,
    run: AgentRun,
    description: str = "Chat Agent 执行异常，积分已返还",
) -> None:
    settings = get_settings()
    agent_cost = calculate_agent_run_cost(settings.agent_provider)
    project = run.thread.project if run.thread and run.thread.project else None
    if agent_cost > 0 and project is not None and project.user_id is not None:
        refund_credits(
            session=session,
            user_id=project.user_id,
            amount=agent_cost,
            biz_type="agent_run",
            biz_id=str(run.id),
            description=description,
        )


def _append_completed_message_event(
    session: Session,
    run: AgentRun,
    message: AgentMessage,
) -> None:
    append_agent_event(
        session,
        run,
        "message.completed",
        {
            "message_id": str(message.id),
            "role": message.role.value,
            "content": message.content,
            "message_type": message.message_type,
            "message_metadata": message.message_metadata,
            "created_at": message.created_at.isoformat()
            if message.created_at
            else datetime.now(UTC).isoformat(),
        },
    )
