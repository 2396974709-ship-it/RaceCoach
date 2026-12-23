"""本地知识标签维护。先计算候选，模型只处理获准的含糊片段，统一复查后再写库。"""

import json
from pathlib import Path

from racecoach.application.skills import ROOT
from racecoach.domain.knowledge import knowledge_scope, target_events
from racecoach.domain.knowledge_tags import EXCLUDED, PHASES, TOPICS, classify
from racecoach.storage.database import connect
from racecoach.storage.sync_jobs import encode

# 使用当前索引和来源版本，撤回或不可检索的片段不参与更新。
_CURRENT = """
    SELECT c.id,c.metadata_json,c.content,d.title,d.metadata_json AS permissions
    FROM knowledge_chunk c JOIN knowledge_fts f ON f.chunk_id=c.id
    JOIN knowledge_document d ON d.id=c.document_id
    WHERE d.withdrawn_at IS NULL AND c.withdrawn_at IS NULL
      AND d.version=(SELECT MAX(v.version) FROM knowledge_document v WHERE v.source_key=d.source_key)
    ORDER BY c.id
"""


def _suggest(model, batch: list[dict]) -> None:
    """受控词表与逐字证据检查。模型不可改写原文、核实状态、项目或已有人工标签。"""
    instruction = (ROOT / "shared/classify-knowledge.md").read_text(encoding="utf8")
    items = [{"i": i, "title": entry["title"], "heading": entry["after"].get("heading", ""),
              "content": entry["content"]} for i, entry in enumerate(batch)]
    reply = model.complete(instruction, {"topics": list(TOPICS), "phases": list(PHASES), "items": items}, 25)
    suggestions = reply.get("items")
    if not isinstance(suggestions, list) or len(suggestions) != len(items):
        raise ValueError("分类结果不完整，未写入。")
    for i, (entry, proposed) in enumerate(zip(batch, suggestions, strict=True)):
        if not isinstance(proposed, dict) or type(proposed.get("i")) is not int or proposed["i"] != i:
            raise ValueError("分类编号不匹配，未写入。")
        info = entry["after"]
        for field, vocabulary in (("topics", TOPICS), ("phases", PHASES)):
            labels = proposed.get(field)
            if not isinstance(labels, list) or any(not isinstance(t, str) or t not in vocabulary for t in labels):
                raise ValueError("分类包含未登记的标签，未写入。")
            if field in info["auto_fields"]:
                info[field] = sorted(set(info[field]).union(labels))
        # 只允许将写明对象的通用背景从未知中找回，不由模型授予专项处方资格。
        info["model_tagged"] = True
        scope = proposed.get("scope")
        proof = proposed.get("proof")
        if (info["scope"] == "unknown" and "scope" in info["auto_fields"]
                and not target_events(items[i]["heading"] + "\n" + entry["content"])
                and isinstance(proof, str) and 0 < len(proof) <= 80 and proof in entry["content"]):
            middle = "中跑" in proof or "中距离" in proof
            long = "长跑" in proof.replace("中长跑", "") or "长距离" in proof
            if ((scope == "general" and (middle and long or "中长跑" in proof))
                    or (scope == "middle_distance" and middle and not long)
                    or (scope == "long_distance" and long and not middle)):
                info["scope"] = scope


def classify_library(path: Path, *, apply: bool = False, model=None) -> dict:
    """补全现有版本缺少的属性。默认只预览，失败时整批回滚。模型调用不占写锁。"""
    with connect(path) as db:
        rows = [dict(row) for row in db.execute(_CURRENT)]
    entries, pending = [], []
    for row in rows:
        before = json.loads(row["metadata_json"])
        after = classify(before, row["content"], row["title"])
        entry = dict(row, before=before, after=after)
        permission = json.loads(row["permissions"])
        if (model and before.get("heading") not in EXCLUDED and not before.get("model_tagged")
                and after["auto_fields"] and after["scope"] == "unknown"
                and permission.get("allow_model") is True and permission.get("allow_display") is True
                and "knowledge" in permission.get("purposes", [])):
            pending.append(entry)
        entries.append(entry)
    for start in range(0, len(pending), 6):
        _suggest(model, pending[start:start+6])
    changes = [entry for entry in entries if entry["after"] != entry["before"]]
    if changes and apply:
        with connect(path) as db:
            db.begin_write()
            # 等待模型期间可能发生重新导入、核实或撤回，不能把旧登记信息写回。
            if rows != [dict(row) for row in db.execute(_CURRENT + " FOR UPDATE")]:
                raise ValueError("分类期间知识库发生变化，请重新执行。")
            db.executemany("UPDATE knowledge_chunk SET metadata_json=%s WHERE id=%s",
                           [(encode(item["after"]), item["id"]) for item in changes])
    return {"applied": apply, "total": len(rows), "changed": len(changes), "model_items": len(pending),
            "scope_changes": [{"heading": item["after"].get("heading"), "scope": item["after"]["scope"]}
                              for item in changes if item["after"]["scope"] != knowledge_scope(
                                  item["before"], item["content"], item["title"])]}
