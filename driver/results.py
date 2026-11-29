import re
import pandas as pd

TOL = 0.02
REGEST_FLOOR = 96
# Structures that can be swept, and the flag each one maps to
STRUCT_FLAGS = {"rob": "--rob", "sq": "--sq", "lq": "--lq",
                "iq": "--iq", "regs": "--regs", "l1_mshrs": "--l1-mshrs"}

# Parses run_ids like "gather_sq8_it200000" from the structure sweeps
STRUCT_RUN_RE = re.compile(
    r"^(?P<workload>[a-z]+)_(?P<struct>sq|lq|iq|regs|l1_mshrs)(?P<size>\d+)"
    r"(?:_\d+ns)?_it\d+$"
)

# Every column that identifies one simulated configuration, except the sweep point
BASE_KEY = ["workload", "memlat", "fill", "mb", "chase_k"]

def load_ok(csv_path):
    """Read a sweep CSV and keep only runs that completed with matching config."""
    df = pd.read_csv(csv_path)
    return df[df["status"] == "ok"].copy()

def kernel_ipc(df, key):
    """
    Pair each full run with its setup run on the same key, subtract setup
    counters, and return kernel IPC. `key` is the full identity of a point.
    """
    key = [c for c in key if c in df.columns]
    setup = df[df["role"] == "setup"].set_index(key)
    full = df[df["role"] == "full"].set_index(key)

    j = full.join(setup[["simInsts", "numCycles"]],
                  rsuffix="_setup", how="inner")
    j["kernel_insts"] = j["simInsts"] - j["simInsts_setup"]
    j["kernel_cycles"] = j["numCycles"] - j["numCycles_setup"]
    j = j[j["kernel_cycles"] > 0].copy()
    j["kernel_ipc"] = j["kernel_insts"] / j["kernel_cycles"]
    return j.reset_index()

def sweep_table(csv_path, sweep):
    df = load_ok(csv_path).reset_index(drop=True)

    if sweep == "rob":
        df["struct"] = "rob"
        df["size"] = df["rob"].astype(int)
    else:
        # Only take struct and size: workload and iters already exist as columns
        parsed = df["run_id"].str.extract(STRUCT_RUN_RE)[["struct", "size"]]
        df = pd.concat([df, parsed], axis=1).dropna(subset=["struct"])
        df = df[df["struct"] == sweep].copy()
        df["size"] = df["size"].astype(int)

    key = BASE_KEY + ["struct", "size"]
    return kernel_ipc(df, key)

def knee(sizes, ipcs, tol=TOL):
    """
    Smallest size whose next step (in size order) gains less than tol.
    Returns (knee, at_edge). at_edge=True means IPC was still rising at the
    largest size tested, so the knee is a lower bound.
    """
    pairs = sorted(zip(sizes, ipcs))
    for (s0, i0), (_, i1) in zip(pairs, pairs[1:]):
        if (i1 - i0) / i0 < tol:
            return s0, False
    return pairs[-1][0], True

def knees(csv_path, sweep, tol=TOL):
    """One knee per (workload, memlat) for the given sweep."""
    t = sweep_table(csv_path, sweep)
    rows = []
    for (workload, memlat), grp in t.groupby(["workload", "memlat"]):
        k, edge = knee(grp["size"].tolist(), grp["kernel_ipc"].tolist(), tol)
        rows.append({"workload": workload, "memlat": memlat, "sweep": sweep,
                     "knee": k, "at_edge": edge})
    return pd.DataFrame(rows)

def balanced_args(rob_knee, struct_knees_for_point):
    """
    Build the balanced arm's structure flags for one (workload, memlat).
    struct_knees_for_point: {"sq": 24, "lq": 36, "iq": 48, "regs": 128}
    Scales each knee by the ROB knee, so the balanced ratios are knee / rob_knee.
    The ratio is applied to the same ROB knee, so arms stay consistent.
    """
    args = {}
    for struct, flag in STRUCT_FLAGS.items():
        if struct in ("rob", "l1_mshrs") or struct not in struct_knees_for_point:
            continue
        ratio = struct_knees_for_point[struct] / rob_knee
        value = round(ratio * rob_knee)
        if struct == "regs":
            value = max(value, REGEST_FLOOR)
        args[flag] = str(value)
    return args

def balanced_for(workload, memlat, rob_k: dict, struct_k: dict):
    rob = rob_k.set_index(["workload", "memlat"]).loc[(workload, memlat), "knee"]
    point = {s: struct_k[s].set_index(["workload", "memlat"]).loc[(workload, memlat), "knee"]
             for s in struct_k}
    return rob, balanced_args(rob, point)

def knee_for(knee_df, workload, memlat):
    m = knee_df[(knee_df["workload"] == workload) & (knee_df["memlat"] == memlat)]
    if m.empty:
        have = sorted(set(zip(knee_df["workload"], knee_df["memlat"])))
        raise LookupError(f"No knee for {workload} at {memlat}. Have: {have}")
    return int(m.iloc[0]["knee"])

# def compare_adaptive(csv_path, ipc_tol=TOL):
#     """Adaptive vs best-fixed verdict per workload, latency and variant."""
#     t = kernel_ipc(load_ok(csv_path),
#                    BASE_KEY + ["policy", "policy_variant"])
#     fixed = t[(t["policy"] == "fixed") & (t["policy_variant"] == "best")]
#     adapt = t[t["policy"] == "adaptive"]

#     CAP = {"avg_active_rob": "rob", "avg_active_iq": "iq",
#            "avg_active_lq": "lq", "avg_active_sq": "sq"}
#     rows = []
#     for _, a in adapt.iterrows():
#         base = fixed[(fixed["workload"] == a["workload"]) &
#                      (fixed["memlat"] == a["memlat"])]
#         if base.empty:
#             rows.append({"workload": a["workload"], "memlat": a["memlat"],
#                          "variant": a["policy_variant"], "verdict": "no baseline"})
#             continue
#         b = base.iloc[0]
#         ipc_ratio = a["kernel_ipc"] / b["kernel_ipc"]
#         ratios = [float(a[c]) / float(b[cfg]) for c, cfg in CAP.items()
#                   if pd.notna(a.get(c)) and pd.notna(b.get(cfg)) and float(b[cfg]) > 0]
#         cap = sum(ratios) / len(ratios) if ratios else float("nan")
#         ok = ipc_ratio >= 1 - ipc_tol and pd.notna(cap) and cap < 1.0
#         rows.append({"workload": a["workload"], "memlat": a["memlat"],
#                      "variant": a["policy_variant"],
#                      "best_fixed_ipc": round(b["kernel_ipc"], 4),
#                      "adaptive_ipc": round(a["kernel_ipc"], 4),
#                      "ipc_ratio": round(ipc_ratio, 4),
#                      "capacity_ratio": round(cap, 4) if pd.notna(cap) else None,
#                      "verdict": "keep" if ok else "reject"})
#     return pd.DataFrame(rows)
