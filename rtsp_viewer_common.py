"""Shared configuration and logging helpers for all viewer backends."""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = PROJECT_ROOT / "config.json"
EXAMPLE_CONFIG = PROJECT_ROOT / "config.example.json"
USER_CONFIG = (
    Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    / "rtsp-viewer"
    / "config.json"
)

DEFAULT_SETTINGS = {
    "auto_start": False,
    "fullscreen": False,
    "render_fps": 20,
    "rtsp_transport": "tcp",
    "vlc_network_caching_ms": 400,
    "vlc_disable_audio": True,
    "reconnect_max_seconds": 10,
}


class ConfigError(ValueError):
    """Raised when a viewer configuration is missing or malformed."""


def resolve_config_path(explicit_path: str | Path | None = None) -> Path:
    """Resolve CLI, environment, user, then example configuration paths."""
    requested = explicit_path or os.environ.get("RTSP_VIEWER_CONFIG")
    if requested:
        path = Path(requested).expanduser().resolve()
        if not path.is_file():
            raise ConfigError(f"Configuration file not found: {path}")
        return path

    if USER_CONFIG.is_file():
        return USER_CONFIG
    if DEFAULT_CONFIG.is_file():
        return DEFAULT_CONFIG
    if EXAMPLE_CONFIG.is_file():
        return EXAMPLE_CONFIG
    raise ConfigError(
        "No configuration found. Copy config.example.json to config.json."
    )


def load_config(explicit_path: str | Path | None = None) -> tuple[Path, dict]:
    """Load and validate the common JSON schema used by both viewers."""
    path = resolve_config_path(explicit_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Could not read {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError("Configuration root must be a JSON object.")

    raw_feeds = data.get("feeds", [])
    if not isinstance(raw_feeds, list):
        raise ConfigError("The 'feeds' value must be a JSON array.")

    feeds = []
    seen_hotkeys = set()
    for index, raw_feed in enumerate(raw_feeds, start=1):
        if not isinstance(raw_feed, dict):
            raise ConfigError(f"Feed {index} must be a JSON object.")
        url = str(raw_feed.get("url", "")).strip()
        if not url:
            raise ConfigError(f"Feed {index} is missing a URL.")
        if any(ord(character) < 32 for character in url):
            raise ConfigError(f"Feed {index} URL contains a control character.")
        if urlsplit(url).scheme.lower() not in {"rtsp", "rtsps"}:
            raise ConfigError(f"Feed {index} URL must use rtsp:// or rtsps://.")
        name = str(raw_feed.get("name", f"Camera {index}")).strip()
        hotkey = str(raw_feed.get("hotkey", "")).strip()
        if hotkey.lower().startswith("f") and hotkey[1:].isdigit():
            hotkey = hotkey.upper()
        if hotkey in {"f", "F", "a", "A", "Escape"}:
            raise ConfigError(f"Hotkey {hotkey!r} is reserved by the viewer.")
        if hotkey and hotkey in seen_hotkeys:
            raise ConfigError(f"Duplicate hotkey: {hotkey}")
        if hotkey:
            seen_hotkeys.add(hotkey)
        feeds.append({"name": name or f"Camera {index}", "url": url, "hotkey": hotkey})

    raw_settings = data.get("settings", {})
    if not isinstance(raw_settings, dict):
        raise ConfigError("The 'settings' value must be a JSON object.")
    settings = {**DEFAULT_SETTINGS, **raw_settings}
    try:
        settings["render_fps"] = max(1, min(60, int(settings["render_fps"])))
        settings["vlc_network_caching_ms"] = max(
            0, min(10_000, int(settings["vlc_network_caching_ms"]))
        )
        settings["reconnect_max_seconds"] = max(
            1, min(60, int(settings["reconnect_max_seconds"]))
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            "FPS, caching, and reconnect settings must be integers."
        ) from exc
    transport = str(settings["rtsp_transport"]).lower()
    if transport not in {"tcp", "udp", "auto"}:
        raise ConfigError("rtsp_transport must be 'tcp', 'udp', or 'auto'.")
    settings["rtsp_transport"] = transport
    for key in ("auto_start", "fullscreen", "vlc_disable_audio"):
        if not isinstance(settings[key], bool):
            raise ConfigError(f"{key} must be true or false.")

    return path, {
        "fullscreen_text": str(data.get("fullscreen_text", "rtsp-viewer")),
        "settings": settings,
        "feeds": feeds,
    }


def safe_url(url: str) -> str:
    """Return a URL safe for logs by removing embedded credentials."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except (ValueError, AttributeError):
        return "<invalid URL>"
