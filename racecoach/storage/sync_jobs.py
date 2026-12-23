"""保存手动同步任务、请求去重记录及任务当前执行者。"""

import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from racecoach.storage.database import connect

LEASE_SECONDS = 60
DEADLINE_MINUTES = 15


def now_utc() -> datetime:
    """返回带 UTC 时区的当前时间，用于任务和数据库时间比较。"""
    return datetime.now(timezone.utc)


def stamp(value: datetime) -> str:
    """把时间格式化为统一的 UTC 毫秒字符串，便于数据库按时间顺序比较。"""
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def encode(value) -> str:
    """生成稳定的 JSON 文本，使相同内容的存储和比较结果一致。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value) -> str:
    """计算稳定 JSON 的 SHA-256 指纹，用来核对请求或记录内容是否变化。"""
    return hashlib.sha256(encode(value).encode()).hexdigest()


class SyncStateError(RuntimeError):
    """携带可供接口识别的错误编号及可展示提示。"""
    def __init__(self, code: str, message: str):
        """保存同步错误编号，同时保留面向用户的提示。"""
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Lease:
    """保存一次领取任务所得的任务编号、执行凭证和固定输入。"""
    job_id: str
    token: str
    inputs: dict


class SyncJobs:
    """负责创建、领取、查询和结束同步任务，并核对写入者是否仍有执行权。"""
    def __init__(self, db_path: Path):
        """绑定同步任务使用的数据库配置。"""
        self.db_path = db_path

    def enqueue(self, account_ref: str, request_id: str, key: str, requested: dict, inputs: dict) -> str:
        """按当前账号和提交编号找回已有任务，或在无其他同步时创建新任务。"""
        scope = f"profile:1/coros_sync/{account_ref}"
        fingerprint = digest(requested)
        now = now_utc()
        current = stamp(now)
        with connect(self.db_path) as db:
            # 在同一个写事务内查重并登记任务，避免两个请求同时判断自己可以启动。
            db.begin_write()
            if not db.execute("SELECT 1 FROM coros_connection WHERE profile_id=1 AND account_ref=%s", (account_ref,)).fetchone():
                raise SyncStateError("coros_connection_changed", "高驰连接已变更，请重新提交同步。")
            duplicate = db.execute("""
                SELECT request_hash, job_id FROM operation WHERE scope=%s AND operation_key=%s
            """, (scope, key)).fetchone()
            if duplicate:
                if duplicate[0] != fingerprint:
                    raise SyncStateError("idempotency_conflict", "同一次提交的日期范围不能改。请用新的请求编号。")
                return duplicate[1]

            # 上一个进程退出后，过期的任务不能永久挡住新的手动同步。
            interrupted = self._interrupted()
            db.execute("""
                UPDATE job SET state='failed', lease_token=NULL, lease_until=NULL,
                    checkpoint_json=NULL, finished_at=%s, result_json=%s
                WHERE kind='coros_sync' AND state IN ('queued','running') AND
                    (deadline_at<=%s OR (state='running' AND lease_until<=%s))
            """, (current, interrupted, current, current))
            if db.execute("""
                SELECT 1 FROM job WHERE kind='coros_sync' AND state IN ('queued','running')
            """).fetchone():
                raise SyncStateError("sync_in_progress", "已有高驰同步任务在运行，请等它完成。")
            job_id = uuid4().hex
            db.execute("""
                INSERT INTO job(id,profile_id,kind,state,deadline_at,input_json)
                VALUES (%s,1,'coros_sync','queued',%s,%s)
            """, (job_id, stamp(now + timedelta(minutes=DEADLINE_MINUTES)), encode(inputs)))
            db.execute("""
                INSERT INTO operation(scope,operation_key,profile_id,request_id,action,resource_id,
                    request_hash,created_at,job_id,result_json)
                VALUES (%s,%s,1,%s,'coros_sync',%s,%s,%s,%s,%s)
            """, (scope, key, request_id, account_ref, fingerprint, current, job_id, encode({"job_id": job_id})))
        return job_id

    def claim(self, job_id: str) -> Lease | None:
        """凭任务编号尝试取得执行资格，成功后交回账号、日期等任务输入。

        本次领不到就返回 None，例如任务已经在处理，或者已经结束。
        """
        now = now_utc()
        token = uuid4().hex
        with connect(self.db_path) as db:
            db.begin_write()
            # 条件更新和领取者标识一起写入，同一任务只会交给满足条件的执行者。
            updated = db.execute("""
                UPDATE job SET state='running',lease_token=%s,lease_until=%s,checkpoint_json=%s
                WHERE id=%s AND kind='coros_sync' AND deadline_at>%s AND
                    (state='queued' OR (state='running' AND lease_until<=%s))
            """, (token, stamp(now + timedelta(seconds=LEASE_SECONDS)), encode({"stage":"starting"}),
                  job_id, stamp(now), stamp(now)))
            # 在释放任务行锁前读取本次领取的固定输入。
            row = db.execute("SELECT input_json FROM job WHERE id=%s", (job_id,)).fetchone() if updated.rowcount else None
            if row is None:
                # 重发已超时的旧请求时，仍返回原任务，但将它结案，避免页面一直等。
                db.execute("""
                    UPDATE job SET state='failed', lease_token=NULL, lease_until=NULL,
                        checkpoint_json=NULL, finished_at=%s, result_json=%s
                    WHERE id=%s AND kind='coros_sync' AND state IN ('queued','running') AND deadline_at<=%s
                """, (stamp(now), self._interrupted(), job_id, stamp(now)))
        return Lease(job_id, token, json.loads(row[0])) if row else None

    @staticmethod
    def _interrupted() -> str:
        """生成中断任务的统一结果，说明已保存数据可供下次继续。"""
        return encode({"outcome": "failed", "code": "sync_interrupted",
                       "summary": "上一次同步中断。已写入的批次保留，可以再次同步。"})

    @contextmanager
    def write(self, lease: Lease):
        # 网络查询结束后再打开事务。过期执行者及旧账号都不能写入数据。
        """核对执行凭证、期限和账号。调用方正常完成后统一提交短事务。"""
        now = stamp(now_utc())
        with connect(self.db_path) as db:
            db.begin_write()
            if not db.execute("""
                SELECT 1 FROM job WHERE id=%s AND state='running' AND lease_token=%s AND lease_until>%s AND deadline_at>%s
            """, (lease.job_id, lease.token, now, now)).fetchone():
                raise SyncStateError("sync_lease_expired", "同步处理时间已到，已保存的批次可在下次同步时继续。")
            if not db.execute("SELECT 1 FROM coros_connection WHERE profile_id=1 AND account_ref=%s",
                              (lease.inputs["account_ref"],)).fetchone():
                raise SyncStateError("coros_connection_changed", "高驰连接已变更，本次同步停止。")
            yield db

    def renew(self, lease: Lease, stage: str):
        """延长本次执行权并保存当前步骤，供页面查进展。"""
        with self.write(lease) as db:
            db.execute("UPDATE job SET lease_until=%s,checkpoint_json=%s WHERE id=%s",
                       (stamp(now_utc() + timedelta(seconds=LEASE_SECONDS)), encode({"stage": stage}), lease.job_id))

    def finish(self, lease: Lease, state: str, result: dict):
        """由当前持证的执行者写入最终状态与结果，并释放执行权。"""
        with connect(self.db_path) as db:
            db.execute("""
                UPDATE job SET state=%s,lease_token=NULL,lease_until=NULL,checkpoint_json=NULL,finished_at=%s,result_json=%s
                WHERE id=%s AND state='running' AND lease_token=%s
            """, (state, stamp(now_utc()), encode(result), lease.job_id, lease.token))

    def get(self, job_id: str) -> dict | None:
        """只返回当前连接下的任务。发现执行已超期时给页面一个可结束等待的结果。"""
        with connect(self.db_path) as db:
            row = db.execute("""
                SELECT j.state,j.checkpoint_json,j.result_json,j.finished_at,j.deadline_at,j.lease_until
                FROM job j JOIN coros_connection c
                  ON c.profile_id=j.profile_id AND c.account_ref=JSON_VALUE(j.input_json, '$.account_ref')
                WHERE j.id=%s AND j.profile_id=1 AND j.kind='coros_sync'
            """, (job_id,)).fetchone()
        if not row:
            return None
        state, checkpoint, result, finished, deadline, lease_until = row
        now = stamp(now_utc())
        # 进程中断时，页面能结束等待。下次提交会关闭数据库里的旧任务并继续同步。
        if (state in {"queued", "running"} and now >= deadline) or (
            state == "running" and lease_until is not None and now >= lease_until
        ):
            state, checkpoint, result = "failed", None, self._interrupted()
        return {"job_id": job_id, "state": state, "progress": json.loads(checkpoint) if checkpoint else None,
                "result": json.loads(result) if result else None, "finished_at": finished}
