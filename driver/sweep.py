import os, sys
import re, shutil
import subprocess
from contextlib import chdir

from utils import run_command_and_collect, debug

# Gem5 location defaults to ~/gem5 or must be set as an env variable if else where. 
gem5_dir = os.environ.get('GEM5', os.path.expanduser('~/gem5'))
base_dir = os.path.join(os.getcwd(), "") #=> Depending on where you are running this from, this will change
base_res_dir = os.path.join(base_dir, "results")

# CSV Results will print here
csv_results_dir = os.path.join(base_res_dir, "csv_results")
# Sim Runs will use this dir, but will not be saved 
sim_results_dir = os.path.join(base_res_dir, "sim_results")
# Log files will be saved here 
log_results_dir = os.path.join(base_res_dir, "log_results")

# Build the workloads from this script and store the binary absolute location 
program_dict: dict[str, str] = {}
prgm_dir = os.path.join(base_dir, "program")
with chdir(prgm_dir):
    # Configure Step 
    cmd = ["cmake", "-B", "build-rv", "-DCMAKE_C_COMPILER=riscv64-linux-gnu-gcc"]
    result = subprocess.run(cmd)

    # Build Step 
    cmd = ["cmake", "--build", "build-rv"]
    result = subprocess.run(cmd)

    # Copy the binaries into gem5 
    build_dir = os.path.join(prgm_dir, "build-rv/bin")
    for curr_root, _, files in os.walk(build_dir):
        for filename in files:
            full_path = os.path.join(curr_root, filename)
            key = os.path.relpath(full_path, build_dir)
            program_dict[key] = full_path

for key, value in program_dict.items():
    print(f"Built and stored: {key} -> {value}")

# Store modified config paths 
config_dict: dict[str, str] = {}
config_dir = os.path.join(base_dir, "config")
for curr_root, _, files in os.walk(config_dir):
    for filename in files:
        full_path = os.path.join(curr_root, filename)
        key = os.path.relpath(full_path, config_dir)
        config_dict[key] = full_path

for key, value in config_dict.items():
    print(f"Found and stored config: {key} -> {value}")

# Gem5 Sim Arguments
args_dict: dict[str, str] = {
    # -------- These stay the same ------- #
    "--cpu-type":  "RiscvO3CPU",
    "--cpu-clock": "3GHz",
    "--sys-clock": "3GHz",
    "--width":     "4",
    "--caches":    "",
    "--l2cache":    "",
    # ----------- These change ---------- #
    "--rob":       "32",
    "--iq":        "32",
    "--lq":        "24",
    "--sq":        "16",
    "--regs":      "256",
    "--l1-mshrs":  "16",
    "--l2-mshrs":  "32",
    
    "--mem-type":  "SimpleMemory",
    "--mem-size":  "2GiB",
    "--memlat":    "25ns",

    # -------- Workload Commands --------- #
    "--cmd":       "no_path",
    "--options":   "no_opt",
}


# Primary Sweep ROB Question 1
csv_file_name = "rob_sweeps"
rob_dir_path = os.path.join(csv_results_dir, "q1")
log_dir_path = os.path.join(log_results_dir, "q1")
with chdir(gem5_dir):
    new_args = args_dict
    # Fixed settings, Make queues very large to test ROB only
    new_args["--iq"] = "1024"
    new_args["--lq"] = "512"
    new_args["--sq"] = "512"
    new_args["--l1-mshrs"] = "16" # Test MSHR limits separately
    new_args["--l2-mshrs"] = "32"

    for key, workload_path in program_dict.items(): 
        for rob_size in [32]:#, 48, 64, 96, 128, 192, 224, 256, 384, 512]:
            for mem_lat in [25]:#, 50, 100, 200, 400]
                for iters in [1, 200000]: # Baseline Run to remove setup then real data
                    new_args["--rob"] = str(rob_size)
                    new_args["--memlat"] = f"{mem_lat}ns"
                    new_args["--cmd"] = workload_path
                    new_args["--options"] = f"-mb 16 -fill 2 -iters {iters} -k 4"

                    # Log file name 
                    workload = os.path.basename(workload_path)
                    log_name = f"{workload}_rob{new_args['--rob']}_{new_args['--memlat']}_it{iters}"
                    
                    # Run command 
                    csv_file = os.path.join(rob_dir_path, f"{csv_file_name}.csv")
                    log_file = os.path.join(rob_dir_path, f"{log_dir_path}/{log_name}.log")
                    run_command_and_collect(config_dict["se_modified.py"], sim_results_dir, csv_file, log_file, args_dict)
        break

                    



   
