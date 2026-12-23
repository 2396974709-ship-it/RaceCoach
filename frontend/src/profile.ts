/** 运动员档案页。切换栏目仅更改展示，同一实测记录在所有分类里共享。 */
import { api, ApiError, sendTraining, requestMessage } from "./api.js";
import { elapsed } from "./race_time.js";
import { offsetDay, type Report } from "./training_load.js";
import { categories, distance, esc, lifts, personalFields, preferenceFields, recordFields, sex, sources, starts, states, stages, durations,
  timing, venues, weekdays, type Changes, type Profile, type Race, type Strength } from "./profile_fields.js";

const path = "/api/v1/profile";
const panel = document.getElementById("profile-content")!;
const status = document.getElementById("profile-status")!;
const retry = document.getElementById("profile-retry")!;
const dialog = document.querySelector<HTMLDialogElement>("#profile-dialog")!;
const form = document.querySelector<HTMLFormElement>("#profile-form")!;
const errorBox = document.getElementById("profile-error")!;
const eventFilter = document.querySelector<HTMLSelectElement>("#special-event")!;
const removeButton = document.querySelector<HTMLButtonElement>("#profile-remove")!;
const reloadButton = document.getElementById("profile-reload")!;
const saveButton = document.querySelector<HTMLButtonElement>("#profile-save")!;
const tabs = Array.from(panel.querySelectorAll<HTMLButtonElement>("[data-group]"));
let profile: Profile;
let request = 0;
let group = "all";
let collect: Changes;
let editing: Race | Strength | undefined;
let pending: { body: string; key: string } | undefined;
let saving = false;

/** 展示空值，不把未填写的年限、体重和备用配速显示为零。 */
function showValues(id: string, pairs: Record<string, string | null>): void {
  document.getElementById(id)!.innerHTML = Object.entries(pairs).map(([label, value]) =>
    `<div><dt>${label}</dt><dd>${esc(value || "未设置")}</dd></div>`).join("");
}

/** 只有同一记录的编号进入编辑按钮，历史和预测成绩互不混用。 */
function editButton(id: string): string {
  return `<button class="control-button" data-edit="${esc(id)}">编辑</button>`;
}

/** 分类过滤仅影响显示，主项和兼项使用同一份成绩。 */
function drawResults(): void {
  const { results, distances, data, events } = profile;
  const records = data.references.filter((r): r is Race => r.type === "race_time");
  const races = new Map(records.map(r => [r.id, r]));
  const selected = eventFilter.value;
  const special = selected ? distances.special[selected] : (events.length ? events : Object.keys(distances.special))
    .flatMap(m => distances.special[m]);
  const allowed = group === "short" ? distances.short : group === "aerobic" ? distances.aerobic : group === "special" ? special : null;
  for (const tab of tabs) tab.setAttribute("aria-pressed", String(tab.dataset.group === group));
  document.getElementById("special-filter")!.hidden = group !== "special";
  const summaries = results.filter(r => !allowed || allowed.includes(races.get(r.best_id)!.distance_m));
  const target = document.getElementById("race-summary")!;
  const extra = records.filter(r => r.category !== "measured" && (!allowed || allowed.includes(r.distance_m)))
    .reverse().sort((a, b) => b.measured_on.localeCompare(a.measured_on));
  if (!summaries.length && !extra.length) {
    target.innerHTML = `<p class="athlete-empty">${records.length ? "这一分类还没有成绩。" : "暂无成绩。可以添加实测、自估或历史最好成绩，也可以先跳过。"}</p>`;
    return;
  }
  target.innerHTML = summaries.map(row => {
    const best = races.get(row.best_id)!;
    const latest = races.get(row.latest_id)!;
    const history = records.filter(r => r.category === "measured" && r.distance_m === best.distance_m && r.start === best.start && r.timing === best.timing)
      .reverse().sort((a, b) => b.measured_on.localeCompare(a.measured_on));
    return `<details class="athlete-result"><summary>
      <span><strong>${distance(best.distance_m)}</strong><small>${starts[best.start]} · ${timing[best.timing]}</small></span>
      <span>实测最好 <b>${elapsed(best.time_ms)}</b><small>${esc(best.measured_on)}</small></span>
      <span>最近实测 <b>${elapsed(latest.time_ms)}</b><small>${esc(latest.measured_on)}</small></span>
      <span>${row.count} 条记录 ⌄</span></summary>
      ${history.map(r => `<div class="athlete-line"><span>${esc(r.measured_on)} · ${sources[r.source]}</span>
        <b>${elapsed(r.time_ms)}</b>${editButton(r.id)}</div>`).join("")}</details>`;
  }).join("");
  // 自估和历史最好单独列出，保留各自日期，不与实测比较。
  if (extra.length) {
    target.insertAdjacentHTML("beforeend", `<p class="result-note">以下记录不计入实测排名，也不直接换算训练配速。</p>` +
      extra.map(r => `<div class="athlete-line"><span>${distance(r.distance_m)} · ${categories[r.category]}
        <small>${esc(r.measured_on)}</small></span><b>${elapsed(r.time_ms)}</b>${editButton(r.id)}</div>`).join(""));
  }
}

/** 排课条件在后端统一判断。按栏目给出直接入口，留空不影响保存和使用其他页面。 */
function showPlanningGaps(): void {
  const { basic, schedule } = profile.planning_gaps;
  const gaps = document.getElementById("plan-gaps")!;
  gaps.replaceChildren();
  for (const [missing, target] of [[basic, "personal-edit"], [schedule, "preferences-edit"]] as const) {
    if (!missing.length) continue;
    const edit = document.createElement("button");
    edit.textContent = "补充" + missing.join("、") + " ›";
    edit.onclick = () => document.getElementById(target)!.click();
    gaps.append(edit);
  }
  document.getElementById("plan-note")!.textContent = gaps.childElementCount
    ? "排课前还需确认以下信息。可以分次保存，成绩选填。"
    : "排课所需的档案信息已齐全。个人成绩可随时补充。";
}

const guide = document.querySelector<HTMLDetailsElement>("#ability-guide")!;

/** 展开后才读本机近四周的跑步记录。统计范围不用于判断成绩过期。 */
async function showEvidence(): Promise<void> {
  const output = document.getElementById("ability-evidence")!;
  const current = profile;
  const today = current.today;
  output.textContent = "正在查看近四周的训练…";
  try {
    const report = await api<Report>(`/api/v1/dashboard?period_start=${offsetDay(today, -27)}&period_end=${today}`);
    if (current !== profile || !guide.open) return;
    // 沿用周报的归课去重和待复核标记。整堂课含热身和休息，不能把总用时当作成绩。
    const runs = report.sessions.filter(s => s.formal_running_m && !s.needs_review)
      .sort((a, b) => b.local_date.localeCompare(a.local_date));
    const bouts = runs.flatMap(s => s.sprint_groups.flatMap(g => g.bouts
      .filter(b => b.distance_m && b.duration_ms)
      .map(b => `${s.local_date} · ${b.distance_m} 米 · ${elapsed(b.duration_ms!)}`)));
    output.textContent = runs.length ? `近四周有 ${runs.length} 堂可供回顾的跑步训练。` +
      (bouts.length ? "其中的跑动记录（最多展示三趟）：" + bouts.slice(0, 3).join("，") + "。训练中的单趟用时不能直接当作比赛成绩。"
        : "可以从训练记录查看具体分圈。整堂课的用时可能包含休息，不能直接当作比赛成绩。")
      : "近四周暂无可供回顾的跑步记录。可以先同步高驰，或在下次训练后记录距离、用时和用力感受。";
  } catch (error) {
    if (current === profile) output.textContent = requestMessage(error, "暂时无法读取训练记录，重新展开可重试。");
  }
}

guide.ontoggle = () => { if (guide.open) void showEvidence(); };

/** 汇总一周时间及档案内容，明确区分不可训练与尚未设置。 */
function drawProfile(): void {
  const { personal, training, preferences: prefs, references } = profile.data;
  showPlanningGaps();
  guide.open = false;
  const months = training.experience_months;
  const years = months == null ? null : `${Math.floor(months / 12)} 年` + (months % 12 ? ` ${months % 12} 个月` : "");
  showValues("personal-summary", {
    "训练状态": states[training.status ?? ""], "系统训练": years,
    "近期阶段": stages[training.recent_stage ?? ""], "阶段时长": durations[training.stage_duration ?? ""],
    "性别": sex[personal.sex ?? ""], "出生年份": personal.birth_year ? String(personal.birth_year) : null,
    "身高": personal.height_cm ? personal.height_cm + " cm" : null,
    "体重": personal.weight_g ? personal.weight_g / 1000 + " kg" : null,
  });
  const hint = Object.keys(profile.suggestions).some(k => personal[k as keyof typeof personal] == null);
  document.getElementById("personal-note")!.textContent = [
    training.returned_on ? "恢复于 " + training.returned_on : "", "时区 " + profile.timezone,
    hint ? "编辑时可用高驰资料补全空白项" : "",
  ].filter(Boolean).join(" · ");
  const selection = eventFilter.value;
  eventFilter.replaceChildren(new Option(profile.events.length ? "本次主项与兼项" : "全部专项", ""));
  for (const m of Object.keys(profile.distances.special)) {
    eventFilter.add(new Option(distance(Number(m)), m, false, selection === m));
  }
  drawResults();
  const strength = references.filter((r): r is Strength => r.type === "strength_1rm")
    .sort((a, b) => b.measured_on.localeCompare(a.measured_on));
  document.getElementById("strength-summary")!.innerHTML = strength.map(r =>
    `<div class="athlete-line"><span>${esc(lifts[r.exercise_key])} · ${esc(r.measured_on)}</span>
       <b>${r.weight_g / 1000} kg</b>${editButton(r.id)}</div>`).join("") || "<p>只记录测过的动作，不清楚可留空。</p>";
  document.getElementById("weekly-summary")!.innerHTML = weekdays.map((day, index) => {
    const slots = prefs.availability.filter(slot => slot.weekday === index + 1);
    const label = prefs.days_off.includes(index + 1) ? "不可训练"
      : profile.default_afternoons?.includes(index + 1) ? "默认下午" : "未设置";
    return `<div class="${slots.length ? "available" : ""}"><strong>${day}</strong>
      ${slots.map(slot => `<span>${esc(slot.from)}–${esc(slot.to)}</span>`).join("") || label}</div>`;
  }).join("");
  showValues("preferences-summary", {
    "一日两练": prefs.allow_double == null ? null : prefs.allow_double ? "可接受" : "不接受",
    "每周最多训练": prefs.max_days ? prefs.max_days + " 天" : "不限制",
    "可用场地": prefs.venues.map(v => venues[v]).join("、"),
    "备用轻松跑配速": prefs.easy_pace_ms_per_km ? elapsed(prefs.easy_pace_ms_per_km, true) + " / 公里" : null,
  });
}

/** 每次进入或保存后刷新，只使用最后一次读取结果，防止异步响应回退档案。 */
export async function showProfile(saved = false): Promise<void> {
  const seq = ++request;
  // 保存后保留页面高度和滚动位置，读取完成前不允许继续编辑旧版本。
  panel.hidden = !saved;
  panel.inert = retry.hidden = true;
  status.textContent = "正在读取档案…";
  try {
    const data = await api<Profile>(path);
    if (seq !== request) return;
    profile = data;
    drawProfile();
    panel.inert = panel.hidden = false;
    status.textContent = saved ? "档案已保存。" : "";
  } catch (error) {
    if (seq !== request) return;
    status.textContent = (saved ? "修改已保存。" : "") + requestMessage(error, "暂时无法读取档案。");
    panel.hidden = true;
    retry.hidden = false;
  }
}

/** 每次打开只处理一个栏目，明确区分新增和修改。 */
function openEditor(title: string, read: Changes, item?: Race | Strength): void {
  collect = read;
  editing = item;
  pending = undefined;
  removeButton.hidden = !item;
  reloadButton.hidden = true;
  saveButton.disabled = false;
  errorBox.textContent = "";
  document.getElementById("profile-dialog-title")!.textContent = title;
  dialog.showModal();
  document.getElementById("profile-fields")!.scrollTop = 0;
}

/** 保存时锁定表单。结果未知时相同内容沿用提交编号，冲突则由用户决定是否重读。 */
async function submit(remove = false): Promise<void> {
  if (saving || !reloadButton.hidden) return;
  if (remove && (!editing || !confirm("确定删除这条记录？"))) return;
  let changes: ReturnType<Changes>;
  try {
    changes = remove ? {} : collect();
  } catch (error) {
    errorBox.textContent = error instanceof Error ? error.message : "请核对表单。";
    return;
  }
  // 只有新成绩使用版本 0。删除时显式传 null，不依赖整份成绩列表推断删除目标。
  const item = editing ?? changes.record;
  const payload = item ? {
    reference_change: { id: item.id, version: editing ? profile.reference_versions[item.id] : 0,
      record: remove ? null : changes.record },
  } : { details_token: profile.details_token, ...changes };
  const body = JSON.stringify({ base_revision_id: profile.version, ...payload });
  if (pending?.body !== body) pending = { body, key: crypto.randomUUID() };
  saving = form.inert = true;
  errorBox.textContent = "正在保存…";
  try {
    await sendTraining(path, pending.key, body);
    dialog.close();
    if (!editing && changes.record?.type === "race_time") group = "all";
    await showProfile(true);
  } catch (error) {
    errorBox.textContent = requestMessage(error, "保存结果未知，可再次点击重试。");
    if (error instanceof ApiError && error.status === 409) {
      reloadButton.hidden = false;
      removeButton.hidden = saveButton.disabled = true;
    }
  } finally {
    saving = form.inert = false;
  }
}

document.getElementById("personal-edit")!.onclick = () => openEditor("编辑运动员档案", personalFields(profile));
document.getElementById("preferences-edit")!.onclick = () => openEditor("训练条件与偏好", preferenceFields(profile));
document.getElementById("estimate-add")!.onclick = () =>
  openEditor("记录当前自估", recordFields(profile, "race_time", undefined, "estimate"));
document.getElementById("race-add")!.onclick = () => openEditor("添加成绩", recordFields(profile, "race_time"));
document.getElementById("strength-add")!.onclick = () => openEditor("添加最大重量", recordFields(profile, "strength_1rm"));
document.getElementById("profile-cancel")!.onclick = () => dialog.close();
removeButton.onclick = () => void submit(true);
reloadButton.onclick = () => { dialog.close(); void showProfile(); };
retry.onclick = () => void showProfile();
dialog.oncancel = event => { if (saving) event.preventDefault(); };
form.onsubmit = event => { event.preventDefault(); void submit(); };
eventFilter.onchange = drawResults;
for (const tab of tabs) tab.onclick = () => { group = tab.dataset.group!; drawResults(); };
panel.onclick = event => {
  const id = (event.target as Element).closest<HTMLButtonElement>("[data-edit]")?.dataset.edit;
  if (!id) return;
  const item = profile.data.references.find(r => r.id === id);
  if (item) openEditor(item.type === "race_time" ? "编辑成绩" : "编辑最大重量", recordFields(profile, item.type, item), item);
};
// 浏览器后退时不能让旧表单悬在其他页面之上。
window.addEventListener("hashchange", () => { if (dialog.open && !saving) dialog.close(); });
