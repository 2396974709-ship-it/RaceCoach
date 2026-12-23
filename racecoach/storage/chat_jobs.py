"""保存训练问答的提交编号、处理进度和核对后才能公开的结果。"""

import json
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4
from zoneinfo import ZoneInfo

import pymysql

from racecoach.storage import conversations
from racecoach.storage.chat_safety import ChatConflict, safety
from racecoach.storage.database import Connection, connect, ensure_local_profile
from racecoach.storage.intake import _timezone
from racecoach.storage.session_analysis import selected_row
from racecoach.storage.sync_jobs import Lease, digest, encode, now_utc, stamp

DEADLINE_SECONDS = 90
LEASE_SECONDS = 60
ANALYSIS_SECONDS = 60
WORKFLOW_VERSION = 1
_SCOPE = "profile:1/chat"
_OWNED = """id=%s AND kind='chat' AND profile_id=1 AND state='running'
    AND lease_token=%s AND lease_until>%s AND deadline_at>%s AND cancel_requested=0"""
_CLOSE = """UPDATE job SET state=%s, lease_token=NULL, lease_until=NULL,
    input_json='{}', checkpoint_json=NULL, finished_at=%s, result_json=%s"""


@dataclass(frozen=True)
class ChatLease(Lease):
    """执行凭证只供当前工作线程使用。进度随步骤更新，不改变授权输入。"""

    checkpoint: dict


class ChatExpired(RuntimeError):
    """当前处理者没有继续问答或保存结果的资格。"""


def consent_for(policy: str | None, epoch: int, parent: str | None = None) -> str | None:
    """确认只对页面展示的发送范围、安全版本和原任务生效。纯本机搜索无需外发确认。"""
    return digest([policy, epoch, parent]) if policy else None


def _resume(db: Connection, inputs: dict, job_id: str) -> str:
    """核对原问题与候选范围，并在创建后续任务的同一事务内消费这次选择。"""
    parent = inputs["previous_job_id"]
    row = db.execute("""SELECT result_json FROM job WHERE id=%s AND profile_id=1
                        AND kind='chat' AND state='succeeded' FOR UPDATE""", (parent,)).fetchone()
    result = json.loads(row[0]) if row else {}
    field = "_clarification" if inputs.get("safety_answer") else "_selection"
    pending = result.get(field)
    if (not pending or pending["expires"] <= stamp(now_utc())
            or pending["question_hash"] != digest(inputs["text"])
            or not inputs["policy"] or pending.get("policy") != inputs["policy"]
            or result.get("_epoch") != inputs["epoch"]):
        raise ChatConflict("原问题、服务或可选范围已改变，请重新提问。")
    if field == "_selection":
        match = next((item for item in pending["choices"]
                      if item["snapshot"]["activity_id"] == inputs["activity_id"]), None)
        if not match or selected_row(db, match["snapshot"], summary=True) is None:
            raise ChatConflict("这堂课已变化或不在本次选项内，请重新提问。")
        inputs.update(snapshot=match["snapshot"], search=pending["search"])
    memory = pending.get("memory", {})
    if memory.get("version") != WORKFLOW_VERSION or memory.get("timezone") != inputs["timezone"]:
        raise ChatConflict("问答流程或时区已变化，请重新提问。")
    inputs.update(memory)
    del result[field]
    result["final_report"].update(outcome="continued", summary="已收到确认。", next_action=job_id)
    db.execute("UPDATE job SET result_json=%s WHERE id=%s", (encode(result), parent))
    if field == "_selection":
        return "已选择一堂训练"
    return {"current": "现在的情况", "past": "以前的情况", "quote": "引用内容",
            "uncertain": "不确定"}[inputs["safety_answer"]]


class ChatJobs:
    """复用本机任务表，独立处理问答的提交、执行资格和读取。"""

    def __init__(self, db_path: Path):
        """绑定本机数据库，问答可独立于高驰账号使用。"""
        self.db_path = db_path

    def submit(self, *args, **kwargs) -> dict:
        """HTTP 提交返回两个编号，后台工作线程仍只使用任务编号。"""
        job_id = self.enqueue(*args, **kwargs)
        with connect(self.db_path) as db:
            return {"job_id": job_id, "conversation_id": conversations.for_job(db, job_id)}

    def enqueue(self, question: str, key: str, request_id: str,
                previous_job_id: str | None = None, activity_id: str | None = None, *,
                safety_answer: str | None = None, policy: str | None = None, consent: str | None = None,
                local_only: bool = False, conversation_id: str | None = None) -> str:
        """同一编号和问题返回原任务。新任务和对应的重试记录一起提交。"""
        inputs = {"text": question}
        if previous_job_id:
            inputs.update(previous_job_id=previous_job_id, activity_id=activity_id)
        if safety_answer:
            inputs["safety_answer"] = safety_answer
        if local_only:
            inputs["local_only"] = True
        # 重发只比较用户的原始提交。即使处理期间设置改变，也能取回已存在的任务。
        if conversation_id:
            inputs["conversation_id"] = conversation_id
        fingerprint = digest({**inputs, "consent": consent} if consent else inputs)
        with connect(self.db_path) as db:
            # 先拿到写入资格，再检查重复提交，避免同时创建两份任务。
            db.begin_write()
            prior = db.execute("SELECT request_hash,job_id FROM operation WHERE scope=%s AND operation_key=%s",
                               (_SCOPE, key)).fetchone()
            if prior:
                if prior[0] != fingerprint:
                    raise ChatConflict("这次提交的内容已改变，请重新发送问题。")
                conversations.for_job(db, prior[1])
                return prior[1]
            now = now_utc()
            self._close_expired(db, now)
            ensure_local_profile(db)
            current = safety(db)
            if current["safety_state"] == "paused":
                raise ChatConflict("训练建议已暂停，请先查看当前状态。")
            if consent != consent_for(policy, current["epoch"], previous_job_id):
                raise ChatConflict("请确认当前模型和发送内容后重新提交。")
            inputs.update(epoch=current["epoch"], policy=policy)
            job_id = uuid4().hex
            zone = _timezone(db)
            inputs.update(task_id=job_id, timezone=zone, today=now.astimezone(ZoneInfo(zone)).date().isoformat(),
                          version=WORKFLOW_VERSION, calls=0, remaining_ms=DEADLINE_SECONDS * 1000)
            message = _resume(db, inputs, job_id) if previous_job_id else question
            cid = conversations.prepare(db, conversation_id, previous_job_id)
            db.execute("""INSERT INTO job(id,profile_id,kind,state,deadline_at,input_json)
                VALUES (%s,1,'chat','queued',%s,%s)""",
                       (job_id, stamp(now + timedelta(milliseconds=inputs["remaining_ms"])), encode(inputs)))
            conversations.append(db, cid, inputs["task_id"], job_id, message)
            db.execute("""INSERT INTO operation(scope,operation_key,profile_id,request_id,action,
                request_hash,created_at,job_id,result_json) VALUES (%s,%s,1,%s,'chat',%s,%s,%s,%s)""",
                       (_SCOPE, key, request_id, fingerprint, stamp(now), job_id, encode({"job_id": job_id})))
        return job_id

    @staticmethod
    def _close_expired(db: Connection, now: datetime, job_id: str | None = None) -> None:
        """取消和超时才结案。处理者失联时保留进度，等待下一次领取。"""
        current = stamp(now)
        where = " WHERE kind='chat' AND profile_id=1 AND state IN ('queued','running')"
        args: tuple = ()
        if job_id is not None:
            where += " AND id=%s"
            args = (job_id,)
        for state, condition, message, clocks in (
            ("canceled", "cancel_requested=1", "这次问答已取消。", ()),
            ("failed", "deadline_at<=%s", "这次问答超时，请重试。", (current,)),
        ):
            expired = db.execute("SELECT id FROM job" + where + " AND " + condition + " FOR UPDATE",
                                 (*args, *clocks)).fetchall()
            db.execute(_CLOSE + where + " AND " + condition,
                       (state, current, encode({"final_report": {"summary": message}}), *args, *clocks))
            for row in expired:
                conversations.answered(db, row[0])

        db.execute("UPDATE job SET state='queued',lease_token=NULL,lease_until=NULL" + where +
                   " AND state='running' AND lease_until<=%s", (*args, current))
        # 只读取到期的待确认记录。用条件更新防止覆盖已经接续的结果。
        suffix = " AND id=%s" if job_id else ""
        db.execute("""UPDATE job SET result_json=JSON_SET(
                              JSON_REMOVE(result_json,'$._selection','$._clarification'),'$.final_report.outcome','expired',
                              '$.final_report.summary','确认已过期，请重新提问。','$.final_report.next_action',NULL)
                      WHERE kind='chat' AND profile_id=1 AND state='succeeded'
                        AND JSON_UNQUOTE(COALESCE(JSON_EXTRACT(result_json,'$._selection.expires'),
                            JSON_EXTRACT(result_json,'$._clarification.expires')))<=%s""" + suffix, (current, *args))

    def recoverable(self) -> list[str]:
        """启动及定期检查未结案的问答。执行前还需取得该任务独占锁。"""
        with connect(self.db_path) as db:
            db.begin_write()
            self._close_expired(db, now_utc())
            return [row[0] for row in db.execute("""SELECT id FROM job WHERE kind='chat' AND profile_id=1
                        AND state IN ('queued','running') ORDER BY deadline_at""").fetchall()]

    @contextmanager
    def worker(self, job_id: str):
        """用独立 MySQL 会话持有任务锁，进程退出自动释放。等待模型期间不持有事务或行锁。"""
        with connect(self.db_path) as owner:
            lock = "SELECT GET_LOCK(SHA2(CONCAT(DATABASE(),'/chat/',%s),256),0)"
            if owner.execute(lock, (job_id,)).fetchone()[0] != 1:
                yield None
                return
            lease = self.claim(job_id, exclusive=True)
            if not lease:
                yield None
                return
            stop = Event()

            def renew():
                """定期续期。故障时由数据库的截止时间和执行凭证阻止过期写入。"""
                while not stop.wait(15):
                    now = now_utc()
                    try:
                        with connect(self.db_path) as db:
                            if not db.execute("UPDATE job SET lease_until=%s WHERE " + _OWNED,
                                    (stamp(now + timedelta(seconds=LEASE_SECONDS)), job_id, lease.token,
                                     stamp(now), stamp(now))).rowcount:
                                return
                    except pymysql.Error:
                        continue

            thread = Thread(target=renew, daemon=True)
            thread.start()
            try:
                yield lease
            finally:
                stop.set()
                thread.join()

    def claim(self, job_id: str, *, exclusive: bool = False) -> ChatLease | None:
        """仅允许一个处理者领取排队任务，返回固定的问题和执行凭证。"""
        now, token = now_utc(), uuid4().hex
        with connect(self.db_path) as db:
            db.begin()
            row = db.execute("""SELECT state,input_json,checkpoint_json FROM job WHERE id=%s AND profile_id=1
                AND kind='chat' AND state IN ('queued','running') AND cancel_requested=0 AND deadline_at>%s
                FOR UPDATE""", (job_id, stamp(now))).fetchone()
            if not row:
                return None
            inputs = json.loads(row[1])
            progress = json.loads(row[2]) if row[2] else {}
            # 只有通过同一会话锁启动的任务，才可在进程崩溃后提前接管。
            if row[0] == "running" and not (exclusive and progress.get("managed")):
                return None
            progress.setdefault("calls", inputs.get("calls", 0))
            progress.update(stage="retrieving" if "snapshot" in inputs else "routing", managed=exclusive)
            db.execute("""UPDATE job SET state='running',lease_token=%s,lease_until=%s,checkpoint_json=%s
                WHERE id=%s""", (token, stamp(now + timedelta(seconds=LEASE_SECONDS)), encode(progress), job_id))
        return ChatLease(job_id, token, inputs, progress)

    def advance(self, lease: ChatLease, stage: str, todo: dict) -> float:
        """更新实际处理阶段，延长执行资格并返回任务还剩多少秒。"""
        now = now_utc()
        with connect(self.db_path) as db:
            db.begin()
            row = db.execute("SELECT deadline_at FROM job WHERE " + _OWNED + " FOR UPDATE",
                             (lease.job_id, lease.token, stamp(now), stamp(now))).fetchone()
            if not row:
                raise ChatExpired()
            # 在获得写入资格后重新读时钟，等待数据库锁的时间也计入任务。
            now = now_utc()
            deadline = datetime.fromisoformat(row[0])
            progress = lease.checkpoint
            # 识别为单课后扣掉普通问答多出的时间。接续和重启都不能重复扣减。
            if stage == "selecting" and not progress.get("analysis"):
                deadline -= timedelta(seconds=DEADLINE_SECONDS - ANALYSIS_SECONDS)
                progress["analysis"] = True
            seconds = (deadline - now).total_seconds()
            progress.update(stage=stage, todo=todo, remaining_ms=max(0, int(seconds * 1000)))
            db.execute("""UPDATE job SET lease_until=%s,deadline_at=%s,checkpoint_json=%s WHERE id=%s""",
                       (stamp(now + timedelta(seconds=LEASE_SECONDS)), stamp(deadline), encode(progress), lease.job_id))
        if seconds <= 0:
            raise ChatExpired()
        return seconds

    def cancel(self, job_id: str) -> bool:
        """只取消本机问答。在同一把写锁下与结案、选课接续互斥，重复取消视为成功。"""
        with connect(self.db_path) as db:
            db.begin_write()
            row = db.execute("""SELECT state,result_json FROM job WHERE profile_id=1
                              AND kind='chat' AND id=%s FOR UPDATE""", (job_id,)).fetchone()
            if not row:
                return False
            if row[0] == "canceled":
                return True
            if row[0] == "succeeded":
                result = json.loads(row[1])
                if not (result.get("_selection") or result.get("_clarification")):
                    return False
            elif row[0] not in ("running", "queued"):
                return False
            # 清除待确认选项和执行凭证。已发出的请求即使返回，也不再有写入资格。
            db.execute(_CLOSE + ",cancel_requested=1 WHERE id=%s",
                       ("canceled", stamp(now_utc()), encode({"final_report": {"summary": "问答已取消。"}}), job_id))
            conversations.answered(db, job_id)
            return True

    def finish(self, lease: ChatLease, state: str, publish: Callable[[Connection], dict]) -> None:
        """在同一事务里核对执行资格、允许发布的内容，并清理临时工作区。"""
        with connect(self.db_path) as db:
            db.begin_write()
            now = stamp(now_utc())
            owned = db.execute("SELECT deadline_at FROM job WHERE " + _OWNED + " FOR UPDATE",
                               (lease.job_id, lease.token, now, now)).fetchone()
            if not owned:
                return
            # 即使暂停后已经解除，也不可发布旧任务的建议或继续旧选择。
            current = safety(db)
            if current["epoch"] != lease.inputs.get("epoch") or current["safety_state"] != "clear":
                result = {"final_report": {"summary": "训练建议状态已改变，请重新提问。", "outcome": "stale"}}
            else:
                result = publish(db)
            progress = lease.checkpoint
            audit = {k: lease.inputs.get(k) for k in ("task_id", "today", "timezone", "version")}
            audit.update(calls=progress["calls"], requests=progress.get("requests", {}),
                         skill_version=progress.get("todo", {}).get("skill_version"), review=progress.get("review"))
            # 仅记录授权范围的指纹。更换模型或密钥后，旧对话不能自动发给新的接收方。
            audit["history_policy"] = progress.get("history_policy")
            # 只保留发生错误的阶段与分类，供排查重试原因。模型原文随临时进度一起清除。
            if progress.get("output_errors"):
                audit["output_errors"] = progress["output_errors"]
            # 问题可能连续省略项目，保留最终检索范围，避免首问离开近期窗口后丢失项目。
            audit["events_m"] = progress.get("todo", {}).get("events_m", [])
            result["_audit"] = audit
            pending = result.get("_selection") or result.get("_clarification")
            if pending:
                # 用户思考时间不扣费。只传递任务标识和额度，不转交草稿、原问题或账号。
                left = datetime.fromisoformat(owned[0]) - now_utc()
                done = list(lease.inputs.get("completed", []))
                done.extend(["routing", "selecting"] if "_selection" in result else ["clarifying"])
                memory = {k: audit[k] for k in ("task_id", "today", "timezone", "version", "calls")}
                pending["memory"] = dict(memory, remaining_ms=max(0, int(left.total_seconds() * 1000)), completed=done)
            result["_epoch"] = safety(db)["epoch"]
            now = stamp(now_utc())
            saved = db.execute(_CLOSE + " WHERE " + _OWNED,
                       (state, now, encode(result), lease.job_id, lease.token, now, now))
            if not saved.rowcount:
                # 发布中途过期时，连同可能产生的暂停操作一起回滚。
                raise ChatExpired()
            conversations.answered(db, lease.job_id)

    def get(self, job_id: str) -> dict | None:
        """读取本机问答任务。发现过期时结案，避免浏览器持续等待。"""
        # 只有本任务仍是最后一条消息时，页面才能采用该版本，避免误删别的标签页的新消息。
        columns = """SELECT state,checkpoint_json,result_json,deadline_at,lease_until,cancel_requested,
            (SELECT c.version FROM conversation_message m JOIN conversation c ON c.id=m.conversation_id
             WHERE m.job_id=job.id AND m.role='assistant' AND c.profile_id=1
               AND NOT EXISTS(SELECT 1 FROM conversation_message newer WHERE newer.conversation_id=c.id
                              AND newer.sequence_no>m.sequence_no)) AS conversation_version
            FROM job WHERE id=%s AND profile_id=1 AND kind='chat'"""
        with connect(self.db_path) as db:
            row = db.execute(columns, (job_id,)).fetchone()
            if not row:
                return None
            state, checkpoint, result, deadline, until, canceled, version = row
            now = now_utc()
            data = json.loads(result) if result else {}
            waiting = data.get("_selection") or data.get("_clarification")
            if ((waiting and waiting["expires"] <= stamp(now)) or
                    (state in {"queued", "running"} and (canceled or deadline <= stamp(now) or (until and until <= stamp(now))))):
                db.begin_write()
                self._close_expired(db, now, job_id)
                state, checkpoint, result, *_, version = db.execute(columns, (job_id,)).fetchone()
        if result and json.loads(result).get("deleted"):
            return None
        return {"job_id": job_id, "state": state, "conversation_version": version,
                "stage": json.loads(checkpoint)["stage"] if checkpoint and state == "running" else state,
                "result": json.loads(result) if result else None}


def active_stage(db: Connection, lease: Lease) -> str | None:
    """工具执行前核对账号、任务类型、执行凭证、截止时间及不可变的授权输入。"""
    now = stamp(now_utc())
    row = db.execute("SELECT checkpoint_json,input_json FROM job WHERE " + _OWNED,
                     (lease.job_id, lease.token, now, now)).fetchone()
    if not row or json.loads(row[1]) != lease.inputs:
        return None
    return json.loads(row[0])["stage"]
