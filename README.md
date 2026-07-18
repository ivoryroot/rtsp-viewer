# rtsp-viewer <img src="assets/rtsp-viewerlogo-light.png" width="100">

A lightweight Tk desktop viewer for RTSP cameras with two interchangeable
backends and one shared configuration.

<img src="screenshots/rtsp-viewer-ffmpeg.png" width="500"> <img src="screenshots/rtsp-viewer-vlc.png" width="500">

| Backend | Best for | Trade-offs |
| --- | --- | --- |
| VLC (`rtsp-viewer-vlc/rtsp-viewer.py`) | Lowest CPU use, especially on Raspberry Pi and other small systems | 1×1 view; needs a VLC build with camera RTSP support |
| OpenCV/FFmpeg (`rtsp-viewer.py`) | Broad codec portability and 1×1/2×2 layouts | Frames must pass through Python/Tk, so CPU use is higher |

The VLC backend renders directly into a native window. The FFmpeg backend keeps
only the newest decoded frame, resizes before RGB conversion, avoids repeated
Tk uploads, and uses one decoder per unique active URL.

## Quick start

Python 3.10 or newer and Tk are required. Install Tk with the operating system:

```bash
# Debian, Ubuntu, Raspberry Pi OS, Pop!_OS
sudo apt install python3-tk python3-venv

# Fedora (VLC may require an additional multimedia repository)
sudo dnf install python3-tkinter

# Arch Linux
sudo pacman -S tk
```

Create a private configuration and a virtual environment:

```bash
cp config.example.json config.json
python3 -m venv .venv
source .venv/bin/activate
```

For the FFmpeg/OpenCV viewer:

```bash
python -m pip install -r requirements-ffmpeg.txt
python rtsp-viewer.py
```

On Raspberry Pi OS, distro-native packages can avoid a large wheel build and
are often well tuned for the platform:

```bash
sudo apt install python3-opencv python3-numpy python3-pil.imagetk
python3 rtsp-viewer.py
```

For the preferred native VLC viewer, install VLC/libVLC through the same
operating-system package source as Python, then install the bindings:

```bash
# Debian-family example
sudo apt install vlc libvlc5 vlc-plugin-base vlc-plugin-video-output
python -m pip install -r requirements-vlc.txt
python rtsp-viewer-vlc/rtsp-viewer.py
```

On Fedora or Arch, install the distribution's `vlc` package. `python-vlc` is
only a Python binding—it does not contain VLC or its codec/access plugins.

## VLC builds without camera RTSP support

Some distro VLC packages omit the `live555` module used for ordinary camera
RTSP. The viewer probes native VLC capabilities without assuming a CPU
architecture or library path. If native libVLC lacks support, it can embed an
external Snap VLC on Tk/X11 or XWayland:

```bash
sudo snap install vlc
python rtsp-viewer-vlc/rtsp-viewer.py \
  --vlc-backend external --vlc-command /snap/bin/vlc
```

Auto mode uses native libVLC when suitable and otherwise looks for Snap VLC in
its common locations. Flatpak/Snap libraries cannot be imported by host Python;
the external command is a separate fallback. External window embedding is not
supported by Tk/Wayland without XWayland. For native Wayland, use a distro
libVLC build or the FFmpeg viewer.

Override any custom VLC/AppImage command with:

```bash
RTSP_VIEWER_VLC_COMMAND="/path/to/vlc" \
  python rtsp-viewer-vlc/rtsp-viewer.py --vlc-backend external
```

## Configuration

Both viewers resolve configuration in this order:

1. `--config PATH`
2. `RTSP_VIEWER_CONFIG`
3. `$XDG_CONFIG_HOME/rtsp-viewer/config.json`
4. `./config.json` beside the source
5. `config.example.json`

Example:

```json
{
  "fullscreen_text": "Camera monitor",
  "settings": {
    "auto_start": false,
    "fullscreen": false,
    "render_fps": 20,
    "rtsp_transport": "tcp",
    "vlc_network_caching_ms": 400,
    "vlc_disable_audio": true
  },
  "feeds": [
    {
      "name": "Front entrance",
      "url": "rtsp://camera.invalid:554/stream1",
      "hotkey": "F1"
    }
  ]
}
```

`config.schema.json` documents the complete schema. Invalid JSON, duplicate
hotkeys, missing URLs, and invalid transport values produce an explicit error.
The working `config.json` is ignored by Git because RTSP URLs often contain
credentials.

`auto_start` defaults to `false`, so a fresh checkout never contacts a camera
until one is selected. Set it to `true` to start the first feed automatically.
Set `fullscreen` to `true` to open either viewer in fullscreen mode. `Escape`
still returns the application to windowed mode.

## Controls

- Click a camera or use its configured hotkey to play it.
- `F`: toggle fullscreen.
- `Escape`: leave fullscreen.
- FFmpeg viewer only: `A` toggles aspect-preserving letterbox/fill mode.
- FFmpeg viewer only: use `1x1` or `2x2`, then click a slot before assigning a
  camera.

## Performance tuning

For low-end systems, use the camera's low-resolution substream. This is the
largest reliable improvement because resizing after decode does not reduce the
cost of decoding a high-resolution H.264/H.265 stream.

- Prefer VLC for a single camera; it avoids Python pixel copies entirely.
- Keep `vlc_disable_audio` enabled when sound is unnecessary.
- Reduce `render_fps` to 10–15 for the FFmpeg 2×2 layout.
- Use camera-side frame-rate and bitrate limits.
- Avoid displaying the same high-resolution main stream when a substream is
  available.
- `tcp` is reliable through most networks; try `udp` when latency matters and
  packet loss is low; use `auto` to leave selection to the backend.
- On multi-camera Raspberry Pi systems, monitor throttling with
  `vcgencmd get_throttled` and provide adequate cooling/power.

## Troubleshooting

### `connection refused`

The viewer reached the host but no RTSP service accepted the configured port.
Verify the camera URL and test it in the same VLC/FFmpeg installation.

### VLC reports `satip` or `access_realrtsp` instead of `live555`

The native distro VLC likely lacks ordinary camera RTSP support. Use a complete
native VLC build, the documented external VLC fallback, or the FFmpeg viewer.

### Video works in a Snap/Flatpak app but not `python-vlc`

Sandboxed application libraries are not host libraries. Use matching native
libVLC and `python-vlc`, or select the external VLC backend.

### High CPU usage

Select a camera substream first, then reduce `render_fps`. A 4K input still has
to be decoded even when displayed in a small widget.

## Development

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q rtsp-viewer.py rtsp_viewer_common.py rtsp-viewer-vlc
```

See `CONTRIBUTING.md`, `SECURITY.md`, and `.github/workflows/ci.yml`. Never
include private camera URLs in bug reports.

## License and disclosure

Licensed under the WTFPL; see `LICENSE`.

This project has been developed with assistance from Google Gemini and OpenAI
ChatGPT/Codex.
