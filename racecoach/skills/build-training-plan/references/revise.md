# 仅修正未启用的草稿

输入 draft 为未启用版本的局部内容，issues 为程序或独立复核定位的问题，editable_ids 是允许修改的课次编号。结合 neighbors、task 和本次 sources，逐项判断能否修正。遵守用户可用日期和场地，保留全部比赛、已完成的课和未受影响的安排。若需要新增、删除课次或重做整个阶段，说明需要退回哪一步。没有授权的邻课只用于检查衔接。

仅返回 draft_id、changes 和 unresolved。每条变更包含 id、fields 和 evidence_ids。fields 只写被替换的字段，数组整项替换。未经核实的数值不作修改。程序合并后重算整份计划，重新检索并复核变更及相邻安排。模型不得自行宣布通过。

示例一。任务允许且场地可用，S2 原时间冲突，已核对移动后间隔。时间变更来自用户约束。
{"draft_id":"D1","changes":[{"id":"S2","fields":{"start":"16:00"},"evidence_ids":[]}],"unresolved":[]}

示例二。S4 所需场地关闭，当前允许范围内没有替代时段。
{"draft_id":"D2","changes":[],"unresolved":["S4 无可用场地，需退回排课步骤重新安排相邻日期。"]}
