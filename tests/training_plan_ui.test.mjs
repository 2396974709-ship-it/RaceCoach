/** 使用 Node 内置测试工具运行编译后的排课页面，不访问真实账号、数据库或模型。 */
import test from "node:test";
import assert from "node:assert/strict";
import {setImmediate} from "node:timers/promises";

/** 仅模拟排课入口和结果展示需要的 DOM 能力。 */
class Element {
  children = [];
  dataset = {};
  classList = {add() {}, remove() {}};
  textContent = "";
  /** 保存选择项的可读文字和值。 */
  constructor(text = "", value = text) { this.text = text; this.value = value; }
  /** 拼接目录或训练详情。 */
  append(...nodes) { this.children.push(...nodes); }
  /** 按浏览器默认行为选中第一项。 */
  replaceChildren(...nodes) {
    this.children = nodes;
    this.selectedOptions = nodes.slice(0, 1);
    this.value = nodes[0]?.value || "";
  }
  /** 周次下拉框追加选项。 */
  add(option) { this.append(option); }
  /** 判断结果容器是否有可显示内容。 */
  get childElementCount() { return this.children.length; }
  /** 记录对话框已打开。 */
  showModal() { this.open = true; }
  /** 测试只检查文本，不解析 HTML 或布局。 */
  setAttribute() {}
  /** 汇总所有子节点显示的文字。 */
  read() { return this.textContent + this.children.map(c => c.read()).join(""); }
}

const elements = new Map();
/** 相同编号始终返回同一个模拟元素。 */
function element(id) {
  if (!elements.has(id)) elements.set(id, new Element());
  return elements.get(id);
}
globalThis.document = { getElementById:element, querySelector:s=>element(s.slice(1)), createElement:()=>new Element() };
globalThis.window = {addEventListener() {}, setTimeout() {}};
globalThis.Option = Element;
const {preparePlan} = await import("../frontend/dist/training_plan.js");
const goals = [{id:"G", primary_event_m:800, next_date:"2030-01-02", entries:[]}];
const result = element("plan-result");
const status = element("plan-status");
const success = {status:"pass", model:"test", phases:[], sources:[], notices:["恢复提醒"],
  weeks:[{week:1,objective:"首周目标",basis:"测试依据"}], checks:[{week:1,training_days:0,hard_days:0}],
  sessions:[{week:1,date:"2030-01-01",kind:"rest",reason:"旧结果",blocks:[]}]};

/** 通过确认弹窗触发生成，等到本轮模拟网络请求处理完毕。 */
async function submit() {
  element("plan-start").onclick();
  const dialog = element("plan-confirm");
  dialog.returnValue = "generate";
  dialog.onclose();
  await setImmediate();
}

test("通过、待核对、未完成、网络超时和过期响应互不覆盖", async () => {
  let response = success, progress = {}, posts = 0;
  /** 只读状态与付费请求分开计数。 */
  globalThis.fetch = async (_, options) => {
    if (options.method !== "POST") return Response.json(progress);
    posts++;
    if (response instanceof Error) throw response;
    return Response.json(await response);
  };
  preparePlan(goals, "2030-01-01");
  await submit();
  assert.match(result.read(), /旧结果/);
  assert.match(result.read(), /恢复提醒/);
  response = {status:"needs_review", start:"2030-01-01", end:"2030-01-02", weeks_count:1, gaps:["复核超时"]};
  await submit();
  assert.match(result.read(), /待核对/);
  assert.doesNotMatch(result.read(), /旧结果/);
  response = {status:"incomplete", stage:"daily_plan", gaps:["缺依据"]};
  await submit();
  assert.match(result.read(), /每日排课未完成/);
  response = new Error("timeout");
  await submit();
  assert.ok(result.hidden && !result.childElementCount);
  progress = {stage:"review_sessions"};
  await submit();
  assert.equal(posts, 4);
  assert.match(status.textContent, /未重复提交/);
  progress = {};
  const delayed = Promise.withResolvers();
  response = delayed.promise;
  await submit();
  preparePlan([{...goals[0], version:2}], "2030-01-01");
  delayed.resolve(success);
  await setImmediate();
  assert.equal(posts, 5);
  assert.ok(result.hidden && !result.childElementCount);
});


/** 计时课仍显示每趟时长，估距只显示一次合计，缺少来源时不显示虚构米数。 */
test("工作段合计估距与计时要求分开显示", async () => {
  const timed = {type:"running", sets:1, reps_per_set:5, duration_s:360,
    target:{unit:"rpe", min:4, max:5, basis:"自评"}, between_reps:{mode:"walk", duration_s:60}};
  const session = {week:1, date:"2030-01-01", kind:"training", purpose:"LT1", duration_s:2040,
    blocks:[{...timed, estimated_m:[6000, 6200], pace_source:"近14天3堂可比跑"}]};
  globalThis.fetch = async (_, options) => Response.json(options.method === "POST"
    ? {...success, sessions:[session]} : {});
  preparePlan(goals, "2030-01-01");
  await submit();
  assert.match(result.read(), /5 趟 × 6/);
  assert.match(result.read(), /工作段合计约 6000–6200 米（近14天3堂可比跑）/);
  session.blocks = [timed];
  await submit();
  assert.match(result.read(), /工作段只统计时间/);
  assert.doesNotMatch(result.read(), /6000/);
});


/** 刷新和重新进入只读取同一重点目标的本机结果，绝不隐式启动模型。 */
test("恢复中断进度与已保存计划时不提交生成请求", async () => {
  const requests = [];
  let saved = {status:"paused", completed_weeks:12};
  globalThis.fetch = async (url, options) => {
    requests.push([String(url), options.method || "GET"]);
    return Response.json(saved);
  };
  preparePlan(goals, "2030-01-02");
  await setImmediate();
  assert.equal(element("plan-start").textContent, "继续生成");
  assert.match(status.textContent, /12 周/);
  // 缺口之后的周也可成功。刷新须显示缺失周，不能让人误以为前 16 周连续完成。
  saved = {status:"paused", completed_weeks:16, pending_weeks:[13]};
  preparePlan(goals, "2030-01-02");
  await setImmediate();
  assert.match(status.textContent, /完成 16 周。第 13 周待补齐/);
  saved = success;
  preparePlan(goals, "2030-01-02");
  await setImmediate();
  assert.match(result.read(), /旧结果/);
  assert.equal(requests.length, 3);
  assert.ok(requests.every(([url, method]) => method === "GET" && url.includes("/schedule/saved?focus=")));
});


/** 复核尚未结束时先读本地草稿，复核未通过时仍可查看课程和错误位置。 */
test("草稿、复核失败和正式通过三种展示状态彼此独立", async () => {
  const draft = {...success, status:"needs_review", resumable:true, gaps:["复核中断"]};
  let saved = draft;
  globalThis.fetch = async () => Response.json(saved);
  preparePlan(goals, "2030-01-03");
  await setImmediate();
  assert.match(result.read(), /完整草稿.*复核未完成/);
  assert.match(result.read(), /旧结果/);
  assert.match(result.read(), /请勿按此草稿训练/);
  assert.equal(element("plan-start").textContent, "继续复核");
  saved = {...draft, resumable:false, gaps:["第 1 周 2030-01-01 第 1 段 · 缺少依据"]};
  preparePlan(goals, "2030-01-03");
  await setImmediate();
  assert.match(result.read(), /复核未通过/);
  assert.match(result.read(), /第 1 段 · 缺少依据/);
  assert.match(result.read(), /旧结果/);
  assert.doesNotMatch(result.read(), /已通过模型复核/);
  saved = success;
  preparePlan(goals, "2030-01-03");
  await setImmediate();
  assert.match(result.read(), /已通过模型复核/);
  assert.doesNotMatch(result.read(), /复核未通过|请勿按此草稿训练/);
});
