"""hqlib.py: the data side of hq. Python 3.9+, standard library only.

    list                  build the INDEX's rows: CACHE/all (every row),
                          CACHE/short (the default view) and CACHE/label (the
                          counts); prints CACHE/short. Tab-separated rows:
                          ACTION ACCOUNT TARGET DISPLAY CWD NAME SESSION_ID
                          (BREAK in DISPLAY starts a new line on screen)
    preview ACTION ACCOUNT TARGET CWD SESSION_ID
    agents                every account's sessions, as JSON
    ids ACCOUNT DIR       ids of the background sessions in a folder
    latest ACCOUNT DIR    id of the newest saved conversation in a folder
    stale DAYS            scratchpads untouched that long
    index                 bring CACHE/search.json up to date
    search QUERY          conversations containing every word
    found ACCOUNT SESSION_ID QUERY    the preview of one of those
    badge                 refresh the waiting badge and names in tmux
    waiting [ID]          the session waiting on you the longest (or that one)
    seen ID               you have looked at this session
    status                every open session, as JSON, for a status bar
    hooks install|remove|check ACCOUNT [HOOK]
    note DIR TEXT         add a project to HQ_NOTES

bin/hq passes the configuration in HQ_* environment variables.
"""
import concurrent.futures, fcntl, glob, json, os, re, shlex, subprocess, sys, textwrap, time

HOME = os.path.expanduser("~")
ENV = os.environ.get
CODE = ENV("HQ_CODE") or HOME + "/code"
BASE, BASE_NAME = ENV("HQ_HOME") or CODE, ENV("HQ_HOME_NAME") or "home"   # where general sessions start
CACHE = ENV("HQ_CACHE") or HOME + "/.cache/hq"
STATE = ENV("HQ_STATE") or HOME + "/.local/state/hq"
CLAUDE = ENV("CLAUDE_BIN") or "claude"
# NAME, Claude config folder, colour, scratch folder, the projects folder it owns
ACCOUNTS = [l.split("\t") for l in (ENV("HQ_ACCOUNTS") or "").splitlines() if l] or \
    [["claude", HOME + "/.claude", "#e78a4e", CODE + "/scratch", CODE]]
NAMES = [a[0] for a in ACCOUNTS]
CONFIG = {a[0]: a[1] for a in ACCOUNTS}
ACCT = {a[0]: a[2] for a in ACCOUNTS}
SCRATCH = {a[0]: a[3] for a in ACCOUNTS}
FOLDER = {a[0]: a[4] for a in ACCOUNTS}
WIDE = max(map(len, NAMES)) if len(NAMES) > 1 else 0    # the account column; hidden with one account
QUIET = ("paused", "reference", "maintain", "snapshot")   # hidden in the short view...
QUIET_DAYS, LOOSE_DAYS = 21, 60                          # ...unless touched this recently
DONE_DAYS = 3                                            # finished sessions stay in it this long


def fg(hexrgb, extra=""):
    r, g, b = (int(hexrgb[i:i + 2], 16) for i in (1, 3, 5))
    return "\033[%s38;2;%d;%d;%dm" % (extra, r, g, b)


OFF = "\033[0m"
BOLD = "\033[1m"
DIM = fg("#928374")
FAINT = fg("#665c54")
TEXT = fg("#d4be98")
ORANGE = "#e78a4e"
ORDER = {"blocked": 0, "working": 1, "done": 2, "idle": 3}
GLYPH = {
    "blocked": fg("#d8a657", "1;") + "●" + OFF,
    "working": fg("#a9b665", "1;") + "◐" + OFF,
    "done": fg("#d3869b") + "✓" + OFF,
    "idle": DIM + "○" + OFF,      # open, but nothing asked yet
}
NAME_COLOUR = {"blocked": "#d8a657", "working": "#a9b665"}   # the rest: near white
STATUS_DOT = {
    "active": "#a9b665", "maintain": "#89b482", "paused": "#e78a4e",
    "reference": "#7daea3", "snapshot": "#928374",
}


def tag(acct, faint=False):
    """What every row starts with: the account's name, or a thin bar when there is only one.
    The first account is plain text and the others are filled in, so they differ by more than colour."""
    colour = "#504945" if faint else ACCT[acct]
    if not WIDE:
        return fg(colour) + "▍" + OFF
    fill = "" if acct == NAMES[0] else "7;"
    return fg(colour, "1;" + fill) + " " + acct.ljust(WIDE) + " " + OFF


def account(path):
    best = NAMES[0]
    for name in NAMES[1:]:
        if (path + "/").startswith(FOLDER[name] + "/") and \
                (best == NAMES[0] or len(FOLDER[name]) > len(FOLDER[best])):
            best = name
    return best


def in_scratch(path):
    """In a scratchpad, or a folder inside one; the folder that holds them all doesn't count."""
    real = os.path.realpath(path)
    return any(real.startswith(os.path.realpath(d) + "/") for d in SCRATCH.values())


def short(path):
    return "~" + path[len(HOME):] if path == HOME or path.startswith(HOME + "/") else path


def age(ts):
    s = max(0, time.time() - ts)
    for unit, n in (("y", 31536000), ("mo", 2592000), ("w", 604800), ("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return "%d%s" % (s // n, unit)
    return "now"


def slug(path):
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def load_notes():
    """Optional project notes: {"~/code/app": {"status", "description", "tags", "todos"}}."""
    try:
        data = json.load(open(os.path.expanduser(ENV("HQ_NOTES") or ""), encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {os.path.realpath(os.path.expanduser(k)): v for k, v in data.items()
            if not k.startswith("_") and isinstance(v, dict)}


def cmd_note(path, text):
    """Add an entry at the end, leaving the rest of the file exactly as it is."""
    notes, key = os.path.expanduser(ENV("HQ_NOTES")), short(path)
    try:
        s = open(notes, encoding="utf-8").read()
    except OSError:
        s = "{}"
    data = json.loads(s)
    if key in data:
        return
    entry = "%s: %s" % (json.dumps(key), json.dumps({"status": "active", "description": text}, ensure_ascii=False))
    s = s.rstrip()[:-1].rstrip() + (",\n  " if data else "\n  ") + entry + "\n}\n"
    json.loads(s)
    write(notes, s)


def write(path, text, mode=0o600):
    """Replace a file in one step."""
    path = os.path.realpath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


# --- Claude's sessions ------------------------------------------------------

def claude_env(acct):
    env = dict(os.environ)
    env.pop("CLAUDE_CONFIG_DIR", None)
    if CONFIG[acct] != HOME + "/.claude":
        env["CLAUDE_CONFIG_DIR"] = CONFIG[acct]
    return env


def ask_claude(acct):
    def listed(*more):
        r = subprocess.run([CLAUDE, "agents", "--json"] + list(more), env=claude_env(acct), timeout=20,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return json.loads(r.stdout.decode("utf-8", "replace") or "[]")
    try:
        active = {r.get("sessionId") for r in listed()}
        return [dict(r, acct=acct, active=r.get("sessionId") in active) for r in listed("--all")]
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def agents():
    """Every session Claude lists, on every account, each with its "acct"."""
    if ENV("HQ_AGENTS"):
        return json.loads(ENV("HQ_AGENTS"))
    with concurrent.futures.ThreadPoolExecutor() as pool:
        return [r for rows in pool.map(ask_claude, NAMES) for r in rows]


def background(rows):
    return [r for r in rows if r.get("kind") == "background" and r.get("id")]


def is_open(r):
    """You haven't stopped or cleared it. Claude says "done" both of a session you stopped after
    its turn ended and of one whose process it ended itself, so hq notes the ones you stopped."""
    mark = "%s/%s.stopped" % (STATE, r["id"])
    if r.get("active"):
        if os.path.exists(mark):   # opened again, outside hq
            try:
                os.unlink(mark)
            except OSError:
                pass
        return True
    return r.get("state") == "done" and not os.path.exists(mark)


def open_sessions():
    """The sessions you haven't stopped or cleared. Claude ends the process of one that has
    been finished for a while and leaves it out of its own list ("active"), but it opens as before."""
    rows = [r for r in background(agents()) if is_open(r)]
    for r in rows:
        logs = glob.glob("%s/projects/*/%s.jsonl" % (CONFIG[r["acct"]], r.get("sessionId")))
        r["used"] = max([(r.get("startedAt") or 0) / 1000] + [mtime(f) for f in logs])
        r["line"] = session_lines(r["acct"], r.get("sessionId", ""))[1]
        r["about"], r["yours"] = about(r["acct"], r.get("sessionId", ""))
        # Claude calls a session "blocked" from the moment it opens, when all it
        # needs is a first prompt. That isn't waiting on you.
        if r.get("state") == "blocked" and r["line"] == NOTHING:
            r["state"] = "idle"
    rows.sort(key=lambda r: (ORDER.get(r.get("state"), 4), -r["used"]))
    return [(r["acct"], r) for r in rows]


def conversations(path):
    """Claude transcripts for a folder, every account: [(mtime, acct, file)], newest first."""
    out = []
    for acct, cfg in CONFIG.items():
        for f in glob.glob("%s/projects/%s/*.jsonl" % (cfg, slug(path))):
            try:
                out.append((os.stat(f).st_mtime, acct, f))
            except OSError:
                pass
    return sorted(out, reverse=True)


def touched(path):
    """Last time you worked in it: git activity, the folder itself, or a Claude conversation."""
    # .git/logs/HEAD changes on commit, checkout and pull, but not on `git status`
    # or when the repo is moved.
    best = 0
    probes = (path + "/.git/logs/HEAD",) if os.path.isdir(path + "/.git") else (path,)
    for p in probes:
        try:
            best = max(best, os.stat(p).st_mtime)
        except OSError:
            pass
    conv = conversations(path)
    return max(best, conv[0][0]) if conv else best


# --- transcripts ------------------------------------------------------------

def tail_lines(path, nbytes=400000):
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - nbytes))
        data = f.read().decode("utf-8", "replace")
    lines = data.splitlines()
    return lines[1:] if size > nbytes else lines


def texts(entry):
    c = (entry.get("message") or {}).get("content")
    if isinstance(c, str):
        return [c]
    if isinstance(c, list):
        return [b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"]
    return []


def exchange(path, head=False, nbytes=400000):
    """(first or last real prompt, last reply) of a transcript."""
    user = claude = None
    lines = tail_lines(path, nbytes) if not head else open(path, encoding="utf-8", errors="replace").read().splitlines()
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        t = [x for x in texts(e) if x.strip()]
        if not t:
            continue
        if e.get("type") == "user" and not e.get("isMeta") and not t[0].lstrip().startswith("<"):
            if head and user:
                continue
            user, claude = t[-1], None
        elif e.get("type") == "assistant":
            claude = t[-1]
    return user, claude


def one_line(text, limit=200):
    text = text or ""
    prose = re.sub(r"^\s*```.*?(^\s*```\s*$|\Z)", "", text, flags=re.S | re.M)   # not a code block, if there is more
    lines = [l for l in (prose if prose.strip() else text).splitlines() if l.strip(" \t`")]
    if not lines:
        return ""
    s = re.sub(r"[*`#>]|^\s*[-•]\s*", "", lines[-1]).strip()
    s = re.sub(r"\s+", " ", s)
    return s if len(s) <= limit else s[: limit - 1] + "…"


NOTHING = "nothing asked yet"


def session_lines(acct, sid):
    """(what you last asked, Claude's last line since) of a session. Either can be empty;
    the second is NOTHING if the session was opened and never used."""
    if not sid:
        return "", ""
    hits = glob.glob("%s/projects/*/%s.jsonl" % (CONFIG[acct], sid))
    if not hits:
        return "", NOTHING   # Claude writes the transcript at the first prompt
    try:
        # Transcripts carry tool output and screenshots, so the last words can
        # sit a few MB back; widen the window until they turn up.
        for nbytes in (400000, 4000000):
            user, claude = exchange(hits[0], nbytes=nbytes)
            if user or claude:
                break
        # A turn can start with a command and hold only tool calls so far.
        used = user or claude or os.path.getsize(hits[0]) > nbytes or \
            any(re.search(r'"type":\s*"assistant"', l) for l in tail_lines(hits[0], nbytes))
    except OSError:
        return "", ""
    asked = re.sub(r"\s+", " ", user or "").strip()[:300]
    return asked, one_line(claude) if claude else "" if used else NOTHING


def about(acct, sid):
    """What a session is about, and whether those are your words: Claude's own recap of it (Claude
    Code writes one when you have been away), or a request you made since, if it says enough."""
    for log in glob.glob("%s/projects/*/%s.jsonl" % (CONFIG[acct], sid))[:1] if sid else []:
        for nbytes in (400000, 4000000, 1 << 30):   # screenshots can push it far back
            best = brief = ""
            yours = True
            try:
                lines = tail_lines(log, nbytes)
            except OSError:
                return "", False
            for l in lines:
                if '"away_summary"' not in l and not re.search(r'"type":\s*"user"', l):
                    continue
                try:
                    e = json.loads(l)
                except ValueError:
                    continue
                if e.get("subtype") == "away_summary":
                    text = re.sub(r"\s*\(turn off recaps in /config\)\s*$", "", str(e.get("content") or ""))
                    text = re.split(r"(?<=[.;])\s+Next\b", re.sub(r"\s+", " ", text).strip())[0]
                    best, yours = (text, False) if text else (best, yours)
                elif e.get("type") == "user" and not e.get("isMeta") and not e.get("isCompactSummary"):
                    said = [t for t in texts(e) if t.strip()]
                    text = re.sub(r"\[Image[^\]]*\]", "", said[-1] if said else "")
                    text = re.sub(r"\s+", " ", text).strip()
                    if not text or said[0].lstrip().startswith("<") or text.startswith("[Request interrupted"):
                        continue
                    brief = text
                    if len(text.split()) >= 8:   # "yes, do it" says nothing about the session
                        best, yours = text, True
            if best:
                return best[:300], yours
        return brief[:300], True
    return "", False


def branch(path):
    """The git branch checked out in a folder, read without running git; "" outside a repo's top folder."""
    git = path + "/.git"
    try:
        if os.path.isfile(git):   # a worktree
            git = os.path.join(path, open(git, encoding="utf-8").read().partition("gitdir:")[2].strip())
        ref = open(git + "/HEAD", encoding="utf-8").read().strip()
    except (OSError, ValueError):
        return ""
    return ref[len("ref: refs/heads/"):] if ref.startswith("ref: refs/heads/") else ref[:8]


# --- search -----------------------------------------------------------------

# Text Claude Code puts in the user's turn that the user did not write.
NOISE = re.compile(r"<(system-reminder|task-notification|command-[a-z]+|local-command-[a-z]+|bash-[a-z]+)\b[^>]*>.*?</\1>", re.S)
INDEX_VERSION = 1


def read_conversation(path):
    """What was said in a transcript: messages as [role, text], its title, and the folders it ran in."""
    msgs, cwds, title, named = [], [], "", ""
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:   # the last line of a conversation being written
                continue
            kind = e.get("type")
            if kind == "ai-title":
                title = e.get("aiTitle") or title
            elif kind == "custom-title":
                named = e.get("customTitle") or named
            if kind not in ("user", "assistant"):
                continue
            if e.get("cwd") and e["cwd"] not in cwds:
                cwds.append(e["cwd"])
            if e.get("isMeta") or e.get("isSidechain") or e.get("isCompactSummary"):
                continue
            text = NOISE.sub("", "\n".join(texts(e))).strip()
            if text:
                msgs.append([kind[0], text])
    return {"msgs": msgs, "cwds": cwds, "title": named or title}


def load_index():
    try:
        data = json.load(open(os.path.join(CACHE, "search.json"), encoding="utf-8"))
        return data["files"] if data.get("version") == INDEX_VERSION else {}
    except (OSError, ValueError, KeyError):
        return {}


def cmd_index():
    """Re-read only the transcripts that changed; drop the ones that were deleted."""
    old, new = load_index(), {}
    changed = False
    for acct, cfg in CONFIG.items():
        for path in glob.glob(cfg + "/projects/*/*.jsonl"):
            try:
                st = os.stat(path)
                have = old.get(path)
                if have and have["stamp"] == [st.st_mtime, st.st_size]:
                    new[path] = have
                    continue
                conv = read_conversation(path)
            except OSError:
                continue
            conv.update(stamp=[st.st_mtime, st.st_size], acct=acct)
            new[path] = conv
            changed = True
    if not changed and len(new) == len(old):
        return
    # Conversations are private: readable by you only, like Claude's own files.
    write(os.path.join(CACHE, "search.json"),
          json.dumps({"version": INDEX_VERSION, "files": new}, ensure_ascii=False))


def folder_for(name, base="/"):
    """The folder behind a projects/<slug> name: the slug keeps no slashes, so walk down
    from / taking every folder whose own slug fits."""
    try:
        entries = [d.name for d in os.scandir(base) if d.is_dir()]
    except OSError:
        return None
    for d in sorted(entries, key=len, reverse=True):
        want = "-" + slug(d)
        if name == want:
            return os.path.join(base, d)
        if name.startswith(want + "-"):
            hit = folder_for(name[len(want):], os.path.join(base, d))
            if hit:
                return hit
    return None


def home_folder(path, conv, known):
    """(folder, exists) a conversation belongs to. Claude resumes it from the folder its
    projects/<slug> names, which is not the recorded cwd once a project has moved."""
    name = os.path.basename(os.path.dirname(path))
    if name not in known:
        own = [c for c in conv["cwds"] if slug(c) == name]
        live = next((c for c in own if os.path.isdir(c)), None) or folder_for(name)
        known[name] = (live, True) if live else ((own or conv["cwds"] or [name])[0], False)
    return known[name]


def query_words(query):
    """Lower-case words; "quoted text" stays together."""
    return [(a or b).strip().lower() for a, b in re.findall(r'"([^"]+)"?|([^\s"]+)', query) if (a or b).strip()]


def marked(text, words, after):
    """Highlight the words; `after` is the style to go back to."""
    if not words:
        return text
    pat = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    return re.sub(pat, lambda m: fg(ORANGE, "1;") + m.group(0) + OFF + after, text, flags=re.I)


def around(text, words, before, length):
    """A one-line piece of text starting a little before the first word found."""
    s = re.sub(r"\s+", " ", re.sub(r"\*\*|`", "", text))
    low = s.lower()
    at = min([i for i in (low.find(w) for w in words) if i >= 0] or [0])
    start = max(0, at - before)
    if start:
        start = s.find(" ", start, at) + 1 or start
    out = s[start:start + length]
    return ("…" if start else "") + out + ("…" if start + length < len(s) else "")


def hits(conv, words):
    """Messages holding the most of the words, latest first: [(how many, index)]."""
    found = []
    for i, (_, text) in enumerate(conv["msgs"]):
        low = text.lower()
        n = sum(w in low for w in words)
        if n:
            found.append((n, i))
    return sorted(found, reverse=True)


def cmd_search(query):
    words = query_words(query)
    live, elsewhere = {}, set()
    for r in agents():
        if r.get("kind") == "background" and r.get("id"):
            live[(r["acct"], r.get("sessionId"))] = r
        else:
            elsewhere.add((r["acct"], r.get("sessionId")))
    rows, known = [], {}
    for path, conv in load_index().items():
        if not conv["msgs"]:
            continue
        folder, exists = home_folder(path, conv, known)
        about = (conv["title"] + " " + short(folder)).lower()
        found = hits(conv, words)
        if words:
            missing = [w for w in words if w not in about]
            if missing and not all(any(w in t.lower() for _, t in conv["msgs"]) for w in missing):
                continue
        # Every word together, in one message or in the title and folder, beats
        # words scattered over a long conversation. Then the most recent first.
        together = not words or (found and found[0][0] == len(words)) or all(w in about for w in words)
        rows.append((not together, -conv["stamp"][0], path, conv, folder, exists, found))
    rows.sort(key=lambda r: r[:3])
    for _, when, path, conv, folder, exists, found in rows:
        acct, sid = conv["acct"], os.path.basename(path)[:-6]
        run = live.get((acct, sid))
        action = "attach" if run else "open" if (acct, sid) in elsewhere else "resume" if exists else "gone"
        name = (run or {}).get("name") or (BASE_NAME if folder == BASE else os.path.basename(folder))
        mark = GLYPH.get(run.get("state"), " ") if run else fg(ORANGE) + "▸" + OFF if action == "open" else \
            FAINT + "×" + OFF if action == "gone" else " "
        if found:
            said = conv["msgs"][found[0][1]]
            who = "you: " if said[0] == "u" else ""
            line = who + around(said[1], words, 30, 160)
        else:
            line = conv["title"] or around(conv["msgs"][0][1], [], 0, 160)
        line = strip_ansi(line)
        shown = name if len(name) <= 24 else name[:23] + "…"
        print("%s\t%s\t%s\t%s %s %s%s%s%s%s%4s  %s%s\t%s\t%s\t%s" % (
            action, acct, sid, tag(acct, action == "gone"), mark, TEXT, marked(shown, words, TEXT), OFF,
            pad(shown, 25), DIM, age(-when), marked(line, words, DIM), OFF,
            folder, strip_ansi(name).replace("\t", " "), run["id"] if run else ""))


def cmd_found(acct, sid, query, width):
    words = query_words(query)
    path, conv = next(((p, c) for p, c in load_index().items()
                       if c["acct"] == acct and os.path.basename(p) == sid + ".jsonl"), (None, None))
    if not conv:
        return
    folder, exists = home_folder(path, conv, {})
    print(heading(acct, folder), end="")
    if conv["title"]:
        print(BOLD + marked(conv["title"], words, BOLD) + OFF)
    when = age(conv["stamp"][0])
    print(DIM + "%s · %d messages%s" % ("just now" if when == "now" else when + " ago", len(conv["msgs"]),
                                          "" if exists else " · this folder no longer exists") + OFF + "\n")
    found = hits(conv, words)
    if found:
        best = found[0][0]
        show = sorted(i for n, i in found if n == best)[-6:]
    else:
        show = [0] + list(range(max(1, len(conv["msgs"]) - 3), len(conv["msgs"])))
    for i in show:
        role, text = conv["msgs"][i]
        print((fg("#89b482", "1;") + "you" if role == "u" else fg("#d8a657", "1;") + "claude") + OFF)
        piece = around(strip_ansi(text), words if found else [], 120, 420)
        print("\n".join("  " + marked(l, words, "") for l in textwrap.wrap(piece, max(20, width - 4))) + "\n")
    rest = len(found) - len(show)
    if found and rest > 0:
        print(DIM + "%d more message%s with %s" % (rest, "" if rest == 1 else "s",
              "a match" if len(words) == 1 else "some of these words") + OFF)


# --- waiting on you -----------------------------------------------------------
# lib/hq-hook, run by Claude Code, keeps STATE/<session id> up to date: "waiting" or
# "permission" when a turn ends or asks for something, "working" otherwise. Its
# modification time says since when; STATE/<session id>.seen when you last looked.

def mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0


def hook_state(r):
    """What the hooks last wrote about a session, or "". No hook runs when you approve a
    permission prompt, only when the tool ends, so a busy session isn't asking any more."""
    try:
        with open("%s/%s" % (STATE, r.get("sessionId"))) as f:
            what = f.read().strip()
    except OSError:
        return ""
    return "working" if what == "permission" and r.get("status") == "busy" else what


def waiting_sessions():
    """Background sessions waiting on you that you haven't looked at, oldest first: [(since, what, row)]."""
    out = []
    for r in background(agents()):
        f = "%s/%s" % (STATE, r.get("sessionId"))
        what = hook_state(r)
        since = mtime(f)
        if r.get("active") and what in ("waiting", "permission") and since > mtime(f + ".seen"):
            out.append((since, what, r))
    return sorted(out, key=lambda t: t[0])


def tmux(*args):
    try:
        r = subprocess.run(["tmux"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5)
        return r.stdout.decode("utf-8", "replace").rstrip("\n") if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def on_screen():
    """Ids of the sessions in front of you: open in a tmux window, in the focused terminal.
    Focus comes from the terminal (Ghostty reports it) through tmux's focus-events."""
    looking = set()
    for line in tmux("list-clients", "-F", "#{client_flags}\t#{window_id}").splitlines():
        flags, _, window = line.partition("\t")
        if "focused" in flags.split(","):
            looking.add(window)
    return {sid for window, _, sid in (l.partition("\t") for l in
            tmux("list-panes", "-a", "-F", "#{window_id}\t#{@hq_sid}").splitlines()) if sid and window in looking}


def mark_seen(sid):
    path = "%s/%s.seen" % (STATE, sid)
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    with open(path, "a"):
        os.utime(path)


def cmd_seen(ident):
    for f in glob.glob("%s/%s*" % (STATE, glob.escape(ident))):
        if "." not in os.path.basename(f):
            mark_seen(os.path.basename(f))
    cmd_badge()


def notify(row, what):
    title = row.get("name") or row["id"]
    body = "Needs your permission" if what == "permission" else "Finished, waiting for you"
    if sys.platform == "darwin":
        cmd = ["osascript", "-e", "on run argv", "-e",
               "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run", title, body]
    else:
        cmd = ["notify-send", "--", title, body]
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


def cmd_badge():
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    with open(STATE + "/.lock", "w") as lock:   # several hooks can fire at once
        fcntl.flock(lock, fcntl.LOCK_EX)
        rows, shown = [], on_screen()
        for since, what, r in waiting_sessions():
            if r["id"] in shown:
                mark_seen(r["sessionId"])
            else:
                rows.append((since, what, r))
        names = []
        for _, what, r in rows[:6]:
            name = (r.get("name") or r["id"])[:18].replace("#", "##")
            colour, mark = ("#ea6962", "!") if what == "permission" else (ACCT[r["acct"]], "●")
            names.append("#[range=user|hq-%s]#[fg=%s,bold]%s#[nobold] %s#[norange]" % (r["id"], colour, mark, name))
        if len(rows) > 6:
            names.append("#[fg=#928374]+%d" % (len(rows) - 6))
        tmux("set-option", "-g", "@hq_count", str(len(rows) or ""))
        tmux("set-option", "-g", "@hq_waiting", "  ".join(names) + "#[default]  " if names else "")
        # One notification per wait.
        new = []
        for since, what, r in rows:
            mark = "%s/%s.told" % (STATE, r["sessionId"])
            if mtime(mark) < since:
                open(mark, "w").close()
                new.append((r, what))
        week_ago = time.time() - 7 * 86400
        for f in glob.glob(STATE + "/*"):
            if mtime(f) < week_ago and not f.endswith(".stopped"):
                os.unlink(f)
    if (ENV("HQ_NOTIFY") or "on") != "off":
        for r, what in new:
            notify(r, what)


def cmd_waiting(want=""):
    rows = [r for _, _, r in waiting_sessions()]
    if want:   # a click on its name, maybe after you already answered it
        rows = [r for r in background(agents()) if r["id"] == want]
    for r in rows[:1]:
        print("\t".join((r["acct"], r["id"], r.get("name") or r["id"])))


def cmd_status():
    """Every session you have open, as JSON for a status bar: what it is doing, since when, and
    whether it needs you (waiting, and you haven't looked). Reads what the hooks wrote."""
    shown = on_screen()
    rows = []
    for r in background(agents()):
        if not is_open(r):
            continue
        f = "%s/%s" % (STATE, r.get("sessionId"))
        hook = hook_state(r)
        live = r.get("active") and hook in ("working", "waiting", "permission")
        state = hook if live else {"blocked": "idle", "idle": "idle", "done": "done"}.get(r.get("state"), r.get("state") or "idle")
        since = mtime(f) if live else (r.get("startedAt") or 0) / 1000
        if state == "done":   # as in the INDEX, a finished session goes after a few days
            logs = glob.glob("%s/projects/*/%s.jsonl" % (CONFIG[r["acct"]], r.get("sessionId")))
            since = max([since] + [mtime(l) for l in logs])
            if since < time.time() - DONE_DAYS * 86400:
                continue
        asks = live and hook != "working"
        # What it last said (the question, if it asked one): worth the reading only while it is at work or waiting.
        asked, line = session_lines(r["acct"], r.get("sessionId", "")) if live else ("", "")
        line = line or (asked and "you: " + one_line(asked))
        rows.append({"acct": r["acct"], "color": ACCT[r["acct"]], "id": r["id"], "sessionId": r.get("sessionId"),
                     "name": r.get("name") or r["id"], "cwd": r.get("cwd") or "", "state": state, "since": since,
                     "line": "" if line == NOTHING else line,
                     "needsYou": bool(asks and since > mtime(f + ".seen") and r["id"] not in shown),
                     "onScreen": r["id"] in shown})
    # What waits on you comes first, the one that has waited longest on top; then the rest, newest first.
    rows.sort(key=lambda r: (0, r["since"]) if r["needsYou"] else (1, -r["since"]))
    count = lambda state: sum(1 for r in rows if r["needsYou"] and r["state"] == state)
    print(json.dumps({"accounts": len(NAMES), "permission": count("permission"), "waiting": count("waiting"),
                      "working": sum(1 for r in rows if r["state"] == "working"), "sessions": rows}))


EVENTS = ("UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "Notification", "Stop", "SessionEnd")


def ours(hook):
    return hook.get("command", "").rstrip("'\"").endswith("/lib/hq-hook")


def cmd_hooks(action, acct, hook=""):
    """Add or remove hq's hooks in an account's settings.json, leaving everything else alone."""
    path = CONFIG[acct] + "/settings.json"
    try:
        text = open(path, encoding="utf-8").read()
    except OSError:
        text = "{}"
    try:
        data = json.loads(text)
        hooks = data.setdefault("hooks", {})
        have = [e for e in EVENTS if any(ours(h) for g in hooks.get(e, []) for h in g.get("hooks", []))]
    except (ValueError, AttributeError) as e:
        sys.exit("hq: %s is not what hq expects, so it was not changed: %s" % (short(path), e))
    if action == "check":
        sys.exit(0 if len(have) == len(EVENTS) else 1)
    for e in list(hooks):   # drop ours first: the path may have changed
        for g in hooks[e]:
            g["hooks"] = [h for h in g.get("hooks", []) if not ours(h)]
        hooks[e] = [g for g in hooks[e] if g["hooks"]]
        if not hooks[e]:
            del hooks[e]
    if action == "install":
        for e in EVENTS:
            entry = {"hooks": [{"type": "command", "command": shlex.quote(hook)}]}
            hooks.setdefault(e, []).append(dict(matcher="*", **entry) if e.startswith("PostToolUse") else entry)
    if not hooks:
        del data["hooks"]
    if data == json.loads(text):
        print("%s: nothing to change" % short(path))
        return
    if os.path.exists(path):
        write(path + ".hq-backup", text)
    mode = os.stat(path).st_mode & 0o777 if os.path.exists(path) else 0o600
    write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", mode)
    print("%s: hooks %s (the previous version is in settings.json.hq-backup)" % (
        short(path), "installed" if action == "install" else "removed"))


# --- small answers for bin/hq ---------------------------------------------------

def cmd_ids(acct, folder):
    for r in background(agents()):
        if r["acct"] == acct and os.path.realpath(r.get("cwd") or "/") == os.path.realpath(folder):
            print(r["id"])


def cmd_latest(acct, folder):
    for _, a, f in conversations(folder):
        if a == acct:
            print(os.path.basename(f)[:-6])
            return


def cmd_stale(days):
    busy = {os.path.realpath(r.get("cwd") or "/") for _, r in open_sessions() if r.get("active")}
    for acct in NAMES:
        for p in sorted(glob.glob(glob.escape(SCRATCH[acct]) + "/*/")):
            p = p.rstrip("/")
            newest = touched(p)
            for base, _, files in os.walk(p):
                newest = max([newest] + [mtime(os.path.join(base, f)) for f in files])
            if os.path.realpath(p) not in busy and time.time() - newest > days * 86400:
                print("%-50s untouched for %s\t%s" % (short(p), age(newest), p))


# --- list -------------------------------------------------------------------

def pad(visible, width):
    return " " * max(1, width - len(visible))


def paths(value):
    """A colon-separated setting."""
    return [os.path.expanduser(p).rstrip("/") for p in (value or "").split(":") if p.strip()]


def repos(root, depth=5):
    """Git repos under a folder; what is inside a repo belongs to it."""
    skip = set((ENV("HQ_IGNORE") or "").split())
    try:
        entries = [e for e in os.scandir(root) if e.is_dir(follow_symlinks=False)]
    except OSError:
        return
    for e in entries:
        if e.name.startswith(".") or e.name in skip:
            continue
        if os.path.exists(e.path + "/.git"):
            yield e.path
        elif depth > 1:
            yield from repos(e.path, depth - 1)


BREAK = "\x1f"   # a line break inside a row: bin/hq turns it into one for fzf
SHELL_NAMES = ("sh", "bash", "zsh", "fish", "ksh", "dash", "nu", "tcsh")


def shells_away():
    """What runs in the shells hq keeps for each session while it isn't open: {id: "$ node"}."""
    out = {}
    for line in tmux("list-panes", "-s", "-t", "=%s-shells" % (ENV("HQ_SESSION") or "hq"),
                     "-F", "#{window_name}\t#{pane_current_command}").splitlines():
        ident, _, cmd = line.partition("\t")
        out.setdefault(ident, []).extend([] if cmd in SHELL_NAMES else [cmd])
    return {ident: "$ " + (" ".join(cmds) or "shell") for ident, cmds in out.items()}


def cmd_list():
    notes = load_notes()
    sessions = open_sessions()
    # A project with a session in it has that row instead, unless the session is over.
    busy = {os.path.realpath(r.get("cwd") or HOME) for _, r in sessions if r.get("active")}
    hidden = 0
    shells = shells_away()
    rows_all, rows_short = [], []
    counts = {"blocked": 0, "working": 0, "done": 0, "idle": 0}

    def emit(row, keep=True):
        rows_all.append(row)
        if keep:
            rows_short.append(row)

    # Sessions. First line: account, state, + for a scratchpad, name, when last used, folder,
    # branch, shells. Below it, what the session is about, and Claude's question if it waits on
    # you. The name is the one bold thing in a row; it and the bracket that holds the lines below
    # are coloured by state. Those lines sit further in, so the eye can go down the names.
    edge = " " * ((WIDE + 2 if WIDE else 1) + 1)
    rule = lambda n: fg("#504945") + "─" * n + OFF
    listed = []
    for acct, r in sessions:
        cwd = r.get("cwd") or HOME
        name = r.get("name") or r["id"]
        st = r.get("state", "?")
        keep = bool(r.get("active")) or time.time() - r["used"] < DONE_DAYS * 86400
        hidden += not keep
        counts[st] = counts.get(st, 0) + keep
        nm = name[:32]
        look = fg(NAME_COLOUR.get(st, "#fbf1c7"), "1;")
        repo, _, tree = cwd.partition("/.claude/worktrees/")   # the branch says which worktree
        on = branch(cwd) or tree
        where = [DIM + short(repo) + OFF]
        where += [fg("#7daea3") + on + OFF] if on not in ("", "main", "master") else []
        where += [fg("#89b482") + shells[r["id"]] + OFF] if r["id"] in shells else []
        where += [DIM + NOTHING + OFF] if r["line"] == NOTHING else []
        mark = fg(ORANGE, "1;") + "+" + OFF if in_scratch(cwd) else " "
        disp = "%s %s %s %s%s%s %s %s%4s%s  %s" % (
            tag(acct), GLYPH.get(st, "?"), mark, look, nm, OFF, rule(33 - len(nm)),
            DIM, age(r["used"]), OFF, (FAINT + " · " + OFF).join(where))
        below = [TEXT + ("“%s”" if r["yours"] else "%s") % r["about"]] if r["about"] else []
        below += [fg(NAME_COLOUR[st]) + "? " + r["line"]] if st == "blocked" and r["line"] else []
        for i, text in enumerate(below, 1):
            disp += BREAK + edge + fg(NAME_COLOUR.get(st, "#7c6f64")) + "│└"[i == len(below)] + OFF + " " * 5 + text + OFF
        listed.append((acct, r, disp, cwd, name, keep))
    last = max([i for i, row in enumerate(listed) if row[-1]], default=-1)
    for i, (acct, r, disp, cwd, name, keep) in enumerate(listed):
        disp += BREAK + edge + rule(76) if i == last else ""
        emit("attach\t%s\t%s\t%s\t%s\t%s\t%s" % (acct, r["id"], disp, cwd, name, r.get("sessionId", "")), keep)

    # A new scratchpad, then the scratchpads you have.
    first = NAMES[0]
    other = "   " + FAINT + "ctrl-t: on " + NAMES[1] + OFF if WIDE else ""
    emit("scratch\t%s\t%s\t%s %s+%s %snew scratchpad%s%s\t%s\tscratch\t" % (
        first, SCRATCH[first], tag(first), fg(ORANGE, "1;"), OFF, fg(ORANGE), OFF, other, SCRATCH[first]))

    def project_row(path, dot, label_dirs, label_name, extra, when, acct, desc=""):
        vis = label_dirs + label_name
        return "new\t%s\t%s\t%s %s %s%s%s%s%s%s%s%s%s%4s%s  %s%s%s\t%s\t%s\t" % (
            acct, path, tag(acct), dot, DIM, label_dirs, OFF, TEXT, label_name, OFF,
            extra, pad(vis + strip_ansi(extra), 44), DIM, age(when) if when else "", OFF,
            DIM, desc, OFF, path, label_name)

    scratches = []
    for acct in NAMES:
        for p in glob.glob(SCRATCH[acct] + "/*/"):
            p = p.rstrip("/")
            if os.path.realpath(p) not in busy:
                scratches.append((touched(p), p, acct))
    for when, p, acct in sorted(scratches, reverse=True):
        dirs = os.path.relpath(os.path.dirname(p), CODE) + "/"
        emit(project_row(p, fg(ORANGE) + "·" + OFF, dirs, os.path.basename(p), "", when, acct),
             time.time() - when < LOOSE_DAYS * 86400)

    # Projects: the pinned folders, then every git repo under the project folders
    # and every folder in the notes, most recently touched first.
    scratch_dirs = {os.path.realpath(d) for d in SCRATCH.values()}
    seen = set(scratch_dirs)
    projects = []

    def add(path, pinned=False):
        real = os.path.realpath(path)
        if real in seen or not os.path.isdir(real):
            return
        seen.add(real)
        if os.path.dirname(real) in scratch_dirs:
            return
        note = notes.get(real, {})
        if note.get("status") in ("dead", "archived", "data"):
            return
        if real in busy:
            return
        projects.append((pinned, touched(real), path, note))

    for p in paths(ENV("HQ_PINNED")) or [BASE]:
        add(p, True)
    for root in paths(ENV("HQ_ROOTS")) or [CODE]:
        for p in repos(root):
            add(p)
    ignored = set((ENV("HQ_IGNORE") or "").split())
    for real in notes:
        if not ignored & set(real.split("/")):
            add(real)

    projects.sort(key=lambda t: (not t[0], -t[1]))
    for pinned, when, path, note in projects:
        acct = account(path)
        status = note.get("status", "")
        dot = fg(STATUS_DOT[status]) + "•" + OFF if status in STATUS_DOT else FAINT + "◦" + OFF
        extra = ""
        if path == BASE:   # its name is on the row, so searching for it finds it
            dirs, name, extra = "", BASE_NAME, "  " + DIM + short(BASE) + OFF
        elif path == CODE:
            dirs, name = "", short(CODE)
        elif not path.startswith(CODE + "/"):
            dirs, name = os.path.dirname(short(path)) + "/", os.path.basename(path)
        else:
            dirs = os.path.relpath(os.path.dirname(path), CODE) + "/"
            dirs = "" if dirs == "./" else dirs
            name = os.path.basename(path)
        days = (time.time() - when) / 86400
        keep = pinned or (status not in QUIET and (status or days < LOOSE_DAYS)) or days < QUIET_DAYS
        hidden += not keep
        desc = re.split(r"(?<=[.;])\s", note.get("description", "").strip())[0].rstrip(".;")
        emit(project_row(path, dot, dirs, name, extra, when, acct, desc), keep)

    if hidden:
        rows_short.append("more\t-\t-\t  %s… %d more: finished, paused, reference or long untouched · type to search, or ctrl-a%s\t\t\t" % (
            FAINT, hidden, OFF))

    nproj = len(projects) + len(scratches)
    bits = ["%d waiting" % counts["blocked"]] if counts["blocked"] else []
    bits += ["%d working" % counts["working"]] if counts["working"] else []
    bits += ["%d done" % counts["done"]] if counts["done"] else []
    bits += ["%d not started" % counts["idle"]] if counts["idle"] else []
    bits += ["%d projects" % nproj]
    label = " hq · INDEX · " + " · ".join(bits) + " "

    write(CACHE + "/all", "\n".join(rows_all) + "\n")
    write(CACHE + "/short", "\n".join(rows_short) + "\n")
    write(CACHE + "/label", label)
    sys.stdout.write("\n".join(rows_short) + "\n")


def strip_ansi(s):
    return re.sub(r"\033\[[0-9;]*m", "", s)


# --- preview ------------------------------------------------------------------

def md(line):
    """Light markdown for the preview: **bold**, `code`, ~~struck~~, # headings."""
    line = re.sub(r"\*\*(.+?)\*\*", lambda m: BOLD + m.group(1) + "\033[22m", line)
    line = re.sub(r"`([^`]+)`", lambda m: fg("#89b482") + m.group(1) + OFF, line)
    line = re.sub(r"~~(.+?)~~", lambda m: "\033[9m" + m.group(1) + "\033[29m", line)
    return re.sub(r"^(#+)\s*(.*)", lambda m: BOLD + m.group(2) + OFF, line)


def wrap(text, width, limit):
    out = []
    for para in text.strip().splitlines():
        out += textwrap.wrap(para, width) or [""]
    if len(out) > limit:
        out = out[:limit] + ["…"]
    # Markup spans can cross a wrapped line; close what is open at each line end.
    return "\n".join("  " + md(l) + OFF for l in out)


def heading(acct, path):
    return "%s%s%s%s\n" % (fg(ACCT[acct], "1;") + acct + OFF + " " if WIDE else "", DIM, short(path), OFF)


def preview_session(acct, sid, cwd, width):
    print(heading(acct, cwd))
    hits = glob.glob("%s/projects/*/%s.jsonl" % (CONFIG[acct], sid)) if sid else []
    if not hits:
        print(DIM + "(%s)" % NOTHING + OFF)
        return
    user, claude = exchange(hits[0], nbytes=4000000)
    if user:
        print(fg("#89b482", "1;") + "you" + OFF + "\n" + wrap(user, width - 4, 8) + "\n")
    if claude:
        print(fg("#d8a657", "1;") + "claude" + OFF + "\n" + wrap(claude, width - 4, 40))
    elif user:
        print(DIM + "(claude has not answered yet)" + OFF)
    else:
        print(DIM + "(%s)" % NOTHING + OFF)


def readme(path, width):
    for name in ("README.md", "readme.md", "README", "README.txt", "CLAUDE.md"):
        f = os.path.join(path, name)
        if os.path.isfile(f):
            try:
                lines = open(f, encoding="utf-8", errors="replace").read().splitlines()
            except OSError:
                return None
            # Re-flow hard-wrapped paragraphs; keep headings and list items on their own lines.
            paras, cur = [], []
            for l in lines:
                l = l.rstrip()
                if not l.strip() or l.startswith(("#", "- ", "* ", "|", "```")) or l.startswith(("![", "<", "[!", "---")):
                    if cur:
                        paras.append(" ".join(cur)); cur = []
                    if l.strip() and not l.startswith(("![", "<", "[!", "---", "```", "|")):
                        paras.append(l.strip())
                else:
                    cur.append(l.strip())
                if len(paras) >= 8:
                    break
            if cur:
                paras.append(" ".join(cur))
            return name, "\n".join(paras[:8])
    return None


def preview_project(acct, path, width):
    note = load_notes().get(os.path.realpath(path), {})
    print(heading(acct, path))
    if note:
        st = note.get("status", "")
        bits = [fg(STATUS_DOT.get(st, "#a89984"), "1;") + st + OFF] if st else []
        bits += [DIM + " · ".join(note.get("tags", [])) + OFF] if note.get("tags") else []
        print("  ".join(bits))
        if note.get("description"):
            print(wrap(note["description"], width - 4, 8))
        todos = note.get("todos") or []
        if todos:
            print("\n" + BOLD + "to-do" + OFF)
            for t in todos[:8]:
                text = t.get("text", t) if isinstance(t, dict) else t
                done = isinstance(t, dict) and t.get("done")
                print("  %s %s" % ("✓" if done else "·", str(text)[: width - 6]))
        print()
    if not note.get("description"):
        rd = readme(path, width)
        if rd:
            print(BOLD + rd[0] + OFF)
            print(wrap(rd[1], width - 4, 10) + "\n")

    conv = conversations(path)
    if conv:
        when, cacct, f = conv[0]
        try:
            first, _ = exchange(f, head=True)
            _, last = exchange(f)
        except OSError:
            first = last = None
        more = "  ·  %d earlier" % (len(conv) - 1) if len(conv) > 1 else ""
        print(BOLD + "last Claude conversation" + OFF + "  " + DIM + "%s ago · %s%s" % (age(when), cacct, more) + OFF)
        if first:
            print("  " + fg("#89b482") + "you: " + OFF + one_line(first, width - 10))
        if last:
            print("  " + fg("#d8a657") + "claude: " + OFF + one_line(last, width - 13))
        print()

    if os.path.isdir(path + "/.git"):
        def git(*a):
            r = subprocess.run(["git", "-C", path] + list(a), capture_output=True, text=True)
            return r.stdout.rstrip()
        print(BOLD + "git" + OFF + "  " + DIM + git("rev-parse", "--abbrev-ref", "HEAD") + OFF)
        for l in git("log", "-6", "--format=%cr\t%s").splitlines():
            when, _, subj = l.partition("\t")
            print("  %s%-15s%s %s" % (DIM, when[:15], OFF, subj[: width - 22]))
        changed = git("status", "--short").splitlines()
        if changed:
            print("\n  %d uncommitted change%s" % (len(changed), "" if len(changed) == 1 else "s"))
    else:
        files = []
        for dirpath, dirs, names in os.walk(path):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            files += [os.path.relpath(os.path.join(dirpath, n), path) for n in names if n != ".DS_Store"]
            if len(files) > 40:
                break
        if os.path.dirname(path) in SCRATCH.values():
            print(fg(ORANGE, "1;") + "scratchpad" + OFF + "  " + DIM + "ctrl-o promotes it to a project" + OFF + "\n")
        if files:
            for f in sorted(files)[:20]:
                print("  " + f)
            if len(files) > 20:
                print(DIM + "  … and more" + OFF)
        else:
            print(DIM + "(empty folder)" + OFF)


def preview(action, acct, target, cwd, sid):
    width = int(ENV("FZF_PREVIEW_COLUMNS") or 60)
    if action == "attach":
        preview_session(acct, sid, cwd, width)
    elif action == "new":
        preview_project(acct, target, width)
    elif action == "more":
        print(wrap("Left out of the short list: sessions finished more than %d days ago, and projects not touched in %d days, or in %d days if your notes "
                   "call them paused, reference, maintain or snapshot. Typing a search looks through everything; "
                   "ctrl-a (or enter here) shows them all." % (DONE_DAYS, LOOSE_DAYS, QUIET_DAYS), width - 4, 10))
    elif action == "scratch":
        print(fg(ORANGE, "1;") + "A new scratchpad" + OFF + "\n")
        print(wrap("Asks for a short name (enter skips it), then starts a session in a new folder of its own: "
                   "%s/<date>-<name>. Quicker: ctrl-p from any row, named after what you typed."
                   % short(SCRATCH[acct]), width - 4, 10) + "\n")
        print(wrap("If it grows into something real, ctrl-o on its row (or `hq promote`) makes it a project and "
                   "carries on with the same conversation there.", width - 4, 10))


def main():
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "agents":
        print(json.dumps(agents()))
    elif cmd == "preview":
        preview(*(args + [""] * 5)[:5])
    elif cmd == "found":
        cmd_found(args[0], args[1], " ".join(args[2:]), int(ENV("FZF_PREVIEW_COLUMNS") or 80))
    elif cmd == "search":
        cmd_search(" ".join(args))
    elif cmd == "stale":
        cmd_stale(float(args[0]))
    else:
        {"list": cmd_list, "ids": cmd_ids, "latest": cmd_latest, "index": cmd_index, "badge": cmd_badge,
         "waiting": cmd_waiting, "seen": cmd_seen, "status": cmd_status, "hooks": cmd_hooks, "note": cmd_note}[cmd](*args)


if __name__ == "__main__":
    main()
