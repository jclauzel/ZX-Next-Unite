"""zxnu_emulator_ops.py — emulator + self-update operation layer.

Strangler extraction from MainWindow.__init__ (same builder-function seam as
the pane modules, but pure ops — no widgets are created here):
build_emulator_ops(host, ...) defines and wires

* the CSpect / MAME settings-combo setter closures,
* open_cspect_configuration_file, launch_cspect, launch_mame,
* the MAME install + update-check chain (GitHub latest-release asset
  selection, background download/extract job, progress dialog, rescan),
* the zx-next-unite self-update chain (release fetch, asset pick, download
  next to the RUNNING executable — the one deliberate argv-anchored path —
  and the restart offer),
* the .sync dotN version advisory,
* the CSpect update chain (itch.io API probe + install into downloads/), and
* _wire_viewer_emulators (the gallery item-viewer Launch buttons).

The block is definition-only (no construction-time side effects), so the
builder is safe to call at the block's historical position. Everything it
assigned to ``self`` is written to ``host``; the closures the rest of
__init__ wires to widgets by bare name are additionally exposed as host
attributes and re-bound to bare locals at the call site. Helpers defined
later in __init__ (_start_load_image_hint_animation, add_main_log_window,
execute_shell_command) arrive as forwarding lambdas; the module-global
``right_disk_image_explorer_content`` is read via the ``_right_disk_content``
getter hook. See CLAUDE.md and the memory ``strangler-extraction-pattern``.
"""
from __future__ import annotations

import collections
import html
import json
import logging
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import weakref
import webbrowser
import zipfile

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from zxnu_config import *
from zxnu_i18n import ui_tr_now
from zxnu_workers import *
import espemu
import zxnu_itchio
from zxnu_cspect_esp import (
    BLOCKED_BY_COM, DEPLOY_FAILED, DEPLOY_INSTALLED, DEPLOY_UPDATED,
    cspect_esp_blocker, cspect_esp_endpoint, cspect_esp_environment,
    cspect_esp_flatpak_env_args, deploy_plugin, plugin_installed,
    plugin_is_current, plugin_version, uart_replacement_installed)


def mame_slot_options(launch_prefix, machine, cwd=None,
                      timeout=MAME_ESP_SLOT_PROBE_TIMEOUT_S):
    """Ask the installed MAME which slot cards it offers for *machine*:
    ``{slot: [option, ...]}`` from ``<launcher> -listslots <machine>``, or
    None when it could not answer (no binary, a machine it does not know, a
    non-zero exit, a timeout, output in no recognisable shape).

    *launch_prefix* is the same argv prefix the launch uses - the detected
    binary, or the Flatpak run command - so the probe asks exactly the MAME
    that will run. *cwd* is MAME's own folder for a native binary (it reads
    its ini and plugins relative to it; -listslots needs no ROM). None and
    {} are different answers on purpose: None is "unknown", and the chooser
    then takes the proxy card every MAME could use before; {} would claim
    the machine has no slots at all, which no real answer ever says.
    """
    prefix = [str(p) for p in (launch_prefix or ())]
    if not prefix or not prefix[0]:
        return None
    argv = prefix + ["-listslots", str(machine)]
    try:
        res = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, cwd=cwd,
            stdin=subprocess.DEVNULL, **subprocess_no_window_kwargs())
    except (OSError, subprocess.SubprocessError, ValueError) as ex:
        logging.warning("MAME slot probe failed for %s: %s", machine, ex)
        return None
    if res.returncode != 0:
        logging.warning("MAME slot probe: exit %s for %s: %s", res.returncode,
                        machine, (res.stdout or res.stderr or "").strip()[:200])
        return None
    slots = parse_mame_listslots(res.stdout)
    return slots or None


# ── MAME self-extractor watchdog ─────────────────────────────────────────
# MAME's official Windows package is a *GUI* 7-Zip self-extractor (the same
# SFX stub in every release — 0288 and 0289 are byte-identical there). Given
# "-o<dir> -y" it unpacks silently and exits 0 all by itself, which is why
# driving it as a plain subprocess worked for years. It has one failure mode
# though: when a file cannot be written — nearly always because MAME itself
# is running, so mame.exe is locked — it reports the error in its progress
# dialog and waits for a click on Close. The app launches it hidden
# (CREATE_NO_WINDOW/SW_HIDE), so that click can never happen: the extraction
# blocks forever, the install neither succeeds nor fails, and the orphaned
# extractor keeps its own .exe locked, which is what made the *next* attempt
# die with "[Errno 13] Permission denied" while re-downloading it.
#
# Hence: refuse to start when the target binary is locked, and never wait on
# the extractor without a deadline. The stall window is what actually fires
# (a real extraction writes continuously — ~5 s for the whole 574 MB here);
# the absolute cap is only a backstop for a pathologically slow disk.
MAME_SFX_STALL_SECONDS = 120
MAME_SFX_TIMEOUT_SECONDS = 3600


def _mame_dest_fingerprint(root):
    """(file count, total bytes) below *root* — the cheap progress signal that
    tells an extractor still writing files apart from one parked on a dialog.
    Entries that vanish mid-walk simply don't count towards the total."""
    count = 0
    total = 0
    for walk_root, _dirs, files in os.walk(root):
        for name in files:
            count += 1
            try:
                total += os.path.getsize(os.path.join(walk_root, name))
            except OSError:
                pass
    return count, total


def _mame_file_is_locked(path):
    """True when *path* exists but cannot be opened for writing. On Windows a
    running executable is exactly that, so this spots "MAME is still open"
    before an extraction walks into it (a read-only file answers True too,
    which is equally a reason not to start)."""
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r+b"):
            return False
    except OSError:
        return True


def _mame_extract_sfx(sfx_path, dest_root):
    """Run the MAME self-extractor over *dest_root* and return once it has
    unpacked everything.

    Waits on it in slices, sampling :func:`_mame_dest_fingerprint` between
    them: an extractor that is working writes files continuously, so a window
    with no new bytes at all means it is parked on its hidden dialog and will
    never come back. Raises RuntimeError on a stall, on the absolute timeout,
    and on a non-zero exit — the caller turns that into the failure line and
    the warning dialog."""
    proc = subprocess.Popen(
        [sfx_path, f"-o{dest_root}", "-y"],
        cwd=dest_root,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **subprocess_no_window_kwargs())
    started = time.monotonic()
    last_progress = started
    seen = _mame_dest_fingerprint(dest_root)
    while True:
        try:
            returncode = proc.wait(timeout=5)
            break
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        current = _mame_dest_fingerprint(dest_root)
        if current != seen:
            seen = current
            last_progress = now
        if (now - last_progress >= MAME_SFX_STALL_SECONDS
                or now - started >= MAME_SFX_TIMEOUT_SECONDS):
            _mame_sfx_kill(proc)
            raise RuntimeError(
                "the MAME self-extractor stopped unpacking files and was "
                "cancelled. That happens when it cannot write one of the "
                "files — most often because MAME is still running — and then "
                "waits on a confirmation dialog that stays hidden. Close MAME "
                "and start the install again. Some files may already have "
                "been replaced, so re-running the install is the way to get a "
                "consistent version.")
    if returncode != 0:
        raise RuntimeError(
            f"the MAME self-extractor exited with status {returncode} — the "
            "install is incomplete. Close MAME if it is running and try "
            "again.")


def _mame_sfx_kill(proc):
    """Stop a self-extractor that has stopped making progress, and make sure
    it is really gone: while it lives it holds a lock on its own .exe, and
    that lock is what breaks the *following* download attempt."""
    try:
        proc.kill()
    except OSError:
        logging.exception(
            "MAME install: could not kill the stalled self-extractor")
    try:
        proc.wait(timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        logging.error(
            "MAME install: the stalled self-extractor is still alive after "
            "kill(); the next download will fall back to a fresh file name.")


def _read_mame_output(proc, signals):
    """Drain a MAME process's output to EOF, then wait for it, then report.

    Module level (9.7.52) so it can be tested with a fake process; it uses
    nothing from launch_mame. Three rules, each paid for:

    * BYTES, decoded per line as UTF-8 with replacement (MAME writes UTF-8 on
      every platform). The Popen used text=True, i.e. the STRICT locale codec
      - cp1252 on Windows, where 0x81/0x8D/0x8F/0x90/0x9D are undefined - so
      one accented character raised out of the loop, and the finally below
      reported MAME finished while it was still running: the ESP proxy
      reference was released under it, and MAME then blocked for good on the
      full pipe nobody read any more.
    * A line that fails to decode or forward is skipped, never allowed to
      end the loop: draining is not optional.
    * wait() BEFORE finished is emitted, in the finally, so "finished" always
      means the process has exited.
    """
    try:
        stream = proc.stdout
        if stream is not None:
            for raw in iter(lambda: stream.readline(65536), b""):
                try:
                    line = decode_console_line(raw, encoding="utf-8")
                    if line:
                        signals.output.emit(line)
                except Exception:
                    pass
    except Exception as exc:
        try:
            signals.output.emit(f"ERROR reading MAME output: {exc}")
        except Exception:
            pass
    finally:
        try:
            proc.wait()
        except Exception:
            logging.exception("waiting for MAME")
        signals.finished.emit(proc.returncode
                              if proc.returncode is not None else -1)


def build_emulator_ops(
    host,
    *,
    configuration_dictionary,
    save_configuration_file,
    set_all_buttons_disabled,
    set_all_buttons_enabled,
    _update_mame_controls,
    _right_disk_content,
    getit_run_in_thread,
    _start_load_image_hint_animation,
    add_main_log_window,
    execute_shell_command,
):
    """Define the emulator/self-update closures (no widgets built here)."""
    # ---- RS232 ESP emulation (espemu) worker lifecycle -------------------
    # ONE background AT-proxy SHARED by every running emulator - every MAME
    # on the null_modem path and, since 9.7.58, every CSpect launched with
    # the UARTRS232 plugin (launch_cspect), which connects to the same
    # listener as one more session - owned by the launch flow.
    # The proxy listens once and gives each emulator that
    # connects its own session (engine, links, CIPSERVER), so launching a
    # second MAME on another disk image joins the running proxy instead of
    # replacing it - the old stop-then-start-on-every-launch rule bought
    # freshness that the per-connection session now provides, and applying
    # it here would cut the wire of the MAME already running.
    #
    # The worker is therefore reference counted: every launch that hands
    # MAME the -bitb arguments takes a reference, every MAME exit drops
    # one, and the LAST one out stops the server (freeing the port and
    # leaving no worker behind, exactly as before).
    host._esp_emu = None
    host._esp_emu_signals = None
    host._esp_emu_users = 0

    def _stop_esp_emulation():
        """Stop the running espemu worker, if any. Safe from the UI thread
        (stop() joins a loop that wakes on a self-pipe, never blocks long)
        and safe to call with nothing running. Unconditional: it takes the
        server down whatever the reference count says, so it doubles as the
        force-stop for a settings change or an app teardown."""
        server = host._esp_emu
        host._esp_emu = None
        host._esp_emu_users = 0
        if server is not None:
            try:
                server.stop()
            except Exception:                    # noqa: BLE001
                logging.exception("RS232 ESP emulation: stop failed")
    host._stop_esp_emulation = _stop_esp_emulation

    def _release_esp_emulation(server):
        """One MAME that was using ``server`` has exited: drop its
        reference and stop the worker once the last emulator is gone. A
        stale reference (the server was already replaced or force-stopped)
        is ignored - the object it points at is not ours to touch."""
        if host._esp_emu is not server or server is None:
            return
        host._esp_emu_users = max(0, host._esp_emu_users - 1)
        if host._esp_emu_users == 0:
            _stop_esp_emulation()

    def _esp_emulation_enabled():
        return str(configuration_dictionary.get(
            SETTING_MAME_RS232_ESP, "")).strip().lower() in (
                "true", "1", "yes", "on")

    def _esp_emulation_port():
        try:
            port = int(configuration_dictionary.get(
                SETTING_MAME_RS232_ESP_PORT) or 2222)
        except (TypeError, ValueError):
            port = 2222
        return port if 1 <= port <= 65535 else 2222

    def _esp_emulation_verbose():
        return str(configuration_dictionary.get(
            SETTING_MAME_RS232_ESP_VERBOSE, "")).strip().lower() in (
                "true", "1", "yes", "on")

    def _esp_emulation_ip():
        """The station address Settings chose (9.7.54): a dotted quad, or
        "" for this PC's primary address, which the emulation resolves
        itself as each emulator connects. Hand-edited garbage reads as
        automatic, never as an address handed to a Next."""
        return esp_station_ip_setting(configuration_dictionary.get(
            SETTING_MAME_RS232_ESP_IP, ""))

    def _esp_announce_station_ip(server):
        """One console line per launch saying which address the emulated
        Next will show as its own - the first thing a user who reads it
        off the Next's screen (or types it on another PC) needs."""
        ip = server.resolve_station_ip()
        if server.station_ip:
            line = ui_tr_now(
                "RS232 ESP emulation: the emulated Next reports the IP "
                "address chosen in Settings, {ip}, as its own.").format(ip=ip)
        else:
            line = ui_tr_now(
                "RS232 ESP emulation: the emulated Next reports {ip} as its "
                "own address - this PC's primary address, or 127.0.0.1 when "
                "it has no network (Settings → 'IP address shown to the "
                "emulated Next' picks another).").format(ip=ip)
        add_main_log_window(line)
        logging.info("RS232 ESP station address: %s (%s)", ip,
                     "chosen in Settings" if server.station_ip else "automatic")

    def _esp_emulation_apply_ip():
        """Settings moved the station address: a RUNNING worker takes it
        live, sessions included (the Next sees it at its next AT+CIFSR /
        AT+CIPSTA?) - stopping the shared worker to apply it would cut a
        running MAME's wire. Nothing running: the next launch reads the
        setting itself."""
        server = host._esp_emu
        if server is None or not server.running:
            return
        try:
            server.set_station_ip(_esp_emulation_ip(), quiet=True)
        except ValueError:
            logging.exception("RS232 ESP emulation: station address refused")
            return
        _esp_announce_station_ip(server)
    host._esp_emulation_apply_ip = _esp_emulation_apply_ip

    def _start_esp_emulation(emulator="MAME"):
        """The espemu worker to wire this launch to, or None. *emulator*
        ("MAME", the default, or "CSpect") only words the two lines a user
        may read: the worker itself does not know who connects to it.

        REUSES the running worker when there is one - several emulators
        share it, each getting its own session on connect - and otherwise
        starts a fresh one. The server binds SYNCHRONOUSLY inside start(),
        so when this returns non-None the listener is live and MAME's
        -bitb connect cannot race it. Log lines from the worker's socket
        thread are marshalled through EspEmuSignals - add_main_log_window
        touches Qt widgets and must only run on the UI thread.

        The caller takes a reference on the returned server (see
        _release_esp_emulation) and must pass MAME the port the server
        ACTUALLY listens on: a settings change made while an earlier MAME
        still holds the worker cannot move a live listener.
        """
        want_port = _esp_emulation_port()
        verbose = _esp_emulation_verbose()
        station_ip = _esp_emulation_ip()
        server = host._esp_emu
        if server is not None and server.running:
            if server.port != want_port and host._esp_emu_users == 0:
                # Nothing is attached any more (the last MAME exited
                # without us noticing yet): honour the new port.
                _stop_esp_emulation()
                server = None
            elif server.port != want_port:
                add_main_log_window((ui_tr_now(
                    "RS232 ESP emulation is already running on port {port} "
                    "for another emulator; this CSpect joins it. The new "
                    "port applies once every emulator using it has exited.")
                    if emulator == "CSpect" else ui_tr_now(
                    "RS232 ESP emulation is already running on port {port} "
                    "for another emulator; this MAME joins it. The new port "
                    "applies once every MAME has exited.")).format(
                        port=server.port))
        elif server is not None:
            # A worker that died on its own (its loop thread is gone):
            # clear it out so a fresh one can bind.
            _stop_esp_emulation()
            server = None
        if server is not None:
            # Verbose can be toggled between launches; apply it live
            # rather than restarting a shared worker.
            if server.verbose != verbose:
                server.set_verbose(verbose)
            if server.station_ip != station_ip:
                # Same live rule as verbose (9.7.54): the address can
                # change between launches while an earlier MAME holds
                # the worker, and every session follows at once. Quiet:
                # the translated announcement below says it, once.
                server.set_station_ip(station_ip, quiet=True)
            _esp_announce_station_ip(server)
            return server
        signals = EspEmuSignals()
        signals.line.connect(
            lambda s: add_main_log_window(str(s)), Qt.QueuedConnection)

        def _esp_log(line):
            # THE CONSOLE AND THE FILE. The verbose trace used to reach only
            # the SD Card console - a QListWidget nobody can read after the
            # fact - and it is the one witness a failure on the MAME leg
            # has: the 2026-09-21 cross-seat paste that died on its first
            # command to the emulated seat logged NOTHING in the file.
            # Called from the emulator's own thread; the queued signal and
            # logging are both thread-safe. The byte-moving traces (ipd,
            # send) are rate-limited at the source (_TraceGate); the
            # per-command line is one per AT command - one per emulated
            # poll cycle with verbose on - bounded by the log's rotation.
            signals.line.emit(line)
            logging.info("%s", line)

        server = espemu.EspAtServer(
            port=want_port, log=_esp_log, verbose=verbose,
            station_ip=station_ip)
        try:
            server.start()
        except OSError as ex:
            logging.error(f"RS232 ESP emulation failed to start: {ex}")
            _emulator_launch_failed(emulator, (ui_tr_now(
                "RS232 ESP emulation could not start (port {port} in "
                "use?). CSpect starts without it.")
                if emulator == "CSpect" else ui_tr_now(
                "RS232 ESP emulation could not start (port {port} in "
                "use?). MAME starts without it.")).format(port=want_port))
            return None
        host._esp_emu = server
        host._esp_emu_signals = signals      # keep the QObject alive
        host._esp_emu_users = 0
        _esp_announce_station_ip(server)
        return server
    # Exposed for the MCP server's esp_emulation_start (9.7.57): the same
    # reuse-or-start, reading the same Settings, so an agent's worker is the
    # one the next MAME launch joins. UI thread only (it creates a QObject).
    host._start_esp_emulation = _start_esp_emulation

    # Which ESP card this MAME offers (9.7.48): the "-listslots" answer,
    # cached per BINARY (its path, size and mtime) and machine, so a launch
    # pays the probe once (~0.2 s native) and an in-app MAME update - a new
    # file under the same name - is probed afresh. Only answers are cached:
    # a failed probe (None) is asked again at the next launch, bounded by
    # MAME_ESP_SLOT_PROBE_TIMEOUT_S each time.
    host._mame_slot_cache = {}

    def _mame_slot_options(launch_prefix, machine):
        prefix = tuple(launch_prefix or ())
        exe = prefix[0] if prefix else ""
        try:
            st = os.stat(exe)
            ident = (st.st_size, int(st.st_mtime))
        except OSError:
            ident = None
        key = (prefix, str(machine), ident)
        cache = host._mame_slot_cache
        if key in cache:
            return cache[key]
        slots = mame_slot_options(
            list(prefix), machine,
            cwd=(os.path.dirname(exe) or None) if ident else None)
        if slots is not None:
            cache[key] = slots
        return slots
    host._mame_slot_options = _mame_slot_options

    def set_cspect_screen_size():
        configuration_dictionary[SETTING_SCREENSIZE] = host.cspect_screensize.currentIndex()
        save_configuration_file()

    def set_cspect_sound_on_off():
        configuration_dictionary[SETTING_SOUND] = host.cspect_sound.currentIndex()
        save_configuration_file()

    def set_cspect_vsync_on_off():
        configuration_dictionary[SETTING_VSYNC] = host.cspect_vsync.currentIndex()
        save_configuration_file()

    def set_cspect_joystick_on_off():
        configuration_dictionary[SETTING_JOYSTICK] = host.cspect_joystick.currentIndex()
        save_configuration_file()

    def set_cspect_mouse_on_off():
        configuration_dictionary[SETTING_MOUSE] = host.cspect_mouse.currentIndex()
        save_configuration_file()

    def set_cspect_display_frequency():
        configuration_dictionary[SETTING_HERTZ] = host.cspect_frequency.currentIndex()
        save_configuration_file()

    def set_cspect_esc():
        configuration_dictionary[SETTING_ESC] = host.cspect_esc.currentIndex()
        save_configuration_file()

    # MAME per-launch option combos (aspect / sound / mouse / joystick).
    # Persisted as combo indices, mirroring the CSpect option setters above.
    def set_mame_aspect():
        configuration_dictionary[SETTING_MAME_ASPECT] = host.mame_aspect.currentIndex()
        save_configuration_file()

    def set_mame_sound():
        configuration_dictionary[SETTING_MAME_SOUND] = host.mame_sound.currentIndex()
        save_configuration_file()

    def set_mame_mouse():
        configuration_dictionary[SETTING_MAME_MOUSE] = host.mame_mouse.currentIndex()
        save_configuration_file()

    def set_mame_joystick():
        configuration_dictionary[SETTING_MAME_JOYSTICK] = host.mame_joystick.currentIndex()
        save_configuration_file()

    def set_mame_esc():
        configuration_dictionary[SETTING_MAME_ESC] = host.mame_esc.currentIndex()
        save_configuration_file()

    def open_cspect_configuration_file():
        """Open hdfg.cfg in a text editor, WITHOUT waiting for it (9.7.51).

        This went through the same blocking shell helper CSpect's launch
        did, so the app froze until the editor was closed - on Linux/macOS
        with vim, no terminal and a piped stdout, on a "./"-prefixed path
        that has been ABSOLUTE since the data root (ZXNU_DATA_ROOT) existed.
        Notepad gets the path as one argv entry, so a data root with spaces
        in it is not split; elsewhere the OS's own association opens it.
        """
        path = ZX_NEXT_UNITE_CONFIG_FILE_NAME
        opened = False
        try:
            if platform.system() == "Windows":
                subprocess.Popen(["notepad.exe", path])
                opened = True
            else:
                opened = open_path_with_system_shell(path)
        except OSError:
            logging.exception("could not open the configuration file")
        if not opened:
            message = ui_tr_now(
                "Could not open the configuration file {path}.").format(
                    path=path)
            add_main_log_window(message)
            # The button lives on the Settings tab, where the SD Card log
            # cannot be seen - so say it where the user is, too.
            try:
                host._show_toast(ui_tr_now("Open config file"), message,
                                 variant="red", duration_ms=9000)
            except (RuntimeError, AttributeError):
                logging.exception("could not show the config-file toast")

    def _emulator_launch_failed(emulator, message):
        """Report a launch that produced nothing, where the user can see it.

        These launches are logged to the SD Card tab's window, which was fine
        while "Launch CSpect/MAME" were buttons on that very tab. They are now
        also reachable from the NextSync tab's explorers (and from the SD Card
        local pane with no image loaded), so on any other tab a refusal would
        look exactly like nothing happening. The log line stays — it is the
        record — and the toast is what makes the refusal visible.

        Also recorded on the host (9.7.57): the launchers answer a caller
        with None on every refusal, and the MCP server's emulator_start reads
        this tuple right after the call to tell an agent WHY nothing started.
        """
        host._last_launch_failure = (emulator, message)
        add_main_log_window(message)
        try:
            host._show_toast(
                ui_tr_now("Could not start {emulator}").format(emulator=emulator),
                message, variant="red", duration_ms=9000)
        except (RuntimeError, AttributeError):
            # Toasts are best-effort UI; never let one break a launch path.
            logging.exception("could not show the launch-failure toast")

    # The SD Card pane's "Send to SD Card and start …" refuses through this
    # too, before it writes anything into the image (9.7.51).
    host._emulator_launch_failed = _emulator_launch_failed

    # Cached probe verdicts, keyed by _image_state_key(path). Set up here
    # rather than in __init__ so the closures below can never read an
    # attribute that does not exist yet.
    host._image_write_state = {}
    # Images an emulator THIS APP LAUNCHED still holds: {key: [process, ...]}.
    # This is the only in-use signal that exists on Linux/macOS, where the OS
    # refuses a second writer nothing at all - and the only one that survives
    # a Flatpak sandbox, where the emulator runs outside our PID namespace but
    # its Popen handle lives exactly as long as it does.
    #
    # PROCESSES, not a count. A count has to be decremented by an exit
    # handler, and anything that misses one (a handler that never fires, a
    # probe racing the emulator's own open) leaves the entry either stuck or
    # wrongly cleared. poll() is the authority instead: it costs nothing, it
    # cannot race, and a holder that has gone simply stops counting.
    host._images_held_by_us = {}

    # ---- "is the disk image still free?" (9.6.2) ------------------------
    # An emulator holds the .img it was handed for its whole run, so a
    # second one handed the same file dies mounting it. Every launch
    # affordance asks _image_busy_reason first; the verdict itself comes
    # from probe_image_write_access and is CACHED, because these helpers
    # are called from tooltip refreshes and paint-adjacent paths where an
    # open() on a network or removable path must never run.
    #
    # The cache is refreshed only where the answer can genuinely have
    # changed: a new image selected, a launch clicked, a MAME or (since
    # 9.7.51, when it stopped blocking the UI) a CSpect we started exiting,
    # or the SD Card tab opened while the last verdict was busy.
    def _image_for(emulator):
        """The image path THAT emulator would actually open.

        The two genuinely differ and always have: MAME boots
        ``imageinput.currentText()`` directly as -hard1 (it never needs
        hdfmonkey), while CSpect mounts ``right_disk_image_path``, the
        path whose hdfmonkey listing succeeded. Probing the wrong one
        would gate a launch on a file that launch never touches.
        """
        try:
            if emulator == "MAME":
                return normalize_sd_image_path(host.imageinput.currentText())
            return normalize_sd_image_path(
                getattr(host, "right_disk_image_path", "") or "")
        except (RuntimeError, AttributeError):
            return ""

    def _image_state_key(path):
        """The ONE cache key for an image path.

        Every producer and every consumer must go through this, because two
        spellings of one file have to land on one entry: the image box is a
        free-text field whose own tooltip invites typing a path, and the
        launchers abspath what they hand the emulator. A relative
        "next.img" recorded against an absolute lookup (or the reverse) is
        a gate that silently never fires.

        Absolute (which also collapses "." and ".."), and case-folded on
        Windows, where the two spellings really are the same file. The
        empty check comes FIRST: os.path.abspath("") is the working
        directory, which would key every blank path to one bogus entry.
        """
        clean = normalize_sd_image_path(path)
        if not clean:
            return ""
        try:
            clean = os.path.abspath(clean)
        except (OSError, ValueError):
            pass                       # unresolvable: the raw form still keys
        return clean.lower() if platform.system() == "Windows" else clean

    host._image_state_key = _image_state_key

    def _image_busy_message(path):
        return ui_tr_now(".img file {path} already in use.").format(
            path=normalize_sd_image_path(path))

    def _image_held_by_us(key):
        """Is an emulator we started still holding *key*? Prunes as it goes.

        Non-blocking: Popen.poll() only reaps, it never waits.
        """
        if not key:
            return False
        alive = [p for p in host._images_held_by_us.get(key, ())
                 if getattr(p, "poll", lambda: 0)() is None]
        if alive:
            host._images_held_by_us[key] = alive
        else:
            host._images_held_by_us.pop(key, None)
        return bool(alive)

    host._image_held_by_us = _image_held_by_us

    def _image_write_blocker(path):
        """Why *path* must not be WRITTEN right now, or "" when it may (9.7.51).

        An emulator this app launched is still running on it. Until 9.7.51
        nothing had to ask: CSpect's launch blocked the UI thread for its
        whole run, so no write could start while it held the image. The OS
        will not refuse one either - CSpect opens -mmc with full read/write
        sharing, and on Linux/macOS nothing refuses a second writer at all
        (MAME's share=READ only makes hdfmonkey fail on Windows). hdfmonkey
        rewriting the FAT under a running NextZXOS is how an image gets
        corrupted, so the write paths ask this first: _check_image_writable,
        and execute_hdf_monkey for its write verbs, which also covers the
        writers that never call that check.

        READ-ONLY and thread-safe on purpose: transfers call it from worker
        threads, and _image_held_by_us PRUNES the record - a worker writing
        back a list it read before the UI thread appended a new launch to it
        would erase that launch's record.
        """
        key = _image_state_key(path)
        if not key:
            return ""
        def _alive(procs):
            for proc in list(procs):
                try:
                    if proc.poll() is None:
                        return True
                except Exception:
                    pass
            return False

        held = host._images_held_by_us
        hit = _alive(held.get(key, ()))
        if not hit and held:
            # The key is TEXT, and a path the local explorers hand over (an
            # Unzip target) can name the held image under another spelling:
            # a junction or symlink, a subst drive, an 8.3 name, a case the
            # key does not fold on macOS. Compare file identity instead -
            # against LIVE holders only (an exited one may linger until the
            # next prune, and must neither cost a stat nor end the search),
            # and only when something is held at all, so the usual call
            # costs nothing.
            clean = normalize_sd_image_path(path)
            for other, plist in list(held.items()):
                if other == key or not _alive(plist):
                    continue
                try:
                    if os.path.samefile(clean, other):
                        hit = True
                        break
                except (OSError, ValueError):
                    continue
        if hit:
            return ui_tr_now(
                "The disk image {path} is in use by an emulator started "
                "from ZX-Next-Unite. Close the emulator before changing "
                "the files on the image.").format(
                    path=normalize_sd_image_path(path))
        return ""

    host._image_write_blocker = _image_write_blocker

    def _image_busy_reason(emulator):
        """Empty, unless *emulator*'s image is held by something else.

        Reads the cache ONLY - never probes. Two sources, in order: the
        emulators this app launched itself (the only mechanism that works
        on Linux/macOS, where the OS refuses nobody), then the recorded
        probe verdict.

        Deliberately silent for DENIED and MISSING: a read-only file, or a
        path a Flatpak sandbox cannot see, is a different failure already
        reported in its own words, and calling it "in use" would be a
        grey-out the user has no way to clear.
        """
        path = _image_for(emulator)
        if not path:
            return ""
        key = _image_state_key(path)
        if (_image_held_by_us(key)
                or host._image_write_state.get(key) == IMAGE_WRITE_BUSY):
            return _image_busy_message(path)
        return ""

    host._image_busy_reason = _image_busy_reason

    def _probe_image_write_access(path, announce=False):
        """Probe *path* now, record the verdict, and return True when free.

        Synchronous on purpose. This is a single metadata open, and every
        caller is either an explicit user gesture (a click, picking an
        image) or a load already doing far more I/O - so the few hundred
        microseconds buy a verdict that is true AT the moment it is acted
        on, which an async probe cannot promise.

        *announce* logs the refusal to the SD Card window; callers that
        only grey a button leave it False.
        """
        key = _image_state_key(path)
        if not key:
            return True
        state = probe_image_write_access(path)
        host._image_write_state[key] = state
        if state == IMAGE_WRITE_BUSY and announce:
            add_main_log_window(_image_busy_message(path))
        return state != IMAGE_WRITE_BUSY

    host._probe_image_write_access = _probe_image_write_access

    def _forget_image_write_state(path):
        """Drop a cached verdict - the image was unloaded or forgotten."""
        host._image_write_state.pop(_image_state_key(path), None)

    host._forget_image_write_state = _forget_image_write_state

    def _refresh_emulator_launchability():
        """Re-gate every surface that can start an emulator.

        The call each probe ends with, so the SD Card tab's two Launch
        buttons and both explorer strips are updated from one place and
        cannot drift apart. Gallery item viewers are wired as they open
        (_wire_viewer_emulators) and pick the state up then.
        """
        for name in ("_update_mame_controls", "_update_cspect_controls"):
            fn = getattr(host, name, None)
            if fn is not None:
                try:
                    fn()
                except RuntimeError:
                    pass               # widget torn down mid-shutdown
        refresh = getattr(host, "_refresh_emulator_strips", None)
        if refresh is not None:
            refresh()
        # Gallery item viewers still open re-wire too (9.7.51). Wiring them
        # once on open was fine while a CSpect the app started froze the
        # window for its whole run; now a viewer opened DURING the run
        # would keep a greyed Launch button after CSpect exits, and a
        # greyed button cannot be clicked to re-check.
        rewire = getattr(host, "_rewire_open_viewers", None)
        if rewire is not None:
            rewire()

    host._refresh_emulator_launchability = _refresh_emulator_launchability

    def _reprobe_and_regate(path, announce=False):
        """Probe *path*, then re-gate every surface. True when free.

        Both signals, not just the probe: on Linux/macOS the probe cannot
        see a running emulator at all, so checking it alone let a second
        MAME boot the image the first one had mounted - reachable even on
        Windows through a gallery item viewer whose Launch button was wired
        while the image was still free. Keyed by PATH rather than by
        emulator, which is the correct scope: an image MAME is holding is
        just as unavailable to CSpect.
        """
        free = _probe_image_write_access(path, announce=announce)
        if free and _image_held_by_us(_image_state_key(path)):
            free = False
            if announce:
                add_main_log_window(_image_busy_message(path))
        _refresh_emulator_launchability()
        return free

    host._reprobe_and_regate = _reprobe_and_regate

    # ---- hover on a greyed launch surface (9.7.2) ---------------------
    # _image_busy_reason reads a CACHE: the verdict the probes around a
    # load or a launch recorded, plus the pids this app started. Nothing
    # re-probed when the holder simply went away - MAME killed from the
    # Task Manager, or an emulator this app never launched and so never
    # polls - and the "already in use" grey-out outlived it until the
    # next load or launch gesture. Pointing at a greyed tab or button is
    # the gesture that says "I want this one", so it re-runs the probe
    # and, ONLY when the verdict changed, re-gates every surface. "Only
    # when changed" is load-bearing: a re-gate rebuilds the strips, the
    # rebuilt tab under the pointer is entered afresh, and without it
    # every hover would rebuild forever.
    host._launch_recheck_clock = 0.0

    def _recheck_emulator_launchability(emulator=None):
        """Re-probe the image *emulator* would open; re-gate if it changed.

        *emulator* is a strip label ("Mame", "Mame (flatpak)", "CSpect")
        or a blocker name ("MAME"); None re-checks both. Throttled to two
        probes a second - Enter events arrive on every pointer crossing
        and the probe is a real file open. Returns True when a re-gate
        ran, False when nothing changed (or the call was throttled).
        """
        if getattr(host, "_sdcard_controls_locked", False):
            # A load is running and set_all_buttons_disabled() holds every
            # SD Card control: the Launch buttons are grey for THAT reason,
            # and a re-gate here would hand one back mid-load. The load's
            # own probe re-gates when it finishes (review, 9.7.2).
            return False
        now = time.monotonic()
        if now - host._launch_recheck_clock < 0.5:
            return False
        host._launch_recheck_clock = now
        label = str(emulator or "").strip().upper()
        if label.startswith("MAME"):
            names = ("MAME",)
        elif label.startswith("CSPECT"):
            names = ("CSpect",)
        else:
            names = ("MAME", "CSpect")

        def _shown_reason(name):
            # What the surfaces are SHOWING: the verdict as cached, before
            # the pruning and probing below touch it.
            path = _image_for(name)
            key = _image_state_key(path) if path else ""
            if key and (host._images_held_by_us.get(key)
                        or host._image_write_state.get(key)
                        == IMAGE_WRITE_BUSY):
                return _image_busy_message(path)
            return ""

        before = {n: _shown_reason(n) for n in names}
        for n in names:
            path = _image_for(n)
            key = _image_state_key(path) if path else ""
            if not key or _image_held_by_us(key):
                continue           # ours and still alive: nothing to ask
            if host._image_write_state.get(key) == IMAGE_WRITE_BUSY:
                _probe_image_write_access(path)
        after = {n: _image_busy_reason(n) for n in names}
        if after == before:
            return False
        _refresh_emulator_launchability()
        return True

    host._recheck_emulator_launchability = _recheck_emulator_launchability

    class _GreyedLaunchHover(QObject):
        """Enter / tooltip on a DISABLED Launch button re-checks its image.

        Qt still delivers Enter and ToolTip events to a disabled widget
        (the hint tooltips on these very buttons rely on it), so an event
        filter is enough - no subclass, no mouse tracking. Deferred by a
        zero-timer for the reason the strip tabs defer: the re-gate may
        rebuild widgets, and not from inside their own event delivery.
        Looked up on the host at fire time so a test can stand in for it.
        """

        def __init__(self, emulator, button):
            super().__init__(button)
            self._emulator = emulator

        def eventFilter(self, obj, event):
            if (event.type() in (QEvent.Enter, QEvent.ToolTip)
                    and not obj.isEnabled()):
                recheck = getattr(host, "_recheck_emulator_launchability",
                                  None)
                if recheck is not None:
                    QTimer.singleShot(0, lambda e=self._emulator: recheck(e))
            return False

    def _arm_launch_hover_recheck():
        """Install the hover re-check on the SD Card tab's two Launch
        buttons. Idempotent; called once they exist (they are built after
        this module is wired). The filters are parented to their buttons
        and kept on the host, so they outlive this call."""
        filters = getattr(host, "_launch_hover_filters", None)
        if filters is None:
            filters = host._launch_hover_filters = {}
        for attr, name in (("button_start_mame", "MAME"),
                           ("button_start_cspect", "CSpect")):
            button = getattr(host, attr, None)
            if button is None or attr in filters:
                continue
            flt = _GreyedLaunchHover(name, button)
            button.installEventFilter(flt)
            filters[attr] = flt

    host._arm_launch_hover_recheck = _arm_launch_hover_recheck

    def _writable_image_choices():
        """The remembered disk images that can be taken for writing NOW.

        Returns ``[(path, is_current), ...]`` in the combo's own order
        (most recently loaded first). This is what the launch affordances'
        right-click menu offers: when the selected image is busy, the way
        out is to pick one that is not, and the app already knows which
        images the user works with.

        Probing every entry is the point of the gesture, so it is done
        eagerly here rather than from a cache - but each verdict IS written
        to the cache, so the menu and the launch gate can never disagree,
        and merely opening the menu re-checks the current image (which is
        how a right-click un-greys a button whose emulator has since been
        closed).

        Entries whose file has gone are skipped silently: the history is
        allowed to outlive a file, and the '✕' affordance is where
        forgetting one belongs.
        """
        combo = getattr(host, "imageinput", None)
        if combo is None:
            return []
        current_key = _image_state_key(
            getattr(host, "right_disk_image_path", "") or "")
        out, seen = [], set()
        try:
            paths = [combo.itemText(i) for i in range(combo.count())]
        except RuntimeError:
            return []                  # combo torn down mid-shutdown
        for raw in paths:
            path = normalize_sd_image_path(raw)
            key = _image_state_key(path)
            if not key or key in seen:
                continue
            seen.add(key)
            if not os.path.isfile(path):
                continue
            if _probe_image_write_access(path) and not _image_held_by_us(key):
                out.append((path, key == current_key))
        return out

    host.writable_image_choices = _writable_image_choices

    def _select_emulator_image(path):
        """Make *path* the loaded image - the menu pick's whole effect.

        Deliberately the same two steps the history dropdown performs, so
        picking an image from a Launch button's menu and picking it from
        the combo are the same act: put it in the box, then load it. The
        load re-probes and re-gates on its way through, which is what turns
        the greyed-out buttons back on.
        """
        clean = normalize_sd_image_path(path)
        if not clean:
            return
        combo = getattr(host, "imageinput", None)
        loader = getattr(host, "load_image", None)
        if combo is None or loader is None:
            return
        combo.setCurrentText(clean)
        loader()

    host.select_emulator_image = _select_emulator_image

    def _pick_send_image(then):
        """Ask WHICH disk image a gallery "Send to SD card" goes to, then
        run *then()* with that image loaded.

        The image box remembers several images, and the send used to go to
        whichever one happened to be loaded. With two or more that can be
        written to right now (writable_image_choices - the list the Launch
        buttons' right-click menu offers) the user is asked, the loaded one
        preselected; picking another LOADS it first (the same two steps as
        the history dropdown) and *then* runs once its root listing has
        landed, so the send's own checks and its target folder read the new
        image. With fewer than two there is nothing to choose and *then*
        runs at once - the send's own "load an image first" refusals are
        unchanged. Cancel sends nothing.
        """
        choices = _writable_image_choices()
        if len(choices) < 2:
            then()
            return
        paths = [p for p, _cur in choices]
        current = 0
        for i, (_p, is_cur) in enumerate(choices):
            if is_cur:
                current = i
                break
        picked, ok = QInputDialog.getItem(
            host, ui_tr_now("Choose the disk image"),
            ui_tr_now("Several disk images can be written to.\n"
                      "Choose the one to send to\n"
                      "(the loaded image is selected by default):"),
            paths, current, False)
        if not ok or not picked:
            return
        if (_image_state_key(picked) == _image_state_key(
                getattr(host, "right_disk_image_path", "") or "")
                and choices[current][1]):
            then()
            return
        combo = getattr(host, "imageinput", None)
        loader = getattr(host, "load_image", None)
        if combo is None or loader is None:
            return

        def _loaded(success, _path=picked):
            if success:
                then()
                return
            host._show_toast(
                "Disk image not loaded",
                ui_tr_now("{path} could not be loaded, so nothing was "
                          "sent.").format(path=_path),
                variant="red", duration_ms=10000)

        combo.setCurrentText(picked)
        loader(on_done=_loaded)

    host._pick_send_image = _pick_send_image

    def _emulator_launch_blocker(emulator, autostart=False):
        """Why *emulator* cannot start right now, or "" when it can.

        Mirrors exactly what each launcher enforces, so callers that must do
        expensive work BEFORE launching — the Remote Explorer downloads the
        file off the Next first — can ask up front instead of discovering it
        after a pointless transfer.

        Launching the IMAGE needs an image; launching a downloaded FILE
        (*autostart*) in CSpect does not, and must not be gated on one.
        MAME does need one for a file (9.7.55): its Next boots NextZXOS
        from the card and NextZXOS starts the file.

        The image being held by ANOTHER emulator is the last check in each
        branch (9.6.2): it is only meaningful once there is an image to be
        held, and "load an image first" is the more useful thing to say
        when there is not.
        """
        if autostart:
            # A FILE launch needs no image and is never gated on one. But when
            # an image IS loaded the launcher still mounts it, and refuses it
            # when it is held (both launchers re-probe it) - so say so up
            # front, or the Remote Explorer downloads the file off the Next
            # first and only then hears "no" (9.7.51: with CSpect no longer
            # blocking the UI, its own running session is the common holder).
            path = _image_for(emulator)
            if path and os.path.isfile(path):
                # Asked only at the click (the Remote Explorer's "Start …
                # with file"), never from a tooltip, so a cached BUSY is
                # re-probed here exactly as the launcher would: a holder this
                # app did not start may have gone since it was recorded, and
                # the cache alone would refuse a launch that works.
                key = _image_state_key(path)
                if (not _image_held_by_us(key)
                        and host._image_write_state.get(key) == IMAGE_WRITE_BUSY):
                    _probe_image_write_access(path)
                return _image_busy_reason(emulator)
            if emulator == "MAME":
                return (_image_file_missing(path) if path
                        else _mame_file_needs_image())
            return ""
        if emulator == "CSpect":
            if not _right_disk_content():
                return ui_tr_now(
                    "Load a ZX Spectrum Next disk image first — then CSpect can "
                    "boot it from the mounted SD card.")
            return _image_busy_reason("CSpect")
        if emulator == "MAME":
            _img = (host.imageinput.currentText() or "").strip().strip('"')
            if not (_img and os.path.isfile(_img)):
                return ui_tr_now(
                    "Select a valid ZX Spectrum Next disk image (.img/.hdf) "
                    "before launching MAME.")
            return _image_busy_reason("MAME")
        return ""

    host._emulator_launch_blocker = _emulator_launch_blocker

    def _image_file_missing(path):
        """The red-toast body naming an SD image whose file has gone.

        Selected-but-missing is its own failure and deserves its own words:
        the generic "select an image" line sends the user to a combo that
        already holds the path they wanted, which is exactly the wrong
        place to look.
        """
        return ui_tr_now(
            "The disk image {path} can no longer be found — it may have "
            "been moved, renamed or deleted.").format(path=path)

    def _mame_file_needs_image():
        """Why MAME cannot start a file with no disk image selected: its Next
        boots NextZXOS from the card, and NextZXOS is what starts the file."""
        return ui_tr_now(
            "MAME's ZX Spectrum Next starts a file through NextZXOS on the SD "
            "card: select a disk image (.img/.hdf) in the SD Card tab first.")

    def _write_mame_autoboot_script(text, flatpak):
        """Write one launch's autoboot script and return its path, or "".

        A file per launch, never a shared name: MAME re-runs the script
        after each machine reset, and a second launch overwriting the
        first one's file in between would type the wrong command. Flatpak
        MAME sees the real home but not this process's /tmp (see
        ``mame_autostart_staging_dir``), so its scripts sit beside that
        folder. Scripts a day old are pruned on the way in."""
        if flatpak:
            folder = os.path.join(os.path.dirname(mame_autostart_staging_dir()),
                                  "mame-lua")
        else:
            folder = os.path.join(tempfile.gettempdir(), "zxnu-mame-lua")
        try:
            os.makedirs(folder, exist_ok=True)
            _now = time.time()
            for _n in os.listdir(folder):
                _p = os.path.join(folder, _n)
                if _n.endswith(".lua") and _now - os.path.getmtime(_p) > 86400:
                    os.remove(_p)
        except OSError:
            logging.warning("MAME autoboot script folder %s: pruning failed",
                            folder, exc_info=True)
        try:
            fd, path = tempfile.mkstemp(prefix="nexload-", suffix=".lua",
                                        dir=folder)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            return path
        except OSError:
            logging.exception("MAME autoboot script could not be written in %s",
                              folder)
            return ""

    def _nextzxos_autostart_script(host_file, card_path, image, flatpak):
        """Put *host_file* where NextZXOS can start it and write the autoboot
        script that does; the script's path, or "" once the failure has been
        reported.

        *card_path* is where the same file already is on the card, when the
        caller knows: it is started there, in its own folder, when that path
        can be typed. Otherwise the host copy is put into
        ``MAME_NEXT_CARD_STAGING_DIR`` (overwriting an earlier copy of the
        same name) - the launch gate has already made sure no emulator holds
        the image."""
        name = os.path.basename(host_file)
        where = str(card_path or "").replace("\\", "/")
        # The caller's card path is on the image the SD Card explorer has
        # loaded; MAME mounts the image box's path. Trusted only when the
        # two are the same file (_image_state_key, the ONE key rule).
        _loaded = getattr(host, "right_disk_image_path", "") or ""
        if where and not (_loaded and _image_state_key(_loaded)
                          == _image_state_key(image)):
            logging.info("MAME autostart: %s is on %r, not the mounted %r - "
                         "staging the host copy", where, _loaded, image)
            where = ""
        lines = nextzxos_card_launch_lines(where) if where else None
        if lines is None:
            if not os.path.isfile(host_file):
                _emulator_launch_failed("MAME", ui_tr_now(
                    "Start MAME: {name} could not be found on this PC, MAME "
                    "was not started.").format(name=name))
                return ""
            run = getattr(host, "execute_hdf_monkey", None)
            where = (MAME_NEXT_CARD_STAGING_DIR + "/"
                     + nextzxos_staged_name(name))
            res = None
            if run is not None:
                run("mkdir", image, extra_argv=[MAME_NEXT_CARD_STAGING_DIR],
                    silent=True)
                res = run("put", image,
                          extra_argv=[host_file.replace("\\", "/"), where])
            if res is None or res.returncode != 0:
                _err = ""
                for _attr in ("stdout", "stderr"):
                    _raw = getattr(res, _attr, b"") or b""
                    if isinstance(_raw, bytes):
                        _raw = _raw.decode(errors="replace")
                    if str(_raw).strip():
                        _err = str(_raw).strip()
                        break
                logging.error("MAME autostart: hdfmonkey put %s -> %s failed: %s",
                              host_file, where, _err)
                _emulator_launch_failed("MAME", ui_tr_now(
                    "Start MAME: {name} could not be copied onto the SD card "
                    "image ({error}), MAME was not started.").format(
                        name=name, error=_err or "hdfmonkey"))
                return ""
            lines = nextzxos_card_launch_lines(where)
            if lines is None:          # nextzxos_staged_name makes it typeable
                logging.error("MAME autostart: staged path %r is not typeable", where)
                _emulator_launch_failed("MAME", ui_tr_now(
                    "Start MAME: {name} could not be copied onto the SD card "
                    "image ({error}), MAME was not started.").format(
                        name=name, error=where))
                return ""
        script = _write_mame_autoboot_script(
            mame_nextzxos_autostart_lua(lines, os.path.basename(where)), flatpak)
        if not script:
            _emulator_launch_failed("MAME", ui_tr_now(
                "Start MAME: the script that starts {name} could not be "
                "written, MAME was not started.").format(name=name))
            return ""
        logging.info("MAME autostart: %s from %s on the card, script %s",
                     name, where, script)
        add_main_log_window(ui_tr_now(
            "MAME: NextZXOS will start {path} from the SD card once it has "
            "booted - the commands are typed at its Command Line, so leave "
            "the keyboard alone for about 15 seconds.").format(path=where))
        return script

    def launch_cspect(autostart_file=None, *, mcp=None, mcp_port=None):
        """Launch CSpect against the loaded SD image.

        *autostart_file* is a HOST path to a file CSpect should load and start
        right after boot; it is appended as CSpect's final argument:

            CSpect.exe … -zxnext -mmc=<image> C:\\tmp\\foo.nex

        It must be a host path, NOT a path inside the mounted image: CSpect
        resolves this argument against its own working directory, so an
        in-image path sends it looking for <cspect dir>/<that path> and it
        fails with "Could not find a part of the path". A caller that wants to
        boot something living on the image has to extract it to the host first
        (see _cspect_start_from_image in zxnu_sdcard_ops).

        Note the parameter is positional on purpose: this function is also a
        clicked() slot, and Qt passes the button's `checked` bool to slots that
        accept an argument. That bool is filtered out by the isinstance() check
        below rather than by a keyword-only signature, which Qt handles less
        predictably across PySide versions."""
        # Launching the IMAGE needs an image — that is the Launch CSpect
        # button's job and is unchanged. Launching a FILE does not: the Remote
        # Explorer downloads a program off the Next to the local disk and just
        # runs it, with no SD image in the picture, so the image check must not
        # stand in its way.
        #
        # (This was also a bare `if` around the whole body with no else, so
        # with no image the call did nothing at all — no launch, no log, no
        # toast. Hence the report of "the file downloads and nothing happens".)
        _has_autostart = isinstance(autostart_file, str) and bool(autostart_file.strip())
        if not _right_disk_content() and not _has_autostart:
            _emulator_launch_failed("CSpect", ui_tr_now(
                "Load a ZX Spectrum Next disk image first — then CSpect can "
                "boot it from the mounted SD card."))
            return
        # A LOADED image is not a PRESENT one. The listing above is produced
        # by hdfmonkey at load time and outlives the file: move, rename or
        # delete the .img afterwards and the explorer still shows its
        # contents, so this guard used to wave the launch through with
        # "-mmc=<gone>". CSpect then dies inside .NET with a
        # NullReferenceException, which reaches the user only as a shell
        # exit code (3221225477) — a crash report for what is really a
        # missing file. Check the file itself, and name it.
        _img_now = (host.right_disk_image_path or "").strip().strip('"')
        if _img_now and not os.path.isfile(_img_now) and not _has_autostart:
            _emulator_launch_failed("CSpect", _image_file_missing(_img_now))
            return
        # The image may be mounted in an emulator that is ALREADY running -
        # CSpect keeps its -mmc handle open for its whole session, and a
        # second one handed the same file dies on it. Probe now rather than
        # trusting the cached verdict: this is the moment the answer has to
        # be true, and the buttons may have been enabled before the other
        # emulator started. A refusal greys every launch surface (see
        # _reprobe_and_regate) until a writable image is picked.
        if _img_now and not _reprobe_and_regate(_img_now, announce=True):
            _emulator_launch_failed("CSpect", _image_busy_message(_img_now))
            return

        # No set_all_buttons_disabled() here any more (9.7.51). It bracketed
        # the blocking run below together with set_all_buttons_enabled(), and
        # since nothing was painted in between it never showed - while the
        # enable at the end could hand back controls a load still running at
        # the time had locked. CSpect now runs in the background, the SD
        # Card tab stays usable, and what must not happen while it runs is
        # gated where it happens: a second launch on the image by the record
        # taken below, a write into the image by _image_write_blocker.

        # Editable "CSpect default launch parameters" from the Settings
        # tab (persisted in SETTING_CUSTOM), falling back to the built-in
        # default. The SD Card group options are appended on top below,
        # mirroring how launch_mame handles its default command line.
        cspect_default_params = configuration_dictionary.get(
            SETTING_CUSTOM, CSPECT_DEFAULT_LAUNCH_PARAMETERS)
        if not cspect_default_params:
            cspect_default_params = CSPECT_DEFAULT_LAUNCH_PARAMETERS
        # CSpect's OWN MCP server (4.2.0+, "-mcp[=port]"; 9.7.57): Settings ->
        # "Start CSpect with its MCP server", or a per-launch override from
        # the app's MCP server (emulator_start's cspect_mcp / cspect_mcp_port),
        # adds "-mcp=<port>" so an agent drives the emulator through CSpect's
        # server and the app through this one, each on its own port. While
        # the toggle rules, a copy typed into the parameters box is dropped
        # (CSpect would otherwise see two switches); with it off a typed
        # token is the user's explicit choice and stays.
        _mcp_on = cspect_mcp_enabled(configuration_dictionary) if mcp is None else bool(mcp)
        _mcp_port = cspect_mcp_port(configuration_dictionary) if mcp_port is None else int(mcp_port)
        _mcp_arg = cspect_mcp_argument(_mcp_on, _mcp_port)
        if _mcp_arg:
            cspect_default_params = strip_cspect_mcp_tokens(cspect_default_params)
        cspect_arguments = " " + cspect_default_params + " "
        if _mcp_arg:
            cspect_arguments += _mcp_arg + " "
            add_main_log_window(ui_tr_now(
                "CSpect starts with its own MCP server on port {port}").format(
                    port=_mcp_port))
        # Selections are read by INDEX: these combos show translated labels,
        # so currentText() no longer identifies the entry (see
        # emulator_option_argument).
        for _cspect_combo, _cspect_opts in (
                (host.cspect_screensize, CSPECT_SCREEN_SIZES),
                (host.cspect_sound, CSPECT_SOUND),
                (host.cspect_vsync, CSPECT_SCREEN_SYNC),
                (host.cspect_joystick, CSPECT_JOYSTICK),
                (host.cspect_mouse, CSPECT_MOUSE),
                (host.cspect_frequency, CSPECT_FREQUENCY),
                # ESC-key disable ("-esc"); "Disable ESC Key Off" (default)
                # passes nothing so ESC still exits.
                (host.cspect_esc, CSPECT_ESC)):
            cspect_arguments += emulator_option_argument(
                _cspect_opts, _cspect_combo.currentIndex()) + " "

        # When the CSpect copy in use is a bundled itch.io install under
        # downloads/cspect, it must be launched from its own folder so its
        # Next ROMs resolve. The working directory then differs from the
        # app directory, so the image path must be absolute.
        cspect_exe = getattr(host, "_cspect_executable_path", None)
        use_bundled = (getattr(host, "_cspect_from_downloads", False)
                       and cspect_exe and os.path.isfile(cspect_exe))
        # The path is normalised (unquoted) when loaded, but strip any
        # stray surrounding quotes defensively before os.path work:
        # os.path.abspath() on a string starting with '"' treats it as a
        # relative path and prepends the cwd, yielding a bogus value like
        # <cwd>\"C:\temp\img". Re-quote only the final path below (the
        # -mmc= argument goes through the shell, so spaces need quoting).
        img_path = (host.right_disk_image_path or "").strip().strip('"')
        # Past the guard above only an autostart launch can still hold a
        # missing image; it does not need one, so drop the switch instead
        # of handing CSpect a path that crashes it (mirrors launch_mame,
        # which blanks its -hard1 the same way).
        if img_path and not os.path.isfile(img_path):
            add_main_log_window(_image_file_missing(img_path))
            img_path = ""
        if use_bundled:
            # CSpect runs from its own folder so its Next ROMs resolve;
            # the working dir then differs from the app dir, so the image
            # path must be absolute.
            cspect_cwd = os.path.dirname(cspect_exe)
            if img_path:
                img_path = os.path.abspath(img_path)
        else:
            cspect_cwd = None
        # With an image, -mmc mounts it as the SD card exactly as always. With
        # none (running a downloaded file on its own), the switch is left out
        # altogether rather than passed empty — "-mmc=" with no value is an
        # argument CSpect has to make sense of, and there is nothing to mount.
        mmc_path = f'"{img_path}"' if img_path else ""
        if mmc_path:
            cspect_arguments += " -mmc=" + mmc_path + " "

        # Auto-start file: a HOST path, appended as CSpect's trailing
        # argument. It is made absolute because CSpect may run from its
        # own folder (the bundled itch.io copy does), and always quoted —
        # this goes through the shell and Next files live under paths with
        # spaces often enough.
        if isinstance(autostart_file, str) and autostart_file.strip():
            _auto = os.path.abspath(autostart_file.strip().strip('"'))
            cspect_arguments += f'"{_auto}" '

        # ---- RS232 ESP emulation for CSpect (9.7.58) --------------------
        # CSpect has no serial switch to point at the ESP emulation the way
        # MAME's -bitb is, but it loads plugins: UARTRS232.dll (source in
        # extra/UARTRS232/, carried by zxnu_cspect_esp) takes the Next's ESP
        # UART ports and connects them to the SAME espemu worker MAME uses,
        # as one more session of it. Settings -> "RS232 ESP Emulation
        # (CSpect)" makes this launch (1) put the plugin beside CSpect.exe,
        # (2) reuse or start the worker and (3) hand the plugin its endpoint
        # in the environment.
        #
        # The environment variable is set on EVERY launch, "off" included:
        # a plugin left in the folder by an earlier launch would otherwise
        # decide for itself (it joins any emulation that answers), and the
        # toggle would not mean what it says. That is also why the DLL is
        # never removed again - and why an installed UARTReplacement (a
        # REAL ESP on a serial port) needs no handling here: UARTRS232
        # answers the UART first when told to be active and registers
        # nothing when told "off", so the toggle switches between the two.
        _esp_server = None
        _esp_endpoint = ""
        if cspect_rs232_esp_enabled(configuration_dictionary):
            # The folder CSpect will be RUN from: the detected executable's,
            # else - a bare "CSpect.exe" handed to the shell - the working
            # directory when a copy sits there (where cmd.exe looks first,
            # and the only place "mono CSpect.exe" looks), else the PATH's.
            _plugin_dir = ""
            if cspect_exe and os.path.isfile(cspect_exe):
                _plugin_dir = os.path.dirname(os.path.abspath(cspect_exe))
            elif os.path.isfile("CSpect.exe"):
                _plugin_dir = os.getcwd()
            else:
                _found = shutil.which("CSpect.exe")
                if _found:
                    _plugin_dir = os.path.dirname(os.path.abspath(_found))
            if cspect_esp_blocker(cspect_default_params) == BLOCKED_BY_COM:
                add_main_log_window(ui_tr_now(
                    "RS232 ESP: the CSpect launch parameters contain -com "
                    "(a real ESP on a serial port), so the RS232 ESP "
                    "emulation is not used for this launch."))
            elif not _plugin_dir:
                add_main_log_window(ui_tr_now(
                    "RS232 ESP: CSpect's folder could not be found, so the "
                    "UARTRS232 plugin was not installed; CSpect starts "
                    "without the RS232 ESP emulation."))
            else:
                _verdict, _detail = deploy_plugin(_plugin_dir)
                logging.info("UARTRS232 plugin in %s: %s (%s)",
                             _plugin_dir, _verdict, _detail)
                if _verdict == DEPLOY_FAILED and not plugin_installed(_plugin_dir):
                    add_main_log_window(ui_tr_now(
                        "RS232 ESP: the UARTRS232 plugin could not be "
                        "copied into {folder} ({error}); CSpect starts "
                        "without the RS232 ESP emulation.").format(
                            folder=_plugin_dir, error=_detail))
                else:
                    # A DEPLOY_FAILED with a build already there (a folder
                    # that became read-only) still launches: any build of
                    # the plugin reads the same two variables.
                    if _verdict in (DEPLOY_INSTALLED, DEPLOY_UPDATED):
                        add_main_log_window(ui_tr_now(
                            "RS232 ESP: the UARTRS232 plugin {version} was "
                            "installed in the CSpect folder {folder}.").format(
                                version=plugin_version(), folder=_plugin_dir))
                    _esp_server = _start_esp_emulation("CSpect")
                    if _esp_server is not None:
                        _esp_endpoint = cspect_esp_endpoint(_esp_server.port)
                        add_main_log_window(ui_tr_now(
                            "RS232 ESP: CSpect uses the RS232 ESP emulation "
                            "on port {port} through the UARTRS232 plugin. "
                            "That link has no baud rate, so .sync5 and ZX "
                            "Next Remote connect at every speed (slow, "
                            "default and fast).").format(
                                port=_esp_server.port))
                        if uart_replacement_installed(_plugin_dir):
                            add_main_log_window(ui_tr_now(
                                "RS232 ESP: the UARTReplacement plugin is "
                                "installed in this CSpect folder too. "
                                "UARTRS232 takes the UART for this launch; "
                                "untick the CSpect RS232 ESP emulation in "
                                "Settings to use the real ESP instead."))
        _esp_env = cspect_esp_environment(
            _esp_endpoint, verbose=_esp_emulation_verbose())

        # The command that will actually be invoked: the bundled itch.io
        # copy by absolute path, otherwise the CSpect.exe resolved from the
        # app directory / PATH (prefixed with mono on macOS/Linux).
        if platform.system() == "Windows":
            cspect_executable = f'"{cspect_exe}"' if use_bundled else "CSpect.exe"
        else:
            cspect_executable = f'mono "{cspect_exe}"' if use_bundled else "mono CSpect.exe"
            # Inside the Flatpak sandbox there is no mono — delegate the
            # launch to the host through the Flatpak portal, exactly like
            # the MAME launch (mame_flatpak_command): every involved path
            # (CSpect under ~/.var/app, the cwd, the -mmc image) is a real
            # host path, so the host-side mono resolves them unchanged.
            if os.environ.get("FLATPAK_ID"):
                # flatpak-spawn starts the host process with the HOST's
                # environment, so the plugin's variables ride as --env.
                _flatpak_env = cspect_esp_flatpak_env_args(_esp_env)
                cspect_executable = ("flatpak-spawn --host "
                                     + (_flatpak_env + " " if _flatpak_env else "")
                                     + cspect_executable)

        logging.info(f"CSpect executable: {cspect_executable}")
        add_main_log_window(f"CSpect executable: {cspect_executable}")
        logging.info(f"Cspect start with arguments: {cspect_arguments}")
        add_main_log_window(f"Cspect start with arguments: {cspect_arguments}")

        # Started in the BACKGROUND (9.7.51). This was a blocking
        # subprocess.run on the UI thread: cmd.exe /c waits for the
        # console-subsystem CSpect.exe, so the window sat "Not Responding"
        # for as long as CSpect ran (reported 2026-10-19), and nothing a
        # NextSync session needed from the UI thread could run either - the
        # Remote Explorer's relisten after a Next hung up among them. The
        # command string is EXACTLY the one run() was given, so the shell
        # still splits the launch parameters and the Popen handle is the
        # shell, which waits for CSpect: see cspect_popen_kwargs.
        _cmd = cspect_executable + " " + cspect_arguments
        _popen_kwargs = cspect_popen_kwargs(cspect_cwd)
        _popen_kwargs["env"] = _esp_env
        try:
            cspect_proc = subprocess.Popen(_cmd, **_popen_kwargs)
        except (OSError, ValueError) as ex:
            logging.exception("could not start CSpect")
            # This launch never took its reference on the ESP worker: take
            # it down only when nothing else is using it (as launch_mame).
            if _esp_server is not None and host._esp_emu_users == 0:
                _stop_esp_emulation()
            _emulator_launch_failed("CSpect", ui_tr_now(
                "ERROR: Failed to launch CSpect: {error}").format(error=ex))
            return
        _started = time.monotonic()
        # Which emulator this process is, for anything that lists the record
        # below (the MCP server's emulator_processes). Said by the launcher
        # that started it: the command line cannot be asked - see launch_mame.
        cspect_proc.zxnu_emulator = "CSpect"

        # The image this CSpect holds, for as long as it runs. The UI used
        # to be frozen for exactly that long, which is what made a record
        # unnecessary; it is live now, so the same record MAME has always
        # had stands in: _image_busy_reason greys every launch surface on
        # it, the launch gate above refuses a second emulator (a double
        # click included), and _image_write_blocker refuses hdfmonkey writes.
        # Appended only once Popen succeeded and never removed by hand -
        # _image_held_by_us prunes it through poll().
        _held_image = img_path if mmc_path else ""
        _held_key = _image_state_key(_held_image) if _held_image else ""
        if _held_key:
            host._images_held_by_us.setdefault(_held_key, []).append(cspect_proc)
        # The port CSpect's own MCP server was asked for (0 = none), read by
        # the app's MCP server when it lists the emulators it started.
        cspect_proc.zxnu_mcp_port = _mcp_port if _mcp_arg else 0
        # This CSpect runs with the ESP worker wired in: take a reference,
        # dropped when it exits (_on_cspect_finished). The LAST emulator out
        # stops the worker - a MAME or another CSpect may share it.
        cspect_proc.zxnu_esp_port = _esp_server.port if _esp_server is not None else 0
        if _esp_server is not None:
            host._esp_emu_users += 1
            if host._esp_emu_users > 1:
                add_main_log_window(ui_tr_now(
                    "RS232 ESP emulation: {count} emulators are now sharing "
                    "it (port {port}).").format(
                        count=host._esp_emu_users, port=_esp_server.port))
        _refresh_emulator_launchability()

        cspect_signals = CSpectProcessSignals()
        _run = {"tail": collections.deque(maxlen=CSPECT_OUTPUT_TAIL_LINES),
                "elapsed": 0.0, "lines": 0, "first_error": ""}

        def _on_cspect_finished(return_code, _sig=cspect_signals):
            host._cspect_signals_live.discard(_sig)
            # Done HERE, not in a second slot: this slot drops the last
            # reference to the signals object, and a slot connected after
            # it would be betting on that object outliving its own event.
            if _esp_server is not None:
                _release_esp_emulation(_esp_server)
            elapsed = _run.get("elapsed", 0.0)
            tail = list(_run.get("tail", ()))
            kind = cspect_exit_kind(return_code, elapsed,
                                    program_known=bool(use_bundled))
            logging.info(f"CSpect exited with code "
                         f"{describe_exit_code(return_code)} after "
                         f"{elapsed:.1f} s ({kind}).")
            add_main_log_window(ui_tr_now(
                "CSpect exited with code {code}.").format(code=return_code))
            if kind != "ok":
                # The output is the only account of WHY; it stays English,
                # it is CSpect's (or the shell's, or mono's) own words. A
                # .NET/mono trace puts the exception FIRST and its frames
                # after, so a long one pushes the message out of the tail:
                # the first such line is kept apart and shown ahead of it.
                shown = list(tail)
                first = _run.get("first_error", "")
                if first and first not in shown:
                    shown = [first, "…"] + shown
                for line in shown:
                    add_main_log_window(f"CSpect: {line}")
                # The file log already holds the output when the run printed
                # no more than its head copy; past that, it gets the tail too,
                # or a chatty session that crashed leaves no trace on disk.
                if _run.get("lines", 0) > CSPECT_OUTPUT_LOG_LINES:
                    for line in shown:
                        logging.error(f"CSpect: {line}")
            _windows = platform.system() == "Windows"
            if kind == "not-found":
                logging.error("CSpect could not be started: the shell did "
                              f"not find it ({describe_exit_code(return_code)}).")
                # On Linux/macOS a 127/126 names mono at least as often as
                # CSpect.exe, so the mono advice IS the failure message there.
                _emulator_launch_failed("CSpect", ui_tr_now(
                    "ERROR: CSpect.exe is not present in the same local "
                    "directory as zx-next-unite. Please install it from "
                    "http://cspect.org") if _windows else ui_tr_now(
                    "On MacOS and Linux mono is required as it runs under "
                    "it. Please make sure mono is installed."))
            elif kind == "early":
                logging.error("CSpect stopped right after starting: "
                              f"{describe_exit_code(return_code)}")
                _emulator_launch_failed("CSpect", ui_tr_now(
                    "CSpect stopped right after starting (exit code "
                    "{code}).").format(code=describe_exit_code(return_code)))
            elif kind == "error":
                logging.error("CSpect ended with an error: "
                              f"{describe_exit_code(return_code)}")
                add_main_log_window(ui_tr_now(
                    "CSpect ended with an error (exit code {code}).").format(
                        code=describe_exit_code(return_code)))
            if kind in ("not-found", "early") and not _windows:
                logging.error("On MacOS and Linux mono is required as it runs under it. Please make sure mono is installed.")
                if kind == "early":    # not-found already said it, as the toast
                    add_main_log_window(ui_tr_now(
                        "On MacOS and Linux mono is required as it runs "
                        "under it. Please make sure mono is installed."))
                if os.environ.get("FLATPAK_ID"):
                    add_main_log_window(ui_tr_now(
                        "Running as a Flatpak: mono must be installed on "
                        "the HOST system — the launch is delegated there "
                        "via flatpak-spawn."))
            # This CSpect has let go of its image: re-probe THAT image and
            # re-gate, so the launch surfaces come back now rather than at
            # the next thing that happens to ask. The image this launch
            # mounted, never right_disk_image_path - the image box is no
            # longer locked while CSpect runs, so it may name another image.
            if _held_image:
                _probe_image_write_access(_held_image)
            _refresh_emulator_launchability()

        cspect_signals.finished.connect(_on_cspect_finished, Qt.QueuedConnection)
        # Kept alive until its finished signal is delivered - a SET, as for
        # MAME, because several CSpects can run at once on different images.
        if not hasattr(host, "_cspect_signals_live"):
            host._cspect_signals_live = set()
        host._cspect_signals_live.add(cspect_signals)

        def _read_cspect_output(proc, signals):
            """Drain CSpect's output to EOF, then wait, then report.

            A plain daemon thread, never a QRunnable: the app's exit waits
            for the global thread pool, so a pool task would keep Unite from
            closing until CSpect did. Draining is not optional - a pipe left
            full blocks CSpect's next write - so a line that fails to decode
            or log is skipped, never allowed to end the loop.
            """
            logged = 0
            try:
                stream = proc.stdout
                if stream is not None:
                    for raw in iter(lambda: stream.readline(65536), b""):
                        try:
                            line = decode_console_line(raw)
                            if not line:
                                continue
                            _run["tail"].append(line)
                            _run["lines"] += 1
                            if not _run["first_error"]:
                                low = line.lower()
                                if "exception" in low or "fatal" in low:
                                    _run["first_error"] = line
                            if logged < CSPECT_OUTPUT_LOG_LINES:
                                logging.info(f"CSpect: {line}")
                                logged += 1
                        except Exception:
                            pass
            except Exception:
                logging.exception("reading CSpect output")
            finally:
                try:
                    proc.wait()
                except Exception:
                    logging.exception("waiting for CSpect")
                _run["elapsed"] = time.monotonic() - _started
                signals.finished.emit(proc.returncode
                                      if proc.returncode is not None else -1)

        threading.Thread(target=_read_cspect_output,
                         args=(cspect_proc, cspect_signals),
                         name="cspect-output", daemon=True).start()
        # The process, for a programmatic caller (the MCP server's
        # emulator_start, 9.7.57); None on every refusal above. Qt ignores a
        # slot's return value, so the buttons and the strips see no change.
        return cspect_proc


    def launch_mame(autostart_file=None, card_path=None):
        """Boot the Next in MAME with the selected image as its hard disk.

        *autostart_file* optionally names a .nex for NextZXOS to start once
        it has booted (9.7.55, see ``MAME_NEXT_CARD_STAGING_DIR`` in
        zxnu_config): a HOST path, which is put onto the card first unless
        *card_path* says where on the card that same file already is (the
        SD Card tab knows: it was just uploaded there, or it was extracted
        from there). A generated autoboot script then types the CD and
        .nexload at NextZXOS's Command Line.

        The Launch MAME button connects straight to this function, so Qt hands
        the parameter its ``clicked(checked)`` bool — hence the isinstance()
        guard below rather than a bare truth test.
        """
        # Launching MAME boots the Next with the selected HDF as its hard
        # disk and never calls hdfmonkey, so gate on a real image file being
        # selected rather than on right_disk_image_explorer_content (the
        # hdfmonkey-produced listing, which is empty when hdfmonkey is
        # missing) — otherwise MAME could never be launched without hdfmonkey.
        _sel_image = host.imageinput.currentText().strip().strip('"')
        # Unlike CSpect, MAME needs the image for a FILE too: its Next boots
        # the firmware and NextZXOS from the card (with none, the firmware
        # stalls at power-on), and NextZXOS is what starts the file.
        _has_autostart = isinstance(autostart_file, str) and bool(autostart_file.strip())
        if not (_sel_image and os.path.isfile(_sel_image)):
            # Different failures: nothing chosen at all, or a choice whose
            # file has since gone. The second names the path — the combo
            # still shows it, so "select a valid image" reads as a
            # contradiction.
            if _sel_image:
                _why = _image_file_missing(_sel_image)
            elif _has_autostart:
                _why = _mame_file_needs_image()
            else:
                _why = ui_tr_now(
                    "Select a valid ZX Spectrum Next disk image (.img/.hdf) "
                    "before launching MAME.")
            _emulator_launch_failed("MAME", _why)
            return

        # As for CSpect: the image may already be held by a running
        # emulator, and MAME's own failure mode is worse than an error - it
        # can fall back to mounting the disk READ-ONLY, so the session looks
        # fine until the first write is silently lost.
        if _sel_image and not _reprobe_and_regate(_sel_image, announce=True):
            _emulator_launch_failed("MAME", _image_busy_message(_sel_image))
            return

        # Flatpak mode (Linux) launches `flatpak run org.mamedev.MAME …`
        # instead of a local binary, so a detected executable isn't required
        # there — Flatpak provides MAME itself.
        _flatpak = host._mame_flatpak_enabled()
        mame_path = getattr(host, "_mame_executable_path", None)
        if not _flatpak and not mame_path:
            logging.error("MAME executable not found on PATH. Cannot launch MAME.")
            _emulator_launch_failed("MAME", ui_tr_now(
                "ERROR: MAME executable not found on PATH. Cannot launch MAME."))
            return

        # Pull the (possibly user-customised) command line from the cfg file,
        # falling back to the built-in default. The literal placeholder
        # {MAME_EXECUTABLE_NAME} is resolved to the detected executable.
        mame_parameters = configuration_dictionary.get(
            SETTING_MAME_COMMAND_LINE_PARAMETERS, MAME_DEFAULT_COMMAND_LINE
        )
        if not mame_parameters:
            mame_parameters = MAME_DEFAULT_COMMAND_LINE
        mame_parameters = mame_parameters.replace("{MAME_EXECUTABLE_NAME}", "").strip()

        # The ROM/system (e.g. "tbblue") is picked by the user in the Settings
        # tab and stored separately; it is inserted right after the executable.
        mame_rom = configuration_dictionary.get(
            SETTING_MAME_ROM_CHOICE, MAME_ROM_CHOICE[0]
        ).strip()
        if not mame_rom:
            mame_rom = MAME_ROM_CHOICE[0]

        # Build: mame + <rom> + MAME_COMMAND_LINE_PARAMETERS + "-hard1" + image
        # The image path is wrapped in double quotes in the combo box; strip
        # them so it is a valid command-line argument. MAME runs from its own
        # install directory (see below), so resolve the image to an absolute
        # path to keep relative paths working. The "-hard1 <image>" pair is
        # appended last so the image is always the final argument.
        # Only a real image file becomes -hard1. Before the auto-start case this
        # was guaranteed by the early return above; now the function can get
        # this far with the combo holding nothing (or a stale path), and
        # "-hard1 <not a file>" is a fatal error in MAME rather than a no-op.
        mame_image = host.imageinput.currentText().strip().strip('"')
        mame_image = os.path.abspath(mame_image) if (
            mame_image and os.path.isfile(mame_image)) else ""
        # Drop any aspect/mouse/joystick options from the (editable) params —
        # these are now controlled by the MAME group combos and appended
        # below, so they must not be duplicated or conflict. The launcher
        # prefix is either the detected binary or the Flatpak run command.
        _param_tokens = strip_mame_combo_options(shlex.split(mame_parameters))
        _launch_prefix = (list(mame_flatpak_command()) if _flatpak
                          else [mame_path])
        mame_argv = _launch_prefix + [mame_rom] + _param_tokens

        # Append the per-launch combo options (aspect / mouse / joystick) so
        # the UI selections are authoritative regardless of the params string.
        for _mame_combo, _mame_opts in (
            (getattr(host, "mame_aspect", None), MAME_ASPECT),
            (getattr(host, "mame_sound", None), MAME_SOUND),
            (getattr(host, "mame_mouse", None), MAME_MOUSE),
            (getattr(host, "mame_joystick", None), MAME_JOYSTICK),
            (getattr(host, "mame_esc", None), MAME_ESC),
        ):
            if _mame_combo is None:
                continue
            # By index, not label — the combo shows a translated one.
            _mame_arg = emulator_option_argument(
                _mame_opts, _mame_combo.currentIndex())
            if _mame_arg:
                mame_argv += shlex.split(_mame_arg)

        # Flatpak MAME is sandboxed and has no roms/ next to a binary, so the
        # user's rom directory is passed explicitly as -rompath (before the
        # -hard1 image, which must stay last).
        if _flatpak:
            _rompath = (configuration_dictionary.get(
                SETTING_MAME_FLATPAK_ROMPATH, "") or "").strip()
            if not _rompath:
                _rompath = default_mame_flatpak_rompath()
            mame_argv += ["-rompath", _rompath]

        # Autostart file: NextZXOS starts it from the card once it has booted
        # (never -snapshot, which loads at power-on, under the firmware - see
        # MAME_NEXT_CARD_STAGING_DIR in zxnu_config). The autoboot pair goes
        # before -hard1 so the image stays the final argument.
        if _has_autostart:
            _auto = os.path.abspath(autostart_file.strip().strip('"'))
            if not _auto.lower().endswith(".nex"):
                add_main_log_window(ui_tr_now(
                    "MAME cannot load {name} directly; starting MAME without "
                    "it.").format(name=os.path.basename(_auto)))
            else:
                _script = _nextzxos_autostart_script(
                    _auto, card_path, mame_image, _flatpak)
                if not _script:
                    return
                # The script owns MAME's autoboot for this launch: one typed
                # into the parameters box would replace it (or type into
                # the Command Line alongside it).
                mame_argv, _dropped = strip_mame_autoboot_options(mame_argv)
                if _dropped:
                    add_main_log_window(ui_tr_now(
                        "MAME parameters: {options} left out of this launch - "
                        "the file is started by ZX-Next-Unite's own autoboot "
                        "script.").format(options=", ".join(_dropped)))
                mame_argv += ["-autoboot_delay", "0", "-autoboot_script", _script]

        if mame_image:
            mame_argv += [MAME_HARD_DISK_PARAMETER, mame_image]

        # The Next's ESP card (Settings "RS232 ESP Emulation (Mame)"). Two
        # cards can fill MAME's rs232_esp slot, and the launcher picks one
        # per launch (9.7.48; see the MAME_ESP_* block in zxnu_config):
        #
        #   esp8266_at  MAME's own ESP8266 AT card (the ZX Spectrum Next
        #               MAME fork since October 2026). It does the AT
        #               dialect and the real networking INSIDE MAME and its
        #               serial rate follows the dot's AT+UART_CUR up to
        #               2 Mbaud, so every .sync5 speed connects. Nothing
        #               on this PC is involved: no proxy, no -bitb.
        #   null_modem  the bitbanger card espemu sits behind. Its baud is
        #               pinned by MAME's Machine Configuration (115200 at
        #               most) while the Next's UART in MAME has always
        #               followed its prescaler, so the dot's fast rates
        #               ended in "No fast esp" - slow only.
        #
        # The installed MAME is ASKED ("-listslots <machine>", cached per
        # binary): the built-in card when it is offered, the proxy path
        # otherwise - a stock MAME, a Flatpak MAME or a build predating
        # the card keep today's launch byte for byte, and an unanswered
        # probe counts as "not offered" (a wrong esp8266_at is a MAME that
        # refuses to start; a wrong null_modem still connects at slow).
        # A hand-typed "-rs232_esp <card>" in the MAME parameters box is
        # an explicit choice and wins when this build offers that card;
        # -bitb copies are always stripped (re-added with the live port on
        # the proxy path, an unknown option on the other). Toggle OFF
        # leaves a manual setup alone, as before.
        #
        # PROXY PATH: stand the AT proxy up FIRST (the bind is synchronous,
        # so MAME's -bitb connect cannot race it), then hand MAME the
        # bitbanger arguments. A proxy already running for an earlier MAME
        # is REUSED: it accepts this emulator as a second session, so two
        # MAMEs on two disk images both get network. The port written into
        # -bitb is the one the server ACTUALLY listens on, which can differ
        # from the setting when a live worker is being shared. If the proxy
        # cannot bind, MAME starts WITHOUT the arguments - a wire to nowhere
        # would just hang the Next software's ESP probes.
        _esp_server = None
        _esp_card = ""
        if _esp_emulation_enabled():
            _typed = mame_typed_esp_card(mame_argv)
            _slots = _mame_slot_options(_launch_prefix, mame_rom)
            _esp_card, _why = choose_mame_esp_card(
                None if _slots is None else _slots.get(MAME_ESP_SLOT, []),
                _typed)
            if _why == "typed":
                add_main_log_window(ui_tr_now(
                    "RS232 ESP: the MAME parameters name the '{card}' card, "
                    "so that one is used.").format(card=_esp_card))
            elif _why == "typed-missing":
                add_main_log_window(ui_tr_now(
                    "RS232 ESP: the MAME parameters ask for the '{card}' "
                    "card, which this MAME build does not offer; the card "
                    "is picked automatically instead.").format(card=_typed))
            elif _why == "typed-unsupported":
                add_main_log_window(ui_tr_now(
                    "RS232 ESP: the MAME parameters name the '{card}' card, "
                    "which this toggle does not wire (only esp8266_at and "
                    "null_modem are); the card is picked automatically "
                    "instead.").format(card=_typed))
            logging.info("RS232 ESP card for %s: %s (%s; offered: %s)",
                         mame_rom, _esp_card, _why,
                         None if _slots is None else _slots.get(MAME_ESP_SLOT))
            if _esp_card == MAME_ESP_CARD_BUILTIN:
                mame_argv = mame_esp_launch_tokens(mame_argv, MAME_ESP_CARD_BUILTIN)
                # The verbose checkbox has no Unite trace to switch on
                # here - the card logs through MAME's own -verbose, whose
                # lines the stdout reader below already relays as "MAME:".
                if _esp_emulation_verbose() and "-verbose" not in mame_argv:
                    mame_argv.append("-verbose")
                add_main_log_window(ui_tr_now(
                    "RS232 ESP: MAME's built-in ESP8266 card is in use "
                    "('-rs232_esp esp8266_at'). It follows the Next's UART "
                    "speed, so .sync5 and ZX Next Remote connect at every "
                    "speed (slow, default and fast); the RS232 ESP emulation "
                    "is not started."))
            else:
                _esp_server = _start_esp_emulation()
                if _esp_server is not None:
                    mame_argv = mame_esp_launch_tokens(
                        mame_argv, MAME_ESP_CARD_PROXY, _esp_server.port)

        # Executable that will actually be invoked: the detected MAME binary,
        # or the Flatpak run command when Flatpak mode is enabled.
        _mame_executable = " ".join(mame_flatpak_command()) if _flatpak else mame_path
        logging.info(f"MAME executable: {_mame_executable}")
        add_main_log_window(f"MAME executable: {_mame_executable}")
        logging.info(f"MAME start with arguments: {mame_argv}")
        add_main_log_window(f"MAME start with arguments: {' '.join(mame_argv)}")

        # Launch MAME with its stdout/stderr captured so we can surface any
        # startup error (bad ROM path, missing media, invalid option, etc.)
        # in the log window. The process itself runs in its own session/group
        # so it is detached from the app, and a daemon reader thread drains
        # the pipe without blocking the UI.
        #
        # MAME loads its support files (bgfx shaders, hash/, roms/) relative
        # to its own install directory, so run it from there; otherwise it
        # exits immediately when those files cannot be found. A Flatpak launch
        # is self-contained (its support files live inside the sandbox), so no
        # working directory is imposed there.
        mame_cwd = None if _flatpak else (os.path.dirname(mame_path) or None)
        # Per-LAUNCH, not per-app: several MAMEs can run at once (each on
        # its own disk image), so the missing-boot-ROM flag lives in a
        # cell this launch's two handlers share instead of on host, where
        # a second launch would clear the first one's verdict. The host
        # attribute is still mirrored for anything else that reads it.
        _launch_state = {"missing_files": False}
        host._mame_missing_files = False
        # The image this launch will hold, for as long as it holds it. On
        # Windows the probe would find it anyway; on Linux/macOS (native or
        # either Flatpak mode) this record is the ONLY way the app can
        # know, because POSIX lets a second emulator open the same file and
        # quietly corrupt the FAT. Appended only once Popen has succeeded,
        # so a launch that raises never leaks one, and never released by
        # hand: _image_held_by_us prunes it through poll().
        _held_key = host._image_state_key(mame_image) if mame_image else ""
        try:
            if platform.system() == "Windows":
                # CREATE_NEW_PROCESS_GROUP (0x200) detaches MAME from the app.
                # gui_app=True keeps CREATE_NO_WINDOW (so MAME's own console
                # doesn't flash while we capture its stdout) but drops the
                # SW_HIDE STARTUPINFO — otherwise MAME's emulator window would
                # inherit that hidden show-state and open invisible.
                mame_proc = subprocess.Popen(
                    mame_argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    close_fds=True,
                    cwd=mame_cwd,
                    **subprocess_no_window_kwargs(extra_flags=0x00000200, gui_app=True),
                )
            else:
                mame_proc = subprocess.Popen(
                    mame_argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    close_fds=True,
                    cwd=mame_cwd,
                    start_new_session=True,
                )
        except Exception as ex:
            logging.error(f"ERROR: Failed to launch MAME: {ex}")
            # This launch never took its reference (that happens below,
            # once MAME is actually running), so only take the worker
            # down when nothing else is using it - another MAME may well
            # be mid-transfer through it.
            if _esp_server is not None and host._esp_emu_users == 0:
                _stop_esp_emulation()
            _emulator_launch_failed("MAME", ui_tr_now(
                "ERROR: Failed to launch MAME: {error}").format(error=ex))
            return
        # Which emulator this process is, for anything that lists the record
        # below (the MCP server's emulator_processes). The launcher says it,
        # because the command line cannot be asked: the stock NextZXOS images
        # are named cspect-next-*.img, so a MAME booting one carries "cspect"
        # in its own arguments and was listed as CSpect (found 2026-11-05).
        mame_proc.zxnu_emulator = "MAME"
        if _held_key:
            host._images_held_by_us.setdefault(_held_key, []).append(mame_proc)
            _refresh_emulator_launchability()

        # Marshal captured output back to the UI thread via queued signals
        # (Qt widgets must only be touched from the main thread).
        mame_signals = MameProcessSignals()

        def _on_mame_output(line):
            add_main_log_window(f"MAME: {line}")
            # Detect the "boot ROM missing" fatal error so the finished
            # handler can point the user at the manual TBBLUE step. Runs on
            # the UI thread (queued) before _on_mame_finished (see the reader
            # below: outputs are emitted, then 'finished' in a finally).
            if "required files are missing" in line.lower():
                _launch_state["missing_files"] = True
                host._mame_missing_files = True

        mame_signals.output.connect(_on_mame_output, Qt.QueuedConnection)

        def _on_mame_finished(return_code):
            add_main_log_window(ui_tr_now(
                "MAME exited with code {code}.").format(code=return_code))
            logging.info(f"MAME exited with code {describe_exit_code(return_code)}.")
            # This MAME has let go of its disk image. Drop the reference and
            # re-probe, so the launch affordances come back the moment the
            # last holder exits instead of staying greyed until the user
            # re-picks the image by hand.
            if _held_key:
                # The process object prunes itself (_image_held_by_us polls
                # it), so there is nothing to decrement here - just re-probe
                # and re-gate so the buttons come back at once rather than
                # at the next thing that happens to ask.
                if mame_image:
                    _probe_image_write_access(mame_image)
                _refresh_emulator_launchability()
            # MAME aborts when the ZX Spectrum Next boot ROM (TBBLUE, e.g.
            # boot-30204.bin) is absent — a manual step the auto-install
            # deliberately leaves to the user. Point them at the repo's own
            # guide to building tbblue.zip (MAME_ROM_HOWTO_URL): the wiki's
            # copy predates the final v3.02.04 pair the guide packages.
            if _launch_state["missing_files"]:
                add_main_log_window(ui_tr_now(
                    "MAME can't start: the ZX Spectrum Next boot ROM (TBBLUE) "
                    "is missing. This step is manual — see {url} for how to "
                    "build tbblue.zip. Put that file into MAME's roms folder "
                    "(downloads\\mame\\roms) — DON'T extract it — and try "
                    "again. You must provide a legally acquired, licensed "
                    "ROM.").format(url=MAME_ROM_HOWTO_URL))
                logging.warning(
                    "MAME launch failed: TBBLUE boot ROM missing. See "
                    f"{MAME_ROM_HOWTO_URL}")
                try:
                    host._show_toast(
                        "⚠  MAME needs the Next boot ROM",
                        ui_tr_now(
                            "MAME can't run without the TBBLUE boot ROM — "
                            "a manual step.\r\nHow to build tbblue.zip: {url}"
                            "\r\nPut tbblue.zip into MAME's roms folder "
                            "(downloads\\mame\\roms) — DON'T extract it."
                            "\r\nUse only a legally acquired, licensed "
                            "ROM.").format(url=MAME_ROM_HOWTO_URL),
                        variant="yellow", duration_ms=12000)
                except Exception:
                    pass

        mame_signals.finished.connect(_on_mame_finished, Qt.QueuedConnection)
        if _esp_server is not None:
            # This MAME is now running with the proxy wired in: take a
            # reference, and drop it when the emulator exits. The LAST
            # emulator out stops the worker; while others are still
            # running it must stay up, wire and all.
            host._esp_emu_users += 1
            if host._esp_emu_users > 1:
                add_main_log_window(ui_tr_now(
                    "RS232 ESP emulation: {count} emulators are now sharing "
                    "it (port {port}).").format(
                        count=host._esp_emu_users, port=_esp_server.port))

            def _esp_stop_on_exit(_code, _srv=_esp_server):
                _release_esp_emulation(_srv)
            mame_signals.finished.connect(_esp_stop_on_exit,
                                          Qt.QueuedConnection)
        # Keep a reference so the signals object is not garbage-collected
        # while the reader thread is still running. A SET, not one slot:
        # with several MAMEs running, a single attribute would drop the
        # previous launch's object the moment the next one started. Each
        # entry is discarded when its emulator exits.
        if not hasattr(host, "_mame_signals_live"):
            host._mame_signals_live = set()
        host._mame_signals_live.add(mame_signals)
        mame_signals.finished.connect(
            lambda _c, _s=mame_signals: host._mame_signals_live.discard(_s),
            Qt.QueuedConnection)
        host._mame_signals = mame_signals     # the most recent one

        threading.Thread(
            target=_read_mame_output,
            args=(mame_proc, mame_signals),
            name="mame-output",
            daemon=True,
        ).start()
        # The process, for a programmatic caller (the MCP server's
        # emulator_start, 9.7.57); None on every refusal above.
        return mame_proc

    # ── Automatic MAME install (64-bit Windows) ──────────────────────────
    # When MAME isn't on PATH, the SD-card tab shows an "Install MAME" button
    # instead of a disabled "Launch Mame". It detects the latest official
    # release on GitHub, downloads the self-extracting Windows binary for this
    # CPU (x64/arm64) and unpacks it into downloads/mame — no external 7-Zip
    # or extra Python dependency needed (the SFX extracts silently with
    # "-o<dir> -y"). The download/extract runs on the thread pool so the UI
    # stays responsive; only the small "latest release" JSON is fetched inline.
    def _fetch_latest_mame_asset(arch):
        """Query the MAME 'latest release' API and return
        (tag, asset_name, download_url, size_bytes) for this architecture's
        Windows self-extractor. Raises on network error or when no matching
        asset exists (GitHub's API requires a User-Agent header)."""
        req = urllib.request.Request(
            MAME_GITHUB_LATEST_RELEASE_API,
            headers={"User-Agent": ZXART_USER_AGENT,
                     "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            release = json.loads(resp.read().decode("utf-8", "replace"))
        picked = select_mame_release_asset(release, arch)
        if not picked:
            raise RuntimeError(
                f"the latest MAME release has no Windows {arch} build.")
        # Also carry the release "what's changed" notes so the prompts can
        # show them (like the ZX Next Unite self-update prompt).
        return (*picked, str(release.get("body") or "").strip())

    def _fetch_mame_releases(arch):
        """Query the MAME releases list and return the recent releases that
        ship a Windows build for this architecture, newest first (dicts — see
        select_mame_release_assets). Raises on a network error or when none of
        them carries a matching asset. Fetched inline like the latest-release
        lookup above: it is one small JSON request behind a button press."""
        req = urllib.request.Request(
            f"{MAME_GITHUB_RELEASES_API}?per_page={MAME_RELEASE_FETCH_COUNT}",
            headers={"User-Agent": ZXART_USER_AGENT,
                     "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            releases = json.loads(resp.read().decode("utf-8", "replace"))
        found = select_mame_release_assets(releases, arch)
        if not found:
            raise RuntimeError(
                f"none of the recent MAME releases has a Windows {arch} build.")
        return found

    def _pick_mame_release(releases, title):
        """Let the user choose which MAME release to install, newest
        preselected — the same chooser the itch.io CSpect install shows when
        several versions are downloadable. Returns the chosen release dict, or
        None when cancelled (a lone choice needs no dialog)."""
        if len(releases) == 1:
            return releases[0]
        labels = []
        for entry in releases:
            size = entry.get("size")
            labels.append(
                f"{entry['tag']}  —  {entry['asset_name']}"
                + (f"  ({size / 1048576:.0f} MB)" if size else ""))
        label, ok = QInputDialog.getItem(
            host, title,
            f"{len(releases)} recent MAME releases are available for this "
            "machine.\nChoose the one to download and install\n"
            "(the newest is selected by default):",
            labels, 0, False)
        if not ok or not label:
            return None
        return releases[labels.index(label)]

    def _confirm_and_start_mame_install(release, arch, title):
        """Show the chosen release's size/notes for a final confirmation, then
        hand over to the download+extract worker."""
        size = release.get("size")
        size_txt = f"{size / 1048576:.0f} MB" if size else "about 90 MB"
        box = QMessageBox(host)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(title)
        box.setText(ui_tr_now(
            "MAME release: {tag}\nPackage: {asset} ({arch})\n\n"
            "Download (~{size}) and install it into the downloads folder?\n"
            "Note: the fully extracted install is large (~500 MB).").format(
                tag=release["tag"], asset=release["asset_name"], arch=arch,
                size=size_txt))
        _attach_release_notes(box, release.get("notes"))
        go = box.addButton(ui_tr_now("Download and install"), QMessageBox.AcceptRole)
        box.addButton(ui_tr_now("Cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(go)
        box.exec()
        if box.clickedButton() is not go:
            return
        _start_mame_install(release["tag"], release["asset_name"],
                            release["url"], size, size_txt,
                            sha256=release.get("sha256"))

    def _choose_and_install_mame(title):
        """List the recent MAME releases, let the user pick one and install it.

        Shared by the first-time install button and the update prompt's
        "Choose another release…" escape hatch — the latter is also the way to
        put an older build back and exercise the startup update check."""
        if getattr(host, "_mame_installing", False):
            return
        arch = mame_windows_asset_arch()
        if arch is None:
            QMessageBox.information(
                host, title,
                "Automatic MAME installation is only available on 64-bit "
                "Windows (x64 / arm64).\n\nDownload the official binaries for "
                "your system from:\nhttps://www.mamedev.org/release.html")
            return
        add_main_log_window(ui_tr_now("Listing the available MAME releases…"))
        try:
            releases = _fetch_mame_releases(arch)
        except Exception as e:
            add_main_log_window(ui_tr_now(
                "Could not list the MAME releases: {error}").format(error=e))
            logging.error(f"MAME release listing failed: {e}")
            QMessageBox.warning(
                host, title,
                f"Could not list the available MAME releases.\n\n{e}\n\n"
                "Check your internet connection, or download manually from "
                "https://www.mamedev.org/release.html")
            return
        chosen = _pick_mame_release(releases, title)
        if chosen is None:
            add_main_log_window(ui_tr_now(
                "MAME install ▸ release picker cancelled."))
            return
        _confirm_and_start_mame_install(chosen, arch, title)

    def _mame_install_job(url, asset_name, dest_root, mame_sig,
                          expected_sha256=None):
        """Worker-thread job: download the MAME self-extractor and unpack it.

        Never touches Qt widgets — phase lines and the button's percentage
        are marshalled to the UI via *mame_sig* (queued). Streams the download
        to downloads/mame/<asset>, runs the SFX with '-o<dir> -y' to extract
        in place under the watchdog described at the top of this module,
        deletes the installer and returns the path to the installed mame
        executable. Windows-only (the sole platform with an official
        precompiled MAME binary). The caller keeps *mame_sig* alive for the
        duration."""
        def _phase(msg):
            try:
                mame_sig.status.emit(msg)
            except RuntimeError:
                pass

        def _prog(pct):
            try:
                mame_sig.progress.emit(pct)
            except RuntimeError:
                pass

        os.makedirs(dest_root, exist_ok=True)
        sfx_path = os.path.join(dest_root, asset_name)

        # ── Phase 0: can what is already there actually be replaced? ──
        # The extractor cannot ask (its dialog is hidden), so a locked
        # mame.exe would cost an ~87 MB download and then stall. Both entry
        # points — first install and the startup update offer — come through
        # here, so one check covers them.
        installed_exe = os.path.join(
            dest_root,
            MAME_EXECUTABLE_NAME
            + (".exe" if platform.system() == "Windows" else ""))
        if _mame_file_is_locked(installed_exe):
            raise RuntimeError(
                f"{os.path.basename(installed_exe)} cannot be replaced — it is "
                "running, locked by another program, or read-only. Close MAME "
                "(including any emulator window started from this app) and run "
                "the install again.")

        # A leftover installer from an earlier attempt has to go before the
        # download can reuse its name; an app build without the watchdog below
        # could orphan a still-running extractor, and Windows refuses to open
        # a running image for writing. Falling back to a side-by-side name
        # keeps even a stubborn leftover from blocking the install.
        if os.path.exists(sfx_path):
            try:
                os.remove(sfx_path)
            except OSError:
                logging.exception(
                    f"MAME install: could not remove the stale installer "
                    f"{sfx_path}")
                sfx_path = os.path.join(
                    dest_root, f"{os.getpid()}-{asset_name}")
                _phase("MAME install ▸ The previous installer is still locked; "
                       f"downloading as {os.path.basename(sfx_path)} instead.")

        # ── Phase 1: download ──
        _phase(f"MAME install ▸ Downloading {asset_name} …")
        req = urllib.request.Request(
            url, headers={"User-Agent": ZXART_USER_AGENT})
        with urllib.request.urlopen(req, timeout=60) as resp, \
                open(sfx_path, "wb") as out:
            try:
                total = int(resp.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                total = 0
            read = 0
            while True:
                chunk = resp.read(262144)
                if not chunk:
                    break
                out.write(chunk)
                read += len(chunk)
                if total:
                    _prog(min(98, int(read * 100 / total)))
        _prog(99)
        _phase(f"MAME install ▸ Download finished ({read // 1048576} MB).")

        # ── Phase 1b: verify ── the GitHub API publishes a per-asset
        # SHA-256 digest; check the download against it BEFORE running the
        # self-extractor (it is an executable). No digest published -> log
        # and continue, exactly as before.
        if expected_sha256:
            _phase("MAME install ▸ Verifying the download (SHA-256)…")
            actual = sha256_of_file(sfx_path)
            if actual.lower() != expected_sha256.lower():
                try:
                    os.remove(sfx_path)
                except OSError:
                    pass
                raise RuntimeError(
                    "SHA-256 mismatch on the downloaded MAME installer "
                    f"(expected {expected_sha256[:12]}…, got {actual[:12]}…) "
                    "— refusing to run it. Please retry the download.")
            _phase("MAME install ▸ SHA-256 verified.")
        else:
            _phase("MAME install ▸ No SHA-256 digest published for this "
                   "asset; skipping verification.")

        # ── Phase 2: extract ──
        # MAME's Windows .exe is a 7-Zip self-extractor: "-o<dir> -y" unpacks
        # it silently (verified: no GUI, mame.exe lands at the top of <dir>).
        # It runs under the watchdog documented at the top of this module —
        # a hidden extractor that hits an unwritable file waits on a dialog
        # nobody can see, so progress is sampled instead of blindly waited on.
        _phase("MAME install ▸ Extracting the archive (this can take a moment) …")
        _mame_extract_sfx(sfx_path, dest_root)
        _phase("MAME install ▸ Extraction finished; cleaning up the installer.")
        try:
            os.remove(sfx_path)
        except OSError:
            pass
        return find_mame_in_downloads(
            ZXNU_DATA_ROOT)

    def _on_mame_install_progress(pct):
        try:
            if pct >= 99:
                host.button_install_mame.setText("⬇  Installing MAME… unpacking")
            else:
                host.button_install_mame.setText(f"⬇  Installing MAME… {pct}%")
        except RuntimeError:
            pass

    def _mame_finish_install(detected):
        """Shared post-install success path for both the Windows and Linux
        installers: adopt the freshly installed build with no restart, reveal
        the SD Card tab's MAME launch controls, persist the installed release
        tag (so the startup update check can compare without re-running the
        binary), and log + toast the completion — including the one manual
        step, dropping the TBBLUE boot ROM into MAME's roms folder. The caller
        has already hidden its own install button and confirmed *detected* is
        a real path."""
        host._mame_executable_path = detected
        # An emulator is now usable: if no image is loaded yet, start the
        # yellow hint pulse on the image-picking buttons.
        _start_load_image_hint_animation()
        # ... and both emulator strips gain a tab.
        host._refresh_emulator_strips()
        _installed_tag = getattr(host, "_mame_pending_install_tag", "")
        if _installed_tag:
            configuration_dictionary[SETTING_MAME_INSTALLED_TAG] = _installed_tag
            try:
                save_configuration_file()
            except Exception:
                pass
        try:
            # The MAME group may have been hidden entirely at startup (MAME
            # absent and no installer offered in that tab) — reveal it and its
            # launch controls now that a build is present.
            host.mame_group.setVisible(True)
            host.button_start_mame.setVisible(True)
            # Reveal the MAME option combos, hidden while only an installer
            # button was offered.
            for _mame_combo in (getattr(host, "mame_aspect", None),
                                getattr(host, "mame_sound", None),
                                getattr(host, "mame_mouse", None),
                                getattr(host, "mame_joystick", None),
                                getattr(host, "mame_esc", None)):
                if _mame_combo is not None:
                    _mame_combo.setVisible(True)
            # Now that MAME is present, set the just-revealed group's
            # enabled state (and the launch hint) from the current image.
            _update_mame_controls()
        except RuntimeError:
            pass
        # One manual step remains: MAME needs the ZX Spectrum Next boot ROM
        # (TBBLUE, e.g. boot-30204.bin), which we deliberately don't fetch. It
        # goes in a 'roms' folder next to the mame binary; compute that from
        # the detected path so the hint is right wherever the build unpacked.
        roms_dir = os.path.join(os.path.dirname(detected), "roms")
        add_main_log_window(ui_tr_now(
            "MAME install ▸ SUCCESS — MAME detected at: {path}").format(
                path=detected))
        add_main_log_window(ui_tr_now(
            "MAME is ready to launch now — no restart needed. Use the "
            "'🕹  Launch Mame' button."))
        add_main_log_window(ui_tr_now(
            "MAME install ▸ NEXT STEP (manual): add the TBBLUE boot ROM. See "
            "{url} for how to build tbblue.zip. Put that file into MAME's "
            "roms folder ({roms}) — DON'T extract it. You must provide a "
            "legally acquired, licensed ROM.").format(
                url=MAME_ROM_HOWTO_URL, roms=roms_dir))
        logging.info(f"Successfully installed MAME: {detected}")
        try:
            host._show_toast(
                "✅  MAME installed",
                ui_tr_now(
                    "MAME is installed — no restart needed.\r\n"
                    "Manual step: add the TBBLUE boot ROM.\r\n"
                    "How to build tbblue.zip: {url}\r\n"
                    "Put tbblue.zip into MAME's roms folder\r\n({roms})\r\n"
                    "— DON'T extract it.\r\n"
                    "Use only a legally acquired, licensed ROM.").format(
                        url=MAME_ROM_HOWTO_URL, roms=roms_dir),
                variant="green", duration_ms=12000)
        except Exception:
            pass
        # Then, once the toast is up: offer the RS232 ESP emulation for the
        # MAME that just landed (9.7.63) - the CSpect install's offer, for
        # MAME. Reached by attribute: the offer is built further down this
        # builder, and the offer itself waits for the screen to be free.
        QTimer.singleShot(900, lambda: getattr(
            host, "_offer_mame_esp_emulation", lambda: None)())

    def _on_mame_install_result(mame_path):
        host._mame_installing = False
        # Re-run the normal MAME detection so the app adopts the freshly
        # installed build straight away — the user shouldn't have to restart.
        app_dir = ZXNU_DATA_ROOT
        try:
            detected = resolve_mame_executable(app_dir)
        except Exception:
            detected = None
        detected = detected or mame_path
        if not detected:
            try:
                host.button_install_mame.setEnabled(True)
                host.button_install_mame.setText(ui_tr_now("⬇  Install MAME"))
            except RuntimeError:
                pass
            add_main_log_window(ui_tr_now(
                "MAME install ▸ FAILED — the download and extraction finished, "
                "but no mame.exe could be found in downloads/mame."))
            logging.error("MAME install: mame.exe not found after extraction.")
            try:
                host._show_toast(
                    "⚠  MAME install failed",
                    "The archive was extracted but mame.exe could not be "
                    "located in downloads/mame.",
                    variant="yellow", duration_ms=8000)
            except Exception:
                pass
            return
        try:
            host.button_install_mame.setVisible(False)
        except RuntimeError:
            pass
        _mame_finish_install(detected)

    def _on_mame_install_error(err):
        host._mame_installing = False
        try:
            host.button_install_mame.setEnabled(True)
            host.button_install_mame.setText(ui_tr_now("⬇  Install MAME"))
        except RuntimeError:
            pass
        detail = err[1] if isinstance(err, (tuple, list)) and len(err) > 1 else err
        add_main_log_window(ui_tr_now(
            "MAME install ▸ FAILED — {error}. You can download it manually "
            "from https://www.mamedev.org/release.html").format(error=detail))
        logging.error(f"Failed to download/install MAME: {err}")
        try:
            QMessageBox.warning(
                host, "Install MAME",
                f"MAME installation failed.\n\n{detail}\n\n"
                "You can download it manually from "
                "https://www.mamedev.org/release.html")
        except Exception:
            pass

    def _start_mame_install(tag, asset_name, url, size, size_txt,
                            sha256=None):
        """Kick off the MAME download+extract worker for a chosen release
        asset. Shared by the first-time install (install_mame) and the
        startup auto-update flow — both overwrite any existing downloads/mame
        files (the SFX runs with '-y'). *tag* is remembered so a successful
        install persists the installed release for later update checks."""
        app_dir = ZXNU_DATA_ROOT
        dest_root = os.path.join(app_dir, DOWNLOADS_MAME_DIRNAME)
        host._mame_pending_install_tag = tag
        host._mame_installing = True
        try:
            host.button_install_mame.setEnabled(False)
            host.button_install_mame.setText("⬇  Installing MAME… 0%")
        except RuntimeError:
            pass
        add_main_log_window(ui_tr_now(
            "MAME install ▸ Starting: {tag} ({asset}, ~{size}).").format(
                tag=tag, asset=asset_name, size=size_txt))
        # Channel for the worker's phase log lines + button percentage. It is
        # stored on self so it outlives this call: otherwise it would be
        # garbage-collected the moment we return, cancelling the queued emits
        # before they reach the UI thread. Connected with Qt.QueuedConnection
        # so the slots run on the UI thread.
        mame_sig = MameInstallSignals()
        mame_sig.status.connect(
            lambda line: add_main_log_window(line), Qt.QueuedConnection)
        mame_sig.progress.connect(_on_mame_install_progress, Qt.QueuedConnection)
        host._mame_install_signals = mame_sig
        # Run the download+extract off the UI thread. getit_run_in_thread
        # keeps its own result/error signals alive (parented to the app) until
        # the main-thread slot has run, so the completion callbacks fire
        # reliably — the missing piece that left the button stuck before.
        getit_run_in_thread(
            lambda: _mame_install_job(url, asset_name, dest_root, mame_sig,
                                      expected_sha256=sha256),
            _on_mame_install_result,
            _on_mame_install_error)

    def install_mame():
        """Download and install a MAME release of the user's choosing (button
        handler): the recent releases are listed with the newest preselected,
        so this is both the first-time install and the way to pick a specific
        build."""
        _choose_and_install_mame("Install MAME")

    def _probe_mame_version_text(mame_path):
        """Ask an installed MAME binary for its version and return the raw
        output text (e.g. "0.288 (mame0288)"), or "". Runs on a worker
        thread (blocking subprocess). Used only when no installed release
        tag was persisted (MAME was installed manually / before the
        update-check feature): a copy installed via the app records its
        tag, so this probe is skipped.

        'mame -version' prints the version and exits; on an older build that
        doesn't know the option, MAME still prints its usage banner ("MAME
        v0.NNN …") which carries the version too, so parsing the combined
        output is robust either way. The raw text is returned (not just the
        parsed number) so the caller can also spot a custom-patched build
        from the parenthesised git tag."""
        try:
            proc = subprocess.run(
                [mame_path, "-version"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                cwd=os.path.dirname(mame_path) or None,
                text=True, timeout=20,
                **subprocess_no_window_kwargs())
            return proc.stdout or ""
        except Exception as exc:
            logging.info(f"MAME version probe failed: {exc}")
            return ""

    def _attach_release_notes(box, notes):
        """Show a release's "what's changed" notes on a QMessageBox: a short
        excerpt as the informative text, the full text behind the Show
        Details button. No-op when *notes* is empty. Shared by the ZX Next
        Unite, MAME and CSpect update/install prompts."""
        notes = (notes or "").strip()
        if not notes:
            return
        excerpt = "\n".join(notes.splitlines()[:10]).strip()[:800]
        box.setInformativeText(
            ui_tr_now("What's changed:") + "\n" + excerpt
            + ("\n…" if len(excerpt) < len(notes) else ""))
        box.setDetailedText(notes)

    def _prompt_mame_update(info, installed_num):
        """UI-thread dialog offering to update MAME to a newer release found
        by the startup check. 'Update' reuses the standard install flow for
        the platform (Windows SFX or Linux zip), overwriting the existing
        files; 'Cancel' does nothing."""
        tag = info["tag"]
        asset_name = info["asset_name"]
        url = info["url"]
        size = info["size"]
        latest_num = info["latest_num"]
        size_txt = f"{size / 1048576:.0f} MB" if size else "about 90 MB"
        box = QMessageBox(host)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(ui_tr_now("MAME update available"))
        box.setText(
            ui_tr_now(
                "A newer version of MAME is available.\n\n"
                "Installed: 0.{installed}\nLatest: {latest}  (0.{latest_num})\n"
                "Package: {asset}\n\n"
                "Download (~{size}) and update your MAME install now?\n"
                "The existing files in the downloads MAME folder will be "
                "overwritten.").format(
                    installed=installed_num, latest=tag,
                    latest_num=latest_num, asset=asset_name, size=size_txt))
        _attach_release_notes(box, info.get("notes"))
        upd = box.addButton(ui_tr_now("Update"), QMessageBox.AcceptRole)
        # Escape hatch to any other recent release — including an older one,
        # which is how the update path itself can be exercised again.
        other = box.addButton(
            ui_tr_now("Choose another release…"), QMessageBox.ActionRole)
        box.addButton(ui_tr_now("Cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(upd)
        box.exec()
        clicked = box.clickedButton()
        if clicked is upd:
            add_main_log_window(ui_tr_now(
                "MAME update ▸ user chose to update to {tag}.").format(tag=tag))
            _start_mame_install(tag, asset_name, url, size, size_txt,
                                sha256=info.get("sha256"))
        elif clicked is other:
            add_main_log_window(ui_tr_now(
                "MAME update ▸ user chose to pick a release manually."))
            _choose_and_install_mame("Choose a MAME release")

    # ── Update-check logging ──────────────────────────────────────────
    # The four startup update checks (MAME, CSpect, ZX Next Remote and this
    # app's own release) used to speak ONLY to the SD Card tab's log
    # console. That console is a QListWidget nobody can grep, on a tab the
    # user may never be looking at - so "did the check even run?" had no
    # answer anywhere on disk, and the rotating diagnostic log, which is
    # the first thing anyone reaches for, showed an unbroken silence that
    # read exactly like a check that never fired (9.7.19). Every line these
    # checks emit now goes to BOTH: the console for the user, the rotating
    # log for the bug report. Deliberately logging.info and not .debug -
    # four lines a session is not noise, and their absence was the bug.
    def _log_update(line):
        add_main_log_window(line)
        try:
            logging.info("update check: %s", line)
        except Exception:       # noqa: BLE001 - logging must never break a check
            pass

    def _check_mame_update_async():
        """At startup, if MAME is installed and the check is enabled, look up
        the latest MAME release on GitHub (off the UI thread) and, when it is
        newer than the installed build, offer to update. Any failure is
        logged quietly and never disrupts startup."""
        pref = configuration_dictionary.get(
            SETTING_MAME_UPDATE_CHECK, "").strip().lower()
        if pref in ("false", "0", "no"):
            return  # user disabled the check
        if getattr(host, "_mame_executable_path", None) is None:
            return  # MAME not installed — nothing to update
        if getattr(host, "_mame_installing", False):
            return  # an install/update is already running
        arch = mame_windows_asset_arch()
        # In-app install/update exists only on 64-bit Windows (the only
        # platform with an official precompiled MAME binary). Linux/macOS are
        # detection-only, so bail there.
        if not mame_auto_install_supported():
            return  # auto-install/update unsupported on this OS/CPU
        mame_path = host._mame_executable_path
        installed_tag = configuration_dictionary.get(
            SETTING_MAME_INSTALLED_TAG, "")

        def _job():
            # Prefer the persisted tag of an app-managed install; otherwise
            # ask the binary itself. Do this first so a probe failure still
            # lets us fetch the release (and vice-versa). An app-managed
            # install is an official build, so only the probe path can
            # detect a custom-patched binary.
            installed_num = parse_mame_version_number(installed_tag)
            patched = False
            if installed_num is None:
                raw = _probe_mame_version_text(mame_path)
                installed_num = parse_mame_version_number(raw)
                patched = mame_version_is_patched(raw)
            tag, asset_name, url, size, sha256, notes = _fetch_latest_mame_asset(arch)
            return {
                "installed_num": installed_num,
                "patched": patched,
                "latest_num": parse_mame_version_number(tag),
                "tag": tag, "asset_name": asset_name,
                "url": url, "size": size, "sha256": sha256,
                "notes": notes,
            }

        def _on_result(info):
            # Every branch logs something: the "Checking for a newer MAME
            # release…" line above must never be the last word, or the
            # check looks stuck.
            try:
                installed_num = info.get("installed_num")
                latest_num = info.get("latest_num")
                if latest_num is None:
                    _log_update(ui_tr_now(
                        "MAME update check: could not determine the "
                        "latest release; skipping."))
                    return
                if installed_num is None:
                    _log_update(ui_tr_now(
                        "MAME update check: could not determine the installed "
                        "MAME version; skipping."))
                    return
                if latest_num <= installed_num:
                    if info.get("patched"):
                        _log_update(ui_tr_now(
                            "MAME is up-to-date with a patched version "
                            "(installed 0.{installed}, latest 0.{latest})."
                        ).format(installed=installed_num, latest=latest_num))
                    else:
                        _log_update(ui_tr_now(
                            "MAME is up-to-date (installed 0.{installed}, "
                            "latest 0.{latest})."
                        ).format(installed=installed_num, latest=latest_num))
                    return
                _prompt_mame_update(info, installed_num)
            except Exception as exc:
                logging.info(f"MAME update check result handling failed: {exc}")

        def _on_error(err):
            detail = err[1] if isinstance(err, (tuple, list)) and len(err) > 1 else err
            logging.info(f"MAME update check skipped: {detail}")
            _log_update(ui_tr_now(
                "MAME update check: could not reach the release site; "
                "skipping."))

        _log_update(ui_tr_now("Checking for a newer MAME release…"))
        getit_run_in_thread(_job, _on_result, _on_error)

    # Expose so the startup sequence can kick the check once the config
    # (enable flag + installed tag) has been loaded.
    host._check_mame_update_async = _check_mame_update_async

    # ── ZX Next Unite self-update check (GitHub releases) ───────────────
    # Mirrors the MAME startup check above, but for this app's own
    # releases: binary (frozen) users are offered a download + restart
    # with the package for their platform (Windows .exe, linux tar.gz,
    # macOS zip), source checkouts are advised to 'git pull' instead.
    # Every branch logs to the SD Card log window so the check never
    # looks stuck.

    def _parse_zxnu_version(text):
        """'v9.0.8' / '9.0.8' -> (9, 0, 8); None when unparseable."""
        try:
            parts = str(text).strip().lstrip("vV").split(".")
            out = tuple(int(p) for p in parts if p != "")
            return out or None
        except (ValueError, AttributeError):
            return None

    def _fetch_latest_zxnu_release():
        """Decoded JSON of this app's 'latest release' GitHub API reply
        (GitHub requires a User-Agent header). Raises on network errors;
        404 simply means no release has been published yet."""
        req = urllib.request.Request(
            ZXNU_GITHUB_LATEST_RELEASE_API,
            headers={"User-Agent": ZXART_USER_AGENT,
                     "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    def _zxnu_pick_release_asset(release):
        """(name, url, size, sha256) of the update package for THIS
        platform attached to *release*: the .exe on Windows, the
        linux tar.gz / macOS zip elsewhere (see
        select_zxnu_release_asset in zxnu_config). None when the
        release carries no package for this platform."""
        return select_zxnu_release_asset(release)

    def _zxnu_offer_restart(new_path):
        """Post-download: offer to close the app and start the new binary
        (or .app bundle on macOS), naming it clearly so the user knows
        exactly what to run."""
        name = os.path.basename(new_path)
        is_app_bundle = new_path.lower().endswith(".app")
        gatekeeper_note = (
            "\n\nmacOS may block the first launch (unidentified "
            "developer) — if so, right-click the app in Finder and "
            "choose Open." if is_app_bundle else "")
        box = QMessageBox(host)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(ui_tr_now("Update downloaded"))
        box.setText(
            ui_tr_now(
                "The new version was saved as:\n\n{path}\n\n"
                "Close ZX Next Unite now and start the new version ({name})?\n"
                "Your settings (hdfg.cfg) and downloads are picked up as-is —\n"
                "both versions run from the same folder.").format(
                    path=new_path, name=name) + gatekeeper_note)
        yes = box.addButton(
            ui_tr_now("Close and start {name}").format(name=name),
            QMessageBox.AcceptRole)
        box.addButton(ui_tr_now("Later"), QMessageBox.RejectRole)
        box.setDefaultButton(yes)
        box.exec()
        if box.clickedButton() is not yes:
            add_main_log_window(ui_tr_now(
                "ZX Next Unite update: downloaded — start it any time: {path}"
            ).format(path=new_path))
            return
        add_main_log_window(ui_tr_now(
            "ZX Next Unite update: starting {name} and closing…").format(name=name))
        try:
            launch = ["open", new_path] if is_app_bundle else [new_path]
            subprocess.Popen(launch, cwd=os.path.dirname(new_path) or None)
        except OSError as exc:
            add_main_log_window(ui_tr_now(
                "ZX Next Unite update: could not start {name}: {error}").format(
                    name=name, error=exc))
            QMessageBox.critical(host, "Could not start the new version",
                                 f"{new_path}\n\n{exc}")
            return
        host.close()

    def _zxnu_download_update(tag, asset_name, url, size,
                              expected_sha256=None):
        """Download the release package next to the current binary on a
        worker thread (progress dialog, cancellable), unpack it when it
        is an archive (linux tar.gz / macOS zip — the runnable inside is
        version-stamped by the release workflow), then offer the restart.
        Never overwrites the RUNNING binary: a name collision gets the
        release tag appended to the filename."""
        app_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
        dest = os.path.join(app_dir, asset_name)
        current = os.path.abspath(
            sys.executable if getattr(sys, "frozen", False) else sys.argv[0])
        if os.path.normcase(dest) == os.path.normcase(current):
            stem, ext = os.path.splitext(asset_name)
            dest = os.path.join(app_dir, f"{stem}-{tag}{ext}")
        holder = {"ok": False, "error": "", "runnable": ""}

        def _task(signals, cancel_event, _url=url, _dest=dest, _size=size,
                  _h=holder):
            tmp = _dest + ".part"
            try:
                req = urllib.request.Request(
                    _url, headers={"User-Agent": ZXART_USER_AGENT})
                with urllib.request.urlopen(req, timeout=30) as resp, \
                        open(tmp, "wb") as out:
                    total = _size or int(resp.headers.get("Content-Length") or 0)
                    got = 0
                    while True:
                        if cancel_event.is_set():
                            _h["error"] = "cancelled"
                            break
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        out.write(chunk)
                        got += len(chunk)
                        if total:
                            signals.progress.emit(int(got * 100 / total))
                        signals.status.emit(
                            f"Downloading {os.path.basename(_dest)}…\n"
                            f"{got // 1048576} MB"
                            + (f" / {total // 1048576} MB" if total else ""))
                if not _h["error"]:
                    # Verify against the GitHub asset digest BEFORE the
                    # file takes its final (runnable) name.
                    if (expected_sha256
                            and sha256_of_file(tmp).lower()
                            != expected_sha256.lower()):
                        _h["error"] = (
                            "SHA-256 mismatch — the download does not match "
                            "the hash GitHub published for this release "
                            "asset. Please retry.")
                    else:
                        os.replace(tmp, _dest)
                        if _dest.lower().endswith(".exe"):
                            _h["runnable"] = _dest
                        else:
                            # Archive package (linux tar.gz / macOS zip):
                            # unpack next to the app; the runnable inside
                            # is version-stamped, so it never collides
                            # with the running binary.
                            signals.status.emit(
                                f"Unpacking {os.path.basename(_dest)}…")
                            _h["runnable"] = extract_zxnu_update_archive(
                                _dest, os.path.dirname(_dest))
                        _h["ok"] = True
            except Exception as exc:   # network/disk problems must never crash
                _h["error"] = str(exc)
            if not _h["ok"]:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

        dlg = HdfProgressDialog("Downloading ZX Next Unite update…", host)
        worker = HdfTaskWorker(_task)
        dlg.cancel_requested.connect(worker.cancel)
        worker.signals.progress.connect(dlg.set_progress)
        worker.signals.status.connect(dlg.set_status)
        worker.signals.cancelled.connect(dlg.mark_cancelled)

        def _on_zxnu_download_done():
            dlg.close()
            if holder["ok"]:
                add_main_log_window(
                    ui_tr_now(
                        "ZX Next Unite update: downloaded {name} to {folder}"
                    ).format(name=os.path.basename(dest),
                             folder=os.path.dirname(dest))
                    + (" (SHA-256 verified)." if expected_sha256 else
                       " (no SHA-256 digest published; not verified)."))
                runnable = holder["runnable"] or dest
                if runnable != dest:
                    add_main_log_window(ui_tr_now(
                        "ZX Next Unite update: unpacked to {path}").format(
                            path=runnable))
                _zxnu_offer_restart(runnable)
            elif holder["error"] == "cancelled":
                add_main_log_window(ui_tr_now(
                    "ZX Next Unite update: download cancelled."))
            elif os.path.isfile(dest):
                # The package arrived but could not be unpacked — keep it
                # so the user can extract it by hand.
                add_main_log_window(ui_tr_now(
                    "ZX Next Unite update: downloaded {path} but could not "
                    "unpack it: {error}").format(
                        path=dest, error=holder["error"]))
                QMessageBox.critical(
                    host, "Update could not be unpacked",
                    f"The update was downloaded to:\n{dest}\n\n"
                    f"but unpacking failed:\n{holder['error']}\n\n"
                    "You can extract it manually next to the current app.")
            else:
                add_main_log_window(ui_tr_now(
                    "ZX Next Unite update: download FAILED: {error}").format(
                        error=holder["error"]))
                QMessageBox.critical(host, "Update download failed",
                                     f"Could not download the update:\n{holder['error']}")

        worker.signals.finished.connect(_on_zxnu_download_done)
        host.threadpool.start(worker)
        dlg.exec()

    def _prompt_zxnu_update(tag, release):
        """UI-thread prompt for an available app update. Binary (frozen)
        users get download + restart with their platform's package; a
        source checkout (git clone) is advised to 'git pull' instead.
        The release's "what's changed" notes ride along: a short excerpt
        inline, the full text behind the box's Show Details button."""
        frozen = bool(getattr(sys, "frozen", False))
        notes = str(release.get("body") or "").strip()

        def _attach_notes(box):
            _attach_release_notes(box, notes)
        if not frozen:
            add_main_log_window(ui_tr_now(
                "ZX Next Unite {latest} is available — running from source, "
                "so update with 'git pull' instead of the Windows binary."
            ).format(latest=tag))
            box = QMessageBox(host)
            box.setIcon(QMessageBox.Information)
            box.setWindowTitle(ui_tr_now("ZX Next Unite update available"))
            box.setText(ui_tr_now(
                "ZX Next Unite {latest} is available (you are running "
                "{installed}).\n\n"
                "You appear to be running from source (git clone), so the\n"
                "recommended way to update is:\n\n"
                "    git pull\n\n"
                "instead of downloading the Windows binary.").format(
                    latest=tag, installed=ZX_NEXT_UNITE_VERSION))
            _attach_notes(box)
            openrel = box.addButton(
                ui_tr_now("Open the releases page"), QMessageBox.AcceptRole)
            box.addButton(ui_tr_now("Close"), QMessageBox.RejectRole)
            box.setDefaultButton(openrel)
            box.exec()
            if box.clickedButton() is openrel:
                webbrowser.open(ZXNU_GITHUB_RELEASES_PAGE)
            return
        asset = _zxnu_pick_release_asset(release)
        if not asset:
            add_main_log_window(
                ui_tr_now(
                    "ZX Next Unite {latest} is available, but the release has "
                    "no package for this platform — opening the releases page "
                    "instead.").format(latest=tag))
            if QMessageBox.question(
                    host, "ZX Next Unite update available",
                    f"{tag} is available but carries no package for this "
                    "platform.\n"
                    "Open the releases page in your browser?",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.Yes) == QMessageBox.Yes:
                webbrowser.open(ZXNU_GITHUB_RELEASES_PAGE)
            return
        asset_name, url, size, sha256 = asset
        size_txt = f"{size / 1048576:.0f} MB" if size else "?"
        box = QMessageBox(host)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(ui_tr_now("ZX Next Unite update available"))
        box.setText(ui_tr_now(
            "ZX Next Unite {latest} is available — download?\n\n"
            "Installed: {installed}\nLatest: {latest}\n"
            "Package: {asset} (~{size})\n\n"
            "The new version is saved next to the current one — you choose\n"
            "when to switch (you'll be offered a restart after the download)."
        ).format(latest=tag, installed=ZX_NEXT_UNITE_VERSION,
                 asset=asset_name, size=size_txt))
        _attach_notes(box)
        dl = box.addButton(ui_tr_now("Download"), QMessageBox.AcceptRole)
        box.addButton(ui_tr_now("Cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(dl)
        box.exec()
        if box.clickedButton() is dl:
            add_main_log_window(ui_tr_now(
                "ZX Next Unite update ▸ downloading {asset}…").format(
                    asset=asset_name))
            _zxnu_download_update(tag, asset_name, url, size,
                                  expected_sha256=sha256)
        else:
            add_main_log_window(ui_tr_now(
                "ZX Next Unite update ▸ skipped by user."))

    def _check_zxnu_update_async():
        """At startup, when the Settings toggle is on, look up this app's
        latest GitHub release (off the UI thread) and offer to update when
        it is newer. Mirrors the MAME check: every branch logs to the SD
        Card log window and failures never disrupt startup."""
        if os.environ.get("FLATPAK_ID"):
            # Sandboxed install: /app is read-only and updates arrive via
            # the Flatpak remote, so the in-app self-updater must stay out
            # of the way.
            _log_update(ui_tr_now(
                "ZX Next Unite update check: running as a Flatpak — "
                "updates come from your software center, skipping."))
            return
        pref = configuration_dictionary.get(
            SETTING_ZXNU_UPDATE_CHECK, "").strip().lower()
        if pref in ("false", "0", "no"):
            return  # user disabled the check

        def _job():
            return _fetch_latest_zxnu_release()

        def _on_result(release):
            try:
                tag = str(release.get("tag_name", "")).strip()
                remote = _parse_zxnu_version(tag)
                local = _parse_zxnu_version(ZX_NEXT_UNITE_VERSION)
                if not remote or not local:
                    _log_update(ui_tr_now(
                        "ZX Next Unite update check: could not parse the "
                        "versions (latest tag {tag}); skipping.").format(
                            tag=repr(tag)))
                    return
                if remote <= local:
                    _log_update(ui_tr_now(
                        "ZX Next Unite is up to date (installed {installed}, "
                        "latest {latest})."
                    ).format(installed=ZX_NEXT_UNITE_VERSION, latest=tag))
                    return
                _log_update(
                    ui_tr_now("ZX Next Unite update available: {latest} "
                              "(installed {installed}).").format(
                                  latest=tag,
                                  installed=ZX_NEXT_UNITE_VERSION))
                _prompt_zxnu_update(tag, release)
            except Exception as exc:
                logging.info(f"ZXNU update check result handling failed: {exc}")

        def _on_error(err):
            detail = err[1] if isinstance(err, (tuple, list)) and len(err) > 1 else err
            logging.info(f"ZXNU update check skipped: {detail}")
            _log_update(ui_tr_now(
                "ZX Next Unite update check: could not reach GitHub "
                "(offline, or no release published yet); skipping."))

        _log_update(ui_tr_now(
            "Checking for a newer ZX Next Unite release on GitHub…"))
        getit_run_in_thread(_job, _on_result, _on_error)

    host._check_zxnu_update_async = _check_zxnu_update_async

    def _check_dotn_version_advisory():
        """After an app update, warn ONCE when the bundled NextSync .sync5
        dotN version changed: the dot lives on the Next's SD card, so the
        app cannot deploy it automatically. First run (no saved value in
        the cfg) records the current version silently — existing installs
        aren't nagged retroactively."""
        saved = configuration_dictionary.get(
            SETTING_DOTN_LAST_VERSION, "").strip()
        if saved == ZX_NEXT_UNITE_DOTN_VERSION:
            return
        configuration_dictionary[SETTING_DOTN_LAST_VERSION] = \
            ZX_NEXT_UNITE_DOTN_VERSION
        save_configuration_file()
        if not saved:
            return  # first run with this feature: remember, don't nag
        add_main_log_window(ui_tr_now(
            "NextSync .sync5 dot command updated: v{old} -> v{new} — please "
            "copy the new build to your Next (it cannot be deployed "
            "automatically).").format(
                old=saved, new=ZX_NEXT_UNITE_DOTN_VERSION))
        QMessageBox.information(
            host, ".sync5 needs updating on your Next",
            "This ZX Next Unite version ships an updated NextSync dot "
            f"command: .sync5 v{saved} → v{ZX_NEXT_UNITE_DOTN_VERSION}.\n\n"
            "The dot runs on the Spectrum Next itself, so it cannot be "
            "updated automatically. Please copy the new build to your "
            "Next (e.g. into C:/dot as 'sync5'):\n\n"
            "  • the 'sync5' file attached to the GitHub release, or\n"
            "  • nextsync/sync/server/dot/syncdev from the repository "
            "(also push-able via the Remote Explorer while the OLD dot "
            "is connected).\n\n"
            "Until then the previous dot keeps working with this app.")

    host._check_dotn_version_advisory = _check_dotn_version_advisory

    # ── Remote .sync5 self-update: binary sourcing ─────────────────────
    # The Remote Explorer's dot self-update (the "update_dot" macro in
    # zxnu_workers) needs the CURRENT dotN build as a local file before it
    # can stage anything. Two places can provide it, tried in order: a
    # source checkout carries it next to this module, a frozen binary
    # fetches the 'sync5' asset CI byte-copied onto THIS app version's
    # release. Either way the bytes must wear the 'NextSync <version>'
    # banner (sync5_blob_has_banner) or the candidate is refused as wrong
    # or stale — the same refusal the macro itself repeats before sending.

    def _resolve_sync5_update_binary():
        """Locate the .sync5 dotN build matching ZX_NEXT_UNITE_DOTN_VERSION.

        Returns ``(path, version, "")`` on success or ``(None, None,
        reason)`` with a human-readable reason on failure; *version* is
        always ZX_NEXT_UNITE_DOTN_VERSION. Resolution order:

        1. source checkout — nextsync/sync/server/dot/syncdev next to this
           module (fresh after a git pull; absent in a frozen build);
        2. the 'sync5' asset of this app version's own GitHub release (the
           per-tag API, not /latest, so the dot always matches THIS build
           even after a newer release ships), downloaded into
           downloads/sync5/ and reused from there while its banner holds.

        Synchronous, and bounded only per SOCKET OPERATION, not overall:
        the worst case is TWO sequential requests (the release-tag API,
        then the asset download), each opened with timeout=10 — and
        urllib applies that per socket operation, so a slow-dripping
        server can stretch either request well past 10 s. Callers must
        therefore run this OFF the UI thread (the Remote Explorer's
        _Sync5ResolveTask does). Network and disk trouble never raise
        out — they come back as the reason string."""
        version = ZX_NEXT_UNITE_DOTN_VERSION
        # 1. Source checkout: the checked-in build next to this module.
        checkout = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "nextsync", "sync", "server", "dot", "syncdev")
        try:
            with open(checkout, "rb") as fh:
                blob = fh.read()
            if sync5_blob_has_banner(blob, version):
                return checkout, version, ""
            # Wrong banner = a stale local build (version bumped, dot not
            # rebuilt) — fall through to the release asset, which the
            # workflow gate guarantees was fresh when the tag shipped.
            logging.info(
                f"sync5 resolve: {checkout} lacks the 'NextSync {version}' "
                "banner (stale build?) — trying the release asset")
        except OSError:
            pass  # frozen build / no source tree: try the release asset

        # 2. This app version's release asset. A prior download is reused
        # while it still wears the banner — the banner embeds the exact
        # version, so a matching cache IS the right build and repeat calls
        # stay offline.
        dest_dir = os.path.join(ZXNU_DATA_ROOT, "downloads", "sync5")
        dest = os.path.join(dest_dir, "sync5")
        try:
            with open(dest, "rb") as fh:
                if sync5_blob_has_banner(fh.read(), version):
                    return dest, version, ""
        except OSError:
            pass  # not downloaded yet

        tag = f"v{ZX_NEXT_UNITE_VERSION}"
        try:
            req = urllib.request.Request(
                ZXNU_GITHUB_RELEASE_TAG_API.format(tag=tag),
                headers={"User-Agent": ZXART_USER_AGENT,
                         "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                release = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:   # offline, 404 (draft/unpublished), …
            return None, None, (
                f"no dotN build found next to the app, and the GitHub "
                f"release {tag} could not be fetched: {exc}")

        asset = next(
            (a for a in (release.get("assets") or [])
             if isinstance(a, dict) and a.get("name") == "sync5"), None)
        if not asset or not asset.get("browser_download_url"):
            return None, None, (
                f"no dotN build found next to the app, and the GitHub "
                f"release {tag} carries no 'sync5' asset")
        try:
            size = int(asset.get("size") or 0)
        except (TypeError, ValueError):
            size = 0

        tmp = dest + ".part"
        try:
            req = urllib.request.Request(
                asset["browser_download_url"],
                headers={"User-Agent": ZXART_USER_AGENT})
            with urllib.request.urlopen(req, timeout=10) as resp:
                blob = resp.read()
            # Verify BEFORE the file takes its final name (same rule as the
            # app self-update above): size against what the release lists,
            # then the banner against the version this build expects.
            if size and len(blob) != size:
                return None, None, (
                    f"the sync5 asset of release {tag} downloaded as "
                    f"{len(blob)} bytes but the release lists {size} — "
                    "truncated download, please retry")
            if not sync5_blob_has_banner(blob, version):
                return None, None, (
                    f"the sync5 asset of release {tag} does not carry the "
                    f"'NextSync {version}' banner — wrong or stale release "
                    "build")
            os.makedirs(dest_dir, exist_ok=True)
            with open(tmp, "wb") as out:
                out.write(blob)
            os.replace(tmp, dest)
            return dest, version, ""
        except Exception as exc:   # network/disk trouble must never raise
            try:
                os.remove(tmp)
            except OSError:
                pass
            return None, None, (
                f"downloading the sync5 asset of release {tag} failed: {exc}")

    # Consumed by the Remote Explorer's dot-update action, which hands the
    # resolved file to the session's ("update_dot", …) command.
    host._resolve_sync5_update_binary = _resolve_sync5_update_binary

    # ── Remote ZX Next Remote self-update: binary sourcing ─────────────
    # The generalized "update_dot" macro can also swap a running ZX Next
    # Remote .nex over a live -listen session. Unlike the dot there is no
    # bundled/release-asset copy to fall back to: the ONLY source is the
    # newest itch.io install already extracted under downloads/itchio/
    # (the Settings-tab ZX Next Remote update check and the itch.io tab
    # both land builds there).

    def _resolve_zxnr_update_binary(flavor):
        """Locate the newest installed ZX Next Remote ``.nex`` for *flavor*.

        ``flavor`` is the listener's ident type ('Y' reply — "httpbridge",
        "n2n" or, since ZXNR 1.6.0, "zxnt"; ZXNR_NEX_FLAVORS), spelled
        exactly like the artifact names since ZXNR 1.0.2, so the file to
        send is ``zxnextremote-<flavor>.nex`` inside
        the newest extracted itch.io folder
        (find_installed_zxnextremote_version); the version is that
        folder's name suffix after "zxnextremote-" (e.g.
        ``…/files/zxnextremote-1.0.3`` → "1.0.3"), read through
        zxnextremote_name_version so a doubled prefix (an upload named
        ``zxnextremote-zxnextremote-1.1.8.zip``) still yields "1.1.8"
        instead of the unparseable "zxnextremote-1.1.8" that silenced the
        update offer outright (9.7.19).

        Returns ``(path, version, "")`` on success or ``(None, None,
        reason)``. LOCAL FILESYSTEM ONLY — no network — so unlike
        _resolve_sync5_update_binary above it is safe on the UI thread
        (the Remote Explorer calls it while building the session-tab menu
        and, cached, the top-bar label). The reason strings stay English
        on purpose, like the dot resolver's (self-update advisories are
        documented untranslated)."""
        folder_name, folder_path = \
            find_installed_zxnextremote_version(ZXNU_DATA_ROOT)
        if not folder_name or not folder_path:
            return None, None, (
                "no itch.io ZX Next Remote install was found on this PC — "
                "fetch one first via the Settings tab's ZX Next Remote "
                "update check or the itch.io tab")
        version = zxnextremote_name_version(folder_name)
        if not version:
            return None, None, (
                f"the newest install folder ({folder_name}) does not carry "
                "a zxnextremote-<version> name, so its version is unknown")
        nex = os.path.join(folder_path, f"zxnextremote-{flavor}.nex")
        if not os.path.isfile(nex):
            return None, None, (
                f"the newest install ({folder_name}) has no "
                f"zxnextremote-{flavor}.nex — re-fetch it via the Settings "
                "tab's ZX Next Remote update check or the itch.io tab")
        return nex, version, ""

    # Consumed by the Remote Explorer's ZX Next Remote update action, which
    # hands the resolved file to the session's ("update_dot", …, base,
    # "ZXNextRemote", True) command.
    host._resolve_zxnr_update_binary = _resolve_zxnr_update_binary

    def _resolve_qlnr_update_binary(flavor):
        """The QLNextRemote twin: the newest installed QL package's job for
        QL *flavor* — the seat's 'Y' type, "qlnextremote" or (9.7.50, QL
        Next Transfer) "qlnt"; QLNR_FLAVORS — i.e. ``qemulator/
        qlnextremote_exe`` or ``qemulator/qlnexttransfer_exe``, as ``(path,
        version, "")`` or ``(None, None, reason)``. No default flavor: one
        package holds both jobs, and a caller that forgot to say which
        would send qlnextremote_exe to a QL Next Transfer machine. A
        ``qlnextremote-X.Y.Z.zip`` dropped into
        the downloads folder is adopted first (moved under the package files
        folder and extracted), so a package Julien builds by hand is seen
        the moment the session-tab menu opens. LOCAL FILESYSTEM ONLY, like
        the ZXNR resolver; the QL zip is small, so the extraction is fine on
        the UI thread."""
        try:
            install_loose_qlnextremote_zips(ZXNU_DATA_ROOT)
        except Exception:                       # noqa: BLE001
            logging.exception("QLNextRemote: loose package adoption failed")
        folder_name, folder_path = \
            find_installed_qlnextremote_version(ZXNU_DATA_ROOT)
        if not folder_name or not folder_path:
            return None, None, (
                "no QLNextRemote package was found on this PC - drop a "
                "qlnextremote-X.Y.Z.zip into the downloads folder, or turn "
                "on the Settings tab's QLNextRemote update check")
        return qlnextremote_package_binary(folder_path, flavor)

    # Consumed by the Remote Explorer's QLNextRemote update action, which
    # hands the resolved file to the session's ("update_dot", …,
    # "qlnextremote_exe" | "qlnexttransfer_exe", "QLNextRemote", True,
    # extras) command — the brand is "QLNextRemote" for both QL jobs.
    host._resolve_qlnr_update_binary = _resolve_qlnr_update_binary

    # ── CSpect update check (itch.io) ──────────────────────────────────
    # Mirrors the MAME startup update check above, but sources the build
    # from the user's *owned* itch.io CSpect item instead of GitHub. The
    # closures below resolve add_main_log_window / getit_run_in_thread /
    # configuration_dictionary at call time (late binding), exactly as the
    # MAME check does — they are defined later in this same scope but the
    # functions here only run after startup completes.

    def _cspect_update_dest_dir():
        """Absolute downloads/itchio root where itch.io CSpect installs land
        (and where an update is downloaded + extracted)."""
        return os.path.join(
            ZXNU_DATA_ROOT,
            DOWNLOADS_CSPECT_DIRNAME)

    def _start_cspect_update_install(info):
        """Download + extract the newer CSpect build found by the startup
        check, logging every phase (download %, extraction, final extracted
        path) to the SD Card log window. On success re-runs emulator
        detection so the new build is adopted without a restart; on failure a
        detailed reason is logged and shown in a dialog."""
        if getattr(host, "_cspect_update_installing", False):
            return
        host._cspect_update_installing = True
        game = info.get("game") or {"url": CSPECT_ITCH_URL, "title": "CSpect"}
        api_key = (configuration_dictionary.get(SETTING_ITCHIO_API_KEY, "")
                   or "").strip()
        latest_name = info.get("version_name") or "the latest build"
        filename = info.get("filename") or ""
        dest_dir = _cspect_update_dest_dir()

        add_main_log_window(ui_tr_now(
            "CSpect update ▸ Starting download + install of {name} ({file}) "
            "from itch.io into {folder}.").format(
                name=latest_name, file=filename or "archive",
                folder=dest_dir))

        # Marshal worker-thread log lines to the UI thread. Reuses
        # MameInstallSignals (its 'status' str signal); kept on self so the
        # queued emits survive until delivered (same rationale as the MAME
        # install worker). add_main_log_window touches the QListWidget so it
        # MUST run on the UI thread — hence the queued connection.
        sig = MameInstallSignals()
        sig.status.connect(lambda line: add_main_log_window(line),
                           Qt.QueuedConnection)
        host._cspect_update_signals = sig

        def _log_cb(line):
            try:
                sig.status.emit(str(line))
            except RuntimeError:
                pass

        def _progress_cb(read, total):
            try:
                if total:
                    pct = min(100, int(read * 100 / total))
                    sig.status.emit(
                        f"CSpect update ▸ downloading… {pct}% "
                        f"({read / 1048576:.1f}/{total / 1048576:.1f} MB)")
                else:
                    sig.status.emit(
                        "CSpect update ▸ downloading… "
                        f"{read / 1048576:.1f} MB")
            except RuntimeError:
                pass

        # Install exactly the build the update check identified (itch.io
        # lists several CSpect versions; info carries the newest upload + its
        # download key), so there's no second lookup and no chance of a
        # mismatch with the version named in the prompt.
        _chosen_upload = (info.get("uploads") or [None])[0]
        _chosen_key_id = info.get("key_id")

        def _job():
            return zxnu_itchio.install_cspect_update(
                game, api_key, dest_dir,
                log_cb=_log_cb, progress_cb=_progress_cb,
                upload=_chosen_upload, key_id=_chosen_key_id)

        def _ok(extracted):
            host._cspect_update_installing = False
            add_main_log_window(ui_tr_now(
                "CSpect update ▸ SUCCESS — {name} extracted to: {path}"
            ).format(name=latest_name, path=extracted))
            # Adopt the freshly-installed build: drop the current CSpect path
            # so the rescan re-selects the newest one (find_emulators_in_
            # downloads now prefers the highest version folder). Also re-picks
            # up the hdfmonkey bundled with the new CSpect.
            host._cspect_executable_path = None
            host._cspect_from_downloads = False
            # The new build sits in its own version folder: the UARTRS232
            # plugin the old one carried is not in it. Offer it (and the
            # Settings toggle) once the rescan has adopted the build.
            host._cspect_esp_plugin_offer_pending = True
            _rescan = getattr(host, "_rescan_emulators_after_install", None)
            if _rescan is not None:
                try:
                    _rescan()
                except Exception as exc:
                    logging.info(f"CSpect update rescan failed: {exc}")
            try:
                host._show_toast(
                    "✅  CSpect updated",
                    ui_tr_now(
                        "CSpect {name} is installed — no restart "
                        "needed.\r\n{extracted}").format(
                            name=latest_name, extracted=extracted),
                    variant="green", duration_ms=9000)
            except Exception:
                pass

        def _err(err):
            host._cspect_update_installing = False
            detail = (err[1] if isinstance(err, (tuple, list)) and len(err) > 1
                      else err)
            add_main_log_window(ui_tr_now(
            "CSpect update ▸ FAILED — {error}").format(error=detail))
            logging.error(f"CSpect update failed: {detail}")
            try:
                QMessageBox.warning(
                    host, "CSpect update failed",
                    "The CSpect update could not be completed.\n\n"
                    f"{detail}\n\n"
                    "You can retry later, or install CSpect manually from the "
                    "itch.io tab (https://mdf200.itch.io/cspect).")
            except Exception:
                pass

        getit_run_in_thread(_job, _ok, _err)

    def _prompt_cspect_update(info):
        """UI-thread dialog offering to update CSpect to the newer itch.io
        build found by the startup check. 'Yes' downloads + installs it;
        'Cancel' leaves the current build untouched."""
        installed_name = info.get("installed_name") or "the current build"
        latest_name = info.get("version_name") or "a newer build"
        box = QMessageBox(host)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(ui_tr_now("CSpect update available"))
        box.setText(ui_tr_now(
            "A newer version of CSpect is available on itch.io.\n\n"
            "Installed: {installed}\nLatest: {latest}\n\n"
            "Download and install the newest version now?").format(
                installed=installed_name, latest=latest_name))
        _attach_release_notes(box, info.get("notes"))
        yes = box.addButton(ui_tr_now("Yes"), QMessageBox.AcceptRole)
        box.addButton(ui_tr_now("Cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(yes)
        box.exec()
        if box.clickedButton() is yes:
            add_main_log_window(
                ui_tr_now("CSpect update ▸ user chose to update to {name}."
                          ).format(name=latest_name))
            _start_cspect_update_install(info)
        else:
            add_main_log_window(ui_tr_now(
                "CSpect update ▸ user cancelled the update."))

    def _check_cspect_update_async():
        """At startup — once an itch.io API key is configured and the check is
        enabled — ask itch.io for the newest CSpect build and, when it is
        newer than the installed one, offer to download + install it.

        Self-gates and never disrupts startup: any failure is logged to the
        SD Card log window / Python log and swallowed. Runs once per session
        (self._cspect_update_checked), so the two triggers — the startup timer
        and the itch.io post-login callback — don't both fire it. The slow
        parts (the installed-build disk scan and the itch.io API lookup) run
        off the UI thread; the prompt runs back on the UI thread."""
        if getattr(host, "_cspect_update_checked", False):
            return
        if getattr(host, "_cspect_update_installing", False):
            return
        pref = configuration_dictionary.get(
            SETTING_CSPECT_UPDATE_CHECK, "").strip().lower()
        if pref in ("false", "0", "no"):
            return  # user disabled the check in Settings
        api_key = (configuration_dictionary.get(SETTING_ITCHIO_API_KEY, "")
                   or "").strip()
        if not api_key:
            return  # no itch.io account configured — nothing to check
        # Passed the cheap gates. Mark done so the other trigger no-ops, then
        # do the heavier work (disk scan + authenticated itch.io lookup) on a
        # worker thread. The authenticated lookup doubles as the "login
        # succeeded" confirmation — nothing is offered unless it returns.
        host._cspect_update_checked = True
        app_dir = ZXNU_DATA_ROOT

        def _job():
            installed_name, installed_exe = find_installed_cspect_version(app_dir)
            if not installed_name:
                return {"skip": "no itch.io CSpect install was found to update"}
            # Settings -> "CSpect - Discard Beta or Patreons, Builders
            # updates" (9.7.58): those uploads are password protected, so
            # they are dropped before the newest is picked and the newest
            # PUBLIC build is what gets compared - a newer public build
            # hidden behind a Patreons one is still offered.
            _discard = cspect_discard_restricted_updates(configuration_dictionary)
            _dropped = []
            info = zxnu_itchio.latest_cspect_upload(
                api_key,
                discard_words=CSPECT_RESTRICTED_BUILD_WORDS if _discard else (),
                discarded=_dropped)
            # Only the ones that WOULD have been an update are worth a line.
            _dropped = [n for n in _dropped
                        if n and cspect_version_newer(n, installed_name)]
            if not info:
                if _dropped:
                    return {"skip": "only beta / patreon / builder builds "
                                    "are newer (" + ", ".join(_dropped)
                                    + ") and Settings discards them"}
                return {"skip": "itch.io lists no CSpect download for this "
                                "account (not owned, no download key, or "
                                "only BETA builds — betas are never "
                                "offered as updates)"}
            info = dict(info)
            info["discarded"] = _dropped
            info["installed_name"] = installed_name
            info["installed_exe"] = installed_exe
            info["newer"] = cspect_version_newer(
                info.get("version_name") or "", installed_name)
            return info

        def _on_result(info):
            try:
                skip = info.get("skip")
                if skip:
                    _log_update(ui_tr_now("CSpect update check: {reason}.").format(reason=skip))
                    return
                installed_name = info.get("installed_name")
                latest_name = info.get("version_name")
                if info.get("discarded"):
                    # Said before the verdict, so "up to date" below is
                    # read with the build that was left out in view.
                    _log_update(ui_tr_now(
                        "CSpect update check: {reason}.").format(
                            reason="skipped " + ", ".join(info["discarded"])
                            + " - Settings discards beta, patreon and "
                              "builder builds"))
                if not info.get("newer"):
                    _log_update(ui_tr_now(
                        "CSpect is up to date (installed {installed}, "
                        "latest {latest})."
                    ).format(installed=installed_name, latest=latest_name))
                    return
                _log_update(
                    ui_tr_now("CSpect update ▸ newer build available: "
                              "installed {installed}, latest {latest}."
                              ).format(installed=installed_name,
                                       latest=latest_name))
                # itch.io's download API carries no per-build changelog, so
                # point at the CSpect itch.io page where the release notes
                # live (the shared helper shows this as the "what's changed"
                # section, mirroring MAME / ZX Next Unite).
                _game_url = ((info.get("game") or {}).get("url")
                             or zxnu_itchio.CSPECT_ITCH_URL)
                info["notes"] = (
                    f"New CSpect build: {latest_name}\n\n"
                    "itch.io does not publish inline release notes for CSpect; "
                    "the full changelog is on the CSpect itch.io page:\n"
                    f"{_game_url}")
                _prompt_cspect_update(info)
            except Exception as exc:
                logging.info(f"CSpect update check result handling failed: {exc}")

        def _on_error(err):
            detail = (err[1] if isinstance(err, (tuple, list)) and len(err) > 1
                      else err)
            _log_update(ui_tr_now(
                "CSpect update check skipped: {reason}").format(reason=detail))
            logging.info(f"CSpect update check skipped: {detail}")

        _log_update(ui_tr_now(
            "Checking itch.io for a newer CSpect release…"))
        getit_run_in_thread(_job, _on_result, _on_error)

    # Expose so the startup sequence (and the itch.io post-login callback)
    # can kick the check once the config (enable flag + API key) has loaded.
    host._check_cspect_update_async = _check_cspect_update_async

    # ---- ZX Next Remote: the CSpect updater's twin (9.6.5) ---------------
    # Same gates, same logging voice, three deliberate differences:
    #  * the lookup goes through list_installable_uploads, so the
    #    maintainer's own account reaches the page as its CREATOR - the
    #    unpublished draft included (no download key exists for it);
    #  * saying Yes to the prompt opens a VERSION PICKER when several
    #    builds are listed (newest preselected) - each fetched build lands
    #    in its own files/<archive-stem>/ folder, side by side, which is
    #    the layout the future send-via-NextSync automation reads;
    #  * no emulator rescan on success - nothing executable was installed.

    def _start_zxnextremote_update_install(info, upload):
        if getattr(host, "_zxnextremote_update_installing", False):
            return
        host._zxnextremote_update_installing = True
        game = info.get("game") or {"url": ZXNEXTREMOTE_ITCH_URL,
                                    "title": "ZX Next Remote"}
        api_key = (configuration_dictionary.get(SETTING_ITCHIO_API_KEY, "")
                   or "").strip()
        name = upload.get("version_name") or "the chosen build"
        dest_dir = _cspect_update_dest_dir()   # the shared downloads/itchio root

        add_main_log_window(ui_tr_now(
            "ZXNextRemote update \u25b8 Starting download of {name} ({file}) "
            "from itch.io into {folder}.").format(
                name=name, file=upload.get("filename") or "archive",
                folder=dest_dir))

        sig = MameInstallSignals()
        sig.status.connect(lambda line: add_main_log_window(line),
                           Qt.QueuedConnection)
        host._zxnextremote_update_signals = sig

        def _log_cb(line):
            try:
                sig.status.emit(str(line))
            except RuntimeError:
                pass

        def _progress_cb(read, total):
            try:
                if total:
                    pct = min(100, int(read * 100 / total))
                    sig.status.emit(
                        f"ZXNextRemote update \u25b8 downloading\u2026 {pct}% "
                        f"({read / 1048576:.1f}/{total / 1048576:.1f} MB)")
                else:
                    sig.status.emit(
                        "ZXNextRemote update \u25b8 downloading\u2026 "
                        f"{read / 1048576:.1f} MB")
            except RuntimeError:
                pass

        def _job():
            return zxnu_itchio.install_zxnextremote_update(
                game, api_key, dest_dir, upload,
                key_id=info.get("key_id"),
                log_cb=_log_cb, progress_cb=_progress_cb)

        def _ok(extracted):
            host._zxnextremote_update_installing = False
            add_main_log_window(ui_tr_now(
                "ZXNextRemote update \u25b8 SUCCESS \u2014 {name} extracted "
                "to: {path}").format(name=name, path=extracted))
            # The Remote Explorer caches its "is a newer ZXNR build
            # installed?" disk probe, and with a SINGLE connected session
            # there is no menu-open gesture to refresh it (the tab strip
            # needs two sessions) \u2014 without this poke, the top-bar
            # "Update to x.y.z" link would not appear until the Next
            # reconnected, despite the build having just landed.
            _rew = getattr(host, "_re_widget", None)
            if _rew is not None:
                try:
                    _rew._zxnr_resolve_cache.clear()
                    _rew._update_next_path_label()
                except (RuntimeError, AttributeError):
                    pass
            try:
                host._show_toast(
                    "\u2705  ZX Next Remote downloaded",
                    ui_tr_now(
                        "ZX Next Remote {name} is unpacked in its own "
                        "version folder \u2014 ready to send to a Next over "
                        "NextSync.\r\n{extracted}").format(
                            name=name, extracted=extracted),
                    variant="green", duration_ms=9000)
            except Exception:
                pass

        def _err(err):
            host._zxnextremote_update_installing = False
            detail = (err[1] if isinstance(err, (tuple, list)) and len(err) > 1
                      else err)
            add_main_log_window(ui_tr_now(
                "ZXNextRemote update \u25b8 FAILED \u2014 {error}"
            ).format(error=detail))
            logging.error(f"ZXNextRemote update failed: {detail}")
            try:
                QMessageBox.warning(
                    host, "ZXNextRemote update failed",
                    "The ZX Next Remote update could not be completed.\n\n"
                    f"{detail}\n\n"
                    "You can retry later, or install it from the itch.io tab "
                    "(https://jclauzel.itch.io/zxnextremote).")
            except Exception:
                pass

        getit_run_in_thread(_job, _ok, _err)

    def _prompt_zxnextremote_update(info):
        """UI-thread dialog for a newer ZX Next Remote build. Unlike the
        CSpect twin, saying Yes offers the whole VERSION LIST when itch.io
        carries several builds - the user picks, newest preselected."""
        installed_name = info.get("installed_name") or "the current build"
        latest_name = info.get("version_name") or "a newer build"
        box = QMessageBox(host)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(ui_tr_now("ZX Next Remote update available"))
        box.setText(ui_tr_now(
            "A newer version of ZX Next Remote is available on itch.io.\n\n"
            "Installed: {installed}\nLatest: {latest}\n\n"
            "Download it now? (You will be able to pick the version.)"
        ).format(installed=installed_name, latest=latest_name))
        _attach_release_notes(box, info.get("notes"))
        yes = box.addButton(ui_tr_now("Yes"), QMessageBox.AcceptRole)
        box.addButton(ui_tr_now("Cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(yes)
        box.exec()
        if box.clickedButton() is not yes:
            add_main_log_window(ui_tr_now(
                "ZXNextRemote update \u25b8 user cancelled the update."))
            return
        uploads = info.get("uploads") or []
        chosen = uploads[0] if uploads else None
        if len(uploads) > 1:
            names = [u.get("version_name") or u.get("filename") or "?"
                     for u in uploads]
            label, ok = QInputDialog.getItem(
                host, ui_tr_now("Choose version to install"),
                ui_tr_now("ZX Next Remote versions on itch.io "
                          "(newest first):"),
                names, 0, False)
            if not ok:
                add_main_log_window(ui_tr_now(
                    "ZXNextRemote update \u25b8 user cancelled the update."))
                return
            chosen = uploads[names.index(label)]
        if chosen is None:
            return
        add_main_log_window(ui_tr_now(
            "ZXNextRemote update \u25b8 user chose to fetch {name}."
        ).format(name=chosen.get("version_name") or "?"))
        _start_zxnextremote_update_install(info, chosen)

    def _check_zxnextremote_update_async():
        if getattr(host, "_zxnextremote_update_checked", False):
            return
        if getattr(host, "_zxnextremote_update_installing", False):
            return
        pref = configuration_dictionary.get(
            SETTING_ZXNEXTREMOTE_UPDATE_CHECK, "").strip().lower()
        if pref in ("false", "0", "no"):
            return  # user disabled the check in Settings
        api_key = (configuration_dictionary.get(SETTING_ITCHIO_API_KEY, "")
                   or "").strip()
        if not api_key:
            return  # no itch.io account configured - nothing to check
        host._zxnextremote_update_checked = True
        app_dir = ZXNU_DATA_ROOT

        def _job():
            installed_name, installed_dir = \
                find_installed_zxnextremote_version(app_dir)
            if not installed_name:
                return {"skip": "no itch.io ZX Next Remote install was "
                                "found to update"}
            info = zxnu_itchio.latest_zxnextremote_upload(api_key)
            if not info:
                return {"skip": "itch.io lists no ZX Next Remote download "
                                "for this account (not the creator, not "
                                "owned, or only BETA builds)"}
            info = dict(info)
            info["installed_name"] = installed_name
            info["installed_dir"] = installed_dir
            # The ZXNR key, not the shared one: an install folder whose
            # name carries no readable version must never read as newer
            # (9.7.19). Compare the raw upload FILENAME - version_name is
            # a display stem, and an extension-less dotted name loses its
            # patch digit to os.path.splitext.
            info["newer"] = zxnextremote_version_newer(
                info.get("filename") or info.get("version_name") or "",
                installed_name)
            return info

        def _on_result(info):
            try:
                skip = info.get("skip")
                if skip:
                    _log_update(ui_tr_now(
                        "ZXNextRemote update check: {reason}."
                    ).format(reason=skip))
                    return
                installed_name = info.get("installed_name")
                latest_name = info.get("version_name")
                if not info.get("newer"):
                    _log_update(ui_tr_now(
                        "ZX Next Remote is up to date (installed "
                        "{installed}, latest {latest})."
                    ).format(installed=installed_name, latest=latest_name))
                    return
                _log_update(ui_tr_now(
                    "ZXNextRemote update \u25b8 newer build available: "
                    "installed {installed}, latest {latest}."
                ).format(installed=installed_name, latest=latest_name))
                _game_url = ((info.get("game") or {}).get("url")
                             or ZXNEXTREMOTE_ITCH_URL)
                info["notes"] = (
                    f"New ZX Next Remote build: {latest_name}\n\n"
                    "The full changelog is on the ZX Next Remote itch.io "
                    f"page:\n{_game_url}")
                _prompt_zxnextremote_update(info)
            except Exception as exc:
                logging.info(
                    f"ZXNextRemote update result handling failed: {exc}")

        def _on_error(err):
            detail = (err[1] if isinstance(err, (tuple, list)) and len(err) > 1
                      else err)
            _log_update(ui_tr_now(
                "ZXNextRemote update check skipped: {reason}"
            ).format(reason=detail))
            logging.info(f"ZXNextRemote update check skipped: {detail}")

        _log_update(ui_tr_now(
            "Checking itch.io for a newer ZX Next Remote release\u2026"))
        getit_run_in_thread(_job, _on_result, _on_error)

    host._check_zxnextremote_update_async = _check_zxnextremote_update_async

    # ── QLNextRemote (the QL port) update check (itch.io) ──────────────
    # The ZX Next Remote check's twin, gated on its own Settings toggle
    # (OFF by default) and reading its own itch.io page and download folder.
    # Simpler than the ZXNR one on purpose: the newest package only, no
    # version picker - the QL seat's update picks from what is installed.

    def _start_qlnextremote_update_install(info, upload):
        if getattr(host, "_qlnextremote_update_installing", False):
            return
        host._qlnextremote_update_installing = True
        game = info.get("game") or {"url": QLNEXTREMOTE_ITCH_URL,
                                    "title": "QLNextRemote"}
        api_key = (configuration_dictionary.get(SETTING_ITCHIO_API_KEY, "")
                   or "").strip()
        name = upload.get("version_name") or "the chosen package"
        dest_dir = _cspect_update_dest_dir()   # the shared downloads/itchio root
        add_main_log_window(ui_tr_now(
            "QLNextRemote update ▸ Starting download of {name} ({file}) "
            "from itch.io into {folder}.").format(
                name=name, file=upload.get("filename") or "archive",
                folder=dest_dir))
        sig = MameInstallSignals()
        sig.status.connect(lambda line: add_main_log_window(line),
                           Qt.QueuedConnection)
        host._qlnextremote_update_signals = sig

        def _log_cb(line):
            try:
                sig.status.emit(str(line))
            except RuntimeError:
                pass

        def _job():
            # The ZXNR installer takes the game it is given: the download
            # and the extract step key off the game's URL, so the QL page's
            # package lands under its own author/slug folder.
            return zxnu_itchio.install_zxnextremote_update(
                game, api_key, dest_dir, upload,
                key_id=info.get("key_id"), log_cb=_log_cb)

        def _ok(extracted):
            host._qlnextremote_update_installing = False
            add_main_log_window(ui_tr_now(
                "QLNextRemote update ▸ SUCCESS — {name} extracted "
                "to: {path}").format(name=name, path=extracted))
            # The Remote Explorer caches its "is a newer package installed?"
            # probe: poke it so a seated QL's top-bar link appears now. A
            # dict per QL flavor since 9.7.50 (QLNextRemote and QL Next
            # Transfer resolve different jobs of the one package) - cleared
            # in place, never rebound: a None here made the widget's next
            # on_ident .clear() raise inside a Qt slot.
            _rew = getattr(host, "_re_widget", None)
            if _rew is not None:
                try:
                    _rew._qlnr_resolve_cache.clear()
                    _rew._update_next_path_label()
                except (RuntimeError, AttributeError):
                    pass

        def _err(err):
            host._qlnextremote_update_installing = False
            detail = (err[1] if isinstance(err, (tuple, list)) and len(err) > 1
                      else err)
            add_main_log_window(ui_tr_now(
                "QLNextRemote update ▸ FAILED — {error}"
            ).format(error=detail))
            logging.error(f"QLNextRemote update failed: {detail}")

        getit_run_in_thread(_job, _ok, _err)

    def _prompt_qlnextremote_update(info):
        installed_name = info.get("installed_name") or "the current package"
        latest_name = info.get("version_name") or "a newer package"
        box = QMessageBox(host)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(ui_tr_now("QLNextRemote update available"))
        box.setText(ui_tr_now(
            "A newer version of QLNextRemote is available on itch.io.\n\n"
            "Installed: {installed}\nLatest: {latest}\n\n"
            "Download it now?").format(installed=installed_name,
                                       latest=latest_name))
        yes = box.addButton(ui_tr_now("Yes"), QMessageBox.AcceptRole)
        box.addButton(ui_tr_now("Cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(yes)
        box.exec()
        if box.clickedButton() is not yes:
            add_main_log_window(ui_tr_now(
                "QLNextRemote update ▸ user cancelled the update."))
            return
        uploads = info.get("uploads") or []
        if uploads:
            _start_qlnextremote_update_install(info, uploads[0])

    def _check_qlnextremote_update_async():
        if getattr(host, "_qlnextremote_update_checked", False):
            return
        if getattr(host, "_qlnextremote_update_installing", False):
            return
        pref = configuration_dictionary.get(
            SETTING_QLNEXTREMOTE_UPDATE_CHECK, "").strip().lower()
        if pref not in ("true", "1", "yes"):
            return  # off unless the user turned it on in Settings
        api_key = (configuration_dictionary.get(SETTING_ITCHIO_API_KEY, "")
                   or "").strip()
        if not api_key:
            return  # no itch.io account configured - nothing to check
        host._qlnextremote_update_checked = True
        app_dir = ZXNU_DATA_ROOT

        def _job():
            installed_name, installed_dir = \
                find_installed_qlnextremote_version(app_dir)
            info = zxnu_itchio.latest_qlnextremote_upload(api_key)
            if not info:
                return {"skip": "itch.io lists no QLNextRemote download "
                                "for this account (not the creator, not "
                                "owned, or only BETA builds)"}
            info = dict(info)
            info["installed_name"] = installed_name
            info["installed_dir"] = installed_dir
            # No package installed yet counts as "older": unlike ZXNR this
            # check is opt-in, so whoever turned it on wants the package.
            info["newer"] = (not installed_name) or qlnextremote_version_newer(
                info.get("filename") or info.get("version_name") or "",
                installed_name)
            return info

        def _on_result(info):
            try:
                skip = info.get("skip")
                if skip:
                    _log_update(ui_tr_now(
                        "QLNextRemote update check: {reason}."
                    ).format(reason=skip))
                    return
                installed_name = info.get("installed_name") or "none"
                latest_name = info.get("version_name")
                if not info.get("newer"):
                    _log_update(ui_tr_now(
                        "QLNextRemote is up to date (installed "
                        "{installed}, latest {latest})."
                    ).format(installed=installed_name, latest=latest_name))
                    return
                _log_update(ui_tr_now(
                    "QLNextRemote update ▸ newer package available: "
                    "installed {installed}, latest {latest}."
                ).format(installed=installed_name, latest=latest_name))
                _prompt_qlnextremote_update(info)
            except Exception as exc:
                logging.info(
                    f"QLNextRemote update result handling failed: {exc}")

        def _on_error(err):
            detail = (err[1] if isinstance(err, (tuple, list)) and len(err) > 1
                      else err)
            _log_update(ui_tr_now(
                "QLNextRemote update check skipped: {reason}"
            ).format(reason=detail))
            logging.info(f"QLNextRemote update check skipped: {detail}")

        _log_update(ui_tr_now(
            "Checking itch.io for a newer QLNextRemote release…"))
        getit_run_in_thread(_job, _on_result, _on_error)

    host._check_qlnextremote_update_async = _check_qlnextremote_update_async


    # Expose the emulator launch helpers so other UI surfaces (e.g. the
    # GalleryItemViewer action bars on GetIt / ZXDB / ZxArt) can trigger
    # the same launch logic as the main window buttons.
    host._launch_cspect_fn = launch_cspect
    host._launch_mame_fn   = launch_mame

    def _refresh_emulator_strips():
        """Redraw every vertical emulator strip in the app.

        Two panes carry one now - the NextSync tab's Remote Explorer and
        the SD Card tab's local explorer - and detection is not a Qt
        signal here, so each place that learns an emulator appeared or
        vanished calls this. Both hops are guarded: the Remote Explorer
        widget is built lazily and may not exist yet, and this can be
        reached while a pane is being torn down at shutdown.
        """
        refresh_re = getattr(host, "_re_refresh_emulators", None)
        if refresh_re is not None:
            try:
                refresh_re()
            except RuntimeError:
                pass                       # widget torn down mid-shutdown
        pane = getattr(host, "sdcard_explorer", None)
        if pane is not None:
            try:
                pane.refresh_emulator_strip()
            except RuntimeError:
                pass
    host._refresh_emulator_strips = _refresh_emulator_strips

    # ---- per-emulator colour (9.6.0) -----------------------------------
    # ONE colour per emulator, worn by THREE surfaces: the SD Card tab's
    # vertical strip, the Remote Explorer's strip and the SD Card tab's
    # Launch buttons. The request was explicit that they agree - "the
    # color picked for CSpect on the SD Card Utility will be the same one
    # for Launch CSpect" - so there is one map here rather than a setting
    # per surface, and every surface reads it through these two closures.
    #
    # Keyed by emulator_color_key, not by the label: the same emulator is
    # "Mame" in a strip, "Mame (flatpak)" with the Linux toggle on and
    # "🕹  Launch Mame" on the button, and all three must find one entry.
    def _emulator_color_map():
        try:
            _map = json.loads(str(configuration_dictionary.get(
                SETTING_EMULATOR_COLORS, "") or "{}"))
            return _map if isinstance(_map, dict) else {}
        except (ValueError, TypeError):
            return {}                  # hand-edited cfg: no colours, not a crash

    def emulator_color_for(name):
        """This emulator's picked colour as "#rrggbb", or None."""
        val = _emulator_color_map().get(emulator_color_key(name), "")
        return val if isinstance(val, str) and val else None
    host.emulator_color_for = emulator_color_for

    def _apply_emulator_button_colors():
        """Paint the SD Card tab's Launch buttons in their emulator's
        colour. The strips take theirs when they are rebuilt; the buttons
        are long-lived, so they are repainted here - on every pick and
        once more after the cfg is restored at startup."""
        for attr, label in (("button_start_cspect", "CSpect"),
                            ("button_start_mame", "Mame")):
            btn = getattr(host, attr, None)
            if btn is None:
                continue
            try:
                btn.setStyleSheet(
                    emulator_button_stylesheet(emulator_color_for(label)))
            except RuntimeError:
                pass                   # button torn down mid-shutdown
    host._apply_emulator_button_colors = _apply_emulator_button_colors

    def set_emulator_color(name, color):
        """Remember (or forget, on an empty *color*) one emulator's
        colour, persist it, and repaint every surface that wears it."""
        _map = _emulator_color_map()
        key = emulator_color_key(name)
        _map.pop(key, None)
        if color:
            _map[key] = str(color)
        configuration_dictionary[SETTING_EMULATOR_COLORS] = json.dumps(
            _map, separators=(",", ":"))
        save_configuration_file()
        _refresh_emulator_strips()
        _apply_emulator_button_colors()
    host.set_emulator_color = set_emulator_color

    def _wire_viewer_emulators(viewer, allow=True):
        """Add "Launch CSpect" / "Launch Mame" buttons to a
        GalleryItemViewer action bar (under "Send to SD card").

        A button is only wired/shown when the matching emulator is
        launchable *and* ``allow`` is True.  ``allow`` lets the ZXDB/ZxArt
        panes honour their ENABLE_DOWNLOAD_BUTTONS settings; GetIt passes the
        default (always allowed). MAME counts as launchable when a binary was
        detected or the Flatpak launch option is on, and its label/tooltip
        reflect the Flatpak mode — evaluated per call, so a viewer opened
        after toggling Flatpak picks up the current state.

        A shown button is *enabled* only when the emulator can actually
        start right now, and the reason it cannot becomes its tooltip —
        both straight from _emulator_launch_blocker, the same answer the
        SD Card tab's Launch buttons and both explorer strips show. So:
        CSpect needs the mounted image (its -mmc= comes from the hdfmonkey
        listing), MAME needs a valid image *file* selected (it boots the
        image directly), and NEITHER can start while another emulator
        still holds that image. The buttons stay visible but greyed out —
        in both the Qt (Classic) and pygame (Retro) viewers, which share
        this set_emulator_actions API.

        Wired once, when the viewer opens: a viewer left open across a
        change keeps the state it was given. That is the pre-existing
        behaviour and the launchers re-check on the click anyway, so a
        stale-enabled button refuses with the right message rather than
        starting an emulator that would fail."""
        cspect_ok = bool(allow) and getattr(host, "_cspect_executable_path", None) is not None
        mame_ok   = bool(allow) and host._mame_usable()
        _flatpak  = host._mame_flatpak_enabled()
        # ONE source of truth for "can this start right now, and if not
        # why" (9.6.2). This used to re-derive the image rules a third
        # time, which is how the viewers came to disagree with the SD Card
        # tab the moment a rule was added in only one of the three places.
        _cspect_why = _emulator_launch_blocker("CSpect")
        _mame_why   = _emulator_launch_blocker("MAME")
        try:
            host._wired_viewers[viewer] = allow
        except TypeError:
            pass                       # not weak-referenceable: wired once
        viewer.set_emulator_actions(
            cspect_cb=(host._launch_cspect_fn if cspect_ok else None),
            mame_cb=(host._launch_mame_fn if mame_ok else None),
            cspect_enabled=cspect_ok and not _cspect_why,
            mame_enabled=mame_ok and not _mame_why,
            # Both tooltips must stay non-empty: _wire_btn applies one only
            # `if tooltip:`, so an empty string leaves the PREVIOUS reason
            # on the button.
            cspect_tooltip=(_cspect_why or
                            "🕹  Launch CSpect with the loaded SD card image"),
            mame_tooltip=(_mame_why or
                          ("🕹  Launch MAME (via Flatpak) with the loaded image"
                           if _flatpak
                           else "🕹  Launch MAME with the loaded image")),
            mame_label=host._mame_launch_label(),
        )
    host._wire_viewer_emulators = _wire_viewer_emulators
    # The viewers wired so far, weakly: a closed viewer simply drops out.
    host._wired_viewers = weakref.WeakKeyDictionary()

    def _rewire_open_viewers():
        for viewer, allow in list(host._wired_viewers.items()):
            try:
                _wire_viewer_emulators(viewer, allow)
            except RuntimeError:       # its C++ side is gone
                host._wired_viewers.pop(viewer, None)
            except Exception:
                logging.exception("could not re-wire a gallery viewer")
                host._wired_viewers.pop(viewer, None)
    host._rewire_open_viewers = _rewire_open_viewers

    # ── OpenAL 1.1 guided install (CSpect sound on Windows) ──────────────
    # After an itch.io CSpect install, zxnu_main's detection toast checks
    # is_openal_installed() (privilege-free: system DLL + read-only registry
    # scan) and calls _offer_openal_install when the runtime is missing. The
    # chain mirrors the hdfmonkey one: two individually-logged steps, and the
    # elevation is done by oalinst.exe's own UAC manifest — the app itself
    # never runs elevated.
    def _openal_downloads_root():
        root = os.path.join(ZXNU_DATA_ROOT, DOWNLOADS_OPENAL_DIRNAME)
        os.makedirs(root, exist_ok=True)
        return root

    def _download_openal_zip():
        """STEP 1 — fetch the official installer archive (OPENAL_DOWNLOAD_URL)
        into downloads/openal/, reusing an already-downloaded copy when one is
        present (offline retry). Returns the zip path, or None on failure."""
        downloads_root = _openal_downloads_root()
        dest_zip = os.path.join(downloads_root, OPENAL_INSTALLER_ZIP_FILENAME)
        try:
            if os.path.getsize(dest_zip) > 0 and zipfile.is_zipfile(dest_zip):
                add_main_log_window(
                    f"OpenAL: using the already-downloaded archive at "
                    f"{dest_zip}.")
                return dest_zip
        except OSError:
            pass
        add_main_log_window(
            f"OpenAL: [1/2] downloading the installer from "
            f"{OPENAL_DOWNLOAD_URL} ...")
        logging.info(f"OpenAL download: requesting {OPENAL_DOWNLOAD_URL}")
        try:
            req = urllib.request.Request(
                OPENAL_DOWNLOAD_URL, headers={"User-Agent": ZXART_USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
        except Exception as e:
            add_main_log_window(
                f"OpenAL: download failed — {e}. You can install it manually "
                f"from {OPENAL_WEBSITE_URL}")
            logging.error(f"OpenAL download error: {e}")
            return None
        # A genuine zip starts with the 'PK' magic — anything else is an
        # error/HTML page that would only fail later in the extract step.
        if data[:2] != b"PK":
            add_main_log_window(
                f"OpenAL: the server did not return a zip archive. You can "
                f"install it manually from {OPENAL_WEBSITE_URL}")
            logging.error("OpenAL download: response is not a zip")
            return None
        try:
            with open(dest_zip, "wb") as f:
                f.write(data)
        except OSError as e:
            add_main_log_window(f"OpenAL: could not save {dest_zip} — {e}")
            logging.error(f"OpenAL download save error: {e}")
            return None
        add_main_log_window(
            f"OpenAL: downloaded {len(data):,} bytes to {dest_zip}.")
        return dest_zip

    def _openal_install_failed_box():
        box = QMessageBox(host)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(ui_tr_now("Download Failed"))
        # Rich text so the manual-install link is clickable.
        box.setTextFormat(Qt.RichText)
        box.setText(ui_tr_now(
            "The OpenAL download failed — see the log for details. You can "
            "install it manually from {url}").format(
                url=f'<a href="{OPENAL_WEBSITE_URL}">{OPENAL_WEBSITE_URL}</a>'))
        box.exec()

    def _run_openal_installer():
        """STEP 2 — unpack oalinst.exe next to the zip and launch it. The
        installer is run interactively on purpose (the user sees and approves
        what is being installed); Windows shows its own UAC prompt for it.
        Returns True once the installer has been launched."""
        zip_path = _download_openal_zip()
        if not zip_path:
            _openal_install_failed_box()
            return False
        add_main_log_window(
            f"OpenAL: [2/2] extracting the installer from {zip_path} ...")
        try:
            exe_path = extract_oalinst_from_zip(
                zip_path, _openal_downloads_root())
        except Exception as e:
            add_main_log_window(f"OpenAL: could not extract oalinst.exe — {e}")
            logging.error(f"OpenAL extract error: {e}")
            _openal_install_failed_box()
            return False
        try:
            os.startfile(exe_path)
        except Exception as e:
            add_main_log_window(
                f"OpenAL: could not launch {exe_path} ({e}). Run it manually "
                f"from that location.")
            logging.error(f"OpenAL launch error: {e}")
            _openal_install_failed_box()
            return False
        add_main_log_window(
            "OpenAL: installer launched — follow its prompts (Windows will "
            "ask for administrator approval). CSpect sound works once it "
            "finishes; no app restart is needed.")
        logging.info(f"OpenAL: launched installer {exe_path}")
        return True

    def _offer_openal_install():
        """Ask before touching the network or launching an installer: CSpect
        was just installed from itch.io on Windows and no OpenAL 1.1 runtime
        was detected — offer the guided install, a browser fallback, or
        nothing. UI thread only."""
        box = QMessageBox(host)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(ui_tr_now("Install OpenAL?"))
        # Rich text so the openal.org link is clickable right in the dialog
        # (QMessageBox opens it in the default browser). OpenAL is
        # third-party software, so the dialog says so, credits its authors,
        # and only proceeds on an explicit accept.
        box.setTextFormat(Qt.RichText)
        box.setText(ui_tr_now(
            "On Windows CSpect needs the <b>OpenAL 1.1</b> audio library "
            "for sound, and it was not detected on this machine — without "
            "it CSpect runs silent.<br><br>"
            "OpenAL is separate, third-party software — many thanks to its "
            "authors: {url}<br><br>"
            "Download the official installer (oalinst.exe) from openal.org "
            "and run it now?<br><br>"
            "Windows will ask for administrator approval when the installer "
            "starts — the app itself never runs elevated.").format(
                url='<a href="https://www.openal.org/">'
                    "https://www.openal.org/</a>"))
        install_btn = box.addButton(
            ui_tr_now("Download and run the OpenAL installer"),
            QMessageBox.AcceptRole)
        site_btn = box.addButton(
            ui_tr_now("Open openal.org"), QMessageBox.ActionRole)
        box.addButton(ui_tr_now("Cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(install_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is install_btn:
            return _run_openal_installer()
        if clicked is site_btn:
            try:
                webbrowser.open(OPENAL_WEBSITE_URL)
            except Exception as e:
                add_main_log_window(
                    f"OpenAL: could not open the browser ({e}).")
            add_main_log_window(
                f"OpenAL: download the installer from {OPENAL_WEBSITE_URL} — "
                f"CSpect has no sound on Windows until it is installed.")
            return False
        add_main_log_window(
            f"OpenAL: skipped — CSpect will have no sound on Windows until "
            f"OpenAL 1.1 is installed from {OPENAL_WEBSITE_URL}.")
        return False
    host._offer_openal_install = _offer_openal_install

    # ── UARTRS232 plugin offer after an itch.io CSpect install / update ──
    # (9.7.58) A CSpect build has just landed from itch.io - a first install,
    # or the update chain's newer one. Each build lives in its OWN version
    # folder, so the plugin an older build carried does not come along, and a
    # user who has never heard of the plugin would only meet it by reading
    # Settings. The install paths arm host._cspect_esp_plugin_offer_pending
    # (the OpenAL notice's pattern), the detection toast in zxnu_main
    # consumes it once the new build is ADOPTED and schedules this.
    #
    # Two questions, in this order: install the plugin into the CSpect now in
    # use; then, when Settings -> "RS232 ESP Emulation (CSpect)" is off, turn
    # it on - asked only once the plugin is there, since ticking the box
    # after a "not now" would install it at the next launch behind the
    # user's back. Nothing at all is asked when there is nothing to do.
    def _offer_cspect_esp_plugin(_tries=0):
        """UI thread only. Returns True when the CSpect in use ends up with
        the app's build of the plugin."""
        # Never on top of another dialog: the OpenAL offer opens 400 ms
        # after the same toast, and a second modal over it is two questions
        # at once. Wait for the screen to be free (bounded: five minutes).
        if QApplication.activeModalWidget() is not None:
            if _tries < 600:
                QTimer.singleShot(
                    500, lambda: _offer_cspect_esp_plugin(_tries + 1))
            return False
        cspect_exe = getattr(host, "_cspect_executable_path", None)
        if not (cspect_exe and os.path.isfile(cspect_exe)):
            return False
        folder = os.path.dirname(os.path.abspath(cspect_exe))
        enabled = cspect_rs232_esp_enabled(configuration_dictionary)
        installed = plugin_is_current(folder)
        installed_line = ""
        if not installed:
            box = QMessageBox(host)
            box.setIcon(QMessageBox.Question)
            box.setWindowTitle(ui_tr_now("Install the UARTRS232 plugin?"))
            box.setTextFormat(Qt.RichText)
            box.setText(ui_tr_now(
                "ZX Next Unite can give the ZX Spectrum Next emulated by "
                "CSpect a working <b>ESP (Wi-Fi module)</b> without any "
                "hardware: its <b>UARTRS232</b> plugin connects the emulated "
                "Next to the app's RS232 ESP emulation, so .sync5, ZX Next "
                "Remote and the NextZXOS WiFi tools reach your network "
                "through this PC.<br><br>"
                "Install the plugin (UARTRS232.dll) into the CSpect that was "
                "just installed?<br><br>{folder}").format(
                    folder=html.escape(folder)))
            install_btn = box.addButton(
                ui_tr_now("Install the UARTRS232 plugin"),
                QMessageBox.AcceptRole)
            box.addButton(ui_tr_now("Not now"), QMessageBox.RejectRole)
            box.setDefaultButton(install_btn)
            box.exec()
            if box.clickedButton() is not install_btn:
                add_main_log_window(
                    "UARTRS232: skipped - " + (
                        "it is installed at the next CSpect launch while "
                        "'RS232 ESP Emulation (CSpect)' stays ticked in "
                        "Settings." if enabled else
                        "tick 'RS232 ESP Emulation (CSpect)' in Settings and "
                        "the next CSpect launch installs it."))
                return False
            verdict, detail = deploy_plugin(folder)
            logging.info("UARTRS232 plugin offered after a CSpect install, "
                         "%s: %s (%s)", folder, verdict, detail)
            if verdict == DEPLOY_FAILED:
                failed = ui_tr_now(
                    "RS232 ESP: the UARTRS232 plugin could not be "
                    "copied into {folder} ({error}); CSpect starts "
                    "without the RS232 ESP emulation.").format(
                        folder=folder, error=detail)
                add_main_log_window(failed)
                QMessageBox.warning(
                    host, ui_tr_now("UARTRS232 plugin not installed"), failed)
                return False
            installed = True
            installed_line = ui_tr_now(
                "RS232 ESP: the UARTRS232 plugin {version} was "
                "installed in the CSpect folder {folder}.").format(
                    version=plugin_version(), folder=folder)
            add_main_log_window(installed_line)

        enabled_line = ""
        if not enabled:
            box = QMessageBox(host)
            box.setIcon(QMessageBox.Question)
            box.setWindowTitle(
                ui_tr_now("Enable the RS232 ESP emulation for CSpect?"))
            box.setTextFormat(Qt.RichText)
            box.setText(ui_tr_now(
                "The UARTRS232 plugin is installed. It is used while "
                "<b>RS232 ESP Emulation (CSpect)</b> is ticked in Settings - "
                "and that box is not ticked yet.<br><br>"
                "Enable it now? A CSpect launched from the app then gives "
                "the emulated Next network access. Untick the box in "
                "Settings at any time to launch without it."))
            enable_btn = box.addButton(
                ui_tr_now("Enable it now"), QMessageBox.AcceptRole)
            box.addButton(ui_tr_now("Not now"), QMessageBox.RejectRole)
            box.setDefaultButton(enable_btn)
            box.exec()
            if box.clickedButton() is enable_btn:
                checkbox = getattr(
                    host, "settings_cspect_rs232_esp_checkbox", None)
                if checkbox is not None:
                    # Its own handler saves the setting and lights the
                    # widgets the two toggles share.
                    checkbox.setChecked(True)
                else:
                    configuration_dictionary[SETTING_CSPECT_RS232_ESP] = "true"
                    save_configuration_file()
                enabled_line = ui_tr_now(
                    "RS232 ESP: the emulation is now enabled for CSpect - "
                    "the next CSpect launched from the app gives the "
                    "emulated Next network access.")
                add_main_log_window(enabled_line)
            else:
                add_main_log_window(
                    "UARTRS232: the plugin is installed; tick 'RS232 ESP "
                    "Emulation (CSpect)' in Settings to use it.")

        if installed_line or enabled_line:
            try:
                host._show_toast(
                    "✅  UARTRS232 plugin installed",
                    "\r\n".join(
                        line for line in (installed_line, enabled_line) if line),
                    variant="green", duration_ms=9000)
            except (RuntimeError, AttributeError):
                logging.exception("could not show the UARTRS232 toast")
        return installed
    host._offer_cspect_esp_plugin = _offer_cspect_esp_plugin

    # ── RS232 ESP emulation offer after a MAME install / update (9.7.63) ──
    # The MAME twin of the CSpect offer above, scheduled by
    # _mame_finish_install (the in-app installer AND the startup update's
    # install share it). MAME needs no plugin - launch_mame picks the
    # built-in esp8266_at card or the null_modem + espemu path per launch -
    # so there is ONE question, and only while Settings -> "RS232 ESP
    # Emulation (Mame)" is off; a yes ticks that box, whose own handler
    # saves the setting and lights the shared widgets.
    def _offer_mame_esp_emulation(_tries=0):
        """UI thread only. Returns True when the MAME emulation ends up
        enabled (already on, or just turned on)."""
        if QApplication.activeModalWidget() is not None:
            if _tries < 600:
                QTimer.singleShot(
                    500, lambda: _offer_mame_esp_emulation(_tries + 1))
            return False
        if mame_rs232_esp_enabled(configuration_dictionary):
            return True
        box = QMessageBox(host)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(
            ui_tr_now("Enable the RS232 ESP emulation for MAME?"))
        box.setTextFormat(Qt.RichText)
        box.setText(ui_tr_now(
            "ZX Next Unite can give the ZX Spectrum Next emulated by MAME a "
            "working <b>ESP (Wi-Fi module)</b> without any hardware, so "
            ".sync5, ZX Next Remote and the NextZXOS WiFi tools reach your "
            "network through this PC. A MAME build that offers the built-in "
            "<b>esp8266_at</b> card (the ZX Spectrum Next MAME fork) is "
            "launched with it; any other MAME gets the app's RS232 ESP "
            "emulation over a null modem link.<br><br>"
            "Enable it now? A MAME launched from the app then gives the "
            "emulated Next network access. Untick <b>RS232 ESP Emulation "
            "(Mame)</b> in Settings at any time to launch without it."))
        enable_btn = box.addButton(
            ui_tr_now("Enable it now"), QMessageBox.AcceptRole)
        box.addButton(ui_tr_now("Not now"), QMessageBox.RejectRole)
        box.setDefaultButton(enable_btn)
        box.exec()
        if box.clickedButton() is not enable_btn:
            add_main_log_window(
                "RS232 ESP: skipped - tick 'RS232 ESP Emulation (Mame)' in "
                "Settings to give the emulated Next a Wi-Fi module.")
            return False
        checkbox = getattr(host, "settings_rs232_esp_checkbox", None)
        if checkbox is not None:
            checkbox.setChecked(True)      # its handler saves and lights
        else:
            configuration_dictionary[SETTING_MAME_RS232_ESP] = "true"
            save_configuration_file()
        enabled_line = ui_tr_now(
            "RS232 ESP: the emulation is now enabled for MAME - the next "
            "MAME launched from the app gives the emulated Next network "
            "access.")
        add_main_log_window(enabled_line)
        logging.info("RS232 ESP emulation enabled for MAME after an install")
        try:
            host._show_toast(
                "✅  RS232 ESP emulation enabled for MAME", enabled_line,
                variant="green", duration_ms=9000)
        except (RuntimeError, AttributeError):
            logging.exception("could not show the MAME RS232 ESP toast")
        return True
    host._offer_mame_esp_emulation = _offer_mame_esp_emulation

    # Expose the closures the rest of __init__ wires to widgets by bare name
    # (re-bound to bare locals at the call site). launch_cspect/launch_mame
    # are already exposed above as host._launch_cspect_fn/_launch_mame_fn.
    host.set_cspect_screen_size = set_cspect_screen_size
    host.set_cspect_sound_on_off = set_cspect_sound_on_off
    host.set_cspect_vsync_on_off = set_cspect_vsync_on_off
    host.set_cspect_joystick_on_off = set_cspect_joystick_on_off
    host.set_cspect_mouse_on_off = set_cspect_mouse_on_off
    host.set_cspect_display_frequency = set_cspect_display_frequency
    host.set_cspect_esc = set_cspect_esc
    host.set_mame_aspect = set_mame_aspect
    host.set_mame_sound = set_mame_sound
    host.set_mame_mouse = set_mame_mouse
    host.set_mame_joystick = set_mame_joystick
    host.set_mame_esc = set_mame_esc
    host.open_cspect_configuration_file = open_cspect_configuration_file
    host.install_mame = install_mame


def build_hdfmonkey_install_ops(
    host,
    *,
    _update_mame_controls,
    _update_cspect_controls,
    _start_hdfmonkey_button_animation,
    _stop_hdfmonkey_button_animation,
    load_image,
    add_main_log_window,
):
    """Define the hdfmonkey download/install/discovery chain (no widgets).

    The jjjs zip-inside-a-zip download + per-platform extract, the manual-
    download fallback prompt, the install-button flow, binary discovery
    (_hdfmonkey_binary_found — note os.path.dirname(__file__) still resolves
    to the app directory: every module ships side by side in source,
    PyInstaller and pip layouts alike) and the missing-hdfmonkey prompt
    signal wiring.
    """
    def _hdfmonkey_downloads_root():
        """Top-level ``downloads`` folder next to the app (created if needed).
        This is where the auto-download saves the jjjs zip and where the
        manual-fallback flow asks the user to drop a hand-downloaded copy."""
        app_dir = ZXNU_DATA_ROOT
        root = os.path.join(app_dir, DOWNLOADS_ROOT_DIRNAME)
        os.makedirs(root, exist_ok=True)
        return root

    def _download_hdfmonkey_zip():
        """STEP 1 — download the jjjs hdfmonkey archive from
        HDF_MONKEY_JJJS_URL into the downloads folder.

        Logs each stage (URL, HTTP status, content type/length, bytes read,
        save location) so a failure points at the real cause. Returns the
        saved zip path on success, or None on failure — importantly it detects
        the common specnext.com case where an HTML login / anti-robot page is
        returned with a 200 status instead of the actual attachment, rather
        than letting that non-zip flow through to a confusing extract error.
        """
        downloads_root = _hdfmonkey_downloads_root()
        dest_zip = os.path.join(downloads_root, HDF_MONKEY_JJJS_ZIP_FILENAME)
        add_main_log_window(f"hdfmonkey: [1/2] downloading archive from {HDF_MONKEY_JJJS_URL} ...")
        logging.info(f"hdfmonkey download: requesting {HDF_MONKEY_JJJS_URL}")
        try:
            req = urllib.request.Request(
                HDF_MONKEY_JJJS_URL, headers={"User-Agent": ZXART_USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                content_type = resp.headers.get("Content-Type", "") or ""
                content_length = resp.headers.get("Content-Length", "") or ""
                final_url = resp.geturl()
                add_main_log_window(
                    f"hdfmonkey: server responded HTTP {status}; "
                    f"Content-Type='{content_type}', "
                    f"Content-Length='{content_length or 'unknown'}'.")
                logging.info(
                    f"hdfmonkey download: HTTP {status} type={content_type!r} "
                    f"len={content_length!r} final_url={final_url!r}")
                data = resp.read()
        except urllib.error.HTTPError as e:
            add_main_log_window(
                f"hdfmonkey: download failed — server returned HTTP {e.code} "
                f"{e.reason}. specnext.com may require a forum login or an "
                f"anti-robot confirmation before the file can be downloaded.")
            logging.error(f"hdfmonkey download HTTPError: {e.code} {e.reason}")
            return None
        except urllib.error.URLError as e:
            add_main_log_window(
                f"hdfmonkey: download failed — could not reach "
                f"{HDF_MONKEY_JJJS_URL} ({e.reason}). Check your internet "
                f"connection, or a firewall/proxy blocking the request.")
            logging.error(f"hdfmonkey download URLError: {e.reason}")
            return None
        except Exception as e:
            add_main_log_window(f"hdfmonkey: download failed — {e}")
            logging.error(f"hdfmonkey download error: {e}")
            return None

        add_main_log_window(f"hdfmonkey: downloaded {len(data):,} bytes.")
        logging.info(f"hdfmonkey download: read {len(data)} bytes")

        # Guard against the forum returning an HTML login / anti-robot / error
        # page (often with a 200 status) instead of the real attachment. A
        # genuine zip starts with the 'PK' local-file-header magic.
        if data[:2] != b"PK":
            head = data[:200].decode("utf-8", "replace").strip()
            head = " ".join(head.split())
            lower = data[:1024].lower()
            looks_html = b"<html" in lower or b"<!doctype" in lower
            if looks_html:
                add_main_log_window(
                    "hdfmonkey: the server returned a web page, not the zip "
                    "file — this usually means specnext.com is asking for a "
                    "login or an anti-robot confirmation before the download "
                    "starts.")
            else:
                add_main_log_window(
                    "hdfmonkey: the downloaded data is not a zip file "
                    f"(it begins with: {head!r}).")
            logging.error(
                f"hdfmonkey download: not a zip (html={looks_html}); "
                f"head={head!r}")
            return None

        try:
            with open(dest_zip, "wb") as f:
                f.write(data)
        except OSError as e:
            add_main_log_window(
                f"hdfmonkey: could not save the downloaded zip to "
                f"{dest_zip} — {e}")
            logging.error(f"hdfmonkey download save error: {e}")
            return None

        # Verify the pinned SHA-256 BEFORE anything touches the archive:
        # a corrupted or tampered download is refused, not extracted.
        actual = sha256_of_file(dest_zip)
        if actual.lower() != HDF_MONKEY_JJJS_SHA256:
            add_main_log_window(
                "hdfmonkey: SHA-256 mismatch on the downloaded archive "
                f"(expected {HDF_MONKEY_JJJS_SHA256[:12]}…, got {actual[:12]}…) "
                "— refusing to extract it. Retry the download, or install "
                "hdfmonkey manually (see the wiki).")
            logging.error(
                f"hdfmonkey download hash mismatch: expected "
                f"{HDF_MONKEY_JJJS_SHA256}, got {actual}")
            try:
                os.remove(dest_zip)
            except OSError:
                pass
            return None
        add_main_log_window(
            f"hdfmonkey: saved archive to {dest_zip} (SHA-256 verified).")
        logging.info(f"hdfmonkey download: saved {dest_zip}")
        return dest_zip

    def _install_hdfmonkey_from_zip(zip_path, keep_zip=False):
        """STEP 2 — extract this platform's hdfmonkey binary out of a jjjs
        archive (auto-downloaded or manually dropped) into
        downloads/hdfmonkey/<platform>/.

        The extracted binary is recorded so execute_hdf_monkey prefers it and
        re-discovered on the next launch by find_hdfmonkey_in_downloads (so
        this works on Windows, Linux and macOS). Returns the installed binary
        path on success, or None on failure. ``keep_zip`` leaves a
        user-provided archive in place; an auto-downloaded one is removed once
        it has been unpacked.
        """
        app_dir = ZXNU_DATA_ROOT
        dest_root = os.path.join(app_dir, DOWNLOADS_HDFMONKEY_DIRNAME)
        add_main_log_window(
            f"hdfmonkey: [2/2] extracting the build for this platform from "
            f"{zip_path} ...")
        logging.info(f"hdfmonkey install: extracting from {zip_path}")
        try:
            hdfmonkey_path = extract_hdfmonkey_from_jjjs_zip(zip_path, dest_root)
        except Exception as e:
            add_main_log_window(
                f"hdfmonkey: could not extract the binary from {zip_path} — "
                f"{e}. The archive may be incomplete or corrupted; try "
                f"downloading it again.")
            logging.error(f"hdfmonkey install extract error: {e}")
            return None
        finally:
            if not keep_zip:
                try:
                    os.remove(zip_path)
                except OSError:
                    pass
        add_main_log_window(f"hdfmonkey: extracted binary to {hdfmonkey_path}.")
        logging.info(f"hdfmonkey install: extracted {hdfmonkey_path}")
        return hdfmonkey_path

    def _finish_hdfmonkey_install(hdfmonkey_path):
        """Common UI updates once hdfmonkey has been installed (whether via
        the automatic download or the manual-drop fallback)."""
        host._hdfmonkey_executable_path = hdfmonkey_path
        host.button_new_folder.setVisible(True)
        host.button_rename.setVisible(True)
        host.button_delete_files.setVisible(True)
        host.download_and_install_hdfmonkey_button.setVisible(False)
        # hdfmonkey is now installed — stop the yellow attention pulse and
        # restore the button's normal look straight away.
        _stop_hdfmonkey_button_animation()
        logging.info(f"Successfully installed hdfmonkey: {hdfmonkey_path}")
        add_main_log_window(f"Successfully installed hdfmonkey: {hdfmonkey_path}")

        # Confirm the install with a green toast (like the emulator detection
        # one) showing where the binary landed on disk.
        host._show_hdfmonkey_installed_toast(hdfmonkey_path)

        # Windows only: when the OpenAL 1.1 runtime CSpect needs for sound is
        # also missing (the button label promised "and OpenAL" in that case),
        # chain straight into the guided OpenAL install offer
        # (build_emulator_ops). Deferred a beat so the toast paints before
        # the modal opens. is_openal_installed() is always True on
        # Linux/macOS, where OpenAL ships with the OS.
        if not is_openal_installed():
            add_main_log_window(
                "OpenAL: not detected — offering the guided install "
                "(CSpect has no sound on Windows without it).")
            QTimer.singleShot(400, host._offer_openal_install)

        # Reload the currently-selected image straight away so the file
        # explorer repopulates without the user having to reopen it via
        # "Select NextZXOS disk Image". The extract succeeded and
        # _hdfmonkey_executable_path now points at a verified binary, so
        # there's no need to re-probe first; load_image() restores the
        # controls once the (async) listing completes, and safely no-ops when
        # no image is selected.
        load_image()

    def _try_install_hdfmonkey_from_manual_zip():
        """Look for a jjjs hdfmonkey zip the user dropped into the downloads
        folder and, if a valid one is found, install from it. Returns True on
        a successful install."""
        app_dir = ZXNU_DATA_ROOT
        manual_zip = find_hdfmonkey_jjjs_zip_in_downloads(app_dir)
        if not manual_zip:
            return False
        add_main_log_window(
            f"hdfmonkey: found a manually-downloaded archive at "
            f"{manual_zip} — installing from it.")
        logging.info(f"hdfmonkey: installing from manual zip {manual_zip}")
        # Leave a hand-placed archive in place so the user can retry offline.
        hdfmonkey_path = _install_hdfmonkey_from_zip(manual_zip, keep_zip=True)
        if hdfmonkey_path:
            _finish_hdfmonkey_install(hdfmonkey_path)
            return True
        return False

    def _prompt_manual_hdfmonkey_download():
        """After an automatic download failure, invite the user to fetch the
        zip in a browser and drop it into the downloads folder, then retry
        detecting it from there. Returns True if a manually-dropped zip was
        subsequently found and installed."""
        downloads_root = _hdfmonkey_downloads_root()
        box = QMessageBox(host)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(ui_tr_now("hdfmonkey download failed"))
        box.setText(ui_tr_now(
            "The automatic hdfmonkey download from specnext.com failed — the "
            "forum may be asking for a login or an anti-robot confirmation "
            "before the download can start (see the log for details).\n\n"
            "You can install it manually instead:\n"
            "1. Click 'Open download page' below (or browse to\n"
            "    {url} ).\n"
            "2. Download the hdfmonkey .zip file.\n"
            "3. Drop the downloaded .zip into this EXACT folder — the app has "
            "already created it, and the 'Open downloads folder' button below "
            "opens it so nothing needs to be typed:\n"
            "    {folder}\n"
            "4. Click \"I've dropped the zip - try again\".").format(
                url=HDF_MONKEY_JJJS_URL, folder=downloads_root))
        open_page_btn = box.addButton(ui_tr_now("Open download page"), QMessageBox.ActionRole)
        open_folder_btn = box.addButton(ui_tr_now("Open downloads folder"), QMessageBox.ActionRole)
        retry_btn = box.addButton(ui_tr_now("I've dropped the zip - try again"),
                                QMessageBox.AcceptRole)
        box.addButton(ui_tr_now("Cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(retry_btn)
        while True:
            box.exec()
            clicked = box.clickedButton()
            if clicked is open_page_btn:
                try:
                    webbrowser.open(HDF_MONKEY_JJJS_URL)
                    add_main_log_window(
                        f"hdfmonkey: opened {HDF_MONKEY_JJJS_URL} in your "
                        f"browser. Save the .zip into {downloads_root}, then "
                        f"click 'try again'.")
                except Exception as e:
                    add_main_log_window(
                        f"hdfmonkey: could not open the browser automatically "
                        f"({e}). Please browse to {HDF_MONKEY_JJJS_URL} "
                        f"manually.")
                continue  # reshow the dialog so the user can retry afterwards
            if clicked is open_folder_btn:
                try:
                    if sys.platform == "win32":
                        os.startfile(downloads_root)
                    elif sys.platform == "darwin":
                        subprocess.Popen(["open", downloads_root])
                    else:
                        subprocess.Popen(["xdg-open", downloads_root])
                except Exception as e:
                    add_main_log_window(
                        f"hdfmonkey: could not open {downloads_root} ({e}).")
                continue
            if clicked is retry_btn:
                if _try_install_hdfmonkey_from_manual_zip():
                    return True
                add_main_log_window(
                    f"hdfmonkey: no valid hdfmonkey .zip found in "
                    f"{downloads_root} yet. Download it from "
                    f"{HDF_MONKEY_JJJS_URL} and drop the .zip there, then try "
                    f"again.")
                continue  # let the user place the file and retry
            return False  # Cancel / dialog closed

    def download_and_install_hdflonkey():
        """Install hdfmonkey in two explicit, individually-logged steps:
        download the jjjs archive, then extract this platform's binary. If a
        valid archive is already sitting in the downloads folder (e.g. the
        user dropped one after a previous failure) it is used directly; if the
        automatic download fails, the manual browser-download fallback is
        offered."""
        # Use an already-present (manually-dropped) archive first — this makes
        # a retry after the manual route succeed without hitting the network
        # again, and keeps the whole flow working when specnext.com blocks us.
        if _try_install_hdfmonkey_from_manual_zip():
            return True

        zip_path = _download_hdfmonkey_zip()
        if not zip_path:
            # Download blocked/failed — offer the manual browser route (drop
            # the zip into downloads, then detect it from there).
            return _prompt_manual_hdfmonkey_download()

        hdfmonkey_path = _install_hdfmonkey_from_zip(zip_path, keep_zip=False)
        if not hdfmonkey_path:
            # A file downloaded but could not be unpacked — the cleanest
            # recovery is a fresh (manual) download.
            add_main_log_window(
                "hdfmonkey: you can install it manually from "
                "https://github.com/gasman/hdfmonkey , or (recommended) do a "
                "full CSpect install from the itch.io tab, which also bundles "
                "hdfmonkey.")
            return _prompt_manual_hdfmonkey_download()

        _finish_hdfmonkey_install(hdfmonkey_path)
        return True

    def _on_hdfmonkey_button_clicked():
        """Button handler for "Download and install HDF Monkey". Shows an
        intermediary tip about the itch.io end-to-end CSpect install (which
        also bundles hdfmonkey) before running the standalone hdfmonkey
        download, so the user can choose the fuller route instead."""
        box = QMessageBox(host)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle(ui_tr_now("Install hdfmonkey"))
        box.setText(ui_tr_now(
            "TIP: Did you know that if you have purchased CSpect from "
            "itch.io you can do a full end-to-end CSpect install from "
            "there?\n\n"
            "CSpect ships with hdfmonkey bundled inside it, so that route "
            "needs no separate hdfmonkey install — the app finds and uses "
            "the bundled copy automatically.\n\n"
            "Simply log into your itch.io account in the itch.io tab, "
            "navigate to CSpect and click Install.\n\n"
            "Do you still want to install hdfmonkey only, or abort and then "
            "make an end-to-end install of CSpect using itch.io?"))
        continue_btn = box.addButton(
            ui_tr_now("Continue hdfmonkey standalone install"),
            QMessageBox.AcceptRole)
        box.addButton(ui_tr_now("Cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(continue_btn)
        box.exec()
        if box.clickedButton() is continue_btn:
            return download_and_install_hdflonkey()
        return False

    def show_hdf_monkey_download_and_install_buttons():
        # The button doubles as the OpenAL entry point: on Windows, when the
        # OpenAL 1.1 runtime CSpect needs for sound is missing too, the
        # standalone install chain also offers it afterwards (see
        # _finish_hdfmonkey_install), and the label says so up front.
        # is_openal_installed() is always True on Linux/macOS (system
        # OpenAL), so the label stays plain there.
        if not is_openal_installed():
            host.download_and_install_hdfmonkey_button.setText(
                ui_tr_now("Download and install HDF Monkey and OpenAL"))
        else:
            host.download_and_install_hdfmonkey_button.setText(
                ui_tr_now("Download and install HDF Monkey"))
        host.download_and_install_hdfmonkey_button.setVisible(True)
        host.button_new_folder.setVisible(False)
        host.button_rename.setVisible(False)
        host.button_delete_files.setVisible(False)
        # Draw the eye to the install button with a yellow 'breathing' pulse
        # while hdfmonkey is missing; it stops itself once the button is
        # hidden (i.e. hdfmonkey has been installed/detected).
        _start_hdfmonkey_button_animation()
        # hdfmonkey is confirmed missing here, so the file explorer stays
        # disabled — but MAME doesn't need hdfmonkey, so make sure its launch
        # button and option combos reflect (MAME present + a valid image)
        # rather than staying stuck disabled. The CSpect option combos don't
        # need hdfmonkey either (only Launch does, via the mounted image),
        # so refresh them too when a CSpect build is present.
        _update_mame_controls()
        _update_cspect_controls()

    def _hdfmonkey_binary_found():
        """True if the hdfmonkey executable can be located (PATH, current
        directory, the application directory, or a bundled copy discovered
        under downloads/cspect). Used to tell a genuine hdfmonkey error apart
        from "it isn't installed", without running it."""
        override = getattr(host, "_hdfmonkey_executable_path", None)
        if override and os.path.isfile(override):
            return True
        # A copy left by the standalone auto-download (downloads/hdfmonkey/
        # <platform>/) counts too, even before startup re-adopts it as the
        # active override (e.g. right after a fresh launch).
        try:
            if find_hdfmonkey_in_downloads(ZXNU_DATA_ROOT):
                return True
        except Exception:
            pass
        if shutil.which(HDFMONKEY_EXECUTABLE):
            return True
        names = [HDFMONKEY_EXECUTABLE]
        if platform.system() == "Windows":
            names.append(HDFMONKEY_EXECUTABLE + ".exe")
        search_dirs = [os.getcwd(), ZXNU_DATA_ROOT]
        try:
            search_dirs.append(os.path.dirname(os.path.abspath(sys.argv[0])))
        except Exception:
            pass
        try:
            search_dirs.append(os.path.dirname(os.path.abspath(__file__)))
        except Exception:
            pass
        for d in search_dirs:
            for n in names:
                if d and os.path.isfile(os.path.join(d, n)):
                    return True
        return False

    def prompt_install_hdfmonkey():
        """Offer to install hdfmonkey when it appears to be missing, on every
        platform. The jjjs auto-download ships fixed builds for Windows, Linux
        and macOS, so this runs the same "Install hdfmonkey" tip box + download
        flow as the SD-card tab button (which also points the user at the
        fuller end-to-end CSpect install via itch.io). Runs on the UI thread
        (invoked via the missing-signal so it is safe from workers)."""
        if _on_hdfmonkey_button_clicked():
            # Installed OK — allow a fresh prompt if it ever breaks again.
            host._hdfmonkey_prompt_shown = False

    # Marshals the "hdfmonkey is missing" prompt onto the UI thread: the
    # signal may be emitted from a worker thread (uploads/deletes), so the
    # dialog must not be created inline there.
    host._hdfmonkey_prompt_shown = False
    host._hdfmonkey_missing_signals = HdfMonkeyMissingSignals()
    host._hdfmonkey_missing_signals.missing.connect(prompt_install_hdfmonkey)

    # Expose the closures the rest of __init__ wires by bare name (re-bound
    # to bare locals at the call site).
    host._hdfmonkey_binary_found = _hdfmonkey_binary_found
    host.show_hdf_monkey_download_and_install_buttons = (
        show_hdf_monkey_download_and_install_buttons)
    host._on_hdfmonkey_button_clicked = _on_hdfmonkey_button_clicked
