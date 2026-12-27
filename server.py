"""mcp-translate —— chunked translation state machine for MCP clients.

Form A: the agent (e.g. the model inside Cherry Studio) does the translating;
this server owns the deterministic state machine: chunking, glossary, rolling
summary, cross-chunk consistency checks, progress bookkeeping. The model is
handed one chunk plus the previous chunk's tail, a summary and the glossary per
turn, so conversation length cannot degrade translation quality, and job state
survives across sessions.

Form B: the model cannot call tools at all (dedicated translation models), so
start_run() runs the same loop in a background thread against any
OpenAI-compatible endpoint you name; run_status() and stop_run() drive it. It is
the only code path here that opens a socket, and only when asked. Everything
about the book (source, chunk size, glossary) is job state, everything about the
endpoint is an argument — no model, book or chunk size is written into the code.

Tools:
  open_job            start (or resume) a translation job; chunks source server-side
                      and returns mined name candidates for the glossary
  next_chunk          fetch the pending chunk with context: previous chunk tail,
                      previous translation tail, rolling summary, glossary, frame
  submit_translation  submit one chunk's translation frame; header validated, QC run
  submit_frames       submit several frames at once; per-frame ACK/NACK
  job_status          progress, per-chunk status, integrity and consistency summaries
  list_jobs           list known jobs (resume without remembering the title)
  check_consistency   audit glossary rendering across all submitted chunks
  export_job          export finished translation (md/txt)
  add_glossary        add/override glossary terms mid-job
  start_run           translate a whole job in the background against an
                      OpenAI-compatible endpoint (for models that cannot call tools)
  run_status          progress of a start_run: current chunk, refusals, export
  stop_run            stop a start_run after the chunk in flight

State: one JSON file per job under MCP_TRANSLATE_HOME (default: the per-user
data area of whatever OS runs it — %LOCALAPPDATA%\\mcp-translate\\jobs on
Windows, ~/Library/Application Support/mcp-translate/jobs on macOS,
$XDG_DATA_HOME/mcp-translate/jobs on Linux). Plain JSON on purpose: debuggable.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import sys
import threading
import time
import unicodedata
from pathlib import Path

# MCPServer/FastMCP come from the MCP Python SDK (MIT, © Anthropic, PBC) — a
# runtime dependency, not vendored code. See "Credits and third-party code" in
# readme.md.
try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP


def _app_data_root(platform: str | None = None, home: Path | None = None,
                   env: dict | None = None) -> Path:
    """Per-user data area, the one each OS actually uses.

    Windows %LOCALAPPDATA%, macOS ~/Library/Application Support, Linux
    $XDG_DATA_HOME (~/.local/share). A tool installed by pip runs on all three,
    so the state root cannot be hard-wired to one of them."""
    platform = platform or sys.platform
    home = Path(home) if home is not None else Path.home()
    env = os.environ if env is None else env
    if platform.startswith("win"):
        return Path(env.get("LOCALAPPDATA") or home / "AppData" / "Local")
    if platform == "darwin":
        return home / "Library" / "Application Support"
    return Path(env.get("XDG_DATA_HOME") or home / ".local" / "share")


APP_HOME = Path(
    os.environ.get("MCP_TRANSLATE_HOME")
    or (_app_data_root() / "mcp-translate")
)
JOBS_DIR = APP_HOME / "jobs"
# One glossary for the whole account, not one per job: a series is translated
# volume by volume, and a per-job glossary let volume two rename Arron to 阿伦
# while volume one had already shipped 亚伦. Names now outlive the job that
# introduced them; this file wins over anything a job carries.
GLOSSARY_FILE = APP_HOME / "glossary.json"


def _global_glossary() -> dict:
    try:
        data = json.loads(GLOSSARY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    terms = data.get("terms") if isinstance(data, dict) else None
    return {str(k): str(v) for k, v in (terms or {}).items() if str(k).strip()}


def _global_senses() -> dict:
    """Senses a person or a series dictionary attached to an ambiguous term, kept
    in the account file next to the plain renderings."""
    try:
        data = json.loads(GLOSSARY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): v for k, v in (data.get("senses") or {}).items() if v}


def _global_auto() -> set[str]:
    """Terms the account glossary filled in on its own from a finished book, as
    opposed to a rendering a person or a series dictionary put there. Only these
    can be demoted to a suggestion in a book that has not agreed to them."""
    try:
        data = json.loads(GLOSSARY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(t) for t in (data.get("auto") or [])}


def _write_global_glossary(terms: dict, auto: set[str] | None = None,
                           senses: dict | None = None) -> None:
    APP_HOME.mkdir(parents=True, exist_ok=True)
    if auto is None:                     # a manual edit keeps the learned marks
        auto = _global_auto()
    if senses is None:
        senses = _global_senses()
    payload = {"terms": terms,
               "auto": sorted(t for t in auto if t in terms),
               "senses": {k: v for k, v in senses.items() if k in terms},
               "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    tmp = GLOSSARY_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, GLOSSARY_FILE)


def _apply_global_glossary(job_glossary: dict,
                           shadow: dict | None = None) -> tuple[dict, list[dict]]:
    """Fold the account-wide glossary over a job's own, global taking priority.

    `shadow` holds terms this one book renders differently on purpose — "Ram" is
    a pickup in the first volume and a ram in the second. A shadowed term keeps
    the job's value: inside the book the local rendering stays absolute, the
    series default is only what a book gets when it says nothing.

    Returns (merged, overridden, imported) where `overridden` names the terms
    the contract changed, so open_job can say out loud that 阿伦 was replaced by
    亚伦 instead of silently handing back a different dictionary than the one
    asked for, and `imported` names the terms that are only here because another
    book taught them: those hold a warn, never a refusal."""
    merged = dict(job_glossary or {})
    shadow = shadow or {}
    overridden = []
    auto = _global_auto()
    imported = set()
    for term, tgt in _global_glossary().items():
        if term in shadow:
            merged.setdefault(term, shadow[term])
            continue
        if merged.get(term) not in (None, tgt):
            overridden.append({"term": term, "asked": merged[term], "using": tgt})
        merged[term] = tgt
        if term in auto:
            imported.add(term)
    return merged, overridden, imported


def _mark_imported(job: dict, imported) -> None:
    """A term the book only knows because another volume taught it. warn level
    until this book uses that rendering in two chunks; a rendering a person or a
    series dictionary asked for is never demoted this way."""
    if not imported:
        return
    origin = job.setdefault("glossary_origin", {})
    for term in imported:
        origin.setdefault(term, "imported")


def _win_documents() -> Path | None:
    """Windows: the shell's Documents folder, which may be redirected to another
    drive (E:\\My Documents). None when the registry is unreadable."""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "Personal")
        p = Path(os.path.expandvars(val))
        return p if str(p).strip() else None
    except (OSError, ImportError, ValueError):
        return None


def _xdg_documents(home: Path, env: dict) -> Path | None:
    """Linux: XDG_DOCUMENTS_DIR from the environment or from user-dirs.dirs.

    The file matters: on a localized desktop the folder is ~/文档, not
    ~/Documents, and a hard-coded name would ship every book into a directory
    the user never opens."""
    raw = env.get("XDG_DOCUMENTS_DIR") or ""
    if not raw:
        cfg = Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "user-dirs.dirs"
        try:
            for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                if key.strip() == "XDG_DOCUMENTS_DIR":
                    raw = val.strip().strip('"')
                    break
        except OSError:
            return None
    raw = raw.strip().strip('"')
    if not raw:
        return None
    return Path(raw.replace("$HOME", str(home)).replace("${HOME}", str(home)))


def _documents_dir(platform: str | None = None, home: Path | None = None,
                   env: dict | None = None) -> Path:
    """The user's real Documents folder on this platform.

    Deliverables belong somewhere a human browses, never inside the tool's own
    workspace: Windows reads the shell folder (honours redirection), macOS uses
    ~/Documents, Linux follows XDG (honours localization) and only falls back to
    ~/Documents / ~ when the desktop says nothing."""
    platform = platform or sys.platform
    home = Path(home) if home is not None else Path.home()
    env = os.environ if env is None else env
    if platform.startswith("win"):
        return _win_documents() or home / "Documents"
    if platform == "darwin":
        return home / "Documents"
    xdg = _xdg_documents(home, env)
    if xdg is not None and str(xdg).strip():
        return xdg
    docs = home / "Documents"
    return docs if docs.is_dir() else home


def _cherry_studio_files(platform: str | None = None, home: Path | None = None,
                         env: dict | None = None) -> Path:
    """Where Cherry Studio keeps chat attachments, per platform (Electron's
    userData convention). Used only to enrich a 'file not found' reply."""
    platform = platform or sys.platform
    home = Path(home) if home is not None else Path.home()
    env = os.environ if env is None else env
    if platform.startswith("win"):
        base = Path(env.get("APPDATA") or home / "AppData" / "Roaming")
    elif platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    return base / "CherryStudio" / "Data" / "Files"


# Exports are the user-facing product: default to <that platform's documents
# folder>/Translations, overridable with MCP_TRANSLATE_EXPORTS.
EXPORTS_DIR = Path(os.environ.get("MCP_TRANSLATE_EXPORTS")
                   or (_documents_dir() / "Translations"))

JOBS_DIR.mkdir(parents=True, exist_ok=True)
print(f"[mcp-translate] home={APP_HOME} jobs={JOBS_DIR} exports={EXPORTS_DIR}",
      file=sys.stderr, flush=True)

mcp = FastMCP("mcp-translate")


# ---------------------------------------------------------------- storage

def _jobs_dir() -> Path:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    return JOBS_DIR


def _slug(title: str, limit: int = 60) -> str:
    """The book's own name becomes its identity: keep letters, digits and CJK,
    turn everything else into a single dash. No random codes."""
    t = unicodedata.normalize("NFKC", str(title or "")).strip()
    out = []
    for ch in t:
        if ch in "'’`":
            continue                      # keep "Arron's" -> "Arrons", not "Arron-s"
        if ch.isalnum():
            out.append(ch)
        elif out and out[-1] != "-":
            out.append("-")
    slug = "".join(out).strip("-")[:limit].strip("-")
    return slug or "untitled"


def _free_job_id(title: str) -> str:
    """`书名` for the first run, `书名-2`, `书名-3` for later runs of the same
    name, so a file name stays readable."""
    base = _slug(title)
    n, cand = 1, base
    while _job_path(cand).exists():
        n += 1
        cand = f"{base}-{n}"
    return cand


def _job_path(job_id: str) -> Path:
    return _jobs_dir() / f"{job_id}.json"


def _job_file(p) -> dict:
    """Load one job file and normalise it. Every code path that scans job files
    must come through here, or a job could be judged by its on-disk shape (a
    refused attempt sitting in a slot) instead of the invariant."""
    data = json.loads(Path(p).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        _migrate(data)
    return data


def _read(job_id: str) -> dict | None:
    p = _job_path(job_id)
    if not p.exists():
        return None
    return _job_file(p)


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


def _sha(text: str) -> str:
    """Short content fingerprint of a chunk's source. Handed out by next_chunk
    and required back by submit_translation, so a translation cannot silently
    land in another chunk's slot."""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def _write(job: dict) -> None:
    job["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    job["done"] = _cursor(job) is None
    p = _job_path(job["id"])
    last: Exception | None = None
    for attempt in range(8):
        # unique temp name per process/thread/attempt: two concurrent writers
        # must never share a temp file (that was the "Error executing tool
        # patch_chunk" burst when the model sent several patches at once)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.{attempt}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(job, ensure_ascii=False, indent=1))
                f.flush()
                os.fsync(f.fileno())  # a power cut must not leave a half-written job
            os.replace(tmp, p)       # atomic swap; readers never see a partial file
            return
        except OSError as exc:        # antivirus / indexer may hold the target briefly
            last = exc
            try:
                tmp.unlink()
            except OSError:
                pass
            time.sleep(0.05 * (attempt + 1))
    raise last  # type: ignore[misc]


# One lock per job so read-modify-write sequences stay atomic even when the
# client fires several tool calls in one turn.
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(key: str) -> threading.RLock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key or "__global__", threading.RLock())


def _serialized(arg: str | None = "job_id"):
    """Serialize a tool body on a per-job lock. `arg` names the keyword that
    carries the job key; tools addressed by ticket or title use the global lock."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            key = kw.get(arg) if arg else None
            with _lock_for(str(key or "")):
                return fn(*a, **kw)
        return wrapper
    return deco



def _norm_source(text: str) -> str:
    return "\n\n".join(p for p in _PARA_SPLIT.split(text) if p.strip())


def _source_fp_text(text: str) -> str:
    """Fingerprint of a source text, independent of how it gets chunked."""
    return hashlib.sha1(_norm_source(text).encode("utf-8")).hexdigest()


def _source_fp(job: dict) -> str:
    """Fingerprint of a job's source. Older jobs get it derived from the chunks
    they already hold, so identity survives without a migration step."""
    fp = job.get("source_sha")
    if fp:
        return fp
    return hashlib.sha1("\n\n".join(c["source"] for c in job.get("chunks") or [])
                        .encode("utf-8")).hexdigest()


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


# ---------------------------------------------------------------- continuity

TAIL_CHARS = 200  # how much of the previous chunk is handed back as context


def _tail(text: str, n: int = TAIL_CHARS) -> str:
    """Last n characters of `text`, nudged forward to a word boundary so an
    excerpt never starts mid-word (spaced scripts only)."""
    t = (text or "").strip()
    if not t or len(t) <= n:
        return t
    cut = t[-n:]
    if re.match(r"[A-Za-z0-9]", cut[0]) and re.match(r"[A-Za-z0-9]", t[-n - 1]):
        sp = cut.find(" ")
        if -1 < sp < 40:
            cut = cut[sp + 1:]
    return cut.strip()


# ---------------------------------------------------------------- name mining

# A novel drifts because names are discovered mid-flight; hand the model the
# candidate list up front so the glossary can be filled before chunk 0.
_LATIN_STOP = frozenset("""
a an the and but or nor so yet for if then than that this these those there
here he she it they we you i his her its their our your my me us them him
when while after before once until because though although since as at by in
on of to from with without into over under about above below between during
one two three four five six seven eight nine ten first second third last next
yes no not now still even only just also very well oh ah
mr mrs ms miss sir madam lord lady king queen prince princess captain doctor
god father mother brother sister son daughter
what who whom whose how every each some any all another other others such same
much many more most few less nothing something anything everything nobody
somebody anybody everyone someone anyone again ever never always often
sometimes twice maybe perhaps please thanks sorry okay hello good great fine
right wrong true false let may might shall should would could must can will
been being was were are is am has have had do does did done
""".split())

_NAME_TOKEN = re.compile(r"[A-Z][a-z][A-Za-z'\u2019\-]+")
_NAME_PHRASE = re.compile(
    r"(?:[Tt]he |[Aa] |[Aa]n )?[A-Z][a-z]+(?: (?:of|de|van|von|del) )?[A-Z][a-z]+"
)

# Roles and apparatus drift exactly like names do — the same incubator is 孵化箱
# on one page and 孵育箱 on the next — and proper-noun mining never sees them
# because they are never capitalised mid-sentence. Mine what a determiner
# introduces and the book keeps repeating; the audit throws away the rest.
_TERM_AFTER_DET = re.compile(
    r"\b(?:[Tt]he|[Hh]is|[Hh]er|[Tt]heir|[Ii]ts|[Tt]his|[Tt]hat|[Tt]hese|[Tt]hose)"
    r"\s+([a-z][a-z\-]{5,})\b")
_COMMON_NOUN_STOP = frozenset("""
man men woman women people person child children boy girl time times day days
night nights morning evening afternoon week weeks month months year years hour
moment minute thing things way ways place part half end side world life death
mind body heart hand hands head face eyes eye voice room floor door wall window
light water air fire ground street house home point line sort kind number
others rest whole least most fact case matter sense word words name names
""".split())

_CJK_SURNAMES = frozenset(
    "赵钱孙李周吴郑王冯陈蒋沈韩杨朱秦许何吕施张孔曹严华金魏陶姜谢邹苏潘葛范彭"
    "鲁韦马苗方俞任袁柳鲍史唐薛雷贺倪汤殷罗毕郝安常傅齐康伍余顾孟黄穆萧尹姚邵"
    "汪毛贝明戴宋庞熊纪舒屈项祝董梁杜阮蓝闵席季贾路江童颜郭梅盛林钟徐邱骆高夏"
    "蔡田樊胡凌霍虞万卢莫房解应丁邓单包石崔龚程邢裴陆荣翁惠储段富巫焦巴牧山谷"
    "车侯全班秋仲伊宫宁仇甘厉祖武刘景詹龙叶黎白蒲从索赖卓屠蒙池乔翟谭姬申桂牛"
    "边燕浦尚农温庄晏柴瞿阎慕连茹艾容向古易廖居衡步都耿满弘匡国文寇广东欧沃利"
    "越隆师巩聂晁融冷辛那简饶曾沙养鞠丰巢关相查后荆红游权盖益桓"
)
_HAN_CHAR = re.compile(r"[\u4e00-\u9fff]")


def _sentence_start(src: str, pos: int) -> bool:
    """True when only whitespace/quotes separate `pos` from a sentence break.
    Capitalised words that only ever sit there are usually not names."""
    i = pos - 1
    while i >= 0 and src[i] in " \t\r\n\"'\u201c\u2018":
        i -= 1
    return i < 0 or src[i] in ".!?;:\u3002\uff01\uff1f"


def _name_candidates(chunks: list[dict], glossary: dict | None = None,
                     limit: int = 40) -> list[dict]:
    """Heuristic proper-noun mining over the whole source, no model spend.

    latin: capitalised tokens (3+ chars) and two-word capitalised phrases,
    minus a stoplist of sentence-initial words.
    han:   2/3-char strings starting with a common surname.
    Returns [{name, count, first_chunk, script, in_glossary}] sorted by count.
    """
    glossary = glossary or {}
    lowered = {str(k).lower() for k in glossary}
    counts: dict[str, int] = {}
    first: dict[str, int] = {}
    midsentence: dict[str, int] = {}
    script_of: dict[str, str] = {}

    for ch in chunks:
        idx, src = ch["index"], ch["source"]
        for m in _NAME_TOKEN.finditer(src):
            tok = m.group(0)
            if "'" in tok or "\u2019" in tok:
                base = re.sub(r"['\u2019]s$", "", tok)
                if base == tok:  # contraction (He'd, That's), not a possessive
                    continue
                tok = base
            if len(tok) < 3 or tok.lower() in _LATIN_STOP:
                continue
            counts[tok] = counts.get(tok, 0) + 1
            first.setdefault(tok, idx)
            script_of[tok] = "latin"
            if not _sentence_start(src, m.start()):
                midsentence[tok] = midsentence.get(tok, 0) + 1
        for m in _NAME_PHRASE.finditer(src):
            tok = m.group(0).strip()
            words = tok.lower().split()
            if all(w in _LATIN_STOP for w in words):
                continue
            counts[tok] = counts.get(tok, 0) + 1
            first.setdefault(tok, idx)
            script_of[tok] = "latin"
            if not _sentence_start(src, m.start()):
                midsentence[tok] = midsentence.get(tok, 0) + 1

    # roles and apparatus: lower-case words the book puts after a determiner
    for ch in chunks:
        idx, src = ch["index"], ch["source"]
        for m in _TERM_AFTER_DET.finditer(src):
            tok = m.group(1)
            if tok.endswith("s") and not tok.endswith(("ss", "us", "is", "as", "os")):
                tok = tok[:-1]
            if len(tok) < 6 or tok in _LATIN_STOP or tok in _COMMON_NOUN_STOP:
                continue
            counts[tok] = counts.get(tok, 0) + 1
            first.setdefault(tok, idx)
            script_of[tok] = "latin"
            midsentence[tok] = midsentence.get(tok, 0) + 1

    # han: surname + 1..2 following han chars
    for ch in chunks:
        idx, src = ch["index"], ch["source"]
        n = len(src)
        for i in range(n - 1):
            if src[i] not in _CJK_SURNAMES or not _HAN_CHAR.match(src[i + 1]):
                continue
            two = src[i:i + 2]
            counts[two] = counts.get(two, 0) + 1
            first.setdefault(two, idx)
            script_of.setdefault(two, "han")
            if i + 2 < n and _HAN_CHAR.match(src[i + 2]):
                three = src[i:i + 3]
                counts[three] = counts.get(three, 0) + 1
                first.setdefault(three, idx)
                script_of.setdefault(three, "han")

    # A 3-char han candidate is only believable when the extra character mostly
    # tags along with its 2-char prefix: "张三丰" repeats, "张三走" does not.
    han3 = {c for c, n in counts.items()
            if len(c) == 3 and c[0] in _CJK_SURNAMES and n >= 2
            and counts.get(c[:2], 0) and n / counts[c[:2]] >= 0.5}
    out = []
    for name, cnt in counts.items():
        script = script_of.get(name, "latin")
        if script == "han":
            if len(name) == 2:
                if cnt < 3 or any(c.startswith(name) for c in han3):
                    continue
            elif name not in han3:
                continue
        elif cnt < 3 or not midsentence.get(name):
            continue  # rare, or never used mid-sentence: likely not a name
        out.append({"name": name, "count": cnt, "first_chunk": first[name],
                    "script": script, "in_glossary": name.lower() in lowered})
    out.sort(key=lambda d: (-d["count"], d["first_chunk"], d["name"]))
    return out[:limit]


# ---------------------------------------------------------------- glossary view

def _glossary_hits(job: dict, text: str) -> dict:
    """Only the terms that actually occur in this text. A book-long glossary is
    carried by the server; the model gets the slice it needs for the chunk in
    hand, and can ask for more with glossary_lookup()."""
    low = (text or "").lower()
    return {k: v for k, v in (job.get("glossary") or {}).items()
            if str(k).lower() in low}


def _glossary_view(job: dict, text: str) -> dict:
    hits = _glossary_hits(job, text)
    total = len(job.get("glossary") or {})
    if not total:
        return {"glossary": {}}
    view = {"glossary": hits, "glossary_total": total}
    if len(hits) < total:
        view["glossary_note"] = (f"本块只涉及 {len(hits)}/{total} 个术语；"
                                 "其它词用 glossary_lookup(text=...) 查")
    return view


def _new_names(job: dict, idx: int, limit: int = 8) -> list[dict]:
    """Proper nouns in this chunk that have no agreed rendering yet — the server
    fills these itself from the translation (see `_learn_names`); the list is
    only there so the model knows which names it is free to render."""
    cands = _name_candidates([job["chunks"][idx]], job.get("glossary") or {})
    return [{"name": c["name"], "count": c["count"]}
            for c in cands if not c["in_glossary"]][:limit]


# ------------------------------------------------------------- learning names
#
# Nobody should have to fill the dictionary by hand, and a chat client cannot be
# trusted to do it either: asked to record recurring names, it re-decides them
# per book (Arron shipped as 亚伦 in volume one and 阿伦 in volume two). The
# server reads them off the translation instead — a Chinese rendering of a name
# repeats exactly as often as the Latin original does, so counting does the job
# with zero model tokens and zero user editing.

_CJK_RUN = re.compile(r"[\u4e00-\u9fff\u00b7]+")

# Words that repeat as often as a name and would otherwise be mistaken for one.
_ZH_STOP = {
    "他们", "她们", "我们", "你们", "自己", "什么", "这个", "那个", "这样", "那样",
    "但是", "然后", "已经", "现在", "时候", "一个", "没有", "就是", "还是", "所以",
    "如果", "因为", "可以", "起来", "知道", "看见", "看着", "开始", "一边", "一次",
    "一起", "前面", "后面", "里面", "外面", "声音", "地方", "东西", "样子", "事情",
    "感觉", "脸上", "手里", "身上", "心里", "眼睛", "不会", "不能", "不是", "都是",
    "只是", "只有", "一边", "接着", "似乎", "好像", "这里", "那里", "之后", "之前",
    "同时", "而且", "或者", "不过", "于是", "终于", "突然", "立刻", "马上", "依然",
    "仍旧", "仍然", "所有", "每个", "整个", "任何", "别的", "其他", "别人", "有人",
}

# characters that make a 2-6 char string a phrase, not a name
_ZH_FUNC = "的了着过是在不没和与就都也还很把被给让对从向又再才只更最太更"


def _cjk_counts(text: str, min_len: int = 2, max_len: int = 6):
    counts: dict[str, int] = {}
    first: dict[str, int] = {}
    for run in _CJK_RUN.finditer(text or ""):
        s, base = run.group(0), run.start()
        for n in range(min_len, max_len + 1):
            for i in range(len(s) - n + 1):
                tok = s[i:i + n]
                if tok.startswith("\u00b7") or tok.endswith("\u00b7"):
                    continue
                counts[tok] = counts.get(tok, 0) + 1
                first.setdefault(tok, base + i)
    return counts, first


def _co_occurs(src: str, trans: str, term: str, rendering: str) -> bool:
    """Does the term and its proposed rendering ever sit in the same paragraph?

    Count alone is a weak signal: a term said eight times and some common word
    said eight times pair up perfectly by frequency. A real rendering keeps the
    term company — Bernard is 伯纳德 in the paragraph that says Bernard. Requires
    a majority of the term's paragraphs, and at least two of them when the term
    is that frequent.
    """
    if not term or not rendering or term not in src or rendering not in trans:
        return False
    spar, tpar = _paragraphs(src), _paragraphs(trans)
    with_term = [i for i, p in enumerate(spar) if term in p]
    if not with_term:
        return False
    hits = sum(1 for i in with_term if i < len(tpar) and rendering in tpar[i])
    return hits >= min(2, len(with_term)) and hits * 2 >= len(with_term)


def _name_like(tok: str) -> bool:
    if len(tok) < 2 or tok in _ZH_STOP:
        return False
    return not any(c in _ZH_FUNC for c in tok)


def _learn_names(job: dict, idx: int, trans: str) -> dict:
    """Record the renderings this chunk's translation chose for its new names.

    A name's rendering repeats as often as the name: `Arron` eight times in the
    source means 亚伦 eight times in the translation. Among the CJK strings with
    that exact count, the longest wins (温特斯 over 温特), and leftovers are
    separated by where they first occur. A guess stays `learned` — warn-level —
    until a second chunk independently uses it, and only then blocks.
    """
    chunk = job["chunks"][idx]
    src = chunk["source"]
    g = job.setdefault("glossary", {})
    origin = job.setdefault("glossary_origin", {})
    seen = job.setdefault("glossary_seen", {})
    confirmed: list[str] = []
    for term, tgt in list(g.items()):
        if origin.get(term) not in ("learned", "imported") or not _contains_term(src, term):
            continue
        if not _term_rendered(trans, term, str(tgt)):
            continue
        if not _co_occurs(src, trans, term, str(tgt)):
            continue                 # the pairing never met in one paragraph
        marks = sorted(set(seen.get(term) or []) | {idx})
        seen[term] = marks
        if len(marks) >= 2:          # two chunks agree: this is the book's spelling
            origin[term] = "confirmed"
            confirmed.append(term)
    if not src or not trans:
        return {"learned": [], "confirmed": confirmed}

    counts, first = _cjk_counts(trans)
    by_count: dict[int, list[str]] = {}
    for tok, n in counts.items():
        if n >= 3 and _name_like(tok):
            by_count.setdefault(n, []).append(tok)
    used = {str(v) for v in g.values()}
    learned: list[dict] = []
    for cand in _name_candidates([chunk], g):
        name, n = cand["name"], cand["count"]
        if name in g or n < 3:
            continue
        if _name_part_only(src, name):
            # "Little" only ever appears inside "Little Reuben": learning it as a
            # name in its own right invents 小鲁本 as a person and pins it.
            continue
        pool = [t for t in by_count.get(n, []) if t not in used]
        if not pool:
            continue
        pool = [t for t in pool if not any(t != o and t in o for o in pool)]
        ratio = src.find(name) / max(len(src), 1)
        pool.sort(key=lambda t: abs(first[t] / max(len(trans), 1) - ratio))
        if len(pool) > 1:
            gap = (abs(first[pool[1]] / max(len(trans), 1) - ratio)
                   - abs(first[pool[0]] / max(len(trans), 1) - ratio))
            if gap < 0.1:            # several lookalikes: wait for a clearer chunk
                continue
        tok = pool[0]
        if not _co_occurs(src, trans, name, tok):
            continue                 # same count, different sentence: not a name
        g[name] = tok
        origin[name] = "learned"
        seen[name] = [idx]
        used.add(tok)
        learned.append({"term": name, "rendering": tok, "count": n})
    return {"learned": learned, "confirmed": confirmed}



def _permitted(job: dict) -> dict[str, list[str]]:
    """Renderings the book is *allowed* to use besides the agreed one.

    Only what the model declared out loud counts. `glossary_aliases` is a
    different animal: those are spellings the server caught and rewrote itself, so
    they must keep being caught, not become lawful."""
    out: dict[str, list[str]] = {}
    for d in job.get("glossary_declared") or []:
        term, as_ = str(d.get("term") or ""), str(d.get("as") or "")
        if not term or not as_:
            continue
        lst = out.setdefault(term, [])
        if as_ not in lst:
            lst.append(as_)
    return out


def _read_notes(job: dict, idx: int, notes, text: str) -> tuple[list[dict], dict]:
    """Read what the model says about the book: "Avery the town is 艾佛里".

    A name can be a girl and a place, and only the translator knows which one this
    paragraph means; the server cannot adjudicate that, and refusing the chunk
    three times over it costs a chapter. So the declaration is not a violation to
    police, it is a decision to file.

    Nothing is written here: a rejected delivery is thrown away whole, and a
    decision read off it must not become a fact about the book. The caller keeps
    the returned entries and commits them only once the chunk is accepted.
    """
    if not notes:
        return [], {}
    glossary = job.get("glossary") or {}
    src = (job["chunks"][idx]["source"] if idx < len(job["chunks"]) else "")
    known = {str(k).lower() for k in glossary}
    have = {(d.get("term"), d.get("as")) for d in job.get("glossary_declared") or []}
    filed: list[dict] = []
    extra: dict[str, list[str]] = {}
    for note in notes:
        if not isinstance(note, dict):
            continue
        term = str(note.get("term") or "").strip()
        as_ = str(note.get("as") or "").strip()
        why = str(note.get("why") or "").strip()[:80]
        if not term or not as_ or len(as_) > 24:
            continue
        if as_ == str(glossary.get(term) or "") or as_ not in (text or ""):
            continue
        if term.lower() not in known and not _contains_term(src, term):
            continue                      # nothing in this chunk to attach it to
        extra.setdefault(term, []).append(as_)
        if (term, as_) in have:
            continue
        entry = {"term": term, "as": as_, "chunk": idx,
                 "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if why:
            entry["why"] = why
        have.add((term, as_))
        filed.append(entry)
    return filed, extra


def _file_notes(job: dict, filed: list[dict]) -> None:
    job.setdefault("glossary_declared", []).extend(filed)


_PROTO_TAG = re.compile(
    r"</?(?:tool_call|tool_use|function|parameter|invoke|intent|thought|"
    r"analysis|reasoning|antml:[A-Za-z_.]+)(?:=[^>\n]*)?\s*/?>", re.I)
_PROTO_OPEN = re.compile(r"^<(?:function|parameter)=")
_LINE_TAG = re.compile(r"^</?[A-Za-z_][A-Za-z0-9_.:\-]*(?:\s+[^<>]*)?/?>")
_LINE_CLOSE = re.compile(r"</[A-Za-z_][A-Za-z0-9_.:\-]*>\s*$")
# A whole paragraph wrapped in one tag is the model talking to itself, not prose
# ("<intent>修复上一版被拒的问题</intent>"), so the paragraph goes with the tag.
_WRAPPED = re.compile(r"^\s*<([A-Za-z_][A-Za-z0-9_.:\-]*)(?:\s[^<>]*)?>.*</\1>\s*$",
                      re.S)
# `deliver=ticket=t000.aeb8b4 text=` — key assignments a model writes instead of
# a real tag. Only ASCII token values count, so a `text=《书名》` value survives.
_PROTO_PAIRS = re.compile(r"^(?:[A-Za-z_]+=[A-Za-z0-9._:\-=]*(?:\s+|$))+")
_PROTO_KEY = re.compile(r"^[A-Za-z_]+=(?=[^A-Za-z0-9_])")
# A ticket on its own line is a value the model wrote next to the markup, never
# prose: t007.6cf0ca. Only dropped from a paragraph that held markup.
_TICKET_LINE = re.compile(r"^t\d{3}\.[0-9a-f]{4,}$")


def _strip_protocol(text: str) -> tuple[str, int]:
    """Drop tool-call markup a model sometimes writes into the prose.

    A chat model that lost the protocol emits `<tool_call>`, `<function=deliver=
    ticket=... text=` or `<parameter=text>` inside the translation; QC then
    counts protocol words as untranslated English and no "translate these
    words" pass can fix it, because the model never sees them as words.
    Removing the markup is mechanical cleanup, like dropping a stray
    "translation:" prefix.
    """
    if text.lstrip()[:1] == "{":
        # the model wrote the call's argument object instead of the paragraph:
        # {"ticket": "t009.95bef3", "text": "译文"}
        try:
            obj = json.loads(text)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            for key in ("text", "translation", "content"):
                if isinstance(obj.get(key), str) and obj[key].strip():
                    return _strip_protocol(obj[key])
    if "<" not in text:
        return text, 0
    total = 0
    paras = []
    for para in _paragraphs(text):
        if _WRAPPED.match(para):
            total += 1                   # meta commentary, not a paragraph of the book
            continue
        new, n = _PROTO_TAG.subn("", para)
        total += n
        lines = []
        for line in new.split("\n"):
            hit = 0
            while True:                      # any tag that leads the line
                m = _LINE_TAG.match(line.lstrip())
                if not m:
                    break
                hit += 1
                line = line.lstrip()[m.end():]
            if hit or n:
                total += hit
                line = _LINE_CLOSE.sub("", line)
            if _PROTO_OPEN.match(line):
                total += 1
                line = line.split("=", 1)[1]
                while True:
                    line = _PROTO_PAIRS.sub("", line)
                    stripped = _PROTO_KEY.sub("", line)
                    if stripped == line:
                        break
                    line = stripped
                line = line.strip()
            if line.strip() and not ((n or hit) and _TICKET_LINE.match(line.strip())):
                lines.append(line)
        if lines:
            paras.append("\n".join(lines))
    if not total:
        return text, 0
    return "\n\n".join(paras), total


def _qc_with_repair(job: dict, idx: int, src_paras: list[str], trans: str,
                    soft: set[str] | None = None,
                    extra: dict[str, list[str]] | None = None):
    """QC, then let the server fix term misses itself before rejecting the chunk.

    Only `glossary_miss` errors are repaired; paragraph misalignment and residue
    are the model's problem. The returned text is what gets stored, so the repair
    is part of the record, not a filter applied on the way out."""
    trans, _ = _strip_protocol(trans)            # tags are not words to translate
    glossary = job.get("glossary") or {}
    aliases = _permitted(job)
    for term, lst in (extra or {}).items():      # this delivery's own declarations
        aliases.setdefault(term, [])
        aliases[term] = list(dict.fromkeys(aliases[term] + list(lst)))
    findings = _qc(src_paras, trans, glossary, job["target_lang"], soft, aliases,
                   job.get("glossary_senses"))
    if not any(f["kind"] == "glossary_miss" and f["level"] == "error" for f in findings):
        return trans, findings, []
    fixable = [f for f in findings if not f.get("ambiguous")]
    fixed, repaired, pending = _repair_misses(job, idx, trans, fixable)
    if not repaired:
        return trans, findings, []
    after = _qc(src_paras, fixed, glossary, job["target_lang"], soft, aliases,
                job.get("glossary_senses"))
    if any(f["level"] == "error" for f in after):
        # the text is going back to the model, so nothing it told us about the
        # book survives — including the alias this repair just guessed
        return trans, findings, []
    for term, alias in pending:
        known = job.setdefault("glossary_aliases", {}).setdefault(term, [])
        if alias not in known:
            known.append(alias)
    return fixed, after, repaired

def _senses(raw: dict, term: str) -> list[dict]:
    """A term that names more than one thing — "Rolls-Royce" is a car in one
    paragraph and an aero engine in the next — carries one entry per sense. The
    default rendering still lives in `glossary` so nothing else has to know; every
    listed sense is right somewhere, so QC accepts any of them and complains only
    when none shows up."""
    out = []
    for item in (raw or {}).get(term) or []:
        if isinstance(item, dict) and str(item.get("rendering") or "").strip():
            out.append({"rendering": str(item["rendering"]).strip(),
                        "note": str(item.get("note") or "").strip()})
        elif isinstance(item, str) and item.strip():
            out.append({"rendering": item.strip(), "note": ""})
    return out


def _ambiguous(job: dict) -> dict:
    """Only the terms where a note changes the answer, so the prompt stays short:
    a plain name has one spelling and needs no sentence of explanation."""
    out = {}
    raw = job.get("glossary_senses") or {}
    for term in raw:
        senses = _senses(raw, term)
        if senses:
            out[term] = senses
    return out


def _soft_terms(job: dict) -> set[str]:
    """Renderings the server is not sure of yet: warn, never block, until a
    second chunk confirms them. Three ways to be unsure — the server guessed it in
    one chunk, another book taught it and this one has not used it twice, or the
    audit itself filed the word as an ordinary noun. That last one is a naming
    preference, not a contract: nobody can say from the sheet whether a given
    paragraph wants 社会 or 社群, and refusing a whole chunk over it would cost
    more than the drift it prevents. Confidence, not word class: a person, a
    place and a pickup truck all follow the same rule."""
    origin = job.get("glossary_origin") or {}
    kinds = job.get("glossary_kind") or {}
    return ({t for t, o in origin.items() if o in ("learned", "imported")}
            | {t for t, o in origin.items()
               if o == "planned" and kinds.get(t) == "other"})


# ------------------------------------------------------- repairing a term miss
#
# Every term is a hard constraint, whatever it names: a novel that calls the same
# pickup 福特 once and 福特征服者 the next page reads badly. What must not be hard
# is the *failure mode* — rejecting a whole 10k-char chunk over one word costs a
# full regeneration, so the server first tries to fix the miss itself.

def _count_term(text: str, term: str) -> int:
    if not term:
        return 0
    t, hay = term.lower(), (text or "").lower()
    if _LATIN_WORD.search(t):
        return len(re.findall(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", hay))
    return hay.count(t)


def _swap_latin(trans: str, term: str, tgt: str) -> tuple[str, int]:
    """Replace a term the translation left in latin with its rendering. Word
    boundaries only, and never inside a url or a mail-ish token."""
    if not re.search(r"[A-Za-z]", term or ""):
        return trans, 0
    pat = re.compile(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?:['\u2019]s)?(?![A-Za-z0-9])",
                     re.IGNORECASE)
    out, last, n = [], 0, 0
    for m in pat.finditer(trans):
        # `\w` would also match Chinese, so a term glued straight to CJK
        # ("开Ford") must still count as a standalone word. Only a latin run, a
        # url or a dotted/deep path marks the term as part of something bigger.
        before = trans[max(0, m.start() - 16):m.start()]
        after = trans[m.end():m.end() + 4]
        # "Ford." ends a sentence and must be replaced; only a dot/hyphen that is
        # followed by more latin is a domain or a model number ("Ford.com",
        # "Ford-150") and has to be left alone
        if (re.search(r"(https?://|www\.|[A-Za-z0-9_@/.-]$)", before, re.IGNORECASE)
                or re.match(r"[./_\-][A-Za-z0-9]", after)):
            continue
        out.append(trans[last:m.start()])
        out.append(tgt)
        last = m.end()
        n += 1
    if not n:
        return trans, 0
    out.append(trans[last:])
    return "".join(out), n


def _protected_spans(trans: str, strings) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for text in strings:
        if not text:
            continue
        at = trans.find(text)
        while at != -1:
            spans.append((at, at + len(text)))
            at = trans.find(text, at + 1)
    return spans


def _longer_names(trans: str, alias: str, counts: dict, taken: set[str]) -> list[tuple[int, int]]:
    """Stretches of text where the alias is part of some *longer* name.

    Chinese has no word boundaries, so 米娜 inside 米娜莉 / 杰克 inside 杰克逊 is
    indistinguishable by shape alone — but a real longer name repeats. A string
    that contains the alias, looks like a name and occurs at least twice is its
    own entity, and occurrences covered by it must not be rewritten."""
    return _protected_spans(trans, [
        cand for cand, n in counts.items()
        if n >= 2 and len(cand) > len(alias) and alias in cand
        and _name_like(cand) and cand not in taken
        and not any(v in cand for v in taken)
    ])


def _replace_free(trans: str, alias: str, tgt: str,
                  mask: list[tuple[int, int]]) -> tuple[str, int]:
    """Replace only the occurrences of `alias` that stand outside every masked
    longer name. Returns (text, replaced)."""
    out, last, n = [], 0, 0
    for m in re.finditer(re.escape(alias), trans):
        i = m.start()
        if any(a <= i and i + len(alias) <= b for a, b in mask):
            continue                     # part of 米娜莉, not a mention of 米娜
        out.append(trans[last:i])
        out.append(tgt)
        last = m.end()
        n += 1
    if not n:
        return trans, 0
    out.append(trans[last:])
    return "".join(out), n


def _swap_alias(job: dict, idx: int, trans: str, term: str, tgt: str) -> tuple[str, int, str]:
    """Rewrite the other Chinese spelling this chunk used for the same term.

    Aliases already learned for this term are applied directly. Otherwise the
    chunk's own translation is searched for a name-like CJK string that repeats
    exactly as often as the term does in the source — the same evidence the
    learner uses — and only when that candidate is unique.

    Two rules keep it from eating a different character: a candidate may never
    contain (or be contained in) another agreed rendering — 杰克 must not be
    taken for 杰克逊 — and only the occurrences that stand outside a longer
    repeated name are rewritten, so 米娜莉 keeps its own spelling.
    """
    # never touch a string that is already the agreed rendering of some *other*
    # term: that is how 卡尔 would be rewritten to 米拉 by a count coincidence
    taken = {str(v) for k, v in (job.get("glossary") or {}).items() if k != term}
    counts, _first = _cjk_counts(trans)
    known = (job.get("glossary_aliases") or {}).get(term) or []
    for alias in known:
        if not alias or alias == tgt or alias not in trans:
            continue
        if any(v in alias or alias in v for v in taken):
            continue
        new, n = _replace_free(trans, alias, tgt,
                               _longer_names(trans, alias, counts, taken))
        if n:
            return new, n, alias
    src = job["chunks"][idx]["source"]
    want = _count_term(src, term)
    if want < 2:
        return trans, 0, ""
    cands = [t for t, c in counts.items()
             if c == want and _name_like(t) and t != tgt
             and not any(v in t or t in v for v in taken | {tgt})]
    cands = [t for t in cands if not any(t != o and t in o for o in cands)]
    if len(cands) != 1:
        return trans, 0, ""
    alias = cands[0]
    mask = _longer_names(trans, alias, counts, taken)
    new, n = _replace_free(trans, alias, tgt, mask)
    # if part of the count was borrowed from a longer name, this string is not
    # the alias: leave the chunk to the model rather than guess
    if n != want:
        return trans, 0, ""
    return new, n, alias


def _repair_misses(job: dict, idx: int, trans: str,
                   findings: list[dict]) -> tuple[str, list[dict], list[tuple[str, str]]]:
    """Try to satisfy the term misses mechanically before asking the model for a
    rewrite.

    Returns the (possibly edited) text, what was changed, and the aliases that
    were only *proposed* — a translation that still fails QC gets thrown away, so
    an alias read off it must not become a fact about the book. Longest term
    first: `Ram 1500` has to be handled before `Ram`, or the short one eats it."""
    fixed: list[dict] = []
    pending: list[tuple[str, str]] = []
    misses = [f for f in findings
              if f.get("kind") == "glossary_miss" and f.get("level") == "error"]
    for f in sorted(misses, key=lambda f: -len(str(f.get("term") or ""))):
        term, tgt = str(f.get("term") or ""), str(f.get("expected") or "")
        if not term or not tgt:
            continue
        new, n = _swap_latin(trans, term, tgt)
        if n:
            trans = new
            fixed.append({"term": term, "via": "latin", "count": n})
            continue
        new, n, alias = _swap_alias(job, idx, trans, term, tgt)
        if n:
            trans = new
            if alias:
                pending.append((term, alias))
            fixed.append({"term": term, "via": "alias", "from": alias, "count": n})
    return trans, fixed, pending


def _promote_learned(job: dict) -> dict:
    """A finished book teaches the account glossary its own names, so the next
    volume opens already knowing them. Conflicting or drifting terms are left
    for `remember_glossary(overrides=...)` — promotion is never allowed to
    overwrite an agreed rendering."""
    g = job.get("glossary") or {}
    if not g:
        return {"promoted": [], "kept": [], "skipped": []}
    drifting = {d["term"] for d in _consistency(job)["drift"]}
    mined = {c["name"] for c in _name_candidates(job["chunks"], {})}
    shadowed = job.get("glossary_shadow") or {}
    terms = _global_glossary()
    auto = _global_auto()
    promoted, kept, skipped = [], [], []
    for term, tgt in g.items():
        tgt = str(tgt)
        if term in terms:
            if terms[term] != tgt:
                skipped.append({"term": term, "kept": terms[term], "book": tgt})
            continue
        if term in drifting:
            skipped.append({"term": term, "book": tgt, "why": "drifted in this book"})
            continue
        if term in shadowed:
            skipped.append({"term": term, "book": tgt,
                            "why": "book-specific, the series keeps its own rendering"})
            continue
        if term not in mined:
            kept.append(term)         # appears too rarely to carry over
            continue
        terms[term] = tgt
        promoted.append({"term": term, "rendering": tgt})
    if promoted:
        _write_global_glossary(terms, auto | {p["term"] for p in promoted})
    return {"promoted": promoted, "kept": kept[:20], "skipped": skipped}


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


def _mentions(text: str, term: str) -> bool:
    """Does this text really use `term`? For a capitalized latin term, casing is
    part of the name: "the water still held winters chill" is the season, not
    Winters the man, and demanding 温特斯 there refuses a correct sentence."""
    if not term:
        return False
    if term[:1].isupper() and re.search(r"[A-Za-z]", term):
        return re.search(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])",
                         text or "") is not None
    return _contains_term(text, term)


_NAME_STOP_BEFORE = {
    "the", "a", "an", "in", "of", "and", "or", "at", "on", "for", "to", "with",
    "from", "but", "by", "as", "is", "was", "were", "his", "her", "their",
    "our", "this", "that", "these", "those", "said", "says", "about", "near",
    "into", "over", "under", "after", "before", "towards", "toward", "than",
}


def _name_part_only(text: str, term: str) -> bool:
    """Every mention is glue inside a longer name, so demanding its own
    rendering would make the book worse: `Park Lane` is a street (帕克巷), not a
    person called Lane; `Western Europe` is 西欧, not Europe. Sentence-initial
    words ("The", "In", …) never count as the longer name."""
    if not term or not re.search(r"[A-Za-z]", term):
        return False
    pat = re.compile(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])")
    seen = False
    for m in pat.finditer(text or ""):
        seen = True
        before = (text or "")[max(0, m.start() - 32):m.start()]
        mm = re.search(r"([A-Z][\w'\-]*)\s+$", before)
        if not mm or mm.group(1).lower() in _NAME_STOP_BEFORE:
            return False            # at least one standalone use: the term counts
    return seen


def _count_mentions(text: str, term: str) -> int:
    """How many times does this text really use `term`? Same casing and
    word-boundary rule as `_mentions`: "strangers" is not a mention of Ranger,
    and "winters chill" is not a mention of Winters."""
    if not term:
        return 0
    if term[:1].isupper() and re.search(r"[A-Za-z]", term):
        pat = r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])"
        return len(re.findall(pat, text or ""))
    return len(re.findall(re.escape(term), text or "", re.I))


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


def _qc(src_paras: list[str], trans: str, glossary: dict, target_lang: str,
        soft: set[str] | None = None,
        aliases: dict[str, list[str]] | None = None,
        senses: dict | None = None) -> list[dict]:
    soft = soft or set()
    aliases = aliases or {}
    senses_map = senses or {}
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
    renderings = {str(v) for v in glossary.values()}
    for term, tgt in glossary.items():
        if not _mentions(src_joined, term):
            continue
        if _nested_only(src_joined, term, glossary):
            continue
        if _name_part_only(src_joined, term):
            continue        # Park Lane / Western Europe: part of a longer name
        senses = _senses(senses_map, term)
        if any(_term_rendered(trans, term, x["rendering"], renderings) for x in senses):
            continue
        if senses:
            findings.append({
                "level": "error", "kind": "glossary_miss", "ambiguous": True,
                "detail": f"term {term!r} appears in source but none of its "
                          f"{len(senses)} renderings is in the translation",
                "term": term, "expected": senses[0]["rendering"],
                "senses": senses,
                "para_index": [i for i, p in enumerate(src_paras)
                               if _mentions(p, term) and not _name_part_only(p, term)],
            })
            continue
        if _term_rendered(trans, term, str(tgt), renderings):
            continue
        # a declared alias is a rendering this book is allowed to use: the model
        # said out loud that this spelling is the same referent, and the server
        # has no standing to overrule it
        if any(_term_rendered(trans, term, str(a), renderings)
               for a in aliases.get(term, [])):
            continue
        # Point at the paragraphs that need the term, but name no tool here. At
        # deliver time this text is not stored yet, so patch_chunk cannot touch
        # it; a hint that said "patch_chunk" sent a model off writing scripts to
        # do a thing the server would always refuse. Each caller says how to act:
        # a refused chunk is re-delivered whole, an accepted one is patched.
        where = [i for i, p in enumerate(src_paras)
                 if _mentions(p, term) and not _name_part_only(p, term)]
        if not where:
            continue
        inside = _covering(trans, str(tgt), renderings)
        findings.append({
            # a rendering the server guessed once is a hint, not a contract: it
            # only becomes blocking after a second chunk confirms it
            "level": "warn" if term in soft else "error", "kind": "glossary_miss",
            **({"soft": True} if term in soft else {}),
            "detail": f"term {term!r} appears in source but {tgt!r} missing from translation"
                      + (f" (only inside {'/'.join(inside)})" if inside else ""),
            "term": term, "expected": str(tgt), "para_index": where,
            **({"covered_by": inside} if inside else {}),
            "repair": f"render {term!r} as {str(tgt)!r} in the paragraphs above",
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
    # Leftover latin is only meaningful when the target script is CJK: an English
    # or French translation is all latin by definition. But a word that survives in
    # a Chinese paragraph is not a style note — the reader is handed "rattling" in
    # the middle of a sentence — so it blocks the chunk the way a missing name does.
    # What the book is entitled to keep is not reported: URLs, the whitelist below,
    # roman numerals, and any rendering the glossary or a declaration is itself
    # written in (a term whose target side is latin stays latin on purpose).
    if {s.lower() for s in tgt_scripts} & {"han", "hiragana", "katakana", "hangul"}:
        keep = _latin_keep(glossary, aliases)
        stray = _stray_latin(trans, keep, src_joined)
        if stray:
            where = [n for n, p in enumerate(t_paras) if _stray_latin(p, keep, src_joined)]
            findings.append({
                "level": "error", "kind": "stray_latin",
                "detail": f"中文句子里还留着英文单词: {', '.join(stray[:8])}"
                          + (f" 等共 {len(stray)} 个" if len(stray) > 8 else ""),
                "words": stray, "paras": where,
                "repair": "把这些词译成中文，整块重交一次",
            })
    return findings


# Words that are legitimately latin inside a Chinese paragraph: URLs, brand and
# model names. Anything else of three or more letters is reported as leftover —
# the export of one real book carried 93 of them ("rattling", "meanwhile",
# "hood"), which per-chunk QC at the time could not see at all.
_LATIN_OK = {"www", "http", "https", "com", "org", "net", "io",
             "mba", "ihop", "gmc", "bmw", "tv", "pc", "gps",
             "dna", "diy", "atm", "hiv", "usb", "dvd", "cd", "pdf"}

_LATIN_TOKEN = re.compile(r"[A-Za-z][A-Za-z'\u2019\-]{2,}")
_ROMAN = re.compile(r"^M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$")
_NO_SCAN = re.compile(r"https?://\S+|www\.\S+|\S+@\S+\.\S+")


def _latin_keep(glossary: dict, aliases: dict[str, list[str]]) -> set[str]:
    """Latin a book is allowed to show inside Chinese: the whitelist plus every
    rendering the glossary or a declaration is itself written in."""
    keep = set(_LATIN_OK)
    for text in list(glossary.values()) + [a for al in aliases.values() for a in al]:
        for m in _LATIN_TOKEN.finditer(str(text)):
            keep.add(m.group(0).lower())
    return keep


def _is_numeral(token: str, src: str | None) -> bool:
    """A chapter numeral ("III", "XIV") is ours to keep, but "MIX" and "CIVIL"
    are roman-shaped English words: accept the token only when the source used
    the same spelling in capitals as a numeral itself."""
    if not (2 <= len(token) <= 7) or not token.isupper() or not _ROMAN.match(token):
        return False
    if src is None:
        return True
    return re.search(rf"(?<![A-Za-z]){token}(?![A-Za-z])", src) is not None


def _stray_latin(text: str, keep: set[str] | None = None,
                 src: str | None = None) -> list[str]:
    keep = set(_LATIN_OK) if keep is None else keep
    text = _NO_SCAN.sub(" ", text)          # a URL is not an untranslated word
    seen: list[str] = []
    for m in _LATIN_TOKEN.finditer(text):
        w = m.group(0)
        low = w.lower().strip("'-")
        if len(low) < 3 or low in keep:
            continue
        if _is_numeral(w, src):
            continue                         # III, XIV — chapter numerals
        if w not in seen:
            seen.append(w)
    return seen


# ---------------------------------------------------------------- job helpers

MAX_ATTEMPTS = 3  # an error-level chunk blocks the queue for this many tries


def _spent(job: dict, seq) -> bool:
    """Is this chunk's next delivery its last? Two refusals earn a third try, and
    the third is stored whatever QC still thinks. A dictionary entry and a place
    name can share a spelling, and a checker that cannot tell "Avery the town"
    from "Avery the girl" should not cost the book a chapter."""
    return _tries(job, seq) + 1 >= MAX_ATTEMPTS


def _far_too_short(chunk: dict, text: str) -> bool:
    """A placeholder is not a translation. Storing a stub in a slot that wanted a
    whole chunk deletes the span silently; a hole at least shows up in
    job_status and in the export header, so this is the one refusal that keeps
    refusing on the last try. Thresholds are deliberately loose — a real
    translation into Chinese keeps roughly half the character count of the
    English, and a one-sentence chunk is exempt."""
    src = sum(1 for c in (chunk.get("source") or "") if not c.isspace())
    got = sum(1 for c in (text or "") if not c.isspace())
    return src >= 20 and got < max(8, src * 0.15)


def _force(findings: list[dict]) -> list[dict]:
    """The stored text keeps its findings, marked: accepted, but not clean."""
    return [({**f, "level": "warn", "forced": True} if f.get("level") == "error" else f)
            for f in findings]


def _stuck(job: dict, seq, text: str) -> bool:
    """Byte-for-byte the text that was just refused. The model had its turn to
    change something and changed nothing, so a second refusal buys another wait
    and another identical delivery — chunk 1 of volume three spent two rounds
    exactly that way (3,129 chars, the same sha twice)."""
    rej = (job.get("rejects") or {}).get(str(seq)) or []
    return bool(rej) and rej[-1].get("text_sha") == _sha(text)


def _name_only(findings: list[dict]) -> bool:
    """Every complaint left is about a name. Names are the one thing the server
    cannot adjudicate: the same spelling can be a girl and a town, and only a
    reader knows which one this paragraph means. Structure it can judge, so
    structure still gets refused."""
    errs = [f for f in findings if f.get("level") == "error"]
    return bool(errs) and all(f.get("kind") == "glossary_miss" for f in errs)


def _is_possessive(term: str) -> bool:
    return term.strip().endswith(("'s", "’s"))


def _base_rendering(tgt: str) -> str:
    """'亚伦的' -> '亚伦': the noun a possessive term renders to."""
    core = tgt.strip()
    for suffix in ("的", "之"):
        if core.endswith(suffix) and len(core) > len(suffix):
            return core[:-len(suffix)]
    return ""


def _covered(trans: str, tgt: str, longer) -> int:
    """How many occurrences of `tgt` sit inside a longer agreed rendering.

    Chinese has no word boundaries, so 米娜 occurs inside 米娜莉 as a substring.
    The dictionary is the only reliable tokenizer available: when both names are
    known, occurrences covered by the longer one are not mentions of the shorter
    one."""
    hits = [m.start() for m in re.finditer(re.escape(tgt), trans)]
    if not hits:
        return 0
    spans = _protected_spans(trans, [o for o in longer
                                     if o and o != tgt and len(o) > len(tgt)
                                     and tgt in o])
    if not spans:
        return 0
    return sum(1 for i in hits if any(a <= i and i + len(tgt) <= b for a, b in spans))


def _covering(trans: str, tgt: str, longer) -> list[str]:
    """The longer dictionary renderings that occur here and contain `tgt` — 米娜
    丽 when the chunk talks about her instead of 米娜."""
    return sorted(o for o in (longer or ())
                  if o and o != tgt and len(o) > len(tgt) and tgt in o and o in trans)


def _term_rendered(trans: str, term: str, tgt: str, others=None) -> bool:
    """Is the glossary term rendered? A possessive source term ("Arron's") is
    satisfied by the base name alone: Chinese drops the possessive particle
    whenever the sentence already implies it, and demanding the literal
    "亚伦的" flags correct prose as a miss — which burns a whole 10k-char
    regeneration on every chunk that happens to dodge it."""
    if _contains_term(trans, tgt):
        # whole-token rule: `米娜莉` is not a mention of `米娜`. Only longer
        # *dictionary* renderings mask, because verbs glued to a name (米娜说)
        # are ordinary Chinese and must keep counting
        if not (others and not _LATIN_WORD.search(tgt)
                and _covered(trans, tgt, others) >= trans.count(tgt)):
            return True
    for alt in _rendering_alternatives(tgt):
        if _contains_term(trans, alt):
            return True
    if _is_possessive(term):
        base = _base_rendering(tgt)
        return bool(base) and _contains_term(trans, base)
    return False


def _rendering_alternatives(tgt: str) -> list[str]:
    """"福特的／福特（主义）" is one decision with two allowed spellings, not a
    string to match literally. The audit has always been allowed to write that
    shape, so QC has to read it: otherwise a correct 福特式的 is refused twice and
    the chunk is force-accepted over a slash."""
    if not tgt or not re.search(r"[／/（(]", tgt):
        return []
    out: list[str] = []
    for part in re.split(r"[／/]", tgt):
        bare = re.sub(r"[（(].*?[）)]", "", part).strip()
        for cand in (bare, part.strip()):
            if len(cand) >= 2 and cand != tgt and cand not in out:
                out.append(cand)
    return out


# Characters that turn "a name plus the next word" into an ordinary phrase
# instead of a longer name: 米娜说 is Mira speaking, not a person called 米娜说.
_NAME_GLUE = frozenset("说问道喊叫答想让看走来去到在把被给跟和与还就这那的了着过是不没也都又而但")
# Category words that attach to a name without renaming it: the Ram *truck* is
# 公羊车, and a ranger station is 护林站; neither is a new proper noun.
_NAME_CATEGORY = frozenset("车卡船站队号家桥厂店村镇县州城楼宅院室门窗皮")
# Suffixes that make a name part of a longer *ordinary* noun in Chinese: 福斯特先生
# and 条件设置中心 use the agreed rendering, they do not rename anybody.
_NAME_SUFFIX = ("先生", "女士", "小姐", "太太", "博士", "教授", "老师", "医生",
                "大夫", "长官", "校长", "主任", "中心", "公司", "学院", "大学",
                "学校", "局长", "部長", "部长")


def _never_bare(src: str, trans: str, term: str, tgt: str,
                renderings) -> tuple[str, int] | None:
    """The agreed rendering never appears on its own in this chunk: every
    occurrence is the first half of a longer string that answers to nothing in
    the source.

    A glossary entry is a decision about the book, so a chunk has to *use* the
    decision, not merely contain its characters. Jenny rendered as 珍妮特 in
    every paragraph passes a substring test and still renames her — and the
    dictionary cannot rule on it, because 珍妮特 is not an entry; that is the one
    direction "the dictionary is the tokenizer" cannot see. So read the text: a
    longer run that swallows every occurrence, is not a name the dictionary
    already knows, and matches nothing in the source, is a different name.

    Reported as a fact, never as a verdict: 公羊车 and 小温特斯 are ordinary
    Chinese for "the Ram truck" and "little Winters", and a checker that cannot
    tell those from 珍妮特 should say what it sees and let the reader judge."""
    if not tgt or len(tgt) < 2 or _LATIN_WORD.search(tgt):
        return None
    hits = [m.start() for m in re.finditer(re.escape(tgt), trans)]
    if not hits:
        return None
    counts, _first = _cjk_counts(trans, min_len=len(tgt) + 1, max_len=len(tgt) + 2)
    hosts = {h: n for h, n in counts.items()
             if n >= 2 and h.startswith(tgt) and h not in renderings
             and not any(h in r for r in renderings)
             and not any(ch in _NAME_GLUE or ch in _NAME_CATEGORY
                         for ch in h[len(tgt):])
             and not any(s.startswith(h[len(tgt):]) for s in _NAME_SUFFIX)
             and not _count_term(src, h)}
    if not hosts:
        return None
    spans = _protected_spans(trans, hosts)
    if not all(any(a <= i and i + len(tgt) <= b for a, b in spans) for i in hits):
        return None
    host, n = max(hosts.items(), key=lambda kv: (kv[1], len(kv[0])))
    return host, n


def _count_term_loose(text: str, term: str) -> int:
    """`_count_term` but tolerant of an inflected tail. The dictionary holds
    "Solidarity Service"; the book writes "Solidarity Services"; with an exact
    count the longer entry covers nothing, the shorter head is then demanded as a
    stand-alone word, and a correct 团结礼拜 is refused twice and forced in."""
    if not term:
        return 0
    t, hay = term.lower(), (text or "").lower()
    if _LATIN_WORD.search(t):
        return len(re.findall(r"(?<![a-z0-9])" + re.escape(t) + r"(?:s|es)?(?![a-z0-9])",
                              hay))
    return hay.count(t)


def _nested_only(src: str, term: str, glossary: dict) -> bool:
    """Every occurrence of `term` sits inside a longer glossary term that also
    occurs here — `Ram` inside `Ram 1500`. The longer entry carries the meaning,
    so the nested one is neither missing nor drifted."""
    inner = _count_term(src, term)
    if not inner:
        return False
    covered = sum(_count_term_loose(src, longer) for longer in glossary
                  if longer != term and len(longer) > len(term) and term in longer)
    return covered >= inner


def _tries(job: dict, seq) -> int:
    """Delivery attempts for one chunk, accepted or not.

    Rejected texts are never stored, so the counter cannot live on the slot any
    more — it lives in `job["tries"]` and survives a refusal."""
    return int((job.get("tries") or {}).get(str(seq), 0))


def _trail(job: dict, seq) -> list[dict]:
    """The live attempt log of one chunk (mutating: callers append)."""
    return job.setdefault("trail", {}).setdefault(str(seq), [])


def _trail_read(job: dict, seq) -> list[dict]:
    """Same log, without creating it — for read-only status paths."""
    return (job.get("trail") or {}).get(str(seq)) or []


def _note_attempt(job: dict, seq, level: str, findings: list[dict],
                  secs: float | None = None, keep: int = 8) -> list[dict]:
    """One line per delivery, kept outside the slot.

    It used to live on the chunk record, which meant a rejected attempt that was
    never written — or a later retry — erased the trail of what happened before.
    Kinds only: the texts would double the file size."""
    entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "level": level,
             "kinds": [f.get("kind") for f in findings
                       if f.get("level") in ("error", "warn")]}
    if secs is not None:
        entry["secs"] = secs
    log = _trail(job, seq)
    log.append(entry)
    del log[:-keep]
    return log


def _bump_try(job: dict, seq) -> int:
    tries = job.setdefault("tries", {})
    tries[str(seq)] = int(tries.get(str(seq), 0)) + 1
    return tries[str(seq)]


def _reject(job: dict, seq, text: str, findings: list[dict],
            secs: float | None = None) -> int:
    """Record a delivery that failed QC, without touching the slot.

    Kinds, size, sha and a short head are enough for forensics; the full text is
    deliberately dropped, because a rejected span must never reach the export.
    The chunk therefore stays pending until it is accepted or its tries run out.
    """
    n = _bump_try(job, seq)
    _note_attempt(job, seq, "error", findings, secs)
    rej = job.setdefault("rejects", {}).setdefault(str(seq), [])
    rej.append({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "tries": n,
                "kinds": [f.get("kind") for f in findings
                          if f.get("level") in ("error", "warn")],
                "findings": findings,
                "chars": len(text), "paras": len(_paragraphs(text)),
                "text_sha": _sha(text), "head": text.strip()[:80]})
    del rej[:-8]
    return n


def _accept(job: dict, seq, text: str, level: str, findings: list[dict],
            frame: dict | None, *, repaired: list | None = None,
            verified: bool = True, secs: float | None = None) -> int:
    """Write accepted text into the slot. `ok`/`warn` only.

    This is the single writer of `job["translations"]`, so the invariant "a slot
    holds text that passed QC" cannot be broken by a new call site."""
    if level == "error":
        raise ValueError("_accept() refuses error-level text; use _reject()")
    n = _bump_try(job, seq)
    _note_attempt(job, seq, level, findings, secs)
    job["translations"][str(seq)] = {
        "text": text, "status": level, "findings": findings, "attempts": n,
        "accepted": True,
        "verified": verified, "chunk_sha": _sha(job["chunks"][seq]["source"]),
        "text_sha": _sha(text), "frame": frame or _frame(job, seq),
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "attempt_log": list(_trail(job, seq)),
        **({"repaired": repaired} if repaired else {}),
    }
    return n


def _migrate(job: dict) -> bool:
    """Move pre-existing error-level records out of the slots. Idempotent.

    Older jobs kept a refused attempt *inside* `translations` (status "error"),
    which is how a chunk could simultaneously be "not done" and hold text the
    export would happily print — one real job ended up with a chunk whose stored
    translation belonged to the next chunk. Nothing is rewritten here beyond that
    move: kinds/size/sha/head go to `rejects`, the text is dropped.
    """
    changed = False
    for seq, rec in list((job.get("translations") or {}).items()):
        if not isinstance(rec, dict) or rec.get("status") != "error":
            continue
        if rec.get("accepted") or rec.get("forced") or rec.get("patched"):
            # A slot written by this version is never legacy debris, even when it
            # still carries error-level findings: "accepted but flagged" is a real
            # state (third-try force, or a patch that fixed one paragraph of two).
            # Deleting it made a kept chunk look untranslated on the next read.
            continue
        text = str(rec.get("text") or "")
        tries = max(int(rec.get("attempts", 1) or 1), _tries(job, seq))
        job.setdefault("tries", {})[seq] = tries
        log = _trail(job, seq)
        for a in rec.get("attempt_log") or []:
            if isinstance(a, dict):
                log.append(a)
        del log[:-8]
        rej = job.setdefault("rejects", {}).setdefault(seq, [])
        rej.append({"at": rec.get("at", ""), "tries": tries,
                    "kinds": sorted({a.get("kind") for a in rec.get("findings") or []
                                     if a.get("level") in ("error", "warn")}),
                    "findings": rec.get("findings") or [],
                    "chars": len(text), "paras": len(_paragraphs(text)),
                    "text_sha": _sha(text), "head": text.strip()[:80],
                    "migrated": True})
        del rej[:-8]
        del job["translations"][seq]
        changed = True
    return changed


def _cursor(job: dict) -> int | None:
    """Next chunk to work on: in index order, one that has never been accepted,
    skipping chunks whose tries are spent (deferred) so a job cannot deadlock.

    A rejected delivery leaves no slot behind, so the same chunk simply comes
    back — retrying is the cursor's job, not a side effect of a broken slot."""
    for i in range(len(job["chunks"])):
        if str(i) in job["translations"]:
            continue
        if _tries(job, i) >= MAX_ATTEMPTS:
            continue
        return i
    return None


def _deferred(job: dict) -> list[int]:
    """Chunks whose tries are spent and that therefore have no text at all."""
    return [i for i in range(len(job["chunks"]))
            if str(i) not in job["translations"] and _tries(job, i) >= MAX_ATTEMPTS]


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


def _consistency(job: dict, limit: int = 20) -> dict:
    """Cross-chunk glossary pass: for every term, which submitted chunks used a
    different rendering. Catches drift introduced before the term was added,
    which per-chunk QC at submit time can never see."""
    total = len(job["chunks"])
    glossary = job.get("glossary") or {}
    added = job.get("glossary_added") or {}
    renderings = {str(v) for v in glossary.values()}
    trans = job["translations"]
    aliases = _permitted(job)
    drift: list[dict] = []
    drift_soft: list[dict] = []
    soft = _soft_terms(job)
    never: dict[tuple[str, str], dict] = {}
    pending: set[int] = set()
    for term, tgt in glossary.items():
        hits = [i for i in range(total) if _mentions(job["chunks"][i]["source"], term)]
        if not hits:
            continue
        hits = [i for i in hits
                if not _nested_only(job["chunks"][i]["source"], term, glossary)]
        pending.update(i for i in hits if str(i) not in trans)
        if _senses((job.get("glossary_senses") or {}), term):
            continue                 # two senses, two spellings: not drift
        bad = [i for i in hits if str(i) in trans
               and not _term_rendered(trans[str(i)]["text"], term, str(tgt),
                                      renderings)
               and not any(_term_rendered(trans[str(i)]["text"], term, str(a),
                                          renderings)
                           for a in aliases.get(term, []))]
        for i in hits:
            rec = trans.get(str(i))
            if not rec:
                continue
            got = _never_bare(job["chunks"][i]["source"], rec["text"],
                              term, str(tgt), renderings)
            if got:
                host, n = got
                ent = never.setdefault((term, host),
                                       {"term": term, "expected": str(tgt),
                                        "found": host, "mentions": 0, "chunks": []})
                ent["mentions"] += n
                ent["chunks"].append(i)
        if not bad:
            continue
        stamp = added.get(term, "")
        row = {
            "term": term, "expected": str(tgt), "chunks": bad,
            "added_at": stamp,
            "submitted_before_term_existed": [i for i in bad
                                              if stamp and trans[str(i)].get("at", "") <= stamp],
        }
        # An ordinary noun the audit filed under `other` can be written another
        # way without the book drifting; QC already only warns for it, so the
        # export verdict must not go strict through this side door.
        (drift_soft if term in soft else drift).append(row)
    weak = _weak_coverage(job)
    stray = _stray_chunks(job)
    return {"terms_checked": len(glossary),
            "drift": drift[:limit],
            "drift_terms": len(drift),
            "drift_chunks": sorted({i for d in drift for i in d["chunks"]}),
            "drift_soft_terms": len(drift_soft),
            "drift_soft": drift_soft[:limit],
            "swapped": sorted(never.values(), key=lambda d: -d["mentions"])[:limit],
            "swapped_chunks": sorted({i for v in never.values() for i in v["chunks"]}),
            "weak_coverage": weak[:limit],
            "weak_chunks": sorted({w["chunk"] for w in weak}),
            "stray_latin": stray[:limit],
            "stray_chunks": sorted({s["chunk"] for s in stray}),
            "declared": [{"term": d.get("term"), "as": d.get("as"),
                          **({"why": d["why"]} if d.get("why") else {})}
                         for d in job.get("glossary_declared") or []],
            "pending_chunks": sorted(pending),
            "clean": not drift}


def _stray_chunks(job: dict) -> list[dict]:
    """Chunks whose translation still carries latin words, worst first — with the
    paragraph numbers, so the leftovers can be fixed one paragraph at a time
    instead of regenerating the whole chunk."""
    out = []
    keep = _latin_keep(job.get("glossary") or {}, _permitted(job))
    for i in _submitted(job):
        text = job["translations"][str(i)]["text"]
        src = job["chunks"][i]["source"]
        # same source argument QC saw, or a chapter numeral QC waved through is
        # re-flagged here and an uppercase English word is waved through instead
        words = _stray_latin(text, keep, src)
        if not words:
            continue
        src_paras = _paragraphs(src)
        paras = [n for n, p in enumerate(_paragraphs(text))
                 if _stray_latin(p, keep, src_paras[n] if n < len(src_paras) else src)]
        out.append({"chunk": i, "count": len(words), "words": words[:12],
                    "paras": paras})
    out.sort(key=lambda s: -s["count"])
    return out


def _weak_coverage(job: dict, min_mentions: int = 3,
                   floor: float = 0.5) -> list[dict]:
    """A term present in the source but rendered far fewer times than it occurs.

    Per-chunk QC only asks "does the agreed rendering appear anywhere in this
    chunk", so a block that renders a name correctly once and wrongly eight
    times still passes — we shipped one that alternated 亚伦 / 阿伦 that way.
    Counting mentions cannot prove the wrong ones, but a ratio below the floor
    is a strong enough smell to report. Advisory only: it never gates a chunk.
    """
    out: list[dict] = []
    for term, tgt in (job.get("glossary") or {}).items():
        base = _base_rendering(str(tgt)) if _is_possessive(term) else ""
        for i, chunk in enumerate(job["chunks"]):
            rec = job["translations"].get(str(i))
            if not rec:
                continue
            mentions = _count_mentions(chunk["source"], term)
            if mentions < min_mentions:
                continue
            rendered = rec["text"].count(str(tgt))
            if base:
                rendered += rec["text"].count(base)
            if rendered >= mentions * floor:
                continue
            out.append({"chunk": i, "term": term, "expected": str(tgt),
                        "source_mentions": mentions, "rendered": rendered})
    return out


def _frame(job: dict, idx: int) -> dict:
    """Packet header for one chunk. `prev_source_sha` chains each frame to the
    chunk before it, so a misplaced frame is detectable without trusting the
    caller's memory of the index."""
    src = job["chunks"][idx]["source"]
    return {"job_id": job["id"], "seq": idx, "total": len(job["chunks"]),
            "source_sha": _sha(src),
            "prev_source_sha": _sha(job["chunks"][idx - 1]["source"]) if idx else "",
            "para_count": job["chunks"][idx]["para_count"],
            "chars": job["chunks"][idx]["chars"],
            "target_lang": job["target_lang"],
            "glossary_rev": job.get("glossary_rev", 0)}


def _check_frame(job: dict, frame: dict) -> tuple[int | None, dict | None]:
    """Validate a header before any state changes. Returns (seq, None) or
    (None, error payload)."""
    if not isinstance(frame, dict):
        return None, {"ok": False, "error": "frame must be an object with seq/source_sha"}
    total = len(job["chunks"])
    seq = frame.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or not 0 <= seq < total:
        return None, {"ok": False, "error": f"frame.seq must be 0..{total - 1}, got {seq!r}"}
    if frame.get("job_id") and frame["job_id"] != job["id"]:
        return None, {"ok": False, "error": "wrong_job",
                      "detail": f"frame belongs to job {frame['job_id']}, not {job['id']}"}
    src = job["chunks"][seq]["source"]
    if frame.get("source_sha") and frame["source_sha"] != _sha(src):
        pending = _cursor(job)
        return None, {"ok": False, "error": "wrong_slot",
                      "detail": f"frame.source_sha does not match chunk {seq}",
                      "expected_source_sha": _sha(src),
                      "expected_source_head": src[:80],
                      "pending_frame": _frame(job, pending) if pending is not None else None,
                      "hint": "call next_chunk again and translate the chunk it returns; "
                              "resubmit with pending_frame exactly as given"}
    prev = frame.get("prev_source_sha", "")
    if prev:
        expected_prev = _sha(job["chunks"][seq - 1]["source"]) if seq else ""
        if prev != expected_prev:
            pending = _cursor(job)
            return None, {"ok": False, "error": "broken_chain",
                          "detail": f"frame.prev_source_sha does not chain to chunk {seq - 1}",
                          "expected_prev_source_sha": expected_prev,
                          "pending_frame": _frame(job, pending) if pending is not None else None,
                          "hint": "the frame was built from stale state; use pending_frame as is"}
    return seq, None


def _tidy_source(text: str) -> str:
    """A PDF wraps a paragraph at a fixed width, so paragraphs carry single
    newlines inside them. A model reads those as paragraph breaks and returns one
    paragraph more than it was given, which shifts every later paragraph in the
    chunk. Blank lines still separate paragraphs, so only inner single newlines
    are folded into spaces — for the model only, the stored source is untouched.
    """
    if "\n" not in text:
        return text
    blocks = []
    for block in re.split(r"\n[ \t]*\n", text):
        lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
        if lines:
            blocks.append(" ".join(lines))
    return "\n\n".join(blocks)


def _pending_payload(job: dict, nxt: int | None) -> dict:
    """After a successful submit, hand back everything needed for the next chunk
    so the loop costs one tool call per chunk instead of two."""
    if nxt is None:
        return {"finished": True}
    return _seal({"finished": False,
                  "next_frame": _frame(job, nxt),
                  "next_source": job["chunks"][nxt]["source"],
                  "next_para_count": job["chunks"][nxt]["para_count"],
                  "next_prev_tail": _tail(job["chunks"][nxt - 1]["source"]) if nxt else ""},
                 job)


def _lean(job: dict) -> bool:
    """Lean mode (default): the payload carries only what translation needs —
    source, paragraph count, glossary, progress, ticket, pending findings.
    Cross-chunk context is deliberately dropped; the glossary is what keeps
    names and places consistent, so the model need not carry a transcript."""
    return (job.get("context_mode") or "lean") != "full"


# Fields whose value is text the model already produced (or the source of a chunk
# it already translated). Sending them back is pure distraction: the client keeps
# one assistant message for the whole loop, so the server cannot remove what it
# already sent — but it can stop sending fresh copies.
_SEALED_KEYS = ("summary", "prev_translation_tail", "translation_tail",
                "prev_tail", "next_prev_tail", "translated_so_far")


def _seal(payload: dict, job: dict) -> dict:
    """Lean mode: strip every field derived from already-translated content, so a
    receipt holds only the chunk still to be translated, the glossary slice it
    needs, progress and control fields. `full` keeps the continuity fields for
    clients that want them."""
    if not _lean(job):
        return payload
    for key in _SEALED_KEYS:
        payload.pop(key, None)
    return payload


def _integrity(job: dict) -> dict:
    """Re-read every stored frame: payload checksum must still match, and each
    frame's prev_source_sha must chain to the real previous chunk."""
    bad_text, bad_chain = [], []
    for i in _submitted(job):
        rec = job["translations"][str(i)]
        if rec.get("text_sha") and _sha(rec["text"]) != rec["text_sha"]:
            bad_text.append(i)
        fr = rec.get("frame") or {}
        if fr.get("prev_source_sha"):
            expected = _sha(job["chunks"][i - 1]["source"]) if i else ""
            if fr["prev_source_sha"] != expected:
                bad_chain.append(i)
    return {"ok": not bad_text and not bad_chain,
            "payload_checksum_mismatch": bad_text, "chain_broken": bad_chain}


# ---------------------------------------------------------------- tools

def _recent_source_files(limit: int = 8) -> list[dict]:
    """Recent chat attachments, so a client never has to invent a path. Only used
    to enrich a 'file not found' reply."""
    base = _cherry_studio_files()
    if not base.exists():
        return []
    out = []
    files = [p for ext in ("*.txt", "*.md") for p in base.glob(ext)]
    for p in sorted(files, key=lambda q: q.stat().st_mtime, reverse=True)[:limit]:
        st = p.stat()
        out.append({"path": str(p), "kb": round(st.st_size / 1024),
                    "modified": time.strftime("%m-%d %H:%M", time.localtime(st.st_mtime))})
    return out


def _resume_job(data: dict, glossary: dict | None = None, note: str = "",
                pause_every: int = 0) -> dict:
    """Make `data` the current job (optionally merging glossary) and describe it."""
    merged: list[str] = []
    if pause_every > 0 and int(data.get("pause_every") or 0) != pause_every:
        data["pause_every"] = int(pause_every)
        _write(data)
    if glossary:
        incoming = {str(k): str(v) for k, v in glossary.items() if str(k).strip()}
        # the caller's seed has already had the account glossary folded in, so a
        # term this book renders differently must not be dragged back by it
        shadow = data.get("glossary_shadow") or {}
        incoming = {k: v for k, v in incoming.items() if k not in shadow}
        merged = [k for k, v in incoming.items()
                  if (data.get("glossary") or {}).get(k) != v]
        if merged:
            data.setdefault("glossary", {}).update({k: incoming[k] for k in merged})
            data.setdefault("glossary_added", {}).update(
                {k: time.strftime("%Y-%m-%dT%H:%M:%S") for k in merged})
            data["glossary_rev"] = int(data.get("glossary_rev", 0)) + 1
            _write(data)
    # a resumed job picks up renames agreed after it was opened ("second volume
    # keeps inheriting the series' names"), so the contract never goes stale
    fixed, overridden, imported = _apply_global_glossary(
        data.get("glossary") or {}, data.get("glossary_shadow"))
    _mark_imported(data, imported)
    if overridden or fixed != (data.get("glossary") or {}):
        changed = [k for k, v in fixed.items() if (data.get("glossary") or {}).get(k) != v]
        data["glossary"] = fixed
        data.setdefault("glossary_added", {}).update(
            {k: time.strftime("%Y-%m-%dT%H:%M:%S") for k in changed})
        data["glossary_rev"] = int(data.get("glossary_rev", 0)) + 1
        _write(data)
    _set_current(data)
    return {"ok": True, "job_id": data["id"], "title": data.get("title"),
            "resumed": True,
            "chunks_total": len(data["chunks"]),
            "next_index": _cursor(data),
            "done": len(_submitted(data)),
            "glossary_size": len(data.get("glossary") or {}),
            "glossary_merged": sorted(merged),
            "glossary_overridden_by_global": overridden,
            "name_candidates": data.get("name_candidates")
            or _name_candidates(data["chunks"], data.get("glossary")),
            "note": note or f"unfinished job resumed (title: {data.get('title')!r})"}


def _as_local_path(value: str) -> str:
    """Accept whatever a client hands over for a file: a plain path, a quoted
    path, or a file:// URL — chat clients attach files as URLs, and the copy they
    keep is often a uuid-named one. Nothing is guessed beyond that."""
    import urllib.parse
    s = str(value or "").strip().strip('"').strip("'").strip()
    if s.lower().startswith("file:"):
        s = s[5:]
        if s.startswith("//"):
            s = s[2:]
        s = urllib.parse.unquote(s)
        if re.match(r"^/[A-Za-z]:", s):        # /C:/… → C:/…
            s = s[1:]
    return s


@mcp.tool()
@_serialized(None)
def open_job(title: str, source_text: str = "", source_path: str = "",
             target_lang: str = "zh-CN", style_guide: str = "",
             glossary: dict | None = None, glossary_from: str = "",
             chunk_chars: int = 10000,
             auto_export: bool = True, force: bool = False,
             context_mode: str = "lean", pause_every: int = 0) -> dict:
    """Open (or resume) a translation job. Provide source_text OR source_path.
    Chunks the source at paragraph boundaries server-side (default 10000 chars:
    fewer round trips on a long book). Identity is the SOURCE: if an unfinished
    job already covers exactly this text, that job is resumed no matter what
    title you pass, so guessing a different title cannot fork the work. Pass
    force=true to start a fresh job anyway."""
    if not title.strip():
        return {"ok": False, "error": "title is required"}
    if chunk_chars < 100:
        return {"ok": False, "error": "chunk_chars must be >= 100"}

    # glossary precedence: another job's table, then what the caller passed, then
    # the account-wide contract, which always wins
    seed: dict = {}
    inherited_from = ""
    if glossary_from.strip():
        other, oerr = _resolve_job(glossary_from)
        if oerr:
            return oerr
        own = other.get("glossary_shadow") or {}
        seed.update({k: v for k, v in (other.get("glossary") or {}).items()
                     if k not in own})
        inherited_from = other["id"]
    seed.update({str(k): str(v) for k, v in (glossary or {}).items() if str(k).strip()})
    asked = set(seed)                    # named by the caller or the last volume
    seed, overridden, imported = _apply_global_glossary(seed)
    imported -= asked

    if not source_text and not source_path:
        # "continue the book" is a legitimate call: resume whatever is unfinished
        # under this title instead of demanding the file again
        for jf in sorted(_jobs_dir().glob("*.json")):
            try:
                data = _job_file(jf)
            except (OSError, ValueError):
                continue
            if data.get("title") == title and _cursor(data) is not None:
                # `_resume_job` re-applies the account glossary itself (honouring
                # this job's shadow), so passing the already-folded seed would let
                # it override a book-local rendering
                return _resume_job(data, glossary or {k: v for k, v in seed.items()
                                                     if k not in (data.get("glossary_shadow") or {})},
                                   note="unfinished job with same title resumed",
                                   pause_every=pause_every)
        known = [{"job_id": j["id"], "title": j.get("title"), "done": len(_submitted(j)),
                  "chunks": len(j["chunks"])} for j in _all_jobs()
                 if _cursor(j) is not None]
        return {"ok": False, "error": f"no unfinished job titled {title!r}",
                "unfinished_jobs": known,
                "hint": "pass source_path (or source_text) to open a new job, "
                        "or use_job(key=...) to pick one of unfinished_jobs"}

    if bool(source_text) == bool(source_path):
        return {"ok": False, "error": "provide exactly one of source_text / source_path"}
    if source_path:
        source_path = _as_local_path(source_path)   # file:// URL → local path
        p = Path(source_path)
        if not p.exists():
            return {"ok": False, "error": f"file not found: {source_path}",
                    "recent_files": _recent_source_files(),
                    "hint": "把 recent_files 里最像的那条 path 传进来，"
                            "或者直接把正文作为 source_text 传入"}
        text = p.read_text(encoding="utf-8", errors="replace")
    else:
        text = source_text
    if not text.strip():
        return {"ok": False, "error": "source is empty"}

    # identity is the source text, not the title: a model that re-reads the file
    # and guesses a different title must land back on the job already in flight
    fp = _source_fp_text(text)
    for jf in ([] if force else sorted(_jobs_dir().glob("*.json"))):
        try:
            data = _job_file(jf)
        except (OSError, ValueError):
            continue  # skip corrupt job files instead of failing the whole call
        if _source_fp(data) != fp:
            continue
        if _cursor(data) is None:          # finished copy of the same source
            if force:
                continue
            return {"ok": True, "job_id": data["id"], "title": data.get("title"),
                    "resumed": True, "finished": True,
                    "chunks_total": len(data["chunks"]),
                    "done": len(_submitted(data)),
                    "note": "this source is already fully translated; call export_job, "
                            "or open_job(..., force=true) to start a fresh pass"}
        return _resume_job(data, seed or glossary,
                           note="unfinished job for this same source resumed "
                                f"(stored title: {data.get('title')!r})",
                           pause_every=pause_every)

    # A new book inherits the account-wide sheet, which by now also holds names
    # from earlier books. Terms the CALLER named are a contract and stay; the
    # ones that merely came along with the account are kept only if this source
    # can use them — a term that never appears cannot help the translator, and
    # every extra entry is one more demand QC can get wrong.
    if seed:
        seed = {k: v for k, v in seed.items() if k in asked or _mentions(text, k)}

    chunks = build_chunks(text, chunk_chars)
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    job = {
        "id": _free_job_id(title),
        "title": title,
        "source_sha": fp,
        "target_lang": target_lang,
        "style_guide": style_guide,
        "glossary": seed,
        "glossary_origin": {t: "imported" for t in imported if t in seed},
        "glossary_senses": {t: _senses(_global_senses(), t)
                            for t in seed if t in _global_senses()},
        "glossary_added": {k: now for k in seed},
        "glossary_rev": 0,
        "chunk_chars": chunk_chars,
        "context_mode": context_mode if context_mode in ("lean", "full") else "lean",
        "auto_export": bool(auto_export),
        "pause_every": max(0, int(pause_every)),
        "since_pause": 0,
        "created": now,
        "done": False,
        "chunks": [{"index": i, "source": "\n\n".join(paras),
                    "para_count": len(paras),
                    "chars": sum(len(p) for p in paras)}
                   for i, paras in enumerate(chunks)],
        "translations": {},
    }
    job["name_candidates"] = _name_candidates(job["chunks"], job["glossary"])
    _write(job)
    _set_current(job)
    return {"ok": True, "job_id": job["id"], "resumed": False,
            "chunks_total": len(chunks), "next_index": 0,
            "glossary_size": len(job["glossary"]),
            "glossary_inherited_from": inherited_from or None,
            "glossary_overridden_by_global": overridden,
            "name_candidates": job["name_candidates"],
            "note": "loop: pull_chunk -> translate -> deliver(ticket, text). "
                    "Names are read off your translations and kept by the server — "
                    "nothing to fill in by hand; just render names the same way "
                    "each time and the dictionary follows"}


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
                        + (f" (chunks {flagged} are still QC-flagged: resubmitting "
                           f"them is refused, fix a paragraph with "
                           f"patch_chunk(job_id, seq, para_index, text))"
                           if flagged else "")}
    chunk = job["chunks"][idx]
    rec = job["translations"].get(str(idx)) or {}
    prev_tail = prev_translation_tail = ""
    prev_status = None
    if idx > 0:
        prev_tail = _tail(job["chunks"][idx - 1]["source"])
        prev_rec = job["translations"].get(str(idx - 1)) or {}
        prev_translation_tail = _tail(prev_rec.get("text", ""))
        prev_status = prev_rec.get("status")
    out = {"ok": True, "job_id": job_id, "index": idx,
           "chunks_total": len(job["chunks"]),
           "source": _tidy_source(chunk["source"]),
           "para_count": chunk["para_count"],
           "chars": chunk["chars"], "target_lang": job["target_lang"],
           "frame": _frame(job, idx),
           "chunk_sha": _sha(chunk["source"]),
           "source_head": chunk["source"][:80],
           "glossary": job["glossary"],
           "ambiguous": _ambiguous(job),
           "summary": _rolling_summary(job, idx),
           "style_guide": job["style_guide"],
           "deferred": _deferred(job),
           "prev_tail": prev_tail,
           "prev_translation_tail": prev_translation_tail,
           "prev_status": prev_status,
           "open_findings": (rec.get("findings")
                             or ((job.get("rejects") or {}).get(str(idx)) or [{}])[-1]
                             .get("findings", []))}
    return _seal(out, job)


@mcp.tool()
@_serialized("job_id")
def submit_translation(job_id: str, chunk_index: int = -1, text: str = "",
                       chunk_sha: str = "", frame: dict | None = None,
                       notes: list | None = None) -> dict:
    """Submit one translation frame. `chunk_index=-1` means "the pending chunk".
    Prefer passing the whole `frame` from next_chunk: job_id, seq, source_sha and
    prev_source_sha are validated before anything is written, so a translation
    cannot land in the wrong slot (wrong_slot / broken_chain / wrong_job).
    Server runs deterministic QC: paragraph alignment, untranslated residue,
    glossary misses, length ratio. Error-level findings keep the chunk at the
    head of the queue. The stored payload is checksummed (text_sha)."""
    job, err = _job(job_id)
    if err:
        return err
    total = len(job["chunks"])
    if frame:
        seq, ferr = _check_frame(job, frame)
        if ferr:
            return ferr
        if chunk_index not in (-1, seq):
            return {"ok": False, "error": "frame_index_mismatch",
                    "detail": f"frame.seq={seq} but chunk_index={chunk_index}",
                    "hint": "omit chunk_index when passing a frame"}
        chunk_index = seq
        chunk_sha = chunk_sha or str(frame.get("source_sha") or "")
    if chunk_index == -1:
        pending = _cursor(job)
        if pending is None:
            return {"ok": False, "error": "no pending chunk", "finished": True,
                    "hint": "every chunk is submitted; call job_status or export_job"}
        chunk_index = pending
    if not isinstance(chunk_index, int) or isinstance(chunk_index, bool) \
            or chunk_index < 0 or chunk_index >= total:
        return {"ok": False, "error": f"chunk_index must be 0..{total - 1}, got {chunk_index}",
                "chunks_total": total}
    if not text or not text.strip():
        return {"ok": False, "error": "text is empty",
                "hint": "submit the translation of the requested chunk, not an empty string"}

    expected_sha = _sha(job["chunks"][chunk_index]["source"])
    if chunk_sha and chunk_sha.strip() != expected_sha:
        return {"ok": False, "error": "wrong_chunk",
                "detail": f"chunk_sha {chunk_sha} does not belong to chunk {chunk_index}",
                "expected_chunk_sha": expected_sha,
                "expected_source_head": job["chunks"][chunk_index]["source"][:80],
                "hint": "this text was translated from another chunk; call next_chunk "
                        "again and translate the chunk it returns"}

    prev = job["translations"].get(str(chunk_index)) or {}
    if prev.get("status") in ("ok", "warn") or prev.get("accepted"):
        # checked before QC on purpose: repairing an accepted slot's text could
        # record aliases on behalf of a delivery that will not be stored anyway
        nxt = _cursor(job)
        return {"ok": True, "ack": True, "accepted": False, "already_accepted": True,
                "status": prev.get("status"), "chunk_index": chunk_index,
                "next_index": nxt, "finished": nxt is None,
                "hint": "this chunk is already accepted; patch_chunk replaces one "
                        "paragraph — submit_translation never overwrites a slot"}
    paras_src = _paragraphs(job["chunks"][chunk_index]["source"])
    res = _ingest(job, chunk_index, text, frame=frame, notes=notes,
                  verified=bool(chunk_sha.strip()))
    if res.get("already_accepted"):
        nxt = _cursor(job)
        return {"ok": True, "ack": True, "accepted": False, "already_accepted": True,
                "status": res.get("status"), "chunk_index": chunk_index,
                "next_index": nxt, "finished": nxt is None}
    if res.get("ok") is False:
        return {"ok": False, "error": res.get("error"), "hint": res.get("hint")}
    _write(job)
    nxt = _cursor(job)
    if not res["accepted"]:
        out = {"ok": True, "ack": False, "status": res["status"],
               "findings": res["findings"],
               "fix": _fix_hint(res["findings"], len(paras_src), paras_src),
               "attempts": res["attempts"], "verified": bool(chunk_sha.strip()),
               "chunk_index": chunk_index, "chunk_sha": expected_sha,
               "next_index": nxt, "finished": nxt is None,
               "note": "refused text was not stored; the slot is still empty, so send "
                       "the whole chunk again on the same frame (patch_chunk has "
                       "nothing to patch)"}
        if res.get("deferred"):
            out["deferred"] = True
            out["note"] = (f"chunk {chunk_index} deferred after {res['attempts']} tries; "
                           f"the queue moved on and the slot stays empty")
        out.update(_pending_payload(job, nxt))
        return out
    out = {"ok": True, "ack": True, "status": res["status"],
           "findings": res["findings"], "attempts": res["attempts"],
           "verified": bool(chunk_sha.strip()),
           "chunk_index": chunk_index, "chunk_sha": expected_sha,
           "next_index": nxt, "finished": nxt is None}
    if res.get("forced"):
        out["forced"] = True
        out["message"] = res.get("message", "")
    if res.get("filed"):
        out["declared"] = res["filed"]
    if res.get("repaired"):
        out["repaired"] = res["repaired"]
    if res.get("learned") or res.get("confirmed"):
        out["glossary_learned"] = res["learned"]
        if res.get("confirmed"):
            out["glossary_confirmed"] = res["confirmed"]
    out.update(_pending_payload(job, nxt))
    return out


@mcp.tool()
@_serialized("job_id")
def submit_frames(job_id: str, frames: list) -> dict:
    """Submit several translation frames in one call; out-of-order is fine.
    Each frame is {seq, text, source_sha, prev_source_sha} (the `frame` object
    from next_chunk plus the text). Every frame gets its own ACK/NACK, so one bad
    frame never blocks the good ones — good ones are written, bad ones report why."""
    job, err = _job(job_id)
    if err:
        return err
    if not isinstance(frames, list) or not frames:
        return {"ok": False, "error": "frames must be a non-empty list"}
    accepted: list[dict] = []
    rejected: list[dict] = []
    for item in frames:
        if not isinstance(item, dict):
            rejected.append({"seq": None, "error": "frame must be an object"})
            continue
        header = item.get("frame") if isinstance(item.get("frame"), dict) else item
        seq, ferr = _check_frame(job, header)
        if ferr:
            rejected.append({"seq": header.get("seq"), "error": ferr.get("error"),
                             "detail": ferr.get("detail")})
            continue
        text = item.get("text", "")
        if not text or not str(text).strip():
            rejected.append({"seq": seq, "error": "text is empty"})
            continue
        res = _ingest(job, seq, str(text), frame=header)
        if res.get("already_accepted"):
            rejected.append({"seq": seq, "error": "already_accepted",
                             "status": res.get("status")})
            continue
        if res.get("ok") is False:
            rejected.append({"seq": seq, "error": res.get("error")})
            continue
        if not res["accepted"]:
            rejected.append({"seq": seq, "error": "qc", "status": res["status"],
                             "kinds": [f.get("kind") for f in res["findings"]
                                       if f.get("level") in ("error", "warn")],
                             **({"deferred": True} if res.get("deferred") else {})})
            continue
        accepted.append({"seq": seq, "status": res["status"],
                         **({"forced": True} if res.get("forced") else {}),
                         **({"repaired": res["repaired"]} if res.get("repaired") else {})})
    if accepted or rejected:
        _write(job)
    cursor = _cursor(job)
    out = {"ok": True, "accepted": accepted, "rejected": rejected,
           "done": len(_submitted(job)), "total": len(job["chunks"]),
           "next_index": cursor, "finished": cursor is None}
    out.update(_pending_payload(job, cursor))
    return out


@mcp.tool()
def next_chunks(job_id: str, count: int = 3) -> dict:
    """Fetch up to `count` (1-5) pending chunks in one call, each with its own
    frame. Translate them in one reply and hand them back with submit_frames:
    that is the pipelined loop, three chunks per round trip."""
    job, err = _job(job_id)
    if err:
        return err
    total = len(job["chunks"])
    try:
        count = max(1, min(int(count), 5))
    except (TypeError, ValueError):
        return {"ok": False, "error": f"count must be 1..5, got {count!r}"}
    idxs: list[int] = []
    for i in range(total):
        if str(i) in job["translations"]:
            continue
        if _tries(job, i) >= MAX_ATTEMPTS:
            continue
        idxs.append(i)
        if len(idxs) >= count:
            break
    if not idxs:
        return {"ok": True, "finished": True, "frames": [],
                "note": "no chunk left; call export_job"}
    frames = []
    for i in idxs:
        last = ((job.get("rejects") or {}).get(str(i)) or [{}])[-1]
        frames.append(_seal({"frame": _frame(job, i),
                             "source": job["chunks"][i]["source"],
                             "para_count": job["chunks"][i]["para_count"],
                             "chars": job["chunks"][i]["chars"],
                             "prev_tail": _tail(job["chunks"][i - 1]["source"]) if i else "",
                             "glossary": job["glossary"],
                             "open_findings": last.get("findings", [])}, job))
    return {"ok": True, "finished": False, "count": len(frames), "frames": frames,
            "done": len(_submitted(job)), "total": total,
            "note": "translate every frame, then submit_frames(job_id, "
                    "[{frame, text}, ...]) in one call"}


@mcp.tool()
@_serialized("job_id")
def patch_chunk(job_id: str, seq: int, para_index: int, text: str) -> dict:
    """Replace one paragraph of an already submitted chunk (e.g. a leftover
    English word) instead of regenerating the whole chunk. Paragraph count stays
    aligned by construction; QC and text_sha are recomputed."""
    job, err = _job(job_id)
    if err:
        return err
    total = len(job["chunks"])
    if not isinstance(seq, int) or isinstance(seq, bool) or not 0 <= seq < total:
        return {"ok": False, "error": f"seq must be 0..{total - 1}, got {seq!r}"}
    rec = job["translations"].get(str(seq))
    if not rec:
        return {"ok": False, "error": f"chunk {seq} has no translation yet",
                "hint": "translate and submit it first, then patch a paragraph"}
    if not text or not str(text).strip():
        return {"ok": False, "error": "text is empty"}
    paras = _paragraphs(rec["text"])
    if not isinstance(para_index, int) or isinstance(para_index, bool) \
            or not 0 <= para_index < len(paras):
        return {"ok": False, "error": f"para_index must be 0..{len(paras) - 1}, got {para_index!r}",
                "paragraphs": len(paras)}
    paras[para_index] = str(text).strip()
    new_text = "\n\n".join(paras)
    src_paras = _paragraphs(job["chunks"][seq]["source"])
    soft = _soft_terms(job)
    new_text, findings, repaired = _qc_with_repair(job, seq, src_paras, new_text, soft)
    level = "error" if any(f["level"] == "error" for f in findings) else (
        "warn" if findings else "ok")
    if level == "error":
        # A patch that fails QC would put error-level text back into a slot that
        # currently holds accepted text — exactly the state the slot rules forbid.
        # The exception is a chunk that is already flagged: residue often sits in
        # two paragraphs, and the hint tells the model to patch them one at a
        # time, so a patch that strictly reduces the errors has to be allowed or
        # the advice is unusable on the very chunks that need it.
        before = _qc(src_paras, rec["text"], job.get("glossary") or {},
                     job["target_lang"], soft, _permitted(job))
        was_flagged = rec.get("status") != "ok" or \
            any(f["level"] == "error" for f in (rec.get("findings") or []))
        errors_before = sum(1 for f in before if f["level"] == "error")
        errors_after = sum(1 for f in findings if f["level"] == "error")
        if not was_flagged or errors_after > errors_before:
            return {"ok": False, "error": "patch_rejected", "seq": seq,
                    "para_index": para_index, "status": level, "findings": findings,
                    "hint": "this edit fails QC (paragraph count, residue or glossary); "
                            "the accepted text was left as it was — try different wording"}
    rec.update({"text": new_text, "status": level, "findings": findings,
                "accepted": True,   # a patched slot is accepted text too, or a
                                    # job written before this marker existed would
                                    # lose the patch to _migrate on the next read
                "text_sha": _sha(new_text), "patched": True,
                "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                **({"repaired": repaired} if repaired else {})})
    if not repaired:
        rec.pop("repaired", None)
    if level == "ok":
        rec.pop("forced", None)   # the residue the force was recorded for is gone
    _write(job)
    out = {"ok": True, "ack": True, "seq": seq, "para_index": para_index,
           "status": level, "findings": findings,
           "paragraphs": len(paras), "text_sha": rec["text_sha"]}
    out.update(_next_prompt(job))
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
    cons = _consistency(job)
    integ = _integrity(job)
    unverified = [i for i in submitted if job["translations"][str(i)].get("verified") is False]
    missing = [i for i in range(total) if str(i) not in job["translations"]]
    retried = [{"chunk": i, "attempts": _tries(job, i),
                "kinds": sorted({k for a in _trail_read(job, i)
                                 for k in a.get("kinds") or []})}
               for i in range(total) if _tries(job, i) > 1]
    secs = [a["secs"] for i in range(total)
            for a in _trail_read(job, i)
            if isinstance(a.get("secs"), (int, float))]
    secs.sort()
    return {"ok": True, "title": job["title"], "done": len(submitted), "total": total,
            "missing": missing,
            "holes": _compact(sorted(set(missing) | set(_deferred(job)))),
            "forced": _compact([i for i in submitted
                                if job["translations"][str(i)].get("forced")]),
            "declared": [{"term": d.get("term"), "as": d.get("as"), "chunk": d.get("chunk"),
                          **({"why": d["why"]} if d.get("why") else {})}
                         for d in job.get("glossary_declared") or []],
            "qc_flagged": flagged, "deferred": _deferred(job),
            "unverified_chunks": unverified,
            "retried_chunks": retried,
            "timing": {"measured": len(secs),
                       "median_seconds": secs[len(secs) // 2] if secs else None,
                       "max_seconds": secs[-1] if secs else None,
                       "total_seconds": round(sum(secs), 1)},
            "integrity": integ,
            "glossary_audited": job.get("glossary_audited") or None,
            "glossary_planned": len([t for t, o in
                                     (job.get("glossary_origin") or {}).items()
                                     if o == "planned"]),
            "next_index": cursor, "finished": cursor is None,
            "clean": cursor is None and not missing and not flagged and integ["ok"],
            "consistency": {"clean": cons["clean"], "drift_terms": cons["drift_terms"],
                            "drift_soft_terms": cons.get("drift_soft_terms", 0),
                            "drift_chunks": cons["drift_chunks"],
                            "swapped_chunks": cons["swapped_chunks"],
                            "pending_chunks": cons["pending_chunks"]}}


@mcp.tool()
def list_jobs() -> dict:
    """List known jobs (id, title, progress) so a new session can resume
    without remembering job ids."""
    jobs = []
    for jf in sorted(_jobs_dir().glob("*.json")):
        try:
            data = _job_file(jf)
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
def check_consistency(job_id: str) -> dict:
    """Cross-chunk glossary audit. For every glossary term, report the chunks
    whose source contains it but whose submitted translation uses a different
    rendering, plus chunks where the term still awaits translation. Use it
    after add_glossary, and before export_job on a long job."""
    job, err = _job(job_id)
    if err:
        return err
    cons = _consistency(job)
    out = {"ok": True, "job_id": job_id, "title": job["title"],
           "terms_checked": cons["terms_checked"], "drift": cons["drift"],
           "drift_chunks": cons["drift_chunks"],
           "drift_soft": cons.get("drift_soft") or [],
           "drift_soft_terms": cons.get("drift_soft_terms") or 0,
           "swapped": cons["swapped"], "swapped_chunks": cons["swapped_chunks"],
           "declared": cons["declared"],
           "weak_coverage": cons["weak_coverage"],
           "weak_chunks": cons["weak_chunks"],
           "stray_latin": cons["stray_latin"],
           "stray_chunks": cons["stray_chunks"],
           "pending_chunks": cons["pending_chunks"], "clean": cons["clean"]}
    if not cons["clean"]:
        out["hint"] = ("resubmit the drifting chunks with the agreed rendering; "
                       "check_consistency is read-only and never rewrites text")
    if cons["weak_coverage"]:
        out["weak_hint"] = ("these chunks mention the term often but render it "
                            "rarely — read them before trusting the export")
    if cons["swapped"]:
        out["swapped_hint"] = ("the agreed rendering never appears on its own in "
                               "these chunks; the text uses a longer name instead — "
                               "read it, and add that name as its own term if the "
                               "book really means to rename the character")
    return out


def _compact(nums: list[int], limit: int = 4) -> str:
    """[7,8,9,20,21,30] -> '7-9, 20-21, 30' (head) or a count when long."""
    if not nums:
        return ""
    runs: list[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        runs.append(f"{start}-{prev}" if prev > start else str(start))
        start = prev = n
    runs.append(f"{start}-{prev}" if prev > start else str(start))
    if len(runs) > limit:
        return f"{len(nums)} chunks ({runs[0]} … {runs[-1]})"
    return ", ".join(runs)


def _para_leads(job: dict, limit: int = 200) -> list[dict]:
    """Paragraphs that carry a dictionary term in the source and none of its
    agreed renderings in the translation.

    Advisory only — it is never a verdict, for two measured reasons: a model that
    re-flows paragraph boundaries (routine when the source came out of a PDF)
    shifts every index after the split, and Chinese drops a name for 他 where
    English repeats it. On a 12-block replay the index rule alone produced 19
    re-flow artifacts and 44 pronoun paragraphs, so the deliver loop must not
    gate on it. What it is good at is *finding the line*: source snippet plus the
    opening of the translated paragraph is enough for a reader to look."""
    out: list[dict] = []
    glossary = job.get("glossary") or {}
    if not glossary:
        return out
    renderings = {str(v) for v in glossary.values()}
    aliases = _permitted(job)
    senses_map = job.get("glossary_senses") or {}
    for term, tgt in glossary.items():
        cand = [str(tgt)] + list(aliases.get(term) or [])
        cand += [str(s.get("rendering") or "") for s in _senses(senses_map, term) or []]
        cand = [c for c in cand if c]
        if not cand:
            continue
        for seq in _submitted(job):
            rec = job["translations"][str(seq)]
            src_paras = _paragraphs(job["chunks"][seq]["source"])
            if not any(_mentions(p, term) for p in src_paras):
                continue
            if _nested_only("\n".join(src_paras), term, glossary):
                continue
            tr_paras = _paragraphs(rec.get("text") or "")
            if len(tr_paras) != len(src_paras):
                continue          # indices carry no meaning once the flow shifted
            for i, sp in enumerate(src_paras):
                if not _mentions(sp, term) or i >= len(tr_paras):
                    continue
                tp = tr_paras[i]
                if any(_term_rendered(tp, term, c, renderings) for c in cand):
                    continue
                m = re.search(r".{0,24}" + re.escape(term) + r".{0,24}", sp)
                out.append({
                    "chunk": seq, "para": i, "term": term,
                    "expected": str(tgt),
                    "source": (m.group(0) if m else sp[:50]).replace("\n", " ").strip(),
                    "actual": tp[:60].replace("\n", " ").strip(),
                })
                if len(out) >= limit:
                    return out
    return out


def _errata(job: dict) -> dict:
    """Machine verdict for the finished sheet, plus the leads a reader needs.

    Thresholds are the values actually used, not defaults: two runs of the same
    book with different strictness must stay comparable on paper."""
    total = len(job["chunks"])
    missing = [i for i in range(total) if str(i) not in job["translations"]]
    holes = _compact(sorted(set(missing) | set(_deferred(job))))
    forced = [i for i in _submitted(job) if job["translations"][str(i)].get("forced")]
    cons = _consistency(job)
    leads = _para_leads(job)
    stray = cons.get("stray_chunks") or []
    swapped = cons.get("swapped") or []
    drift_terms = cons.get("drift_terms") or 0
    drift_chunks = cons.get("drift_chunks") or []
    forced_cap = max(1, int(total * 0.05))
    checks = [
        {"item": "空洞（无译文的块）", "measured": holes or "0",
         "threshold": "= 0", "ok": not holes},
        {"item": "强制收录的块", "measured": _compact(forced) or "0",
         "threshold": f"≤ 5%（{forced_cap} 块）", "ok": len(forced) <= forced_cap},
        {"item": "同人异名（术语漂移）",
         "measured": f"{drift_terms} 词 / {len(drift_chunks)} 块" if drift_terms else "0",
         "threshold": "≤ 3 词", "ok": drift_terms <= 3},
        {"item": "未单独出现的译名",
         "measured": f"{len(swapped)} 词" if swapped else "0",
         "threshold": "= 0", "ok": not swapped},
        {"item": "字典审查",
         "measured": (f"{(job.get('glossary_audited') or {}).get('rounds', 0)} 轮"
                      if job.get("glossary_audited") else "未完成"),
         "threshold": "必须完成",
         "ok": bool(job.get("glossary_audited"))},
        {"item": "中文段落内的真英文",
         "measured": f"{len(stray)} 块" if stray else "0",
         "threshold": "= 0", "ok": not stray},
        {"item": "段落级线索（只提示，不判定）",
         "measured": f"{len(leads)} 处", "threshold": "—", "ok": True},
    ]
    if holes:
        verdict, word = "reject", "不可交付"
    elif any(not c["ok"] for c in checks):
        verdict, word = "review", "需复核"
    else:
        verdict, word = "deliver", "可交付"
    return {"verdict": verdict, "word": word, "checks": checks, "leads": leads,
            "cons": cons, "holes": holes, "forced": forced,
            "exported": len(_submitted(job)), "total": total}


def _errata_md(job: dict, e: dict | None = None) -> str:
    """The appendix that closes the sheet: verdict, then leads, then a JSON block
    for cross-book statistics. It lives at the end on purpose — opening a book
    should show a book, not a health report."""
    e = e or _errata(job)
    rows = ["| 检查项 | 实测 | 阈值 | 判定 |", "|---|---|---|---|"]
    for c in e["checks"]:
        rows.append(f"| {c['item']} | {c['measured']} | {c['threshold']} | "
                    f"{'通过' if c['ok'] else '**未通过**'} |")
    lines = ["", "---", "", "## 校验附录", "",
             f"**判定：{e['word']}** — {e['exported']}/{e['total']} 块；"
             f"{len(e['leads'])} 处段落级线索。", "", *rows, ""]
    if e["leads"]:
        # Two per term, not twenty of the worst: one bad dictionary entry (a term
        # stored with its given name) would otherwise bury every other lead, and
        # a reader needs the *shape* of the problem more than 27 identical rows.
        by_term: dict[str, list[dict]] = {}
        for lead in e["leads"]:
            by_term.setdefault(lead["term"], []).append(lead)
        lines += ["**勘误线索**", ""]
        shown = 0
        for term, items in by_term.items():
            for lead in items[:2]:
                if shown >= 20:
                    break
                shown += 1
                lines.append(
                    f"{shown}. 第 {lead['chunk']} 块第 {lead['para']} 段："
                    f"原文含 `{lead['term']}`，该段未见定稿译法「{lead['expected']}」。"
                    f"原文「…{lead['source']}…」／译文开头「{lead['actual']}」")
            if len(items) > 2:
                lines.append(f"   （`{term}` 另有 {len(items) - 2} 处同类线索，未逐条列出）")
            if shown >= 20:
                break
        lines.append("")
    drift = e["cons"].get("drift") or []
    if drift:
        lines += ["**术语漂移**", ""]
        for d in drift:
            lines.append(f"- `{d['term']}` 应为「{d['expected']}」，"
                         f"第 {_compact(d['chunks'])} 块未使用"
                         + (f"（该词在 {d['added_at']} 之后才入库）"
                            if d.get("submitted_before_term_existed") else ""))
        lines.append("")
    swapped = e["cons"].get("swapped") or []
    if swapped:
        lines += ["**未单独出现的译名**", ""]
        for s in swapped:
            lines.append(f"- 「{s['expected']}」在全书未单独出现，都写成「{s['found']}」"
                         f"（{s['mentions']} 处，第 {_compact(s['chunks'])} 块）")
        lines.append("")
    stray = e["cons"].get("stray_latin") or []
    if stray:
        lines += ["**中文段落内的英文**", ""]
        for s in stray:
            paras = _compact(list(s.get("paras") or []))
            lines.append(f"- 第 {s['chunk']} 块"
                         + (f"（第 {paras} 段）" if paras else "")
                         + f"：{'、'.join(s.get('words') or [])}")
        lines.append("")
    declared = e["cons"].get("declared") or []
    if declared:
        lines += ["**声明异名**", ""]
        for d in declared:
            lines.append(f"- `{d['term']}` → 「{d['as']}」"
                         + (f"（{d['why']}）" if d.get("why") else ""))
        lines.append("")
    audited = job.get("glossary_audited") or {}
    if g_ := (job.get("glossary") or {}):
        if audited:
            # The sheet is the book's naming contract; a reader checking "why is
            # Benz 本茨 here and 奔驰 there" needs the note that decided it.
            notes = job.get("glossary_notes") or {}
            senses = job.get("glossary_senses") or {}
            bits = []
            for term, tgt in list(g_.items())[:60]:
                alts = _senses(senses, term)
                if alts:
                    bits.append(f"`{term}`→" + "／".join(
                        s["rendering"] + (f"（{s['note']}）" if s.get("note") else "")
                        for s in alts))
                elif notes.get(term):
                    bits.append(f"`{term}`→{tgt}（{notes[term]}）")
                else:
                    bits.append(f"`{term}`→{tgt}")
            lines += [f"**定稿术语**（{len(g_)} 条，审查 {audited.get('rounds', 0)} 轮）",
                      "", "、".join(bits)
                      + (f"　等 {len(g_)} 条" if len(g_) > 60 else ""), ""]
            skipped = job.get("glossary_skipped") or {}
            if skipped:
                lines += ["**审查时跳过**", "",
                          "、".join(f"`{t}`（{w}）" if w else f"`{t}`"
                                   for t, w in list(skipped.items())[:40]), ""]
    meta = {"job": job["id"], "title": job.get("title", ""), "chunks": e["total"],
            "exported": e["exported"], "glossary_rev": job.get("glossary_rev", 0),
            "verdict": e["verdict"], "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    lines += ["```json", json.dumps(meta, ensure_ascii=False), "```", ""]
    return "\n".join(lines)


# Three stages write a book out, and the name says which one it is, because the
# same file name for all three lets stage C overwrite the proof that stage A was
# agreed to. A is the coarse pass, B is after the piecewise correction (still cut
# into chunks, so its position markers stay), C is the merged and seam-checked
# book that goes to the reader.
_STAGE_NAME = {"A": "draft", "B": "revis", "C": "final"}


@mcp.tool()
@_serialized("job_id")
def export_job(job_id: str, out_path: str = "", fmt: str = "md",
               stage: str = "A") -> dict:
    """Concatenate submitted translations in chunk order and write to disk.
    Chunks still at error level are exported too but reported in `flagged`.
    stage: A draft (default), B revis (after the piecewise correction), C final
    (merged, seam-checked) — it names the file, nothing else."""
    job, err = _job(job_id)
    if err:
        return err
    return _export(job, out_path=out_path, fmt=fmt, stage=stage)


def _export(job: dict, out_path: str = "", fmt: str = "md",
            stage: str = "A") -> dict:
    if fmt not in ("md", "txt"):
        return {"ok": False, "error": f"fmt must be 'md' or 'txt', got {fmt!r}"}
    stage = str(stage or "A").upper()
    if stage not in _STAGE_NAME:
        return {"ok": False,
                "error": f"stage must be A, B or C, got {stage!r}"}
    total = len(job["chunks"])
    missing = [i for i in range(total) if str(i) not in job["translations"]]
    flagged = [i for i in _submitted(job)
               if job["translations"][str(i)].get("status") != "ok"]
    parts, blocked = [], []
    for i in range(total):
        rec = job["translations"].get(str(i))
        if not rec:
            continue
        if rec.get("status") == "error" and not rec.get("accepted"):
            # Legacy debris only. An accepted block can sit at error level on
            # purpose (a patch fixed one of two dirty paragraphs); dropping it
            # here would delete a whole span from the finished book, so it is
            # exported and reported in `flagged` instead.
            blocked.append(i)
            continue
        parts.append(rec["text"].strip())
    body = "\n\n".join(parts)
    cons = _consistency(job)
    integ = _integrity(job)
    unverified = [i for i in _submitted(job)
                  if job["translations"][str(i)].get("verified") is False]
    holes = _compact(sorted(set(missing) | set(_deferred(job)) | set(blocked)))
    forced = [i for i in _submitted(job)
              if job["translations"][str(i)].get("forced")]
    errata = _errata(job) if fmt == "md" else None
    if fmt == "md":
        # The sheet opens as a book and closes with its own audit: everything a
        # reader needs is either in the text or after it, never in front of it.
        body = f"# {job['title']}\n\n" + body + _errata_md(job, errata)
    out = (Path(out_path) if out_path
           else EXPORTS_DIR / f"{job['id']}_{stage}-{_STAGE_NAME[stage]}.{fmt}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(body, encoding="utf-8")
    message = f"成品已导出（{fmt}，{len(parts)}/{total} 块）：\n{out}"
    if errata:
        message += (f"\n判定：{errata['word']} · "
                    f"{len(errata['leads'])} 处勘误线索 · 详见文末「校验附录」")
    receipt = {"ok": True, "path": str(out), "exported": len(parts),
               "message": message,
               "missing": missing, "flagged": flagged, "unverified": unverified,
               "blocked": blocked, "holes": holes, "forced": forced,
               "integrity": integ, "consistency": cons,
               **({"errata": {"verdict": errata["verdict"],
                              "checks": errata["checks"],
                              "leads": len(errata["leads"])}} if errata else {})}
    if fmt == "md":                      # teach the series once, not twice
        promo = _promote_learned(job)
        if promo["promoted"]:
            receipt["glossary_promoted"] = promo["promoted"]
            receipt["message"] += f"\n{len(promo['promoted'])} 个人名已写入系列字典"
        if promo["skipped"]:
            receipt["glossary_skipped"] = promo["skipped"]
    return receipt


def _discard_dir() -> Path:
    d = _jobs_dir() / "_discarded"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _prune_superseded(job: dict) -> list[str]:
    """Once this source is fully translated, the parked replicas of the same
    source (mis-titled duplicates, pre-rechunk backups) have no future use.
    Replicas are recognised by source fingerprint, never by file name, so a
    discarded job belonging to another book is left alone."""
    fp = _source_fp(job)
    removed: list[str] = []
    candidates = list(_discard_dir().glob("*.json")) + list(_jobs_dir().glob("*.bak-*"))
    for p in candidates:
        try:
            data = _job_file(p)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data.get("chunks"):
            continue
        try:
            same = _source_fp(data) == fp
        except (KeyError, TypeError, AttributeError):
            same = False
        if not same:
            continue
        try:
            p.unlink()
            removed.append(p.name)
        except OSError:
            pass
    return removed


def _export_both(job: dict, stage: str = "A") -> dict:
    """A finished book is written twice: markdown with a QC header for review,
    plain text with nothing but the translation for reading or further editing."""
    md = _export(job, fmt="md", stage=stage)
    if not md.get("ok"):
        return md
    txt = _export(job, fmt="txt", stage=stage)
    if txt.get("ok"):
        md["txt_path"] = txt["path"]
        md["paths"] = [md["path"], txt["path"]]
        # Two complete absolute paths, one per line. Writing the directory once
        # and then two bare file names is what produced a quote with one linkable
        # path and one dead one: a client can only linkify what it can see whole.
        md["message"] = (f"成品已导出（{len(_submitted(job))}/{len(job['chunks'])} 块）：\n"
                         f"带 QC 头：{md['path']}\n"
                         f"纯译文：{txt['path']}")
    removed = _prune_superseded(job) if _cursor(job) is None else []
    if removed:
        md["cleaned"] = removed
        md["message"] = md.get("message", "") + f"\n已清理 {len(removed)} 个同源旧副本"
    return md


def _all_jobs() -> list[dict]:
    out = []
    for jf in _jobs_dir().glob("*.json"):
        try:
            data = _job_file(jf)
            out.append((str(data.get("created", "")), jf.stat().st_mtime, data))
        except (OSError, ValueError):
            continue
    out.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [t[2] for t in out]


def _current_path() -> Path:
    return _jobs_dir().parent / "current.json"


def _set_current(job: dict) -> None:
    """Pin the job a conversation is working on. Lives on disk, not in a prompt,
    so the prompt can stay generic across every future book."""
    p = _current_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"id": job["id"], "title": job.get("title", ""),
                             "at": time.strftime("%Y-%m-%dT%H:%M:%S")},
                            ensure_ascii=False), encoding="utf-8")


def _current_job() -> dict | None:
    try:
        p = _current_path()
        if not p.exists():
            return None
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    job, _ = _job(str(d.get("id", "")))
    return job


def _resolve_job(key: str) -> tuple[dict | None, dict | None]:
    """Accept a job id or a job title. A title is the stable handle a prompt can
    carry: reopening the same book resumes the same job under the same title,
    while the random id changes."""
    key = str(key or "").strip()
    if not key:
        return None, {"ok": False, "error": "job_required"}
    direct, _ = _job(key)
    if direct:
        return direct, None
    hits = [j for j in _all_jobs() if str(j.get("title", "")).strip().lower() == key.lower()]
    if len(hits) == 1:
        return hits[0], None
    if len(hits) > 1:
        return None, {"ok": False, "error": "ambiguous_job",
                      "detail": f"标题 {key!r} 对应多个 job",
                      "candidates": [_job_brief(h) for h in hits]}
    known = _all_jobs()
    return None, {"ok": False, "error": "job_not_found",
                  "detail": f"没有 id 或标题为 {key!r} 的 job",
                  "known": [_job_brief(j) for j in known][:10],
                  "hint": "用 list_jobs 查看全部；pull_chunk() 不带参数可取唯一的未完成 job"}


def _unfinished_jobs() -> list[dict]:
    """All jobs that still have work, most recently touched first: the book you
    were just translating is the one a fresh session should pick up."""
    out = []
    for jf in _jobs_dir().glob("*.json"):
        try:
            data = _job_file(jf)
            mtime = jf.stat().st_mtime
        except (OSError, ValueError):
            continue
        if _cursor(data) is None:
            continue
        out.append((str(data.get("updated_at") or data.get("created", "")), mtime, data))
    out.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [t[2] for t in out]


def _job_brief(job: dict) -> dict:
    total = len(job["chunks"])
    done = len(_submitted(job))
    return {"job_id": job["id"], "title": job.get("title", ""),
            "progress": f"{done}/{total}", "done": done, "total": total,
            "updated_at": job.get("updated_at", ""), "deferred": _deferred(job)}


def _job_by_ticket(ticket: str) -> tuple[dict | None, dict | None]:
    """Resolve a job from its ticket alone: the ticket is self-authenticating."""
    raw = str(ticket or "").strip()
    if not re.fullmatch(r"[tT]?\d{1,6}\s*[.\-:]\s*[0-9a-fA-F]{4,16}", raw):
        return None, {"ok": False, "error": "bad_ticket",
                      "detail": f"cannot read ticket {ticket!r}",
                      "hint": "call pull_chunk to get one"}
    seq = int(re.match(r"[tT]?(\d+)", raw).group(1))
    sig = re.split(r"[.\-:]", raw)[-1].lower()
    for jf in sorted(_jobs_dir().glob("*.json")):
        try:
            data = _job_file(jf)
        except (OSError, ValueError):
            continue
        if not 0 <= seq < len(data.get("chunks", [])):
            continue
        if _ticket(data, seq).split(".")[1] == sig:
            return data, None
    return None, {"ok": False, "error": "unknown_ticket",
                  "detail": f"no job owns ticket {raw}",
                  "hint": "call pull_chunk to get a fresh ticket"}


def _salt(job: dict) -> str:
    """Deterministic per-job salt for tickets: survives restarts, needs no state."""
    return str(job.get("ticket_salt") or (str(job.get("id")) + str(job.get("created", ""))))


def _ticket(job: dict, seq: int) -> str:
    """Opaque claim ticket for one chunk: the chunk number plus a short checksum.
    The caller only ever copies it back, so a chat client cannot mis-type
    job/seq/sha and land text in a wrong slot."""
    src = str(job["chunks"][seq]["source"])
    sig = hashlib.sha256(
        f"{job['id']}|{seq}|{_sha(src)}|{_salt(job)}".encode()).hexdigest()[:6]
    return f"t{seq:03d}.{sig}"


def _parse_ticket(job: dict, ticket: str) -> tuple[int | None, dict | None]:
    raw = str(ticket or "").strip()
    m = re.fullmatch(r"[tT]?(\d{1,6})\s*[.\-:]\s*([0-9a-fA-F]{4,16})", raw)
    total = len(job["chunks"])
    pending = _cursor(job)
    if not m:
        return None, {"ok": False, "error": "bad_ticket",
                      "detail": f"cannot read ticket {ticket!r}",
                      "ticket": _ticket(job, pending) if pending is not None else None,
                      "hint": "copy the `ticket` field from the last pull_chunk / deliver "
                              "reply verbatim; do not edit it"}
    seq, sig = int(m.group(1)), m.group(2).lower()
    if not 0 <= seq < total:
        return None, {"ok": False, "error": "bad_ticket",
                      "detail": f"ticket seq {seq} outside 0..{total - 1}"}
    expect = _ticket(job, seq)
    if sig != expect.split(".")[1]:
        return None, {"ok": False, "error": "stale_ticket",
                      "detail": f"ticket {raw} does not match chunk {seq}",
                      "ticket": _ticket(job, pending) if pending is not None else None,
                      "expected_ticket": expect,
                      "hint": "use the ticket from the reply you are answering"}
    return seq, None


def _normalize_translation(text: str, para_count: int) -> str:
    """Mechanical cleanup the model should not have to think about."""
    t = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    t = re.sub(r"^[\[（(]?\s*(译文|翻译|中文|translation)\s*[\]）)]?\s*[:：]\s*",
               "", t, flags=re.I)
    t, _ = _strip_protocol(t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    if "\n\n" not in t and "\n" in t:
        alts = [p.strip() for p in t.split("\n") if p.strip()]
        if len(alts) == para_count:      # a single newline between paragraphs
            t = "\n\n".join(alts)
    return t.strip()


def _shingles(text: str, n: int = 6) -> set[str]:
    """Character n-grams of the text with whitespace removed."""
    t = re.sub(r"\s+", "", str(text or ""))
    return {t[i:i + n] for i in range(len(t) - n + 1)}


def _wrong_span(job: dict, seq, text: str, floor: int = 150,
                ratio: float = 0.5) -> dict | None:
    """Catch a delivery whose text belongs to another chunk.

    `deliver` validates the ticket, not the meaning of the text, so a model that
    translated the wrong stretch of the book still gets a well-formed slot — that
    is how a real job's chunk 3 ended up holding chunk 4's span. What the server
    can check without understanding the text: a translation of *this* chunk shares
    almost nothing verbatim with its neighbours, while a re-submitted neighbour
    shares most of it. Short chunks are exempt — below ~150 chars the ratio is
    noise, and a legitimate refrain could trip it.
    """
    mine = _shingles(text) if len(text) >= floor else set()
    if not mine:
        return None
    for other, rec in (job.get("translations") or {}).items():
        if other == str(seq):
            continue
        theirs_text = rec.get("text") or ""
        # cheap size gate first: a re-submitted neighbour is roughly this size,
        # and every chunk of another size is skipped without building n-grams
        if not 0.5 <= len(theirs_text) / max(len(text), 1) <= 2.0:
            continue
        theirs = _shingles(theirs_text)
        if len(theirs) < 50:
            continue
        shared = len(mine & theirs) / len(mine)
        if shared >= ratio:
            return {"level": "error", "kind": "wrong_span",
                    "detail": (f"{shared:.0%} 的正文与第 {other} 块重复，"
                               f"这一块大概是照着第 {other} 块原文译的"),
                    "chunk": int(other), "ratio": round(shared, 2)}
    return None


def _fix_hint(findings: list[dict], para_count: int,
              src_paras: list[str] | None = None) -> list[str]:
    """Turn QC findings into instructions, so rework is mechanical."""
    hints = []
    for f in findings:
        if f.get("level") != "error":
            continue
        kind = f.get("kind")
        if kind == "para_mismatch":
            hints.append(f["detail"] + f" —— 重交时严格 {para_count} 段，段间空一行")
        elif kind == "glossary_miss":
            where = f.get("para_index") or []
            covered = f.get("covered_by") or []
            hints.append(f'第 {where} 段里把 {f.get("term")!r} 译成 {f.get("expected")!r}，'
                         f'整块重交一次（被拒的译文没有落盘，patch 无从下手）'
                         + (f'；现在 {f.get("expected")!r} 只出现在'
                            f'{"、".join(covered)} 里，需要它单独出现一次'
                            if covered else ""))
            if src_paras and _also_a_place(src_paras, str(f.get("term") or "")):
                # the same spelling is both a name and a place here, and no
                # dictionary can say which one this paragraph means
                term_q = json.dumps(str(f.get("term") or ""), ensure_ascii=False)
                hints.append(f"{f.get('term')!r} 在本书里既是人名也是地名，"
                             f"同一拼写用同一译法就行（{f.get('expected')!r}），"
                             f"靠上下文区分，不必为地名另起一个音译；"
                             f"确实要另起，就在 deliver 里声明 "
                             f"notes=[{{\"term\": {term_q}, \"as\": \"你的译法\", "
                             f"\"why\": \"镇名\"}}]，服务端会记进导出头")
            if src_paras and _refers_to_a_household(src_paras, str(f.get("term") or "")):
                # "the two Winters girls", "the younger Winters": Chinese says
                # 温特斯家的两姐妹 and the bare surname never comes up alone
                hints.append(f"这一段是「{f.get('term')} 家」的说法（the two … girls / "
                             f"the younger … / the … clan），写成「{f.get('expected')}家的……」"
                             f"、「{f.get('expected')}家两姐妹」就算译到，"
                             f"不必让姓氏单独出现")
        elif kind == "stray_latin":
            # The usual cause is not laziness but nerves: on a passage the model
            # would rather not write, it keeps the loaded words in English and
            # writes the rest in Chinese. Point at the words and the paragraph;
            # say plainly that translating is the whole job here, whatever the
            # subject matter — that wording has to fit any book, so no genre.
            words = "、".join((f.get("words") or [])[:8])
            where = f.get("paras") or []
            hints.append(f"第 {where} 段里 {words} 还留着英文原词，"
                         f"要把它们译成中文再重交（中文句子里不留英文单词）")
            hints.append("原文的任何段落都要完整译出：不因为题材、措辞或难写就用英文原词顶替，"
                         "也不跳过、不缩写")
        elif kind == "wrong_span":
            hints.append(f.get("detail", "") + " —— 重交时请译 ticket 里这一块的 source")
        else:
            hints.append(f.get("detail") or str(kind))
    return hints


_PLACE_CUES = re.compile(r"\b(?:in|into|to|at|near|from|through|across|around|"
                         r"outside|toward|towards)\s+$", re.IGNORECASE)


def _also_a_place(src_paras: list[str], term: str) -> bool:
    """Does this book use `term` as a place as well as a person? "pressed on into
    Avery", "only when Avery dropped away behind them" — a preposition in front
    is the cheap signal, and it is enough to stop the server from demanding a
    second transliteration it can never define."""
    if not term:
        return False
    for p in src_paras:
        for m in re.finditer(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", p):
            if _PLACE_CUES.search(p[max(0, m.start() - 14):m.start()]):
                return True
    return False


_FAMILY_AFTER = re.compile(r"\s*(?:'s)?\s+(?:family|clan|household|kin)\b", re.IGNORECASE)
_FAMILY_BEFORE = re.compile(r"\b(?:the|his|her|their|both|two|three|four|younger|elder|"
                            r"older|little|older)\s+(?:\w+\s+){0,2}$", re.IGNORECASE)
_KIN_AFTER = re.compile(r"\s+(?:girls|boys|children|kids|brothers|sisters|clan|family|"
                        r"parents|folks)\b", re.IGNORECASE)


def _refers_to_a_household(src_paras: list[str], term: str) -> bool:
    """Is this a surname standing for a family rather than one person? "the two
    Winters girls", "the remainder of the Winters clan", "the younger Winters" —
    Chinese says 温特斯家的两姐妹 and never repeats the bare surname there, so a
    translation that drops the name is still talking about the same people."""
    if not term:
        return False
    for p in src_paras:
        for m in re.finditer(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", p):
            tail = p[m.end():m.end() + 16]
            head = p[max(0, m.start() - 24):m.start()]
            if _FAMILY_AFTER.match(tail) or _KIN_AFTER.match(tail):
                return True
            if _FAMILY_BEFORE.search(head):
                return True
    return False


def _next_prompt(job: dict) -> dict:
    """The next action, spelled out by the server after every accepted payload."""
    nxt = _cursor(job)
    if nxt is None:
        out = {"finished": True}
        if job.get("auto_export", True):
            out["export"] = _export_both(job)
        return out
    tk = _ticket(job, nxt)
    return {"ticket": tk, "source": job["chunks"][nxt]["source"],
            "para_count": job["chunks"][nxt]["para_count"],
            "next": f"把 source 译成 {job['target_lang']}，然后 "
                    f"deliver(ticket={tk}, text=译文)"}


@mcp.tool()
@_serialized("job_id")
def pull_chunk(job_id: str = "") -> dict:
    """Loop step 1. The server picks the chunk, you translate it.

    Returns `ticket` + `source` (+ `para_count`, `glossary`, `prev_tail`).
    `job_id` may be omitted: the newest unfinished job is used (if several are
    unfinished it refuses to guess and lists them).
    After translating, call deliver(ticket=..., text=...)."""
    resumed = False
    others = []
    if job_id.strip():
        job, err = _resolve_job(job_id)
    else:
        job = _current_job()
        if job is not None and _cursor(job) is None:
            job = None                      # pinned job is finished
        if job is None:
            cands = _unfinished_jobs()      # most recently touched wins
            job = cands[0] if cands else None
            resumed = job is not None
        if job is None:
            job, err = None, {"ok": False, "error": "no unfinished job",
                              "hint": "open_job(title, source_path=...) 建新任务，"
                                      "或 list_jobs 看已有任务"}
        else:
            others = [_job_brief(j) for j in _unfinished_jobs()
                      if j["id"] != job["id"]][:5]
            err = None
    if err:
        return err
    job_id = job["id"]
    idx = _cursor(job)
    total = len(job["chunks"])
    done = len(_submitted(job))
    if idx is None:
        flagged = [i for i in _submitted(job)
                   if job["translations"][str(i)].get("status") != "ok"]
        out = {"ok": True, "finished": True, "progress": f"{done}/{total}",
               "qc_flagged": flagged}
        if job.get("auto_export", True):
            out["export"] = _export_both(job)
        return out
    chunk = job["chunks"][idx]
    rec = job["translations"].get(str(idx)) or {}
    last_reject = ((job.get("rejects") or {}).get(str(idx)) or [{}])[-1]
    missing = [i for i in range(total) if str(i) not in job["translations"]]
    holes = _compact(sorted(set(missing) | set(_deferred(job))))
    last_at = max((r.get("at", "") for r in job["translations"].values()), default="")

    # diagnostic only: a chunk pulled twice within 10 min usually means a second
    # session is working the same job, and that costs tokens twice
    now = time.time()
    pulls = job.setdefault("pulls", {})
    prev_pull = pulls.get(str(idx)) or {}
    pulls[str(idx)] = {"n": int(prev_pull.get("n", 0)) + 1, "ts": now}
    _write(job)
    warn = ""
    if prev_pull and now - float(prev_pull.get("ts", 0)) < 600:
        warn = ("这块 %.0f 分钟前刚被拉取过，可能有另一个会话在翻同一个 job"
                % ((now - float(prev_pull["ts"])) / 60))

    out = {"ok": True, "ticket": _ticket(job, idx),
           "job_id": job["id"], "title": job.get("title", ""),
           "source": _tidy_source(chunk["source"]),
           "para_count": chunk["para_count"],
           "prev_tail": _tail(job["chunks"][idx - 1]["source"]) if idx else "",
           "ambiguous": _ambiguous(job),
           "progress": f"{done}/{total}", "done": done, "total": total,
           "holes": holes, "last_submit": last_at,
           "retry": _tries(job, idx),
           "findings": last_reject.get("kinds", []),
           **({"last_reject": {k: last_reject[k] for k in
                               ("at", "tries", "chars", "paras", "head")
                               if k in last_reject}}
              if last_reject else {}),
           "next": f"把 source 译成 {job['target_lang']}，然后 "
                   f"deliver(ticket={_ticket(job, idx)}, text=译文)"}
    out.update(_glossary_view(job, chunk["source"]))
    if not done and not job.get("glossary_audited"):
        # Said once, before the first paragraph exists: a sheet line that only
        # surfaces at export time is a report on a book that is already written.
        out["audit"] = ("字典还没审过：audit_glossary(round=1) → set_glossary → "
                        "audit_glossary(round=2) → set_glossary(round=2) 冻结后再翻")
    new_names = _new_names(job, idx)
    if new_names:
        out["new_names"] = new_names
        out["new_names_note"] = ("这些专名还没有译名，照常译即可（全书用同一个译法），"
                                 "服务端会从译文里自己记下来，不用填表")
    if others:
        out["other_jobs"] = others
        out["other_jobs_note"] = "还有别的未完成 job；要换任务用 use_job(标题或 id)"
    if resumed or done:
        out["resumed"] = True
        out["note"] = (f"《{job.get('title','')}》接着上次继续：{done} 块已落盘"
                       + (f"，缺口 {holes}" if holes else ""))
    if warn:
        out["warning"] = warn
    if _lean(job):
        for k in ("prev_tail", "note", "other_jobs",
                  "other_jobs_note", "last_submit", "holes"):
            out.pop(k, None)
    return _seal(out, job)


@mcp.tool()
@_serialized(None)
def use_job(key: str = "") -> dict:
    """Point this machine at one job (by title or id) so a later pull_chunk() with
    no arguments continues that book. With `key` empty, just report which job is
    current."""
    if not key.strip():
        cur = _current_job()
        if not cur:
            return {"ok": True, "current": None,
                    "unfinished": [_job_brief(j) for j in _unfinished_jobs()]}
        return {"ok": True, "current": _job_brief(cur)}
    job, err = _resolve_job(key)
    if err:
        return err
    _set_current(job)
    out = {"ok": True, "current": _job_brief(job)}
    out.update(_next_prompt(job))
    return out


def _ingest(job: dict, seq: int, text: str, *, frame: dict | None = None,
            notes: list | None = None, secs: float | None = None,
            verified: bool = False) -> dict:
    """The one place where a chunk becomes stored or refused.

    Every entry point — deliver, submit_translation, submit_frames — hands its
    text here, so the accept / refuse / force / defer rules exist once. Writing
    the job stays with the caller, which also owns its own reply shape."""
    chunk = job["chunks"][seq]
    prev = job["translations"].get(str(seq)) or {}
    if prev.get("status") in ("ok", "warn") or prev.get("accepted"):
        # A stored slot is final. Overwriting it is exactly how a real book's
        # chunk 3 ended up holding a translation of chunk 4.
        return {"accepted": False, "already_accepted": True, "seq": seq,
                "status": prev.get("status")}
    norm = _normalize_translation(text, chunk["para_count"])
    if not norm:
        return {"ok": False, "error": "text is empty", "seq": seq,
                "hint": "send the translation itself, not a description of it"}
    src_paras = _paragraphs(chunk["source"])
    filed, note_extra = _read_notes(job, seq, notes, norm)
    norm, findings, repaired = _qc_with_repair(job, seq, src_paras, norm,
                                               _soft_terms(job), note_extra)
    span = _wrong_span(job, seq, norm)
    if span:
        findings = list(findings) + [span]
    level = "error" if any(f["level"] == "error" for f in findings) else (
        "warn" if findings else "ok")
    forced = False
    stuck = _stuck(job, seq, norm)
    if level == "error" and not _far_too_short(chunk, norm) and (
            _spent(job, seq) or (stuck and _name_only(findings))):
        forced = True
        findings = _force(findings)
        level = "warn"
    if level == "error":
        attempts = _reject(job, seq, norm, findings, secs)
        out = {"accepted": False, "status": level, "seq": seq, "findings": findings,
               "attempts": attempts, "text": norm}
        if attempts >= MAX_ATTEMPTS:
            out["deferred"] = True
        return out
    attempts = _accept(job, seq, norm, level, findings, frame or _frame(job, seq),
                       repaired=repaired, verified=verified, secs=secs)
    if forced:
        job["translations"][str(seq)]["forced"] = True
    _file_notes(job, filed)              # the chunk landed, so the decision holds
    picked = _learn_names(job, seq, norm)
    out = {"accepted": True, "status": level, "seq": seq, "findings": findings,
           "attempts": attempts, "text": norm, "forced": forced,
           "repaired": repaired, "filed": filed, "stuck": stuck,
           "learned": picked["learned"], "confirmed": picked["confirmed"]}
    if forced:
        out["message"] = (
            ("同一份文本又交了一次，内容没变——再拒下去只会再等一轮，已按规则收下："
             if stuck else "第三次仍没过，按规则收下了：")
            + "偏差留在 findings 里，导出头会统计。只改这一段用 patch_chunk，不必整块重来。")
    return out


@mcp.tool()
@_serialized("job_id")
def deliver(job_id: str = "", ticket: str = "", text: str = "",
            notes: list | None = None) -> dict:
    """Loop step 2. Hand back the translation of the ticketed chunk.

    `job_id` may be omitted — the ticket identifies the job. The server cleans
    formatting, runs QC, then decides: accepted → the next ticket and its source
    are in the reply; refused → `fix` says what to change and the ticket stays
    valid; finished → the book is already exported.

    `notes` files a decision instead of arguing about one: when a spelling is
    both a name and a place, deliver `notes=[{"term": "Avery", "as": "艾佛里",
    "why": "镇名"}]` along with the text. That alias then counts as a rendering of
    the term for the rest of the book, and the export header lists it."""
    if job_id.strip():
        job, err = _resolve_job(job_id)
    else:
        job, err = _job_by_ticket(ticket)
    if err:
        return err
    seq, terr = _parse_ticket(job, ticket)
    if terr:
        return terr
    total = len(job["chunks"])
    chunk = job["chunks"][seq]
    prev = job["translations"].get(str(seq)) or {}
    pull = (job.get("pulls") or {}).get(str(seq)) or {}
    secs = round(time.time() - pull["ts"], 1) if pull.get("ts") else None
    job["since_pause"] = int(job.get("since_pause", 0)) + 1
    res = _ingest(job, seq, text, notes=notes, secs=secs, verified=True)

    if res.get("already_accepted"):
        out = {"ok": True, "accepted": False, "already_accepted": True,
               "status": res.get("status"), "seq": seq,
               "progress": f"{len(_submitted(job))}/{total}",
               "message": (f"chunk {seq} 已于 {prev.get('at', '')} 接收，deliver 不再改写它；"
                           "只改某一段请用 patch_chunk(job_id, seq, para_index, text)。"
                           "下面是该翻的下一块。")}
        out.update(_next_prompt(job))
        return out
    if res.get("ok") is False:
        return {"ok": False, "error": res.get("error"), "ticket": ticket,
                "hint": res.get("hint")}
    _write(job)

    if not res["accepted"]:
        src_paras = _paragraphs(chunk["source"])
        hints = _fix_hint(res["findings"], chunk["para_count"], src_paras)
        out = {"ok": True, "accepted": False, "status": res["status"],
               "findings": res["findings"], "attempts": res["attempts"],
               "ticket": ticket,
               "progress": f"{len(_submitted(job))}/{total}",
               "fix": hints,
               "note": "这段没被存下，槽位仍是空的，patch_chunk 无从下手；"
                       "按 fix 改好后用同一张票把整块再 deliver 一次",
               "next": "改完用同一张票再 deliver 同一块；已接收的块不会被这次尝试改写"}
        if res.get("deferred"):
            nxt = _cursor(job)
            out["deferred"] = True
            out["note"] = (f"chunk {seq} deferred after {res['attempts']} tries; the queue "
                           f"moved on and the slot stays empty")
            out["ticket"], out["source"], out["para_count"] = (
                (_ticket(job, nxt), job["chunks"][nxt]["source"],
                 job["chunks"][nxt]["para_count"]) if nxt is not None else (None, "", 0))
        return out

    nxt = _cursor(job)
    out = {"ok": True, "accepted": True, "status": res["status"],
           "progress": f"{len(_submitted(job))}/{total}"}
    if res.get("forced"):
        out["forced"] = True
        out["message"] = res.get("message", "")
    if res.get("findings"):
        out["findings"] = res["findings"]
    if res.get("repaired"):
        out["repaired"] = res["repaired"]      # what the server fixed instead of asking
    if res.get("filed"):
        out["declared"] = res["filed"]         # recorded, now counts as a rendering
    if res.get("learned") or res.get("confirmed"):
        out["glossary_learned"] = res["learned"]      # recorded, now enforced
        if res.get("confirmed"):
            out["glossary_confirmed"] = res["confirmed"]
    if nxt is None:
        out["finished"] = True
        if job.get("auto_export", True):
            out["export"] = _export_both(job)
        return out
    every = int(job.get("pause_every") or 0)
    if every and int(job.get("since_pause", 0)) >= every:
        # A chat turn is one assistant message holding every tool round-trip, so
        # the client cannot trim it: the only way to keep the prompt small is to
        # end the turn. The server stops the loop here and the user's next word
        # opens a fresh, empty context.
        job["since_pause"] = 0
        _write(job)
        out["paused"] = True
        out["message"] = (f"已交 {len(_submitted(job))}/{total} 块，本轮先到这里。"
                          f"请只回一句「继续」，我会接着翻下一块。")
        return out
    out.update({"ticket": _ticket(job, nxt), "source": job["chunks"][nxt]["source"],
                "para_count": job["chunks"][nxt]["para_count"],
                "prev_tail": _tail(job["chunks"][nxt - 1]["source"]) if nxt else "",
                "next": f"把 source 译成 {job['target_lang']}，然后 "
                        f"deliver(ticket={_ticket(job, nxt)}, text=译文)"})
    out.update(_glossary_view(job, job["chunks"][nxt]["source"]))
    new_names = _new_names(job, nxt)
    if new_names:
        out["new_names"] = new_names
    if _lean(job):
        out.pop("prev_tail", None)
        passed = len(_submitted(job))
        if passed and passed % 10 == 0:
            out["tip"] = (f"已交 {passed} 块；对话历史只会越长越贵，"
                          "开新会话再说一次继续即可无缝接上")
    return _seal(out, job)


@mcp.tool()
@_serialized("job_id")
def retry_deferred(job_id: str = "", seqs: list | None = None) -> dict:
    """Put deferred chunks (tries spent, queue had moved on) back in the queue —
    the repair tool after an interruption. `seqs` omitted means all. Resets the
    attempt counter and clears `pulls` bookkeeping so the chunk looks fresh."""
    if job_id.strip():
        job, err = _job(job_id)
    else:
        cands = []
        for p in _jobs_dir().glob("*.json"):
            try:
                data = _job_file(p)
            except (OSError, ValueError):
                continue
            if _deferred(data):
                cands.append((str(data.get("created", "")), p.stat().st_mtime, data))
        cands.sort(key=lambda t: (t[0], t[1]), reverse=True)
        if not cands:
            return {"ok": False, "error": "no job with deferred chunks"}
        if len(cands) > 1:
            return {"ok": False, "error": "ambiguous_job",
                    "candidates": [_job_brief(c[2]) for c in cands],
                    "hint": "用 retry_deferred(job_id=...) 指定"}
        job, err = cands[0][2], None
    if err:
        return err
    targets = [i for i in _deferred(job)
               if seqs is None or i in {int(s) for s in seqs if str(s).isdigit()}]
    for i in targets:
        job.setdefault("tries", {})[str(i)] = 0
        (job.get("pulls") or {}).pop(str(i), None)
        rec = job["translations"].get(str(i))
        if rec:                       # legacy shape, kept for older files only
            rec["attempts"] = 0
            rec["requeued"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    if targets:
        _write(job)
    out = {"ok": True, "requeued": targets,
           "progress": f"{len(_submitted(job))}/{len(job['chunks'])}",
           "holes": _compact(sorted({i for i in range(len(job["chunks"]))
                                     if str(i) not in job["translations"]}
                                    | set(_deferred(job))))}
    out.update(_next_prompt(job))
    return out


@mcp.tool()
@_serialized("job_id")
def rechunk(job_id: str, from_seq: int, chunk_chars: int = 10000) -> dict:
    """Re-cut the not-yet-translated tail of a job with a bigger (or smaller)
    chunk size, mid-flight. Everything before from_seq keeps its translation;
    everything from from_seq on is re-split and has to be translated again.
    The source text is verified byte-identical after the re-cut, so this only
    moves the split points — it never alters the book."""
    job, err = _job(job_id)
    if err:
        return err
    total = len(job["chunks"])
    if not isinstance(from_seq, int) or isinstance(from_seq, bool) \
            or not 0 <= from_seq <= total:
        return {"ok": False, "error": f"from_seq must be 0..{total}, got {from_seq!r}"}
    if chunk_chars < 100:
        return {"ok": False, "error": "chunk_chars must be >= 100"}
    if from_seq >= total:
        return {"ok": False, "error": "nothing left to re-cut (from_seq == total)"}

    before = "\n\n".join(c["source"] for c in job["chunks"])
    before_sha = hashlib.sha1(before.encode("utf-8")).hexdigest()
    tail = "\n\n".join(c["source"] for c in job["chunks"][from_seq:])
    rebuilt = job["chunks"][:from_seq] + [
        {"index": 0, "source": "\n\n".join(ps), "para_count": len(ps),
         "chars": sum(len(p) for p in ps)}
        for ps in build_chunks(tail, chunk_chars)]
    for i, c in enumerate(rebuilt):
        c["index"] = i
    after = "\n\n".join(c["source"] for c in rebuilt)
    if hashlib.sha1(after.encode("utf-8")).hexdigest() != before_sha:
        return {"ok": False, "error": "re-cut would change the source text; aborted"}

    dropped = sorted(int(k) for k in job["translations"] if int(k) >= from_seq)
    for k in [str(i) for i in dropped]:
        job["translations"].pop(k, None)
    # chunk numbering shifts with the re-cut, so any per-index bookkeeping past
    # from_seq (attempt counters, trails, refused heads) would attach itself to
    # the wrong chunk and could even defer a chunk that was never tried.
    for key in ("pulls", "tries", "trail", "rejects"):
        book = job.get(key) or {}
        for k in [k for k in book if str(k).isdigit() and int(k) >= from_seq]:
            book.pop(k, None)
    job["chunks"] = rebuilt
    job["chunk_chars"] = chunk_chars
    _write(job)
    return {"ok": True, "job_id": job["id"],
            "chunks_before": total, "chunks_after": len(rebuilt),
            "from_seq": from_seq, "chunk_chars": chunk_chars,
            "dropped_translations": dropped,
            "done": len(_submitted(job)), "total": len(rebuilt),
            "next_index": _cursor(job),
            "source_unchanged": True,
            "note": f"tail re-cut at {chunk_chars} chars/chunk; "
                    "translations before from_seq untouched"}


@mcp.tool()
def glossary_lookup(job_id: str = "", text: str = "") -> dict:
    """Consult the dictionary the server holds. Pass `text` to learn how this
    text's names must be rendered; pass nothing to dump the whole glossary
    (first 300 terms). Every chunk is served with the slice it needs, so this is
    only for the rare name that shows up outside that slice."""
    if job_id.strip():
        job, err = _resolve_job(job_id)
    else:
        job, err = _current_job(), None
        if job is None:
            cands = _unfinished_jobs()
            job = cands[0] if cands else None
            if job is None:
                return {"ok": False, "error": "no unfinished job",
                        "hint": "open_job(...) 或 use_job(...) 先选一本书"}
    if err:
        return err
    g = job.get("glossary") or {}
    origin = job.get("glossary_origin") or {}
    marks = {"learned": sorted(t for t, o in origin.items() if o == "learned"),
             "confirmed": sorted(t for t, o in origin.items() if o == "confirmed")}
    if text.strip():
        return {"ok": True, "job_id": job["id"],
                "matched": _glossary_hits(job, text), "glossary_total": len(g),
                "global_total": len(_global_glossary()), **marks}
    return {"ok": True, "job_id": job["id"], "glossary": dict(list(g.items())[:300]),
            "glossary_total": len(g), "truncated": len(g) > 300,
            "global_total": len(_global_glossary()), **marks}


# ------------------------------------------------------------- glossary audit

def _contexts(job: dict, term: str, n: int = 2, width: int = 70) -> list[str]:
    """Two places the term is really used, whitespace-folded. A rendering is
    decided from usage, not spelling: `Ford` in "Oh, Ford!" is an interjection,
    `Benz` after "Mr." is a man and after "the" is a car."""
    out: list[str] = []
    pat = re.compile(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])")
    for ch in job["chunks"]:
        src = ch["source"]
        for m in pat.finditer(src):
            s, e = max(0, m.start() - width), min(len(src), m.end() + width)
            snip = re.sub(r"\s+", " ", src[s:e]).strip()
            if snip not in out:
                out.append(snip)
            if len(out) >= n:
                return out
    return out


def _audit_flags(term: str, cand: dict, src_all: str) -> list[str]:
    """Mechanical observations about one candidate — no semantics, no verdict.
    Everything here is a reason the model should look twice, not a decision."""
    flags: list[str] = []
    if cand.get("in_glossary"):
        flags.append("已在字典里，没有异议可以跳过")
    if len(term) >= 2 and term.isupper():
        flags.append("全大写：多半是缩写或题名，通常保留原样")
    if term[:1].isupper() and re.search(
            r"(?<![A-Za-z])" + re.escape(term.lower()) + r"(?![A-Za-z])", src_all):
        flags.append("同一拼写另有小写用法：可能也是普通词")
    if cand.get("count", 0) >= 20:
        flags.append("高频：可能是头衔或普通词，而不是人名")
    return flags


def _audit_conflicts(job: dict) -> list[dict]:
    """What a machine can see in a term sheet without knowing the language: two
    words wearing one rendering, a rendering that is still latin, a planned term
    nobody ever says. Only `planned` entries are checked for the last two —
    an inherited series entry is allowed to miss this particular book."""
    g = job.get("glossary") or {}
    origin = job.get("glossary_origin") or {}
    senses = job.get("glossary_senses") or {}
    src_all = "\n".join(c["source"] for c in job["chunks"])
    cjk_target = bool(_target_scripts(job.get("target_lang") or "zh-CN"))
    out: list[dict] = []
    by_render: dict[str, list[str]] = {}
    for term, tgt in g.items():
        by_render.setdefault(str(tgt), []).append(term)
    for tgt, terms in by_render.items():
        if len(terms) > 1:
            out.append({"kind": "shared_rendering", "rendering": tgt,
                        "terms": sorted(terms),
                        "hint": "两个不同的词配了同一个译法。若确指同一人/物，"
                                "在 note 里写明并保留；否则改掉其中一个"})
    for term, tgt in g.items():
        if origin.get(term) != "planned":
            continue
        tgt = str(tgt)
        if not _mentions(src_all, term):
            out.append({"kind": "not_in_source", "term": term,
                        "hint": "原文里找不到这个词，检查拼写或大小写"})
            continue
        if _senses(senses, term) or not cjk_target:
            continue
        if re.search(r"[（(／/、]", tgt):
            out.append({"kind": "render_with_note", "term": term, "rendering": tgt,
                        "hint": "译法里带了括号或并列：正文通常只写其中最短的那个形式，"
                                "把说明和变体放 note，rendering 只留正文真正会出现的写法"})
        elif _LATIN_WORD.search(tgt) and tgt.strip() != str(term).strip():
            out.append({"kind": "latin_rendering", "term": term, "rendering": tgt,
                        "hint": "译法里还有拉丁字母；要保留原型（缩写、型号）可忽略"})
        elif tgt.strip() == str(term).strip():
            out.append({"kind": "same_as_source", "term": term,
                        "hint": "译法与原文相同，等于不译；确认是有意保留"})
    return out


@mcp.tool()
@_serialized("job_id")
def audit_glossary(job_id: str, round: int = 1, limit: int = 40,
                   offset: int = 0) -> dict:
    """Build the term sheet before the first chunk, in at most two rounds.

    Round 1 hands over the candidates mined from the source together with the
    places they are used; the model decides a rendering for each or skips it with
    a reason. Round 2 hands back the merged sheet plus every conflict a machine
    can see, and asks for corrections only. A frozen sheet is a contract: QC
    enforces it from then on, and the export appendix states whether the sheet was
    audited at all."""
    job, err = _job(job_id)
    if err:
        return err
    if round not in (1, 2):
        return {"ok": False, "error": "round must be 1 or 2"}
    if round == 2 or (job.get("glossary_audited") or {}).get("rounds"):
        return {"ok": True, "round": 2, "job_id": job["id"],
                "glossary": job.get("glossary") or {},
                "senses": job.get("glossary_senses") or {},
                "conflicts": _audit_conflicts(job),
                "howto": "只改被标出的行：set_glossary(entries=[...], round=2)。"
                         "这一轮提交即冻结字典，之后进入 pull_chunk。",
                "next": "set_glossary(round=2)"}
    # Mined fresh and deeper than `open_job`'s list on purpose: the audit wants
    # every name the book has (a Russian novel has hundreds), while promotion of a
    # finished book into the account table keeps its own, narrower rule.
    cands = _name_candidates(job["chunks"], job.get("glossary") or {}, limit=200)
    src_all = "\n".join(c["source"] for c in job["chunks"])
    rows = []
    for c in cands[max(0, offset):max(0, offset) + max(1, limit)]:
        term = c["name"]
        rows.append({"term": term, "count": c["count"],
                     "first_chunk": c["first_chunk"], "script": c["script"],
                     "existing": (job.get("glossary") or {}).get(term),
                     "flags": _audit_flags(term, c, src_all),
                     "contexts": _contexts(job, term)})
    return {"ok": True, "round": 1, "job_id": job["id"], "candidates": rows,
            "mined": len(cands),
            "more_candidates": max(0, len(cands) - max(0, offset) - len(rows)),
            "howto": "给每个候选一个译法，或明确跳过："
                     "set_glossary(entries=[{term, rendering, kind, note}], "
                     "skip=[{term, why}])。kind 决定这件事有多硬：person / place / "
                     "brand / work 是硬约束，全书都必须这么写；称谓、机构、器械这类"
                     "术语（Director、incubator、Bokanovsky's Process）写 kind='term'，"
                     "同样是硬约束——它们最容易一块一个叫法；"
                     "真正随手可选的说法（社会/社群）才写 kind='other'，只作提示。"
                     "rendering 只写正文里真正会出现的最短形式（「伽马」而不是「伽马种姓」），"
                     "不要在 rendering 里加括号或并列，说明和变体放 note。"
                     "一个词有两种指称时写 senses=[{rendering, note}]。",
            "next": "set_glossary(round=1)，然后 audit_glossary(round=2) 看冲突"}


@mcp.tool()
@_serialized("job_id")
def set_glossary(job_id: str, entries: list | None = None,
                 skip: list | None = None, round: int = 1) -> dict:
    """Write the sheet decided in the audit. Line by line: an entry the server
    cannot check is named in `rejected` while the rest land — one stray typo must
    not cost a page of good decisions. The round-2 submission freezes the sheet."""
    job, err = _job(job_id)
    if err:
        return err
    if round not in (1, 2):
        return {"ok": False, "error": "round must be 1 or 2"}
    src_all = "\n".join(c["source"] for c in job["chunks"])
    cjk_target = bool(_target_scripts(job.get("target_lang") or "zh-CN"))
    clean: dict[str, str] = {}
    senses_in: dict[str, list] = {}
    bad: list[dict] = []
    seen: set[str] = set()
    for raw in entries or []:
        if not isinstance(raw, dict):
            bad.append({"entry": raw, "why": "不是对象"})
            continue
        term = str(raw.get("term") or "").strip()
        rendering = str(raw.get("rendering") or "").strip()
        if not term:
            bad.append({"entry": raw, "why": "term 为空"})
            continue
        if term in seen:
            bad.append({"term": term, "why": "同一次提交里重复"})
            continue
        if not _mentions(src_all, term):
            bad.append({"term": term, "why": "原文里找不到这个词"})
            continue
        if not rendering:
            bad.append({"term": term, "why": "rendering 为空；不要的词放 skip"})
            continue
        if cjk_target and rendering != term and not re.search(r"[\u4e00-\u9fff]", rendering):
            bad.append({"term": term,
                        "why": "目标语是中文，译法里没有汉字；要保留原样就让 rendering 与 term 相同"})
            continue
        kind = str(raw.get("kind") or "other").lower()
        if kind not in ("person", "place", "brand", "work", "term", "other"):
            kind = "other"
        seen.add(term)
        clean[term] = rendering
        job.setdefault("glossary_kind", {})[term] = kind
        if raw.get("note"):
            job.setdefault("glossary_notes", {})[term] = str(raw["note"])
        if raw.get("senses"):
            items = _senses({term: raw["senses"]}, term)
            if items:
                senses_in[term] = items
    if bad:
        if not clean:
            return {"ok": False, "error": "entries rejected", "rejected": bad,
                    "hint": "改掉被拒的条目再提交；这次一条也没写入"}
    skipped: dict[str, str] = {}
    for raw in skip or []:
        if isinstance(raw, dict) and str(raw.get("term") or "").strip():
            skipped[str(raw["term"]).strip()] = str(raw.get("why") or "")
        elif isinstance(raw, str) and raw.strip():
            skipped[raw.strip()] = ""
    job.setdefault("glossary_skipped", {}).update(skipped)
    origin = job.setdefault("glossary_origin", {})
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    for term, rendering in clean.items():
        job.setdefault("glossary", {})[term] = rendering
        origin[term] = "planned"
        job.setdefault("glossary_added", {})[term] = now
    if senses_in:
        job.setdefault("glossary_senses", {}).update(senses_in)
    job["glossary_rev"] = int(job.get("glossary_rev", 0)) + 1
    frozen = round >= 2
    if frozen:
        job["glossary_audited"] = {"rounds": 2, "at": now,
                                   "entries": len(job.get("glossary") or {})}
    _write(job)
    out = {"ok": True, "accepted": sorted(clean), "skipped": sorted(skipped),
           "glossary_size": len(job.get("glossary") or {}),
           "glossary_rev": job["glossary_rev"],
           "conflicts": _audit_conflicts(job), "frozen": frozen}
    if bad:
        out["rejected"] = bad
        out["rejected_hint"] = "这些条目没写入；别的已经收了。改好再补一次即可"
    if frozen:
        out["next"] = "字典已冻结：pull_chunk 进入按块翻译，QC 按这张表硬校验"
    else:
        out["next"] = "audit_glossary(round=2) 看冲突，再 set_glossary(round=2) 冻结"
    if _submitted(job):
        out["warning"] = ("这本已经翻译过一部分；改字典只影响后续块与导出的判定，"
                          "不会回头改已入库的正文")
    return out


@mcp.tool()
@_serialized("job_id")
def add_glossary(job_id: str, pairs: dict, job_only: bool = False,
                 senses: dict | None = None) -> dict:
    """Add or override glossary terms (source -> target). A term already fixed by
    the account-wide glossary cannot be re-rendered differently here: the call
    comes back rejected and names the rendering to use — unless `job_only` is
    set, which says "inside this book the word means something else", shadowing
    the series default for this job only."""
    job, err = _job(job_id)
    if err:
        return err
    clean = {str(k): str(v) for k, v in (pairs or {}).items() if str(k).strip()}
    if not clean:
        return {"ok": False, "error": "pairs is empty"}
    contract = _global_glossary()
    if job_only:
        shadow = job.setdefault("glossary_shadow", {})
        for k, v in clean.items():
            if k in contract and contract[k] != v:
                shadow[k] = v
            elif k in shadow and contract.get(k) == v:
                shadow.pop(k)      # asking for the series value again lifts the shadow
    clashes = [] if job_only else [
        {"term": k, "asked": v, "using": contract[k]}
        for k, v in clean.items() if k in contract and contract[k] != v]
    if clashes:
        return {"ok": False, "error": "conflicts with the account glossary",
                "conflicts": clashes,
                "hint": "use the rendering in `using`; to change it for every book "
                        "call remember_glossary with the new value"}
    job["glossary"].update(clean)
    if senses:
        store = job.setdefault("glossary_senses", {})
        for term, lst in senses.items():
            items = _senses({term: lst}, term)
            if not items:
                continue
            store[str(term)] = items
            job["glossary"].setdefault(str(term), items[0]["rendering"])
    job.setdefault("glossary_added", {}).update(
        {k: time.strftime("%Y-%m-%dT%H:%M:%S") for k in clean})
    job["glossary_rev"] = int(job.get("glossary_rev", 0)) + 1
    _write(job)
    out = {"ok": True, "glossary_size": len(job["glossary"]), "added": sorted(clean),
           "glossary_rev": job["glossary_rev"]}
    if job.get("glossary_shadow"):
        out["glossary_shadow"] = job["glossary_shadow"]
    if job_only:
        out["note"] = ("shadowed for this job only; every other book keeps the "
                       "account-wide rendering")
    return out


@mcp.tool()
@_serialized("job_id")
def remember_glossary(job_id: str = "", overrides: dict | None = None) -> dict:
    """Promote a job's glossary into the account-wide one, so the next volume of
    the same series inherits these names instead of inventing new ones. Pass
    `overrides` to change a rendering everywhere at once (it rewrites the global
    entry and every unfinished job carrying the old value)."""
    if job_id.strip():
        job, err = _resolve_job(job_id)
    else:
        job, err = _current_job(), None
        if job is None:
            cands = _unfinished_jobs()
            if not cands:
                return {"ok": False, "error": "no job to take a glossary from",
                        "hint": "pass job_id, or overrides only"}
            job = cands[0]
    if err:
        return err

    terms = _global_glossary()
    added, changed = [], []
    shadowed = (job.get("glossary_shadow") or {}) if job else {}
    for k, v in ((job.get("glossary") or {}) if job else {}).items():
        k, v = str(k), str(v)
        if not k.strip() or k in shadowed:
            continue
        if k not in terms:
            terms[k] = v
            added.append(k)
        elif terms[k] != v:
            terms[k] = v
            changed.append(k)
    for k, v in (overrides or {}).items():
        k, v = str(k), str(v)
        if not k.strip():
            continue
        (changed if k in terms and terms[k] != v else added).append(k)
        terms[k] = v
    if not (added or changed):
        return {"ok": True, "unchanged": True, "global_total": len(terms),
                "note": "the account glossary already holds all of these renderings"}
    _write_global_glossary(terms)

    # push the corrected renderings into jobs that are still being translated;
    # finished volumes are left alone on purpose, their text is already shipped
    touched = []
    for data in _all_jobs():
        if _cursor(data) is None and not _submitted(data):
            continue
        fixed, overridden, imported = _apply_global_glossary(
            data.get("glossary") or {}, data.get("glossary_shadow"))
        _mark_imported(data, imported)
        if not overridden:
            continue
        data["glossary"] = fixed
        data["glossary_rev"] = int(data.get("glossary_rev", 0)) + 1
        _write(data)
        touched.append({"job_id": data["id"], "terms": sorted(
            {o["term"] for o in overridden})})
    return {"ok": True, "added": sorted(added), "changed": sorted(changed),
            "global_total": len(terms), "jobs_updated": touched,
            "note": "new jobs inherit this table; unfinished jobs were re-pointed, "
                    "finished volumes keep the text they shipped"}


# ---------------------------------------------------------------- model driver
# Opt-in, and the only place in this file that talks to a model. By default the
# client's model does the translating and this server stays a referee. But a
# translation model (Hy-MT and friends) cannot call tools — it only answers
# "here is a paragraph, give me the Chinese". start_run() runs the loop itself
# for those, so the client can move a whole book with one tool call.
#
# Single implementation on purpose: translate.py (the terminal CLI) calls
# run_job() below instead of carrying its own copy of the loop.

TARGET_NAMES = {
    "zh-CN": "简体中文", "zh-cn": "简体中文", "zh": "中文",
    "zh-TW": "繁体中文", "zh-tw": "繁体中文",
    "en": "English", "ja": "日本語", "ko": "한국어",
    "fr": "法语", "de": "德语", "ru": "俄语", "es": "西班牙语",
}

# Only the fields every OpenAI-compatible endpoint understands. Anything else
# (top_k, repeat_penalty, min_p, presence_penalty …) is whatever the caller
# passes in `sampling` — the driver must not assume which server it is talking
# to, nor which model.
DRIVER_DEFAULTS = {"temperature": 0.4, "top_p": 0.6, "max_tokens": 8192}
DRIVER_TIMEOUT = 1800
DRIVER_TRIES = 3

_RUNS: dict[str, dict] = {}
_RUN_STOPS: dict[str, threading.Event] = {}
_RUNS_LOCK = threading.Lock()
_RUNNER_STALE_SECS = 20 * 60      # heartbeat gap that means the runner died


def _target_name(code: str) -> str:
    return TARGET_NAMES.get(code or "", code or "")


def _driver_prompt(chunk: str, glossary: dict, prev_tail: str, target: str,
                   style_guide: str, system_prompt: str) -> str:
    """One user message, in the shape translation models are trained on.

    Deliberately plain: the prompt states the rules once, then deliver()'s `fix`
    says exactly what still fails. Two referees that disagree only confuse it.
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
    if (style_guide or "").strip():
        rules.insert(0, "译文风格：%s" % style_guide.strip())
    parts.append("翻译要求：" + "；".join(rules) + "。")

    if (prev_tail or "").strip():
        parts.append("")
        parts.append("上文末尾（仅供衔接语气，不要翻译）：")
        parts.append(prev_tail.strip())

    if (system_prompt or "").strip():
        # only meaningful for chat models; MT models ignore a system role, so it
        # rides in the user turn where nothing can drop it
        parts.append("")
        parts.append(system_prompt.strip())

    parts.append("")
    parts.append("将以下文本翻译为%s，注意只需要输出翻译后的结果，不要额外解释：" % target)
    parts.append("")
    parts.append(chunk)
    return "\n".join(parts)


# A translation model is bad at *keeping a formatting contract*: asked for one
# chunk it happily merges two paragraphs, splits one into three, or echoes the
# instruction line in front of the text. Asked for a single paragraph it never
# gets the chance. So the driver defaults to paragraph-at-a-time and the
# paragraph structure is decided here, in code, not by the model.
PARA_MODE = os.environ.get("MCP_TRANSLATE_UNIT", "paragraph").strip().lower() != "chunk"
PARA_MAX_CHARS = 2600      # one request per sentence group for a huge paragraph

_ECHO_HEADS = ("正文里不出现英文单词", "人名、地名、机构名、自造词按读音音译",
               "保持原文的段落数量", "翻译要求：", "将以下文本翻译为",
               "将下面这一段翻译为", "参考下面的", "【", "[[", "上文末尾")
_LABEL_HEADS = ("译文：", "译文:", "中文：", "中文:", "翻译：", "翻译:",
                "Translation:", "translation:", "Chinese:", "中文译文")


def _strip_echo(text: str) -> str:
    """Drop what a model puts in front of its translation: a repeated instruction
    line, a code fence, or a bare label like 译文：. Swapping the model must not
    mean teaching the server a new set of habits."""
    lines = (text or "").split("\n")
    while lines:
        head = lines[0].strip()
        if not head or head.startswith("```"):
            lines.pop(0)
            continue
        if any(head.startswith(s) for s in _ECHO_HEADS):
            lines.pop(0)
            continue
        if len(head) <= 10 and any(head.startswith(s) for s in _LABEL_HEADS):
            lines.pop(0)          # 译文： / Translation: on its own line
            continue
        break
    while lines and (not lines[-1].strip() or lines[-1].strip().startswith("```")):
        lines.pop()
    return "\n".join(lines).strip()


def _split_paras(text: str) -> list[str]:
    return [p for p in (text or "").split("\n\n") if p.strip()]


def _verses(para: str) -> list[str]:
    """A 7k-char paragraph in one request gets truncated or summarized away, so
    cut it at sentence ends. The pieces are still ONE paragraph, joined back."""
    if len(para) <= PARA_MAX_CHARS:
        return [para]
    sents = re.split(r"(?<=[.!?。！？…”])\s+", para)
    out, cur = [], ""
    for s in sents:
        if cur and len(cur) + len(s) + 1 > PARA_MAX_CHARS:
            out.append(cur)
            cur = s
        else:
            cur = (cur + " " + s).strip() if cur else s
    if cur:
        out.append(cur)
    return out


def _para_prompt(para: str, glossary: dict, prev_src: str, target: str,
                 style_guide: str, system_prompt: str, fix: str = "") -> str:
    parts: list[str] = []
    if glossary:
        parts.append("参考下面的译名：")
        parts.extend("%s 译成 %s" % (k, v) for k, v in glossary.items())
        parts.append("")
    rules = ["正文里不出现英文单词、英文缩写或拉丁字母",
             "人名、地名、机构名、自造词按读音音译，首次出现可用括号补出原词",
             "只输出这一段的中文译文，不加解释、不加小标题"]
    if (style_guide or "").strip():
        rules.insert(0, "译文风格：%s" % style_guide.strip())
    parts.append("翻译要求：" + "；".join(rules) + "。")
    if (prev_src or "").strip():
        parts.extend(["", "上文末尾（仅供衔接语气，不要翻译）：", prev_src.strip()])
    if (system_prompt or "").strip():
        parts.extend(["", system_prompt.strip()])
    if (fix or "").strip():
        parts.extend(["", "上一版这段译文没通过检查，要改的地方：" + fix.strip()])
    parts.extend(["", "将下面这一段翻译为%s，只输出译文：" % target, "", para])
    return "\n".join(parts)


_FIX_PARA_RE = re.compile(r"第\s*\[([0-9,\s]+)\]\s*段")


def _fix_para_indices(fix: str) -> list[int]:
    """Our own refusal wording names paragraphs as `第 [19, 28] 段`. Reread it so a
    retry only has to redo the paragraphs that failed, not the whole chunk."""
    out: list[int] = []
    for m in _FIX_PARA_RE.finditer(fix or ""):
        for tok in m.group(1).split(","):
            tok = tok.strip()
            if tok.isdigit():
                out.append(int(tok))
    return sorted(set(out))


def _try_piece(piece: str, glossary: dict, prev_src: str, target: str,
               style_guide: str, system_prompt: str, api: str, model: str,
               opts: dict, stop, emit, fix: str) -> str:
    """One piece, up to DRIVER_TRIES tries. '' means it never came back."""
    for attempt in range(1, DRIVER_TRIES + 1):
        if stop is not None and stop.is_set():
            return ""
        try:
            txt = _driver_call(api, model,
                               _para_prompt(piece, glossary, prev_src, target,
                                            style_guide, system_prompt, fix),
                               opts)
        except Exception as exc:            # noqa: BLE001 — any transport fault
            emit("error", attempt=attempt, error="%s: %s" % (type(exc).__name__, exc))
            time.sleep(2)
            continue
        txt = _strip_echo(txt)
        if txt.strip():
            return txt.strip()
        emit("error", attempt=attempt, error="empty translation")
    return ""


def _translate_paras(paras: list[str], glossary: dict, prev_tail: str, target: str,
                     style_guide: str, system_prompt: str, api: str, model: str,
                     opts: dict, stop, emit, texts=None, only=None, fix: str = ""):
    """One request per paragraph; `texts` carries what earlier attempts already
    produced, so a retry only redoes the paragraphs named in the refusal."""
    texts = list(texts) if texts else [None] * len(paras)
    idxs = list(range(len(paras))) if only is None else \
        [i for i in only if 0 <= i < len(paras)]
    for n in idxs:
        if stop is not None and stop.is_set():
            return texts, {"ok": True, "stopped": True}
        prev_src = paras[n - 1][-200:] if n else (prev_tail or "")[-200:]
        pieces, got = _verses(paras[n]), []
        for piece in pieces:
            txt = _try_piece(piece, glossary, prev_src, target, style_guide,
                             system_prompt, api, model, opts, stop, emit, fix)
            if not txt:
                # last resort before giving up on the chunk: sentence by sentence.
                # A stub that cannot swallow 2k chars at once still answers 80.
                sents = [s for s in re.split(r"(?<=[.!?。！？…])\s+", piece) if s.strip()]
                if len(sents) < 2:
                    return texts, {"ok": False, "error": "第 %d 段始终没有译文" % n}
                txt = "".join(
                    _try_piece(s, glossary, prev_src, target, style_guide,
                               system_prompt, api, model, opts, stop, emit, fix)
                    for s in sents)
                if not txt.strip():
                    return texts, {"ok": False, "error": "第 %d 段始终没有译文" % n}
            got.append(re.sub(r"\n{2,}", " ", txt))
        texts[n] = " ".join(got) if len(got) > 1 else got[0]
        emit("para", index=n, total=len(paras), chars=len(texts[n]))
    return texts, {"ok": True}


def _driver_call(api: str, model: str, prompt: str, opts: dict) -> str:
    """One /chat/completions round trip. `opts` goes into the body as-is, so a
    llama.cpp server, vLLM, Ollama or a cloud API are all configured by
    parameters, never by guessing a preset in code."""
    import urllib.request
    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
            "stream": False}
    body.update({k: v for k, v in opts.items() if k not in ("timeout", "max_tries")})
    req = urllib.request.Request(
        api.rstrip("/") + "/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=opts.get("timeout") or DRIVER_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    msg = data["choices"][0]["message"]
    text = (msg.get("content") or "").strip()
    if not text and msg.get("reasoning_content"):
        raise ValueError("model returned reasoning but no translation")
    return text


def _runner_path(job_id: str) -> Path:
    return _jobs_dir() / ("%s.runner" % job_id)


def _pid_alive(pid) -> bool | None:
    """Is that process still running? None when the platform cannot say.

    `os.kill(pid, 0)` is the POSIX way to probe and on Windows the exact same
    call *terminates* the process — a liveness check that kills the thing it is
    checking, which is how a killed runner used to leave the book locked for
    twenty minutes. Probe Windows through OpenProcess instead."""
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(0x1000, False, pid)   # QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            k32.CloseHandle(handle)
            return True
        except Exception:
            return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def _claim_runner(job_id: str, force: bool = False) -> dict:
    """One runner per job, across processes: the CLI and the MCP server can both
    be told to run the same book, and two loops would overwrite each other's
    chunks. A claim whose holder is still alive is respected; one whose holder
    is gone is taken over at once, and only the timestamp decides when the
    platform cannot tell (see _RUNNER_STALE_SECS)."""
    path = _runner_path(job_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            held = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            held = {}
        age = time.time() - float(held.get("ts") or 0)
        alive = _pid_alive(held.get("pid"))
        if not force and alive is not False and age < _RUNNER_STALE_SECS:
            return {"ok": False, "error": "another runner holds this job",
                    "holder": held,
                    "hint": "停止它，或传 force=true（确认对方已经不在跑）"}
        path.unlink(missing_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"pid": os.getpid(), "ts": time.time()}, fh)
    return {"ok": True}


def _release_runner(job_id: str) -> None:
    try:
        _runner_path(job_id).unlink(missing_ok=True)
    except OSError:
        pass


def _touch_runner(job_id: str) -> bool:
    """Heartbeat. A crash used to lock the book out until the six-hour stamp ran
    out, which for a long run is exactly when you want to resume it. The claim
    now only counts as held while the holder keeps stamping it — and if someone
    else has stamped it since, this loop stops instead of fighting over the file."""
    path = _runner_path(job_id)
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        held = {}
    if held.get("pid") not in (None, os.getpid()):
        return False
    try:
        path.write_text(json.dumps({"pid": os.getpid(), "ts": time.time()}),
                        encoding="utf-8")
    except OSError:
        pass
    return True


def _fix_text(value) -> str:
    """deliver() answers a refusal with `fix` as a LIST of hints. A driver has to
    hand it back to the model as one paragraph of instructions, so flatten it —
    and never assume the shape: a future hint may be a dict."""
    if not value:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        value = [value]
    parts = []
    for item in value:
        if isinstance(item, str):
            parts.append(item.strip())
            continue
        if isinstance(item, dict):
            head = " ".join(str(x) for x in (item.get("kind"), item.get("term")) if x)
            body = "; ".join(str(item[k]) for k in ("detail", "message", "text")
                             if item.get(k))
            parts.append((head + "：" if head else "") + (body or
                         json.dumps(item, ensure_ascii=False)))
            continue
        parts.append(str(item))
    return "；".join(p for p in parts if p)


def _abandon_chunk(job_id: str, seq: int, reason: str) -> None:
    """No text ever came back for this chunk. Do not stop the book: spend its
    attempts, record why, and let the cursor walk past it. A hole that shows up
    in job_status beats a run that dies at chapter three because one paragraph
    would not translate."""
    job, err = _resolve_job(job_id)
    if err:
        return
    job.setdefault("tries", {})[str(seq)] = MAX_ATTEMPTS
    job.setdefault("rejects", {}).setdefault(str(seq), []).append({
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "level": "error",
        "kinds": ["driver_failed"], "chars": 0, "paras": 0,
        "note": (reason or "chunk did not settle")[:400]})
    _write(job)


# ---------------------------------------------------------------- errata

# Every kind the checker can raise, in the words a reader needs. The errata sheet
# is what the proofreading stage works from, so a kind without a label here would
# reach a reader as a bare identifier.
_ERRATA_LABEL = {
    "stray_latin": "残留英文原词",
    "para_mismatch": "段落数与原文不符",
    "para_separator": "段落分隔符不规范",
    "extra_blank_line": "多出空段",
    "glossary_miss": "术语未用定稿译法",
    "length_ratio": "字数比越界",
    "suspect_untranslated": "疑似未翻译",
    "not_in_source": "译文含原文没有的内容",
    "same_as_source": "段落照抄原文",
    "shared_rendering": "同一人有两种叫法",
    "wrong_span": "疑似装错了块",
}

_SCAN_PROMPT = """下面是一段英文原文和它的中文译文。你的任务只有一个：找出译文里需要修改的地方。
不要改写任何句子，不要给出改后的文本。

逐条列出你确信有问题的句子，每条包含四个字段：
para   ：问题所在的译文段落序号，从 1 开始数
quote  ：该段开头的 8 到 16 个汉字，必须原样抄自译文
kind   ：omission（漏译）| addition（加译）| mistranslation（译错）| term（专名或术语不一致）| logic（指代或逻辑断裂）
why    ：一句话说清为什么这是问题，依据要落在原文上

只输出 JSON 数组。没有问题就输出 []。不要输出解释、标题或代码块。

【原文】
%s

【译文】
%s
"""


def _anchor(text: str, n: int = 16) -> str:
    """段首若干字，用来在译文里把这句找回来。定位靠引文，不靠段号——模型
    数段落经常数错，引文抄错则一眼看得出。"""
    return re.sub(r"\s+", "", str(text or ""))[:n]


def _json_arrays(raw: str) -> list[list]:
    """Every JSON array that actually parses, in the order it ends. A model that
    thinks out loud writes the array, doubts itself, then writes it again; a
    model that runs out of tokens leaves the array half-closed. Both cases make
    "take the outermost brackets" either wrong or empty, and an empty answer
    must never be mistaken for "this chunk is clean"."""
    t = str(raw or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\n?", "", t)
        t = re.sub(r"\n?```$", "", t).strip()
    closes = [m.start() for m in re.finditer(r"\]", t)]
    opens = [m.start() for m in re.finditer(r"\[", t)]
    out: list[list] = []
    for end in closes:
        for start in reversed([o for o in opens if o < end]):
            try:
                data = json.loads(t[start:end + 1])
            except ValueError:
                continue
            if isinstance(data, list):
                out.append(data)
                break
    return out


def _json_list(raw: str) -> list:
    """The last array the model managed to close — for a self-checking model
    that is the answer it settled on; for a half-written one it is the most
    complete fragment there is."""
    arrays = _json_arrays(raw)
    return arrays[-1] if arrays else []


def _locate_para(tr_paras: list[str], quote: str, hinted) -> int | None:
    """Find the paragraph a quote belongs to: unique substring first, the model's
    own index second (counting from 1), nothing if neither holds."""
    q = re.sub(r"\s+", "", str(quote or ""))
    if q:
        hits = [i for i, p in enumerate(tr_paras) if q in re.sub(r"\s+", "", p)]
        if len(hits) == 1:
            return hits[0]
    try:
        idx = int(hinted)
    except (TypeError, ValueError):
        return None
    return idx - 1 if 0 < idx <= len(tr_paras) else None


def _errata_program(job: dict, seq: int) -> list[dict]:
    """The checker's own findings, re-run against the text as it stands now, one
    entry per paragraph where the finding names a paragraph and one block-level
    entry where it does not."""
    rec = job["translations"].get(str(seq))
    if not rec:
        return []
    src_paras = _paragraphs(job["chunks"][seq]["source"])
    tr_paras = _paragraphs(rec.get("text") or "")
    findings = _qc(src_paras, rec.get("text") or "", job.get("glossary") or {},
                   job.get("target_lang") or "zh-CN", _soft_terms(job),
                   _permitted(job), job.get("glossary_senses"))
    items: list[dict] = []
    for f in findings:
        kind = str(f.get("kind") or "")
        label = _ERRATA_LABEL.get(kind, kind)
        detail = str(f.get("detail") or "")
        where = [w for w in (f.get("where") or []) if isinstance(w, int)]
        for n, para in enumerate(where or [None]):
            items.append({
                "id": "%d-P%d" % (seq, len(items) + 1),
                "chunk": seq, "para": para,
                "anchor": _anchor(tr_paras[para]) if para is not None
                          and para < len(tr_paras) else "",
                "kind": kind,
                "symptom": ("%s：%s" % (label, detail)).strip("：")[:240],
                "evidence": _anchor(src_paras[para], 80) if para is not None
                            and para < len(src_paras) else "",
                "from": "program", "state": "open",
            })
    return items


def _errata_scan_once(api: str, model: str, src: str, tr: str,
                      opts: dict | None = None) -> list[dict] | None:
    """One look at a stored chunk by the model, returning tickets instead of a
    rewrite. `None` means the answer did not come back as JSON — which is a
    failed look, not a clean chunk. Same model is allowed: the prompt forbids
    touching the text."""
    if not api or not model:
        return None
    raw = _driver_call(api, model, _SCAN_PROMPT % (src, tr),
                       dict({"temperature": 0.2, "max_tokens": 3000},
                            **(opts or {})))
    arrays = _json_arrays(raw)
    if not arrays:
        return None
    tr_paras = _paragraphs(tr)
    out: list[dict] = []
    for item in arrays[-1]:
        if not isinstance(item, dict):
            continue
        quote = str(item.get("quote") or "")
        para = _locate_para(tr_paras, quote, item.get("para"))
        out.append({
            "id": "",                       # filled in by the caller
            "chunk": None, "para": para,
            "anchor": _anchor(tr_paras[para]) if para is not None
                      and para < len(tr_paras) else _anchor(quote),
            "kind": str(item.get("kind") or "scan"),
            "symptom": str(item.get("why") or "").strip()[:240],
            "evidence": _anchor(quote, 40),
            "from": "scan", "state": "open",
        })
    return out


def _errata_scan(api: str, model: str, src: str, tr: str,
                 opts: dict | None = None, depth: int = 0) -> tuple[list[dict], str]:
    """A look at a whole chunk, and if the answer comes back unusable, another
    look at each half of it. A chunk long enough to run the model out of tokens
    is the normal case here (30 paragraphs of both texts in one prompt), and the
    halves are what make recall survive it. Returns the tickets plus `ok`,
    `partial` or `failed`, so a silent zero can never pass for clean."""
    if not api or not model:
        return [], "skipped"
    try:
        got = _errata_scan_once(api, model, src, tr, opts)
    except Exception:
        got = None
    if got is not None:
        return got, "ok"
    sp, tp = _paragraphs(src), _paragraphs(tr)
    if depth >= 1 or len(sp) != len(tp) or len(tp) < 6:
        return [], "failed"
    mid = len(tp) // 2
    head, st_a = _errata_scan(api, model, "\n\n".join(sp[:mid]), "\n\n".join(tp[:mid]),
                              opts, depth + 1)
    tail, st_b = _errata_scan(api, model, "\n\n".join(sp[mid:]), "\n\n".join(tp[mid:]),
                              opts, depth + 1)
    for it in tail:
        if it["para"] is not None:
            it["para"] += mid
    if st_a == "ok" and st_b == "ok":
        return head + tail, "ok"
    if st_a == "failed" or st_b == "failed":
        return head + tail, "partial" if head or tail else "failed"
    return head + tail, "partial"


def build_errata(job_id: str, *, api: str = "", model: str = "",
                 scan: bool = False, only: list | None = None,
                 sampling: dict | None = None) -> dict:
    """Write the per-chunk errata sheet into the job without touching a single
    translated character. `scan` adds the model's own reading on top of the
    checker's; `only` limits the pass to a few chunk numbers."""
    job, err = _resolve_job(job_id)
    if err:
        return err
    total = len(job["chunks"])
    seqs = [s for s in _submitted(job) if not only or s in only]
    book = job.setdefault("errata", {})
    counts = {"program": 0, "scan": 0, "chunks": 0, "with_items": 0, "failed": 0}
    for seq in seqs:
        rec = job["translations"].get(str(seq)) or {}
        items = _errata_program(job, seq)
        status = "skipped"
        if scan:
            more, status = _errata_scan(api, model, job["chunks"][seq]["source"],
                                        rec.get("text") or "", sampling)
            items += more
        for n, it in enumerate(items, 1):
            it["id"] = "%d-%d" % (seq, n)
            it["chunk"] = seq
        book[str(seq)] = items
        job.setdefault("errata_status", {})[str(seq)] = status
        counts["chunks"] += 1
        counts["program"] += sum(1 for i in items if i["from"] == "program")
        counts["scan"] += sum(1 for i in items if i["from"] == "scan")
        if items:
            counts["with_items"] += 1
        if status in ("failed", "partial"):
            counts["failed"] += 1
    _write(job)
    return {"ok": True, "job_id": job["id"], "title": job["title"],
            "chunks": total, "scanned": counts["chunks"],
            "chunks_with_items": counts["with_items"],
            "program_items": counts["program"], "scan_items": counts["scan"],
            "open": counts["program"] + counts["scan"],
            "unscanned": counts["failed"],
            "hint": ("%d 块没扫干净（扫描答不出 JSON），这些块的「0 条」不代表干净"
                     % counts["failed"]) if counts["failed"] else ""}


def errata_report(job_id: str, only: list | None = None, limit: int = 0) -> dict:
    """A reader's view of the sheet: for each chunk, the tickets in order, each
    with the source line it is about and the translated paragraph it points at."""
    job, err = _resolve_job(job_id)
    if err:
        return err
    rows: list[dict] = []
    for seq in sorted((int(k) for k in (job.get("errata") or {}) if str(k).isdigit())):
        if only and seq not in only:
            continue
        rec = job["translations"].get(str(seq)) or {}
        tr_paras = _paragraphs(rec.get("text") or "")
        src_paras = _paragraphs(job["chunks"][seq]["source"])
        for it in job["errata"][str(seq)]:
            para = it.get("para")
            rows.append({
                "chunk": seq, "id": it.get("id"), "para": para,
                "kind": it.get("kind"), "from": it.get("from"),
                "symptom": it.get("symptom"),
                "source": src_paras[para][:90] if para is not None
                          and para < len(src_paras) else it.get("evidence", ""),
                "translated": tr_paras[para][:90] if para is not None
                              and para < len(tr_paras) else it.get("anchor", ""),
            })
            if limit and len(rows) >= limit:
                return {"ok": True, "title": job["title"], "rows": rows,
                        "shown": len(rows)}
    return {"ok": True, "title": job["title"], "rows": rows, "shown": len(rows)}


@mcp.tool()
@_serialized("job_id")
def errata_sheet(job_id: str = "", scan: bool = False, api: str = "",
                 model: str = "", only: list | None = None,
                 sampling: dict | None = None, show: int = 0) -> dict:
    """Build (or rebuild) the per-chunk errata sheet for what is already stored.

    Nothing is translated and no stored character is changed: the checker's own
    findings are re-run against each chunk and turned into tickets, and with
    `scan` the model adds its own reading on top — tickets only, never a rewrite.
    `only=[3,4]` limits the pass; `show=20` returns the first rows for a reader."""
    out = build_errata(job_id, api=api, model=model, scan=scan,
                       only=[int(x) for x in (only or [])] or None,
                       sampling=sampling)
    if out.get("ok") and show:
        rep = errata_report(job_id, only=[int(x) for x in (only or [])] or None,
                            limit=show)
        out["rows"] = rep.get("rows") or []
    return out


def run_job(job_id: str = "", *, api: str = "", model: str = "",
            target_lang: str = "zh-CN", style_guide: str = "",
            system_prompt: str = "", max_tries: int = DRIVER_TRIES, limit: int = 0,
            sampling: dict | None = None, force: bool = False,
            stop: threading.Event | None = None, on_event=None) -> dict:
    """Run the chunk loop synchronously. The only translation logic in the repo.

    Everything about *what* to translate lives in the job (source, chunk size,
    glossary); everything about *how* lives in the arguments. Returns a summary
    dict; every step is also reported through `on_event` so a CLI can print it
    and an MCP run can publish it.
    """
    opts = dict(DRIVER_DEFAULTS)
    opts.update({k: v for k, v in (sampling or {}).items() if v is not None})
    if not api.strip() or not model.strip():
        return {"ok": False, "error": "api and model are required",
                "hint": "e.g. api=http://127.0.0.1:8081/v1 model=hy-mt"}

    def emit(kind: str, **kw) -> None:
        if on_event:
            try:
                on_event(dict(kind=kind, **kw))
            except Exception:      # a broken printer must not kill the run
                pass

    job, err = _resolve_job(job_id) if job_id.strip() else (None, None)
    if job is None:
        job = _current_job()
        if job is None or _cursor(job) is None:
            cands = _unfinished_jobs()
            job = cands[0] if cands else None
    if job is None:
        out = {"ok": False, "hint": "先 open_job 建任务，或传 job_id"}
        if err:
            out.update(err)
        else:
            out["error"] = "no unfinished job"
        return out

    jid = job["id"]
    claim = _claim_runner(jid, force=force)
    if not claim.get("ok"):
        return claim

    target = _target_name(target_lang)
    accepted = 0
    closed = 0                  # consecutive chunks that produced no text at all
    last_error = ""
    started = time.time()
    try:
        while True:
            if stop is not None and stop.is_set():
                return {"ok": True, "stopped": True, "job_id": jid,
                        "accepted": accepted, "secs": round(time.time() - started, 1)}
            chunk = pull_chunk(jid)
            if not chunk.get("ok"):
                return {"ok": False, "job_id": jid, **chunk}
            if not _touch_runner(jid):      # still alive, still mine
                return {"ok": False, "job_id": jid, "accepted": accepted,
                        "error": "this job is now held by another runner",
                        "hint": "另有一个进程（客户端或命令行）接手了这本书，"
                                "本循环已停手，不会两边重复写"}
            if chunk.get("finished"):
                emit("finished", progress=chunk.get("progress"),
                     export=chunk.get("export"))
                return {"ok": True, "finished": True, "job_id": jid,
                        "accepted": accepted, "progress": chunk.get("progress"),
                        "export": chunk.get("export"),
                        "secs": round(time.time() - started, 1)}

            ticket = chunk["ticket"]
            source = chunk.get("source", "")
            glossary = chunk.get("glossary") or {}
            base = _driver_prompt(source, glossary, chunk.get("prev_tail", ""),
                                  target, style_guide, system_prompt)
            paras = _split_paras(source) if PARA_MODE else []
            by_para = len(paras) > 1
            para_texts: list[str] | None = None
            emit("chunk", progress=chunk.get("progress"), chars=len(source),
                 terms=len(glossary), paras=len(paras) if by_para else 1,
                 unit="paragraph" if by_para else "chunk")
            prompt = base
            settled = False
            for attempt in range(1, max_tries + 1):
                if stop is not None and stop.is_set():
                    return {"ok": True, "stopped": True, "job_id": jid,
                            "accepted": accepted,
                            "secs": round(time.time() - started, 1)}
                t0 = time.time()
                try:
                    if by_para:
                        # paragraphs already settled earlier stay put; a refusal names
                        # the paragraphs it wants redone, so redo only those
                        if para_texts is None or not any(para_texts):
                            para_texts, only = [None] * len(paras), None
                        else:
                            only = _fix_para_indices(last_error) or None
                        para_texts, state = _translate_paras(
                            paras, glossary, chunk.get("prev_tail", ""), target,
                            style_guide, system_prompt, api, model, opts, stop, emit,
                            texts=para_texts, only=only, fix=last_error)
                        if state.get("stopped"):
                            return {"ok": True, "stopped": True, "job_id": jid,
                                    "accepted": accepted,
                                    "secs": round(time.time() - started, 1)}
                        if not state.get("ok"):
                            last_error = str(state.get("error") or "paragraph failed")
                            emit("error", attempt=attempt, error=last_error)
                            continue
                        text = "\n\n".join(para_texts)   # de-echoed per paragraph
                    else:
                        text = _driver_call(api, model, prompt, opts)
                        text = _strip_echo(text)
                except Exception as exc:      # noqa: BLE001 — a bug must not kill the book
                    last_error = "driver: %s: %s" % (type(exc).__name__, exc)
                    emit("error", attempt=attempt, error=last_error)
                    time.sleep(2)
                    continue
                if not text.strip():
                    last_error = "empty translation"
                    emit("error", attempt=attempt, error=last_error)
                    continue

                res = deliver(ticket=ticket, text=text)
                if not res.get("ok"):
                    last_error = str(res.get("error") or res)
                    emit("error", attempt=attempt, error=last_error)
                    break
                if res.get("accepted") or res.get("already_accepted"):
                    accepted += 1
                    emit("accepted", progress=res.get("progress"),
                         chars=len(text), secs=round(time.time() - t0, 1),
                         forced=bool(res.get("forced")))
                    settled = True
                    break
                if res.get("deferred"):
                    emit("deferred", progress=res.get("progress"),
                         note=res.get("note"))
                    settled = True
                    break
                last_error = _fix_text(res.get("fix"))
                emit("rejected", attempts=res.get("attempts", attempt),
                     fix=last_error[:400])
                prompt = base + ("\n\n上一次的译文被拒收，原因：" + last_error
                                 + "\n请逐条改正后重新输出这一整块的译文，只输出译文。")

            if not settled:
                # The book does not stop for one chunk. Spend its attempts, say
                # why, and walk on; three of these in a row means the endpoint
                # itself is gone, which is worth stopping for.
                seq_ab, terr = _parse_ticket(job, ticket)
                if terr is not None:
                    return {"ok": False, "job_id": jid, "accepted": accepted,
                            "error": last_error or "chunk did not settle",
                            "hint": "下一轮用 --resume / start_run 继续同一块",
                            "secs": round(time.time() - started, 1)}
                _abandon_chunk(jid, seq_ab, last_error)
                closed += 1
                emit("abandoned", seq=seq_ab, reason=(last_error or "")[:200],
                     consecutive=closed)
                if closed >= 3:
                    return {"ok": False, "job_id": jid, "accepted": accepted,
                            "error": last_error or "chunk did not settle",
                            "hint": "连续三块都没有产出文本，更可能是端点或模型断了，"
                                    "查一下服务再 --resume",
                            "abandoned": [seq_ab],
                            "secs": round(time.time() - started, 1)}
                continue
            closed = 0
            if limit and accepted >= limit:
                return {"ok": True, "job_id": jid, "accepted": accepted,
                        "limit": limit, "secs": round(time.time() - started, 1)}
    finally:
        _release_runner(jid)


@mcp.tool()
def start_run(job_id: str = "", title: str = "", source_path: str = "",
              source_text: str = "", api: str = "", model: str = "",
              target_lang: str = "zh-CN", style_guide: str = "",
              system_prompt: str = "", max_tries: int = DRIVER_TRIES, limit: int = 0,
              chunk_chars: int = 0, context_mode: str = "",
              sampling: dict | None = None, force: bool = False) -> dict:
    """Run the whole loop in the background and return at once.

    For a translation model that cannot call tools: it never sees a ticket, it
    just gets a paragraph. `api`/`model` name any OpenAI-compatible endpoint;
    `sampling` is passed into the request body verbatim (top_k, repeat_penalty,
    min_p — whatever that server accepts). With `title`/`source_path` a new job
    is opened first, `chunk_chars` included; otherwise the current unfinished
    job is continued and its own chunk size is kept. Poll run_status(run_id) for
    progress; stop_run(run_id) halts it after the chunk in flight.
    """
    if not api.strip() or not model.strip():
        return {"ok": False, "error": "api and model are required",
                "hint": "任何 OpenAI 兼容端点都行：api=http://host:port/v1，"
                        "model=该端点上的模型 id"}

    jid = job_id
    source_path = _as_local_path(source_path)
    if not title.strip() and source_path:
        title = Path(source_path).stem      # the book names itself, not "untitled"
    if not jid.strip() and (title.strip() or source_text.strip() or source_path.strip()):
        opened = open_job(title or "untitled", source_path=source_path,
                          source_text=source_text, target_lang=target_lang,
                          style_guide=style_guide,
                          chunk_chars=chunk_chars or 10000,
                          context_mode=context_mode or "lean")
        if not opened.get("ok"):
            return opened
        jid = opened["job_id"]

    with _RUNS_LOCK:
        for rid, rec in _RUNS.items():
            if rec.get("state") in ("running", "stopping") and (
                    not jid or rec.get("job_id") == jid):
                return {"ok": True, "run_id": rid, "job_id": rec.get("job_id"),
                        "state": "running", "note": "已经有一个 run 在跑，接着用它就好"}

    run_id = "run-%d" % int(time.time() * 1000)
    stop = threading.Event()
    already, total_chunks = 0, 0
    job_now, _ = _resolve_job(jid) if jid.strip() else (None, None)
    if job_now is not None:                 # so the first reply is not a bare 0/0
        already, total_chunks = len(_submitted(job_now)), len(job_now["chunks"])
    rec = {"run_id": run_id, "job_id": jid, "state": "starting",
           "started": time.strftime("%Y-%m-%dT%H:%M:%S"), "done": already,
           "total": total_chunks, "chunk": "%d/%d" % (already, total_chunks),
           "attempts": 0, "last_error": "", "fix": "",
           "export": None, "log": []}
    with _RUNS_LOCK:
        _RUNS[run_id] = rec
        _RUN_STOPS[run_id] = stop

    def on_event(ev: dict) -> None:
        with _RUNS_LOCK:
            kind = ev.get("kind")
            if ev.get("progress"):
                rec["chunk"] = ev["progress"]
                try:
                    done, total = ev["progress"].split("/")
                    rec["done"], rec["total"] = int(done), int(total)
                except (ValueError, AttributeError):
                    pass
            if kind == "accepted":
                rec["last_error"] = ""
                rec["fix"] = ""
            elif kind == "rejected":
                rec["attempts"] = ev.get("attempts", 0)
                rec["fix"] = ev.get("fix", "")
            elif kind in ("error", "deferred"):
                rec["last_error"] = ev.get("error") or ev.get("note", "")
            elif kind == "finished":
                rec["export"] = ev.get("export")
            if kind == "para":          # one event per paragraph: track, don't log
                rec["last_para"] = ev.get("index")
                return
            rec["log"].append({k: v for k, v in ev.items() if k != "export"})
            del rec["log"][:-20]

    def worker() -> None:
        try:
            summary = run_job(jid, api=api, model=model, target_lang=target_lang,
                              style_guide=style_guide, system_prompt=system_prompt,
                              max_tries=max_tries, limit=limit,
                              sampling=sampling, force=force, stop=stop,
                              on_event=on_event)
        except Exception as exc:                     # noqa: BLE001 — report, don't die
            summary = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        with _RUNS_LOCK:
            rec["state"] = ("finished" if summary.get("finished") else
                            "stopped" if summary.get("stopped") else "failed")
            rec["summary"] = summary
            rec["ended"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            if summary.get("export"):
                rec["export"] = summary["export"]
            if summary.get("error"):
                rec["last_error"] = summary["error"]

    thread = threading.Thread(target=worker, name="translate-%s" % jid, daemon=True)
    thread.start()
    rec["state"] = "running"
    return {"ok": True, "run_id": run_id, "job_id": jid, "state": "running",
            "progress": "%d/%d" % (already, total_chunks),
            "next": "run_status(run_id=%s) 看进度；stop_run 停" % run_id}


@mcp.tool()
def run_status(run_id: str = "", job_id: str = "") -> dict:
    """Progress of a background run. Without run_id, the newest run is reported;
    with job_id, the run (or plain job progress) for that book."""
    with _RUNS_LOCK:
        if run_id.strip():
            rec = _RUNS.get(run_id.strip())
            if rec is None:
                return {"ok": False, "error": "unknown run_id",
                        "runs": [{"run_id": r["run_id"], "job_id": r["job_id"],
                                  "state": r["state"]} for r in _RUNS.values()]}
            out = json.loads(json.dumps(rec, ensure_ascii=False, default=str))
        else:
            picks = [r for r in _RUNS.values()
                     if not job_id.strip() or r.get("job_id") == job_id.strip()]
            picks.sort(key=lambda r: r.get("started", ""))
            if not picks:
                job, err = (_resolve_job(job_id) if job_id.strip()
                            else (_current_job(), None))
                if job is None:
                    return {"ok": True, "runs": [], **({"error": err["error"]} if err else {})}
                return {"ok": True, "runs": [], "job_id": job["id"],
                        "progress": job_status(job["id"]).get("done"),
                        "total": len(job["chunks"])}
            out = json.loads(json.dumps(picks[-1], ensure_ascii=False, default=str))
    out["ok"] = True
    return out


@mcp.tool()
def stop_run(run_id: str = "") -> dict:
    """Ask a background run to stop after the chunk in flight. The chunk is
    either stored or not stored — never half — so resuming later is safe."""
    with _RUNS_LOCK:
        targets = [r for r in _RUNS.values() if r.get("state") in ("running", "stopping")
                   and (not run_id.strip() or r["run_id"] == run_id.strip())]
        if not targets:
            return {"ok": False, "error": "no running run",
                    "runs": [{"run_id": r["run_id"], "state": r["state"]}
                             for r in _RUNS.values()]}
        for rec in targets:
            rec["state"] = "stopping"
            event = _RUN_STOPS.get(rec["run_id"])
            if event is not None:
                event.set()
    return {"ok": True, "stopping": [r["run_id"] for r in targets]}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
