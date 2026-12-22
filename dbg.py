# -*- coding: utf-8 -*-
"""Debug: dump raw MCP result for open_job(source_path=...)."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HOME = Path(__file__).resolve().parent
TMP = tempfile.mkdtemp(prefix="mcp-dbg-")
src = Path(TMP) / "src.md"
src.write_text("The Wall had stood for three hundred years.\n\n" * 3, encoding="utf-8")

proc = subprocess.Popen(
    [sys.executable, str(HOME / "server.py")],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True, encoding="utf-8", bufsize=1,
)

def send(obj):
    proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
    proc.stdin.flush()

send({"jsonrpc": "2.0", "id": 0, "method": "initialize",
      "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                 "clientInfo": {"name": "dbg", "version": "0"}}})
print("INIT:", proc.stdout.readline()[:400])
send({"jsonrpc": "2.0", "method": "notifications/initialized"})
send({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
      "params": {"name": "open_job", "arguments": {"title": "t", "source_path": str(src)}}})
line = proc.stdout.readline()
print("CALL:", line[:1500])
proc.terminate()