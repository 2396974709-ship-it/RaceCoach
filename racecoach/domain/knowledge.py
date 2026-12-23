"""知识入库和检索共用的项目、用途与搜索文字规范。"""

import re
from unicodedata import normalize

EVENTS = frozenset({800, 1500, 3000, 5000, 10000})
PURPOSES = frozenset({"knowledge", "diagnosis", "plan", "review"})
MAX_CHUNK_CHARS = 800
MAX_QUERIES = 5

# 识别项目名称和并列写法（如 800/1500 米）。普通数字、重量和秒数不能作为项目。
_METERS = "|".join(map(str, sorted(EVENTS)))
PROJECT_WORD = re.compile(
    rf"(?<![a-wyz0-9.])(?:(?P<meters>{_METERS})\s*"
    rf"(?:米|m(?![a-z])|(?=项目|专项|[、/和与及,]\s*(?:{_METERS})|[）)]))"
    r"|(?P<km>3|5|10)\s*(?:公里|千米|km?(?![a-z])))"
)


def normalize_search_text(text: str) -> str:
    """统一检索词和索引文字的全角、半角及大小写，保留另存的原文。"""
    return normalize("NFKC", text).casefold()


def event_meters(match: re.Match[str]) -> int:
    """将项目名称换成与数据库标签相同的米数，例如 5K 对应 5000。"""
    return int(match["meters"]) if match["meters"] else int(match["km"]) * 1000


def distance_roles(text: str) -> dict[str, list[int]]:
    """按原话区分备赛项目、工作段和配速参照。仅识别与比赛项目易混的距离。"""
    text = normalize_search_text(text)
    roles = {"events_m": set(), "repetitions_m": set(), "pace_m": set()}
    for match in PROJECT_WORD.finditer(text):
        before, after = text[:match.start()].rstrip(), text[match.end():].lstrip()
        meters = event_meters(match)
        if re.search(r"(?:备战|备赛|主项|副项|兼项|目标项目)(?:是|为)?$", before):
            role = "events_m"
        elif (before.endswith(("×", "*", "x"))
              or re.search(r"(?:每|[0-9一二两三四五六七八九十百]+)\s*[个趟次组段圈](?:跑了?)?$", before)
              or re.match(r"(?:[×*x]\s*\d|间歇|重复跑)", after)):
            role = "repetitions_m"
        elif after.startswith(("配速", "比赛配速")):
            role = "pace_m"
        else:
            role = "events_m"
        roles[role].add(meters)
    return {role: sorted(values) for role, values in roles.items()}


def target_events(text: str) -> list[int]:
    """单问配速时允许按参照项目查资料。只说工作段时，比赛项目仍未知。"""
    roles = distance_roles(text)
    return roles["events_m"] or (roles["pace_m"] if not roles["repetitions_m"] else [])


# 项目组只用于知识解释，不能把组内原则直接当成单项课表。
EVENT_GROUPS = {"middle_distance": {800, 1500}, "long_distance": {3000, 5000, 10000}}


def knowledge_scope(metadata: dict, content: str, title: str = "") -> str:
    """优先使用明确标注，未标注的旧资料按标题和正文保守推断，兼容已有数据库。"""
    if metadata.get("applicable_events"):
        return "event"
    heading = normalize_search_text(metadata.get("heading", ""))
    scope = metadata.get("scope")
    # 仅重判自动归为未知的基础方法章节。人工标注、明确项目及来源书名仍然优先。
    basic = heading.strip(" :") in {"有氧", "有氧训练", "一般耐力", "基础耐力", "恢复跑"}
    if scope and not (scope == "unknown" and basic and "scope" in metadata.get("auto_fields", [])
                      and not metadata.get("model_tagged")):
        return scope
    if heading in {"卷首资料", "目录", "参考文献"}:
        return "unknown"
    text = normalize_search_text(heading + "\n" + content)
    # 章节明确指向一类项目，正文可能比较另一类项目或含训练单趟距离。
    # 明确指向其他比赛的片段不按章节扩展。组级资料仅作背景。
    if "中跑" in heading and not re.search("长跑|长距离", heading):
        return "unknown" if set(target_events(text)) & EVENT_GROUPS["long_distance"] else "middle_distance"
    if basic:
        # “配速在10K至半马之间”和“10×1000”分别是参照和练习，不据此认定备赛项目。
        # 清理仅作用于判定用副本，原文、引文和显示位置保持不变。
        text = re.sub(r"配速(?:在|为|再)?\s*(?:3|5|10)k\s*[-~至到]\s*半马", "", text)
        text = re.sub(r"\d+\s*[×*x]\s*(?:1000|1500|2000|3000|5000|800)(?!\d)\s*(?:米|m)?", "", text)
        text = re.sub(r"(?<!\d)(?:1000|1500|2000|3000|5000|800)\s*(?:米|m)?\s*[×*x]\s*\d+", "", text)
    # 未声明比赛项目时，正文出现具体距离也可能是异项课例，不扩展到其它赛事。
    if re.search(r"(?<!\d)(?:800|[135]\s*000|1\s*500|10\s*000|(?:3|5|10)\s*(?:公里|千米|k))|短跑", text):
        return "unknown"
    if "中长跑" in text and not re.search(r"中跑|长跑", text.replace("中长跑", "")):
        return "general"
    middle = bool(re.search("中跑|中距离", text))
    long = bool(re.search("长跑|长距离", text.replace("中长跑", "")))
    if middle and long:
        return "unknown"
    if middle or long:
        return "middle_distance" if middle else "long_distance"
    if "中跑训练" in title:
        return "middle_distance"
    if "长跑训练" in title and "中长跑" not in title:
        return "long_distance"
    return "general" if re.search("训练|力量|耐力|恢复|阈值|摄氧量|技术|负荷", text) else "unknown"
