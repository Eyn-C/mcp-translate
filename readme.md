# mcp-translate

**English** · [简体中文](readme-zh.md)

A chunked translation state machine for MCP clients. It attacks the classic long-document failure mode — "the longer the session, the worse the translation" — by moving state out of the conversation: the model only ever sees one chunk per turn.

No fixed language direction: the source script is detected automatically, the target is set with `target_lang` (`zh-CN`, `en`, `ja`, `ko`, `ru`, `ar`, `fr`, `th`, …). English↔Chinese, Japanese↔English, Chinese↔Japanese, Russian↔English, Arabic↔French all run through the same loop.

## Why this shape

Long-session translation degrades: history dilutes the context, the model imitates its own recent output, compression and truncation drop the style constraints. This server's design:

- **State lives server-side**: chunking, glossary, rolling summary, consistency checks and progress are all deterministic (regex + paragraph statistics, zero model tokens).
- **Constant context, sealed**: in the default lean mode each reply carries only the chunk still to translate, the glossary slice it needs, the ticket and progress. `_seal()` strips everything derived from work already done — `summary`, `prev_translation_tail`, `prev_tail` — so the model never reads its own output back and cannot start echoing itself; `context_mode="full"` keeps those continuity fields for clients that want them.
- **Resumable across sessions**: job state is plain JSON on disk; a new session resumes by `job_id` or via `list_jobs`.
- **No LLM configuration**: the server never touches a model endpoint. The client's own model is the translation engine.

## Tools

| Tool | Purpose |
| --- | --- |
| `open_job` | Start a job: chunks the source at paragraph boundaries (default `chunk_chars=10000`) and returns **mined name candidates** (recurring proper nouns) so the glossary can be filled before chunk 0. `glossary_from=<another job>` inherits the previous volume's names outright. Re-opening an **unfinished** job for the same source resumes it (even if the title differs) and merges any new glossary; a finished job is not reused unless `force=true` |
| `next_chunk` | Fetch the current pending chunk (source + paragraph count + target language + `chunk_sha` + `source_head` + glossary + rolling summary + previous chunk's source tail / translation tail / status + deferred list + findings from the last failed attempt) |
| `submit_translation` | Submit one translation frame. `chunk_index=-1` means "the pending chunk". Pass the whole `frame` from `next_chunk`: `job_id`, `seq`, `source_sha` and `prev_source_sha` are validated **before anything is written** (`wrong_job` / `wrong_slot` / `broken_chain`), so a translation cannot land in another chunk's slot. Server runs deterministic QC and stores the payload with a `text_sha` checksum |
| `submit_frames` | Batch-submit several frames (out-of-order allowed); every frame gets its own ACK/NACK, so one bad frame never blocks the good ones |
| `job_status` | Progress, missing chunks, per-chunk QC status, deferred chunks, `unverified_chunks`, consistency summary |
| `list_jobs` | List all jobs (id/title/progress) so a new session need not remember job ids |
| `check_consistency` | Audit every glossary term across all submitted chunks and report chunks whose rendering drifted (including chunks translated before the term was added) |
| `export_job` | Export the result (md/txt), reporting missing chunks, QC-flagged chunks and glossary drift |
| `rechunk` | Change the chunk size for the **untranslated tail** mid-flight (e.g. 4000→10000): translations before `from_seq` are kept, the source is verified byte-identical, only the split points move |
| `add_glossary` | Add or override glossary terms mid-job. A rendering that contradicts the account-wide glossary is refused, and the reply names the one to use |
| `remember_glossary` | Promote a job's glossary into the **account-wide** one (`glossary.json`) so the next volume of the series inherits it; `overrides={"Arron":"亚伦"}` rewrites a rendering everywhere at once and re-points unfinished jobs |
| `glossary_lookup` | Ask the dictionary: with `text` it returns the renderings that text must use; without, the whole table (first 300). Each chunk is served only the terms it contains |

Every tool answers `{"ok": false, "error": "job not found: ..."}` for an unknown job instead of raising.

## One glossary across volumes

`glossary.json` in the `MCP_TRANSLATE_HOME` root is shared by every job on the machine:

```json
{"terms": {"Arron": "亚伦", "Rachel": "瑞秋"}, "updated_at": "2026-12-23T00:16:00"}
```

- **It wins.** `open_job` merges the glossary of another job (`glossary_from`), then the one you passed, then the account-wide table — last one takes precedence, so volume two proposing 阿伦 for `Arron` gets 亚伦 back, with `glossary_overridden_by_global: [{"term": "Arron", "asked": "阿伦", "using": "亚伦"}]` saying so out loud.
- **Resumes pick up renames.** `_resume_job` re-applies the global table on every resume, so editing the file does not mean reopening the book.
- **No volume gets to disagree.** `add_glossary` refuses a rendering that differs from the global one and returns the one in force; to change it for the whole series, `remember_glossary(overrides={...})`.
- **Unless the word itself means something else.** `add_glossary(job_id, {"Ram": "公羊"}, job_only=True)` shadows the series default for that job alone: inside the book the local rendering is absolute (a pickup in volume one, an animal in volume two), other books keep `Ram → 拉姆`. A shadow is book-specific state, so it is never promoted into `glossary.json` and `remember_glossary` skips it. Resuming a job does not undo it either.
- **Everything is a constraint, nothing is graded.** A person, a place, a brand, a model number — one rendering per book, no soft category. What stays cheap is the *failure*, not the rule: see the three repair layers below, which fix a miss without asking the model for a 10K-character rewrite.

**Nobody fills this table in.** The server reads names off the translations: a Chinese rendering repeats exactly as often as the Latin original, so from the first delivered chunk it can pair `Marlow` with 马洛 and record it (see below). When a book finishes exporting, `_promote_learned` folds the names that held up into `glossary.json` — the receipt lists them under `glossary_promoted` — and the next volume inherits them at `open_job`. Terms that clash with an existing entry, or drifted inside the book, are not promoted; those wait for `remember_glossary(overrides={...})`. Promotion can never overwrite an agreed rendering.

## Keeping names consistent in a long novel

Six mechanisms, all server-side:

1. **Name mining at `open_job`** — capitalised tokens and two-word phrases (latin sources) or surname-anchored 2/3-character strings (han sources), filtered by frequency, a stoplist and "must also appear mid-sentence", returned as `name_candidates` with `count`, `first_chunk` and `in_glossary`. The list only tells the model which words are names; no one has to fill a form.
2. **Learning renderings in `deliver`** — the source uses a name N times, so its Chinese rendering appears N times too: among the 2–6 character CJK strings with exactly that count, the longest wins (温特斯 over 温特), and a remaining tie is broken by where each first occurs — a tie too close to call waits for a clearer chunk. Recorded in the job glossary with zero model tokens and zero user editing.
3. **Staged trust** — a fresh guess is `learned`: a different rendering elsewhere only warns. Once a second chunk independently uses it, it becomes `confirmed` and blocks like any agreed term. One bad guess cannot drag a whole book.
4. **Boundary continuity in `next_chunk`** — `prev_tail` (last 200 chars of the previous chunk's source), `prev_translation_tail` (last 200 chars of its translation) and `prev_status`. Pronouns and elided subjects at a chunk start keep their antecedent.
5. **Three repair layers before a rewrite** — an error-level `glossary_miss` first goes through `_repair_misses`: (a) a name the translation left in latin (`Ford`, `Ram 1500`) is swapped for its rendering in place, word-boundary only and never inside a url or a path; (b) when the chunk used another Chinese spelling (`米娜` for `Mira`), a name-like CJK string repeating exactly as often as the source term identifies the alias, the chunk is rewritten to the agreed rendering and the alias is remembered in `glossary_aliases` so later chunks are fixed directly; (c) only when neither layer is confident is the chunk refused: nothing is stored, and the receipt's `fix` names the paragraphs to correct so the same chunk can be delivered again. `patch_chunk` stays the surgical tool for an **accepted** chunk (one paragraph, no rewrite of the slot). The receipt lists what was touched under `repaired`, the record keeps it, and the export header counts them. Two guards keep the repair honest: an alias is only recorded when the repaired chunk is actually **accepted** (a translation that still fails QC must not teach the book anything), and a candidate that is already another term's rendering is never taken as an alias. A term that only occurs inside a longer glossary term (`Ram` in `Ram 1500`) is the longer entry's business and is not reported on its own. And a rendering is matched as a whole token, not as a substring: 米娜 inside 米娜莉 is not a mention of 米娜, so a book that writes 杰克逊 everywhere cannot pass for 杰克. The dictionary is the tokenizer — occurrences covered by a longer *agreed* rendering do not count, while ordinary glue like 米娜说 still does.
6. **Per-chunk QC on `submit_translation` + the `check_consistency` audit** — `glossary_miss` turns a missing or different rendering into an error-level finding that keeps the chunk at the head of the queue (warn, while the term is still `learned`); the audit walks every chunk containing the term, lists the ones using another rendering, and marks `submitted_before_term_existed`. **Chunk fingerprints** guard the most common long-job failure: every chunk has a `chunk_sha`, and `submit_translation` refuses a text that belongs to another slot — the model losing track and submitting chunk 8 into chunk 7, which paragraph QC cannot catch when the counts happen to match.

Glossary entries are keyed on the source string, so add every alias you care about (`Arron`, `Ron`) as separate entries pointing at the same rendering.

## Frame protocol

`next_chunk` hands out one packet per turn — header plus payload:

```json
"frame": {
  "job_id": "b66e6d4069", "seq": 12, "total": 51,
  "source_sha": "554a4c8e1e3a", "prev_source_sha": "0f9c…",
  "para_count": 6, "chars": 3812,
  "target_lang": "zh-CN", "glossary_rev": 3
}
```

- `source_sha` binds the payload to this exact chunk: submitting text fetched for chunk 8 under chunk 7 is refused as `wrong_slot`, before any write.
- `prev_source_sha` chains each frame to the chunk before it. A frame built from stale state is refused as `broken_chain` rather than quietly shifting the whole book by one paragraph.
- `glossary_rev` tells you whether the glossary changed since the frame was built.
- The stored payload carries `text_sha`, so `job_status.integrity` and `export_job` re-hash every record and report edited or truncated slots instead of trusting the file.
- `job_status.holes` / `export_job.holes` compress unsent and deferred chunks into ranges (`7-9, 20-21`).

Same protocol as a packet stream: header for addressing, payload for content, per-frame ACK/NACK, checksum at assembly. `submit_frames` lets a caller pipeline several frames in one call — the natural way to batch through a long book.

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

An error-level finding **does not store anything**: the refused text is dropped (only its kinds, size, sha and a short head go into `rejects` for forensics), so the chunk simply stays pending and the ticket stays valid — fix it per the findings and deliver the same chunk again. After three refused deliveries the chunk is deferred so a job cannot deadlock; `job_status.deferred` lists it, it shows up as a hole, and `retry_deferred` puts it back.

Three rules keep a slot honest, and they exist because one real job broke them:

- **a slot only ever holds text that passed QC** — the export cannot print a refused attempt as if it were a chapter;
- **an accepted slot is final for `deliver`** — a second delivery on the same ticket reports `already_accepted` instead of overwriting it (`patch_chunk` is the one tool that edits accepted text, and it refuses a patch that would fail QC);
- **a delivery that is really another chunk's span is refused** (`wrong_span`): the ticket is checked, but so is the text — a payload that repeats ≥50% of an accepted neighbour's character 6-grams was translated from the wrong stretch, which is how chunk 3 of that job ended up holding chunk 4.

`job_status.finished` means the queue is empty; `clean` means the queue is empty, no chunk is QC-flagged, and no chunk is missing.

## Storage

One JSON file per job under the platform's per-user data area — `%LOCALAPPDATA%\mcp-translate\jobs` on Windows, `~/Library/Application Support/mcp-translate/jobs` on macOS, `$XDG_DATA_HOME/mcp-translate/jobs` (`~/.local/share`) on Linux — plain JSON on purpose, so you can open it and read it. Exports default to the documents folder **that platform actually uses**, plus `Translations`: Windows reads the shell's known folder (a redirected `E:\My Documents` is honoured), macOS uses `~/Documents`, Linux follows `XDG_DOCUMENTS_DIR` from `user-dirs.dirs` (so a localized `~/文档` is honoured, not a hard-coded English name) and falls back to `~/Documents`, then `~`. Each finished job is written twice: `{job}-export.md` with a QC header and `{job}-export.txt` with nothing but the translation. The export result carries `paths` plus a ready-to-quote `message`; the server also prints that path back on the finishing tool call, so the address reaches the user without them hunting for it. Override the location with `MCP_TRANSLATE_EXPORTS`; override the state root with `MCP_TRANSLATE_HOME`.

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
      "args": ["G:\\Cherry Studio\\DBworkspace\\mcp-translate\\server.py"],
      "env": {},
      "disabled": false,
      "autoApprove": ["open_job", "next_chunk", "job_status", "list_jobs"]
    }
  }
}
```

## Agent prompt (paste into the system prompt)

```
You are the translator. All task state lives in the MCP server; you never keep an id.

New book:  open_job(title=<book title>, source_path=<file path>, target_lang="zh-CN")
Resume:    pull_chunk()

Then repeat: translate the returned `source` into the target language ->
deliver(ticket=<the ticket from the previous reply>, text=<translation>).
When a reply carries paused: true, answer with the single word "continue" and call no tools.
When a reply carries finished: true, quote export.message (the output path) to the user verbatim.
Switch books with use_job(<title>).
Do not explain. Do not write scripts.
```

## Context settings: shrink the client context to nothing (strongly recommended)

**Consistency is carried by the server-side glossary, not by chat history.** Every reply already contains what the model needs for the next chunk — the source text, its paragraph count, the glossary slice that chunk actually uses, names still lacking a rendering, the ticket, the progress. The model never has to remember anything or see what came before. So when you attach a chat client, cut its context to the floor:

```json
"contextSettings": {
  "enabled": true,
  "truncateThreshold": 50000,
  "maxMessages": 1,
  "compress": { "enabled": false, "thresholdPercent": 80 }
}
```

and set the job's `pause_every` to 4–8 chunks. After N deliveries the server returns `paused: true`; the user answers "continue", which opens a fresh turn, and the settings above ship only that one line.

**Why this matters.** A long context makes the model do four jobs at once: read the history, guess where it stands, remember how earlier passages were rendered, and translate. Attention is finite, and long-form translation is exactly the workload where that dilution shows first: drifting honorifics and possessives, a sudden change of register at a sentence end, merged or silently dropped paragraphs, source fragments copied into the output — and, at the extreme, degenerate repetition. We have watched a model emit a dozen lines of "Producing output. … I need to break this loop." without translating anything or calling a tool: a whole turn burned.

Consistency is supposed to be a hard constraint enforced by a glossary. Hand that job to the model's "memory" and the error rate climbs with text length, regardless of how large the model is. **One line: give consistency to the program, give attention to the translation.**

> The mechanical reason: Cherry Studio stores an entire tool loop inside **one** assistant message (741 KB in our measurement). Message-level trimming can only take effect between turns, never inside one — so ending a turn is the server's job, hence `pause_every`.

## Development

```bash
python smoke_test.py   # end to end: stdio handshake + main flow + 84 regressions (R1-R84)
```

Files: `server.py` (the MCP server), `smoke_test.py`, `pyproject.toml`, `LICENSE`, `readme-zh.md` (Chinese).

## Security boundary

`source_path` and `export_job(out_path)` accept arbitrary local paths, read and written with the current user's permissions and no sandbox. This server is meant for local single-user use; do not expose it to untrusted clients.

## Credits and third-party code

This repository is MIT-licensed (see `LICENSE`). It stands on other people's work, so the debt is written down here rather than left implicit.

| Source | Licence | What it is used for |
|---|---|---|
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) (the `mcp` package, © Anthropic, PBC) | MIT | Runtime dependency. The server skeleton — `MCPServer` (`FastMCP`), the `@mcp.tool()` decorator, the stdio transport — comes from it |
| Cherry Studio | no code used | Client only: the translation loop runs inside it and the server is mounted through its config store; the field names in the "context settings" section come from its UI and docs |

What we did *not* do is worth stating too: no source files from the projects above are vendored into `server.py`; no GPL or AGPL code was copied; the chunking, QC, state machine and ticket protocol in `server.py` and `smoke_test.py` are this repository's own work.

If an implementation from elsewhere is ever pulled in — even a dozen lines — the rule is: one provenance comment at the code, one row here as `file:line → source URL → licence`, and the licence text copied into `licenses/`. MIT only asks that the copyright notice and permission text be kept: as a dependency consumer we owe nothing extra, but the moment a snippet of SDK code is actually copied in, that notice has to travel with it.

## Roadmap

- Glossary import (tmx), XLIFF export
- A persistent `bible` field for character sheets / tone rules injected every turn
- Optional locking for concurrent jobs
