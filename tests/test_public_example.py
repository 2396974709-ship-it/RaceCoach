"""验证公开样例能在空库中独立导入、检索，且不能作为云端请求的资料。"""

import json
from pathlib import Path

from racecoach.storage.database import prepare_database
from racecoach.storage.knowledge import import_knowledge
from racecoach.storage.knowledge_search import search_knowledge


def test_public_sample(mysql_config):
    """用隔离测试库复现 README 的查询，并验证同一片段的两种使用权限。"""
    sample = Path(__file__).resolve().parents[1] / "examples" / "knowledge.json"
    prepare_database(mysql_config)
    import_knowledge(mysql_config, json.loads(sample.read_text(encoding="utf-8")))
    result = search_knowledge(mysql_config, ["分圈记录"], events_m=[800], hybrid=False)
    assert len(result["data"]["hits"]) == 1
    restricted = search_knowledge(mysql_config, ["分圈记录"], events_m=[800], hybrid=False, model_use=True)
    assert not restricted["data"]["hits"]
