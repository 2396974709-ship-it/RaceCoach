/** 比赛目标编辑器。每场比赛独立填写，提交时按同日先后顺序一起保存。 */
import { api, ApiError, requestMessage } from "./api.js";

export const path = "/api/v1/race-goals";
export const stages = { single: "单场", heat: "预赛", semifinal: "半决赛", final: "决赛" };
export const statuses = { scheduled: "确认参赛", pending_qualification: "待晋级", completed: "已完成", withdrawn: "已退出" };

/** 已登记的比赛。开跑时间为档案所在地的时分，目标用时为毫秒。 */
export interface Entry {
  id: string;
  event_m: number;
  stage: keyof typeof stages;
  status: keyof typeof statuses;
  local_date: string;
  local_start_time: string | null;
  target_time_ms: number | null;
}

/** 主项只保存一个，其余未退出的项目都属于兼项。 */
export interface Goal {
  id: string;
  version: number;
  primary_event_m: number;
  entries: Entry[];
  next_date: string | null;
  overlap: boolean;
  active_revision_id: string | null;
}

/** 列表和编辑器共用后端支持的项目范围与档案日期。 */
export interface GoalList { today: string; timezone: string; events: number[]; goals: Goal[] }

const dialog = document.querySelector<HTMLDialogElement>("#goal-dialog")!;
const form = document.querySelector<HTMLFormElement>("#goal-form")!;
const list = document.getElementById("goal-entries")!;
const template = document.querySelector<HTMLTemplateElement>("#goal-entry")!;
const primary = document.querySelector<HTMLSelectElement>("#primary-event")!;
const save = document.querySelector<HTMLButtonElement>("#goal-save")!;
const reload = document.getElementById("goal-reload")!;
const error = document.getElementById("goal-error")!;
const withdraw = document.getElementById("goal-withdraw")!;
let busy = false;

/** 仅从对应比赛内取字段，避免同名控件读取到另一场的值。 */
function field(row: Element, name: string): HTMLInputElement | HTMLSelectElement {
  return row.querySelector<HTMLInputElement | HTMLSelectElement>(`[name="${name}"]`)!;
}

/** 未填目标成绩时传空值，不能把 0 秒当成实际目标。 */
function collect(row: HTMLElement, index: number) {
  const minutes = field(row, "minutes").value;
  const seconds = field(row, "seconds").value;
  const ms = minutes || seconds ? Number(minutes) * 60000 + Math.round(Number(seconds) * 1000) : null;
  if (ms === 0) throw new Error(`第 ${index + 1} 场的目标成绩应大于零，不确定可以留空。`);
  return { id: row.dataset.id, event_m: Number(field(row, "event").value),
    stage: field(row, "stage").value, status: field(row, "status").value,
    local_date: field(row, "date").value, local_start_time: field(row, "clock").value || null, target_time_ms: ms };
}

/** 调整状态选项。已完成的原记录不可修改，尚未确定的后续轮次可在晋级后确认。 */
function updateStatus(row: HTMLElement, value: string): void {
  const stage = field(row, "stage").value;
  const select = row.querySelector<HTMLSelectElement>('[name="status"]')!;
  select.replaceChildren();
  for (const [key, label] of Object.entries(statuses)) {
    if (key === "withdrawn" && !row.dataset.id) continue;
    if (key === "pending_qualification" && !["semifinal", "final"].includes(stage)) continue;
    select.add(new Option(label, key, false, key === value));
  }
}

/** 同一项目多轮只列一次。兼项须明确选择，退出后清除已无效的主项。 */
function refreshOptions(): void {
  const rows = Array.from(list.querySelectorAll<HTMLElement>(".race-editor"));
  const events = new Set<string>();
  let canWithdraw = false;
  rows.forEach((row, index) => {
    const status = field(row, "status").value;
    const event = field(row, "event").value;
    if (event && status !== "withdrawn") events.add(event);
    if (row.dataset.id && status !== "completed" && status !== "withdrawn") canWithdraw = true;
    row.classList.toggle("is-withdrawn", status === "withdrawn");
    row.querySelector("strong")!.textContent = `第 ${index + 1} 场`;
    for (const control of Array.from(row.querySelectorAll<HTMLInputElement | HTMLSelectElement>("input, select"))) {
      control.disabled = row.dataset.locked === "true" || (status === "withdrawn" && control.name !== "status");
    }
    row.querySelector<HTMLButtonElement>('[data-action="up"]')!.disabled = !index || rows[index-1].dataset.locked === "true";
    row.querySelector<HTMLButtonElement>('[data-action="down"]')!.disabled = index === rows.length-1 || rows[index+1].dataset.locked === "true";
    row.querySelector<HTMLElement>('[data-action="remove"]')!.hidden = !!row.dataset.id || rows.length === 1;
    row.querySelector<HTMLElement>("header div")!.hidden = rows.length === 1 || row.dataset.locked === "true";
  });
  const selected = primary.value;
  primary.replaceChildren(new Option("请选择主项", ""));
  for (const m of events) primary.add(new Option(m + " 米", m, false, selected === m));
  primary.required = events.size > 1;
  document.getElementById("goal-primary")!.hidden = !primary.required;
  if (!primary.required) primary.value = "";
  withdraw.hidden = !canWithdraw;
}

/** 从模板创建一场比赛，原编号始终随对应控件移动。 */
function appendEntry(events: number[], entry?: Entry): HTMLElement {
  const row = template.content.firstElementChild!.cloneNode(true) as HTMLElement;
  const event = row.querySelector<HTMLSelectElement>('[name="event"]')!;
  const stage = row.querySelector<HTMLSelectElement>('[name="stage"]')!;
  if (entry) row.dataset.id = entry.id;
  row.dataset.locked = String(entry?.status === "completed");
  event.add(new Option("请选择", ""));
  for (const m of events) event.add(new Option(m + " 米", String(m), false, entry?.event_m === m));
  for (const [key, label] of Object.entries(stages)) stage.add(new Option(label, key, false, entry?.stage === key));
  field(row, "date").value = entry?.local_date ?? "";
  field(row, "clock").value = entry?.local_start_time ?? "";
  if (entry?.target_time_ms) {
    field(row, "minutes").value = String(Math.floor(entry.target_time_ms / 60000));
    field(row, "seconds").value = String(entry.target_time_ms % 60000 / 1000);
  }
  updateStatus(row, entry?.status ?? "scheduled");
  stage.onchange = () => updateStatus(row, field(row, "status").value);
  list.append(row);
  return row;
}

/** 打开目标。每次重新构建编辑内容，取消时不会更改列表中的原始数据。 */
export function editGoal(data: GoalList, refresh: (saved: boolean) => void, goal?: Goal): void {
  let pending: { key: string; body: string } | undefined;
  error.textContent = "";
  reload.hidden = true;
  save.disabled = false;
  document.getElementById("goal-title")!.textContent = goal ? "编辑比赛目标" : "新建比赛目标";
  document.getElementById("goal-help")!.textContent =
    `按 ${data.timezone} 当地时间填写。同日比赛用 ↑ ↓ 排序。` +
    (goal?.entries.some(e => e.status === "pending_qualification")
      ? "晋级后改为「确认参赛」，未晋级选「已退出」。" : "还不确定能否参加下一轮？请选择「待晋级」。");
  list.replaceChildren();
  if (goal) goal.entries.forEach(entry => appendEntry(data.events, entry));
  else appendEntry(data.events);
  primary.value = "";
  refreshOptions();
  if (goal && primary.required) primary.value = String(goal.primary_event_m);
  document.getElementById("entry-add")!.onclick = () => {
    const row = appendEntry(data.events);
    refreshOptions();
    field(row, "event").focus();
    row.scrollIntoView({ block: "nearest" });
  };
  withdraw.onclick = () => {
    if (!confirm("将退出所有未完成的比赛，并移除本次新加的场次。保存后生效，确定继续吗？")) return;
    for (const row of Array.from(list.querySelectorAll<HTMLElement>(".race-editor"))) {
      if (!row.dataset.id) row.remove();
      else if (row.dataset.locked !== "true") field(row, "status").value = "withdrawn";
    }
    refreshOptions();
    error.textContent = "未完成的比赛已选为退出。点击保存生效，取消可放弃修改。";
  };
  reload.onclick = () => { dialog.close(); refresh(false); };
  form.onsubmit = async event => {
    event.preventDefault();
    if (busy || !reload.hidden) return;
    try {
      const entries = Array.from(list.querySelectorAll<HTMLElement>(".race-editor"), collect);
      const completed = entries.some(e => e.status === "completed" &&
        goal?.entries.find(old => old.id === e.id)?.status !== "completed");
      if (completed && !confirm("保存后，已完成的比赛将锁定，不能再修改。确认保存吗？")) return;
      const body = JSON.stringify({ version: goal?.version, entries, primary_event_m: Number(primary.value) || null });
      // 同样的表单在超时后复用编号，服务端已成功时直接返回原结果。
      if (pending?.body !== body) pending = { body, key: crypto.randomUUID() };
      busy = form.inert = true;
      error.textContent = "正在保存…";
      await api(goal ? path + "/" + encodeURIComponent(goal.id) : path, {
        method: goal ? "PATCH" : "POST", body,
        headers: { "Content-Type": "application/json", "Idempotency-Key": pending.key },
      });
      dialog.close();
      refresh(true);
    } catch (reason) {
      error.textContent = requestMessage(reason, reason instanceof Error && !busy ? reason.message : "保存结果未知，可再次保存重试。");
      if (reason instanceof ApiError && (reason.status === 404 || reason.status === 409)) {
        reload.hidden = false;
        save.disabled = true;
      }
    } finally {
      busy = form.inert = false;
    }
  };
  dialog.showModal();
  document.getElementById("goal-editor")!.scrollTop = 0;
}

// 移动整行控件，保留其它比赛尚未保存的输入和编号。
list.onclick = event => {
  const button = (event.target as HTMLElement).closest<HTMLButtonElement>("button[data-action]");
  if (!button) return;
  const row = button.closest<HTMLElement>(".race-editor")!;
  if (button.dataset.action === "remove") row.remove();
  else if (button.dataset.action === "up") row.previousElementSibling?.before(row);
  else row.nextElementSibling?.after(row);
  refreshOptions();
};
// 只在项目或状态变化时重建主项选项，输入时间和成绩时保留光标与焦点。
list.onchange = event => {
  if (event.target instanceof HTMLSelectElement) refreshOptions();
  if (reload.hidden) error.textContent = "";
};
document.getElementById("goal-close")!.onclick = () => dialog.close();
dialog.oncancel = event => { if (busy) event.preventDefault(); };
window.addEventListener("hashchange", () => { if (!busy && dialog.open) dialog.close(); });
