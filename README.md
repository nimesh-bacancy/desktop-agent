# WorkPulse Desktop Agent

This is the desktop tracking agent for the HRMS platform. It monitors user activity (clicks, keystrokes), active window titles (for app usage breakdown), and captures periodic screenshots.

## Important: Where to run this?
- **CLIENT-SIDE ONLY**: This agent must be run on the **employee's local machine** (laptop/workstation).
- **DO NOT** run this on the backend server. The agent sends data *to* the server via APIs.
- See **[DEPLOYMENT.md](DEPLOYMENT.md)** for server vs desktop, headless mode, and troubleshooting.

## Supported Platforms
- **Windows**: Full support (win32gui)
- **Linux**: Full support (python-xlib)
- **macOS**: Full support (osascript); requires Accessibility permission

---

## API URL
The backend uses versioned routes (`/api/v1/...`). Set the **Backend API URL** to include the path, e.g. `https://your-server.com/api/v1` or `http://localhost:8001/api/v1`.

---

## Sharing & Building (avoiding virus false positives)

The agent uses keyboard/mouse monitoring and screenshots—behaviors that antivirus software often flags as suspicious. **PyInstaller-built .exe/.app files commonly trigger false positives.**

### Recommended: Share via Git
- Push the agent code to a repo (GitHub, GitLab) and share the URL.
- Users clone and build on their own machine. No email attachments or zip files = less likely to be blocked.
  ```bash
  git clone <your-repo-url>
  cd agent
  ```

### Option A: Run from source (no .exe)
- Users install Python and dependencies, then run `python main.py`. No executable = no exe scanning.
- Best for internal/trusted users who are okay installing Python.

### Option B: Build on each platform
- Build **on the target OS**—a Windows build must be done on Windows; Mac build on Mac.
- Same `WorkPulseAgent.spec` works on all platforms (certifi path is resolved at build time).

### Reducing false positives for built executables
1. **Code signing** (most effective): Sign the .exe (Windows) or .app (Mac) with a proper certificate. Users see a verified publisher. Costs ~$100–400/year.
2. **Whitelisting**: Submit builds to [VirusTotal](https://virustotal.com) and to vendor whitelisting (e.g. Microsoft Security Intelligence).
3. **Use CI**: Build in GitHub Actions on each OS; users download from the Actions artifact. Some AV still flags, but the source is visible.

---

## Setup & Run (from source)

1. **Install Python 3.8+** on the local machine.
2. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```
3. **Run the agent** (GUI with login):
   ```bash
   python main.py
   ```
   Or headless: `python main.py <API_URL> <JWT_TOKEN> <ATTENDANCE_ID>`

---

## Building executables

### Linux
```bash
pip install -r requirements.txt pyinstaller
./build.sh
# Output: dist/WorkPulseAgent
```

### Windows
```powershell
pip install -r requirements.txt pyinstaller
pyinstaller WorkPulseAgent.spec
# Output: dist\WorkPulseAgent.exe
```

### macOS
```bash
pip install -r requirements.txt pyinstaller
pyinstaller WorkPulseAgent.spec
# Output: dist/WorkPulseAgent
# Grant Accessibility permission in System Preferences if prompted
```

---

## Features (Time Doctor–style tracking)
- **OS-level activity**: Tracks app name, window title, and browser tab URL.
- **All apps**: Chrome, VS Code, Slack, Postman, Excel, etc. — any focused application.
- **Browser details** (macOS): Active tab URL and title for Chrome, Safari, Firefox, Edge.
- **Pulse interval**: Sends activity every 15 seconds for finer granularity.
- **Smart screenshots**: Captures screen every 5–10 minutes when active.
- **Robust delivery**:
  - **Offline queue**: Pulses and screenshots queued in SQLite when network fails.
  - **Retry with backoff**: 3 attempts with exponential backoff for API calls.
  - **Auto-sync**: Queued data sent when connection is restored.
- **Privacy control**: Use the **System Tray icon** to stop or exit at any time.
