"""根据赛历核对明确事实。训练时机由专业复核判断，程序不指定减量天数。"""

import re
from datetime import date


def race_timing(entries, start, end, events):
    """按当地日历计算各项目最近一场未过比赛距本周首、末日的天数。负值表示已赛过。"""
    dates = {}
    for race in sorted(entries, key=lambda r: r["local_date"]):
        day, event = race["local_date"], race["event_m"]
        if day < start or event not in events or event in dates:
            continue
        dates[event] = [race.get("id"), event, *[(date.fromisoformat(day) - date.fromisoformat(d)).days
                                               for d in (start, end)]]
    return list(dates.values())


def contradiction(text, entries):
    """检查明确的场次、日期和次日关系。重复项目存在任一匹配即不判错。"""
    if not isinstance(text, str) or not text or not entries:
        return None
    by_id = {r["id"]: r for r in entries if r.get("id")}
    compact = re.sub(r"\s+", "", text)
    for key, meters in re.findall(r"(?<![A-Za-z0-9])(E[0-9]+)(?:\s+|[的·：:]\s*)([0-9]{3,5})\s*米", text):
        if key in by_id and by_id[key]["event_m"] != int(meters):
            return f"{key} 对应 {by_id[key]['event_m']} 米，请按赛历核对"
    # 只识别明确指向两场比赛的表达，训练中两个不同距离的工作段不作赛历事实。
    races = {}
    for entry in entries:
        races.setdefault(entry["event_m"], set()).add(date.fromisoformat(entry["local_date"]))
    for a, b in re.findall(r"(\d{3,5})米(?:比赛)?(?:与|和|后|、|，)?(?:次日|第二天)(?:的|参加|进行|是)?(\d{3,5})米", compact):
        first, second = races.get(int(a)), races.get(int(b))
        if first and second and not any((y-x).days == 1 for x in first for y in second):
            return f"赛历中没有 {a} 米次日比 {b} 米的安排"
    for month, day, event in re.findall(r"(\d{1,2})月(\d{1,2})日(?:的|参加|进行)?(\d{3,5})米(?:比赛|决赛|预赛)", compact):
        if int(event) in races and not any((d.month, d.day) == (int(month), int(day)) for d in races[int(event)]):
            return f"{event} 米比赛日期与赛历不符"
    return None


def phase_error(text, entries, start, end):
    """只核对明确的本段起止、含首尾天数和赛事间隔，不把教材课例的天数当作计划。"""
    if not isinstance(text, str):
        return None
    if error := contradiction(text, entries):
        return error
    compact = re.sub(r"\s+", "", text)
    if start and end and start <= end:
        days = (end - start).days + 1
        for count in re.findall(r"本(?:阶段|段)(?:为期|持续|共计|共|合计)(\d{1,5})天", compact):
            if int(count) != days:
                return f"本阶段含首尾为 {days} 天，请重新核对阶段说明"
    for boundary, day in (("开始|起始", start), ("结束|截止|终止", end)):
        if day:
            for stated in re.findall(rf"本(?:阶段|段)(?:{boundary})(?:日期|日)?(?:为|于|到)?(\d{{4}}-\d{{2}}-\d{{2}})", compact):
                if stated != day.isoformat():
                    return f"请按赛历核对本段{boundary.split('|')[0]}日 {day}"
    # 项目可能有多轮比赛。只有所有日期组合都不符合时才判定间隔冲突。
    for a, gap, b in re.findall(r"(\d{3,5})米比赛[^。？；]{0,12}?(\d{1,5})(?:天|日)后(?:接续的|的|参加的|进行的)?(\d{3,5})米", compact):
        first = [date.fromisoformat(r["local_date"]) for r in entries if r["event_m"] == int(a)]
        second = [date.fromisoformat(r["local_date"]) for r in entries if r["event_m"] == int(b)]
        if first and second and not any((y-x).days == int(gap) for x in first for y in second):
            return f"{a} 米与 {b} 米比赛间隔与赛历不符"
    dates = {r["id"]: date.fromisoformat(r["local_date"]) for r in entries if r.get("id")}
    for a, b, gap in re.findall(r"(E\d+)(?:赛后)?(?:至|到|与)(E\d+)(?:相隔|间隔|有|共)(\d{1,5})天", compact):
        if a in dates and b in dates:
            actual = (dates[b] - dates[a]).days
            if int(gap) != actual:
                return f"赛历中 {a} 到 {b} 间隔 {actual} 天"
    return None


def checked_notes(notes, entries):
    """缺口说明写反赛序时保留不确定性，直接用登记的时间顺序展示，避免整份计划重生成。"""
    result = []
    for note in notes:
        if contradiction(note, entries):
            order = "、".join(f"{r['local_date']} {r['event_m']} 米" for r in sorted(entries, key=lambda r: r["local_date"]))
            note = "比赛衔接说明与登记信息不一致，仍需复核。实际赛历为 " + order
        if note not in result:
            result.append(note)
    return result


def administrative(purpose):
    """只标明管理行为，保留恢复跑、测试、训练中监测心率等实际练习。"""
    return bool(re.search("补记|补录|填写|打卡|恢复监测|监测恢复|记录训练|训练记录|训练日志", purpose)
                and not re.search("跑|跳|力量|拉伸|步行|骑行|游泳|练习|测试|训练中", purpose))


def stage_checks(week, entries, previous=None):
    """把减量时机、重点日变化交给独立复核。只报告事实，不把任意增减判成错误。"""
    facts = {}
    if "减量" in week["objective"] + week.get("basis", "") and week.get("end"):
        facts["taper_race_days"] = race_timing(entries, week["start"], week["end"], week["events_m"])
    if previous and previous["hard_days"] != week["hard_days"]:
        facts["hard_day_change"] = [previous["hard_days"], week["hard_days"]]
    if week.get("max_hard_days") is not None and week["hard_days"] > week["max_hard_days"]:
        facts["spaced_hard_days"] = week["max_hard_days"]
    return facts


def week_error(text, window, entries):
    """检查明确的本周比赛断言和周初倒计时。比赛周前的减量本身不构成错误。"""
    error = contradiction(text, entries)
    if error:
        return error
    if "competitions" in window and not window["competitions"] and re.search(
            r"本周(?:是|为|进入)比赛周|本周(?:将|要)?(?:参加|完成|进行)\s*(?:E\d+\s*)?\d+\s*米比赛", text):
        return "本周没有比赛，请按 race_days 和阶段目标说明安排"
    for key, days in re.findall(r"(?:周初|本周首日)距(?:离)?\s*(E\d+)\s*(?:还有|仅剩|还剩)?\s*(\d+)\s*天", text):
        for race, _, actual, _ in window.get("race_days", []):
            if race == key and actual != int(days):
                return f"本周首日距 {key} 为 {actual} 天，请按赛历核对"
    return None
