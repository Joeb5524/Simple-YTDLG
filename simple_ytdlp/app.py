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

import ctypes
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
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

from .theme import FONT, FONT_LOG, FONT_SMALL, Theme

APP_NAME = "SimpleYTDLP"
APP_DISPLAY_NAME = "Simple Video Downloader"
APP_VERSION = "1.3.0"
APP_RELEASES_URL = "https://github.com/Joeb5524/Simple-YTDLG/releases/latest"
APP_RELEASES_API_URL = "https://api.github.com/repos/Joeb5524/Simple-YTDLG/releases/latest"

# Smallest window that shows everything, in pixels at 100% display scaling.
MIN_WIDTH = 900
MIN_HEIGHT = 680

# A link stops at whitespace, or at commas and semicolons that only separate links.
URL_RE = re.compile(r"https?://\S+?(?=[,;]+https?://|[,;]*(?:\s|$))", re.IGNORECASE)
PROGRESS_RE = re.compile(r"\[download\]\s+(\d{1,3}(?:\.\d+)?)%(?:.*\bETA\s+([\d:]+))?")
TITLE_RE = re.compile(r"^VIDEO_TITLE:(.+)$")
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
    title: str = ""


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


def enable_dpi_awareness() -> None:
    """Ask Windows for sharp text instead of a stretched, blurry window."""
    if platform.system() == "Windows":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass


def set_dark_title_bar(window: tk.Tk, dark: bool) -> None:
    if platform.system() != "Windows":
        return
    try:
        window.update_idletasks()
        value = ctypes.c_int(int(dark))
        use_immersive_dark_mode = 20
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(int(window.wm_frame(), 16)), use_immersive_dark_mode, ctypes.byref(value), 4
        )
    except (AttributeError, OSError, ValueError):
        pass  # Older Windows versions simply keep the light title bar.


def friendly_name(file_path: str) -> str:
    """Turn 'My_video [abc123] (audio).mp3' into 'My video (audio)'."""
    stem = Path(file_path).stem
    name = re.sub(r" \[[^\[\]]*\](?=(?: \((?:audio|smaller)\))*$)", "", stem)
    return name.replace("_", " ").strip() or stem


def download_label(title: str, file_path: str) -> str:
    """Prefer the real title, because file names lose apostrophes and accents."""
    if not title:
        return friendly_name(file_path)
    return title + "".join(re.findall(r" \((?:audio|smaller)\)(?=(?: \(smaller\))?$)", Path(file_path).stem))


def shorten_to_width(text: str, font: tkfont.Font, width: int, middle: bool = False) -> str:
    """Shorten text with an ellipsis, at the end or in the middle, to fit width pixels."""
    if width <= 1 or font.measure(text) <= width:
        return text
    low, high = 1, len(text)
    best = "\u2026"
    while low <= high:
        keep = (low + high) // 2
        head = keep // 2 if middle else keep
        tail = text[len(text) - (keep - head) :] if keep > head else ""
        candidate = f"{text[:head].rstrip()}\u2026{tail}"
        if font.measure(candidate) <= width:
            best, low = candidate, keep + 1
        else:
            high = keep - 1
    return best


def friendly_date(timestamp: str, today: Optional[date] = None) -> str:
    try:
        day = datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S").date()
    except ValueError:
        return ""
    today = today or date.today()
    if day == today:
        return "Today"
    if (today - day).days == 1:
        return "Yesterday"
    return f"{day.day} {day:%b}" if day.year == today.year else f"{day.day} {day:%b %Y}"


def friendly_eta(eta: str) -> str:
    """Turn yt-dlp's '01:05' into 'about 2 minutes left'."""
    seconds = 0
    for part in eta.split(":"):
        if not part.isdigit():
            return ""
        seconds = seconds * 60 + int(part)
    if seconds < 60:
        return "less than a minute left"
    minutes = -(-seconds // 60)
    if minutes < 60:
        return f"about {minutes} minute{'s' if minutes != 1 else ''} left"
    hours = round(minutes / 60)
    return f"about {hours} hour{'s' if hours != 1 else ''} left"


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
        self.row_paths: dict[str, Path] = {}
        self.row_labels: dict[str, str] = {}
        self.progress_index = -1
        self.progress_peak = 0.0

        self.title(f"{APP_DISPLAY_NAME} {APP_VERSION}")
        self.configure_window_size()
        self.protocol("WM_DELETE_WINDOW", self.on_close)

        self.theme = Theme(self, self.scale)
        self.theme.apply(bool(self.settings.get("dark_mode", False)))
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
                "show_details": self.details_var.get(),
                "dark_mode": self.dark_mode_var.get(),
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
                if isinstance(data, list):
                    return [entry for entry in data if isinstance(entry, dict)]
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
                "title": job.title,
                "downloaded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
        history = history[:100]
        self.paths.history_file.write_text(json.dumps(history, indent=2), encoding="utf-8")

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------
    def configure_window_size(self) -> None:
        screen_width, screen_height = self.winfo_screenwidth(), self.winfo_screenheight()
        # Follow the Windows display scaling, but never so far that the window
        # stops fitting on the screen: everything must stay visible.
        self.scale = min(
            self.winfo_fpixels("1i") / 96,
            (screen_width - 20) / MIN_WIDTH,
            (screen_height - 90) / MIN_HEIGHT,
        )
        self.tk.call("tk", "scaling", self.scale * 96 / 72)
        min_width, min_height = int(MIN_WIDTH * self.scale), int(MIN_HEIGHT * self.scale)
        width = max(min_width, min(int(1080 * self.scale), screen_width - 80))
        height = max(min_height, min(int(740 * self.scale), screen_height - 120))
        self.minsize(min_width, min_height)
        self.geometry(f"{width}x{height}")
        try:
            self.iconbitmap(default=str(resource_path("assets", "app.ico")))
        except tk.TclError:
            pass

    def build_ui(self) -> None:
        px = self.theme.px
        self.small_font = tkfont.Font(root=self, font=FONT_SMALL)
        self.mode_var = tk.StringVar(value=self.settings.get("mode", "video"))
        self.quality_var = tk.StringVar(value=self.settings.get("quality", "best"))
        self.save_dir_var = tk.StringVar(value=self.settings.get("save_dir", str(self.paths.downloads)))
        self.dark_mode_var = tk.BooleanVar(value=bool(self.settings.get("dark_mode", False)))
        self.details_var = tk.BooleanVar(value=bool(self.settings.get("show_details", False)))
        self.status_var = tk.StringVar(value="Ready when you are.")
        self.progress_text_var = tk.StringVar()
        self.progress_var = tk.DoubleVar(value=0)

        outer = ttk.Frame(self, padding=(px(18), px(10), px(18), px(16)))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)

        header = ttk.Frame(outer)
        header.grid(row=0, column=0, sticky="ew", pady=(0, px(10)))
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text=APP_DISPLAY_NAME, style="Title.TLabel").grid(row=0, column=0, sticky="w")
        self.build_menu(header).grid(row=0, column=1, sticky="e")

        self.banner = ttk.Frame(outer)
        self.banner.grid(row=1, column=0, sticky="ew", pady=(0, px(12)))
        self.banner.grid_remove()

        body = ttk.Frame(outer)
        body.grid(row=2, column=0, sticky="nsew")
        body.columnconfigure(0, weight=3, uniform="body")
        body.columnconfigure(1, weight=2, uniform="body")
        body.rowconfigure(0, weight=1)

        steps = ttk.Frame(body)
        steps.grid(row=0, column=0, sticky="nsew", padx=(0, px(12)))
        steps.columnconfigure(0, weight=1)
        steps.rowconfigure(0, weight=1)
        self.build_links_card(steps).grid(row=0, column=0, sticky="nsew")
        self.build_options_card(steps).grid(row=1, column=0, sticky="ew", pady=px(12))
        self.build_folder_card(steps).grid(row=2, column=0, sticky="ew")
        self.build_downloads_card(body).grid(row=0, column=1, sticky="nsew")
        self.build_action_bar(outer).grid(row=3, column=0, sticky="ew", pady=(px(12), 0))

        self.apply_widget_colors()
        self.refresh_downloads()
        self.show_save_folder()
        self.update_details_visibility()
        self.bind_class("TButton", "<Return>", lambda event: event.widget.invoke())
        self.url_text.bind("<Control-Return>", self.start_from_keyboard)

    def card(self, parent: tk.Misc) -> ttk.Frame:
        frame = ttk.Frame(parent, style="Card.TFrame", padding=(self.theme.px(16), self.theme.px(12)))
        frame.columnconfigure(0, weight=1)
        return frame

    def build_menu(self, parent: tk.Misc) -> ttk.Menubutton:
        button = ttk.Menubutton(parent, text="Menu  \u25be", style="Header.TMenubutton")
        self.menu = tk.Menu(button, tearoff=False, font=FONT, borderwidth=0, activeborderwidth=self.theme.px(4))
        self.menu.add_checkbutton(label="Dark mode", variable=self.dark_mode_var, command=self.toggle_dark_mode)
        self.menu.add_checkbutton(
            label="Show technical details", variable=self.details_var, command=self.toggle_details
        )
        self.menu.add_separator()
        self.menu.add_command(label="Check for app updates", command=self.check_app_updates)
        self.menu.add_command(label="Update the downloader", command=self.check_update_downloader)
        self.menu.add_separator()
        self.menu.add_command(label=f"Version {APP_VERSION}", state="disabled")
        button.configure(menu=self.menu)
        return button

    def build_links_card(self, parent: tk.Misc) -> ttk.Frame:
        px = self.theme.px
        card = self.card(parent)
        card.rowconfigure(1, weight=1)
        ttk.Label(card, text="1.  Paste your video links", style="Section.Card.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, px(8))
        )
        field = ttk.Frame(card, style="Field.TFrame", padding=px(8))
        field.grid(row=1, column=0, sticky="nsew")
        # Ask for one line only and let the layout stretch it, so small screens still fit.
        self.url_text = tk.Text(
            field, height=1, width=20, wrap="char", font=FONT, undo=True, borderwidth=0, highlightthickness=0
        )
        self.url_text.pack(fill="both", expand=True)
        self.url_hint = ttk.Label(
            self.url_text, text="Copy a link, then press Paste Link. One link per line.", style="Placeholder.TLabel"
        )
        self.url_hint.bind("<Button-1>", lambda _event: self.url_text.focus_set())
        self.url_text.bind("<FocusIn>", lambda _event: field.state(["focus"]))
        self.url_text.bind("<FocusOut>", lambda _event: field.state(["!focus"]))
        self.url_text.bind("<<Modified>>", self.on_links_changed)
        self.url_text.bind("<Tab>", self.focus_next_widget)
        self.on_links_changed()

        buttons = ttk.Frame(card, style="Inner.TFrame")
        buttons.grid(row=2, column=0, sticky="ew", pady=(px(10), 0))
        ttk.Button(buttons, text="Paste Link", command=self.paste_clipboard).pack(side="left")
        ttk.Button(buttons, text="Clear", command=self.clear_links).pack(side="left", padx=(px(8), 0))
        return card

    def build_options_card(self, parent: tk.Misc) -> ttk.Frame:
        px = self.theme.px
        card = self.card(parent)
        ttk.Label(card, text="2.  Choose what to save", style="Section.Card.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, px(8))
        )
        card.columnconfigure((0, 1), weight=1, uniform="tiles")
        tiles = (
            (1, 0, "Video (MP4)", self.mode_var, "video"),
            (1, 1, "Audio only (MP3)", self.mode_var, "audio"),
            (2, 0, "Best quality", self.quality_var, "best"),
            (2, 1, "Smaller file", self.quality_var, "small"),
        )
        for row, column, text, variable, value in tiles:
            ttk.Radiobutton(card, text=text, variable=variable, value=value, style="Tile.TRadiobutton").grid(
                row=row,
                column=column,
                sticky="ew",
                padx=(0, px(4)) if column == 0 else (px(4), 0),
                pady=(0, px(8)) if row == 1 else 0,
            )
        return card

    def build_folder_card(self, parent: tk.Misc) -> ttk.Frame:
        card = self.card(parent)
        self.folder_name_var = tk.StringVar()
        self.folder_path_var = tk.StringVar()
        ttk.Label(card, textvariable=self.folder_name_var, style="Section.Card.TLabel", width=1).grid(
            row=0, column=0, sticky="ew"
        )
        self.folder_path_label = ttk.Label(
            card, textvariable=self.folder_path_var, style="Subtle.Card.TLabel", width=1
        )
        self.folder_path_label.grid(row=1, column=0, sticky="ew")
        self.folder_path_label.bind("<Configure>", lambda _event: self.show_save_folder())
        ttk.Button(card, text="Change Folder", command=self.choose_save_folder).grid(
            row=0, column=1, rowspan=2, padx=(self.theme.px(12), 0)
        )
        return card

    def build_downloads_card(self, parent: tk.Misc) -> ttk.Frame:
        px = self.theme.px
        card = self.card(parent)
        card.rowconfigure(1, weight=1)
        ttk.Label(card, text="Your downloads", style="Section.Card.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, px(8))
        )
        self.downloads_tree = ttk.Treeview(
            card, columns=("info",), show="tree", selectmode="browse", style="List.Treeview", height=1
        )
        self.downloads_tree.column("#0", width=px(150), minwidth=px(80), stretch=True)
        self.downloads_tree.column("info", width=px(110), minwidth=px(110), stretch=False, anchor="e")
        self.downloads_tree.grid(row=1, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(
            card, orient="vertical", command=self.downloads_tree.yview, style="Slim.Vertical.TScrollbar"
        )

        def scrolled(first: str, last: str) -> None:
            scrollbar.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                scrollbar.grid_remove()
            else:
                scrollbar.grid(row=1, column=1, sticky="ns", padx=(px(4), 0))

        self.downloads_tree.configure(yscrollcommand=scrolled)
        # Column widths settle after the resize event itself, so wait for that.
        self.downloads_tree.bind("<Configure>", lambda _event: self.after_idle(self.refit_row_labels))
        self.downloads_tree.bind("<<TreeviewSelect>>", lambda _event: self.update_open_buttons())
        self.downloads_tree.bind("<Double-1>", lambda _event: self.open_selected())
        self.downloads_tree.bind("<Return>", lambda _event: self.open_selected())
        self.empty_label = ttk.Label(
            self.downloads_tree,
            text="Nothing here yet.\nFinished downloads\nwill appear here.",
            style="Subtle.Card.TLabel",
            justify="center",
        )

        self.details_frame = ttk.Frame(card, style="Inner.TFrame")
        self.details_frame.columnconfigure(0, weight=1)
        self.details_frame.rowconfigure(1, weight=1)
        ttk.Label(self.details_frame, text="Technical details", style="Subtle.Card.TLabel").grid(
            row=0, column=0, sticky="w", pady=(px(8), px(4))
        )
        log_field = ttk.Frame(self.details_frame, style="Field.TFrame", padding=px(6))
        log_field.grid(row=1, column=0, sticky="nsew")
        self.log_text = tk.Text(
            log_field,
            height=1,
            width=10,
            wrap="char",
            font=FONT_LOG,
            state="disabled",
            borderwidth=0,
            highlightthickness=0,
        )
        self.log_text.pack(fill="both", expand=True)

        buttons = ttk.Frame(card, style="Inner.TFrame")
        buttons.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(px(10), 0))
        self.open_button = ttk.Button(buttons, text="Open", command=self.open_selected)
        self.open_button.pack(side="left")
        self.show_button = ttk.Button(buttons, text="Show in Folder", command=self.show_selected_in_folder)
        self.show_button.pack(side="left", padx=(px(8), 0))
        return card

    def build_action_bar(self, parent: tk.Misc) -> ttk.Frame:
        px = self.theme.px
        bar = self.card(parent)
        bar.rowconfigure(0, weight=1)
        ttk.Label(bar, textvariable=self.status_var, style="Strong.Card.TLabel", width=1).grid(
            row=0, column=0, sticky="ew"
        )
        self.progress = ttk.Progressbar(
            bar, maximum=100, variable=self.progress_var, style="Round.Horizontal.TProgressbar"
        )
        self.progress.grid(row=1, column=0, sticky="ew", pady=px(4))
        self.progress.grid_remove()
        self.progress_label = ttk.Label(
            bar, textvariable=self.progress_text_var, style="Subtle.Card.TLabel", width=1
        )
        self.progress_label.grid(row=2, column=0, sticky="ew")
        self.progress_label.grid_remove()
        self.start_button = ttk.Button(
            bar, text="Start Download", style="Primary.TButton", command=self.start_downloads
        )
        self.cancel_button = ttk.Button(bar, text="Cancel", style="Danger.TButton", command=self.cancel_download)
        for button in (self.start_button, self.cancel_button):
            button.grid(row=0, column=1, rowspan=3, sticky="ew", padx=(px(16), 0))
        bar.columnconfigure(1, minsize=self.start_button.winfo_reqwidth() + px(16))
        self.cancel_button.grid_remove()
        return bar

    def apply_widget_colors(self) -> None:
        """Colour the few classic Tk widgets that ttk themes do not reach."""
        c = self.theme.colors
        for widget in (self.url_text, self.log_text):
            widget.configure(
                bg=c["field"],
                fg=c["text"],
                insertbackground=c["text"],
                selectbackground=c["accent"],
                selectforeground=c["on_accent"],
            )
        self.menu.configure(
            bg=c["card"],
            fg=c["text"],
            activebackground=c["accent"],
            activeforeground=c["on_accent"],
            disabledforeground=c["disabled_text"],
            selectcolor=c["text"],
        )
        self.downloads_tree.tag_configure("complete", foreground=c["ok_text"])
        self.downloads_tree.tag_configure("failed", foreground=c["bad_text"])
        self.downloads_tree.tag_configure("cancelled", foreground=c["subtle"])
        set_dark_title_bar(self, self.dark_mode_var.get())

    # ------------------------------------------------------------------
    # Banner: messages inside the window instead of pop-ups
    # ------------------------------------------------------------------
    def show_banner(self, kind: str, message: str, *actions: tuple[str, Callable[[], object]]) -> None:
        px, name = self.theme.px, kind.title()
        self.hide_banner()
        self.banner_kind, self.banner_message = kind, message
        self.banner.configure(style=f"{name}.Banner.TFrame", padding=(px(14), px(8)))
        self.banner.columnconfigure(1, weight=1)
        icon = {"info": "i", "success": "\u2713", "warning": "!", "error": "\u2715"}[kind]
        ttk.Label(self.banner, text=icon, style=f"{name}.BannerIcon.TLabel").grid(
            row=0, column=0, padx=(0, px(12))
        )
        label = ttk.Label(self.banner, text=message, style=f"{name}.Banner.TLabel", width=1)
        label.grid(row=0, column=1, sticky="ew")
        label.bind("<Configure>", lambda event: label.configure(wraplength=event.width))
        for column, (text, command) in enumerate((*actions, ("Close", self.hide_banner)), start=2):
            ttk.Button(self.banner, text=text, style=f"{name}.Banner.TButton", command=command).grid(
                row=0, column=column, padx=(px(8), 0)
            )
        self.banner.grid()

    def hide_banner(self) -> None:
        self.banner_kind = self.banner_message = ""
        for child in self.banner.winfo_children():
            child.destroy()
        self.banner.grid_remove()

    # ------------------------------------------------------------------
    # Links, folder and menu actions
    # ------------------------------------------------------------------
    def focus_next_widget(self, event: tk.Event) -> str:
        event.widget.tk_focusNext().focus_set()
        return "break"

    def start_from_keyboard(self, _event: tk.Event) -> str:
        self.start_downloads()
        return "break"

    def on_links_changed(self, _event: Optional[tk.Event] = None) -> None:
        # Resetting the flag fires this event again, so only do it when it is set.
        if self.url_text.edit_modified():
            self.url_text.edit_modified(False)
        if self.url_text.get("1.0", "end").strip():
            self.url_hint.place_forget()
        else:
            self.url_hint.place(x=0, y=0)

    def clear_links(self) -> None:
        self.url_text.delete("1.0", "end")

    def offer_clipboard_url(self) -> None:
        try:
            text = self.clipboard_get()
        except tk.TclError:
            return
        if URL_RE.search(text) and not self.url_text.get("1.0", "end").strip():
            self.show_banner(
                "info", "You have a link copied. Do you want to use it?", ("Paste Link", self.paste_clipboard)
            )

    def paste_clipboard(self) -> None:
        try:
            text = self.clipboard_get().strip()
        except tk.TclError:
            text = ""
        if not URL_RE.search(text):
            self.show_banner(
                "warning", "No link has been copied yet. Copy a video link first, then press Paste Link."
            )
            return
        existing = self.url_text.get("1.0", "end-1c")
        separator = "\n" if existing and not existing.endswith("\n") else ""
        self.url_text.insert("end-1c", separator + text + "\n")
        self.url_text.see("end")
        self.hide_banner()

    def remove_finished_links(self) -> None:
        """Leave only links that still need downloading, so they can be retried."""
        finished = {job.url for job in self.jobs if job.status == "Complete"}
        remaining = [url for url in self.extract_urls() if url not in finished]
        self.clear_links()
        if remaining:
            self.url_text.insert("1.0", "\n".join(remaining) + "\n")

    def choose_save_folder(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.save_dir_var.get() or str(self.paths.downloads))
        if chosen:
            self.save_dir_var.set(str(Path(chosen)))
            self.show_save_folder()
            self.hide_banner()
            self.save_settings()

    def show_save_folder(self) -> None:
        path = self.save_dir_var.get()
        self.folder_name_var.set(f"3.  Save to {Path(path).name or path}")
        width = self.folder_path_label.winfo_width()
        self.folder_path_var.set(shorten_to_width(path, self.small_font, width, middle=True))

    def toggle_details(self) -> None:
        self.update_details_visibility()
        self.save_settings()

    def show_details(self) -> None:
        self.details_var.set(True)
        self.toggle_details()

    def update_details_visibility(self) -> None:
        card = self.details_frame.master
        if self.details_var.get():
            self.details_frame.grid(row=2, column=0, columnspan=2, sticky="nsew")
            card.rowconfigure(2, weight=1)
        else:
            self.details_frame.grid_remove()
            card.rowconfigure(2, weight=0)

    def toggle_dark_mode(self) -> None:
        self.theme.apply(self.dark_mode_var.get())
        self.apply_widget_colors()
        self.save_settings()

    def write_log(self, text: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text.rstrip() + "\n")
        self.log_text.delete("1.0", "end-2000l")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # ------------------------------------------------------------------
    # Downloads list: this session's queue followed by earlier downloads
    # ------------------------------------------------------------------
    def refresh_downloads(self) -> None:
        tree = self.downloads_tree
        selected = self.selected_path()
        tree.delete(*tree.get_children())
        self.row_paths, self.row_labels = {}, {}
        for index in range(len(self.jobs)):
            tree.insert("", "end", iid=f"job-{index}")
            self.update_queue_row(index)

        listed = {job.file_path for job in self.jobs if job.status == "Complete"}
        for index, entry in enumerate(self.load_history()[:50]):
            file_path = str(entry.get("file_path") or "")
            if file_path and file_path in listed:
                continue
            listed.add(file_path)
            iid = f"history-{index}"
            title = str(entry.get("title") or "")
            label = download_label(title, file_path) if file_path else str(entry.get("url", "Unknown"))
            tree.insert("", "end", iid=iid, values=(friendly_date(str(entry.get("downloaded_at", ""))),))
            self.set_row_label(iid, label)
            if file_path:
                self.row_paths[iid] = Path(file_path)

        for iid, path in self.row_paths.items():
            if path == selected:
                tree.selection_set(iid)
                break
        if tree.get_children():
            self.empty_label.place_forget()
        else:
            self.empty_label.place(relx=0.5, rely=0.45, anchor="center")
        self.update_open_buttons()

    def update_queue_row(self, index: int, info: str = "") -> None:
        job, iid = self.jobs[index], f"job-{index}"
        if job.status == "Complete" and job.file_path:
            label = download_label(job.title, job.file_path)
            self.row_paths[iid] = Path(job.file_path)
        else:
            label = job.title or job.url
        mark = {"Complete": "\u2713 ", "Failed": "\u2715 "}.get(job.status, "")
        self.downloads_tree.item(iid, values=(info or mark + job.status,), tags=(job.status.lower(),))
        self.set_row_label(iid, label)

    def set_row_label(self, iid: str, label: str) -> None:
        self.row_labels[iid] = label
        width = self.downloads_tree.column("#0", "width") - self.theme.px(12)
        self.downloads_tree.item(iid, text=shorten_to_width(label, self.small_font, width))

    def refit_row_labels(self) -> None:
        for iid, label in self.row_labels.items():
            self.set_row_label(iid, label)

    def selected_path(self) -> Optional[Path]:
        selection = self.downloads_tree.selection()
        return self.row_paths.get(selection[0]) if selection else None

    def update_open_buttons(self) -> None:
        state = "normal" if self.selected_path() else "disabled"
        self.open_button.configure(state=state)
        self.show_button.configure(state=state)

    def open_selected(self) -> None:
        self.open_download(self.selected_path())

    def show_selected_in_folder(self) -> None:
        self.show_in_folder(self.selected_path())

    def open_download(self, path: Optional[Path]) -> None:
        if path and self.check_file_exists(path):
            self.open_path(path)

    def show_in_folder(self, path: Optional[Path]) -> None:
        if not path or not self.check_file_exists(path):
            return
        if platform.system() == "Windows":
            subprocess.Popen(f'explorer /select,"{path}"')
        else:
            self.open_path(path.parent)

    def check_file_exists(self, path: Path) -> bool:
        if path.exists():
            return True
        self.show_banner("warning", "That file could not be found. It may have been moved or deleted.")
        return False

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
            "before_dl:VIDEO_TITLE:%(title)s",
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
        explanations = (
            (
                "[errno 13]",
                "Windows blocked the downloader from saving the file. Try a different save folder, "
                "and close the file if it is already open. Antivirus software can also cause this.",
            ),
            ("private video", "This video is private, so it cannot be downloaded."),
            ("video unavailable", "This video is not available. It may have been removed."),
            ("sign in to confirm", "The website is asking for a sign-in, so this video cannot be downloaded."),
            ("unsupported url", "This link does not lead to a video the app can download."),
            ("http error 404", "Nothing was found at this link. Check that it is correct."),
            ("getaddrinfo failed", "The website could not be reached. Check your internet connection."),
        )
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        for line in reversed(lines):
            if line.startswith("ERROR:"):
                for marker, explanation in explanations:
                    if marker in line.lower():
                        return f"{explanation}\n\nDetails: {line[:500]}"
                return line[:500]
        return "The downloader stopped before it could save the file."

    @staticmethod
    def summarize_results(completed: int, failures: list[str], save_dir: Path) -> tuple[str, str]:
        """Return the outcome ("success", "partial" or "failed") and a message for the user."""
        total = completed + len(failures)
        if not failures:
            what = "Your download is ready." if total == 1 else f"All {total} downloads are ready."
            return "success", f"{what} Saved to {save_dir}"
        if completed:
            outcome = "partial"
            message = f"{completed} of {total} downloads were saved. {len(failures)} could not be downloaded."
        else:
            outcome = "failed"
            message = "The download did not work. Nothing was saved."
        return outcome, f"{message}\n\n{failures[0]}"

    # ------------------------------------------------------------------
    # Download handling
    # ------------------------------------------------------------------
    def extract_urls(self) -> list[str]:
        return list(dict.fromkeys(URL_RE.findall(self.url_text.get("1.0", "end"))))

    def start_downloads(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        urls = self.extract_urls()
        if not urls:
            self.show_banner("warning", "Paste at least one video link first, then press Start Download.")
            self.url_text.focus_set()
            return

        save_dir = Path(self.save_dir_var.get()).expanduser()
        try:
            save_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            self.show_banner(
                "error",
                f"This folder cannot be used: {save_dir}\nChoose a different folder, then try again.",
                ("Choose Folder", self.choose_save_folder),
            )
            self.write_log(f"ERROR: {exc}")
            return
        try:
            check_folder_writable(save_dir)
        except OSError as exc:
            self.show_banner(
                "error",
                f"Windows will not let this app save files in {save_dir}\nChoose a different folder, then try again.",
                ("Choose Folder", self.choose_save_folder),
            )
            self.write_log(f"ERROR: {exc}")
            return

        yt_dlp = self.find_yt_dlp()
        if yt_dlp is None:
            self.show_banner("error", f"Part of the app is missing. Please install {APP_DISPLAY_NAME} again.")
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
        self.refresh_downloads()
        self.hide_banner()
        self.set_running(True)
        self.cancel_requested = False
        self.status_var.set("Getting ready...")

        self.worker = threading.Thread(target=self.download_worker, args=(save_dir,), daemon=True)
        self.worker.start()

    def set_running(self, running: bool) -> None:
        show, hide = (self.cancel_button, self.start_button) if running else (self.start_button, self.cancel_button)
        hide.grid_remove()
        show.grid()
        self.progress_var.set(0)
        self.progress_text_var.set("")
        self.progress_index = -1
        for widget in (self.progress, self.progress_label):
            if running:
                widget.grid()
            else:
                widget.grid_remove()

    def downloading_status(self, index: int) -> str:
        count = f" {index + 1} of {len(self.jobs)}" if len(self.jobs) > 1 else ""
        title = self.jobs[index].title
        return f"Downloading{count}: {title}" if title else f"Downloading{count}..."

    def show_progress(self, index: int, percent: Optional[float], eta: str) -> None:
        if index != self.progress_index or percent is None:
            self.progress_index, self.progress_peak = index, 0.0
        # Video and sound can arrive as two downloads; never let the bar go backwards.
        self.progress_peak = max(self.progress_peak, percent or 0.0)
        self.progress_var.set((index + self.progress_peak / 100) / len(self.jobs) * 100)
        if self.progress_peak >= 100:
            self.progress_text_var.set("Finishing up...")
            self.update_queue_row(index, "Finishing up")
        elif self.progress_peak > 0:
            left = friendly_eta(eta) if eta else ""
            self.progress_text_var.set(f"{self.progress_peak:.0f}%" + (f"  \u2022  {left}" if left else ""))
            self.update_queue_row(index, f"{self.progress_peak:.0f}%")
        else:
            self.progress_text_var.set("Looking up the video...")

    def finish_downloads(self, outcome: str, message: str) -> None:
        self.set_running(False)
        self.remove_finished_links()
        self.refresh_downloads()
        self.status_var.set("Ready when you are.")
        kind = {"success": "success", "partial": "warning", "failed": "error"}.get(outcome, "info")
        actions: list[tuple[str, Callable[[], object]]] = []
        if outcome in ("partial", "failed"):
            actions.append(("Show Details", self.show_details))
        elif outcome == "success" and self.last_completed_file:
            path = self.last_completed_file
            actions.append(("Open File", lambda: self.open_download(path)))
            actions.append(("Show in Folder", lambda: self.show_in_folder(path)))
        # The technical part stays available under Show Details.
        self.show_banner(kind, message.split("\n\nDetails:")[0].replace("\n\n", "\n"), *actions)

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
            self.message_queue.put(("status", self.downloading_status(index)))
            self.message_queue.put(("progress", (index, None, "")))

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
                            self.message_queue.put(("progress", (index, None, "")))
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

        progress_match = PROGRESS_RE.search(line)
        if progress_match:
            percent, eta = float(progress_match.group(1)), progress_match.group(2) or ""
            self.message_queue.put(("progress", (index, percent, eta)))

        title_match = TITLE_RE.match(line)
        if title_match:
            self.jobs[index].title = title_match.group(1).strip()
            self.message_queue.put(("status", self.downloading_status(index)))
            self.message_queue.put(("queue", index))
            return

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
                    self.show_progress(*payload)
                elif kind == "queue":
                    self.update_queue_row(int(payload))
                elif kind == "history":
                    self.refresh_downloads()
                elif kind == "banner":
                    self.show_banner(*payload)
                elif kind == "app_update_result":
                    self.handle_app_update_result(payload)
                elif kind == "app_update_error":
                    self.show_banner(
                        "error", "Could not check for updates. Check your internet connection and try again."
                    )
                    self.write_log(f"App update check failed: {payload}")
                elif kind == "done":
                    outcome, message = payload
                    self.finish_downloads(outcome, message)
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
        self.show_banner("info", "Checking for app updates...")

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
            self.show_banner(
                "info",
                f"Version {latest_version} is available. You have version {APP_VERSION}.",
                ("Open Download Page", lambda: webbrowser.open(release_url)),
            )
            return

        self.show_banner("success", f"You have the latest version ({APP_VERSION}).")

    def check_update_downloader(self) -> None:
        if self.worker and self.worker.is_alive():
            self.show_banner("warning", "Wait for the current download to finish, then update the downloader.")
            return
        if self.find_yt_dlp() is None:
            self.show_banner("error", f"Part of the app is missing. Please install {APP_DISPLAY_NAME} again.")
            return
        self.show_banner("info", "Updating the downloader. This can take a minute...")
        failed = (
            "error",
            "The downloader could not be updated. Check your internet connection and try again.",
            ("Show Details", self.show_details),
        )

        def update() -> None:
            self.message_queue.put(("log", "Checking for a downloader update..."))
            try:
                result, _path = self.update_downloader_engine()
                output = (result.stdout or "") + (result.stderr or "")
                self.message_queue.put(("log", output.strip() or "No updater output."))
                if result.returncode == 0:
                    self.message_queue.put(("banner", ("success", "The downloader is up to date.")))
                else:
                    self.message_queue.put(("banner", failed))
            except Exception as exc:
                self.message_queue.put(("log", f"Updater error: {exc}"))
                self.message_queue.put(("banner", failed))

        threading.Thread(target=update, daemon=True).start()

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
    def version_tuple(version: str) -> tuple[int, int, int]:
        parts = [int(part) for part in re.findall(r"\d+", version)[:3]]
        while len(parts) < 3:
            parts.append(0)
        return tuple(parts)

    @staticmethod
    def safe_command_for_log(command: Iterable[str]) -> str:
        return " ".join(f'"{part}"' if " " in part else part for part in command)


def main() -> None:
    enable_dpi_awareness()
    app = SimpleYTDLPApp()
    app.mainloop()


if __name__ == "__main__":
    main()
