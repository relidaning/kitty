"""Resume only identified local Codex conversations in Kitty logout snapshots."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import time

DEBUG = "/data/open-apps/codex/codex-rs/target/debug/codex"
UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
# The Codex TUI shortens title components to 29 characters plus an ellipsis.
TITLE = re.compile(r" \| (" + UUID + r"|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{5}\.\.\.)(?= ●$|$)")
FLAG = "kitty-unserialize-data="
HELPER = str(Path(__file__).resolve())


SWITCHES = {
    "--yolo", "--dangerously-bypass-approvals-and-sandbox",
    "--approve-for-me", "--search", "--no-alt-screen", "--oss",
}
VALUE_OPTIONS = {
    "-m": "--model", "-p": "--profile", "-s": "--sandbox",
    "-a": "--ask-for-approval", "--local-provider": "--local-provider",
}
VALUE_OPTIONS.update({name: name for name in tuple(VALUE_OPTIONS.values())})


def resume_options(args):
    # Only retain known TUI options. Skip config overrides, paths and prompts.
    options = []
    tokens = iter(args)
    for token in tokens:
        if token == "--":
            break
        if token in SWITCHES:
            options.append(token)
            continue
        if token in ("--last", "--all", "--include-non-interactive", "--strict-config", "--no-daemon"):
            continue
        key, sep, value = token.partition("=")
        if key[:2] in VALUE_OPTIONS and len(key) > 2:
            key, sep, value = token[:2], "=", token[2:]
        if key in VALUE_OPTIONS:
            if not sep:
                value = next(tokens, "")
            if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./:+-]*", value):
                options.append(VALUE_OPTIONS[key] + "=" + value)
        elif key in ("-c", "--config", "--enable", "--disable", "-C", "--cd", "--add-dir", "-i", "--image"):
            if not sep:
                next(tokens, None)
        elif token.startswith("-"):
            break  # Unknown option may consume the following argument.
    return options


def identify(home, prefix, title, argv):
    # Require an unambiguous match in this account. Older clients launched
    # before the title setting changed may have a unique named thread.
    if not prefix:
        # A running TUI may predate the new title format. Require both the
        # exact thread name and its active Codex writer lock in that case.
        ids = set()
        label = re.sub(r"^(?:\[.\]|[⠀-⣿]) ", "", title).split(" | ")[0]
        for line in (home / "session_index.jsonl").read_text().splitlines():
            entry = json.loads(line)
            name = entry.get("thread_name")
            if name == label and re.fullmatch(UUID, entry["id"]):
                ids.add(entry["id"])
        ids = {tid for tid in ids if (home / "thread-writer-locks" / (tid + ".lock")).is_file()}
        if len(ids) != 1:
            return None
        prefix = ids.pop()
    uri = (home / "state_5.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db:
        rows = db.execute("SELECT id, cwd FROM threads WHERE archived=0 AND id LIKE ? LIMIT 2", (prefix + "%",)).fetchall()
    if len(rows) != 1 or not re.fullmatch(UUID, rows[0][0]):
        return None
    thread, cwd = rows[0]
    if not cwd or not Path(cwd).is_absolute() or not Path(cwd).is_dir():
        return None
    return [thread, cwd, str(home), "debug" if argv[0] == DEBUG else "normal", *resume_options(argv[1:])]


def writer_thread(proc, home):
    # A TUI without a title (or with a truncated title) can still own a
    # unique thread. Never choose among multiple writers by recency.
    directory = (home / "thread-writer-locks").resolve()
    ids = set()
    for fd in (proc / "fd").iterdir():
        try:
            target = fd.readlink()
        except OSError:
            continue
        if target.parent == directory and target.suffix == ".lock" and re.fullmatch(UUID, target.stem):
            ids.add(target.stem)
    return ids.pop() if len(ids) == 1 else ""


def conversation(window):
    for process in window.child.foreground_processes:
        args = process["cmdline"]
        if not args or Path(args[0]).name != "codex" or any(a.split("=")[0] == "--remote" for a in args):
            continue
        if args[1:2] in (["app-server"], ["exec"], ["review"]):
            continue
        proc = Path("/proc") / str(process["pid"])
        if (proc / "exe").resolve().name != "codex":
            continue
        env = (proc / "environ").read_bytes().split(b"\0")
        home = next((Path(os.fsdecode(v[11:])) for v in env if v.startswith(b"CODEX_HOME=")), Path.home() / ".codex")
        prefix = getattr(window, "codex_id_prefix", "") or ""
        # Older Kitty windows may not yet have the title-change watcher.
        match = TITLE.search(window.child_title)
        if match:
            prefix = match[1].rstrip(".")
        if not prefix:
            prefix = writer_thread(proc, home)
        saved = identify(home, prefix, window.child_title, args)
        if saved and (prefix or Path(saved[1]).resolve() == (proc / "cwd").resolve()):
            return saved


def placement():
    # A process with several native windows has no unique PID-to-window match.
    clients = json.loads(subprocess.check_output(["hyprctl", "-j", "clients"], timeout=.2))
    own = [c for c in clients if c["pid"] == os.getpid() and c["class"] == "kitty"]
    if len(own) == 1 and own[0]["workspace"]["id"] > 0:
        group = own[0]["grouped"]
        return [str(own[0]["workspace"]["id"]), group[0] if len(group) > 1 else "-"]
    return ["0", "-"]


def rewrite(text, conversations, location):
    lines = []
    for line in text.splitlines():
        if line.startswith("launch "):
            args = shlex.split(line)
            if len(args) > 1 and args[1].startswith(FLAG):
                meta = json.loads(args[1][len(FLAG):])
                saved = conversations.get(meta["id"])
                # Keep window IDs and layout. Never persist arbitrary commands,
                # environment overrides, passwords or startup keystrokes.
                launch = ["launch", FLAG + json.dumps({"id": meta["id"]})]
                for arg in args[2:]:
                    if not arg.startswith("--") or arg == "--":
                        break
                    if arg.startswith(("--cwd=", "--title=", "--location=", "--type=")):
                        launch.append(arg)
                if saved:
                    launch.extend(["/usr/bin/python3", HELPER, *saved[:4], *location, *saved[4:]])
                line = shlex.join(launch)
            else:
                raise ValueError("Unexpected Kitty launch format")
        lines.append(line)
    return "\n".join(lines) + "\n"


def active_threads(boss):
    conversations = {}
    for window in boss.all_windows:
        try:
            saved = conversation(window)
            if saved:
                conversations[window.id] = saved
        except (OSError, ValueError, sqlite3.Error) as error:
            print("Codex restore skipped:", error, file=sys.stderr)
    return conversations


def resume(thread, cwd, home, build, workspace, group, *options):
    if list(options) != resume_options(options):
        raise ValueError("Invalid Codex resume options")
    if not re.fullmatch(UUID, thread):
        raise ValueError("Invalid Codex session ID")
    # Grouped restores place all windows together after checking the threads.
    managed = os.environ.pop("KITTY_RESTORE_GROUP_PLACEMENT", "") == "1"
    if not managed and os.getenv("KITTY_PID") and int(workspace) > 0 and re.fullmatch(r"0x[0-9a-f]+|-", group):
        pid = int(os.environ["KITTY_PID"])
        # Wait for the normal window.open workspace rule to finish.
        time.sleep(.25)
        try:
            expr = f'require("hypr.restore-group").place({pid},{int(workspace)},"{group}")'
            subprocess.run(["hyprctl", "eval", expr], timeout=1, stdout=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            pass
    binary = DEBUG if build == "debug" and Path(DEBUG).is_file() else "codex"
    os.chdir(cwd)
    os.execvpe(binary, [binary, "resume", *options, thread], dict(os.environ, CODEX_HOME=home))


if __name__ == "__main__":
    resume(*sys.argv[1:])
