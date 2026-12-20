"""
Colours, fonts and rounded ttk styles for SimpleYTDLP.

Everything is drawn with plain Tk: the rounded shapes are small anti-aliased
images generated here at the right size for the screen, so the app needs no
extra UI libraries or image files.
"""

from __future__ import annotations

import base64
import math
import struct
import tkinter as tk
import zlib
from tkinter import ttk
from typing import Callable, Optional

FONT = ("Segoe UI", 12)
FONT_SMALL = ("Segoe UI", 11)
FONT_STRONG = ("Segoe UI Semibold", 12)
FONT_SECTION = ("Segoe UI Semibold", 13)
FONT_PRIMARY = ("Segoe UI Semibold", 14)
FONT_TITLE = ("Segoe UI Semibold", 20)
FONT_LOG = ("Consolas", 10)

BANNER_KINDS = ("info", "success", "warning", "error")

LIGHT = {
    "window": "#eef1f6",
    "card": "#ffffff",
    "card_border": "#dbe1ea",
    "field": "#f8fafc",
    "field_border": "#8492a6",
    "text": "#1a2330",
    "subtle": "#4d5b70",
    "button": "#e6ebf3",
    "button_hover": "#d8e0ec",
    "button_pressed": "#c8d3e3",
    "disabled_text": "#7b8798",
    "accent": "#1f5fd6",
    "accent_hover": "#194fb5",
    "accent_pressed": "#143f92",
    "accent_tint": "#e8f0fe",
    "danger": "#b92b2b",
    "danger_hover": "#9c2222",
    "danger_pressed": "#7f1a1a",
    "on_accent": "#ffffff",
    "trough": "#dde3ec",
    "thumb": "#a9b4c4",
    "ok_text": "#17693e",
    "bad_text": "#b02525",
    "info_bg": "#e3edfd",
    "success_bg": "#dff3e7",
    "warning_bg": "#fdf0d0",
    "error_bg": "#fce4e4",
}

DARK = {
    "window": "#12161c",
    "card": "#1c222b",
    "card_border": "#2c3541",
    "field": "#141920",
    "field_border": "#66748a",
    "text": "#eef2f7",
    "subtle": "#aeb9c8",
    "button": "#2d3643",
    "button_hover": "#394455",
    "button_pressed": "#465367",
    "disabled_text": "#7d899a",
    "accent": "#2f6fe0",
    "accent_hover": "#285fc2",
    "accent_pressed": "#214fa3",
    "accent_tint": "#1d3157",
    "danger": "#c23a3a",
    "danger_hover": "#a83030",
    "danger_pressed": "#8c2727",
    "on_accent": "#ffffff",
    "trough": "#303a47",
    "thumb": "#56647a",
    "ok_text": "#6fd69b",
    "bad_text": "#ff9b9b",
    "info_bg": "#1d3157",
    "success_bg": "#173c29",
    "warning_bg": "#46370f",
    "error_bg": "#4d2022",
}


def contrast_ratio(first: str, second: str) -> float:
    """WCAG contrast ratio between two #rrggbb colours."""

    def luminance(colour: str) -> float:
        channels = [value / 255 for value in _rgb(colour)]
        linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


# ----------------------------------------------------------------------
# Image generation
# ----------------------------------------------------------------------
Pixel = tuple[int, int, int, int]
BOX_MIDDLE = 128


def _rgb(colour: str) -> tuple[int, int, int]:
    return int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16)


def _clamp(value: float) -> float:
    return 0.0 if value < 0 else 1.0 if value > 1 else value


def _png(width: int, height: int, pixel: Callable[[int, int], Pixel]) -> str:
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            rows.extend(pixel(x, y))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(bytes(rows))) + chunk(b"IEND", b"")
    return base64.b64encode(png).decode("ascii")


def rounded_box(corner: int, fill: str, outline: Optional[str] = None, line: float = 0) -> str:
    """A rounded square whose middle ttk repeats to fill any size.

    ttk tiles the middle rather than stretching it, so the middle has to be large
    or drawing a big panel takes many thousands of tiny steps. Only the corners
    and one middle pixel are calculated; the rest are copies.
    """
    fill_rgb, line_rgb = _rgb(fill), _rgb(outline or fill)
    half = corner + 0.5

    def shade(x: int, y: int) -> Pixel:
        dx, dy = abs(x + 0.5 - half) - 0.5, abs(y + 0.5 - half) - 0.5
        distance = math.hypot(max(dx, 0), max(dy, 0)) + min(max(dx, dy), 0) - corner
        inside = _clamp(0.5 - (distance + line)) if outline else 1.0
        red, green, blue = (round(a + (b - a) * inside) for a, b in zip(line_rgb, fill_rgb))
        return red, green, blue, round(255 * _clamp(0.5 - distance))

    small = [[shade(x, y) for x in range(2 * corner + 1)] for y in range(2 * corner + 1)]

    def source(position: int) -> int:
        return position if position < corner else max(corner, position - BOX_MIDDLE + 1)

    size = 2 * corner + BOX_MIDDLE
    return _png(size, size, lambda x, y: small[source(y)][source(x)])


def radio_dot(size: int, gap: int, fill: str, outline: str, line: float, dot: Optional[str]) -> str:
    """A radio indicator with a transparent gap on its right-hand side."""
    fill_rgb, line_rgb = _rgb(fill), _rgb(outline)
    dot_rgb = _rgb(dot) if dot else fill_rgb
    half = size / 2

    def pixel(x: int, y: int) -> Pixel:
        distance = math.hypot(x + 0.5 - half, y + 0.5 - half)
        inside = _clamp(0.5 - (distance - half + line))
        centre = _clamp(0.5 - (distance - size * 0.2)) if dot else 0.0
        colour = [a + (b - a) * inside for a, b in zip(line_rgb, fill_rgb)]
        red, green, blue = (round(a + (b - a) * centre) for a, b in zip(colour, dot_rgb))
        return red, green, blue, round(255 * _clamp(0.5 - (distance - half)))

    return _png(size + gap, size, pixel)


# ----------------------------------------------------------------------
# ttk themes
# ----------------------------------------------------------------------
class Theme:
    """Builds the light and dark ttk themes and switches between them."""

    def __init__(self, root: tk.Tk, scale: float) -> None:
        self.root = root
        self.scale = scale
        self.style = ttk.Style(root)
        self.images: list[tk.PhotoImage] = []
        self.colors = LIGHT

    def px(self, value: float) -> int:
        return max(1, round(value * self.scale))

    def apply(self, dark: bool) -> dict[str, str]:
        self.colors = DARK if dark else LIGHT
        name = "simple-dark" if dark else "simple-light"
        if name not in self.style.theme_names():
            self.style.theme_create(name, parent="clam")
            self.style.theme_use(name)
            self._build()
        else:
            self.style.theme_use(name)
        self.root.configure(bg=self.colors["window"])
        return self.colors

    def _image(self, data: str) -> tk.PhotoImage:
        image = tk.PhotoImage(master=self.root, data=data)
        self.images.append(image)  # Tk does not keep its own reference.
        return image

    def _box(self, radius: float, fill: str, outline: Optional[str] = None, line: float = 1) -> tk.PhotoImage:
        return self._image(rounded_box(self.px(radius), fill, outline, self.px(line)))

    def _element(self, name: str, radius: float, default: tk.PhotoImage, *states: tuple) -> None:
        corner = self.px(radius)
        self.style.element_create(
            name,
            "image",
            default,
            *states,
            border=corner,
            padding=0,
            sticky="nsew",
            width=2 * corner,
            height=2 * corner,
        )

    def _flat(self, style: str, background: str, foreground: str, **options: object) -> None:
        """Set colours for every state, overriding what the clam theme maps."""
        self.style.configure(style, background=background, foreground=foreground, **options)
        self.style.map(
            style,
            background=[("disabled", background), ("!disabled", background)],
            foreground=[("disabled", self.colors["disabled_text"]), ("!disabled", foreground)],
        )

    def _build(self) -> None:
        c, px, style = self.colors, self.px, self.style

        self._flat("TFrame", c["window"], c["text"])
        self._flat("TLabel", c["window"], c["text"], font=FONT)
        self._flat("Title.TLabel", c["window"], c["text"], font=FONT_TITLE)
        self._flat("Inner.TFrame", c["card"], c["text"])
        self._flat("Card.TLabel", c["card"], c["text"], font=FONT)
        self._flat("Strong.Card.TLabel", c["card"], c["text"], font=FONT_STRONG)
        self._flat("Section.Card.TLabel", c["card"], c["text"], font=FONT_SECTION)
        self._flat("Subtle.Card.TLabel", c["card"], c["subtle"], font=FONT_SMALL)
        self._flat("Placeholder.TLabel", c["field"], c["subtle"], font=FONT)

        self._element("Card.box", 10, self._box(10, c["card"], c["card_border"]))
        style.layout("Card.TFrame", [("Card.box", {"sticky": "nsew"})])
        self._flat("Card.TFrame", c["window"], c["text"])

        self._element(
            "Field.box",
            7,
            self._box(7, c["field"], c["field_border"]),
            ("focus", self._box(7, c["field"], c["accent"], 2)),
        )
        style.layout("Field.TFrame", [("Field.box", {"sticky": "nsew"})])
        self._flat("Field.TFrame", c["card"], c["text"])

        self._build_buttons()
        self._build_banners()

        # Choice tiles: radio buttons that look like large, easy targets.
        ring = self._box(8, c["accent_tint"], c["text"], 2)
        self._element(
            "Tile.box",
            8,
            self._box(8, c["card"], c["field_border"]),
            ("focus", "selected", ring),
            ("selected", self._box(8, c["accent_tint"], c["accent"], 2)),
            ("active", self._box(8, c["button"], c["field_border"])),
        )
        dot, gap = px(20), px(10)
        style.element_create(
            "Tile.dot",
            "image",
            self._image(radio_dot(dot, gap, c["card"], c["field_border"], px(2), None)),
            ("selected", self._image(radio_dot(dot, gap, c["accent"], c["accent"], px(1), c["on_accent"]))),
            sticky="",
        )
        style.layout(
            "Tile.TRadiobutton",
            [
                (
                    "Tile.box",
                    {
                        "sticky": "nsew",
                        "children": [
                            (
                                "Radiobutton.padding",
                                {
                                    "sticky": "nsew",
                                    "children": [
                                        ("Tile.dot", {"side": "left", "sticky": ""}),
                                        ("Radiobutton.label", {"side": "left", "sticky": "nsew"}),
                                    ],
                                },
                            )
                        ],
                    },
                )
            ],
        )
        self._flat("Tile.TRadiobutton", c["card"], c["text"], font=FONT, padding=(px(12), px(8)))

        self._element("Round.Horizontal.Progressbar.trough", 6, self._box(6, c["trough"]))
        self._element("Round.Horizontal.Progressbar.pbar", 6, self._box(6, c["accent"]))
        style.layout(
            "Round.Horizontal.TProgressbar",
            [
                (
                    "Round.Horizontal.Progressbar.trough",
                    {
                        "sticky": "ew",
                        "children": [("Round.Horizontal.Progressbar.pbar", {"side": "left", "sticky": "ns"})],
                    },
                )
            ],
        )
        self._flat("Round.Horizontal.TProgressbar", c["card"], c["text"])

        self._element("Slim.Vertical.Scrollbar.trough", 5, self._box(5, c["card"]))
        self._element(
            "Slim.Vertical.Scrollbar.thumb",
            5,
            self._box(5, c["thumb"]),
            ("active", self._box(5, c["field_border"])),
        )
        style.layout(
            "Slim.Vertical.TScrollbar",
            [
                (
                    "Slim.Vertical.Scrollbar.trough",
                    {
                        "sticky": "ns",
                        "children": [("Slim.Vertical.Scrollbar.thumb", {"expand": True, "sticky": "nsew"})],
                    },
                )
            ],
        )
        self._flat("Slim.Vertical.TScrollbar", c["card"], c["text"])

        style.layout("List.Treeview", [("Treeview.treearea", {"sticky": "nsew"})])
        # A flat list, so leave out the space normally kept for expand arrows.
        style.layout(
            "List.Treeview.Item",
            [("Treeitem.padding", {"sticky": "nsew", "children": [("Treeitem.text", {"sticky": "nsew"})]})],
        )
        style.configure(
            "List.Treeview",
            background=c["card"],
            fieldbackground=c["card"],
            foreground=c["text"],
            font=FONT_SMALL,
            rowheight=px(36),
            borderwidth=0,
            indent=0,
        )
        style.map(
            "List.Treeview",
            background=[("selected", c["accent"])],
            foreground=[("selected", c["on_accent"])],
        )

    def _button(self, style: str, element: str, background: str, foreground: str, **options: object) -> None:
        self.style.layout(
            style,
            [
                (
                    element,
                    {
                        "sticky": "nsew",
                        "children": [
                            (
                                "Button.padding",
                                {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]},
                            )
                        ],
                    },
                )
            ],
        )
        settings = {"font": FONT_STRONG, "padding": (self.px(14), self.px(8)), "anchor": "center", **options}
        self._flat(style, background, foreground, **settings)

    def _build_buttons(self) -> None:
        c = self.colors
        for element, key in (("Plain.button", "button"), ("Accent.button", "accent"), ("Danger.button", "danger")):
            self._element(
                element,
                8,
                self._box(8, c[key]),
                ("disabled", self._box(8, c["trough"])),
                ("pressed", self._box(8, c[f"{key}_pressed"])),
                ("focus", self._box(8, c[f"{key}_hover"], c["text"], 2)),
                ("active", self._box(8, c[f"{key}_hover"])),
            )
        large = {"font": FONT_PRIMARY, "padding": (self.px(26), self.px(13))}
        self._button("TButton", "Plain.button", c["card"], c["text"])
        self._button("Header.TMenubutton", "Plain.button", c["window"], c["text"])
        self._button("Primary.TButton", "Accent.button", c["card"], c["on_accent"], **large)
        self._button("Danger.TButton", "Danger.button", c["card"], c["on_accent"], **large)

    def _build_banners(self) -> None:
        c = self.colors
        for kind in BANNER_KINDS:
            name, tint = kind.title(), c[f"{kind}_bg"]
            self._element(f"{name}Banner.box", 10, self._box(10, tint))
            self.style.layout(f"{name}.Banner.TFrame", [(f"{name}Banner.box", {"sticky": "nsew"})])
            self._flat(f"{name}.Banner.TFrame", c["window"], c["text"])
            self._flat(f"{name}.BannerInner.TFrame", tint, c["text"])
            self._flat(f"{name}.Banner.TLabel", tint, c["text"], font=FONT)
            self._flat(f"{name}.BannerIcon.TLabel", tint, c["text"], font=FONT_TITLE)
            self._button(f"{name}.Banner.TButton", "Plain.button", tint, c["text"], font=FONT_STRONG)
