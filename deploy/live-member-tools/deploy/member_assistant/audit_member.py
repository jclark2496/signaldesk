#!/usr/bin/env python3
"""Post-install security and functionality audit for Signal Desk member."""

from __future__ import annotations

import asyncio
import argparse
import json
import os
import pwd
import stat
import subprocess
import time
from pathlib import Path

import httpx
import yaml
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

PROFILE = Path("/var/lib/signaldesk-member/hermes")
GROUP_JID = os.environ.get("SIGNALDESK_WHATSAPP_GROUP_JID", "000000000000000000@g.us")


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print(f"PASS {message}")


def active(unit: str) -> bool:
    return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0


def env_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and not line.lstrip().startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def assert_file(path: Path, uid: int, gid: int, mode: int) -> None:
    info = path.stat()
    check(stat.S_ISREG(info.st_mode), f"regular file {path}")
    check((info.st_uid, info.st_gid) == (uid, gid), f"owner {path}")
    check(stat.S_IMODE(info.st_mode) == mode, f"mode {oct(mode)} {path}")


async def mcp_audit(token: str) -> None:
    url = "http://127.0.0.1:8332/mcp"
    response = None
    for _ in range(50):
        try:
            response = httpx.post(
                url,
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                timeout=2,
            )
            break
        except httpx.ConnectError:
            time.sleep(0.2)
    check(response is not None, "MCP service became ready")
    assert response is not None
    check(response.status_code == 401, "unauthenticated MCP request rejected")
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = sorted(tool.name for tool in tools.tools)
            check(names == ["get_signaldesk_ticker", "list_signaldesk_board", "list_team_ideas"], "exact MCP tool allowlist")
            result = await session.call_tool("get_signaldesk_ticker", {"ticker": "AVGO"})
            payload = result.structuredContent
            if not payload:
                text = getattr(result.content[0], "text", None)
                if not isinstance(text, str):
                    raise AssertionError("MCP tool did not return a text payload")
                print("PASS MCP tool returned text payload")
                payload = json.loads(text)
            payload = payload.get("result", payload)
            check(payload["actionability"]["actionable"] is False, "live AVGO output fails closed")
            check(payload["quality_gate"]["active_buy_allowed"] is False, "live active-buy flag forced false")
            check(payload["trade_plan"]["withheld"] is True, "live trade plan withheld")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--expect-active", action="store_true")
    args = parser.parse_args()
    check(os.geteuid() == 0, "audit runs as root")
    tools_user = pwd.getpwnam("signaldesk-member-tools")
    member_user = pwd.getpwnam("signaldesk-member")
    check(tools_user.pw_shell.endswith("nologin"), "tools account has nologin shell")
    check(member_user.pw_shell.endswith("nologin"), "member account has nologin shell")
    check(active("signaldesk-member-tools.service"), "member tools service active")
    check(active("signaldesk-member-publish.path"), "snapshot publisher watch active")
    member_active = active("signaldesk-member.service")
    if args.expect_active:
        check(member_active, "member gateway active after cutover")
        gateway_lines = (PROFILE / "logs" / "gateway.log").read_text(errors="replace").splitlines()
        last_start = max(i for i, line in enumerate(gateway_lines) if "Starting Hermes Gateway" in line)
        current_start = gateway_lines[last_start:]
        check(any("whatsapp connected" in line.lower() for line in current_start), "current WhatsApp bridge connected")
        check(any("Gateway running with 1 platform(s)" in line for line in current_start), "exactly one messaging platform active")
        check(not any("No adapter available" in line for line in current_start), "current startup has no missing adapter")
    else:
        check(not member_active, "member gateway remains inactive before cutover")

    assert_file(Path("/etc/signaldesk-member/tools.env"), 0, 0, 0o600)
    assert_file(PROFILE / ".env", member_user.pw_uid, member_user.pw_gid, 0o600)
    assert_file(PROFILE / "auth.json", member_user.pw_uid, member_user.pw_gid, 0o600)
    assert_file(PROFILE / "config.yaml", member_user.pw_uid, member_user.pw_gid, 0o600)
    for name in ["signals.json", "team_ideas.json"]:
        assert_file(Path("/var/lib/signaldesk-member-input") / name, 0, tools_user.pw_gid, 0o640)

    tool_env = env_values(Path("/etc/signaldesk-member/tools.env"))
    member_env = env_values(PROFILE / ".env")
    token = tool_env.get("SIGNALDESK_MCP_TOKEN", "")
    check(len(token) >= 32, "MCP credential length")
    check(member_env.get("SIGNALDESK_MCP_TOKEN") == token, "gateway and MCP credentials match")
    check(member_env.get("WHATSAPP_DM_POLICY") == "pairing", "bridge forwards inbound for policy evaluation")
    check(member_env.get("WHATSAPP_GROUP_POLICY") == "allowlist", "WhatsApp group policy is allowlist")
    group_participants = {item.strip() for item in member_env.get("WHATSAPP_ALLOWED_USERS", "").split(",") if item.strip()}
    check(bool(group_participants), "WhatsApp participant allowlist configured")
    check(GROUP_JID not in group_participants and "*" not in group_participants, "participant allowlist has no group JID or wildcard")
    check("WHATSAPP_GROUP_ALLOWED_USERS" not in member_env, "no unsupported WhatsApp group-user env setting")
    check(member_env.get("WHATSAPP_ALLOW_ALL_USERS") not in {"1", "true", "*"}, "no WhatsApp wildcard access")
    check(member_env.get("WHATSAPP_FORWARD_OWNER_MESSAGES") != "true", "owner/self messages cannot trigger the bot")

    config = yaml.safe_load((PROFILE / "config.yaml").read_text(encoding="utf-8"))
    whatsapp = config.get("whatsapp", {})
    check(whatsapp.get("dm_policy") == "allowlist", "Python WhatsApp DMs restricted to exact allowlist")
    check(whatsapp.get("unauthorized_dm_behavior") == "ignore", "unauthorized WhatsApp DMs ignored")
    check(whatsapp["group_policy"] == "allowlist", "config group policy allowlist")
    check(whatsapp["group_allow_from"] == [GROUP_JID], "config exact group allowlist")
    check("*" not in whatsapp["group_allow_from"], "config has no wildcard group")
    check(config["platform_toolsets"]["whatsapp"] == [], "WhatsApp native toolsets empty")
    check(config["plugins"]["enabled"] == ["whatsapp-platform"], "only WhatsApp platform plugin enabled")
    gateway = config["gateway"]
    check(gateway["group_sessions_per_user"] is True, "group sessions isolated per participant")
    check(gateway["thread_sessions_per_user"] is True, "thread sessions isolated per participant")
    check(gateway["max_concurrent_sessions"] == 2, "concurrent session cap is two")
    check(gateway["max_inbound_media_bytes"] == 5 * 1024 * 1024, "inbound media capped at 5 MiB")
    check(gateway["session_store_max_age_days"] == 30, "session routing retention capped at 30 days")

    session = PROFILE / "platforms" / "whatsapp" / "session"
    if session.exists():
        info = session.stat()
        check((info.st_uid, info.st_gid) == (member_user.pw_uid, member_user.pw_gid), "WhatsApp session owner")
        check(stat.S_IMODE(info.st_mode) == 0o700, "WhatsApp session mode 0700")
        session_files = [path for path in session.rglob("*") if path.is_file()]
        check(bool(session_files), "WhatsApp session contains credentials")
        check(
            all(
                (path.stat().st_uid, path.stat().st_gid) == (member_user.pw_uid, member_user.pw_gid)
                and stat.S_IMODE(path.stat().st_mode) == 0o600
                for path in session_files
            ),
            "all WhatsApp session files are member-owned mode 0600",
        )
    else:
        print("PASS WhatsApp session not paired yet")

    pid = subprocess.check_output(["systemctl", "show", "-p", "MainPID", "--value", "signaldesk-member-tools.service"], text=True).strip()
    probe = subprocess.run([
        "nsenter", "-t", pid, "-m", "--", "sh", "-c",
        "test -r /var/lib/signaldesk-member-input/signals.json && ! test -r /opt/signal-desk-data/signals.json",
    ])
    check(probe.returncode == 0, "tools mount namespace exposes staged inputs only")
    asyncio.run(mcp_audit(token))
    print("AUDIT_OK gateway_active" if args.expect_active else "AUDIT_OK gateway_not_enabled")


if __name__ == "__main__":
    main()
