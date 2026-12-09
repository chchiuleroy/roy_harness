"""AGENTS.md: the project's standing instructions, loaded only after their content was checked.

The file goes into the system prompt, and a cloned repository can bring its own. So it is loaded
only when
  * it is the AGENTS.md of the checkout this harness code runs from (running that code already
    trusts it), or
  * the process that started the harness vouches for exactly these bytes (HARNESS_AGENTS_SHA256:
    superagent for the file it writes itself, the bench runner when told to), or
  * a person was shown the text and said yes. That answer is remembered per file path and content
    hash, in a file in the home folder, so any change to the file asks again.

The switches are read from the REAL environment, before `.harness.env` is loaded: the working
folder can ship a `.harness.env`, and it must not be able to approve its own instructions."""
import collections
import hashlib
import json
import os
import unicodedata

import harness_hooks

FILE = "AGENTS.md"
OLD_FILE = "AGENT.md"       # the earlier name: no longer read, still write-protected
OWN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", FILE)

Settings = collections.namedtuple("Settings", "sha256 ask store trusted", defaults=(frozenset(),))


def settings(env=None):
    """-> Settings. `store` is None when there is no absolute home folder to keep approvals in: a
    relative path would be looked up inside the working folder, which could then supply its own."""
    env = os.environ if env is None else env
    store = env.get("HARNESS_APPROVALS_FILE") or os.path.join(
        os.path.expanduser("~"), ".roy_harness", "approved_instructions.json")
    return Settings(sha256=env.get("HARNESS_AGENTS_SHA256", "").strip().lower(),
                    ask=env.get("HARNESS_AGENTS_ASK", "") != "0",
                    store=store if os.path.isabs(store) else None,
                    trusted=frozenset(env.get("HARNESS_TRUSTED_SHA256", "").lower().replace(",", " ").split()))


def read(path=FILE):
    """-> the file's bytes, or None when there is none. Read once, so that what is shown, what is
    hashed and what is loaded cannot differ."""
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        return f.read()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def _key(path):
    return harness_hooks.canonical(os.path.abspath(path))


def _approvals(cfg):
    if cfg.store is None:
        return {}
    try:
        with open(cfg.store, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return {}                       # unreadable means nothing is approved
    return data if isinstance(data, dict) else {}


def vouched(data, path, cfg):
    """-> why these bytes may be loaded without asking, or None."""
    try:
        if os.path.samefile(path, OWN):
            return "this harness's own file"
    except OSError:
        pass
    sha = digest(data)
    if cfg.sha256 == sha or sha in cfg.trusted:
        return "vouched for by whoever started the harness"
    if _approvals(cfg).get(_key(path)) == sha:
        return "you approved this content before"
    return None


def remember(data, path, cfg):
    """Record a person's yes. -> False when it could not be saved (they will be asked again)."""
    if cfg.store is None:
        return False
    known = _approvals(cfg)
    known[_key(path)] = digest(data)
    try:
        os.makedirs(os.path.dirname(cfg.store), exist_ok=True)
        tmp = f"{cfg.store}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(known, f, indent=1, ensure_ascii=False)
        os.replace(tmp, cfg.store)
    except OSError:
        return False
    return True


# Characters that draw nothing although their category is not "C": Unicode's
# Default_Ignorable_Code_Point entries outside category C (checked against DerivedCoreProperties.txt),
# plus the blank braille pattern.
BLANK = ((0x034F, 0x034F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x2800, 0x2800),
         (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFFA0, 0xFFA0), (0xE0100, 0xE01EF))


def _hidden(ch):
    if ch in "\n\t":
        return False
    point = ord(ch)
    return (unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp")
            or any(a <= point <= b for a, b in BLANK))


def visible(text):
    """-> (the text as a reviewer must see it, how many characters were spelled out). Control,
    zero-width, bidirectional and similar characters are written as <U+XXXX>, so nothing can ride
    along unseen in what is about to be approved."""
    out, count = [], 0
    for ch in text:
        if _hidden(ch):
            out.append(f"<U+{ord(ch):04X}>")
            count += 1
        else:
            out.append(ch)
    return "".join(out), count
