import sys
import os
import atexit
import signal
import logging
import logging.handlers
from typing import Optional
import time
import json
import re
import random
import threading
import requests
import socket
import tempfile

try:
    import certifi
    SSL_VERIFY = certifi.where()
except ImportError:
    SSL_VERIFY = True
import shutil
import tkinter as tk
from tkinter import messagebox, ttk
from datetime import datetime
import subprocess
from pynput import mouse, keyboard
import mss
import queue
import psutil  # Available on all platforms

try:
    import pystray
    from PIL import Image
    HAS_TRAY = True
except Exception:
    HAS_TRAY = False

# Platform-specific imports
if sys.platform == "win32":
    import win32gui
    import win32process
if sys.platform == "linux":
    try:
        from Xlib import X, display as XDisplay
        from Xlib.ext import res
        HAS_XLIB = True
    except ImportError:
        HAS_XLIB = False

try:
    _agent_dir = os.path.dirname(os.path.abspath(__file__))
    if _agent_dir not in sys.path:
        sys.path.insert(0, _agent_dir)
    import storage as _storage_mod
    init_queue = _storage_mod.init_queue
    enqueue_pulse = _storage_mod.enqueue_pulse
    enqueue_screenshot = _storage_mod.enqueue_screenshot
    get_pending_pulses = _storage_mod.get_pending_pulses
    get_pending_screenshots = _storage_mod.get_pending_screenshots
    remove_pulse = _storage_mod.remove_pulse
    remove_screenshot = _storage_mod.remove_screenshot
    increment_pulse_retry = _storage_mod.increment_pulse_retry
    increment_screenshot_retry = _storage_mod.increment_screenshot_retry
    queue_counts = _storage_mod.queue_counts
    HAS_STORAGE = True
except ImportError:
    HAS_STORAGE = False

# ─── Timers ───────────────────────────────────────────────────────────────────
PULSE_INTERVAL   = 15    # seconds between regular heartbeat pulses
STATUS_INTERVAL  = 30    # seconds between clock-in status checks
DRAIN_INTERVAL   = 60    # seconds between offline queue drain attempts
SCREENSHOT_MIN   = 5 * 60
SCREENSHOT_MAX   = 10 * 60
IDLE_MIN         = 3 * 60
IDLE_MAX         = 5 * 60
# ─────────────────────────────────────────────────────────────────────────────

def setup_logging(base_dir: str = ""):
    log_file = os.path.join(base_dir or "", "WorkPulse.log") if base_dir else "WorkPulse.log"
    if getattr(sys, 'frozen', False):
        log_file = os.path.join(os.path.dirname(sys.executable), "WorkPulse.log")

    # Rotate at 5 MB, keep 3 backups
    handler = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter('[%(asctime)s] %(levelname)s %(message)s'))

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(handler)
    logging.info("--- WorkPulse Agent Started ---")


# ─── Login Dialog ─────────────────────────────────────────────────────────────
class LoginDialog:
    def __init__(self, on_login_success, root: Optional[tk.Tk] = None):
        self.on_login_success = on_login_success
        self.root = root if root is not None else tk.Tk()
        self.root.title("WorkPulse - Login")
        self.root.geometry("400x350")
        self.root.resizable(False, False)

        style = ttk.Style()
        style.configure("TLabel", font=("Helvetica", 10))
        style.configure("TButton", font=("Helvetica", 10, "bold"), padding=6)

        frame = ttk.Frame(self.root, padding="30")
        frame.pack(expand=True, fill="both")

        ttk.Label(frame, text="WorkPulse Desktop Agent",
                  font=("Helvetica", 14, "bold"), foreground="#4f46e5").pack(pady=(0, 20))

        ttk.Label(frame, text="Backend API URL:").pack(anchor="w")
        self.api_entry = ttk.Entry(frame, width=40)
        # Default to localhost for local dev; use production URL for deployed backend
        default_url = "https://api.projectsoftware.com/api/v1"
        self.api_entry.insert(0, default_url)
        self.api_entry.pack(pady=(0, 10))

        ttk.Label(frame, text="Email Address:").pack(anchor="w")
        self.email_entry = ttk.Entry(frame, width=40)
        self.email_entry.pack(pady=(0, 10))

        ttk.Label(frame, text="Password:").pack(anchor="w")
        self.pass_entry = ttk.Entry(frame, width=40, show="*")
        self.pass_entry.pack(pady=(0, 20))

        self.login_btn = ttk.Button(frame, text="LOGIN", command=self.handle_login)
        self.login_btn.pack(fill="x")

    def handle_login(self):
        api_url  = self.api_entry.get().strip()
        email    = self.email_entry.get().strip()
        password = self.pass_entry.get().strip()

        if not (api_url and email and password):
            messagebox.showerror("Error", "All fields are required")
            return

        self.login_btn.config(state="disabled", text="Authenticating...")
        self.root.update()

        temp_agent = DesktopAgent(api_url=api_url, email=email, password=password)
        if temp_agent.login():
            att_id, _ = temp_agent.fetch_current_attendance_id()
            if att_id:
                temp_agent.attendance_id = att_id
                temp_agent.save_config()
                temp_agent.setup_autostart()
                self.on_login_success(temp_agent)
                self.root.withdraw()
            else:
                messagebox.showerror(
                    "Not Clocked In",
                    "Logged in, but no active Clock-In found.\nPlease clock in via the web app first."
                )
                self.login_btn.config(state="normal", text="LOGIN")
        else:
            messagebox.showerror("Login Failed", "Invalid URL, email, or password.")
            self.login_btn.config(state="normal", text="LOGIN")

    def run(self):
        self.root.mainloop()


# ─── Idle Alert Dialog ────────────────────────────────────────────────────────
class IdleAlertDialog(tk.Toplevel):
    TIMEOUT = 60

    def __init__(self, parent, on_response):
        super().__init__(parent)
        self.on_response = on_response
        self._responded = False
        self.seconds_left = self.TIMEOUT

        self.title("WorkPulse - Inactivity Check")
        self.geometry("400x500")
        self.resizable(False, False)
        self.attributes("-topmost", True)
        self.configure(bg="white")
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", lambda: self.respond(False))

        tk.Label(self, text="Hi. It seems kind of quiet.\nAre you still working?",
                 font=("Helvetica", 16, "bold"), bg="white", justify="center").pack(pady=(40, 10))
        tk.Label(self, text="Clicking or typing anywhere means you're working",
                 font=("Helvetica", 10), fg="#6b7280", bg="white").pack(pady=(0, 30))

        self.canvas = tk.Canvas(self, width=200, height=200, bg="white", highlightthickness=0)
        self.canvas.pack()
        self.canvas.create_oval(20, 20, 180, 180, outline="#f3f4f6", width=8)
        self.circle = self.canvas.create_arc(20, 20, 180, 180, start=90, extent=359,
                                             outline="#10b981", width=8, style="arc")
        self.timer_label = self.canvas.create_text(100, 100, text=str(self.TIMEOUT),
                                                   font=("Helvetica", 40, "bold"), fill="#10b981")
        btn_frame = tk.Frame(self, bg="white")
        btn_frame.pack(pady=40)

        tk.Button(btn_frame, text="NOT WORKING", font=("Helvetica", 10, "bold"),
                  fg="#9ca3af", bg="white", relief="flat", cursor="hand2",
                  padx=20, pady=10, command=lambda: self.respond(False)).pack(side="left", padx=10)
        tk.Button(btn_frame, text="WORKING", font=("Helvetica", 10, "bold"),
                  fg="white", bg="#10b981", activebackground="#059669",
                  relief="flat", cursor="hand2",
                  padx=30, pady=10, command=lambda: self.respond(True)).pack(side="left", padx=10)

        self._tick()
        # Ensure dialog appears on top (works when main window is withdrawn for tray)
        self.after_idle(lambda: (self.lift(), self.attributes("-topmost", True), self.focus_force()))

    def _tick(self):
        if self._responded:
            return
        if self.seconds_left > 0:
            self.seconds_left -= 1
            extent = (self.seconds_left / self.TIMEOUT) * 359
            self.canvas.itemconfig(self.circle, extent=extent)
            self.canvas.itemconfig(self.timer_label, text=str(self.seconds_left))
            self.after(1000, self._tick)
        else:
            self.respond(False)

    def respond(self, is_working: bool):
        if self._responded:
            return
        self._responded = True
        self.on_response(is_working)
        try:
            self.destroy()
        except Exception:
            pass


# ─── Desktop Agent ────────────────────────────────────────────────────────────
class DesktopAgent:
    def __init__(self, api_url: Optional[str] = None, token: Optional[str] = None,
                 attendance_id: Optional[int] = None, email: Optional[str] = None,
                 password: Optional[str] = None):
        if getattr(sys, 'frozen', False):
            base_dir = os.path.dirname(sys.executable)
        else:
            base_dir = os.path.dirname(os.path.abspath(__file__))
        self.base_dir = base_dir
        self.config_path = os.path.join(base_dir, "config.json")

        self.api_url: Optional[str] = api_url or "https://api.projectsoftware.com/api/v1"
        self.token: Optional[str] = None
        self.attendance_id: Optional[int] = None
        self.email: Optional[str] = None
        self.password: Optional[str] = None

        self.load_config(api_url, token, attendance_id, email, password)
        if self.api_url:
            self.api_url = str(self.api_url).rstrip('/')

        self.is_running = False

        # Counters (reset after each pulse that succeeds)
        self.keystrokes = 0
        self.clicks = 0
        self._counter_lock = threading.Lock()

        # Timers
        self.last_pulse_time   = 0.0
        self.last_status_time  = 0.0
        self.last_drain_time   = 0.0
        self.next_screenshot_time = self._schedule_next_screenshot()

        # Idle detection
        self.last_activity_time = time.time()
        self.idle_threshold = random.randint(IDLE_MIN, IDLE_MAX)
        self.user_is_idle = False
        self.is_idle_alert_showing = False

        # Cached app info (refreshed every pulse)
        self._cached_app_info: dict = {}
        self._last_app_info_time: float = 0.0

        # UI
        self.ui_queue: queue.Queue = queue.Queue()
        self.root = None

        # Listeners
        self.mouse_listener = None
        self.key_listener   = None
        self._listeners_started = False

        # System tray
        self.icon = None

        # Screenshot upload thread pool (1 background thread)
        self._screenshot_executor = None

        # Offline queue
        if HAS_STORAGE:
            try:
                init_queue(self.base_dir)
            except Exception as e:
                logging.warning("Offline queue init failed: %s", e)

    # ── Config ────────────────────────────────────────────────────────────────
    def load_config(self, api_url, token, attendance_id, email, password):
        self.api_url      = api_url
        self.token        = token
        self.attendance_id = attendance_id
        self.email        = email
        self.password     = password

        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r") as f:
                    c = json.load(f)
                self.api_url = c.get("api_url", self.api_url)
                if not self.token:        self.token         = c.get("token")
                if not self.attendance_id: self.attendance_id = c.get("attendance_id")
                if not self.email:        self.email         = c.get("email")
                if not self.password:     self.password      = c.get("password")
            except Exception as e:
                logging.error("Error loading config: %s", e)

    def save_config(self):
        try:
            with open(self.config_path, "w") as f:
                json.dump({
                    "api_url":       self.api_url,
                    "token":         self.token,
                    "attendance_id": self.attendance_id,
                    "email":         self.email,
                    "password":      self.password,
                }, f, indent=4)
        except Exception as e:
            logging.error("Error saving config: %s", e)

    # ── Autostart ─────────────────────────────────────────────────────────────
    def setup_autostart(self):
        try:
            import platform
            system = platform.system()
            if system == "Windows":
                appdata = os.getenv('APPDATA', '')
                startup_dir = os.path.join(appdata, 'Microsoft', 'Windows',
                                           'Start Menu', 'Programs', 'Startup')
                if getattr(sys, 'frozen', False):
                    bat = f'@echo off\nstart "" "{sys.executable}"\n'
                else:
                    bat = (f'@echo off\ncd /d "{os.path.dirname(os.path.abspath(__file__))}"\n'
                           f'start "" "{sys.executable}" "{os.path.abspath(__file__)}"\n')
                with open(os.path.join(startup_dir, 'WorkPulseAgent.bat'), 'w') as f:
                    f.write(bat)
            elif system == "Linux":
                autostart_dir = os.path.expanduser('~/.config/autostart')
                os.makedirs(autostart_dir, exist_ok=True)
                exe = sys.executable if getattr(sys, 'frozen', False) else os.path.abspath(__file__)
                desktop = (f'[Desktop Entry]\nType=Application\nName=WorkPulse Desktop Agent\n'
                           f'Exec={exe}\nHidden=false\nNoDisplay=false\n'
                           f'X-GNOME-Autostart-enabled=true\n')
                path = os.path.join(autostart_dir, 'workpulse-agent.desktop')
                with open(path, 'w') as f:
                    f.write(desktop)
                os.chmod(path, 0o755)
            elif system == "Darwin":
                autostart_dir = os.path.expanduser('~/Library/LaunchAgents')
                os.makedirs(autostart_dir, exist_ok=True)
                if getattr(sys, 'frozen', False):
                    exec_args = f'<string>{sys.executable}</string>'
                else:
                    exec_args = f'<string>{sys.executable}</string><string>{os.path.abspath(__file__)}</string>'
                plist = f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
    <key>Label</key><string>com.workpulse.agent</string>
    <key>ProgramArguments</key><array>{exec_args}</array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
</dict></plist>'''
                with open(os.path.join(autostart_dir, 'com.workpulse.agent.plist'), 'w') as f:
                    f.write(plist)
        except Exception as e:
            logging.error("Auto-start setup failed: %s", e)

    # ── Network helpers ────────────────────────────────────────────────────────
    def _make_session(self) -> requests.Session:
        s = requests.Session()
        s.verify = SSL_VERIFY
        return s

    def _api_post_with_retry(self, url: str, json_data: dict,
                              headers: dict, timeout: int = 30) -> Optional[requests.Response]:
        for attempt in range(3):
            try:
                return self._make_session().post(url, json=json_data,
                                                  headers=headers, timeout=timeout)
            except (requests.ConnectionError, requests.Timeout, OSError) as e:
                delay = (2 ** attempt) + random.uniform(0, 1)
                logging.warning("POST attempt %d failed: %s. Retry in %.1fs", attempt + 1, e, delay)
                time.sleep(delay)
        return None

    def _is_online(self) -> bool:
        if not self.api_url or not self.token:
            return False
        try:
            r = self._make_session().get(
                f"{self.api_url}/attendance/status",
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=5,
            )
            return r.status_code in (200, 401)
        except Exception:
            return False

    # ── Auth ──────────────────────────────────────────────────────────────────
    def login(self) -> bool:
        if not (self.api_url and self.email and self.password):
            return False
        try:
            resp = self._make_session().post(
                f"{self.api_url}/auth/token",
                data={"username": self.email, "password": self.password},
                timeout=15,
            )
            if resp.status_code == 200:
                self.token = resp.json().get("access_token")
                self.save_config()
                return True
            if resp.status_code in (401, 403):
                logging.warning("Auth failed – password changed or token revoked.")
                self.ui_queue.put("REAUTH_REQUIRED")
            logging.warning("Login returned HTTP %s", resp.status_code)
            return False
        except Exception as e:
            logging.error("Login error: %s", e)
            return False

    def fetch_current_attendance_id(self) -> tuple[Optional[int], bool]:
        """
        Returns (attendance_id_or_none, request_ok).
        When request_ok is False (network error, 5xx, etc.), keep current state — do NOT pause.
        """
        if not (self.api_url and self.token):
            return None, False
        for attempt in range(3):
            try:
                resp = self._make_session().get(
                    f"{self.api_url}/attendance/status",
                    headers={"Authorization": f"Bearer {self.token}"},
                    timeout=15,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    att_id = data.get("attendance_id") if data.get("is_clocked_in") else None
                    return att_id, True
                logging.warning("fetch_attendance HTTP %s", resp.status_code)
                return None, False
            except (requests.ConnectionError, requests.Timeout, OSError) as e:
                if attempt < 2:
                    time.sleep((2 ** attempt) + random.uniform(0, 1))
                else:
                    logging.error("fetch_attendance failed: %s", e)
                return None, False
            except Exception as e:
                logging.error("fetch_attendance error: %s", e)
                return None, False
        return None, False

    # ── Idle detection ─────────────────────────────────────────────────────────
    def _schedule_next_screenshot(self) -> float:
        return time.time() + random.randint(SCREENSHOT_MIN, SCREENSHOT_MAX)

    def _get_system_idle_seconds(self) -> Optional[float]:
        try:
            if sys.platform == "win32":
                return self._idle_windows()
            elif sys.platform == "darwin":
                return self._idle_darwin()
            elif sys.platform == "linux":
                return self._idle_linux()
        except Exception as e:
            logging.debug("Idle check failed: %s", e)
        return None

    def _idle_windows(self) -> float:
        from ctypes import Structure, windll, c_uint, sizeof, byref
        class LASTINPUTINFO(Structure):
            _fields_ = [('cbSize', c_uint), ('dwTime', c_uint)]
        lii = LASTINPUTINFO()
        lii.cbSize = sizeof(lii)
        windll.user32.GetLastInputInfo(byref(lii))
        return (windll.kernel32.GetTickCount() - lii.dwTime) / 1000.0

    def _idle_darwin(self) -> Optional[float]:
        try:
            from Quartz.CoreGraphics import CGEventSourceSecondsSinceLastEventType
            idle = CGEventSourceSecondsSinceLastEventType(1, 0xFFFFFFFF)
            return float(idle) if idle >= 0 else None
        except ImportError:
            pass
        try:
            out = subprocess.run(["ioreg", "-c", "IOHIDSystem"],
                                 capture_output=True, timeout=2)
            if out.returncode == 0:
                import re
                m = re.search(r'HIDIdleTime\s*=\s*(\d+)', out.stdout.decode())
                if m:
                    return int(m.group(1)) / 1e9
        except Exception:
            pass
        return None

    def _idle_linux(self) -> Optional[float]:
        try:
            from ctypes import Structure, POINTER, c_int, c_ulong, CDLL, c_void_p
            import ctypes.util
            libX11 = CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
            libXss = CDLL(ctypes.util.find_library("Xss") or "libXss.so.1")
            
            # Prevent 64-bit pointer truncation segfaults
            libX11.XOpenDisplay.restype = c_void_p
            libX11.XDefaultRootWindow.restype = c_ulong
            libX11.XDefaultRootWindow.argtypes = [c_void_p]
            libX11.XCloseDisplay.argtypes = [c_void_p]
            libX11.XFree.argtypes = [c_void_p]
            
            class _XSSInfo(Structure):
                _fields_ = [('window', c_ulong), ('state', c_int), ('kind', c_int),
                             ('til_or_since', c_ulong), ('idle', c_ulong), ('eventMask', c_ulong)]
            
            libXss.XScreenSaverAllocInfo.restype = POINTER(_XSSInfo)
            libXss.XScreenSaverQueryInfo.argtypes = [c_void_p, c_ulong, POINTER(_XSSInfo)]
            
            dpy = libX11.XOpenDisplay(None)
            if not dpy:
                return None
            try:
                root = libX11.XDefaultRootWindow(dpy)
                info = libXss.XScreenSaverAllocInfo()
                if info and libXss.XScreenSaverQueryInfo(dpy, root, info) == 1:
                    idle_sec = info.contents.idle / 1000.0
                    libX11.XFree(info)
                    return idle_sec
                if info:
                    libX11.XFree(info)
            finally:
                libX11.XCloseDisplay(dpy)
        except Exception as e:
            logging.debug("ctypes X11 idle check failed: %s", e)
        # Fallback to xprintidle
        try:
            out = subprocess.run(["xprintidle"], capture_output=True,
                                 timeout=2, env={**os.environ})
            if out.returncode == 0 and out.stdout:
                return int(out.stdout.decode().strip()) / 1000.0
        except Exception:
            pass
        return None

    # ── pynput callbacks ──────────────────────────────────────────────────────
    def _on_move(self, x, y):
        self.last_activity_time = time.time()
        self.user_is_idle = False

    def _on_click(self, x, y, button, pressed):
        if pressed:
            with self._counter_lock:
                self.clicks += 1
            self.last_activity_time = time.time()
            self.user_is_idle = False

    def _on_press(self, key):
        with self._counter_lock:
            self.keystrokes += 1
        self.last_activity_time = time.time()
        self.user_is_idle = False

    def _start_listeners(self):
        if self._listeners_started:
            return
        try:
            self.mouse_listener = mouse.Listener(on_click=self._on_click, on_move=self._on_move)
            self.key_listener   = keyboard.Listener(on_press=self._on_press)
            self.mouse_listener.start()
            self.key_listener.start()
            self._listeners_started = True
            with self._counter_lock:
                self.keystrokes = 0
                self.clicks = 0
            self.last_activity_time = time.time()
            self.user_is_idle = False
            logging.info("Activity tracking STARTED")
        except Exception as e:
            logging.warning("Listeners failed to start (no DISPLAY? run on desktop): %s – using heartbeat-only mode", e)
            self._listeners_started = False

    def _stop_listeners(self):
        if not self._listeners_started:
            return
        for lst in [self.mouse_listener, self.key_listener]:
            try:
                if lst:
                    lst.stop()
            except Exception as e:
                logging.error("Error stopping listener: %s", e)
        self.mouse_listener = None
        self.key_listener   = None
        self._listeners_started = False
        with self._counter_lock:
            self.keystrokes = 0
            self.clicks = 0
        logging.info("Activity tracking PAUSED")

    # ── Active app info ────────────────────────────────────────────────────────
    def get_active_app_info(self) -> dict:
        now = time.time()
        # Cache for 10 seconds – but only 2 sec if we got Unknown (retry sooner)
        cache_sec = 2 if (self._cached_app_info and self._cached_app_info.get("app_name") == "Unknown") else 10
        if now - self._last_app_info_time < cache_sec and self._cached_app_info:
            return self._cached_app_info

        result = {"app_name": "Unknown", "window_title": "", "page_url": None}
        try:
            if sys.platform == "win32":
                result = self._app_info_windows()
            elif sys.platform == "linux":
                result = self._app_info_linux()
            elif sys.platform == "darwin":
                result = self._app_info_darwin()
        except Exception as e:
            logging.debug("get_active_app_info error: %s", e)

        if not result.get("app_name") or result["app_name"] == "Unknown":
            result["app_name"] = self._app_from_title(result.get("window_title", ""))

        self._cached_app_info = result
        self._last_app_info_time = now
        return result

    # Map raw process names → human-readable app names (used on Windows & Linux)
    _PROCESS_NAME_MAP = {
        # Browsers
        "chrome": "Google Chrome", "google-chrome": "Google Chrome",
        "google-chrome-stable": "Google Chrome", "chromium": "Chromium",
        "chromium-browser": "Chromium", "firefox": "Firefox",
        "firefox-esr": "Firefox", "msedge": "Microsoft Edge",
        "brave": "Brave Browser", "brave-browser": "Brave Browser",
        "opera": "Opera", "vivaldi": "Vivaldi",
        # Editors / IDEs
        "code": "VS Code", "code-oss": "VS Code", "codium": "VS Codium",
        "cursor": "Cursor", "sublime_text": "Sublime Text",
        "atom": "Atom", "notepad++": "Notepad++", "notepad": "Notepad",
        "pycharm": "PyCharm", "pycharm64": "PyCharm",
        "idea": "IntelliJ IDEA", "idea64": "IntelliJ IDEA",
        "webstorm": "WebStorm", "webstorm64": "WebStorm",
        "clion": "CLion", "clion64": "CLion",
        "goland": "GoLand", "goland64": "GoLand",
        "phpstorm": "PhpStorm", "phpstorm64": "PhpStorm",
        "datagrip": "DataGrip", "rider": "Rider",
        "eclipse": "Eclipse", "netbeans": "NetBeans",
        "vim": "Vim", "nvim": "Neovim", "emacs": "Emacs",
        # Terminals
        "gnome-terminal": "Terminal", "gnome-terminal-server": "Terminal",
        "konsole": "Terminal", "xterm": "Terminal", "xfce4-terminal": "Terminal",
        "alacritty": "Terminal", "kitty": "Terminal", "wezterm": "Terminal",
        "tilix": "Terminal", "terminator": "Terminal",
        "cmd": "Command Prompt", "powershell": "PowerShell",
        "windowsterminal": "Windows Terminal", "wt": "Windows Terminal",
        # Communication
        "slack": "Slack", "discord": "Discord", "teams": "Microsoft Teams",
        "zoom": "Zoom", "skype": "Skype", "telegram-desktop": "Telegram",
        "signal": "Signal", "whatsapp": "WhatsApp",
        # Dev tools
        "postman": "Postman", "insomnia": "Insomnia",
        "docker": "Docker Desktop", "docker desktop": "Docker Desktop",
        "dbeaver": "DBeaver", "mysql workbench": "MySQL Workbench",
        "tableplus": "TablePlus", "sequel pro": "Sequel Pro",
        # Design
        "figma": "Figma", "sketch": "Sketch",
        "inkscape": "Inkscape", "gimp": "GIMP", "blender": "Blender",
        # Productivity
        "notion": "Notion", "obsidian": "Obsidian",
        "libreoffice": "LibreOffice", "soffice": "LibreOffice",
        "excel": "Excel", "winword": "Word", "powerpnt": "PowerPoint",
        "onenote": "OneNote", "outlook": "Outlook",
        # File managers
        "nautilus": "Files", "dolphin": "Dolphin", "thunar": "Thunar",
        "explorer": "File Explorer",
        # Media
        "vlc": "VLC", "mpv": "mpv", "spotify": "Spotify",
        # Other
        "python3": "Python Script", "python": "Python Script",
        "node": "Node.js", "nodejs": "Node.js",
        "java": "Java App",
    }

    def _human_app_name(self, raw: str) -> str:
        """Convert raw process name to a human-readable app name."""
        if not raw:
            return "Unknown"
        key = raw.lower().strip()
        # Direct lookup
        if key in self._PROCESS_NAME_MAP:
            return self._PROCESS_NAME_MAP[key]
        # Prefix match for versioned names like "firefox-128", "code-1.89"
        for proc_key, human in self._PROCESS_NAME_MAP.items():
            if key.startswith(proc_key):
                return human
        # Fall back to capitalised raw name
        return raw.replace("-", " ").replace("_", " ").title()

    def _app_info_windows(self) -> dict:
        result = {"app_name": "Unknown", "window_title": "", "page_url": None}
        hwnd = win32gui.GetForegroundWindow()
        result["window_title"] = win32gui.GetWindowText(hwnd) or ""
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc = psutil.Process(pid)
            raw = proc.name().replace(".exe", "").lower()
            result["app_name"] = self._human_app_name(raw)
        except Exception:
            pass
        return result

    def _app_info_linux(self) -> dict:
        result = {"app_name": "Unknown", "window_title": "", "page_url": None}
        if HAS_XLIB:
            try:
                d = XDisplay.Display()
                root = d.screen().root
                prop = root.get_full_property(d.intern_atom('_NET_ACTIVE_WINDOW'), X.AnyPropertyType)
                if prop:
                    win_id = prop.value[0]
                    window = d.create_resource_object('window', win_id)
                    for atom in ['_NET_WM_NAME', 'WM_NAME']:
                        name = window.get_full_property(d.intern_atom(atom), 0)
                        if name and name.value:
                            val = name.value
                            result["window_title"] = (val.decode('utf-8', 'ignore')
                                                      if isinstance(val, bytes) else str(val))
                            break
                    pid_prop = window.get_full_property(d.intern_atom('_NET_WM_PID'), X.AnyPropertyType)
                    if pid_prop and pid_prop.value:
                        try:
                            raw = psutil.Process(pid_prop.value[0]).name()
                            result["app_name"] = self._human_app_name(raw)
                        except Exception:
                            pass
                d.close()
            except Exception as e:
                logging.debug("Linux app info (Xlib): %s", e)
        # Fallback: xdotool + xprop when Xlib failed or returned empty (works on X11)
        if not result["window_title"] or result["app_name"] == "Unknown":
            try:
                out = subprocess.run(
                    ["xdotool", "getactivewindow"],
                    capture_output=True, timeout=1, env={**os.environ}
                )
                if out.returncode == 0 and out.stdout:
                    wid = out.stdout.decode().strip()
                    xp = subprocess.run(
                        ["xprop", "-id", wid, "WM_NAME", "WM_CLASS"],
                        capture_output=True, timeout=1, env={**os.environ}
                    )
                    if xp.returncode == 0 and xp.stdout:
                        txt = xp.stdout.decode("utf-8", "ignore")
                        for line in txt.splitlines():
                            if "WM_NAME" in line:
                                m = re.search(r'"([^"]*)"', line)
                                if m:
                                    result["window_title"] = m.group(1).strip()
                            elif "WM_CLASS" in line:
                                m = re.search(r'"([^"]*)"\s*,\s*"([^"]*)"', line)
                                if m:
                                    result["app_name"] = self._human_app_name(m.group(2))
            except Exception:
                pass
        return result

    def _app_info_darwin(self) -> dict:
        result = {"app_name": "Unknown", "window_title": "", "page_url": None}
        try:
            out = subprocess.run(
                ["osascript", "-e",
                 'tell application "System Events" to get name of first process whose frontmost is true'],
                capture_output=True, timeout=2
            )
            if out.returncode == 0 and out.stdout:
                result["app_name"] = out.stdout.decode().strip() or "Unknown"
        except Exception:
            pass
        title, url = self._darwin_window_and_url(result["app_name"])
        result["window_title"] = title
        result["page_url"] = url
        return result

    def _darwin_window_and_url(self, app_name: str):
        """Fetch title + URL via AppleScript for macOS browsers and generic apps."""
        title, url = "", None
        a = app_name.lower()

        browser_scripts = {
            "google chrome": '''tell application "Google Chrome" to if (count of windows) > 0
                set t to title of active tab of front window
                set u to URL of active tab of front window
                return t & "\n" & u end if''',
            "chrome": '''tell application "Google Chrome" to if (count of windows) > 0
                set t to title of active tab of front window
                set u to URL of active tab of front window
                return t & "\n" & u end if''',
            "safari": '''tell application "Safari" to if (count of windows) > 0
                set t to name of current tab of front window
                set u to URL of current tab of front window
                return t & "\n" & u end if''',
            "firefox": '''tell application "Firefox" to if (count of windows) > 0
                set t to name of active tab of front window
                set u to URL of active tab of front window
                return t & "\n" & u end if''',
            "microsoft edge": '''tell application "Microsoft Edge" to if (count of windows) > 0
                set t to title of active tab of front window
                set u to URL of active tab of front window
                return t & "\n" & u end if''',
        }

        matched_script = next((s for k, s in browser_scripts.items() if k in a), None)
        if matched_script:
            try:
                out = subprocess.run(["osascript", "-e", matched_script],
                                     capture_output=True, timeout=3)
                if out.returncode == 0 and out.stdout:
                    parts = out.stdout.decode().strip().split("\n", 1)
                    title = parts[0]
                    url = parts[1] if len(parts) > 1 and parts[1].startswith("http") else None
                    return title, url
            except Exception:
                pass

        # Generic: get window title from any app
        if app_name and app_name != "Unknown":
            try:
                script = (f'tell application "System Events" to tell process "{app_name}"'
                          f'\nif (count of windows) > 0 then return name of window 1\nend tell')
                out = subprocess.run(["osascript", "-e", script],
                                     capture_output=True, timeout=2)
                if out.returncode == 0 and out.stdout:
                    title = out.stdout.decode().strip()
            except Exception:
                pass
        return title, url

    def _app_from_title(self, title: str) -> str:
        if not title:
            return "Unknown"
        for sep in (" - ", " — ", " | ", " – "):
            if sep in title:
                suffix = title.rsplit(sep, 1)[-1].strip()[:64]
                if suffix:
                    return suffix
        return title[:64]

    # ── Screenshot ────────────────────────────────────────────────────────────
    def take_screenshot(self) -> Optional[str]:
        """Capture primary monitor as a compressed JPEG (≤200 KB). Returns filepath or None."""
        if sys.platform == "linux" and not os.environ.get("DISPLAY"):
            logging.warning("Screenshot skipped: DISPLAY not set (required for X11/Wayland)")
            return None
        temp_dir = tempfile.gettempdir()
        filepath = os.path.join(temp_dir, f"wp_shot_{os.getpid()}_{int(time.time())}.jpg")
        try:
            with mss.mss() as sct:
                # Capture primary monitor only (index 1) to avoid wide multi-monitor strips
                monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                raw = sct.grab(monitor)

            # Convert to PIL Image, resize to max 1280 wide, save as JPEG quality=60
            try:
                from PIL import Image as PILImage
                import io
                img = PILImage.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                # Scale down if wider than 1280px
                if img.width > 1280:
                    ratio = 1280 / img.width
                    img = img.resize((1280, int(img.height * ratio)), PILImage.LANCZOS)
                img.save(filepath, "JPEG", quality=60, optimize=True)
            except ImportError:
                # PIL not available – fall back to saving raw PNG via mss
                from mss import tools as mss_tools
                filepath = filepath.replace(".jpg", ".png")
                mss_tools.to_png(raw.rgb, raw.size, output=filepath)

            size_kb = os.path.getsize(filepath) / 1024
            logging.info("Screenshot captured: %s (%.0f KB)", filepath, size_kb)
            return filepath
        except Exception as e:
            logging.error("Screenshot failed: %s", e)
            try:
                if os.path.exists(filepath):
                    os.remove(filepath)
            except OSError:
                pass
            return None

    def upload_screenshot(self, filepath: str) -> Optional[str]:
        """Upload screenshot to S3 via presigned POST. Returns the stored S3 key (not a full URL)."""
        if not (self.api_url and self.token and filepath and os.path.exists(filepath)):
            return None

        ext = os.path.splitext(filepath)[1] or ".jpg"
        fname = f"screenshot{ext}"
        ctype = "image/jpeg" if ext in (".jpg", ".jpeg") else "image/png"

        session = self._make_session()
        headers = {"Authorization": f"Bearer {self.token}"}

        # ── Step 1: Get presigned POST data from backend ──────────────────────
        resp = None
        for attempt in range(3):
            try:
                resp = session.get(
                    f"{self.api_url}/activities/screenshot-upload-url",
                    params={"file_name": fname, "content_type": ctype},
                    headers=headers,
                    timeout=15,
                )
                break
            except (requests.ConnectionError, requests.Timeout, OSError):
                if attempt < 2:
                    time.sleep((2 ** attempt) + random.uniform(0, 1))
                else:
                    logging.warning("Screenshot URL request timed out after 3 attempts")
                    return None

        if resp is None:
            return None
        if resp.status_code == 401:
            if self.login():
                return self.upload_screenshot(filepath)
            return None
        if resp.status_code == 503:
            logging.warning("Screenshot upload skipped: S3 not configured on server")
            # Clean up temp file — no point retrying without S3 config
            try:
                os.remove(filepath)
            except OSError:
                pass
            return None
        if resp.status_code != 200:
            logging.warning("Screenshot upload-url failed: HTTP %s – %s",
                            resp.status_code, resp.text[:200])
            return None

        data   = resp.json()
        post_url = data.get("url")
        fields   = data.get("fields", {})
        if not post_url or not fields:
            logging.warning("Presigned POST response missing url/fields: %s", data)
            return None

        # ── Step 2: POST file directly to S3 ─────────────────────────────────
        upload_resp = None
        for attempt in range(3):
            try:
                with open(filepath, "rb") as f:
                    upload_resp = session.post(
                        post_url,
                        data=fields,
                        files={"file": (fname, f, ctype)},
                        timeout=90,
                    )
                break
            except (requests.ConnectionError, requests.Timeout, OSError) as e:
                if attempt < 2:
                    logging.warning("S3 upload attempt %d failed: %s", attempt + 1, e)
                    time.sleep((2 ** attempt) + random.uniform(0, 1))
                else:
                    logging.warning("S3 upload failed after 3 attempts: %s", e)
                    return None

        if upload_resp is None:
            return None

        if upload_resp.status_code not in (200, 204):
            logging.warning("S3 upload rejected: HTTP %s – %s",
                            upload_resp.status_code, upload_resp.text[:300])
            return None

        # ── Step 3: Build the stored key for the backend ─────────────────────
        # The presigned POST 'key' field IS the S3 object key (e.g. "screenshots/xxx.jpg")
        # We return the key; the backend stores it and generates presigned GET URLs on demand.
        s3_key = fields.get("key", "")
        if not s3_key:
            logging.warning("Presigned POST response missing 'key' field")
            return None

        try:
            os.remove(filepath)
        except OSError:
            pass

        logging.info("Screenshot uploaded → s3 key: %s", s3_key)
        return s3_key  # stored in ActivityLog.screenshot_url & DesktopSnapshot.screenshot_url

    def _take_and_upload_screenshot(self) -> Optional[str]:
        """Run screenshot capture + upload synchronously; called from a background thread."""
        filepath = self.take_screenshot()
        if not filepath:
            return None

        s3_key = self.upload_screenshot(filepath)
        if s3_key:
            return s3_key

        # Upload failed — queue for later retry (if S3 configured but network down)
        if HAS_STORAGE and self.attendance_id:
            # Only queue if the file still exists (503 path already deleted it)
            if os.path.exists(filepath):
                pending_dir = os.path.join(self.base_dir, "pending_screenshots")
                os.makedirs(pending_dir, exist_ok=True)
                dest = os.path.join(pending_dir, f"shot_{int(time.time())}_{os.getpid()}{os.path.splitext(filepath)[1]}")
                try:
                    shutil.move(filepath, dest)
                    enqueue_screenshot(self.base_dir, dest, self.attendance_id)
                    logging.info("Screenshot queued for retry: %s", dest)
                except Exception as e:
                    logging.warning("Failed to queue screenshot: %s", e)
                    try:
                        os.remove(filepath)
                    except OSError:
                        pass
        return None

    # ── Pulse ─────────────────────────────────────────────────────────────────
    def _build_payload(self, screenshot_url=None, event=None) -> dict:
        with self._counter_lock:
            ks = self.keystrokes
            cl = self.clicks

        # Lifecycle events don't carry app/window info — they're purely signals
        is_lifecycle = event in ("agent_start", "agent_stop")
        if is_lifecycle:
            active_window = ""
            app_name = None
            page_url = None
        else:
            info = self.get_active_app_info()
            app_name = info.get("app_name")
            page_url = info.get("page_url")
            # Build "App | Title | URL" string reusing already-fetched info (no second call)
            parts = [app_name] if app_name and app_name != "Unknown" else []
            title = info.get("window_title", "")
            if title and title != app_name:
                parts.append(title[:180])
            if page_url:
                parts.append(page_url[:200])
            active_window = " | ".join(p for p in parts if p)[:500] or "Unknown"

        return {
            "attendance_id":    self.attendance_id,
            "is_active":        not self.user_is_idle,
            "active_window":    active_window,
            "app_name":         app_name,
            "page_url":         page_url,
            "keystroke_count":  ks,
            "click_count":      cl,
            "platform":         sys.platform,
            "screenshot_url":   screenshot_url,
            "client_timestamp": datetime.now().astimezone().isoformat(),
            "event":            event,
        }

    def send_pulse(self, screenshot_url=None, event=None):
        if not (self.api_url and self.token and self.attendance_id):
            logging.warning("Missing config for pulse – attempting recovery...")
            if not self.login():
                logging.error("Recovery: login failed. Pulse dropped.")
                return
            recovered_id, ok = self.fetch_current_attendance_id()
            if not ok or not recovered_id:
                logging.error("Recovery: no active attendance found. Pulse dropped.")
                return
            self.attendance_id = recovered_id
            self.save_config()

        logging.info("Sending pulse event=%s attendance_id=%s is_active=%s",
                     event or "heartbeat", self.attendance_id, not self.user_is_idle)
        payload = self._build_payload(screenshot_url=screenshot_url, event=event)
        if self._do_send_pulse(payload):
            with self._counter_lock:
                self.keystrokes = 0
                self.clicks = 0
            # Invalidate app info cache so next pulse reads fresh
            self._last_app_info_time = 0.0

    def _do_send_pulse(self, payload: dict) -> bool:
        url     = f"{self.api_url}/activities/desktop-pulse"
        headers = {"Authorization": f"Bearer {self.token}"}
        resp    = self._api_post_with_retry(url, payload, headers)

        if resp is None:
            if HAS_STORAGE:
                enqueue_pulse(self.base_dir, payload)
            logging.info("Pulse queued (no response / network error)")
            return False

        if resp.status_code == 200:
            return True

        if resp.status_code == 401:
            logging.warning("Pulse 401 – re-authenticating")
            if self.login():
                return self._do_send_pulse(payload)
            if HAS_STORAGE:
                enqueue_pulse(self.base_dir, payload)
            return False

        if resp.status_code == 404:
            logging.warning("Pulse 404 – verifying clock-in status before disconnecting")
            att_id, ok = self.fetch_current_attendance_id()
            if ok and att_id:
                # Still clocked in (perhaps new att_id) – update payload and retry
                self.attendance_id = att_id
                self.save_config()
                payload = dict(payload)
                payload["attendance_id"] = att_id
                return self._do_send_pulse(payload)
            self.attendance_id = None
            self.save_config()
            if self._listeners_started:
                self._stop_listeners()
                self.ui_queue.put(("TRACKING_PAUSED", "Session closed on server."))
            return False

        if resp.status_code >= 500:
            if HAS_STORAGE:
                enqueue_pulse(self.base_dir, payload)
            logging.warning("Pulse %s queued for retry", resp.status_code)
            return False

        logging.error("Pulse failed %s: %s", resp.status_code, resp.text[:200])
        return False

    def _drain_queue(self):
        if not HAS_STORAGE or not self._is_online():
            return
        try:
            for row_id, payload, _ in get_pending_pulses(self.base_dir, limit=20):
                if self._do_send_pulse(payload):
                    remove_pulse(self.base_dir, row_id)
                else:
                    increment_pulse_retry(self.base_dir, row_id, "drain failed")

            for row_id, filepath, att_id, _ in get_pending_screenshots(self.base_dir, limit=5):
                if os.path.exists(filepath):
                    s_url = self.upload_screenshot(filepath)
                    if s_url:
                        p = self._build_payload(screenshot_url=s_url)
                        p["attendance_id"] = att_id
                        if self._do_send_pulse(p):
                            remove_screenshot(self.base_dir, row_id)
                            try:
                                os.remove(filepath)
                            except OSError:
                                pass
                        else:
                            increment_screenshot_retry(self.base_dir, row_id)
                    else:
                        increment_screenshot_retry(self.base_dir, row_id)
                else:
                    remove_screenshot(self.base_dir, row_id)
        except Exception as e:
            logging.error("Drain queue error: %s", e)

    # ── Main tracking loop ────────────────────────────────────────────────────
    def run(self):
        if not (self.api_url and self.token):
            logging.error("Missing API URL or token – cannot start.")
            return

        self.is_running = True
        logging.info("Agent loop started.")

        att_id, ok = self.fetch_current_attendance_id()
        if ok:
            self.attendance_id = att_id
            self.save_config()

        if self.attendance_id:
            self._start_listeners()
            if HAS_STORAGE:
                self._drain_queue()
            self.send_pulse(event="agent_start")
        else:
            logging.info("Not clocked in – waiting for clock-in.")

        # Background screenshot — shared state between main loop and worker thread
        _ss_result: dict = {"key": None, "ready": False}
        _ss_lock = threading.Lock()
        _ss_thread: Optional[threading.Thread] = None

        while self.is_running:
            try:
                now = time.time()

                # ── Clock-in status poll ──────────────────────────────────────────
                if now - self.last_status_time >= STATUS_INTERVAL:
                    self.last_status_time = now
                    current_att_id, fetched_ok = self.fetch_current_attendance_id()
                    # Only change state when we got a successful response; on network failure, keep current state
                    if not fetched_ok:
                        pass  # keep listeners and attendance_id as-is
                    elif self._listeners_started and not current_att_id:
                        logging.info("Clocked out – pausing tracking.")
                        self.send_pulse(event="agent_stop")
                        self._stop_listeners()
                        self.attendance_id = None
                        self.save_config()
                        self.ui_queue.put(("TRACKING_PAUSED", "Clocked out."))
                        time.sleep(1)
                        continue

                    if not self._listeners_started and current_att_id:
                        logging.info("Clocked in – resuming tracking.")
                        self.attendance_id = current_att_id
                        self.save_config()
                        self.next_screenshot_time = self._schedule_next_screenshot()
                        self._start_listeners()
                        if HAS_STORAGE:
                            self._drain_queue()
                        self.send_pulse(event="agent_start")
                        self.ui_queue.put(("TRACKING_RESUMED", f"Session #{current_att_id}"))
                        time.sleep(1)
                        continue

                    if current_att_id and current_att_id != self.attendance_id:
                        self.attendance_id = current_att_id
                        self.save_config()

                if not self.attendance_id:
                    time.sleep(1)
                    continue

                # Without listeners (headless/server), assume always active – send heartbeat pulses only
                if not self._listeners_started:
                    self.user_is_idle = False
                    self.last_activity_time = now

                # ── Idle detection ────────────────────────────────────────────────
                sys_idle = self._get_system_idle_seconds()
                if sys_idle is not None:
                    if sys_idle > self.idle_threshold:
                        self.last_activity_time = now - self.idle_threshold - 1
                    else:
                        self.last_activity_time = now

                is_idle_now = (now - self.last_activity_time) > self.idle_threshold
                if is_idle_now:
                    if not self.user_is_idle:
                        self.user_is_idle = True
                        logging.info("Idle (threshold %.1fm) – sending idle pulse", self.idle_threshold / 60)
                        self.send_pulse()
                    if not self.is_idle_alert_showing:
                        self.is_idle_alert_showing = True
                        self.ui_queue.put("SHOW_IDLE_ALERT")
                else:
                    if self.user_is_idle and not self.is_idle_alert_showing:
                        self.user_is_idle = False
                        logging.info("User active again")

                # ── Offline queue drain ───────────────────────────────────────────
                if HAS_STORAGE and now - self.last_drain_time >= DRAIN_INTERVAL:
                    self.last_drain_time = now
                    pc, sc = queue_counts(self.base_dir)
                    if pc > 0 or sc > 0:
                        threading.Thread(target=self._drain_queue, daemon=True).start()

                # ── Screenshot (in background thread) ─────────────────────────────
                if now >= self.next_screenshot_time and not self.user_is_idle:
                    if _ss_thread is None or not _ss_thread.is_alive():
                        with _ss_lock:
                            _ss_result["key"] = None
                            _ss_result["ready"] = False

                        def _run_ss(res, lk):
                            key = self._take_and_upload_screenshot()
                            with lk:
                                res["key"] = key
                                res["ready"] = True

                        _ss_thread = threading.Thread(
                            target=_run_ss, args=(_ss_result, _ss_lock), daemon=True
                        )
                        _ss_thread.start()
                        self.next_screenshot_time = self._schedule_next_screenshot()

                # ── Heartbeat pulse ───────────────────────────────────────────────
                if now - self.last_pulse_time >= PULSE_INTERVAL:
                    self.last_pulse_time = now
                    ss_key = None
                    with _ss_lock:
                        if _ss_result.get("ready"):
                            ss_key = _ss_result.get("key")
                            _ss_result["key"] = None
                            _ss_result["ready"] = False
                    self.send_pulse(screenshot_url=ss_key)

            except Exception as e:
                logging.exception("Agent loop error (continuing): %s", e)
            time.sleep(1)

    # ── Idle alert ────────────────────────────────────────────────────────────
    def _show_idle_alert(self):
        if not self.root:
            return
        try:
            self.root.deiconify()
            self.root.lift()
        except Exception:
            pass

        def handle(is_working: bool):
            if is_working:
                self.user_is_idle = False
                self.last_activity_time = time.time()
                self.idle_threshold = random.randint(IDLE_MIN, IDLE_MAX)
                logging.info("User confirmed working. Next threshold %.1fm", self.idle_threshold / 60)
            else:
                self.user_is_idle = True
                self.last_activity_time = time.time()
                logging.info("User confirmed NOT working.")
            self.is_idle_alert_showing = False
            try:
                if self.root:
                    self.root.withdraw()
            except Exception:
                pass

        IdleAlertDialog(self.root, handle)

    # ── Logout / Stop ─────────────────────────────────────────────────────────
    def logout(self):
        logging.info("Logout requested.")
        # Ensure agent_stop is sent before clearing credentials
        if self.attendance_id and self.api_url and self.token:
            payload = self._build_payload(event="agent_stop")
            for attempt in range(3):
                if self._do_send_pulse(payload):
                    _agent_stop_sent[0] = True
                    break
                if attempt < 2:
                    time.sleep(2)
        self._stop_listeners()
        self.is_running = False
        self.token = self.attendance_id = self.email = self.password = None
        self.save_config()
        self.ui_queue.put("LOGOUT")

    def stop(self):
        logging.info("Stop requested.")
        # Ensure agent_stop is sent before exit — retry a few times (no point queuing, we're about to exit)
        if self.attendance_id and self.api_url and self.token:
            payload = self._build_payload(event="agent_stop")
            for attempt in range(3):
                if self._do_send_pulse(payload):
                    logging.info("agent_stop sent successfully")
                    _agent_stop_sent[0] = True
                    self.attendance_id = None
                    self.save_config()  # so atexit won't double-send
                    break
                if attempt < 2:
                    time.sleep(2)
        try:
            self._stop_listeners()
        except Exception:
            pass
        self.is_running = False
        try:
            if self.icon:
                self.icon.stop()
        except Exception:
            pass
        logging.info("Agent stopped.")

    def open_gui(self):
        self.ui_queue.put("OPEN_GUI")


# ─── Agent thread + UI glue ────────────────────────────────────────────────────
def start_agent_thread(agent: DesktopAgent, root: tk.Tk):
    _current_agent[0] = agent
    agent.root = root

    def on_window_close():
        agent.stop()
        root.destroy()
    root.protocol("WM_DELETE_WINDOW", on_window_close)

    threading.Thread(target=agent.run, daemon=True).start()

    # IPC – single-instance wakeup
    def _ipc():
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind(("127.0.0.1", 54321))
            srv.listen(1)
            while agent.is_running:
                srv.settimeout(1.0)
                try:
                    conn, _ = srv.accept()
                    data = conn.recv(1024).decode("utf-8", "ignore").strip()
                    if data == "OPEN_GUI":
                        agent.open_gui()
                    elif data == "STOP":
                        agent.stop()
                        root.after(0, root.quit)
                    conn.close()
                except socket.timeout:
                    pass
        except Exception as e:
            logging.error("IPC error: %s", e)
        finally:
            srv.close()

    threading.Thread(target=_ipc, daemon=True).start()

    # UI queue pump (runs in main Tk thread)
    def _pump():
        try:
            while True:
                task = agent.ui_queue.get_nowait()
                if isinstance(task, tuple):
                    logging.info("UI: %s", task[1] if len(task) > 1 else task[0])
                elif task == "SHOW_IDLE_ALERT":
                    agent._show_idle_alert()
                elif task == "REAUTH_REQUIRED":
                    try:
                        root.deiconify()
                        root.lift()
                    except Exception:
                        pass
                    def _reauth_ok(new_agent):
                        agent.token        = new_agent.token
                        agent.password     = new_agent.password
                        agent.attendance_id = new_agent.attendance_id
                        agent.save_config()
                        logging.info("Re-authentication successful.")
                    dlg = LoginDialog(_reauth_ok, root)
                    dlg.email_entry.delete(0, "end")
                    dlg.email_entry.insert(0, agent.email or "")
                    dlg.root.deiconify()
                elif task == "OPEN_GUI":
                    status = "Tracking active" if agent.attendance_id else "Paused – clock in via web app"
                    if messagebox.askyesno(
                        "WorkPulse",
                        f"WorkPulse is running.\n\n{agent.email or ''}\nStatus: {status}\n\nLogout?",
                        parent=root,
                    ):
                        agent.logout()
                elif task == "LOGOUT":
                    try:
                        if agent.icon:
                            agent.icon.stop()
                    except Exception:
                        pass
                    def _relogin_ok(new_agent):
                        start_agent_thread(new_agent, root)
                    LoginDialog(_relogin_ok, root).root.deiconify()
        except queue.Empty:
            pass
        root.after(100, _pump)

    _pump()

    # System tray
    if HAS_TRAY:
        def _tray():
            try:
                img  = Image.new("RGB", (64, 64), color=(100, 100, 255))
                menu = pystray.Menu(
                    pystray.MenuItem("Logout & Switch User", lambda i, m: agent.logout()),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem("Stop & Exit", lambda i, m: (agent.stop(), root.after(0, root.quit))),
                )
                agent.icon = pystray.Icon("workpulse", img,
                                          "WorkPulse (tracks when clocked in)", menu)
                agent.icon.run()
            except Exception as e:
                logging.error("Tray error: %s", e)
        threading.Thread(target=_tray, daemon=True).start()
    else:
        logging.info("System Tray not available – headless mode.")


def safe_single_instance_check() -> bool:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.5)
        s.connect(("127.0.0.1", 54321))
        s.sendall(b"OPEN_GUI")
        s.close()
        return False
    except (ConnectionRefusedError, socket.timeout):
        return True
    finally:
        try:
            s.close()
        except Exception:
            pass


def send_stop_signal() -> bool:
    """Connect to running agent and send STOP. Returns True if agent was running."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(2.0)
        s.connect(("127.0.0.1", 54321))
        s.sendall(b"STOP")
        s.close()
        return True
    except (ConnectionRefusedError, socket.timeout, OSError):
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


# Module-level ref for atexit/signal handlers to send agent_stop on abrupt exit
_current_agent: list = [None]  # [DesktopAgent]
_agent_stop_sent: list = [False]  # avoid double-send when signal + atexit both fire


def _send_agent_stop_from_config():
    """Send agent_stop using config file (for atexit/signal when agent may be torn down)."""
    try:
        if getattr(sys, 'frozen', False):
            base = os.path.dirname(sys.executable)
        else:
            base = os.path.dirname(os.path.abspath(__file__))
        cfg = os.path.join(base, "config.json")
        if not os.path.exists(cfg):
            return
        with open(cfg, "r") as f:
            c = json.load(f)
        api_url = c.get("api_url")
        token = c.get("token")
        att_id = c.get("attendance_id")
        if not (api_url and token and att_id):
            return
        api_url = str(api_url).rstrip("/")
        url = f"{api_url}/activities/desktop-pulse"
        payload = {
            "attendance_id": att_id,
            "is_active": False,
            "active_window": "",
            "app_name": None,
            "page_url": None,
            "keystroke_count": 0,
            "click_count": 0,
            "platform": sys.platform,
            "client_timestamp": datetime.now().astimezone().isoformat(),
            "event": "agent_stop",
        }
        s = requests.Session()
        s.verify = SSL_VERIFY
        r = s.post(url, json=payload, headers={"Authorization": f"Bearer {token}"}, timeout=5)
        if r.status_code == 200:
            _agent_stop_sent[0] = True
            logging.info("agent_stop sent on exit (from config)")
    except Exception as e:
        logging.warning("agent_stop on exit failed: %s", e)


def _on_exit():
    """atexit: try agent.stop() first, else send from config."""
    if _agent_stop_sent[0]:
        return
    agent = _current_agent[0] if _current_agent else None
    if agent and getattr(agent, "attendance_id", None) and getattr(agent, "token", None):
        try:
            payload = agent._build_payload(event="agent_stop")
            if agent._do_send_pulse(payload):
                _agent_stop_sent[0] = True
                logging.info("agent_stop sent on exit")
                return
        except Exception:
            pass
    _send_agent_stop_from_config()


# ─── Entry point ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    # Handle --stop and --help before loading GUI
    if len(sys.argv) > 1:
        arg = sys.argv[1].lower()
        if arg in ("--stop", "-s", "stop"):
            if send_stop_signal():
                print("WorkPulse Agent stop signal sent.")
            else:
                print("WorkPulse Agent is not running.")
            sys.exit(0)
        if arg in ("--help", "-h", "help"):
            print("WorkPulse Agent\n")
            print("  (no args)                    Start with GUI login")
            print("  <API_URL> <TOKEN> <ATT_ID>   Headless: skip GUI, use provided creds")
            print("  --stop, -s                   Stop the running agent")
            print("  --help, -h                   Show this help")
            sys.exit(0)

    setup_logging()
    atexit.register(_on_exit)

    def _signal_handler(signum, frame):
        _send_agent_stop_from_config()
        sys.exit(128 + (signum if isinstance(signum, int) else 0))
    try:
        signal.signal(signal.SIGTERM, _signal_handler)
        signal.signal(signal.SIGINT, _signal_handler)
    except (ValueError, OSError):
        pass  # not all signals available on all platforms

    if getattr(sys, "frozen", False):
        if not safe_single_instance_check():
            sys.exit(0)

    agent = DesktopAgent()

    # Headless: python main.py <API_URL> <TOKEN> <ATTENDANCE_ID>
    headless = len(sys.argv) >= 4 and not sys.argv[1].startswith("-")
    if headless:
        agent.api_url = sys.argv[1].rstrip("/")
        agent.token = sys.argv[2]
        try:
            agent.attendance_id = int(sys.argv[3])
        except ValueError:
            logging.error("Invalid attendance_id: %s", sys.argv[3])
            sys.exit(1)
        agent.save_config()
        logging.info("Headless mode: API=%s att_id=%s", agent.api_url, agent.attendance_id)

    # Try GUI; if no DISPLAY (e.g. SSH/server), run headless loop
    try:
        root = tk.Tk()
        root.withdraw()
    except Exception as e:
        if headless and ("display" in str(e).lower() or "DISPLAY" in str(e)):
            logging.info("No display – running headless loop (use xvfb-run for full GUI)")
            _current_agent[0] = agent
            agent.is_running = True
            if agent.attendance_id:
                agent._start_listeners()
                if HAS_STORAGE:
                    agent._drain_queue()
                agent.send_pulse(event="agent_start")
            try:
                agent.run()
            except KeyboardInterrupt:
                pass
            sys.exit(0)
        raise

    def on_success(authenticated_agent: DesktopAgent):
        start_agent_thread(authenticated_agent, root)

    if not (agent.api_url and agent.token):
        LoginDialog(on_success, root).root.deiconify()
    else:
        on_success(agent)

    root.mainloop()
