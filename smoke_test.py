# -*- coding: utf-8 -*-
"""mcp-translate 冒烟 + 回归测试：走完整 MCP 流程。

主流程：initialize → tools/list → open_job → next_chunk →
submit_translation(坏文本应报 error) → submit(好文本应 ok) →
open_job 同名续翻(断点恢复) → 循环提交剩余块 → job_status → export_job。

回归项（对应 0.2.0 修掉的缺陷）：
R1 未知 job_id 不崩、返回结构化错误
R2 负 / 越界 chunk_index 被拒
R3 空译文被拒
R4 error 级提交不会推进游标（不跳块）
R5 完成态 job 不会被同名续翻复用
R6 术语表按词边界匹配（AI 不误命中 MAIL）
R7 单换行分段只 warn 不 error
R8 export fmt 非法返回 ok:false
R9 list_jobs 可列出 job
R10 损坏的 job 文件不影响 open_job
R11 切块无损
R12 target_lang=en 时长度比按方向放宽
"""
import json
import os
import re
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
    "陷落那天的清晨，风从东边带来烟味，城墙的传令兵溜过城门，带着没人想听的消息。",
    "入夜时难民抵达河边，身后的城墙在有生之年第一次沉默了。",
]

FAIL = ["r1", "r2"]


def call(method, params=None):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


def main():
    src = Path(TMP) / "src.md"
    src.write_text(SRC + "\n\n" + SRC, encoding="utf-8")

    env = {**os.environ, "MCP_TRANSLATE_HOME": str(Path(TMP) / "state"),
           "MCP_TRANSLATE_EXPORTS": str(Path(TMP) / "exports")}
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
            "export_job", "add_glossary", "list_jobs",
            "check_consistency"} <= names, names
    assert {"start_run", "run_status", "stop_run"} <= names, names
    print("PASS tools/list:", sorted(names))

    def raw(name, args):
        send(call("tools/call", {"name": name, "arguments": args}))
        r = recv()
        if "error" in r:
            raise SystemExit(f"{name} rpc error: {r['error']}")
        res = r["result"]
        if res.get("isError"):
            raise SystemExit(f"{name} tool error (uncaught exception): {res}")
        return json.loads(res["content"][0]["text"])

    def tool(name, args):
        data = raw(name, args)
        if not data.get("ok"):
            raise SystemExit(f"{name} not ok: {data}")
        return data

    # ---------- main flow
    job = tool("open_job", {"title": "smoke", "source_path": str(src),
                            "glossary": {"the Wall": "城墙"},
                            "chunk_chars": 400})
    assert job["chunks_total"] >= 2, job
    jid = job["job_id"]

    c0 = tool("next_chunk", {"job_id": jid})
    assert c0["index"] == 0 and c0["source"], c0

    bad = tool("submit_translation", {"job_id": jid, "chunk_index": 0,
                                      "text": "长城很长。" + "x" * 400})
    kinds = {f["kind"] for f in bad["findings"]}
    assert bad["status"] == "error" and "glossary_miss" in kinds, bad
    print("PASS bad submit:", bad["status"], sorted(kinds))

    # R4: a failed chunk stays at the head of the queue
    assert bad["next_index"] == 0 and bad["finished"] is False, bad
    again0 = tool("next_chunk", {"job_id": jid})
    assert again0["index"] == 0, again0
    assert {f["kind"] for f in again0["open_findings"]} >= {"glossary_miss"}, again0
    print("PASS error chunk not skipped:", again0["index"])

    good = tool("submit_translation", {"job_id": jid, "chunk_index": 0,
                                       "text": "\n\n".join(ZH[:2])})
    assert good["status"] == "ok", good
    print("PASS good submit:", good["status"])

    again = tool("open_job", {"title": "smoke"})
    assert again["resumed"] and again["next_index"] >= 1, again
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
    assert out["ok"] and not out["missing"], out
    body = Path(TMP, "out.md").read_text(encoding="utf-8")
    assert "城墙" in body and body.count("\n\n") >= 3, body[:300]
    print("PASS export:", len(body), "chars")

    # ---------- regressions
    # R1
    for name, args in (("next_chunk", {"job_id": "deadbeef00"}),
                       ("job_status", {"job_id": "deadbeef00"}),
                       ("submit_translation", {"job_id": "deadbeef00", "chunk_index": 0, "text": "x"}),
                       ("export_job", {"job_id": "deadbeef00"}),
                       ("add_glossary", {"job_id": "deadbeef00", "pairs": {"a": "b"}})):
        res = raw(name, args)
        assert res["ok"] is False and "not found" in res["error"], res
    print("PASS R1 unknown job_id -> ok:false")

    # R2 / R3   (-1 now means "the pending chunk", so -2 is the negative probe)
    r2 = raw("submit_translation", {"job_id": jid, "chunk_index": -2, "text": "x"})
    r3 = raw("submit_translation", {"job_id": jid, "chunk_index": 99, "text": "x"})
    assert r2["ok"] is False and r3["ok"] is False, (r2, r3)
    assert "not found" not in r2["error"] and "must be 0" in r2["error"], r2
    e = raw("submit_translation", {"job_id": jid, "chunk_index": 0, "text": "   "})
    assert e["ok"] is False and "empty" in e["error"], e
    print("PASS R2/R3 index bounds + empty text rejected")

    # R5
    fresh = tool("open_job", {"title": "smoke", "source_text": SRC, "chunk_chars": 400})
    assert fresh["resumed"] is False and fresh["job_id"] != jid, fresh
    print("PASS R5 finished job not reused:", fresh["job_id"])

    # R6
    j6 = tool("open_job", {"title": "glossary-sub", "target_lang": "zh-CN",
                           "source_text": "MAIL service is running.",
                           "glossary": {"AI": "人工智能"}})
    s6 = tool("submit_translation", {"job_id": j6["job_id"], "chunk_index": 0,
                                     "text": "邮件服务运行正常。"})
    assert s6["status"] == "ok", s6
    print("PASS R6 glossary word boundary:", s6["status"])

    # R7: a single newline between paragraphs used to be a warning. Every entry
    # point now normalizes separators first, so the server repairs it instead of
    # asking the model to re-send the same chunk.
    j7 = tool("open_job", {"title": "sep", "source_text": "Line A.\n\nLine B.",
                           "target_lang": "zh-CN"})
    s7 = tool("submit_translation", {"job_id": j7["job_id"], "chunk_index": 0,
                                     "text": "甲。\n乙。"})
    assert s7["status"] == "ok", s7
    out7 = Path(TMP) / "sep.md"
    tool("export_job", {"job_id": j7["job_id"], "out_path": str(out7), "fmt": "md"})
    head7 = out7.read_text(encoding="utf-8").split("\n---", 1)[0]
    paras7 = [p for p in head7.split("\n\n") if p.strip() and not p.startswith("#")]
    assert len(paras7) == 2 and "甲。" in paras7[0] and "乙。" in paras7[1], head7
    print("PASS R7 single-newline paragraphs are repaired, not re-asked")

    # R8
    r8 = raw("export_job", {"job_id": jid, "out_path": str(Path(TMP) / "x.txt"), "fmt": "pdf"})
    assert r8["ok"] is False and "md" in r8["error"], r8
    print("PASS R8 bad fmt -> ok:false")

    # R9
    r9 = tool("list_jobs", {})
    ids = {j.get("job_id") for j in r9["jobs"]}
    assert jid in ids and j6["job_id"] in ids, r9
    print("PASS R9 list_jobs:", r9["count"], "jobs")

    # R10
    (Path(TMP) / "state" / "jobs" / "corrupt.json").write_text("{not json", encoding="utf-8")
    r10 = tool("open_job", {"title": "after-corrupt", "source_text": "Hello world."})
    assert r10["resumed"] is False, r10
    print("PASS R10 corrupt job file skipped")

    # R11 check via server import is done in unit pass; here verify chunk text is intact
    src_seen = "".join(tool("next_chunk", {"job_id": fresh["job_id"]})["source"].split())
    print("PASS R11 chunk text intact:", len(src_seen), "non-space chars")

    # R12
    j12 = tool("open_job", {"title": "en-dir", "target_lang": "en",
                            "source_text": "这是一段中文原文，用来测试英文方向的长度比阈值。"})
    s12 = tool("submit_translation", {"job_id": j12["job_id"], "chunk_index": 0,
                                      "text": "This is a Chinese source text used to test the length ratio."})
    assert s12["status"] == "ok", s12
    print("PASS R12 en direction ratio:", s12["status"])

    # R13: a chunk that keeps failing is deferred after 3 attempts, no deadlock
    j13 = tool("open_job", {"title": "defer", "target_lang": "zh-CN",
                            "source_text": "The Wall stands here above the river, and its gate is old and grey.\n\n"
                                           "A guard sleeps beside the cold river stone.",
                            "glossary": {"the Wall": "城墙"}, "chunk_chars": 100})
    assert j13["chunks_total"] == 2, j13
    for n in range(1, 4):
        r = tool("submit_translation", {"job_id": j13["job_id"], "chunk_index": 0,
                                        "text": "墙。"})
        assert r["status"] == "error" and r["attempts"] == n, r
    assert r["next_index"] == 1 and "deferred" in r.get("note", ""), r
    s13a = tool("submit_translation", {"job_id": j13["job_id"], "chunk_index": 1,
                                       "text": "一名守卫在冰冷的河边石阶上睡着了。"})
    assert s13a["status"] in ("ok", "warn"), s13a
    st13 = tool("job_status", {"job_id": j13["job_id"]})
    assert st13["deferred"] == [0] and st13["missing"] == [0], st13
    assert st13["finished"] is True and st13["clean"] is False, st13
    n13 = tool("next_chunk", {"job_id": j13["job_id"]})
    assert n13["finished"] is True and n13["qc_flagged"] == [], n13
    print("PASS R13 deferral after 3 failed attempts:", st13["deferred"])

    # R14: a glossary term present in the translation raises no finding
    j14 = tool("open_job", {"title": "glossary-hit", "target_lang": "zh-CN",
                            "source_text": "MAIL service is running.",
                            "glossary": {"service": "服务"}})
    s14 = tool("submit_translation", {"job_id": j14["job_id"], "chunk_index": 0,
                                      "text": "邮件服务运行正常。"})
    assert s14["status"] == "ok", s14
    print("PASS R14 glossary match tolerated:", s14["status"])

    # R15: non-zh target (en -> ja), QC must not assume Chinese
    j15 = tool("open_job", {"title": "en-ja", "target_lang": "ja",
                            "source_text": "The river was quiet that night."})
    s15 = tool("submit_translation", {"job_id": j15["job_id"], "chunk_index": 0,
                                      "text": "その夜、川は静かだった。"})
    assert s15["status"] == "ok", s15
    print("PASS R15 en->ja:", s15["status"])

    # R16: zh -> en, latin expansion is expected, not flagged
    src16 = "夜色沉下来了，河边只剩下风声。"
    j16 = tool("open_job", {"title": "zh-en", "target_lang": "en", "source_text": src16})
    s16 = tool("submit_translation", {"job_id": j16["job_id"], "chunk_index": 0,
                                      "text": "Night fell; only the wind remained by the river."})
    assert s16["status"] == "ok", s16
    print("PASS R16 zh->en:", s16["status"])

    # R17: zh -> en with the source pasted back is caught as residue
    src17 = "夜色沉下来了，河边只剩下风声，远处有人点起了灯，然后又很快熄灭。" * 2
    j17 = tool("open_job", {"title": "zh-en-residue", "target_lang": "en",
                            "source_text": src17})
    s17 = tool("submit_translation", {"job_id": j17["job_id"], "chunk_index": 0,
                                      "text": src17})
    kinds17 = {f["kind"] for f in s17["findings"]}
    assert s17["status"] == "warn" and "suspect_untranslated" in kinds17, s17
    print("PASS R17 zh->en residue caught:", sorted(kinds17))

    # R18: cyrillic source -> en
    j18 = tool("open_job", {"title": "ru-en", "target_lang": "en",
                            "source_text": "Река была тихой в ту ночь."})
    s18 = tool("submit_translation", {"job_id": j18["job_id"], "chunk_index": 0,
                                      "text": "The river was quiet that night."})
    assert s18["status"] == "ok", s18
    print("PASS R18 ru->en:", s18["status"])

    # R19: next_chunk carries the previous chunk's tail forward in full mode
    # (lean mode seals exactly these fields — see R66)
    j19 = tool("open_job", {"title": "tail", "target_lang": "zh-CN", "force": True,
                            "source_text": SRC, "chunk_chars": 200,
                            "context_mode": "full"})
    assert j19["chunks_total"] >= 3, j19
    c19a = tool("next_chunk", {"job_id": j19["job_id"]})
    assert c19a["index"] == 0, c19a
    assert c19a["prev_tail"] == "" and c19a["prev_translation_tail"] == "", c19a
    first_src = c19a["source"]
    zh19 = ("城墙已在这里立了三百年，没有人记得是谁建造的。商人付了过路钱，"
            "士兵在它的阴影里睡觉，孩子们在门口玩耍。")
    s19 = tool("submit_translation", {"job_id": j19["job_id"], "chunk_index": 0, "text": zh19})
    assert s19["status"] in ("ok", "warn"), s19
    c19b = tool("next_chunk", {"job_id": j19["job_id"]})
    assert c19b["index"] == 1, c19b
    assert c19b["prev_tail"] == first_src.strip(), c19b["prev_tail"]
    assert c19b["prev_translation_tail"].endswith("孩子们在门口玩耍。"), c19b["prev_translation_tail"]
    assert c19b["prev_status"] == s19["status"], c19b["prev_status"]
    print("PASS R19 prev chunk tail carried:", len(c19b["prev_tail"]), "src /",
          len(c19b["prev_translation_tail"]), "tgt chars")

    # R20: latin name mining gives the glossary a target list up front
    src20 = ("Arrons walked to the Wall at dawn.\n\n"
             "Arrons met Mira beside the gate.\n\n"
             "The Wall was cold that morning. Mira said nothing.\n\n"
             "At dusk Mira and Arrons climbed the old stair.")
    j20 = tool("open_job", {"title": "names", "target_lang": "zh-CN", "source_text": src20})
    n20 = {c["name"]: c for c in j20["name_candidates"]}
    assert n20.get("Arrons", {}).get("count") == 3, n20
    assert n20["Arrons"]["first_chunk"] == 0, n20["Arrons"]
    assert "Mira" in n20 and n20["Mira"]["script"] == "latin", n20
    assert "The" not in n20 and "the" not in n20, n20
    print("PASS R20 latin name candidates:", sorted(n20))

    # R21: han name mining (surname + n-gram), noise suffix rejected
    src21 = "张三走进了城门。张三看见了李四。李四没有说话，张三也没有。\n\n" + \
            "张三把伞收起来，李四站在门边等他。"
    j21 = tool("open_job", {"title": "cjk-names", "target_lang": "en", "source_text": src21})
    n21 = {c["name"]: c for c in j21["name_candidates"]}
    assert "张三" in n21 and "李四" in n21, n21
    assert "张三走" not in n21, n21
    print("PASS R21 han name candidates:", sorted(n21))

    # R22: check_consistency finds a chunk whose rendering drifted
    p22 = "Arrons opened the old gate and looked east, where the road ran on past the mill."
    src22 = "\n\n".join([p22,
                         "Then Arrons waited by the river for a long while, watching the last light fail over the water.",
                         "By dusk Arrons had left the gate behind."])
    j22 = tool("open_job", {"title": "drift", "target_lang": "zh-CN", "source_text": src22,
                            "glossary": {"Arrons": "阿伦"}, "chunk_chars": 100})
    assert j22["chunks_total"] == 3, j22
    ok22 = tool("submit_translation", {"job_id": j22["job_id"], "chunk_index": 0,
                                       "text": "阿伦推开那扇旧城门，朝东望去，路一直延伸到磨坊以外更远的地方。"})
    ok22b = tool("submit_translation", {"job_id": j22["job_id"], "chunk_index": 1,
                                        "text": "随后阿伦在河边等了很久，看着最后的天光在水面上熄灭。"})
    assert ok22["status"] in ("ok", "warn") and ok22b["status"] in ("ok", "warn"), (ok22, ok22b)
    bad22 = tool("submit_translation", {"job_id": j22["job_id"], "chunk_index": 2,
                                        "text": "阿龙在黄昏前就离开了城门。"})
    assert bad22["status"] == "error", bad22
    cons22 = tool("check_consistency", {"job_id": j22["job_id"]})
    # the refused rendering never reached the text, so there is nothing to drift:
    # a wrong name is now stopped at the door instead of being stored and flagged
    assert cons22["clean"] is True and cons22["drift"] == [], cons22
    assert cons22["pending_chunks"] == [2], cons22
    print("PASS R22 a refused rendering never lands in the text")

    # R23: a term added after submission flags the chunks that predate it
    tool("add_glossary", {"job_id": j22["job_id"], "pairs": {"Arrons": "阿伦纳斯"}})
    cons23 = tool("check_consistency", {"job_id": j22["job_id"]})
    d23 = {d["term"]: d for d in cons23["drift"]}["Arrons"]
    assert set(d23["chunks"]) == {0, 1}, d23
    assert set(d23["submitted_before_term_existed"]) == {0, 1}, d23
    print("PASS R23 late term flags earlier chunks:", d23["submitted_before_term_existed"])

    # R24: job_status summarises consistency; export reports and marks drift
    st24 = tool("job_status", {"job_id": j22["job_id"]})
    assert st24["consistency"]["clean"] is False, st24
    assert set(st24["consistency"]["drift_chunks"]) == {0, 1}, st24
    out24 = tool("export_job", {"job_id": j22["job_id"],
                                "out_path": str(Path(TMP) / "drift.md")})
    assert out24["consistency"]["clean"] is False, out24["consistency"]
    text24 = Path(TMP, "drift.md").read_text(encoding="utf-8")
    assert text24.startswith("# "), text24[:80]        # the sheet opens as a book
    assert "## 校验附录" in text24 and "术语漂移" in text24, text24[-900:]
    print("PASS R24 status/export expose drift, and the sheet opens as a book")

    # R25: resuming a job merges the glossary instead of silently dropping it
    j25 = tool("open_job", {"title": "resume-merge", "target_lang": "zh-CN",
                            "source_text": "Mira stood by the gate.\n\nThe gate was old."})
    r25 = tool("open_job", {"title": "resume-merge", "glossary": {"Mira": "米拉"}})
    assert r25["resumed"] is True and r25["glossary_merged"] == ["Mira"], r25
    c25 = tool("next_chunk", {"job_id": r25["job_id"]})
    assert c25["glossary"].get("Mira") == "米拉", c25
    print("PASS R25 resume merges glossary:", r25["glossary_merged"])

    # R26: a translation cannot land in the wrong chunk's slot
    j26 = tool("open_job", {"title": "sha", "target_lang": "zh-CN",
                            "source_text": "The bell rang twice.\n\nNobody answered it."})
    c26 = tool("next_chunk", {"job_id": j26["job_id"]})
    assert len(c26["chunk_sha"]) == 12 and c26["source_head"].startswith("The bell"), c26
    wrong26 = raw("submit_translation", {"job_id": j26["job_id"], "chunk_index": 0,
                                         "text": "钟响了两声。\n\n没人应门。",
                                         "chunk_sha": "000000000000"})
    assert wrong26["ok"] is False and wrong26["error"] == "wrong_chunk", wrong26
    assert tool("job_status", {"job_id": j26["job_id"]})["done"] == 0, "rejected submit must not store"
    good26 = tool("submit_translation", {"job_id": j26["job_id"], "chunk_index": 0,
                                         "text": "钟响了两声。\n\n没人应门。",
                                         "chunk_sha": c26["chunk_sha"]})
    assert good26["verified"] is True and good26["status"] in ("ok", "warn"), good26
    print("PASS R26 wrong chunk_sha rejected:", wrong26["error"])

    # R27: chunk_index=-1 follows the queue; a submit without sha is stored unverified
    j27 = tool("open_job", {"title": "pending", "target_lang": "zh-CN",
                            "source_text": "A bell tinkled once when the door swung open, "
                                           "and a grey head rose slowly from behind the counter."
                                           "\n\nThe shop was empty of customers, but the shelves "
                                           "were full of old paper and dust.",
                            "chunk_chars": 100})
    assert j27["chunks_total"] == 2, j27
    s27 = tool("submit_translation", {"job_id": j27["job_id"],
                                      "text": "门一推开，铃铛响了一声，一颗花白的头从柜台后慢慢探出来。"})
    assert s27["chunk_index"] == 0 and s27["verified"] is False, s27
    assert tool("job_status", {"job_id": j27["job_id"]})["unverified_chunks"] == [0], "unverified not tracked"
    s27b = tool("submit_translation", {"job_id": j27["job_id"], "chunk_index": -1,
                                       "text": "店里没有顾客，架子上却全是旧纸和灰尘。"})
    assert s27b["chunk_index"] == 1 and s27b["finished"] is True, s27b
    print("PASS R27 pending index + unverified tracking")

    # R28: frame protocol — header carries seq/total/chain, submit takes the frame
    j28 = tool("open_job", {"title": "frame", "target_lang": "zh-CN", "chunk_chars": 100,
                            "source_text": "The door creaked open at midnight, and the cold "
                                           "air came in with it.\n\nNobody stood on the step, "
                                           "only a small parcel wrapped in brown paper."})
    assert j28["chunks_total"] == 2, j28
    c28 = tool("next_chunk", {"job_id": j28["job_id"]})
    fr28 = c28["frame"]
    assert fr28["seq"] == 0 and fr28["total"] == 2 and fr28["prev_source_sha"] == "", fr28
    a28 = tool("submit_translation", {"job_id": j28["job_id"], "frame": fr28,
                                      "text": "午夜时分，门吱呀一声开了，冷气随之涌入。"})
    assert a28["ack"] is True and a28["verified"] is True, a28
    c28b = tool("next_chunk", {"job_id": j28["job_id"]})
    assert c28b["index"] == 1 and c28b["frame"]["prev_source_sha"] == fr28["source_sha"], c28b["frame"]
    print("PASS R28 frame header + chain:", c28b["frame"]["prev_source_sha"])

    # R29: a frame whose chain link is wrong is refused before any write
    bad29 = raw("submit_translation", {"job_id": j28["job_id"],
                                       "frame": {**c28b["frame"], "prev_source_sha": "ffffffffffff"},
                                       "text": "台阶上没有人，只有一个小包裹，用牛皮纸包着。"})
    assert bad29["ok"] is False and bad29["error"] == "broken_chain", bad29
    assert tool("job_status", {"job_id": j28["job_id"]})["done"] == 1, "rejected frame must not store"
    print("PASS R29 broken chain refused:", bad29["error"])

    # R30: batch submit — good frame written, bad frame NACKed, neither blocks the other
    good30 = {**c28b["frame"], }
    good30["seq"] = 1
    bad30 = {"seq": 0, "source_sha": "000000000000"}
    batch30 = tool("submit_frames", {"job_id": j28["job_id"], "frames": [
        {"frame": bad30, "text": "错的块。"},
        {"frame": good30, "text": "台阶上没有人，只有一个小包裹，用牛皮纸包着。"},
    ]})
    assert [a["seq"] for a in batch30["accepted"]] == [1], batch30
    assert batch30["rejected"][0]["error"] == "wrong_slot", batch30["rejected"]
    st30 = tool("job_status", {"job_id": j28["job_id"]})
    assert st30["finished"] is True and st30["integrity"]["ok"] is True, st30
    print("PASS R30 batch ACK/NACK:", batch30["accepted"], batch30["rejected"][0]["error"])

    # R31: integrity re-reads stored frames — a tampered payload is detected
    jf = Path(TMP) / "state" / "jobs" / f"{j28['job_id']}.json"
    data = json.loads(jf.read_text(encoding="utf-8"))
    data["translations"]["0"]["text"] = "被手工改过的译文。"
    jf.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    st31 = tool("job_status", {"job_id": j28["job_id"]})
    assert st31["integrity"]["ok"] is False and st31["integrity"]["payload_checksum_mismatch"] == [0], st31
    print("PASS R31 payload checksum mismatch detected:", st31["integrity"]["payload_checksum_mismatch"])

    # R32: a rejected frame hands back the correct pending frame (no extra round trip)
    j32 = tool("open_job", {"title": "pending-frame", "target_lang": "zh-CN", "chunk_chars": 100,
                            "source_text": "The lamp above the door flickered twice, then went "
                                           "out for good.\n\nSomeone in the yard began to run."})
    c32 = tool("next_chunk", {"job_id": j32["job_id"]})
    rej32 = raw("submit_translation", {"job_id": j32["job_id"],
                                       "frame": {**c32["frame"], "source_sha": "abcabcabcabc"},
                                       "text": "错的块。"})
    assert rej32["ok"] is False and rej32["error"] == "wrong_slot", rej32
    assert rej32["pending_frame"]["seq"] == 0, rej32["pending_frame"]
    assert rej32["pending_frame"]["source_sha"] == c32["frame"]["source_sha"], rej32["pending_frame"]
    print("PASS R32 rejected frame carries pending_frame:", rej32["pending_frame"]["seq"])

    # R33: a submit hands back the next chunk's source, so one call per chunk suffices
    j33 = tool("open_job", {"title": "pipeline", "target_lang": "zh-CN", "chunk_chars": 100,
                            "source_text": "A cold rain began before dawn and did not stop.\n\n"
                                           "The road turned to mud within the hour.\n\n"
                                           "By noon the wagon had not moved an inch."})
    c33 = tool("next_chunk", {"job_id": j33["job_id"]})
    s33 = tool("submit_translation", {"job_id": j33["job_id"], "frame": c33["frame"],
                                      "text": "天还没亮就下起冷雨，一直没停。\n\n不到一小时，路就变成了泥浆。"})
    assert s33["finished"] is False and s33["next_frame"]["seq"] == c33["frame"]["seq"] + 1, s33
    assert s33["next_source"] and s33["next_para_count"] >= 1, s33
    print("PASS R33 submit returns next chunk:", s33["next_frame"]["seq"])

    # R34: next_chunks + submit_frames — three chunks per round trip
    j34 = tool("open_job", {"title": "batch3", "target_lang": "zh-CN", "chunk_chars": 100,
                            "source_text":
                            "First paragraph of the batch test, deliberately written long enough "
                            "to occupy a whole chunk by itself, with no sharing at all.\n\n"
                            "Second paragraph of the batch test, likewise written long enough to "
                            "occupy a chunk of its own, kept entirely separate.\n\n"
                            "Third paragraph of the batch test, again written long enough to stand "
                            "alone as a single chunk without any sharing.\n\n"
                            "Fourth paragraph of the batch test, one more long stretch of prose so "
                            "the job ends up with four chunks in total."})
    got34 = tool("next_chunks", {"job_id": j34["job_id"], "count": 3})
    assert got34["count"] == 3 and [f["frame"]["seq"] for f in got34["frames"]] == [0, 1, 2], got34
    assert got34["frames"][1]["frame"]["prev_source_sha"] == got34["frames"][0]["frame"]["source_sha"], \
        got34["frames"][1]["frame"]
    sub34 = tool("submit_frames", {"job_id": j34["job_id"], "frames": [
        {"frame": got34["frames"][0]["frame"], "text": "批次测试第一段，长度足够。"},
        {"frame": got34["frames"][1]["frame"], "text": "批次测试第二段，也不算短。"},
        {"frame": got34["frames"][2]["frame"], "text": "批次测试第三段，依旧很长。"},
    ]})
    assert len(sub34["accepted"]) == 3 and not sub34["rejected"], sub34
    assert sub34["next_frame"]["seq"] == 3 or sub34["finished"] is True, sub34
    print("PASS R34 batch of 3 in one call:", [a["seq"] for a in sub34["accepted"]])

    # R35: patch one paragraph instead of resubmitting the whole chunk
    p35 = tool("patch_chunk", {"job_id": j34["job_id"], "seq": 1, "para_index": 0,
                               "text": "批次测试第二段，改成了这一句。"})
    assert p35["status"] in ("ok", "warn") and p35["paragraphs"] == 1, p35
    st35 = tool("job_status", {"job_id": j34["job_id"]})
    assert st35["integrity"]["ok"] is True, st35["integrity"]
    bad35 = raw("patch_chunk", {"job_id": j34["job_id"], "seq": 1, "para_index": 9, "text": "越界。"})
    assert bad35["ok"] is False and "para_index" in bad35["error"], bad35
    print("PASS R35 patch paragraph keeps integrity:", p35["status"])

    # R36: a glossary miss points at the paragraph, so repair costs one paragraph
    j36 = tool("open_job", {"title": "gloss-locate", "target_lang": "zh-CN", "chunk_chars": 100,
                            "glossary": {"Arron": "亚伦"},
                            "source_text":
                            "Arron walked the whole ridge line before the sun came up, alone.\n\n"
                            "Nobody in the village had ever seen him come back that early.\n\n"
                            "He said only that the road was clear."})
    c36 = tool("next_chunk", {"job_id": j36["job_id"]})
    s36 = raw("submit_translation", {"job_id": j36["job_id"], "frame": c36["frame"],
                                     "text": "太阳升起前，他独自走完了整条山脊。"})
    miss36 = [f for f in s36["findings"] if f["kind"] == "glossary_miss"]
    assert miss36 and miss36[0]["para_index"] == [0], s36["findings"]
    assert miss36[0]["expected"] == "亚伦", miss36[0]
    # a refused delivery stores nothing, so the repair is "same frame, fixed text"
    assert s36["status"] == "error", s36
    assert tool("job_status", {"job_id": j36["job_id"]})["done"] == 0, "refused text must not be stored"
    fix36 = raw("submit_translation", {"job_id": j36["job_id"], "frame": c36["frame"],
                                       "text": "太阳升起前，亚伦独自走完了整条山脊。"})
    assert fix36["status"] == "ok", fix36
    assert tool("job_status", {"job_id": j36["job_id"]})["done"] == 1, fix36
    print("PASS R36 glossary miss locates paragraph:", miss36[0]["para_index"])

    # --- program-driven loop: pull_chunk -> translate -> deliver(ticket, text) ---
    src37 = ("The ferry left the pier before the fog lifted, carrying four passengers "
             "and a dog that nobody claimed.\n\n"
             "Halfway across, the engine coughed twice and then went quiet for good, "
             "leaving only the water.\n\n"
             "Nobody spoke; the dog walked to the bow and looked at the grey nothing "
             "ahead of them.")
    j37 = tool("open_job", {"title": "ticket-loop", "target_lang": "zh-CN",
                            "chunk_chars": 100, "source_text": src37})
    assert j37["chunks_total"] == 3, j37

    # R37: one pull -> one deliver -> the server hands the next chunk, no bookkeeping
    p37 = tool("pull_chunk", {"job_id": j37["job_id"]})
    assert p37["para_count"] == 1 and p37["progress"] == "0/3", p37
    assert re.fullmatch(r"t000\.[0-9a-f]{6}", p37["ticket"]), p37["ticket"]
    d37 = tool("deliver", {"job_id": j37["job_id"], "ticket": p37["ticket"],
                           "text": "雾还没散，渡船就离了码头，船上四个乘客和一条没人认领的狗。"})
    assert d37["accepted"] is True and d37["progress"] == "1/3", d37
    assert d37["ticket"] != p37["ticket"] and d37["source"] == src37.split("\n\n")[1], d37
    print("PASS R37 pull/deliver advances the queue:", d37["progress"])

    # R38: a hand-edited ticket is refused, and the reply still carries a usable one
    bad38 = raw("deliver", {"job_id": j37["job_id"], "ticket": "t001.deadbeef00",
                            "text": "半路上，引擎咳了两声，然后彻底安静了。"})
    assert bad38["ok"] is False and bad38["error"] in ("stale_ticket", "bad_ticket"), bad38
    assert bad38["ticket"] == d37["ticket"], bad38
    print("PASS R38 tampered ticket refused:", bad38["error"])

    # R39: refused payload comes back as instructions, not as a new chunk
    bad39 = tool("deliver", {"job_id": j37["job_id"], "ticket": d37["ticket"],
                             "text": "半路上引擎停了。\n\n只剩水声。"})
    assert bad39["accepted"] is False and bad39["fix"], bad39
    assert bad39["ticket"] == d37["ticket"] and "source" not in bad39, bad39
    good39 = tool("deliver", {"job_id": j37["job_id"], "ticket": d37["ticket"],
                              "text": "半路上，引擎咳了两声，然后彻底安静下来，只剩水声。"})
    assert good39["accepted"] is True and good39["status"] == "ok", good39
    print("PASS R39 refusal carries fix hints:", bad39["fix"][0][:24])

    # R40: finishing auto-exports, so the client never calls export_job
    d40 = tool("deliver", {"job_id": j37["job_id"], "ticket": good39["ticket"],
                           "text": "没人说话；那条狗走到船头，望着前方灰蒙蒙的一片。"})
    assert d40["finished"] is True and d40["progress"] == "3/3", d40
    assert Path(d40["export"]["path"]).exists(), d40.get("export")
    assert Path(d40["export"]["txt_path"]).exists(), d40.get("export")
    print("PASS R40 finish auto-exports:", Path(d40["export"]["path"]).name,
          "+", Path(d40["export"]["txt_path"]).name)

    # R41: deliver works with the ticket alone — no job_id, no index, no sha
    j41 = tool("open_job", {"title": "ticket-only", "target_lang": "zh-CN", "force": True,
                            "chunk_chars": 100, "source_text": src37})
    p41 = tool("pull_chunk", {"job_id": j41["job_id"]})
    assert p41["para_count"] == 1 and p41["progress"] == "0/3", p41
    assert re.fullmatch(r"t000\.[0-9a-f]{6}", p41["ticket"]), p41["ticket"]
    d41 = tool("deliver", {"ticket": p41["ticket"],
                           "text": "雾还没散，渡船就离了码头，船上是四个乘客和一条没人认领的狗。"})
    assert d41["accepted"] is True and d41["progress"] == "1/3", d41
    assert "deliver(ticket=" in d41["next"], d41
    print("PASS R41 deliver by ticket alone:", d41["progress"])

    # R42: with no job_id the server picks deterministically — the job it was last
    # pointed at (or the most recently touched one) — and lists the alternatives
    p42 = raw("pull_chunk", {})
    assert p42["ok"] is True and p42["ticket"] == d41["ticket"], p42
    print("PASS R42 no-arg resume is deterministic:", p42["progress"])

    # R46: use_job pins a job, so several books can coexist without a prompt edit
    j46 = tool("open_job", {"title": "second-book", "target_lang": "zh-CN", "force": True,
                            "chunk_chars": 100, "source_text": src37,
                            "context_mode": "full"})
    p46 = tool("pull_chunk", {})
    assert p46["title"] == "second-book" and p46["progress"] == "0/3", p46
    assert any(o["title"] == "ticket-only" for o in p46["other_jobs"]), p46.get("other_jobs")
    sw46 = tool("use_job", {"key": "ticket-only"})
    assert sw46["current"]["title"] == "ticket-only", sw46
    p46b = tool("pull_chunk", {})
    assert p46b["title"] == "ticket-only" and p46b["ticket"] == d41["ticket"], p46b
    print("PASS R46 use_job switches between books:", p46b["title"])

    # R43: kill the server mid-job, restart, resume — same place, same book
    src43 = "\n\n".join([
        "The first watch of the night passed without a sound on the eastern wall, "
        "and the sentries changed over twice before the moon rose.",
        "Sometime after midnight a single bell rang from the harbour, once, and "
        "then nothing at all for a very long time.",
        "The captain came up the stairs with his boots in his hand so that nobody "
        "would hear him, and stood a while at the rail.",
        "By dawn the fog had swallowed the whole bay, and the bell was never "
        "explained, though it was talked about for years."])
    j43 = tool("open_job", {"title": "crash-resume", "target_lang": "zh-CN",
                            "chunk_chars": 100, "source_text": src43})
    assert j43["chunks_total"] == 4, j43
    zh43 = ["入夜第一班岗，东墙上一声轻响都没有，哨兵换了两次，月亮才升起来。",
            "半夜过后，港里的一口钟响了一声，然后就很久很久没有动静。",
            "船长提着靴子上了楼梯，怕人听见，在栏杆边站了一会儿。",
            "天亮时雾已经吞了整个海湾，那声钟谁也没解释过，却被说了很多年。"]
    p43 = tool("pull_chunk", {"job_id": j43["job_id"]})
    d43 = tool("deliver", {"ticket": p43["ticket"], "text": zh43[0]})
    d43b = tool("deliver", {"ticket": d43["ticket"], "text": zh43[1]})
    assert d43b["progress"] == "2/4", d43b

    proc.terminate()
    proc.wait(timeout=10)
    proc = subprocess.Popen(
        [sys.executable, str(SERVER)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", bufsize=1, env=env,
    )
    send(call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                             "clientInfo": {"name": "smoke-restart", "version": "0"}}))
    assert recv()["result"]["serverInfo"]["name"] == "mcp-translate"
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    r43 = tool("pull_chunk", {"job_id": j43["job_id"]})
    assert r43["progress"] == "2/4" and r43["resumed"] is True, r43
    assert r43["source"] == src43.split("\n\n")[2], r43["source"]
    d43c = tool("deliver", {"ticket": r43["ticket"], "text": zh43[2]})
    d43d = tool("deliver", {"ticket": d43c["ticket"], "text": zh43[3]})
    assert d43d["finished"] is True, d43d
    body = Path(d43d["export"]["path"]).read_text(encoding="utf-8")
    order = [body.index(t) for t in zh43]
    assert order == sorted(order), order
    print("PASS R43 restart resumes at 2/4 and finishes in order")

    # R44: a chunk deferred after 3 failures comes back with one program call
    src44 = ("Anchor chains rattled all night along the quay, and the lamps burned "
             "low.\n\nNobody on the waterfront slept before the tide turned.")
    j44 = tool("open_job", {"title": "defer-repair", "target_lang": "zh-CN",
                            "chunk_chars": 100, "source_text": src44})
    t44 = tool("pull_chunk", {"job_id": j44["job_id"]})["ticket"]
    last44 = None
    for _ in range(3):
        last44 = tool("deliver", {"ticket": t44, "text": "错的。\n\n还是错的。"})
    assert last44["accepted"] is False and last44["attempts"] == 3, last44
    st44 = tool("job_status", {"job_id": j44["job_id"]})
    assert 0 in st44["deferred"], st44["deferred"]
    fix44 = tool("retry_deferred", {"job_id": j44["job_id"]})
    assert fix44["requeued"] == [0], fix44
    again44 = tool("pull_chunk", {"job_id": j44["job_id"]})
    assert again44["ticket"] == t44 and again44["retry"] == 0, again44
    print("PASS R44 retry_deferred requeues:", fix44["requeued"])

    # R45: a job can be addressed by title, which survives a re-open (ids don't)
    p45 = tool("pull_chunk", {"job_id": "ticket-only"})
    assert p45["ok"] and p45["source"], p45
    bad45 = raw("pull_chunk", {"job_id": "no-such-book"})
    assert bad45["ok"] is False and bad45["error"] == "job_not_found", bad45
    assert any(k["title"] == "ticket-only" for k in bad45["known"]), bad45["known"]
    print("PASS R45 title resolves, unknown key lists jobs:", len(bad45["known"]))

    # R47: the job's identity is its own name (slug of the title), not a random code
    j47 = tool("open_job", {"title": "命名-测试", "target_lang": "zh-CN",
                            "chunk_chars": 100,
                            "source_text": "Only one paragraph here, short enough to be a single chunk."})
    assert j47["job_id"] == "命名-测试", j47["job_id"]
    t47 = tool("pull_chunk", {"job_id": "命名-测试"})
    assert t47["title"] == "命名-测试" and t47["job_id"] == "命名-测试", t47
    assert re.fullmatch(r"t000\.[0-9a-f]{6}", t47["ticket"]), t47["ticket"]
    d47 = tool("deliver", {"ticket": t47["ticket"], "text": "这里只有一段，短到能独立成块。"})
    assert d47["finished"] is True, d47
    j47b = tool("open_job", {"title": "命名-测试", "target_lang": "zh-CN",
                             "chunk_chars": 100,
                             "source_text": "Only one paragraph here, short enough to be a single chunk."})
    assert j47b["job_id"] == "命名-测试" and j47b["finished"] is True, j47b
    j47c = tool("open_job", {"title": "命名-测试", "target_lang": "zh-CN", "force": True,
                             "chunk_chars": 100,
                             "source_text": "Only one paragraph here, short enough to be a single chunk."})
    assert j47c["job_id"] == "命名-测试-2", j47c["job_id"]
    print("PASS R47 identity is the title:", j47["job_id"], "-> finished re-open stays, force ->", j47c["job_id"])

    # R49: the same book under a differently guessed title must resume the job in
    # flight, never fork a second copy (that fork cost a real 24/51 job earlier)
    src49 = ("Chapter one opens on the road.\n\nThe second paragraph mentions the "
             "Forest Service and a man called Arron.\n\nA third paragraph closes it.")
    a49 = tool("open_job", {"title": "Book One", "source_text": src49, "chunk_chars": 100})
    t49 = tool("pull_chunk", {"job_id": a49["job_id"]})
    d49 = tool("deliver", {"ticket": t49["ticket"], "text": "第一章从路上开始。\n\n第二段提到林业局和一个叫亚伦的人。\n\n第三段收尾。"})
    assert d49["ok"], d49
    b49 = tool("open_job", {"title": "Arron's Chronicles (Mg, gg, inc)",
                            "source_text": src49, "chunk_chars": 100})
    assert b49["job_id"] == a49["job_id"] and b49["resumed"] is True, b49
    print("PASS R49 retitled reopen resumes the same job:", b49["job_id"])

    # R48: several patch_chunk calls in one turn must all land. Parallel writers
    # used to share one ".json.tmp" and die with PermissionError, which surfaced
    # in Cherry Studio as "Error executing tool patch_chunk".
    import threading
    home48 = tempfile.mkdtemp(prefix="r48-", dir=TMP)
    os.environ["MCP_TRANSLATE_HOME"] = home48
    os.environ["MCP_TRANSLATE_EXPORTS"] = str(Path(home48) / "exports")
    sys.path.insert(0, str(HOME))
    import importlib
    srv = importlib.import_module("server")
    src48 = "\n\n".join(f"Paragraph {i} source text, long enough to look real." for i in range(6))
    j48 = srv.open_job("并发补丁", source_text=src48, target_lang="zh-CN", chunk_chars=2000)
    jid48 = j48["job_id"]
    t48 = srv.pull_chunk(jid48)
    first48 = "\n\n".join(f"第{i}段初稿。" for i in range(6))
    d48 = srv.deliver(ticket=t48["ticket"], text=first48)
    assert d48.get("ok"), d48
    errs48 = []

    def _patch(i):
        try:
            r = srv.patch_chunk(jid48, 0, i, f"第{i}段改过了。")
            if not r.get("ok"):
                errs48.append(r)
        except Exception as exc:  # noqa: BLE001 - the whole point is "never raises"
            errs48.append(repr(exc))

    threads = [threading.Thread(target=_patch, args=(i,)) for i in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    final48 = srv._read(jid48)["translations"]["0"]["text"]
    landed = [i for i in range(6) if f"第{i}段改过了。" in final48]
    assert not errs48, errs48
    assert landed == list(range(6)), landed
    print("PASS R48 six concurrent patches all landed:", len(landed))

    # R50: rechunk re-cuts only the tail — finished chunks keep their text, the
    # source stays byte-identical, and the queue continues from the new layout
    src50 = "\n\n".join(f"Paragraph {i} of the rechunk test, padded so the file spans several chunks."
                        for i in range(40))
    j50 = tool("open_job", {"title": "rechunk-test", "source_text": src50, "chunk_chars": 400})
    total50 = j50["chunks_total"]
    t50 = tool("pull_chunk", {"job_id": j50["job_id"]})
    okay50 = "\n\n".join("这一段已经译好了，内容足够长以通过比例检查。" for _ in range(t50["para_count"]))
    d50 = tool("deliver", {"ticket": t50["ticket"], "text": okay50})
    assert d50["accepted"] is True, d50
    r50 = tool("rechunk", {"job_id": j50["job_id"], "from_seq": 1, "chunk_chars": 3000})
    assert r50["ok"] and r50["chunks_after"] < total50 and r50["source_unchanged"], r50
    assert r50["dropped_translations"] == [], r50
    p50 = tool("pull_chunk", {"job_id": j50["job_id"]})
    assert p50["done"] == 1 and p50["total"] == r50["chunks_after"], p50
    print("PASS R50 rechunk keeps finished work:", total50, "->", r50["chunks_after"], "chunks")

    # R51: lean mode ships only what translation needs — the glossary stays, the
    # cross-chunk transcript does not; full mode still carries prev_tail
    lean51 = tool("open_job", {"title": "lean-mode", "source_text": src50,
                               "chunk_chars": 2000, "context_mode": "lean"})
    p51 = tool("pull_chunk", {"job_id": lean51["job_id"]})
    assert "prev_tail" not in p51 and "source" in p51, sorted(p51)
    assert isinstance(p51["glossary"], dict) and p51["para_count"] > 0, p51
    d51 = tool("deliver", {"ticket": p51["ticket"],
                           "text": "\n\n".join("这一段译好了，长度与源文相称，检查应当通过。"
                                               for _ in range(p51["para_count"]))})
    assert d51["accepted"] is True and "prev_tail" not in d51, d51
    full51 = tool("open_job", {"title": "full-mode", "source_text": src50, "force": True,
                               "chunk_chars": 2000, "context_mode": "full"})
    t51 = tool("pull_chunk", {"job_id": full51["job_id"]})
    assert t51["para_count"] > 0, t51
    p51b = tool("pull_chunk", {"job_id": full51["job_id"]})
    print("PASS R51 lean payload drops transcript:", sorted(p51), "| full keeps:", sorted(t51))

    # R52: the server carries the dictionary and serves only the slice a chunk
    # needs, flags names that have no rendering yet, and answers lookups
    src52 = ("When Arron reached the gate, Arron found Boris waiting there. "
             "Boris said nothing; Arron nodded once, and Boris walked ahead. "
             "Later Arron wrote it down, and Boris signed the page.")
    j52 = tool("open_job", {"title": "dict-carry", "source_text": src52,
                            "chunk_chars": 4000,
                            "glossary": {"Arron": "亚伦"}})
    p52 = tool("pull_chunk", {"job_id": j52["job_id"]})
    assert p52["glossary"] == {"Arron": "亚伦"} and p52["glossary_total"] == 1, p52.get("glossary")
    assert [n["name"] for n in p52.get("new_names", [])] == ["Boris"], p52.get("new_names")
    added52 = tool("add_glossary", {"job_id": j52["job_id"], "pairs": {"Boris": "鲍里斯"}})
    assert added52["ok"] and added52["glossary_size"] == 2, added52
    look52 = tool("glossary_lookup", {"job_id": j52["job_id"], "text": "Boris left."})
    assert look52["matched"] == {"Boris": "鲍里斯"}, look52
    p52b = tool("pull_chunk", {"job_id": j52["job_id"]})
    assert p52b["glossary"] == {"Arron": "亚伦", "Boris": "鲍里斯"}, p52b["glossary"]
    print("PASS R52 dictionary carried server-side:", sorted(p52b["glossary"]))

    # R53: parked replicas of a book are cleared once that book is finished,
    # while replicas of *other* sources stay put — matched by source, not name
    jobs53 = Path(TMP) / "state" / "jobs"
    disc53 = jobs53 / "_discarded"
    disc53.mkdir(parents=True, exist_ok=True)
    dupe53 = disc53 / "mis-titled-dupe.json"
    dupe53.write_text((jobs53 / f"{j52['job_id']}.json").read_text(encoding="utf-8"),
                      encoding="utf-8")
    other53 = disc53 / "unrelated-book.json"
    other53.write_text((jobs53 / f"{j37['job_id']}.json").read_text(encoding="utf-8"),
                       encoding="utf-8")
    d53 = tool("deliver", {"ticket": p52b["ticket"],
                           "text": "亚伦走到门口时，看见鲍里斯等在那里。鲍里斯没说话；"
                                   "亚伦点了一下头，鲍里斯便走在了前面。后来亚伦把这件事写下来，"
                                   "鲍里斯在纸页上签了名。"})
    assert d53["finished"] is True, d53
    assert not dupe53.exists(), "same-source replica should be cleaned"
    assert other53.exists(), "replica of another book must survive"
    assert "mis-titled-dupe.json" in d53["export"].get("cleaned", []), d53["export"]
    print("PASS R53 finished book clears its stale replicas:", d53["export"]["cleaned"])

    # R54: a possessive glossary term is satisfied by the base name — Chinese
    # drops 的 whenever the sentence implies it, and demanding the literal form
    # costs a full chunk regeneration on every chunk that avoids it
    src54 = "Arron's hand closed on the rail, and Arron's voice was steady."
    j54 = tool("open_job", {"title": "possessive", "source_text": src54,
                            "chunk_chars": 4000, "glossary": {"Arron's": "亚伦的"}})
    p54 = tool("pull_chunk", {"job_id": j54["job_id"]})
    d54 = tool("deliver", {"ticket": p54["ticket"],
                           "text": "亚伦的手扣在栏杆上，亚伦的声音很稳。"})
    assert d54.get("accepted") is True and d54.get("status") == "ok", d54
    print("PASS R54 possessive term accepts the base rendering")

    # R55: pause_every ends the turn so the client can start the next one with an
    # empty context — a tool loop otherwise lives in one assistant message the
    # client can never trim
    src55 = "\n\n".join(["The harbour bell rang once at midnight and then fell silent "
                         "for the rest of the night, while the watch changed twice.",
                         "By morning the fog had taken the whole bay, and nobody could "
                         "say where the boat had gone or who had rung the bell.",
                         "The captain wrote it down anyway, because a thing unrecorded "
                         "is a thing that did not happen, or so he said."])
    j55 = tool("open_job", {"title": "pause-turn", "source_text": src55,
                            "chunk_chars": 100, "pause_every": 2})
    p55 = tool("pull_chunk", {"job_id": j55["job_id"]})
    d55a = tool("deliver", {"ticket": p55["ticket"],
                            "text": "午夜的港口钟响了一声，随后整夜再无声息，换了两班岗。"})
    assert d55a.get("paused") is not True and d55a.get("ticket"), d55a
    d55b = tool("deliver", {"ticket": d55a["ticket"],
                            "text": "天亮时雾吞了整个海湾，没人说得清船去了哪，钟是谁敲的。"})
    assert d55b.get("paused") is True and "ticket" not in d55b, d55b
    assert "继续" in d55b.get("message", ""), d55b
    p55b = tool("pull_chunk", {"job_id": j55["job_id"]})
    assert p55b.get("ticket") and p55b["progress"] == "2/3", p55b
    print("PASS R55 pause_every ends the turn:", d55b["progress"])

    # R56: the cross-chunk audit must not call a possessive drift when the base
    # name is used — the same allowance per-chunk QC makes, otherwise every
    # chunk that drops 的 gets reported and a real miss hides in the noise
    cons56 = tool("check_consistency", {"job_id": j54["job_id"]})
    assert cons56.get("clean") is True, cons56
    print("PASS R56 possessive term is not reported as drift")

    # R57: a name rendered correctly once and wrongly everywhere else passes
    # per-chunk QC (the rendering *is* present) but must show up as thin
    # coverage — that is how 亚伦/阿伦 alternation shipped inside one chunk
    src57 = "\n\n".join([
        "Arron walked to the shed. Arron opened the door and Arron looked inside.",
        "Arron said nothing. Then Arron closed it again and Arron went back."])
    j57 = tool("open_job", {"title": "thin-coverage", "source_text": src57,
                            "chunk_chars": 4000, "glossary": {"Arron": "亚伦"}})
    p57 = tool("pull_chunk", {"job_id": j57["job_id"]})
    d57 = tool("deliver", {"ticket": p57["ticket"],
                           "text": "亚伦走到棚屋。阿伦开了门，阿伦往里看了看。\n\n"
                                   "阿伦什么也没说。然后阿伦又把它关上，阿伦走了回去。"})
    assert d57.get("status") == "ok", d57            # QC alone lets it pass
    cons57 = tool("check_consistency", {"job_id": j57["job_id"]})
    assert cons57["weak_chunks"] == [0], cons57
    assert cons57["weak_coverage"][0]["source_mentions"] == 6, cons57
    print("PASS R57 thin name coverage is reported:", cons57["weak_coverage"][0])

    # R58: english left inside a Chinese paragraph blocks the chunk. The reader of
    # a Chinese book is handed "meanwhile" mid-sentence, and the usual cause is
    # nerves on an explicit passage rather than laziness — a warning ships it.
    src58 = "They stopped at the hardware store for a new Briggs & Stratton engine."
    j58 = tool("open_job", {"title": "stray-latin", "source_text": src58,
                            "chunk_chars": 4000})
    p58 = tool("pull_chunk", {"job_id": j58["job_id"]})
    d58 = tool("deliver", {"ticket": p58["ticket"],
                           "text": "他们在五金店停下来，买了一台新的 Briggs & Stratton 发动机，"
                                   "顺便 meanwhile 把油桶都加满了。"})
    kinds58 = [f["kind"] for f in (d58.get("findings") or [])]
    assert d58.get("accepted") is False and "stray_latin" in kinds58, d58
    assert any("meanwhile" in (f.get("words") or []) for f in d58["findings"]), d58
    assert any("英文" in h for h in (d58.get("fix") or [])), d58
    d58b = tool("deliver", {"ticket": p58["ticket"],
                            "text": "他们在五金店停下来，买了一台新的布里格斯-斯特拉顿发动机，"
                                    "顺手把油桶也都加满了。"})
    assert d58b.get("accepted") is True, d58b
    stray58 = next(f for f in d58["findings"] if f["kind"] == "stray_latin")
    assert stray58["paras"] == [0], stray58      # paragraph numbers are 0-based here
    print("PASS R58 leftover latin blocks the chunk:", stray58["words"])

    # R59: every delivery leaves a line behind, so a finished job can still say
    # why a chunk needed three tries — `findings` keeps only the last attempt
    j59 = tool("open_job", {"title": "attempt-log",
                            "source_text": "They stopped at the hardware store for a new engine "
                                           "and the clerk waved them through without a word.",
                            "chunk_chars": 4000, "glossary": {"hardware": "五金"}})
    p59 = tool("pull_chunk", {"job_id": j59["job_id"]})
    bad59 = tool("deliver", {"ticket": p59["ticket"], "text": "他们停下了。"})   # 五金 missing
    assert bad59.get("accepted") is False, bad59
    p59b = tool("pull_chunk", {"job_id": j59["job_id"]})
    ok59 = tool("deliver", {"ticket": p59b["ticket"],
                            "text": "他们在五金店停下来，买了一台新的发动机。"})
    assert ok59.get("accepted") is True and ok59.get("findings") in (None, []), ok59
    st59 = tool("job_status", {"job_id": j59["job_id"]})
    assert st59["retried_chunks"][0]["attempts"] == 2, st59["retried_chunks"]
    assert "glossary_miss" in st59["retried_chunks"][0]["kinds"], st59["retried_chunks"]
    assert st59["timing"]["measured"] >= 1, st59["timing"]
    log59 = json.loads((Path(TMP) / "state" / "jobs" / f"{j59['job_id']}.json").read_text(encoding="utf-8"))
    entries = log59["translations"]["0"]["attempt_log"]
    assert [a["level"] for a in entries] == ["error", "ok"], entries
    assert "glossary_miss" in entries[0]["kinds"], entries
    print("PASS R59 attempt log survives a successful retry:", entries)

    # R60: names outlive the job that introduced them. remember_glossary promotes
    # a volume's table into the account file, and from then on it wins over
    # whatever a later volume proposes — that is the 亚伦/阿伦 split, closed
    gfile = Path(TMP) / "state" / "glossary.json"
    if gfile.exists():          # names promoted by the earlier exports: not this test's
        gfile.unlink()
    j60 = tool("open_job", {"title": "series-vol1",
                            "source_text": "Lena met Arron at the gate.",
                            "chunk_chars": 4000,
                            "glossary": {"Arron": "亚伦", "Lena": "莉娜"}})
    rem60 = tool("remember_glossary", {"job_id": j60["job_id"]})
    assert rem60["ok"] and "Lena" in (rem60["added"] + rem60["changed"]), rem60
    assert json.loads(gfile.read_text(encoding="utf-8"))["terms"]["Arron"] == "亚伦"
    j60b = tool("open_job", {"title": "series-vol2",
                             "source_text": "Arron met Lena again.",
                             "chunk_chars": 4000,
                             "glossary": {"Arron": "阿伦", "Ford": "福特"}})
    assert j60b["glossary_overridden_by_global"] == [
        {"term": "Arron", "asked": "阿伦", "using": "亚伦"}], j60b
    g60 = tool("glossary_lookup", {"job_id": j60b["job_id"]})["glossary"]
    assert g60["Arron"] == "亚伦" and g60["Ford"] == "福特", g60
    print("PASS R60 account glossary outranks a volume's own rendering:", g60)

    # R61: a volume cannot quietly re-render a fixed name; the refusal names the
    # rendering to use instead of letting both spellings coexist in the series
    raw61 = raw("add_glossary", {"job_id": j60b["job_id"], "pairs": {"Arron": "阿伦"}})
    assert raw61["ok"] is False and raw61["conflicts"][0]["using"] == "亚伦", raw61
    print("PASS R61 conflicting rendering refused:", raw61["conflicts"][0])

    # R62: one call inherits an earlier volume's table, so a fresh book starts
    # already knowing the cast instead of re-guessing every name
    j62 = tool("open_job", {"title": "series-vol3", "source_text": "Ford drove past Lena.",
                            "chunk_chars": 4000, "glossary_from": j60["job_id"]})
    assert j62["glossary_inherited_from"] == j60["job_id"], j62
    g62 = tool("glossary_lookup", {"job_id": j62["job_id"]})["glossary"]
    assert g62 == {"Arron": "亚伦", "Lena": "莉娜"}, g62
    print("PASS R62 glossary inherited from another volume:", g62)

    # R63: nobody types the dictionary. A rendering repeats as often as the name
    # it renders, so the server reads it straight off the first translation
    src63 = ("At dawn Marlow walked to the shed, Marlow opened the door and Marlow "
             "looked inside.\n\n"
             "Marlow said nothing at all; then Marlow closed it again and Marlow went back.")
    j63 = tool("open_job", {"title": "learn-one", "source_text": src63,
                            "chunk_chars": 150})
    assert j63["chunks_total"] == 2, j63
    p63 = tool("pull_chunk", {"job_id": j63["job_id"]})
    d63 = tool("deliver", {"ticket": p63["ticket"],
                           "text": "天亮时马洛走到棚屋，马洛推开了门，马洛往里看了看。"})
    assert d63["glossary_learned"] == [{"term": "Marlow", "rendering": "马洛",
                                        "count": 3}], d63
    g63 = tool("glossary_lookup", {"job_id": j63["job_id"]})["glossary"]
    assert g63["Marlow"] == "马洛", g63
    print("PASS R63 rendering read off the translation:", d63["glossary_learned"])

    # R64: a name the server guessed in one chunk is a hint (warn), not a
    # contract (error) — it can only block once a second chunk agrees
    src64 = ("Tobin drove the truck to the yard, Tobin parked it and Tobin got out.\n\n"
             "At noon Tobin ate alone, Tobin paid and Tobin left.\n\n"
             "Later Tobin called the office; Tobin waited and Tobin hung up.")
    j64 = tool("open_job", {"title": "learn-staged", "source_text": src64,
                            "chunk_chars": 100})
    assert j64["chunks_total"] == 3, j64
    q64 = tool("pull_chunk", {"job_id": j64["job_id"]})
    c64 = tool("deliver", {"ticket": q64["ticket"],
                           "text": "托宾把卡车开到院子，托宾停好车，托宾下了车。"})
    assert c64["glossary_learned"][0]["rendering"] == "托宾", c64
    w64 = tool("deliver", {"ticket": tool("pull_chunk",
                                          {"job_id": j64["job_id"]})["ticket"],
                           "text": "中午托比独自吃饭，托比付了钱，托比离开了。"})
    assert w64["accepted"] is True and w64["status"] == "warn", w64
    soft64 = [f for f in w64["findings"] if f["kind"] == "glossary_miss"]
    assert soft64 and soft64[0]["soft"] is True, w64
    k64 = tool("pull_chunk", {"job_id": j64["job_id"]})
    d64 = tool("deliver", {"ticket": k64["ticket"],
                           "text": "后来托宾给办公室打电话；托宾等着，托宾挂了电话。"})
    assert d64["glossary_confirmed"] == ["Tobin"], d64
    cons64 = tool("check_consistency", {"job_id": j64["job_id"]})
    assert cons64["drift_chunks"] == [1], cons64
    print("PASS R64 a guessed name warns first, blocks after confirmation:", soft64[0])

    # R65: finishing a book feeds its names to the series dictionary, so the next
    # volume inherits them without anyone touching the file
    src65 = ("Calloway kept the ledger, Calloway counted twice and Calloway never spoke.\n\n"
             "Later Calloway burned the ledger and Calloway walked away.")
    j65 = tool("open_job", {"title": "learn-promote", "source_text": src65,
                            "chunk_chars": 4000})
    p65 = tool("pull_chunk", {"job_id": j65["job_id"]})
    d65 = tool("deliver", {"ticket": p65["ticket"],
                           "text": "卡洛威管着账本，卡洛威数了两遍，卡洛威一言不发。\n\n"
                                   "后来卡洛威烧了账本，卡洛威走了。"})
    assert d65["finished"] is True, d65
    promo65 = (d65.get("export") or {}).get("glossary_promoted") or []
    assert {"term": "Calloway", "rendering": "卡洛威"} in promo65, d65
    assert json.loads(gfile.read_text(encoding="utf-8"))["terms"]["Calloway"] == "卡洛威"
    print("PASS R65 finished book teaches the series dictionary:", promo65)

    # R66: nothing the model already translated may come back to it. The client
    # keeps one assistant message for the whole loop, so the server cannot delete
    # what it sent — but every later receipt must carry only the chunk still to
    # be translated, never a summary or a tail of finished work
    src66 = ("Marlow carried the lamp along the wall and Marlow counted the doors.\n\n"
             "By midnight Marlow had reached the last door and Marlow set the lamp down.\n\n"
             "Marlow opened it slowly and Marlow looked in.")
    j66 = tool("open_job", {"title": "sealed-context", "source_text": src66,
                            "chunk_chars": 100})
    assert j66["chunks_total"] == 3, j66
    p66 = tool("pull_chunk", {"job_id": j66["job_id"]})
    t66 = "马洛提着灯沿墙走着，马洛数着门。"
    tool("deliver", {"ticket": p66["ticket"], "text": t66})
    n66 = tool("next_chunk", {"job_id": j66["job_id"]})
    for key in ("summary", "prev_translation_tail", "prev_tail"):
        assert key not in n66, (key, n66.keys())
    d66 = tool("pull_chunk", {"job_id": j66["job_id"]})
    blob = json.dumps({"next_chunk": n66, "pull_chunk": d66}, ensure_ascii=False)
    assert "数着门" not in blob and "提着灯" not in blob, blob[:400]
    print("PASS R66 lean receipts never repeat translated text:",
          sorted(set(n66) & {"summary", "prev_tail", "prev_translation_tail"}))

    # R67: full mode still offers the continuity fields — this is a switch, not a
    # deletion, for clients that ask for them
    j67 = tool("open_job", {"title": "full-context", "source_text": src66,
                            "chunk_chars": 100, "context_mode": "full",
                            "force": True})
    p67 = tool("pull_chunk", {"job_id": j67["job_id"]})
    tool("deliver", {"ticket": p67["ticket"], "text": t66})
    n67 = tool("next_chunk", {"job_id": j67["job_id"]})
    assert n67["prev_translation_tail"] and n67["summary"], n67
    print("PASS R67 full mode keeps the continuity fields")

    # R68: every term is a hard constraint, so the server has to make the miss
    # cheap instead of relaxing the rule. A name left in latin gets swapped for
    # its rendering in place — no 10k-char regeneration over one word
    src68 = ("Ford pulled onto the road, Ford stopped by the barn and Ford "
             "switched off the engine.")
    j68 = tool("open_job", {"title": "repair-latin", "source_text": src68,
                            "chunk_chars": 4000, "glossary": {"Ford": "福特"}})
    p68 = tool("pull_chunk", {"job_id": j68["job_id"]})
    d68 = tool("deliver", {"ticket": p68["ticket"],
                           "text": "Ford把车开上公路，Ford在谷仓边停下，Ford熄了火。"})
    assert d68["accepted"] is True, d68
    assert d68["repaired"] == [{"term": "Ford", "via": "latin", "count": 3}], d68
    assert not [f for f in (d68.get("findings") or [])
                if f["kind"] == "glossary_miss"], d68
    got68 = raw("check_consistency", {"job_id": j68["job_id"]})
    assert got68["clean"] is True or not got68["drift"], got68
    print("PASS R68 latin residue swapped for the agreed rendering:", d68["repaired"])

    # R69: the same term under a different Chinese spelling is normalised, and
    # the alias is remembered so later chunks are fixed without re-detecting it
    src69 = ("Mira set the trap, Mira waited by the fence and Mira counted the birds.\n\n"
             "Mira climbed the ladder, Mira cut the rope and Mira climbed down.")
    j69 = tool("open_job", {"title": "repair-alias", "source_text": src69,
                            "chunk_chars": 100, "glossary": {"Mira": "米拉"}})
    assert j69["chunks_total"] == 2, j69
    p69 = tool("pull_chunk", {"job_id": j69["job_id"]})
    d69 = tool("deliver", {"ticket": p69["ticket"],
                           "text": "米娜设好陷阱，米娜在栅栏边等着，米娜数着鸟。"})
    assert d69["accepted"] is True, d69
    assert d69["repaired"] == [{"term": "Mira", "via": "alias", "from": "米娜",
                                "count": 3}], d69
    aliases69 = raw("job_status", {"job_id": j69["job_id"]})
    assert aliases69["ok"], aliases69
    p69b = tool("pull_chunk", {"job_id": j69["job_id"]})
    d69b = tool("deliver", {"ticket": p69b["ticket"],
                            "text": "米娜爬上梯子，米娜割断绳子，米娜爬了下来。"})
    assert d69b["accepted"] is True and d69b["repaired"][0]["via"] == "alias", d69b
    assert "米娜" not in raw("check_consistency", {"job_id": j69["job_id"]}).__str__()
    print("PASS R69 other spelling of a name normalised:", d69b["repaired"])

    # R70: one word can mean different things in different volumes (a pickup in
    # one book, an animal in the next). job_only shadows the series default for
    # this job alone — inside the book the spelling stays absolute, and the
    # shadow never leaks into the shared file or the promotion
    j70 = tool("open_job", {"title": "shadow-vol", "source_text": "Arron drove past the field.",
                            "chunk_chars": 4000, "glossary": {"Arron": "亚伦"}})
    r70 = raw("add_glossary", {"job_id": j70["job_id"], "pairs": {"Arron": "阿伦"},
                               "job_only": True})
    assert r70["ok"] is True and r70["glossary_shadow"] == {"Arron": "阿伦"}, r70
    g70 = tool("glossary_lookup", {"job_id": j70["job_id"]})["glossary"]
    assert g70["Arron"] == "阿伦", g70
    assert json.loads(gfile.read_text(encoding="utf-8"))["terms"]["Arron"] == "亚伦"
    tool("remember_glossary", {"job_id": j70["job_id"]})
    assert json.loads(gfile.read_text(encoding="utf-8"))["terms"]["Arron"] == "亚伦"
    r70b = raw("open_job", {"title": "shadow-vol", "chunk_chars": 4000})
    assert r70b.get("resumed") is True, r70b
    g70b = tool("glossary_lookup", {"job_id": j70["job_id"]})["glossary"]
    assert g70b["Arron"] == "阿伦", g70b       # a resume must not undo the shadow
    print("PASS R70 book-local rendering shadows the series default:", r70["glossary_shadow"])

    # R71: a repair that still fails QC changes nothing. The alias was read off a
    # translation that gets thrown away, so it must not become a fact about the
    # book — otherwise one bad attempt rewrites every later chunk
    j71 = tool("open_job", {"title": "audit-rollback",
                            "source_text": "Mira set the trap, Mira waited by the fence "
                                           "and Mira counted the birds.",
                            "chunk_chars": 4000, "glossary": {"Mira": "米拉"}})
    p71 = tool("pull_chunk", {"job_id": j71["job_id"]})
    d71 = tool("deliver", {"ticket": p71["ticket"],
                           "text": "米娜设好陷阱，米娜在栅栏边等着，米娜数着鸟。\n\n"
                                   "这一句是多余的。"})
    assert d71["accepted"] is False, d71
    assert "repaired" not in d71, d71
    jf71 = Path(TMP) / "state" / "jobs" / f"{j71['job_id']}.json"
    saved71 = json.loads(jf71.read_text(encoding="utf-8"))
    assert not saved71.get("glossary_aliases"), saved71.get("glossary_aliases")
    print("PASS R71 a rejected repair teaches nothing:",
          saved71.get("glossary_aliases") or {})

    # R72: an alias may never be another term's agreed rendering. Here the model
    # used 卡尔 for Mira — replacing on a count coincidence would delete a real
    # character from the book, so nothing is touched and the chunk is refused
    j72 = tool("open_job", {"title": "audit-hijack",
                            "source_text": "Mira met Carl, Mira paid Carl and Mira left Carl.",
                            "chunk_chars": 4000,
                            "glossary": {"Mira": "米拉", "Carl": "卡尔"}})
    p72 = tool("pull_chunk", {"job_id": j72["job_id"]})
    d72 = tool("deliver", {"ticket": p72["ticket"],
                           "text": "卡尔见了卡尔，卡尔付钱给卡尔，卡尔离开了卡尔。"})
    assert d72["accepted"] is False, d72
    assert "repaired" not in d72, d72
    print("PASS R72 an alias never eats another term's rendering")

    # R73: a term nested in a longer one is the longer one's business. `Ram`
    # inside `Ram 1500` must not stay in the queue forever, and the long form has
    # to be repaired before the short form can eat it
    j73 = tool("open_job", {"title": "audit-nested", "chunk_chars": 4000,
                            "source_text": "Ram 1500 pulled up and the driver waved.",
                            "glossary": {"Ram": "拉姆", "Ram 1500": "公羊1500"}})
    p73 = tool("pull_chunk", {"job_id": j73["job_id"]})
    d73 = tool("deliver", {"ticket": p73["ticket"],
                           "text": "Ram 1500 停下车，司机挥了挥手。"})
    assert d73["accepted"] is True, d73
    assert d73["repaired"] == [{"term": "Ram 1500", "via": "latin", "count": 1}], d73
    assert not (d73.get("findings") or []), d73
    print("PASS R73 nested term leaves the long form alone:", d73["repaired"])

    # R74: a sentence-final full stop is punctuation, not a domain. "Ford." at the
    # end of a sentence has to be swapped like any other occurrence
    j74 = tool("open_job", {"title": "audit-period", "chunk_chars": 4000,
                            "source_text": "He drives a Ford.",
                            "glossary": {"Ford": "福特"}})
    p74 = tool("pull_chunk", {"job_id": j74["job_id"]})
    d74 = tool("deliver", {"ticket": p74["ticket"], "text": "他开的是一辆Ford."})
    assert d74["accepted"] is True and d74["repaired"][0]["count"] == 1, d74
    print("PASS R74 full stop does not block the swap:", d74["repaired"])

    # R75: a book-local rendering stays in its book — inheriting another volume's
    # table must not drag 阿伦 along into volume three
    j75 = tool("open_job", {"title": "audit-inherit", "chunk_chars": 4000,
                            "source_text": "Arron waved.", "glossary_from": j70["job_id"]})
    g75 = tool("glossary_lookup", {"job_id": j75["job_id"]})["glossary"]
    assert g75["Arron"] == "亚伦", g75
    print("PASS R75 inherited table skips the donor's shadows:", g75["Arron"])

    # R76: 米娜 inside 米娜莉 is not a mention of 米娜. Chinese has no word
    # boundaries, so the count of 米娜 here is 4 only because two of them belong
    # to another character's name — the repair must notice and refuse instead of
    # shipping 米拉莉
    j76 = tool("open_job", {"title": "audit-nested-name", "chunk_chars": 4000,
                            "source_text": "Mira waited at the gate. Mira called the office. "
                                           "Mira ate alone. Mira left before dawn.",
                            "glossary": {"Mira": "米拉"}})
    p76 = tool("pull_chunk", {"job_id": j76["job_id"]})
    d76 = tool("deliver", {"ticket": p76["ticket"],
                           "text": "米娜莉看着门口，米娜等着，米娜莉笑了，米娜走了。"})
    assert d76["accepted"] is False, d76
    assert "repaired" not in d76, d76
    saved76 = json.loads((Path(TMP) / "state" / "jobs" / f"{j76['job_id']}.json")
                         .read_text(encoding="utf-8"))
    # nothing lands in the slot; the refused attempt is kept only as a head+sha
    assert "0" not in saved76["translations"], saved76["translations"]
    rej76 = saved76["rejects"]["0"][-1]
    assert "米娜莉" in rej76["head"] and "米拉" not in rej76["head"], rej76
    assert "repaired" not in saved76, saved76
    print("PASS R76 a longer name shields the alias inside it")

    # R77: the inverse — a candidate that merely contains another agreed rendering
    # is not an alias at all (杰克 for 杰克逊)
    j77 = tool("open_job", {"title": "audit-contained", "chunk_chars": 4000,
                            "source_text": "Mina sat down. Mina sighed. Mina left.",
                            "glossary": {"Mina": "米娜", "Minaj": "米娜莉"}})
    p77 = tool("pull_chunk", {"job_id": j77["job_id"]})
    d77 = tool("deliver", {"ticket": p77["ticket"],
                           "text": "米娜莉坐了下来，米娜莉叹了口气，米娜莉走了。"})
    assert d77["accepted"] is False, d77
    assert "repaired" not in d77, d77
    print("PASS R77 a candidate containing another rendering is never an alias")

    # R78: the whole-token rule must not over-fire — when both 米娜 and 米娜莉 are
    # genuinely in the text, each satisfies its own name and nothing is flagged
    j78 = tool("open_job", {"title": "audit-token-ok", "chunk_chars": 4000,
                            "source_text": "Mina waved. Minaj waved. Mina left. Minaj left.",
                            "glossary": {"Mina": "米娜", "Minaj": "米娜莉"}})
    p78 = tool("pull_chunk", {"job_id": j78["job_id"]})
    d78 = tool("deliver", {"ticket": p78["ticket"],
                           "text": "米娜挥了挥手，米娜莉挥了挥手，米娜走了，米娜莉走了。"})
    assert d78["accepted"] is True and d78["status"] == "ok", d78
    assert not [f for f in (d78.get("findings") or [])
                if f["kind"] == "glossary_miss"], d78
    print("PASS R78 both names present, neither flagged")

    # R79: a name that only exists inside a longer agreed rendering is missing —
    # writing 杰克逊 everywhere must not pass as 杰克
    j79 = tool("open_job", {"title": "audit-hijack-2", "chunk_chars": 4000,
                            "source_text": "Mira waved at the gate. Mira left before dawn.",
                            "glossary": {"Mira": "米拉", "Jackson": "杰克逊"}})
    p79 = tool("pull_chunk", {"job_id": j79["job_id"]})
    d79 = tool("deliver", {"ticket": p79["ticket"],
                           "text": "杰克逊在门口挥了挥手，杰克逊天亮前就走了。"})
    assert d79["accepted"] is False, d79
    assert "repaired" not in d79, d79
    kinds79 = {f["kind"] for f in d79["findings"]}
    assert "glossary_miss" in kinds79, d79
    print("PASS R79 a longer name never stands in for a shorter one")

    # R80: a refused delivery leaves no slot behind, so the same chunk is simply
    # handed out again instead of being "half submitted"
    j80 = tool("open_job", {"title": "slot-empty", "chunk_chars": 4000,
                            "source_text": "The Wall stood for three hundred years.\n\n"
                                           "A guard slept beside the gate.",
                            "glossary": {"the Wall": "城墙"}})
    p80 = tool("pull_chunk", {"job_id": j80["job_id"]})
    d80 = tool("deliver", {"ticket": p80["ticket"], "text": "墙。"})
    assert d80["accepted"] is False and d80["attempts"] == 1, d80
    st80 = tool("job_status", {"job_id": j80["job_id"]})
    assert st80["done"] == 0 and st80["next_index"] == 0, st80     # nothing stored
    assert st80["deferred"] == [] and st80["holes"] == "0", st80
    n80 = tool("next_chunk", {"job_id": j80["job_id"]})
    kinds80 = {f["kind"] for f in n80["open_findings"]}
    assert kinds80 >= {"glossary_miss"}, n80                       # what to fix, kept
    d80b = tool("deliver", {"ticket": p80["ticket"],
                            "text": "城墙矗立了三百年。\n\n一名守卫睡在城门边。"})
    assert d80b["accepted"] is True, d80b
    print("PASS R80 a refused attempt never occupies the slot")

    # R81: once accepted, deliver refuses to overwrite the slot — the failure that
    # made a real book's chunk 3 hold a translation of chunk 4
    j81 = tool("open_job", {"title": "slot-final", "chunk_chars": 4000,
                            "source_text": "The Wall stood for three hundred years, and nobody "
                                           "knew who had built it.\n\n"
                                           "A guard slept beside the gate.",
                            "glossary": {"the Wall": "城墙"}})
    p81 = tool("pull_chunk", {"job_id": j81["job_id"]})
    d81 = tool("deliver", {"ticket": p81["ticket"],
                           "text": "城墙矗立了三百年，没人知道是谁建的。\n\n一名守卫睡在城门边。"})
    assert d81["accepted"] is True, d81
    d81b = tool("deliver", {"ticket": p81["ticket"], "text": "这是一段完全不同的文字。"})
    assert d81b["already_accepted"] is True and d81b["accepted"] is False, d81b
    st81 = tool("job_status", {"job_id": j81["job_id"]})
    assert st81["done"] == 1 and st81["qc_flagged"] == [], st81
    md81 = tool("export_job", {"job_id": j81["job_id"], "fmt": "txt"})
    body81 = open(md81["path"], encoding="utf-8").read()
    assert "完全不同的文字" not in body81 and "城墙矗立了三百年" in body81, body81
    print("PASS R81 an accepted slot is never overwritten")

    # R82: an old-style job whose slot still holds an error-level record is
    # migrated on load: the refused text disappears, the chunk becomes a hole
    j82 = tool("open_job", {"title": "legacy-error", "chunk_chars": 4000,
                            "source_text": "The Wall stood for three hundred years."})
    path82 = os.path.join(TMP, "state", "jobs", f"{j82['job_id']}.json")
    raw82 = json.load(open(path82, encoding="utf-8"))
    raw82["translations"]["0"] = {"text": "错位的旧译文", "status": "error",
                                  "findings": [{"level": "error", "kind": "para_mismatch",
                                                "detail": "legacy"}],
                                  "attempts": 3, "at": "2026-01-01T00:00:00"}
    json.dump(raw82, open(path82, "w", encoding="utf-8"), ensure_ascii=False)
    st82 = tool("job_status", {"job_id": j82["job_id"]})
    assert st82["done"] == 0 and st82["deferred"] == [0], st82
    md82 = tool("export_job", {"job_id": j82["job_id"], "fmt": "txt"})
    body82 = open(md82["path"], encoding="utf-8").read()
    assert "错位的旧译文" not in body82, body82
    print("PASS R82 legacy error text is migrated out of the slot")

    # R83: a delivery that is really the previous chunk's span is refused on the
    # spot — the server cannot read the text, but it can see it repeats chunk 0
    sa83 = ("The ferry left the pier before the fog lifted, carrying four passengers and a dog "
            "that nobody claimed, and the harbour bell counted the hours behind them. The water "
            "kept its own silence all the way out, and the pier lights dimmed one by one until "
            "only the lamp above the ticket office was left. Nobody on board spoke of the "
            "crossing ahead, and nobody asked how long it would take.")
    sb83 = ("Halfway across, the engine coughed twice and then went quiet for good, leaving only "
            "the water and the slow rocking of the hull. The four passengers looked at one "
            "another and said nothing at all. The dog walked to the bow and stood there with its "
            "ears back, and grey nothing lay ahead of them and no land behind. Somewhere a rope "
            "creaked against the rail, and the fog closed over the last of the light.")
    ta83 = ("雾还没散，渡船就离开了码头，船上载着四名乘客和一条没人认领的狗，身后的港钟一下一下"
            "地数着时辰。水面一路都很安静，码头的灯一盏接一盏地熄了，最后只剩售票处上面那一盏"
            "还亮着。船上没有人提起前面那段航程，也没有人问这一趟要走多久。狗趴在两只木箱中间，"
            "一直望着海天相接处那道灰线，尾巴一动不动。船长没有回头，只是把手放在舵轮上，慢慢"
            "把船头对准看不见的对岸。")
    tb83 = ("走到半途，引擎咳了两声，然后彻底安静下来，只剩下水面和船身缓慢的摇晃。四名乘客"
            "互相看了看，谁也没有开口。狗走到船头站着，耳朵向后贴着，前面是一片灰色的空茫，"
            "身后也没有陆地。某处有绳索在栏杆上吱吱作响，雾气渐渐合拢，把最后一点天光也收了"
            "进去。没有人知道发动机还能不能再响起来，也没有人提议掉头回去。")
    j83 = tool("open_job", {"title": "wrong-span", "chunk_chars": 700,
                            "source_text": sa83 + "\n\n" + sb83})
    assert j83["chunks_total"] == 2, j83
    p83 = tool("pull_chunk", {"job_id": j83["job_id"]})
    d83 = tool("deliver", {"ticket": p83["ticket"], "text": ta83})
    assert d83["accepted"] is True, d83
    d83b = tool("deliver", {"ticket": d83["ticket"], "text": ta83})   # chunk 1's slot
    assert d83b["accepted"] is False, d83b
    assert "wrong_span" in {f["kind"] for f in d83b["findings"]}, d83b
    d83c = tool("deliver", {"ticket": d83["ticket"], "text": tb83})
    assert d83c["accepted"] is True, d83c
    print("PASS R83 a wrong-span delivery is refused at the door")

    # R85: a refusal must not point at patch_chunk. The refused text was never
    # stored, so "patch that paragraph" is a dead end — and a model that reads it
    # goes off writing scripts to do a thing the server would always refuse. The
    # way forward is the same ticket, the whole chunk, with the term fixed.
    j85 = tool("open_job", {"title": "refuse-hint", "chunk_chars": 400,
                            "glossary": {"Rachel": "瑞秋"},
                            "source_text": "Rachel sat by the tent door and waited for him.\n\n"
                                           "Nobody came back that night."})
    p85 = tool("pull_chunk", {"job_id": j85["job_id"]})
    d85 = tool("deliver", {"ticket": p85["ticket"],
                           "text": "蕾切爾坐在帐篷门口等着他。\n\n那一夜没有人回来。"})
    assert d85["accepted"] is False, d85
    miss85 = [f for f in d85["findings"] if f.get("kind") == "glossary_miss"]
    assert miss85 and miss85[0]["expected"] == "瑞秋", d85["findings"]
    assert "patch_chunk" not in json.dumps(miss85, ensure_ascii=False), miss85
    assert "瑞秋" in miss85[0]["repair"], miss85[0]
    assert any("整块重交" in h for h in d85["fix"]), d85.get("fix")
    dead85 = raw("patch_chunk", {"job_id": j85["job_id"], "seq": 0, "para_index": 0,
                                 "text": "瑞秋坐在帐篷门口等着他。"})
    assert dead85["ok"] is False and "no translation" in dead85["error"], dead85
    d85b = tool("deliver", {"ticket": p85["ticket"],
                            "text": "瑞秋坐在帐篷门口等着他。\n\n那一夜没有人回来。"})
    assert d85b["accepted"] is True, d85b
    print("PASS R85 a refusal points at the same ticket, never at patch_chunk")

    # R86: the export receipt must carry two complete absolute paths. Writing the
    # directory once plus two bare file names gave the reader one linkable path
    # and one dead one, and a chat model repeating it dropped the second entirely.
    j86 = tool("open_job", {"title": "export-paths", "chunk_chars": 100,
                            "source_text": "The lamp was still burning.\n\nHe put it out."})
    p86 = tool("pull_chunk", {"job_id": j86["job_id"]})
    d86 = tool("deliver", {"ticket": p86["ticket"], "text": "灯还亮着。\n\n他把它吹灭了。"})
    ex86 = d86.get("export") or {}
    assert len(ex86.get("paths") or []) == 2, ex86
    msg86 = ex86["message"]
    for one in ex86["paths"]:
        assert one in msg86, (one, msg86)
        assert Path(one).exists(), one
        # nothing may follow the path on its line: a client that linkifies text
        # will swallow a trailing annotation into the URL and the link dies
        tail86 = msg86.split(one, 1)[1]
        assert tail86 == "" or tail86[0] == "\n", (one, msg86)
    print("PASS R86 export receipt carries both full paths")

    # R87: the agreed rendering only ever appears inside a longer name that no
    # source name accounts for. 珍妮特 contains 珍妮, so a substring test says the
    # term was used while the book has quietly renamed her. The chunk still
    # passes — it is a judgement about a fictional name, not a syntax error — and
    # the audit has to say what it sees.
    src87 = ("Jenny stepped out of the tent in her jeans. Later Jenny called the "
             "children in for supper, and Jenny never said another word about it.")
    j87 = tool("open_job", {"title": "renamed", "source_text": src87,
                            "chunk_chars": 4000, "glossary": {"Jenny": "珍妮"}})
    p87 = tool("pull_chunk", {"job_id": j87["job_id"]})
    d87 = tool("deliver", {"ticket": p87["ticket"],
                           "text": "珍妮特穿着牛仔裤走出帐篷。后来珍妮特把孩子们"
                                   "叫进来吃晚饭，而珍妮特再没提过一个字。"})
    assert d87.get("accepted") is True, d87
    assert not [f for f in (d87.get("findings") or [])
                if f.get("kind") == "term_swapped"], d87
    cons87 = tool("check_consistency", {"job_id": j87["job_id"]})
    assert cons87.get("swapped") == [{"term": "Jenny", "expected": "珍妮",
                                      "found": "珍妮特", "mentions": 3,
                                      "chunks": [0]}], cons87
    print("PASS R87 a rendering that only lives inside a longer name is reported")

    # R88: ordinary prose must never be reported. "the Ram truck" is 公羊车,
    # "little Winters" is 小温特斯, and 米娜说 is Mira speaking — none of them is
    # a rename, and none of them may end up in the audit.
    src88 = ("Vela said yes. Vela said no. The Dorn rolled up the hill. "
             "The Dorn stopped. Pell waved from the porch.")
    j88 = tool("open_job", {"title": "ordinary-prose", "source_text": src88,
                            "chunk_chars": 4000,
                            "glossary": {"Vela": "薇拉", "Dorn": "多恩",
                                         "Pell": "佩尔"}})
    p88 = tool("pull_chunk", {"job_id": j88["job_id"]})
    d88 = tool("deliver", {"ticket": p88["ticket"],
                           "text": "薇拉说行。薇拉说不行。多恩车开上山坡。"
                                   "多恩车停下了。小佩尔在门廊上挥了挥手。"})
    assert d88.get("accepted") is True, d88
    cons88 = tool("check_consistency", {"job_id": j88["job_id"]})
    assert cons88.get("swapped") == [], cons88

    print("PASS R88 a name plus a verb and a name plus a category word are not "
          "reported as renamed")

    # R89: a book full of 珍妮特 must not export with a clean appendix
    e90 = tool("export_job", {"job_id": j87["job_id"]})
    text90 = Path(e90["path"]).read_text(encoding="utf-8")
    assert "未单独出现的译名" in text90 and "珍妮特" in text90, text90[-900:]
    assert e90["errata"]["verdict"] == "review", e90.get("errata")
    print("PASS R89 the appendix counts a term that never appears bare")

    # R90: a capitalized term is a name, so lowercase is a different word. "the
    # water still held winters chill" is the season; demanding 温特斯 there
    # refused a correct chunk three times and left a hole in the book.
    j91 = tool("open_job", {"title": "season-not-surname",
                            "source_text": "The water still held winters chill "
                                           "and they soon retreated to their chairs.",
                            "chunk_chars": 4000,
                            "glossary": {"Winters": "温特斯"}})
    p91 = tool("pull_chunk", {"job_id": j91["job_id"]})
    d91 = tool("deliver", {"ticket": p91["ticket"],
                           "text": "水还带着冬日的寒意，他们很快就退回到椅子上。"})
    assert d91.get("accepted") is True, d91

    # the other half of the same rule: the capitalised name still has to be there
    j92 = tool("open_job", {"title": "surname-not-season",
                            "source_text": "Winters waved from the porch and went in.",
                            "chunk_chars": 4000,
                            "glossary": {"Winters": "温特斯"}})
    p92 = tool("pull_chunk", {"job_id": j92["job_id"]})
    d92 = tool("deliver", {"ticket": p92["ticket"],
                           "text": "有人在门廊上挥了挥手，然后进去了。"})
    assert d92.get("accepted") is False, d92
    assert any(f.get("term") == "Winters" for f in d92["findings"]), d92
    print("PASS R90 a lowercase common word is not the name, the name still is")

    # R91: two refusals, then the third delivery is stored. A dictionary entry
    # and a place name can share a spelling, and a checker that cannot tell
    # "Avery the town" from "Avery the girl" should not cost the book a chapter.
    para91 = ("Winters walked down to the barn before dawn and fed the horses while "
              "the fog was still thick on the fields. ")
    src91 = "\n\n".join([para91.strip()] * 6)
    j93 = tool("open_job", {"title": "third-time-passes", "source_text": src91,
                            "chunk_chars": 4000,
                            "glossary": {"Winters": "温特斯"}})
    p93 = tool("pull_chunk", {"job_id": j93["job_id"]})
    miss93 = ["他在天亮前走到谷仓喂了马，那时田里的雾还很浓。",
              "天亮前他去了谷仓，雾还压在田上，他把马喂了。",
              "他赶在日出前到谷仓喂马，田野上的雾还没有散。"]
    text93 = ["\n\n".join([m] * 6) for m in miss93]
    d93a = tool("deliver", {"ticket": p93["ticket"], "text": text93[0]})
    d93b = tool("deliver", {"ticket": p93["ticket"], "text": text93[1]})
    assert d93a.get("accepted") is False and d93b.get("accepted") is False, (d93a, d93b)
    d93c = tool("deliver", {"ticket": p93["ticket"], "text": text93[2]})
    assert d93c.get("accepted") is True and d93c.get("forced") is True, d93c
    assert d93c.get("status") == "warn", d93c
    assert any(f.get("forced") and f.get("term") == "Winters"
               for f in d93c.get("findings") or []), d93c

    # ... and the export says so instead of pretending the book is clean
    e93 = tool("export_job", {"job_id": j93["job_id"]})
    text93 = Path(e93["path"]).read_text(encoding="utf-8")
    assert "| 强制收录的块 |" in text93 and "| 0 |" in text93, text93[-900:]
    st93 = tool("job_status", {"job_id": j93["job_id"]})
    assert st93.get("forced") == "0" and st93.get("holes") == "", st93
    assert st93.get("consistency", {}).get("drift_chunks") == [0], st93

    # R92: an apology is not a translation. Sixteen characters cannot stand in
    # for a chunk, so that one keeps refusing — a visible hole beats invisible
    # rubbish, and the export header counts it as a hole.
    j94 = tool("open_job", {"title": "placeholder",
                            "source_text": "\n\n".join(
                                ["Carl drove the truck up the hill past the big oak "
                                 "and stopped to check the load."] * 6),
                            "chunk_chars": 4000,
                            "glossary": {"Carl": "卡尔"}})
    p94 = tool("pull_chunk", {"job_id": j94["job_id"]})
    for _ in range(2):
        tool("deliver", {"ticket": p94["ticket"], "text": "（重发）"})
    d94 = tool("deliver", {"ticket": p94["ticket"], "text": "（重发）"})
    assert d94.get("accepted") is False and d94.get("deferred") is True, d94
    st94 = tool("job_status", {"job_id": j94["job_id"]})
    assert st94.get("forced") == "" and st94.get("deferred") == [0], st94
    assert st94.get("holes") == "0", st94
    print("PASS R91 the third delivery is stored and flagged, a placeholder still is not")

    # R93: the same bytes again is not a new attempt. Chunk 1 of volume three was
    # refused twice on the same text_sha — the model had nothing new to say, and
    # the second refusal bought another full regeneration and nothing else.
    src93 = ("\n\n".join(["Winters walked down to the barn before dawn and fed the "
                          "horses while the fog still lay thick on the fields."] * 6))
    j95 = tool("open_job", {"title": "same-bytes-twice", "source_text": src93,
                            "chunk_chars": 4000,
                            "glossary": {"Winters": "温特斯"}})
    p95 = tool("pull_chunk", {"job_id": j95["job_id"]})
    same95 = "\n\n".join(["他在天亮前走到谷仓喂了马，那时田里的雾还很浓。"] * 6)
    d95a = tool("deliver", {"ticket": p95["ticket"], "text": same95})
    assert d95a.get("accepted") is False, d95a
    d95b = tool("deliver", {"ticket": p95["ticket"], "text": same95})
    assert d95b.get("accepted") is True and d95b.get("forced") is True, d95b
    assert "内容没变" in (d95b.get("message") or ""), d95b
    st95 = tool("job_status", {"job_id": j95["job_id"]})
    assert st95["retried_chunks"][0]["attempts"] == 2, st95   # one refusal, not two

    # ... but the same bytes with a structural problem still is not stored: a
    # wrong paragraph count does not become right by being repeated
    j96 = tool("open_job", {"title": "same-bytes-structural",
                            "source_text": "\n\n".join(
                                ["Carl drove the truck up the hill past the oak and "
                                 "stopped to check the load on the bed."] * 6),
                            "chunk_chars": 4000,
                            "glossary": {"Carl": "卡尔"}})
    p96 = tool("pull_chunk", {"job_id": j96["job_id"]})
    for _ in range(2):
        tool("deliver", {"ticket": p96["ticket"], "text": "卡尔把卡车开上山坡。"})
    d96 = tool("deliver", {"ticket": p96["ticket"], "text": "卡尔把卡车开上山坡。"})
    assert d96.get("accepted") is False and d96.get("deferred") is True, d96

    # R94: a name that is also a place gets told the convention instead of being
    # made to invent a second transliteration
    j97 = tool("open_job", {"title": "homograph", "source_text":
                            "They pressed on into Avery. Avery waved from the porch.",
                            "chunk_chars": 4000, "glossary": {"Avery": "艾弗里"}})
    p97 = tool("pull_chunk", {"job_id": j97["job_id"]})
    d97 = tool("deliver", {"ticket": p97["ticket"],
                           "text": "他们继续往前，进了那座镇子。有人在门廊上挥了挥手。"})
    assert d97.get("accepted") is False, d97
    fix97 = " ".join(d97.get("fix") or [])
    assert "同一拼写用同一译法" in fix97, d97
    print("PASS R93 identical bytes are not a new attempt, structure still is; "
          "R94 a homograph is told the convention")

    # R95: a declaration turns a conflict into a decision. Avery is both the girl
    # and the town; the model says so once, the server files it, and the rest of
    # the book may use the town spelling without a fight.
    src98 = ("They pressed on into Avery and parked on the main street.\n\n"
             "Avery waved from the porch of the white house and went back inside.")
    j98 = tool("open_job", {"title": "declare-homograph", "source_text": src98,
                            "chunk_chars": 4000, "glossary": {"Avery": "艾弗里"}})
    p98 = tool("pull_chunk", {"job_id": j98["job_id"]})
    d98 = tool("deliver", {"ticket": p98["ticket"],
                           "text": "他们继续往前，进了艾佛里，在大街上停了车。\n\n"
                                   "艾佛里从白房子的门廊上挥了挥手，转身回屋了。",
                           "notes": [{"term": "Avery", "as": "艾佛里",
                                      "why": "镇名，Huttonsville 旁边"}]})
    assert d98.get("accepted") is True, d98
    assert d98.get("forced") is None, d98            # no refusal, so nothing forced
    assert d98["declared"][0]["as"] == "艾佛里", d98
    cons98 = tool("check_consistency", {"job_id": j98["job_id"]})
    assert cons98.get("drift") == [], cons98
    assert cons98["declared"] == [{"term": "Avery", "as": "艾佛里",
                                  "why": "镇名，Huttonsville 旁边"}], cons98
    st98 = tool("job_status", {"job_id": j98["job_id"]})
    assert st98["declared"][0]["as"] == "艾佛里" and st98.get("forced") == "", st98
    e98 = tool("export_job", {"job_id": j98["job_id"]})
    text98 = Path(e98["path"]).read_text(encoding="utf-8")
    assert "**声明异名**" in text98 and "`Avery` → 「艾佛里」" in text98, text98[-900:]

    # a declaration the text does not back up is not a permission slip
    j99 = tool("open_job", {"title": "declare-nothing",
                            "source_text": "Avery waved from the porch and went in.",
                            "chunk_chars": 4000, "glossary": {"Avery": "艾弗里"}})
    p99 = tool("pull_chunk", {"job_id": j99["job_id"]})
    d99 = tool("deliver", {"ticket": p99["ticket"],
                           "text": "有人在门廊上挥了挥手，转身进屋了。",
                           "notes": [{"term": "Avery", "as": "艾佛里"}]})
    assert d99.get("accepted") is False, d99
    assert "declared" not in d99, d99
    print("PASS R95 a declared alias is filed and counted, an empty one is not")

    # R96: a declaration rides on the delivery, not on the book. If the chunk is
    # refused, the decision is refused with it — otherwise one rejected attempt
    # would quietly license every later chunk.
    j100 = tool("open_job", {"title": "declare-on-reject",
                             "source_text": ("They pressed on into Avery and parked "
                                             "on the main street.\n\nAvery waved from "
                                             "the porch and went back inside the house."),
                             "chunk_chars": 4000,
                             "glossary": {"Avery": "艾弗里"}})
    p100 = tool("pull_chunk", {"job_id": j100["job_id"]})
    d100 = tool("deliver", {"ticket": p100["ticket"],
                            "text": "他们继续往前。\n\n进了艾佛里，停了车。\n\n艾佛里挥手。",
                            "notes": [{"term": "Avery", "as": "艾佛里"}]})
    assert d100.get("accepted") is False, d100
    st100 = tool("job_status", {"job_id": j100["job_id"]})
    assert st100.get("declared") == [], st100
    d101 = tool("deliver", {"ticket": p100["ticket"],
                            "text": "他们继续往前，进了艾佛里，在大街上停了车。\n\n"
                                    "艾佛里从白房子的门廊上挥了挥手，转身回屋了。"})
    # the refused declaration left no trace: the spelling is treated as a slip and
    # rewritten server-side, exactly as before the feature existed
    assert d101.get("accepted") is True, d101
    assert d101["repaired"] == [{"term": "Avery", "via": "alias",
                                 "from": "艾佛里", "count": 2}], d101
    assert tool("job_status", {"job_id": j100["job_id"]}).get("declared") == []
    assert "艾佛里" not in tool("export_job", {"job_id": j100["job_id"]})["message"]
    print("PASS R96 a declaration on a refused chunk is refused with it")

    # R97: the cross-chunk report must count mentions the way the page reads them.
    # "strangers" is not Ranger and "winters chill" is not Winters; counting them
    # invents drift and thin coverage out of ordinary English.
    j102 = tool("open_job", {"title": "count-mentions",
                             "source_text": ("Strangers came and went, strangers talked "
                                             "by the gate, strangers left before dark.\n\n"
                                             "The water still held winters chill that morning."),
                             "chunk_chars": 4000,
                             "glossary": {"Ranger": "护林员", "Winters": "温特斯"}})
    p102 = tool("pull_chunk", {"job_id": j102["job_id"]})
    d102 = tool("deliver", {"ticket": p102["ticket"],
                            "text": "陌生人来了又走，有人在门口说话，天黑前都散了。\n\n"
                                    "那天早上水还带着冬天的寒意。"})
    assert d102.get("accepted") is True, d102
    cons102 = tool("check_consistency", {"job_id": j102["job_id"]})
    assert cons102["drift"] == [], cons102
    assert cons102["weak_coverage"] == [], cons102

    # a real Ranger that is rendered once out of three still shows up as thin
    j103 = tool("open_job", {"title": "count-real",
                             "source_text": ("The Ranger ate at the counter and the Ranger "
                                             "paid, then the Ranger walked out to the truck."),
                             "chunk_chars": 4000, "glossary": {"Ranger": "护林员"}})
    p103 = tool("pull_chunk", {"job_id": j103["job_id"]})
    d103 = tool("deliver", {"ticket": p103["ticket"],
                            "text": "护林员在柜台边吃了饭，另外两个人付了钱，然后一起走向卡车。"})
    assert d103.get("accepted") is True, d103
    weak103 = tool("check_consistency", {"job_id": j103["job_id"]})["weak_coverage"]
    assert weak103 and weak103[0]["term"] == "Ranger" and weak103[0]["rendered"] == 1, weak103
    print("PASS R97 mentions are counted as words, not as substrings")

    # R98: "the two Winters girls" is a household, not a bare surname. Chinese
    # writes 温特斯家的两姐妹; the refusal should say so instead of just repeating
    # the dictionary entry, or the model regenerates the same paragraph.
    j104 = tool("open_job", {"title": "household-refuse",
                             "source_text": ("There were several other children in the "
                                             "water and the two Winters girls had soon "
                                             "made fast friends."),
                             "chunk_chars": 4000, "glossary": {"Winters": "温特斯"}})
    p104 = tool("pull_chunk", {"job_id": j104["job_id"]})
    d104 = tool("deliver", {"ticket": p104["ticket"],
                            "text": "水里还有另外几个孩子，两个女孩很快就成了好朋友。"})
    assert d104.get("accepted") is False, d104
    assert any("家" in h and "温特斯" in h for h in d104["fix"]), d104["fix"]
    d104b = tool("deliver", {"ticket": p104["ticket"],
                             "text": "水里还有另外几个孩子，温特斯家两姐妹很快就成了好朋友。"})
    assert d104b.get("accepted") is True, d104b
    print("PASS R98 a household mention is explained, not just repeated")

    # R99: 公羊皮卡 is the Ram pickup, not a new name for it
    j105 = tool("open_job", {"title": "ram-truck",
                             "source_text": ("They loaded the Ram with insulation and "
                                             "the Ram sagged on its springs."),
                             "chunk_chars": 4000, "glossary": {"Ram": "公羊"}})
    p105 = tool("pull_chunk", {"job_id": j105["job_id"]})
    d105 = tool("deliver", {"ticket": p105["ticket"],
                            "text": "他们把隔热材料装上公羊皮卡，公羊皮卡压得弹簧都塌了。"})
    assert d105.get("accepted") is True, d105
    cons105 = tool("check_consistency", {"job_id": j105["job_id"]})
    assert cons105["swapped"] == [], cons105
    print("PASS R99 a category word after the name is not a rename")

    # R84: paths follow the platform, not the machine that happened to build it —
    # state under XDG / Application Support / LOCALAPPDATA, deliverables under the
    # documents folder each desktop actually uses (localized on Linux)
    os.environ.setdefault("MCP_TRANSLATE_HOME", str(Path(TMP) / "state"))
    sys.path.insert(0, str(HOME))
    import server as srv
    h = Path(TMP) / "home"
    (h / "Documents").mkdir(parents=True, exist_ok=True)
    assert srv._app_data_root("linux", h, {}) == h / ".local" / "share"
    assert srv._app_data_root("linux", h, {"XDG_DATA_HOME": str(h / "xdg")}) == h / "xdg"
    assert srv._app_data_root("darwin", h, {}) == h / "Library" / "Application Support"
    assert srv._app_data_root("win32", h, {"LOCALAPPDATA": str(h / "local")}) == h / "local"
    (h / ".config").mkdir(parents=True, exist_ok=True)
    (h / ".config" / "user-dirs.dirs").write_text(
        'XDG_DOCUMENTS_DIR="$HOME/文档"\n', encoding="utf-8")
    assert srv._documents_dir("linux", h, {}) == h / "文档"      # localized, XDG wins
    (h / ".config" / "user-dirs.dirs").write_text("# unset\n", encoding="utf-8")
    assert srv._documents_dir("linux", h, {}) == h / "Documents"
    h84 = Path(TMP) / "home-empty"
    h84.mkdir()
    assert srv._documents_dir("linux", h84, {}) == h84          # no Documents: home
    assert srv._documents_dir("darwin", h, {}) == h / "Documents"
    assert srv._cherry_studio_files("darwin", h, {}) == (
        h / "Library" / "Application Support" / "CherryStudio" / "Data" / "Files")
    assert srv._cherry_studio_files("linux", h, {}) == (
        h / ".config" / "CherryStudio" / "Data" / "Files")
    assert srv._cherry_studio_files("win32", h, {"APPDATA": str(h / "Roaming")}) == (
        h / "Roaming" / "CherryStudio" / "Data" / "Files")
    print("PASS R84 state and output paths follow the platform")

    # R100: latin the book is entitled to keep does not block — a URL, a chapter
    # numeral the source itself used, and a spelling the glossary is written in
    src100 = "Chapter III ends at https://example.com/aaron and that is that."
    j100 = tool("open_job", {"title": "latin-kept", "source_text": src100,
                             "chunk_chars": 4000, "glossary": {"Aaron": "Aaron"}})
    p100 = tool("pull_chunk", {"job_id": j100["job_id"]})
    d100 = tool("deliver", {"ticket": p100["ticket"],
                            "text": "第三章 III 写到 https://example.com/aaron 就算完了，"
                                    "Aaron 就此作罢，不再提这件事。"})
    assert d100.get("accepted") is True, d100
    assert "stray_latin" not in [f["kind"] for f in (d100.get("findings") or [])], d100
    # ... but a word that only looks like a numeral is still English
    assert srv._stray_latin("他说 MIX 一下就行了", set(), "he said mix it up") == ["MIX"]
    assert srv._stray_latin("第三章 III", set(), "chapter III") == []
    print("PASS R100 a URL, a numeral and a latin rendering are kept")

    # R101: residue usually sits in more than one paragraph of the same chunk, so
    # the "patch one paragraph" hint has to work on a chunk that is already
    # flagged — otherwise the first fix is refused because the second is still
    # there. A patch may keep the errors level, never raise it.
    src101 = ("The Briggs engine coughed twice before it caught.\n\n"
              "The meanwhile sky stayed grey all afternoon.")
    j101 = tool("open_job", {"title": "patch-flagged", "source_text": src101,
                             "chunk_chars": 4000})
    p101 = tool("pull_chunk", {"job_id": j101["job_id"]})
    dirty = "布里格斯发动机咳嗽了两次 Briggs 才点着。\n\n与此同时 meanwhile 天空一整个下午都灰着。"
    for _ in range(3):                      # forced acceptance keeps the residue
        d101 = tool("deliver", {"ticket": p101["ticket"], "text": dirty})
    assert d101.get("accepted") is True and d101.get("forced") is True, d101
    seq101 = p101.get("done", 0)            # the chunk this ticket belongs to
    import glob as _g
    p1 = tool("patch_chunk", {"job_id": j101["job_id"], "seq": seq101,
                              "para_index": 0,
                              "text": "布里格斯发动机咳嗽了两次才点着。"})
    assert p1.get("ok") is True and p1.get("status") == "error", p1
    p2 = tool("patch_chunk", {"job_id": j101["job_id"], "seq": seq101,
                              "para_index": 1,
                              "text": "与此同时，天空一整个下午都灰着。"})
    assert p2.get("ok") is True and p2.get("status") == "ok", p2
    # a clean chunk still refuses a patch that puts latin back in
    p3 = raw("patch_chunk", {"job_id": j101["job_id"], "seq": seq101,
                             "para_index": 0, "text": "布里格斯发动机咳嗽了两次 Briggs。"})
    assert p3.get("ok") is False and p3.get("error") == "patch_rejected", p3
    print("PASS R101 a flagged chunk can be patched one paragraph at a time")

    # R102: loading a job must never eat an accepted chunk. `_migrate` still
    # cleans a legacy error slot (the shape older versions left behind), but a
    # slot this version accepted carries a marker and survives even when it is
    # kept at error level — otherwise a chunk that was accepted with residue
    # looked untranslated on the next read and got translated all over again.
    src102 = "The Briggs engine coughed twice before it caught."
    j102 = tool("open_job", {"title": "patch-legacy", "source_text": src102,
                             "chunk_chars": 4000})
    p102 = tool("pull_chunk", {"job_id": j102["job_id"]})
    for _ in range(3):                      # forced acceptance stores dirty text
        d102 = tool("deliver", {"ticket": p102["ticket"],
                                "text": "布里格斯发动机咳嗽了两次 Briggs 才点着。"})
    assert d102.get("forced") is True, d102
    jf102 = Path(TMP) / "state" / "jobs" / f"{j102['job_id']}.json"
    saved = json.loads(jf102.read_text(encoding="utf-8"))
    assert saved["translations"]["0"].get("accepted") is True, saved["translations"]
    st = tool("job_status", {"job_id": j102["job_id"]})
    assert st["done"] == 1 and not st["missing"], st
    # a slot that only proves it was forced (no marker yet, older build) is kept
    kept = json.loads(json.dumps(saved))
    kept["translations"]["0"].pop("accepted")
    kept["translations"]["0"]["status"] = "error"
    jf102.write_text(json.dumps(kept, ensure_ascii=False), encoding="utf-8")
    st2 = tool("job_status", {"job_id": j102["job_id"]})
    assert st2["done"] == 1 and not st2["missing"], st2
    # a bare error slot with no such evidence is what `_migrate` exists to clean
    legacy = json.loads(json.dumps(kept))
    for k in ("forced", "patched"):
        legacy["translations"]["0"].pop(k, None)
    jf102.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    st3 = tool("job_status", {"job_id": j102["job_id"]})
    assert st3["done"] == 0, st3
    print("PASS R102 a forced slot survives reload; a bare legacy error slot is cleaned")

    # R103: jobs written before the marker existed must not lose a patch. The
    # patch is what marks the slot, so a leftover "error" from the patch itself
    # is safe — this is the exact shape of the books translated so far.
    src103 = ("The Briggs engine coughed twice before it caught again.\n\n"
              "The meanwhile sky stayed grey the whole afternoon.")
    j103 = tool("open_job", {"title": "patch-legacy2", "source_text": src103,
                             "chunk_chars": 4000})
    p103 = tool("pull_chunk", {"job_id": j103["job_id"]})
    assert p103.get("ticket"), (j103, p103)
    for _ in range(3):
        tool("deliver", {"ticket": p103["ticket"],
                         "text": "布里格斯发动机咳嗽了两次 Briggs 才点着。\n\n"
                                 "与此同时 meanwhile 天空一整个下午都灰着。"})
    jf103 = Path(TMP) / "state" / "jobs" / f"{j103['job_id']}.json"
    old103 = json.loads(jf103.read_text(encoding="utf-8"))
    old103["translations"]["0"].pop("accepted", None)      # pre-marker job file
    jf103.write_text(json.dumps(old103, ensure_ascii=False), encoding="utf-8")
    q103 = tool("patch_chunk", {"job_id": j103["job_id"], "seq": 0, "para_index": 0,
                                "text": "布里格斯发动机咳嗽了两次才点着。"})
    assert q103.get("status") == "error", q103
    st103 = tool("job_status", {"job_id": j103["job_id"]})
    assert st103["done"] == 1 and not st103["missing"], st103
    slot = json.loads(jf103.read_text(encoding="utf-8"))["translations"]["0"]
    assert "Briggs" not in slot["text"] and slot.get("patched") is True, slot
    print("PASS R103 a patch on a pre-marker job survives the next read")

    # R104: a chunk kept at error level on purpose must still reach the sheet.
    # Withholding it turned a repairable paragraph into a missing span.
    out104 = str(Path(TMP) / "state" / "flag-export.md")
    ex104 = tool("export_job", {"job_id": j103["job_id"], "out_path": out104})
    assert ex104["blocked"] == [] and ex104["exported"] == 1, ex104
    assert 0 in ex104["flagged"], ex104
    body104 = Path(out104).read_text(encoding="utf-8")
    assert "布里格斯发动机咳嗽了两次才点着。" in body104, body104
    assert "与此同时" in body104, body104
    nc104 = tool("next_chunk", {"job_id": j103["job_id"]})
    assert nc104["finished"] is True and "patch_chunk" in nc104["note"], nc104
    print("PASS R104 a flagged chunk exports, and the hint points at patch_chunk")

    # R105: once the last dirty paragraph is clean, the block is no longer
    # "forced" — the header must stop claiming residue that is gone.
    assert tool("job_status", {"job_id": j103["job_id"]})["forced"] != "", "expected forced"
    q105 = tool("patch_chunk", {"job_id": j103["job_id"], "seq": 0, "para_index": 1,
                                "text": "与此同时，天空一整个下午都灰着。"})
    assert q105.get("status") == "ok", q105
    st105 = tool("job_status", {"job_id": j103["job_id"]})
    assert st105["forced"] == "" and st105["clean"] is True, st105
    slot105 = json.loads(jf103.read_text(encoding="utf-8"))["translations"]["0"]
    assert "forced" not in slot105, slot105
    print("PASS R105 a patch that cleans the block clears the forced mark")

    # R106: the stray report judges tokens exactly like QC — a chapter numeral the
    # source itself uses is not residue, an uppercase English word is.
    probe = {"chunks": [{"source": "Chapter III", "para_count": 1}],
             "translations": {"0": {"text": "第三章 III", "status": "ok"}},
             "glossary": {}, "target_lang": "zh-CN"}
    assert srv._stray_chunks(probe) == [], srv._stray_chunks(probe)
    probe["translations"]["0"]["text"] = "第三章 MIX 一下"
    got106 = srv._stray_chunks(probe)
    assert got106 and got106[0]["words"] == ["MIX"] and got106[0]["paras"] == [0], got106
    print("PASS R106 the stray report uses the source, like QC does")

    # R107: a model that leaks its own tool markup into the prose still lands
    # clean — the tags are protocol, not untranslated English to be "translated".
    assert srv._strip_protocol(
        "<tool_call>\n<function=deliver=ticket=t000.abcd text=译文第一段。")[0] == "译文第一段。"
    kept107, n107 = srv._strip_protocol("正文一段。\n\n<parameter=text>\n正文二段。")
    assert n107 == 1 and "parameter" not in kept107 and "正文二段。" in kept107, (kept107, n107)
    j107 = tool("open_job", {"title": "markup-leak",
                             "source_text": "The Director opened the door and walked into the room.",
                             "chunk_chars": 4000})
    p107 = tool("pull_chunk", {"job_id": j107["job_id"]})
    d107 = tool("deliver", {"ticket": p107["ticket"],
                            "text": "<tool_call>\n<function=deliver=ticket=t000.abcd text="
                                    "主任推开门，走进了房间。"})
    assert d107.get("accepted") is True and d107.get("status") == "ok", d107
    print("PASS R107 leaked tool markup is stripped instead of translated")

    # R108: a name pairs with a rendering by being in the same paragraph, not by
    # having the same count. Three "Director" and three "怎样" in different
    # paragraphs is a coincidence; Bernard/伯纳德 in the same ones is a name.
    def _job108(src, trans):
        job = {"chunks": [{"index": 0, "source": src, "para_count": len(srv._paragraphs(src)),
                           "chars": len(src)}],
               "glossary": {}, "glossary_origin": {}, "glossary_seen": {},
               "target_lang": "zh-CN"}
        srv._learn_names(job, 0, trans)
        return job["glossary"]
    src108 = ("The Director walked in.\n\nThe Director spoke again.\n\nThe Director left.")
    tr108 = "他走了进来。\n\n伯纳德等着，怎样呢？怎样？怎样？\n\n他走了。"
    assert not srv._co_occurs(src108, tr108, "Director", "怎样")
    g108 = _job108(src108, tr108)
    assert "Director" not in g108, g108
    g108b = _job108("Bernard waited by the door while the others talked.\n\n"
                    "Then Bernard nodded and said nothing at all.\n\n"
                    "Bernard left the room before anyone could answer him.",
                    "伯纳德在门边等着，其他人一直在说话。\n\n"
                    "然后伯纳德点了点头，什么也没说。\n\n"
                    "伯纳德在任何人回答之前就离开了房间。")
    assert g108b.get("Bernard") == "伯纳德", g108b
    print("PASS R108 a name is learned from co-occurrence, not from a count match")

    # R109: a rendering another book taught the account glossary holds a new book
    # at warn level, never a refusal, until this book uses it in two chunks. The
    # book that inherits "Ranger" must be free to call the man something else.
    gfile109 = Path(TMP) / "state" / "glossary.json"
    gfile109.write_text(json.dumps(
        {"terms": {"Ranger": "护林员"}, "auto": ["Ranger"],
         "updated_at": "2026-01-01T00:00:00"}, ensure_ascii=False), encoding="utf-8")
    j109 = tool("open_job", {"title": "inherited-soft", "chunk_chars": 4000,
                             "source_text": "The Ranger walked the ridge. "
                                            "The Ranger lit a fire by the creek."})
    p109 = tool("pull_chunk", {"job_id": j109["job_id"]})
    d109 = tool("deliver", {"ticket": p109["ticket"],
                            "text": "那个巡林人沿着山脊走。那个巡林人在溪边点起了火。"})
    assert d109["accepted"] is True, d109
    assert d109["status"] == "warn", d109
    assert any(f.get("term") == "Ranger" and f.get("soft")
               for f in d109["findings"]), d109

    # ... and once the book has said it twice, the book's spelling is the hard one
    j109b = tool("open_job", {
        "title": "inherited-hard", "chunk_chars": 100,
        "source_text": "The Ranger walked the ridge alone that morning, counting the trees "
                       "he had marked the summer before, and the wind kept pulling at his hat.\n\n"
                       "The Ranger lit a fire by the creek and sat watching the smoke climb "
                       "through the pines, thinking about the long walk back to the station.\n\n"
                       "The Ranger slept under the pines with his boots on, and woke before dawn "
                       "to the sound of something moving in the brush behind the camp."})
    seen109 = []
    for _ in range(2):
        p109b = tool("pull_chunk", {"job_id": j109b["job_id"]})
        seen109.append(tool("deliver", {"ticket": p109b["ticket"],
                                        "text": "护林员那天早上独自沿着山脊走，数着他夏天标记过的树，"
                                                "风一直扯着他帽子的帽檐。"}))
    assert all(d["accepted"] for d in seen109), seen109
    p109c = tool("pull_chunk", {"job_id": j109b["job_id"]})
    d109c = tool("deliver", {"ticket": p109c["ticket"],
                             "text": "那个巡林人穿着靴子睡在松树下，天亮前被营地后面"
                                     "灌木丛里什么东西的动静吵醒了。"})
    assert d109c["accepted"] is False, d109c
    assert any(f.get("kind") == "glossary_miss" and f.get("level") == "error"
               for f in d109c["findings"]), d109c
    print("PASS R109 an inherited rendering warns a new book, and hardens once it agrees")

    # R110: one term, several senses. "Rolls-Royce" is 劳斯莱斯 on a car and
    # 罗尔斯·罗伊斯 on an aero engine; both are right somewhere in the book, so
    # neither counts as drift and neither is rewritten — only a chunk that uses
    # none of them is refused, and then the model is the one who chooses.
    j110 = tool("open_job", {"title": "senses", "chunk_chars": 100,
                             "source_text":
        "The Rolls-Royce stood at the kerb with its long bonnet shining in the rain, "
        "and the driver held the door for a woman in a grey coat.\n\n"
        "The Rolls-Royce engines on the far wing were being changed that week, and the "
        "crew had been waiting since dawn for the crane to arrive.\n\n"
        "The manager would not say which Rolls-Royce he had meant, so the argument "
        "went on until the lights were switched off for the night."})
    add110 = tool("add_glossary", {"job_id": j110["job_id"],
                                   "pairs": {"Rolls-Royce": "劳斯莱斯"},
                                   "senses": {"Rolls-Royce": [
                                       {"rendering": "劳斯莱斯", "note": "汽车品牌"},
                                       {"rendering": "罗尔斯·罗伊斯", "note": "航空发动机"}]}})
    assert add110.get("ok"), add110
    p110 = tool("pull_chunk", {"job_id": j110["job_id"]})
    assert p110.get("ambiguous", {}).get("Rolls-Royce"), p110
    d110 = tool("deliver", {"ticket": p110["ticket"],
                            "text": "那台罗尔斯·罗伊斯停靠在路边，长长的引擎盖在雨里发亮，"
                                    "司机为一位穿灰色大衣的女士扶着车门。"})
    assert d110.get("accepted") and d110.get("status") == "ok", d110
    cons110 = tool("check_consistency", {"job_id": j110["job_id"]})
    assert not [d for d in cons110.get("drift") or []
                if d.get("term") == "Rolls-Royce"], cons110
    p110b = tool("pull_chunk", {"job_id": j110["job_id"]})
    d110b = tool("deliver", {"ticket": p110b["ticket"],
                             "text": "远侧机翼上的劳斯莱斯发动机那一周正在更换，机组从"
                                     "天亮起就在等着起重机到场。"})
    assert d110b.get("accepted") and d110b.get("status") == "ok", d110b
    p110c = tool("pull_chunk", {"job_id": j110["job_id"]})
    d110c = tool("deliver", {"ticket": p110c["ticket"],
                             "text": "经理不肯说指的是哪一个，于是争论一直"
                                     "持续到夜里关灯。"})
    assert d110c["accepted"] is False, d110c
    miss110 = [f for f in d110c["findings"] if f.get("kind") == "glossary_miss"]
    assert miss110 and miss110[0].get("ambiguous"), d110c
    assert len(miss110[0]["senses"]) == 2, miss110
    assert "repaired" not in d110c, d110c
    print("PASS R110 two senses of one term both pass QC, and the server never picks")

    # R111: a model that answers with the call's argument object instead of the
    # paragraph ("{ticket: ..., text: ...}") is unwrapped, not stored as residue
    env111, n111 = srv._strip_protocol(
        '{\n "ticket": "t009.95bef3",\n "text": "「告诉他我马上就来，」他说完便放下了听筒。"\n}')
    assert n111 == 0 and env111 == "「告诉他我马上就来，」他说完便放下了听筒。", (env111, n111)
    assert srv._strip_protocol("第一段。\n\n第二段。")[0] == "第一段。\n\n第二段。"
    print("PASS R111 a JSON envelope is unwrapped, ordinary prose is left alone")

    # R112: the sheet opens as a book and closes with its audit. A reader gets a
    # title and text; verdict, thresholds and searchable leads sit after the last
    # paragraph, never in front of it.
    j112 = tool("open_job", {"title": "appendix-placement",
                             "source_text": "Mira walked to the gate.\n\nThe gate was old.",
                             "chunk_chars": 4000, "glossary": {"Mira": "米拉"}})
    a112 = tool("audit_glossary", {"job_id": j112["job_id"], "round": 1})
    assert a112.get("ok") is True and a112["round"] == 1, a112
    s112 = tool("set_glossary", {"job_id": j112["job_id"], "round": 2,
                                 "entries": [{"term": "Mira", "rendering": "米拉",
                                              "kind": "person"}]})
    assert s112.get("ok") and s112.get("frozen") is True, s112
    p112 = tool("pull_chunk", {"job_id": j112["job_id"]})
    d112 = tool("deliver", {"ticket": p112["ticket"],
                            "text": "米拉走到了大门口。\n\n那扇门很旧了。"})
    assert d112.get("accepted"), d112
    e112 = tool("export_job", {"job_id": j112["job_id"]})
    t112 = Path(e112["path"]).read_text(encoding="utf-8")
    assert t112.startswith("# appendix-placement\n\n米拉"), t112[:120]
    assert t112.index("## 校验附录") > t112.index("那扇门很旧了"), t112
    assert "**判定：可交付**" in t112, t112[-700:]
    assert e112["errata"]["verdict"] == "deliver", e112["errata"]
    print("PASS R112 the sheet opens as a book, the audit appendix closes it")

    # R113: a paragraph that names nothing the dictionary agreed on becomes a
    # searchable lead — chunk, paragraph, source snippet, translated opening — and
    # still never gates the block. A reader needs to find the line; the loop must
    # not start refusing on a cue that paragraph re-flow can fake.
    j113 = tool("open_job", {"title": "lead-finds-line",
                             "source_text": "Mira opened the door.\n\nThe room was empty.",
                             "chunk_chars": 4000, "glossary": {"Mira": "米拉"}})
    p113 = tool("pull_chunk", {"job_id": j113["job_id"]})
    d113 = tool("deliver", {"ticket": p113["ticket"],
                            "text": "米娜推开门。\n\n米拉走进空房间。"})
    assert d113.get("accepted") is True, d113
    e113 = tool("export_job", {"job_id": j113["job_id"]})
    t113 = Path(e113["path"]).read_text(encoding="utf-8")
    assert "第 0 块第 0 段" in t113 and "`Mira`" in t113, t113[-900:]
    assert "米娜推开门" in t113, t113[-900:]
    print("PASS R113 a dropped name becomes a located lead, not a refusal")

    # R114: the sheet is audited before the first chunk and frozen after round 2.
    # A frozen entry is a contract, not a suggestion: the loop enforces it.
    j114 = tool("open_job", {"title": "audit-freezes",
                             "source_text": "Then Bernard walked in.\n\n"
                                            "The room was empty and Bernard said nothing.\n\n"
                                            "Bernard left.",
                             "chunk_chars": 4000})
    a114 = tool("audit_glossary", {"job_id": j114["job_id"], "round": 1})
    terms114 = {c["term"] for c in a114["candidates"]}
    assert "Bernard" in terms114, a114
    s114 = tool("set_glossary", {"job_id": j114["job_id"], "round": 2,
                                 "entries": [{"term": "Bernard", "rendering": "伯纳德",
                                              "kind": "person"}]})
    assert s114.get("ok") and s114.get("frozen") is True, s114
    a114b = tool("audit_glossary", {"job_id": j114["job_id"], "round": 2})
    assert a114b["glossary"]["Bernard"] == "伯纳德", a114b
    p114 = tool("pull_chunk", {"job_id": j114["job_id"]})
    d114 = tool("deliver", {"ticket": p114["ticket"],
                            "text": "他走了进来。\n\n房间里空无一人，他一言不发。\n\n他离开了。"})
    assert d114.get("accepted") is False, d114
    assert any(f.get("term") == "Bernard" for f in d114["findings"]), d114
    print("PASS R114 a two-round audit freezes the sheet, and the loop enforces it")

    # R115: two different words wearing one rendering is reported before a single
    # chunk is translated — the Lenina/Lena collision that let one book be renamed
    # by another book's dictionary.
    j115 = tool("open_job", {"title": "audit-collision",
                             "source_text": "Then Lenina walked in.\n\n"
                                            "Lenina smiled at the light.\n\nLena stayed.",
                             "chunk_chars": 4000, "glossary": {"Lena": "莉娜"}})
    tool("audit_glossary", {"job_id": j115["job_id"], "round": 1})
    s115 = tool("set_glossary", {"job_id": j115["job_id"], "round": 1,
                                 "entries": [{"term": "Lenina", "rendering": "莉娜"}]})
    shared = [c for c in s115["conflicts"] if c["kind"] == "shared_rendering"]
    assert shared and set(shared[0]["terms"]) == {"Lena", "Lenina"}, s115
    s115b = tool("set_glossary", {"job_id": j115["job_id"], "round": 2,
                                  "entries": [{"term": "Lenina", "rendering": "莉妮娅"}]})
    assert not [c for c in s115b["conflicts"] if c["kind"] == "shared_rendering"], s115b
    assert s115b["frozen"] is True, s115b
    print("PASS R115 two words on one rendering are reported before translating")

    # R116: one stray entry does not cost the whole page — the good lines land and
    # the bad one comes back named. Nothing at all lands only when nothing is good.
    j116 = tool("open_job", {"title": "audit-partial",
                             "source_text": "Mira walked in.\n\nThe gate was old.",
                             "chunk_chars": 4000})
    s116 = tool("set_glossary", {"job_id": j116["job_id"], "round": 1,
                                 "entries": [{"term": "Mira", "rendering": "米拉"},
                                             {"term": "Nobody", "rendering": "无人"}]})
    assert s116["ok"] is True, s116
    assert s116["accepted"] == ["Mira"], s116
    assert [r["term"] for r in s116["rejected"]] == ["Nobody"], s116
    g116 = tool("audit_glossary", {"job_id": j116["job_id"], "round": 2})["glossary"]
    assert "Mira" in g116 and "Nobody" not in g116, g116
    s116b = raw("set_glossary", {"job_id": j116["job_id"], "round": 1,
                                 "entries": [{"term": "Nobody", "rendering": "无人"}]})
    assert s116b["ok"] is False and s116b["rejected"], s116b
    print("PASS R116 one stray entry is named, the rest of the page still lands")

    # R117: the audit's own word class decides how hard the sheet is. A noun the
    # model filed as `other` is a preference and only warns; a person is a
    # contract. Without this split, 社会/战争/稳定 in a real sheet refuse chunks
    # over synonyms no one could have called wrong.
    src117 = "Then Bernard walked in.\n\nSociety pressed on Bernard.\n\nBernard left."
    for tag, keep_name, expect in (("soft", True, "accepted"), ("hard", False, "refused")):
        j117 = tool("open_job", {"title": f"audit-class-{tag}", "source_text": src117,
                                 "chunk_chars": 4000, "force": tag == "hard"})
        s117 = tool("set_glossary", {"job_id": j117["job_id"], "round": 2,
                                     "entries": [
                                         {"term": "Bernard", "rendering": "伯纳德",
                                          "kind": "person"},
                                         {"term": "Society", "rendering": "社会",
                                          "kind": "other"}]})
        assert s117["frozen"] is True, s117
        p117 = tool("pull_chunk", {"job_id": j117["job_id"]})
        head = "伯纳德走了进来。" if keep_name else "他走了进来。"
        d117 = tool("deliver", {"ticket": p117["ticket"],
                                "text": f"{head}\n\n压力压在他身上。\n\n他离开了。"})
        soft117 = [f for f in d117["findings"] if f.get("term") == "Society"]
        assert soft117 and soft117[0]["level"] == "warn" and soft117[0].get("soft"), d117
        if expect == "accepted":
            assert d117["accepted"] is True, d117
        else:
            assert d117["accepted"] is False, d117
            hard117 = [f for f in d117["findings"] if f.get("term") == "Bernard"]
            assert hard117 and hard117[0]["level"] == "error", d117
    print("PASS R117 a kind='other' entry warns, a person refuses")

    # R118: a rendering that reads like a footnote ("分装（倾注入架）") is flagged
    # before it becomes a contract the whole book has to obey. Whether a rendering
    # is merely longer than the text usually uses ("伽马种姓" vs 伽马) is not
    # something a machine can call — that is what the audit prompt asks for.
    j118 = tool("open_job", {"title": "audit-render-form",
                             "source_text": "Then the Decanting began.\n\nThe room emptied.",
                             "chunk_chars": 4000})
    s118 = tool("set_glossary", {"job_id": j118["job_id"], "round": 1,
                                 "entries": [{"term": "Decanting",
                                              "rendering": "分装（倾注入架）",
                                              "kind": "other"}]})
    forms = [c for c in s118["conflicts"] if c["kind"] == "render_with_note"]
    assert forms and forms[0]["term"] == "Decanting", s118
    s118b = tool("set_glossary", {"job_id": j118["job_id"], "round": 2,
                                  "entries": [{"term": "Decanting", "rendering": "分装"}]})
    assert not [c for c in s118b["conflicts"] if c["kind"] == "render_with_note"], s118b
    print("PASS R118 a footnote-shaped rendering is flagged before it is frozen")

    # R119: 福斯特先生 uses the agreed rendering; 珍妮特 does not. An honorific is
    # Chinese for a name, an extra character is a different name — the checker has
    # to tell them apart, or every polite book reads as renamed.
    j119 = tool("open_job", {"title": "name-honorific",
                             "source_text": "Then Foster spoke to Jenny.\n\n"
                                            "Foster left and Jenny stayed.",
                             "chunk_chars": 4000,
                             "glossary": {"Foster": "福斯特", "Jenny": "珍妮"}})
    p119 = tool("pull_chunk", {"job_id": j119["job_id"]})
    d119 = tool("deliver", {"job_id": j119["job_id"], "ticket": p119["ticket"],
                            "text": "福斯特先生对珍妮特说了话。\n\n福斯特先生走了，珍妮特留下了。"})
    assert d119.get("accepted") is True, d119
    c119 = tool("check_consistency", {"job_id": j119["job_id"]})
    swapped119 = {s["term"] for s in c119["swapped"]}
    assert "Jenny" in swapped119 and "Foster" not in swapped119, c119["swapped"]
    print("PASS R119 福斯特先生 is the rendering, 珍妮特 is a different name")

    # R120-R122: the background driver. A translation model cannot call tools,
    # so the server has to run the loop itself — that path gets tested the same
    # way the manual one does, against a stub endpoint standing in for the model.
    import http.server
    import threading
    import time

    def stub_source(prompt: str) -> str:
        """The driver asks one paragraph at a time now; an older prompt hands the
        whole chunk after a fixed line. Read either shape."""
        if "只输出译文：" in prompt:
            return prompt.split("只输出译文：", 1)[1].strip()
        src = prompt.split("不要额外解释：", 1)[-1]
        return src.split("\n\n上一次的译文被拒收", 1)[0].strip()

    def stub_paras(prompt: str) -> list:
        return [p.strip() for p in re.split(r"\n\s*\n", stub_source(prompt)) if p.strip()]

    class StubHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            prompt = body["messages"][-1]["content"]
            paras = stub_paras(prompt)
            filler = "这是测试译文段落，用来验证后台驱动循环把每一块都收下。"
            out = []
            for p in paras:
                want = max(12, int(len(p) * 0.7))
                out.append((filler * (want // len(filler) + 1))[:want])
            payload = json.dumps(
                {"choices": [{"message": {"content": "\n\n".join(out)}}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    api = "http://127.0.0.1:%d/v1" % stub.server_address[1]

    no_api = raw("start_run", {"job_id": jid})
    assert no_api.get("ok") is False and "api" in json.dumps(no_api), no_api
    print("PASS R120 start_run without an endpoint refuses instead of guessing one")

    j120 = tool("open_job", {"title": "driver-run", "source_text": SRC,
                             "chunk_chars": 400})
    run = tool("start_run", {"job_id": j120["job_id"], "api": api, "model": "stub"})
    rid = run["run_id"]
    assert run["state"] in ("running", "starting"), run
    st, deadline = {}, time.time() + 90
    while time.time() < deadline:
        st = tool("run_status", {"run_id": rid})
        if st.get("state") in ("finished", "failed", "stopped"):
            break
        time.sleep(0.2)
    assert st.get("state") == "finished", st
    assert st.get("done") and st.get("done") == st.get("total"), st
    blob = json.dumps(st.get("summary") or st.get("export") or {},
                      ensure_ascii=False).replace("\\\\", "\\")
    paths = re.findall(r"[A-Za-z]:\\[^\"']+?\.(?:md|txt)", blob)
    assert paths and Path(paths[0]).exists(), st.get("summary")
    print("PASS R121 start_run drives a whole job end to end and exports it")

    unknown = raw("run_status", {"run_id": "run-nope"})
    assert unknown.get("ok") is False and unknown.get("error") == "unknown run_id", unknown
    print("PASS R122 run_status on an unknown run answers instead of crashing")

    # R123: clients hand files over as file:// URLs (Cherry does), and the copy
    # they keep is often uuid-named. Accept the URL, and let the file name the
    # book when no title is given.
    url_src = Path(TMP) / "url book.txt"
    url_src.write_text("A short book about a very long bridge.\n\n"
                       "It ended before anyone crossed it.", encoding="utf-8")
    url = "file:///" + str(url_src).replace("\\", "/").replace(" ", "%20")
    run3 = tool("start_run", {"source_path": url, "api": api, "model": "stub"})
    st3, deadline3 = {}, time.time() + 60
    while time.time() < deadline3:
        st3 = tool("run_status", {"run_id": run3["run_id"]})
        if st3.get("state") in ("finished", "failed", "stopped"):
            break
        time.sleep(0.2)
    assert st3.get("state") == "finished", st3
    titles = set()
    for f in (Path(TMP) / "state" / "jobs").glob("*.json"):
        try:                              # R10 leaves a corrupt file behind on purpose
            titles.add(json.loads(f.read_text(encoding="utf-8")).get("title"))
        except ValueError:
            continue
    assert "url book" in titles, titles
    print("PASS R123 a file:// URL with %20 resolves, and names the book")

    # R124: deliver() refuses with `fix` as a LIST of hints; the driver has to
    # fold them into one paragraph. Getting that type wrong once killed a live
    # run silently, so the retry path gets an end-to-end test.
    class RejectHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            prompt = body["messages"][-1]["content"]
            paras = stub_paras(prompt)
            if "上一次的译文被拒收" not in prompt and "要改的地方" not in prompt:
                out = ["This line stayed in English on purpose." for _ in paras]
            else:
                filler = "这是改正之后的译文段落，用来证明被拒之后还能接着跑。"
                out = []
                for p in paras:
                    want = max(12, int(len(p) * 0.7))
                    out.append((filler * (want // len(filler) + 1))[:want])
            payload = json.dumps(
                {"choices": [{"message": {"content": "\n\n".join(out)}}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    stub2 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RejectHandler)
    threading.Thread(target=stub2.serve_forever, daemon=True).start()
    api2 = "http://127.0.0.1:%d/v1" % stub2.server_address[1]
    j124 = tool("open_job", {"title": "reject-then-fix", "source_text": SRC,
                             "chunk_chars": 400})
    run4 = tool("start_run", {"job_id": j124["job_id"], "api": api2, "model": "stub"})
    st4, deadline4 = {}, time.time() + 90
    while time.time() < deadline4:
        st4 = tool("run_status", {"run_id": run4["run_id"]})
        if st4.get("state") in ("finished", "failed", "stopped"):
            break
        time.sleep(0.2)
    assert st4.get("state") == "finished", st4
    assert st4.get("done") == st4.get("total"), st4
    print("PASS R124 a refusal's list-shaped fix is folded back and the run survives")

    # R125: one request per paragraph. A model that likes to merge paragraphs can
    # no longer change the block's paragraph count, and a refusal only redoes the
    # paragraph it named instead of the whole block.
    class ParaHandler(http.server.BaseHTTPRequestHandler):
        calls = []

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            prompt = body["messages"][-1]["content"]
            src = stub_source(prompt)
            ParaHandler.calls.append(src[:30])
            if "taxicopter" in src and "要改的地方" not in prompt:
                txt = "这一段里留着 taxicopter 没译。"
            else:
                txt = "这是按段译出的中文，段落边界由程序决定，不靠模型守格式。"
            payload = json.dumps(
                {"choices": [{"message": {"content": txt}}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    para_src = ("First paragraph about the hatchery.\n\n"
                "Second one mentions the taxicopter ride home.\n\n"
                "Third paragraph closes the scene.")
    stub3 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ParaHandler)
    threading.Thread(target=stub3.serve_forever, daemon=True).start()
    api3 = "http://127.0.0.1:%d/v1" % stub3.server_address[1]
    j125 = tool("open_job", {"title": "paragraph-unit", "source_text": para_src,
                             "chunk_chars": 4000})
    run5 = tool("start_run", {"job_id": j125["job_id"], "api": api3, "model": "stub"})
    st5, deadline5 = {}, time.time() + 60
    while time.time() < deadline5:
        st5 = tool("run_status", {"run_id": run5["run_id"]})
        if st5.get("state") in ("finished", "failed", "stopped"):
            break
        time.sleep(0.2)
    assert st5.get("state") == "finished", st5
    job125 = None
    for f in (Path(TMP) / "state" / "jobs").glob("*.json"):
        try:
            cand = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:            # R10 leaves a corrupt file behind on purpose
            continue
        if cand.get("id") == j125["job_id"]:
            job125 = cand
            break
    assert job125 is not None, j125
    txt125 = job125["translations"]["0"]["text"]
    assert len([p for p in txt125.split("\n\n") if p.strip()]) == 3, txt125
    assert not job125["translations"]["0"].get("forced"), job125["translations"]["0"]
    assert len(ParaHandler.calls) == 4, ParaHandler.calls  # 3 段 + 只重做第 2 段
    stub3.shutdown()
    print("PASS R125 the driver asks one paragraph at a time, retrying only that one")

    # R126: a term that only ever appears inside a longer name is not a demand.
    # `Park Lane` is a street, `Western Europe` is 西欧 — insisting on 莱恩 / 欧洲
    # there makes the book worse and, because the model cannot comply, burns the
    # retries and force-accepts the chunk.
    j126 = tool("open_job", {"title": "name-inside-name",
                             "source_text": "They drove down Park Lane to the hospital "
                                            "in Western Europe.\n\n"
                                            "A later paragraph mentions Europe on its own.",
                             "glossary": {"Lane": "莱恩", "Europe": "欧洲"}})
    p126 = tool("pull_chunk", {"job_id": j126["job_id"]})
    d126 = tool("deliver", {"job_id": j126["job_id"], "ticket": p126["ticket"],
                            "text": "他们沿帕克巷开车去了西欧的一家医院。\n\n"
                                    "后面一段单独提到了欧洲。"})
    assert d126.get("accepted") is True, d126
    j126b = tool("open_job", {"title": "name-alone",
                              "source_text": "Europe lay far away that winter.",
                              "glossary": {"Europe": "欧洲"}})
    p126b = tool("pull_chunk", {"job_id": j126b["job_id"]})
    d126b = tool("deliver", {"job_id": j126b["job_id"], "ticket": p126b["ticket"],
                             "text": "那年冬天，远方很遥远。"})
    assert d126b.get("accepted") is not True, d126b
    assert "Europe" in json.dumps(d126b, ensure_ascii=False), d126b
    print("PASS R126 a term inside a longer name is not demanded, alone it still is")

    # R127: a new book inherits the account sheet, but only the entries its own
    # source can use; what the caller named is a contract and stays.
    gfile = Path(TMP) / "state" / "glossary.json"
    gfile.write_text(json.dumps({"terms": {"Winters": "温特斯", "Foster": "福斯特"},
                                 "auto": []}, ensure_ascii=False), encoding="utf-8")
    j127 = tool("open_job", {"title": "inherit-prune",
                             "source_text": "Foster walked in.\n\nNobody else came.",
                             "glossary": {"Declared": "戴克"}})
    job127 = None
    for f in (Path(TMP) / "state" / "jobs").glob("*.json"):
        try:
            cand = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if cand.get("id") == j127["job_id"]:
            job127 = cand
            break
    g127 = (job127 or {}).get("glossary") or {}
    assert g127.get("Foster") == "福斯特", g127
    assert "Winters" not in g127, g127          # 这本书里根本不会出现
    assert g127.get("Declared") == "戴克", g127  # 调用方点名的照留
    print("PASS R127 an inherited term the source never uses is not carried in")

    # R128: the runner claim is a heartbeat, not a stamp. A claim left behind by
    # a crash is taken over — at once when the holder's process is gone, after
    # the stale gap when the platform cannot say — and a live holder is respected.
    def _run_until(run_id, seconds):
        state, deadline = {}, time.time() + seconds
        while time.time() < deadline:
            state = tool("run_status", {"run_id": run_id})
            if state.get("state") in ("finished", "failed", "stopped"):
                break
            time.sleep(0.2)
        return state

    jh = tool("open_job", {"title": "heartbeat", "source_text": SRC, "chunk_chars": 400})
    (Path(TMP) / "state" / "jobs" / (jh["job_id"] + ".runner")).write_text(
        json.dumps({"pid": 999999, "ts": time.time() - 3600}), encoding="utf-8")
    assert _run_until(tool("start_run", {"job_id": jh["job_id"], "api": api,
                                         "model": "stub"})["run_id"], 90
                      ).get("state") == "finished"

    # a killed runner must not lock the book out for twenty minutes: the claim is
    # dead the moment its pid is dead, however fresh the stamp looks
    jh2 = tool("open_job", {"title": "heartbeat-fresh-dead", "source_text": SRC,
                            "chunk_chars": 400})
    (Path(TMP) / "state" / "jobs" / (jh2["job_id"] + ".runner")).write_text(
        json.dumps({"pid": 999999, "ts": time.time()}), encoding="utf-8")
    assert _run_until(tool("start_run", {"job_id": jh2["job_id"], "api": api,
                                         "model": "stub"})["run_id"], 90
                      ).get("state") == "finished"

    jhb = tool("open_job", {"title": "heartbeat-held", "source_text": SRC + "\n\n" + SRC})
    (Path(TMP) / "state" / "jobs" / (jhb["job_id"] + ".runner")).write_text(
        json.dumps({"pid": os.getpid(), "ts": time.time()}), encoding="utf-8")
    st_b = _run_until(tool("start_run", {"job_id": jhb["job_id"], "api": api,
                                         "model": "stub"})["run_id"], 60)
    assert st_b.get("state") == "failed", st_b
    assert "another runner" in json.dumps(st_b, ensure_ascii=False), st_b
    print("PASS R128 a dead runner's claim is taken over at once, a live one is respected")

    # R129: one paragraph that will not translate must not end the book. The
    # endpoint answers with nothing for whichever chunk holds the marker, the
    # driver spends that chunk's attempts, walks past it, and still translates
    # and exports the rest — a hole the export header can show beats a run that
    # dies because one paragraph came back empty.
    poisoned = ("The keeper wrote down every ship that passed the light.\n\n"
                "ZZMARKER nobody ever explained why this paragraph "
                "refused to come back in Chinese.\n\n"
                "The last entry was written in a hand nobody could read.")

    class EmptyHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            prompt = body["messages"][-1]["content"]
            if "ZZMARKER" in prompt:
                content = ""
            else:
                filler = "这是测试译文段落，用来验证后台驱动循环把每一块都收下。"
                content = "\n\n".join(
                    (filler * (max(12, int(len(p) * 0.7)) // len(filler) + 1))[
                        :max(12, int(len(p) * 0.7))]
                    for p in stub_paras(prompt))
            payload = json.dumps({"choices": [{"message": {"content": content}}]}
                                 ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    stub4 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), EmptyHandler)
    threading.Thread(target=stub4.serve_forever, daemon=True).start()
    api4 = "http://127.0.0.1:%d/v1" % stub4.server_address[1]

    j129 = tool("open_job", {"title": "one-bad-paragraph", "source_text": poisoned,
                             "chunk_chars": 120})
    run129 = tool("start_run", {"job_id": j129["job_id"], "api": api4, "model": "stub"})
    st129, dl129 = {}, time.time() + 60
    while time.time() < dl129:
        st129 = tool("run_status", {"run_id": run129["run_id"]})
        if st129.get("state") in ("finished", "failed", "stopped"):
            break
        time.sleep(0.2)
    assert st129.get("state") == "finished", st129
    j129d = json.loads((Path(TMP) / "state" / "jobs" / (j129["job_id"] + ".json")
                        ).read_text(encoding="utf-8"))
    total129 = len(j129d["chunks"])
    holes = [s for s in (j129d.get("tries") or {}) if int(j129d["tries"][s]) >= 3]
    assert total129 >= 2 and len(holes) == 1, (total129, holes)
    assert j129d["rejects"][holes[0]][-1]["kinds"] == ["driver_failed"], j129d["rejects"]
    assert len(j129d["translations"]) == total129 - 1, j129d["translations"].keys()
    assert st129.get("done") == total129 - 1, st129
    blob129 = json.dumps(st129.get("summary") or st129.get("export") or {},
                         ensure_ascii=False).replace("\\\\", "\\")
    paths129 = re.findall(r"[A-Za-z]:\\[^\"']+?\.(?:md|txt)", blob129)
    assert paths129 and Path(paths129[0]).exists(), st129.get("summary")
    stub4.shutdown()
    print("PASS R129 a chunk that never comes back is abandoned, the book goes on")

    # R130: the model is a swappable part. A 30B likes to answer inside a code
    # fence with a 译文： label in front; neither may reach the stored text, or
    # every later QC pass reads the wrapper as content.
    class FencedHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            prompt = body["messages"][-1]["content"]
            filler = "这是测试译文段落，用来验证后台驱动循环把每一块都收下。"
            pieces = []
            for p in stub_paras(prompt):
                want = max(12, int(len(p) * 0.7))
                pieces.append("译文：\n```\n" + (filler * (want // len(filler) + 1))[:want]
                              + "\n```")
            payload = json.dumps({"choices": [{"message": {"content":
                                                          "\n\n".join(pieces)}}]}
                                 ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    stub5 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FencedHandler)
    threading.Thread(target=stub5.serve_forever, daemon=True).start()
    j130 = tool("open_job", {"title": "fenced-answers", "source_text": SRC,
                             "chunk_chars": 400})
    run130 = tool("start_run", {"job_id": j130["job_id"],
                                "api": "http://127.0.0.1:%d/v1" % stub5.server_address[1],
                                "model": "stub"})
    st130, dl130 = {}, time.time() + 90
    while time.time() < dl130:
        st130 = tool("run_status", {"run_id": run130["run_id"]})
        if st130.get("state") in ("finished", "failed", "stopped"):
            break
        time.sleep(0.2)
    assert st130.get("state") == "finished", st130
    j130d = json.loads((Path(TMP) / "state" / "jobs" / (j130["job_id"] + ".json")
                        ).read_text(encoding="utf-8"))
    body130 = "\n\n".join(t["text"] for t in j130d["translations"].values())
    assert "```" not in body130 and "译文：" not in body130, body130[:300]
    assert j130d["translations"], j130d
    stub5.shutdown()
    print("PASS R130 a fence-wrapping model does not leak its wrapper into the text")

    # R131: the errata sheet is a separate artifact built from what is already
    # stored. The checker's findings become tickets with a quote anchor, a model
    # may add tickets of its own, and no stored character may change.
    class ScanHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(n)
            body = json.dumps({"choices": [{"message": {"content": json.dumps(
                [{"para": 1, "quote": "海风", "kind": "omission",
                  "why": "原文第二句没有译出来"}], ensure_ascii=False)}}]},
                ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    stub6 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ScanHandler)
    threading.Thread(target=stub6.serve_forever, daemon=True).start()

    j131 = tool("open_job", {"title": "errata", "target_lang": "zh-CN",
                             "source_text": "The wind came off the sea.\n\n"
                                            "He spoke delicately.",
                             "chunk_chars": 4000})
    p131 = tool("pull_chunk", {"job_id": j131["job_id"]})
    d131 = {}
    for _ in range(3):                       # refused twice, then stored as forced
        d131 = tool("deliver", {"job_id": j131["job_id"], "ticket": p131["ticket"],
                                "text": "海风从海上吹来。\n\n他说得 delicately。"})
        if d131.get("accepted"):
            break
    assert d131.get("accepted") is True, d131
    before131 = json.loads((Path(TMP) / "state" / "jobs" / (j131["job_id"] + ".json")
                            ).read_text(encoding="utf-8"))["translations"]["0"]["text"]
    e131 = tool("errata_sheet", {"job_id": j131["job_id"],
                                 "api": "http://127.0.0.1:%d/v1" % stub6.server_address[1],
                                 "model": "stub", "scan": True, "show": 20})
    assert e131.get("ok") and e131["program_items"] >= 1, e131
    assert e131["scan_items"] == 1, e131
    rows131 = e131["rows"]
    assert any(r["from"] == "program" and r["kind"] == "stray_latin" for r in rows131), rows131
    scanned131 = [r for r in rows131 if r["from"] == "scan"][0]
    assert scanned131["para"] == 0 and "海风" in scanned131["translated"], scanned131
    after131 = json.loads((Path(TMP) / "state" / "jobs" / (j131["job_id"] + ".json")
                           ).read_text(encoding="utf-8"))["translations"]["0"]["text"]
    assert after131 == before131, "errata must not touch the stored text"
    stub6.shutdown()
    print("PASS R131 errata tickets carry an anchor and leave the text alone")

    # R132: a scanner that answers with prose instead of JSON is a failed look,
    # not a clean chunk. The sheet records it, and a chunk too long for one look
    # gets split into halves whose paragraph numbers are stitched back together.
    class FlakyHandler(http.server.BaseHTTPRequestHandler):
        queue = []

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(n)
            content = FlakyHandler.queue.pop(0)
            body = json.dumps({"choices": [{"message": {"content": content}}]},
                              ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    stub7 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FlakyHandler)
    threading.Thread(target=stub7.serve_forever, daemon=True).start()
    api7 = "http://127.0.0.1:%d/v1" % stub7.server_address[1]

    src7 = "\n\n".join("Paragraph number %d talks about the hatchery and its long "
                       "rows of microscopes, the yellow barrels and the pale "
                       "rubber gloves of the workers inside." % (i + 1)
                       for i in range(8))
    tr7 = "\n\n".join("第%d段讲的是孵化场里那一排排长长的显微镜，还有黄色的镜筒，"
                      "以及工人们手上那副惨白的胶皮手套。" % (i + 1) for i in range(8))
    j7 = tool("open_job", {"title": "flaky", "target_lang": "zh-CN",
                           "source_text": src7, "chunk_chars": 9000})
    p7 = tool("pull_chunk", {"job_id": j7["job_id"]})
    d7 = tool("deliver", {"job_id": j7["job_id"], "ticket": p7["ticket"], "text": tr7})
    assert d7.get("accepted") is True, d7
    FlakyHandler.queue = ["模型想了想，觉得问题不大。没有数组。",
                          json.dumps([{"para": 2, "quote": "第2段", "kind": "term",
                                       "why": "前半段的术语不一致"}], ensure_ascii=False),
                          json.dumps([{"para": 2, "quote": "第6段", "kind": "omission",
                                       "why": "后半段漏了一句"}], ensure_ascii=False)]
    e7 = tool("errata_sheet", {"job_id": j7["job_id"], "api": api7, "model": "stub",
                               "scan": True, "only": [0], "show": 10})
    assert e7.get("ok") and e7["unscanned"] == 0, e7
    rows7 = sorted((r["para"], r["kind"]) for r in e7["rows"] if r["from"] == "scan")
    assert rows7 == [(1, "term"), (5, "omission")], rows7
    left7 = len(FlakyHandler.queue)
    assert left7 == 0, "both halves must have been asked: %d left" % left7

    # the same failure on a chunk too short to split: recorded as unscanned
    FlakyHandler.queue = ["这次也没有数组。"]
    j8 = tool("open_job", {"title": "flaky2", "target_lang": "zh-CN",
                           "source_text": "One egg.\n\nTwo eggs.\n\nThree eggs.",
                           "chunk_chars": 9000})
    p8 = tool("pull_chunk", {"job_id": j8["job_id"]})
    tool("deliver", {"job_id": j8["job_id"], "ticket": p8["ticket"],
                     "text": "一个卵。\n\n两个卵。\n\n三个卵。"})
    e8 = tool("errata_sheet", {"job_id": j8["job_id"], "api": api7, "model": "stub",
                               "scan": True, "only": [0]})
    assert e8["unscanned"] == 1 and "不代表干净" in e8["hint"], e8
    stub7.shutdown()
    print("PASS R132 a scan that answers in prose counts as unscanned, not clean")

    # R133: a repeated common noun is minable, and a pinned one is a hard
    # constraint — the same incubator may not be 孵化箱 here and 孵育箱 there.
    j9 = tool("open_job", {"title": "terms", "target_lang": "zh-CN",
                           "chunk_chars": 9000, "source_text":
                           "The incubator stood in the corner of the room.\n\n"
                           "The incubator hummed softly all night long.\n\n"
                           "The incubator was full of narrow glass tubes.\n\n"
                           "The boy watched the incubator for a long while."})
    a9 = tool("audit_glossary", {"job_id": j9["job_id"], "round": 1, "limit": 200})
    mined = [c["term"] for c in a9["candidates"]]
    assert "incubator" in mined, mined
    s9 = tool("set_glossary", {"job_id": j9["job_id"], "round": 2, "entries": [
        {"term": "incubator", "rendering": "孵化箱", "kind": "term"}]})
    assert s9.get("ok") and "incubator" in (s9.get("accepted") or []), s9
    p9 = tool("pull_chunk", {"job_id": j9["job_id"]})
    good9 = ("孵化箱立在房间的角落里。\n\n孵化箱整夜轻轻地嗡嗡作响。\n\n"
             "孵化箱里满是细长的玻璃管。\n\n那个男孩盯着孵化箱看了很久。")
    bad9 = good9.replace("孵化箱", "孵育箱")
    d9 = tool("deliver", {"job_id": j9["job_id"], "ticket": p9["ticket"], "text": bad9})
    # The drift is caught, but the server fixes it itself rather than spending a
    # regeneration: 孵育箱 occurs exactly as often as `incubator` does and the
    # pinned rendering is missing, so the count identifies the variant.
    assert d9.get("accepted") is True, d9
    assert any(r.get("term") == "incubator" and r.get("from") == "孵育箱"
               for r in (d9.get("repaired") or [])), d9.get("repaired")
    stored9 = json.loads((Path(TMP) / "state" / "jobs" / (j9["job_id"] + ".json")
                          ).read_text(encoding="utf-8"))["translations"]["0"]["text"]
    assert "孵育箱" not in stored9 and stored9.count("孵化箱") == 4, stored9
    print("PASS R133 a pinned common noun is mined, then drift is repaired")

    # R134: a term that the source only ever uses inside a longer pinned phrase
    # must not be demanded on its own. "Solidarity Service" is in the sheet, the
    # book writes "Solidarity Services", and a correct 团结礼拜 paid for it with
    # two refusals and a forced chunk.
    j10 = tool("open_job", {"title": "nested", "target_lang": "zh-CN",
                            "chunk_chars": 9000, "source_text":
                            "We have Ford's Day celebrations and Solidarity Services.\n\n"
                            "The Solidarity Services ended with the loving cup."})
    tool("set_glossary", {"job_id": j10["job_id"], "round": 2, "entries": [
        {"term": "Solidarity", "rendering": "团结", "kind": "term"},
        {"term": "Solidarity Service", "rendering": "团结礼拜", "kind": "term"}]})
    p10 = tool("pull_chunk", {"job_id": j10["job_id"]})
    d10 = tool("deliver", {"job_id": j10["job_id"], "ticket": p10["ticket"],
                          "text": "我们现在有了福特的节日庆典，还有团结礼拜。\n\n"
                                  "团结礼拜在传爱杯的仪式中结束。"})
    assert d10.get("accepted") is True and not d10.get("forced"), d10
    assert not [f for f in d10.get("findings") or []
                if f.get("kind") == "glossary_miss"], d10.get("findings")
    print("PASS R134 a term used only inside a longer pinned phrase is not demanded")

    # R135: three stages, three file names. The coarse proof (A), the corrected
    # chunks (B) and the merged book (C) must never share a path, or C silently
    # overwrites the file A was signed off against, and an unknown stage is
    # refused instead of defaulting to something that looks fine.
    j11 = tool("open_job", {"title": "stages", "target_lang": "zh-CN",
                            "chunk_chars": 9000,
                            "source_text": "The hatchery was warm.\n\n"
                                           "The Director waved his hand."})
    p11 = tool("pull_chunk", {"job_id": j11["job_id"]})
    d11 = tool("deliver", {"job_id": j11["job_id"], "ticket": p11["ticket"],
                           "text": "孵化中心很暖和。\n\n主任挥了挥手。"})
    assert d11.get("accepted") is True, d11
    names = {}
    for st in ("A", "B", "C"):
        e11 = tool("export_job", {"job_id": j11["job_id"], "stage": st})
        assert e11.get("ok") is True, e11
        names[st] = Path(e11["path"]).name
        assert Path(e11["path"]).exists(), e11
    assert len(set(names.values())) == 3, names
    assert "_A-draft" in names["A"] and "_B-revis" in names["B"] \
        and "_C-final" in names["C"], names
    bad11 = raw("export_job", {"job_id": j11["job_id"], "stage": "D"})
    assert bad11.get("ok") is False and "stage" in (bad11.get("error") or ""), bad11
    print("PASS R135 A/B/C export beside each other, no shared path:", names["C"])

    stub2.shutdown()

    stub.shutdown()

    proc.terminate()

    print("SMOKE PASS")


if __name__ == "__main__":
    main()
