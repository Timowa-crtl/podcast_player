"""Main podcast player controller coordinating all components."""

import json
import os
import threading
import time
from datetime import datetime
from typing import Optional

import schedule

from audio_player import AudioPlayer
from config import Config
from eink_display import EinkDisplay
from hardware import HardwareController, SwitchState
from led_controller import LEDController, LEDState
from music_manager import MusicManager
from podcast_manager import PodcastManager
from state_manager import StateManager
from utils import local_ip, log, set_led_controller
from web_config import WebConfigServer

# How often to poll in run-loop (seconds)
POLL_INTERVAL = 0.2

# How often to refresh the e-ink progress bar during playback (seconds)
DISPLAY_UPDATE_INTERVAL = 10

# Empty-slot screen waiting for a network address: retry this often (seconds)
EMPTY_SLOT_RETRY_INTERVAL = 30

# Rotary debounce needs multiple stable reads before we trust the position.
# Poll this many times on startup so we don't act on the default (position 1).
ROTARY_WARMUP_READS = 20
ROTARY_WARMUP_INTERVAL = 0.05  # seconds between reads

# Deferred RSS check tuning
IDLE_DEBOUNCE_SECONDS = 30  # audio must be idle this long before a deferred check runs
MAX_STALENESS_SECONDS = 2.5 * 3600  # force a check despite playback if older than this


class PodcastPlayer:
    """Main controller for the podcast player system."""

    def __init__(self, config: Config, skip_initial_check: bool = False):
        self.config = config
        self.skip_initial_check = skip_initial_check

        log("INFO", "Initializing components...")
        self.led = LEDController()
        set_led_controller(self.led)

        self.state = StateManager()
        self.podcast_manager = PodcastManager(config, state_manager=self.state)
        self.music_manager = MusicManager()
        self.audio = AudioPlayer(
            position_callback=self._save_position,
            save_interval=config.position_save_interval,
        )
        self.hardware = HardwareController()
        self.display = EinkDisplay()
        self.web = WebConfigServer(
            config.web_port,
            config_path=str(config.path),
            on_saved=self.request_config_reload,
            on_restart=self.request_restart,
        )
        # Set by the web thread; consumed by the main loop
        self._config_reload_requested = threading.Event()
        self._restart_requested = threading.Event()

        # Podcast state
        self.current_podcast_id: Optional[str] = None
        self.current_episode_index: Optional[int] = None

        # Music state
        self.current_music_id: Optional[str] = None
        self.current_music_album_path: Optional[str] = None
        self.current_music_tracks: Optional[list] = None
        self.current_music_track_index: Optional[int] = None

        # Shared state
        self.current_mode = SwitchState.PAUSED
        self.current_podcast_index: Optional[int] = None
        # PLAYING or MUSIC_MODE: which kind of slot the paused preview shows
        self._last_play_mode: Optional[SwitchState] = None

        # Display timing
        self._last_display_update = 0.0
        # (knob_position, icon) of an empty-slot screen still waiting for an IP
        self._empty_slot_retry: Optional[tuple] = None
        self._empty_slot_retry_at = 0.0

        # RSS check deferral
        self._check_deferred = False
        self._audio_idle_since = time.time()  # idle on startup

        log("INFO", "Initialization complete")

    def _is_music_mode(self) -> bool:
        return self.current_mode == SwitchState.MUSIC_MODE

    # --- Display helpers ---

    def _update_display(self):
        """Redraw the e-ink display with current state."""
        if not self.display.available:
            return

        try:
            if self._is_music_mode():
                self._update_display_music()
            elif self.current_mode == SwitchState.PLAYING:
                self._update_display_podcast()
            elif self.current_mode == SwitchState.PAUSED:
                # Show whichever mode was last active, or blank
                if self.current_music_id is not None:
                    self._update_display_music()
                elif self.current_podcast_id is not None:
                    self._update_display_podcast()
                # else: nothing has played yet, leave display as-is
        except Exception as e:
            log("ERROR", f"Display update failed: {e}")

        self._last_display_update = time.time()

    def _update_display_podcast(self):
        """Draw podcast info on the e-ink display."""
        if self.current_podcast_id is None or self.current_episode_index is None:
            return

        # Get podcast name from config
        idx = int(self.current_podcast_id.split("_")[1]) - 1
        entry = self.config.podcast(idx + 1)
        if not entry:
            return
        name = entry["name"]

        # Get episode info from state
        ps = self.state.get_podcast(self.current_podcast_id)
        if not ps["episodes"] or self.current_episode_index >= len(ps["episodes"]):
            self.display.show(
                name=name,
                title="Error - no episode found",
                progress=0.0,
                knob_position=idx + 1,
                is_playing=False,
                is_completed=False,
                icon="podcast",
            )
            return

        ep = ps["episodes"][self.current_episode_index]
        title = ep.get("title", "Unknown")
        position = ep.get("position", 0.0)
        duration = ep.get("duration", 0.0)
        is_completed = ep.get("ever_completed", False)

        # Use live position if audio is active
        if self.audio.is_active():
            position = self.audio.get_position()

        progress = position / duration if duration > 0 else 0.0

        self.display.show(
            name=name,
            title=title,
            progress=progress,
            knob_position=idx + 1,
            is_playing=self.audio.is_playing(),
            is_completed=is_completed,
            icon="podcast",
        )

    def _update_display_music(self):
        """Draw music info on the e-ink display."""
        if self.current_music_id is None:
            return

        knob_pos = int(self.current_music_id.split("_")[1])
        ms = self.state.get_music(self.current_music_id)

        # Get album display name
        album = self.music_manager.get_album_for_position(knob_pos)
        name = album["name"] if album else f"Album {knob_pos}"

        # Get track info
        tracks = ms.get("tracks", [])
        track_idx = ms.get("current_track", 0)
        position = ms.get("position", 0.0)
        duration = ms.get("current_track_duration", 0.0)
        is_completed = ms.get("ever_completed", False)

        if tracks and track_idx < len(tracks):
            title = tracks[track_idx]
        else:
            title = ""

        # Use live position if audio is active
        if self.audio.is_active():
            position = self.audio.get_position()

        progress = position / duration if duration > 0 else 0.0

        self.display.show(
            name=name,
            title=title,
            progress=progress,
            knob_position=knob_pos,
            is_playing=self.audio.is_playing(),
            is_completed=is_completed,
            icon="music",
        )

    def _update_display_preview(self, knob_position: int):
        """Show a preview of what's at this knob position (while paused)."""
        if not self.display.available:
            return

        if self.current_mode == SwitchState.PAUSED:
            # Preview the kind of slot of the mode we paused from
            if self._last_play_mode == SwitchState.MUSIC_MODE:
                self._preview_album(knob_position)
            else:
                self._preview_podcast(knob_position)

    def _preview_podcast(self, knob_position: int):
        """Show podcast preview while paused."""
        entry = self.config.podcast(knob_position)
        if not entry:
            self._show_empty_slot(knob_position, "podcast")
            return

        name = entry["name"]
        podcast_id = f"podcast_{knob_position}"
        ps = self.state.get_podcast(podcast_id)

        if not ps["episodes"]:
            self.display.show(
                name=name,
                title="No episodes",
                progress=0.0,
                knob_position=knob_position,
                is_playing=False,
                is_completed=False,
                icon="podcast",
            )
            return

        ep_idx = min(ps.get("current_index", 0), len(ps["episodes"]) - 1)
        ep = ps["episodes"][ep_idx]
        position = ep.get("position", 0.0)
        duration = ep.get("duration", 0.0)
        progress = position / duration if duration > 0 else 0.0

        self.display.show(
            name=name,
            title=ep.get("title", "Unknown"),
            progress=progress,
            knob_position=knob_position,
            is_playing=False,
            is_completed=ep.get("ever_completed", False),
            icon="podcast",
        )

    def _preview_album(self, knob_position: int):
        """Show album preview while paused."""
        album = self.music_manager.get_album_for_position(knob_position)
        if not album:
            self._show_empty_slot(knob_position, "music")
            return

        music_id = f"music_{knob_position}"
        ms = self.state.get_music(music_id)
        name = album["name"]

        if not ms:
            self.display.show(
                name=name,
                title="Not started",
                progress=0.0,
                knob_position=knob_position,
                is_playing=False,
                is_completed=False,
                icon="music",
            )
            return

        tracks = ms.get("tracks", [])
        track_idx = ms.get("current_track", 0)
        title = tracks[track_idx] if track_idx < len(tracks) else ""
        position = ms.get("position", 0.0)
        duration = ms.get("current_track_duration", 0.0)
        progress = position / duration if duration > 0 else 0.0

        self.display.show(
            name=name,
            title=title,
            progress=progress,
            knob_position=knob_position,
            is_playing=False,
            is_completed=ms.get("ever_completed", False),
            icon="music",
        )

    def _clear_current(self):
        """Forget the loaded podcast/album so later redraws don't show it."""
        self.current_podcast_id = None
        self.current_episode_index = None
        self.current_music_id = None
        self.current_music_album_path = None
        self.current_music_tracks = None
        self.current_music_track_index = None

    def _show_empty_slot(self, knob_position: int, icon: str):
        """Empty knob position: a QR code that opens the web editor.

        Falls back to text when the editor is disabled, there is no network
        address yet (retried from the main loop), or qrcode is not installed.
        """
        self._empty_slot_retry = None
        if not self.display.available:
            return

        thing = "a podcast" if icon == "podcast" else "an album"
        port = self.web.running_port  # None if disabled or failed to start
        ip = local_ip() if port else None

        if not port:
            message = f"Add {thing} in config.json to use this position"
            self.display.show_empty_slot(knob_position, message)
        elif not ip:
            message = f"Connect the player to Wi-Fi to set up {thing} here"
            self.display.show_empty_slot(knob_position, message)
            self._empty_slot_retry = (knob_position, icon)
            self._empty_slot_retry_at = time.time()
        else:
            address = f"{ip}:{port}"
            self.display.show_empty_slot(
                knob_position,
                f"Scan the code to pick {thing} for this position",
                url=f"http://{address}/",
                footer=address,
                no_qr_message=f"Open this address in a browser to pick {thing}",
            )
        self._last_display_update = time.time()

    def _retry_empty_slot(self):
        """Redraw a waiting empty-slot screen once the network is up."""
        if time.time() - self._empty_slot_retry_at < EMPTY_SLOT_RETRY_INTERVAL:
            return
        self._empty_slot_retry_at = time.time()
        if not local_ip():
            return
        knob, icon = self._empty_slot_retry
        still_empty = (
            not self.config.podcast(knob)
            if icon == "podcast"
            else not self.music_manager.get_album_for_position(knob)
        )
        if still_empty:
            self._show_empty_slot(knob, icon)
        else:
            self._empty_slot_retry = None

    def _capture_duration(self):
        """Read duration from VLC and store it. Called once right after play().

        VLC needs a moment to parse the file, so _get_duration_internal() polls
        for up to 2 seconds. This blocks briefly but only runs once per
        episode/track — if duration is already in state, it's skipped entirely.
        """
        duration = self.audio._get_duration_internal(timeout=2.0)
        if duration <= 0:
            log("DEBUG", "Could not read duration from VLC")
            return

        if self._is_music_mode():
            if self.current_music_id:
                self.state.update_music_track_duration(self.current_music_id, duration)
                log("DEBUG", f"Music track duration: {duration:.1f}s")
        else:
            if (
                self.current_podcast_id is not None
                and self.current_episode_index is not None
            ):
                self.state.update_episode_duration(
                    self.current_podcast_id, self.current_episode_index, duration
                )
                log("DEBUG", f"Episode duration: {duration:.1f}s")

    # --- Position saving ---

    def _save_position(self, position: float):
        """Position callback from AudioPlayer. Routes to podcast or music."""
        if self._is_music_mode():
            self._save_music_position(position)
        else:
            self._save_podcast_position(position)

    def _save_podcast_position(self, position: float):
        if self.current_podcast_id is None or self.current_episode_index is None:
            return
        ps = self.state.get_podcast(self.current_podcast_id)
        idx = self.current_episode_index
        if idx >= len(ps["episodes"]):
            return
        loaded = self.audio.current_file
        if loaded and os.path.basename(loaded) != ps["episodes"][idx]["file"]:
            return  # stale index: loaded file is not this episode
        self.state.update_position(self.current_podcast_id, idx, position)

    def _save_music_position(self, position: float):
        if (
            self.current_music_id is not None
            and self.current_music_track_index is not None
        ):
            self.state.update_music_position(
                self.current_music_id, self.current_music_track_index, position
            )

    def _save_current_position(self):
        """Save current playback position if audio is active."""
        if self.audio.is_active():
            pos = self.audio.get_position()
            if self._is_music_mode():
                self._save_music_position(pos)
            elif self.current_podcast_id:
                self._save_podcast_position(pos)

    # --- Podcast mode ---

    def check_for_new_episodes(self):
        """Check RSS feeds for new episodes."""
        too_stale = time.time() - self.state.get_last_check() >= MAX_STALENESS_SECONDS

        if self.audio.is_playing() and not too_stale:
            log("INFO", "Skipping check (audio playing); will retry once idle.")
            self._check_deferred = True
            return
        if self.audio.is_playing() and too_stale:
            log("WARNING", "Forcing RSS check despite playback (last check too stale).")

        log(
            "INFO",
            f"[{datetime.now().strftime('%H:%M:%S')}] Checking for new episodes...",
        )
        self.led.set_state(LEDState.REFRESHING)

        updated = 0
        for idx, pc in enumerate(self.config.podcasts):
            if not pc:
                continue  # empty slot
            podcast_id = f"podcast_{idx + 1}"
            log("INFO", f"Checking: {pc['name']}")

            try:
                episodes = self.podcast_manager.fetch_episodes(
                    pc["rss_url"], podcast_id=podcast_id, count=1
                )
                if not episodes:
                    log("DEBUG", f"No new episodes for {pc['name']}")
                    continue
                if self._update_episodes(podcast_id, episodes):
                    updated += 1
            except Exception as e:
                log("ERROR", f"Error checking {pc['name']}: {e}")

        self.state.set_last_check(time.time())
        self._check_deferred = False
        log("INFO", f"Check complete. Updated {updated} podcast(s).")
        log("INFO", f"Next check in {self.config.check_interval_hours} hours")

        # Restore LED state
        if self.audio.is_playing():
            self.led.set_state(LEDState.PLAYING)
        else:
            self.led.set_state(LEDState.PAUSED)

    def _update_episodes(self, podcast_id: str, episodes: list) -> bool:
        """Update episodes for a podcast. Returns True if updated."""
        ps = self.state.get_podcast(podcast_id)
        existing_guids = {ep["guid"] for ep in ps["episodes"]}
        new_eps = []
        updated = False

        for ep in episodes:
            if ep["guid"] not in existing_guids:
                log("INFO", f"New: {ep['title'][:50]}...")
                self.led.set_state(LEDState.DOWNLOADING)
                filename = self.podcast_manager.download_episode(ep, podcast_id)
                if filename:
                    new_eps.append(
                        {
                            "title": ep["title"],
                            "guid": ep["guid"],
                            "file": filename,
                            "position": 0.0,
                            "duration": 0.0,
                        }
                    )
                    updated = True
            else:
                for existing in ps["episodes"]:
                    if existing["guid"] == ep["guid"]:
                        new_eps.append(existing)
                        break

        if updated:
            ps["episodes"] = new_eps[: self.config.max_episodes]
            keep = [e["file"] for e in ps["episodes"]]
            self.podcast_manager.cleanup_old_episodes(podcast_id, keep)
            self.state.save()

        return updated

    def switch_to_podcast(self, podcast_index: int):
        """Switch to podcast by index (1-12)."""
        if podcast_index < 1 or podcast_index > 12:
            log("WARNING", f"Invalid podcast: {podcast_index}")
            return

        entry = self.config.podcast(podcast_index)
        if not entry:
            log("INFO", f"No podcast configured for position {podcast_index}")
            self.audio.stop()
            self.current_podcast_id = None
            self.current_podcast_index = podcast_index
            self.current_episode_index = None
            self.current_music_id = None
            self.led.set_state(LEDState.PAUSED)
            self._show_empty_slot(podcast_index, "podcast")
            return

        podcast_id = f"podcast_{podcast_index}"
        name = entry["name"]
        log("INFO", f"Switching to podcast {podcast_index}: {name}")

        self.audio.stop()
        ps = self.state.get_podcast(podcast_id)

        if not ps["episodes"]:
            log("WARNING", f"No episodes for {name}")
            self.led.set_state(LEDState.PAUSED)

            # Show "no episode" on display
            self.current_podcast_id = podcast_id
            self.current_podcast_index = podcast_index
            self.current_episode_index = 0
            self.current_music_id = None
            self._update_display()
            return

        ep_idx = min(ps.get("current_index", 0), len(ps["episodes"]) - 1)
        ep = ps["episodes"][ep_idx]
        path = self.podcast_manager.get_episode_path(podcast_id, ep["file"])

        if not path.exists():
            log("ERROR", f"File not found: {path}")
            self.led.set_state(LEDState.PAUSED)
            return

        self.current_podcast_id = podcast_id
        self.current_podcast_index = podcast_index
        self.current_episode_index = ep_idx

        # Clear music state
        self.current_music_id = None
        self.current_music_album_path = None
        self.current_music_tracks = None
        self.current_music_track_index = None

        pos = max(0, ep["position"] - 2)
        log("INFO", f"Playing: {ep['title'][:50]}... at {pos:.1f}s")
        self.audio.play(str(path), pos)

        # Capture duration once (skipped if already stored from a previous play)
        if ep.get("duration", 0.0) <= 0:
            self._capture_duration()

        self.led.set_state(LEDState.PLAYING)
        self._update_display()

    # --- Music mode ---

    def switch_to_album(self, knob_position: int):
        """Switch to album by knob position (1-12)."""
        self.current_podcast_index = knob_position
        album = self.music_manager.get_album_for_position(knob_position)
        if not album:
            log("WARNING", f"No album for position {knob_position}")
            self._save_current_position()
            self.audio.stop()
            self._clear_current()
            self.led.set_state(LEDState.PAUSED)
            self._show_empty_slot(knob_position, "music")
            return

        music_id = f"music_{knob_position}"
        log("INFO", f"Switching to album {knob_position}: {album['name']}")

        # Save current position before switching
        self._save_current_position()
        self.audio.stop()

        # Check saved state
        saved = self.state.get_music(music_id)
        folder_changed = saved.get("folder") != album["folder"]

        if saved and not saved.get("completed") and not folder_changed:
            # Resume: use saved track list and position
            tracks = saved.get("tracks", [])
            track_idx = saved.get("current_track", 0)
            position = saved.get("position", 0.0)

            if not tracks:
                # State corrupted, do fresh scan
                tracks = self.music_manager.scan_tracks(album["path"])
                track_idx = 0
                position = 0.0
        else:
            # Fresh start: completed album, new folder, or no saved state
            if saved and saved.get("completed"):
                log("INFO", f"Album completed, restarting from beginning")
                self.state.reset_music(music_id)

            tracks = self.music_manager.scan_tracks(album["path"])
            track_idx = 0
            position = 0.0

        if not tracks:
            log("WARNING", f"No tracks for album: {album['name']}")
            self._clear_current()
            self.led.set_state(LEDState.PAUSED)
            if self.display.available:
                self.display.show(
                    name=album["name"],
                    title="No mp3 files in this folder",
                    progress=0.0,
                    knob_position=knob_position,
                    is_playing=False,
                    is_completed=False,
                    icon="music",
                )
                self._last_display_update = time.time()
            return

        # Clamp track index
        if track_idx >= len(tracks):
            track_idx = 0
            position = 0.0

        # Set music state
        self.current_music_id = music_id
        self.current_music_album_path = album["path"]
        self.current_music_tracks = tracks
        self.current_music_track_index = track_idx

        # Clear podcast state
        self.current_podcast_id = None
        self.current_episode_index = None

        # Save initial state
        self.state.save_music(
            music_id, album["folder"], tracks, track_idx, position, completed=False
        )

        # Play the track
        self._play_music_track(track_idx, position)

    def _play_music_track(self, track_idx: int, position: float = 0.0):
        """Play a specific track from the current album."""
        if (
            not self.current_music_tracks
            or track_idx >= len(self.current_music_tracks)
            or self.current_music_id is None
            or self.current_music_album_path is None
        ):
            log("ERROR", f"Invalid track index: {track_idx}")
            return

        filename = self.current_music_tracks[track_idx]
        track_path = self.music_manager.get_track_path(
            self.current_music_album_path, filename
        )

        if not track_path.exists():
            log("WARNING", f"Track file not found: {filename}, skipping")
            self._advance_music_track()
            return

        self.current_music_track_index = track_idx
        total = len(self.current_music_tracks)
        log("INFO", f"Now playing track {track_idx + 1}/{total}: {filename}")

        pos = max(0, position - 2) if position > 0 else 0.0
        self.audio.play(str(track_path), pos)

        # Capture duration once (skipped if already stored from a previous play)
        if self.state.get_music_track_duration(self.current_music_id) <= 0:
            self._capture_duration()

        self.led.set_state(LEDState.PLAYING)
        self._update_display()

    def _advance_music_track(self):
        """Advance to next track, or mark album completed."""
        if (
            not self.current_music_tracks
            or self.current_music_track_index is None
            or self.current_music_id is None
        ):
            return

        next_idx = self.current_music_track_index + 1

        if next_idx >= len(self.current_music_tracks):
            # Album finished
            log("INFO", "Album finished")
            self.state.mark_music_completed(self.current_music_id)
            self.audio.stop()
            self.led.set_state(LEDState.PAUSED)
            self._update_display()
            return

        # Save state for next track
        self.state.save_music(
            self.current_music_id,
            self.state.get_music(self.current_music_id).get("folder", ""),
            self.current_music_tracks,
            next_idx,
            0.0,
            completed=False,
        )

        self._play_music_track(next_idx)

    def _on_track_ended(self):
        """Called from main loop when audio ends in music mode."""
        log("DEBUG", "Track ended, advancing...")
        self._advance_music_track()

    def _on_episode_ended(self):
        """Called from main loop when audio ends in podcast mode."""
        if self.current_podcast_id is None or self.current_episode_index is None:
            return

        log("INFO", "Episode finished")
        self.state.mark_episode_completed(
            self.current_podcast_id, self.current_episode_index
        )
        self.audio.stop()
        self.led.set_state(LEDState.PAUSED)
        self._update_display()

    # --- Config reload (web editor) ---

    def request_config_reload(self):
        """Called from the web server thread after config.json was saved."""
        self._config_reload_requested.set()

    def request_restart(self):
        """Called from the web server thread; run() returns and main.py re-executes."""
        self._restart_requested.set()

    @property
    def restart_requested(self) -> bool:
        return self._restart_requested.is_set()

    def _reload_config(self):
        """Apply a changed config.json. Runs on the main thread.

        MusicManager re-reads config.json on every knob turn, so albums only
        matter for the current knob position in music mode: if the album
        there was filled, emptied or moved, switch to it. Podcast slots whose feed URL changed (or were emptied) lose
        their episodes, and a new RSS check fetches the new feeds.
        """
        old = [self.config.podcast(n) for n in range(1, 13)]
        try:
            self.config.reload()
        except (OSError, ValueError, json.JSONDecodeError) as e:
            log("ERROR", f"Config reload failed, keeping old config: {e}")
            return

        changed = [
            n
            for n in range(1, 13)
            if (old[n - 1] or {}).get("rss_url")
            != (self.config.podcast(n) or {}).get("rss_url")
        ]
        log("INFO", f"Config reloaded; podcast feeds changed in slots: {changed or 'none'}")

        for n in changed:
            podcast_id = f"podcast_{n}"
            if self.current_podcast_id == podcast_id:
                self.audio.stop()
                self.current_podcast_id = None
                self.current_episode_index = None
            self.state.reset_podcast(podcast_id)
            self.podcast_manager.cleanup_old_episodes(podcast_id, [])

        if changed:
            self.check_for_new_episodes()

        # Refresh what's on screen / playing for the current knob position
        knob = self.current_podcast_index
        if self.current_mode == SwitchState.PLAYING and knob in changed:
            self.switch_to_podcast(knob)
        elif self._is_music_mode() and knob:
            album = self.music_manager.get_album_for_position(knob)
            if (album or {}).get("path") != self.current_music_album_path:
                self.switch_to_album(knob)
        elif self.current_mode == SwitchState.PAUSED and knob:
            self._update_display_preview(knob)
        else:
            self._update_display()

    # --- Shared controls ---

    def pause(self):
        """Pause playback."""
        if self.audio.is_playing():
            self._save_current_position()
            self.audio.pause()
            log("INFO", "Paused")
        self.led.set_state(LEDState.PAUSED)
        self._update_display()

    def handle_switch_change(self, state: SwitchState, podcast_index):
        """Handle mode or podcast/album selection change."""
        self._empty_slot_retry = None  # whatever is drawn next replaces it
        mode_changed = state != self.current_mode
        knob_changed = podcast_index != self.current_podcast_index

        if mode_changed:
            log("INFO", f"Mode: {state.value}")

            # Save position before mode change
            self._save_current_position()

            self.current_mode = state
            if state != SwitchState.PAUSED:
                self._last_play_mode = state

            if state == SwitchState.PAUSED:
                self.pause()

            elif state == SwitchState.PLAYING:
                # Podcast mode
                self.audio.stop()
                if podcast_index:
                    self.switch_to_podcast(podcast_index)

            elif state == SwitchState.MUSIC_MODE:
                # Music mode
                self.audio.stop()
                if podcast_index:
                    self.switch_to_album(podcast_index)

        elif knob_changed and podcast_index:
            log("INFO", f"Knob selection: {podcast_index}")
            self.current_podcast_index = podcast_index

            if state == SwitchState.PLAYING:
                self.switch_to_podcast(podcast_index)
            elif state == SwitchState.MUSIC_MODE:
                self.switch_to_album(podcast_index)
            elif state == SwitchState.PAUSED:
                # Show preview of the selected position on the display
                self._update_display_preview(podcast_index)

    def _wait_for_rotary(self):
        """Poll the rotary switch until debounce settles on a stable position.

        The hardware debounce requires STABLE_READS consecutive identical
        readings and DEBOUNCE_TIME between changes. On startup the default
        position is 1, which is wrong if the knob is elsewhere. Polling here
        lets the debounce lock onto the real position before we act on it.
        """
        log("DEBUG", "Waiting for rotary knob to settle...")
        for _ in range(ROTARY_WARMUP_READS):
            self.hardware.read_state()
            time.sleep(ROTARY_WARMUP_INTERVAL)
        log("DEBUG", f"Rotary settled on position {self.hardware.last_podcast_index}")

    def run(self):
        """Main event loop."""
        if self.hardware.is_available():
            log("INFO", "✅ Hardware enabled")
            print("Rotary → Select 1-12 | Mode → Podcast/Pause/Music")
        else:
            log("WARNING", "⚠️ Software-only mode (no GPIO)")
        print("=" * 60)

        self.web.start()
        self.led.startup_test()

        # Clear display on startup (full refresh)
        self.display.clear()

        # Initial episode check (skipped with --skip-check)
        if self.skip_initial_check:
            log("INFO", "Skipping initial episode check (--skip-check)")
        else:
            self.check_for_new_episodes()

        # checking for new episodes only on full hours on the clock
        # schedule.every(self.config.check_interval_hours).hours.do(self.check_for_new_episodes)
        for h in range(0, 24, self.config.check_interval_hours):
            schedule.every().day.at(f"{h:02d}:00").do(self.check_for_new_episodes)

        # Let the rotary debounce settle before acting on the initial state.
        # Without this, the default position (1) is used and immediately
        # switched away once the real knob position is detected.
        self._wait_for_rotary()

        last_state, last_podcast = self.hardware.read_state()
        self.handle_switch_change(last_state, last_podcast)

        log("INFO", "Ready. Ctrl+C to quit.\n")

        try:
            while True:
                schedule.run_pending()

                # Apply a pending reload before restarting: it resets state for
                # podcast slots whose feed changed, which a fresh process can't detect.
                if self._config_reload_requested.is_set():
                    self._config_reload_requested.clear()
                    self._reload_config()

                if self._restart_requested.is_set():
                    log("INFO", "🔄 Restart requested via web editor")
                    return

                # Track how long audio has been idle, for deferred RSS checks
                if self.audio.is_playing():
                    self._audio_idle_since = None
                elif self._audio_idle_since is None:
                    self._audio_idle_since = time.time()

                # If a check was deferred, retry once audio has been idle long enough.
                # check_for_new_episodes() re-evaluates staleness internally and may
                # force a check even during playback.
                if self._check_deferred:
                    idle_long_enough = (
                        self._audio_idle_since is not None
                        and time.time() - self._audio_idle_since
                        >= IDLE_DEBOUNCE_SECONDS
                    )
                    if idle_long_enough:
                        self.check_for_new_episodes()

                # Check for end-of-media (both podcast and music modes)
                if self.audio.has_ended():
                    if self._is_music_mode():
                        self._on_track_ended()
                    elif self.current_mode == SwitchState.PLAYING:
                        self._on_episode_ended()

                # Periodic display update for progress bar
                if (
                    self.audio.is_playing()
                    and time.time() - self._last_display_update
                    > DISPLAY_UPDATE_INTERVAL
                ):
                    self._update_display()

                if self._empty_slot_retry:
                    self._retry_empty_slot()

                state, podcast = self.hardware.read_state()
                if state != last_state or podcast != last_podcast:
                    self.handle_switch_change(state, podcast)
                    last_state, last_podcast = state, podcast

                time.sleep(POLL_INTERVAL)
        except KeyboardInterrupt:
            raise

    def cleanup(self):
        """Clean up all resources."""
        log("INFO", "Cleaning up...")
        self.web.stop()
        self._save_current_position()
        self.audio.cleanup()
        self.hardware.cleanup()
        self.led.cleanup()
        self.display.cleanup()
        self.state.save()
        log("INFO", "Cleanup complete")
