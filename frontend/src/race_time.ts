/** 个人实测与比赛目标共用的成绩显示格式。 */

/** 用时保留百分秒，存在毫秒尾数时完整展示。 */
export function elapsed(ms: number, pace = false): string {
  const h = Math.floor(ms / 3600000);
  const m = Math.floor(ms / 60000) % 60;
  const s = (ms % 60000 / 1000).toFixed(pace ? 0 : ms % 10 ? 3 : 2);
  return (h ? h + ":" : "") + String(m).padStart(h ? 2 : 1, "0") + ":" + s.padStart(pace ? 2 : ms % 10 ? 6 : 5, "0");
}
