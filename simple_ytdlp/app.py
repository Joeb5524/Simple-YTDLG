"""
SimpleYTDLP - a lightweight, older-user-friendly GUI wrapper around yt-dlp.

The app intentionally hides most yt-dlp complexity. It supports:
- multi-link queues
- video/audio mode
- best/smaller quality choices
- default Downloads folder output
- progress bar and plain-English status messages
- history
- open file / open folder buttons
- basic dependency check/update

This is a GUI wrapper only. Users are responsible for downloading content they own
or have permission to save.
"""

from __future__ import annotations

import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Iterable, Optional

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_NAME = "SimpleYTDLP"
APP_DISPLAY_NAME = "Simple Video Downloader"
APP_VERSION = "1.2.1"
APP_RELEASES_URL = "https://github.com/Joeb5524/Simple-YTDLG/releases/latest"
APP_RELEASES_API_URL = "https://api.github.com/repos/Joeb5524/Simple-YTDLG/releases/latest"

URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
PERCENT_RE = re.compile(r"\[download\]\s+(\d{1,3}(?:\.\d+)?)%")
DESTINATION_RE = re.compile(r"Destination:\s+(.+)$")
MERGE_RE = re.compile(r"Merging formats into\s+\"(.+?)\"")
MOVE_RE = re.compile(r"Moving file\s+\"(.+?)\"\s+to\s+\"(.+?)\"")
AFTER_MOVE_FILE_RE = re.compile(r"^FINAL_FILE:(.+)$")


@dataclass
class DownloadJob:
    url: str
    mode: str
    quality: str
    status: str = "Waiting"
    file_path: str = ""


class AppPaths:
    """Centralises paths for settings, history and runtime resources."""

    def __init__(self) -> None:
        self.home = Path.home()
        self.downloads = self._downloads_folder()
        self.config_dir = self._config_folder()
        self.settings_file = self.config_dir / "settings.json"
        self.history_file = self.config_dir / "history.json"
        self.downloader_dir = self.config_dir / "downloader"
        self.config_dir.mkdir(parents=True, exist_ok=True)

    def _downloads_folder(self) -> Path:
        # Works well for Windows and most desktop Linux/macOS setups.
        return self.home / "Downloads"

    def _config_folder(self) -> Path:
        if platform.system() == "Windows":
            base = os.environ.get("LOCALAPPDATA") or str(self.home / "AppData" / "Local")
            return Path(base) / APP_NAME
        if platform.system() == "Darwin":
            return self.home / "Library" / "Application Support" / APP_NAME
        return self.home / ".config" / APP_NAME


def resource_path(*parts: str) -> Path:
    """Returns a bundled resource path for local and packaged runs."""
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidate = exe_dir.joinpath(*parts)
        if candidate.exists():
            return candidate
        bundle_dir = Path(getattr(sys, "_MEIPASS", exe_dir))
        return bundle_dir.joinpath(*parts)
    return Path(__file__).resolve().parents[1].joinpath(*parts)


def hide_console_startupinfo() -> Optional[subprocess.STARTUPINFO]:
    if platform.system() != "Windows":
        return None
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    return startupinfo


def check_folder_writable(folder: Path) -> None:
    """Raise OSError if a file cannot be created in folder.

    Actually creating a file is the only reliable check on Windows. tempfile is
    avoided because it can retry for a very long time when access is denied.
    """
    probe = folder / f".{APP_NAME}-{uuid.uuid4().hex}.tmp"
    with probe.open("x"):
        pass
    probe.unlink()


def stop_process_tree(process: subprocess.Popen[str]) -> None:
    """Stop a process and everything it started.

    yt-dlp.exe is a one-file build: the process we launch is only a bootstrapper
    that runs the real downloader as a child. On Windows, terminating the parent
    leaves that child downloading, so the whole tree has to be stopped.
    """
    if process.poll() is not None:
        return
    if platform.system() == "Windows":
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                startupinfo=hide_console_startupinfo(),
                timeout=10,
            )
            if result.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        process.terminate()
    except OSError:
        pass


class SimpleYTDLPApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.paths = AppPaths()
        self.settings = self.load_settings()
        self.message_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.jobs: list[DownloadJob] = []
        self.worker: Optional[threading.Thread] = None
        self.current_process: Optional[subprocess.Popen[str]] = None
        self.cancel_requested = False
        self.current_file_path: Optional[Path] = None
        self.last_completed_file: Optional[Path] = None
        self.details_visible = False

        self.title(f"{APP_DISPLAY_NAME} {APP_VERSION}")
        self.configure_window_size()
        self.protocol("WM_DELETE_WINDOW", self.on_close)

        self.setup_style()
        self.build_ui()
        self.after(100, self.process_queue)
        self.after(300, self.offer_clipboard_url)

    # ------------------------------------------------------------------
    # Settings and history
    # ------------------------------------------------------------------
    def load_settings(self) -> dict:
        default = {
            "save_dir": str(self.paths.downloads),
            "mode": "video",
            "quality": "best",
            "show_details": False,
            "dark_mode": False,
        }
        try:
            if self.paths.settings_file.exists():
                loaded = json.loads(self.paths.settings_file.read_text(encoding="utf-8"))
                default.update({k: v for k, v in loaded.items() if k in default})
        except Exception:
            pass
        return default

    def save_settings(self) -> None:
        self.settings.update(
            {
                "save_dir": self.save_dir_var.get(),
                "mode": self.mode_var.get(),
                "quality": self.quality_var.get(),
                "show_details": self.details_visible,
                "dark_mode": self.dark_mode_var.get() if hasattr(self, "dark_mode_var") else False,
            }
        )
        try:
            self.paths.settings_file.write_text(json.dumps(self.settings, indent=2), encoding="utf-8")
        except OSError:
            pass  # Not being able to remember settings should never block a download.

    def load_history(self) -> list[dict]:
        try:
            if self.paths.history_file.exists():
                data = json.loads(self.paths.history_file.read_text(encoding="utf-8"))
                return data if isinstance(data, list) else []
        except Exception:
            pass
        return []

    def append_history(self, job: DownloadJob) -> None:
        history = self.load_history()
        history.insert(
            0,
            {
                "url": job.url,
                "mode": job.mode,
                "quality": job.quality,
                "file_path": job.file_path,
                "downloaded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
        history = history[:100]
        self.paths.history_file.write_text(json.dumps(history, indent=2), encoding="utf-8")

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------
    def configure_window_size(self) -> None:
        screen_width = self.winfo_screenwidth()
        screen_height = self.winfo_screenheight()
        width = min(950, max(760, screen_width - 80))
        height = min(720, max(540, screen_height - 120))
        self.minsize(760, 540)
        self.geometry(f"{width}x{height}")

    def dark_mode_enabled(self) -> bool:
        if hasattr(self, "dark_mode_var"):
            return bool(self.dark_mode_var.get())
        return bool(self.settings.get("dark_mode", False))

    def theme_colors(self) -> dict[str, str]:
        if self.dark_mode_enabled():
            return {
                "window": "#101418",
                "card": "#1a2027",
                "field": "#0f141a",
                "field_alt": "#141a21",
                "text": "#e5edf4",
                "heading": "#f8fafc",
                "subtle": "#9aa8b7",
                "border": "#3c4652",
                "button": "#27313d",
                "button_active": "#334153",
                "accent": "#2f6fed",
                "accent_active": "#3b7cff",
                "disabled": "#7f8a96",
                "selection": "#2f6fed",
            }
        return {
            "window": "#f4f6f8",
            "card": "#ffffff",
            "field": "#ffffff",
            "field_alt": "#ffffff",
            "text": "#17212b",
            "heading": "#0f172a",
            "subtle": "#475569",
            "border": "#cbd5e1",
            "button": "#e2e8f0",
            "button_active": "#cbd5e1",
            "accent": "#2563eb",
            "accent_active": "#1d4ed8",
            "disabled": "#94a3b8",
            "selection": "#2563eb",
        }

    def setup_style(self) -> None:
        self.colors = self.theme_colors()
        self.configure(bg=self.colors["window"])
        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")

        base_font = ("Segoe UI", 13)
        heading_font = ("Segoe UI", 20, "bold")
        button_font = ("Segoe UI", 13, "bold")

        self.option_add("*Font", base_font)
        self.option_add("*TCombobox*Listbox.font", base_font)

        style.configure("TFrame", background=self.colors["window"])
        style.configure("Card.TFrame", background=self.colors["card"], relief="flat")
        style.configure("TLabel", background=self.colors["window"], foreground=self.colors["text"], font=base_font)
        style.configure("Card.TLabel", background=self.colors["card"], foreground=self.colors["text"], font=base_font)
        style.configure("Heading.TLabel", background=self.colors["window"], foreground=self.colors["heading"], font=heading_font)
        style.configure("Subtle.TLabel", background=self.colors["window"], foreground=self.colors["subtle"], font=("Segoe UI", 11))
        style.configure("CardSubtle.TLabel", background=self.colors["card"], foreground=self.colors["subtle"], font=("Segoe UI", 11))
        style.configure(
            "TButton",
            font=button_font,
            padding=(14, 10),
            background=self.colors["button"],
            foreground=self.colors["text"],
            bordercolor=self.colors["border"],
        )
        style.map(
            "TButton",
            background=[("active", self.colors["button_active"]), ("disabled", self.colors["button"])],
            foreground=[("disabled", self.colors["disabled"])],
        )
        style.configure(
            "Primary.TButton",
            font=("Segoe UI", 15, "bold"),
            padding=(20, 14),
            background=self.colors["accent"],
            foreground="#ffffff",
        )
        style.map(
            "Primary.TButton",
            background=[("active", self.colors["accent_active"]), ("disabled", self.colors["button"])],
            foreground=[("disabled", self.colors["disabled"])],
        )
        style.configure("Danger.TButton", font=button_font, padding=(14, 10))
        style.configure("TRadiobutton", background=self.colors["card"], foreground=self.colors["text"], font=base_font, padding=8)
        style.configure("TCheckbutton", background=self.colors["card"], foreground=self.colors["text"], font=base_font, padding=8)
        style.map("TCheckbutton", background=[("active", self.colors["card"])], foreground=[("disabled", self.colors["disabled"])])
        style.configure(
            "TEntry",
            fieldbackground=self.colors["field"],
            foreground=self.colors["text"],
            bordercolor=self.colors["border"],
            insertcolor=self.colors["text"],
        )
        style.configure(
            "Horizontal.TProgressbar",
            thickness=28,
            background=self.colors["accent"],
            troughcolor=self.colors["field_alt"],
        )
        style.configure(
            "Treeview",
            font=("Segoe UI", 11),
            rowheight=32,
            background=self.colors["field"],
            fieldbackground=self.colors["field"],
            foreground=self.colors["text"],
            bordercolor=self.colors["border"],
        )
        style.configure(
            "Treeview.Heading",
            font=("Segoe UI", 11, "bold"),
            background=self.colors["field_alt"],
            foreground=self.colors["text"],
        )
        style.map("Treeview", background=[("selected", self.colors["selection"])], foreground=[("selected", "#ffffff")])

    def build_ui(self) -> None:
        self.ui_canvas = tk.Canvas(self, bg=self.colors["window"], highlightthickness=0)
        self.ui_scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.ui_canvas.yview)
        self.ui_canvas.configure(yscrollcommand=self.ui_scrollbar.set)
        self.ui_scrollbar.pack(side="right", fill="y")
        self.ui_canvas.pack(side="left", fill="both", expand=True)

        outer = ttk.Frame(self.ui_canvas, padding=20)
        self.ui_window = self.ui_canvas.create_window((0, 0), window=outer, anchor="nw")
        outer.bind("<Configure>", self.sync_scroll_region)
        self.ui_canvas.bind("<Configure>", self.sync_scroll_width)

        ttk.Label(outer, text=APP_DISPLAY_NAME, style="Heading.TLabel").pack(anchor="w")
        ttk.Label(
            outer,
            text="Paste one or more video links, choose video or audio, then press Start Download.",
            style="Subtle.TLabel",
        ).pack(anchor="w", pady=(2, 16))

        main = ttk.Frame(outer)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=3)
        main.columnconfigure(1, weight=2)
        main.rowconfigure(2, weight=1)

        input_card = ttk.Frame(main, style="Card.TFrame", padding=16)
        input_card.grid(row=0, column=0, sticky="nsew", padx=(0, 12), pady=(0, 12))
        input_card.columnconfigure(0, weight=1)

        ttk.Label(input_card, text="Video links", style="Card.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(input_card, text="One link per line is best.", style="CardSubtle.TLabel").grid(
            row=1, column=0, sticky="w", pady=(0, 8)
        )

        self.url_text = tk.Text(input_card, height=7, wrap="word", font=("Segoe UI", 13), undo=True)
        self.url_text.grid(row=2, column=0, sticky="nsew")
        self.url_text.configure(borderwidth=1, relief="solid")
        input_card.rowconfigure(2, weight=1)

        url_buttons = ttk.Frame(input_card, style="Card.TFrame")
        url_buttons.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        ttk.Button(url_buttons, text="Paste from Clipboard", command=self.paste_clipboard).pack(side="left")
        ttk.Button(url_buttons, text="Clear Links", command=lambda: self.url_text.delete("1.0", "end")).pack(
            side="left", padx=(10, 0)
        )

        options_card = ttk.Frame(main, style="Card.TFrame", padding=16)
        options_card.grid(row=0, column=1, sticky="nsew", pady=(0, 12))
        options_card.columnconfigure(0, weight=1)

        self.mode_var = tk.StringVar(value=self.settings.get("mode", "video"))
        self.quality_var = tk.StringVar(value=self.settings.get("quality", "best"))
        self.save_dir_var = tk.StringVar(value=self.settings.get("save_dir", str(self.paths.downloads)))
        self.dark_mode_var = tk.BooleanVar(value=bool(self.settings.get("dark_mode", False)))

        ttk.Label(options_card, text="Download type", style="Card.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(options_card, text="Video file (MP4)", variable=self.mode_var, value="video").grid(
            row=1, column=0, sticky="w"
        )
        ttk.Radiobutton(options_card, text="Audio file (MP3)", variable=self.mode_var, value="audio").grid(
            row=2, column=0, sticky="w"
        )

        ttk.Label(options_card, text="Quality", style="Card.TLabel").grid(row=3, column=0, sticky="w", pady=(14, 0))
        ttk.Radiobutton(options_card, text="Best quality", variable=self.quality_var, value="best").grid(
            row=4, column=0, sticky="w"
        )
        ttk.Radiobutton(options_card, text="Smaller file", variable=self.quality_var, value="small").grid(
            row=5, column=0, sticky="w"
        )

        ttk.Label(options_card, text="Save location", style="Card.TLabel").grid(row=6, column=0, sticky="w", pady=(14, 4))
        save_row = ttk.Frame(options_card, style="Card.TFrame")
        save_row.grid(row=7, column=0, sticky="ew")
        save_row.columnconfigure(0, weight=1)
        self.save_entry = ttk.Entry(save_row, textvariable=self.save_dir_var, font=("Segoe UI", 11))
        self.save_entry.grid(row=0, column=0, sticky="ew")
        ttk.Button(save_row, text="Browse", command=self.choose_save_folder).grid(row=0, column=1, padx=(8, 0))

        primary_actions = ttk.Frame(options_card, style="Card.TFrame")
        primary_actions.grid(row=8, column=0, sticky="ew", pady=(18, 0))
        primary_actions.columnconfigure(0, weight=1)
        self.start_button = ttk.Button(
            primary_actions, text="Start Download", style="Primary.TButton", command=self.start_downloads
        )
        self.start_button.grid(row=0, column=0, sticky="ew")
        self.cancel_button = ttk.Button(primary_actions, text="Cancel", command=self.cancel_download, state="disabled")
        self.cancel_button.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        ttk.Checkbutton(
            primary_actions,
            text="Dark mode",
            variable=self.dark_mode_var,
            command=self.toggle_dark_mode,
        ).grid(row=2, column=0, sticky="w", pady=(10, 0))

        actions_card = ttk.Frame(main, style="Card.TFrame", padding=16)
        actions_card.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 12))
        actions_card.columnconfigure(0, weight=1)

        self.status_var = tk.StringVar(value=f"Ready. Files will save to {self.save_dir_var.get()}.")
        self.progress_var = tk.DoubleVar(value=0)

        self.progress = ttk.Progressbar(
            actions_card, orient="horizontal", mode="determinate", maximum=100, variable=self.progress_var
        )
        self.progress.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        ttk.Label(actions_card, textvariable=self.status_var, style="Card.TLabel").grid(
            row=1, column=0, sticky="w", pady=(0, 10)
        )

        secondary_actions = ttk.Frame(actions_card, style="Card.TFrame")
        secondary_actions.grid(row=2, column=0, sticky="w")
        ttk.Button(secondary_actions, text="Open Downloads Folder", command=self.open_save_folder).grid(
            row=0, column=0, sticky="w"
        )
        self.open_file_button = ttk.Button(
            secondary_actions, text="Open Last File", command=self.open_last_file, state="disabled"
        )
        self.open_file_button.grid(row=0, column=1, sticky="w", padx=(10, 0))
        ttk.Button(secondary_actions, text="Check / Update Downloader", command=self.check_update_downloader).grid(
            row=1, column=0, sticky="w", pady=(10, 0)
        )
        self.details_button = ttk.Button(secondary_actions, text="Show Details", command=self.toggle_details)
        self.details_button.grid(row=1, column=1, sticky="w", padx=(10, 0), pady=(10, 0))
        self.check_app_button = ttk.Button(secondary_actions, text="Check App Updates", command=self.check_app_updates)
        self.check_app_button.grid(row=2, column=0, sticky="w", pady=(10, 0))

        queue_card = ttk.Frame(main, style="Card.TFrame", padding=16)
        queue_card.grid(row=2, column=0, sticky="nsew", padx=(0, 12))
        queue_card.rowconfigure(1, weight=1)
        queue_card.columnconfigure(0, weight=1)
        ttk.Label(queue_card, text="Download queue", style="Card.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 8))

        self.queue_tree = ttk.Treeview(queue_card, columns=("status", "type", "quality", "file"), show="tree headings")
        self.queue_tree.heading("#0", text="Link")
        self.queue_tree.heading("status", text="Status")
        self.queue_tree.heading("type", text="Type")
        self.queue_tree.heading("quality", text="Quality")
        self.queue_tree.heading("file", text="File")
        self.queue_tree.column("#0", width=260, stretch=True)
        self.queue_tree.column("status", width=120)
        self.queue_tree.column("type", width=80)
        self.queue_tree.column("quality", width=90)
        self.queue_tree.column("file", width=240, stretch=True)
        self.queue_tree.grid(row=1, column=0, sticky="nsew")

        history_card = ttk.Frame(main, style="Card.TFrame", padding=16)
        history_card.grid(row=2, column=1, sticky="nsew")
        history_card.rowconfigure(1, weight=1)
        history_card.columnconfigure(0, weight=1)
        ttk.Label(history_card, text="Recent downloads", style="Card.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 8))
        self.history_list = tk.Listbox(history_card, font=("Segoe UI", 11), height=8)
        self.history_list.grid(row=1, column=0, sticky="nsew")
        history_buttons = ttk.Frame(history_card, style="Card.TFrame")
        history_buttons.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        ttk.Button(history_buttons, text="Open Selected", command=self.open_selected_history).pack(side="left")
        ttk.Button(history_buttons, text="Refresh", command=self.refresh_history).pack(side="left", padx=(10, 0))
        self.refresh_history()

        self.details_frame = ttk.Frame(outer, padding=(0, 12, 0, 0))
        self.log_text = tk.Text(self.details_frame, height=8, wrap="word", font=("Consolas", 10))
        self.log_text.pack(fill="both", expand=True)
        if self.settings.get("show_details", False):
            self.toggle_details()
        self.apply_widget_colors()

    def sync_scroll_region(self, _event: tk.Event) -> None:
        self.ui_canvas.configure(scrollregion=self.ui_canvas.bbox("all"))

    def sync_scroll_width(self, event: tk.Event) -> None:
        self.ui_canvas.itemconfigure(self.ui_window, width=event.width)

    def offer_clipboard_url(self) -> None:
        try:
            text = self.clipboard_get().strip()
        except Exception:
            return
        if URL_RE.search(text) and not self.url_text.get("1.0", "end").strip():
            use_link = messagebox.askyesno(
                APP_DISPLAY_NAME,
                "A video link appears to be copied already.\n\nWould you like to paste it into the downloader?",
            )
            if use_link:
                self.url_text.insert("1.0", text)

    def paste_clipboard(self) -> None:
        try:
            text = self.clipboard_get()
        except Exception:
            messagebox.showwarning(APP_DISPLAY_NAME, "There is nothing readable on the clipboard.")
            return
        if self.url_text.get("1.0", "end").strip():
            self.url_text.insert("end", "\n" + text.strip())
        else:
            self.url_text.insert("1.0", text.strip())

    def choose_save_folder(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.save_dir_var.get() or str(self.paths.downloads))
        if chosen:
            self.save_dir_var.set(chosen)
            self.status_var.set(f"Files will save to {chosen}.")
            self.save_settings()

    def toggle_details(self) -> None:
        self.details_visible = not self.details_visible
        if self.details_visible:
            self.details_frame.pack(fill="both", expand=False)
        else:
            self.details_frame.pack_forget()
        self.details_button.configure(text="Hide Details" if self.details_visible else "Show Details")
        self.save_settings()

    def toggle_dark_mode(self) -> None:
        self.setup_style()
        self.apply_widget_colors()
        self.save_settings()

    def apply_widget_colors(self) -> None:
        if hasattr(self, "ui_canvas"):
            self.ui_canvas.configure(bg=self.colors["window"])
        text_options = {
            "bg": self.colors["field"],
            "fg": self.colors["text"],
            "insertbackground": self.colors["text"],
            "selectbackground": self.colors["selection"],
            "selectforeground": "#ffffff",
            "highlightbackground": self.colors["border"],
            "highlightcolor": self.colors["accent"],
        }
        if hasattr(self, "url_text"):
            self.url_text.configure(**text_options)
        if hasattr(self, "log_text"):
            self.log_text.configure(**text_options)
        if hasattr(self, "history_list"):
            self.history_list.configure(
                bg=self.colors["field"],
                fg=self.colors["text"],
                selectbackground=self.colors["selection"],
                selectforeground="#ffffff",
                highlightbackground=self.colors["border"],
                highlightcolor=self.colors["accent"],
            )

    def write_log(self, text: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text.rstrip() + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def refresh_history(self) -> None:
        self.history_entries = self.load_history()
        self.history_list.delete(0, "end")
        for entry in self.history_entries[:20]:
            file_path = entry.get("file_path") or entry.get("url", "")
            label = Path(file_path).name if file_path else entry.get("url", "Unknown")
            self.history_list.insert("end", label)

    # ------------------------------------------------------------------
    # Downloader command construction
    # ------------------------------------------------------------------
    def bundled_yt_dlp(self) -> Optional[Path]:
        """Return the read-only copy shipped with the application, if present."""
        for name in ("yt-dlp.exe", "yt-dlp"):
            candidate = resource_path("vendor", name)
            if candidate.exists():
                return candidate
        return None

    def managed_yt_dlp(self) -> Path:
        """Return the user-writable downloader path used for in-app updates."""
        name = "yt-dlp.exe" if platform.system() == "Windows" else "yt-dlp"
        return self.paths.downloader_dir / name

    def find_yt_dlp(self) -> Optional[Path | str]:
        managed = self.managed_yt_dlp()
        bundled = self.bundled_yt_dlp()
        if managed.exists() and not self.is_newer_file(bundled, managed):
            return managed
        return bundled

    @staticmethod
    def is_newer_file(candidate: Optional[Path], current: Path) -> bool:
        """Compare modified times, which show when each downloader was fetched.

        The bundled copy keeps its build-time date, seeding keeps that date too, and
        an in-app update writes a new file, so the later date is the later version.
        """
        try:
            return candidate is not None and candidate.stat().st_mtime > current.stat().st_mtime
        except OSError:
            return False

    def update_downloader_engine(self) -> tuple[subprocess.CompletedProcess[str], Path]:
        """Update a writable per-user copy of yt-dlp.

        Installations normally live under Program Files, where a non-admin process
        cannot replace the bundled executable.  Seeding the updater in LocalAppData
        allows both explicit and automatic updates to work for normal users.
        """
        managed = self.managed_yt_dlp()
        managed.parent.mkdir(parents=True, exist_ok=True)

        bundled = self.bundled_yt_dlp()
        if not managed.exists() or self.is_newer_file(bundled, managed):
            if bundled is None:
                raise FileNotFoundError(
                    "The bundled downloader was not found. Reinstall SimpleYTDLP."
                )
            shutil.copy2(bundled, managed)

        result = subprocess.run(
            [str(managed), "-U"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            startupinfo=hide_console_startupinfo(),
            timeout=120,
        )
        return result, managed

    def find_ffmpeg_dir(self) -> Optional[Path]:
        bundled_ffmpeg = resource_path("vendor", "ffmpeg.exe")
        bundled_ffprobe = resource_path("vendor", "ffprobe.exe")
        if bundled_ffmpeg.exists() and bundled_ffprobe.exists():
            return bundled_ffmpeg.parent
        return None

    def find_deno(self) -> Optional[Path]:
        bundled_deno = resource_path("vendor", "deno.exe")
        return bundled_deno if bundled_deno.exists() else None

    def build_command(self, job: DownloadJob, save_dir: Path) -> list[str]:
        yt_dlp = self.find_yt_dlp()
        if yt_dlp is None:
            raise FileNotFoundError(
                "The bundled downloader was not found. Reinstall SimpleYTDLP or rebuild after running scripts\\get_dependencies.ps1."
            )

        # Each type and quality needs its own file name. Otherwise yt-dlp finds the
        # other version already in the folder and reuses it instead of downloading,
        # and an audio job would then delete the saved video after converting it.
        suffix = " (audio)" if job.mode == "audio" else ""
        if job.quality == "small":
            suffix += " (smaller)"
        output_template = str(save_dir / f"%(title).150B [%(id)s]{suffix}.%(ext)s")
        command = [
            str(yt_dlp),
            "--ignore-config",
            # Match how download_worker decodes the output, so that file paths
            # containing accented characters are read back correctly.
            "--encoding",
            "utf-8",
            "--newline",
            "--no-playlist",
            "--windows-filenames",
            "--restrict-filenames",
            "--progress",
            "--print",
            "after_move:FINAL_FILE:%(filepath)s",
            "-o",
            output_template,
        ]

        deno = self.find_deno()
        if deno:
            command.extend(["--js-runtimes", f"deno:{deno}"])

        ffmpeg_dir = self.find_ffmpeg_dir()
        if ffmpeg_dir:
            command.extend(["--ffmpeg-location", str(ffmpeg_dir)])

        if job.mode == "audio":
            command.extend(["-x", "--audio-format", "mp3"])
            command.extend(["--audio-quality", "0" if job.quality == "best" else "5"])
        else:
            if job.quality == "small":
                command.extend(
                    [
                        "-f",
                        "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[height<=720]/best",
                    ]
                )
            else:
                command.extend(
                    [
                        "-f",
                        "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/bestvideo+bestaudio/best",
                    ]
                )
            command.extend(["--merge-output-format", "mp4"])

        command.extend(["--", job.url])
        return command

    @staticmethod
    def should_update_and_retry(output: str) -> bool:
        lowered = output.lower()
        return "http error 403" in lowered and "unable to download" in lowered

    @staticmethod
    def summarize_downloader_error(output: str) -> str:
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        for line in reversed(lines):
            if line.startswith("ERROR:"):
                if "[errno 13]" in line.lower():
                    return (
                        "Windows blocked the downloader from saving the file. Try a different save folder, "
                        "and close the file if it is already open. Antivirus software can also cause this."
                        f"\n\nDetails: {line[:500]}"
                    )
                return line[:500]
        return "The downloader stopped before it could save the file."

    @staticmethod
    def summarize_results(completed: int, failures: list[str], save_dir: Path) -> tuple[str, str]:
        """Return the outcome ("success", "partial" or "failed") and a message for the user."""
        total = completed + len(failures)
        if not failures:
            return "success", f"Download complete. {completed} of {total} file(s) saved to {save_dir}."
        if completed:
            outcome = "partial"
            message = f"Only {completed} of {total} file(s) were saved to {save_dir}. {len(failures)} failed."
        else:
            outcome = "failed"
            message = "Download failed. No files were saved."
        return outcome, f"{message}\n\nReason: {failures[0]}"

    # ------------------------------------------------------------------
    # Download handling
    # ------------------------------------------------------------------
    def extract_urls(self) -> list[str]:
        raw = self.url_text.get("1.0", "end")
        urls = []
        for line in raw.splitlines():
            found = URL_RE.findall(line)
            urls.extend(found)
        return list(dict.fromkeys(urls))

    def start_downloads(self) -> None:
        urls = self.extract_urls()
        if not urls:
            messagebox.showwarning(APP_DISPLAY_NAME, "Please paste at least one video link first.")
            return

        save_dir = Path(self.save_dir_var.get()).expanduser()
        try:
            save_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            messagebox.showerror(APP_DISPLAY_NAME, f"Could not use this save folder:\n\n{save_dir}\n\n{exc}")
            return
        try:
            check_folder_writable(save_dir)
        except OSError as exc:
            messagebox.showerror(
                APP_DISPLAY_NAME,
                f"Windows will not let this app save files in:\n\n{save_dir}\n\n"
                f"Press Browse and choose a different folder, then try again.\n\nDetails: {exc}",
            )
            return

        yt_dlp = self.find_yt_dlp()
        if yt_dlp is None:
            messagebox.showerror(
                APP_DISPLAY_NAME,
                "The bundled downloader engine was not found.\n\nReinstall SimpleYTDLP or rebuild after running scripts\\get_dependencies.ps1.",
            )
            return

        if self.find_ffmpeg_dir() is None:
            proceed = messagebox.askyesno(
                APP_DISPLAY_NAME,
                "Bundled FFmpeg was not found.\n\nVideo merging and MP3 conversion may fail without it. Continue anyway?",
            )
            if not proceed:
                return

        self.save_settings()
        self.jobs = [DownloadJob(url=url, mode=self.mode_var.get(), quality=self.quality_var.get()) for url in urls]
        self.populate_queue()
        self.set_running(True)
        self.cancel_requested = False
        self.progress_var.set(0)
        self.status_var.set(f"Starting {len(self.jobs)} download(s). Files will save to {save_dir}.")

        self.worker = threading.Thread(target=self.download_worker, args=(save_dir,), daemon=True)
        self.worker.start()

    def populate_queue(self) -> None:
        for item in self.queue_tree.get_children():
            self.queue_tree.delete(item)
        for index, job in enumerate(self.jobs):
            self.queue_tree.insert(
                "",
                "end",
                iid=str(index),
                text=self.shorten(job.url, 45),
                values=(job.status, job.mode.title(), job.quality.title(), ""),
            )

    def update_queue_row(self, index: int) -> None:
        job = self.jobs[index]
        file_label = Path(job.file_path).name if job.file_path else ""
        self.queue_tree.item(
            str(index),
            values=(job.status, job.mode.title(), job.quality.title(), file_label),
        )

    def set_running(self, running: bool) -> None:
        self.start_button.configure(state="disabled" if running else "normal")
        self.cancel_button.configure(state="normal" if running else "disabled")

    def download_worker(self, save_dir: Path) -> None:
        completed = 0
        failures: list[str] = []
        for index, job in enumerate(self.jobs):
            if self.cancel_requested:
                job.status = "Cancelled"
                self.message_queue.put(("queue", index))
                continue

            self.current_file_path = None
            job.status = "Downloading"
            self.message_queue.put(("queue", index))
            self.message_queue.put(("status", f"Downloading {index + 1} of {len(self.jobs)}..."))
            self.message_queue.put(("progress", 0.0))

            try:
                process_output = ""
                return_code = 1
                for attempt in range(2):
                    command = self.build_command(job, save_dir)
                    self.message_queue.put(("log", "> " + self.safe_command_for_log(command)))
                    self.current_process = subprocess.Popen(
                        command,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        startupinfo=hide_console_startupinfo(),
                        bufsize=1,
                    )

                    output_lines: list[str] = []
                    assert self.current_process.stdout is not None
                    for line in self.current_process.stdout:
                        output_lines.append(line)
                        self.handle_process_output(line, index)
                        if self.cancel_requested:
                            stop_process_tree(self.current_process)

                    return_code = self.current_process.wait()
                    self.current_process = None
                    process_output = "".join(output_lines)

                    if self.cancel_requested or return_code == 0:
                        break

                    if attempt == 0 and self.should_update_and_retry(process_output):
                        self.message_queue.put(
                            ("status", "Refreshing the downloader and retrying this file...")
                        )
                        self.message_queue.put(
                            ("log", "The media server rejected the bundled downloader. Updating it and retrying once.")
                        )
                        update_result, updated_path = self.update_downloader_engine()
                        update_output = (update_result.stdout or "") + (update_result.stderr or "")
                        self.message_queue.put(("log", update_output.strip() or f"Updated {updated_path}"))
                        if update_result.returncode == 0:
                            self.current_file_path = None
                            self.message_queue.put(("progress", 0.0))
                            continue
                    break

                if self.cancel_requested:
                    job.status = "Cancelled"
                elif return_code == 0:
                    if self.current_file_path:
                        job.file_path = str(self.current_file_path)
                    job.status = "Complete"
                    completed += 1
                    try:
                        self.append_history(job)
                        self.message_queue.put(("history", None))
                    except OSError as exc:
                        # The file itself was saved, so this is not a failed download.
                        self.message_queue.put(("log", f"Could not update the download history: {exc}"))
                    if job.file_path:
                        self.last_completed_file = Path(job.file_path)
                        self.message_queue.put(("last_file", str(self.last_completed_file)))
                else:
                    job.status = "Failed"
                    failures.append(self.summarize_downloader_error(process_output))

                self.message_queue.put(("queue", index))
            except Exception as exc:
                job.status = "Failed"
                failures.append(str(exc))
                self.message_queue.put(("queue", index))
                self.message_queue.put(("log", f"ERROR: {exc}"))

        if self.cancel_requested:
            self.message_queue.put(("done", ("cancelled", "Downloads cancelled.")))
        else:
            self.message_queue.put(("done", self.summarize_results(completed, failures, save_dir)))

    def handle_process_output(self, line: str, index: int) -> None:
        line = line.rstrip("\n")
        self.message_queue.put(("log", line))

        percent_match = PERCENT_RE.search(line)
        if percent_match:
            try:
                self.message_queue.put(("progress", float(percent_match.group(1))))
            except ValueError:
                pass

        final_match = AFTER_MOVE_FILE_RE.match(line.strip())
        if final_match:
            self.current_file_path = Path(final_match.group(1).strip())
            self.jobs[index].file_path = str(self.current_file_path)
            self.message_queue.put(("queue", index))
            return

        merge_match = MERGE_RE.search(line)
        if merge_match:
            self.current_file_path = Path(merge_match.group(1).strip())
            self.jobs[index].file_path = str(self.current_file_path)
            self.message_queue.put(("queue", index))
            return

        move_match = MOVE_RE.search(line)
        if move_match:
            self.current_file_path = Path(move_match.group(2).strip())
            self.jobs[index].file_path = str(self.current_file_path)
            self.message_queue.put(("queue", index))
            return

        destination_match = DESTINATION_RE.search(line)
        if destination_match:
            self.current_file_path = Path(destination_match.group(1).strip().strip('"'))
            self.jobs[index].file_path = str(self.current_file_path)
            self.message_queue.put(("queue", index))

    def process_queue(self) -> None:
        try:
            while True:
                kind, payload = self.message_queue.get_nowait()
                if kind == "log":
                    self.write_log(str(payload))
                elif kind == "status":
                    self.status_var.set(str(payload))
                elif kind == "progress":
                    self.progress_var.set(float(payload))
                elif kind == "queue":
                    self.update_queue_row(int(payload))
                elif kind == "history":
                    self.refresh_history()
                elif kind == "last_file":
                    self.open_file_button.configure(state="normal")
                elif kind == "info":
                    messagebox.showinfo(APP_DISPLAY_NAME, str(payload))
                elif kind == "error":
                    messagebox.showerror(APP_DISPLAY_NAME, str(payload))
                elif kind == "app_update_result":
                    self.check_app_button.configure(state="normal")
                    self.handle_app_update_result(payload)
                elif kind == "app_update_error":
                    self.check_app_button.configure(state="normal")
                    self.status_var.set("Could not check for app updates.")
                    messagebox.showerror(APP_DISPLAY_NAME, f"Could not check for app updates:\n\n{payload}")
                elif kind == "done":
                    outcome, message = payload
                    self.set_running(False)
                    self.progress_var.set(100 if outcome in ("success", "partial") else 0)
                    self.status_var.set(message.splitlines()[0])
                    show = {"partial": messagebox.showwarning, "failed": messagebox.showerror}.get(
                        outcome, messagebox.showinfo
                    )
                    show(APP_DISPLAY_NAME, message)
        except queue.Empty:
            pass
        self.after(100, self.process_queue)

    def cancel_download(self) -> None:
        if not self.worker or not self.worker.is_alive():
            return
        if not messagebox.askyesno(APP_DISPLAY_NAME, "A download is still running. Do you want to cancel it?"):
            return
        self.cancel_requested = True
        self.status_var.set("Cancelling download...")
        process = self.current_process
        if process:
            stop_process_tree(process)

    # ------------------------------------------------------------------
    # Buttons and helpers
    # ------------------------------------------------------------------
    def check_app_updates(self) -> None:
        self.check_app_button.configure(state="disabled")
        self.status_var.set("Checking for app updates...")

        def check() -> None:
            try:
                request = urllib.request.Request(
                    APP_RELEASES_API_URL,
                    headers={
                        "Accept": "application/vnd.github+json",
                        "User-Agent": f"{APP_NAME}/{APP_VERSION}",
                    },
                )
                with urllib.request.urlopen(request, timeout=20) as response:
                    release = json.loads(response.read().decode("utf-8"))

                tag_name = str(release.get("tag_name") or "")
                latest_version = tag_name.lstrip("v")
                release_url = str(release.get("html_url") or APP_RELEASES_URL)
                payload = {
                    "tag_name": tag_name,
                    "latest_version": latest_version,
                    "release_url": release_url,
                    "is_newer": self.version_tuple(latest_version) > self.version_tuple(APP_VERSION),
                }
                self.message_queue.put(("app_update_result", payload))
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                self.message_queue.put(("app_update_error", exc))

        threading.Thread(target=check, daemon=True).start()

    def handle_app_update_result(self, payload: object) -> None:
        data = payload if isinstance(payload, dict) else {}
        latest_version = str(data.get("latest_version") or "unknown")
        release_url = str(data.get("release_url") or APP_RELEASES_URL)

        if data.get("is_newer"):
            self.status_var.set(f"App update available: {latest_version}.")
            open_release = messagebox.askyesno(
                APP_DISPLAY_NAME,
                f"A newer version is available.\n\nInstalled: {APP_VERSION}\nLatest: {latest_version}\n\nOpen the download page?",
            )
            if open_release:
                webbrowser.open(release_url)
            return

        self.status_var.set("App is up to date.")
        messagebox.showinfo(APP_DISPLAY_NAME, f"You are up to date.\n\nInstalled version: {APP_VERSION}")

    def check_update_downloader(self) -> None:
        if self.find_yt_dlp() is None:
            messagebox.showerror(
                APP_DISPLAY_NAME,
                "The bundled downloader was not found. Reinstall SimpleYTDLP or rebuild after running scripts\\get_dependencies.ps1.",
            )
            return

        def update() -> None:
            self.message_queue.put(("log", "Checking for a downloader update..."))
            try:
                result, yt_dlp = self.update_downloader_engine()
                output = (result.stdout or "") + (result.stderr or "")
                self.message_queue.put(("log", output.strip() or "No updater output."))
                if result.returncode == 0:
                    self.message_queue.put(("status", "Downloader check complete."))
                    self.message_queue.put(("info", f"Downloader check complete.\n\nUsing: {yt_dlp}"))
                else:
                    self.message_queue.put(("status", "Downloader update failed. See Details."))
                    self.message_queue.put(("error", "Downloader update failed. Open Details for the error."))
            except Exception as exc:
                self.message_queue.put(("log", f"Updater error: {exc}"))
                self.message_queue.put(("status", "Downloader update failed. See Details."))
                self.message_queue.put(("error", f"Downloader update failed:\n\n{exc}"))

        threading.Thread(target=update, daemon=True).start()

    def open_save_folder(self) -> None:
        self.open_path(Path(self.save_dir_var.get()).expanduser())

    def open_last_file(self) -> None:
        if self.last_completed_file and self.last_completed_file.exists():
            self.open_path(self.last_completed_file)
        else:
            messagebox.showwarning(APP_DISPLAY_NAME, "No completed file is available yet.")

    def open_selected_history(self) -> None:
        selection = self.history_list.curselection()
        if not selection:
            messagebox.showwarning(APP_DISPLAY_NAME, "Please select a recent download first.")
            return
        entry = self.history_entries[selection[0]]
        file_path = Path(entry.get("file_path", ""))
        if file_path.exists():
            self.open_path(file_path)
        else:
            messagebox.showwarning(APP_DISPLAY_NAME, "That file could not be found. It may have been moved or deleted.")

    def open_path(self, path: Path) -> None:
        try:
            if platform.system() == "Windows":
                os.startfile(path)  # type: ignore[attr-defined]
            elif platform.system() == "Darwin":
                subprocess.Popen(["open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except Exception:
            webbrowser.open(path.as_uri())

    def on_close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(
                APP_DISPLAY_NAME,
                "A download is still running. Do you want to cancel it and close the app?",
            ):
                return
            self.cancel_requested = True
            process = self.current_process
            if process:
                stop_process_tree(process)
        self.save_settings()
        self.destroy()

    @staticmethod
    def shorten(text: str, max_len: int) -> str:
        return text if len(text) <= max_len else text[: max_len - 3] + "..."

    @staticmethod
    def version_tuple(version: str) -> tuple[int, int, int]:
        parts = [int(part) for part in re.findall(r"\d+", version)[:3]]
        while len(parts) < 3:
            parts.append(0)
        return tuple(parts)

    @staticmethod
    def safe_command_for_log(command: Iterable[str]) -> str:
        return " ".join(f'"{part}"' if " " in part else part for part in command)


def main() -> None:
    app = SimpleYTDLPApp()
    app.mainloop()


if __name__ == "__main__":
    main()
