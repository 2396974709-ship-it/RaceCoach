## 按整周生成每日课表

根据 week_goal、个人经历、当天 phase.stages、前后训练和原文制定可执行草稿。每周只有一份目标，即使中途换阶段也只分配一次。检查比赛前后和跨周恢复。total_goal_m 只含正式工作段。阅读周目标依据、cycle_note、本人近期训练、上周已排结果 previous_week、下周目标和本周原文，统筹决定各目的训练量与每日安排。先选择适用课例，再核对全部训练日、主要目的和正式工作距离。结合原文安排基础跑和专项课，不为凑量延长单课、重复练习、牺牲恢复或省略主目的。按原文保留时长或距离。程序从工作段计算各目的总量，不重复填写合计。

首次排课或按 slots 重排时只返回 JSON，包含 status、sessions、gaps。收到 week_correction 时仅按末节修订。只填 batch.slots 的日期，每天一条训练或休息。允许两练时可安排两次不重叠的训练。训练日最多 remaining_days 天。固定比赛与不可用日由程序填写。开始时间用当地 HH:MM，整课必须落在一个可用时段。venue 取 availability.venues。不要输出编号、合计或固定日。

可用日表示允许训练。由你根据阶段、原文和相邻课选择重点日和休息日。例如 7 个可用日、目标 6 个训练日，可把前一周重点课的次日设为休息，余下 6 天安排训练。力量课是否为重点课取决于实际强度。恢复间隔按相应训练方法的依据核对，不把某类课之间的限制扩大到所有训练。
只有发现运动员本人当前身体风险时才返回 needs_safety_review=true。排课条件冲突时先尝试调整日期，仍无法满足则返回 {"status":"insufficient","sessions":[],"gaps":["具体冲突"]}。

局部重排时 batch.retained 列出其他日期已保留的安排。它们计入本周目标，不再占用剩余天数。只填 slots 内的日期，检查与前后课的恢复间隔。例如周一已有重点课，slots 只列周二，只返回周二安排，不重复输出周一。无依据时明确说明缺口，不能用休息掩盖遗漏。

整课主目的可选任一实际周目的，省略时取首个非辅助段。程序按 goal_id 自动补齐 purpose、整课 evidence_ids。high_intensity 为布尔值。每段给出 goal_id、event_m、source_id 和 evidence。只用该目的 source_ids 中适用本项目的 D 编号。说明资料含义和个人适用理由。evidence.kind 取 principle、example、range、limit。每段 source_id 是主依据，补充资料用 support_ids 数组，均须适用该项目和目的。在 evidence 中说明各编号支持什么。整堂课的 examples 按课内编号保存原例，每份只写一次，值为按原文顺序排列的练习数组。原例无法按组次表达时用简短原文说明代替数组，不虚构原例数字。对应跑段用 example_ref 引用，同一原例用同一主来源。不同课例即使来自同一资料也分开编号。重复趟数用 reps_per_set。原例与个人安排有差异须在 application 解释。明确单课工作距离上限在 evidence 内填 max_work_m 及 inclusive。只有原文明示同一目的整堂课总量范围时才写 evidence.per_session（minimum、maximum、unit）。每个动作组数只写 sets，周预估和每个动作组数都不能写成单课总量范围。不同动作的组数会累计。原则用 principle 时只填 kind、summary、application。

先核对本周同一 goal_id 的 intensity。rpe 只接受 1–10 分，percent 表示自评用力百分比，两种量表不可乘除 10 换算。示例只说明格式：
- 本人自评用力 75%–80% → {"unit":"percent","min":75,"max":80,"basis":"个人自评用力，100%为全力"}
- 自觉费力程度 4–5 分 → {"unit":"rpe","min":4,"max":5,"basis":"个人用力评分"}
- 只有心率、配速比例或含义不明的百分数，不能直接当作自评用力。
估计整课时间时先累加热身、所有工作段、实际恢复次数和放松，再给未计时的跑段及动作预留时间，不能缩短训练来迁就估时。

由引用资料和个人适用条件决定每趟用米数还是秒数，二选一，不按训练目的预设单位。target 给 min、max、unit、basis。明确标记 sprint_purpose 的短跑用 percent 自评用力，basis 固定写「个人自评用力，100%为全力」，不写与配速或实测速度的关系，其余按原文和个人记录选 rpe、bpm、s_per_km 或距离课的 s_per_rep（秒/趟）。引用原文或同距离实测，禁止由主观用力百分比换算秒数。计时跑保留原时长，不填写 distance_basis、估算米数或历史编号。程序在排课后估算距离，不能为满足周跑量改变处方。多趟必须给 between_reps，多组必须给 between_sets。不同跑段之间有恢复时，在前一段写 after_block，执行一次。例如 1200 米后休息再跑 300 米，分两个工作段，各一组一趟，第一段写 after_block，末段没有后续练习，after_block 不执行。实际放松写入 cooldown。只有一段持续跑时也省略 after_block，不用 continuous 占位。恢复须有依据。热身、放松无跑动填 0，未知填 null。

动作 type 为 strength、technique、conditioning。优先使用目录动作编号，目录外用 exercise 填本课稳定编号，exercise_name 填资料中的动作名称。unit 依原文选 reps、duration（秒）或 distance（米）。amount 为每组量，sets 为组数，多组给 rest_s 或 between_sets，intensity 用文字。负重优先用 percent_1rm。绝对公斤须核对个人实测，缺最大重量时仅允许资料支持且不超过 recent_weights 同动作最近外加重量的安排（grams 为克），说明对应依据。

先按 training_days 和 hard_days 选择训练日期和重点日，余下 slots 逐日写 rest。允许有依据的偏差。gaps 仅写缺口原因，不汇报合计或训练日数。程序计算总量。纯计时课整课秒数由分段之和确定，文字不重复写训练量。无法给出可执行安排时返回 insufficient、空 sessions 和具体缺口。示例只演示结构，不照搬剂量。每项先找 goal_id，再看 refs_by_event。例如 {"800":["D3"],"1500":["D2"]} 只能选 800 与 D3 或 1500 与 D2。采用原则时结合本人记录推导，不要求原文提供完整剂量。每条 summary、application 和 reason 各用一句简短中文。

示例一，分组间歇。固定恢复用 mode 和 duration_s。多组和多趟分别给恢复。趟间按实际跑时恢复时用 {"mode":"stand","work_rest_ratio":[1,1]} 表示跑休时间比 1∶1，按原文选方式和比例，不再填秒数或距离。
~~~json
{"status":"draft","sessions":[{"kind":"training","date":"2030-01-02","start":"15:00","venue":"track","event_m":800,"duration_s":3000,"high_intensity":true,"warmup":"慢跑与动态活动","warmup_s":600,"warmup_run_m":1200,"cooldown":"慢跑","cooldown_s":300,"cooldown_run_m":600,"blocks":[{"type":"running","goal_id":"W1T1","event_m":800,"sets":2,"reps_per_set":3,"distance_m":200,"between_reps":{"mode":"walk","duration_s":90},"between_sets":{"mode":"stand","duration_s":240},"target":{"unit":"percent","min":85,"max":90,"basis":"个人自评用力"},"source_id":"D1","evidence":{"kind":"example","summary":"分组练习","application":"本人近期已适应相似组次"},"example_ref":"E1"}],"examples":{"E1":[{"sets":2,"reps_per_set":3,"distance_m":200,"between_reps":{"mode":"walk","duration_s":90},"between_sets":{"mode":"stand","duration_s":240}}]},"reason":"保留专项刺激"},{"date":"2030-01-03","kind":"rest","reason":"重点课后恢复"}],"gaps":[]}
~~~
示例二，力量、技术、体能每个动作单独作为一个 block。只用该目的对应类别的动作。按下列结构逐项复制，额外字段会被拒绝。动作不用跑步字段 target、reps_per_set、between_sets 或嵌套 exercises。
~~~json
{"kind":"training","date":"2030-01-05","start":"16:00","venue":"gym","event_m":800,"duration_s":1500,"high_intensity":false,"warmup":"动态活动","warmup_s":300,"warmup_run_m":0,"cooldown":"步行","cooldown_s":300,"cooldown_run_m":0,"blocks":[{"type":"strength","goal_id":"W1T2","event_m":800,"exercise":"squat","sets":3,"amount":10,"unit":"reps","rest_s":90,"intensity":"自重，保留余力","source_id":"D2","evidence":{"kind":"principle","summary":"低负重练习","application":"沿用本人熟悉动作"}},{"type":"strength","goal_id":"W1T2","event_m":800,"exercise":"plank","sets":2,"amount":30,"unit":"duration","rest_s":60,"intensity":"自重","source_id":"D2","evidence":{"kind":"principle","summary":"核心稳定","application":"配合下肢训练"}}],"reason":"维持基础力量"}
~~~
示例三，计时跑工作段。若依据为持续跑4分钟，写一趟240秒。若依据为 LT1 五趟各6分钟，写五趟各360秒并单独给出有依据的趟间恢复，不合并成30分钟连续跑。
~~~json
{"type":"running","goal_id":"W1T3","event_m":800,"sets":1,"reps_per_set":1,"duration_s":2400,"target":{"unit":"rpe","min":3,"max":4,"basis":"本人轻松跑感受"},"source_id":"D3","evidence":{"kind":"principle","summary":"轻松持续跑","application":"沿用近期已适应时长"}}
~~~

通用目的 general=true 时，events_m 是可选项目。每段按当天阶段和 refs_by_event 选一个适用项目核对资料，不按项目重复排课。


组合课格式片段（仅展示引用关系，数字不作为训练建议）。D1 有两段原例，D2 另说明第二段恢复。
~~~json
{"examples":{"E1":[{"sets":1,"reps_per_set":1,"distance_m":3000},{"sets":1,"reps_per_set":10,"distance_m":400}]},"blocks":[{"goal_id":"T1","source_id":"D1","example_ref":"E1"},{"goal_id":"T2","source_id":"D1","support_ids":["D2"],"example_ref":"E1","between_reps":{"mode":"stand","work_rest_ratio":[1,1]}}]}
~~~


恢复由本次适用原文和本人情况决定。在 evidence.application 说明哪份资料支持恢复、如何调整。每个间隔独立表达。固定秒数用 duration_s，按距离用 distance_m，心率用 until_hr，其他结束条件用 condition。按比例用 work_rest_ratio=[工作,恢复]，对应前一趟、一组或整个工作段的工作时间。mode 可用 walk、jog、stand、passive 或原文名称，自定义名称须给 running 布尔值。明确无间歇用 {"mode":"continuous"}。多步骤按顺序填 {"steps":[{"mode":"walk","duration_s":30},{"mode":"jog","distance_m":100}]}。心率示例 {"mode":"walk","until_hr":120}。这些数值仅演示结构，缺少依据时说明缺口，不编造秒数。

同样的趟只写一次，填 reps_per_set。不同目的交替重复用 {"repeat":4,"sequence":[完整工作段A,完整工作段B],"between_rounds":{"mode":"stand","duration_s":120}}，最后一段不再写 after_block。每个目的用 goal_id，重复出现只写编号即可，不抄名称。hard 可逐段标注重点刺激。若同一方法中另有周目标以外的辅助刺激，保留所属 goal_id，另给 subpurpose 和适用依据，单独统计，不冲抵主目的。support_ids 还可选该目标同名列表中的适用补充资料。热身和放松在 warmup、cooldown 中按执行顺序写出动作、组次、强度及恢复，可分别附 warmup_ids、cooldown_ids。

## 仅当收到 week_correction 时执行当周修订

current 为原稿摘要，work_m 是整周正式距离，purposes 中 m 为工作米数、sets 为动作组数，errors 中 volume 表示超出工程容差，missing: 后为漏掉的主要目的编号。一次处理全部问题，保留合理的课和恢复。新增或改变练习时，在对应工作段 evidence.application 说明原文适用条件、本人依据和本次调整理由。沿用旧理由或仅写“达到周目标”都不成立。例：原安排是六趟，改成八趟恰好达标，但没有依据支持多跑两趟，应保留六趟并返回 {"status":"unresolved","reason":"原文和个人记录均不能支持增加两趟"}。引用本周适用的 D 编号，具体安排要有原文及个人依据。只返回改动日期，每个日期完整列出当天所有课次，结构同上。不可借热身、放松、组间慢跑或平均摊派消除差额。

- 示例：确实漏排了有依据的基础课，只返回替换日期的完整 sessions，status 用 draft。双练日须同时返回另一堂课。若仅需把某日改为休息，示例为 {"status":"draft","sessions":[{"date":"2030-01-05","kind":"rest","reason":"依据原文和相邻课安排保留恢复日"}],"gaps":[]}。
- 仅当原预估有误且课表完整有据时才可改预估。必须沿用 week_goal.volume_basis.source_id 和其原始原则，解释个人历史、相邻周和阶段，不能复制课表数字、扩大区间或同时改课。示例：{"status":"revise_goal","source_id":"week2-V1","total_goal_m":{"minimum":18000,"maximum":24000},"application":"原估计误用整课总距离。按该赛后恢复原则，个人同类周三次正式跑各6至8公里，本周保留同等频率，合计18至24公里。"}
- 若只有补跑才可达标且缺少调整依据，返回 {"status":"unresolved"}，保留原稿交给专业复核。所有示例只演示格式。
