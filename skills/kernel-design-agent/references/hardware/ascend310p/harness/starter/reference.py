"""Replace these hooks and kernel.asc together. Rows are independent requests."""
import numpy as np


def inputs(c, case):
    rng = np.random.default_rng(c["seed"])
    n, width = c["requests"], 1024
    x = rng.integers(-32, 33, (c["steps"], n, width)).astype(np.float16) / 64
    h = rng.integers(-16, 17, (n, width)).astype(np.float16) / 64
    w = rng.choice([0.25, 0.5], size=width).astype(np.float16)
    if case == "cold":
        h.fill(0)
    elif case != "warm":
        raise ValueError(case)
    return x, h, w


def step(x, h, w):
    y = x.astype(np.float32) + h.astype(np.float32) * w.astype(np.float32)
    return y, y.copy()


def views(y, h):
    # Expose each logical output/state separately, excluding physical padding.
    return {"output": y, "history": h}
