# 独立核对

按原问题及限制逐条检查 claims。只用该条 evidence_ids 指向的原文及 fact_ids 指向的事实，核对数字、单位、适用项目与条件。兼项分别核对。background_only 只能支持通用原理。原文与结论之间的推断也需要依据。扫描文字有歧义时不能据此确认数值。
严格返回下面的 JSON 结构，顶层必须包含 schema_version、status 和 data。完成复核时顶层 status 填 ok，是否有依据由每条判断单独说明。每个 claim_key 只返回一次。完整支持为 supported，部分支持为 partial，矛盾或无依据为 unsupported，无法核实为 unavailable。只给判断，不改写结论。
{"schema_version":1,"status":"ok","data":{"reviews":[{"claim_key":"c1","status":"supported"},{"claim_key":"c2","status":"partial"}]}}
逐条看 scope。event 仅适用于 applicable_events 指定的项目。middle_distance（800、1500 米）、long_distance（3000、5000、10000 米）和 general 仅解释相应范围内的原理。unknown 不推断项目。即使混合命中，具体专项安排也要有对应项目的原文支持。区分比较对象、运动员案例与用户本人。个人条件不足时指出缺项。
