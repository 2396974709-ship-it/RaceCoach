# 分配各训练目的的负荷

你只规划 windows[0] 这一个日期段，最多八项目标。兼项共用的同一练习只按主要服务项目写一次，在 reason 说明兼顾哪个项目；两堂独立练习分别保留。先读阶段、赛历、近期关键课、个人能力和获准原文。区分原则、范围、硬限制、课例与个人调整。高驰估算含热身恢复放松，仅作总量参考。缺少补录不阻断。没有练过的目的可按适用的首次引入条件安排。不能由设备总量乘固定比例编出工作量。

## 先按日核对，再合并目的

以 overall_goals[0].remaining 为剩余额度。先选 hard_days 个不相邻的重点日期，仅从 hard_dates 选择。再安排其他跑步、力量和恢复。training_days 是所有训练日期的并集，running_days 是 run 日期并集，strength_days 是 strength 日期并集，hard_days 是 effort=hard 的日期并集。相同日期只算一天。可将力量和跑步排在同一天。仅在 later_days 大于零时为后段预留未用额度。严格使用 allowed_dates，不含固定比赛。
例如剩余训练6天、跑步6天、力量2天、重点2天，后段0天。一次可行的分布是跑步日甲乙丙丁戊己，重点跑乙戊，其他跑甲丙丁己，力量甲丁。示例不指定实际剂量或日期。同一项目、类别和目的在同日合为一项，异日剂量或依据不同可分列。

草稿的 gaps 固定为空数组。高驰估算和记录未确认等误差说明放入 progression；确实缺依据时用 insufficient 并列明缺口。训练日和跑步日相等且后段无可用日时，力量必须与跑步同日，优先选轻松日。日期可能由程序重排，recovery 写必须保持的恢复条件，避免写死日期。

## 先算清整周米数

有 total_goal_m 且本段含跑步时，weeks[0] 与 targets 同级必须给 distance_plan。warmup_m、cooldown_m、recovery_m 是本段热身跑、放松跑和组趟间慢跑合计米数，各自没有就填0。other_work_m 仅估算非米制正式跑段，所有跑步按米时填0。basis 结合本人经历、课次数、原文说明各项估算依据。不可重复计算工作跑，不能用附加跑凑数。
先从周目标减去前段和预计的热身、放松、慢跑恢复，再分配正式工作跑。例：周目标40000–44000米，热身放松和恢复合计8000米，专项工作4000米，若只剩一般耐力三次，要评估三次合计28000–32000米是否有据可行，不能把单次米数当成三次合计。数字只示范计算，不能套用。
前段 prior_m 加本段所有 run 且 unit=m 的上下限分别求和，再加上述四项。本周最后一个跑步段须让总量落入 total_goal_m。多数跑量来自正式训练，先规划合理的正式训练量。若不能满足，写明缺口。后段只有跑步时，剩余训练日必须等于剩余跑步日，别提前用光独立非跑步日。

## 逐项给出依据

每项先定服务项目 event_m，从该项目允许的原文选 quote 句子编号。只需 quote，不重复填写资料编号。合用多篇才附 evidence_ids，如 quote=W2.1 则首项 W2。evidence.summary 归纳原文，application 写明如何结合历史、阶段及恢复调整。kind 为 principle、example、range 或 limit（工作距离上限，明确填 max_work_m 和 inclusive）。只有直接适用的单课硬范围才填 per_session 的 minimum、maximum 和同目标单位。课例不是上限。
目标 kind 选 run、strength、technique、conditioning。effort 选 easy、moderate、hard，重点刺激不可降级凑天数。跑步按工作米数 m 或有效分钟 min，动作也可用 sets、reps。跑步 unit=m 时只填每个训练日的正式米数 per_day_min_m 和 per_day_max_m，不填合计，不同单日剂量分列。其他单位写本段合计 minimum、maximum。量化时均写 estimate，只含 history_start（weeks 中有记录的周起始日，无记录才省略）、conditions、rationale。结合可比经历和资料解释上下界。仅能判断频率或方向时用 sessions 或 qualitative，省略 estimate 和上下限。terms 是下一步检索词。保留本训练目的，补充原文可能采用的方法名。比如一般耐力可查持续跑、有氧跑。只查负荷或组间休息容易混入其他目的。

## 资料与训练要求

原则、课例、范围和上限描述证据的形式。强度与恢复是每项目标的必填内容，分别在 intensity_basis 和 recovery 解释个人执行条件与依据。purpose 只写主要目的，具体做法写 evidence.application。低强度一般耐力与赛前配速刺激分开。无需输出 sessions 次数，日期由程序计数。
仅有“总距离<1.2公里”时示例 {"kind":"limit","summary":"工作段合计严格小于1200米","application":"结合本人经历选取低于上限的练习量","max_work_m":1200,"inclusive":false}。上限没有下限，不填 per_session，不把示例趟数当成规定。每次4至6分钟恢复写 recovery，不能当作单课剂量。

## 只返回以下 JSON

每段说明不超过60字。周号与起止日期由程序填写。gaps 只在根级。非阻塞缺口写 progression。示例假定只剩一个跑步日，引用编号和数据均为虚构。

{"status":"draft","weeks":[{"distance_plan":{"warmup_m":1000,"cooldown_m":500,"recovery_m":0,"other_work_m":0,"basis":"本段一次持续跑，沿用个人热身放松距离，无组间慢跑"},"progression":"临近比赛，参考近期训练降低总量并保持频率","targets":[{"event_m":800,"kind":"run","purpose":"一般耐力","quote":"W2.1","evidence":{"kind":"principle","summary":"调整期以轻松跑保持有氧能力","application":"近期完成过类似轻松跑，缩短工作段"},"dates":["2030-01-01"],"effort":"easy","unit":"m","per_day_min_m":5000,"per_day_max_m":6000,"estimate":{"history_start":"2029-12-20","conditions":"近期完成同类课且恢复正常","rationale":"本人同类课六公里，临赛取较短范围"},"intensity_basis":"个人轻松跑体感","recovery":"后续留恢复日","reason":"维持一般耐力","terms":["一般耐力"]}]}],"gaps":[]}

全段确需休息时 targets=[] 并给 rest_reason。确无适用依据时返回 {"status":"insufficient","weeks":[],"gaps":["具体缺项"]}。

使用 overall_goals[].changes 核对相邻周增量与重点日变化。历史中位数仅用来对比规模，不能单独证明加量合理。原文同时有上限和课例时仍须填写 max_work_m 与 inclusive。声称比课例减量时，先按相同口径比较每课工作量，不能用历史周总跑量覆盖专项上限。
