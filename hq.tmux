#!/usr/bin/env bash
# tmux plugin entry point (tpm, or `run-shell /path/to/claude-hq/hq.tmux`).
# Put it after your theme: hq adds to the status bar the theme sets up.
hq="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/bin/hq"
q=$(printf %q "$hq")
opt() { local v; v=$(tmux show-options -gqv "$1"); printf %s "${v:-$2}"; }

# Keys, after the tmux prefix. Set an option to "none" to leave a key alone.
pick=$(opt @hq_pick_key a) scratch=$(opt @hq_scratch_key P) next=$(opt @hq_next_key A) send=$(opt @hq_send_key S)
shell=$(opt @hq_shell_key T) stop=$(opt @hq_stop_key X)
[[ $pick == none ]]    || tmux bind-key "$pick" display-popup -E -w 85% -h 75% "$q pick"
[[ $scratch == none ]] || tmux bind-key "$scratch" display-popup -E -w 70 -h 6 -T " hq · scratchpad " "$q scratch"
[[ $next == none ]]    || tmux bind-key "$next" run-shell -b "$q next '#{client_tty}'"
[[ $shell == none ]]   || tmux bind-key "$shell" run-shell -b "$q shell '#{pane_id}'"
[[ $stop == none ]]    || tmux bind-key "$stop" run-shell -b "$q end '#{pane_id}'"
[[ $send == none ]]    || for table in copy-mode copy-mode-vi; do
  tmux bind-key -T "$table" "$send" send-keys -X copy-pipe-and-cancel "$q send '#{client_tty}' #{q:pane_current_path}"
done

# A click on a waiting session's name in the status bar opens it.
tmux bind-key -n MouseDown1Status if-shell -F '#{m:hq-*,#{mouse_status_range}}' \
  "run-shell -b \"$q next '#{client_tty}' '#{s|^hq-||:mouse_status_range}'\"" "switch-client -t ="

# Looking at a session clears it from the badge. Nothing polls: this runs when
# you change window or come back to the terminal, and only if something waits.
tmux set-option -g focus-events on
for hook in session-window-changed client-session-changed client-focus-in; do
  tmux set-hook -g "${hook}[170]" "if-shell -F '#{@hq_count}' \"run-shell -b '$q badge'\""
done
"$hq" tag
