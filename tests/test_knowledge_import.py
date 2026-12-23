"""验证知识资料导入、重复提交、事务回滚及撤回在现有 MySQL 表中的行为。"""

import json
import pymysql
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from racecoach.storage.database import connect, prepare_database
from racecoach.storage.knowledge import import_knowledge, rebuild_knowledge_index, withdraw_knowledge


@pytest.fixture
def db_path(mysql_config: Path) -> Path:
    """为每个测试准备独立的现行数据库。"""
    path = mysql_config
    prepare_database(path)
    return path


def _document(content: str = "　Ａ组练习有完整原文。\n", *, locator: str = "书页 61", key: str = "book") -> dict:
    """返回只有一个片段的资料包，允许测试替换原文、位置或来源。"""
    return {
        "source_key": key,
        "title": "本机教材",
        "metadata": {
            "schema_version": 1,
            "allow_display": True,
            "allow_model": False,
            "purposes": ["plan", "knowledge"],
        },
        "chunks": [{
            "heading": "测试小标题",
            "locator": locator,
            "content": content,
            "applicable_events": [1500, 800],
            "evidence_status": "verified",
            "book_page": 61,
            "pdf_page": 68,
        }],
    }


def _rows(db_path: Path) -> tuple[int, int, list]:
    """查看资料版本、原文行数和索引内容，便于对照数据库是否同时更新。"""
    with connect(db_path) as db:
        count_documents = db.execute("SELECT count(*) FROM knowledge_document").fetchone()[0]
        count_chunks = db.execute("SELECT count(*) FROM knowledge_chunk").fetchone()[0]
        indexes = db.execute("SELECT terms FROM knowledge_fts ORDER BY terms").fetchall()
    return count_documents, count_chunks, indexes


def test_knowledge_import_keeps_original_and_activates_only_latest(db_path: Path) -> None:
    """原文与索引分别保存，重复导入不增加版本，更新后只搜索最新版。"""
    source = _document()
    first = import_knowledge(db_path, source)
    source["metadata"]["purposes"].reverse()
    source["chunks"][0]["applicable_events"].reverse()
    repeated = import_knowledge(db_path, source)
    assert first["changed"] and not repeated["changed"]
    assert first["document_id"] == repeated["document_id"]
    assert _rows(db_path) == (1, 1, [("测试小标题\n a组练习有完整原文。\n",)])

    with connect(db_path) as db:
        original, metadata = db.execute("SELECT content, metadata_json FROM knowledge_chunk").fetchone()
    assert original == source["chunks"][0]["content"]
    assert json.loads(metadata) == {"schema_version": 1, "heading": "测试小标题", "scope": "event", "applicable_events": [800, 1500],
                                    "evidence_status": "verified", "pdf_page": 68, "book_page": 61,
                                    "topics": [], "phases": [], "auto_fields": ["scope", "topics", "phases"]}

    latest = import_knowledge(db_path, _document("更新后的原文。"))
    assert latest["changed"] and latest["version"] == 2
    assert _rows(db_path) == (2, 2, [("测试小标题\n更新后的原文。",)])


def test_knowledge_insert_failure_rolls_back_new_version_and_index(db_path: Path) -> None:
    """模拟写片段失败，确认已经开始替换的旧索引也会回滚。"""
    import_knowledge(db_path, _document())
    before = _rows(db_path)
    with connect(db_path) as db:
        db.execute("""
            CREATE TRIGGER test_import_failure BEFORE INSERT ON knowledge_chunk
            FOR EACH ROW BEGIN IF NEW.locator = '故障样例' THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='test_import_failure'; END IF; END
            """)
    with pytest.raises(pymysql.Error, match="test_import_failure"):
        import_knowledge(db_path, _document("准备写入新版本。", locator="故障样例"))
    assert _rows(db_path) == before


def test_default_model_permission_is_explicit_in_database(db_path: Path) -> None:
    """默认可发给模型，但不伪造校对状态。显式关闭权限仍然生效。"""
    source = _document()
    del source["metadata"]["allow_model"]
    del source["chunks"][0]["evidence_status"]
    import_knowledge(db_path, source)
    source["metadata"]["allow_model"] = False
    import_knowledge(db_path, source)
    with connect(db_path) as db:
        values = db.execute("""SELECT JSON_EXTRACT(d.metadata_json, '$.allow_model')=CAST('true' AS JSON),
                             JSON_VALUE(c.metadata_json, '$.evidence_status')
                             FROM knowledge_document d JOIN knowledge_chunk c ON d.id=c.document_id
                             ORDER BY d.version""").fetchall()
    assert values == [(1, "lead"), (0, "lead")]


@pytest.mark.parametrize("case", ["missing_auth", "invalid_model", "overflow", "event", "page", "duplicate", "empty"])
def test_invalid_knowledge_import_leaves_database_alone(db_path: Path, case: str) -> None:
    """常见不合法的资料包在写入前就被拒绝，数据库保持原样。"""
    import_knowledge(db_path, _document())
    before = _rows(db_path)
    source = _document()
    match case:
        case "missing_auth":
            source["metadata"].pop("allow_display")
        case "invalid_model":
            source["metadata"]["allow_model"] = "false"
        case "overflow":
            source["chunks"][0]["content"] = "字" * 801
        case "event":
            source["chunks"][0]["applicable_events"] = [100]
        case "page":
            source["chunks"][0]["book_page"] = 0
        case "duplicate":
            source["chunks"] *= 2
        case "empty":
            source["chunks"] = []
    with pytest.raises(ValueError):
        import_knowledge(db_path, source)
    assert _rows(db_path) == before


def test_concurrent_knowledge_import_assigns_one_version(db_path: Path) -> None:
    """并发导入内容相同的同一资料时，只有一份版本和索引生效。"""
    source = _document()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(import_knowledge, db_path, source) for _ in range(2)]
        results = [future.result() for future in futures]
    assert sum(result["changed"] for result in results) == 1
    assert len({result["document_id"] for result in results}) == 1
    assert _rows(db_path)[:2] == (1, 1)


def test_knowledge_withdrawal_is_preserved_during_version_update_and_rebuild(db_path: Path) -> None:
    """索引重建和新版本都不复活同一来源被撤回的原文或资料。"""
    import_knowledge(db_path, _document())
    with connect(db_path) as db:
        chunk_id = db.execute("SELECT id FROM knowledge_chunk").fetchone()[0]
    assert withdraw_knowledge(db_path, "book", chunk_id=chunk_id)["changed"] == 1
    assert withdraw_knowledge(db_path, "book", chunk_id=chunk_id)["changed"] == 0
    source = _document(locator="调整后的书页定位")
    assert import_knowledge(db_path, source)["version"] == 2
    assert rebuild_knowledge_index(db_path) == {"chunk_count": 0}
    assert _rows(db_path) == (2, 2, [])

    assert withdraw_knowledge(db_path, "book")["changed"] == 2
    assert not import_knowledge(db_path, source)["changed"]
    with pytest.raises(ValueError, match="资料|来源"):
        import_knowledge(db_path, _document("新原文。"))
    assert _rows(db_path) == (2, 2, [])


def test_rebuild_indexes_only_latest_authorized_chunks(db_path: Path) -> None:
    """索引丢失后可重建，旧版本及未获使用授权的资料不进入新索引。"""
    import_knowledge(db_path, _document())
    import_knowledge(db_path, _document("仅使用最新版。"))
    second_source = _document("权限未开放。", key="local-draft")
    second_source["metadata"]["allow_display"] = False
    import_knowledge(db_path, second_source)
    with connect(db_path) as db:
        db.execute("DELETE FROM knowledge_fts")
    assert rebuild_knowledge_index(db_path) == {"chunk_count": 1}
    assert _rows(db_path) == (3, 3, [("测试小标题\n仅使用最新版。",)])


def test_import_preserves_multiple_explicit_tags(db_path: Path) -> None:
    """显式标签允许多选、去重，原文关键词仍独立可查。"""
    from racecoach.application.knowledge_tags import classify_library
    from racecoach.storage.knowledge_search import search_knowledge

    doc = _document("技术动作的原文描述。")
    chunk = doc["chunks"][0]
    chunk.update(topics=["专项速度", "专项速度", "专项耐力"], phases=["赛前", "比赛期"])
    import_knowledge(db_path, doc)
    assert classify_library(db_path, apply=True)["changed"] == 0
    for term in ("专项配速", "专项耐力", "技术动作", "专项配速 专项持久力", "技术动作 专项配速"):
        result = search_knowledge(db_path, [term], events_m=[1500], phase="赛前")
        hit, = result["data"]["hits"]
        assert set(hit["topics"]) == {"专项速度", "专项耐力"}
        assert hit["applicable_events"] == [800, 1500]
    chunk.update(phases=["不明时期"])
    with pytest.raises(ValueError, match="phases"):
        import_knowledge(db_path, doc)
