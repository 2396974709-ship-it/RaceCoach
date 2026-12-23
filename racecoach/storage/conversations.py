"""本机对话的保存、分页与删除。写消息与问答任务共用同一事务。"""

from datetime import timezone
from pathlib import Path
from uuid import uuid4

from racecoach.storage.chat_safety import ChatConflict
from racecoach.storage.database import Connection, Row, connect, ensure_local_profile
from racecoach.storage.sync_jobs import digest, encode, now_utc, stamp

_FIELDS = "id,title,version,updated_at"
_SCOPE = "profile:1/conversation"


def _public(row: Row) -> dict:
    """MySQL 的时间列保存 UTC，响应显式带时区，避免浏览器当作本地时间。"""
    data = dict(row)
    for field in ("created_at", "updated_at"):
        if field in data:
            data[field] = data[field].replace(tzinfo=timezone.utc).isoformat()
    return data


def _header(db: Connection, cid: str, *, lock: bool = False) -> dict:
    """只认当前档案。修改或分配序号前锁定会话，避免两个请求同时写入。"""
    row = db.execute(f"SELECT {_FIELDS} FROM conversation WHERE profile_id=1 AND id=%s"
                     + (" FOR UPDATE" if lock else ""), (cid,)).fetchone()
    if not row:
        raise LookupError("对话不存在或已删除。")
    return _public(row)


def _new(db: Connection) -> str:
    """在调用方事务内创建空对话，首条问题保存时再填写标题。"""
    cid = uuid4().hex
    db.execute("""INSERT INTO conversation(id,profile_id,created_at,updated_at)
                  VALUES(%s,1,UTC_TIMESTAMP(3),UTC_TIMESTAMP(3))""", (cid,))
    return cid


def create(path: Path, key: str, request_id: str) -> dict:
    """同一次新建操作重试时返回原对话，删除后不复活。"""
    with connect(path) as db:
        db.begin_write()
        prior = db.execute("SELECT resource_id FROM operation WHERE scope=%s AND operation_key=%s",
                           (_SCOPE, key)).fetchone()
        if prior:
            return _header(db, prior[0])
        ensure_local_profile(db)
        cid = _new(db)
        db.execute("""INSERT INTO operation(scope,operation_key,profile_id,request_id,action,resource_id,
                      request_hash,created_at,result_json) VALUES(%s,%s,1,%s,'create',%s,%s,%s,%s)""",
                   (_SCOPE, key, request_id, cid, digest({}), stamp(now_utc()), encode({"id": cid})))
        return _header(db, cid)


def for_job(db: Connection, job_id: str) -> str:
    """从用户消息反查任务所属会话，旧任务缺少关联时禁止嫁接到新会话。"""
    row = db.execute("""SELECT m.conversation_id FROM conversation_message m
        JOIN conversation c ON c.id=m.conversation_id AND c.profile_id=1
        WHERE m.job_id=%s AND m.role='user'""", (job_id,)).fetchone()
    if not row:
        raise ChatConflict("原问答没有可用的会话，请重新提问。")
    return row[0]


def prepare(db: Connection, cid: str | None, parent: str | None) -> str:
    """接续必须回到原会话。调用前已消费原选项，其他未决问题仍阻止并发提交。"""
    if parent:
        original = for_job(db, parent)
        if cid and cid != original:
            raise ChatConflict("请在原对话中确认。")
        cid = original
    if not cid:
        return _new(db)
    _header(db, cid, lock=True)
    # 每次提交前都检查前一问，因此只有最后一个任务可能仍在等待，避免逐条解析历史报告。
    if db.execute("""SELECT 1 FROM conversation_message m JOIN job j ON j.id=m.job_id
        WHERE m.job_id=(SELECT job_id FROM conversation_message WHERE conversation_id=%s
                         ORDER BY sequence_no DESC LIMIT 1)
        AND m.role='user' AND (j.state IN ('queued','running')
        OR JSON_CONTAINS_PATH(j.result_json,'one','$._selection','$._clarification'))""",
                  (cid,)).fetchone():
        raise ChatConflict("上一个问题尚未结束，请先确认或取消。")
    return cid


def append(db: Connection, cid: str, turn: str, job: str, content: str | None) -> None:
    """在写事务内按序追加。用户存原文，助手只存已结案任务的编号。"""
    _header(db, cid, lock=True)
    seq = db.execute("SELECT COALESCE(MAX(sequence_no),0)+1 FROM conversation_message WHERE conversation_id=%s",
                     (cid,)).fetchone()[0]
    role = "assistant" if content is None else "user"
    db.execute("""INSERT INTO conversation_message(id,conversation_id,sequence_no,turn_id,role,content,job_id,created_at)
                  VALUES(%s,%s,%s,%s,%s,%s,%s,UTC_TIMESTAMP(3))""",
               (uuid4().hex, cid, seq, turn, role, content, job))
    title = " ".join(content.split())[:48] if seq == 1 and content else None
    db.execute("""UPDATE conversation SET title=COALESCE(%s,title),version=version+1,
                  updated_at=UTC_TIMESTAMP(3) WHERE id=%s""", (title, cid))


def answered(db: Connection, job: str) -> None:
    """结案时追加回答引用。取消待确认只更新原状态，升级前无消息的任务保持原样。"""
    row = db.execute("""SELECT m.conversation_id,m.turn_id,a.id FROM conversation_message m
        JOIN job j ON j.id=m.job_id AND j.profile_id=1 AND j.kind='chat'
        LEFT JOIN conversation_message a ON a.job_id=m.job_id AND a.role='assistant'
        WHERE m.job_id=%s AND m.role='user'""", (job,)).fetchone()
    if row and not row[2]:
        append(db, row[0], row[1], job, None)
    elif row:
        db.execute("UPDATE conversation SET version=version+1,updated_at=UTC_TIMESTAMP(3) WHERE id=%s",
                   (row[0],))


def recent(path: Path, page: int, limit: int) -> dict:
    """按最近更新时间倒序分页，同毫秒用编号确定顺序。"""
    with connect(path) as db:
        rows = db.execute(f"""SELECT {_FIELDS} FROM conversation WHERE profile_id=1
            ORDER BY updated_at DESC,id DESC LIMIT %s OFFSET %s""", (limit + 1, (page - 1) * limit)).fetchall()
    return {"items": [_public(r) for r in rows[:limit]], "has_more": len(rows) > limit}


def history(path: Path, cid: str, before: int, limit: int) -> dict:
    """一次快照读出最近一页。跨页接续时仍能找到本轮原问题，不把历史交给模型。"""
    with connect(path) as db:
        db.begin()
        header = _header(db, cid)
        rows = db.execute("""SELECT m.id,m.sequence_no,m.turn_id,m.role,m.content,m.job_id,m.created_at,
                IF(m.role='assistant' AND JSON_CONTAINS_PATH(j.result_json,'one','$._selection','$._clarification'),
                   1,0) AS pending,
                IF(m.role='assistant' OR a.id IS NULL,q.content,NULL) AS question
            FROM conversation_message m
            JOIN job j ON j.id=m.job_id AND j.kind='chat' AND j.profile_id=1
            JOIN conversation_message q ON q.job_id=m.turn_id AND q.role='user' AND q.conversation_id=m.conversation_id
            LEFT JOIN conversation_message a ON a.job_id=m.job_id AND a.role='assistant'
            WHERE m.conversation_id=%s AND m.sequence_no<%s ORDER BY m.sequence_no DESC LIMIT %s""",
                          (cid, before, limit + 1)).fetchall()
    return {"conversation": header, "messages": [_public(r) for r in reversed(rows[:limit])],
            "before_seq": rows[limit - 1]["sequence_no"] if len(rows) > limit else None}


def delete(path: Path, cid: str, version: int) -> None:
    """撤销执行资格并擦除任务内容。保留操作回执引用的空记录，防止网络重试重建问题。"""
    with connect(path) as db:
        db.begin_write()
        if _header(db, cid, lock=True)["version"] != version:
            raise ChatConflict("对话已有变化，请重新打开后再删除。")
        db.execute("""UPDATE job j JOIN conversation_message m ON j.id=m.job_id AND m.role='user'
            SET j.state='canceled',j.cancel_requested=1,j.lease_token=NULL,j.lease_until=NULL,
                j.input_json='{}',j.checkpoint_json=NULL,j.result_json='{"deleted":true}',j.finished_at=%s
            WHERE m.conversation_id=%s AND j.kind='chat' AND j.profile_id=1""", (stamp(now_utc()), cid))
        db.execute("DELETE FROM conversation WHERE profile_id=1 AND id=%s", (cid,))


def summary_state(db: Connection, task: str) -> Row | None:
    """由本轮首问定位会话，摘要和版本在同一读事务内取得。"""
    return db.execute("""SELECT c.id,c.version,c.summarized_until,c.summary_json
        FROM conversation_message m JOIN conversation c ON c.id=m.conversation_id
        WHERE m.job_id=%s AND m.role='user' AND c.profile_id=1""", (task,)).fetchone()


def save_summary(db: Connection, state: Row, until: int, value: dict) -> bool:
    """只推进旧快照的覆盖位置。版本冲突、会话已删除或重复写入时返回失败。"""
    return bool(db.execute("""UPDATE conversation SET summary_json=%s,summarized_until=%s,version=version+1
        WHERE profile_id=1 AND id=%s AND version=%s AND summarized_until=%s AND summarized_until<%s""",
        (encode({**value, "checksum": digest([state["id"], until, value])}), until,
         state["id"], state["version"], state["summarized_until"], until)).rowcount)


def prior_turns(db: Connection, turn_id: str, until: int, sources: tuple[int, ...]) -> list[Row]:
    """只取未整理轮次和旧摘要仍引用的轮次。每轮只取首问和最终答复，不带中间选项。"""
    return db.execute("""SELECT q.content,j.id,j.result_json,q.sequence_no AS first_seq,a.sequence_no AS last_seq
        FROM conversation_message current_turn
        JOIN conversation c ON c.id=current_turn.conversation_id AND c.profile_id=1
        JOIN conversation_message a ON a.conversation_id=c.id AND a.role='assistant'
             AND a.sequence_no<current_turn.sequence_no
        JOIN conversation_message q ON q.job_id=a.turn_id AND q.role='user' AND q.conversation_id=c.id
        JOIN job j ON j.id=a.job_id AND j.kind='chat' AND j.profile_id=c.profile_id
        WHERE current_turn.job_id=%s AND current_turn.role='user'
          AND NOT EXISTS (SELECT 1 FROM conversation_message later WHERE later.conversation_id=c.id
                          AND later.turn_id=a.turn_id AND later.sequence_no>a.sequence_no)
          AND (a.sequence_no>%s OR a.sequence_no IN %s)
        ORDER BY a.sequence_no DESC""", (turn_id, until, sources or (0,))).fetchall()
