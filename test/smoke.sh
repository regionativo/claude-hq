#!/usr/bin/env bash
# shellcheck disable=SC2016,SC2034  # ok() evaluates its condition later
# hq against the real Claude Code, to run by hand after Claude updates: the other
# tests use a fake one, so they can't notice when the real one changes.
#   test/smoke.sh [CLAUDE_CONFIG_DIR]     default: $CLAUDE_CONFIG_DIR or ~/.claude
# Uses your login and a short Haiku conversation. The projects folder, hq state and
# tmux server are throwaway. It clears the one session it starts, and deletes nothing
# in your Claude folder: the conversation stays until Claude's own cleanup.
set -uo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
for v in "${!HQ_@}"; do unset "$v"; done
unset TMUX TMUX_PANE CLAUDE_JOB_DIR CLAUDECODE
cfg=${1:-${CLAUDE_CONFIG_DIR:-$HOME/.claude}}; cfg=${cfg%/}
real=${CLAUDE_BIN:-$(command -v claude)} || { echo "claude is not installed"; exit 1; }
tmp="$(cd "$(mktemp -d "${TMPDIR:-/tmp}/hqsmoke.XXXXXX")" && pwd -P)"
sock="hqsmoke$$" hq="$root/bin/hq" fail=0 sid="" id=""
t() { command tmux -L "$sock" "$@"; }
claude_real() { if [[ $cfg == "$HOME/.claude" ]]; then env -u CLAUDE_CONFIG_DIR "$real" "$@"; else CLAUDE_CONFIG_DIR=$cfg "$real" "$@"; fi; }
slug() { printf %s "$1" | LC_ALL=C sed 's/[^A-Za-z0-9]/-/g'; }
# FIELD of the session Claude lists in the throwaway folder.
ours() { claude_real agents --json --all | python3 -c 'import json,sys
for r in json.load(sys.stdin):
    if (r.get("cwd") or "").startswith(sys.argv[1] + "/"): print(r.get(sys.argv[2], ""))' "$tmp" "$1"; }
clear_ours() {
  [[ $id =~ ^[0-9a-f]{8}$ ]] || return 0
  claude_real stop "$id" >/dev/null 2>&1; claude_real rm "$id" >/dev/null 2>&1; id=""
}
trap 'clear_ours; t kill-server 2>/dev/null; rm -r "$tmp"' EXIT
trap 'exit 1' INT TERM
screen() { t capture-pane -p -t hq:control; }
ok() {
  if eval "$2"; then echo "ok    $1"; return; fi
  # The first failure usually explains the rest: show what Claude showed.
  echo "FAIL  $1"; (( fail )) || { ours status; screen | grep . | tail -25; } 2>/dev/null | sed 's/^/      | /'
  fail=1
}
until_ok() { local end=$((SECONDS + $1)); while (( SECONDS < end )); do eval "$2" && return 0; sleep 0.5; done; return 1; }

mkdir -p "$tmp/code/scratch"
export HQ_CONFIG="$tmp/config" HQ_STATE="$tmp/state" HQ_CACHE="$tmp/cache" CLAUDE_BIN="$tmp/claude"
printf 'account smoke "%s"\nHQ_CODE="%s"\nHQ_NOTIFY=off\n' "$cfg" "$tmp/code" > "$HQ_CONFIG"
t -f /dev/null new-session -d -s t -x 150 -y 45 "bash --norc"
TMUX="$(t display-message -p '#{socket_path},#{pid},0')"; export TMUX

# hq's hooks and no others, pointed at the throwaway state, and a permission prompt for Bash.
python3 - "$root/lib/hq-hook" "$tmp/settings.json" <<'P'
import json, os, shlex, sys
env = " ".join("%s=%s" % (k, shlex.quote(os.environ[k])) for k in ("HQ_CONFIG", "HQ_STATE", "HQ_CACHE", "CLAUDE_BIN", "TMUX"))
hook = [{"hooks": [{"type": "command", "command": "env %s %s" % (env, shlex.quote(sys.argv[1]))}]}]
events = "UserPromptSubmit PostToolUse PostToolUseFailure Notification Stop SessionEnd".split()
json.dump({"permissions": {"defaultMode": "default", "ask": ["Bash"]}, "hooks": {e: hook for e in events}}, open(sys.argv[2], "w"))
P
# The real Claude, with those settings, and a first prompt for a new session. The
# word it has to say is only in the command's output, so finding it proves the turn ran.
printf '%s\n' "Run this Bash command once, in the foreground, then reply with only the word it prints: python3 -c \"import time; time.sleep(8); print('edalamram'[::-1])\"" > "$tmp/prompt"
cat > "$CLAUDE_BIN" <<W
#!/usr/bin/env bash
case " \$* " in
  *" --bg "*" --resume "*) exec "$real" "\$@" --model haiku --setting-sources project --settings "$tmp/settings.json" ;;
  *" --bg "*) exec "$real" "\$@" --model haiku --setting-sources project --settings "$tmp/settings.json" "\$(cat "$tmp/prompt")" ;;
  *) exec "$real" "\$@" ;;
esac
W
chmod +x "$CLAUDE_BIN"

echo "$("$real" --version), $cfg"
state() { "$hq" status | python3 -c 'import json,sys; print(*[r["state"] for r in json.load(sys.stdin)["sessions"] if r["sessionId"]==sys.argv[1]])' "$sid"; }

"$hq" scratch idea >/dev/null 2>&1
dir=$(ls -d "$tmp"/code/scratch/*-idea); sid=$(ours sessionId); id=$(ours id)
ok "a scratchpad starts a session Claude lists" '[[ $id =~ ^[0-9a-f]{8}$ && $sid == "$id"-* && $(ours kind) == background ]]'
[[ -n $sid ]] || { echo "      nothing to go on with:"; screen | grep .; exit 1; }
ok "it opens in the control pane"        'until_ok 15 "screen | grep -q python3"'
ok "a permission prompt is noticed"      'until_ok 30 "[[ \$(state) == permission ]]"'
ok "and shown in the badge"              'until_ok 5 "[[ \$(t show-options -gqv @hq_waiting) == *!* ]]"'
until_ok 10 "screen | grep -q '1. Yes'"; t send-keys -t hq:control Enter
ok "approved, it is working"             'until_ok 5 "[[ \$(state) == working ]]"'
ok "before its command has ended"        '[[ $(cat "$HQ_STATE/$sid") == permission ]]'
ok "a finished turn is waiting"          'until_ok 40 "[[ \$(state) == waiting ]]"'
log="$cfg/projects/$(slug "$dir")/$sid.jsonl"
ok "the conversation is where hq looks"  '[[ -s $log ]]'
ok "the INDEX says how much context is left" '"$hq" _refresh x | grep "$id" | grep -qE "[0-9]+% left"'
export HQ_ACCOUNTS; HQ_ACCOUNTS=$(printf 'smoke\t%s\t#7daea3\t%s\t%s' "$cfg" "$tmp/code/scratch" "$tmp/code")
ok "and the preview what it said"        'python3 -I "$root/lib/hqlib.py" preview attach smoke "$id" "$HOME" "$sid" | grep -qi marmalade'
lib() { HQ_ACCOUNTS=$'smoke\t'"$cfg"$'\t#7daea3\t'"$tmp/code/scratch"$'\t'"$tmp/code" HQ_CODE="$tmp/code" python3 -I "$root/lib/hqlib.py" "$@"; }
lib index
ok "search finds it"                     'lib search marmalade | grep -q "$sid"'

"$hq" stop smoke "$id"
ok "stopping ends its process"           'until_ok 5 "! claude_real agents --json | grep -q $sid"'
ok "and it leaves the INDEX"             '! "$hq" _refresh x | grep -q "$id"'
printf 'idea\n' | "$hq" promote "$dir" >/dev/null 2>&1
new="$tmp/code/idea"
ok "promote moves the folder"            '[[ -d $new/.git && ! -e $dir ]]'
ok "and resumes that conversation, not a copy" '[[ $(ours sessionId) == "$sid" && $(ours cwd) == "$new" ]]'
ok "with what was said still in it"      'until_ok 15 "screen | grep -qi marmalade"'
ok "filed under the new folder"          '[[ -s $cfg/projects/$(slug "$new")/$sid.jsonl && ! -e $log ]]'
id=$(ours id)
# The promoted folder is a new git repo: Claude asks to trust it first.
if screen | grep -q "Trust this folder"; then t send-keys -t hq:control Down; sleep 0.5; t send-keys -t hq:control Enter; sleep 2; fi
# Leaving the session: /exit, /stop and the left arrow all take Claude to its agent view, never shown in hq.
reopen() { t respawn-pane -k -t hq:control "$hq" home attach smoke "$id" smoke; until_ok 20 "screen | grep -q '❯'"; sleep 2; }
t send-keys -t hq:control Left
ok "the arrow brings the INDEX back"     'until_ok 15 "screen | grep -q \"new scratchpad\""'
ok "and leaves the session running"      '[[ ! -e $HQ_STATE/$id.stopped ]] && claude_real agents --json | grep -q $sid'
reopen
t send-keys -t hq:control -l /exit; sleep 1; t send-keys -t hq:control Enter
ok "/exit stops it and brings the INDEX back" 'until_ok 15 "[[ \$(ours state) == stopped ]]" && until_ok 10 "screen | grep -q \"new scratchpad\""'
reopen
t send-keys -t hq:control -l /stop; sleep 1; t send-keys -t hq:control Enter
ok "so does Claude's /stop"              'until_ok 15 "[[ -e $HQ_STATE/$id.stopped ]]" && until_ok 10 "screen | grep -q \"new scratchpad\"" && ! claude_real agents --json | grep -q $sid'
clear_ours
ok "a cleared session is gone"           '[[ -z $(ours id) ]]'
exit $fail
