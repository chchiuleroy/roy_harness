"""What a working folder brings along takes effect only after somebody looked at it.

`.harness.env` can point the model somewhere else (with the API key), and the hooks and MCP files
name programs to run. A cloned repository can carry all three. The rules are those of AGENTS.md
(see harness_instructions): the harness checkout's own files are free, whoever starts the harness
can vouch by hash, and otherwise a person reads them and the yes is remembered per file path and
content. The script files those two configs name inside the folder are checked with them: a config
that stays the same while its script is replaced would otherwise run the new one.

Not covered: what such a script imports or reads, modules run with `-m`, and programs outside the
folder.

The commands a person allowed "always" live in the home folder too, per project: a file inside
the project cannot tell who wrote it."""
import collections
import json
import os
import re

import harness_hooks
import harness_instructions
import harness_mcp

ENV_FILE = ".harness.env"
OWN_ROOT = os.path.abspath(os.path.dirname(harness_instructions.OWN))
GRANTS_FILE = "granted_commands.json"       # beside the approval record
OLD_GRANTS_FILE = ".harness_permissions.json"

Item = collections.namedtuple("Item", "kind path data")     # kind: env | hooks | mcp | script


def parse_env(text):
    """KEY=VALUE lines -> [(key, value)], in file order."""
    pairs = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            pairs.append((key.strip(), value.strip()))
    return pairs


def is_own(path):
    """True for the file of the same name in the checkout this code runs from."""
    try:
        return os.path.samefile(path, os.path.join(OWN_ROOT, os.path.basename(path)))
    except OSError:
        return False


def _inside(path, folder):
    return harness_hooks.canonical(path).startswith(
        os.path.join(harness_hooks.canonical(folder), ""))


def collect(folder="."):
    """-> [Item] for everything here that needs a look. Reading and parsing only; nothing runs.
    A hooks or MCP file that does not parse raises its module's own config error."""
    items, scripts = [], []
    for kind, name in (("env", ENV_FILE), ("hooks", harness_hooks.CONFIG_FILE),
                       ("mcp", harness_mcp.CONFIG_FILE)):
        path = os.path.abspath(os.path.join(folder, name))
        if not os.path.exists(path) or is_own(path):
            continue
        items.append(Item(kind, path, harness_instructions.read(path)))
        if kind == "hooks":
            scripts += harness_hooks.script_args(harness_hooks.load(path))
        elif kind == "mcp":
            scripts += harness_mcp.spec_files(harness_mcp.load(path))
    seen = {harness_hooks.canonical(i.path) for i in items}
    for arg in scripts:
        path = os.path.abspath(os.path.join(folder, arg))
        if os.path.isfile(path) and _inside(path, folder) and harness_hooks.canonical(path) not in seen:
            seen.add(harness_hooks.canonical(path))
            items.append(Item("script", path, harness_instructions.read(path)))
    return items


def unapproved(items, trust):
    return [i for i in items if harness_instructions.vouched(i.data, i.path, trust) is None]


def remember(items, trust):
    """-> False when some yes could not be saved (the question will come back)."""
    return all([harness_instructions.remember(i.data, i.path, trust) for i in items])


def changed(items):
    """The files that no longer hold what was read for the question."""
    return [i.path for i in items if harness_instructions.read(i.path) != i.data]


def _mask(line):
    """Hide key values: the question is shown on screen and kept in GUI logs."""
    name, eq, value = line.partition("=")
    if eq and value.strip() and harness_hooks.SCRUB.search(name):
        return f"{name}=***"
    return re.sub(r"(://)[^/\s@]+@", r"\1***@", line)


def _shown(item):
    """-> (what the person reads, how many characters had to be spelled out)."""
    if b"\x00" in item.data:
        return (f"(binary, not shown: {len(item.data)} bytes, sha256 "
                f"{harness_instructions.digest(item.data)})", 0)
    text = item.data.decode("utf-8", "replace").replace("\r\n", "\n")
    if item.kind == "env":
        text = "\n".join(_mask(line) for line in text.split("\n"))
    return harness_instructions.visible(text)


def question(items):
    parts, hidden = [], 0
    for item in items:
        body, count = _shown(item)
        hidden += count
        parts.append(f"----- {item.kind}: {item.path} -----\n{body}")
    warning = f"\n  WARNING: {hidden} invisible character(s), spelled out as <U+XXXX>." if hidden else ""
    opaque = sum(b"\x00" in item.data for item in items)
    if opaque:
        warning += (f"\n  WARNING: {opaque} file(s) CANNOT BE SHOWN. Say y only if you already know "
                    "what that program is.")
    return ("use the settings that came with this folder? They can run programs and change where "
            "your words are sent. y is remembered until a file changes; n starts without any of "
            f"them.{warning}\n" + "\n".join(parts) + "\n----- end -----")


# ------------------------------------------------------- commands allowed "always"
def _grants(trust):
    """-> (path of the record or None, its contents)."""
    if trust.store is None:
        return None, {}
    path = os.path.join(os.path.dirname(trust.store), GRANTS_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        data = {}                       # unreadable means nothing is allowed
    return path, data if isinstance(data, dict) else {}


def load_grants(trust, project):
    """-> {"exact": [...], "prefix": [...]} for this project."""
    entry = _grants(trust)[1].get(harness_hooks.canonical(project))
    entry = entry if isinstance(entry, dict) else {}
    return {k: [c for c in entry.get(k) or [] if isinstance(c, str)] for k in ("exact", "prefix")}


def save_grants(trust, project, perms):
    """-> False when it could not be saved (the grant then lasts for this run only)."""
    path, data = _grants(trust)
    if path is None:
        return False
    data[harness_hooks.canonical(project)] = perms
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        return False
    return True
