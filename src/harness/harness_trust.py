"""What a working folder brings along takes effect only after somebody looked at it.

`.harness.env` can point the model somewhere else (with the API key), the hooks and MCP files name
programs to run, and a SKILL.md is instructions the model follows. A cloned repository can carry all
of them. The rules are those of AGENTS.md
(see harness_instructions): the harness checkout's own files are free, whoever starts the harness
can vouch by hash, and otherwise a person reads them and the yes is remembered per file path and
content. The script files those two configs name inside the folder are checked with them: a config
that stays the same while its script is replaced would otherwise run the new one.

Not covered: what such a script imports or reads, modules run with `-m`, and programs outside the
folder.

The commands a person allowed "always" live in the home folder too, per project: a file inside
the project cannot tell who wrote it. The same goes for a session file inside the working folder:
it is replayed to the model as the conversation so far, so it is resumed only when its bytes are on
record as written by this harness."""
import collections
import json
import os
import re

import harness_hooks
import harness_instructions
import harness_mcp
import harness_skills

ENV_FILE = ".harness.env"
OWN_ROOT = os.path.abspath(os.path.dirname(harness_instructions.OWN))
GRANTS_FILE = "granted_commands.json"       # beside the approval record
OLD_GRANTS_FILE = ".harness_permissions.json"
SESSIONS_DIR = "sessions"                   # beside the approval record: one file per session

SKILLS_ENV = "HARNESS_SKILLS_DIRS"

Item = collections.namedtuple("Item", "kind path data")     # kind: env | hooks | mcp | script | skill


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


def skill_dirs(env_data):
    """-> (the folders skills come from, True when the folder's own .harness.env chose them). The
    real environment wins over that file, as it does when the file is applied."""
    value = os.environ.get(SKILLS_ENV)
    if value is None and env_data is not None:
        for key, found in parse_env(env_data.decode("utf-8", "replace")):
            if (key.upper() if os.name == "nt" else key) == SKILLS_ENV:
                return harness_skills.configured_dirs(found), True
    return harness_skills.configured_dirs(value), False


def needs_a_look(path, folder, chosen_by_folder):
    """True for a SKILL.md this folder supplied. Skills the person pointed the harness at
    themself, and the checkout's own, are free."""
    if _inside(path, os.path.join(OWN_ROOT, "skills")):
        return False
    here = os.path.join(os.path.normcase(os.path.abspath(folder)), "")
    return (chosen_by_folder or _inside(path, folder)        # as written, or where a link leads
            or os.path.normcase(os.path.abspath(path)).startswith(here))


def _script_in(arg, folder):
    """-> the absolute path when a config argument names a file inside the folder, else None."""
    path = os.path.abspath(os.path.join(folder, arg))
    return path if os.path.isfile(path) and _inside(path, folder) else None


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
        path = _script_in(arg, folder)
        if path is not None and harness_hooks.canonical(path) not in seen:
            seen.add(harness_hooks.canonical(path))
            items.append(Item("script", path, harness_instructions.read(path)))
    dirs, chosen = skill_dirs(next((i.data for i in items if i.kind == "env"), None))
    skills = harness_skills.load_all([os.path.join(folder, d) for d in dirs]).skills
    for name in sorted(skills):                          # exactly the ones that would be loaded
        path = os.path.abspath(skills[name].path)
        if needs_a_look(path, folder, chosen) and harness_hooks.canonical(path) not in seen:
            seen.add(harness_hooks.canonical(path))
            items.append(Item("skill", path, harness_instructions.read(path)))
    return items


def unapproved(items, trust):
    return [i for i in items if harness_instructions.vouched(i.data, i.path, trust) is None]


def remember(items, trust):
    """-> False when some yes could not be saved (the question will come back)."""
    return all([harness_instructions.remember(i.data, i.path, trust) for i in items])


def changed(items):
    """The files that no longer hold what was read for the question."""
    return [i.path for i in items if harness_instructions.read(i.path) != i.data]


def _differs(item):
    try:
        return harness_instructions.read(item.path) != item.data
    except OSError:                     # cannot be read now: not what was checked
        return True


def hook_scripts_changed(items, cfg, event, tool_name=None, folder="."):
    """-> the scripts of the hooks that would run for this event (and tool) that are no longer
    what the person checked: changed, deleted, or created after the check (a script that did not
    exist then was never looked at). A script some other hook uses is looked at when that hook is
    about to run. Empty when the hooks config itself was not among the checked items, i.e. it is
    the checkout's own. Scripts only an MCP server uses are not looked at here. This narrows the
    gap between the check and the run; it does not close it, and a module a script imports is
    not covered."""
    if not any(i.kind == "hooks" for i in items):
        return []
    return _scripts_changed(items, harness_hooks.script_args_for(cfg, event, tool_name), folder)


def mcp_scripts_changed(items, cfg, folder="."):
    """The same for what an MCP server is started from, asked before one is restarted."""
    if not any(i.kind == "mcp" for i in items):
        return []
    return _scripts_changed(items, harness_mcp.spec_files(cfg), folder)


def _scripts_changed(items, args, folder):
    known = {harness_hooks.canonical(i.path): i for i in items}
    wanted = {}
    for arg in args:
        path = os.path.abspath(os.path.join(folder, arg))
        if _inside(path, folder):
            wanted[harness_hooks.canonical(path)] = path
    out = []
    for key, path in wanted.items():
        item = known.get(key)
        if item is not None:
            if _differs(item):
                out.append(item.path)
        elif os.path.isfile(path):
            out.append(path)
    return out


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


def label(item):
    """The name the person knows the file by: every skill file is called SKILL.md."""
    name = os.path.basename(item.path)
    return f"{os.path.basename(os.path.dirname(item.path))}/{name}" if item.kind == "skill" else name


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
    if all(item.kind == "skill" for item in items):
        ask = ("use the skills that came with this folder? They are instructions the model will "
               "follow. y is remembered until a file changes; n starts without these skills.")
    else:
        ask = ("use the settings that came with this folder? They can run programs, change where "
               "your words are sent and instruct the model. y is remembered until a file changes; "
               "n starts without any of them.")
    return f"{ask}{warning}\n" + "\n".join(parts) + "\n----- end -----"


# ------------------------------------------------------- session files
def _plain(path):
    """The absolute path without Windows' long-path prefix: one file, one answer, one record."""
    p, prefix = os.path.abspath(path), "\\\\?\\"
    return p[len(prefix):] if p.startswith(prefix) and p[len(prefix) + 1:len(prefix) + 2] == ":" else p


def session_needs_check(path, folder="."):
    """True for a session file inside the working folder: it may have come with the folder."""
    path = _plain(path)
    here = os.path.join(os.path.normcase(os.path.abspath(folder)), "")
    return _inside(path, folder) or os.path.normcase(path).startswith(here)


def _session_record(trust, path):
    if trust.store is None:
        return None
    name = harness_instructions.digest(harness_hooks.canonical(_plain(path)).encode("utf-8", "surrogatepass"))
    return os.path.join(os.path.dirname(trust.store), SESSIONS_DIR, name + ".json")


def _session_digests(record):
    try:
        with open(record, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return []                       # unreadable means nothing is on record
    return [d for d in data if isinstance(d, str)] if isinstance(data, list) else []


def session_known(trust, path, data):
    """True when these bytes were written here by this harness, or the launcher vouches for them."""
    sha = harness_instructions.digest(data)
    record = _session_record(trust, path)
    return sha in trust.trusted or (record is not None and sha in _session_digests(record))


def record_session(trust, path, sha):
    """Call BEFORE the file is replaced: the digest of what is on disk now stays on record, so a
    crash or a failed replace leaves a file that is still known. -> False when it could not be
    saved."""
    record = _session_record(trust, path)
    if record is None:
        return False
    try:
        on_disk = harness_instructions.read(path)
        current = None if on_disk is None else harness_instructions.digest(on_disk)
        keep = [current] if current != sha and current in _session_digests(record) else []
        keep.append(sha)
        os.makedirs(os.path.dirname(record), exist_ok=True)
        tmp = f"{record}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(keep, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, record)
    except OSError:
        return False
    return True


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
