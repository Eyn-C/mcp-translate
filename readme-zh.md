# mcp-translate

[English](readme.md) · **简体中文**

分段翻译状态机 MCP server。针对"超长文本翻译越翻越差"的问题：把状态从对话上下文里搬出来，模型每轮只看一块。

不绑定语言方向：源语言自动识别书写系统，目标语言用 `target_lang` 指定（`zh-CN`、`en`、`ja`、`ko`、`ru`、`ar`、`fr`、`th`…），中英、日英、中日、俄英、阿法之间都走同一套流程。

## 为什么是这个形态

长会话翻译会退化：上下文被历史译文稀释、模型模仿最近的文本模式、压缩/截断丢掉风格约束。本 server 的设计：

- **状态服务端化**：切块、术语表、滚动摘要、一致性校验、进度全部由 server 确定性执行（正则 + 段落统计，不花模型 tokens）。
- **上下文恒定且有衔接**：模型每轮只拿到「一块原文 + 上一块原文尾部 + 上一块译文尾部 + 目标语言 + 术语表 + 前文摘要」，对话再长也不膨胀，同时块首的代词仍有指代对象。
- **跨会话续翻**：job 状态落盘 JSON，新会话凭 `job_id` 或 `list_jobs` 恢复，治"新会话失忆"。
- **零 LLM 配置**：server 不碰任何模型 endpoint；代理（如 Cherry Studio 里的模型）自己就是翻译引擎。

## 工具

| 工具 | 作用 |
| --- | --- |
| `open_job` | 开一个翻译 job：服务端按段落边界切块（默认 `chunk_chars=4000`），并返回**挖掘出的人名/地名候选**，便于在第 0 块之前就把术语表填好；同名**未完成** job 自动续用并合并新传入的术语表，已完成的不复用 |
| `next_chunk` | 取当前待翻块（原文 + 段落数 + 目标语言 + `chunk_sha` 指纹 + 原文开头 + 术语表 + 前文滚动摘要 + 上一块原文尾部/译文尾部/状态 + 延后块列表 + 上次未过的 findings） |
| `submit_translation` | 提交单帧译文。`chunk_index=-1` 表示“当前待翻块”；把 `next_chunk` 给的整个 `frame` 传回来，`job_id`、`seq`、`source_sha`、`prev_source_sha` 会在**写入前**全部校验（`wrong_job` / `wrong_slot` / `broken_chain`），译文不可能落到别的块槽位。服务端跑确定性 QC，并以 `text_sha` 校验和入库 |
| `submit_frames` | 批量提交多帧（允许乱序），每帧单独 ACK/NACK，坏帧不影响好帧 |
| `job_status` | 进度、缺失块、逐块 QC 状态、deferred 块、未验证块、一致性摘要 |
| `list_jobs` | 列出所有 job（id/标题/进度），新会话不必记得 job_id |
| `check_consistency` | 跨块审计每个术语：列出源文含该词、但译文用了别的译法的块（含"术语是后补的、前面块早于它"的情况） |
| `export_job` | 导出成品（md/txt），并报告缺失块、QC 未过块与术语漂移 |
| `add_glossary` | 中途补术语 |

所有工具在 job 不存在时返回 `{"ok": false, "error": "job not found: ..."}`，不会抛异常。

## 长篇小说里的人名/地名一致性

四个机制，全部在服务端：

1. **`open_job` 挖名字** —— 拉丁文取大写词与两词短语，中日韩按「姓氏 + 1~2 字」取 2/3 字串；再用出现次数、停用词表、"必须出现过句中出现"三重过滤，返回 `name_candidates`（含 `count`、`first_chunk`、`in_glossary`）。开工前把高频项写进 `glossary`，第一次出现就不是猜的。
2. **`next_chunk` 跨块衔接** —— `prev_tail`（上一块原文末 200 字）、`prev_translation_tail`（上一块译文末 200 字）、`prev_status`。块首的代词、省略主语不再丢失指代对象。
3. **`submit_translation` 逐块 QC** —— `glossary_miss` 会把"该译名缺失或换了个说法"判成 error 级，把该块留在队首。
4. **`check_consistency` 跨块审计**（`job_status` 给摘要，`export_job` 自动附带）—— 逐块 QC 只看得见当前块，中途补的术语管不到前面的块。这个检查会遍历每个含该术语的块，列出译法不一致的块，并用 `submitted_before_term_existed` 标出"提交时间早于术语加入时间"的那些。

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

error 级 findings 会让该块留在队首，按 findings 改完重提交同一块即可。同一块连续 3 次仍为 error 时会被 deferred（让位给后续块，避免死锁），`job_status` 的 `deferred` 字段会列出它，随时可重提交重试。

`job_status.finished` 表示队列已空；`clean` 表示队列已空且没有任何 QC 未过块。

## 存储

`%LOCALAPPDATA%\mcp-translate\jobs\` 下每 job 一个 JSON（故意用纯 JSON，便于直接打开调试）；导出默认落在 `%LOCALAPPDATA%\mcp-translate\exports\`。根目录可用环境变量 `MCP_TRANSLATE_HOME` 覆盖。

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
      "args": ["G:\\Cherry Studio\\aiWorkspace\\mcp-translate\\server.py"],
      "env": {},
      "disabled": false,
      "autoApprove": ["open_job", "next_chunk", "job_status", "list_jobs"]
    }
  }
}
```

## 翻译助手提示词（贴进 agent system prompt）

```
你是分段翻译助手。工作流：
1. open_job(title, source_text 或 source_path, target_lang, glossary 可选)
2. 先把 name_candidates 里反复出现的名字用 add_glossary 补进术语表，再开始翻第 0 块
3. 循环：next_chunk(job_id) → 不要猜索引，也不要复用上一轮的帧：
   只翻译返回的那一块（段落数必须等于 para_count，段间用空行；译成 target_lang；
   遵守 glossary、summary 与 prev_tail 的衔接）
   → submit_translation(job_id, frame=<next_chunk 给的 frame>, text=译文)
   （想一次交多块：submit_frames(job_id, frames=[{frame, text}, ...])）
4. submit_translation 返回 error 级 findings 时，按 findings 修改后重提交同一块
5. 导出前跑一次 check_consistency，把 drift_chunks 里的块重提交
6. next_chunk 返回 finished 后调用 export_job 出成品
每轮只处理一块，不要整篇连翻。
```

## 开发

```bash
python smoke_test.py   # 端到端：stdio 握手 + 主流程 + 31 条回归（R1–R31）
```

文件：`server.py`（MCP server）、`smoke_test.py`、`pyproject.toml`、`LICENSE`、`readme.md`（英文）。

## 安全边界

`source_path` / `export_job(out_path)` 接受任意本机路径，读写均在当前用户权限内、无沙箱。这份 server 面向本机自用，不要直接暴露给不受信任的客户端。

## Roadmap

- 术语表导入（tmx）、XLIFF 导出
- 常驻 `bible` 字段（人物卡/语气规则，每轮注入）
- 可选的并发 job 锁
