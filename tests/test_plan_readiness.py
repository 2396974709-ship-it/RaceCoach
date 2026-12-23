"""准备评估失败回放。使用真实提示词和预览流程，隔离模型与本机数据库。"""

from unittest.mock import Mock

import pytest

from racecoach.adapters.chat_model import ChatModelError
from racecoach.application import plan_preview, training_plan
from racecoach.domain.plan_outline import checked_assessment, checked_requests, checked_structure


def finding(**changes):
    """一条有适用原文的训练判断，按用例覆写个别字段。"""
    row = dict(event_m=800, area="耐力", finding="部分具备", reason="有训练记录",
               action="核对恢复", activity_ids=["A1"], evidence_ids=["R2"])
    return dict(row, **changes)


@pytest.fixture
def run_preview(monkeypatch, tmp_path):
    """只替换外部输入，记录真正送入大纲的事实、判断和调用次数。"""
    task = dict(events_m=[800], earliest="2030-01-01", last_date="2030-01-02",
                entries=[dict(local_date="2030-01-02", event_m=800, days_left=1)])
    data = dict(athlete={}, weeks=[], activities=[dict(id="A1", kind="run", distance_m=6910)])
    monkeypatch.setattr(plan_preview, "read_plan_inputs", Mock(return_value=dict(
        task=task, data=data, fingerprint="current")))
    hits = [dict(id=k, scope="event", applicable_events=[800], title="训练资料", locator=k,
                 excerpt="训练记录不能单独说明准备充分。") for k in ("one", "two")]
    monkeypatch.setattr(plan_preview, "_sources", Mock())
    monkeypatch.setattr(training_plan, "_sources", lambda path, purpose, events, rows: rows)
    monkeypatch.setattr(plan_preview, "_knowledge", Mock(return_value=hits))

    def run(*answers, empty=False):
        """预设直到提纲的回复，禁止因评估错误额外调用。"""
        monkeypatch.setattr(plan_preview, "_select_sources", Mock(return_value=[] if empty else hits))
        model = Mock()
        model.complete.side_effect = [dict(ids=["A1"]), *answers,
                                      dict(status="insufficient", phases=[], gaps=["仅测试到提纲入口"])]
        plan_preview.preview(tmp_path, model)
        calls = model.complete.call_args_list
        assert [c.args[1]["stage"] for c in calls] == ["select", *(["assess"] * len(answers)), "outline"]
        return calls[-1].args[1]
    return run


def test_mentioned_source_is_not_proof(run_preview):
    """回放 R1 清单遗漏。合法背景不触发重试，也不升级为结论证据。"""
    row = finding(reason="R1 仅作背景，R2 支持当前判断")
    result = run_preview(dict(readiness=[row], requests=[]))
    only, = result["readiness"]
    assert only["mentioned_ids"] == ["R1"] and only["evidence_ids"] == ["R2"]
    assert "mentioned_ids" not in row


@pytest.mark.parametrize("repair", [dict(corrections={"F1": ["R9"]}), dict(corrections={}),
                                    dict(gaps=["没有适用依据"]), ChatModelError("模型未返回有效结果。")])
def test_failed_patch_retains_valid_rows(run_preview, repair):
    """修正仍错或失效，只舍弃该条推断，其他训练判断和事实继续传递。"""
    rows = [finding(), finding(evidence_ids=["R9"], high_intensity=True), None]
    result = run_preview(dict(readiness=rows, requests="无效"), repair)
    assert result["readiness"] == [finding()]
    assert result["recent_training"]["key"][0]["distance_m"] == 6910
    assert result["recent_training"]["gaps"]


def test_no_evidence_and_bad_output_keep_facts(run_preview):
    """准备评估无原文、无判断或格式损坏，都能独立进入大纲检索。"""
    for result in [run_preview(empty=True), run_preview({}), run_preview(ChatModelError("模型未返回有效结果。"))]:
        assert result["readiness"] == [] and result["recent_training"]["gaps"]
        assert result["recent_training"]["key"][0]["basis"] == "unknown"


def test_stop_on_safety_or_network(run_preview):
    """安全与服务异常不能被解释成普通缺项。"""
    with pytest.raises(ValueError, match="安全"):
        run_preview(dict(needs_safety_review=True))
    with pytest.raises(ChatModelError, match="连接"):
        run_preview(ChatModelError("模型连接失败。"))


def test_queries_and_labels_are_independent():
    """兼容有效搜索词，冲突强度不能覆盖一致的目的或被当作低强度。"""
    data = dict(task={"events_m": [800]}, sources=[dict(id="R2", scope="general")],
                recent_training={"key": [{"id": "A1"}]})
    reply = dict(readiness=[finding(high_intensity=v, training_purpose="专项耐力") for v in (True, False)],
                 requests=[None, dict(event_m=5000, terms=["无效项目"]),
                           dict(event_m=800, terms=[" 耐力 ", None, "耐力", "", "非法\x00"])])
    gaps = []
    rows, queries = checked_assessment(reply, data, gaps=gaps)
    assert queries == [(["耐力"], [800])] and gaps
    assert all("high_intensity" not in r and r["training_purpose"] == "专项耐力" for r in rows)
    assert checked_requests(dict(requests=None), data) == []


def test_mixed_lap_rows():
    """坏行、重复活动和未知编号不覆盖另一堂课的有效分圈。"""
    a = dict(id="A1", schemes=[dict(id="L1", laps=[[1, 400, 89]])])
    row = dict(id="A1", scheme="L1", segments=[["work", 1, 1]])
    other = dict(row, id="A2")
    result = checked_structure(dict(recent_training=dict(key=[None, row, other, other, dict(id="A3")])),
                               dict(activities=[a, dict(a, id="A2")]))
    first, second = result["key"]
    assert first["work_count"] == 1 and second["basis"] == "unknown"


def test_only_failed_claim_repaired(run_preview):
    """修正仅影响指定判断，错误活动不得通过换号变成另一堂课的证据。"""
    reply = dict(readiness=[finding(), finding(area="恢复", evidence_ids=["R9"]),
                            finding(activity_ids=["A99"], high_intensity=True)])
    result = run_preview(reply, dict(corrections={"F1": ["R1"]}))
    assert result["readiness"] == [finding(), finding(area="恢复", evidence_ids=["R1"])]
    assert "A99" not in str(result["recent_training"])
    assert reply["readiness"][1]["evidence_ids"] == ["R9"]


def test_mention_cannot_replace_missing_evidence(run_preview):
    """即使正文提及有效原文，仅凭提及不能将该课列为高强度。"""
    row = finding(evidence_ids=[], reason="R1 只提供背景", high_intensity=True)
    result = run_preview(dict(readiness=[row]), dict(gaps=["无法确认"]))
    assert not result["readiness"] and result["recent_training"]["gaps"]
