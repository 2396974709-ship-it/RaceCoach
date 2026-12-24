"""训练计划的本地进度和版本。中断只保留任务，完整课表在一笔事务内保存，不改变当前启用版本。"""

import json
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from racecoach.storage.database import connect
from racecoach.storage.intake import _transaction
from racecoach.storage.plan_inputs import read_plan_inputs
from racecoach.storage.sync_jobs import digest, encode, now_utc, stamp


def _library(db):
    """包含资料和片段的版本、撤回及授权变化。仅取摘要，不读取原文。"""
    rows = []
    for table in ("knowledge_document", "knowledge_chunk"):
        rows.extend(list(row) for row in db.execute(
            f"SELECT id,content_hash,SHA2(metadata_json,256) FROM {table} WHERE withdrawn_at IS NULL ORDER BY id"))
    return digest(rows)


def _identity(source, db):
    """限定本机档案、账号、训练、比赛、安全状态、当地日期及资料版本。"""
    return digest([source["fingerprint"], _library(db)])


def _latest(db, identity):
    """只读相同输入最近创建的任务，已完成的旧版本不作为新的续跑起点。"""
    return db.execute("""SELECT id,state,checkpoint_json,result_json FROM job
        WHERE profile_id=1 AND kind='plan' AND JSON_UNQUOTE(JSON_EXTRACT(input_json,'$.identity'))=%s
        ORDER BY JSON_UNQUOTE(JSON_EXTRACT(input_json,'$.created')) DESC,id DESC LIMIT 1""",
        (identity,)).fetchone()


def saved_plan(path, focus):
    """按当前输入读取正式结果、已验证草稿或逐日摘要，不向浏览器返回原始回复。"""
    with _transaction(path) as db:
        source = read_plan_inputs(path, focus=focus, transaction=db)
        job = _latest(db, _identity(source, db))
        if not job:
            return None
        if job["state"] != "succeeded":
            progress = json.loads(job["checkpoint_json"] or "{}")
            if progress.get("draft"):
                return progress["draft"]
            if progress.get("preview_weeks"):
                return dict(status="incomplete", stage="daily_plan", preview_weeks=progress["preview_weeks"],
                            completed_weeks=progress.get("completed", 0), gaps=[])
            paused = dict(status="paused", completed_weeks=progress.get("completed", 0))
            if progress.get("pending_weeks"):
                paused["pending_weeks"] = progress["pending_weeks"]
            return paused
        row = db.execute("SELECT result_json FROM plan_revision WHERE created_by_job_id=%s AND profile_id=1",
                         (job["id"],)).fetchone()
        return json.loads(row[0]) if row else None


class PlanRun:
    """以任务执行令牌保护短事务。只保存模型返回的结构化内容，不保存密钥和请求原文。"""

    def __init__(self, path, source, focus, model, seconds):
        """领取相同输入的中断任务。不同模型、已完成的任务使用新编号。"""
        self.path, self.source, self.focus = path, source, focus
        self.token = uuid4().hex
        self.reused = 0
        deadline = stamp(now_utc() + timedelta(seconds=seconds))
        with _transaction(path, write=True) as db:
            self.identity = _identity(source, db)
            old = _latest(db, self.identity)
            progress = json.loads(old["checkpoint_json"] or "{}") if old else {}
            if old and old["state"] in ("running", "queued") and progress.get("model") == model:
                self.id, self.data = old["id"], progress
                db.execute("""UPDATE job SET state='running',lease_token=%s,lease_until=%s,deadline_at=%s
                    WHERE id=%s""", (self.token, deadline, deadline, self.id))
            else:
                self.id = uuid4().hex
                self.data = dict(model=model, replies={}, completed=0)
                info = dict(identity=self.identity, created=now_utc().isoformat(), focus=focus)
                db.execute("""INSERT INTO job(id,profile_id,kind,state,lease_token,lease_until,deadline_at,
                    input_json,checkpoint_json) VALUES(%s,1,'plan','running',%s,%s,%s,%s,%s)""",
                    (self.id, self.token, deadline, deadline, encode(info), encode(self.data)))
        self.week_batches = {}
        self.marker = None
        self.week = None

    def save(self, *, pause=False):
        """每个回复和通过检查的周单独提交。暂停释放执行权，只有再次确认才续跑。"""
        with _transaction(self.path, write=True) as db:
            release = ",state='queued',lease_token=NULL,lease_until=NULL" if pause else ""
            changed = db.execute(f"""UPDATE job SET checkpoint_json=%s{release}
                WHERE id=%s AND state='running' AND lease_token=%s AND cancel_requested=0""",
                (encode(self.data), self.id, self.token)).rowcount
            if changed != 1:
                raise ValueError("计划任务已取消或由其他请求接管。")

    def lookup(self, instruction, data):
        """按完整指令、入参和来源摘要精确匹配；命中仍走现有校验，不信任中间输出。"""
        key = digest([instruction, data])
        stage = data.get("stage")
        if stage in ("outline", "weekly_plan", "daily_plan", "review_overview", "review_sessions"):
            self.marker = key
        if stage == "weekly_plan" and data.get("windows"):
            self.week_batches.setdefault(data["windows"][0]["week"], set()).add(key)
        if stage == "daily_plan":
            self.week = data.get("batch", {}).get("week")
        hit = self.data["replies"].get(key)
        if hit is not None:
            self.reused += 1
            return key, json.loads(hit["body"])
        return key, None

    def record(self, key, reply):
        """模型返回后立即保存，避免本次预算刚好耗尽时再次付费。"""
        self.data["replies"][key] = dict(body=encode(reply), group=self.marker)
        self.save()

    def discard_week_batch(self, number):
        """只移除失败批次的缓存，续跑时可得到新的周目标。"""
        keys = self.week_batches.get(number, set())
        self.data["replies"] = {k: v for k, v in self.data["replies"].items() if v["group"] not in keys}

    def preview_weeks(self, weeks):
        """随下一次周进度一起落库。续跑时先保留尚未重新处理的后续周。"""
        previous = {w["week"]: w for w in self.data.get("preview_weeks", [])}
        previous.update({w["week"]: w for w in weeks})
        self.data["preview_weeks"] = [previous[n] for n in sorted(previous)]

    def failed_week(self, number):
        """清除失败的最后一批。尚未发出本周请求时，不能误删上周已通过的回复。"""
        if self.week == number:
            self.data["replies"] = {k: v for k, v in self.data["replies"].items()
                                    if v["group"] != self.marker}
        self.data.pop("draft", None)
        self._progress(number, missing=True)

    def completed(self, number):
        """补齐后撤销本周缺口，其他周仍待本次校验。"""
        self._progress(number, missing=False)

    def _progress(self, number, *, missing):
        """按周序处理，已完成数扣除前面的缺口，避免跳过第 13 周却显示完成 17 周。"""
        pending = set(self.data.get("pending_weeks", []))
        if missing:
            pending.add(number)
        else:
            pending.discard(number)
        self.data["pending_weeks"] = sorted(pending)
        self.data["completed"] = number - sum(n <= number for n in pending)
        self.save()

    def save_draft(self, result):
        """仅保留已经排齐并通过本机校验的草稿。复核中断时仍能只读查看且可续跑。"""
        draft = _saved_fields(result)
        draft["review"].update(status="unresolved", resumable=True)
        draft["schedule"] = dict(draft["schedule"], review_status="unresolved")
        self.data["draft"] = draft
        self.save()

    def pause(self, *, invalid=False):
        """已确认无效的最后一批不能永久重放。网络中断则保留已收到的全部回复。"""
        if invalid:
            self.data.pop("draft", None)
            self.data["replies"] = {k: v for k, v in self.data["replies"].items()
                                    if v["group"] != self.marker}
        self.save(pause=True)

    def finish(self, result):
        """完整版本、比赛关联、训练课次和任务成功状态一起提交，失败时整体撤回。"""
        with _transaction(self.path, write=True) as db:
            source = read_plan_inputs(self.path, focus=self.focus, transaction=db)
            if self.identity != _identity(source, db):
                raise ValueError("训练资料或档案已变化，本次计划未保存。")
            revision = _insert_revision(db, self.id, source, result)
            changed = db.execute("""UPDATE job SET state='succeeded',lease_token=NULL,lease_until=NULL,
                finished_at=%s,result_json=%s,checkpoint_json=NULL
                WHERE id=%s AND lease_token=%s AND state='running' AND cancel_requested=0""",
                (stamp(now_utc()), encode(dict(revision_id=revision)), self.id, self.token)).rowcount
            if changed != 1:
                raise ValueError("任务已失效，计划未保存。")
            return revision


@contextmanager
def plan_run(path, source, focus, model, seconds):
    """连接级互斥锁跨服务进程生效，进程退出即释放。等待模型时不占写事务。"""
    with connect(path) as owner:
        name = owner.execute("SELECT CONCAT('plan:',LEFT(SHA2(DATABASE(),256),48))").fetchone()[0]
        if owner.execute("SELECT GET_LOCK(%s,0)", (name,)).fetchone()[0] != 1:
            raise ValueError("已有训练计划正在生成，请勿重复提交。")
        run = PlanRun(path, source, focus, model, seconds)
        try:
            yield run
        except Exception as exc:
            # 授权、安全、日期或输入失效时撤回可见草稿；模型断线仍保留已验证的版本。
            if isinstance(exc, ValueError):
                run.data.pop("draft", None)
                run.data.pop("preview_weeks", None)
            run.pause()
            raise


def _saved_fields(result):
    """中间草稿与最终版本共用白名单，不含账号、历史训练明细和原始模型请求。"""
    # 只保存复现课表所需的结果，不把全部近期运动记录或模型请求写入版本。
    start = datetime.fromisoformat(result["outline"]["phases"][0]["start"])
    end = datetime.fromisoformat(result["task"]["last_date"])
    dates = {s["date"] for s in result["schedule"]["sessions"]}
    # 同日两练不能抵消漏排的一天。草稿和最终版本都必须覆盖每个日历日。
    if not dates or len(dates) != (end-start).days + 1 or any(
            (start + timedelta(days=i)).date().isoformat() not in dates for i in range(len(dates))):
        raise ValueError("课表日期不完整，未保存。")
    saved = {k: result[k] for k in ("model", "task", "outline", "weekly_load", "schedule", "sources")}
    review = result["review"]
    saved["review"] = {k: review[k] for k in ("status", "reason", "issues", "checked_ids", "sources", "gaps") if k in review}
    return saved


def _insert_revision(db, job_id, source, result):
    """在调用方写锁内分配版本。休息日、比赛和禁练日保留在整份日历，不虚构开练时间。"""
    revision = uuid4().hex
    task = result["task"]
    zone = ZoneInfo(task["timezone"])
    start = result["outline"]["phases"][0]["start"]
    end = task["last_date"]
    sessions = result["schedule"]["sessions"]
    version = db.execute("SELECT COALESCE(MAX(version),0)+1 FROM plan_revision WHERE profile_id=1").fetchone()[0]
    saved = _saved_fields(result)
    review = result["review"]
    checksum = digest(saved)
    snapshot = dict(rule_version_ids=[], fingerprint=source["fingerprint"], goals=source["links"], task=task)
    db.execute("""INSERT INTO plan_revision
        (id,profile_id,created_by_job_id,version,start_date,end_date,safety_epoch,content_hash,snapshot_json,result_json)
        VALUES(%s,1,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (revision, job_id, version, start, end, source["epoch"], checksum, encode(snapshot), encode(saved)))
    for link in source["links"]:
        db.execute("""INSERT INTO plan_revision_goal(revision_id,profile_id,goal_id,goal_version,is_focus)
                      VALUES(%s,1,%s,%s,%s)""", (revision, link["id"], link["version"], link["focus"]))
    seq = Counter()
    for row in sessions:
        if row["kind"] != "training":
            continue
        day = row["date"]
        seq[day] += 1
        local = datetime.fromisoformat(day + "T" + row["start"]).replace(tzinfo=zone)
        db.execute("""INSERT INTO planned_session
            (revision_id,session_key,local_date,seq_in_day,starts_at,duration_ms,data_json)
            VALUES(%s,%s,%s,%s,%s,%s,%s)""",
            (revision, row["id"], day, seq[day], stamp(local), row["duration_s"] * 1000, encode(row)))
    # 复核未通过的版本不可启用。审核一旦写入即冻结版本，必须在所有关联和课次之后写。
    passed = (review["status"] == result["schedule"]["review_status"] == "pass"
              and not any(i["level"] == "error" for i in review["issues"]))
    audit = dict(content_hash=checksum, hard_result="pass" if seq else "unknown",
                 semantic_result="pass" if passed and seq else "unavailable", report=saved["review"])
    db.execute("UPDATE plan_revision SET review_json=%s WHERE id=%s", (encode(audit), revision))
    return revision
