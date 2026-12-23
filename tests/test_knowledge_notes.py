"""核对训练笔记使用原文定位，整理版过期时停止导入。"""

from hashlib import sha256

import pytest

from racecoach.domain.knowledge_notes import prepare_training_notes
from racecoach.storage.database import prepare_database
from racecoach.storage.knowledge import import_knowledge
from racecoach.storage.knowledge_search import search_knowledge


def test_search_organized_notes_preserves_original_locator(tmp_path, mysql_config):
    """整理版只提供分组，检索出的正文和行号以原笔记为准。"""
    original = tmp_path / "训练.md"
    original.write_text("### 训练量\n第一节原文。\n\n### ８００Ｍ专项\n专项耐力的原始记录。\n", encoding="utf-8")
    fingerprint = sha256(original.read_bytes()).hexdigest()
    outline = tmp_path / "整理版.md"
    outline.write_text(f"<!-- 原文件 SHA-256 {fingerprint} -->\n"
                       "### ８００Ｍ专项耐力\n> 原笔记第 4–5 行。先处理本节。\n"
                       "编辑者补充的解释。\n### 训练量\n> 原笔记第 1–2 行。\n", encoding="utf-8")
    package = prepare_training_notes(original, outline_path=outline, sample_sections=1)
    assert package["metadata"]["allow_model"] is True
    db = mysql_config
    prepare_database(db)
    assert import_knowledge(db, package)["chunk_count"] == 1
    hit = search_knowledge(db, ["800米专项耐力"], events_m=[800])["data"]["hits"][0]
    assert hit["excerpt"] == "专项耐力的原始记录。"
    assert hit["locator"].startswith("原笔记第 5 行")
    assert hit["evidence_status"] == "lead"
    assert search_knowledge(db, ["编辑者补充"])["status"] == "knowledge_gap"


def test_changed_original_rejects_stale_outline(tmp_path):
    """原文件修改后，不能继续使用旧整理版的位置。"""
    original = tmp_path / "training.md"
    original.write_text("新增笔记。", encoding="utf-8")
    outline = tmp_path / "outline.md"
    outline.write_text("<!-- 原文件 SHA-256 不匹配 -->", encoding="utf-8")
    with pytest.raises(ValueError, match="不是同一版"):
        prepare_training_notes(original, outline_path=outline)


def test_note_long_lines_keep_original_text_and_skip_unchecked_image(tmp_path):
    """跨块的长句没有丢字，未提取的图片不冒充原文。"""
    original = tmp_path / "training.md"
    source_text = "耐力训练" * 270
    original.write_text(f"### 1500 米\n{source_text}\n![](未核对图.png)\n", encoding="utf-8-sig")
    package = prepare_training_notes(original)
    chunks = package["chunks"]
    assert "".join(chunk["content"] for chunk in chunks) == source_text
    assert len({chunk["locator"] for chunk in chunks}) == len(chunks)
    assert all(chunk["applicable_events"] == [1500] and len(chunk["content"]) <= 500 for chunk in chunks)
