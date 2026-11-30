"""ReDoS scan: find every regular expression in the evaluation scripts and the inline page JavaScript, run each one on hostile inputs
(long runs of one character, repeated separators, whitespace then a non-match, ...) at two sizes, and flag the ones whose time grows
faster than the input (quadratic) or that run longer than 2 seconds at the larger size.

Targets (see PY_GLOBS and JS_FILES, paths relative to the repository root):
  Python  kb/tools, kb/s1 (all sub folders), kb/*.py         patterns found with the ast module (re.compile, re.search, ...)
  JS      src/harness/harness_gui.html, the page inside src/superagent/labeler.py, src/harness/harness_gui_md.js, tests/labeler_page_harness.js
          patterns found by a small tokenizer (regex literals only; `new RegExp(...)` is not found, the scan prints a count of 0 for it)
Each (pattern, input, size) runs in its own child process (Python or Node) with a time limit, so a runaway pattern is a TIMEOUT line, not a hang.
Two control patterns (`\\s*$`, quadratic in both engines) are always added: if the scan does not flag them, it is blind and exits with 2.

Not covered: kb/src (scan it by adding its glob to PY_GLOBS), patterns built at run time (counted as "dynamic", printed), engines other than
CPython re and V8 (Node). Hostile inputs are a fixed list, not a proof: a pattern that passes here can still be slow on an input not in the list.
Run: python tools/redos_scan.py [--root DIR] [--workdir DIR] [--sizes 30000,300000] [--timeout 25]      (about a minute, needs node)
Exit code: 0 all real patterns linear on this list, 1 at least one flagged, 2 the controls were not flagged (scanner blind)."""
import argparse
import ast
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))).replace(chr(92), "/")

PY_GLOBS = ["kb/tools/*.py", "kb/s1/**/*.py", "kb/*.py"]
# (path, kind): html = <script> blocks of an html file, pyhtml = <script> blocks inside a string constant of a .py file, js = whole file
JS_FILES = [
    ("src/harness/harness_gui.html", "html"),
    ("src/superagent/labeler.py", "pyhtml"),
    ("src/harness/harness_gui_md.js", "js"),
    ("tests/labeler_page_harness.js", "js"),
]
CONTROLS = [
    {"lang": "py", "file": "CONTROL", "line": 0, "pat": r"\s*$", "flags": 0},
    {"lang": "js", "file": "CONTROL", "line": 0, "pat": r"\s*$", "flags": ""},
]
LIMIT_SECONDS = 2.0  # a pattern slower than this at the larger size is flagged
GROWTH = 20  # flagged too when 10x the input takes more than this many times as long (and more than 0.5 s)
PY_FUNCS = {"compile", "search", "match", "findall", "finditer", "sub", "subn", "split", "fullmatch"}
KW_BEFORE_REGEX = {"return", "typeof", "case", "in", "of", "delete", "void", "throw", "new", "else", "do"}


# ---------- extraction ----------
def py_regexes(path):
    """[(kind, line, pattern, flags)] for every re.<func>(...) call; kind is 'py', 'py-dynamic' (pattern not a constant) or 'ERR'."""
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
    except (OSError, SyntaxError, ValueError) as exc:
        return [("ERR", 0, str(exc), 0)]
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in PY_FUNCS
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "re" and node.args):
            continue
        first = node.args[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            out.append(("py-dynamic", node.lineno, ast.unparse(first)[:80], 0))
            continue
        flags = 0
        for part in node.args[1:] + [kw.value for kw in node.keywords]:   # flags may be positional (re.compile) or a keyword
            for name in re.findall(r"\bre\.([A-Z]+)\b", ast.unparse(part)):
                value = getattr(re, name, None)
                if isinstance(value, re.RegexFlag):
                    flags |= int(value)
        out.append(("py", node.lineno, first.value, flags))
    return out


def scripts_from_text(text):
    """[(first line, code)] for every <script>...</script> block."""
    res, i = [], 0
    while True:
        start = text.find("<script", i)
        if start < 0:
            break
        start = text.find(">", start) + 1
        end = text.find("</script>", start)
        if end < 0:
            break
        res.append((text[:start].count("\n") + 1, text[start:end]))
        i = end
    return res


def js_regexes(code, base_line=1):
    """[(line, pattern, flags)] for every regex literal in `code`. A '/' starts a regex unless the previous token ends an expression."""
    out, i, n = [], 0, len(code)
    prev = ""
    while i < n:
        c = code[i]
        if c in " \t\r\n":
            i += 1
        elif code.startswith("//", i):
            j = code.find("\n", i)
            i = n if j < 0 else j
        elif code.startswith("/*", i):
            j = code.find("*/", i + 2)
            i = n if j < 0 else j + 2
        elif c in "'\"":
            j = i + 1
            while j < n and code[j] != c:
                j += 2 if code[j] == chr(92) else 1
            i, prev = j + 1, "str"
        elif c == "`":
            j, depth = i + 1, 0
            while j < n:
                if code[j] == chr(92):
                    j += 2
                    continue
                if code.startswith("${", j):
                    depth += 1
                    j += 2
                    continue
                if code[j] == "}" and depth:
                    depth -= 1
                if code[j] == "`" and not depth:
                    break
                j += 1
            i, prev = j + 1, "str"
        elif c == "/":
            regex_ok = prev == "" or prev in "(,=:[!&|?{};+-*%<>~^" or prev in KW_BEFORE_REGEX
            end = -1
            if regex_ok:
                j, in_class = i + 1, False
                while j < n and code[j] != "\n":
                    ch = code[j]
                    if ch == chr(92):
                        j += 2
                        continue
                    if ch == "[":
                        in_class = True
                    elif ch == "]":
                        in_class = False
                    elif ch == "/" and not in_class:
                        end = j
                        break
                    j += 1
            if end >= 0:
                k = end + 1
                while k < n and code[k] in "dgimsuvy":
                    k += 1
                out.append((base_line + code[:i].count("\n"), code[i + 1:end], code[end + 1:k]))
                i, prev = k, "re"
            else:
                i, prev = i + 1, "/"
        elif c.isalnum() or c in "_$":
            j = i
            while j < n and (code[j].isalnum() or code[j] in "_$"):
                j += 1
            word = code[i:j]
            prev = word if word in KW_BEFORE_REGEX else "id"
            i = j
        else:
            prev = c
            i += 1
    return out


def collect(root):
    """All patterns in the targets: list of dicts (lang, file, line, pat, flags). Dynamic Python patterns have lang 'py-dynamic'."""
    items = []
    pyfiles = set()
    for pattern in PY_GLOBS:
        pyfiles.update(glob.glob(os.path.join(root, pattern), recursive=True))
    for path in sorted(pyfiles):
        rel = os.path.relpath(path, root).replace(chr(92), "/")
        for kind, line, pat, flags in py_regexes(path):
            items.append({"lang": kind, "file": rel, "line": line, "pat": pat, "flags": flags})
    for rel, kind in JS_FILES:
        with open(os.path.join(root, rel), encoding="utf-8") as fh:
            text = fh.read()
        blocks = []
        if kind == "html":
            blocks = scripts_from_text(text)
        elif kind == "js":
            blocks = [(1, text)]
        else:
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and "<script" in node.value:
                    blocks += [(node.lineno + off - 1, code) for off, code in scripts_from_text(node.value)]
        for base, code in blocks:
            for line, pat, flags in js_regexes(code, base):
                items.append({"lang": "js", "file": rel, "line": line, "pat": pat, "flags": flags})
    return items


# ---------- hostile inputs ----------
def inputs(n):
    return {
        "a*N": "a" * n,
        "sp*N": " " * n,
        "sp*N+x": " " * n + "x",
        "nl*N": "\n" * n,
        "nl-sp-x": "\n" + " " * (n - 2) + "x",
        "(a.)*": "a." * (n // 2),
        "(a )*": "a " * (n // 2),
        "1*N": "1" * n,
        "(1111.)*": "1111." * (n // 5),
        "-*N": "-" * n,
        "<*N": "<" * n,
        "(</)*": "</" * (n // 2),
        "(<system-reminder)*": "<system-reminder" * (n // 16),
        "bs*N": chr(92) * n,
        "cjk*N": "一" * n,
        "(cjk )*": "一 " * (n // 2),
        "(nl sp50 x)*": ("\n" + " " * 50 + "x") * (n // 52),
        "t=a*N": "t=" + "a" * n,
        "(t=)*": "t=" * (n // 2),
        "ctl*N": "\x07" * n,
        "zwsp*N": "​" * n,
        "(a-)*": "a-" * (n // 2),
        '("/)*': '"/' * (n // 2),
    }


CHILD_PY = """
import re, sys, time
pat, flags, path = sys.argv[1], int(sys.argv[2]), sys.argv[3]
text = open(path, encoding="utf-8").read()
p = re.compile(pat, flags)
t = time.perf_counter()
p.search(text)
sum(1 for _ in p.finditer(text))
print(time.perf_counter() - t)
"""

CHILD_JS = """
const fs = require("fs");
const [src, flags, path] = process.argv.slice(2);
const text = fs.readFileSync(path, "utf8");
const g = new RegExp(src, flags.includes("g") ? flags : flags + "g");
const s = new RegExp(src, flags.replace("g", ""));
const t = process.hrtime.bigint();
s.test(text);
let c = 0; for (const _ of text.matchAll(g)) { c++; if (c > 5e6) break; }
console.log(Number(process.hrtime.bigint() - t) / 1e9);
"""


def run_one(job, workdir, timeout):
    item, name, size, path = job
    if item["lang"] == "py":
        cmd = [sys.executable, "-X", "utf8", "-c", CHILD_PY, item["pat"], str(item["flags"]), path]
    else:
        cmd = ["node", os.path.join(workdir, "child.js"), item["pat"], item["flags"], path]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    except subprocess.TimeoutExpired:
        return (item["id"], name, size, "TIMEOUT")
    if res.returncode != 0 or not res.stdout.strip():
        return (item["id"], name, size, "ERROR: " + (res.stderr or "").strip().splitlines()[-1][:120] if res.stderr.strip() else "ERROR")
    return (item["id"], name, size, float(res.stdout.strip().splitlines()[-1]))


def scan(items, workdir, sizes, timeout, workers=8):
    """Run every item (lang py or js) on every hostile input at every size. Returns {item id: {(input name, size): seconds | 'TIMEOUT' | 'ERROR...'}}."""
    with open(os.path.join(workdir, "child.js"), "w", encoding="utf-8") as fh:
        fh.write(CHILD_JS)
    jobs = []
    for size in sizes:
        for k, (name, text) in enumerate(inputs(size).items()):
            path = os.path.join(workdir, "in_%d_%d.txt" % (size, k))
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
            jobs += [(item, name, size, path) for item in items]
    table = {item["id"]: {} for item in items}
    with ThreadPoolExecutor(workers) as pool:
        for rid, name, size, value in pool.map(lambda j: run_one(j, workdir, timeout), jobs):
            table[rid][(name, size)] = value
    return table


def judge(row, sizes):
    """(flagged, worst seconds at the larger size, reasons) for one item's results."""
    small, large = min(sizes), max(sizes)
    reasons = [f"{name}@{size}: {v}" for (name, size), v in row.items() if not isinstance(v, float)]
    worst = max((v for (_, size), v in row.items() if size == large and isinstance(v, float)), default=0.0)
    if worst > LIMIT_SECONDS:
        reasons.append(f"slower than {LIMIT_SECONDS}s at {large} chars")
    for name in inputs(10):
        a, b = row.get((name, small)), row.get((name, large))
        if isinstance(a, float) and isinstance(b, float) and b > 0.5 and b / max(a, 1e-3) > GROWTH:
            reasons.append(f"{name}: {a:.3f}s -> {b:.3f}s")
    return bool(reasons), worst, reasons


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=ROOT)
    ap.add_argument("--workdir", default=None, help="keep the input files and child scripts here (default: a temporary folder, removed after)")
    ap.add_argument("--sizes", default="30000,300000")
    ap.add_argument("--timeout", type=float, default=25)
    args = ap.parse_args(argv)
    sizes = tuple(int(s) for s in args.sizes.split(","))
    if shutil.which("node") is None:
        print("node not found: the JavaScript patterns cannot be scanned")
        return 2
    items = collect(args.root)
    dynamic = [i for i in items if i["lang"] in ("py-dynamic", "ERR")]
    real = [i for i in items if i["lang"] in ("py", "js")]
    controls = [dict(c) for c in CONTROLS]
    for k, item in enumerate(real + controls):
        item["id"] = k
    workdir = args.workdir or tempfile.mkdtemp(prefix="redos_scan_")
    os.makedirs(workdir, exist_ok=True)
    start = time.time()
    try:
        table = scan(real + controls, workdir, sizes, args.timeout)
    finally:
        if args.workdir is None:
            shutil.rmtree(workdir, ignore_errors=True)
    print(f"patterns: {len(real)} ({sum(i['lang'] == 'py' for i in real)} python, {sum(i['lang'] == 'js' for i in real)} js), "
          f"{len(controls)} controls, sizes {sizes}, {len(inputs(10))} inputs, {time.time() - start:.0f}s")
    for d in dynamic:
        print(f"not scanned ({d['lang']}): {d['file']}:{d['line']} {d['pat']}")
    flagged = 0
    for item in real:
        bad, worst, reasons = judge(table[item["id"]], sizes)
        flagged += bad
        print(f"[{'FLAG' if bad else 'ok'}] {item['lang']:2} {item['file']}:{item['line']} /{item['pat'][:60]}/{item['flags']} worst@{max(sizes)}={worst:.3f}s"
              + ("  " + "; ".join(reasons[:3]) if bad else ""))
    blind = [c for c in controls if not judge(table[c["id"]], sizes)[0]]
    for c in controls:
        print(f"[control {c['lang']}] flagged: {c not in blind}")
    if blind:
        print("the scanner did not flag a control pattern: its result cannot be trusted")
        return 2
    return 1 if flagged else 0


if __name__ == "__main__":
    sys.exit(main())
