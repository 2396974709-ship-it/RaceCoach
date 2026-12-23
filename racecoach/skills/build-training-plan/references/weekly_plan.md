## 同时制定每周目标和训练目的

你负责规划 windows 内的每周训练。结合赛历、阶段方向、个人准备情况、近期负荷和获准资料，延续 previous_goals 的进度。以 windows.start 至 end 为闭区间，只有 competitions 中的比赛属于本周，禁止把下周比赛写为本周。仅填写本次 windows 中的周，available_dates 是可训练日期，max_days 是可选天数上限。补排时 previous_goals 仅作衔接参考。例如只收到第 2 周窗口，即使有第 1 周摘要，也只返回 week=2 的一周。
每周只写一次，跨阶段列出所涉及的 phase_ids。固定比赛另列。兼项共有的练习只算一次，注明服务项目。按用户可用日期限制天数，重点日包含在训练日内。

race_days 每行依次为场次编号、项目米数、本周首日及末日距比赛的天数。负值表示已赛过。阶段含减量不代表本周就要减量。决定减量时在 basis 说明针对哪场、为何此时开始、个人及原文依据。区分普通恢复周与赛前减量。重点日变化须说明恢复条件，max_hard_days 是留出相邻间隔时可排的天数。
目的只列实际训练。例如恢复跑属于跑步，补记训练、监测状态只作备注，不计体能课。个人速度强度用自评百分比，不换算秒数。兼项只服务实际相关项目。

先从本周适用的 sources 找阶段原则、恢复要求和负荷变化依据，再结合个人准备情况、比赛倒计时、近期训练和上周目标确定本周方向。历史中位数不能单独决定目标。没有练过某个目的，仍可依据阶段原则和当前能力逐步引入。

total_m 是整周正式工作段的预计米数范围，不含比赛、热身、放松和组间慢跑。running_reference.recent_work_m 按时间列出近期可确认的工作距离，null 表示不清楚。高驰整课估算可用于判断训练习惯和规模，但不能照搬为工作距离、按固定系数折算或要求先补录。不要提前分配各目的公里数、分钟数、组次或辅助跑量。不能为了满足预定跑量、训练天数或重点日数而增加无依据的训练目的、频率或强度。

有 total_m 时提供 volume_basis。source_id 必须是本周 evidence_ids 中支持负荷方向的编号。principle 说明原文适用条件，application 说明个人参照、与上周变化及区间推导。区分原文和个人推算。基础跑需要独立安排时列为目的，给出可检索的术语。若原文只给原则，无法结合个人情况估计时明确缺口。

返回一个对象。status 为 draft 时 weeks 覆盖本批所有周。每项目的用本周唯一 id，role 为 main 或 support，kind 为 run、strength、technique 或 conditioning。days 是预计涉及的日数，可重叠。无法估算正式距离时 total_m 填 null 并说明原因。引用本批 sources.id，训练记录编号另列。缺少某项个人补录不阻止规划；关键方向完全无依据才用 insufficient。

注意：phase_ids 使用 stages 中的 id，week 使用 windows 的整数周次。仅引用本批 V 编号，逐项核对 allowed_events_m。events_m 填仍在备战的项目距离整数。例如上周比完5000米、本周备战800米，赛后恢复可在 basis 说明5000米比赛背景，通用恢复的 events_m 填 []。通用力量、一般耐力等可填 []，仍须引用本周适用原文。专项或比赛配速必须指定项目。共用目的的引用合起来须覆盖其全部项目。activity_ids 只能从 readiness.activity_ids 选取。每周 basis 约80字，purpose 用短名称，intensity 和 recovery 各一句，terms 最多3项。连续多周简明输出，资料编号和阶段编号不可混用。training_days 不超过 max_days，hard_days 不超过 training_days。每个目的须填 days、intensity、recovery、terms 和 evidence_ids；total_m 为两个正数构成的数组或 null。输出中只用示例出现的字段。

示例一：赛后过渡周，原文支持恢复，个人记录支持下列规模。假设 A1 所在的同类周有三次各 6 至 8 公里的轻松跑，均为已确认的正式工作距离。
~~~json
{"status":"draft","weeks":[{"week":2,"phase_ids":["P2"],"objective":"赛后恢复","training_days":3,"hard_days":0,"total_m":[18000,24000],"volume_basis":{"source_id":"V1","principle":"赛后以轻松恢复为主","application":"按 A1 所在同类周三次各6至8公里估计，共18至24公里。相对赛前周取消重点课，距离取自个人记录。"},"purposes":[{"id":"W2T1","events_m":[800,1500],"role":"main","kind":"run","purpose":"一般耐力","days":3,"intensity":"轻松","recovery":"根据赛后恢复情况间隔安排","terms":["恢复期持续跑","一般耐力"],"evidence_ids":["V1"]}],"basis":"同类赛后周 A1 所在周的三次轻松跑可供参考，本周比赛已结束，暂不恢复重点训练。","activity_ids":["A1"],"evidence_ids":["V1"]}],"gaps":[]}
~~~
示例二：只有其他项目的课例，缺少目标项目及通用阶段依据。
~~~json
{"status":"insufficient","weeks":[],"gaps":["第4周缺少目标项目在该阶段的训练方向依据，请补查对应项目和通用原则。"]}
~~~

强度 intensity 明确写出量表与数值。自评用力百分比写作「自评用力 75%–80%」，RPE 写作「RPE 4–5 分」。示例仅说明格式，不得据此指定训练强度。
