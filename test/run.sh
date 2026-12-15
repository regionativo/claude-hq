#!/usr/bin/env bash
# shellcheck disable=SC2016,SC2034  # ok() evaluates its condition later
# hq's tests: a throwaway home, a fake Claude and a tmux server of their own.
set -uo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOME="$(cd "$(mktemp -d)" && pwd -P)"; export HOME
sock="hqtest$$"
trap 'command tmux -L "$sock" kill-server 2>/dev/null; rm -rf "$HOME"' EXIT
unset TMUX TMUX_PANE CLAUDE_CONFIG_DIR XDG_CONFIG_HOME XDG_CACHE_HOME XDG_STATE_HOME HQ_CONFIG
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
ok "an unused session is not waiting"    '[[ $(row) == *"○ "*"nothing asked yet"* ]] && grep -q "2 not started" ~/.cache/hq/label && ! grep -q waiting ~/.cache/hq/label'
echo '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash"}]}}' > "$talk"
ok "one stopped at its first tool call is" '[[ $(row) == *"● "* ]]'
echo '{"type":"assistant","message":{"content":[{"type":"text","text":"Which one?"}]}}' > "$talk"
ok "and so is one that asked something"  '[[ $(row) == *"● "*"Which one?"* ]] && grep -q "1 waiting" ~/.cache/hq/label'
: > "$talk"

# hooks
hook() { echo "{\"session_id\":\"$sid\",\"hook_event_name\":\"$1\",\"message\":\"${2:-}\"}" | "$root/lib/hq-hook"; }
count() { t show-options -gqv @hq_count; }
hook UserPromptSubmit; hook Stop
ok "a finished turn shows in the badge"  'until_ok "[[ \$(count) == 1 ]]" && [[ $(t show-options -gqv @hq_waiting) == *"my-idea"* ]]'
hook Notification "Claude needs your permission to use Bash"
ok "a permission prompt is marked"       'until_ok "[[ \$(t show-options -gqv @hq_waiting) == *!* ]]"'
hook PostToolUse
ok "carrying on clears it"               'until_ok "[[ -z \$(count) ]]"'
echo '{"model": "opus", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}' > "$HOME/.claude/settings.json"
cp "$HOME/.claude/settings.json" "$HOME/before.json"
"$hq" hooks install >/dev/null; "$hq" hooks install >/dev/null
ok "hooks install once, next to yours"   '[[ $(grep -c hq-hook ~/.claude/settings.json) == 5 ]] && grep -q mine ~/.claude/settings.json'
"$hq" hooks remove >/dev/null
ok "and come out cleanly"                'python3 -c "import json,sys; a,b=(json.load(open(p)) for p in sys.argv[1:]); sys.exit(a!=b)" ~/before.json ~/.claude/settings.json'

# promote, from a session that is stopped but still listed
proj="$HOME/.claude/projects"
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
ok "the index is private"                '[[ $(ls -l ~/.cache/hq/search.json) == -rw-------* ]]'
exit $fail
