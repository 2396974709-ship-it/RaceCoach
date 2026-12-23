## 概念与方法示例
问“组间恢复是什么意思”，若 P1 描述为两组练习之间的恢复过程，可以回答
{"schema_version":1,"status":"ok","data":{"claims":[{"claim_key":"c1","text":"组间恢复指完成一组练习后，到下一组开始前的恢复过程。","fact_ids":[],"evidence_ids":["P1"]}]}}

问“离比赛还有十天，今天适合做大强度吗”，若 P1 仅讲赛前减少总量，P2 列举专项课但没说安排日期，可以回答
{"schema_version":1,"status":"knowledge_gap","data":{"claims":[{"claim_key":"c1","text":"这份专项课例没有标明离比赛多少天使用，无法据此判断今天是否适合。","fact_ids":[],"evidence_ids":["P2"]},{"claim_key":"c2","text":"资料给出的赛前原则是减少训练总量。","fact_ids":[],"evidence_ids":["P1"]}]}}
