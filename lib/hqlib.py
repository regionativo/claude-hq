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
    exitwatch ACCOUNT ID PID   while PID has that session open, end it on /exit or /stop
    running ACCOUNT ID    whether Claude is running that session
    end ID PID            close the `claude attach ID` PID runs, noting it should stop
    stale DAYS            scratchpads untouched that long
    pin DIR               pin a project, or unpin it
    repin OLD NEW         a pinned folder has moved
    prs                   fetch your pull requests from GitHub into CACHE/prs.json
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
    """You haven't stopped or cleared it. Claude's own word for a session it isn't running
    ("done", "stopped", "failed") doesn't tell whether you stopped it or Claude ended its process
    itself, so only hq's note of the ones you stopped counts. Attach brings the others back."""
    mark = "%s/%s.stopped" % (STATE, r["id"])
    if r.get("active"):
        if os.path.exists(mark):   # opened again, outside hq
            try:
                os.unlink(mark)
            except OSError:
                pass
        return True
    return not os.path.exists(mark)


def last_used(r, sid=None):
    """When either of you wrote in it, or when you last had it open."""
    logs = glob.glob("%s/projects/*/%s.jsonl" % (CONFIG[r["acct"]], sid or r.get("sessionId")))
    return max([(r.get("startedAt") or 0) / 1000, mtime("%s/%s.opened" % (STATE, r["id"]))] + [mtime(f) for f in logs])


def stopped_last(rows, roots):
    """When you last used a session you stopped, in each of these folders (git roots)."""
    out = {}
    for r in background(rows):
        root = root_of(r.get("cwd") or HOME)
        if root in roots and not is_open(r):
            # Claude lists the conversation from before any /clear
            out[root] = max(out.get(root, 0), last_used(r, newest_conversation(r["acct"], r.get("sessionId", ""))))
    return out


def open_sessions(rows=None):
    """The sessions you haven't stopped or cleared. Claude ends the process of one that has
    been finished for a while and leaves it out of its own list ("active"), but it opens as before."""
    rows = [r for r in background(agents() if rows is None else rows) if is_open(r)]
    for r in rows:
        r["used"] = last_used(r)
        r["line"] = session_lines(r["acct"], r.get("sessionId", ""))[1]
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


PASTED = re.compile(r"\s*</?pasted_content\b[^>]*>")   # what Claude Code puts around text you paste


def exchange(path, head=False, nbytes=400000):
    """(first or last real prompt, last reply) of a transcript."""
    user = claude = last = None
    lines = tail_lines(path, nbytes) if not head else open(path, encoding="utf-8", errors="replace").read().splitlines()
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") == "last-prompt" and isinstance(e.get("lastPrompt"), str):
            last = e["lastPrompt"]   # Claude's note of it, for when the prompt itself is further back
        t = [x for x in texts(e) if x.strip()]
        if not t:
            continue
        if e.get("isSidechain") or e.get("isCompactSummary"):   # a helper's, or Claude's own summary of a long session
            continue
        if e.get("type") == "user" and not e.get("isMeta") and (PASTED.match(t[0]) or not t[0].lstrip().startswith("<")):
            if head and user:
                continue
            user, claude = PASTED.sub("", t[-1]).strip(), None
        elif e.get("type") == "assistant":
            claude = t[-1]
    if user is None and not head and last and last.strip():
        user = last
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


def compacts_at(acct, model):
    """How many tokens a conversation can reach before Claude compacts it: your own /autocompact size, or
    the default its docs give, less the 33k it keeps free. Sessions don't note theirs, so a --autocompact
    given to one session is missed."""
    try:
        with open(CONFIG[acct] + "/settings.json", encoding="utf-8") as f:
            conf = json.load(f)
        own = [v["autoCompactWindow"] for k, v in (conf.get("modelSettings") or {}).items()
               if model.startswith(k.split("[")[0]) and (v or {}).get("autoCompactWindow")]
        size = int((own or [conf.get("autoCompactWindow") or 0])[0])
    except (OSError, ValueError, TypeError, AttributeError):
        size = 0
    old = re.search(r"claude-(3|(opus|sonnet|haiku)-4(?!-[78]))", model)   # a 200k window; newer ones have 1M
    return (min(size, 200000 if old else 1000000) or (200000 if old else 400000)) - 33000


def context_left(acct, sid):
    """The percentage of a session's context left before Claude compacts it, or None."""
    for log in glob.glob("%s/projects/*/%s.jsonl" % (CONFIG[acct], sid))[:1] if sid else []:
        try:
            lines = tail_lines(log)
        except OSError:
            return None
        for l in reversed(lines):
            if '"compact_boundary"' in l:   # just compacted, and nothing said since
                return None
            if '"usage"' not in l or '"isSidechain":true' in l:
                continue
            try:
                m = json.loads(l)["message"]
                size = sum(m["usage"].get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
                if size:
                    return max(0, round(100 - 100 * size / compacts_at(acct, m.get("model") or "")))
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    return None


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
    """{"base", "branches": {name: {"sha", "ahead", "behind", "merged", "tree"}}, "push", "pull", "changes", "conflicts"} of a repo."""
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
        if len(cache.get(key, ())) != 3:
            ahead = int(git(path, "rev-list", "--count", sha, *["^" + b for b in bases]) or 0)
            # A squash merge leaves no trace in the history, but merging the branch again would change nothing.
            cache[key] = [ahead, not ahead or any(
                (git(path, "merge-tree", "--write-tree", b, sha) or "-") == git(path, "rev-parse", b + "^{tree}") for b in bases),
                int(git(path, "rev-list", "--count", bases[-1], "^" + sha) or 0)]
        ahead, merged, behind = cache[key]
        out["branches"][name] = {"sha": sha, "ahead": ahead, "behind": behind, "merged": merged, "tree": tree, "used": key}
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


def on_github(path):
    """The "owner/name" of a repo on GitHub, or ""."""
    try:
        text = open(path + "/.git/config", encoding="utf-8").read()
    except (OSError, ValueError):
        return ""
    url = re.search(r'\[remote "origin"\][^\[]*?\burl\s*=\s*\S*github\.com[:/](\S+)', text)
    return re.sub(r"\.git$", "", url[1]).lower() if url else ""


PRS = CACHE + "/prs.json"
GH = ENV("HQ_GH") or "gh"


def cmd_prs():
    """{"owner/name": {branch: [number, state]}} of your last 100 pull requests, in one request."""
    ask = "{viewer{pullRequests(first:100,orderBy:{field:UPDATED_AT,direction:DESC})" \
          "{nodes{number state isDraft headRefName repository{nameWithOwner}}}}}"
    out = {}
    try:
        r = subprocess.run([GH, "api", "graphql", "-f", "query=" + ask], timeout=10, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        for pr in json.loads(r.stdout)["data"]["viewer"]["pullRequests"]["nodes"]:
            state = "draft" if pr["isDraft"] and pr["state"] == "OPEN" else pr["state"].lower()
            out.setdefault(pr["repository"]["nameWithOwner"].lower(), {}).setdefault(pr["headRefName"], [pr["number"], state])
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        out = None
    if out is None and os.path.exists(PRS):
        os.utime(PRS)   # offline, say: keep what there is, and don't ask again right away
    else:
        write(PRS, json.dumps(out))


def pull_requests():
    """What cmd_prs found last, or None. It runs behind the INDEX, so what is new shows the next time you see it."""
    if GH == "off":
        return None
    if time.time() - mtime(PRS) > 60:
        subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "prs"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        with open(PRS) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# --- pins -----------------------------------------------------------------------

PINS = STATE + "/pins"


def pins():
    """Pinned folders. Until you pin or unpin something, those in HQ_PINNED."""
    try:
        with open(PINS, encoding="utf-8") as f:
            return [l.rstrip("\n") for l in f if l.strip()]
    except OSError:
        return [os.path.realpath(p) for p in paths(ENV("HQ_PINNED"))]


def cmd_pin(path):
    """Pin a project, or unpin it. From a worktree or a folder inside it, too."""
    root, have = root_of(path), pins()
    write(PINS, "".join(p + "\n" for p in ([p for p in have if p != root] if root in have else have + [root])))
    print("%s %s" % ("unpinned" if root in have else "pinned", short(root)))


def cmd_repin(old, new):
    if os.path.exists(PINS):
        write(PINS, "".join((os.path.realpath(new) if p == old else p) + "\n" for p in pins()))


def root_of(path):
    """The project a folder belongs to: its repo, its scratchpad, or the folder itself."""
    real = os.path.realpath(path)
    for d in SCRATCH.values():
        d = os.path.realpath(d)
        if real.startswith(d + "/"):
            return d + "/" + real[len(d) + 1:].split("/")[0]
    return repo_of(real) or real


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
            if mtime(f) < week_ago and not f.endswith((".stopped", ".log", "/pins")):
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


def attach_client(bid, parent):
    """The pid of `claude attach BID` that PARENT started, or None. On /exit or /stop, Claude
    turns that process into its agent view at once, and it says `claude agents` from then on."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,args="], stdout=subprocess.PIPE, timeout=5).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        f = line.split(None, 2)
        if len(f) == 3 and f[1] == str(parent) and (f[2].split()[-2:] == ["attach", bid] or f[2].split()[-1:] == ["agents"]):
            return int(f[0])
    return None


def cmd_end(bid, parent):
    """End your visit to BID for good: note it, and close the attach that PARENT runs. bin/hq
    then stops the session."""
    pid = attach_client(bid, parent)
    if pid is None:
        sys.exit(1)
    end_client(bid, pid)


def end_client(bid, pid):
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    open("%s/%s.exited" % (STATE, bid), "w").close()
    try:
        os.kill(pid, 15)
    except OSError:
        sys.exit(1)


def is_exit(line):
    """A transcript line that is you typing /exit (or /quit): Claude's record of a local
    command, not text that only mentions one, such as a tool's output."""
    if "/exit</command-name>" not in line and "/quit</command-name>" not in line:
        return False
    try:
        e = json.loads(line)
    except ValueError:
        return False
    c = (e.get("message") or {}).get("content")
    return e.get("type") == "user" and not e.get("isSidechain") and isinstance(c, str) and \
        re.match(r"\s*<command-name>/(exit|quit)</command-name>", c) is not None


def cleared_from(path, sid):
    """Transcript PATH is where /clear carried on conversation SID."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = [next(f, "") for _ in range(20)]
    except OSError:
        return False
    return any('"derived-from"' in l and '"via":"clear"' in l and ('"id":"%s"' % sid) in l for l in head)


def newest_conversation(acct, sid):
    """SID, or the conversation /clear has carried it on in since. Claude lists a stopped
    session under the conversation it had before any /clear, but opens the newest."""
    for _ in range(100):
        hits = glob.glob("%s/projects/*/%s.jsonl" % (CONFIG[acct], sid))
        if not hits:
            return sid
        after = mtime(hits[0]) - 60
        # any folder: a conversation is refiled when it moves into a worktree
        nxt = [p for p in glob.glob("%s/projects/*/*.jsonl" % CONFIG[acct])
               if p != hits[0] and mtime(p) >= after and cleared_from(p, sid)]
        if not nxt:
            return sid
        sid = os.path.basename(max(nxt, key=mtime))[:-6]
    return sid


def args_of(pid):
    try:
        out = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], stdout=subprocess.PIPE, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return out.decode("utf-8", "replace").split()


def running(acct, bid):
    """Claude is running session BID: it has a process. If Claude's list can't be had, say so."""
    rows = ask_claude(acct)
    return not rows or any(r.get("id") == bid and r.get("active") for r in rows)


def cmd_running(acct, bid):
    sys.exit(0 if running(acct, bid) else 1)


def cmd_exitwatch(acct, bid, parent):
    """While PARENT has `claude attach BID` open, see that you leave it the way you meant to.
    /exit, /stop and the left arrow all turn the attach into Claude's agent view: /exit leaves
    the session running there, /stop ends it, and the arrow only goes to that view. hq takes
    /exit and /stop to mean you're done (as cmd_end), and the arrow to mean "back to the
    INDEX" (as ctrl-z): you never stay in the agent view. /exit is in the conversation, which
    this follows through /clear; /stop leaves no record there, only its process ending."""
    import calendar
    since = time.time() - 2
    row = next((r for r in ask_claude(acct) if r.get("id") == bid), None)
    pid = None
    for _ in range(40):   # the attach starts alongside this
        pid = attach_client(bid, parent)
        if pid:
            break
        time.sleep(0.25)
    if not row or not pid:
        return
    cur, path, pos, seen, view = row.get("sessionId") or "", None, 0, set(), None

    def at(line):
        m = re.search(r'"timestamp":"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)', line)
        return calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")) if m else 0

    while True:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        if args_of(pid)[-1:] == ["agents"]:   # it went to the agent view: /exit, /stop or the arrow
            view = view or time.time()
        else:
            view = None   # back in the session from there
        if path and not os.path.exists(path):   # refiled, as on entering a worktree
            path = None
        if path is None:
            hits = glob.glob("%s/projects/*/%s.jsonl" % (CONFIG[acct], cur))
            if hits:
                path, pos = hits[0], max(0, os.path.getsize(hits[0]) - 200000)
        if path:
            try:
                with open(path, "rb") as f:
                    f.seek(pos)
                    chunk = f.read()
            except OSError:
                chunk = b""
            end = chunk.rfind(b"\n") + 1   # a line still being written waits
            pos += end
            for line in chunk[:end].decode("utf-8", "replace").splitlines():
                if is_exit(line) and at(line) >= since:
                    end_client(bid, pid)
                    return
            # /clear: a new transcript in the same folder that says it came from this one
            for p in glob.glob(os.path.dirname(path) + "/*.jsonl"):
                if p == path or p in seen or mtime(p) < since:
                    continue
                seen.add(p)
                if cleared_from(p, cur):
                    cur, path, pos, seen = os.path.basename(p)[:-6], p, 0, set()
                    break
        if view and not running(acct, bid):   # /stop
            end_client(bid, pid)
            return
        if view and time.time() - view > 5:   # neither /exit nor /stop came: the arrow
            try:
                os.kill(pid, 15)
            except OSError:
                pass
            return
        time.sleep(0.5)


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


PINS_SHOWN = 7
BLUE, PINK, GREEN, GREY = "#7daea3", "#d3869b", "#a9b665", "#928374"
LOOK = {   # state: glyph, colour of the name
    "blocked": ("●", YELLOW), "working": ("◐", GREEN), "done": ("✓", "#fbf1c7"), "idle": ("○", "#fbf1c7"), "": ("·", "#d4be98"),
}
PR_COLOUR = {"open": GREEN, "draft": GREY, "merged": "#b48ead", "closed": "#ea6962"}


def standing(cwd, root, repo, prs):
    """(a folder's branch, what there is to know about it: commits, files, pull request)."""
    on = branch(root if cwd == root else cwd) or (branch(root) if cwd.startswith(root + "/") and "/worktrees/" not in cwd else "")
    if not repo or not on:
        return "", []
    b, base, out = repo["branches"].get(on), repo["base"], []
    if b:
        commits = [DIM + "in " + base] if b["merged"] and b["ahead"] else [fg(YELLOW) + "↑%d" % b["ahead"]] if b["ahead"] else []
        commits += [fg(YELLOW) + "↓%d" % b["behind"]] if b["behind"] else []
        out += [" ".join(commits)] if commits else []
    elif on == base:
        out += [fg(YELLOW) + "%d to push" % repo["push"]] if repo["push"] else []
        out += [fg(YELLOW) + "%d to pull" % repo["pull"]] if repo["pull"] else []
    n, clash = (repo["changes"], repo["conflicts"]) if not b or not b["tree"] or os.path.realpath(b["tree"]) == root else changes(b["tree"])
    out += [fg("#ea6962") + "%d in conflict" % clash] if clash else [DIM + "%d uncommitted" % n] if n else []
    home = on_github(root)
    if home and prs is not None and on != base:
        number, state = prs.get(home, {}).get(on, (0, ""))
        out += [fg(PR_COLOUR.get(state, GREY)) + "PR #%d %s" % (number, state)] if number else []
    return fg(PINK) + on, out


CELL = "\036"   # between the columns of a row that is not laid out yet


def fit(text, width, tail=False):
    """Coloured text in exactly this many columns, cut at the end, or at the start for a path."""
    plain = strip_ansi(text)
    if len(plain) > width:
        colour = text[:text.index("m") + 1] if text.startswith("\033") else ""
        text = colour + ("…" + plain[len(plain) - width + 1:] if tail else plain[:width - 1] + "…")
    return text + OFF + " " * (width - len(plain))


def columns(lists, room):
    """Lay out rows whose cells are: before the name, name, last used, a line break, folder, branch,
    context left, the rest. Context and branch have columns, past "last used", the one that is always as wide first; the rest is only listed,
    as most rows have none of it."""
    split = [[r.split(CELL) for r in rows] for rows in lists]
    rows = [r for rs in split for r in rs if len(r) > 1]
    size = lambda i, most: min(most, max([len(strip_ansi(r[i])) for r in rows] or [0]))
    first, second, third = max(24, size(4, 46)), size(5, 28), size(6, 9)
    over = first + second + third + 35 - room   # a narrow popup: the folder gives way first, then the branch
    less = max(0, min(over, first - 24))
    first, second = first - less, max(min(second, 12), second - max(0, over - less))
    out = []
    for rs in split:
        done = []
        for r in rs:
            if len(r) > 1:
                name = fit(r[1], min(first, len(strip_ansi(r[1]))))
                rule = first - len(strip_ansi(name)) - 1
                r = [r[0], name, (" " + fg("#504945") + "─" * rule + OFF) if rule > 0 else " " * (rule + 1), "  ", r[2], r[3],
                     fit(r[4], first, True), " " * 8, fit(r[6], third), "   " if third else "", fit(r[5], second), "  ", r[7]]
            done.append("".join(r))
        out.append(done)
    return out


def cmd_list():
    """A new scratchpad and tidying up, then pinned projects, then every session and project, the last
    used first. Two lines each: what it is, then where it is. The preview has the conversation."""
    notes = load_notes()
    with concurrent.futures.ThreadPoolExecutor() as pool:   # git and Claude take about as long
        looking = pool.submit(lambda: look_all(every_repo()))
        rows = agents()
        sessions = open_sessions(rows)
        found = looking.result()
    prs, pinned, shells = pull_requests(), pins(), shells_away()
    more = {repo_of(os.path.realpath(r.get("cwd") or HOME)) for _, r in sessions} | {p for p in pinned if repo_of(p) == p}
    more -= set(found) | {""}
    found.update(look_all(sorted(more)) if more else {})

    edge = " " * ((WIDE + 2 if WIDE else 1) + 1)
    # HQ_COLS is the list's width when the INDEX opened. fzf knows how wide it is now.
    now = ENV("HQ_SHARE") and int(ENV("FZF_COLUMNS") or 0) * int(ENV("HQ_SHARE")) // 100
    room = int(now or ENV("HQ_COLS") or 200) - len(edge) - 9
    rows_all, rows_full, rows_short, headed = [], [], [], {}

    def emit(row, keep=True, under=""):
        """A heading is part of the first row under it: fzf has no rows you can't stop at."""
        rows_all.append(row)
        for out in (rows_full, rows_short) if keep else (rows_full,):
            f = row.split("\t")
            if under and headed.get(id(out)) != under:
                f[3] = edge + DIM + under + OFF + BREAK + f[3]
                headed[id(out)] = under
            out.append("\t".join(f))

    def two_lines(acct, state, name, when, cwd, root, left="", more=()):
        glyph, colour = LOOK[state]
        on, notes = standing(cwd, root, found.get(root), prs)
        return CELL.join([
            "%s %s%s%s %s " % (tag(acct), fg(colour, "1;"), glyph, OFF, fg(ORANGE, "1;") + "+" + OFF if in_scratch(cwd) else " "),
            fg(colour, "1;") + name, DIM + (age(when) if when else "").ljust(4) + OFF, BREAK + edge + "    ",
            fg(BLUE) + short(root), on, left, (OFF + FAINT + " · " + OFF).join(notes + list(more)) + OFF])

    def session(acct, r, name=""):
        cwd = os.path.realpath(r.get("cwd") or HOME)
        state = "idle" if r["line"] == NOTHING else r.get("state") if r.get("state") in LOOK else "done"
        n = context_left(acct, r.get("sessionId", ""))
        left = "" if n is None else (fg("#ea6962") if n < 10 else fg(YELLOW) if n < 25 else DIM) + "%3d%% left" % n
        own = r.get("name") or r["id"]
        return "attach\t%s\t%s\t%s\t%s\t%s\t%s" % (
            acct, r["id"], two_lines(acct, state, own if name in ("", own) else "%s (%s)" % (name, own), r["used"], cwd, root_of(cwd), left,
                                         [fg(GREEN) + shells[r["id"]]] if r["id"] in shells else []),
            r.get("cwd") or HOME, own, r.get("sessionId", ""))

    def project(path, when, word=""):
        name = BASE_NAME if path == BASE else os.path.basename(path)
        real = os.path.realpath(path)
        return "new\t%s\t%s\t%s\t%s\t%s\t" % (
            account(path), path, two_lines(account(path), "", name, when, real, real, more=[DIM + word] if word else []), path, name)

    in_view = lambda r: bool(r.get("active")) or time.time() - r["used"] < DONE_DAYS * 86400
    counts, by_root = {}, {}
    for acct, r in sessions:
        r["root"] = root_of(r.get("cwd") or HOME)
        by_root.setdefault(r["root"], []).append((r["used"], acct, r))
        state = "idle" if r["line"] == NOTHING else r.get("state")
        counts[state] = counts.get(state, 0) + in_view(r)
    for those in by_root.values():
        those.sort(key=lambda t: -t[0])

    # Every project: the home folder, each git repo, the folders in the notes, the pins, the scratchpads.
    scratch_dirs = {os.path.realpath(d) for d in SCRATCH.values()}
    ignored = set((ENV("HQ_IGNORE") or "").split())
    projects = {}
    for path in [BASE] + pinned + paths(ENV("HQ_PINNED")) + [p for root in paths(ENV("HQ_ROOTS")) or [CODE] for p in repos(root)] + \
            [p for p in notes if not ignored & set(p.split("/"))] + \
            [p.rstrip("/") for d in SCRATCH.values() for p in glob.glob(d + "/*/")]:
        real = os.path.realpath(path)
        if real in projects or real in scratch_dirs or not os.path.isdir(real) or \
                (notes.get(real, {}).get("status") in ("dead", "archived", "data") and real not in pinned):
            continue
        projects[real] = (touched(real), path)

    # At the top, above the pins: a new scratchpad and what can be cleaned up.
    first = NAMES[0]
    other = "   " + FAINT + "@: on " + NAMES[1] + OFF if WIDE else ""
    emit("scratch\t%s\t%s\t%s %s+%s   %snew scratchpad%s%s\t%s\tscratch\t" % (
        first, SCRATCH[first], tag(first), fg(ORANGE, "1;"), OFF, fg(ORANGE), OFF, other, SCRATCH[first]))
    go, _ = cluttered(found, rows)
    if go:
        kinds = [(n, "%d %s%s" % (n, what, "" if n == 1 else end)) for kind, what, end in (
            ("worktree", "merged worktree", "s"), ("branch", "merged branch", "es"), ("scratchpad", "old scratchpad", "s"))
            for n in [sum(1 for i in go if i[0] == kind)]]
        emit("tidy\t-\t-\t%s%s✦%s   %stidy up%s  %s%s%s\t\ttidy\t" % (
            edge, fg(ORANGE), OFF, TEXT, OFF, DIM, " · ".join(t for n, t in kinds if n), OFF))

    # A project is the session you used last there, or the project itself, which starts a new
    # one, when it has none or when the one you used last is one you stopped.
    stopped = stopped_last(rows, set(projects))
    shown = set()

    def face(real):
        when, path = projects[real]
        if real in by_root and by_root[real][0][0] > stopped.get(real, 0):
            used, acct, r = by_root[real][0]
            shown.add(r["id"])
            return used, session(acct, r, os.path.basename(real) if real != os.path.realpath(BASE) else BASE_NAME)
        when = max(when, stopped.get(real, 0))
        return when, project(path, when)

    top = [face(real) + (os.path.basename(real),) for real in pinned if real in projects]
    top.sort(key=lambda t: -t[0])
    for i, (_, row, _) in enumerate(top):
        emit(row, i < PINS_SHOWN, "PINNED")
    if len(top) > PINS_SHOWN:
        rows_short.append("more\t-\t-\t%s%s… %d more pinned: %s%s\t\t\t" % (
            edge, DIM, len(top) - PINS_SHOWN, ", ".join(t[2] for t in top[PINS_SHOWN:]), OFF))

    hidden, recent = 0, []
    for real, (when, path) in projects.items():
        status, days, has = notes.get(real, {}).get("status", ""), (time.time() - when) / 86400, by_root.get(real, [])
        keep = (status not in QUIET and (status or days < LOOSE_DAYS)) or days < QUIET_DAYS or real == os.path.realpath(BASE)
        # With a session in the list, the project itself is there only to be searched: that starts another.
        listed = real in pinned or any(in_view(r) for _, _, r in has)
        if listed:
            if has:
                rows_all.append(project(path, when, "start another session"))
        else:
            recent.append(face(real) + (keep,))
    for acct, r in sessions:
        if r["id"] not in shown:
            recent.append((r["used"], session(acct, r), in_view(r)))
    recent.sort(key=lambda t: -t[0])
    for _, row, keep in recent:
        hidden += not keep
        emit(row, keep, "RECENT")

    if hidden:
        rows_short.append("more\t-\t-\t%s%s… %d more: finished, paused, reference or long untouched · type to search, or ctrl-a%s\t\t\t" % (
            edge, FAINT, hidden, OFF))

    bits = ["%s %d %s" % (LOOK[st][0], counts[st], what) for st, what in (
        ("blocked", "needs you" if counts.get("blocked") == 1 else "need you"), ("working", "working"), ("done", "done"), ("idle", "not started")) if counts.get(st)]
    bits += ["%d projects" % len(projects)] + (["%d to tidy" % len(go)] if go else [])
    label = " hq · INDEX · " + " · ".join(bits) + " "

    rows_all, rows_full, rows_short = columns([rows_all, rows_full, rows_short], room)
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


def whole_exchange(log):
    """exchange(), from as far back as it takes: a lot can happen after one request."""
    for nbytes in (1000000, 8000000, 1 << 30):
        user, claude = exchange(log, nbytes=nbytes)
        if user or nbytes >= os.path.getsize(log):
            break
    return user, claude


def said(user, claude, width):
    """The last thing you said and the last thing Claude said."""
    if user:
        print(fg("#89b482", "1;") + "you" + OFF + "\n" + wrap(user, width - 4, 12) + "\n")
    if claude:
        print(fg(YELLOW, "1;") + "claude" + OFF + "\n" + wrap(claude, width - 4, 80))


def preview_session(acct, sid, cwd, width):
    print(heading(acct, cwd))
    hits = glob.glob("%s/projects/*/%s.jsonl" % (CONFIG[acct], sid)) if sid else []
    if not hits:
        print(DIM + "(%s)" % NOTHING + OFF)
        return
    user, claude = whole_exchange(hits[0])
    said(user, claude, width)
    if user and not claude:
        print(DIM + "(claude has not answered yet)" + OFF)
    elif not claude:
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
            user, claude = whole_exchange(f)
        except OSError:
            user = claude = None
        more = "  ·  %d earlier" % (len(conv) - 1) if len(conv) > 1 else ""
        print(BOLD + "last conversation" + OFF + "  " + DIM + "%s ago · %s%s" % (age(when), cacct, more) + OFF + "\n")
        said(user, claude, width)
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
         "waiting": cmd_waiting, "seen": cmd_seen, "status": cmd_status, "pin": cmd_pin, "repin": cmd_repin, "prs": cmd_prs,
         "tidy": cmd_tidy, "tidy-kept": cmd_tidy_kept, "tidy-do": cmd_tidy_do, "hooks": cmd_hooks, "note": cmd_note,
         "end": cmd_end, "exitwatch": cmd_exitwatch, "running": cmd_running}[cmd](*args)


if __name__ == "__main__":
    main()
