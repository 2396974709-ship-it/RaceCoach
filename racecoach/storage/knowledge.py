"""原子保存知识资料版本、原文及搜索索引，并管理撤回和索引重建。"""

import re
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from racecoach.domain.knowledge import EVENT_GROUPS, EVENTS, MAX_CHUNK_CHARS, PURPOSES, normalize_search_text
from racecoach.domain.knowledge_tags import PHASES, TOPICS, classify
from racecoach.storage.database import Connection, connect
from racecoach.storage.sync_jobs import digest, encode, now_utc, stamp


def _text(value: object, label: str, limit: int, *, optional: bool = False, verbatim: bool = False) -> str:
    """校验待保存文字的类型和长度。原文通过检查后保留所有字符。"""
    if not isinstance(value, str) or "\0" in value:
        raise ValueError(f"{label}格式无效。")
    result = value if verbatim else value.strip()
    if len(result) > limit or (not optional and not result.strip()):
        raise ValueError(f"{label}须为有效文字，最长 {limit} 字符。")
    return result


def _membership(values: object, choices: frozenset, label: str, member_type: type) -> list:
    """检查列表中每个值都受支持，并统一顺序以便重复导入时比较。"""
    if not isinstance(values, list) or any(type(value) is not member_type or value not in choices for value in values):
        raise ValueError(f"{label}包含不支持的值。")
    return sorted(set(values))


def _document_metadata(value: object) -> dict:
    """新资料默认允许模型使用。明确关闭的权限优先，错误的权限类型拒绝入库。"""
    if not isinstance(value, dict) or type(value.get("schema_version")) is not int or value["schema_version"] != 1:
        raise ValueError("资料登记信息缺少有效的 schema_version。")
    metadata = {"allow_model": True, **value}
    if any(type(metadata.get(flag)) is not bool for flag in ("allow_display", "allow_model")):
        raise ValueError("展示和模型使用权限须为布尔值。")
    metadata["purposes"] = _membership(value.get("purposes"), PURPOSES, "资料用途", str)
    if "source_sha256" in metadata:
        fingerprint = metadata["source_sha256"]
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", fingerprint):
            raise ValueError("原文件的 SHA-256 校验值无效。")
        metadata["source_sha256"] = fingerprint.lower()
    return metadata


def _chunk(value: object) -> dict:
    """校验单个片段并准备出库元数据，保留原文和书页、PDF 页码的区别。"""
    if not isinstance(value, dict):
        raise ValueError("知识片段须为对象。")
    allowed = {"topics", "phases", "scope", "heading", "locator", "content", "applicable_events", "evidence_status", "pdf_page", "book_page"}
    if set(value) - allowed:
        raise ValueError("知识片段包含未登记的字段。")
    # 手工校对状态只记录实际进度，缺省的内容不能标作已经人工核对。
    status = value.get("evidence_status", "lead")
    if status not in ("verified", "lead"):
        raise ValueError("知识片段须标记为已核对资料或查证线索。")
    content = _text(value.get("content"), "片段原文", MAX_CHUNK_CHARS, verbatim=True)
    metadata = {
        "schema_version": 1,
        "heading": _text(value.get("heading", ""), "片段小标题", 300, optional=True),
        "applicable_events": _membership(value.get("applicable_events"), EVENTS, "适用比赛项目", int),
        "evidence_status": status,
    }
    # 显式项目与项目组分开登记，避免把未知范围当成所有项目。
    scope = value.get("scope", "event" if metadata["applicable_events"] else "unknown")
    if (not isinstance(scope, str) or scope not in {*EVENT_GROUPS, "general", "event", "unknown"}
            or (scope == "event") != bool(metadata["applicable_events"])):
        raise ValueError("资料范围与适用比赛项目不一致。")
    for key, vocabulary in (("topics", TOPICS), ("phases", PHASES)):
        if key in value:
            metadata[key] = _membership(value[key], frozenset(vocabulary), key, str)
    if "scope" in value:
        metadata["scope"] = scope
    for field, label in (("pdf_page", "PDF 页序"), ("book_page", "书页")):
        page = value.get(field)
        if page is not None:
            if type(page) is not int or page < 1:
                raise ValueError(f"{label}须为正整数。")
            metadata[field] = page
    return {"locator": _text(value.get("locator"), "原文定位", 300), "content": content,
            "content_hash": sha256(content.encode("utf-8")).hexdigest(), "metadata": metadata}


def _prepare(document: object) -> tuple[dict, str]:
    """完整验证一份导入资料，返回规范化数据和版本指纹。此时尚未持有数据库锁。"""
    if not isinstance(document, dict) or set(document) != {"source_key", "title", "metadata", "chunks"}:
        raise ValueError("导入资料须包含来源编号、资料标题、登记信息和片段列表。")
    if not isinstance(document["chunks"], list) or not document["chunks"]:
        raise ValueError("至少需要一个知识片段。")
    chunks = [_chunk(item) for item in document["chunks"]]
    if len({(item["locator"], item["content_hash"]) for item in chunks}) != len(chunks):
        raise ValueError("同一原文位置有重复片段。")
    prepared = {
        "source_key": _text(document["source_key"], "资料来源编号", 240),
        "title": _text(document["title"], "资料标题", 300),
        "metadata": _document_metadata(document["metadata"]),
        "chunks": chunks,
    }
    try:
        return prepared, digest(prepared)
    except (TypeError, ValueError) as error:
        raise ValueError("资料登记信息须是可保存的 JSON 值。") from error


def _search_text(heading: str, content: str) -> str:
    """统一索引中的全角字形和大小写，原文仍保存在片段表。"""
    return normalize_search_text(f"{heading}\n{content}")


def _remove_indexes(db: Connection, source_key: str, *, only_withdrawn: bool = False) -> None:
    """移除一份资料的索引，或只移除同一资料中已经撤回的片段。"""
    db.execute("""
        DELETE FROM knowledge_fts WHERE chunk_id IN (
            SELECT c.id FROM knowledge_chunk c JOIN knowledge_document d ON d.id=c.document_id
            WHERE d.source_key=%s AND (%s=0 OR d.withdrawn_at IS NOT NULL OR c.withdrawn_at IS NOT NULL)
        )
        """, (source_key, only_withdrawn))


def import_knowledge(db_path: Path, document: dict) -> dict:
    """导入一个完整来源版本。重复内容返回现有版本，写入失败时原版本继续有效。"""
    prepared, fingerprint = _prepare(document)
    key = prepared["source_key"]
    metadata = prepared["metadata"]
    chunks = prepared["chunks"]
    with connect(db_path) as db:
        # 先拿写锁再决定最新版本，避免两个导入同时分配同一个版本号。
        db.begin_write()
        latest = db.execute("""
            SELECT id, version, content_hash, withdrawn_at FROM knowledge_document
            WHERE source_key=%s ORDER BY version DESC LIMIT 1
            """, (key,)).fetchone()
        if latest is not None and latest[2] == fingerprint:
            return {"document_id": latest[0], "source_key": key, "version": latest[1],
                    "chunk_count": len(chunks), "changed": False}
        if latest is not None and latest[3] is not None:
            raise ValueError("整个来源已撤回，不能通过重新导入恢复。")

        document_id = uuid4().hex
        version = 1 if latest is None else latest[1] + 1
        # 已撤回原文即使换了行号或被移到新的资料版本，也继续保持撤回。
        withdrawn = dict(db.execute("""
            SELECT c.content_hash, min(c.withdrawn_at)
            FROM knowledge_chunk c JOIN knowledge_document d ON d.id=c.document_id
            WHERE d.source_key=%s AND c.withdrawn_at IS NOT NULL GROUP BY c.content_hash
            """, (key,)))
        db.execute("""
            INSERT INTO knowledge_document(id, source_key, version, title, content_hash, metadata_json)
            VALUES (%s, %s, %s, %s, %s, %s)
            """, (document_id, key, version, prepared["title"], fingerprint, encode(metadata)))
        if latest is not None:
            _remove_indexes(db, key)
        can_index = metadata["purposes"] and (metadata["allow_display"] or metadata["allow_model"])
        for chunk in chunks:
            chunk_id = uuid4().hex
            withheld = withdrawn.get(chunk["content_hash"])
            # 默认推断结果不改变原文件指纹，重复导入旧版也不会制造新版本。
            chunk["metadata"] = classify(chunk["metadata"], chunk["content"], prepared["title"])
            db.execute("""
                INSERT INTO knowledge_chunk(id, document_id, locator, content_hash, content, metadata_json, withdrawn_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """, (chunk_id, document_id, chunk["locator"], chunk["content_hash"],
                      chunk["content"], encode(chunk["metadata"]), withheld))
            if can_index and withheld is None:
                db.execute("INSERT INTO knowledge_fts(chunk_id, terms) VALUES (%s, %s)",
                           (chunk_id, _search_text(chunk["metadata"]["heading"], chunk["content"])))
        return {"document_id": document_id, "source_key": key, "version": version,
                "chunk_count": len(chunks), "changed": True}


def withdraw_knowledge(db_path: Path, source_key: str, *, chunk_id: str | None = None) -> dict:
    """撤回整个来源或来源内的一段原文。同文片段一并撤回，返回本次更新行数。"""
    key = _text(source_key, "资料来源编号", 240)
    if chunk_id is not None:
        chunk_id = _text(chunk_id, "片段编号", 240)
    with connect(db_path) as db:
        db.begin_write()
        now = stamp(now_utc())
        if chunk_id is None:
            if db.execute("SELECT 1 FROM knowledge_document WHERE source_key=%s", (key,)).fetchone() is None:
                raise ValueError("找不到指定资料来源。")
            changed = db.execute("""
                UPDATE knowledge_document SET withdrawn_at=%s WHERE source_key=%s AND withdrawn_at IS NULL
                """, (now, key)).rowcount
        else:
            selected = db.execute("""
                SELECT c.content_hash FROM knowledge_chunk c JOIN knowledge_document d ON d.id=c.document_id
                WHERE c.id=%s AND d.source_key=%s
                """, (chunk_id, key)).fetchone()
            if selected is None:
                raise ValueError("找不到此资料中的指定片段。")
            changed = db.execute("""
                UPDATE knowledge_chunk SET withdrawn_at=%s WHERE content_hash=%s AND withdrawn_at IS NULL
                  AND document_id IN (SELECT id FROM knowledge_document WHERE source_key=%s)
                """, (now, selected[0], key)).rowcount
        _remove_indexes(db, key, only_withdrawn=True)
        return {"source_key": key, "chunk_id": chunk_id, "changed": changed}


def rebuild_knowledge_index(db_path: Path) -> dict:
    """从当前有权限使用且未撤回的资料重建索引，成功后返回索引片段数。"""
    with connect(db_path) as db:
        db.begin_write()
        db.execute("DELETE FROM knowledge_fts")
        rows = db.execute("""
            SELECT c.id, JSON_VALUE(c.metadata_json, '$.heading'), c.content
            FROM knowledge_chunk c JOIN knowledge_document d ON d.id=c.document_id
            WHERE d.withdrawn_at IS NULL AND c.withdrawn_at IS NULL
              AND d.version=(SELECT max(v.version) FROM knowledge_document v WHERE v.source_key=d.source_key)
              AND JSON_TYPE(JSON_EXTRACT(d.metadata_json, '$.purposes'))='ARRAY'
              AND JSON_LENGTH(d.metadata_json, '$.purposes') > 0
              AND (JSON_EXTRACT(d.metadata_json, '$.allow_display')=CAST('true' AS JSON)
                OR JSON_EXTRACT(d.metadata_json, '$.allow_model')=CAST('true' AS JSON))
            """)
        # 驱动对空批次返回 -1。按实际准备的片段计数，全部撤回时应为 0。
        entries = [(key, _search_text(heading or "", content)) for key, heading, content in rows]
        if entries:
            db.executemany("INSERT INTO knowledge_fts(chunk_id, terms) VALUES (%s, %s)", entries)
        return {"chunk_count": len(entries)}
