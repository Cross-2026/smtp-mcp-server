"""
管理命令行（审批 / 查询 / 独立 worker）。

审批必须由人在服务器主机上执行，而不是暴露成 MCP 工具 —— 否则 Agent 可以自己审批自己的群发请求，
审批队列就失去意义。

用法示例：
    smtp-mcp-admin list --status pending
    smtp-mcp-admin show <task_id>
    smtp-mcp-admin approve <task_id> --by 张三
    smtp-mcp-admin reject  <task_id> --by 张三 --reason "收件人名单有误"
    smtp-mcp-admin cancel  <task_id> --by 张三
    smtp-mcp-admin bounces [--task-id <task_id>]
    smtp-mcp-admin worker            # 单独运行调度器（可与 MCP 服务分离部署）
任何子命令加 --json 输出 JSON。
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
from typing import Any, Dict, List, Optional

from src.config import Settings
from src.main import build_context
from src.models.enums import TaskStatus
from src.utils.logger import setup_logging


# ----------------------------------------------------------------------
# 输出辅助
# ----------------------------------------------------------------------
def _print_table(rows: List[Dict[str, Any]], columns: List[str]) -> None:
    """简易等宽表格（中文按 2 列宽计算）。"""
    if not rows:
        print("(无记录)")
        return

    def width(s: str) -> int:
        return sum(2 if ord(c) > 0x2E80 else 1 for c in s)

    cells = [[str(r.get(c, "")) for c in columns] for r in rows]
    widths = [max(width(c), *(width(row[i]) for row in cells)) for i, c in enumerate(columns)]
    sep = "-+-".join("-" * w for w in widths)
    print(sep)
    print(" | ".join(c.ljust(w) for c, w in zip(columns, widths)))
    print(sep.replace("-", "=").replace("+", "+"))
    for row in cells:
        print(" | ".join(v.ljust(w) for v, w in zip(row, widths)))
    print(sep)


def _emit(args: argparse.Namespace, data: Any, columns: Optional[List[str]] = None) -> None:
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    elif columns:
        _print_table(data, columns)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _require_by(args: argparse.Namespace) -> str:
    """审批 / 拒绝 / 取消必须记录操作人。"""
    if not args.by:
        sys.exit("必须通过 --by 指定操作人（写入审计日志）")
    return args.by


# ----------------------------------------------------------------------
# 子命令
# ----------------------------------------------------------------------
def cmd_list(args: argparse.Namespace, ctx) -> None:
    status = TaskStatus(args.status.lower()) if args.status else None
    rows = ctx.repo.list_tasks(status, args.limit)
    _emit(args, rows, ["task_id", "status", "kind", "recipient_count", "total_count", "subject", "created_at"])


def cmd_show(args: argparse.Namespace, ctx) -> None:
    info = ctx.queue.get_status(args.task_id)
    if info is None:
        sys.exit(f"任务 {args.task_id} 不存在")
    info["recipient_counts"] = info.get("recipient_counts")
    info["events"] = ctx.repo.list_events(args.task_id)
    if not args.json:
        info["subject_preview"] = info.get("subject", "")[:60]
    _emit(args, info)


def cmd_approve(args: argparse.Namespace, ctx) -> None:
    by = _require_by(args)
    ok = ctx.queue.approve(args.task_id, by)
    if not ok:
        sys.exit(f"审批失败：任务 {args.task_id} 不存在或不在 pending 状态")
    print(f"已审批通过 {args.task_id}（操作人：{by}），后台调度器将开始发送")


def cmd_reject(args: argparse.Namespace, ctx) -> None:
    by = _require_by(args)
    ok = ctx.queue.reject(args.task_id, by, args.reason or "")
    if not ok:
        sys.exit(f"拒绝失败：任务 {args.task_id} 不存在或不在 pending 状态")
    print(f"已拒绝 {args.task_id}（操作人：{by}）")


def cmd_cancel(args: argparse.Namespace, ctx) -> None:
    by = _require_by(args)
    ok = ctx.queue.cancel(args.task_id, by, args.reason or "")
    if not ok:
        sys.exit(f"取消失败：任务 {args.task_id} 不存在或已在发送 / 已结束")
    print(f"已取消 {args.task_id}（操作人：{by}）")


def cmd_bounces(args: argparse.Namespace, ctx) -> None:
    rows = ctx.repo.list_bounces(args.task_id, args.limit)
    _emit(args, rows, ["task_id", "email", "error_code", "error_message", "created_at"])


def cmd_tools(args: argparse.Namespace, ctx) -> None:
    """
    列出 MCP 服务注册的工具（直接读取服务端对象，不经过 HTTP，服务无需启动）。
    加 --json 输出完整的 inputSchema，便于在 WorkBuddy 等客户端里核对参数。
    """
    import asyncio
    import json

    from src.main import create_server

    tools = asyncio.run(create_server(ctx).list_tools())
    if args.json:
        print(json.dumps([t.model_dump(mode="json") for t in tools], ensure_ascii=False, indent=2))
        return
    for t in tools:
        schema = t.input_schema if hasattr(t, "input_schema") else {}
        required = schema.get("required", [])
        props = schema.get("properties", {})
        print(f"\n▶ {t.name}")
        print(f"  说明: {t.description}")
        for name, spec in props.items():
            req = "必填" if name in required else "可选"
            default = spec.get("default")
            suffix = f"，默认 {default!r}" if default is not None and default != "" else ""
            # 可选参数在 schema 里是 anyOf（如 ["array","null"]），展开显示更直观
            if "anyOf" in spec:
                kind = "/".join(s.get("type", "object") for s in spec["anyOf"])
            else:
                kind = spec.get("type", "object")
            print(f"  - {name}（{kind}，{req}{suffix}）")


def cmd_worker(args: argparse.Namespace, ctx) -> None:
    """独立调度进程：Ctrl+C 优雅退出（等待当前批次收尾，未发完的任务回到队列）。"""
    def _on_signal(*_: Any) -> None:
        print("\n收到退出信号，等待当前批次结束后停止…", file=sys.stderr)
        ctx.queue.stop_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_signal)
    print("独立 worker 启动，按 Ctrl+C 停止")
    ctx.queue.run_dispatcher("standalone-worker")


# ----------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="smtp-mcp-admin", description="SMTP MCP Server 管理命令行")
    p.add_argument("--json", action="store_true", help="以 JSON 输出")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("list", help="列出任务")
    s.add_argument("--status", help="按状态过滤，如 pending")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("show", help="查看任务详情")
    s.add_argument("task_id")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("approve", help="审批通过")
    s.add_argument("task_id")
    s.add_argument("--by", required=True, help="操作人")
    s.set_defaults(func=cmd_approve)

    s = sub.add_parser("reject", help="审批拒绝")
    s.add_argument("task_id")
    s.add_argument("--by", required=True, help="操作人")
    s.add_argument("--reason", default="", help="拒绝原因")
    s.set_defaults(func=cmd_reject)

    s = sub.add_parser("cancel", help="取消未发送的任务")
    s.add_argument("task_id")
    s.add_argument("--by", required=True, help="操作人")
    s.add_argument("--reason", default="")
    s.set_defaults(func=cmd_cancel)

    s = sub.add_parser("bounces", help="查看退信 / 失败记录")
    s.add_argument("--task-id", dest="task_id", default=None)
    s.add_argument("--limit", type=int, default=100)
    s.set_defaults(func=cmd_bounces)

    s = sub.add_parser("worker", help="独立运行调度器")
    s.set_defaults(func=cmd_worker)

    s = sub.add_parser("tools", help="列出 MCP 工具及其参数（--json 输出完整 schema）")
    s.set_defaults(func=cmd_tools)
    return p


def main(argv: Optional[List[str]] = None) -> None:
    args = build_parser().parse_args(argv)
    st = Settings()
    setup_logging("WARNING", None, json_console=False)
    ctx = build_context(st)
    args.func(args, ctx)


if __name__ == "__main__":
    main()
