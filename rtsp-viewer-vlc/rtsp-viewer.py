#!/usr/bin/env python3
"""Native-rendering VLC RTSP viewer with a portable external fallback."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import tkinter as tk


PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from rtsp_viewer_common import ConfigError, load_config  # noqa: E402

try:
    import vlc
except (ImportError, OSError):
    vlc = None


WINDOW_WIDTH = 1200
WINDOW_HEIGHT = 800
SIDEBAR_WIDTH = 230
SIDEBAR_COLLAPSED = 18


def snap_vlc_command() -> list[str] | None:
    """Find a VLC executable isolated from the host libVLC installation."""
    for path in (
        Path("/snap/bin/vlc"),
        Path("/var/lib/snapd/snap/bin/vlc"),
    ):
        if path.exists():
            return [str(path)]
    return None


def host_vlc_has_live555() -> bool | None:
    """Probe the host VLC 3 module list without architecture-specific paths."""
    candidates = [Path("/usr/bin/vlc"), Path("/usr/local/bin/vlc")]
    discovered = shutil.which("vlc") or shutil.which("cvlc")
    if discovered:
        candidates.append(Path(discovered))
    executable = next(
        (
            str(path)
            for path in candidates
            if path.exists()
            and "/snap/" not in str(path.resolve())
            and "/flatpak/" not in str(path.resolve())
        ),
        None,
    )
    if not executable:
        return None
    try:
        result = subprocess.run(
            [executable, "--intf=dummy", "--list"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return "live555" in result.stdout.lower()


def set_native_video_window(player, window_id: int, windowing_system: str) -> None:
    """Attach libVLC to Tk on Linux/X11, Windows, or macOS."""
    if sys.platform.startswith("win"):
        player.set_hwnd(window_id)
    elif sys.platform == "darwin":
        player.set_nsobject(window_id)
    elif windowing_system == "x11":
        player.set_xwindow(window_id)
    else:
        raise RuntimeError(
            "Embedded native VLC needs Tk running through X11/XWayland on Linux."
        )


class NativeVLCBackend:
    """In-process libVLC backend: one decoder and zero Python frame copies."""

    name = "native libVLC"

    def __init__(self, window_id, windowing_system, settings):
        if vlc is None:
            raise RuntimeError(
                "python-vlc is not installed. Install requirements-vlc.txt."
            )
        caching = settings["vlc_network_caching_ms"]
        options = (
            f"--network-caching={caching}",
            "--no-video-title-show",
            "--drop-late-frames",
            "--skip-frames",
        )
        self.instance = vlc.Instance(*options)
        if self.instance is None:
            raise RuntimeError(
                "libVLC could not initialize. Install a matching native VLC "
                "runtime and python-vlc package."
            )
        self.player = self.instance.media_player_new()
        set_native_video_window(self.player, window_id, windowing_system)
        self.settings = settings
        self.media = None

    def play(self, url):
        self.stop()
        media = self.instance.media_new(url)
        transport = self.settings["rtsp_transport"]
        if transport == "tcp":
            media.add_option(":rtsp-tcp")
        elif transport == "udp":
            media.add_option(":no-rtsp-tcp")
        if self.settings["vlc_disable_audio"]:
            media.add_option(":no-audio")
        media.add_option(
            f":network-caching={self.settings['vlc_network_caching_ms']}"
        )
        self.player.set_media(media)
        self.media = media
        self.player.play()

    def stop(self):
        self.player.stop()
        if self.media is not None:
            self.media.release()
            self.media = None

    def close(self):
        self.stop()
        self.player.release()
        self.instance.release()


class ExternalVLCBackend:
    """X11 fallback for Snap/custom VLC commands that Python cannot import."""

    name = "external VLC"

    def __init__(self, command, window_id, windowing_system, settings):
        if windowing_system != "x11":
            raise RuntimeError(
                "External VLC embedding requires Tk on X11/XWayland. Install "
                "native libVLC for other windowing systems."
            )
        self.command = command
        self.window_id = window_id
        self.settings = settings
        self.process = None

    def play(self, url):
        self.stop()
        args = [
            *self.command,
            "--intf=dummy",
            "--no-video-title-show",
            "--no-one-instance",
            "--play-and-exit",
            "--drop-late-frames",
            "--skip-frames",
            f"--network-caching={self.settings['vlc_network_caching_ms']}",
            f"--drawable-xid={self.window_id}",
        ]
        if self.settings["rtsp_transport"] == "tcp":
            args.append("--rtsp-tcp")
        if self.settings["vlc_disable_audio"]:
            args.append("--no-audio")
        args.append(url)
        self.process = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )

    @staticmethod
    def _reap(process):
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()

    def stop(self):
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        threading.Thread(target=self._reap, args=(process,), daemon=True).start()

    def close(self):
        self.stop()


def make_backend(mode, command, window_id, windowing_system, settings):
    """Select explicit backend first, then the best available native path."""
    external_command = command or snap_vlc_command()

    if mode == "auto" and command:
        mode = "external"

    if mode == "external":
        if not external_command:
            raise RuntimeError(
                "No external VLC command found. Use --vlc-command PATH."
            )
        return ExternalVLCBackend(
            external_command, window_id, windowing_system, settings
        )

    if mode == "native":
        return NativeVLCBackend(window_id, windowing_system, settings)

    native_capability = host_vlc_has_live555()
    if vlc is not None and native_capability is True:
        try:
            return NativeVLCBackend(window_id, windowing_system, settings)
        except RuntimeError:
            if not external_command:
                raise

    if external_command:
        return ExternalVLCBackend(
            external_command, window_id, windowing_system, settings
        )

    # VLC 4 or downstream builds may support RTSP without a live555-named
    # module, so retain a final native attempt before reporting a hard failure.
    if vlc is not None:
        return NativeVLCBackend(window_id, windowing_system, settings)
    raise RuntimeError(
        "No VLC backend is available. Install native libVLC + python-vlc, or "
        "provide --vlc-command for an external VLC installation."
    )


class RTSPViewer:
    def __init__(self, root, config, backend_mode="auto", vlc_command=None):
        self.root = root
        self.root.title("rtsp-viewer")
        screen_w = root.winfo_screenwidth()
        screen_h = root.winfo_screenheight()
        self.root.geometry(f"{min(WINDOW_WIDTH, screen_w)}x{min(WINDOW_HEIGHT, screen_h)}")
        self.root.minsize(640, 400)

        self.current_url = None
        self.sidebar_visible = True
        self.fullscreen = False
        self.stream_buttons = {}
        self.fullscreen_text = config["fullscreen_text"]
        self.settings = config["settings"]
        self.streams = config["feeds"]

        self.setup_ui()
        self.set_fullscreen(self.settings["fullscreen"])
        self.root.update_idletasks()
        window_id = self.video_frame.winfo_id()
        windowing_system = str(self.root.tk.call("tk", "windowingsystem"))
        self.backend = make_backend(
            backend_mode, vlc_command, window_id, windowing_system, self.settings
        )
        self.status_label.config(text=self.backend.name)

        self.build_sidebar()
        self.bind_hotkeys()
        self.root.bind_all("<Key>", self.universal_key_handler)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        if self.settings["auto_start"] and self.streams:
            self.play_stream(self.streams[0]["url"])

    def setup_ui(self):
        self.sidebar_container = tk.Frame(
            self.root, width=SIDEBAR_WIDTH, bg="#1f1f1f"
        )
        self.sidebar_container.pack(side="left", fill="y")
        self.sidebar_container.pack_propagate(False)

        self.toggle_btn = tk.Label(
            self.sidebar_container,
            text="◀",
            bg="#1f1f1f",
            fg="#888",
            cursor="hand2",
        )
        self.toggle_btn.pack(anchor="ne", padx=5, pady=5)
        self.toggle_btn.bind("<Button-1>", lambda _event: self.toggle_sidebar())

        self.canvas = tk.Canvas(
            self.sidebar_container, bg="#1f1f1f", highlightthickness=0
        )
        self.scrollbar = tk.Scrollbar(
            self.sidebar_container, orient="vertical", command=self.canvas.yview
        )
        self.scrollable_frame = tk.Frame(self.canvas, bg="#1f1f1f")
        self.canvas_window = self.canvas.create_window(
            (0, 0), window=self.scrollable_frame, anchor="nw"
        )
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.bind("<Configure>", self._resize_sidebar)
        self.scrollable_frame.bind(
            "<Configure>",
            lambda _event: self._update_sidebar_scrollregion(),
        )
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)
        self.canvas.bind_all("<Button-4>", self._on_mousewheel_linux)
        self.canvas.bind_all("<Button-5>", self._on_mousewheel_linux)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")

        self.main_content = tk.Frame(self.root, bg="black")
        self.main_content.pack(side="right", fill="both", expand=True)
        self.fullscreen_bar = tk.Frame(
            self.main_content, bg="#000000", height=32
        )
        tk.Label(
            self.fullscreen_bar,
            text=self.fullscreen_text,
            bg="#000000",
            fg="white",
            font="TkDefaultFont 12 bold",
            anchor="center",
        ).pack(expand=True, fill="both")

        self.control_bar = tk.Frame(self.main_content, bg="#151515", height=35)
        self.control_bar.pack(side="bottom", fill="x")
        self.status_label = tk.Label(
            self.control_bar, text="Starting VLC…", bg="#151515", fg="#888"
        )
        self.status_label.pack(side="right", padx=8)

        self.video_area = tk.Frame(self.main_content, bg="#101010")
        self.video_area.pack(expand=True, fill="both")
        self.video_frame = tk.Frame(
            self.video_area,
            bg="black",
            highlightthickness=2,
            highlightbackground="#3498db",
        )
        self.video_frame.pack(expand=True, fill="both", padx=1, pady=1)

    def build_sidebar(self):
        for stream in self.streams:
            url = stream["url"]
            row = tk.Label(
                self.scrollable_frame,
                text=stream["name"],
                anchor="w",
                bg="#2a2a2a",
                fg="white",
                padx=8,
                pady=6,
                cursor="hand2",
            )
            row.pack(fill="x", padx=6, pady=2)
            row.bind("<Button-1>", lambda _event, u=url: self.play_stream(u))
            self.stream_buttons.setdefault(url, []).append(row)

    def bind_hotkeys(self):
        for stream in self.streams:
            if stream["hotkey"]:
                self.root.bind_all(
                    f"<{stream['hotkey']}>",
                    lambda _event, url=stream["url"]: self.play_stream(url),
                )

    def play_stream(self, url):
        for rows in self.stream_buttons.values():
            for row in rows:
                row.config(bg="#2a2a2a")
        for row in self.stream_buttons.get(url, []):
            row.config(bg="#3498db")
        self.current_url = url
        name = next(
            (stream["name"] for stream in self.streams if stream["url"] == url),
            "camera",
        )
        print(f"Switching to {name}")
        self.status_label.config(text=f"Playing: {name}")
        try:
            self.backend.play(url)
        except OSError as exc:
            self.status_label.config(text="VLC launch failed")
            print(f"VLC launch failed: {exc}", file=sys.stderr)

    def toggle_sidebar(self):
        if self.sidebar_visible:
            self.sidebar_container.config(width=SIDEBAR_COLLAPSED)
            self.canvas.pack_forget()
            self.scrollbar.pack_forget()
            self.toggle_btn.config(text="▶")
        else:
            self.sidebar_container.config(width=SIDEBAR_WIDTH)
            self.canvas.pack(side="left", fill="both", expand=True)
            self.scrollbar.pack(side="right", fill="y")
            self.toggle_btn.config(text="◀")
        self.sidebar_visible = not self.sidebar_visible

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

    def _on_mousewheel(self, event):
        if self.sidebar_visible:
            self.canvas.yview_scroll(int(-(event.delta / 120)), "units")

    def _on_mousewheel_linux(self, event):
        if self.sidebar_visible:
            self.canvas.yview_scroll(-1 if event.num == 4 else 1, "units")

    def universal_key_handler(self, event):
        if event.keysym in ("f", "F"):
            self.toggle_fullscreen()
        elif event.keysym == "Escape":
            self.exit_fullscreen()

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

    def on_close(self):
        self.backend.close()
        self.root.destroy()


def parse_args():
    parser = argparse.ArgumentParser(
        description="Low-overhead Tk RTSP viewer using native VLC rendering."
    )
    parser.add_argument("--config", metavar="PATH")
    parser.add_argument(
        "--vlc-backend", choices=("auto", "native", "external"), default="auto"
    )
    parser.add_argument(
        "--vlc-command",
        metavar="COMMAND",
        help="external VLC command, for example '/snap/bin/vlc'",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    try:
        config_path, app_config = load_config(args.config)
    except ConfigError as exc:
        raise SystemExit(f"Configuration error: {exc}") from exc
    command_text = args.vlc_command or os.environ.get("RTSP_VIEWER_VLC_COMMAND")
    command = shlex.split(command_text) if command_text else None
    print(f"Using configuration: {config_path}")
    root = tk.Tk()
    try:
        app = RTSPViewer(root, app_config, args.vlc_backend, command)
    except RuntimeError as exc:
        root.destroy()
        raise SystemExit(f"VLC error: {exc}") from exc
    root.mainloop()
