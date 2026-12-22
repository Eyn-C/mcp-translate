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
  list_jobs           list known jobs (resume without remembering the title)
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


def _job(job_id: str) -> tuple[dict | None, dict | None]:
    """Load a job or return a structured error payload (never raises)."""
    try:
        job = _read(job_id)
    except (OSError, ValueError) as exc:
        return None, {"ok": False, "error": f"job file unreadable: {job_id} ({exc})"}
    if job is None:
        return None, {
            "ok": False,
            "error": f"job not found: {job_id}",
            "hint": "list_jobs() shows known job ids; open_job(title=...) "
                    "resumes an unfinished job with the same title",
        }
    return job, None


def _write(job: dict) -> None:
    job["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    job["done"] = _cursor(job) is None
    p = _job_path(job["id"])
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


# ---------------------------------------------------------------- chunking

_PARA_SPLIT = re.compile(r"\n\s*\n")


def _paragraphs(text: str) -> list[str]:
    return [p for p in _PARA_SPLIT.split(text) if p.strip()]


def build_chunks(text: str, max_chars: int) -> list[list[str]]:
    """Pack paragraphs into chunks at paragraph boundaries; never split a
    paragraph unless it alone exceeds 1.5*max_chars (then split at sentences).
    Returns list of chunks, each a list of paragraph strings."""
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    for para in _paragraphs(text):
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

_LATIN_WORD = re.compile(r"[A-Za-z0-9]")
_SPACE = re.compile(r"\s")

# QC keys off writing systems, not one specific language pair: what counts as
# "already in the target language" and what a sane length ratio looks like is a
# property of the scripts involved, so any direction works (zh<->en, ja<->ko,
# ru<->en, ar<->fr, ...). Add a language code to _LANG_SCRIPTS to support more.
_SCRIPTS: dict[str, re.Pattern] = {
    "han": re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]"),
    "kana": re.compile(r"[\u3040-\u30ff\u31f0-\u31ff]"),
    "hangul": re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]"),
    "latin": re.compile(r"[A-Za-z\u00c0-\u024f\u1e00-\u1eff]"),
    "cyrillic": re.compile(r"[\u0400-\u04ff\u0500-\u052f]"),
    "greek": re.compile(r"[\u0370-\u03ff\u1f00-\u1fff]"),
    "arabic": re.compile(r"[\u0600-\u06ff\u0750-\u077f\ufb50-\ufdff]"),
    "hebrew": re.compile(r"[\u0590-\u05ff\ufb1d-\ufb4f]"),
    "thai": re.compile(r"[\u0e00-\u0e7f]"),
    "devanagari": re.compile(r"[\u0900-\u097f]"),
}

_LANG_SCRIPTS: dict[str, set[str]] = {
    "zh": {"han"}, "yue": {"han"}, "ja": {"han", "kana"}, "ko": {"hangul"},
    "en": {"latin"}, "fr": {"latin"}, "de": {"latin"}, "es": {"latin"},
    "pt": {"latin"}, "it": {"latin"}, "nl": {"latin"}, "sv": {"latin"},
    "da": {"latin"}, "nb": {"latin"}, "no": {"latin"}, "fi": {"latin"},
    "pl": {"latin"}, "cs": {"latin"}, "sk": {"latin"}, "hu": {"latin"},
    "ro": {"latin"}, "tr": {"latin"}, "vi": {"latin"}, "id": {"latin"},
    "ms": {"latin"}, "tl": {"latin"}, "sw": {"latin"}, "ca": {"latin"},
    "ru": {"cyrillic"}, "uk": {"cyrillic"}, "bg": {"cyrillic"},
    "sr": {"cyrillic"}, "be": {"cyrillic"}, "mk": {"cyrillic"},
    "el": {"greek"},
    "ar": {"arabic"}, "fa": {"arabic"}, "ur": {"arabic"}, "ps": {"arabic"},
    "he": {"hebrew"}, "yi": {"hebrew"},
    "th": {"thai"},
    "hi": {"devanagari"}, "mr": {"devanagari"}, "ne": {"devanagari"},
}

_CJK_SCRIPTS = {"han", "kana", "hangul"}


def _script_counts(text: str) -> dict[str, int]:
    return {name: len(pat.findall(text)) for name, pat in _SCRIPTS.items()}


def _dominant_script(text: str) -> str:
    counts = _script_counts(text)
    best = max(counts, key=counts.get)
    return best if counts[best] else ""


def _target_scripts(target_lang: str) -> set[str]:
    code = target_lang.lower().replace("_", "-").split("-")[0]
    return _LANG_SCRIPTS.get(code, set())


def _contains_term(haystack: str, term: str) -> bool:
    """Substring for CJK terms, word-boundary match for latin/digit terms so
    that 'AI' does not match inside 'MAIL'."""
    if not term:
        return False
    t = term.lower()
    hay = haystack.lower()
    if _LATIN_WORD.search(t):
        pattern = r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])"
        return re.search(pattern, hay) is not None
    return t in hay


def _length_bounds(src_script: str, tgt_script: str) -> tuple[float, float]:
    """Non-space char ratio window for a script pair. CJK packs far more
    meaning per character than latin, so the window flips with the direction
    instead of assuming one fixed pair."""
    if not src_script or not tgt_script:
        return (0.20, 3.00)
    if src_script == tgt_script:
        return (0.60, 1.80) if src_script == "latin" else (0.50, 1.80)
    if src_script == "latin" and tgt_script in _CJK_SCRIPTS:
        return (0.20, 0.80)   # en/ru-romanised -> zh/ja/ko gets much shorter
    if src_script in _CJK_SCRIPTS and tgt_script == "latin":
        return (1.40, 4.50)   # zh/ja/ko -> latin gets much longer
    if src_script in _CJK_SCRIPTS and tgt_script in _CJK_SCRIPTS:
        return (0.50, 1.80)
    return (0.20, 3.00)


def _qc(src_paras: list[str], trans: str, glossary: dict, target_lang: str) -> list[dict]:
    findings: list[dict] = []
    t_paras = _paragraphs(trans)
    aligned = True
    if len(t_paras) != len(src_paras):
        # tolerate single-newline separators (a very common model habit)
        alt = [p for p in re.split(r"\n+", trans) if p.strip()]
        if len(alt) == len(src_paras):
            t_paras = alt
            findings.append({
                "level": "warn", "kind": "para_separator",
                "detail": "paragraphs separated by a single newline; "
                          "use a blank line between paragraphs",
            })
        else:
            aligned = False
            findings.append({
                "level": "error", "kind": "para_mismatch",
                "detail": f"source has {len(src_paras)} paragraphs, "
                          f"translation has {len(t_paras)}",
            })
    if aligned:
        blanks = [i for i, p in enumerate(_PARA_SPLIT.split(trans)) if not p.strip()]
        if blanks:
            findings.append({
                "level": "warn", "kind": "extra_blank_line",
                "detail": f"blank paragraph(s) at position(s) {blanks}",
            })
    src_joined = "\n".join(src_paras)
    src_script = _dominant_script(src_joined)
    tgt_scripts = _target_scripts(target_lang)
    if tgt_scripts:
        counts = _script_counts(trans)
        target_chars = sum(counts.get(s, 0) for s in tgt_scripts)
        foreign_chars = sum(n for s, n in counts.items() if s not in tgt_scripts)
        if foreign_chars > 40 and target_chars / max(foreign_chars, 1) < 0.3:
            findings.append({
                "level": "warn", "kind": "suspect_untranslated",
                "detail": f"{foreign_chars} chars outside target script "
                          f"{'/'.join(sorted(tgt_scripts))} vs {target_chars} inside "
                          f"(untranslated residue?)",
            })
    for term, tgt in glossary.items():
        if _contains_term(src_joined, term) and not _contains_term(trans, str(tgt)):
            findings.append({
                "level": "error", "kind": "glossary_miss",
                "detail": f"term {term!r} appears in source but {tgt!r} missing from translation",
            })
    src_nws = len(_SPACE.sub("", src_joined))
    tr_nws = len(_SPACE.sub("", trans))
    if src_nws:
        tgt_script = sorted(tgt_scripts)[0] if tgt_scripts else ""
        lo, hi = _length_bounds(src_script, tgt_script)
        ratio = tr_nws / src_nws
        if ratio < lo or ratio > hi:
            findings.append({
                "level": "warn", "kind": "length_ratio",
                "detail": f"translation/source non-space char ratio {ratio:.2f} "
                          f"outside {lo:.2f}-{hi:.2f} for {src_script or '?'}->{tgt_script or '?'}",
            })
    return findings


# ---------------------------------------------------------------- job helpers

MAX_ATTEMPTS = 3  # an error-level chunk blocks the queue for this many tries


def _cursor(job: dict) -> int | None:
    """Next chunk to work on, in index order: an untranslated chunk, or one
    still at error level (so failures are retried before moving on). A chunk
    that failed MAX_ATTEMPTS times is deferred so a job cannot deadlock."""
    total = len(job["chunks"])
    for i in range(total):
        rec = job["translations"].get(str(i))
        if rec is None:
            return i
        if rec.get("status") == "error" and rec.get("attempts", 1) < MAX_ATTEMPTS:
            return i
    return None


def _deferred(job: dict) -> list[int]:
    """Chunks still at error level after MAX_ATTEMPTS submissions."""
    return [i for i in _submitted(job)
            if job["translations"][str(i)].get("status") == "error"]


def _submitted(job: dict) -> list[int]:
    total = len(job["chunks"])
    return [i for i in range(total) if str(i) in job["translations"]]


def _rolling_summary(job: dict, idx: int, limit: int = 240) -> str:
    """Server-side template extraction: first sentence of first paragraph of
    each of the last two submitted translations. No model spend."""
    parts = []
    for j in range(max(0, idx - 2), idx):
        rec = job["translations"].get(str(j))
        if not rec:
            continue
        paras = _paragraphs(rec["text"])
        first = paras[0].strip() if paras else ""
        sent = re.split(r"(?<=[。！？!?])|(?<=[.!?])\s+", first)
        parts.append(sent[0].strip()[:120])
    return " / ".join(parts)[:limit]


# ---------------------------------------------------------------- tools

@mcp.tool()
def open_job(title: str, source_text: str = "", source_path: str = "",
             target_lang: str = "zh-CN", style_guide: str = "",
             glossary: dict | None = None, chunk_chars: int = 1200) -> dict:
    """Open (or resume) a translation job. Provide source_text OR source_path.
    Chunks the source at paragraph boundaries server-side. A finished job is
    never resumed: the same title starts a fresh job once the old one is done.
    Re-opening an unfinished job with the same title resumes it."""
    if not title.strip():
        return {"ok": False, "error": "title is required"}
    if chunk_chars < 100:
        return {"ok": False, "error": "chunk_chars must be >= 100"}

    for jf in sorted(_jobs_dir().glob("*.json")):
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # skip corrupt job files instead of failing the whole call
        if data.get("title") == title and _cursor(data) is not None:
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
    any open findings from the last submission of that chunk."""
    job, err = _job(job_id)
    if err:
        return err
    idx = _cursor(job)
    if idx is None:
        flagged = [i for i in _submitted(job)
                   if job["translations"][str(i)].get("status") != "ok"]
        return {"ok": True, "finished": True, "qc_flagged": flagged,
                "note": "no chunk left to translate; call export_job"
                        + (f" (chunks {flagged} are still QC-flagged, fix them by "
                           f"resubmitting the same index)" if flagged else "")}
    chunk = job["chunks"][idx]
    rec = job["translations"].get(str(idx)) or {}
    return {"ok": True, "job_id": job_id, "index": idx,
            "chunks_total": len(job["chunks"]),
            "source": chunk["source"], "para_count": chunk["para_count"],
            "chars": chunk["chars"], "target_lang": job["target_lang"],
            "glossary": job["glossary"],
            "summary": _rolling_summary(job, idx),
            "style_guide": job["style_guide"],
            "open_findings": rec.get("findings", [])}


@mcp.tool()
def submit_translation(job_id: str, chunk_index: int, text: str) -> dict:
    """Submit a chunk translation. Server runs deterministic QC: paragraph
    alignment, untranslated residue, glossary misses, length ratio. Findings
    are advisory for warns; error-level findings keep the chunk at the head of
    the queue until resubmitted."""
    job, err = _job(job_id)
    if err:
        return err
    total = len(job["chunks"])
    if not isinstance(chunk_index, int) or isinstance(chunk_index, bool) \
            or chunk_index < 0 or chunk_index >= total:
        return {"ok": False, "error": f"chunk_index must be 0..{total - 1}, got {chunk_index}",
                "chunks_total": total}
    if not text or not text.strip():
        return {"ok": False, "error": "text is empty",
                "hint": "submit the translation of the requested chunk, not an empty string"}

    paras_src = _paragraphs(job["chunks"][chunk_index]["source"])
    findings = _qc(paras_src, text, job["glossary"], job["target_lang"])
    level = "error" if any(f["level"] == "error" for f in findings) else (
        "warn" if findings else "ok")
    prev = job["translations"].get(str(chunk_index)) or {}
    attempts = int(prev.get("attempts", 0)) + 1
    job["translations"][str(chunk_index)] = {
        "text": text, "status": level, "findings": findings, "attempts": attempts,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _write(job)
    nxt = _cursor(job)
    out = {"ok": True, "status": level, "findings": findings, "attempts": attempts,
           "next_index": nxt, "finished": nxt is None}
    if level == "error" and attempts >= MAX_ATTEMPTS:
        out["note"] = (f"chunk {chunk_index} failed {attempts} times and is deferred; "
                       f"the queue moves on. Resubmit this index any time to retry.")
    return out


@mcp.tool()
def job_status(job_id: str) -> dict:
    """Progress plus per-chunk QC status. finished means every chunk is
    submitted and no chunk is left at error level."""
    job, err = _job(job_id)
    if err:
        return err
    total = len(job["chunks"])
    submitted = _submitted(job)
    flagged = [i for i in submitted if job["translations"][str(i)].get("status") != "ok"]
    cursor = _cursor(job)
    return {"ok": True, "title": job["title"], "done": len(submitted), "total": total,
            "missing": [i for i in range(total) if str(i) not in job["translations"]],
            "qc_flagged": flagged, "deferred": _deferred(job),
            "next_index": cursor, "finished": cursor is None,
            "clean": cursor is None and not flagged}


@mcp.tool()
def list_jobs() -> dict:
    """List known jobs (id, title, progress) so a new session can resume
    without remembering job ids."""
    jobs = []
    for jf in sorted(_jobs_dir().glob("*.json")):
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            jobs.append({"file": jf.name, "error": "unreadable job file"})
            continue
        total = len(data.get("chunks", []))
        translations = data.get("translations", {})
        done = len([k for k in translations if k.isdigit() and int(k) < total])
        jobs.append({"job_id": data.get("id"), "title": data.get("title"),
                     "done": done, "total": total,
                     "finished": _cursor(data) is None,
                     "updated_at": data.get("updated_at")})
    return {"ok": True, "count": len(jobs), "jobs": jobs}


@mcp.tool()
def export_job(job_id: str, out_path: str = "", fmt: str = "md") -> dict:
    """Concatenate submitted translations in chunk order and write to disk.
    Chunks still at error level are exported too but reported in `flagged`."""
    job, err = _job(job_id)
    if err:
        return err
    if fmt not in ("md", "txt"):
        return {"ok": False, "error": f"fmt must be 'md' or 'txt', got {fmt!r}"}
    total = len(job["chunks"])
    missing = [i for i in range(total) if str(i) not in job["translations"]]
    flagged = [i for i in _submitted(job)
               if job["translations"][str(i)].get("status") != "ok"]
    parts = [job["translations"][str(i)]["text"].strip()
             for i in range(total) if str(i) in job["translations"]]
    body = "\n\n".join(parts)
    if fmt == "md":
        body = f"# {job['title']}\n\n> exported {time.strftime('%Y-%m-%d %H:%M:%S')}; " \
               f"{len(parts)}/{total} chunks" + \
               (f"; missing {missing}" if missing else "") + \
               (f"; qc flagged {flagged}" if flagged else "") + "\n\n" + body
    out = Path(out_path) if out_path else EXPORTS_DIR / f"{job['id']}-export.{fmt}"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(body, encoding="utf-8")
    return {"ok": True, "path": str(out), "exported": len(parts),
            "missing": missing, "flagged": flagged}


@mcp.tool()
def add_glossary(job_id: str, pairs: dict) -> dict:
    """Add or override glossary terms (source -> target)."""
    job, err = _job(job_id)
    if err:
        return err
    clean = {str(k): str(v) for k, v in (pairs or {}).items() if str(k).strip()}
    if not clean:
        return {"ok": False, "error": "pairs is empty"}
    job["glossary"].update(clean)
    _write(job)
    return {"ok": True, "glossary_size": len(job["glossary"]), "added": sorted(clean)}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
