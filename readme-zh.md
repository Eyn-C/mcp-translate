# mcp-translate

[English](readme.md) · **简体中文**

面向 MCP 客户端的分段翻译状态机。状态放在服务端而不是对话里，模型每轮只看一块，"越翻越差"这件事就不发生了。通常翻译引擎是客户端自己的模型，server 只当裁判。碰上压根不会调工具的模型（专用翻译模型），`start_run` 会用同一个循环、在你指定的任意 OpenAI 兼容端点上把整本书跑完；除它以外，没有第二个工具碰网络。

不绑定语言方向：源语言按书写系统自动识别，目标语言用 `target_lang` 指定（`zh-CN`、`en`、`ja`、`ko`、`ru`、`ar`、`fr`、`th`…）。

## 快速开始

需要 Python 3.10+ 和 MCP Python SDK（`mcp` 1.x / 2.x）。

```bash
pip install -e .        # 或：pip install "mcp>=1.2.0"，然后 `python server.py`
```

Cherry Studio：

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

系统提示词：

```
你是翻译。任务状态全由 MCP 保管，你不需要记任何编号。

新书：open_job(title=书名, source_path=文件路径, target_lang="zh-CN")
开工前先审字典，只审两轮：
  audit_glossary(round=1) → set_glossary(entries=[{term, rendering, note}], skip=[{term, why}])
  audit_glossary(round=2) → set_glossary(entries=[...], round=2)   # 第二轮提交即冻结
接着翻：pull_chunk()

之后反复：把返回的 source 译成中文 → deliver(ticket=上一步返回的 ticket, text=译文)。
paused: true 时只回一句「继续」，不要再调用工具。
finished: true 时把 export.message（两条路径）原样告诉用户。
换书：use_job(书名)。不要解释，不要写脚本。
```

## 模型不会调工具时（`start_run`）

翻译模型（Hy-MT 这类）只会"给一段译一段"，不会调 MCP 工具，循环得放在这一侧。两种驱动方式，同一份实现，同一份磁盘状态。

客户端里——三个工具，不用装任何东西：

```json
start_run(job_id="书名", api="http://127.0.0.1:8081/v1", model="hy-mt",
          chunk_chars=6000, sampling={"top_k": 20, "repeat_penalty": 1.05})
→ {"run_id": "run-…", "state": "running"}
run_status(run_id="run-…")    # 进度、当前块、最近一次被拒原因
stop_run(run_id="run-…")      # 在处理完手上这块之后停
```

`start_run` 立刻返回，翻译在后台线程里跑。给了 `title`/`source_path` 就先建任务（`chunk_chars` 只在这一步生效）；都不给就接着当前未完成的任务。同一个任务全进程只允许一个 runner——命令行和客户端不会同时啃同一本书。

驱动默认**一段一发**：块只是记账单位，段与段之间的边界由程序决定。翻译模型不擅守格式——整块给它，它会自作主张把两段并成一段、把一段拆成三段、或者把提示词里那句"正文里不出现英文单词"抄在译文前面——一次给一段，它就没有这个机会。段落数因此永远对齐；某段被拒时，重试也只重做被点名的段（服务端从自己的拒绝措辞里读回段号），一块 20 段的书重做一段只要一两秒。想退回整块模式：设环境变量 `MCP_TRANSLATE_UNIT=chunk`。

终端里——同一个循环，打印出来：

```bash
python translate.py --title "书名" --source book.txt \
  --api http://127.0.0.1:8081/v1 --model hy-mt --chunk-chars 6000 \
  --param top_k=20 --param repeat_penalty=1.05
```

代码里没有写死"翻哪本书、用哪个模型、切多大"：书是一个任务，端点和模型是参数，块大小是任务字段（`rechunk` 可以中途改），`sampling` 原样进请求体——llama.cpp、vLLM、Ollama、云端 API 全都只是参数不同。常用参数：`--resume` 接着最近的任务、`--limit N` 收下 N 块就停、`--style "文学小说"`、`--target-lang`、`--dry` 只看第一块提示词、`--param k=v` 透传采样参数。状态和 MCP 那条路完全一样：这里跑到一半可以回客户端接着跑，反过来也行。

## 循环

`pull_chunk()` 决定翻哪块并发一张票，模型只翻译这一段，`deliver(ticket, text)` 负责清洗、QC 和下一步：

- `accepted: true` —— 回执里已经是下一张票、它的原文和一句 `next`
- `accepted: false` —— 被拒的译文不落盘，`fix` 说明该改哪段，同一张票仍然有效
- `already_accepted` —— 已接收的块是终局，改一段用 `patch_chunk`
- `finished: true` —— 全书已导出，`export.paths` 里是两份成品

`job_id` 到处都可以省略：`pull_chunk` 跟着磁盘上的 `current.json` 指针走，`deliver` 靠票自证身份。上面那段提示词里没有一个编号，原因就在这里。

## 工具

| 工具 | 作用 |
| --- | --- |
| `open_job` | 按段落边界切块（`chunk_chars=10000`），返回挖掘出的人名候选。`glossary_from=<job>` 直接继承上一卷的人名表；同一份源文的未完成 job 自动续用（标题猜错也接回），`force=true` 另起 |
| `use_job` | 把本机指针指向某个 job（标题或 id），之后 `pull_chunk()` 不带参数就翻这本 |
| `pull_chunk` | 推荐入口：服务端决定下一块，只回票、原文、段数、本块用到的术语切片、进度和一句 `next` |
| `deliver` | 推荐入口：交回这张票的译文，清洗 → QC → 下一张票，或 `accepted:false` + `fix`。最后一块通过即自动导出（`auto_export=false` 关掉）。`notes=[{term,as,why}]` 声明一次有意的别名——同名的地名可以自己定译法，导出头会写明 |
| `patch_chunk` | 只改**已接收**块的某一段；改到 QC 不过会被拒绝、原文保留；该块本来就 flagged 时，只要 error 条数不增加就收下 |
| `next_chunk` | 手动挡：待翻块 + 帧 + 摘要 + 跨块尾部 + 延后列表 + 上次 findings |
| `next_chunks` | 一次取 ≤5 块，配 `submit_frames` 做批处理 |
| `submit_translation` | 提交单帧，`job_id`/`seq`/`source_sha`/`prev_source_sha` 在**写入前**全部校验 |
| `submit_frames` | 一次交多帧，允许乱序，每帧单独 ACK/NACK |
| `job_status` | 进度、缺口、逐块 QC、延后块、`finished` 与 `clean` |
| `list_jobs` | 所有 job 的 id、标题与进度 |
| `check_consistency` | 跨块审计某个术语，包括"提交时间早于术语加入"的块 |
| `export_job` | 导出 md/txt：文末给判定与勘误附录，并报告缺口、QC 未过块与术语漂移 |
| `retry_deferred` | 把延后的块放回队列 |
| `rechunk` | 给未翻译的尾部换块大小；已有译文保留，源文校验逐字节一致 |
| `add_glossary` | 补术语；与账户级表冲突的译法会被拒绝并告诉你该用哪个。一个词指两样东西时用 `senses=[{rendering, note}, …]` |
| `audit_glossary` | 开工前审字典：第一轮给出从原文挖出的专名和它们实际出现的地方，第二轮给出合并后的表加上机器能看见的全部冲突（两个词共用一个译法、译法里还是拉丁字母、原文里根本没有这个词） |
| `set_glossary` | 写回审过的字典；要么全收要么全不收，每条带 `kind` 和一句 `note`。第二轮提交即冻结，此后 QC 按它硬校验，导出附录写明字典到底审没审 |
| `remember_glossary` | 把某个 job 的术语提升为 `glossary.json`，`overrides={"Arron":"亚伦"}` 一次改掉全系列 |
| `glossary_lookup` | 查字典：给一段文字返回该用的译名，不给则返回全表（前 300 条） |
| `start_run` | 后台把整本书翻完：`api`/`model` 指向任意 OpenAI 兼容端点，`sampling` 原样透传，`chunk_chars` 只对新建任务生效。立刻返回 `run_id` |
| `run_status` | 这个 run 的进度：当前块、被拒次数、最近一次 `fix`、导出路径 |
| `stop_run` | 收完手上这块就停；不会有写了一半的块，下次接着跑即可 |

job 不存在时返回 `{"ok": false, "error": "job not found: …"}`，不抛异常。

## 跨书术语表

`MCP_TRANSLATE_HOME` 下的 `glossary.json` 整台机器共用。

- **优先级最高**：`open_job` 依次合并 `glossary_from`、你传入的表、全局表，最后者覆盖，并在 `glossary_overridden_by_global` 里点名被推翻的译法。
- **续跑也吃新值**：每次 resume 都重新套一遍全局表，改字典不用重开任务。
- **一词多义**：`Rolls-Royce` 是车就是劳斯莱斯，是发动机就是罗尔斯·罗伊斯。给这个词挂上 `senses`，每种写法带一句注解；QC 认其中任意一种，一种都没有才算漏译，服务端不会替你猜该用哪种。
- **各本不许自说自话**：`add_glossary` 遇到不同译法直接拒绝并给出 `using`；要改全系列就用 `remember_glossary(overrides={…})`。
- **`job_only=true` 只遮蔽这一本**（`Ram` 在这里是公羊，在别处是拉姆）；遮蔽属于单本状态，永远不会被晋升。
- **这张表不需要人填。** 服务端靠计数认人：译名出现的次数与原名相等，第一块交上来就能把 `Marlow` 对到"马洛"。导出时用稳了的人名并进 `glossary.json`（`glossary_promoted`），有冲突或漂移过的留给 `remember_glossary`。
- **一致性没有等级之分**：人名、地名、品牌、型号，一本书一个译法；便宜的是失败路径，不是规则。

## 人名一致性

1. **`open_job` 挖名字**：拉丁取大写词与两词短语，中日韩取「姓氏 + 1~2 字」，按出现次数与停用词过滤，返回 `name_candidates`。
2. **`deliver` 认译名**：在一个 2~6 字中文字串的出现次数恰好等于源文名字次数时取最长者，差距不够大就等下一块。
3. **信任分级**：刚认下的只是 `learned`，别处换说法只报 warn；第二块独立用同一译法升级为 `confirmed`，之后才拦块。
4. **跨块衔接**：上一块的原文尾部与译文尾部随票下发，块首的代词不丢指代对象。
5. **先修再打回**：译文里留着拉丁原名就按词边界就地换掉（URL、路径不动）；换了另一种中文写法的，用"出现次数相等"定位别名、整块改掉并记进别名表；两层都没把握才拒收——不落盘，`fix` 指明该改哪段。
6. **整词匹配，字典就是分词器**：`米娜莉` 里的 `米娜` 不算 `米娜`，通篇写 `杰克逊` 冒充不了 `杰克`。别名只在代修后的块**被接收**时才记入，已是别的术语译法的候选串一律不当别名。

## 票与校验

`source_sha` 把译文绑定到这一块：第 8 块的译文交到第 7 块会被判 `wrong_slot`，且在写入前拒绝。`prev_source_sha` 把每帧链到前一帧，用过期状态拼的帧是 `broken_chain`，而不是整本书默默错位一段。入库的槽位都带 `text_sha`，`job_status.integrity` 与 `export_job` 重新哈希，报出手改或被截断的槽位；`holes` 把缺口压成区间（`7-9, 20-21`）。

## QC（每次交付都跑）

| 检查 | 级别 | 说明 |
| --- | --- | --- |
| `para_mismatch` | error | 段落数与源文不一致 |
| `para_separator` | warn | 段间只用了单换行 |
| `extra_blank_line` | warn | 译文里有多余空段 |
| `suspect_untranslated` | warn | 落在目标书写系统之外的字符过多 |
| `glossary_miss` | error | 术语命中源文但译文缺该译法；拉丁术语按词边界匹配 |
| `length_ratio` | warn | 非空白字符比越界 |

非空白字符比窗口按书写系统对取：拉丁/西里尔/阿拉伯 → 中日韩 0.20–0.80，中日韩 → 拉丁 1.40–4.50，中日韩 → 中日韩 0.50–1.80，同书写系统 0.60–1.80，未登记代码 0.20–3.00。支持的语言代码见 `_LANG_SCRIPTS`，加一种语言就是加一行。

error 级**不落盘**：被拒的译文丢掉（只留 kinds、字数、sha 和开头一小段进 `rejects`），该块仍算没交，票仍有效，改好再交一次即可。连续三次被拒会 deferred 以免死锁，`retry_deferred` 可以放回。槽位里只放通过 QC 的译文——例外是正在逐段修的 flagged 块：它停在 error 级直到最后一段也干净，照常导出并在 `flagged` 里列出；已接收的块对 `deliver` 是终局；交上来的其实是别的块的译文会被判 `wrong_span`（与某个已接收块有 ≥50% 的 6-gram 重合）。

## 存储与导出

job 状态是纯 JSON，故意如此，方便直接打开：Windows 在 `%LOCALAPPDATA%\mcp-translate\jobs`，macOS 在 `~/Library/Application Support/mcp-translate/jobs`，Linux 在 `$XDG_DATA_HOME/mcp-translate/jobs`（`~/.local/share`）。

导出落在**当前系统真正用的那个「文档」目录**下的 `Translations`：Windows 读 shell 的已知文件夹（文档重定向到 `E:\My Documents` 也跟着走），macOS 用 `~/Documents`，Linux 先读 `user-dirs.dirs` 里的 `XDG_DOCUMENTS_DIR`，没有就退 `~/Documents`、再退 `~`。跑完的书写两份——`{job}-export.md`（文末带校验附录：判定、阈值、可检索的勘误线索）和 `{job}-export.txt`（纯译文）；`export.message` 里是两条完整绝对路径、各占一行，两条都能点开。位置用 `MCP_TRANSLATE_EXPORTS` 覆盖，状态根目录用 `MCP_TRANSLATE_HOME`。

## 把客户端上下文关到最小（强烈建议）

一致性交给术语表，不交给聊天历史：回执里已经带了本块原文、它用到的术语切片、票和进度。默认 `lean` 模式下 `_seal()` 还会删掉一切由已翻内容派生的字段（`summary`、`prev_translation_tail`、`prev_tail`），模型读不到自己刚写的东西；`context_mode="full"` 才保留这些衔接字段。

```json
"contextSettings": {
  "enabled": true,
  "truncateThreshold": 50000,
  "maxMessages": 1,
  "compress": { "enabled": false, "thresholdPercent": 80 }
}
```

再把任务的 `pause_every` 设成 4–8：每交付 N 块服务端返回 `paused: true`，用户回一句「继续」即开新一轮，上面的设置只带这一句。Cherry Studio 把一轮工具循环全存在**一条** assistant 消息里（实测 741 KB），按消息裁剪只能在轮与轮之间生效，所以换轮这件事必须由服务端来做。

上下文一长，模型要同时读历史、猜接续、记住前文译法、还要翻译，称谓漂移、段落合并、极端时的复读都是这么来的。**一句话：一致性交给程序，注意力留给翻译。**

## 开发

```bash
python smoke_test.py   # stdio 握手 + 主流程 + 119 条回归（R1–R119）
```

文件：`server.py`、`smoke_test.py`、`pyproject.toml`、`LICENSE`、`readme.md`。

## 安全边界

`source_path` / `export_job(out_path)` 接受任意本机路径，读写都在当前用户权限内、无沙箱。`start_run` 会连你给的那个地址——它是全仓唯一开 socket 的地方，且只有真的发起 run 时才会连。本机自用工具，不要暴露给不受信任的客户端。

## 第三方代码

本仓库以 MIT 发布，见 `LICENSE`。

| 来源 | 许可 | 用在哪里 |
|---|---|---|
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)（`mcp` 包，© Anthropic, PBC） | MIT | 运行时依赖：`MCPServer`（`FastMCP`）、`@mcp.tool()`、stdio 传输 |
| Cherry Studio | 未使用其代码 | 只作为客户端；「上下文设置」里的字段名来自它的界面与文档 |

## Roadmap

- 术语表导入（tmx）、XLIFF 导出
- 常驻 `bible` 字段（人物卡/语气规则，每轮注入）
- 可选的并发 job 锁
