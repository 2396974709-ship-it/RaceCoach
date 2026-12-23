"""验证原文命中、目的归属、范围误判和跨项目边界。数据库测试只使用临时库。"""

from unittest.mock import Mock

import pytest

from racecoach.application.daily_schedule import _references
from racecoach.application.training_plan import purpose_sources
from racecoach.domain.knowledge import knowledge_scope
from racecoach.storage.knowledge_search import checked_knowledge, search_knowledge
from racecoach.storage.database import connect
from test_knowledge_search import knowledge_db, _source


@pytest.mark.parametrize("query,word", [
    ("一般耐力", "持续跑"), ("恢复跑", "轻松跑"), ("速度耐力", "无氧耐力"), ("专项耐力", "比赛节奏"),
])
def test_method_and_permissions(knowledge_db, query, word):
    """即使精确词已经命中，仍检索方法，同时严格排除异项、未核实和禁止发送内容。"""
    _source(knowledge_db, "练习", [
        ("overview", query + "贡献度排名", [800], "verified"),
        ("wanted", word + "练习时间及安排", [800], "verified"),
        ("wrong", word, [5000], "verified"),
        ("pending", word, [800], "lead"),
    ])
    _source(knowledge_db, "私有", [("hidden", word, [800], "verified")], model=False)
    for purpose in ("plan", "review"):
        options = dict(purpose=purpose, model_use=True, allow_background=True, events_m=[800])
        hits = search_knowledge(knowledge_db, [query], **options)["data"]["hits"]
        assert {h["id"] for h in hits} == {"overview", "wanted"}
        with connect(knowledge_db) as db:
            assert checked_knowledge(db, hits, model_use=True, purpose=purpose) == hits
        assert search_knowledge(knowledge_db, [query + " 95%"], **options)["status"] == "knowledge_gap"


def test_auto_scope():
    """配速参照和组次不改变通用章节的适用范围，手工未知及明确的赛事限制仍保留。"""
    meta = dict(scope="unknown", heading="有氧：", auto_fields=["scope"])
    text = "持续跑训练，轻松跑用于恢复。配速在10K-半马之间，或10 × 1000。"
    assert knowledge_scope(meta, text) == "general"
    assert knowledge_scope(meta | dict(auto_fields=[]), text) == "unknown"
    assert knowledge_scope(meta | dict(model_tagged=True), text) == "unknown"
    assert knowledge_scope(meta, text + "仅用于5000米比赛") == "unknown"
    assert knowledge_scope(meta | dict(applicable_events=[800]), text) == "event"


def test_competing_goals():
    """测量八段限制下多目的竞争。阶段提示、贡献度和组间休息均不能代替主目的。"""
    goals = [dict(event_m=800, purpose=p, terms=["组间休息"]) for p in ("速度耐力", "一般耐力")]
    phase = dict(events_m=[800], objective="赛前准备")
    prompts = Mock()
    hits = [dict(id=k, excerpt=t, heading=h, scope="general") for k, t, h in [
        ("other", "力量训练组间休息", "力量"),
        ("ranking", "速度耐力 > 一般耐力", "贡献度"),
        ("speed", "速度耐力练习时间", "训练方法"),
        ("run", "持续跑训练30分钟", "有氧"),
    ]]
    prompts.search.return_value = {"data": {"hits": hits}}
    rows = _references(prompts, phase, dict(targets=goals))
    assert [[rows[int(i[1:])-1]["id"] for i in g["source_ids"]] for g in goals] == [["speed"], ["run"]]
    assert len({h["id"] for h in rows}) == len(rows) <= 8


def test_strict_event():
    """同一练习名称不能推翻项目限定，不将仅有组间休息的异项课作为主依据。"""
    hit = dict(id="wrong", scope="event", applicable_events=[5000], excerpt="速度耐力，间歇时间")
    assert not purpose_sources([hit], "速度耐力", [800])


def test_question_preserves_numbers(knowledge_db):
    """清理提问用语，明确要求的百分比、项目和比赛阶段仍须匹配。"""
    _source(knowledge_db, "笔记", [
        ("right", "赛前专项强度训练，90%", [800], "verified"),
        ("other", "赛后专项强度训练，90%", [800], "verified"),
        ("wrong", "赛前专项强度训练，95%", [1500], "verified"),
    ])
    options = dict(events_m=[800], allow_background=True)
    assert search_knowledge(knowledge_db, ["800米赛前专项强度 95%是什么？"], **options)["status"] == "knowledge_gap"
    result = search_knowledge(knowledge_db, ["如何安排800米赛前专项强度 90%？"], **options)
    assert [h["id"] for h in result["data"]["hits"]] == ["right"]


def test_warmup_is_not_recovery():
    """同样提到轻松跑，热身步骤不能单独支持恢复跑训练目的。"""
    warmup = dict(id="warmup", scope="general", excerpt="准备活动：轻松跑10分钟。")
    recovery = dict(id="recovery", scope="general", excerpt="轻松跑用于放松恢复。")
    assert purpose_sources([warmup, recovery], "恢复跑", [1500]) == [recovery]


def test_definition_across_scopes(knowledge_db):
    """明确问定义时，通用定义应排在只介绍练习的专项资料之前。"""
    _source(knowledge_db, "笔记", [
        ("workout", "800米发展最大摄氧量的训练举例", [800], "verified"),
        ("definition", "最大摄氧量是指某种能力。耐力训练资料。", [], "verified"),
    ])
    hits = search_knowledge(knowledge_db, ["最大摄氧量是什么？"], events_m=[800], allow_background=True)
    assert [h["id"] for h in hits["data"]["hits"]] == ["definition", "workout"]
