#!/usr/bin/env python3

import argparse
import os
from pathlib import Path
import sys
import threading
import tkinter as tk

import cv2
import numpy as np
from PIL import Image, ImageTk


PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from rtsp_viewer_common import ConfigError, load_config  # noqa: E402

# ---------------------------------------------------------
# RTSP / FFMPEG SETTINGS
# ---------------------------------------------------------
# Don't let OpenCV spin up its own internal thread pool per operation.
# We already parallelize at the stream level (one Python thread per
# camera), so leaving this at default causes N cameras x M internal
# cv2 threads to fight over 4 cores on a Pi. 1 keeps each cv2 call
# single-threaded and lets our thread-per-camera model own the cores.
cv2.setNumThreads(1)

# ---------------------------------------------------------
# PER-STREAM CAPTURE THREAD
# ---------------------------------------------------------
class StreamWorker(threading.Thread):
    """
    Owns exactly one RTSP connection. Runs its own tight read loop so
    slow/dead cameras never block other cameras. Always keeps only the
    latest decoded BGR frame behind a lock. Reconnects with backoff on
    failure without touching Tk.
    """

    def __init__(self, url):
        super().__init__(daemon=True)
        self.url = url
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._latest_frame = None  # native BGR; display work stays off this loop
        self._frame_id = 0
        self.connected = False

    def _build_capture(self):
        # FFmpeg is codec-agnostic and is present in pip OpenCV builds on all
        # supported architectures. Constructor timeouts prevent dead cameras
        # from leaving decoder threads blocked indefinitely.
        params = []
        for prop_name, value in (
            ("CAP_PROP_OPEN_TIMEOUT_MSEC", 5_000),
            ("CAP_PROP_READ_TIMEOUT_MSEC", 5_000),
        ):
            prop = getattr(cv2, prop_name, None)
            if prop is not None:
                params.extend((prop, value))

        try:
            cap = (
                cv2.VideoCapture(self.url, cv2.CAP_FFMPEG, params)
                if params
                else cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
            )
        except (cv2.error, TypeError):
            # Compatibility with older distro OpenCV Python bindings that do
            # not provide the constructor's params overload.
            cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
        if not cap.isOpened() and params:
            cap.release()
            # Older distro OpenCV builds expose the constants but reject them
            # as constructor parameters.
            cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
        # Not every backend honours this, but when supported it prevents old
        # frames accumulating between the network and decoder.
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        return cap

    def run(self):
        backoff = 1
        while not self._stop_event.is_set():
            cap = self._build_capture()
            if not cap.isOpened():
                self.connected = False
                cap.release()
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2, 10)
                continue

            self.connected = True
            frames_read = 0

            while not self._stop_event.is_set():
                ret, frame = cap.read()
                if not ret:
                    break  # drop out, reconnect below

                # cap.read() returns a new array, so replacing this reference is
                # safe while the UI still renders the preceding frame.
                with self._lock:
                    self._latest_frame = frame
                    self._frame_id += 1
                frames_read += 1

            cap.release()
            self.connected = False
            if not self._stop_event.is_set():
                self._stop_event.wait(backoff)
                # Only reset after a connection proved stable. This avoids a
                # one-second reconnect storm when SETUP succeeds but reads fail.
                backoff = 1 if frames_read >= 30 else min(backoff * 2, 10)

    def get_frame(self):
        with self._lock:
            return self._frame_id, self._latest_frame

    def stop(self):
        self._stop_event.set()


class RTSPViewer:
    # ---------------------------------------------------------
    # INITIALIZATION
    # ---------------------------------------------------------
    def __init__(self, root, config):
        self.root = root
        self.root.title("rtsp-viewer-ffmpeg")
        screen_w = root.winfo_screenwidth()
        screen_h = root.winfo_screenheight()
        self.root.geometry(f"{min(1200, screen_w)}x{min(800, screen_h)}")
        self.root.minsize(640, 400)

        # ---------------- Application State ----------------
        self.is_running = True

        self.grid_mode = 1
        self.selected_slot = 0
        self.slot_map = {}
        self.slot_labels = []
        self.slot_sizes = []
        self.hotkey_map = {}

        # url -> StreamWorker, shared across slots if the same camera
        # is assigned to more than one slot (no duplicate decoding)
        self.workers = {}
        self.rendered_frame_ids = {}

        self.maintain_aspect = False
        self.fullscreen = False
        self.sidebar_visible = True

        self.fullscreen_text = config["fullscreen_text"]
        self.settings = config["settings"]
        self.feeds = config["feeds"]
        self.render_interval_ms = max(1, round(1000 / self.settings["render_fps"]))
        self._retiring_workers = {}

        if "OPENCV_FFMPEG_CAPTURE_OPTIONS" not in os.environ:
            options = ["fflags;nobuffer", "flags;low_delay"]
            if self.settings["rtsp_transport"] in {"tcp", "udp"}:
                options.insert(0, f"rtsp_transport;{self.settings['rtsp_transport']}")
            os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "|".join(options)

        self.setup_ui()
        self.set_fullscreen(self.settings["fullscreen"])

        # ---------------- Global Key Bindings ----------------
        self.root.bind_all("<Key>", self.universal_key_handler)
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)

        # ---------------- Main-thread render loop ----------------
        # All Tk/PhotoImage work happens here and ONLY here.
        self.root.after(self.render_interval_ms, self.render_tick)

        if self.settings["auto_start"] and self.feeds:
            self.assign_stream_to_slot(self.feeds[0]["url"])

    # ---------------------------------------------------------
    # UI SETUP
    # ---------------------------------------------------------
    def setup_ui(self):

        # ---------- Sidebar ----------
        self.sidebar_container = tk.Frame(self.root, width=230, bg="#1f1f1f")
        self.sidebar_container.pack(side="left", fill="y")
        self.sidebar_container.pack_propagate(False)

        self.toggle_btn = tk.Label(
            self.sidebar_container,
            text="◀",
            bg="#1f1f1f",
            fg="#888",
            cursor="hand2"
        )
        self.toggle_btn.pack(anchor="ne", padx=5, pady=5)
        self.toggle_btn.bind("<Button-1>", lambda e: self.toggle_sidebar())

        self.canvas = tk.Canvas(self.sidebar_container, bg="#1f1f1f", highlightthickness=0)
        self.scrollbar = tk.Scrollbar(self.sidebar_container, orient="vertical", command=self.canvas.yview)
        self.scrollable_frame = tk.Frame(self.canvas, bg="#1f1f1f")

        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)
        self.canvas.bind_all("<Button-4>", self._on_mousewheel_linux)
        self.canvas.bind_all("<Button-5>", self._on_mousewheel_linux)

        self.canvas.bind("<Configure>", self._resize_sidebar)

        self.scrollable_frame.bind(
            "<Configure>",
            lambda _event: self._update_sidebar_scrollregion()
        )

        self.canvas_window = self.canvas.create_window(
            (0, 0), window=self.scrollable_frame, anchor="nw"
        )
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")

        # ---------- Main Video Area ----------
        self.main_content = tk.Frame(self.root, bg="black")
        self.main_content.pack(side="right", expand=True, fill="both")

        # ---------- Fullscreen Top Banner ----------
        self.fullscreen_bar = tk.Frame(self.main_content, bg="#000000", height=32)
        self.fullscreen_label = tk.Label(
            self.fullscreen_bar,
            text=self.fullscreen_text,
            bg="#000000",
            fg="white",
            font=("Arial", 12, "bold"),
            anchor="center"
        )
        self.fullscreen_label.pack(expand=True, fill="both")

        # ---------- Layout selector ----------
        self.control_bar = tk.Frame(self.main_content, bg="#151515", height=35)
        self.control_bar.pack(side="bottom", fill="x")

        layouts = [("1x1", 1), ("2x2", 4)]
        for text, val in layouts:
            tk.Button(
                self.control_bar,
                text=text,
                command=lambda v=val: self.set_grid_mode(v),
                bg="#2a2a2a",
                fg="white",
                relief="flat",
                padx=12
            ).pack(side="left", padx=4, pady=4)

        self.video_area = tk.Frame(self.main_content, bg="black")
        self.video_area.pack(expand=True, fill="both")

        # ---------- Stream List ----------
        for feed in self.feeds:
            url = feed.get("url", "")
            name = feed.get("name", "Unknown")
            hk = feed.get("hotkey")

            if hk:
                self.hotkey_map[str(hk)] = url

            row = tk.Label(
                self.scrollable_frame,
                text=name,
                bg="#2a2a2a",
                fg="white",
                anchor="w",
                padx=8,
                pady=6,
                cursor="hand2"
            )
            row.pack(fill="x", padx=6, pady=2)
            row.bind("<Button-1>", lambda e, u=url: self.assign_stream_to_slot(u))

        self.set_grid_mode(1)

    # ---------------------------------------------------------
    # SIDEBAR CONTROL
    # ---------------------------------------------------------
    def _resize_sidebar(self, event):
        self.canvas.itemconfig(self.canvas_window, width=event.width)
        self._update_sidebar_scrollregion()

    def _update_sidebar_scrollregion(self):
        """Keep short feed lists pinned to the top of the sidebar."""
        bbox = self.canvas.bbox("all")
        if bbox is None:
            return
        width = max(bbox[2], self.canvas.winfo_width())
        height = max(bbox[3], self.canvas.winfo_height())
        self.canvas.configure(scrollregion=(0, 0, width, height))

    def toggle_sidebar(self):
        if self.sidebar_visible:
            self.sidebar_container.config(width=18)
            self.canvas.pack_forget()
            self.scrollbar.pack_forget()
            self.toggle_btn.config(text="▶")
            self.sidebar_visible = False
        else:
            self.sidebar_container.config(width=230)
            self.canvas.pack(side="left", fill="both", expand=True)
            self.scrollbar.pack(side="right", fill="y")
            self.toggle_btn.config(text="◀")
            self.sidebar_visible = True

    def _on_mousewheel(self, event):
        if self.sidebar_visible:
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _on_mousewheel_linux(self, event):
        if self.sidebar_visible:
            if event.num == 4:
                self.canvas.yview_scroll(-1, "units")
            elif event.num == 5:
                self.canvas.yview_scroll(1, "units")

    # ---------------------------------------------------------
    # GRID MANAGEMENT
    # ---------------------------------------------------------
    def set_grid_mode(self, mode):
        previous_slots = self.slot_map
        self.grid_mode = mode
        self.selected_slot = 0
        self.slot_map = {
            index: url for index, url in previous_slots.items() if index < mode
        }
        self.slot_labels = []
        self.slot_sizes = [(1, 1)] * mode
        self.rendered_frame_ids.clear()

        for w in self.video_area.winfo_children():
            w.destroy()

        self.sync_workers()

        # Tk retains row/column weights after their widgets are destroyed.
        old_cols, old_rows = self.video_area.grid_size()
        for row in range(max(old_rows, 2)):
            self.video_area.grid_rowconfigure(row, weight=0, uniform="")
        for col in range(max(old_cols, 2)):
            self.video_area.grid_columnconfigure(col, weight=0, uniform="")

        rows = int(mode ** 0.5)
        cols = rows if rows * rows == mode else rows + 1

        for r in range(rows):
            self.video_area.grid_rowconfigure(r, weight=1, uniform="video")
        for c in range(cols):
            self.video_area.grid_columnconfigure(c, weight=1, uniform="video")

        for i in range(mode):
            frame = tk.Frame(
                self.video_area,
                bg="#101010",
                highlightthickness=1,
                highlightbackground="#222"
            )
            frame.grid(row=i // cols, column=i % cols, sticky="nsew", padx=1, pady=1)

            label = tk.Label(frame, bg="black")
            label.pack(expand=True, fill="both")

            self.slot_labels.append(label)

            frame.bind("<Button-1>", lambda e, idx=i: self.select_slot(idx))
            label.bind("<Button-1>", lambda e, idx=i: self.select_slot(idx))
            label.bind(
                "<Configure>",
                lambda event, idx=i: self.update_slot_size(
                    idx, event.width, event.height
                ),
            )

        self.update_highlight()

    def select_slot(self, index):
        self.selected_slot = index
        self.update_highlight()

    def update_slot_size(self, index, width, height):
        self.slot_sizes[index] = (width, height)

    def update_highlight(self):
        for i, lbl in enumerate(self.slot_labels):
            lbl.master.config(
                highlightbackground="#3498db" if i == self.selected_slot else "#222",
                highlightthickness=2 if i == self.selected_slot else 1
            )

    def assign_stream_to_slot(self, url):
        self.slot_map[self.selected_slot] = url
        self.sync_workers()
        self.selected_slot = (self.selected_slot + 1) % self.grid_mode
        self.update_highlight()

    # ---------------------------------------------------------
    # WORKER LIFECYCLE (one thread per unique camera URL)
    # ---------------------------------------------------------
    def sync_workers(self):
        needed = {u for u in self.slot_map.values() if u}

        for url in needed:
            if url not in self.workers and url not in self._retiring_workers:
                w = StreamWorker(url)
                w.start()
                self.workers[url] = w

        for url in list(self.workers.keys()):
            if url not in needed:
                worker = self.workers.pop(url)
                worker.stop()
                self._retiring_workers[url] = worker

    def reap_workers(self):
        """Remove stopped workers without ever blocking the Tk event loop."""
        retired = False
        for url, worker in list(self._retiring_workers.items()):
            if not worker.is_alive():
                worker.join(timeout=0)
                del self._retiring_workers[url]
                retired = True
        if retired:
            self.sync_workers()

    # ---------------------------------------------------------
    # MAIN-THREAD RENDER LOOP
    # (only place that touches winfo_*/PhotoImage/label.config)
    # ---------------------------------------------------------
    def render_tick(self):
        if not self.is_running:
            return

        self.reap_workers()

        if not self.root.winfo_viewable():
            self.root.after(self.render_interval_ms, self.render_tick)
            return

        # Reuse conversion results if one camera is shown in equally-sized
        # slots. More importantly, never upload an unchanged frame to Tk.
        tick_cache = {}
        for idx, url in self.slot_map.items():
            if not url or idx >= len(self.slot_labels):
                continue

            worker = self.workers.get(url)
            if worker is None:
                continue

            frame_id, frame = worker.get_frame()
            if frame is None:
                continue

            lbl = self.slot_labels[idx]
            w, h = self.slot_sizes[idx]
            if w < 10 or h < 10:
                continue

            render_key = (url, w, h, self.maintain_aspect)
            if self.rendered_frame_ids.get(idx) == (frame_id, render_key):
                continue

            tk_img = tick_cache.get((frame_id, render_key))
            if tk_img is None:
                display = self.prepare_frame(frame, w, h)
                tk_img = ImageTk.PhotoImage(Image.fromarray(display))
                tick_cache[(frame_id, render_key)] = tk_img
            lbl.config(image=tk_img)
            lbl.image = tk_img  # keep a reference alive
            self.rendered_frame_ids[idx] = (frame_id, render_key)

        self.root.after(self.render_interval_ms, self.render_tick)

    # ---------------------------------------------------------
    # LETTERBOX RESIZE (PRESERVE ASPECT RATIO)
    # ---------------------------------------------------------
    def prepare_frame(self, frame, tw, th):
        """Resize in optimized OpenCV code, then convert only output pixels."""
        sh, sw = frame.shape[:2]
        # INTER_LINEAR is substantially cheaper than INTER_AREA on ARM and is
        # visually adequate for live surveillance video.
        interpolation = cv2.INTER_LINEAR

        if not self.maintain_aspect:
            resized = cv2.resize(frame, (tw, th), interpolation=interpolation)
            return cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)

        ratio = min(tw / sw, th / sh)
        nw = max(1, int(sw * ratio))
        nh = max(1, int(sh * ratio))
        resized = cv2.resize(frame, (nw, nh), interpolation=interpolation)
        background = np.zeros((th, tw, 3), dtype=np.uint8)
        x, y = (tw - nw) // 2, (th - nh) // 2
        background[y:y + nh, x:x + nw] = resized
        return cv2.cvtColor(background, cv2.COLOR_BGR2RGB)

    def toggle_aspect_mode(self, e=None):
        self.maintain_aspect = not self.maintain_aspect

    # ---------------------------------------------------------
    # KEY HANDLING
    # ---------------------------------------------------------
    def universal_key_handler(self, event):
        key = event.keysym

        if key in ["f", "F"]:
            self.toggle_fullscreen()
        elif key in ["a", "A"]:
            self.toggle_aspect_mode()
        elif key == "Escape":
            self.exit_fullscreen()
        elif key in self.hotkey_map:
            self.assign_stream_to_slot(self.hotkey_map[key])

    # ---------------------------------------------------------
    # WINDOW CONTROL
    # ---------------------------------------------------------
    def toggle_fullscreen(self):
        self.set_fullscreen(not self.fullscreen)

    def set_fullscreen(self, enabled):
        self.fullscreen = enabled
        self.root.attributes("-fullscreen", enabled)

        if enabled:
            self.fullscreen_bar.pack(side="top", fill="x", before=self.video_area)
        else:
            self.fullscreen_bar.pack_forget()

    def exit_fullscreen(self):
        if self.fullscreen:
            self.toggle_fullscreen()

    # ---------------------------------------------------------
    # CLEAN SHUTDOWN
    # ---------------------------------------------------------
    def on_closing(self):
        self.is_running = False
        all_workers = [*self.workers.values(), *self._retiring_workers.values()]
        for w in all_workers:
            w.stop()
        for w in all_workers:
            w.join(timeout=1)
        self.root.destroy()


def parse_args():
    parser = argparse.ArgumentParser(
        description="Low-latency Tk RTSP viewer using OpenCV/FFmpeg."
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        help="configuration file (also supports RTSP_VIEWER_CONFIG)",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    try:
        config_path, app_config = load_config(args.config)
    except ConfigError as exc:
        raise SystemExit(f"Configuration error: {exc}") from exc
    print(f"Using configuration: {config_path}")
    root = tk.Tk()
    app = RTSPViewer(root, app_config)
    root.mainloop()
