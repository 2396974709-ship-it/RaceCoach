# 安装与试用

在 Windows PowerShell 中进入仓库根目录。准备 Python 3.11、Node.js 24.12.0 和 MySQL Server 8.0。首次安装依赖需要联网。

## 1. 安装和构建

```powershell
py -3.11 -m venv .venv
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install --require-hashes -r requirements.lock
npm.cmd ci
npm.cmd run build
```

每次新开 PowerShell 窗口都要重新设置 `$py`。前端源文件位于 frontend/src，构建会生成 frontend/dist，并刷新首页的资源路径。

## 2. 启动数据库和网页

默认使用安装在 `C:\Program Files\MySQL\MySQL Server 8.0` 的程序，创建仅监听本机 33306 端口的独立实例。首次初始化前不要自行创建 data/mysql。

```powershell
& $py -m racecoach.local_mysql
& $py -m racecoach serve
```

打开 [训练记录](http://127.0.0.1:8765/) 或 [健康检查](http://127.0.0.1:8765/api/v1/health)。按 Ctrl+C 停止网页服务。数据库独立运行，配置保存在 data/mysql。切勿提交此目录。

若已有专用 MySQL 8 空库，可跳过独立实例。使用 utf8mb4、utf8mb4_0900_bin，给专用账号授予该库的读写、建表、修改表、索引、外键、视图和触发器权限。将 [mysql.example.ini](../mysql.example.ini) 复制为 data/external.ini，填写连接信息，执行 `& $py -m racecoach serve --db data/external.ini`。知识库命令中的 knowledge 后也要加 `--db data/external.ini`。请勿指向已有业务库。

## 3. 验证本地功能

1. 进入训练记录，选择新增训练，录入一次力量练习并保存，打开同一周的训练负荷查看练习量。
2. 在另一个窗口进入项目目录，执行下列命令。应看到《RaceCoach 示例手册》第一节及分圈记录的原文。

```powershell
$py = ".\.venv\Scripts\python.exe"
& $py -m racecoach knowledge import .\examples\knowledge.json
& $py -m racecoach knowledge search "分圈记录" --event 800 --keyword-only
```

[示例 JSON](../examples/knowledge.json) 中 source_key 标识资料，metadata 控制用途与权限，chunks 保存小标题、出处、正文和项目范围。示例只允许本地展示，无法支撑云端训练建议。

## 4. 可选功能

- **高驰**　在训练记录页选择地区后连接高驰，完成官方授权，再点击同步。凭据保存在 Windows 凭据管理器。高驰授权与同步默认直连，保留 `--coros-direct` 选项。必须经过代理时，用 `& $py -m racecoach serve --coros-proxy` 启动，仅高驰请求切换为使用本机代理配置。
- **DeepSeek**　复制 [.env.example](../.env.example) 为根目录下的 .env，填写自己的 DEEPSEEK_API_KEY 后重启服务。使用自有资料时另设 source_key，确认可以发送给模型后再将 allow_model 设为 true。按页面提示确认发送范围。长周期计划会多次调用模型。
- **向量检索**　以下命令下载指定版本的中文 BGE 模型，校验文件后为本地知识库建立向量索引。新导入资料后重新执行 build-vectors。

```powershell
& $py -m pip install -r requirements-vector.txt
& $py scripts/install_embedding.py
& $py -m racecoach knowledge build-vectors
& $py -m racecoach knowledge search "分圈记录" --event 800
```

## 5. 测试

前两条在构建后即可执行，无需连接 MySQL 或大模型。第三条需要先启动默认独立实例，测试专用账号会创建并清理随机测试库。

```powershell
node --test tests/training_plan_ui.test.mjs
& $py -m pytest -q tests/test_rrf.py tests/test_activity_period.py tests/test_plan_numbers.py tests/test_plan_pace.py tests/test_load_distribution.py tests/test_plan_repair.py
& $py -m pytest -q tests/test_public_example.py tests/test_scaffold.py tests/test_knowledge_import.py
```

完整后端测试使用 `& $py -m pytest -q`。测试运行前请确认使用独立测试配置。外部 MySQL 需要单独配置 RACECOACH_TEST_CONFIG，详见[测试库初始化](../tests/conftest.py)。
