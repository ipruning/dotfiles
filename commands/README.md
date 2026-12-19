# Commands

Start with the linked source or `<command> --help`, not a bare invocation:
several commands immediately launch an editor or TUI, or write files and the
clipboard. Help does not perform those actions.

Stdlib-only Python commands use `#!/usr/bin/python3` for fast cold starts and
require no provisioning. Commands with third-party dependencies use
`uv run --script` with PEP 723 inline dependencies. Shell commands require Bash.

| Command / source | Purpose | Dependencies beyond Bash or Python/uv | Normal effects |
| --- | --- | --- | --- |
| [autocorrect-text](autocorrect-text) | Format Chinese plain text, not Markdown | autocorrect | Read files/stdin; write stdout |
| [c](c) | Copy stdin | pbcopy, wl-copy, xclip, or putclip | Write clipboard |
| [d](d) | Open Docker manager | lazydocker, Docker access | Interactive; can mutate Docker resources |
| [dateutc](dateutc) | Print UTC timestamp | date | Read-only; stdout |
| [g](g) | Open Git manager | lazygit, Git | Interactive; can mutate Git state/files |
| [get-transcript](get-transcript) | Fetch a YouTube transcript | youtube-transcript-api, network | Network read; stdout |
| [o](o) | Open a path or URL | macOS open or Linux xdg-open | Interactive/UI; may launch an application |
| [p](p) | Print clipboard text | pbpaste, wl-paste, xclip, or getclip | Read clipboard; stdout |
| [pmt](pmt) | Compose tagged instructions/context | Python standard library | Read files/stdin; write stdout |
| [ports](ports) | List listening sockets once | Linux ss or macOS lsof; viddy only for explicit `--watch` | Read-only snapshot by default; `--watch` is interactive |
| [scratch](scratch) | Edit a retained temporary file | VISUAL/EDITOR or cursor/code/nvim/vim/vi | Write temporary file; interactive editor |
| [skillshare-source](skillshare-source) | Inspect/register/switch Skillshare sources and export descriptions | typer, rich, ruamel.yaml; skillshare for active-source queries | Reads config/skills; add/rm/switch/exec update config |
| [ssh-hosts](ssh-hosts) | Print concrete SSH hosts from config files and Include patterns | Python standard library | Read SSH config; write stdout |
| [ttok](ttok) | Count o200k_base tokens in text/files | tiktoken | Read files/stdin; stdout; first tokenization may cache encoding |
