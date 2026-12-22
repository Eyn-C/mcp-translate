"""mcp-translate —— chunked translation state machine for MCP clients.

Form A: the agent (e.g. the model inside Cherry Studio) does the translating;
this server owns the deterministic state machine: chunking, glossary, rolling
summary, consistency checks, progress bookkeeping. The model is handed at most
one chunk + summary + glossary per turn, so conversation length cannot degrade
translation quality, and job state survives across sessions.

Tools:
  open_job            start (or resume) a translation job; chunks source server-side
  next_chunk          fetch the current pending chunk with context
  submit_translation  submit a chunk's translation; server runs QC checks
  job_status          progress and per-chunk status
  export_job          export finished translation (md/txt)
  add_glossary        add/override glossary terms mid-job

State: one JSON file per job under MCP_TRANSLATE_HOME
(default %LOCALAPPDATA%\\mcp-translate\\jobs). Plain JSON on purpose: debuggable.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP

APP_HOME = Path(
    os.environ.get(
        "MCP_TRANSLATE_HOME",
        Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".mcp-translate")))
        / "mcp-translate",
    )
)
JOBS_DIR = APP_HOME / "jobs"
EXPORTS_DIR = APP_HOME / "exports"

mcp = FastMCP("mcp-translate")


# ---------------------------------------------------------------- storage

def _jobs_dir() -> Path:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    return JOBS_DIR


def _job_path(job_id: str) -> Path:
    return _jobs_dir() / f"{job_id}.json"


def _read(job_id: str) -> dict | None:
    p = _job_path(job_id)
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


_load = _read  # alias used by tool handlers


def _write(job: dict) -> None:
    job["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    p = _job_path(job["id"])
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


_load = _read  # alias: tool code refers to the loader as _load


# ---------------------------------------------------------------- chunking

_PARA_SPLIT = re.compile(r"\n\s*\n")


def _split_paragraphs(text: str) -> list[str]:
    return [p for p in _PARA_SPLIT.split(text) if p.strip()]


def build_chunks(text: str, max_chars: int) -> list[list[str]]:
    """Pack paragraphs into chunks at paragraph boundaries; never split a
    paragraph unless it alone exceeds 1.5*max_chars (then split at sentences).
    Returns list of chunks, each a list of paragraph strings."""
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    for para in _split_paragraphs(text):
        pieces = [para]
        if len(para) > max_chars * 1.5:
            sents = [s for s in re.split(r"(?<=[。！？!?])\s*|(?<=[.!?])\s+(?=[A-Z\"'(])", para) if s.strip()]
            pieces = sents or [para]
        for piece in pieces:
            if cur and cur_len + len(piece) + 1 > max_chars:
                chunks.append(cur)
                cur, cur_len = [], 0
            cur.append(piece)
            cur_len += len(piece) + 1
    if cur:
        chunks.append(cur)
    return chunks


# ---------------------------------------------------------------- QC checks

def _qc(src_paras: list[str], trans: str, glossary: dict, target_lang: str) -> list[dict]:
    findings: list[dict] = []
    t_paras = [p for p in _PARA_SPLIT.split(trans) if p.strip()]
    if len(t_paras) != len(src_paras):
        findings.append({
            "level": "error", "kind": "para_mismatch",
            "detail": f"source has {len(src_paras)} paragraphs, translation has {len(t_paras)}",
        })
    else:
        for i, (sp, tp) in enumerate(zip(src_paras, t_paras), 1):
            if not tp.strip():
                findings.append({"level": "error", "kind": "empty_paragraph", "detail": f"paragraph {i} is empty"})
    if target_lang.startswith("zh"):
        for i, tp in enumerate(t_paras, 1):
            cjk = len(re.findall(r"[一-鿿]", tp))
            latin = len(re.findall(r"[A-Za-z]", tp))
            if latin > 40 and cjk / max(latin, 1) < 0.3:
                findings.append({
                    "level": "warn", "kind": "suspect_untranslated",
                    "detail": f"paragraph {i}: latin={latin} cjk={cjk} (untranslated residue?)",
                })
    src_low = "\n".join(src_paras).lower()
    for term, tgt in glossary.items():
        if term.lower() in src_low and tgt.lower() not in trans.lower():
            findings.append({
                "level": "error", "kind": "glossary_miss",
                "detail": f"term {term!r} appears in source but {tgt!r} missing from translation",
            })
    src_nws = len(re.sub(r"\s", "", "\n".join(src_paras)))
    tr_nws = len(re.sub(r"\s", "", trans))
    if src_nws:
        ratio = tr_nws / src_nws
        if ratio < 0.25 or ratio > 0.85:
            findings.append({
                "level": "warn", "kind": "length_ratio",
                "detail": f"translation/source non-space char ratio {ratio:.2f} outside 0.25-0.85",
            })
    return findings


# ---------------------------------------------------------------- tools

@mcp.tool()
def open_job(title: str, source_text: str = "", source_path: str = "",
             target_lang: str = "zh-CN", style_guide: str = "",
             glossary: dict | None = None, chunk_chars: int = 1200) -> dict:
    """Open (or resume) a translation job. Provide source_text OR source_path.
    Chunks the source at paragraph boundaries server-side. Returns job_id,
    chunk count and a per-chunk plan. Re-opening an unfinished job with the
    same title resumes it (state survives across chat sessions)."""
    for jf in _jobs_dir().glob("*.json"):
        data = json.loads(jf.read_text(encoding="utf-8"))
        if data.get("title") == title and not data.get("done"):
            return {"ok": True, "job_id": data["id"], "resumed": True,
                    "chunks_total": len(data["chunks"]),
                    "next_index": _cursor(data),
                    "note": "unfinished job with same title resumed"}

    if bool(source_text) == bool(source_path):
        return {"ok": False, "error": "provide exactly one of source_text / source_path"}
    if source_path:
        p = Path(source_path)
        if not p.exists():
            return {"ok": False, "error": f"file not found: {source_path}"}
        text = p.read_text(encoding="utf-8", errors="replace")
    else:
        text = source_text
    if not text.strip():
        return {"ok": False, "error": "source is empty"}

    chunks = build_chunks(text, chunk_chars)
    job = {
        "id": uuid.uuid4().hex[:10],
        "title": title,
        "target_lang": target_lang,
        "style_guide": style_guide,
        "glossary": glossary or {},
        "chunk_chars": chunk_chars,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "done": False,
        "chunks": [{"index": i, "source": "\n\n".join(paras),
                    "para_count": len(paras),
                    "chars": sum(len(p) for p in paras)}
                   for i, paras in enumerate(chunks)],
        "translations": {},
    }
    _write(job)
    return {"ok": True, "job_id": job["id"], "resumed": False,
            "chunks_total": len(chunks), "next_index": 0,
            "note": "loop: next_chunk -> translate -> submit_translation"}


@mcp.tool()
def next_chunk(job_id: str) -> dict:
    """Return the current pending chunk: original text, paragraph count,
    approved glossary, rolling summary of previously translated chunks, and
    any open findings from the last submission."""
    job = _load(job_id)
    idx = _cursor(job)
    if idx is None:
        return {"ok": True, "finished": True,
                "note": "all chunks submitted; call export_job"}
    chunk = job["chunks"][idx]
    return {"ok": True, "job_id": job_id, "index": idx,
            "chunks_total": len(job["chunks"]),
            "source": chunk["source"], "para_count": chunk["para_count"],
            "chars": chunk["chars"], "glossary": job["glossary"],
            "summary": _rolling_summary(job, idx),
            "style_guide": job["style_guide"]}


def _cursor(job: dict) -> int | None:
    for i in range(len(job["chunks"])):
        if str(i) not in job["translations"]:
            return i
    return None


def _rolling_summary(job: dict, idx: int, limit: int = 240) -> str:
    """Server-side template extraction: first sentence of first paragraph of
    each of the last two submitted translations. No model spend."""
    parts = []
    for j in range(max(0, idx - 2), idx):
        rec = job["translations"].get(str(j))
        if not rec:
            continue
        paras = [p for p in _PARA_SPLIT.split(rec["text"]) if p.strip()]
        first = paras[0].strip() if paras else ""
        sent = re.split(r"(?<=[。！？!?])|(?<=[.!?])\s+", first)
        parts.append(sent[0].strip()[:120])
    return " / ".join(parts)[:limit]


@mcp.tool()
def submit_translation(job_id: str, chunk_index: int, text: str) -> dict:
    """Submit a chunk translation. Server runs deterministic QC: paragraph
    alignment, empty paragraphs, untranslated residue, glossary misses,
    length ratio. Findings are advisory; resubmit the same index to revise."""
    job = _load(job_id)
    paras_src = [p for p in _PARA_SPLIT.split(job["chunks"][chunk_index]["source"]) if p.strip()]
    findings = _qc(paras_src, text, job["glossary"], job["target_lang"])
    level = "error" if any(f["level"] == "error" for f in findings) else (
        "warn" if findings else "ok")
    job["translations"][str(chunk_index)] = {
        "text": text, "status": level, "findings": findings,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _write(job)
    return {"ok": True, "status": level, "findings": findings,
            "next_index": _cursor(job)}


@mcp.tool()
def job_status(job_id: str) -> dict:
    """Progress plus per-chunk QC status."""
    job = _load(job_id)
    total = len(job["chunks"])
    done = len(job["translations"])
    flagged = [i for i, r in sorted(job["translations"].items(), key=lambda kv: int(kv[0]))
               if r["status"] != "ok"]
    return {"ok": True, "title": job["title"], "done": done, "total": total,
            "qc_flagged": flagged, "finished": done == total}


@mcp.tool()
def export_job(job_id: str, out_path: str = "", fmt: str = "md") -> dict:
    """Concatenate submitted translations in chunk order and write to disk."""
    job = _load(job_id)
    if fmt not in ("md", "txt"):
        raise ValueError("fmt must be md or txt")
    missing = [i for i in range(len(job["chunks"])) if str(i) not in job["translations"]]
    parts = [job["translations"][str(i)]["text"].strip()
             for i in range(len(job["chunks"])) if str(i) in job["translations"]]
    body = "\n\n".join(parts)
    if fmt == "md":
        body = f"# {job['title']}\n\n> exported {time.strftime('%Y-%m-%d %H:%M:%S')}; " \
               f"{len(parts)}/{len(job['chunks'])} chunks" + \
               (f"; missing {missing}" if missing else "") + "\n\n" + body
    out = Path(out_path) if out_path else EXPORTS_DIR / f"{job_id}-export.{fmt}"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(body, encoding="utf-8")
    return {"ok": True, "path": str(out), "exported": len(parts), "missing": missing}


@mcp.tool()
def add_glossary(job_id: str, pairs: dict) -> dict:
    """Add or override glossary terms (source -> target)."""
    job = _load(job_id)
    job["glossary"].update(pairs)
    _write(job)
    return {"ok": True, "glossary_size": len(job["glossary"])}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()