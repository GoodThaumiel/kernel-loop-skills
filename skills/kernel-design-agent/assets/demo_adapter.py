"""Portable smoke test only. No production hardware or model is required."""
import time


def build(folder, contract, variant):
    expressions = {
        "base": "sum(x*x for x in values)",
        "candidate": "sum(map(mul, values, values))",
        "broken": "sum(x*x for x in values[:-1])",
    }
    program = folder / "kernel.py"
    program.write_text("from operator import mul\ndef kernel(values):\n    return "
                       + expressions[variant] + "\n", encoding="utf-8")
    return program


def load(folder):
    namespace = {}
    path = folder / "kernel.py"
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), namespace)
    return namespace["kernel"]


def validate(folder, contract, variant):
    kernel = load(folder)
    n = 4096
    return {"regular": kernel(range(n)) == n*(n-1)*(2*n-1)//6,
            "tail": kernel([-3, 1, 0, 2, -1]) == 15,
            "empty": kernel([]) == 0}


def benchmark(folder, contract, variant):
    kernel = load(folder)
    values = list(range(4096))
    for _ in range(3):
        kernel(values)
    results = []
    for _ in range(contract["windows"]):
        events = []
        start = time.perf_counter_ns()
        for _ in range(contract["requests"]):
            kernel(values)
            events.append([(time.perf_counter_ns()-start)/1e6, 1])
        results.append(events)
    return results


def probe(folder, contract, variant):
    kernel = load(folder)
    return {"tail_input": [-3, 1, 0, 2, -1], "result": kernel([-3, 1, 0, 2, -1])}
