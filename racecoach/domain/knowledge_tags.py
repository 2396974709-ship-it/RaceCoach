"""训练标签的统一词表。标题和正文仍独立检索，标签只帮助找到不同表达的同一主题。"""

import re

from racecoach.domain.knowledge import knowledge_scope, normalize_search_text, target_events

# 归一化后只保存左侧名称。扩充同义表达无需增加数据库列。
TOPICS = {
    "赛前减量": ("减量", "总跑量下降", "降低训练量", "减少训练量", "减少跑量", "减小训练量", "taper"),
    "赛前训练": ("赛前准备", "比赛周", "临赛训练"),
    "赛间恢复": ("两场比赛之间的恢复", "比赛间恢复", "轮次间恢复", "赛间休息"),
    "赛后恢复": ("赛后放松", "比赛后恢复"),
    "训练监控": ("机能监测", "机能评定", "生理指标", "训练监测"),
    "运动损伤": ("运动伤病", "损伤预防", "伤病预防", "伤后训练"),
    "运动员选材": ("选材指标", "选材标准"),
    "训练恢复": ("恢复训练", "疲劳恢复", "消除疲劳", "运动后恢复"),
    "训练体系": ("训练理念", "训练模式"),
    "训练周期": ("周期训练", "训练分期", "训练阶段", "训练的阶段"),
    "训练负荷": ("负荷量", "训练量", "训练强度", "负荷强度"),
    "间歇训练": ("间歇跑", "间歇练习"),
    "重复训练": ("重复跑", "重复练习"),
    "间歇恢复": ("间歇时间", "组间休息", "趟间恢复", "组间恢复"),
    "乳酸阈值": ("乳酸阈", "乳酸门槛", "阈值跑", "lt1", "lt2"),
    "最大摄氧量": ("最大吸氧量", "vo2max", "vo₂max"),
    "有氧工作能力": ("有氧工作能力训练",), "无氧工作能力": ("无氧工作能力训练",),
    "有氧耐力": ("有氧训练", "有氧能力", "基础耐力"),
    "无氧耐力": ("无氧训练", "无氧能力"),
    "乳酸生成": ("乳酸产生", "乳酸生产"),
    "乳酸耐受": ("耐酸", "耐乳酸", "耐受乳酸"),
    "专项耐力": ("专项持久力",), "速度耐力": ("速度保持能力",),
    "专项速度": ("比赛速度", "专项配速"),
    "最大速度": ("绝对速度", "最高速度"),
    "速度训练": ("速度练习", "速度素质", "速度能力"),
    "力量训练": ("力量练习", "抗阻训练", "力量素质"),
    "最大力量": ("最大力训练", "1rm"), "力量耐力": ("肌耐力",),
    "爆发力": ("快速力量",), "核心力量": ("核心训练",),
    "跑步技术": ("跑动技术", "跑的技术", "跑姿", "摆臂", "途中跑技术", "后蹬技术"),
    "跑步经济性": ("跑动经济性", "跑的经济性"),
    "体能训练": ("身体素质训练",), "比赛战术": ("战术安排", "比赛策略"),
}
# 相关训练方法只用于扩大候选，不能把它们直接标为同义词，更不能代替专项适用性判断。
RELATED = {
    "一般耐力": ("持续跑", "有氧跑"), "基础耐力": ("持续跑", "有氧跑"),
    "恢复跑": ("轻松跑", "放松跑"), "轻松跑": ("恢复跑", "放松跑"),
    "专项耐力": ("比赛节奏", "比赛配速"), "速度耐力": ("无氧耐力",),
    "力量": ("力量训练", "力量练习"), "专项强度": ("赛前强度",),
    "比赛节奏": ("比赛配速", "目标配速"),
}

PHASES = {
    "准备期": ("基础期", "一般准备期"), "专项准备期": ("专项期", "专项强化期"),
    "赛前": ("赛前期", "比赛周", "临赛"), "比赛期": ("竞赛期",),
    "赛后": ("比赛后",), "过渡期": ("恢复期",),
}
EXCLUDED = {"卷首资料", "目录", "参考文献", "封底作者简介"}


def _labels(text: str, vocabulary: dict) -> list[str]:
    """较具体的阶段优先，避免仅因专项准备期含有准备期就加两个标签。"""
    text = normalize_search_text(text)
    result = []
    for tag, aliases in vocabulary.items():
        words = text.replace("专项准备期", "") if tag == "准备期" else text
        if any(normalize_search_text(name) in words for name in (tag, *aliases)):
            result.append(tag)
    return sorted(result)


def phase_tags(text: str) -> list[str]:
    """将检索条件与原文阶段统一到同一组名称。"""
    return _labels(text, PHASES)


def topic_tags(text: str) -> list[str]:
    """同段可同时讨论几种训练方法，保留全部匹配主题。"""
    return _labels(text, TOPICS)


def query_tags(phrase: str) -> list[str]:
    """只扩展能独立表达主题的短语，保留复合问题中各条件必须共同出现的约束。"""
    text = normalize_search_text(phrase).strip()
    # 单独指定 LT1 或 LT2 时，宽泛的乳酸阈值标签无法区分两者。
    if text in {"lt1", "lt2"}:
        return []
    return [tag for tag, aliases in TOPICS.items()
            if any(text in (normalize_search_text(name), normalize_search_text(name) + "训练") for name in (tag, *aliases))]


def classify(info: dict, content: str, title: str) -> dict:
    """保留显式标签和项目。明确分别列出中跑、长跑的通用说明只作为背景。"""
    auto = info.get("auto_fields", [k for k in ("scope", "topics", "phases") if k not in info])
    # 记录自动补齐的维度，手动指定的空列表和 unknown 也要保留。
    result = dict(info, auto_fields=auto)
    heading = info.get("heading", "")
    text = heading + "\n" + content
    if "scope" not in result:
        scope = knowledge_scope(info, content, title)
        if scope == "unknown" and heading not in EXCLUDED and not target_events(text):
            # 并列给出中跑和长跑各自的量时，两类项目均可查阅，但不能互用数值。
            marker = r"\s*(?:周|月|运动员|选手|[:：]|\d)"
            if re.search(r"中跑" + marker, content) and re.search(r"(?<!中)长跑" + marker, content):
                scope = "general"
        result["scope"] = scope
    # 词表更新后重算本地推断值。模型补充过的维度保留其已选标签。
    for field, extract in (("topics", topic_tags), ("phases", phase_tags)):
        if field in auto:
            labels = [] if heading in EXCLUDED else extract(text)
            if info.get("model_tagged"):
                labels = sorted(set(labels).union(info[field]))
            result[field] = labels
    return result
