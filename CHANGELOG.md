# Changelog

Notable changes to rtsp-viewer are recorded here.

## Unreleased

## [1.0.0] - 2026-07-23

### Added

- A port-free go2rtc backend with native H.264/H.265 RTSP processing, bounded
  reconnects, embedded libVLC output, and 1×1/2×2 layouts.
- Reproducible go2rtc bridge builds pinned to go2rtc v1.9.14.
- GitHub release packaging for Linux AMD64 and ARM64, including SHA-256
  checksums.
- A shared `reconnect_max_seconds` configuration setting.

### Changed

- Moved each viewer into a consistently named backend directory:
  `rtsp-viewer-ffmpeg`, `rtsp-viewer-vlc`, and `rtsp-viewer-go2rtc`.
- Consolidated all backends onto one configuration loader, example, and JSON
  schema.
- Consolidated project documentation into the root README.

### Security

- The go2rtc desktop process sends camera URLs to the bridge over stdin instead
  of exposing credentials in command-line arguments.
