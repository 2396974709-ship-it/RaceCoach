/** 封装本机 JSON 接口和表单提交的通用错误。 */

/** 接口错误带有可展示的信息和业务编号，调用方可据此处理版本冲突。 */
export class ApiError extends Error {
  /** status 是 HTTP 状态，code 是后端业务编号，可以为空。 */
  constructor(message: string, readonly code?: string, readonly status?: number) {
    super(message);
  }
}

/** 返回本机高驰单条活动详情地址，供查看分圈和补录共用。 */
export function corosActivityPath(activityId: string): string {
  return `/api/v1/training/coros/${encodeURIComponent(activityId)}`;
}

/** 请求本机接口。表单写操作允许调用方保留原提交编号用于重试。 */
export async function api<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(path, { cache: "no-store", signal: AbortSignal.timeout(10000), ...options });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    const message = typeof error.detail === "string" ? error.detail : "本地服务无法处理这次请求，请核对后重试。";
    throw new ApiError(message, error.code, response.status);
  }
  return response.json();
}

/** 提交一份已核对的训练或档案表单。key 在同一次提交的重试中保持不变。 */
export function sendTraining<T>(path: string, key: string, body: string): Promise<T> {
  return api<T>(path, { method: "PUT", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body });
}

/** 给表单弹窗显示业务错误，网络超时等底层错误用简短提示替代。 */
export function requestMessage(error: unknown, fallback: string): string {
  return error instanceof ApiError ? error.message : fallback;
}
