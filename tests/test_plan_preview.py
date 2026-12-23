"""用固定的活动、比赛和隔离 MySQL 核对提纲准备、隐私范围及错误拦截。"""

from datetime import date, datetime
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from racecoach.application import plan_preview
from racecoach.domain.plan_outline import InvalidOutline, checked_outline, checked_recent
from racecoach.storage.plan_inputs import _athlete, _history, _races, read_plan_inputs
from racecoach.domain.profile import ProfileData
from racecoach.storage.database import prepare_database, connect, ensure_local_profile
from racecoach.storage.sync_jobs import encode


def _race(event, day, clock=None, status="scheduled"):
    """本地日期与时分分别记录，时间允许未知。"""
    return {"id": "private-entry", "event_m": event, "local_date": day, "local_start_time": clock,
            "status": status, "seq_in_day": 1}


def test_race_dates():
    """忽略已开始、退出的比赛，待晋级保留。只有时间已知时才计算分钟差。"""
    now = datetime(2030, 3, 20, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
    goal = {"id": "secret", "primary_event_m": 800, "entries": [
        _race(800, "2030-03-20", "09:00"), _race(800, "2030-03-20", "11:00"),
        _race(1500, "2030-03-21", "13:00"), _race(800, "2030-03-22", status="pending_qualification"),
        _race(5000, "2030-04-05", status="withdrawn")]}
    result = _races([goal], now, None)
    assert result["events_m"] == [800, 1500]
    assert [r["days_left"] for r in result["entries"]] == [0, 1, 2]
    assert result["entries"][1]["gap_minutes"] == 1560
    assert "gap_minutes" not in result["entries"][2] and "secret" not in encode(result)
    with pytest.raises(ValueError):
        _races([goal, dict(goal, id="other")], now, None)


def test_no_history_and_returning():
    """月末按目标月末计算，满三个月的当天仍保留恢复状态，缺记录不补零。"""
    profile = ProfileData.model_validate({"personal": {"birth_year": 2000},
        "training": {"status": "returning", "returned_on": date(2025, 11, 30)}})
    assert _athlete(profile, date(2026, 2, 28), {})["training"]["planning_status"] == "returning"
    snapshot = {"fitness": {"fetched_at": "2026-03-01", "data": {"vo2max": 60, "source_text": "secret"}}}
    data = _athlete(profile, date(2026, 3, 1), snapshot)
    assert data["training"]["planning_status"] == "regular"
    assert "secret" not in encode(data) and data["fitness"]["vo2max"] == 60
    weeks = _history([], date(2026, 3, 1), {})["weeks"]
    assert len(weeks) == 12 and all(not w["complete"] and w["srpe"][0] is None for w in weeks)


def _reply(segments):
    """模型文字故意写错数量，测试只采纳其对圈号用途的划分。"""
    return {"recent_training": {"key": [{"id": "A1", "basis": "inferred", "scheme": "L1",
            "segments": segments, "structure": "10趟", "impact": "可参考重复跑"}], "gaps": []}}


def test_recalculate_and_reject_bad_laps():
    """逐趟重算，不能叠加恢复圈或接受越界、重叠和不完整记录。"""
    batch = [{"id": "A1", "schemes": [{"id": "L1", "laps": [
        [1, 202, 44.03], [2, 201, 44.69], [3, 30, 47.93], [4, 400, 90]]}]}]
    reply = _reply([["work", 1, 2], ["recovery", 3, 3], ["work", 4, 4]])
    item = checked_recent(reply, batch)["key"][0]
    assert item["work_count"] == 2 and item["recovery_count"] == 1
    assert item["segments"][0]["distance_m"] == 403 and item["segments"][0]["seconds"] == 88.72
    for bad in [[["work", 1, 3]], [["work", 1, 5]], [["work", 1, 2], ["work", 2, 4]]]:
        with pytest.raises(InvalidOutline):
            checked_recent(_reply(bad), batch)


def test_expand_model_pattern_without_estimated_repetitions():
    """47 圈按模型给定的两圈跑、一圈恢复展开。最后一趟之后没有恢复圈。"""
    laps = [[i, 200 if i % 3 else 30, 44] for i in range(1, 48)]
    activity = {"id": "A1", "schemes": [{"id": "L1", "laps": laps}]}
    response = _reply([])
    key = response["recent_training"]["key"][0]
    key["repeat"] = [["work", 2], ["recovery", 1]]
    result = checked_recent(response, [activity])["key"][0]
    assert result["work_count"] == 16 and result["recovery_count"] == 15
    assert result["segments"][-1]["first"] == 46 and result["segments"][-1]["last"] == 47
    laps.pop()
    with pytest.raises(InvalidOutline):
        checked_recent(response, [activity])
    for invalid in ([], [["work", 0]], [["recovery", 1]], [["work", True]], [["work", 1000]]):
        key["repeat"] = invalid
        with pytest.raises(InvalidOutline):
            checked_recent(response, [activity])


def test_bad_references_and_coverage():
    """即使片段属于同一个总任务，也不能引用其他项目独有的资料。"""
    task = {"events_m": [800, 5000], "earliest": "2030-04-01", "last_date": "2030-04-15",
            "entries": [_race(5000, "2030-04-15")]}
    sources = [{"id": "K1", "scope": "event", "applicable_events": [800]}]
    phase = {"id": "P1", "start": task["earliest"], "end": task["last_date"], "events_m": [5000],
             "objective": "备赛", "selection_reason":"已有基础", "duration_reason":"衔接比赛",
             "transition_criteria":"完成比赛", "load_strategy": "维持", "activity_ids": [], "evidence_ids": ["K1"],
             "requests": [{"event_m": 5000, "question": "准备", "terms": ["比赛期"]}]}
    reply = {"status": "draft", "gaps": [], "phases": [phase]}
    with pytest.raises(InvalidOutline):
        checked_outline(reply, task, {"key": []}, sources)
    sources[0]["applicable_events"] = [5000]
    assert checked_outline(reply, task, {"key": []}, sources)["status"] == "draft"
    phase["end"] = "2030-04-12"
    result = checked_outline(reply, task, {"key": []}, sources)
    assert result["phases"][-1]["end"] == task["last_date"]
    assert phase["end"] == "2030-04-12"


def test_empty_profile_and_paused(mysql_config):
    """无档案和无目标同时提示，已暂停时不进入模型调用。"""
    prepare_database(mysql_config)
    with pytest.raises(ValueError, match="性别.*比赛目标"):
        read_plan_inputs(mysql_config)
    with connect(mysql_config) as db:
        db.begin_write()
        ensure_local_profile(db)
        db.execute("UPDATE profile SET safety_state='paused',safety_epoch=safety_epoch+1 WHERE id=1")
    with pytest.raises(ValueError, match="暂停"):
        read_plan_inputs(mysql_config)


def test_preview_stale_and_small_task(tmp_path, monkeypatch):
    """空记录也先评估再拟提纲。模型等待期间数据变化时拒绝展示旧结果。"""
    source = {"fingerprint": "before", "task": {"events_m": [800], "entries": [_race(800, "2030-01-02")],
              "earliest": "2030-01-01", "last_date": "2030-01-02"},
              "data": {"athlete": {}, "weeks": [], "activities": []}}
    read = Mock(return_value=source)
    monkeypatch.setattr(plan_preview, "read_plan_inputs", read)
    monkeypatch.setattr(plan_preview, "_knowledge", Mock(return_value=[{"id": "K1", "scope": "general"}]))
    monkeypatch.setattr(plan_preview, "_sources", Mock())
    monkeypatch.setattr("racecoach.application.training_plan._sources", Mock(return_value=[]))
    monkeypatch.setattr(plan_preview, "_outline_request", Mock(return_value=(
        "instructions", {"stage": "outline", "activities": [], "sources": []})))
    model = Mock()
    monkeypatch.setattr(plan_preview, "_select_sources", Mock(return_value=[{"id": "R1"}]))
    query = {"terms": ["赛前训练"], "question": "如何减量", "event_m": 800}
    model.complete.return_value = {"ids": [], "requests": [query],
                                   "readiness": [{"event_m":None,"area":"基础","finding":"无法判断","reason":"记录不足",
                                                  "action":"先评估","activity_ids":[],"evidence_ids":[]}],
                                   "recent_training": {"key": [], "gaps": []},
                                   "status": "insufficient", "phases": [], "gaps": ["缺训练依据"]}
    result = plan_preview.preview(tmp_path, model)
    assert result["calls"] == 3 and result["outline"]["status"] == "insufficient"
    read.side_effect = [source, source, dict(source, fingerprint="after")]
    with pytest.raises(ValueError, match="变化"):
        plan_preview.preview(tmp_path, model)


def test_preview_search_fallback(tmp_path, monkeypatch):
    """评估检索为空仍独立查大纲，非法查询不得引入其他比赛项目。"""
    source = {"fingerprint": "stable", "task": {"events_m": [800]}, "data": {"activities": [], "weeks": [], "athlete": {}}}
    monkeypatch.setattr(plan_preview, "read_plan_inputs", Mock(return_value=source))
    monkeypatch.setattr(plan_preview, "_knowledge", Mock(return_value=[]))
    select = Mock(return_value=[])
    monkeypatch.setattr(plan_preview, "_select_sources", select)
    model = Mock()
    words = ["赛前减量", "总跑量下降", "降低训练量", "赛前训练", "比赛周"]
    query = {"terms": words, "question": "如何减量", "event_m": 800}
    model.complete.return_value = {"ids": [], "requests": [query]}
    assert plan_preview.preview(tmp_path, model)["outline"]["status"] == "insufficient"
    assert model.complete.call_count == 1 and select.call_args.args[1] == [(words, [800])]
    assert model.complete.call_args.args[1]["stage"] == "select"
    query["event_m"] = 5000
    assert plan_preview.preview(tmp_path, model)["outline"]["gaps"]
    assert select.call_count == 2
    assert select.call_args.args[1][0][1] == [800]
    assert plan_preview._knowledge.call_count == 2


def test_selection_and_assessment_references():
    """重复、越界、超量以及跨阶段引用均被阻止。"""
    from racecoach.domain.plan_outline import checked_assessment, checked_selection

    payload = {"activities": [{"id": str(i)} for i in range(13)], "sources": [{"id": "R1"}]}
    payload["task"] = {"events_m": [800]}
    assert checked_selection({"ids": ["0", "0", "other", None]}, payload) == (["0"], [])
    assert checked_selection({"ids": list(map(str, range(13)))}, payload)[0] == list(map(str, range(12)))
    payload["recent_training"] = {"key": []}
    for evidence in ([], ["K1"]):
        finding = dict(event_m=800, area="耐力", finding="已具备", reason="测试", action="保留",
                       activity_ids=[], evidence_ids=evidence)
        with pytest.raises(InvalidOutline, match="准备判断"):
            checked_assessment({"recent_training": {"key": [], "gaps": []}, "readiness": [finding]}, payload)


def test_wrong_repeat_and_recovery():
    """错误模板也能覆盖全程。先退回矛盾结构，重试失败仅保留总量。"""
    from racecoach.domain.plan_outline import checked_structure

    laps = [[n, 25 if n % 3 == 0 else 200, 45] for n in range(1, 48)]
    data = {"activities": [{"id": "A1", "schemes": [{"id": "L1", "laps": laps}]}]}
    reply = _reply([])
    item = reply["recent_training"]["key"][0]
    item["repeat"] = [["work", 1], ["recovery", 1]]
    with pytest.raises(InvalidOutline, match="恢复段快于"):
        checked_structure(reply, data, strict=True)
    assert checked_structure(reply, data)["key"][0]["basis"] == "unknown"
    item["repeat"][0][1] = 2
    result = checked_structure(reply, data, strict=True)["key"][0]
    assert result["work_count"] == 16 and result["segments"][0]["distance_m"] == 400
    assert result["recovery_count"] == 15 and "impact" not in result


def test_readiness_scope():
    """同一任务包含两项比赛，800 米专属片段不能用于 5000 米或通用判断。"""
    from racecoach.domain.plan_outline import checked_assessment

    source = dict(id="R1", scope="event", applicable_events=[800])
    payload = dict(task={"events_m": [800, 5000]}, recent_training={"key": []}, sources=[source])
    item = dict(area="专项", finding="部分具备", reason="有训练记录", action="保留",
                activity_ids=[], evidence_ids=["R1"])
    reply = dict(readiness=[item], requests=[dict(event_m=5000, question="衔接", terms=["赛后恢复"])])
    for event in (None, 5000):
        item["event_m"] = event
        with pytest.raises(InvalidOutline, match="不可引用"):
            checked_assessment(reply, payload)
    source["scope"] = "long_distance"
    assert checked_assessment(reply, payload)[0][0]["event_m"] == 5000
    payload["todo"] = {"method_activity": "A1"}
    gaps = []
    findings, _ = checked_assessment(reply, payload, gaps=gaps)
    assert findings and "训练方法" in gaps[0]
    payload["recent_training"]["key"] = [{"id": "A1"}]
    item.update(area="训练方法", activity_ids=["A1"])
    assert checked_assessment(reply, payload)[0][0]["activity_ids"] == ["A1"]


def test_partial_structure_retry():
    """第二次仅纠正一堂课时，第一堂已验证的工作段仍然保留。"""
    from racecoach.domain.plan_outline import checked_structure

    activity = {"id": "A1", "schemes": [{"id": "L1", "laps": [[1, 400, 80]]}]}
    data = {"activities": [activity, dict(activity, id="A2")]}
    verified = {}
    reply = _reply([["work", 1, 1]])
    with pytest.raises(InvalidOutline, match="A2"):
        checked_structure(reply, data, strict=True, verified=verified)
    reply["recent_training"]["key"][0]["id"] = "A2"
    result = checked_structure(reply, data, verified=verified)
    assert [a["work_count"] for a in result["key"]] == [1, 1]
    assert not result["gaps"]


def test_switch_account_before_delivery(monkeypatch, tmp_path):
    '''模拟最后一次调用期间账号变更。即使已有结果，也不得返回旧账号的预览。'''
    task = dict(events_m=[800], entries=[_race(800, "2030-01-02")],
                earliest="2030-01-01", last_date="2030-01-02")
    source = dict(fingerprint="account-A", task=task, data=dict(athlete={}, weeks=[], activities=[]))
    read = Mock(return_value=source)
    monkeypatch.setattr(plan_preview, "read_plan_inputs", read)
    monkeypatch.setattr(plan_preview, "_select_sources", Mock(return_value=[]))
    monkeypatch.setattr(plan_preview, "_knowledge", Mock(return_value=[dict(id="K", scope="general")]))
    monkeypatch.setattr(plan_preview, "_sources", Mock())
    monkeypatch.setattr(plan_preview, "_outline_request", Mock(return_value=(
        "大纲", dict(stage="outline", sources=[]))))

    def reply(prompt, data, remaining):
        '''仅在最后一步模拟绑定账号变化，确保检查发生在返回结果前。'''
        if data["stage"] == "select":
            return dict(ids=[], requests=[])
        read.return_value = dict(source, fingerprint="account-B")
        return dict(status="insufficient", gaps=["缺少资料"], phases=[])

    with pytest.raises(ValueError, match="账号"):
        plan_preview.preview(tmp_path, Mock(complete=reply))
