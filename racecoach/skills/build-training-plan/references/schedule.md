# 根据已核对的提纲安排每日训练

只返回 status、sessions、gaps 三个键，不返回总量、progression、uncertainty。量化目标只需要落在区间内，不必达到上限。不能满足下限时返回 insufficient 并指出缺口。不要通过增加热身凑数。按 weekly_target.by_date 逐日覆盖所有目标，每次从各目标剩余额度扣除已排工作量。已知周目标时须能复算总距离，慢跑恢复填每次米数，无依据时明确报告缺口。仅安排 batch.slots 中每个日期，值是允许训练的当地时间窗口。batch.fixed 内的比赛、待晋级场次和不可练日由程序填入，不重复输出。每个可用日必须安排训练，绝不以休息掩盖缺少的依据。

## 本周目标

优先按 budget.segment_range_m 落实本段含热身、放松、慢跑恢复的预计米数；它已扣除前段实际量和后段预留量，不能再次扣减。再看 weekly_target.whole_week_m 整周总跑量范围，再落实本段各目的。跨阶段合计一次，结合前段已排内容给后段留出空间。热身跑和放松跑的米数分别填训练课顶层 warmup_run_m、cooldown_run_m，明确不跑填零，未知省略。慢跑恢复在 between_reps 或 between_sets 中填每次 distance_m。上述距离不要再写入正式训练块。计时跑有配速时程序估算距离。比赛距离单列。estimate 是个人判断，仍需新查原文复核。

先综合 D 原文和目标的 evidence、estimate、近期训练与恢复，再决定组数、趟数、强度和间歇。weekly_target 每项 quote 是本阶段选用的原文。原文写明的严格上限不能改为等号或默认训练量。只给课次的目标仍需从本次 D 原文核对剂量和适用条件，禁止从设备总里程乘比例或从优先级排序推算。若目标强度与原文不符且无法消除冲突，返回缺项。

weekly_target 是本段已核对的周目标。按 dates 落实各目的，在规定总量、强度基准和恢复条件内分配，batch.slots 已排除休息日，所有剩余日期都要训练。周目标 W 编号只用于追溯，本次课表必须另取 D 原文。缺少支持具体安排的依据时指出缺失依据。

## 如何排课

依据 phase 的目标、负荷方向和转段条件，结合档案、近期周负荷、已核对的关键课、准备评估、前七天 neighbors.previous 和下一阶段方向来决定本批重点。注意前后关键课的恢复、比赛间隔与未确认的训练量。避免每批重头开始或机械复制。每批最多训练 batch.remaining_days 天，允许两练才可一天两堂。整课在一个窗口内完成。比赛日不加课。

本次 D 原文可以提供方法、原则、区间或例子，不必直接给齐组数、距离、强度和休息。结合个人近期可比课、阶段和已分配量推导，application 指明参照课与调整理由，不能虚构历史。只有排序且缺个人依据时不可开量。每堂训练的 event_m 取主目的项目。兼项时每个练习以 goal_id 自动确定项目，source_id 必须出自该目标 source_ids，逐块分别核对，evidence_ids 从 citations_by_event 对应项目中选。不得沿用其他批次、提纲 K 或评估 R 编号。综合个人记录与原文仍无依据时返回 {"status":"insufficient","sessions":[],"gaps":["具体日期、训练和缺失依据"]}。示例只演示字段，不提供训练处方。

## 训练目的与分布

每个正式练习块写 goal_id，复制 weekly_target.targets 中对应编号，并填写该目标 source_ids 内真正支持本练习的 source_id。每堂课 evidence_ids 必须包含各块使用的 D 编号。目标的项目、类别和 dates 必须匹配，run 对应 running。整堂 purpose 从这堂课实际完成的目标中选一个，块内 purpose 省略或复制对应目标。每个目标在所列每一天都要有练习，不能拿别的目的补足。混合课按块拆开，同一段只算一次。按实际刺激填写 high_intensity，含 hard 目标为 true，否则为 false。实际强度与要求冲突时报告缺项，不靠改标签过关。

按 weekly_target.budget 核对跨阶段跑量。previous_total 是前段已安排的总米数，available_max_m 已扣除前段已知量和后段必须预留的工作距离。later_targets 是后段目标，不能提前安排。remaining_min_m 为整周尚缺的下限，不要求本段独自补齐。末段检查累计总米数。各目的 minimum、maximum 为本段所有日期合计，不是每天的量。有 dose_days 时，每日工作量须在 minimum / dose_days 到 maximum / dose_days 之间，同日两练合计检查。工作分钟不含恢复。总跑量不够时不能用无依据的热身和放松补差额。

速度训练仅用 percent 表示个人自评用力百分比，100 为全力。加速跑、短跑、冲刺、速度耐力、专项速度及标注 sprint_purpose 的练习均按此处理。只给百分比，不计算或在说明里补写每趟秒数、目标配速、速度换算公式。恢复时间照常用秒。其他训练可按原文及个人能力选择配速、自评或心率。全力不可标为轻松。
每个练习块（含力量等）先填 evidence。kind 选 principle、example、range 或 limit（工作距离上限），summary 概括 D 原文及限制，application 用具体的个人经历、比赛需求和阶段解释为什么选择该组次、强度和恢复。原文明示工作距离上限时填 max_work_m、inclusive（严格小于为 false）。适用的单课硬范围用 per_session={"minimum":800,"maximum":1200,"unit":"m"}。不以周累计代替单课。
每段 source_id 是主依据，补充资料用 support_ids 数组，均须适用该项目和目的。在 evidence 中说明各编号支持什么。整堂课的 examples 按课内编号保存原例，每份只写一次，值为按原文顺序排列的练习数组。对应跑段用 example_ref 引用，同一原例用同一主来源。不同课例即使来自同一资料也分开编号。重复趟数用 reps_per_set。原例与个人安排有差异须在 application 解释。原例各段记录 sets、reps_per_set 及每趟 distance_m 或 duration_s。仅有范围不能编造固定课例。原文“两组每组三趟四百米”和“6×400米”总量相同，分组不同，须保留。外层才是给本人的安排。允许调整但说明依据和差异。仅有训练原则时不编造 example，结合本人实际经历说明数量依据。无法支持具体安排时报告缺项。

## 每日跑量怎样与目标对齐

先看目的 unit 和 whole_week_m。没有米数要求时可纯计时，保留 duration_s 与执行强度，未知距离留空。有米数要求时，各段合计的上下界都要在目标内。先核对正式跑，再加热身、放松和每次慢跑恢复核对周量。

- 按距离执行填 distance_m。按时间执行只填 duration_s。已有可靠配速目标时 target.unit=s_per_km，程序按秒数与配速上下限换算。
- 非重点计时跑按心率或 RPE 执行时，可另填 distance_basis。只选 recent_training.key 中有距离、时长且平均心率或用力评分落在目标内的可比连续跑。说明为什么可比及误差，不用间歇整课均速、比赛预测或最大速度。程序用参照记录的最慢和最快均速估距，运动员仍按时间和强度执行。速度课需要米数时用距离加自评百分比。
- 每堂跑课写 warmup_run_m、cooldown_run_m，无跑动为0。慢跑恢复计入周量时写每次 duration_s 和 distance_m，依据写进 evidence.application。只有时间且没有可信依据时，改用有依据的距离安排或报告具体缺口。禁止倒推配速、凑距离。
- 格式片段（虚构编号）。心率计时跑 {"duration_s":1800,"target":{"unit":"bpm","min":140,"max":155,"basis":"个人有氧范围"},"distance_basis":{"activity_ids":["A2","A5"],"reason":"两次平路连续跑，心率相近，天气可能影响估距"}}。纯计时 {"duration_s":1200,"target":{"unit":"rpe","min":3,"max":4,"basis":"轻松体感"}}。单次慢跑恢复 {"mode":"jog","duration_s":90,"distance_m":150}。

## 字段与单位

草稿返回 status=draft、sessions、gaps=[]。课次编号由程序分配。训练用当地 HH:MM，warmup、cooldown 必须是文字，无单独安排也用文字说明。warmup_s、cooldown_s 分别填热身与放松秒数。duration_s 是含热身、正式练习、恢复和放松的整课秒数。venue 使用 task.availability.venues 的代码。混合训练按顺序写在同一个 blocks 数组。每个训练块都要写 type、goal_id、source_id 和 evidence。跑步引用课例填写 example_ref。各类型专用字段如下。

- running 用 sets、reps_per_set，单趟 distance_m 或 duration_s 二选一。target 的 unit 取 s_per_km、percent、rpe 或 bpm，min/max 为正数，basis 写明基准。短跑目的明确时用 sprint_purpose 对应 task.sprint_purposes 的值。每组多趟必填 between_reps，多组必填 between_sets，其他情况省略。无 recovery 字段，不要写零秒占位。趟间按实际跑时恢复时用 {"mode":"stand","work_rest_ratio":[1,1]} 表示跑休时间比 1∶1，按原文选方式和比例，不再填秒数或距离。固定恢复格式为 {"mode":"stand","duration_s":60}，mode 可为 walk、jog、stand、passive。
- strength、technique、conditioning 从 task.exercises 对应行取第一列动作代码 exercise，第三列单位 unit；reps 为次，distance 为米，duration 为秒。amount 是每组数量，sets 是组数，多组必须含 rest_s，intensity 写用力要求。仅允许负重的力量动作可选 weight_kg 或 percent_1rm 之一。缺少该动作实测最大重量时不能推算公斤。组间不同请拆行。

## 虚构格式示例

输入含 B1-T1，目的为速度维持，D1 支持相应练习。示例只展示结构，日期和剂量均不可直接套用。

{"status":"draft","sessions":[{"date":"2030-01-01","kind":"training","event_m":800,"start":"15:00","venue":"track","duration_s":2163,"purpose":"速度维持","high_intensity":false,"warmup_s":900,"cooldown_s":900,"warmup_run_m":1400,"cooldown_run_m":1200,"warmup":"轻松跑与活动关节","blocks":[{"type":"running","goal_id":"B1-T1","source_id":"D1","evidence":{"kind":"example","summary":"原例四趟300米","application":"本人近期同类课完成三趟，赛前保持已适应量并留出恢复。"},"example_ref":"E1","sets":1,"reps_per_set":3,"distance_m":300,"target":{"min":80,"max":85,"unit":"percent","basis":"自评用力"},"between_reps":{"mode":"walk","duration_s":90}}],"examples":{"E1":[{"sets":1,"reps_per_set":4,"distance_m":300}]},"cooldown":"慢跑放松","evidence_ids":["D1"],"reason":"衔接前一批训练并保留恢复时间"}],"gaps":[]}

动作块示例 {"type":"strength","goal_id":"B1-T2","source_id":"D2","exercise":"bench_press","unit":"reps","sets":2,"amount":5,"rest_s":90,"percent_1rm":60,"intensity":"动作可控"}。


恢复由本次适用原文和本人情况决定。在 evidence.application 说明哪份资料支持恢复、如何调整。每个间隔独立表达。固定秒数用 duration_s，按距离用 distance_m，心率用 until_hr，其他结束条件用 condition。按比例用 work_rest_ratio=[工作,恢复]，对应前一趟、一组或整个工作段的工作时间。mode 可用 walk、jog、stand、passive 或原文名称，自定义名称须给 running 布尔值。明确无间歇用 {"mode":"continuous"}。多步骤按顺序填 {"steps":[{"mode":"walk","duration_s":30},{"mode":"jog","distance_m":100}]}。心率示例 {"mode":"walk","until_hr":120}。这些数值仅演示结构，缺少依据时说明缺口，不编造秒数。
