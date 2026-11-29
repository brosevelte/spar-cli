"""`spark` — laptop-side helper for the DGX Spark.

Day to day: `spark mosh` (shell) / `spark mosh --tmux [name]` for long sessions (survives sleep and roaming), `spark ssh` / `spark tmux` as the plain-ssh fallback, `spark tunnel install` once so agents on the box can drive this laptop's Chrome, and `spark auth aws|claude|mcp|drive` for sign-ins that the headless box can't do itself.

Every verb shells out to the system ssh/scp/rsync so Tailscale SSH, agent forwarding and known_hosts behave exactly as they do in a terminal. Failures propagate: a non-zero exit from the remote is a non-zero exit here.
"""

from __future__ import annotations

import configparser
import hashlib
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import typer

from spar_cli import config as cfg

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)


@app.callback(invoke_without_command=True)
def _select_box(
    ctx: typer.Context,
    box: str = typer.Option(
        None,
        "-h",
        "--host",
        envvar="SPARK_BOX",
        metavar="BOX",
        help="Which registered box to act on (`spark box list`). Default: the one `spark box use` set.",
    ),
) -> None:
    """Runs before every verb: `spark -h grahams mosh` scopes that one command to box `grahams`."""
    cfg.SELECTED = box
    if ctx.invoked_subcommand is None:
        _show_box(cfg.load())


def _run(
    cmd: list[str], *, check: bool = True, capture: bool = False, stdin: str | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    typer.secho("$ " + " ".join(shlex.quote(c) for c in cmd), fg="bright_black", err=True)
    return subprocess.run(cmd, check=check, text=True, capture_output=capture, input=stdin, cwd=cwd)


def _conn_opts(c: cfg.Config, *, mux: bool = True) -> list[str]:
    """Port and key, shared by ssh/scp/rsync so every verb takes the same route onto the box."""
    # Multiplex every hop over the persistent master the Raycast `spark-ctl` alias also uses (same
    # ControlPath, so the socket is shared): a hop costs ~30ms instead of a ~300ms handshake. With
    # no master alive the first hop starts one and persists it for 4h; nothing else changes.
    # mux=False is for the launchd tunnel: it starts at the same instant as the `spark ssh` that
    # kickstarted it, and two masters racing for one socket leaves the loser printing "ControlSocket
    # ... already exists, disabling multiplexing" -- and a tunnel riding someone else's master dies
    # with it ("mux_client_request_session: read from master failed"). It gets its own connection.
    mux_opts = ["ControlMaster=auto", "ControlPath=~/.ssh/cm-%r@%h:%p", "ControlPersist=4h"]
    opts = ["-o", "IdentitiesOnly=yes"]
    for o in mux_opts if mux else ["ControlMaster=no", "ControlPath=none"]:
        opts += ["-o", o]
    if c.identity_file:
        opts += ["-i", str(Path(c.identity_file).expanduser())]
    return opts


# Client-side liveness: a connection whose far end vanished (laptop slept, wifi moved) is torn down
# after ~45s instead of sitting there looking alive until you type into it.
KEEPALIVE_OPTS = ["-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]


def _ssh_base(c: cfg.Config) -> list[str]:
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-p", str(c.port), *_conn_opts(c), c.target]


def _scp(c: cfg.Config) -> list[str]:
    # scp spells the port -P, not -p (-p means preserve times).
    return ["scp", "-q", "-P", str(c.port), *_conn_opts(c)]


def _rsync(c: cfg.Config) -> list[str]:
    # rsync reaches the remote through -e, so the port and key have to be spelled into that inner command.
    inner = " ".join(["ssh", "-p", str(c.port), *_conn_opts(c)])
    return ["rsync", "-e", inner]


REMOTE_PATH = 'export PATH="$HOME/.local/bin:$HOME/.local/node/bin:$HOME/.pulumi/bin:$PATH"; '


def _bash(script: str, *, login: bool = False) -> str:
    """Wrap a POSIX script so the remote runs it under bash. ssh joins its argv with spaces and hands the result to the user's LOGIN shell — which is fish here, where `(...)` is command substitution and `VAR=x` is a syntax error. Quoting the whole thing as one word keeps it intact."""
    return f"bash -{'l' if login else ''}c " + shlex.quote(script)


def _remote(c: cfg.Config, script: str, *, capture: bool = False) -> subprocess.CompletedProcess[str]:
    # ~/.bashrc bails for non-interactive shells, so the bootstrap PATH is set explicitly rather than trusted to -l.
    return _run([*_ssh_base(c), _bash(REMOTE_PATH + script, login=True)], capture=capture)


# --------------------------------------------------------------------------- session


# Mouse tracking (X10 / button / any-motion, and the UTF-8, SGR and urxvt encodings) and focus
# reporting, all off. A full-screen program that dies without restoring them -- a mosh session killed
# while tmux had the mouse -- leaves the terminal turning every mouse move into `ESC[<35;x;yM` and
# every focus change into `ESC[O` on stdin. The next `spark ssh` then shows them twice: echoed by the
# local tty before ssh goes raw, and echoed again by the box after ssh forwards them, where fish can
# even read them as keystrokes.
TERMINAL_RESET = "\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1005l\x1b[?1006l\x1b[?1015l\x1b[?1004l"


def _reset_terminal() -> None:
    """Turn the tracking modes off, then discard any reports already queued on stdin."""
    import termios

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return
    sys.stdout.write(TERMINAL_RESET)
    sys.stdout.flush()
    try:
        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except (termios.error, OSError):
        pass


def _session(cmd: list[str]) -> None:
    """Run an interactive ssh/mosh with a clean terminal on both sides of it. A child process rather
    than an exec, so the reset can run AFTER the session too -- that is the one that catches a
    session that died with the mouse still tracked. Ctrl-C belongs to the session: ssh in raw mode
    sees it as a byte, and before then the child gets the SIGINT itself."""
    _reset_terminal()
    proc = subprocess.Popen(cmd)
    while True:
        try:
            rc = proc.wait()
            break
        except KeyboardInterrupt:
            continue
    _reset_terminal()
    raise typer.Exit(rc)


def _ensure_terminfo(c: cfg.Config) -> None:
    """Terminals like Ghostty (TERM=xterm-ghostty) aren't in Ubuntu's terminfo db, so tmux on the Spark refuses to start ("missing or unsuitable terminal"). Compile the local entry into the remote user's ~/.terminfo once; a no-op when it is already there."""
    term = os.environ.get("TERM", "")
    if not term or term.startswith("xterm-256color") or term == "screen":
        return
    entry = subprocess.run(["infocmp", "-x", term], check=False, text=True, capture_output=True)
    if entry.returncode != 0:
        return
    check = f"[ -e ~/.terminfo/{term[0]}/{shlex.quote(term)} ] || (mkdir -p ~/.terminfo && tic -x -)"
    subprocess.run([*_ssh_base(c), _bash(check)], input=entry.stdout, text=True, check=False)


def _interactive_ssh(c: cfg.Config, remote_command: str | None, *, tunnel: bool) -> None:
    """Run an interactive ssh and exit with its status. `tunnel` adds an inline Chrome reverse forward -- only the fallback for when the `spark tunnel` launchd agent isn't installed, since an inline forward dies with this session and only the first session can bind it."""
    _ensure_terminfo(c)
    cmd = ["ssh", "-t", "-o", "LogLevel=ERROR", *KEEPALIVE_OPTS, "-p", str(c.port), *_conn_opts(c), c.target]
    if tunnel:
        # The OAuth callback port is deliberately NOT forwarded here -- see `spark auth mcp`.
        cmd += ["-R", f"{c.box_chrome_port}:127.0.0.1:{c.chrome_port}"]
    if remote_command:
        cmd.append(remote_command)
    _session(cmd)


def _interactive_ssh_opening_url(
    c: cfg.Config, remote_command: str, url_pattern: str, *, local_forwards: tuple[int, ...] = ()
) -> int:
    """Run an interactive remote command, and open the first URL matching `url_pattern` in THIS
    machine's browser as soon as it is printed. Returns the remote command's exit code.

    Login flows on the box try to open a browser there, and the box has none, so all they can do is
    print a URL for you to copy. This owns the ssh session, so it watches the output go by instead.
    It runs under a real pty, so the session stays fully interactive: if the flow falls back to
    asking for a pasted code, the prompt works as normal.
    """
    import pty
    import re

    _ensure_terminfo(c)
    forwards = [arg for port in local_forwards for arg in ("-L", f"{port}:127.0.0.1:{port}")]
    cmd = ["ssh", "-t", "-o", "LogLevel=ERROR", "-p", str(c.port), *_conn_opts(c), *forwards, c.target, remote_command]
    # A URL can arrive split across reads, so match against a rolling tail of the output. Stop at
    # whitespace AND at control bytes: the URL may be wrapped in colour or OSC-8 hyperlink escapes.
    # Only a URL that has been followed by one of those counts, so a read that ends mid-URL waits
    # for the rest instead of opening a truncated link.
    rx = re.compile(url_pattern + r"[^\s\x1b\x07]*(?=[\s\x1b\x07])")
    opener = os.environ.get("SPARK_URL_OPENER") or ("open" if platform.system() == "Darwin" else "xdg-open")
    state = {"opened": False, "tail": ""}

    def read(fd: int) -> bytes:
        data = os.read(fd, 4096)
        if not state["opened"]:
            state["tail"] = (state["tail"] + data.decode("utf-8", "replace"))[-8192:]
            match = rx.search(state["tail"])
            if match:
                state["opened"] = True
                subprocess.run([opener, match.group(0)], check=False, capture_output=True)
        return data

    _reset_terminal()
    status = pty.spawn(cmd, read)
    _reset_terminal()
    return os.waitstatus_to_exitcode(status)


@app.command()
def ssh(no_chrome: bool = typer.Option(False, help="don't start the debug Chrome / tunnel")) -> None:
    """Plain interactive login shell on the Spark. Also makes sure the laptop's debug Chrome and the tunnel to it are up, so agents on the box can drive a browser. Anything that must outlive the connection belongs in `spark tmux`."""
    c = cfg.load()
    inline = False if no_chrome else _ensure_browser_path(c)
    _interactive_ssh(c, None, tunnel=inline)


# The fixed shape of a working session, so anything driving tmux from outside (the Raycast
# extension in raycast/) can address panes by name instead of guessing: window LAYOUT_WINDOW,
# pane 1 running Claude Code, pane 2 a shell beside it, both in the configured project.
LAYOUT_WINDOW = "claude"
SHELLS = "fish bash zsh sh"


def _layout_script(session: str, window: str, cwd: str) -> str:
    """Idempotent: creates whatever is missing and touches nothing that exists. `cwd` is relative to the remote $HOME. Claude is only started
    when pane 1 is sitting at a bare shell prompt -- never typed into a running program."""
    s, w, d = shlex.quote(session), shlex.quote(window), shlex.quote(cwd)
    return (
        f'S={s}; W={w}; D="$HOME"/{d}; '
        'tmux has-session -t "$S" 2>/dev/null || tmux new-session -d -s "$S" -n "$W" -c "$D"; '
        # No window by that name yet: adopt one that already has Claude in pane 1 (a session built by
        # hand, auto-named after whatever ran first) before resorting to a new one.
        'if ! tmux list-windows -t "$S" -F "#W" | grep -qx "$W"; then '
        '  i=$(tmux list-panes -s -t "$S" -F "#I #P #{pane_current_command}" | awk \'$2==1 && $3=="claude" {print $1; exit}\'); '
        '  if [ -n "$i" ]; then tmux rename-window -t "$S:$i" "$W"; else tmux new-window -t "$S" -n "$W" -c "$D"; fi; '
        "fi; "
        # The name is the contract; stop tmux renaming it after the foreground command.
        'tmux set-option -w -t "$S:$W" automatic-rename off; '
        '[ "$(tmux list-panes -t "$S:$W" | wc -l)" -ge 2 ] || tmux split-window -h -t "$S:$W" -c "$D"; '
        'cmd=$(tmux display-message -p -t "$S:$W.1" "#{pane_current_command}"); '
        f'case " {SHELLS} " in *" $cmd "*) tmux send-keys -t "$S:$W.1" claude Enter;; esac; '
        'tmux select-window -t "$S:$W"; '
        'echo "$S: window $W, pane 1 $(tmux display-message -p -t "$S:$W.1" "#{pane_current_command}"), pane 2 $(tmux display-message -p -t "$S:$W.2" "#{pane_current_command}")"'
    )


def _ensure_layout(c: cfg.Config, session: str) -> None:
    script = _layout_script(session, LAYOUT_WINDOW, c.claude_project)
    script += f"; printf '\\nspar-cli-version %s\\n' \"$(cat ~/{BOX_VERSION} 2>/dev/null)\""
    out = _run([*_ssh_base(c), _bash(REMOTE_PATH + script, login=True)], capture=True).stdout.splitlines()
    version = ""
    for line in out:
        if line.startswith("spar-cli-version"):
            version = line.removeprefix("spar-cli-version").strip()
        elif line.strip():
            typer.echo(line)
    _nudge_if_stale(c, version)


@app.command()
def layout(session: str = typer.Argument(None, help="session (default from config)")) -> None:
    """Make a tmux session on the Spark match the fixed shape the Raycast extension assumes: window `claude` with Claude Code in pane 1 and a shell in pane 2, both in `claude_project`. Idempotent -- run against a live session it changes nothing; run against nothing it builds the whole thing. `spark mosh`/`spark tmux` do this before attaching."""
    c = cfg.load()
    _ensure_layout(c, session or c.tmux_session)


@app.command()
def tmux(
    session: str = typer.Argument(None, help="session name (default from config: main)"),
    no_chrome: bool = typer.Option(False, help="don't start the debug Chrome / tunnel"),
    no_layout: bool = typer.Option(False, help="attach as-is, don't build the `spark layout` shape"),
) -> None:
    """Attach to a named tmux session on the Spark, creating it if missing. Sessions survive dropped ssh connections, so Claude and dev servers run here (e.g. `spark tmux main`, `spark tmux fe`). The session gets the `spark layout` shape first (window `claude`: Claude in pane 1, shell in pane 2) unless --no-layout."""
    c = cfg.load()
    name = session or c.tmux_session
    inline = False if no_chrome else _ensure_browser_path(c)
    if not no_layout:
        _ensure_layout(c, name)
    _interactive_ssh(c, f"tmux new-session -A -s {shlex.quote(name)}", tunnel=inline)


@app.command()
def mosh(
    session: str = typer.Argument(None, help="tmux session to attach-or-create (implies --tmux)"),
    tmux: bool = typer.Option(
        False, "--tmux", help="land in a tmux session: the config default (main), or the one named"
    ),
    no_chrome: bool = typer.Option(False, help="don't start the debug Chrome / tunnel"),
    no_layout: bool = typer.Option(False, help="attach as-is, don't build the `spark layout` shape"),
) -> None:
    """A login shell on the Spark over mosh: survives sleep, wifi changes and roaming instead of dying with the TCP connection. `--tmux` lands in the default session (main) instead; `spark mosh --tmux fe` (or just `spark mosh fe`) attaches-or-creates session `fe`. mosh can't forward ports, so the Chrome path comes from the `spark tunnel` agent -- this refuses to fall back to nothing silently.

    mosh has no scrollback of its own, so anything long-lived belongs in tmux. Inside tmux, `prefix N` prompts for a new session and `prefix s` switches between them. A tmux session gets the `spark layout` shape before attaching (window `claude`: Claude in pane 1, shell in pane 2) unless --no-layout, so the Raycast extension can always find its way around.
    """
    c = cfg.load()
    if not no_chrome and _ensure_browser_path(c):
        typer.secho(
            "mosh can't carry the Chrome forward and the tunnel agent isn't installed: run `spark tunnel install` (or pass --no-chrome).",
            fg="red",
            err=True,
        )
        raise typer.Exit(1)
    _ensure_terminfo(c)
    inner = " ".join(["ssh", "-p", str(c.port), *_conn_opts(c)])
    cmd = ["mosh", f"--ssh={inner}", c.target]
    if tmux or session:
        name = session or c.tmux_session
        if not no_layout:
            _ensure_layout(c, name)
        cmd += ["--", "tmux", "new-session", "-A", "-s", name]
    _session(cmd)


@app.command()
def run(command: list[str] = typer.Argument(..., help="command to run on the Spark")) -> None:
    """Run one command on the Spark (login shell, so the bootstrap PATH applies) and stream its output. A single argument is passed to bash verbatim, so pipes and redirects work: `spark run 'ls ~/src | wc -l'`. Several arguments are treated as argv and quoted individually."""
    c = cfg.load()
    script = command[0] if len(command) == 1 else " ".join(shlex.quote(a) for a in command)
    raise typer.Exit(_remote(c, script, capture=False).returncode)


@app.command()
def status() -> None:
    """Reachability + toolchain + running tmux sessions on the Spark."""
    c = cfg.load()
    script = (
        "hostname; uptime; echo; "
        "for b in claude uv node gh gt aws gcloud pulumi docker ast-grep; do printf '%-9s ' $b; command -v $b || echo MISSING; done; echo; "
        "tmux ls 2>/dev/null || echo 'no tmux sessions'; echo; "
        "tail -n 3 $(ls -t ~/bootstrap*.log 2>/dev/null | head -1) 2>/dev/null; "
        f"echo; printf 'spar-cli on box: '; cat ~/{BOX_VERSION} 2>/dev/null || echo 'never updated'"
    )
    _remote(c, script)
    typer.echo(f"spar-cli here:   {_local_version() or 'not a git checkout'}")


# --------------------------------------------------------------------------- auth

auth_app = typer.Typer(
    no_args_is_help=True, help="Authenticate a service on the Spark: `spark auth aws`, `spark auth claude`."
)
app.add_typer(auth_app, name="auth")


def _persist_remote_env(c: cfg.Config, env: dict[str, str]) -> None:
    """Persist env vars on the Spark for every shell. ssh forwards none of these, fish never reads ~/.profile, and a tmux server started earlier holds its own environment — so all three need writing. Each value is a default: something already exported in the session still wins."""
    import re

    header = "# written by `spark auth` — regenerated, don't edit"
    # Merge with what earlier `spark auth` runs persisted: `auth gcp` must not drop `auth aws`'s vars.
    current = _run([*_ssh_base(c), _bash("cat ~/.config/spark-env.sh 2>/dev/null; true")], capture=True).stdout
    merged = {m[1]: m[2] for m in re.finditer(r'^export (\w+)="\$\{\1:-(.*)\}"$', current, re.MULTILINE)}
    env = {**merged, **env}
    fish = "\n".join(f"set -q {k}; or set -gx {k} {shlex.quote(v)}" for k, v in env.items())
    posix = "\n".join(f'export {k}="${{{k}:-{v}}}"' for k, v in env.items())
    tmux = " ".join(f"tmux setenv -g {k} {shlex.quote(v)} 2>/dev/null;" for k in env for v in [env[k]])
    _remote(
        c,
        "mkdir -p ~/.config/fish/conf.d ~/.config; "
        f"printf '%s\\n%s\\n' {shlex.quote(header)} {shlex.quote(fish)} > ~/.config/fish/conf.d/spark-env.fish; "
        f"printf '%s\\n%s\\n' {shlex.quote(header)} {shlex.quote(posix)} > ~/.config/spark-env.sh; "
        "grep -q spark-env.sh ~/.profile || "
        "printf '\\n[ -f ~/.config/spark-env.sh ] && . ~/.config/spark-env.sh\\n' >> ~/.profile; "
        f"{tmux} true",
    )


def _aws_config_sections(text: str) -> tuple[str, dict[str, str]]:
    """Split an AWS config file into (preamble, {"[header]": raw section text}), keeping each section's text verbatim -- comments and ordering included -- so a merge never rewrites what it doesn't own."""
    preamble: list[str] = []
    sections: dict[str, list[str]] = {}
    current: list[str] = preamble
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current = sections.setdefault(" ".join(stripped.split()), [])
        current.append(line)
    return "".join(preamble), {name: "".join(lines) for name, lines in sections.items()}


def _merge_aws_config(local: str, remote: str) -> tuple[str, list[str]]:
    """This machine's sections, in its order, then the sections only the box has. Returns (merged text, kept box-only headers)."""
    local_pre, local_secs = _aws_config_sections(local)
    _, remote_secs = _aws_config_sections(remote)
    kept = [name for name in remote_secs if name not in local_secs]
    parts = [local_pre, *local_secs.values()]
    for name in kept:
        body = remote_secs[name]
        parts.append(body if body.endswith("\n") else body + "\n")
    text = ""
    for part in parts:
        if text and not text.endswith("\n\n") and part.strip():
            text += "\n" if text.endswith("\n") else "\n\n"
        text += part
    return text, kept


def _sso_token_cache_name(profile: str) -> str:
    """The cache file the AWS CLI reads for this profile's sign-in: `sha1(<sso_session name>).json`, or
    `sha1(<sso_start_url>).json` for a legacy profile without an `sso-session`. Reading THAT file is the
    only honest report. Scanning the whole cache directory (the old behaviour) picked up dead tokens from
    earlier sign-ins and reported "signed in; renews automatically" off a July file while the live token
    had already lost its refresh ability -- which is how the box kept dying unnoticed in 2026-10."""
    parser = configparser.ConfigParser()
    parser.read(Path.home() / ".aws" / "config")
    section = "default" if profile == "default" else f"profile {profile}"
    if not parser.has_section(section):
        raise SystemExit(f"profile {profile!r} is not in ~/.aws/config")
    key = parser[section].get("sso_session") or parser[section].get("sso_start_url")
    if not key:
        raise SystemExit(
            f"profile {profile!r} has neither sso_session nor sso_start_url; `spark auth aws` only manages SSO profiles"
        )
    return hashlib.sha1(key.encode()).hexdigest() + ".json"


def _sso_start_url(profile: str) -> str:
    """The Identity Center access-portal URL behind this profile (its sso-session's `sso_start_url`, or the
    profile's own for a legacy profile), so `--fresh` can say exactly which browser tab to sign out of."""
    parser = configparser.ConfigParser()
    parser.read(Path.home() / ".aws" / "config")
    name = "default" if profile == "default" else f"profile {profile}"
    sec = parser[name] if parser.has_section(name) else {}
    if url := sec.get("sso_start_url"):
        return url
    session = sec.get("sso_session")
    if session and parser.has_section(f"sso-session {session}"):
        return parser[f"sso-session {session}"].get("sso_start_url", "")
    return ""


def _aws_report(c: cfg.Config, profiles: list[str]) -> bool:
    """Verify each profile ON THE BOX and print which role it resolves to, plus how long the shared
    SSO sign-in has left. The sign-in is what matters for long jobs: while it is alive the CLI
    re-mints role credentials silently, so a job only dies when the sign-in itself lapses. Returns
    True only if every profile resolved."""
    probe = " ".join(shlex.quote(p) for p in profiles)
    token_file = '"$HOME/.aws/sso/cache/' + _sso_token_cache_name(profiles[0]) + '"'  # name is hex + .json
    script = (
        f"for p in {probe}; do "
        'if out=$(aws sts get-caller-identity --profile "$p" --query Arn --output text 2>&1); '
        'then printf \'OK|%s|%s\\n\' "$p" "$out"; '
        'else printf \'ERR|%s|%s\\n\' "$p" "$(printf \'%s\' "$out" | tail -1)"; fi; done; '
        # Only the token file the CLI itself resolves for this profile; never a directory-wide grep.
        f"f={token_file}; exp=''; "
        '[ -f "$f" ] && exp=$(grep -ho \'"expiresAt": *"[^"]*"\' "$f" | sed \'s/.*"\\([^"]*\\)".*/\\1/\'); '
        "printf 'EXP|%s\\n' \"$exp\"; "
        "[ -f \"$f\" ] && grep -q '\"refreshToken\"' \"$f\" && echo 'REFRESH|yes' || echo 'REFRESH|no'"
    )
    out = _remote(c, script, capture=True).stdout
    ok = True
    expiry = ""
    refreshes = False
    for line in out.splitlines():
        kind, _, rest = line.partition("|")
        if kind == "EXP":
            expiry = rest.strip()
            continue
        if kind == "REFRESH":
            refreshes = rest.strip() == "yes"
            continue
        name, _, detail = rest.partition("|")
        if kind == "OK":
            # arn:aws:sts::<acct>:assumed-role/AWSReservedSSO_<PermissionSet>_<hash>/<user>
            role = detail.split("assumed-role/")[-1].split("/")[0]
            role = role.removeprefix("AWSReservedSSO_").rsplit("_", 1)[0]
            typer.secho(f"  {name:<34} {role}", fg="green")
        elif kind == "ERR":
            ok = False
            typer.secho(f"  {name:<34} FAILED: {detail}", fg="red")
    # The cache's `expiresAt` is the short-lived ACCESS token (about an hour), not the sign-in. With
    # a refresh token beside it the CLI swaps it silently for as long as the Identity Center sign-in
    # session lives -- and that session's end is not recorded anywhere in the cache (it lives in
    # Identity Center's settings). So report what is actually knowable, not a fake countdown.
    if not expiry:
        ok = False
        typer.secho("  SSO: no token cached on the box", fg="red")
    elif refreshes:
        typer.secho(
            "  SSO: signed in; access token renews automatically until your Identity Center sign-in "
            "session ends (its length is set in Identity Center, and isn't visible from here)",
            fg="green",
        )
    else:
        left = (datetime.fromisoformat(expiry) - datetime.now(tz=UTC)).total_seconds() / 3600
        colour = "green" if left > 1 else ("yellow" if left > 0 else "red")
        typer.secho(
            f"  SSO: access token has {left:.1f}h left and no refresh token -- re-run when it lapses", fg=colour
        )
    return ok


@auth_app.command("aws")
def auth_aws(
    profile: str = typer.Option(None, help="SSO profile to log in with locally (default: aws_profile from config)"),
    region: str = typer.Option(None, help="AWS_REGION to set on the Spark (default: aws_region from config)"),
    skip_login: bool = typer.Option(False, help="only copy the existing cache, don't run aws sso login"),
    fresh: bool = typer.Option(
        False,
        "--fresh",
        help="end the current sign-in first (aws sso logout + browser portal sign-out) so the new one gets a full "
        "Identity Center session instead of inheriting the old session's remaining hours",
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="report which role each profile resolves to on the box and whether the SSO sign-in is live; no login, no copy",
    ),
) -> None:
    """Log in to AWS SSO here (browser flow, one click), then push the SSO token cache + ~/.aws/config to the Spark so boto3 there is authenticated without a device code, and persist AWS_PROFILE/AWS_REGION there for every shell. ONE sign-in covers both machines.

    Sharing the sign-in is safe and deliberate. Identity Center does not rotate or invalidate a refresh token on use (verified 2026-09-26, and again 2026-10-10: the box renewed its copy 17h after the laptop had renewed the same one). What ends a sign-in on BOTH machines at once is the Identity Center portal-session lifetime, which no local file records -- `aws-sso-state` probes for it (see dotfiles/aws-sso-state.sh). A 2026-10-09 rewrite had the box mint its own sign-in via device code on a "competing lineage" theory; that doubled the logins, added a device-code step, and fixed nothing, so it was reverted.

    With `aws_batch_profile` set, one sign-in covers both profiles (they share an `sso-session`), and both are verified on the box. AWS_PROFILE stays the interactive profile; long jobs opt in with AWS_PROFILE=<batch profile>. `--check` is the pre-flight for a multi-hour run.

    `--fresh` is for "give me the whole day now". A plain re-run mints a new token, but the browser approves it against the portal session it is already signed in to, so the new token dies when that session does -- re-running two hours before expiry buys nothing. `--fresh` runs `aws sso logout` (deletes the local cache and calls Identity Center's Logout API, ending the server-side sign-in) and pauses so you can sign out of the access portal in the browser, or have a private window ready; only then does the login start a new session. The box is signed out from the logout until the push a minute later, so don't do it in the middle of a long job.
    """
    c = cfg.load()
    profile = profile or c.aws_profile or os.environ.get("AWS_PROFILE", "")
    region = region or c.aws_region
    if not profile:
        raise typer.BadParameter("no SSO profile: pass --profile, set aws_profile in the config, or export AWS_PROFILE")
    profiles = [profile] + ([c.aws_batch_profile] if c.aws_batch_profile else [])
    if fresh and (check or skip_login):
        raise typer.BadParameter("--fresh signs in again; it can't be combined with --check or --skip-login")

    if not check:
        aws_dir = Path.home() / ".aws"
        if fresh:
            _run(["aws", "sso", "logout", "--profile", profile])
            portal = _sso_start_url(profile)
            typer.secho(
                "Signed out of Identity Center. Now sign out of the AWS access portal in your browser"
                + (f" ({portal})" if portal else "")
                + ", or copy the login URL into a private window when it appears -- a browser still signed in "
                "would attach the new token to the old session.",
                fg="yellow",
            )
            typer.prompt("Press Enter to sign in", default="", show_default=False, prompt_suffix="")
        if not skip_login:
            _run(["aws", "sso", "login", "--profile", profile])
        _remote(c, "mkdir -p ~/.aws/sso/cache && chmod 700 ~/.aws")
        # This machine's profiles are MERGED into the box's config, not copied over it: sections defined
        # here win, sections that exist only on the box (e.g. a Roles Anywhere profile whose cert paths
        # exist only there) are kept verbatim. The box's previous config is kept as config.spark-auth-bak.
        fetched = _run([*_ssh_base(c), _bash("cat ~/.aws/config 2>/dev/null || true")], capture=True)
        merged, kept = _merge_aws_config((aws_dir / "config").read_text(), fetched.stdout)
        _run(
            [
                *_ssh_base(c),
                _bash("[ -f ~/.aws/config ] && cp -p ~/.aws/config ~/.aws/config.spark-auth-bak; cat > ~/.aws/config"),
            ],
            stdin=merged,
        )
        if kept:
            typer.secho(f"kept box-only AWS sections: {', '.join(kept)}", fg="bright_black", err=True)
        # --update, no --delete: a token the box refreshed is newer than ours and must survive, and cache
        # files for other sessions on the box aren't ours to remove. Agents on the box are hook-blocked
        # from `aws sso login` (~/.claude/hooks/block_sso_login.py); this push is how the box gets signed in.
        _run([*_rsync(c), "-a", "--update", f"{aws_dir}/sso/cache/", f"{c.target}:~/.aws/sso/cache/"])
        _persist_remote_env(c, {"AWS_PROFILE": profile, "AWS_REGION": region})

    typer.echo("On the Spark:")
    if not _aws_report(c, profiles):
        if c.aws_batch_profile:
            typer.echo(
                f"  If {c.aws_batch_profile} is 'not found' on the box, run `spark auth aws` without --check: the "
                "profile only reaches the box when your config is copied. If it's found but denied, its "
                "permission set isn't assigned to you on that account yet (Identity Center -> AWS accounts)."
            )
        raise typer.Exit(1)
    if not check:
        typer.secho(
            "Spark is authenticated. Open a new shell/tmux pane for AWS_PROFILE to apply, and restart any running "
            "gateway there — cached boto3 clients don't rebind.",
            fg="green",
        )
    if not fresh:
        portal = _sso_start_url(profile)
        typer.secho(
            "Tip: this sign-in lasts only as long as your browser's AWS portal session. For a full new session, "
            "sign out of the portal" + (f" ({portal})" if portal else "") + " first, then run `spark auth aws`.",
            fg="bright_black",
        )


@auth_app.command("mcp")
def auth_mcp(
    extra: list[int] = typer.Option([], "--port", help="forward an additional callback port (repeatable)"),
) -> None:
    """Hold open the OAuth callback forward so `/mcp` authentication on the box can complete, then close it.

    Claude Code serves its callback on localhost:54545. Running headless that listener is on the BOX's loopback, while the browser finishing the flow redirects to THIS machine's — two different machines both called localhost, so the flow never closes.

    This is a separate, short-lived command rather than part of every session on purpose: a Claude Code running locally uses the same port, so a permanent forward would stop it binding, or would silently tunnel a LOCAL login to the box. Hold the forward only while you need it.
    """
    c = cfg.load()
    typer.secho(
        f"Forwarding {', '.join(str(p) for p in dict.fromkeys([c.oauth_port, c.mcp_remote_port, *extra]))} to the box. Leave this running.",
        fg="green",
    )
    typer.echo("  1. On the box:  /mcp  ->  authenticate")
    typer.echo("  2. Open the URL it prints in this Mac's browser and approve")
    typer.echo("  3. Ctrl-C here once it reports success\n")
    typer.secho("While this runs, MCP auth for a LOCAL Claude Code will not work.", fg="yellow")
    ports = [c.oauth_port, c.mcp_remote_port, *extra]
    forwards: list[str] = []
    for p in dict.fromkeys(ports):
        forwards += ["-L", f"{p}:127.0.0.1:{p}"]
    cmd = ["ssh", "-N", "-o", "ExitOnForwardFailure=yes", "-p", str(c.port), *_conn_opts(c), *forwards, c.target]
    try:
        _run(cmd, check=False)
    except KeyboardInterrupt:
        typer.echo("\nforward closed")


# rclone's local OAuth listener. The login runs ON the box, so its listener is on the box's loopback;
# forwarding the port for the length of the login lets this Mac's browser complete the redirect.
RCLONE_AUTH_PORT = 53682
RCLONE_AUTH_URL = r"http://127\.0\.0\.1:53682/auth\?"


@auth_app.command("drive")
def auth_drive(
    remote: str = typer.Option("gdrive", help="rclone remote name to (re)create on the box"),
    client_id: str = typer.Option(
        None, help="your own Google OAuth client id (Desktop app); the secret is prompted for, hidden"
    ),
) -> None:
    """Sign the box's rclone into Google Drive, read-only. Opens the consent page in this Mac's browser; the token lands only on the Spark (~/.config/rclone/rclone.conf), which then pulls files straight from Google -- nothing routes through this laptop.

    Pass --client-id to use your own OAuth client. rclone's built-in client is shared by every rclone user, heavily throttled, and being retired during 2026 -- once it is, remotes created without --client-id stop working until re-created with one. Re-running replaces the remote in place; `spark drive pull` then resumes where it stopped.
    """
    c = cfg.load()
    params = "scope=drive.readonly"
    if client_id:
        # Prompted rather than taken as a flag so it never lands in shell history.
        secret = typer.prompt("OAuth client secret", hide_input=True)
        params += f" client_id={shlex.quote(client_id)} client_secret={shlex.quote(secret)}"
    script = REMOTE_PATH + f"rclone config create {shlex.quote(remote)} drive {params}"
    raise typer.Exit(
        _interactive_ssh_opening_url(c, _bash(script, login=True), RCLONE_AUTH_URL, local_forwards=(RCLONE_AUTH_PORT,))
    )


# The authorize URL `claude auth login` prints; opened locally by `spark auth claude`. Claude Code
# has moved it before (claude.com/cai/... until ~2.1.330, claude.ai/... since), so accept every host
# the binary carries rather than pinning one and silently never opening the browser.
CLAUDE_AUTH_URL = r"https://(?:claude\.ai|claude\.com/cai|platform\.claude\.com)/oauth/authorize\?"

KEYCHAIN_SERVICE = "Claude Code-credentials"


@auth_app.command("claude")
def auth_claude(
    copy: bool = typer.Option(
        False,
        "--copy",
        help="copy this Mac's Claude Code OAuth credentials (macOS Keychain) to the Spark instead of logging in there",
    ),
) -> None:
    """Sign the Spark's Claude Code into your Anthropic subscription. Default: run `claude auth login` there over ssh and open its sign-in URL in THIS machine's browser automatically; the Spark gets its own token. `--copy` pushes the laptop's token instead: no browser step, but both machines then refresh the same token and can log each other out."""
    c = cfg.load()
    if not copy:
        raise typer.Exit(_interactive_ssh_opening_url(c, REMOTE_PATH + "claude auth login", CLAUDE_AUTH_URL))
    if platform.system() != "Darwin":
        raise typer.BadParameter("--copy reads the macOS Keychain; on Linux copy ~/.claude/.credentials.json by hand")
    creds = subprocess.run(
        ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"], check=True, text=True, capture_output=True
    ).stdout.strip()
    json.loads(creds)  # refuse to ship something that isn't the credentials blob
    _run(
        [*_ssh_base(c), _bash("umask 077 && mkdir -p ~/.claude && cat > ~/.claude/.credentials.json")],
        capture=False,
        stdin=creds,
    )
    _remote(c, "claude auth status")


# --------------------------------------------------------------------------- slack
#
# One Slack app ("Claude Code", bot scope chat:write) for the team; each dev keeps its bot token on
# their own machines and picks where pings go. On the Mac the token lives in the login Keychain. On
# the box it is a chmod 600 file: the GNOME keyring there only unlocks at a graphical login, so over
# ssh (and after every reboot) a lookup hangs on an invisible unlock dialog -- the reason gh is
# wrapped (dotfiles/gh-wrapper.sh) -- and a ping that silently never arrives is the failure that
# matters for "ping me while I'm away". Both are read by dotfiles/cc-slack.sh.

SLACK_KEYCHAIN_SERVICE = "spar-cli-slack"  # must match KEYCHAIN_SERVICE in dotfiles/cc-slack.sh
SLACK_DIR = ".config/claude-notify"  # under $HOME on both machines: `token` (box only) and `target`
# dotfiles/<name>.sh -> ~/.local/bin/<name> on both machines. cc-slack-card and cc-slack-hook need jq.
SLACK_BINS = ("cc-slack", "cc-slack-card", "cc-slack-hook", "cc-slack-wait", "cc-slack-ask")


def _slack_keychain_get() -> str | None:
    r = subprocess.run(
        ["security", "find-generic-password", "-s", SLACK_KEYCHAIN_SERVICE, "-w"],
        check=False,
        text=True,
        capture_output=True,
    )
    return r.stdout.strip() or None if r.returncode == 0 else None


def _slack_keychain_set(token: str) -> None:
    # `security -i` reads the command from stdin, so the token never appears on an argv (`ps`).
    # -U updates the item in place on a rotation.
    cmd = f"add-generic-password -U -s {SLACK_KEYCHAIN_SERVICE} -a {shlex.quote(os.environ.get('USER', 'spark'))} -w {token}\n"
    subprocess.run(["security", "-i"], input=cmd, text=True, check=True, capture_output=True)


def _slack_auth_test(token: str) -> dict:
    import urllib.request

    req = urllib.request.Request(
        "https://slack.com/api/auth.test", method="POST", headers={"Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read())


@auth_app.command("slack")
def auth_slack(
    target: str = typer.Option(
        None,
        "--target",
        help="where pings go on BOTH machines: your Slack member ID (U...) for a DM, or a channel ID (C...) the bot is in",
    ),
    rotate: bool = typer.Option(False, "--rotate", help="prompt for a new token even if the Keychain has one"),
    check: bool = typer.Option(
        False, "--check", help="no changes: auth.test from both machines, exit 1 if either fails"
    ),
    test: bool = typer.Option(True, "--test/--no-test", help="send a test message from each machine at the end"),
) -> None:
    """Put the Claude Code Slack bot token on this Mac and the Spark, and install `cc-slack` on both. The token is prompted for (hidden) the first time and stored in this Mac's login Keychain; after that the Keychain copy is reused, so a re-run just re-pushes it (`--rotate` to replace it). On the box it is written to `~/.config/claude-notify/token`, chmod 600 -- not the box's GNOME keyring, which is locked over ssh and after every reboot. `--target` writes `~/.config/claude-notify/target` on both machines (`CC_SLACK_TARGET` overrides it per shell). Then `cc-slack "msg"` posts from either machine, and Claude Code's Notification hook can call it."""
    if platform.system() != "Darwin":
        raise typer.BadParameter("the laptop-side token store is the macOS Keychain; run this from the Mac")
    c = cfg.load()
    if check:
        local = subprocess.run([str(Path.home() / ".local/bin/cc-slack"), "--check"], check=False).returncode
        remote = _remote_rc(c, "cc-slack --check")
        raise typer.Exit(0 if local == remote == 0 else 1)

    if target is not None and not (target[:1] in "UWCGD" and target[1:].isalnum() and target.isupper()):
        raise typer.BadParameter("--target wants a Slack ID like U0123ABCD (DM) or C0123ABCD (channel), not a name")

    token = None if rotate else _slack_keychain_get()
    fresh = token is None
    if fresh:
        typer.secho(
            "Bot User OAuth Token (xoxb-...) from api.slack.com/apps -> your app -> OAuth & Permissions.",
            fg="bright_black",
        )
        # Prompted, never a flag, so it stays out of shell history.
        token = typer.prompt("Slack bot token", hide_input=True).strip()
    if not token.startswith("xoxb-"):
        raise typer.BadParameter("that isn't a bot token (xoxb-...); user tokens (xoxp-) would post as you")
    who = _slack_auth_test(token)
    if not who.get("ok"):
        raise typer.BadParameter(f"Slack rejected the token: {who.get('error')}")
    typer.secho(f"token live: bot {who.get('user')} in {who.get('team')}", fg="green")
    if fresh:
        _slack_keychain_set(token)
        typer.echo(f"  stored in the login Keychain (service {SLACK_KEYCHAIN_SERVICE})")

    _run(
        [*_ssh_base(c), _bash(f"umask 077 && mkdir -p ~/{SLACK_DIR} && cat > ~/{SLACK_DIR}/token")],
        stdin=token + "\n",
    )
    typer.echo(f"  pushed to {c.name}:~/{SLACK_DIR}/token (600)")

    local_dir = Path.home() / SLACK_DIR
    if target:
        local_dir.mkdir(parents=True, exist_ok=True)
        (local_dir / "target").write_text(target + "\n")
        _remote(c, f"mkdir -p ~/{SLACK_DIR} && printf '%s\\n' {shlex.quote(target)} > ~/{SLACK_DIR}/target")
        typer.echo(f"  target {target} on both machines")
    elif not (local_dir / "target").exists():
        typer.secho(
            "  no target yet: re-run with --target <your member ID> (Slack profile -> ... -> Copy member ID)",
            fg="yellow",
        )

    # The sender, the card layout and the hook entry point: same files on both sides (also installed by
    # `sync dotfiles` and the bootstrap).
    local_bin = Path.home() / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    _remote(c, "mkdir -p ~/.local/bin")
    for name in SLACK_BINS:
        _run(["install", "-m", "755", str(DOTFILES / f"{name}.sh"), str(local_bin / name)])
        _run([*_scp(c), str(DOTFILES / f"{name}.sh"), f"{c.target}:~/.local/bin/{name}"])
    _remote(c, "chmod 755 " + " ".join(f"~/.local/bin/{n}" for n in SLACK_BINS))
    if not _install_claude_notify(c):
        typer.secho("  the hook/skill install reported a problem (see above)", fg="yellow")

    if test and (target or (local_dir / "target").exists()):
        msg = "spark auth slack: test from {}"
        local = subprocess.run([str(local_bin / "cc-slack"), msg.format(platform.node())], check=False).returncode
        remote = _remote_rc(c, "cc-slack " + shlex.quote(msg.format(c.name)))
        ok = local == remote == 0
        typer.secho(
            "test pings sent from both machines" if ok else "a test ping failed (see above)",
            fg="green" if ok else "red",
        )
        raise typer.Exit(0 if ok else 1)


def _remote_rc(c: cfg.Config, script: str) -> int:
    return _run([*_ssh_base(c), _bash(REMOTE_PATH + script, login=True)], check=False).returncode


NOTIFY_INSTALLER = "claude-notify-install.py"
NOTIFY_STAGE = ".cache/spar-cli/claude-notify"  # under the box's $HOME; the installer and skills, re-pushed each run


def _install_claude_notify(c: cfg.Config) -> bool:
    """Claude Code's half of Slack pings, on BOTH machines: the Notification hook that pipes into cc-slack (merged into ~/.claude/settings.json) and the /away-mode skill. The same stdlib-only dotfiles/claude-notify-install.py does the work on each side, so the Mac and the box can't drift. False if either side failed (bad settings.json, no jq); the other side is still done."""
    installer = DOTFILES / NOTIFY_INSTALLER
    local = subprocess.run([sys.executable, "-I", str(installer), str(DOTFILES)], check=False).returncode
    _remote(c, f"mkdir -p ~/{NOTIFY_STAGE}")
    _run([*_rsync(c), "-a", "--delete", str(installer), str(DOTFILES / "claude-skills"), f"{c.target}:{NOTIFY_STAGE}/"])
    remote = _remote_rc(c, f"python3 -I ~/{NOTIFY_STAGE}/{NOTIFY_INSTALLER} ~/{NOTIFY_STAGE}")
    return local == remote == 0


# --------------------------------------------------------------------------- gcp
#
# The box gets its OWN Google sign-in rather than a copy of the laptop's: `gcloud auth login
# --no-launch-browser` prints a Google URL, which is opened here, and Google then shows a code that is
# pasted back into the same session. `--update-adc` writes application-default credentials from that
# one sign-in, so gcloud/bq/gsutil and the client libraries are covered by one browser trip. No gcloud
# is needed on the laptop. (The ADC file can't be imported into gcloud instead: `--cred-file` takes
# service-account and workload-identity files, not a user login.)

GCP_AUTH_URL = r"https://accounts\.google\.com/o/oauth2/auth\?"
_GCP_REPORT = (
    'printf "account %s\\n" "$(gcloud config get account 2>/dev/null)"; '
    'printf "project %s\\n" "$(gcloud config get project 2>/dev/null)"; '
    "gcloud auth print-access-token --quiet >/dev/null 2>&1 && echo 'cli ok' || echo 'cli FAIL'; "
    "gcloud auth application-default print-access-token --quiet >/dev/null 2>&1 && echo 'adc ok' || echo 'adc FAIL'"
)


def _gcp_report(c: cfg.Config) -> bool:
    out = _run(
        [
            *_ssh_base(c),
            _bash(
                REMOTE_PATH + "command -v gcloud >/dev/null || { echo missing; exit 0; }; " + _GCP_REPORT, login=True
            ),
        ],
        capture=True,
    ).stdout
    if out.strip() == "missing":
        typer.secho(f"gcloud isn't installed on {c.name}: `{_spark_cmd(c, 'bootstrap --user')}` installs it", fg="red")
        return False
    rows = dict(line.split(" ", 1) for line in out.splitlines() if " " in line)
    ok = rows.get("cli") == "ok" and rows.get("adc") == "ok"
    typer.echo(f"  account  {rows.get('account') or '(none)'}")
    typer.echo(f"  project  {rows.get('project') or '(unset)'}")
    for key, label in (("cli", "gcloud CLI token"), ("adc", "application-default (client libraries)")):
        good = rows.get(key) == "ok"
        typer.secho(f"  {label}: {'live' if good else 'NOT signed in / refresh failed'}", fg="green" if good else "red")
    return ok


@auth_app.command("gcp")
def auth_gcp(
    check: bool = typer.Option(
        False, "--check", help="no sign-in: report the box's gcloud + ADC state, exit 1 if either is dead"
    ),
    project: str = typer.Option(None, "--project", help="set the box's default project (else gcp_project from config)"),
    account: str = typer.Option(None, "--account", help="pre-select this Google account on the consent page"),
) -> None:
    """Sign the box's gcloud AND its application-default credentials into Google in one go. Runs `gcloud auth login --no-launch-browser --update-adc` there, opens Google's consent page in THIS machine's browser, and you paste the code Google shows back into the prompt. The box gets its own token; nothing is copied from the laptop. With a project (--project or gcp_project in the config) it also sets the gcloud default project, the ADC quota project and GOOGLE_CLOUD_PROJECT in every shell on the box. `--check` is the pre-flight before a long job: no sign-in, exit 1 if either credential can't mint a token."""
    c = cfg.load()
    if check:
        raise typer.Exit(0 if _gcp_report(c) else 1)
    login = "gcloud auth login --no-launch-browser --update-adc --brief" + (
        f" {shlex.quote(account)}" if account else ""
    )
    typer.secho(
        "Google's page opens in your browser; after you allow access it shows a code -- paste it here.",
        fg="bright_black",
    )
    rc = _interactive_ssh_opening_url(c, _bash(REMOTE_PATH + login, login=True), GCP_AUTH_URL)
    if rc != 0:
        typer.secho(f"gcloud auth login exited {rc}", fg="red")
        raise typer.Exit(rc)
    project = project or c.gcp_project
    if project:
        q = shlex.quote(project)
        _remote(
            c,
            f"gcloud config set project {q} --quiet && "
            f"(gcloud auth application-default set-quota-project {q} --quiet >/dev/null 2>&1 "
            f"|| echo 'ADC quota project not set (needs serviceusage.services.use on {project}); ADC still works')",
        )
        _persist_remote_env(c, {"GOOGLE_CLOUD_PROJECT": project})
    raise typer.Exit(0 if _gcp_report(c) else 1)


# --------------------------------------------------------------------------- clipboard

# Writes the clipboard's image to a file, or exits non-zero when the clipboard holds no image.
# JXA over NSPasteboard rather than AppleScript's `write theData to fh`: AppleScript marshals the
# blob through its own data type and takes ~1.2s on a 4k-wide screenshot; NSData.writeToFile is
# ~80ms for the same bytes (measured 2026-10-27, byte-identical output). PNG is the flavour
# Claude reads; TIFF is what some apps put there instead, so it is the fallback. It prints the
# pasteboard's changeCount, which identifies THIS clipboard content for `--ghostty` (see below).
_CLIPBOARD_PNG = """
ObjC.import("AppKit");
var pb = $.NSPasteboard.generalPasteboard;
var d = pb.dataForType($.NSPasteboardTypePNG);
if (d.isNil()) d = pb.dataForType($.NSPasteboardTypeTIFF);
if (d.isNil()) throw new Error("no image on the clipboard");
if (!d.writeToFileAtomically(%s, true)) throw new Error("write failed");
pb.changeCount;
"""

# What the clipboard holds while an upload is in flight, or when it fails. Short and plainly not
# a path, so a premature or failed paste is obvious in the prompt and quick to delete.
PASTE_UPLOADING = "UPLOADING"
PASTE_ERROR_UPLOAD = "ERROR: image upload failed"
PASTE_ERROR_NO_IMAGE = "ERROR: no image on the clipboard"


def _png_size(path: Path) -> str:
    """`WxH` from the PNG header, so the upload's resolution is stated rather than guessed. Image viewers in a mosh session (viu, chafa) draw in half-block cells because mosh drops graphics escapes -- the blocky picture is the viewer, never the file -- and this is the number that says so."""
    with path.open("rb") as fh:
        head = fh.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        return "not a PNG"
    return f"{int.from_bytes(head[16:20], 'big')}x{int.from_bytes(head[20:24], 'big')}"


def _clip(text: str) -> None:
    subprocess.run(["pbcopy"], input=text, text=True, check=True)


def _notify(title: str, body: str) -> None:
    """Bound to a hotkey there is no terminal to print to, so say it with a notification instead."""
    subprocess.run(
        ["osascript", "-e", f"display notification {json.dumps(body)} with title {json.dumps(title)}"],
        check=False,
        capture_output=True,
    )


@app.command()
def paste(
    keep: bool = typer.Option(False, help="keep the local temp copy instead of deleting it"),
    notify: bool = typer.Option(
        False, "--notify", help="post a macOS notification (for hotkey use, where there is no terminal to read)"
    ),
    ghostty: bool = typer.Option(
        False,
        "--ghostty",
        help="leave the IMAGE on the clipboard and arm the `spark hotkeys` skhd mode, so Cmd-V in a Spark Ghostty tab types the remote path while Cmd-V anywhere else (Slack) still pastes the image",
    ),
    retain_days: int = typer.Option(14, help="delete uploads older than this many days on each run"),
) -> None:
    """Put the image on this Mac's clipboard onto the box and copy its REMOTE path back to your clipboard.

    Terminals transmit only text, and Claude Code reads images from the clipboard of the machine it runs on — which, over ssh, is the box's headless one. So pasting a screenshot into a remote Claude session cannot work. Claude does read an image from a path, though: run this, then press Cmd-V in the remote prompt to paste the path.

    With --ghostty (what the `spark hotkeys install` bindings use) the clipboard is left alone: the path goes to a state file instead, and only Cmd-V in a Spark Ghostty tab reads it.
    """
    c = cfg.load()
    if platform.system() != "Darwin":
        raise typer.BadParameter("clipboard capture is macOS-only")
    stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
    local = Path(tempfile.gettempdir()) / f"clip-{stamp}.png"
    script = _CLIPBOARD_PNG % json.dumps(str(local))
    extracted = subprocess.run(
        ["osascript", "-l", "JavaScript", "-e", script], capture_output=True, text=True, check=False
    )
    if extracted.returncode != 0:
        if not ghostty:
            _clip(PASTE_ERROR_NO_IMAGE)
        if notify:
            _notify("No image on the clipboard", "Copy a screenshot first.")
        raise typer.BadParameter("no image on the clipboard (copy a screenshot first)")
    if ghostty:
        _paste_for_ghostty(c, local, int(extracted.stdout.strip()), keep=keep, notify=notify, retain_days=retain_days)
        return

    # A paste cannot block -- Cmd-V reads whatever is on the clipboard at that instant. So the
    # clipboard only ever holds the truth: a placeholder while the upload runs, the path once the
    # file has LANDED, an error if it never will. Claiming it before the transfer also stops a
    # quick local paste returning the stale screenshot during the second or two an upload takes.
    _clip(PASTE_UPLOADING)
    size = _png_size(local)
    try:
        remote = _upload_clip(c, local, retain_days)
    except subprocess.CalledProcessError:
        _clip(PASTE_ERROR_UPLOAD)
        if notify:
            _notify("Upload failed", "Nothing landed on the box; your clipboard says ERROR.")
        raise
    _clip(remote)
    if not keep:
        local.unlink(missing_ok=True)
    if notify:
        _notify("Image uploaded", f"{size} — path copied, Cmd-V into the remote prompt")
    typer.secho(f"{remote}  {size}  (copied to your clipboard — Cmd-V into the remote prompt)", fg="green")


def _upload_clip(c: cfg.Config, local: Path, retain_days: int) -> str:
    """Upload a clip to ~/clipboard on the box and return its absolute remote path. Returns only once the file has landed."""
    # One round trip: make the directory, prune old uploads (nothing else writes here), and
    # report $HOME so the published path is absolute. Plain bash, so ~/.profile can't pollute it.
    remote_dir = _run(
        [
            *_ssh_base(c),
            _bash(
                "mkdir -p ~/clipboard; "
                f"find ~/clipboard -name 'clip-*.png' -mtime +{retain_days} -delete 2>/dev/null; "
                'printf %s "$HOME/clipboard"'
            ),
        ],
        capture=True,
    ).stdout.strip()
    remote = f"{remote_dir}/{local.name}"
    # rsync exits 0 only once the whole file is on the box, so the path is published after this.
    # No -z: a PNG is already compressed, so it only burns CPU on both ends.
    _run([*_rsync(c), "-a", str(local), f"{c.target}:{remote}"])
    return remote


# --------------------------------------------------------------------------- paste --ghostty
#
# The plain `paste` swaps the screenshot on the clipboard for its remote path, so a Cmd-V in Slack
# sends a path nobody can open. --ghostty leaves the image where it is and publishes the path in
# PASTE_STATE instead, keyed by the pasteboard's changeCount (which moves on every copy, so a later
# Cmd-C anywhere makes the state stale by itself). It then arms the skhd mode SKHD_MODE, the only
# place Cmd-V is intercepted, and only for Ghostty: GHOSTTY_PASTE_JS types the path when the focused
# tab is a Spark session and the clipboard still holds this image, and otherwise does Ghostty's own
# paste and disarms the mode. So an ordinary Cmd-V never pays for the check; one in Ghostty right
# after a screenshot costs ~0.2s. Unlike a clipboard, the check CAN wait, so a Cmd-V while the
# upload is still running pastes the path once it lands instead of a placeholder.

PASTE_STATE = Path.home() / "Library" / "Caches" / "spark" / "paste-state.json"
SKHD_MODE = "spark_shot"
SKHD_ARM = "hyper - f19"  # never typed by hand; `skhd -k` presses it to enter SKHD_MODE
SKHD_DISARM = "hyper - f18"


def _write_paste_state(**state: object) -> None:
    PASTE_STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = PASTE_STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(PASTE_STATE)  # atomic, so the Cmd-V handler never reads half a file


def _skhd_key(key: str) -> None:
    skhd = shutil.which("skhd") or "/opt/homebrew/bin/skhd"
    subprocess.run([skhd, "-k", key], check=False, capture_output=True)


def _paste_for_ghostty(c: cfg.Config, local: Path, count: int, *, keep: bool, notify: bool, retain_days: int) -> None:
    size = _png_size(local)
    _write_paste_state(count=count, state="uploading", box=c.name)
    _skhd_key(SKHD_ARM)
    try:
        remote = _upload_clip(c, local, retain_days)
    except subprocess.CalledProcessError:
        _write_paste_state(count=count, state="error", box=c.name)
        if notify:
            _notify("Upload failed", "Nothing landed on the box; Cmd-V in Ghostty pastes nothing.")
        raise
    _write_paste_state(count=count, state="ok", path=remote, size=size, box=c.name)
    if not keep:
        local.unlink(missing_ok=True)
    if notify:
        _notify("Image uploaded", f"{size} — Cmd-V in the Spark tab pastes the path; elsewhere, the image")
    typer.secho(f"{remote}  {size}  (Cmd-V in a Spark Ghostty tab pastes this path)", fg="green")


# --------------------------------------------------------------------------- hotkeys
#
# The screenshot hotkeys and the Ghostty Cmd-V intercept, as an skhd fragment generated here (it
# needs absolute paths: skhd runs commands with a minimal PATH and never reads your shell config)
# and pulled into your main skhdrc with one `.load` line.

hotkeys_app = typer.Typer(
    no_args_is_help=True,
    help="Global hotkeys (skhd): Cmd-Shift-Opt-5 captures a region and ships it to the box, Cmd-Shift-Opt-V ships the clipboard image; afterwards Cmd-V in a Spark Ghostty tab pastes the remote path while everywhere else still pastes the image.",
)
app.add_typer(hotkeys_app, name="hotkeys")

SKHD_FRAGMENT = Path.home() / ".config" / "skhd" / "spark.skhdrc"
GHOSTTY_PASTE_SCRIPT = Path.home() / ".config" / "spark" / "ghostty-paste.js"
# The box's shell titles the terminal `[spark-<id>] ...` (the Raycast extension matches the same).
GHOSTTY_TAB_MATCH = "[spark-"

# Run by skhd for Cmd-V in Ghostty while SKHD_MODE is armed. Leaves the mode itself (skhd -k) once
# the screenshot is no longer what's on the clipboard, so the binding is one plain command whatever
# $SHELL skhd runs it under. One osascript process does everything (~0.1s), because the Cmd-V waits
# on it. Returns what it did, for testing.
_GHOSTTY_PASTE_JS = """\
ObjC.import("AppKit");
var STATE = %(state)s, MATCH = %(match)s, DISARM = %(disarm)s;
function readState() {
  var s = ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(STATE, $.NSUTF8StringEncoding, null));
  try { return s ? JSON.parse(s) : null; } catch (e) { return null; }
}
function disarm(what) {
  var app = Application.currentApplication();
  app.includeStandardAdditions = true;
  try { app.doShellScript(DISARM); } catch (e) {}
  return what + "+disarm";
}
function run() {
  var g = Application("Ghostty"), t, name;
  try { t = g.windows[0].selectedTab.focusedTerminal; name = t.name(); } catch (e) { return "no-terminal"; }
  var st = readState();
  // Number(): the bridge hands NSInteger back as a string, which never === the JSON number.
  if (!st || st.count !== Number($.NSPasteboard.generalPasteboard.changeCount)) {
    g.performAction("paste_from_clipboard", { on: t });  // clipboard moved on: a normal paste, and stand down
    return disarm("paste");
  }
  if (name.indexOf(MATCH) < 0) { g.performAction("paste_from_clipboard", { on: t }); return "paste"; }
  for (var i = 0; st && st.state === "uploading" && i < 300; i++) { delay(0.1); st = readState(); }
  if (st && st.state === "ok") { g.inputText(st.path, { to: t }); return "path"; }
  if (st && st.state === "uploading") return "timeout";  // still uploading after 30s: paste nothing, stay armed
  return disarm("error");
}
"""


def _ghostty_paste_js(skhd: str) -> str:
    return _GHOSTTY_PASTE_JS % {
        "state": json.dumps(str(PASTE_STATE)),
        "match": json.dumps(GHOSTTY_TAB_MATCH),
        "disarm": json.dumps(f'{shlex.quote(skhd)} -k "{SKHD_DISARM}"'),
    }


def _skhd_fragment(spark: str, skhd: str) -> str:
    js = shlex.quote(str(GHOSTTY_PASTE_SCRIPT))
    ship = f"{spark} paste --notify --ghostty"
    return f"""\
# Generated by `spark hotkeys install` (spar-cli) -- edits are overwritten; change spar_cli/main.py instead.
#
# After a screenshot the image stays on the clipboard (Cmd-V in Slack pastes the image) and the
# `{SKHD_MODE}` mode is armed. Only in that mode, and only in Ghostty, Cmd-V runs a check: in a
# Spark tab it types the image's REMOTE path (waiting for the upload if it's still running);
# anywhere else it's Ghostty's normal paste. Copying anything else disarms it at the next Ghostty
# Cmd-V. The screenshot keys are bound in both modes, because skhd only runs the current mode's.

:: {SKHD_MODE}
default, {SKHD_MODE} < {SKHD_ARM} ; {SKHD_MODE}
{SKHD_MODE} < {SKHD_DISARM} ; default

# Cmd-Shift-Opt-5: grab a region and ship it. Cmd-Shift-Opt-V: ship the image already on the clipboard.
default, {SKHD_MODE} < cmd + shift + alt - 5 : /usr/sbin/screencapture -i -c && {ship}
default, {SKHD_MODE} < cmd + shift + alt - v : {ship}

{SKHD_MODE} < cmd - v [
    "ghostty" : /usr/bin/osascript -l JavaScript {js}
    * ~
]
"""


def _adopt_skhdrc(text: str) -> str:
    """The main skhdrc with a `.load` of the fragment, and any binding of its own that runs `spark paste` commented out -- the fragment owns those keys now, and a second binding of the same key would shadow it."""
    load = f'.load "{SKHD_FRAGMENT}"'
    lines = [
        f"# (moved to `spark hotkeys install`) {line}"
        if "spark paste" in line and not line.lstrip().startswith("#")
        else line
        for line in text.splitlines()
    ]
    if load not in text:
        lines += [*([""] if text.strip() else []), "# spark screenshot hotkeys (`spark hotkeys install`)", load]
    return "\n".join(lines) + "\n"


def _ensure_ghostty_applescript() -> bool:
    """`macos-applescript = true` in the Ghostty config. Returns True when it was just added (Ghostty needs a restart)."""
    if not GHOSTTY_CONFIG.exists():
        typer.secho(f"{GHOSTTY_CONFIG} not found: add `{GHOSTTY_LINE}` to your Ghostty config by hand", fg="yellow")
        return False
    text = GHOSTTY_CONFIG.read_text()
    added = not any(line.split("#")[0].strip() == GHOSTTY_LINE for line in text.splitlines())
    if added:
        GHOSTTY_CONFIG.write_text(
            text.rstrip("\n")
            + f"\n\n# spar-cli drives Ghostty tabs via AppleScript (Raycast, hotkeys).\n{GHOSTTY_LINE}\n"
        )
    typer.secho(f"{GHOSTTY_CONFIG}: {GHOSTTY_LINE}" + (" (added -- restart Ghostty)" if added else ""), fg="green")
    return added


@hotkeys_app.command("install")
def hotkeys_install(
    skhdrc: Path = typer.Option(
        Path.home() / ".config" / "skhd" / "skhdrc", help="your main skhd config; gets a `.load` line for the fragment"
    ),
) -> None:
    """Write the skhd fragment (~/.config/skhd/spark.skhdrc) and the Ghostty Cmd-V script, `.load` the fragment from your skhdrc, and reload skhd. Idempotent; re-run after upgrading spar-cli."""
    if platform.system() != "Darwin":
        raise typer.BadParameter("hotkeys are macOS-only")
    skhd = shutil.which("skhd") or "/opt/homebrew/bin/skhd"
    if not Path(skhd).exists():
        raise typer.BadParameter("skhd not found (brew install koekeishiya/formulae/skhd)")
    spark = shutil.which("spark") or str(Path.home() / ".local" / "bin" / "spark")

    GHOSTTY_PASTE_SCRIPT.parent.mkdir(parents=True, exist_ok=True)
    GHOSTTY_PASTE_SCRIPT.write_text(_ghostty_paste_js(skhd))
    SKHD_FRAGMENT.parent.mkdir(parents=True, exist_ok=True)
    SKHD_FRAGMENT.write_text(_skhd_fragment(spark, skhd))
    typer.secho(f"wrote {SKHD_FRAGMENT} and {GHOSTTY_PASTE_SCRIPT}", fg="green")

    main = skhdrc.read_text() if skhdrc.exists() else ""
    new = _adopt_skhdrc(main)
    if new != main:
        target = skhdrc.resolve()  # write through a symlink into a dotfiles repo rather than replacing it
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new)
        typer.secho(f"{target}: now loads {SKHD_FRAGMENT} (old `spark paste` bindings commented out)", fg="green")

    restart = _ensure_ghostty_applescript()
    subprocess.run([skhd, "--reload"], check=False)
    typer.secho(
        "skhd reloaded. Cmd-Shift-Opt-5 captures + ships; then Cmd-V in a Spark Ghostty tab pastes the remote path, Cmd-V elsewhere the image."
        + (" Restart Ghostty first (AppleScript was just enabled)." if restart else ""),
        fg="green",
    )


# --------------------------------------------------------------------------- chrome


def _chrome_up(c: cfg.Config) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{c.chrome_port}/json/version", timeout=1):
            return True
    except OSError:
        return False


def _launch_chrome(c: cfg.Config, url: str | None) -> None:
    binary = (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        if platform.system() == "Darwin"
        else "google-chrome"
    )
    cmd = [
        binary,
        f"--remote-debugging-port={c.chrome_port}",
        f"--user-data-dir={c.chrome_profile}",
        "--no-first-run",
        "--no-default-browser-check",
        url or f"http://{c.host}:3001",
    ]
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


@app.command()
def chrome(
    url: str = typer.Argument(None, help="initial URL; default = the Spark's dev server over the tailnet"),
) -> None:
    """Launch a laptop Chrome with remote debugging on the configured port and a dedicated profile (Chrome >= 136 refuses debugging on the default profile). `spark ssh`/`tmux`/`mosh` do this for you when it isn't running. Dev servers run ON the Spark, so pages are reached by its tailnet address, not localhost."""
    c = cfg.load()
    _launch_chrome(c, url)
    typer.echo(f"Chrome listening on 127.0.0.1:{c.chrome_port}; the `spark tunnel` agent carries it to the Spark.")


# --------------------------------------------------------------------------- tunnel
#
# The Chrome reverse forward used to ride on whichever `spark ssh` opened first, so closing that tab
# -- or the laptop sleeping -- took the browser away from every agent on the box, and a dead
# session kept the remote port bound so the next one couldn't take it (silently, under
# LogLevel=ERROR). A dedicated `ssh -N` owned by launchd fixes both: it is nobody's terminal, it
# exits within ~45s of the link dying (ServerAlive), and launchd restarts it. ExitOnForwardFailure
# makes a still-held remote port a retry instead of a zombie tunnel that forwards nothing.

# One agent per box: `com.spar-cli.chrome-tunnel.<box>`. The un-suffixed label is what a single-box
# install created; it is still honoured for the box it points at until `spark tunnel install` replaces it.
TUNNEL_LABEL = "com.spar-cli.chrome-tunnel"
LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"
LEGACY_TUNNEL_PLIST = LAUNCH_AGENTS / f"{TUNNEL_LABEL}.plist"


def _legacy_tunnel_targets(c: cfg.Config) -> bool:
    import plistlib

    if not LEGACY_TUNNEL_PLIST.exists():
        return False
    try:
        argv = plistlib.loads(LEGACY_TUNNEL_PLIST.read_bytes()).get("ProgramArguments", [])
    except (OSError, ValueError, plistlib.InvalidFileException):
        return False
    return c.target in argv


def _tunnel_label(c: cfg.Config) -> str:
    label = f"{TUNNEL_LABEL}.{c.name}"
    if not (LAUNCH_AGENTS / f"{label}.plist").exists() and _legacy_tunnel_targets(c):
        return TUNNEL_LABEL
    return label


def _tunnel_plist(c: cfg.Config) -> Path:
    return LAUNCH_AGENTS / f"{_tunnel_label(c)}.plist"


def _tunnel_log(c: cfg.Config) -> Path:
    return Path.home() / "Library" / "Logs" / f"spark-chrome-tunnel-{c.name}.log"


tunnel_app = typer.Typer(
    no_args_is_help=True,
    help="The persistent Chrome debug tunnel (a launchd agent) that lets agents on the Spark drive this laptop's Chrome.",
)
app.add_typer(tunnel_app, name="tunnel")


def _tunnel_argv(c: cfg.Config) -> list[str]:
    return [
        "/usr/bin/ssh",
        "-N",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ConnectTimeout=10",
        *KEEPALIVE_OPTS,
        "-p",
        str(c.port),
        *_conn_opts(c, mux=False),
        "-R",
        f"{c.box_chrome_port}:127.0.0.1:{c.chrome_port}",
        c.target,
    ]


def _launchd_domain() -> str:
    return f"gui/{os.getuid()}"


def _tunnel_running(c: cfg.Config) -> bool:
    out = subprocess.run(
        ["launchctl", "print", f"{_launchd_domain()}/{_tunnel_label(c)}"], check=False, text=True, capture_output=True
    )
    return out.returncode == 0 and "state = running" in out.stdout


def _ensure_browser_path(c: cfg.Config) -> bool:
    """Make sure a Spark agent can reach a browser: start the debug Chrome if it isn't answering, and the tunnel agent if it's installed but stopped. Returns True when the caller must fall back to an inline -R (no agent installed, or not macOS)."""
    if not _chrome_up(c):
        _launch_chrome(c, None)
        typer.secho(f"started the debug Chrome on 127.0.0.1:{c.chrome_port}", fg="bright_black", err=True)
    if platform.system() != "Darwin" or not _tunnel_plist(c).exists():
        return True
    if not _tunnel_running(c):
        # kickstart without -k: starts it if stopped, never kills a healthy tunnel.
        subprocess.run(
            ["launchctl", "kickstart", f"{_launchd_domain()}/{_tunnel_label(c)}"], check=True, capture_output=True
        )
    return False


@tunnel_app.command("install")
def tunnel_install() -> None:
    """Install (or refresh) the launchd agent for this box (one per box; pick it with `spark -h <box>`). Runs at login and restarts after sleep / network changes. Re-run after changing host, port or key in the config."""
    _install_tunnel(cfg.load())


def _install_tunnel(c: cfg.Config) -> None:
    import plistlib

    if platform.system() != "Darwin":
        typer.secho(
            "launchd is macOS-only; elsewhere use `spark ssh` (inline forward) or a systemd user unit.",
            fg="red",
            err=True,
        )
        raise typer.Exit(1)
    domain = _launchd_domain()
    if _legacy_tunnel_targets(c):
        # Replaced by the per-box agent below.
        subprocess.run(["launchctl", "bootout", f"{domain}/{TUNNEL_LABEL}"], check=False, capture_output=True)
        LEGACY_TUNNEL_PLIST.unlink(missing_ok=True)
    label = f"{TUNNEL_LABEL}.{c.name}"
    plist_path, log = LAUNCH_AGENTS / f"{label}.plist", _tunnel_log(c)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    log.parent.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": label,
        "ProgramArguments": _tunnel_argv(c),
        "RunAtLoad": True,
        "KeepAlive": True,
        # Retry pace while the Spark is unreachable or a dead session still holds the remote port.
        "ThrottleInterval": 15,
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }
    # bootout of a not-loaded agent is an expected "no such process"; the bootstrap below is what must succeed.
    subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], check=False, capture_output=True)
    plist_path.write_bytes(plistlib.dumps(plist))
    _run(["launchctl", "bootstrap", domain, str(plist_path)])
    typer.secho(
        f"installed {plist_path.name}: laptop :{c.chrome_port} -> {c.name} 127.0.0.1:{c.box_chrome_port}; log: {log}",
        fg="green",
    )


@tunnel_app.command("status")
def tunnel_status() -> None:
    """Check every hop an agent's browser call takes: laptop Chrome, the tunnel agent, and 127.0.0.1:<port> as seen FROM the Spark."""
    c = cfg.load()
    ok = True
    chrome_ok = _chrome_up(c)
    typer.secho(
        f"laptop Chrome on :{c.chrome_port}: {'up' if chrome_ok else 'NOT RUNNING (spark chrome)'}",
        fg="green" if chrome_ok else "red",
    )
    ok &= chrome_ok
    if platform.system() == "Darwin":
        installed = _tunnel_plist(c).exists()
        running = installed and _tunnel_running(c)
        state = (
            "running"
            if running
            else ("installed but NOT running (see log)" if installed else "not installed (spark tunnel install)")
        )
        typer.secho(f"tunnel agent ({_tunnel_label(c)}): {state}", fg="green" if running else "red")
        ok &= running
    probe = subprocess.run(
        [
            *_ssh_base(c),
            _bash(
                f"curl --silent -m 3 -o /dev/null -w '%{{http_code}}' http://127.0.0.1:{c.box_chrome_port}/json/version"
            ),
        ],
        check=False,
        text=True,
        capture_output=True,
    )
    remote_ok = probe.stdout.strip() == "200"
    typer.secho(
        f"{c.name} -> 127.0.0.1:{c.box_chrome_port}: {'answers' if remote_ok else 'NO ANSWER'}",
        fg="green" if remote_ok else "red",
    )
    ok &= remote_ok
    if not ok:
        raise typer.Exit(1)


@tunnel_app.command("uninstall")
def tunnel_uninstall() -> None:
    """Stop this box's agent and remove its plist; `spark ssh` falls back to the inline forward."""
    c = cfg.load()
    label = _tunnel_label(c)
    subprocess.run(["launchctl", "bootout", f"{_launchd_domain()}/{label}"], check=False, capture_output=True)
    _tunnel_plist(c).unlink(missing_ok=True)
    typer.secho(f"tunnel agent {label} removed", fg="green")


# --------------------------------------------------------------------------- files


def _rehome(path: str, local_home: str, remote_home: str) -> str:
    """Map a path the user typed onto the box's filesystem.

    Your shell expands `~` to YOUR home before this CLI ever sees the argument, so `~/src/x`
    arrives as `/Users/<you>/src/x` -- a path that exists only on the laptop. Anything under the
    laptop's home therefore means the same place under the box's home. A literal `~` (quoted, so
    the shell left it alone) is resolved here too, because every remote use is shlex-quoted and a
    quoted `~` would otherwise be taken as a directory literally named "~".
    """
    if path == "~" or path.startswith("~/"):
        return remote_home + path[1:]
    if path == local_home or path.startswith(local_home + "/"):
        return remote_home + path[len(local_home) :]
    return path


@app.command()
def pull(src: str, dest: Path = typer.Argument(Path("."), help="local path")) -> None:
    """rsync a remote file/dir from the Spark. `~` and paths under your laptop's home are re-homed to the box's, so `spark pull ~/src/x .` does what it looks like."""
    c = cfg.load()
    src = _rehome(src, str(Path.home()), _remote_home(c))
    _run([*_rsync(c), "-az", "--progress", f"{c.target}:{src}", str(dest)])


# Architecture-specific or regenerable: rebuilt on the Spark (`uv run sync`, `npm install`), never copied.
SYNC_EXCLUDES = [
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".ty_cache",
    ".next",
    ".turbo",
    "*.pyc",
    ".DS_Store",
    # Fleet worktrees (`uv run worktree new`) are throwaway checkouts, each with its own venv — 34 GB of them on one laptop.
    ".claude/worktrees",
    # Local emulator state and build output.
    "localstack-data",
    "dist",
]


@app.command()
def push(
    source: Path = typer.Argument(..., help="local file or directory"),
    target: str = typer.Argument(
        None, help="remote path; default = the same path relative to $HOME (~/src/foo -> ~/src/foo)"
    ),
    delete: bool = typer.Option(
        False,
        help="also delete remote files missing locally (off by default; repos already cloned there would otherwise be clobbered mid-work)",
    ),
    no_exclude: bool = typer.Option(False, help="copy venvs/node_modules/caches too (normally rebuilt on the Spark)"),
    dry_run: bool = typer.Option(False, help="show what would transfer"),
) -> None:
    """Mirror a local path onto the Spark (resumable; caches and venvs excluded), then re-point any copied symlinks that target the laptop's absolute home at the Spark's home. `spark push ~/src` moves everything. The inverse is `spark pull`; `spark sync <tool>` is for tool state, not paths."""
    c = cfg.load()
    source = source.expanduser().resolve()
    if not source.exists():
        raise typer.BadParameter(f"{source} does not exist")
    local_home = str(Path.home())
    remote_home = _remote_home(c)
    if target is None:
        if not source.is_relative_to(local_home):
            raise typer.BadParameter("source is outside $HOME; pass an explicit target")
        target = "~/" + source.relative_to(local_home).as_posix()
    target = _rehome(target, local_home, remote_home)
    # Trailing slash on a directory = copy its contents INTO target, so ~/src -> ~/src is a mirror, not ~/src/src.
    src_arg = f"{source}/" if source.is_dir() else str(source)
    cmd = [*_rsync(c), "-az", "--progress", "--partial", "--human-readable"]
    if not no_exclude:
        for pattern in SYNC_EXCLUDES:
            cmd += ["--exclude", pattern]
    if delete:
        cmd.append("--delete")
    if dry_run:
        cmd += ["--dry-run", "--itemize-changes"]
    _remote(c, f"mkdir -p {shlex.quote(target if source.is_dir() else str(Path(target).parent))}")
    cmd += [src_arg, f"{c.target}:{target}"]
    _run(cmd)
    if dry_run or not source.is_dir():
        return
    # rsync -a preserves symlinks verbatim, so `_fe -> /Users/<me>/src/...` is dangling on Linux until re-homed.
    fix = (
        f"find {shlex.quote(target)} -type l -lname {shlex.quote(local_home + '/*')} -print0 | "
        f'while IFS= read -r -d \'\' l; do t=$(readlink "$l"); ln -sfn "{remote_home}${{t#{local_home}}}" "$l"; echo "relinked $l"; done'
    )
    _remote(c, fix)
    typer.secho(f"{source} -> spark:{target}. Rebuild per-repo envs there: `uv run sync` / `npm install`.", fg="green")


# --------------------------------------------------------------------------- sync <tool>

# --------------------------------------------------------------------------- drive

drive_app = typer.Typer(
    no_args_is_help=True,
    help="Pull Google Drive folders straight onto the Spark with rclone (sign in first: `spark auth drive`).",
)
app.add_typer(drive_app, name="drive")

DRIVE_LOG_DIR = ".cache/spark-drive"


def _drive_folder_id(ref: str) -> str:
    """A folder id from a Drive URL (.../folders/<id>?usp=...) or a bare id."""
    import re

    m = re.search(r"/folders/([A-Za-z0-9_-]+)", ref)
    folder = m.group(1) if m else ref
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,}", folder):
        typer.secho(f"not a Drive folder URL or id: {ref}", fg="red", err=True)
        raise typer.Exit(2)
    return folder


def _remote_path(path: str) -> str:
    """A destination for double-quoting in a remote script. Same mapping as push/pull (`_rehome`): the local shell has usually already expanded `~` to /Users/<you>, so anything under this laptop's home lands under the box's $HOME, which the remote shell expands."""
    return _rehome(path, str(Path.home()), "$HOME")


@drive_app.command("pull")
def drive_pull(
    folder: str = typer.Argument(..., help="Drive folder URL or id (a folder shared with you works)"),
    dest: str = typer.Argument(
        ..., help="destination directory ON THE SPARK, e.g. ~/spark-ml/ivans-ft/pierce_assurely"
    ),
    remote: str = typer.Option("gdrive", help="rclone remote (see `spark auth drive`)"),
    transfers: int = typer.Option(8, help="parallel file transfers"),
    dry_run: bool = typer.Option(False, "--dry-run", help="list what would be copied, copy nothing"),
) -> None:
    """Copy a Drive folder onto the Spark in a detached tmux session, so it survives this terminal closing. `rclone copy` is idempotent: re-running resumes and fetches only what's missing or changed. Watch it with `spark drive status`."""
    c = cfg.load()
    fid = _drive_folder_id(folder)
    session = f"drive-{fid[:8]}"
    log = f"$HOME/{DRIVE_LOG_DIR}/{fid}.log"
    rdest = _remote_path(dest)
    rc = [
        "rclone", "copy", f"{remote}:", f'"{rdest}"', f"--drive-root-folder-id={fid}",
        f"--transfers={transfers}", "--checkers=16", "--stats=30s", "--stats-one-line",
        "--log-level=INFO", f'--log-file="{log}"',
    ]  # fmt: skip
    if dry_run:
        rc.append("--dry-run")
    # The tmux session ends when rclone does; the exit code is appended so `status` can tell done from failed.
    job = REMOTE_PATH + f'{" ".join(rc)}; echo "rclone exited $?" >> "{log}"'
    script = (
        f'mkdir -p "$HOME/{DRIVE_LOG_DIR}" "{rdest}" || exit 1; '
        f"rclone about {shlex.quote(remote + ':')} >/dev/null "
        f"|| {{ echo 'rclone remote {remote} is not signed in: run spark auth drive' >&2; exit 3; }}; "
        f"tmux has-session -t {session} 2>/dev/null && {{ echo 'already running: {session}'; exit 0; }}; "
        f"tmux new-session -d -s {session} {shlex.quote(_bash(job))} && "
        f'echo "started tmux session {session}; log {log}"'
    )
    # The remote script already printed why it stopped; pass its exit code on without a traceback.
    result = _run([*_ssh_base(c), _bash(REMOTE_PATH + script, login=True)], check=False)
    raise typer.Exit(result.returncode)


@drive_app.command("status")
def drive_status(lines: int = typer.Option(3, help="log lines per job")) -> None:
    """Every pull's progress: running or finished (with rclone's exit code) and its latest stats lines."""
    c = cfg.load()
    script = (
        f'found=0; for f in "$HOME/{DRIVE_LOG_DIR}"/*.log; do [ -e "$f" ] || continue; found=1; '
        'id=$(basename "$f" .log); s="drive-${id:0:8}"; '
        'if tmux has-session -t "$s" 2>/dev/null; then st=running; '
        'else st=$(grep -o "rclone exited [0-9]*" "$f" | tail -1); st=${st:-stopped}; fi; '
        'echo "== $id  [$st]"; '
        f'grep -E ", ETA |ERROR|rclone exited" "$f" | tail -{lines}; done; '
        '[ "$found" = 1 ] || echo "no drive pulls yet"'
    )
    _remote(c, script)


sync_app = typer.Typer(
    no_args_is_help=True,
    help="Keep a tool's state in step between the laptop and the Spark: `spark sync claude`, `spark sync dotfiles` (sparkbar + its sampler service, tmux-osc52, starship.toml). One subcommand per tool — editors and other agents get their own as they are needed. For plain files and directories use `spark push` / `spark pull` instead.",
)
app.add_typer(sync_app, name="sync")


CLAUDE_FILES = ["CLAUDE.md", "settings.json", "keybindings.json", "RTK.md"]
# The chrome-devtools MCP on the Spark talks to the laptop's Chrome through the `spark tunnel` reverse forward.
CHROME_DEVTOOLS_MCP = (
    "claude mcp remove --scope user chrome-devtools >/dev/null 2>&1; "
    "claude mcp add --scope user chrome-devtools -- "
    "npx -y chrome-devtools-mcp@latest --browser-url=http://127.0.0.1:{port}"
)


def _remote_home(c: cfg.Config) -> str:
    # Plain bash (no login shell) so nothing in ~/.profile can pollute the captured value.
    return _run([*_ssh_base(c), _bash('printf %s "$HOME"')], capture=True).stdout.strip()


def _spark_settings_overrides(text: str) -> str:
    """Spark-only tweaks to the laptop settings.json. The chrome-devtools PLUGIN launches its own Chrome, which the Spark doesn't have; there a user-scope `chrome-devtools` MCP server with `--browser-url=http://127.0.0.1:9222` (the `spark tunnel` forward to the laptop's `spark chrome`) takes its place, so the plugin is disabled to avoid two servers with one name."""
    settings = json.loads(text)
    plugins = settings.setdefault("enabledPlugins", {})
    for key in list(plugins):
        if key.startswith("chrome-devtools-mcp@"):
            plugins[key] = False
    return json.dumps(settings, indent=2) + "\n"


def _memory_dir_name(project_path: str) -> str:
    # Claude Code keys ~/.claude/projects/<dir> by the absolute project path with '/' -> '-'.
    return project_path.replace("/", "-")


def _merge_memory(c: cfg.Config, local_mem: Path, remote_mem: str) -> None:
    """Merge the project memory dir both ways, whichever direction the sync runs.

    It used to be mirrored with --delete, which is only safe while one machine is the sole writer.
    Agents on BOTH machines write memories, so the dirs drift (observed 2026-09-26: 113 notes on the
    box, 98 here), and a mirror in either direction silently deleted the other side's notes. Now:
    notes are copied both ways, --update so the newer copy of a note wins and nothing is ever
    deleted; the MEMORY.md index -- which both sides append to -- is merged as a union of lines
    (this side's order first, then lines only the other side has). Removing a memory is therefore
    a deliberate act on both machines, never a side effect of syncing.
    """
    local_mem.mkdir(parents=True, exist_ok=True)
    _remote(c, f"mkdir -p {shlex.quote(remote_mem)}")
    notes = [*_rsync(c), "-az", "--update", "--exclude=MEMORY.md"]
    _run([*notes, f"{local_mem}/", f"{c.target}:{remote_mem}/"])
    _run([*notes, f"{c.target}:{remote_mem}/", f"{local_mem}/"])

    index = local_mem / "MEMORY.md"
    ours = index.read_text().splitlines() if index.exists() else []
    fetched = _run([*_ssh_base(c), _bash(f"cat {shlex.quote(remote_mem)}/MEMORY.md 2>/dev/null || true")], capture=True)
    seen = set(ours)
    theirs_only = [line for line in fetched.stdout.splitlines() if line.strip() and line not in seen]
    merged = "\n".join([*ours, *theirs_only]) + "\n"
    index.write_text(merged)
    _run([*_ssh_base(c), _bash(f"cat > {shlex.quote(remote_mem)}/MEMORY.md")], stdin=merged)
    if theirs_only:
        typer.secho(f"MEMORY.md: merged {len(theirs_only)} index line(s) from the box", fg="bright_black", err=True)


@sync_app.command("claude")
def sync_claude(
    project: str = typer.Option(
        None, help="project path relative to $HOME on both machines (default: claude_project from config)"
    ),
    direction: str = typer.Option("push", help="push (laptop -> Spark) or pull (Spark -> laptop)"),
    init: bool = typer.Option(
        False, "--init", help="also do the one-time Spark-side setup (register the chrome-devtools MCP), then push"
    ),
) -> None:
    """Copy Claude Code's state between the machines: the global config files and the project's memory dir (re-keyed for the other machine's absolute path). Past sessions are NOT copied: atuin's thread capture syncs them continuously through the self-hosted server on the Spark, and `atuin resume` (Ctrl+E) rebuilds any thread from either machine locally, including ones that went on separately on both. This is for setting up a new box, not routine use."""
    c = cfg.load()
    project = project or c.claude_project
    if direction not in {"push", "pull"}:
        raise typer.BadParameter("direction must be push or pull")
    if init and direction != "push":
        raise typer.BadParameter("--init sets up the Spark, so it only makes sense with --direction push")
    local_home = str(Path.home())
    remote_home = _remote_home(c)
    local_proj = Path(local_home) / ".claude" / "projects" / _memory_dir_name(f"{local_home}/{project}")
    remote_proj = f"{remote_home}/.claude/projects/{_memory_dir_name(f'{remote_home}/{project}')}"
    local_mem = local_proj / "memory"
    remote_mem = f"{remote_proj}/memory"
    if direction == "push":
        _remote(c, f"mkdir -p {shlex.quote(remote_mem)} ~/.claude")
        if init:
            _remote(c, CHROME_DEVTOOLS_MCP.format(port=c.box_chrome_port))
        for name in CLAUDE_FILES:
            path = Path(local_home) / ".claude" / name
            if not path.exists():
                continue
            # settings.json carries absolute paths (additionalDirectories, plugin roots); re-home them for the Spark.
            text = path.read_text().replace(local_home, remote_home)
            if name == "settings.json":
                text = _spark_settings_overrides(text)
            staged = Path(tempfile.gettempdir()) / f"spark-claude-{name}"
            staged.write_text(text)
            _run([*_scp(c), str(staged), f"{c.target}:~/.claude/{name}"])
        _merge_memory(c, local_mem, remote_mem)
    else:
        local_mem.mkdir(parents=True, exist_ok=True)
        for name in CLAUDE_FILES:
            _run([*_scp(c), f"{c.target}:~/.claude/{name}", str(Path(local_home) / ".claude" / name)], check=False)
        _merge_memory(c, local_mem, remote_mem)
    typer.secho(f"claude config and memory {direction}ed ({local_proj} <-> {remote_proj})", fg="green")


DOTFILES = Path(__file__).resolve().parent.parent / "dotfiles"
# Helpers the box's tmux calls, installed to ~/.local/bin exactly as the bootstrap does (same source files, same names).
DOTFILE_BINS = {
    "sparkbar.sh": "sparkbar",
    "tmux-osc52.sh": "tmux-osc52",
    "aws-sso-state.sh": "aws-sso-state",
    "gcp-auth-state.sh": "gcp-auth-state",
    "cc-slack.sh": "cc-slack",
    "cc-slack-card.sh": "cc-slack-card",
    "cc-slack-hook.sh": "cc-slack-hook",
    "cc-slack-wait.sh": "cc-slack-wait",
    "cc-slack-ask.sh": "cc-slack-ask",
}
# Called on both machines: the state scripts by the shared starship.toml, cc-slack by Claude Code's hooks.
LAPTOP_BINS = {
    "aws-sso-state.sh": "aws-sso-state",
    "gcp-auth-state.sh": "gcp-auth-state",
    **{f"{n}.sh": n for n in ("cc-slack", "cc-slack-card", "cc-slack-hook", "cc-slack-wait", "cc-slack-ask")},
}
# The bootstrap copies tmux.conf only when the box has none; sync pushes it unconditionally and re-sources it.
TMUX_CONF = "tmux.conf"
# Sampler for sparkbar's history; runs under the systemd user manager so it keeps sampling while no tmux client is attached.
SAMPLER_UNIT = "sparkbar-sampler.service"
STARSHIP_LINK = "~/.config/starship.toml"


@sync_app.command("dotfiles")
def sync_dotfiles() -> None:
    """Push the shell-chrome files to the Spark: `dotfiles/sparkbar.sh` and `dotfiles/tmux-osc52.sh` into the box's `~/.local/bin` (what the bootstrap installs, re-run without the rest of the bootstrap), and the laptop's starship.toml onto the box's; `aws-sso-state` is also installed into the LAPTOP's `~/.local/bin`, because the shared starship.toml calls it on both machines. starship.toml is a symlink into the `conf` checkout on BOTH machines, so each side is resolved with `readlink -f` and the real file is copied -- this pushes the laptop's WORKING TREE, not a commit; conf is dirty on both machines by design, and the two status indicators (sparkbar's cloud, starship's cloud) must agree, so they move together. Also pushes `dotfiles/tmux.conf` to `~/.tmux.conf` (the bootstrap only seeds it when absent) and re-sources it in the running server, then refreshes the status line so the new sparkbar shows on the next tick."""
    c = cfg.load()
    for src, name in DOTFILE_BINS.items():
        path = DOTFILES / src
        if not path.exists():
            raise typer.BadParameter(f"{path} missing -- is this an editable install of the spar-cli checkout?")
    local_starship = Path(STARSHIP_LINK).expanduser()
    if not local_starship.exists():
        raise typer.BadParameter(f"{local_starship} not found on the laptop")
    local_starship = local_starship.resolve()
    remote_starship = _run([*_ssh_base(c), _bash(f"readlink -f {STARSHIP_LINK}")], capture=True).stdout.strip()
    if not remote_starship:
        raise typer.BadParameter(f"{STARSHIP_LINK} not found on the Spark -- link it to the conf checkout first")

    local_bin = Path.home() / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    for src, name in LAPTOP_BINS.items():
        _run(["install", "-m", "755", str(DOTFILES / src), str(local_bin / name)])
    _remote(c, "mkdir -p ~/.local/bin")
    for src, name in DOTFILE_BINS.items():
        # scp onto the live path, then install-style mode: tmux re-reads the script each tick, so no restart.
        _run([*_scp(c), str(DOTFILES / src), f"{c.target}:~/.local/bin/{name}"])
    _remote(c, "chmod 755 " + " ".join(f"~/.local/bin/{n}" for n in DOTFILE_BINS.values()))
    _run([*_scp(c), str(local_starship), f"{c.target}:{remote_starship}"])
    _run([*_scp(c), str(DOTFILES / TMUX_CONF), f"{c.target}:~/.tmux.conf"])
    _remote(c, "mkdir -p ~/.config/systemd/user")
    _run([*_scp(c), str(DOTFILES / SAMPLER_UNIT), f"{c.target}:~/.config/systemd/user/{SAMPLER_UNIT}"])
    # Restart (not just enable) so a changed sparkbar.sh is what the loop runs from now on.
    _remote(
        c,
        f"systemctl --user daemon-reload && systemctl --user enable --now {SAMPLER_UNIT} && systemctl --user restart {SAMPLER_UNIT}",
    )
    _remote(c, "tmux source-file ~/.tmux.conf 2>/dev/null; tmux refresh-client -S 2>/dev/null; true")
    if not _install_claude_notify(c):
        typer.secho("Claude Code Slack hook/skill install reported a problem (see above)", fg="yellow")
    typer.secho(
        f"dotfiles pushed: {', '.join(DOTFILE_BINS.values())} -> ~/.local/bin, {SAMPLER_UNIT} (restarted), {local_starship} -> {remote_starship}",
        fg="green",
    )


# --------------------------------------------------------------------------- raycast

raycast_app = typer.Typer(
    no_args_is_help=True,
    help="The Raycast extension in raycast/: jump to Claude, open its agents view, start sessions, switch panes and repos -- all against the `spark layout` shape of the tmux session.",
)
app.add_typer(raycast_app, name="raycast")

RAYCAST_DIR = Path(__file__).resolve().parent.parent / "raycast"
# A second ssh alias, not the one in `spark`'s own options: multiplexed over a persistent master so a
# tmux command round-trips in ~40ms instead of a fresh handshake. Kept apart from `Host spark` so
# Zed/Rune/mosh sessions never share the socket.
CTL_HOST = "spark-ctl"
SSH_BLOCK_BEGIN = "# >>> spark raycast (regenerated by `spark raycast install`) >>>"
SSH_BLOCK_END = "# <<< spark raycast <<<"
GHOSTTY_CONFIG = Path.home() / "Library" / "Application Support" / "com.mitchellh.ghostty" / "config"
GHOSTTY_LINE = "macos-applescript = true"


def _ssh_control_block(c: cfg.Config) -> str:
    lines = [
        SSH_BLOCK_BEGIN,
        f"Host {CTL_HOST}",
        f"    Hostname {c.host}",
        f"    Port {c.port}",
        "    IdentitiesOnly yes",
        "    BatchMode yes",
        "    ConnectTimeout 5",
        "    ControlMaster auto",
        "    ControlPath ~/.ssh/cm-%r@%h:%p",
        "    ControlPersist 4h",
        *(f"    {o.replace('=', ' ')}" for o in KEEPALIVE_OPTS[1::2]),
    ]
    if c.user:
        lines.insert(2, f"    User {c.user}")
    if c.identity_file:
        lines.insert(3, f"    IdentityFile {c.identity_file}")
    return "\n".join([*lines, SSH_BLOCK_END]) + "\n"


def _replace_block(text: str, begin: str, end: str, block: str) -> str:
    start, stop = text.find(begin), text.find(end)
    if start >= 0 and stop > start:
        return text[:start] + block + text[stop + len(end) + 1 :]
    return text.rstrip("\n") + ("\n\n" if text.strip() else "") + block


def _register_raycast_extension() -> None:
    """`ray build` only writes files; the running Raycast app learns about a local extension from `ray develop`,
    which registers it and then sits watching for changes. The registration outlives the process, so run it
    until it reports the build, then stop it."""
    cmd = ["npx", "ray", "develop", "-I"]
    typer.secho("$ " + " ".join(cmd), fg="bright_black", err=True)
    proc = subprocess.Popen(cmd, cwd=RAYCAST_DIR, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    assert proc.stdout is not None
    built = False
    try:
        for line in proc.stdout:
            typer.echo(line.rstrip(), err=True)
            if "built extension successfully" in line:
                built = True
                break
            if "error" in line.lower() and "warn" not in line.lower():
                break
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    if not built:
        raise typer.BadParameter("ray develop did not report a successful build -- see the output above")


@raycast_app.command("install")
def raycast_install() -> None:
    """Set up everything the extension needs, idempotently: (1) the `spark-ctl` alias in ~/.ssh/config with ControlMaster, regenerated from the spark config; (2) `macos-applescript = true` in the Ghostty config, so Raycast can focus the mosh tab -- Ghostty must be restarted once after this; (3) `npm install` + `ray develop` in raycast/ until it reports the build, which registers the extension with the running Raycast (plain `ray build` writes files Raycast never notices). Re-run after editing the extension or changing host/port."""
    c = cfg.load()
    ssh_config = Path.home() / ".ssh" / "config"
    old = ssh_config.read_text() if ssh_config.exists() else ""
    ssh_config.parent.mkdir(mode=0o700, exist_ok=True)
    ssh_config.write_text(_replace_block(old, SSH_BLOCK_BEGIN, SSH_BLOCK_END, _ssh_control_block(c)))
    typer.secho(f"~/.ssh/config: Host {CTL_HOST} -> {c.target}:{c.port} (ControlMaster)", fg="green")

    _ensure_ghostty_applescript()

    if not (RAYCAST_DIR / "package.json").exists():
        raise typer.BadParameter(f"{RAYCAST_DIR} missing -- is this an editable install of the spar-cli checkout?")
    _run(["npm", "install", "--no-audit", "--no-fund"], cwd=RAYCAST_DIR)
    _register_raycast_extension()
    _run(["ssh", CTL_HOST, "true"], check=False)  # warm the control socket so the first Raycast call is fast
    typer.secho(
        "Raycast extension 'Spark' installed. Commands: Go to Claude, Claude Agents Page, Search Claude Agents, Search Claude Sessions, New Claude Session, Go to Shell Pane, Go to Repo, Open Ticket or PR. "
        f"Its tmux session preference defaults to c1; set it to tmux_session ({c.tmux_session}) if they differ.",
        fg="green",
    )


# --------------------------------------------------------------------------- boxes
#
# One laptop, several boxes: each is a [boxes.<name>] table in the config (see spar_cli/config.py).
# `spark -h <name> <verb>` scopes one command; `spark box use <name>` moves the default.

box_app = typer.Typer(
    no_args_is_help=True,
    help="Register boxes and pick the default: `spark box add mine --host 100.x.y.z --user me`, `spark box use mine`, `spark box list`. Any verb runs against another box with `spark -h <name> <verb>`.",
)
app.add_typer(box_app, name="box")


def _spark_cmd(c: cfg.Config, rest: str) -> str:
    """How to spell a follow-up command for this box: `-h <name>` only when it isn't the default."""
    raw = cfg.read_raw()
    scoped = len(cfg.box_names(raw)) > 1 and cfg.default_name(raw) != c.name
    return f"spark -h {c.name} {rest}" if scoped else f"spark {rest}"


def _show_box(c: cfg.Config) -> None:
    tunnel = "n/a"
    if platform.system() == "Darwin":
        tunnel = f"{_tunnel_label(c)} " + (
            "running"
            if _tunnel_running(c)
            else ("installed, stopped" if _tunnel_plist(c).exists() else "not installed")
        )
    rows = [
        ("box", c.name + ("  (default)" if cfg.default_name(cfg.read_raw()) == c.name else "")),
        ("ssh", f"{c.target} port {c.port}, key {c.identity_file}"),
        (
            "chrome",
            f"laptop :{c.chrome_port} -> box 127.0.0.1:{c.box_chrome_port}"
            + ("" if c.remote_chrome_port else "  (not chosen yet; `spark bootstrap --local` picks one)"),
        ),
        ("tunnel", tunnel),
        ("tmux", f"session {c.tmux_session}, project ~/{c.claude_project}"),
    ]
    for key, value in rows:
        typer.echo(f"{key:>7}  {value}")


@box_app.command("add")
def box_add(
    name: str = typer.Argument(..., help="short name you'll type: mine, grahams"),
    host: str = typer.Option(None, "--host", help="tailnet IP or MagicDNS name"),
    user: str = typer.Option(None, "--user", help="your account on the box (default: your local username)"),
    port: int = typer.Option(None, "--port", help="ssh port (default 2222)"),
    identity_file: str = typer.Option(None, "--identity-file", help="ssh key (default ~/.ssh/spark)"),
    tmux_session: str = typer.Option(None, "--tmux-session"),
    claude_project: str = typer.Option(None, "--claude-project", help="project path under $HOME on the box"),
    chrome_port: int = typer.Option(
        None, "--chrome-port", help="box-side port for your Chrome forward (default: picked from your uid)"
    ),
    default: bool = typer.Option(False, "--default", help="make it the default box"),
) -> None:
    """Register a box, or change one that exists (only the options you pass change). The first box becomes the default. A single-box config from before boxes existed is converted: if its host matches (or you pass no --host), it takes this name."""
    values = {
        "host": host,
        "user": user,
        "port": port,
        "identity_file": identity_file,
        "tmux_session": tmux_session,
        "claude_project": claude_project,
        "remote_chrome_port": chrome_port,
    }
    path = cfg.upsert_box(name, values, make_default=default)
    typer.secho(f"{path}: box {name!r} saved", fg="green")
    _show_box(cfg.load(name))
    if platform.system() == "Darwin" and _legacy_tunnel_targets(cfg.load(name)):
        typer.secho(
            f"Your existing Chrome tunnel agent still works; `spark -h {name} tunnel install` renames it per box.",
            fg="bright_black",
        )


@box_app.command("list")
def box_list() -> None:
    """Every registered box; * marks the default."""
    raw = cfg.read_raw()
    default = cfg.default_name(raw)
    names = cfg.box_names(raw)
    if not names:
        typer.echo("no boxes yet: spark box add <name> --host <tailnet-ip> --user <account>")
        return
    for name in names:
        c = cfg.load(name)
        tunnel = ""
        if platform.system() == "Darwin":
            tunnel = "tunnel up" if _tunnel_running(c) else "tunnel down"
        typer.echo(
            f"{'*' if name == default else ' '} {name:<12} {c.target}:{c.port:<6} chrome->{c.box_chrome_port:<6} {tunnel}"
        )


@box_app.command("show")
def box_show() -> None:
    """Details of the selected box (`spark -h <name>` with no verb does the same)."""
    _show_box(cfg.load())


@box_app.command("use")
def box_use(name: str) -> None:
    """Make NAME the default box for every command without -h."""
    cfg.set_default(name)
    typer.secho(f"default box: {name}", fg="green")
    if (RAYCAST_DIR / "package.json").exists():
        typer.secho(
            "The Raycast extension follows the box `spark raycast install` last ran for; re-run it to move it here.",
            fg="bright_black",
        )


@box_app.command("rm")
def box_rm(name: str) -> None:
    """Forget a box (its tunnel agent is removed too). Nothing on the box is touched."""
    c = cfg.load(name)
    if platform.system() == "Darwin" and _tunnel_plist(c).exists():
        label = _tunnel_label(c)
        subprocess.run(["launchctl", "bootout", f"{_launchd_domain()}/{label}"], check=False, capture_output=True)
        _tunnel_plist(c).unlink(missing_ok=True)
        typer.echo(f"removed tunnel agent {label}")
    cfg.remove_box(name)
    typer.secho(f"box {name!r} removed", fg="green")


# --------------------------------------------------------------------------- bootstrap
#
# Three tiers, because "set up a Spark" is three different jobs done by different people:
#   --box    once per machine, needs sudo: packages, sshd on 2222, keepalives, no-suspend, accounts.
#            Run by the box's admin. `--add-user` is how they let someone else in.
#   --user   once per account on the box, no sudo: toolchain under ~/.local, fish/prompt, the
#            chrome-devtools MCP on YOUR forward port. Everything here lives in $HOME, so a box
#            that is "already set up" by someone else still needs this for you.
#   --local  once per laptop per box: ssh key, mosh, key authorized, Chrome tunnel agent.
# --all runs local -> box -> user -> tunnel; for someone who isn't an admin the box tier only reports.

REPO = Path(__file__).resolve().parent.parent
KIT_REMOTE = ".local/share/spar-cli"  # under the box's $HOME
ADMIN_GROUPS = {"sudo", "admin", "wheel"}
# Box-side Chrome ports are allotted from here: 9222 + (uid - 1000), so the box's first account keeps 9222.
CHROME_BASE = 9222
CHROME_SPAN = 200


def _tcp_open(host: str, port: int, timeout: float = 4) -> bool:
    import socket

    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _key_login(c: cfg.Config) -> bool:
    return subprocess.run([*_ssh_base(c), "true"], check=False, capture_output=True).returncode == 0


def _ssh_any(c: cfg.Config, *, tty: bool = False) -> list[str]:
    """ssh that may prompt (password, Tailscale check) -- for the steps that run before your key works.
    ControlMaster=auto still applies, so one successful prompt carries every hop after it."""
    return ["ssh", *(["-t"] if tty else []), "-o", "ConnectTimeout=10", "-p", str(c.port), *_conn_opts(c), c.target]


def _push_kit(c: cfg.Config) -> None:
    """bootstrap/ and dotfiles/ together, so the scripts find their dotfiles at ../dotfiles."""
    for sub in ("bootstrap", "dotfiles"):
        if not (REPO / sub).is_dir():
            raise typer.BadParameter(f"{REPO / sub} missing -- is this an editable install of the spar-cli checkout?")
    _run([*_ssh_any(c), _bash(f"mkdir -p ~/{KIT_REMOTE}")])
    _run(
        [
            *_rsync(c),
            "-a",
            "--delete",
            "--exclude",
            "__pycache__",
            str(REPO / "bootstrap"),
            str(REPO / "dotfiles"),
            f"{c.target}:{KIT_REMOTE}/",
        ]
    )


def _box_listeners(c: cfg.Config) -> tuple[int, dict[int, set[int]]]:
    """(my uid on the box, {port: uids listening on it}) for the Chrome port range on the box's loopback."""
    import re

    script = (
        f"id -u; ss -Hltne '( sport >= :{CHROME_BASE} and sport < :{CHROME_BASE + CHROME_SPAN} )' 2>/dev/null || true"
    )
    out = _run([*_ssh_base(c), _bash(script)], capture=True).stdout.splitlines()
    uid = int(out[0].strip())
    held: dict[int, set[int]] = {}
    for line in out[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        port = int(parts[3].rsplit(":", 1)[1])
        owner = re.search(r"\buid:(\d+)", line)
        held.setdefault(port, set()).add(int(owner.group(1)) if owner else -1)
    return uid, held


def _resolve_box_chrome_port(c: cfg.Config) -> cfg.Config:
    """Give this account a box-side Chrome port nobody else on the box holds, and save it. The box's
    loopback is shared: on the same port, one user's chrome-devtools MCP drives ANOTHER user's
    browser, with their sign-ins. Keeps a port already chosen; keeps the laptop port if your own
    tunnel already holds it there (a box set up before ports were per-user)."""
    from dataclasses import replace

    uid, held = _box_listeners(c)

    def free(port: int) -> bool:
        return held.get(port, set()) <= {uid}

    if c.remote_chrome_port:
        if free(c.remote_chrome_port):
            return c
        typer.secho(
            f"{c.name}: port {c.remote_chrome_port} is held by another account; choosing a new one", fg="yellow"
        )
    if not c.remote_chrome_port and held.get(c.chrome_port) == {uid}:
        choice = c.chrome_port
    else:
        choice = CHROME_BASE + min(max(0, uid - 1000), CHROME_SPAN - 1)
        while not free(choice):
            choice += 1
    cfg.set_box_value(c.name, "remote_chrome_port", choice)
    typer.secho(f"{c.name}: your Chrome forward lands on the box's 127.0.0.1:{choice} (saved)", fg="green")
    return replace(c, remote_chrome_port=choice)


def _run_on_box_detached(c: cfg.Config, tag: str, script: str, env: dict[str, str], log: str) -> int:
    """Run a kit script on the box so a dropped connection doesn't kill it, and follow its log until it
    exits. Re-running while it's still going just follows the existing run."""
    envs = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    job = f'{envs} bash "$HOME/{KIT_REMOTE}/bootstrap/{script}" > "$0" 2>&1; echo $? > "$1"'
    remote = f"""
mkdir -p ~/.cache/spar-cli; P=~/.cache/spar-cli/{tag}.pid; R=~/.cache/spar-cli/{tag}.rc; L=~/{log}
if [ -f "$P" ] && kill -0 "$(cat "$P")" 2>/dev/null; then
  echo "== {script} is already running on the box; following its log"
else
  rm -f "$R"; : > "$L"
  nohup bash -c {shlex.quote(job)} "$L" "$R" </dev/null >/dev/null 2>&1 &
  echo $! > "$P"
fi
tail -n +1 -F --pid="$(cat "$P")" "$L" 2>/dev/null
exit "$(cat "$R" 2>/dev/null || echo 1)"
"""
    typer.secho(f"== {script} on {c.name} (log ~/{log})", bold=True)
    # Not through _run: the echoed wrapper would bury the log it is about to stream.
    rc = subprocess.run([*_ssh_base(c), _bash(REMOTE_PATH + remote, login=True)], check=False).returncode
    if rc == 255:
        typer.secho(
            f"Lost the connection; {script} keeps running on the box. Re-run the same command to follow it.",
            fg="yellow",
        )
    return rc


def _local_prepare(c: cfg.Config) -> bool:
    """Key, mosh, laptop helpers, and getting the key authorized. False when the box won't let us in yet."""
    import getpass
    import shutil
    import socket
    from dataclasses import replace

    typer.secho(f"== local: this laptop -> {c.name}", bold=True)
    key = Path(c.identity_file).expanduser()
    pub = Path(f"{key}.pub")
    if not key.exists():
        key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # No passphrase: the tunnel agent runs under launchd with BatchMode and no agent to ask.
        _run(
            [
                "ssh-keygen",
                "-q",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                f"spark {getpass.getuser()}@{socket.gethostname()}",
                "-f",
                str(key),
            ]
        )
    typer.echo(f"  key      {key}")
    if shutil.which("mosh"):
        typer.echo("  mosh     installed")
    elif shutil.which("brew"):
        _run(["brew", "install", "mosh"])
    else:
        typer.secho("  mosh     missing and no Homebrew; install mosh for `spark mosh`", fg="yellow")
    local_bin = Path.home() / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    for src, name in LAPTOP_BINS.items():
        _run(["install", "-m", "755", str(DOTFILES / src), str(local_bin / name)])

    if _key_login(c):
        typer.echo(f"  access   key login to {c.target}:{c.port} works")
        return True
    for port in dict.fromkeys([c.port, 22]):
        if not _tcp_open(c.host, port):
            continue
        typer.secho(f"  access   your key isn't authorized on {c.target}:{port} yet.", fg="yellow")
        if not typer.confirm(
            f"  Copy it now with ssh-copy-id on port {port}? (needs your password on the box, or Tailscale SSH)",
            default=True,
        ):
            break
        rc = _run(["ssh-copy-id", "-i", str(pub), "-p", str(port), "-o", "ConnectTimeout=10", c.target], check=False)
        if rc.returncode == 0 and _key_login(replace(c, port=port)):
            if port != c.port:
                typer.secho(f"  access   key works on port {port}; port {c.port} comes from the box tier", fg="yellow")
            else:
                typer.echo(f"  access   key login to {c.target}:{c.port} works")
            return True
        break
    typer.secho(
        f"\nThe box doesn't accept your key yet. Send the box's admin {pub} and ask them to run:\n"
        f"  spark -h <their name for the box> bootstrap --box --add-user {c.user} --pubkey {pub.name}\n"
        f"Then: {_spark_cmd(c, 'bootstrap --all')}",
        fg="yellow",
    )
    return False


def _local_finish(c: cfg.Config) -> cfg.Config:
    """Chrome forward: pick the box-side port, install the per-box tunnel agent, start the debug Chrome."""
    c = _resolve_box_chrome_port(c)
    if platform.system() == "Darwin":
        _install_tunnel(c)
        _ensure_browser_path(c)
    return c


def _box_tier(c: cfg.Config, *, add_user: str | None, pubkey: Path | None, required: bool) -> bool:
    """The sudo tier. Connects on port 22 if the configured port isn't up yet (it's what this tier sets up)."""
    from dataclasses import replace

    typer.secho(f"== box: {c.name} (machine-wide, sudo)", bold=True)
    conn = c
    if not _key_login(c) and c.port != 22 and not _tcp_open(c.host, c.port) and _tcp_open(c.host, 22):
        typer.secho(
            f"  port {c.port} isn't up yet; connecting on 22 (may ask for a password or a Tailscale check)", fg="yellow"
        )
        conn = replace(c, port=22)
    groups = set(_run([*_ssh_any(conn), "id -nG"], capture=True).stdout.split())
    admin = bool(groups & ADMIN_GROUPS)
    env: dict[str, str] = {}
    if not admin:
        if required:
            typer.secho(f"{c.user} isn't an admin on {c.name}: the box tier needs the box's owner.", fg="red")
            raise typer.Exit(3)
        typer.secho(f"  {c.user} isn't an admin here, so this only checks what the owner has set up", fg="bright_black")
        env["CHECK_ONLY"] = "1"
    if add_user:
        env["ADD_USER"] = add_user
        if pubkey:
            text = pubkey.expanduser().read_text().strip()
            if "\n" in text or not text.startswith(("ssh-", "ecdsa-", "sk-")):
                raise typer.BadParameter(f"{pubkey} doesn't look like one ssh public key")
            env["PUBKEY"] = text
    _push_kit(conn)
    envs = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    rc = _run(
        [*_ssh_any(conn, tty=True), _bash(f'{envs} bash "$HOME/{KIT_REMOTE}/bootstrap/spark_box.sh"', login=True)],
        check=False,
    ).returncode
    if rc != 0:
        typer.secho(f"box tier failed (exit {rc})", fg="red")
        raise typer.Exit(rc)
    if add_user:
        typer.secho(
            f"\n{add_user} can now log in with that key. Tell them: register this box with\n"
            f"  spark box add <name> --host {c.host} --user {add_user}\n"
            f"then run `spark -h <name> bootstrap --all`.",
            fg="green",
        )
    return admin


def _user_tier(
    c: cfg.Config,
    *,
    conf_repo: str | None,
    fish: bool | None,
    skip_repos: bool = False,
    replace_tmux_conf: bool = False,
    signins: bool = True,
) -> cfg.Config:
    typer.secho(f"== user: {c.target} (your account, no sudo)", bold=True)
    if not _key_login(c):
        typer.secho(
            f"Can't log in to {c.target}:{c.port} with {c.identity_file}. Run `{_spark_cmd(c, 'bootstrap --local')}` first.",
            fg="red",
        )
        raise typer.Exit(1)
    before = c.box_chrome_port
    c = _resolve_box_chrome_port(c)
    if c.box_chrome_port != before and platform.system() == "Darwin" and _tunnel_plist(c).exists():
        _install_tunnel(c)  # the agent still forwards to the old port
    _push_kit(c)
    env = {"CHROME_PORT": str(c.box_chrome_port)}
    if conf_repo:
        env["CONF_REPO"] = conf_repo
    if skip_repos:
        env["SKIP_REPOS"] = "1"
    if replace_tmux_conf:
        env["TMUX_CONF_REPLACE"] = "1"
    if _run_on_box_detached(c, "bootstrap", "spark_bootstrap.sh", env, "bootstrap.log") != 0:
        typer.secho("spark_bootstrap.sh failed; the log above (and ~/bootstrap.log on the box) says where.", fg="red")
        raise typer.Exit(1)
    probe = _run(
        [
            *_ssh_base(c),
            _bash(
                REMOTE_PATH
                + (
                    "command -v fish >/dev/null && echo fish; "
                    "[ -d ~/tools/conf ] || [ -d ~/src/conf ] && echo conf; "
                    "[ -s ~/.claude/.credentials.json ] && echo claude; "
                    "gh auth status >/dev/null 2>&1 && echo gh; "
                    "true"
                ),
                login=True,
            ),
        ],
        capture=True,
    ).stdout.split()
    if fish is None:
        fish = "fish" in probe
    if fish:
        if "fish" not in probe:
            typer.secho("fish isn't installed on the box (box tier); skipping the shell setup", fg="yellow")
        else:
            _run_on_box_detached(c, "fish", "spark_fish.sh", {}, "bootstrap-fish.log")
    _stamp_box(c)
    if not signins:
        return c
    todo = []
    if "claude" not in probe:
        todo.append((_spark_cmd(c, "auth claude"), "sign the box's Claude Code in (opens your browser)"))
    if "gh" not in probe:
        todo.append((_spark_cmd(c, "ssh") + "  then: gh auth login --web --insecure-storage", "GitHub on the box"))
    todo.append((_spark_cmd(c, "auth aws"), "if you use AWS: SSO from this laptop, pushed to the box"))
    todo.append((_spark_cmd(c, "sync claude"), "your Claude config + project memory, from this laptop"))
    typer.secho("\nSign-ins only you can do:", bold=True)
    for cmd, why in todo:
        typer.echo(f"  {cmd:<58} # {why}")
    return c


@app.command()
def bootstrap(
    all_: bool = typer.Option(False, "--all", help="everything: local, box (checks only if you're not an admin), user"),
    box: bool = typer.Option(False, "--box", help="machine-wide setup with sudo (the box admin, once per box)"),
    user: bool = typer.Option(
        False, "--user", help="your account on the box: toolchain, shell, MCP (once per account)"
    ),
    local: bool = typer.Option(False, "--local", help="this laptop: key, mosh, key authorized, Chrome tunnel"),
    add_user: str = typer.Option(None, "--add-user", help="with --box: create this account on the box"),
    pubkey: Path = typer.Option(None, "--pubkey", help="with --add-user: their public key file to authorize"),
    conf_repo: str = typer.Option(None, "--conf-repo", help="with --user: your dotfiles repo to clone and link"),
    fish: bool = typer.Option(
        None, "--fish/--no-fish", help="with --user: shell setup (default: if fish is on the box)"
    ),
) -> None:
    """Set up a box, your account on it, and this laptop -- each idempotent, safe to re-run.

    \b
    New box, you own it:          spark box add mine --host <ip> --user <you>; spark bootstrap --all
    Someone else's box, you:      spark box add theirs --host <ip> --user <you>; spark -h theirs bootstrap --local
                                  (send the printed key to the owner), then spark -h theirs bootstrap --all
    Someone else's box, the owner: spark bootstrap --box --add-user <them> --pubkey <their key.pub>
    """
    if not (all_ or box or user or local):
        import inspect

        typer.echo(inspect.cleandoc(bootstrap.__doc__ or "").replace("\b\n", "") + "\n")
        typer.secho("Pick a tier: --all, --box, --user or --local.", fg="red")
        raise typer.Exit(2)
    if (add_user and not (box or all_)) or (pubkey and not add_user):
        raise typer.BadParameter("--add-user goes with --box, and --pubkey with --add-user")
    c = cfg.load()
    if (all_ or local) and not _local_prepare(c):
        raise typer.Exit(1)
    if all_ or box:
        _box_tier(c, add_user=add_user, pubkey=pubkey, required=box)
    if all_ or user:
        c = _user_tier(c, conf_repo=conf_repo, fish=fish)
    if all_ or local:
        if not _key_login(c):
            typer.secho(f"Skipped the Chrome tunnel: no key login to {c.target}:{c.port} yet.", fg="yellow")
            raise typer.Exit(1)
        c = _local_finish(c)
    typer.secho(f"\nReady: {_spark_cmd(c, 'mosh --tmux')}", fg="green", bold=True)


# --------------------------------------------------------------------------- update
#
# After `git pull`, the CLI itself is already current (editable install), but everything it put
# somewhere else is not: the helpers in the box's ~/.local/bin, ~/.tmux.conf and the bar, tools
# added since (gcloud), the laptop helpers the prompt calls, tunnel agents whose arguments changed.
# `spark update` re-applies all of it, idempotently and without the slow repo steps of a bootstrap,
# and stamps each box with the spar-cli commit it came from so `spark mosh`/`tmux` can say when a
# box is behind.

BOX_VERSION = ".local/share/spar-cli-state/version"  # under the box's $HOME; outside the kit, which is replaced
DEPS_STAMP = Path.home() / ".cache" / "spar-cli" / "deps.sha"


def _git(*args: str) -> str:
    out = subprocess.run(["git", "-C", str(REPO), *args], check=False, text=True, capture_output=True)
    return out.stdout.strip() if out.returncode == 0 else ""


def _git_ok(*args: str) -> bool:
    return subprocess.run(["git", "-C", str(REPO), *args], check=False, capture_output=True).returncode == 0


def _local_version() -> str:
    sha = _git("rev-parse", "--short=12", "HEAD")
    if sha and _git("status", "--porcelain", "--untracked-files=no"):
        sha += "-dirty"
    return sha


def _stamp_box(c: cfg.Config) -> None:
    version = _local_version()
    if version:
        _remote(c, f"mkdir -p ~/{Path(BOX_VERSION).parent} && printf '%s\\n' {shlex.quote(version)} > ~/{BOX_VERSION}")


def _nudge_if_stale(c: cfg.Config, box_version: str) -> None:
    """One line when the box was last updated from an older spar-cli than this checkout. Silent when it
    is the same commit, or when the box is AHEAD (updated from a newer checkout on another laptop)."""
    here = _local_version()
    if not here:
        return
    box_sha = box_version.removesuffix("-dirty")
    if box_sha == here.removesuffix("-dirty"):
        return
    if box_sha:
        behind = _git_ok("cat-file", "-e", f"{box_sha}^{{commit}}") and _git_ok(
            "merge-base", "--is-ancestor", box_sha, "HEAD"
        )
        if not behind:
            return
        why = f"has spar-cli {box_sha[:8]}, this checkout is {here[:8]}"
    else:
        why = "has never had `spark update`"
    typer.secho(f"{c.name} {why}: run `{_spark_cmd(c, 'update')}` to bring it up to date", fg="yellow", err=True)


def _update_laptop(pull: bool) -> None:
    typer.secho("== laptop", bold=True)
    if pull:
        _run(["git", "-C", str(REPO), "pull", "--ff-only"])
    # Editable install: code changes are live already; only new dependencies need a reinstall.
    deps = hashlib.sha256(
        b"".join((REPO / f).read_bytes() for f in ("pyproject.toml", "uv.lock") if (REPO / f).exists())
    ).hexdigest()
    if not DEPS_STAMP.exists() or DEPS_STAMP.read_text().strip() != deps:
        _run(["uv", "tool", "install", "--editable", str(REPO), "--force"])
        DEPS_STAMP.parent.mkdir(parents=True, exist_ok=True)
        DEPS_STAMP.write_text(deps + "\n")
    else:
        typer.echo("  CLI: dependencies unchanged")
    local_bin = Path.home() / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    for src, name in LAPTOP_BINS.items():
        _run(["install", "-m", "755", str(DOTFILES / src), str(local_bin / name)])
    if platform.system() == "Darwin":
        import plistlib

        for name in cfg.box_names():
            c = cfg.load(name)
            plist = _tunnel_plist(c)
            if not plist.exists():
                continue
            try:
                argv = plistlib.loads(plist.read_bytes()).get("ProgramArguments", [])
            except (OSError, ValueError, plistlib.InvalidFileException):
                argv = []
            if argv != _tunnel_argv(c):
                _install_tunnel(c)
            else:
                typer.echo(f"  tunnel {name}: current")


@app.command()
def update(
    all_boxes: bool = typer.Option(False, "--all-boxes", help="update every registered box, not just the selected one"),
    pull: bool = typer.Option(False, "--pull", help="git pull --ff-only this checkout first"),
    replace_tmux_conf: bool = typer.Option(
        False,
        "--replace-tmux-conf",
        help="take the new tmux.conf even over local edits (yours kept as ~/.tmux.conf.bak)",
    ),
    fish: bool = typer.Option(None, "--fish/--no-fish", help="re-run the shell setup (default: if fish is on the box)"),
    laptop_only: bool = typer.Option(False, "--laptop-only", help="refresh this laptop only, touch no box"),
) -> None:
    """Re-apply this checkout after a `git pull`: the laptop (new dependencies, the helpers the prompt calls, tunnel agents whose settings changed) and the box (your account's toolchain -- new tools like gcloud get installed, existing ones are skipped -- the status-bar helpers and sampler, ~/.tmux.conf unless you've edited it, the shell setup, then tmux re-sourced so the bar changes in place). Skips the slow repo steps of `bootstrap` (submodules, uv sync, npm install). Safe to run any time; `spark mosh`/`tmux` tell you when a box is behind."""
    _update_laptop(pull)
    if laptop_only:
        return
    names = cfg.box_names() if all_boxes else [cfg.load().name]
    failed = []
    for name in names:
        c = cfg.load(name)
        if not _key_login(c):
            typer.secho(f"== {name}: can't log in to {c.target}:{c.port}; skipped", fg="yellow")
            failed.append(name)
            continue
        try:
            _user_tier(
                c, conf_repo=None, fish=fish, skip_repos=True, replace_tmux_conf=replace_tmux_conf, signins=False
            )
        except typer.Exit:
            failed.append(name)
    if failed:
        typer.secho(f"\nNot updated: {', '.join(failed)}", fg="red")
        raise typer.Exit(1)
    typer.secho(f"\nUp to date at spar-cli {_local_version()}: {', '.join(names)}", fg="green", bold=True)


# --------------------------------------------------------------------------- config


@app.command()
def init() -> None:
    """Write the shared-defaults config to edit; then `spark box add <name> --host ...` registers a box."""
    if cfg.CONFIG_PATH.exists():
        typer.echo(f"{cfg.CONFIG_PATH} already exists")
        raise typer.Exit(1)
    typer.echo(f"wrote {cfg.write_default()}")


if __name__ == "__main__":
    sys.exit(app())
