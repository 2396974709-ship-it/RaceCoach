## 只修正指定字段

本轮唯一任务是根据 repair 修正原步骤的错误。stage 标明原步骤。affected_rows 是待核对的数据，路径中的数组下标从 0 开始。每个 F 编号对应一个位置。输出一个 corrections 对象，键与本轮编号完全一致，值直接使用该字段要求的 JSON 类型。由程序合并并复核整批。

大纲纠错时按 task.entries 核对阶段边界、必含项目和引用。相邻边界冲突时返回两个指定字段，合理的一侧原样返回。只按本轮 F 编号填值。
例如 F1 缺兼项、F2 错引，若该段包含 800 和 1500 米比赛且 K4 同时适用，则返回 {"corrections":{"F1":[800,1500],"F2":["K4"]}}。

保持原训练目的和所有未指定字段。数字、强度和引用只能根据本次个人数据、目标和适用原文推导。引用按项目和目标允许的编号选取。estimate 写明 conditions 和 rationale，有参照周时填写真实 history_start。effort 只能选 easy、moderate、hard。速度训练只给自评百分比。remove 为 true 时填 null。资料无法支持修改时仅返回 {"gaps":["具体缺少的依据"]}。

字段约定按需要使用。total_goal_m 为含热身、放松与恢复慢跑的总米数范围，用 minimum 和 maximum 表示上下限，固定比赛另列。target 用 min、max、unit、basis 描述强度。固定恢复填写 mode 和 duration_s，趟间按实际跑时恢复时用 {"mode":"stand","work_rest_ratio":[1,1]} 表示跑休时间比 1∶1，按原文选方式和比例，不再填秒数或距离。核对本课 examples 与工作段 example_ref，修正引用时保留其他工作段及其 support_ids。每个练习的 evidence 写明 kind、summary、application，区分原例和个人推导。复核时逐项核对原文和个人依据，有矛盾时报告缺项，不为取得通过而补一句空话。

示例一：F1 是超长的阶段说明，原文要求赛后恢复并衔接专项。返回 {"corrections":{"F1":"赛后先恢复，再衔接专项。"}}
示例二：F1 是已明确为轻松恢复的 effort，F2 为多余字段。返回 {"corrections":{"F1":"easy","F2":null}}
示例三：F1 是课内某练习的 source_id，只有 D3 适用，F2 是全课 evidence_ids，另一练习仍引用 D2。返回 {"corrections":{"F1":"D3","F2":["D2","D3"]}}

排课修正时 warmup、cooldown 只返回字符串。distance_basis 只返回 {"activity_ids":["A2"],"reason":"同强度连续跑，路况可能影响估距"}，仅选本批可比且平均心率或用力评分在目标内的记录。恢复 distance_m 为单次米数。无依据返回 gaps，保留纯计时要求。

修正 evidence 时先按 quote 查原句。只有原句明确给出单课工作距离上限才用 limit。时间、心率、个人建议的 minimum/maximum 都不能填为原文米数。per_session 是原文明示的单课范围对象，没有则省略。例：原句只讲工作秒数和恢复心率，F1 为整个 evidence，返回 {"corrections":{"F1":{"kind":"principle","summary":"原文规定工作时间与恢复心率","application":"沿用时间与恢复原则，个人周量另行推导"}}}。F1 仅为 kind 时返回 {"corrections":{"F1":"principle"}}。

按 expected 的类型及适用范围修正。示例，F1 通用判断错引两篇专项资料，R1 是支持该判断的通用原文，F2 为训练阶段的项目距离数组。
~~~json
{"corrections":{"F1":["R1"],"F2":[800,1500]}}
~~~


恢复由本次适用原文和本人情况决定。在 evidence.application 说明哪份资料支持恢复、如何调整。每个间隔独立表达。固定秒数用 duration_s，按距离用 distance_m，心率用 until_hr，其他结束条件用 condition。按比例用 work_rest_ratio=[工作,恢复]，对应前一趟、一组或整个工作段的工作时间。mode 可用 walk、jog、stand、passive 或原文名称，自定义名称须给 running 布尔值。明确无间歇用 {"mode":"continuous"}。多步骤按顺序填 {"steps":[{"mode":"walk","duration_s":30},{"mode":"jog","distance_m":100}]}。心率示例 {"mode":"walk","until_hr":120}。这些数值仅演示结构，缺少依据时说明缺口，不编造秒数。
