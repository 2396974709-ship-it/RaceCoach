"""独立验证本地向量的生命周期和检索边界。使用隔离 MySQL，无需模型下载或网络。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

np = pytest.importorskip("numpy")
from racecoach.storage.database import connect
from racecoach.storage.knowledge import withdraw_knowledge
from racecoach.storage.knowledge_search import checked_knowledge
from racecoach.storage.knowledge_vector import build_vectors, search_vectors
from test_knowledge_search import knowledge_db, _source


def test_real_encoder_preserves_tail():
    """本机已安装模型时验证超出首个窗口的内容也影响结果，不在测试中下载文件。"""
    from racecoach.adapters.embedding import DIRECTORY, FILES, local_encoder

    if not all((DIRECTORY / name).is_file() for name in FILES):
        pytest.skip("未安装本机向量模型")
    pytest.importorskip("onnxruntime")
    pytest.importorskip("tokenizers")
    prefix = "一般耐力" * 150
    model = local_encoder()
    assert model.tokenizer.encode(prefix).overflowing
    rows = model.encode([prefix + "跑步" * 50, prefix + "卧推" * 50])
    assert rows.shape == (2, 512) and np.isfinite(rows).all()
    assert not np.allclose(rows[0], rows[1])


class Encoder:
    """固定方向的测试向量，便于验证余弦排序、不同维度和重复调用次数。"""

    dimensions = 2
    key = "test-v1"

    def __init__(self):
        """分开统计资料与用户查询的编码次数。"""
        self.documents = []
        self.queries = []

    def encode(self, texts, *, query=False):
        """用不相同的词模拟语义相近，向量长度不能影响排名。"""
        (self.queries if query else self.documents).extend(texts)
        return [[1, 0] if query or "持续跑" in text else [2, 2] for text in texts]


def test_lifecycle(knowledge_db):
    """核对首次构建、增量复用、新版本替换、撤回、过期缓存清理与引用校验。"""
    model = Encoder()
    _source(knowledge_db, "练习", [("a", "力量", [800], "verified"), ("b", "持续跑", [800], "verified")])
    options = dict(events_m=[800], model=model, model_use=True)
    assert search_vectors(knowledge_db, "耐力", **options)["warnings"]
    assert build_vectors(knowledge_db, model=model)["encoded"] == 2
    assert build_vectors(knowledge_db, model=model)["reused"] == 2
    result = search_vectors(knowledge_db, "耐力", **options)
    hits = result["data"]["hits"]
    assert [h["id"] for h in hits] == ["b", "a"]
    assert hits[1]["similarity"] == pytest.approx(2 ** -0.5)
    assert len(model.documents) == 2 and len(model.queries) == 2
    with connect(knowledge_db) as db:
        assert [h["id"] for h in checked_knowledge(db, hits, model_use=True)] == ["b", "a"]
    _source(knowledge_db, "练习", [("c", "持续跑", [800], "verified"), ("d", "新内容", [800], "verified")], version=2)
    before = search_vectors(knowledge_db, "耐力", **options)
    assert [h["id"] for h in before["data"]["hits"]] == ["c"] and before["warnings"]
    assert build_vectors(knowledge_db, model=model)["encoded"] == 1
    withdraw_knowledge(knowledge_db, "练习", chunk_id="c")
    assert search_vectors(knowledge_db, "耐力", **options)["data"]["hits"][0]["id"] == "d"
    withdraw_knowledge(knowledge_db, "练习")
    assert build_vectors(knowledge_db, model=model)["total"] == 0
    with connect(knowledge_db) as db:
        assert not db.execute("SELECT * FROM knowledge_vector").fetchall()


def test_filters(knowledge_db):
    """权限、用途、阶段及项目必须在截取前应用，相同分数按编号稳定排序。"""
    _source(knowledge_db, "笔记", [
        ("x", "持续跑赛前", [5000], "verified"), ("y", "持续跑赛前", [800], "lead"),
        ("z", "持续跑赛后", [800], "verified"), ("b", "赛前安排", [800], "verified"),
        ("a", "赛前技术", [800], "verified")])
    _source(knowledge_db, "离线", [("p", "持续跑赛前", [800], "verified")], model=False)
    _source(knowledge_db, "仅问答", [("q", "持续跑赛前", [800], "verified")], purposes=["knowledge"])
    model = Encoder()
    build_vectors(knowledge_db, model=model)
    options = dict(events_m=[800], purpose="plan", model_use=True, phase="赛前", model=model)
    assert [h["id"] for h in search_vectors(knowledge_db, "耐力", **options)["data"]["hits"]] == ["a", "b"]
    assert search_vectors(knowledge_db, "耐力", top_k=1, **options)["data"]["hits"][0]["id"] == "a"
    model.key = "test-v2"
    assert search_vectors(knowledge_db, "耐力", **options)["status"] == "knowledge_gap"
    assert build_vectors(knowledge_db, model=model)["encoded"] > 0


def test_concurrent_and_rollback(knowledge_db, monkeypatch):
    """模拟同时构建、损坏缓存、写入异常与编码期间资料撤回。"""
    _source(knowledge_db, "训练", [("a", "持续跑", [800], "verified")])
    barrier = Barrier(2)

    def concurrent(texts, *, query=False):
        """两次构建均已读取初始快照后才允许写入。"""
        barrier.wait(timeout=10)
        return [[1, 0]]

    model = Encoder()
    monkeypatch.setattr(model, "encode", concurrent)
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(build_vectors, knowledge_db, model=model) for _ in range(2)]
        for job in jobs:
            assert job.result()["total"] == 1
    with connect(knowledge_db) as db:
        assert db.execute("SELECT COUNT(*) FROM knowledge_vector").fetchone()[0] == 1
        db.execute("UPDATE knowledge_vector SET embedding=%s", (bytes(8),))
    model = Encoder()
    assert search_vectors(knowledge_db, "耐力", model=model)["warnings"]
    assert build_vectors(knowledge_db, model=model)["encoded"] == 1
    _source(knowledge_db, "其他", [("b", "力量", [800], "verified")])
    with connect(knowledge_db) as db:
        db.execute("CREATE TRIGGER reject_vector BEFORE DELETE ON knowledge_vector FOR EACH ROW "
                   "SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='rollback'")
    withdraw_knowledge(knowledge_db, "训练")
    from pymysql import MySQLError
    with pytest.raises(MySQLError, match="rollback"):
        build_vectors(knowledge_db, model=model)
    with connect(knowledge_db) as db:
        db.execute("DROP TRIGGER reject_vector")
        assert db.execute("SELECT COUNT(*) FROM knowledge_vector").fetchone()[0] == 1

    def changed(texts, *, query=False):
        """在生成向量后、提交前撤回来源。"""
        withdraw_knowledge(knowledge_db, "其他")
        return [[1, 0]]

    monkeypatch.setattr(model, "encode", changed)
    with pytest.raises(ValueError, match="变化"):
        build_vectors(knowledge_db, model=model)


@pytest.mark.parametrize("value", [[[0, 0]], [[float("nan"), 1]], [[1]], []])
def test_invalid_vector(value, monkeypatch):
    """维度、数量和可用性异常须在查询数据库之前被拒绝。"""
    model = Encoder()

    def invalid(texts, *, query=False):
        """提供损坏的模型响应。"""
        return value

    monkeypatch.setattr(model, "encode", invalid)
    with pytest.raises(ValueError, match="向量"):
        search_vectors(None, "耐力", model=model)


@pytest.mark.parametrize("options", [dict(top_k=True), dict(top_k=101), dict(phase=42), dict(events_m=[400])])
def test_invalid_options(options):
    """参数错误不能启动推理或访问本机数据库。"""
    with pytest.raises(ValueError):
        search_vectors(None, "耐力", **options)


def test_hybrid(knowledge_db, monkeypatch):
    """主入口默认合并，单路失败可回退，不能混入未授权、异项目或错误强度的片段。"""
    from racecoach.storage.knowledge_search import search_knowledge
    from racecoach.storage import knowledge_vector

    _source(knowledge_db, "课程", [
        ("a", "赛前力量90%", [800], "verified"), ("b", "赛前持续跑90%", [800], "verified"),
        ("c", "赛后持续跑90%", [800], "verified"), ("d", "赛前持续跑95%", [800], "verified"),
        ("e", "赛前持续跑90%", [5000], "verified"), ("f", "赛前持续跑90%", [800], "lead")])
    _source(knowledge_db, "离线", [("p", "赛前持续跑90%", [800], "verified")], model=False)
    model = Encoder()
    monkeypatch.setattr(knowledge_vector, "local_encoder", lambda: model)
    build_vectors(knowledge_db, model=model)
    options = dict(events_m=[800], purpose="plan", phase="赛前", model_use=True)
    args = (knowledge_db, ["力量 90%"])
    keyword = search_knowledge(*args, **options, hybrid=False)
    assert not model.queries
    assert [h["id"] for h in keyword["data"]["hits"]] == ["a"]
    hits = search_knowledge(*args, **options)["data"]["hits"]
    assert [h["id"] for h in hits] == ["a", "b"]
    assert all("similarity" not in hit for hit in hits)
    monkeypatch.setattr(model, "encode", lambda *a, **kw: [[0, 0]])
    fallback = search_knowledge(*args, **options)
    assert fallback["data"] == keyword["data"] and fallback["warnings"]
