# mcp-translate

**English** · [简体中文](readme-zh.md)

A chunked translation state machine for MCP clients. State lives in the server, not in the conversation: the model sees one chunk per turn, so "the longer the session, the worse the translation" stops happening. Normally the client's own model is the translation engine and the server only judges. When the model cannot call tools at all (dedicated translation models), `start_run` runs the same loop in a background thread against whatever OpenAI-compatible endpoint you name — no other tool touches the network.

The language direction is not fixed. The source script is detected, the target is set with `target_lang` (`zh-CN`, `en`, `ja`, `ko`, `ru`, `ar`, `fr`, `th`, …).

## Quick start

Python 3.10+ and the MCP Python SDK (`mcp` 1.x and 2.x).

```bash
pip install -e .        # or: pip install "mcp>=1.2.0", then run `python server.py`
```

Cherry Studio:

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

System prompt:

```
You are the translator. All task state lives in the MCP server; you never keep an id.

New book:  open_job(title=<book title>, source_path=<file path>, target_lang="zh-CN")
Audit the sheet first, two rounds:
  audit_glossary(round=1) -> set_glossary(entries=[{term, rendering, note}], skip=[{term, why}])
  audit_glossary(round=2) -> set_glossary(entries=[...], round=2)   # round 2 freezes it
Resume:    pull_chunk()

Then repeat: translate the returned `source` -> deliver(ticket=<ticket from the previous reply>, text=<translation>).
paused: true -> answer the single word "continue" and call no tools.
finished: true -> quote export.message (both paths) to the user verbatim.
Switch books with use_job(<title>). Do not explain. Do not write scripts.
```

## Models that cannot call tools (`start_run`)

Translation models (Hy-MT and the like) only translate the text they are handed; they never call a tool, so the loop has to run on this side. Two ways to drive it, one implementation, one on-disk state.

From the client — three tools, nothing to install:

```json
start_run(job_id="book", api="http://127.0.0.1:8081/v1", model="hy-mt",
          chunk_chars=6000, sampling={"top_k": 20, "repeat_penalty": 1.05})
→ {"run_id": "run-…", "state": "running"}
run_status(run_id="run-…")    # progress, current chunk, last refusal
stop_run(run_id="run-…")      # stops after the chunk in flight
```

`start_run` returns at once and translates in a background thread. With `title`/`source_path` it opens the job first (that is where `chunk_chars` applies); with neither it continues the current unfinished job. One runner per job across processes — the CLI and a client cannot chew the same book twice.

The driver asks **one paragraph at a time** by default: the chunk is only the accounting unit, paragraph boundaries belong to the program. A translation model is bad at keeping a formatting contract — handed a whole chunk it merges two paragraphs into one, splits one into three, or repeats the prompt's own rule line in front of the text; handed one paragraph it never gets the chance. Paragraph counts therefore always line up, and when a paragraph is refused the retry redoes only that paragraph (the server reads the paragraph number back out of its own refusal wording) — a second or two instead of the whole block. To go back to whole-chunk mode: `MCP_TRANSLATE_UNIT=chunk`.

From a terminal — the same loop, printed:

```bash
python translate.py --title "book" --source book.txt \
  --api http://127.0.0.1:8081/v1 --model hy-mt --chunk-chars 6000 \
  --param top_k=20 --param repeat_penalty=1.05
```

Nothing about a book, a model or a chunk size is baked into the code: the book is a job, the endpoint and the model are arguments, the chunk size is a job field (`rechunk` changes it mid-book), and `sampling` goes into the request body verbatim — a llama.cpp server, vLLM, Ollama or a cloud API are all just parameters. Useful flags: `--resume`, `--limit N`, `--style`, `--target-lang`, `--dry`, `--param k=v`. State is identical to the MCP path: start here, finish in the client, or the other way round.

## The loop

`pull_chunk()` picks the chunk and hands out a ticket; the model translates; `deliver(ticket, text)` cleans, runs QC and decides:

- `accepted: true` — the receipt already carries the next ticket, its source and a one-line `next`
- `accepted: false` — nothing is stored, `fix` names the paragraphs, the same ticket stays valid
- `already_accepted` — an accepted slot is final; `patch_chunk` edits one accepted paragraph
- `finished: true` — the book is exported, `export.paths` holds both files

`job_id` can be omitted everywhere: `pull_chunk` follows the on-disk `current.json` pointer, `deliver` identifies itself by ticket. That is why the prompt above has no ids and no indices.

## Tools

| Tool | What it does |
| --- | --- |
| `open_job` | Chunk the source at paragraph boundaries (`chunk_chars=10000`) and return mined name candidates. `glossary_from=<job>` inherits the last volume's names; the same source resumes its unfinished job (title irrelevant), `force=true` starts over |
| `use_job` | Point the machine at one job by title or id; a bare `pull_chunk()` then works on it |
| `pull_chunk` | Recommended entry: the server decides which chunk is next and returns ticket, source, paragraph count, the glossary slice that chunk uses, progress and one line of `next` |
| `deliver` | Recommended entry: hand back the translation for that ticket; cleanup → QC → next ticket, or `accepted:false` + `fix`. The last accepted chunk auto-exports (`auto_export=false` to disable). `notes=[{term,as,why}]` files a deliberate alias — a name that is also a place can be rendered once and the header says so |
| `patch_chunk` | Edit one paragraph of an **accepted** chunk; a patch that would fail QC is refused and the original kept, unless the chunk is already flagged and the error count does not grow |
| `next_chunk` | Manual entry: pending chunk plus frame, summary, boundary tails, deferrals and the last findings |
| `next_chunks` | Up to 5 chunks in one call, for batching with `submit_frames` |
| `submit_translation` | Submit one frame; `job_id`/`seq`/`source_sha`/`prev_source_sha` are validated before anything is written |
| `submit_frames` | Several frames per call, out of order allowed, one ACK/NACK each |
| `job_status` | Progress, holes, per-chunk QC, deferrals, `finished` and `clean` |
| `list_jobs` | Every job with id, title and progress |
| `check_consistency` | Audit one term across all chunks, including chunks submitted before the term existed |
| `export_job` | Export md/txt: verdict + errata appendix, holes, QC flags and glossary drift |
| `retry_deferred` | Put deferred chunks back in the queue |
| `rechunk` | Change the chunk size of the untranslated tail; earlier translations kept, source verified byte-identical |
| `add_glossary` | Add or override a term; a rendering that contradicts the account-wide table is refused and the one in force is returned. One word, two things: pass `senses=[{rendering, note}, …]` |
| `audit_glossary` | Open a book by auditing its term sheet first: round 1 returns the mined names with the places they occur, round 2 returns the merged sheet plus every machine-visible conflict (two words on one rendering, a rendering still in latin, a term nobody says) |
| `set_glossary` | Write the sheet decided in the audit; all-or-nothing, one line per term with `kind` and a one-sentence `note`. The round-2 submission freezes it — from then on QC enforces it and the export appendix states whether the sheet was audited at all |
| `remember_glossary` | Promote a job's terms into `glossary.json`, optionally rewriting a name series-wide (`overrides={"Arron":"亚伦"}`) |
| `glossary_lookup` | The dictionary: renderings for a given text, or the whole table (first 300) |
| `start_run` | Translate a whole book in the background: `api`/`model` of any OpenAI-compatible endpoint, `sampling` passed through verbatim, `chunk_chars` for a new job. Returns a `run_id` immediately |
| `run_status` | Progress of that run: current chunk, refusals, last `fix`, export paths |
| `stop_run` | Stop after the chunk in flight; nothing is half-written, so resuming is safe |

An unknown job returns `{"ok": false, "error": "job not found: …"}` instead of raising.

## One glossary for the whole machine

`glossary.json` under `MCP_TRANSLATE_HOME` is shared by every job on the machine.

- **It wins.** `open_job` merges `glossary_from`, then the terms you passed, then this table — last one takes precedence, and `glossary_overridden_by_global` names what was overruled.
- **Resumes re-apply it**, so editing the file does not mean reopening the book.
- **One word, several senses**: `Rolls-Royce` is 劳斯莱斯 on a car and 罗尔斯·罗伊斯 on an engine. Give the term `senses`, each spelling with a one-line note; QC accepts any of them, complains only when none appears, and the server never guesses which sense a paragraph meant.
- **`add_glossary` refuses** a rendering that disagrees and returns the one in force; change it for the whole series with `remember_glossary(overrides={…})`.
- **`job_only=true` shadows it** for one book (`Ram` → 公羊 here, → 拉姆 elsewhere). A shadow is book state and is never promoted.
- **Nobody fills it in.** The server learns names by counting: a rendering repeats exactly as often as the original, so `Marlow` → 马洛 is picked up from the first delivered chunk. On export, names that held up are folded into `glossary.json` (`glossary_promoted`); clashing or drifting ones wait for `remember_glossary`.
- **Nothing is graded.** Person, place, brand, model number — one rendering per book. What stays cheap is the failure path, not the rule.

## Keeping names consistent

1. **Mining** at `open_job`: capitalised words and two-word phrases (latin) or surname-anchored 2–3 character strings (CJK), filtered by frequency and a stoplist, returned as `name_candidates`.
2. **Learning** in `deliver`: among 2–6 character CJK strings occurring exactly as often as the source name, the longest wins; a near-tie waits for a clearer chunk.
3. **Staged trust**: a fresh guess is `learned`, so a different rendering elsewhere only warns; a second independent use makes it `confirmed`, and then it blocks.
4. **Boundary continuity**: the previous chunk's source and translation tails travel with the ticket, so a pronoun at a chunk start keeps its antecedent.
5. **Three repair layers before a rewrite**: a name left in latin is swapped in place (word boundary, never inside a URL or path); an alternative Chinese spelling is found by its occurrence count, rewritten, and remembered as an alias for later chunks; only when neither is confident is the chunk refused — nothing stored, `fix` names the paragraphs to correct.
6. **Whole-token matching, dictionary as tokenizer**: 米娜 inside 米娜莉 is not a mention of 米娜, so a book writing 杰克逊 everywhere cannot pass for 杰克. An alias is recorded only if the repaired chunk is then accepted, and a candidate that is already another term's rendering is never taken.

## Tickets and checksums

`source_sha` binds text to one chunk: chunk 8's text under chunk 7 is `wrong_slot`, refused before any write. `prev_source_sha` chains frames, so state from a stale turn is `broken_chain` rather than a book shifted by a paragraph. Every stored slot carries `text_sha`; `job_status.integrity` and `export_job` re-hash and report edited or truncated slots. `holes` compresses missing chunks into ranges (`7-9, 20-21`).

## QC, on every delivery

| Check | Level | Meaning |
| --- | --- | --- |
| `para_mismatch` | error | Paragraph count differs from the source |
| `para_separator` | warn | Paragraphs joined by a single newline |
| `extra_blank_line` | warn | Superfluous empty paragraphs |
| `suspect_untranslated` | warn | Too many characters outside the target script |
| `glossary_miss` | error | A term occurs in the source and its rendering is missing; latin terms match on word boundaries |
| `length_ratio` | warn | Non-space ratio outside the window for the script pair |

Non-space ratio windows by script pair: latin/Cyrillic/Arabic → CJK 0.20–0.80, CJK → latin 1.40–4.50, CJK → CJK 0.50–1.80, same script 0.60–1.80, unregistered code 0.20–3.00. Supported codes live in `_LANG_SCRIPTS`; a new language is one line there.

An error stores nothing — the refused text is dropped (kinds, size, sha and a short head stay in `rejects`), so the chunk is still pending and the ticket still valid. Three refusals in a row defer the chunk so a job cannot deadlock; `retry_deferred` puts it back. A slot only ever holds text that passed QC — except a flagged chunk being repaired paragraph by paragraph: that text stays at error level until the last paragraph is clean, exports anyway and is listed in `flagged` — an accepted slot is final for `deliver`, and a delivery that is really another chunk's span is refused as `wrong_span` (≥50% of an accepted neighbour's 6-grams).

## Storage and export

Jobs are plain JSON on purpose: `%LOCALAPPDATA%\mcp-translate\jobs` on Windows, `~/Library/Application Support/mcp-translate/jobs` on macOS, `$XDG_DATA_HOME/mcp-translate/jobs` (`~/.local/share`) on Linux.

Exports go to the documents folder **that platform actually uses**, plus `Translations`: Windows reads the shell's known folder (a redirected `E:\My Documents` is honoured), macOS uses `~/Documents`, Linux follows `XDG_DOCUMENTS_DIR` from `user-dirs.dirs` and falls back to `~/Documents`, then `~`. A finished book is written twice — `{job}-export.md` ending in a QC appendix (verdict, thresholds, searchable leads), `{job}-export.txt` with only the translation — and `export.message` carries both absolute paths, one per line, so both reach the user clickable. Override with `MCP_TRANSLATE_EXPORTS` and `MCP_TRANSLATE_HOME`.

## Shrink the client context (strongly recommended)

Consistency is carried by the glossary, not by chat history: every receipt already holds the chunk, the glossary slice it uses, the ticket and the progress. In the default `lean` mode `_seal()` also drops everything derived from work already done (`summary`, `prev_translation_tail`, `prev_tail`), so the model never reads its own output back; `context_mode="full"` keeps those continuity fields.

```json
"contextSettings": {
  "enabled": true,
  "truncateThreshold": 50000,
  "maxMessages": 1,
  "compress": { "enabled": false, "thresholdPercent": 80 }
}
```

Set the job's `pause_every` to 4–8: after N deliveries the server returns `paused: true`, "continue" opens a fresh turn, and the settings above ship only that one line. Cherry Studio keeps a whole tool loop inside **one** assistant message (741 KB measured), so message-level trimming only works between turns — ending the turn has to be the server's job.

A long context makes the model do four jobs at once: read the history, guess where it stands, remember earlier renderings, and translate. That is where drifting honorifics, merged paragraphs and, at worst, degenerate repetition come from. **Give consistency to the program, attention to the translation.**

## Development

```bash
python smoke_test.py   # stdio handshake + main flow + 119 regressions (R1-R119)
```

Files: `server.py`, `smoke_test.py`, `pyproject.toml`, `LICENSE`, `readme-zh.md`.

## Security

`source_path` and `export_job(out_path)` accept arbitrary local paths, read and written with the current user's permissions and no sandbox. `start_run` will talk to whatever URL you give it — it is the one place that opens a socket, and only when a run is started. Local single-user tool: do not expose it to untrusted clients.

## Third-party code

MIT-licensed, see `LICENSE`.

| Source | Licence | Used for |
|---|---|---|
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) (the `mcp` package, © Anthropic, PBC) | MIT | Runtime dependency: `MCPServer` (`FastMCP`), `@mcp.tool()`, stdio transport |
| Cherry Studio | no code used | Client only; the field names in "context settings" come from its UI and docs |

## Roadmap

- tmx import, XLIFF export
- a persistent `bible` field (character sheets, tone rules) injected every turn
