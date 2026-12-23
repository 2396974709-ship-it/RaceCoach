"""提供建库、知识库维护、只读排课预览和本地服务启动命令。"""

import argparse
import json
import sys
import pymysql
from pathlib import Path

from racecoach.application.knowledge_cli import add_knowledge_commands, run_knowledge
from racecoach.storage.database import DEFAULT_CONFIG, migrate
from racecoach.adapters.chat_model import ChatModelError, DeepSeekChatModel, configured_chat_model


def _outline_progress(call: int, stage: str, activities: int) -> None:
    """进度写入标准错误，标准输出可单独保存 JSON。"""
    text = {"select": f"从 {activities} 堂课选择关键训练", "assess": "结合资料评估准备情况", "recent": f"核对 {activities} 堂课的分圈"}.get(stage, "生成训练提纲")
    if stage in ("review_overview", "review_sessions", "amend"):
        text = {"review_overview": "复核阶段安排和各周负荷", "review_sessions": "复核具体课程和恢复",
                "amend": "集中修正草稿中的必要问题"}[stage]
    if stage == "weekly_plan":
        text = f"制定第 {activities} 周起的训练目标和各项目的负荷方向"
    if stage == "fix_fields":
        text = "修正本批错误字段"
    if stage == "weekly_overview":
        text = f"制定第 {activities} 周起的负荷目标"
    if stage == "reconcile":
        text = f"复核第 {activities} 周的训练天数和跑量是否可行"
    if stage == "weekly_load":
        text = f"分配第 {activities} 周起的各训练目的负荷"
    if stage == "review":
        text = "按实际安排重新查证训练量、强度和恢复"
    if stage in ("schedule", "daily_plan"):
        text = f"安排计划第 {activities} 周"
    print(f"第 {call} 次请求，{text}", file=sys.stderr, flush=True)


def _outline(args: argparse.Namespace) -> None:
    """默认只显示本地汇总。只有显式选择云端才发送脱敏后的排课资料。"""
    from racecoach.application.plan_preview import preview
    from racecoach.storage.plan_inputs import read_plan_inputs

    if args.deepseek:
        model = configured_chat_model()
        if not isinstance(model, DeepSeekChatModel):
            raise ValueError("请先在 项目根目录下的 .env 配置 DEEPSEEK_API_KEY。")
        result = preview(args.db, model, focus=args.focus, progress=_outline_progress, daily=args.command == "schedule",
                         weekly=args.command in {"weekly", "allocate"})
    else:
        snapshot = read_plan_inputs(args.db, focus=args.focus)
        data = snapshot["data"]
        result = {"task": snapshot["task"], "weeks": data["weeks"], "sessions": len(data["activities"]),
                  "fitness_available": "fitness" in data["athlete"]}
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main() -> int:
    """解析命令并运行，返回供终端判断成败的退出状态。"""
    parser = argparse.ArgumentParser(prog="python -m racecoach", description="RaceCoach 本地应用")
    commands = parser.add_subparsers(dest="command", required=True)
    migrate_command = commands.add_parser("migrate", help="建立或检查数据库")
    migrate_command.add_argument("--db", type=Path, default=DEFAULT_CONFIG)
    serve_command = commands.add_parser("serve", help="启动本地页面和 API")
    serve_command.add_argument("--db", type=Path, default=DEFAULT_CONFIG)
    # 高驰授权、换令牌和同步共用同一路径。只改变高驰客户端，不改全局代理或模型网络。
    network = serve_command.add_mutually_exclusive_group()
    network.add_argument("--coros-direct", action="store_true", default=True, help="直连高驰（默认）")
    network.add_argument("--coros-proxy", dest="coros_direct", action="store_false",
                         help="高驰请求使用本机代理配置，适用于必须经过代理的网络")
    add_knowledge_commands(commands.add_parser("knowledge", help="导入、检索和维护本地知识库"))
    outline = commands.add_parser("outline", help="只读检查个人数据，按需向 DeepSeek 请求分析和训练提纲")
    outline.add_argument("--db", type=Path, default=DEFAULT_CONFIG)
    outline.add_argument("--focus", help="多个目标时指定重点 race_goal.id")
    outline.add_argument("--deepseek", action="store_true",
                         help="发送去标识的档案、赛程、分圈、心率、负荷和获准资料到 DeepSeek")
    weekly = commands.add_parser("weekly", help="生成提纲及周目标，不排每日训练")
    weekly.add_argument("--db", type=Path, default=DEFAULT_CONFIG)
    weekly.add_argument("--focus", help="指定重点比赛目标")
    weekly.add_argument("--deepseek", action="store_true", required=True,
                        help="同意向 DeepSeek 发送去标识备赛资料和授权原文，分批调用会产生费用")
    allocation = commands.add_parser("allocate", help="生成周目标并按训练目的分配负荷，到每日排课前停止")
    allocation.add_argument("--db", type=Path, default=DEFAULT_CONFIG)
    allocation.add_argument("--focus", help="指定重点比赛目标")
    allocation.add_argument("--deepseek", action="store_true", required=True,
                            help="同意向 DeepSeek 发送去标识备赛资料和授权原文，分批调用会产生费用")
    schedule = commands.add_parser("schedule", help="从真实档案生成提纲和逐日草稿，不保存或启用")
    schedule.add_argument("--db", type=Path, default=DEFAULT_CONFIG)
    schedule.add_argument("--focus", help="多个目标时指定重点 race_goal.id")
    schedule.add_argument("--deepseek", action="store_true", required=True,
                          help="同意向 DeepSeek 发送去标识训练、赛程、授权原文及相邻课表，分批调用会产生费用")
    args = parser.parse_args()

    try:
        # 独立实例只在默认配置已存在时启动。自备 MySQL 只读指定配置，不管理其进程。
        if args.db.resolve() == DEFAULT_CONFIG and DEFAULT_CONFIG.is_file():
            from racecoach.local_mysql import start
            start()
        match args.command:
            case "outline" | "weekly" | "allocate" | "schedule":
                _outline(args)
            case "migrate":
                migrate(args.db)
                print(f"数据库已就绪。{args.db}")
            case "knowledge":
                run_knowledge(args)
            case "serve":
                import uvicorn

                from racecoach.api.app import create_app

                app = create_app(args.db, coros_direct=args.coros_direct)
                # 授权回调的 URL 含一次性授权码，默认访问日志会记录整条 URL。
                uvicorn.run(app, host="127.0.0.1", port=8765, access_log=False, proxy_headers=False)
    except ChatModelError as error:
        parser.exit(1, f"模型请求未完成。{error.help_text or error}\n")
    except (OSError, RuntimeError, ValueError, pymysql.Error) as error:
        parser.exit(1, f"RaceCoach 无法完成本次操作。{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
