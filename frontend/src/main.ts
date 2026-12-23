/** 管理全站导航、高驰连接与同步、统一训练列表和共用体能详情。 */

import { forgetSavedManualDraft, intakeAction, manualTrainingActions } from "./intake.js";
import type { IntakeActivity } from "./intake.js";
import { sportNames } from "./intake_data.js";
import { ApiError, api } from "./api.js";
import { activityClock, openCombined, showCombinedSummary } from "./combined.js";
import { activityPeriods, periodLabels, withinScope } from "./activity_period.js";
import type { ActivityPeriod, SelectionScope } from "./activity_period.js";
import { activityLapsButton } from "./activity_laps.js";
import "./training_load.js";
import { showChat } from "./coach_chat.js";
import { showGoals } from "./race_goals.js";
import { showProfile } from "./profile.js";
import { manualTrainingChanged, setManualTimezone } from "./manual_intake.js";
import type { ManualListItem } from "./manual_intake.js";

/** 高驰连接查询的结果。reconnect 表示本机缺少可用的凭据。 */
interface ConnectionStatus {
  status: "connected" | "disconnected" | "reconnect";
}

/** 高驰活动或组合训练的列表字段。配速为每公里毫秒数。 */
interface SyncedActivity extends IntakeActivity {
  source: "coros" | "combined";
  starts_at: string | null;
  ends_at: string | null;
  timezone: string;
  display_period: ActivityPeriod;
  member_count: number;
  needs_review: boolean;
  average_heart_rate_bpm: number | null;
  max_heart_rate_bpm: number | null;
  average_cadence: number | null;
  elevation_gain_m: number | null;
  average_power_w: number | null;
  sport_name: string | null;
  distance_m: number | null;
  duration_ms: number | null;
  training_load: number | null;
  average_pace_ms_per_km: number | null;
}

/** 手动记录按所选日期展示，没有设备记录的起止时刻。用时为毫秒。 */
interface ManualActivity extends ManualListItem {
  source: "manual";
  duration_ms: number | null;
}

/** 统一列表里同一天的某条记录。手动记录有独立的小栏。 */
type Activity = SyncedActivity | ManualActivity;
type DaySection = ActivityPeriod | "manual";

/** 一页已筛选的活动。next_offset 为空表示没有下一页。 */
interface ActivityPage {
  activities: Activity[];
  next_offset: number | null;
  timezone: string;
}

/** 一组归课按钮及其对应的当地日期与显示时段。 */
interface SelectionControls {
  scope: SelectionScope;
  toggle: HTMLButtonElement;
  confirm: HTMLButtonElement;
  hint: HTMLElement;
}

/** 记录区块与其实际范围，控制其中复选框的显示和操作。 */
interface PeriodBlock {
  day: string;
  period: ActivityPeriod;
  element: HTMLElement;
}

/** 高驰给出明确上下界的配速区间。数值单位为每公里毫秒数。 */
interface PaceZone {
  name: string;
  fastest_ms_per_km: number;
  slowest_ms_per_km: number;
}

/** 单个距离的预测结果。平均配速可能由 RaceCoach 按完赛时间换算。 */
interface RacePrediction {
  distance_m: number;
  time_ms: number;
  pace_ms_per_km: number;
  pace_source: "coros" | "derived_from_time_and_distance";
}

/** 本机保存的一次高驰体能评估。旧记录可能没有完整配速区间。 */
interface FitnessSnapshot {
  fetched_at: string;
  data: {
    threshold_pace_ms_per_km: number | null;
    recovery_pace_fastest_ms_per_km: number | null;
    pace_zones?: PaceZone[];
    predictions: RacePrediction[];
  };
}

/** 活动、体能或负荷其中一项的同步结果。活动额外返回各类条数。 */
interface SyncSection {
  status: "ok" | "empty" | "partial" | "failed";
  new?: number;
  updated?: number;
  unchanged?: number;
  detail_missing?: number;
  unidentified?: number;
  code?: string;
  message?: string;
}

/** 同步任务的当前状态。任务结束前，结案结果为空。 */
interface SyncJob {
  state: "queued" | "running" | "succeeded" | "failed";
  result: {
    outcome: "success" | "partial" | "failed";
    summary: string;
    streams?: Record<string, SyncSection>;
  } | null;
}

// 这些元素都由首页 HTML 提供。这里只缓存引用，读取数据后再更新内容。
const statusText = document.querySelector<HTMLParagraphElement>("#status")!;
const retry = document.querySelector<HTMLButtonElement>("#retry")!;
const connectButton = document.querySelector<HTMLButtonElement>("#connect-coros")!;
const backfillButton = document.querySelector<HTMLButtonElement>("#backfill")!;
const syncButton = document.querySelector<HTMLButtonElement>("#sync-coros")!;
const syncLabel = document.querySelector<HTMLSpanElement>("#sync-label")!;
const syncState = document.querySelector<HTMLDivElement>("#sync-state")!;
const syncStateTitle = document.querySelector<HTMLParagraphElement>("#sync-state-title")!;
const syncStateDetail = document.querySelector<HTMLParagraphElement>("#sync-state-detail")!;
const recordsEmpty = document.querySelector<HTMLParagraphElement>("#records-empty")!;
const recordsError = document.querySelector<HTMLParagraphElement>("#records-error")!;
const records = document.querySelector<HTMLElement>("#records")!;
const recordsHeading = document.querySelector<HTMLHeadingElement>("#records-heading")!;
const activityList = document.querySelector<HTMLDivElement>("#activity-list")!;
const combinedSelection = new Set<string>();
let selecting: SelectionScope | null = null;
const selectionControls: SelectionControls[] = [];
const periodBlocks: PeriodBlock[] = [];
const kindFilter = document.querySelector<HTMLSelectElement>("#activity-kind")!;
const periodFilter = document.querySelector<HTMLSelectElement>("#activity-period")!;
const pagination = document.querySelector<HTMLElement>("#activity-pagination")!;
const pageLabel = document.querySelector<HTMLParagraphElement>("#activity-page")!;
const previous = document.querySelector<HTMLButtonElement>("#activity-previous")!;
const next = document.querySelector<HTMLButtonElement>("#activity-next")!;
const fitnessButton = document.querySelector<HTMLButtonElement>("#fitness-open")!;
const fitnessDialog = document.querySelector<HTMLDialogElement>("#fitness-dialog")!;
const fitnessStatus = document.querySelector<HTMLParagraphElement>("#fitness-status")!;
const fitnessContent = document.querySelector<HTMLDivElement>("#fitness-content")!;
const fitnessThreshold = document.querySelector<HTMLParagraphElement>("#fitness-threshold")!;
const fitnessZonesNote = document.querySelector<HTMLParagraphElement>("#fitness-zones-note")!;
const fitnessZones = document.querySelector<HTMLDListElement>("#fitness-zones")!;
const fitnessPredictionsEmpty = document.querySelector<HTMLParagraphElement>("#fitness-predictions-empty")!;
const fitnessPredictions = document.querySelector<HTMLTableElement>("#fitness-predictions")!;
const fitnessSource = document.querySelector<HTMLParagraphElement>("#fitness-source")!;

const pageSize = 7;  // 首页按有记录的日期分页，同一天的活动始终完整显示。
// 日期已经按运动员时区保存。按 UTC 格式化，避免浏览器换时区后日期偏移。
const dayFormat = new Intl.DateTimeFormat("zh-CN", { month: "long", day: "numeric", timeZone: "UTC" });
const weekdayFormat = new Intl.DateTimeFormat("zh-CN", { weekday: "short", timeZone: "UTC" });
const numberFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const savedTimeFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" });
const predictionEvents: Record<number, string> = { 21097.5: "半程马拉松", 42195: "全程马拉松" };

const jobKey = "racecoach-coros-job";
const pageUrl = new URL(window.location.href);
const callbackResult = pageUrl.searchParams.get("coros");
const callbackMessage = syncStateDetail.dataset.notice;
if (callbackResult) {
  // 授权提示只显示本次。成功换绑后清除上一个连接保存的任务编号。
  pageUrl.searchParams.delete("coros");
  window.history.replaceState(null, "", pageUrl);
  if (callbackResult === "connected") sessionStorage.removeItem(jobKey);
}

// 标签页只保存任务编号，刷新能继续查进度。提交编号仅用于重试同一次点击。
let jobId = sessionStorage.getItem(jobKey);
let requestKey: string | null = null;
let requestBody = "{}";
let connected = false;
let canReadCorosRecords = false;
let checking = false;
let syncing = false;
let reading = false;
let currentOffset = 0;
let nextOffset: number | null = null;
let displayedFilter: string | null = null;
let fitnessRequest = 0;
let listRequest = 0;

/** 更新连接或同步的状态文字和状态点样式。 */
function showState(state: string, title: string, detail: string): void {
  syncState.dataset.state = state;
  syncStateTitle.textContent = title;
  syncStateDetail.textContent = detail;
}

/** 按连接、读取和同步状态计算各控件是否可操作。 */
function updateButtons(): void {
  const busy = checking || reading || syncing;
  connectButton.disabled = syncing;
  syncButton.disabled = !connected || busy;
  backfillButton.disabled = syncButton.disabled || Boolean(jobId || requestKey);
  fitnessButton.disabled = !canReadCorosRecords || checking || syncing;
  syncButton.setAttribute("aria-busy", String(syncing));
  syncLabel.textContent = syncing ? "正在同步…" : jobId ? "查看同步进度" : requestKey ? "继续同步" : "同步高驰活动";
  kindFilter.disabled = busy;
  periodFilter.disabled = busy;
  previous.disabled = busy || currentOffset === 0;
  next.disabled = busy || nextOffset === null;
  retry.disabled = busy;
  updateSelection(busy);
  // 后台正在换列表时先停用补录，避免编辑到即将被替换的活动行。
  activityList.querySelectorAll<HTMLButtonElement>(".intake-trigger").forEach(button => { button.disabled = busy; });
  activityList.querySelectorAll<HTMLButtonElement>(".day-sync").forEach(button => {
    button.hidden = !connected;
    button.disabled = busy || !connected || Boolean(jobId || requestKey);
  });
}

/** 只有选择范围内的活动才显示复选框。不同日期和时段的入口彼此独立。 */
function updateSelection(busy = checking || reading || syncing): void {
  for (const { scope, toggle, confirm, hint } of selectionControls) {
    const active = selecting === scope;
    const available = !busy && canReadCorosRecords;
    toggle.setAttribute("aria-pressed", String(active));
    toggle.textContent = active ? "取消多选" : "多选归课";
    toggle.hidden = selecting !== null && !active;
    toggle.disabled = !available || (selecting !== null && !active);
    confirm.hidden = !active;
    hint.hidden = !active;
    confirm.disabled = !available || combinedSelection.size < 2;
    confirm.textContent = `核对活动（${combinedSelection.size} 条）`;
  }
  for (const { day, period, element } of periodBlocks) {
    const active = withinScope(selecting, day, period);
    element.dataset.selecting = String(active);
    element.querySelectorAll<HTMLInputElement>(".combine-picker input").forEach(control => {
      control.disabled = !active || busy || !canReadCorosRecords;
      control.checked = active && combinedSelection.has(control.value);
    });
  }
}

/** 保存或解除归课后，回到首页读取最新列表及其分页结果。 */
function reloadAfterCombine(): void {
  combinedSelection.clear();
  selecting = null;
  updateSelection();
  void loadActivities();
}

/** 在某个时段的标题旁放置归课入口。 */
function selectionActions(scope: SelectionScope): HTMLElement {
  const actions = document.createElement("div");
  actions.className = "period-actions";
  const toggle = document.createElement("button");
  toggle.type = "button";
  toggle.className = "control-button period-toggle";
  toggle.textContent = "多选归课";
  toggle.setAttribute("aria-pressed", "false");
  toggle.addEventListener("click", () => {
    combinedSelection.clear();
    selecting = selecting === scope ? null : scope;
    updateSelection();
  });
  const confirm = document.createElement("button");
  confirm.type = "button";
  confirm.className = "sync-button period-confirm";
  confirm.hidden = true;
  confirm.addEventListener("click", () => {
    if (selecting === scope && combinedSelection.size >= 2) void openCombined([...combinedSelection], reloadAfterCombine);
  });
  const hint = document.createElement("p");
  hint.className = "period-selection-hint";
  hint.textContent = "勾选同一堂训练的至少两条活动。";
  hint.hidden = true;
  selectionControls.push({scope, toggle, confirm, hint});
  actions.append(toggle, confirm, hint);
  return actions;
}

/** 把毫秒格式化为分和秒。满一小时时也显示小时。 */
function durationText(duration: number): string {
  const seconds = Math.round(duration / 1000);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  const remainder = seconds % 60;
  // 时长的秒数和小时后的分钟固定为两位，便于对照。
  const pad = (part: number) => String(part).padStart(2, "0");
  return hours ? `${hours}:${pad(minutes)}:${pad(remainder)}` : `${minutes}:${pad(remainder)}`;
}

/** 显示高驰体能快照。缺值单独说明，预测配速标出由完赛时间换算的行。 */
function renderFitness(snapshot: FitnessSnapshot): void {
  const data = snapshot.data;
  const threshold = data.threshold_pace_ms_per_km;
  fitnessThreshold.textContent = threshold ? `${durationText(threshold)} / 公里` : "暂未取得";

  const zones = data.pace_zones ?? [];
  const recovery = data.recovery_pace_fastest_ms_per_km;
  fitnessZones.replaceChildren();
  fitnessZones.hidden = zones.length === 0;
  fitnessZonesNote.textContent = zones.length ? "" : recovery
    ? `积极恢复区最快配速 ${durationText(recovery)} / 公里，暂未取得完整区间。`
    : "暂未取得配速区间。";
  for (const zone of zones) {
    const row = document.createElement("div");
    const name = document.createElement("dt");
    const range = document.createElement("dd");
    name.textContent = zone.name;
    range.textContent = `${durationText(zone.fastest_ms_per_km)}–${durationText(zone.slowest_ms_per_km)} / 公里`;
    row.append(name, range);
    fitnessZones.append(row);
  }

  const predictions = [...data.predictions].sort((a, b) => a.distance_m - b.distance_m);
  const rows = fitnessPredictions.tBodies[0];
  rows.replaceChildren();
  fitnessPredictions.hidden = predictions.length === 0;
  fitnessPredictionsEmpty.hidden = predictions.length > 0;
  for (const prediction of predictions) {
    const row = rows.insertRow();
    row.insertCell().textContent = predictionEvents[prediction.distance_m]
      ?? `${numberFormat.format(prediction.distance_m / 1000)} 公里`;
    row.insertCell().textContent = durationText(prediction.time_ms);
    const pace = row.insertCell();
    pace.textContent = `${durationText(prediction.pace_ms_per_km)} / 公里`;
    if (prediction.pace_source === "derived_from_time_and_distance") {
      const source = document.createElement("small");
      source.textContent = "按完赛时间换算";
      pace.append(source);
    }
  }
  // 同样的评估不会重复入库，因此使用这份快照的保存时间。
  fitnessSource.textContent = `来源 高驰 · 保存于 ${savedTimeFormat.format(new Date(snapshot.fetched_at))}`;
}

/** 打开体能弹窗并读取最近保存的结果。关闭或再次打开后舍弃旧请求的响应。 */
async function openFitness(): Promise<void> {
  const request = ++fitnessRequest;
  fitnessContent.hidden = true;
  fitnessStatus.textContent = "正在读取体能评估。";
  fitnessDialog.showModal();
  try {
    const data = await api<{ fitness?: FitnessSnapshot }>("/api/v1/coros/fitness");
    if (request !== fitnessRequest || !fitnessDialog.open) return;
    if (!data.fitness) {
      fitnessStatus.textContent = "本机还没有体能评估。关闭后可点击「同步高驰活动」获取。";
      return;
    }
    renderFitness(data.fitness);
    fitnessStatus.textContent = "";
    fitnessContent.hidden = false;
  } catch (error) {
    if (request !== fitnessRequest || !fitnessDialog.open) return;
    fitnessStatus.textContent = error instanceof ApiError && error.code === "coros_not_connected"
      ? error.message : "暂时无法读取体能评估，请关闭后重试。";
  }
}

/** 构建折叠摘要与明细。选择事件再次核对活动位于当前页面范围。 */
function activityRow(activity: Activity): HTMLElement {
  const distance = activity.distance_m === null ? null : activity.distance_m < 1000
    ? `${activity.distance_m} 米` : `${numberFormat.format(activity.distance_m / 1000)} 公里`;
  const duration = activity.duration_ms === null ? null : durationText(activity.duration_ms);
  if (activity.source === "manual") {
    const row = document.createElement("article");
    row.className = "activity manual-activity";
    const details = document.createElement("div");
    const name = document.createElement("p");
    name.className = "activity-name";
    name.textContent = sportNames[activity.kind] ?? "手动训练";
    const summary = document.createElement("p");
    summary.className = "activity-measurements";
    summary.textContent = [distance, duration].filter(value => value !== null).join(" · ");
    details.append(name, summary);
    row.append(details, manualTrainingActions(activity));
    return row;
  }
  const period = activity.display_period ?? "unknown";
  const row = document.createElement("details");
  row.className = "activity";
  const summary = document.createElement("summary");
  const name = document.createElement("span");
  name.className = "activity-name";
  const sport = activity.kind as keyof typeof sportNames;
  name.textContent = activity.source === "combined" ? `组合训练 · ${activity.member_count} 条记录`
    : activity.sport_name || (Object.hasOwn(sportNames, sport) ? sportNames[sport] : "高驰活动");
  const measurements = document.createElement("span");
  measurements.className = "activity-measurements";
  const start = activity.starts_at ? activityClock(activity.starts_at, activity.timezone) : null;
  measurements.textContent = [start, distance, duration].filter(value => value !== null).join(" · ");
  const identity = document.createElement("span");
  identity.className = "activity-summary-name";
  if (activity.source === "coros") {
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.value = activity.activity_id;
    checkbox.disabled = true;
    checkbox.setAttribute("aria-label", `选择 ${activity.local_date} ${start ?? ""} ${name.textContent} ${distance ?? ""}`);
    checkbox.addEventListener("click", event => event.stopPropagation());
    checkbox.addEventListener("change", () => {
      if (!withinScope(selecting, activity.local_date, period)) { checkbox.checked = false; return; }
      if (!checkbox.checked) combinedSelection.delete(activity.activity_id);
      else if (combinedSelection.size < 50) combinedSelection.add(activity.activity_id);
      else { checkbox.checked = false; selectionControls.find(item => item.scope === selecting)?.confirm.focus(); }
      updateSelection();
    });
    const picker = document.createElement("span");
    picker.className = "combine-picker";
    picker.append(checkbox);
    identity.append(picker);
  }
  identity.append(name);
  summary.append(identity, measurements);
  // 多选时点击整行也可勾选，正常浏览时仍用整行展开活动详情。
  if (activity.source === "coros") summary.addEventListener("click", event => {
    if (!withinScope(selecting, activity.local_date, period)) return;
    event.preventDefault();
    summary.querySelector<HTMLInputElement>(".combine-picker input")?.click();
  });

  if (activity.source === "combined") {
    const panel = document.createElement("div");
    panel.className = "activity-actions combined-record";
    const contents = document.createElement("div");
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "control-button";
    edit.textContent = activity.needs_review ? "查看来源更新或编辑" : "编辑或解除归课";
    edit.addEventListener("click", () => void openCombined(activity.activity_id, reloadAfterCombine));
    row.addEventListener("toggle", () => { if (row.open) void showCombinedSummary(activity.activity_id, contents); });
    panel.append(contents, edit);
    row.append(summary, panel);
    return row;
  }

  const details = document.createElement("dl");
  const values: [string, string | number | null][] = [
    ["距离", distance],
    ["用时", duration],
    ["高驰负荷", activity.training_load],
    ["开始", activityClock(activity.starts_at, activity.timezone)],
    ["结束", activityClock(activity.ends_at, activity.timezone)],
  ];
  for (const [label, reading, unit] of [
    ["平均心率", activity.average_heart_rate_bpm, "次/分"], ["最高心率", activity.max_heart_rate_bpm, "次/分"],
    ["平均步频", activity.average_cadence, ""], ["爬升", activity.elevation_gain_m, "米"],
    ["平均功率", activity.average_power_w, "瓦"],
  ] as const) {
    if (typeof reading === "number") values.push([label, `${reading}${unit ? ` ${unit}` : ""}`]);
  }
  if (typeof activity.average_pace_ms_per_km === "number") {
    values.push(["平均配速", `${durationText(activity.average_pace_ms_per_km)} / 公里`]);
  }
  for (const [label, value] of values) {
    const metric = document.createElement("div");
    const title = document.createElement("dt");
    title.textContent = label;
    const reading = document.createElement("dd");
    // 0 是接口给出的实际值，只有 null 表示高驰未提供。
    reading.textContent = value === null ? "未提供" : String(value);
    metric.append(title, reading);
    details.append(metric);
  }
  const actions = intakeAction(activity, name.textContent);
  actions.prepend(activityLapsButton(activity.activity_id, [activity.local_date, start, name.textContent].filter(Boolean).join(" · ")));
  row.append(summary, details, actions);
  return row;
}

/** 把本页训练归到各自日期。同一天的手动记录集中显示在各高驰时段后。 */
function renderActivities(activities: Activity[]): void {
  activityList.replaceChildren();
  selecting = null;
  combinedSelection.clear();
  selectionControls.length = periodBlocks.length = 0;
  const dates = new Map<string, Map<DaySection, Activity[]>>();
  for (const activity of activities) {
    const periods = dates.get(activity.local_date) ?? new Map<DaySection, Activity[]>();
    const period = activity.source === "manual" ? "manual" : activity.display_period ?? "unknown";
    if (activity.source === "manual") forgetSavedManualDraft(activity.activity_id);
    const rows = periods.get(period) ?? [];
    rows.push(activity);
    periods.set(period, rows);
    dates.set(activity.local_date, periods);
  }
  for (const [day, periods] of dates) activityList.append(activityDay(day, periods));
  updateSelection();
}

/** 绘制整天日期标题和有数据的时段。每个时段各自管理归课入口。 */
function activityDay(day: string, periods: Map<DaySection, Activity[]>): HTMLElement {
  const group = document.createElement("section");
  group.className = "activity-day";
  const date = new Date(`${day}T00:00:00Z`);
  const column = document.createElement("div");
  column.className = "activity-date";
  const heading = document.createElement("h2");
  const time = document.createElement("time");
  time.dateTime = day;
  time.textContent = dayFormat.format(date);
  const weekday = document.createElement("span");
  weekday.textContent = `${date.getUTCFullYear()} · ${weekdayFormat.format(date)}`;
  heading.append(time, weekday);
  const daySync = document.createElement("button");
  daySync.type = "button";
  daySync.className = "retry-button day-sync";
  daySync.textContent = "补查当天";
  daySync.setAttribute("aria-label", `补查 ${day} 的高驰活动`);
  daySync.addEventListener("click", () => void syncActivities(day));
  column.append(heading, daySync);

  const contents = document.createElement("div");
  contents.className = "activity-periods";
  for (const period of [...activityPeriods, "manual"] as const) {
    const rows = periods.get(period);
    if (rows?.length) contents.append(activityPeriodBlock(day, period, rows));
  }
  group.append(column, contents);
  return group;
}

/** 绘制当天有数据的小栏。归课入口只属于能多选的高驰时段。 */
function activityPeriodBlock(day: string, period: DaySection, rows: Activity[]): HTMLElement {
  const section = document.createElement("section");
  section.className = "activity-period";
  const header = document.createElement("header");
  const title = document.createElement("h3");
  title.textContent = period === "manual" ? "手动记录" : periodLabels[period];
  header.append(title);
  if (period !== "manual" && rows.filter(row => row.source === "coros").length >= 2) {
    header.append(selectionActions({day, period}));
  }
  section.append(header);
  for (const row of rows) section.append(activityRow(row));
  if (period !== "manual") periodBlocks.push({day, period, element: section});
  return section;
}

/** 按有活动的日期分页，切换页码后把焦点移回列表标题。 */
async function loadActivities(offset = 0, pageChange = false): Promise<void> {
  const request = ++listRequest;
  const params = new URLSearchParams({ limit: String(pageSize) });
  if (kindFilter.value) params.set("kind", kindFilter.value);
  if (periodFilter.value) params.set("days", periodFilter.value);
  // 筛选标识不含页码。切换筛选时先收起旧结果，翻页时保留同一筛选的原列表直至新页到达。
  const filter = params.toString();
  params.set("offset", String(offset));
  if (displayedFilter !== filter) {
    activityList.hidden = true;
    pagination.hidden = true;
    recordsEmpty.hidden = false;
    recordsEmpty.textContent = "正在读取训练记录。";
  }
  reading = true;
  records.setAttribute("aria-busy", "true");
  recordsError.hidden = true;
  updateButtons();
  try {
    const page = await api<ActivityPage>(`/api/v1/training/activities?${params}`);
    if (request !== listRequest) return;
    // 删除最后一页的最后一条训练后，从首页读回仍存在的日期。
    if (offset > 0 && page.activities.length === 0) return await loadActivities(0, pageChange);
    setManualTimezone(page.timezone);
    renderActivities(page.activities);
    currentOffset = offset;
    nextOffset = page.next_offset;
    displayedFilter = filter;
    pageLabel.textContent = `第 ${Math.floor(offset / pageSize) + 1} 页`;
    pagination.hidden = offset === 0 && nextOffset === null;
    activityList.hidden = page.activities.length === 0;
    recordsEmpty.hidden = !activityList.hidden;
    recordsEmpty.textContent = kindFilter.value || periodFilter.value
      ? "没有符合筛选条件的训练。" : "还没有训练记录。可以新增训练或同步高驰活动。";
    if (pageChange) recordsHeading.focus();
  } catch {
    if (request !== listRequest) return;
    if (displayedFilter !== filter) recordsEmpty.hidden = true;
    recordsError.textContent = "无法读取训练记录，请重试。";
    recordsError.hidden = false;
    retry.hidden = false;
  } finally {
    if (request === listRequest) {
      reading = false;
      records.setAttribute("aria-busy", "false");
      updateButtons();
    }
  }
}

/** 结案或任务找不到时，清除当前标签页记下的任务编号和提交编号。 */
function forgetJob(): void {
  jobId = null;
  requestKey = null;
  requestBody = "{}";
  sessionStorage.removeItem(jobKey);
}

/** 汇总各项同步结果，并在授权过期时切换为重新连接。 */
function showResult(result: SyncJob["result"]): void {
  const activity = result?.streams?.activities;
  const sections = Object.values(result?.streams ?? {});
  const authExpired = sections.some(section => section.code === "coros_reconnect_required");
  if (authExpired) {
    connected = false;
    connectButton.textContent = "重新连接高驰";
  }
  const messages: string[] = [];
  if (activity?.status === "empty") {
    messages.push("高驰在本次查询范围内没有返回训练活动。");
  } else if (activity) {
    messages.push(`活动新增 ${activity.new ?? 0} 条，更新 ${activity.updated ?? 0} 条，未变更 ${activity.unchanged ?? 0} 条。`);
    if (activity.detail_missing) messages.push(`${activity.detail_missing} 条活动的明细暂未取到。`);
    if (activity.unidentified) messages.push(`${activity.unidentified} 条活动缺少高驰编号，暂未列入训练记录。`);
  }
  messages.push(...new Set(sections.flatMap(section => section.message ? [section.message] : [])));
  const title = result?.summary || "高驰同步未完成，请重试。";
  showState(result?.outcome === "success" ? "done" : "idle", title, messages.join(" "));
}

/** 点击同步、补查近十二周或指定某天。重试继续使用上一次提交的日期范围，完成后刷新列表。 */
async function syncActivities(day?: string, backfill = false): Promise<void> {
  if (!connected || syncing || reading) return;
  syncing = true;
  updateButtons();
  showState("running", "正在同步高驰", "正在从高驰读取数据，请稍候。");
  try {
    // 标签页已知道任务编号时，直接查那次任务，不再申请新任务。
    if (!jobId) {
      // 后端可能已经接收提交，浏览器却没有收到任务编号。重试时沿用原提交编号。
      if (!requestKey) {
        requestKey = crypto.randomUUID();
        requestBody = backfill ? JSON.stringify({ backfill }) : day ? JSON.stringify({ start_date: day, end_date: day }) : "{}";
      }
      const started = await api<{ job_id: string }>("/api/v1/coros/sync", {
        method: "POST",
        headers: { "Content-Type": "application/json", "Idempotency-Key": requestKey },
        body: requestBody,
      });
      jobId = started.job_id;  //是后端返回的任务编号，用来查后台工作及结果
      sessionStorage.setItem(jobKey, jobId);
    }
    // 刷新页面后可查原任务。同步本身只由用户点击发起。拿着 job_id，每隔约 1.5 秒请求一次 /api/v1/jobs/{job_id}
    while (true) {
      const job = await api<SyncJob>(`/api/v1/jobs/${encodeURIComponent(jobId)}`);
      if (job.state === "failed" || job.state === "succeeded") {
        forgetJob(); //任务结束后，页面清除本次等待所用的编号
        showResult(job.result); //显示新增、更新和错误原因
        await loadActivities(); //重新加载活动列表
        break;
      }
      await new Promise(resolve => window.setTimeout(resolve, 1500));
    }
  } catch (error) {
    // 一次查进度失败不一定代表后台已停。只在明确找不到任务时清掉已有任务编号。
    if (error instanceof ApiError) {
      if (!jobId || error.code === "job_not_found") forgetJob();
      if (error.code === "coros_not_connected" || error.code === "coros_connection_changed") {
        connected = false;
        retry.hidden = false;
      }
      showState("idle", "暂时无法同步高驰", error.message);
    } else {
      showState("idle", "本地服务暂时没有响应", jobId ? "点击「查看同步进度」可继续查询。" : "请重试同步。");
    }
  } finally {
    syncing = false;
    updateButtons();
  }
}

/** 附带检查高驰授权。训练列表独立读取，即使没有高驰账号也能看手动训练。 */
async function checkPage(): Promise<void> {
  checking = true;
  updateButtons();
  retry.hidden = true;
  statusText.hidden = true;
  const activityLoad = loadActivities(currentOffset);
  try {
    // 先问本机服务能否读数据库，再问本机有没有保存高驰绑定和令牌。
    await api("/api/v1/health");
    const connection = await api<ConnectionStatus>("/api/v1/coros/connection");
    connected = connection.status === "connected";
    const reconnect = connection.status === "reconnect";
    // 需要重连只影响远程查询，之前保存在本机的活动仍可读取。
    canReadCorosRecords = connected || reconnect;
    connectButton.textContent = connected || reconnect ? "重新连接高驰" : "连接高驰";
    if (connected) {
      showState("connected", "高驰账号已连接", callbackMessage || "");
    } else {
      showState("idle", reconnect ? "请重新连接高驰" : "高驰账号未连接",
        callbackMessage || "选择账号地区，前往高驰官方页面授权。");
    }
  } catch {
    statusText.textContent = "无法读取本地服务、数据库或高驰连接，请重试。";
    statusText.hidden = false;
    showState("idle", "无法读取高驰连接", callbackMessage || "");
    connected = false;
    canReadCorosRecords = false;
    retry.hidden = false;
  } finally {
    await activityLoad;
    checking = false;
    updateButtons();
  }
}

// 手动提交同步。筛选从第一页开始，上一页和下一页沿用当前筛选。
backfillButton.onclick = () => void syncActivities(undefined, true);
syncButton.addEventListener("click", () => void syncActivities());
fitnessButton.addEventListener("click", () => void openFitness());
for (const id of ["profile-fitness", "guide-fitness"]) {
  document.getElementById(id)!.addEventListener("click", () => void openFitness());
}

/** 按地址切换页面。训练、问答、比赛目标和档案共用导航，不重复初始化问答。 */
function showPage(moveFocus = false): void {
  const pages = ["records", "coach", "goals", "profile"];
  const active = pages.find(name => location.hash === "#" + name) ?? "records";
  for (const name of pages) {
    const page = document.getElementById(name + "-page")!;
    const link = document.getElementById(name + "-nav")!;
    page.hidden = name !== active;
    if (page.hidden) link.removeAttribute("aria-current");
    else {
      link.setAttribute("aria-current", "page");
      document.title = link.textContent + " · RaceCoach";
      if (moveFocus) page.querySelector("h1")?.focus({ preventScroll: true });
    }
  }
  document.getElementById("records-actions")!.hidden = active !== "records";
  if (active === "coach") showChat();
  if (active === "profile") void showProfile();
  if (active === "goals") void showGoals();
  if (moveFocus) window.scrollTo(0, 0);
}

window.addEventListener("hashchange", () => showPage(true));
showPage();
kindFilter.addEventListener("change", () => void loadActivities());
periodFilter.addEventListener("change", () => void loadActivities());
document.addEventListener(manualTrainingChanged, event => {
  void loadActivities((event as CustomEvent<boolean>).detail ? 0 : currentOffset);
});
previous.addEventListener("click", () => void loadActivities(currentOffset - pageSize, true));
next.addEventListener("click", () => {
  if (nextOffset !== null) void loadActivities(nextOffset, true);
});
retry.addEventListener("click", () => void checkPage());
void checkPage();
