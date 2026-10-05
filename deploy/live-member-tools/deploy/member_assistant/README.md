# Signal Desk Member Tools

This directory contains the first least-privilege capability surface for the member-facing Signal Desk assistant. It is intentionally read-only.

## Exposed MCP tools

- `list_signaldesk_board(section, limit)` — Core, On Deck, Day, Swing, Avoid, or all current records.
- `get_signaldesk_ticker(ticker)` — bounded decision, quality gate, plan, risk/reward, smart-money summary, and source links copied from the current feed.
- `list_team_ideas(limit)` — review queue only; never promoted into trade-ready lists.

The service cannot write files, start refreshes, run commands, browse, deploy, or call an LLM. It accepts no caller-supplied paths and refuses non-loopback binding.

## Local verification

From the repository root:

```bash
python3 -m unittest tests.test_member_assistant -v
python3 -m compileall -q deploy/member_assistant tests/test_member_assistant.py
```

Local server using the current repository feed:

```bash
PYTHONPATH=. \
SIGNALDESK_SIGNALS_PATH="$PWD/web/signals.json" \
SIGNALDESK_TEAM_IDEAS_PATH="$PWD/team_ideas.example.json" \
python3 deploy/member_assistant/mcp_server.py
```

The MCP endpoint is `http://127.0.0.1:8332/mcp`.

## Production file map

- Code: `/opt/signaldesk-member-tools/`
- Unit: `/etc/systemd/system/signaldesk-member-tools.service`
- Read-only inputs: `/opt/signal-desk-data/signals.json` and `/opt/signal-desk-data/team_ideas.json`
- Listener: `127.0.0.1:8332`
- Runtime identity: dedicated `signaldesk-member-tools` nologin user
- Member Hermes home: `/var/lib/signaldesk-member/hermes`
- Member gateway unit: `/etc/systemd/system/signaldesk-member.service` (installed disabled until a messaging platform is paired)

Do not add credentials to this directory. The member Hermes gateway is a separate `signaldesk-member` OS identity and connects over loopback MCP. The tools service is enabled only after deployment verification; the messaging gateway remains disabled until channel pairing is complete.
