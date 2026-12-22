import json, pathlib, re
for name in ("Arrons-Chronicles-I","Arrons-Chronicles-II","Arrons-Chronicles-III"):
    p = pathlib.Path(r"G:\Cherry Studio\MCP-translator\jobs") / f"{name}.json"
    if not p.exists(): continue
    job = json.loads(p.read_text(encoding="utf-8"))
    src = "\n".join(c["source"] for c in job["chunks"])
    print(name, "Ranger exact:", len(re.findall(r"(?<![A-Za-z])Ranger(?![A-Za-z])", src)),
          "| strangers:", len(re.findall(r"strangers", src, re.I)),
          "| Winters exact:", len(re.findall(r"(?<![A-Za-z])Winters(?![A-Za-z])", src)),
          "| glossary:", len(job.get("glossary") or {}))
