"""验证备赛版本递增、课表审核和日期变更在 MySQL 触发器中的行为。"""

from hashlib import sha256

import pymysql
import pytest

from racecoach.storage.database import (
    MIGRATION, Connection, DatabaseLayoutError, connect, ensure_local_profile, migrate, statements,
)
from racecoach.storage.race_goals import list_goals


def test_plan_activation_and_race_changes(mysql_config):
    """未审核的计划不能启用。审核通过后可以启用，比赛改期必须增加备赛版本。"""
    migrate(mysql_config)
    with connect(mysql_config) as db:
        db.begin_write()
        ensure_local_profile(db)
        db.execute("INSERT INTO race_goal(id,profile_id,primary_event_m) VALUES('g',1,800)")
        db.execute("""INSERT INTO race_entry(id,goal_id,event_m,stage,local_date,seq_in_day,status)
                      VALUES('r','g',800,'final','2027-05-02',1,'scheduled')""")
        assert db.execute("SELECT version FROM race_goal").fetchone()[0] == 2
        db.execute("""INSERT INTO job(id,profile_id,kind,state,deadline_at,input_json,result_json,finished_at)
                      VALUES('j',1,'plan','succeeded','2026-12-14','{}','{}','2026-12-13')""")
        db.execute("""INSERT INTO plan_revision(id,profile_id,created_by_job_id,version,
                      start_date,end_date,safety_epoch,content_hash,snapshot_json,result_json)
                      VALUES('p',1,'j',1,'2027-05-01','2027-05-02',0,'abc','{"rule_version_ids":[]}','{}')""")
        db.execute("""INSERT INTO plan_revision_goal(revision_id,profile_id,goal_id,goal_version,is_focus)
                      VALUES('p',1,'g',2,1)""")
        assert db.execute("SELECT duration_days FROM plan_revision").fetchone()[0] == 2
        db.execute("""INSERT INTO planned_session VALUES ('p','s','2027-05-01',1,'2027-05-01T08:00:00Z',10000,'{}')""")
        with pytest.raises(pymysql.Error, match="plan_version_not_ready"):
            db.execute("UPDATE profile SET active_plan_revision_id='p'")
        db.execute("""UPDATE plan_revision SET review_json=
                      '{"hard_result":"pass","semantic_result":"pass","content_hash":"abc"}'""")
        db.execute("UPDATE profile SET active_plan_revision_id='p'")
        db.execute("UPDATE race_entry SET local_date='2027-05-03'")
        assert db.execute("SELECT version FROM race_goal").fetchone()[0] == 3
        assert db.execute("SELECT active_plan_revision_id FROM profile").fetchone() == ("p",)


REVIEW = """UPDATE plan_revision SET review_json=
          '{"hard_result":"pass","semantic_result":"pass","content_hash":"abc"}' WHERE id=%s"""


def _goals(db):
    """登记两个独立目标和一个成功的排课任务，第二场比第一场晚四个月。"""
    ensure_local_profile(db)
    db.execute("""INSERT INTO job(id,profile_id,kind,state,deadline_at,input_json,result_json,finished_at)
        VALUES('j',1,'plan','succeeded','2026-12-14','{}','{}','2026-12-13')""")
    for goal, day in (("a", "2027-04-10"), ("b", "2027-08-10")):
        db.execute("INSERT INTO race_goal(id,profile_id,primary_event_m) VALUES(%s,1,800)", (goal,))
        db.execute("""INSERT INTO race_entry(id,goal_id,event_m,stage,local_date,seq_in_day,status)
                      VALUES(%s,%s,800,'final',%s,1,'scheduled')""", (goal, goal, day))


def _old_plans(path, both_active=False):
    """按 v5 真实结构写入两个编号同为 1 的历史版本，保留课次和审核。"""
    scripts = [p.read_text(encoding="utf8") for p in (
        MIGRATION, MIGRATION.with_name("004_conversation.sql"), MIGRATION.with_name("005_profile.sql"))]
    with connect(path) as db:
        for script in scripts:
            for sql in statements(script):
                db.execute(sql)
        db.execute("INSERT INTO racecoach_schema(id,version,fingerprint) VALUES(1,5,%s)",
                   (sha256("".join(scripts).encode()).hexdigest(),))
        _goals(db)
        for goal, day in (("a", "2027-04-10"), ("b", "2027-08-10")):
            db.execute("""INSERT INTO plan_revision(id,goal_id,goal_version,created_by_job_id,version,
                  start_date,end_date,safety_epoch,content_hash,snapshot_json,result_json)
                  VALUES(%s,%s,2,'j',1,'2027-04-01',%s,0,'abc','{"rule_version_ids":[]}','{}')""", (goal, goal, day))
            db.execute("""INSERT INTO planned_session VALUES
                       (%s,'s','2027-04-01',1,'2027-04-01T08:00:00Z',10000,'{}')""", (goal,))
            db.execute(REVIEW, (goal,))
            if both_active or goal == "b":
                db.execute("UPDATE race_goal SET active_revision_id=%s WHERE id=%s", (goal, goal))


def test_plan_resume_and_legacy_mapping(mysql_config, monkeypatch):
    """连续中断时依次验证结构扩展、事务回滚、旧列清理和触发器恢复。"""
    _old_plans(mysql_config)
    execute = Connection.execute

    def interrupt(self, sql, args=None):
        """在数据库执行指定语句之前模拟进程退出。"""
        if sql.startswith(fault):
            raise pymysql.OperationalError("interrupted")
        return execute(self, sql, args)

    with monkeypatch.context() as patch:
        patch.setattr(Connection, "execute", interrupt)
        for fault in ("ALTER TABLE profile ADD active", "UPDATE profile p JOIN race_goal",
                      "ALTER TABLE plan_revision ADD CONSTRAINT", "CREATE TRIGGER plan_active_requires_review",
                      "UPDATE racecoach_schema SET version="):
            with pytest.raises(pymysql.OperationalError, match="interrupted"):
                migrate(mysql_config)
    migrate(mysql_config)
    migrate(mysql_config)
    with connect(mysql_config) as db:
        assert db.execute("SELECT COUNT(DISTINCT version) FROM plan_revision").fetchone() == (2,)
        assert db.execute("SELECT COUNT(*) FROM planned_session").fetchone() == (2,)
        assert db.execute("SELECT revision_id,goal_id,legacy_version FROM plan_revision_goal ORDER BY goal_id").fetchall() == [
            ("a", "a", 1), ("b", "b", 1)]
    assert {g["id"]: g["active_revision_id"] for g in list_goals(mysql_config)["goals"]} == {"a": None, "b": "b"}


def test_two_old_active_plans_stop_before_changes(mysql_config):
    """原库同时启用了两份计划时，迁移不得猜测该留下哪一份。"""
    _old_plans(mysql_config, both_active=True)
    with pytest.raises(DatabaseLayoutError, match="多份"):
        migrate(mysql_config)
    with connect(mysql_config) as db:
        assert db.execute("SELECT version FROM racecoach_schema").fetchone() == (5,)
        assert db.execute("SELECT COUNT(active_revision_id) FROM race_goal").fetchone() == (2,)


def test_two_goals_one_plan(mysql_config):
    """只允许一个重点，非重点比赛改期也会阻止过期计划再次启用。"""
    migrate(mysql_config)
    with connect(mysql_config) as db:
        db.begin_write()
        _goals(db)
        db.execute("""INSERT INTO plan_revision(id,profile_id,created_by_job_id,version,
                  start_date,end_date,safety_epoch,content_hash,snapshot_json,result_json)
                  VALUES('p',1,'j',1,'2027-04-01','2027-08-10',0,'abc','{"rule_version_ids":[]}','{}')""")
        db.execute("""INSERT INTO planned_session VALUES
                     ('p','s','2027-04-01',1,'2027-04-01T08:00:00Z',10000,'{}')""")
        link = """INSERT INTO plan_revision_goal(revision_id,profile_id,goal_id,goal_version,is_focus)
                  VALUES('p',1,%s,%s,%s)"""
        with pytest.raises(pymysql.Error, match="closed_plan_goal"):
            db.execute(link, ("a", 1, 1))
        db.execute(link, ("a", 2, 1))
        with pytest.raises(pymysql.Error, match="invalid_plan_review"):
            db.execute(REVIEW, ("p",))
        with pytest.raises(pymysql.IntegrityError):
            db.execute(link, ("b", 2, 1))
        db.execute(link, ("b", 2, 0))
        db.execute(REVIEW, ("p",))
        with pytest.raises(pymysql.Error, match="immutable_plan_goal"):
            db.execute("DELETE FROM plan_revision_goal WHERE goal_id='a'")
        db.execute("UPDATE profile SET active_plan_revision_id='p'")
        db.commit()
        assert [g["active_revision_id"] for g in list_goals(mysql_config)["goals"]] == ["p", "p"]
        db.execute("UPDATE profile SET active_plan_revision_id=NULL")
        db.execute("UPDATE race_entry SET local_date='2027-08-11' WHERE goal_id='b'")
        with pytest.raises(pymysql.Error, match="plan_version_not_ready"):
            db.execute("UPDATE profile SET active_plan_revision_id='p'")
