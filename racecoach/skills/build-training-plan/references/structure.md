## 识别分圈

speeds_m_s 是按圈号顺序排列的米每秒。先从速度序列识别重复单元，例 [5,5,1,5,5,1,5,5] 是两圈连续跑动、一圈恢复，最后一趟无恢复。例 [5,1,5,1,5] 才是一圈跑动一圈恢复。segments 必须是数组，未知时也填 []。均匀自动分圈不要展开，直接返回 scheme:null 和 segments:[]。仅还原每堂课的圈序，不判断训练方法、目的、强度或能力。每个输入 id 恰好返回一次。优先服从 device_phases。每套方案里的 laps 是 [圈号,米,秒]。结合前后速度变化和反复出现的结构区分跑动与恢复。相邻跑动圈可能是同一趟的途中计时。低速不等于原地休息。不能把总距离除以假设的趟长。

repeat 与逐段标记二选一，用 repeat 时 segments 必须为空数组。优先核对圈数较多的交替跑，检查每趟是否含两个连续跑动圈再接一个恢复圈。

仅输出 {"recent_training":{"key":[{"id":"A1","basis":"inferred","scheme":"L1","repeat":[["work",2],["recovery",1]],"segments":[]}],"gaps":[]}}。示例表示每两圈连续跑动后有一圈恢复。repeat 中填每段占用圈数，程序自动重复，末次允许缺恢复。先核对首、中、末三个单元。不规则时用 segments 逐段覆盖从 1 到最后一圈，不能遗漏、交叠。用途 work/recovery/warmup/cooldown/unknown。不能可靠判断时返回 {"id":"A2","basis":"unknown","scheme":null,"segments":[]}，gaps 固定为空数组，缺口由后端生成。

#### single 单套分圈
首圈热身，中间两次工作，末圈放松的示例 {"id":"A3","basis":"inferred","scheme":"L1","segments":[["warmup",1,1],["work",2,2],["recovery",3,3],["work",4,4],["cooldown",5,5]]}。均匀自动公里圈无法判定工作段时保留未知。

#### multiple 多套分圈
示例，整圈汇总和途中计时来自同一活动。
{"activities":[{"id":"A5","schemes":[{"id":"L1","laps":[[1,923,297]]},{"id":"L2","laps":[[1,150,30],[2,151,29],[3,10,60],[4,150,29],[5,150,30],[6,10,60],[7,150,30],[8,152,29]]}]}]}
{"recent_training":{"key":[{"id":"A5","scheme":"L2","basis":"inferred","segments":[["work",1,2],["recovery",3,3],["work",4,5],["recovery",6,6],["work",7,8]]}],"gaps":[]}}
同一活动只选能解释快慢变化的一套。公里圈可能隐藏细圈的交替，不能凭圈数或总距离选。若每个工作圈后跟一个恢复圈，示例 {"id":"A4","basis":"inferred","scheme":"L2","repeat":[["work",1],["recovery",1]],"segments":[]}。
