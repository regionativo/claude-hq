# claude-hq

A project-first control center for [Claude Code](https://code.claude.com), built for **tmux** and **Ghostty**.

One screen lists every Claude session you have running and every project you could start one in. Pick one and it opens right there; leave it and the list comes back, while Claude keeps working in the background.

![Pinning projects, answering a session, starting a scratchpad and promoting it to a project, opening a shell, answering in a popup, searching old conversations, and clearing merged branches](docs/demo.gif)

## What it does

- **Scratchpads you can promote.** `ctrl-p` starts a session in a fresh folder, no questions asked. If the idea turns into something real, `ctrl-o` moves it into your projects, makes it a git repo, and carries on with the *same conversation*.
- **Projects and sessions in one list.** Waiting sessions come first, then every git repo in your projects folder, most recently touched first. The preview shows the last exchange, or the project's README and recent commits.
- **See who is waiting on you.** Sessions that need you appear by name in the tmux status bar. Click a name to answer it in a popup, or press a key to open whichever has waited longest.
- **Search every past conversation.** `ctrl-s` looks through everything you and Claude said, in any project, and reopens the one you pick.
- **More than one Claude account.** Give each account a folder, and work projects can never start on your personal login. Every row starts with its account's name.

It is a bash script and a Python file with no packages to install. Sessions are Claude Code's own [background sessions](https://code.claude.com/docs/en/agent-view), so they survive closing the window, or hq itself.

## Install

You need macOS, tmux 3.4+, fzf 0.66+, Python 3.9+, git 2.38+ and a recent Claude Code (built and tested with 2.1.347).

```sh
brew install regionativo/tap/claude-hq
hq setup
```

Homebrew brings tmux and fzf along. `hq setup` writes `~/.config/hq/config`: it asks where your projects live, and before adding a line to your tmux config, and before adding hooks to Claude Code's settings. Then run `hq`. If something looks off, `hq doctor` checks everything. `brew upgrade claude-hq` keeps it current; the tmux line and the hooks keep working across upgrades. A running INDEX picks up the new version the next time it comes back.

Homebrew's own `hq` (an HTML tool) installs the same command, so the two can't be installed together. To have both, or to run hq from a clone, skip Homebrew:

```sh
brew install tmux fzf
git clone https://github.com/regionativo/claude-hq ~/.local/share/claude-hq
~/.local/share/claude-hq/install.sh
```

From a clone, the installer also links `hq` into `~/.local/bin`, and `git pull` updates it.

With [tpm](https://github.com/tmux-plugins/tpm), `set -g @plugin 'regionativo/claude-hq'` loads the tmux keys; run the installer from `~/.tmux/plugins/claude-hq` for the rest.

**Linux:** the code is written to work there and the tests run on it, but nobody has used it day to day yet. Reports are welcome. **Windows** is not supported.

## Keys

The INDEX has your **pinned** projects first, then every session and project, each the last used first. `*` pins a project or unpins it. Pin as many as you like: the seven used last are shown, and `ctrl-a` or a search finds the rest. A pinned project with sessions shows the latest one, so enter takes you back to it.

Every row is two lines. The first is the name and when it was last used, with an icon for its state:

| | |
|---|---|
| `●` yellow | Claude asked something, or needs your permission |
| `◐` green | working |
| `✓` | done |
| `○` | open, nothing asked yet |
| `·` | a project with no session |

An orange `+` means it is a scratchpad. The second line is the folder, how much context is left before Claude compacts the conversation (Claude's default, or your `/autocompact` size), and the branch. After those comes only what there is to notice: commits the main branch doesn't have (`↑`) or that are missing from this one (`↓`), uncommitted files, a pull request, shells. The pane at the bottom has the last thing you said and Claude's answer.

Pull requests need [`gh`](https://cli.github.com), logged in. hq asks GitHub for yours at most once a minute, when you look at the INDEX; `HQ_GH=off` in the config stops that. "To pull" is as fresh as your last `git fetch`.

**Tidy up**, at the top of the list under the new scratchpad, is there only when something can go without losing anything: branches whose work is in the main branch (squash merges too), their worktrees, and scratchpads untouched for a month. Enter lists them, all marked; enter again clears them. It leaves alone any worktree with uncommitted files, files only git ignores (such as `.env`), or a session in it, and says why. Branches can be brought back with the commands in `~/.local/state/hq/tidied.log`, and scratchpads go to the Trash. `hq tidy` does the same from a shell. Branches on GitHub are never touched.

![The INDEX: a new scratchpad and tidying up first, then pinned projects, then the rest by last used, with the last exchange below](docs/index.svg)

| Key | |
|---|---|
| `enter` | open the session, or start one in the project |
| `ctrl-p` | new scratchpad, named after what you typed |
| `ctrl-o` | promote a scratchpad to a project |
| `*` | pin the project, or unpin it |
| `ctrl-s` | search past conversations |
| `alt-enter` | open the session in a popup |
| `ctrl-x` / `ctrl-d` | stop a session / clear a finished one |
| `@` | start on the next account |
| `ctrl-a` / `ctrl-r` | show every project / refresh |

Type a folder path that isn't listed and press enter to start there. **Inside a session, `ctrl-z` leaves it running and brings the INDEX back; `/exit` (or Claude's own `/stop`) stops it first.** Claude's left arrow, which goes to its agent view, comes back to the INDEX too, like `ctrl-z`. Enter on a project opens the session you used last there, unless you stopped it: then it starts a new one, and `ctrl-s` finds the old conversation.

Anywhere in tmux, after your prefix:

| Key | | Option |
|---|---|---|
| `a` | the INDEX, as a popup | `@hq_pick_key` |
| `P` | new scratchpad | `@hq_scratch_key` |
| `A` | the session that has waited longest | `@hq_next_key` |
| `T` | show or hide the session's shell | `@hq_shell_key` |
| `X` | stop the open session, back to the INDEX | `@hq_stop_key` |
| `S` in copy mode | send the selection to a session | `@hq_send_key` |

Change one with `set -g @hq_pick_key g` before the line that loads hq, or set it to `none` to leave that key alone. Clicking names in the status bar needs `set -g mouse on`.

## Shells beside a session

Split the control window as you would any other: the new pane belongs to the session that is open. Leave the session and its panes go with it, still running; come back and they return as you left them. The INDEX shows `$` on sessions that have some, with what is running in them. `T` opens the first one for you in the session's folder, then hides and shows them.

Stopping or clearing a session closes its shells, except any that are still running something. Those stay in the tmux session `hq-shells`.

To make your own splits start in the session's folder too, bind them with `-c`: `bind - split-window -v -c "#{pane_current_path}"`.

## Ghostty

hq works in any terminal that runs tmux. Ghostty also tells tmux when its window has focus, so a session you are already looking at doesn't nag you. [`ghostty.example`](ghostty.example) has optional settings: opening straight into hq, and a shortcut for the INDEX.

## Configure

Everything is optional. [`config.example`](config.example) covers where your projects live, where general sessions start and what they're called, git status in the pane border, promote destinations, accounts, notifications, and project notes.

Two accounts look like this:

```sh
account personal ~/.claude      "#7daea3"
account work     ~/.claude-work "#d8a657" ~/code/work
```

## Good to know

- **Trust prompts.** Claude asks you to trust each new git repo once. A background session can't show that prompt, so hq opens an ordinary one: accept it, type `/exit`, and your session starts.
- **How far back search goes.** Claude Code deletes conversations after 30 days unless you raise `cleanupPeriodDays` in its settings.
- **What it stores.** Everything stays on your machine; the only thing hq asks the network for is your list of pull requests. The search data (`~/.cache/hq`) is a copy of what was said in your conversations, across all your accounts, readable only by you.
- **What promote moves.** Claude files conversations by folder path, so promote also moves that folder's entry in Claude's `projects` directory. This is an internal layout, and a Claude Code update could change it.
- **Name clash.** Homebrew has an unrelated `hq` (an HTML tool). If you use it, install hq from a clone and link it under another name.

## Uninstall

```sh
hq hooks remove
brew uninstall claude-hq     # or, from a clone: rm ~/.local/bin/hq
rm -rf ~/.local/share/claude-hq ~/.config/hq ~/.cache/hq ~/.local/state/hq
```

Then delete the `hq.tmux` line from your tmux config.

## Similar tools

[Agent Deck](https://github.com/asheshgoplani/agent-deck), [Claude Squad](https://github.com/smtg-ai/claude-squad), [agent-manager](https://github.com/wainmann/agent-manager) and [tmux-claude-hatch](https://github.com/craftzdog/tmux-claude-hatch) are all worth a look, especially if you use agents other than Claude. hq is for people who think in projects and half-formed ideas first, and agents second.

## License

MIT. This is an independent project, not affiliated with or endorsed by Anthropic.
