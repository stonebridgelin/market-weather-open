import json, numpy as np, pandas as pd
from . import config as C
_P = None
def params():
    global _P
    if _P is None: _P = json.load(open(C.PARAMS, encoding="utf-8"))
    return _P
def model_for(target, unit):
    spec = params()["models_by_target"][target]
    return spec.get(unit, spec["*"])
def predict(frame, target, unit, name=None):
    name = name or model_for(target, unit)
    m = params()["models"][f"{target}|{name}"]
    X = frame[m["features"]].values
    z = ((X - np.array(m["mean"])) / np.array(m["scale"])) @ np.array(m["coef"]) + m["intercept"]
    out = z if m["kind"] == "reg" else 1 / (1 + np.exp(-z))
    out = pd.Series(out, index=frame.index)
    out[frame[m["features"]].isna().any(axis=1)] = np.nan
    return out, name
