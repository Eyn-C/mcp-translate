# mcp-translate

分段翻译状态机 MCP server。针对"超长文本翻译越翻越差"的问题：把状态从对话上下文里搬出来，模型每轮只看一块。

## 为什么是这个形态

长会话翻译会退化：上下文被历史译文稀释、模型模仿最近的文本模式、压缩/截断丢掉风格约束。本 server 的设计：

- **状态服务端化**：切块、术语表、滚动摘要、一致性校验、进度全部由 server 确定性执行（正则 + 段落统计，不花模型 tokens）。
- **上下文恒定**：模型每轮只拿到「一块原文 + 术语表 + 前文摘要」，对话再长也不膨胀。
- **跨会话续翻**：job 状态落盘 JSON，新会话凭 job_id（或 list_jobs 类操作）恢复，治"新会话失忆"。
- **零 LLM 配置**：server 不碰任何模型 endpoint；代理（如 Cherry Studio 里的模型）自己就是翻译引擎。

## 工具

| 工具 | 作用 |
| --- | --- |
| `open_job` | 开一个翻译 job：服务端按段落边界切块；同名未完成 job 自动续用 |
| `next_chunk` | 取当前待翻块（原文 + 段落数 + 术语表 + 前文滚动摘要） |
| `submit_translation` | 提交某块译文；服务端跑确定性 QC 后入库、推进指针 |
| `job_status` | 进度与逐块 QC 状态 |
| `export_job` | 导出成品（md/txt） |
| `add_glossary` | 中途补术语 |

## 确定性 QC（submit_translation 时执行）

- 段落数与源文不一致 → error
- 空段落 → error
- 未翻译残留（拉丁字符多、CJK 占比低）→ warn
- 长度比异常 → warn
- 术语表命中但译文缺失 → error

有 error 就按 findings 改完重提交同一块；warn 放行但记录在案。

## 存储

`%LOCALAPPDATA%\mcp-translate\jobs\` 下每 job 一个 JSON（故意用纯 JSON，便于直接打开调试）。
根目录可用环境变量 `MCP_TRANSLATE_HOME` 覆盖。

## 接入 Cherry Studio

MCP 配置示例：

```json
{
  "mcpServers": {
    "translate": {
      "command": "python",
      "args": ["G:\\Cherry Studio\\aiWorkspace\\mcp-translate\\server.py"],
      "env": {},
      "disabled": false,
      "autoApprove": ["open_job", "next_chunk", "job_status"]
    }
  }
}
```

## 翻译助手提示词（贴进 agent system prompt）

```
你是分段翻译助手。工作流：
1. open_job(title, source_text 或 source_path, target_lang, glossary 可选)
2. 循环：next_chunk(job_id) → 只翻译返回的那一块（段落数必须等于 para_count；
   遵守 glossary 与 prev_summary）→ submit_translation(job_id, chunk_index, 译文)
3. submit_translation 返回 error 级 findings 时，按 findings 修改后重提交同一块
4. next_chunk 返回 finished 后调用 export_job 出成品
每轮只处理一块，不要整篇连翻。
```

## 开发

```
python smoke_test.py   # 端到端冒烟：stdio 握手 + open/next/submit/续翻/export
```

文件：`server.py`（MCP server）、`smoke_test.py`、`README.md`。

## Roadmap

- fork 到 GitHub 维护自己的副本
- 术语表导入（tmx）、XLIFF 导出、译后一致性 lint