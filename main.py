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
import secrets
import threading
import requests
import pyotp
import socket
import tempfile

try:
    import certifi
    SSL_VERIFY = certifi.where()
except ImportError:
    SSL_VERIFY = True
import shutil
import tkinter as tk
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
    import msvcrt
if sys.platform == "linux":
    try:
        from Xlib import X, display as XDisplay
        from Xlib.ext import res
        HAS_XLIB = True
    except ImportError:
        HAS_XLIB = False

try:
    import fcntl
    _HAS_FCNTL = True
except ImportError:
    _HAS_FCNTL = False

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
# Random interval between captures (seconds), inclusive — uniform in [MIN, MAX]
SCREENSHOT_MIN   = 2 * 60
SCREENSHOT_MAX   = 5 * 60
IDLE_MIN         = 3 * 60
IDLE_MAX         = 5 * 60

# Default API root (production). Override: env WORKPULSE_API_URL, or config.json / login field.
DEFAULT_API_BASE = os.environ.get(
    "WORKPULSE_API_URL", "https://api.projectsoftware.com/api/v1"
).rstrip("/")
# ─────────────────────────────────────────────────────────────────────────────

_current_agent: list = [None]  # [DesktopAgent]
_agent_stop_sent: list = [False]
_agent_shell_bootstrapped: list = [False]  # single IPC / pump / tray / status window
_tray_icon_ref: list = [None]  # pystray.Icon — stopped only from DesktopAgent.stop() (full exit)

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


def _totp_secret_usable(secret: Optional[str]) -> bool:
    """True if the string is a valid TOTP seed (base32). Empty or garbage → False."""
    if not secret or not str(secret).strip():
        return False
    try:
        pyotp.TOTP(str(secret).strip().replace(" ", "")).now()
        return True
    except Exception:
        return False


# ─── Styled modals (match WorkPulse login chrome) ────────────────────────────
_WPB_BG = "#eef2ff"
_WPB_CARD = "#ffffff"
_WPB_INK = "#0f172a"
_WPB_MUTED = "#64748b"


def _workpulse_stripe_row(parent: tk.Widget) -> None:
    stripe = tk.Frame(parent, height=5, bg=_WPB_BG)
    stripe.pack(fill="x")
    for hex_c in ("#22d3ee", "#a78bfa", "#34d399", "#fb923c"):
        tk.Frame(stripe, bg=hex_c, height=5).pack(side="left", fill="both", expand=True)


def show_workpulse_alert(
    parent: tk.Misc,
    title: str,
    message: str,
    kind: str = "error",
) -> None:
    """
    Modal alert using the same visual language as the sign-in screen.
    kind: 'error' | 'warning' | 'info'
    """
    if kind == "warning":
        header_bg, sub_fg = "#d97706", "#fef3c7"
    elif kind == "info":
        header_bg, sub_fg = "#6366f1", "#c7d2fe"
    else:
        header_bg, sub_fg = "#dc2626", "#fecaca"

    win = tk.Toplevel(parent)
    win.title(title)
    win.geometry("440x320")
    win.resizable(False, False)
    win.configure(bg=_WPB_BG)
    win.transient(parent)
    win.attributes("-topmost", True)
    try:
        win.grab_set()
    except Exception:
        pass

    container = tk.Frame(win, bg=_WPB_BG)
    container.pack(fill="both", expand=True)

    header = tk.Frame(container, bg=header_bg, height=88)
    header.pack(fill="x")
    header.pack_propagate(False)
    tk.Label(
        header,
        text=title,
        font=("Helvetica", 18, "bold"),
        fg="#ffffff",
        bg=header_bg,
        wraplength=400,
        justify="left",
    ).pack(anchor="w", padx=22, pady=(20, 4))
    _sub = (
        "Please check the details below"
        if kind == "error"
        else "Heads up"
        if kind == "warning"
        else "WorkPulse"
    )
    tk.Label(
        header,
        text=_sub,
        font=("Helvetica", 10),
        fg=sub_fg,
        bg=header_bg,
    ).pack(anchor="w", padx=22, pady=(0, 14))

    _workpulse_stripe_row(container)

    body = tk.Frame(container, bg=_WPB_BG)
    body.pack(fill="both", expand=True, padx=20, pady=(16, 18))

    card = tk.Frame(body, bg=_WPB_CARD, highlightbackground="#c7d2fe", highlightthickness=1)
    card.pack(fill="both", expand=True)
    inner = tk.Frame(card, bg=_WPB_CARD, padx=20, pady=20)
    inner.pack(fill="both", expand=True)

    tk.Label(
        inner,
        text=message,
        font=("Helvetica", 11),
        fg=_WPB_INK if kind != "error" else "#7f1d1d",
        bg=_WPB_CARD,
        wraplength=360,
        justify="left",
        anchor="nw",
    ).pack(fill="both", expand=True)

    def _close() -> None:
        try:
            win.grab_release()
        except Exception:
            pass
        win.destroy()

    if kind == "info":
        _ok_bg, _ok_ab = "#6366f1", "#4f46e5"
    elif kind == "warning":
        _ok_bg, _ok_ab = "#d97706", "#b45309"
    else:
        _ok_bg, _ok_ab = "#dc2626", "#b91c1c"
    tk.Button(
        inner,
        text="OK",
        font=("Helvetica", 11, "bold"),
        fg="#ffffff",
        bg=_ok_bg,
        activebackground=_ok_ab,
        activeforeground="#ffffff",
        relief="flat",
        cursor="hand2",
        pady=10,
        command=_close,
    ).pack(fill="x", pady=(16, 0))

    win.protocol("WM_DELETE_WINDOW", _close)
    win.after_idle(lambda: (win.lift(), win.focus_force()))
    parent.update_idletasks()
    win.wait_window()


def ask_workpulse_totp(parent: tk.Misc) -> Optional[str]:
    """Modal 6-digit code entry; returns digits only or None if cancelled."""
    result: list = [None]

    win = tk.Toplevel(parent)
    win.title("WorkPulse — Two-step verification")
    win.geometry("420x340")
    win.resizable(False, False)
    win.configure(bg=_WPB_BG)
    win.transient(parent)
    win.attributes("-topmost", True)
    try:
        win.grab_set()
    except Exception:
        pass

    header_bg = "#6366f1"
    container = tk.Frame(win, bg=_WPB_BG)
    container.pack(fill="both", expand=True)

    header = tk.Frame(container, bg=header_bg, height=92)
    header.pack(fill="x")
    header.pack_propagate(False)
    tk.Label(
        header,
        text="Two-step verification",
        font=("Helvetica", 20, "bold"),
        fg="#ffffff",
        bg=header_bg,
    ).pack(anchor="w", padx=24, pady=(22, 0))
    tk.Label(
        header,
        text="Enter the 6-digit code from your authenticator app",
        font=("Helvetica", 11),
        fg="#c7d2fe",
        bg=header_bg,
    ).pack(anchor="w", padx=24, pady=(6, 0))

    _workpulse_stripe_row(container)

    body = tk.Frame(container, bg=_WPB_BG)
    body.pack(fill="both", expand=True, padx=20, pady=(16, 20))

    card = tk.Frame(body, bg=_WPB_CARD, highlightbackground="#c7d2fe", highlightthickness=1)
    card.pack(fill="both", expand=True)
    inner = tk.Frame(card, bg=_WPB_CARD, padx=22, pady=22)
    inner.pack(fill="both", expand=True)

    hint = tk.Label(
        inner,
        text="Same code you use when signing in on the website.",
        font=("Helvetica", 10),
        fg=_WPB_MUTED,
        bg=_WPB_CARD,
        wraplength=360,
        justify="left",
    )
    hint.pack(anchor="w", pady=(0, 12))

    err_var = tk.StringVar(value="")

    def _validate_p(proposed: str) -> bool:
        return proposed == "" or (proposed.isdigit() and len(proposed) <= 6)

    vcmd = (win.register(_validate_p), "%P")
    entry = tk.Entry(
        inner,
        font=("Helvetica", 22, "bold"),
        relief="flat",
        bg="#f8fafc",
        fg=_WPB_INK,
        insertbackground=_WPB_INK,
        highlightthickness=2,
        highlightbackground="#e2e8f0",
        highlightcolor="#818cf8",
        bd=0,
        justify="center",
        width=10,
        validate="key",
        validatecommand=vcmd,
    )
    entry.pack(fill="x", ipady=8, pady=(0, 8))
    entry.focus_set()

    err_lbl = tk.Label(inner, textvariable=err_var, font=("Helvetica", 10), fg="#dc2626", bg=_WPB_CARD)
    err_lbl.pack(anchor="w", pady=(0, 12))

    btn_row = tk.Frame(inner, bg=_WPB_CARD)
    btn_row.pack(fill="x")

    def _cancel() -> None:
        result[0] = None
        try:
            win.grab_release()
        except Exception:
            pass
        win.destroy()

    def _submit() -> None:
        raw = "".join(entry.get().strip().split())
        if len(raw) == 6 and raw.isdigit():
            result[0] = raw
            try:
                win.grab_release()
            except Exception:
                pass
            win.destroy()
        else:
            err_var.set("Enter exactly 6 digits (no spaces).")

    tk.Button(
        btn_row,
        text="Cancel",
        font=("Helvetica", 11, "bold"),
        fg="#475569",
        bg="#e2e8f0",
        activebackground="#cbd5e1",
        activeforeground="#334155",
        relief="flat",
        cursor="hand2",
        pady=10,
        command=_cancel,
    ).pack(side="left", fill="x", expand=True, padx=(0, 8))

    tk.Button(
        btn_row,
        text="Verify",
        font=("Helvetica", 11, "bold"),
        fg="#ffffff",
        bg="#10b981",
        activebackground="#059669",
        activeforeground="#ffffff",
        relief="flat",
        cursor="hand2",
        pady=10,
        command=_submit,
    ).pack(side="left", fill="x", expand=True, padx=(8, 0))

    entry.bind("<Return>", lambda e: _submit())
    win.protocol("WM_DELETE_WINDOW", _cancel)
    win.after_idle(lambda: (win.lift(), win.focus_force()))
    parent.update_idletasks()
    win.wait_window()
    return result[0]


class LoginDialog:
    _BG = "#eef2ff"
    _HEADER = "#6366f1"
    _CARD = "#ffffff"
    _INK = "#0f172a"
    _MUTED = "#64748b"
    _ENTRY_BG = "#f8fafc"
    _ENTRY_BORDER = "#e2e8f0"
    _ACCENT_FOCUS = "#818cf8"

    def __init__(self, on_login_success, root: Optional[tk.Tk] = None):
        self.on_login_success = on_login_success
        self.root = root if root is not None else tk.Tk()
        self.root.title("WorkPulse — Sign in")
        self.root.geometry("460x560")
        self.root.resizable(False, False)
        self.root.configure(bg=self._BG)

        container = tk.Frame(self.root, bg=self._BG)
        container.pack(fill="both", expand=True)

        header = tk.Frame(container, bg=self._HEADER, height=96)
        header.pack(fill="x")
        header.pack_propagate(False)
        tk.Label(
            header,
            text="WorkPulse",
            font=("Helvetica", 22, "bold"),
            fg="#ffffff",
            bg=self._HEADER,
        ).pack(anchor="w", padx=26, pady=(22, 0))
        tk.Label(
            header,
            text="Desktop time tracking — sign in to connect",
            font=("Helvetica", 11),
            fg="#c7d2fe",
            bg=self._HEADER,
        ).pack(anchor="w", padx=26, pady=(6, 0))

        stripe = tk.Frame(container, height=5, bg=self._BG)
        stripe.pack(fill="x")
        for hex_c in ("#22d3ee", "#a78bfa", "#34d399", "#fb923c"):
            tk.Frame(stripe, bg=hex_c, height=5).pack(side="left", fill="both", expand=True)

        body = tk.Frame(container, bg=self._BG)
        body.pack(fill="both", expand=True, padx=22, pady=(12, 22))

        card = tk.Frame(
            body,
            bg=self._CARD,
            highlightbackground="#c7d2fe",
            highlightthickness=1,
        )
        card.pack(fill="both", expand=True)

        inner = tk.Frame(card, bg=self._CARD, padx=22, pady=20)
        inner.pack(fill="both", expand=True)

        def _field_label(text: str) -> None:
            tk.Label(
                inner,
                text=text,
                font=("Helvetica", 10, "bold"),
                fg="#334155",
                bg=self._CARD,
                anchor="w",
            ).pack(fill="x", pady=(0, 4))

        def _entry(**kwargs) -> tk.Entry:
            e = tk.Entry(
                inner,
                font=("Helvetica", 11),
                relief="flat",
                bg=self._ENTRY_BG,
                fg=self._INK,
                insertbackground=self._INK,
                highlightthickness=2,
                highlightbackground=self._ENTRY_BORDER,
                highlightcolor=self._ACCENT_FOCUS,
                bd=0,
                **kwargs,
            )
            return e

        _field_label("Backend API URL")
        self.api_entry = _entry(width=38)
        self.api_entry.insert(0, DEFAULT_API_BASE)
        self.api_entry.pack(fill="x", ipady=6, pady=(0, 12))

        _field_label("Email")
        self.email_entry = _entry(width=38)
        self.email_entry.pack(fill="x", ipady=6, pady=(0, 12))

        _field_label("Password")
        self.pass_entry = _entry(width=38, show="•")
        self.pass_entry.pack(fill="x", ipady=6, pady=(0, 10))

        tk.Label(
            inner,
            text="Optional: setup key from the website (base32) only if you want automatic codes.\n"
                 "Leave empty — you do not need a key; you will get a 6-digit code prompt like the website.",
            font=("Helvetica", 9),
            fg=self._MUTED,
            bg=self._CARD,
            justify="left",
            anchor="w",
        ).pack(fill="x", pady=(0, 4))
        self.totp_entry = _entry(width=38, show="•")
        self.totp_entry.pack(fill="x", ipady=6, pady=(0, 18))

        self.login_btn = tk.Button(
            inner,
            text="Sign in",
            font=("Helvetica", 12, "bold"),
            fg="#ffffff",
            bg="#10b981",
            activebackground="#059669",
            activeforeground="#ffffff",
            relief="flat",
            cursor="hand2",
            pady=12,
            command=self.handle_login,
        )
        self.login_btn.pack(fill="x")

    def handle_login(self):
        api_url  = self.api_entry.get().strip()
        email    = self.email_entry.get().strip()
        password = self.pass_entry.get().strip()

        if not (api_url and email and password):
            show_workpulse_alert(self.root, "Missing information", "API URL, email, and password are required.", "warning")
            return

        self.login_btn.config(state=tk.DISABLED, text="Signing in…", bg="#6ee7b7")
        self.root.update()

        temp_agent = DesktopAgent(api_url=api_url, email=email, password=password)
        totp_raw = self.totp_entry.get().strip()
        if totp_raw:
            temp_agent.totp_secret = totp_raw
        else:
            # Empty field = use phone-style 6-digit code only. Ignore invalid/old config.json secrets.
            loaded = getattr(temp_agent, "totp_secret", None)
            temp_agent.totp_secret = loaded if _totp_secret_usable(loaded) else None
        if temp_agent.login(interactive_parent=self.root):
            att_id, status_ok = temp_agent.fetch_current_attendance_id()
            if att_id:
                temp_agent.attendance_id = att_id
                temp_agent.save_config()
                temp_agent.setup_autostart()
                self.on_login_success(temp_agent)
                self.root.withdraw()
            elif not status_ok:
                show_workpulse_alert(
                    self.root,
                    "Connection error",
                    "Signed in, but could not reach the server to verify clock-in.\nCheck your network and try again.",
                    "error",
                )
                self.login_btn.config(state=tk.NORMAL, text="Sign in", bg="#10b981")
            else:
                show_workpulse_alert(
                    self.root,
                    "Not clocked in",
                    "You're signed in, but there is no active clock-in session.\nPlease clock in from the web app first.",
                    "warning",
                )
                self.login_btn.config(state=tk.NORMAL, text="Sign in", bg="#10b981")
        else:
            hint = getattr(temp_agent, "_last_auth_error", None) or (
                "Invalid URL, email, or password.\n\n"
                "If you use 2FA, enter the 6-digit code when prompted after Sign in."
            )
            show_workpulse_alert(self.root, "Sign-in failed", hint, "error")
            self.login_btn.config(state=tk.NORMAL, text="Sign in", bg="#10b981")

    def run(self):
        self.root.mainloop()


# ─── Idle Alert Dialog ────────────────────────────────────────────────────────
class IdleAlertDialog(tk.Toplevel):
    TIMEOUT = 60
    _BG = "#ecfeff"
    _HEADER = "#0e7490"

    def __init__(self, parent, on_response):
        super().__init__(parent)
        self.on_response = on_response
        self._responded = False
        self.seconds_left = self.TIMEOUT

        self.title("WorkPulse — Still there?")
        self.geometry("420x508")
        self.resizable(False, False)
        self.attributes("-topmost", True)
        self.configure(bg=self._BG)
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", lambda: self.respond(False))

        top = tk.Frame(self, bg=self._HEADER, height=56)
        top.pack(fill="x")
        top.pack_propagate(False)
        tk.Label(
            top,
            text="Inactivity check",
            font=("Helvetica", 13, "bold"),
            fg="#ffffff",
            bg=self._HEADER,
        ).pack(anchor="w", padx=20, pady=16)

        stripe = tk.Frame(self, height=4, bg=self._BG)
        stripe.pack(fill="x")
        for c in ("#22d3ee", "#818cf8", "#34d399"):
            tk.Frame(stripe, bg=c, height=4).pack(side="left", fill="both", expand=True)

        tk.Label(
            self,
            text="Hi — it’s been quiet.\nAre you still working?",
            font=("Helvetica", 16, "bold"),
            bg=self._BG,
            fg="#155e75",
            justify="center",
        ).pack(pady=(28, 8))
        tk.Label(
            self,
            text="Any click or keypress counts as activity.",
            font=("Helvetica", 10),
            fg="#0f766e",
            bg=self._BG,
        ).pack(pady=(0, 22))

        self.canvas = tk.Canvas(self, width=200, height=200, bg=self._BG, highlightthickness=0)
        self.canvas.pack()
        self.canvas.create_oval(20, 20, 180, 180, outline="#cffafe", width=8)
        self.circle = self.canvas.create_arc(
            20, 20, 180, 180, start=90, extent=359, outline="#a855f7", width=8, style="arc"
        )
        self.timer_label = self.canvas.create_text(
            100, 100, text=str(self.TIMEOUT), font=("Helvetica", 40, "bold"), fill="#7c3aed"
        )
        btn_frame = tk.Frame(self, bg=self._BG)
        btn_frame.pack(pady=36)

        tk.Button(
            btn_frame,
            text="Not working",
            font=("Helvetica", 10, "bold"),
            fg="#64748b",
            bg="#f1f5f9",
            activebackground="#e2e8f0",
            activeforeground="#475569",
            relief="flat",
            cursor="hand2",
            padx=18,
            pady=11,
            command=lambda: self.respond(False),
        ).pack(side="left", padx=8)
        tk.Button(
            btn_frame,
            text="I’m working",
            font=("Helvetica", 10, "bold"),
            fg="white",
            bg="#10b981",
            activebackground="#059669",
            activeforeground="white",
            relief="flat",
            cursor="hand2",
            padx=26,
            pady=11,
            command=lambda: self.respond(True),
        ).pack(side="left", padx=8)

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


def _format_hhmmss(total_seconds: float) -> str:
    if total_seconds < 0:
        total_seconds = 0
    s = int(total_seconds)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


class WorkPulseStatusWindow:
    """Small dashboard: session timer, status, logout."""
    instance: Optional["WorkPulseStatusWindow"] = None

    _WIN_BG = "#0b1020"
    _CARD_BG = "#151c32"
    _CARD_BORDER = "#312e81"

    def __init__(self, root: tk.Tk):
        WorkPulseStatusWindow.instance = self
        self.root = root
        self.win = tk.Toplevel(root)
        self.win.title("WorkPulse — Tracking")
        self.win.geometry("360x300")
        self.win.resizable(False, False)
        self.win.configure(bg=self._WIN_BG)
        try:
            self.win.transient(root)
        except Exception:
            pass

        stripe = tk.Frame(self.win, height=5, bg=self._WIN_BG)
        stripe.pack(fill="x")
        for c in ("#34d399", "#22d3ee", "#a78bfa", "#fb923c"):
            tk.Frame(stripe, bg=c, height=5).pack(side="left", fill="both", expand=True)

        head = tk.Frame(self.win, bg=self._WIN_BG)
        head.pack(fill="x", padx=18, pady=(14, 6))
        tk.Label(
            head,
            text="WorkPulse",
            font=("Helvetica", 17, "bold"),
            fg="#f0abfc",
            bg=self._WIN_BG,
        ).pack(side="left")
        tk.Label(
            head,
            text="  ●",
            font=("Helvetica", 12),
            fg="#34d399",
            bg=self._WIN_BG,
        ).pack(side="left")

        self.status_var = tk.StringVar(value="Starting…")
        self.status_lbl = tk.Label(
            self.win,
            textvariable=self.status_var,
            font=("Helvetica", 11),
            fg="#e2e8f0",
            bg=self._WIN_BG,
        )
        self.status_lbl.pack(pady=(0, 12))

        card_frame = tk.Frame(
            self.win,
            bg=self._CARD_BORDER,
            highlightthickness=0,
        )
        card_frame.pack(fill="x", padx=16, pady=(0, 10))

        inner = tk.Frame(card_frame, bg=self._CARD_BG)
        inner.pack(fill="x", padx=2, pady=2)

        pad = tk.Frame(inner, bg=self._CARD_BG)
        pad.pack(fill="x", padx=14, pady=12)

        tk.Label(
            pad, text="Tracking session", font=("Helvetica", 9), fg="#94a3b8", bg=self._CARD_BG
        ).pack(anchor="w")
        self.session_var = tk.StringVar(value="00:00:00")
        tk.Label(
            pad,
            textvariable=self.session_var,
            font=("Consolas", 23, "bold"),
            fg="#2dd4bf",
            bg=self._CARD_BG,
        ).pack(anchor="w", pady=(2, 10))

        tk.Label(
            pad, text="Agent uptime", font=("Helvetica", 9), fg="#94a3b8", bg=self._CARD_BG
        ).pack(anchor="w")
        self.uptime_var = tk.StringVar(value="00:00:00")
        tk.Label(
            pad,
            textvariable=self.uptime_var,
            font=("Consolas", 14, "bold"),
            fg="#7dd3fc",
            bg=self._CARD_BG,
        ).pack(anchor="w", pady=(2, 0))

        self.email_var = tk.StringVar(value="")
        tk.Label(
            self.win,
            textvariable=self.email_var,
            font=("Helvetica", 9),
            fg="#a5b4fc",
            bg=self._WIN_BG,
        ).pack(pady=(0, 10))

        btn_row = tk.Frame(self.win, bg=self._WIN_BG)
        btn_row.pack(fill="x", padx=16, pady=(0, 14))

        def do_logout():
            ag = _current_agent[0]
            if ag:
                ag.logout()

        def do_quit():
            ag = _current_agent[0]
            if ag:
                ag.stop()
            try:
                root.quit()
            except Exception:
                pass

        tk.Button(
            btn_row,
            text="Log out",
            font=("Helvetica", 10, "bold"),
            fg="white",
            bg="#6366f1",
            activebackground="#4f46e5",
            activeforeground="white",
            relief="flat",
            padx=16,
            pady=8,
            cursor="hand2",
            command=do_logout,
        ).pack(side="left", expand=True, fill="x", padx=(0, 6))

        tk.Button(
            btn_row,
            text="Quit app",
            font=("Helvetica", 10, "bold"),
            fg="#e2e8f0",
            bg="#334155",
            activebackground="#475569",
            activeforeground="#f1f5f9",
            relief="flat",
            padx=16,
            pady=8,
            cursor="hand2",
            command=do_quit,
        ).pack(side="left", expand=True, fill="x", padx=(6, 0))

        self._tick()

    def _tick(self):
        try:
            if not self.win.winfo_exists():
                return
        except Exception:
            return

        ag = _current_agent[0]
        now = time.time()

        if ag and getattr(ag, "email", None):
            self.email_var.set(ag.email)

        status_fg = "#94a3b8"
        if ag and ag.is_running:
            loop_start = getattr(ag, "_agent_loop_started_at", None)
            if loop_start:
                self.uptime_var.set(_format_hhmmss(now - loop_start))
            else:
                self.uptime_var.set("00:00:00")

            if ag.attendance_id and getattr(ag, "_listeners_started", False):
                ts = getattr(ag, "tracking_session_start", None)
                if ts:
                    self.session_var.set(_format_hhmmss(now - ts))
                else:
                    self.session_var.set("00:00:00")
                if getattr(ag, "user_is_idle", False):
                    self.status_var.set("● Idle (confirm if prompted)")
                    status_fg = "#fbbf24"
                else:
                    self.status_var.set("● Tracking — clocked in")
                    status_fg = "#34d399"
            elif ag.attendance_id:
                self.session_var.set("00:00:00")
                self.status_var.set("○ Connecting…")
                status_fg = "#38bdf8"
            else:
                self.session_var.set("— — —")
                self.status_var.set("○ Paused — clock in via web app")
                status_fg = "#cbd5e1"
        else:
            self.uptime_var.set("00:00:00")
            self.session_var.set("— — —")
            self.status_var.set("Stopped")
            status_fg = "#fb7185"

        try:
            self.status_lbl.config(fg=status_fg)
        except Exception:
            pass

        self.win.after(1000, self._tick)

    def lift_to_front(self):
        try:
            self.win.deiconify()
            self.win.lift()
            self.win.attributes("-topmost", True)
            self.win.after(400, lambda: self.win.attributes("-topmost", False))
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

        self.token: Optional[str] = None
        self.attendance_id: Optional[int] = None
        self.email: Optional[str] = None
        self.password: Optional[str] = None
        self.totp_secret: Optional[str] = None
        self._last_auth_error: Optional[str] = None
        self.tracking_session_start: Optional[float] = None
        self._agent_loop_started_at: Optional[float] = None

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
        self.api_url      = (api_url if api_url else DEFAULT_API_BASE)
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
                if not self.totp_secret:  self.totp_secret   = c.get("totp_secret")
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
                    "totp_secret":   self.totp_secret,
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
    def login(self, interactive_parent: Optional[tk.Misc] = None) -> bool:
        if not (self.api_url and self.email and self.password):
            return False
        self._last_auth_error = None
        try:
            resp = self._make_session().post(
                f"{self.api_url}/auth/token",
                data={"username": self.email, "password": self.password},
                timeout=15,
            )
            if resp.status_code != 200:
                if resp.status_code in (401, 403):
                    logging.warning("Auth failed – password changed or token revoked.")
                    self.ui_queue.put("REAUTH_REQUIRED")
                logging.warning("Login returned HTTP %s", resp.status_code)
                return False

            data = resp.json()
            if data.get("access_token"):
                self.token = data["access_token"]
                self.save_config()
                return True

            if data.get("setup_required"):
                self._last_auth_error = (
                    "Complete two-factor (2FA) setup in the web browser first, then use this app."
                )
                logging.error(self._last_auth_error)
                return False

            if data.get("mfa_required"):
                mfa_token = data.get("mfa_token")
                if not mfa_token:
                    self._last_auth_error = "Server did not return an MFA token. Try again."
                    return False

                code: Optional[str] = None
                if self.totp_secret:
                    try:
                        code = pyotp.TOTP(self.totp_secret.strip().replace(" ", "")).now()
                    except Exception as ex:
                        logging.warning(
                            "Stored TOTP secret is not valid base32 — clearing it; use 6-digit code if prompted. %s",
                            ex,
                        )
                        self.totp_secret = None
                if code is None and interactive_parent is not None:
                    try:
                        interactive_parent.update_idletasks()
                        interactive_parent.update()
                    except Exception:
                        pass
                    code = ask_workpulse_totp(interactive_parent)

                if not code:
                    self._last_auth_error = (
                        "2FA is required.\n\n"
                        "Enter the 6-digit code when prompted after login, "
                        "or add an optional setup key in the box below to generate codes automatically, "
                        "or set totp_secret in config.json for background re-login."
                    )
                    logging.error("MFA required but no code and no totp_secret.")
                    return False

                v = self._make_session().post(
                    f"{self.api_url}/auth/2fa/verify",
                    json={"mfa_token": mfa_token, "code": code},
                    timeout=15,
                )
                if v.status_code == 200:
                    tok = v.json().get("access_token")
                    if not tok:
                        self._last_auth_error = "Server did not return an access token after 2FA."
                        logging.error(self._last_auth_error)
                        return False
                    self.token = tok
                    self.save_config()
                    return True
                if v.status_code == 401:
                    self._last_auth_error = (
                        "Invalid or expired 2FA code, or login step timed out.\n"
                        "Try again with a fresh code (changes every 30 seconds)."
                    )
                else:
                    self._last_auth_error = (
                        f"2FA verification failed (HTTP {v.status_code}). Check network or try logging in on the web."
                    )
                logging.warning("MFA verify returned HTTP %s", v.status_code)
                return False

            self._last_auth_error = "Unexpected response from login. Contact support."
            logging.warning("Unexpected login JSON: keys=%s", list(data.keys()))
            return False
        except Exception as e:
            logging.error("Login error: %s", e)
            self._last_auth_error = f"Login error: {e}"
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
        lo, hi = min(SCREENSHOT_MIN, SCREENSHOT_MAX), max(SCREENSHOT_MIN, SCREENSHOT_MAX)
        return time.time() + random.randint(lo, hi)

    def _defer_screenshot_after_idle(self) -> None:
        """If the next shot was due while we were idle, wait a fresh random interval (no burst)."""
        if time.time() >= self.next_screenshot_time:
            self.next_screenshot_time = self._schedule_next_screenshot()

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
            self.tracking_session_start = time.time()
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
        self.tracking_session_start = None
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
        self._agent_loop_started_at = time.time()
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
            if self.tracking_session_start is None:
                self.tracking_session_start = time.time()
        else:
            logging.info("Not clocked in – waiting for clock-in.")

        # Background screenshot — shared state between main loop and worker thread
        _ss_result: dict = {"key": None, "ready": False}
        _ss_lock = threading.Lock()
        _ss_thread: Optional[threading.Thread] = None
        _ss_invalidate: list = [0]  # bumped on clock-out so late uploads are not attached to pulses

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
                        _ss_invalidate[0] += 1
                        with _ss_lock:
                            _ss_result["key"] = None
                            _ss_result["ready"] = False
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
                        if self.tracking_session_start is None:
                            self.tracking_session_start = time.time()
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
                        self._defer_screenshot_after_idle()

                # ── Offline queue drain ───────────────────────────────────────────
                if HAS_STORAGE and now - self.last_drain_time >= DRAIN_INTERVAL:
                    self.last_drain_time = now
                    pc, sc = queue_counts(self.base_dir)
                    if pc > 0 or sc > 0:
                        threading.Thread(target=self._drain_queue, daemon=True).start()

                # ── Screenshot (in background thread) ─────────────────────────────
                if now >= self.next_screenshot_time and not self.user_is_idle:
                    if _ss_thread is None or not _ss_thread.is_alive():
                        submit_gen = _ss_invalidate[0]
                        with _ss_lock:
                            _ss_result["key"] = None
                            _ss_result["ready"] = False

                        def _run_ss(res, lk, gen_snapshot: int):
                            key = self._take_and_upload_screenshot()
                            with lk:
                                if _ss_invalidate[0] != gen_snapshot:
                                    return
                                res["key"] = key
                                res["ready"] = True

                        _ss_thread = threading.Thread(
                            target=_run_ss,
                            args=(_ss_result, _ss_lock, submit_gen),
                            daemon=True,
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
                self._defer_screenshot_after_idle()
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
            tref = _tray_icon_ref[0]
            if tref:
                tref.stop()
                _tray_icon_ref[0] = None
            elif self.icon:
                self.icon.stop()
                self.icon = None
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
        ag = _current_agent[0]
        if ag:
            ag.stop()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_window_close)

    threading.Thread(target=agent.run, daemon=True).start()

    if _agent_shell_bootstrapped[0]:
        return

    _agent_shell_bootstrapped[0] = True

    def _lift_status_window():
        sw = WorkPulseStatusWindow.instance
        if sw:
            root.after(0, sw.lift_to_front)

    # UI queue pump (runs on main Tk thread; always uses current _current_agent)
    def _pump():
        ag = _current_agent[0]
        if ag is not None:
            try:
                while True:
                    task = ag.ui_queue.get_nowait()
                    if isinstance(task, tuple):
                        logging.info("UI: %s", task[1] if len(task) > 1 else task[0])
                    elif task == "SHOW_IDLE_ALERT":
                        ag._show_idle_alert()
                    elif task == "REAUTH_REQUIRED":
                        try:
                            root.deiconify()
                            root.lift()
                        except Exception:
                            pass

                        def _reauth_ok(new_agent):
                            cur = _current_agent[0]
                            if cur:
                                cur.token = new_agent.token
                                cur.password = new_agent.password
                                cur.totp_secret = new_agent.totp_secret
                                cur.attendance_id = new_agent.attendance_id
                                cur.save_config()
                                logging.info("Re-authentication successful.")

                        dlg = LoginDialog(_reauth_ok, root)
                        cur = _current_agent[0]
                        dlg.email_entry.delete(0, "end")
                        dlg.email_entry.insert(0, (cur.email if cur else "") or "")
                        dlg.totp_entry.delete(0, "end")
                        if cur and cur.totp_secret and _totp_secret_usable(cur.totp_secret):
                            dlg.totp_entry.insert(0, cur.totp_secret)
                        dlg.root.deiconify()
                    elif task == "OPEN_GUI":
                        _lift_status_window()
                    elif task == "LOGOUT":
                        def _relogin_ok(new_agent):
                            start_agent_thread(new_agent, root)

                        LoginDialog(_relogin_ok, root).root.deiconify()
            except queue.Empty:
                pass
        root.after(100, _pump)

    _pump()

    WorkPulseStatusWindow(root)

    # System tray (menu always targets _current_agent[0])
    if HAS_TRAY:
        def _tray():
            try:
                img = Image.new("RGB", (64, 64), color=(16, 185, 129))

                def _logout_tray(icon, item):
                    a = _current_agent[0]
                    if a:
                        a.logout()

                def _show_tray(icon, item):
                    _lift_status_window()

                def _quit_tray(icon, item):
                    a = _current_agent[0]
                    if a:
                        a.stop()
                    root.after(0, root.quit)

                menu = pystray.Menu(
                    pystray.MenuItem("Show window", _show_tray),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem("Log out & switch user", _logout_tray),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem("Stop & exit", _quit_tray),
                )
                ico = pystray.Icon("workpulse", img, "WorkPulse — time tracking", menu)
                _tray_icon_ref[0] = ico
                cur = _current_agent[0]
                if cur:
                    cur.icon = ico
                ico.run()
            except Exception as e:
                logging.error("Tray error: %s", e)

        threading.Thread(target=_tray, daemon=True).start()
    else:
        logging.info("System Tray not available — use the status window for controls.")


WORKPULSE_IPC_HOST = "127.0.0.1"
WORKPULSE_IPC_PORT_DEFAULT = 54321


def _workpulse_ipc_port_start() -> int:
    raw = os.environ.get("WORKPULSE_IPC_PORT", "")
    if raw.strip():
        try:
            return max(1024, min(65535, int(raw.strip(), 10)))
        except ValueError:
            pass
    return WORKPULSE_IPC_PORT_DEFAULT


def _workpulse_instance_state_path() -> str:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(
            os.path.expanduser("~"), "AppData", "Local"
        )
        d = os.path.join(base, "WorkPulse")
    else:
        rd = os.environ.get("XDG_RUNTIME_DIR")
        if rd:
            d = os.path.join(rd, "workpulse")
        else:
            d = os.path.join(tempfile.gettempdir(), f"workpulse-{os.getuid()}")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return os.path.join(d, "instance.state")


def _read_instance_state(path: str) -> Optional[tuple[int, int, str]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
        if len(lines) < 3:
            return None
        return int(lines[0]), int(lines[1]), lines[2]
    except (OSError, ValueError):
        return None


def _ipc_format_line(cmd: str, token: str) -> bytes:
    return f"WORKPULSE_IPC v1 {token} {cmd}\n".encode("utf-8")


def _ipc_parse_command(data: bytes, token: str) -> Optional[str]:
    try:
        line = data.decode("utf-8", "ignore").split("\n", 1)[0].strip()
    except Exception:
        return None
    parts = line.split()
    if len(parts) != 4 or parts[0] != "WORKPULSE_IPC" or parts[1] != "v1" or parts[2] != token:
        return None
    if parts[3] in ("OPEN_GUI", "STOP"):
        return parts[3]
    return None


def _ipc_send_with_ack(host: str, port: int, token: str, cmd: str) -> bool:
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(3.0)
        s.connect((host, port))
        s.sendall(_ipc_format_line(cmd, token))
        resp = s.recv(32)
        return bool(resp.startswith(b"OK"))
    except (OSError, socket.timeout):
        return False
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass


def _try_acquire_instance_lock(path: str) -> Optional[int]:
    """
    Non-blocking exclusive lock on the instance state file.
    Returns an fd to keep open for the process lifetime, or None if another
    instance holds the lock.
    """
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if sys.platform == "win32":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        elif _HAS_FCNTL:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            os.close(fd)
            return None
    except (BlockingIOError, OSError):
        os.close(fd)
        return None
    return fd


def start_workpulse_ipc_server(root: tk.Tk) -> str:
    """
    Single instance: file lock (Windows/Unix) + TCP with token + OK ack.
    Avoids false handoffs when an unrelated service uses the same port range.
    Returns "run" to start the GUI, "exit_ok" if this process should exit 0
    (focused another instance), "exit_err" if the user should retry (--stop, etc.).
    """
    state_path = _workpulse_instance_state_path()
    lock_fd = _try_acquire_instance_lock(state_path)

    if lock_fd is None:
        for _ in range(55):
            st = _read_instance_state(state_path)
            if st:
                _pid, port, tok = st
                if _ipc_send_with_ack(WORKPULSE_IPC_HOST, port, tok, "OPEN_GUI"):
                    logging.info("Focused existing WorkPulse window.")
                    return "exit_ok"
            time.sleep(0.04)
        lock_fd = _try_acquire_instance_lock(state_path)
        if lock_fd is None:
            logging.error(
                "WorkPulse is already running but did not respond. "
                "Try closing it from the tray or: WorkPulseAgent --stop"
            )
            return "exit_err"

    port_start = _workpulse_ipc_port_start()
    token = secrets.token_hex(16)
    srv = None
    bound_port = None
    for port in range(port_start, min(port_start + 24, 65536)):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((WORKPULSE_IPC_HOST, port))
            bound_port = port
            srv = s
            break
        except OSError:
            s.close()
    if srv is None:
        try:
            os.close(lock_fd)
        except Exception:
            pass
        logging.error("Could not bind WorkPulse IPC port (range exhausted).")
        sys.exit(1)

    try:
        os.ftruncate(lock_fd, 0)
        os.write(lock_fd, f"{os.getpid()}\n{bound_port}\n{token}\n".encode("utf-8"))
        try:
            os.fsync(lock_fd)
        except Exception:
            pass
    except OSError as e:
        logging.warning("Could not write instance state: %s", e)

    srv.listen(8)
    root._workpulse_ipc_lock_fd = lock_fd  # noqa: SLF001
    root._workpulse_ipc_srv = srv  # noqa: SLF001
    root._workpulse_ipc_token = token  # noqa: SLF001

    def _handle_open_gui():
        try:
            root.deiconify()
            root.lift()
            root.focus_force()
        except Exception:
            pass
        ag = _current_agent[0]
        if ag:
            ag.open_gui()
        else:
            sw = WorkPulseStatusWindow.instance
            if sw:
                try:
                    sw.lift_to_front()
                except Exception:
                    pass

    def _handle_stop():
        ag = _current_agent[0]
        if ag:
            ag.stop()
        try:
            root.quit()
        except Exception:
            pass

    def _ipc_loop():
        try:
            tok = token
            while True:
                srv.settimeout(1.0)
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                try:
                    data = conn.recv(4096)
                    cmd = _ipc_parse_command(data, tok)
                    if cmd == "OPEN_GUI":
                        conn.sendall(b"OK\n")
                        root.after(0, _handle_open_gui)
                    elif cmd == "STOP":
                        conn.sendall(b"OK\n")
                        root.after(0, _handle_stop)
                    else:
                        conn.sendall(b"NO\n")
                except Exception as e:
                    logging.error("IPC client error: %s", e)
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
        except Exception as e:
            logging.error("IPC error: %s", e)
        finally:
            try:
                srv.close()
            except Exception:
                pass

    threading.Thread(target=_ipc_loop, daemon=True).start()
    return "run"


def send_stop_signal() -> bool:
    """Connect to running agent and send STOP. Returns True if agent was running."""
    st = _read_instance_state(_workpulse_instance_state_path())
    if not st:
        return False
    _, port, token = st
    return _ipc_send_with_ack(WORKPULSE_IPC_HOST, port, token, "STOP")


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
            print("  Env WORKPULSE_API_URL        Override default API base (else https://api.projectsoftware.com/api/v1)")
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

    _ipc_mode = start_workpulse_ipc_server(root)
    if _ipc_mode == "exit_ok":
        sys.exit(0)
    if _ipc_mode == "exit_err":
        sys.exit(1)

    def on_success(authenticated_agent: DesktopAgent):
        start_agent_thread(authenticated_agent, root)

    if not (agent.api_url and agent.token):
        LoginDialog(on_success, root).root.deiconify()
    else:
        on_success(agent)

    root.mainloop()
