# Working on hq

- Run `./test/run.sh` on a Mac before every push. GitHub tests pushes to `main` and pull requests on Linux only, so a bug that only shows on macOS is caught here or not at all.
- The tests use a throwaway home, a fake Claude and their own tmux server; they don't touch your sessions.
- For a check on a clean Mac, such as before a release: `gh workflow run test.yml --ref <branch>`. If GitHub has no Mac free, that job fails after 15 minutes without running; retry it with `gh run rerun <run-id> --failed`.
- After a Claude Code update, and before a release, run `./test/smoke.sh [CLAUDE_CONFIG_DIR]`: it drives hq against the real Claude (about a minute, a short Haiku conversation on your login). The fake Claude in the other tests can't notice when the real one changes.
