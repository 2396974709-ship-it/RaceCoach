# RaceCoach｜中长跑训练负荷分析与个性化备赛计划

**RaceCoach 结合高驰训练记录、运动员反馈和专业训练资料，分析近期负荷，围绕比赛目标制定阶段计划、每周负荷和每日课表。**

RaceCoach 适用于 800 米至 10000 米场地项目，重点关注 800 米、1500 米运动员的短距离高速跑、力量训练和兼项备赛。

注：高驰为国内运动科技公司，旗下高驰手表可记录佩戴者运动信息（跑步、力量训练、游泳、骑行等）

[一页项目介绍](docs/overview.png) · [安装与试用](docs/setup.md) · [Agent 工作流程](racecoach/skills/README.md)

## 技术栈

| 模块 | 技术 |
| --- | --- |
| 前端与后端 | Python、FastAPI、MySQL |
| Agent | DeepSeek、按需加载的 Skill、工具权限控制、会话摘要 |
| 知识检索 | MySQL 全文检索、BGE 中文向量模型、RRF 排序 |
| 运动数据接入 | 高驰 MCP、OAuth 2.0、Windows 凭据管理器 |

## 中距离训练的负荷评估与备赛需求

[高驰 EvoLab](https://support.coros.com/hc/en-us/articles/18693067484180-EvoLab) 使用心率和运动时间计算训练负荷。短距离高速跑可能在心率充分上升前就已结束。仅凭设备评分，很难看出每趟跑动的强度、趟间恢复情况和力量练习量。

RaceCoach 保留高驰负荷，按**训练目的、逐趟强度、恢复时间和动作练习量**补充分析。制定备赛计划时，系统将这些数据与运动员的训练经历、比赛日期和知识库中的训练原则结合，确定各阶段的训练重点和负荷分配。

## 核心功能

### 1. 个性化训练计划生成

运动员档案记录训练经历、当前状态、近期训练阶段和可用训练条件。个人成绩可以随时补充。系统结合近 12 周的训练汇总和近 4 周的逐课记录，评估运动员已有的训练基础。

![运动员档案中的训练状态、训练经历和排课所需信息](docs/screenshots/profile.png)

备赛计划支持主项、兼项、预赛和决赛。系统将多场比赛纳入同一份计划，以主项为重点，结合各场比赛的日期安排训练和恢复。

![备赛计划中的主项、兼项、比赛日期、目标成绩和训练计划生成入口](docs/screenshots/plan.png)

| 排课步骤 | 处理方式 |
| --- | --- |
| 划分训练阶段 | 结合已有训练基础、剩余备赛时间和专项资料，确定各阶段的起止日期与训练重点。 |
| 制定每周负荷 | 结合近期实际负荷与适用的训练原则、课例，同时制定周目标和各训练目的的练习量。 |
| 安排每日训练 | 根据可用时间和场地安排课次，列出热身、主练和放松。主练部分标明组数、趟数、距离或时长、强度及恢复方式。 |
| 核对整份计划 | 程序从每日课表复算周跑量和训练分布，核对比赛日期与恢复间隔。模型结合课表和重新检索的资料进行复核。 |

### 2. 多维度训练负荷分析

周报按各项指标原有的单位分别统计，运动员可以逐课核对数据来源。

| 维度 | 统计方式 |
| --- | --- |
| 跑量与课次 | 已确认跑量和估算跑量分开展示。多条高驰活动合并为一堂课后，原记录不再重复累计。 |
| 短跑与间歇 | 按目的和强度汇总趟数、距离、用时及恢复时间，保留逐趟差异。 |
| 力量、技术与体能 | 按动作记录组数、每组次数、负重、距离或时长。 |
| 主观负荷与高驰负荷 | 全课时长（分钟）乘以全课用力评分得到主观负荷，缺少任一项时留空。高驰负荷独立展示。 |
| 恢复与训练分布 | 从上一堂课结束到下一堂课开始计算恢复间隔，跨周统计连续训练天数。 |

### 3. 训练问答与单课分析

**训练问答**从本地知识库检索资料，核对每条结论与原文的对应关系。回答中的编号指向参考资料，便于用户回查出处。

**单课分析**先由用户确认具体训练，再由程序计算本课指标。模型结合训练事实和适用资料解释完成情况。用户可以展开本课数据，核对分析依据。

![训练问答页面展示最大摄氧量的解释和引用编号](docs/screenshots/chat.png)

### 4. 高驰数据同步与训练补录

用户在高驰官方页面授权后，可以手动同步活动、分圈及可用的体能数据。首次同步覆盖近 12 周，后续按进度增量同步。训练记录按日期和时段展示，支持按运动类型与时间范围筛选。

![高驰同步结果、活动筛选和同一时段的多选归课入口](docs/screenshots/records.png)

- **多选归课**将同一天、同一时段的多条活动合并为一堂课，支持逐趟确认距离、目的和强度。
- **补充训练详情**保留高驰原始记录，支持查看分圈、标记休息圈和补充动作练习量。
- **新增训练**用于记录手表漏记的整堂课。手动记录与同步活动按日期统一展示。

## 系统架构图

```mermaid
flowchart TD
    UI["TypeScript 网页"] --> API["FastAPI 本机服务"]
    API --> Sync["活动同步与补录"]
    COROS["高驰 MCP"] --> Sync
    Sync --> DB[("MySQL · 训练记录、档案与比赛目标")]
    DB --> Load["Python · 计算训练负荷与恢复间隔"]
    API --> Chat["训练问答与单课分析"]
    API --> Plan["备赛计划生成"]
    Load --> Chat
    Load --> Plan
    DB --> Plan
    KB[("已授权的本地知识库")] --> KW["关键词检索"]
    KB --> Vec["BGE 向量检索"]
    KW --> RRF["RRF 合并排名与去重"]
    Vec --> RRF
    RRF --> Chat
    RRF --> Plan
    Chat --> Agent["按步骤加载 Skill、调用 DeepSeek"]
    Plan --> Agent
    Agent --> Check["程序校验与模型复核"]
    Check --> Result["保存结果并在页面展示"]
```

## 核心工程设计

### Agent 工程与上下文管理

[统一注册 5 个业务工具](racecoach/application/agent_tools.py)，限定每一步能调用的工具和可读取的数据。[Skill 加载器](racecoach/application/skills.py)按当前任务和步骤读取指令与示例。追问时结合历史改写查询，对话积累到阈值后[压缩早期内容](racecoach/application/chat_summary.py)，保留近期对话。

### RAG 混合检索

模型将同一问题改写为多种搜法。[检索模块](racecoach/storage/knowledge_search.py)分别查找关键词匹配和语义相近的片段，再以 [RRF](racecoach/domain/rrf.py) 合并排名。同一片段只展示一次。程序核对资料版本、权限和引用编号，模型逐条检查原文能否支持结论。

### MCP 接入与数据处理

[高驰授权](racecoach/application/coros_auth.py)采用 OAuth 2.0 ，凭据保存在 Windows 凭据管理器。[同步任务](racecoach/application/coros_sync.py)按日期分批读取活动，识别重复提交并保存进度。原始活动与补充内容分别保留版本，供[负荷计算](racecoach/domain/training_load.py)和[恢复间隔检查](racecoach/domain/load_distribution.py)使用。

### 复杂任务编排与容错

[组装运动员数据](racecoach/storage/plan_inputs.py) → [评估与大纲](racecoach/application/plan_preview.py) → [周目标](racecoach/application/weekly_plan.py) → [每日排课](racecoach/application/daily_plan.py) → [整份计划复核](racecoach/application/plan_evaluation.py)。

任务保存阶段进度，恢复时复用仍有效的结果。单个字段出错时，[局部纠错](racecoach/application/plan_repair.py)只允许修改指定位置。某堂课缺少可用依据时，可尝试相同目的的其他练法。仍无法解决时标记缺项，继续安排后续日期。完整草稿与复核结果分别保存，便于定位问题。

## 快速启动

本项目在 Windows 上运行，依赖 Python 3.11、Node.js 24.12.0 和 MySQL Server 8.0。以下命令在仓库根目录的 PowerShell 中执行，默认使用独立的本机 MySQL 实例。

```powershell
py -3.11 -m venv .venv
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install --require-hashes -r requirements.lock
npm.cmd ci
npm.cmd run build
& $py -m racecoach.local_mysql
& $py -m racecoach serve
```

服务启动后，浏览器可访问 [RaceCoach 本地页面](http://127.0.0.1:8765)。无需外部账号即可手动新增训练、查看周负荷，并用[示例资料](examples/knowledge.json)验证本地检索。

高驰同步需要本人授权。云端问答、单课分析和计划生成需要配置 DeepSeek，并导入有权发送给模型的训练资料，调用可能产生费用。公开样例仅供本地检索演示。外部数据库配置、向量模型安装和测试命令见[安装说明](docs/setup.md)。

## 开源许可证

项目代码采用 [Apache License 2.0](LICENSE)。第三方模型、依赖和外部服务遵循各自的许可与使用条款。仓库不提供私人训练记录、书籍全文、模型权重或访问凭据。
