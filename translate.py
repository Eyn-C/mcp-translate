#!/usr/bin/env python3
"""Terminal driver for mcp-translate: the same loop the MCP server runs for
start_run(), printed to stdout instead of published through a tool.

    python translate.py --title "书名" --source book.txt \
        --api http://127.0.0.1:8081/v1 --model hy-mt --chunk-chars 6000 \
        --param top_k=20 --param repeat_penalty=1.05

Nothing about the book, the endpoint or the chunking is baked in here: they are
flags, or the TRANSLATE_* environment variables. The loop, the prompt and the
referee live in server.py, so a fix made for the CLI is a fix for the client and
vice versa. State is shared: a run started here can be finished in Cherry
Studio, and the other way round.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import server  # noqa: E402  (needs the path above)


def _typed(raw: str):
    """--param k=v: keep numbers numbers, leave the rest as text."""
    low = raw.strip().lower()
    if low in ("true", "false"):
        return low == "true"
    for cast in (int, float):
        try:
            return cast(raw)
        except ValueError:
            pass
    return raw


def parse_params(pairs, base: dict) -> dict:
    out = dict(base)
    for pair in pairs or []:
        if "=" not in pair:
            raise SystemExit("--param 需要 k=v 形式，收到：%s" % pair)
        key, _, value = pair.partition("=")
        out[key.strip()] = _typed(value)
    return out


def export_paths(node) -> list[str]:
    """`export` may be {fmt: path}, a path, or nested — collect the files written.

    Only things that look like a written file count: the receipt also carries
    human sentences and the whole markdown header, and walking every string in it
    printed that header to the log one line at a time, each labelled a path.
    """
    found: list[str] = []

    def walk(item):
        if isinstance(item, str):
            s = item.strip()
            if s and "\n" not in s and s.lower().endswith((".md", ".txt")):
                found.append(s)
        elif isinstance(item, dict):
            for value in item.values():
                walk(value)
        elif isinstance(item, (list, tuple)):
            for value in item:
                walk(value)

    walk(node)
    return list(dict.fromkeys(found))


def printer(verbose: bool):
    def on_event(ev: dict) -> None:
        kind = ev.get("kind")
        if kind == "chunk":
            if ev.get("unit") == "paragraph":
                print("[%s] 送模型 %d 字符、%d 段、术语 %d 条（逐段翻）" % (
                    ev.get("progress", "?"), ev.get("chars", 0),
                    ev.get("paras", 0), ev.get("terms", 0)), flush=True)
            else:
                print("[%s] 送模型 %d 字符、术语 %d 条" % (
                    ev.get("progress", "?"), ev.get("chars", 0),
                    ev.get("terms", 0)), flush=True)
        elif kind == "accepted":
            print("  收下 %d 字符，%ss，进度 %s%s" % (
                ev.get("chars", 0), ev.get("secs", "?"), ev.get("progress", "?"),
                "（强制收下）" if ev.get("forced") else ""), flush=True)
        elif kind == "rejected":
            print("  被拒（第 %s 次）：%s" % (ev.get("attempts", "?"),
                                          (ev.get("fix") or "")[:400]), flush=True)
        elif kind == "deferred":
            print("  服务端判定多次不过，已移到队尾：%s" % (ev.get("note") or ""),
                  flush=True)
        elif kind == "error":
            print("  第 %s 次出错：%s" % (ev.get("attempt", "?"), ev.get("error")),
                  flush=True)
        elif kind == "finished":
            print("全书完成：%s" % ev.get("progress"), flush=True)
        elif verbose:
            print("  %s" % json.dumps(ev, ensure_ascii=False)[:300], flush=True)

    return on_event


def main() -> int:
    ap = argparse.ArgumentParser(description="chunk-by-chunk translation driver")
    ap.add_argument("--title", default="", help="任务名，缺省取文件名")
    ap.add_argument("--source", help="源文件（utf-8）")
    ap.add_argument("--source-text", help="直接给源文")
    ap.add_argument("--target-lang", default="zh-CN")
    ap.add_argument("--style", default="", help="风格要求，如：文学小说，书面语")
    ap.add_argument("--chunk-chars", type=int,
                    default=int(os.environ.get("TRANSLATE_CHUNK_CHARS") or 6000),
                    help="每块字符数（默认 6000；8k 上下文的 MT 模型别调大）")
    ap.add_argument("--context-mode", default="lean", choices=("lean", "full"),
                    help="lean 只给上块尾部，full 给更多上文")
    ap.add_argument("--pause-every", type=int, default=0,
                    help="每 N 块停一次（0=不停）")
    ap.add_argument("--api", default=os.environ.get("TRANSLATE_API")
                    or "http://127.0.0.1:8080/v1")
    ap.add_argument("--model", default=os.environ.get("TRANSLATE_MODEL") or "")
    ap.add_argument("--system", default="", help="额外系统提示词（对话模型用）")
    ap.add_argument("--param", action="append", metavar="k=v",
                    help="采样参数，原样进请求体，可多次：--param top_k=20")
    ap.add_argument("--max-tries", type=int, default=server.DRIVER_TRIES,
                    help="同一块最多试几次，之后移到队尾")
    ap.add_argument("--limit", type=int, default=0, help="收下 N 块后停（0=译完）")
    ap.add_argument("--resume", action="store_true", help="接着最近未完成的任务")
    ap.add_argument("--force", action="store_true",
                    help="同源也另开任务；或强占被别的 runner 持有的任务")
    ap.add_argument("--no-export", action="store_true")
    ap.add_argument("--dry", action="store_true", help="只打印第一块的提示词")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    sampling = parse_params(args.param, {})

    job_id = ""
    if not args.resume:
        source_text = args.source_text or ""
        if args.source:
            source_text = Path(args.source).read_text(encoding="utf-8", errors="replace")
        title = args.title.strip() or (Path(args.source).stem if args.source else "")
        if not source_text.strip() and not title:
            print("需要 --title 与 --source / --source-text，或用 --resume",
                  file=sys.stderr)
            return 2
        if source_text.strip():
            opened = server.open_job(title or "untitled", source_text=source_text,
                                     target_lang=args.target_lang, style_guide=args.style,
                                     chunk_chars=args.chunk_chars,
                                     context_mode=args.context_mode,
                                     pause_every=args.pause_every,
                                     auto_export=not args.no_export, force=args.force)
            if not opened.get("ok"):
                print(json.dumps(opened, ensure_ascii=False, indent=1), file=sys.stderr)
                return 1
            job_id = opened["job_id"]
            print("任务 %s（%s）" % (job_id, "续跑" if opened.get("resumed") else "新建"))
        else:
            job_id = title               # continue this book by title

    if args.dry:
        chunk = server.pull_chunk(job_id)
        if not chunk.get("ok"):
            print(json.dumps(chunk, ensure_ascii=False, indent=1), file=sys.stderr)
            return 1
        if chunk.get("finished"):
            print("已译完：%s" % chunk.get("progress"))
            return 0
        print(server._driver_prompt(chunk.get("source", ""),
                                    chunk.get("glossary") or {},
                                    chunk.get("prev_tail", ""),
                                    server._target_name(args.target_lang),
                                    args.style, args.system)[:3000])
        return 0

    if not args.model.strip():
        print("用 --model 指定模型名（端点上的模型 id），或设 TRANSLATE_MODEL",
              file=sys.stderr)
        return 2

    summary = server.run_job(
        job_id, api=args.api, model=args.model, target_lang=args.target_lang,
        style_guide=args.style, system_prompt=args.system, max_tries=args.max_tries,
        limit=args.limit, sampling=sampling, force=args.force,
        on_event=printer(args.verbose))

    for path in export_paths(summary.get("export")):
        print("导出：%s" % path)
    if summary.get("ok"):
        if summary.get("finished"):
            print("完成 %s，用时 %ss" % (summary.get("progress"), summary.get("secs")))
        else:
            print("已收下 %s 块，用时 %ss" % (summary.get("accepted"),
                                            summary.get("secs")))
        return 0
    print("未完成：%s" % (summary.get("error") or summary), file=sys.stderr)
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
