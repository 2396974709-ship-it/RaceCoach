"""用临时 MySQL 验证本地知识检索、引用范围及版本权限。"""

import json
import unicodedata
from hashlib import sha256

import pytest

from racecoach.application.skills import SkillCatalog, SkillError
from racecoach.application.training_plan import PlanPrompts
from racecoach.domain.knowledge import target_events
from racecoach.storage.database import connect, prepare_database
from racecoach.storage.knowledge_search import checked_knowledge, search_knowledge


@pytest.fixture
def knowledge_db(mysql_config):
    """构建测试用结构，真实训练数据不参与测试。"""
    path = mysql_config
    prepare_database(path)
    return path


def _source(path, name, chunks, *, version=1, display=True, model=True,
            purposes=("knowledge", "diagnosis", "plan", "review"), withdrawn=False):
    """写入一个文档版本。每个片段给出编号、正文、核实项目和证据状态。"""
    document_id = f"{name}-{version}"
    metadata = {"schema_version": 1, "allow_display": display, "allow_model": model, "purposes": purposes}
    with connect(path) as db:
        db.begin_write()
        db.execute("INSERT INTO knowledge_document VALUES (%s, %s, %s, %s, %s, %s, %s)", (
            document_id, name, version, name, "source-hash", json.dumps(metadata),
            "2026-12-12" if withdrawn else None,
        ))
        for chunk_id, text, events, evidence_status in chunks:
            chunk_metadata = {"schema_version": 1, "heading": "训练记要", "applicable_events": events,
                              "evidence_status": evidence_status, "pdf_page": 57, "book_page": 48}
            db.execute("INSERT INTO knowledge_chunk VALUES (%s, %s, %s, %s, %s, %s, NULL)", (
                chunk_id, document_id, f"第 48 页，片段 {chunk_id}", sha256(text.encode()).hexdigest(), text,
                json.dumps(chunk_metadata, ensure_ascii=False),
            ))
            terms = unicodedata.normalize("NFKC", "训练记要\n" + text).casefold()
            db.execute("INSERT INTO knowledge_fts VALUES (%s, %s)", (chunk_id, terms))


def _ids(response):
    """提取片段编号，便于测试筛选和精确的结果顺序。"""
    return [hit["id"] for hit in response["data"]["hits"]]


def test_plan_prompt_checks_current_permission(knowledge_db):
    """复核保留两类来源但不重复发原文，授权撤回后不能重放上次的快照。"""
    _source(knowledge_db, "排课", [
        ("K1", "专项力量训练。", [800], "verified"),
        ("K2", "专项力量训练。", [5000], "verified"),
        ("K3", "专项力量训练。", [800], "lead"),
    ])
    plan = PlanPrompts(SkillCatalog(legacy=False), "test", knowledge_db)
    first = plan.search(["专项力量"], [800])
    second = plan.search(["力量"], [800], review=True)
    assert _ids(first) == _ids(second) == ["K1"]
    args = dict(todo={"goal": "复核"}, task={"events_m": [800]}, data={},
                hits=first["data"]["hits"], independent=second["data"]["hits"])
    _, payload = plan.prepare("review", **args)
    assert payload["original_ids"] == payload["independent_ids"] == ["K1"]
    assert len(payload["sources"]) == 1
    with pytest.raises(SkillError):
        plan.prepare("review", **{**args, "task": {"events_m": [5000]}})
    with connect(knowledge_db) as db:
        db.begin_write()
        db.execute("UPDATE knowledge_chunk SET withdrawn_at='2026-12-15' WHERE id='K1'")
    with pytest.raises(SkillError):
        plan.prepare("review", **args)


def test_searches_chinese_short_words_and_preserves_citation(knowledge_db):
    """两字查询按实际命中次数排序，并从原文表返回未改写的片段及书页。"""
    _source(knowledge_db, "中跑教材", [
        ("low", "练习力量后休息。", [800], "verified"),
        ("high", "力量训练包括最大力量与持久力量。", [800], "verified"),
    ])
    response = search_knowledge(knowledge_db, ["力量"], events_m=[800])
    assert _ids(response) == ["high", "low"]
    assert response["data"]["hits"][0] == {
        "id": "high", "title": "中跑教材", "document_version": 1, "source_key": "中跑教材",
        "locator": "第 48 页，片段 high", "heading": "训练记要",
        "excerpt": "力量训练包括最大力量与持久力量。",
        "content_hash": sha256("力量训练包括最大力量与持久力量。".encode()).hexdigest(),
        "scope": "event", "applicable_events": [800], "evidence_status": "verified", "book_page": 48, "pdf_page": 57,
    }


def test_searches_compact_phrase_and_treats_fts_syntax_as_text(knowledge_db):
    """支持带项目的紧凑关键词，并把查询运算符当作字面内容。"""
    _source(knowledge_db, "专题", [
        ("matched", "课例为专项耐力，配合 ＬＴ１ 强度。", [800], "verified"),
        ("wrong", "专项耐力方面的另一课例。", [1500], "verified"),
    ])
    assert _ids(search_knowledge(knowledge_db, ["８００米专项耐力"], events_m=[800])) == ["matched"]
    assert _ids(search_knowledge(knowledge_db, ["800 米 专项耐力 LT1"], events_m=[800])) == ["matched"]
    no_hit = search_knowledge(knowledge_db, ['" OR * "'])
    assert no_hit["status"] == "knowledge_gap" and _ids(no_hit) == []


def test_search_checks_scope_and_keeps_planning_strict(knowledge_db):
    """指定项目时排除项目不明和不相干的资料，普通问答放宽校对要求，排课保持原有要求。"""
    _source(knowledge_db, "资料", [
        ("verified", "专项力量训练。", [800, 1500], "verified"),
        ("lead", "专项力量训练。", [800], "lead"),
        ("unknown", "专项力量训练。", [], "verified"),
        ("wrong", "专项力量训练。", [5000], "verified"),
    ])
    local = search_knowledge(knowledge_db, ["专项力量训练"], events_m=[800])
    assert set(_ids(local)) == {"verified", "lead"}
    assert "扫描识别" in local["warnings"][0]
    assert _ids(search_knowledge(knowledge_db, ["专项力量训练"], events_m=[800], purpose="plan")) == ["verified"]
    sent_to_model = search_knowledge(knowledge_db, ["专项力量训练"], events_m=[800], model_use=True)
    assert set(_ids(sent_to_model)) == {"verified", "lead"}
    assert _ids(search_knowledge(knowledge_db, ["专项力量训练"], events_m=[800],
                                 model_use=True, purpose="review")) == ["verified"]


@pytest.mark.parametrize("text,expected", [
    ("８００Ｍ赛前课", [800]), ("800/1500米专项", [800, 1500]),
    ("中距离（800、1500）最大摄氧量", [800, 1500]), ("800、1500项目贡献度", [800, 1500]),
    ("5K 备赛时做 6×800 米间歇", [5000]), ("800 米专项课中用 5000 米配速", [800]),
    ("10 公里专项训练", [10000]), ("最大摄氧量", []),
])
def test_target_events_distinguish_reps_and_pace(text, expected):
    """单位写法可以不同，单趟距离和配速参照不能扩大备赛范围。"""
    assert target_events(text) == expected


def test_stage_and_event_filter_every_search_and_are_rechecked(knowledge_db):
    """同主题跨项目、跨阶段时，只返回相应课例，项目在复核前被改动则拒绝引用。"""
    _source(knowledge_db, "专项课", [
        ("right", "专项强度参考。另列赛前的课例。", [800], "lead"),
        ("other-phase", "准备期专项强度训练。", [800], "verified"),
        ("wrong", "800米赛前专项强度课表例子。", [5000], "verified"),
        ("untagged", "800米赛前专项强度课表例子。", [], "verified"),
    ])
    result = search_knowledge(knowledge_db, ["800米赛前专项强度课表例子"], events_m=[800], model_use=True)
    assert _ids(result) == ["right"]
    assert _ids(search_knowledge(knowledge_db, ["专项强度", "赛前 专项强度", "专项强度训练"],
                                 phase="赛前", events_m=[800], model_use=True)) == ["right"]
    assert _ids(search_knowledge(knowledge_db, ["专项强度"], events_m=[3000], model_use=True)) == []
    with connect(knowledge_db) as db:
        hits = result["data"]["hits"]
        assert checked_knowledge(db, hits, model_use=True) == hits
        db.execute("""UPDATE knowledge_chunk SET metadata_json =
                    json_set(metadata_json, '$.applicable_events', CAST('[5000]' AS JSON)) WHERE id='right'""")
        assert checked_knowledge(db, hits, model_use=True) == []


def test_definition_precedes_incidental_matches(knowledge_db):
    """提到术语的段落再多，含定义的片段仍能排进前八。"""
    chunks = [(f"b{index}", "最大摄氧量训练。" * 3, [], "verified") for index in range(12)]
    chunks.append(("definition", "最大摄氧量是指……", [], "lead"))
    _source(knowledge_db, "教材", chunks)
    assert _ids(search_knowledge(knowledge_db, ["最大摄氧量"], model_use=True))[0] == "definition"


def test_search_uses_latest_authorized_version_and_never_revives_withdrawn_material(knowledge_db):
    """不同用途、外发权限和撤回状态均在取候选前判断。"""
    _source(knowledge_db, "版本资料", [("old", "有氧耐力。", [], "verified")])
    _source(knowledge_db, "版本资料", [("new", "有氧耐力。", [], "verified")], version=2, withdrawn=True)
    _source(knowledge_db, "本地资料", [
        ("local", "有氧耐力。", [], "verified"), ("withdrawn", "有氧耐力。", [], "verified"),
    ], model=False)
    _source(knowledge_db, "外发资料", [("external", "有氧耐力。", [], "verified")], display=False)
    _source(knowledge_db, "限用途资料", [("diagnosis", "有氧耐力。", [], "verified")], purposes=("diagnosis",))
    with connect(knowledge_db) as db:
        # 模拟旧索引行尚未被清理，读时也必须根据原文表的撤回状态拒绝它。
        db.execute("UPDATE knowledge_chunk SET withdrawn_at='2026-12-12' WHERE id='withdrawn'")

    assert _ids(search_knowledge(knowledge_db, ["有氧耐力"])) == ["local"]
    assert _ids(search_knowledge(knowledge_db, ["有氧耐力"], model_use=True)) == ["external"]
    assert set(_ids(search_knowledge(knowledge_db, ["有氧耐力"], purpose="diagnosis"))) == {"local", "diagnosis"}


def test_multiple_queries_merge_in_order_and_stop_at_eight(knowledge_db):
    """不同搜法轮流提供候选，合并后最多取八段。"""
    chunks = [(f"a{index}", "专项耐力。", [800], "verified") for index in range(9)]
    chunks += [(f"b{index}", "最大速度。", [800], "verified") for index in range(9)]
    _source(knowledge_db, "手册", chunks)
    merged = search_knowledge(knowledge_db, ["专项耐力", "最大速度", "专项耐力"], events_m=[800])
    assert _ids(merged) == ["a0", "b0", "a1", "b1", "a2", "b2", "a3", "b3"]


def test_multiple_queries_share_a_single_hit(knowledge_db):
    """同一片段被原词和改写同时命中时只返回一次。"""
    _source(knowledge_db, "手册", [("shared", "最大速度与专项耐力训练。", [800], "verified")])
    assert _ids(search_knowledge(knowledge_db, ["专项耐力", "最大速度"])) == ["shared"]


@pytest.mark.parametrize("queries,options", [
    ("计划", {}), ([" "], {}), (["\x00"], {}), (["训练"] * 6, {}), (["训练"], {"events_m": [400]}),
    (["训练"], {"purpose": "unlisted"}), (["训练"], {"model_use": 1}),
    (["训练"], {"phase": 1}), (["训练"], {"phase": "赛" * 33}),
])
def test_search_rejects_invalid_parameters(knowledge_db, queries, options):
    """错误的搜索或权限参数产生明确的验证错误。"""
    with pytest.raises(ValueError):
        search_knowledge(knowledge_db, queries, **options)


@pytest.mark.parametrize("purpose", ["knowledge", "diagnosis", "plan", "review"])
def test_all_purposes_can_expand_without_bypassing_permissions(knowledge_db, purpose):
    """四种业务共用扩展策略，但不放行未授权资料、异项或未核实的排课依据。"""
    _source(knowledge_db, "笔记", [
        ("middle", "中跑赛前专项安排", [], "verified"),
        ("general", "专项练习与恢复", [], "verified"),
        ("wrong", "5000米赛前专项训练", [5000], "verified"),
        ("scan", "中跑赛前专项安排", [], "lead"),
    ])
    _source(knowledge_db, "受限", [("private", "中跑赛前专项安排", [], "verified")], model=False)
    opts = dict(events_m=[800], purpose=purpose, model_use=True)
    phrases = ["800米赛前专项训练"]
    assert not _ids(search_knowledge(knowledge_db, phrases, **opts))
    expected = {"middle", "general"}
    if purpose in ("knowledge", "diagnosis"):
        expected.add("scan")
    assert set(_ids(search_knowledge(knowledge_db, phrases, allow_background=True, **opts))) == expected


def test_parallel_scope_and_relaxed_terms(knowledge_db):
    """短语不完全相同也可命中，兼顾通用和中跑依据，同时排除异项、目录和错误阶段。"""
    _source(knowledge_db, "笔记", [
        ("exact", "赛前专项强度参考", [800], "lead"),
        ("middle", "中跑赛前专项安排", [], "lead"),
        ("general", "专项练习与恢复", [], "lead"),
        ("wrong", "5000米赛前专项训练", [5000], "lead"),
        ("other", "长跑赛前专项训练", [], "lead"),
        ("phase", "准备期专项训练", [800], "lead"),
    ])
    result = search_knowledge(knowledge_db, ["800米赛前专项训练"], events_m=[800], allow_background=True)
    assert _ids(result) == ["exact", "middle", "general"]
    assert [h["scope"] for h in result["data"]["hits"]] == ["event", "middle_distance", "general"]


def test_fallback_requires_both_subjects(knowledge_db):
    """长短语查空时允许同段两词，排除只谈力量的原文及异项结果。"""
    _source(knowledge_db, "课表", [
        ("both", "中跑力量训练需要考虑后续恢复。", [], "verified"),
        ("one", "中跑力量训练的动作。", [], "verified"),
        ("alien", "力量训练需要恢复。", [5000], "verified"),
    ])
    result = search_knowledge(knowledge_db, ["力量训练后的恢复"], events_m=[800],
                              purpose="review", model_use=True, allow_background=True)
    assert _ids(result) == ["both"]


def test_reclassify_and_search_multiple_dimensions(knowledge_db):
    """旧笔记只补一次，五种搜法仍兼顾不同范围，异项和没有授权的内容不得混入。"""
    from racecoach.application.knowledge_tags import classify_library

    _source(knowledge_db, "笔记", [
        ("both", "赛前总跑量下降，中跑周50，长跑80。比赛期安排力量练习。", [], "verified"),
        ("wrong", "赛前降低训练量", [800], "verified"),
        ("group", "长跑运动员比赛周减少训练量", [], "verified"),
        ("alien", "赛前5000米专项示例", [], "verified"),
        ("after", "赛后减少跑量", [5000], "verified"),
        *[(f"e{i}", "赛前减量安排", [5000], "verified") for i in range(10)],
    ])
    _source(knowledge_db, "禁发", [("hidden", "赛前减少跑量", [5000], "verified")], model=False)
    options = dict(events_m=[5000], purpose="plan", allow_background=True, model_use=True)
    assert not _ids(search_knowledge(knowledge_db, ["总跑量下降"], **options))
    assert classify_library(knowledge_db)["changed"] == 16
    assert classify_library(knowledge_db, apply=True)["changed"] == 16
    assert classify_library(knowledge_db, apply=True)["changed"] == 0
    matches = search_knowledge(knowledge_db, ["总跑量下降"], **options)["data"]["hits"]
    hit = next(item for item in matches if item["id"] == "both")
    assert hit["scope"] == "general" and set(hit["phases"]) == {"赛前", "比赛期"}
    assert {"赛前减量", "力量训练"} <= set(hit["topics"])
    for purpose in ("knowledge", "diagnosis", "plan", "review"):
        options["purpose"] = purpose
        result = search_knowledge(knowledge_db, ["赛前减量", "比赛周", "减少跑量", "降低训练量", "减量"], **options)
        ids = _ids(result)
        assert len(set(ids)) == len(ids) == 8
        assert {"group", "both"} <= set(ids) and set(ids).isdisjoint({"wrong", "after", "hidden", "alien"})
    assert "both" in _ids(search_knowledge(knowledge_db, ["抗阻训练"], phase="比赛期", **options))


def test_partial_words_keep_both_subjects_and_numbers(knowledge_db):
    """只放宽三个以上的非数字词，两个主题同时出现以及数值仍是硬条件。"""
    _source(knowledge_db, "资料", [("yes", "力量练习与速度训练", [800], "verified"),
                                    ("no", "只有力量练习", [800], "verified")])
    options = dict(events_m=[800], allow_background=True)
    assert _ids(search_knowledge(knowledge_db, ["力量 速度 组合"], **options)) == ["yes"]
    assert _ids(search_knowledge(knowledge_db, ["力量 速度 90%"], **options)) == []
    assert _ids(search_knowledge(knowledge_db, ["力量 恢复"], **options)) == []


def test_model_classification_permissions_and_concurrent_change(knowledge_db):
    """模型只收到有权限的片段。等待期间撤回资料时，其他片段的标签也不能写入。"""
    from unittest.mock import Mock
    from racecoach.application.knowledge_tags import classify_library

    _source(knowledge_db, "授权", [("one", "本段没有明确对象", [], "verified")])
    _source(knowledge_db, "禁发", [("two", "另一段", [], "verified")], model=False)
    with connect(knowledge_db) as db:
        # 通用夹具的小标题含“训练”，会被识别为通用原理。换成确实不能判断范围的标题。
        db.execute("UPDATE knowledge_chunk SET metadata_json=JSON_SET(metadata_json,'$.heading','片段')")
    model = Mock()
    model.complete.return_value = {"items": [{"i": 0, "topics": ["编造"], "phases": []}]}
    with pytest.raises(ValueError, match="未登记"):
        classify_library(knowledge_db, model=model, apply=True)
    assert len(model.complete.call_args.args[1]["items"]) == 1

    def withdraw(*args):
        """模拟用户在模型分类期间撤回片段。"""
        with connect(knowledge_db) as db:
            db.execute("UPDATE knowledge_chunk SET withdrawn_at='2026-01-01' WHERE id='one'")
        return {"items": [{"i": 0, "topics": ["核心力量"], "phases": [], "scope": "general", "proof": "中长跑"}]}

    model.complete.side_effect = withdraw
    with pytest.raises(ValueError, match="发生变化"):
        classify_library(knowledge_db, model=model, apply=True)
    assert classify_library(knowledge_db)["changed"] == 1


def test_model_tags_only_fill_missing_fields(knowledge_db):
    """模型给出的主题能被搜索，伪造的范围证据无法放宽项目限制，重跑不重复调用。"""
    from unittest.mock import Mock
    from racecoach.application.knowledge_tags import classify_library

    _source(knowledge_db, "授权", [("one", "本段没有明确对象", [], "verified")])
    with connect(knowledge_db) as db:
        db.execute("UPDATE knowledge_chunk SET metadata_json=JSON_SET(metadata_json,'$.heading','片段')")
    model = Mock()
    model.complete.return_value = {"items": [{"i": 0, "topics": ["专项速度"], "phases": ["比赛期"],
                                               "scope": "general", "proof": "中长跑"}]}
    assert classify_library(knowledge_db, model=model, apply=True)["changed"] == 1
    assert classify_library(knowledge_db, model=model, apply=True)["changed"] == 0
    assert model.complete.call_count == 1
    assert _ids(search_knowledge(knowledge_db, ["专项配速"], phase="比赛期")) == ["one"]
    assert not _ids(search_knowledge(knowledge_db, ["专项配速"], events_m=[800], allow_background=True))
