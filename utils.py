"""Utility functions and helpers."""

import socket
import sys
from collections import deque
from datetime import datetime
from typing import Callable

# Global LED controller reference (set by PodcastPlayer)
_led_controller = None

# Cache debug mode (loaded once)
_debug_mode = None

# Recent log lines, for the web editor's log page when podcast.log is missing
LOG_BUFFER_LINES = 500
_recent_lines = deque(maxlen=LOG_BUFFER_LINES)


def _get_debug_mode():
    """Get debug mode, cached after first call."""
    global _debug_mode
    if _debug_mode is None:
        try:
            import json

            with open("config.json", "r") as f:
                _debug_mode = json.load(f).get("debug_mode", False)
        except:
            _debug_mode = False
    return _debug_mode


def set_led_controller(controller):
    """Set global LED controller for log-triggered LED feedback."""
    global _led_controller
    _led_controller = controller


def log(level: str, message: str):
    """Log message with timestamp. Levels: DEBUG, INFO, WARNING, ERROR."""
    if level == "DEBUG" and not _get_debug_mode():
        return

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    colors = {
        "DEBUG": "\033[36m",
        "INFO": "\033[32m",
        "WARNING": "\033[33m",
        "ERROR": "\033[31m",
    }
    reset = "\033[0m"

    plain = f"[{timestamp}] {level:8} {message}"
    _recent_lines.append(plain)

    if sys.stdout.isatty():
        out = f"[{timestamp}] {colors.get(level, '')}{level:8}{reset} {message}"
    else:
        out = plain

    print(out, file=sys.stderr if level in ("WARNING", "ERROR") else sys.stdout)

    # Trigger LED on warning/error
    if _led_controller and level in ("WARNING", "ERROR"):
        from led_controller import LEDState

        state = LEDState.ERROR if level == "ERROR" else LEDState.WARNING
        _led_controller.set_state(state)


def recent_log_lines() -> list:
    """The last LOG_BUFFER_LINES lines logged by this process."""
    return list(_recent_lines)


def safe_cleanup(cleanup_func: Callable) -> bool:
    """Execute cleanup function with error handling."""
    try:
        cleanup_func()
        return True
    except Exception as e:
        log("ERROR", f"Cleanup error in {cleanup_func.__name__}: {e}")
        return False


def format_duration(seconds: float) -> str:
    """Format seconds as '1h 23m 45s'."""
    if seconds < 0:
        return "0s"
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    if s or not parts:
        parts.append(f"{s}s")
    return " ".join(parts)


def format_file_size(bytes_size: float) -> str:
    """Format bytes as '12.3 MB'."""
    for unit in ["B", "KB", "MB", "GB"]:
        if bytes_size < 1024:
            return f"{bytes_size:.1f} {unit}"
        bytes_size /= 1024
    return f"{bytes_size:.1f} TB"


def local_ip():
    """The Pi's LAN IPv4 address, or None while there is no network.

    Connecting a UDP socket only picks the outgoing interface; no packet is
    sent. A public target follows the default route (the home network, not a
    VPN that routes 10/8); a private one covers networks without internet.
    """
    for target in ("8.8.8.8", "10.254.254.254"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((target, 1))
            ip = s.getsockname()[0]
        except OSError:
            continue
        finally:
            s.close()
        if not ip.startswith(("127.", "0.", "169.254.")):
            return ip
    return None
