"""为 Windows 单机开发初始化独立 MySQL 8 实例，不改动系统的 MySQL 服务。"""

import os
import secrets
import socket
import subprocess
import time
from pathlib import Path

import pymysql

ROOT = Path(__file__).resolve().parents[1] / "data" / "mysql"
CLIENT = ROOT / "client.ini"
BASE = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "MySQL" / "MySQL Server 8.0"
SERVER = BASE / "bin" / "mysqld.exe"
PORT = 33306


def _options() -> list[str]:
    """限定实例的目录、端口和监听地址，不加载全局 my.ini 或启用其他网络入口。"""
    return [str(SERVER), "--no-defaults", f"--basedir={BASE}", f"--datadir={ROOT / 'instance'}",
            f"--log-error={ROOT / 'server.log'}", "--bind-address=127.0.0.1", f"--port={PORT}",
            "--mysqlx=OFF", "--skip-log-bin", "--innodb-buffer-pool-size=128M",
            "--collation-server=utf8mb4_0900_bin"]


def _initialize() -> None:
    """仅在空目录初始化。随机密码只写入当前用户可读的本地配置，不通过命令行传递。"""
    ROOT.mkdir(parents=True, exist_ok=False)
    owner = subprocess.check_output(["whoami"], text=True).strip()
    subprocess.run(["icacls", str(ROOT), "/inheritance:r", "/grant:r", f"{owner}:(OI)(CI)F"],
                   check=True, stdout=subprocess.DEVNULL)
    subprocess.run([*_options(), "--initialize"], check=True, creationflags=subprocess.CREATE_NO_WINDOW)
    statements = ["CREATE DATABASE racecoach CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin"]
    for user, name, database in (("root", "admin", ""), ("racecoach", "client", "racecoach"),
                                 ("racecoach_tests", "tests", "")):
        password = secrets.token_hex(32) + "Xz7!"
        config = f"[client]\nhost=127.0.0.1\nport={PORT}\nuser={user}\npassword={password}\ndatabase={database}\n"
        (ROOT / f"{name}.ini").write_text(config, encoding="utf-8")
        if user == "root":
            statements.append(f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{password}'")
        else:
            statements.append(f"CREATE USER '{user}'@'127.0.0.1' IDENTIFIED BY '{password}'")
    # 应用账号只能操作正式库，测试账号只能管理带专用前缀的临时数据库。
    statements.extend([
        "GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, REFERENCES, CREATE VIEW, SHOW VIEW, "
        "TRIGGER ON racecoach.* TO 'racecoach'@'127.0.0.1'",
        "GRANT ALL ON `rctest%`.* TO 'racecoach_tests'@'127.0.0.1'",
    ])
    (ROOT / "bootstrap.sql").write_text(";\n".join(statements) + ";\n", encoding="utf-8")


def start() -> None:
    """启动项目的 MySQL，等待可登录后才返回。已有服务或其他端口占用者不会被关闭。"""
    if not SERVER.is_file():
        raise RuntimeError("找不到 MySQL Server 8.0，可通过 --db 指定外部 MySQL 配置。")
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", PORT)) == 0:
            if not CLIENT.exists():
                raise RuntimeError("33306 已被占用，无法初始化项目实例。")
            return
    if not ROOT.exists():
        _initialize()
    if not CLIENT.exists():
        raise RuntimeError("独立实例目录不完整，请检查 data/mysql/server.log。")
    init = ROOT / "bootstrap.sql"
    options = _options()
    if init.exists():
        options.append(f"--init-file={init}")
    process = subprocess.Popen(options, creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        if process.poll() is not None:
            break
        time.sleep(0.2)
        try:
            with pymysql.connect(read_default_file=str(CLIENT), connect_timeout=2):
                init.unlink(missing_ok=True)
                return
        except pymysql.Error:
            continue
    raise RuntimeError("独立 MySQL 启动失败，请检查 data/mysql/server.log。")


if __name__ == "__main__":
    start()
    print("RaceCoach MySQL 已启动，监听 127.0.0.1:33306。")
