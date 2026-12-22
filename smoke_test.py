# -*- coding: utf-8 -*-
"""mcp-translate 冒烟测试：走完整 MCP 流程。

initialize → tools/list → open_job → next_chunk →
submit_translation(坏文本应报 error) → submit(好文本应 ok) →
open_job 同名续翻(断点恢复) → 循环提交剩余块 → job_status → export_job。
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HOME = Path(__file__).resolve().parent
TMP = tempfile.mkdtemp(prefix="mcp-translate-test-")
SERVER = HOME / "server.py"

SRC = ("The Wall had stood for three hundred years, and no one remembered who had built it. "
       "Merchants paid its toll, soldiers slept in its shadow, and children played at its gate.\n\n"
       "On the morning of the fall, the wind carried the smell of smoke from the east, and the "
       "herald of the Wall slipped through the gate with news nobody wanted.\n\n"
       "By nightfall the refugees reached the river, and the Wall behind them stood silent for "
       "the first time in living memory.")

BAD = "长城已立了三百年，没人记得是谁建造的。商人交过路费，士兵守门，孩子们在石头影子里玩耍。"

ZH = [
    "城墙已立了三百年，没人记得是谁建造的。商人按例交过路费，士兵在影子里守夜，孩子们在门前玩耍。",
    "fall 的清晨，风从东边带来烟味，城墙的传令兵溜过城门，带着没人想听的消息。",
    "入夜时难民抵达河边，身后的城墙在有生之年第一次沉默了。",
]

FAIL = ["r1", "r2"]


def call(method, params=None):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


def main():
    src = Path(TMP) / "src.md"
    src.write_text(SRC + "\n\n" + SRC, encoding="utf-8")

    # Isolate server state (jobs dir) from the user's real %LOCALAPPDATA% storage.
    env = {**os.environ, "MCP_TRANSLATE_HOME": str(Path(TMP) / "state")}
    proc = subprocess.Popen(
        [sys.executable, str(SERVER)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", bufsize=1, env=env,
    )

    def send(obj):
        proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def recv():
        line = proc.stdout.readline()
        if not line:
            err = proc.stderr.read()
            raise SystemExit(f"server died:\n{err}")
        return json.loads(line)

    send(call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                             "clientInfo": {"name": "smoke", "version": "0"}}))
    r = recv()
    assert r["result"]["serverInfo"]["name"] == "mcp-translate", r
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    send(call("tools/list"))
    names = {t["name"] for t in recv()["result"]["tools"]}
    assert {"open_job", "next_chunk", "submit_translation", "job_status",
            "export_job", "add_glossary"} <= names, names
    print("PASS tools/list:", sorted(names))

    def tool(name, args):
        send(call("tools/call", {"name": name, "arguments": args}))
        r = recv()
        if "error" in r:
            raise SystemExit(f"{name} error: {r['error']}")
        res = r["result"]
        if res.get("isError"):
            raise SystemExit(f"{name} tool error: {res}")
        return json.loads(res["content"][0]["text"])

    job = tool("open_job", {"title": "smoke", "source_path": str(src),
                            "glossary": {"the Wall": "城墙"},
                            "chunk_chars": 400})
    assert job["ok"] and job["chunks_total"] >= 2, job
    jid = job["job_id"]

    c0 = tool("next_chunk", {"job_id": jid})
    assert c0["index"] == 0 and c0["source"], c0

    bad = tool("submit_translation", {"job_id": jid, "chunk_index": 0,
                                      "text": "长城很长。" + "x" * 400})
    kinds = {f["kind"] for f in bad["findings"]}
    assert bad["status"] == "error" and "glossary_miss" in kinds, bad
    print("PASS bad submit:", bad["status"], sorted(kinds))

    good = tool("submit_translation", {"job_id": jid, "chunk_index": 0,
                                       "text": "\n\n".join(ZH[:2])})
    assert good["status"] == "ok", good
    print("PASS good submit:", good["status"])

    again = tool("open_job", {"title": "smoke"})
    assert again["ok"] and again["resumed"] and again["next_index"] >= 1, again
    jid = again["job_id"]
    print("PASS resume:", again["resumed"], again["next_index"])

    while True:
        c = tool("next_chunk", {"job_id": jid})
        if c.get("finished"):
            break
        i = c["index"]
        k = c["para_count"]
        rot = ZH[i % 3:]
        text = "\n\n".join((rot * k)[:k])
        res = tool("submit_translation", {"job_id": jid, "chunk_index": i,
                                          "text": text})
        assert res["status"] in ("ok", "warn"), res
        print(f"PASS chunk {i}: {res['status']}")

    st = tool("job_status", {"job_id": jid})
    assert st["finished"] and st["done"] == st["total"], st
    print("PASS job_status:", st["done"], "/", st["total"])

    out = tool("export_job", {"job_id": jid, "out_path": str(Path(TMP) / "out.md")})
    assert out["ok"], out
    body = Path(TMP, "out.md").read_text(encoding="utf-8")
    assert "城墙" in body and body.count("\n\n") >= 3, body[:300]
    print("PASS export:", len(body), "chars")

    proc.terminate()
    print("SMOKE PASS")


if __name__ == "__main__":
    main()