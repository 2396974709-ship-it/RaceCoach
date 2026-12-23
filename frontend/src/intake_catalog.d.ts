/** 训练选项由构建脚本从后端共用的 JSON 生成，此处声明浏览器模块的类型。 */

import type { Exercise } from "./intake_data.js";

/** 共用目录的可选动作及标签到业务值的对应关系。 */
declare const catalog: {
  exercises: Record<"strength" | "technique" | "conditioning", Exercise[]>;
  sprint_purposes: Record<string, string | null>;
  sprint_intensities: Record<string, number | string>;
  strength_goals: Record<string, string>;
};

export default catalog;
