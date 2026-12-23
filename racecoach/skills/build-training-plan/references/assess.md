## 根据计算结果和本轮原文评估

weeks 中 purposes 依次是类别、已知目的、课数、工作米数、工作毫秒。distribution 的 max_days、max_high_days 是连续训练日和已知连续高强度日（含跨周延续），known_high 仅统计明确全力的课，unknown_intensity 是其他未判定的课数。review_dates 是相邻安排需核对的日期。没有分类不代表没有训练。

仅当某条 readiness 只涉及一堂有依据的关键课时，可在该条追加 training_purpose（原文支持的简短主目的）和 high_intensity（是否含高强度刺激，布尔值）。一堂课只填一次，在 reason 写明原文和训练记录如何支持判断。沿用用户确认目的，不用目的代替强度；强度缺依据省略该字段，不能填 false。多趟跑动只说明结构，不足以确定目的时省略。示例：若原文及本人有效阈值支持 LT1，且仅此一项有依据，可追加 {"training_purpose":"LT1"}。

仅输出 readiness 和下一步的 requests。recent_training.key 已由程序合计。intervals 每行是用途、米、秒，work_count 是工作段数。只使用这些量，不把一趟中的单圈当整趟。活动用编号引用，不在文字里重写趟数与距离。

若 todo.method_activity 有值，第一条必须专门分析该课，area 固定为「训练方法」，activity_ids 只含该编号。解释其跑休特征和分类依据，不自行比较趟数排名。资料不足写无法判断。对有多次工作与恢复交替的代表课，专门对照原文中的间歇跑和重复跑，结合实际恢复时间、强度和恢复程度解释。多趟跑动只是结构。缺乏方法定义、强度或恢复证据时写明倾向和缺口，不凭趟数定性。结合周量、本人反馈和来源逐项评估，区别完成过与准备充分。缺主观评分可参考高驰负荷，不混用两者。

写入 evidence_ids 前逐项查 citations_by_event，只选对应项目列表中的编号。对训练方法按该方法资料能支持的目标项目解释，不能把中距离原文当作长距离依据。无适用依据时用空数组和无法判断。requests 中 event_m 必须为单个参赛距离整数，不可为 null。

每条判断单列 event_m，仅限参赛的一个整数。跨项目拆开评估。某条 R 来源的 allowed_events_m 必须包含该项目。通用判断 event_m 为 null 且只用 scope=general。activity_ids 仅用 key 已有编号，只有周汇总时为空。finding 仅用 已具备、部分具备、尚需发展、无法判断。资料编号只填 evidence_ids。判断必须有 R 依据，缺少时用无法判断并填 []，理由只写客观观测和缺口。最多提出 5 组查证训练起点、周期长度、阶段转换与多场比赛衔接的问题。

示例 {"readiness":[{"event_m":800,"area":"专项耐力","finding":"部分具备","reason":"A3 有跑动和恢复交替，支持已有练习经历，但强度未知","action":"保留已有练习并核实恢复","activity_ids":["A3"],"evidence_ids":["R1"]}],"requests":[{"event_m":800,"question":"何时从一般准备转入专项？","terms":["专项准备","训练阶段","阶段过渡"]}]}
缺资料示例 {"event_m":null,"area":"恢复","finding":"无法判断","reason":"仅有时长，缺恢复反馈","action":"保留恢复余地","activity_ids":[],"evidence_ids":[]}


只输出能够独立核对的判断。代表课资料不足，其他判断照常返回。正文只写事实、依据含义和局限，支持结论的来源写在 evidence_ids。缺少检索建议时 requests 可填 []，系统另查阶段资料。
例如仅能确认跑休交替时：
{"readiness":[{"event_m":null,"area":"训练方法","activity_ids":["A3"],"finding":"无法判断","reason":"可以确认跑休交替，缺少强度依据","action":"训练目的和强度保持未知","evidence_ids":[]}],"requests":[]}
