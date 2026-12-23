# RaceCoach 的 Skill 和提示词

问“什么是乳酸阈值”和“我昨天的力量课练得怎么样”，第一步都要理解问题。后续要看的资料不同。前者只需要概念和原文，后者还要确认是哪一堂课，再读这堂课的记录。

## 按需加载的三个层次

1. **服务启动。** [加载器](../application/skills.py)登记两个聊天技能和一个备赛入口专用技能，读取文件头的名称、用途、版本和任务类型，检查必要文件是否存在。不会读取训练笔记里的指令或扫描用户上传的 Skill。
2. **识别请求。** 第一次模型请求带原问题、本地日期、可用流程的简短介绍和[分流示例](shared/request-routing.md)。有获准前文时追加[追问示例](shared/rewrite.md)，同一次请求给出分类、目标、补全问题和搜索条件。没有可用历史时不加载追问文件。[问答入口](../application/coach_chat.py)的 `_prepare()` 先调用 `routing_prompt()` 拼接公共指令，再用 `complete_step()` 请求模型。`_route()` 核对分类后，`select()` 才读取对应的 SKILL.md。用户原话保留，模型提出的步骤不能跳过复核。
   触发压缩时，系统会在识别前单独加载[会话整理提示词](shared/summarize-conversation.md)。它只接收旧摘要和退出近期范围的完整轮次，整理后由后端核对引用编号。
3. **执行当前步骤。** [问答流程](../application/coach_chat.py)只加载相关指令和示例。模型需要写回答时才接收获准原文。复核只传待核对的结论、原问题限制和实际引用的依据。没有可用资料或结论时提前结束。

## 检索和资料分类

- 问答和单课分析在识别请求时产生 1–5 种搜法。提纲预览先用当前比赛和待解决的问题查库，全部落空才另外请求模型改写。各入口共用[检索代码](../storage/knowledge_search.py)，原文和主题标签同时匹配。不同项目、阶段和权限的限制对每一种搜法都有效。
- [资料分类提示词](shared/classify-knowledge.md)只在知识库维护命令开启 --deepseek 且有可处理片段时读取。普通导入按[本地词表](../domain/knowledge_tags.py)匹配。聊天时不会重新分类，也不会把标签当成引用原文。
- 核对结论时要求模型返回整次复核状态和逐条结论。兼容仅用 data 包住旧版 reviews 的情况时，必须逐项完整、编号一致且无冲突。只有逐条明确支持的结论可以发布。

## 三个流程共用的训练知识

[共用目录](shared/knowledge/index.md)由单课分析、制定计划和调整计划共用。每个 Skill 的 references/ 只放自身步骤的指令和示例。新增共用主题时同步更新目录和 application/skills.py 的 _KNOWLEDGE。

单课分析和新计划的请求组装共用该目录。单课分析时读取负荷说明，跑步课加读恢复说明，力量课加读力量说明。混合课合并所需主题。启动、聊天请求识别、聊天复核和旧版流程不加载这些正文。training_knowledge 接收主题编号，单独传 index 只读目录，未知编号会被拒绝。已有明确主题的步骤直接读取相应文件。

## 训练计划怎样按需加载

[预览入口](../application/plan_preview.py)已连接真实记录和 DeepSeek。分圈规则由模型返回，重复单元由程序展开并核对。提纲按各阶段 events_m 核对引用范围。超限时仅传核对后的近期摘要，跳过重复的分圈分析。

[排课入口](../application/training_plan.py)负责组装请求。服务初始化时 SkillCatalog 只读文件头，检查文件路径和大小。plan 单独登记在 direct，聊天识别只看到 entries。旧版对照模式仅支持聊天。

通过前置检查后创建 PlanPrompts(catalog, job, db_path)，此时只读 [SKILL.md](build-training-plan/SKILL.md) 的正文。每次 prepare 重新组合公共约束、该技能说明和当前步骤。目录可用 index() 单独读取，不会连带加载正文。

| stage | 加载的提示词 | 默认知识和业务数据 |
|---|---|---|
| retrieval | [拟检索词](build-training-plan/references/retrieval.md) | 只给目录、问题和运动员摘要。仅在确需另行拟词时调用 |
| select | 选择关键课 | 最近四周训练简表、十二周汇总、档案与赛程 |
| recent | [识别分圈](build-training-plan/references/structure.md) | 需要核对的逐圈数据与对应示例 |
| assess | 评估准备情况 | 后端复算的训练结构、原文、周汇总与档案 |
| outline | 检索词与提纲 | 周期、负荷、近期数据和实际依据。已传分批结论时移除原始活动 |
| weekly_overview | [整周目标](build-training-plan/references/weekly_overview.md) | 个人训练、赛历、阶段和整周可用天数 |
| weekly_load | [目的分配](build-training-plan/references/weekly_load.md) | 整周目标、剩余天数、阶段依据和训练日期 |
| schedule | [分批排课](build-training-plan/references/schedule.md) | 恢复与负荷说明、当前阶段、日期窗口、前七天草稿、下一阶段方向、剩余跑量及每个目的可用的课例编号 |
| review | [独立复核](build-training-plan/references/review.md) | 课表、实算结果、原引用和重新检索的依据 |
| revise | [草稿修正](build-training-plan/references/revise.md) | 未启用的局部草稿、问题、允许修改的编号、相邻安排及相关依据 |

后端按需在 topics 指定例如 strength 或 competition。每个主题只读一次。分圈示例按输入字段选择。周目标步骤按需读取 weekly_load.md 和负荷、恢复、周期知识，使用 W 编号，合并时加阶段编号。每日排课只读取 schedule.md 和当前需要的共用知识，单批原文编号从 D1 开始，合并时加入批号。切换步骤不会沿用上一轮指令。

### 调用示例

以下为请求组装示例。调用方提供已授权的任务板、运动员摘要、活动和赛程。task.events_m 只放确认的比赛项目。todo 和 task 每轮都会发送，禁止在其中混入聊天全文或原始活动。

```python
# catalog 在应用启动时创建，job_id 标识此次排课任务。
prompts = PlanPrompts(catalog, job_id, db_path)
result = prompts.search(["训练周期", "准备期"], task["events_m"])
instruction, payload = prompts.prepare(
    "outline", todo=todo, task=task,
    data={"athlete": athlete, "weeks": weeks, "activities": activities},
    hits=result["data"]["hits"], topics=("competition",),
)
```

prepare 返回模型指令和 JSON 输入，调用本身不会发送请求。search 复用 MySQL 检索，先按项目查专项与背景，review=True 时按复核用途查询。复核须从实际课表生成新的查询，将结果传 independent，原引用传 hits。组装前检查原文、版本和权限，合并后最多八段。超过限制须缩小当前步骤，不能静默删掉关键依据。原文不随提示词缓存。

阶段、文件和主题登记在 [skills.py](../application/skills.py)，输入字段及默认主题在 [training_plan.py](../application/training_plan.py)。修改后运行 tests/test_plan_prompts.py、tests/test_skill_prompts.py 和使用专用 MySQL 的 tests/test_knowledge_search.py。

## 聊天文件怎么配合

| 场景 | 实际加载的说明 |
|---|---|
| 每次请求 | [共用约束](shared/common.md) |
| [训练问答](answer-training-question/SKILL.md) | [写回答](answer-training-question/references/write-answer.md)，按问题选[概念与方法](answer-training-question/references/concept.md)或[课例](answer-training-question/references/example.md) |
| [单课分析](diagnose-session/SKILL.md) | [本课分析](diagnose-session/references/analyze.md)，按记录选[跑步](diagnose-session/references/running.md)、[力量](diagnose-session/references/strength.md)、[技术与体能](diagnose-session/references/drills.md)。混合课可组合 |
| 独立复核 | [共用复核](shared/verify.md)，只有课例和单课额外加载[课例检查](answer-training-question/references/verify-example.md)或[本课检查](diagnose-session/references/verify.md) |

例如一堂跑步加卧推的混合课，选课前模型只看到提问。点选后，模型收到该课事实、跑步和力量说明。若草稿只引用卧推组次，复核时仅发送被引用的组次及原文，省去跑步明细。正常完整流程共三次模型调用，点选训练和加载 Skill 不额外调用模型。

## 修改与排查

- 修改判断方法时，编辑对应的 SKILL.md。文件头保留名称、用途、版本和任务类型，正文说明适用范围、如何判断、何时停止和完成标准。具体示例放在对应的参考文件中。
- 修改执行顺序时，查看[后端问答流程](../application/coach_chat.py)中的 `_PHASES` 和对应处理函数。知识问答跳过选课和指标计算。只展示本机原文时跳过生成，仍需检查展示权限。
- [加载器](../application/skills.py)只读取内置文件。Markdown 和模型都不能添加工具或改变[授权范围](../application/agent_tools.py)。
- 识别结果中的 `todo_plan` 可建议目标和步骤。缺计划的旧返回使用已登记的步骤。单课的 `facts` 保留可读文字，`fact_details` 用同一编号提供数值、单位、版本和缺失原因。复核同时兼容旧版 `reviews` 与新版 `data.reviews`，只接受唯一明确支持的结果。
- 启用 INFO 日志可查任务编号、实际读取的文件、版本及内容摘要。加载器不记录用户原话、模型推理或训练原文。文件缺失、路径越界或说明不完整时停止相关流程，未经复核的草稿不会发布。
- 在 Race 目录运行 `.\.venv\Scripts\python.exe -m pytest -q tests/test_skill_prompts.py`。测试使用内存中的样本，截取真实业务代码交给模型替身的请求，不需要数据库或 API 密钥。

## 版本对照

默认版本为 2.2.0，以下字符数保留为 2.1.0 的历史对照。要切回旧版，在启动服务的 PowerShell 中执行 `$env:RACECOACH_PROMPT_VERSION = "legacy"` 后重启。恢复新版时执行 `Remove-Item Env:RACECOACH_PROMPT_VERSION` 后重启。旧版使用 [legacy](legacy) 中的固定模板，沿用现行授权和引用检查。切换前尚未确认的选课需重新提问。

本次在相同程序中测量系统指令字符数，包含共用约束，不含用户消息、事实和资料。

| 阶段 | legacy | 2.1.0 |
|---|---:|---:|
| 首次识别 | 5230 | 1828 |
| 概念回答 | 1966 | 915 |
| 课例回答 | 1966 | 1013 |
| 力量分析 | 1579 | 1269 |
| 跑步分析 | 1579 | 1270 |
| 普通概念复核 | 776 | 533 |
| 课例复核 | 776 | 606 |
| 单课复核 | 1477 | 613 |

字符数只衡量指令长度。真实模型的输入用量、费用和答案质量仍需独立评估。
