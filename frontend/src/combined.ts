/** 多条高驰活动的归课编辑、逐段核对及查看。 */

import { api, requestMessage, sendTraining } from "./api.js";
import intakeCatalog from "./intake_catalog.js";
import { sportNames, sprintIntensities, sprintPurposes } from "./intake_data.js";
import type { IntakeLap } from "./intake_data.js";

/** 一段活动的用途决定它是否计入跑量和是否可选择短跑自评。 */
type Phase = "work" | "warmup" | "cooldown" | "recovery" | "other" | "unknown";
const phaseNames: Record<Phase, string> = {
  work: "正式跑动", warmup: "热身", cooldown: "放松", recovery: "恢复", other: "其他训练", unknown: "用途待确认",
};

/** 可编辑的一段。空距离和用时表示沿用该条或分圈的设备值。 */
interface Part {
  phase: Phase;
  lap_ids: string[];
  distance_m: number | null;
  duration_ms: number | null;
  recovery_kind: "jog" | "walk" | "stationary" | null;
  purpose: string;
  intensity: string;
}

/** 一条来源活动。whole 是整条一段，laps 按圈整理，manual 用于缺分圈的多段活动。 */
interface Member {
  activity_id: string;
  source_version: number;
  supplement_version: number | null;
  mode: "whole" | "laps" | "manual";
  lap_group: string | null;
  parts: Part[];
}

/** 服务端提供的高驰来源快照，时间为带时区的 ISO 字符串。 */
interface Source {
  activity_id: string;
  source_version: number;
  supplement_version: number | null;
  kind: keyof typeof sportNames;
  sport_name: string | null;
  local_date: string;
  timezone: string;
  starts_at: string | null;
  ends_at: string | null;
  distance_m: number | null;
  duration_ms: number | null;
  lap_groups: IntakeLap[][];
  preferred_lap_group: string | null;
  training_id: string | null;
  basis: string;
  parts_basis: string;
  supplement: { sprint_groups: unknown[]; strength_sets: unknown[]; technique_blocks: unknown[];
    conditioning_blocks: unknown[]; rpe: number | null; session_duration_ms: number | null } | null;
}

/** 一堂课的完整提交。gaps_ms 对应相邻来源行，空值表示间隔未确认。 */
interface TrainingForm {
  version: number | null;
  sources: Member[];
  gaps_ms: (number | null)[];
  session_duration_ms: number | null;
  rpe: number | null;
}

/** 服务端确认后的有效距离、用时、心力评分与设备原始读数。 */
interface TrainingData {
  segments: { phase: Phase; between_activities?: boolean; distance_m: number | null;
    duration_ms: number | null; device_distance_m?: number | null; device_duration_ms?: number | null;
    device_average_heart_rate_bpm?: number | null; device_max_heart_rate_bpm?: number | null;
    actual_intensity?: number | "all_out" | null; purpose?: string | null; pace_ms_per_km?: number | null }[];
  running_distance_m: number | null;
  running_distance_complete: boolean;
  session_duration_ms: number | null;
  srpe: number | null;
  rpe: number | null;
  strength_sets?: unknown[];
  technique_blocks?: unknown[];
  conditioning_blocks?: unknown[];
}

/** 重新打开已保存的组合时，同时读取历史版本和实时来源。 */
interface SavedTraining {
  id: string;
  version: number;
  local_date: string;
  data: TrainingData & { form: TrainingForm; source_snapshots: Source[] };
  sources: Source[];
  missing_sources: string[];
}

/** 弹窗状态。间隔按相邻的两个活动编号存放，交换顺序不会误用另一个间隔。 */
interface Editing {
  step: "sources" | "details" | "preview";
  id: string;
  version: number | null;
  members: Member[];
  sources: Map<string, Source>;
  gaps: Map<string, number | null>;
  duration: number | null;
  rpe: number | null;
  notice: string;
  preview?: string;
  pending?: { body: string; key: string };
  removalKey?: string;
}

const path = "/api/v1/training/combined";
const dialog = document.querySelector<HTMLDialogElement>("#combined-dialog")!;
const form = document.querySelector<HTMLFormElement>("#combined-form")!;
const title = document.querySelector<HTMLHeadingElement>("#combined-title")!;
const stepLabel = document.querySelector<HTMLElement>("#combined-step")!;
const scroll = document.querySelector<HTMLElement>("#combined-scroll")!;
const note = document.querySelector<HTMLElement>("#combined-note")!;
const body = document.querySelector<HTMLElement>("#combined-body")!;
const errorBox = document.querySelector<HTMLElement>("#combined-error")!;
const submit = document.querySelector<HTMLButtonElement>("#combined-submit")!;
const back = document.querySelector<HTMLButtonElement>("#combined-back")!;
const dissolve = document.querySelector<HTMLButtonElement>("#combined-dissolve")!;
const close = document.querySelector<HTMLButtonElement>("#combined-close")!;
const footerNote = document.querySelector<HTMLElement>("#combined-footer-note")!;
let editing: Editing | null = null;
let busy = false;
let loadId = 0;
let refreshList: () => void;

/** 显示源时区的绝对时间，缺时刻时明确留空。 */
export function activityClock(value: string | null, timezone: string): string {
  return value ? new Intl.DateTimeFormat("zh-CN", { timeZone: timezone, hour: "2-digit", minute: "2-digit",
    second: "2-digit", hourCycle: "h23" }).format(new Date(value)) : "未知";
}

/** 创建用途明确的普通按钮。 */
function button(text: string, action: () => void): HTMLButtonElement {
  const item = document.createElement("button");
  item.type = "button";
  item.className = "control-button";
  item.textContent = text;
  item.addEventListener("click", action);
  return item;
}

/** 创建说明或只读结果文本。所有高驰名称按纯文本显示。 */
function paragraph(text: string): HTMLParagraphElement {
  const item = document.createElement("p");
  item.className = "intake-note";
  item.textContent = text;
  return item;
}

/** 将表单控件与可见字段名关联。 */
function label(text: string, control: HTMLElement): HTMLLabelElement {
  const item = document.createElement("label");
  item.append(text, control);
  return item;
}

/** 生成可选下拉框，调用方负责更新对应行。 */
function select(text: string, options: [string, string][], value: string, update: (value: string) => void): HTMLElement {
  const menu = document.createElement("select");
  menu.name = text;
  for (const [key, name] of options) menu.add(new Option(name, key));
  menu.value = value;
  menu.addEventListener("change", () => update(menu.value));
  return label(text, menu);
}

/** 数字输入以用户可读单位显示，时间在入表时统一换成毫秒。 */
function numeric(text: string, value: number | null, update: (value: number | null) => void,
  { scale = 1, hint = "未知可留空", min = 0, max = Number.MAX_SAFE_INTEGER / scale }: {
    scale?: number; hint?: string; min?: number; max?: number;
  } = {}): HTMLElement {
  const input = document.createElement("input");
  input.type = "number";
  input.step = String(1 / scale);
  input.min = String(min);
  input.max = String(max);
  input.placeholder = hint;
  input.value = value === null ? "" : String(value / scale);
  input.addEventListener("input", () => update(input.value === "" ? null : Math.round(input.valueAsNumber * scale)));
  return label(text, input);
}

/** 空白段先标用途待确认，防止把热身、走路或休息自动算成正式跑量。 */
function blankPart(lapIds: string[] = [], phase: Phase = "unknown"): Part {
  return { lap_ids: lapIds, phase, distance_m: null, duration_ms: null, recovery_kind: null, purpose: "", intensity: "" };
}

/** 逐圈生成初始行。高驰未经确认的用途保持未知。 */
function makeParts(group: IntakeLap[]): Part[] {
  return group.map(lap => blankPart([lap.segment_id], lap.phase ?? "unknown"));
}

/** 默认采用明确的分圈；一圈或只有汇总时允许整条作为一段。 */
function memberFrom(source: Source): Member {
  const group = source.lap_groups.find(laps => laps[0]?.segment_id === source.preferred_lap_group);
  const split = source.kind === "run" && ((group ? group.length > 1 : source.lap_groups.length > 0)
    || !!group?.[0]?.phase);
  return { activity_id: source.activity_id, source_version: source.source_version,
    supplement_version: source.supplement_version, mode: split ? "laps" : "whole",
    lap_group: split && group ? group[0].segment_id : null,
    parts: split ? makeParts(group ?? []) : [blankPart([], source.kind === "run" ? "unknown" : "other")] };
}

/** 创建以相邻活动 ID 确定的间隔标识。 */
function gapKey(left: Member, right: Member): string {
  return `${left.activity_id}/${right.activity_id}`;
}

/** 计算设备记录间空档。用户确认后才写成已知的恢复时间。 */
function gapSuggestion(left: Source, right: Source): number | null {
  if (!left.ends_at || !right.starts_at) return null;
  const diff = Date.parse(right.starts_at) - Date.parse(left.ends_at);
  return Number.isFinite(diff) && diff >= 0 ? diff : null;
}

/** 获取某行能使用的源分圈，并按顺序返回。 */
function partLaps(source: Source, member: Member, part: Part): IntakeLap[] {
  return source.lap_groups.find(group => group[0]?.segment_id === member.lap_group)
    ?.filter(lap => part.lap_ids.includes(lap.segment_id)) ?? [];
}

/** 这一段的设备读数可核实才合计，避免把缺一圈的数据当作零。 */
function deviceValue(source: Source, member: Member, part: Part, key: "distance_m" | "duration_ms"): number | null {
  if (member.mode === "whole") return source[key];
  const laps = partLaps(source, member, part);
  return laps.length && laps.every(lap => lap[key] !== null) ? laps.reduce((sum, lap) => sum + (lap[key] ?? 0), 0) : null;
}

/** 用时分秒显示设备时长，保留已有的小数精度。 */
function elapsedText(ms: number | null): string {
  if (ms === null) return "用时未知";
  const hours = Math.floor(ms / 3_600_000);
  const minutes = Math.floor(ms / 60_000) % 60;
  const seconds = ms % 60_000 / 1000;
  return [hours && `${hours} 小时`, minutes && `${minutes} 分`, (seconds || !hours && !minutes) && `${seconds} 秒`]
    .filter(Boolean).join(" ");
}

/** 给可选区域一个稳定编号，重绘后保留用户已经展开的区域。 */
function disclosure(key: string, text: string, opened = new Set<string>()): HTMLDetailsElement {
  const box = document.createElement("details");
  box.className = "combined-disclosure";
  box.dataset.panel = key;
  box.open = opened.has(key);
  const summary = document.createElement("summary");
  summary.textContent = text;
  box.append(summary);
  return box;
}

/** 避免更换分圈方案时无意丢掉已标记的用途、距离或自评。 */
function partEdited(source: Source, member: Member, part: Part): boolean {
  const defaults = partLaps(source, member, part);
  const phase = defaults[0]?.phase ?? (source.kind === "run" ? "unknown" : "other");
  return part.lap_ids.length > 1 || part.phase !== phase || part.distance_m !== null
    || part.duration_ms !== null || Boolean(part.recovery_kind || part.purpose || part.intensity);
}

/** 核对参与归课的活动。选中的分圈决定补录页显示哪些行。 */
function editSource(state: Editing, member: Member, index: number, opened: Set<string>): HTMLElement {
  const source = state.sources.get(member.activity_id)!;
  const section = document.createElement("li");
  section.className = "combined-source";
  section.dataset.editRow = source.activity_id;
  const heading = document.createElement("h3");
  heading.textContent = `${index + 1}. ${source.sport_name || sportNames[source.kind] || "高驰活动"}`;
  section.append(heading, paragraph([
    `${activityClock(source.starts_at, source.timezone)} – ${activityClock(source.ends_at, source.timezone)}`,
    source.distance_m === null ? null : `${source.distance_m} 米`, elapsedText(source.duration_ms),
  ].filter(Boolean).join(" · ")));
  const panel = disclosure(`source-${source.activity_id}`, "调整分段或移出活动", opened);
  const fields = document.createElement("div");
  fields.className = "combined-controls";
  const modes: [Member["mode"], string][] = [["whole", "整条活动当作一段"], ["manual", "手工拆成多段"]];
  if (source.lap_groups.length) modes.splice(1, 0, ["laps", "使用高驰分圈"]);
  fields.append(select("这条活动怎样分段？", modes, member.mode, value => {
    if (!member.parts.some(part => partEdited(source, member, part))
      || window.confirm("更换分段方式会清除这条活动已填写的分段。继续吗？")) {
      const group = source.lap_groups.find(laps => laps[0].segment_id === source.preferred_lap_group);
      member.mode = value as Member["mode"];
      member.lap_group = value === "laps" && group ? group[0].segment_id : null;
      member.parts = value === "laps" ? makeParts(group ?? []) : [blankPart([], source.kind === "run" ? "unknown" : "other")];
    }
    renderEditor(state);
  }));
  if (member.mode === "laps") {
    const options = source.lap_groups.map((group, i): [string, string] => [group[0].segment_id,
      `方案 ${i + 1} · ${group.length} 圈 · ${group.slice(0, 6).map(lap => lap.distance_m ?? "未知").join(" / ")} 米${group.length > 6 ? "… " : ""}`]);
    if (options.length > 1 || !member.parts.length) fields.append(select("分圈方案",
      [["", "请选择"], ...options], member.lap_group ?? "", value => {
        if (!member.parts.some(part => partEdited(source, member, part))
          || window.confirm("更换分圈方案会清除这条活动已填写的分段。继续吗？")) {
          member.lap_group = value || null;
          member.parts = makeParts(source.lap_groups.find(group => group[0].segment_id === value) ?? []);
        }
        renderEditor(state);
      }));
    if (member.parts.some(part => part.lap_ids.length > 1)) fields.append(button("恢复逐圈", () => {
      if (!window.confirm("恢复逐圈会清除这条活动已填写的分段。继续吗？")) return;
      member.parts = makeParts(source.lap_groups.find(group => group[0].segment_id === member.lap_group) ?? []);
      renderEditor(state);
    }));
  }
  // 时间已知时由时间确定顺序。只允许调整开始时间未知或相同的相邻活动。
  /** 将当前活动移到相邻位置，活动间的恢复仍绑定原来的两个活动。 */
  function addMove(change: number, text: string): void {
    const other = state.members[index + change];
    if (!other) return;
    const otherStart = state.sources.get(other.activity_id)?.starts_at;
    if (source.starts_at && otherStart && Date.parse(source.starts_at) !== Date.parse(otherStart)) return;
    fields.append(button(text, () => {
      [state.members[index], state.members[index + change]] = [other, member];
      renderEditor(state);
    }));
  }
  addMove(-1, "移到上一条");
  addMove(1, "移到下一条");
  if (state.members.length > 2) fields.append(button("移出这堂课", () => {
    state.members.splice(index, 1);
    renderEditor(state);
  }));
  const status = member.mode === "whole" ? "整条活动" : member.mode === "manual" ? "手工分段"
    : member.parts.length ? `已选分圈 · ${member.parts.length} 段` : "请选择分圈方案";
  section.append(paragraph(status));
  if (!member.parts.length) panel.open = true;
  if (fields.childElementCount) {
    panel.append(fields);
    section.append(panel);
  }
  return section;
}

/** 每段默认展示设备数据和用途。正式跑动可直接选择目的和强度。 */
function editPart(state: Editing, source: Source, member: Member, part: Part, index: number,
  opened: Set<string>): HTMLElement {
  const card = document.createElement("li");
  card.className = "combined-part";
  card.dataset.editRow = `part-${source.activity_id}-${part.lap_ids[0] ?? index}`;
  const heading = document.createElement("h4");
  heading.textContent = member.mode === "whole" ? "整条活动" : `第 ${index + 1} 段`;
  const laps = partLaps(source, member, part);
  const rawDistance = deviceValue(source, member, part, "distance_m");
  const rawDuration = deviceValue(source, member, part, "duration_ms");
  const measurement = paragraph("");
  /** 更改实际距离或用时时立即更新条目摘要。 */
  function updateMeasurement(): void {
    const distance = part.distance_m ?? rawDistance;
    const duration = part.duration_ms ?? rawDuration;
    measurement.textContent = [laps.length ? `${laps.length} 圈` : null, distance === null ? null : `${distance} 米`,
      elapsedText(duration), part.distance_m !== null || part.duration_ms !== null ? "含已确认值" : null].filter(Boolean).join(" · ");
  }
  updateMeasurement();
  card.append(heading, measurement);
  const known = new Set<Phase>(laps.flatMap(lap => lap.phase ? [lap.phase] : []));
  const phases = (Object.entries(phaseNames) as [Phase, string][])
    .filter(([phase]) => source.kind === "run" || phase !== "work")
    .filter(([phase]) => !known.size || known.has(phase));
  const main = document.createElement("div");
  main.className = "intake-fields";
  if (phases.length > 1) main.append(select("这段做什么？", phases, part.phase, value => {
    part.phase = value as Phase;
    if (part.phase !== "work") part.purpose = part.intensity = "";
    if (part.phase !== "recovery") part.recovery_kind = null;
    renderEditor(state);
  }));
  else card.append(paragraph(phaseNames[part.phase]));
  if (part.phase === "work") {
    const precise = part.intensity !== "" && !sprintIntensities.includes(part.intensity);
    main.append(select("训练目的", [["", "暂不标记"], ...sprintPurposes.map(name => [name, name] as [string, string])],
      part.purpose, value => { part.purpose = value; }),
    select("强度自评", [["", "暂不标记"], ...sprintIntensities.map(name => [name, name] as [string, string]), ["precise", "精细百分比"]],
      precise ? "precise" : part.intensity, value => { part.intensity = value; renderEditor(state); }));
    if (precise) main.append(numeric("自评百分比", Number(part.intensity.split("%")[0]) || null,
      value => { part.intensity = value === null ? "precise" : `${value}%`; }, { min: 1, max: 100, hint: "1–100" }));
  } else if (part.phase === "recovery") {
    main.append(select("恢复方式", [["", "未知"], ["jog", "慢跑"], ["walk", "走动"], ["stationary", "原地"]],
      part.recovery_kind ?? "", value => { part.recovery_kind = (value || null) as Part["recovery_kind"]; }));
  }
  if (main.childElementCount) card.append(main);
  const extra = disclosure(card.dataset.editRow, "调整距离、用时或分段", opened);
  if (member.mode === "manual") extra.open = true;
  const fields = document.createElement("div");
  fields.className = "intake-fields";
  fields.append(numeric("实际距离（米）", part.distance_m, value => { part.distance_m = value; updateMeasurement(); }, {
    hint: rawDistance === null ? "未知可留空" : `高驰 ${rawDistance} 米`, min: part.phase === "work" ? 1 : 0,
  }), numeric("实际用时（秒）", part.duration_ms, value => { part.duration_ms = value; updateMeasurement(); }, {
    scale: 1000, min: part.phase === "work" ? 0.001 : 0,
    hint: rawDuration === null ? "未知可留空" : `高驰 ${rawDuration / 1000} 秒`,
  }));
  extra.append(fields);
  const previous = member.parts[index - 1];
  if (member.mode === "manual" && member.parts.length > 1) {
    extra.append(button("移除此段", () => { member.parts.splice(index, 1); renderEditor(state); }));
  } else if (member.mode === "laps" && previous && (previous.phase === part.phase
    || (previous.phase === "unknown" && part.phase !== "recovery")
    || (part.phase === "unknown" && previous.phase !== "recovery"))) {
    extra.append(button("和上一段合成一趟", () => {
      if ((partEdited(source, member, previous) || partEdited(source, member, part))
        && !window.confirm("合并后请重新核对这两段的距离、用时和强度。继续吗？")) return;
      const phase = previous.phase === "unknown" ? part.phase : previous.phase;
      member.parts.splice(index - 1, 2, blankPart([...previous.lap_ids, ...part.lap_ids], phase));
      renderEditor(state);
    }));
  }
  card.append(extra);
  return card;
}

/** 同一组重复动作可一次填写距离、目的或强度，再逐趟调整。 */
function batchControls(state: Editing, opened: Set<string>): HTMLElement | null {
  const pending = state.members.filter(member => member.mode === "whole" && member.parts[0].phase === "unknown"
    && state.sources.get(member.activity_id)?.kind === "run");
  const work = state.members.flatMap(member => member.parts.filter(part => part.phase === "work"));
  if (pending.length < 2 && work.length < 2) return null;
  const panel = disclosure("batch", "批量填写", opened);
  if (pending.length >= 2) panel.append(button(`把 ${pending.length} 条待确认跑步都标为正式跑动`, () => {
    pending.forEach(member => { member.parts[0].phase = "work"; });
    renderEditor(state);
  }));
  if (work.length < 2) return panel;
  const controls = document.createElement("div");
  controls.className = "combined-controls";
  const distances = document.createElement("input");
  distances.placeholder = "例如 150 或 400,300,200";
  controls.append(label("成组填写实际距离（米）", distances), button("应用距离", () => {
    const values = distances.value.trim().split(/[,，、\s]+/).map(Number);
    if (!values.every(value => Number.isSafeInteger(value) && value > 0) || work.length % values.length !== 0) {
      showError("请填写一个距离，或填写能整组重复的距离，如 400,300,200。");
      return;
    }
    work.forEach((part, index) => { part.distance_m = values[index % values.length]; });
    renderEditor(state);
  }), select("统一填写目的", [["", "选择后应用"], ...sprintPurposes.map(name => [name, name] as [string, string])], "",
    value => { if (value) { work.forEach(part => { part.purpose = value; }); renderEditor(state); } }),
  select("统一填写强度", [["", "选择后应用"], ...sprintIntensities.map(name => [name, name] as [string, string])], "",
    value => { if (value) { work.forEach(part => { part.intensity = value; }); renderEditor(state); } }));
  panel.append(paragraph(`这三项会覆盖全部 ${work.length} 段正式跑动的对应字段。`), controls);
  return panel;
}

/** 两条独立活动之间使用自己的恢复值，源计时空档仅作为可选建议。 */
function editGap(state: Editing, left: Member, right: Member, index: number, opened: Set<string>): HTMLElement {
  const key = gapKey(left, right);
  const suggestion = gapSuggestion(state.sources.get(left.activity_id)!, state.sources.get(right.activity_id)!);
  const confirmed = state.gaps.get(key) ?? null;
  /** 根据确认值更新摘要，保持用户正在使用的输入框。 */
  function caption(value: number | null): string {
    const status = value !== null ? elapsedText(value)
      : suggestion !== null ? `待确认，高驰间隔 ${elapsedText(suggestion)}` : "用时待确认";
    return `第 ${index} 条活动后的恢复 · ${status}`;
  }
  const panel = disclosure(`gap-${key}`, caption(confirmed), opened);
  const summary = panel.querySelector("summary")!;
  panel.classList.add("combined-gap");
  const gap = document.createElement("div");
  gap.className = "combined-controls";
  gap.append(numeric("确认恢复（秒）", confirmed, value => {
    state.gaps.set(key, value);
    if (value === null || Number.isFinite(value)) summary.textContent = caption(value);
  }, { scale: 1000 }));
  if (suggestion !== null) gap.append(button(`采用高驰间隔 ${elapsedText(suggestion)}`, () => {
    state.gaps.set(key, suggestion);
    renderEditor(state);
  }));
  panel.append(gap);
  return panel;
}

/** 整课时长和用力评分独立于逐趟强度，二者齐全时才能算主观负荷。 */
function editEffort(state: Editing, opened: Set<string>): HTMLElement {
  const panel = disclosure("effort", "全课用力和时长（可选）", opened);
  const fields = document.createElement("div");
  fields.className = "intake-fields";
  fields.append(numeric("全课分钟", state.duration === null ? null : Math.floor(state.duration / 60_000), value => {
    state.duration = (value ?? 0) * 60_000 + (state.duration ?? 0) % 60_000 || null;
  }, { hint: "尽量从分段计算", max: Math.floor(Number.MAX_SAFE_INTEGER / 60_000) - 1 }),
  numeric("另加秒数", state.duration === null ? null : state.duration % 60_000, value => {
    state.duration = Math.floor((state.duration ?? 0) / 60_000) * 60_000 + (value ?? 0) || null;
  }, { scale: 1000, max: 59.999 }),
  select("全课用力评分", [["", "跳过"], ...Array.from({ length: 10 }, (_, i): [string, string] => [String(i + 1), String(i + 1)])],
    String(state.rpe ?? ""), value => { state.rpe = value ? Number(value) : null; }));
  panel.append(fields);
  return panel;
}

/** 按步骤显示主操作。局部修改保留当前展开项，切换步骤回到页首。 */
function renderEditor(state: Editing, newStep = false): void {
  const opened = new Set(newStep ? [] : Array.from(body.querySelectorAll<HTMLDetailsElement>("details[open]"),
    panel => panel.dataset.panel ?? ""));
  const selected = newStep ? null : document.activeElement;
  const selection = selected instanceof HTMLSelectElement ? selected : null;
  const section = selection?.closest<HTMLElement>("[data-panel], [data-edit-row]");
  /** 重绘分段后把焦点还给原下拉选择，方便继续用键盘填写。 */
  function restoreSelection(): void {
    if (!section || !selection) return;
    const selector = section.dataset.panel !== undefined ? "data-panel" : "data-edit-row";
    const key = CSS.escape(section.dataset.panel ?? section.dataset.editRow ?? "");
    body.querySelector<HTMLElement>(`[${selector}="${key}"]`)?.querySelector<HTMLSelectElement>(
      `select[name="${CSS.escape(selection.name)}"]`)?.focus({ preventScroll: true });
  }
  body.replaceChildren();
  errorBox.textContent = "";
  if (newStep) scroll.scrollTop = 0;
  back.hidden = state.step === "sources";
  dissolve.hidden = state.step !== "sources" || state.version === null;
  submit.hidden = state.members.length < 2;
  if (state.step === "sources") {
    stepLabel.textContent = "第 1 步 / 共 3 步 · 核对活动";
    note.textContent = state.notice || "确认这些活动是同一天里同一堂训练的记录。";
    const list = document.createElement("ol");
    list.className = "combined-list";
    state.members.forEach((member, index) => list.append(editSource(state, member, index, opened)));
    body.append(list);
    footerNote.textContent = `已选 ${state.members.length} 条活动`;
    submit.textContent = "下一步：补录细节";
    restoreSelection();
    return;
  }
  stepLabel.textContent = "第 2 步 / 共 3 步 · 补录细节";
  note.textContent = "确认每段的用途。每趟的目的、强度和休息可分别填写，未知内容可留空。";
  const batch = batchControls(state, opened);
  if (batch) body.append(batch);
  const gapSuggestions = state.members.slice(1).flatMap((right, i) => {
    const left = state.members[i];
    const key = gapKey(left, right);
    const value = gapSuggestion(state.sources.get(left.activity_id)!, state.sources.get(right.activity_id)!);
    return value !== null && state.gaps.get(key) == null ? [{ key, value }] : [];
  });
  if (gapSuggestions.length > 1) body.append(button(`把 ${gapSuggestions.length} 个高驰间隔都记为恢复`, () => {
    gapSuggestions.forEach(({ key, value }) => state.gaps.set(key, value));
    renderEditor(state);
  }));
  for (const [index, member] of state.members.entries()) {
    if (index > 0) body.append(editGap(state, state.members[index - 1], member, index, opened));
    const source = state.sources.get(member.activity_id)!;
    const section = document.createElement("section");
    section.className = "combined-source";
    const heading = document.createElement("h3");
    heading.textContent = `${index + 1}. ${source.sport_name || sportNames[source.kind] || "高驰活动"} · ${activityClock(source.starts_at, source.timezone)}`;
    const rows = document.createElement("ol");
    rows.className = "combined-list";
    member.parts.forEach((part, i) => rows.append(editPart(state, source, member, part, i, opened)));
    section.append(heading, rows);
    if (member.mode === "manual" && member.parts.length < 512) section.append(button("添加一段", () => {
      member.parts.push(blankPart([], source.kind === "run" ? "unknown" : "other"));
      renderEditor(state);
    }));
    body.append(section);
  }
  body.append(editEffort(state, opened));
  footerNote.textContent = "已确认的实际距离用于 RaceCoach 的统计。";
  submit.textContent = "下一步：预览训练";
  restoreSelection();
}

/** 将分段结果渲染为纯文本列表，同时展示确认值和原始设备值。 */
function resultRows(data: TrainingData, showHeartRate = false): HTMLElement {
  const list = document.createElement("ol");
  list.className = "combined-results";
  const purposes = Object.entries(intakeCatalog.sprint_purposes);
  for (const entry of data.segments) {
    const li = document.createElement("li");
    const time = elapsedText(entry.duration_ms);
    const distance = entry.distance_m === null ? null : `${entry.distance_m} 米`;
    const device = entry.device_distance_m !== undefined && entry.device_distance_m !== null && entry.device_distance_m !== entry.distance_m
      ? `（高驰 ${entry.device_distance_m} 米）` : "";
    const grade = entry.actual_intensity === "all_out" ? "全力"
      : typeof entry.actual_intensity === "number" ? `${entry.actual_intensity}%` : null;
    const purpose = purposes.find(([, code]) => code === entry.purpose)?.[0];
    const heart = showHeartRate && entry.device_average_heart_rate_bpm ? `平均心率 ${entry.device_average_heart_rate_bpm}` : null;
    li.textContent = [entry.between_activities ? "活动间恢复" : phaseNames[entry.phase],
      distance && `${distance}${device}`, time, purpose, grade, heart].filter(Boolean).join(" · ");
    list.append(li);
  }
  return list;
}

/** 记录卡展开时显示原始活动和已确认分段，来源更新时提示复核。 */
export async function showCombinedSummary(id: string, container: HTMLElement): Promise<void> {
  container.replaceChildren(paragraph("正在读取组成这堂课的高驰活动…"));
  try {
    const saved = await api<SavedTraining>(`${path}/${id}`);
    const list = document.createElement("ol");
    for (const source of saved.data.source_snapshots) {
      const row = document.createElement("li");
      row.textContent = `${source.sport_name || sportNames[source.kind]} · ${source.distance_m ?? "未知"} 米 · `
        + `${source.local_date} ${activityClock(source.starts_at, source.timezone)} 至 ${activityClock(source.ends_at, source.timezone)}`;
      list.append(row);
    }
    const originals = disclosure("saved-sources", `查看 ${saved.data.source_snapshots.length} 条高驰原始活动`);
    originals.append(list);
    const breakdown = disclosure("saved-parts", "查看逐段跑动与恢复");
    breakdown.append(resultRows(saved.data, true));
    container.replaceChildren(paragraph(totalText(saved.data)), breakdown, originals);
    if (saved.missing_sources.length || saved.sources.some(source =>
      saved.data.source_snapshots.find(old => old.activity_id === source.activity_id)?.basis !== source.basis)) {
      container.prepend(paragraph("部分来源已变化。下方是上次确认的记录，可点「编辑组合训练」重新核对。"));
    }
  } catch (error) {
    container.replaceChildren(paragraph(requestMessage(error, "无法读取这堂训练，请收起后重新打开。")));
  }
}

/** 让不完整的跑量显示为已知部分。sRPE 与高驰负荷分开。 */
function totalText(data: TrainingData): string {
  const distance = data.running_distance_m === null ? "未知" : `${data.running_distance_m} 米`;
  const duration = data.session_duration_ms === null ? "未知" : elapsedText(data.session_duration_ms);
  const score = data.srpe === null ? "待计算" : data.srpe.toLocaleString("zh-CN", {maximumFractionDigits: 2});
  return `正式跑量${data.running_distance_complete || data.running_distance_m === null ? "" : "（已知部分）"} ${distance} · 全课时长 ${duration} · 主观负荷 ${score}`;
}

/** 展示服务器计算的预览。直接保存预览对应的内容和版本。 */
function renderPreview(state: Editing, payload: string, data: TrainingData): void {
  state.step = "preview";
  state.preview = payload;
  stepLabel.textContent = "第 3 步 / 共 3 步 · 预览并保存";
  note.textContent = !data.running_distance_complete || data.session_duration_ms === null
    ? "有些数据还不完整。你可以返回补录，也可以保存已确认的内容。"
    : "正式跑量不含热身和放松。";
  const overview = paragraph(totalText(data));
  overview.className = "combined-overview";
  body.replaceChildren(overview, resultRows(data));
  const inherited = [[data.strength_sets, "力量"], [data.technique_blocks, "技术"], [data.conditioning_blocks, "体能"]]
    .map(([rows, name]) => Array.isArray(rows) && rows.length ? `${name} ${rows.length} 项` : null).filter(Boolean);
  if (inherited.length) overview.after(paragraph(`沿用前面已确认的动作 · ${inherited.join(" · ")}`));
  scroll.scrollTop = 0;
  footerNote.textContent = "确认后将这些活动作为一堂训练保存。";
  submit.textContent = "确认保存";
  back.hidden = false;
  dissolve.hidden = true;
}

/** 显示可修正的错误并聚焦提示，保留当前已填内容。 */
function showError(message: string): void {
  errorBox.textContent = message;
  errorBox.focus();
}

/** 提交或预览期间锁定操作，避免双击和页面在确认途中关闭。 */
function setBusy(value: boolean): void {
  busy = value;
  submit.disabled = close.disabled = back.disabled = dissolve.disabled = value;
  form.inert = value;
}

/** 发送前核对控件输入。相邻间隔按当前顺序生成，未确认填空。 */
function payload(state: Editing): string {
  const invalid = Array.from(form.querySelectorAll<HTMLInputElement>("input[type=number]")).find(input => !input.validity.valid);
  if (invalid) {
    const panel = invalid.closest("details");
    if (panel) panel.open = true;
    throw new RangeError(`请核对「${invalid.closest("label")?.textContent ?? "数字"}」的填写范围和格式。`);
  }
  for (const member of state.members) {
    if (!member.parts.length) throw new RangeError("请选择尚未确定的分圈方案。");
    if (member.parts.some(part => part.intensity === "precise")) throw new RangeError("请填写精细强度，或选「暂不标记」。");
  }
  const data: TrainingForm = { version: state.version, sources: state.members, rpe: state.rpe, session_duration_ms: state.duration,
    gaps_ms: state.members.slice(1).map((member, index) => state.gaps.get(gapKey(state.members[index], member)) ?? null) };
  return JSON.stringify(data);
}

/** 打开新归课或已有训练。只重置失效来源，其他已确认的距离和强度继续保留。 */
export async function openCombined(ids: string[] | string, onSaved: () => void): Promise<void> {
  if (dialog.open) return;
  const request = ++loadId;
  refreshList = onSaved;
  editing = null;
  title.textContent = Array.isArray(ids) ? "归为一堂训练" : "编辑组合训练";
  note.textContent = "正在读取来源活动…";
  stepLabel.textContent = "";
  errorBox.textContent = "";
  footerNote.textContent = "";
  body.replaceChildren();
  back.hidden = dissolve.hidden = submit.hidden = true;
  dialog.showModal();
  try {
    const saved = typeof ids === "string" ? await api<SavedTraining>(`${path}/${ids}`) : null;
    const sources = saved?.sources ?? await api<Source[]>(`${path}/sources?ids=${ids}`);
    if (!dialog.open || request !== loadId) return;
    if (!saved && sources.some(source => source.training_id)) throw new Error("有活动已归课，请刷新列表重选。");
    if (saved && saved.missing_sources.length && !window.confirm("部分来源已无法访问。从编辑中移出这些活动吗？")) {
      dialog.close();
      return;
    }
    // 已知开始时间的活动按绝对时刻排序，时间缺失的活动保留原位置供用户核对。
    const timed = sources.filter(source => source.starts_at)
      .sort((a, b) => Date.parse(a.starts_at!) - Date.parse(b.starts_at!));
    let nextTimed = 0;
    const ordered = sources.map(source => source.starts_at ? timed[nextTimed++] : source);
    const map = new Map(sources.map(source => [source.activity_id, source]));
    const changed = new Set<string>();
    const changedTime = new Set<string>();
    const members = ordered.map(source => {
      const old = saved?.data.form.sources.find(member => member.activity_id === source.activity_id);
      const snapshot = saved?.data.source_snapshots.find(row => row.activity_id === source.activity_id);
      if (snapshot && (snapshot.starts_at !== source.starts_at || snapshot.ends_at !== source.ends_at)) {
        changedTime.add(source.activity_id);
      }
      if (!old || !snapshot || (snapshot.parts_basis !== source.parts_basis && old.source_version !== source.source_version)
          || old.supplement_version !== source.supplement_version) {
        if (old) changed.add(source.activity_id);
        return memberFrom(source);
      }
      return { ...old, source_version: source.source_version };
    });
    const gaps = new Map<string, number | null>();
    saved?.data.form.sources.slice(1).forEach((right, i) => {
      const left = saved.data.form.sources[i];
      if (!changed.has(left.activity_id) && !changed.has(right.activity_id)
        && !changedTime.has(left.activity_id) && !changedTime.has(right.activity_id)) {
        gaps.set(gapKey(left, right), saved.data.form.gaps_ms[i]);
      }
    });
    const needsReview = changed.size > 0 || changedTime.size > 0 || !!saved?.missing_sources.length;
    editing = { step: "sources", id: saved?.id ?? crypto.randomUUID(), version: saved?.version ?? null,
      members, sources: map, gaps, duration: needsReview ? null : saved?.data.form.session_duration_ms ?? null,
      rpe: saved?.data.form.rpe ?? null, notice: needsReview ? "部分来源已变化。请重新核对这些活动的分段和相邻恢复。" : "" };
    submit.hidden = members.length < 2;
    renderEditor(editing, true);
    if (members.length < 2) showError("剩余活动不足两条，可解除原有归课。");
  } catch (error) {
    if (request === loadId && dialog.open) showError(error instanceof Error ? error.message : "暂时无法获取组合活动。");
  }
}

form.addEventListener("submit", async event => {
  event.preventDefault();
  const state = editing;
  if (!state || busy) return;
  errorBox.textContent = "";
  if (state.step === "sources") {
    if (state.members.length < 2 || state.members.some(member => !member.parts.length)) {
      showError("请保留至少两条活动，并选择待确认的分圈方案。");
      return;
    }
    state.step = "details";
    renderEditor(state, true);
    back.focus();
    return;
  }
  try {
    const submission = state.preview ?? payload(state);
    setBusy(true);
    if (!state.preview) {
      const result = await api<TrainingData>(`${path}/${state.id}/preview`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: submission,
      });
      renderPreview(state, submission, result);
      return;
    }
    state.pending = state.pending?.body === submission ? state.pending : { body: submission, key: crypto.randomUUID() };
    await sendTraining(`${path}/${state.id}`, state.pending.key, submission);
    dialog.close();
    refreshList();
  } catch (error) {
    setBusy(false);
    showError(error instanceof RangeError ? error.message : requestMessage(error, "无法确认结果，请核对后重试。"));
  } finally {
    setBusy(false);
    if (dialog.open && state.step === "preview" && !errorBox.textContent) submit.focus();
  }
});
back.addEventListener("click", () => {
  if (!editing || busy) return;
  editing.step = editing.step === "preview" ? "details" : "sources";
  editing.preview = undefined;
  renderEditor(editing, true);
  (back.hidden ? submit : back).focus();
});
dissolve.addEventListener("click", async () => {
  const state = editing;
  if (!state || state.version === null || busy || !window.confirm("解除后，高驰活动恢复单独显示。继续吗？")) return;
  setBusy(true);
  state.removalKey ??= crypto.randomUUID();
  try {
    await api(`${path}/${state.id}?version=${state.version}`, {
      method: "DELETE", headers: { "Idempotency-Key": state.removalKey },
    });
    dialog.close();
    refreshList();
  } catch (error) {
    setBusy(false);
    showError(requestMessage(error, "无法确认解除结果，请在此重试。"));
  } finally {
    setBusy(false);
  }
});
close.addEventListener("click", () => { if (!busy) dialog.close(); });
dialog.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
dialog.addEventListener("close", () => { if (!dialog.open) { editing = null; loadId += 1; } });
