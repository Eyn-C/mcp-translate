# mcp-translate

**English** · [简体中文](readme-zh.md)

A chunked translation state machine for MCP clients. It attacks the classic long-document failure mode — "the longer the session, the worse the translation" — by moving state out of the conversation: the model only ever sees one chunk per turn.

No fixed language direction: the source script is detected automatically, the target is set with `target_lang` (`zh-CN`, `en`, `ja`, `ko`, `ru`, `ar`, `fr`, `th`, …). English↔Chinese, Japanese↔English, Chinese↔Japanese, Russian↔English, Arabic↔French all run through the same loop.

## Why this shape

Long-session translation degrades: history dilutes the context, the model imitates its own recent output, compression and truncation drop the style constraints. This server's design:

- **State lives server-side**: chunking, glossary, rolling summary, consistency checks and progress are all deterministic (regex + paragraph statistics, zero model tokens).
- **Constant context**: each turn the model gets one chunk + target language + glossary + summary of the preceding chunks. The conversation can grow indefinitely without inflating.
- **Resumable across sessions**: job state is plain JSON on disk; a new session resumes by `job_id` or via `list_jobs`.
- **No LLM configuration**: the server never touches a model endpoint. The client's own model is the translation engine.

## Tools

| Tool | Purpose |
| --- | --- |
| `open_job` | Start a job: chunks the source at paragraph boundaries. Re-opening an **unfinished** job with the same title resumes it; a finished job is never reused, a new one starts instead |
| `next_chunk` | Fetch the current pending chunk (source + paragraph count + target language + glossary + rolling summary + findings from the last failed attempt) |
| `submit_translation` | Submit a chunk translation; the server runs deterministic QC, stores it and advances the pointer |
| `job_status` | Progress, missing chunks, per-chunk QC status, deferred chunks |
| `list_jobs` | List all jobs (id/title/progress) so a new session need not remember job ids |
| `export_job` | Export the result (md/txt), reporting missing and QC-flagged chunks |
| `add_glossary` | Add or override glossary terms mid-job |

Every tool answers `{"ok": false, "error": "job not found: ..."}` for an unknown job instead of raising.

## Deterministic QC (runs on submit_translation)

| Check | Level | Meaning |
| --- | --- | --- |
| `para_mismatch` | error | Paragraph count differs from the source (separate paragraphs with a blank line) |
| `para_separator` | warn | Paragraphs joined by a single newline; passes but is reported |
| `extra_blank_line` | warn | Superfluous empty paragraphs in the translation |
| `suspect_untranslated` | warn | Too many characters outside the target script (dropped or echoed source text) |
| `glossary_miss` | error | A glossary term occurs in the source but its rendering is missing; latin terms match on word boundaries, so `AI` never fires inside `MAIL` |
| `length_ratio` | warn | Non-space character ratio outside the window for the source→target script pair |

QC keys off writing systems rather than specific languages, so every direction works:

| Direction | Non-space char ratio window |
| --- | --- |
| Latin / Cyrillic / Arabic → CJK | 0.20 – 0.80 (translating into CJK shrinks a lot) |
| CJK → Latin | 1.40 – 4.50 (translating out of CJK expands a lot) |
| CJK → CJK | 0.50 – 1.80 |
| Same script (en→de, ru→uk, …) | 0.60 – 1.80 (latin) / 0.50 – 1.80 (others) |
| Unregistered language code | 0.20 – 3.00 (loose fallback) |

Supported codes live in `_LANG_SCRIPTS` in `server.py` (zh/yue/ja/ko, en/fr/de/es/pt/it/nl/pl/tr/vi/id…, ru/uk/bg, ar/fa/ur, he, el, th, hi/mr/ne). Adding a language is one line in that table.

An error-level finding keeps that chunk at the head of the queue: fix it per the findings and resubmit the same index. After three failed attempts the chunk is deferred so a job cannot deadlock; `job_status.deferred` lists it and you can resubmit it at any time.

`job_status.finished` means the queue is empty; `clean` means the queue is empty and no chunk is QC-flagged.

## Storage

One JSON file per job under `%LOCALAPPDATA%\mcp-translate\jobs\` (plain JSON on purpose — open it and read it). Exports default to `%LOCALAPPDATA%\mcp-translate\exports\`. Override the root with the `MCP_TRANSLATE_HOME` environment variable.

## Install

Python 3.10+ and the MCP Python SDK (`mcp` 1.x and 2.x are both supported).

```bash
pip install -e .        # or: uv sync / pip install "mcp>=1.2.0"
```

You can also skip packaging and run `python server.py` directly as a stdio server (with `mcp` installed).

## Cherry Studio setup

```json
{
  "mcpServers": {
    "translate": {
      "command": "python",
      "args": ["G:\\Cherry Studio\\aiWorkspace\\mcp-translate\\server.py"],
      "env": {},
      "disabled": false,
      "autoApprove": ["open_job", "next_chunk", "job_status", "list_jobs"]
    }
  }
}
```

## Agent prompt (paste into the system prompt)

```
You are a chunked translation assistant. Workflow:
1. open_job(title, source_text or source_path, target_lang, glossary optional)
2. Loop: next_chunk(job_id) -> translate only the returned chunk (paragraph count must
   equal para_count; separate paragraphs with a blank line; translate into the returned
   target_lang; honour glossary and summary)
   -> submit_translation(job_id, chunk_index, translation)
3. If submit_translation returns error-level findings, revise and resubmit the same chunk
4. When next_chunk returns finished, call export_job
One chunk per turn — never translate the whole document in one go.
```

## Development

```bash
python smoke_test.py   # end to end: stdio handshake + main flow + 18 regressions (R1-R18)
```

Files: `server.py` (the MCP server), `smoke_test.py`, `pyproject.toml`, `LICENSE`, `readme-zh.md` (Chinese).

## Security boundary

`source_path` and `export_job(out_path)` accept arbitrary local paths, read and written with the current user's permissions and no sandbox. This server is meant for local single-user use; do not expose it to untrusted clients.

## Roadmap

- Glossary import (tmx), XLIFF export, post-translation consistency lint
- Optional locking for concurrent jobs
