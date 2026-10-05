#!/usr/bin/env python3
"""Idempotent installer for the isolated Signal Desk member assistant.

By default this installs/updates code and read-only tools while requiring the
member gateway to remain inactive. Pass --allow-active-gateway only for later
maintenance after an approved channel cutover.
"""

from __future__ import annotations

import argparse
import grp
import os
import pwd
import secrets
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CODE_DEST = Path("/opt/signaldesk-member-tools/deploy/member_assistant")
PROFILE = Path("/var/lib/signaldesk-member/hermes")
WORKSPACE = Path("/var/lib/signaldesk-member/workspace")
SYSTEMD = Path("/etc/systemd/system")
ETC = Path("/etc/signaldesk-member")
INPUTS = Path("/var/lib/signaldesk-member-input")
SOURCE_DATA = Path("/opt/signal-desk-data")


def run(*args: str) -> None:
    subprocess.run(args, check=True)


def service_active(name: str) -> bool:
    return subprocess.run(
        ["systemctl", "is-active", "--quiet", name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0


def ensure_user(name: str, home: Path) -> pwd.struct_passwd:
    try:
        account = pwd.getpwnam(name)
    except KeyError:
        run("useradd", "--system", "--home-dir", str(home), "--create-home", "--shell", "/usr/sbin/nologin", name)
        account = pwd.getpwnam(name)
    if account.pw_shell not in {"/usr/sbin/nologin", "/sbin/nologin"}:
        raise SystemExit(f"refusing account with login shell: {name}")
    return account


def atomic_write(path: Path, content: str, mode: int, uid: int, gid: int) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(content, encoding="utf-8")
    os.chmod(temporary, mode)
    os.chown(temporary, uid, gid)
    os.replace(temporary, path)


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line and not line.lstrip().startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    return values


def env_text(values: dict[str, str]) -> str:
    return "".join(f"{key}={value}\n" for key, value in sorted(values.items()))


def install_file(source: Path, destination: Path, mode: int, uid: int = 0, gid: int = 0) -> None:
    if not source.is_file():
        raise SystemExit(f"required install source missing: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.install")
    shutil.copyfile(source, temporary)
    os.chmod(temporary, mode)
    os.chown(temporary, uid, gid)
    os.replace(temporary, destination)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--auth-source", help="one-time OpenAI Codex auth.json source")
    parser.add_argument("--allow-active-gateway", action="store_true")
    args = parser.parse_args()

    if os.geteuid() != 0:
        raise SystemExit("root required")
    if service_active("signaldesk-member.service") and not args.allow_active_gateway:
        raise SystemExit("member gateway is active; rerun only with --allow-active-gateway after approved cutover")

    tools_user = ensure_user("signaldesk-member-tools", Path("/var/lib/signaldesk-member-tools"))
    member_user = ensure_user("signaldesk-member", Path("/var/lib/signaldesk-member"))
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = Path(f"/var/backups/signaldesk-member/{timestamp}")
    backup.mkdir(parents=True, exist_ok=False)
    for path in [CODE_DEST, PROFILE / "config.yaml", PROFILE / "SOUL.md"]:
        if path.exists():
            target = backup / path.name
            shutil.copytree(path, target) if path.is_dir() else shutil.copy2(path, target)

    if service_active("signaldesk-member-tools.service"):
        run("systemctl", "stop", "signaldesk-member-tools.service")

    CODE_DEST.mkdir(parents=True, exist_ok=True)
    os.chown(CODE_DEST, 0, 0)
    os.chmod(CODE_DEST, 0o755)
    for name in [
        "__init__.py", "member_auth.py", "member_store.py", "mcp_server.py",
        "publish_inputs.py", "install_member.py", "audit_member.py",
    ]:
        install_file(HERE / name, CODE_DEST / name, 0o644)

    PROFILE.mkdir(parents=True, exist_ok=True)
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    for directory in [PROFILE, WORKSPACE]:
        os.chown(directory, member_user.pw_uid, member_user.pw_gid)
        os.chmod(directory, 0o700)
    install_file(HERE / "member-config.yaml", PROFILE / "config.yaml", 0o600, member_user.pw_uid, member_user.pw_gid)
    install_file(HERE / "member-SOUL.md", PROFILE / "SOUL.md", 0o600, member_user.pw_uid, member_user.pw_gid)

    auth_destination = PROFILE / "auth.json"
    if args.auth_source:
        if auth_destination.exists():
            raise SystemExit("auth.json already exists; refusing implicit credential replacement")
        install_file(Path(args.auth_source), auth_destination, 0o600, member_user.pw_uid, member_user.pw_gid)
    if not auth_destination.is_file():
        raise SystemExit("member auth.json is missing; provide --auth-source on first install")
    os.chown(auth_destination, member_user.pw_uid, member_user.pw_gid)
    os.chmod(auth_destination, 0o600)

    ETC.mkdir(parents=True, exist_ok=True)
    os.chown(ETC, 0, 0)
    os.chmod(ETC, 0o700)
    tool_env_path = ETC / "tools.env"
    token = read_env(tool_env_path).get("SIGNALDESK_MCP_TOKEN", "")
    if len(token) < 32:
        token = secrets.token_urlsafe(48)
    atomic_write(tool_env_path, env_text({"SIGNALDESK_MCP_TOKEN": token}), 0o600, 0, 0)
    member_env_path = PROFILE / ".env"
    member_env = read_env(member_env_path)
    member_env["SIGNALDESK_MCP_TOKEN"] = token
    member_env.update({
        "WHATSAPP_ENABLED": "true",
        "WHATSAPP_MODE": "bot",
        "WHATSAPP_DM_POLICY": "pairing",
        "WHATSAPP_GROUP_POLICY": "allowlist",
        "WHATSAPP_ALLOW_ALL_USERS": "false",
        "WHATSAPP_FORWARD_OWNER_MESSAGES": "false",
    })
    member_env.pop("WHATSAPP_GROUP_ALLOWED_USERS", None)
    atomic_write(member_env_path, env_text(member_env), 0o600, member_user.pw_uid, member_user.pw_gid)

    platforms_dir = PROFILE / "platforms"
    whatsapp_dir = platforms_dir / "whatsapp"
    whatsapp_session = whatsapp_dir / "session"
    for directory in [platforms_dir, whatsapp_dir]:
        directory.mkdir(parents=True, exist_ok=True)
        os.chown(directory, member_user.pw_uid, member_user.pw_gid)
        os.chmod(directory, 0o700)
    if whatsapp_session.exists():
        for path in [whatsapp_session, *whatsapp_session.rglob("*")]:
            os.chown(path, member_user.pw_uid, member_user.pw_gid)
            os.chmod(path, 0o700 if path.is_dir() else 0o600)

    INPUTS.mkdir(parents=True, exist_ok=True)
    os.chown(INPUTS, 0, tools_user.pw_gid)
    os.chmod(INPUTS, 0o750)
    for source_name in ["signals.json", "team_ideas.json"]:
        source = SOURCE_DATA / source_name
        if source.stat().st_uid != 0 or source.stat().st_mode & 0o002:
            raise SystemExit(f"untrusted source owner/mode: {source}")

    for name in [
        "signaldesk-member-tools.service",
        "signaldesk-member-publish.service",
        "signaldesk-member-publish.path",
        "signaldesk-member.service",
    ]:
        install_file(HERE / name, SYSTEMD / name, 0o644)

    run("systemctl", "daemon-reload")
    run("systemctl", "start", "signaldesk-member-publish.service")
    run("systemctl", "enable", "--now", "signaldesk-member-publish.path")
    run("systemctl", "enable", "--now", "signaldesk-member-tools.service")
    if not args.allow_active_gateway:
        run("systemctl", "disable", "signaldesk-member.service")

    print(f"installed backup={backup}")
    print("mcp_token=stored_not_printed")
    print(f"member_gateway={'active-approved' if service_active('signaldesk-member.service') else 'inactive'}")


if __name__ == "__main__":
    main()
