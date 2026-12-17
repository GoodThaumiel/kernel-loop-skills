#!/usr/bin/env python3
"""Exercise the installed preset inside a new directory, never patch user kernels."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
KDA = HERE/"kda.py"
CLI = HERE.parents[3]/"scripts"/"experiment.py"


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--device", type=int, default=0)
    p.add_argument("--msprof", action="store_true")
    p.add_argument("--root", type=Path, default=Path("experiments"))
    p.add_argument("--device-key")
    args = p.parse_args()
    root = args.root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    project = Path(tempfile.mkdtemp(prefix="smoke-", dir=root))/"sample"
    prefix = project.parent.name
    common = ["--root", str(root), "--device", str(args.device)]
    if args.device_key:
        common += ["--device-key", args.device_key]

    def run(*argv, code=0):
        print("+", *argv, flush=True)
        rc = subprocess.run([sys.executable, "-B", *map(str,argv)]).returncode
        if rc != code:
            raise RuntimeError(f"expected exit {code}, got {rc}")

    run(KDA, "init", project)
    for variant in ("base", "wide"):
        run(KDA, "run", prefix+"-"+variant, "--variant", variant, "--project", project, *common)
    run(CLI, "compare", root/(prefix+"-base"), root/(prefix+"-wide"))
    run(CLI, "replay", root/(prefix+"-wide"))
    bad = project.parent/"bad"
    shutil.copytree(project, bad)
    path = bad/"kernel.asc"
    old = "DataCopy(history[i], a, Tile);"
    source = path.read_text()
    if source.count(old) != 1:
        raise RuntimeError("starter changed: update the negative test")
    path.write_text(source.replace(old, "/* intentionally omit state update */"))
    run(KDA, "run", prefix+"-bad", "--project", bad, *common, code=1)
    rejected = root/(prefix+"-bad")
    report = json.loads((rejected/"summary.json").read_text())
    if ("tensor:history" not in report.get("failed", []) or
            (rejected/"windows.jsonl").exists() or (rejected/"bench").exists()):
        raise RuntimeError("corrupt state was not rejected before benchmark")
    for cut in (0, 1):
        opts = ["--msprof"] if args.msprof and cut == 0 else []
        name = prefix+f"-cut{cut}"
        run(KDA, "probe", name, "--project", project, "--cut", cut, *opts, *common)
        result = json.loads((root/name/"probe.json").read_text())
        if (result["8"]["samples"],result["3"]["samples"]) != (64,32):
            raise RuntimeError("missing event records")
        if opts and not list((root/name/"diagnostic"/"profile").rglob("op_summary*.csv")):
            raise RuntimeError("no op_summary CSV exported")
    print("PASS", root, prefix)


if __name__ == "__main__":
    main()
