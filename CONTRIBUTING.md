# Contributing

1. Do not commit real camera credentials or private URLs.
2. Keep changes portable across x86-64 and ARM Linux systems.
3. Run `python3 -m unittest discover -s tests -v` and
   `python3 -m compileall -q rtsp-viewer.py rtsp_viewer_common.py rtsp-viewer-vlc`
   before opening a pull request.
4. Describe which backend, distribution, display server, camera codec,
   resolution, and stream count you tested.

Performance changes should include before/after CPU and memory measurements on
the same stream and hardware.
