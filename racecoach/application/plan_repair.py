"""计划生成的字段纠错。错误位置由本机校验器决定，模型只提供新值。"""

from copy import deepcopy
from math import isfinite

from racecoach.domain.weekly_load import MileageConflict

from racecoach.domain.plan_outline import InvalidOutline


def _node(root, path):
    """按原始 JSON 层级取值。绝不将负下标、字符串数字或未知路径解释为其他位置。"""
    value = root
    for key in path:
        if isinstance(value, list) and type(key) is int and 0 <= key < len(value):
            value = value[key]
        elif isinstance(value, dict) and isinstance(key, str) and key in value:
            value = value[key]
        else:
            raise InvalidOutline("纠错位置与原稿不一致，已停止。")
    return value


class FieldRepair:
    """仅在一次调用内保存原稿与可修改位置。不会写数据库或跨任务复用。"""

    def __init__(self, draft: dict, error: InvalidOutline):
        """为每个错误分配短编号。禁止把整个列表、一个训练日或整周当成字段替换。"""
        if not error.fields:
            raise error
        self.draft = draft
        self.volume_issue = error if isinstance(error, MileageConflict) else None
        self.per_day = error.per_day if isinstance(error, MileageConflict) else None
        self.locations = {}
        self.issues = {}
        self.rows = {}
        for path, hint in error.fields.items():
            # 一次只授权父对象或子字段。两者同时修改会让后写入的值覆盖先前补丁。
            if any(path[:n] in error.fields for n in range(1, len(path))):
                continue
            if not path or path[0] in {"status", "gaps", "issues", "needs_safety_review"}:
                raise error
            if path[-1] == "application":
                hint += "；用一句话说明所选原文如何结合本人经历应用到当前目标"
            if path[-1] == "requests":
                hint += '；返回对象数组，例如 [{"event_m":800,"question":"如何安排专项训练？","terms":["专项耐力"]}]，项目和问题按本段确定'
            if path[-1] == "estimate":
                hint += '；只含 history_start（有效参照周起始日）、conditions、rationale 三个字段'
            if path[-1] in ("warmup", "cooldown"):
                hint += "；只返回非空字符串，如「动态活动」，不接受对象"
            parent = _node(draft, path[:-1])
            key = path[-1]
            if isinstance(parent, list):
                # 仅允许修正标量列表元素，如单个引用编号，不能整体替换一堂课。
                if isinstance(_node(draft, path), (dict, list)):
                    raise error
            elif not isinstance(parent, dict) or not isinstance(key, str):
                raise error
            if key == "sessions" and len(path) == 5 and path[0] == "weeks" and path[2] == "targets" and type(parent.get(key)) is int:
                # 不能修改课表。只有与日期不符的冗余计数允许模型明确确认删除。
                if not hint.startswith("extra_forbidden:"):
                    raise error
            elif key in {"weeks", "targets", "sessions", "blocks", "phases", "checks_done", "readiness"}:
                raise error
            # 未声明的字段只允许删除。真实缺项和安全提示不可作为冗余文字抹掉。
            remove = hint.startswith("extra_forbidden:")
            if remove and (key not in parent or key in {"gaps", "issues", "needs_safety_review"}):
                raise error
            name = f"F{len(self.locations) + 1}"
            self.locations[name] = (path, remove)
            self.issues[name] = dict(path=list(path), requirement=hint, remove=remove)
            # 同一目标有多个错误也只发送一次；不回传其他正确的周、课或目标。
            if len(path) >= 2 and type(path[1]) is int:
                size = 4 if path[2:3] == ("targets",) and len(path) > 4 else 2
                row = path[:size]
                self.rows[".".join(map(str, row))] = _node(draft, row)
            elif key in draft and not remove:
                self.issues[name]["current"] = draft[key]

    def check_progress(self, previous):
        """同一路径、同一错误和原值仍未改变时，停止重复收费。缺项与显式 null 分开比较。"""
        if previous is None:
            return
        old = {path: previous.issues[name]["requirement"]
               for name, (path, _) in previous.locations.items()}
        missing = object()
        for name, (path, _) in self.locations.items():
            # 上轮请求说明可能追加了格式示例，原校验要求仍在开头。
            reason = self.issues[name]["requirement"]
            if path not in old or not old[path].startswith(reason):
                continue
            before = _node(previous.draft, path[:-1])
            after = _node(self.draft, path[:-1])
            key = path[-1]
            left = before.get(key, missing) if isinstance(before, dict) else before[key]
            right = after.get(key, missing) if isinstance(after, dict) else after[key]
            if type(left) is type(right) and left == right:
                raise InvalidOutline(f"纠错返回原值，未重复请求。{path} {reason}")

    def describe(self, name, *, events, sources, activities=(), phases=(), goals=()):
        """按原稿路径说明返回类型。数组元素报错时只返回单个值，示例只取当前允许范围。"""
        path, remove = self.locations[name]
        if remove:
            return
        element = type(path[-1]) is int
        field = path[-2] if element else path[-1]
        choices = {
            "events_m": ("服务项目，单位米", "integer", events, True),
            "event_m": ("比赛距离，单位米", "integer", events, False),
            "evidence_ids": ("资料编号", "string", sources, True),
            "source_id": ("练习原文编号", "string", sources, False),
            "support_ids": ("本段补充资料编号，可为空列表", "string", sources, True),
            "activity_ids": ("历史活动编号", "string", activities, True),
            "phase_ids": ("训练阶段编号", "string", phases, True),
            "goal_id": ("本周训练目的编号", "string", goals, False),
        }
        if field not in choices:
            if field in {"reason", "action", "purpose", "objective"}:
                self.issues[name]["expected"] = dict(type="string", meaning="按要求返回一段非空文字")
            return
        meaning, kind, allowed, array = choices[field]
        allowed = list(dict.fromkeys(allowed))
        if field == "event_m" and path[0] == "readiness":
            allowed.append(None)
            kind += " | null"
        array = array and not element
        contract = dict(meaning=meaning, type=f"{kind}[]" if array else kind, allowed=allowed)
        if allowed:
            contract["example"] = allowed[:1] if array else allowed[0]
        self.issues[name]["expected"] = contract

    def request(self, prompts, payload: dict) -> tuple[str, dict]:
        """仅出错时加载修正示例。保留本步获准使用的依据，替换整批生成指令。"""
        instruction = prompts.catalog.common(prompts.skill.job) + "\n" + prompts.skill.prompt("repair", ())
        for name, (path, _) in self.locations.items():
            if path[0] not in ("readiness", "phases"):
                continue
            row = self.draft[path[0]][path[1]]
            events = payload["task"]["events_m"]
            candidates = payload.get("sources", [])
            if path[0] == "readiness" and row.get("event_m") is None:
                candidates = [s for s in candidates if s.get("scope") == "general"]
            else:
                selected = row.get("events_m", [row.get("event_m")])
                if path[0] == "phases":
                    # 项目本身也需纠正时，不能用错误项目过滤掉可替换的证据。
                    fields = {p[-1] for p, _ in self.locations.values() if p[:2] == path[:2]}
                    if "start" not in fields and payload["task"].get("entries"):
                        events = sorted({r["event_m"] for r in payload["task"]["entries"]
                                         if r["local_date"] >= row["start"]})
                    if "events_m" in fields:
                        selected = events
                if isinstance(selected, list):
                    candidates = [s for s in candidates if any(e in s.get("allowed_events_m", events) for e in selected)]
            self.describe(name, events=events, sources=[s["id"] for s in candidates],
                          activities=[a["id"] for a in payload.get("recent_training", {}).get("key", [])])
        data = dict(payload, repair=self.issues, affected_rows=self.rows)
        if payload["stage"] == "weekly_load" and any(path[-1] in {"minimum", "maximum"} for path, _ in self.locations.values()):
            # 只给相邻目标的数值用于复算，不开放它们的写权限。
            data["current_amounts"] = [{k: t.get(k) for k in ("purpose", "unit", "minimum", "maximum", "dates")}
                                       for w in self.draft["weeks"] for t in w.get("targets", [])]
        # 若只修一周，日历仅保留对应窗口。个人参照周与来源编号仍取原批次。
        if payload["stage"] == "weekly_overview" and all(
                path[0] == "weeks" and len(path) >= 3 for path, _ in self.locations.values()):
            indices = {path[1] for path, _ in self.locations.values()}
            data["windows"] = [w for i, w in enumerate(payload["windows"]) if i in indices]
        # 纯文字缩写无需重传训练历史和书籍，且不能引入新的事实。
        if all(i["remove"] or i["requirement"].startswith("string_too_long:") for i in self.issues.values()):
            data = {k: data[k] for k in ("stage", "repair", "affected_rows")}
        if self.per_day:
            # 使用不同字段名显式声明单位，禁止按数值大小猜测单次量或合计量。
            data.pop("repair")
            data["per_day"] = self.per_day
            instruction = prompts.catalog.common(prompts.skill.job) + """
只复核 affected_rows 指定的一项轻松跑。其他目标与附加距离不动。per_day 给出平均每个训练日的数学可行范围（米）。
先按可比个人记录、原文和恢复判断单日工作量。数学区间不是处方。若能合理达到，两个端点都在 min_m 到 max_m 之间。
若个人依据支持的范围完全低于 min_m，请如实返回较低范围供程序转交周目标复核，禁止强行补足。
只返回每次距离，不用自己乘次数，程序乘 count 得合计。不能合理实现时只返回 {"gaps":["原因"]}。
格式示例（仅示意，不沿用数字）：
{"per_day_min_m":7000,"per_day_max_m":8000,"estimate":{"history_start":"2030-01-01","conditions":"已适应相近单次距离","rationale":"根据本人记录和本段资料说明每次距离依据"}}"""
        return instruction, data

    def conflicts_with_week(self, reply: dict) -> bool:
        """个人单日建议与周目标完全不相交时，改为复核原草稿。格式错误仍走原纠错流程。"""
        limits = self.per_day
        if not limits or not self.volume_issue.volume or set(reply) != {"per_day_min_m", "per_day_max_m", "estimate"}:
            return False
        low, high = reply["per_day_min_m"], reply["per_day_max_m"]
        return (isinstance(reply["estimate"], dict)
                and all(type(v) in (int, float) and isfinite(v) for v in (low, high))
                and 0 < low <= high < limits["min_m"])

    def apply(self, reply: dict, *, independent_weeks=False) -> dict:
        """默认整批核对。独立周目标可按周接收完整补丁，缺字段的周保留原稿供重新校验。"""
        if set(reply) == {"gaps"} and isinstance(reply["gaps"], list) and reply["gaps"]:
            gaps = reply["gaps"]
            if all(isinstance(g, str) and g.strip() for g in gaps):
                raise InvalidOutline("局部纠错依据不足，未采用草稿。" + "；".join(gaps)[:300])
            raise InvalidOutline("局部纠错缺项格式不正确。")
        if self.per_day:
            if set(reply) != {"per_day_min_m", "per_day_max_m", "estimate"}:
                raise InvalidOutline("跑量修正必须明确给出单日平均工作米数上下限和个人依据。")
            low, high = reply["per_day_min_m"], reply["per_day_max_m"]
            if (not all(type(v) in (float, int) and isfinite(v) for v in (low, high))
                    or not 0 < low <= high or low < self.per_day["min_m"] or high > self.per_day["max_m"]):
                raise InvalidOutline("单日平均工作米数不在本周可行范围。")
            count = self.per_day["count"]
            totals = dict(minimum=low * count, maximum=high * count, estimate=reply["estimate"])
            reply = {"corrections": {key: totals[path[-1]] for key, (path, _) in self.locations.items()}}
        values = reply.get("corrections")
        if (set(reply) != {"corrections"} or not isinstance(values, dict)
                or not values.keys() <= self.locations.keys()):
            raise InvalidOutline("纠错编号缺失、多余或格式错误，未采用修改。")
        skipped = set()
        if independent_weeks and all(p[0] == "weeks" for p, _ in self.locations.values()):
            # 不能把某周缺失的编号错配给另一周，也不能只改一周内相互依赖的部分字段。
            skipped = {p[1] for name, (p, remove) in self.locations.items()
                       if name not in values or (remove and values[name] is not None)}
        elif values.keys() != self.locations.keys():
            raise InvalidOutline("纠错编号缺失、多余或格式错误，未采用修改。")
        result = deepcopy(self.draft)
        for name, (path, remove) in self.locations.items():
            if skipped and path[1] in skipped:
                continue
            parent, key = _node(result, path[:-1]), path[-1]
            if remove:
                if values[name] is not None:
                    raise InvalidOutline("多余字段只能移除，不能替换。")
                del parent[key]
            else:
                parent[key] = values[name]
        return result


def clarify_notes(draft: dict, decision: dict) -> tuple[dict, list[str]]:
    """只允许模型区分资料缺口与估算说明。保留全部原文，任何阻塞项都停止分配。"""
    notes = draft["gaps"]
    if set(decision) != {"blocking"} or type(decision["blocking"]) is not bool:
        raise InvalidOutline("请明确是否缺少必要依据，未采用草稿")
    if decision["blocking"]:
        return dict(status="insufficient", weeks=[], gaps=notes), []
    return dict(draft, gaps=[]), notes


def shared_candidates(draft: dict) -> dict:
    """超出八项时只比较异项中同日、同目的、同强度档和同剂量的练习，不直接删除。"""
    rows = draft.get("weeks")
    if draft.get("status") != "draft" or not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return {}
    items = rows[0].get("targets")
    if not isinstance(items, list) or not 8 < len(items) <= 16 or not all(isinstance(t, dict) for t in items):
        return {}
    keys = ("purpose", "kind", "dates", "effort", "unit", "minimum", "maximum")
    pairs = {}
    for i, item in enumerate(items):
        for j, other in enumerate(items[:i]):
            if item.get("event_m") == other.get("event_m"):
                continue
            if all(item.get(k) is not None and item[k] == other.get(k) for k in keys):
                pairs[f"P{len(pairs)+1}"] = [j, i]
    return pairs


def merge_shared(draft: dict, pairs: dict, decision: dict) -> tuple[dict, list]:
    """只合并模型明确确认的兼项共用练习。保留原项目和依据供审计，不重复累加。"""
    selected = decision.get("shared")
    if set(decision) != {"shared"} or not isinstance(selected, dict):
        raise InvalidOutline("兼项确认须返回 shared 对象")
    week, = draft["weeks"]
    items = week["targets"]
    used, omitted, audit = set(), set(), []
    for key, reason in selected.items():
        if key not in pairs or not isinstance(reason, str) or not reason.strip() or len(reason) > 300:
            raise InvalidOutline("兼项共用编号或理由无效")
        keep, duplicate = pairs[key]
        if used.intersection((keep, duplicate)):
            raise InvalidOutline("同一目标不可重复合并")
        used.update((keep, duplicate))
        omitted.add(duplicate)
        audit.append(dict(original=items[duplicate], retained_index=keep, reason=reason))
    kept = [t for i, t in enumerate(items) if i not in omitted]
    if len(kept) > 8:
        raise InvalidOutline("兼项确认后仍超过八项，未删减独立练习")
    return dict(draft, weeks=[dict(week, targets=kept)]), audit
