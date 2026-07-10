import tkinter as tk
from tkinter import messagebox
import cv2
import json
from PIL import Image, ImageTk
import threading
import time
import os

# ---------------------------------------------------------
# RTSP / FFMPEG SETTINGS
# ---------------------------------------------------------
os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = (
    "rtsp_transport;tcp|fflags;nobuffer|flags;low_delay|framedrop;1"
)

cv2.setNumThreads(1)

RENDER_FPS = 30
RENDER_INTERVAL_MS = int(1000 / RENDER_FPS)
MAX_DECODE_WIDTH = 960  # downscale before cvtColor/display work happens


# ---------------------------------------------------------
# PER-STREAM CAPTURE THREAD
# ---------------------------------------------------------
class StreamWorker(threading.Thread):
    """
    Owns exactly one RTSP connection. Runs its own tight read loop so
    slow/dead cameras never block other cameras. Always keeps only the
    latest decoded frame (already downscaled + color-converted) behind
    a lock. Reconnects with backoff on failure without touching Tk.
    """

    def __init__(self, url, max_width=MAX_DECODE_WIDTH):
        super().__init__(daemon=True)
        self.url = url
        self.max_width = max_width
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._latest_frame = None  # RGB numpy array, ready to hand to PIL
        self.connected = False

    def _build_capture(self):
        # Prefer a GStreamer pipeline with drop=true so stale frames are
        # discarded at the source instead of piling up in a buffer.
        # Silently falls back to the ffmpeg backend if this OpenCV build
        # wasn't compiled with GStreamer support.
        gst = (
            f"rtspsrc location={self.url} latency=0 protocols=tcp ! "
            "rtph264depay ! h264parse ! avdec_h264 ! videoconvert ! "
            "video/x-raw,format=BGR ! appsink drop=true max-buffers=1 sync=false"
        )
        cap = cv2.VideoCapture(gst, cv2.CAP_GSTREAMER)
        if cap.isOpened():
            return cap
        cap.release()
        return cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)

    def run(self):
        backoff = 1
        while not self._stop_event.is_set():
            cap = self._build_capture()
            if not cap.isOpened():
                self.connected = False
                cap.release()
                time.sleep(backoff)
                backoff = min(backoff * 2, 10)
                continue

            self.connected = True
            backoff = 1

            while not self._stop_event.is_set():
                ret, frame = cap.read()
                if not ret:
                    break  # drop out, reconnect below

                h, w = frame.shape[:2]
                if w > self.max_width:
                    scale = self.max_width / w
                    frame = cv2.resize(
                        frame,
                        (self.max_width, int(h * scale)),
                        interpolation=cv2.INTER_LINEAR,
                    )
                # Downscale BEFORE color conversion so cvtColor touches
                # far fewer xels than converting at native resolution.
                frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)

                with self._lock:
                    self._latest_frame = frame

            cap.release()
            self.connected = False
            if not self._stop_event.is_set():
                time.sleep(backoff)

    def get_frame(self):
        with self._lock:
            return self._latest_frame

    def stop(self):
        self._stop_event.set()


class RTSPViewer:
    # ---------------------------------------------------------
    # INITIALIZATION
    # ---------------------------------------------------------
    def __init__(self, root):
        self.root = root
        self.root.title("rtsp-viewer")
        self.root.geometry("1200x800")

        # ---------------- Application State ----------------
        self.is_running = True

        self.grid_mode = 1
        self.selected_slot = 0
        self.slot_map = {}
        self.slot_labels = []
        self.hotkey_map = {}

        # url -> StreamWorker, shared across slots if the same camera
        # is assigned to more than one slot (no duplicate decoding)
        self.workers = {}

        self.maintain_aspect = False
        self.fullscreen = False
        self.sidebar_visible = True

        self.fullscreen_text = "rtsp-viewer"

        self.feeds = self.load_config()
        self.setup_ui()

        # ---------------- Global Key Bindings ----------------
        self.root.bind_all("<Key>", self.universal_key_handler)
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)

        # ---------------- Main-thread render loop ----------------
        # All Tk/PhotoImage work happens here and ONLY here.
        self.root.after(RENDER_INTERVAL_MS, self.render_tick)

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

        self.canvas.bind(
            "<Configure>",
            lambda e: self.canvas.itemconfig(self.canvas_window, width=e.width)
        )

        self.scrollable_frame.bind(
            "<Configure>",
            lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all"))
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

        self.grid_mode = mode
        self.selected_slot = 0
        self.slot_map = {}
        self.slot_labels = []

        for w in self.video_area.winfo_children():
            w.destroy()

        self.sync_workers()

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

        self.update_highlight()

    def select_slot(self, index):
        self.selected_slot = index
        self.update_highlight()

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
            if url not in self.workers:
                w = StreamWorker(url)
                w.start()
                self.workers[url] = w

        for url in list(self.workers.keys()):
            if url not in needed:
                self.workers[url].stop()
                del self.workers[url]

    # ---------------------------------------------------------
    # MAIN-THREAD RENDER LOOP
    # (only place that touches winfo_*/PhotoImage/label.config)
    # ---------------------------------------------------------
    def render_tick(self):
        if not self.is_running:
            return

        for idx, url in self.slot_map.items():
            if not url or idx >= len(self.slot_labels):
                continue

            worker = self.workers.get(url)
            if worker is None:
                continue

            frame = worker.get_frame()
            if frame is None:
                continue

            lbl = self.slot_labels[idx]
            w = lbl.winfo_width()
            h = lbl.winfo_height()
            if w < 10 or h < 10:
                continue

            img = Image.fromarray(frame)

            if self.maintain_aspect:
                img = self.letterbox(img, w, h)
            else:
                img = img.resize((w, h), Image.Resampling.BILINEAR)

            tk_img = ImageTk.PhotoImage(img)
            lbl.config(image=tk_img)
            lbl.image = tk_img  # keep a reference alive

        self.root.after(RENDER_INTERVAL_MS, self.render_tick)

    # ---------------------------------------------------------
    # LETTERBOX RESIZE (PRESERVE ASPECT RATIO)
    # ---------------------------------------------------------
    def letterbox(self, img, tw, th):
        sw, sh = img.size
        ratio = min(tw / sw, th / sh)
        nw = int(sw * ratio)
        nh = int(sh * ratio)

        img = img.resize((nw, nh), Image.Resampling.BILINEAR)

        background = Image.new("RGB", (tw, th), (0, 0, 0))
        background.paste(img, ((tw - nw) // 2, (th - nh) // 2))
        return background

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
        self.fullscreen = not self.fullscreen
        self.root.attributes("-fullscreen", self.fullscreen)

        if self.fullscreen:
            self.fullscreen_bar.pack(side="top", fill="x", before=self.video_area)
        else:
            self.fullscreen_bar.pack_forget()

    def exit_fullscreen(self):
        if self.fullscreen:
            self.toggle_fullscreen()

    # ---------------------------------------------------------
    # CONFIG LOADING
    # ---------------------------------------------------------
    def load_config(self):
        try:
            with open("config.json", "r") as f:
                data = json.load(f)
                self.fullscreen_text = data.get("fullscreen_text", "rtsp-viewer")
                return data.get("feeds", [])
        except Exception:
            self.fullscreen_text = "rtsp-viewer"
            return []

    # ---------------------------------------------------------
    # CLEAN SHUTDOWN
    # ---------------------------------------------------------
    def on_closing(self):
        self.is_running = False
        for w in self.workers.values():
            w.stop()
        for w in self.workers.values():
            w.join(timeout=1)
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = RTSPViewer(root)
    root.mainloop()
