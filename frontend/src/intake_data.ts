/** 补录页面使用的动作目录、选项和分圈规则。 */

import catalog from "./intake_catalog.js";

/** 补录表单中的四类内容。 */
export type IntakeKind = "sprint" | "strength" | "technique" | "conditioning";

/** 动作的每组计量方式。 */
export type Measure = "reps" | "distance" | "duration";

/** 一行短跑或专项动作。数值先按表单原样保存，预览时核对。 */
export interface Entry {
  kind: IntakeKind;
  values: Record<string, string>;
}

/** 新增训练和补充已有活动共用的动作、全课用力和时长。 */
export interface IntakeDraft {
  entries: Entry[];
  rest: string[];
  strengthGoal: string;
  rpe: string;
  minutes: string;
  seconds: string;
  multiSprintConfirmed?: true;
  lapGroup?: string;
}

/** 同步记录和手动记录共用的七种运动名称。 */
export const sportNames = {
  run: "跑步", strength: "力量训练", technique: "技术训练", conditioning: "体能训练",
  cycling: "骑行", swimming: "游泳", other: "其他运动",
};

/** 动作目录条目，依次为编号、名称、每组计量方式、是否可记录负重和下拉框分区。 */
export type Exercise = [key: string, name: string, measure: Measure, weighted?: boolean, group?: string];

/** 一圈训练记录，距离用米，时长用毫秒。空值表示来源缺项。 */
export interface IntakeLap {
  segment_id: string;
  distance_m: number | null;
  duration_ms: number | null;
  phase?: "warmup" | "work" | "recovery" | "cooldown" | null;
  average_pace_ms_per_km?: number;
  average_heart_rate_bpm?: number;
  max_heart_rate_bpm?: number;
}

/** 单条活动已同步的首选分圈和全部可查看的分圈方案。 */
export interface ActivityLaps {
  segments: IntakeLap[];
  lap_groups: IntakeLap[][];
}

export const kindNames: Record<IntakeKind, string> = {
  sprint: "短跑", strength: "力量", technique: "技术", conditioning: "体能",
};

export const measures: Record<Measure, [label: string, unit: string]> = {
  reps: ["每组次数", "次"], distance: ["每组距离", "米"], duration: ["每组时长", "秒"],
};

export const exercises = catalog.exercises;
export const sprintPurposes = Object.keys(catalog.sprint_purposes);
export const sprintIntensities = Object.keys(catalog.sprint_intensities);
export const strengthGoals = Object.keys(catalog.strength_goals);

/** 将选择范围按休息圈分成数趟。起止圈从 1 开始，包含两端。 */
export function workRuns(laps: IntakeLap[], first: number, last: number, rest: Set<string>): IntakeLap[][] {
  const runs: IntakeLap[][] = [];
  let current: IntakeLap[] = [];
  for (const lap of laps.slice(first - 1, last)) {
    // 休息、热身和放松都作为边界，只有连续的跑动圈可以合起来。
    if (rest.has(lap.segment_id) || lap.phase === "recovery" || lap.phase === "warmup" || lap.phase === "cooldown") {
      if (current.length) runs.push(current);
      current = [];
    } else {
      current.push(lap);
    }
  }
  if (current.length) runs.push(current);
  return runs;
}
