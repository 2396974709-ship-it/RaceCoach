"""本机比赛目标接口。复用已有的同源校验、请求大小限制、提交编号和错误响应。"""

from pathlib import Path
from threading import Lock
from uuid import UUID
from zoneinfo import ZoneInfoNotFoundError

import pymysql
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from racecoach.adapters.chat_model import ChatModelError, DeepSeekChatModel, configured_chat_model
from racecoach.application.plan_preview import preview
from racecoach.application.skills import SkillError
from racecoach.application.chat_context import ContextLimit
from racecoach.api.http_support import same_origin
from racecoach.api.forms import form_body, write_key
from racecoach.api.http_support import PRIVATE_HEADERS, problem
from racecoach.domain.intake import IntakeError
from racecoach.domain.race_goals import GoalForm
from racecoach.storage.plan_runs import saved_plan
from racecoach.storage.race_goals import list_goals, save_goal

LABELS = {"event_m": "比赛项目", "stage": "轮次", "local_date": "比赛日期", "local_start_time": "开跑时间",
          "target_time_ms": "目标成绩", "primary_event_m": "主项", "status": "参赛状态", "entries": "比赛列表",
          "id": "比赛编号", "version": "版本"}


def _invalid(error: ValidationError) -> str:
    """只显示出错比赛的位置和中文字段名，不回显表单原文。"""
    field = error.errors(include_input=False, include_context=False)[0]["loc"]
    prefix = f"第 {field[1]+1} 场的" if len(field) > 1 and isinstance(field[1], int) else ""
    return prefix + LABELS.get(field[-1] if field else "", "比赛信息") + "无效，请核对后保存。"


def _schedule_view(result: dict) -> dict:
    """仅返回展示所需的计划、复算值和出处。内部档案、逐圈记录、修改历史都留在后端。"""
    def pick(item, *keys):
        """仅复制存在的公开字段，允许上游因资料不足而提前结束。"""
        return {k: item[k] for k in keys if k in item}

    weekly, daily = result["weekly_load"], result["schedule"]
    review = result.get("review", {})
    outline = result["outline"]
    # 只有一份完整、逐周都有复算结果的草稿才进入待核对状态。部分成果不拼成课表。
    sections = ((outline, "outline"), (weekly, "weekly_plan"), (daily, "daily_plan"))
    for section, stage in sections:
        if section.get("status") != "draft":
            return dict(status="incomplete", stage=stage, gaps=section.get("gaps") or ["本步骤未完成。"],
                        preview_weeks=daily.get("preview_weeks", []),
                        completed_weeks=len({s["week"] for s in daily.get("completed_sessions", [])}))
    numbers = [w["week"] for w in weekly["weeks"]]
    if (not outline.get("phases") or not numbers or numbers != list(range(1, len(numbers)+1))
            or numbers != [c["week"] for c in daily["checks"]]
            or set(numbers) != {s["week"] for s in daily["sessions"]}):
        return dict(status="incomplete", stage="daily_plan", gaps=["课表与周目标或复算结果不一致。"])
    # 完整性由日期与周次决定。复核结果只控制标记及能否启用，不丢弃已排齐的课程。
    errors = [i for i in review.get("issues", []) if i["level"] == "error"]
    passed = not errors and not review.get("gaps") and review.get("status") == daily.get("review_status") == "pass"
    labels = {p["id"]: f"阶段 {i}" for i, p in enumerate(outline["phases"], 1) if "id" in p}
    labels.update({f"W{n}": f"第 {n} 周" for n in numbers})
    labels.update({s["id"]: f"第 {s['week']} 周 {s['date']} {s.get('start', '')}".strip()
                   for s in daily["sessions"] if "id" in s})

    def describe(issue):
        """将复核对象的内部编号换为阶段、周、日期和工作段，保留问题与原因。"""
        locations = []
        for key in issue.get("target_ids", []):
            parent, _, block = key.partition(".B")
            if parent in labels:
                locations.append(labels[parent] + (f" 第 {block} 段" if block.isdigit() else ""))
        text = "、".join(dict.fromkeys(locations))
        reason = issue.get("reason")
        return ((text + " · ") if text else "") + issue["fact"] + (
            "。" + reason if reason and reason != issue["fact"] else "")

    weeks = [pick(w, "week", "objective", "basis", "total_goal_m", "evidence_ids", "work_only", "original_estimate") for w in weekly["weeks"]]
    # 页面仅展示调整前的数字，不下发内部引用编号及推导上下文。
    for week in weeks:
        if week.get("original_estimate"):
            week["original_estimate"] = pick(week["original_estimate"], "total_goal_m")
    checks = [pick(c, "week", "training_days", "hard_days", "total", "total_status") for c in daily["checks"]]
    sessions = []
    for row in daily["sessions"]:
        session = pick(row, "date", "week", "kind", "purpose", "reason", "start", "event_m", "entry_id",
                       "duration_s", "venue", "warmup", "cooldown", "warmup_ids", "cooldown_ids", "high_intensity", "evidence_ids")
        session["blocks"] = [pick(b, "type", "purpose", "subpurpose", "exercise_name", "source_id", "support_ids", "sets", "reps_per_set", "distance_m", "duration_s",
                                  "between_reps", "between_sets", "after_block", "target", "estimated_m", "pace_source", "exercise", "amount", "unit",
                                  "rest_s", "weight_kg", "percent_1rm", "intensity") for b in row.get("blocks", [])]
        sessions.append(session)
    sources = [pick(s, "id", "title", "locator") for part in (result, weekly, daily) for s in part["sources"]]
    phases = [pick(p, "start", "end", "objective", "load_strategy", "selection_reason", "evidence_ids")
              for p in result["outline"]["phases"]]
    notices = [describe(i) for i in review.get("issues", []) if i["level"] == "warning"]
    notices.extend(weekly.get("notes", []))
    for check in daily["checks"]:
        for note in [*check.get("flags", []), *check.get("model_notes", [])]:
            notices.append(f"第{check['week']}周 · {note}")
    view = dict(status="pass" if passed else "needs_review", model=result["model"], phases=phases,
                weeks=weeks, sessions=sessions, checks=checks, sources=sources, notices=list(dict.fromkeys(notices)))
    if not passed:
        # 未核实的对象单列，避免只显示首条原因而隐藏后面的缺口。
        reasons = [review.get("reason"), *(describe(i) for i in errors)]
        for key, message in review.get("gaps", {}).items():
            reasons.append(f"{labels.get(key, key)} · {message}")
        view.update(stage="review", weeks_count=len(numbers), start=outline["phases"][0]["start"],
                    end=outline["phases"][-1]["end"], checked_count=len(set(review.get("checked_ids", []))),
                    resumable=bool(review.get("interrupted") or review.get("resumable")),
                    gaps=list(dict.fromkeys(filter(None, reasons))) or ["专业复核尚未完成。"])
    return view


def race_goal_router(path: Path) -> APIRouter:
    """查询目标列表，创建或编辑同一份备赛安排内的全部比赛。"""
    router = APIRouter(prefix="/api/v1/race-goals")

    preview_lock = Lock()

    # 单机只运行一份预览。浏览器自带随机编号，查询进度不触发生成，也不读取课表。
    progress_state = None

    @router.get("/schedule/progress/{token}")
    def progress(token: UUID):
        """只向匹配的预览返回最近一个已开始的步骤，不估算完成百分比。"""
        state = progress_state
        return JSONResponse(state[1] if state and state[0] == token else {}, headers=PRIVATE_HEADERS)

    @router.get("/schedule/saved")
    def restore(request: Request, focus: str):
        """只读当前重点目标的进度或已保存课表。与生成接口共用展示限制。"""
        try:
            stored = saved_plan(path, focus)
            if stored and "schedule" in stored:
                stored = _schedule_view(stored)
            return JSONResponse(stored or {"status": "none"}, headers=PRIVATE_HEADERS)
        except ValueError:
            return JSONResponse({"status": "none"}, headers=PRIVATE_HEADERS)
        except pymysql.Error:
            return problem(request, 503, "preview_unavailable", "暂时无法读取已保存的计划。")

    @router.post("/schedule")
    def schedule(request: Request, focus: str, token: UUID, consent: bool = False):
        """复用命令行的完整排课和复核，仍由用户逐次授权云端调用。"""
        return generate(request, focus, consent, token)

    @router.post("/outline")
    def outline(request: Request, focus: str, consent: bool = False):
        """只接受本机页面明确授权。单机服务同时只生成一份，避免重复扣费。"""
        return generate(request, focus, consent, None)

    def generate(request: Request, focus: str, consent: bool, token: UUID | None):
        """兼容原提纲接口，两个入口共用授权、互斥和异常处理。"""
        nonlocal progress_state

        def report(call, stage, step):
            """一次替换完整状态，避免轮询读到上一次请求的周次。"""
            nonlocal progress_state
            progress_state = (token, dict(stage=stage, week=step if stage in ("weekly_plan", "daily_plan") else None))

        if not same_origin(request) or not consent:
            return problem(request, 403, "consent_required", "请从本机页面确认使用 DeepSeek。")
        if not preview_lock.acquire(blocking=False):
            return problem(request, 409, "preview_busy", "已有计划正在生成，请稍后再试。")
        try:
            model = configured_chat_model()
            if not isinstance(model, DeepSeekChatModel):
                return problem(request, 503, "model_missing", "请先配置 DeepSeek。")
            if token is not None:
                report(0, "preparing", None)
                result = preview(path, model, focus=focus, daily=True, progress=report)
                return JSONResponse(_schedule_view(result), headers=PRIVATE_HEADERS)
            result = preview(path, model, focus=focus)
            # 浏览器只读结果，无需返回整份档案、逐圈明细和发送给模型的输入。
            public = {k: result[k] for k in ("model", "outline", "readiness", "sources")}
            public["recent_gaps"] = result["recent_training"]["gaps"]
            return JSONResponse(public, headers=PRIVATE_HEADERS)
        except SkillError:
            return problem(request, 422, "plan_unavailable", "排课配置或资料授权未通过核对，请检查配置与资料版本后重试。")
        except ContextLimit:
            return problem(request, 422, "preview_limit", "本次资料超过处理容量，无法完成生成。")
        except ChatModelError as error:
            message = error.help_text or "模型暂时无法完成生成，请稍后重试。"
            if token is not None:
                message += " 再次确认生成时会复用仍有效的进度。"
            return problem(request, 503, "model_error", message)
        except ValidationError:
            return problem(request, 422, "profile_invalid", "请核对档案和比赛信息。")
        except ValueError as error:
            return problem(request, 422, "preview_invalid", str(error))
        except (pymysql.Error, ZoneInfoNotFoundError):
            return problem(request, 503, "preview_unavailable", "暂时无法读取训练资料。")
        finally:
            progress_state = None
            preview_lock.release()

    @router.get("")
    def get_goals(request: Request):
        """返回本机档案下的比赛与日期冲突提示，禁止缓存旧版本。"""
        try:
            return JSONResponse(list_goals(path), headers=PRIVATE_HEADERS)
        except (pymysql.Error, ZoneInfoNotFoundError):
            return problem(request, 503, "goals_unavailable", "暂时无法读取比赛目标，请重试。")

    @router.post("")
    @router.patch("/{goal_id}")
    async def submit(request: Request):
        """POST 新建，PATCH 由路径确定归属。数据库操作交给线程池，避免阻塞其他请求。"""
        try:
            key = write_key(request)
            form = GoalForm.model_validate_json(await form_body(request))
            result = await run_in_threadpool(save_goal, path, request.path_params.get("goal_id"),
                                            form, key, request.state.request_id)
            return JSONResponse(result, headers=PRIVATE_HEADERS)
        except ValidationError as error:
            return problem(request, 422, "invalid_goal", _invalid(error))
        except IntakeError as error:
            code = "invalid_goal" if error.code == "invalid_training" else error.code
            return problem(request, error.status, code, str(error))
        except (pymysql.Error, ZoneInfoNotFoundError):
            return problem(request, 503, "goal_save_failed", "暂时无法确认保存结果，请重试本次提交。")

    return router
