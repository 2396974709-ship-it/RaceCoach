"""为本机知识导入、查询和维护提供命令入口，复用正式知识表。"""

import argparse
import json
from pathlib import Path

from racecoach.domain.knowledge import EVENTS, PURPOSES
from racecoach.domain.knowledge_notes import prepare_training_notes
from racecoach.storage.database import DEFAULT_CONFIG, prepare_database
from racecoach.storage.knowledge import import_knowledge, rebuild_knowledge_index, withdraw_knowledge
from racecoach.storage.knowledge_search import search_knowledge


def add_knowledge_commands(parser: argparse.ArgumentParser) -> None:
    """注册知识库子命令。指定的 MySQL 连接配置适用于本次整个操作。"""
    parser.add_argument("--db", type=Path, default=DEFAULT_CONFIG, help="MySQL 客户端配置文件")
    actions = parser.add_subparsers(dest="knowledge_action", required=True)
    notes = actions.add_parser("import-notes", help="导入 UTF-8 训练笔记")
    notes.add_argument("file", type=Path, help="训练.md 原文件")
    notes.add_argument("--outline", type=Path, help="带原笔记行号和校验值的整理版")
    notes.add_argument("--sample-sections", type=int, help="只取前若干节，仅用于另指定的试跑数据库")
    package = actions.add_parser("import", help="导入已准备好的知识资料 JSON")
    package.add_argument("file", type=Path)
    search = actions.add_parser("search", help="按一至五条短语检索本地资料")
    search.add_argument("queries", nargs="+", help="把每条短语作为一个参数传入")
    search.add_argument("--event", action="append", default=[], type=int, choices=sorted(EVENTS))
    search.add_argument("--purpose", choices=sorted(PURPOSES), default="knowledge")
    search.add_argument("--keyword-only", action="store_true", help="仅用关键词检索，便于对照排名")
    search.add_argument("--json", action="store_true", help="输出包含片段编号和引用位置的 JSON")
    actions.add_parser("build-vectors", help="在本机增量生成知识库向量")
    vector = actions.add_parser("vector-search", help="只按语义检索，不与关键词排名混合")
    vector.add_argument("query", help="一句完整的问题，至多 200 字")
    vector.add_argument("--top-k", type=int, default=20)
    vector.add_argument("--phase", help="只查指定训练阶段")
    vector.add_argument("--event", action="append", default=[], type=int, choices=sorted(EVENTS))
    vector.add_argument("--purpose", choices=sorted(PURPOSES), default="knowledge")
    vector.add_argument("--json", action="store_true")
    withdraw = actions.add_parser("withdraw", help="撤回一份来源或其一段资料")
    withdraw.add_argument("source_key")
    withdraw.add_argument("--chunk-id")
    actions.add_parser("rebuild-index", help="从当前资料重建本地索引")
    classify = actions.add_parser("classify", help="预览当前资料的多标签分类")
    classify.add_argument("--apply", action="store_true", help="核对版本后将分类写入原片段")
    classify.add_argument("--deepseek", action="store_true", help="把获准且难分类的片段交给 DeepSeek 辅助分类")


def _show_search(result: dict, *, json_output: bool) -> None:
    """把统一的检索结果输出为可阅读的原文和出处，也支持自动化使用 JSON。"""
    if json_output:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if result["status"] == "knowledge_gap":
        print("没有找到可用资料。")
    for hit in result["data"]["hits"]:
        status = "已核对" if hit["evidence_status"] == "verified" else "扫描识别" if "pdf_page" in hit else "原文"
        score = f" · 相似度 {hit['similarity']:.4f}" if "similarity" in hit else ""
        print(f"\n[{status}{score}] {hit['title']} · {hit['locator']} · {hit['id']}")
        print(hit["excerpt"])
    for warning in result["warnings"]:
        print(f"\n{warning}")


def run_knowledge(args: argparse.Namespace) -> None:
    """运行一个知识库命令，文件解析完成之后再打开写事务。"""
    match args.knowledge_action:
        case "classify":
            from racecoach.application.knowledge_tags import classify_library
            from racecoach.adapters.chat_model import DeepSeekChatModel, configured_chat_model

            model = configured_chat_model() if args.deepseek else None
            if args.deepseek and not isinstance(model, DeepSeekChatModel):
                raise ValueError("请先配置 DeepSeek API Key。")
            result = classify_library(args.db, apply=args.apply, model=model)
        case "build-vectors" | "vector-search":
            # 只有主动使用向量功能时才加载可选依赖。普通查询不启动模型。
            try:
                from racecoach.storage.knowledge_vector import build_vectors, search_vectors
                prepare_database(args.db)
                if args.knowledge_action == "vector-search":
                    result = search_vectors(args.db, args.query, events_m=args.event, purpose=args.purpose,
                                            phase=args.phase, top_k=args.top_k)
                    _show_search(result, json_output=args.json)
                    return
                result = build_vectors(args.db)
            except ImportError as exc:
                raise RuntimeError("无法加载向量依赖，请安装 requirements-vector.txt。") from exc
        case "search":
            prepare_database(args.db)
            _show_search(search_knowledge(args.db, args.queries, events_m=args.event, purpose=args.purpose,
                                          allow_background=True, hybrid=not args.keyword_only),
                         json_output=args.json)
            return
        case "import-notes" | "import":
            if args.knowledge_action == "import-notes":
                if args.sample_sections is not None and args.db.resolve() == DEFAULT_CONFIG.resolve():
                    raise ValueError("试跑请先用 --db 指定单独的数据库，以免替换正式笔记。")
                document = prepare_training_notes(args.file, outline_path=args.outline,
                                                  sample_sections=args.sample_sections)
            else:
                document = json.loads(args.file.read_text(encoding="utf-8-sig"))
            prepare_database(args.db)
            result = import_knowledge(args.db, document)
        case "withdraw":
            result = withdraw_knowledge(args.db, args.source_key, chunk_id=args.chunk_id)
        case "rebuild-index":
            result = rebuild_knowledge_index(args.db)
    print(json.dumps(result, ensure_ascii=False, indent=2))
