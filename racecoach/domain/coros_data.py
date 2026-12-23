"""把高驰返回的文本或结构化记录转换成项目使用的米和毫秒。"""

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Literal
from zoneinfo import ZoneInfo

CLOCK = r"\d{1,3}(?::[0-5]\d){1,2}"
NUMBER = r"\d+(?:\.\d+)?"
DAY = r"\d{4}-\d{2}-\d{2}"
# 高驰的文本摘要用编号、标题和日期标识一堂活动，正文按相邻标题切开。
ACTIVITY_TITLE = re.compile(
    rf"(?<![\d.:])(?P<number>\d{{1,3}})[.)]\s+(?P<title>[^|:]{{1,160}}?)\s+[—–-]\s+(?P<day>{DAY})",
    re.IGNORECASE,
)
EVENT = re.compile(r"(?<![\w.])(?P<event>half marathon|(?:full )?marathon|10\s*k(?:m)?|5\s*k(?:m)?|半程马拉松|全程马拉松|10\s*公里|5\s*公里)(?!\w)", re.I)
DISTANCES = {
    "5k": 5000, "5km": 5000, "5公里": 5000, "10k": 10000, "10km": 10000, "10公里": 10000,
    "half marathon": 21097.5, "半程马拉松": 21097.5,
    "marathon": 42195, "full marathon": 42195, "全程马拉松": 42195,
}
ActivityKind = Literal["run", "cycling", "swimming", "strength", "technique", "conditioning", "other"]


class CorosFormatError(ValueError):
    """高驰返回了可读请求结果，但活动或指标的格式无法核对。"""


@dataclass
class ActivityPage:
    """保存一批活动的条数、可确定编号的记录、缺编号的记录和是否疑似还有数据。"""
    count: int
    records: list[dict]
    unidentified: list[dict]
    more: bool = False


def text_content(result: dict) -> str:
    """提取高驰响应中的文本段，统一转义换行和部分格式标记。"""
    words = [part["text"] for part in (result.get("content") or [])
             if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)]
    # 某些站点把多行格式压成一行。统一去除 Markdown 标记。
    return "\n".join(words).replace(r"\n", "\n").replace("**", "").replace(chr(96), "").strip()


def structured_content(result: dict):
    """优先返回独立的结构化字段，其次尝试读文本中直接包含的 JSON。"""
    supplied = result.get("structuredContent")
    if isinstance(supplied, (dict, list)):
        return supplied
    text = text_content(result)
    if text.startswith(("{", "[")):
        try:
            return json.loads(text)
        except ValueError:
            pass
    return None


def first_match(pattern: str, text: str) -> str | None:
    """按给定表达式查找字段，返回第一次命中的第一个捕获组。"""
    match = re.search(pattern, text, flags=re.IGNORECASE)
    return match.group(1) if match else None


def as_number(value, scale=1) -> int | None:
    """将可核对的非负数按比例转成整数，缺失或越界时返回 None。"""
    try:
        number = Decimal(str(value))
        if not number.is_finite() or not 0 <= number <= 10**12:
            return None
        return round(number * Decimal(str(scale)))
    except (InvalidOperation, ValueError):
        return None


def clock_ms(value: str | None) -> int | None:
    """把分秒或时分秒换成毫秒，零或格式无效时返回 None。"""
    if not isinstance(value, str) or not re.fullmatch(CLOCK, value):
        return None
    duration = 0
    for part in value.split(":"):
        duration = duration * 60 + int(part)
    return duration * 1000 or None


def pace_ms(text: str, *, explicit_label: bool = False) -> int | None:
    """把明确标注每公里或每英里的配速换成每公里毫秒数。"""
    match = re.search(rf"({CLOCK})\s*(?:min\s*)?/\s*(km|mi)\b", text, re.I)
    if match:
        value = clock_ms(match[1])
        return round(value / 1.609344) if value and match[2].lower() == "mi" else value
    # 没有距离单位时，不能把每英里配速当成每公里。
    if explicit_label and "每公里" in text:
        return clock_ms(first_match(rf"({CLOCK})", text))
    return None


def _kind(title: str) -> ActivityKind:
    """用高驰活动名称匹配站内运动类型，识别不到的归入其他运动。"""
    for kind, pattern in (
        ("run", r"跑步|\brun(?:ning)?\b"),
        ("cycling", r"骑行|\b(?:bik(?:e|ing)|cycl(?:e|ing))\b"),
        ("swimming", r"游泳|\bswim(?:ming)?\b"),
        ("strength", r"力量|\bstrength\b"),
        ("technique", r"技术|\btechnique\b"),
        ("conditioning", r"体能|\bconditioning\b"),
    ):
        if re.search(pattern, title, re.I):
            return kind
    return "other"


def _start(value, zone: ZoneInfo) -> str | None:
    """接受时间戳或日期时间文本，返回 UTC 时间。无法确认时刻时留空。"""
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    text = str(value).strip()
    try:
        if re.fullmatch(r"\d{10}|\d{13}", text):
            instant = datetime.fromtimestamp(int(text) / (1000 if len(text) == 13 else 1), timezone.utc)
        elif re.match(rf"^{DAY}[T ]\d{{2}}:\d{{2}}", text):
            instant = datetime.fromisoformat(text)
            if not instant.tzinfo:
                # 没有时区的时间使用本地档案时区。夏令时可能有两种解释时留空。
                local = instant.replace(tzinfo=zone)
                if local.utcoffset() != instant.replace(tzinfo=zone, fold=1).utcoffset():
                    return None
                instant = local
        else:
            return None
        return instant.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError, OSError):
        return None


def _record(info: dict, zone: ZoneInfo) -> dict:
    """把一条活动整理成统一字段，日期需要可核实，缺失的来源编号留空。"""
    title = info.get("name") or ""
    day = info.get("date") or ""
    starts = _start(info.get("start"), zone)
    ends = _start(info.get("end"), zone)
    if starts and ends and ends < starts:
        ends = None
    if starts:
        start_day = datetime.fromisoformat(starts).astimezone(zone).date().isoformat()
        local = start_day
    else:
        try:
            local = date.fromisoformat(day).isoformat()
        except (ValueError, TypeError):
            raise CorosFormatError("活动缺少可以核实的日期。") from None
    external = info.get("id")
    if not isinstance(external, (str, int)) or isinstance(external, bool) or not str(external).strip():
        external = None
    return {
        "external_id": str(external) if external is not None else None,
        "timezone": zone.key, "local_date": local, "starts_at": starts, "ends_at": ends,
        "duration_ms": info.get("duration_ms") or None, "distance_m": info.get("distance_m"),
        "data": {
            "schema_version": 1, "kind": _kind(str(title)), "sport_name": str(title)[:160],
            "sport_type": as_number(info.get("sport_type")), "coros_training_load": info.get("load"),
            "average_pace_ms_per_km": info.get("pace_ms"),
            **({"coros_reported_date": day} if isinstance(day, str) and re.fullmatch(DAY, day) and day != local else {}),
        },
    }


def _text_timestamp(block: str, boundary: str) -> str | None:
    """优先读高驰 Unix 时间戳，也接受旧响应中的日期时间文本。"""
    return first_match(rf"\b{boundary}\s*time(?:\s*stamp)?\s*[:=：]\s*[\"']?"
                       rf"({DAY}[T ]\d{{2}}:\d{{2}}(?::\d{{2}})?(?:\.\d+)?(?:Z|[+-]\d{{2}}:\d{{2}})?|\d{{13}}\b|\d{{10}}\b)", block)


def _text_activity(block: str, title: str, day: str) -> dict:
    """从一条文本活动中提取名称、编号与度量，只按标明的单位换算。"""
    distance = re.search(rf"\bdistance\s*[:：]\s*({NUMBER})\s*(km|mi|m)\b", block, re.I)
    units = {"km": 1000, "mi": 1609.344, "m": 1}
    average = first_match(r"\baverage pace\s*[:：]\s*([^|\r\n;]+)", block) or ""
    return {
        "id": first_match(r'\blabel\s*id\s*[:=：]\s*["\']?([\w-]+)', block),
        "name": title.strip(), "date": day,
        "sport_type": first_match(r"\bsport\s*type\s*[:=：]\s*(\d+)", block),
        "start": _text_timestamp(block, "start"), "end": _text_timestamp(block, "end"),
        "duration_ms": clock_ms(first_match(rf"\bduration\s*[:：]\s*({CLOCK})", block)),
        "distance_m": as_number(distance[1], units[distance[2].lower()]) if distance else None,
        "pace_ms": pace_ms(average),
        "load": as_number(first_match(r"\b(?:training|activity) load\s*[:：]\s*(\d+)", block)),
    }


def activity_page(result: dict, zone: ZoneInfo) -> ActivityPage:
    """解析活动列表并核对条数和编号，分开返回可入库活动与待核对记录。"""
    payload = structured_content(result)
    text = text_content(result)
    rows = payload if isinstance(payload, list) else None
    metadata = payload if isinstance(payload, dict) else {}
    for key in ("records", "activities", "list"):
        if isinstance(metadata.get(key), list):
            rows = metadata[key]
            break
    if rows is not None:
        if any(not isinstance(row, dict) for row in rows):
            raise CorosFormatError("活动列表中含无法识别的记录。")
        infos = [{
            "id": row.get("labelId") or row.get("activityId"),
            "name": row.get("sportName") or row.get("name"), "date": row.get("date"),
            "sport_type": row.get("sportType"), "start": row.get("startTimestamp") or row.get("startTime"),
            "end": row.get("endTimestamp") or row.get("endTime"),
            "duration_ms": as_number(row.get("durationMs")) or as_number(row.get("durationSeconds"), 1000),
            "distance_m": as_number(row.get("distanceMeters")) if "distanceMeters" in row else as_number(row.get("distanceKm"), 1000),
            "pace_ms": as_number(row.get("averagePaceSecondsPerKm"), 1000),
            "load": as_number(row.get("trainingLoad")),
        } for row in rows]
        total = as_number(metadata.get("total"))
        more = bool(metadata.get("nextCursor") or metadata.get("hasMore") or (total is not None and total > len(rows)))
    else:
        total = as_number(first_match(r"\((\d+)\s+records?\)", text))
        if total == 0 or re.search(r"\bno (?:matching |sport )?(?:activities|records)\b|没有(?:找到)?(?:运动|活动|训练)记录", text, re.I):
            return ActivityPage(0, [], [])
        matches = list(ACTIVITY_TITLE.finditer(text))
        if total is None or total != len(matches):
            raise CorosFormatError("无法核对高驰活动的条数或记录边界。上次同步位置已保留。")
        infos = [_text_activity(text[match.end():matches[i+1].start() if i+1 < len(matches) else len(text)],
                                match["title"], match["day"]) for i, match in enumerate(matches)]
        more = False
    # 缺高驰编号的记录无法安全去重，保留给待核对流程。
    converted = [_record(info, zone) for info in infos]
    known = [item for item in converted if item["external_id"] is not None]
    unknown = [item for item in converted if item["external_id"] is None]
    if len({item["external_id"] for item in known}) != len(known):
        raise CorosFormatError("高驰同一批次返回了重复的活动编号，暂未推进同步位置。")
    return ActivityPage(len(converted), known, unknown, more)


ACTIVITY_METRICS = {
    "average_heart_rate_bpm": (("averageHeartRate", "avgHeartRate", "avgHr"), r"(?:average|avg) (?:heart rate|hr)"),
    "max_heart_rate_bpm": (("maximumHeartRate", "maxHeartRate", "maxHr"), r"(?:maximum|max) (?:heart rate|hr)"),
    "average_cadence": (("averageCadence", "avgCadence"), r"(?:average|avg) cadence"),
    "elevation_gain_m": (("elevationGain", "elevGain"), r"(?:elevation gain(?:\s*/\s*loss)?|total ascent)"),
    "average_power_w": (("averagePower", "avgPower"), r"(?:average|avg) power"),
}


def detail_data(result: dict) -> tuple[dict, bool]:
    """提取整次活动的可用指标，另返回活动是否已经结束。"""
    data = structured_content(result)
    text = text_content(result)
    if not data and _blank(text.strip('"')):
        raise CorosFormatError("高驰未返回可识别的活动指标。")
    if not isinstance(data, dict):
        data = {}
    values = {}
    for field, (names, label) in {
        **ACTIVITY_METRICS, "coros_training_load": (("trainingLoad",), r"training load"),
    }.items():
        raw = next((data[name] for name in names if data.get(name) is not None), None)
        value = as_number(raw if raw is not None else first_match(rf"\b{label}\s*[:：]\s*({NUMBER})", text))
        if value is not None and value >= 0 and ("heart_rate" not in field or value > 0):
            values[field] = value
    status = str(data.get("status") or data.get("activityStatus") or "").lower()
    return values, not ("in progress" in status or "in_progress" in status
                        or re.search(r"status\s*[:：]\s*in progress", text, re.I))


def parse_laps(result: dict) -> list[list[dict]] | None:
    """保留高驰每套分圈的分组，将距离和用时换成米和毫秒。未知用途留空。"""
    data = structured_content(result)
    groups = data.get("lapGroups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return None
    parsed_groups = []
    for group_no, group in enumerate(groups, 1):
        if not isinstance(group, dict) or not isinstance(group.get("laps"), list):
            return None
        segments = []
        for lap in group["laps"]:
            if not isinstance(lap, dict) or "lapIndex" not in lap:
                return None
            # 高驰分圈的 distance 为厘米、time 为秒。高驰未注明用途的分圈留空。
            segments.append({
                "segment_id": f"coros-{group_no}-{lap['lapIndex']}", "source": "coros_lap", "phase": None,
                "distance_m": as_number(lap.get("distance"), 0.01),
                "duration_ms": as_number(lap.get("time"), 1000),
                **{field: parsed for field, raw, scale in (
                    ("cumulative_duration_ms", "totalLength", 1000), ("average_pace_ms_per_km", "avgPace", 1000),
                    ("average_heart_rate_bpm", "avgHr", 1), ("max_heart_rate_bpm", "maxHr", 1),
                    ("average_cadence", "avgCadence", 1), ("average_stride_length_cm", "avgStrideLength", 1),
                    ("elevation_gain_m", "elevGain", 1), ("average_power_w", "avgPower", 1),
                ) if (parsed := as_number(lap.get(raw), scale)) is not None and parsed > 0},
            })
        if segments:
            parsed_groups.append(segments)
    return distinct_laps(parsed_groups)


def distinct_laps(groups: list[list[dict]]) -> list[list[dict]]:
    """去掉内容相同的分圈方案。保留第一套圈编号，避免已确认引用失效。"""
    unique: list[list[dict]] = []
    for group in groups:
        if not group or not all(isinstance(lap, dict) for lap in group):
            continue
        # 支持旧库的分圈格式。额外指标缺失不构成冲突，实际数值不同则保留两套给用户核对。
        for existing in unique:
            if len(existing) == len(group) and all(
                all(a.get(key) == b.get(key) for key in ("distance_m", "duration_ms", "phase"))
                and all(a[key] == b[key] for key in (a.keys() & b.keys()) - {"segment_id"}
                        if a[key] is not None and b[key] is not None)
                for a, b in zip(existing, group)
            ):
                for a, b in zip(existing, group):
                    a.update({key: value for key, value in b.items() if value is not None and a.get(key) is None})
                break
        else:
            unique.append([dict(lap) for lap in group])
    return unique


def select_laps(groups: list[list[dict]], distance_m: int | None) -> list[dict] | None:
    """单套分圈直接返回。多套分圈时，仅采用能唯一对上活动距离的一套。"""
    groups = distinct_laps(groups)
    if len(groups) == 1:
        return groups[0]
    if len(groups) < 2 or not distance_m:
        return None
    # 高驰可返回多套分圈。只有一组能与活动总距离对上时，才把它当成正式分圈。
    candidates = [group for group in groups
                  if all(row["distance_m"] is not None for row in group)
                  and abs(sum(row["distance_m"] for row in group) - distance_m) <= max(10, distance_m * 0.01)]
    return candidates[0] if len(candidates) == 1 else None


def _blank(text: str) -> bool:
    """识别空白或高驰明确说暂无数据的简短响应。"""
    return bool(re.fullmatch(
        r"(?:[\s#-]*|(?:[^:\n]{1,80}:\s*)?(?:no (?:available |recent )?data|暂无(?:数据|记录))(?:[.!。])?)",
        text, re.I,
    ))


def _prediction(distance: float, finish_ms: int, provider_pace: int | None) -> dict:
    """保存预测距离和完赛毫秒数，并标出配速来自高驰还是根据时间换算。"""
    return {"distance_m": distance, "time_ms": finish_ms,
            "pace_ms_per_km": provider_pace or round(finish_ms * 1000 / distance),
            "pace_source": "coros" if provider_pace else "derived_from_time_and_distance"}


def _decimal_metric(value) -> float | None:
    """将有效数值按三位小数精度整理，缺项时返回 None。"""
    scaled = as_number(value, 1000)
    return scaled / 1000 if scaled is not None else None


def _text_paces(text, output):
    """只保存高驰明确给出单位和上下界的配速区间，缺少区间时不从比赛预测反推。"""
    labels = {"积极恢复区": r"zone\s*1\b|\brecovery(?: zone)?\b|积极恢复区",
              "有氧耐力区": r"\baerobic endurance\b|有氧耐力区",
              "乳酸阈值区": r"\blactate threshold zone\b|乳酸阈值区"}
    for name, pattern in labels.items():
        zone = first_match(rf"(?:{pattern})[^:\n|]{{0,25}}[:：]\s*([^\n|;]{{1,65}})", text) or ""
        units = {unit.lower() for unit in re.findall(r"/\s*(km|mi)\b", zone, re.I)}
        clocks = re.findall(CLOCK, zone)
        if len(units) != 1 or len(clocks) != 2:
            continue
        unit = units.pop()
        first, last = (pace_ms(f"{value}/{unit}") for value in clocks)
        if not first or not last:
            continue
        fastest, slowest = sorted((first, last))
        if name == "积极恢复区":
            output["recovery_pace_fastest_ms_per_km"] = fastest
        if re.search(rf"{CLOCK}\s*(?:min\s*)?(?:/\s*(?:km|mi))?\s*(?:[-–—~～]|至|\bto\b)\s*{CLOCK}", zone, re.I):
            output.setdefault("pace_zones", []).append({
                "name": name, "fastest_ms_per_km": fastest, "slowest_ms_per_km": slowest,
            })


def fitness_data(result: dict) -> dict | None:
    """整理体能评估、阈值、恢复配速及各距离预测，保留来源字段供核对。"""
    data = structured_content(result)
    text = text_content(result)
    if _blank(text) and not data:
        return None
    output = {"schema_version": 1, "provider": "coros", "predictions": [], "running_level": None,
              "vo2max": None, "threshold_heart_rate_bpm": None,
              "threshold_pace_ms_per_km": None, "recovery_pace_fastest_ms_per_km": None}
    if isinstance(data, dict):
        output["running_level"] = _decimal_metric(data.get("runningLevel"))
        output["vo2max"] = _decimal_metric(data.get("vo2max"))
        output["threshold_heart_rate_bpm"] = as_number(data.get("thresholdHeartRate"))
        output["threshold_pace_ms_per_km"] = as_number(data.get("thresholdPaceSecondsPerKm"), 1000)
        output["recovery_pace_fastest_ms_per_km"] = as_number(data.get("recoveryFastestSecondsPerKm"), 1000)
        zones = data.get("paceZones")
        for zone in zones if isinstance(zones, list) else []:
            if not isinstance(zone, dict) or not isinstance(zone.get("name"), str):
                continue
            fast = as_number(zone.get("fastestSecondsPerKm"), 1000)
            slow = as_number(zone.get("slowestSecondsPerKm"), 1000)
            name = zone["name"].strip()
            name = {"aerobic endurance": "有氧耐力区", "recovery": "积极恢复区",
                    "lactate threshold": "乳酸阈值区"}.get(name.lower(), name)
            if name and fast and slow and fast <= slow:
                output.setdefault("pace_zones", []).append({
                    "name": name, "fastest_ms_per_km": fast, "slowest_ms_per_km": slow,
                })
                if name == "积极恢复区":
                    output["recovery_pace_fastest_ms_per_km"] = fast
        for row in data.get("racePredictions") or []:
            if not isinstance(row, dict):
                continue
            distance = _decimal_metric(row.get("distanceMeters"))
            elapsed = as_number(row.get("timeSeconds"), 1000)
            if distance and elapsed:
                output["predictions"].append(_prediction(distance, elapsed,
                                                          as_number(row.get("paceSecondsPerKm"), 1000)))
        output["source_data"] = data
    elif text:
        output["running_level"] = _decimal_metric(first_match(rf"\brunning (?:level|fitness)\s*[:：]\s*({NUMBER})", text))
        output["vo2max"] = _decimal_metric(first_match(rf"\bVO2\s*max\s*[:：]\s*({NUMBER})", text))
        output["threshold_heart_rate_bpm"] = as_number(first_match(r"\bthreshold (?:heart rate|HR)\s*[:：]\s*(\d+)", text))
        threshold = first_match(r"\bthreshold pace\b\s*[:：=\s]+([^\n|;]{1,30})", text) or ""
        output["threshold_pace_ms_per_km"] = pace_ms(threshold, explicit_label=True)
        _text_paces(text, output)
        matches = list(EVENT.finditer(text))
        for index, event in enumerate(matches):
            following = text[event.end():matches[index+1].start() if index+1 < len(matches) else len(text)][:85]
            # 项目标签后的第一段不带 /km 或 /mi 的时间是完赛预测。
            elapsed = clock_ms(first_match(rf"(?<![\d:])({CLOCK})(?!\d|:)(?!\s*(?:min\s*)?/)", following))
            name = event["event"].lower()
            name = re.sub(r"\s+", "", name) if re.match(r"\d", name) else name
            if elapsed:
                output["predictions"].append(_prediction(DISTANCES[name], elapsed, pace_ms(following)))
        output["source_text"] = text
    else:
        raise CorosFormatError("高驰的体能评估格式无法识别。")
    # 同一距离如果在摘要中重复出现，只保留第一次可解析的预测。
    predictions = {}
    for prediction in output["predictions"]:
        predictions.setdefault(prediction["distance_m"], prediction)
    output["predictions"] = list(predictions.values())
    return output


def training_load_data(result: dict) -> dict | None:
    """整理高驰近七天的负荷评估，各项分别保存，未提供的字段留空。"""
    data = structured_content(result)
    text = text_content(result)
    if _blank(text) and not data:
        return None
    output = {"schema_version": 1, "provider": "coros", "days": 7,
              "training_load": None, "load_impact": None, "base_fitness": None, "fatigue": None,
              "short_term_load": None, "long_term_load": None, "load_ratio": None}
    if isinstance(data, dict):
        keys = {"training_load": "trainingLoad", "load_impact": "loadImpact", "base_fitness": "baseFitness",
                "fatigue": "fatigue", "short_term_load": "shortTermLoad", "long_term_load": "longTermLoad"}
        output.update({key: as_number(data.get(label)) for key, label in keys.items()})
        output["load_ratio"] = _decimal_metric(data.get("loadRatio"))
        output["source_data"] = data
    elif text:
        # 总量只匹配独立字段。短期或长期负荷中也含有 load，须分别识别。
        patterns = {
            "training_load": r"(?:^|[|;\n])\s*(?:total\s+)?(?:training\s+)?load(?:\s+score)?",
            "load_impact": r"\bload impact", "base_fitness": r"\bbase fitness", "fatigue": r"\bfatigue",
            "short_term_load": r"\bshort.term(?: training)? load",
            "long_term_load": r"\blong.term(?: training)? load",
        }
        # EvoLab 会返回多天，顺序可能变化。各指标只取最新一天，不能拿前一天补缺。
        days = list(re.finditer(rf"(?m)^[ \t]*({DAY})[ \t]*\r?$", text))
        current = text
        if days:
            index = max(range(len(days)), key=lambda i: days[i][1])
            end = days[index + 1].start() if index + 1 < len(days) else len(text)
            current = text[days[index].end():end]
            output["observed_date"] = days[index][1]
        for key, pattern in patterns.items():
            output[key] = as_number(first_match(rf"{pattern}\s*[:：]\s*({NUMBER})", current))
        output["load_ratio"] = _decimal_metric(first_match(rf"\b(?:training\s+load\s+|load\s+)?ratio\s*[:：]\s*({NUMBER})", current))
        output["source_text"] = text
    else:
        raise CorosFormatError("高驰的训练负荷格式无法识别。")
    return output
