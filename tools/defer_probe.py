"""How many prompt tokens does one task cost with MCP deferred loading off, against forced on, for catalogs of different sizes?

Real model, real harness process, a fake MCP server with FILL_N filler tools (tests/fake_mcp_server.py, about 1,000 bytes each in the catalog).
The endpoint comes from the environment (VLLM_BASE_URL and VLLM_MODEL, or HARNESS_BASE_URL and HARNESS_MODEL). Nothing is written to the repo.

    python tools/defer_probe.py --sizes 7 12 20 33 --tasks echo four eight --runs 5 --jobs 4 --out probe.jsonl
    python tools/defer_probe.py --report probe.jsonl

Tasks: `echo` needs one tool of the catalog, `four` and `eight` need that many different ones (so deferral has to load that many definitions).
A run counts only if the harness's own [stats] line shows every required tool was called. The sum of the `[usage] in=` numbers is the cost.
"""
import argparse
import collections
import concurrent.futures as cf
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(ROOT, "src", "harness", "harness_vllm.py")
SERVER = os.path.join(ROOT, "tests", "fake_mcp_server.py")
LOOKUPS = lambda k: ", ".join(f"svc_{i:02d}_lookup" for i in range(k))          # noqa: E731
TASKS = {
    "echo": ("Use the svc echo tool once with text 'alpha' and tell me what it returned.", {"svc__echo": 1}),
    "four": (f"Call these four tools, one at a time, each with account_id 'A1', waiting for each result: {LOOKUPS(4)}. Then write the results on one line.",
             {f"svc__svc_{i:02d}_lookup": 1 for i in range(4)}),
    "eight": (f"Call these eight tools, one at a time, each with account_id 'A1', waiting for each result: {LOOKUPS(8)}. Then write the results on one line.",
              {f"svc__svc_{i:02d}_lookup": 1 for i in range(8)}),
}


def run_one(n, mode, task, run):
    prompt, need = TASKS[task]
    wd = tempfile.mkdtemp(prefix="defer_probe_")
    try:
        cfg = {"servers": {"svc": {"type": "stdio", "command": sys.executable, "args": [SERVER], "trust": "always", "env": ["FAKE_MCP_ERA", "FILL_N"]}}}
        with open(os.path.join(wd, ".harness.mcp.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        with open(os.path.join(wd, ".harness.mcp.json"), "rb") as f:     # written just above: without vouching the harness leaves it out
            checked = hashlib.sha256(f.read()).hexdigest()
        env = dict(os.environ, FAKE_MCP_ERA="legacy", FILL_N=str(n), HARNESS_TOOL_DEFER=mode, HARNESS_EOF_GRACE="5", PYTHONUTF8="1",
                   HARNESS_TRUSTED_SHA256=checked)
        p = subprocess.run([sys.executable, "-X", "utf8", HARNESS, os.path.join(wd, "s.json")], input="/mcp\n" + prompt + "\n", capture_output=True,
                           text=True, encoding="utf-8", errors="replace", cwd=wd, env=env, timeout=900)
    finally:
        shutil.rmtree(wd, ignore_errors=True)
    out = p.stdout + "\n" + p.stderr
    ins = [int(x) for x in re.findall(r"\[usage\] in=(\d+)", out)]
    stats = re.search(r"\[stats\] (\{.*\})", out)
    by_tool = json.loads(stats.group(1)).get("by_tool", {}) if stats else {}
    size = re.search(r"catalog (\d+) bytes", out)
    return {"n": n, "mode": mode, "task": task, "run": run, "rounds": len(ins), "total_in": sum(ins), "exit": p.returncode,
            "catalog_bytes": int(size.group(1)) if size else None, "ok": bool(ins) and all(by_tool.get(k, 0) >= v for k, v in need.items())}


def report(path):
    rows = [json.loads(line) for line in open(path, encoding="utf-8")]
    good = [r for r in rows if r["ok"] and r["exit"] == 0]
    print(f"{len(rows)} runs, {len(rows) - len(good)} did not call every required tool (left out)")
    groups = collections.defaultdict(list)
    for r in good:
        groups[(r["task"], r["n"], r["mode"])].append(r)
    mean = lambda rs, k: statistics.mean(r[k] for r in rs)                          # noqa: E731
    med = lambda rs, k: statistics.median(r[k] for r in rs)                         # noqa: E731
    print("task     n catalog_B |  off median (rounds, runs) |   on median (rounds, runs) | on/off median (mean)")
    for task in TASKS:
        for n in sorted({k[1] for k in groups if k[0] == task}):
            off, on = groups.get((task, n, "0"), []), groups.get((task, n, "1"), [])
            if off and on:
                print(f"{task:6s} {n:3d} {on[0]['catalog_bytes'] or 0:9d} | {med(off, 'total_in'):9.0f} ({med(off, 'rounds'):4.1f}, {len(off)}) "
                      f"| {med(on, 'total_in'):9.0f} ({med(on, 'rounds'):4.1f}, {len(on)}) | {med(on, 'total_in') / med(off, 'total_in'):.2f} "
                      f"({mean(on, 'total_in') / mean(off, 'total_in'):.2f})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sizes", type=int, nargs="+", default=[7, 12, 20, 33], help="FILL_N values (about 1 KB each)")
    ap.add_argument("--tasks", nargs="+", choices=list(TASKS), default=["echo", "four", "eight"])
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--jobs", type=int, default=4, help="runs in parallel")
    ap.add_argument("--out", default="defer_probe.jsonl")
    ap.add_argument("--report", metavar="FILE", help="print the table of an earlier --out file and exit")
    a = ap.parse_args()
    if a.report:
        return report(a.report)
    jobs = [(n, m, t, r) for n in a.sizes for m in "01" for t in a.tasks for r in range(1, a.runs + 1) if n >= (0 if t == "echo" else len(TASKS[t][1]))]
    with cf.ThreadPoolExecutor(a.jobs) as ex, open(a.out, "a", encoding="utf-8") as f:
        for rec in ex.map(lambda j: run_one(*j), jobs):
            f.write(json.dumps(rec) + "\n")
            f.flush()
    report(a.out)


if __name__ == "__main__":
    main()
