"""Build a release payload and run one reviewed host action through SSM Run Command.

`uv run python -m deploy.deployctl <action> ...` from the repository root. A host action prints its exact script and
sha256 and sends nothing unless given `--apply --target <env> --script-sha <hex>`. The gitignored deploy/local.toml
holds `account`, `region`, `instance`, `profile` and `[repo]` (`owner/name` per environment)."""

import argparse
import base64
import difflib
import gzip
import hashlib
import io
import json
import re
import runpy
import secrets
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import boto3  # type: ignore[import-untyped]
import botocore.session  # type: ignore[import-untyped]
import httpx
from botocore.config import Config  # type: ignore[import-untyped]
from packaging.requirements import Requirement
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import parse_wheel_filename

from aztec_agent_mcp.config import REPO
from aztec_agent_mcp.keys import LABEL
from aztec_agent_mcp.owners import NAME_MAX, USER_ID
from aztec_agent_mcp.slack import ICON_MAP, ICONS, icon_table

ROOT, CACHE = Path(__file__).resolve().parent.parent, Path.home() / ".cache" / "aztec-agent-mcp-deployctl"
URLS = {e: f"https://agents-mcp{s}.aztec.foundation/mcp" for e, s in (("production", ""), ("staging", "-staging"))}
PREFIX = {"production": "/aztec-agent-mcp", "staging": "/aztec-agent-mcp-staging"}
KIT = ("kit_extract.py", "relctl.py", "sync_keys.py", "verify.py")
# The label commissioning authenticates as, which never takes an owner: once one is mirrored, deleting the record or
# changing its member makes the mirror withhold this label's key and delete its digest, and commissioning stops.
COMMISSION = "commission"
OPT, PROBE_MAX = "/opt/aztec-agent-mcp-host", 128 * 1024
# Run Command limits a script's UTF-8 bytes, not its payload's: 4 KiB under the largest measured to pass (README).
MAX_SCRIPT = 60 * 1024
LONGEST_REPO = f"{'a' * 39}/{'a' * 100}"  # the longest owner/name REPO matches
# The fetched main itself: a local branch or a fetched tag named origin/main would take precedence over it.
MAIN = "refs/remotes/origin/main"
# The project's own dependencies only: no dependency group, dev or any other, reaches the host.
EXPORT = ("--locked", "--offline", "--no-default-groups", "--no-emit-project", "--format", "requirements-txt")
STATE = dict(kit=re.compile("[0-9a-f]{64}"), kit_commit=re.compile("[0-9a-f]{40}"), commit=re.compile("[0-9a-f]{40}"))
# What status reports beside the state, each where the env has it: shown to the reader, never put in a script.
FACTS = ("mode", "fragment", "legacy", "release_absent", "mem_available_mb", "caddyfile")
# Each value lands in the script's first line, so none may hold a space or a line break.
LOCAL = {"account": r"[0-9]{12}", "region": r"[a-z]{2}(-[a-z]+)+-[0-9]", "instance": r"i-[0-9a-f]{8,17}"}
LOCAL["profile"] = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
# The host as its pip sees it: Linux aarch64, glibc 2.39, CPython 3.12.3.
PLATFORMS = [f"manylinux_2_{minor}_aarch64" for minor in range(39, 16, -1)] + ["manylinux2014_aarch64", "linux_aarch64"]
TAGS = {*cpython_tags((3, 12), abis=["cp312"], platforms=PLATFORMS), *compatible_tags((3, 12), "cp312", PLATFORMS)}
TARGET = dict(implementation_name="cpython", implementation_version="3.12.3", os_name="posix", python_version="3.12")
TARGET |= dict(platform_machine="aarch64", platform_python_implementation="CPython", platform_system="Linux")
TARGET |= dict(platform_release="6.8.0", platform_version="1", python_full_version="3.12.3", sys_platform="linux")
# Host output never carries a Slack token or an agent key; this is a second line of defence.
SECRET_SHAPES = re.compile(r"xox[a-z]-[A-Za-z0-9-]+|\.[A-Za-z0-9_-]{43,}")
# Appending never truncates whatever the lock's name resolves to.
LOCK = ["exec 9>>/run/aztec-agent-mcp-host.lock", """flock -n 9 || { echo 'RESULT {"result":"busy"}'; exit 75; }"""]
INCOMING = "/var/lib/aztec-agent-mcp-host/incoming"
# Facts only, never file or unit text, which can carry values nobody reviewed; no failure hides the rest. Run Command
# keeps the first 24,000 characters of output and RESULT comes last, so the one listing a host can grow is cut.
STATUS = [
    "id caddy || true; ss -Hltn | head -n 32; sha256sum /etc/caddy/Caddyfile || true",
    """awk '$1=="nameserver"{print "nameserver",$2}' /etc/resolv.conf || echo 'resolver: unavailable'""",
    "systemctl show -p Id,LoadState,ActiveState,SubState,UnitFileState,FragmentPath,DropInPaths UNITS || true",
    "if [ -e /run/STEM ]; then echo '/run/STEM: present'; else echo '/run/STEM: absent'; fi",
    """set -- /etc/caddy/aztec-agent-mcp*.caddy; if [ -e "$1" ] || [ -L "$1" ]; then""",
    "  echo 'matching Caddy entry: present'; else echo 'matching Caddy entry: absent'; fi",
]


class Refused(Exception): ...  # A reason to stop, safe to print.


def code(error: BaseException) -> str:
    """An AWS error code that is a plain identifier, else the exception's class: never text that could carry a value."""
    detail = getattr(error, "response", None)
    detail = detail.get("Error") if isinstance(detail, dict) else None
    c = detail.get("Code") if isinstance(detail, dict) else None
    return c if isinstance(c, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,63}", c) else type(error).__name__


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run(*command: str, cwd: Path | None = None) -> bytes:
    done = subprocess.run(command, cwd=cwd or ROOT, capture_output=True, check=False)
    if done.returncode:
        raise Refused(f"{' '.join(command[:2])} failed: {done.stderr.decode(errors='replace').strip()[-600:]}")
    return done.stdout


def load_local(path: Path) -> dict[str, Any]:
    cfg = tomllib.loads(path.read_text()) if path.is_file() else {}
    for key, pattern in LOCAL.items():
        if not isinstance(cfg.get(key), str) or not re.fullmatch(pattern, cfg[key]):
            raise Refused(f"{path.name}: {key} is missing or malformed; see this module's docstring")
    repo = cfg.setdefault("repo", {})
    for env, v in repo.items() if isinstance(repo, dict) else [("", "")]:
        if env not in PREFIX or not isinstance(v, str) or not REPO.fullmatch(v) or v.endswith(("/.", "/..")):
            raise Refused(f"{path.name}: [repo] maps production or staging to owner/name")
    return cfg


Built = tuple[str, dict[str, dict[str, bytes]], str]


def build(commit: str) -> Built:
    """C; setup's payload (the kit) and deploy's (the release), read through git; K: sha256 of `sha256sum <kit>`."""
    run("git", "fetch", "--quiet", "origin")
    rev = run("git", "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}").decode().strip()
    if not STATE["commit"].fullmatch(rev):
        raise Refused(f"not a commit: {commit}")
    if subprocess.run(["git", "merge-base", "--is-ancestor", rev, MAIN], cwd=ROOT, check=False).returncode:
        raise Refused(f"{rev} is not an ancestor of origin/main")
    files, kit = dict[str, bytes](), {f"deploy/{name}": name for name in KIT}
    with tarfile.open(fileobj=io.BytesIO(run("git", "archive", "--format=tar", rev))) as tree:
        for member in tree.getmembers():
            if member.isdir() or not (member.name.startswith("aztec_agent_mcp/") or member.name in kit):
                continue
            if not member.isfile() or (readable := tree.extractfile(member)) is None:
                raise Refused(f"{member.name} is not a regular file")
            files[kit.get(member.name, member.name)] = readable.read()
        with tempfile.TemporaryDirectory() as tmp:
            tree.extractall(tmp, members=[tree.getmember("pyproject.toml"), tree.getmember("uv.lock")], filter="data")
            requirements = run("uv", "export", *EXPORT, cwd=Path(tmp)).decode()
            lock = tomllib.loads(Path(tmp, "uv.lock").read_text())
    if missing := [name for name in KIT if name not in files]:
        raise Refused(f"commit {rev[:12]} lacks deploy/{', deploy/'.join(missing)}")
    if odd := [name for name in KIT if re.search(rb"[^\t\n -~]", files[name])]:  # the diff and heredoc show every byte
        raise Refused(f"deploy/{', deploy/'.join(odd)} holds a byte other than printable ASCII, tab or newline")
    files["requirements.host.txt"] = host_requirements(requirements, lock).encode()
    kit_files = {name: files.pop(name) for name in KIT}
    return rev, {"setup": kit_files, "deploy": files}, sha("".join(f"{sha(kit_files[n])}  {n}\n" for n in KIT).encode())


def host_requirements(export: str, lock: dict[str, Any]) -> str:
    """The export keeping only hashes of locked wheels the host can install; every needed line keeps one."""
    wheels = [wheel for package in lock["package"] for wheel in package.get("wheels", [])]
    tags = {wheel["hash"]: parse_wheel_filename(unquote(wheel["url"].rsplit("/", 1)[-1]))[3] for wheel in wheels}
    fits = {digest.removeprefix("sha256:") for digest, wheel_tags in tags.items() if TAGS & wheel_tags}
    kept_lines = []
    for line in export.replace("\\\n", " ").splitlines():
        spec, *hashes = (part.strip() for part in line.split("--hash=sha256:"))
        if not spec or spec.startswith("#"):
            continue
        if spec.startswith("-") or (requirement := Requirement(spec)).url:
            raise Refused(f"the export holds an option line or a direct reference: {spec[:80]}")
        kept = [digest for digest in hashes if digest in fits]
        if not kept and (requirement.marker is None or requirement.marker.evaluate(TARGET)):
            raise Refused(f"no locked wheel fits the host for {requirement.name}")
        kept_lines.append(spec + "".join(f" \\\n    --hash=sha256:{digest}" for digest in kept))
    return "\n".join(kept_lines) + "\n"


def pack(files: dict[str, bytes]) -> bytes:
    """A reproducible tar.gz: sorted ustar members, root-owned, mode 0644, mtime 0; gzip without name or time."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name in sorted(files):
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(files[name]), 0o644, 0
            tar.addfile(info, io.BytesIO(files[name]))
    return gzip.compress(raw.getvalue(), mtime=0)


def host_state(cfg: dict[str, Any], env: str, fresh: Any = None) -> dict[str, Any]:
    path = CACHE / f"{cfg['instance']}-{env}.json"
    data = json.loads(path.read_text()) if fresh is None and path.is_file() else fresh
    state: dict[str, Any] = {key: data.get(key) for key in (*STATE, *FACTS)} if isinstance(data, dict) else {}
    if not state or not all(p.fullmatch(v) if isinstance(v := state[k], str) else v is None for k, p in STATE.items()):
        raise Refused(f"no valid host state for {env}: apply status --env {env}")
    return state


def relctl(kit: str, action: str, env: str, *args: str) -> list[str]:
    """Run kit K's relctl by its digest path, never through a pointer, refusing when K is not installed."""
    path = f"{OPT}/kits/{kit}/relctl.py"
    refuse = f"""echo 'RESULT {{"result":"refused","reason":"kit {kit} is not installed: run setup first"}}'; exit 1"""
    check = f"if [ ! -f {path} ] || [ -L {path} ]; then {refuse}; fi"
    return [check, " ".join([f"/usr/bin/python3 -IB {path}", action, "--env", env, *args])]


def capped(script: str, probe: bool) -> str:
    """`script`, refused when its UTF-8 bytes, which are what Run Command receives, exceed the cap: MAX_SCRIPT, or
    PROBE_MAX for size-probe --bytes, which asks past MAX_SCRIPT on purpose."""
    if (size := len(script.encode())) > (cap := PROBE_MAX if probe else MAX_SCRIPT):
        raise Refused(f"the script is {size} bytes, over the {cap}-byte cap")
    return script


def frame(head: list[str], files: dict[str, bytes]) -> list[str]:
    """Lines that hold the host lock on fd 9 and leave `files` packed, verified, at $d/p.tgz with umask 022."""
    encoded = base64.b64encode(payload := pack(files)).decode()
    framed = [*head, "umask 077", *LOCK, f"install -d -m 0700 {INCOMING}", f"rm -rf {INCOMING}/run.*"]
    framed += ["""trap '[ -z "${d:-}" ] || rm -rf "$d"' EXIT"""]
    framed += ["trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM"]
    framed += [f"d=$(mktemp -d {INCOMING}/run.XXXXXX)", """base64 -d > "$d/p.tgz" <<'PAYLOAD'""", encoded, "PAYLOAD"]
    return [*framed, f"""printf '%s  %s\\n' '{sha(payload)}' "$d/p.tgz" | sha256sum -c --quiet""", "umask 022"]


def probe(head: list[str], size: int) -> list[str]:
    """Lines whose script, as main joins it, is `size` bytes: filler the host checks arrived whole, then RESULT."""

    def lines(filler: str) -> list[str]:
        digest = sha(f"{filler}\n".encode())  # a heredoc's body keeps its last line's newline
        failed = """{ echo 'RESULT {"result":"failed","reason":"the filler arrived altered"}'; exit 1; }"""
        check = f"sha256sum <<'FILLER-END' | grep -Fqx '{digest}  -' || {failed}"
        return [*head, check, filler, "FILLER-END", """echo 'RESULT {"result":"ok"}'"""]

    least = len("\n".join(lines("")).encode()) + 1
    if not least <= size <= PROBE_MAX:
        raise Refused(f"--bytes takes {least} (the smallest probe script for this target) to {PROBE_MAX}")
    # Base64 of a fixed stream: shaped like a compressed payload, and the same for one size, as --script-sha needs.
    return lines(base64.b64encode(hashlib.shake_256(b"size-probe").digest(size)).decode()[: size - least])


def head(cfg: dict[str, Any], env: str) -> list[str]:
    return ["#!/bin/sh", f"# target {cfg['account']} {cfg['region']} {cfg['instance']} {env}", "set -eu"]


def deploy_lines(top: list[str], env: str, built: Built, bound: list[str], restart: bool) -> list[str]:
    c, parts, k = built
    flags = [*bound, *["--restart"] * restart]  # the commit that runs, switched to again: restarted, commissioned
    return [*frame(top, parts["deploy"]), *relctl(k, "deploy", env, "--commit", c, "--payload", '"$d/p.tgz"', *flags)]


def setup_lines(top: list[str], env: str, built: Built, expect: list[str], repo: str, keep: bool) -> list[str]:
    c, parts, k = built
    extractor = parts["setup"]["kit_extract.py"].decode()
    if "\0" in extractor or "EXTRACT" in extractor.split("\n") or not extractor.endswith("\n"):
        raise Refused("deploy/kit_extract.py must end with a newline and hold no NUL byte or line reading EXTRACT")
    lines = [*frame(top, parts["setup"]), f"""/usr/bin/python3 -IB - "$d/p.tgz" {k} {c} <<'EXTRACT'"""]
    return [*lines, extractor + "EXTRACT", *relctl(k, "setup", env, *expect, "--repo", repo, *["--keep-caddy"] * keep)]


def widest(built: Built) -> dict[str, int]:
    """The UTF-8 bytes of C's setup and deploy scripts at their longest: a recorded kit and commit, the longest repo,
    staging's setup with --keep-caddy (longer than production's, which never takes it), production's deploy with
    --restart and, since build has no target, a head line for a region of up to 32 characters."""
    top = {"account": "0" * 12, "region": "x" * 32, "instance": "i-" + "0" * 17}
    expect = ["--lock-fd", "9", "--expect-kit", built[2]]
    setup = setup_lines(head(top, "staging"), "staging", built, expect, LONGEST_REPO, True)
    deploy = deploy_lines(head(top, "production"), "production", built, [*expect, "--expect-current", built[0]], True)
    return {name: len(("\n".join(lines) + "\n").encode()) for name, lines in (("setup", setup), ("deploy", deploy))}


def render(cfg: dict[str, Any], args: argparse.Namespace) -> tuple[list[str], str]:
    """The lines of the script for one host action, and the notes reviewers read beside it."""
    env = args.env
    top = head(cfg, env)
    if args.action == "status":
        u = PREFIX[env][1:]
        units = f"{u}.service {u}-keys.service {u}-keys.timer" + f" {u}.socket" * (env == "staging") + " caddy.service"
        # Production's release units take their own names beside the legacy ones, which they never rewrite.
        release = (f"{u}-production{unit}" for unit in (".service", ".socket", "-keys.service", "-keys.timer"))
        units += "".join(f" {unit}" for unit in release) * (env == "production")
        # The pointer is read once and run only in the form relctl writes it, kits/<64 hex>, by that digest path.
        kit = f"{OPT}/$k/relctl.py"
        ask = [f"k=$(readlink {OPT}/{env}.kit || true)", f'if [ -z "$k" ] && [ ! -e {OPT}/{env}.kit ]; then']
        ask += [f"  if [ -d {OPT}/kits ]; then echo 'kit directory: present'; else echo 'kit directory: absent'; fi"]
        ask += ["""  echo 'RESULT {"result":"ok","kit":null}'"""]
        ask += [
            f"""elif expr "$k" : 'kits/[0-9a-f]\\{{64\\}}$' >/dev/null && [ -f "{kit}" ] && [ ! -L "{kit}" ]; then"""
        ]
        ask += [f'  /usr/bin/python3 -IB "{kit}" status --env {env}', "else"]
        ask += ["""  echo 'RESULT {"result":"refused","reason":"kit pointer is invalid"}'""", "fi"]
        return [*top, *(line.replace("UNITS", units).replace("STEM", u) for line in STATUS), *ask], ""
    if args.bytes is not None:
        return probe(top, args.bytes), ""
    if args.action == "size-probe":  # no host state: C's own kit and commit are as long as any it records
        commit, _, kit = built = build(args.commit)
        full, repo = ["--lock-fd", "9", "--expect-kit", kit], cfg["repo"].get(env, LONGEST_REPO)
        flagged = [setup_lines(top, env, built, full, repo, env == "staging")]  # the flags only add bytes
        flagged += [deploy_lines(top, env, built, [*full, "--expect-current", commit], True)]
        longest = max(("\n".join(lines) + "\n" for lines in flagged), key=lambda script: len(script.encode()))
        return probe(top, len(capped(longest, False).encode())), ""
    state = host_state(cfg, env)
    expect = ["--lock-fd", "9", "--expect-kit", state["kit"] or "none"]
    bound = [*expect, "--expect-current", state["commit"] or "none"]
    shown = "; ".join(f"{k} {json.dumps(state[k])}" for k in FACTS if state[k] is not None)
    facts = f"{env} now: {shown}\n" * bool(shown)
    if args.action in ("deploy", "teardown", "stop", "restore-legacy") and state["kit"] is None:
        raise Refused(f"{env} has no kit yet: run setup --env {env} first")
    if args.action in ("teardown", "stop", "restore-legacy"):
        plain = [*top, "umask 077", *LOCK, "umask 022", *relctl(state["kit"] or "", args.action, env, *bound)]
        if args.action in ("teardown", "stop") or args.apply:
            return plain, ""
        return plain, facts + flip(kit_module(installed(state)), env, release=False)
    commit, parts, kit = built = build(args.commit)
    if args.action == "deploy":
        if kit != state["kit"]:
            raise Refused(f"{env} runs kit {state['kit']}, {commit[:12]} carries kit {kit}: run setup first")
        since = [f"{state['commit']}..{commit}"] if state["commit"] else ["-1", commit]
        notes = facts + "commits since the running one:\n" + run("git", "log", "--oneline", *since).decode()
        adopts = env == "production" and state["fragment"] != "unix" and not args.apply  # or resumes a half-done one
        deploy = deploy_lines(top, env, built, bound, args.restart)
        return deploy, notes + (flip(kit_module(parts), env, release=True) if adopts else "")
    if (repo := cfg["repo"].get(env)) is None:
        raise Refused(f"local.toml has no [repo] {env}")
    setup = setup_lines(top, env, built, expect, repo, args.keep_caddy)
    if args.apply:
        return setup, ""
    if args.reviewed_kit not in (None, kit):
        raise Refused(f"--reviewed-kit names another kit than {kit}, which {commit[:12]} carries")
    diff = kit_diff(installed(state)["setup"] if state["kit_commit"] else {}, parts["setup"])
    notes = f"kit {kit}; root code changed since the installed kit:\n{diff}files setup installs:\n"
    notes += "--keep-caddy: writes none of Caddy's files below; refuses if the host's differ\n" * args.keep_caddy
    if kit not in (state["kit"], args.reviewed_kit):  # its own relctl.py renders the list: run once it is read
        return setup, f"{notes}not listed until --reviewed-kit {kit}, since that runs its relctl.py here\n"
    return setup, notes + installs(kit_module(parts), env, repo, kit, state["caddyfile"])


def installed(state: dict[str, Any]) -> dict[str, dict[str, bytes]]:
    """The recorded kit_commit as archived, refused unless it carries the recorded kit."""
    _, parts, kit = build(state["kit_commit"] or "")
    if kit != state["kit"]:
        raise Refused(f"the recorded kit_commit carries kit {kit}, not the recorded kit {state['kit']}")
    return parts


def kit_diff(old: dict[str, bytes], new: dict[str, bytes]) -> str:
    """The kit's change in the bytes that run, which `build` holds to printable ASCII, tab and newline."""
    was, now = ({n: files[n].decode().split("\n") if n in files else [] for n in KIT} for files in (old, new))
    diff = (d for n in KIT for d in difflib.unified_diff(was[n], now[n], f"a/deploy/{n}", f"b/deploy/{n}", lineterm=""))
    return "".join(line + "\n" for line in diff)


def kit_module(parts: dict[str, dict[str, bytes]]) -> dict[str, Any]:
    """The kit's relctl, from archived bytes and under a name other than __main__; callers use only its renderers."""
    with tempfile.TemporaryDirectory() as tmp:
        (path := Path(tmp, "relctl.py")).write_bytes(parts["setup"]["relctl.py"])
        return runpy.run_path(str(path), run_name="relctl")


def flip(module: dict[str, Any], env: str, release: bool) -> str:
    """The change to the env's Caddy fragment when the release (or, with release False, legacy) takes over."""
    now, then = (module["fragment"](module["Env"](env), side).splitlines(True) for side in (not release, release))
    return "".join(difflib.unified_diff(now, then, "fragment now", "fragment after"))


def installs(module: dict[str, Any], env: str, repo: str, kit: str, caddyfile: str | None) -> str:
    """Each file setup writes, with its sha256, exactly as the kit's relctl renders it."""
    files = [*module["rendered"](module["Env"](env), repo, Path(OPT) / "kits" / kit).items()]
    if caddyfile == "legacy":  # Splitting today's single Caddyfile also writes production's fragment, on its old port.
        files.append(("production's fragment, from the split", module["fragment"](module["Env"]("production"), False)))
    return "".join(f"== {p} sha256 {sha(t.encode())}\n{t}" + "\n"[t.endswith("\n") :] for p, t in files)


def connect(cfg: dict[str, Any]) -> Any:
    # No client of the session, credential fetchers included, takes an endpoint from the environment or AWS config.
    core = botocore.session.Session()
    core.set_default_client_config(Config(ignore_configured_endpoint_urls=True))
    session = boto3.Session(botocore_session=core, profile_name=cfg["profile"], region_name=cfg["region"])
    if session.client("sts").get_caller_identity()["Account"] != cfg["account"]:
        raise Refused("the profile's account is not the one local.toml names")
    return session.client("ssm")


def send(cfg: dict[str, Any], env: str, action: str, script: str, probing: bool) -> int:
    limit = "30" if action in ("status", "size-probe") else "900"
    # Hardening: checked again on the exact bytes sent, not only at render.
    parameters = {"commands": [capped(script, probing and action == "size-probe")], "executionTimeout": [limit]}
    ssm = connect(cfg)
    try:
        sent = ssm.send_command(InstanceIds=[cfg["instance"]], DocumentName="AWS-RunShellScript", Parameters=parameters)
    except Exception as error:
        answer = getattr(error, "response", None)
        meta = answer.get("ResponseMetadata") if isinstance(answer, dict) else None
        # Only SendCommand's own 4xx to its first attempt shows nothing ran: botocore resends after a lost response or
        # a 5xx, and a credential refresh while it signs the resend fails as another operation.
        if (
            getattr(error, "operation_name", None) == "SendCommand"
            and isinstance(meta, dict)
            and meta.get("RetryAttempts") == 0
            and meta.get("HTTPStatusCode") in range(400, 500)
        ):
            raise Refused(f"Run Command refused the command: {code(error)}") from None
        unknown = "whether Run Command accepted the command is unknown: check its command history, then apply status"
        print(f"deployctl: {unknown}", file=sys.stderr)
        raise
    command = sent["Command"]["CommandId"]
    print(f"Run Command accepted command {command}", file=sys.stderr)
    record = {"command": command, "instance": cfg["instance"], "env": env, "action": action}
    (CACHE / "last-command.json").write_text(json.dumps({**record, "script": sha(script.encode())}) + "\n")
    deadline, invocation = time.monotonic() + 20 * 60, {"Status": "Pending"}
    while invocation["Status"] in ("Pending", "InProgress", "Delayed", "Cancelling"):
        if time.monotonic() > deadline:
            raise Refused(f"command {command} reached no final status in 20 minutes: apply status")
        time.sleep(3)
        try:
            invocation = ssm.get_command_invocation(CommandId=command, InstanceId=cfg["instance"])
        except Exception as error:
            if code(error) != "InvocationDoesNotExist":
                raise
    out = SECRET_SHAPES.sub("[redacted]", invocation.get("StandardOutputContent", ""))
    print(out, end="" if out.endswith("\n") else "\n")
    print(SECRET_SHAPES.sub("[redacted]", invocation.get("StandardErrorContent", "")), end="", file=sys.stderr)
    if invocation["Status"] != "Success":
        print(f"command {command} ended {invocation['Status']}", file=sys.stderr)
    if action == "deploy":  # whatever the result: a recovery restarts the earlier release on the config it finds
        try:
            with httpx.stream("POST", f"{URLS[env]}?wake", json={"tickets": []}, timeout=15) as answer:
                wake = str(answer.status_code)  # closed with its body unread
        except Exception as error:
            wake = f"no answer ({code(error)})"
        hint = "400, or 429 when busy, where the wait is on; 401 where it is off"
        print(f"POST {URLS[env]}?wake answered {wake}: {hint}", file=sys.stderr)
    found = [line.removeprefix("RESULT ") for line in out.splitlines() if line.startswith("RESULT ")]
    if not found or not isinstance(result := json.loads(found[-1]), dict):
        raise Refused(f"no RESULT line ({invocation['Status']}): the action was interrupted; apply status")
    ok = invocation["Status"] == "Success" and result.get("result") in ("ok", "deployed", "unchanged")
    if action == "status" and ok:
        (CACHE / f"{cfg['instance']}-{env}.json").write_text(json.dumps(host_state(cfg, env, result)) + "\n")
    answers = [] if ok and action == "deploy" else ["401"]  # only a deploy that succeeded is probed
    while answers[-1:] != ["401"] and len(answers) < 3:
        if answers:
            print(f"POST {URLS[env]} answered {answers[-1]}, attempt {len(answers)} of 3", file=sys.stderr)
            time.sleep(2)
        try:  # bodyless: Caddy then has no body to write after the headers, the write the app's early 401 can break
            answers.append(str(httpx.post(URLS[env], timeout=15).status_code))
        except httpx.HTTPError as error:
            answers.append(f"no answer ({code(error)})")
    if answers[-1] != "401":
        raise Refused(f"{URLS[env]} answered no anonymous POST with 401: {', '.join(answers)}")
    return 0 if ok else 1


def member(args: argparse.Namespace) -> tuple[str, str, str, dict[str, str] | None]:
    """The label, its key and owner parameters, and its owner record (None for issue --no-owner), checked once."""
    label, name, user = args.label or "", args.name or "", args.user_id or ""
    owned = USER_ID.fullmatch(user) and name.isprintable() and 0 < len(name) <= NAME_MAX
    alone = args.no_owner and args.action == "issue"
    mixed = (args.name, args.user_id) != (None, None) if alone else args.no_owner or not owned
    if not LABEL.fullmatch(label) or mixed:
        hint = ", or --no-owner" * (args.action == "issue")
        raise Refused(f"{args.action} needs --label, then --user-id and a --name of 1 to {NAME_MAX} characters{hint}")
    if label == COMMISSION and not alone:
        raise Refused(f"{COMMISSION} never takes an owner: issue it with --no-owner")
    if args.apply and args.target != args.env:
        raise Refused("--target must equal --env")
    key, owner = (f"{PREFIX[args.env]}/{tree}/{label}" for tree in ("client-keys", "owners"))
    return label, key, owner, None if alone else {"name": name, "user_id": user}


def holder(ssm: Any, name: str) -> tuple[Any, bool]:
    """The JSON in the String at `name`, read without decryption, and whether there is one."""
    try:
        return json.loads(ssm.get_parameter(Name=name, WithDecryption=False)["Parameter"]["Value"]), True
    except Exception as error:
        if code(error) != "ParameterNotFound":
            raise Refused(f"reading {name}: {code(error)}") from None
        return None, False


def exists(ssm: Any, key: str) -> bool:
    """Whether the parameter `key` exists, looked up by name: its value is never read."""
    named = [{"Key": "Name", "Option": "Equals", "Values": [key]}]
    try:
        pages = ssm.get_paginator("describe_parameters").paginate(ParameterFilters=named)
        return any(parameter["Name"] == key for page in pages for parameter in page["Parameters"])
    except Exception as error:
        raise Refused(f"looking up {key}: {code(error)}") from None


def issue(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    """Write a new agent key, and its owner unless --no-owner. The key is made in the call and goes only to SSM."""
    label, key, owner, record = member(args)
    if not args.apply:
        whose = f"{owner} = {json.dumps(record)}" if record else "none"
        print(f"would write in {cfg['account']} {cfg['region']}: {key} (a new SecureString); owner: {whose}")
        return 0
    ssm = connect(cfg)
    current, held = holder(ssm, owner)
    if held and (record is None or not isinstance(current, dict) or current.get("user_id") != args.user_id):
        raise Refused(f"{owner} names {'a' if record is None else 'another'} member; a label never changes hands")
    try:
        ssm.put_parameter(Name=key, Type="SecureString", Value=f"{label}.{secrets.token_urlsafe(32)}", Overwrite=False)
    except Exception as error:
        raise Refused(f"writing {key}: {code(error)}") from None
    try:
        if record is not None:
            ssm.put_parameter(Name=owner, Type="String", Value=json.dumps(record), Overwrite=held)
    except Exception as error:
        failed = code(error)
        try:
            ssm.delete_parameter(Name=key)
        except Exception as again:
            raise Refused(f"writing {owner}: {failed}; deleting {key} failed too ({code(again)}): delete it") from None
        raise Refused(f"writing {owner}: {failed}; {key} was deleted again") from None
    print(f"wrote {key} and {owner if record else 'no owner'} in {cfg['account']} {cfg['region']}")
    return 0


def own(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    """Write the owner of a label whose key exists, and nothing else: the key is looked up by name, never read."""
    _, key, owner, record = member(args)
    if not args.apply:
        print(f"would write in {cfg['account']} {cfg['region']}: {owner} = {json.dumps(record)}, if {key} exists")
        return 0
    ssm = connect(cfg)
    if not exists(ssm, key):
        raise Refused(f"{key} does not exist: a new label takes issue")
    current, held = holder(ssm, owner)
    if held and current != record:
        other = not isinstance(current, dict) or current.get("user_id") != args.user_id
        why = "another member; a label never changes hands" if other else "this member by another name"
        raise Refused(f"{owner} names {why}")
    try:
        if not held:
            ssm.put_parameter(Name=owner, Type="String", Value=json.dumps(record), Overwrite=False)
    except Exception as error:
        raise Refused(f"writing {owner}: {code(error)}") from None
    done = "already held it; nothing written" if held else f"written in {cfg['account']} {cfg['region']}"
    print(f"{owner} = {json.dumps(record)}: {done}; {key} untouched")
    return 0


def icon(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    """Give a label whose key exists one of the server's icons, or take its icon away, rewriting the whole map."""
    label, chosen = args.label or "", None if args.remove else args.icon
    if not LABEL.fullmatch(label) or args.remove == (args.icon is not None) or chosen not in (None, *ICONS):
        raise Refused(f"icon needs --label, then --remove or --icon with one of {' '.join(ICONS)}")
    if args.apply and args.target != args.env:
        raise Refused("--target must equal --env")
    name, key = f"{PREFIX[args.env]}/owners/{ICON_MAP}", f"{PREFIX[args.env]}/client-keys/{label}"
    change = f"{label} = {chosen}, if {key} exists and no other label holds it" if chosen else f"no icon for {label}"
    if not args.apply:
        print(f"would write in {cfg['account']} {cfg['region']}: {name} with {change}")
        return 0
    ssm = connect(cfg)
    if chosen and not exists(ssm, key):
        raise Refused(f"{key} does not exist: a new label takes issue")
    current, held = holder(ssm, name)
    if (table := icon_table(current) if held else {}) is None:
        raise Refused(f"{name} is not a map of labels to distinct icons; nothing written")
    if other := next((other for other, taken in table.items() if taken == chosen and other != label), None):
        raise Refused(f"{chosen} is the icon of {other}")
    after = {other: taken for other, taken in table.items() if other != label} | ({label: chosen} if chosen else {})
    value = json.dumps(after, sort_keys=True)
    if after == table:
        print(f"{name} = {value}: already so; nothing written")
        return 0
    try:
        ssm.put_parameter(Name=name, Type="String", Value=value, Overwrite=True)
    except Exception as error:
        raise Refused(f"writing {name}: {code(error)}") from None
    print(f"{name} = {value}: written in {cfg['account']} {cfg['region']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="deployctl", description=__doc__)
    actions = ("build", "status", "size-probe", "setup", "deploy", "teardown", "stop", "restore-legacy")
    p.add_argument("action", choices=(*actions, "issue", "own", "icon"))
    p.add_argument("--env", choices=list(PREFIX))
    p.add_argument("--target", choices=list(PREFIX), help="with --apply: must equal --env")
    p.add_argument("--script-sha", help="with --apply: the sha256 the dry-run printed")
    p.add_argument("--apply", action="store_true", help="send the script instead of printing it")
    p.add_argument("--no-owner", action="store_true", help="issue: a key no member owns")
    p.add_argument("--restart", action="store_true", help="deploy: switch even to the release that runs")
    p.add_argument("--keep-caddy", action="store_true", help="staging setup: refuse rather than change Caddy")
    p.add_argument("--reviewed-kit", help="setup dry run: list the files a new kit installs, which runs its relctl.py")
    p.add_argument("--remove", action="store_true", help="icon: the label keeps no icon of its own")
    p.add_argument("--icon", help="icon: one of the server's icons, held by no other label")
    p.add_argument("--bytes", type=int, help="size-probe, with no --commit: send a script of exactly this many bytes")
    uses = {"--commit": "build, setup, deploy, size-probe without --bytes", "--label": "issue, own, icon"}
    for flag in ("--commit", "--label", "--name", "--user-id"):
        p.add_argument(flag, help=uses.get(flag, "issue, own"))
    args = p.parse_args(argv)
    try:
        if args.bytes is not None and (args.action != "size-probe" or args.commit is not None):
            raise Refused("--bytes applies to size-probe only, without --commit")
        if args.commit is None and args.bytes is None and args.action in ("build", "size-probe", "setup", "deploy"):
            raise Refused(f"{args.action} needs --commit")
        if args.restart and args.action != "deploy":
            raise Refused("--restart applies to deploy only")
        if args.keep_caddy and (args.action, args.env) != ("setup", "staging"):
            raise Refused("--keep-caddy applies to a staging setup only")
        if args.reviewed_kit is not None and (args.action != "setup" or args.apply):
            raise Refused("--reviewed-kit applies to a setup dry run only")
        if args.action == "build":
            commit, parts, kit = built = build(args.commit)
            sizes, over = widest(built), "the widest target is over"
            print(f"commit {commit} kit {kit}\nscript bytes for the widest target, a region of 32 characters at most:")
            print(f"{sizes}; cap {MAX_SCRIPT}: {over if max(sizes.values()) > MAX_SCRIPT else 'every target fits'}")
            listing = [f"  {sha(d)}  {len(d):>7}  {a}: {n}" for a, p in parts.items() for n, d in sorted(p.items())]
            print("\n".join(listing))
            return 0 if max(sizes.values()) <= MAX_SCRIPT else 1
        if args.env is None:
            raise Refused(f"{args.action} needs --env")
        if args.action in {"production": ("teardown", "stop"), "staging": ("restore-legacy",)}[args.env]:
            raise Refused(f"{args.action} does not take --env {args.env}")
        cfg = load_local(ROOT / "deploy" / "local.toml")
        if writer := {"issue": issue, "own": own, "icon": icon}.get(args.action):
            return writer(cfg, args)
        body, notes = render(cfg, args)
        digest = sha((script := capped("\n".join(body) + "\n", args.bytes is not None)).encode())
        if not args.apply:
            print(f"{script}---\n{notes}script sha256 {digest}")
            return 0
        if args.target != args.env or args.script_sha != digest:
            raise Refused("--apply needs --target equal to --env and --script-sha equal to this script's sha256")
        CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
        return send(cfg, args.env, args.action, script, args.bytes is not None)
    except Refused as refusal:
        print(f"deployctl: {refusal}", file=sys.stderr)
        return 2
    except Exception as error:
        print(f"deployctl: {code(error)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
