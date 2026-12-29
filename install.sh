#!/usr/bin/env bash
# Links `hq` into ~/.local/bin (unless Homebrew installed it), writes a starter
# config, and offers to add the tmux line and the Claude hooks. Safe to run again.
set -uo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
hq="$root/bin/hq"
link="$HOME/.local/bin/hq"
config="${HQ_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/hq/config}"
ask() { local r; read -rp "$1 [y/N] " r && [[ $r == [yY]* ]]; }

# Homebrew has already put hq on your PATH. Its Cellar folder changes with each
# version, so the tmux line and the hooks point at the opt folder, which doesn't.
brew=
case $root in
  */Cellar/claude-hq/*) brew=1 root="${root%%/Cellar/claude-hq/*}/opt/claude-hq/libexec" hq="$root/bin/hq" ;;
  */opt/claude-hq/*) brew=1 ;;
esac

if [[ -z $brew ]]; then
  mkdir -p "$(dirname "$link")"
  if [[ -e $link || -L $link ]] && [[ $(readlink "$link") != "$hq" ]]; then
    echo "There is already another $link, so it was left alone."
    echo "Link hq yourself under a name you like: ln -s $hq ~/.local/bin/<name>"
  else
    ln -sfn "$hq" "$link" && echo "Linked $link"
  fi
fi
[[ -n $brew ]] || case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "Add ~/.local/bin to your PATH to run it as hq." ;; esac

if [[ ! -e $config ]]; then
  read -rp "Where do your projects live? [~/code] " code
  code=${code:-~/code}; code=${code/#\~/$HOME}; code=${code%/}
  [[ -d $code ]] || echo "($code doesn't exist yet; change HQ_CODE in $config if that's not right.)"
  case $code in "$HOME"/*) shown="\$HOME/$(printf %q "${code#"$HOME"/}")" ;; *) shown=$(printf %q "$code") ;; esac
  mkdir -p "$(dirname "$config")" &&
    while IFS= read -r l; do [[ $l == HQ_CODE=* ]] && l="HQ_CODE=$shown"; printf '%s\n' "$l"; done < "$root/config.example" > "$config" &&
    echo "Wrote $config"
fi

line="run-shell '$root/hq.tmux'"
conf="$HOME/.tmux.conf"; [[ -e $conf ]] || conf="${XDG_CONFIG_HOME:-$HOME/.config}/tmux/tmux.conf"; [[ -e $conf ]] || conf="$HOME/.tmux.conf"
echo
if grep -qsF "$root/hq.tmux" "$conf"; then echo "$conf already loads hq."
elif ask "Add hq's keys and badge to $conf?"; then
  printf '\n# hq: control center for Claude Code (keep this after your theme)\n%s\n' "$line" >> "$conf"
  [[ -n ${TMUX:-} ]] && "$root/hq.tmux"
  echo "Added."
else echo "Later, add this line at the end of $conf:"; echo "  $line"; fi

echo
if ask "Add hooks to Claude Code's settings so hq can show which sessions wait on you?"; then "$hq" hooks install
else echo "Later: hq hooks install"; fi
echo; "$hq" doctor
echo; echo "Done. Run hq to start."
