#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pillow>=11", "fonttools"]
# ///
"""Record docs/demo.gif, and docs/index.svg next to it: the real hq, in a throwaway home full of made-up projects, with
demo/claude standing in for Claude. Takes about two minutes.

    demo/record.py [OUT.gif]      FONT=/path/to/a-mono-Regular.ttf picks the font (and its -Bold)

One tmux server holds the demo's home, a second one shows it on a screen of a fixed size.
Keys go to the second; what it shows is sampled, drawn as pictures and captioned."""
import glob, json, os, re, shlex, shutil, subprocess, sys, tempfile, threading, time, uuid
from collections import Counter
from concurrent.futures import ProcessPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = sys.argv[1] if len(sys.argv) > 1 else ROOT + "/docs/demo.gif"
COLS, ROWS = 118, 34
NOW, DAY = time.time(), 86400
PACE = float(os.environ.get("PACE") or 1)
SPEED = 1.35   # how much faster than life it plays


def rest(secs):
    """A pause for whoever watches. PACE=0.3 makes a quick take, to check the story still works."""
    time.sleep(secs * PACE)


# --- the made-up world --------------------------------------------------------


def build(home):
    code = home + "/code"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HQ_", "TMUX", "CLAUDE", "XDG_", "GIT_"))}
    env.update(HOME=home, CLAUDE_BIN=ROOT + "/demo/claude", HQ_DEMO=home + "/.demo", HQ_DEMO_ROOT=ROOT,
               BASH_SILENCE_DEPRECATION_WARNING="1", SHELL="/bin/bash", LANG="en_US.UTF-8",
               GIT_AUTHOR_NAME="Demo", GIT_AUTHOR_EMAIL="demo@example.com", GIT_CONFIG_NOSYSTEM="1",
               GIT_COMMITTER_NAME="Demo", GIT_COMMITTER_EMAIL="demo@example.com")

    def put(path, text):
        path = os.path.join(home, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    put(".gitconfig", "[init]\n\tdefaultBranch = main\n")
    put(".bash_profile", "PS1='\\[\\e[38;2;137;180;130m\\]\\w\\[\\e[0m\\] $ '\n")
    put(".config/hq/config", '''account me ~/.claude "#7daea3"
account work ~/.claude-work "#d8a657" ~/code/work
HQ_PROMOTE=(apps tools)
HQ_HOME_NAME=home
HQ_NOTIFY=off
HQ_NOTES=~/notes.json
HQ_GH=~/.demo/gh
''')
    pr = lambda n, state, on, repo: {"number": n, "state": state, "isDraft": False, "headRefName": on, "repository": {"nameWithOwner": repo}}
    os.chmod(put(".demo/gh", "#!/bin/sh\ncat <<'J'\n%s\nJ\n" % json.dumps({"data": {"viewer": {"pullRequests": {"nodes": [
        pr(214, "OPEN", "webhook-retries", "acme/billing-api")]}}}})), 0o755)
    put(".tmux.conf", '''set -g mouse on
set -g default-shell /bin/bash
set -g default-terminal tmux-256color
set -as terminal-features ",*:RGB"
set -g status-style "bg=#282828,fg=#928374"
set -g status-left ""
set -g status-right "#[fg=#928374]demo "
set -g window-status-format " #W "
set -g window-status-current-format "#[fg=#d4be98,bg=#3c3836] #W "
set -g pane-border-style "fg=#504945"
set -g pane-active-border-style "fg=#504945"
set -g escape-time 0
run-shell %s
''' % shlex.quote(ROOT + "/hq.tmux"))
    projects = [
        ("apps/tide-clock", 0.02, "E-ink clock that follows the tides", ["Read tide tables offline", "Draw the dial"]),
        ("apps/recipe-box", 0.01, "Family recipes, searchable", ["Import the old cards"]),
        ("apps/trail-log", 6, "Hikes on a map, from GPX files", ["Show the route", "Export GPX"]),
        ("work/billing-api", 0.03, "Invoices and webhooks", ["Send invoices", "Retry failed webhooks", "Log every delivery"]),
        ("work/onboarding", 2, "New-hire checklist app", ["First checklist"]),
        ("tools/pdf-tidy", 3, "Batch-renames scanned PDFs", ["Rename by date"]),
    ]
    for path, ago, about, commits in projects:
        d = "%s/%s" % (code, path)
        put("code/%s/README.md" % path, "# %s\n\n%s.\n" % (os.path.basename(path), about))
        git = lambda *a: subprocess.run(["git", "-C", d, *a], env=env, check=True, capture_output=True)
        git("init", "-q")
        for c in commits:
            git("add", "-A")
            git("commit", "-q", "--allow-empty", "-m", c)
        if path == "work/billing-api":
            git("remote", "add", "origin", "git@github.com:acme/billing-api.git")
            git("switch", "-q", "-c", "webhook-retries")
            for c in ("Time out slow receivers", "Test a slow receiver"):
                put("code/%s/src/%s.ts" % (path, c.split()[0].lower()), "")
                git("add", "-A")
                git("commit", "-q", "-m", c)
        if path == "tools/pdf-tidy":   # merged, and still lying around
            for b in ("ocr-dates", "keep-originals"):
                git("switch", "-q", "-c", b)
                put("code/%s/%s.py" % (path, b), "")
                git("add", "-A")
                git("commit", "-q", "-m", b)
                git("switch", "-q", "main")
                git("merge", "-q", "--squash", b)
                git("commit", "-q", "-m", "%s (#3)" % b)
        os.utime(d + "/.git/logs/HEAD", (NOW - ago * DAY,) * 2)
    put("notes.json", json.dumps({"~/code/" + p: {"status": "active", "description": about} for p, _, about, _ in projects}))
    old = "%s/scratch/%s-css-grid-test" % (code, time.strftime("%Y-%m-%d", time.localtime(NOW - 4 * DAY)))
    os.makedirs(old)
    os.utime(old, (NOW - 4 * DAY,) * 2)
    os.utime(code, (NOW - 5 * DAY,) * 2)

    def session(acct, path, name, state, minutes, talk, used, live=True):
        cfg = home + ("/.claude-work" if acct == "work" else "/.claude")
        sid, cwd = str(uuid.uuid4()), code + "/" + path
        rows = [{"type": k, "cwd": cwd, "message": {"content": t if k == "user" else [{"type": "text", "text": t}]}} for k, t in talk]
        rows += [{"type": "assistant", "message": {"model": "claude-opus-5-6", "usage": {"input_tokens": used}, "content": []}}]
        log = put("%s/projects/%s/%s.jsonl" % (cfg, re.sub("[^A-Za-z0-9]", "-", cwd), sid), "".join(json.dumps(r) + "\n" for r in rows))
        os.utime(log, (NOW - minutes * 60,) * 2)
        db = cfg + "/fake-agents.json"
        have = json.load(open(db)) if os.path.exists(db) else []
        have += [dict(id=sid[:8], sessionId=sid, cwd=cwd, name=name, kind="background", state=state, pid=1,
                      startedAt=(NOW - minutes * 60) * 1000)] if live else []
        put(db, json.dumps(have))
        if live and state == "blocked":
            f = put(".local/state/hq/" + sid, "waiting\n")
            os.utime(f, (NOW - minutes * 60,) * 2)
        return log

    session("work", "work/billing-api", "billing-api", "blocked", 12, [
        ("user", "Customers get some webhooks twice. Find out why"),
        ("assistant", "Found it. When a receiver takes over 5 seconds, the retry job sends the same event again, though the first one did arrive.\n\nShould I add an idempotency key, so a repeat is ignored?")],
        118000)
    recipe = session("me", "apps/recipe-box", "recipe-box", "working", 1, [
        ("user", "Make the recipes searchable by ingredient, then add a search box")], 64000)
    session("me", "apps/tide-clock", "tide-clock", "done", 41, [
        ("user", "The dial is unreadable in the dark"),
        ("assistant", "The dial now switches to white on black after sunset. It uses the sunset times already in the tide tables.")],
        291000)
    session("me", "apps/trail-log", "trail-log", "done", 6 * 1440, [
        ("user", "Why does the exported GPX lose the elevation?"),
        ("assistant", "The export rounds every point to two fields, so the elevation is dropped on the way out. The import is fine.\n\nI added it back, and a test that exports a hike and reads it in again.")], 40000, live=False)

    put(".demo/replies.json", json.dumps([
        {"when": "idempotency", "wait": 60, "steps": ["Edit(src/webhooks/deliver.ts)"], "say": "Done.", "state": "done"},
        {"when": "watering", "wait": 5.5, "steps": ["Write(plants.json)", "Write(water.py)", "Bash(python3 water.py)"],
         "files": {"plants.json": "{}\n", "water.py": "# waters the plants\n"},
         "say": "It works. water.py checks each plant against the forecast and leaves out the ones the rain will water.\n\nToday: water the basil and the fern. The tomatoes can wait, rain is due on Tuesday.", "state": "done"},
        {"when": "reminder", "wait": 3, "steps": ["Edit(water.py)"],
         "say": "Added. You get the list at 8:00, only on days when something needs water.", "state": "done"},
        {"when": "partial", "wait": 2.2, "steps": ["Edit(search.js)"], "say": "Done: “tom” now finds tomato soup.", "state": "done"},
    ]))
    env["RECIPE"] = recipe
    return env


# --- the camera ---------------------------------------------------------------


class Demo:
    def __init__(self, env):
        self.env, self.inner, self.outer = env, "hqdemo%d" % os.getpid(), "hqcam%d" % os.getpid()
        self.frames, self.caption, self.key, self.until, self.on = [], "", "", 0, False
        self.home = env["HOME"]

    def t(self, server, *args):
        r = subprocess.run(["tmux", "-L", server, *args], env=self.env, capture_output=True, text=True)
        return r.stdout

    def start(self):
        self.t(self.inner, "-f", self.home + "/.tmux.conf", "new-session", "-d", "-s", "first", "-x", str(COLS), "-y", str(ROWS), "-c", self.home)
        self.env["TMUX"] = self.t(self.inner, "display-message", "-p", "#{socket_path},#{pid},0").strip()
        for cmd in ("build", "badge"):
            subprocess.run([ROOT + "/bin/hq", cmd], env=self.env, check=True)
        del self.env["TMUX"]
        self.t(self.inner, "kill-session", "-t", "first")
        self.t(self.outer, "-f", "/dev/null", "new-session", "-d", "-x", str(COLS), "-y", str(ROWS),
               "env -u TMUX tmux -L %s attach -t =hq" % self.inner)
        self.t(self.outer, "set-option", "-g", "status", "off")
        self.t(self.outer, "resize-window", "-x", str(COLS), "-y", str(ROWS))
        self.wait("claude ›")
        self.t(self.outer, "send-keys", "-H", "1b", "5b", "49")   # the terminal has focus
        time.sleep(1)
        self.on = True
        self.thread = threading.Thread(target=self.film)
        self.thread.start()

    def stop(self):
        self.on = False
        if hasattr(self, "thread"):
            self.thread.join()
        for s in (self.outer, self.inner):
            self.t(s, "kill-server")

    def film(self):
        while self.on:
            t0 = time.time()
            head, _, screen = self.t(self.outer, "display-message", "-p", "#{cursor_x} #{cursor_y} #{cursor_flag}", ";",
                                     "capture-pane", "-p", "-e", "-N").partition("\n")
            shot = (screen, head, self.caption, self.key if t0 < self.until else "")
            if not self.frames or self.frames[-1][1] != shot:
                self.frames.append((t0, shot))
            time.sleep(max(0, 0.08 - (time.time() - t0)))
        self.frames.append((time.time(), None))

    def look(self):
        return self.t(self.outer, "capture-pane", "-p", "-e", "-N")

    def screen(self):
        return self.t(self.outer, "capture-pane", "-p")

    def wait(self, text, secs=20):
        end = time.time() + secs
        while text not in self.screen():
            if time.time() > end:
                raise SystemExit("never saw %r:\n%s" % (text, self.screen()))
            time.sleep(0.1)

    def say(self, text, secs=0):
        self.caption = text
        rest(secs)

    def press(self, *keys, label, secs=0.6):
        self.key, self.until = label, time.time() + 1.6
        rest(0.35)
        self.t(self.outer, "send-keys", *keys)
        rest(secs)

    def type(self, text, pace=0.045):
        for ch in text:
            self.t(self.outer, "send-keys", "-l", ch)
            rest(pace)
        rest(0.4)

    def up_to(self, name):
        self.down_to(name, "Up", "↑")

    def down_to(self, name, key="Down", label="↓"):
        for _ in range(12):
            if re.search(r"^▸.*[●◐✓○].*\b%s " % re.escape(name), self.screen(), re.M):
                return rest(0.5)
            self.press(key, label=label, secs=0.35)
        raise SystemExit("could not get to %s:\n%s" % (name, self.screen()))

    def finish_recipe(self):
        """The recipe-box session ends its turn while you are elsewhere."""
        log = self.env["RECIPE"]
        with open(log, "a") as f:
            f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text":
                    "Recipes can be searched by ingredient, and the search box is on the home page.\n\nShould it match part of a word too?"}]}}) + "\n")
        db = self.home + "/.claude/fake-agents.json"
        rows = json.load(open(db))
        for r in rows:
            if r["name"] == "recipe-box":
                r["state"] = "blocked"
        json.dump(rows, open(db, "w"))
        env = dict(self.env, TMUX=self.t(self.inner, "display-message", "-p", "#{socket_path},#{pid},0").strip())
        subprocess.run([ROOT + "/lib/hq-hook"], env=env, text=True, input=json.dumps(
            {"session_id": os.path.basename(log)[:-6], "hook_event_name": "Stop"}))


def story(d):
    d.say("Every Claude session you have open, and every project, on one screen.", 4.5)
    d.say("Yellow needs you, green is working. Below, the last thing you said and Claude's answer.", 2.5)
    d.press("Down", label="↓", secs=1.0)
    d.press("Down", label="↓", secs=1.0)
    d.press("Up", label="↑", secs=0.3)
    d.press("Up", label="↑", secs=0.5)
    d.say("Pin the projects you live in with *. They stay at the top.", 1)
    d.down_to("billing-api")
    d.press("-l", "*", label="*", secs=1.2)
    d.down_to("tide-clock")
    d.press("-l", "*", label="*", secs=1.5)
    d.up_to("billing-api")
    d.say("The second line: how much context is left, the branch, and what's waiting there.", 4.5)
    d.still = d.look()
    d.say("Two accounts, kept apart: everything in the work folder runs on the work login.", 3.5)

    d.say("Enter opens a session right there. Answer it…")
    d.press("Enter", label="enter")
    d.wait("idempotency key")
    rest(1.2)
    d.type("Yes, add an idempotency key and use the event id for it")
    d.press("Enter", label="enter", secs=1.4)
    d.say("…and leave. Claude keeps working in the background, and the list comes back.", 0.8)
    d.press("C-z", label="ctrl-z")
    d.wait("claude ›")
    rest(3)

    d.say("A new idea? Type a name, and ctrl-p starts a scratchpad for it.")
    rest(0.8)
    d.type("plant watering", 0.07)
    d.press("C-p", label="ctrl-p")
    d.wait("❯")
    rest(1)
    d.type("Write a script that tells me which plants need watering, using the forecast")
    d.press("Enter", label="enter")
    d.wait("rain is due")
    rest(3)
    d.press("C-z", label="ctrl-z")
    d.wait("claude ›")
    rest(0.5)
    d.say("Worth keeping? An orange + marks a scratchpad. ctrl-o promotes it to a real project.")
    d.down_to("plant-watering")
    rest(1.2)
    d.press("C-o", label="ctrl-o")
    d.wait("Project name")
    rest(0.8)
    d.type("plant-pal", 0.08)
    d.press("Enter", label="enter")
    d.wait("Put plant-pal in")
    rest(1.5)
    d.press("Enter", label="enter")
    d.wait("rain is due")
    d.say("It now lives in ~/code/apps as a git repo, and the same conversation carries on.", 2.5)
    d.type("Send me that list as a reminder every morning")
    d.press("Enter", label="enter")
    d.wait("only on days when")
    rest(1.5)

    d.say("Need a shell? prefix T opens one beside the session. It hides and comes back with it.")
    d.press("C-b", "T", label="prefix T")
    d.wait("plant-pal $")
    rest(0.8)
    d.type("git status --short", 0.06)
    d.press("Enter", label="enter", secs=2)

    d.finish_recipe()
    d.say("Another session needs you: its name appears in the status bar.", 3.8)
    d.say("prefix A opens it on top of what you're doing. Or click the name.")
    d.press("C-b", "A", label="prefix A")
    d.wait("part of a word")
    rest(1.8)
    d.type("Yes, partial words too")
    d.press("Enter", label="enter")
    d.wait("tomato soup")
    rest(1.5)
    d.say("ctrl-z closes it, and you are back where you were.")
    d.press("C-z", label="ctrl-z", secs=2.2)
    d.t(d.inner, "select-pane", "-t", "=hq:control.{top-left}")
    d.press("C-z", label="ctrl-z")
    d.wait("claude ›")

    d.say("ctrl-s searches everything you and Claude ever said, in any project.")
    rest(1.5)
    d.press("C-s", label="ctrl-s")
    d.wait("search ›")
    rest(0.5)
    d.type("gpx elevation", 0.09)
    rest(2.6)
    d.say("Enter reopens that conversation where you left it.")
    d.press("Enter", label="enter")
    d.wait("reads it in again")
    rest(2.8)
    d.press("C-z", label="ctrl-z")
    d.wait("claude ›")
    d.say("Merged branches left behind? One line at the top of the list clears them.")
    rest(1)
    d.type("tidy up", 0.09)
    d.press("Enter", label="enter")
    d.wait("tidy ›")
    rest(2.5)
    d.press("Enter", label="enter")
    d.wait("Done")
    rest(1.5)
    d.press("Enter", label="enter")
    d.wait("claude ›")
    d.say("hq: a control center for Claude Code, in tmux.   github.com/regionativo/claude-hq", 5)


# --- pictures -----------------------------------------------------------------

BG, INK, PAD, SIZE, BAND = "#1d2021", "#d4be98", 18, 20, 104


def fonts():
    from PIL import ImageFont
    regular = os.environ.get("FONT") or next(iter(
        glob.glob(os.path.expanduser("~/Library/Fonts/JetBrainsMono*-Regular.ttf")) +
        glob.glob("/usr/share/fonts/**/DejaVuSansMono.ttf", recursive=True) + ["/System/Library/Fonts/Menlo.ttc"]))
    bold = regular.replace("-Regular", "-Bold")
    return [ImageFont.truetype(f, s) for f, s in ((regular, SIZE), (bold if os.path.exists(bold) else regular, SIZE), (regular, 23), (bold if os.path.exists(bold) else regular, 20))]


def cells(screen):
    """Rows of (character, colour, background, bold)."""
    basic = ["#1d2021", "#ea6962", "#a9b665", "#d8a657", "#7daea3", "#d3869b", "#89b482", "#d4be98"]

    def indexed(n):
        if n < 16:
            return "#928374" if n == 8 else basic[n % 8]
        if n > 231:
            return "#%02x%02x%02x" % ((8 + (n - 232) * 10,) * 3)
        n -= 16
        return "#%02x%02x%02x" % tuple(0 if v == 0 else 55 + v * 40 for v in (n // 36, n // 6 % 6, n % 6))

    fg, bg, bold, rev = None, None, False, False
    for line in screen.split("\n")[:ROWS]:
        row = []
        for part in re.split(r"(\x1b\[[\d;:]*m|\x0e|\x0f)", line):
            if part.startswith("\x1b["):
                c = [int(x or 0) for x in re.split("[;:]", part[2:-1])]
                while c:
                    n = c.pop(0)
                    if n == 0: fg, bg, bold, rev = None, None, False, False
                    elif n == 1: bold = True
                    elif n == 22: bold = False
                    elif n in (7, 27): rev = n == 7
                    elif n in (39, 49): fg, bg = (None, bg) if n == 39 else (fg, None)
                    elif 30 <= n < 38: fg = basic[n - 30]
                    elif 40 <= n < 48: bg = basic[n - 40]
                    elif 90 <= n < 98: fg = indexed(n - 82)
                    elif n in (38, 48):
                        if c.pop(0) == 2: v = "#%02x%02x%02x" % tuple(c[:3]); del c[:3]
                        else: v = indexed(c.pop(0))
                        if n == 38: fg = v
                        else: bg = v
            else:
                f, b = fg or INK, bg or BG
                row += [(ch, b if rev else f, f if rev else b, bold) for ch in part if ch >= " "]
        yield row


def draw(shot, odd=()):
    from PIL import Image, ImageDraw
    screen, head, caption, key = shot
    plain, strong, cap, chip = fonts()
    other = spare()
    cw, ch = round(plain.getlength("M")), round(SIZE * 1.32)
    width, height = COLS * cw + 2 * PAD, ROWS * ch + 2 * PAD + BAND
    im = Image.new("RGB", (width, height), BG)
    d = ImageDraw.Draw(im)
    for y, row in enumerate(cells(screen)):
        for x, (c, f, b, bold) in enumerate(row[:COLS]):
            at = (PAD + x * cw, PAD + y * ch)
            if b != BG:
                d.rectangle((*at, at[0] + cw - 1, at[1] + ch - 1), fill=b)
            mid = (at[0] + cw // 2, at[1] + ch // 2)
            if c == "─": d.line((at[0], mid[1], at[0] + cw, mid[1]), fill=f, width=1)
            elif c == "│": d.line((mid[0], at[1], mid[0], at[1] + ch), fill=f, width=1)
            elif c == "└": d.line((mid[0], at[1], mid[0], mid[1], at[0] + cw, mid[1]), fill=f, width=1)
            elif c != " ": d.text((at[0], at[1] + ch // 2), c, font=other if c in odd else strong if bold else plain, fill=f, anchor="lm")
    cx, cy, flag = map(int, head.split())
    if flag:
        d.rectangle((PAD + cx * cw, PAD + cy * ch + 2, PAD + cx * cw + 2, PAD + (cy + 1) * ch - 3), fill="#e78a4e")
    top = height - BAND
    d.rectangle((0, top, width, height), fill="#32302f")
    d.rectangle((0, top, 5, height), fill="#e78a4e")
    room = width - 2 * PAD - 190
    lines, line = [], ""
    for w in caption.split(" "):
        if line and cap.getlength(line + " " + w) > room:
            lines.append(line)
            line = w
        else:
            line = (line + " " + w).strip() if w else line + " "
    lines.append(line)
    for i, l in enumerate(lines):
        d.text((PAD + 12, top + BAND / 2 + (i - (len(lines) - 1) / 2) * 34), l, font=cap, fill="#fbf1c7", anchor="lm")
    if key:
        w = chip.getlength(key) + 32
        d.rounded_rectangle((width - PAD - w, top + 30, width - PAD, top + BAND - 30), 8, fill="#e78a4e")
        d.text((width - PAD - w / 2, top + BAND / 2), key, font=chip, fill="#1d2021", anchor="mm")
    return im


def picture(screen, out):
    """One screen as an SVG, for the README."""
    from html import escape
    cw, ch, bar = 8.4, 19, 34
    width, height = round(COLS * cw + 36), ROWS * ch + bar + 16
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="%d" height="%d" font-family="ui-monospace,SFMono-Regular,'
           'Menlo,Consolas,monospace" font-size="14"><rect width="%d" height="%d" rx="10" fill="%s"/>' % (width, height, width, height, width, height, BG)]
    svg += ['<circle cx="%d" cy="17" r="6" fill="%s"/>' % c for c in ((20, "#ea6962"), (40, "#d8a657"), (60, "#a9b665"))]
    for y, row in enumerate(cells(screen)):
        x, top = 0, bar + y * ch
        while x < len(row):
            c, f, b, bold = row[x]
            n = next((i for i in range(x, len(row)) if row[i][1:] != (f, b, bold)), len(row))
            text = "".join(r[0] for r in row[x:n])
            if b != BG:
                svg.append('<rect x="%.1f" y="%d" width="%.1f" height="%d" fill="%s"/>' % (18 + x * cw, top, (n - x) * cw, ch, b))
            if text.strip():
                svg.append('<text x="%.1f" y="%d" fill="%s" textLength="%.1f"%s xml:space="preserve">%s</text>' % (
                    18 + x * cw, top + 14, f, (n - x) * cw, ' font-weight="700"' if bold else "", escape(text)))
            x = n
    with open(out, "w") as f:
        f.write("".join(svg) + "</svg>\n")


def spare():
    """A second font, for the few signs the first may lack."""
    from PIL import ImageFont
    for f in ["/System/Library/Fonts/Menlo.ttc"] + glob.glob("/usr/share/fonts/**/DejaVuSans.ttf", recursive=True):
        if os.path.exists(f):
            return ImageFont.truetype(f, SIZE)
    return fonts()[0]


def missing(frames, font):
    from fontTools.ttLib import TTFont
    have = TTFont(font.path, fontNumber=0).getBestCmap()
    used = {c for _, s in frames if s for c in re.sub(r"\x1b\[[\d;:]*m", "", s[0] + s[2] + s[3]) if c > " "}
    return sorted(c for c in used if ord(c) not in have)


def render(frames, out):
    from PIL import Image
    odd = missing(frames, fonts()[0])
    gone = set(odd) & set(missing(frames, spare()))
    if gone:
        print("not in either font:", " ".join(sorted(gone)))
    shots = [(s, round((frames[i + 1][0] - t) / SPEED * 100) * 10) for i, (t, s) in enumerate(frames[:-1])]
    shots = [(s, max(20, ms)) for s, ms in shots]
    with ProcessPoolExecutor() as pool:
        ims = list(pool.map(draw, [s for s, _ in shots], [odd] * len(shots), chunksize=8))
    # One palette for the whole film: every colour on the screens, then the commonest in-between shades.
    exact = {c for shot, _ in shots for row in cells(shot[0]) for _, f, b, _ in row for c in (f, b)}
    colours = [tuple(int(c[i:i + 2], 16) for i in (1, 3, 5)) for c in sorted(exact | {"#32302f", "#e78a4e", "#fbf1c7"})]
    shades = Counter()
    for im in ims[::max(1, len(ims) // 24)]:
        shades.update({c: n for n, c in im.getcolors(1 << 24)})
    colours += [c for c, _ in shades.most_common() if c not in set(colours)][:256 - len(colours)]
    palette = Image.new("P", (1, 1))
    palette.putpalette([v for c in colours for v in c])
    ims = [im.quantize(palette=palette, dither=Image.Dither.NONE) for im in ims]
    ims[0].save(out, save_all=True, append_images=ims[1:], duration=[ms for _, ms in shots], loop=0, optimize=False)
    print("%s: %d frames, %.0f s, %.1f MB" % (out, len(ims), sum(ms for _, ms in shots) / 1000, os.path.getsize(out) / 1e6))


if __name__ == "__main__":
    home = os.path.realpath(tempfile.mkdtemp(prefix="hqdemo"))
    d = Demo(build(home))
    try:
        d.start()
        story(d)
    finally:
        d.stop()
        shutil.rmtree(home, ignore_errors=True)
    if os.environ.get("FRAMES"):
        json.dump(d.frames, open(os.environ["FRAMES"], "w"))
    render(d.frames, OUT)
    picture(d.still, os.path.join(os.path.dirname(os.path.abspath(OUT)), "index.svg"))
