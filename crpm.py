#!/usr/bin/env python3
"""claude-remote-project-manager (crpm)

Watches a projects folder and keeps one `claude remote-control` server running
(inside its own tmux session) for every project in it. New sessions opened from
claude.ai/code or the Claude app are spawned in isolated git worktrees, so each
project can have many concurrent sessions. Projects removed from the folder are
de-registered (their remote-control server is shut down).

Subcommands:
  daemon            run the reconcile loop (what the systemd unit runs)
  status            list managed projects and their state
  attach PROJECT    attach your terminal to a project's tmux session
  restart PROJECT   restart one project's remote-control server
  reconnect         bring stopped sessions back (--all: everything the last reboot interrupted)
  restart-session   restart idle sessions so they load new settings, MCP servers, etc.
  sessions [PROJECT] list running sessions and their session IDs
  end-session       stop sessions you're done with (e.g. archived in the app); transcripts are kept
  new-session       start a new Remote Control session in a project (in its own worktree)
  stop-all          shut down every managed remote-control server
  web               serve the web dashboard (what crpm-web.service runs)
  web-token [USER]  create (or replace) a web dashboard login token
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import fnmatch
import getpass
import glob
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

log = logging.getLogger("crpm")

CONFIG_PATH = Path(os.environ.get("CRPM_CONFIG", "~/.config/crpm/config.toml")).expanduser()

DEFAULTS = {
    "projects_dir": "~/projects",
    "poll_interval": 5,          # seconds between scans
    "settle_seconds": 15,        # a new folder must exist this long before it is registered
    "tmux_socket": "crpm",       # dedicated tmux server: `tmux -L crpm ls`
    "session_prefix": "rc-",
    "claude_bin": "claude",
    "spawn_mode": "worktree",    # for git repos
    "non_git": "same-dir",       # "same-dir" | "skip" for folders that are not git repos
    "auto_trust": False,         # accept the first-run "Trust this folder?" prompt (trusts everything in projects_dir)
    "permission_mode": "",       # e.g. "acceptEdits"; empty = claude default
    "capacity": 0,               # 0 = claude default (32)
    # false = no pre-created session in the main checkout. This also makes remote-control
    # delete its environment (the "remote" in claude.ai/code) and archive its sessions
    # when it stops, so removed projects disappear from the UI instead of going stale.
    "create_session_in_dir": False,
    # prefix for auto-generated session names, so sessions show which project they
    # belong to; "{project}" = folder name, "" = claude default (hostname)
    "name_prefix": "{project}",
    "extra_args": [],
    "exclude": [".*", "_*"],     # glob patterns of folder names to ignore
    "restart_backoff": [5, 15, 60, 300],
    "stop_timeout": 10,
    "log_dir": "~/.local/state/crpm",  # <session>.exit.log: exit status + last screen of servers that exited
    "exit_log_lines": 80,
    # web dashboard (crpm web). Keep it on loopback and reach it through `tailscale serve`
    # or an SSH tunnel: anyone who can use it can run Claude in your projects.
    "web_listen": "127.0.0.1:8765",
}


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "rb") as f:
            cfg.update(tomllib.load(f))
    cfg["projects_dir"] = Path(cfg["projects_dir"]).expanduser().resolve()
    return cfg


# --------------------------------------------------------------------------- tmux

class Tmux:
    def __init__(self, socket: str):
        self.socket = socket

    def run(self, *args: str, check: bool = False) -> subprocess.CompletedProcess:
        return subprocess.run(["tmux", "-L", self.socket, *args],
                              capture_output=True, text=True, check=check)

    FIELDS = ("path", "mode", "cmd", "dead", "status", "signal", "retained", "pid", "created")

    def sessions(self, prefix: str) -> dict[str, dict]:
        """Managed sessions -> {name: {path, mode, cmd, dead, status, signal, retained, pid, created}}."""
        fmt = "\t".join(["#{session_name}", "#{@crpm_path}", "#{@crpm_mode}", "#{@crpm_cmd}",
                         "#{pane_dead}", "#{pane_dead_status}", "#{pane_dead_signal}",
                         "#{remain-on-exit}", "#{pane_pid}", "#{session_created}"])
        r = self.run("list-sessions", "-F", fmt)
        out = {}
        if r.returncode != 0:  # no server running
            return out
        for line in r.stdout.splitlines():
            name, *vals = line.split("\t")
            if name.startswith(prefix):
                info = dict(zip(self.FIELDS, vals + [""] * len(self.FIELDS)))
                info["dead"] = info["dead"] == "1"
                info["retained"] = info["retained"] == "on"
                out[name] = info
        return out

    def new_session(self, name: str, cwd: str, command: str, opts: dict[str, str],
                    retain: bool = True) -> bool:
        # remain-on-exit is set in the same tmux call, so even an instant exit keeps its pane.
        # Only for daemon-managed sessions: nothing else clears dead panes.
        extra = [";", "set-option", "-w", "remain-on-exit", "on"] if retain else []
        r = self.run("new-session", "-d", "-s", name, "-c", cwd, "-x", "200", "-y", "50", command, *extra)
        if r.returncode != 0:
            log.error("tmux new-session %s failed: %s", name, r.stderr.strip())
            return False
        for k, v in opts.items():
            self.run("set-option", "-t", name, k, v)
        return True

    def capture(self, name: str, history: int = 0) -> str:
        extra = ["-S", str(-history)] if history else []
        return self.run("capture-pane", "-p", "-J", *extra, "-t", name).stdout

    def retain(self, name: str) -> None:
        """Keep the pane (and its exit status) after the command exits."""
        self.run("set-option", "-w", "-t", name, "remain-on-exit", "on")

    def is_dead(self, name: str) -> bool:
        r = self.run("display-message", "-p", "-t", name, "#{pane_dead}")
        return r.returncode == 0 and r.stdout.strip() == "1"

    def send(self, name: str, *keys: str) -> None:
        self.run("send-keys", "-t", name, *keys)

    def kill(self, name: str) -> None:
        self.run("kill-session", "-t", name)

    def has(self, name: str) -> bool:
        return self.run("has-session", "-t", f"={name}").returncode == 0


STATUS_LINE = re.compile(r"^·[^·\s]{1,3}· ([A-Z][a-z]+)", re.M)


TRUST_YES = "Yes, I trust this folder"


@dataclass
class TrustPrompt:
    path: str              # the folder it asks about, without whitespace (it may be wrapped); "" = not found
    options: list[str]     # menu entries, top to bottom; empty for the older `[y/N]` question
    selected: int = -1     # index of the highlighted entry; -1 = none found

    def is_for(self, path: str) -> bool:
        return bool(self.path) and self.path == re.sub(r"\s", "", path)


def trust_prompt(screen: str) -> TrustPrompt | None:
    """The unanswered first-run trust prompt at the bottom of a remote-control screen, if any.

    Older Claude Code asks `Trust <path>? [y/N]`. Newer versions show the path on a boxed
    `Folder:` line, then a `Trust this folder?` menu with "No, cancel" preselected."""
    lines = [l.strip() for l in screen.splitlines() if l.strip()]
    if not lines:
        return None
    if m := re.search(r"Trust (/.*)\? \[y/N\]$", lines[-1]):
        return TrustPrompt(re.sub(r"\s", "", m[1]), [])
    if "enter to confirm" not in lines[-1].lower() or "Trust this folder?" not in lines:
        return None
    ask = len(lines) - 1 - lines[::-1].index("Trust this folder?")
    options, selected = [], -1
    for i, line in enumerate(lines[ask + 1:-1]):
        if line.startswith("❯"):
            selected = i
        options.append(line.removeprefix("❯").strip())
    path = ""
    for line in reversed(lines[:ask]):  # the path runs from `Folder:` to the end of the box
        if not line.startswith("│"):
            break
        text = line.removeprefix("│").strip()
        path = text.removeprefix("Folder:") + path
        if text.startswith("Folder:"):
            return TrustPrompt(re.sub(r"\s", "", path), options, selected)
    return TrustPrompt("", options, selected)


def answer_trust_prompt(tmux: Tmux, name: str, path: str) -> bool:
    """Accept the trust prompt on screen, if it is about `path`. In the menu, Enter is only
    pressed once the screen shows "Yes" highlighted. False = nothing was accepted."""
    deadline = time.time() + 3
    moved_from = None
    while time.time() < deadline:
        prompt = trust_prompt(tmux.capture(name))
        if not prompt or not prompt.is_for(path):
            return False
        if not prompt.options:
            tmux.send(name, "y", "Enter")
            return True
        if prompt.options.count(TRUST_YES) != 1 or prompt.selected < 0:
            return False
        yes = prompt.options.index(TRUST_YES)
        if prompt.selected == yes:
            tmux.send(name, "Enter")
            return True
        if prompt.selected != moved_from:  # else the last key hasn't been drawn yet
            tmux.send(name, "Down" if prompt.selected < yes else "Up")
            moved_from = prompt.selected
        time.sleep(0.2)
    return False


def screen_state(screen: str) -> str:
    """Current state of a remote-control TUI from its pane text. The pane keeps
    old output, so only the last status line / last non-blank line count."""
    lines = [l for l in screen.splitlines() if l.strip()]
    if trust_prompt(screen) or lines and lines[-1].rstrip().endswith(("[y/N]", "[y/N] y")):
        return "WAITING FOR TRUST PROMPT"
    for line in reversed(lines):
        if m := STATUS_LINE.match(line):
            return m.group(1).lower()
        if re.match(r"^\[[\d:]+\] Reconnected", line):
            return "connected"
        if re.match(r"^\[[\d:]+\] Reconnecting", line):
            return "reconnecting"
    return "starting/unknown"


def excluded(cfg: dict, name: str) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in cfg["exclude"])


def claude_config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser()


def session_name(prefix: str, project: str) -> str:
    # tmux forbids '.' and ':' in session names
    return prefix + re.sub(r"[^A-Za-z0-9_-]", "_", project)


# --------------------------------------------------------------------------- daemon

TRUST_DELAY = 2.0
UNKNOWN_SCREEN_AFTER = 120  # seconds on a screen crpm can't read before it logs a warning


@dataclass
class Backoff:
    failures: int = 0
    next_try: float = 0.0
    started_at: float = 0.0


@dataclass
class Manager:
    cfg: dict
    tmux: Tmux = field(init=False)
    first_seen: dict[str, float] = field(default_factory=dict)
    backoff: dict[str, Backoff] = field(default_factory=dict)
    trust_pending: dict[str, float] = field(default_factory=dict)   # name -> give-up deadline
    prompt_seen: dict[str, float] = field(default_factory=dict)     # name -> when prompt first seen
    trust_hinted: set[str] = field(default_factory=set)             # told the user to answer the prompt
    unknown_since: dict[str, float] = field(default_factory=dict)   # name -> when its screen became unreadable
    unknown_warned: set[str] = field(default_factory=set)
    committed: set[Path] = field(default_factory=set)     # git repos known to have a commit
    deferred: dict[str, str] = field(default_factory=dict)  # name -> command it will restart with
    registry: dict = field(default_factory=dict)          # the session registry (load_registry)
    registry_saved: float = 0.0
    stopping: bool = False

    def __post_init__(self):
        self.tmux = Tmux(self.cfg["tmux_socket"])

    # ---- discovery
    def desired(self, have: dict[str, dict]) -> dict[str, tuple[Path, str]]:
        """{session_name: (project_path, spawn_mode)} for projects that should be registered.

        The settle delay only gates *new* registrations; a folder that already
        has a running session (e.g. adopted after a daemon restart) keeps it."""
        root: Path = self.cfg["projects_dir"]
        now = time.time()
        want: dict[str, tuple[Path, str]] = {}
        seen = set()
        try:
            entries = sorted(root.iterdir())
        except FileNotFoundError:
            log.warning("projects dir %s does not exist", root)
            return want
        for p in entries:
            if not p.is_dir():
                continue
            if excluded(self.cfg, p.name):
                continue
            seen.add(p.name)
            sname = session_name(self.cfg["session_prefix"], p.name)
            self.first_seen.setdefault(p.name, now)
            if sname not in have and now - self.first_seen[p.name] < self.cfg["settle_seconds"]:
                continue
            if (p / ".git").exists() and self.has_commit(p):
                mode = self.cfg["spawn_mode"]
            elif self.cfg["non_git"] == "skip":
                continue
            else:
                mode = self.cfg["non_git"]
            want[sname] = (p.resolve(), mode)
        for gone in set(self.first_seen) - seen:
            del self.first_seen[gone]
        return want

    def has_commit(self, path: Path) -> bool:
        """Worktrees are made from a commit, so a repo without one still counts as non-git."""
        if path not in self.committed:
            r = subprocess.run(["git", "-C", str(path), "rev-parse", "--verify", "-q", "HEAD"],
                               capture_output=True)
            if r.returncode != 0:
                return False
            self.committed.add(path)
        return True

    @staticmethod
    def sessions_in_use(server_pid: str) -> int:
        """Sessions a project's remote-control server is serving right now."""
        return sum(1 for s in live_sessions() if str(s.parent_pid) == server_pid)

    def command_for(self, path: Path, mode: str) -> str:
        c = self.cfg
        argv = [c["claude_bin"], "remote-control", "--spawn", mode]
        if c["permission_mode"]:
            argv += ["--permission-mode", c["permission_mode"]]
        if c["capacity"]:
            argv += ["--capacity", str(c["capacity"])]
        if not c["create_session_in_dir"]:
            argv += ["--no-create-session-in-dir"]
        if c["name_prefix"]:
            argv += ["--remote-control-session-name-prefix", c["name_prefix"].format(project=path.name)]
        argv += list(c["extra_args"])
        return shlex.join(argv)

    # ---- actions
    def start(self, name: str, path: Path, mode: str) -> None:
        bo = self.backoff.setdefault(name, Backoff())
        if time.time() < bo.next_try:
            return
        cmd = self.command_for(path, mode)
        log.info("register %s (%s, spawn=%s): %s", path.name, path, mode, cmd)
        ok = self.tmux.new_session(name, str(path), cmd,
                                   {"@crpm_path": str(path), "@crpm_mode": mode, "@crpm_cmd": cmd})
        bo.started_at = time.time()
        self.forget_screen(name)
        if ok and self.cfg["auto_trust"]:
            self.trust_pending[name] = time.time() + 120
        if not ok:
            self.note_failure(name)

    def forget_screen(self, name: str) -> None:
        self.trust_hinted.discard(name)
        self.unknown_since.pop(name, None)
        self.unknown_warned.discard(name)

    def note_failure(self, name: str) -> None:
        bo = self.backoff.setdefault(name, Backoff())
        steps = self.cfg["restart_backoff"]
        delay = steps[min(bo.failures, len(steps) - 1)]
        bo.failures += 1
        bo.next_try = time.time() + delay
        log.warning("%s exited/failed (%d in a row); retry in %ss", name, bo.failures, delay)

    def stop(self, name: str) -> None:
        log.info("de-register %s", name)
        if self.tmux.has(name):
            if not self.tmux.is_dead(name):
                self.tmux.send(name, "C-c")
                deadline = time.time() + self.cfg["stop_timeout"]
                while time.time() < deadline and self.tmux.has(name) and not self.tmux.is_dead(name):
                    time.sleep(0.5)
            if self.tmux.has(name):
                self.tmux.kill(name)
        self.backoff.pop(name, None)
        self.trust_pending.pop(name, None)
        self.prompt_seen.pop(name, None)
        self.deferred.pop(name, None)
        self.forget_screen(name)

    def record_exit(self, name: str, info: dict) -> None:
        """Log why a server exited (exit status + last screen), then clear its dead pane."""
        how = f"signal {info['signal']}" if info["signal"] else f"status {info['status'] or '?'}"
        screen = self.tmux.capture(name, history=self.cfg["exit_log_lines"])
        lines: list[str] = []
        for l in screen.splitlines():  # drop the pane's padding: no runs of blank lines
            l = l.rstrip()
            if l or (lines and lines[-1]):
                lines.append(l)
        while lines and not lines[-1]:
            lines.pop()
        tail = lines[-self.cfg["exit_log_lines"]:]
        last = next((l for l in reversed(tail) if l.strip() and not l.startswith("Pane is dead")), "")
        path = Path(self.cfg["log_dir"]).expanduser() / f"{name}.exit.log"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a") as f:
                f.write(f"===== {time.strftime('%Y-%m-%d %H:%M:%S %z')} {name} exited ({how})\n"
                        f"cmd: {info['cmd']}\n" + "\n".join(tail) + "\n\n")
            where = f"; screen saved to {path}"
        except OSError as e:
            where = f"; could not write {path}: {e}"
        log.warning("%s exited (%s); last line: %s%s", name, how, last.strip() or "(blank)", where)
        self.tmux.kill(name)

    def handle_trust_prompts(self, running: dict[str, dict]) -> None:
        """Accept the first-run trust prompt. Claude rejects answers that arrive
        too quickly after the question, so wait TRUST_DELAY after first seeing the
        prompt, and keep answering until the session reports Connected."""
        now = time.time()
        for name, deadline in list(self.trust_pending.items()):
            if name not in running or now > deadline:
                if name in running:
                    if screen_state(self.tmux.capture(name)) == "WAITING FOR TRUST PROMPT":
                        self.trust_hinted.add(name)  # retrying won't help; leave it to the user
                        log.warning("%s: could not answer its trust prompt; run `crpm attach %s` and answer it",
                                    name, Path(running[name]["path"]).name)
                    else:
                        log.warning("%s: gave up waiting for trust prompt / connection", name)
                self.trust_pending.pop(name, None)
                self.prompt_seen.pop(name, None)
                continue
            screen = self.tmux.capture(name)
            path = running[name]["path"]
            prompt = trust_prompt(screen)
            if prompt and prompt.is_for(path):
                seen = self.prompt_seen.setdefault(name, now)
                if now - seen >= TRUST_DELAY and answer_trust_prompt(self.tmux, name, path):
                    log.info("auto-trusting %s", path)
                    self.prompt_seen[name] = time.time() + 2  # don't re-answer before it redraws
            elif screen_state(screen) in ("connected", "ready"):
                self.trust_pending.pop(name, None)
                self.prompt_seen.pop(name, None)

    def check_screen(self, name: str, project: str) -> None:
        """Notice a server waiting on a trust prompt, or stuck on a screen crpm can't read."""
        screen = self.tmux.capture(name)
        state = screen_state(screen)
        if state == "WAITING FOR TRUST PROMPT" and name not in self.trust_pending \
                and name not in self.trust_hinted:
            if self.cfg["auto_trust"]:
                self.trust_pending[name] = time.time() + 120
            else:
                self.trust_hinted.add(name)
                log.info("%s is waiting for you to trust it: run `crpm attach %s` and answer its prompt",
                         name, project)
        if state != "starting/unknown":
            self.unknown_since.pop(name, None)
            self.unknown_warned.discard(name)
        elif time.time() - self.unknown_since.setdefault(name, time.time()) >= UNKNOWN_SCREEN_AFTER \
                and name not in self.unknown_warned:
            self.unknown_warned.add(name)
            last = next((l.strip() for l in reversed(screen.splitlines()) if l.strip()), "(blank)")
            log.warning("%s has shown a screen crpm doesn't recognize for %ds; it may be waiting for an "
                        "answer: run `crpm attach %s`. Last line: %s",
                        name, UNKNOWN_SCREEN_AFTER, project, last)

    # ---- loop
    def reconcile(self) -> None:
        have = self.tmux.sessions(self.cfg["session_prefix"])
        for name, info in list(have.items()):
            if info["dead"]:
                self.record_exit(name, info)
                del have[name]
                self.note_failure(name)
            elif not info["retained"]:  # adopted from before exit logging existed
                self.tmux.retain(name)
        want = self.desired(have)

        # sessions that vanished without us stopping them => crashed/exited
        for name, bo in self.backoff.items():
            if name in want and name not in have and bo.started_at and bo.next_try <= bo.started_at:
                self.note_failure(name)

        for name in sorted(set(have) - set(want)):
            self.stop(name)

        for name, (path, mode) in sorted(want.items()):
            cur = have.get(name)
            new_cmd = self.command_for(path, mode)
            if cur and (cur["path"] != str(path) or cur["cmd"] != new_cmd):
                # folder became a git repo, or the config changed. Stopping the server ends (and
                # archives) every session it serves, so wait until it isn't serving any.
                in_use = self.sessions_in_use(cur["pid"])
                if in_use:
                    if self.deferred.get(name) != new_cmd:
                        self.deferred[name] = new_cmd
                        log.info("%s settings changed; will restart once its %d open session(s) end "
                                 "(or now: crpm restart %s): %s", name, in_use, path.name, new_cmd)
                    continue
                self.deferred.pop(name, None)
                log.info("%s settings changed; restarting with: %s", name, new_cmd)
                self.stop(name)
                cur = None
            if cur is None:
                self.start(name, path, mode)
            else:
                self.check_screen(name, path.name)
                bo = self.backoff.get(name)
                if bo and bo.failures and time.time() - bo.started_at > 120:
                    bo.failures = 0  # stable again

        self.handle_trust_prompts(self.tmux.sessions(self.cfg["session_prefix"]))

    def track_sessions(self) -> None:
        """Keep the session registry current, so `crpm reconnect --all` knows what a reboot interrupted."""
        try:
            changed = track_sessions(self.cfg, self.registry, live_sessions())
            if changed or time.time() - self.registry_saved >= REGISTRY_HEARTBEAT:
                save_registry(self.cfg, self.registry)
                self.registry_saved = time.time()
        except OSError as e:
            log.warning("could not update the session registry: %s", e)
        except Exception:
            log.exception("could not update the session registry")

    def run(self) -> None:
        def on_term(signum, _frame):
            log.info("signal %s: exiting (managed sessions keep running)", signum)
            self.stopping = True
        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGINT, on_term)
        log.info("watching %s (tmux socket '%s')", self.cfg["projects_dir"], self.cfg["tmux_socket"])
        self.registry = load_registry(self.cfg)
        boot = boot_id()
        system_state()  # learn whether systemctl answers here (shutdown_begun)
        if boot not in self.registry["boots"]:  # first start in this boot
            try:
                cut = sum(r.waiting for r in reconnect_candidates(self.cfg))
            except Exception:  # only a hint: never keep the daemon from starting
                log.exception("could not count the sessions the restart interrupted")
                cut = 0
            if cut:
                log.info("%d session(s) were running when the machine restarted; bring them back with "
                         "`crpm reconnect --all` (or Reconnect all in the dashboard)", cut)
        self.registry["stopped"].pop(boot, None)  # watching again: sessions that end are seen to end
        while not self.stopping:
            try:
                self.reconcile()
            except Exception:
                log.exception("reconcile failed")
            self.track_sessions()  # on its own: a failing project must not stop the registry
            for _ in range(int(self.cfg["poll_interval"] * 10)):
                if self.stopping:
                    break
                time.sleep(0.1)
        # From now on sessions can end unseen. If this stop is the shutdown, the sessions running now
        # were interrupted; if not, and the machine restarts before the daemon is back, none can be
        # called interrupted. last_restart decides which: from the journal if it keeps this boot,
        # else from systemctl's answer now. (A journal kept in memory loses this boot at the reboot.)
        self.registry["stopped"][boot] = {"at": time.time(), "shutdown": shutdown_answer()}
        try:
            save_registry(self.cfg, self.registry)
        except OSError as e:
            log.warning("could not update the session registry: %s", e)


# --------------------------------------------------------------------------- operations
# Each operation returns data (or a message saying what it did) and raises CrpmError when it
# can't. The CLI and the web dashboard are thin layers over these, so both behave the same.

class CrpmError(Exception):
    pass


class AlreadyRunning(CrpmError):
    """The session is already being served: nothing failed."""


def resolve(cfg: dict, project: str) -> str:
    return project if project.startswith(cfg["session_prefix"]) else session_name(cfg["session_prefix"], project)


def project_dirs(cfg: dict) -> list[Path]:
    """Folders in projects_dir that crpm manages (or would, once they settle)."""
    try:
        entries = sorted(cfg["projects_dir"].iterdir(), key=lambda p: p.name.lower())
    except FileNotFoundError:
        return []
    return [p for p in entries if p.is_dir() and not excluded(cfg, p.name)]


@dataclass
class Server:
    """A project's `claude remote-control` server (tmux session rc-<project>)."""
    tmux: str
    project: str
    path: str
    mode: str
    state: str
    capacity: str
    pid: int
    created: int
    dead: bool


def servers(cfg: dict) -> list[Server]:
    t = Tmux(cfg["tmux_socket"])
    out = []
    for name, info in sorted(t.sessions(cfg["session_prefix"]).items()):
        screen = t.capture(name)
        if info["dead"]:
            state = f"exited ({'signal ' + info['signal'] if info['signal'] else 'status ' + info['status']})"
        else:
            state = screen_state(screen)
        cap = re.search(r"Capacity: (\d+/\d+)", screen)
        project = Path(info["path"]).name if info["path"] else name.removeprefix(cfg["session_prefix"])
        out.append(Server(name, project, info["path"], info["mode"], state, cap.group(1) if cap else "",
                          int(info["pid"] or 0), int(info["created"] or 0), info["dead"]))
    return out


def restart_project(cfg: dict, project: str) -> str:
    name = resolve(cfg, project)
    if not Tmux(cfg["tmux_socket"]).has(name):
        raise CrpmError(f"no server {name} is running")
    Manager(cfg).stop(name)
    return "stopped; the daemon will start it again within a few seconds"


def trust_project(cfg: dict, project: str) -> str:
    """Accept a project server's first-run trust prompt."""
    t, name = Tmux(cfg["tmux_socket"]), resolve(cfg, project)
    info = t.sessions(cfg["session_prefix"]).get(name)
    if not info or info["dead"]:
        raise CrpmError(f"no server {name} is running")
    if screen_state(t.capture(name)) != "WAITING FOR TRUST PROMPT":
        raise CrpmError(f"{name} is not waiting for a trust prompt")
    if not answer_trust_prompt(t, name, info["path"]):
        raise CrpmError(f"could not answer {name}'s prompt; answer it with `crpm attach {project}`")
    return f"trusted {info['path']}; {name} should connect in a few seconds"


def tail_lines(text: str, n: int) -> str:
    lines: list[str] = []
    for l in text.splitlines():  # collapse the pane's padding: no runs of blank lines
        l = l.rstrip()
        if l or (lines and lines[-1]):
            lines.append(l)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines[-n:])


def project_screen(cfg: dict, project: str, lines: int = 200) -> dict:
    """A project server's current screen, and the end of its exit log (why it last exited)."""
    t, name = Tmux(cfg["tmux_socket"]), resolve(cfg, project)
    screen = tail_lines(t.capture(name, history=lines), lines) if t.has(name) else ""
    exit_log = ""
    path = Path(cfg["log_dir"]).expanduser() / f"{name}.exit.log"
    try:
        with open(path, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 32768))
            exit_log = tail_lines(f.read().decode(errors="replace"), 120)
    except OSError:
        pass
    return {"tmux": name, "running": t.has(name), "screen": screen, "exit_log": exit_log}


# Must not start with session_prefix: the daemon stops any such session that isn't a project.
RECONNECT_PREFIX = "reconnect-"
BRIDGE_WORKTREE = re.compile(r"^bridge-cse_([A-Za-z0-9]+)$")
RECONNECT_SETTLE = 3.0  # seconds a reconnect must survive before we call it started


def bridge_worktree(start: Path) -> tuple[Path, str] | None:
    """The spawned-session worktree containing `start` -> (worktree root, session ID)."""
    for d in (start, *start.parents):
        m = BRIDGE_WORKTREE.match(d.name)
        if m and d.parent.name == "worktrees" and d.parent.parent.name == ".claude":
            return d, f"session_{m.group(1)}"
    return None


def short_id(session_id: str) -> str:
    return session_id.removeprefix("session_").removeprefix("cse_")


def serving_pid(session_id: str) -> int | None:
    """PID of a local process already serving this session, if any."""
    for proc in Path("/proc").glob("[0-9]*"):
        argv = proc_argv(int(proc.name))
        if "remote-control" in argv and "--session-id" in argv and session_id in argv:
            return int(proc.name)
    for s in live_sessions():
        if s.session_id == session_id:
            return s.pid
    return None


def served_session_ids() -> set[str]:
    """Every session some local process is serving right now (serving_pid, for all sessions at once)."""
    ids = {s.session_id for s in live_sessions()}
    for proc in Path("/proc").glob("[0-9]*"):
        argv = proc_argv(int(proc.name))
        if "remote-control" in argv and "--session-id" in argv:
            i = argv.index("--session-id")
            if i + 1 < len(argv):
                ids.add(argv[i + 1])
    return ids


def launch_detached(cfg: dict, name: str, cwd: Path, cmd: str, what: str, hint: str = "") -> str:
    """Run `cmd` in a new tmux session the daemon ignores (not session_prefix) and check it stays up."""
    t = Tmux(cfg["tmux_socket"])
    attach = f"tmux -L {cfg['tmux_socket']} attach -t {name}"
    if t.has(name):
        if not t.is_dead(name):
            return f"{what} is already running in tmux: {attach}"
        t.kill(name)  # dead pane left by an older crpm
    if not t.new_session(name, str(cwd), cmd, {}, retain=False):
        if t.has(name) and not t.is_dead(name):  # another reconnect (CLI, dashboard) just started it
            return f"{what} is already running in tmux: {attach}"
        raise CrpmError(f"could not start tmux session {name}")
    time.sleep(RECONNECT_SETTLE)
    if not t.has(name):
        raise CrpmError(f"claude exited right away. To see why, run this in {cwd}:\n  {cmd}" +
                        (f"\n{hint}" if hint else ""))
    return f"started {what}\n  watch: {attach}  (detach: Ctrl-b d)"


def reconnect_name(project: str, session_id: str) -> str:
    return session_name(RECONNECT_PREFIX, f"{project}-{short_id(session_id)}")


def find_bridge_worktree(cfg: dict, session_id: str) -> Path:
    short = short_id(session_id)
    if not re.fullmatch(r"[A-Za-z0-9]+", short):
        raise CrpmError(f"not a session ID: {session_id}")
    hits = sorted(cfg["projects_dir"].glob(f"*/.claude/worktrees/bridge-cse_{short}"))
    if not hits:
        raise CrpmError(f"no worktree for session_{short} under {cfg['projects_dir']}")
    return hits[0]


def reconnect_session(cfg: dict, worktree: Path, session_id: str, project: str | None = None) -> str:
    """Serve a spawned session again, from its worktree, after its project's server stopped."""
    name = reconnect_name(project or worktree.parents[2].name, session_id)
    t = Tmux(cfg["tmux_socket"])
    if not (t.has(name) and not t.is_dead(name)):
        pid = serving_pid(session_id)
        if pid:
            raise AlreadyRunning(f"{session_id} is already being served by PID {pid}. "
                            "Stop that process first if it is stuck.")
    cmd = shlex.join([cfg["claude_bin"], "remote-control", "--session-id", session_id])
    return launch_detached(cfg, name, worktree, cmd, f"remote-control for {session_id}",
                           "Claude Code can only reattach for about 4 hours after the session's server stopped.")


def transcript_mtime(cwd: Path) -> float | None:
    """When Claude last wrote a transcript for a session run in `cwd`."""
    d = claude_config_dir() / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    times = []
    for f in d.glob("*.jsonl"):
        try:
            times.append(f.stat().st_mtime)
        except OSError:
            pass
    return max(times, default=None)


@dataclass
class Reconnectable:
    project: str         # "" for a session outside projects_dir
    session_id: str
    worktree: str        # the folder it runs in (a worktree, or the project folder)
    last_active: float
    kind: str = "spawned"
    name: str = ""
    interrupted: bool = False   # was running when the machine last restarted
    failed: str = ""            # why the last reconnect failed, if it did

    @property
    def waiting(self) -> bool:
        """Interrupted and not yet tried in vain: what `reconnect --all` and the dashboard banner do."""
        return self.interrupted and not self.failed


def reconnect_candidates(cfg: dict) -> list[Reconnectable]:
    """Sessions that nothing serves now and that a reconnect could bring back, interrupted ones first.

    From the session registry: every session that was running at the last reboot, and spawned or
    reattached sessions that stopped recently. Plus spawned-session worktrees from before the
    registry, whose server no longer knows them. (A project's server serves its own spawned
    sessions again on their next message, so only ones made by an earlier server need a reconnect.)
    App sessions past Claude Code's reattach window, and dismissed sessions, are left out."""
    served = served_session_ids()
    open_convs = {s.conversation for s in live_sessions(include_local=True)}
    started = {Path(i["path"]).name: int(i["created"] or 0)
               for i in Tmux(cfg["tmux_socket"]).sessions(cfg["session_prefix"]).values()
               if not i["dead"] and i["path"]}
    reg, marks, boot, now = load_registry(cfg), load_reconnects(cfg), boot_id(), time.time()
    chain = restarts(reg, boot)
    out: dict[str, Reconnectable] = {}
    for sid, e in reg["sessions"].items():
        if sid in served or not Path(e["cwd"]).is_dir():
            continue
        if e["kind"] == "terminal" and e.get("conversation") in open_convs:
            continue  # its conversation is open again (resumed by hand, perhaps without Remote Control)
        mark = marks.get(sid, {})
        if mark.get("at", 0) <= e["last_seen"]:
            mark = {}  # it ran again since
        if mark.get("dismissed"):
            continue
        cut = interrupted(reg, e, boot, chain)
        ended = e.get("ended_at") or e["last_seen"]
        if e["kind"] != "terminal" and now - ended > REATTACH_WINDOW:
            continue  # Claude Code won't reattach it any more
        if not cut:
            if e["kind"] == "terminal":
                continue  # closed on purpose (or we can't tell)
            if e["kind"] == "spawned" and e.get("boot") == boot and \
                    started.get(e.get("project"), float("inf")) <= e.get("first_seen", 0):
                continue  # its server still knows it
        out[sid] = Reconnectable(e.get("project") or "", sid, e["cwd"], ended, e["kind"],
                                 e.get("name") or "", cut, str(mark.get("failed") or ""))
    for wt in cfg["projects_dir"].glob("*/.claude/worktrees/bridge-cse_*"):
        found = bridge_worktree(wt)
        if not found or found[1] in served or found[1] in out or found[1] in reg["sessions"] \
                or marks.get(found[1], {}).get("dismissed"):
            continue
        project = wt.parents[2].name
        try:
            made = (wt / ".git").stat().st_mtime
        except OSError:
            continue  # not (or no longer) a worktree
        if started.get(project, float("inf")) <= made:
            continue
        last = transcript_mtime(wt) or made
        if now - last < REATTACH_WINDOW:
            out[found[1]] = Reconnectable(project, found[1], str(wt), last,
                                          failed=str(marks.get(found[1], {}).get("failed") or ""))
    return sorted(out.values(), key=lambda r: (not r.waiting, not r.interrupted, -r.last_active))


# --------------------------------------------------------------------------- live sessions

RESTART_GAP = 2.0  # seconds between the old process exiting and the new one starting


@dataclass
class LiveSession:
    pid: int
    session_id: str     # session_... (claude.ai); "" for a local session not on Remote Control
    conversation: str   # local transcript ID, for --resume
    cwd: Path
    status: str         # "idle" | "busy"
    parent_pid: int
    parent_argv: list[str]
    name: str = ""      # the session's name in Claude Code
    tmux: str = ""      # tmux session it runs in, if any
    updated: float = 0  # when Claude Code last updated the session (epoch seconds)
    started: str = ""   # process start time (procStart): with pid, identifies this exact process
    parent_started: str = ""  # the parent's start time when listed: guards against its PID being reused

    def parent_alive(self) -> bool:
        """Whether parent_pid is still the same process it was when this session was listed."""
        return bool(self.parent_started) and proc_start(self.parent_pid) == self.parent_started

    @property
    def kind(self) -> str:
        """spawned: created by a project's `remote-control` server, which serves it again on the next message.
        reattached: served by `remote-control --session-id/--continue`, which exits with it.
        terminal: an interactive `claude --remote-control` (or /remote-control) session,
        or a local session that isn't on Remote Control (restarting it puts it on)."""
        if "remote-control" in self.parent_argv:
            if {"--session-id", "--continue", "-c"} & set(self.parent_argv):
                return "reattached"
            return "spawned"
        return "terminal"

    @property
    def key(self) -> str:
        """Stable ID for any session: its claude.ai session ID, else its local conversation ID."""
        return self.session_id or self.conversation

    @property
    def handle(self) -> str:
        """This exact process, as "<pid>.<start>". Unlike `key`, unique even when several processes
        run the same conversation, and never matches a later process that reuses the PID."""
        return f"{self.pid}.{self.started}"


def boot_ticks() -> int:
    """Now, in the units of proc_start(): clock ticks since boot."""
    return int(float(Path("/proc/uptime").read_text().split()[0]) * os.sysconf("SC_CLK_TCK"))


def proc_start(pid: int) -> str | None:
    """Start time in clock ticks (/proc/<pid>/stat field 22), as Claude Code records it in procStart."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return stat.rsplit(")", 1)[1].split()[19]


def proc_argv(pid: int) -> list[str]:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")[:-1]
    except OSError:
        return []


def proc_ppid(pid: int) -> int:
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def epoch_ms(value) -> float:
    """A session record's millisecond timestamp, or 0 if it's missing or not a number."""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def live_sessions(include_local: bool = False) -> list[LiveSession]:
    """Running Remote Control sessions (plus local-only ones with include_local), from Claude
    Code's per-process session records."""
    out = []
    for record in sorted((claude_config_dir() / "sessions").glob("*.json")):
        try:
            d = json.loads(record.read_text())
            pid = int(d["pid"])
            sid, conv, cwd = d.get("bridgeSessionId") or "", d["sessionId"], Path(d["cwd"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not (sid or include_local and d.get("kind") == "interactive") \
                or proc_start(pid) != str(d.get("procStart")):
            continue  # not a session we list, or the process is gone (or its PID was reused)
        ppid = proc_ppid(pid)
        updated = max(epoch_ms(d.get(k)) for k in ("updatedAt", "statusUpdatedAt", "startedAt")) / 1000
        out.append(LiveSession(pid, sid, conv, cwd, d.get("status", "?"), ppid, proc_argv(ppid),
                               str(d.get("name") or ""), str(d.get("tmux") or "").split(":")[0], updated,
                               str(d.get("procStart")), proc_start(ppid) or ""))
    return out


def is_ancestor(pid: int) -> bool:
    p = os.getpid()
    while p > 1:
        if p == pid:
            return True
        p = proc_ppid(p)
    return False


def terminate(pid: int, timeout: float = 15, while_waiting=None, expect_start: str | None = None) -> bool:
    """SIGTERM, then SIGKILL after `timeout`. True once the process is gone.
    while_waiting: called every 0.2s while the process is still alive.
    expect_start: the start time (procStart) the caller saw. If `pid` now belongs to a different
    process (the one it meant has exited and the PID was reused), nothing is signalled."""
    start = proc_start(pid)
    if expect_start and start != expect_start:
        return True   # the process it meant is gone
    def alive() -> bool:
        return start is not None and proc_start(pid) == start and \
            Path(f"/proc/{pid}/status").read_text().find("State:\tZ") < 0
    for sig, wait in ((signal.SIGTERM, timeout), (signal.SIGKILL, 5)):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return True
        deadline = time.time() + wait
        while time.time() < deadline:
            try:
                if not alive():
                    return True
            except OSError:
                return True
            if while_waiting:
                while_waiting()
            time.sleep(0.2)
    return False


def find_pane(pid: int) -> tuple[str, str] | None:
    """(tmux socket path, pane ID) of the tmux pane running `pid`, on any of this user's tmux servers."""
    sock_dir = Path(os.environ.get("TMUX_TMPDIR", "/tmp")) / f"tmux-{os.getuid()}"
    for sock in sorted(sock_dir.glob("*")):
        if not sock.is_socket():
            continue
        r = subprocess.run(["tmux", "-S", str(sock), "list-panes", "-a", "-F", "#{pane_id}\t#{pane_pid}"],
                           capture_output=True, text=True)
        for line in r.stdout.splitlines():
            pane, ppid = line.split("\t")
            if ppid == str(pid):
                return str(sock), pane
    return None


def restart_session(cfg: dict, s: LiveSession) -> str:
    if s.kind == "spawned":
        if not terminate(s.pid):
            raise CrpmError(f"could not stop PID {s.pid}")
        return "stopped. Send it a message from the app and its server starts it again with the new config."

    if s.kind == "reattached":
        server = s.parent_pid
        if not terminate(s.pid) or (s.parent_alive() and not terminate(server)):
            raise CrpmError(f"could not stop PID {s.pid} / its server {server}")
        time.sleep(RESTART_GAP)
        found = bridge_worktree(s.cwd)
        project = found[0].parents[2].name if found else s.cwd.name
        cmd = shlex.join([cfg["claude_bin"], "remote-control", "--session-id", s.session_id])
        return launch_detached(cfg, reconnect_name(project, s.session_id), found[0] if found else s.cwd,
                               cmd, f"remote-control for {s.session_id}")

    # terminal: resume the same conversation with Remote Control on, in the same tmux pane if it has one
    cmd = shlex.join([cfg["claude_bin"], "--resume", s.conversation, "--remote-control"])
    pane = find_pane(s.pid)
    if pane:
        sock, pane_id = pane
        tm = ["tmux", "-S", sock]
        subprocess.run([*tm, "set-option", "-p", "-t", pane_id, "remain-on-exit", "on"], capture_output=True)
    if not terminate(s.pid):
        raise CrpmError(f"could not stop PID {s.pid}")
    time.sleep(RESTART_GAP)
    if pane:
        r = subprocess.run([*tm, "respawn-pane", "-t", pane_id, "-c", str(s.cwd), cmd],
                           capture_output=True, text=True)
        subprocess.run([*tm, "set-option", "-p", "-u", "-t", pane_id, "remain-on-exit"], capture_output=True)
        if r.returncode != 0:
            raise CrpmError(f"respawn failed: {r.stderr.strip()}. Run in {s.cwd}:\n  {cmd}")
        time.sleep(RECONNECT_SETTLE)
        dead = subprocess.run([*tm, "display-message", "-p", "-t", pane_id, "#{pane_dead}"],
                              capture_output=True, text=True).stdout.strip()
        if dead != "0":
            raise CrpmError(f"claude exited right away. To see why, run in {s.cwd}:\n  {cmd}")
        name = subprocess.run([*tm, "display-message", "-p", "-t", pane_id, "#{session_name}"],
                              capture_output=True, text=True).stdout.strip()
        return f"restarted in the same tmux pane: tmux -S {sock} attach -t {name}"
    short = short_id(s.session_id) if s.session_id else s.conversation[:8]
    return launch_detached(cfg, reconnect_name(s.cwd.name, short), s.cwd, cmd, s.key)


def session_project(cfg: dict, s: LiveSession) -> str | None:
    """The projects_dir folder a session runs in (its worktree is inside it), if any."""
    root = cfg["projects_dir"]
    return s.cwd.relative_to(root).parts[0] if root in s.cwd.parents else None


def session_info(cfg: dict, s: LiveSession, kids: dict[int, list[int]]) -> dict:
    """A session as plain data, for `crpm sessions --json` and the web dashboard. `kids` is one
    children_map() for the whole listing: building it scans all of /proc."""
    project = session_project(cfg, s)
    rel = Path(*s.cwd.relative_to(cfg["projects_dir"]).parts[1:]) if project else s.cwd  # within its project
    wt = bridge_worktree(s.cwd)
    parts = s.cwd.parts
    worktree = wt[0].name if wt else (parts[parts.index("worktrees") + 1]
                                      if ".claude" in parts and "worktrees" in parts[:-1] else "")
    return {"key": s.key, "session_id": s.session_id, "conversation": s.conversation,
            "remote": bool(s.session_id),
            "url": f"https://claude.ai/code/{s.session_id}" if s.session_id else "",
            "name": s.name, "kind": s.kind, "status": s.status, "pid": s.pid, "project": project,
            "folder": str(rel), "worktree": worktree, "tmux": s.tmux, "last_active": s.updated, "handle": s.handle,
            "jobs": len(session_jobs(s.pid, kids))}


def project_sessions(cfg: dict, project: str | None = None, include_local: bool = True) -> list[dict]:
    """Running sessions (session_info), optionally only one project's, sorted by project and name."""
    kids = children_map()
    out = [session_info(cfg, s, kids) for s in live_sessions(include_local=include_local)]
    if project is not None:
        out = [i for i in out if i["project"] == project]
    return sorted(out, key=lambda i: ((i["project"] or "~").lower(), i["name"].lower(), i["key"]))


# --------------------------------------------------------------------------- new-session

NEW_SESSION_PREFIX = "sess-"   # must not start with session_prefix (the daemon would stop it)
REGISTER_TIMEOUT = 45.0        # seconds to wait for the new session to connect to claude.ai


def git_has_commit(path: Path) -> bool:
    return subprocess.run(["git", "-C", str(path), "rev-parse", "--verify", "-q", "HEAD"],
                          capture_output=True).returncode == 0


def wait_for_session(pane_pid: int, timeout: float) -> LiveSession | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for s in live_sessions():
            if pane_pid in (s.pid, s.parent_pid):
                return s
        if proc_start(pane_pid) is None:
            return None
        time.sleep(1)
    return None


@dataclass
class NewSession:
    name: str
    url: str
    folder: str
    tmux: str
    message: str


def new_session(cfg: dict, project: Path, prompt: str | None = None, name: str | None = None,
                here: bool = False) -> NewSession:
    """Start a Remote Control session in `project` (in a new worktree unless `here`) and wait
    until it connects to claude.ai."""
    project = project.resolve()
    if not project.is_dir():
        raise CrpmError(f"no project folder {project}")
    stamp = time.strftime("%m%d-%H%M%S")
    name = name or f"{project.name}-{stamp}"
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or stamp

    argv = [cfg["claude_bin"]]
    use_worktree = (project / ".git").exists() and not here
    if use_worktree:
        if not git_has_commit(project):
            raise CrpmError(f"{project.name} has no commits yet, and a worktree is made from one. "
                            "Commit first, or work in the project folder (--here).")
        if (project / ".claude" / "worktrees" / slug).exists():
            raise CrpmError(f"worktree {slug} already exists; pick another name")
        argv.append(f"--worktree={slug}")
    if cfg["permission_mode"]:
        argv += ["--permission-mode", cfg["permission_mode"]]
    argv.append(f"--remote-control={name}")
    if prompt:
        argv += ["--", prompt]
    cmd = shlex.join(argv)

    tname = session_name(NEW_SESSION_PREFIX, f"{project.name}-{slug}")
    t = Tmux(cfg["tmux_socket"])
    if t.has(tname):
        raise CrpmError(f"tmux session {tname} already exists; pick another name")
    started = launch_detached(cfg, tname, project, cmd,
                              f"{name} ({'worktree ' + slug if use_worktree else 'in ' + str(project)})")
    pane_pid = int(t.run("display-message", "-p", "-t", tname, "#{pane_pid}").stdout.strip() or 0)
    s = wait_for_session(pane_pid, REGISTER_TIMEOUT)
    if s:
        url = f"https://claude.ai/code/{s.session_id}"
        return NewSession(name, url, str(s.cwd), tname, f"{started}\n  connected: {url}\n  folder: {s.cwd}")
    if t.has(tname) and not t.is_dead(tname):
        raise CrpmError(f"{started}\n  not connected to claude.ai after {REGISTER_TIMEOUT:.0f}s; it may be "
                        f"waiting on a prompt. Attach to check: tmux -L {cfg['tmux_socket']} attach -t {tname}")
    raise CrpmError(f"claude exited. To see why, run in {project}:\n  {cmd}")


# --------------------------------------------------------------------------- end-session
# Archiving a session in the app disconnects it but leaves its process (and MCP servers) running
# here. Ending one stops the process and whatever it started; its transcript and worktree stay,
# so `claude --resume <conversation>` still works.

SHELL_JOB = "shell-snapshots/snapshot-"   # how Claude Code's Bash tool starts each command
JOB_CMD = re.compile(r"&& eval '(.*)' < /dev/null", re.S)
END_WORKERS = 8                            # sessions ended in parallel by end_sessions()


def proc_table() -> dict[int, tuple[int, int, int]]:
    """{pid: (ppid, process group, session)} for every process, from one pass over /proc."""
    out = {}
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            f = (proc / "stat").read_text().rsplit(")", 1)[1].split()
            out[int(proc.name)] = (int(f[1]), int(f[2]), int(f[3]))
        except (OSError, ValueError, IndexError):
            continue
    return out


def children_map(table: dict[int, tuple[int, int, int]] | None = None) -> dict[int, list[int]]:
    """{ppid: [pid, ...]} for every process, from one pass over /proc (or from `table`)."""
    kids: dict[int, list[int]] = {}
    for pid, (ppid, _, _) in (table if table is not None else proc_table()).items():
        if ppid:
            kids.setdefault(ppid, []).append(pid)
    return kids


def descendants(pid: int, kids: dict[int, list[int]]) -> list[int]:
    out, todo = [], list(kids.get(pid, []))
    while todo:
        p = todo.pop()
        out.append(p)
        todo.extend(kids.get(p, []))
    return out


def session_jobs(pid: int, kids: dict[int, list[int]]) -> list[str]:
    """Commands a session's Bash tool is running right now: background jobs, or the current command."""
    jobs = []
    for child in kids.get(pid, []):
        argv = proc_argv(child)
        if not any(SHELL_JOB in a for a in argv):
            continue  # an MCP server or the like, which ends with the session anyway
        m = JOB_CMD.search(argv[-1])
        jobs.append(m.group(1).replace("'\"'\"'", "'") if m else argv[-1])
    return jobs


def dirty_files(path: Path) -> int | None:
    """Uncommitted files in the git checkout at `path`, or None if it isn't one (or git is slow)."""
    try:
        r = subprocess.run(["git", "--no-optional-locks", "-C", str(path), "status", "--porcelain"],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return len(r.stdout.splitlines()) if r.returncode == 0 else None


def end_check(cfg: dict, s: LiveSession, kids: dict[int, list[int]] | None = None) -> dict:
    """What ending `s` would cost: session_info plus the running jobs, uncommitted files, and
    `blocked` (why it needs force, or "")."""
    kids = kids if kids is not None else children_map()
    jobs = session_jobs(s.pid, kids)
    blocked = []
    if s.status != "idle":
        blocked.append(s.status)
    if jobs:
        blocked.append(f"running {len(jobs)} job{'s' if len(jobs) > 1 else ''}")
    if is_ancestor(s.pid):
        blocked = ["this command runs inside it"]
    return {**session_info(cfg, s, kids), "job_commands": jobs, "dirty": dirty_files(s.cwd),
            "blocked": ", ".join(blocked), "self": is_ancestor(s.pid)}


class NotIdle(CrpmError):
    """The session is busy or running jobs, so ending it needs force (the dashboard asks again)."""
    code = "not_idle"


def end_session(cfg: dict, s: LiveSession, force: bool = False, offline_only: bool = False) -> str:
    """Stop a session's process and everything it started. Its transcript and worktree are kept.
    offline_only: refuse if it's on Remote Control (Clean up only offers sessions that aren't)."""
    label = s.name or s.key
    if is_ancestor(s.pid):
        raise CrpmError(f"{label}: this command runs inside that session; end it from somewhere else")
    if s.started and proc_start(s.pid) != s.started:
        raise CrpmError(f"{label} is no longer running")
    if offline_only and s.session_id:
        raise CrpmError(f"{label} is on Remote Control now, so Clean up left it running")
    kids = children_map()
    jobs = session_jobs(s.pid, kids)
    if not force and (s.status != "idle" or jobs):
        why = ", ".join(([f"status {s.status}"] if s.status != "idle" else []) +
                        ([f"{len(jobs)} running job(s)"] if jobs else []))
        raise NotIdle(f"skipped {label}: no longer idle ({why})" if offline_only   # Clean up can't force
                      else f"{label} isn't idle ({why}); force it to end anyway")
    # a reattached session's tmux pane runs its `remote-control --session-id` server, not claude
    pane = find_pane(s.parent_pid if s.kind == "reattached" else s.pid)
    # What it started: MCP servers, shells, their children. Keep collecting while it shuts down:
    # a process it starts shows up as its child until the moment it exits, so nothing it spawns
    # late (a forced, busy session may be mid-command) is missed. (Pausing it with SIGSTOP instead
    # would upset job control when it runs in the foreground of an interactive shell.)
    started: dict[int, str | None] = {}
    since = boot_ticks() - 1   # (clock ticks) only processes started after this can be shutdown orphans

    def ours(p: int, st: str | None) -> bool:   # still the process it was when collected
        return bool(st) and proc_start(p) == st

    def collect() -> None:
        table = proc_table()
        tree = children_map(table)
        roots = ([s.pid] if ours(s.pid, s.started) else []) + [p for p, st in started.items() if ours(p, st)]
        for p in roots:
            for d in descendants(p, tree):
                if d not in started:
                    started[d] = proc_start(d)
        # A child started just before its parent exited is re-parented away, so it's no longer a
        # descendant. It does keep the process group and session it was born in, so also take
        # processes in a group or session led by the session or a process it started (unless that
        # leader's PID now belongs to something else) -- but only ones started since crpm began
        # ending it: anything older was detached on purpose (`nohup dev-server &`) and is left alone.
        leaders = {p for p, st in [(s.pid, s.started), *started.items()] if st and proc_start(p) in (None, st)}
        for pid, (_, pgid, sid) in table.items():
            if pid not in started and pid != s.pid and (pgid in leaders or sid in leaders):
                st = proc_start(pid)
                if st and st.isdigit() and int(st) >= since:
                    started[pid] = st
    collect()
    if not terminate(s.pid, while_waiting=collect, expect_start=s.started):
        raise CrpmError(f"{label}: could not stop PID {s.pid}")
    server_note = ""
    if s.kind == "reattached" and s.parent_alive():   # its server only served this session
        if not terminate(s.parent_pid, expect_start=s.parent_started):
            server_note = f" Its remote-control server (PID {s.parent_pid}) would not stop."
    collect()   # anything its surviving shells started meanwhile
    # Claude Code stops its MCP servers and shells on exit; stop whatever it left behind
    left = [p for p, start in started.items() if start and proc_start(p) == start]
    stopped = len(left)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for p in left:
            try:
                os.kill(p, sig)
            except ProcessLookupError:
                pass
        time.sleep(1)
        left = [p for p in left if proc_start(p) == started[p]]
        if not left:
            break
    # a tmux session crpm made for it closes with it; clear one left behind with a dead pane
    tm = Tmux(cfg["tmux_socket"])
    if pane and Path(pane[0]).name == cfg["tmux_socket"] and s.tmux.startswith((NEW_SESSION_PREFIX, RECONNECT_PREFIX)) \
            and tm.has(s.tmux) and tm.is_dead(s.tmux):
        tm.kill(s.tmux)
    extra = f"; also stopped {stopped} process(es) it left running" if stopped else ""
    has_transcript = any((claude_config_dir() / "projects").glob(f"*/{s.conversation}.jsonl"))
    return f"ended {label}{extra}. " + (f"Its transcript is kept: claude --resume {s.conversation}" if has_transcript
                                         else "It had no conversation yet, so there's nothing to resume.") + server_note


HANDLE = re.compile(r"^(\d+)\.(\d+)$")


def find_session(key: str, sessions: list[LiveSession] | None = None) -> LiveSession:
    """The one running session `key` names: a handle ("<pid>.<start>", exact), a claude.ai session
    ID, or a conversation ID. An ID that more than one process is running is refused."""
    sessions = sessions if sessions is not None else live_sessions(include_local=True)
    if HANDLE.match(key):
        for s in sessions:
            if s.handle == key:
                return s
        raise CrpmError(f"session {key} is no longer running")
    short = short_id(key)
    hits = [s for s in sessions if short and short in (short_id(s.session_id), s.conversation)]
    if len(hits) > 1:
        raise CrpmError(f"{len(hits)} running sessions match {key}; name one by its handle: "
                        + ", ".join(s.handle for s in hits))
    if not hits:
        raise CrpmError(f"no running session {key}")
    return hits[0]


def end_sessions(cfg: dict, keys: list[str], force: bool = False, offline_only: bool = False) -> list[dict]:
    """End several sessions in parallel -> [{key, ok, message}] in the order given. Repeated keys are
    ended once. Pass handles (LiveSession.handle) where you have them: they can't be ambiguous."""
    from concurrent.futures import ThreadPoolExecutor
    sessions = live_sessions(include_local=True)
    keys = list(dict.fromkeys(keys))

    def one(key: str) -> dict:
        try:
            s = find_session(key, sessions)
            return {"key": key, "ok": True, "message": end_session(cfg, s, force, offline_only)}
        except CrpmError as e:
            return {"key": key, "ok": False, "message": str(e)}
        except Exception as e:  # report it with the others: earlier sessions may already be ended
            log.exception("ending %s failed", key)
            return {"key": key, "ok": False, "message": f"{key}: unexpected error: {e}"}
    with ThreadPoolExecutor(END_WORKERS) as pool:
        return list(pool.map(one, keys))


CLEANUP_SUGGEST_AGE = 24 * 3600   # Clean up pre-selects sessions idle at least this long
CLEANUP_RECENT_AGE = 3600         # ...and warns about ones active more recently (may still be in use)


def tmux_panes(cfg: dict) -> dict[int, tuple[bool, bool]]:
    """{pid of each tmux pane's process: (a client is attached to its session, it's a project's
    remote-control server pane)}, across all of this user's tmux servers, one call per server."""
    out: dict[int, tuple[bool, bool]] = {}
    sock_dir = Path(os.environ.get("TMUX_TMPDIR", "/tmp")) / f"tmux-{os.getuid()}"
    for sock in sorted(sock_dir.glob("*")):
        if not sock.is_socket():
            continue
        r = subprocess.run(["tmux", "-S", str(sock), "list-panes", "-a", "-F",
                            "#{pane_pid}\t#{session_attached}\t#{session_name}"], capture_output=True, text=True)
        for line in r.stdout.splitlines():
            pid, attached, name = (line.split("\t") + ["", ""])[:3]
            if pid.isdigit():
                server = sock.name == cfg["tmux_socket"] and name.startswith(cfg["session_prefix"])
                out[int(pid)] = (attached not in ("", "0"), server)
    return out


def has_terminal(pid: int) -> bool:
    """Whether the process has a controlling terminal (/proc/<pid>/stat tty_nr)."""
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[4]) != 0
    except (OSError, ValueError, IndexError):
        return False


def where_visible(s: LiveSession, panes: dict[int, tuple[bool, bool]]) -> str:
    """Where someone may be looking at this session right now, or "" if nowhere: Clean up doesn't
    pre-select sessions that are open somewhere, since those may be in use."""
    p = s.pid
    while p > 1:   # up to the tmux pane it runs in, however many shells deep
        if p in panes:
            attached, server = panes[p]
            # a project server's pane shows the server, not the sessions it spawned
            return "open in an attached tmux session" if attached and not server else ""
        p = proc_ppid(p)
    return "open in a terminal" if has_terminal(s.pid) else ""


def cleanup_eligible(info: dict) -> bool:
    """Whether Clean up offers a session (session_info/end_check dict): the app can't reach it (not
    on Remote Control), it's idle, running nothing, and isn't the session crpm itself runs in."""
    return not info["remote"] and info["status"] == "idle" and not info["jobs"] and not is_ancestor(info["pid"])


def cleanup_candidates(cfg: dict) -> list[dict]:
    """Sessions Clean up offers, oldest activity first. Usually ones archived in the app, but a live
    session that dropped off Remote Control, or a plain terminal session, looks the same. So only
    ones idle for a day and not open anywhere (`visible`) are `suggested` (pre-selected), and
    recently active ones are flagged `recent`."""
    from concurrent.futures import ThreadPoolExecutor
    kids = children_map()
    panes = tmux_panes(cfg)
    now = time.time()
    eligible = [s for s in live_sessions(include_local=True) if cleanup_eligible(session_info(cfg, s, kids))]
    with ThreadPoolExecutor(END_WORKERS) as pool:   # end_check runs `git status`, slow in big repos
        out = list(pool.map(lambda s: end_check(cfg, s, kids), eligible))
    for s, c in zip(eligible, out):
        idle = now - c["last_active"] if c["last_active"] else None   # None: unknown
        c["visible"] = where_visible(s, panes)
        c["suggested"] = idle is not None and idle >= CLEANUP_SUGGEST_AGE and not c["visible"]
        c["recent"] = idle is not None and idle < CLEANUP_RECENT_AGE
    return sorted(out, key=lambda i: i["last_active"] or now)   # unknown age sorts as newest


def fmt_age(ts: float) -> str:
    sec = max(0.0, time.time() - ts) if ts else 0
    if not ts:
        return "?"
    if sec < 5400:
        return f"{sec / 60:.0f}m ago"
    if sec < 129600:
        return f"{sec / 3600:.0f}h ago"
    return f"{sec / 86400:.0f}d ago"


def parse_age(text: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", text.strip())
    if not m:
        raise CrpmError(f"not a duration: {text!r} (e.g. 90m, 12h, 3d)")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


# --------------------------------------------------------------------------- session registry
# Claude Code deletes its per-process session records, so after a reboot nothing says which sessions
# were running. The daemon keeps its own list in log_dir/sessions.json: every Remote Control session
# it sees, tagged with the kernel boot it was seen in, and when it ended if it ended while the machine
# stayed up. A session still running at the end of the previous boot was interrupted by the restart,
# unless the daemon had been stopped before that boot ended: then it can't tell, and says nothing.
# Only the daemon writes sessions.json. The CLI and the dashboard record failed and dismissed
# reconnects in log_dir/reconnects.json instead.

REGISTRY_KEEP = 14 * 24 * 3600  # forget sessions not seen for this long
REGISTRY_HEARTBEAT = 15.0       # seconds between registry writes when nothing changes
SHUTDOWN_GRACE = 15.0           # sessions that ended this close to the daemon's last look died with the boot
UNSURE_GRACE = 600.0            # the same, for sessions that ended while systemctl wasn't answering
STOP_NEAR_END = 300.0           # a daemon stop this close to its boot's last journal entry was the shutdown
BOOTS_KEEP = 5                  # recent boots remembered even if no session ran in them
SHORT_BOOT = 30 * 60            # sessions interrupted before a boot this short (watched to its end) are
                                # still offered after it: a second reboot right after the first loses nothing
RESTART_CHAIN = 4               # how many such boots to look back through
BOOT_GAP = 15 * 60              # without the journal: the daemon's last look at the previous boot must be
                                # this close to this boot's start, or a boot without the daemon may lie between
REATTACH_WINDOW = 4.5 * 3600    # Claude Code reattaches app sessions for about 4h after they stop

# Flags of an interactive session that resuming it keeps. Everything else is dropped: --resume,
# --continue, --worktree (it would make a new worktree), --print, and the first message.
RESUME_BOOL = {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--strict-mcp-config",
               "--verbose", "--ide", "--chrome", "--no-chrome", "--brief", "--bare", "--safe-mode",
               "--restricted", "--disable-slash-commands", "--ax-screen-reader"}
RESUME_VALUE = {"--permission-mode", "--model", "--fallback-model", "--effort", "--agent", "--agents",
                "--settings", "--setting-sources", "--system-prompt", "--system-prompt-file",
                "--append-system-prompt", "--append-system-prompt-file", "--plugin-dir", "--plugin-url",
                "--autocompact", "--max-budget-usd", "--permission-prompts", "--debug-file", "--name", "-n"}
RESUME_MANY = {"--add-dir", "--mcp-config", "--allowedTools", "--allowed-tools", "--disallowedTools",
               "--disallowed-tools", "--tools", "--betas"}


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def registry_path(cfg: dict) -> Path:
    return Path(cfg["log_dir"]).expanduser() / "sessions.json"


def load_registry(cfg: dict) -> dict:
    """{"sessions": {session_id: entry}, "boots": {boot_id: last heartbeat},
    "stopped": {boot_id: {"at": when the daemon stopped, "shutdown": did systemctl say the machine was
    going down}}, for boots that ended (or are running) without the daemon after that,
    "boot_start": {boot_id: when that boot started}}"""
    try:
        d = json.loads(registry_path(cfg).read_text())
        if isinstance(d.get("sessions"), dict) and isinstance(d.get("boots"), dict):
            d["sessions"] = {k: e for k, e in d["sessions"].items() if valid_entry(k, e)}
            d["boots"] = {b: t for b, t in d["boots"].items() if isinstance(t, (int, float))}
            stopped = d.get("stopped")
            d["stopped"] = {b: v for b, v in (stopped if isinstance(stopped, dict) else {}).items()
                            if isinstance(v, dict) and "at" in v}
            starts = d.get("boot_start")
            d["boot_start"] = {b: t for b, t in (starts if isinstance(starts, dict) else {}).items()
                               if isinstance(t, (int, float))}
            return d
    except (OSError, ValueError, AttributeError):
        pass
    return {"sessions": {}, "boots": {}, "stopped": {}, "boot_start": {}}


def valid_entry(sid, e) -> bool:
    """A registry entry with the fields the readers rely on (a hand-edited or damaged one is dropped)."""
    num = (int, float)
    return isinstance(e, dict) and e.get("session_id") == sid and isinstance(e.get("cwd"), str) \
        and isinstance(e.get("kind"), str) and isinstance(e.get("last_seen"), num) \
        and isinstance(e.get("first_seen", 0), num) and isinstance(e.get("ended_at") or 0, num)


def write_json(path: Path, data: dict) -> None:
    """Replace `path` atomically. The temp file is unique, so concurrent writers never share one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


_marks_lock = threading.Lock()


@contextlib.contextmanager
def marks_locked(cfg: dict):
    """Serialize read-modify-write of reconnects.json across threads (reconnect_all, the threaded
    dashboard) and processes (CLI and dashboard at once)."""
    path = reconnects_path(cfg).with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with _marks_lock, open(path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def save_registry(cfg: dict, reg: dict) -> None:
    write_json(registry_path(cfg), reg)


def reconnects_path(cfg: dict) -> Path:
    return Path(cfg["log_dir"]).expanduser() / "reconnects.json"


def load_reconnects(cfg: dict) -> dict[str, dict]:
    """{session_id: {"at": time, "failed": error} or {"at": time, "dismissed": true}}"""
    try:
        d = json.loads(reconnects_path(cfg).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    return {k: v for k, v in d.items() if isinstance(v, dict) and isinstance(v.get("at", 0), (int, float))}


def mark_reconnect(cfg: dict, sids: list[str], **what) -> None:
    """Record that reconnecting these sessions failed (failed=error) or was dismissed (dismissed=True).
    A mark only counts until the session is seen running again."""
    with marks_locked(cfg):
        d, now = load_reconnects(cfg), time.time()
        d = {k: v for k, v in d.items() if now - v.get("at", 0) < REGISTRY_KEEP}
        for sid in sids:
            d[sid] = {"at": now, **what}
        write_json(reconnects_path(cfg), d)


def launch_flags(argv: list[str]) -> dict:
    """What resuming an interactive claude should keep from its command line:
    {"args": [kept flags], "rc_name": its --remote-control name or None}."""
    args: list[str] = []
    rc_name, i = None, 1
    while i < len(argv):
        arg = argv[i]
        i += 1
        if arg == "--":
            break  # the rest is the first message
        flag, eq, val = arg.partition("=")
        if flag in ("--remote-control", "--rc"):  # optional value
            if eq:
                rc_name = val
            elif i < len(argv) and not argv[i].startswith("-"):
                rc_name, i = argv[i], i + 1
        elif flag in RESUME_BOOL:
            args.append(arg)
        elif flag in RESUME_VALUE:
            if eq:
                args.append(arg)
            elif i < len(argv):
                args += [arg, argv[i]]
                i += 1
        elif flag in RESUME_MANY:
            vals = [val] if eq else []
            while i < len(argv) and not argv[i].startswith("-"):
                vals.append(argv[i])
                i += 1
            if vals:
                args += [flag, *vals]
    return {"args": args, "rc_name": rc_name}


def track_sessions(cfg: dict, reg: dict, live: list[LiveSession],
                   shutting_down=lambda: shutdown_begun()) -> bool:
    """Update the registry from the sessions running now. True if anything but timestamps changed.
    Sessions that go away once shutdown has begun are not marked ended: the shutdown ended them
    (login sessions can be stopped well before the daemon is)."""
    now, boot = time.time(), boot_id()
    sessions: dict[str, dict] = reg["sessions"]
    before = {k: (e.get("conversation"), e.get("boot"), e.get("ended_at") is None) for k, e in sessions.items()}
    seen = set()
    for s in live:
        if not s.session_id:
            continue
        seen.add(s.session_id)
        e = sessions.setdefault(s.session_id, {"session_id": s.session_id, "first_seen": now})
        if e.get("boot") != boot or e.get("ended_at") is not None:
            e["first_seen"] = now  # running again (after a reboot, or served again): a new run
            e.pop("ended_unsure", None)
        e.update(conversation=s.conversation, cwd=str(s.cwd), name=s.name, kind=s.kind,
                 project=session_project(cfg, s) or "", tmux=s.tmux, boot=boot, last_seen=now, ended_at=None)
        argv = proc_argv(s.pid) if s.kind == "terminal" else []
        if argv:  # empty once the process is exiting (at shutdown): keep what was read while it ran
            e["flags"] = launch_flags(argv)
    gone = [e for sid, e in sessions.items()
            if sid not in seen and e.get("boot") == boot and e.get("ended_at") is None]
    sd = shutting_down() if gone else False  # only asks systemctl when a session just went away
    if sd is not True:
        for e in gone:
            e["ended_at"] = now
            if sd is None:  # can't tell if shutdown took it: see UNSURE_GRACE
                e["ended_unsure"] = True
    for sid in [k for k, e in sessions.items() if now - e.get("last_seen", 0) > REGISTRY_KEEP]:
        del sessions[sid]
    reg["boots"][boot] = now
    reg.setdefault("boot_start", {}).setdefault(boot, boot_time())
    recent = sorted(reg["boots"], key=reg["boots"].get, reverse=True)[:BOOTS_KEEP]
    used = {e.get("boot") for e in sessions.values()} | set(recent)
    reg["boots"] = {b: t for b, t in reg["boots"].items() if b in used}
    reg["stopped"] = {b: t for b, t in reg.get("stopped", {}).items() if b in reg["boots"]}
    reg["boot_start"] = {b: t for b, t in reg.get("boot_start", {}).items() if b in reg["boots"]}
    return before != {k: (e.get("conversation"), e.get("boot"), e.get("ended_at") is None)
                      for k, e in sessions.items()}


def previous_boot(reg: dict, boot: str) -> str | None:
    """The latest boot the registry knows before `boot` (the journal knows better: last_restart)."""
    upto = reg["boots"].get(boot, float("inf"))
    earlier = [(t, b) for b, t in reg["boots"].items() if b != boot and t < upto]
    return max(earlier)[1] if earlier else None


def norm_boot(b: str) -> str:
    return b.replace("-", "").lower()


_journal_boots: list[tuple[str, float]] | None | bool = False  # False: not read yet


_journal_failed = 0.0
JOURNAL_RETRY = 60.0
JOURNAL_CACHE = (Path(os.environ["XDG_RUNTIME_DIR"]) / "crpm" / "journal-boots.json"
                 if os.environ.get("XDG_RUNTIME_DIR") else None)


def journal_boots() -> list[tuple[str, float]] | None:
    """[(boot ID, time of its last journal entry)], oldest first; None if the journal can't say.

    A successful read is kept for the rest of the boot: only earlier boots matter, and they don't
    change. It is shared with the other crpm processes (daemon, dashboard, CLI) through
    JOURNAL_CACHE, in the runtime directory, which the next boot starts without, since listing
    boots reads the whole journal and can take seconds. A failed read is retried after
    JOURNAL_RETRY (journald may be busy at boot).

    Without access to the system journal (not in group systemd-journal or adm) this lists only the
    boots with entries in the user's own journal. That is still the real boot sequence for crpm's
    purposes: the user's systemd manager logs there in every boot it runs, so a boot missing from
    the list is one where no user service and no login ran, and no session could have been
    closed in it."""
    global _journal_boots, _journal_failed
    if _journal_boots is False and JOURNAL_CACHE:
        try:
            c = json.loads(JOURNAL_CACHE.read_text())
            if c.get("boot") == boot_id():
                _journal_boots = [(str(b), float(t)) for b, t in c["boots"]] or None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    if _journal_boots is False and time.time() - _journal_failed >= JOURNAL_RETRY:
        try:
            r = subprocess.run(["journalctl", "--list-boots", "-o", "json", "--no-pager"],
                               capture_output=True, text=True, timeout=10)
            if r.returncode != 0:
                _journal_failed = time.time()
            else:
                try:
                    boots = [(norm_boot(b["boot_id"]), int(b["last_entry"]) / 1e6)
                             for b in json.loads(r.stdout)]
                except (ValueError, KeyError, TypeError):
                    # systemd before 251 lists boots as text only. That won't change: stop asking.
                    log.warning("journalctl --list-boots gave no JSON (systemd older than 251?); deciding "
                                "which sessions a restart interrupted without the journal")
                    boots = []
                if boots and norm_boot(boot_id()) not in {b for b, _ in boots}:
                    _journal_failed = time.time()  # this boot hasn't reached the journal yet
                    return None
                _journal_boots = boots or None  # no boots at all: the journal can't say, and won't
                if JOURNAL_CACHE:
                    with contextlib.suppress(OSError):
                        write_json(JOURNAL_CACHE, {"boot": boot_id(), "boots": boots})
        except (OSError, subprocess.TimeoutExpired):
            _journal_failed = time.time()
    return _journal_boots or None


def boot_time() -> float | None:
    """When this boot started (btime in /proc/stat)."""
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def boot_start(reg: dict, boot: str) -> float | None:
    return boot_time() if boot == boot_id() else reg.get("boot_start", {}).get(boot)


def last_restart(reg: dict, boot: str) -> tuple[str, float] | None:
    """(previous boot, the last moment the daemon saw it) if the daemon watched that boot to its end;
    None if there is no previous boot, the daemon didn't run in it, or it was stopped well before
    the boot ended (then sessions could end unseen, so none can be called interrupted)."""
    jb, end = journal_boots(), None
    ids = [b for b, _ in jb or []]
    if norm_boot(boot) in ids and ids.index(norm_boot(boot)) > 0:  # the journal knows the previous boot
        prev_id, end = jb[ids.index(norm_boot(boot)) - 1]
        prev = next((b for b in reg["boots"] if norm_boot(b) == prev_id), None)
        if prev is None:
            return None  # the daemon never ran in the previous boot
    else:  # the journal doesn't keep earlier boots: go by the boots the registry knows
        prev = previous_boot(reg, boot)
        if prev is None:
            return None
    stop = reg.get("stopped", {}).get(prev)
    last = stop["at"] if stop else reg["boots"][prev]  # no stop recorded: power loss, crash or SIGKILL
    if end is not None:
        # The daemon must have watched until the boot ended. If it stopped, or died without recording
        # a stop, well before then, sessions could have ended unseen. A stop that systemctl called
        # the shutdown counts however long the rest of the shutdown took (stop-job timeouts).
        near_end = end - last <= STOP_NEAR_END or bool(stop and stop.get("shutdown") is True)
        return (prev, last) if near_end else None
    # Nothing confirms that `prev` was the boot right before this one; the daemon may have missed
    # one. Only trust it if this boot started soon after the daemon's last look at `prev`.
    start = boot_start(reg, boot)
    if start is None or not -60 <= start - last <= BOOT_GAP:
        return None
    if stop and stop.get("shutdown") is False:
        return None  # stopped while the machine stayed up
    return prev, last


def restarts(reg: dict, boot: str) -> list[tuple[str, float]]:
    """The restarts whose sessions are still waiting: the last one, and before it the restarts that
    ended each short boot (under SHORT_BOOT, watched to its end) between it and this boot. After a
    longer boot the banner has had its chance, so older sessions are no longer offered."""
    out: list[tuple[str, float]] = []
    last = last_restart(reg, boot)
    while last and len(out) < RESTART_CHAIN:
        out.append(last)
        prev, look = last
        start = boot_start(reg, prev)
        if start is None or look - start > SHORT_BOOT:
            break
        last = last_restart(reg, prev)
    return out


def interrupted(reg: dict, e: dict, boot: str, chain: list[tuple[str, float]] | None = None) -> bool:
    """Was this session running when the machine restarted (the last time, or just before a short boot)?"""
    for b, look in restarts(reg, boot) if chain is None else chain:
        if e.get("boot") == b:
            grace = UNSURE_GRACE if e.get("ended_unsure") else SHUTDOWN_GRACE
            return e.get("ended_at") is None or e["ended_at"] >= look - grace
    return False


SYSTEM_UP = ("running", "degraded", "starting", "initializing", "maintenance")


def shutdown_answer() -> bool | None:
    """Is the machine shutting down? True only if systemctl says "stopping", False if it says the
    system is up, None if it can't say (no answer, or "offline" in a container). Only a True may
    overrule the journal; without the journal, None counts as shutting down (BOOT_GAP bounds it),
    since offering a closed session is easier to undo (Dismiss) than losing a running one."""
    state = system_state()
    return True if state == "stopping" else False if state in SYSTEM_UP else None


_systemctl_answered = False


def system_state() -> str:
    """`systemctl is-system-running`: "stopping" once shutdown has begun; "" if it can't say."""
    global _systemctl_answered
    try:
        r = subprocess.run(["systemctl", "is-system-running"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    state = r.stdout.strip()
    _systemctl_answered = _systemctl_answered or bool(state)
    return state


def shutdown_begun() -> bool | None:
    """Has shutdown begun? True if systemctl says "stopping"; None if it has gone silent after
    answering before in this process (D-Bus busy or gone mid-shutdown, or just hung); False
    otherwise, including where it never answers (containers)."""
    state = system_state()
    return True if state == "stopping" else None if not state and _systemctl_answered else False


@contextlib.contextmanager
def conversation_locked(cfg: dict, conv: str):
    """Hold a lock for this conversation, across threads and processes (flock on its own file)."""
    if not re.fullmatch(r"[A-Za-z0-9-]+", conv):
        yield  # nothing to resume anyway (resume_terminal says so)
        return
    path = Path(cfg["log_dir"]).expanduser() / "locks" / f"resume-{conv}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def resuming_pid(conv: str) -> int | None:
    """A process running `claude --resume <conv>` (or -r), whether or not it has registered yet."""
    if not conv:
        return None
    for proc in Path("/proc").glob("[0-9]*"):
        argv = proc_argv(int(proc.name))
        for i, a in enumerate(argv):
            if a == f"--resume={conv}" or a in ("--resume", "-r") and argv[i + 1:i + 2] == [conv]:
                return int(proc.name)
    return None


def resume_terminal(cfg: dict, e: dict) -> str:
    """Resume an interactive session's conversation, Remote Control on, in a detached tmux session.
    The session comes back under its old session ID and claude.ai URL: tested 2026-11-21 (a session
    resumed after a simulated reboot was served under its previous session_... ID), so waiting
    for the old ID in reconnect_all is right."""
    sid, cwd, conv = e["session_id"], Path(e["cwd"]), e.get("conversation") or ""
    projects = claude_config_dir() / "projects"
    transcript = projects / re.sub(r"[^A-Za-z0-9]", "-", str(cwd)) / f"{conv}.jsonl"
    # Claude Code shortens long folder names, so look for the conversation in any project folder too.
    if not conv or not (transcript.exists() or any(projects.glob(f"*/{glob.escape(conv)}.jsonl"))):
        raise CrpmError(f"its conversation's transcript ({conv or '?'}.jsonl under {projects}) is gone, "
                        "so there is nothing to resume")
    flags = e.get("flags") or {}
    rc_name = flags.get("rc_name") or e.get("name") or cwd.name
    argv = [cfg["claude_bin"], "--resume", conv, *flags.get("args", []), f"--remote-control={rc_name}"]
    tmux = e.get("tmux") or ""
    if not tmux.startswith(NEW_SESSION_PREFIX):  # only reuse names crpm gave it, on crpm's tmux server
        tmux = reconnect_name(e.get("project") or cwd.name, sid)
    return launch_detached(cfg, tmux, cwd, shlex.join(argv), f"{e.get('name') or sid} ({sid})")


def valid_sid(session_id: str) -> str:
    short = short_id(session_id)
    if not re.fullmatch(r"[A-Za-z0-9]+", short):
        raise CrpmError(f"not a session ID: {session_id}")
    return f"session_{short}"


def reconnect(cfg: dict, session_id: str, worktree: Path | None = None) -> str:
    """Bring a stopped session back on Remote Control, whatever kind it was. `worktree`: its spawned
    worktree, if known (it may be outside projects_dir). Records a failure, so `reconnect --all`
    and the dashboard stop counting it as waiting."""
    sid = valid_sid(session_id)
    try:
        return _reconnect(cfg, sid, worktree)
    except Exception as err:
        if not isinstance(err, AlreadyRunning) and known_session(cfg, sid):  # not for a mistyped ID
            try:
                mark_reconnect(cfg, [sid], failed=str(err) or type(err).__name__)
            except OSError:
                pass
        raise


def known_session(cfg: dict, sid: str) -> bool:
    """Is this a session crpm could offer: in the registry, or a spawned session's worktree?"""
    return sid in load_registry(cfg)["sessions"] or \
        any(cfg["projects_dir"].glob(f"*/.claude/worktrees/bridge-cse_{short_id(sid)}"))


def _reconnect(cfg: dict, sid: str, worktree: Path | None = None) -> str:
    e = load_registry(cfg)["sessions"].get(sid)
    if not e:
        return reconnect_session(cfg, worktree or find_bridge_worktree(cfg, sid), sid)
    cwd = Path(e["cwd"])
    if not cwd.is_dir():
        raise CrpmError(f"it ran in {cwd}, which no longer exists")
    pid = serving_pid(sid)
    if pid:
        raise AlreadyRunning(f"{sid} is already running (PID {pid})")
    if e["kind"] == "terminal":
        conv = e.get("conversation") or ""
        # A second claude on the same conversation would interleave its transcript. The lock makes
        # parallel reconnects (reconnect_all's pool, the CLI and the dashboard at once) take turns,
        # and a claude started by an earlier turn shows in /proc at once, before it registers.
        with conversation_locked(cfg, conv):
            pid = next((s.pid for s in live_sessions(include_local=True) if conv and s.conversation == conv),
                       None) or resuming_pid(conv)
            if pid:
                raise AlreadyRunning(f"its conversation is already open in another claude (PID {pid})")
            return resume_terminal(cfg, e)
    found = bridge_worktree(cwd)
    return reconnect_session(cfg, found[0] if found else cwd, sid, e.get("project") or cwd.name)


def reconnect_all(cfg: dict, todo: list[Reconnectable] | None = None) -> list[dict]:
    """Reconnect every session the last restart interrupted, and wait for them to come back on."""
    from concurrent.futures import ThreadPoolExecutor
    todo = [r for r in reconnect_candidates(cfg) if r.waiting] if todo is None else todo

    def one(r: Reconnectable) -> dict:
        out = {**asdict(r), "url": f"https://claude.ai/code/{r.session_id}", "connected": False}
        try:
            return {**out, "ok": True, "already": False, "message": reconnect(cfg, r.session_id)}
        except AlreadyRunning as e:  # e.g. a reconnect from the dashboard and the CLI at once
            return {**out, "ok": True, "already": True, "message": str(e)}
        except Exception as e:  # one session's failure must not hide what happened to the others
            return {**out, "ok": False, "already": False, "message": str(e) or type(e).__name__}
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(one, todo))
    pending = {x["session_id"] for x in results if x["ok"] and not x["already"]}
    deadline = time.time() + REGISTER_TIMEOUT
    while pending and time.time() < deadline:
        pending -= {s.session_id for s in live_sessions()}
        if pending:
            time.sleep(1)
    for x in results:
        x["connected"] = x["ok"] and not x["already"] and x["session_id"] not in pending
    return results


def dismiss(cfg: dict, session_ids: list[str] | None = None) -> list[str]:
    """Stop offering these sessions (default: every waiting one, what the banner and `--all` count;
    failed ones keep their own Retry and Dismiss) for reconnecting."""
    if session_ids is None:
        sids = [r.session_id for r in reconnect_candidates(cfg) if r.waiting]
    else:
        sids = [valid_sid(i) for i in session_ids]
        unknown = [s for s in sids if not known_session(cfg, s)]
        if unknown:
            raise CrpmError(f"no such session: {', '.join(unknown)} (see crpm reconnect --list)")
    if sids:
        mark_reconnect(cfg, sids, dismissed=True)
    return sids


# --------------------------------------------------------------------------- CLI

def cmd_status(cfg: dict, _a) -> int:
    have = servers(cfg)
    if not have:
        print("no managed sessions running")
    for s in have:
        print(f"{s.tmux:40} {s.state:26} {s.capacity:8} {s.mode:9} {s.path}")
    try:
        cut = sum(r.waiting for r in reconnect_candidates(cfg))
    except Exception as e:  # only a hint: the status above is what was asked for
        print(f"\n(could not check for sessions to reconnect: {e})", file=sys.stderr)
        cut = 0
    if cut:
        print(f"\n{cut} session(s) were running when the machine restarted: crpm reconnect --all")
    return 0


def cmd_attach(cfg: dict, a) -> int:
    os.execvp("tmux", ["tmux", "-L", cfg["tmux_socket"], "attach", "-t", resolve(cfg, a.project)])


def cmd_restart(cfg: dict, a) -> int:
    print(restart_project(cfg, a.project))
    return 0


def cmd_reconnect(cfg: dict, a) -> int:
    if a.dismiss and (a.all or a.list or a.dry_run):
        raise CrpmError("--dismiss takes a session ID or nothing (every waiting session); "
                        "to see what it would dismiss, use --all --dry-run")
    if a.dry_run and not a.all:
        raise CrpmError("--dry-run only goes with --all (to see everything, use --list)")
    if a.session_id and (a.all or a.list):
        raise CrpmError("give a session ID or --all/--list, not both")
    if a.dismiss:
        sids = dismiss(cfg, [a.session_id] if a.session_id else None)
        print(f"dismissed {len(sids)} session(s)" if sids else "no waiting sessions to dismiss")
        return 0
    if a.list or a.all:
        found = reconnect_candidates(cfg)
        todo = [r for r in found if r.waiting] if a.all else found
        if not todo:
            print("no sessions are waiting to be reconnected after the last restart" if a.all
                  else "nothing to reconnect")
            if a.all and found:
                print(f"({len(found)} other stopped or failed session(s): crpm reconnect --list)")
            return 0
        if a.list or a.dry_run:
            row = "{:36} {:10} {:16} {:28} {}"
            print(row.format("SESSION ID", "KIND", "STOPPED", "PROJECT", "NAME"))
            for r in todo:
                when = "at restart" if r.interrupted else ago(r.last_active)
                print(row.format(r.session_id, r.kind, when, (r.project or "-")[:28],
                                 r.name or Path(r.worktree).name))
                if r.failed:
                    print(f"  └ last reconnect failed: {r.failed.splitlines()[0]}")
            if a.list and any(r.waiting for r in todo):
                print("\nbring back the ones stopped at restart: crpm reconnect --all"
                      "\nor stop listing them:                   crpm reconnect --dismiss")
            return 0
        print(f"reconnecting {len(todo)} session(s)…", flush=True)
        failed = 0
        for x in reconnect_all(cfg, todo):
            label = f"{x['project'] or Path(x['worktree']).parent}: {x['name'] or Path(x['worktree']).name}"
            if x["connected"]:
                print(f"  ok      {label}\n          {x['url']}")
            elif x["already"]:
                print(f"  running {label}: {x['message']}")
            elif x["ok"]:
                print(f"  started {label} (not on claude.ai yet; it may be waiting on a prompt)\n"
                      f"          {x['message'].splitlines()[-1].strip()}")
            else:
                failed += 1
                print(f"  FAILED  {label}: {x['message']}")
        return 1 if failed else 0
    if a.session_id:
        print(reconnect(cfg, a.session_id))
        return 0
    found = bridge_worktree(Path.cwd())
    if found:
        print(reconnect(cfg, found[1], found[0]))
        return 0
    here = sessions_here(reconnect_candidates(cfg), Path.cwd())
    if len(here) == 1:
        print(reconnect(cfg, here[0].session_id))
        return 0
    raise CrpmError("pass a session ID (see crpm reconnect --list), --all, or run this from the folder "
                    "of the session to bring back" + (f" ({len(here)} stopped sessions ran here)" if here else ""))


def sessions_here(found: list[Reconnectable], cwd: Path) -> list[Reconnectable]:
    """The sessions that ran in `cwd`, or else in the root of the git checkout or worktree `cwd` is in.
    Never a folder further up: a session that ran in ~ isn't one that ran in ~/notes."""
    cwd = cwd.resolve()
    ran = [(Path(r.worktree).resolve(), r) for r in found]
    here = [r for p, r in ran if p == cwd]
    if here:
        return here
    try:
        top = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        top = ""
    return [r for p, r in ran if top and p == Path(top).resolve()]


def ago(t: float) -> str:
    d = max(0, time.time() - t)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= n:
            return f"{int(d // n)}{unit} ago"
    return "just now"


def cmd_restart_session(cfg: dict, a) -> int:
    sessions = live_sessions()
    if a.ids:
        wanted = {short_id(i) for i in a.ids}
        chosen = [s for s in sessions if short_id(s.session_id) in wanted]
        missing = wanted - {short_id(s.session_id) for s in chosen}
        for m in sorted(missing):
            print(f"crpm restart-session: no running session session_{m} on this machine", file=sys.stderr)
        if missing and not chosen:
            return 1
    elif a.project:
        root = (cfg["projects_dir"] / a.project).resolve()
        chosen = [s for s in sessions if s.cwd == root or root in s.cwd.parents]
    else:
        here = Path.cwd()
        chosen = [s for s in sessions if s.cwd == here or s.cwd in here.parents]
    if not chosen:
        raise CrpmError("no running Remote Control sessions match "
                        "(pass a session ID, --project NAME, or run it from a session's folder)")
    if len(chosen) > 1 and not (a.ids or a.project or a.all):
        print("Several sessions run in this folder; pass their IDs or --all:")
        for s in chosen:
            print(f"  {s.session_id}  {s.kind:10} {s.status}")
        return 1

    rc = 0
    for s in chosen:
        label = f"{s.session_id} ({s.kind}, {s.status}, {s.cwd})"
        if s.status != "idle" and not a.force:
            print(f"skip {label}: not idle. Wait for it to finish, or answer its question, or pass --force.")
            continue
        if a.dry_run:
            print(f"would restart {label}")
            continue
        if is_ancestor(s.pid) and not a.detached:
            # This command runs inside that session: finish from outside it, or we die with it.
            argv = [sys.executable, os.path.realpath(__file__), "restart-session", s.session_id,
                    "--force", "--detached"]
            log_path = Path(cfg["log_dir"]).expanduser() / "restart-session.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a") as f:
                subprocess.Popen(argv, start_new_session=True, stdin=subprocess.DEVNULL, stdout=f, stderr=f)
            print(f"restarting {label} from the background, since this command runs inside it "
                  f"(log: {log_path})")
            continue
        print(f"restarting {label}")
        try:
            print("  " + restart_session(cfg, s))
        except CrpmError as e:
            print(f"  {e}", file=sys.stderr)
            rc = 1
    return rc


def project_from_cwd(cfg: dict) -> Path | None:
    here, root = Path.cwd(), cfg["projects_dir"]
    if here == root or root not in here.parents:
        return None
    return root / here.relative_to(root).parts[0]


def cmd_sessions(cfg: dict, a) -> int:
    if a.project:
        project = a.project.rstrip("/").rsplit("/", 1)[-1]
        if not (cfg["projects_dir"] / project).is_dir():
            raise CrpmError(f"no project folder {cfg['projects_dir'] / project}")
    else:
        here = project_from_cwd(cfg)
        project = here.name if here else None  # outside any project: list them all
    found = project_sessions(cfg, project, include_local=not a.remote)
    if a.json:
        print(json.dumps(found, indent=2))
        return 0
    if a.ids:
        print("\n".join(i["session_id"] for i in found if i["session_id"]))
        return 0
    if not found:
        print(f"no running sessions{' in ' + project if project else ''}")
        return 0
    def clip(text: str, n: int) -> str:
        return text if len(text) <= n else text[:n - 1] + "…"
    row = "  {:36} {:6} {:10} {:30} {}"
    print(row.format("SESSION ID", "STATUS", "KIND", "NAME", "WHERE"))
    last = object()
    for i in found:
        if i["project"] != last:
            last = i["project"]
            print(last or "(outside projects_dir)")
        where = f"worktree {i['worktree']}" if i["worktree"] else \
            (i["folder"] if i["folder"] != "." else "project folder")
        sid = i["session_id"] or i["conversation"]
        print(row.format(sid, i["status"] if i["remote"] else "local", i["kind"], clip(i["name"] or "-", 30), where))
    if any(not i["remote"] for i in found):
        print("\nlocal: running here but not on Remote Control, so the app can't reach it.\n"
              "  The ID is its conversation (claude --resume <id>). The dashboard's Connect button puts it back on.")
    return 0


def cmd_new_session(cfg: dict, a) -> int:
    if a.project and not a.prompt and "/" not in a.project and project_from_cwd(cfg) \
            and not (cfg["projects_dir"] / a.project).is_dir():
        a.project, a.prompt = None, a.project  # `crpm new-session "message"` from inside a project
    if a.project:
        project = Path(a.project).expanduser() if "/" in a.project else cfg["projects_dir"] / a.project
    else:
        project = project_from_cwd(cfg)
        if project is None:
            raise CrpmError("name a project, or run this from inside one")
    print(new_session(cfg, project, a.prompt, a.name, a.here).message)
    return 0


def cmd_end_session(cfg: dict, a) -> int:
    if not (a.ids or a.project or a.local_only or a.idle_for):
        raise CrpmError("say which sessions: session/conversation IDs, --project, --local-only and/or --idle-for")
    chosen = live_sessions(include_local=True)
    missing = 0   # IDs that matched nothing: the exit status must say so, even if the rest succeed
    if a.ids:
        found = []
        for key in a.ids:
            try:
                found.append(find_session(key, chosen))
            except CrpmError as e:
                print(f"crpm end-session: {e}", file=sys.stderr)
                missing += 1
        chosen = list({s.pid: s for s in found}.values())
    if a.project:
        chosen = [s for s in chosen if session_project(cfg, s) == a.project]
    if a.local_only:
        chosen = [s for s in chosen if not s.session_id]
    if a.idle_for:
        cutoff = time.time() - parse_age(a.idle_for)
        chosen = [s for s in chosen if s.updated and s.updated <= cutoff]
    if not chosen:
        raise CrpmError("no running sessions match")

    kids = children_map()
    checks = sorted((end_check(cfg, s, kids) for s in chosen), key=lambda i: i["last_active"])
    row = "  {:36} {:6} {:9} {:5} {:11} {}"
    print(row.format("SESSION / CONVERSATION ID", "STATUS", "ACTIVE", "JOBS", "UNCOMMITTED", "NAME (PROJECT)"))
    for c in checks:
        dirty = "?" if c["dirty"] is None else str(c["dirty"])
        print(row.format(c["key"], c["status"], fmt_age(c["last_active"]), str(len(c["job_commands"])), dirty,
                         f"{c['name'] or '-'} ({c['project'] or c['folder']})"))
        for j in c["job_commands"]:
            print(f"      job: {j if len(j) < 100 else j[:99] + '…'}")
    go = [c for c in checks if not c["blocked"] or (a.force and not c["self"])]
    for c in checks:
        if c not in go:
            print(f"skip {c['key']}: {c['blocked']}" + ("" if c["self"] else " (--force ends it anyway)"))
    if a.dry_run or not go:
        print(f"would end {len(go)} session(s)" if a.dry_run else "nothing to end")
        return int(bool(missing)) if a.dry_run else 1
    if not a.yes:
        if not sys.stdin.isatty():
            raise CrpmError("not asking without a terminal: pass -y to confirm")
        answer = input(f"End {len(go)} session(s)? Transcripts and worktrees are kept. [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("nothing ended")
            return 1
    rc = int(bool(missing))
    for r in end_sessions(cfg, [c["handle"] for c in go], force=a.force):
        print(r["message"], file=sys.stdout if r["ok"] else sys.stderr)
        rc |= not r["ok"]
    return rc


def cmd_stop_all(cfg: dict, _a) -> int:
    m = Manager(cfg)
    for name in m.tmux.sessions(cfg["session_prefix"]):
        m.stop(name)
    return 0


# --------------------------------------------------------------------------- web dashboard
# Auth is per user from the start: the tokens file maps each token (stored hashed) to a user, every
# API call runs as that User and is logged with its name. One line in the file today; more users,
# or an identity from `tailscale serve` headers, can be added without changing the API.

WEB_TOKENS = CONFIG_PATH.parent / "web-tokens"   # lines: "<user> <sha256 of token>"
WEB_PAGE = Path(os.path.realpath(__file__)).with_name("crpm_web.html")
WEB_MAX_BODY = 64 * 1024
USER_NAME = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")


@dataclass(frozen=True)
class User:
    name: str


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def load_tokens() -> dict[str, User]:
    """{sha256(token): User}. Read per request, so `crpm web-token` applies without a restart."""
    out = {}
    try:
        text = WEB_TOKENS.read_text()
    except FileNotFoundError:
        return out
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and not line.startswith("#"):
            out[parts[1]] = User(parts[0])
    return out


def write_tokens(lines: list[str]) -> None:
    WEB_TOKENS.parent.mkdir(parents=True, exist_ok=True)
    tmp = WEB_TOKENS.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("".join(l + "\n" for l in lines))
    os.replace(tmp, WEB_TOKENS)


def set_token(user: str, revoke: bool = False) -> str:
    """Give `user` a new token (replacing any old one), or just remove theirs. Returns the token."""
    if not USER_NAME.match(user):
        raise CrpmError(f"invalid user name {user!r}")
    try:
        lines = WEB_TOKENS.read_text().splitlines()
    except FileNotFoundError:
        lines = ["# crpm web dashboard logins: <user> <sha256 of token>. Manage with `crpm web-token`."]
    lines = [l for l in lines if l.split()[:1] != [user]]
    token = "" if revoke else secrets.token_urlsafe(32)
    if token:
        lines.append(f"{user} {token_hash(token)}")
    write_tokens(lines)
    return token


def parse_listen(listen: str) -> tuple[str, int]:
    host, _, port = listen.rpartition(":")
    return host.strip("[]") or "127.0.0.1", int(port)


def web_project(cfg: dict, name: str) -> str:
    """A project the API may act on: a folder in projects_dir, or a running server. Names only, never paths."""
    if name in {p.name for p in project_dirs(cfg)} | {s.project for s in servers(cfg)}:
        return name
    raise CrpmError(f"no project {name!r}")


def api_status(cfg: dict, user: User, _body: dict) -> dict:
    by_name = {s.project: s for s in servers(cfg)}
    projects: dict[str, dict] = {}
    for p in project_dirs(cfg):
        projects[p.name] = {"name": p.name, "path": str(p), "git": (p / ".git").exists(),
                            "server": None, "sessions": [], "reconnectable": []}
    for name, s in by_name.items():
        projects.setdefault(name, {"name": name, "path": s.path, "git": s.mode == "worktree",
                                   "sessions": [], "reconnectable": []})["server"] = asdict(s)
    for p in projects.values():
        # new-session needs a commit for a worktree; a server in worktree mode implies one
        p["has_commit"] = p["git"] and ((p["server"] or {}).get("mode") == "worktree"
                                        or git_has_commit(Path(p["path"])))
    other = []
    for i in project_sessions(cfg):
        (projects[i["project"]]["sessions"] if i["project"] in projects else other).append(i)
    other_reconnectable = []
    try:
        candidates = reconnect_candidates(cfg)
    except Exception:  # don't take the whole dashboard down with it
        log.exception("could not list sessions to reconnect")
        candidates = []
    for r in candidates:
        item = {**asdict(r), "waiting": r.waiting}
        (projects[r.project]["reconnectable"] if r.project in projects else other_reconnectable).append(item)
    every = [r for p in projects.values() for r in p["reconnectable"]] + other_reconnectable
    cleanup = sum(1 for p in projects.values() for i in p["sessions"] if cleanup_eligible(i)) + \
        sum(1 for i in other if cleanup_eligible(i))
    return {"user": user.name, "host": socket.gethostname(), "time": time.time(), "cleanup": cleanup,
            "projects": list(projects.values()), "other_sessions": other,
            "other_reconnectable": other_reconnectable, "interrupted": sum(r["waiting"] for r in every)}


def api_sessions(cfg: dict, _user: User, _body: dict, project: str) -> dict:
    name = web_project(cfg, project)
    return {"project": name, "sessions": project_sessions(cfg, name)}


def api_end_check(cfg: dict, _user: User, _body: dict, key: str) -> dict:
    return end_check(cfg, find_session(key))


def api_end_session(cfg: dict, _user: User, body: dict, key: str) -> dict:
    return {"message": end_session(cfg, find_session(key), force=bool(body.get("force")))}


def api_cleanup(cfg: dict, _user: User, _body: dict) -> dict:
    return {"sessions": cleanup_candidates(cfg)}


END_MAX_KEYS = 200


def api_end_sessions(cfg: dict, _user: User, body: dict) -> dict:
    """Clean up's bulk end: never forced, and only sessions still off Remote Control, so anything
    busy, running jobs, or reconnected since the list was shown is skipped and reported."""
    keys = body.get("keys")
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys) or not keys:
        raise CrpmError("keys must be a non-empty list of session IDs")
    if len(keys) > END_MAX_KEYS:
        raise CrpmError(f"at most {END_MAX_KEYS} sessions per request ({len(keys)} given)")
    return {"results": end_sessions(cfg, keys, offline_only=True)}


def api_screen(cfg: dict, _user: User, _body: dict, project: str) -> dict:
    return project_screen(cfg, web_project(cfg, project))


def api_restart_project(cfg: dict, _user: User, _body: dict, project: str) -> dict:
    return {"message": restart_project(cfg, web_project(cfg, project))}


def api_trust(cfg: dict, _user: User, _body: dict, project: str) -> dict:
    return {"message": trust_project(cfg, web_project(cfg, project))}


def api_new_session(cfg: dict, _user: User, body: dict) -> dict:
    project = cfg["projects_dir"] / web_project(cfg, str(body.get("project") or ""))
    name = str(body.get("name") or "").strip() or None
    prompt = str(body.get("prompt") or "").strip() or None
    return asdict(new_session(cfg, project, prompt, name, bool(body.get("here"))))


def api_restart_session(cfg: dict, _user: User, body: dict, key: str) -> dict:
    s = find_session(key)
    if s.status != "idle" and not body.get("force"):
        raise CrpmError(f"{s.name or s.key} is {s.status}; wait for it to finish, or force the restart")
    if is_ancestor(s.pid):
        raise CrpmError("this dashboard runs inside that session; restart it from the CLI")
    return {"message": restart_session(cfg, s)}


def api_reconnect(cfg: dict, _user: User, _body: dict, session_id: str) -> dict:
    return {"message": reconnect(cfg, session_id)}


def api_reconnect_all(cfg: dict, _user: User, _body: dict) -> dict:
    results = reconnect_all(cfg)
    if not results:
        raise CrpmError("no sessions are waiting to be reconnected")
    up = sum(x["connected"] or x["already"] for x in results)
    bad = [f"{x['name'] or x['session_id']}: {x['message']}" for x in results if not x["ok"]]
    msg = f"reconnected {up} of {len(results)} session(s)" + ("".join("\n" + b for b in bad))
    return {"message": msg, "results": results}


def api_dismiss(cfg: dict, _user: User, body: dict) -> dict:
    """Stop offering a session (body.session_id), or every waiting one, for reconnecting."""
    sid = str(body.get("session_id") or "").strip()
    sids = dismiss(cfg, [sid] if sid else None)
    return {"message": f"dismissed {len(sids)} session(s)"}


WEB_ROUTES = [
    ("GET", r"/api/status", api_status),
    ("GET", r"/api/projects/([^/]+)/sessions", api_sessions),
    ("GET", r"/api/projects/([^/]+)/screen", api_screen),
    ("POST", r"/api/projects/([^/]+)/restart", api_restart_project),
    ("POST", r"/api/projects/([^/]+)/trust", api_trust),
    ("POST", r"/api/sessions", api_new_session),
    ("POST", r"/api/sessions/([^/]+)/restart", api_restart_session),
    ("POST", r"/api/sessions/([^/]+)/reconnect", api_reconnect),
    ("GET", r"/api/sessions/([^/]+)/end", api_end_check),
    ("POST", r"/api/sessions/([^/]+)/end", api_end_session),
    ("GET", r"/api/cleanup", api_cleanup),
    ("POST", r"/api/sessions/end", api_end_sessions),
    ("POST", r"/api/reconnect-all", api_reconnect_all),
    ("POST", r"/api/reconnect-dismiss", api_dismiss),
]

PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                               "connect-src 'self'; img-src data:; manifest-src 'self'; base-uri 'none'; "
                               "form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def make_handler(cfg: dict):
    class Handler(BaseHTTPRequestHandler):
        server_version = "crpm"

        def log_message(self, fmt, *args):  # never log headers (the token is in one)
            log.debug("web %s " + fmt, self.address_string(), *args)

        def send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            for k, v in PAGE_HEADERS.items():
                self.send_header(k, v)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, code: int, data: dict) -> None:
            self.send(code, json.dumps(data).encode(), "application/json")

        def user(self) -> User | None:
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return None
            return load_tokens().get(token_hash(auth[7:].strip()))

        def handle_request(self, method: str) -> None:
            path = urlsplit(self.path).path
            if method == "GET" and path in ("/", "/index.html"):
                try:
                    return self.send(200, WEB_PAGE.read_bytes(), "text/html; charset=utf-8")
                except OSError:
                    return self.send(500, b"crpm_web.html is missing", "text/plain")
            for m, pattern, fn in WEB_ROUTES:
                match = re.fullmatch(pattern, path)
                if m == method and match:
                    break
            else:
                return self.send_json(404, {"error": "not found"})
            user = self.user()
            if not user:
                return self.send_json(401, {"error": "not logged in"})
            body: dict = {}
            if method == "POST":
                origin = self.headers.get("Origin")
                if origin and urlsplit(origin).netloc != self.headers.get("Host"):
                    return self.send_json(403, {"error": "cross-origin request"})
                n = int(self.headers.get("Content-Length") or 0)
                if n > WEB_MAX_BODY:
                    return self.send_json(413, {"error": "request too large"})
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                    assert isinstance(body, dict)
                except (ValueError, AssertionError):
                    return self.send_json(400, {"error": "body must be a JSON object"})
                log.info("web %s: %s %s %s", user.name, method, path,
                         json.dumps({k: v for k, v in body.items() if k != "prompt"}))
            try:
                self.send_json(200, fn(cfg, user, body, *(unquote(g) for g in match.groups())))
            except CrpmError as e:
                if method == "POST":
                    log.info("web %s: %s %s failed: %s", user.name, method, path, e)
                self.send_json(400, {"error": str(e), **({"code": e.code} if getattr(e, "code", "") else {})})
            except Exception as e:
                log.exception("web %s %s failed", method, path)
                self.send_json(500, {"error": f"internal error: {e}"})

        def do_GET(self):
            self.handle_request("GET")

        def do_POST(self):
            self.handle_request("POST")

    return Handler


def cmd_web(cfg: dict, a) -> int:
    host, port = parse_listen(a.listen or cfg["web_listen"])
    if not load_tokens():
        raise CrpmError("no logins yet: run `crpm web-token` to create one")
    if host not in ("127.0.0.1", "::1", "localhost"):
        log.warning("listening on %s: anyone who can reach it and has a token can run Claude here. "
                    "Prefer 127.0.0.1 plus `tailscale serve` or an SSH tunnel.", host)
    ThreadingHTTPServer.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
    httpd = ThreadingHTTPServer((host, port), make_handler(cfg))
    httpd.daemon_threads = True
    def on_term(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_term)
    log.info("web dashboard on http://%s:%d/", host, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("web dashboard stopping")
    return 0


def cmd_web_token(cfg: dict, a) -> int:
    user = a.user or getpass.getuser()
    token = set_token(user, revoke=a.revoke)
    if a.revoke:
        print(f"removed {user}'s login")
        return 0
    host, port = parse_listen(cfg["web_listen"])
    print(f"login for {user} (replaces any earlier one; shown only now):\n"
          f"  http://{'localhost' if host in ('127.0.0.1', '::1') else host}:{port}/#token={token}\n"
          f"Through `tailscale serve`, open https://<this machine>.<tailnet>.ts.net/#token={token}\n"
          f"Or paste the token on the login page: {token}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="crpm", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("daemon")
    sub.add_parser("status")
    sub.add_parser("stop-all")
    rc = sub.add_parser("reconnect", help="bring stopped sessions back on Remote Control (e.g. after a reboot)")
    rc.add_argument("session_id", nargs="?", metavar="SESSION_ID",
                    help="session_..., cse_..., or the bare ID (default: the session that ran in this folder)")
    rc.add_argument("--all", action="store_true", help="every session that was running at the last restart")
    rc.add_argument("--list", action="store_true", help="list sessions that can be reconnected")
    rc.add_argument("--dry-run", action="store_true", help="with --all: only show what would be reconnected")
    rc.add_argument("--dismiss", action="store_true",
                    help="stop offering this session (default: every waiting one) for reconnecting")
    rs = sub.add_parser("restart-session", help="restart idle sessions so they load new config")
    rs.add_argument("ids", nargs="*", metavar="SESSION_ID",
                    help="session_..., cse_..., or the bare ID (default: sessions in the current folder)")
    rs.add_argument("--project", help="every running session in this project")
    rs.add_argument("--all", action="store_true", help="every session in the current folder")
    rs.add_argument("--force", action="store_true", help="also restart sessions that are not idle")
    rs.add_argument("--dry-run", action="store_true", help="only show what would be restarted")
    rs.add_argument("--detached", action="store_true", help=argparse.SUPPRESS)
    ss = sub.add_parser("sessions", help="list running sessions and their session IDs")
    ss.add_argument("project", nargs="?", help="project folder name (default: the project you're in, else all)")
    ss.add_argument("--ids", action="store_true", help="print only session IDs, one per line")
    ss.add_argument("--json", action="store_true", help="print full details as JSON")
    ss.add_argument("--remote", action="store_true", help="only sessions on Remote Control")
    es = sub.add_parser("end-session", help="stop sessions you're done with; transcripts and worktrees are kept")
    es.add_argument("ids", nargs="*", metavar="ID", help="session ID (session_..., cse_..., bare) or conversation ID")
    es.add_argument("--project", help="sessions in this project")
    es.add_argument("--local-only", action="store_true", help="only sessions not on Remote Control "
                                                                "(e.g. archived in the app)")
    es.add_argument("--idle-for", metavar="AGE", help="only sessions with no activity for AGE (90m, 12h, 3d)")
    es.add_argument("--force", action="store_true", help="also end sessions that are busy or running jobs")
    es.add_argument("--dry-run", action="store_true", help="only show what would be ended")
    es.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    ns = sub.add_parser("new-session", help="start a new Remote Control session in a project")
    ns.add_argument("project", nargs="?", help="project folder name or path (default: the project you're in)")
    ns.add_argument("prompt", nargs="?", help="first message for the session")
    ns.add_argument("-n", "--name", help="session name in the app, also used for the worktree "
                                         "(default: <project>-<date>-<time>)")
    ns.add_argument("--here", action="store_true", help="work in the project folder, not a new worktree")
    for n in ("attach", "restart"):
        sp = sub.add_parser(n)
        sp.add_argument("project")
    wb = sub.add_parser("web", help="serve the web dashboard")
    wb.add_argument("--listen", help="host:port (default: web_listen in the config, 127.0.0.1:8765)")
    wt = sub.add_parser("web-token", help="create or replace a web dashboard login")
    wt.add_argument("user", nargs="?", help="user name (default: your login name)")
    wt.add_argument("--revoke", action="store_true", help="remove the user's login instead")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(levelname)s %(message)s" if os.environ.get("INVOCATION_ID")
                        else "%(asctime)s %(levelname)s %(message)s")
    cfg = load_config()
    if a.cmd == "daemon":
        Manager(cfg).run()
        return 0
    try:
        return {"status": cmd_status, "attach": cmd_attach, "restart": cmd_restart,
                "reconnect": cmd_reconnect, "restart-session": cmd_restart_session,
                "sessions": cmd_sessions, "end-session": cmd_end_session, "new-session": cmd_new_session, "stop-all": cmd_stop_all,
                "web": cmd_web, "web-token": cmd_web_token}[a.cmd](cfg, a)
    except CrpmError as e:
        print(f"crpm {a.cmd}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
