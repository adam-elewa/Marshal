#!/usr/bin/env bash
# Package the extension as marshal-pull.mcpb (a zip with manifest.json at the top level).
set -euo pipefail
cd "$(dirname "$0")"
python3 - <<"PY"
import pathlib, zipfile
out = pathlib.Path("marshal-pull.mcpb")
out.unlink(missing_ok=True)
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for p in [pathlib.Path("manifest.json"), pathlib.Path("README.md"), *sorted(pathlib.Path("server").rglob("*.js"))]:
        z.write(p, p.as_posix())
print(f"built {out.resolve()}")
PY
