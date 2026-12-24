#!/usr/bin/env python3
"""CLI driver for mcp-translate: feed a chunk, take the translation, feed the next.

server.py already owns the state machine — chunking, glossary, QC, rejects,
deferral, export.  This script is only the mouth: it loops
pull_chunk() → ask an OpenAI-compatible model → deliver(), so a pure
translation model that cannot call tools can still drive a book end to end.

    python translate.py --title "书名" --source book.txt \
        --api http://127.0.0.1:8081/v1 --model hy-mt --chunk-chars 6000

State lives exactly where the MCP server puts it, so a job started here can be
finished from Cherry Studio, and vice versa.  The server stays the referee:
this script never decides that a translation is good.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import server  # noqa: E402  (needs the path above)

TARGET_NAMES = {
    "zh-CN": "简体中文", "zh-cn": "简体中文", "zh": "中文",
    "zh-TW": "繁体中文", "zh-tw": "繁体中文",
    "en": "English", "ja": "日本語", "ko": "한국어",
    "fr": "法语", "de": "德语", "ru": "俄语", "es": "西班牙语",
}


def target_name(code: str) -> str:
    return TARGET_NAMES.get(code, code)


def build_prompt(chunk: str, glossary: dict, prev_tail: str, target: str,
                 style: str, system_prompt: str) -> str:
    """One user message, in the shape these MT models are trained on.

    Kept plain on purpose: the prompt states the rules once, then the server's
    `fix` tells the model exactly what it got wrong.  Two referees — a prompt
    and a checker — that disagree only confuse the model.
    """
    parts: list[str] = []
    if glossary:
        parts.append("参考下面的翻译：")
        parts.extend("%s 翻译成 %s" % (k, v) for k, v in glossary.items())
        parts.append("")

    rules = [
        "正文里不出现英文单词、英文缩写或拉丁字母",
        "人名、地名、机构名、自造词按读音音译，首次出现可用括号补出原词",
        "保持原文的段落数量与顺序，不加解释、不加小标题",
    ]
    if style.strip():
        rules.insert(0, "译文风格：%s" % style.strip())
    parts.append("翻译要求：" + "；".join(rules) + "。")

    if prev_tail.strip():
        parts.append("")
        parts.append("上文末尾（仅供衔接语气，不要翻译）：")
        parts.append(prev_tail.strip())

    if system_prompt.strip():
        # only meaningful for chat models; MT models ignore a system role, so it
        # goes into the user turn where nothing can drop it
        parts.append("")
        parts.append(system_prompt.strip())

    parts.append("")
    parts.append("将以下文本翻译为%s，注意只需要输出翻译后的结果，不要额外解释：" % target)
    parts.append("")
    parts.append(chunk)
    return "\n".join(parts)


def call_model(api: str, model: str, prompt: str, args) -> str:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": args.temp,
        "top_p": args.top_p,
        "top_k": args.top_k,
        "repeat_penalty": args.repeat,
        "max_tokens": args.max_tokens,
        "stream": False,
    }
    req = urllib.request.Request(
        api.rstrip("/") + "/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=args.timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    msg = data["choices"][0]["message"]
    text = (msg.get("content") or "").strip()
    if not text and msg.get("reasoning_content"):
        raise RuntimeError("只返回了推理内容，没有译文")
    return text


def export_paths(out) -> list[str]:
    """`export` may be a dict of fmt→path, a path string, or a nested dict."""
    found: list[str] = []

    def walk(node):
        if isinstance(node, str):
            if node.strip():
                found.append(node)
        elif isinstance(node, dict):
            for v in node.values():
                walk(v)
        elif isinstance(node, (list, tuple)):
            for v in node:
                walk(v)

    walk(out)
    return [p for p in dict.fromkeys(found) if os.sep in p or "/" in p]


def main() -> int:
    ap = argparse.ArgumentParser(description="chunk-by-chunk translation driver")
    ap.add_argument("--title", required=True)
    ap.add_argument("--source", help="source text file (utf-8)")
    ap.add_argument("--source-text", help="source text inline")
    ap.add_argument("--target-lang", default="zh-CN")
    ap.add_argument("--style", default="", help="风格要求，如：文学小说，书面语")
    ap.add_argument("--chunk-chars", type=int, default=6000,
                    help="chars per chunk；MT 模型上下文 8k token 时别超过 6000")
    ap.add_argument("--api", default=os.environ.get("TRANSLATE_API",
                                                    "http://127.0.0.1:8080/v1"))
    ap.add_argument("--model", default=os.environ.get("TRANSLATE_MODEL", "hy-mt"))
    ap.add_argument("--system", default="", help="额外系统提示词（对话模型用）")
    ap.add_argument("--temp", type=float, default=0.4)
    ap.add_argument("--top-p", type=float, default=0.6)
    ap.add_argument("--top-k", type=int, default=20)
    ap.add_argument("--repeat", type=float, default=1.05)
    ap.add_argument("--max-tokens", type=int, default=8192)
    ap.add_argument("--max-tries", type=int, default=3, help="每块最多送几次")
    ap.add_argument("--limit", type=int, default=0, help="收下 N 块后停（0=译完）")
    ap.add_argument("--resume", action="store_true",
                    help="接着最近未完成的任务跑，不开新任务")
    ap.add_argument("--force", action="store_true", help="同源也另开新任务")
    ap.add_argument("--no-export", action="store_true")
    ap.add_argument("--timeout", type=int, default=1800)
    ap.add_argument("--dry", action="store_true", help="只打印第一块的提示词")
    args = ap.parse_args()

    job_id = ""
    if args.resume:
        # pull_chunk("") resolves the pinned/newest unfinished job itself; an
        # empty id here keeps that resolution in one place instead of copying it
        print("接着最近未完成的任务跑")
    else:
        src_text = args.source_text or ""
        if args.source:
            src_text = Path(args.source).read_text(encoding="utf-8", errors="replace")
        if not src_text.strip():
            print("需要 --source / --source-text，或用 --resume", file=sys.stderr)
            return 2
        out = server.open_job(args.title, source_text=src_text,
                              target_lang=args.target_lang,
                              style_guide=args.style,
                              chunk_chars=args.chunk_chars,
                              auto_export=not args.no_export,
                              force=args.force)
        if not out.get("ok"):
            print(json.dumps(out, ensure_ascii=False, indent=1), file=sys.stderr)
            return 1
        job_id = out["job_id"]
        print("任务 %s（%s）" % (job_id, "续跑" if out.get("resumed") else "新建"))
    target = target_name(args.target_lang)
    accepted = 0
    while True:
        chunk = server.pull_chunk(job_id)
        if not chunk.get("ok"):
            print(json.dumps(chunk, ensure_ascii=False, indent=1), file=sys.stderr)
            return 1
        if chunk.get("finished"):
            print("全书完成：%s" % chunk.get("progress"))
            for path in export_paths(chunk.get("export")):
                print("导出：%s" % path)
            return 0

        ticket = chunk["ticket"]
        source = chunk.get("source", "")
        prompt = build_prompt(source, chunk.get("glossary") or {},
                              chunk.get("prev_tail", ""), target, args.style,
                              args.system)
        if args.dry:
            print(prompt[:3000])
            return 0

        print("[%s] 送模型 %d 字符、术语 %d 条" % (
            chunk.get("progress", "?"), len(source),
            len(chunk.get("glossary") or {})), flush=True)

        settled = False
        for attempt in range(1, args.max_tries + 1):
            t0 = time.time()
            try:
                text = call_model(args.api, args.model, prompt, args)
            except (urllib.error.URLError, TimeoutError, OSError, RuntimeError,
                    ValueError, KeyError) as exc:
                print("  第 %d 次调用出错：%s" % (attempt, exc), flush=True)
                time.sleep(2)
                continue
            if not text:
                print("  第 %d 次拿到空译文" % attempt, flush=True)
                continue

            res = server.deliver(ticket=ticket, text=text)
            if not res.get("ok"):
                print("  deliver 报错：%s" % (res.get("error") or res), flush=True)
                break
            if res.get("accepted") or res.get("already_accepted"):
                accepted += 1
                extra = "（强制收下）" if res.get("forced") else ""
                print("  收下 %d 字符，%.1fs，进度 %s%s" % (
                    len(text), time.time() - t0, res.get("progress", "?"), extra),
                    flush=True)
                settled = True
                break
            if res.get("deferred"):
                print("  本块被服务端判为多次不过，已移到队尾：%s"
                      % (res.get("note") or ""), flush=True)
                settled = True
                break
            fix = (res.get("fix") or "").strip()
            print("  被拒（第 %s 次）：%s" % (res.get("attempts", attempt), fix[:400]),
                  flush=True)
            prompt = (build_prompt(source, chunk.get("glossary") or {},
                                   chunk.get("prev_tail", ""), target, args.style,
                                   args.system)
                      + "\n\n上一次的译文被拒收，原因：" + fix
                      + "\n请逐条改正后重新输出这一整块的译文，只输出译文。")

        if not settled:
            print("  这一块没定下来，先停下，免得在同一块上打转", flush=True)
            print("  下一块用 --resume 继续", flush=True)
            return 3

        if args.limit and accepted >= args.limit:
            print("已收下 %d 块，按 --limit 停在这里" % accepted)
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
