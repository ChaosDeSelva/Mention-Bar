"""Locate and reveal the Herdr pane that owns a Claude draft."""
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path


class NavigationError(Exception):
    pass


def run(args, **kwargs):
    try:
        return subprocess.check_output(args, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       text=True, timeout=4, **kwargs)
    except (OSError, subprocess.SubprocessError):
        raise NavigationError("Could not reach the local Herdr session.") from None


def herdr_command(*args):
    binary = next((str(p) for p in (Path.home() / ".local/bin/herdr", Path("/opt/homebrew/bin/herdr"),
                                    Path("/usr/local/bin/herdr")) if os.access(p, os.X_OK)), None) or shutil.which("herdr")
    if not binary:
        raise NavigationError("Install Herdr to open this draft.")
    return [binary, *args]


def herdr(*args):
    data = json.loads(run(herdr_command(*args)))
    return data.get("result", data)


def sessions():
    return {s["name"]: s for s in herdr("session", "list", "--json")["sessions"] if s.get("running")}


def process_table():
    rows = {}
    for line in run(["/bin/ps", "-axo", "pid=,ppid=,tty=,comm="]).splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) == 4:
            rows[int(parts[0])] = (int(parts[1]), parts[2], parts[3])
    return rows


def session_id(pid):
    record = Path.home() / ".claude/sessions" / f"{pid}.json"
    try:
        data = json.loads(record.read_text())
        if data.get("pid") != pid:
            return None
        start = data.get("procStart")
        if start:
            # Claude stores the ps start time in UTC. Reject records left behind after PID reuse.
            actual = run(["/bin/ps", "-p", str(pid), "-o", "lstart="], env={**os.environ, "TZ": "UTC", "LC_ALL": "C"})
            if start.split() != actual.split():
                return None
        return str(uuid.UUID(data["sessionId"]))
    except (OSError, ValueError, KeyError, TypeError, NavigationError):
        return None


def pane_processes(session, pane):
    info = herdr("--session", session, "pane", "process-info", "--pane", pane)["process_info"]
    return [p["pid"] for p in info["foreground_processes"] if p.get("argv0", "").split("/")[-1] == "claude"
            or p["pid"] == info["foreground_process_group_id"]]


def destination(session, agent, sid):
    return {"session": session, "workspace": agent["workspace_id"], "tab": agent["tab_id"],
            "pane": agent["pane_id"], "terminal": agent["terminal_id"], "claude_session": sid}


def candidates(session, sid):
    agents = herdr("--session", session, "agent", "list")["agents"]
    return sorted((a for a in agents if a.get("agent") == "claude"),
                  key=lambda a: (a.get("agent_session") or {}).get("value") != sid)


def capture_for_pid(claude_pid):
    try:
        sid = session_id(claude_pid)
        if not sid:
            return None
        for session in sessions():
            for agent in candidates(session, sid):
                if claude_pid in pane_processes(session, agent["pane_id"]):
                    return destination(session, agent, sid)
    except (NavigationError, OSError, KeyError, TypeError, ValueError):
        pass
    return None


def capture_destination():
    try:
        rows = process_table()
        pid = os.getppid()
        while pid in rows and pid > 1:
            if session_id(pid):
                return capture_for_pid(pid)
            pid = rows[pid][0]
    except (NavigationError, OSError, ValueError):
        pass
    return None


def client_hosts(session, rows, sockets):
    # Darwin lsof names server sockets by path, and each client peer by the server socket's device address.
    records = []
    pid, device = None, None
    for line in sockets.splitlines():
        if line.startswith("p"):
            pid, device = int(line[1:]), None
        elif line.startswith("d"):
            device = line[1:]
        elif line.startswith("n"):
            records.append((pid, device, line[1:]))
    path = str(Path(session["session_dir"]) / "herdr-client.sock")
    addresses = {d for _, d, name in records if d and name == path}
    pids = {p for p, _, name in records if name.startswith("->") and name[2:] in addresses}
    hosts = set()
    for pid in pids:
        if pid not in rows or rows[pid][1] == "??":
            continue
        while pid in rows and pid > 1:
            parent, _, executable = rows[pid]
            marker = ".app/Contents/MacOS/"
            if executable.startswith("/") and marker in executable:
                hosts.add((pid, executable.split(marker, 1)[0] + ".app"))
                break
            pid = parent
    return hosts


def activate_terminal(session):
    try:
        rows = process_table()
        sockets = run(["/usr/sbin/lsof", "-nP", "-a", "-U", "-c", "herdr", "-Fpfdn"])
        hosts = client_hosts(session, rows, sockets)
        if len(hosts) == 1:
            host_pid, bundle = hosts.pop()
            # Reopening TopTerm makes its existing hidden drawer visible as well as activating the app.
            run(["/usr/bin/open", "-a", bundle])
            if Path(bundle).name == "TopTerm.app" and sum(
                    parent == host_pid and tty != "??" for parent, tty, _ in rows.values()) > 1:
                return "The draft tab is selected in Herdr. If TopTerm shows another shell, choose its Herdr terminal tab."
            return None
    except NavigationError:
        pass
    return "The draft tab is selected in Herdr. Bring its terminal window to the front."


def transcript_hint(session, pane, number):
    if type(number) is not int or number < 1:
        return None
    try:
        viewport = run(herdr_command("--session", session, "pane", "read", pane, "--source", "visible"))
        if re.search(rf"(?:#|/pull/|\bPR\s+|\bpull request\s+){number}\b", viewport, re.I):
            return None
    except NavigationError:
        pass
    return (f"To locate PR #{number} in Claude’s fullscreen transcript, press Control-O, "
            f"then /, type {number}, and press Return.")


def jump(target):
    if not isinstance(target, dict) or not all(isinstance(target.get(k), str) and target[k]
                                               for k in ("session", "workspace", "tab", "pane", "terminal", "claude_session")):
        raise NavigationError("This draft has no recorded Herdr conversation.")
    try:
        sid = str(uuid.UUID(target["claude_session"]))
    except ValueError:
        raise NavigationError("This draft has no recorded Claude session.") from None
    name = target["session"]
    live = sessions()
    if name not in live:
        raise NavigationError("The Herdr session for this draft is closed.")
    agents = candidates(name, sid)
    agents.sort(key=lambda a: a.get("terminal_id") != target["terminal"])
    matches = []
    for agent in agents:
        if any(session_id(pid) == sid for pid in pane_processes(name, agent["pane_id"])):
            matches.append(agent)
            if agent["terminal_id"] == target["terminal"]:
                break
    if not matches:
        raise NavigationError("The Claude conversation for this draft is no longer open in Herdr.")
    if len(matches) != 1:
        raise NavigationError("This Claude conversation is open in several Herdr panes. Select the one you resumed.")
    selected = matches[0]
    info = herdr("--session", name, "agent", "focus", selected["pane_id"])
    focused = info.get("agent") or info.get("pane")
    if focused and (focused.get("pane_id") != selected["pane_id"] or focused.get("terminal_id") != selected["terminal_id"]):
        raise NavigationError("The draft pane changed while it was opening.")
    if not any(session_id(pid) == sid for pid in pane_processes(name, selected["pane_id"])):
        raise NavigationError("The Claude session for this draft has closed.")
    note = " ".join(filter(None, [transcript_hint(name, selected["pane_id"], target.get("number")),
                                  activate_terminal(live[name])]))
    return {"ok": True, "message": note} if note else {"ok": True}


def main():
    try:
        if sys.argv[1:] != ["jump"]:
            raise NavigationError("Expected a draft destination.")
        result = jump(json.load(sys.stdin))
    except (NavigationError, ValueError, KeyError, TypeError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc) if isinstance(exc, NavigationError) else "Could not open this Herdr draft."}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
