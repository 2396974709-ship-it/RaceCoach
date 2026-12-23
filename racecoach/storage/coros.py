"""保存当前高驰连接及本次授权读取的基础资料。"""

import json
from pathlib import Path

from racecoach.storage.database import connect, ensure_local_profile


def read_connection(db_path: Path) -> dict | None:
    """联查当前档案和高驰绑定，返回账号标识、凭据引用、签发方与本地时区。"""
    with connect(db_path) as db:
        row = db.execute("""
            SELECT c.credential_ref, c.connected_at, JSON_VALUE(p.coros_profile_json, '$.issuer'),
                   c.account_ref, p.timezone
            FROM coros_connection c JOIN profile p ON p.id=c.profile_id WHERE p.id=1
        """).fetchone()
    return dict(zip(("credential_ref", "connected_at", "issuer", "account_ref", "timezone"), row)) if row else None


def save_connection(db_path: Path, account_ref: str, credential_ref: str, profile: dict) -> str | None:
    """在一个事务中更换绑定和高驰资料，返回原凭据引用，供授权模块清理。把本地账号标识、凭据引用、基础资料写进数据库"""
    with connect(db_path) as db:
        db.begin_write()
        ensure_local_profile(db)
        prior = db.execute("SELECT credential_ref FROM coros_connection WHERE profile_id=1").fetchone()
        # 同一档案只保留当前连接。旧活动仍带原账号标记，旧同步位置随旧连接删除。
        db.execute("DELETE FROM coros_connection WHERE profile_id=1")
        db.execute("""
            INSERT INTO coros_connection(profile_id, account_ref, credential_ref, connected_at)
            VALUES (1, %s, %s, %s)
        """, (account_ref, credential_ref, profile["fetched_at"]))
        db.execute("""
            UPDATE profile SET version=version+1, coros_profile_json=%s
            WHERE id=1
        """, (json.dumps(profile, ensure_ascii=False),))
    return prior[0] if prior else None
