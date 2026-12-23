# nah corpus excerpt

Block cases of [nah](https://github.com/manuelschipper/nah)'s behavioral corpus (`corpus/*.jsonl`,
commit 0f80a1d6, nah v2.0.1), restricted to shell commands in the `default-linux-v1` context: id,
command and expected rule (`null` = nah self-protection). The `retyped-value` cases are left out: their
fake, token-shaped values trip GitHub's push protection. MIT License, Copyright (c) 2026 Manuel
Schipper: see LICENSE.

Regenerate from a nah checkout at the release tag:

```sh
python3 -c 'import glob, json
for f in sorted(glob.glob("corpus/*.jsonl")):
    for line in filter(str.strip, open(f)):
        d = json.loads(line); e = d["expected"]
        if "command" in d and d["ctx_fixture"] == "default-linux-v1" and e.get("verdict") == "block" \
                and "retyped-value" not in d["id"]:
            print(json.dumps({"id": d["id"], "command": d["command"], "guard": e.get("guard")}))' > blocks.jsonl
```
