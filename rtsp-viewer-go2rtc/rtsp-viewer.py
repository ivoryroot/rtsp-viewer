#!/usr/bin/env python3
"""Standalone Tk viewer backed by go2rtc's in-process RTSP/RTP pipeline."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import tkinter as tk


PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from rtsp_viewer_common import ConfigError, load_config, safe_url  # noqa: E402

try:
    import vlc
except (ImportError, OSError):
    vlc = None


APP_DIR = Path(__file__).resolve().parent
DEFAULT_BRIDGE = APP_DIR / "bin" / "rtsp-bridge"
SIDEBAR_WIDTH = 230
SIDEBAR_COLLAPSED = 18


def attach_video(player, window_id: int, windowing_system: str) -> None:
    if sys.platform.startswith("win"):
        player.set_hwnd(window_id)
    elif sys.platform == "darwin":
        player.set_nsobject(window_id)
    elif windowing_system == "x11":
        player.set_xwindow(window_id)
    else:
        raise RuntimeError(
            "Native video embedding requires X11/XWayland on Linux; "
            "run Tk through XWayland or use a native X11 session."
        )


class LocalPipeline:
    """Own one go2rtc bridge process and one native VLC video output."""

    def __init__(self, instance, player, bridge: Path, settings, status_callback):
        self.instance = instance
        self.player = player
        self.bridge = bridge
        self.settings = settings
        self.status_callback = status_callback
        self.process = None
        self.media = None
        self.pipe = None
        self.generation = 0

    def play(self, url: str) -> None:
        self.stop()
        if not self.bridge.is_file():
            raise RuntimeError(f"Bridge binary not found: {self.bridge}; run ./build.sh")
        self.generation += 1
        generation = self.generation
        args = [
            str(self.bridge),
            "--transport",
            self.settings["rtsp_transport"],
            "--max-backoff",
            f"{self.settings['reconnect_max_seconds']}s",
            "--url-stdin",
        ]
        self.process = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            bufsize=0,
        )
        if self.process.stdin is None:
            self.stop()
            raise RuntimeError("Could not open bridge input")
        try:
            self.process.stdin.write(url.encode("utf-8") + b"\n")
            self.process.stdin.close()
        except (BrokenPipeError, OSError) as exc:
            self.stop()
            raise RuntimeError("Could not send the camera URL to the bridge") from exc
        self.pipe = self.process.stdout
        if self.pipe is None:
            self.stop()
            raise RuntimeError("Could not open bridge output")
        try:
            media = self.instance.media_new_fd(self.pipe.fileno())
        except AttributeError as exc:
            self.stop()
            raise RuntimeError("Installed libVLC does not support local fd media") from exc
        media.add_option(":demux=ts")
        media.add_option(":live-caching=0")
        media.add_option(
            f":network-caching={self.settings['vlc_network_caching_ms']}"
        )
        if self.settings["vlc_disable_audio"]:
            media.add_option(":no-audio")
        self.media = media
        self.player.set_media(media)
        self.player.play()
        self.status_callback("Connecting…")
        threading.Thread(
            target=self._watch_stderr,
            args=(self.process, generation),
            daemon=True,
        ).start()

    def _watch_stderr(self, process, generation: int) -> None:
        last_message = ""
        if process.stderr is not None:
            for raw in iter(process.stderr.readline, b""):
                last_message = raw.decode("utf-8", "replace").strip()
                if "reconnecting" in last_message.lower():
                    self.status_callback("Reconnecting…", generation)
        code = process.wait()
        if generation == self.generation and code != 0:
            detail = last_message.rsplit(": ", 1)[-1] if last_message else f"exit {code}"
            self.status_callback(f"Bridge stopped: {detail}", generation)

    def stop(self) -> None:
        self.generation += 1
        self.player.stop()
        if self.media is not None:
            self.media.release()
            self.media = None
        if self.pipe is not None:
            self.pipe.close()
            self.pipe = None
        process, self.process = self.process, None
        if process is None:
            return
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=2)
            except ProcessLookupError:
                pass
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=2)
        if process.stderr is not None:
            process.stderr.close()


class VideoSlot:
    def __init__(self, app, index: int, row: int, column: int):
        self.app = app
        self.index = index
        self.url = None
        self.name = None
        self.frame = tk.Frame(
            app.video_area,
            bg="#101010",
            highlightthickness=1,
            highlightbackground="#222222",
        )
        self.frame.grid(row=row, column=column, sticky="nsew", padx=1, pady=1)
        self.surface = tk.Frame(self.frame, bg="black")
        self.surface.pack(expand=True, fill="both")
        self.status = tk.Label(
            self.surface,
            text="Select a camera",
            bg="black",
            fg="#888888",
            font="TkDefaultFont 10",
        )
        self.status.place(relx=0.5, rely=0.5, anchor="center")
        for widget in (self.frame, self.surface, self.status):
            widget.bind("<Button-1>", lambda _event, i=index: app.select_slot(i))

        app.root.update_idletasks()
        self.player = app.vlc_instance.media_player_new()
        attach_video(
            self.player,
            self.surface.winfo_id(),
            app.windowing_system,
        )
        self.pipeline = LocalPipeline(
            app.vlc_instance,
            self.player,
            app.bridge,
            app.settings,
            self.set_status,
        )

    def set_status(self, text: str, generation: int | None = None) -> None:
        def update():
            if generation is not None and generation != self.pipeline.generation:
                return
            if self.status.winfo_exists():
                self.status.config(text=text)
                self.status.place(relx=0.5, rely=0.5, anchor="center")
                self.status.lift()

        try:
            self.app.root.after(0, update)
        except RuntimeError:
            pass

    def play(self, name: str, url: str) -> None:
        self.url, self.name = url, name
        self.set_status(f"Connecting to {name}…")
        self.pipeline.play(url)
        self.app.root.after(1500, self._hide_status_if_running)

    def _hide_status_if_running(self) -> None:
        if self.url and self.pipeline.process and self.pipeline.process.poll() is None:
            self.status.place_forget()

    def close(self) -> None:
        self.pipeline.stop()
        self.player.release()


class RTSPViewer:
    def __init__(self, root, config, bridge: Path):
        if vlc is None:
            raise RuntimeError("python-vlc or the native libVLC runtime is unavailable")
        self.root = root
        self.bridge = bridge.resolve()
        self.settings = config["settings"]
        self.feeds = config["feeds"]
        self.fullscreen_text = config["fullscreen_text"]
        self.fullscreen = False
        self.sidebar_visible = True
        self.grid_mode = 1
        self.selected_slot = 0
        self.assignments = {}
        self.slots = []
        self.hotkeys = {feed["hotkey"]: feed for feed in self.feeds if feed["hotkey"]}

        root.title("rtsp-viewer-go2rtc")
        root.geometry(f"{min(1200, root.winfo_screenwidth())}x{min(800, root.winfo_screenheight())}")
        root.minsize(640, 400)
        self.windowing_system = str(root.tk.call("tk", "windowingsystem"))
        options = (
            "--no-video-title-show",
            "--drop-late-frames",
            "--skip-frames",
            "--quiet",
        )
        self.vlc_instance = vlc.Instance(*options)
        if self.vlc_instance is None:
            raise RuntimeError("libVLC could not initialize")
        self._setup_ui()
        self._build_sidebar()
        self.set_grid_mode(1)
        self.set_fullscreen(self.settings["fullscreen"])
        root.bind_all("<Key>", self._on_key)
        root.protocol("WM_DELETE_WINDOW", self.close)
        if self.settings["auto_start"] and self.feeds:
            self.assign_feed(self.feeds[0])

    def _setup_ui(self) -> None:
        self.sidebar = tk.Frame(self.root, width=SIDEBAR_WIDTH, bg="#1f1f1f")
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)
        self.toggle = tk.Label(
            self.sidebar, text="◀", bg="#1f1f1f", fg="#888", cursor="hand2"
        )
        self.toggle.pack(anchor="ne", padx=5, pady=5)
        self.toggle.bind("<Button-1>", lambda _event: self.toggle_sidebar())
        self.canvas = tk.Canvas(self.sidebar, bg="#1f1f1f", highlightthickness=0)
        self.scrollbar = tk.Scrollbar(self.sidebar, command=self.canvas.yview)
        self.feed_frame = tk.Frame(self.canvas, bg="#1f1f1f")
        self.canvas_window = self.canvas.create_window((0, 0), window=self.feed_frame, anchor="nw")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.bind("<Configure>", self._resize_sidebar)
        self.feed_frame.bind("<Configure>", lambda _event: self._update_scrollregion())
        self.canvas.bind_all("<MouseWheel>", self._mousewheel)
        self.canvas.bind_all("<Button-4>", self._mousewheel)
        self.canvas.bind_all("<Button-5>", self._mousewheel)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")

        self.main = tk.Frame(self.root, bg="black")
        self.main.pack(side="right", expand=True, fill="both")
        self.banner = tk.Frame(self.main, bg="black", height=32)
        tk.Label(
            self.banner,
            text=self.fullscreen_text,
            bg="black",
            fg="white",
            font="TkDefaultFont 12 bold",
        ).pack(expand=True, fill="both")
        controls = tk.Frame(self.main, bg="#151515", height=35)
        controls.pack(side="bottom", fill="x")
        for label, count in (("1x1", 1), ("2x2", 4)):
            tk.Button(
                controls,
                text=label,
                command=lambda value=count: self.set_grid_mode(value),
                bg="#2a2a2a",
                fg="white",
                activebackground="#3498db",
                relief="flat",
                padx=12,
            ).pack(side="left", padx=4, pady=4)
        self.video_area = tk.Frame(self.main, bg="black")
        self.video_area.pack(expand=True, fill="both")

    def _build_sidebar(self) -> None:
        for feed in self.feeds:
            suffix = f"   {feed['hotkey']}" if feed["hotkey"] else ""
            row = tk.Label(
                self.feed_frame,
                text=feed["name"] + suffix,
                bg="#2a2a2a",
                fg="white",
                anchor="w",
                padx=8,
                pady=6,
                cursor="hand2",
            )
            row.pack(fill="x", padx=6, pady=2)
            row.bind("<Button-1>", lambda _event, item=feed: self.assign_feed(item))

    def set_grid_mode(self, mode: int) -> None:
        previous = dict(self.assignments)
        for slot in self.slots:
            slot.close()
            slot.frame.destroy()
        self.slots.clear()
        self.grid_mode = mode
        self.selected_slot = 0
        self.assignments = {index: value for index, value in previous.items() if index < mode}
        for index in range(2):
            self.video_area.grid_rowconfigure(index, weight=0, uniform="")
            self.video_area.grid_columnconfigure(index, weight=0, uniform="")
        side = 1 if mode == 1 else 2
        for index in range(side):
            self.video_area.grid_rowconfigure(index, weight=1, uniform="video")
            self.video_area.grid_columnconfigure(index, weight=1, uniform="video")
        for index in range(mode):
            self.slots.append(VideoSlot(self, index, index // side, index % side))
        self._update_highlight()
        for index, feed in self.assignments.items():
            try:
                self.slots[index].play(feed["name"], feed["url"])
            except (OSError, RuntimeError) as exc:
                self.slots[index].set_status(str(exc))

    def select_slot(self, index: int) -> None:
        self.selected_slot = index
        self._update_highlight()

    def _update_highlight(self) -> None:
        for slot in self.slots:
            selected = slot.index == self.selected_slot
            slot.frame.configure(
                highlightbackground="#3498db" if selected else "#222222",
                highlightthickness=2 if selected else 1,
            )

    def assign_feed(self, feed: dict) -> None:
        index = self.selected_slot
        self.assignments[index] = feed
        print(f"Slot {index + 1}: {feed['name']} ({safe_url(feed['url'])})")
        try:
            self.slots[index].play(feed["name"], feed["url"])
        except (OSError, RuntimeError) as exc:
            self.slots[index].set_status(str(exc))
        self.selected_slot = (index + 1) % self.grid_mode
        self._update_highlight()

    def toggle_sidebar(self) -> None:
        if self.sidebar_visible:
            self.sidebar.configure(width=SIDEBAR_COLLAPSED)
            self.canvas.pack_forget()
            self.scrollbar.pack_forget()
            self.toggle.configure(text="▶")
        else:
            self.sidebar.configure(width=SIDEBAR_WIDTH)
            self.canvas.pack(side="left", fill="both", expand=True)
            self.scrollbar.pack(side="right", fill="y")
            self.toggle.configure(text="◀")
        self.sidebar_visible = not self.sidebar_visible

    def _resize_sidebar(self, event) -> None:
        self.canvas.itemconfigure(self.canvas_window, width=event.width)
        self._update_scrollregion()

    def _update_scrollregion(self) -> None:
        bbox = self.canvas.bbox("all")
        if bbox:
            self.canvas.configure(scrollregion=bbox)

    def _mousewheel(self, event) -> None:
        if not self.sidebar_visible:
            return
        if getattr(event, "num", None) == 4:
            amount = -1
        elif getattr(event, "num", None) == 5:
            amount = 1
        else:
            amount = int(-event.delta / 120)
        self.canvas.yview_scroll(amount, "units")

    def _on_key(self, event) -> None:
        if event.keysym in {"f", "F"}:
            self.set_fullscreen(not self.fullscreen)
        elif event.keysym == "Escape" and self.fullscreen:
            self.set_fullscreen(False)
        elif event.keysym in self.hotkeys:
            self.assign_feed(self.hotkeys[event.keysym])

    def set_fullscreen(self, enabled: bool) -> None:
        self.fullscreen = enabled
        self.root.attributes("-fullscreen", enabled)
        if enabled:
            self.banner.pack(side="top", fill="x", before=self.video_area)
        else:
            self.banner.pack_forget()

    def close(self) -> None:
        for slot in self.slots:
            slot.close()
        self.vlc_instance.release()
        self.root.destroy()


def parse_args():
    parser = argparse.ArgumentParser(
        description="Standalone RTSP viewer using go2rtc media processing."
    )
    parser.add_argument("--config", metavar="PATH")
    parser.add_argument(
        "--bridge",
        type=Path,
        default=Path(os.environ.get("RTSP_VIEWER_BRIDGE", DEFAULT_BRIDGE)),
        help="path to the compiled rtsp-bridge binary",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        config_path, config = load_config(args.config)
        print(f"Using configuration: {config_path}")
        root = tk.Tk()
        RTSPViewer(root, config, args.bridge)
        root.mainloop()
        return 0
    except (ConfigError, RuntimeError, tk.TclError) as exc:
        print(f"rtsp-viewer: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
