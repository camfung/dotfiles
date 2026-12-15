---
name: seafile-upload
description: Upload files or folders to the user's Seafile drive (drive.camfung.dev) with the `sf` CLI. Use whenever the user asks to upload, send, put, save or back up files/designs to "drive", "drive.camfung.dev" or Seafile. One command, one summary line, almost no tokens.
---

# Uploading to drive.camfung.dev with `sf`

`sf` is on PATH (`~/.local/bin/sf`, from the dotfiles repo). `sf -h` prints the whole interface on one screen.

```
sf up PATH... -t /remote/dir     # upload; prints one summary line + the web URL
sf ls -r /remote/dir             # verify: "size-in-bytes path" per line
sf libs                          # libraries (* = default); -l NAME picks another
```

- **Remote path**: mirror the local layout, `/<category>/<project>` (e.g. `~/ClaudeChats/3dprinter/coin-pushout-us` -> `-t /3dprinter/coin-pushout-us`).
- A directory keeps its own name under `-t`; `dir/` (trailing slash) uploads only its contents. Missing remote folders are created.
- Re-running is cheap and safe: same-name files are replaced (no `(1)` duplicates), unchanged ones are skipped. `-f` forces, `-x PATTERN` excludes, `-v` lists each file. `.DS_Store`, `.git`, `__pycache__` are always skipped.
- `up` already checks that the server stored the same byte count it was sent. For a stronger check, compare `sf ls -r` against local `wc -c`.
- Upload exactly the set the user named. If "final"/"the designs" is ambiguous, say which files you picked (and which you left out) before uploading.

## Login

If `sf` says "not logged in" or "token rejected", ask the user to run `sf login` themselves (or `! sf login` in Claude Code). It prompts for username, password and 2FA on a terminal and stores only a token in `~/.config/sf/config.json` (mode 600).

Never ask for, accept or type the user's password, and never put a token on a command line or in chat unless the user hands you one for `sf login --token`.

`sf` only uploads and lists. It cannot delete or create public share links; do not work around that without the user asking.
