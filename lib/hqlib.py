"""hqlib.py: the data side of hq. Python 3.9+, standard library only.

    list                  build the INDEX's rows: CACHE/short (the default view),
                          CACHE/full (every row), CACHE/all (the same without
                          headings, for searching) and CACHE/label (the counts); prints CACHE/short. Tab-separated rows:
                          ACTION ACCOUNT TARGET DISPLAY CWD NAME SESSION_ID
                          (BREAK in DISPLAY starts a new line on screen)
    preview ACTION ACCOUNT TARGET CWD SESSION_ID
    agents                every account's sessions, as JSON
    ids ACCOUNT DIR       ids of the background sessions in a folder
    latest ACCOUNT DIR    id of the newest saved conversation in a folder
    stale DAYS            scratchpads untouched that long
    put handled|later ID  take a session off your list until something happens in it
    tidy                  what can safely go: KEY, DISPLAY
    tidy-kept             what is merged but has to stay, and why
    tidy-do               remove those whose KEY is on stdin; prints scratchpads to trash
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
import concurrent.futures, fcntl, glob, hashlib, json, os, re, shlex, subprocess, sys, textwrap, time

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
ORANGE, YELLOW = "#e78a4e", "#d8a657"
ORDER = {"blocked": 0, "working": 1, "done": 2, "idle": 3}
GLYPH = {
    "blocked": fg("#d8a657", "1;") + "●" + OFF,
    "working": fg("#a9b665", "1;") + "◐" + OFF,
    "done": fg("#d3869b") + "✓" + OFF,
    "idle": DIM + "○" + OFF,      # open, but nothing asked yet
}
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


def open_sessions(rows=None):
    """The sessions you haven't stopped or cleared. Claude ends the process of one that has
    been finished for a while and leaves it out of its own list ("active"), but it opens as before."""
    rows = [r for r in background(agents() if rows is None else rows) if is_open(r)]
    for r in rows:
        logs = glob.glob("%s/projects/*/%s.jsonl" % (CONFIG[r["acct"]], r.get("sessionId")))
        r["used"] = max([(r.get("startedAt") or 0) / 1000] + [mtime(f) for f in logs])
        r["asked"], r["line"], r["context"] = session_lines(r["acct"], r.get("sessionId", ""))
        r["about"], r["yours"], r["next"] = about(r["acct"], r.get("sessionId", ""))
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
    """(what you last asked, Claude's last line since, what led up to that line) of a session. Any
    can be empty; the second is NOTHING if the session was opened and never used."""
    if not sid:
        return "", "", ""
    hits = glob.glob("%s/projects/*/%s.jsonl" % (CONFIG[acct], sid))
    if not hits:
        return "", NOTHING, ""   # Claude writes the transcript at the first prompt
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
        return "", "", ""
    asked = re.sub(r"\s+", " ", user or "").strip()[:600]
    if not claude:
        return asked, "" if used else NOTHING, ""
    prose = re.sub(r"^\s*```.*?(^\s*```\s*$|\Z)", "", claude, flags=re.S | re.M)
    lines = [re.sub(r"[*`#>]|^\s*[-•]\s*", "", l).strip() for l in prose.splitlines() if l.strip(" \t`")]
    return asked, one_line(claude, 600), " ".join(lines[-4:-1])[-600:]


NEXT = re.compile(r"(?:^|(?<=[.;,:])\s+)(?:(?:and|so|the)\s+)?next\b(?:\s+steps?\b)?(?:,|:|\s+(?:is|are)\b:?)?\s*", re.I)
ALL_DONE = re.compile(r"\bnothing(?:'s| is| else is)? (?:left|waiting on you)\b", re.I)


def about(acct, sid):
    """about_log() of a session."""
    logs = glob.glob("%s/projects/*/%s.jsonl" % (CONFIG[acct], sid)) if sid else []
    return about_log(logs[0]) if logs else ("", False, "")


def about_log(log):
    """(what a session is about, whether those are your words, what you could do next). It comes from
    Claude's own recap (Claude Code writes one when you have been away), or from a request you made
    since, if it says enough. A next step is only as good as its recap: once you write, it is gone."""
    for nbytes in (400000, 4000000, 1 << 30):   # screenshots can push it far back
        best = brief = then = ""
        yours = True
        try:
            lines = tail_lines(log, nbytes)
        except OSError:
            return "", False, ""
        for l in lines:
            if '"away_summary"' not in l and not re.search(r'"type":\s*"user"', l):
                continue
            try:
                e = json.loads(l)
            except ValueError:
                continue
            if e.get("subtype") == "away_summary":
                text = re.sub(r"\s*\(turn off recaps in /config\)\s*$", "", str(e.get("content") or ""))
                text = re.sub(r"\s+", " ", text).strip()
                step = NEXT.search(text)
                then = text[step.end():] if step and not ALL_DONE.search(text) else ""
                text = (text[:step.start()] if step else text).rstrip(" ,") or text
                best, yours = (text, False) if text else (best, yours)
            elif e.get("type") == "user" and not e.get("isMeta") and not e.get("isCompactSummary"):
                said = [t for t in texts(e) if t.strip()]
                text = re.sub(r"\[Image[^\]]*\]", "", said[-1] if said else "")
                text = re.sub(r"\s+", " ", text).strip()
                if not text or said[0].lstrip().startswith("<") or text.startswith("[Request interrupted"):
                    continue
                brief, then = text, ""
                if len(text.split()) >= 8:   # "yes, do it" says nothing about the session
                    best, yours = text, True
        if best:
            return best[:600], yours, then[:600]
    return brief[:600], True, ""


def last_talks(folders):
    """{folder: (when, what its newest conversation was about, whether in your words)}, read again only when it changes."""
    try:
        with open(CACHE + "/talks.json") as f:
            old = json.load(f)
    except (OSError, ValueError):
        old = {}
    new, out = {}, {}
    for folder in folders:
        for when, _, log in conversations(folder)[:1]:
            new[log] = old[log] if log in old and old[log][0] == when else [when] + list(about_log(log)[:2])
            if new[log][1]:
                out[folder] = new[log]
    if new != old:
        write(CACHE + "/talks.json", json.dumps(new))
    return out


def mark_of(row):
    """Changes when you or Claude say something in the session, and at nothing else."""
    return hashlib.sha1(("%s\0%s" % (row["asked"], row["line"])).encode()).hexdigest()


def put_away(row):
    """"handled" or "later" if you took this session off your list and nothing has happened in it since."""
    try:
        with open("%s/%s.put" % (STATE, row.get("sessionId"))) as f:
            was = json.load(f)
    except (OSError, ValueError):
        return ""
    return was["how"] if was["mark"] == mark_of(row) and time.time() < (was["until"] or 1e12) else ""


def cmd_put(how, ident):
    for _, r in open_sessions():
        if r["id"] != ident:
            continue
        path = "%s/%s.put" % (STATE, r["sessionId"])
        if put_away(r) == how:   # the same key again takes it back
            os.unlink(path)
            return
        t = time.localtime()
        morning = time.mktime((t.tm_year, t.tm_mon, t.tm_mday + (t.tm_hour >= 5), 5, 0, 0, 0, 0, -1))
        write(path, json.dumps({"how": how, "mark": mark_of(r), "until": morning if how == "later" else 0}))
        cmd_seen(ident)


def your_move(r, repo):
    """What a session waits on you for, or "": a question, Claude's idea of what's next, or a reply you haven't read."""
    if r.get("state") not in ("blocked", "done") or r["line"] == NOTHING:
        return ""
    if r["state"] == "blocked" and (not r["line"] or hook_state(r) == "permission"):
        return "! needs your permission, or an answer"
    if r["line"] and (r["state"] == "blocked" or (r["line"].endswith("?") and not r["next"])):
        return "? " + r["line"]
    if r["next"]:
        # Merged since? Then git knows better than the recap.
        named = [b for n, b in (repo or {}).get("branches", {}).items()
                 if n == r["on"] or re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(n), r["next"] + " " + r["about"])]
        if not (re.search(r"\bmerg", r["next"]) and named and all(b["merged"] for b in named)):
            return "→ " + r["next"]
    f = "%s/%s" % (STATE, r.get("sessionId"))
    if hook_state(r) == "waiting" and mtime(f) > mtime(f + ".seen") and r["line"]:
        return "new: " + r["line"]
    return ""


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


# --- git --------------------------------------------------------------------
# Where a repo stands, in words you can act on. It only reads what is on disk:
# "to pull" is as fresh as your last fetch.

def git(path, *args):
    """What git prints, or None if it fails."""
    try:
        r = subprocess.run(["git", "--no-optional-locks", "-C", path] + list(args), timeout=10,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.decode("utf-8", "replace").rstrip("\n") if r.returncode == 0 else None


def repo_of(path):
    """The main folder of the repo a folder is in, also from one of its worktrees; "" if none."""
    while path and path != "/":
        dot = path + "/.git"
        if os.path.isdir(dot):
            return path
        if os.path.isfile(dot):
            try:
                inside = os.path.join(path, open(dot, encoding="utf-8").read().partition("gitdir:")[2].strip())
            except (OSError, ValueError):
                return ""
            return os.path.normpath(inside.partition("/.git/worktrees/")[0]) if "/.git/worktrees/" in inside else ""
        path = os.path.dirname(path)
    return ""


def changes(path):
    """(changed files, files in conflict); Claude's own folder doesn't count."""
    rows = [l for l in (git(path, "status", "--porcelain") or "").splitlines() if not l.startswith("?? .claude/")]
    return len(rows), sum(1 for l in rows if re.match(r"U.|.U|AA|DD", l))


def look(path, cache):
    """{"base", "branches": {name: {"sha", "ahead", "merged", "tree"}}, "push", "pull", "changes", "conflicts"} of a repo."""
    refs = git(path, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(upstream:track,nobracket)%09%(worktreepath)%09%(symref)",
               "refs/heads", "refs/remotes/origin")
    if refs is None:
        return None
    heads, remote, tracks, main = {}, {}, {}, ""
    for l in refs.splitlines():
        ref, sha, track, tree, sym = (l.split("\t") + [""] * 4)[:5]
        if ref == "refs/remotes/origin/HEAD":
            main = sym[len("refs/remotes/origin/"):]
        elif ref.startswith("refs/heads/"):
            heads[ref[len("refs/heads/"):]] = (sha, tree)
            tracks[ref[len("refs/heads/"):]] = track
        else:
            remote[ref[len("refs/remotes/origin/"):]] = sha
    base = next((b for b in (main, "main", "master") if b in heads), "")
    out = {"base": base, "branches": {}, "push": 0, "pull": 0}
    out["changes"], out["conflicts"] = changes(path)
    if not base:
        return out
    count = lambda word: int((re.search(word + r" (\d+)", tracks[base]) or [0, 0])[1])
    out["push"], out["pull"] = count("ahead"), count("behind")
    # Merged on GitHub counts too, before you pull.
    bases = ["refs/heads/" + base] + (["refs/remotes/origin/" + base] if base in remote else [])
    tips = "%s:%s" % (heads[base][0], remote.get(base, ""))
    for name, (sha, tree) in heads.items():
        if name == base:
            continue
        key = tips + ":" + sha
        if key not in cache:
            ahead = int(git(path, "rev-list", "--count", sha, *["^" + b for b in bases]) or 0)
            # A squash merge leaves no trace in the history, but merging the branch again would change nothing.
            cache[key] = [ahead, not ahead or any(
                (git(path, "merge-tree", "--write-tree", b, sha) or "-") == git(path, "rev-parse", b + "^{tree}") for b in bases)]
        ahead, merged = cache[key]
        out["branches"][name] = {"sha": sha, "ahead": ahead, "merged": merged, "tree": tree, "used": key}
    return out


def look_all(folders):
    """{repo: look()} of many repos at once. What it works out about a branch is kept until the branch or its base moves."""
    try:
        with open(CACHE + "/git.json") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    before = len(cache)
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        out = dict(zip(folders, pool.map(lambda p: look(p, cache), folders)))
    used = {b["used"] for r in out.values() if r for b in r["branches"].values()}
    if len(cache) != before or len(used) < before:
        write(CACHE + "/git.json", json.dumps({k: v for k, v in cache.items() if k in used}))
    return {p: r for p, r in out.items() if r}


def standing(repo):
    """What is left to do in a repo's main folder, coloured only where it asks for something."""
    out = [fg("#ea6962") + "%d in conflict" % repo["conflicts"]] if repo["conflicts"] else []
    out += [fg(YELLOW) + "%d to push" % repo["push"]] if repo["push"] else []
    out += [DIM + "%d to pull" % repo["pull"]] if repo["pull"] else []
    out += [DIM + "%d uncommitted" % repo["changes"]] if repo["changes"] else []
    return out


# --- tidying up ---------------------------------------------------------------
# Only what can go without losing anything: branches whose work is in the main
# branch, their worktrees, and scratchpads untouched for a month (to the Trash).

LONG_LIVED = re.compile(r"(main|master|trunk|dev|develop|staging|production|gh-pages|release.*)$")
REBUILT = re.compile(r"(^|/)(node_modules|\.venv|venv|__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|\.build|build|dist|out|target|"
                     r"\.next|\.turbo|\.cache|\.gradle|\.wrangler|coverage|\.DS_Store|types)/?$|\.(pyc|tsbuildinfo|log)$")
STALE_DAYS = 30


def why_keep(repo, name, b, in_use):
    """Why a merged worktree has to stay, or ""."""
    tree = os.path.realpath(b["tree"])
    who = next((n for cwd, n in in_use if (cwd + "/").startswith(tree + "/")), "")
    if who:
        return "the session %s works in it; clear that first" % who
    lock = next((l for block in (git(repo, "worktree", "list", "--porcelain") or "").split("\n\n")
                 if block.startswith("worktree %s\n" % b["tree"]) for l in block.splitlines() if l.startswith("locked")), "")
    pid = re.match(r"locked claude session .*\(pid (\d+)", lock)
    if pid:
        try:
            os.kill(int(pid[1]), 0)
            return "Claude is using it"
        except ProcessLookupError:
            pass   # left behind by a session that has ended
        except PermissionError:
            return "it is locked"
    elif lock:
        return "it is locked"
    rows = git(b["tree"], "status", "--porcelain", "--ignored")
    if rows is None:
        return "git can't read it"
    if any(not l.startswith("!!") for l in rows.splitlines()):
        return "it has uncommitted files"
    own = [l[3:] for l in rows.splitlines() if not REBUILT.search(l[3:].strip('"'))]
    return "git ignores %s there, so it exists nowhere else" % own[0] if own else ""


def cluttered(found, rows):
    """([(kind, repo, name, sha, path)] that can go, [(repo, name, reason)] that has to stay)."""
    go, stay = [], []
    in_use = [(os.path.realpath(r["cwd"]), r.get("name") or "you have open there") for r in rows
              if r.get("cwd") and (r.get("kind") != "background" or is_open(r))]
    for repo, r in found.items():
        for name, b in sorted(r["branches"].items()):
            if not b["merged"] or LONG_LIVED.match(name) or b["tree"] == repo or os.path.realpath(b["tree"] or "/") == os.path.realpath(repo):
                continue
            # A branch with nothing in it may be one you just made.
            if not b["ahead"] and time.time() - mtime("%s/.git/logs/refs/heads/%s" % (repo, name)) < 86400:
                continue
            why = why_keep(repo, name, b, in_use) if b["tree"] else ""
            if why:
                stay.append((repo, name, why))
            else:
                go.append(("worktree" if b["tree"] else "branch", repo, name, b["sha"], b["tree"]))
    go.sort(key=lambda i: i[0] != "worktree")
    return go + [("scratchpad", "", os.path.basename(p), "", p) for p, _ in stale(STALE_DAYS, [cwd for cwd, _ in in_use])], stay


def stale(days, busy):
    """[(scratchpad, last touched)] of those untouched that long, with no session."""
    for acct in NAMES:
        for p in sorted(glob.glob(glob.escape(SCRATCH[acct]) + "/*/")):
            p = p.rstrip("/")
            newest = touched(p)
            if os.path.realpath(p) in busy or time.time() - newest < days * 86400:
                continue
            for base, _, files in os.walk(p):
                newest = max([newest] + [mtime(os.path.join(base, f)) for f in files])
            if time.time() - newest > days * 86400:
                yield p, newest


def every_repo():
    ignored = set((ENV("HQ_IGNORE") or "").split())
    out = [p for root in paths(ENV("HQ_ROOTS")) or [CODE] for p in repos(root)] + paths(ENV("HQ_PINNED"))
    out += [p for p in load_notes() if not ignored & set(p.split("/"))]
    return sorted({os.path.realpath(p) for p in out if os.path.isdir(p + "/.git")})


def clutter():
    rows = agents()
    return cluttered(look_all(every_repo()), rows)


def cmd_tidy():
    for item in clutter()[0]:
        kind, repo, name, sha, path = item
        why = "untouched for %s, goes to the Trash" % age(touched(path)) if kind == "scratchpad" else "its work is in the main branch"
        print("%s\t%s%-12s%s%s%-22s%s  %s%s%s%s" % (
            json.dumps(item), DIM, kind, OFF, TEXT, os.path.basename(repo) or "scratch", OFF, BOLD + TEXT, name, OFF, DIM + "  " + why + OFF))


def cmd_tidy_kept():
    for repo, name, why in clutter()[1]:
        print("%s %s: %s" % (os.path.basename(repo), name, why))


def cmd_tidy_do():
    """Looks again first: only what can still go, goes. A branch's last commit is noted, to bring it back."""
    wanted = {tuple(json.loads(l.split("\t")[0])) for l in sys.stdin if l.strip()}
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    for kind, repo, name, sha, path in clutter()[0]:
        if (kind, repo, name, sha, path) not in wanted:
            continue
        if kind == "scratchpad":
            print("trash\t" + path)
            continue
        if kind == "worktree":
            git(repo, "worktree", "unlock", path)   # by now only a lock nobody holds
            if git(repo, "worktree", "remove", path) is None:
                print("say\tgit would not remove the worktree %s" % short(path))
                continue
        with open(STATE + "/tidied.log", "a") as f:
            f.write("%s  git -C %s branch %s %s\n" % (time.strftime("%F %H:%M"), shlex.quote(repo), shlex.quote(name), sha))
        done = git(repo, "branch", "-D", "--", name) is not None
        print("say\t%s %s %s" % ("removed" if done else "could not remove", os.path.basename(repo), name))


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
            if mtime(f) < week_ago and not f.endswith((".stopped", ".put", ".log")):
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
        asked, line, _ = session_lines(r["acct"], r.get("sessionId", "")) if live else ("", "", "")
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
    busy = [os.path.realpath(r.get("cwd") or "/") for _, r in open_sessions() if r.get("active")]
    for p, newest in stale(days, busy):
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


GROUPS = ("YOUR MOVE", "WORKING", "NOTHING LEFT")


def cmd_list():
    notes = load_notes()
    with concurrent.futures.ThreadPoolExecutor() as pool:   # git and Claude take about as long
        looking = pool.submit(lambda: look_all(every_repo()))
        rows = agents()
        sessions = open_sessions(rows)
        found = looking.result()
    more = {repo_of(os.path.realpath(r.get("cwd") or HOME)) for _, r in sessions} - set(found) - {""}
    found.update(look_all(sorted(more)) if more else {})
    # A project with a session in it has that row instead, unless the session is over.
    busy = {os.path.realpath(r.get("cwd") or HOME) for _, r in sessions if r.get("active")}
    hidden = 0
    shells = shells_away()
    rows_all, rows_full, rows_short = [], [], []
    headed = {"full": "", "short": ""}
    edge = " " * ((WIDE + 2 if WIDE else 1) + 1)

    def emit(row, keep=True, under=""):
        """A heading is part of the first row under it: fzf has no rows you can't stop at."""
        rows_all.append(row)
        for name, out in (("full", rows_full), ("short", rows_short if keep else None)):
            if out is None:
                continue
            f = row.split("\t")
            if under and headed[name] != under:
                f[3] = edge + DIM + under + OFF + BREAK + f[3]
                headed[name] = under
            out.append("\t".join(f))

    # Sessions, by whose turn it is. First line: account, state, + for a scratchpad, name, when last
    # used, folder, branch, shells. Below, as long as it takes to know the whole story without opening
    # it: what the session is about, then what it needs from you or what it is doing.
    rule = lambda n: fg("#504945") + "─" * n + OFF
    dots = FAINT + " · " + OFF
    room = max(30, int(ENV("HQ_COLS") or 120) - len(edge) - 8)

    def lay(text, look, first="", limit=8):
        """Text as lines that fit the list, with "first" before it and the rest lined up under it."""
        lines = textwrap.wrap(first + text, room, subsequent_indent=" " * len(first)) if text else []
        if len(lines) > limit:
            lines[limit - 1:] = [lines[limit - 1][:room - 2] + " …"]
        return [look + l + OFF for l in lines]

    listed = []
    for acct, r in sessions:
        cwd = r.get("cwd") or HOME
        repo = found.get(repo_of(os.path.realpath(cwd)))
        r["on"] = branch(cwd)
        move, put = your_move(r, repo), put_away(r)
        group = 1 if r.get("state") == "working" else 0 if move and not put else 2
        listed.append((group, r.get("state") != "blocked", -r["used"], acct, r, cwd, repo, move, put))
    listed.sort(key=lambda t: t[:3])
    counts, older = [0, 0, 0], []

    def session_row(group, acct, r, cwd, repo, move, put):
        name = r.get("name") or r["id"]
        glyph = ("blocked", "working", "idle" if r["line"] == NOTHING else "done")[group]
        colour = (YELLOW, "#a9b665", "#fbf1c7")[group]
        b = (repo or {}).get("branches", {}).get(r["on"])
        place = [DIM + short(cwd.partition("/.claude/worktrees/")[0]) + OFF]
        if b:
            place += [fg(YELLOW) + "%s ↑%d not in %s" % (r["on"], b["ahead"], repo["base"]) + OFF] if not b["merged"] else \
                [DIM + "%s, already in %s" % (r["on"], repo["base"]) + OFF] if b["ahead"] else [DIM + r["on"] + OFF]
        elif repo and repo["push"]:
            place += [fg(YELLOW) + "%d to push" % repo["push"] + OFF]
        place += [DIM + shells[r["id"]] + OFF] if r["id"] in shells else []
        place += [DIM + NOTHING + OFF] if r["line"] == NOTHING else []
        place += [DIM + "back tomorrow" + OFF] if put == "later" else []
        below = lay(("“%s”" if r["yours"] else "%s") % r["about"] if r["about"] else "", TEXT)
        if group == 0:
            below += lay(r["context"], DIM, limit=5) if move[0] == "?" else []
            what, _, text = move.partition(" ")
            below += lay(text, fg(YELLOW), what + " ")
        elif group == 1 and r["line"] != NOTHING:
            below += lay(r["line"], DIM, "now: ", 3)
        where = dots.join(place)
        if len(strip_ansi(where)) > room - 38:   # a narrow popup: a line of its own
            below.insert(0, where)
            where = ""
        mark = fg(ORANGE, "1;") + "+" + OFF if in_scratch(cwd) else " "
        nm = name[:32]
        disp = "%s %s %s %s%s%s %s %s%4s%s  %s" % (
            tag(acct), GLYPH[glyph], mark, fg(colour, "1;"), nm, OFF, rule(33 - len(nm)), DIM, age(r["used"]), OFF, where)
        bracket = fg(colour if group < 2 else "#7c6f64")
        for i, l in enumerate(below, 1):
            disp += BREAK + edge + bracket + "│└"[i == len(below)] + OFF + " " * 5 + l
        return "attach\t%s\t%s\t%s\t%s\t%s\t%s" % (acct, r["id"], disp, cwd, name, r.get("sessionId", ""))

    in_view = lambda r, put: (bool(r.get("active")) or time.time() - r["used"] < DONE_DAYS * 86400) and put != "later"

    def and_older():
        if older:
            text = lay("… %d older with a next step: %s. Enter shows them." % (len(older), ", ".join(older)), DIM)
            rows_short.append("more\t-\t-\t%s\t\t\t" % BREAK.join(edge + l for l in text))
            older.clear()

    for group, _, _, acct, r, cwd, repo, move, put in listed:
        if group:
            and_older()
        keep = in_view(r, put)
        if not keep:
            hidden += group != 0
            older.extend([r.get("name") or r["id"]] if group == 0 else [])
        counts[group] += keep
        emit(session_row(group, acct, r, cwd, repo, move, put), keep, GROUPS[group])
    and_older()

    # What can be cleaned up, as one line. No line, nothing to clean.
    go, _ = cluttered(found, rows)
    if go:
        kinds = [(n, "%d %s%s" % (n, what, "" if n == 1 else end)) for kind, what, end in (
            ("worktree", "merged worktree", "s"), ("branch", "merged branch", "es"), ("scratchpad", "old scratchpad", "s"))
            for n in [sum(1 for i in go if i[0] == kind)]]
        by = {}
        for kind, repo, name, _, _ in go:
            by.setdefault(os.path.basename(repo) or "scratchpads", []).append(name)
        text = lay("; ".join("%s: %s" % (repo, ", ".join(names)) for repo, names in by.items()), DIM)
        emit("tidy\t-\t-\t%s%s%s%s   %senter shows them and clears them in one go%s%s\t\ttidy\t" % (
            edge, TEXT, " · ".join(t for n, t in kinds if n), OFF, DIM, OFF, "".join(BREAK + edge + l for l in text)), True, "TO TIDY")

    # A new scratchpad, then the scratchpads you have.
    first = NAMES[0]
    other = "   " + FAINT + "ctrl-t: on " + NAMES[1] + OFF if WIDE else ""
    emit("scratch\t%s\t%s\t%s %s+%s %snew scratchpad%s%s\t%s\tscratch\t" % (
        first, SCRATCH[first], tag(first), fg(ORANGE, "1;"), OFF, fg(ORANGE), OFF, other, SCRATCH[first]), True, "PROJECTS")

    def project_row(path, dot, label_dirs, label_name, extra, when, acct, left=(), more=()):
        vis = label_dirs + label_name
        return "new\t%s\t%s\t%s %s %s%s%s%s%s%s%s%s%s%4s%s  %s%s\t%s\t%s\t" % (
            acct, path, tag(acct), dot, DIM, label_dirs, OFF, TEXT, label_name, OFF,
            extra, pad(vis + strip_ansi(extra), 44), DIM, age(when) if when else "", OFF,
            dots.join(l + OFF for l in left), "".join(BREAK + edge + "  " + l for l in more), path, label_name)

    def last_talk(path):
        """What the newest conversation there was about, unless it is in the list already."""
        when, text, yours = talks.get(path, (0, "", False))
        return lay(("“%s”" if yours else "%s") % text, DIM, "last, %s ago: " % age(when), 3) if text else []

    scratches = []
    for acct in NAMES:
        for p in glob.glob(SCRATCH[acct] + "/*/"):
            p = p.rstrip("/")
            if os.path.realpath(p) not in busy:
                scratches.append((touched(p), p, acct))
    taken = {os.path.realpath(t[5]) for t in listed if in_view(t[4], t[8])}
    talks = last_talks([p for _, p, _ in scratches if os.path.realpath(p) not in taken])
    for when, p, acct in sorted(scratches, reverse=True):
        dirs = os.path.relpath(os.path.dirname(p), CODE) + "/"
        emit(project_row(p, fg(ORANGE) + "·" + OFF, dirs, os.path.basename(p), "", when, acct, (), last_talk(p)),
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
    talks = last_talks([p for _, _, p, _ in projects if os.path.realpath(p) not in taken])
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
        here = found.get(os.path.realpath(path))
        open_work = sorted((n, b["ahead"]) for n, b in here["branches"].items() if not b["merged"]) if here else []
        todos = [str(t.get("text", "")) if isinstance(t, dict) else str(t) for t in note.get("todos") or []
                 if not (isinstance(t, dict) and t.get("done"))]
        desc = note.get("description", "").strip()
        if not desc or desc.startswith("Promoted from scratchpad"):
            told = (readme(path, room) or ("", ""))[1].splitlines()
            told = [re.sub(r"\[!\w+\]|(^|\s)>(?=\s)", " ", p).strip() for p in told]
            desc = next((re.sub(r"\[([^\]]*)\]\([^)]*\)|[*`]", r"\1", p) for p in told if not p.startswith(("#", "- ", "* "))), desc)
        more = lay(" ".join(desc.split()), TEXT, limit=3)
        more += lay(", ".join("%s ↑%d" % one for one in open_work), fg(YELLOW), "not merged: ", 3)
        more += lay(" · ".join(todos), DIM, "to do: ", 3)
        more += last_talk(path)
        emit(project_row(path, dot, dirs, name, extra, when, acct, standing(here) if here else (), more), keep)

    if hidden:
        rows_short.append("more\t-\t-\t  %s… %d more: finished, paused, reference or long untouched · type to search, or ctrl-a%s\t\t\t" % (
            FAINT, hidden, OFF))

    nproj = len(projects) + len(scratches)
    bits = ["%d %s" % (n, what.lower()) for n, what in zip(counts, GROUPS) if n]
    bits += ["%d projects" % nproj]
    label = " hq · INDEX · " + " · ".join(bits) + " "

    write(CACHE + "/all", "\n".join(rows_all) + "\n")
    write(CACHE + "/full", "\n".join(rows_full) + "\n")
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
    elif action == "tidy":
        print(TEXT + BOLD + "Can go, nothing lost" + OFF + "\n")
        go, stay = clutter()
        for kind, repo, name, _, _ in go[:20]:
            print("  %s%-11s%s%s %s" % (DIM, kind, OFF, os.path.basename(repo), name))
        print("" if len(go) <= 20 else DIM + "  and %d more" % (len(go) - 20) + OFF)
        if stay:
            print(TEXT + BOLD + "Merged, but staying" + OFF + "\n")
            for repo, name, why in stay:
                print(wrap("%s %s: %s" % (os.path.basename(repo), name, why), width - 4, 3))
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
         "waiting": cmd_waiting, "seen": cmd_seen, "status": cmd_status, "put": cmd_put,
         "tidy": cmd_tidy, "tidy-kept": cmd_tidy_kept, "tidy-do": cmd_tidy_do, "hooks": cmd_hooks, "note": cmd_note}[cmd](*args)


if __name__ == "__main__":
    main()
