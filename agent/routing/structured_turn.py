"""Resolve one user turn for the Web and CLI transports."""
from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
import uuid

from agent.planning.decisions import Chat, Clarify
from agent.planning.interpretation_router import resolve_interpretation
from agent.routing.turn_commands import _CANCEL, _EDIT_LAST_CHANGE, _LIST_CHANGES, _READ_LAST_CHANGE
from intent.interpretation import Action, Claim, Interpretation, Operand, Reading, interpret


@dataclass
class StructuredSession:
    cwd: Path | None = None
    previous: str = ""
    pending_reading: Reading | None = None
    pending_script_repair: bool = False
    changed_files: tuple[str, ...] | None = None
    changed_files_partial: bool = False

    def clear(self, *, forget_task: bool = False) -> None:
        self.previous = ""
        self.pending_reading = None
        self.pending_script_repair = False
        if forget_task:
            self.changed_files = None
            self.changed_files_partial = False


def semantic_client():
    from dotenv import load_dotenv
    from core.llm_client import LLMClient
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    return LLMClient()


def _last_change_reply(text, cwd, session):
    names = session.changed_files
    if _LIST_CHANGES.fullmatch(text) or _READ_LAST_CHANGE.fullmatch(text):
        if names is None:
            hint = "当前会话还没有已执行任务的文件变更记录。"
        elif names:
            hint = "上一任务确认变更的文件：" + "、".join(names) + "。"
        else:
            hint = "上一任务没有记录到保留的文件变更。"
        if session.changed_files_partial:
            hint += "部分操作缺少逐文件证据，清单可能不完整。"
        reason = "inspect_last_changes" if names and _READ_LAST_CHANGE.fullmatch(text) else "last_task_changes"
        return Interpretation("last_task_record"), Chat(hint=hint, operation="read", reason=reason)
    if _EDIT_LAST_CHANGE.fullmatch(text):
        permitted = ()
        if names and len(names) == 1 and not session.changed_files_partial:
            path = cwd / names[0]
            try:
                if path.is_relative_to(cwd) and path == path.resolve() and path.is_file():
                    permitted = (Operand(names[0], names[0]),)
            except (OSError, RuntimeError):
                pass
        reading = Reading(Claim("request", text), (Claim("workspace_change", text),),
                          (Action(Claim("modify", text), permitted),),
                          unresolved=() if permitted else ("target",))
        result = Interpretation("last_task_record", reading)
        if not permitted:
            return result, Clarify("请指定要继续修改的文件。", reason="missing_intent_fields")
        return result, resolve_interpretation(text, result, cwd)
    return None


def _target_reply(text, reading):
    """Bind a literal filename only to a previously validated, empty change target."""
    if (not reading or set(reading.unresolved) != {"target"}
            or {d.value for d in reading.deliveries} != {"workspace_change"}
            or not re.fullmatch(r"(?:[\w-]+/)*[\w-]+(?:\.[\w-]+)+", text.strip(), re.ASCII)):
        return None
    # 只有一个动作在等目标时，裸文件名才知道该填进哪个动作。
    missing = [a for a in reading.actions if a.kind.value in ("modify", "create", "write_tests") and not a.targets]
    if len(missing) != 1:
        return None
    # 旧引用相对本轮后移一轮，新补的文件名仍属于本轮（turn=0）。
    def prior(claim):
        return replace(claim, turn=claim.turn - 1)
    actions = tuple(replace(a, kind=prior(a.kind),
                            targets=(Operand(text.strip(), text.strip()),) if a is missing[0] else tuple(map(prior, a.targets)),
                            references=tuple(map(prior, a.references)),
                            requirements=tuple(map(prior, a.requirements)),
                            test_subjects=None if a.test_subjects is None else tuple(map(prior, a.test_subjects))) for a in reading.actions)
    return Interpretation("target_reply", Reading(prior(reading.expression), tuple(map(prior, reading.deliveries)),
                          actions, tuple(map(prior, reading.constraints)), ()))


def _delivery_reply(text, reading):
    if not reading or reading.unresolved != ("delivery",) or reading.deliveries:
        return None
    # 这条快捷路径只接续「测试写到哪里」的追问，动作沿用上一轮。
    mode = {"写进项目": "workspace_change", "直接写进项目": "workspace_change", "写入仓库": "workspace_change",
            "发在聊天里": "chat_code", "发我就行": "chat_code"}.get(text.strip().rstrip("。！!"))
    if not mode or not reading.actions or any(a.kind.value != "write_tests" for a in reading.actions):
        return None
    def prior(claim):
        return replace(claim, turn=-1)
    actions = tuple(replace(a, kind=prior(a.kind), references=tuple(map(prior, a.references)),
                            targets=tuple(map(prior, a.targets)),
                            requirements=tuple(map(prior, a.requirements)),
                            test_subjects=None if a.test_subjects is None else tuple(map(prior, a.test_subjects))) for a in reading.actions)
    return Interpretation("delivery_reply", Reading(prior(reading.expression), (Claim(mode, text),), actions,
                                                   tuple(map(prior, reading.constraints))))


def resolve_structured_turn(text, cwd, session, *, cwd_exists=True, client_factory=None, requirement_checks=(), runtime_profile=None):
    """Resolve a turn, retaining its typed decision for the transport."""
    decision_id = uuid.uuid4().hex
    from agent.runtime.script_runtime import parse_script_request, script_entry_reply, make_script_goal
    from tools.execution.script_sandbox import ProjectRuntimeProfile
    if _CANCEL.fullmatch(text):
        session.clear()
        return Interpretation("cancelled"), Chat(hint="已取消当前请求。", reason="cancelled", decision_id=decision_id)
    if cwd_exists and runtime_profile is None and (followup := _last_change_reply(text, cwd, session)):
        result, resolved = followup
        session.previous = text
        session.pending_reading = result.reading if isinstance(resolved, Clarify) else None
        session.pending_script_repair = False
        return result, replace(resolved, decision_id=decision_id)
    # 脚本入口单独接续。匹配到入口回复时，先还原成完整的故障修复请求。
    if cwd_exists and session.pending_script_repair and (entry := script_entry_reply(text)):
        text = f"项目运行不了，入口是 {entry}，帮我修好。"
    session.pending_script_repair = False

    # startup 检查用户这句话是否符合项目运行故障修复的句式
    startup = parse_script_request(text)
    image = os.environ.get("OPENCLAW_SCRIPT_IMAGE_ID", "").strip()
    if runtime_profile is not None and not startup:
        result = Interpretation("registered_script_request", reason="Registered runtime is only supported for an explicit script failure repair request.")
        resolved = Clarify("请明确请求复现并修复项目运行故障。", reason="script_runtime_unavailable")
        session.previous, session.pending_reading = text, None
        return result, replace(resolved, decision_id=decision_id)
    if cwd_exists and startup:
        reading = Reading(Claim("request", text), (Claim("workspace_change", text),),
                          (Action(Claim("modify", text)),))
        result = Interpretation("registered_script_request", reading)
        try:
            if runtime_profile is None:
                if not startup["entry"]:
                    session.pending_script_repair = True
                    raise ValueError("请明确运行入口，例如：项目运行不了，入口是 main.py，帮我修好。")
                if not image:
                    raise ValueError("宿主机尚未配置本地固定 Python 镜像 OPENCLAW_SCRIPT_IMAGE_ID。")
                runtime_profile = ProjectRuntimeProfile(startup["entry"], image)
            if not isinstance(runtime_profile, ProjectRuntimeProfile) or (startup["entry"] and startup["entry"] != runtime_profile.entrypoint):
                raise ValueError("请求入口与宿主机登记的运行配置不一致。")
            resolved = make_script_goal(text, cwd, runtime_profile)
            if requirement_checks:
                from agent.verification.requirement_evidence import bind_requirement_checks
                resolved = replace(resolved, spec=bind_requirement_checks(resolved.spec, requirement_checks))
        except (ValueError, OSError, RuntimeError) as exc:
            resolved = Clarify(str(exc), reason="script_runtime_unavailable")
        session.previous, session.pending_reading = text, None
        return result, replace(resolved, decision_id=decision_id)
    # 优先用上一轮留下的 Reading 补目标或交付方式。history 只含上一条用户原文。
    history = (session.previous,) if session.previous else ()
    result = ((_target_reply(text, session.pending_reading) or _delivery_reply(text, session.pending_reading)) if cwd_exists
              else Interpretation("missing_workspace", reason="工作目录不存在或无法解析。"))
    # 绑定成功后，交给目标解析器的文字也要包含原始请求和本轮补充。
    objective = (session.previous + "\n用户补充的目标文件：" + text.strip()
                 if result and result.source == "target_reply" else text)
    if result and result.source == "delivery_reply":
        objective = session.previous + "\n用户补充的交付方式：" + text.strip()
    if result is None:
        result = interpret(text, history, client_factory=client_factory or semantic_client, repair_invalid=True)
    # Reading 描述用户想做什么，这一步才生成 Chat、Clarify 或可执行的 Goal。
    resolved = replace(resolve_interpretation(objective, result, cwd, requirement_checks=requirement_checks),
                       decision_id=decision_id)
    session.previous = text if cwd_exists else ""
    # 仍需追问时保留这轮 Reading，供下一次请求补字段。
    session.pending_reading = result.reading if isinstance(resolved, Clarify) else None
    return result, resolved


