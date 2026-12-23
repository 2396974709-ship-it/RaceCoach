"""每个集成测试使用独立的 MySQL 空库，绝不借用应用的正式连接。"""

import os
from configparser import RawConfigParser
from pathlib import Path
from uuid import uuid4

import pymysql
import pytest

from racecoach.local_mysql import ROOT


@pytest.fixture
def mysql_config(tmp_path):
    """用专属测试账号创建随机测试库，结束后只清理本用例创建的库和临时配置。"""
    source = Path(os.environ.get("RACECOACH_TEST_CONFIG", ROOT / "tests.ini"))
    config = RawConfigParser()
    with source.open(encoding="utf-8-sig") as file:
        config.read_file(file)
    if config["client"].get("database") or config["client"]["user"] != "racecoach_tests":
        pytest.fail("请配置 racecoach_tests 专用账号，不要指定正式数据库。")
    name = "rctest" + uuid4().hex
    path = tmp_path / "test.ini"
    with pymysql.connect(read_default_file=str(source), autocommit=True) as admin, admin.cursor() as cursor:
        cursor.execute(f"CREATE DATABASE {name} CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin")
        try:
            config["client"]["database"] = name
            with path.open("x", encoding="utf-8") as file:
                config.write(file)
            yield path
        finally:
            path.unlink(missing_ok=True)
            cursor.execute(f"DROP DATABASE {name}")
