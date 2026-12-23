/** 比赛目标页。按下一场日期排序，将已结束、全部退出的目标收在历史区。 */
import { api, requestMessage } from "./api.js";
import { editGoal, path, stages, statuses, type Entry, type Goal, type GoalList } from "./goal_form.js";
import { preparePlan } from "./training_plan.js";
import { elapsed } from "./race_time.js";

const content = document.getElementById("goals-content")!;
const status = document.getElementById("goals-status")!;
const retry = document.getElementById("goals-retry")!;
const create = document.querySelector<HTMLButtonElement>("#goal-add")!;
const history = document.querySelector<HTMLDetailsElement>("#goals-history")!;
let request = 0;

/** 对档案本地日历做整天差，不用浏览器当前时刻或设备时区。 */
function countdown(day: string, today: string): string {
  const days = (Date.parse(day) - Date.parse(today)) / 86400000;
  if (days < 0) return "请核对参赛结果";
  return days ? `距下一场 ${days} 天` : "今天比赛";
}

/** 将后端返回的纯文本放入节点，避免把外部值解释成 HTML。 */
function text(tag: string, value: string, className = ""): HTMLElement {
  const node = document.createElement(tag);
  node.textContent = value;
  node.className = className;
  return node;
}

/** 同一天的场次沿用数据库保存的顺序。目标成绩与比赛开始时刻分开展示。 */
function raceLine(entry: Entry, today: string): HTMLElement {
  const row = document.createElement("li");
  row.className = "race-line " + entry.status;
  const past = entry.local_date < today && !["completed", "withdrawn"].includes(entry.status);
  row.append(text("time", entry.local_date), text("span", entry.local_start_time || "时间待定"),
    text("strong", `${entry.event_m} 米 · ${stages[entry.stage]}`),
    text("span", entry.target_time_ms ? "目标 " + elapsed(entry.target_time_ms) : "未设目标成绩"),
    text("span", past ? "待核对" : statuses[entry.status], "race-badge"));
  return row;
}

/** 一个目标只显示一个主项。全部退出时只保留项目名称，允许恢复登记。 */
function card(goal: Goal, data: GoalList): HTMLElement {
  const section = document.createElement("section");
  section.className = "athlete-card goal-card";
  const header = document.createElement("header");
  const events = new Set(goal.entries.filter(e => e.status !== "withdrawn").map(e => e.event_m));
  const extra = [...events].filter(m => m !== goal.primary_event_m);
  const title = events.size ? `${goal.primary_event_m} 米${extra.length ? " 主项" : ""}` : "已取消参赛";
  const meta = document.createElement("div");
  meta.append(text("h2", title));
  if (extra.length) meta.append(text("p", "兼项 " + extra.join(" 米、") + " 米"));
  header.append(meta);
  if (goal.next_date) header.append(text("span", countdown(goal.next_date, data.today), "race-countdown"));
  if (goal.entries.some(e => e.status !== "completed")) {
    const edit = document.createElement("button");
    edit.className = "control-button";
    edit.textContent = "编辑";
    edit.onclick = () => editGoal(data, showGoals, goal);
    header.append(edit);
  }
  const rows = document.createElement("ol");
  for (const entry of goal.entries) rows.append(raceLine(entry, data.today));
  section.append(header, rows);
  if (goal.overlap) section.append(text("p", "日期与其他目标重叠。如果是不同赛事，可以分开保留。", "goal-warning"));
  if (goal.active_revision_id) section.append(text("p", "修改比赛安排后，原训练计划需要重新核对。"));
  return section;
}

/** 保存后读取数据库实际版本。旧请求即使迟到也不会覆盖当前内容。 */
export async function showGoals(saved = false): Promise<void> {
  const seq = ++request;
  status.textContent = "正在读取比赛目标…";
  retry.hidden = create.disabled = content.inert = true;
  if (!saved) content.hidden = true;
  try {
    const data = await api<GoalList>(path);
    if (seq !== request) return;
    const current = data.goals.filter(g => g.next_date).sort((a, b) => a.next_date!.localeCompare(b.next_date!));
    preparePlan(current, data.today);
    const past = data.goals.filter(g => !g.next_date).reverse();
    document.getElementById("goals-current")!.replaceChildren(...current.map(g => card(g, data)));
    document.getElementById("goals-past")!.replaceChildren(...past.map(g => card(g, data)));
    history.hidden = !past.length;
    if (!current.length) history.open = true;
    document.getElementById("goals-empty")!.hidden = !!data.goals.length;
    create.hidden = !data.goals.length;
    create.onclick = document.getElementById("goal-first")!.onclick = () => editGoal(data, showGoals);
    content.hidden = create.disabled = content.inert = false;
    status.textContent = saved ? "比赛目标已保存。" : "";
  } catch (error) {
    if (seq !== request) return;
    content.hidden = true;
    status.textContent = (saved ? "目标已保存。" : "") + requestMessage(error, "暂时无法读取比赛目标。");
    retry.hidden = false;
  }
}

retry.onclick = () => void showGoals();
