"""读写本机训练建议开关。手动操作和问答触发的暂停共用同一套事务规则。"""

import json

from racecoach.storage.database import Connection, connect, ensure_local_profile
from racecoach.storage.sync_jobs import digest, encode, now_utc, stamp


class ChatConflict(ValueError):
    """提交内容、授权版本或待确认的选项已经变化，页面应重新确认。"""


def safety(db: Connection) -> dict:
    """尚未建档时使用与初始化一致的状态。每次实际切换都增加版本。"""
    row = db.execute("SELECT safety_state,safety_epoch FROM profile WHERE id=1").fetchone()
    return {"safety_state": row[0], "epoch": row[1]} if row else {"safety_state": "clear", "epoch": 0}


def set_safety(db: Connection, state: str, epoch: int, key: str, request_id: str, *, automatic=False) -> dict:
    """在调用者的写事务中校验旧版本、切换状态并记操作。自动处理只能暂停。"""
    if state not in {"clear", "paused"} or (automatic and state != "paused"):
        raise ValueError("无效的安全操作")
    scope = "profile:1/chat-pause" if automatic else "profile:1/safety"
    fingerprint = digest([state, epoch])
    prior = db.execute("SELECT request_hash,result_json FROM operation WHERE scope=%s AND operation_key=%s",
                       (scope, key)).fetchone()
    if prior:
        if prior[0] != fingerprint:
            raise ChatConflict("提交编号已用于其他操作，请刷新。")
        return json.loads(prior[1])
    ensure_local_profile(db)
    current = safety(db)
    if current["epoch"] != epoch:
        raise ChatConflict("训练建议状态已改变，请刷新后重新确认。")
    if current["safety_state"] != state:
        db.execute("""UPDATE profile SET safety_state=%s, safety_epoch=safety_epoch+1,
                      version=version+1 WHERE id=1""", (state,))
    result = safety(db)
    db.execute("""INSERT INTO operation(scope,operation_key,profile_id,request_id,action,
                  request_hash,created_at,job_id,result_json) VALUES (%s,%s,1,%s,%s,%s,%s,%s,%s)""",
               (scope, key, request_id, "pause" if state == "paused" else "resume",
                fingerprint, stamp(now_utc()), key if automatic else None, encode(result)))
    return result


def manual_safety(db_path, state: str, epoch: int, key: str, request_id: str) -> dict:
    """由本机界面明确确认暂停或解除。无需读取模型配置或调用外部服务。"""
    with connect(db_path) as db:
        db.begin_write()
        return set_safety(db, state, epoch, key, request_id)
