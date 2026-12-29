#!/usr/bin/env bash
# shellcheck disable=SC2016,SC2034  # ok() evaluates its condition later
# hq's tests: a throwaway home, a fake Claude and a tmux server of their own.
set -uo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOME="$(cd "$(mktemp -d)" && pwd -P)"; export HOME
sock="hqtest$$"
trap 'command tmux -L "$sock" kill-server 2>/dev/null; rm -rf "$HOME"' EXIT
unset TMUX TMUX_PANE CLAUDE_CONFIG_DIR XDG_CONFIG_HOME XDG_CACHE_HOME XDG_STATE_HOME
# Inside an hq session these point at your real folders.
for v in "${!HQ_@}"; do unset "$v"; done
export CLAUDE_BIN="$root/test/fake-claude" HQ_STATE="$HOME/.local/state/hq"
hq="$root/bin/hq" fail=0
t() { command tmux -L "$sock" "$@"; }
plain() { sed $'s/\033\\[[0-9;]*m//g'; }
ok() { if eval "$2"; then echo "ok    $1"; else echo "FAIL  $1"; fail=1; fi; }
until_ok() { for _ in $(seq 1 50); do eval "$1" && return 0; sleep 0.2; done; return 1; }

mkdir -p "$HOME/.config/hq" "$HOME/.claude" "$HOME/.claude-work" "$HOME/code/apps/zebra" "$HOME/code/work/acme" "$HOME/code/node_modules/nope" "$HOME/code/scratch" "$HOME/desk"
for d in apps/zebra work/acme node_modules/nope; do git -C "$HOME/code/$d" init -q; done
cat > "$HOME/.config/hq/config" <<C
account me ~/.claude "#7daea3"
account work ~/.claude-work "#d8a657" ~/code/work
HQ_PROMOTE=(apps)
HQ_NOTIFY=off
HQ_HOME=~/desk
HQ_HOME_NAME=lobby
HQ_NOTES=~/notes.json
HQ_GH=~/gh
C
cat > "$HOME/gh" <<'G'
#!/bin/sh
echo '{"data":{"viewer":{"pullRequests":{"nodes":[{"number":7,"state":"OPEN","isDraft":true,"headRefName":"open","repository":{"nameWithOwner":"Me/Zebra"}}]}}}}'
G
chmod +x "$HOME/gh"
echo '{"~/code/apps/zebra": {"status": "active", "description": "Stripes."}, "~/code/node_modules/nope": {"status": "active"}}' > "$HOME/notes.json"

# accounts
ok "a folder picks its account"          '[[ $("$hq" account ~/code/work/acme) == work && $("$hq" account ~/code/workshop) == me ]]'

lib() { HQ_ACCOUNTS=$'me\t'"$HOME/.claude"$'\t#7daea3\t'"$HOME/code/scratch"$'\t'"$HOME/code" python3 -I "$root/lib/hqlib.py" "$@"; }

# the list
"$hq" _refresh x | plain | tr "\037" "@" > "$HOME/list"
ok "repos are listed on their account"   'grep -q "^new	me	$HOME/code/apps/zebra	.*zebra" "$HOME/list" && grep -q "^new	work	$HOME/code/work/acme	" "$HOME/list"'
ok "the home folder is findable by name"  'grep -q "^new	me	$HOME/desk	.*lobby" "$HOME/list"'
ok "ignored folders are not"             '! grep -q nope "$HOME/list"'

# sessions need a tmux server; run hq inside it
t -f /dev/null new-session -d -s t -x 150 -y 45 "bash --norc"
TMUX="$(t display-message -p '#{socket_path},#{pid},0')"; export TMUX
"$hq" scratch my idea >/dev/null 2>&1
dir=$(ls -d "$HOME"/code/scratch/*-my-idea)
read -r id sid < <("$hq" badge; python3 -c 'import json,sys; r=json.load(open(sys.argv[1]))[0]; print(r["id"], r["sessionId"])' "$HOME/.claude/fake-agents.json")
ok "a scratchpad gets a folder and a session" '[[ -d $dir && -n $id ]]'
ok "it opens in the control pane"        'until_ok "t capture-pane -p -t hq:control | grep -qE \"attached $id|claude ›\""'
# The fake session ends at once; let hq finish marking it as seen.
until_ok "t capture-pane -p -t hq:control | grep -q 'claude ›'"; sleep 1

"$hq" new ~/desk >/dev/null 2>&1
ok "its sessions get that name"          'grep -q "\"name\": \"lobby\"" ~/.claude/fake-agents.json'
until_ok "t capture-pane -p -t hq:control | grep -q 'claude ›'"; sleep 1

# a session you only opened is not waiting on you; one that asked something is
talk=$(ls "$HOME"/.claude/projects/*/"$sid.jsonl")
row() { "$hq" _refresh x | plain | grep "^attach	me	$id	"; }
ok "every row names its account"         '[[ $(row) == *"	 me   "* ]] && grep -q "	 work  · " "$HOME/list"'
ok "a scratchpad's session is marked"    '[[ $(row) == *"○ + my-idea "* ]] && "$hq" _refresh x | plain | grep -q "○   lobby "'
ok "an unused session is not waiting"    '[[ $(row) == *"○ "* ]] && grep -q "2 not started" ~/.cache/hq/label && ! grep -q "needs* you" ~/.cache/hq/label'
echo '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash"}]}}' > "$talk"
ok "one stopped at its first tool call is" '[[ $(row) == *"● "* ]]'
echo '{"type":"assistant","message":{"content":[{"type":"text","text":"Which one?\n```\nls\n```"}]}}' > "$talk"
ok "and so is one that asked something"  '[[ $(row) == *"● "* ]] && grep -q "1 needs you" ~/.cache/hq/label'
: > "$talk"

# hooks
hook() { echo "{\"session_id\":\"$sid\",\"hook_event_name\":\"$1\",\"message\":\"${2:-}\"}" | "$root/lib/hq-hook"; }
count() { t show-options -gqv @hq_count; }
hook UserPromptSubmit; hook Stop
ok "a finished turn shows in the badge"  'until_ok "[[ \$(count) == 1 ]]" && [[ $(t show-options -gqv @hq_waiting) == *"my-idea"* ]]'
hook Notification "Claude needs your permission to use Bash"
ok "a permission prompt is marked"       'until_ok "[[ \$(t show-options -gqv @hq_waiting) == *!* ]]"'
status() { "$hq" status | python3 -c 'import json,sys; d=json.load(sys.stdin); s=[x for x in d["sessions"] if x["sessionId"]==sys.argv[1]][0]; print(s["state"], s["needsYou"], d["permission"], d["waiting"], d["working"])' "$sid"; }
ok "status says it needs you, by kind"   '[[ $(status) == "permission True 1 0 0" ]]'
echo '{"type":"assistant","message":{"content":[{"type":"text","text":"Delete the old branch?"}]}}' > "$talk"
ok "status says what it last said"       '[[ $("$hq" status | python3 -c "import json,sys; print([x for x in json.load(sys.stdin)[\"sessions\"] if x[\"sessionId\"]==sys.argv[1]][0][\"line\"])" "$sid") == "Delete the old branch?" ]]'
: > "$talk"
"$hq" seen "$id" >/dev/null
ok "and not once you have looked"        '[[ $(status) == "permission False 0 0 0" ]]'
hook PostToolUse
ok "status counts a working session"     '[[ $(status) == "working False 0 0 1" ]]'
hook Notification "Claude needs your permission"
ok "a second prompt is announced again"  'until_ok "[[ \$(count) == 1 ]]"'
hook PostToolUseFailure
ok "a tool that failed clears it too"    'until_ok "[[ -z \$(count) ]]"'
hook Notification "Claude needs your permission"; until_ok '[[ $(count) == 1 ]]'
busy() { python3 -c 'import json,sys; p,s,v=sys.argv[1:]; r=json.load(open(p)); [x.update(status=v) for x in r if x["sessionId"]==s]; json.dump(r,open(p,"w"))' "$HOME/.claude/fake-agents.json" "$sid" "$1"; }
busy busy; "$hq" badge
ok "approved, it is working, not asking"  '[[ -z $(count) && $(status) == "working False 0 0 1" ]]'
busy waiting; "$hq" badge
ok "still asking, it stays"              '[[ $(count) == 1 && $(status) == "permission True 1 0 0" ]]'
busy idle; hook PostToolUse
ok "carrying on clears it"               'until_ok "[[ -z \$(count) ]]"'
echo '{"model": "opus", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}' > "$HOME/.claude/settings.json"
cp "$HOME/.claude/settings.json" "$HOME/before.json"
"$hq" hooks install >/dev/null; "$hq" hooks install >/dev/null
ok "hooks install once, next to yours"   '[[ $(grep -c hq-hook ~/.claude/settings.json) == 6 ]] && grep -q mine ~/.claude/settings.json'
"$hq" hooks remove >/dev/null
ok "and come out cleanly"                'python3 -c "import json,sys; a,b=(json.load(open(p)) for p in sys.argv[1:]); sys.exit(a!=b)" ~/before.json ~/.claude/settings.json'

# shells beside a session: two sessions, the fake Claude staying open until killed
t set-environment -g FAKE_ATTACH 100; export FAKE_ATTACH=100
"$hq" new ~/desk >/dev/null 2>&1; "$hq" new ~/code/scratch >/dev/null 2>&1
read -r one two < <(python3 -c 'import json,sys; print(*[r["id"] for r in json.load(open(sys.argv[1]))[-2:]])' "$HOME/.claude/fake-agents.json")
w=hq:control
shown() { t list-panes -t $w -F '#{pane_id}' | tr '\n' ' '; }
places() { t list-panes -t $w -F '#{pane_id} #{pane_left},#{pane_top} #{pane_width}x#{pane_height}'; }
away() { t list-panes -s -t =hq-shells -F '#{window_name} #{pane_id}' 2>/dev/null; }
main=$(t list-panes -t $w -f '#{@hq_main}' -F '#{pane_id}')
show() { t set-option -p -t "$main" -u @hq_sid; t respawn-pane -k -c "$HOME/desk" -t "$main" "$hq" home attach me "$1" x; until_ok "[[ \$(t show-options -p -t $main -qv @hq_sid) == $1 ]]"; }
show "$one"
"$hq" shell "$main"
first=$(t list-panes -t $w -F '#{pane_id}' | tail -1)
ok "the shell key opens one in the session's folder" '[[ $first != "$main" && $(t display-message -p -t "$first" "#{pane_current_path}") == "$HOME/desk" ]]'
above=$(t split-window -b -h -l 40 -t "$main" -P -F '#{pane_id}' "sleep 300")
before=$(shown) layout=$(places)
show "$two"
ok "another session hides them, still running" '[[ $(shown) == "$main " && $(away | grep -c "^$one ") == 2 && $(t display-message -p -t "$above" "#{pane_dead}") == 0 ]]'
ok "the INDEX says what runs there"     '"$hq" _refresh x | plain | grep "^attach	me	$one	" | grep -q "\$ sleep"'
show "$one"
ok "coming back restores them as they were" '[[ $(shown) == "$before" && $(places) == "$layout" ]]'
ok "and leaves nothing behind"           '! t has-session -t =hq-shells 2>/dev/null'
t respawn-pane -k -t "$main" "$hq" home
ok "the INDEX has the window to itself" 'until_ok "[[ \"\$(shown)\" == \"$main \" ]]"'
show "$one"
ok "and they return from there too"      '[[ $(shown) == "$before" ]]'
"$hq" shell "$main"; show "$two"; show "$one"
ok "hidden with the key, they stay hidden" '[[ $(shown) == "$main " ]]'
"$hq" shell "$main"
ok "until you ask for them"              '[[ $(shown) == "$before" ]]'
show "$two"; until_ok "! pgrep -P $(t display-message -p -t "$first" '#{pane_pid}') >/dev/null"
"$hq" stop me "$one"
ok "stopping closes the idle shell, not the busy one" '[[ $(away) == "$one $above" ]]'
# a session Claude finished, then ended the process of
over() { python3 - "$HOME/.claude/fake-agents.json" "$two" "$1" <<'P'
import json, os, sys, time
db, ident, days = sys.argv[1:]
rows = json.load(open(db))
for r in rows:
    if r["id"] == ident:
        r.pop("pid", None); r["state"] = "done"; r["startedAt"] = (time.time() - float(days) * 86400) * 1000
        log = "%s/.claude/projects/%s/%s.jsonl" % (os.environ["HOME"], "".join(c if c.isalnum() else "-" for c in r["cwd"]), r["sessionId"])
        for f in (log, "%s/%s.opened" % (os.environ["HQ_STATE"], ident)):
            os.utime(f, (r["startedAt"] / 1000,) * 2)
json.dump(rows, open(db, "w"))
P
"$hq" _refresh > "$HOME/short"; "$hq" _refresh x > "$HOME/all"; }
over 1
ok "a finished session stays listed"     'grep -q "^attach	me	$two	" "$HOME/short"'
over 9
ok "an old one only when you search"     '! grep -q "^attach	me	$two	" "$HOME/short" && grep -q "^attach	me	$two	" "$HOME/all"'
listed() { "$hq" _refresh x | grep -q "^attach	me	$two	"; }
"$hq" stop me "$two"; touch -t 202001010000 "$HQ_STATE/$two.stopped"; "$hq" badge
ok "stopped by you, a finished one goes"  '! listed && ! "$hq" status | grep -q "\"$two\""'
show "$two"
ok "and opening it brings it back"       'listed'

# /exit in a session stops it; Claude itself only goes back to its agent view
stopped() { [[ -e $HQ_STATE/$1.stopped ]] && python3 -c 'import json,sys; sys.exit(any(r["id"]==sys.argv[2] and r.get("pid") for r in json.load(open(sys.argv[1]))))' "$HOME/.claude/fake-agents.json" "$1"; }
log_of() { ls "$HOME"/.claude/projects/*/"$(python3 -c 'import json,sys; print(*[r["sessionId"] for r in json.load(open(sys.argv[1])) if r["id"]==sys.argv[2]])' "$HOME/.claude/fake-agents.json" "$1").jsonl"; }
now() { date -u +%FT%T.000Z; }
sleep 1; echo '{"type":"user","message":{"role":"user","content":[{"type":"tool_result","content":"<command-name>/exit</command-name>"}]},"timestamp":"'"$(now)"'"}' >> "$(log_of "$two")"
sleep 3
ok "a tool's output that mentions /exit is not one" '[[ $(t show-options -p -t $main -qv @hq_sid) == "$two" ]]'
# Claude turns the attach into its agent view before it has written /exit down
client() { ps -A -o pid=,args= | awk -v id="$1" '$NF == id && $(NF-1) == "attach" {print $1}'; }
pid=$(client "$two"); kill -USR1 "$pid"
until_ok "ps -o args= -p $pid | grep -q 'agents\$'"
echo '{"type":"user","message":{"content":"<command-name>/exit</command-name>"},"timestamp":"'"$(now)"'"}' >> "$(log_of "$two")"
ok "/exit leaves the session and stops it" 'until_ok "[[ -z \$(t show-options -p -t $main -qv @hq_sid) ]]" && stopped "$two"'
ok "even from Claude's agent view"       '! ps -p $pid >/dev/null'
mkdir "$HOME/stopper"; "$hq" new ~/stopper >/dev/null 2>&1
st=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[-1]["id"])' "$HOME/.claude/fake-agents.json")
until_ok "[[ \$(t show-options -p -t $main -qv @hq_sid) == $st ]]"; sleep 1
# the left arrow goes to the agent view too, and leaves the session running: hq goes back to the INDEX
pid=$(client "$st"); kill -USR1 "$pid"
ok "the arrow to Claude's agent view brings the INDEX back" 'until_ok "[[ -z \$(t show-options -p -t $main -qv @hq_sid) ]]" && ! ps -p $pid >/dev/null'
ok "and leaves the session running"      '[[ ! -e $HQ_STATE/$st.stopped ]] && "$hq" status | grep -q "\"$st\""'
# Claude's /stop leaves no record in the conversation: only the attach going to the agent view, and the session's process ending
show "$st"; until_ok "[[ -n \$(client $st) ]]"; sleep 1
pid=$(client "$st"); kill -USR1 "$pid"; until_ok "ps -o args= -p $pid | grep -q 'agents\$'"
python3 - "$HOME/.claude/fake-agents.json" "$st" <<'J'
import json, sys
rows = json.load(open(sys.argv[1]))
for r in rows:
    if r["id"] == sys.argv[2]:
        r.pop("pid", None); r["state"] = "done"
json.dump(rows, open(sys.argv[1], "w"))
J
ok "so does Claude's own /stop"          'until_ok "[[ -z \$(t show-options -p -t $main -qv @hq_sid) ]]" && [[ -e $HQ_STATE/$st.stopped ]]'
# and when the attach ends on its own after /stop, before the watcher has seen the agent view
show "$st"; until_ok "[[ -n \$(client $st) ]]"; sleep 3
python3 - "$HOME/.claude/fake-agents.json" "$st" <<'J'
import json, sys
rows = json.load(open(sys.argv[1]))
for r in rows:
    if r["id"] == sys.argv[2]:
        r.pop("pid", None)
json.dump(rows, open(sys.argv[1], "w"))
J
kill "$(client "$st")"
ok "a session gone when you leave it was stopped by you" 'until_ok "[[ -z \$(t show-options -p -t $main -qv @hq_sid) ]]" && until_ok "[[ -e $HQ_STATE/$st.stopped ]]"'
until_ok "t capture-pane -p -t $main | grep -q 'claude ›'"
mkdir "$HOME/spot"; "$hq" new ~/spot >/dev/null 2>&1
spot=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[-1]["id"])' "$HOME/.claude/fake-agents.json")
until_ok "[[ \$(t show-options -p -t $main -qv @hq_sid) == $spot ]]"; sleep 1
echo '{"type":"user","message":{"content":"paint the fence"}}' >> "$(log_of "$spot")"
"$hq" end "$main"
ok "so does the stop key"                'until_ok "[[ -z \$(t show-options -p -t $main -qv @hq_sid) ]]" && stopped "$spot"'
# after /clear Claude still lists the conversation from before it
spotlog=$(log_of "$spot"); cleared="$(dirname "$spotlog")/$(python3 -c 'import uuid; print(uuid.uuid4())').jsonl"
printf '{"type":"derived-from","v":1,"sessions":[{"type":"claude_code_session","id":"%s","via":"clear"}]}\n' "$(basename "$spotlog" .jsonl)" > "$cleared"
until_ok "t capture-pane -p -t $main | grep -q 'claude ›'"; sleep 1
t send-keys -t "$main" -l "$HOME/spot"; sleep 1; t send-keys -t "$main" Enter
ok "enter on its folder starts a new one, and asks nothing" 'until_ok "[[ -n \$(t show-options -p -t $main -qv @hq_sid) && \$(t show-options -p -t $main -qv @hq_sid) != $spot ]]" && [[ $(grep -o "\"cwd\": \"$HOME/spot\"" ~/.claude/fake-agents.json | wc -l) -eq 2 ]]'
"$hq" end "$main"; until_ok "[[ -z \$(t show-options -p -t $main -qv @hq_sid) ]]"

# hq updated under a running INDEX (git pull, brew upgrade): back from a session, it restarts on the new code
mkdir "$HOME/hqcopy"; cp -R "$root/bin" "$root/lib" "$HOME/hqcopy/"
t set-option -p -t "$main" -u @hq_sid
t respawn-pane -k -t "$main" env FAKE_ATTACH=3 "$HOME/hqcopy/bin/hq" home attach me "$spot" x
args() { ps -o args= -p "$(t display-message -p -t "$main" '#{pane_pid}')" 2>/dev/null; }
until_ok "[[ \$(t show-options -p -t $main -qv @hq_sid) == $spot ]]"; echo '# updated' >> "$HOME/hqcopy/bin/hq"
ok "an updated hq restarts in the control pane" 'until_ok "[[ \$(args) == *hqcopy/bin/hq\ home ]]" && until_ok "t capture-pane -p -t $main | grep -q \"claude ›\""'
# a pinned folder whose last-used session you stopped: enter starts a new one, not an older open one
"$hq" new ~/spot >/dev/null 2>&1
older=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[-1]["id"])' "$HOME/.claude/fake-agents.json")
"$hq" stop me "$spot"; sleep 1; touch "$cleared"; "$hq" pin ~/spot >/dev/null
pinrow() { "$hq" _refresh | plain | grep "^\(new\|attach\)	me	" | grep -m1 "spot"; }
ok "a pinned folder you stopped last is the folder" '[[ $(pinrow) == "new	me	$HOME/spot	"* && $(pinrow) != *stopped* ]]'
ok "and the older open one still has its row" '"$hq" _refresh x | grep -q "^attach	me	$older	"'
# one Claude ended itself, which it calls "stopped" too, is still the one you were in
python3 - "$HOME/.claude/fake-agents.json" "$older" <<'J'
import json, sys
rows = json.load(open(sys.argv[1]))
for r in rows:
    if r["id"] == sys.argv[2]:
        r.pop("pid", None); r["state"] = "stopped"
json.dump(rows, open(sys.argv[1], "w"))
J
sleep 1; touch "$HQ_STATE/$older.opened"
ok "a session Claude ended itself is still the pinned one" '[[ $(pinrow) == "attach	me	$older	"* ]]'
"$hq" pin ~/spot >/dev/null   # unpinned again, for the pin tests below
t kill-pane -t "$above"; t set-environment -gu FAKE_ATTACH; unset FAKE_ATTACH

# opened from the INDEX, in place, the pane's folder has to follow
"$hq" new ~/desk >/dev/null 2>&1
until_ok "t capture-pane -p -t $main | grep -q 'claude ›'"; sleep 1
t send-keys -t "$main" -l "$HOME/code/apps"; sleep 1; t send-keys -t "$main" Enter
ok "the pane is in the session's folder" 'until_ok "[[ \$(t display-message -p -t $main \"#{pane_current_path}\") == $HOME/code/apps ]]"'
until_ok "t capture-pane -p -t $main | grep -q 'claude ›'"; sleep 1

proj="$HOME/.claude/projects"
# a session's row takes several lines on screen, and still opens
"$hq" new ~/code/apps/zebra >/dev/null 2>&1; "$hq" new ~/desk >/dev/null 2>&1
read -r many msid < <(python3 -c 'import json,sys; r=json.load(open(sys.argv[1]))[-1]; print(r["id"], r["sessionId"])' "$HOME/.claude/fake-agents.json")
printf '%s\n' '{"type":"user","message":{"content":"paint the\nwalrus"}}' '{"type":"assistant","message":{"content":[{"type":"text","text":"Which colour?"}]}}' > "$(ls "$proj"/*/"$msid.jsonl")"
state() { python3 - "$HOME/.claude/fake-agents.json" "$many" "$1" <<'P'
import json, sys
db, ident, state = sys.argv[1:]
rows = json.load(open(db))
for r in rows:
    if r["id"] == ident: r["state"] = state
json.dump(rows, open(db, "w"))
P
}
row() { "$hq" _refresh x | plain | grep "^attach	me	$many	" | tr "\037" "@"; }
log=$(ls "$proj"/*/"$msid.jsonl")
state working
ok "a working one says so"               'row | grep -qE "◐   lobby .*  now *@"'
state blocked
ok "and one that waits for you"          'row | grep -qE "● .*  now *@"'
echo '{"type":"assistant","message":{"model":"claude-opus-5-6","usage":{"input_tokens":2,"cache_read_input_tokens":40000,"cache_creation_input_tokens":1500,"output_tokens":9},"content":[{"type":"text","text":"Which colour?"}]}}' >> "$log"
echo '{"type":"assistant","isSidechain":true,"message":{"usage":{"input_tokens":900000},"content":[]}}' >> "$log"
ok "it says how much context is left"   'row | grep -q "@.*~/desk .*89% left"'
cp ~/.claude/settings.json ~/settings.was
python3 -c 'import json,os; p=os.path.expanduser("~/.claude/settings.json"); d=json.load(open(p)); d["modelSettings"]={"claude-opus-5-6":{"autoCompactWindow":100000}}; json.dump(d,open(p,"w"))'
ok "by your own /autocompact, if set"    'row | grep -q " 38% left"'
mv ~/settings.was ~/.claude/settings.json
printf '%s\n' '{"type":"user","message":{"content":"\n\n<pasted_content id=\"ab\">\npaint the\nwalrus\n</pasted_content>"}}' '{"type":"user","isCompactSummary":true,"message":{"content":"This session is being continued"}}' "$(grep Which "$log" | tail -1)" > "$HOME/pasted.jsonl"
mkdir -p "$proj/pasted"; cp "$HOME/pasted.jsonl" "$proj/pasted/pasted.jsonl"
ok "the preview has what you pasted, not Claude's summary" 'lib preview attach me x "$HOME" pasted | plain | tr "\n" " " | grep -q "you *paint the *walrus *claude *Which colour"'
rm -r "$proj/pasted"
short() { "$hq" _refresh | plain | tr "\037" "@"; }
rest() { short | grep -v -e "^scratch	" -e "^tidy	"; }   # under the new scratchpad and tidying up
# which heading a target is under, and the order of the targets
under() { short | awk -F'\t' -v id="$1" 'match($4, /(PINNED|RECENT)@/) {h = substr($4, RSTART, RLENGTH - 1)} $3 == id {print h}'; }
z="$HOME/code/apps/zebra" a="$HOME/code/work/acme"
# the column each folder's branch or context starts at, over all rows: one of each
at() { short | tr "@" "\n" | cut -f1 | grep -E "^ *~/" | awk -v w="$1" 'i = index($0, w) {print i}' | sort -u | wc -l; }
ok "they line up in a column"            '[[ $(at left) -eq 1 ]]'
ok "the branch is past the last used"    'short | tr "@" "\n" | cut -f1-4 | awk "/ zebra ─/ {i = index(\$0, \"now\") - index(\$0, \" zebra\")} /apps\/zebra  / && !j {j = match(\$0, /(main|master) *\$/) - index(\$0, \" ~\")} END {exit !(i && j >= i + 5)}"'
ok "nothing is pinned to begin with"     '[[ $(under "$z") == RECENT ]] && ! short | grep -q PINNED'
"$hq" pin "$z" >/dev/null; (cd "$HOME/desk" && "$hq" pin >/dev/null)
ok "a new scratchpad is above the pins"  '[[ $(short | head -1 | cut -f1) == scratch ]]'
ok "a pinned project goes to the top"    '[[ $(under "$z") == PINNED ]] && rest | head -2 | grep -q "	$z	"'
ok "or its latest session, if it has one" '[[ $(under "$many") == PINNED ]]'
touch -t 203001010000 "$HQ_STATE/$many.opened"
ok "the last used is first"              '[[ $(rest | head -1 | cut -f3) == "$many" ]]'
rm "$HQ_STATE/$many.opened"
"$hq" pin "$HOME/desk" >/dev/null
ok "unpinned, it is back with the rest"  '[[ $(under "$many") == RECENT ]]'
cp "$HQ_STATE/pins" "$HOME/pins"
for n in 1 2 3 4 5 6 7 8; do mkdir -p "$HOME/many/p$n"; "$hq" pin "$HOME/many/p$n" >/dev/null; done
ok "seven pins show, a search has all"   '[[ $(rest | awk -F"\t" "/RECENT@/ {exit} \$1 != \"more\"" | wc -l) -eq 7 ]] && short | grep -q "2 more pinned" && [[ $("$hq" _refresh x | grep -c "	$HOME/many/p") == 8 ]]'
cp "$HOME/pins" "$HQ_STATE/pins"
until_ok "t capture-pane -p -t $main | grep -q 'claude ›'"; sleep 1
t set-environment -g FAKE_ATTACH 100; t respawn-pane -k -t "$main" "$hq" home
until_ok "t capture-pane -p -t $main | grep -q 'claude ›'"; sleep 1
t send-keys -t "$main" -l "89%"; sleep 1
ok "where it is has a line of its own"   'until_ok "t capture-pane -p -t $main | grep -A1 \"●   lobby\" | grep -q \"~/desk .*89% left\""'
ok "the pane below has the conversation" 'until_ok "t capture-pane -p -t $main | grep -A9 \"^ *you\" | grep -q \"Which colour?\""'
t send-keys -t "$main" -l '*'; ok "* pins it"        'until_ok "grep -q /desk\$ $HQ_STATE/pins"'; sleep 1
t send-keys -t "$main" -l '*'; ok "and unpins it"    'until_ok "! grep -q /desk\$ $HQ_STATE/pins"'; sleep 1
long="a-branch-with-a-long-name"; git -C "$z" symbolic-ref HEAD refs/heads/$long; git -C "$z" commit -q --allow-empty -m x
t resize-window -t hq -x 72 -y 45; sleep 2
ok "a narrow window cuts the branch short" 'until_ok "grep -q a-branch.*… ~/.cache/hq/all && ! grep -q $long ~/.cache/hq/all"'
t resize-window -t hq -x 150 -y 45
ok "a wider one shows all of it"         'until_ok "grep -q $long ~/.cache/hq/all"'
git -C "$z" symbolic-ref HEAD refs/heads/main; git -C "$z" branch -q -D $long
t send-keys -t "$main" C-u; t send-keys -t "$main" -l "lobby another"; sleep 1
ok "@ starts one on the other account"   '! grep -qs "$HOME/desk" ~/.claude-work/fake-agents.json && t send-keys -t "$main" -l @ && until_ok "grep -qs $HOME/desk ~/.claude-work/fake-agents.json"'
t respawn-pane -k -t "$main" "$hq" home; until_ok "t capture-pane -p -t $main | grep -q 'claude ›'"; sleep 1
t send-keys -t "$main" -l "89%"; sleep 1
t send-keys -t "$main" Enter
ok "enter opens that session"            'until_ok "[[ \$(t show-options -p -t $main -qv @hq_sid) == $many ]]"'
t set-environment -gu FAKE_ATTACH

# promote, from a session that is stopped but still listed
old="$proj/$(printf %s "$dir" | sed 's/[^A-Za-z0-9]/-/g')"
echo '{"type":"user","cwd":"'"$dir"'","message":{"content":"the codeword is flibbertigibbet"}}' > "$old/$sid.jsonl"
"$hq" stop me "$id"; "$hq" pin "$dir" >/dev/null
printf 'idea\n' | "$hq" promote "$dir" >/dev/null 2>&1
new="$HOME/code/apps/idea"
ok "promote moves it and makes a repo"   '[[ -d $new/.git && ! -e $dir ]]'
ok "with its conversation, not a copy"   '[[ $(ls "$proj/$(printf %s "$new" | sed "s/[^A-Za-z0-9]/-/g")") == "$sid.jsonl" && ! -e $old ]]'
ok "a pin moves with it"                 'grep -qx "$new" "$HQ_STATE/pins" && ! grep -qx "$dir" "$HQ_STATE/pins"'
ok "and adds a note"                     'grep -q "~/code/apps/idea" ~/notes.json && python3 -m json.tool ~/notes.json >/dev/null'

# tidying up, in a repo with one branch of every kind
z="$HOME/code/apps/zebra"
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
g() { git -C "$z" "$@" >/dev/null 2>&1; }
g symbolic-ref HEAD refs/heads/main; printf '.env\nnode_modules\n' > "$z/.gitignore"; g add -A; g commit -m one
for b in squashed dirty secret held in-use old-lock open; do
  g worktree add -b "$b" "$z/.claude/worktrees/$b"
  echo "$b" > "$z/.claude/worktrees/$b/$b.txt"; git -C "$z/.claude/worktrees/$b" add -A; git -C "$z/.claude/worktrees/$b" commit -qm "$b"
  [[ $b == open ]] || { g merge --squash "$b"; g commit -m "$b (#1)"; }
done
tree="$z/.claude/worktrees"
mkdir "$tree/squashed/node_modules"; echo x > "$tree/squashed/node_modules/x"
echo more > "$tree/dirty/new.txt"; echo key > "$tree/secret/.env"
g worktree lock --reason "claude session held (pid $$ start now)" "$tree/held"
g worktree lock --reason "claude session old (pid 999999 start then)" "$tree/old-lock"
g branch fresh; g branch develop
"$hq" new "$tree/in-use" >/dev/null 2>&1
# a new session in a repo of its own can't start until trusted, so give it to one that runs
python3 - "$HOME/.claude/fake-agents.json" "$many" "$tree/in-use" <<'P'
import json, sys
rows = json.load(open(sys.argv[1]))
for r in rows:
    if r["id"] == sys.argv[2]: r["cwd"] = sys.argv[3]
json.dump(rows, open(sys.argv[1], "w"))
P
can() { lib tidy | plain | awk '$0 ~ "\"" b "\"" {f = 1} END {exit !f}' b="$1"; }
ok "a squash-merged worktree can go"     'can squashed'
ok "also with a lock nobody holds"       'can old-lock'
ok "not one with uncommitted files"      '! can dirty && lib tidy-kept | grep -q "dirty: it has uncommitted"'
ok "or a file only git ignores"          '! can secret && lib tidy-kept | grep -q "secret: git ignores .env"'
ok "or that Claude is using"             '! can held && lib tidy-kept | grep -q "held: Claude is using it"'
ok "or that a session works in"          '! can in-use && lib tidy-kept | grep -q "in-use: the session"'
ok "or with work of its own"             '! can open'
ok "nor a branch made today, or develop" '! can fresh && ! can develop'
ok "the INDEX says so in one line"       'short | grep -q "✦ .*tidy up .*2 merged worktrees"'
g commit --allow-empty -m later; g remote add origin git@github.com:me/zebra.git; g checkout --ignore-other-worktrees open
HQ_GH="$HOME/gh" lib prs
ok "the branch, ahead and behind, and its PR" '"$hq" _refresh x | plain | grep "	$z	" | grep -q "open  *↑1 ↓1 · PR #7 draft"'
g checkout main
sha=$(git -C "$z" rev-parse squashed)
t new-window -t hq: -n tidy "$hq tidy"
ok "tidy has them all marked"            'until_ok "t capture-pane -p -t hq:tidy | grep -q \"(2)\""'
t send-keys -t hq:tidy Enter; until_ok "t capture-pane -p -t hq:tidy | grep -q Done"
left() { git -C "$z" for-each-ref --format='%(refname:short)' refs/heads | sort | tr '\n' ' '; }
ok "enter clears those and no others"    '[[ $(left) == "develop dirty fresh held in-use main open secret " && ! -e $tree/squashed && ! -e $tree/old-lock && -e $tree/secret/.env && -e $tree/dirty/new.txt ]]'
t send-keys -t hq:tidy Enter
eval "$(grep " squashed " "$HQ_STATE/tidied.log" | cut -d' ' -f4-)"
ok "and the log brings a branch back"    '[[ $(git -C "$z" rev-parse squashed) == "$sha" ]]'

# a project whose last session is days old but never stopped by you: enter goes back to it
old=$(python3 -c 'import time; print(int((time.time() - 9 * 86400) * 1000))')
export HQ_AGENTS='[{"id":"0dd5e551","sessionId":"0dd5e551-0000-4000-8000-000000000000","cwd":"'"$HOME/desk"'","name":"desk","kind":"background","state":"done","startedAt":'"$old"',"acct":"me"}]'
deskrow() { "$hq" _refresh | plain | grep -m1 "^\(new\|attach\)	me	[^	]*	.*lobby"; }
ok "a project is the old session you didn't stop" '[[ $(deskrow) == "attach	me	0dd5e551	"* ]]'
touch "$HQ_STATE/0dd5e551.stopped"
ok "and, once you stop it, the project"   '[[ $(deskrow) == "new	me	$HOME/desk	"* ]]'
rm -f "$HQ_STATE/0dd5e551.stopped"; unset HQ_AGENTS

# search
lib index
ok "search finds what was said, in the moved folder" 'lib search "FLIBBERTIGIBBET codeword" | grep -q "^attach	me	$sid	.*	$new	"'
ok "every word has to match"             '[[ -z $(lib search "codeword zebra") ]]'
ok "the search data is private"          '[[ $(ls -l ~/.cache/hq/search.json) == -rw-------* ]]'
exit $fail
