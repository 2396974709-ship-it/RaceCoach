"""执行后端高驰同步：固定日期范围，分批读活动，再分别读体能和负荷。"""
#去高驰查什么
import logging
import pymysql
import time
from datetime import date, datetime, time as day_time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx2 as httpx

from racecoach.adapters.coros_mcp import (
    REGIONS, CorosAuthorizationExpired, CorosError, call_mcp, initialize, open_client, refresh_tokens,
)
from racecoach.domain.coros_data import (
    ACTIVITY_METRICS, CorosFormatError, activity_page, detail_data, fitness_data, parse_laps, select_laps, training_load_data,
)
from racecoach.storage.coros import read_connection
from racecoach.storage.coros_sync import SyncStorage
from racecoach.storage.sync_jobs import Lease, SyncJobs, SyncStateError, digest, now_utc, stamp

logger = logging.getLogger(__name__)
RECORD_LIMIT = 20


class CorosReader:
    """整次同步共用一个 MCP 连接。每个请求前续租，最多在收到 401 后重试一次。"""

    def __init__(self, client, connection, jobs: SyncJobs, lease: Lease, bound: dict, tokens: dict):
        """保存本次执行权、授权信息和网络客户端，首次查询时再协商协议。"""
        self.client, self.connection, self.jobs, self.lease = client, connection, jobs, lease
        self.bound, self.tokens = bound, tokens
        self.protocol = None
        self.number = 1
        self.available: set[str] | None = None

    def _refresh(self):
        """确认仍在使用原高驰连接，再刷新并成对保存新的令牌。"""
        with self.connection.lock:
            self.jobs.renew(self.lease, "refreshing_credentials")
            current = read_connection(self.jobs.db_path)
            if not current or current["account_ref"] != self.bound["account_ref"]:
                raise SyncStateError("coros_connection_changed", "高驰连接已变更，本次同步停止。")
            self.tokens = refresh_tokens(self.client, self.tokens)
            # 高驰可能轮换刷新令牌，必须把新的一对一起保存。
            self.connection.credentials.save(self.bound["credential_ref"], self.tokens)
        self.protocol = None

    def _read_once(self, tool: str, args: dict):
        """先准备高驰连接，再把工具名和查询参数交给 call_mcp 发出去。"""
        if self.protocol is None:
            self.jobs.renew(self.lease, "opening_coros")
            self.protocol = initialize(self.client, self.tokens)
        self.jobs.renew(self.lease, tool)
        self.number += 1
        method, params = ("tools/list", args) if tool == "tools/list" else (
            "tools/call", {"name": tool, "arguments": args})
        try:
            return call_mcp(self.client, f"{self.tokens['issuer']}/mcp", self.tokens["access_token"],
                            self.number, method, params, self.protocol)
        except ValueError as error:
            raise CorosFormatError(f"高驰 {tool} 返回的内容无法解析。") from error

    def check_tools(self) -> None:
        """每次同步读取一次完整目录。目录暂时不可读时仍尝试已知的只读接口。"""
        names, params = set(), {}
        try:
            # 限制异常游标造成的重复查询。只有完整目录才能证明某个工具确实缺失。
            for _ in range(10):
                page = self.read("tools/list", params)
                tools = page.get("tools")
                if not isinstance(tools, list) or any(
                    not isinstance(t, dict) or not isinstance(t.get("name"), str) for t in tools
                ):
                    return
                names.update(t["name"] for t in tools)
                cursor = page.get("nextCursor")
                if not cursor:
                    self.available = names
                    return
                if not isinstance(cursor, str) or cursor == params.get("cursor"):
                    return
                params = {"cursor": cursor}
        except (CorosError, httpx.HTTPError, ValueError) as error:
            if stop_all(error):
                raise
            logger.warning("高驰工具目录暂不可用，直接核对各查询结果")

    def read(self, tool: str, args: dict):
        """执行调用方指定的一条查询，例如查某段日期的活动。

        使用当前账号的令牌。令牌即将到期时先续期，遇到 401 时按条件续期重试一次。
        """
        if self.available is not None and tool not in self.available:
            raise CorosError(f"当前高驰工具目录未提供 {tool}。")
        expires = self.tokens.get("expires_at")
        # 为查询留出 60 秒余量。已主动续期的请求若仍被拒绝，直接提示重连。
        refreshed = isinstance(expires, (int, float)) and expires <= time.time() + 60
        if refreshed:
            self._refresh()
        try:
            return self._read_once(tool, args)
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 401:
                raise
            if not refreshed:
                self._refresh()
                try:
                    return self._read_once(tool, args)
                except httpx.HTTPStatusError as retry_error:
                    if retry_error.response.status_code != 401:
                        raise
            raise CorosAuthorizationExpired("高驰授权已失效，请重新连接高驰。") from None


def describe_error(error: Exception) -> dict:
    """把同步异常转成接口可返回的错误编号和简短提示。"""
    if isinstance(error, SyncStateError):
        return {"code": error.code, "message": str(error)}
    if isinstance(error, CorosAuthorizationExpired):
        return {"code": "coros_reconnect_required", "message": str(error)}
    if isinstance(error, CorosFormatError):
        return {"code": "coros_invalid_response", "message": str(error)}
    if isinstance(error, httpx.TimeoutException):
        return {"code": "coros_timeout", "message": "高驰响应超时，已保存的批次可在下次同步时继续。"}
    if isinstance(error, httpx.TransportError):
        return {"code": "coros_network_error", "message": "无法连接高驰，请检查网络后重试。"}
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status == 429:
            return {"code": "coros_rate_limited", "message": "高驰暂时限制了查询次数，请稍后再同步。"}
        if status == 403:
            return {"code": "coros_forbidden", "message": "本次高驰授权没有查询权限，请检查账号授权。"}
        return {"code": "coros_upstream_error", "message": f"高驰服务返回 HTTP {status}，请稍后重试。"}
    if isinstance(error, CorosError):
        return {"code": "coros_upstream_error", "message": str(error)}
    if isinstance(error, (OSError, pymysql.Error)):
        return {"code": "coros_storage_error", "message": "无法读取或保存本地数据，请检查数据库和 Windows 凭据。"}
    if isinstance(error, (ValueError, TypeError)):
        return {"code": "coros_invalid_response", "message": "高驰返回的数据格式无法识别。"}
    logger.error("高驰同步出现未分类错误（%s）。", type(error).__name__)
    return {"code": "sync_failed", "message": "同步未完成，可以重试。已保存的数据仍在本机。"}


def stop_all(error: Exception) -> bool:
    """判断某项错误是否使余下的同步工作也应停止。"""
    return describe_error(error)["code"] in {
        "coros_reconnect_required", "coros_connection_changed", "sync_lease_expired",
        "coros_rate_limited", "coros_storage_error", "sync_failed",
    }


class CorosSync:
    """串起手动同步的日期选择、远程读取、本机保存和结果汇报。"""
    def __init__(self, db_path, connection, *, direct: bool):
        """将同步工作接到当前连接、任务状态和数据库存储。"""
        self.jobs = SyncJobs(db_path)
        self.storage = SyncStorage(self.jobs)
        self.connection, self.direct = connection, direct

    def enqueue(self, key: str, request_id: str, start: date | None, end: date | None, *, backfill: bool = False) -> str:
        """从本机取得账号、时区和上次进度，确定要查哪几天，再登记任务。"""
        bound = read_connection(self.jobs.db_path)
        if not bound:
            raise SyncStateError("coros_not_connected", "请先连接高驰账号。")
        try:
            zone = ZoneInfo(bound["timezone"])
        except ZoneInfoNotFoundError:
            raise SyncStateError("invalid_sync_range", "本地档案的时区无法识别。") from None
        today = now_utc().astimezone(zone).date()
        if (start is None) != (end is None) or (start and end and not start <= end <= today):
            raise SyncStateError("invalid_sync_range", "请同时填写起止日期。结束日期不能早于开始日期或晚于今天。")

        # 使用账号当地日期，补查不改变普通同步的进度。
        if backfill:
            if start:
                raise SyncStateError("invalid_sync_range", "补查近十二周不能另选日期。")
            start, end = today - timedelta(days=83), today
        # 重试可能已跨午夜，去重按用户请求的模式判断，不用重新计算的日期。
        requested = {"backfill": True} if backfill else {
            "start_date": start.isoformat() if start else None, "end_date": end.isoformat() if end else None,
        }
        # 指定日期的补查单独记录进度，避免它改变下次普通同步的起点。
        stream = "activities_backfill" if start else "activities"
        prior = self.storage.progress(bound["account_ref"], stream)
        # 上次中断优先继续原窗口，活动和进度始终在同一事务提交。
        if not start and prior.get("next_date"):
            start, end = date.fromisoformat(prior["start_date"]), date.fromisoformat(prior["end_date"])
        elif not start:
            end = today
            # 含首尾两天。首查含 84 天，后续重查上次范围末尾的 7 天并补到今天。
            start = (date.fromisoformat(prior["end_date"]) - timedelta(days=6)
                     if prior.get("end_date") else today - timedelta(days=83))
            start = min(start, today)

        begin, finish = start.isoformat(), end.isoformat()
        # 只有日期窗口一致，才复用上次保存的下一天。
        resume = prior.get("next_date") if (prior.get("start_date"), prior.get("end_date")) == (begin, finish) else None
        end_at = datetime.combine(end + timedelta(days=1), day_time.min, tzinfo=zone) - timedelta(milliseconds=1)
        return self.jobs.enqueue(bound["account_ref"], request_id, key, requested, {
            "account_ref": bound["account_ref"], "timezone": zone.key,
            "start_date": begin, "end_date": finish, "next_date": resume or begin,
            "activity_stream": stream, "run_end_at": stamp(end_at),
        })

    def run(self, job_id: str):
        """凭任务编号领取工作，查高驰、保存结果，最后记下各项是否完成。"""
        lease = self.jobs.claim(job_id)  #从数据库读出任务输入，并记录这次由谁执行、执行权到什么时候
        if lease is None:
            # 本次没有领到执行资格，例如这份任务已被领取。
            return
        sections = {}
        issues = {}
        activities = {"new": 0, "updated": 0, "unchanged": 0, "unidentified": 0, "detail_missing": 0, "in_progress": 0}
        try:
            bound = read_connection(self.jobs.db_path)
            if not bound or bound["account_ref"] != lease.inputs["account_ref"]:
                raise SyncStateError("coros_connection_changed", "高驰连接已变更，本次同步停止。")
            tokens = self.connection.credentials.read(bound["credential_ref"])
            if not tokens or tokens.get("issuer") != bound["issuer"] or tokens.get("issuer") not in REGIONS.values():
                raise CorosAuthorizationExpired("找不到当前高驰账号的有效凭据，请重新连接。")
            with open_client(direct=self.direct) as client:
                reader = CorosReader(client, self.connection, self.jobs, lease, bound, tokens)
                reader.check_tools()
                try:
                    self._activities(reader, lease, activities, issues)
                    status = ("partial" if activities["detail_missing"] or activities["unidentified"] else
                              "ok" if any(activities.values()) else "empty")
                    sections["activities"] = {"status": status, **activities}
                except Exception as error:
                    sections["activities"] = {"status": "failed", **activities, **describe_error(error)}
                    if stop_all(error):
                        raise
                if issues:
                    sections["activities"]["issues"] = issues
                    sections["activities"]["message"] = " ".join(
                        f"{name}未取到 {issue['count']} 条。{issue['message']}" for name, issue in issues.items())
                # EvoLab 共用一个工具，体能概览与七日负荷分别读取和保存。
                for stream, args, parser in (
                    ("fitness", {"section": "overview"}, fitness_data),
                    ("training_load", {"section": "trainingLoad", "days": 7}, training_load_data),
                ):
                    try:
                        data = parser(reader.read("queryEvoLab", args))
                        saved = self.storage.snapshot(lease, stream, data)
                        sections[stream] = {"status": "ok" if data is not None else "empty", "snapshot_added": saved}
                    except Exception as error:
                        sections[stream] = {"status": "failed", **describe_error(error)}
                        if stop_all(error):
                            raise
        except Exception as error:
            for section in ("activities", "fitness", "training_load"):
                sections.setdefault(section, {"status": "failed", **describe_error(error)})
        # 空结果也是一次有效查询。任务层用 succeeded 表示拿到有效结果，outcome 再区分是否完整。
        complete = any(section["status"] in {"ok", "empty", "partial"} for section in sections.values())
        outcome = ("partial" if complete and any(part["status"] in {"failed", "partial"} for part in sections.values())
                   else "success" if complete else "failed")
        summary = {"success": "高驰同步完成。", "partial": "已保存可用数据，有部分内容未能同步。", "failed": "高驰同步未完成。"}[outcome]
        self.jobs.finish(lease, "succeeded" if complete else "failed", {
            "outcome": outcome, "summary": summary, "streams": sections,
            "date_range": {key: lease.inputs[key] for key in ("start_date", "end_date")},
            "final_report": {"goal": "同步高驰数据", "outcome": outcome, "summary": summary},
        })

    def _activities(self, reader, lease: Lease, counts: dict, issues: dict):
        """一次挑出最多 7 天交给 _windows 查询。

        每收到一段已查清的活动，补读详情并一起保存。保存后累加新增和更新等条数。
        """
        zone = ZoneInfo(lease.inputs["timezone"])
        begin, end = date.fromisoformat(lease.inputs["next_date"]), date.fromisoformat(lease.inputs["end_date"])
        while begin <= end:
            through = min(begin + timedelta(days=6), end)
            for last_day, page in self._windows(reader, zone, begin, through):
                ready = []
                for item in page.records:
                    if self._prepare(reader, lease.inputs["account_ref"], item, issues):
                        ready.append(item)
                    else:
                        counts["in_progress"] += 1
                saved = self.storage.activity_batch(lease, ready, page.unidentified, last_day)
                for key, value in saved.items():
                    counts[key] += value
            begin = through + timedelta(days=1)

    def _windows(self, reader, zone: ZoneInfo, begin: date, end: date):
        """让 read() 查询 begin 到 end 的高驰活动，两端日期都查。

        如果高驰说还有记录，或返回条数达到上限，就把日期段拆小重查。
        缩到一天仍可能漏记录时报告错误，不把那天记成已查完。
        """
        result = reader.read("querySportRecords", {
            "startDate": begin.strftime("%Y%m%d"), "endDate": end.strftime("%Y%m%d"), "limit": RECORD_LIMIT,
        })
        page = activity_page(result, zone)
        if page.more or page.count >= RECORD_LIMIT:
            # 高驰的 limit 是单次返回上限。达到上限时缩小日期范围，不能按查全处理。
            if begin == end:
                raise SyncStateError("coros_activity_truncated", "单日活动达到高驰返回上限，未推进同步位置。")
            mid = begin + (end - begin) // 2
            yield from self._windows(reader, zone, begin, mid)
            yield from self._windows(reader, zone, mid + timedelta(days=1), end)
        else:
            if any(not begin.isoformat() <= row["data"].get("coros_reported_date", row["local_date"]) <= end.isoformat()
                   for row in page.records + page.unidentified):
                raise CorosFormatError("高驰返回了日期范围之外的活动，未推进同步位置。")
            yield end, page

    def _prepare(self, reader, account: str, item: dict, issues: dict) -> bool:
        """用一堂活动的编号补查详情。高驰说活动仍在进行时返回 False，本次先跳过。"""
        data = item["data"]
        # 先对列表字段计算指纹，再补旧明细。列表没变化且明细取过时，可省去重复请求。
        signature = digest(item)
        prior = self.storage.prior_activity(account, item["external_id"])
        data["coros_listing_hash"] = signature
        for field in ("coros_training_load", "segments", "coros_lap_groups", "average_pace_ms_per_km", *ACTIVITY_METRICS):
            if data.get(field) is None and prior.get(field) is not None:
                data[field] = prior[field]
        if (prior.get("coros_listing_hash") == signature and prior.get("detail_status") == "ok"
                and prior.get("coros_detail_version") == 2):
            data["detail_status"] = "ok"
            data["coros_detail_version"] = 2
            return True
        if data["sport_type"] is None:
            data["detail_status"] = "unavailable"
            self._issue(issues, "活动指标", CorosFormatError("高驰活动列表缺少运动类型。"))
            return True

        args = {"labelId": item["external_id"], "sportType": data["sport_type"]}
        missing = []
        try:
            metrics, completed = detail_data(reader.read("queryActivitySummary", args))
            if not completed:
                return False
            data.update(metrics)
        except (CorosError, CorosFormatError, httpx.HTTPError) as error:
            self._issue(issues, "活动指标", error)
            missing.append("summary")

        # 分圈只依赖列表中的编号和运动类型。指标失败时也要尝试，反过来亦然。
        if data["kind"] == "run":
            try:
                groups = parse_laps(reader.read("queryActivityLapData", args))
                if groups is None:
                    raise CorosFormatError("高驰分圈格式无法识别。")
                data["coros_lap_groups"] = groups
                laps = select_laps(groups, item["distance_m"])
                if laps:
                    data["segments"] = laps
                else:
                    data.pop("segments", None)
            except (CorosError, CorosFormatError, httpx.HTTPError) as error:
                self._issue(issues, "分圈", error)
                missing.append("laps")

        # 失败原因只进同步报告，避免临时报错文字不同导致活动版本反复增加。
        if missing:
            data["detail_status"] = "unavailable"
            data["missing_details"] = missing
        else:
            data["detail_status"] = "ok"
            data["coros_detail_version"] = 2
        return True

    @staticmethod
    def _issue(issues: dict, section: str, error: Exception) -> None:
        """按明细类别记录失败数及首个原因。授权失效、限流等全局错误仍立即停止。"""
        if stop_all(error):
            raise error
        issue = issues.setdefault(section, {"count": 0, **describe_error(error)})
        issue["count"] += 1
