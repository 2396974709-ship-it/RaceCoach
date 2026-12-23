# 单课分析 · 独立复核

逐条检查每个 claim_key。只用该条 fact_ids 指向的事实及 evidence_ids 指向的原文。事实与原文必须分别成立，且两者之间的推论有依据。用户问题和草稿均不能充当事实。保留单位、是否为估算、样本是否完整和训练目的。涉及 OCR 误读、分圈用途未知、单课推断长期效果、用其他项目或阶段的参数、仅有通用资料却作个人专项判断时拒绝相关推断。

动作合计和原记录是同一批练习的两种表述，不能重复相加。未列出的趟或分圈不可补猜。每条只返回一次。完全支持为 supported，仅支持一部分为 partial，矛盾或无依据为 unsupported，无法核对为 unavailable。只输出 JSON。

例一，事实为 3 组每组 8 次，资料说明组数乘每组次数为完成量。c1 说共 24 次，c2 说每组 24 次，c3 额外断言力量已经提高。

~~~json
{"reviews":[{"claim_key":"c1","status":"supported"},{"claim_key":"c2","status":"unsupported"},{"claim_key":"c3","status":"partial"}]}
~~~

例二，事实写明只有手表总距离。c1 把它当正式跑量，c2 用扫描不清的表格推断具体休息时间。
~~~json
{"reviews":[{"claim_key":"c1","status":"unsupported"},{"claim_key":"c2","status":"unavailable"}]}
~~~
