# WorkPulse Agent – Deployment Guide

## Where to Run the Agent

| Scenario | Works? | Notes |
|----------|--------|-------|
| **Employee's laptop/desktop** | Yes | Intended use. Full tracking: app usage, screenshots, keystrokes, clicks. |
| **Remote desktop (VDI, Citrix, RDP)** | Yes | Run on the *session* where the user works. Same machine they use daily. |
| **Backend server (headless Linux)** | Degraded | Sends heartbeat pulses only. No app names, no screenshots, no keystroke/click tracking. Use for testing or when desktop install isn't possible. |
| **SSH to server (no display)** | Headless mode | Use headless args: `python main.py <API_URL> <TOKEN> <ATT_ID>`. Sends heartbeat only. Or use `xvfb-run python main.py` for full GUI. |

## Quick Start (Desktop)

1. Install Python 3.8+ and dependencies: `pip install -r requirements.txt`
2. Run: `python main.py`
3. Log in with your HRMS credentials
4. Clock in via the web app – the agent will start tracking
5. Leave it running (tray icon on desktop, or in background)

## Headless Mode (Server / No GUI)

When you must run on a server (e.g. for testing):

```bash
python main.py "https://your-api.com/api/v1" "YOUR_JWT_TOKEN" ATTENDANCE_ID
```

- **API_URL**: Backend base URL (e.g. `https://hrms.example.com/api/v1`)
- **JWT_TOKEN**: Valid access token for the user
- **ATTENDANCE_ID**: Active attendance record ID (from clock-in)

**Limitations in headless mode:**
- No screenshots (no display)
- No app/window detection
- No keystroke/click counts
- Sends heartbeat pulses only – shows as "connected" with basic active time

**Getting a token:**
- Log in via the web app and use the browser devtools (Network tab) to copy the `Authorization: Bearer <token>` value, or
- Use the auth API: `POST /api/v1/auth/token` with username/password

## If Agent Shows "Disconnected"

1. **Check WorkPulse.log** – Look for `Pulse 401`, `fetch_attendance failed`, `Pulse 404`
2. **Token expired** – Re-login; use "Remember me" so the agent can refresh
3. **Clock-in** – Agent only tracks when you're clocked in
4. **Network** – Ensure the agent can reach the API URL
5. **Run on desktop** – For full features, run on the employee's workstation, not a headless server

## Troubleshooting

| Symptom | Likely cause |
|---------|--------------|
| Zero usage / no app names | Running without display, or listeners failed (see log: "Listeners failed to start") |
| Auto-disconnect | Token expired (401), network issues, or clocked out on server |
| No screenshots | DISPLAY not set, or S3 not configured on backend |
| Tk/display error | No X/Wayland. Use `DISPLAY=:0` if an X server is running, or run on a machine with a desktop |
