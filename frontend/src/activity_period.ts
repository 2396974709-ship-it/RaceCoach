/** 展示服务端确定的当地训练时段，限制复选框的可用范围。 */

export const periodLabels = {
  night: "凌晨", early: "早上", morning: "上午", afternoon: "下午", evening: "晚上", unknown: "时间待确认",
} as const;

/** 时段按一天中的展示顺序排列，缺失开始时间的活动放最后。 */
export type ActivityPeriod = keyof typeof periodLabels;
export const activityPeriods = Object.keys(periodLabels) as ActivityPeriod[];

/** 归课入口的一次选择范围，仅限某一天的某个时段。 */
export interface SelectionScope {
  day: string;
  period: ActivityPeriod;
}

/** 只允许勾选同一天、同一显示时段的活动。 */
export function withinScope(scope: SelectionScope | null, day: string, period: ActivityPeriod): boolean {
  return scope !== null && scope.day === day && scope.period === period;
}
