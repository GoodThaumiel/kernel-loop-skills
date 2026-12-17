#!/usr/bin/env python3
"""Optional kernel experiment runner. Only load trusted local Python adapters."""
import argparse
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import traceback
from contextlib import contextmanager


def require(condition, message):
    if not condition:
        raise ValueError(message)


def text_id(x):
    return isinstance(x, str) and bool(x.strip())


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def encode(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, allow_nan=False)


def save(path, value):
    path.write_text(encode(value) + "\n", encoding="utf-8")


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()


def positive(x):
    return type(x) in (float, int) and math.isfinite(x) and x > 0


def contract(c):
    require(isinstance(c, dict), "contract must be an object")
    for k in ("device", "environment", "workload", "reference", "boundary"):
        require(text_id(c.get(k)), f"missing {k}")
    for k in ("requests", "windows"):
        require(type(c.get(k)) is int and c[k] > 0, f"invalid {k}")
    checks = c.get("checks")
    require(isinstance(checks, list) and checks and all(map(text_id, checks))
            and len(set(checks)) == len(checks), "checks must be unique names")
    if "deadline_ms" in c:
        require(positive(c["deadline_ms"]), "invalid deadline_ms")
        m = c.get("max_misses")
        require(type(m) is int and 0 <= m < c["windows"], "invalid max_misses")
    else:
        require("max_misses" not in c, "max_misses requires deadline_ms")
    encode(c)
    return c


def valid_checks(c, results):
    require(isinstance(results, dict) and set(results) == set(c["checks"]),
            "validation checks missing or unexpected")
    require(all(type(v) is bool for v in results.values()), "checks must be booleans")
    return all(results.values())


def window(c, events):
    """Events are [elapsed_ms, newly completed unique requests] after warmup."""
    require(isinstance(events, list) and events, "missing completion events")
    last, total, valid = 0.0, 0, 0
    for event in events:
        require(isinstance(event, list) and len(event) == 2, "invalid completion event")
        ms, n = event
        require(positive(ms) and ms >= last, "invalid or unsorted completion time")
        require(type(n) is int and n > 0, "invalid completed count")
        total += n
        if ms <= c.get("deadline_ms", math.inf):
            valid += n
        last = ms
    require(total == c["requests"], "incomplete window or duplicate completions")
    return last, valid


def summarize(c, rows):
    observations = [window(c, row) for row in rows]
    n = len(observations)
    require(n == c["windows"], f"expected {c['windows']} windows, got {n}")
    times = sorted(t for t, _ in observations)
    result = {f"p{q}_ms": times[(q*n-1)//100] for q in (50, 95, 99)}
    result.update(windows=n, max_ms=times[-1], status="measured")
    if "deadline_ms" in c:
        done = [count for _, count in observations]
        misses = sum(count < c["requests"] for count in done)
        result.update(min_on_time_requests=min(done), misses=misses,
                      full_windows=n-misses,
                      status="pass" if misses <= c["max_misses"] else "deadline_miss")
    return result


@contextmanager
def reserve(root, device):
    key = hashlib.sha256(device.encode()).hexdigest()[:20]
    path = root / ("device-" + key + ".lock")
    with path.open("x", encoding="utf-8") as f:
        f.write(f"{device} pid={os.getpid()}\n")
    try:
        yield
    finally:
        path.unlink()


def replay(folder):
    c = contract(read(folder/"contract.json"))
    info = read(folder/"run.json")
    require(info["mode"] == "run", "diagnostics cannot be compared as benchmarks")
    manifest = read(folder/"evidence.json")
    require(isinstance(manifest, dict) and set(manifest) ==
            {"run.json", "contract.json", "validation.json", "windows.jsonl"},
            "incomplete evidence manifest")
    for name, fingerprint in manifest.items():
        require(digest(folder/name) == fingerprint, f"modified evidence: {name}")
    require(valid_checks(c, read(folder/"validation.json")), "validation failed")
    with (folder/"windows.jsonl").open(encoding="utf-8") as f:
        return c, info, summarize(c, (json.loads(line) for line in f))


def execute(args):
    c = contract(read(args.contract))
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", args.name), "invalid run id")
    root = args.root.resolve()
    folder = root / args.name
    folder.mkdir(parents=True, exist_ok=False)
    try:
        src = args.adapter.resolve(strict=True)
        fingerprint = digest(src)
        info = dict(name=args.name, mode=args.mode, adapter_sha256=fingerprint,
                    parent=args.parent, variant=args.variant, started_unix=time.time())
        save(folder/"run.json", info)
        save(folder/"contract.json", c)
        spec = importlib.util.spec_from_file_location("kernel_adapter", src)
        require(spec and spec.loader, "supply a Python adapter file")
        adapter = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = adapter
        # Execute the exact source we fingerprinted, without loading stale bytecode.
        source = src.read_bytes()
        require(hashlib.sha256(source).hexdigest() == fingerprint, "adapter changed")
        exec(compile(source, str(src), "exec"), adapter.__dict__)
        # Give each stage a separate copy. A hook must not redefine the contract.
        def call(stage):
            return getattr(adapter, stage)(folder, json.loads(encode(c)), args.variant)
        artifact = Path(call("build")).resolve(strict=True)
        require(artifact.is_file() and artifact.stat().st_size, "empty build artifact")
        info["build_sha256"] = digest(artifact)
        save(folder/"run.json", info)
        with reserve(root, c["device"]):
            if args.mode == "probe":
                save(folder/"probe.json", call("probe"))
                result = {"status": "diagnostic_only"}
            else:
                checks = call("validate")
                save(folder/"validation.json", checks)
                if not valid_checks(c, checks):
                    result = dict(status="validation_failed",
                                  failed=[k for k, v in checks.items() if not v])
                    save(folder/"summary.json", result)
                    return result
                require(digest(artifact) == info["build_sha256"], "build changed in validation")
                with (folder/"windows.jsonl").open("x", encoding="utf-8") as out:
                    for i, row in enumerate(call("benchmark")):
                        require(i < c["windows"], "too many windows")
                        out.write(encode(row) + "\n")
                        window(c, row)
                with (folder/"windows.jsonl").open(encoding="utf-8") as raw:
                    result = summarize(c, (json.loads(line) for line in raw))
        require(digest(artifact) == info["build_sha256"] and digest(src) == fingerprint,
                "build or adapter changed mid-run")
        require(read(folder/"contract.json") == c and read(folder/"run.json") == info,
                "saved run metadata changed")
        if args.mode == "run":
            names = ("contract.json", "run.json", "validation.json", "windows.jsonl")
            save(folder/"evidence.json", {n: digest(folder/n) for n in names})
        save(folder/"summary.json", result)
        return result
    except BaseException:
        (folder/"error.log").write_text(traceback.format_exc(), encoding="utf-8")
        raise


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="mode", required=True)
    for name in ("run", "probe"):
        p = commands.add_parser(name)
        p.add_argument("contract", type=Path)
        p.add_argument("adapter", type=Path)
        p.add_argument("name")
        p.add_argument("--variant", required=True)
        p.add_argument("--parent")
        p.add_argument("--root", type=Path, default=Path("experiments"))
    commands.add_parser("replay").add_argument("folder", type=Path)
    compare = commands.add_parser("compare")
    compare.add_argument("base", type=Path)
    compare.add_argument("candidate", type=Path)
    a = cli.parse_args()
    if a.mode == "compare":
        ca, ia, base = replay(a.base)
        cb, ib, candidate = replay(a.candidate)
        require(ca == cb, "contracts differ; repeat with matched controls")
        require(ia["adapter_sha256"] == ib["adapter_sha256"], "adapter mismatch")
        report = dict(base=base, candidate=candidate,
                      saved_p50_ms=base["p50_ms"] - candidate["p50_ms"],
                      saved_max_ms=base["max_ms"] - candidate["max_ms"])
    elif a.mode == "replay":
        report = replay(a.folder)[2]
    else:
        report = execute(a)
    print(encode(report))
    status = report.get("candidate", report)["status"]
    return 1 if status in ("deadline_miss", "validation_failed") else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        sys.exit(f"experiment error: {exc}")
