/** 展示按周训练负荷，以及每个数值对应的训练和设备来源。 */

import { api, requestMessage } from "./api.js";
import catalog from "./intake_catalog.js";
import { sportNames } from "./intake_data.js";

/** 同一目的的已标记工作段，不能再加入整课跑量。 */
interface PurposeTotal {
  kind: string; purpose: string | null; session_count: number; dates: string[];
  distance_m?: Metric; duration_ms?: Metric;
}

/** 每对相邻训练的实际空档。未知时不显示零小时。 */
interface Interval {
  from_date: string; to_date: string; gap_ms: number | null; flags: string[];
}

/** 以当地训练日期统计，同日两练只占一个训练日。 */
interface Distribution {
  days: string[]; max_consecutive_days: number; max_consecutive_high_days: number;
  high_intervals: Interval[];
  high_sessions: string[]; unknown_intensity: string[]; intervals: Interval[];
}

/** 某项已知合计及其覆盖数，空值表示未取得。 */
interface Metric { value: number | null; known: number; total: number }

/** 已保存的一组跑动，包含各趟距离、用时和可用恢复。 */
interface Sprint {
  purpose: string | null; intensity: number | "all_out" | null; reps: number;
  distance_m: Metric; duration_ms: Metric; recovery_ms: Metric;
  recovery_ms_per_rep: number | null;
  bouts: { distance_m: number | null; duration_ms: number | null; recovery_ms: number | null }[];
}

/** 力量或练习明细。重量在来源中为克，时间为毫秒。 */
interface Exercise {
  exercise_key?: string; drill_key?: string; set_count: number | null;
  reps_per_set?: number | null; distance_m_per_set?: number | null; active_duration_ms_per_set?: number | null;
  added_weight_g?: number; percent_1rm?: number;
}

/** 一周中的同类动作。各组同量时才提供统一的每组用量。 */
interface ExerciseTotal {
  kind: string; exercise: string; unit: string | null; amount: Metric; sets: Metric; per_set: number | null;
}

/** 一堂课的指标及来源。归课后的整堂课只出现一次。 */
interface Session {
  activity_id: string; local_date: string; source: "coros" | "manual" | "combined"; kind: string; sport_name: string | null;
  observed_distance_m: number | null; observed_duration_ms: number | null;
  rpe: number | null; session_duration_ms: number | null; srpe: number | null; needs_review: boolean;
  formal_running_m: { value: number | null; complete: boolean; reason: string | null } | null;
  estimated_running_m: { value: number | null; basis: "formal" | "coros" | "unavailable" } | null;
  coros_load: Metric; sprint_groups: Sprint[]; exercises: Record<string, Exercise[]>;
  device_activities: { activity_id: string; source_version: number; kind: string; sport_name: string | null;
    distance_m: number | null; duration_ms: number | null; load: number | null }[];
}

/** 报告中的周总量、运动分类和逐课明细。 */
export interface Report {
  records_complete: boolean;
  sessions_without_purpose: number;
  purposes: PurposeTotal[];
  distribution: Distribution;
  period_start: string; period_end: string; current_week_start: string; session_count: number;
  formal_running_m: Metric & { complete: number }; srpe: Metric; coros_load: Metric;
  estimated_running_m: Metric & { formal_count: number; coros_count: number };
  sports: {kind: string; session_count: number; duration_ms: Metric; distance_m: Metric | null}[];
  sprints: Omit<Sprint, "bouts" | "recovery_ms_per_rep">[];
  exercises: ExerciseTotal[];
  sessions: Session[];
}

const dialog = document.querySelector<HTMLDialogElement>("#load-dialog")!;
const trigger = document.querySelector<HTMLButtonElement>("#load-open")!;
const previous = document.querySelector<HTMLButtonElement>("#load-previous")!;
const next = document.querySelector<HTMLButtonElement>("#load-next")!;
const retry = document.querySelector<HTMLButtonElement>("#load-retry")!;
const range = document.querySelector<HTMLElement>("#load-range")!;
const status = document.querySelector<HTMLElement>("#load-status")!;
const content = document.querySelector<HTMLElement>("#load-content")!;
const names: Record<string, string> = { ...sportNames, mixed: "混合训练" };
const sources = { coros: "高驰", combined: "组合训练", manual: "手动记录" };
const purposes = new Map(Object.entries(catalog.sprint_purposes).map(([label, key]) => [key, label]));
let report: Report | null = null;
let requestedWeek: string | undefined;
let request = 0;
let showEstimate = false;

/** 在浏览器时区之外移动当地日期，避免跨时区改变周次。 */
export function offsetDay(day: string, days: number): string {
  const result = new Date(`${day}T00:00:00Z`);
  result.setUTCDate(result.getUTCDate() + days);
  return result.toISOString().slice(0, 10);
}

/** 显示一个保留两位小数的已知数值。 */
function number(value: number | null): string {
  return value === null ? "—" : value.toLocaleString("zh-CN", {maximumFractionDigits: 2});
}

/** 用米或公里展示距离。 */
function meters(value: number | null): string {
  if (value === null) return "—";
  return value >= 1000 ? `${number(value / 1000)} 公里` : `${number(value)} 米`;
}

/** 用分秒展示记录用时。未知不显示成零。 */
function elapsed(value: number | null): string {
  if (value === null) return "—";
  const minutes = Math.floor(value / 60_000);
  const seconds = value % 60_000 / 1000;
  return minutes ? `${minutes} 分 ${number(seconds)} 秒` : `${number(seconds)} 秒`;
}

/** 用文字指出有多少参与项缺值，便于对照已知合计。 */
function partial(metric: Metric, unit: string): string {
  return metric.known < metric.total ? `（${metric.known}/${metric.total} ${unit}有数据）` : "";
}

/** 创建安全显示文本的标签。 */
function line(tag: string, text: string): HTMLElement {
  const element = document.createElement(tag);
  element.textContent = text;
  return element;
}

/** 创建按需展开的明细块。 */
function disclosure(title: string): HTMLDetailsElement {
  const details = document.createElement("details");
  details.className = "load-details";
  details.append(line("summary", title));
  return details;
}

/** 由已有动作目录和目的字典获取用户在录入时看到的名称。 */
function exerciseName(kind: string, exercise: string | undefined): string {
  const list = catalog.exercises[kind as keyof typeof catalog.exercises];
  return list?.find(item => item[0] === exercise)?.[1] ?? "其他动作";
}

/** 把区间训练量写成一行，恢复用时与跑动用时分别展示。 */
function sprintText(group: Report["sprints"][number]): string {
  const intensity = group.intensity === "all_out" ? "全力" : group.intensity === null ? "强度未填" : `${group.intensity}%`;
  return `${purposes.get(group.purpose) ?? "目的未填"} · ${intensity} · ${group.reps} 趟 · ${meters(group.distance_m.value)}${partial(group.distance_m, "趟")} · 跑动 ${elapsed(group.duration_ms.value)} · 已知恢复 ${elapsed(group.recovery_ms.value)}`;
}

/** 根据登记单位显示动作的每组用量或总量。 */
function exerciseAmount(unit: string | null, value: number): string {
  if (unit === "reps") return `${number(value)} 次`;
  return unit === "distance_m" ? meters(value) : elapsed(value);
}

/** 逐课明细分别标注组数、每组用量、总量及已有负重。 */
function exerciseText(kind: string, item: Exercise): string {
  const unit = item.reps_per_set != null ? "reps" : item.distance_m_per_set != null ? "distance_m" : "duration_ms";
  const amount = item.reps_per_set ?? item.distance_m_per_set ?? item.active_duration_ms_per_set;
  const size = amount == null ? "每组用量未填" : `每组 ${exerciseAmount(unit, amount)}`;
  const total = amount == null || item.set_count == null ? null : `共 ${exerciseAmount(unit, amount * item.set_count)}`;
  const weight = item.added_weight_g != null ? `${number(item.added_weight_g / 1000)} 公斤`
    : item.percent_1rm != null ? `最大重量的 ${item.percent_1rm}%` : null;
  return [exerciseName(kind, item.exercise_key ?? item.drill_key),
    item.set_count == null ? "组数未填" : `${item.set_count} 组`, size, total, weight].filter(Boolean).join(" · ");
}

/** 周汇总保持总量的含义。每组用量不同时，只报各组加总。 */
function exerciseTotalText(item: ExerciseTotal): string {
  const sets = item.sets.value === null ? "组数未填" : `${item.sets.value} 组${partial(item.sets, "项")}`;
  const size = item.per_set === null ? null : `每组 ${exerciseAmount(item.unit, item.per_set)}`;
  const total = item.amount.value === null ? "总量待补充"
    : `${item.amount.known < item.amount.total ? "已知合计" : "共"} ${exerciseAmount(item.unit, item.amount.value)}${partial(item.amount, "项")}`;
  return [names[item.kind], exerciseName(item.kind, item.exercise), sets, size, total].filter(Boolean).join(" · ");
}

/** 在正式跑量旁展开估算与数据覆盖数，切换时保留其他已展开的逐课明细。 */
function estimatePanel(estimate: Report["estimated_running_m"]): HTMLElement {
  const section = document.createElement("div");
  section.className = "load-estimate";
  const toggle = document.createElement("button");
  toggle.type = "button";
  toggle.className = "control-button";
  const measurement = document.createElement("div");
  measurement.className = "load-estimate-value";
  measurement.id = "load-estimate-value";
  toggle.setAttribute("aria-controls", measurement.id);
  const value = estimate.value === null ? "待确认" : meters(estimate.value);
  measurement.append(line("p", `估算跑量 ${value}`), line("p",
    `${estimate.formal_count} 堂用正式距离 · ${estimate.coros_count} 堂用高驰总距离` +
    (estimate.total > estimate.known ? ` · ${estimate.total - estimate.known} 堂缺整课距离` : "") +
    "。高驰总距离可能含热身和放松。"));
  /** 同步按钮状态、汇总数字和逐课估算依据。 */
  function updateVisibility(): void {
    toggle.textContent = showEstimate ? "收起估算跑量" : "查看估算跑量";
    toggle.setAttribute("aria-expanded", String(showEstimate));
    measurement.hidden = !showEstimate;
    content.dataset.showEstimate = String(showEstimate);
  }
  toggle.addEventListener("click", () => {
    showEstimate = !showEstimate;
    updateVisibility();
  });
  updateVisibility();
  section.append(toggle, measurement);
  return section;
}

/** 展开一堂课即可核对局部缺项、跑动和动作明细，以及实际采用的高驰来源。 */
function sessionDetails(session: Session): HTMLElement {
  const title = session.source === "combined" ? `组合训练 · ${names[session.kind]}` : session.sport_name || names[session.kind];
  const row = disclosure(`${session.local_date} · ${title} · ${sources[session.source]}`);
  const running = session.formal_running_m;
  if (session.needs_review) row.append(line("p", "高驰来源已更新，请核对相关补录或归课数据。"));
  if (running) {
    const value = running.value === null ? "待确认" : meters(running.value);
    const label = running.value !== null && !running.complete ? "已确认跑量" : "跑量";
    row.append(line("p", `${label}（不含热身和放松） ${value}` +
      (running.complete ? "" : ` · ${running.reason}`)));
  }
  const estimate = session.estimated_running_m;
  if (estimate) {
    const basis = estimate.basis === "formal" ? "正式距离" : estimate.basis === "coros" ? "高驰总距离" : "缺整课距离";
    const value = estimate.value === null ? "待确认" : meters(estimate.value);
    const note = line("p", `估算用值 ${value} · ${basis}`);
    note.className = "load-estimate-source";
    row.append(note);
  }
  const missingEffort = [session.rpe === null ? "缺用力评分" : "", session.session_duration_ms === null ? "缺全课时长" : ""]
    .filter(Boolean).join("、");
  row.append(line("p", `主观负荷 ${number(session.srpe)}${missingEffort ? ` · ${missingEffort}` : ""}`));
  if (session.observed_duration_ms !== null) row.append(line("p", `已记录用时 ${elapsed(session.observed_duration_ms)}`));
  if (session.observed_distance_m !== null && session.source !== "combined") {
    row.append(line("p", `${session.source === "coros" ? "高驰总距离" : "手动记录距离"} ${meters(session.observed_distance_m)}`));
  }
  for (const group of session.sprint_groups) {
    row.append(line("p", sprintText(group)));
    group.bouts.forEach((bout, index) => row.append(line("p", `第 ${index + 1} 趟 · ${meters(bout.distance_m)} · ${elapsed(bout.duration_ms)} · 随后恢复 ${elapsed(bout.recovery_ms)}`)));
  }
  for (const [kind, items] of Object.entries(session.exercises)) {
    for (const item of items) row.append(line("p", `${names[kind]} · ${exerciseText(kind, item)}`));
  }
  if (session.device_activities.length) {
    const devices = disclosure(`高驰来源 · ${session.device_activities.length} 条`);
    for (const item of session.device_activities) {
      devices.append(line("p", `${item.sport_name || names[item.kind]} · ${meters(item.distance_m)} · ${elapsed(item.duration_ms)} · 高驰负荷 ${number(item.load)}`));
    }
    row.append(devices);
  }
  return row;
}

/** 显示相邻训练的间隔及需要留意的情况，不把提示当成恢复不足的结论。 */
function recoveryLine(pair: Interval): string {
  const labels: Record<string, string> = {
    order_unknown: "当天顺序未知", overlap: "记录时间重叠", time_unknown: "起止时间不全",
    consecutive_high: "连续高强度刺激", consecutive_intervals: "连续多趟跑动", leg_load: "留意下肢恢复",
  };
  const gap = pair.gap_ms === null ? "间隔未知" : pair.gap_ms < 3600000
    ? `间隔 ${elapsed(pair.gap_ms)}` : `间隔 ${number(pair.gap_ms / 3600000)} 小时`;
  return [`${pair.from_date.slice(5)} → ${pair.to_date.slice(5)}`, gap, ...pair.flags.map(flag => labels[flag] ?? flag)].join(" · ");
}

/** 只汇总有明确来源的目的。混合课可有多项目的，不能把各目的课次数相加。 */
function loadDetails(data: Report): HTMLElement {
  const dist = data.distribution;
  const panel = disclosure(`训练目的与恢复 · ${dist.days.length} 天有训练记录`);
  const goals = new Map(Object.entries(catalog.strength_goals).map(([name, key]) => [key, name]));
  if (!data.records_complete) panel.append(line("p", "本周记录未确认齐全，以下仅统计已记录的训练。"));
  panel.append(line("h3", "训练目的"));
  for (const item of data.purposes) {
    const name = purposes.get(item.purpose) ?? goals.get(item.purpose ?? "") ?? "目的未确认";
    const amount = item.distance_m && item.duration_ms
      ? ` · ${meters(item.distance_m.value)}${partial(item.distance_m, "段")} · ${elapsed(item.duration_ms.value)}${partial(item.duration_ms, "段")}` : "";
    panel.append(line("p", `${names[item.kind]} · ${name} · ${item.session_count} 堂${amount}`));
  }
  panel.append(line("p", `还有 ${data.sessions_without_purpose} 堂没有明确目的。仅统计已标记的练习和工作段，排除单独的恢复段。混合课可出现在多个目的下。`));
  panel.append(line("h3", "训练分布与恢复"));
  panel.append(line("p", `最长连续训练 ${dist.max_consecutive_days} 天 · 有全力跑记录 ${dist.high_sessions.length} 堂 · 连续全力跑最长 ${dist.max_consecutive_high_days} 天`));
  panel.append(line("p", `${dist.unknown_intensity.length} 堂无法确认是否有高强度刺激。统计回看前 7 天，间隔从上一堂结束算到下一堂开始，仅供核对。`));
  if (dist.high_intervals.length) {
    panel.append(line("h3", "两次全力跑训练之间的间隔"));
    for (const pair of dist.high_intervals) panel.append(line("p", recoveryLine(pair)));
  }
  if (dist.intervals.length) panel.append(line("h3", "相邻训练间隔"));
  for (const pair of dist.intervals) panel.append(line("p", recoveryLine(pair)));
  return panel;
}

/** 渲染四项周概览及按需展开的各类训练量。 */
function renderLoad(data: Report): void {
  const summary = document.createElement("dl");
  summary.className = "load-summary";
  const run = data.formal_running_m;
  for (const [label, value, detail] of [
    ["已记录训练", `${data.session_count} 堂`, ""],
    ["跑量（不含热身和放松）", run.total && run.value === null ? "待确认" : meters(run.value),
      run.total ? `${run.complete}/${run.total} 堂跑步课的跑量完整` : ""],
    ["主观负荷", number(data.srpe.value), data.srpe.total ? `${data.srpe.known}/${data.srpe.total} 堂有评分和全课时长` : ""],
    ["高驰负荷", number(data.coros_load.value), data.coros_load.total ? `${data.coros_load.known}/${data.coros_load.total} 条高驰活动有值` : ""],
  ]) {
    const card = document.createElement("div");
    card.append(line("dt", label), line("dd", value));
    if (detail) card.append(line("p", detail));
    summary.append(card);
  }
  content.replaceChildren(summary);
  if (!data.sessions.length) return;
  if (run.total) {
    // 高驰的整课距离可能含热身或放松，汇总旁直接说明待确认的原因和核对位置。
    const note = line("p", "跑量累计已明确的正式跑动和慢跑恢复。");
    note.className = "intake-note";
    if (run.complete < run.total) {
      note.textContent += " 缺项时只统计已确认部分。高驰整课距离可在「逐课核对」查看，也可回到训练记录标记正式跑动分圈或核对归课距离。";
    }
    content.append(note, estimatePanel(data.estimated_running_m));
  }
  if (data.distribution) content.append(loadDetails(data));
  const types = disclosure("各运动用时与距离");
  for (const item of data.sports) {
    const distance = item.distance_m ? ` · 距离 ${meters(item.distance_m.value)}${partial(item.distance_m, "堂")}` : "";
    types.append(line("p", `${names[item.kind]} · ${item.session_count} 堂 · 已记录用时 ${elapsed(item.duration_ms.value)}${partial(item.duration_ms, "堂")}${distance}`));
  }
  content.append(types);
  if (data.sprints.length) {
    const sprints = disclosure("跑动段与专项组");
    for (const group of data.sprints) sprints.append(line("p", sprintText(group)));
    content.append(sprints);
  }
  const missingExercises = data.sessions.filter(session => Object.hasOwn(session.exercises, session.kind)
    && session.exercises[session.kind].length === 0);
  if (data.exercises.length || missingExercises.length) {
    const exercises = disclosure("力量、技术和体能练习量");
    for (const item of data.exercises) exercises.append(line("p", exerciseTotalText(item)));
    for (const session of missingExercises) {
      exercises.append(line("p", `${session.local_date} · ${names[session.kind]} · 动作明细待补充`));
    }
    content.append(exercises);
  }
  const sessions = document.createElement("section");
  sessions.className = "load-sessions";
  sessions.append(line("h3", "逐课核对"), ...data.sessions.map(sessionDetails));
  content.append(sessions);
}

/** 读取本周或指定周。关闭弹窗或切到别的请求后忽略迟到的结果。 */
async function loadWeek(start?: string): Promise<void> {
  requestedWeek = start;
  const current = ++request;
  previous.disabled = next.disabled = true;
  retry.hidden = true;
  status.textContent = "正在读取训练负荷…";
  const query = start ? `?period_start=${start}&period_end=${offsetDay(start, 6)}` : "";
  try {
    const data = await api<Report>(`/api/v1/dashboard${query}`);
    if (!dialog.open || current !== request) return;
    report = data;
    range.textContent = `${data.period_start} 至 ${data.period_end}`;
    renderLoad(data);
    status.textContent = data.session_count ? "" : "本周暂无训练记录。";
  } catch (error) {
    if (!dialog.open || current !== request) return;
    status.textContent = requestMessage(error, "无法读取训练负荷，请重试。");
    retry.hidden = false;
  } finally {
    if (dialog.open && current === request) {
      previous.disabled = report === null;
      next.disabled = report === null || report.period_start >= report.current_week_start;
    }
  }
}

trigger.addEventListener("click", () => {
  if (dialog.open) return;
  report = null;
  range.textContent = "";
  content.replaceChildren();
  dialog.showModal();
  void loadWeek();
});
previous.addEventListener("click", () => { if (report) void loadWeek(offsetDay(report.period_start, -7)); });
next.addEventListener("click", () => { if (report) void loadWeek(offsetDay(report.period_start, 7)); });
retry.addEventListener("click", () => void loadWeek(requestedWeek));
