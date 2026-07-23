# Contributing

1. Do not commit real camera credentials or private URLs.
2. Keep changes portable across x86-64 and ARM Linux systems.
3. Run `python3 -m unittest discover -s tests -v`, compile all Python backends,
   and run `go test ./...` from `rtsp-viewer-go2rtc/bridge` before opening a
   pull request.
4. Describe which backend, distribution, display server, camera codec,
   resolution, and stream count you tested.
5. Add user-visible changes to the `Unreleased` section of `CHANGELOG.md`.

Performance changes should include before/after CPU and memory measurements on
the same stream and hardware.
