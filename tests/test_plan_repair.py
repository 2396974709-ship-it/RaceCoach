"""回放历史字段错误并核对修正权限、原稿隔离与整批复算。无需连接模型。"""

from copy import deepcopy

import pytest

from racecoach.application.plan_repair import FieldRepair
from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.plan_schedule import checked_batch
from test_daily_schedule import _draft, _payload, _training


def _repair(validate, draft, data):
    """先使用真实校验器定位，不在测试中指定模型能改的字段。"""
    with pytest.raises(InvalidOutline) as failure:
        validate(draft, data)
    return FieldRepair(draft, failure.value)


@pytest.mark.parametrize("reply", [
    {"corrections": {}}, {"corrections": {"F1": "理由", "F2": 2}},
    {"corrections": {"F1": "理由"}, "sessions": []}, {"weeks": []},
    {"corrections": [{"path": ["sessions"], "value": []}]}, {"gaps": ["没有适用依据"]},
])
def test_invalid_patch(reply):
    """缺失、越界、夹带整批或报告缺项时保持原始回复不变。"""
    draft = _draft([_training()])
    del draft["sessions"][0]["reason"]
    original = deepcopy(draft)
    repair = _repair(checked_batch, draft, _payload())
    with pytest.raises(InvalidOutline):
        repair.apply(reply)
    assert draft == original


def test_extra_and_missing():
    """两个错误一次修正，冗余字段不能写入新内容。"""
    row = _training()
    del row["blocks"][0]["type"]
    draft = dict(_draft([row]), progression="多余文字")
    repair = _repair(checked_batch, draft, _payload())
    assert repair.issues["F1"]["path"] == ["sessions", 0, "blocks", 0, "type"]
    with pytest.raises(InvalidOutline, match="只能移除"):
        repair.apply({"corrections": {"F1": "running", "F2": "保留"}})
    fixed = repair.apply({"corrections": {"F1": "running", "F2": None}})
    assert fixed == _draft([_training()])
    checked_batch(fixed, _payload())


@pytest.mark.parametrize("path", [("sessions",), ("sessions", 0), ("sessions", -1, "date"), ("gaps",)])
def test_forbidden_path(path):
    """不能覆盖集合、整堂课或抹除缺口。"""
    with pytest.raises(InvalidOutline):
        FieldRepair(_draft([_training()]), InvalidOutline.at("错误", *path))


def test_gap_preservation():
    """真实缺口停止，误差说明保留，拒绝类型错误的决定。"""
    from racecoach.application.plan_repair import clarify_notes

    draft = dict(status="draft", gaps=["缺少适用依据"], weeks=[{"week": 1}])
    blocked, notes = clarify_notes(draft, {"blocking": True})
    assert blocked == dict(status="insufficient", gaps=draft["gaps"], weeks=[]) and not notes
    with pytest.raises(InvalidOutline):
        clarify_notes(draft, {"blocking": 0})


def test_shared_targets_need_explicit_confirmation():
    """异项确实共用才去重。不同剂量、重复索引和不足以解决超限的答复均不能删项。"""
    from racecoach.application.plan_repair import shared_candidates, merge_shared

    items = [dict(kind="run", event_m=800, dates=["2030-01-01"], purpose=str(i), unit="m",
                  minimum=1000, maximum=2000, effort="easy") for i in range(8)]
    items.append(dict(items[0], event_m=1500))
    draft = dict(status="draft", weeks=[dict(targets=items)], gaps=[])
    pairs = shared_candidates(draft)
    assert pairs == {"P1": [0, 8]}
    for response in (dict(shared={}), dict(shared={"P2": "未知编号"})):
        with pytest.raises(InvalidOutline):
            merge_shared(draft, pairs, response)
    fixed, audit = merge_shared(draft, pairs, dict(shared={"P1": "同一堂兼项课"}))
    assert fixed["weeks"][0]["targets"] == items[:8]
    assert audit[0]["original"] == items[-1] and len(items) == 9
    items[-1]["maximum"] += 1
    assert not shared_candidates(draft)
