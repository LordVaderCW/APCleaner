"""Cached SVG-derived icons for Tk 8.6; no extra runtime dependencies."""
import tkinter as tk
from tkinter import ttk

from .icon_data import IMAGES, SIZES


def scale(widget) -> float:
    return float(widget.winfo_fpixels("1i")) / 96


def pixels(widget, value) -> int:
    return round(value * scale(widget))


def icon(widget, name: str, tone: str = "ink") -> tk.PhotoImage:
    root = widget._root()
    if not hasattr(root, "_icon_cache"):
        root._icon_cache = {}
    size = min(SIZES, key=lambda value: abs(value - pixels(widget, 16)))
    key = (name, tone, size)
    if key not in root._icon_cache:
        root._icon_cache[key] = tk.PhotoImage(master=root, data=IMAGES[key])
    return root._icon_cache[key]


class Tooltip:
    """Keep short labels understandable with mouse and keyboard focus help."""
    def __init__(self, widget, text):
        self.widget, self.text = widget, text
        self.timer = self.window = None
        for event in ("<Enter>", "<FocusIn>"):
            widget.bind(event, self.schedule, add="+")
        for event in ("<Leave>", "<FocusOut>", "<ButtonPress>", "<Destroy>"):
            widget.bind(event, self.hide, add="+")

    def schedule(self, _=None):
        self.hide()
        self.timer = self.widget.after(650, self.show)

    def show(self):
        self.timer = None
        if not self.widget.winfo_exists() or not self.widget.winfo_ismapped():
            return
        self.window = tk.Toplevel(self.widget)
        self.window.overrideredirect(True)
        label = tk.Label(self.window, text=self.text, bg="#263247", fg="white",
                         padx=8, pady=5, font=("Segoe UI", 9), wraplength=pixels(self.widget, 300))
        label.pack()
        self.window.update_idletasks()
        x = min(self.widget.winfo_rootx(), self.widget.winfo_screenwidth() - self.window.winfo_reqwidth() - 8)
        y = min(self.widget.winfo_rooty() + self.widget.winfo_height() + 4,
                self.widget.winfo_screenheight() - self.window.winfo_reqheight() - 8)
        self.window.geometry(f"+{max(0, x)}+{max(0, y)}")

    def hide(self, _=None):
        if self.timer is not None:
            self.widget.after_cancel(self.timer)
            self.timer = None
        if self.window is not None:
            self.window.destroy()
            self.window = None


def button(parent, text, command, *, name="check", primary=False, tip=None, **kwargs):
    image = icon(parent, name, "white" if primary else "ink")
    disabled = icon(parent, name, "muted")
    # Retain the semantic text for accessibility; render only the SVG-derived image.
    control = ttk.Button(parent, text=text, image=(image, "disabled", disabled), compound="image", width=0,
                         style="Primary.TButton" if primary else "TButton", command=command, **kwargs)
    control.tooltip = Tooltip(control, tip or text.rstrip("…"))
    return control
