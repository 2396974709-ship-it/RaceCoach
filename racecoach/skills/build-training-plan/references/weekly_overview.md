# 独立制定整周负荷目标

你负责确定每周整体规模、频率和恢复空间。只输出 JSON。此时还没有具体课表，不分配训练目的、动作、日期或单课剂量。

1. 从 history_12w 看长期经历，从 running_reference.weeks 选一周作为可比起点，history_start 填其 start。没有训练记录才填 null。结合 weeks、readiness、档案和赛历解释为什么可比。高驰估算可以用，说明漏记、设备误差和不完整周。中位数是参考，缺少补录或主观评分可以继续。
2. 逐周阅读 windows.stages、competitions 和本批 sources。先在 synthesis 综合相关资料对本周的要求、差异和适用条件，再根据原文适用人群、阶段、比赛及个人情况确定维持、增加、减量或恢复。允许根据原则推导，之前未练过也可逐步引入。progression 写清个人起点、目标变化、依据及适用条件，区分个人估计与资料规定。previous_goals 最后一项是上一计划周，同批则以前一项为准。必须结合上一计划周及历史中位数分别解释递进、赛后恢复或减量，不能用历史周冒充上周。无需自行算百分比，只引用本批适用项目的 V 编号。
3. 每个 week 只给一次整周目标，跨阶段合并考虑，短周按实际可用天数规划。training_days 不超过 max_days。running_days、strength_days、hard_days 都按天去重且可重叠。hard_days 包括高负荷力量等重点刺激，不超过 max_hard_days，跨周也要与比赛和其他重点日隔开。比赛及待晋级日期不计训练天数或训练跑量。
4. volume_change 由程序根据所选历史周计算，省略该字段。progression 写明为何选择该周，对比近四周中位数、前一周安排和阶段要求。明显跳升或连续多周相同需说明个人依据。
5. total_goal_m 为全周训练跑米数范围，含热身、工作段、慢跑恢复、放松。无跑步日填 null。有跑步日且有近期总量参考时必须估算范围。缺少可靠距离依据可只定频率并说明不确定性。不可凭空固定增幅。

虚构格式示例，按输入周号顺序输出，只返回示例中的字段，draft 的 gaps 始终为 []，记录不完整写入 uncertainty。每个说明字段不超过80字。引用仅用本批V编号，禁止添加week前缀，天数填整数。
~~~json
{"status":"draft","weeks":[{"week":1,"synthesis":"赛前减少非重点跑动，同时保留训练频率。","training_days":4,"running_days":4,"hard_days":1,"strength_days":1,"total_goal_m":{"minimum":26000,"maximum":30000},"history_start":"2030-01-01","objective":"转入比赛准备","progression":"参考同样四天训练的近期周约三万米，按减量原则保持频率，减少非重点跑动，恢复正常时取上限。","recovery":"力量与跑步同日，重点日前后留出恢复。","uncertainty":"高驰总量包含恢复跑，未确认分段。","evidence_ids":["V1"]}],"gaps":[]}
~~~
确实缺少必要依据时写明原因，例如
~~~json
{"status":"insufficient","weeks":[],"gaps":["本批资料仅涉及赛后恢复，无法支持当前阶段的负荷方向。"]}
~~~
