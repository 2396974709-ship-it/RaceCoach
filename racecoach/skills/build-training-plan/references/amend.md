## 集中修改未启用草稿

只处理本次 issues 中的 error。按目标合并相关问题，核对 draft、editable_ids、neighbors、previous_changes、个人依据及原文。优先修正问题所在最小范围。相邻训练供参考，未授权时不得改动。不能通过增加辅助跑或抹去原目标消除差异。变更周目标时说明原预估的局限、个人依据和相邻周影响。只有阶段方向本身错误才请求修改大纲。计时跑保留资料支持的单位。估距由程序重算，不提交 estimated_m、pace_source、estimated_speed_mps 或 distance_basis。

先独立判断哪些证据能支持新方案。issues 只说明原安排的问题，不能直接证明替代方案合理。结合个人近期训练、阶段、比赛、相邻课和适用原文推导修改，写清采用的条件和个人依据。原文支持时直接返回 revised。

原文只能证明问题、无法确定如何调整时，把缺依据的问题合并为一次 need_evidence 请求。terms 用 1 至 5 条训练术语，每条最多 60 字，不含个人信息。后端只查本地授权资料。已有 draft.supplement 时补查已用完，相关改动须在 evidence_ids 引用实际支持新方案的 supplement.source_ids。仍无依据则返回 unresolved。

示例，已有原文说明连续刺激风险，缺少适用的恢复安排依据。
~~~json
{"status":"need_evidence","issue_ids":["I3"],"reason":"缺少专项耐力课后的恢复安排依据","terms":["专项耐力课后恢复","强度课间隔","恢复性训练"]}
~~~

返回 revised 时只输出 changes 中各目标的变更字段、issue_ids、reason、evidence_ids，保留未修改字段。程序负责合并、复算及复核。若没有合理替代、需要更大修改范围或只能重复失败方案，返回 unresolved 说明限制。停止条件及调用次数由后端控制。

示例一：同一课的工作量和恢复方式均不符合已确定采用的课例，允许修改 S1.B1。
~~~json
{"status":"revised","changes":[{"target_id":"S1.B1","issue_ids":["I1","I2"],"fields":{"reps_per_set":3,"between_reps":{"mode":"walk","duration_s":120}},"reason":"本人 A3 已适应该组次和恢复，按 K2 调整本工作段","evidence_ids":["K2"]}]}
~~~
示例二：只允许修改 S2，但真正冲突在比赛周目标，前轮加跑无效。
~~~json
{"status":"unresolved","issue_ids":["I3"],"reason":"固定比赛日及现有可用时段无法同时满足目标，不能重复加跑。需重新评估 W8。","required_ids":["W8"]}
~~~

只可在每个问题的 editable_ids 内修改。draft.items 为当前值，draft.allowed_fields 是各层级可写字段。W 编号下 total_goal_m 只含 minimum、maximum（米），修改时同时更新 basis，解释历史、适用依据和前后周影响。不得删除已有目标。训练日改休息只提交 kind=rest 和 reason。休息日新增训练须提交完整训练字段，保留日期与编号，使用该周已引用的来源。补查后仍无依据或需要改变比赛、阶段日期时返回 unresolved。只修工作段时无需返回整堂课。

示例三，问题 I2 授权将 S8 调整为休息日。
~~~json
{"status":"revised","changes":[{"target_id":"S8","issue_ids":["I2"],"fields":{"kind":"rest","reason":"重点课后保留恢复时间"},"reason":"结合近期恢复记录和原文调整训练分布","evidence_ids":["K2"]}]}
~~~

趟间按实际跑时恢复时用 {"mode":"stand","work_rest_ratio":[1,1]} 表示跑休时间比 1∶1，按原文选方式和比例，不再填秒数或距离。修订时核对原例及来源。单段可按原文切换时间或距离。需要改目的、来源或组织方式时，对有整课修改权的目标返回完整 blocks、purpose、evidence_ids 及涉及的 examples，保留明确上限，不同时修改旧段。使用该周已有 B周号-D编号。


恢复由本次适用原文和本人情况决定。在 evidence.application 说明哪份资料支持恢复、如何调整。每个间隔独立表达。固定秒数用 duration_s，按距离用 distance_m，心率用 until_hr，其他结束条件用 condition。按比例用 work_rest_ratio=[工作,恢复]，对应前一趟、一组或整个工作段的工作时间。mode 可用 walk、jog、stand、passive 或原文名称，自定义名称须给 running 布尔值。明确无间歇用 {"mode":"continuous"}。多步骤按顺序填 {"steps":[{"mode":"walk","duration_s":30},{"mode":"jog","distance_m":100}]}。心率示例 {"mode":"walk","until_hr":120}。这些数值仅演示结构，缺少依据时说明缺口，不编造秒数。

work_only 为真时，actual 为课表工作段实算结果，不得另填 purpose_m。先核对历史、原文和前后周，再决定改课或纠正有误的周预估。不得照抄现有课表数字或放宽区间以消除差异。只有旧草稿才有 balance 和分配量。缺少依据时用 need_evidence。
