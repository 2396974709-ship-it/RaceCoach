"""只在课表已有计时跑时估算工作距离。所有样本留在本机，不改变训练处方。"""

from collections import Counter
from datetime import date
from math import isfinite
from statistics import quantiles

from racecoach.domain.running_volume import recovery_steps, recovery_time


def _family(name):
    """只用目的名称匹配配速来源。专项和混合目的不借用普通有氧配速。"""
    text = "".join((name or "").upper().split())
    if any(word in text for word in ("专项", "冲刺", "速度", "最大摄氧", "山坡", "坡跑", "上坡")):
        return text
    if "LT1" in text and "LT2" in text:
        return text
    if "LT1" in text:
        return "LT1"
    if "LT2" in text:
        return "LT2"
    if text in ("乳酸阈值", "乳酸阈值跑", "阈值跑"):
        return "乳酸阈值"
    if "阈" in text or "间歇" in text:
        return text
    if any(word in text for word in ("恢复跑", "恢复慢跑", "恢复性有氧", "积极恢复", "有氧恢复", "赛间恢复与轻量跑")):
        return "积极恢复"
    if any(word in text for word in ("一般耐力", "基础有氧", "有氧基础", "赛前减量持续跑", "一般有氧", "有氧耐力", "有氧持续跑", "有氧维持", "轻松跑", "有氧跑")):
        return "有氧耐力"
    return text


def _positive(value):
    """缺失、布尔和非有限数不能当作有效测量值。"""
    return type(value) in (int, float) and isfinite(value) and value > 0


def _pace(meters, seconds):
    """返回秒/公里，沿用排课已有的速度单位异常保护。"""
    if _positive(meters) and _positive(seconds):
        value = seconds * 1000 / meters
        if isfinite(value) and value >= 60:
            return value
    return None


def _continuous(activity):
    """用整课均速时只参考分圈稳定的连续跑。此筛选只排除可疑样本，不判断训练类型。"""
    schemes = activity.get("schemes") or []
    if any(role != "work" for s in schemes for role in s.get("device_phases", {}).values()):
        return False
    laps = max((s["laps"] for s in schemes), key=len, default=[])
    if len(laps) < 2:
        return False
    # 1.25 是估距样本的离散度过滤参数，不用来划分训练类型或规定训练强度。
    # 末圈可能很短，仍检查其用时，不能把原地休息算进去。
    paces = [_pace(m, seconds) for _, m, seconds in laps]
    return None not in paces and max(paces) <= min(paces) * 1.25


def _sample(activity, detail, label, family, target):
    """每堂课至多贡献一个配速。分组跑只累计同目的工作段，排除恢复与热身。"""
    confirmed = activity.get("confirmed", {})
    if confirmed.get("groups"):
        return None
    parts = confirmed.get("segments") or detail.get("segments")
    if parts:
        work = [s for s in parts if s.get("phase", s.get("role")) == "work"
                and _family(s.get("purpose") or label) == family]
        meters = [s.get("distance_m") for s in work]
        times = [s.get("seconds") if "seconds" in s else (s.get("duration_ms") or 0)/1000 for s in work]
        if work and all(map(_positive, meters + times)):
            return _pace(sum(meters), sum(times))
        return None
    if detail.get("recovery_count") or detail.get("recovery_seconds_range") or (detail.get("work_count") or 0) > 1:
        return None
    if label and _family(label) != family:
        return None
    if not label and family not in ("有氧耐力", "积极恢复"):
        return None
    # 自评百分比没有对应的心率或速度。只用同目的连续跑的均速估距，绝不按百分比缩放。
    if target["unit"] == "percent":
        if label and _continuous(activity):
            return _pace(activity.get("distance_m"), (activity.get("duration_ms") or 0)/1000)
        return None
    # 心率和用力评分有可直接比较的实测值，仍须落在目标区间内。
    metric = activity.get({"bpm": "avg_hr", "rpe": "rpe"}.get(target["unit"]))
    if not _positive(metric) or not target["min"] <= metric <= target["max"] or not _continuous(activity):
        return None
    return _pace(activity.get("distance_m"), (activity.get("duration_ms") or 0)/1000)


def _coros(fitness, family):
    """仅使用对应的完整区间或明确的阈值配速。单边界及比赛预测不能代替配速区间。"""
    for zone in fitness.get("pace_zones") or []:
        name = zone.get("name", "")
        zone_family = _family(name.removesuffix("区"))
        if zone_family != family and not (family == "LT2" and zone_family == "乳酸阈值"):
            continue
        fast, slow = zone.get("fastest_ms_per_km"), zone.get("slowest_ms_per_km")
        if _positive(fast) and _positive(slow) and 60000 <= fast <= slow:
            return "高驰" + name, fast / 1000, slow / 1000
    threshold = fitness.get("threshold_pace_ms_per_km")
    if family in ("LT2", "乳酸阈值") and _positive(threshold) and threshold >= 60000:
        return "高驰阈值配速", threshold / 1000, threshold / 1000
    return None


class PlanPace:
    """一次排课共享一份只读历史。按需查询，局部修改后仍用生成时的同一批数据。"""

    def __init__(self, today, data, key_sessions, findings):
        """today 为运动员当地日期，key_sessions 含核对过的分段，findings 提供有依据的目的。"""
        self.today = date.fromisoformat(today)
        self.activities = data["activities"]
        self.fitness = data["athlete"].get("fitness") or {}
        self.day_counts = Counter(a["date"] for a in self.activities if a["kind"] == "run")
        self.details = {s["id"]: s for s in key_sessions}
        self.labels = {s["id"]: s.get("purpose") for s in findings}
        self.references = {}

    def _ordinary(self, item, target):
        """高驰一般不带主观评分。仅给一般有氧课提供独立连续跑的参考，不能当成同强度实测。"""
        key = item["id"]
        # 有历史评分时沿用上面的评分匹配，避免把已知不匹配的样本放回来。
        if target["unit"] != "percent" and not (target["unit"] == "rpe" and item.get("rpe") is None):
            return None
        if (self.day_counts[item["date"]] != 1
                or item.get("confirmed") or self.labels.get(key) or not _continuous(item)):
            return None
        detail = self.details.get(key, {})
        if (detail.get("segments") or detail.get("recovery_count") or detail.get("recovery_seconds_range")
                or (detail.get("work_count") or 0) > 1):
            return None
        # 剔除配速或心率达到本人已知阈值的记录，降低测试和比赛混入的风险。
        pace = _pace(item.get("distance_m"), (item.get("duration_ms") or 0)/1000)
        threshold = self.fitness.get("threshold_pace_ms_per_km")
        hr = self.fitness.get("threshold_heart_rate_bpm")
        if (pace and _positive(threshold) and pace * 1000 > threshold
                and not (_positive(hr) and (item.get("avg_hr") or 0) >= hr)):
            return pace
        return None

    def _reference(self, family, target):
        """先看近14天，样本不足再补前14天。同一堂只计一次，三堂起取中间一半范围。"""
        samples, ordinary = {}, {}
        fallback = "连续跑参考" if target["unit"] == "percent" else "连续跑参考，未记录用力评分"
        for days in (14, 28):
            for item in self.activities:
                key = item["id"]
                if item["kind"] != "run" or item.get("needs_review") or key in samples:
                    continue
                age = (self.today - date.fromisoformat(item["date"])).days
                if not days - 14 <= age < days:
                    continue
                # 一天有多条无标签记录，可能是单独保存的热身或某一趟，不拿整条均速估距。
                detail = self.details.get(key, {})
                if (self.day_counts[item["date"]] > 1 and not self.labels.get(key)
                        and not item.get("confirmed", {}).get("segments")):
                    continue
                pace = _sample(item, detail, self.labels.get(key), family, target)
                if pace:
                    samples[key] = pace
                elif family == "有氧耐力" and (approx := self._ordinary(item, target)):
                    ordinary[key] = approx
            for group, name in ((samples, "可比跑"), (ordinary, fallback)):
                if len(group) >= 3:
                    fast, _, slow = quantiles(group.values(), n=4, method="inclusive")
                    return f"近{days}天{len(group)}堂{name}", fast, slow
        coros = _coros(self.fitness, family)
        if coros or family != "积极恢复" or target["unit"] not in ("percent", "rpe", "jog"):
            return coros
        # 没有恢复区时，只以本人较慢的连续跑作低可信参考。休息圈可能是走动或定位漂移。
        for days in (14, 28):
            slow = {}
            for item in self.activities:
                age = (self.today - date.fromisoformat(item["date"])).days
                if (item["kind"] == "run" and 0 <= age < days and not item.get("needs_review")
                        and (pace := self._ordinary(item, {"unit": "percent"}))):
                    slow[item["id"]] = pace
            if len(slow) >= 3 and min(slow.values()) < max(slow.values()):
                upper = quantiles(slow.values(), n=4, method="inclusive")[2]
                return f"近{days}天连续跑偏慢四分位，仅粗估，非实测恢复配速", upper, max(slow.values())
        return None

    def _estimate_jog(self, block):
        """仅估算有可算时长、没有距离的慢跑。单次米数区间留给汇总按实际间隔数累加。"""
        reps = block.get("reps_per_set", 1)
        for name, factor in (("between_reps", 1), ("between_sets", reps),
                             ("after_block", reps * block.get("sets", 1))):
            for step in recovery_steps(block.get(name)):
                if step.get("mode") != "jog" or step.get("distance_m") is not None:
                    continue
                seconds, known = recovery_time(step, (block.get("duration_s") or 0) * factor)
                if not known or not seconds:
                    continue
                key = ("积极恢复", "jog")
                if key not in self.references:
                    self.references[key] = self._reference(key[0], {"unit": "jog"})
                if ref := self.references[key]:
                    source, fast, slow = ref
                    step["estimated_m"] = [seconds * 1000 / slow, seconds * 1000 / fast]
                    step["pace_source"] = source

    def apply(self, block, purpose):
        """工作段与慢跑恢复独立估距。按米指定的工作段也可能含计时恢复。"""
        self._estimate_jog(block)
        if block["type"] != "running" or not block.get("duration_s"):
            return
        target = block["target"]
        if target["unit"] == "s_per_km":
            block["pace_source"] = "目标配速"
            return
        if block.get("sprint_purpose"):
            return
        family = _family(block.get("subpurpose") or block.get("purpose") or purpose)
        if not family:
            return
        # 同一份计划的相同目的和强度只扫描一次。缓存随本次任务释放。
        key = (family, target["unit"])
        if target["unit"] != "percent":
            key += (target["min"], target["max"])
        if key not in self.references:
            self.references[key] = self._reference(family, target)
        if ref := self.references[key]:
            source, fast, slow = ref
            if target["unit"] == "percent":
                source += "，仅估距，未按自评百分比换算"
            block["pace_source"] = source
            block["estimated_speed_mps"] = [1000 / slow, 1000 / fast]
