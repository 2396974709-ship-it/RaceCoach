"""验证每日草稿按阶段衔接、限制跨周重复、拒绝错误结构，测试不使用云端密钥。"""

from datetime import datetime
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from racecoach.application import plan_preview, training_plan
from racecoach.domain.plan_schedule import calendar_batches, checked_batch, Running
from racecoach.domain.plan_outline import InvalidOutline


def _task():
    """构造横跨两周、最后一天有两场比赛的输入。"""
    races = [dict(id="E1", event_m=800, local_date="2030-01-10", local_start_time="09:00",
                  status="scheduled", days_left=9),
             dict(id="E2", event_m=800, local_date="2030-01-10", local_start_time=None,
                  status="pending_qualification", days_left=9)]
    return dict(entries=races, events_m=[800], earliest="2030-01-01", last_date="2030-01-10",
                timezone="Asia/Shanghai", default_afternoons=list(range(1, 8)),
                availability=dict(venues=["track"], max_days=5, allow_double=False, availability=[], days_off=[]))


def _phase(key, start, end):
    """提纲已包含供后续排课使用的检索条件。"""
    return dict(id=key, start=start, end=end, events_m=[800], objective="发展专项耐力",
                selection_reason="已有训练", duration_reason="依据倒计时", transition_criteria="能稳定完成",
                load_strategy="维持", evidence_ids=["K1"], activity_ids=[],
                requests=[dict(event_m=800, terms=["专项课例"], question="如何安排")])


def _training(day="2030-01-01", **changes):
    """一堂有趟间及组间恢复的跑步课。"""
    run = dict(type="running", sets=2, reps_per_set=3, distance_m=300,
               evidence=dict(kind="example", summary="分组间歇", application="适合近期训练规模"),
               example=dict(sets=1, reps_per_set=6, distance_m=300),
               target=dict(min=200, max=216, unit="s_per_km", basis="近期配速"),
               between_reps=dict(mode="jog", duration_s=60), between_sets=dict(mode="walk", duration_s=120))
    row = dict(kind="training", date=day, event_m=800, start="14:00", duration_s=1800,
               venue="track", purpose="测试", warmup="慢跑", cooldown="放松",
               blocks=[run], evidence_ids=["D1"], reason="衔接训练")
    return row | changes


def _payload():
    """默认只允许下午一堂课且只有 D1 可供引用。"""
    return dict(task=_task(), phase={"events_m": [800]}, athlete={},
                batch=dict(slots={"2030-01-01": [["12:00", "18:00"]]}, remaining_days=1),
                citations_by_event={"800": ["D1"]})


def _draft(rows):
    """模拟模型按契约提交一批记录。"""
    return dict(status="draft", gaps=[], sessions=rows)


@pytest.mark.parametrize("rows", [
    [], [_training(venue="gym")], [_training(date="2030-01-02")], [_training(start="17:31")],
    [_training(evidence_ids=["K1"])], [_training(event_m=1500)], [_training(duration_s=719)],
    [_training(), _training(start="16:00")], [_training(blocks=[])],
    [_training(), dict(kind="rest", date="2030-01-01", reason="休息")],
])
def test_bad_batch(rows):
    """日历、场地、时长和引用任一不合格均不能返回完整草稿。"""
    with pytest.raises(InvalidOutline):
        checked_batch(_draft(rows), _payload())


def test_mixed_and_double():
    """同日两练允许首尾相接，混合课不重复计算，检查动作单位与最大重量缺失。"""
    data = _payload()
    data["task"]["availability"]["allow_double"] = True
    row = _training()
    assert Running.model_validate(row["blocks"][0]).minimum_seconds() == 720
    for kind, name, unit in [("strength", "bench_press", "reps"), ("technique", "a_skip", "distance"),
                             ("conditioning", "high_knees", "duration")]:
        row["blocks"].append(dict(type=kind, exercise=name, unit=unit, sets=2, rest_s=30, amount=10,
                                  intensity="适中"))
    row["blocks"][1]["percent_1rm"] = 60
    result = checked_batch(_draft([_training(start="14:30"), row]), data)
    assert len(result) == 2 and len(result[0]["blocks"]) == 4
    with pytest.raises(InvalidOutline):
        checked_batch(_draft([row, _training(start="14:29")]), data)
    row["blocks"][1].pop("percent_1rm")
    row["blocks"][1]["weight_kg"] = 60
    with pytest.raises(InvalidOutline, match="实测"):
        checked_batch(_draft([row]), data)
    data["athlete"]["references"] = [dict(type="strength_1rm", exercise_key="bench_press", weight_g=100000)]
    assert checked_batch(_draft([row]), data)
    row["blocks"][2]["unit"] = "reps"
    with pytest.raises(InvalidOutline):
        checked_batch(_draft([row]), data)


def test_calendar():
    """过期时段不补排，相邻窗口合并，比赛日和待晋级场次不被禁练日覆盖。"""
    task = _task()
    task["default_afternoons"] = []
    task["availability"]["availability"] = [{"weekday": 2, "from": "14:00", "to": "15:00"},
                                             {"weekday": 2, "from": "15:00", "to": "16:30"}]
    now = datetime(2030, 1, 1, 15, 15, tzinfo=ZoneInfo(task["timezone"]))
    phases = [_phase("P1", "2030-01-01", "2030-01-10")]
    (_, one), (_, two) = calendar_batches(task, phases, now)
    assert one["slots"] == {"2030-01-01": [["15:16", "16:30"]]}
    assert two["slots"] == {"2030-01-08": [["14:00", "16:30"]]}
    assert [r["kind"] for r in two["fixed"]] == ["unavailable", "race", "reserved"]


@pytest.mark.parametrize("failure", ["new_daily", "none", "reconcile", "rollback_gap", "mixed_dates", "warmup_retry", "field_repair", "repeat_field", "repair_changed", "repair_risk", "review_fail", "weekly_only", "allocation_only", "allocation_gap", "weekly_gap", "insufficient", "changed", "invalid", "midnight", "timeout", "revoked"])
def test_full_preview(monkeypatch, tmp_path, failure):
    """覆盖原有只读预览及各类失败返回。"""
    _preview_case(monkeypatch, tmp_path, failure)


@pytest.mark.parametrize("interrupt", ["daily_plan", "review_sessions"])
def test_persistent_preview(monkeypatch, mysql_config, interrupt):
    """真实 MySQL 续跑两周课表。第 2 周或复核超时后，第 1 周不得再次调用模型。"""
    from racecoach.storage.database import prepare_database, connect, ensure_local_profile

    prepare_database(mysql_config)
    with connect(mysql_config) as db:
        ensure_local_profile(db)
        db.execute("INSERT INTO race_goal(id,profile_id,primary_event_m) VALUES ('g',1,800)")
        db.execute("""INSERT INTO race_entry(id,goal_id,event_m,stage,local_date,seq_in_day,status)
                      VALUES ('e','g',800,'single','2030-01-10',1,'scheduled')""")
    _preview_case(monkeypatch, mysql_config, "new_daily", interrupt)
    with connect(mysql_config) as db:
        assert db.execute("SELECT COUNT(*) FROM plan_revision").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM planned_session").fetchone()[0] == 2


def _preview_case(monkeypatch, tmp_path, failure, interrupt=None):
    """从真实提示词和模拟提纲到两周课表。检查快照、重试、跨阶段限额和出处隔离。"""
    task = _task()
    rollback = failure in {"reconcile", "rollback_gap"}
    task["availability"]["max_days"] = 3 if rollback else 2
    snapshot = dict(fingerprint="original", task=task, data=dict(weeks=[], athlete={}, activities=[]))
    if interrupt:
        from copy import deepcopy
        from racecoach.storage import plan_runs
        # 比赛写入触发目标版本递增，读取数据库中的实际版本。
        from racecoach.storage.database import connect
        with connect(tmp_path) as db:
            version = db.execute("SELECT version FROM race_goal WHERE id='g'").fetchone()[0]
        snapshot.update(links=[dict(id="g", version=version, focus=True, group="G1")], epoch=0)
        monkeypatch.setattr(plan_runs, "read_plan_inputs", Mock(return_value=snapshot))
        snapshot = deepcopy(snapshot)
    monkeypatch.setattr(plan_preview, "read_plan_inputs", Mock(return_value=snapshot))
    hit = dict(id="ref", document_version=2, content_hash="mock", title="书籍", locator="第1页", scope="event", applicable_events=[800], excerpt="专项耐力课例300米×6")
    if failure == "new_daily":
        hit["excerpt"] += "一般耐力持续跑"
    if rollback:
        hit["excerpt"] += "，另安排轻松跑恢复"
    monkeypatch.setattr(training_plan.PlanPrompts, "search", Mock(return_value={"data": {"hits": [hit]}}))
    for module in (training_plan, plan_preview):
        monkeypatch.setattr(module, "_sources", Mock(return_value=[hit]))
    phases = [_phase("P1", "2030-01-01", "2030-01-02"), _phase("P2", "2030-01-03", "2030-01-10")]
    queries = phases[0]["requests"]
    batches = []
    repaired = []
    if failure == "midnight":
        clock = Mock(side_effect=[datetime(2029, 12, day, tzinfo=ZoneInfo("Asia/Shanghai")) for day in (30, 31)])
        monkeypatch.setattr("racecoach.application.daily_schedule.now_utc", clock)
    if failure == "timeout":
        timer = Mock(return_value=1)
        monkeypatch.setattr(plan_preview, "time", Mock(monotonic=timer))

    def reply(prompt, data, remaining):
        """保留真实组装和校验，仅替代网络返回值。"""
        if data["stage"] == "cycle_check":
            assert [r["week"] for r in data["cycle"]] == [1, 2] and not batches
            return dict(issues=[dict(week=2, reason="核对衔接")])
        if "week_correction" in data:
            # 模拟依据不足，保持原稿交给已有集中复核，不占下一周首次排课。
            assert data["week_correction"]["status"] == "below"
            return dict(status="unresolved")
        if interrupt == data["stage"] and batches and not repaired:
            if interrupt == "review_sessions":
                # 专业复核尚未返回时，刷新页面已经可以读取完整草稿。
                from racecoach.storage.plan_runs import saved_plan
                from racecoach.api.race_goals import _schedule_view
                early = _schedule_view(saved_plan(tmp_path, None))
                assert early["status"] == "needs_review" and len(early["sessions"]) == 11
            repaired.append("timeout")
            raise plan_preview.ChatModelError("模型请求超时。")
        if failure == "mixed_dates" and "gaps" in data:
            assert data["gaps"] == ["仅估算"]
            repaired.append("notes")
            return dict(blocking=False)
        if failure == "mixed_dates" and "options" in data:
            assert data["options"][0] == [["2030-01-01", "2030-01-02"]]
            repaired.append("dates")
            return dict(option=1)
        if "repair" in data:
            if failure == "warmup_retry":
                assert data["repair"]["F1"]["path"] == ["sessions", 0, "warmup"]
                repaired.append("warmup")
                return {"corrections": {"F1": {"mode": "none"} if len(repaired) == 1 else "慢跑"}}
            # 整条预览链中故意漏写三个不同层级的字段，只用局部答案继续。
            assert "只修正指定字段" in prompt
            if failure == "repeat_field":
                assert not repaired
                repaired.append("repeated")
                return {"corrections": {"F1": ""}}
            if failure == "repair_risk":
                return {"needs_safety_review": True}
            assert failure == "field_repair"
            assert "previous_failed_reply" not in data and len(data["affected_rows"]) == 1
            key, = data["repair"]
            path = data["repair"][key]["path"]
            expected, value = {
                "weekly_overview": (["weeks", 0, "objective"], "维持"),
                "weekly_load": (["weeks", 0, "targets", 0, "effort"], "moderate"),
                "schedule": (["sessions", 1, "blocks", 0, "target", "basis"], "自评用力"),
            }[data["stage"]]
            assert path == expected
            repaired.append(data["stage"])
            return {"corrections": {key: value}}
        if data["stage"] == "select":
            return dict(ids=[], requests=queries)
        if data["stage"] == "assess":
            return dict(readiness=[dict(event_m=None, area="基础", finding="无法判断", reason="缺记录",
                                        action="保留余地", activity_ids=[], evidence_ids=[])], requests=queries)
        if data["stage"] == "outline":
            return dict(status="draft", phases=phases, gaps=[])
        if data["stage"] in ("review_overview", "review_sessions"):
            return dict(status="pass", checked_ids=data["checks"]["required_ids"], issues=[])
        if data["stage"] == "amend":
            # 原测试的两周均只排了一次六趟，模型漏报时也要先集中核对周目标。
            assert failure == "new_daily"
            assert any("低于下限" in issue["reason"] for issue in data["issues"])
            return dict(status="revised", changes=[dict(target_id=data["issues"][0]["target_ids"][0],
                        issue_ids=[i["id"] for i in data["issues"]], evidence_ids=["ref"], reason="本周仅一次课例",
                        fields=dict(total_goal_m=dict(minimum=1600, maximum=2000),
                                    basis="根据同阶段训练范围保留一次六趟课例，原预估重复计入两次。"))])
        if data["stage"] == "daily_plan":
            # 新入口整周只排一次，跨阶段周也不能重复完成整周目标。
            assert failure == "new_daily"
            batches.append(data["batch"]["week"])
            assert data["week_goal"]["work_only"]
            if batches[-1] == 2:
                assert data["week_goal"]["cycle_note"] == "核对衔接"
                assert data["recent_training"]["previous_week"]["total"]["range_m"] == [1800, 1800]
            days = list(data["batch"]["slots"])
            row = _training(days[0], purpose="一般耐力", high_intensity=False, warmup_run_m=0, cooldown_run_m=0)
            row["blocks"][0].update(goal_id="T1", source_id="D1", between_reps=dict(mode="walk", duration_s=60))
            return _draft([row, *[dict(date=d, kind="rest", reason="休息") for d in days[1:]]])
        if data["stage"] == "weekly_plan":
            # 独立周预览不应调用旧目的分配，也不能提前要求指定训练日期。
            assert failure in {"weekly_only", "new_daily"}
            return dict(status="draft", weeks=[
                dict(week=w["week"], phase_ids=[s["id"] for s in w["stages"]],
                     training_days=1, hard_days=0, objective="维持", total_m=[3600, 5000],
                     basis="根据阶段维持", evidence_ids=["V1"], purposes=[
                         dict(id="T1", events_m=[800], role="main", kind="run", purpose="一般耐力",
                              days=1, intensity="轻松", recovery="次日休息", terms=["耐力"], evidence_ids=["V1"])])
                for w in data["windows"]])
        if data["stage"] == "weekly_overview":
            assert "dose_options" not in data and "overall_goals" not in data
            assert "独立制定整周负荷目标" in prompt and "dose_options" not in prompt
            if failure == "weekly_gap":
                return dict(status="insufficient", weeks=[], gaps=["缺少周负荷依据"])
            response = dict(status="draft", gaps=[], weeks=[
                dict(week=w["week"], training_days=w["max_days"], running_days=w["max_days"],
                     hard_days=0, strength_days=0, total_goal_m={"minimum":3600,"maximum":5000},
                     history_start=None, synthesis="根据阶段优先维持", objective="维持", progression="稳定", recovery="错开",
                     uncertainty="无历史", evidence_ids=["V1"]) for w in data["windows"]])
            if rollback and data["windows"][0]["week"] == 1:
                response["weeks"][0]["hard_days"] = 3
            if failure == "repair_changed":
                monkeypatch.setattr(plan_preview, "read_plan_inputs", Mock(return_value={"fingerprint": "changed"}))
            if failure in {"field_repair", "repeat_field", "repair_changed", "repair_risk"} and not repaired:
                del response["weeks"][0]["objective"]
            return response
        if data["stage"] == "reconcile":
            # 前段已有一次重点课，后段仅支持一次重点课。复核请求必须保留前段、原文和下一周。
            assert data["prior"][0]["dates"] == ["2030-01-01"]
            assert data["goal"]["hard_days"] == 3 and data["options"][0]["hard_days"] == 2
            assert data["constraints"]["W1.1"] == hit["excerpt"] and data["neighbors"][0]["week"] == 2
            repaired.append("reconcile")
            return dict(option=1, synthesis="保留既定跑量", progression="维持", recovery="错开", evidence_ids=["V1"])
        if data["stage"] == "weekly_load":
            assert failure != "weekly_only" and data["overall_goals"]
            assert "recent_training" in data and "hard_dates" in data["windows"][0]
            if failure == "allocation_gap":
                return dict(status="insufficient", weeks=[], gaps=["缺少专项训练依据"])
            assert len(data["source_topics"]) == 4
            assert "running_reference" in data and "minimum?" in data["output_fields"]["targets[]"]
            assert "高驰" in prompt and "缺少补录" in prompt
            assert "total_goal_m" not in data["output_fields"]
            assert data["sources"][0]["id"] == "W1"
            assert "分配各训练目的的负荷" in prompt and "batch.slots" not in prompt
            weeks = []
            for w in data["windows"]:
                dates = list(w["slots"])[:w["remaining_days"]]
                target = dict(event_m=800, kind="run", purpose="专项耐力", dates=dates,
                              unit="sessions", minimum=len(dates), maximum=len(dates),
                              evidence=dict(kind="principle", summary="维持", application="转段"),
                              effort="moderate", quote="W1.1", intensity_basis="同距离实测", recovery="充分恢复", reason="测试",
                              evidence_ids=["W1"], terms=["专项耐力"])
                if rollback and w["week"] == 1:
                    target.update(dates=dates[:1], minimum=1, maximum=1, effort="hard")
                if failure == "rollback_gap" and w["week"] == 2:
                    return dict(status="insufficient", weeks=[], gaps=["下一周缺少依据"])
                targets = [target]
                if rollback and w["start"] == "2030-01-03":
                    targets.append(dict(target, purpose="轻松跑", effort="easy", dates=dates[1:]))
                weeks.append(dict(week=w["week"], start=w["start"], end=w["end"],
                                  progression="维持", targets=targets,
                                  distance_plan=dict(warmup_m=0, cooldown_m=0, recovery_m=0,
                                                     other_work_m=sum(len(t["dates"]) for t in targets) * (1500 if rollback and w["week"] == 1 else 1800),
                                                     basis="每课例1800米")))
            if failure == "field_repair" and "weekly_load" not in repaired:
                del weeks[0]["targets"][0]["effort"]
            if failure == "mixed_dates" and not repaired:
                weeks[0]["targets"][0]["dates"][1] = "2030-01-08"
                return dict(status="draft", weeks=weeks, gaps=["仅估算"])
            return dict(status="draft", weeks=weeks, gaps=[])
        if data["stage"] == "review":
            assert data["independent_ids"] and "独立复核" in prompt
            if failure == "review_fail":
                return dict(status="revise", issues=["W1 无法支持该量"], checks_done=[])
            return dict(status="pass", issues=[], checks_done=[
                dict(target=c["target"], source_check="原文支持", block_checks=["逐块通过"] if "session" in c["data"] else [], reason="测试依据", evidence_ids=["ref"]) for c in data["checks"]])
        assert data["weekly_target"]["targets"][0]["terms"] == ["专项耐力"]
        assert data["stage"] == "schedule" and "batch.slots" in prompt
        assert data["sources"][0]["id"] == "D1" and "activities" not in data
        batches.append(data)
        if data["batch"]["week"] == 2:
            if failure == "insufficient":
                return dict(status="insufficient", gaps=["缺少课例"], sessions=[])
            if failure == "timeout":
                timer.return_value = 1 + plan_preview.TIMEOUT_SECONDS
            if failure == "revoked":
                monkeypatch.setattr(plan_preview, "_sources", Mock(side_effect=ValueError("资料已变更")))
            if failure == "invalid":
                return _draft([])
            if failure == "changed":
                monkeypatch.setattr(plan_preview, "read_plan_inputs", Mock(return_value={"fingerprint": "new"}))
        goal = data["weekly_target"]["targets"][0]
        rows = []
        for day in data["batch"]["slots"]:
            row = _training(day, purpose=goal["purpose"], high_intensity=False,
                            warmup_run_m=100, cooldown_run_m=100, warmup_s=180, cooldown_s=120)
            row["blocks"][0].update(goal_id=goal["goal_id"], source_id=goal["source_ids"][0])
            row["blocks"][0]["between_reps"]["distance_m"] = 50
            rows.append(row)
        if failure == "field_repair" and "schedule" not in repaired:
            del rows[1]["blocks"][0]["target"]["basis"]
        if failure == "warmup_retry" and not repaired:
            del rows[0]["warmup"]
        return _draft(rows)

    model = Mock(name="local", complete=reply)
    errors = {"changed": "变化", "invalid": "缺课", "midnight": "跨日", "timeout": "预算", "revoked": "资料已变更"}
    errors.update(repeat_field="objective", repair_changed="变化", repair_risk="安全")
    if failure in errors:
        with pytest.raises(plan_preview.ChatModelError if failure == "timeout" else ValueError, match=errors[failure]):
            plan_preview.preview(tmp_path, model, daily=True, allocation=True)
        if failure in {"repeat_field", "repair_changed", "repair_risk"}:
            assert not batches
            if failure == "repeat_field":
                assert repaired == ["repeated"]
        else:
            assert len(batches) == (3 if failure == "invalid" else 2)
        return
    if failure == "new_daily":
        if interrupt:
            model.name = "offline"
            if interrupt == "daily_plan":
                with pytest.raises(plan_preview.ChatModelError):
                    plan_preview.preview(tmp_path, model, daily=True)
            else:
                from racecoach.storage.plan_runs import saved_plan
                from racecoach.api.race_goals import _schedule_view
                stopped = plan_preview.preview(tmp_path, model, daily=True)
                assert stopped["review"]["interrupted"] and "revision_id" not in stopped
                view = _schedule_view(saved_plan(tmp_path, None))
                assert view["status"] == "needs_review" and view["resumable"]
                assert len(view["sessions"]) == 11 and "task" not in view
            assert batches == ([1] if interrupt == "daily_plan" else [1, 2])
        result = plan_preview.preview(tmp_path, model, daily=True)
        if interrupt:
            assert result["reused"] >= 5 and result["revision_id"]
        draft = result["schedule"]
        assert batches == [1, 2] and "load_allocation" not in result
        assert draft["status"] == "draft" and draft["review_status"] == "pass"
        assert result["review"]["modifications"] == 1
        assert [r["total_status"] for r in draft["checks"]] == ["within", "within"]
        assert [s["id"] for s in draft["sources"]] == ["B1-D1", "B2-D1"]
        assert len(draft["sessions"]) == 11 and draft["sessions"][2]["phase_id"] == "P2"
        assert [r["kind"] for r in draft["sessions"][-2:]] == ["race", "reserved"]
        assert len(draft["weeks"]) == 2
        return
    allocation = rollback or failure in {"allocation_only", "allocation_gap"}
    preview = plan_preview.preview(tmp_path, model, daily=failure != "weekly_only" and not allocation,
                                   weekly=failure == "weekly_only", allocation=failure != "weekly_only")
    if failure == "field_repair":
        assert repaired == ["weekly_overview", "weekly_load", "schedule"]
        assert preview["schedule"]["sessions"][1]["blocks"][0]["target"]["basis"] == "自评用力"
    if failure == "review_fail":
        assert preview["review"]["status"] == "revise"
        assert not preview["schedule"]["sessions"] and not preview["weekly_load"]["weeks"]
        return
    weekly = preview["weekly_load"]
    if rollback:
        assert repaired == ["reconcile"], preview["load_allocation"]["gaps"]
        assert weekly["weeks"], weekly["gaps"]
        first, second = weekly["weeks"]
        assert second["hard_days"] == 0 and "adjustment" not in second
        if failure == "rollback_gap":
            assert first["hard_days"] == 3 and "adjustment" not in first
            assert preview["load_allocation"]["weeks"] == []
        else:
            assert first["hard_days"] == 2 and first["adjustment"]["previous_hard_days"] == 3
            assert preview["load_allocation"]["weeks"][0]["effort_dates"]["hard"] == ["2030-01-01", "2030-01-03"]
        return
    if failure == "weekly_gap":
        assert not batches and not weekly["weeks"] and preview["schedule"]["status"] == "insufficient"
        return
    assert len(weekly["weeks"]) == 2
    assert len(weekly["weeks"][0]["stages"]) == 2
    assert "segments" not in weekly["weeks"][0]
    if failure == "weekly_only":
        assert "amount" not in weekly["weeks"][0]["purposes"][0]
        assert not batches and "schedule" not in preview and "load_allocation" not in preview
        return
    weekly = preview["load_allocation"]
    if failure == "mixed_dates":
        assert repaired == ["notes", "dates"]
        assert weekly["weeks"][0]["segments"][0]["uncertainty_notes"] == ["仅估算"]
    if failure == "warmup_retry":
        assert repaired == ["warmup", "warmup"]
    if failure == "allocation_gap":
        assert not weekly["weeks"] and weekly["status"] == "insufficient" and "schedule" not in preview
        return
    assert len(weekly["weeks"][0]["segments"]) == 2
    assert weekly["weeks"][0]["training_days"] == ["2030-01-01", "2030-01-02"]
    assert weekly["weeks"][0]["segments"][0]["targets"][0]["evidence_ids"] == ["P1-W1"]
    if allocation:
        assert not batches and "schedule" not in preview
        first = weekly["weeks"][0]
        assert first["by_purpose"][0]["minimum"] == 2 and first["known_work_m"] is None
        assert first["effort_dates"]["moderate"] == first["training_days"]
        return
    result = preview["schedule"]
    assert [b["batch"]["week"] for b in batches] == [1, 2]
    assert len(batches[-1]["neighbors"]["previous"]) == 7
    if failure == "insufficient":
        assert not result["sessions"] and "缺少课例" in result["gaps"][0]
        return
    # 一周内两个阶段的训练只合并一次，比赛和待晋级占位不加入正式工作量。
    assert all(c["total_status"] == "within" for c in result["checks"])
    assert result["sessions"][0]["blocks"][0]["source_id"] == "B1-D1"
    assert [w["session_count"] for w in result["weeks"]] == [2, 2]
    assert [w["work_distance_m"]["value"] for w in result["weeks"]] == [3600, 3600]
    rows = result["sessions"]
    assert len(rows) == 11 and len(set(s["id"] for s in rows)) == 11
    assert [r["kind"] for r in rows] == ["training"] * 2 + ["rest"] * 5 + ["training"] * 2 + ["race", "reserved"]
    assert [s["id"] for s in result["sources"]] == ["B1-D1", "B3-D1"]


def _allocated():
    """构造有米数约束的一课。工作一千八百米，热身、放松和慢跑恢复共四百米。"""
    from racecoach.domain.schedule_targets import week_budget

    data = _payload()
    goal = dict(goal_id="T1", dates=["2030-01-01"], purpose="专项耐力", kind="run", event_m=800,
                unit="m", minimum=1800, maximum=1800, effort="hard", source_ids=["D1"],
                evidence=dict(kind="principle", summary="间歇", application="维持"),
                evidence_ids=["P1-W1"], quote="专项耐力训练")
    segment = dict(week=1, start="2030-01-01", end="2030-01-01", targets=[goal])
    week = dict(week=1, total_goal_m=dict(minimum=2200, maximum=2300), segments=[segment])
    data["sources"] = [dict(id="D1", excerpt="专项耐力300米×6或6次60秒")]
    data["weekly_target"] = dict(segment, whole_week_m=week["total_goal_m"], budget=week_budget(week, segment, []))
    row = _training(purpose="专项耐力", high_intensity=True, warmup_run_m=100, cooldown_run_m=100,
                    warmup_s=600, cooldown_s=450)
    row["blocks"][0].update(goal_id="T1", source_id="D1")
    row["blocks"][0]["between_reps"]["distance_m"] = 50
    return row, data


@pytest.mark.parametrize("problem", ["purpose", "dose", "source", "intensity", "missing", "total", "limit", "time"])
def test_schedule_rejects_wrong_goal(problem):
    """即使日期完全正确，也不能改目的、漏练、超量、挪用出处或忽略恢复用时。"""
    from racecoach.application.daily_schedule import _validate

    row, data = _allocated()
    block = row["blocks"][0]
    goal = data["weekly_target"]["targets"][0]
    if problem == "purpose":
        block["purpose"] = "一般耐力"
    elif problem == "dose":
        block["distance_m"] = 290
        row["warmup_run_m"] += 60
    elif problem == "source":
        block["source_id"] = "D2"
    elif problem == "intensity":
        row["high_intensity"] = False
    elif problem == "missing":
        data["weekly_target"]["targets"].append(dict(goal, goal_id="T2", kind="strength"))
    elif problem == "total":
        row["warmup_run_m"] = 300
    elif problem == "limit":
        goal["quote"] = "总工作距离小于1800米"
        goal["evidence"].update(kind="limit", max_work_m=1800, inclusive=False)
    else:
        row["warmup_s"] = 900
    with pytest.raises(InvalidOutline):
        _validate(_draft([row]), data)


def test_mixed_goals_and_partial_volume():
    """混合课分开复算力量与跑步，同日只占一天。计时跑有配速时才估算米数。"""
    from racecoach.application.daily_schedule import _validate

    row, data = _allocated()
    target = data["weekly_target"]
    goal = target["targets"][0]
    target["targets"].append(dict(goal, goal_id="T2", purpose="力量", kind="strength",
                                  unit="sets", minimum=2, maximum=3, effort="moderate"))
    row["blocks"].append(dict(type="strength", evidence=goal["evidence"], goal_id="T2", source_id="D1", exercise="bench_press",
                              sets=2, rest_s=30, amount=5, unit="reps", intensity="适中"))
    row["duration_s"] = 2000
    checks = _validate(_draft([row]), data)["checks"]
    assert [c["actual"] for c in checks["purposes"]] == [[1800, 1800], [2, 2]]
    assert checks["total_status"] == "within"
    run = row["blocks"][0]
    run.pop("distance_m")
    run.update(duration_s=60, target=dict(unit="s_per_km", min=180, max=220, basis="同强度配速"))
    with pytest.raises(InvalidOutline, match="无法核实"):
        _validate(_draft([row]), data)
    run["target"] = dict(unit="rpe", min=6, max=7, basis="自评")
    with pytest.raises(InvalidOutline, match="无法核实"):
        _validate(_draft([row]), data)


def test_multi_event_sources():
    """同课两个项目可各用自己的出处，不能交换编号或伪造所属项目。"""
    from racecoach.application.daily_schedule import _validate

    row, data = _allocated()
    data["phase"]["events_m"].append(1500)
    data["citations_by_event"]["1500"] = ["D2"]
    data["sources"].append(dict(id="D2", excerpt="兼项力量训练"))
    target = data["weekly_target"]["targets"][0]
    data["weekly_target"]["targets"].append(dict(target, goal_id="T2", event_m=1500, kind="strength",
        purpose="力量", unit="sets", minimum=1, maximum=1, source_ids=["D2"]))
    row["evidence_ids"].append("D2")
    block = dict(type="strength", goal_id="T2", source_id="D2", exercise="bench_press", sets=1,
                 unit="reps", amount=5, intensity="适中", evidence=target["evidence"])
    row["blocks"].append(block)
    result = _validate(_draft([row]), data)
    assert [b["event_m"] for b in result["sessions"][0]["blocks"]] == [800, 1500]
    assert result["checks"]["purposes"][0]["balance"][0]["remaining"] == [0, 0]
    for change in (dict(event_m=800), dict(source_id="D1")):
        row["blocks"][-1] = dict(block, **change)
        with pytest.raises(InvalidOutline):
            _validate(_draft([row]), data)


def test_speed_percentage_only():
    """即使有实测也不换算速度课秒数，拒绝以配速或秒数替代自评强度。"""
    from racecoach.application.daily_schedule import _validate

    row, data = _allocated()
    data["weekly_target"]["targets"][0]["purpose"] = row["purpose"] = "专项速度"
    block = row["blocks"][0]
    for unit in ("s_per_rep", "s_per_km", "rpe"):
        block["target"] = dict(unit=unit, min=7, max=8, basis="测试")
        with pytest.raises(InvalidOutline):
            _validate(_draft([row]), data)
    block["target"] = dict(unit="percent", min=85, max=95, basis="自评")
    result = _validate(_draft([row]), data)["sessions"][0]["blocks"][0]
    assert result["target"]["unit"] == "percent" and "speed_calculation" not in result


def test_reserved_distance_between_phases():
    """同一周前段必须为后段预留工作距离，后一段按已排总量复算。"""
    from racecoach.application.daily_schedule import _validate
    from racecoach.domain.schedule_targets import week_budget

    row, data = _allocated()
    first = data["weekly_target"]
    last = dict(first, start="2030-01-02", end="2030-01-02")
    week = dict(week=1, segments=[first, last], total_goal_m=dict(minimum=4100, maximum=4400))
    first.update(budget=week_budget(week, first, []), whole_week_m=week["total_goal_m"])
    assert first["budget"]["available_max_m"] == 2600
    assert _validate(_draft([row]), data)["checks"]["total_status"] == "pending"
    remaining = week_budget(week, last, [dict(row, week=1)])
    assert remaining["available_max_m"] == 2200 and remaining["remaining_min_m"] == 1900
    row["cooldown_run_m"] += 500
    with pytest.raises(InvalidOutline, match="挤占"):
        _validate(_draft([row]), data)


def test_no_shared_evidence_fallback():
    """仅有恢复资料不能掩盖缺少专项课例，短词补查仍限定原项目。"""
    from racecoach.application.daily_schedule import _references

    _, data = _allocated()
    target = data["weekly_target"]
    target["targets"][0]["terms"] = ["专项耐力"]
    prompts = Mock()
    def search(terms, events, **kwargs):
        """只允许补充查询命中恢复资料，核心词查多少次都没有专项课例。"""
        assert events == [800]
        return {"data": {"hits": [dict(id="rest", scope="general")] if "恢复" in terms else []}}

    prompts.search.side_effect = search
    _references(prompts, _phase("P1", "2030-01-01", "2030-01-01"), target)
    assert not target["targets"][0]["source_ids"]
    assert prompts.search.call_args_list[1].args[1] == [800]


def test_context_preserves_required_sources():
    """容量有限时只能减去补充原文，关键目标缺出处时不继续调用。"""
    from racecoach.application.chat_context import ContextLimit
    from racecoach.application.daily_schedule import _request

    goals = [dict(source_ids=["D1", "D3"]), dict(source_ids=["D2"])]
    data = dict(weekly_target=dict(targets=goals))
    prompts = Mock()
    prompts.prepare.side_effect = [ContextLimit("context_limit"), "ok"]
    result, hits = _request(prompts, {}, data, [1, 2, 3], [])
    assert result == "ok" and hits == [1, 2] and goals[0]["source_ids"] == ["D1"]
    prompts.prepare.side_effect = ContextLimit("context_limit")
    with pytest.raises(ContextLimit):
        _request(prompts, {}, data, hits, [])


def _timed_run():
    """构造30分钟心率跑，两个可比记录分别对应每公里300秒、360秒。"""
    row, data = _allocated()
    goal = data["weekly_target"]["targets"][0]
    goal.update(purpose="一般耐力", effort="easy", minimum=5000, maximum=6000)
    data["weekly_target"]["whole_week_m"] = dict(minimum=5200, maximum=6200)
    data["recent_training"] = dict(key=[
        dict(id="A1", kind="run", duration_ms=3600000, distance_m=12000, avg_hr=145),
        dict(id="A2", kind="run", duration_ms=3600000, distance_m=10000, avg_hr=150)])
    row.update(duration_s=2850, high_intensity=False, purpose=goal["purpose"])
    row["blocks"] = [dict(type="running", goal_id="T1", source_id="D1", evidence=goal["evidence"],
                          sets=1, reps_per_set=1, duration_s=1800,
                          target=dict(unit="bpm", min=140, max=155, basis="有氧心率"))]
    return row, data


def test_timed_estimate_repair():
    """只补历史编号与可比性说明，保留原来的心率、时长，并在下阶段复用同一范围。"""
    from racecoach.application.daily_schedule import _validate
    from racecoach.application.plan_repair import FieldRepair
    from racecoach.domain.schedule_targets import week_budget

    row, data = _timed_run()
    draft = _draft([row])
    with pytest.raises(InvalidOutline) as error:
        _validate(draft, data)
    assert list(error.value.fields) == [("sessions", 0, "blocks", 0, "distance_basis")]
    repaired = FieldRepair(draft, error.value).apply(dict(corrections={
        "F1": dict(activity_ids=["A1", "A2"], reason="相近的平路心率跑")}))
    result = _validate(repaired, data)
    block = result["sessions"][0]["blocks"][0]
    assert block["duration_s"] == 1800 and block["target"]["unit"] == "bpm"
    day = result["checks"]["daily_volume"][row["date"]]
    assert day["work"]["range_m"] == pytest.approx([5000, 6000])
    assert day["total"]["range_m"] == pytest.approx([5200, 6200])
    previous = [dict(result["sessions"][0], week=1)]
    budget = week_budget(dict(week=1, segments=[]), data["weekly_target"], previous)
    assert budget["previous_total"] == day["total"]
    assert "distance_basis" not in row["blocks"][0]


def test_time_only_and_two_sessions():
    """无公里目标时允许纯计时，未知跑量不当成零；同日两练按日合计。"""
    from racecoach.application.daily_schedule import _validate

    row, data = _timed_run()
    data["weekly_target"]["whole_week_m"] = None
    data["weekly_target"]["targets"][0].update(unit="min", minimum=60, maximum=60)
    data["task"]["availability"]["allow_double"] = True
    checks = _validate(_draft([row, dict(row, start="16:00")]), data)["checks"]
    day = checks["daily_volume"][row["date"]]
    assert checks["purposes"][0]["actual"] == [60, 60]
    assert day["total"]["range_m"] is None and day["total"]["known_range"] == [400, 400]


@pytest.mark.parametrize("bad", [dict(id="A3"), dict(kind="strength"), dict(duration_ms=0),
                                  dict(work_count=16), dict(recovery_count=2), dict(avg_hr=170)])
def test_bad_distance_reference(bad):
    """历史记录必须属于本次上下文，拒绝不匹配的运动类型、强度与间歇整课均速。"""
    from racecoach.application.daily_schedule import _validate

    row, data = _timed_run()
    data["recent_training"]["key"][0].update(bad)
    row["blocks"][0]["distance_basis"] = dict(activity_ids=["A1"], reason="测试")
    with pytest.raises(InvalidOutline) as error:
        _validate(_draft([row]), data)
    assert ("sessions", 0, "blocks", 0, "distance_basis") in error.value.fields


def test_daily_jog_and_warmup_fields():
    """一次列出遗漏的热身和恢复距离，避免在进入下个阶段后才发现前段欠缺。"""
    from racecoach.application.daily_schedule import _validate

    row, data = _allocated()
    data["weekly_target"]["budget"]["later_targets"] = [{"purpose": "恢复跑"}]
    row.pop("warmup_run_m")
    row["blocks"][0]["between_reps"].pop("distance_m")
    with pytest.raises(InvalidOutline) as error:
        _validate(_draft([row]), data)
    assert set(error.value.fields) == {("sessions", 0, "warmup_run_m"),
                                       ("sessions", 0, "blocks", 0, "between_reps", "distance_m")}


def test_daily_limits_do_not_cancel_out():
    """两天一多一少，合计正确也不能代替逐日检查。"""
    from copy import deepcopy
    from racecoach.application.daily_schedule import _validate

    row, data = _allocated()
    other = deepcopy(row)
    other["date"] = "2030-01-02"
    data["batch"]["slots"][other["date"]] = [["12:00", "18:00"]]
    data["batch"]["remaining_days"] = 2
    target = data["weekly_target"]
    target.update(whole_week_m=None, end=other["date"])
    target["targets"][0].update(dose_days=2, minimum=3600, maximum=3600, dates=[row["date"], other["date"]])
    row["blocks"][0]["distance_m"] = 250
    other["duration_s"] = 2100
    other["blocks"][0]["distance_m"] = 350
    with pytest.raises(InvalidOutline, match="单日工作量"):
        _validate(_draft([row, other]), data)


def _daily_case():
    """新周规划预估与课表实际安排故意不同，便于验证差异处理。"""
    data = _payload()
    data["stage"] = "daily_plan"
    data["sources"] = [dict(id="D1", excerpt="专项耐力", allowed_events_m=[800])]
    data["phase"]["stages"] = [dict(start="2030-01-01", end="2030-01-01", events_m=[800])]
    goal = dict(id="T1", kind="run", purpose="专项耐力", source_ids=["D1"], events_m=[800], days=1,
                amount=dict(unit="m", minimum=1500, maximum=1900))
    data["week_goal"] = dict(week=1, purposes=[goal], training_days=1, hard_days=1,
                             total_goal_m=dict(minimum=1500, maximum=1900))
    data["recent_training"] = {"key": []}
    row = _training(purpose="专项耐力", high_intensity=True, warmup_run_m=500, cooldown_run_m=500)
    row["blocks"][0].update(goal_id="T1", source_id="D1", between_reps=dict(mode="walk", duration_s=60))
    return _draft([row]), data


def test_new_daily_recompute_and_limit():
    """高于估计保留原量，明确的单课上限仍阻止超量。"""
    from racecoach.domain.daily_plan import validate_daily

    reply, data = _daily_case()
    checks = validate_daily(reply, data)["checks"]
    assert checks["total_status"] == "above" and checks["total"]["range_m"] == [2800, 2800]
    assert checks["purposes"][0]["status"] == "within"
    block = reply["sessions"][0]["blocks"][0]
    block["evidence"].update(kind="limit", max_work_m=1800, inclusive=False)
    with pytest.raises(InvalidOutline, match="上限"):
        validate_daily(reply, data)


def test_new_daily_timed_only_and_missing():
    """未知跑距不补零，遗漏目标单列，保留模型解释。"""
    from racecoach.domain.daily_plan import validate_daily

    reply, data = _daily_case()
    data["week_goal"]["purposes"].append(dict(data["week_goal"]["purposes"][0], id="T2"))
    block = reply["sessions"][0]["blocks"][0]
    del block["distance_m"]
    block.update(duration_s=60, target=dict(unit="rpe", min=7, max=8, basis="本人感受"))
    reply["gaps"] = ["没有可比配速"]
    check = validate_daily(reply, data)["checks"]
    assert check["total_status"] == "unknown" and "没有可比配速" in check["model_notes"]
    assert [p["status"] for p in check["purposes"]] == ["unknown", "missing"]


@pytest.mark.parametrize("valid", [True, False])
def test_new_daily_repair_once(valid):
    """纠错只恢复缺失字段，专业数值没有原文依据时拒绝采用。"""
    from racecoach.application.daily_plan import _generate
    from racecoach.application.skills import SkillCatalog, ROOT

    reply, data = _daily_case()
    del reply["sessions"][0]["blocks"][0]["between_sets"]
    answer = dict(status="corrected", corrections={"F1": dict(mode="walk", duration_s=120)})
    if valid:
        answer["basis"] = {key: dict(evidence_ids=["D1"], reason="课例恢复") for key in answer["corrections"]}
    invoke = Mock(side_effect=[reply, answer, dict(status="insufficient", gaps=["没有替代依据"])])
    prompts = training_plan.PlanPrompts(SkillCatalog(legacy=False), "daily", ROOT)
    if valid:
        assert _generate(prompts, ("", data), invoke)["status"] == "draft"
    else:
        with pytest.raises(InvalidOutline, match="修正依据"):
            _generate(prompts, ("", data), invoke)
    assert invoke.call_count == (2 if valid else 3)
    assert invoke.call_args_list[1].args[0][1]["stage"] == "fix_fields"


def test_daily_redundant_strength_fields():
    """数值一样的同义字段只算一次，冲突不能静默覆盖。"""
    from racecoach.domain.daily_fields import normalize_daily
    from racecoach.domain.daily_plan import validate_daily

    reply, data = _daily_case()
    goal = data["week_goal"]["purposes"][0]
    goal.update(kind="strength", purpose="力量", amount=dict(unit="min", minimum=10, maximum=20))
    row = reply["sessions"][0]
    row.pop("purpose")
    row.pop("evidence_ids")
    block = dict(goal_id="T1", exercise="squat", sets=3, reps_per_set=12, amount=12,
                 between_sets=60, rest_s=60, intensity="自重", source_id="D1",
                 evidence=dict(kind="principle", summary="力量", application="维持"))
    row["blocks"] = [block]
    normalized = normalize_daily(reply, data)
    assert "between_sets" in block and "between_sets" not in normalized["sessions"][0]["blocks"][0]
    result = validate_daily(normalized, data)
    assert result["checks"]["purposes"][0]["status"] == "unknown"
    assert result["sessions"][0]["blocks"][0]["amount"] == 12
    block["reps_per_set"] = 10
    with pytest.raises(InvalidOutline, match="不一致"):
        normalize_daily(reply, data)


def test_daily_timed_seconds_and_recovery():
    """完全计时的训练从分段复算，错位的唯一恢复只计两次，不能绕过时段限制。"""
    from racecoach.domain.daily_fields import normalize_daily
    from racecoach.domain.daily_plan import validate_daily

    reply, data = _daily_case()
    row = reply["sessions"][0]
    row.update(warmup_s=300, cooldown_s=300, duration_s=900)
    block = row["blocks"][0]
    del block["distance_m"], block["between_sets"]
    block.update(sets=3, reps_per_set=1, duration_s=120, between_reps=dict(type="walk", amount_s=60))
    normalized = normalize_daily(reply, data)
    assert validate_daily(normalized, data)["sessions"][0]["duration_s"] == 1080
    row["start"] = "17:44"
    with pytest.raises(InvalidOutline, match="可用时段"):
        validate_daily(normalize_daily(reply, data), data)


def test_daily_repair_only_one_exercise():
    """局部修正不发送同一堂课内其他无关练习。"""
    from racecoach.application.daily_plan import _repair_context
    from racecoach.application.plan_repair import FieldRepair

    reply, data = _daily_case()
    row = reply["sessions"][0]
    row["blocks"].append({"purpose": "不应发送的其他动作"})
    error = InvalidOutline.at("修正恢复", "sessions", 0, "blocks", 0, "between_sets")
    context = _repair_context(FieldRepair(reply, error), data)
    assert "不应发送" not in str(context)
    assert list(context["affected_rows"]["0"]["blocks"]) == ["0"]


def test_zero_repetitions_do_not_duplicate_recovery():
    """每组只有一趟，趟间执行零次。保留明确的组间恢复并报告多余字段。"""
    from racecoach.domain.daily_fields import normalize_daily
    from racecoach.domain.daily_plan import validate_daily

    reply, data = _daily_case()
    block = reply["sessions"][0]["blocks"][0]
    block.update(sets=3, reps_per_set=1)
    normalized = normalize_daily(reply, data)
    result = validate_daily(normalized, data)
    work = result["sessions"][0]["blocks"][0]
    assert "between_reps" not in work and work["between_sets"]["duration_s"] == 120
    assert "执行次数为零" in result["checks"]["model_notes"][0]
    assert "between_reps" in block


def test_conditioning_with_explicit_running_method():
    """仅明确要求跑步的旧体能目标可以按跑步复算，保留分类差异。"""
    from racecoach.domain.daily_plan import validate_daily

    reply, data = _daily_case()
    goal = data["week_goal"]["purposes"][0]
    goal.update(kind="conditioning", intensity="轻松持续跑")
    result = validate_daily(reply, data)
    assert any("周类别为体能" in f for f in result["checks"]["flags"])
    assert goal["kind"] == "conditioning"
    goal["intensity"] = "跳跃训练"
    with pytest.raises(InvalidOutline, match="类别"):
        validate_daily(reply, data)


def test_repeated_example_and_safety_marker():
    """只清除明确的无风险占位和完全一致的课例副本。"""
    from racecoach.domain.daily_fields import normalize_daily

    reply, data = _daily_case()
    block = reply["sessions"][0]["blocks"][0]
    block["evidence"]["example"] = dict(block["example"])
    reply["needs_safety_review"] = False
    cleaned = normalize_daily(reply, data)
    assert "needs_safety_review" not in cleaned
    assert "example" not in cleaned["sessions"][0]["blocks"][0]["evidence"]
    reply["needs_safety_review"] = True
    assert normalize_daily(reply, data)["needs_safety_review"]
    block["evidence"]["example"]["sets"] = 9
    with pytest.raises(InvalidOutline, match="课例结构"):
        normalize_daily(reply, data)


def test_daily_extra_recovery_source(monkeypatch):
    """补查趟组恢复的原文时保留工作段原例，新增依据必须可追溯。"""
    from racecoach.application.daily_plan import _generate
    from racecoach.application.skills import SkillCatalog, ROOT

    reply, data = _daily_case()
    del reply["sessions"][0]["blocks"][0]["between_sets"]
    prompts = training_plan.PlanPrompts(SkillCatalog(legacy=False), "daily", ROOT)
    hit = dict(id="new", scope="event", applicable_events=[800], excerpt="组间走动恢复")
    prompts.search = Mock(return_value={"data":{"hits":[hit]}})
    monkeypatch.setattr(training_plan, "_sources", lambda path, purpose, events, hits: hits)
    gap = dict(status="knowledge_gap", fields=["F1"], terms=["专项耐力组间恢复"])
    answer = dict(status="corrected", corrections={"F1": dict(mode="walk",duration_s=120)},
                  basis={"F1":dict(evidence_ids=["D2"],reason="依据补查原文")})
    invoke = Mock(side_effect=[reply,gap,answer])
    hits, evidence = [{"id":"old"}], []
    row = _generate(prompts, ("",data), invoke, hits, evidence)["sessions"][0]
    assert row["blocks"][0]["source_id"] == "D1"
    assert row["evidence_ids"] == ["D1","D2"] and hits[-1] == hit
    assert prompts.search.call_args.args[1] == [800]


def test_collect_daily_citations():
    """两堂课的整课引用同时有错时，合并给出缺少的来源和所有错引。"""
    from racecoach.domain.daily_fields import check_links

    reply, data = _daily_case()
    row = reply["sessions"][0]
    row["evidence_ids"] = ["D8", "D9"]
    reply["sessions"].append(dict(row, date="2030-01-02"))
    with pytest.raises(InvalidOutline) as exc:
        check_links(reply, data)
    assert set(exc.value.fields) == {("sessions", i, "evidence_ids") for i in range(2)}
    assert all("D8、D9" in msg and "D1" in msg for msg in exc.value.fields.values())


@pytest.mark.parametrize("invalid", [True, False])
def test_replace_only_missing_day(invalid):
    '''缺日仅补该日，尝试改写已经完成的训练必须拒绝。'''
    from unittest.mock import Mock
    from racecoach.application.daily_plan import _generate

    reply, data = _daily_case()
    data["batch"]["slots"]["2030-01-02"] = [["12:00", "18:00"]]
    second = dict(date="2030-01-02", kind="rest", reason="恢复")
    invoke = Mock(side_effect=[reply, _draft([second, *reply["sessions"]] if invalid else [second])])
    if invalid:
        with pytest.raises(InvalidOutline, match="越过"):
            _generate(None, ("", data), invoke)
    else:
        result = _generate(None, ("", data), invoke)
        assert result["sessions"][1] == second and result["checks"]["training_days"] == 1
    batch = invoke.call_args.args[0][1]["batch"]
    assert list(batch["slots"]) == ["2030-01-02"] and batch["remaining_days"] == 0
    assert batch["retained"][0]["date"] == "2030-01-01"


@pytest.mark.parametrize("basis", [dict(activity_ids=["A9"], reason="参考"), "格式错误"])
def test_discard_unreliable_estimate_only(basis):
    '''无可比活动时保留计时处方，明确米数上限不能靠未知估距通过。'''
    from racecoach.domain.daily_plan import validate_daily

    reply, data = _daily_case()
    row = reply["sessions"][0]
    row["high_intensity"] = False
    block = row["blocks"][0]
    del block["distance_m"]
    block.update(duration_s=60, distance_basis=basis, target=dict(unit="rpe", min=3, max=4, basis="感受"))
    result = validate_daily(reply, data)
    assert result["checks"]["total_status"] == "unknown"
    assert "distance_basis" not in result["sessions"][0]["blocks"][0]
    assert result["sessions"][0]["blocks"][0]["duration_s"] == 60
    assert any("估距" in flag for flag in result["checks"]["flags"])
    block["evidence"].update(kind="limit", max_work_m=3000, inclusive=True)
    with pytest.raises(InvalidOutline, match="上限"):
        validate_daily(reply, data)


def test_dual_event_session():
    '''主课和辅助段服务不同项目，各自引用匹配原文；错误阶段不能通过。'''
    from racecoach.domain.daily_fields import normalize_daily
    from racecoach.domain.daily_plan import validate_daily

    reply, data = _daily_case()
    data["phase"]["events_m"].append(1500)
    data["phase"]["stages"][0]["events_m"].append(1500)
    data["sources"].append(dict(id="D2", excerpt="专项耐力", allowed_events_m=[1500]))
    goals = data["week_goal"]["purposes"]
    goals.append(dict(goals[0], id="T2", source_ids=["D2"], events_m=[1500]))
    row = reply["sessions"][0]
    row["duration_s"] = 3600
    row["blocks"].append(dict(row["blocks"][0], goal_id="T2", source_id="D2"))
    normalized = normalize_daily(reply, data)
    result = validate_daily(normalized, data)
    assert result["sessions"][0]["evidence_ids"] == ["D1", "D2"]
    assert [b["event_m"] for b in result["sessions"][0]["blocks"]] == [800, 1500]
    data["phase"]["stages"][0]["events_m"] = [800]
    with pytest.raises(InvalidOutline, match="阶段"):
        validate_daily(normalized, data)


def test_repair_then_move_session():
    '''补回合法恢复后发现时段超限，仍可重排这一天，但不得再次修字段。'''
    from racecoach.application.daily_plan import _generate
    from racecoach.application.skills import SkillCatalog, ROOT

    reply, data = _daily_case()
    moved = {"starts": {"0": "14:00"}}
    row = reply["sessions"][0]
    row["start"] = "17:55"
    del row["blocks"][0]["between_sets"]
    correction = dict(status="corrected", corrections={"F1": dict(mode="walk", duration_s=120)},
                      basis={"F1": dict(evidence_ids=["D1"], reason="按课例恢复")})
    invoke = Mock(side_effect=[reply, correction, moved])
    prompts = training_plan.PlanPrompts(SkillCatalog(legacy=False), "daily", ROOT)
    result = _generate(prompts, ("", data), invoke)
    assert result["sessions"][0]["start"] == "14:00"
    assert invoke.call_count == 3 and row["start"] == "17:55"
    assert set(invoke.call_args.args[0][1]) == {"stage", "batch", "courses", "error"}
    assert result["sessions"][0]["blocks"][0]["between_sets"]["duration_s"] == 120


def test_timed_running_recheck():
    """LT1 五趟各六分钟只估工作段，复核改时长后旧估算不得残留。"""
    from racecoach.application.plan_recheck import _raw_session
    from racecoach.domain.daily_plan import validate_daily
    from racecoach.domain.plan_pace import PlanPace

    work = dict(phase="work", purpose="LT1", distance_m=1000, duration_ms=300000)
    rest = dict(phase="recovery", distance_m=0, duration_ms=120000)
    records = [dict(id=str(i), kind="run", date=f"2029-12-2{i}",
                    confirmed=dict(segments=[work, rest, work])) for i in range(3)]
    pace = PlanPace("2030-01-01", dict(activities=records, athlete={}), [], [])
    draft, data = _daily_case()
    data["week_goal"]["purposes"][0]["purpose"] = "LT1"
    row = draft["sessions"][0]
    row.update(purpose="LT1", duration_s=3000)
    block = row["blocks"][0]
    for key in ("distance_m", "example", "between_sets"):
        del block[key]
    block["evidence"]["kind"] = "principle"
    block.update(sets=1, reps_per_set=5, duration_s=360, target=dict(unit="rpe", min=4, max=5, basis="感受"),
                 distance_basis=dict(activity_ids=["A1"], reason="旧版建议"))
    result = validate_daily(draft, data, pace=pace)
    session = result["sessions"][0]
    assert session["blocks"][0]["estimated_m"] == pytest.approx([6000, 6000])
    assert "distance_basis" not in session["blocks"][0]
    assert result["checks"]["total"]["range_m"] == pytest.approx([7000, 7000])
    raw = _raw_session(dict(session, id="S1", phase_id="P1", week=1), "B1-")
    revised = raw["blocks"][0]
    assert "pace_source" not in revised and "estimated_m" not in revised
    revised.update(duration_s=240, target=dict(unit="s_per_km", min=240, max=300, basis="实测"))
    updated = validate_daily(_draft([raw]), data, pace=pace)
    assert updated["checks"]["total"]["range_m"] == pytest.approx([5000, 6000])
    assert updated["sessions"][0]["blocks"][0]["pace_source"] == "目标配速"


def test_date_repair_above_previous_limit(monkeypatch):
    """复现首周补排一天超过原24,000字节的情况。超出公共容量则不发出第二次请求。"""
    from racecoach.application.chat_context import ContextLimit
    from racecoach.application.daily_plan import _generate

    reply, data = _daily_case()
    data["batch"]["slots"]["2030-01-02"] = [["12:00", "18:00"]]
    second = dict(date="2030-01-02", kind="rest", reason="恢复")
    invoke = Mock(side_effect=[reply, _draft([second])])
    monkeypatch.delenv("RACECOACH_CONTEXT_TOKENS", raising=False)
    result = _generate(None, ("x" * 24515, data), invoke)
    assert result["sessions"][1] == second
    invoke = Mock(return_value=reply)
    # 首次请求从测试桩直接返回，隔离验证合并后的重排请求在本机被拦截。
    with pytest.raises(ContextLimit):
        _generate(None, ("x" * 48000, data), invoke)
    assert invoke.call_count == 1


def test_repair_inputs_by_field():
    """恢复、强度、剂量使用不同依据，均不发送逐堂历史。"""
    from racecoach.application.daily_plan import _repair_context
    from racecoach.application.plan_repair import FieldRepair

    reply, data = _daily_case()
    data["recent_training"] = {"key": ["原始活动"], "load_reference": {"known": 4}}
    data["athlete"] = {"references": ["成绩"], "fitness": {"threshold": 250}, "personal": "无关信息"}
    for field, keys in (("between_sets", set()), ("target", {"references", "fitness"}),
                        ("distance_m", {"total_goal_m", "week_basis", "load_reference"})):
        error = InvalidOutline.at("修正字段", "sessions", 0, "blocks", 0, field)
        context = _repair_context(FieldRepair(reply, error), data)
        assert set(context["personal_basis"]) == keys
        assert "原始活动" not in str(context) and "无关信息" not in str(context)


def test_two_different_work_segments():
    """复现两段距离不同的组合课。段间慢跑只算一次，禁止在末段重复安排。"""
    from copy import deepcopy
    from racecoach.domain.daily_plan import validate_daily
    from racecoach.domain.planned_load import running_metrics

    reply, data = _daily_case()
    row = reply["sessions"][0]
    first = row["blocks"][0]
    for name in ("between_sets", "between_reps", "example"):
        first.pop(name)
    first["evidence"]["kind"] = "principle"
    first.update(sets=1, reps_per_set=1, distance_m=1200)
    second = deepcopy(first)
    second["distance_m"] = 300
    row["blocks"].append(second)
    first["after_block"] = dict(mode="jog", duration_s=300, distance_m=500)
    result = validate_daily(reply, data)
    assert result["checks"]["total"]["range_m"] == [3000, 3000]
    assert running_metrics(first, "专项耐力")["recovery_ms"]["value"] == 300000
    second["after_block"] = first["after_block"]
    checked = validate_daily(reply, data)
    assert checked["checks"]["total"]["range_m"] == [3000, 3000]
    assert not checked["sessions"][0]["blocks"][-1].get("after_block")


def test_time_repair_includes_only_required_facts():
    """预约时长须有热身、放松、目标强度与个人能力，不能漏掉分段或发送原始历史。"""
    from racecoach.application.daily_plan import _repair_context
    from racecoach.application.plan_repair import FieldRepair

    reply, data = _daily_case()
    row = reply["sessions"][0]
    row.update(warmup_s=600, cooldown_s=480)
    data["athlete"] = {"references": ["成绩"], "personal": "不公开"}
    data["recent_training"]["key"] = ["原始记录"]
    error = InvalidOutline.at("核对整课时长", "sessions", 0, "duration_s")
    context = _repair_context(FieldRepair(reply, error), data)
    facts = context["affected_rows"]["0"]
    assert facts["warmup_s"] == 600 and facts["cooldown_s"] == 480
    assert facts["parts"][0]["between_sets"]["duration_s"] == 120
    assert context["personal_basis"] == {"references": ["成绩"]}
    assert "原始记录" not in str(context) and "不公开" not in str(context)


def test_repair_recovery_sees_adjacent_only():
    """补段间恢复时保留相邻段的数量，隐藏其他段的文字和非相邻课程。"""
    from racecoach.application.daily_plan import _repair_context
    from racecoach.application.plan_repair import FieldRepair

    draft, data = _daily_case()
    draft["sessions"][0]["blocks"].extend([
        dict(type="running", distance_m=300, reason="不发送"),
        dict(type="running", distance_m=900)])
    error = InvalidOutline.at("恢复错位", "sessions", 0, "blocks", 0, "between_sets")
    inputs = _repair_context(FieldRepair(draft, error), data)
    assert inputs["affected_rows"]["0"]["adjacent_runs"] == {"1": {"distance_m": 300}}


def test_repair_estimate_evidence_fields():
    """纠正资料时明确整课距离上限字段，不把整课限制写成每趟限制。"""
    from racecoach.application.daily_plan import _repair_context
    from racecoach.application.plan_repair import FieldRepair

    draft, data = _daily_case()
    error = InvalidOutline.at("缺少上限", "sessions", 0, "blocks", 0, "evidence")
    inputs = _repair_context(FieldRepair(draft, error), data)
    hint = inputs["repair"]["F1"]["requirement"]
    assert "max_work_m" in hint and "inclusive" in hint and "整课" in hint


def _combined_example():
    """构造两种目的共用一个组合原例，第二段另外引用恢复依据。"""
    from copy import deepcopy

    reply, data = _daily_case()
    data["sources"].append(dict(id="D2", excerpt="跑休比", allowed_events_m=[800]))
    data["citations_by_event"]["800"].append("D2")
    goals = data["week_goal"]["purposes"]
    goals[0]["source_ids"].append("D2")
    goals.append(dict(goals[0], id="T2", purpose="LT1", source_ids=["D1"]))
    row = reply["sessions"][0]
    row.update(warmup_run_m=800, cooldown_run_m=1000, duration_s=3600)
    reps = row["blocks"][0]
    reps.pop("between_sets")
    reps.pop("example")
    reps.update(example_ref="E1", sets=1, reps_per_set=10, distance_m=400, support_ids=["D2"],
                between_reps=dict(mode="stand", work_rest_ratio=[1, 1]))
    first = deepcopy(reps)
    first.update(goal_id="T2", distance_m=3000, reps_per_set=1)
    first.pop("between_reps")
    first.pop("support_ids")
    row["blocks"].insert(0, first)
    row["examples"] = {"E1": [dict(sets=1, reps_per_set=1, distance_m=3000),
                              dict(sets=1, reps_per_set=10, distance_m=400)]}
    return reply, data


def test_shared_course_and_ratio():
    """复算两项正式跑量和整课跑量，并验证加周编号后仍能恢复原始依据。"""
    from racecoach.application.plan_recheck import _raw_session
    from racecoach.domain.daily_fields import normalize_daily, check_links, prefix_sources
    from racecoach.domain.daily_plan import validate_daily

    raw, data = _combined_example()
    reply = normalize_daily(raw, data)
    check_links(reply, data)
    result = validate_daily(reply, data)
    row = result["sessions"][0]
    assert row["evidence_ids"] == ["D1", "D2"]
    assert [b["purpose"] for b in row["blocks"]] == ["LT1", "专项耐力"]
    assert [b["comparison"]["original"]["distance_m"] for b in row["blocks"]] == [3000, 4000]
    assert result["checks"]["total"]["range_m"] == [8800, 8800]
    assert [g["actual"] for g in result["checks"]["purposes"]] == [[4000, 4000], [3000, 3000]]
    row.update(id="S1", phase_id="P1", week=1, evidence_ids=["B1-D1", "B1-D2"])
    for b in row["blocks"]:
        prefix_sources(b, "B1-")
    assert row["blocks"][1]["support_ids"] == ["B1-D2"]
    assert _raw_session(row, "B1-")["blocks"][1]["support_ids"] == ["D2"]


def test_shared_example_validation():
    """错引资料或不存在的课例须拦截，允许个人调整工作段数量并提示复核。"""
    from racecoach.domain.daily_fields import normalize_daily, check_links
    from racecoach.domain.daily_plan import validate_daily

    raw, data = _combined_example()
    reply = normalize_daily(raw, data)
    row = reply["sessions"][0]
    row["blocks"][0]["support_ids"] = ["D2"]
    with pytest.raises(InvalidOutline):
        check_links(reply, data)
    with pytest.raises(InvalidOutline):
        validate_daily(reply, data)
    row["blocks"][0].pop("support_ids")
    row["blocks"][0]["example_ref"] = "E2"
    with pytest.raises(InvalidOutline):
        validate_daily(reply, data)
    row["blocks"][0]["example_ref"] = "E1"
    row["examples"]["E1"].pop()
    assert any("整体复核" in s for s in validate_daily(reply, data)["checks"]["flags"])


def test_ratio_seconds_and_unknown_duration():
    """十趟只恢复九次。按时间练习能复算，未知跑时不伪造固定休息秒数。"""
    from racecoach.domain.planned_load import running_metrics

    raw, _ = _combined_example()
    b = raw["sessions"][0]["blocks"][1]
    assert running_metrics(b, "专项耐力")["recovery_ms"] == dict(known=0, total=9, value=None)
    b.pop("distance_m")
    b["duration_s"] = 80
    assert Running.model_validate(b).minimum_seconds() == 1520
    assert running_metrics(b, "专项耐力")["recovery_ms"]["value"] == 720000
    b["between_reps"]["work_rest_ratio"] = [2, 1]
    assert Running.model_validate(b).minimum_seconds() == 1160
    assert running_metrics(b, "专项耐力")["recovery_ms"]["value"] == 360000


@pytest.mark.parametrize("bad", [dict(work_rest_ratio=[1, 0]), dict(work_rest_ratio=[1]),
                                 dict(work_rest_ratio=[1, 1], duration_s=90), {}])
def test_invalid_rest_ratio(bad):
    """跑休比必须为两个正整数，且不能与固定时长同时给出。"""
    raw, _ = _combined_example()
    b = raw["sessions"][0]["blocks"][1]
    b["between_reps"] = dict(mode="stand", **bad)
    with pytest.raises(ValueError):
        Running.model_validate(b)


def test_twenty_distinct_blocks_share_one_example():
    """二十个不同工作段保留原顺序和距离，一份组合原例只存一次。"""
    from racecoach.domain.daily_plan import validate_daily

    reply, data = _daily_case()
    row = reply["sessions"][0]
    pattern = row["blocks"][0]
    for key in ("between_sets", "between_reps", "example"):
        pattern.pop(key)
    parts = [dict(sets=1, reps_per_set=1, distance_m=100+i) for i in range(20)]
    row["examples"] = {"E1": parts}
    row["blocks"] = [dict(pattern, **part, example_ref="E1") for part in parts]
    result = validate_daily(reply, data)
    session = result["sessions"][0]
    assert len(session["examples"]) == 1
    assert [b["comparison"]["original"]["distance_m"] for b in session["blocks"]] == list(range(100, 120))
    assert all("example" not in b for b in session["blocks"])
    assert result["checks"]["purposes"][0]["actual"] == [2190, 2190]


def _flexible_session():
    """返回一组四趟的模拟草稿，避免让原课例数值干扰恢复校验。"""
    raw, data = _daily_case()
    row = raw["sessions"][0]
    row.update(duration_s=5000, warmup_run_m=0, cooldown_run_m=0)
    block = row["blocks"][0]
    block.pop("example")
    block.pop("between_sets")
    block.update(sets=1, reps_per_set=4, distance_m=200,
                 target=dict(unit="s_per_rep", min=40, max=42, basis="同距离实测"))
    block["evidence"]["kind"] = "principle"
    return raw, data, row, block


@pytest.mark.parametrize("rest,extra", [
    (dict(mode="jog", distance_m=200), 600),
    (dict(mode="walk", until_hr=120), 0),
    (dict(mode="continuous"), 0),
    (dict(mode="按原文调整呼吸", condition="呼吸平稳后继续", running=False), 0),
    ([dict(mode="walk", duration_s=30), dict(mode="jog", distance_m=100)], 300),
])
def test_knowledge_recovery(rest, extra):
    """恢复条件原样保留，慢跑只计三次，不能把心率误当秒数。"""
    from racecoach.domain.daily_fields import normalize_daily
    from racecoach.domain.daily_plan import validate_daily
    raw, data, row, block = _flexible_session()
    block["between_reps"] = rest
    row["purpose"] = data["week_goal"]["purposes"][0]["purpose"] = "速度耐力"
    result = validate_daily(normalize_daily(raw, data), data)
    assert result["checks"]["total"]["range_m"] == [800+extra]*2
    assert result["sessions"][0]["blocks"][0]["between_reps"] == ({"steps": rest} if isinstance(rest, list) else rest)


def test_twenty_mixed_repetitions():
    """五个目的交替四轮，顺序、三次轮间恢复、一次课及目的跑量都可核对。"""
    from racecoach.domain.daily_fields import normalize_daily
    from racecoach.domain.daily_plan import validate_daily
    from racecoach.domain.planned_load import planned_weeks
    raw, data, row, block = _flexible_session()
    block.pop("between_reps")
    row.pop("purpose")
    goals = data["week_goal"]["purposes"]
    goals[:] = [dict(goals[0], id=f"T{i}", purpose=f"目的{i}") for i in range(5)]
    parts = [dict(block, goal_id=g["id"], reps_per_set=1) for g in goals]
    row["blocks"] = [dict(sequence=parts, repeat=4, between_rounds=dict(mode="jog", distance_m=100))]
    result = validate_daily(normalize_daily(raw, data), data)
    course = result["sessions"][0]
    assert [b["goal_id"] for b in course["blocks"]] == [g["id"] for g in goals]*4
    assert result["checks"]["total"]["range_m"] == [4300, 4300]
    report = planned_weeks([dict(course, week=1, id="S1")], "Asia/Shanghai")[0]
    assert len(report["purposes"]) == 5
    for purpose in report["purposes"]:
        assert (purpose["session_count"], purpose["reps"], purpose["distance_m"]["value"]) == (1, 4, 800)


def test_recovery_reference_not_primary(monkeypatch):
    """同周十个目的都保留候选，通用恢复原文只作辅助，跨项目误引仍被拒绝。"""
    from racecoach.application import daily_schedule
    from racecoach.domain.daily_fields import normalize_daily, check_links
    from racecoach.domain.daily_plan import validate_daily

    def select(prompts, queries, **kwargs):
        """构造可重复的主课资料及单独命中的恢复资料。"""
        return [dict(id=queries[0][0][0], excerpt="说明")]

    monkeypatch.setattr(daily_schedule, "select_sources", select)
    monkeypatch.setattr(daily_schedule, "purpose_matches", lambda search, hits, *args: hits[:1])
    monkeypatch.setattr(daily_schedule, "source_events", lambda h, events: events)
    raw, data, row, block = _flexible_session()
    goal = data["week_goal"]["purposes"][0]
    goals = [dict(goal, purpose=f"目的{i}", terms=[]) for i in range(10)]
    hits = daily_schedule._references(None, dict(events_m=[800], objective="专项"), dict(targets=goals))
    assert len(hits) == 11 and all(g["source_ids"] for g in goals)
    goal.update(support_ids=goals[0]["support_ids"])
    block.update(support_ids=goal["support_ids"])
    data["sources"].append(dict(id=goal["support_ids"][0], allowed_events_m=[800], excerpt="恢复"))
    reply = normalize_daily(raw, data)
    check_links(reply, data)
    assert validate_daily(reply, data)["status"] == "draft"
    data["sources"][1]["allowed_events_m"] = [1500]
    with pytest.raises(InvalidOutline):
        check_links(reply, data)
    with pytest.raises(InvalidOutline):
        validate_daily(reply, data)


def test_group_ratio_and_extra_purpose():
    """组间比例按一组工作时间计算。辅助段不冲抵主目的，也不重复计量。"""
    from racecoach.domain.daily_plan import validate_daily
    from racecoach.domain.planned_load import running_metrics
    raw, data, row, block = _flexible_session()
    block.pop("distance_m")
    block.update(sets=2, duration_s=30, between_sets=dict(mode="stand", work_rest_ratio=[2, 1]),
                 target=dict(unit="s_per_km", min=300, max=300, basis="实测"))
    row["blocks"].append(dict(block, subpurpose="组合课辅助跑", hard=False))
    result = validate_daily(raw, data)
    assert running_metrics(block, "测试")["recovery_ms"]["value"] == 420000
    assert result["checks"]["total"]["range_m"] == [1600]*2
    assert result["checks"]["purposes"][0]["actual"] == [800]*2


def test_real_course_missing_original_structure():
    """原例只有文字时仍需保留对照提醒，不把模型建议复制成教材原例。"""
    from racecoach.domain.daily_plan import validate_daily

    raw, data = _daily_case()
    del raw["sessions"][0]["blocks"][0]["example"]
    result = validate_daily(raw, data)
    assert any("未提供可复算原例" in flag for flag in result["checks"]["flags"])
    assert "comparison" not in result["sessions"][0]["blocks"][0]


def test_known_duration_and_conditional_rest():
    """按心率结束的恢复时长未知，不能把整堂课预约缩短为已知工作时间。"""
    from racecoach.domain.daily_plan import validate_daily

    raw, data, row, block = _flexible_session()
    row.update(warmup_s=300, cooldown_s=300)
    block.pop("distance_m")
    block.update(duration_s=90, between_reps=dict(mode="walk", until_hr=120),
                 target=dict(unit="rpe", min=4, max=5, basis="自评"))
    result = validate_daily(raw, data)
    assert result["sessions"][0]["duration_s"] == 5000


def test_mixed_skill_outside_catalog():
    """新动作不需要改补录目录。按原例的单位计量，跨类型恢复仍累计。"""
    from racecoach.domain.daily_plan import validate_daily

    raw, data, row, block = _flexible_session()
    data["week_goal"]["purposes"].append(dict(id="T2", purpose="技术", kind="technique",
                                             source_ids=["D1"], events_m=[800], days=1))
    row["blocks"].insert(0, dict(type="technique", exercise="drill_A", exercise_name="资料中的技术练习",
        goal_id="T2", event_m=800, amount=30, unit="distance", sets=2, intensity="按原例",
        between_sets=dict(mode="walk", distance_m=30), after_block=dict(mode="jog", distance_m=100),
        source_id="D1", evidence=block["evidence"]))
    assert validate_daily(raw, data)["checks"]["total"]["range_m"] == [900, 900]


def test_recovery_error_points_to_real_field():
    """恢复校验失败只让模型改本次恢复，不能把解析库内部类型名当作 JSON 字段。"""
    from racecoach.domain.daily_plan import validate_daily
    raw, data, _, block = _flexible_session()
    block["between_reps"] = {"steps": [{"mode": "walk", "distance_m": -1}]}
    with pytest.raises(InvalidOutline) as failure:
        validate_daily(raw, data)
    assert list(failure.value.fields) == [("sessions", 0, "blocks", 0, "between_reps")]


def test_daily_effort_unit_matches_week():
    """真实失败样式。周目标和原稿上下限一致时只更正单位，不另发请求。"""
    from racecoach.application.daily_plan import _generate

    reply, data = _daily_case()
    data["week_goal"]["purposes"][0]["intensity"] = "以5000米目标配速感做短段落，自评约85%–90%，不追求力竭"
    target = dict(unit="rpe", min=85, max=90, basis="个人自评用力，5000米目标配速感")
    reply["sessions"][0]["blocks"][0]["target"] = target
    invoke = Mock(side_effect=[reply])
    result = _generate(None, ("", data), invoke)
    actual = result["sessions"][0]["blocks"][0]["target"]
    assert (actual["unit"], actual["min"], actual["max"]) == ("percent", 85, 90)
    assert target["unit"] == "rpe" and invoke.call_count == 1
    assert "T1" in result["checks"]["model_notes"][0]


@pytest.mark.parametrize("intensity", ["", "自评80%–90%", "最大心率85%–90%", "自评85%–90%或自评95%",
                                       "避免自评85%–90%", "自评85–90%或95%"])
def test_daily_ambiguous_effort_rejects_unchanged_patch(intensity):
    """没有唯一的同值依据时不猜单位，原样返回后只尝试一次同目的替换。"""
    from racecoach.application.daily_plan import _generate
    from racecoach.application.skills import SkillCatalog, ROOT

    reply, data = _daily_case()
    data["week_goal"]["purposes"][0]["intensity"] = intensity
    target = dict(unit="rpe", min=85, max=90, basis="个人自评用力")
    reply["sessions"][0]["blocks"][0]["target"] = target
    answer = dict(status="corrected", corrections={"F1": target},
                  basis={"F1": dict(evidence_ids=["D1"], reason="保持原值")})
    invoke = Mock(side_effect=[reply, answer, dict(status="insufficient", gaps=["没有替代依据"])])
    prompts = training_plan.PlanPrompts(SkillCatalog(legacy=False), "daily", ROOT)
    with pytest.raises(InvalidOutline, match="原值"):
        _generate(prompts, ("", data), invoke)
    assert invoke.call_count == 3
    assert invoke.call_args.args[0][1]["batch"]["replace_courses"]


def test_daily_duration_repairs_together():
    """两天预约都短于必需时间，一次修正两个总时长，不重新生成工作段。"""
    from copy import deepcopy
    from racecoach.application.daily_plan import _generate
    from racecoach.application.skills import SkillCatalog, ROOT

    reply, data = _daily_case()
    row = reply["sessions"][0]
    row.update(duration_s=600, warmup_s=600, cooldown_s=300)
    day = "2030-01-02"
    reply["sessions"].append(dict(deepcopy(row), date=day))
    data["batch"]["slots"][day] = data["batch"]["slots"][row["date"]]
    data["phase"]["stages"][0]["end"] = day
    data["batch"]["remaining_days"] = 2
    invoke = Mock(side_effect=[reply, dict(status="corrected", corrections={"F1": 2100, "F2": 2400})])
    prompts = training_plan.PlanPrompts(SkillCatalog(legacy=False), "daily", ROOT)
    result = _generate(prompts, ("", data), invoke)
    assert [s["duration_s"] for s in result["sessions"]] == [2100, 2400]
    assert invoke.call_count == 2
    assert [f["path"] for f in invoke.call_args.args[0][1]["repair"].values()] == [
        ["sessions", i, "duration_s"] for i in range(2)]


def test_collect_duration_effort_and_venue_once():
    """复现整课过短遮住强度标记的问题，三个独立问题必须在同一次请求中解决。"""
    from racecoach.application.daily_plan import _generate
    from racecoach.application.skills import SkillCatalog, ROOT

    reply, data = _daily_case()
    row = reply["sessions"][0]
    row.update(duration_s=600, warmup_s=600, cooldown_s=300, high_intensity=None, venue="road")
    calls = []

    def invoke(request, validate):
        """仅按收到的路径提供修正值，禁止整课重写。"""
        payload = request[1]
        calls.append(payload["stage"])
        if payload["stage"] == "daily_plan":
            return reply
        fixes = {"duration_s": 2100, "high_intensity": True, "venue": "track"}
        paths = {k: issue["path"][-1] for k, issue in payload["repair"].items()}
        assert set(paths.values()) == set(fixes)
        return dict(status="corrected", corrections={k: fixes[field] for k, field in paths.items()})

    prompts = training_plan.PlanPrompts(SkillCatalog(legacy=False), "daily", ROOT)
    result = _generate(prompts, ("", data), invoke)
    assert calls == ["daily_plan", "fix_fields"]
    assert result["sessions"][0]["duration_s"] == 2100
    assert result["sessions"][0]["high_intensity"] is True
    assert row["duration_s"] == 600 and row["high_intensity"] is None


def test_collect_invalid_schema_and_independent_dates():
    """首日结构不完整时仍保留原始行号，检查本日引用、重点标记和后续日期的估时。"""
    from copy import deepcopy
    from racecoach.domain.daily_plan import validate_daily

    reply, data = _daily_case()
    row = reply["sessions"][0]
    day = "2030-01-02"
    reply["sessions"].append(dict(deepcopy(row), date=day, duration_s=600, warmup_s=600, cooldown_s=300))
    data["batch"]["slots"][day] = [["12:00", "18:00"]]
    data["phase"]["stages"][0]["end"] = day
    data["batch"]["remaining_days"] = 2
    del row["high_intensity"]
    row["blocks"][0].update(source_id="fake", extra_key=True)
    row.update(duration_s=600, warmup_s=600, cooldown_s=300)
    with pytest.raises(InvalidOutline) as caught:
        validate_daily(reply, data)
    assert {("sessions", 0, "high_intensity"), ("sessions", 0, "blocks", 0, "extra_key"),
            ("sessions", 0, "blocks", 0, "source_id"), ("sessions", 0, "duration_s"),
            ("sessions", 1, "duration_s")} <= caught.value.fields.keys()


@pytest.mark.parametrize("second", [True, False])
def test_newly_exposed_fields_only(second):
    """补齐目标后才可核对主目的。仅修改新暴露的字段，第二次仍错也禁止第三次付费。"""
    from racecoach.application.daily_plan import _generate
    from racecoach.application.skills import SkillCatalog, ROOT

    reply, data = _daily_case()
    row = reply["sessions"][0]
    row["blocks"][0]["goal_id"] = "invalid"
    row["purpose"] = "轻松跑"
    calls = []

    def invoke(request, validate):
        """第一轮恢复真实目标，第二轮模拟主目的修复成功或失败。"""
        payload = request[1]
        if payload["stage"] == "daily_plan":
            return reply
        paths = [v["path"][-1] for v in payload["repair"].values()]
        calls.append(paths)
        values = {"goal_id": "T1", "purpose": "专项耐力" if second else "一般耐力"}
        return dict(status="corrected", corrections={k: values[v["path"][-1]] for k, v in payload["repair"].items()})

    prompts = training_plan.PlanPrompts(SkillCatalog(legacy=False), "daily", ROOT)
    if second:
        assert _generate(prompts, ("", data), invoke)["status"] == "draft"
    else:
        with pytest.raises(InvalidOutline):
            _generate(prompts, ("", data), invoke)
    assert calls == [["goal_id"], ["purpose"]]


def test_partly_unchanged_patch_does_not_repeat():
    '''模型只修正了场地却原样返回时长时，不再次请求相同问题。'''
    from racecoach.application.daily_plan import _generate
    from racecoach.application.skills import SkillCatalog, ROOT

    reply, data = _daily_case()
    reply["sessions"][0].update(duration_s=600, warmup_s=600, cooldown_s=300, venue="road")
    prompts = training_plan.PlanPrompts(SkillCatalog(legacy=False), "daily", ROOT)
    calls = []

    def invoke(request, validate):
        '''有意保留一处不合法的值，检验部分无效的补丁。'''
        payload = request[1]
        calls.append(payload["stage"])
        if payload["stage"] == "daily_plan":
            return reply
        values = {"duration_s": 600, "venue": "track"}
        return dict(status="corrected", corrections={k: values[v["path"][-1]]
                                                      for k, v in payload["repair"].items()})

    with pytest.raises(InvalidOutline, match="原值"):
        _generate(prompts, ("", data), invoke)
    assert calls == ["daily_plan", "fix_fields"]


@pytest.mark.parametrize("marker", [{"mode": "continuous"}, [{"mode": "continuous"}],
                                    {"steps": [{"mode": "continuous"}]}])
def test_no_cost_for_trailing_marker(marker):
    """末段多写连续衔接不应触发纠错，也不能删除实际组间恢复或修改模型原稿。"""
    from unittest.mock import Mock
    from racecoach.application.daily_plan import _generate

    reply, data = _daily_case()
    block = reply["sessions"][0]["blocks"][0]
    block["after_block"] = marker
    invoke = Mock(return_value=reply)
    result = _generate(None, ("", data), invoke)
    assert invoke.call_count == 1
    assert result["checks"]["total"]["range_m"] == [2800, 2800]
    assert block["after_block"] == marker


def test_terminal_recovery_is_not_work():
    """末段没有下一项，恢复不计入跑量，整理不修改原稿。"""
    from racecoach.domain.daily_fields import normalize_daily
    from racecoach.domain.daily_plan import validate_daily

    reply, data = _daily_case()
    reply["sessions"][0]["blocks"][0]["after_block"] = dict(mode="jog", distance_m=200)
    result = validate_daily(normalize_daily(reply, data), data)
    assert result["checks"]["total"]["range_m"] == [2800, 2800]
    assert reply["sessions"][0]["blocks"][0]["after_block"]["distance_m"] == 200


@pytest.mark.parametrize("fault", ["units", "alias"])
def test_ambiguous_block_rebuilds_only_affected_date(fault):
    """整理字段或校验单位时发现矛盾，只重排受影响的日期。"""
    from copy import deepcopy
    from unittest.mock import Mock
    from racecoach.application.daily_plan import _generate

    reply, data = _daily_case()
    day = "2030-01-02"
    data["phase"]["stages"][0]["end"] = day
    data["batch"]["slots"][day] = [["12:00", "18:00"]]
    data["batch"]["remaining_days"] = 2
    second = dict(deepcopy(reply["sessions"][0]), date=day)
    fixed = _draft([deepcopy(second)])
    if fault == "units":
        second["blocks"][0]["duration_s"] = 60
    else:
        second["blocks"][0]["between_reps"]["amount_s"] = 90
    reply["sessions"].append(second)
    invoke = Mock(side_effect=[reply, fixed])
    result = _generate(None, ("", data), invoke)
    assert list(invoke.call_args.args[0][1]["batch"]["slots"]) == [day]
    assert result["checks"]["total"]["range_m"] == [5600, 5600]


def test_original_recovery_is_not_prescribed_load():
    """原课例的恢复有距离和时间，也只统计个人实际处方。"""
    from racecoach.domain.daily_plan import validate_daily

    reply, data = _daily_case()
    row = reply["sessions"][0]
    block = row["blocks"][0]
    example = block.pop("example")
    example.update(between_reps=dict(mode="jog", duration_s=135, distance_m=200),
                   between_sets=dict(mode="stand", duration_s=300), note="原课例")
    row["examples"] = {"E1": [example]}
    block["example_ref"] = "E1"
    result = validate_daily(reply, data)
    assert result["checks"]["total"]["range_m"] == [2800, 2800]
    assert result["sessions"][0]["examples"]["E1"][0]["between_reps"]["duration_s"] == 135


@pytest.mark.parametrize("kind", ["strength", "technique", "conditioning"])
def test_exercise_shared_example(kind):
    """同课多个动作可共用一条文字课例，保留真实引用，仍拒绝不存在的编号。"""
    from racecoach.domain.plan_schedule import Exercise
    from racecoach.domain.schedule_targets import _shared_examples

    action = Exercise.model_validate(dict(type=kind, exercise="unlisted", exercise_name="原文动作",
                                         sets=1, amount=5, unit="reps", intensity="轻松",
                                         example_ref="E2", source_id="D14"))
    row = dict(date="2030-01-01", blocks=[action.model_dump(), action.model_dump()], examples={"E2": "原文"})
    flags = []
    _shared_examples(row, flags)
    assert flags and "E2" in flags[0]
    row["blocks"][1]["example_ref"] = "E3"
    with pytest.raises(InvalidOutline, match="已有的课例编号"):
        _shared_examples(row, [])


def test_single_set_no_rest_preserves_between_exercises():
    """复现第4周单组弯举后误写90秒组间休息，保留真正的动作间恢复。"""
    from racecoach.domain.daily_fields import normalize_daily

    reply, data = _daily_case()
    row = reply["sessions"][0]
    row["blocks"].insert(0, dict(type="strength", exercise="leg_curl", sets=1, amount=12,
                                  rest_s=90, after_block=dict(mode="walk", duration_s=30)))
    action = normalize_daily(reply, data)["sessions"][0]["blocks"][0]
    assert "rest_s" not in action and action["after_block"]["duration_s"] == 30


def _formal_case(low, high):
    '''构造周目标只含正式跑量的测试课，六趟共 1800 米，另有热身和放松。'''
    reply, data = _daily_case()
    goal = data["week_goal"]["purposes"][0]
    goal.pop("amount")
    goal["role"] = "main"
    data["week_goal"].update(work_only=True, total_goal_m=dict(minimum=low, maximum=high))
    return reply, data


@pytest.mark.parametrize("low, high, expected", [(1800, 1800, "within"), (1850, 1900, "near"),
                                                (1600, 1750, "near"), (2000, 2500, "below"), (900, 1300, "above")])
def test_formal_week_volume(low, high, expected):
    '''双向容差只影响纠错，热身放松和慢跑恢复不改变正式跑量。'''
    from racecoach.application.daily_plan import _generate
    reply, data = _formal_case(low, high)
    reply["sessions"][0]["blocks"][0]["between_reps"] = dict(mode="jog", distance_m=100)
    invoke = Mock(side_effect=[reply, dict(status="unresolved")])
    check = _generate(None, ("", data), invoke)["checks"]
    assert check["total"]["range_m"] == check["purposes"][0]["actual"] == [1800, 1800]
    assert check["total_status"] == expected
    assert invoke.call_count == (2 if expected in ("above", "below") else 1)


def test_correct_work_or_keep_last_valid_week():
    '''无效日期不覆盖原课，第二次合法修订重新计算组次和正式跑量。'''
    from racecoach.application.daily_plan import _generate
    reply, data = _formal_case(2300, 2500)
    changed, _ = _formal_case(2300, 2500)
    changed["sessions"][0]["blocks"][0]["reps_per_set"] = 4
    changed["sessions"][0]["blocks"][0]["evidence"]["application"] = "按分组间歇原例和本人以往同阶段两组各四趟的记录安排"
    bad = _draft([dict(date="2031-01-01", kind="rest")])
    invoke = Mock(side_effect=[reply, bad, changed])
    result = _generate(None, ("", data), invoke)
    assert invoke.call_count == 3
    assert result["checks"]["total"]["range_m"] == [2400, 2400]
    assert result["checks"]["total_status"] == "within"


def test_unknown_cannot_hide_shortfall():
    '''已知不足不能用未知距离替代；原本就缺少估距时也不能强行补跑。'''
    from racecoach.application.daily_plan import _generate
    reply, data = _formal_case(2300, 2500)
    timed, _ = _formal_case(2300, 2500)
    block = timed["sessions"][0]["blocks"][0]
    del block["distance_m"]
    block.update(duration_s=60, target=dict(unit="rpe", min=7, max=8, basis="本人感受"))
    result = _generate(None, ("", data), Mock(side_effect=[reply, timed, timed]))
    assert result["checks"]["total_status"] == "below"
    assert result["checks"]["flags"]
    result = _generate(None, ("", data), Mock(side_effect=[timed]))
    assert result["checks"]["total_status"] == "unknown"


def test_revise_goal_requires_original_principle():
    '''伪造依据的预估被丢弃，复用原文原则的独立区间保留待复核。'''
    from racecoach.application.daily_plan import _generate
    reply, data = _formal_case(2300, 2600)
    data["week_goal"]["volume_basis"] = dict(source_id="week1-V1", principle="恢复", application="历史整课")
    patch = dict(status="revise_goal", total_goal_m=dict(minimum=1700, maximum=1900),
                 source_id="week1-V1", application="按同阶段已确认的实际工作段剔除热身和放松")
    invoke = Mock(side_effect=[reply, dict(patch, source_id="X"), patch])
    result = _generate(None, ("", data), invoke)
    assert result["revision"]["total_goal_m"] == patch["total_goal_m"]
    assert data["week_goal"]["total_goal_m"]["minimum"] == 2300
    assert invoke.call_count == 3


def test_missing_main_goal_repaired_together_with_distance():
    '''原课保留，新增缺少的主要训练目的，整周复算只计一次。'''
    from copy import deepcopy
    from racecoach.application.daily_plan import _generate

    draft, data = _formal_case(3500, 3700)
    goals = data["week_goal"]["purposes"]
    goals.append(dict(goals[0], id="T2", purpose="一般耐力"))
    corrected = deepcopy(draft)
    blocks = corrected["sessions"][0]["blocks"]
    blocks.append(dict(blocks[0], goal_id="T2", evidence=dict(blocks[0]["evidence"],
                       application="依据本阶段有氧练习课例和本人近期同类训练，补回遗漏的独立练习")))
    corrected["sessions"][0]["duration_s"] = 3600
    invoke = Mock(side_effect=[draft, corrected, dict(status="unresolved")])
    result = _generate(None, ("", data), invoke)
    assert invoke.call_args_list[1].args[0][1]["week_correction"]["errors"] == ["missing:T2", "volume"]
    assert result["checks"]["total"]["range_m"] == [3600, 3600]
    assert invoke.call_count == 2


def test_week_target_does_not_justify_extra_reps():
    '''改趟数恰好满足周目标，但照搬原处方说明，仍须保留原稿和差异。'''
    from racecoach.application.daily_plan import _generate
    original, data = _formal_case(2300, 2500)
    changed, _ = _formal_case(2300, 2500)
    changed["sessions"][0]["blocks"][0]["reps_per_set"] = 4
    invoke = Mock(side_effect=[original, changed, dict(status="unresolved")])
    result = _generate(None, ("", data), invoke)
    assert result["checks"]["total"]["range_m"] == [1800, 1800]
    assert result["checks"]["total_status"] == "below"
    assert "沿用了旧说明" in invoke.call_args.args[0][1]["week_correction"]["previous_error"]


def _cross_event_citation():
    '''模拟兼项阶段，D2 仅适用于另一项目，不能给本课使用。'''
    reply, data = _daily_case()
    data["phase"]["events_m"].append(1500)
    data["phase"]["stages"][0]["events_m"] = [800, 1500]
    data["sources"].append(dict(id="D2", excerpt="另一项目", allowed_events_m=[1500]))
    data["week_goal"]["purposes"][0]["support_ids"] = ["D2"]
    row = reply["sessions"][0]
    row["evidence_ids"].append("D2")
    row["blocks"][0].update(support_ids=["D2"], evidence=dict(kind="principle",
                           summary="D1 支持分组间歇", application="采用本人有记录的同类间歇"))
    row["blocks"][0].pop("example")
    return reply, data


def test_unneeded_other_event_source_is_removed_locally():
    '''工作段和整课清单同时清理，原始回复保持原样，额外调用为零。'''
    from racecoach.application.daily_plan import _generate
    raw, data = _cross_event_citation()
    invoke = Mock(side_effect=[raw])
    row = _generate(None, ("", data), invoke)["sessions"][0]
    assert row["evidence_ids"] == ["D1"] and not row["blocks"][0].get("support_ids")
    assert raw["sessions"][0]["blocks"][0]["support_ids"] == ["D2"]
    assert invoke.call_count == 1


def test_cited_other_event_requires_new_basis():
    '''点名使用另一项目资料时不静默删依据，纠错选项按工作段筛选。'''
    from racecoach.application.daily_plan import _repair_context
    from racecoach.application.plan_repair import FieldRepair
    from racecoach.domain.daily_fields import normalize_daily
    from racecoach.domain.daily_plan import validate_daily
    raw, data = _cross_event_citation()
    raw["sessions"][0]["blocks"][0]["evidence"]["summary"] += "，D2 支持强度"
    reply = normalize_daily(raw, data)
    with pytest.raises(InvalidOutline) as exc:
        validate_daily(reply, data)
    patch = FieldRepair(reply, exc.value)
    _repair_context(patch, data)
    assert {p[-1] for p, _ in patch.locations.values()} == {"support_ids", "evidence"}
    assert next(v["expected"]["allowed"] for v in patch.issues.values() if "expected" in v) == ["D1"]


def test_invalid_main_and_support_are_corrected_together():
    '''主引错误也要同时报告补充错引。两个字段不能互借对方的候选。'''
    from racecoach.application.daily_plan import _repair_context
    from racecoach.application.plan_repair import FieldRepair
    from racecoach.domain.daily_fields import check_links
    reply, data = _cross_event_citation()
    goal = data["week_goal"]["purposes"][0]
    goal["support_ids"].append("D3")
    data["sources"].append(dict(id="D3", excerpt="仅补充", allowed_events_m=[800]))
    reply["sessions"][0]["blocks"][0]["source_id"] = "D3"
    with pytest.raises(InvalidOutline) as exc:
        check_links(reply, data)
    patch = FieldRepair(reply, exc.value)
    context = _repair_context(patch, data)
    options = {v["path"][-1]: v["expected"]["allowed"] for v in patch.issues.values() if "expected" in v}
    assert options == {"source_id": ["D1"], "support_ids": ["D1", "D3"]}
    assert context["constraints"]["goals"][0]["support_ids"] == ["D3"]
    assert goal["support_ids"] == ["D2", "D3"]


def test_project_repair_keeps_matching_block():
    '''整课 1500 米，第一段误标为 800 米时，只修错段，不能把正确段改为 800 米。'''
    from copy import deepcopy
    from racecoach.application.daily_plan import _repair_context
    from racecoach.application.plan_repair import FieldRepair
    from racecoach.domain.daily_plan import validate_daily
    reply, data = _cross_event_citation()
    data["sources"][0]["allowed_events_m"].append(1500)
    data["week_goal"]["purposes"][0]["events_m"] = [800, 1500]
    row = reply["sessions"][0]
    row.update(event_m=1500, evidence_ids=["D1"])
    block = row["blocks"][0]
    block.update(event_m=800, support_ids=[])
    row["blocks"].append(dict(deepcopy(block), event_m=1500))
    with pytest.raises(InvalidOutline) as exc:
        validate_daily(reply, data)
    patch = FieldRepair(reply, exc.value)
    _repair_context(patch, data)
    choices = [(v["path"][-2], v["expected"]["allowed"]) for v in patch.issues.values()
               if v["path"][-1] == "event_m"]
    assert choices == [(0, [1500])]


def test_replaced_primary_still_used_as_comparison():
    '''原主依据仍用于剂量比较时，保留适用的编号，移除未使用的异项编号。'''
    from racecoach.domain.daily_fields import normalize_daily
    raw, data = _cross_event_citation()
    data["sources"].append(dict(id="D3", excerpt="原课例", allowed_events_m=[800]))
    data["week_goal"]["purposes"][0]["support_ids"].append("D3")
    row = raw["sessions"][0]
    row["evidence_ids"].append("D3")
    row["blocks"][0]["evidence"]["application"] = "比 D3 原课例减少趟数"
    result = normalize_daily(raw, data)["sessions"][0]
    assert result["blocks"][0]["support_ids"] == ["D3"]
    assert result["evidence_ids"] == ["D1", "D3"]


@pytest.mark.parametrize("change", ["valid", "rest", "purpose", "unsafe", "no_basis"])
def test_replace_unrepairable_training(change):
    '''原恢复缺依据时只能换同目的课，禁止跳过安全控制、篡改目的或以休息抵课。'''
    from racecoach.application.daily_plan import _generate
    from racecoach.application.skills import SkillCatalog, ROOT

    raw, data = _daily_case()
    del raw["sessions"][0]["blocks"][0]["between_reps"]
    alternate, _ = _daily_case()
    row = alternate["sessions"][0]
    block = row["blocks"][0]
    block.update(sets=1, reps_per_set=6)
    block.pop("between_sets")
    if change == "rest":
        alternate["sessions"] = [dict(kind="rest", date=row["date"], reason="无法排课")]
    if change == "purpose":
        block["goal_id"] = "T2"
    if change == "no_basis":
        del block["evidence"]
    failure = dict(status="knowledge_gap", reason="无法确定恢复")
    invoke = Mock(side_effect=[raw, failure, ValueError("安全暂停") if change == "unsafe" else alternate])
    prompts = training_plan.PlanPrompts(SkillCatalog(), "replace", ROOT)
    if change == "valid":
        result = _generate(prompts, ("", data), invoke)
        assert result["sessions"][0]["blocks"][0]["sets"] == 1
        assert result["checks"]["purposes"][0]["actual"] == [1800, 1800]
    elif change == "unsafe":
        with pytest.raises(ValueError, match="安全暂停"):
            _generate(prompts, ("", data), invoke)
    else:
        with pytest.raises(InvalidOutline, match="换课未通过"):
            _generate(prompts, ("", data), invoke)
    assert invoke.call_count == 3
    assert invoke.call_args.args[0][1]["batch"]["replace_courses"][0]["date"] == row["date"]


@pytest.mark.parametrize("blocked", [set(), {13}, {2, 13, 16}])
def test_continue_all_seventeen_weeks(monkeypatch, blocked):
    '''逐周使用本机真实校验器。中间缺课不影响后续日期，进度计数不跳号，缺周不能交付。'''
    from datetime import date, timedelta
    from racecoach.application import daily_plan
    from racecoach.application.skills import SkillCatalog, ROOT

    weeks, calendar, calls, counts, failed = [], [], [], [], []
    days = {}
    for n in range(1, 18):
        start = date(2030, 1, 1) + timedelta(weeks=n-1)
        days[n] = start.isoformat()
        end = (start + timedelta(days=6)).isoformat()
        fixed = [dict(date=(start+timedelta(days=i)).isoformat(), kind="unavailable") for i in range(1, 7)]
        calendar.append((_phase("P1", days[n], end), dict(week=n, start=days[n], end=end,
                         slots={days[n]: [["12:00", "18:00"]]}, fixed=fixed)))
        weeks.append(dict(week=n, training_days=1, max_days=1, objective="专项耐力"))

    def request(prompts, task, summary, week, batch, sessions, following):
        '''用同一目的和授权原文构造各周请求，检查缺课后的历史不会错用更早一周。'''
        n = week["week"]
        if n-1 in blocked:
            assert not sessions and summary["previous_week"]["week"] == n-1
        _, payload = _daily_case()
        payload["week_goal"]["week"] = n
        payload["phase"]["stages"][0].update(start=days[n], end=days[n])
        payload["batch"] = batch
        hit = dict(id="doc", title="训练", locator="页1", document_version=1, content_hash="abc")
        return ("", payload), [hit]

    def invoke(request, validate):
        '''逐周模拟局部修正及替换均缺依据，其他周提交可复算的完整课表。'''
        payload = request[1]
        if payload["stage"] == "fix_fields":
            return dict(status="insufficient", reason="恢复无依据")
        n = payload["batch"]["week"]
        if "replace_courses" in payload["batch"]:
            return dict(status="insufficient", gaps=["无同目的替代方案"])
        calls.append(n)
        raw, _ = _daily_case()
        raw["sessions"][0]["date"] = days[n]
        if n in blocked:
            del raw["sessions"][0]["blocks"][0]["between_reps"]
        return raw

    monkeypatch.setattr(daily_plan, "_request", request)
    result = daily_plan.build_daily_plan(training_plan.PlanPrompts(SkillCatalog(), "17", ROOT),
                  _task(), {}, {}, [], invoke, calendar, None, {"weeks": weeks}, validation_inputs={},
                  completed=counts.append, failed=failed.append)
    assert calls == list(range(1, 18))
    assert counts == [n for n in calls if n not in blocked] and failed == sorted(blocked)
    if blocked:
        assert result["status"] == "insufficient" and not result["sessions"]
        assert result["pending_weeks"] == sorted(blocked)
        assert len(result["completed_sessions"]) == (17-len(blocked))*7
        assert result["completed_sessions"][-1]["week"] == 17
    else:
        assert result["status"] == "draft" and result["review_status"] == "pending"
        assert len(result["sessions"]) == 119


def test_missing_week_progress_preserves_other_replies():
    '''失败时只移除换课响应，保留原稿和其他周。补齐后在重验至末周时显示完整进度。'''
    from racecoach.storage.plan_runs import PlanRun
    run = object.__new__(PlanRun)
    run.data = dict(replies={"raw": {"group": "raw"}, "replacement": {"group": "replacement"}})
    run.save = Mock()
    run.marker = "replacement"
    run.week = 13
    run.failed_week(13)
    run.completed(17)
    assert run.data["completed"] == 16 and run.data["pending_weeks"] == [13]
    assert list(run.data["replies"]) == ["raw"]
    run.completed(13)
    run.completed(17)
    assert run.data["completed"] == 17 and run.data["pending_weeks"] == []
