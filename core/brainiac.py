"""
SSH connectivity test from the app server to the Brainiac cron host.
Read-only: runs a few informational commands and changes nothing.
The password is used for this one login only and is never stored.
"""
import time
import shlex
import socket
import logging

from config.constants import BRAINIAC_HOST, BRAINIAC_PORT

log = logging.getLogger("SASBackend")

# Informational only -- nothing here modifies the account or crontab
_TEST_COMMANDS = [
    ("Host", "hostname -f"),
    ("Server time", "date"),
    ("Logged in as", "id -un"),
    ("Cron package", "rpm -q cronie 2>/dev/null || echo unknown"),
    ("Crontab lines", "crontab -l 2>/dev/null | wc -l"),
    ("SAS launcher", "ls -l /lrlhps/apps/sas/sas 2>&1"),
    ("Mail command", "command -v mailx || command -v mail || echo none"),
]

# Readiness checks for cron-based scheduling -- all read-only.
# `timeout` guards against hung network mounts.
_READINESS_COMMANDS = [
    ("Cron daemon", "systemctl is-active crond 2>/dev/null || "
                    "(pgrep -x crond >/dev/null && echo 'running (pgrep)' || echo 'NOT running')"),
    ("Cron access", "for f in /etc/cron.allow /etc/cron.deny; do "
                    "if [ -e $f ]; then echo \"$f exists; me listed: "
                    "$(grep -ixc \"$(id -un)\" $f 2>&1)\"; else echo \"$f not present\"; fi; done"),
    ("IST time zone", "ls /usr/share/zoneinfo/Asia/Kolkata 2>&1 && TZ=Asia/Kolkata date"),
    ("Shell / home", "echo \"shell=$SHELL home=$HOME\"; "
                     "test -w \"$HOME\" && echo 'home writable' || echo 'home NOT writable'"),
    ("Home disk", "timeout 5 df -hP \"$HOME\" 2>&1 | tail -1"),
    ("/lillyce mount", "timeout 5 df -hP /lillyce 2>&1 | tail -1; "
                       "timeout 5 ls -d /lillyce/qa 2>&1"),
    ("SAS launcher script", "cat /lrlhps/apps/sas/sas 2>&1"),
    ("SAS / Grid tools", "for c in sas sasgsub bsub qsub; do "
                         "printf '%s: ' $c; command -v $c || echo 'not on PATH'; done"),
    ("Current crontab", "crontab -l 2>&1"),
]


def _readiness_commands(sample_files):
    """Readiness checks plus a readability test for a few of the user's .sas files."""
    cmds = list(_READINESS_COMMANDS)
    for i, path in enumerate(sample_files[:3], 1):
        q = shlex.quote(path)
        cmds.append((f"Schedule file {i}",
                     f"echo {q}; timeout 5 test -r {q} && echo 'readable' || echo 'NOT readable / missing'"))
    return cmds


def _step(steps, name, ok, detail, started):
    steps.append({
        "step": name,
        "ok": ok,
        "detail": detail,
        "ms": int((time.monotonic() - started) * 1000),
    })
    return ok


def test_connection(username: str, password: str, host: str = BRAINIAC_HOST,
                    port: int = BRAINIAC_PORT, timeout: int = 10,
                    sample_files=None) -> dict:
    """Try DNS -> TCP -> SSH handshake -> login -> read-only commands
    -> cron readiness checks.

    sample_files: full Linux paths of some of the user's .sas files, checked
    for readability from Brainiac.
    Returns {"ok": bool, "steps": [...], "outputs": {label: text},
             "readiness": {label: text}}.
    Stops at the first failing step so the result shows exactly where it breaks.
    """
    import paramiko

    steps, outputs, readiness = [], {}, {}
    result = {"ok": False, "host": host, "steps": steps, "outputs": outputs,
              "readiness": readiness}

    # 1. DNS
    t = time.monotonic()
    try:
        addr = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0][4][0]
        _step(steps, "DNS lookup", True, f"{host} -> {addr}", t)
    except Exception as e:
        _step(steps, "DNS lookup", False, f"Cannot resolve {host}: {e}", t)
        return result

    # 2. TCP
    t = time.monotonic()
    try:
        sock = socket.create_connection((addr, port), timeout=timeout)
        _step(steps, "Network (TCP port 22)", True, f"Connected to {addr}:{port}", t)
    except Exception as e:
        _step(steps, "Network (TCP port 22)", False,
              f"Cannot reach {addr}:{port} ({e}). A firewall likely blocks Connect -> Brainiac.", t)
        return result

    transport = None
    try:
        # 3. SSH handshake
        t = time.monotonic()
        try:
            transport = paramiko.Transport(sock)
            transport.banner_timeout = timeout
            transport.start_client(timeout=timeout)
            key = transport.get_remote_server_key()
            _step(steps, "SSH handshake", True,
                  f"{key.get_name()} {key.fingerprint}", t)
        except Exception as e:
            _step(steps, "SSH handshake", False, f"{type(e).__name__}: {e}", t)
            return result

        # 4. Login -- Brainiac prompts "(user@host) Password:" (keyboard-interactive)
        t = time.monotonic()
        method = _login(transport, username, password)
        if not transport.is_authenticated():
            _step(steps, "Login", False, method, t)
            return result
        _step(steps, "Login", True, f"Authenticated as {username} via {method}", t)

        # 5. Read-only commands
        t = time.monotonic()
        for label, cmd in _TEST_COMMANDS:
            outputs[label] = _run(transport, cmd, timeout)
        _step(steps, "Run read-only commands", True, f"{len(_TEST_COMMANDS)} command(s) ran", t)

        # 6. Cron readiness checks (informational; never fail the test)
        t = time.monotonic()
        checks = _readiness_commands(sample_files or [])
        for label, cmd in checks:
            readiness[label] = _run(transport, cmd, timeout)
        _step(steps, "Cron readiness checks", True, f"{len(checks)} check(s) ran", t)
        result["ok"] = True
        return result
    finally:
        if transport:
            transport.close()
        else:
            sock.close()
        log.info(f"[BRAINIAC] Connection test for {username}@{host}: "
                 f"{'OK' if result['ok'] else 'FAILED at ' + steps[-1]['step']}")


def _login(transport, username, password) -> str:
    """Authenticate with password, falling back to keyboard-interactive.
    Returns the method used, or an error description."""
    import paramiko

    try:
        allowed = transport.auth_none(username)
    except paramiko.BadAuthenticationType as e:
        allowed = e.allowed_types
    except paramiko.AuthenticationException:
        allowed = ["password", "keyboard-interactive"]
    if transport.is_authenticated():
        return "none"

    errors = []
    if "keyboard-interactive" in allowed:
        def handler(title, instructions, prompts):
            # Answer every prompt with the password; anything else (e.g. MFA) will fail
            return [password for _ in prompts]
        try:
            transport.auth_interactive(username, handler)
            return "keyboard-interactive"
        except paramiko.AuthenticationException as e:
            errors.append(f"keyboard-interactive: {e}")
    if "password" in allowed:
        try:
            transport.auth_password(username, password)
            return "password"
        except paramiko.AuthenticationException as e:
            errors.append(f"password: {e}")

    if not errors:
        return f"Server offers no password login (allowed: {', '.join(allowed)})"
    return "Login rejected -- check the password, or the server needs MFA/Kerberos. " + "; ".join(errors)


def _run(transport, cmd, timeout) -> str:
    """Run one command on a fresh channel and return combined output."""
    chan = transport.open_session(timeout=timeout)
    try:
        chan.settimeout(timeout)
        chan.set_combine_stderr(True)
        chan.exec_command(cmd)
        chunks = []
        while True:
            data = chan.recv(65536)
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks).decode("utf-8", errors="replace").strip() or "(no output)"
    except Exception as e:
        return f"(error: {e})"
    finally:
        chan.close()
