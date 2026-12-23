/** 进入训练问答时加载会话，提交用户文字并在聊天中展示本机任务结果。 */

import { ApiError, api, requestMessage } from "./api.js";

/** 后端已核准公开的引用。原文片段可能因权限而为空。 */
interface Citation {
  number?: number;
  title: string;
  locator: string;
  heading?: string;
  excerpt?: string | null;
  kind?: "source" | "ocr";
}

/** 问答任务的公开结果。报告沿用任务设计，出处和模型说明由后端提供。 */
interface ChatResult {
  final_report?: { summary?: string; missing?: string[] };
  citations?: Citation[];
  choices?: { activity_id: string; label: string }[];
  analysis_model?: string;
  consent?: string;
  fields?: string;
  safety_question?: boolean;
  observations?: { day: string; items: string[] };
  choice_page?: number;
  choice_pages?: number;
  model_notice?: string;
}

/** 后台任务状态与可供用户查看的最终结果。 */
interface ChatJob {
  /** 摘要也会推进会话版本。若其他页面已有新消息，后端不下发可用于删除的版本。 */
  conversation_version?: number | null;
  state: "queued" | "running" | "succeeded" | "failed" | "canceled";
  stage?: keyof typeof chatStages;
  result?: ChatResult | null;
}

/** 一条提问对应的回复区域和提交编号。已接受的请求还带后台任务编号。 */
interface Turn {
  text: string;
  reply: HTMLElement;
  key: string;
  jobId?: string;
  hasAnswer?: boolean;
  consent?: string | null;
  localOnly?: boolean;
  selection?: { previous_job_id: string; activity_id?: string; safety_answer?: string };
}

const coachPage = document.querySelector<HTMLElement>("#coach-page")!;
const frame = document.querySelector<HTMLElement>("#coach-frame")!;
const scroll = document.querySelector<HTMLElement>("#coach-scroll")!;
const messages = document.querySelector<HTMLOListElement>("#coach-messages")!;
const form = document.querySelector<HTMLFormElement>("#coach-form")!;
const input = document.querySelector<HTMLTextAreaElement>("#coach-input")!;
const send = document.querySelector<HTMLButtonElement>("#coach-send")!;
const chatPath = "/api/v1/chat";
// 只显示对应后台步骤的固定提示，不渲染接口发来的任意处理中正文。
const chatStages = {
  queued: "正在等待处理…",
  routing: "正在理解问题…",
  selecting: "正在本机查找可选训练…",
  retrieving: "正在查资料…",
  answering: "正在整理回答…",
  verifying: "正在核对出处…",
};
let busy = false;

/** 页面显示的接收方与后端校验值必须成对使用。 */
interface ChatSettings {
  recipient: string;
  fields: string;
  consent: string | null;
  safety_state: "clear" | "paused";
  epoch: number;
}

const notice = document.querySelector<HTMLElement>("#coach-notice")!;
const safetyButton = document.querySelector<HTMLButtonElement>("#coach-safety")!;
const localButton = document.querySelector<HTMLButtonElement>("#coach-local")!;
let settings: ChatSettings | undefined;
let localOnly = false;
let changingSafety = false;
let settingsRequest = 0;
let settingsError = "";

/** 发送原话与选课分别告知，拒绝外发时允许只搜索本机原文。 */
function showPolicy(): void {
  const paused = settings?.safety_state === "paused";
  safetyButton.disabled = changingSafety;
  safetyButton.textContent = !settings ? "重试连接" : paused ? "解除暂停" : "暂停建议";
  localButton.hidden = !settings?.consent || paused;
  localButton.textContent = localOnly ? "使用模型" : "只查本机";
  if (!settings) notice.textContent = settingsError || "正在连接问答服务…";
  else if (paused) notice.textContent = "训练建议已暂停。解除后请重新提问。";
  else if (localOnly || !settings.consent) notice.textContent = "仅搜索本机资料，不发送给模型。";
  else notice.textContent = `发送即同意将${settings.fields}交给 ${settings.recipient} 处理。`;
  // 未读到设置时，不能把服务故障显示成“只查本机”。
  const hint = document.querySelector<HTMLElement>("#coach-keys")!;
  hint.hidden = !settings || paused;
  hint.textContent = localOnly || !settings?.consent
    ? "本机搜索不参考上文，请写完整问题。" : "同一对话可接着问。换话题可点「新对话」。";
  updateComposer();
}

/** 刷新状态时忽略较早请求的迟到响应，防止恢复旧授权。 */
async function loadSettings(): Promise<void> {
  const request = ++settingsRequest;
  try {
    const current = await api<ChatSettings>(chatPath + "/settings");
    if (request !== settingsRequest) return;
    settings = current;
    settingsError = "";
  } catch (error) {
    if (request !== settingsRequest) return;
    settings = undefined;
    // 服务仍在运行但缺少接口时，重复刷新网页无法加载新的后端代码。
    if (error instanceof ApiError && error.status === 404) {
      settingsError = "当前服务缺少问答接口，无法发送。请重启 RaceCoach 后重试。";
    } else if (error instanceof ApiError && error.status === 503) {
      settingsError = "暂时无法读取本机数据库，无法发送。请检查 MySQL 后重试。";
    } else {
      settingsError = "问答服务连接失败，无法发送。请检查 RaceCoach 是否已启动。";
    }
  }
  showPolicy();
}

/** 暂停可打断当前任务。解除必须用户本人再次确认，结果不明时重新读状态。 */
async function changeSafety(): Promise<void> {
  if (!settings) {
    await loadSettings();
    // 重连后同时恢复历史列表，保留输入框中尚未发送的问题。
    if (settings) await listChats().catch(() => { initialized = false; });
    return;
  }
  const resume = settings.safety_state === "paused";
  if (changingSafety || (resume && !window.confirm("确认解除暂停并恢复训练建议？"))) return;
  changingSafety = true;
  showPolicy();
  try {
    await api("/api/v1/safety/" + (resume ? "resume" : "pause"), {
      method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": crypto.randomUUID() },
      body: JSON.stringify({ epoch: settings.epoch }),
    });
  } catch (error) {
    window.alert(requestMessage(error, "操作结果未确认，请查看最新状态。"));
  } finally {
    changingSafety = false;
    await loadSettings();
  }
}

/** 仅进入问答页时读取授权设置，保留正在编辑的草稿和已加载的会话。 */
export function showChat(): void {
  void loadSettings();
  if (!initialized) {
    initialized = true;
    void manageChat(remembered());
  }
  updateComposer();
}

/** 调整输入框高度和发送状态。等待后台时仍可编辑下一条草稿。 */
function updateComposer(): void {
  input.style.height = "auto";
  input.style.height = `${input.scrollHeight}px`;
  historyList.disabled = newChat.disabled = earlier.disabled = busy || loading;
  removeChat.disabled = busy || loading || !active;
  const locked = loading || busy || changingSafety || settings?.safety_state !== "clear";
  send.disabled = locked || !!messages.querySelector(".coach-choice") || !input.value.trim();
  localButton.disabled = busy;
  messages.querySelectorAll<HTMLButtonElement>(".coach-retry, .coach-choice").forEach(button => {
    button.disabled = locked || (localOnly && button.classList.contains("coach-choice"));
  });
}

/** 聊天内容按纯文本写入，保留换行并避免把问题或原文当作 HTML 执行。 */
function paragraph(text: string, className = "coach-copy"): HTMLParagraphElement {
  const element = document.createElement("p");
  element.className = className;
  element.textContent = text;
  return element;
}

/** 加入一条消息并返回其正文区域，后端有结果时只更新对应回复。 */
function addMessage(role: "user" | "coach", text?: string): HTMLElement {
  const row = document.createElement("li");
  row.className = `coach-message coach-message--${role}`;
  row.append(paragraph(role === "user" ? "你" : "RaceCoach", "coach-speaker"));
  const body = document.createElement("div");
  body.className = "coach-message-body";
  if (text) body.append(paragraph(text));
  row.append(body);
  messages.append(row);
  frame.dataset.hasMessages = "true";
  return body;
}

/** 展开出处时显示该片段的公开原文，避免长引用打断阅读。 */
function citationItem(source: Citation): HTMLElement {
  const name = source.number ? `[${source.number}] ${source.title}` : source.title;
  const note = source.kind === "ocr" ? "扫描识别，数字请对照书页" : "";
  const title = [name, source.locator, source.heading, note].filter(Boolean).join(" · ");
  if (typeof source.excerpt !== "string" || !source.excerpt.trim()) return paragraph(title, "coach-source-title");
  const details = document.createElement("details");
  const heading = document.createElement("summary");
  heading.textContent = title;
  details.append(heading, paragraph(source.excerpt));
  return details;
}

/** 翻页只读取同一个任务已经筛出的选项。查询失败时仍可选择当前页。 */
async function changePage(turn: Turn, page: number, feedback: HTMLElement): Promise<void> {
  if (busy || !turn.jobId) return;
  busy = true;
  updateComposer();
  try {
    const job = await api<ChatJob>(`/api/v1/jobs/${encodeURIComponent(turn.jobId)}?choice_page=${page}`);
    if (showAnswer(turn, job.result)) statusScroll(turn.reply);
  } catch (error) {
    feedback.textContent = requestMessage(error, "无法翻页，请重试。");
  } finally {
    await loadSettings();
    busy = false;
    updateComposer();
  }
}

/** 列表只显示标题，删除使用打开对话时的版本。 */
interface Conversation { id: string; title: string; version: number }

/** 助手只使用后端复核的回答。未完成的问题通过任务接口恢复。 */
interface SavedMessage {
  role: "user" | "assistant";
  content: string | null;
  job_id: string;
  resume_question?: string;
  can_cancel?: boolean;
  job?: ChatJob;
}

/** before_seq 为空说明已读到首条消息。 */
interface HistoryPage { conversation: Conversation; messages: SavedMessage[]; before_seq: number | null }

const historyPath = "/api/v1/conversations";
const historyList = document.querySelector<HTMLSelectElement>("#chat-list")!;
const earlier = document.querySelector<HTMLButtonElement>("#chat-earlier")!;
const newChat = document.querySelector<HTMLButtonElement>("#chat-new")!;
const removeChat = document.querySelector<HTMLButtonElement>("#chat-delete")!;
let active: Conversation | undefined;
let beforeSeq: number | null = null;
let listPage = 0;
let initialized = false;
let loading = false;

/** 浏览器只记编号，禁用存储时仍可从列表打开。 */
function remembered(id?: string): string {
  try {
    const key = "racecoach.conversation";
    if (id !== undefined) sessionStorage.setItem(key, id);
    const saved = sessionStorage.getItem(key) ?? "";
    return /^[a-f0-9]{32}$/.test(saved) ? saved : "";
  } catch {
    return "";
  }
}

/** 分页加载标题，当前对话即使不在第一页也保留。 */
async function listChats(page = 1): Promise<void> {
  const data = await api<{ items: Conversation[]; has_more: boolean }>(historyPath + "?page=" + page);
  if (page === 1) {
    historyList.replaceChildren();
    if (!active) historyList.add(new Option("新对话", ""));
    else historyList.add(new Option(active.title, active.id));
  }
  historyList.querySelector('option[value="more"]')?.remove();
  for (const item of data.items) {
    const existing = historyList.querySelector<HTMLOptionElement>(`option[value="${item.id}"]`);
    if (active?.id === item.id) active.title = item.title;
    if (existing) existing.text = item.title;
    else historyList.add(new Option(item.title, item.id));
  }
  if (data.has_more) historyList.add(new Option("加载更多对话…", "more"));
  listPage = page;
  historyList.value = active?.id ?? "";
}

/** 切换前清空上一段页面内容。不同对话间不传递未发送的文字。 */
function resetChat(chat?: Conversation): void {
  active = chat;
  remembered(chat?.id ?? "");
  messages.replaceChildren();
  frame.dataset.hasMessages = "false";
  earlier.hidden = true;
  beforeSeq = null;
  input.value = "";
}

/** 读取历史时不重新提问。若最后一条仍在执行或等待确认，只查询原任务。 */
async function openChat(id: string, older = false): Promise<Turn | undefined> {
  const url = historyPath + "/" + id + "/messages" + (older ? "?before_seq=" + beforeSeq : "");
  const data = await api<HistoryPage>(url);
  if (older && data.conversation.version !== active?.version) {
    throw new ApiError("对话已有变化，请重新打开。");
  }
  const height = scroll.scrollHeight;
  const offset = scroll.scrollTop;
  const later = document.createDocumentFragment();
  if (older) later.append(...Array.from(messages.children));
  else resetChat(data.conversation);
  beforeSeq = data.before_seq;
  earlier.hidden = !beforeSeq;
  let resume: Turn | undefined;
  for (const item of data.messages) {
    if (item.role === "user") {
      addMessage("user", item.content ?? "");
      if (!item.resume_question) continue;
    }
    const turn = { text: item.resume_question ?? "", reply: addMessage("coach"),
                   jobId: item.job_id, hasAnswer: item.role === "assistant", key: crypto.randomUUID() };
    if (item.resume_question) resume = turn;
    else if (!showAnswer(turn, item.job?.result)) turn.reply.append(paragraph("此回答暂不可用。"));
    if (item.can_cancel) turn.reply.append(cancelButton(turn, "取消本次确认"));
  }
  messages.append(later);
  scroll.scrollTop = older ? offset + scroll.scrollHeight - height : scroll.scrollHeight;
  return resume;
}

/** 统一管理切换、新建、翻页和删除，避免慢请求把内容写入另一段对话。 */
async function manageChat(action: string): Promise<void> {
  if (loading || busy) return;
  if (input.value.trim() && (action === "new" || action === "delete" || /^[a-f0-9]{32}$/.test(action))
      && !window.confirm("切换对话会清空未发送的文字，确定继续？")) {
    historyList.value = active?.id ?? "";
    return;
  }
  loading = true;
  updateComposer();
  let resume: Turn | undefined;
  try {
    if (action === "more") await listChats(listPage + 1);
    else if (action === "earlier" && active) resume = await openChat(active.id, true);
    else {
      if (action === "delete" && active) {
        if (!window.confirm("删除这段对话及所有回答？此操作无法撤销，训练记录会保留。")) return;
        await api(historyPath + "/" + active.id, { method: "DELETE", headers: { "If-Match": String(active.version) } });
        resetChat();
      } else if (action === "new") {
        resetChat(await api<Conversation>(historyPath, {
          method: "POST", headers: { "Idempotency-Key": crypto.randomUUID() },
        }));
      } else if (action) resume = await openChat(action);
      await listChats();
    }
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) resetChat();
    else {
      window.alert(requestMessage(error, "无法加载对话，请重试。"));
      if (error instanceof ApiError && error.status === 409 && active) {
        resume = await openChat(active.id).catch(() => undefined);
      }
    }
    await listChats().catch(() => { initialized = false; });
  } finally {
    historyList.value = active?.id ?? "";
    loading = false;
    updateComposer();
  }
  if (resume) void ask(resume);
}

/** 显示已确认的回答、缺项和出处。返回 false 表示接口未给出可展示结果。 */
function showAnswer(turn: Turn, result?: ChatResult | null): boolean {
  const reply = turn.reply;
  const report = result?.final_report;
  const text = typeof report?.summary === "string" ? report.summary.trim() : "";
  const missing = Array.isArray(report?.missing)
    ? report.missing.filter(note => typeof note === "string" && note.trim()) : [];
  if (!text && !missing.length) return false;

  reply.replaceChildren();
  if (text) reply.append(paragraph(text));
  if (result?.observations) {
    // 分圈较多时先显示分析结论，原始指标可随时展开核对。
    const details = document.createElement("details");
    const heading = document.createElement("summary");
    heading.textContent = `${result.observations.day} · 查看本课数据`;
    details.open = !result.model_notice;
    details.className = "coach-sources";
    details.append(heading, paragraph(result.observations.items.join("\n")));
    reply.append(details);
  }
  if (turn.jobId && result?.safety_question && result.consent) {
    const parent = turn.jobId;
    reply.append(paragraph(`选择过去或转述时，将${result.fields}交给 ${result.analysis_model} 重新判断。选项 15 分钟内有效。`, "coach-model"));
    for (const [value, label] of [["current", "本人现在，暂停建议"], ["past", "以前的情况"],
                                  ["quote", "转述或引用"], ["uncertain", "不确定，停止本次回答"]]) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "control-button coach-choice";
      button.textContent = label;
      // 只提交固定选项。后端从原任务验证有效期和问题，已消费的选项不能重放。
      button.addEventListener("click", () => {
        if (busy || loading || !turn.text || !button.isConnected) return;
        reply.replaceChildren(paragraph(label));
        void ask({ text: turn.text, reply: addMessage("coach"), key: crypto.randomUUID(), consent: result.consent,
                   selection: { previous_job_id: parent, safety_answer: value } });
      });
      reply.append(button);
    }
  }
  if (turn.jobId && result?.choices?.length && result.consent) {
    const parent = turn.jobId;
    reply.append(paragraph(`点击一堂课，即同意将${result.fields}发给 ${result.analysis_model} 分析。选项 15 分钟内有效。`, "coach-model"));
    for (const choice of result.choices) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "control-button coach-choice";
      button.textContent = choice.label;
      // 延用原问题，后端根据原任务重新验证候选范围。按钮不提交训练数值。
      button.addEventListener("click", () => {
        if (busy || loading || !turn.text || !button.isConnected) return;
        reply.replaceChildren(paragraph(`已选 · ${choice.label}`));
        void ask({ text: turn.text, reply: addMessage("coach"), key: crypto.randomUUID(),
                   consent: result.consent, selection: { previous_job_id: parent, activity_id: choice.activity_id } });
      });
      reply.append(button);
    }
    const page = result.choice_page ?? 1, pages = result.choice_pages ?? 1;
    if (pages > 1) {
      const feedback = paragraph(`第 ${page} / ${pages} 页`, "coach-model");
      reply.append(feedback);
      for (const next of [page - 1, page + 1]) {
        if (next < 1 || next > pages) continue;
        const button = document.createElement("button");
        button.className = "control-button coach-retry";
        button.type = "button";
        button.textContent = next < page ? "上一页" : "下一页";
        button.addEventListener("click", () => void changePage(turn, next, feedback));
        reply.append(button);
      }
    }
  }
  if (turn.jobId && (result?.safety_question || result?.choices?.length)) {
    reply.append(cancelButton(turn, "取消本次确认"));
  }
  if (missing.length) {
    const list = document.createElement("ul");
    list.className = "coach-missing";
    for (const note of missing) {
      const item = document.createElement("li");
      item.textContent = note;
      list.append(item);
    }
    reply.append(list);
  }

  const citations = Array.isArray(result?.citations)
    ? result.citations.filter(source => source && typeof source.title === "string" && source.title.trim()) : [];
  if (citations.length) {
    const sources = document.createElement("section");
    sources.className = "coach-sources";
    sources.setAttribute("aria-label", "参考资料");
    sources.append(paragraph("参考资料", "coach-source-label"), ...citations.map(citationItem));
    reply.append(sources);
  }
  if (typeof result?.model_notice === "string" && result.model_notice.trim()) {
    reply.append(paragraph(result.model_notice, "coach-model"));
  }
  return true;
}

/** 撤销待处理问答或待选项，只有后端确认取消才更新页面。迟到的响应不能覆盖新消息。 */
function cancelButton(turn: Turn, label: string): HTMLButtonElement {
  const button = document.createElement("button");
  const job = turn.jobId!;
  button.type = "button";
  button.className = "control-button coach-cancel";
  button.textContent = label;
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await api(chatPath + "/" + encodeURIComponent(job) + "/cancel", { method: "POST" });
      if (button.isConnected) {
        turn.reply.replaceChildren(paragraph("问答已取消。"));
        updateComposer();
        if (!busy && active) active.version++;
      }
    } catch (error) {
      if (button.isConnected) {
        button.disabled = false;
        button.textContent = requestMessage(error, "取消未确认，请重试");
      }
    }
  });
  return button;
}

/** 显示可重试的失败或等待状态，重试沿用原消息位置。 */
function showRetry(turn: Turn, text: string): void {
  if (!turn.jobId && !turn.text) {
    turn.reply.replaceChildren(paragraph("原问答无法继续，请重新提问。"));
    return;
  }
  const retry = document.createElement("button");
  retry.type = "button";
  retry.className = "control-button coach-retry";
  retry.textContent = turn.jobId ? "继续查看" : "重试";
  retry.addEventListener("click", () => void ask(turn));
  turn.reply.replaceChildren(paragraph(text, "coach-status"), retry);
}

/** 每两秒查询任务状态，只在阶段变化时更新进度。等待过久仍可继续查询。 */
async function waitForJob(jobId: string, status: HTMLElement): Promise<ChatJob | null> {
  const deadline = performance.now() + 90_000;
  while (performance.now() < deadline) {
    const job = await api<ChatJob>(`/api/v1/jobs/${encodeURIComponent(jobId)}`);
    if (job.state !== "queued" && job.state !== "running") return job;
    const stage = job.stage;
    const label = stage && Object.hasOwn(chatStages, stage) ? chatStages[stage] : "正在处理你的问题…";
    if (status.textContent !== label) status.textContent = label;
    await new Promise<void>(resolve => window.setTimeout(resolve, 2000));
  }
  return null;
}

/** 提交或继续查看一条问答，区分网络重试和已结束任务的重新提交。 */
async function ask(turn: Turn): Promise<void> {
  if (busy || loading || !turn.reply.isConnected || (!turn.jobId && (settings?.safety_state !== "clear" || changingSafety))) return;
  // 重试不能把上次的个人数据交给另一服务，也不能绕开「只查本机」。
  if (!turn.jobId && localOnly && !turn.localOnly) {
    turn.reply.replaceChildren(paragraph("已切换为仅本机检索，请重新提问。"));
    return;
  }
  busy = true;
  updateComposer();
  const status = paragraph(turn.jobId ? "正在查看进度…" : "正在提交问题…", "coach-status");
  turn.reply.replaceChildren(status);
  scroll.scrollTop = scroll.scrollHeight;

  try {
    if (!turn.jobId) {
      // 提交成功但响应丢失时，同一提交编号可找回原任务。
      const accepted = await api<{ job_id?: string; conversation_id: string }>(chatPath, {
        method: "POST",
        headers: { "Content-Type": "application/json", "Idempotency-Key": turn.key },
        body: JSON.stringify({ conversation_id: active?.id, text: turn.text, consent: turn.consent, local_only: turn.localOnly, ...turn.selection }),
      });
      if (typeof accepted.job_id !== "string" || !accepted.job_id) {
        throw new ApiError("服务没有返回任务编号，请重试。");
      }
      turn.jobId = accepted.job_id;
      turn.hasAnswer = false;
      active ??= { id: accepted.conversation_id, title: turn.text.slice(0, 48), version: 1 };
      // 提交增加一个版本，结案后再使用当前任务返回的版本（可能还写入过摘要）。
      active.version++;
      remembered(active.id);
    }

    const cancel = cancelButton(turn, "取消问答");
    turn.reply.append(cancel);
    const finished = await waitForJob(turn.jobId, status);
    cancel.remove();
    const followReply = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 48;
    if (finished && active && !turn.hasAnswer) {
      active.version = finished.conversation_version ?? active.version;
      turn.hasAnswer = true;
    }
    if (!finished) {
      showRetry(turn, "这次回答需要更多时间，可以继续查看进度。");
    } else if (finished.state === "canceled") {
      turn.reply.replaceChildren(paragraph("问答已取消。"));
    } else if (finished.state !== "succeeded" || !showAnswer(turn, finished.result)) {
      turn.jobId = undefined;
      turn.selection = undefined;
      turn.key = crypto.randomUUID();
      const detail = finished.result?.final_report?.summary;
      showRetry(turn, typeof detail === "string" && detail.trim() ? detail : "这次没有收到可展示的回答，请重试。");
    }
    if (followReply && finished?.state === "succeeded") statusScroll(turn.reply);
  } catch (error) {
    if (error instanceof ApiError && error.status === 404 && active) {
      resetChat();
      window.alert("这段对话已删除或不可用。");
      await listChats().catch(() => { initialized = false; });
    } else {
      if (!turn.jobId && error instanceof ApiError && error.status === 409) {
        // 服务或授权改变后，不能自动换用新授权重发。把原文放回空输入框。
        if (!input.value) input.value = turn.text;
        turn.reply.replaceChildren(paragraph(requestMessage(error, "请核对发送范围并重新提问。")));
        return;
      }
      showRetry(turn, requestMessage(error,
        turn.jobId ? "暂时无法读取回答，可以继续查看进度。" : "暂时无法发送，请重试。"));
    }
  } finally {
    // 只刷新会话列表。列表请求失败不影响已经核准的回答。
    if (active) {
      await listChats().catch(() => { initialized = false; });
    }
    await loadSettings();
    busy = false;
    updateComposer();
  }
}

/** 长回答出来时显示正文开头，用户可顺着读到末尾和出处。 */
function statusScroll(reply: HTMLElement): void {
  if (coachPage.hidden) return;
  const start = reply.getBoundingClientRect().top - scroll.getBoundingClientRect().top;
  if (start >= scroll.clientHeight || start < 0) scroll.scrollTop += start;
}

/** 读取经过空白检查的输入，将用户提问和回复占位放入会话。 */
function submitQuestion(event: SubmitEvent): void {
  event.preventDefault();
  const text = input.value.trim();
  if (!text || send.disabled || !settings) return;
  input.value = "";
  addMessage("user", text);
  void ask({ text, reply: addMessage("coach"), key: crypto.randomUUID(), localOnly,
             consent: localOnly ? null : settings.consent });
  input.focus({ preventScroll: true });
}

/** Enter 发送，Shift+Enter 换行。中文输入法确认候选词时保留默认行为。 */
function useComposerKeys(event: KeyboardEvent): void {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  if (!event.repeat && !send.disabled) form.requestSubmit();
}

input.addEventListener("input", updateComposer);
input.addEventListener("keydown", useComposerKeys);
form.addEventListener("submit", submitQuestion);
safetyButton.addEventListener("click", changeSafety);
localButton.addEventListener("click", () => { localOnly = !localOnly; showPolicy(); });
historyList.addEventListener("change", () => void manageChat(historyList.value));
newChat.addEventListener("click", () => void manageChat("new"));
earlier.addEventListener("click", () => void manageChat("earlier"));
removeChat.addEventListener("click", () => void manageChat("delete"));
