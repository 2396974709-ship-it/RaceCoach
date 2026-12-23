"""按任务权限从 MySQL 查本地知识片段，返回可追溯的原文和出处。"""

import json
from racecoach.domain.rrf import fuse_rankings
import re
from math import log
from collections.abc import Sequence
from hashlib import sha256
from itertools import zip_longest
from pathlib import Path

from racecoach.domain.knowledge import EVENT_GROUPS, knowledge_scope, EVENTS, MAX_QUERIES, PROJECT_WORD, PURPOSES, event_meters, normalize_search_text
from racecoach.domain.knowledge_tags import RELATED, phase_tags, query_tags
from racecoach.storage.database import Connection, Row, connect

MAX_QUERY_LENGTH = 200
MAX_HITS = 8
# 模型偶尔仍把阶段和输出格式粘在主题上。只拆明确的修饰语，避免任意拆字扩大检索。
_PHASE = re.compile(r"赛前|赛后|专项准备期|准备期|比赛期|过渡期|恢复期|基础期|专项期")
_FORMAT = re.compile(r"(?:的?(?:训练课表|训练课|课表|课例|一堂课|例子|示例|样例|举例|课))+$")

# 在排序和截取之前过滤，撤回或未授权的行既不返回，也不占用八段名额。
_FIELDS = """
    SELECT c.id, d.title, d.version, d.source_key, c.locator, c.content_hash,
           c.content, c.metadata_json
"""
_CURRENT = """
    JOIN knowledge_document d ON d.id = c.document_id
    WHERE c.withdrawn_at IS NULL AND d.withdrawn_at IS NULL
      AND d.version = (SELECT MAX(previous.version) FROM knowledge_document previous
                       WHERE previous.source_key = d.source_key)
      AND JSON_CONTAINS(d.metadata_json, JSON_QUOTE(%(purpose)s), '$.purposes') = 1
"""
_VISIBLE = _FIELDS + """
    , f.terms, (%(phase)s <> '' AND INSTR(f.terms, %(phase)s)>0) AS phase_match
    FROM knowledge_fts f JOIN knowledge_chunk c ON c.id=f.chunk_id
""" + _CURRENT + """
      AND JSON_EXTRACT(d.metadata_json, %(permission)s) = CAST('true' AS JSON)
      AND (%(display_required)s = 0 OR JSON_EXTRACT(d.metadata_json,'$.allow_display') = CAST('true' AS JSON))
      AND (%(verified_only)s = 0 OR JSON_VALUE(c.metadata_json,'$.evidence_status') = 'verified')
      AND (%(has_events)s = 0 OR (
          JSON_TYPE(JSON_EXTRACT(c.metadata_json,'$.applicable_events'))='ARRAY'
          AND JSON_OVERLAPS(JSON_EXTRACT(c.metadata_json,'$.applicable_events'), CAST(%(events)s AS JSON))))
"""


def _scope(row: Row) -> str:
    """搜索与引用复查共用范围判定，旧资料无需重导。"""
    return knowledge_scope(json.loads(row["metadata_json"]), row["content"], row["title"])


def _search_options(queries: Sequence[str], events_m: Sequence[int], purpose: str,
                    model_use: bool) -> tuple[list[str], dict]:
    """校验工具输入并准备固定参数，项目范围以调用方确认的字段为准。"""
    if (not isinstance(queries, Sequence) or isinstance(queries, (str, bytes))
            or not 1 <= len(queries) <= MAX_QUERIES):
        raise ValueError(f"请提供 1 到 {MAX_QUERIES} 条搜索词。")
    if not isinstance(purpose, str) or purpose not in PURPOSES or type(model_use) is not bool:
        raise ValueError("资料用途或使用权限参数不正确。")
    if (not isinstance(events_m, Sequence) or isinstance(events_m, (str, bytes))
            or len(events_m) > len(EVENTS)
            or any(type(event) is not int or event not in EVENTS for event in events_m)):
        raise ValueError("项目只能选 800、1500、3000、5000 或 10000 米。")

    phrases: list[str] = []
    for query in queries:
        if not isinstance(query, str) or len(query) > MAX_QUERY_LENGTH or "\x00" in query:
            raise ValueError("每条搜索词须是至多 200 字的有效文本。")
        phrase = " ".join(normalize_search_text(query).split())
        if not phrase or len(phrase) > MAX_QUERY_LENGTH:
            raise ValueError("每条搜索词须是 1 到 200 字。")
        if phrase not in phrases:
            phrases.append(phrase)

    planning = purpose in {"plan", "review"}
    return phrases, {
        "permission": "$.allow_model" if model_use else "$.allow_display",
        "purpose": purpose,
        # 问答和单课解释可查获准的笔记及扫描原文。排课和计划复核只用已核对内容。
        "verified_only": planning,
        "has_events": bool(events_m),
        "events": json.dumps(list(events_m)),
    }


def _phase_match(row: Row, phase: str) -> bool:
    """原文阶段和规范标签任选其一命中。标签不覆盖原文。"""
    if row["phase_match"]:
        return True
    return bool(phase and set(phase_tags(phase)).intersection(json.loads(row["metadata_json"]).get("phases", [])))


def _find(db: Connection, words: list[str], options: dict) -> list[Row]:
    """在相同授权和项目范围下，同时匹配正文、主题和部分关键词。"""
    params = dict(options)
    sql = _VISIBLE
    long_words = [word for word in words if len(word) >= 3]
    checks = []
    for index, word in enumerate(words):
        params[f"w{index}"] = word
        checks.append(f"(INSTR(f.terms, %(w{index})s)>0)")
    # 只将纯汉字交给全文语法，用户提供的运算符、英文缩写等不会被解析为指令。
    chinese = [word for word in long_words if re.fullmatch(r"[\u4e00-\u9fff]+", word)]
    exact = " AND ".join(checks)
    if chinese and options["ngram_size"] <= min(map(len, chinese)):
        params["match"] = " ".join(f'+"{word}"' for word in chinese)
        exact += " AND MATCH(f.terms) AGAINST (%(match)s IN BOOLEAN MODE)"
    alternatives = [exact]
    # 组合搜索也能用同义标签，但每个条件都要满足。例如“抗阻训练 专项配速”
    # 可匹配同时标注“力量训练”和“专项速度”的段落，不能只命中其中一个。
    tags = set()
    combined = checks.copy()
    for i, word in enumerate(words):
        if labels := query_tags(word):
            tags.update(labels)
            params[f"topics{i}"] = json.dumps(labels)
            match = f"JSON_OVERLAPS(JSON_EXTRACT(c.metadata_json,'$.topics'),CAST(%(topics{i})s AS JSON))"
            combined[i] = f"({checks[i]} OR {match})"
    if tags:
        alternatives.append(" AND ".join(combined))
    # 两个必要条件仍须同时满足。三个以上独立词允许少一个，数字、距离不放宽。
    if options["expand"] and 3 <= len(words) <= 6 and all(
            len(w) >= 2 and not re.search(r"\d", w) for w in words):
        alternatives.append("(" + "+".join(checks) + f") >= {len(words)-1}")
    sql += " AND (" + " OR ".join(alternatives) + ")"
    if options.get("background"):
        # 背景只从未指定单项的资料中选，不能放宽模型权限。
        sql += " AND JSON_LENGTH(c.metadata_json,'$.applicable_events')=0"
    rows = db.execute(sql, params).fetchall()
    if not rows:
        return []
    topic = max(words, key=len)
    weights = {}
    if long_words:
        # 复用原先按三字窗口计长度的 BM25，避免更换索引后把同一批资料的顺序打乱。
        counts = ", ".join(f"COUNT(IF(INSTR(terms,%s)>0,1,NULL)) AS hits{i}" for i in range(len(long_words)))
        size, average, *hits = db.execute(
            f"SELECT COUNT(*), AVG(GREATEST(CHAR_LENGTH(terms)-2,0)), {counts} FROM knowledge_fts",
            long_words).fetchone()
        weights = {word: max(1e-6, log((size - n + 0.5)/(n + 0.5))) for word, n in zip(long_words, hits)}

    def rank(row: Row) -> tuple:
        """阶段、定义和标题优先。同等条件按相关度排序，最终用片段编号稳定顺序。"""
        text = row["terms"]
        if weights:
            norm = 1.2 * (0.25 + 0.75 * (len(text) - 2) / max(1, float(average)))
            score = sum(weight * freq * 2.2 / (freq + norm)
                        for word, weight in weights.items() if (freq := text.count(word)))
        else:
            score = sum(text.count(word) for word in words)
        literal = all(word in text for word in words)
        tagged = bool(tags and tags.intersection(json.loads(row["metadata_json"]).get("topics", [])))
        # 训练方法优先于贡献度排名、战术讨论。定义和精确命中仍优先，不从数字推导剂量。
        method = topic in RELATED and re.search(r"间歇时间|练习时间|每组|组间|持续跑:|放松恢复|训练方式", text)
        return (not _phase_match(row, options["phase"]), not literal, topic + "是指" not in text,
                not method,
                topic not in text.partition("\n")[0], not tagged,
                options["prefer_verified"] and json.loads(row["metadata_json"]).get("evidence_status") != "verified",
                -score, row["id"])

    return sorted(rows, key=rank)


def _question_topic(subject: str) -> str:
    """本机直接提问时去掉固定问法。保留实际训练条件，只移除明确的比赛倒计时前言。"""
    text = subject.rstrip(" ?。!")
    if not text.endswith(("吗", "呢", "是什么")) and not subject.endswith("?") and not text.startswith(
            ("什么是", "如何", "怎样", "怎么", "请问")):
        return subject
    # 到比赛还有几天仍由原问题交给模型判断。项目已单列，未识别的其它距离不得抹掉。
    text = re.sub(r"^(?:我)?(?:正在)?(?:准备|备战|参加)(?:一场)?\s*比赛[, ]+"
                  r"\d+天后(?:就)?(?:要)?比赛了?[, ]+", "", text)
    text = re.sub(r"^(?:请问)?(?:我)?(?:现在)?(?:应该|能否|是否适合|可以)?"
                  r"(?:如何|怎样|怎么|什么是)?(?:发展|提高|进行|安排)?(?:一堂|一次)?", "", text).strip()
    text = re.sub(r"(?:是什么|吗|呢)$", "", text).strip()
    return text if len(text) >= 2 else subject


def _topic_words(phrase: str, events_m: Sequence[int], phase: str) -> tuple[str, ...]:
    """按主题找原文，阶段可出现在同段的其他位置，课表等输出格式可省略。"""
    # 项目已经在 SQL 中单独限制，资料无须在正文中重复写出该距离。
    subject = PROJECT_WORD.sub(lambda m: " " if event_meters(m) in events_m else m[0], phrase).strip()
    subject = _question_topic(subject)
    subject = _FORMAT.sub("", subject).strip() or subject or phrase
    if phase and (not query_tags(subject) or phase == "赛前"):
        # 「赛前专项强度」也能匹配标题是「专项强度」、正文写「赛前」的片段。
        topic = subject.replace(phase, " ").strip().strip("的")
        if len(topic) >= 2 and topic not in {"训练", "安排", "计划", "方法"}:
            subject = topic
    return tuple(dict.fromkeys(subject.split()))


def _hit(row: Row) -> dict:
    """从原文表取得本次用途获准读取的内容和位置。"""
    metadata = json.loads(row["metadata_json"])
    events = metadata.get("applicable_events")
    hit = {
        "id": row["id"], "title": row["title"], "document_version": row["version"],
        "source_key": row["source_key"], "locator": row["locator"],
        "heading": metadata.get("heading", ""), "content_hash": row["content_hash"],
        "scope": _scope(row), "excerpt": row["content"], "applicable_events": events if isinstance(events, list) else [],
        "evidence_status": "verified" if metadata.get("evidence_status") == "verified" else "lead",
    }
    for field in ("topics", "phases"):
        if field in metadata:
            hit[field] = metadata[field]
    for field in ("pdf_page", "book_page"):
        page = metadata.get(field)
        if type(page) is int and page > 0:
            hit[field] = page
    return hit


def _semantic(db, phrases, events_m, options):
    """无模型或索引时保留关键词结果，不把缺失的向量当作低分参与排序。"""
    if not db.execute("SELECT 1 FROM knowledge_vector LIMIT 1").fetchone():
        return [], "尚未建立向量索引，本次仅用关键词。"
    try:
        from racecoach.storage.knowledge_vector import _encode, local_encoder, vector_candidates
        model = local_encoder()
    except Exception:
        return [], "本地向量模型加载失败，本次仅用关键词。"
    try:
        queries = _encode(model, phrases, query=True)
    except Exception:
        return [], "向量编码失败，本次仅用关键词。"
    # 数据库查询放在推理异常处理之外，数据库错误不能静默跳过。
    hits, missing = vector_candidates(db, phrases, events_m, options, MAX_HITS, model, queries)
    # 相似度只用于向量榜内部排序，沿用原有引用和工具输出结构。
    for hit in hits:
        hit.pop("similarity")
    return hits, f"{missing} 段资料缺少向量，请运行 build-vectors。" if missing else ""


def search_knowledge(db_path: Path, queries: Sequence[str], *, events_m: Sequence[int] = (),
                     purpose: str = "knowledge", model_use: bool = False,
                     display_required: bool = False, prefer_verified: bool = False,
                     phase: str | None = None, allow_background: bool = False,
                     hybrid: bool = True) -> dict:
    """默认融合两路排名，hybrid=False 用于单独评估关键词。最多返回八段。"""
    phrases, options = _search_options(queries, events_m, purpose, model_use)
    if phase is not None and (not isinstance(phase, str) or len(phase) > 32 or "\x00" in phase):
        raise ValueError("训练阶段须为至多 32 字的文本。")
    # 没有模型时，仍能从紧凑搜索词里认出常见阶段。
    stage = _PHASE.search(" ".join(phrases))
    phase = normalize_search_text(phase or "").strip() or (stage[0] if stage else "")
    options.update(display_required=display_required, prefer_verified=prefer_verified, phase=phase,
                   expand=allow_background)
    # 多组搜法可能只差重复词。先去重，防止同一词重复计算部分匹配。
    groups = dict.fromkeys(tuple(dict.fromkeys(_topic_words(phrase, events_m, phase))) for phrase in phrases)
    found: dict[str, Row] = {}
    with connect(db_path) as db:
        # 多条搜法共用一个读取时点，避免一次请求混入导入或撤回前后的资料。
        db.begin()
        options["ngram_size"] = db.execute("SELECT @@ngram_token_size").fetchone()[0]
        # 兼项逐个查，再轮流取结果。热门项目不能挤掉另一项的全部依据。
        scopes = [{**options, "events": json.dumps([event])} for event in dict.fromkeys(events_m)] or [options]
        # 同一读事务内同时考虑单项、项目组和通用原理，无需等单项查空。
        # 查询范围由调用方决定。用途、授权和资料核实状态仍由 SQL 独立检查。
        if allow_background and events_m:
            applicable = {name for name, members in EVENT_GROUPS.items() if members.intersection(events_m)}
            scopes.append({**options, "has_events": False, "background": applicable | {"general"}})
        if allow_background:
            # 原短语仍优先。仅去掉泛化后缀，保留至少两个字的核心词，避免任意拆字。
            for words in list(groups):
                relaxed = tuple(dict.fromkeys(re.sub(r"(?<=..)(?:训练|练习|方法|安排)$", "", w) for w in words))
                if relaxed != words and all(len(w) >= 2 and not _PHASE.fullmatch(w) for w in relaxed):
                    groups.setdefault(relaxed)

            # 仅扩展独立主题，不拆多条件、数字或跨项目查询。直接命中与补查共用同一快照。
            for words in list(groups):
                if len(words) == 1:
                    for term in RELATED.get(words[0], ()):
                        groups.setdefault((term,))

        def collect(alternatives: Sequence[tuple[str, ...]]) -> None:
            """在同一份资料中按项目和搜法轮流取结果，保留原有权限、阶段与条数限制。"""
            pools = []
            for scope in scopes:
                batches = [_find(db, list(words), scope) for words in alternatives]
                categories = scope.get("background", set())
                for category in sorted(categories - {"general"}) + (["general"] if categories else [None]):
                    # 分范围匹配阶段，专项的阶段命中不会挤掉没有限定阶段的通用解释。
                    selected = [[row for row in rows if not category or _scope(row) == category]
                                for rows in batches]
                    if phase:
                        exact = [[row for row in rows if _phase_match(row, phase)] for rows in selected]
                        selected = exact if any(exact) else [
                            [row for row in rows if not _PHASE.search(row["terms"])
                             and not json.loads(row["metadata_json"]).get("phases")] for rows in selected]
                    # 先在同一范围内轮流取不同搜法，再轮流取各范围，防止五种搜法挤掉通用依据。
                    pool = {}
                    for turn in zip_longest(*selected):
                        for row in turn:
                            if row is not None:
                                pool.setdefault(row["id"], row)
                        if len(pool) >= MAX_HITS:
                            break
                    pools.append(list(pool.values())[:MAX_HITS])
            for group in zip_longest(*pools):
                for row in group:
                    if row is not None and len(found) < MAX_HITS:
                        found.setdefault(row["id"], row)
                if len(found) == MAX_HITS:
                    break

        collect(list(groups))
        if allow_background and not found:
            # 只在原查询落空时尝试一次。两个主题必须同段出现，不能只搜到其中一个。
            pairs = []
            for words in groups:
                if len(words) == 1:
                    match = re.fullmatch(r"(.{2,}?)(?:后的|前的|与|和)(.{2,}?)(?:的搭配|的关系)?", words[0])
                    if match and match.groups() not in pairs:
                        pairs.append(match.groups())
            if pairs:
                collect(pairs[:MAX_QUERIES])
        semantic, warning = _semantic(db, phrases, events_m, options) if hybrid else ([], "")
    hits = [_hit(row) for row in found.values()]
    if semantic:
        hits = fuse_rankings(hits, semantic, limit=MAX_HITS)
    # 明确问定义时，再跨项目范围重排已获准的候选。训练课例不应排在直接定义前面。
    if len(phrases) == 1 and re.search(r"什么是|是什么", phrases[0]):
        words = next(iter(groups))
        if len(words) == 1:
            marker = words[0] + "是指"
            hits.sort(key=lambda h: marker not in re.sub(r"\s+", "", normalize_search_text(h["excerpt"])))
    if prefer_verified:
        hits.sort(key=lambda hit: hit["evidence_status"] != "verified")
    warnings = []
    if hits and events_m and all(not hit["applicable_events"] for hit in hits):
        warnings.append("仅找到通用资料，无法证明适用于指定比赛项目。")
    if not hits:
        warnings.append("没有找到符合本次用途和范围的资料。")
    elif any(hit["evidence_status"] == "lead" and "pdf_page" in hit for hit in hits):
        warnings.append("部分文字来自扫描识别，数字和单位可能有误。")
    if warning:
        warnings.append(warning)
    return {"schema_version": 1, "status": "ok" if hits else "knowledge_gap",
            "data": {"hits": hits}, "warnings": warnings}


def checked_knowledge(db: Connection, snapshots: Sequence[dict], *, model_use: bool = False,
                      purpose: str = "knowledge") -> list[dict]:
    """按搜索时的片段编号、版本和正文指纹重读原文。调用方控制核对所在的事务。"""
    if purpose not in PURPOSES:
        raise ValueError("资料用途不正确。")
    if not snapshots:
        return []
    sql = _FIELDS + "FROM knowledge_chunk c" + _CURRENT + """
        AND c.id IN %(ids)s
        AND JSON_EXTRACT(d.metadata_json,'$.allow_display')=CAST('true' AS JSON)
        AND (%(model_use)s=0 OR JSON_EXTRACT(d.metadata_json,'$.allow_model')=CAST('true' AS JSON))
    """
    rows = db.execute(sql, {"ids": tuple(item["id"] for item in snapshots),
                            "purpose": purpose, "model_use": model_use})
    current = {row["id"]: _hit(row) for row in rows}
    checked = []
    for snapshot in snapshots:
        hit = current.get(snapshot["id"])
        if (hit and (purpose not in {"plan", "review"} or hit["evidence_status"] == "verified")
                and hit["document_version"] == snapshot["document_version"]
                and hit["evidence_status"] == snapshot["evidence_status"]
                and hit["applicable_events"] == snapshot.get("applicable_events", hit["applicable_events"])
                and hit["scope"] == snapshot.get("scope", hit["scope"])
                and hit["heading"] == snapshot.get("heading", hit["heading"])
                and hit["locator"] == snapshot["locator"]
                and hit["content_hash"] == snapshot["content_hash"]
                and sha256(hit["excerpt"].encode("utf-8")).hexdigest() == hit["content_hash"]):
            checked.append(hit)
    return checked
