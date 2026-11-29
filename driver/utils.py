import csv
import os
import re
import shlex
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandas as pd

MAX_JOBS = max(1, len(os.sched_getaffinity(0)) // 2)

debug = True
KEEP_RUN_DIRS = False     # set True until you've checked one run by hand
isAdaptive = False

GEM5_DIR = os.environ.get("GEM5", os.path.expanduser("~/gem5"))
GEM5_BIN = os.path.join(GEM5_DIR, "build/RISCV/gem5.opt")

FLOAT_KEYS = {
    "hostSeconds", 
    "avg_active_rob", 
    "avg_active_iq",
    "avg_active_lq",
    "avg_active_sq"
}

# stats.txt key -> regex
KEEP = {
    "simInsts":       r"^simInsts\s+(\d+)",
    "numCycles":      r"^system\.cpu\.numCycles\s+(\d+)",
    "ROBFullEvents":  r"^system\.cpu\.rename\.ROBFullEvents\s+(\d+)",
    "IQFullEvents":   r"^system\.cpu\.rename\.IQFullEvents\s+(\d+)",
    "LQFullEvents":   r"^system\.cpu\.rename\.LQFullEvents\s+(\d+)",
    "SQFullEvents":   r"^system\.cpu\.rename\.SQFullEvents\s+(\d+)",
    "l1d_no_mshrs":   r"^system\.cpu\.dcache\.blockedCycles::no_mshrs\s+(\d+)",
    "l1d_misses":     r"^system\.cpu\.dcache\.overallMisses::total\s+(\d+)",
    "l2_misses":      r"^system\.l2\.overallMisses::total\s+(\d+)",
    "loads":          r"^system\.cpu\.commitStats0\.numLoadInsts\s+(\d+)",
    "stores":         r"^system\.cpu\.commitStats0\.numStoreInsts\s+(\d+)",
    "branch_mispred": r"^system\.cpu\.commit\.branchMispredicts\s+(\d+)",
    "hostSeconds":    r"^hostSeconds\s+([\d.]+)",
}

# stats key -> CSV column
STAT_TO_COL = {
    "simInsts": "simInsts", "numCycles": "numCycles",
    "ROBFullEvents": "rob_full", "IQFullEvents": "iq_full",
    "LQFullEvents": "lq_full", "SQFullEvents": "sq_full",
    "l1d_no_mshrs": "l1d_no_mshrs", "l1d_misses": "l1d_misses",
    "l2_misses": "l2_misses", "loads": "loads", "stores": "stores",
    "branch_mispred": "branch_mispred", "hostSeconds": "host_seconds",
}

# Missing *FullEvents lines mean the event never fired, so record 0
EVENT_STATS = {"ROBFullEvents", "IQFullEvents", "LQFullEvents", "SQFullEvents"}

SECTION_RE = re.compile(r"^\[(.+?)\]\s*$", re.MULTILINE)

# output column -> (config.ini section, key)
CONFIG_KEYS = {
    "cfg_rob":      ("system.cpu",            "numROBEntries"),
    "cfg_iq":       ("system.cpu.instQueues", "numEntries"),
    "cfg_lq":       ("system.cpu",            "LQEntries"),
    "cfg_sq":       ("system.cpu",            "SQEntries"),
    "cfg_regs":     ("system.cpu",            "numPhysIntRegs"),
    "cfg_l1_mshrs": ("system.cpu.dcache",     "mshrs"),
    "cfg_l2_mshrs": ("system.l2",             "mshrs"),
    "cfg_memlat":   ("system.mem_ctrls",      "latency"),
}

# gem5 flag -> CSV column (requested values)
FLAG_TO_COL = {
    "--rob": "rob", "--iq": "iq", "--lq": "lq", "--sq": "sq",
    "--regs": "regs", "--l1-mshrs": "l1_mshrs", "--l2-mshrs": "l2_mshrs",
    "--memlat": "memlat",
}

# (requested column, applied column) pairs to check for mismatches
CHECK_PAIRS = [
    ("rob", "cfg_rob"), ("iq", "cfg_iq"), ("lq", "cfg_lq"), ("sq", "cfg_sq"),
    ("regs", "cfg_regs"), ("l1_mshrs", "cfg_l1_mshrs"),
    ("l2_mshrs", "cfg_l2_mshrs"), ("memlat", "cfg_memlat"),
]

COLUMNS = [
    # Identity
    "run_id", "workload", "chase_k", "mb", "fill", "iters", "role",
    # Swept parameters (requested)
    "rob", "iq", "lq", "sq", "regs", "l1_mshrs", "l2_mshrs", "memlat",
    # Config applied (from config.ini)
    "cfg_rob", "cfg_iq", "cfg_lq", "cfg_sq", "cfg_regs",
    "cfg_l1_mshrs", "cfg_l2_mshrs", "cfg_memlat",
    # Raw counters (from stats.txt)
    "simInsts", "numCycles", "loads", "stores", "branch_mispred",
    "l1d_misses", "l1d_no_mshrs", "l2_misses",
    "rob_full", "iq_full", "lq_full", "sq_full",
    # Status
    "status", "host_seconds",
]


def setup_command(config_path, res_dir, args):
    cmd = [GEM5_BIN, "-d", res_dir, config_path]
    for key, value in args.items():
        cmd.append(f"{key}={value}" if value != "" else key)
    return cmd


def parse_options(opt_string):
    """'-mb 16 -fill 2 -iters 1 -k 4' -> {'mb': '16', 'fill': '2', ...}"""
    tokens = shlex.split(opt_string)
    return {k.lstrip("-"): v for k, v in zip(tokens[::2], tokens[1::2])}


def ticks_to_ns_str(value):
    """config.ini stores latency in ticks (1 tick = 1 ps): 25000 -> '25ns'."""
    if value in (None, ""):
        return ""
    return f"{int(value) / 1000:g}ns"


def process_stats(res_dir):
    text = open(os.path.join(res_dir, "stats.txt")).read()
    row = {}
    for key, pattern in KEEP.items():
        m = re.search(pattern, text, re.MULTILINE)
        if not m:
            row[key] = None
        elif key in FLOAT_KEYS:
            row[key] = float(m.group(1))
        else:
            row[key] = int(m.group(1))
    return row


def process_config_ini(res_dir):
    text = open(os.path.join(res_dir, "config.ini")).read()
    parts = SECTION_RE.split(text)
    sections = dict(zip(parts[1::2], parts[2::2]))
    out = {}
    for col, (section, key) in CONFIG_KEYS.items():
        body = sections.get(section, "")
        m = re.search(rf"^{re.escape(key)}=(.+)$", body, re.MULTILINE)
        out[col] = m.group(1).strip() if m else None
    return out


def blank_row():
    return {col: "" for col in COLUMNS}


def identity_fields(res_dir, args):
    opts = parse_options(args["--options"])
    workload = os.path.basename(args["--cmd"])
    iters = int(opts["iters"])
    row = blank_row()
    row["workload"] = workload
    row["chase_k"] = opts.get("k", "") if workload == "chase" else ""
    row["mb"] = opts.get("mb", "")
    row["fill"] = opts.get("fill", "")
    row["iters"] = iters
    row["role"] = "setup" if iters == 1 else "full"
    for flag, col in FLAG_TO_COL.items():
        row[col] = args.get(flag, "")
    return row


def setup_rows_for_csv(res_dir, args, config_row, stats_row, run_id):
    row = identity_fields(res_dir, args)
    row["run_id"] = run_id

    # Applied config values
    for col in CONFIG_KEYS:
        row[col] = config_row.get(col) or ""
    row["cfg_memlat"] = ticks_to_ns_str(config_row.get("cfg_memlat"))

    # Counters; a missing event line means it never fired
    for stat, col in STAT_TO_COL.items():
        value = stats_row.get(stat)
        if value is None:
            value = 0 if stat in EVENT_STATS else ""
        row[col] = value

    # Status: any requested value that didn't reach the config is a mismatch
    mismatch = any(str(row[req]) != str(row[cfg]) for req, cfg in CHECK_PAIRS)
    row["status"] = "config_mismatch" if mismatch else "ok"
    return row

csv_lock = threading.Lock()

def add_to_csv(path, row):
    with csv_lock:
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS, restval="")
            if new:
                w.writeheader()
            w.writerow(row)


def run_command_and_collect(config_path, res_dir, csv_file, log_file, args, run_id):
    cmd = setup_command(config_path, res_dir, args)

    with csv_lock:
        if debug:
            print(f"Running: {run_id}", shlex.join(cmd))

        parent = os.path.dirname(log_file)
        if parent:
            os.makedirs(parent, exist_ok=True)

        parent = os.path.dirname(csv_file)
        if parent:
            os.makedirs(parent, exist_ok=True)

    with open(log_file, "w") as log:
        rc = subprocess.run(cmd, cwd=GEM5_DIR, stdout=log,
                            stderr=subprocess.STDOUT).returncode

    if rc != 0:
        row = identity_fields(res_dir, args, run_id)
        row["status"] = "failed"
    else:
        row = setup_rows_for_csv(res_dir, args,
                                 process_config_ini(res_dir),
                                 process_stats(res_dir),
                                 run_id)
    
    add_to_csv(csv_file, row)

    if not KEEP_RUN_DIRS:
        shutil.rmtree(res_dir, ignore_errors=True)
    return row

def run_job(job):
    config_path, res_dir, csv_path, log_path, args = job
    run_id = os.path.basename(res_dir)
    return run_command_and_collect(config_path, res_dir, csv_path, log_path, args, run_id)

def schedule_jobs(jobs):
    with ThreadPoolExecutor(max_workers=MAX_JOBS) as ex:
        futures = {ex.submit(run_job, job): os.path.basename(job[1]) for job in jobs}
        for fut in as_completed(futures):
            run_id = futures[fut]
            try:
                row = fut.result()
                print(f"done {run_id}: {row['status']}")
            except Exception as e:
                print(f"crashed {run_id}: {e}")

# These are the adaptive policy modifications 
def update_to_adaptive():
    COLUMNS = [
        # Identity
        "run_id", "workload", "chase_k", "mb", "fill", "iters", "role",
        # Swept parameters (requested)
        "rob", "iq", "lq", "sq", "regs", "l1_mshrs", "l2_mshrs", "memlat",
        # Config applied (from config.ini)
        "cfg_rob", "cfg_iq", "cfg_lq", "cfg_sq", "cfg_regs",
        "cfg_l1_mshrs", "cfg_l2_mshrs", "cfg_memlat",
        # Raw counters (from stats.txt)
        "simInsts", "numCycles", "loads", "stores", "branch_mispred",
        "l1d_misses", "l1d_no_mshrs", "l2_misses",
        "rob_full", "iq_full", "lq_full", "sq_full",
        # Adaptive policy (blank for fixed-size arms)
        "policy", "policy_variant", "level_changes", "intervals_above_ideal",
        "avg_active_rob", "avg_active_iq", "avg_active_lq", "avg_active_sq",
        # Status
        "status", "host_seconds",
    ] 

    KEEP.update({
        "level_changes":    r"^system\.cpu\.adaptive\.levelChanges\s+(\d+)",
        "intervals_above":  r"^system\.cpu\.adaptive\.intervalsAboveIdeal\s+(\d+)",
        "avg_active_rob":   r"^system\.cpu\.adaptive\.avgActiveROB\s+([\d.]+)",
        "avg_active_iq":    r"^system\.cpu\.adaptive\.avgActiveIQ\s+([\d.]+)",
        "avg_active_lq":    r"^system\.cpu\.adaptive\.avgActiveLQ\s+([\d.]+)",
        "avg_active_sq":    r"^system\.cpu\.adaptive\.avgActiveSQ\s+([\d.]+)",
    })

    STAT_TO_COL.update({
        "level_changes": "level_changes",
        "intervals_above": "intervals_above_ideal",
        "avg_active_rob": "avg_active_rob",
        "avg_active_iq": "avg_active_iq",
        "avg_active_lq": "avg_active_lq",
        "avg_active_sq": "avg_active_sq",
    })