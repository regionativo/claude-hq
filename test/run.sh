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
C
echo '{"~/code/apps/zebra": {"status": "active", "description": "Stripes."}, "~/code/node_modules/nope": {"status": "active"}}' > "$HOME/notes.json"

# accounts
ok "a folder picks its account"          '[[ $("$hq" account ~/code/work/acme) == work && $("$hq" account ~/code/workshop) == me ]]'

# the list
"$hq" _refresh x | plain > "$HOME/list"
ok "repos are listed on their account"   'grep -q "^new	me	$HOME/code/apps/zebra	.*Stripes" "$HOME/list" && grep -q "^new	work	$HOME/code/work/acme	" "$HOME/list"'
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
ok "every row names its account"         '[[ $(row) == *"	 me   "* ]] && grep -q "	 work  ◦ " "$HOME/list"'
ok "a scratchpad's session is marked"    '[[ $(row) == *"○ + my-idea "* ]] && "$hq" _refresh x | plain | grep -q "○   lobby "'
ok "an unused session is not waiting"    '[[ $(row) == *"○ "*"nothing asked yet"* ]] && grep -q "2 not started" ~/.cache/hq/label && ! grep -q waiting ~/.cache/hq/label'
echo '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash"}]}}' > "$talk"
ok "one stopped at its first tool call is" '[[ $(row) == *"● "* ]]'
echo '{"type":"assistant","message":{"content":[{"type":"text","text":"Which one?\n```\nls\n```"}]}}' > "$talk"
ok "and so is one that asked something"  '[[ $(row) == *"● "*"Which one?"* ]] && grep -q "1 waiting" ~/.cache/hq/label'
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
        os.utime(log, (r["startedAt"] / 1000,) * 2)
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
state "done"
ok "it says what you asked"              'row | grep -q "@ *└ *“paint the walrus”" && ! row | grep -q Which'
state blocked
ok "and what Claude asks, when it waits" 'row | grep -q "@ *│ *“paint the walrus”@ *└ *? Which colour?"'
log=$(ls "$proj"/*/"$msid.jsonl"); cp "$log" "$HOME/walrus.jsonl"
printf '%s\n' '{"type":"system","subtype":"away_summary","content":"You are painting a walrus. Next, pick a colour. (turn off recaps in /config)"}' '{"type":"user","message":{"content":"yes please"}}' >> "$log"
ok "Claude's recap says it better"       'row | grep -q "└ *You are painting a walrus\.	"'
echo '{"type":"user","message":{"content":"now forget the walrus and paint a very small teapot"}}' >> "$log"
ok "until you ask for something else"    'row | grep -q "“now forget the walrus and paint a very small teapot”"'
cp "$HOME/walrus.jsonl" "$log"
until_ok "t capture-pane -p -t $main | grep -q 'claude ›'"; sleep 1
t set-environment -g FAKE_ATTACH 100; t respawn-pane -k -t "$main" "$hq" home
until_ok "t capture-pane -p -t $main | grep -q 'claude ›'"; sleep 1; t send-keys -t "$main" -l walrus; sleep 1
ok "each on a line of its own"           'until_ok "t capture-pane -p -t $main | grep -A1 \"“paint the walrus”\" | grep -q \"? Which colour?\""'
t send-keys -t "$main" Enter
ok "enter opens that session"            'until_ok "[[ \$(t show-options -p -t $main -qv @hq_sid) == $many ]]"'
t set-environment -gu FAKE_ATTACH

# promote, from a session that is stopped but still listed
old="$proj/$(printf %s "$dir" | sed 's/[^A-Za-z0-9]/-/g')"
echo '{"type":"user","cwd":"'"$dir"'","message":{"content":"the codeword is flibbertigibbet"}}' > "$old/$sid.jsonl"
"$hq" stop me "$id"
printf 'idea\n' | "$hq" promote "$dir" >/dev/null 2>&1
new="$HOME/code/apps/idea"
ok "promote moves it and makes a repo"   '[[ -d $new/.git && ! -e $dir ]]'
ok "with its conversation, not a copy"   '[[ $(ls "$proj/$(printf %s "$new" | sed "s/[^A-Za-z0-9]/-/g")") == "$sid.jsonl" && ! -e $old ]]'
ok "and adds a note"                     'grep -q "~/code/apps/idea" ~/notes.json && python3 -m json.tool ~/notes.json >/dev/null'

# search
lib() { HQ_ACCOUNTS=$'me\t'"$HOME/.claude"$'\t#7daea3\t'"$HOME/code/scratch"$'\t'"$HOME/code" python3 -I "$root/lib/hqlib.py" "$@"; }
lib index
ok "search finds what was said, in the moved folder" 'lib search "FLIBBERTIGIBBET codeword" | grep -q "^attach	me	$sid	.*	$new	"'
ok "every word has to match"             '[[ -z $(lib search "codeword zebra") ]]'
ok "the search data is private"          '[[ $(ls -l ~/.cache/hq/search.json) == -rw-------* ]]'
exit $fail
