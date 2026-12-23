"""问答的只读工具入口。任务、权限和数据版本来自后端，模型只能提供业务条件。"""

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
from typing import Callable

import pymysql
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from racecoach.domain.session_analysis import needs_heart_rate, session_material
from racecoach.storage.chat_jobs import active_stage
from racecoach.storage.chat_safety import safety
from racecoach.storage.database import Connection
from racecoach.domain.knowledge import MAX_QUERIES
from racecoach.storage.knowledge_search import checked_knowledge, search_knowledge
from racecoach.storage.session_analysis import candidates, local_today, selected_row
from racecoach.storage.sync_jobs import Lease


class Empty(BaseModel):
    """默认拒绝任何额外字段，尤其是账号、路径、用途和外发权限。"""

    model_config = ConfigDict(extra="forbid", strict=True)


class Filters(Empty):
    """只收模型给出的三个找课条件，日期解释和时段划分沿用训练列表。"""

    day: str | None = Field(description="档案时区下的训练日期，格式 YYYY-MM-DD。空值查截至今天的近七天。")
    period: str | None = Field(description="训练时段，可选 early、morning、afternoon、evening、night。空值不限时段。")
    kind: str | None = Field(description="训练类型，如 run、strength、technique、conditioning。空值不限类型。")


class Search(Empty):
    """检索只接受主题、项目和阶段。实际项目和关键词长度再由检索层核对。"""

    queries: list[str] = Field(min_length=1, max_length=MAX_QUERIES, description="同一问题的 1 至 5 种搜法，每条最多 200 字。")
    events_m: list[int] = Field(description="目标比赛项目，单位为米。未知时传空列表，排除训练单趟距离。")
    phase: str | None = Field(max_length=32, description="用户指定的训练阶段，如赛前、准备期。未指定时传空值。")


class ProfileResult(Empty):
    """只展示业务日期和安全开关。"""

    today: str
    safety_state: str
    epoch: int


class CandidateResult(Empty):
    """只有本机可见的候选摘要。"""

    summary: str
    choices: list[dict]


class Availability(Empty):
    """复查只报告是否仍可用。"""

    valid: bool


class MetricResult(Empty):
    """单课可引用的字符串事实和版本复查标记。"""

    facts: dict[str, str]
    topics: list[str]
    fact_details: dict[str, dict]
    needs_review: bool


class SearchResult(Empty):
    """授权片段及能否发给模型。"""

    hits: list[dict]
    model_use: bool


class CitationResult(Empty):
    """复查后仍可用的片段及拒绝原因。"""

    hits: list[dict]
    rejected: dict[str, str]


class Activity(Empty):
    """本机查候选时提交条件，确认后的读取一律用任务自带的版本。"""

    filters: Filters | None = Field(None, description="找课时提供日期、时段和类型。复查已绑定的记录时省略。")


class ToolDenied(ValueError):
    """工具执行被拒绝，业务层按固定错误码处理，不透传底层异常。"""


@dataclass(frozen=True)
class Tool:
    """登记用途和调用约束。描述供查阅，执行权限由步骤和授权校验决定。"""

    description: str = field(kw_only=True)
    handler: Callable
    inputs: type[Empty]
    outputs: type[Empty] | tuple[type[Empty], type[Empty]]
    steps: frozenset[tuple[str, str]]
    limit: int | None = None
    version: int = 1
    retryable: bool = True

    def __post_init__(self) -> None:
        """登记时拒绝遗漏或空白描述，避免运行时才发现工具用途不明。"""
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("工具必须填写非空的 description。")


def _profile(ctx, db, args):
    """只返回当地日期和安全状态。"""
    return {"today": ctx.inputs.get("today") or local_today(db).isoformat(), **safety(db)}


def _activities(ctx, db, args):
    """未确认时仅列候选。复查时只返回当前任务绑定的记录是否仍有效。"""
    if args.filters:
        if ctx.flow != "question" or ctx.today is None:
            raise ToolDenied("forbidden")
        summary, choices = candidates(db, args.filters.model_dump(), date.fromisoformat(ctx.today))
        return {"summary": summary, "choices": choices}
    if not ctx.snapshots:
        raise ToolDenied("forbidden")
    return {"valid": all(selected_row(db, item, summary=True) is not None for item in ctx.snapshots)}


def _metrics(ctx, db, args):
    """仅按已确认的单课重读详情，模型不能指定活动编号或自行提交指标。"""
    row = selected_row(db, ctx.snapshots[0])
    if row is None:
        raise ToolDenied("stale_snapshot")
    search = ctx.inputs["search"]
    # 补全后的动作或圈次可用于挑选明细。心率仍只按用户本轮原话和确认的范围读取。
    question = ctx.inputs["text"]
    resolved = search.get("resolved_question")
    if resolved and (not needs_heart_rate(resolved) or needs_heart_rate(question)):
        question += " " + resolved
    facts, terms, topics, details = session_material(row, question, search["queries"])
    stale = bool(row["needs_review"] or (row["supplement_version"] and row["base_version"] != row["version"]))
    ctx.search = {"queries": terms, "events_m": search["events_m"], "phase": search["phase"]} if not stale else None
    return {"facts": facts, "topics": topics, "fact_details": details, "needs_review": stale}


def _search(ctx, db, args):
    """一次逻辑检索包括必要的本机回退。本机可见片段不交给模型。"""
    options = args.model_dump()
    if ctx.flow == "analysis" and options != ctx.search:
        raise ToolDenied("forbidden")
    if ctx.flow == "analysis" and not ctx.model_use:
        raise ToolDenied("forbidden")
    if ctx.model_use:
        hits = search_knowledge(ctx.path, **options, purpose=ctx.purpose, model_use=True,
                                allow_background=True, display_required=True,
                                prefer_verified=ctx.flow == "analysis")["data"]["hits"]
        ctx.evidence = checked_knowledge(db, hits, model_use=True, purpose=ctx.purpose)
    if not ctx.evidence and ctx.flow == "question":
        ctx.model_use = False
        ctx.evidence = search_knowledge(ctx.path, **options, allow_background=True, prefer_verified=True)["data"]["hits"]
    return {"hits": ctx.evidence, "model_use": ctx.model_use}


def _citations(ctx, db, args):
    """只能重查本次检索或本条历史结果的依据，拒绝时不透露不可见原文。"""
    hits = checked_knowledge(db, ctx.evidence, model_use=ctx.model_use, purpose=ctx.purpose)
    permitted = {item["id"] for item in hits}
    rejected = {item["id"]: "资料版本或权限已改变" for item in ctx.evidence if item["id"] not in permitted}
    return {"hits": hits, "rejected": rejected}


# 模型没有可直接调用的工具。历史查看只允许复查，既不能新查资料也不能重新计算。
_RECHECK = frozenset({("history", "history")} | {
    (flow, stage) for flow in ("question", "analysis") for stage in ("retrieving", "answering", "verifying")})
REGISTRY = MappingProxyType({
    "get_profile": Tool(
        _profile, Empty, ProfileResult, frozenset({("question", "routing")}), limit=1,
        description="理解问题时读取本机档案的当地日期、训练建议暂停状态和安全版本。用于解释“昨天”等相对日期，不返回完整档案。",
    ),
    "query_activities": Tool(
        _activities, Activity, (CandidateResult, Availability),
        frozenset({("question", "selecting"), ("history", "history")} |
                  {("analysis", stage) for stage in ("retrieving", "answering", "verifying")}),
        description="用户要分析一堂课时，按日期、时段和类型列出可选训练摘要。复查时只判断原记录是否仍可见且版本一致，不返回训练明细。",
    ),
    "compute_metrics": Tool(
        _metrics, Empty, MetricResult, frozenset({("analysis", "retrieving")}), limit=1,
        description="用户确认选课后，计算该课的跑量、负荷和练习量，返回带编号的训练事实及是否需要重新确认。不能指定其他活动。",
    ),
    "search_knowledge": Tool(
        _search, Search, SearchResult,
        frozenset({("question", "retrieving"), ("analysis", "retrieving")}), limit=1,
        description="回答训练问题或分析单课时，按主题、比赛项目和阶段检索本机资料。最多返回八段原文，并标明能否发给模型。仅供本机查看的内容不得外发。",
    ),
    "check_citations": Tool(
        _citations, Empty, CitationResult, _RECHECK,
        description="生成、复核、发布或重看回答时，核对本次引用的版本、内容和权限，返回有效片段及拒绝原因。原文能否支持结论另由模型复核。",
    ),
})


def describe(name: str) -> dict:
    """按名称查阅已登记工具的用途与输入格式。仅返回说明，不执行工具或授予调用权。"""
    spec = REGISTRY[name]
    return {"name": name, "description": spec.description, "version": spec.version,
            "parameters": spec.inputs.model_json_schema()}


class AgentTools:
    """每个执行者独立持有一份上下文，调用次数、候选和依据都不跨任务共享。"""

    def __init__(self, path, lease: Lease, authorized: Callable[[], bool]):
        """只有后端领取任务后才能创建。每次执行重新检查服务和授权范围。"""
        self.path, self.lease, self.authorized = path, lease, authorized
        self.inputs = lease.inputs
        self.flow = "analysis" if "snapshot" in self.inputs else "question"
        self.purpose = "diagnosis" if self.flow == "analysis" else "knowledge"
        self.snapshots = [self.inputs["snapshot"]] if self.flow == "analysis" else []
        self.model_use = bool(self.inputs.get("policy")) and not self.inputs.get("local_only")
        self.evidence = []
        self.today = self.search = None
        self.calls = Counter()

    @classmethod
    def history(cls, db: Connection, job_id: str, result: dict, snapshots: list[dict]):
        """历史查看绑定已结案的原结果，翻页只能核对属于原选项的摘要。"""
        row = db.execute("""SELECT result_json FROM job WHERE id=%s AND profile_id=1
                            AND kind='chat' AND state='succeeded'""", (job_id,)).fetchone()
        stored = json.loads(row[0]) if row else None
        if not stored or stored != result:
            raise ToolDenied("stale_snapshot")
        allowed = [c["snapshot"] for c in stored.get("_selection", {}).get("choices", [])]
        if "_session" in stored:
            allowed.append(stored["_session"])
        if any(item not in allowed for item in snapshots):
            raise ToolDenied("forbidden")
        epoch = stored.get("_epoch", safety(db)["epoch"])
        ctx = cls(None, Lease(job_id, "", {"epoch": epoch}), lambda: True)
        ctx.flow = "history"
        ctx.history_db = db
        ctx.snapshots = snapshots
        ctx.evidence = stored.get("_evidence", [])
        ctx.purpose = "diagnosis" if "_session" in stored else "knowledge"
        ctx.model_use = "model_notice" in stored
        return ctx

    def invoke(self, name: str, db: Connection, **fields) -> dict:
        """按固定顺序检查工具、执行权、步骤、范围和输入。失败时不返回业务数据。"""
        result = {"schema_version": 1, "status": "ok", "data": {}, "warnings": []}
        field = None
        spec = REGISTRY.get(name) if isinstance(name, str) else None
        try:
            if self.flow == "history":
                stage = "history" if db is self.history_db else None
            else:
                stage = active_stage(db, self.lease)
            state = safety(db)
            if (not spec or (self.flow, stage) not in spec.steps or not self.authorized()
                    or state["safety_state"] != "clear" or state["epoch"] != self.inputs.get("epoch")):
                raise ToolDenied("forbidden")
            if name in {"query_activities", "compute_metrics"} and self.flow != "history" and not self.model_use:
                raise ToolDenied("forbidden")
            limit = 1 if name == "query_activities" and self.flow == "question" else spec.limit
            if limit and self.calls[name] >= limit:
                raise ToolDenied("forbidden")
            args = spec.inputs.model_validate(fields)
            self.calls[name] += 1
            data = spec.handler(self, db, args)
            # 候选查询和确认复查有两个互斥的返回结构。意外多出的字段不能继续传递。
            schema = spec.outputs
            if isinstance(schema, tuple):
                schema = schema[0] if args.filters else schema[1]
            try:
                data = schema.model_validate(data).model_dump()
            except ValidationError:
                raise ToolDenied("forbidden") from None
            if name == "get_profile":
                self.today = data["today"]
            if name == "search_knowledge" and not data["hits"]:
                result.update(status="knowledge_gap", code="knowledge_gap", field=None, retryable=False)
            return {**result, "data": data}
        except ToolDenied as error:
            code = str(error)
        except ValidationError as error:
            code = "invalid_args"
            location = error.errors()[0]["loc"]
            field = str(location[0]) if location else None
        except ValueError:
            code = "invalid_args"
        except (OSError, pymysql.Error):
            code = "dependency_unavailable"
        return {**result, "status": "error", "code": code, "field": field,
                "retryable": code == "dependency_unavailable" and bool(spec and spec.retryable)}

    def read(self, name: str, db: Connection, **fields) -> dict:
        """业务流程只读成功数据和明确缺项，其余错误终止当前步骤。"""
        result = self.invoke(name, db, **fields)
        if result["status"] == "error":
            raise ToolDenied(result["code"])
        return result["data"]
