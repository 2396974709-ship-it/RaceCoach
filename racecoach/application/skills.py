"""按入口登记内置 Skill，选定任务后按步骤加载说明。文件不能授予工具权限。"""

import hashlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from racecoach.application.plan_steps import PLAN_STEPS

ROOT = Path(__file__).resolve().parents[1] / "skills"
_LOG = logging.getLogger(__name__)
_NAMES = {"knowledge": "answer-training-question", "diagnosis": "diagnose-session"}
_DIRECT = {"plan": "build-training-plan"}
VERSION = "2.2.0"
# 文档只提供业务指导。可读取的文件和主题固定在这里，文件名不从模型或 Markdown 解析。
_FILES = {
    "knowledge": {"answer": ["write-answer.md", "concept.md", "example.md"], "verify": ["verify-example.md"]},
    "diagnosis": {"answer": ["analyze.md", "running.md", "strength.md", "drills.md"], "verify": ["verify.md"]},
    "plan": {
        **{key: list(step.files) for key, step in PLAN_STEPS.items()},
        "retrieval": ["retrieval.md"],
        "select": ["retrieval.md", "select.md"],
        "assess": ["retrieval.md", "assess.md"],
        "recent": ["structure.md"],
        "outline": ["retrieval.md", "outline.md"],
        "weekly_overview": ["weekly_overview.md"],
        "weekly_load": ["weekly_load.md"],
        "reconcile": ["reconcile.md"],
        "schedule": ["schedule.md"],
        "review": ["review.md"],
        "revise": ["revise.md"],
        "repair": ["repair.md"],
    },
}


# 主题编号由后端选择。问答、生成计划和调整计划共用同一份文件。
_KNOWLEDGE = ("training-load", "recovery", "strength", "periodization", "competition")


class SkillError(ValueError):
    """流程未发布、版本不兼容或文件不完整时停止该流程。"""


def _path(root: Path, name: str) -> Path:
    """目录和文件都必须在内置包内。阻止链接跳到其他流程或用户文件。"""
    try:
        path = root / name
        if path.resolve(strict=True) != path.absolute() or not path.is_file() or path.stat().st_size > 65536:
            raise SkillError("文件路径或大小无效")
        return path
    except (OSError, RuntimeError):
        raise SkillError("缺少内置文件") from None


def _read(root: Path, name: str, job: str, version: str) -> str:
    """按步骤读原文，日志只记任务、相对文件名、版本和内容摘要。"""
    try:
        text = _path(root, name).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise SkillError("无法读取内置说明") from None
    if not text:
        raise SkillError("内置说明为空")
    _LOG.info("skill job=%s version=%s file=%s chars=%d hash=%s", job, version, name, len(text),
              hashlib.sha256(text.encode()).hexdigest()[:16])
    return text


def training_knowledge(root: Path, topics: tuple[str, ...], job: str, version: str) -> list[str]:
    """按目录顺序读取所需主题，每项只读一次。单独传 index 时只返回目录。"""
    if topics == ("index",):
        return [_read(root, "shared/knowledge/index.md", job, version)]
    if set(topics).difference(_KNOWLEDGE):
        raise SkillError("未登记的训练知识主题")
    return [_read(root, f"shared/knowledge/{topic}.md", job, version)
            for topic in _KNOWLEDGE if topic in topics]


def _header(root: Path, name: str) -> dict:
    """启动阶段仅读取四个单行元数据，不读取正文和示例。"""
    try:
        with _path(root, name + "/SKILL.md").open(encoding="utf-8") as stream:
            lines = [stream.readline(512).strip() for _ in range(6)]
        fields = dict(line.split(": ", 1) for line in lines[1:5])
        if (lines[0] == lines[-1] == "---" and set(fields) == {"name", "description", "version", "route"}
                and fields["description"].strip()):
            return fields
    except (OSError, ValueError):
        pass
    raise SkillError("元数据格式错误")


@dataclass(frozen=True)
class Skill:
    """一次任务选中的流程。提示词只取当前步骤所需的内容，不缓存用户数据。"""

    root: Path
    name: str
    route: str
    version: str
    job: str
    guidance: str
    legacy: bool

    def prompt(self, stage: str, topics: tuple[str, ...], *, examples: tuple[str, ...] = ()) -> str:
        """生成与复核分别装配。选择条件只能来自后端识别的类别。"""
        if self.route == "plan":
            return self._plan_prompt(stage, topics, examples)
        if stage not in ("answer", "verify"):
            raise SkillError("当前步骤不调用模型")
        files = _FILES[self.route][stage]
        parts = [self.guidance] if stage == "answer" else []
        if self.legacy:
            prefix = "legacy/"
            if stage == "verify" and self.route == "knowledge":
                files = []
            else:
                files = files[:1]
        else:
            prefix = ""
            selected = {topic + ".md" for topic in topics}
            if "example" in topics:
                selected.add("verify-example.md")
            files = [f for f in files if f in selected or f in {"analyze.md", "write-answer.md", "verify.md"}]
        # 复核只接收本次引用的证据。旧版保留原有提示词，方便对照。
        if not self.legacy and self.route == "diagnosis" and stage == "answer":
            shared = ["training-load"]
            if "running" in topics:
                shared.append("recovery")
            if "strength" in topics:
                shared.append("strength")
            parts.extend(training_knowledge(self.root, tuple(shared), self.job, self.version))
        if stage == "verify":
            parts.append(_read(self.root, (prefix or "shared/") + "verify.md", self.job, self.version))
        for file in files:
            parts.append(_read(self.root, prefix + self.name + "/references/" + file, self.job, self.version))
        return "\n".join(parts)

    def _plan_prompt(self, stage: str, topics: tuple[str, ...], examples: tuple[str, ...]) -> str:
        """只装配当前步骤。长提纲按小节选示例，分批分析时不发送制定提纲的指令。"""
        files = _FILES["plan"].get(stage)
        if not files or "index" in topics:
            raise SkillError("排课步骤或知识主题无效")
        # 周规划不需要分圈、档案编码、历史字段字典和其他步骤的执行指令。
        # 仍保留公共安全约定、周规划示例和对应知识文件。
        parts = [] if stage in ("weekly_plan", "cycle_check") else [self.guidance]
        for file in files:
            text = _read(self.root, f"{self.name}/references/{file}", self.job, self.version)
            if file == "retrieval.md" and stage != "retrieval":
                # 其他步骤只需要检索词规范，独立检索的输出示例会干扰当前 JSON 格式。
                parts.append(text.split("stage 为 retrieval")[0])
            elif file == "structure.md":
                # 只读本次分圈形态对应的示例，评估与排课不再加载分圈指令。
                base, *samples = text.split("\n#### ")
                parts.append(base)
                for sample in samples:
                    if sample.partition(" ")[0] in examples:
                        parts.append("#### " + sample)
            else:
                parts.append(text)
        parts.extend(training_knowledge(self.root, topics, self.job, self.version))
        return "\n\n".join(parts)


class SkillCatalog:
    """聊天可见的技能与按钮专用技能分开登记。损坏的技能不会阻塞其他入口。"""

    def __init__(self, root: Path = ROOT, *, legacy: bool | None = None):
        """启动时检查名称、版本和文件位置。切换对照版需要重启服务。"""
        self.root = root
        self.legacy = os.getenv("RACECOACH_PROMPT_VERSION") == "legacy" if legacy is None else legacy
        self.entries = {}
        self.direct = {}
        self.disabled = {}
        headers = {}
        prefix = "legacy/" if self.legacy else "shared/"
        self.routing = ("legacy/answer-training-question/references/request-routing.md" if self.legacy
                        else "shared/request-routing.md")
        # 旧版只用于两个聊天流程的对照，不将新版排课指令混入旧版。
        names = _NAMES if self.legacy else {**_NAMES, **_DIRECT}
        for route, name in names.items():
            try:
                required = [prefix + "common.md"]
                if route in _NAMES:
                    required.extend([prefix + "verify.md", self.routing])
                for path in required:
                    _path(root, path)
                if self.legacy:
                    # 旧版原本由代码指定步骤。独立检查归档，当前版本损坏时也能切回。
                    file = "write-answer.md" if route == "knowledge" else "analyze.md"
                    _path(root, f"legacy/{name}/references/{file}")
                    if route == "diagnosis":
                        _path(root, f"legacy/{name}/references/verify.md")
                    with _path(root, f"legacy/{name}/SKILL.md").open(encoding="utf-8") as stream:
                        fields = [stream.readline(512).strip() for _ in range(6)]
                    if fields[1] != "name: " + name or not fields[2].startswith("description: "):
                        raise SkillError("归档流程元数据错误")
                    self.entries[route] = {"name": name, "route": route, "version": "legacy",
                                           "description": fields[2].removeprefix("description: ")}
                else:
                    headers[route] = _header(root, name)
            except (SkillError, OSError, UnicodeError) as error:
                self.disabled[route] = str(error)
        for route, header in headers.items():
            name = names[route]
            try:
                # 登记名固定。只拒绝冒用其他名称的目录，不能同时停用被冒用的聊天流程。
                if header["route"] != route or header["name"] != name or header["version"] != VERSION:
                    raise SkillError("流程名、类型或版本不支持")
                for file in {f for files in _FILES[route].values() for f in files}:
                    _path(root, name + "/references/" + file)
                registry = self.direct if route in _DIRECT else self.entries
                registry[route] = header
            except (SkillError, OSError, UnicodeError) as error:
                self.disabled[route] = str(error)
        for route, reason in self.disabled.items():
            _LOG.warning("skill disabled route=%s reason=%s", route, reason)

    def common(self, job: str) -> str:
        """生成与复核共用的基础约束，不附带任务识别示例。"""
        version = "legacy" if self.legacy else VERSION
        return _read(self.root, ("legacy/" if self.legacy else "shared/") + "common.md", job, version)

    def summary_prompt(self, job: str) -> str:
        """仅在满足压缩条件时加载整理提示，不附加当前问题或其他步骤的提示。"""
        return _read(self.root, "shared/summarize-conversation.md", job, VERSION)

    def routing_prompt(self, job: str, *, follow_up: bool = False) -> str:
        """首次请求共用同一份意图识别提示词，此时尚未选择具体 Skill。"""
        version = "legacy" if self.legacy else VERSION
        if not self.entries:
            raise SkillError("缺少可用流程")
        prompt = self.common(job) + "\n" + _read(self.root, self.routing, job, version)
        if follow_up and not self.legacy:
            prompt += "\n" + _read(self.root, "shared/rewrite.md", job, version)
        return prompt

    def select(self, route: str, job: str) -> Skill:
        """识别后只读命中任务的业务说明。正文不能定义执行步骤、工具权限或文件路径。"""
        header = self.entries.get(route) or self.direct.get(route)
        if header is None:
            raise SkillError("流程未启用")
        name = header["name"]
        if self.legacy:
            return Skill(self.root, name, route, "legacy", job, "", True)
        body = _read(self.root, name + "/SKILL.md", job, header["version"])
        if body.splitlines()[:6] != ["---", *[f"{k}: {v}" for k, v in header.items()], "---"]:
            raise SkillError("流程版本已改变，请重启")
        guidance = "\n".join(body.splitlines()[6:]).strip()
        # 旧版清单不得混进模型指令。只检查说明是否完整，不从说明中解析命令。
        if "## 执行顺序" in guidance or "~~~json" in guidance:
            raise SkillError("请移除旧版流程清单")
        sections = {part.partition("\n")[0]: part.partition("\n")[2].strip()
                    for part in ("\n" + guidance).split("\n## ")[1:]}
        if not all(sections.get(title) for title in ("适用范围", "如何判断", "何时停止", "完成标准")):
            raise SkillError("流程说明不完整")
        return Skill(self.root, name, route, header["version"], job, guidance, False)
