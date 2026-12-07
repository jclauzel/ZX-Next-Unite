"""zxnu_settings_pane.py — the Settings tab builder.

Strangler extraction from MainWindow.__init__ (builder-function seam, see
zxnu_zxdb_pane.py): the whole Settings-tab construction blob — every settings
row widget plus its inline change-handler closures (self-update / theme /
colors / gallery / NextSync HTTP bridge + bearer token / MAME / CSpect /
Alien Floyd's / itch.io / conflict policy / sort mode ...) — now lives here as
build_settings_pane(host, ...). Every ``self.settings_*`` (and friends)
attribute is written to ``host`` so MainWindow keeps its historical attribute
surface (load_configuration_file restores checkbox state through them). The
monolith keeps only the wid_inner.tab.addTab(settings_tab_page, ...) line,
fed by the host.settings_tab_page attribute written at the end (the page
holds the Basic / Advanced switch bar above the scroll area, 9.7.63). See
CLAUDE.md and the memory ``strangler-extraction-pattern``.
"""
from __future__ import annotations

import logging
import os
import sys

from PySide6.QtCore import (Qt, QTimer, QEvent, QRectF, QSize)
from PySide6.QtGui import (QColor, QFont, QPixmap, QPainter, QPen)
from PySide6.QtWidgets import (QApplication, QWidget, QLabel, QPushButton, QCheckBox,
    QComboBox, QLineEdit, QGridLayout, QHBoxLayout, QVBoxLayout, QFrame,
    QScrollArea, QSlider, QSpinBox, QColorDialog, QAbstractButton, QGroupBox,
    QLayout, QListWidget, QListWidgetItem, QAbstractItemView, QFileDialog)

import espemu
import zxnu_itchio
from zxnu_http_bridge import flask_available
from zxnu_i18n import (DEFAULT_UI_LANGUAGE, UI_LANGUAGES, normalize_ui_language,
                       ui_tr_now)
from zxnu_config import *
from zxnu_api import *
from zxnu_gallery import *
from zxnu_media import *
from zxnu_workers import *


# ---------------------------------------------------------------------------
# The Settings tab's visual order — ONE name per row, top to bottom.
# This tuple is the only place that decides where a settings row appears:
# every widget is placed with _place("<name>", widget, col, ...) (the one
# placement call inside build_settings_pane), so adding a setting means
# inserting its name here and placing its widgets — every row below moves
# down by itself. Never hardcode a grid row index again (the 9.5.17 checkbox
# insertion had to renumber 30+ call sites by hand).
# tests/test_ui_offscreen.py asserts widget positions through this same
# mapping, so a call site that bypasses it fails the suite.
#
# 9.7.63: some rows live inside a GROUP BOX (SETTINGS_TAB_GROUPS below): the
# MAME settings, the CSpect settings and the RS232 ESP emulation they
# share, each boxed like the Launch Mame / Launch CSpect groups of the SD
# Card tab. A group's rows are CONTIGUOUS here, the box takes their place
# in the main grid, and settings_grid_row() answers a grouped row's index
# INSIDE its box (settings_grid_group() names the box). And the tab opens
# in BASIC mode: only SETTINGS_BASIC_ROWS show until the Basic / Advanced
# switch at the top right is flipped.
# ---------------------------------------------------------------------------
SETTINGS_TAB_ROWS = (
    "zxnextremote_update_check",
    "zxnu_update_check",
    "re_update_prompt",
    "sync5_img_autodeploy",
    "zxnextremote_itch_link",
    "qlnextremote_update_check",
    "ui_language",
    "wizard",
    "desktop_theme",
    "warn_image_nearly_full",
    "no_prompt_on_deletion",
    "delete_to_recycle_bin",
    "re_autostart",
    "nextsync_send_conflict",
    "nextsync_verify_crc",
    "nextsync_sessions",
    "nextsync_drop_silent_next",
    "avail_check",
    "multi_search",
    "search_autocomplete",
    "gallery_anim",
    "gallery_rows",
    "gallery_cols",
    "gallery_img_size",
    "gallery_slideshow",
    "search_sort",
    "colors_section",
    "general_font",
    "color_background",
    "color_up_directory",
    "color_dir_name",
    "color_dir_type",
    "color_file_name",
    "color_file_ext",
    "color_file_size",
    "color_general_text",
    "color_retro_log",
    "retro_log_font",
    "reset_theme",
    "bg_opacity",
    "bg_image",
    "crash_log",
    "no_emulator_toast",
    "emulator_search_paths",   # the extra folders the detection looks into (9.7.73) - Advanced
    # -- the "MAME" group box (9.7.63) --
    "mame_rom",
    "mame_params",
    "mame_update_check",   # also the Flatpak options box — platform alternates
    "mame_rs232_esp",      # the MAME master checkbox of the shared RS232 ESP emulation
    # -- the "CSpect" group box (9.7.63) --
    "cspect_params",
    "cspect_mcp",          # checkbox + port: launch CSpect with its own MCP server (9.7.57)
    "cspect_update_check",
    "cspect_discard_restricted_updates",   # skip beta / patreon / builder CSpect builds in that check (9.7.58)
    "cspect_rs232_esp",    # the CSpect master checkbox of the same emulation (9.7.58)
    # -- the "RS232 ESP emulation (MAME and CSpect)" group box: ONE worker --
    "rs232_esp_port",
    "rs232_esp_ip",        # the address the emulated Next reports (9.7.54)
    "rs232_esp_verbose",
    "sdcard_pygame_anim",
    "alien_floyd_bg",
    "alien_floyd_tab",
    "nextsync_pygame_anim",
    "legacy_nextsync_tab",  # show the one-way Legacy NextSync sub-tab (9.7.80) - Advanced, default off
    "itchio_tab",
    "http_bridge",         # master checkbox + port + max connections
    "http_bridge_token",   # the bearer-token row - Advanced only (9.7.63)
    "http_bridge_trace",
    "mcp_server",          # checkbox + port (9.7.57)
    "mcp_server_token",    # the bearer-token row - Advanced only (9.7.63)
    "mcp_server_hint",     # the connect-hint line + Copy to clipboard
    "open_config_file",
)
# A duplicate name would silently stack two rows on one grid row — the
# import must fail instead.
assert len(set(SETTINGS_TAB_ROWS)) == len(SETTINGS_TAB_ROWS), \
    "duplicate name in SETTINGS_TAB_ROWS"

# The group boxes (9.7.63): (key, title, member rows). A title is a widget
# text, so it is catalogued like every other Settings label; "MAME" and
# "CSpect" are proper names and translate to themselves.
SETTINGS_TAB_GROUPS = (
    ("mame", "MAME",
     ("mame_rom", "mame_params", "mame_update_check", "mame_rs232_esp")),
    ("cspect", "CSpect",
     ("cspect_params", "cspect_mcp", "cspect_update_check",
      "cspect_discard_restricted_updates", "cspect_rs232_esp")),
    ("rs232_esp", "RS232 ESP emulation (MAME and CSpect)",
     ("rs232_esp_port", "rs232_esp_ip", "rs232_esp_verbose")),
)

# The rows BASIC mode shows (9.7.63) - Julien's list, from the feedback that
# the tab was too much: the update checks, the language, Wizzy, the theme,
# the Recycle Bin, the Remote Explorer autostart and its CRC check, the
# search order, the two font sizes, the emulators' update checks and their
# RS232 ESP switches with the port and the address, the MAME machine (ROM /
# system - Basic since 9.7.64, a KS3 owner picks specnext_ks3 first thing),
# the itch.io tab, the
# HTTP bridge and the MCP server - each WITHOUT its "Require bearer token"
# row, which Julien moved behind Advanced on seeing the first cut.
# Everything else waits behind Advanced.
SETTINGS_BASIC_ROWS = frozenset((
    "zxnu_update_check",
    "ui_language",
    "wizard",
    "desktop_theme",
    "delete_to_recycle_bin",
    "re_autostart",
    "nextsync_verify_crc",
    "search_sort",
    "general_font",
    "retro_log_font",
    "mame_rom",             # the MAME machine (tbblue / specnext_ks1..3) - Basic since 9.7.64
    "mame_update_check",
    "mame_rs232_esp",
    "cspect_update_check",
    "cspect_discard_restricted_updates",
    "cspect_rs232_esp",
    "rs232_esp_port",
    "rs232_esp_ip",
    "itchio_tab",
    "http_bridge",
    "http_bridge_trace",
    "mcp_server",
    "mcp_server_hint",
))
assert SETTINGS_BASIC_ROWS <= set(SETTINGS_TAB_ROWS), \
    "SETTINGS_BASIC_ROWS names a row SETTINGS_TAB_ROWS does not have"

# Dynamic property a widget carries while BASIC mode hides it - the only
# widgets Advanced re-shows, so a widget the app hid for its own reason
# (a feature flag) is never revealed by the switch.
SETTINGS_MODE_HIDDEN_PROP = "zxnu_settings_mode_hidden"


def _build_settings_tables():
    """Resolve the flat row order against the groups ONCE, at import: for
    every row the layout it lives in ("" = the main grid, else a group key)
    and its row index THERE; for every group the main-grid row its box
    takes. A group whose members are not contiguous in SETTINGS_TAB_ROWS,
    or a row claimed by two groups, fails the import."""
    group_of, layout_row, anchor = {}, {}, {}
    first_of = {}
    for key, _title, members in SETTINGS_TAB_GROUPS:
        assert members and key not in anchor, key
        first_of[members[0]] = (key, members)
    rows = list(SETTINGS_TAB_ROWS)
    i = main_row = 0
    while i < len(rows):
        name = rows[i]
        if name in first_of:
            key, members = first_of[name]
            assert tuple(rows[i:i + len(members)]) == tuple(members), \
                f"group {key!r}: its rows must be contiguous in SETTINGS_TAB_ROWS"
            anchor[key] = main_row
            for j, member in enumerate(members):
                assert member not in group_of, member
                group_of[member] = key
                layout_row[member] = j
            i += len(members)
        else:
            assert all(name not in m for _k, _t, m in SETTINGS_TAB_GROUPS), \
                f"{name!r} is a group member but not at its group's position"
            group_of[name] = ""
            layout_row[name] = main_row
            i += 1
        main_row += 1
    return group_of, layout_row, anchor


_SETTINGS_GROUP_OF, _SETTINGS_LAYOUT_ROW, _SETTINGS_GROUP_ANCHOR = \
    _build_settings_tables()


class HostIpCombo(QComboBox):
    """The RS232 ESP station-address picker (9.7.54): an editable combo
    over this PC's IPv4 addresses - "Automatic (<primary>)" carrying "",
    every address :func:`espemu.host_ipv4_addresses` finds, 127.0.0.1
    last, and the saved value added as a row when the list does not carry
    it - re-enumerated each time the dropdown OPENS (a VPN or a virtual
    adapter comes and goes between launches).

    It owns its whole behaviour, so it can be driven with REAL key and
    mouse events headlessly (tests/test_esp_ip_combo.py); the pane hands
    in three callables: ``saved()`` (the stored value), ``persist(value)``
    (store it and apply it live) and ``refused(text)`` (tell the user).

    The editable-QComboBox rules ``zxnu_pathhistorycombo`` paid for apply
    here too, every one of them:

    * a COMMIT is the user typing (``textEdited``, never fired by a program
      write) and then pressing Return or leaving the box for another widget
      - read from the line edit's ``returnPressed`` and this combo's own
      ``focusOutEvent``, NOT from ``editingFinished``: that one also fires
      from inside ``showPopup()``, and Qt 6 emits it once per edit, so after
      the dropdown had been opened a later focus-out emitted NOTHING and an
      address typed before a look at the list was never saved (measured).
      The focus-out is the COMBO's: QComboBox forwards focus events to its
      line edit by a direct call, which no event filter on the line edit
      ever sees. A focus-out to a popup (the dropdown, a context menu) or
      to another application is not a commit;
    * a PICK is recognised from the gesture, in the popup's event filter (a
      left release over a row, or Return on the highlighted one) -
      ``activated`` also fires on an Escape dismissal and on a focus-out
      whose text matches a row; the right and middle buttons are swallowed
      in the popup, whose container selects a row on ANY release. Return
      is marked on ShortcutOverride, not KeyPress: the container picks the
      row on the ShortcutOverride that precedes the key press and emits
      ``activated`` right there, so a KeyPress mark came after the pick it
      was for and stayed armed for the next echo (measured). For the same
      reason the filter is moved to the FRONT of the view's filters every
      time the popup opens, and an arm nothing consumed is dropped on the
      next event-loop turn (the container ignores some releases);
    * NoInsert (Return would append the typed text as a row), no completer
      (the inline one rewrites a half-typed ``10.0`` into the first
      matching row), a swallowed wheel (a notch is reported as a pick);
    * the display write after a commit is deferred one event-loop turn:
      Return emits ``editingFinished`` BEFORE QComboBox's own Return
      handling, which matches whatever text it then finds against a row.

    One rule of its own: opening the dropdown re-reads the rows, and that
    must keep an address the user is half-way through typing (measured on
    the first cut: it reset the box to the saved row, losing the input).
    """

    def __init__(self, *, saved, persist, refused, addresses=None,
                 primary=None, parent=None):
        super().__init__(parent)
        self._saved = saved
        self._persist = persist
        self._refused = refused
        self._addresses = addresses or espemu.host_ipv4_addresses
        self._primary_fn = primary or espemu.primary_ipv4
        self._primary = espemu.LOOPBACK_IP
        self._user_edited = False
        self._opening_popup = False
        self._pick_armed = False
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.NoInsert)
        self.setCompleter(None)
        self.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.setMinimumContentsLength(18)
        self._edit = self.lineEdit()
        self._edit.textEdited.connect(self._note_user_edit)
        self._edit.returnPressed.connect(self._maybe_commit)
        self.activated.connect(self._on_activated)
        self.refresh()

    # ---- the rows -------------------------------------------------------
    def auto_label(self):
        return ui_tr_now("Automatic ({ip})").format(ip=self._primary)

    def refresh(self):
        """Re-read this PC's addresses into the rows (bounded, see
        espemu.host_ipv4_addresses) and select the saved value - keeping
        text the user is in the middle of typing."""
        typed = self.lineEdit().text() if self._user_edited else None
        self._primary = self._primary_fn() or espemu.LOOPBACK_IP
        try:
            addrs = [ip for ip in self._addresses()
                     if ip != espemu.LOOPBACK_IP]
        except Exception:                               # noqa: BLE001
            logging.exception("RS232 ESP: listing this PC's addresses failed")
            addrs = []
        self.blockSignals(True)
        try:
            self.clear()
            self.addItem(self.auto_label(), "")
            for ip in addrs:
                self.addItem(ip, ip)
            self.addItem(espemu.LOOPBACK_IP, espemu.LOOPBACK_IP)
        finally:
            self.blockSignals(False)
        self.show_value(self._saved())
        if typed is not None:
            self.lineEdit().setText(typed)
            self._user_edited = True

    def show_value(self, value):
        """Select the row carrying *value* ("" is the Automatic row),
        adding one for an address the list does not carry (typed, or saved
        on a PC that no longer has it). Display only - the config restore
        calls it too - so nothing is committed and any typing is dropped."""
        value = str(value or "")
        self.blockSignals(True)
        try:
            idx = self.findData(value)
            if idx < 0:
                self.addItem(value, value)
                idx = self.count() - 1
            self.setCurrentIndex(idx)
            # setCurrentIndex leaves the line edit alone when the index does
            # not change, so a refused typed text would stay on screen.
            self.lineEdit().setText(self.itemText(idx))
        finally:
            self.blockSignals(False)
        self._user_edited = False

    def retranslate(self):
        """A language switch: the Automatic row's text is written at runtime
        through ui_tr_now, which the widget walk adopts as its own source and
        cannot switch - its owner rewrites it (called from _i18n_apply, like
        the Remote Explorer's Start button)."""
        if self.count() and self.itemData(0) == "":
            shown = self.currentIndex() == 0 and not self._user_edited
            self.setItemText(0, self.auto_label())
            if shown:
                self.lineEdit().setText(self.itemText(0))

    # ---- the dropdown ---------------------------------------------------
    def showPopup(self):
        self._pick_armed = False
        # Qt emits the line edit's FocusOut (PopupFocusReason) from INSIDE
        # this call; _maybe_commit reads the flag as well, belt and braces.
        self._opening_popup = True
        try:
            try:
                self.refresh()
            except Exception:                           # noqa: BLE001
                logging.exception("RS232 ESP: address list refresh failed")
            super().showPopup()
        finally:
            self._opening_popup = False
        self._arm_popup_view()

    def hidePopup(self):
        super().hidePopup()
        # A real pick emits `activated` right after this, in the same call
        # stack, and consumes the arm; anything still armed on the next
        # event-loop turn was never a pick.
        QTimer.singleShot(0, self._drop_arm)

    def _drop_arm(self):
        self._pick_armed = False

    def _arm_popup_view(self):
        """Put this combo's filter at the FRONT of the view's (and its
        viewport's) filters - installEventFilter moves an installed filter
        to the front - so the gesture is marked before the container's own
        filter turns it into an `activated`. Called every time the popup
        opens: see the class docstring."""
        view = self.view()
        if view is None:
            return
        view.installEventFilter(self)
        view.viewport().installEventFilter(self)

    def eventFilter(self, obj, event):
        view = self.view()
        if obj is view or (view is not None and obj is view.viewport()):
            etype = event.type()
            if etype in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
                if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    self._arm_pick()
            elif etype in (QEvent.Type.MouseButtonPress,
                           QEvent.Type.MouseButtonRelease,
                           QEvent.Type.MouseButtonDblClick):
                if event.button() != Qt.MouseButton.LeftButton:
                    return True             # see the class docstring
                if (etype == QEvent.Type.MouseButtonRelease
                        and view.indexAt(event.position().toPoint()).isValid()):
                    self._arm_pick()
        return super().eventFilter(obj, event)

    def _arm_pick(self):
        """Mark the gesture as a pick for the `activated` the container emits
        while handling this very event, and drop the mark on the next
        event-loop turn whatever happened: the container also IGNORES some
        releases (one too soon after the popup opened, with no mouse move -
        measured on Windows), and a mark it never consumed would turn the
        next echo into a pick."""
        self._pick_armed = True
        QTimer.singleShot(0, self._drop_arm)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        if event.reason() not in (Qt.FocusReason.PopupFocusReason,
                                  Qt.FocusReason.ActiveWindowFocusReason):
            self._maybe_commit()

    def wheelEvent(self, event):
        event.ignore()

    # ---- commits --------------------------------------------------------
    def _note_user_edit(self, _text):
        self._user_edited = True

    def _maybe_commit(self):
        """Return in the box, or the focus leaving it for another widget:
        a commit only when the user has typed since the last write, and
        never while the dropdown is opening or open."""
        if not self._user_edited or self._opening_popup:
            return
        view = self.view()
        if view is not None and view.isVisible():
            return                          # the popup took the focus
        self.commit_text(self._edit.text())

    def _on_activated(self, index):
        armed, self._pick_armed = self._pick_armed, False
        if not armed:
            return                          # an echo, not a pick
        self._commit(str(self.itemData(index) or ""))

    def commit_text(self, text):
        """A typed value: a row's own text means that row (the Automatic
        row included), an empty box means automatic, otherwise it must be
        an address the emulation accepts (espemu.is_station_ipv4) - or it
        is refused, the user told, and the saved value shown again."""
        text = str(text or "").strip()
        idx = self.findText(text) if text else -1
        if idx >= 0:
            value = self.itemData(idx)
        elif not text:
            value = ""
        elif espemu.is_station_ipv4(text):
            value = text
        else:
            self._user_edited = False
            self._refused(text)
            QTimer.singleShot(0, self._show_saved)
            return
        self._commit(str(value or ""))

    def _commit(self, value):
        """IDEMPOTENT: the same value arriving twice persists nothing."""
        self._user_edited = False
        if value != self._saved():
            self._persist(value)
        QTimer.singleShot(0, self._show_saved)      # see the class docstring

    def _show_saved(self):
        try:
            self.show_value(self._saved())
        except RuntimeError:
            pass                            # the widget went away first


def settings_grid_row(name):
    """The row of a named Settings entry IN THE LAYOUT THAT HOLDS IT: the
    main grid, or the grid of the group box the registrar files it under
    (settings_grid_group says which). A typo raises ValueError at build
    time — a misnamed row must fail loudly, not land at row 0."""
    try:
        return _SETTINGS_LAYOUT_ROW[name]
    except KeyError:
        raise ValueError(f"unknown Settings row {name!r}") from None


def settings_grid_group(name):
    """The group box key a named Settings row lives in, "" for the main
    grid (9.7.63). ValueError for an unknown name, like settings_grid_row."""
    try:
        return _SETTINGS_GROUP_OF[name]
    except KeyError:
        raise ValueError(f"unknown Settings row {name!r}") from None


def settings_group_anchor_row(group):
    """The MAIN-grid row a group box occupies (the row its first member
    would have had)."""
    return _SETTINGS_GROUP_ANCHOR[group]


def settings_group_members(group):
    """The member rows of a group box, in order."""
    for key, _title, members in SETTINGS_TAB_GROUPS:
        if key == group:
            return members
    raise ValueError(f"unknown Settings group {group!r}")


def _grid_row_widgets(grid, row):
    """Every widget placed on *row* of *grid*, reached through nested
    layouts (a packed row is a QHBoxLayout / QVBoxLayout of widgets) but
    never through a container WIDGET's children: hiding the container is
    enough, and its children keep their own visibility (the Flatpak box's
    rom-path row shows and hides itself)."""
    out = []

    def collect(item):
        w = item.widget()
        if w is not None:
            out.append(w)
            return
        lay = item.layout()
        if lay is not None:
            for j in range(lay.count()):
                collect(lay.itemAt(j))

    for i in range(grid.count()):
        if grid.getItemPosition(i)[0] == row:
            collect(grid.itemAt(i))
    return out


class SettingsModeSwitch(QAbstractButton):
    """The Basic / Advanced flip switch at the top right of the Settings
    tab (9.7.63): a checkable pill - OFF, knob left = Basic; ON, knob right
    = Advanced. A QAbstractButton, so a click, Space and the ``toggled``
    signal come for free and a test drives it with ``click()`` /
    ``setChecked()``; painted by hand because Qt has no switch control and
    a QCheckBox here would read as one more setting. Its colours are the
    app's own: the QSS border blue for off, the group-title cyan for on, a
    lavender knob, the magenta hover colour as the focus ring."""

    TRACK_W, TRACK_H = 44, 22

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setFixedSize(self.TRACK_W + 2, self.TRACK_H + 2)
        self.toggled.connect(lambda _on: self.update())

    def sizeHint(self):
        return QSize(self.TRACK_W + 2, self.TRACK_H + 2)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        on = self.isChecked()
        track = QColor("#3cd8e8") if on else QColor("#4a4a8a")
        knob = QColor("#e6e6fa")
        if not self.isEnabled():
            track.setAlpha(110)
            knob.setAlpha(140)
        radius = self.TRACK_H / 2.0
        rect = QRectF(1.0, 1.0, float(self.TRACK_W), float(self.TRACK_H))
        p.setPen(Qt.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(rect, radius, radius)
        d = self.TRACK_H - 6
        x = (1 + self.TRACK_W - 3 - d) if on else 4
        p.setBrush(knob)
        p.drawEllipse(QRectF(float(x), 4.0, float(d), float(d)))
        if self.hasFocus():
            p.setPen(QPen(QColor("#ff3cff"), 1))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(
                QRectF(0.5, 0.5, self.TRACK_W + 1.0, self.TRACK_H + 1.0),
                radius + 0.5, radius + 0.5)
        p.end()


class SearchPathsEditor(QWidget):
    """Settings (Advanced): the additional folders the emulator / hdfmonkey
    detection looks into (9.7.73) - a list, with Add folder / Remove folder /
    Move up / Move down beside it.

    The widget owns the whole behaviour so it can be driven with real
    clicks in a test; the pane hands in three callables:

    * ``on_changed(paths, removed)`` after every change the USER made -
      persist and detect again. *removed* is the folder just taken out, or
      None (an add or a move).
    * ``refused(text)`` when an add is turned down: the folder is not there,
      is in the list already, cannot be stored, or the list is full.
    * ``choose_folder()`` -> the folder to add or "" (the folder dialog).

    A folder is verified to exist when it is ADDED. One that goes away
    later stays in the list - its drive may simply not be plugged in today -
    drawn in the warning colour, and the detection reports it each time it
    runs. set_paths() (the cfg restore) never calls on_changed.
    """

    def __init__(self, parent=None, *, on_changed=None, refused=None,
                 choose_folder=None):
        super().__init__(parent)
        self._on_changed = on_changed
        self._refused = refused
        self._choose_folder = choose_folder
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.list = QListWidget(self)
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list.setMinimumHeight(64)
        self.list.setMaximumHeight(112)
        self.list.setToolTip(
            "Folders searched for CSpect, MAME and hdfmonkey in addition to\n"
            "the app's own folders and the system PATH - for when you cannot,\n"
            "or would rather not, add to PATH. They are tried in this order,\n"
            "BEFORE the system PATH; each folder is checked itself and one\n"
            "level down (its direct sub-folders).\n"
            f"At most {MAX_EMULATOR_SEARCH_PATHS} folders. A folder shown in the\n"
            "warning colour does not exist right now: it is skipped, and the\n"
            "detection says so.\n"
            f"Saved to hdfg.cfg ({SETTING_EMULATOR_SEARCH_PATHS}).")
        row.addWidget(self.list, 1)
        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        self.btn_add = QPushButton("Add folder…", self)
        self.btn_remove = QPushButton("Remove folder", self)
        self.btn_up = QPushButton("Move up", self)
        self.btn_down = QPushButton("Move down", self)
        self.btn_add.setToolTip(
            "Choose a folder to add to the list. It must exist.")
        self.btn_remove.setToolTip("Take the selected folder off the list.")
        self.btn_up.setToolTip("Search the selected folder earlier.")
        self.btn_down.setToolTip("Search the selected folder later.")
        for b in (self.btn_add, self.btn_remove, self.btn_up, self.btn_down):
            col.addWidget(b)
        col.addStretch(1)
        row.addLayout(col)
        self.btn_add.clicked.connect(self._add_clicked)
        self.btn_remove.clicked.connect(self.remove_current)
        self.btn_up.clicked.connect(lambda: self.move_current(-1))
        self.btn_down.clicked.connect(lambda: self.move_current(1))
        self.list.currentRowChanged.connect(lambda _r: self._sync_buttons())
        self._sync_buttons()

    # ---- reading and showing
    def paths(self):
        return [self.list.item(i).text() for i in range(self.list.count())]

    def set_paths(self, paths):
        """Show *paths* (the cfg restore): no on_changed, nothing persisted."""
        keep = self.list.currentRow()
        self.list.clear()
        for p in parse_search_paths(list(paths or [])):
            self.list.addItem(QListWidgetItem(p))
        self.refresh_validity()
        if self.list.count():
            self.list.setCurrentRow(min(max(keep, 0), self.list.count() - 1))
        self._sync_buttons()

    def refresh_validity(self):
        """Draw the folders that are not there in the warning colour."""
        bad = set(invalid_search_paths(self.paths()))
        for i in range(self.list.count()):
            it = self.list.item(i)
            if it.text() in bad:
                it.setForeground(QColor("#ffb300"))
                it.setToolTip("This folder does not exist right now - it is "
                              "skipped by the detection.")
            else:
                it.setData(Qt.ItemDataRole.ForegroundRole, None)
                it.setToolTip("")

    def _sync_buttons(self):
        row, n = self.list.currentRow(), self.list.count()
        self.btn_add.setEnabled(n < MAX_EMULATOR_SEARCH_PATHS)
        self.btn_remove.setEnabled(0 <= row < n)
        self.btn_up.setEnabled(0 < row < n)
        self.btn_down.setEnabled(0 <= row < n - 1)

    def _say(self, text):
        if self._refused is not None:
            try:
                self._refused(text)
            except Exception:
                logging.exception("search paths: the refusal hook failed")

    def _changed(self, removed=None):
        self.refresh_validity()
        self._sync_buttons()
        if self._on_changed is not None:
            try:
                self._on_changed(self.paths(), removed)
            except Exception:
                logging.exception("search paths: the change hook failed")

    # ---- the four verbs
    def _add_clicked(self):
        if self._choose_folder is None:
            return
        try:
            folder = self._choose_folder()
        except Exception:
            logging.exception("search paths: the folder dialog failed")
            return
        if folder:
            self.add_path(folder)

    def add_path(self, raw):
        """Add one folder. True when it went in; a refusal says why."""
        if self.list.count() >= MAX_EMULATOR_SEARCH_PATHS:
            self._say(ui_tr_now("The list holds {max} search paths at most.")
                      .format(max=MAX_EMULATOR_SEARCH_PATHS))
            return False
        shown = str(raw or "").strip()
        path = normalize_history_folder(shown)
        if not path:
            self._say(ui_tr_now("That folder cannot be stored in the settings "
                                "file: {path}").format(path=shown))
            return False
        try:
            there = os.path.isdir(path)
        except (OSError, ValueError):
            there = False
        if not there:
            self._say(ui_tr_now("That folder does not exist: {path}")
                      .format(path=path))
            return False
        if len(parse_search_paths(self.paths() + [path])) == self.list.count():
            self._say(ui_tr_now("That folder is already in the list: {path}")
                      .format(path=path))
            return False
        self.list.addItem(QListWidgetItem(path))
        self.list.setCurrentRow(self.list.count() - 1)
        self._changed()
        return True

    def remove_current(self):
        row = self.list.currentRow()
        if not 0 <= row < self.list.count():
            return
        gone = self.list.takeItem(row).text()
        if self.list.count():
            self.list.setCurrentRow(min(row, self.list.count() - 1))
        self._changed(removed=gone)

    def move_current(self, delta):
        row = self.list.currentRow()
        to = row + int(delta)
        if not (0 <= row < self.list.count() and 0 <= to < self.list.count()):
            return
        self.list.insertItem(to, self.list.takeItem(row))
        self.list.setCurrentRow(to)
        self._changed()


def build_settings_pane(
    host,
    *,
    configuration_dictionary,
    save_configuration_file,
    open_cspect_configuration_file,
    wid_inner,
    _zxnu_set_crash_log_enabled,
    _apply_autocomplete_setting,
):
    """Build the Settings tab (widgets + inline persistence handlers)."""
    # Create Settings Tab
    zxnextunite_Settings_tab = QWidget(wid_inner.tab)
    zxnextunite_Settings_tab.setAttribute(Qt.WA_TranslucentBackground)
    zxnextunite_Settings_tab.setAutoFillBackground(False)
    grid_tab_Settings = QGridLayout(zxnextunite_Settings_tab)

    # The group boxes (9.7.63): each takes ONE main-grid row (its anchor)
    # and carries its own grid - column 1 stretched so the fields fill the
    # box, as the main grid's fields fill the pane - under the title the
    # registrar gives it. Every placement in this builder goes through
    # _place(), which files a row into the right grid; the raw
    # grid_tab_Settings is never written to again below this point.
    _grids = {"": grid_tab_Settings}
    _group_boxes = {}
    for _gkey, _gtitle, _gmembers in SETTINGS_TAB_GROUPS:
        _gbox = QGroupBox(_gtitle)
        _ggrid = QGridLayout(_gbox)
        _ggrid.setColumnStretch(1, 1)
        _grids[_gkey] = _ggrid
        _group_boxes[_gkey] = _gbox
        grid_tab_Settings.addWidget(
            _gbox, settings_group_anchor_row(_gkey), 0, 1, 2)
    # The offscreen suite resolves a widget's position through these: a
    # widget placed on the raw grid under a grouped name would sit at a
    # small main-grid row and still "match" its in-group index.
    host._settings_grids = _grids
    host._settings_group_boxes = _group_boxes

    def _place(name, item, col=0, rowspan=1, colspan=1, align=None):
        """Put *item* - a widget or a layout - on the Settings row *name*:
        in the main grid, or inside the group box the registrar files the
        row under. THE one placement call of this builder."""
        grid = _grids[settings_grid_group(name)]
        row = settings_grid_row(name)
        add = grid.addLayout if isinstance(item, QLayout) else grid.addWidget
        if align is None:
            add(item, row, col, rowspan, colspan)
        else:
            add(item, row, col, rowspan, colspan, align)

    # ── ZX Next Unite self-update check (very top of the Settings pane) ──
    # Startup check of the app's own GitHub releases (mirrors the MAME /
    # CSpect update-check toggles below). Default on; persisted so a saved
    # "off" survives restarts. The check itself runs in
    # _check_zxnu_update_async (kicked from the startup sequence).
    def settings_zxnu_update_check_changed():
        on = host.settings_zxnu_update_check_checkbox.isChecked()
        configuration_dictionary[SETTING_ZXNU_UPDATE_CHECK] = (
            "true" if on else "false")
        save_configuration_file()

    host.settings_zxnu_update_check_checkbox = QCheckBox(
        "Check for ZX Next Unite updates at startup on Github")
    host.settings_zxnu_update_check_checkbox.setChecked(True)  # default on
    host.settings_zxnu_update_check_checkbox.setToolTip(
        "At startup, check the ZX Next Unite GitHub releases page for a\n"
        "newer version and offer to download it (Windows binary users) or\n"
        "advise a 'git pull' (running from source). The check and its\n"
        "outcome are logged in the SD Card Utility tab's log window, like\n"
        "the MAME and CSpect checks. On by default. Saved to the\n"
        "configuration file.")
    host.settings_zxnu_update_check_checkbox.stateChanged.connect(
        lambda _s: settings_zxnu_update_check_changed())
    _place("zxnu_update_check", host.settings_zxnu_update_check_checkbox, 0, 1, 2)

    # Offer to update an obsolete .sync5 / ZX Next Remote on connect (9.7.2):
    # the Remote Explorer reads this at ident time, so the toggle applies to
    # the very next connection without a restart. Default on.
    def settings_re_update_prompt_changed():
        on = host.settings_re_update_prompt_checkbox.isChecked()
        configuration_dictionary[SETTING_RE_UPDATE_PROMPT] = (
            "true" if on else "false")
        save_configuration_file()

    host.settings_re_update_prompt_checkbox = QCheckBox(
        "Offer to update an older .sync5 / ZX Next Remote when a Next connects")
    host.settings_re_update_prompt_checkbox.setChecked(True)  # default on
    host.settings_re_update_prompt_checkbox.setToolTip(
        "When a Next connects to the Remote Explorer running an older .sync5 dot\n"
        "or ZX Next Remote build than this PC holds, show a 10-second prompt\n"
        "offering to push the newer version right away.")
    host.settings_re_update_prompt_checkbox.stateChanged.connect(
        lambda _s: settings_re_update_prompt_changed())
    _place("re_update_prompt", host.settings_re_update_prompt_checkbox, 0, 1, 2)

    # -- .sync5 auto-deploy into a loaded disk image (9.7.8) ---------------
    # Emulator users: when an .img/.hdf is loaded on the SD Card tab and its
    # /dot has no .sync5 (or an older one than this build ships), offer to
    # download the dot and put it there — via Wizzy or a 15 s toast. Read
    # per image load (zxnu_sync5_img), so the toggle applies at once.
    def settings_sync5_img_autodeploy_changed():
        on = host.settings_sync5_img_autodeploy_checkbox.isChecked()
        configuration_dictionary[SETTING_SYNC5_IMG_AUTODEPLOY] = (
            "true" if on else "false")
        save_configuration_file()

    host.settings_sync5_img_autodeploy_checkbox = QCheckBox(
        "Auto update and deploy .sync5 command in an .img file")
    host.settings_sync5_img_autodeploy_checkbox.setChecked(True)  # default on
    host.settings_sync5_img_autodeploy_checkbox.setToolTip(
        "When a disk image is loaded on the SD Card tab and its /dot folder has no\n"
        ".sync5 command, or an older one than this ZX Next Unite ships, offer to\n"
        "download the latest build from GitHub and deploy it into /dot — the\n"
        "Next-side half of NextSync the emulated Next needs for the Remote Explorer.")
    host.settings_sync5_img_autodeploy_checkbox.stateChanged.connect(
        lambda _s: settings_sync5_img_autodeploy_changed())
    _place("sync5_img_autodeploy", host.settings_sync5_img_autodeploy_checkbox, 0, 1, 2)

    # -- ZX Next Remote: check itch.io for a newer build at startup --------
    # The CSpect row's twin (see settings_cspect_update_check_changed below),
    # sitting at the very top: this one watches the user's OWN itch.io
    # project, so it works for the unpublished draft too (creator-path
    # lookup, zxnu_itchio.list_installable_uploads).
    def settings_zxnextremote_update_check_changed():
        on = host.settings_zxnextremote_update_check_checkbox.isChecked()
        configuration_dictionary[SETTING_ZXNEXTREMOTE_UPDATE_CHECK] = (
            "true" if on else "false")
        save_configuration_file()

    host.settings_zxnextremote_update_check_checkbox = QCheckBox(
        "Check for ZXNextRemote update on itch.io on startup")
    _zxnr_upd_pref = configuration_dictionary.get(
        SETTING_ZXNEXTREMOTE_UPDATE_CHECK, "").strip().lower()
    host.settings_zxnextremote_update_check_checkbox.setChecked(
        _zxnr_upd_pref not in ("false", "0", "no"))  # default on
    host.settings_zxnextremote_update_check_checkbox.setToolTip(
        "When an itch.io API key is configured and ZX Next Remote was\n"
        "installed from itch.io, check at startup whether a newer build is\n"
        "available and, if so, offer to download it - you pick the version,\n"
        "and every version is kept in its own folder under downloads/itchio\n"
        "(ready to send to a Next over NextSync). On by default. Saved to\n"
        "the configuration file.")
    host.settings_zxnextremote_update_check_checkbox.stateChanged.connect(
        lambda _s: settings_zxnextremote_update_check_changed())
    _place("zxnextremote_update_check", host.settings_zxnextremote_update_check_checkbox, 0, 1, 2)

    # The project page itself, right under the GitHub row - the house link
    # idiom (rich-text label, opens in the browser).
    host.settings_zxnextremote_itch_link = QLabel(
        '<a href="https://jclauzel.itch.io/zxnextremote" '
        'style="color:#9cd2ff;">\U0001f310 ZX Next Remote on itch.io \u2197</a>')
    host.settings_zxnextremote_itch_link.setTextFormat(Qt.RichText)
    host.settings_zxnextremote_itch_link.setOpenExternalLinks(True)
    host.settings_zxnextremote_itch_link.setToolTip(
        "Open the ZX Next Remote itch.io page in your browser.")
    _place("zxnextremote_itch_link", host.settings_zxnextremote_itch_link, 0, 1, 2)

    # -- QLNextRemote (the QL port): the same itch.io check, OFF by default -
    # the QL seat's remote update reads the package from the same downloads
    # layout, so the check is the convenient way to land one; off by default
    # because the page may still be a draft and most users have no QL.
    def settings_qlnextremote_update_check_changed():
        on = host.settings_qlnextremote_update_check_checkbox.isChecked()
        configuration_dictionary[SETTING_QLNEXTREMOTE_UPDATE_CHECK] = (
            "true" if on else "false")
        save_configuration_file()

    host.settings_qlnextremote_update_check_checkbox = QCheckBox(
        "Check for QLNextRemote update on itch.io on startup")
    _qlnr_upd_pref = configuration_dictionary.get(
        SETTING_QLNEXTREMOTE_UPDATE_CHECK, "").strip().lower()
    host.settings_qlnextremote_update_check_checkbox.setChecked(
        _qlnr_upd_pref in ("true", "1", "yes"))  # default off
    host.settings_qlnextremote_update_check_checkbox.setToolTip(
        "When an itch.io API key is configured and a QLNextRemote package\n"
        "(the Sinclair QL port) was installed from itch.io, check at startup\n"
        "whether a newer package is available and offer to download it.\n"
        "Each version is kept in its own folder under downloads/itchio,\n"
        "ready to push to a seated QL from the Remote Explorer. A\n"
        "qlnextremote-X.Y.Z.zip dropped into the downloads folder is adopted\n"
        "too. Off by default. Saved to the configuration file.")
    host.settings_qlnextremote_update_check_checkbox.stateChanged.connect(
        lambda _s: settings_qlnextremote_update_check_changed())
    _place("qlnextremote_update_check", host.settings_qlnextremote_update_check_checkbox, 0, 1, 2)

    # ── Desktop theme (top of the Settings pane) ───────────────────────
    # Drives the SD Card explorer font colours. Automatic follows the OS
    # (high-contrast -> all black, dark -> orange/yellow, else -> light
    # blue); White/Dark/Black force a palette; Custom leaves the user's
    # picked colours alone. Picking any colour below switches to Custom.
    def _desktop_theme_variant():
        """Colour variant to apply: 'light', 'dark' or 'black' (or None for
        Custom, meaning 'leave the colours as they are')."""
        mode = getattr(host, "_desktop_theme_mode", DEFAULT_DESKTOP_THEME)
        if mode == DESKTOP_THEME_CUSTOM:
            return None
        if mode == DESKTOP_THEME_WHITE:
            return "light"
        if mode == DESKTOP_THEME_DARK:
            return "dark"
        if mode == DESKTOP_THEME_BLACK:
            return "black"
        # Automatic: accessibility high-contrast wins, then dark, else light.
        try:
            if detect_system_high_contrast():
                return "black"
        except Exception:
            pass
        try:
            if detect_system_dark_theme():
                return "dark"
        except Exception:
            pass
        return "light"
    host._desktop_theme_variant = _desktop_theme_variant

    # setting_key, colour attr, swatch-button attr, light hex, dark hex, black hex
    _theme_palette = (
        # The explorer/window GROUND. Light and dark share one value on
        # purpose: every item colour below is tuned for a dark ground, and the
        # Desktop Theme is documented as choosing FONT colours - so a light OS
        # theme no longer drags the panes to stock white under green file
        # names. High contrast is the exception: its fonts are all black
        # (HIGH_CONTRAST_COLOR), so the ground under them must be white.
        (SETTING_COLOR_BACKGROUND,   "img_color_background",   "settings_btn_color_background",   DEFAULT_COLOR_BACKGROUND,   DEFAULT_COLOR_BACKGROUND,   HIGH_CONTRAST_BACKGROUND),
        (SETTING_COLOR_UP_DIRECTORY, "img_color_up_directory", "settings_btn_color_up_directory", DEFAULT_COLOR_UP_DIRECTORY, DEFAULT_COLOR_UP_DIRECTORY, HIGH_CONTRAST_COLOR),
        (SETTING_COLOR_DIR_NAME,     "img_color_dir_name",     "settings_btn_color_dir_name",     DEFAULT_COLOR_DIR_NAME,     DARK_COLOR_DIR_NAME,        HIGH_CONTRAST_COLOR),
        (SETTING_COLOR_DIR_TYPE,     "img_color_dir_type",     "settings_btn_color_dir_type",     DEFAULT_COLOR_DIR_TYPE,     DARK_COLOR_DIR_TYPE,        HIGH_CONTRAST_COLOR),
        (SETTING_COLOR_FILE_NAME,    "img_color_file_name",    "settings_btn_color_file_name",    DEFAULT_COLOR_FILE_NAME,    DEFAULT_COLOR_FILE_NAME,    HIGH_CONTRAST_COLOR),
        (SETTING_COLOR_FILE_EXT,     "img_color_file_ext",     "settings_btn_color_file_ext",     DEFAULT_COLOR_FILE_EXT,     DEFAULT_COLOR_FILE_EXT,     HIGH_CONTRAST_COLOR),
        (SETTING_COLOR_FILE_SIZE,    "img_color_file_size",    "settings_btn_color_file_size",    DEFAULT_COLOR_FILE_SIZE,    DEFAULT_COLOR_FILE_SIZE,    HIGH_CONTRAST_COLOR),
        # General app-wide UI text. The panes are always dark, so light and
        # dark variants both use a light colour; high contrast uses white.
        (SETTING_COLOR_GENERAL_TEXT, "img_color_general_text", "settings_btn_color_general_text", DEFAULT_COLOR_GENERAL_TEXT, DEFAULT_COLOR_GENERAL_TEXT, HIGH_CONTRAST_TEXT_COLOR),
    )
    _theme_variant_col = {"light": 3, "dark": 4, "black": 5}

    def _apply_background_color(color=None):
        """Push the "Background" colour to the two surfaces that make up the
        app's ground: the window fill (BackgroundWidget, painted UNDER the
        cycling artwork) and the file-explorer viewports (the app-wide QSS).

        The viewports keep NEXT_VIEWS_BG_ALPHA of translucency, so the
        animated background still shows through them exactly as before -
        only the colour underneath is the user's now.
        """
        c = color if color is not None else getattr(host, "img_color_background", None)
        if c is None:
            return
        _bgw = getattr(host, "_bg_widget", None)
        if _bgw is not None:
            try:
                _bgw.set_bg_color(c)
            except RuntimeError:   # widget already torn down at shutdown
                pass
        _appinst = QApplication.instance()
        if _appinst is not None:
            _appinst.setStyleSheet(
                NEXT_CHROME_QSS + views_background_qss(qcolor_to_hex(c)))
    host._apply_background_color = _apply_background_color

    def _apply_desktop_theme_colors(persist=False):
        """Recompute the SD Card explorer font colours from the current
        Desktop Theme mode. White/Dark/Black/Automatic derive the palette;
        Custom keeps the user's colours (snapshotting them to the cfg when
        persist=True).

        The app-wide stylesheet is composed by _apply_background_color at the
        END of both paths, never at the top: the view ground is read from
        img_color_background, which the palette loop below has to have
        recomputed first (composing it first made a theme switch lag by one
        apply), and the Custom path returns before the tail hooks.
        """
        mode = getattr(host, "_desktop_theme_mode", DEFAULT_DESKTOP_THEME)
        if mode == DESKTOP_THEME_CUSTOM:
            if persist:
                for _entry in _theme_palette:
                    _c = getattr(host, _entry[1], None)
                    if _c is not None:
                        configuration_dictionary[_entry[0]] = qcolor_to_hex(_c)
            # The Custom path returns before the tail hooks below, so the
            # hand-picked ground has to be pushed here too.
            _apply_background_color()
            return
        variant = _desktop_theme_variant() or "light"
        _col = _theme_variant_col[variant]
        for _entry in _theme_palette:
            _k, _ca, _ba = _entry[0], _entry[1], _entry[2]
            _color = hex_to_qcolor(_entry[_col])
            setattr(host, _ca, _color)
            if persist:
                configuration_dictionary[_k] = qcolor_to_hex(_color)
            _btn = getattr(host, _ba, None)
            if _btn is not None:
                _btn.setStyleSheet(f"background-color: {qcolor_to_hex(_color)}; border: 1px solid #888;")
        _apply_background_color()
        if hasattr(host, "_image_recolor_all"):
            try:
                host._image_recolor_all()
            except Exception:
                pass
        # Mirror the theme's item colours into the Remote Explorer panes
        # (and repaint the Classic sync tree - see _re_apply_item_colors).
        if hasattr(host, "_re_apply_item_colors"):
            try:
                host._re_apply_item_colors()
            except Exception:
                pass
        # Re-apply the general UI text colour to the (always-dark) tab panes.
        if hasattr(host, "_refresh_tab_stylesheet"):
            try:
                host._refresh_tab_stylesheet()
            except Exception:
                pass
    host._apply_desktop_theme_colors = _apply_desktop_theme_colors

    def _select_desktop_theme_in_combo(mode):
        cb = getattr(host, "settings_desktop_theme_combo", None)
        if cb is None:
            return
        for _i in range(cb.count()):
            if cb.itemData(_i) == mode:
                cb.blockSignals(True)
                cb.setCurrentIndex(_i)
                cb.blockSignals(False)
                break
    host._select_desktop_theme_in_combo = _select_desktop_theme_in_combo

    def _settings_desktop_theme_changed():
        val = host.settings_desktop_theme_combo.currentData() or DEFAULT_DESKTOP_THEME
        host._desktop_theme_mode = val
        configuration_dictionary[SETTING_DESKTOP_THEME] = val
        _apply_desktop_theme_colors(persist=True)
        save_configuration_file()

    desktop_theme_lbl = QLabel("Desktop Theme:")
    desktop_theme_lbl.setToolTip(
        "Chooses the SD Card explorer font colours.\n"
        "  • Automatic (default): follow the operating system. If a\n"
        "    high-contrast/accessibility theme is on, all fonts turn black;\n"
        "    otherwise a dark desktop turns the Directory name orange and the\n"
        "    Directory type label yellow, and a light desktop keeps them blue.\n"
        "  • White mode: always use the light colours (Directory name and\n"
        "    Directory type label stay blue).\n"
        "  • Dark mode: Directory name orange, Directory type label yellow.\n"
        "  • High contrast (black): every font colour is black — for users\n"
        "    who are blind or have low vision.\n"
        "  • Custom: keep your hand-picked colours. Changing any colour\n"
        "    below switches to Custom automatically."
    )
    _place("desktop_theme", desktop_theme_lbl, 0)

    host.settings_desktop_theme_combo = QComboBox()
    host.settings_desktop_theme_combo.addItem("Automatic (default)",   DESKTOP_THEME_AUTOMATIC)
    host.settings_desktop_theme_combo.addItem("White mode",            DESKTOP_THEME_WHITE)
    host.settings_desktop_theme_combo.addItem("Dark mode",             DESKTOP_THEME_DARK)
    host.settings_desktop_theme_combo.addItem("High contrast (black)", DESKTOP_THEME_BLACK)
    host.settings_desktop_theme_combo.addItem("Custom",                DESKTOP_THEME_CUSTOM)
    host.settings_desktop_theme_combo.setCurrentIndex(0)  # default: automatic
    host.settings_desktop_theme_combo.setToolTip(desktop_theme_lbl.toolTip())
    host.settings_desktop_theme_combo.currentIndexChanged.connect(
        lambda _i: _settings_desktop_theme_changed()
    )
    _place("desktop_theme", host.settings_desktop_theme_combo, 1)

    # ── Application UI language (its own row, right under the self-update
    # toggle — columns 2+ sit outside the visible pane width, so the picker
    # must live in the 0/1 column band like every other setting) ──────────
    # Item text is the language's NATIVE name and the stored value rides
    # itemData — the i18n walk deliberately never touches combo items, so
    # this combo needs no translating and no text comparisons can break.
    def _settings_ui_language_changed():
        code = (host.settings_ui_language_combo.currentData()
                or DEFAULT_UI_LANGUAGE)
        configuration_dictionary[SETTING_UI_LANGUAGE] = code
        save_configuration_file()
        try:
            host._i18n_apply(code)      # live re-translate of the whole tree
        except Exception:
            logging.exception("UI language: retranslation failed")

    ui_language_lbl = QLabel("Application language:")
    ui_language_lbl.setToolTip(
        "Language of the application's buttons, labels and checkboxes.\n"
        "Applies immediately; texts written while the app runs (logs, dialogs)\n"
        "follow after a restart. Saved to the configuration file.")
    _place("ui_language", ui_language_lbl, 0)

    host.settings_ui_language_combo = QComboBox()
    for _lang_code, _lang_name in UI_LANGUAGES:
        host.settings_ui_language_combo.addItem(_lang_name, _lang_code)
    _saved_ui_lang = normalize_ui_language(
        configuration_dictionary.get(SETTING_UI_LANGUAGE, ""))
    _saved_ui_ix = host.settings_ui_language_combo.findData(_saved_ui_lang)
    if _saved_ui_ix > 0:
        host.settings_ui_language_combo.setCurrentIndex(_saved_ui_ix)
    host.settings_ui_language_combo.setToolTip(ui_language_lbl.toolTip())
    host.settings_ui_language_combo.currentIndexChanged.connect(
        lambda _i: _settings_ui_language_changed())
    _place("ui_language", host.settings_ui_language_combo, 1)

    def settings_warn_image_nearly_full_statechanged():
        configuration_dictionary[SETTING_WARN_IMAGE_NEARLY_FULL] = "true" if host.settings_warn_image_nearly_full_checkbox.isChecked() else "false"
        save_configuration_file()

    host.settings_warn_image_nearly_full_checkbox = QCheckBox("SD Card - Warn when an image is nearly full.")
    host.settings_warn_image_nearly_full_checkbox.setChecked(True)
    host.settings_warn_image_nearly_full_checkbox.setToolTip(
        "When enabled, a warning dialog is shown after loading or writing to an SD image\n"
        "if it has less than 10% free space remaining.\n"
        "Uncheck this option to suppress that warning."
    )
    host.settings_warn_image_nearly_full_checkbox.stateChanged.connect(settings_warn_image_nearly_full_statechanged)
    _place("warn_image_nearly_full", host.settings_warn_image_nearly_full_checkbox, 0, 1, 2)

    def settings_no_prompt_on_deletion_statechanged():
        configuration_dictionary[SETTING_NO_PROMPT_ON_DELETION] = "true" if host.settings_no_prompt_on_deletion_checkbox.isChecked() else "false"
        save_configuration_file()

    host.settings_no_prompt_on_deletion_checkbox = QCheckBox("Do not prompt for confirmation on deletion.")
    host.settings_no_prompt_on_deletion_checkbox.setChecked(False)
    host.settings_no_prompt_on_deletion_checkbox.setToolTip(
        "When enabled, deleting a file or folder in the SD card image explorer\n"
        "will proceed immediately without asking for confirmation.\n"
        "Leave unchecked to keep the confirmation prompt (recommended)."
    )
    host.settings_no_prompt_on_deletion_checkbox.stateChanged.connect(settings_no_prompt_on_deletion_statechanged)
    _place("no_prompt_on_deletion", host.settings_no_prompt_on_deletion_checkbox, 0, 1, 2)

    # ── Recycle Bin deletes (Send2Trash, optional) ─────────────────────
    # When on (the default), files/folders deleted in the LOCAL file
    # explorers (SD Card tab + NextSync classic tab) are sent to the
    # system Recycle Bin / Trash instead of being removed permanently.
    # Greyed out until the optional Send2Trash package is installed —
    # same gating pattern as the Flask HTTP-bridge toggle. Deletes
    # INSIDE the SD-card image are always permanent (a virtual FAT
    # filesystem has no bin), so this toggle does not affect them.
    def settings_delete_to_recycle_bin_statechanged():
        configuration_dictionary[SETTING_DELETE_TO_RECYCLE_BIN] = (
            "true" if host.settings_delete_to_recycle_bin_checkbox.isChecked()
            else "false")
        save_configuration_file()

    host.settings_delete_to_recycle_bin_checkbox = QCheckBox(
        "Send deleted files to the Recycle Bin (local file explorers).")
    host.settings_delete_to_recycle_bin_checkbox.setChecked(True)  # default on
    if send2trash_available():
        host.settings_delete_to_recycle_bin_checkbox.setToolTip(
            "When enabled, files and folders deleted in the LOCAL file\n"
            "explorers go to the system Recycle Bin / Trash and can be\n"
            "restored from there. When disabled they are deleted\n"
            "permanently, as before. Deletes inside the SD-card image are\n"
            "always permanent. Saved to the configuration file.")
    else:
        host.settings_delete_to_recycle_bin_checkbox.setChecked(False)
        host.settings_delete_to_recycle_bin_checkbox.setEnabled(False)
        host.settings_delete_to_recycle_bin_checkbox.setToolTip(
            "Requires the optional Send2Trash package.\n"
            + zxnu_optional_install_hint("Send2Trash")
            + "\nUntil it is installed, local deletes stay permanent.")
    host.settings_delete_to_recycle_bin_checkbox.stateChanged.connect(
        lambda _s: settings_delete_to_recycle_bin_statechanged())
    _place("delete_to_recycle_bin", host.settings_delete_to_recycle_bin_checkbox, 0, 1, 2)

    def settings_avail_check_statechanged():
        configuration_dictionary[SETTING_AVAIL_CHECK] = "true" if host.settings_avail_check_checkbox.isChecked() else "false"
        save_configuration_file()

    host.settings_avail_check_checkbox = QCheckBox("Perform pre-availability check on Downloads (ZXDB && zxArt).")
    host.settings_avail_check_checkbox.setChecked(True)
    host.settings_avail_check_checkbox.setToolTip(
        "When enabled, the Downloads dialog sends a HEAD request for each file\n"
        "to check whether it is reachable before allowing the download.\n"
        "Files that return HTTP 404 are marked with \u274c and their Download button\n"
        "is disabled. Leave unchecked to skip the check (faster dialog open)."
    )
    host.settings_avail_check_checkbox.stateChanged.connect(settings_avail_check_statechanged)
    _avail_check_visible = ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS or ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS
    host.settings_avail_check_checkbox.setVisible(_avail_check_visible)
    _place("avail_check", host.settings_avail_check_checkbox, 0, 1, 2)

    def settings_multi_search_statechanged():
        configuration_dictionary[SETTING_MULTI_SEARCH] = "true" if host.settings_multi_search_checkbox.isChecked() else "false"
        save_configuration_file()

    host.settings_multi_search_checkbox = QCheckBox("Enable multi API endpoints search (GetIt, ZXDB && zxArt search together).")
    host.settings_multi_search_checkbox.setChecked(True)
    host.settings_multi_search_checkbox.setToolTip(
        "When enabled, a search on any of GetIt, ZXDB or zxArt also runs the\n"
        "same query silently on the other two panes. The tab label is updated\n"
        "with the number of results found, e.g. ZXDB (5)."
    )
    host.settings_multi_search_checkbox.stateChanged.connect(settings_multi_search_statechanged)
    _place("multi_search", host.settings_multi_search_checkbox, 0, 1, 2)

    def settings_search_autocomplete_statechanged():
        enabled = host.settings_search_autocomplete_checkbox.isChecked()
        configuration_dictionary[SETTING_SEARCH_AUTOCOMPLETE] = "true" if enabled else "false"
        save_configuration_file()
        _apply_autocomplete_setting(enabled)

    host.settings_search_autocomplete_checkbox = QCheckBox("Enable search autocompletion.")
    host.settings_search_autocomplete_checkbox.setChecked(True)
    host.settings_search_autocomplete_checkbox.setToolTip(
        "When enabled, typing in any search box shows an autocomplete dropdown\n"
        "with matching titles fetched from the respective API.\n"
        "Uncheck to disable autocomplete suggestions on all search inputs."
    )
    host.settings_search_autocomplete_checkbox.stateChanged.connect(settings_search_autocomplete_statechanged)
    _place("search_autocomplete", host.settings_search_autocomplete_checkbox, 0, 1, 2)

    # ---- Gallery (picture view) settings ----
    def _settings_gallery_anim_changed():
        data = host.settings_gallery_anim_combo.currentData() or DEFAULT_GALLERY_ANIM_MODE
        host._gallery_anim_mode = data
        configuration_dictionary[SETTING_GALLERY_ANIM_MODE] = data
        save_configuration_file()

    gallery_anim_lbl = QLabel("Gallery animation:")
    gallery_anim_lbl.setToolTip(
        "Controls when multi-screenshot tiles cycle through their images\n"
        "in the GetIt / ZXDB / zxArt 'Gallery' (picture) view.\n"
        "  • On hover (default): cycles only while the mouse is over the tile.\n"
        "  • Timed: cycles continuously while the gallery is visible.\n"
        "  • None: never cycles between images (animated GIFs still play)."
    )
    _place("gallery_anim", gallery_anim_lbl, 0)

    host.settings_gallery_anim_combo = QComboBox()
    host.settings_gallery_anim_combo.addItem("On hover (default)", "hover")
    host.settings_gallery_anim_combo.addItem("Timed",              "timer")
    host.settings_gallery_anim_combo.addItem("None",               "none")
    host.settings_gallery_anim_combo.setToolTip(gallery_anim_lbl.toolTip())
    host.settings_gallery_anim_combo.currentIndexChanged.connect(
        lambda _i: _settings_gallery_anim_changed()
    )
    _place("gallery_anim", host.settings_gallery_anim_combo, 1)

    def _settings_gallery_rows_changed(val: int):
        val = max(GALLERY_MIN_ROWS, min(GALLERY_MAX_ROWS, int(val)))
        host._gallery_rows_per_page = val
        configuration_dictionary[SETTING_GALLERY_ROWS_PER_PAGE] = str(val)
        save_configuration_file()

    gallery_rows_lbl = QLabel("Gallery rows per page (min):")
    gallery_rows_lbl.setToolTip(
        "Number of thumbnail rows shown per gallery page.\n"
        f"Range {GALLERY_MIN_ROWS}–{GALLERY_MAX_ROWS}. Default {DEFAULT_GALLERY_ROWS_PER_PAGE}."
    )
    _place("gallery_rows", gallery_rows_lbl, 0)

    host.settings_gallery_rows_spin = QSpinBox()
    host.settings_gallery_rows_spin.setRange(GALLERY_MIN_ROWS, GALLERY_MAX_ROWS)
    host.settings_gallery_rows_spin.setValue(DEFAULT_GALLERY_ROWS_PER_PAGE)
    host.settings_gallery_rows_spin.setToolTip(gallery_rows_lbl.toolTip())
    host.settings_gallery_rows_spin.valueChanged.connect(_settings_gallery_rows_changed)
    _place("gallery_rows", host.settings_gallery_rows_spin, 1)

    def _make_color_button(setting_key, color_attr, label_text, tooltip_text, row_name,
                           switch_theme=True, on_change=None):
        """Create a label + color-swatch button on the named Settings row.

        switch_theme: hand-picking flips the Desktop Theme to Custom and
        re-tints the explorer/UI text mirrors — right for the theme-managed
        colors, wrong for theme-independent ones (retro log console).
        on_change: optional callback invoked with the picked QColor so the
        new color can be pushed to live widgets immediately."""
        lbl = QLabel(label_text)
        lbl.setToolTip(tooltip_text)
        _place(row_name, lbl, 0)

        btn = QPushButton()
        btn.setFixedSize(80, 22)
        btn.setToolTip(tooltip_text)

        def _update_swatch(color: QColor):
            setattr(host, color_attr, color)
            configuration_dictionary[setting_key] = qcolor_to_hex(color)
            btn.setStyleSheet(f"background-color: {qcolor_to_hex(color)}; border: 1px solid #888;")

        def _apply_color(color: QColor):
            _update_swatch(color)
            if switch_theme:
                # Hand-picking a colour switches the Desktop Theme to Custom so
                # Automatic/Dark no longer overrides the user's choice.
                host._desktop_theme_mode = DESKTOP_THEME_CUSTOM
                configuration_dictionary[SETTING_DESKTOP_THEME] = DESKTOP_THEME_CUSTOM
                if hasattr(host, "_select_desktop_theme_in_combo"):
                    host._select_desktop_theme_in_combo(DESKTOP_THEME_CUSTOM)
            save_configuration_file()
            if switch_theme:
                # Re-tint the rows already shown in the image explorer so the
                # change is visible immediately (no async re-listing needed).
                if hasattr(host, "_image_recolor_all"):
                    host._image_recolor_all()
                # Mirror the change into the NextSync Remote Explorer's panes
                # (and repaint the Classic sync tree - see
                # _re_apply_item_colors).
                if hasattr(host, "_re_apply_item_colors"):
                    host._re_apply_item_colors()
                # If the general UI text colour changed, re-apply it to the panes.
                if hasattr(host, "_refresh_tab_stylesheet"):
                    host._refresh_tab_stylesheet()
            if on_change is not None:
                on_change(color)

        def _on_click():
            current = getattr(host, color_attr)
            # Parent the picker to the main window (not the Settings tab) so the
            # tab widget's general-text stylesheet can't leak into a non-native
            # colour dialog on platforms that render it as a Qt widget.
            chosen = QColorDialog.getColor(current, host, f"Choose color — {label_text}")
            if chosen.isValid():
                _apply_color(chosen)

        btn.clicked.connect(_on_click)
        # initialise swatch to the current live color (no save — config not loaded yet)
        _update_swatch(getattr(host, color_attr))
        _place(row_name, btn, 1)
        return btn

    def _settings_gallery_cols_changed():
        val = host.settings_gallery_cols_combo.currentData() or DEFAULT_GALLERY_COLS
        host._gallery_cols = int(val)
        configuration_dictionary[SETTING_GALLERY_COLS] = str(val)
        save_configuration_file()

    gallery_cols_lbl = QLabel("Gallery items per row:")
    gallery_cols_lbl.setToolTip(
        "Number of thumbnail columns shown in the gallery grid.\n"
        "Default is 4. Choose 2 for larger tiles or 8 for more items per row."
    )
    _place("gallery_cols", gallery_cols_lbl, 0)

    host.settings_gallery_cols_combo = QComboBox()
    host.settings_gallery_cols_combo.addItem("2", 2)
    host.settings_gallery_cols_combo.addItem("4 (default)", 4)
    host.settings_gallery_cols_combo.addItem("8", 8)
    host.settings_gallery_cols_combo.setCurrentIndex(1)  # default: 4
    host.settings_gallery_cols_combo.setToolTip(gallery_cols_lbl.toolTip())
    host.settings_gallery_cols_combo.currentIndexChanged.connect(
        lambda _i: _settings_gallery_cols_changed()
    )
    _place("gallery_cols", host.settings_gallery_cols_combo, 1)

    def _settings_gallery_img_size_changed():
        val = host.settings_gallery_img_size_combo.currentData() or DEFAULT_GALLERY_IMG_SIZE
        host._gallery_img_size = val
        configuration_dictionary[SETTING_GALLERY_IMG_SIZE] = val
        save_configuration_file()

    gallery_img_size_lbl = QLabel("Gallery image size:")
    gallery_img_size_lbl.setToolTip(
        "Controls the height of gallery thumbnails.\n"
        "  • Small: half the medium height\n"
        "  • Medium (default): standard size\n"
        "  • Large: double the medium height"
    )
    _place("gallery_img_size", gallery_img_size_lbl, 0)

    host.settings_gallery_img_size_combo = QComboBox()
    host.settings_gallery_img_size_combo.addItem("Small",          "small")
    host.settings_gallery_img_size_combo.addItem("Medium (default)", "medium")
    host.settings_gallery_img_size_combo.addItem("Large",           "large")
    host.settings_gallery_img_size_combo.setCurrentIndex(1)  # default: medium
    host.settings_gallery_img_size_combo.setToolTip(gallery_img_size_lbl.toolTip())
    host.settings_gallery_img_size_combo.currentIndexChanged.connect(
        lambda _i: _settings_gallery_img_size_changed()
    )
    _place("gallery_img_size", host.settings_gallery_img_size_combo, 1)

    def _settings_gallery_slideshow_changed():
        val = host.settings_gallery_slideshow_combo.currentData()
        try:
            secs = int(val)
        except (TypeError, ValueError):
            secs = DEFAULT_GALLERY_SLIDESHOW_SECS
        host._gallery_slideshow_secs = secs
        set_gallery_slideshow_secs(secs)
        configuration_dictionary[SETTING_GALLERY_SLIDESHOW_SECS] = str(secs)
        # Apply immediately to the persistent detail-slideshow timers so a
        # change takes effect without reopening an item.
        for _tn in ("_zxdb_slideshow_timer", "_zxart_slideshow_timer"):
            _t = getattr(host, _tn, None)
            if _t is not None:
                _t.setInterval(gallery_slideshow_interval_ms())
        save_configuration_file()

    gallery_slideshow_lbl = QLabel("Gallery slideshow pause time:")
    gallery_slideshow_lbl.setToolTip(
        "How long each screenshot is shown before the auto-advancing gallery\n"
        "slideshow moves to the next image. Default is 5 seconds."
    )
    _place("gallery_slideshow", gallery_slideshow_lbl, 0)

    host.settings_gallery_slideshow_combo = QComboBox()
    for _secs in GALLERY_SLIDESHOW_SECS_CHOICES:
        _lbl = f"{_secs} seconds (default)" if _secs == DEFAULT_GALLERY_SLIDESHOW_SECS else f"{_secs} seconds"
        host.settings_gallery_slideshow_combo.addItem(_lbl, _secs)
    host.settings_gallery_slideshow_combo.setCurrentIndex(0)  # default: 5s
    host.settings_gallery_slideshow_combo.setToolTip(gallery_slideshow_lbl.toolTip())
    host.settings_gallery_slideshow_combo.currentIndexChanged.connect(
        lambda _i: _settings_gallery_slideshow_changed()
    )
    _place("gallery_slideshow", host.settings_gallery_slideshow_combo, 1)

    settings_section_lbl = QLabel("Local file explorers & App Text Colors:")
    settings_section_lbl.setToolTip(
        "Customize the foreground color of each item type shown in the SD card\n"
        "image explorer, plus the general app text color (labels, checkboxes,\n"
        "section headers) used across the app in Classic (non-pygame) mode.")
    _place("colors_section", settings_section_lbl, 0, 1, 2)

    # General (application) font size (9.7.2): the Qt font every label,
    # button, combo, tab and the explorers' default text inherit. A smaller
    # size is how the whole window fits a laptop screen. Widgets that pin
    # their own font - the Ctrl+wheel-zoomed trees, the retro consoles
    # (their own row below), pixel-sized stylesheets - keep it, by design.
    general_font_lbl = QLabel("General font size:")
    general_font_lbl.setToolTip(
        "Point size of the application font used by labels, buttons, combos,\n"
        "tabs and the explorers' default text. Smaller sizes help the whole\n"
        "window fit a small screen. Applies immediately; the retro log\n"
        "consoles keep their own size (see below).")
    _place("general_font", general_font_lbl, 0)

    _appinst = QApplication.instance()
    _default_pt = _appinst.font().pointSize() if _appinst is not None else 0
    if _default_pt <= 0:
        _default_pt = 10
    host._general_font_default_pt = _default_pt   # what zxnu_main resolved at startup
    host._general_font_size = 0                    # 0 = that default

    def _apply_general_font_size(pt):
        """Push *pt* (0 = the startup default) to the application font.

        QApplication.setFont after the widgets exist re-resolves every
        widget that has not set a font of its own, so the change is live;
        the window's minimum size follows on the next layout pass.
        """
        app = QApplication.instance()
        if app is None:
            return
        f = QFont(app.font())
        f.setPointSize(int(pt) if int(pt) > 0 else host._general_font_default_pt)
        app.setFont(f)
        # With an application stylesheet installed (NEXT_CHROME_QSS, from
        # startup) Qt does NOT re-resolve the fonts of widgets that already
        # exist on setFont alone - only widgets built afterwards came up in
        # the new size (review). Re-setting the sheet re-polishes every
        # widget, so the pick is live for the whole window.
        app.setStyleSheet(app.styleSheet())
    host._apply_general_font_size = _apply_general_font_size

    def _settings_general_font_changed():
        try:
            pt = int(host.settings_general_font_combo.currentData() or 0)
        except (TypeError, ValueError):
            pt = 0
        host._general_font_size = pt
        _apply_general_font_size(pt)
        configuration_dictionary[SETTING_GENERAL_FONT_SIZE] = str(pt) if pt else ""
        save_configuration_file()

    host.settings_general_font_combo = QComboBox()
    host.settings_general_font_combo.addItem(f"Default ({_default_pt})", 0)
    for _pt in GENERAL_FONT_SIZE_CHOICES:
        host.settings_general_font_combo.addItem(str(_pt), _pt)
    host.settings_general_font_combo.setToolTip(general_font_lbl.toolTip())
    host.settings_general_font_combo.currentIndexChanged.connect(
        lambda _i: _settings_general_font_changed())
    _place("general_font", host.settings_general_font_combo, 1)

    host.settings_btn_color_background = _make_color_button(
        SETTING_COLOR_BACKGROUND, "img_color_background",
        "  Background",
        "Background color behind the file explorers and the whole app window.",
        "color_background", on_change=_apply_background_color)

    host.settings_btn_color_up_directory = _make_color_button(
        SETTING_COLOR_UP_DIRECTORY, "img_color_up_directory",
        "  Up Directory item",
        "Color used for the '[Up Directory..]' navigation row in the image explorer.",
        "color_up_directory")
    host.settings_btn_color_dir_name = _make_color_button(
        SETTING_COLOR_DIR_NAME, "img_color_dir_name",
        "  Directory name",
        "Color used for directory name entries in the image explorer.",
        "color_dir_name")
    host.settings_btn_color_dir_type = _make_color_button(
        SETTING_COLOR_DIR_TYPE, "img_color_dir_type",
        "  Directory type label",
        "Color used for the 'DIR' type label column of directory entries.",
        "color_dir_type")
    host.settings_btn_color_file_name = _make_color_button(
        SETTING_COLOR_FILE_NAME, "img_color_file_name",
        "  File name",
        "Color used for file name entries in the image explorer.",
        "color_file_name")
    host.settings_btn_color_file_ext = _make_color_button(
        SETTING_COLOR_FILE_EXT, "img_color_file_ext",
        "  File extension",
        "Color used for the file extension column in the image explorer.",
        "color_file_ext")
    host.settings_btn_color_file_size = _make_color_button(
        SETTING_COLOR_FILE_SIZE, "img_color_file_size",
        "  File size",
        "Color used for the file size column in the image explorer.",
        "color_file_size")
    host.settings_btn_color_general_text = _make_color_button(
        SETTING_COLOR_GENERAL_TEXT, "img_color_general_text",
        "  General UI text",
        "Color for general app text (labels, checkboxes, section headers)\n"
        "in Classic (non-pygame) mode. The tab panes are always dark, so a\n"
        "light desktop/White theme would otherwise make this text black and\n"
        "unreadable. The White/Dark/Automatic/High-contrast themes set this\n"
        "automatically; picking a color here switches to the Custom theme.",
        "color_general_text")

    # ---- Retro log console text color (pygame log windows) ----
    def _apply_retro_log_color(color=None):
        """Push the retro-log text color to whichever retro 8-bit log
        widgets exist (SD Card / NextSync / Help consoles). Lazily-built
        ones pick it up from img_color_retro_log at construction."""
        c = color if color is not None else getattr(host, "img_color_retro_log", None)
        if c is None:
            return
        for _attr in ("_main_retro_log", "_nextsync_retro_log", "_help_retro_log"):
            _w = getattr(host, _attr, None)
            if _w is not None:
                try:
                    _w.set_text_color(qcolor_to_hex(c))
                except Exception:
                    pass
    host._apply_retro_log_color = _apply_retro_log_color

    host.settings_btn_color_retro_log = _make_color_button(
        SETTING_COLOR_RETRO_LOG, "img_color_retro_log",
        "  Retro logs console",
        "Font color for the retro 8-bit (pygame) log consoles on the\n"
        "SD Card, NextSync and Help tabs. Applies immediately. Default is\n"
        "the classic phosphor green. Independent of the Desktop Theme.",
        "color_retro_log", switch_theme=False, on_change=_apply_retro_log_color)

    # ---- Retro log font size (SD Card + NextSync pygame log windows) ----
    def _apply_retro_log_font_size(px):
        """Push the point size to whichever retro 8-bit log widgets exist."""
        for _attr in ("_main_retro_log", "_nextsync_retro_log",
                      "_help_retro_log"):
            _w = getattr(host, _attr, None)
            if _w is not None:
                try:
                    _w.set_font_size(px)
                except Exception:
                    pass
    host._apply_retro_log_font_size = _apply_retro_log_font_size

    def _settings_retro_log_font_changed():
        try:
            px = int(host.settings_retro_log_font_combo.currentData())
        except (TypeError, ValueError):
            px = DEFAULT_RETRO_LOG_FONT_SIZE
        host._retro_log_font_size = px
        _apply_retro_log_font_size(px)
        configuration_dictionary[SETTING_RETRO_LOG_FONT_SIZE] = str(px)
        save_configuration_file()

    retro_log_font_lbl = QLabel("Retro log font size:")
    retro_log_font_lbl.setToolTip(
        "Consolas text size for the retro 8-bit (pygame) log windows on the\n"
        "SD Card and NextSync tabs. Applies immediately. Default is 13."
    )
    _place("retro_log_font", retro_log_font_lbl, 0)

    host.settings_retro_log_font_combo = QComboBox()
    for _px in RETRO_LOG_FONT_SIZE_CHOICES:
        _lbl = f"{_px} (default)" if _px == DEFAULT_RETRO_LOG_FONT_SIZE else str(_px)
        host.settings_retro_log_font_combo.addItem(_lbl, _px)
    host._retro_log_font_size = DEFAULT_RETRO_LOG_FONT_SIZE
    _rlf_def_idx = host.settings_retro_log_font_combo.findData(DEFAULT_RETRO_LOG_FONT_SIZE)
    if _rlf_def_idx >= 0:
        host.settings_retro_log_font_combo.setCurrentIndex(_rlf_def_idx)
    host.settings_retro_log_font_combo.setToolTip(retro_log_font_lbl.toolTip())
    host.settings_retro_log_font_combo.currentIndexChanged.connect(
        lambda _i: _settings_retro_log_font_changed()
    )
    _place("retro_log_font", host.settings_retro_log_font_combo, 1)

    def _step_retro_log_font(delta):
        """Right-click "Increase/Decrease font size" on any retro console:
        step through the same choices as the combo above — whose change
        handler applies the size to every console AND persists it to the
        cfg, so the tweak is restored on the next startup."""
        combo = host.settings_retro_log_font_combo
        i = combo.currentIndex() + (1 if delta > 0 else -1)
        if 0 <= i < combo.count():
            combo.setCurrentIndex(i)
    host._step_retro_log_font = _step_retro_log_font

    # ---- "Reset theme": undo every hand-picked colour above ----
    def _reset_theme_colors():
        """Drop the user's colour picks and go back to the themed defaults.

        Picking any colour flips the Desktop Theme to Custom, and Custom is
        exactly the mode that FREEZES the palette - so the reset is: back to
        the default mode, then let _apply_desktop_theme_colors recompute the
        whole table from the OS variant and snapshot it to the cfg.

        The retro-log console colour is deliberately theme-INDEPENDENT (it is
        not in _theme_palette, and its picker passes switch_theme=False), so
        that one is reset by hand here or the button would leave it behind.
        """
        host._desktop_theme_mode = DEFAULT_DESKTOP_THEME
        configuration_dictionary[SETTING_DESKTOP_THEME] = DEFAULT_DESKTOP_THEME
        if hasattr(host, "_select_desktop_theme_in_combo"):
            host._select_desktop_theme_in_combo(DEFAULT_DESKTOP_THEME)
        _retro = hex_to_qcolor(DEFAULT_COLOR_RETRO_LOG)
        host.img_color_retro_log = _retro
        configuration_dictionary[SETTING_COLOR_RETRO_LOG] = DEFAULT_COLOR_RETRO_LOG
        _rbtn = getattr(host, "settings_btn_color_retro_log", None)
        if _rbtn is not None:
            _rbtn.setStyleSheet(
                f"background-color: {DEFAULT_COLOR_RETRO_LOG}; border: 1px solid #888;")
        _apply_retro_log_color(_retro)
        # persist=True snapshots the recomputed palette into the cfg; the
        # applier also repaints the swatches, both explorers and the ground.
        _apply_desktop_theme_colors(persist=True)
        save_configuration_file()
    host._reset_theme_colors = _reset_theme_colors

    host.settings_btn_reset_theme = QPushButton("Reset theme")
    host.settings_btn_reset_theme.setToolTip(
        "Discard the hand-picked colors above and restore the themed defaults.")
    host.settings_btn_reset_theme.clicked.connect(_reset_theme_colors)
    _place("reset_theme", host.settings_btn_reset_theme, 1, align=Qt.AlignLeft)

    # ---- Background image opacity ----
    bg_opacity_lbl = QLabel("Background image opacity (%):")
    bg_opacity_lbl.setToolTip(
        "Controls how visible the background image is behind the UI.\n"
        "0 = fully hidden, 100 = fully visible. Default is 5%."
    )
    _place("bg_opacity", bg_opacity_lbl, 0)

    bg_opacity_row = QWidget()
    bg_opacity_row_layout = QHBoxLayout(bg_opacity_row)
    bg_opacity_row_layout.setContentsMargins(0, 0, 0, 0)
    bg_opacity_row_layout.setSpacing(6)

    host.settings_bg_opacity_slider = QSlider(Qt.Horizontal)
    host.settings_bg_opacity_slider.setRange(0, 100)
    host.settings_bg_opacity_slider.setValue(BackgroundWidget.DEFAULT_OPACITY)
    host.settings_bg_opacity_slider.setTickInterval(10)
    host.settings_bg_opacity_slider.setTickPosition(QSlider.TicksBelow)
    host.settings_bg_opacity_slider.setToolTip(
        "Drag to set the background image opacity (0–100 %)."
    )

    host.settings_bg_opacity_spinbox = QSpinBox()
    host.settings_bg_opacity_spinbox.setRange(0, 100)
    host.settings_bg_opacity_spinbox.setValue(BackgroundWidget.DEFAULT_OPACITY)
    host.settings_bg_opacity_spinbox.setSuffix(" %")
    host.settings_bg_opacity_spinbox.setFixedWidth(60)
    host.settings_bg_opacity_spinbox.setToolTip(
        "Type a value 0–100 to set the background image opacity."
    )

    def _build_tab_stylesheet(alpha: int) -> str:
        """Return a QTabWidget stylesheet whose pane background uses the
        given alpha (0–255), allowing the BackgroundWidget behind it to
        show through at the configured opacity level.

        It also forces the general UI text colour on the free-standing
        "chrome" widgets (labels, checkboxes, radio buttons, group boxes)
        that paint directly onto the always-dark pane. Without this the
        text colour is inherited from the OS palette, so a light/White
        desktop theme renders it black-on-dark and unreadable (issue #118).
        Widgets that carry their own colour (e.g. the ``color: #888`` hint
        labels) keep it — a widget's own style sheet wins over this one —
        and controls with their own opaque background (combos, spin boxes,
        line edits) are intentionally left on the platform palette."""
        _gt = getattr(host, "img_color_general_text", None)
        _text_hex = qcolor_to_hex(_gt) if _gt is not None else DEFAULT_COLOR_GENERAL_TEXT
        return (
            f"QTabWidget::pane {{"
            f"  background: rgba(43,43,43,{alpha});"
            f"  border: 1px solid #555;"
            f"}}"
            f"QTabBar::tab {{"
            f"  background: rgba(43,43,43,200);"
            f"  padding: 4px 10px;"
            f"  border: 1px solid #555;"
            f"  border-bottom: none;"
            f"}}"
            f"QTabBar::tab:selected {{"
            f"  background: rgba(60,60,60,220);"
            f"  font-weight: bold;"
            f"}}"
            f"QTabBar::tab:hover {{"
            f"  background: rgba(70,70,70,220);"
            f"}}"
            f"QStackedWidget {{"
            f"  background: transparent;"
            f"}}"
            f"QScrollArea {{"
            f"  background: transparent;"
            f"  border: none;"
            f"}}"
            f"QScrollArea > QWidget > QWidget {{"
            f"  background: transparent;"
            f"}}"
            f"QLabel, QCheckBox, QRadioButton, QGroupBox, QGroupBox::title {{"
            f"  color: {_text_hex};"
            f"}}"
        )
    host._build_tab_stylesheet = _build_tab_stylesheet

    def _apply_tab_text_colors():
        """Paint every tab label with the current general UI text colour so
        the tab bar honours the Desktop Theme / 'General UI text' pick. The
        colour-cycling 'Unite!' tab is skipped — its own animation timer
        owns its colour. Tab text colours are set explicitly because the
        tab stylesheet deliberately omits a QTabBar::tab colour (so the
        Unite! cycling can take effect); a stylesheet colour would override
        setTabTextColor and freeze the animation."""
        try:
            _tab_bar = host._tab_widget.tabBar()
        except Exception:
            return
        _gt = getattr(host, "img_color_general_text", None)
        _color = _gt if _gt is not None else hex_to_qcolor(DEFAULT_COLOR_GENERAL_TEXT)
        for _i in range(host._tab_widget.count()):
            if "Unite!" not in host._tab_widget.tabText(_i):
                _tab_bar.setTabTextColor(_i, _color)
        # Also paint the Transfer tools sub-tabs (nextsync_mode_tabs) so
        # they honour the theme. Skip the "Remote Explorer" tab while its
        # colour animation is running - exactly as the Unite! main tab is
        # skipped above - so its cycling colour isn't overwritten. That tab
        # was index 0 until the SD Card Utility took the slot in 9.7.38.
        _mode_tabs = getattr(host, "nextsync_mode_tabs", None)
        if _mode_tabs is not None:
            _re_anim = getattr(host, "_re_tab_color_timer", None)
            _re_animating = bool(_re_anim is not None and _re_anim.isActive())
            for _i in range(_mode_tabs.count()):
                if _i == TRANSFER_SUBTAB_REMOTE and _re_animating:
                    continue
                _mode_tabs.setTabTextColor(_i, _color)
    host._apply_tab_text_colors = _apply_tab_text_colors

    def _refresh_tab_stylesheet():
        """Rebuild and re-apply the tab-widget stylesheet at the current
        background-opacity level, and re-tint the tab-bar labels. Used when
        the general UI text colour changes (Desktop Theme switch or the
        'General UI text' picker)."""
        try:
            _val = host.settings_bg_opacity_slider.value()
        except Exception:
            _val = BackgroundWidget.DEFAULT_OPACITY
        _pane_alpha = max(0, min(255, int(255 - (_val / 100.0) * 255)))
        host._tab_widget.setStyleSheet(_build_tab_stylesheet(_pane_alpha))
        _apply_tab_text_colors()
    host._refresh_tab_stylesheet = _refresh_tab_stylesheet
    # Apply default opacity stylesheet immediately (before config loads)
    _default_pane_alpha = max(0, min(255, int(255 - (BackgroundWidget.DEFAULT_OPACITY / 100.0) * 255)))
    host._tab_widget.setStyleSheet(_build_tab_stylesheet(_default_pane_alpha))

    def _apply_bg_opacity(value: int):
        host.settings_bg_opacity_slider.blockSignals(True)
        host.settings_bg_opacity_spinbox.blockSignals(True)
        host.settings_bg_opacity_slider.setValue(value)
        host.settings_bg_opacity_spinbox.setValue(value)
        host.settings_bg_opacity_slider.blockSignals(False)
        host.settings_bg_opacity_spinbox.blockSignals(False)
        host._bg_widget.set_bg_opacity(value)
        # Map 0-100 % opacity to 255-0 pane alpha (more opacity = more
        # background visible = less opaque pane)
        pane_alpha = max(0, min(255, int(255 - (value / 100.0) * 255)))
        host._tab_widget.setStyleSheet(_build_tab_stylesheet(pane_alpha))
        configuration_dictionary[SETTING_BG_OPACITY] = str(value)
        save_configuration_file()

    host.settings_bg_opacity_slider.valueChanged.connect(_apply_bg_opacity)
    host.settings_bg_opacity_spinbox.valueChanged.connect(_apply_bg_opacity)

    bg_opacity_row_layout.addWidget(host.settings_bg_opacity_slider, 1)
    bg_opacity_row_layout.addWidget(host.settings_bg_opacity_spinbox, 0)
    _place("bg_opacity", bg_opacity_row, 1)

    # ---- Background image selector ----
    bg_image_lbl = QLabel("Background image:")
    bg_image_lbl.setToolTip(
        "Choose a specific background image, or 'Random' to have one\n"
        "picked each time the app starts."
    )
    _place("bg_image", bg_image_lbl, 0)

    bg_image_row = QWidget()
    bg_image_row_layout = QHBoxLayout(bg_image_row)
    bg_image_row_layout.setContentsMargins(0, 0, 0, 0)
    bg_image_row_layout.setSpacing(8)

    host.settings_bg_image_combo = QComboBox()
    host.settings_bg_image_combo.setToolTip(
        "Select 'Random' for one background picked at each start,\n"
        "or pick a specific image to lock it."
    )
    # Populate: first entry = Random (empty data = random mode)
    host.settings_bg_image_combo.addItem("Random", "")
    _bg_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
    _bg_image_extensions = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp"}
    _bg_candidates = sorted(
        f for f in os.listdir(_bg_dir)
        if os.path.splitext(f)[1].lower() in _bg_image_extensions
    ) if os.path.isdir(_bg_dir) else []
    for _bg_fname in _bg_candidates:
        _bg_full = os.path.join(_bg_dir, _bg_fname)
        host.settings_bg_image_combo.addItem(os.path.splitext(_bg_fname)[0], _bg_full)
    # Add bundled Qt resource images (embedded via rc_backgrounds)
    from PySide6.QtCore import QDir as _QDir_bg
    for _rc_name in _QDir_bg(":/").entryList():
        if os.path.splitext(_rc_name)[1].lower() in _bg_image_extensions:
            _rc_path = ":/" + _rc_name
            _rc_label = os.path.splitext(_rc_name)[0] + " (built-in)"
            host.settings_bg_image_combo.addItem(_rc_label, _rc_path)

    bg_image_row_layout.addWidget(host.settings_bg_image_combo, 1)

    # Small QLabel used as a thumbnail preview of the selected image
    host.settings_bg_image_preview = QLabel()
    host.settings_bg_image_preview.setFixedSize(160, 90)
    host.settings_bg_image_preview.setAlignment(Qt.AlignCenter)
    host.settings_bg_image_preview.setStyleSheet(
        "border: 1px solid #666; background: #222;"
    )
    host.settings_bg_image_preview.setToolTip("Preview of the selected background image.")
    bg_image_row_layout.addWidget(host.settings_bg_image_preview, 0)

    _place("bg_image", bg_image_row, 1)

    def _update_bg_image_preview(path: str):
        """Refresh the thumbnail label for the given absolute image path."""
        if path:
            px = QPixmap(path)
            if not px.isNull():
                host.settings_bg_image_preview.setPixmap(
                    px.scaled(160, 90, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                )
                return
        host.settings_bg_image_preview.clear()

    def _retranslate_bg_image_preview():
        # Nothing to re-write since 9.7.73: the preview is always a picture
        # (it said "(cycling)" while Random moved through the images). Kept
        # because _i18n_apply calls it by name.
        return
    host._retranslate_bg_image_preview = _retranslate_bg_image_preview

    def _on_bg_image_combo_changed(index: int):
        path = host.settings_bg_image_combo.itemData(index) or ""
        host._bg_widget.set_bg_image(path)
        # Random: the preview shows the image picked for this run.
        _update_bg_image_preview(path or host._bg_widget.random_bg_path())
        configuration_dictionary[SETTING_BG_IMAGE] = path if path.startswith(":/") else (os.path.basename(path) if path else "")
        save_configuration_file()

    host.settings_bg_image_combo.currentIndexChanged.connect(_on_bg_image_combo_changed)

    # The preview starts on the current (Random) state: the image picked for
    # this run. load_configuration_file replaces it when a fixed one is saved.
    _update_bg_image_preview(host._bg_widget.random_bg_path())

    # ── Crash log toggle (bottom of Settings list) ──────────────────
    def settings_crash_log_enabled_statechanged():
        enabled = host.settings_crash_log_enabled_checkbox.isChecked()
        configuration_dictionary[SETTING_CRASH_LOG_ENABLED] = "true" if enabled else "false"
        save_configuration_file()
        try:
            _zxnu_set_crash_log_enabled(enabled)
        except Exception:
            pass

    host.settings_crash_log_enabled_checkbox = QCheckBox("Enable crash log file generation")
    host.settings_crash_log_enabled_checkbox.setChecked(False)
    host.settings_crash_log_enabled_checkbox.setToolTip(
        "The app ALWAYS writes a rotating diagnostic log to 'zx-next-unite.log'\n"
        "next to the executable (or in %TEMP% if that folder is read-only),\n"
        "capturing warnings, errors and unhandled exceptions — this is the first\n"
        "place to look when something 'silently doesn't work'.\n\n"
        "This checkbox additionally enables the low-level CRASH log\n"
        "('zx-next-unite-crash.log'): native (C-level) crashes via faulthandler,\n"
        "for diagnosing hard crashes of the windowed (.exe) build. Off by default;\n"
        "the always-on diagnostic log above is unaffected by this toggle."
    )
    host.settings_crash_log_enabled_checkbox.stateChanged.connect(
        settings_crash_log_enabled_statechanged)
    _place("crash_log", host.settings_crash_log_enabled_checkbox, 0, 1, 2)

    def settings_disable_no_emulator_toast_statechanged():
        configuration_dictionary[SETTING_DISABLE_NO_EMULATOR_TOAST] = "true" if host.settings_disable_no_emulator_toast_checkbox.isChecked() else "false"
        save_configuration_file()

    host.settings_disable_no_emulator_toast_checkbox = QCheckBox("Disable 'No emulators detected' message at startup")
    host.settings_disable_no_emulator_toast_checkbox.setChecked(False)
    host.settings_disable_no_emulator_toast_checkbox.setToolTip(
        "When enabled, the yellow advisory toast shown at startup when\n"
        "neither CSpect nor Mame are found on PATH is suppressed.\n"
        "Check this if you do not use any emulator and do not want the reminder."
    )
    host.settings_disable_no_emulator_toast_checkbox.stateChanged.connect(settings_disable_no_emulator_toast_statechanged)
    _place("no_emulator_toast", host.settings_disable_no_emulator_toast_checkbox, 0, 1, 2)

    # ── Additional search paths for the emulators and hdfmonkey (9.7.73) ──
    # Advanced mode only (the name is not in SETTINGS_BASIC_ROWS). The list
    # is the detection's own module state (zxnu_config.extra_search_paths);
    # this row edits it, persists it and has the detection run again.
    def _search_paths_changed(paths, removed):
        configuration_dictionary[SETTING_EMULATOR_SEARCH_PATHS] = format_search_paths(paths)
        set_extra_search_paths(paths)
        save_configuration_file()
        # Defined later in MainWindow.__init__ than this pane is built, so
        # it is looked up when a change happens.
        redetect = getattr(host, "_search_paths_redetect", None)
        if redetect is not None:
            try:
                redetect(removed)
            except Exception:
                logging.exception("search paths: the re-detection failed")

    def _search_paths_refused(text):
        host._show_toast("Search path not added", text, variant="yellow",
                         duration_ms=8000)

    def _search_paths_choose():
        return QFileDialog.getExistingDirectory(
            host, ui_tr_now("Choose a folder to search for emulators and hdfmonkey"),
            "", QFileDialog.Option.ShowDirsOnly)

    search_paths_lbl = QLabel("Additional search paths for emulators and hdfmonkey:")
    search_paths_lbl.setAlignment(Qt.AlignLeft | Qt.AlignTop)
    host.settings_search_paths_editor = SearchPathsEditor(
        on_changed=_search_paths_changed, refused=_search_paths_refused,
        choose_folder=_search_paths_choose)
    search_paths_lbl.setToolTip(host.settings_search_paths_editor.list.toolTip())
    host.settings_search_paths_editor.set_paths(extra_search_paths())
    # the cfg restore (zxnu_config_io) shows the saved list through this
    host._search_paths_show = host.settings_search_paths_editor.set_paths
    _place("emulator_search_paths", search_paths_lbl, 0)
    _place("emulator_search_paths", host.settings_search_paths_editor, 1)

    # ── NextSync HTTP bridge toggle + port ──────────────────────────
    def _http_port_widgets_set_enabled(on):
        # The port and connection-limit boxes are only editable while
        # the bridge itself is enabled (and Flask is present at all).
        on = bool(on) and flask_available()
        host.settings_http_port_label.setEnabled(on)
        host.settings_http_port_spinbox.setEnabled(on)
        host.settings_http_conn_label.setEnabled(on)
        host.settings_http_conn_spinbox.setEnabled(on)
        # Bearer-token widgets: the "Require bearer token" checkbox follows
        # the bridge; the token field + Generate button also need the token
        # toggle itself to be on. (hasattr guards the first call, which can
        # precede the token widgets' construction below.)
        if hasattr(host, "settings_http_verbose_checkbox"):
            host.settings_http_verbose_checkbox.setEnabled(on)
        if hasattr(host, "settings_http_token_checkbox"):
            host.settings_http_token_checkbox.setEnabled(on)
            token_on = on and host.settings_http_token_checkbox.isChecked()
            host.settings_http_token_edit.setEnabled(token_on)
            host.settings_http_token_generate_btn.setEnabled(token_on)

    def settings_http_bridge_statechanged():
        enabled = host.settings_http_bridge_checkbox.isChecked()
        configuration_dictionary[SETTING_NEXTSYNC_HTTP_BRIDGE] = "true" if enabled else "false"
        save_configuration_file()
        _http_port_widgets_set_enabled(enabled)
        if enabled:
            host._nextsync_http_bridge_start()
        else:
            host._nextsync_http_bridge_stop()

    host.settings_http_bridge_checkbox = QCheckBox(
        "Enable NextSync HTTP bridge (web server for the Next's .http command)")
    host.settings_http_bridge_checkbox.setChecked(False)
    if flask_available():
        host.settings_http_bridge_checkbox.setToolTip(
            "Starts a small self-hosted web server (Flask, port 80 by default —\n"
            "change it with the port box on the right) that republishes\n"
            "the Remote Explorer's '.sync5' session as HTTP routes:\n"
            "/status /sessions /drives /free /ls /get /put /mkdir /rmdir /rmtree\n"
            "/rm /ren /rcpy /rfsize /sum /crc /forceexit. A Next running the built-in .http\n"
            "command (HTTP only, no TLS) — or curl, or a browser — can then\n"
            "drive the file system of the Next connected in -listen mode.\n"
            "The server starts automatically with the app while this is enabled\n"
            "(off by default)."
        )
    else:
        # Flask is optional: without it the toggle is greyed out instead
        # of failing later, and the tooltip says how to enable it.
        host.settings_http_bridge_checkbox.setEnabled(False)
        host.settings_http_bridge_checkbox.setToolTip(
            "The NextSync HTTP bridge needs the optional 'flask' Python\n"
            "package, which is not installed.\n"
            + zxnu_optional_install_hint("flask")
        )
    host.settings_http_bridge_checkbox.stateChanged.connect(
        settings_http_bridge_statechanged)

    host.settings_http_port_label = QLabel("Port:")
    host.settings_http_port_spinbox = QSpinBox()
    host.settings_http_port_spinbox.setRange(1, 65535)
    host.settings_http_port_spinbox.setValue(80)
    # No fixed pixel width: the spinbox sizes itself to its widest value
    # ("65535"), which keeps the digits readable at any font size / DPI
    # scaling (a hard-coded width truncated them on scaled displays).
    _http_port_tip = (
        "TCP port the HTTP bridge listens on (default 80, what the Next's\n"
        ".http dot command talks to by default). Saved to hdfg.cfg\n"
        f"({SETTING_NEXTSYNC_HTTP_PORT}) and used every time the bridge\n"
        "starts; a bridge already running is restarted on the new port a\n"
        "moment after you stop typing.")
    host.settings_http_port_label.setToolTip(_http_port_tip)
    host.settings_http_port_spinbox.setToolTip(_http_port_tip)
    host.settings_http_port_label.setEnabled(False)
    host.settings_http_port_spinbox.setEnabled(False)

    # Debounce the restart of a running bridge: typing "8080" fires
    # valueChanged four times, but the server should bounce only once,
    # on the final value.
    host._http_port_restart_timer = QTimer(host)
    host._http_port_restart_timer.setSingleShot(True)
    host._http_port_restart_timer.setInterval(1500)

    def _http_bridge_apply_new_port():
        if host.settings_http_bridge_checkbox.isChecked() and \
                host._re_bridge is not None and host._re_bridge.running:
            host._nextsync_http_bridge_stop()
            host._nextsync_http_bridge_start()
    host._http_port_restart_timer.timeout.connect(_http_bridge_apply_new_port)

    def settings_http_port_changed(port):
        configuration_dictionary[SETTING_NEXTSYNC_HTTP_PORT] = str(port)
        save_configuration_file()
        host._http_port_restart_timer.start()
    host.settings_http_port_spinbox.valueChanged.connect(
        settings_http_port_changed)

    host.settings_http_conn_label = QLabel("Max connections:")
    host.settings_http_conn_spinbox = QSpinBox()
    host.settings_http_conn_spinbox.setRange(1, 32)
    host.settings_http_conn_spinbox.setValue(1)
    # Sized to content for the same font-size/DPI reason as the port box.
    _http_conn_tip = (
        "Maximum number of HTTP requests the bridge serves concurrently\n"
        "(default 1). The recommended value is 1 to avoid concurrent\n"
        "access: the '.sync5' session behind the bridge runs one\n"
        "command at a time anyway, so extra requests are held until a\n"
        "slot frees rather than rejected. Saved to hdfg.cfg\n"
        f"({SETTING_NEXTSYNC_HTTP_CONNECTION_LIMIT}); a bridge already\n"
        "running is restarted on the new value a moment after you stop\n"
        "typing.")
    host.settings_http_conn_label.setToolTip(_http_conn_tip)
    host.settings_http_conn_spinbox.setToolTip(_http_conn_tip)
    host.settings_http_conn_label.setEnabled(False)
    host.settings_http_conn_spinbox.setEnabled(False)

    def settings_http_conn_changed(limit):
        configuration_dictionary[SETTING_NEXTSYNC_HTTP_CONNECTION_LIMIT] = str(limit)
        save_configuration_file()
        host._http_port_restart_timer.start()
    host.settings_http_conn_spinbox.valueChanged.connect(
        settings_http_conn_changed)

    _http_bridge_row = QHBoxLayout()
    _http_bridge_row.addWidget(host.settings_http_bridge_checkbox)
    _http_bridge_row.addSpacing(12)
    _http_bridge_row.addWidget(host.settings_http_port_label)
    _http_bridge_row.addWidget(host.settings_http_port_spinbox)
    _http_bridge_row.addSpacing(12)
    _http_bridge_row.addWidget(host.settings_http_conn_label)
    _http_bridge_row.addWidget(host.settings_http_conn_spinbox)
    _http_bridge_row.addStretch(1)

    # ── Bearer-token protection (second row, under the bridge toggle) ──
    def _http_bridge_restart_if_running():
        # Apply a token change immediately by bouncing a running bridge
        # (the token is read from the config dict at start()).
        if host.settings_http_bridge_checkbox.isChecked() and \
                host._re_bridge is not None and host._re_bridge.running:
            host._nextsync_http_bridge_stop()
            host._nextsync_http_bridge_start()

    def settings_http_token_statechanged():
        enabled = host.settings_http_token_checkbox.isChecked()
        configuration_dictionary[SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED] = \
            "true" if enabled else "false"
        # First time the protection is switched on with no token yet: mint
        # one, persist it and show it so the user can copy it.
        if enabled and not (configuration_dictionary.get(
                SETTING_NEXTSYNC_HTTP_TOKEN) or "").strip():
            tok = generate_bridge_token()
            configuration_dictionary[SETTING_NEXTSYNC_HTTP_TOKEN] = tok
            host.settings_http_token_edit.setText(tok)
        save_configuration_file()
        _http_port_widgets_set_enabled(
            host.settings_http_bridge_checkbox.isChecked())
        _http_bridge_restart_if_running()

    def settings_http_token_edited():
        configuration_dictionary[SETTING_NEXTSYNC_HTTP_TOKEN] = \
            host.settings_http_token_edit.text().strip()
        save_configuration_file()
        _http_bridge_restart_if_running()

    def _http_token_generate():
        tok = generate_bridge_token()
        host.settings_http_token_edit.setText(tok)
        configuration_dictionary[SETTING_NEXTSYNC_HTTP_TOKEN] = tok
        save_configuration_file()
        _http_bridge_restart_if_running()

    host.settings_http_token_checkbox = QCheckBox("Require bearer token")
    host.settings_http_token_checkbox.setChecked(False)
    host.settings_http_token_checkbox.setEnabled(False)
    _http_token_tip = (
        "When on, the web server answers a request only if it carries the\n"
        f"{NEXTSYNC_BRIDGE_TOKEN_HEADER} header equal to the token on the\n"
        "right; every other request gets HTTP 401. A 64-character random\n"
        "token is generated the first time you enable this; edit it or press\n"
        "Generate for a new one. Saved to hdfg.cfg\n"
        f"({SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED} / "
        f"{SETTING_NEXTSYNC_HTTP_TOKEN}) and reapplied on the next request\n"
        "(a running bridge is bounced when you change it). Off by default.")
    host.settings_http_token_checkbox.setToolTip(_http_token_tip)
    host.settings_http_token_checkbox.stateChanged.connect(
        lambda _s: settings_http_token_statechanged())

    host.settings_http_token_edit = QLineEdit()
    host.settings_http_token_edit.setPlaceholderText(
        "bearer token (generated when you enable the checkbox)")
    host.settings_http_token_edit.setToolTip(
        "The shared secret callers must send in the "
        f"{NEXTSYNC_BRIDGE_TOKEN_HEADER} header.\n"
        "Copy it to your .http caller / script, or type your own value.")
    host.settings_http_token_edit.setEnabled(False)
    host.settings_http_token_edit.editingFinished.connect(
        settings_http_token_edited)

    host.settings_http_token_generate_btn = QPushButton("Generate")
    host.settings_http_token_generate_btn.setToolTip(
        "Generate a new random 64-character bearer token")
    host.settings_http_token_generate_btn.setEnabled(False)
    host.settings_http_token_generate_btn.clicked.connect(
        lambda: _http_token_generate())

    def settings_http_verbose_statechanged():
        configuration_dictionary[SETTING_NEXTSYNC_HTTP_VERBOSE] = (
            "true" if host.settings_http_verbose_checkbox.isChecked() else "false")
        save_configuration_file()
        _http_bridge_restart_if_running()

    host.settings_http_verbose_checkbox = QCheckBox("Trace bridge requests")
    host.settings_http_verbose_checkbox.setChecked(False)
    host.settings_http_verbose_checkbox.setEnabled(False)
    host.settings_http_verbose_checkbox.setToolTip(
        "Log every HTTP request and its answer to the NextSync console:\n"
        "  HTTP -> [1] GET /get?path=/games/a.tap\n"
        "  HTTP <- [1] 200 GET /get (12,345 bytes, 4.2s)\n"
        "The number in brackets is how many requests are in flight. This is\n"
        "the nextsync5.py -v view, and what to turn on when a transfer seems\n"
        "to hang: it shows whether the bridge answered or is still working.\n"
        "A request that outlives 15s is announced even with this OFF\n"
        "(\"HTTP .. still waiting\"), so a wedge is visible either way.\n"
        f"Saved to hdfg.cfg ({SETTING_NEXTSYNC_HTTP_VERBOSE}); a running\n"
        "bridge is bounced when you change it. Off by default (it is chatty).")
    host.settings_http_verbose_checkbox.stateChanged.connect(
        lambda _s: settings_http_verbose_statechanged())

    _http_token_row = QHBoxLayout()
    _http_token_row.addWidget(host.settings_http_token_checkbox)
    _http_token_row.addSpacing(8)
    _http_token_row.addWidget(host.settings_http_token_edit, 1)
    _http_token_row.addWidget(host.settings_http_token_generate_btn)

    # Three registrar rows (one packed row until 9.7.63): the token row is
    # Advanced only, the master row and the trace switch stay Basic.
    _place("http_bridge", _http_bridge_row, 0, 1, 2)
    _place("http_bridge_token", _http_token_row, 0, 1, 2)
    _http_verbose_row = QHBoxLayout()
    _http_verbose_row.addWidget(host.settings_http_verbose_checkbox)
    _http_verbose_row.addStretch(1)
    _place("http_bridge_trace", _http_verbose_row, 0, 1, 2)
    host._http_port_widgets_set_enabled = _http_port_widgets_set_enabled

    # ── MCP server (9.7.57) ── the Model Context Protocol endpoint an AI
    # agent (Claude Code, Claude Desktop, ...) drives the app through
    # (zxnu_mcp / zxnu_mcp_ops). Modelled on the HTTP bridge rows above: an
    # enable checkbox that starts/stops the server LIVE and persists, a port
    # box (a running server is bounced onto the new port a moment after you
    # stop typing), the optional bearer token, and - new here - a selectable
    # hint line carrying the one-line client setup for the current settings,
    # rewritten by _mcp_refresh_hint whenever the server, port or token
    # changes and by _mcp_retranslate on a language switch (the template is
    # catalogued; the command inside it is never translated).
    def _mcp_widgets_set_enabled(on):
        on = bool(on)
        host.settings_mcp_port_label.setEnabled(on)
        host.settings_mcp_port_spinbox.setEnabled(on)
        if hasattr(host, "settings_mcp_token_checkbox"):
            host.settings_mcp_token_checkbox.setEnabled(on)
            token_on = on and host.settings_mcp_token_checkbox.isChecked()
            host.settings_mcp_token_edit.setEnabled(token_on)
            host.settings_mcp_token_generate_btn.setEnabled(token_on)
        if hasattr(host, "settings_mcp_hint_label"):
            host.settings_mcp_hint_label.setEnabled(on)

    def settings_mcp_statechanged():
        enabled = host.settings_mcp_checkbox.isChecked()
        configuration_dictionary[SETTING_MCP_SERVER] = "true" if enabled else "false"
        save_configuration_file()
        _mcp_widgets_set_enabled(enabled)
        if enabled:
            host._mcp_server_start()
        else:
            host._mcp_server_stop()

    host.settings_mcp_checkbox = QCheckBox(
        "Enable MCP server (lets an AI agent such as Claude Code drive ZX Next Unite)")
    host.settings_mcp_checkbox.setChecked(False)
    host.settings_mcp_checkbox.setToolTip(
        "Starts a Model Context Protocol server on this PC only (127.0.0.1,\n"
        f"port {MCP_DEFAULT_PORT} by default - change it in the box on the right).\n"
        "An AI agent connected to it gets tools for what the app does: load or\n"
        "download a disk image, put files into it, start MAME or CSpect on it,\n"
        "start the RS232 ESP emulation, start the NextSync listener, list the\n"
        "Nexts seated on it, push a build to one and run it, read the consoles.\n"
        "Every tool is the same operation the buttons perform, so an agent can\n"
        "do what you can and nothing more. Claude Code: run the command shown\n"
        "below; Claude Desktop: 'zx-next-unite --mcp-stdio' as a stdio server.\n"
        "The server starts automatically with the app while this is enabled\n"
        "(off by default).")
    host.settings_mcp_checkbox.stateChanged.connect(settings_mcp_statechanged)

    host.settings_mcp_port_label = QLabel("Port:")
    host.settings_mcp_port_spinbox = QSpinBox()
    host.settings_mcp_port_spinbox.setRange(1, 65535)
    host.settings_mcp_port_spinbox.setValue(MCP_DEFAULT_PORT)
    _mcp_port_tip = (
        f"TCP port the MCP server listens on (default {MCP_DEFAULT_PORT}; 2048\n"
        "is NextSync's, 2222 the RS232 ESP emulation's). Loopback only: it is\n"
        f"never reachable from another machine. Saved to hdfg.cfg ({SETTING_MCP_PORT})\n"
        "and used every time the server starts; a server already running is\n"
        "restarted on the new port a moment after you stop typing.")
    host.settings_mcp_port_label.setToolTip(_mcp_port_tip)
    host.settings_mcp_port_spinbox.setToolTip(_mcp_port_tip)
    host.settings_mcp_port_label.setEnabled(False)
    host.settings_mcp_port_spinbox.setEnabled(False)

    host._mcp_port_restart_timer = QTimer(host)
    host._mcp_port_restart_timer.setSingleShot(True)
    host._mcp_port_restart_timer.setInterval(1500)
    host._mcp_port_restart_timer.timeout.connect(
        lambda: host._mcp_server_restart_if_running())

    def settings_mcp_port_changed(port):
        configuration_dictionary[SETTING_MCP_PORT] = str(port)
        save_configuration_file()
        host._mcp_port_restart_timer.start()
    host.settings_mcp_port_spinbox.valueChanged.connect(settings_mcp_port_changed)

    _mcp_row = QHBoxLayout()
    _mcp_row.addWidget(host.settings_mcp_checkbox)
    _mcp_row.addSpacing(12)
    _mcp_row.addWidget(host.settings_mcp_port_label)
    _mcp_row.addWidget(host.settings_mcp_port_spinbox)
    _mcp_row.addStretch(1)

    def settings_mcp_token_statechanged():
        enabled = host.settings_mcp_token_checkbox.isChecked()
        configuration_dictionary[SETTING_MCP_TOKEN_ENABLED] = "true" if enabled else "false"
        # First time the protection is switched on with no token yet: mint
        # one, persist it and show it so the user can copy it.
        if enabled and not (configuration_dictionary.get(SETTING_MCP_TOKEN) or "").strip():
            tok = generate_bridge_token()
            configuration_dictionary[SETTING_MCP_TOKEN] = tok
            host.settings_mcp_token_edit.setText(tok)
        save_configuration_file()
        _mcp_widgets_set_enabled(host.settings_mcp_checkbox.isChecked())
        host._mcp_server_restart_if_running()

    def settings_mcp_token_edited():
        configuration_dictionary[SETTING_MCP_TOKEN] = \
            host.settings_mcp_token_edit.text().strip()
        save_configuration_file()
        host._mcp_server_restart_if_running()

    def _mcp_token_generate():
        tok = generate_bridge_token()
        host.settings_mcp_token_edit.setText(tok)
        configuration_dictionary[SETTING_MCP_TOKEN] = tok
        save_configuration_file()
        host._mcp_server_restart_if_running()

    host.settings_mcp_token_checkbox = QCheckBox("Require bearer token")
    host.settings_mcp_token_checkbox.setChecked(False)
    host.settings_mcp_token_checkbox.setEnabled(False)
    host.settings_mcp_token_checkbox.setToolTip(
        "When on, the MCP server answers a request only if it carries\n"
        "'Authorization: Bearer <token>' (or the ZXNEXTUNITE-MCP-TOKEN header)\n"
        "equal to the token on the right; every other request gets HTTP 401.\n"
        "A 64-character random token is generated the first time you enable\n"
        "this; edit it or press Generate for a new one. Saved to hdfg.cfg\n"
        f"({SETTING_MCP_TOKEN_ENABLED} / {SETTING_MCP_TOKEN}); a running server\n"
        "is bounced when you change it. The command below carries it. Off by\n"
        "default: the server is reachable from this PC only.")
    host.settings_mcp_token_checkbox.stateChanged.connect(
        lambda _s: settings_mcp_token_statechanged())

    host.settings_mcp_token_edit = QLineEdit()
    host.settings_mcp_token_edit.setPlaceholderText(
        "bearer token (generated when you enable the checkbox)")
    host.settings_mcp_token_edit.setToolTip(
        "The shared secret an MCP client must send as a bearer token.\n"
        "Copy it into your client's configuration, or type your own value.")
    host.settings_mcp_token_edit.setEnabled(False)
    host.settings_mcp_token_edit.editingFinished.connect(settings_mcp_token_edited)

    host.settings_mcp_token_generate_btn = QPushButton("Generate")
    host.settings_mcp_token_generate_btn.setToolTip(
        "Generate a new random 64-character bearer token")
    host.settings_mcp_token_generate_btn.setEnabled(False)
    host.settings_mcp_token_generate_btn.clicked.connect(lambda: _mcp_token_generate())

    _mcp_token_row = QHBoxLayout()
    _mcp_token_row.addWidget(host.settings_mcp_token_checkbox)
    _mcp_token_row.addSpacing(8)
    _mcp_token_row.addWidget(host.settings_mcp_token_edit, 1)
    _mcp_token_row.addWidget(host.settings_mcp_token_generate_btn)

    # The connect hint: selectable, so the command can be copied straight
    # from the Settings tab. Its text is written at RUNTIME through a
    # catalogued ui_tr_now template, so the walk adopts it; _mcp_retranslate
    # (called from _i18n_apply) and _mcp_refresh_hint (called by the server
    # lifecycle) are its two owners.
    host.settings_mcp_hint_label = QLabel()
    host.settings_mcp_hint_label.setWordWrap(True)
    host.settings_mcp_hint_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    host.settings_mcp_hint_label.setToolTip(
        "Paste this in a terminal to register the server with Claude Code\n"
        "(it carries the port and, when required, the bearer token). Other\n"
        "clients: POST JSON-RPC to the URL, or run 'zx-next-unite --mcp-stdio'.")
    host.settings_mcp_hint_label.setEnabled(False)

    def _mcp_refresh_hint():
        fn = getattr(host, "_mcp_connect_hint", None)
        cmd = fn() if fn is not None else ""
        host.settings_mcp_hint_label.setText(
            ui_tr_now("Connect Claude Code with: {command}").format(command=cmd))
    host._mcp_refresh_hint = _mcp_refresh_hint
    host._mcp_retranslate = _mcp_refresh_hint

    # "Copy to clipboard": the COMMAND alone (never the translated prefix),
    # read live from the server so a port or token change is what gets
    # pasted. Always enabled - the command is valid the moment the toggle
    # goes on, and copying it first is a natural order.
    def _mcp_copy_hint():
        fn = getattr(host, "_mcp_connect_hint", None)
        cmd = fn() if fn is not None else ""
        if not cmd:
            return
        QApplication.clipboard().setText(cmd)
        try:
            host._show_toast("Copied to clipboard", cmd, variant="green",
                             duration_ms=4000)
        except (RuntimeError, AttributeError):
            logging.exception("could not show the clipboard toast")

    host.settings_mcp_copy_btn = QPushButton("Copy to clipboard")
    host.settings_mcp_copy_btn.setToolTip(
        "Copy the connect command (port and token included) to the clipboard,\n"
        "ready to paste in a terminal - no retyping, no typo.")
    host.settings_mcp_copy_btn.clicked.connect(lambda: _mcp_copy_hint())

    _mcp_hint_row = QHBoxLayout()
    _mcp_hint_row.addWidget(host.settings_mcp_hint_label, 1)
    _mcp_hint_row.addSpacing(8)
    _mcp_hint_row.addWidget(host.settings_mcp_copy_btn, 0, Qt.AlignTop)

    # Three registrar rows (one packed row until 9.7.63): the token row is
    # Advanced only, the master row and the connect hint stay Basic.
    _place("mcp_server", _mcp_row, 0, 1, 2)
    _place("mcp_server_token", _mcp_token_row, 0, 1, 2)
    _place("mcp_server_hint", _mcp_hint_row, 0, 1, 2)
    host._mcp_widgets_set_enabled = _mcp_widgets_set_enabled

    # ── MAME options ── built ALWAYS (9.7.53), like the CSpect rows and the
    # RS232 ESP row below. They used to sit under `if host._mame_usable():`,
    # i.e. they existed only when MAME had been DETECTED by the time this
    # pane was built: a run that found no MAME (a fresh portable install, a
    # PC without one) had no ROM choice, no launch parameters and no
    # update-check toggle at all, and the SD Card tab's in-app "Install
    # MAME" later in the same session could not add them - it reveals that
    # tab's launch controls only - so the build it had just installed ran
    # with settings the user could neither see nor change until a restart.
    # The update-check toggle also decides whether the app asks GitHub at
    # startup, which is worth deciding BEFORE a MAME is installed. All three
    # are plain cfg keys that launch_mame and _check_mame_update_async read
    # whenever MAME is there; without one they are dormant, exactly as the
    # CSpect parameters are without CSpect. Pinned by offscreen phase 7.
    def settings_mame_rom_changed():
        configuration_dictionary[SETTING_MAME_ROM_CHOICE] = host.settings_mame_rom_combo.currentText().strip()
        save_configuration_file()

    mame_rom_lbl = QLabel("MAME ROM / system:")
    mame_rom_lbl.setToolTip(
        "The MAME system (ROM set) to launch, e.g. 'tbblue' or 'specnext_ks2'.\n"
        "This is inserted right after the MAME executable and is no longer part\n"
        "of the command-line parameters below."
    )
    _place("mame_rom", mame_rom_lbl, 0)

    host.settings_mame_rom_combo = QComboBox()
    for _rom_name in MAME_ROM_CHOICE:
        host.settings_mame_rom_combo.addItem(_rom_name)
    host.settings_mame_rom_combo.setToolTip(mame_rom_lbl.toolTip())
    host.settings_mame_rom_combo.currentIndexChanged.connect(
        lambda _i: settings_mame_rom_changed())
    _place("mame_rom", host.settings_mame_rom_combo, 1)

    def settings_mame_params_changed():
        configuration_dictionary[SETTING_MAME_COMMAND_LINE_PARAMETERS] = host.settings_mame_params_edit.text()
        save_configuration_file()

    mame_params_lbl = QLabel("MAME default launch parameters:")
    mame_params_lbl.setToolTip(
        "Command-line parameters passed to MAME. The '{MAME_EXECUTABLE_NAME}'\n"
        "placeholder resolves to the detected executable. The ROM/system above\n"
        "and the '-hard1 <image>' arguments are added automatically at launch,\n"
        "so the loaded image is always the last argument.\n"
        "The aspect ratio, mouse and joystick options are set with the combo\n"
        "boxes in the MAME group on the SD Card Utility tab; any -aspect,\n"
        "-mouse/-mouse_device or -joystick/-joystickprovider options typed here\n"
        "are ignored (the combos take precedence)."
    )
    _place("mame_params", mame_params_lbl, 0)

    host.settings_mame_params_edit = QLineEdit()
    host.settings_mame_params_edit.setText(
        configuration_dictionary.get(
            SETTING_MAME_COMMAND_LINE_PARAMETERS, MAME_DEFAULT_COMMAND_LINE))
    host.settings_mame_params_edit.setToolTip(mame_params_lbl.toolTip())
    host.settings_mame_params_edit.editingFinished.connect(settings_mame_params_changed)
    _place("mame_params", host.settings_mame_params_edit, 1)

    # The startup update check only exists where the app can actually
    # fetch a build: 64-bit Windows, mame_auto_install_supported(). On
    # Linux and macOS MAME may be detected and launchable but there is no
    # official binary to update to, so the checkbox is omitted entirely
    # rather than shown as a no-op (on Linux the Flatpak box below takes
    # this row). _check_mame_update_async bails on the same condition.
    if mame_auto_install_supported():
        def settings_mame_update_check_changed():
            on = host.settings_mame_update_check_checkbox.isChecked()
            configuration_dictionary[SETTING_MAME_UPDATE_CHECK] = "true" if on else "false"
            save_configuration_file()

        host.settings_mame_update_check_checkbox = QCheckBox(
            "Check for a newer MAME version at startup")
        _mame_upd_pref = configuration_dictionary.get(
            SETTING_MAME_UPDATE_CHECK, "").strip().lower()
        host.settings_mame_update_check_checkbox.setChecked(
            _mame_upd_pref not in ("false", "0", "no"))  # default on
        host.settings_mame_update_check_checkbox.setToolTip(
            "When MAME is installed, check GitHub at startup for a newer official\n"
            "MAME release and, if one exists, offer to download and install it\n"
            "(overwriting the current downloads/mame files). On by default.\n"
            "Saved to the configuration file."
        )
        host.settings_mame_update_check_checkbox.stateChanged.connect(
            lambda _s: settings_mame_update_check_changed())
        _place("mame_update_check", host.settings_mame_update_check_checkbox, 0, 1, 2)

    # ── Launch MAME with Flatpak (Linux) ──────────────────────────────
    # Shown on Linux regardless of whether a MAME binary was detected, so a
    # user whose only MAME is the Flathub build (org.mamedev.MAME) can enable
    # it here. Sits at grid row 27 — free on Linux, where the Windows-only
    # "check for update" checkbox above never appears, so the two never
    # collide. Enabling it makes MAME launchable app-wide (see _mame_usable),
    # reveals the rom-path box, and refreshes the SD Card launch controls
    # live; all values persist to the cfg file.
    if mame_flatpak_supported():
        def settings_mame_flatpak_rompath_changed():
            configuration_dictionary[SETTING_MAME_FLATPAK_ROMPATH] = (
                host.settings_mame_flatpak_rompath_edit.text().strip())
            save_configuration_file()

        def settings_mame_flatpak_changed():
            on = host.settings_mame_flatpak_checkbox.isChecked()
            configuration_dictionary[SETTING_MAME_FLATPAK] = "true" if on else "false"
            save_configuration_file()
            host.settings_mame_flatpak_rompath_row.setVisible(on)
            # Re-run MAME discovery so the change takes effect without a
            # restart: refresh the SD Card tab's Launch button / relabel /
            # group visibility, then re-report emulator availability (open
            # gallery viewers pick the new state up when next opened).
            host._refresh_mame_launch_ui()
            host._show_emulator_detection_toast()

        _flatpak_box = QWidget()
        _flatpak_layout = QVBoxLayout(_flatpak_box)
        _flatpak_layout.setContentsMargins(0, 0, 0, 0)
        _flatpak_layout.setSpacing(4)

        host.settings_mame_flatpak_checkbox = QCheckBox("Launch Mame with Flatpak")
        host.settings_mame_flatpak_checkbox.setToolTip(
            "Launch MAME via 'flatpak run org.mamedev.MAME' instead of a local\n"
            "binary — for Linux systems where MAME is installed from Flathub.\n"
            "When on, every 'Launch Mame' button becomes 'Launch Mame (flatpak)'\n"
            "and the rom folder below is passed to MAME as -rompath. Off by\n"
            "default. Saved to the configuration file."
        )
        _flatpak_on = str(configuration_dictionary.get(
            SETTING_MAME_FLATPAK, "")).strip().lower() in ("true", "1", "yes", "on")
        host.settings_mame_flatpak_checkbox.setChecked(_flatpak_on)
        host.settings_mame_flatpak_checkbox.stateChanged.connect(
            lambda _s: settings_mame_flatpak_changed())
        _flatpak_layout.addWidget(host.settings_mame_flatpak_checkbox)

        # Rom-path row (label + edit), revealed only while Flatpak is enabled.
        host.settings_mame_flatpak_rompath_row = QWidget()
        _rompath_row_layout = QHBoxLayout(host.settings_mame_flatpak_rompath_row)
        _rompath_row_layout.setContentsMargins(20, 0, 0, 0)
        _rompath_lbl = QLabel("Flatpak rom path:")
        _rompath_lbl.setToolTip(
            "Directory passed to Flatpak MAME as -rompath. Put the boot ROM\n"
            "(tbblue.zip) and any other ROMs here. Defaults to ~/roms.")
        host.settings_mame_flatpak_rompath_edit = QLineEdit()
        host.settings_mame_flatpak_rompath_edit.setText(
            (configuration_dictionary.get(SETTING_MAME_FLATPAK_ROMPATH, "")
             or "").strip() or default_mame_flatpak_rompath())
        host.settings_mame_flatpak_rompath_edit.setToolTip(_rompath_lbl.toolTip())
        host.settings_mame_flatpak_rompath_edit.editingFinished.connect(
            settings_mame_flatpak_rompath_changed)
        _rompath_row_layout.addWidget(_rompath_lbl)
        _rompath_row_layout.addWidget(host.settings_mame_flatpak_rompath_edit, 1)
        host.settings_mame_flatpak_rompath_row.setVisible(_flatpak_on)
        _flatpak_layout.addWidget(host.settings_mame_flatpak_rompath_row)

        _place("mame_update_check", _flatpak_box, 0, 1, 2)

    # ── RS232 ESP emulation for MAME and CSpect (espemu) ───────
    # Unconditional like the CSpect box below (MAME can be installed in-app
    # mid-session; a gated row would only appear after a restart). FIVE
    # registrar rows since 9.7.63 (one packed row before): each master
    # checkbox in its emulator's group box, and the port, the address and
    # the verbose switch in the shared "RS232 ESP emulation" group box.
    # TWO master checkboxes since 9.7.58 - one per emulator, because
    # a user with a real ESP on CSpect's -com / UARTReplacement must be able
    # to keep it there while MAME uses the emulation - over ONE worker, so
    # the port, the verbose switch and the address below belong to both and
    # are live while EITHER is ticked.
    def _rs232_esp_any_on():
        return (host.settings_rs232_esp_checkbox.isChecked()
                or host.settings_cspect_rs232_esp_checkbox.isChecked())

    def settings_rs232_esp_changed():
        on = host.settings_rs232_esp_checkbox.isChecked()
        configuration_dictionary[SETTING_MAME_RS232_ESP] = (
            "true" if on else "false")
        save_configuration_file()
        _rs232_esp_widgets_set_enabled(_rs232_esp_any_on())

    def settings_cspect_rs232_esp_changed():
        on = host.settings_cspect_rs232_esp_checkbox.isChecked()
        configuration_dictionary[SETTING_CSPECT_RS232_ESP] = (
            "true" if on else "false")
        save_configuration_file()
        _rs232_esp_widgets_set_enabled(_rs232_esp_any_on())

    host.settings_cspect_rs232_esp_checkbox = QCheckBox(
        "RS232 ESP Emulation (CSpect)")
    host.settings_cspect_rs232_esp_checkbox.setChecked(False)
    host.settings_cspect_rs232_esp_checkbox.setToolTip(
        "Give the emulated Next an ESP (Wi-Fi module) when launching CSpect,\n"
        "so network software on it (.sync5, ZX Next Remote, ...) reaches the\n"
        "real network through this PC - no USB ESP module needed.\n"
        "At each CSpect launch the app:\n"
        "- copies its UARTRS232 plugin (UARTRS232.dll) beside CSpect.exe -\n"
        "  CSpect loads the plugins it finds in its own folder;\n"
        "- starts the RS232 ESP emulation, the same one MAME uses (one worker\n"
        "  serves every running emulator, each with its own session, and\n"
        "  stops when the last one exits);\n"
        "- tells the plugin where it listens. The plugin then connects the\n"
        "  Next's ESP UART to it.\n"
        "That link has no baud rate, so EVERY speed works - '.sync5 -f',\n"
        "'-default' and '-s', ZX Next Remote 'Fast', 'Medium' and 'Slow'.\n"
        "Unticked, CSpect is launched with the plugin told to stay out, so\n"
        "the DLL can stay where it is: this box is the switch.\n"
        "If Robin Verhagen-Guest's UARTReplacement plugin (a REAL ESP on a\n"
        "serial port) is installed in the same CSpect folder, ticking this\n"
        "box uses the emulated ESP and unticking it uses the real one. A\n"
        "'-com=...' typed in the CSpect parameters box is an explicit choice\n"
        "of the real serial port and wins. The log says what each launch got.\n"
        "A CSpect started by hand joins the emulation only when one is\n"
        "already listening on port 2222 (or the port in UARTRS232.cfg).\n"
        "Off by default. Saved to the configuration file.")
    host.settings_cspect_rs232_esp_checkbox.stateChanged.connect(
        lambda _s: settings_cspect_rs232_esp_changed())

    host.settings_rs232_esp_checkbox = QCheckBox("RS232 ESP Emulation (Mame)")
    host.settings_rs232_esp_checkbox.setChecked(False)
    host.settings_rs232_esp_checkbox.setToolTip(
        "Give the emulated Next an ESP (Wi-Fi module) when launching MAME, so\n"
        "network software on it (.sync5, ZX Next Remote, ...) reaches the real\n"
        "network through this PC. Which card MAME gets is decided per launch:\n"
        "- a MAME build that offers the built-in 'esp8266_at' card (the ZX\n"
        "  Spectrum Next MAME fork since October 2026) is launched with\n"
        "  '-rs232_esp esp8266_at': the card does the networking inside MAME\n"
        "  and FOLLOWS the Next's UART speed, so every .sync5 speed (slow,\n"
        "  default, fast) connects. Nothing else is started.\n"
        "- any other MAME (stock, Flatpak, older builds) gets the local RS232\n"
        "  ESP emulation plus '-rs232_esp null_modem -bitb\n"
        "  socket.127.0.0.1:<port>'. ONE emulation worker serves every running\n"
        "  MAME (a second MAME on another image joins it with its own session)\n"
        "  and stops when the last MAME exits. IMPORTANT: on this path\n"
        "  transfers need the Next side on SLOW pacing - '.sync5 -s', or UART\n"
        "  speed 'Slow' in ZX Next Remote's settings - the null_modem card's\n"
        "  baud is fixed at 115200 by MAME.\n"
        "A '-rs232_esp <card>' typed in the MAME parameters box above is an\n"
        "explicit choice and wins when that build offers the card. The log\n"
        "says which card each launch got.\n"
        "Off by default. Saved to the configuration file.")
    host.settings_rs232_esp_checkbox.stateChanged.connect(
        lambda _s: settings_rs232_esp_changed())

    host.settings_rs232_esp_port_label = QLabel("Port:")
    host.settings_rs232_esp_port_spinbox = QSpinBox()
    host.settings_rs232_esp_port_spinbox.setRange(1, 65535)
    host.settings_rs232_esp_port_spinbox.setValue(2222)
    _rs232_port_tip = (
        "TCP port the RS232 ESP emulation listens on for MAME's -bitb\n"
        "socket and CSpect's UARTRS232 plugin (default 2222). Saved to\n"
        f"hdfg.cfg ({SETTING_MAME_RS232_ESP_PORT}) and applied at the next\n"
        "emulator launch that STARTS the worker - a launch made while\n"
        "another emulator is still running joins the worker already\n"
        "listening.")
    host.settings_rs232_esp_port_label.setToolTip(_rs232_port_tip)
    host.settings_rs232_esp_port_spinbox.setToolTip(_rs232_port_tip)

    def settings_rs232_esp_port_changed(port):
        configuration_dictionary[SETTING_MAME_RS232_ESP_PORT] = str(port)
        save_configuration_file()
    host.settings_rs232_esp_port_spinbox.valueChanged.connect(
        settings_rs232_esp_port_changed)

    def settings_rs232_esp_verbose_changed():
        configuration_dictionary[SETTING_MAME_RS232_ESP_VERBOSE] = (
            "true" if host.settings_rs232_esp_verbose_checkbox.isChecked()
            else "false")
        save_configuration_file()

    host.settings_rs232_esp_verbose_checkbox = QCheckBox(
        "RS232 ESP Emulation verbose mode")
    host.settings_rs232_esp_verbose_checkbox.setChecked(False)
    host.settings_rs232_esp_verbose_checkbox.setToolTip(
        "Trace the RS232 ESP emulation into the SD Card Utility log console:\n"
        "emulator connect/disconnect, every AT command, connect results and\n"
        "rate-limited transfer summaries (never one line per packet).\n"
        "Applied at the next MAME launch, to a running worker too. With a\n"
        "MAME that uses its built-in esp8266_at card there is no local\n"
        "emulation to trace: MAME is launched with its own '-verbose' instead\n"
        "and its lines reach the same console as 'MAME: ...'. Off by default\n"
        "(it is chatty).")
    host.settings_rs232_esp_verbose_checkbox.stateChanged.connect(
        lambda _s: settings_rs232_esp_verbose_changed())

    # ── the address the emulated Next reports as its own (9.7.54) ──
    # Nothing routes through it, but it is what the Next SHOWS (ZX Next
    # Remote's listener screen, the NextZXOS WiFi wizard) and what someone
    # on another PC types to reach the emulated Next - and before 9.7.54 it
    # was a made-up 192.168.4.2 whatever the PC had. One editable combo:
    # "Automatic (<primary>)" (this PC's primary outbound address, the one
    # its default route uses), then every IPv4 address this PC carries (a
    # PC with a VPN, VMware or WSL adapters has several), 127.0.0.1 last,
    # and a typed address for the one the list missed. Stored as the
    # dotted quad, "" for automatic; read by the next MAME launch and, via
    # host._esp_emulation_apply_ip, applied LIVE to a running emulation.
    host.settings_rs232_esp_ip_label = QLabel(
        "IP address shown to the emulated Next:")

    def _rs232_esp_ip_saved():
        return esp_station_ip_setting(
            configuration_dictionary.get(SETTING_MAME_RS232_ESP_IP, ""))

    def _rs232_esp_ip_persist(value):
        configuration_dictionary[SETTING_MAME_RS232_ESP_IP] = value
        save_configuration_file()
        # A running emulation takes it live (the Next sees it at its next
        # AT+CIFSR / AT+CIPSTA?); nothing running = the next launch reads
        # the setting itself.
        apply_live = getattr(host, "_esp_emulation_apply_ip", None)
        if apply_live is not None:
            apply_live()

    def _rs232_esp_ip_refused(text):
        host._show_toast(
            "⚠  RS232 ESP address not changed",
            ui_tr_now("'{text}' is not an address the emulated Next can "
                      "report - type an IPv4 address such as 10.0.0.5 (four "
                      "numbers 0-255 separated by dots; not 0.0.0.0, a "
                      "broadcast or a multicast address).").format(text=text),
            variant="yellow", duration_ms=6000)

    host.settings_rs232_esp_ip_combo = HostIpCombo(
        saved=_rs232_esp_ip_saved, persist=_rs232_esp_ip_persist,
        refused=_rs232_esp_ip_refused)
    # The config restore and the language switch reach the combo by these.
    host._rs232_esp_ip_show = host.settings_rs232_esp_ip_combo.show_value
    host._rs232_esp_ip_retranslate = host.settings_rs232_esp_ip_combo.retranslate
    _rs232_esp_ip_tip = (
        "The IPv4 address the emulated Next reports as its own - what ZX\n"
        "Next Remote's listener screen and the NextZXOS WiFi wizard show,\n"
        "and what someone on another PC types to reach the emulated Next\n"
        "(its listener binds every interface of this PC). Nothing routes\n"
        "through it.\n"
        "'Automatic' is this PC's primary address (the one its default\n"
        "route uses; 127.0.0.1 with no network). A PC with several\n"
        "addresses (VPN, virtual machines, WSL) can pick one from the list,\n"
        "which is read again each time it opens, or type one the list\n"
        "misses. Applied to the next MAME launch and, live, to a running\n"
        "emulation - the Next sees it at its next query (the wizard's\n"
        "'Refresh'). A 'Set Manual IP' done on the Next itself wins for\n"
        "that session, until its reset. 0.0.0.0, a broadcast or a multicast\n"
        "address is refused: the Next software reads 0.0.0.0 as 'not joined'.\n"
        "Only the local RS232 ESP emulation reads this: a MAME launched\n"
        "with its built-in esp8266_at card reports an address of its own\n"
        f"choosing. Saved to hdfg.cfg ({SETTING_MAME_RS232_ESP_IP}).")
    host.settings_rs232_esp_ip_label.setToolTip(_rs232_esp_ip_tip)
    host.settings_rs232_esp_ip_combo.setToolTip(_rs232_esp_ip_tip)

    def _rs232_esp_widgets_set_enabled(on):
        on = bool(on)
        host.settings_rs232_esp_port_label.setEnabled(on)
        host.settings_rs232_esp_port_spinbox.setEnabled(on)
        host.settings_rs232_esp_verbose_checkbox.setEnabled(on)
        host.settings_rs232_esp_ip_label.setEnabled(on)
        host.settings_rs232_esp_ip_combo.setEnabled(on)
    _rs232_esp_widgets_set_enabled(False)
    # config restore re-applies the greying once the saved state is known.
    host._rs232_esp_widgets_set_enabled = _rs232_esp_widgets_set_enabled

    # Placed apart (9.7.63): the masters in their emulator's box, the
    # worker's three settings in the shared box - each under its own
    # registrar name, so Basic mode keeps the port and the address and
    # hides the verbose switch.
    _place("mame_rs232_esp", host.settings_rs232_esp_checkbox, 0, 1, 2)
    _place("cspect_rs232_esp", host.settings_cspect_rs232_esp_checkbox, 0, 1, 2)
    _rs232_esp_port_row = QHBoxLayout()
    _rs232_esp_port_row.addWidget(host.settings_rs232_esp_port_label)
    _rs232_esp_port_row.addWidget(host.settings_rs232_esp_port_spinbox)
    _rs232_esp_port_row.addStretch(1)
    _place("rs232_esp_port", _rs232_esp_port_row, 0, 1, 2)
    _rs232_esp_ip_row = QHBoxLayout()
    _rs232_esp_ip_row.addWidget(host.settings_rs232_esp_ip_label)
    _rs232_esp_ip_row.addWidget(host.settings_rs232_esp_ip_combo)
    _rs232_esp_ip_row.addStretch(1)
    _place("rs232_esp_ip", _rs232_esp_ip_row, 0, 1, 2)
    _place("rs232_esp_verbose", host.settings_rs232_esp_verbose_checkbox, 0, 1, 2)

    # ── CSpect default launch parameters ───────────────────────────────
    # Shown unconditionally - as the MAME rows above are since 9.7.53 - so the
    # box is available even when CSpect is only found later via the async
    # downloads scan. Edits persist to SETTING_CUSTOM;
    # launch_cspect uses this as the base command line and appends the SD Card
    # group options (screen size, sound, VSync, joystick, mouse, frequency,
    # ESC) on top — mirroring the MAME default-launch-parameters handling.
    def settings_cspect_params_changed():
        configuration_dictionary[SETTING_CUSTOM] = host.settings_cspect_params_edit.text()
        save_configuration_file()

    cspect_params_lbl = QLabel("CSpect default launch parameters:")
    cspect_params_lbl.setToolTip(
        "The base command-line parameters CSpect is launched with (default:\n"
        f"'{CSPECT_DEFAULT_LAUNCH_PARAMETERS}'). Tweak them freely; the options\n"
        "chosen in the CSpect group on the SD Card Utility tab (screen size,\n"
        "sound, VSync, joystick, mouse, frequency, ESC) are appended on top at\n"
        "launch. Leave empty to restore the built-in default. Saved to the\n"
        "configuration file."
    )
    _place("cspect_params", cspect_params_lbl, 0)

    host.settings_cspect_params_edit = QLineEdit()
    host.settings_cspect_params_edit.setText(
        configuration_dictionary.get(SETTING_CUSTOM, CSPECT_DEFAULT_LAUNCH_PARAMETERS))
    host.settings_cspect_params_edit.setToolTip(cspect_params_lbl.toolTip())
    host.settings_cspect_params_edit.editingFinished.connect(settings_cspect_params_changed)
    _place("cspect_params", host.settings_cspect_params_edit, 1)

    # ── CSpect's own MCP server (9.7.57) ── CSpect 4.2.0+ carries an MCP
    # server behind "-mcp[=port]". The toggle makes launch_cspect add
    # "-mcp=<port>" (the port is ALWAYS given: CSpect's own default is not
    # documented, and an agent driving the app's MCP server and CSpect's at
    # once must tell the two apart by number), the box sets the port. Both
    # persist; the launcher reads them per launch, so no restart.
    def settings_cspect_mcp_statechanged():
        enabled = host.settings_cspect_mcp_checkbox.isChecked()
        configuration_dictionary[SETTING_CSPECT_MCP] = "true" if enabled else "false"
        save_configuration_file()
        host.settings_cspect_mcp_port_label.setEnabled(enabled)
        host.settings_cspect_mcp_port_spinbox.setEnabled(enabled)

    host.settings_cspect_mcp_checkbox = QCheckBox(
        "Start CSpect with its MCP server (-mcp, CSpect 4.2.0 or later)")
    host.settings_cspect_mcp_checkbox.setChecked(False)
    host.settings_cspect_mcp_checkbox.setToolTip(
        "Adds '-mcp=<port>' to CSpect's command line at every launch, so the\n"
        "emulator starts its own Model Context Protocol server and an AI agent\n"
        "can drive it (breakpoints, memory, keys...) while driving ZX Next\n"
        "Unite through the app's MCP server - two servers, two ports. A '-mcp'\n"
        "typed into the launch parameters above is replaced while this is on.\n"
        "Saved to the configuration file; off by default. CSpect lists the\n"
        "switch in its ReadMe.txt ('-mcp[=port]').")
    host.settings_cspect_mcp_checkbox.stateChanged.connect(
        settings_cspect_mcp_statechanged)

    host.settings_cspect_mcp_port_label = QLabel("Port:")
    host.settings_cspect_mcp_port_spinbox = QSpinBox()
    host.settings_cspect_mcp_port_spinbox.setRange(1, 65535)
    host.settings_cspect_mcp_port_spinbox.setValue(CSPECT_MCP_DEFAULT_PORT)
    _cspect_mcp_port_tip = (
        f"TCP port CSpect's MCP server is asked for (default {CSPECT_MCP_DEFAULT_PORT};\n"
        f"the app's own MCP server uses {MCP_DEFAULT_PORT}). Saved to hdfg.cfg\n"
        f"({SETTING_CSPECT_MCP_PORT}) and passed as '-mcp=<port>' at the next launch.")
    host.settings_cspect_mcp_port_label.setToolTip(_cspect_mcp_port_tip)
    host.settings_cspect_mcp_port_spinbox.setToolTip(_cspect_mcp_port_tip)
    host.settings_cspect_mcp_port_label.setEnabled(False)
    host.settings_cspect_mcp_port_spinbox.setEnabled(False)

    def settings_cspect_mcp_port_changed(port):
        configuration_dictionary[SETTING_CSPECT_MCP_PORT] = str(port)
        save_configuration_file()
    host.settings_cspect_mcp_port_spinbox.valueChanged.connect(
        settings_cspect_mcp_port_changed)

    _cspect_mcp_row = QHBoxLayout()
    _cspect_mcp_row.addWidget(host.settings_cspect_mcp_checkbox)
    _cspect_mcp_row.addSpacing(12)
    _cspect_mcp_row.addWidget(host.settings_cspect_mcp_port_label)
    _cspect_mcp_row.addWidget(host.settings_cspect_mcp_port_spinbox)
    _cspect_mcp_row.addStretch(1)
    _place("cspect_mcp", _cspect_mcp_row, 0, 1, 2)

    # ── Unite! pygame background animation toggle ──────────────────────
    def _settings_pygame_anim_changed():
        on = host.settings_pygame_anim_checkbox.isChecked()
        host._allinone_pygame_anim = on
        try:
            configuration_dictionary[SETTING_ALLINONE_PYGAME_ANIM] = (
                "true" if on else "false")
            save_configuration_file()
        except Exception:
            pass
        w = getattr(host, "_allinone_pygame_widget", None)
        if w is not None:
            try:
                w.enable_background(on)
            except Exception:
                pass

    host.settings_pygame_anim_checkbox = QCheckBox(
        "Unite! — Invaders background animation (Retro/pygame mode)")
    host.settings_pygame_anim_checkbox.setChecked(True)
    host.settings_pygame_anim_checkbox.setToolTip(
        "When the Unite! tab is in Retro/pygame visualization mode, play an animated\n"
        "Space Invaders scene (twinkling stars, aliens and a ship) behind the\n"
        "Table / Gallery views. On by default. Saved to the configuration file."
    )
    host.settings_pygame_anim_checkbox.stateChanged.connect(
        lambda _s: _settings_pygame_anim_changed())
    _place("sdcard_pygame_anim", host.settings_pygame_anim_checkbox, 0, 1, 2)

    # ── NextSync retro-log starfield animation toggle ──────────────────
    def _settings_nextsync_anim_changed():
        on = host.settings_nextsync_pygame_anim_checkbox.isChecked()
        host._nextsync_pygame_anim = on
        try:
            configuration_dictionary[SETTING_NEXTSYNC_PYGAME_ANIM] = (
                "true" if on else "false")
            save_configuration_file()
        except Exception:
            pass
        for _attr in ("_nextsync_retro_log", "_main_retro_log", "_help_retro_log"):
            w = getattr(host, _attr, None)
            if w is not None:
                try:
                    w.enable_background(on)
                except Exception:
                    pass

    host.settings_nextsync_pygame_anim_checkbox = QCheckBox(
        "NextSync — starfield log animation (Retro/pygame mode)")
    host.settings_nextsync_pygame_anim_checkbox.setChecked(
        getattr(host, "_nextsync_pygame_anim", True))
    host.settings_nextsync_pygame_anim_checkbox.setToolTip(
        "When the NextSync log window is in Retro/pygame mode, animate the retro\n"
        "starfield backdrop (twinkling stars that flicker into $/£/€ signs)\n"
        "behind the green Consolas log text. On by default. When off, a plain\n"
        "dark background is used. Saved to the configuration file."
    )
    host.settings_nextsync_pygame_anim_checkbox.stateChanged.connect(
        lambda _s: _settings_nextsync_anim_changed())
    _place("nextsync_pygame_anim", host.settings_nextsync_pygame_anim_checkbox, 0, 1, 2)

    # ── Alien Floyd's: optional pygame-ce animated background everywhere ──
    # A Pink Floyd homage. When on, a pygame-ce "Alien Floyd's" animation
    # (pigs, moons, prisms, guitars, dogs … that morph into one another and
    # bob down soft Bézier curves, a defending ship, glowing stars that turn
    # into $/£/€ signs) replaces the cycling background images on every tab,
    # and floats above the image of every gallery item viewer.
    def _apply_alien_floyd_bg(on):
        try:
            import zxnu_pygame as _zpg
            _zpg.set_alien_floyd_enabled(on)
            if on:
                # Warm pygame + the font caches off the UI thread so the
                # first paint doesn't freeze while pygame enumerates fonts.
                _zpg.prewarm_async()
        except Exception:
            pass
        bg = getattr(host, "_bg_widget", None)
        if bg is not None:
            try:
                bg.set_alien_mode(on)
            except Exception:
                pass
        # The Unite! Table/Gallery pygame scene grows/loses its strolling
        # Clives with this setting; nudge its frame clock so the change
        # takes effect immediately (it runs the animation even when the
        # Space-Invaders backdrop toggle is off, just for the Clives).
        allinone = getattr(host, "_allinone_pygame_widget", None)
        if allinone is not None:
            try:
                allinone.sync_animation()
            except Exception:
                pass
    host._apply_alien_floyd_bg = _apply_alien_floyd_bg

    def _settings_alien_bg_changed():
        on = host.settings_alien_floyd_bg_checkbox.isChecked()
        configuration_dictionary[SETTING_ALIEN_FLOYD_BG] = "true" if on else "false"
        if not host._initialising:
            save_configuration_file()
        _apply_alien_floyd_bg(on)

    host.settings_alien_floyd_bg_checkbox = QCheckBox(
        "Alien Floyd's — animated background on all tabs (Retro/pygame)")
    host.settings_alien_floyd_bg_checkbox.setChecked(False)
    host.settings_alien_floyd_bg_checkbox.setToolTip(
        "Pink Floyd homage. Replaces the cycling background images on every\n"
        "tab with an animated 'Alien Floyd's' scene (morphing pigs, moons,\n"
        "prisms, guitars, dogs …, a defending ship and glowing stars that\n"
        "flicker into $/£/€ signs), and floats it above every gallery item\n"
        "viewer image. Optional. Off by default. Saved to the configuration\n"
        "file. Requires the optional 'pygame-ce' package.")
    host.settings_alien_floyd_bg_checkbox.stateChanged.connect(
        lambda _s: _settings_alien_bg_changed())
    _place("alien_floyd_bg", host.settings_alien_floyd_bg_checkbox, 0, 1, 2)

    # ── Alien Floyd's: optional dedicated full-window tab ────────────────
    host._alien_floyd_tab_widget = None

    def _alien_floyd_tab_set_visible(on):
        tabw = wid_inner.tab
        if on:
            if host._alien_floyd_tab_widget is not None and \
                    tabw.indexOf(host._alien_floyd_tab_widget) != -1:
                return
            try:
                from zxnu_pygame import (AlienFloydWidget, pygame_available,
                                         prewarm_async)
                ok, _why = pygame_available()
                if not ok:
                    return
                # Warm pygame + the font caches off the UI thread so opening
                # the tab the first time doesn't freeze while pygame's first
                # match_font() enumerates every installed system font.
                prewarm_async()
            except Exception:
                return
            page = QWidget()
            page_layout = QVBoxLayout(page)
            page_layout.setContentsMargins(0, 0, 0, 0)
            # The dedicated tab is the playable game (cursor keys + space);
            # the global background and gallery overlays stay autoplaying.
            anim = AlienFloydWidget(page, game=True)
            page_layout.addWidget(anim)
            page.tab_name_private = "AlienFloyds"
            page._alien_anim = anim
            host._alien_floyd_tab_widget = page
            # Insert just before the Settings tab.
            idx = tabw.count()
            for _i in range(tabw.count()):
                if tabw.tabText(_i).startswith("Settings"):
                    idx = _i
                    break
            tabw.insertTab(idx, page, "🌈 Alien Floyd's")
        else:
            page = host._alien_floyd_tab_widget
            if page is not None:
                _i = tabw.indexOf(page)
                if _i != -1:
                    tabw.removeTab(_i)
                try:
                    anim = getattr(page, "_alien_anim", None)
                    if anim is not None:
                        anim.teardown()
                    page.deleteLater()
                except Exception:
                    pass
                host._alien_floyd_tab_widget = None
    host._alien_floyd_tab_set_visible = _alien_floyd_tab_set_visible

    def _settings_alien_tab_changed():
        on = host.settings_alien_floyd_tab_checkbox.isChecked()
        configuration_dictionary[SETTING_ALIEN_FLOYD_TAB] = "true" if on else "false"
        if not host._initialising:
            save_configuration_file()
        _alien_floyd_tab_set_visible(on)

    host.settings_alien_floyd_tab_checkbox = QCheckBox(
        "Alien Floyd's — show the full-window 'Alien Floyd's' tab (Retro/pygame)")
    host.settings_alien_floyd_tab_checkbox.setChecked(False)
    host.settings_alien_floyd_tab_checkbox.setToolTip(
        "Add a dedicated 'Alien Floyd's' tab (before Settings) that shows the\n"
        "full-window pygame-ce animation. Off by default. Saved to the\n"
        "configuration file. Requires the optional 'pygame-ce' package.")
    host.settings_alien_floyd_tab_checkbox.stateChanged.connect(
        lambda _s: _settings_alien_tab_changed())
    _place("alien_floyd_tab", host.settings_alien_floyd_tab_checkbox, 0, 1, 2)

    # ── Legacy NextSync sub-tab (9.7.80): hidden unless this is on ────────
    # The Transfer tools tab's third sub-tab - the one-way PC -> Next push,
    # "Classic sync" until 9.7.80 - shows only while this is ticked. Default
    # OFF and a key never saved means OFF (legacy_nextsync_tab_enabled), so
    # new users and upgraded ones both meet the Remote Explorer alone. An
    # Advanced row on purpose. The show/hide itself is the NextSync pane's
    # (host._legacy_nextsync_tab_set_visible), read at click time: it also
    # leaves the legacy view, and refuses to hide the tab while its server
    # runs - then the box is ticked again and a toast says why.
    def _settings_legacy_nextsync_tab_changed():
        cb = host.settings_legacy_nextsync_tab_checkbox
        on = cb.isChecked()
        # Written BEFORE the tab moves: hiding it can select the Remote
        # Explorer, whose handler saves the whole configuration.
        configuration_dictionary[SETTING_LEGACY_NEXTSYNC_TAB] = (
            "true" if on else "false")
        _set_visible = getattr(host, "_legacy_nextsync_tab_set_visible", None)
        if _set_visible is not None and not _set_visible(on):
            configuration_dictionary[SETTING_LEGACY_NEXTSYNC_TAB] = "true"
            cb.blockSignals(True)
            cb.setChecked(True)
            cb.blockSignals(False)
            host._show_toast(
                "Legacy NextSync tab still shown",
                "The Classic NextSync server is running: stop it first, "
                "then turn this setting off.",
                variant="yellow", duration_ms=10000)
            return
        if not host._initialising:
            save_configuration_file()

    host.settings_legacy_nextsync_tab_checkbox = QCheckBox(
        "Enable legacy NextSync tab")
    host.settings_legacy_nextsync_tab_checkbox.setChecked(False)
    host.settings_legacy_nextsync_tab_checkbox.setToolTip(
        "Show the 'Legacy NextSync' sub-tab of Transfer tools: the original\n"
        "one-way NextSync (PC -> Next only), started on the Next with a plain\n"
        "'.sync' or '.sync5'. Off by default: the Remote Explorer does the same\n"
        "job in both directions, with a file explorer on each side.\n"
        "Saved to the configuration file.")
    host.settings_legacy_nextsync_tab_checkbox.stateChanged.connect(
        lambda _s: _settings_legacy_nextsync_tab_changed())
    _place("legacy_nextsync_tab", host.settings_legacy_nextsync_tab_checkbox, 0, 1, 2)

    # ── itch.io: optional online tab (driven by the 'itch-dl' package) ───
    def _itchio_tab_set_visible(on):
        page = getattr(host, "_itchio_tab_widget", None)
        if page is None:
            return  # itch-dl not installed → nothing to show/hide
        tabw = wid_inner.tab
        idx = tabw.indexOf(page)
        if on:
            if idx != -1:
                return
            # Re-insert at its default position (just after the ZXArt tab).
            _pos_fn = getattr(host, "_itchio_target_index", None)
            pos = _pos_fn(tabw) if _pos_fn is not None else tabw.count()
            tabw.insertTab(pos, page, ZX_NEXT_UNITE_TAB_TITLE_ITCHIO)
        else:
            if idx != -1:
                tabw.removeTab(idx)   # keeps the widget alive for re-adding
    host._itchio_tab_set_visible = _itchio_tab_set_visible

    def _settings_itchio_tab_changed():
        on = host.settings_show_itchio_tab_checkbox.isChecked()
        configuration_dictionary[SETTING_SHOW_ITCHIO_TAB] = "true" if on else "false"
        if not host._initialising:
            save_configuration_file()
        _itchio_tab_set_visible(on)

    host.settings_show_itchio_tab_checkbox = QCheckBox(
        "Show the itch.io tab (browse && install your itch.io collections)")
    host.settings_show_itchio_tab_checkbox.setChecked(True)
    _itchdl_ok, _itchdl_why = zxnu_itchio.itchdl_available()
    if not _itchdl_ok:
        host.settings_show_itchio_tab_checkbox.setEnabled(False)
        host.settings_show_itchio_tab_checkbox.setChecked(False)
        host.settings_show_itchio_tab_checkbox.setToolTip(_itchdl_why)
    else:
        host.settings_show_itchio_tab_checkbox.setToolTip(
            "Add an 'itch.io' tab that browses your itch.io collections and\n"
            "installs items via itch-dl. On by default. Saved to the\n"
            "configuration file. Requires the optional 'itch-dl' package.")
    host.settings_show_itchio_tab_checkbox.stateChanged.connect(
        lambda _s: _settings_itchio_tab_changed())
    _place("itchio_tab", host.settings_show_itchio_tab_checkbox, 0, 1, 2)

    # ── Onboarding Wizard (Wizzy, zxnu_wizard.py) ────────────────────────
    def _settings_wizard_changed():
        on = host.settings_wizard_checkbox.isChecked()
        wiz = getattr(host, "_wizard", None)
        if wiz is not None:
            wiz.set_enabled(on, persist=not host._initialising)
        else:
            # During construction the wizard doesn't exist yet; just record
            # the preference (its deferred startup reads it).
            configuration_dictionary[SETTING_WIZARD_ENABLED] = (
                "" if on else "false")
            if not host._initialising:
                save_configuration_file()

    host.settings_wizard_checkbox = QCheckBox(
        "Show Wizzy, the onboarding wizard (bottom-right assistant)")
    host.settings_wizard_checkbox.setChecked(True)
    host.settings_wizard_checkbox.setToolTip(
        "An animated pixel-art wizard that lives in the bottom-right corner:\n"
        "tours the tabs for newcomers (deep-dive content comes from the\n"
        "GitHub wiki user manual), tells ZX Spectrum Next jokes and stories,\n"
        "and follows the application language. On by default. Saved to the\n"
        "configuration file.")
    host.settings_wizard_checkbox.stateChanged.connect(
        lambda _s: _settings_wizard_changed())
    # Right under the Application-language row (all rows below shifted +1).
    _place("wizard", host.settings_wizard_checkbox, 0, 1, 2)

    # ── CSpect: check itch.io for a newer version at startup (default on) ──
    def settings_cspect_update_check_changed():
        on = host.settings_cspect_update_check_checkbox.isChecked()
        configuration_dictionary[SETTING_CSPECT_UPDATE_CHECK] = (
            "true" if on else "false")
        save_configuration_file()

    host.settings_cspect_update_check_checkbox = QCheckBox(
        "Check for CSpect update on itch.io on startup")
    _cspect_upd_pref = configuration_dictionary.get(
        SETTING_CSPECT_UPDATE_CHECK, "").strip().lower()
    host.settings_cspect_update_check_checkbox.setChecked(
        _cspect_upd_pref not in ("false", "0", "no"))  # default on
    host.settings_cspect_update_check_checkbox.setToolTip(
        "When an itch.io API key is configured and CSpect was installed from\n"
        "itch.io, check at startup whether a newer CSpect build is available\n"
        "and, if so, offer to download and install it (into the downloads\n"
        "folder). On by default. Saved to the configuration file.")
    host.settings_cspect_update_check_checkbox.stateChanged.connect(
        lambda _s: settings_cspect_update_check_changed())
    _place("cspect_update_check", host.settings_cspect_update_check_checkbox, 0, 1, 2)

    # ── CSpect: leave the builds most accounts cannot install out of that
    # check (9.7.58). CSpect's itch.io page also lists Beta, Patreons and
    # Builders uploads; they are password protected, and the check offered
    # them to everybody. Read by the check itself at startup, so there is
    # nothing to apply here beyond saving the choice.
    def settings_cspect_discard_restricted_changed():
        on = host.settings_cspect_discard_restricted_checkbox.isChecked()
        configuration_dictionary[SETTING_CSPECT_DISCARD_RESTRICTED_UPDATES] = (
            "true" if on else "false")
        save_configuration_file()

    host.settings_cspect_discard_restricted_checkbox = QCheckBox(
        "CSpect - Discard Beta or Patreons, Builders updates")
    host.settings_cspect_discard_restricted_checkbox.setChecked(
        cspect_discard_restricted_updates(configuration_dictionary))
    host.settings_cspect_discard_restricted_checkbox.setToolTip(
        "CSpect's itch.io page also lists Beta, Patreons and Builders builds.\n"
        "They are password protected - only a few people can install them -\n"
        "yet the startup update check offers them like any other build.\n"
        "Ticked, an upload whose file name contains 'beta', 'patreon',\n"
        "'patron' or 'builder' (any capitalisation) is left out of the check:\n"
        "no update prompt for it, and the newest PUBLIC build is the one compared with\n"
        "the installed CSpect. The log says which build was skipped.\n"
        "Beta builds are never offered, ticked or not.\n"
        "Off by default. Saved to the configuration file; read at the next\n"
        "startup check.")
    host.settings_cspect_discard_restricted_checkbox.stateChanged.connect(
        lambda _s: settings_cspect_discard_restricted_changed())
    _place("cspect_discard_restricted_updates", host.settings_cspect_discard_restricted_checkbox, 0, 1, 2)

    # ── NextSync: start the Remote Explorer '.sync5 -listen' server at startup ──
    # The actual start rides the same deferred path as the
    # -start-remote-explorer-listener command-line switch (zxnu_config_io).
    def _settings_re_autostart_changed():
        on = host.settings_re_autostart_checkbox.isChecked()
        if on:
            # Without a sync root the server could never start (the listen
            # guard refuses). One is never asked for, though: the folder
            # the Remote Explorer's local pane shows is adopted, or the
            # saved one while that pane has not been opened yet this
            # session, or the default one (host._re_adopt_sync_root). Only
            # when no folder at all can be used is the tick itself refused:
            # the box is reverted unsaved and the reason said, visibly.
            _adopt = getattr(host, "_re_adopt_sync_root", None)
            _root = ((_adopt() if _adopt is not None else "")
                     or getattr(host, "_re_sync_root", "") or str(
                configuration_dictionary.get(
                    SETTING_NEXTSYNC_EXPLORERPATH, "") or "").strip())
            if not (_root and os.path.isdir(_root)):
                host.settings_re_autostart_checkbox.blockSignals(True)
                host.settings_re_autostart_checkbox.setChecked(False)
                host.settings_re_autostart_checkbox.blockSignals(False)
                host._show_toast(
                    "Remote Explorer autostart not enabled",
                    "No folder can be the sync root yet: browse to a "
                    "folder in the left pane of the NextSync tab's Remote "
                    "Explorer view, it becomes the sync root.",
                    variant="yellow", duration_ms=5000)
                return
        configuration_dictionary[SETTING_NEXTSYNC_RE_AUTOSTART] = (
            "true" if on else "false")
        if not host._initialising:
            save_configuration_file()

    host.settings_re_autostart_checkbox = QCheckBox(
        "NextSync — Automatically start Remote Explorer server on startup")
    host.settings_re_autostart_checkbox.setChecked(False)   # default off
    host.settings_re_autostart_checkbox.setToolTip(
        "Start the NextSync Remote Explorer '.sync5' server\n"
        "automatically when the application opens, so a Next can connect\n"
        "without you pressing Start first. The sync root is the folder shown\n"
        "in the left pane of the NextSync tab's Remote Explorer. Off by default.\n"
        "Saved to the configuration file.")
    host.settings_re_autostart_checkbox.stateChanged.connect(
        lambda _s: _settings_re_autostart_changed())
    _place("re_autostart", host.settings_re_autostart_checkbox, 0, 1, 2)

    # ── NextSync: what to do when a received file/dir already exists locally ──
    def _settings_nextsync_send_conflict_changed():
        val = host.settings_nextsync_send_conflict_combo.currentData() or DEFAULT_NEXTSYNC_SEND_CONFLICT
        configuration_dictionary[SETTING_NEXTSYNC_SEND_CONFLICT] = val
        save_configuration_file()

    nextsync_send_conflict_lbl = QLabel("NextSync — when a sent file or directory exists locally:")
    nextsync_send_conflict_lbl.setToolTip(
        "Controls what happens when the Next pushes a file/folder via\n"
        "'.sync5 -send <file|dir>' and it already exists on the PC under the\n"
        "sync root.\n"
        "  • Prompt (default): ask each time, with one-time / always options.\n"
        "  • Overwrite: always replace the local file.\n"
        "  • Ignore: never touch existing local files."
    )
    _place("nextsync_send_conflict", nextsync_send_conflict_lbl, 0)

    host.settings_nextsync_send_conflict_combo = QComboBox()
    host.settings_nextsync_send_conflict_combo.addItem("Prompt (default)", "prompt")
    host.settings_nextsync_send_conflict_combo.addItem("Overwrite",        "overwrite")
    host.settings_nextsync_send_conflict_combo.addItem("Ignore",           "ignore")
    host.settings_nextsync_send_conflict_combo.setToolTip(nextsync_send_conflict_lbl.toolTip())
    host.settings_nextsync_send_conflict_combo.currentIndexChanged.connect(
        lambda _i: _settings_nextsync_send_conflict_changed())
    _place("nextsync_send_conflict", host.settings_nextsync_send_conflict_combo, 1)

    # ── NextSync: verify every Remote Explorer upload by CRC-32 (9.7.3) ──
    # The -listen worker reads this PER PUT through a 0-arg hook handed over
    # by zxnu_nextsync_pane, so a flip applies to the next file that lands
    # without restarting the server. Default on. Classic '.sync5' syncs
    # cannot be verified: the dot only answers 'K' inside a -listen session.
    def _settings_nextsync_verify_crc_changed():
        on = host.settings_nextsync_verify_crc_checkbox.isChecked()
        configuration_dictionary[SETTING_NEXTSYNC_VERIFY_CRC] = (
            "true" if on else "false")
        save_configuration_file()

    host.settings_nextsync_verify_crc_checkbox = QCheckBox(
        "NextSync — Verify CRC of every file sent to the Next (Remote Explorer)")
    host.settings_nextsync_verify_crc_checkbox.setChecked(True)   # default on
    host.settings_nextsync_verify_crc_checkbox.setToolTip(
        "After the Remote Explorer sends a file to a Next listening with '.sync5'\n"
        "(drag & drop, paste, a gallery's Send via NextSync), ask the Next for the\n"
        "CRC-32 of the copy that landed and compare it with what was sent. On a\n"
        "definite mismatch the corrupted copy is deleted from the Next and a red\n"
        "line + toast report it. Needs .sync5 v5.9.2+ or ZX Next Remote 1.0.8+ on\n"
        "the Next: an older listener is not asked and the file is kept, unverified.\n"
        "A Classic sync (the Classic server's one-way push) cannot be verified. On by default.\n"
        "Saved to the configuration file.")
    host.settings_nextsync_verify_crc_checkbox.stateChanged.connect(
        lambda _s: _settings_nextsync_verify_crc_changed())
    _place("nextsync_verify_crc", host.settings_nextsync_verify_crc_checkbox, 0, 1, 2)

    # ── NextSync: Sessions — the Remote Explorer server's seat count (9.7.20) ──
    # On (default): the multi-Next roster — up to RE_MAX_PEERS '.sync5 -L'
    # sessions at once, the machine combo / session tabs switch which one the
    # pane drives, a fifth is turned away Busy. Off: ONE seat, and a Next
    # that dials in while one is seated is taken for the SAME machine coming
    # back over a dead link: the held link is dropped and the newcomer takes
    # its seat — same id, same pane, no reset — at once, instead of sitting
    # benched behind the zombie for PEER_SILENCE_LIMIT. This is the pairing
    # for ZX Next Remote 1.2.5 (its Listener re-dials up to six times after a
    # lost link; its own n2n "Sessions" row makes the identical one-seat
    # assertion). The worker reads it PER DIAL through a 0-arg hook handed
    # over by zxnu_nextsync_pane, so a flip applies to the next connection
    # without restarting the server. Classic '.sync5' syncs are untouched.
    def _settings_nextsync_sessions_changed():
        on = host.settings_nextsync_sessions_checkbox.isChecked()
        configuration_dictionary[SETTING_NEXTSYNC_SESSIONS] = (
            "true" if on else "false")
        save_configuration_file()

    host.settings_nextsync_sessions_checkbox = QCheckBox(
        "NextSync — Sessions: seat several Nexts at once (Remote Explorer)")
    host.settings_nextsync_sessions_checkbox.setChecked(True)   # default on
    host.settings_nextsync_sessions_checkbox.setToolTip(
        "On (default): the Remote Explorer NextSync server seats up to four Nexts\n"
        "listening with '.sync5' at once — the machine list and the session tabs\n"
        "switch which one the pane drives, and a fifth is turned away as Busy.\n"
        "Off: exactly ONE seat. A Next that dials in while one is seated is taken\n"
        "for the SAME machine coming back over a dead link (its ESP module reset,\n"
        "its Wi-Fi blinked): the old link is dropped and the newcomer takes its\n"
        "place at once — same session, same pane, no reset — instead of waiting\n"
        "behind the dead link until it times out. A command cut by the drop is\n"
        "retried up to three times, three seconds apart, once the Next is back (the\n"
        "log shows retry1, retry2…); the rest of a queued copy carries on over the\n"
        "new one. Pair it with ZX Next Remote 1.2.5 or newer, whose Listener\n"
        "re-dials by itself after a lost link, and whose own n2n 'Sessions' row\n"
        "means the same thing. Off asserts that ONE Next targets this PC: two Nexts\n"
        "pointed here would evict each other, and a different Next dialing in is\n"
        "treated as the same one — leave it On whenever more than one may connect.\n"
        "Turned Off while several are seated, the next Next to dial in replaces them all.\n"
        "Read when a Next dials in, so a change applies to the next connection.\n"
        "A Classic sync (the Classic server's one-way push) is not affected. Saved to the configuration file.")
    host.settings_nextsync_sessions_checkbox.stateChanged.connect(
        lambda _s: _settings_nextsync_sessions_changed())
    _place("nextsync_sessions", host.settings_nextsync_sessions_checkbox, 0, 1, 2)

    # ── NextSync: drop a silent Next after 2 minutes (9.7.47) ──
    # On (default): a ZX Spectrum Next seated from ANOTHER machine that has
    # said nothing for zxnu_workers.NEXT_PEER_SILENCE_LIMIT (120 s) is taken
    # for gone, and Disconnect drops a silent one after NEXT_DROP_SILENCE
    # (10 s) - a Next hard-reset under a live ESP link sends no FIN, and its
    # seat used to stay for PEER_SILENCE_LIMIT (620 s). Off: such a seat
    # keeps the pre-9.7.47 620 s path with no drop (counted, since 9.7.47,
    # from the end of the last turn and past a freeze of this PC; TCP
    # keepalive and the purge of a dead seat's quits apply either way) -
    # for a CSpect (UART Replacement plugin) or another Next held paused in
    # a debugger. QLNextRemote seats keep their own 9.7.45 rule either way,
    # and a seat dialing from this PC keeps the 620 s path either way. The
    # worker reads it at every idle tick through a 0-arg hook handed over
    # by zxnu_nextsync_pane, so a flip applies at once, no restart.
    def _settings_nextsync_drop_silent_next_changed():
        on = host.settings_nextsync_drop_silent_next_checkbox.isChecked()
        configuration_dictionary[SETTING_NEXTSYNC_DROP_SILENT_NEXT] = (
            "true" if on else "false")
        save_configuration_file()

    host.settings_nextsync_drop_silent_next_checkbox = QCheckBox(
        "Drop a silent Next after 2 minutes")
    host.settings_nextsync_drop_silent_next_checkbox.setChecked(True)   # default on
    host.settings_nextsync_drop_silent_next_checkbox.setToolTip(
        "On (default): a ZX Spectrum Next seated in the Remote Explorer from another\n"
        "machine that has said nothing for 2 minutes is taken for gone, and pressing\n"
        "Disconnect on a silent one closes its seat after about 10 seconds. A Next that\n"
        "is hard-reset leaves its Wi-Fi module holding the link without a goodbye,\n"
        "so its seat used to stay for 10 minutes, shown connected.\n"
        "Off: Next seats keep the old 10-minute limit, with no Disconnect drop — use it\n"
        "while a CSpect (UART Replacement plugin) or another Next sits paused in a\n"
        "debugger, which would otherwise lose its seat ('.sync5' then has to be\n"
        "run again; ZX Next Remote dials back in by itself).\n"
        "QLNextRemote seats keep their own rule either way, and emulators dialing from\n"
        "this PC (MAME through ZX-Next-Unite) always keep the 10-minute limit.\n"
        "Applies at once. Saved to the configuration file.")
    host.settings_nextsync_drop_silent_next_checkbox.stateChanged.connect(
        lambda _s: _settings_nextsync_drop_silent_next_changed())
    _place("nextsync_drop_silent_next", host.settings_nextsync_drop_silent_next_checkbox, 0, 1, 2)

    # ── Unite! search result sort / render preference ──────────────────
    def _settings_search_sort_changed():
        data = (host.settings_search_sort_combo.currentData()
                or DEFAULT_SEARCH_SORT_MODE)
        host._search_sort_mode = data
        configuration_dictionary[SETTING_SEARCH_SORT_MODE] = data
        save_configuration_file()
        # Re-render the Unite! aggregation so the new ordering takes effect
        # immediately on any results already on screen.
        _aio = getattr(host, "_allinone_repopulate", None)
        if callable(_aio):
            try:
                _aio()
            except Exception:
                pass

    search_sort_lbl = QLabel("Gallery search sort ordering preference:")
    search_sort_lbl.setToolTip(
        "How Unite! multi-search results are ordered when rendered.\n"
        "Every mode still floats items that have a picture/screenshot to the\n"
        "top; they differ only in how the sources are arranged underneath.\n"
        "  • GetIt first class (default): GetIt catalogue items lead, then\n"
        "    ZXDB, zxArt and itch.io.\n"
        "  • Mixed: GetIt is no longer first — sources are interleaved so\n"
        "    GetIt content is scattered among the others.\n"
        "  • Classic: ZXDB and zxArt items are preferred to the top, with\n"
        "    GetIt content placed at the end."
    )
    _place("search_sort", search_sort_lbl, 0)

    host.settings_search_sort_combo = QComboBox()
    host.settings_search_sort_combo.addItem("GetIt first class (default)", SEARCH_SORT_GETIT_FIRST)
    host.settings_search_sort_combo.addItem("Mixed",   SEARCH_SORT_MIXED)
    host.settings_search_sort_combo.addItem("Classic", SEARCH_SORT_CLASSIC)
    host.settings_search_sort_combo.setToolTip(search_sort_lbl.toolTip())
    host.settings_search_sort_combo.currentIndexChanged.connect(
        lambda _i: _settings_search_sort_changed())
    _place("search_sort", host.settings_search_sort_combo, 1)

    # "Open config file" — moved here from the SD-card tab. Opens hdfg.cfg in
    # the system text editor so advanced users can hand-edit settings. Placed
    # at the bottom of the Settings tab, left-aligned so it keeps its natural
    # width rather than stretching across both columns.
    host.button_open_config_file = QPushButton("Open config file", host)
    host.button_open_config_file.clicked.connect(open_cspect_configuration_file)
    _place("open_config_file", host.button_open_config_file, 0, 1, 2, align=Qt.AlignLeft)

    grid_tab_Settings.setColumnStretch(2, 1)
    # The rows keep their natural height: on a window taller than the
    # content - Basic mode on most screens (9.7.63) - the scroll area
    # stretches the content to its viewport, and without this empty
    # trailing row the slack went to every growable row, the group
    # boxes first, whose grids then spread their rows apart (seen in
    # the first offscreen render).
    grid_tab_Settings.setRowStretch(
        max(settings_grid_row(n) for n in SETTINGS_TAB_ROWS
            if not settings_grid_group(n)) + 1, 1)
    zxnextunite_Settings_tab.setLayout(grid_tab_Settings)
    zxnextunite_Settings_tab.tab_name_private = "Settings"

    # The Settings tab has grown a lot of options; on short screens they can
    # exceed the available height. Wrap the content in a vertical scroll area
    # so it scrolls when needed. Kept transparent (no frame, translucent
    # viewport) so the animated/background image shows through like the other
    # tabs. setWidgetResizable keeps the content at the viewport width, so
    # only a vertical scrollbar appears when required.
    settings_scroll = QScrollArea(wid_inner.tab)
    settings_scroll.setWidgetResizable(True)
    settings_scroll.setFrameShape(QFrame.NoFrame)
    settings_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    settings_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
    settings_scroll.setAttribute(Qt.WA_TranslucentBackground, True)
    settings_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
    settings_scroll.setWidget(zxnextunite_Settings_tab)
    settings_scroll.viewport().setAutoFillBackground(False)
    settings_scroll.viewport().setAttribute(Qt.WA_TranslucentBackground, True)
    settings_scroll.tab_name_private = "Settings"

    host.settings_scroll = settings_scroll

    # ── Basic / Advanced (9.7.63) ─────────────────────────────────────
    # Feedback said the tab was too much. It opens in BASIC mode - the rows
    # in SETTINGS_BASIC_ROWS, the ones most people need - and the flip
    # switch at the top right, ABOVE the scroll area so it never scrolls
    # away, shows every row. The switch bar and the scroll area ride in ONE
    # page widget (host.settings_tab_page), which is what MainWindow
    # addTab's; it carries the tab's tab_name_private identity.
    #
    # A row is hidden IN PLACE: every widget the registrar put on it
    # (through nested layouts, never into a container widget - hiding the
    # container is enough, and its children keep their own state) is
    # hidden, and a QGridLayout row whose items are all hidden takes no
    # height AND no spacing (measured: four hidden rows equal a two-row
    # grid). A widget the app had ALREADY hidden for its own reason (the
    # availability-check box behind its feature flag) is left alone and
    # never re-shown by Advanced: only widgets this mode hid carry the
    # property it reads back. A group box follows its rows - hidden when
    # none of them shows. The rows' widgets are gathered HERE, after the
    # last placement; a row placed later would be missed.
    _row_widgets = {
        name: _grid_row_widgets(_grids[settings_grid_group(name)],
                                settings_grid_row(name))
        for name in SETTINGS_TAB_ROWS}
    host._settings_row_widgets = _row_widgets

    host.settings_mode_bar = QWidget(wid_inner.tab)
    host.settings_mode_bar.setAttribute(Qt.WA_TranslucentBackground, True)
    host.settings_mode_bar.setAutoFillBackground(False)
    _mode_row = QHBoxLayout(host.settings_mode_bar)
    _mode_row.setContentsMargins(9, 6, 16, 2)
    _mode_row.setSpacing(8)
    _mode_row.addStretch(1)
    host.settings_mode_basic_label = QLabel("Basic")
    host.settings_mode_switch = SettingsModeSwitch()
    host.settings_mode_advanced_label = QLabel("Advanced")
    _mode_tip = (
        "Basic shows the settings most people need; Advanced shows every\n"
        "setting, with the MAME, CSpect and RS232 ESP emulation settings\n"
        "grouped in their own boxes. Saved to the configuration file.")
    for _mode_w in (host.settings_mode_basic_label, host.settings_mode_switch,
                    host.settings_mode_advanced_label):
        _mode_w.setToolTip(_mode_tip)
    _mode_row.addWidget(host.settings_mode_basic_label)
    _mode_row.addWidget(host.settings_mode_switch)
    _mode_row.addWidget(host.settings_mode_advanced_label)

    def _settings_apply_mode(advanced):
        """Show the rows the mode allows, hide the rest; the active side's
        label goes bold (a widget style sheet, so it keeps the tab's text
        colour and follows the general font size)."""
        advanced = bool(advanced)
        for name in SETTINGS_TAB_ROWS:
            show = advanced or name in SETTINGS_BASIC_ROWS
            for w in _row_widgets[name]:
                if show:
                    if w.property(SETTINGS_MODE_HIDDEN_PROP):
                        w.setProperty(SETTINGS_MODE_HIDDEN_PROP, False)
                        w.setVisible(True)
                elif not w.isHidden():
                    w.setProperty(SETTINGS_MODE_HIDDEN_PROP, True)
                    w.setVisible(False)
        for _gkey, _gtitle, _gmembers in SETTINGS_TAB_GROUPS:
            _group_boxes[_gkey].setVisible(any(
                not w.isHidden() for m in _gmembers for w in _row_widgets[m]))
        for lbl, active in ((host.settings_mode_basic_label, not advanced),
                            (host.settings_mode_advanced_label, advanced)):
            lbl.setStyleSheet("font-weight: bold;" if active else "")
    host._settings_apply_mode = _settings_apply_mode

    def _settings_mode_toggled(on):
        configuration_dictionary[SETTING_SETTINGS_ADVANCED] = (
            "true" if on else "false")
        save_configuration_file()
        _settings_apply_mode(on)
    host.settings_mode_switch.toggled.connect(_settings_mode_toggled)

    def _settings_set_advanced(on):
        """The config restore's entry: set the switch WITHOUT saving (a
        restore must rewrite nothing), then apply the mode."""
        host.settings_mode_switch.blockSignals(True)
        host.settings_mode_switch.setChecked(bool(on))
        host.settings_mode_switch.blockSignals(False)
        _settings_apply_mode(on)
    host._settings_set_advanced = _settings_set_advanced
    _settings_apply_mode(False)         # Basic until the cfg says otherwise

    host.settings_tab_page = QWidget(wid_inner.tab)
    host.settings_tab_page.setAttribute(Qt.WA_TranslucentBackground, True)
    host.settings_tab_page.setAutoFillBackground(False)
    _page_vbox = QVBoxLayout(host.settings_tab_page)
    _page_vbox.setContentsMargins(0, 0, 0, 0)
    _page_vbox.setSpacing(0)
    _page_vbox.addWidget(host.settings_mode_bar)
    _page_vbox.addWidget(settings_scroll, 1)
    host.settings_tab_page.tab_name_private = "Settings"
    # Read back by MainWindow.__init__ right after this builder returns:
    # wid_inner.tab.addTab(host.settings_tab_page, "Settings ...").
