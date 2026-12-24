/** 备赛计划预览。单次确认只发一次生成请求，切换比赛时丢弃过期响应。 */
import { api, ApiError, requestMessage } from "./api.js";
import { path, type Goal } from "./goal_form.js";
import { renderSchedule, renderUnfinished, type Schedule, type Unfinished } from "./plan_view.js";

const panel = document.getElementById("plan-panel")!;
const select = document.querySelector<HTMLSelectElement>("#plan-focus")!;
const button = document.querySelector<HTMLButtonElement>("#plan-start")!;
const dialog = document.querySelector<HTMLDialogElement>("#plan-confirm")!;
const status = document.getElementById("plan-status")!;
const result = document.getElementById("plan-result")!;
let version = "";
let pending = false;
let revision = 0;
let confirmedRevision = -1;
let uncertainToken = "";
let goals: Goal[] = [];

/** 切换重点比赛时清除旧结果，避免把另一份计划误当成本次结果。 */
function reset(loadSaved = true): void {
  revision++;
  result.replaceChildren();
  delete result.dataset.state;
  delete result.dataset.resume;
  result.hidden = true;
  status.textContent = "";
  button.textContent = "生成训练计划";
  button.disabled = !select.value || pending;
  if (loadSaved && !button.disabled) void restore(revision);
}

/** 生成、刷新和恢复共用同一结果入口。缺少逐日内容的旧接口仍只展示进度。 */
function display(data: Schedule | Unfinished): void {
  if ("sessions" in data) renderSchedule(result, data, goals);
  else renderUnfinished(result, data);
  result.dataset.state = data.status;
  result.dataset.resume = String("resumable" in data && data.resumable === true);
  result.hidden = false;
}

/** 根据当前结果决定下一次确认是续跑还是新建计划。 */
function actionLabel(): string {
  if (result.hidden) return "重试";
  if (result.dataset.resume === "true") return "继续复核";
  return result.dataset.state === "incomplete" ? "继续生成" : "重新生成";
}

/** 恢复只读结果。切换目标或开始生成时旧响应失效，绝不自动调用模型。 */
async function restore(snapshot: number): Promise<void> {
  try {
    const saved = await api<Schedule | Unfinished | {status:"none"} | {status:"paused"; completed_weeks:number; pending_weeks?:number[]}>(
      path + "/schedule/saved?" + new URLSearchParams({focus: select.value}));
    if (snapshot !== revision || pending || saved.status === "none") return;
    if (saved.status === "paused") {
      button.textContent = "继续生成";
      // 跳过缺课周后，已完成周数不再表示连续排到第几周。
      const pending = saved.pending_weeks?.length ? "第 " + saved.pending_weeks.join("、") + " 周待补齐。" : "";
      status.textContent = "已保存进度，完成 " + saved.completed_weeks + " 周。" + pending + "确认后继续，输入变化时重新计算。";
      return;
    }
    display(saved);
    status.textContent = saved.status === "incomplete" ? "已恢复排课预览，可继续生成。" : "已从本机读取，尚未启用。";
    button.textContent = actionLabel();
  } catch {
    if (snapshot === revision && !pending) status.textContent = "暂时无法读取已保存的计划。";
  }
}

/** 目标或日期变更后废弃旧响应。相同目标下切换导航不重复提交付费请求。 */
export function preparePlan(current: Goal[], today: string): void {
  const key = JSON.stringify([today, current]);
  // 重新进入时从本机核对账号、日期和输入，避免展示已经过期的计划。
  if (version === key) {
    if (!pending && current.length) reset();
    return;
  }
  version = key;
  goals = current;
  panel.hidden = !current.length;
  document.getElementById("plan-choice")!.hidden = current.length < 2;
  // 最近一场可能是兼项。按同一场比赛取日期和项目，另列主项，避免显示错误赛历。
  const choices = current.map(g => {
    const next = g.entries.filter(e => e.local_date === g.next_date &&
      (e.status === "scheduled" || e.status === "pending_qualification"));
    const events = [...new Set(next.map(e => e.event_m))];
    const primary = events.length === 1 && events[0] === g.primary_event_m ? "" : " · 主项 " + g.primary_event_m + " 米";
    return new Option(g.next_date + (events.length ? " · " + events.join(" / ") + " 米" : "") + primary, g.id);
  });
  if (current.length > 1) choices.unshift(new Option("选择重点比赛", ""));
  select.replaceChildren(...choices);
  document.getElementById("plan-description")!.textContent = current.length === 1
    ? choices[0].text + "　根据近期训练和比赛日期安排每日课程。"
    : "全部 " + current.length + " 个目标共用一份课表，优先安排重点比赛。";
  reset();
  if (pending) status.textContent = "比赛目标已更新，正在等待旧请求结束。";
}

select.onchange = () => reset();

/** 只展示后端报告的阶段。临时读不到进度时继续等待原请求。 */
async function poll(token: string, signal: AbortSignal, snapshot: number, seenWeek = 0): Promise<void> {
  const stages: Record<string, string> = {
    select: "选择关键训练", recent: "分析近期训练", assess: "评估备赛情况", outline: "制定训练阶段",
    weekly_plan: "规划每周负荷", cycle_check: "核对全周期负荷", daily_plan: "安排每日训练", fix_fields: "核对课程细节",
    review_overview: "复核整体安排", review_sessions: "复核具体课程", amend: "修正训练安排"
  };
  try {
    const progress = await api<{stage?: string; week?: number}>(path + "/schedule/progress/" + token,
      { signal: AbortSignal.any([signal, AbortSignal.timeout(5000)]) });
    if (!signal.aborted && revision === snapshot && progress.stage) {
      status.textContent = "正在" + (stages[progress.stage] || "生成计划") +
        (progress.week ? " · 第 " + progress.week + " 周起" : "") + "，请勿刷新页面。";
      // 每次换周只读一次本机进度。完整草稿优先，迟到的响应不能覆盖新结果。
      if (progress.stage === "daily_plan" && progress.week && progress.week > Math.max(1, seenWeek)) {
        const saved = await api<Unfinished | {status:"none"}>(
          path + "/schedule/saved?" + new URLSearchParams({focus: select.value}), {signal: AbortSignal.any([signal, AbortSignal.timeout(5000)])});
        if (!signal.aborted && revision === snapshot && saved.status === "incomplete") {
          seenWeek = progress.week;
          display(saved);
        }
      }
      if ((result.hidden || result.dataset.state === "incomplete") && ["review_overview", "review_sessions", "amend"].includes(progress.stage)) {
        const draft = await api<Schedule | {status:"none"}>(
          path + "/schedule/saved?" + new URLSearchParams({focus: select.value}),
          {signal: AbortSignal.any([signal, AbortSignal.timeout(5000)])});
        if (!signal.aborted && revision === snapshot && draft.status === "needs_review" && draft.resumable) {
          display(draft);
        }
      }
    }
  } catch { /* 进度不是生成结果，失败时只重试只读查询。 */ }
  if (!signal.aborted) window.setTimeout(() => { if (!signal.aborted) void poll(token, signal, snapshot, seenWeek); }, 3500);
}

/** 等待超时不等于服务端已停止。重新提交前只查询旧任务，无法确认时不发起付费请求。 */
async function previousFinished(): Promise<boolean> {
  if (!uncertainToken) return true;
  try {
    const previous = await api<{stage?:string}>(path + "/schedule/progress/" + uncertainToken);
    if (!previous.stage) {
      // 上次请求可能已经成功，只是浏览器没有收到响应。先取回结果，避免重复付费。
      const prior = await api<Schedule | Unfinished | {status:"none" | "paused"}>(
        path + "/schedule/saved?" + new URLSearchParams({focus: select.value}));
      uncertainToken = "";
      if (prior.status === "pass" || prior.status === "needs_review") {
        display(prior);
        status.textContent = "已取回本机保存的结果，未重复提交。";
        return false;
      }
      return true;
    }
    status.textContent = "上次请求仍在运行，未重复提交。请稍后再试。";
  } catch {
    status.textContent = "无法确认上次请求是否结束，未重复提交。请检查本机服务。";
  }
  return false;
}

/** 每次确认只提交一次。新请求开始即清除旧结果，包括旧的逐周切换控件。 */
async function generate(): Promise<void> {
  const token = crypto.randomUUID();
  const progress = new AbortController();
  reset(false);
  const snapshot = revision;
  pending = select.disabled = button.disabled = true;
  button.textContent = "生成中…";
  status.textContent = "正在读取档案和比赛目标，请勿刷新页面。";
  status.classList.add("working");
  result.hidden = true;
  try {
    if (!await previousFinished() || revision !== snapshot) return;
    const params = new URLSearchParams({ consent: "true", focus: select.value, token });
    uncertainToken = token;
    const response = api<Schedule | Unfinished>(path + "/schedule?" + params,
      {method: "POST", signal: AbortSignal.timeout(630000)});
    void poll(token, progress.signal, snapshot);
    const data = await response;
    uncertainToken = "";
    if (revision !== snapshot) return;
    progress.abort();
    display(data);
    status.textContent = data.status === "incomplete" ? "已保留进度，可继续生成。" : "已保存到本机，尚未启用。";
  } catch (error) {
    if (error instanceof ApiError) uncertainToken = "";
    if (revision !== snapshot) return;
    result.replaceChildren();
    // 超时或断线后只读已保存的摘要，不自动重复付费请求。
    if (uncertainToken || (error instanceof ApiError && (error.status || 0) >= 500)) {
      try {
        const saved = await api<Schedule | Unfinished | {status:"none"|"paused"}>(
          path + "/schedule/saved?" + new URLSearchParams({focus: select.value}), {signal: AbortSignal.timeout(5000)});
        if (revision !== snapshot) return;
        if ((saved.status === "incomplete" && saved.preview_weeks?.length) || saved.status === "needs_review" || saved.status === "pass") {
          display(saved);
          status.textContent = "已取回本机保存的排课结果，未重复提交。";
          return;
        }
      } catch { /* 保留原始请求的错误提示。 */ }
    }
    status.textContent = error instanceof ApiError && [404,405].includes(error.status || 0)
      ? "本机服务尚未更新，请重启 RaceCoach 后刷新页面。"
      : requestMessage(error, uncertainToken
          ? "未收到结果，服务端可能仍在运行。没有自动重试，再次提交前会先检查进度。"
          : "无法显示本次结果，请刷新页面并检查服务版本。");
  } finally {
    progress.abort();
    status.classList.remove("working");
    pending = select.disabled = false;
    button.disabled = !select.value;
    if (revision !== snapshot) { reset(); return; }
    result.hidden = !result.childElementCount;
    button.textContent = actionLabel();
  }
}

/** 确认框明确说明本次使用的比赛和数据范围，关闭或按 Esc 均不发请求。 */
function confirmPlan(): void {
  if (pending || !select.value) return;
  document.getElementById("plan-summary")!.textContent = "下场比赛 · " + select.selectedOptions[0].text;
  const reviewing = result.dataset.resume === "true";
  document.getElementById("plan-confirm-title")!.textContent = reviewing ? "继续复核训练草稿" : "生成训练计划";
  document.getElementById("plan-accept")!.textContent = reviewing ? "确认继续复核" : "确认生成";
  confirmedRevision = revision;
  dialog.returnValue = "";
  dialog.showModal();
}
button.onclick = confirmPlan;
dialog.onclose = () => { if (dialog.returnValue === "generate" && confirmedRevision === revision && !pending && select.value) void generate(); };
