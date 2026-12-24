/** 逐周展示已复核的课表。模型内容只作为文本，所有距离和时间沿用后端单位。 */
import { stages, type Goal } from "./goal_form.js";
import { exercises } from "./intake_data.js";
import { venues } from "./profile_fields.js";
import { elapsed } from "./race_time.js";

/** 固定恢复按秒显示，趟间也可按实际跑时和跑休比执行。 */
interface RecoveryStep {
  mode:string; duration_s?:number; work_rest_ratio?:[number, number]; distance_m?:number;
  until_hr?:number; condition?:string;
}
/** 恢复可以连续执行多项，顺序与原文一致。 */
type Recovery = RecoveryStep | {steps:RecoveryStep[]};
/** 跑步强度及其个人依据。 */
interface Target { min: number; max: number; unit: "percent"|"rpe"|"bpm"|"s_per_km"|"s_per_rep"; basis: string }
/** 跑步记录每趟距离或用时，动作记录每组工作量。 */
type Block = { purpose?: string; subpurpose?:string; exercise_name?:string; between_sets?:Recovery; after_block?:Recovery; sets: number; source_id?:string; support_ids?:string[] } & (
  { type: "running"; reps_per_set:number; distance_m?:number; duration_s?:number;
    estimated_m?:[number, number]; pace_source?:string;
    target:Target; between_reps?:Recovery } |
  { type:"strength"|"conditioning"|"technique"; exercise:string; amount:number; unit:"reps"|"duration"|"distance";
    intensity:string; rest_s?:number; weight_kg?:number; percent_1rm?:number }
);
/** 同一天可有多堂训练或多场比赛，保留服务端顺序。 */
interface Session {
  date:string; week:number; kind:"training"|"race"|"reserved"|"rest"|"unavailable"; start?:string;
  purpose?:string; reason?:string; duration_s?:number; venue?:string; entry_id?:string; event_m?:number;
  warmup_ids?:string[]; cooldown_ids?:string[]; high_intensity?:boolean; warmup?:string; cooldown?:string; blocks:Block[]; evidence_ids?:string[];
}
/** 预览包含计划目标和按排课复算的结果。未知量不能当零或用目标值补齐。 */
export interface Schedule {
  status:"pass" | "needs_review"; gaps?:string[]; resumable?:boolean; model:string; notices:string[]; sessions:Session[];
  phases:{start:string; end:string; objective:string; selection_reason:string; load_strategy?:string; evidence_ids:string[]}[];
  weeks:{week:number; work_only?:boolean; original_estimate?:{total_goal_m:{minimum:number; maximum:number}}; objective:string; basis:string; total_goal_m?:{minimum:number; maximum:number}; evidence_ids:string[]}[];
  checks:{week:number; total_status?:string; training_days:number; hard_days:number; total?:{range_m?:number[]; known_range?:number[]}}[];
  sources:{id:string; title:string; locator:string}[];
}

/** 统一以纯文本创建节点，避免把原文或模型回复当作页面代码执行。 */
function node<K extends keyof HTMLElementTagNameMap>(tag:K, value = "", style = ""): HTMLElementTagNameMap[K] {
  const el = document.createElement(tag);
  el.textContent = value;
  el.className = style;
  return el;
}

/** 每段时长保留零散秒数。 */
function duration(seconds:number):string {
  const min = Math.floor(seconds / 60);
  const rest = seconds % 60;
  if (!min) return rest + " 秒";
  return min + " 分钟" + (rest ? " " + rest + " 秒" : "");
}

/** 恢复方式由后端明确提供，不从训练目的推断。 */
function recovery(r:Recovery):string {
  if ("steps" in r) return r.steps.map(recovery).join(" → ");
  const modes:Record<string,string> = {walk:"走动", stand:"原地", jog:"慢跑", passive:"被动恢复", continuous:"连续衔接"};
  return [Object.hasOwn(modes, r.mode) ? modes[r.mode] : r.mode,
    r.distance_m && r.distance_m + " 米", r.duration_s && duration(r.duration_s),
    r.work_rest_ratio && "跑休比 " + r.work_rest_ratio.join("∶"),
    r.until_hr && "至心率 " + r.until_hr + " 次/分", r.condition].filter(Boolean).join(" ");
}

/** 配速按整秒显示，百分比只显示原有强度，不推算目标成绩。 */
function intensity(t:Target):string {
  const unit = {s_per_rep:" 秒/趟", percent:"%", rpe:" RPE", bpm:" 次/分", s_per_km:" /公里"};
  /** 先取整再转分秒，避免秒数显示为 60。 */
  const value = (v:number) => t.unit === "s_per_km" ? elapsed(Math.round(v)*1000, true) : String(v);
  return value(t.min) + (t.min === t.max ? "" : "–" + value(t.max)) + unit[t.unit] + " · " + t.basis;
}

/** 分开标明趟间与组间恢复，动作名称复用补录目录。 */
function exercise(b:Block, refs:string[]):HTMLElement {
  const item = node("li");
  const lines = [];
  if (b.type === "running") {
    const each = b.distance_m ? b.distance_m + " 米" : duration(b.duration_s!);
    const amount = (b.sets > 1 ? b.sets + " 组 × " : "") + (b.reps_per_set > 1 ? b.reps_per_set + " 趟 × " : "") + each;
    item.append(node("strong", [b.subpurpose || b.purpose, amount].filter(Boolean).join(" · ")));
    lines.push(intensity(b.target));
    // 估算仅供查看总跑量，运动员仍按上方的每趟时间和强度执行。
    if (b.duration_s) {
      if (b.estimated_m && b.pace_source) {
        const [low, high] = b.estimated_m.map(Math.round);
        lines.push(`工作段合计约 ${low === high ? low : low + "–" + high} 米（${b.pace_source}）`);
      } else {
        lines.push("缺少可比配速，工作段只统计时间");
      }
    }
    if (b.between_reps) lines.push("趟间" + recovery(b.between_reps));
  } else {
    const name = b.exercise_name || exercises[b.type].find(e => e[0] === b.exercise)?.[1] || b.exercise;
    const each = b.unit === "duration" ? duration(b.amount) : b.amount + (b.unit === "distance" ? " 米" : " 次");
    item.append(node("strong", [b.subpurpose || b.purpose, name, b.sets + " 组 × 每组 " + each].filter(Boolean).join(" · ")));
    lines.push(b.intensity);
    if (b.weight_kg) lines.push(b.weight_kg + " kg");
    if (b.percent_1rm) lines.push(b.percent_1rm + "% 1RM");
    if (b.rest_s) lines.push("组间休息 " + duration(b.rest_s));
  }
  if (b.between_sets) lines.push("组间" + recovery(b.between_sets));
  if (b.after_block) lines.push("进入下一段前" + recovery(b.after_block));
  // 长课只列一次书名和页码，每段用课内序号指向对应资料。
  if (refs.length > 1 && b.source_id) {
    const labels = [b.source_id, ...(b.support_ids ?? [])].map(k => refs.indexOf(k) + 1).filter(n => n > 0);
    if (labels.length) lines.push("依据 " + labels.map(n => "[" + n + "]").join(" "));
  }
  item.append(node("p", lines.join(" · ")));
  return item;
}

/** 按真实来源编号找书名、页码或笔记行号。 */
function cite(parent:HTMLElement, plan:Schedule, ids:string[] = [], numbered = false):void {
  const refs = plan.sources.filter(s => ids.includes(s.id));
  if (refs.length) parent.append(node("p", "依据 · " + refs.map((s, i) => (numbered && refs.length > 1 ? "[" + (i+1) + "] " : "") + s.title + " " + s.locator).join("；"), "plan-ref"));
}

/** 当地日历日期不做时区偏移。相同日期的早晚两练各占一行。 */
function session(s:Session, plan:Schedule, goals:Goal[]):HTMLElement {
  const day = new Date(s.date + "T00:00:00Z").getUTCDay();
  const date = node("time", s.date.slice(5).replace("-", "/") + " 周" + "日一二三四五六"[day]);
  const row = node("div", "", "plan-row " + s.kind);
  row.append(date);
  if (s.kind !== "training") {
    const entry = goals.flatMap(g => g.entries).find(e => e.id === s.entry_id);
    const race = [s.start, s.event_m + " 米", entry && stages[entry.stage], s.kind === "reserved" ? "待晋级" : "比赛"].filter(Boolean);
    row.append(node("span", s.kind === "unavailable" ? "无可用时段" : s.kind === "rest" ? "休息" : race.join(" · ")));
    if (s.reason && s.kind === "rest") row.append(node("small", s.reason));
    return row;
  }
  const detail = node("details");
  const title = node("summary", [s.start, s.purpose].filter(Boolean).join("  "));
  title.append(node("small", [s.high_intensity ? "重点课" : "", venues[s.venue!], duration(s.duration_s!)].filter(Boolean).join(" · ")));
  const list = node("ol");
  const refs = plan.sources.filter(source => s.evidence_ids?.includes(source.id)).map(source => source.id);
  list.append(...s.blocks.map(b => exercise(b, refs)));
  /** 热身和放松沿用整堂课的引用序号。 */
  const labels = (ids:string[] = []) => ids.map(id => refs.indexOf(id) + 1).filter(n => n > 0)
    .map(n => " [" + n + "]").join("");
  detail.append(title, node("p", "热身 · " + s.warmup + labels(s.warmup_ids)),
    list, node("p", "放松 · " + s.cooldown + labels(s.cooldown_ids)));
  if (s.reason) detail.append(node("p", s.reason));
  cite(detail, plan, refs, true);
  row.append(detail);
  return row;
}

/** 米数区间转为公里，完整值缺失时单列已知小计。 */
function km(range:number[]):string {
  return [...new Set(range.map(m => Number((m/1000).toFixed(3))))].join("–") + " 公里";
}

/** 只读草稿只含日期和文字摘要，不能当作已复核的训练处方。 */
interface PreviewWeek {
  week:number; objective:string; problem?:string; training_count?:number;
  days:{date:string; items:string[]}[];
}

/** 中断结果兼容没有逐周摘要的旧任务。 */
export type Unfinished =
  | {status:"incomplete"; stage:"outline"|"weekly_plan"|"daily_plan"; gaps:string[]; completed_weeks?:number; preview_weeks?:PreviewWeek[]}
  | {status:"needs_review"; stage:"review"; start:string; end:string; weeks_count:number; checked_count:number; gaps:string[]};

/** 旧进度保存的是整行文字。仅转换旧版跑步组次格式，避免重新请求模型。 */
function previewText(text:string):string {
  return text.replace(/(\d+) 组 × (\d+) 趟 × (\d+) (秒|米)/g,
    /** 保留多组或多趟的次数，距离仍按米显示。 */
    (_, sets, reps, value, unit) => [
      Number(sets) > 1 && sets + " 组", Number(reps) > 1 && reps + " 趟",
      unit === "秒" ? duration(Number(value)) : value + " 米"
    ].filter(Boolean).join(" × "));
}

/** 用真实日期展示已生成部分。空白日期不会被标为休息日。 */
function renderPreview(root:HTMLElement, weeks:PreviewWeek[], gaps:string[]):void {
  const missing = weeks.flatMap(w => w.days).filter(day => !day.items.length).length;
  // 旧任务没有记录可读课数，避免将比赛、休息或不可训练日计为训练。
  const counted = weeks.every(w => w.training_count !== undefined);
  const count = weeks.reduce((sum, w) => sum + (w.training_count ?? 0), 0);
  const title = node("strong", counted
    ? (count ? "排课预览 · 含 " + count + " 堂训练" : "尚未排出可查看的训练课")
    : "历史排课预览 · 请继续生成以更新课表");
  const notice = node("p", "尚未通过完整检查，仅供查看，请勿照此训练。" +
    (missing ? "其中 " + missing + " 天待补齐。" : ""), "plan-notice");
  const list = weeks.map((week, index) => {
    const panel = node("details", "", "plan-basis");
    panel.open = index === 0;
    panel.append(node("summary", "第 " + week.week + " 周 · " + week.objective + (week.problem ? " · 待核对" : "")));
    if (week.problem) panel.append(node("p", week.problem, "plan-notice"));
    for (const day of week.days) {
      const row = node("p");
      row.append(node("strong", day.date + "　"), node("span", day.items.map(previewText).join(" / ") || "待补齐"));
      panel.append(row);
    }
    return panel;
  });
  const other = gaps.filter(g => !weeks.some(w => w.problem && g.startsWith("第" + w.week + "周：" + w.problem)));
  root.replaceChildren(title, notice, ...list, ...other.map(g => node("p", g)));
}

/** 有排课记录就先展示，尚无逐日内容时显示未完成的步骤。 */
export function renderUnfinished(root:HTMLElement, data:Unfinished):void {
  if (data.status === "incomplete" && data.preview_weeks?.length) {
    renderPreview(root, data.preview_weeks, data.gaps);
    return;
  }
  const stages = {outline:"训练大纲", weekly_plan:"周负荷规划", daily_plan:"每日排课"};
  const title = data.status === "needs_review" ? "草稿已生成，待核对" : "训练计划未生成完整";
  const detail = data.status === "needs_review"
    ? data.start + " 至 " + data.end + " · 共 " + data.weeks_count + " 周。专业复核未通过，此记录没有可展示的每日课表。"
    : (stages[data.stage] || "计划生成") + "未完成。" +
      (data.completed_weeks ? "已排完 " + data.completed_weeks + " 周。以下周次待补齐，尚未进行整份复核。" : "");
  const reasons = node("ul");
  for (const gap of data.gaps) reasons.append(node("li", gap));
  root.replaceChildren(node("strong", title), node("p", detail), reasons,
    node("small", "本次未启用计划。再次确认时会复用有效进度。"));
}

/** 默认打开第一周，只渲染所选周。跨阶段周仍按完整周展示。 */
export function renderSchedule(root:HTMLElement, plan:Schedule, goals:Goal[]):void {
  const head = node("div", "", "plan-overview");
  const draft = plan.status === "needs_review";
  const label = draft ? (plan.resumable ? "完整草稿 · 复核未完成" : "完整草稿 · 复核未通过") : "已通过模型复核";
  head.append(node("strong", label + " · " + plan.weeks.length + " 周"),
    node("small", plan.model + " · 已保存到本机 · 尚未启用"));
  // 警示始终显示。问题较多时仅折叠具体原因，不遮挡按周查看课表。
  const warning = node("section", "", "plan-notice");
  if (draft) {
    warning.append(node("strong", "仅供查看，请勿按此草稿训练。"));
    const reasons = node("details");
    const gaps = plan.gaps || [];
    reasons.open = gaps.length <= 3;
    reasons.append(node("summary", "复核说明（" + gaps.length + "）"));
    const list = node("ul");
    for (const gap of gaps) list.append(node("li", gap));
    reasons.append(list);
    warning.append(reasons);
  }
  const phases = node("details", "", "plan-phases");
  phases.append(node("summary", "查看 " + plan.phases.length + " 个训练阶段及依据"));
  for (const phase of plan.phases) {
    phases.append(node("strong", phase.start + " 至 " + phase.end), node("p", phase.objective));
    if (phase.load_strategy) phases.append(node("p", phase.load_strategy));
    phases.append(node("p", phase.selection_reason));
    cite(phases, plan, phase.evidence_ids);
  }
  const bar = node("div", "", "plan-weeks");
  const prev = node("button", "上一周", "control-button");
  const next = node("button", "下一周", "control-button");
  const week = node("select");
  week.setAttribute("aria-label", "查看计划周");
  const rows = plan.weeks.map(w => plan.sessions.filter(s => s.week === w.week));
  rows.forEach((days,i) => week.add(new Option("第 " + (i+1) + " 周 · " + days[0].date.slice(5) + " 至 " + days.at(-1)!.date.slice(5))));
  const body = node("div");
  /** 对旧版计划保留原显示，避免把含辅助跑的旧总量解释成正式跑量。 */
  function volumeNotice(status?:string, formal?:boolean):HTMLElement[] {
    const messages:Record<string,string> = {
      near:"排课跑量略偏离预估，偏差在 5% 以内。", above:"正式跑量超过周预估，请复核。",
      below:"正式跑量低于周预估，请复核。", unknown:"部分工作段无法估距，暂不能判断全周跑量。",
      partial:"排课估距与周预估区间部分重叠。"
    };
    return formal && status && messages[status] ? [node("p", messages[status])] : [];
  }

  /** 切周只使用已返回的课表，不重复请求模型。 */
  function show(i:number):void {
    week.selectedIndex = i;
    prev.disabled = i === 0;
    next.disabled = i === rows.length - 1;
    const w = plan.weeks[i];
    const check = plan.checks.find(c => c.week === w.week)!;
    const total = check.total;
    const distance = total?.range_m ? "排课跑量 " + km(total.range_m)
      : total?.known_range ? "可计距部分 " + km(total.known_range) : "跑量未确定";
    const basis = node("details", "", "plan-basis");
    basis.append(node("summary", "本周目标与依据"));
    if (total?.known_range && !total.range_m) basis.append(node("p", "部分跑段无法估距，已知距离不代表全周跑量。"));
    if (w.total_goal_m) basis.append(node("p", "预估跑量 " + km([w.total_goal_m.minimum, w.total_goal_m.maximum])));
    if (w.work_only) {
      const initial = w.original_estimate?.total_goal_m;
      if (initial) basis.append(node("p", "调整前预估 " + km([initial.minimum, initial.maximum])));
      basis.append(node("p", "只统计正式跑动，不含热身、放松、恢复慢跑和比赛。"));
    }
    basis.append(node("p", w.basis));
    cite(basis, plan, w.evidence_ids);
    body.replaceChildren(node("h3", w.objective), node("p", "训练 " + check.training_days + " 天 · 重点训练 " +
      check.hard_days + " 天 · " + distance),
      ...volumeNotice(check.total_status, w.work_only), basis, ...rows[i].map(s => session(s, plan, goals)));
  }
  prev.onclick = () => show(week.selectedIndex - 1);
  next.onclick = () => show(week.selectedIndex + 1);
  week.onchange = () => show(week.selectedIndex);
  bar.append(prev, week, next);
  show(0);
  const notices = [...new Set(plan.notices)].map(t => node("p", t, "plan-notice"));
  const reminders = node("details", "", "plan-reminders");
  reminders.append(node("summary", "查看 " + notices.length + " 条复核提醒"), ...notices);
  root.replaceChildren(head, ...(draft ? [warning] : []), ...(notices.length ? [reminders] : []), phases, bar, body);
}
