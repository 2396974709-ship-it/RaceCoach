/** 运动员档案的页面数据和编辑控件。距离用米，时间用毫秒，重量用克。 */
import { exercises } from "./intake_data.js";

/** 本人确认的基础数据，未提供时为 null。 */
interface Personal {
  sex: string | null;
  birth_year: number | null;
  height_cm: number | null;
  weight_g: number | null;
}

/** 训练年限按月保存，与高驰有多少周数据无关。 */
interface Training {
  recent_stage: string | null;
  stage_duration: string | null;
  status: string | null;
  experience_months: number | null;
  returned_on: string | null;
}

/** 同一天允许多个备选时段，星期从周一算起。 */
interface Slot { weekday: number; from: string; to: string }

/** 日常可用条件，不代表用户必须按此频率训练。 */
interface Preferences {
  availability: Slot[];
  days_off: number[];
  allow_double: boolean | null;
  max_days: number | null;
  venues: string[];
  easy_pace_ms_per_km: number | null;
}

/** 日期表示实测日或估计日。自估与历史最好都不并入实测汇总。 */
export interface Race {
  type: "race_time";
  category: "measured" | "estimate" | "pb";
  id: string;
  distance_m: number;
  time_ms: number;
  measured_on: string;
  source: string;
  timing: string;
  start: string;
}

/** 单次最大重量以同一动作的测量日期区分。 */
export interface Strength {
  type: "strength_1rm";
  id: string;
  measured_on: string;
  exercise_key: string;
  weight_g: number;
}

/** 可编辑信息与只读的汇总、参考项目及高驰建议值分开。 */
export interface Profile {
  version: number;
  details_token: string;
  reference_versions: Record<string, number>;
  timezone: string;
  today: string;
  data: { personal: Personal; training: Training; preferences: Preferences; references: (Race | Strength)[] };
  suggestions: Partial<Personal>;
  results: { best_id: string; latest_id: string; count: number }[];
  events: number[];
  /** 未指定任何时段时，后端返回默认可用的下午，星期一为 1。 */
  default_afternoons: number[];
  planning_gaps: { basic: string[]; schedule: string[] };
  distances: { short: number[]; special: Record<string, number[]>; aerobic: number[] };
}

/** 表单只交回所改栏目或单条成绩，其他成绩由服务端保留。 */
export type Changes = () => Partial<Omit<Profile["data"], "references">> & { record?: Race | Strength };

/** 保存值与界面中文名称的对应关系。 */
type Labels = Record<string, string>;
export const sex: Labels = { male: "男", female: "女" };
export const stages: Labels = { base: "基础训练", build: "进阶训练", specific: "专项训练", recovery: "恢复训练", unknown: "不确定" };
export const durations: Labels = { lt2w: "不足 2 周", "2to4w": "2–4 周", "1to2m": "1–2 个月", "2to3m": "2–3 个月", "3plus": "超过 3 个月", unknown: "不确定" };
export const states: Labels = { regular: "持续正常训练", returning: "停训后恢复", inactive: "暂未训练", unknown: "不确定" };
export const venues: Labels = { track: "田径场", road: "路跑", hill: "坡道", treadmill: "跑步机", gym: "健身房" };
export const starts: Labels = { standing: "站立式", blocks: "蹲踞式", flying: "行进间", unknown: "起跑未知" };
export const timing: Labels = { manual: "手动计时", electronic: "电子计时", unknown: "计时未知" };
export const categories = { measured: "近期实测", estimate: "当前自估", pb: "历史最好（PB）" };
export const sources: Labels = { competition: "正式比赛", test: "训练测试", unknown: "来源未知" };
export const lifts: Labels = Object.fromEntries(exercises.strength.filter(row => row[3]).map(row => row.slice(0, 2)));
export const weekdays = Array.from("一二三四五六日", day => "周" + day);
const fields = document.querySelector<HTMLElement>("#profile-fields")!;

/** 只将转义后的动态文字插入内部模板。 */
export function esc(value: unknown): string {
  return String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
}

/** 统一数字距离与半马名称。 */
export function distance(m: number): string {
  return m === 21097.5 ? "半程马拉松" : m + " 米";
}

/** 返回当前编辑面板内的命名字段。 */
function field(name: string): HTMLInputElement | HTMLSelectElement {
  return fields.querySelector<HTMLInputElement | HTMLSelectElement>(`[name="${name}"]`)!;
}

/** 将空值与实际的零区分，整数换算后端单位。 */
function number(name: string, scale = 1): number | null {
  const value = field(name).value;
  return value ? Math.round(Number(value) * scale) : null;
}

/** 根据固定选项生成下拉框，不提供自由文字入口。 */
function select(name: string, label: string, labels: Labels, selected?: string | number | null, required = false): string {
  return `<label>${label}<select name="${name}" ${required ? "required" : ""}>
    ${name === "category" || ("unknown" in labels && !["status", "recent_stage", "stage_duration"].includes(name)) ? "" : `<option value="">${required ? "请选择" : "未设置"}</option>`}
    ${Object.entries(labels).map(([key, text]) => `<option value="${esc(key)}" ${key === String(selected) ? "selected" : ""}>${esc(text)}</option>`).join("")}
    </select></label>`;
}

/** 将数字范围同时交给原生输入框和提交前的约束检查。 */
function numeric(name: string, label: string, value: number | null, max: number, step = 1, min = 0, required = false): string {
  return `<label>${label}<input type="number" name="${name}" min="${min}" max="${max}" step="${step}"
    value="${esc(value)}" ${required ? "required" : ""}></label>`;
}

/** 将明确带单位的高驰数据只填入空栏，用户保存前可继续调整。 */
export function personalFields(profile: Profile): Changes {
  const { personal: p, training: t } = profile.data;
  const months = t.experience_months;
  fields.innerHTML = `<h3>基本信息</h3>
    <div class="intake-fields">
      ${select("sex", "性别", sex, p.sex)}
      ${numeric("birth_year", "出生年份", p.birth_year, Number(profile.today.slice(0, 4)), 1, 1900)}
      ${numeric("height_cm", "身高（厘米）", p.height_cm, 300, 1, 1)}
      ${numeric("weight_g", "体重（公斤）", p.weight_g && p.weight_g / 1000, 999.999, 0.001, 0.001)}
    </div>
    <button type="button" class="control-button" id="use-coros">用高驰资料补全空白项</button>
    <h3>系统训练经历</h3>
    <div class="intake-fields">
      ${numeric("years", "年", months == null ? null : Math.floor(months / 12), 100)}
      ${numeric("months", "个月", months == null ? null : months % 12, 11)}
      ${select("status", "当前状态", states, t.status)}
      ${select("recent_stage", "近期训练阶段（选填）", stages, t.recent_stage)}
      ${select("stage_duration", "本阶段持续时间", durations, t.stage_duration)}
      <details><summary>怎么选阶段？</summary>基础主要练一般耐力、阈值、绝对速度和基础力量。进阶开始加强专项速度、最大摄氧量和速度耐力。专项更贴近比赛强度和专项耐力。恢复以一般耐力、体能和基础力量为主。</details>
    </div>
    <div class="intake-fields" id="returned"><label>恢复训练日期（本阶段时长从复训后算起）
      <input type="date" name="returned" value="${esc(t.returned_on)}" max="${esc(profile.today)}"></label></div>
    <p>可以先保存部分信息。时区沿用本地档案（${esc(profile.timezone)}）。</p>`;
  const fill = fields.querySelector<HTMLButtonElement>("#use-coros")!;
  fill.hidden = !Object.keys(profile.suggestions).some(name => !field(name).value);
  fill.onclick = () => {
    for (const [name, value] of Object.entries(profile.suggestions)) {
      if (!field(name).value) field(name).value = String(name === "weight_g" ? Number(value) / 1000 : value);
    }
    fill.textContent = "请核对已补全的信息后保存";
  };
  /** 切换状态时隐藏并停用无关日期，防止隐藏字段阻断提交。 */
  function showDate(): void {
    field("returned").disabled = fields.querySelector<HTMLElement>("#returned")!.hidden = field("status").value !== "returning";
    updateDuration();
  }
  /** 阶段变更后清空上个阶段的时长，避免误用。 */
  function updateDuration(): void {
    const duration = field("stage_duration") as HTMLSelectElement;
    duration.disabled = !field("recent_stage").value;
    const returned = field("returned");
    const start = returned.disabled ? "" : returned.value;
    // 与后端使用同一档案日期。按自然月计算，避免 1 月 31 日加一个月跳到 3 月。
    const [year, month, day] = start.split("-").map(Number);
    const today = Date.parse(profile.today);
    for (const option of Array.from(duration.options)) {
      const n = ({ "1to2m":1, "2to3m":2, "3plus":3 } as Record<string, number>)[option.value];
      if (!start || (!n && option.value !== "2to4w")) {
        option.disabled = false;
        continue;
      }
      if (option.value === "2to4w") {
        option.disabled = today - Date.parse(start) < 14 * 86400000;
        continue;
      }
      const end = new Date(Date.UTC(year, month + n, 0)).getUTCDate();
      const limit = Date.UTC(year, month - 1 + n, Math.min(day, end));
      option.disabled = option.value === "3plus" ? today <= limit : today < limit;
    }
    duration.setCustomValidity(!duration.disabled && duration.selectedOptions[0]?.disabled
      ? "本阶段时长超过复训至今的时间，请重新选择。" : "");
  }
  field("recent_stage").onchange = () => {
    field("stage_duration").value = "";
    updateDuration();
  };
  field("returned").oninput = updateDuration;
  field("stage_duration").onchange = updateDuration;
  field("status").onchange = showDate;
  showDate();
  return () => ({
    personal: { sex: field("sex").value || null, birth_year: number("birth_year"), height_cm: number("height_cm"), weight_g: number("weight_g", 1000) },
    training: { recent_stage: field("recent_stage").value || null, stage_duration: field("stage_duration").value || null, status: field("status").value || null, returned_on: field("returned").disabled ? null : field("returned").value || null,
      experience_months: field("years").value || field("months").value ? (number("years") ?? 0) * 12 + (number("months") ?? 0) : null },
  });
}

/** 编辑一条成绩或最大重量。新增和编辑共享编号及校验逻辑。 */
export function recordFields(profile: Profile, kind: Race["type"] | Strength["type"], item?: Race | Strength, initial: Race["category"] = "measured"): Changes {
  const distances = profile.distances;
  const options = [...new Set([...distances.short, ...Object.values(distances.special).flat(), ...distances.aerobic])].sort((a, b) => a - b);
  const race = item?.type === "race_time" ? item : undefined;
  const lift = item?.type === "strength_1rm" ? item : undefined;
  const time = race?.time_ms;
  const id = item?.id ?? crypto.randomUUID();
  const running = kind === "race_time";
  fields.innerHTML = `${running ? `<div class="intake-fields">
    ${select("category", "成绩类型", categories, race?.category ?? initial, true)}</div>
    <p id="category-note"></p>` : ""}<div class="intake-fields">
    ${running ? select("distance", "距离", Object.fromEntries(options.map(m => [m, distance(m)])), race?.distance_m, true)
      : select("exercise", "力量动作", lifts, lift?.exercise_key, true)}
    <label><span id="record-date">实测日期</span><input name="day" type="date" required value="${esc(item?.measured_on ?? profile.today)}" max="${esc(profile.today)}"></label>
    </div>${running ? `<h3>完成用时</h3><div class="intake-fields">
      ${numeric("hours", "小时", time ? Math.floor(time / 3600000) : null, 23)}
      ${numeric("minutes", "分钟", time ? Math.floor(time / 60000) % 60 : null, 59)}
      ${numeric("seconds", "秒（可含小数）", time ? time % 60000 / 1000 : null, 59.999, 0.001)}
    </div><div id="measurement-fields" class="intake-fields">
      ${select("source", "成绩来源", sources, race?.source || "unknown")}
      ${select("start", "起跑方式", starts, race?.start || "unknown")}
      ${select("timing", "计时方式", timing, race?.timing || "unknown")}
    </div>`
    : `<div class="intake-fields">${numeric("weight", "单次最大重量（公斤）", lift ? lift.weight_g / 1000 : null, 1000, 0.001, 0.001, true)}</div>`}`;
  if (running) {
    const category = field("category");
    // 自估没有真实起跑、计时方式。切换回实测时保留本次编辑中已选的选项。
    function updateCategory(): void {
      const estimate = category.value === "estimate";
      fields.querySelector<HTMLElement>("#measurement-fields")!.hidden = estimate;
      fields.querySelector("#record-date")!.textContent = estimate ? "估计日期" : "完成日期";
      fields.querySelector("#category-note")!.textContent = estimate
        ? "估计自己现在全力完成该距离需要的时间。仅作初步参考，不计入实测成绩。"
        : category.value === "pb" ? "记录过去的最好成绩，仅用于了解训练背景。"
        : "填写比赛或训练测试用时。只有距离、起跑和计时方式相同的实测成绩才会比较。";
    }
    category.onchange = updateCategory;
    updateCategory();
  }
  return () => {
    const category = running ? field("category").value as Race["category"] : initial;
    const estimate = category === "estimate";
    const measured_on = field("day").value;
    const time_ms = !running ? 0 : (number("hours", 3600000) ?? 0) + (number("minutes", 60000) ?? 0) + (number("seconds", 1000) ?? 0);
    if (running && !time_ms) throw new Error("请填写大于零的完成用时。");
    // 半马为 21097.5 米，距离保留原值，不能沿用时间和重量的整数换算。
    const record: Race | Strength = running ? {
      type: "race_time", category, id, measured_on, distance_m: Number(field("distance").value), time_ms,
      source: estimate ? "unknown" : field("source").value, start: estimate ? "unknown" : field("start").value,
      timing: estimate ? "unknown" : field("timing").value,
    } : { type: "strength_1rm", id, measured_on, weight_g: number("weight", 1000)!, exercise_key: field("exercise").value };
    return { record };
  };
}

/** 编辑一周的可用时段。用户主动区分未设置、不可训练及有空的时间。 */
export function preferenceFields(profile: Profile): Changes {
  const p = profile.data.preferences;
  const pace = p.easy_pace_ms_per_km;
  fields.innerHTML = `<h3>每周可训练时间</h3><p>整周留空时默认下午可练，已选「不可训练」的日期除外。填写时段后只按所填时段排课。</p>
    <div id="week-editor"></div>
    <button type="button" class="control-button" id="copy-week">将周一设置应用到周二至周五</button>
    <h3>训练安排</h3><div class="intake-fields">
    <label>每周最多训练天数<select name="days"><option value="">不限制</option>
      ${weekdays.map((_, i) => `<option ${p.max_days === i + 1 ? "selected" : ""} value="${i + 1}">${i + 1} 天</option>`).join("")}</select></label>
    ${select("double", "是否接受一日两练", { yes: "接受", no: "不接受" },
      p.allow_double == null ? null : p.allow_double ? "yes" : "no")}</div>
    <h3>可用训练场地</h3><div class="athlete-venues">
    ${Object.entries(venues).map(([key, label]) => `<label><input type="checkbox" name="venue" value="${key}" ${p.venues.includes(key) ? "checked" : ""}>${label}</label>`).join("")}
    </div><h3>备用轻松跑配速</h3><p>每公里用时。高驰未提供可用的积极恢复区时备用。</p>
    <div class="intake-fields">${numeric("paceMin", "分", pace ? Math.floor(pace / 60000) : null, 59)}
    ${numeric("paceSec", "秒", pace ? pace % 60000 / 1000 : null, 59)}</div>`;
  const days = weekdays.map((label, index) => {
    const day = document.createElement("div");
    day.className = "athlete-day";
    day.innerHTML = `<strong>${label}</strong><select aria-label="${label}状态">
      <option value="">未设置</option><option value="open">可训练</option><option value="off">不可训练</option>
      </select><div></div>`;
    fields.querySelector("#week-editor")!.append(day);
    const mode = day.querySelector("select")!;
    const slots = day.querySelector("div")!;
    /** 每行独立选择起止时间，移除最后一段恢复未设置状态。 */
    function add(slot?: Pick<Slot, "from" | "to">): void {
      const line = document.createElement("div");
      line.className = "athlete-slot";
      line.innerHTML = `<input type="time" aria-label="${label}开始" required value="${esc(slot?.from)}"> 至
        <input type="time" aria-label="${label}结束" required value="${esc(slot?.to)}">
        <button type="button" aria-label="移除此时段">×</button>`;
      line.querySelector("button")!.onclick = () => {
        line.remove();
        if (!slots.querySelector("input")) reset("", []);
      };
      slots.insertBefore(line, slots.lastChild);
    }
    /** 只在可训练日创建必填时间控件。 */
    function reset(value: string, intervals: Pick<Slot, "from" | "to">[]): void {
      mode.value = value;
      slots.replaceChildren();
      if (value !== "open") return;
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "＋ 添加时段";
      button.onclick = () => add();
      slots.append(button);
      if (intervals.length) intervals.forEach(add);
      else add();
    }
    /** 本地时间按星期存储，不转成 UTC 时间戳。 */
    function read(): Slot[] {
      return Array.from(slots.querySelectorAll(".athlete-slot"), line => {
        const [from, to] = Array.from(line.querySelectorAll("input"));
        return { weekday: index + 1, from: from.value, to: to.value };
      });
    }
    const existing = p.availability.filter(slot => slot.weekday === index + 1);
    reset(existing.length ? "open" : p.days_off.includes(index + 1) ? "off" : "", existing);
    mode.onchange = () => reset(mode.value, []);
    return { mode, read, reset };
  });
  fields.querySelector<HTMLButtonElement>("#copy-week")!.onclick = () => {
    if (days.slice(1, 5).some(day => day.mode.value) && !confirm("覆盖周二至周五当前的可训练时间？")) return;
    for (const day of days.slice(1, 5)) day.reset(days[0].mode.value, days[0].read());
  };
  return () => {
    const availability = days.flatMap(day => day.read());
    for (const slot of availability) {
      if (slot.from >= slot.to) throw new Error(weekdays[slot.weekday - 1] + "的结束时间需晚于开始时间。");
      if (availability.some(other => other !== slot && other.weekday === slot.weekday && slot.from < other.to && other.from < slot.to))
        throw new Error(weekdays[slot.weekday - 1] + "的可训练时段有重叠。");
    }
    const speed = (number("paceMin", 60000) ?? 0) + (number("paceSec", 1000) ?? 0);
    if (!speed && (field("paceMin").value || field("paceSec").value)) throw new Error("每公里用时应大于零，未知可留空。");
    return { preferences: { availability, days_off: days.flatMap((d, i) => d.mode.value === "off" ? [i + 1] : []),
      venues: Array.from(fields.querySelectorAll<HTMLInputElement>('[name="venue"]:checked'), el => el.value),
      allow_double: field("double").value ? field("double").value === "yes" : null, max_days: number("days"), easy_pace_ms_per_km: speed || null } };
  };
}
