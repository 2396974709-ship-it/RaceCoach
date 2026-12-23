/** 手动训练的基本表单、统一列表中的编辑和删除，以及旧草稿的恢复入口。 */

import { ApiError, api, requestMessage, sendTraining } from "./api.js";
import { sportNames } from "./intake_data.js";
import type { IntakeDraft } from "./intake_data.js";

/** 一堂手动训练的日期、类型及可选距离。日期用当地日历，距离用米。 */
export interface ManualBasics {
  day: string;
  kind: keyof typeof sportNames;
  distance: number | null;
}

/** 独立的手动训练。已有正式记录带版本，旧的浏览器草稿没有版本。 */
export interface ManualTraining {
  id: string;
  version: number | null;
  basics: ManualBasics;
  draft: IntakeDraft;
}

/** 统一列表里的手动记录，只在编辑时按编号读取完整表单。 */
export interface ManualListItem {
  activity_id: string;
  version: number;
  local_date: string;
  kind: ManualBasics["kind"];
  distance_m: number | null;
}

const basicsSection = document.querySelector<HTMLElement>("#manual-basics")!;
const date = document.querySelector<HTMLInputElement>("#manual-date")!;
const sport = document.querySelector<HTMLSelectElement>("#manual-kind")!;
const distance = document.querySelector<HTMLInputElement>("#manual-distance")!;
const distanceField = document.querySelector<HTMLLabelElement>("#manual-distance-field")!;
const distanceLabel = document.querySelector<HTMLSpanElement>("#manual-distance-label")!;
const distanceNote = document.querySelector<HTMLParagraphElement>("#manual-distance-note")!;
const section = document.querySelector<HTMLElement>("#manual-records")!;
const list = document.querySelector<HTMLUListElement>("#manual-list")!;
const feedback = document.querySelector<HTMLParagraphElement>("#manual-feedback")!;
export const addTrainingButton = document.querySelector<HTMLButtonElement>("#add-training")!;

export const manualTrainingChanged = "racecoach:manual-training-changed";
const storageKey = "racecoach-manual-training-v1";
const manualPath = "/api/v1/training/manual";
const distanceSports = new Set(["run", "cycling", "swimming"]);
let profileTimezone = "Asia/Shanghai";
for (const [key, label] of Object.entries(sportNames)) sport.add(new Option(label, key));

/** 日期默认值跟随统一列表返回的档案时区。 */
export function setManualTimezone(timezone: string): void {
  profileTimezone = timezone;
}

/** 按运动员档案时区生成训练日期，避免设备时区改变时选错天。 */
export function defaultManualBasics(): ManualBasics {
  const parts = new Intl.DateTimeFormat("en", { timeZone: profileTimezone, year: "numeric",
    month: "2-digit", day: "2-digit" }).formatToParts();
  const day = ["year", "month", "day"].map(type => parts.find(part => part.type === type)?.value).join("-");
  return { day, kind: "run", distance: null };
}

/** 只为跑步、骑行和游泳显示距离，跑步注明统计口径。 */
function updateDistanceField(): void {
  distanceField.hidden = !distanceSports.has(sport.value);
  distanceLabel.textContent = sport.value === "run" ? "正式跑步距离（米，可选）" : "距离（米，可选）";
  distanceNote.hidden = sport.value !== "run";
}

/** 打开手动训练时填入基本信息，打开高驰活动时隐藏这些控件。 */
export function showManualFields(basics: ManualBasics | null): void {
  basicsSection.hidden = basics === null;
  if (!basics) return;
  date.max = defaultManualBasics().day;
  date.value = basics.day;
  sport.value = basics.kind;
  distance.value = basics.distance?.toString() ?? "";
  updateDistanceField();
}

/** 预览前核对日期和类型。只保存适用且已填写的距离。 */
export function readManualBasics(): ManualBasics {
  if (!date.value || !date.validity.valid) throw new Error("请选择今天或更早的训练日期。");
  const kind = sport.value as ManualBasics["kind"];
  if (!Object.hasOwn(sportNames, kind)) throw new Error("请选择训练类型。");
  if (!distanceSports.has(kind)) return { day: date.value, kind, distance: null };
  if (!distance.validity.valid || (distance.value && !Number.isSafeInteger(distance.valueAsNumber))) {
    throw new Error("请填写大于 0 的整数米数，或将距离留空。");
  }
  return { day: date.value, kind, distance: distance.value ? distance.valueAsNumber : null };
}

/** 为预览和列表显示同样的日期、类型与距离。 */
export function manualDescription(basics: ManualBasics): string {
  const identity = `${basics.day} · ${sportNames[basics.kind]}`;
  if (basics.distance === null) return identity;
  const label = basics.kind === "run" ? "正式跑步" : "距离";
  return `${identity} · ${label} ${basics.distance.toLocaleString("zh-CN")} 米`;
}

/** 读取旧页面的暂存草稿。只有用户再次确认才会写入正式记录。 */
function loadLegacyDrafts(): ManualTraining[] {
  try {
    const stored = JSON.parse(sessionStorage.getItem(storageKey) ?? "[]") as ManualTraining[];
    return Array.isArray(stored) ? stored.filter(row => row?.id && row.basics?.day
      && Object.hasOwn(sportNames, row.basics.kind) && Array.isArray(row.draft?.entries))
      .map(row => ({ ...row, version: null })) : [];
  } catch {
    return [];
  }
}

/** 创建列表上的编辑或删除按钮，名称包含对应活动，便于键盘和读屏操作。 */
function rowButton(label: string, description: string, action: () => void): HTMLButtonElement {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "control-button";
  button.textContent = label;
  button.setAttribute("aria-label", `${label} ${description}`);
  button.addEventListener("click", action);
  return button;
}

/** 将新增入口和列表中的手动记录接到同一份补录表单。 */
export function setupManualTrainings(open: (row?: ManualTraining) => void,
  onSportChange: (kind: ManualBasics["kind"]) => void) {
  let legacy = loadLegacyDrafts();
  let openRequest = 0;
  const removalKeys = new Map<string, string>();

  /** 编辑或确认保存后，清除本标签页已不用的旧草稿。 */
  function forgetLegacy(id: string): void {
    if (!legacy.some(row => row.id === id)) return;
    legacy = legacy.filter(row => row.id !== id);
    try {
      sessionStorage.setItem(storageKey, JSON.stringify(legacy));
    } catch {
      // 浏览器禁用暂存时，本次页面仍可移走已处理的草稿。
    }
    renderLegacy();
  }

  /** 刷新统一列表。新增从首页读取，修改或删除尽量留在当前页。 */
  function notifyChange(message: string, firstPage = false): void {
    feedback.textContent = message;
    document.dispatchEvent(new CustomEvent(manualTrainingChanged, { detail: firstPage }));
  }

  /** 草稿独立于正式记录的分页，只在旧标签页确实留有草稿时显示。 */
  function renderLegacy(): void {
    list.replaceChildren(...[...legacy].sort((a, b) => b.basics.day.localeCompare(a.basics.day)).map(row => {
      const item = document.createElement("li");
      const description = manualDescription(row.basics);
      const text = document.createElement("span");
      text.textContent = description;
      const actions = document.createElement("div");
      actions.append(rowButton("继续填写", description, () => { openRequest += 1; open(row); }),
        rowButton("删除草稿", description, () => {
          if (window.confirm(`删除这份旧草稿？\n${description}`)) forgetLegacy(row.id);
        }));
      item.append(text, actions);
      return item;
    }));
    section.hidden = legacy.length === 0;
  }

  /** 点编辑才查完整表单，迟到的结果不能打断另一次打开操作。 */
  async function edit(row: ManualListItem, trigger: HTMLButtonElement): Promise<void> {
    const request = ++openRequest;
    trigger.disabled = true;
    try {
      const current = await api<ManualTraining>(`${manualPath}/${row.activity_id}`);
      if (request === openRequest && trigger.isConnected) open(current);
    } catch (error) {
      if (request !== openRequest) return;
      const message = requestMessage(error, "无法读取手动训练，请重试。");
      notifyChange(message);
    } finally {
      trigger.disabled = false;
    }
  }

  /** 删除页面上看到的版本。超时重试复用提交编号，有冲突时刷新列表。 */
  async function remove(row: ManualListItem, label: string, trigger: HTMLButtonElement): Promise<void> {
    if (!window.confirm(`删除这堂手动记录？\n${label}`)) return;
    const operation = `${row.activity_id}/${row.version}`;
    const key = removalKeys.get(operation) ?? crypto.randomUUID();
    removalKeys.set(operation, key);
    trigger.disabled = true;
    try {
      await api(`${manualPath}/${row.activity_id}?version=${row.version}`, {
        method: "DELETE", headers: { "Idempotency-Key": key },
      });
      removalKeys.delete(operation);
      addTrainingButton.focus();
      notifyChange("已删除手动记录。");
    } catch (error) {
      const notice = requestMessage(error, "目前无法确认是否删除成功，请重试。");
      if (error instanceof ApiError && (error.status === 409 || error.status === 404)) {
        removalKeys.delete(operation);
        notifyChange(notice);
      } else feedback.textContent = notice;
    } finally {
      trigger.disabled = false;
    }
  }

  /** 为统一列表中的手动记录提供操作，不含高驰分圈和归课入口。 */
  function actions(row: ManualListItem): HTMLElement {
    const label = manualDescription({ day: row.local_date, kind: row.kind, distance: row.distance_m });
    const controls = document.createElement("div");
    controls.className = "activity-actions manual-row-actions";
    const editButton = rowButton("查看或编辑", label, () => void edit(row, editButton));
    editButton.setAttribute("aria-haspopup", "dialog");
    editButton.setAttribute("aria-controls", "intake-dialog");
    const removeButton = rowButton("删除", label, () => void remove(row, label, removeButton));
    controls.append(editButton, removeButton);
    return controls;
  }

  /** 等服务器确认保存，再从统一列表读回这堂训练。 */
  async function save(id: string, key: string, body: string, isNew: boolean): Promise<void> {
    try {
      await sendTraining(`${manualPath}/${id}`, key, body);
    } catch (error) {
      if (error instanceof ApiError && (error.status === 409 || error.status === 404)) notifyChange("");
      throw error;
    }
    forgetLegacy(id);
    notifyChange("训练已保存。", isNew);
  }

  addTrainingButton.addEventListener("click", () => { openRequest += 1; open(); });
  // 换运动后重新填写对应距离，其他已选训练内容仍可继续编辑。
  sport.addEventListener("change", () => {
    distance.value = "";
    updateDistanceField();
    onSportChange(sport.value as ManualBasics["kind"]);
  });
  renderLegacy();
  return { actions, save, forgetLegacy };
}
