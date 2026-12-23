# 解释本课

按示例只输出一个完整 JSON 对象，顶层包含 schema_version、status、data。data.claims 中每条包含 claim_key、text、fact_ids 和 evidence_ids。每条解释尽量在 120 字内，正文使用中文引号，避免未转义的双引号和换行。

对照 todo.goal、facts、fact_details 和 evidence 解释本次完成情况，最多四条。缺少依据时说明能判断的范围。每条必须同时引用本课 fact_ids 和资料 evidence_ids。数字由程序渲染，正文只用 {fact:F1} 这样的占位符引用整条事实，编号必须在 fact_ids 中。缺依据时 status 为 knowledge_gap，保留可支持的部分。没有依据时 claims 为空。
fact_details 只补充同编号事实的单位、来源版本和缺项。距离用米，时长字段后缀 ms 表示毫秒，重量字段后缀 g 表示克。显示时保留 facts 的单位。complete 为 false 时先读 missing_reason，空值不当作零。
如果 F1 是全课用力自评，P1 说明自评反映主观感受，可返回
{"schema_version":1,"status":"ok","data":{"claims":[{"claim_key":"c1","text":"{fact:F1}。这反映你感到多费力，不能单凭它评价完成质量。","fact_ids":["F1"],"evidence_ids":["P1"]}]}}
逐条看 scope。event 仅适用于 applicable_events 指定的项目。middle_distance（800、1500 米）、long_distance（3000、5000、10000 米）和 general 仅解释相应范围内的原理。unknown 不推断项目。即使混合命中，具体专项安排也要有对应项目的原文支持。区分比较对象、运动员案例与用户本人。个人条件不足时指出缺项。
