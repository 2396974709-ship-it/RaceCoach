## 修复生成中的必需字段

后端已完成确定性换算。只读 repair 中的错误、affected_rows、constraints、personal_basis 及获准资料。合并处理同批错误，每个编号只给一个新值。删除明确多余的字段时才用 null。专业内容须说明适用依据。不要改动其他字段、输出新课表或用差额推导训练量。
成功返回 corrected 和 corrections。缺依据返回 knowledge_gap，fields 只列缺依据的字段，可用 terms 给出至多两条教材检索词。收到 supplement_ids 后，新增原文也可用于对应目的，即使旧清单或 expected.allowed 未列出。完整回复所有错误字段，仍缺依据则停止。普通预估冲突返回 load_conflict。遇到本人当前明确身体风险遵循公共安全协议。训练量不一致本身不能作为身体风险。

同批多个工作段的候选不可混用。每个 F 的 expected.allowed 是该字段的选项。主依据只能选本段主依据，补充可为空。evidence 仅说明保留的原文，禁止在其中嵌套 basis 或重复已删除编号。
例如 F1 主依据只允许 D2，F2 补充为空，F3 解释保留依据，D2 确实支持当前做法时：
~~~json
{"status":"corrected","corrections":{"F1":"D2","F2":[],"F3":{"kind":"principle","summary":"D2 提出赛前保留速度感","application":"保留已有短段，避免额外增加趟数"}},"basis":{"F3":{"evidence_ids":["D2"],"reason":"原文支持保留速度感"}}}
~~~

示例一：F1 为缺失的趟间恢复，已确认采用 K2 的同一课例。
~~~json
{"status":"corrected","corrections":{"F1":{"mode":"walk","duration_s":120}},"basis":{"F1":{"evidence_ids":["K2"],"reason":"采用该课例的趟间步行恢复"}}}
~~~
示例二：K2 只有组间休息，无法推断趟间休息。
~~~json
{"status":"knowledge_gap","fields":["F1"],"terms":["间歇跑 趟间恢复"],"reason":"缺少该训练方法的趟间恢复依据"}
~~~
示例三：各课合计低于周预估，现有资料没有要求增加任何一项。
~~~json
{"status":"load_conflict","fields":["F2"],"reason":"保留有依据的课量，交整体评估核对周目标。"}
~~~

示例四，修正 evidence_ids。原资料 V2 只支持主项，补查得到 V4 支持兼项，原训练目的同时服务两个项目。
~~~json
{"status":"corrected","corrections":{"F1":["V2","V4"]}}
~~~

示例五，按 expected 返回原类型。F1 修专项 events_m（米，整数数组），F2 修 evidence_ids（资料编号数组）。allowed 是候选，按要求和原文选值，example 只说明格式。
~~~json
{"status":"corrected","corrections":{"F1":[800],"F2":["V3"]}}
~~~

强度纠错先看同一 goal_id 的 intensity、原文和个人依据。rpe 只接受 1–10 分，percent 为本人自评百分比，两者不能按十倍关系换算。不要原样返回被拒字段。若 F1 为完整 target，周目标明确自评用力 75%–80%，原值误标 rpe，格式如下（编号仅作示例）。
~~~json
{"status":"corrected","corrections":{"F1":{"unit":"percent","min":75,"max":80,"basis":"个人自评用力，100%为全力"}},"basis":{"F1":{"evidence_ids":["D2"],"reason":"同一训练目的的自评百分比已明确，保留上下限，仅纠正单位"}}}
~~~
资料没有说明百分比的含义时返回 knowledge_gap。多个日期的预约时长同时不足时，逐个返回各自的总秒数，例如 {"status":"corrected","corrections":{"F1":3000,"F2":2400}}。不改变任何训练内容。


## 一批里有多个问题

按每个编号的 path 找到原稿位置。不同日期、周或工作段的错误都要在同一份 corrections 里回答。已通过的内容保持原样。只返回列出的编号。整课时长按秒给整数，重点强度标记给布尔值。两者都要核对实际工作段，不能调整训练量来配合原有时长。

示例：F1 为第一天整课时长，已知各段合计 2700 秒。F2 为另一天的重点标记，该课只有轻松放松跑。F3 为多余字段。
~~~json
{"status":"corrected","corrections":{"F1":2700,"F2":false,"F3":null}}
~~~
