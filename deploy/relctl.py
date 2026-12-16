"""Install, switch, commission and roll back one environment's releases on this host.

Root runs it as `/usr/bin/python3 -IB <kit>/relctl.py <action> --env staging ...` from a Run Command frame that already
holds the host lock on fd 9. Release code never runs as root: `build` runs in an unprivileged transient unit, and every
other action only moves files, renders units and calls systemd. Production adopts releases beside its legacy service,
whose files are never written here, and can return to it with `restore-legacy`. Prints one `RESULT <json>` line last.
"""

import argparse
import contextlib
import fcntl
import hashlib
import importlib
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

KIT = Path(__file__).resolve().parent
# What each environment serves. Paths derive from the name, so a release never supplies them.
ENVS: dict[str, dict[str, Any]] = {
    "production": {"host": "agents-mcp.aztec.foundation", "channel": "C0CQ5LPDJ5V", "send": False, "wake": False},
    "staging": {"host": "agents-mcp-staging.aztec.foundation", "channel": "C0CRSD5JM3J", "send": False, "wake": True},
}
# GitHub owner/name for links; private, so it reaches the host only as `setup --repo`, never from this repository.
REPO = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}"  # exactly what the service accepts as `repo`
LEGACY_UPSTREAM = "127.0.0.1:8765"
LEGACY = "aztec-agent-mcp"  # production's units before releases
PROBE = (f"https://{ENVS['production']['host']}/mcp", "POST", 401, 60)  # production answers anonymous calls 401
SLACK_ERRORS = {"invalid_auth", "not_authed", "account_inactive", "token_revoked", "ratelimited", "not_in_channel"}
REQUIRED, ALLOWED = {"channels:history", "chat:write"}, {"channels:history", "chat:write", "chat:write.customize"}
# The service's Slack count line as it writes it, over its five methods: status shows no other journal text.
SLACK_CALLS = r"slack-calls [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z( (?:auth\.test|chat\.(?:postMessage|update)"
SLACK_CALLS += r"|conversations\.(?:history|replies))=[0-9]{1,9}/[0-9]{1,9}/[0-9]{1,9}){1,5}"
MAIN_CADDYFILE = "{\n    admin off\n    auto_https disable_redirects\n}\nimport aztec-agent-mcp*.caddy\n"
DROPIN = "[Service]\nOOMScoreAdjust=-500\n"
INTERPRETER = "/usr/bin/python3.12"
OWNER = (0, 0)
BUILDS = ("systemctl", "list-units", "--state=active,activating,deactivating", "--no-legend", "amcp-build-*")
DENIED = "127.0.0.0/8 ::1/128 10.0.0.0/8 100.64.0.0/10 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 fc00::/7 fe80::/10"
STAGING_LIMITS = f"""IPAddressDeny={DENIED}
IPAddressAllow=127.0.0.53
InaccessiblePaths=-/etc/aztec-agent-mcp -/srv/aztec-agent-mcp -/opt/aztec-agent-mcp -/run/aztec-agent-mcp
InaccessiblePaths=-/var/lib/caddy -/var/lib/aztec-agent-mcp-host -/opt/aztec-agent-mcp-host
ReadOnlyPaths=/tmp /var/tmp
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
ProtectProc=invisible
ProcSubset=pid
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
RestrictNamespaces=yes
LockPersonality=yes
RestrictRealtime=yes
CapabilityBoundingSet=
SystemCallFilter=@system-service
SystemCallFilter=~bind
SystemCallErrorNumber=EPERM
SystemCallArchitectures=native
MemoryHigh=128M
MemoryMax=160M
CPUQuota=50%
CPUWeight=20
IOWeight=20
TasksMax=64
LimitNOFILE=512
OOMScoreAdjust=500
LogRateLimitIntervalSec=30s
LogRateLimitBurst=200
"""


class Refused(Exception):
    """An expected stop: reported as RESULT with this reason, never with a traceback."""

    def __init__(self, result: str, reason: str) -> None:
        super().__init__(reason)
        self.result = result


@dataclass
class Env:
    name: str
    root: Path = Path("/")
    checks: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.suffix = "" if self.name == "production" else f"-{self.name}"
        stem = f"aztec-agent-mcp{self.suffix}"  # paths; systemd names always carry the env, unlike production's legacy
        self.unit = f"aztec-agent-mcp-{self.name}"
        self.cfg, self.rel = self.at(f"/etc/{stem}"), self.at(f"/srv/{stem}")
        self.config = self.cfg / ("release.toml" if self.name == "production" else "config.toml")  # legacy: config.toml
        self.sock = self.at(f"/run/{stem}/app.sock")
        self.host = str(ENVS[self.name]["host"])
        self.units, self.caddy = self.at("/etc/systemd/system"), self.at("/etc/caddy")
        self.fragment = self.caddy / f"{stem}.caddy"

    def at(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def target(self, name: str) -> str | None:
        link = self.rel / name
        return os.readlink(link).rsplit("/", 1)[-1] if link.is_symlink() else None


def sh(*argv: str, stdin: Any = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(argv, stdin=stdin, capture_output=True, errors="replace", check=False)  # noqa: S603
    if check and done.returncode:
        raise Refused("failed", f"{Path(argv[0]).name} {argv[1] if len(argv) > 1 else ''} exited {done.returncode}")
    return done


def write(path: Path, text: str, mode: int = 0o644) -> bool:
    """Atomically replace `path`; returns whether the bytes changed."""
    if path.is_file() and not path.is_symlink() and path.read_bytes() == text.encode():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".")  # a dot name: never matched by `aztec-agent-mcp*.caddy`
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


def link(path: Path, target: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.next")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(target)
    os.replace(tmp, path)


def site(host: str, upstream: str) -> str:
    unix = upstream.startswith("unix/")
    proxy = f"reverse_proxy {upstream}" + (
        " {\n            transport http {\n                keepalive off\n            }\n        }" if unix else ""
    )
    return (
        f"{host} {{\n    tls {{\n        issuer acme {{\n            disable_http_challenge\n        }}\n    }}\n"
        f"    handle /mcp {{\n        {proxy}\n    }}\n    handle {{\n        respond 404\n    }}\n}}\n"
    )


LEGACY_CADDYFILE = "{\n    auto_https disable_redirects\n}\n" + site(ENVS["production"]["host"], LEGACY_UPSTREAM)


def config_toml(env: Env, repo: str) -> str:
    e = ENVS[env.name]
    return (  # `wake` only when on: a release older than the key refuses any config that names it
        f'channel = "{e["channel"]}"\nrepo = "{repo}"\npublic_origin = "https://{e["host"]}"\n'
        f'keys_dir = "{env.cfg}/keys"\nowners_dir = "{env.cfg}/owners"\nsend_message = {str(e["send"]).lower()}\n'
    ) + "wake = true\n" * (e["wake"] is True)


def service_unit(env: Env) -> str:
    extra = STAGING_LIMITS if env.name == "staging" else "OOMScoreAdjust=-500\n"
    return f"""[Unit]
Description=aztec-agent-mcp ({env.name})
Requires={env.unit}.socket
After={env.unit}.socket network-online.target
Wants=network-online.target

[Service]
DynamicUser=yes
WorkingDirectory={env.rel}/current
LoadCredential=slack-bot-token:{env.cfg}/slack-bot-token
ExecStart={env.rel}/current/venv/bin/python -m aztec_agent_mcp {env.config}
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
IPAddressDeny=169.254.169.254/32
IPAddressDeny=fd00:ec2::254/128
UMask=0077
{extra}
[Install]
WantedBy=multi-user.target
"""


def socket_unit(env: Env) -> str:
    return f"""[Unit]
Description=aztec-agent-mcp ({env.name}) socket

[Socket]
ListenStream={env.sock}
Accept=no
SocketUser=root
SocketGroup=caddy
SocketMode=0660
DirectoryMode=0755
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
"""


def app_units(env: Env) -> dict[str, str]:
    return {f"{env.unit}.service": service_unit(env), f"{env.unit}.socket": socket_unit(env)}


def fragment(env: Env, release: bool) -> str:
    """The env's Caddy site: to its socket, or to the port production's legacy service listens on."""
    return site(env.host, f"unix/{env.sock}" if release else LEGACY_UPSTREAM)


def upstream(env: Env) -> str:
    text = env.fragment.read_text() if env.fragment.is_file() else ""
    return {fragment(env, True): "unix", fragment(env, False): "tcp"}.get(text, "unknown")


def active(unit: str) -> str:
    return sh("systemctl", "is-active", unit, check=False).stdout.strip()


def keys_units(env: Env, kit: Path) -> dict[str, str]:
    service = f"""[Unit]
Description=Mirror aztec-agent-mcp ({env.name}) keys and owners

[Service]
Type=oneshot
TimeoutStartSec=120
ExecStart=/usr/bin/python3 -IB {kit}/sync_keys.py refresh --env {env.name}
ProtectSystem=strict
ReadWritePaths={env.cfg}/keys {env.cfg}/owners
PrivateTmp=yes
NoNewPrivileges=yes
"""
    timer = "[Timer]\nOnBootSec=1min\nOnUnitActiveSec=1min\n\n[Install]\nWantedBy=timers.target\n"
    return {f"{env.unit}-keys.service": service, f"{env.unit}-keys.timer": timer}


def probe(url: str, method: str, expect: int, seconds: int) -> None:
    """Expect `expect` from `url` within `seconds`; certificates may still be issuing."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            request = urllib.request.Request(url, method=method, data=b"{}" if method == "POST" else None)  # noqa: S310
            with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
                status = response.status
        except urllib.error.HTTPError as error:
            status = error.code
        except Exception:  # refused, reset or malformed: not up yet
            status = 0
        if status == expect:
            return
        if time.monotonic() > deadline:
            raise Refused("failed", f"{url} answered {status}, expected {expect}")
        time.sleep(2)


def apply_caddy(
    env: Env, changes: dict[str, str | None], probes: list[Any], force: bool = False, keep: bool = False
) -> None:
    """Validate a copy of the candidate /etc/caddy tree, then install, restart and probe; on any failure put back
    every file, the drop-in included, and restart. probes[0]: production. `force` restarts even on matching files,
    since after a kill what Caddy has loaded may not be what is on disk. `keep` refuses any change instead."""
    names = {**changes, "Caddyfile": changes.get("Caddyfile")}
    saved = {n: (env.caddy / n).read_text() if (env.caddy / n).is_file() else None for n in names}
    wanted = {n: changes.get(n, saved[n]) for n in names}
    dropin = env.units / "caddy.service.d" / "aztec-agent-mcp.conf"
    had = dropin.read_text() if dropin.is_file() else None
    if wanted == saved and had == DROPIN and not force:
        if env.name != "production":  # no self-heal for staging: that restart would interrupt production
            return
        with contextlib.suppress(Refused):  # Caddy may serve other bytes than these: restart onto them below
            for check in probes:
                probe(*check)
            return
    if keep:
        raise Refused("refused", "Caddy's files or drop-in differ from the kit's, and --keep-caddy changes none")
    with tempfile.TemporaryDirectory() as tmp:
        for item in env.caddy.glob("*"):
            if item.is_file():
                shutil.copy(item, tmp)
        for name, text in wanted.items():
            (Path(tmp) / name).unlink(missing_ok=True)
            if text is not None:
                (Path(tmp) / name).write_text(text)
        validate = (str(Path(tmp) / "Caddyfile"), "--adapter", "caddyfile")
        if sh("caddy", "validate", "--config", *validate, check=False).returncode:
            raise Refused("refused", "candidate Caddy configuration does not validate")

    def install(files: dict[str, str | None]) -> None:
        # Fragments first, then the Caddyfile, then removals: a Caddyfile on disk never imports a missing fragment.
        for name, text in sorted(files.items(), key=lambda item: (item[1] is None, item[0] == "Caddyfile")):
            if text is None:
                (env.caddy / name).unlink(missing_ok=True)
            else:
                write(env.caddy / name, text)
        sh("systemctl", "daemon-reload")
        sh("systemctl", "restart", "caddy.service")

    try:
        write(dropin, DROPIN)
        install(wanted)
        for url, method, expect, seconds in probes:
            probe(url, method, expect, seconds)
    except (Refused, OSError) as failure:
        try:
            if had is None:
                dropin.unlink(missing_ok=True)
            else:
                write(dropin, had)
            install(saved)
            probe(*probes[0])
        except (Refused, OSError):
            raise Refused("broken", f"Caddy did not come back after restoring: {failure}") from failure
        raise
    env.checks.append({"name": "caddy", "ok": True, "ms": 0, "detail": "restarted"})


def verify(env: Env, phase: str) -> None:
    """Run the kit's commissioning checks; the local phase also waits for the app to answer after a restart."""
    argv = ["/usr/bin/python3", "-IB", str(KIT / "verify.py"), "--env", env.name, "--phase", phase]
    up = upstream(Env("production", env.root))  # staging's key goes to whichever production Caddy serves
    argv += ["--other", "unix:/run/aztec-agent-mcp/app.sock" if up == "unix" else f"tcp:{LEGACY_UPSTREAM}"]
    argv += ["--production-channel", str(ENVS["production"]["channel"])]
    done = sh(*argv, check=False)
    lines = [line for line in done.stdout.splitlines() if line.startswith("CHECKS ")]
    env.checks += json.loads(lines[-1][7:]) if lines else [{"name": f"verify-{phase}", "ok": False, "ms": 0}]
    if done.returncode or not lines:
        raise Refused("failed", f"commissioning ({phase}) failed")


@dataclass
class Snap:
    current: str | None
    previous: str | None
    units: dict[str, str | None]


def snapshot(env: Env) -> Snap:
    units = {n: (env.units / n).read_text() if (env.units / n).is_file() else None for n in app_units(env)}
    return Snap(env.target("current"), env.target("previous"), units)


def kit_of(env: Env) -> str | None:
    pointer = env.at(f"/opt/aztec-agent-mcp-host/{env.name}.kit")
    return os.readlink(pointer).rsplit("/", 1)[-1] if pointer.is_symlink() else None


def expect(env: Env, kit: str | None, current: str | None = None) -> None:
    if kit is not None and kit != (kit_of(env) or "none"):
        raise Refused("stale", f"installed kit is {kit_of(env) or 'none'}, the reviewed script expected {kit}")
    if current is not None and current != (env.target("current") or "none"):
        raise Refused("stale", "the current release is not the one the reviewed script expected")
    if sh(*BUILDS).stdout.strip():
        raise Refused("busy", "a build unit is still running")


def seal(c: Path) -> None:
    """Refuse anything a build could plant for root to follow, then hand the tree to root, read-only for others."""

    def fail(error: OSError) -> None:
        raise error

    for top, dirs, files in os.walk(c, onerror=fail):
        for name in dirs + files:
            p = Path(top) / name
            rel, st = p.relative_to(c).as_posix(), p.lstat()
            if stat.S_ISLNK(st.st_mode):
                lib = rel == "venv/lib64" and os.readlink(p) == "lib"
                if not lib and not (rel.startswith("venv/bin/python") and os.path.realpath(p) == INTERPRETER):
                    raise Refused("failed", f"unexpected link in the build: {rel}")
                os.lchown(p, *OWNER)
                continue
            regular = stat.S_ISREG(st.st_mode)
            if not (regular or stat.S_ISDIR(st.st_mode)) or (regular and st.st_nlink > 1):
                raise Refused("failed", f"unexpected node in the build: {rel}")
            os.lchown(p, *OWNER)
            os.chmod(p, stat.S_IMODE(st.st_mode) & 0o755)
    done = c / ".complete"
    if done.is_symlink() or not done.is_file():
        raise Refused("failed", "the build did not complete")
    os.chown(c, *OWNER)
    os.chmod(c, 0o755)  # noqa: S103 -- releases are world-readable by design; DynamicUser services read them


def build(dest: Path) -> None:
    """Unprivileged: unpack the release from stdin and install its hashed wheels. Runs no release code."""
    if os.geteuid() == 0:
        raise Refused("refused", "build never runs as root")
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as tar:
        for member in tar:
            if member.name == "requirements.host.txt" or member.name.startswith("aztec_agent_mcp/"):
                tar.extract(member, dest, filter="data")
    sh("/usr/bin/python3", "-m", "venv", str(dest / "venv"))
    pip = (str(dest / "venv/bin/python"), "-m", "pip", "install", "-q", "--no-cache-dir", "--disable-pip-version-check")
    sh(*pip, "--require-hashes", "--only-binary=:all:", "--no-deps", "-r", str(dest / "requirements.host.txt"))
    (dest / ".complete").write_text("")


def build_release(env: Env, commit: str, payload: Path) -> None:
    final = env.rel / "releases" / commit
    cand = final.with_name(f"{commit}.build")
    if cand.exists():
        shutil.rmtree(cand)
    cand.mkdir(mode=0o755)
    user = f"amcp-build-{env.name}"
    shutil.chown(cand, user, user)
    o = Env("staging" if env.name == "production" else "production", env.root)  # its own tree holds the candidate
    props = [
        f"User={user}",
        "UMask=0022",
        "ProtectSystem=strict",
        f"ReadWritePaths={cand}",
        "ProtectHome=yes",
        "TemporaryFileSystem=/tmp:size=64M,mode=1777",
        "PrivateDevices=yes",
        "NoNewPrivileges=yes",
        "ProtectProc=invisible",
        f"InaccessiblePaths=-{env.cfg} -{o.cfg} -{o.rel} -/opt/aztec-agent-mcp",
        "InaccessiblePaths=-/var/lib/caddy -/var/lib/aztec-agent-mcp-host",
        f"IPAddressDeny={DENIED}",
        "IPAddressAllow=127.0.0.53",
        "MemoryHigh=256M",
        "MemoryMax=300M",
        "OOMScoreAdjust=800",
        "CPUWeight=20",
        "IOWeight=20",
        "TasksMax=64",
        "RuntimeMaxSec=600",
    ]
    argv = ["systemd-run", "--wait", "--pipe", "--collect", "--quiet", f"--unit={user}-{commit[:12]}"]
    argv += [arg for prop in props for arg in ("-p", prop)]
    argv += ["/usr/bin/python3", "-IB", str(KIT / "relctl.py"), "build", "--dest", str(cand)]
    with payload.open("rb") as stdin:
        done = sh(*argv, stdin=stdin, check=False)
    for line in (done.stdout + done.stderr)[-8192:].splitlines():
        print(f"build| {line}")
    try:
        if done.returncode:
            raise Refused("failed", "the build failed")
        seal(cand)
    except (Refused, OSError):
        shutil.rmtree(cand, ignore_errors=True)
        raise
    os.rename(cand, final)


def sealed(release: Path) -> bool:
    done = release / ".complete"
    return release.is_dir() and not release.is_symlink() and done.is_file() and release.stat().st_uid == OWNER[0]


def deploy(env: Env, commit: str, payload: Path | None, restart: bool = False) -> str:
    """Build `commit` unless it is sealed here, then switch to it. Redeploying the previous commit is the rollback."""
    snap, adopting = snapshot(env), legacy_serves(env)
    release = env.rel / "releases" / commit
    if adopting and snap.current not in (None, commit):
        raise Refused("refused", f"production is moving to {snap.current}: deploy it again, or run restore-legacy")
    if not (adopting or restart) and snap.current == commit and sealed(release) and snap.units == app_units(env):
        with contextlib.suppress(Refused):  # `current` names C, but another process may serve: switch again below
            verify(env, "local")
            verify(env, "public")
            sh("systemctl", "enable", *app_units(env))  # a first deploy may have died before enabling them
            return "unchanged"
    if not sealed(release) and shutil.disk_usage(env.rel).free < 400 * 2**20:
        raise Refused("refused", "less than 400 MB free")
    if env.name == "production" and (error := slack(env)):  # before the service that runs is touched
        raise Refused("refused", f"slack: {error}; nothing changed")
    if not sealed(release) and (mem := lasting(400)) < 400:
        raise Refused("refused", f"{mem} MB of memory at most for 10 s; a build needs 400 and the host has no swap")
    sh("systemctl", "start", f"{env.unit}-keys.service")
    if not (env.cfg / "keys/commission").is_file():
        raise Refused("refused", "no commission key digest for this environment; issue it first")
    if not sealed(release):
        if payload is None:
            raise Refused("refused", f"release {commit} is not on this host")
        build_release(env, commit, payload)
    return adopt(env, commit) if adopting else switch(env, snap, commit)


def legacy_serves(env: Env) -> bool:
    """Production still runs, or is moving off, its legacy service: known from the host, with no state of our own."""
    enabled = sh("systemctl", "is-enabled", f"{LEGACY}.service", check=False).stdout.strip() == "enabled"
    return env.name == "production" and (enabled or active(f"{LEGACY}.service") == "active" or upstream(env) != "unix")


def slack(env: Env, token: str | None = None) -> str | None:
    """None once Slack, over HTTPS with no redirect, takes the token (the env's file by default) as a bot's, with every
    scope the service needs and none outside them, lets it read the env's channel and, for staging, refuses it
    production's by name; else a fixed code."""
    token = (env.cfg / "slack-bot-token").read_text(errors="replace").strip() if token is None else token
    (opener := urllib.request.OpenerDirector()).add_handler(urllib.request.HTTPSHandler())
    own, other = (f"conversations.history?channel={ENVS[e]['channel']}&limit=1" for e in (env.name, "production"))
    for i, call in enumerate(("auth.test", own, other)[: 2 + (env.name == "staging")]):
        request = urllib.request.Request(f"https://slack.com/api/{call}", headers={"Authorization": f"Bearer {token}"})
        try:  # history's answer holds the latest message whole; kept: status, ok, error, auth.test's bot and scopes
            with opener.open(request, timeout=15) as answer:
                body, scopes = json.loads(answer.read(2**22)), ",".join(answer.headers.get_all("x-oauth-scopes") or [])
                ok = (http := answer.status) == 200 and isinstance(body, dict) and body.get("ok") is True
            ok = ok and (call != "auth.test" or (isinstance(body.get("bot_id"), str) and body["bot_id"] != ""))
            error = body.get("error") if isinstance(body, dict) else None
        except Exception:
            return "unreachable"
        refused = http == 200 and error in ("not_in_channel", "channel_not_found") and body.get("ok") is False
        if i == 2 and (ok or refused):  # staging: production's channel must refuse the token, by name
            return "reads production's channel" if ok else None
        if not ok:
            return error if isinstance(error, str) and error in SLACK_ERRORS else "another error"
        if call == "auth.test" and not REQUIRED <= {s.strip() for s in scopes.split(",")} - {""} <= ALLOWED:
            return "scopes"
    return None


def available() -> int:
    found = re.search(r"^MemAvailable:\s+(\d+) kB$", Path("/proc/meminfo").read_text(), re.M)
    return int(found[1]) // 1024 if found else 0


def lasting(need: int, seconds: int = 10) -> int:
    """The most MB available over `seconds`, read each second until `need` is met. Timers with the default accuracy
    elapse in the same second, so both key mirrors hold memory together for about a second each minute."""
    best = available()
    while best < need and seconds:
        time.sleep(1)
        best, seconds = max(best, available()), seconds - 1
    return best


def adopt(env: Env, commit: str) -> str:
    """Off legacy, side by side: legacy stops only once Caddy, restarted here, serves the release; failures undo it."""
    try:
        if sum(write(env.units / name, text) for name, text in app_units(env).items()):
            sh("systemctl", "daemon-reload")
        link(env.rel / "current", f"releases/{commit}")
        sh("systemctl", "start", f"{env.unit}.socket")
        sh("systemctl", "restart", f"{env.unit}.service")
        verify(env, "local")
        sh("systemctl", "enable", *app_units(env))
        apply_caddy(env, {env.fragment.name: fragment(env, True)}, [PROBE], force=True)
        verify(env, "public")
        stop([f"{LEGACY}.service"])
        return "deployed"
    except (Refused, OSError) as failure:
        restore_legacy(env)
        raise Refused("rolled_back", str(failure)) from failure


def restore_legacy(env: Env) -> str:
    """Production back on its legacy service, whose files were never touched; releases, the kit and keys stay."""
    try:
        sh("systemctl", "enable", "--now", f"{LEGACY}.service")  # it must also start at boot before Caddy relies on it
        probe(f"http://{LEGACY_UPSTREAM}/mcp", "POST", 401, 20)
    except Refused:  # left as the attempt left it: live Caddy may route to it, and beside the release it is harmless
        raise Refused("broken", "legacy did not start or answer on its port; it stays enabled for a retry") from None
    apply_caddy(env, {env.fragment.name: fragment(env, False)}, [PROBE], force=True)
    stop([f"{env.unit}.socket", f"{env.unit}.service"])  # only now: Caddy, restarted here, serves legacy
    for name in app_units(env):
        (env.units / name).unlink(missing_ok=True)
    sh("systemctl", "daemon-reload")
    (env.rel / "current").unlink(missing_ok=True)
    return "ok"


def switch(env: Env, snap: Snap, commit: str) -> str:
    try:
        if sum(write(env.units / name, text) for name, text in app_units(env).items()):  # sum, not any: write all
            sh("systemctl", "daemon-reload")
        if snap.current and snap.current != commit:
            link(env.rel / "previous", f"releases/{snap.current}")
        link(env.rel / "current", f"releases/{commit}")
        sh("systemctl", "start", f"{env.unit}.socket")
        sh("systemctl", "restart", f"{env.unit}.service")
        verify(env, "local")
        verify(env, "public")
        sh("systemctl", "enable", f"{env.unit}.socket", f"{env.unit}.service")
        keep = {env.target("current"), env.target("previous")}
        for old in (env.rel / "releases").iterdir():
            if old.name not in keep:
                shutil.rmtree(old, ignore_errors=True)  # never follows links; releases/ is root's alone
        return "deployed"
    except (Refused, OSError) as failure:
        recover(env, snap)
        raise Refused("rolled_back" if snap.current else "failed", str(failure)) from failure


def stop(units: list[str]) -> None:
    for unit in units:  # one by one: a missing unit file fails a multi-unit call before `--now` stops any
        sh("systemctl", "disable", "--now", unit, check=False)
    if any(active(u) not in ("inactive", "failed") for u in units):
        raise Refused("broken", "a unit did not stop; its files are kept")


def recover(env: Env, snap: Snap) -> None:
    """Put back the units and pointers `snap` saw; with no earlier release, leave the environment stopped and empty."""
    try:
        if snap.current is None:
            stop([f"{env.unit}.socket", f"{env.unit}.service"])  # the socket first, or a request restarts the service
            for path in [env.rel / "current", env.rel / "previous", *(env.units / name for name in snap.units)]:
                path.unlink(missing_ok=True)
            sh("systemctl", "daemon-reload")
            return
        for name, text in snap.units.items():
            if text is not None:
                write(env.units / name, text)
        sh("systemctl", "daemon-reload")
        link(env.rel / "current", f"releases/{snap.current}")
        if snap.previous:
            link(env.rel / "previous", f"releases/{snap.previous}")
        else:
            (env.rel / "previous").unlink(missing_ok=True)
        sh("systemctl", "restart", f"{env.unit}.service")
        verify(env, "local")
        verify(env, "public")
    except (Refused, OSError) as failure:
        raise Refused("broken", "recovery did not come back healthy") from failure


def fetch_token(env: Env) -> None:
    """Mirror the Slack token from Parameter Store: a stored value replaces the token here only once it is a bot token,
    not the other environment's, and `slack` takes it; otherwise the token here stays, and a check says why."""
    if (path := env.cfg / "slack-bot-token").is_file() and legacy_serves(env):
        os.chmod(path, 0o600)  # the legacy service loads this file too: while it serves, only its mode is ours
        return
    other = Env("staging" if env.name == "production" else "production", env.root).cfg / "slack-bot-token"
    held, theirs = (p.read_text(errors="replace").strip() if p.is_file() else "" for p in (path, other))
    try:
        ssm = importlib.import_module("boto3").client("ssm", region_name="eu-west-2")
        token = ssm.get_parameter(Name=f"/aztec-agent-mcp{env.suffix}/slack-bot-token", WithDecryption=True)
        value, why = str(token["Parameter"]["Value"]).strip(), ""
    except Exception as error:  # boto's text holds request detail: only its code or class; a timeout's response is None
        value, why = held, (getattr(error, "response", None) or {}).get("Error", {}).get("Code") or type(error).__name__
    if not why and (value != held or not value):  # the service strips what it loads: only another token is checked
        refused = None if re.fullmatch(r"xoxb-[0-9A-Za-z-]+", value) else "not a bot token"
        refused = refused or ("the other environment's token" if value == theirs else slack(env, value))
        why = f"refused the stored value: {refused}" if refused else ""
    if why and not held:
        raise Refused("refused", f"could not mirror the Slack token: {why}")
    if value != held and not why:
        write(path, value, 0o600)
    if why or value != held:
        detail = f"{why}; kept the token here" if why else "written; the service loads it when it next starts"
        env.checks.append({"name": "slack-token", "ok": not why, "ms": 0, "detail": detail})
    os.chmod(path, 0o600)  # an unchanged file is not rewritten, and one placed by hand keeps no looser mode


def rendered(env: Env, repo: str, kit: Path) -> dict[Path, str]:
    """Every file `setup` and `deploy` converge to for `env`, byte for byte; the first split also writes one more."""
    return {
        env.config: config_toml(env, repo),
        **{env.units / name: text for name, text in (keys_units(env, kit) | app_units(env)).items()},
        env.caddy / "Caddyfile": MAIN_CADDYFILE,
        env.fragment: fragment(env, True),
        env.units / "caddy.service.d" / "aztec-agent-mcp.conf": DROPIN,
    }


def digests(env: Env) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in (env.cfg / "keys").iterdir() if p.is_file() and p.name[0] != "."}


def setup(env: Env, repo: str, keep: bool = False) -> str:
    """Idempotent. The shared Caddy pieces change all or nothing: production's block moves byte for byte."""
    if not re.fullmatch(REPO, repo):
        raise Refused("refused", "--repo must be owner/name")
    main = env.caddy / "Caddyfile"
    live = main.read_text() if main.is_file() else None
    if live not in (MAIN_CADDYFILE, LEGACY_CADDYFILE):
        raise Refused("refused", "the live Caddyfile is neither the legacy one nor ours")
    production = Env("production", env.root)
    changes: dict[str, str | None] = {"Caddyfile": MAIN_CADDYFILE}
    if env.name == "staging":
        changes[env.fragment.name] = fragment(env, True)
    if live == LEGACY_CADDYFILE or not production.fragment.is_file():  # a split never stands without production's
        changes[production.fragment.name] = fragment(production, False)
    apply_caddy(
        env, changes, [PROBE] + [(f"https://{env.host}/", "GET", 404, 120)] * (env.name == "staging"), keep=keep
    )
    with socket.socket() as admin:
        if admin.connect_ex(("127.0.0.1", 2019)) == 0:
            raise Refused("failed", "the Caddy admin endpoint is still open")
    if sh("id", "-u", builder := f"amcp-build-{env.name}", check=False).returncode:
        sh("useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin", builder)
    fetch_token(env)  # first: a token left readable is closed before its directory opens
    for path in (env.rel / "releases", env.cfg / "keys", env.cfg / "owners"):
        path.mkdir(parents=True, exist_ok=True)
        for p in (path, path.parent):
            os.chmod(p, 0o755)  # noqa: S103 -- traversable by DynamicUser services, writable by root only
    write(env.config, config_toml(env, repo))
    on = sh("systemctl", "is-enabled", kit := f"{env.unit}-keys.timer", check=False).stdout.strip() == "enabled"
    had_kit = on or active(kit) in ("active", "activating")  # the scheduler, not a unit file, says whose mirror runs
    before = {n: (env.units / n).read_text() if (env.units / n).is_file() else None for n in keys_units(env, KIT)}
    try:  # one mirror at a time: production's legacy one ends its last run first, and the kit's keeps its digests
        for name, text in keys_units(env, KIT).items():
            write(env.units / name, text)
        sh("systemctl", "daemon-reload")
        if env.name == "production":
            timer = f"{LEGACY}-keys.timer"
            sh("systemctl", "disable", "--now", timer, check=False)
            state = sh("systemctl", "is-enabled", timer, check=False).stdout.strip()
            if active(timer) not in ("inactive", "failed") or state != "disabled":
                raise Refused("failed", "the legacy key mirror's timer did not stop")
            deadline = time.monotonic() + 60
            while active(f"{LEGACY}-keys.service") not in ("inactive", "failed"):
                if time.monotonic() > deadline:
                    raise Refused("failed", "the legacy key mirror is still running")
                time.sleep(1)
        held = digests(env) if env.name == "production" else {}
        mirror = sh("systemctl", "start", f"{env.unit}-keys.service", check=False).returncode
        if mirror or any(digests(env).get(label) != digest for label, digest in held.items()):
            raise Refused("failed", "the key mirror failed or changed a digest")
        sh("systemctl", "enable", "--now", kit)
    except (Refused, OSError):  # back to the mirror this setup found: a kit upgrade keeps its timers as they are
        if not had_kit:
            sh("systemctl", "disable", "--now", kit, check=False)
        for name, old in before.items():
            if old is None:
                (env.units / name).unlink(missing_ok=True)
            else:
                write(env.units / name, old)
        sh("systemctl", "daemon-reload")
        if not had_kit and active(kit) not in ("inactive", "failed"):
            raise Refused("broken", "the kit's key mirror did not stop, so no other mirror was started") from None
        if not had_kit and env.name == "production":  # legacy's mirror republishes now what the kit's run changed
            sh("systemctl", "enable", "--now", f"{LEGACY}-keys.timer", check=False)
            sh("systemctl", "start", f"{LEGACY}-keys.service", check=False)
        raise
    link(env.at(f"/opt/aztec-agent-mcp-host/{env.name}.kit"), f"kits/{KIT.name}")
    return "ok"


def teardown(env: Env) -> str:
    """Stop and unregister the environment, drop its pointers and Caddy site; releases, config and keys stay on disk."""
    units = [f"{env.unit}-keys.timer", f"{env.unit}-keys.service", f"{env.unit}.socket", f"{env.unit}.service"]
    stop(units)  # each trigger before what it starts, or a tick or a request starts it again
    for path in [*(env.units / unit for unit in units), env.rel / "current", env.rel / "previous"]:
        path.unlink(missing_ok=True)
    sh("systemctl", "daemon-reload")
    apply_caddy(env, {env.fragment.name: None}, [PROBE])
    env.at(f"/opt/aztec-agent-mcp-host/{env.name}.kit").unlink(missing_ok=True)  # last: a failed teardown can retry
    return "ok"


def numbers(env: Env, unit: str, *names: str) -> dict[str, int | None]:
    """systemd's values for `unit`, None where it shows no number (`[not set]`, `infinity`), and `open_fds`, the
    descriptors its main process holds, None where they cannot be read."""
    shown = sh("timeout", "5", "systemctl", "show", "-p", ",".join((*names, "MainPID")), unit, check=False).stdout
    values = dict(line.partition("=")[::2] for line in shown.splitlines())
    found = {n: int(v) if re.fullmatch("[0-9]{1,20}", v := values.get(n, "")) else None for n in (*names, "MainPID")}
    pid, found["open_fds"] = found.pop("MainPID"), None
    with contextlib.suppress(OSError):  # the process may have ended since systemd named it
        found["open_fds"] = len(os.listdir(env.at(f"/proc/{pid}/fd"))) if pid else None
    return found


def status(env: Env) -> dict[str, Any]:
    """Read-only: creates no file; a non-blocking shared probe of the host lock tells whether an action is running."""
    kit = kit_of(env)
    commit = env.at(f"/opt/aztec-agent-mcp-host/kits/{kit}/COMMIT")
    busy = bool(sh(*BUILDS).stdout.strip())
    try:
        with contextlib.suppress(FileNotFoundError), open(env.at("/run/aztec-agent-mcp-host.lock")) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        busy = True
    states = {u: active(u) for u in app_units(env)}
    env.checks.append({"name": "units", "ok": True, "ms": 0, "detail": json.dumps(states)[:200]})
    main = env.caddy / "Caddyfile"
    live = main.read_bytes() if main.is_file() else b""
    shape = {MAIN_CADDYFILE.encode(): "split", LEGACY_CADDYFILE.encode(): "legacy"}.get(live, "unknown")
    extra: dict[str, Any] = {}
    if env.name == "production":
        names = (f"{LEGACY}.service", f"{LEGACY}-keys.service", f"{LEGACY}-keys.timer")
        legacy = {u: active(u) + "/" + sh("systemctl", "is-enabled", u, check=False).stdout.strip() for u in names}
        on = (active(names[0]) == "active", states[f"{env.unit}.service"] == "active", upstream(env))
        modes = {(True, False, "tcp"): "legacy", (False, True, "unix"): "release"}
        mode = "both" if on[0] and on[1] else modes.get(on, "unknown")
        absent = not list(env.units.glob(f"{env.unit}.*")) and not env.sock.parent.exists()
        extra = {"mode": mode, "fragment": on[2], "legacy": legacy, "release_absent": absent}
    service = numbers(env, f"{env.unit}.service", "MemoryCurrent", "NRestarts", "LimitNOFILESoft")
    # -n with --grep reads back from the newest entry and stops at the 70th match. A read its timeout cut can end in
    # part of a line, which [-2::-1] drops as it puts the lines oldest first.
    since = ("journalctl", "-u", f"{env.unit}.service", "--since", "-70min", "-n", "70", "--grep", f"^{SLACK_CALLS}$")
    read = sh("timeout", "5", *since, "-o", "cat", check=False).stdout.split("\n")[-2::-1]
    lines = [line[:200] for line in read if re.fullmatch(SLACK_CALLS, line)]
    extra |= {"service": service, "caddy": numbers(env, "caddy.service", "LimitNOFILESoft"), "slack_calls": lines[-70:]}
    kit_commit, sha = commit.read_text().strip() if commit.is_file() else None, hashlib.sha256(live).hexdigest()
    return extra | {"kit": kit, "kit_commit": kit_commit, "busy": busy, "caddyfile": shape, "caddyfile_sha256": sha}


def main(argv: list[str] | None = None, root: Path = Path("/")) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("setup", "deploy", "teardown", "stop", "restore-legacy", "status", "build"))
    parser.add_argument("--env", choices=sorted(ENVS), default="staging")
    parser.add_argument("--commit", type=lambda s: s if re.fullmatch(r"[0-9a-f]{40}", s) else parser.error("commit"))
    parser.add_argument("--payload", type=Path)
    parser.add_argument("--dest", type=Path)
    parser.add_argument("--repo", default="")
    parser.add_argument("--lock-fd", type=int)
    parser.add_argument("--expect-kit")
    parser.add_argument("--expect-current")
    parser.add_argument("--restart", action="store_true", help="deploy: switch even to the release that runs")
    parser.add_argument("--keep-caddy", action="store_true", help="staging setup: refuse rather than change Caddy")
    args = parser.parse_args(argv)
    if args.keep_caddy and (args.action, args.env) != ("setup", "staging"):
        parser.error("--keep-caddy applies to a staging setup only")
    if args.action == "build":
        build(args.dest)
        return 0
    env = Env(args.env, root)
    out: dict[str, Any] = {"result": "failed", "action": args.action, "env": env.name}
    code = 1
    try:
        if args.action != "status":
            if args.action in {"production": ("teardown", "stop"), "staging": ("restore-legacy",)}[env.name]:
                raise Refused("refused", f"{args.action} does not apply to {env.name}")
            lock = env.at("/run/aztec-agent-mcp-host.lock")
            fd = args.lock_fd if args.lock_fd is not None else os.open(lock, os.O_CREAT | os.O_WRONLY, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused("busy", "another action holds the host lock") from None
            expect(env, args.expect_kit, args.expect_current)
        if args.action == "setup":
            out["result"] = setup(env, args.repo, args.keep_caddy)
        elif args.action == "deploy":
            out["result"] = deploy(env, args.commit, args.payload, args.restart)
        elif args.action == "teardown":
            out["result"] = teardown(env)
        elif args.action == "stop":  # the wait goes off with no key mirror, Caddy or healthy release; files all stay
            stop(units := [f"{env.unit}.socket", f"{env.unit}.service"])  # the socket first, or a request restarts it
            present = [u for u in units if (env.units / u).exists()]  # no file: no `disabled` answer, nothing to start
            state = {u: sh("systemctl", "is-enabled", u, check=False).stdout.strip() for u in present}
            if any(answer != "disabled" for answer in state.values()):  # one left enabled starts again at boot
                raise Refused("broken", f"stopped, but not plainly disabled: {state}")
            out["result"] = "ok"
        elif args.action == "restore-legacy":
            out["result"] = restore_legacy(env)
        else:
            out |= status(env)
            out["result"] = "ok"
        code = 0
    except (Refused, OSError) as failure:
        out["result"], out["reason"] = getattr(failure, "result", "failed"), str(failure)[:300]
        code = 75 if out["result"] == "busy" else 1
    out = {"commit": env.target("current"), "previous": env.target("previous"), "kit": kit_of(env)} | out
    out["mem_available_mb"] = available()
    out["checks"] = env.checks[-16:]  # the latest explain the result; every field is bounded, so the line is too
    print("RESULT " + json.dumps(out, separators=(",", ":")))
    return code


if __name__ == "__main__":
    sys.exit(main())
