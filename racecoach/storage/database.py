"""MySQL 连接、短事务和建库检查。配置路径指向带 [client] 的本地文件。"""

import json
import re
from configparser import Error as ConfigError, RawConfigParser
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

import pymysql
from pymysql.constants import CLIENT, FIELD_TYPE, SERVER_STATUS
from pymysql.converters import conversions

from racecoach.local_mysql import CLIENT as DEFAULT_CONFIG

SCHEMA_VERSION = 8
MIGRATION = Path(__file__).with_name("migrations") / "mysql.sql"
V3_TABLES = frozenset("""
    profile coros_connection sync_state coros_fitness_snapshot activity
    activity_revision intake_draft training_week_coverage race_goal race_entry
    plan_revision planned_session session_execution knowledge_document
    knowledge_chunk rule load_review job operation training_activity
""".split())
CONVERSATIONS = ("conversation", "conversation_message")
BUSINESS_TABLES = V3_TABLES.union(CONVERSATIONS, {"athlete_reference", "plan_revision_goal"})
DEFAULT_TIMEZONE = "Asia/Shanghai"


class DatabaseLayoutError(pymysql.DatabaseError):
    """连接配置、库身份或结构版本与当前应用不匹配。"""


class Row(tuple):
    """保留数据库列顺序，也支持按列名读取和 dict(row) 转换。"""

    def __new__(cls, pairs):
        """接收 PyMySQL 字典游标提供的列名和值，构造同时支持解包的记录。"""
        fields = dict(pairs)
        row = super().__new__(cls, fields.values())
        row.fields = fields
        return row

    def keys(self):
        """返回列名，供列表接口转成字典。"""
        return self.fields.keys()

    def __getitem__(self, key):
        """支持列名、数字下标和切片。"""
        return self.fields[key] if isinstance(key, str) else super().__getitem__(key)


class Cursor(pymysql.cursors.DictCursor):
    """所有查询使用相同的具名结果行。"""

    dict_type = Row

    def fetchall(self) -> list[Row]:
        """驱动无结果时可能返回空元组。查询接口统一返回列表，空结果也不例外。"""
        return super().fetchall() or []


class Connection(pymysql.connections.Connection):
    """复用 PyMySQL 参数绑定，给业务层返回已执行的缓冲游标。"""

    def execute(self, sql: str, args=None) -> Cursor:
        """执行参数化语句，返回结果游标或受影响行数所在的游标。"""
        cursor = self.cursor()
        cursor.execute(sql, args)
        return cursor

    def executemany(self, sql: str, rows) -> Cursor:
        """批量写入调用方已验证的数据，和外层事务一起提交。"""
        cursor = self.cursor()
        cursor.executemany(sql, list(rows))
        return cursor

    def begin_write(self) -> None:
        """串行处理本地单用户的多步写入，避免两次请求同时查重、计算版本或确认归课。"""
        self.begin()
        # 锁住一条固定存在的记录，即使首次使用时档案还不存在也能互斥。普通查询无需取得该锁。
        if not self.execute("SELECT id FROM racecoach_schema WHERE id=1 FOR UPDATE").fetchone():
            raise DatabaseLayoutError("缺少 RaceCoach 版本记录。")


def settings(path: Path) -> dict:
    """读取 MySQL 配置，拒绝缺失配置，避免驱动回退到系统默认账号。"""
    config = RawConfigParser()
    try:
        with path.open(encoding="utf-8-sig") as file:
            config.read_file(file)
        section = config["client"]
        values = {key: section[key] for key in ("user", "password", "host", "database")}
        values["port"] = section.getint("port", 3306)
    except (KeyError, ValueError, OSError, ConfigError) as error:
        raise DatabaseLayoutError("无法读取 MySQL 连接配置，请检查 --db 指向的文件。") from error
    if not all(values.values()) or not re.fullmatch("[a-zA-Z0-9_]{1,64}", values["database"]):
        raise DatabaseLayoutError("MySQL 配置不完整或数据库名称无效。")
    return values


@contextmanager
def connect(path: Path):
    """打开指定 MySQL 库。显式事务正常返回时提交，异常时回滚并始终关闭连接。"""
    # MySQL DATE 在应用接口沿用 YYYY-MM-DD 字符串，时间戳保留原有 UTC 精度和偏移。
    db = Connection(**settings(path), cursorclass=Cursor, charset="utf8mb4", autocommit=True,
                    conv={**conversions, FIELD_TYPE.DATE: None}, client_flag=CLIENT.FOUND_ROWS,
                    connect_timeout=5, read_timeout=30, write_timeout=30)
    try:
        db.execute("SET SESSION transaction_isolation='REPEATABLE-READ', innodb_lock_wait_timeout=5, "
                   "default_storage_engine='InnoDB', sql_mode='STRICT_ALL_TABLES,NO_ZERO_DATE,NO_ZERO_IN_DATE,NO_ENGINE_SUBSTITUTION'")
        yield db
        if db.server_status & SERVER_STATUS.SERVER_STATUS_IN_TRANS:
            db.commit()
    except BaseException:
        if db.open:
            db.rollback()
        raise
    finally:
        if db.open:
            db.close()


def schema_version(db: Connection) -> int:
    """查询版本标记。服务健康检查只读，不会在错误的空库里重建表。"""
    row = db.execute("SELECT version FROM racecoach_schema WHERE id=1").fetchone()
    return row[0] if row else 0


def ensure_local_profile(db: Connection) -> None:
    """在当前事务里初始化本机档案，保留已存在的时区及设置。"""
    db.execute("""
        INSERT INTO profile(id,version,timezone,safety_state,safety_epoch) VALUES (1,1,%s,'clear',0)
        ON DUPLICATE KEY UPDATE id=id
    """, (DEFAULT_TIMEZONE,))


def statements(script: str):
    """按建库脚本的 DELIMITER 分句，保留触发器内部的分号。"""
    delimiter = ";"
    lines = []
    for line in script.splitlines():
        if line.startswith("DELIMITER "):
            delimiter = line.split()[1]
        elif line.strip() and not line.lstrip().startswith("--"):
            lines.append(line)
            if line.rstrip().endswith(delimiter):
                yield "\n".join(lines).rstrip()[:-len(delimiter)]
                lines.clear()
    if lines:
        raise DatabaseLayoutError("MySQL 建库脚本不完整。")


def _upgrade_profile(db: Connection, sql: str, pending: str, resume: bool) -> None:
    """DDL 单独提交。回填和进度标记在同一事务，崩溃重启不会重复插入成绩。"""
    from racecoach.storage.profile_rows import copy_legacy_profile

    add_columns, create_records, remove_old = statements(sql)
    columns = {r[0] for r in db.execute("SHOW COLUMNS FROM profile")}
    marker = db.execute("""SELECT table_comment FROM information_schema.tables
        WHERE table_schema=DATABASE() AND table_name='athlete_reference'""").fetchone()
    if marker and marker != ("RaceCoach v5 athlete_reference",):
        raise DatabaseLayoutError("个人成绩表名称冲突，已停止升级。")
    if not resume:
        if "data_json" not in columns:
            raise DatabaseLayoutError("旧档案字段缺失，已停止升级。")
        if "coros_profile_json" not in columns:
            db.execute(add_columns)
        if not marker:
            db.execute(create_records)
        db.begin_write()
        row = db.execute("SELECT data_json FROM profile WHERE id=1 FOR UPDATE").fetchone()
        if db.execute("SELECT 1 FROM athlete_reference LIMIT 1").fetchone():
            raise DatabaseLayoutError("检测到未核验的成绩，拒绝覆盖。")
        if row:
            copy_legacy_profile(db, json.loads(row[0]))
        db.execute("UPDATE racecoach_schema SET fingerprint=%s WHERE id=1", (pending,))
        db.commit()
    elif not marker or "coros_profile_json" not in columns:
        raise DatabaseLayoutError("升级中断后未找到已核对的档案结构。")
    if "data_json" in columns:
        if resume:
            # 旧服务若在故障期间又修改了原始资料，必须停止，避免删除尚未迁移的修改。
            row = db.execute("SELECT data_json FROM profile WHERE id=1").fetchone()
            if row:
                copy_legacy_profile(db, json.loads(row[0]), verify_only=True)
        db.execute(remove_old)


def migrate(path: Path) -> None:
    """核对旧库身份后依次升级会话、档案、比赛关联与知识索引。保留每一版脚本，旧版本指纹不变。"""
    script = MIGRATION.read_text(encoding="utf-8")
    upgrade = MIGRATION.with_name("004_conversation.sql").read_text(encoding="utf-8")
    original = sha256(script.encode()).hexdigest()
    profile_sql = MIGRATION.with_name("005_profile.sql").read_text(encoding="utf-8")
    v4 = sha256((script + upgrade).encode()).hexdigest()
    fingerprint = sha256((script + upgrade + profile_sql).encode()).hexdigest()
    pending = sha256(("verified:" + fingerprint).encode()).hexdigest()
    plan_sql = MIGRATION.with_name("006_plan_goals.sql").read_text(encoding="utf-8")
    v6 = sha256((script + upgrade + profile_sql + plan_sql).encode()).hexdigest()
    stage_sql = MIGRATION.with_name("007_training_stage.sql").read_text(encoding="utf-8")
    v7 = sha256((script + upgrade + profile_sql + plan_sql + stage_sql).encode()).hexdigest()
    vector_sql = MIGRATION.with_name("008_knowledge_vector.sql").read_text(encoding="utf-8")
    v8 = sha256((v7 + vector_sql).encode()).hexdigest()
    copying = sha256(("copying:" + v6).encode()).hexdigest()
    copied = sha256(("copied:" + v6).encode()).hexdigest()
    with connect(path) as db:
        # 命名锁在 DDL 隐式提交后仍有效，连接关闭时自动释放。
        if db.execute("SELECT GET_LOCK(SHA2(DATABASE(),256),30)").fetchone()[0] != 1:
            raise DatabaseLayoutError("另一个进程正在建库，请稍后重试。")
        tables = {row[0] for row in db.execute("SHOW TABLES")}
        if not tables:
            for sql in statements(script):
                db.execute(sql)
            db.execute("INSERT INTO racecoach_schema(id,version,fingerprint) VALUES(1,%s,%s)",
                       (3, original))
            tables = {row[0] for row in db.execute("SHOW TABLES")}
        # 向量表独立于旧版结构。旧库升级中断时允许表已创建，核对后再登记版本。
        has_vectors = "knowledge_vector" in tables
        tables.discard("knowledge_vector")
        required = BUSINESS_TABLES | {"racecoach_schema", "knowledge_fts", "available_rule", "confirmed_activity_revision"}
        v6_objects = {"plan_revision_goal", "valid_plan_goals"}
        required = required | v6_objects
        optional = {*CONVERSATIONS, "athlete_reference", *v6_objects}
        if tables - optional != required - optional:
            raise DatabaseLayoutError("当前 MySQL 库不属于 RaceCoach 或结构不完整，已停止初始化。")
        row = db.execute("SELECT version,fingerprint FROM racecoach_schema WHERE id=1").fetchone()
        triggers = {r[0] for r in db.execute("SELECT trigger_name FROM information_schema.triggers "
                                              "WHERE trigger_schema=DATABASE()")}
        old = set(re.findall(r"CREATE TRIGGER (\w+)", script))
        retained = old - set(re.findall(r"DROP TRIGGER IF EXISTS (\w+)", plan_sql))
        current = retained | set(re.findall(r"CREATE TRIGGER (\w+)", plan_sql))
        upgrading = row in ((5, copying), (5, copied))
        recent = ((6, v6), (7, v7), (8, v8))
        expected = current if row in recent else retained if upgrading else old
        if not expected <= triggers or (not upgrading and row not in recent and tables & v6_objects):
            raise DatabaseLayoutError("MySQL 触发器与当前项目不匹配。")
        if row == (3, original):
            # MySQL 每条 DDL 独立提交。断电重试时仅跳过本次迁移已创建的表。
            for name, sql in zip(CONVERSATIONS, statements(upgrade), strict=True):
                if name in tables:
                    marker = db.execute("""SELECT table_comment FROM information_schema.tables
                        WHERE table_schema=DATABASE() AND table_name=%s""", (name,)).fetchone()
                    if marker != (f"RaceCoach v4 {name}",):
                        raise DatabaseLayoutError("会话表名称冲突，已停止升级。")
                else:
                    db.execute(sql)
            db.execute("UPDATE racecoach_schema SET version=%s,fingerprint=%s WHERE id=1",
                       (4, v4))
            row = (4, v4)
            tables.update(CONVERSATIONS)
        if row in ((4, v4), (4, pending)) and required - {"athlete_reference"} - v6_objects <= tables:
            _upgrade_profile(db, profile_sql, pending, row == (4, pending))
            db.execute("UPDATE racecoach_schema SET version=%s,fingerprint=%s WHERE id=1",
                       (5, fingerprint))
            row = (5, fingerprint)
            tables.add("athlete_reference")
        if (row == (5, fingerprint) or upgrading) and required - v6_objects <= tables:
            from racecoach.storage.plan_upgrade import upgrade_plans

            upgrade_plans(db, plan_sql, row[1], copying, copied)
            if not current <= {r[0] for r in db.execute("SHOW TRIGGERS")}:
                raise DatabaseLayoutError("比赛计划约束不完整，停止升级。")
            db.execute("UPDATE racecoach_schema SET version=%s,fingerprint=%s WHERE id=1",
                       (6, v6))
            row = (6, v6)
            tables.update(v6_objects)
        if row in recent and tables == required:
            # ALTER 自动提交。若随后断电，重启时先核对列定义再补记版本。
            columns = {r[0]: r[1] for r in db.execute("SHOW COLUMNS FROM profile")
                       if r[0] in ("recent_stage", "stage_duration")}
            if not columns and row == (6, v6):
                db.execute(next(iter(statements(stage_sql))))
            elif columns != dict(re.findall(r"add column (\w+) (enum\(.+?\))", stage_sql.lower())):
                raise DatabaseLayoutError("近期训练阶段字段与项目不匹配。")
            if row == (6, v6):
                db.execute("UPDATE racecoach_schema SET version=%s,fingerprint=%s WHERE id=1", (7, v7))
            if not has_vectors:
                if row == (8, v8):
                    raise DatabaseLayoutError("知识向量表缺失。")
                db.execute(next(iter(statements(vector_sql))))
            columns = {c[0]: (c[1], c[3]) for c in db.execute("SHOW COLUMNS FROM knowledge_vector")}
            if columns != {"input_hash": ("char(64)", "PRI"), "model_key": ("varchar(128)", "PRI"),
                           "dimensions": ("int unsigned", ""), "embedding": ("blob", "")}:
                raise DatabaseLayoutError("知识向量表结构不匹配。")
            if row != (8, v8):
                db.execute("UPDATE racecoach_schema SET version=%s,fingerprint=%s WHERE id=1", (8, v8))
        else:
            raise DatabaseLayoutError("MySQL 结构版本与当前项目不匹配。")


def prepare_database(path: Path) -> None:
    """服务和知识导入共用同一套建库及版本检查。"""
    migrate(path)
