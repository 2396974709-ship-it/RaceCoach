"""v5 → v6。一次性迁移计划与比赛的归属，断电后按已提交的结构和标志继续。"""

import re

from racecoach.storage.database import Connection, DatabaseLayoutError, statements


def _has(db: Connection, table: str, column: str) -> bool:
    """判断原子 ALTER 是否完成，不依赖受影响行数。"""
    return any(row[0] == column for row in db.execute(f"SHOW COLUMNS FROM {table}"))


def _constraint(db: Connection, table: str, name: str) -> bool:
    """检查已建外键或唯一约束，避免重新执行已提交的 DDL。"""
    return bool(db.execute("""SELECT 1 FROM information_schema.table_constraints
        WHERE table_schema=DATABASE() AND table_name=%s AND constraint_name=%s""", (table, name)).fetchone())


def upgrade_plans(db: Connection, sql: str, stage: str, copying: str, copied: str) -> None:
    """调用者持有建库锁。copying 和 copied 是与本版脚本绑定的两次中断恢复标志。"""
    cleanup, expand, fill, contract, guards = re.split(
        r"^-- (?:expand|backfill|contract|guards)$", sql, flags=re.MULTILINE)
    if stage not in (copying, copied):
        # 旧设计允许多份启用中计划，不能擅自替用户选择。
        if db.execute("""SELECT profile_id FROM race_goal WHERE active_revision_id IS NOT NULL
                         GROUP BY profile_id HAVING COUNT(*)>1""").fetchone():
            raise DatabaseLayoutError("同一档案有多份已启用的计划，请在旧版仅保留一份后重试。")
        db.execute("UPDATE racecoach_schema SET fingerprint=%s WHERE id=1", (copying,))
    if stage != copied:
        for command in statements(cleanup):
            db.execute(command)
        goal, revision, profile, link = statements(expand)
        if not _constraint(db, "race_goal", "uq_goal_owner"):
            db.execute(goal)
        if not _has(db, "plan_revision", "profile_id"):
            db.execute(revision)
        if not _has(db, "profile", "active_plan_revision_id"):
            db.execute(profile)
        marker = db.execute("""SELECT table_comment FROM information_schema.tables
            WHERE table_schema=DATABASE() AND table_name='plan_revision_goal'""").fetchone()
        if not marker:
            db.execute(link)
        elif marker != ("RaceCoach v6 plan_revision_goal",):
            raise DatabaseLayoutError("已有同名比赛关联表，停止升级。")

        # 回填与进度在一个事务中提交。异常退出时旧列仍在，重启可从这里重试。
        db.begin_write()
        if db.execute("SELECT 1 FROM plan_revision_goal LIMIT 1").fetchone():
            raise DatabaseLayoutError("发现未确认的比赛关联，停止升级。")
        for command in statements(fill):
            db.execute(command)
        if db.execute("""SELECT 1 FROM plan_revision r LEFT JOIN plan_revision_goal l
                ON l.revision_id=r.id AND l.goal_id=r.goal_id AND l.goal_version=r.goal_version
                AND l.profile_id=r.profile_id WHERE l.goal_id IS NULL LIMIT 1""").fetchone():
            raise DatabaseLayoutError("未能保留全部旧计划的比赛关系。")
        db.execute("UPDATE racecoach_schema SET fingerprint=%s WHERE id=1", (copied,))
        db.commit()

    revision, previous, link, profile, goal = statements(contract)
    if _has(db, "plan_revision", "goal_id"):
        db.execute(revision)
    if not _constraint(db, "plan_revision", "fk_previous_version"):
        db.execute(previous)
    if not _constraint(db, "plan_revision_goal", "fk_plan_link"):
        db.execute(link)
    if not _constraint(db, "profile", "fk_current_plan"):
        db.execute(profile)
    if _has(db, "race_goal", "active_revision_id"):
        db.execute(goal)
    # 只补齐尚未创建的触发器，避免重启时打开已经生效的写入保护。
    existing = {r[0] for r in db.execute("SHOW TRIGGERS")}
    for command in statements(guards):
        if command.startswith("CREATE VIEW") and db.execute(
            "SELECT 1 FROM information_schema.views WHERE table_schema=DATABASE() AND table_name='valid_plan_goals'"
        ).fetchone():
            continue
        trigger = re.match(r"CREATE TRIGGER (\w+)", command)
        if not trigger or trigger[1] not in existing:
            db.execute(command)
