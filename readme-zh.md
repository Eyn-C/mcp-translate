# mcp-translate

[English](readme.md) · **简体中文**

分段翻译状态机 MCP server。针对"超长文本翻译越翻越差"的问题：把状态从对话上下文里搬出来，模型每轮只看一块。

不绑定语言方向：源语言自动识别书写系统，目标语言用 `target_lang` 指定（`zh-CN`、`en`、`ja`、`ko`、`ru`、`ar`、`fr`、`th`…），中英、日英、中日、俄英、阿法之间都走同一套流程。

## 为什么是这个形态

长会话翻译会退化：上下文被历史译文稀释、模型模仿最近的文本模式、压缩/截断丢掉风格约束。本 server 的设计：

- **状态服务端化**：切块、术语表、滚动摘要、一致性校验、进度全部由 server 确定性执行（正则 + 段落统计，不花模型 tokens）。
- **上下文恒定且封闭**：默认 `lean` 模式下模型每轮只拿到「还要翻的那一块原文 + 本块涉及的术语切片 + 票 + 进度」，`_seal()` 会删掉一切由已翻内容派生的字段（`summary`、`prev_translation_tail`、`prev_tail`），模型读不到自己刚写的段落，也就不会开始复读自己。`context_mode="full"` 保留这些衔接字段。
- **跨会话续翻**：job 状态落盘 JSON，新会话凭 `job_id` 或 `list_jobs` 恢复，治"新会话失忆"。
- **零 LLM 配置**：server 不碰任何模型 endpoint；代理（如 Cherry Studio 里的模型）自己就是翻译引擎。

## 工具

| 工具 | 作用 |
| --- | --- |
| `use_job` | 把本机指针指向某个 job（标题或 id），之后 `pull_chunk()` 不带参数就翻这本；不带参数调用时只报告当前指向谁。多本书可以并存，不必改提示词 |
| `pull_chunk` | **推荐入口**。服务端决定下一块是哪个，只回：`ticket`（不透明票据）、原文、段落数、上一块原文尾部、术语表、进度 `12/51`，以及一句 `next` 告诉你下一步。`job_id` 可省略：先看 `current.json` 指针，没有就用最近改动的未完成 job；存在其它未完成 job 时在 `other_jobs` 里列出，不阻塞 |
| `deliver` | **推荐入口**。交回这张票的译文，`job_id` 也可省略——票自带身份。服务端做机械清洗（去 `译文：` 前缀、统一换行、单换行改空行）→ QC → 决定下一步：通过就返回**下一张票 + 它的原文 + 一句 `next`**；不通过就返回 `accepted:false` 和 `fix` 指令，票继续有效。最后一块通过时自动导出 |
| `patch_chunk` | 只改**已接收**块的某一段（`seq`、`para_index`）。单点返工不再重写整块；改到 QC 不过会被拒绝，原文保留 |
| `open_job` | 开一个翻译 job：服务端按段落边界切块（默认 `chunk_chars=10000`），并返回**挖掘出的人名/地名候选**，便于在第 0 块之前就把术语表填好；`glossary_from=<另一个 job>` 直接继承上一卷的人名表；同**源文**未完成 job 自动续用（标题猜错也接回原任务）并合并新传入的术语表，已完成的不复用；`force=true` 强制另起；`auto_export=True` 时最后一块通过即自动落盘 |
| `next_chunk` | 取当前待翻块（原文 + 段落数 + 目标语言 + `chunk_sha` 指纹 + 原文开头 + 术语表 + 前文滚动摘要 + 上一块原文尾部/译文尾部/状态 + 延后块列表 + 上次未过的 findings）。手动挡，兼容旧提示词 |
| `next_chunks` | 一次取 ≤5 块（各带 `frame` 与原文），配 `submit_frames` 做批处理，51 块的书 17 轮跑完 |
| `submit_translation` | 提交单帧译文。`chunk_index=-1` 表示“当前待翻块”；把 `next_chunk` 给的整个 `frame` 传回来，`job_id`、`seq`、`source_sha`、`prev_source_sha` 会在**写入前**全部校验（`wrong_job` / `wrong_slot` / `broken_chain`），译文不可能落到别的块槽位。服务端跑确定性 QC，并以 `text_sha` 校验和入库；回执直接带下一块原文（`next_source`） |
| `submit_frames` | 批量提交多帧（允许乱序），每帧单独 ACK/NACK，坏帧不影响好帧 |
| `job_status` | 进度、缺失块、逐块 QC 状态、deferred 块、未验证块、一致性摘要 |
| `list_jobs` | 列出所有 job（id/标题/进度），新会话不必记得 job_id |
| `check_consistency` | 跨块审计每个术语：列出源文含该词、但译文用了别的译法的块（含"术语是后补的、前面块早于它"的情况） |
| `export_job` | 导出成品（md/txt），并报告缺失块、QC 未过块与术语漂移 |
| `rechunk` | 中途给**未翻译的尾部**换块大小（如 4000→10000）：`from_seq` 之前的译文原样保留，源文校验为逐字节一致，只移动切分点 |
| `add_glossary` | 中途补术语。与账户级术语表冲突的译法会被拒绝，并直接告诉你要用哪个；`job_only=true` 则只在本 job 遮蔽系列默认值（书内以本地为准，不影响别的书） |
| `remember_glossary` | 把某个 job 的术语表提升为**账户级**术语表（写 `glossary.json`），同一系列下一本自动继承；`overrides={"Arron":"亚伦"}` 一次改掉全系列的译法，并把仍在翻的 job 重新指向新译法 |
| `glossary_lookup` | 查字典：给 `text` 返回该段文字应使用的译名；不给则返回全表（前 300 条）。每块只下发**本块涉及**的术语切片，其余按需查询 |

所有工具在 job 不存在时返回 `{"ok": false, "error": "job not found: ..."}`，不会抛异常。

## 跨书术语表

`MCP_TRANSLATE_HOME` 根目录下的 `glossary.json` 是**整台机器共用的一份**，与"每本书一份 job 术语表"并存：

```json
{"terms": {"Arron": "亚伦", "Rachel": "瑞秋"}, "updated_at": "2026-12-23T00:16:00"}
```

- **优先级最高**：`open_job` 拿到的术语表是「别的 job 的表 → 你这次传入的表 → 全局表」，全局表最后覆盖，所以第二集即使自己把 `Arron` 写成"阿伦"，服务端也会改回"亚伦"，并在回执的 `glossary_overridden_by_global` 里点名（`{"term":"Arron","asked":"阿伦","using":"亚伦"}`）。
- **续跑也吃新值**：`_resume_job` 每次续用 job 都会重叠全局表，改完字典不用重开任务。
- **不允许各本自说自话**：`add_glossary` 遇到与全局表不同的译法直接拒绝，回执给 `using`；要改就 `remember_glossary(overrides={...})`。
- **但同一个词在另一本书里可以另有所指**：`add_glossary(job_id, {"Ram": "公羊"}, job_only=True)` 只在本 job 遮蔽系列默认值——书内以本地译法为准（第一集是皮卡，第二集是公羊），别的书照旧 `Ram → 拉姆`。遮蔽属于单本状态，不会被 `_promote_learned` 写进 `glossary.json`，`remember_glossary` 也跳过它；续跑（resume）同样不会把它抹回去。
- **一致性没有等级之分**：人名、地名、品牌、型号、设备编号，一视同仁，一本书里一个译法。便宜的是**失败路径**而不是规则本身——见下面第 5 条的三级代修：缺一处词不再让模型重写整块近万字符。

**这张表不需要人填。** 服务端自己从译文里认人：中文译名出现的次数与源文原名出现的次数相等，所以收到第一块译文后就能把 `Marlow` 对应到"马洛"并记账（见下）。书翻完导出时，`_promote_learned` 再把这本书用稳了的人名并进 `glossary.json`（回执里 `glossary_promoted` 逐条列出被学到的名字），下一卷开书就自动继承。与已有条目冲突、或在本书里漂移过的名字不会晋升，留给 `remember_glossary(overrides={...})` 处理——自动晋升永远覆盖不了已经谈定的译法。

## 长篇小说里的人名/地名一致性

六个机制，全部在服务端：

1. **`open_job` 挖名字** —— 拉丁文取大写词与两词短语，中日韩按「姓氏 + 1~2 字」取 2/3 字串；再用出现次数、停用词表、"必须出现过句中出现"三重过滤，返回 `name_candidates`（含 `count`、`first_chunk`、`in_glossary`）。这份清单只是告诉模型"这些是专名"，不需要任何人填表。
2. **`deliver` 从译文里认译名** —— 一块译文交上来，服务端数：源文里某个名字出现 N 次，译文里哪个 2~6 字中文串正好出现 N 次（同长度嵌套取最长：温特斯 胜过 温特；仍有多个就按首次出现位置区分，差距不够大就等下一块），记进 job 术语表。零模型 token、零人工。
3. **信任分级** —— 刚认下的译名只是 `learned`：别处若换说法只报 warn，不拦块；等第二块独立用同一个译法，升级为 `confirmed`，之后才按 error 拦。避免一次误认把整本书带偏。
4. **`next_chunk` 跨块衔接** —— `prev_tail`（上一块原文末 200 字）、`prev_translation_tail`（上一块译文末 200 字）、`prev_status`。块首的代词、省略主语不再丢失指代对象。
5. **三级代修，先修再打回** —— error 级 `glossary_miss` 先过 `_repair_misses`：① 译文里还留着拉丁原名（`Ford`、`Ram 1500`）就按词边界就地换成译法，URL 与路径片段不动；② 本块用了另一种中文写法（`Mira` 写成 `米娜`），用"一个 2~6 字中文字串的出现次数恰好等于源文里该名字的次数"定位别名，整块换成规范译法，并把别名记进 `glossary_aliases`，后面各块直接改；③ 两层都没把握才拒收：被拒的译文不落盘，回执里的 `fix` 指明该改哪一段，同一块可以再交一次。`patch_chunk` 仍是**已接收**块的定点修补工具（改一段，不重写整块）。回执用 `repaired` 列出改了什么，记录里留档，导出头部统计"服务端自动代修 N 处"。两条护栏：① 别名只在代修后的这一块**被接收**时才记入，QC 仍不过的整块作废，不能让它顺手教坏这本书；② 候选串若已是别的术语的规范译法，一律不当别名用（否则一次次数巧合会把某个角色从书里删掉）。只出现在长词条内部的名字（`Ram` 之于 `Ram 1500`）归长词条管，不单独报缺。译名判定按**整词**而不是子串：`米娜莉` 里的 `米娜` 不算 `米娜`，通篇写 `杰克逊` 冒充不了 `杰克`——字典就是分词器，被更长译法覆盖的那些出现不计入，而 `米娜说` 这种正常黏连仍然计数。修补替换同理：只改不在更长名字里的那些出现，`米娜莉` 保持原样。
6. **`submit_translation` 逐块 QC + `check_consistency` 跨块审计** —— `glossary_miss` 把"该译名缺失或换了个说法"判成 error 级（soft 术语判 warn），把该块留在队首；跨块审计遍历每个含该术语的块，用 `submitted_before_term_existed` 标出"提交时间早于术语加入时间"的那些。

术语表以源文写法为键，所以别名（`Arron`、`Ron`）要各写一条、指向同一译法。

## 帧协议

`next_chunk` 每轮发一个“数据包”：帧头 + 负载。

```json
"frame": {
  "job_id": "b66e6d4069", "seq": 12, "total": 51,
  "source_sha": "554a4c8e1e3a", "prev_source_sha": "0f9c…",
  "para_count": 6, "chars": 3812,
  "target_lang": "zh-CN", "glossary_rev": 3
}
```

- `source_sha` 把负载绑定到这一块：拿第 8 块的译文提交到第 7 块，会被 `wrong_slot` 拒绝，且**不写任何状态**。
- `prev_source_sha` 让每帧指向前一帧。用过期状态拼出来的帧会被判 `broken_chain`，而不是让整本书默默错位一段。
- `glossary_rev` 告诉你术语表在这个帧生成之后有没有变过。
- 入库的负载带 `text_sha`；`job_status.integrity` 与 `export_job` 会重新哈希每条记录，报出手工改过或被截断的槽位，而不是盲信文件。
- `job_status.holes` / `export_job.holes` 把未提交与延后的块压成区间（`7-9, 20-21`）。

和真实的数据包流一样：帧头负责寻址、负载负责内容、逐帧 ACK/NACK、组装时校验。`submit_frames` 支持一次带多帧，适合批量推进整本书。

## 确定性 QC（submit_translation 时执行）

| 检查 | 级别 | 说明 |
| --- | --- | --- |
| `para_mismatch` | error | 段落数与源文不一致（段间用空行分隔） |
| `para_separator` | warn | 段间只用了单换行，不影响放行 |
| `extra_blank_line` | warn | 译文里有多余空段 |
| `suspect_untranslated` | warn | 译文里落在目标书写系统之外的字符过多（漏翻/回吐原文） |
| `glossary_miss` | error | 术语表命中源文但译文缺该译法；拉丁术语按词边界匹配，`AI` 不会误命中 `MAIL` |
| `length_ratio` | warn | 非空白字符长度比越界，阈值按「源书写系统 → 目标书写系统」取 |

QC 只看书写系统，不看具体语种，所以任意方向都成立：

| 方向 | 非空白字符比窗口 |
| --- | --- |
| 拉丁/西里尔/阿拉伯 → 中日韩 | 0.20 – 0.80（译入 CJK 显著变短） |
| 中日韩 → 拉丁 | 1.40 – 4.50（译出 CJK 显著变长） |
| 中日韩 → 中日韩 | 0.50 – 1.80 |
| 同书写系统（如 en→de、ru→uk） | 0.60 – 1.80（拉丁）/ 0.50 – 1.80（其他） |
| 未登记的语言代码 | 0.20 – 3.00（宽松兜底） |

支持的语言代码见 `server.py` 里的 `_LANG_SCRIPTS`（zh/yue/ja/ko、en/fr/de/es/pt/it/nl/pl/tr/vi/id…、ru/uk/bg、ar/fa/ur、he、el、th、hi/mr/ne）。要加新语言，往这张表补一行即可。

error 级 findings **不落盘**：被拒的译文直接丢掉（只把 kinds、字数、sha 和开头 80 字记进 `rejects` 留作取证），所以该块仍是"没交"，票也仍然有效——按 findings 改好后用同一张票再 `deliver` 一次即可。同一块连续 3 次被拒会被 deferred（让位给后续块，避免死锁），`job_status.deferred` 会列出它、导出里算作缺口，`retry_deferred` 可以把它放回队列。

槽位有三条规矩，是因为真有一本书把它们全踩了：

- **槽位里只放通过 QC 的译文**——导出不可能把一次被拒的尝试当成正文印出来；
- **已接收的块对 `deliver` 是终局**——同一张票再交一次只会回 `already_accepted`，不会覆盖；唯一能改已接收文本的是 `patch_chunk`，而它自己改到 QC 不过时会拒绝写入并保留原文；
- **交上来的其实是别的块的译文时会当场拒绝**（`wrong_span`）：票要校验，正文也要看——与某个已接收块有 ≥50% 的字符 6-gram 重合，说明这一块是照着那段原文译的，那本书第 3 块塞进第 4 块的内容就是这么来的。

`job_status.finished` 表示队列已空；`clean` 表示队列已空、没有任何 QC 未过块、也没有缺口。

## 存储

状态目录跟着平台走：Windows 在 `%LOCALAPPDATA%\mcp-translate\jobs`，macOS 在 `~/Library/Application Support/mcp-translate/jobs`，Linux 在 `$XDG_DATA_HOME/mcp-translate/jobs`（即 `~/.local/share`），每 job 一个纯 JSON（故意如此，便于直接打开调试）。导出默认落在**当前系统真正用的那个「文档」目录**下的 `Translations`：Windows 读 shell 的已知文件夹（文档被重定向到 `E:\My Documents` 也跟着走），macOS 用 `~/Documents`，Linux 先读 `user-dirs.dirs` 里的 `XDG_DOCUMENTS_DIR`（所以中文桌面会落到 `~/文档`，而不是一个硬编码的英文名），没有就退到 `~/Documents`、再退到 `~`。跑完的书一次写两份：`{job}-export.md`（带质检头）和 `{job}-export.txt`（纯译文）。导出结果里带 `paths` 和一句可直接复述的 `message`，收尾那次工具回执也会把地址带回去——地址是回答的一部分，不需要用户自己去翻目录。位置可用 `MCP_TRANSLATE_EXPORTS` 覆盖；状态根目录用 `MCP_TRANSLATE_HOME`。

## 安装

需要 Python 3.10+ 和 MCP Python SDK（`mcp` 1.x 与 2.x 都兼容）。

```bash
pip install -e .        # 或：uv sync / pip install "mcp>=1.2.0"
```

不装包也可以，直接用 `python server.py` 起 stdio server（需自行装好 `mcp`）。

## 接入 Cherry Studio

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

## 程序驱动循环（推荐）

聊天助手型客户端没有自主循环，让它自己记索引、拼帧头，注意力一散就错位。所以机械活全部收进服务端：

```
pull_chunk()                 ← 程序决定翻哪块，给一张票 + 一句 next
（模型只翻译这一段）
deliver(ticket, 译文)         ← 程序清洗 + QC + 决定下一步
   ├─ accepted:true  → 回执里已经是下一张票 + 它的原文 + 新的 next
   ├─ accepted:false → fix 说清哪段哪词不对；被拒的译文不落盘，票仍有效，改完整块再交一次
   ├─ already_accepted → 这块早就收了，deliver 不改写；要改一段用 patch_chunk
   └─ finished:true  → 成品已自动落盘，回执带 export.path
```

模型要记的东西为零：`job_id` 可以省略（`pull_chunk` 取最新未完成 job，`deliver` 靠票自证身份），索引、校验和、链、重试计数、延后、导出全由程序算。提示词因此只剩两行。

## 翻译助手提示词（贴进 system prompt）

```
你是翻译。任务状态全由 MCP 保管，你不需要记任何编号。

新书：open_job(title=书名, source_path=文件路径, target_lang="zh-CN")
接着翻：pull_chunk()

之后反复：把返回的 source 译成中文 → deliver(ticket=上一步返回的 ticket, text=译文)。
回执带 paused:true 时，只回一句「继续」，不要再调用工具。
收到 finished: true 时，把回执里 export.message 的成品地址原样告诉用户。
换书：use_job(书名)。
不要解释，不要写脚本。
```

提示词里**没有任何 job 编号**：哪本书"当前"由磁盘上的 `current.json` 指针决定（`open_job`/`use_job` 写它），新会话一进来 `pull_chunk()` 就知道该翻哪本。

## 上下文设置：把客户端上下文关到最小（强烈建议）

**翻译的一致性靠 MCP 的术语表解决，不靠聊天上下文。** 这个 server 把模型需要的一切都随回执下发——本块原文、段数、本块涉及的术语切片、尚无译名的专名、票、进度——模型不必记住任何东西，也不必看见前面译过什么。

**服务端主动屏蔽已翻内容。** `context_mode="lean"`（默认）下，`_seal()` 会把回执里一切"由已翻内容派生"的字段全部删掉：`summary`（前两块译文首句）、`prev_translation_tail`（上一块译文尾部）、`prev_tail`/`next_prev_tail`（上一块原文尾部）。回执里只剩**还要翻的那一块原文**、它需要的术语切片、进度和控制字段。模型看不到自己刚写完的段落，也就不会被自己的行文带着走、不会开始复读。`full` 模式保留这些衔接字段，供需要跨块指代连贯的客户端显式开启。

客户端那条 assistant 消息里**已经存在**的历史，服务端删不掉（那不是它的记忆），只能保证不再重复往回灌。所以屏蔽 + 关小客户端上下文要一起用：

```json
"contextSettings": {
  "enabled": true,
  "truncateThreshold": 50000,
  "maxMessages": 1,
  "compress": { "enabled": false, "thresholdPercent": 80 }
}
```

再把任务的 `pause_every` 设成 4–8 块。服务端每交付 N 块就返回 `paused: true`，用户回一句「继续」即开新一轮；客户端按上面的设置只带这一句，前面整段历史被丢弃。

**为什么必须这样做。** 上下文一长，模型要同时干四件事：读历史、猜接续、记住前文的译法、还要翻译。注意力被摊薄，长文翻译最先垮的就是这个。具体表现为：称谓和属格漂移、句尾突然换语气、段落被合并或整段漏掉、输出里混进原文摘抄；极端时会陷入重复生成——实测见过模型连续写十几行「Producing output. … I need to break this loop.」，既没翻译也没调工具，整轮白烧。

一致性本该是术语表的硬约束。一旦交给模型的"记忆"来维持，出错概率就随文本长度上升，和模型多大没有关系。**一句话：一致性交给程序，注意力留给翻译本身。**

> 技术原因：Cherry Studio 把一轮工具循环的全部往返存在**一条** assistant 消息里（实测单条 741 KB）。按消息裁剪的设置只能在轮与轮之间生效，同一轮内历史只增不减——所以换轮这件事必须由服务端的 `pause_every` 来做。

## 开发

```bash
python smoke_test.py   # 端到端：stdio 握手 + 主流程 + 84 条回归（R1–R84）
```

文件：`server.py`（MCP server）、`smoke_test.py`、`pyproject.toml`、`LICENSE`、`readme.md`（英文）。

## 安全边界

`source_path` / `export_job(out_path)` 接受任意本机路径，读写均在当前用户权限内、无沙箱。这份 server 面向本机自用，不要直接暴露给不受信任的客户端。

## 第三方代码与许可

本仓库自身以 MIT 发布（见 `LICENSE`）。它站在别人的东西上，这里如实写清楚谁的东西、用在哪、什么许可。

| 来源 | 许可 | 用在哪里 |
|---|---|---|
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)（`mcp` 包，© Anthropic, PBC） | MIT | 运行时依赖。server 骨架由它的 `MCPServer`（`FastMCP`）、`@mcp.tool()` 装饰器、stdio 传输提供 |
| Cherry Studio | 未使用其代码 | 只作为客户端：翻译循环跑在它里面，MCP server 通过它的配置库挂载；README「上下文设置」一节的字段名来自其界面与文档 |

没有做的事，也一并写明：没有把上述项目的源文件 vendor 进 `server.py`；没有复制任何 GPL / AGPL 项目的代码；`server.py` 与 `smoke_test.py` 里的切块、QC、状态机、票据协议都是本仓库自己的实现。

以后若引入任何一段抄来的实现（哪怕只有十几行），规则是：代码处留一行出处注释，本表加一行「文件:行 → 来源 URL → 许可」，并把该许可原文放进 `licenses/`。MIT 只要求保留版权声明与许可文本——作为依赖使用者我们本不额外承担，但一旦真的拷了 SDK 的代码进来，那行版权声明就必须跟着保留。

## Roadmap

- 术语表导入（tmx）、XLIFF 导出
- 常驻 `bible` 字段（人物卡/语气规则，每轮注入）
- 可选的并发 job 锁
