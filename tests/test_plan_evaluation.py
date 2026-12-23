"""用固定的复核响应验证覆盖、权限、整轮回滚及修订次数，不访问外部服务。"""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from racecoach.application import training_plan
from racecoach.application.plan_evaluation import PlanEvaluation
from racecoach.application.skills import ROOT, SkillCatalog
from racecoach.domain.daily_plan import validate_daily
from racecoach.domain.plan_evaluation import apply_changes, checked_review, signals
from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.planned_load import planned_weeks


def fixture(monkeypatch, *, raw=False):
    """建立两堂训练、一个休息日和一个固定比赛的可复算草稿。"""
    source = dict(id="K", scope="general", excerpt="训练后留出恢复时间", title="训练", locator="1")
    prompts = training_plan.PlanPrompts(SkillCatalog(legacy=False), "qa", ROOT)
    prompts.search = Mock(return_value={"data": {"hits": [source]}})
    monkeypatch.setattr(training_plan, "_sources", lambda path, purpose, events, hits: [source])
    task = dict(events_m=[800], timezone="Asia/Shanghai", entries=[], availability=dict(venues=["track"], allow_double=False))
    phase = dict(id="P1", objective="专项耐力", events_m=[800], start="2030-01-01", end="2030-01-04",
                 load_strategy="恢复", evidence_ids=["K1"])
    plan = dict(status="draft", phases=[phase])
    purpose = dict(id="T1", role="main", kind="run", events_m=[800], purpose="专项耐力", days=1,
                   amount=None, terms=["间歇跑"], evidence_ids=["V1"], source_ids=["D1"])
    week = dict(week=1, start=phase["start"], events_m=[800], phase_ids=["P1"], stages=[deepcopy(phase)],
                objective="专项耐力", training_days=2, hard_days=2, max_days=3, total_goal_m=None,
                purposes=[purpose], evidence_ids=["V1"], basis="测试")
    weekly = dict(status="draft", weeks=[week], sources=[dict(id="V1", chunk_id="K")], running_reference={})
    slots = {f"2030-01-0{i}": [["12:00", "18:00"]] for i in range(1, 4)}
    data = dict(task=task, athlete={}, phase=dict(events_m=[800], stages=[phase]), week_goal=week,
                sources=[dict(id="D1", allowed_events_m=[800], excerpt=source["excerpt"])],
                batch=dict(slots=slots, remaining_days=3))
    block = dict(type="running", sets=1, reps_per_set=2, distance_m=300, goal_id="T1", source_id="D1",
                 target=dict(unit="percent", min=80, max=90, basis="自评"), between_reps=dict(mode="walk", duration_s=120),
                 evidence=dict(kind="principle", summary="恢复", application="参考本人记录"))
    rows = [dict(date=d, kind="training", event_m=800, start="14:00", duration_s=1800, high_intensity=True,
                 purpose="专项耐力", venue="track", warmup="热身", cooldown="放松", blocks=[block],
                 evidence_ids=["D1"], reason="测试") for d in list(slots)[:2]]
    rows.append(dict(date="2030-01-03", kind="rest", reason="恢复"))
    if raw:
        # 为排课与复核衔接测试保留模型原始格式，独立复制两堂课以检测误改。
        return prompts, plan, weekly, data, [deepcopy(row) for row in rows], source
    result = validate_daily(dict(status="draft", gaps=[], sessions=rows), data)
    rows = result["sessions"]
    rows.append(dict(date=phase["end"], kind="race", event_m=800))
    for i, row in enumerate(rows, 1):
        row.update(id=f"S{i}", phase_id="P1", week=1)
        if row["kind"] == "training":
            row["evidence_ids"] = ["B1-D1"]
            row["blocks"][0]["source_id"] = "B1-D1"
    schedule = dict(status="draft", sessions=rows, checks=[result["checks"]], sources=[dict(id="B1-D1", chunk_id="K")],
                    weeks=planned_weeks(rows, task["timezone"]))
    summary = dict(athlete={}, history_12w={"weeks": []}, recent_training={"key": []})
    return (plan, weekly, schedule), (prompts, task, summary, {1: data}, None, [[source]], [], [source])


def issue(key, level="error"):
    """生成单项复核意见，使用当前任务中的真实对象和模拟原文编号。"""
    return dict(scope="block" if "." in key else "session", target_ids=[key], level=level, fact="恢复不足",
                reason="已给依据", evidence_ids=["K"])


@pytest.mark.parametrize("mode", ["pass", "warning", "rest", "block", "unresolved", "invalid", "repeat", "twice"])
def test_review_rounds(monkeypatch, mode):
    """一次覆盖全链路，模拟正常通过、修改成功、越权、重复修改和两轮后仍不通过。"""
    draft, setup = fixture(monkeypatch)
    original = deepcopy(draft)
    calls = []

    def invoke(request, validate):
        """只替换模型回答，保留真实提示词、权限、校验和全量复算。"""
        _, data = request
        stage = data["stage"]
        calls.append(stage)
        count = calls.count("amend")
        if stage == "amend":
            if mode == "unresolved":
                return validate(dict(status="unresolved", reason="缺依据"), data)
            item = data["issues"][0]
            fields = dict(kind="rest", reason="恢复") if mode == "rest" else dict(reps_per_set=3)
            if mode == "twice":
                fields["reps_per_set"] = count + 2
            change = dict(target_id="S4" if mode == "invalid" else item["target_ids"][0],
                          fields=fields, issue_ids=[item["id"]], reason="已核对", evidence_ids=["K"])
            return validate(dict(status="revised", changes=[change]), data)
        ids = data["checks"]["required_ids"]
        items = []
        if stage == "review_sessions" and mode != "pass" and (not count or mode in ("repeat", "twice")):
            items = [issue("S1" if mode == "rest" else "S1.B1", "warning" if mode == "warning" else "error")]
        status = "revise" if items and mode != "warning" else "pass"
        return validate(dict(status=status, checked_ids=ids, issues=items), data)

    reviewer = PlanEvaluation(*setup[:-1], invoke, setup[-1])
    _, _, result, report = reviewer.run(*draft)
    assert draft == original
    assert report["status"] == ("pass" if mode in ("pass", "warning", "rest", "block") else "unresolved"), report["reason"]
    assert report["modifications"] == {"rest": 1, "block": 1, "repeat": 1, "twice": 2}.get(mode, 0)
    assert set(report["checked_ids"]) == {"P1", "W1", "S1", "S2", "S3", "S4"}
    assert calls.count("amend") <= 2
    assert result["sessions"][-1] == original[2]["sessions"][-1]
    if mode == "rest":
        assert result["checks"][0]["training_days"] == 1
        assert result["weeks"][0]["session_count"] == 1
    if mode == "block":
        assert result["weeks"][0]["work_distance_m"]["value"] == 1500
    if mode in ("pass", "warning"):
        assert "amend" not in calls


def test_invalid_batch_rolls_back(monkeypatch):
    """后一个变更越权时，前一个合法变更也不能污染原草稿。"""
    draft, _ = fixture(monkeypatch)
    before = deepcopy(draft)
    with pytest.raises(InvalidOutline):
        apply_changes(*draft, [dict(target_id="S1", fields={"duration_s": 2000}),
                               dict(target_id="S4", fields={"kind": "rest", "reason": "改比赛"})])
    assert before == draft
    assert signals(draft[2])["hard_runs"] == [["2030-01-01", "2030-01-02", 2]]


@pytest.mark.parametrize("ids", [[], ["S1", "S1"], ["S2"], ["S1"]])
def test_missing_or_cross_event(ids):
    """漏审、重复、错对象以及只适合其他项目的资料都不能通过。"""
    data = dict(checks=dict(required_ids=["S1"], targets={"S1": dict(scope="session", events_m=[800])}),
                sources=[dict(id="K", allowed_events_m=[5000])])
    with pytest.raises(InvalidOutline):
        checked_review(dict(status="revise", checked_ids=ids, issues=[issue("S1")]), data)


def test_missing_evidence_stops_review(monkeypatch):
    """复核无法判断时保留草稿，不要求模型编造可执行修改。"""
    draft, setup = fixture(monkeypatch)

    def invoke(request, validate):
        """模拟独立复核无法核实关键依据。"""
        return validate(dict(status="insufficient", reason="缺少适用的比赛恢复资料"), request[1])

    reviewer = PlanEvaluation(*setup[:-1], invoke, setup[-1])
    _, _, result, report = reviewer.run(*draft)
    assert result["review_status"] == "unresolved"
    assert "比赛恢复资料" in report["reason"] and not report["modifications"]
    assert result["sessions"] == draft[2]["sessions"]


def test_review_cannot_prescribe_changes():
    """复核模型仍按旧约定指定修改方法时，拒绝整条回复。"""
    data = dict(checks=dict(required_ids=["S1"], targets={"S1": dict(scope="session", events_m=[800])}),
                sources=[dict(id="K", allowed_events_m=[800])])
    with pytest.raises(InvalidOutline, match="action"):
        checked_review(dict(status="revise", checked_ids=["S1"], issues=[dict(issue("S1"), action="改休息")]), data)


@pytest.mark.parametrize("mode", ["success", "empty", "repeat", "old_ref", "wrong_issue", "insufficient"])
def test_independent_revision(monkeypatch, mode):
    """验证补查范围、证据约束、失败回滚和再次复核时的上下文隔离。"""
    draft, setup = fixture(monkeypatch)
    original = deepcopy(draft)
    source = setup[-1][0]
    extra = dict(source, id="N", excerpt="专项课后恢复原则")
    other = dict(source, id="X", scope="event", applicable_events=[5000])
    searches, calls = [], []

    def search(terms, events, *, review=False):
        """补查模拟返回重复、其他项目和本项目的新原文。"""
        hits = [source]
        if not review:
            searches.append((terms, events))
            hits += [other] if mode == "empty" else [other, extra]
        return {"data": {"hits": hits}}

    def sources(path, purpose, events, hits):
        """保留本次调用选择的原文，模拟按编号去重。"""
        return list({h["id"]: h for h in hits}.values())

    setup[0].search = search
    monkeypatch.setattr(training_plan, "_sources", sources)

    def invoke(request, validate):
        """第一次修改请求补查，第二次根据新增原文独立给出方案。"""
        _, data = request
        calls.append(data["stage"])
        if data["stage"] == "amend":
            assert "action" not in data["issues"][0]
            assert data["draft"]["parent_sessions"]["S1"]["date"] == "2030-01-01"
            assert "S1" not in data["editable_ids"]
            if "supplement" not in data["draft"] or mode == "repeat":
                return validate(dict(status="need_evidence", issue_ids=["bad" if mode == "wrong_issue" else "I1"],
                                     terms=["课后恢复", "课后恢复"], reason="缺替代依据"), data)
            assert data["draft"]["supplement"]["source_ids"] == ["N"]
            if mode == "insufficient":
                return validate(dict(status="unresolved", reason="仍无法确定"), data)
            change = dict(target_id="S1.B1", fields=dict(reps_per_set=3), issue_ids=["I1"],
                          evidence_ids=["K" if mode == "old_ref" else "N"], reason="本次修改独有说明")
            return validate(dict(status="revised", changes=[change]), data)
        assert not {"previous_changes", "issues", "draft"}.intersection(data)
        assert "本次修改独有说明" not in str(data) and "缺替代依据" not in str(data)
        items = []
        if data["stage"] == "review_sessions":
            if "amend" not in calls:
                items = [issue("S1.B1")]
            else:
                assert "N" in data["original_ids"]
        return validate(dict(status="revise" if items else "pass",
                             checked_ids=data["checks"]["required_ids"], issues=items), data)

    reviewer = PlanEvaluation(*setup[:-1], invoke, setup[-1])
    _, _, result, report = reviewer.run(*draft)
    assert original == draft
    assert searches == ([] if mode == "wrong_issue" else [(["课后恢复"], [800])])
    assert calls.count("amend") <= 2
    if mode == "success":
        assert report["status"] == "pass" and calls.count("review_sessions") == 2
        assert report["rounds"][0]["searches"][0]["source_ids"] == ["N"]
        assert result["sessions"][0]["blocks"][0]["reps_per_set"] == 3
    else:
        assert report["status"] == "unresolved" and result["sessions"] == original[2]["sessions"]


def test_missing_main_cannot_pass(monkeypatch):
    '''专业复核未发现主要目的遗漏时，程序仍要求集中修正。'''
    draft, setup = fixture(monkeypatch)
    draft[2]["checks"][0]["purposes"][0]["status"] = "missing"

    def invoke(request, validate):
        '''模拟模型判通过但无法给出修正依据。'''
        data = request[1]
        if data["stage"] == "amend":
            return validate(dict(status="unresolved", reason="缺少依据"), data)
        return validate(dict(status="pass", checked_ids=data["checks"]["required_ids"], issues=[]), data)

    reviewer = PlanEvaluation(*setup[:-1], invoke, setup[-1])
    report = reviewer.run(*draft)[-1]
    assert report["status"] == "unresolved"
    assert any("缺少主要目的" in issue["fact"] for issue in report["issues"])


def test_cross_project_refs():
    '''分别覆盖两个项目即可，无关或只覆盖一个项目的资料不能通过。'''
    data = dict(checks=dict(required_ids=["S1", "S2"], targets={
        "S1": dict(scope="session", events_m=[800]), "S2": dict(scope="session", events_m=[1500])}),
        sources=[dict(id=k, allowed_events_m=[e]) for k, e in (("A", 800), ("B", 1500), ("C", 5000))])
    item = dict(issue("S1"), target_ids=["S1", "S2"], evidence_ids=["A", "B"])
    reply = dict(status="revise", checked_ids=["S1", "S2"], issues=[item])
    assert checked_review(reply, data)["status"] == "revise"
    for refs in (["A"], ["A", "B", "C"], ["A", "missing"]):
        item["evidence_ids"] = refs
        with pytest.raises(InvalidOutline):
            checked_review(reply, data)


@pytest.mark.parametrize("mode", ["empty", "timeout", "revoked"])
def test_review_fallback_and_interrupt(monkeypatch, mode):
    '''空检索可用本对象已授权原文。超时保留本轮核对进度，撤权必须停止。'''
    from racecoach.adapters.chat_model import ChatModelError
    from racecoach.application.skills import SkillError

    draft, setup = fixture(monkeypatch)
    setup[0].search.return_value = {"data": {"hits": []}}
    if mode == "revoked":
        monkeypatch.setattr(training_plan, "_sources", Mock(side_effect=SkillError("资料已撤权")))

    def invoke(request, validate):
        '''第二批超时，验证第一批已完成的记录不会丢失。'''
        data = request[1]
        assert data["original_ids"] == ["K"] and not data["independent_ids"]
        if mode == "timeout" and "W1" in data["checks"]["required_ids"]:
            raise ChatModelError("内部信息", help_text="模型请求超时")
        return validate(dict(status="pass", checked_ids=data["checks"]["required_ids"], issues=[]), data)

    reviewer = PlanEvaluation(*setup[:-1], invoke, setup[-1])
    if mode == "revoked":
        with pytest.raises(SkillError):
            reviewer.run(*draft)
        return
    schedule, report = reviewer.run(*draft)[-2:]
    assert schedule["sessions"] == draft[2]["sessions"]
    if mode == "timeout":
        assert report["checked_ids"] == ["P1"] and report["status"] == "unresolved"
        assert report["reason"] == "模型请求超时"
    else:
        assert report["status"] == "pass"


@pytest.mark.parametrize("hour", [14, 18, 24])
def test_first_day_recheck(monkeypatch, hour):
    '''首课已过时只在原时段顺延。无剩余时段或跨日必须停止，且不污染原稿。'''
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from racecoach.application import plan_preview

    draft, setup = fixture(monkeypatch)
    now = datetime(2030, 1, 1, 13, 55, tzinfo=ZoneInfo("Asia/Shanghai"))
    current = now.replace(hour=0, minute=0) + timedelta(hours=hour)
    monkeypatch.setattr(plan_preview, "now_utc", Mock(return_value=current))
    args = (draft, setup[3], None, setup[1], now, 120)
    if hour == 14:
        new = plan_preview._refresh_start(*args)
        assert new[2]["sessions"][0]["start"] == "14:03"
        assert new[2]["sessions"][1]["start"] == "14:00"
        assert new[2]["sessions"][0]["blocks"] == draft[2]["sessions"][0]["blocks"]
    else:
        with pytest.raises(InvalidOutline):
            plan_preview._refresh_start(*args)
    assert draft[2]["sessions"][0]["start"] == "14:00"


def test_replace_combined_structure_and_recheck(monkeypatch):
    """同周重排组合课允许改引已核验候选。重算后新来源可见，旧草稿不受影响。"""
    from racecoach.application.plan_recheck import recheck

    original, args = fixture(monkeypatch)
    payload = args[3][1]
    payload["sources"].append(dict(id="D2", allowed_events_m=[800], excerpt="慢跑恢复"))
    payload["_catalog"] = {"B1-D2": dict(id="B1-D2", chunk_id="K2")}
    payload["week_goal"]["purposes"][0]["source_ids"].append("D2")
    row = original[2]["sessions"][0]
    block = dict(row["blocks"][0], source_id="B1-D2", between_reps=dict(mode="jog", distance_m=100))
    change = dict(target_id=row["id"], fields=dict(blocks=[block], evidence_ids=["B1-D2"]))
    candidate = apply_changes(*original, [change])
    recheck(candidate, args[3], None, "Asia/Shanghai")
    assert candidate[2]["sessions"][0]["blocks"][0]["source_id"] == "B1-D2"
    assert {s["id"] for s in candidate[2]["sources"]} == {"B1-D1", "B1-D2"}
    assert row["blocks"][0]["source_id"] == "B1-D1"
    with pytest.raises(InvalidOutline):
        apply_changes(*original, [change, dict(target_id=row["id"]+".B1", fields=dict(sets=3))])


def test_daily_repairs_reach_final_review(monkeypatch):
    '''修正单位和多日时长后，整周含休息、比赛均进入复核。模型回复与检索结果固定。'''
    from racecoach.application import daily_plan

    prompts, plan, weekly, data, rows, source = fixture(monkeypatch, raw=True)
    task, week = data["task"], data["week_goal"]
    week["purposes"][0]["intensity"] = "自评80%–90%"
    rows[0]["blocks"][0]["target"]["unit"] = "rpe"
    for row in rows[:2]:
        row.update(duration_s=600, warmup_s=600, cooldown_s=300)
    data.update(stage="daily_plan", recent_training={"key": []})
    phase = plan["phases"][0]
    race = dict(kind="race", date=phase["end"], event_m=800)
    calendar = [(phase, dict(week=1, slots=data["batch"]["slots"], fixed=[race],
                             start=phase["start"], end=phase["end"]))]
    hit = dict(source, document_version=1, content_hash="test")
    monkeypatch.setattr(daily_plan, "_request", Mock(return_value=(("", data), [hit])))
    calls = []

    def invoke(request, validate):
        '''只模拟模型输出，保留真实补丁合并、整周复算和复核覆盖检查。'''
        payload = request[1]
        stage = payload["stage"]
        calls.append(stage)
        if stage == "daily_plan":
            reply = dict(status="draft", gaps=[], sessions=rows)
        elif stage == "fix_fields":
            reply = dict(status="corrected", corrections={"F1": 1800, "F2": 1900})
        else:
            reply = dict(status="pass", checked_ids=payload["checks"]["required_ids"], issues=[])
        return validate(reply, payload)

    inputs, evidence = {}, []
    summary = dict(athlete={}, history_12w={"weeks": []}, recent_training={"key": []})
    schedule = daily_plan.build_daily_plan(prompts, task, plan, summary, evidence, invoke, calendar,
                                           None, weekly, validation_inputs=inputs)
    assert schedule["status"] == "draft", schedule["gaps"]
    schedule["weeks"] = planned_weeks(schedule["sessions"], task["timezone"])
    reviewer = PlanEvaluation(prompts, task, summary, inputs, None, evidence, [], invoke, [source])
    _, _, result, report = reviewer.run(plan, weekly, schedule)
    assert report["status"] == "pass", report["reason"]
    assert calls[:2] == ["daily_plan", "fix_fields"] and calls.count("fix_fields") == 1
    assert set(report["checked_ids"]) == {"P1", "W1", "S1", "S2", "S3", "S4"}
    assert [r["duration_s"] for r in result["sessions"][:2]] == [1800, 1900]
    assert result["sessions"][0]["blocks"][0]["target"]["unit"] == "percent"
    assert rows[0]["blocks"][0]["target"]["unit"] == "rpe"


def test_week_gap_keeps_daily_review(monkeypatch):
    """周复核看到具体课表，单周资料不足不阻止后续各堂复核，也不能标为已通过。"""
    draft, setup = fixture(monkeypatch)

    def invoke(request, validate):
        """仅让周目标返回资料不足，阶段与课次均通过。"""
        data = request[1]
        ids = data["checks"]["required_ids"]
        if ids == ["W1"]:
            days = data["checks"]["details"][0]["days"]
            assert len(days) == 4 and days[0]["blocks"][0]["distance_m"] == 300
            assert days[0]["blocks"][0]["between_reps"]["duration_s"] == 120
            return validate(dict(status="insufficient", reason="缺周依据"), data)
        return validate(dict(status="pass", checked_ids=ids, issues=[]), data)

    reviewer = PlanEvaluation(*setup[:-1], invoke, setup[-1])
    report = reviewer.run(*draft)[-1]
    assert report["checked_ids"] == ["P1", "S1", "S2", "S3", "S4"]
    assert report["gaps"] == {"W1": "缺周依据"} and report["status"] == "unresolved"


def test_separate_repairs_keep_valid_changes(monkeypatch):
    '''一个课次修订缺原文时，独立课次的有效修改仍需重验，不能将未解决项判为通过。'''
    draft, setup = fixture(monkeypatch)
    fixed = False

    def invoke(request, validate):
        '''第一堂缺少依据，第二堂按有效依据改为三趟。'''
        nonlocal fixed
        data = request[1]
        if data["stage"] == "amend":
            problem = data["issues"][0]
            if problem["target_ids"] == ["S1.B1"]:
                return validate(dict(status="unresolved", reason="缺少依据"), data)
            fixed = True
            change = dict(target_id="S2.B1", fields=dict(reps_per_set=3),
                          issue_ids=[problem["id"]], reason="按依据调整", evidence_ids=["K"])
            return validate(dict(status="revised", changes=[change]), data)
        ids = data["checks"]["required_ids"]
        issues = [issue("S1.B1")] if "S1" in ids else []
        if not fixed and "S2" in ids:
            issues.append(issue("S2.B1"))
        return validate(dict(status="revise" if issues else "pass", checked_ids=ids, issues=issues), data)

    reviewer = PlanEvaluation(*setup[:-1], invoke, setup[-1])
    result, report = reviewer.run(*draft)[-2:]
    assert report["status"] == "unresolved" and report["modifications"] == 1
    assert [r["blocks"][0]["reps_per_set"] for r in result["sessions"][:2]] == [2, 3]


def test_week_label_requires_authorized_id():
    '''只有当前批次的周编号才能纠正层级，其他编号不能越权。'''
    data = dict(checks=dict(required_ids=["W1"], targets={"W1": dict(scope="week", events_m=[800])}),
                sources=[dict(id="K", allowed_events_m=[800])])
    reply = dict(status="revise", checked_ids=["W1"], issues=[issue("W1")])
    assert checked_review(reply, data)["issues"][0]["scope"] == "week"
    with pytest.raises(InvalidOutline):
        checked_review(dict(reply, issues=[issue("W2")]), data)


@pytest.mark.parametrize("status", ["below", "above", "partial", "unknown"])
def test_volume_review_even_when_model_passes(monkeypatch, status):
    '''模拟模型遗漏差异。确定偏高或偏低要进入集中修改，未确定的差异只提示。'''
    draft, setup = fixture(monkeypatch)
    week = draft[1]["weeks"][0]
    week["total_goal_m"] = dict(minimum=1000, maximum=2000)
    check = draft[2]["checks"][0]
    check["total_status"] = status
    calls = []

    def invoke(request, validate):
        '''专业复核漏报，集中修改没有充分依据，不得消除已知差异。'''
        data = request[1]
        if data["stage"] == "amend":
            calls.append(data)
            assert data["draft"]["aliases"]["V1"] == "K"
            return validate(dict(status="unresolved", reason="缺少依据"), data)
        return validate(dict(status="pass", checked_ids=data["checks"]["required_ids"], issues=[]), data)

    report = PlanEvaluation(*setup[:-1], invoke, setup[-1]).run(*draft)[-1]
    assert len(calls) == int(status in ("below", "above"))
    assert report["status"] == ("unresolved" if calls else "pass")
    assert any("课表已知跑量" in issue["fact"] for issue in report["issues"])


def test_purpose_change_recomputed(monkeypatch):
    '''修正只涉及指定目的，复算必须用新范围，原始输入和草稿保持不变。'''
    draft, setup = fixture(monkeypatch)
    week = draft[1]["weeks"][0]
    week["purposes"][0]["amount"] = dict(unit="m", minimum=400, maximum=600)
    draft[2]["checks"][0]["purposes"][0].update(
        status="above", expected=week["purposes"][0]["amount"], known_range=[1200, 1200])

    def invoke(request, validate):
        '''仅修改目的周累计，不修改每日处方。'''
        data = request[1]
        if data["stage"] == "amend":
            change = dict(target_id="W1", issue_ids=[i["id"] for i in data["issues"]], evidence_ids=["K"],
                          reason="单日量误作周量", fields=dict(basis="两次同样训练，合计四趟",
                          purpose_m={"T1": dict(minimum=1200, maximum=1200)}))
            return validate(dict(status="revised", changes=[change]), data)
        return validate(dict(status="pass", checked_ids=data["checks"]["required_ids"], issues=[]), data)

    _, updated, schedule, report = PlanEvaluation(*setup[:-1], invoke, setup[-1]).run(*draft)
    assert report["status"] == "pass" and report["modifications"] == 1
    assert schedule["checks"][0]["purposes"][0]["status"] == "within"
    assert updated["weeks"][0]["balance"]["work_m"] == [1200, 1200]
    assert week["purposes"][0]["amount"]["maximum"] == 600
