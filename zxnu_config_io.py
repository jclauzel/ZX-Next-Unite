"""zxnu_config_io.py — hdfg.cfg restore/save pipeline.

Strangler extraction from MainWindow.__init__ (builder-function seam):
build_config_io(host, ...) defines

* load_configuration_file — the whole config restore pipeline: reads
  hdfg.cfg into configuration_dictionary and pushes every setting back
  into the constructed widget tree (theme/colors/gallery/emulator combos,
  NextSync + HTTP-bridge state, favorites, itch.io auto-connect, the
  startup -start-remote-explorer-listener hook, ...). Runs at startup
  after the widgets exist, so the __init__-locals it calls are injected
  as forwarding lambdas and ``wid_inner`` / the module-global
  ``_ZXNU_START_RE_LISTENER`` flag are read via getter hooks at call time.
* save_configuration_file — the guarded writer (no-op while
  host._initialising; UTF-8, one key=value line per CONFIG_FILE_SETTINGS
  entry — see the memory ``adding-new-setting-key``).

Both are written to ``host`` and re-bound to bare __init__ locals at the
call site (dozens of closures and builder calls capture them). See
CLAUDE.md and the memory ``strangler-extraction-pattern``.
"""
from __future__ import annotations

import json
import logging
import os

from PySide6.QtCore import (Qt, QTimer)
from PySide6.QtGui import (QGuiApplication, QPixmap)

from zxnu_config import *
from zxnu_api import zxart_repair_favorite
from zxnu_i18n import ui_tr_now
from zxnu_gallery import *
from zxnu_http_bridge import flask_available
from zxnu_workers import root_tree_at


def build_config_io(
    host,
    *,
    configuration_dictionary,
    get_int_value,
    _zxnu_set_crash_log_enabled,
    _zxnu_start_re_listener,
    _settings_by_switch,
    _wid_inner,
    get_pyhdfmgooey_currenttab_config,
    add_main_log_window,
    add_nextsync_log_window,
    local_sync_path_box,
    _nextsync_update_set_syncroot_button,
):
    """Define load/save_configuration_file and expose them on the host."""
    # What hdfg.cfg holds under the settings the command line overrides.
    _saved_under_switch = {}

    def _apply_settings_by_switch():
        """The settings given on the command line win over hdfg.cfg, for
        this run: save_configuration_file writes back what it held."""
        for key, value in _settings_by_switch.items():
            _saved_under_switch[key] = configuration_dictionary.get(key, "")
            configuration_dictionary[key] = value

    def _start_what_the_switches_ask():
        """The starts load_configuration_file makes for the saved settings,
        for those given on the command line: on a first run, with no
        hdfg.cfg, it makes none. A server already running is left alone."""
        def on(key):
            return _settings_by_switch.get(key) == "true"
        if on(SETTING_NEXTSYNC_HTTP_BRIDGE):
            QTimer.singleShot(0, host._nextsync_http_bridge_start)
        if on(SETTING_MCP_SERVER):
            QTimer.singleShot(0, host._mcp_server_start)
        connect = getattr(host, "_itchio_load_collections", None)
        if SETTING_ITCHIO_API_KEY in _settings_by_switch and connect is not None:
            host.itchio_key_input.setText(_settings_by_switch[SETTING_ITCHIO_API_KEY])
            if not getattr(host, "_itchio_autoconnected", False):
                host._itchio_autoconnected = True
                QTimer.singleShot(0, connect)
    host._start_what_the_switches_ask = _start_what_the_switches_ask

    def _restore_selected_tab():
        """Select the main tab the app was left on last session.

        The saved value is the page's `tab_name_private` identity (9.7.38);
        anything purely NUMERIC is a value written by an older build, where
        this setting was the raw tab index, and is migrated.

        The migration is exact rather than approximate, and that is worth
        stating because it looks like it could not be. Before 9.7.38 index 0
        was "TOOL: SD Card Utility" and index 1 "TOOL: NextSync"; those two
        are ONE tab now, so index 0 and 1 both land on it (choosing the
        sub-tab that matches which of them the user was on), and every tab
        from index 2 up has moved exactly one to the left. That -1 holds no
        matter which optional tabs (itch.io, Alien Floyd's, zxArt, ZXDB,
        Favorites) were present when the value was written, because every one
        of them is inserted RELATIVE to a neighbour it finds by name or by
        indexOf - never at an absolute index - so removing a tab from the
        front shifts the whole remainder uniformly and preserves their order.

        A saved identity that no longer resolves (a pane hidden by a feature
        flag, an optional tab switched off since) falls through to the same
        first-run default as an empty value: the Unite! tab.
        """
        tabw = _wid_inner().tab
        saved = str(configuration_dictionary.get(
            SETTING_DEFAULT_TAB_WHEN_OPENING, "") or "").strip()

        def _index_of_identity(identity):
            for _ti in range(tabw.count()):
                _page = tabw.widget(_ti)
                if getattr(_page, "tab_name_private", None) == identity:
                    return _ti
            return -1

        def _unite_index():
            for _ti in range(tabw.count()):
                if tabw.tabText(_ti).startswith(ZX_NEXT_UNITE_TAB_TITLE_ALLINONE):
                    return _ti
            return 0

        target = -1
        if saved.lstrip("-").isdigit():
            # Pre-9.7.38: a raw index into the old tab order.
            _kind, _val = migrate_legacy_tab_index(
                saved,
                str(configuration_dictionary.get(
                    SETTING_NEXTSYNC_REMOTE_EXPLORER, "")
                    ).strip().lower() in ("true", "1", "yes"))
            if _kind == "transfer":
                target = _index_of_identity(ZX_NEXT_UNITE_TAB_TITLE_TRANSFER)
                # Seed the sub-tab from which of the two merged tabs it was -
                # unless this cfg already carries an explicit one. It cannot
                # yet, but a downgrade-then-upgrade can leave both keys set,
                # and the explicit one must win.
                if not str(configuration_dictionary.get(
                        SETTING_TRANSFER_SUBTAB, "") or "").strip():
                    configuration_dictionary[SETTING_TRANSFER_SUBTAB] = _val
            elif 0 <= _val < tabw.count():
                target = _val
        elif saved:
            target = _index_of_identity(saved)

        if target < 0:
            # First run, or an identity this build does not show: land on the
            # aggregated Unite! view of the latest releases.
            target = _unite_index()
        tabw.setCurrentIndex(target)
        # Rewrite the setting in the current format, so one launch is enough
        # to retire a legacy value and the migration never has to run twice.
        _page = tabw.currentWidget()
        configuration_dictionary[SETTING_DEFAULT_TAB_WHEN_OPENING] = (
            getattr(_page, "tab_name_private", "") or tabw.tabText(target))

    def _fill_default_nextsync_root():
        """Give a run with NO USABLE sync root saved one, WITHOUT A WORD.

        A first run (9.7.52), and since the sync root follows the Remote
        Explorer's local pane also a saved root that is no longer on disk:
        without this the Remote Explorer's Start button stayed disabled
        until the user had found out what a sync root is. Nothing is asked
        and nothing is said on screen - no dialog, no toast, no console
        line (Julien: "I don't want to annoy the user with that sync root
        folder the first time he uses the app since he likely doesn't know
        what that is"); the file log keeps the record.

        The folder taken is the one the Remote Explorer's local pane will
        open on: the folder that pane was last in, when it is still there,
        else the default - the folder the app was started from, or the
        app's data folder when that one would make a Classic sync dangerous
        (see default_nextsync_sync_root).

        A root the user chose is never replaced while it is there. One that
        is gone but whose PARENT is there is left to
        _restore_nextsync_root_ui, which has always moved up to the parent.
        Returns True when it filled the setting. Persisted by the next save
        (this runs while __init__ still holds saves off), so it is the
        default once, not on every launch from a different folder.
        """
        saved = (configuration_dictionary.get(SETTING_NEXTSYNC_EXPLORERPATH)
                 or "").strip()
        if saved:
            if os.path.isdir(saved):
                return False
            parent = os.path.dirname(saved.rstrip("/\\"))
            if parent and os.path.isdir(parent):
                return False
        last = normalize_history_folder(
            configuration_dictionary.get(SETTING_NEXTSYNC_RE_LOCAL_DIR) or "")
        if last and os.path.isdir(last):
            root = last if last.endswith("/") else last + "/"
            logging.info(f"NextSync: sync root {root} (the folder the Remote "
                         "Explorer's local pane was last in"
                         + (f"; the saved one, {saved!r}, is gone)"
                            if saved else "; none was saved)"))
        else:
            root = default_nextsync_sync_root()
            if not root:
                logging.info("NextSync: no default sync root - neither the "
                             f"start folder ({ZXNU_START_DIR!r}) nor the data "
                             f"folder ({ZXNU_DATA_ROOT!r}) is suitable")
                return False
            why = nextsync_root_unsuitable(ZXNU_START_DIR)
            logging.info(f"NextSync: default sync root {root}"
                         + (f" (the start folder {ZXNU_START_DIR!r} is {why})"
                            if why else " (the folder the app was started from)")
                         + (f"; the saved one, {saved!r}, is gone" if saved else ""))
        configuration_dictionary[SETTING_NEXTSYNC_EXPLORERPATH] = root
        return True

    def _restore_nextsync_root_ui():
        """Push the saved (or just defaulted) sync root into the Classic
        explorer: its tree, its path box and the "Set current folder…"
        button. The Remote Explorer reads the setting when it is built."""
        if configuration_dictionary.get(SETTING_NEXTSYNC_EXPLORERPATH, "") != "":
            if not os.path.isdir(configuration_dictionary[SETTING_NEXTSYNC_EXPLORERPATH]):
                configuration_dictionary[SETTING_NEXTSYNC_EXPLORERPATH] = os.path.dirname(configuration_dictionary[SETTING_NEXTSYNC_EXPLORERPATH].rstrip("/\\")) + "/"


            root_tree_at(host.nextsync_treeview, host.nextsync_model,
                         host.nextsync_filesystem_model,
                         configuration_dictionary[SETTING_NEXTSYNC_EXPLORERPATH])
            host.left_file_nextsync_explorer_selection_full_filename_path = configuration_dictionary[SETTING_NEXTSYNC_EXPLORERPATH]
            host.nextsync_file_explorer_path.setText(host.left_file_nextsync_explorer_selection_full_filename_path)

        # Restored (or empty) sync root: sync the "Set current folder as
        # new sync root folder" button visibility with it.
        _nextsync_update_set_syncroot_button()

    def _legacy_nextsync_tab_on():
        """Is the Legacy NextSync sub-tab enabled (9.7.80)? Default OFF, and
        while it is off the saved NextSync choices are read as the Remote
        Explorer's: a cfg written before 9.7.80 (or by a user who has since
        turned the tab off) can still say "classic", and restoring that view
        would open a page whose tab is hidden. Rewritten in the dictionary,
        not just skipped, so the two restore blocks below read ONE answer and
        the next save carries it."""
        on = legacy_nextsync_tab_enabled(configuration_dictionary)
        if not on:
            configuration_dictionary[SETTING_NEXTSYNC_REMOTE_EXPLORER] = "true"
            _sub = str(configuration_dictionary.get(SETTING_TRANSFER_SUBTAB) or "")
            if _sub.strip().lower() == TRANSFER_SUBTAB_TOKENS[TRANSFER_SUBTAB_CLASSIC]:
                configuration_dictionary[SETTING_TRANSFER_SUBTAB] = (
                    TRANSFER_SUBTAB_TOKENS[TRANSFER_SUBTAB_REMOTE])
        return on

    def _apply_legacy_nextsync_tab(on):
        """Tick the Settings checkbox (silently - its handler saves) and show
        or hide the sub-tab. Hiding it leaves the legacy view for the Remote
        Explorer (see _legacy_nextsync_tab_set_visible). Called by the
        restore AND by the first-run branch, whose restore never runs: a new
        user must not meet the tab either."""
        _cb = getattr(host, "settings_legacy_nextsync_tab_checkbox", None)
        if _cb is not None:
            _cb.blockSignals(True)
            _cb.setChecked(on)
            _cb.blockSignals(False)
        _fn = getattr(host, "_legacy_nextsync_tab_set_visible", None)
        if _fn is not None:
            _fn(on)

    def _start_re_view_and_listener():
        """Open the Remote Explorer view for this run and start its
        '.sync5 -listen' server once the event loop is up - the
        -start-remote-explorer-listener switch and the Settings autostart
        checkbox. Its own helper (9.7.52) so a FIRST run, whose restore never
        runs, can honour the switch too: it has a default sync root now."""
        if host.nextsync_mode_tabs.currentIndex() != TRANSFER_SUBTAB_REMOTE:
            # This run only (the CLI switch / the autostart
            # checkbox), so neither the experience choice nor the
            # saved sub-tab may be rewritten.
            host._re_open_restoring = True
            host._transfer_subtab_restoring = True
            try:
                host.nextsync_mode_tabs.setCurrentIndex(TRANSFER_SUBTAB_REMOTE)
            finally:
                host._re_open_restoring = False
                host._transfer_subtab_restoring = False

        def _autostart_re_listener():
            if getattr(host, "_re_running", False):
                return
            # The sync root the checkbox was gated on can be gone by
            # now (folder deleted/renamed since). It is never asked
            # for: the folder the local pane shows is adopted, or the
            # default one (host._re_adopt_sync_root). Only when no
            # folder at all can be used would the listen guard refuse
            # with only a log line — said visibly too, then, the same
            # advisory the Settings tick shows.
            _adopt = getattr(host, "_re_adopt_sync_root", None)
            if not (_adopt() if _adopt is not None
                    else getattr(host, "_re_sync_root", "")):
                host._show_toast(
                    "Remote Explorer autostart not enabled",
                    "No folder can be the sync root yet: browse to a "
                    "folder in the left pane of the NextSync tab's Remote "
                    "Explorer view, it becomes the sync root.",
                    variant="yellow", duration_ms=5000)
                return
            host._nextsync_re_toggle_server()
        QTimer.singleShot(0, _autostart_re_listener)

    def load_configuration_file():

        config_loaded_with_success = False

        try:

            # Load configuration dictionary
            pass

            # The cfg is written as UTF-8 (see save_configuration_file);
            # decode it explicitly instead of trusting the Windows locale
            # code page. Files written by older versions used that locale
            # encoding, so fall back to cp1252 when strict UTF-8 fails —
            # otherwise one accented character would abort the whole load.
            with open(ZX_NEXT_UNITE_CONFIG_FILE_NAME, "rb") as config_file:
                _cfg_bytes = config_file.read()
            try:
                _cfg_text = _cfg_bytes.decode("utf-8")
            except UnicodeDecodeError:
                _cfg_text = _cfg_bytes.decode("cp1252", errors="replace")
            for line in _cfg_text.splitlines():
                if not line.strip():
                    continue
                config_setting_name, config_setting_value = line.strip().split('=', 1)
                configuration_dictionary[config_setting_name] = config_setting_value
            _apply_settings_by_switch()


            #  Now set the settings back to the application SETTING_SCREENSIZE and others

            # Restore image history into the combo (most-recent-first list
            # stored as '|'-delimited). Entries saved by older versions may
            # carry surrounding quotes / forward slashes, so tidy each one
            # (dropping any that become empty or duplicate after cleanup).
            history_raw = configuration_dictionary.get(SETTING_IMAGE_HISTORY, "")
            history_entries = []
            for p in history_raw.split("|"):
                clean = normalize_sd_image_path(p)
                if clean and clean not in history_entries:
                    history_entries.append(clean)
            # Unconditional, including for an EMPTY saved history: the list can
            # be emptied now ("Clear the whole list", 9.6.0), and skipping the
            # clear on an empty value would let a second restore resurrect a
            # list the user had just forgotten.
            host.imageinput.blockSignals(True)
            host.imageinput.clear()
            for entry in history_entries[:MAX_IMAGE_HISTORY]:
                host.imageinput.addItem(entry)
            host.imageinput.blockSignals(False)

            # The local FOLDER history of the same tab's path box (9.7.22).
            # Unconditional for the same reason as the list above, and the
            # combo restores the text it was showing itself - the mirror
            # call further down sits inside the SETTING_EXPLORERPATH guard
            # and cannot be relied on to repair the box.
            host.local_file_explorer_path.set_history_from_cfg(
                configuration_dictionary.get(SETTING_EXPLORERPATH_HISTORY, ""))

            # Set the active image path (most recently used), tidied the same way.
            current_hddfile = normalize_sd_image_path(configuration_dictionary[SETTING_HDDFILE])
            host.imageinput.setCurrentText(current_hddfile)
            host.cspect_sound.setCurrentIndex(get_int_value(configuration_dictionary[SETTING_SOUND]))
            host.cspect_screensize.setCurrentIndex(get_int_value(configuration_dictionary[SETTING_SCREENSIZE]))
            host.cspect_vsync.setCurrentIndex(get_int_value(configuration_dictionary[SETTING_VSYNC]))
            host.cspect_joystick.setCurrentIndex(get_int_value(configuration_dictionary[SETTING_JOYSTICK]))
            host.cspect_mouse.setCurrentIndex(get_int_value(configuration_dictionary[SETTING_MOUSE]))
            host.cspect_frequency.setCurrentIndex(get_int_value(configuration_dictionary[SETTING_HERTZ]))
            host.cspect_esc.setCurrentIndex(get_int_value(configuration_dictionary[SETTING_ESC]))
            # MAME option combos (aspect / sound / mouse / joystick). Stored
            # as combo indices; an absent value ("") maps to index 0 (the
            # default, i.e. "Sound On" for audio).
            if hasattr(host, "mame_aspect"):
                host.mame_aspect.setCurrentIndex(get_int_value(configuration_dictionary[SETTING_MAME_ASPECT]))
                host.mame_sound.setCurrentIndex(get_int_value(configuration_dictionary[SETTING_MAME_SOUND]))
                host.mame_mouse.setCurrentIndex(get_int_value(configuration_dictionary[SETTING_MAME_MOUSE]))
                host.mame_joystick.setCurrentIndex(get_int_value(configuration_dictionary[SETTING_MAME_JOYSTICK]))
                host.mame_esc.setCurrentIndex(get_int_value(configuration_dictionary[SETTING_MAME_ESC]))

            # Flatpak launch toggle + rom path (Linux-only widgets). The
            # Settings tab was built from the seeded defaults *before* this
            # load ran, so re-apply the saved values here — otherwise the
            # checkbox would always come up unchecked after a restart even
            # though the cfg has it on. An empty saved rom path falls back to
            # the per-user default. Finally re-affirm the SD Card MAME group
            # so a saved "on" reveals the Launch button with no restart.
            if not (configuration_dictionary.get(SETTING_MAME_FLATPAK_ROMPATH, "") or "").strip():
                configuration_dictionary[SETTING_MAME_FLATPAK_ROMPATH] = default_mame_flatpak_rompath()
            if hasattr(host, "settings_mame_flatpak_checkbox"):
                _fp_on = str(configuration_dictionary.get(
                    SETTING_MAME_FLATPAK, "")).strip().lower() in ("true", "1", "yes", "on")
                host.settings_mame_flatpak_checkbox.blockSignals(True)
                host.settings_mame_flatpak_checkbox.setChecked(_fp_on)
                host.settings_mame_flatpak_checkbox.blockSignals(False)
                host.settings_mame_flatpak_rompath_edit.setText(
                    configuration_dictionary[SETTING_MAME_FLATPAK_ROMPATH])
                host.settings_mame_flatpak_rompath_row.setVisible(_fp_on)
                if hasattr(host, "_refresh_mame_launch_ui"):
                    host._refresh_mame_launch_ui()

            _restore_selected_tab()

            if configuration_dictionary[SETTING_EXPLORERPATH] != "":
                if not os.path.isdir(configuration_dictionary[SETTING_EXPLORERPATH]):
                    configuration_dictionary[SETTING_EXPLORERPATH] = os.path.dirname(configuration_dictionary[SETTING_EXPLORERPATH].rstrip("/\\")) + "/"


                root_tree_at(host.treeview, host.proxy_model, host.model,
                             configuration_dictionary[SETTING_EXPLORERPATH])
                host.left_file_explorer_selection_full_filename_path = configuration_dictionary[SETTING_EXPLORERPATH]
                local_sync_path_box()

            # No sync root saved yet: default it BEFORE the restore, so the
            # Classic explorer shows it and the Remote Explorer autostart
            # further down can start on it (9.7.52).
            _fill_default_nextsync_root()
            _restore_nextsync_root_ui()

            # Select the "Sync mode" radio from the two legacy booleans.
            # "Sync once" wins if a legacy config somehow had both set; with
            # neither set we fall back to the incremental (default) mode.
            _sync_once_pref = configuration_dictionary[SETTING_NEXTSYNC_SYNCONCE] in ("1",) or \
                configuration_dictionary[SETTING_NEXTSYNC_SYNCONCE].lower() == "true"
            _always_pref = configuration_dictionary[SETTING_NEXTSYNC_ALWAYSSYNC] in ("1",) or \
                configuration_dictionary[SETTING_NEXTSYNC_ALWAYSSYNC].lower() == "true"
            if _sync_once_pref:
                host.nextsync_synconce_checkbox.setChecked(True)
            elif _always_pref:
                host.nextsync_alwayssync_checkbox.setChecked(True)
            else:
                host.nextsync_syncincremental_radio.setChecked(True)

            if configuration_dictionary[SETTING_NEXTSYNC_SLOWTRANSFER] != "":
                if configuration_dictionary[SETTING_NEXTSYNC_SLOWTRANSFER] == "1" or configuration_dictionary[SETTING_NEXTSYNC_SLOWTRANSFER].lower() == "true":
                    host.nextsync_slowtransfer_checkbox.setChecked(True)
                else:
                    host.nextsync_slowtransfer_checkbox.setChecked(False)

            if SETTING_WARN_IMAGE_NEARLY_FULL in configuration_dictionary and configuration_dictionary[SETTING_WARN_IMAGE_NEARLY_FULL] != "":
                checked = configuration_dictionary[SETTING_WARN_IMAGE_NEARLY_FULL] != "0" and configuration_dictionary[SETTING_WARN_IMAGE_NEARLY_FULL].lower() != "false"
                host.settings_warn_image_nearly_full_checkbox.setChecked(checked)

            if SETTING_NO_PROMPT_ON_DELETION in configuration_dictionary and configuration_dictionary[SETTING_NO_PROMPT_ON_DELETION] != "":
                checked = configuration_dictionary[SETTING_NO_PROMPT_ON_DELETION] != "0" and configuration_dictionary[SETTING_NO_PROMPT_ON_DELETION].lower() != "false"
                host.settings_no_prompt_on_deletion_checkbox.setChecked(checked)

            # Recycle Bin deletes toggle (default on). Only restored when
            # Send2Trash is available — without it the checkbox stays
            # disabled+unchecked and local deletes remain permanent.
            if send2trash_available():
                _recycle = configuration_dictionary.get(
                    SETTING_DELETE_TO_RECYCLE_BIN, "").strip().lower()
                _recycle_on = _recycle not in ("false", "0", "no")  # default on
                host.settings_delete_to_recycle_bin_checkbox.blockSignals(True)
                host.settings_delete_to_recycle_bin_checkbox.setChecked(_recycle_on)
                host.settings_delete_to_recycle_bin_checkbox.blockSignals(False)

            # NextSync receive-conflict policy (combo): restore the saved value,
            # falling back to the default for empty/unknown entries.
            _send_conflict = configuration_dictionary.get(SETTING_NEXTSYNC_SEND_CONFLICT, "").strip().lower()
            if _send_conflict not in ("prompt", "overwrite", "ignore"):
                _send_conflict = DEFAULT_NEXTSYNC_SEND_CONFLICT
            configuration_dictionary[SETTING_NEXTSYNC_SEND_CONFLICT] = _send_conflict
            _sc_idx = host.settings_nextsync_send_conflict_combo.findData(_send_conflict)
            host.settings_nextsync_send_conflict_combo.blockSignals(True)
            host.settings_nextsync_send_conflict_combo.setCurrentIndex(max(0, _sc_idx))
            host.settings_nextsync_send_conflict_combo.blockSignals(False)

            if SETTING_AVAIL_CHECK in configuration_dictionary and configuration_dictionary[SETTING_AVAIL_CHECK] != "":
                checked = configuration_dictionary[SETTING_AVAIL_CHECK] != "0" and configuration_dictionary[SETTING_AVAIL_CHECK].lower() != "false"
            else:
                checked = True
            host.settings_avail_check_checkbox.setChecked(checked)

            # Multi-search defaults to True; only turn off when explicitly saved as false/0
            if SETTING_MULTI_SEARCH in configuration_dictionary and configuration_dictionary[SETTING_MULTI_SEARCH] != "":
                checked = configuration_dictionary[SETTING_MULTI_SEARCH] != "0" and configuration_dictionary[SETTING_MULTI_SEARCH].lower() != "false"
                host.settings_multi_search_checkbox.setChecked(checked)

            # Search autocomplete defaults to True; only turn off when explicitly saved as false/0
            if SETTING_SEARCH_AUTOCOMPLETE in configuration_dictionary and configuration_dictionary[SETTING_SEARCH_AUTOCOMPLETE] != "":
                checked = configuration_dictionary[SETTING_SEARCH_AUTOCOMPLETE] != "0" and configuration_dictionary[SETTING_SEARCH_AUTOCOMPLETE].lower() != "false"
                host.settings_search_autocomplete_checkbox.setChecked(checked)

            # Crash-log generation defaults to False; only turn on when explicitly saved as true/1.
            if SETTING_CRASH_LOG_ENABLED in configuration_dictionary and configuration_dictionary[SETTING_CRASH_LOG_ENABLED] != "":
                _crash_checked = configuration_dictionary[SETTING_CRASH_LOG_ENABLED] in ("1", "true", "True", "yes", "on")
            else:
                _crash_checked = False
            host.settings_crash_log_enabled_checkbox.blockSignals(True)
            host.settings_crash_log_enabled_checkbox.setChecked(_crash_checked)
            host.settings_crash_log_enabled_checkbox.blockSignals(False)

            # Disable no-emulator toast defaults to False.
            if SETTING_DISABLE_NO_EMULATOR_TOAST in configuration_dictionary and configuration_dictionary[SETTING_DISABLE_NO_EMULATOR_TOAST] != "":
                _no_toast = configuration_dictionary[SETTING_DISABLE_NO_EMULATOR_TOAST].lower() in ("true", "1", "yes", "on")
            else:
                _no_toast = False
            host.settings_disable_no_emulator_toast_checkbox.setChecked(_no_toast)

            # The additional search paths (9.7.73). Startup read this key
            # straight from the file, long before this restore, so the
            # first lookups already used it; here the Settings row is shown
            # the same list (set_paths persists nothing).
            _search_paths = parse_search_paths(
                configuration_dictionary.get(SETTING_EMULATOR_SEARCH_PATHS, ""))
            set_extra_search_paths(_search_paths)
            if hasattr(host, "_search_paths_show"):
                host._search_paths_show(_search_paths)

            # NextSync HTTP bridge defaults to False; when enabled it also
            # auto-starts the web server with the app. The start is
            # deferred to the event loop so the whole window (log pane,
            # toasts, the bridge closures) exists by then.
            if SETTING_NEXTSYNC_HTTP_BRIDGE in configuration_dictionary and configuration_dictionary[SETTING_NEXTSYNC_HTTP_BRIDGE] != "":
                _http_bridge_on = configuration_dictionary[SETTING_NEXTSYNC_HTTP_BRIDGE].lower() in ("true", "1", "yes", "on")
            else:
                _http_bridge_on = False
            host.settings_http_bridge_checkbox.blockSignals(True)
            host.settings_http_bridge_checkbox.setChecked(_http_bridge_on)
            host.settings_http_bridge_checkbox.blockSignals(False)
            if _http_bridge_on and flask_available():
                QTimer.singleShot(0, host._nextsync_http_bridge_start)
            elif _http_bridge_on:
                # Enabled in the config but Flask is gone (uninstalled /
                # different environment): keep the choice, skip the start,
                # say why — never an error at startup.
                add_nextsync_log_window(
                    "NextSync HTTP bridge is enabled in the settings but "
                    "the 'flask' package is not installed - install it "
                    "with: python -m pip install flask")

            # HTTP bridge port (defaults to 80). The deferred bridge start
            # above reads the port straight from the configuration
            # dictionary, so only the widget needs syncing here.
            try:
                _http_port = int(configuration_dictionary.get(
                    SETTING_NEXTSYNC_HTTP_PORT) or 80)
            except (TypeError, ValueError):
                _http_port = 80
            if not (1 <= _http_port <= 65535):
                _http_port = 80
            host.settings_http_port_spinbox.blockSignals(True)
            host.settings_http_port_spinbox.setValue(_http_port)
            host.settings_http_port_spinbox.blockSignals(False)

            # HTTP bridge concurrent-connection limit (defaults to 1 —
            # the recommended value, matching the serial -listen session).
            try:
                _http_conn = int(configuration_dictionary.get(
                    SETTING_NEXTSYNC_HTTP_CONNECTION_LIMIT) or 1)
            except (TypeError, ValueError):
                _http_conn = 1
            if _http_conn < 1:
                _http_conn = 1
            host.settings_http_conn_spinbox.blockSignals(True)
            host.settings_http_conn_spinbox.setValue(_http_conn)
            host.settings_http_conn_spinbox.blockSignals(False)

            # HTTP bridge request tracing (-v equivalent).
            _http_verbose = configuration_dictionary.get(
                SETTING_NEXTSYNC_HTTP_VERBOSE, "").strip().lower() in (
                    "true", "1", "yes", "on")
            host.settings_http_verbose_checkbox.blockSignals(True)
            host.settings_http_verbose_checkbox.setChecked(_http_verbose)
            host.settings_http_verbose_checkbox.blockSignals(False)

            # HTTP bridge bearer-token protection (checkbox + persisted
            # token). The deferred bridge start above reads both straight
            # from the config dict, so only the widgets need syncing.
            _http_token_on = configuration_dictionary.get(
                SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED, "").strip().lower() in (
                    "true", "1", "yes", "on")
            host.settings_http_token_checkbox.blockSignals(True)
            host.settings_http_token_checkbox.setChecked(_http_token_on)
            host.settings_http_token_checkbox.blockSignals(False)
            host.settings_http_token_edit.blockSignals(True)
            host.settings_http_token_edit.setText(
                (configuration_dictionary.get(
                    SETTING_NEXTSYNC_HTTP_TOKEN) or "").strip())
            host.settings_http_token_edit.blockSignals(False)

            # This single call now also refreshes the token widgets' enabled
            # state from the checkbox value just restored above.
            host._http_port_widgets_set_enabled(_http_bridge_on)

            # MCP server (9.7.57): default OFF; when enabled the server
            # starts with the app, deferred to the event loop like the
            # bridge's start above (the window, the toasts and the server's
            # own closures all exist by then). The decoders are
            # zxnu_config's, shared with the Settings handlers and the
            # server, so the widgets and the server read ONE rule. hasattr:
            # a test that stubs the pane must not break the whole restore.
            if hasattr(host, "settings_mcp_checkbox"):
                _mcp_on = mcp_server_enabled(configuration_dictionary)
                host.settings_mcp_checkbox.blockSignals(True)
                host.settings_mcp_checkbox.setChecked(_mcp_on)
                host.settings_mcp_checkbox.blockSignals(False)
                host.settings_mcp_port_spinbox.blockSignals(True)
                host.settings_mcp_port_spinbox.setValue(
                    mcp_server_port(configuration_dictionary))
                host.settings_mcp_port_spinbox.blockSignals(False)
                host.settings_mcp_token_checkbox.blockSignals(True)
                host.settings_mcp_token_checkbox.setChecked(
                    mcp_token_enabled(configuration_dictionary))
                host.settings_mcp_token_checkbox.blockSignals(False)
                host.settings_mcp_token_edit.blockSignals(True)
                host.settings_mcp_token_edit.setText(
                    (configuration_dictionary.get(SETTING_MCP_TOKEN) or "").strip())
                host.settings_mcp_token_edit.blockSignals(False)
                host._mcp_widgets_set_enabled(_mcp_on)
                _mcp_hint = getattr(host, "_mcp_refresh_hint", None)
                if _mcp_hint is not None:
                    _mcp_hint()
                if _mcp_on and hasattr(host, "_mcp_server_start"):
                    QTimer.singleShot(0, host._mcp_server_start)

            # MAME ROM/system choice (combo) and command-line parameters
            # (editable text). Built whether or not MAME was detected since
            # 9.7.53 (they were gated on the detection before); the hasattr
            # stays, as the RS232 block below keeps its own, so a host built
            # without this pane cannot break the whole restore.
            if hasattr(host, "settings_mame_rom_combo"):
                _rom = configuration_dictionary.get(SETTING_MAME_ROM_CHOICE, "").strip()
                if not _rom:
                    _rom = MAME_ROM_CHOICE[0]
                host.settings_mame_rom_combo.blockSignals(True)
                _idx = host.settings_mame_rom_combo.findText(_rom)
                if _idx < 0:
                    # Persisted ROM not in the predefined list: add it so the
                    # user's saved choice is preserved and selectable.
                    host.settings_mame_rom_combo.addItem(_rom)
                    _idx = host.settings_mame_rom_combo.findText(_rom)
                host.settings_mame_rom_combo.setCurrentIndex(max(0, _idx))
                host.settings_mame_rom_combo.blockSignals(False)
                configuration_dictionary[SETTING_MAME_ROM_CHOICE] = _rom

            if hasattr(host, "settings_mame_params_edit"):
                _params = configuration_dictionary.get(
                    SETTING_MAME_COMMAND_LINE_PARAMETERS, "")
                if not _params:
                    _params = MAME_DEFAULT_COMMAND_LINE
                # Migrate a legacy default (the one that hard-coded
                # "-aspect 2:1", or the one that hard-coded "-confirm_quit")
                # to the new default now that both are combo boxes, so the
                # editable command-line box no longer shows a stale, now
                # combo-controlled option. (Launch-time stripping still handles
                # any other custom occurrences — see launch_mame.)
                elif _params.strip() in MAME_DEFAULT_COMMAND_LINE_LEGACY_ALL:
                    _params = MAME_DEFAULT_COMMAND_LINE
                host.settings_mame_params_edit.blockSignals(True)
                host.settings_mame_params_edit.setText(_params)
                host.settings_mame_params_edit.blockSignals(False)
                configuration_dictionary[SETTING_MAME_COMMAND_LINE_PARAMETERS] = _params

            # MAME "check for a newer version at startup" toggle (default on).
            # Built on 64-bit Windows only (where the in-app install exists),
            # MAME detected or not (9.7.53).
            if hasattr(host, "settings_mame_update_check_checkbox"):
                _mame_upd = configuration_dictionary.get(
                    SETTING_MAME_UPDATE_CHECK, "").strip().lower()
                _mame_upd_on = _mame_upd not in ("false", "0", "no")  # default on
                host.settings_mame_update_check_checkbox.blockSignals(True)
                host.settings_mame_update_check_checkbox.setChecked(_mame_upd_on)
                host.settings_mame_update_check_checkbox.blockSignals(False)

            # RS232 ESP emulation for MAME (espemu): toggle + port +
            # verbose, mirroring the HTTP bridge restore above. The rows
            # are built unconditionally, so no hasattr dance is needed -
            # but keep one anyway: a test that stubs the pane must not
            # break the whole restore.
            if hasattr(host, "settings_rs232_esp_checkbox"):
                _rs232_on = configuration_dictionary.get(
                    SETTING_MAME_RS232_ESP, "").strip().lower() in (
                        "true", "1", "yes", "on")
                host.settings_rs232_esp_checkbox.blockSignals(True)
                host.settings_rs232_esp_checkbox.setChecked(_rs232_on)
                host.settings_rs232_esp_checkbox.blockSignals(False)
                try:
                    _rs232_port = int(configuration_dictionary.get(
                        SETTING_MAME_RS232_ESP_PORT) or 2222)
                except (TypeError, ValueError):
                    _rs232_port = 2222
                if not (1 <= _rs232_port <= 65535):
                    _rs232_port = 2222
                host.settings_rs232_esp_port_spinbox.blockSignals(True)
                host.settings_rs232_esp_port_spinbox.setValue(_rs232_port)
                host.settings_rs232_esp_port_spinbox.blockSignals(False)
                _rs232_verbose = configuration_dictionary.get(
                    SETTING_MAME_RS232_ESP_VERBOSE, "").strip().lower() in (
                        "true", "1", "yes", "on")
                host.settings_rs232_esp_verbose_checkbox.blockSignals(True)
                host.settings_rs232_esp_verbose_checkbox.setChecked(
                    _rs232_verbose)
                host.settings_rs232_esp_verbose_checkbox.blockSignals(False)
                # The station address (9.7.54): the pane built its list
                # before this file was read, so the saved pick is selected
                # here - added as a row when the PC no longer has it.
                if hasattr(host, "_rs232_esp_ip_show"):
                    host._rs232_esp_ip_show(esp_station_ip_setting(
                        configuration_dictionary.get(
                            SETTING_MAME_RS232_ESP_IP, "")))
                # The CSpect twin (9.7.58): its own toggle over the same
                # worker, so the shared port / verbose / address widgets
                # are live while EITHER is on.
                _cspect_rs232_on = cspect_rs232_esp_enabled(
                    configuration_dictionary)
                if hasattr(host, "settings_cspect_rs232_esp_checkbox"):
                    host.settings_cspect_rs232_esp_checkbox.blockSignals(True)
                    host.settings_cspect_rs232_esp_checkbox.setChecked(
                        _cspect_rs232_on)
                    host.settings_cspect_rs232_esp_checkbox.blockSignals(False)
                host._rs232_esp_widgets_set_enabled(
                    _rs232_on or _cspect_rs232_on)

            # ZX Next Unite "check for updates at startup on Github" toggle
            # (default on). Always present as a widget.
            if hasattr(host, "settings_zxnu_update_check_checkbox"):
                _zxnu_upd = configuration_dictionary.get(
                    SETTING_ZXNU_UPDATE_CHECK, "").strip().lower()
                _zxnu_upd_on = _zxnu_upd not in ("false", "0", "no")  # default on
                host.settings_zxnu_update_check_checkbox.blockSignals(True)
                host.settings_zxnu_update_check_checkbox.setChecked(_zxnu_upd_on)
                host.settings_zxnu_update_check_checkbox.blockSignals(False)
            # Offer-to-update-on-connect toast (default on, 9.7.2).
            if hasattr(host, "settings_re_update_prompt_checkbox"):
                _re_upd = (configuration_dictionary.get(
                    SETTING_RE_UPDATE_PROMPT, "") or "").strip().lower()
                _re_upd_on = _re_upd not in ("false", "0", "no")   # default on
                host.settings_re_update_prompt_checkbox.blockSignals(True)
                host.settings_re_update_prompt_checkbox.setChecked(_re_upd_on)
                host.settings_re_update_prompt_checkbox.blockSignals(False)
            # .sync5 auto-deploy into a loaded disk image (default on, 9.7.8).
            if hasattr(host, "settings_sync5_img_autodeploy_checkbox"):
                _s5 = (configuration_dictionary.get(
                    SETTING_SYNC5_IMG_AUTODEPLOY, "") or "").strip().lower()
                _s5_on = _s5 not in ("false", "0", "no")   # default on
                host.settings_sync5_img_autodeploy_checkbox.blockSignals(True)
                host.settings_sync5_img_autodeploy_checkbox.setChecked(_s5_on)
                host.settings_sync5_img_autodeploy_checkbox.blockSignals(False)
            # Verify-after-put CRC-32 check of Remote Explorer uploads
            # (default on, 9.7.3). blockSignals: the checkbox handler
            # rewrites the dict value.
            if hasattr(host, "settings_nextsync_verify_crc_checkbox"):
                _vc_on = nextsync_verify_crc_enabled(configuration_dictionary)
                host.settings_nextsync_verify_crc_checkbox.blockSignals(True)
                host.settings_nextsync_verify_crc_checkbox.setChecked(_vc_on)
                host.settings_nextsync_verify_crc_checkbox.blockSignals(False)
            # NextSync — Sessions (9.7.20): same default-ON decode, same
            # signal-blocked restore (the handler would re-save mid-load).
            if hasattr(host, "settings_nextsync_sessions_checkbox"):
                _ss_on = nextsync_sessions_enabled(configuration_dictionary)
                host.settings_nextsync_sessions_checkbox.blockSignals(True)
                host.settings_nextsync_sessions_checkbox.setChecked(_ss_on)
                host.settings_nextsync_sessions_checkbox.blockSignals(False)
            # Drop a silent Next after 2 minutes (9.7.47): same default-ON
            # decode, same signal-blocked restore.
            if hasattr(host, "settings_nextsync_drop_silent_next_checkbox"):
                _dn_on = nextsync_drop_silent_next_enabled(
                    configuration_dictionary)
                host.settings_nextsync_drop_silent_next_checkbox.blockSignals(True)
                host.settings_nextsync_drop_silent_next_checkbox.setChecked(_dn_on)
                host.settings_nextsync_drop_silent_next_checkbox.blockSignals(False)

            # ZX Next Remote "check itch.io for a newer build" toggle
            # (default on) - the CSpect toggle's twin below.
            if hasattr(host, "settings_zxnextremote_update_check_checkbox"):
                _zxnr_upd = configuration_dictionary.get(
                    SETTING_ZXNEXTREMOTE_UPDATE_CHECK, "").strip().lower()
                _zxnr_upd_on = _zxnr_upd not in ("false", "0", "no")
                host.settings_zxnextremote_update_check_checkbox.blockSignals(True)
                host.settings_zxnextremote_update_check_checkbox.setChecked(_zxnr_upd_on)
                host.settings_zxnextremote_update_check_checkbox.blockSignals(False)

            # QLNextRemote (the QL port) "check itch.io for a newer package"
            # toggle - the ZXNR toggle's twin, but default OFF.
            if hasattr(host, "settings_qlnextremote_update_check_checkbox"):
                _qlnr_upd = configuration_dictionary.get(
                    SETTING_QLNEXTREMOTE_UPDATE_CHECK, "").strip().lower()
                _qlnr_upd_on = _qlnr_upd in ("true", "1", "yes")
                host.settings_qlnextremote_update_check_checkbox.blockSignals(True)
                host.settings_qlnextremote_update_check_checkbox.setChecked(_qlnr_upd_on)
                host.settings_qlnextremote_update_check_checkbox.blockSignals(False)

            # CSpect "check for a newer version on itch.io at startup" toggle
            # (default on). Always present as a widget (unlike MAME's, which
            # is gated on detection).
            if hasattr(host, "settings_cspect_update_check_checkbox"):
                _cspect_upd = configuration_dictionary.get(
                    SETTING_CSPECT_UPDATE_CHECK, "").strip().lower()
                _cspect_upd_on = _cspect_upd not in ("false", "0", "no")  # default on
                host.settings_cspect_update_check_checkbox.blockSignals(True)
                host.settings_cspect_update_check_checkbox.setChecked(_cspect_upd_on)
                host.settings_cspect_update_check_checkbox.blockSignals(False)
            # ...and its filter (9.7.58): leave beta / patreon / builder
            # builds out of that check. Default off.
            if hasattr(host, "settings_cspect_discard_restricted_checkbox"):
                host.settings_cspect_discard_restricted_checkbox.blockSignals(True)
                host.settings_cspect_discard_restricted_checkbox.setChecked(
                    cspect_discard_restricted_updates(configuration_dictionary))
                host.settings_cspect_discard_restricted_checkbox.blockSignals(False)

            # The Settings tab's Basic / Advanced switch (9.7.63). The pane
            # built itself Basic, so only a saved "true" changes anything;
            # the setter never saves (a restore must rewrite nothing).
            if hasattr(host, "_settings_set_advanced"):
                host._settings_set_advanced(
                    settings_advanced_enabled(configuration_dictionary))

            # CSpect default launch parameters (editable text). Empty falls
            # back to the built-in default, mirroring the MAME params handling.
            if hasattr(host, "settings_cspect_params_edit"):
                _cspect_params = configuration_dictionary.get(SETTING_CUSTOM, "")
                if not _cspect_params:
                    _cspect_params = CSPECT_DEFAULT_LAUNCH_PARAMETERS
                # Migrate an older cfg that stored only *additional* params here
                # (the base "-basickeys -zxnext" used to be applied separately):
                # prepend the base so those users keep it now that this field
                # holds the full default command line.
                elif "-zxnext" not in _cspect_params:
                    _cspect_params = (CSPECT_DEFAULT_LAUNCH_PARAMETERS
                                      + " " + _cspect_params)
                host.settings_cspect_params_edit.blockSignals(True)
                host.settings_cspect_params_edit.setText(_cspect_params)
                host.settings_cspect_params_edit.blockSignals(False)
                configuration_dictionary[SETTING_CUSTOM] = _cspect_params
            # CSpect's own MCP server (9.7.57): the toggle and its port, read
            # by launch_cspect per launch through zxnu_config's decoders.
            if hasattr(host, "settings_cspect_mcp_checkbox"):
                _cspect_mcp_on = cspect_mcp_enabled(configuration_dictionary)
                host.settings_cspect_mcp_checkbox.blockSignals(True)
                host.settings_cspect_mcp_checkbox.setChecked(_cspect_mcp_on)
                host.settings_cspect_mcp_checkbox.blockSignals(False)
                host.settings_cspect_mcp_port_spinbox.blockSignals(True)
                host.settings_cspect_mcp_port_spinbox.setValue(
                    cspect_mcp_port(configuration_dictionary))
                host.settings_cspect_mcp_port_spinbox.blockSignals(False)
                host.settings_cspect_mcp_port_label.setEnabled(_cspect_mcp_on)
                host.settings_cspect_mcp_port_spinbox.setEnabled(_cspect_mcp_on)
            # Ensure runtime state matches the persisted setting (the
            # early-bootstrap read already honoured this, but reapply here
            # so any cfg edits made between launches take immediate effect).
            try:
                _zxnu_set_crash_log_enabled(_crash_checked)
            except Exception:
                pass

            # Gallery animation mode: "hover" (default), "timer" or "none"
            if SETTING_GALLERY_ANIM_MODE in configuration_dictionary and configuration_dictionary[SETTING_GALLERY_ANIM_MODE] != "":
                val = configuration_dictionary[SETTING_GALLERY_ANIM_MODE].strip().lower()
                if val in ("hover", "timer", "none"):
                    host._gallery_anim_mode = val
                    cb = getattr(host, "settings_gallery_anim_combo", None)
                    if cb is not None:
                        for _i in range(cb.count()):
                            if cb.itemData(_i) == val:
                                cb.setCurrentIndex(_i)
                                break

            # Search sort rendering preference: "getit_first" (default),
            # "mixed" or "classic"
            if SETTING_SEARCH_SORT_MODE in configuration_dictionary and configuration_dictionary[SETTING_SEARCH_SORT_MODE] != "":
                _ssm = configuration_dictionary[SETTING_SEARCH_SORT_MODE].strip().lower()
                if _ssm in (SEARCH_SORT_GETIT_FIRST, SEARCH_SORT_MIXED, SEARCH_SORT_CLASSIC):
                    host._search_sort_mode = _ssm
                    _sscb = getattr(host, "settings_search_sort_combo", None)
                    if _sscb is not None:
                        for _i in range(_sscb.count()):
                            if _sscb.itemData(_i) == _ssm:
                                _sscb.setCurrentIndex(_i)
                                break

            # Gallery rows per page: int 1..10
            if SETTING_GALLERY_ROWS_PER_PAGE in configuration_dictionary and configuration_dictionary[SETTING_GALLERY_ROWS_PER_PAGE] != "":
                try:
                    n = int(configuration_dictionary[SETTING_GALLERY_ROWS_PER_PAGE])
                except (TypeError, ValueError):
                    n = DEFAULT_GALLERY_ROWS_PER_PAGE
                n = max(GALLERY_MIN_ROWS, min(GALLERY_MAX_ROWS, n))
                host._gallery_rows_per_page = n
                sp = getattr(host, "settings_gallery_rows_spin", None)
                if sp is not None:
                    sp.setValue(n)

            # Gallery items per row: 2 | 4 | 8
            if SETTING_GALLERY_COLS in configuration_dictionary and configuration_dictionary[SETTING_GALLERY_COLS] != "":
                try:
                    _gcols = int(configuration_dictionary[SETTING_GALLERY_COLS])
                except (TypeError, ValueError):
                    _gcols = DEFAULT_GALLERY_COLS
                if _gcols in (2, 4, 8):
                    host._gallery_cols = _gcols
                    _gcb = getattr(host, "settings_gallery_cols_combo", None)
                    if _gcb is not None:
                        for _i in range(_gcb.count()):
                            if _gcb.itemData(_i) == _gcols:
                                _gcb.setCurrentIndex(_i)
                                break

            # Gallery image size: "small" | "medium" | "large"
            if SETTING_GALLERY_IMG_SIZE in configuration_dictionary and configuration_dictionary[SETTING_GALLERY_IMG_SIZE] != "":
                _gsz = configuration_dictionary[SETTING_GALLERY_IMG_SIZE].strip().lower()
                if _gsz in ("small", "medium", "large"):
                    host._gallery_img_size = _gsz
                    _gscb = getattr(host, "settings_gallery_img_size_combo", None)
                    if _gscb is not None:
                        for _i in range(_gscb.count()):
                            if _gscb.itemData(_i) == _gsz:
                                _gscb.setCurrentIndex(_i)
                                break

            # Gallery slideshow pause time (seconds): 5 (default)|10|15|30|60
            if SETTING_GALLERY_SLIDESHOW_SECS in configuration_dictionary and configuration_dictionary[SETTING_GALLERY_SLIDESHOW_SECS] != "":
                try:
                    _gss = int(configuration_dictionary[SETTING_GALLERY_SLIDESHOW_SECS])
                except (TypeError, ValueError):
                    _gss = DEFAULT_GALLERY_SLIDESHOW_SECS
                if _gss in GALLERY_SLIDESHOW_SECS_CHOICES:
                    host._gallery_slideshow_secs = _gss
                    set_gallery_slideshow_secs(_gss)
                    # Refresh the persistent detail-slideshow timers so a
                    # loaded value applies without reopening an item.
                    for _tn in ("_zxdb_slideshow_timer", "_zxart_slideshow_timer"):
                        _t = getattr(host, _tn, None)
                        if _t is not None:
                            _t.setInterval(gallery_slideshow_interval_ms())
                    _sscb = getattr(host, "settings_gallery_slideshow_combo", None)
                    if _sscb is not None:
                        for _i in range(_sscb.count()):
                            if _sscb.itemData(_i) == _gss:
                                _sscb.setCurrentIndex(_i)
                                break

            # Retro log (SD Card + NextSync) font size, in points.
            if SETTING_RETRO_LOG_FONT_SIZE in configuration_dictionary and configuration_dictionary[SETTING_RETRO_LOG_FONT_SIZE] != "":
                try:
                    _rlf = int(configuration_dictionary[SETTING_RETRO_LOG_FONT_SIZE])
                except (TypeError, ValueError):
                    _rlf = DEFAULT_RETRO_LOG_FONT_SIZE
                if _rlf in RETRO_LOG_FONT_SIZE_CHOICES:
                    host._retro_log_font_size = _rlf
                    _rlcb = getattr(host, "settings_retro_log_font_combo", None)
                    if _rlcb is not None:
                        _rlcb.blockSignals(True)
                        for _i in range(_rlcb.count()):
                            if _rlcb.itemData(_i) == _rlf:
                                _rlcb.setCurrentIndex(_i)
                                break
                        _rlcb.blockSignals(False)
                    # Apply to any retro log widgets already built.
                    if hasattr(host, "_apply_retro_log_font_size"):
                        host._apply_retro_log_font_size(_rlf)
            # Application font size (9.7.2): "" or 0 = the startup default.
            _gf_raw = (configuration_dictionary.get(SETTING_GENERAL_FONT_SIZE, "") or "").strip()
            if _gf_raw:
                try:
                    _gf = int(_gf_raw)
                except (TypeError, ValueError):
                    _gf = 0
                if _gf in GENERAL_FONT_SIZE_CHOICES:
                    host._general_font_size = _gf
                    _gfcb = getattr(host, "settings_general_font_combo", None)
                    if _gfcb is not None:
                        _gfi = _gfcb.findData(_gf)
                        if _gfi >= 0:
                            _gfcb.blockSignals(True)
                            _gfcb.setCurrentIndex(_gfi)
                            _gfcb.blockSignals(False)
                    if hasattr(host, "_apply_general_font_size"):
                        host._apply_general_font_size(_gf)

            # Per-pane view mode: "table" (default) or "gallery"
            for _pane_key, _attr in (
                (SETTING_GETIT_VIEW_MODE, "_getit_view_mode"),
                (SETTING_ZXDB_VIEW_MODE,  "_zxdb_view_mode"),
                (SETTING_ZXART_VIEW_MODE, "_zxart_view_mode"),
                (SETTING_FAVORITES_VIEW_MODE, "_favorites_view_mode"),
                (SETTING_ALLINONE_VIEW_MODE, "_allinone_view_mode"),
                (SETTING_ITCHIO_VIEW_MODE, "_itchio_view_mode"),
            ):
                if _pane_key in configuration_dictionary and configuration_dictionary[_pane_key] != "":
                    val = configuration_dictionary[_pane_key].strip().lower()
                    if val in ("table", "gallery"):
                        setattr(host, _attr, val)

            # Space-Invaders background animation preference (default on).
            # Applied before the pygame-mode restore below so the widget is
            # built with the right setting.
            _allinone_anim_pref = configuration_dictionary.get(
                SETTING_ALLINONE_PYGAME_ANIM, "").strip().lower()
            _allinone_anim_on = _allinone_anim_pref not in ("false", "0", "no")
            host._allinone_pygame_anim = _allinone_anim_on
            _anim_cb = getattr(host, "settings_pygame_anim_checkbox", None)
            if _anim_cb is not None:
                _anim_cb.blockSignals(True)
                _anim_cb.setChecked(_allinone_anim_on)
                _anim_cb.blockSignals(False)

            # Restore the Unite! pygame visualization mode if it was on last
            # session. Routed through the toggle button so the lazy import /
            # graceful-fallback path is reused; guarded so a transient
            # "pygame unavailable" doesn't overwrite the saved preference.
            _allinone_pg_pref = configuration_dictionary.get(
                SETTING_ALLINONE_PYGAME_MODE, "").strip().lower()
            if _allinone_pg_pref in ("true", "1", "yes") and \
                    hasattr(host, "allinone_pygame_button") and \
                    not host.allinone_pygame_button.isChecked():
                host._allinone_pygame_restoring = True
                try:
                    host.allinone_pygame_button.setChecked(True)
                finally:
                    host._allinone_pygame_restoring = False

            # NextSync retro-log starfield animation preference (default on);
            # applied before the mode restore below so the widget is built
            # with the right setting.
            _nextsync_anim_pref = configuration_dictionary.get(
                SETTING_NEXTSYNC_PYGAME_ANIM, "").strip().lower()
            _nextsync_anim_on = _nextsync_anim_pref not in ("false", "0", "no")
            host._nextsync_pygame_anim = _nextsync_anim_on
            _ns_anim_cb = getattr(host, "settings_nextsync_pygame_anim_checkbox", None)
            if _ns_anim_cb is not None:
                _ns_anim_cb.blockSignals(True)
                _ns_anim_cb.setChecked(_nextsync_anim_on)
                _ns_anim_cb.blockSignals(False)

            # Restore the NextSync retro 8-bit log mode the same way (routed
            # through the toggle so the lazy-import / fallback path is reused).
            _nextsync_pg_pref = configuration_dictionary.get(
                SETTING_NEXTSYNC_PYGAME_MODE, "").strip().lower()
            if _nextsync_pg_pref in ("true", "1", "yes") and \
                    hasattr(host, "nextsync_pygame_button") and \
                    not host.nextsync_pygame_button.isChecked():
                host._nextsync_pygame_restoring = True
                try:
                    host.nextsync_pygame_button.setChecked(True)
                finally:
                    host._nextsync_pygame_restoring = False

            # The Legacy NextSync sub-tab (9.7.80), hidden unless enabled.
            # Read FIRST: while it is hidden the two restores below must
            # land on the Remote Explorer, never on the legacy view.
            _legacy_tab_on = _legacy_nextsync_tab_on()

            # Restore the Remote Explorer view if it was open last session by
            # selecting its sub-tab, which drives all the show/hide +
            # widget-build side effects (the listen server itself is NOT
            # auto-started).
            _re_open_pref = configuration_dictionary.get(
                SETTING_NEXTSYNC_REMOTE_EXPLORER, "").strip().lower()
            if _re_open_pref in ("true", "1", "yes") and \
                    hasattr(host, "nextsync_mode_tabs") and \
                    host.nextsync_mode_tabs.currentIndex() != TRANSFER_SUBTAB_REMOTE:
                host._re_open_restoring = True
                # ...and the sub-tab flag: without it this selection would
                # write "remote" into SETTING_TRANSFER_SUBTAB, and the block
                # below would read its own overwrite instead of what the
                # user actually left the app on.
                host._transfer_subtab_restoring = True
                try:
                    host.nextsync_mode_tabs.setCurrentIndex(TRANSFER_SUBTAB_REMOTE)
                finally:
                    host._re_open_restoring = False
                    host._transfer_subtab_restoring = False

            # ...and THEN the Transfer tools sub-tab the app was left on.
            # Order is load-bearing and this block must stay below the one
            # above: the two settings answer different questions, and the
            # Remote Explorer restore has no idea the SD Card Utility exists.
            # A user who left the app on the SD Card page with Remote
            # Explorer as their NextSync experience has BOTH recorded, and
            # running the blocks the other way round would leave them staring
            # at the Remote Explorer they never asked to see.
            #
            # It stays ABOVE the autostart block that follows, though:
            # -start-remote-explorer-listener and the Settings autostart
            # checkbox are an explicit request for that view, for this run
            # only, and they are entitled to win.
            _sub_pref = str(configuration_dictionary.get(
                SETTING_TRANSFER_SUBTAB, "") or "").strip().lower()
            _sub_idx = TRANSFER_SUBTAB_BY_TOKEN.get(_sub_pref)
            if _sub_idx is not None and hasattr(host, "nextsync_mode_tabs") \
                    and host.nextsync_mode_tabs.currentIndex() != _sub_idx:
                # Both flags: reading a setting back must never rewrite it,
                # and selecting a NextSync sub-tab here would otherwise also
                # re-persist the experience choice.
                host._re_open_restoring = True
                host._transfer_subtab_restoring = True
                try:
                    host.nextsync_mode_tabs.setCurrentIndex(_sub_idx)
                finally:
                    host._re_open_restoring = False
                    host._transfer_subtab_restoring = False
            # Both restores have settled: tick the checkbox and show or hide
            # the Legacy NextSync sub-tab. With it off the bar is already
            # off that tab, so this only hides it.
            _apply_legacy_nextsync_tab(_legacy_tab_on)
            # The stack is assembled after this pane is built, and a
            # setCurrentIndex that changed nothing emits no signal, so sync
            # the page to the bar by hand rather than trusting the handler.
            _sync_stack = getattr(host, "_transfer_sync_stack", None)
            if _sync_stack is not None:
                _sync_stack()

            # Settings: "Automatically start Remote Explorer server on
            # startup". Restore the checkbox silently (its change handler
            # saves + guards; a restore must do neither) …
            _re_auto_pref = str(configuration_dictionary.get(
                SETTING_NEXTSYNC_RE_AUTOSTART, "") or "").strip().lower()
            _re_auto_on = _re_auto_pref in ("true", "1", "yes")
            _re_auto_cb = getattr(host, "settings_re_autostart_checkbox", None)
            if _re_auto_cb is not None:
                _re_auto_cb.blockSignals(True)
                _re_auto_cb.setChecked(_re_auto_on)
                _re_auto_cb.blockSignals(False)

            # -start-remote-explorer-listener: the command-line switch asks
            # for the '.sync5 -listen' server to be running from startup —
            # and since 9.5.16 the Settings autostart checkbox asks for the
            # same thing persistently. Force the Remote Explorer view open
            # (without persisting it — this run only, hence the
            # _re_open_restoring guard) and start the server once the event
            # loop is up, so the toasts, log pane and server closures it
            # talks to all exist by then.
            if ((_zxnu_start_re_listener() or _re_auto_on)
                    and hasattr(host, "nextsync_mode_tabs")):
                _start_re_view_and_listener()

            # ---- the last-look UX restore (9.5.14): size first, then the
            # remembered monitor, then the explorer column widths — the
            # window is not shown yet, so all of it lands before first
            # paint. The Remote Explorer panes restore in the pane builder
            # (they do not exist yet); anything missing or garbled leaves
            # the defaults exactly as before the feature.
            _win_pref = str(configuration_dictionary.get(
                SETTING_WINDOW_SIZE, "")).strip()
            if "x" in _win_pref:
                try:
                    _win_w, _win_h = (int(_v) for _v in
                                      _win_pref.split("x")[:2])
                    if _win_w >= 640 and _win_h >= 480:
                        host.resize(_win_w, _win_h)
                except (TypeError, ValueError):
                    pass
            _scr_pref = str(configuration_dictionary.get(
                SETTING_WINDOW_SCREEN, "")).strip()
            if _scr_pref:
                for _scr in QGuiApplication.screens():
                    if _scr.name() != _scr_pref:
                        continue
                    # Centre on the remembered monitor, clamped to it — a
                    # monitor that shrank (or a saved size that outgrew
                    # it) must not park the window off-screen. A monitor
                    # that is GONE simply falls through to Qt's default
                    # placement on the primary.
                    _av = _scr.availableGeometry()
                    _fit_w = min(host.width(), _av.width())
                    _fit_h = min(host.height(), _av.height())
                    host.resize(_fit_w, _fit_h)
                    host.move(_av.x() + (_av.width() - _fit_w) // 2,
                              _av.y() + (_av.height() - _fit_h) // 2)
                    break
            for _cols_key, _cols_attr in (
                (SETTING_SDCARD_TREE_COLS, "treeview"),
                (SETTING_IMAGE_TREE_COLS, "image_treeview"),
            ):
                apply_tree_column_widths(
                    getattr(host, _cols_attr, None),
                    configuration_dictionary.get(_cols_key, ""))
            # The Ctrl+wheel font zoom's restore half (the two trees above,
            # plus the NextSync Classic sync tree since 9.7.39, which is
            # built long before this runs; the Remote Explorer pair restores
            # at its lazy construction in zxnu_nextsync_pane, like its column
            # widths).
            for _font_key, _font_attr in (
                (SETTING_SDCARD_TREE_FONT, "treeview"),
                (SETTING_IMAGE_TREE_FONT, "image_treeview"),
                (SETTING_NEXTSYNC_TREE_FONT, "nextsync_treeview"),
            ):
                apply_tree_font_pt(
                    getattr(host, _font_attr, None),
                    configuration_dictionary.get(_font_key, ""))

            # Restore the saved splitter positions (SD Card explorers ⇄
            # log, GetIt results ⇄ MOTD, and since 9.7.2 the SD Card
            # local ⇄ disk-image explorers side by side - that one's pair
            # is "left,right"; the loop below is pair-agnostic). The window
            # is not shown yet, so QSplitter re-applies the sizes on first
            # layout; the stretch factors absorb any difference between the
            # saved and actual window size. The Remote Explorer's own
            # local ⇄ Next splitter is NOT here: that widget is built
            # lazily, after this runs, so it restores itself from the cfg
            # on construction (zxnu_nextsync_pane passes the value in).
            for _split_key, _split_attr in (
                (SETTING_SDCARD_SPLITTER, "sdcard_splitter"),
                (SETTING_GETIT_SPLITTER,  "getit_splitter"),
                (SETTING_SDCARD_HSPLITTER, "sdcard_hsplitter"),
            ):
                _split_pref = str(configuration_dictionary.get(
                    _split_key, "")).strip()
                _split_widget = getattr(host, _split_attr, None)
                if _split_pref and _split_widget is not None:
                    try:
                        _top, _bottom = (int(_v) for _v in _split_pref.split(",")[:2])
                        # Bounded, and OverflowError caught: a corrupt
                        # "99999999999,110" clears the positive test and
                        # then raises out of Qt (an ArithmeticError, which
                        # TypeError/ValueError does not cover), which used
                        # to abandon every restore below this loop.
                        if 0 < _top < SPLITTER_MAX_PANE_PX and \
                                0 < _bottom < SPLITTER_MAX_PANE_PX:
                            _split_widget.setSizes([_top, _bottom])
                    except (TypeError, ValueError, OverflowError):
                        pass

            # Restore the SD Card retro 8-bit log mode the same way.
            _sdcard_pg_pref = configuration_dictionary.get(
                SETTING_SDCARD_PYGAME_LOG, "").strip().lower()
            if _sdcard_pg_pref in ("true", "1", "yes") and \
                    hasattr(host, "main_pygame_button") and \
                    not host.main_pygame_button.isChecked():
                host._main_pygame_restoring = True
                try:
                    host.main_pygame_button.setChecked(True)
                finally:
                    host._main_pygame_restoring = False

            # Restore the Help ("?") retro 8-bit console mode the same way.
            _help_pg_pref = configuration_dictionary.get(
                SETTING_HELP_PYGAME_LOG, "").strip().lower()
            if _help_pg_pref in ("true", "1", "yes") and \
                    hasattr(host, "help_pygame_button") and \
                    not host.help_pygame_button.isChecked():
                host._help_pygame_restoring = True
                try:
                    host.help_pygame_button.setChecked(True)
                finally:
                    host._help_pygame_restoring = False

            # Restore each pane's Classic/Retro item-viewer choice. Routed
            # through the toggle button so the pygame-availability check and
            # label update are reused; persisting during restore is a no-op
            # (save_configuration_file is guarded while _initialising).
            host._retro_restoring = True
            try:
                for _retro_key, _retro_btn_attr in (
                    (SETTING_GETIT_ITEM_RETRO,     "getit_retro_button"),
                    (SETTING_ZXDB_ITEM_RETRO,      "zxdb_retro_button"),
                    (SETTING_ZXART_ITEM_RETRO,     "zxart_retro_button"),
                    (SETTING_ITCHIO_ITEM_RETRO,    "itchio_retro_button"),
                    (SETTING_FAVORITES_ITEM_RETRO, "favorites_retro_button"),
                ):
                    _retro_pref = configuration_dictionary.get(
                        _retro_key, "").strip().lower()
                    _retro_btn = getattr(host, _retro_btn_attr, None)
                    if (_retro_pref in ("true", "1", "yes") and _retro_btn is not None
                            and not _retro_btn.isChecked()):
                        _retro_btn.setChecked(True)
            finally:
                host._retro_restoring = False

            # itch.io tab: prefill the saved API key and apply the saved
            # show/hide preference (the tab is built visible by default).
            try:
                _key_field = getattr(host, "itchio_key_input", None)
                if _key_field is not None:
                    _key_field.setText(
                        configuration_dictionary.get(SETTING_ITCHIO_API_KEY, "") or "")
                _itch_show_pref = configuration_dictionary.get(
                    SETTING_SHOW_ITCHIO_TAB, "").strip().lower()
                _itch_show = _itch_show_pref not in ("false", "0", "no")  # default on
                _itch_cb = getattr(host, "settings_show_itchio_tab_checkbox", None)
                if _itch_cb is not None and _itch_cb.isEnabled():
                    _itch_cb.blockSignals(True)
                    _itch_cb.setChecked(_itch_show)
                    _itch_cb.blockSignals(False)
                _itch_fn = getattr(host, "_itchio_tab_set_visible", None)
                if _itch_fn is not None:
                    _itch_fn(_itch_show)
                # Auto-connect once at startup when the tab is enabled and a
                # key was saved, so collections are ready without the user
                # having to click Connect.
                _itch_load = getattr(host, "_itchio_load_collections", None)
                _itch_key = (configuration_dictionary.get(
                    SETTING_ITCHIO_API_KEY, "") or "").strip()
                if (_itch_show and _itch_key and _itch_load is not None
                        and not getattr(host, "_itchio_autoconnected", False)):
                    host._itchio_autoconnected = True
                    QTimer.singleShot(0, _itch_load)
            except Exception:
                pass

            # Alien Floyd's (pygame-ce) optional background + dedicated tab
            # (both default off). Disable the controls when pygame-ce is not
            # installed, but leave the saved preferences untouched.
            try:
                # Seed the persisted arcade high-score table and wire the
                # saver.  The table (top 5, NAME:SCORE pairs) is the single
                # source of truth; the player adds an entry by spelling
                # their name (shooting letters) when a run makes the list.
                try:
                    import zxnu_pygame as _zpg_hs

                    def _save_alien_table(serialized):
                        configuration_dictionary[SETTING_ALIEN_FLOYD_HISCORES] = str(serialized)
                        try:
                            save_configuration_file()
                        except Exception:
                            pass
                    _zpg_hs.set_alien_table_save_cb(_save_alien_table)
                    _zpg_hs.init_alien_table(
                        configuration_dictionary.get(
                            SETTING_ALIEN_FLOYD_HISCORES, ""))
                except Exception:
                    pass
                _af_bg_on = configuration_dictionary.get(
                    SETTING_ALIEN_FLOYD_BG, "").strip().lower() in ("true", "1", "yes")
                _af_tab_on = configuration_dictionary.get(
                    SETTING_ALIEN_FLOYD_TAB, "").strip().lower() in ("true", "1", "yes")
                _af_ok = False
                try:
                    from zxnu_pygame import pygame_available as _pg_avail
                    _af_ok = bool(_pg_avail()[0])
                except Exception:
                    _af_ok = False
                _af_bg_cb = getattr(host, "settings_alien_floyd_bg_checkbox", None)
                _af_tab_cb = getattr(host, "settings_alien_floyd_tab_checkbox", None)
                if not _af_ok:
                    for _cb in (_af_bg_cb, _af_tab_cb):
                        if _cb is not None:
                            _cb.setEnabled(False)
                            _cb.setToolTip(
                                "Requires the optional 'pygame-ce' package.\n"
                                + zxnu_optional_install_hint("pygame-ce"))
                else:
                    if _af_bg_cb is not None:
                        _af_bg_cb.blockSignals(True)
                        _af_bg_cb.setChecked(_af_bg_on)
                        _af_bg_cb.blockSignals(False)
                    if _af_tab_cb is not None:
                        _af_tab_cb.blockSignals(True)
                        _af_tab_cb.setChecked(_af_tab_on)
                        _af_tab_cb.blockSignals(False)
                    if _af_bg_on and hasattr(host, "_apply_alien_floyd_bg"):
                        host._apply_alien_floyd_bg(True)
                    if _af_tab_on and hasattr(host, "_alien_floyd_tab_set_visible"):
                        host._alien_floyd_tab_set_visible(True)
            except Exception:
                pass

            # zxART API language (eng/pol/spa)
            _zxart_lang_cfg = configuration_dictionary.get(SETTING_ZXART_LANGUAGE, "").strip().lower()
            if _zxart_lang_cfg in ("eng", "pol", "spa"):
                _zxart_set_language(_zxart_lang_cfg)
            if hasattr(host, "zxart_language_combo"):
                cb = host.zxart_language_combo
                code = _zxart_lang()
                for _i in range(cb.count()):
                    if cb.itemData(_i) == code:
                        cb.blockSignals(True)
                        cb.setCurrentIndex(_i)
                        cb.blockSignals(False)
                        break

            saved_mode = configuration_dictionary.get(SETTING_ZXDB_LAST_MODE, "").strip()
            if saved_mode:
                for _i in range(host.zxdb_mode_combo.count()):
                    if host.zxdb_mode_combo.itemData(_i) == saved_mode:
                        host.zxdb_mode_combo.setCurrentIndex(_i)
                        break

            def _load_color_setting(setting_key, default_hex, color_attr, btn_attr):
                hex_val = configuration_dictionary.get(setting_key, "").strip()
                color = hex_to_qcolor(hex_val) if hex_val else hex_to_qcolor(default_hex)
                setattr(host, color_attr, color)
                btn = getattr(host, btn_attr)
                btn.setStyleSheet(f"background-color: {qcolor_to_hex(color)}; border: 1px solid #888;")

            _load_color_setting(SETTING_COLOR_UP_DIRECTORY, DEFAULT_COLOR_UP_DIRECTORY, "img_color_up_directory", "settings_btn_color_up_directory")
            _load_color_setting(SETTING_COLOR_DIR_NAME,     DEFAULT_COLOR_DIR_NAME,     "img_color_dir_name",     "settings_btn_color_dir_name")
            _load_color_setting(SETTING_COLOR_DIR_TYPE,     DEFAULT_COLOR_DIR_TYPE,     "img_color_dir_type",     "settings_btn_color_dir_type")
            _load_color_setting(SETTING_COLOR_FILE_NAME,    DEFAULT_COLOR_FILE_NAME,    "img_color_file_name",    "settings_btn_color_file_name")
            _load_color_setting(SETTING_COLOR_FILE_EXT,     DEFAULT_COLOR_FILE_EXT,     "img_color_file_ext",     "settings_btn_color_file_ext")
            _load_color_setting(SETTING_COLOR_FILE_SIZE,    DEFAULT_COLOR_FILE_SIZE,    "img_color_file_size",    "settings_btn_color_file_size")
            _load_color_setting(SETTING_COLOR_GENERAL_TEXT, DEFAULT_COLOR_GENERAL_TEXT, "img_color_general_text", "settings_btn_color_general_text")
            _load_color_setting(SETTING_COLOR_RETRO_LOG,    DEFAULT_COLOR_RETRO_LOG,    "img_color_retro_log",    "settings_btn_color_retro_log")
            _load_color_setting(SETTING_COLOR_BACKGROUND,   DEFAULT_COLOR_BACKGROUND,   "img_color_background",   "settings_btn_color_background")
            # Push the restored retro-log color to any already-built retro
            # consoles (normally they are built later, lazily, and seed
            # themselves from img_color_retro_log at construction).
            if hasattr(host, "_apply_retro_log_color"):
                host._apply_retro_log_color()

            # Desktop theme mode. Automatic re-detects the OS light/dark
            # theme at every startup and Dark re-applies the dark tweaks
            # (both overriding the per-colour values just loaded); Custom
            # keeps the hand-picked colours above.
            _theme_cfg = configuration_dictionary.get(SETTING_DESKTOP_THEME, "").strip().lower()
            if _theme_cfg in (DESKTOP_THEME_AUTOMATIC, DESKTOP_THEME_WHITE,
                              DESKTOP_THEME_DARK, DESKTOP_THEME_BLACK,
                              DESKTOP_THEME_CUSTOM):
                host._desktop_theme_mode = _theme_cfg
            if hasattr(host, "_select_desktop_theme_in_combo"):
                host._select_desktop_theme_in_combo(host._desktop_theme_mode)
            if hasattr(host, "_apply_desktop_theme_colors"):
                host._apply_desktop_theme_colors(persist=False)

            # Background opacity
            _bg_opacity_raw = configuration_dictionary.get(SETTING_BG_OPACITY, "").strip()
            _bg_opacity_val = BackgroundWidget.DEFAULT_OPACITY
            if _bg_opacity_raw:
                try:
                    _bg_opacity_val = max(0, min(100, int(_bg_opacity_raw)))
                except (TypeError, ValueError):
                    pass
            host.settings_bg_opacity_slider.blockSignals(True)
            host.settings_bg_opacity_spinbox.blockSignals(True)
            host.settings_bg_opacity_slider.setValue(_bg_opacity_val)
            host.settings_bg_opacity_spinbox.setValue(_bg_opacity_val)
            host.settings_bg_opacity_slider.blockSignals(False)
            host.settings_bg_opacity_spinbox.blockSignals(False)
            host._bg_widget.set_bg_opacity(_bg_opacity_val)
            _pane_alpha = max(0, min(255, int(255 - (_bg_opacity_val / 100.0) * 255)))
            host._tab_widget.setStyleSheet(host._build_tab_stylesheet(_pane_alpha))

            # Background image selection
            _bg_image_raw = configuration_dictionary.get(SETTING_BG_IMAGE, "").strip()
            if _bg_image_raw:
                # Resource paths are stored with a :/ prefix; filesystem paths
                # are stored as basenames relative to the script directory.
                if _bg_image_raw.startswith(":/"):
                    _bg_full_load = _bg_image_raw
                    _path_valid = not QPixmap(_bg_full_load).isNull()
                else:
                    _bg_dir_load = ZXNU_DATA_ROOT
                    _bg_full_load = os.path.join(_bg_dir_load, _bg_image_raw)
                    _path_valid = os.path.isfile(_bg_full_load)
                if _path_valid:
                    # Find matching combo entry
                    _cb = getattr(host, "settings_bg_image_combo", None)
                    if _cb is not None:
                        for _ci in range(_cb.count()):
                            if _cb.itemData(_ci) == _bg_full_load:
                                _cb.blockSignals(True)
                                _cb.setCurrentIndex(_ci)
                                _cb.blockSignals(False)
                                break
                    host._bg_widget.set_bg_image(_bg_full_load)
                    _prev = getattr(host, "settings_bg_image_preview", None)
                    if _prev is not None:
                        _px = QPixmap(_bg_full_load)
                        if not _px.isNull():
                            _prev.setPixmap(
                                _px.scaled(160, 90, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                            )
            # If empty / not found, BackgroundWidget is already in Random mode,
            # showing the one image it picked at construction.

            # Favorites
            try:
                _fav_raw = configuration_dictionary.get(SETTING_FAVORITES, "").strip()
                if _fav_raw:
                    _fav_list = json.loads(_fav_raw)
                    if isinstance(_fav_list, list):
                        host._favorites = []
                        host._favorites_index = set()
                        for _it in _fav_list:
                            if not isinstance(_it, dict):
                                continue
                            _src = str(_it.get("source") or "")
                            _id  = str(_it.get("id") or "")
                            if not _src or not _id:
                                continue
                            # A zxArt picture starred on 9.7.84 or earlier
                            # may carry a kind nothing knows ("zxart_pic").
                            zxart_repair_favorite(_it)
                            host._favorites.append(_it)
                            host._favorites_index.add((_src, _id))
                if hasattr(host, "_fav_update_tab_badge"):
                    host._fav_update_tab_badge()
                if hasattr(host, "_fav_refresh_all"):
                    host._fav_refresh_all()
            except Exception:
                pass

            config_loaded_with_success = True
            add_main_log_window(ui_tr_now("Loaded configuration file."))
            logging.info("Configuration file loaded successfully.")

        except ValueError as e:
            logging.error(f"Error parsing the configuration file. Value error: {e}")
        except IOError as e:
            logging.error(f"Failed to load configuration file. IOError: {e}")
        except FileNotFoundError:
            logging.error(f"Configuration file not found!")
        except Exception as e:
            logging.error(f"Failed to load configuration file. Exception: {e}")

        # A FIRST run has no hdfg.cfg, so the restore above never ran (the
        # open() raised; note `except IOError` catches FileNotFoundError ahead
        # of its own branch). Default the sync root here too - a run whose
        # restore already filled it, or the user's own saved root, is left
        # alone (_fill_default_nextsync_root only fills an empty setting).
        if not config_loaded_with_success:
            try:
                if not _saved_under_switch:
                    _apply_settings_by_switch()
                if _fill_default_nextsync_root():
                    _restore_nextsync_root_ui()
                # A first run has no saved choice, which means the Legacy
                # NextSync sub-tab is OFF (9.7.80): hide it and open the
                # NextSync page on the Remote Explorer. After the sync root,
                # which the Remote Explorer reads when it is built. (A cfg
                # that failed part-way reaches this too; it is idempotent.)
                if hasattr(host, "nextsync_mode_tabs"):
                    _apply_legacy_nextsync_tab(_legacy_nextsync_tab_on())
                    _sync_stack = getattr(host, "_transfer_sync_stack", None)
                    if _sync_stack is not None:
                        _sync_stack()
                # The switch asked for the server this run; with no cfg the
                # autostart CHECKBOX cannot be set, so the switch alone.
                if _zxnu_start_re_listener() and hasattr(host, "nextsync_mode_tabs"):
                    _start_re_view_and_listener()
            except Exception:
                logging.exception("could not apply the default NextSync sync root")

        return config_loaded_with_success


    def save_configuration_file():

        # Skip saves that are triggered by signal emissions during __init__
        # while widgets are being set up (before load_configuration_file runs).
        if host._initialising:
            return

        get_pyhdfmgooey_currenttab_config()

        try:

            config_array = []
            # Explicit UTF-8: settings values include free-form JSON (the
            # favorites list keeps raw API metadata — Cyrillic titles etc.)
            # which the Windows locale code page cannot encode; without
            # this the write raised UnicodeEncodeError and truncated the
            # cfg, losing the favorites and every setting after them.
            with open(ZX_NEXT_UNITE_CONFIG_FILE_NAME, "w", encoding="utf-8") as config_file:
                for cs in CONFIG_FILE_SETTINGS:
                    value = configuration_dictionary[cs]
                    if cs in _saved_under_switch and value == _settings_by_switch[cs]:
                        value = _saved_under_switch[cs]
                    config_array.append(cs + "=" + str(value) + '\n')

                config_file.writelines(config_array)

            if ZX_NEXT_UNITE_VERBOSE_LOG_MODE:
                logging.info("Configuration file saved successfully.")
                add_main_log_window(ui_tr_now("Saved configuration file."))


        except IOError as e:
            logging.error(f"Failed to save configuration file with IOError: {e}")
            add_main_log_window(ui_tr_now(
                "Failed to save configuration file with IOError: {error}"
            ).format(error=e))
        except Exception as e:
            logging.error(f"An unexpected error occurred while saving the configuration file. Exception: {e}")
            add_main_log_window(f"An unexpected error occurred while saving the configuration file. Exception: {e}")

    # Re-bound to bare __init__ locals at the call site.
    host.load_configuration_file = load_configuration_file
    host.save_configuration_file = save_configuration_file
