#!/usr/bin/env python3
"""Ascend 310P preset for Kernel Design Agent. Run on the CANN host/container."""
import argparse
import csv
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3] / "scripts"))
import experiment as ex

require, read, save, digest = ex.require, ex.read, ex.save, ex.digest
NAMES = ("x", "state", "weights", "y")


def doctor(device):
    import numpy as np
    home = os.getenv("ASCEND_HOME_PATH") or os.getenv("ASCEND_TOOLKIT_HOME")
    require(home, "source the installed CANN set_env.sh first (ASCEND_HOME_PATH missing)")
    root = Path(home).resolve()
    for f in ("include/acl/acl.h", "lib64/libascendcl.so", "lib64/libruntime.so"):
        require((root/f).is_file(), f"missing {root/f}")
    details = {}
    for tool in ("bisheng", "g++"):
        path = shutil.which(tool)
        require(path, "missing tool: " + tool)
        details[tool] = [path, subprocess.check_output(
            [path, "--version"], text=True, stderr=subprocess.STDOUT).splitlines()[0]]
    lib = ctypes.CDLL("libascendcl.so")
    lib.aclrtGetSocName.restype = ctypes.c_char_p
    count = ctypes.c_uint32()
    err = lib.aclInit(None)
    require(not err, f"aclInit failed ({err}), check device mapping and driver")
    try:
        err = lib.aclrtGetDeviceCount(ctypes.byref(count))
        require(not err and 0 <= device < count.value,
                f"ACL status {err}, {count.value} logical devices, requested {device}")
        err = lib.aclrtSetDevice(device)
        require(not err, f"aclrtSetDevice({device}) failed: {err}")
        try:
            soc = (lib.aclrtGetSocName() or b"").decode()
            require(re.fullmatch(r"Ascend310P\w*", soc), f"expected Ascend310P, got {soc}")
        finally:
            lib.aclrtResetDevice(device)
    finally:
        lib.aclFinalize()
    return dict(soc=soc, logical=device, count=count.value, cann=str(root),
                tools=details, arch=platform.machine(), numpy=np.__version__,
                visible=os.environ.get("ASCEND_RT_VISIBLE_DEVICES", ""),
                msprof=shutil.which("msprof"))


def invoke(path, args, log):
    cmd = list(map(str, args))
    with (path/log).open("a", encoding="utf-8") as f:
        print(ex.encode(cmd), file=f, flush=True)
        rc = subprocess.run(cmd, cwd=path, stdout=f, stderr=subprocess.STDOUT).returncode
    if rc:
        tail = (path/log).read_text(errors="replace")[-1400:]
        raise RuntimeError(f"exit {rc}, see {path/log}\n{tail}")


def hash_inputs(c):
    return hashlib.sha256(ex.encode(c).encode()).hexdigest()


def reference(folder):
    scope = {"__file__": str(folder/"reference.py"), "__name__": "model_reference"}
    exec(compile((folder/"reference.py").read_bytes(), scope["__file__"], "exec"), scope)
    return SimpleNamespace(**{key: scope[key] for key in ("inputs", "step", "views")})


def arrays(module, c, case):
    import numpy as np
    x, h, w = module.inputs(c, case)
    values = [np.ascontiguousarray(a) for a in (x, h, w)]
    for name, array, dims in zip(NAMES, values, [(c["steps"], c["requests"]),
                                                 (c["requests"],), ()]):
        dtype, width = c["layout"][name]
        require(array.shape == (*dims, width) and array.dtype == np.dtype(dtype),
                f"{name} expected {dims} + ({width},) {dtype}, got {array.shape} {array.dtype}")
    return values


def build(folder, c, variant):
    project = Path(os.environ["KDA_PROJECT"])
    for name in ("reference.py", "kernel.asc", "config.json"):
        shutil.copyfile(project/name, folder/name)
    if (project/"include").is_dir():
        shutil.copytree(project/"include", folder/"include")
    shutil.copyfile(HERE/"runner.cpp", folder/"runner.cpp")
    cfg = read(folder/"config.json")
    defines = cfg.pop("variants")[variant]
    require(hash_inputs(cfg) == c["config_digest"] and
            digest(folder/"reference.py") == c["reference_digest"] and
            digest(folder/"runner.cpp") == c["runner_digest"], "project changed during build")
    require(isinstance(defines, dict), "variant must map compiler macros to integers")
    flags = []
    for k, v in sorted(defines.items()):
        require(re.fullmatch("[A-Za-z_][A-Za-z_0-9]*", k) and type(v) is int
                and k not in {"KDA_"+key.upper()+"_BYTES" for key in NAMES}, "invalid macro")
        flags.append(f"-D{k}={v}")
    import numpy as np
    for name in NAMES:
        dtype, cols = c["layout"][name]
        flags.append(f"-DKDA_{name.upper()}_BYTES={np.dtype(dtype).itemsize*cols}")
    env = c["toolchain"]
    root = Path(env["cann"])
    lib = "-L" + str(root/"lib64")
    invoke(folder, [env["tools"]["bisheng"][0], "-x", "asc", "--npu-soc="+env["soc"],
                    "-O3", "-shared", "-fPIC", *flags, "kernel.asc", "-o", "libkda.so",
                    lib, "-lascendcl", "-lruntime"], "build.log")
    invoke(folder, [env["tools"]["g++"][0], "-std=c++17", "-O2", "runner.cpp",
                    "-I"+str(root/"include"), lib, "-L.", "-Wl,-rpath,$ORIGIN",
                    "-Wl,--disable-new-dtags", "-lkda", "-lascendcl", "-o", "runner"], "build.log")
    files = ["runner", "libkda.so", "kernel.asc", "runner.cpp", "reference.py", "config.json"]
    files += [str(p.relative_to(folder)) for p in (folder/"include").rglob("*") if p.is_file()]
    save(folder/"build.json", {key: digest(folder/key) for key in files})
    return folder/"build.json"


def run_device(folder, c, name, mode, data, batch, count):
    import numpy as np
    hashes = read(folder/"build.json")
    for key in ("runner", "libkda.so", "reference.py"):
        require(digest(folder/key) == hashes[key], f"{key} changed")
    d = folder/name
    d.mkdir()
    for key, array in zip(NAMES, data):
        array.tofile(d/(key+".bin"))
    sizes = [int(np.dtype(c["layout"][key][0]).itemsize * c["layout"][key][1])
             for key in NAMES]
    device = c["toolchain"]["logical"]
    argv = ["../runner", mode, device, c["requests"], batch, c["blocks"], c["steps"],
            0 if mode == "validate" else c["warmup"], count, c.get("cut", 0), *sizes,
            c["workspace_bytes"], int(c["return_state"]), c["toolchain"]["soc"]]
    if c.get("msprof"):
        argv = [c["toolchain"]["msprof"], "--output=./profile", *argv]
    invoke(d, argv, "runner.log")
    with (d/"timings.csv").open() as f:
        timings = list(csv.DictReader(f))
    windows, events = [], {}
    pos = 0
    for window in range(count):
        completions = []
        for offset in range(0, c["requests"], batch):
            require(pos < len(timings), "missing micro-batch")
            row = timings[pos]
            pos += 1
            m = min(batch, c["requests"]-offset)
            require([int(row[k]) for k in ("window", "offset", "count")] == [window, offset, m],
                    "unexpected micro-batch")
            completions.append([float(row["completion_ms"]), m])
            if mode == "probe":
                value = float(row["kernel_ms"])
                require(ex.positive(value), "invalid device event")
                events.setdefault(str(m), []).append(value)
        ex.window(c, completions)
        windows.append(completions)
    require(pos == len(timings), "extra timings")
    if mode == "validate":
        result = []
        for key, file in [("y", "y.bin"), ("state", "updated.bin")]:
            dtype, width = c["layout"][key]
            shape = (count, c["requests"], width)
            require((d/file).stat().st_size == math.prod(shape)*np.dtype(dtype).itemsize,
                    f"wrong size for {file}")
            result.append(np.fromfile(d/file, dtype=dtype).reshape(shape))
        return result
    if mode == "probe":
        return {k: {"median_ms": statistics.median(v), "samples": len(v)}
                for k, v in events.items()}
    return windows


def metrics(actual, gold):
    import numpy as np
    a, b = (np.asarray(v, dtype=np.float64) for v in (actual, gold))
    require(a.shape == b.shape and a.size, "logical tensor shape mismatch or empty tensor")
    a, b = a.ravel(), b.ravel()
    if not (np.isfinite(a).all() and np.isfinite(b).all()):
        return {"finite": False}
    diff = np.abs(a-b)
    na, nb = np.linalg.norm(a), np.linalg.norm(b)
    cos = (float(na == nb) if na == 0 or nb == 0 else
           float(np.clip(np.dot(a, b)/(na*nb), -1., 1.)))
    return {"finite": True, "mse": float(np.mean(diff**2)), "cos": cos,
            "max_abs": float(diff.max()), "worst_index": int(diff.argmax())}


def validate(folder, c, variant):
    import numpy as np
    module = reference(folder)
    ok = dict.fromkeys(c["checks"], True)
    report = []
    n = c["requests"]
    for idx, case in enumerate(c["cases"]):
        data = arrays(module, c, case)
        batch = c["micro_batch"]
        normal = run_device(folder, c, f"check-{idx}", "validate", data, batch, c["steps"])
        order = np.random.default_rng(c["seed"]+idx).permutation(n)
        inv = np.argsort(order)
        x, h, w = data
        other = [x[:, order], h[order], w]
        changed = run_device(folder, c, f"remap-{idx}", "validate", other,
                             n if batch < n else max(1,n//2), c["steps"])
        for t in range(c["steps"]):
            y, h = module.step(x[t], h, w)
            gold = module.views(y, h)
            a = module.views(normal[0][t], normal[1][t])
            b = module.views(changed[0][t, inv], changed[1][t, inv])
            require(set(gold) == set(a) == set(b) == set(c["checks_per_tensor"]),
                    "missing or unexpected logical tensor")
            for key, limits in c["checks_per_tensor"].items():
                left, right = np.asarray(a[key]), np.asarray(b[key])
                same = (left.shape == right.shape and left.dtype == right.dtype and
                        left.tobytes() == right.tobytes())
                ok["permutation"] &= same
                for label, value in [("normal", left), ("remap", right)]:
                    m = metrics(value, gold[key])
                    passed = m["finite"] and all(
                        (m[k] >= bound if k == "cos" else m[k] <= bound)
                        for k, bound in limits.items())
                    ok["tensor:"+key] &= passed
                    report.append(dict(case=case, step=t, tensor=key, path=label,
                                       same=same, passed=passed, **m))
        save(folder/"metrics.json", report)
    return ok


def benchmark(folder, c, variant):
    data = arrays(reference(folder), c, c["cases"][0])
    for key, value in zip(NAMES, data):
        require(hashlib.sha256(value.tobytes()).hexdigest() ==
                digest(folder/"check-0"/(key+".bin")), "benchmark input changed")
    return run_device(folder, c, "bench", "bench", data, c["micro_batch"], c["windows"])


def probe(folder, c, variant):
    data = arrays(reference(folder), c, c["cases"][0])
    result = run_device(folder, c, "diagnostic", "probe", data, c["micro_batch"], c["windows"])
    if c["msprof"]:
        result["profile"] = profile_summary(folder/"diagnostic"/"profile", c)
    return result


def profile_summary(path, c):
    """Only align rows to batch sizes when the profile has exactly one op per launch."""
    files = sorted(path.rglob("op_summary*.csv"))
    if len(files) != 1:
        return {"unparsed": "Expected one op_summary CSV; inspect raw msprof output"}
    with files[0].open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    n, batch = c["requests"], c["micro_batch"]
    plan = [min(batch,n-i) for i in range(0,n,batch)]
    if (len(rows) != len(plan)*(c["windows"]+c["warmup"])
            or len({r.get("Op Name") for r in rows}) != 1):
        return {"unparsed": "Not one row per launch; inspect raw msprof output"}
    rows = rows[c["warmup"]*len(plan):]
    summary = {}
    for i, row in enumerate(rows):
        group = summary.setdefault(str(plan[i % len(plan)]), {})
        for col in ("Task Duration(us)", "vec_time(us)", "mac_time(us)", "scalar_time(us)",
                    "mte1_time(us)", "mte2_time(us)", "mte3_time(us)"):
            try:
                value = float(row.get(col, ""))
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                group.setdefault(col, []).append(value)
    return {size: {k: statistics.median(v) for k, v in cols.items()}
            for size, cols in summary.items()}

def make_contract(args):
    import numpy as np
    c = read(args.project/"config.json")
    variants = c.pop("variants")
    require(args.variant in variants, f"choose a variant: {list(variants)}")
    c["config_digest"] = hash_inputs(c)
    for k in ("requests", "micro_batch", "steps", "blocks", "windows", "warmup", "workspace_bytes"):
        require(type(c[k]) is int and 0 <= c[k] <= 0xffffffff, "invalid "+k)
    require(0 < c["micro_batch"] <= c["requests"] and c["steps"] and c["blocks"],
            "invalid micro_batch, steps or blocks")
    require(type(c["return_state"]) is bool, "return_state must be boolean")
    require(isinstance(c["cases"], list) and c["cases"] and all(map(ex.text_id,c["cases"])),
            "missing test cases")
    for k in NAMES:
        typ, width = c["layout"][k]
        require(typ in ("float16","float32","int32","int8","uint8","uint16"),
                f"unknown data type: {typ}")
        require(type(width) is int and 0 <= width <= 0xffffffff, "invalid row size")
        require(width*np.dtype(typ).itemsize % 32 == 0, f"pad {k} to 32 bytes")
        require(width or k in ("state", "weights"), f"empty {k}")
    require(c["checks_per_tensor"], "empty thresholds")
    for key, limits in c["checks_per_tensor"].items():
        require(isinstance(limits, dict) and limits, f"missing thresholds: {key}")
        for metric, bound in limits.items():
            require(type(bound) in (int,float) and math.isfinite(bound)
                    and ((metric == "cos" and -1 <= bound <= 1)
                         or (metric in ("mse","max_abs") and bound >= 0)),
                    "invalid threshold "+metric)
    c["checks"] = ["permutation"] + ["tensor:"+k for k in c["checks_per_tensor"]]
    c["runner_digest"] = digest(HERE/"runner.cpp")
    c["reference_digest"] = digest(args.project/"reference.py")
    visible = os.environ.get("ASCEND_RT_VISIBLE_DEVICES", "")
    c["device"] = args.device_key or f"acl:{visible}:{args.device}"
    args.root.mkdir(parents=True, exist_ok=True)
    with ex.reserve(args.root, c["device"]):
        c["toolchain"] = env = doctor(args.device)
    c["environment"] = env["soc"]+" "+env["cann"]
    c["boundary"] = "host pinned input ready through H2D, compute, output D2H, stream sync"
    if c["return_state"]:
        c["boundary"] += " including state D2H"
    c["cut"] = getattr(args,"cut",0)
    c["msprof"] = getattr(args,"msprof",False)
    require(0 <= c["cut"] <= 0xffffffff, "invalid cut")
    require(not c["msprof"] or env["msprof"], "msprof not found in PATH")
    return ex.contract(c)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cmd = cli.add_subparsers(dest="mode", required=True)
    cmd.add_parser("init").add_argument("dest", type=Path)
    cmd.add_parser("doctor").add_argument("--device", type=int, default=0)
    for mode in ("run", "probe"):
        p = cmd.add_parser(mode)
        p.add_argument("name", help="new experiment identifier")
        p.add_argument("--project", type=Path, default=HERE/"starter")
        p.add_argument("--root", type=Path, default=Path("experiments"))
        p.add_argument("--variant", default="base")
        p.add_argument("--parent")
        p.add_argument("--device", type=int, default=0, help="logical ACL device")
        p.add_argument("--device-key", help="stable physical device label for cooperative lock")
        if mode == "probe":
            p.add_argument("--cut", type=int, default=0)
            p.add_argument("--msprof", action="store_true")
    args = cli.parse_args()
    if args.mode == "init":
        shutil.copytree(HERE/"starter", args.dest)
        print("Created",args.dest)
        return 0
    if args.mode == "doctor":
        print(ex.encode(doctor(args.device)))
        return 0
    args.project = args.project.resolve(strict=True)
    os.environ["KDA_PROJECT"] = str(args.project)
    args.adapter = Path(__file__)
    c = make_contract(args)
    with tempfile.TemporaryDirectory() as tmp:
        args.contract = Path(tmp)/"contract.json"
        save(args.contract,c)
        result = ex.execute(args)
    print(ex.encode(result))
    if args.mode=="probe":
        print(ex.encode(read(args.root/args.name/"probe.json")))
    return int(result["status"] in ("deadline_miss","validation_failed"))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ImportError, KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
        sys.exit(f"310P harness: {exc}")
