"""新版周规划的业务边界回归。不连接真实数据库或模型。"""

import pytest

from racecoach.application.weekly_plan import _generate
from racecoach.domain.weekly_plan import validate_weekly_plan
from racecoach.domain.plan_outline import InvalidOutline


def sample():
    """同周跨两个阶段，里程预估高于已量化目的，故意保留差异。"""
    ctx = dict(windows=[dict(week=8, events_m=[800], max_days=6, stages=[dict(id="P1"), dict(id="P2")])],
               readiness=[], task=dict(events_m=[800]), sources=[dict(id="V1", allowed_events_m=[800]),
                                                               dict(id="V2", allowed_events_m=[5000])])
    run = dict(id="W8T1", purpose="一般耐力", days=4, role="main", kind="run", intensity="轻松",
               terms=["持续跑"], events_m=[800], recovery="按需恢复", evidence_ids=["V1"],
               amount=dict(unit="m", minimum=32000, maximum=38000))
    week = dict(week=8, phase_ids=["P1", "P2"], objective="衔接", training_days=6, hard_days=2,
                basis="已有类似训练", purposes=[run], total_m=[70000, 80000], evidence_ids=["V1"])
    return dict(status="draft", weeks=[week]), ctx


def test_no_forced_mileage():
    """第八周不反算一般耐力里程，缺少专项历史也允许保留暂未量化的目标。"""
    reply, data = sample()
    week = reply["weeks"][0]
    week["purposes"].append(dict(week["purposes"][0], id="T2", purpose="专项耐力", amount=None, days=1))
    week["total_m"].reverse()
    row = validate_weekly_plan(reply, data)["weeks"][0]
    assert row["total_m"] == [70000, 80000]
    assert row["purposes"][0]["amount"]["maximum"] == 38000
    assert row["purposes"][1]["amount"] is None


@pytest.mark.parametrize("error", [dict(days=7), dict(events_m=[5000]), dict(evidence_ids=["V2"]),
                                  dict(evidence_ids=["fake"]), dict(intensity=""), dict(recovery=""),
                                  dict(amount=dict(unit="sets", minimum=1, maximum=3))])
def test_bad_purpose(error):
    """引用、适用性、频率和强度仍须校验。"""
    reply, data = sample()
    reply["weeks"][0]["purposes"][0].update(error)
    with pytest.raises(InvalidOutline):
        validate_weekly_plan(reply, data)


@pytest.mark.parametrize("value", [6, 7])
def test_only_one_patch(value):
    """一次修正后再验，若仍超过可训练日不能再次请求。"""
    from unittest.mock import Mock

    reply, data = sample()
    reply["weeks"][0]["training_days"] = 7
    invoke = Mock(side_effect=[reply, dict(status="corrected", corrections={"F1": value})])
    prompts = Mock()
    prompts.prepare.return_value = ("修正", {"sources": []})
    if value == 6:
        result = _generate(prompts, ("", data), invoke)
        assert result["weeks"][0]["training_days"] == 6
    else:
        with pytest.raises(InvalidOutline):
            _generate(prompts, ("", data), invoke)
    assert invoke.call_count == 2
    assert reply["weeks"][0]["training_days"] == 7


def test_explicit_unknown_is_not_zero():
    """真实补丁保留单位却缺少两个端点，仍然表示未知；单边缺失不能静默吞掉。"""
    reply, data = sample()
    amount = reply["weeks"][0]["purposes"][0]["amount"]
    amount.update(minimum=None, maximum=None)
    assert validate_weekly_plan(reply, data)["weeks"][0]["purposes"][0]["amount"] is None
    amount["maximum"] = 2000
    with pytest.raises(InvalidOutline):
        validate_weekly_plan(reply, data)


@pytest.mark.parametrize("value", [["V1"], {"evidence_ids": ["V1"]}])
def test_correction_sees_real_source_and_keeps_ids(value):
    """复现第3周错引项目。修正时保留 V 编号、原文和项目范围。"""
    from unittest.mock import Mock
    from racecoach.application.training_plan import PlanPrompts
    from racecoach.application.skills import SkillCatalog, ROOT

    reply, data = sample()
    reply["weeks"][0]["purposes"][0]["evidence_ids"] = ["V2"]
    for source in data["sources"]:
        source["excerpt"] = "训练依据"
    prompts = PlanPrompts(SkillCatalog(legacy=False), "test", ROOT)
    invoke = Mock(side_effect=[reply, dict(status="corrected", corrections={"F1": value})])
    result = _generate(prompts, ("", data), invoke)
    fix = invoke.call_args.args[0][1]
    assert fix["sources"][0] == data["sources"][0]
    assert result["weeks"][0]["purposes"][0]["evidence_ids"] == ["V1"]


@pytest.mark.parametrize("field,value", [("activity_ids", ["missing"]),
                                        ("hard_days", 7), ("week", 9), ("training_days", 0)])
def test_calendar_and_history_limits(field, value):
    """周序、历史活动和训练日上限不因允许里程偏差而放宽。"""
    reply, data = sample()
    reply["weeks"][0][field] = value
    with pytest.raises(InvalidOutline):
        validate_weekly_plan(reply, data)


def test_batch_covers_multiple_weeks_and_rest(monkeypatch):
    """三个连续周共用一次请求，第四周仅固定赛历时无需调用。"""
    from racecoach.application import weekly_plan
    from racecoach.application.training_plan import PlanPrompts
    from racecoach.application.skills import SkillCatalog, ROOT

    phase = dict(id="P1", objective="基础", events_m=[800], load_strategy="逐步恢复", requests=[])
    calendar = []
    for i in range(4):
        day = f"2030-01-{i * 7 + 1:02d}"
        calendar.append((phase, dict(week=i + 1, start=day, end=day, fixed=[],
                                     slots={day: []} if i < 3 else {})))
    hit = dict(id="X", document_version=2, content_hash="hash", title="训练", locator="第1页",
               scope="event", applicable_events=[800], excerpt="一般耐力")
    monkeypatch.setattr(weekly_plan, "_load_sources", lambda *_: [hit])
    monkeypatch.setattr("racecoach.application.training_plan._sources", lambda *_: [hit])
    calls = []

    def invoke(request, validate):
        """读取本次所有窗口，模拟有效回复并核对合批。"""
        payload = request[1]
        calls.append(payload["stage"])
        assert [a["event_m"] for a in payload["readiness"]] == [None, 800]
        assert payload["task"]["availability"] == {"max_days": 6}
        assert "confirmed_reps" not in request[0] and "race_days" in request[0]
        rows = []
        for w in payload["windows"]:
            row = sample()[0]["weeks"][0]
            row.update(week=w["week"], phase_ids=["P1"], hard_days=0, training_days=1)
            row["purposes"][0]["days"] = 1
            rows.append(row)
        return validate(dict(status="draft", weeks=rows), payload)

    summary = dict(readiness=[dict(event_m=e, finding="部分具备") for e in (None, 800, 5000)],
                   weeks=[], athlete={}, history_12w={"weeks": []})
    task = dict(events_m=[800], entries=[], availability={"max_days": 6, "availability": {}})
    prompts = PlanPrompts(SkillCatalog(legacy=False), "batch", ROOT)
    result = weekly_plan.build_weekly_plan(prompts, task, summary, calendar, [], invoke)
    assert calls == ["weekly_plan"]
    assert result["status"] == "draft" and len(result["weeks"]) == 4
    assert result["weeks"][-1]["training_days"] == 0
    assert result["weeks"][2]["changes"]["previous_week"] == 2


def test_keep_each_event(monkeypatch):
    """八段共用与兼项资料超过旧周容量时仍保留全部原文及原始顺序。"""
    from racecoach.application import training_plan
    from racecoach.application.skills import SkillCatalog, ROOT

    scopes = [[800, 1500], [800], [800], [800, 1500], [1500], [1500], [800, 1500], [800, 1500]]
    hits = [dict(id=str(i), scope="event", applicable_events=events, excerpt=str(i) + "资料" * 450)
            for i, events in enumerate(scopes)]
    monkeypatch.setattr(training_plan, "_sources", lambda path, purpose, events, hits: hits)
    monkeypatch.delenv("RACECOACH_CONTEXT_TOKENS", raising=False)
    prompts = training_plan.PlanPrompts(SkillCatalog(legacy=False), "weekly", ROOT)
    _, data = prompts.prepare("weekly_plan", task={"events_m": [800,1500]}, todo={"goal":"兼项"}, data={}, hits=hits)
    assert [s["excerpt"] for s in data["sources"]] == [h["excerpt"] for h in hits]
    assert [s["allowed_events_m"] for s in data["sources"]] == scopes


@pytest.mark.parametrize("case", ["ok", "path", "brackets", "duplicate", "wrong", "unverified", "repeat"])
def test_week_repair_search(monkeypatch, case):
    """一批报缺只检索一次，原编号不漂移，补查不足时停止。"""
    from unittest.mock import Mock
    from racecoach.application import training_plan
    from racecoach.application.skills import SkillCatalog, ROOT

    reply, data = sample()
    data.update(stage="weekly_plan", task=dict(events_m=[800, 1500]))
    data["windows"][0]["events_m"].append(1500)
    reply["weeks"][0]["purposes"][0].update(events_m=[800, 1500], purpose="专项速度")
    prompts = training_plan.PlanPrompts(SkillCatalog(legacy=False), "weekly", ROOT)
    hit = dict(id="new" if case != "duplicate" else "old", scope="event",
               applicable_events=[5000 if case == "wrong" else 1500], excerpt="专项练习")
    prompts.search = Mock(return_value={"data": {"hits": [hit]}})
    monkeypatch.setattr(training_plan, "_sources", lambda path, purpose, events, hits: hits)
    hits, evidence = [{"id":"old"}, {"id":"other"}], []
    gap = dict(status="knowledge_gap", fields=["F1"], reason="缺少兼项依据")
    if case == "brackets":
        gap["fields"] = ["weeks[0].purposes[0].evidence_ids"]
    if case == "path":
        gap["fields"] = ["weeks.0.purposes.0.evidence_ids"]
    answer = dict(status="corrected", corrections={"F1": ["V1", "V3"] if case != "unverified" else ["V1"]})
    invoke = Mock(side_effect=[reply, gap, gap if case=="repeat" else answer])
    if case in ("ok", "path", "brackets"):
        result = _generate(prompts, ("",data), invoke, hits, evidence)
        assert result["weeks"][0]["purposes"][0]["evidence_ids"] == ["V1","V3"]
        assert hits[-1] == hit and evidence == [[hit]]
        assert invoke.call_args.args[0][1]["supplement_ids"] == ["V3"]
    else:
        with pytest.raises(InvalidOutline):
            _generate(prompts, ("",data), invoke, hits, evidence)
    assert prompts.search.call_count == 1 and invoke.call_count <= 3


def test_administration_is_not_conditioning():
    """第4周补记任务不占体能课，实际恢复跑仍保留，原始回复不被修改。"""
    reply, data = sample()
    goals = reply["weeks"][0]["purposes"]
    goals.append(dict(goals[0], id="T2", purpose="恢复监测与补记训练目的", role="support", kind="conditioning"))
    goals.append(dict(goals[0], id="T3", purpose="恢复跑与心率监测", role="support"))
    result = validate_weekly_plan(reply, data)
    assert len(goals) == 3 and result["gaps"]
    assert [g["id"] for g in result["weeks"][0]["purposes"]] == ["W8T1", "T3"]


def test_competition_timing_and_order():
    """复现真实跨阶段周。减量需结合证据复核，不自动否定；明确的事实错误须修正。"""
    from racecoach.domain.plan_facts import race_timing, stage_checks, contradiction, checked_notes

    entries = [dict(id="E2", event_m=800, local_date="2027-04-16"),
               dict(id="E3", event_m=1500, local_date="2027-04-17")]
    timing = race_timing(entries, "2027-02-28", "2027-03-06", [800, 1500])
    assert timing == [["E2",800,47,41], ["E3",1500,48,42]]
    assert not contradiction("800 米次日参加 1500 米", entries)
    assert contradiction("4月17日800米比赛", entries)
    assert contradiction("E2 1500米", entries)
    assert "2027-04-16" in checked_notes(["1500 米与次日 800 米连续比赛"], entries)[0]
    reply, data = sample()
    data["task"]["entries"] = entries
    w = data["windows"][0]
    w.update(start="2027-02-28", end="2027-03-06", competitions=[], race_days=timing)
    row = reply["weeks"][0]
    row.update(objective="周中转入赛前减量", basis="本周首日距 E2 47 天")
    validate_weekly_plan(reply, data)
    facts = stage_checks(dict(w, **row), entries, dict(hard_days=1))
    assert facts["taper_race_days"] == timing[:1] and facts["hard_day_change"] == [1,2]
    for error in ("本周为比赛周", "本周首日距 E2 7 天", "1500 米与次日 800 米"):
        row["basis"] = error
        with pytest.raises(InvalidOutline) as exc:
            validate_weekly_plan(reply, data)
        assert ("weeks",0,"basis") in exc.value.fields


def test_general_purposes_and_scoped_evidence():
    """回放第 11 周两项通用练习。不能用通用标记绕过项目范围或专项要求。"""
    reply, data = sample()
    goals = reply["weeks"][0]["purposes"]
    goals[0].update(events_m=[], purpose="有氧恢复与一般耐力")
    goals.append(dict(goals[0], id="W8T2", purpose="力量耐力", kind="strength", amount=None))
    assert [g["events_m"] for g in validate_weekly_plan(reply, data)["weeks"][0]["purposes"]] == [[], []]
    goals[0].update(purpose="专项速度")
    goals[1].update(evidence_ids=["V2", "V7", "V8"])
    with pytest.raises(InvalidOutline) as exc:
        validate_weekly_plan(reply, data)
    fields = exc.value.fields
    assert ("weeks", 0, "purposes", 0, "events_m") in fields
    hint = fields["weeks", 0, "purposes", 1, "evidence_ids"]
    assert all(key in hint for key in ["V1", "V2", "V7", "V8"])


@pytest.mark.parametrize("bad,expected", [([], [800]), (["V1"], 800)])
def test_project_patch_contract(bad, expected):
    """整列与单个元素的类型不同，修正请求明确给出本周可用的米数。"""
    from unittest.mock import Mock

    reply, data = sample()
    reply["weeks"][0]["purposes"][0].update(events_m=bad, purpose="专项速度")
    prompts = Mock()
    prompts.prepare.return_value = ("修正", {"sources": []})
    invoke = Mock(side_effect=[reply, dict(status="corrected", corrections={"F1": expected})])
    result = _generate(prompts, ("", data), invoke)
    contract = prompts.prepare.call_args.kwargs["data"]["repair"]["F1"]["expected"]
    assert contract["allowed"] == [800] and contract["example"] == expected
    assert result["weeks"][0]["purposes"][0]["events_m"] == [800]
    assert invoke.call_count == 2


def test_general_goal_daily_scope(monkeypatch):
    """通用课在周目标中只出现一次，每日查课例只用周依据能支持的项目。"""
    from unittest.mock import Mock
    from racecoach.application import daily_plan

    reply, _ = sample()
    week = reply["weeks"][0]
    week.update(start="2030-01-01", end="2030-01-07", stages=[], events_m=[800, 1500], total_goal_m=None)
    goal = week["purposes"][0]
    goal.update(events_m=[], eligible_events_m=[1500])

    def references(prompts, phase, target):
        """模拟检索到一篇原文，同时核对交给检索器的范围。"""
        only, = target["targets"]
        assert only["general"] and only["events_m"] == [1500]
        only["source_ids"] = ["D1"]
        return [dict(scope="general")]

    monkeypatch.setattr(daily_plan, "_references", references)
    prompts = Mock()
    daily_plan._request(prompts, {}, dict(athlete={}, recent_training={"key": []}), week,
                        {"slots": {}}, [], None)
    item, = prompts.prepare.call_args.kwargs["data"]["week_goal"]["purposes"]
    assert item["refs_by_event"] == {"1500": ["D1"]}
    assert goal["events_m"] == [] and "source_ids" not in goal


@pytest.mark.parametrize("fault", ["order", "missing", "duplicate", "copies", "bad_field", "failed", "gap"])
def test_isolate_one_week(fault):
    """三周乱序、缺周、冲突或单字段损坏时，检查正确周不被重新生成。"""
    from copy import deepcopy
    from unittest.mock import Mock

    original, data = sample()
    data["windows"] = [dict(data["windows"][0], week=n) for n in (1, 2, 3)]
    weeks = [dict(deepcopy(original["weeks"][0]), week=n, objective=f"方向{n}", phase_ids=["错"]) for n in (1, 2, 3)]
    raw = dict(status="draft", weeks=list(reversed(weeks)))
    if fault in ("missing", "failed", "copies"):
        raw["weeks"].pop(1)
    if fault == "duplicate":
        raw["weeks"].append(dict(weeks[1], hard_days=1))
    if fault == "bad_field":
        weeks[1]["training_days"] = 8
    answers = [raw]
    if fault == "bad_field":
        answers.append(dict(status="corrected", corrections={"F1": 6}))
    elif fault == "failed":
        answers.append(dict(status="insufficient", gaps=["没有阶段依据"], weeks=[]))
    elif fault == "gap":
        answers = [dict(status="insufficient", gaps=["资料不足"], weeks=[]),
                   *[dict(status="draft", weeks=[w]) for w in weeks]]
    elif fault == "copies":
        answers.append(dict(status="draft", weeks=[weeks[1], deepcopy(weeks[1])]))
    elif fault != "order":
        answers.append(dict(status="draft", weeks=[weeks[1]]))
    prompts = Mock()
    prompts.prepare.return_value = ("修正", {"sources": []})
    invoke = Mock(side_effect=answers)
    result = _generate(prompts, ("", data), invoke, [], [], keep_partial=True)
    if fault == "failed":
        assert result["status"] == "insufficient"
        assert [r["week"] for r in result["weeks"]] == [1]
        assert [r["week"] for r in result["retained"]] == [3]
        return
    assert result["status"] == "draft"
    assert [w["objective"] for w in result["weeks"]] == ["方向1", "方向2", "方向3"]
    assert all(w["phase_ids"] == ["P1", "P2"] for w in result["weeks"])
    assert invoke.call_count == len(answers)
    if fault in ("missing", "duplicate"):
        assert invoke.call_args.args[0][1]["windows"] == data["windows"][1:2]


def test_known_units_and_empty_total():
    """公里换米并排序，双空不等于零，只有一端时不能猜另一端。"""
    reply, payload = sample()
    row = reply["weeks"][0]
    row["total_m"] = [None, None]
    amount = row["purposes"][0]["amount"]
    amount.update(unit="km", minimum=12, maximum=9)
    result = validate_weekly_plan(reply, payload)["weeks"][0]
    assert result["total_m"] is None
    assert result["purposes"][0]["amount"] == dict(unit="m", minimum=9000, maximum=12000)
    amount["minimum"] = None
    with pytest.raises(InvalidOutline):
        validate_weekly_plan(reply, payload)


def test_collect_week_schema_and_constraints():
    """缺少强度不能掩盖同周训练天数和资料适用项目的错误。"""
    from unittest.mock import Mock

    reply, data = sample()
    row = reply["weeks"][0]
    row.update(training_days=7)
    goal = row["purposes"][0]
    goal.update(evidence_ids=["V2"])
    del goal["intensity"]
    prompts = Mock()
    prompts.prepare.return_value = ("修正", {"sources": []})
    corrections = {"training_days": 6, "intensity": "轻松", "evidence_ids": ["V1"]}

    def invoke(request, validate):
        """一次性回答三处独立错误。"""
        if request[0] != "修正":
            return reply
        issues = prompts.prepare.call_args.kwargs["data"]["repair"]
        assert {item["path"][-1] for item in issues.values()} == set(corrections)
        return dict(status="corrected", corrections={k: corrections[v["path"][-1]] for k, v in issues.items()})

    assert _generate(prompts, ("周目标", data), invoke)["status"] == "draft"
    assert prompts.prepare.call_count == 1


def test_repair_non_adjacent_weeks_together():
    '''第 1、3 周共用一次修正，正确的第 2 周不发送且原样保留。'''
    from copy import deepcopy
    from unittest.mock import Mock

    reply, data = sample()
    weeks = [dict(deepcopy(reply["weeks"][0]), week=n, objective=f"方向{n}") for n in (1, 2, 3)]
    data["windows"] = [dict(data["windows"][0], week=n) for n in (1, 2, 3)]
    weeks[0]["training_days"] = 7
    weeks[2]["purposes"][0]["days"] = 7
    original = deepcopy(weeks)
    prompts = Mock()
    prompts.prepare.return_value = ("修正", {"sources": []})
    invoke = Mock(side_effect=[dict(status="draft", weeks=weeks),
                               dict(status="corrected", corrections={"F1": 6, "F2": 4})])
    result = _generate(prompts, ("", data), invoke)
    patch = prompts.prepare.call_args.kwargs["data"]
    assert [w["week"] for w in patch["constraints"]] == [1, 3]
    assert {r["week"] for r in patch["affected_rows"].values()} == {1, 3}
    assert result["weeks"][1]["objective"] == "方向2"
    assert invoke.call_count == 2 and weeks == original


@pytest.mark.parametrize("scope,expected", [([5000], []), ([5000, 800], [800])])
def test_post_race_background(scope, expected):
    """上周比赛可解释本周恢复，但不能让每日排课把已结束的比赛当成新目标。"""
    reply, data = sample()
    data["windows"][0]["start"] = "2030-01-08"
    data["task"]["entries"] = [dict(local_date="2030-01-07", event_m=5000)]
    goal = reply["weeks"][0]["purposes"][0]
    goal.update(purpose="赛后恢复耐力", events_m=scope)
    result = validate_weekly_plan(reply, data)
    assert result["weeks"][0]["purposes"][0]["events_m"] == expected
    assert goal["events_m"] == scope


@pytest.mark.parametrize("change", ["future", "special", "citation", "cancelled"])
def test_recovery_requires_real_background(change):
    """未来比赛、取消场次、专项配速和不适用的原文不能通过恢复训练绕过校验。"""
    reply, data = sample()
    data["windows"][0]["start"] = "2030-01-08"
    race = dict(local_date="2030-01-07", event_m=5000)
    data["task"]["entries"] = [race]
    goal = reply["weeks"][0]["purposes"][0]
    goal.update(purpose="赛后恢复耐力", events_m=[5000])
    if change == "future":
        race["local_date"] = "2030-01-09"
    elif change == "special":
        goal["intensity"] = "5000米比赛配速"
    elif change == "citation":
        goal["evidence_ids"] = ["V2"]
    else:
        race["status"] = "cancelled"
    with pytest.raises(InvalidOutline):
        validate_weekly_plan(reply, data)


@pytest.mark.parametrize("retry", [False, True])
def test_same_prescription_different_prose(retry):
    """初次生成和单周重排共用去重规则。文字不同仍应保留第一份完整安排。"""
    from unittest.mock import Mock

    reply, data = sample()
    row = reply["weeks"][0]
    reply["weeks"].append(dict(row, objective="另一种表述", basis="相同数据的另一种说明"))
    answers = [dict(status="draft", weeks=[]), reply] if retry else [reply]
    invoke = Mock(side_effect=answers)
    result = _generate(None, ("", data), invoke)
    assert len(result["weeks"]) == 1 and result["weeks"][0]["basis"] == row["basis"]
    assert invoke.call_count == len(answers)


@pytest.mark.parametrize("failure", ["replacement", "partial", "unchanged"])
def test_one_failed_week_does_not_block_others(failure):
    """前一周重排失败、漏回补丁或返回原值时，后一周仍能修正并保存。"""
    from unittest.mock import Mock

    reply, data = sample()
    data["windows"] = [dict(data["windows"][0], week=n) for n in (1, 2)]
    first, second = [dict(reply["weeks"][0], week=n, training_days=7) for n in (1, 2)]
    if failure == "replacement":
        answers = [dict(status="draft", weeks=[second]),
                   dict(status="draft", weeks=[first, dict(first, hard_days=1)]),
                   dict(status="corrected", corrections={"F1": 6})]
    else:
        values = {"F2": 6} if failure == "partial" else {"F1": 7, "F2": 6}
        answers = [dict(status="draft", weeks=[first, second]), dict(status="corrected", corrections=values)]
    prompts = Mock()
    prompts.prepare.return_value = ("修正", {"sources": []})
    invoke = Mock(side_effect=answers)
    result = _generate(prompts, ("", data), invoke, keep_partial=True)
    assert result["status"] == "insufficient" and not result["weeks"]
    assert [(w["week"], w["training_days"]) for w in result["retained"]] == [(2, 6)]
    assert invoke.call_count == len(answers)


def test_week_balance_sources_and_units():
    '''多日目的只算一次。缺少辅助跑时保留未知，资料编号须属于实际引用。'''
    from racecoach.domain.running_volume import weekly_balance
    reply, data = sample()
    week = reply["weeks"][0]
    week["volume_basis"] = dict(source_id="V1", principle="阶段过渡", application="参考个人同类周")
    checked = validate_weekly_plan(reply, data)["weeks"][0]
    checked["total_goal_m"] = dict(minimum=70000, maximum=80000)
    result = weekly_balance(checked)
    assert result["status"] == "unknown" and result["unexplained_m"] == 32000
    checked["auxiliary_m"] = [1000, 2000]
    assert weekly_balance(checked)["status"] == "below"
    checked["purposes"][0]["amount"]["unit"] = "min"
    assert weekly_balance(checked)["pending"] == ["W8T1"]
    assert weekly_balance(checked)["status"] == "unknown"
    week["volume_basis"]["source_id"] = "V2"
    with pytest.raises(InvalidOutline):
        validate_weekly_plan(reply, data)
