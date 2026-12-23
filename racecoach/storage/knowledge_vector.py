"""独立的离线语义检索。MySQL 保存向量，小型知识库使用 NumPy 精确计算余弦相似度。"""

import re
from pathlib import Path

import numpy as np

from racecoach.adapters.embedding import local_encoder
from racecoach.domain.knowledge import EVENT_GROUPS, normalize_search_text
from racecoach.storage.database import connect
from racecoach.storage.knowledge_search import _VISIBLE, _hit, _phase_match, _search_options

# 与关键词索引共用规范化的“小标题 + 正文”。改行号或仅变更分类不需要重新推理。
_INPUTS = """
    SELECT DISTINCT SHA2(f.terms,256) AS input_hash, f.terms
    FROM knowledge_fts f JOIN knowledge_chunk c ON c.id=f.chunk_id
    JOIN knowledge_document d ON d.id=c.document_id
    WHERE d.withdrawn_at IS NULL AND c.withdrawn_at IS NULL
      AND d.version=(SELECT MAX(v.version) FROM knowledge_document v WHERE v.source_key=d.source_key)
      AND JSON_EXTRACT(d.metadata_json,'$.allow_display')=CAST('true' AS JSON)
      AND JSON_LENGTH(d.metadata_json,'$.purposes')>0
"""
# 先复用现有查询的授权、版本、核实条件，再从缓存取向量。未建索引也要能看见缺口。
_CANDIDATES = f"""
    SELECT visible.*, v.embedding, v.dimensions
    FROM ({_VISIBLE}) visible
    LEFT JOIN knowledge_vector v ON v.input_hash=SHA2(visible.terms,256) AND v.model_key=%(model_key)s
"""


def _encode(model, texts, *, query=False):
    """校验模型输出行数和维度，排除零向量和非有限数，统一保存小端单精度单位向量。"""
    matrix = np.asarray(model.encode(texts, query=query), dtype="<f4")
    if matrix.shape != (len(texts), model.dimensions):
        raise ValueError("向量数量或维度与模型不一致。")
    norms = np.linalg.norm(matrix.astype(np.float64), axis=1, keepdims=True)
    if not np.isfinite(norms).all() or np.any(norms == 0):
        raise ValueError("模型返回无效向量，已停止。")
    return (matrix / norms).astype("<f4")


def _read_vector(blob, dimensions):
    """拒绝损坏的缓存。未归一化的向量会改变排名，不能直接参与点积。"""
    if blob is None or len(blob) != dimensions * 4:
        return None
    row = np.frombuffer(blob, dtype="<f4")
    return row if np.isclose(np.linalg.norm(row.astype(np.float64)), 1, atol=1e-5) else None


def build_vectors(path: Path, *, model=None) -> dict:
    """按模型和输入指纹增量建库。推理期间不锁业务表，发布前核对全部输入，异常整批回滚。"""
    model = model or local_encoder()
    with connect(path) as db:
        db.begin()
        inputs = dict(db.execute(_INPUTS))
        cached = db.execute("SELECT input_hash,embedding FROM knowledge_vector WHERE model_key=%s AND dimensions=%s",
                            (model.key, model.dimensions))
        valid = {key for key, blob in cached if key in inputs and _read_vector(blob, model.dimensions) is not None}

    pending = sorted(inputs.keys() - valid)
    rows = []
    for start in range(0, len(pending), 16):
        keys = pending[start:start+16]
        matrix = _encode(model, [inputs[k] for k in keys])
        rows.extend((model.key, k, model.dimensions, v.tobytes()) for k, v in zip(keys, matrix, strict=True))

    with connect(path) as db:
        db.begin_write()
        if inputs != dict(db.execute(_INPUTS)):
            raise ValueError("资料在计算期间发生变化，未发布本次向量，请重新建索引。")
        if rows:
            db.executemany("""
                INSERT INTO knowledge_vector(model_key,input_hash,dimensions,embedding)
                VALUES (%s,%s,%s,%s) AS incoming
                ON DUPLICATE KEY UPDATE dimensions=incoming.dimensions,embedding=incoming.embedding
            """, rows)
        # 同一内容可能被不同版本和文档共享。仅在不再有任何可见引用时清理。
        db.execute(f"""DELETE v FROM knowledge_vector v LEFT JOIN ({_INPUTS}) current_input
                       ON v.input_hash=current_input.input_hash WHERE current_input.input_hash IS NULL""")
    return dict(model=model.key, dimensions=model.dimensions, total=len(inputs), encoded=len(rows), reused=len(valid))


def search_vectors(path: Path, query: str, *, events_m=(), purpose="knowledge", model_use=False,
                   phase=None, top_k=20, model=None) -> dict:
    """将完整问题编码一次，按余弦相似度排序，返回原文和可重新核验的引用。分数不代表可信概率。"""
    if type(top_k) is not int or not 1 <= top_k <= 100:
        raise ValueError("返回数量须为 1 到 100 的整数。")
    if phase is not None and (not isinstance(phase, str) or len(phase) > 32 or "\x00" in phase):
        raise ValueError("训练阶段须为至多 32 字的文本。")
    phrases, options = _search_options([query], events_m, purpose, model_use)
    model = model or local_encoder()
    stage = normalize_search_text(phase or "").strip()
    options.update(phase=stage, display_required=True, expand=True)
    queries = _encode(model, phrases, query=True)
    with connect(path) as db:
        hits, missing = vector_candidates(db, phrases, events_m, options, top_k, model, queries)
    warnings = [f"{missing} 段资料缺少可用向量，请运行 build-vectors。"] if missing else []
    return dict(schema_version=1, status="ok" if hits else "knowledge_gap",
                data=dict(hits=hits), warnings=warnings)


def vector_candidates(db, phrases, events_m, options, limit, model, queries):
    """复用调用方的读事务和权限。多种问法取最高相似度，每个片段只占一个名次。"""
    stage = options["phase"]
    params = dict(options, model_key=model.key, has_events=False, display_required=True)
    allowed = {"general", *(k for k, members in EVENT_GROUPS.items() if members.intersection(events_m))}
    rows, vectors = [], []
    missing = 0
    # 语义相似不能替代明确数值。扩展问法省略百分比时仍以首个问题为准。
    percent = r"(?<![\d.])\d+(?:\.\d+)?\s*%"
    required = {v.replace(" ", "") for v in re.findall(percent, phrases[0])}
    for row in db.execute(_CANDIDATES, params):
        if required and not required.issubset(v.replace(" ", "") for v in re.findall(percent, row["terms"])):
            continue
        if events_m:
            hit = _hit(row)
            specific = set(hit["applicable_events"])
            background = options["expand"] and not specific and hit["scope"] in allowed
            if not background and not specific.intersection(events_m):
                continue
        if stage and not _phase_match(row, stage):
            continue
        value = _read_vector(row["embedding"], model.dimensions) if row["dimensions"] == model.dimensions else None
        if value is None:
            missing += 1
            continue
        rows.append(row)
        vectors.append(value)
    if not rows:
        return [], missing
    scores = np.clip(np.stack(vectors) @ queries.T, -1, 1).max(axis=1)
    order = sorted(range(len(rows)), key=lambda i: (-scores[i], rows[i]["id"]))
    return [dict(_hit(rows[i]), similarity=float(scores[i])) for i in order[:limit]], missing
