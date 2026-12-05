#!/usr/bin/env python3
"""Raspberry Pi Podcast Player - Main Entry Point."""

import argparse
import os
import signal
import sys

from config import Config
from podcast_player import PodcastPlayer
from utils import log, safe_cleanup


def main():
    parser = argparse.ArgumentParser(description="Raspberry Pi Podcast Player")
    parser.add_argument(
        "--skip-check",
        action="store_true",
        help="Skip the initial RSS episode check on startup",
    )
    args = parser.parse_args()

    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    print("=" * 60)
    print("🎧 Raspberry Pi Podcast Player")
    print("=" * 60)

    player = None
    restart = False
    try:
        player = PodcastPlayer(Config(), skip_initial_check=args.skip_check)
        log("INFO", "🚀 Starting...")
        player.run()
        restart = player.restart_requested
    except FileNotFoundError as e:
        log("ERROR", f"Config not found: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        log("INFO", "👋 Shutting down...")
    except Exception as e:
        log("ERROR", f"Fatal: {e}")
        sys.exit(1)
    finally:
        if player:
            safe_cleanup(player.cleanup)
        log("INFO", "Shutdown complete.")

    if restart:
        restart_process()


def restart_process():
    """Replace this process with a fresh copy of itself (same interpreter flags and args).

    Works with or without systemd; under systemd the PID stays the same.
    """
    log("INFO", "🔄 Restarting...")
    sys.stdout.flush()
    sys.stderr.flush()
    argv = getattr(sys, "orig_argv", None) or [sys.executable, *sys.argv]
    os.execv(sys.executable, argv)


if __name__ == "__main__":
    main()
