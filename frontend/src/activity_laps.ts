/** 在单条高驰活动的弹窗中，按原顺序查看本机已同步的分圈。 */

import { api, corosActivityPath } from "./api.js";
import type { ActivityLaps, IntakeLap } from "./intake_data.js";

const dialog = document.querySelector<HTMLDialogElement>("#activity-laps-dialog")!;
const activityContext = document.querySelector<HTMLElement>("#activity-laps-context")!;
const status = document.querySelector<HTMLElement>("#activity-laps-status")!;
const retry = document.querySelector<HTMLButtonElement>("#activity-laps-retry")!;
const content = document.querySelector<HTMLDivElement>("#activity-laps-content")!;
let requestNumber = 0;

/** 将毫秒显示成分:秒，保留已记录的小数精度。 */
function lapTime(milliseconds: number | null | undefined): string {
  if (milliseconds == null) return "—";
  const minutes = Math.floor(milliseconds / 60_000);
  const seconds = String(Math.floor(milliseconds / 1000) % 60).padStart(2, "0");
  const fraction = String(milliseconds % 1000).padStart(3, "0").replace(/0+$/, "");
  return fraction ? `${minutes}:${seconds}.${fraction}` : `${minutes}:${seconds}`;
}

/** 显示来源圈号和设备数值。旧记录无高驰圈号时，按保存顺序编号。 */
function lapTable(laps: IntakeLap[]): HTMLTableElement {
  const table = document.createElement("table");
  table.setAttribute("aria-label", "高驰原始分圈");
  const showPace = laps.some(lap => lap.average_pace_ms_per_km != null);
  const showHeartRate = laps.some(lap => lap.average_heart_rate_bpm != null);
  const headings = ["圈号", "距离（米）", "用时"];
  if (showPace) headings.push("配速（每公里）");
  if (showHeartRate) headings.push("平均心率");
  const header = table.createTHead().insertRow();
  for (const title of headings) {
    const cell = document.createElement("th");
    cell.scope = "col";
    cell.textContent = title;
    header.append(cell);
  }
  const body = table.createTBody();
  for (const [index, lap] of laps.entries()) {
    const row = body.insertRow();
    const lapIndex = /^coros-\d+-(\d+)$/.exec(lap.segment_id)?.[1];
    row.insertCell().textContent = lapIndex ?? String(index + 1);
    row.insertCell().textContent = lap.distance_m?.toString() ?? "—";
    row.insertCell().textContent = lapTime(lap.duration_ms);
    if (showPace) row.insertCell().textContent = lapTime(lap.average_pace_ms_per_km);
    if (showHeartRate) row.insertCell().textContent = lap.average_heart_rate_bpm?.toString() ?? "—";
  }
  return table;
}

/** 显示的一套可切换。只有 RaceCoach 的首选信息可用，不能用它推定高驰 App 的默认值。 */
function renderLaps(groups: IntakeLap[][], preferred: IntakeLap[]): void {
  const viewport = document.createElement("div");
  viewport.className = "activity-lap-table";
  viewport.tabIndex = 0;
  viewport.setAttribute("role", "region");
  viewport.setAttribute("aria-label", "分圈表");
  const preferredIndex = groups.findIndex(group => group[0].segment_id === preferred[0]?.segment_id);
  const mostLaps = groups.reduce((best, group, index) => group.length > groups[best].length ? index : best, 0);
  // 优先沿用本机已选出的方案。缺少首选时，打开圈数最多的一套供查看。
  const initial = preferredIndex >= 0 ? preferredIndex : mostLaps;
  viewport.append(lapTable(groups[initial]));
  if (groups.length > 1) {
    const controls = document.createElement("div");
    controls.className = "lap-options";
    const label = document.createElement("label");
    const menu = document.createElement("select");
    groups.forEach((group, index) => {
      const hint = index === initial ? "（RaceCoach 默认）" : "";
      menu.add(new Option(`方案 ${index + 1} · ${group.length} 圈${hint}`, String(index)));
    });
    menu.value = String(initial);
    menu.addEventListener("change", () => {
      viewport.replaceChildren(lapTable(groups[Number(menu.value)]));
      viewport.scrollTop = 0;
    });
    label.append("分圈方案", menu);
    const note = document.createElement("p");
    note.className = "intake-note";
    note.textContent = "当前同步记录未标明高驰 App 的默认方案。";
    controls.append(label, note);
    content.append(controls);
  }
  content.append(viewport);
}

/** 读一条活动的本机分圈。用户关闭或切到别的活动时，丢弃迟到的结果。 */
async function loadLaps(activityId: string): Promise<void> {
  const request = ++requestNumber;
  status.textContent = "正在读取分圈…";
  retry.hidden = true;
  content.replaceChildren();
  try {
    const data = await api<ActivityLaps>(corosActivityPath(activityId));
    if (request !== requestNumber || !dialog.open) return;
    const groups = data.lap_groups.length ? data.lap_groups : data.segments.length ? [data.segments] : [];
    if (groups.length) renderLaps(groups, data.segments);
    status.textContent = groups.length ? "" : "本机暂无这条活动的高驰分圈。";
  } catch {
    if (request !== requestNumber || !dialog.open) return;
    status.textContent = "暂时无法读取分圈。";
    retry.hidden = false;
  }
}

/** 活动按钮打开同一个弹窗，标题标清正在看的日期和活动。 */
export function activityLapsButton(activityId: string, description: string): HTMLButtonElement {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "control-button";
  button.textContent = "查看分圈";
  button.setAttribute("aria-haspopup", "dialog");
  button.setAttribute("aria-controls", dialog.id);
  button.addEventListener("click", () => {
    if (dialog.open) return;
    activityContext.textContent = description;
    retry.onclick = () => void loadLaps(activityId);
    dialog.showModal();
    void loadLaps(activityId);
  });
  return button;
}
