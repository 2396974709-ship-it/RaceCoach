"""档案列与页面字段的转换。在线保存、旧库升级和一次性导入共用。"""

import json

from racecoach.domain.profile import ProfileData, Record
from racecoach.storage.database import Connection, Row
from racecoach.storage.sync_jobs import digest, encode

# 字段顺序仅用于构造固定 SQL，不接收用户传入的列名。
COLUMNS = ("type", "category", "measured_on", "distance_m", "time_ms", "source",
           "start_type", "timing", "exercise_key", "weight_g", "content_hash")


def details(row: Row | None) -> dict:
    """还原三个固定栏目。布尔列区分 0、1 和尚未选择。"""
    if not row:
        return ProfileData().model_dump(mode="json", by_alias=True, exclude={"references"})
    slots = json.loads(row["availability_json"] or "{}")
    return {
        "personal": {key: row[key] for key in ("sex", "birth_year", "height_cm", "weight_g")},
        "training": {"experience_months": row["experience_months"], "status": row["training_status"],
                     **{k: row[k] if k in row.keys() else None for k in ("recent_stage", "stage_duration")},
                     "returned_on": row["returned_on"]},
        "preferences": {"availability": slots.get("availability", []), "days_off": slots.get("days_off", []),
                        "venues": json.loads(row["venues_json"] or "[]"), "max_days": row["max_training_days"],
                        "allow_double": None if row["allow_double"] is None else bool(row["allow_double"]),
                        "easy_pace_ms_per_km": row["easy_pace_ms_per_km"]},
    }


def write_details(db: Connection, data: ProfileData) -> None:
    """只更新可编辑字段，保留高驰原始资料、安全状态和归属信息。"""
    p, t, prefs = data.personal, data.training, data.preferences
    slots = prefs.model_dump(by_alias=True, include={"availability", "days_off"})
    db.execute("""UPDATE profile SET sex=%s,birth_year=%s,height_cm=%s,weight_g=%s,
        experience_months=%s,training_status=%s,returned_on=%s,allow_double=%s,max_training_days=%s,
        easy_pace_ms_per_km=%s,availability_json=%s,venues_json=%s WHERE id=1""",
        (p.sex, p.birth_year, p.height_cm, p.weight_g, t.experience_months, t.status, t.returned_on,
         prefs.allow_double, prefs.max_days, prefs.easy_pace_ms_per_km, encode(slots), encode(prefs.venues)))


def read_records(db: Connection) -> tuple[list[dict], dict[str, int]]:
    """按登记顺序还原旧版页面的数据结构，版本单独返回以兼容旧表单。"""
    records, versions = [], {}
    for row in db.execute("SELECT * FROM athlete_reference WHERE profile_id=1 ORDER BY entry_order"):
        item = {k: row[k] for k in ("id", "type", "measured_on")}
        if row["type"] == "race_time":
            item.update(category=row["category"], distance_m=float(row["distance_m"]), time_ms=row["time_ms"],
                        source=row["source"], start=row["start_type"], timing=row["timing"])
        else:
            item.update(exercise_key=row["exercise_key"], weight_g=row["weight_g"])
        records.append(item)
        versions[row["id"]] = row["version"]
    return records, versions


def write_record(db: Connection, record: Record, *, update: bool = False) -> None:
    """写一条成绩。哈希排除编号，防止同一内容换编号重复保存。调用方先在写锁内校验版本。"""
    fields = record.model_dump(mode="json", exclude={"id"})
    fields["content_hash"] = digest(fields)
    fields["start_type"] = fields.pop("start", None)
    values = tuple(fields.get(k) for k in COLUMNS) + (str(record.id),)
    if update:
        assignments = ",".join(k + "=%s" for k in COLUMNS)
        db.execute(f"UPDATE athlete_reference SET {assignments},version=version+1 WHERE profile_id=1 AND id=%s", values)
    else:
        marks = ",".join(["%s"] * len(values))
        db.execute(f"INSERT INTO athlete_reference ({','.join(COLUMNS)},id,profile_id) VALUES ({marks},1)", values)


def copy_legacy_profile(db: Connection, raw: dict, *, verify_only: bool = False) -> None:
    """升级或导入时逐项比对。中断后只核对已提交的结果，绝不再次写入。"""
    if raw.keys() - ProfileData.model_fields.keys() - {"schema_version", "coros_profile"}:
        raise ValueError("旧档案包含未识别的栏目，已停止升级，请先核对。")
    data = ProfileData.model_validate_json(encode({k: raw[k] for k in ProfileData.model_fields if k in raw}))
    snapshot = raw.get("coros_profile")
    if not verify_only:
        write_details(db, data)
        db.execute("UPDATE profile SET coros_profile_json=%s WHERE id=1",
                   (None if snapshot is None else encode(snapshot),))
        for record in data.references:
            write_record(db, record)
    row = db.execute("SELECT * FROM profile WHERE id=1").fetchone()
    converted = dict(details(row), references=read_records(db)[0])
    if (converted != data.model_dump(mode="json", by_alias=True)
            or json.loads(row["coros_profile_json"] or "null") != snapshot):
        raise ValueError("档案转换前后不一致，已停止升级。")
