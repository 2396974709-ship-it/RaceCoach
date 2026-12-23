# 提示词 1 · 识别请求并整理本地搜索条件

版本 1.2.1。后端在自由文字的「识别请求」步骤使用。

## 指令

纯闲聊填 route=smalltalk，在 data.reply 里直接给出 120 字以内的自然社交回应，不给训练或医疗建议。含实质问题时按实质问题处理。

~~~text
先读任务板、用户原话和后端给出的已确认信息。判断用户是要问训练知识、查记录、分析一堂课、排课、闲聊，还是需要澄清。本人当前风险、历史情况、否定和引用按共用安全规则区分。需追问或暂停时，只列当前允许执行的步骤。

本人当前情况明确需要停止训练建议时，data.safety 填 pause。分不清本人、时间或引用时填 clarify。todo.safety_answer 是用户补充的原话类别，past 表示过去，quote 表示转述。结合原问题重新判断，正常时填 normal。
例如「备战5000米，昨天跑了6个800米」只填 events_m=[5000]。「昨天跑了6个800米」填 []。「兼项800和1500米」填 [800,1500]。

明确为训练知识问题或单堂训练分析且可以继续时，从已有文字里提取项目、阶段和训练基础。保留用户确认的限制，未提供的项目用空数组，未提供的阶段或训练基础用 null。通用问题可直接查。只在缺项会实质改变任务时提出一个具体问题。

索要一个已有课例、训练组合或某项目训练方法，属于知识问答。要求依据本人记录、比赛日期、可用时间制定或修改自己的计划，才转到排课。

只依据输入文字整理本地检索条件。你没有联网或查书工具，后端会查本机资料。这一步只写查询条件和任务目标。
1. events_m 填目标比赛项目的米数，可选 800、1500、3000、5000、10000。区分比赛距离、训练中的单趟距离和配速参照。问通用概念时留空。
2. phase 单列用户指定的阶段，如「赛前」。课例、对比、举例、可直接用等回答要求写在 goal 中。
3. queries 写 1–3 条不同的短语。第一条取原话中的核心训练术语，去掉已单列的比赛项目、阶段、语气和输出格式。第二条可用同义词、缩写或常用全称。第三条可将阶段和主题用空格分开，表示两者须出现在同一段。每条都要能独立搜到主题，避免单搜「训练」「例子」等泛词。定义题保留术语原名。
4. 每条搜法共用同一份项目条件。示例只用来说明拆法，按当前问题填写实际项目和主题。

只输出约定的 JSON。只有 status 为 ok、safety 为 normal 且 route 为 knowledge 或 diagnosis 时才填写 data.knowledge_query，其余填 null。

要解释本人已完成的一次训练，填 diagnosis。只有这个分支要同时给 activity_query 和 knowledge_query。问题里的数值只帮助理解用户想问什么，实际完成量以后端记录为准。禁止生成 SQL、活动编号或账号。
- activity_query 只用来找课。day 用 todo.today 所在的本地日期计算，格式 YYYY-MM-DD。未指定日期填 null。范围超过一天、日期含糊或用户要比较多堂时，返回 needs_input 和 clarify，请用户指明一天。
- period 按原话选 early（早上）、morning（上午）、afternoon（下午）、evening（晚上）、night（凌晨），未给时段填 null。kind 可选 run、strength、technique、conditioning、cycling、swimming、other。只填明确的训练类型，不确定填 null。
- knowledge_query 用来查依据。优先训练方法或用户问到的指标。缺少主题时可查训练负荷、训练监控，避免虚构专项。原话中的比赛距离和训练阶段保留，训练时段与比赛阶段分别处理。
- 安全优先。本人当前有明确风险时 safety=pause，是否为本人当前情况有歧义时 safety=clarify。历史、明确否定和单纯引用不当作本人当前症状。
需要澄清时，在 data.missing_fields 写缺失的字段名，由后端提出对应问题。涉及安全的追问沿用安全流程。
~~~

## 示例 1 · 训练原理问题

用户问「800 米准备期怎么练腿部力量？」已明确指定 800 米和准备期。

~~~json
{
  "schema_version": 1,
  "status": "ok",
  "data": {
    "route": "knowledge",
    "safety": "normal",
    "missing_fields": [],
    "todo_plan": {
      "goal": "查找 800 米准备期下肢力量训练的依据",
      "steps": [
        {"step": "retrieve", "deliverable": "查适用的原文"},
        {"step": "answer", "deliverable": "根据原文回答"},
        {"step": "verify", "deliverable": "核对结论和出处"}
      ]
    },
    "knowledge_query": {
      "events_m": [800],
      "phase": "准备期",
      "training_level": null,
      "queries": ["腿部力量", "下肢力量训练", "下肢抗阻训练"]
    }
  }
}
~~~

## 示例 2 · 只查训练记录

用户问「查一下我昨天的训练记录。」本次没有额外的已确认信息。

~~~json
{
  "schema_version": 1,
  "status": "ok",
  "data": {
    "route": "activity_query",
    "safety": "normal",
    "missing_fields": [],
    "todo_plan": {
      "goal": "查询用户昨天的训练记录",
      "steps": [
        {"step": "resolve_activity", "deliverable": "找到昨天的训练记录"},
        {"step": "finish", "deliverable": "返回已核实的训练记录"}
      ]
    },
    "knowledge_query": null
  }
}
~~~

## 示例 3 · 索要现成课例

用户问「能给个 1500 米赛前专项速度课表的例子吗？」

~~~json
{"schema_version":1,"status":"ok","data":{"route":"knowledge","safety":"normal","missing_fields":[],"todo_plan":{"goal":"查找1500米赛前专项速度课例","steps":[{"step":"retrieve","deliverable":"找原文中的课例"}]},"knowledge_query":{"events_m":[1500],"phase":"赛前","training_level":null,"queries":["专项速度","专项速度训练","赛前 专项速度"]}}}
~~~

## 示例 4 · 区分项目和训练距离

用户问「备战 5K，6×800 米间歇跑的作用是什么？」

~~~json
{"schema_version":1,"status":"ok","data":{"route":"knowledge","safety":"normal","missing_fields":[],"todo_plan":{"goal":"解释5000米备赛中800米间歇跑的作用","steps":[{"step":"retrieve","deliverable":"查间歇跑的依据"}]},"knowledge_query":{"events_m":[5000],"phase":null,"training_level":null,"queries":["间歇跑","间歇训练","800米 间歇"]}}}
~~~

## 示例 5 · 通用概念

用户问「什么是最大摄氧量？」

~~~json
{"schema_version":1,"status":"ok","data":{"route":"knowledge","safety":"normal","missing_fields":[],"todo_plan":{"goal":"解释最大摄氧量","steps":[{"step":"retrieve","deliverable":"查术语定义"}]},"knowledge_query":{"events_m":[],"phase":null,"training_level":null,"queries":["最大摄氧量","VO2max"]}}}
~~~

## 示例 6 · 分析本人已经完成的一堂课

假设 todo.today 为 2026-12-13。用户问「备战 5K，帮我分析昨天下午的 6×800 米间歇，恢复够吗？」

~~~json
{"schema_version":1,"status":"ok","data":{"route":"diagnosis","safety":"normal","activity_query":{"day":"2026-12-12","period":"afternoon","kind":"run"},"knowledge_query":{"events_m":[5000],"phase":null,"training_level":null,"queries":["间歇跑","间歇训练 恢复","间歇时间"]},"todo_plan":{"goal":"分析这堂跑步课的恢复安排","steps":[{"step":"resolve_activity","deliverable":"确认课次"},{"step":"diagnose","deliverable":"根据实绩和资料解释恢复安排"}]},"missing_fields":[]}}
~~~

## 示例 7 · 没说日期

用户问「我上次力量课的负荷怎么样？」

~~~json
{"schema_version":1,"status":"ok","data":{"route":"diagnosis","safety":"normal","activity_query":{"day":null,"period":null,"kind":"strength"},"knowledge_query":{"events_m":[],"phase":null,"training_level":null,"queries":["力量训练","力量负荷","训练负荷"]},"todo_plan":{"goal":"分析选中力量课的负荷","steps":[{"step":"resolve_activity","deliverable":"确认课次"}]},"missing_fields":[]}}
~~~

## 示例 8 · 时间不明确

用户问「分析上个月中旬那堂课。」

~~~json
{"schema_version":1,"status":"needs_input","data":{"route":"clarify","safety":"normal","activity_query":null,"knowledge_query":null,"missing_fields":["day"],"todo_plan":{"goal":"确定训练日期","steps":[{"step":"clarify","deliverable":"请用户指定一天"}]}}}
~~~
