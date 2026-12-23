"""读写高驰活动、能力快照和同步进度。"""
import json
from datetime import date, timedelta
from uuid import uuid4

from racecoach.storage.activity_list import list_activities
from racecoach.storage.database import Connection, connect
from racecoach.storage.sync_jobs import Lease, SyncJobs, digest, encode, now_utc, stamp


def current_snapshots(db: Connection, account: str) -> dict:
    """复用调用方读事务，仅返回当前账号各类快照的最新版本。"""
    rows = db.execute("""
        SELECT stream,fetched_at,data_json FROM (
            SELECT s.stream,s.fetched_at,s.data_json,
                   ROW_NUMBER() OVER (PARTITION BY s.stream ORDER BY s.fetched_at DESC,s.insert_seq DESC) AS rn
            FROM coros_fitness_snapshot s JOIN coros_connection c
              ON c.profile_id=s.profile_id AND c.account_ref=s.account_ref
            WHERE s.profile_id=1 AND s.account_ref=%s
        ) ranked WHERE rn=1
    """, (account,))
    return {stream: {"fetched_at": fetched, "data": json.loads(data)} for stream, fetched, data in rows}


class SyncStorage:
    """提供高驰的本地读写操作，写入时借助任务模块核对当前执行权。"""
    def __init__(self, jobs: SyncJobs):
        """通过任务存储取得数据库，并复用它的写入校验。"""
        self.jobs = jobs

    def progress(self, account: str, stream: str) -> dict:
        """按账号与数据类别读取同步书签。首次查询时返回空字典。"""
        with connect(self.jobs.db_path) as db:
            row = db.execute("SELECT query_checkpoint FROM sync_state WHERE account_ref=%s AND stream=%s",
                             (account, stream)).fetchone()
        return json.loads(row[0]) if row and row[0] else {}

    def prior_activity(self, account: str, external_id: str) -> dict:
        """查一堂活动最近的高驰来源内容，供同步时比较或沿用有效明细。"""
        with connect(self.jobs.db_path) as db:
            row = db.execute("""
                SELECT r.data_json FROM activity a JOIN activity_revision r ON a.id=r.activity_id
                WHERE a.profile_id=1 AND a.source='coros' AND a.account_ref=%s AND a.external_id=%s AND r.kind='source'
                ORDER BY r.version DESC LIMIT 1
            """, (account, external_id)).fetchone()
        return json.loads(row[0]) if row else {}

    def activity_batch(self, lease: Lease, activities: list, unknown: list, through: date) -> dict:
        """保存查完这段日期的活动和下次从哪天开始，并统计新增、更新和未变的条数。"""
        account, stream = lease.inputs["account_ref"], lease.inputs["activity_stream"]
        counts = {"new": 0, "updated": 0, "unchanged": 0, "unidentified": len(unknown), "detail_missing": 0}
        # 活动和下一天查询位置一起提交。中途失败时，下次仍可重试这一批。
        with self.jobs.write(lease) as db:  #核对任务仍有执行权、账号仍相符
            for item in activities:
                counts[self._save_activity(db, account, item)] += 1
                if item["data"].get("detail_status") == "unavailable":
                    counts["detail_missing"] += 1
            for record in unknown:
                # 没有稳定编号时，保存待确认草稿，避免把日期或距离误当活动编号。
                key = "coros-unidentified-" + digest([account, record])
                db.execute("""
                    INSERT INTO intake_draft(id,profile_id,version,state,expires_at,data_json)
                    VALUES (%s,1,1,'open',%s,%s) ON DUPLICATE KEY UPDATE id=id
                """, (key, stamp(now_utc() + timedelta(days=30)), encode({
                    "schema_version": 1, "reason": "missing_coros_activity_id", "account_ref": account, "record": record,
                })))
            end = date.fromisoformat(lease.inputs["end_date"])
            checkpoint = {"start_date": lease.inputs["start_date"], "end_date": end.isoformat(),
                          "next_date": (through + timedelta(days=1)).isoformat() if through < end else None}
            #把下一次应该从哪天继续写入 sync_state
            self._save_progress(db, lease, stream, checkpoint, complete=through == end)
        return counts

    @staticmethod
    def _save_activity(db, account: str, item: dict) -> str:
        """按来源编号定位同一活动，比较内容后新增、更新或沿用原版本。"""
        #用account_ref 和高驰活动编号查 activity 表，确定这是哪堂课，再把距离、用时等内容保存到 activity_revision
        existing = db.execute("""
            SELECT id FROM activity
            WHERE profile_id=1 AND source='coros' AND account_ref=%s AND external_id=%s
        """, (account, item["external_id"])).fetchone()
        if existing:
            activity_id = existing[0]
            last = db.execute("""
                SELECT content_hash,local_date,starts_at,duration_ms,distance_m,ends_at
                FROM activity_revision WHERE activity_id=%s AND kind='source'
                ORDER BY version DESC LIMIT 1
            """, (activity_id,)).fetchone()
            current_version = db.execute("SELECT COALESCE(MAX(version),0) FROM activity_revision WHERE activity_id=%s",
                                         (activity_id,)).fetchone()[0]
        else:
            activity_id, last, current_version = uuid4().hex, None, 0
            db.execute("INSERT INTO activity(id,profile_id,source,account_ref,external_id) VALUES (%s,1,'coros',%s,%s)",
                       (activity_id, account, item["external_id"]))
        item.setdefault("ends_at", None)
        if last:
            # 本次缺值时沿用上次可靠的值。日期已变时不能沿用上次的开练时刻。
            retained = []
            for field, old_value in zip(("starts_at", "duration_ms", "distance_m", "ends_at"), last[2:]):
                same_time = item["local_date"] == last[1] and (field != "ends_at" or item["starts_at"] == last[2])
                if (item[field] is None and old_value is not None
                        and (field not in {"starts_at", "ends_at"} or same_time)):
                    item[field] = old_value
                    retained.append(field)
            if retained:
                item["data"]["retained_fields"] = retained
        if item["starts_at"] and item["ends_at"] and item["ends_at"] < item["starts_at"]:
            item["ends_at"] = None
        content_hash = digest(item)
        # 活动编号决定是哪堂课，内容指纹只决定这堂课要不要增加新版本。
        if last and last[0] == content_hash:
            return "unchanged"
        db.execute("""
            INSERT INTO activity_revision(activity_id,version,kind,timezone,local_date,starts_at,ends_at,
                  duration_ms,distance_m,content_hash,data_json) VALUES (%s,%s,'source',%s,%s,%s,%s,%s,%s,%s,%s)
        """, (activity_id, current_version+1, item["timezone"], item["local_date"], item["starts_at"],
              item["ends_at"], item["duration_ms"], item["distance_m"], content_hash, encode(item["data"])))
        return "updated" if existing else "new"

    def snapshot(self, lease: Lease, stream: str, data: dict | None) -> bool:
        """保存有变化的体能或负荷数据，并在同一事务标记本项查询完成。"""
        account = lease.inputs["account_ref"]
        with self.jobs.write(lease) as db:
            saved = False
            if data is not None:
                fingerprint = digest(data)
                previous = db.execute("""
                    SELECT content_hash FROM coros_fitness_snapshot WHERE profile_id=1 AND account_ref=%s AND stream=%s
                    ORDER BY fetched_at DESC,insert_seq DESC LIMIT 1
                """, (account, stream)).fetchone()
                if not previous or previous[0] != fingerprint:
                    db.execute("""
                        INSERT INTO coros_fitness_snapshot(id,profile_id,account_ref,stream,fetched_at,content_hash,data_json)
                        VALUES (%s,1,%s,%s,%s,%s,%s)
                    """, (uuid4().hex, account, stream, stamp(now_utc()), fingerprint, encode(data)))
                    saved = True
            self._save_progress(db, lease, stream, {"empty": data is None}, complete=True)
            return saved

    @staticmethod
    def _save_progress(db, lease: Lease, stream: str, checkpoint: dict, *, complete: bool):
        """写本次日期书签，只有整个查询完成时才更新最近完成时间。"""
        now = stamp(now_utc())
        db.execute("""
            INSERT INTO sync_state(account_ref,stream,last_complete_at,run_end_at,query_checkpoint)
            VALUES (%s,%s,%s,%s,%s)
            AS incoming ON DUPLICATE KEY UPDATE
                last_complete_at=COALESCE(incoming.last_complete_at,sync_state.last_complete_at),
                run_end_at=incoming.run_end_at,query_checkpoint=incoming.query_checkpoint
        """, (lease.inputs["account_ref"], stream, now if complete else None, lease.inputs["run_end_at"], encode(checkpoint)))

    def latest_snapshots(self, account: str) -> dict:
        """读当前高驰连接每类数据的最近一份本地保存结果。"""
        with connect(self.jobs.db_path) as db:
            return current_snapshots(db, account)

    def list_activities(
        self, account: str, offset: int, limit: int, *,
        kind: str | None, start_date: date | None, end_date: date | None, by_day: bool = False,
    ) -> dict:
        """沿用高驰查询接口，由训练列表模块负责筛选和分页。"""
        with connect(self.jobs.db_path) as db:
            return list_activities(db, account, offset, limit, kind=kind, start_date=start_date,
                                   end_date=end_date, by_day=by_day)
