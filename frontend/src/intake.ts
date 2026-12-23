/** 新增训练与补充训练详情共用的表单、预览和确认交互。 */

import {
  exercises, kindNames, measures, sprintIntensities, sprintPurposes, strengthGoals, workRuns,
} from "./intake_data.js";
import type { ActivityLaps, Entry, IntakeDraft, IntakeKind, IntakeLap, Measure } from "./intake_data.js";
import {
  addTrainingButton, defaultManualBasics, manualDescription, readManualBasics,
  setupManualTrainings, showManualFields,
} from "./manual_intake.js";
import type { ManualBasics, ManualTraining } from "./manual_intake.js";
import { api, corosActivityPath, requestMessage, sendTraining } from "./api.js";

/** 高驰列表返回的本机活动编号与显示信息。展开补充时再加载分圈。 */
export interface IntakeActivity {
  activity_id: string;
  has_supplement: boolean;
  local_date: string;
  kind: string;
}

/** 一堂高驰活动可补的内容。source_version 和 version 分别对应高驰来源与补充版本。 */
interface SupplementDetails extends ActivityLaps {
  source_version: number;
  version: number | null;
  draft: IntakeDraft | null;
  needs_review: boolean;
  local_date: string;
  kind: string;
  training_id: string | null;
}

/** 上一次保存使用的内容和编号。同样的内容重试时继续使用这个编号。 */
interface Submission {
  body: string;
  key: string;
}

/** 当前表单的草稿和入口。手动记录独立存在，活动详情关联列表中的活动。 */
type Editing = { draft: IntakeDraft; version: number | null; submission?: Submission } & (
  { mode: "manual"; id: string; basics: ManualBasics }
  | { mode: "supplement"; id: string; details: SupplementDetails; trigger: HTMLButtonElement; kind: IntakeKind }
);

/** 下拉选项的保存值、显示文字和可选分区。 */
type ChoiceOption = [key: string, text: string, group?: string];

const dialog = document.querySelector<HTMLDialogElement>("#intake-dialog")!;
const form = document.querySelector<HTMLFormElement>("#intake-form")!;
const heading = document.querySelector<HTMLHeadingElement>("#intake-heading")!;
const activityLabel = document.querySelector<HTMLParagraphElement>("#intake-activity")!;
const purpose = document.querySelector<HTMLParagraphElement>("#intake-purpose")!;
const storageNote = document.querySelector<HTMLParagraphElement>("#intake-storage-note")!;
const editor = document.querySelector<HTMLDivElement>("#intake-editor")!;
const tabGroup = document.querySelector<HTMLElement>("#intake-types")!;
const entries = document.querySelector<HTMLElement>("#intake-entries")!;
const extra = document.querySelector<HTMLDetailsElement>("#intake-extra")!;
const extraEntries = document.querySelector<HTMLDivElement>("#intake-extra-entries")!;
const effort = document.querySelector<HTMLDetailsElement>("#intake-effort")!;
const rpe = document.querySelector<HTMLSelectElement>("#intake-rpe")!;
const minutes = document.querySelector<HTMLInputElement>("#intake-minutes")!;
const seconds = document.querySelector<HTMLInputElement>("#intake-seconds")!;
const preview = document.querySelector<HTMLElement>("#intake-preview")!;
const previewHeading = document.querySelector<HTMLHeadingElement>("#intake-preview-heading")!;
const summary = document.querySelector<HTMLUListElement>("#intake-summary")!;
const message = document.querySelector<HTMLParagraphElement>("#intake-message")!;
const submit = document.querySelector<HTMLButtonElement>("#intake-submit")!;
const back = document.querySelector<HTMLButtonElement>("#intake-back")!;
const close = document.querySelector<HTMLButtonElement>("#intake-close")!;
const tabs = Array.from(form.querySelectorAll<HTMLButtonElement>("[data-kind]"));

let openRequest = 0;
let saving = false;
let editing: Editing | null = null;

/** 开始一堂新记录时创建空草稿，未知评分和时长留空。 */
function emptyDraft(): IntakeDraft {
  return {
    entries: [], rest: [],
    strengthGoal: "", rpe: "", minutes: "", seconds: "",
  };
}

/** 从训练类型决定主表单。骑行、游泳和其他运动没有专项动作表单。 */
function detailKind(kind: string): IntakeKind | null {
  if (kind === "run") return "sprint";
  return Object.hasOwn(kindNames, kind) ? kind as IntakeKind : null;
}

/** 只有已同步活动可能带来源分圈，手动记录直接使用填写的组次。 */
function sourceLaps(state: Editing): IntakeLap[] {
  if (state.mode !== "supplement") return [];
  return state.draft.lapGroup ? state.details.lap_groups.find(group => group[0]?.segment_id === state.draft.lapGroup) ?? []
    : state.details.segments;
}

/** 建一个带可见名称和事件的普通按钮。 */
function button(text: string, style: string, onClick: () => void): HTMLButtonElement {
  const item = document.createElement("button");
  item.type = "button";
  item.className = style;
  item.textContent = text;
  item.addEventListener("click", onClick);
  return item;
}

/** 将说明文字和控件放在同一标签内，点击文字也可操作。 */
function field(text: string, control: HTMLInputElement | HTMLSelectElement): HTMLLabelElement {
  const label = document.createElement("label");
  label.append(text, control);
  return label;
}

/** 建一个下拉框，连续属于同一分区的选项归在同一组。 */
function choice(
  label: string, options: ChoiceOption[], value: string | undefined, update: (value: string) => void,
): HTMLLabelElement {
  const control = document.createElement("select");
  let group: HTMLOptGroupElement | undefined;
  for (const [key, text, groupName] of options) {
    if (groupName && group?.label !== groupName) {
      group = document.createElement("optgroup");
      group.label = groupName;
      control.append(group);
    }
    (groupName && group ? group : control).append(new Option(text, key));
  }
  control.value = value ?? "";
  control.addEventListener("change", () => update(control.value));
  return field(label, control);
}

/** 生成值和显示文字相同的选项，首项用于跳过或暂不确定。 */
function options(first: string, labels: string[]): [string, string][] {
  return [["", first], ...labels.map((label): [string, string] => [label, label])];
}

/** 建一个可留空的数字控件，输入时只更新本地草稿。 */
function number(
  label: string, entry: Entry, key: string, options: { decimal?: boolean; zero?: boolean; required?: boolean } = {},
): HTMLLabelElement {
  const control = document.createElement("input");
  control.type = "number";
  control.step = options.decimal ? "0.01" : "1";
  control.min = options.zero ? "0" : control.step;
  control.inputMode = options.decimal ? "decimal" : "numeric";
  control.required = options.required ?? false;
  control.placeholder = control.required ? "必填" : "未知可留空";
  control.value = entry.values[key] ?? "";
  control.addEventListener("input", () => {
    // 浏览器可暂时接收不完整的小数。预览时将其作为待纠正的输入提示。
    entry.values[key] = control.validity.badInput ? "?" : control.value;
  });
  return field(label, control);
}

/** 从草稿中读取一个数值。空值继续留空，错误时说清要调整哪一项。 */
function readNumber(value: string | undefined, label: string, decimal = false, zero = false): number | null {
  if (!value) return null;
  const result = Number(value);
  if (!Number.isFinite(result) || (zero ? result < 0 : result <= 0) || (!decimal && !Number.isInteger(result))) {
    throw new Error(`请检查「${label}」的数值。`);
  }
  return result;
}

/** 给数值补单位。保留未知，也保留已明确为零的休息时间。 */
function quantity(value: number | null, unit: string): string {
  return value === null ? "未知" : `${value} ${unit}`;
}

/** 生成一张短跑组的编辑卡片，有来源分圈时可选择起止圈。 */
function sprintFields(entry: Entry, state: Editing, redraw: () => void): HTMLElement {
  const grid = document.createElement("div");
  grid.className = "intake-fields";
  const values = entry.values;
  const laps = sourceLaps(state);
  if (laps.length) {
    grid.append(choice("记录方式", [["", "手动记录"], ["laps", "选择分圈"]], values.mode, value => {
      values.mode = value;
      redraw();
    }));
  }
  if (values.mode === "laps") {
    const options: [string, string][] = [["", "请选择"], ...laps.map((lap, index): [string, string] => [
      String(index + 1), `第 ${index + 1} 圈 · ${quantity(lap.distance_m, "米")}`,
    ])];
    grid.append(
      choice("起始圈", options, values.first, value => { values.first = value; }),
      choice("结束圈", options, values.last, value => { values.last = value; }),
    );
  } else {
    grid.append(
      number("趟数", entry, "reps", { required: true }),
      number("每趟距离（米）", entry, "distance", { required: true }),
      number("每趟用时（秒，相同时）", entry, "time", { decimal: true }),
      number("每趟之间休息（秒，相同时）", entry, "recovery", { decimal: true, zero: true }),
    );
    if (state.mode === "supplement") {
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = state.draft.multiSprintConfirmed === true;
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) state.draft.multiSprintConfirmed = true;
        else delete state.draft.multiSprintConfirmed;
      });
      const holder = document.createElement("label");
      holder.append(checkbox, " 这条高驰活动本身包含多趟");
      grid.append(holder);
    }
  }
  grid.append(
    choice("训练目的", options("不确定", sprintPurposes.slice(0, -1)),
      values.purpose, value => { values.purpose = value; }),
    choice("强度自评", options("跳过", sprintIntensities),
      values.intensity, value => { values.intensity = value; }),
  );
  return grid;
}

/** 根据所选动作，只显示适用的次数、距离、时长或重量。 */
function exerciseFields(entry: Entry, redraw: () => void): HTMLElement {
  const section = document.createElement("div");
  section.className = "intake-entries";
  const grid = document.createElement("div");
  grid.className = "intake-fields";
  const values = entry.values;
  const catalog = entry.kind === "sprint" ? [] : exercises[entry.kind];
  const exercise = catalog.find(item => item[0] === values.exercise);
  section.append(choice("动作", [["", "请选择动作"],
    ...catalog.map(([key, name, , , group]): ChoiceOption => [key, name, group]),
    ["other", "其他"]], values.exercise, value => {
    // 换动作后仍可复用组数，动作的量和重量重新选择。
    entry.values = { exercise: value, sets: values.sets ?? "" };
    redraw();
  }));
  grid.append(number("组数", entry, "sets"));
  if (values.exercise === "other") {
    grid.append(choice("每组记什么", [["", "请选择"], ["reps", "次数"], ["distance", "距离"], ["duration", "时长"]],
      values.measure, value => {
        values.measure = value;
        values.amount = "";
        redraw();
      }));
  }
  const measure = exercise?.[2] ?? (values.measure as Measure | undefined);
  if (measure && measures[measure]) {
    const [label, unit] = measures[measure];
    grid.append(number(`${label}（${unit}）`, entry, "amount", { decimal: measure === "duration" }));
  }
  if (exercise?.[3] || (entry.kind === "strength" && values.exercise === "other")) {
    grid.append(choice("负重记录", [["", "跳过"], ["kg", "外加重量"], ["percent", "最大重量百分比"]],
      values.weightUnit, value => {
        values.weightUnit = value;
        values.weight = "";
        redraw();
      }));
    if (values.weightUnit) {
      const label = values.weightUnit === "kg" ? "重量（公斤）" : "最大重量百分比（%）";
      grid.append(number(label, entry, "weight", { decimal: true, zero: values.weightUnit === "kg" }));
    }
  }
  section.append(grid);
  return section;
}

/** 列出分圈的原始距离和时间，用户只勾选其中的休息圈。 */
function restPicker(state: Editing, laps: IntakeLap[]): HTMLElement {
  const details = document.createElement("details");
  details.className = "intake-laps";
  const heading = document.createElement("summary");
  heading.textContent = "确认休息圈";
  const grid = document.createElement("div");
  for (const [index, lap] of laps.entries()) {
    const control = document.createElement("input");
    control.type = "checkbox";
    control.checked = lap.phase === "recovery" || state.draft.rest.includes(lap.segment_id);
    // 来源已明确的热身、恢复、放松直接作为边界，无需用户重新标记。
    control.disabled = lap.phase === "recovery" || lap.phase === "warmup" || lap.phase === "cooldown";
    control.addEventListener("change", () => {
      state.draft.rest = state.draft.rest.filter(id => id !== lap.segment_id);
      if (control.checked) state.draft.rest.push(lap.segment_id);
    });
    const label = document.createElement("label");
    const duration = lap.duration_ms === null ? null : lap.duration_ms / 1000;
    const phase = lap.phase === "recovery" ? " · 恢复" : lap.phase === "warmup" ? " · 热身"
      : lap.phase === "cooldown" ? " · 放松" : "";
    const hr = lap.average_heart_rate_bpm ? ` · 心率 ${lap.average_heart_rate_bpm}${lap.max_heart_rate_bpm ? ` / ${lap.max_heart_rate_bpm}` : ""}` : "";
    label.append(control, ` 第 ${index + 1} 圈 · ${quantity(lap.distance_m, "米")} · ${quantity(duration, "秒")}${phase}${hr}`);
    grid.append(label);
  }
  details.append(heading, grid);
  return details;
}

/** 绘制一类动作或短跑。修改控件时只重画所属组，保留同堂其他内容。 */
function renderCategory(container: HTMLElement, state: Editing, kind: IntakeKind): void {
  const { draft } = state;
  /** 刷新这一类控件，其他区域和折叠状态保持原样。 */
  function redraw(): void {
    message.textContent = "";
    renderCategory(container, state, kind);
  }
  container.replaceChildren();
  if (state.mode === "manual") {
    const title = document.createElement("h3");
    title.textContent = kind === "sprint" ? "短跑组" : `${kindNames[kind]}动作`;
    container.append(title);
  }
  if (kind === "sprint") {
    const note = document.createElement("p");
    note.className = "intake-note";
    const laps = sourceLaps(state);
    if (state.mode === "supplement" && state.details.lap_groups.length > 1) {
      container.append(choice("分圈方案", [["", "采用可确定的方案"], ...state.details.lap_groups.map((group, i): ChoiceOption => [
        group[0].segment_id, `方案 ${i + 1} · ${group.length} 圈 · ${group.slice(0, 6).map(lap => lap.distance_m ?? "未知").join(" / ")} 米${group.length > 6 ? "…" : ""}`,
      ])], draft.lapGroup, value => {
        if ((draft.rest.length || draft.entries.some(entry => entry.values.mode === "laps"))
            && !window.confirm("切换方案后需重新选择休息圈和已标记的起止圈。继续吗？")) { redraw(); return; }
        if (value) draft.lapGroup = value;
        else delete draft.lapGroup;
        draft.rest = [];
        for (const entry of draft.entries) {
          if (entry.values.mode === "laps") { entry.values.first = ""; entry.values.last = ""; }
        }
        redraw();
      }));
    }
    if (laps.length) {
      note.textContent = "先确认休息圈，再选择这组的起止圈。休息圈会把前后跑动分开。";
    } else if (state.mode === "supplement") {
      note.textContent = "本页暂未加载分圈。趟数和距离仅用于标明你补充的是哪一组。";
    }
    if (note.textContent) container.append(note);
    if (laps.length) container.append(restPicker(state, laps));
  }
  if (kind === "strength") {
    container.append(choice("主要目标（可选）", options("跳过", strengthGoals),
      draft.strengthGoal, value => { draft.strengthGoal = value; }));
  }
  let count = 0;
  for (const entry of draft.entries.filter(item => item.kind === kind)) {
    const card = document.createElement("section");
    card.className = "intake-card";
    const header = document.createElement("header");
    const heading = document.createElement("h3");
    heading.textContent = `${kind === "sprint" ? "短跑组" : "动作"} ${++count}`;
    const remove = button("移除", "retry-button", () => {
      draft.entries = draft.entries.filter(item => item !== entry);
      redraw();
      container.querySelector<HTMLButtonElement>(".intake-add")?.focus();
    });
    remove.setAttribute("aria-label", `移除${heading.textContent}`);
    header.append(heading, remove);
    card.append(header, kind === "sprint" ? sprintFields(entry, state, redraw) : exerciseFields(entry, redraw));
    container.append(card);
  }
  container.append(button(kind === "sprint" ? "添加短跑组" : "添加动作", "control-button intake-add", () => {
    draft.entries.push({ kind, values: {} });
    redraw();
    const cards = container.querySelectorAll<HTMLElement>(".intake-card");
    cards[cards.length - 1]?.querySelector<HTMLElement>("select, input")?.focus();
  }));
}

/** 手动训练只从训练类型选主表单。其他类别单列，可给混合课补充内容。 */
function renderEntries(): void {
  const state = editing;
  if (!state) return;
  const manual = state.mode === "manual";
  const kind = manual ? detailKind(state.basics.kind) : state.kind;
  message.textContent = "";
  tabGroup.hidden = manual;
  entries.hidden = kind === null;
  extra.hidden = !manual;
  extraEntries.replaceChildren();
  if (kind) renderCategory(entries, state, kind);
  else entries.replaceChildren();

  if (!manual) {
    for (const tab of tabs) tab.setAttribute("aria-pressed", String(tab.dataset.kind === kind));
    return;
  }

  const otherKinds = (Object.keys(kindNames) as IntakeKind[]).filter(other => other !== kind);
  for (const other of otherKinds) {
    const section = document.createElement("section");
    section.className = "intake-entries";
    renderCategory(section, state, other);
    extraEntries.append(section);
  }
  // 改训练类型或重开草稿时，已有的其他内容继续显示，方便发现和修改。
  extra.open = state.draft.entries.some(entry => entry.kind !== kind)
    || (kind !== "strength" && Boolean(state.draft.strengthGoal));
}

/** 核对一组短跑，并返回用户能直接读懂的确认文字。 */
function sprintSummary(entry: Entry, state: Editing, used: Set<string>): string {
  const values = entry.values;
  let description: string;
  if (values.mode === "laps") {
    const laps = sourceLaps(state);
    const first = Number(values.first);
    const last = Number(values.last);
    if (!first || !last || first > last || last > laps.length) throw new Error("请选择有效的起始圈和结束圈。");
    const runs = workRuns(laps, first, last, new Set(state.draft.rest));
    if (!runs.length) throw new Error("所选分圈里没有跑动圈，请检查休息圈。");
    const measured = runs.map(run => {
      for (const lap of run) {
        if (used.has(lap.segment_id)) throw new Error("同一个跑动圈只能归入一个短跑组。");
        used.add(lap.segment_id);
      }
      const distance = sumLaps(run, "distance_m");
      const duration = sumLaps(run, "duration_ms");
      return `${quantity(distance, "米")} / ${quantity(duration === null ? null : duration / 1000, "秒")}`;
    });
    description = `${runs.length} 趟 · ${measured.join("、")}`;
  } else {
    const reps = readNumber(values.reps, "趟数");
    const distance = readNumber(values.distance, "每趟距离");
    if (reps === null || distance === null) throw new Error("请补上趟数和每趟距离。");
    description = `${reps} 趟 × ${distance} 米`;
    const time = readNumber(values.time, "每趟用时", true);
    const recovery = readNumber(values.recovery, "每趟之间休息", true, true);
    if (time !== null) description += ` · 每趟 ${time} 秒`;
    if (recovery !== null) description += ` · 趟间休息 ${recovery} 秒`;
  }
  return `${description} · ${values.purpose || "目的不确定"}${values.intensity ? ` · ${values.intensity}` : ""}`;
}

/** 合计一趟的分圈数据，任何一圈缺失时保留整趟未知。 */
function sumLaps(laps: IntakeLap[], key: "distance_m" | "duration_ms"): number | null {
  let total = 0;
  for (const lap of laps) {
    const value = lap[key];
    if (value === null) return null;
    total += value;
  }
  return total;
}

/** 核对专项动作并按它的计量方式生成一行预览。 */
function exerciseSummary(entry: Entry): string {
  const values = entry.values;
  const catalog = entry.kind === "sprint" ? [] : exercises[entry.kind];
  const exercise = catalog.find(item => item[0] === values.exercise);
  if (!exercise && values.exercise !== "other") throw new Error("请选择动作。");
  const measure = exercise?.[2] ?? (values.measure as Measure | undefined);
  const sets = readNumber(values.sets, "组数");
  let description = `${exercise?.[1] ?? "其他"} · ${quantity(sets, "组")}`;
  if (measure && measures[measure]) {
    const [label, unit] = measures[measure];
    description += ` · ${label} ${quantity(readNumber(values.amount, label, measure === "duration"), unit)}`;
  }
  if (values.weightUnit) {
    const weight = readNumber(values.weight, "重量", true, values.weightUnit === "kg");
    description += ` · ${values.weightUnit === "kg" ? quantity(weight, "公斤") : `${quantity(weight, "%")} 最大重量`}`;
  }
  return description;
}

/** 读取全课可选值，评分和时长齐全时才沿用现有公式。 */
function effortSummary(draft: IntakeDraft): string | null {
  if ([minutes, seconds].some(control => !control.validity.valid)) {
    throw new Error("请检查全课时长。分钟为非负整数，另加秒数为 0–59。");
  }
  draft.rpe = rpe.value;
  draft.minutes = minutes.value;
  draft.seconds = seconds.value;
  const elapsed = Number(draft.minutes) * 60 + Number(draft.seconds);
  if (!draft.rpe && !elapsed) return null;
  const duration = elapsed ? `${Math.floor(elapsed / 60)} 分 ${elapsed % 60} 秒` : "未知";
  const load = draft.rpe && elapsed ? (elapsed / 60 * Number(draft.rpe)).toLocaleString("zh-CN", {
    maximumFractionDigits: 2,
  }) : "未计算";
  return `全课用力 ${draft.rpe || "已跳过"} · 全课时长 ${duration} · 主观负荷 ${load}`;
}

/** 在编辑和核对之间切换，取消核对时保留已选内容。 */
function setPreview(show: boolean): void {
  editor.hidden = show;
  preview.hidden = !show;
  back.textContent = show ? "返回编辑" : "取消";
  submit.textContent = show ? "确认保存" : editing?.mode === "manual" ? "预览训练" : "预览详情";
  message.textContent = "";
  if (show) previewHeading.focus();
}

/** 把校验错误带入可见区域，方便键盘用户找到提示。 */
function showError(text: string): void {
  message.textContent = text;
  message.focus();
}

/** 保存已核对的内容。保存期间忽略双击和关闭，失败时保留表单与重试编号。 */
async function saveIntake(state: Editing): Promise<void> {
  const body = JSON.stringify(state.mode === "manual"
    ? { version: state.version, basics: state.basics, draft: state.draft }
    : { version: state.version, source_version: state.details.source_version, draft: state.draft });
  const pending = state.submission?.body === body ? state.submission : { body, key: crypto.randomUUID() };
  state.submission = pending;
  saving = submit.disabled = close.disabled = back.disabled = true;
  submit.textContent = "正在保存…";
  message.textContent = "";
  try {
    if (state.mode === "manual") {
      await manualTrainings.save(state.id, pending.key, pending.body, state.version === null);
    } else {
      await sendTraining(corosActivityPath(state.id), pending.key, pending.body);
      state.trigger.textContent = state.draft.entries.length || state.draft.rest.length || state.draft.rpe
        || state.draft.strengthGoal || Number(state.draft.minutes) || Number(state.draft.seconds)
        ? "查看已补充的详情" : "补充训练详情";
    }
    dialog.close();
    if (state.mode === "manual") addTrainingButton.focus();
    else state.trigger.focus();
  } catch (error) {
    showError(requestMessage(error, "目前无法确认是否保存成功，请在此重试。"));
  } finally {
    saving = submit.disabled = close.disabled = back.disabled = false;
    submit.textContent = "确认保存";
  }
}

/** 核对各类内容并显示预览。只有预览页的确认按钮才提交写入。 */
function submitIntake(event: SubmitEvent): void {
  event.preventDefault();
  const state = editing;
  if (!state || saving) return;
  if (!preview.hidden) {
    void saveIntake(state);
    return;
  }
  const lines: string[] = [];
  if (state.mode === "manual") {
    try {
      state.basics = readManualBasics();
      lines.push(manualDescription(state.basics));
    } catch (error) {
      showError(error instanceof Error ? error.message : "请检查训练基本信息。");
      return;
    }
  }
  const used = new Set<string>();
  for (const entry of state.draft.entries) {
    try {
      const text = entry.kind === "sprint" ? sprintSummary(entry, state, used) : exerciseSummary(entry);
      lines.push(`${kindNames[entry.kind]} · ${text}`);
    } catch (error) {
      if (state.mode === "manual") {
        if (entry.kind !== detailKind(state.basics.kind)) extra.open = true;
      } else {
        state.kind = entry.kind;
        renderEntries();
      }
      const detail = error instanceof Error ? error.message : "请检查表单内容。";
      showError(`${kindNames[entry.kind]}：${detail}`);
      return;
    }
  }
  if (state.draft.strengthGoal) lines.push(`力量训练目标 · ${state.draft.strengthGoal}`);
  if (state.draft.rest.length) lines.push(`已标记 ${state.draft.rest.length} 个休息圈`);
  try {
    const text = effortSummary(state.draft);
    if (text) lines.push(text);
  } catch (error) {
    effort.open = true;
    showError(error instanceof Error ? error.message : "请检查全课数据。");
    return;
  }
  if (!lines.length) {
    if (state.mode === "supplement" && state.version !== null) lines.push("清除这堂课以前补充的详情。");
    else {
      showError("先添加一项要补充的内容。");
      return;
    }
  }
  summary.replaceChildren(...lines.map(text => {
    const item = document.createElement("li");
    item.textContent = text;
    return item;
  }));
  setPreview(true);
}

/** 打开共享表单，说明写入目标，来源变更时提示复核受影响的补充。 */
function showEditor(state: Editing, titleText: string, labelText = ""): void {
  editing = state;
  const { draft } = state;
  const manual = state.mode === "manual";
  heading.textContent = titleText;
  activityLabel.textContent = labelText;
  purpose.textContent = manual
    ? "手表整堂都没记录时，在这里单独新增一堂训练。"
    : "给这堂活动补目的、强度或漏记的细节。高驰原记录保留，距离不会重复累计。";
  if (!manual && state.details.needs_review) {
    purpose.textContent += " 高驰记录已变更，部分旧详情需要重新选择，原先保存的内容仍保留在历史里。";
  }
  storageNote.textContent = "预览确认后保存到本机数据库。";
  showManualFields(manual ? state.basics : null);
  rpe.value = draft.rpe;
  minutes.value = draft.minutes;
  seconds.value = draft.seconds;
  const sport = manual ? state.basics.kind : state.details.kind;
  effort.open = manual || Boolean(draft.rpe || draft.minutes || draft.seconds)
    || (sport !== "run" && !Object.hasOwn(kindNames, sport));
  setPreview(false);
  renderEntries();
  dialog.showModal();
}

/** 打开详情时读取最新来源分圈和已保存的补充，不会从同日活动猜测归属。 */
async function openSupplement(activity: IntakeActivity, name: string, trigger: HTMLButtonElement,
  status: HTMLSpanElement): Promise<void> {
  if (dialog.open || trigger.getAttribute("aria-busy") === "true") return;
  const request = ++openRequest;
  trigger.setAttribute("aria-busy", "true");
  status.textContent = "正在读取训练详情…";
  try {
    const details = await api<SupplementDetails>(corosActivityPath(activity.activity_id));
    if (request !== openRequest || !trigger.isConnected || dialog.open) return;
    if (details.training_id) {
      status.textContent = "这条活动已归课，请刷新列表后打开整堂训练。";
      return;
    }
    const draft = details.draft ?? emptyDraft();
    const kind = draft.entries[0]?.kind ?? detailKind(details.kind) ?? "strength";
    showEditor({ mode: "supplement", id: activity.activity_id, details, trigger, draft, kind, version: details.version },
      "补充训练详情", `${details.local_date} · ${name}`);
  } catch (error) {
    status.textContent = requestMessage(error, "暂时无法读取训练详情，请重试。");
  } finally {
    trigger.removeAttribute("aria-busy");
    if (status.textContent === "正在读取训练详情…") status.textContent = supplementHint;
  }
}

/** 新增独立活动或编辑选中的手动记录。重复保存同一堂训练时沿用编号。 */
function openManual(record?: ManualTraining): void {
  if (dialog.open) return;
  openRequest += 1;
  const basics = record?.basics ?? defaultManualBasics();
  const draft = record ? structuredClone(record.draft) : emptyDraft();
  const id = record?.id ?? crypto.randomUUID();
  showEditor({ mode: "manual", id, basics, draft, version: record?.version ?? null },
    record ? "编辑手动训练" : "新增训练");
}

const supplementHint = "补充这堂课的目的、强度等，保留高驰原记录。";

/** 为训练记录提供补录入口，交给现有活动详情渲染。 */
export function intakeAction(activity: IntakeActivity, name: string): HTMLElement {
  const actions = document.createElement("div");
  actions.className = "activity-actions";
  const note = document.createElement("span");
  const label = activity.has_supplement ? "查看已补充的详情" : "补充训练详情";
  const trigger = button(label, "control-button intake-trigger", () => void openSupplement(activity, name, trigger, note));
  trigger.setAttribute("aria-haspopup", "dialog");
  trigger.setAttribute("aria-controls", "intake-dialog");
  note.className = "intake-note";
  note.setAttribute("role", "status");
  note.textContent = supplementHint;
  actions.append(trigger, note);
  return actions;
}

const manualTrainings = setupManualTrainings(openManual, kind => {
  if (editing?.mode !== "manual") return;
  editing.basics = { ...editing.basics, kind };
  renderEntries();
});

// 首页使用同一份手动训练表单，并在看到正式记录时清理对应的旧草稿。
export const manualTrainingActions = manualTrainings.actions;
export const forgetSavedManualDraft = manualTrainings.forgetLegacy;

// 补充高驰活动时才可切换类别。手动训练的主表单始终跟随训练类型。
for (const tab of tabs) {
  tab.addEventListener("click", () => {
    if (editing?.mode !== "supplement") return;
    editing.kind = tab.dataset.kind as IntakeKind;
    renderEntries();
  });
}
close.addEventListener("click", () => { if (!saving) dialog.close(); });
back.addEventListener("click", () => {
  if (preview.hidden) dialog.close();
  else {
    setPreview(false);
    const state = editing;
    if (state?.mode === "manual") form.querySelector<HTMLElement>("#manual-kind")?.focus();
    else if (state) tabs.find(tab => tab.dataset.kind === state.kind)?.focus();
  }
});
dialog.addEventListener("close", () => { if (!dialog.open) editing = null; });
dialog.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
form.addEventListener("submit", submitIntake);
