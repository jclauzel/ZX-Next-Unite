"""zxnu_nextsync_pane.py — the NextSync tab's widget + wiring builder.

Strangler extraction from MainWindow.__init__ (builder-function seam, see
zxnu_zxdb_pane.py): the NextSync tab's construction blob — the classic local
explorer (drive combo / filter / tree painted by ColoredFileSystemModel since
9.7.39 + DnD), sync-root row, log window and
its Classic/Pygame toggle, the Remote Explorer / Classic experience selector
tabs, the RemoteExplorerWidget + `-listen` server control block, the NextSync
HTTP bridge state + start/stop plumbing, the sync-mode radio group and the
start/cancel/progress row — now lives here as build_nextsync_pane(host, ...).

The operation layer (nextsync_* transfer/server/context-menu closures defined
earlier in __init__) is injected via keyword-only params, exactly like the
gallery panes inject theirs. Two frame-locals the rest of __init__ still reads
are handed back as host attributes and re-bound to bare locals at the call
site: nextsync_container (the tab-page assembly adds it to the NextSync grid)
and _re_try_send_folder (called from nextsync_start_server when a Remote
Explorer session is live). ``available_drives`` must stay a param (not a
module import): on non-Windows the block appends to the __init__ list without
ever rebinding it first. See CLAUDE.md and the memory
``strangler-extraction-pattern``.
"""
from __future__ import annotations

import json
import logging
import os
import platform
import threading
import time

from zxnu_i18n import current_ui_language, translate_widget_tree, ui_tr_now

from PySide6 import QtCore
from PySide6.QtCore import (Qt, QTimer, QRect, QDir, QMimeData, QUrl)
from PySide6.QtGui import (QDrag, QKeySequence)
from PySide6.QtWidgets import (QWidget, QLabel, QPushButton, QCheckBox,
    QComboBox, QLineEdit, QHBoxLayout, QVBoxLayout, QProgressBar, QTreeView,
    QFileSystemModel, QGroupBox, QRadioButton, QButtonGroup, QListWidget,
    QTabBar, QStackedWidget, QAbstractItemView, QMenu, QApplication, QSplitter,
    QInputDialog, QMessageBox)

from zxnu_http_bridge import NextSyncHttpBridge, QueueBridgeHost, TokenAsk
from zxnu_network import detect_local_ipv4
# ColoredFileSystemModel + HostItemColors paint the Classic sync tree like
# the other two local trees (9.7.39). Same import direction as the line
# already here, so no cycle and nothing new to declare in pyproject.
from zxnu_remote_explorer import (ColoredFileSystemModel, HostItemColors,
                                  RemoteExplorerWidget, _norm_remote_dir)
from zxnu_config import *
from zxnu_api import *
from zxnu_gallery import *
from zxnu_media import *
from zxnu_workers import *


def dot_update_toast_title(brand):
    """The toast title of an ("update_dot", …) verdict, by the BRAND the
    worker's dot_update signal carries: the .sync5 dot, a ZX Next Remote
    .nex, or (the third brand) the QLNextRemote job of a Sinclair QL seat.
    A plain function so the test suite can pin the three without building
    the pane; the title is translated by _show_toast's chokepoint."""
    if brand == "ZXNextRemote":
        return "ZX Next Remote update"
    if brand == "QLNextRemote":
        return "QLNextRemote update"
    return "Remote .sync5 update"


def build_nextsync_pane(
    host,
    *,
    configuration_dictionary,
    save_configuration_file,
    available_drives,
    list_windows_drives,
    set_treeview_properties,
    add_nextsync_log_window,
    apply_file_extension_filter_nextsync,
    nextsync_update_root_drive,
    on_nextsync_file_explorer_path_edited,
    nextsync_on_treeview_context_menu,
    nextsync_on_treeview_double_clicked,
    nextsync_rename_explorer_item,
    nextsync_delete_explorer_item,
    nextsync_import_external_paths,
    nextsync_refresh_explorer,
    nextsync_start_server,
    nextsync_cancel_server_job,
    nextsync_perform_checks_and_prepare_server_start,
    nextsync_hide_start_cancel_buttons,
    nextsync_sync_mode_changed,
    nextsync_slowtransfer_checkbox_statechanged,
    nextsync_create_syncingore_button,
    nextsync_delete_syncingore_button,
    nextsync_delete_syncpoint_button,
    _nextsync_on_set_syncroot_clicked,
    _nextsync_explorer_copy_selection,
    _nextsync_explorer_paste_target_dir,
    _explorer_paste_into_local,
):
    """Build the NextSync tab: classic explorer, log, Remote Explorer, bridge."""
    nextsync_container = QWidget()
    nextsync_container.setLayout(host.nextsync_form)

    host.nextsync_log_and_sync_buttons_container = QWidget()
    host.nextsync_container_log_and_sync_buttons = QVBoxLayout()

    host.nextsync_container_log_and_sync_buttons.setAlignment(Qt.AlignTop)
    # No top margin: the form above already sets the distance from the mode
    # tabs, and a second 9 px here was half of the dead band under them.
    _m = host.nextsync_container_log_and_sync_buttons.contentsMargins()
    host.nextsync_container_log_and_sync_buttons.setContentsMargins(
        _m.left(), 0, _m.right(), _m.bottom())
    host.nextsync_log_and_sync_buttons_container.setLayout(host.nextsync_container_log_and_sync_buttons)


    host.nextsync_fileexplorer_and_buttons_container = QWidget()
    host.nextsync_container_fileexplorer_and_buttons_buttons = QVBoxLayout()

    host.nextsync_container_fileexplorer_and_buttons_buttons.setAlignment(Qt.AlignTop)
    # No margins, the same as the log container it sits beside. Left the
    # style default (9 px on every side), this column indented the Classic
    # sync tree 9 px further in than the drive combo naming it, so the
    # explorer read as offset from its own switcher (reported) — and 9 px
    # lower than the log pane opposite. Pinned explicitly: a QLayout with no
    # parent widget yet reports (0,0,0,0), and the style's 9 px only arrives
    # on setLayout() below, so this has to be set rather than adjusted.
    host.nextsync_container_fileexplorer_and_buttons_buttons.setContentsMargins(
        0, 0, 0, 0)
    host.nextsync_fileexplorer_and_buttons_container.setLayout(host.nextsync_container_fileexplorer_and_buttons_buttons)

    # Add Disk drive selection
    host.nextsync_diskdrive = QComboBox()

    if platform.system() == "Windows":

        available_drives = list_windows_drives()

        for letter in available_drives:
             host.nextsync_diskdrive.addItem(letter)

        host.nextsync_diskdrive.show()

        host.horizontal10.addWidget(host.nextsync_diskdrive)
        host.nextsync_diskdrive.activated.connect(nextsync_update_root_drive)
    else:
        available_drives.append('/')
        host.nextsync_diskdrive.setVisible(False)


    # Add Filter
    host.nextsync_filterlabel = QLabel()
    host.nextsync_filterlabel.setText("Search: ")

    host.horizontal10.addWidget(host.nextsync_filterlabel)

    host.nextsync_filtertext = QLineEdit()
    host.nextsync_filtertext.setPlaceholderText("Filter by name...")
    host.nextsync_filtertext.textChanged.connect(apply_file_extension_filter_nextsync)
    host.nextsync_filtertext.setMinimumWidth(FILTER_TEXT_WIDTH + 400)
    host.nextsync_filtertext.setMaximumWidth(FILTER_TEXT_WIDTH + 400)

    host.horizontal10.addWidget(host.nextsync_filtertext)
    # The trailing stretch the SD Card tab's twin row has always had (its
    # horizontal2). Without it this QHBoxLayout had no stretchable item, so
    # Qt handed every spare pixel to the widgets themselves: the drive combo
    # ballooned across most of the window and the filter box was pushed to
    # the far right, a screen away from the "Search:" label naming it
    # (reported). One stretch pins the three together on the left at their
    # natural sizes and parks the slack on the right.
    host.horizontal10.addStretch(1)


    host.nextsync_form.addRow(host.horizontal10)
    # Row index of the classic drive/filter bar, so the Remote Explorer view
    # can take the whole row OUT of the layout (setRowVisible, Qt 6.4+)
    # rather than merely hiding its widgets: a row emptied by hiding is
    # zero-height but still collects the form's vertical spacing.
    host._nextsync_classic_bar_row = host.nextsync_form.rowCount() - 1

    # The band under the "Remote Explorer / Classic sync" tabs was 30 px of
    # nothing (reported): the tab page's grid spacing, then this form's top
    # margin, then the empty classic-bar row's spacing, then the inner
    # container's top margin — four paddings stacked where one is enough.
    # The mode tabs are the separator, so the content starts right under
    # them, the way the SD Card tab's image row starts under its tab bar.
    _m = host.nextsync_form.contentsMargins()
    host.nextsync_form.setContentsMargins(_m.left(), 0, _m.right(), _m.bottom())

    host.nextsync_treeview = QTreeView()

    # PAINTED LIKE THE OTHER TWO LOCAL TREES (9.7.39). This was a plain
    # QFileSystemModel, and that was the whole difference between this tree
    # and the SD Card Utility's local pane / the Remote Explorer's: the OS's
    # own localised Size ("36,76 Kio", "508 octets"), its Type descriptions
    # ("File Fold...", "text/plain"), its locale date order - and no item
    # colours at all, because the colours ARE ColoredFileSystemModel's
    # ForegroundRole, not styling laid over it. Sharing the class gets all
    # four back at once and means the three trees cannot drift apart.
    #
    # The colours are read LIVE off the host (HostItemColors): this tree is
    # built long before load_configuration_file runs, and Settings REBINDS
    # host.img_color_* rather than mutating them, so a snapshot would show
    # the defaults for good. Naming quirk worth knowing before touching any
    # of this: host.nextsync_filesystem_model is the SOURCE model and
    # host.nextsync_model is the DotDotFirstProxyModel over it. Unparented,
    # exactly as the plain model was, so its lifetime and teardown order do
    # not change: the host attribute is what keeps it alive.
    host.nextsync_filesystem_model = ColoredFileSystemModel(
        HostItemColors(host))

    host.nextsync_filesystem_model.setRootPath('/')
    host.nextsync_filesystem_model.setFilter(~QDir.NoDotAndDotDot | QDir.NoDot)
    host.nextsync_filesystem_model.sort(0, Qt.AscendingOrder)


    host.nextsync_model = DotDotFirstProxyModel(recursiveFilteringEnabled = True, filterRole = QFileSystemModel.FileNameRole)
    host.nextsync_model.setSourceModel(host.nextsync_filesystem_model)
    host.nextsync_model.setSortCaseSensitivity(QtCore.Qt.CaseInsensitive)
    host.nextsync_model.setDynamicSortFilter(True)

    host.nextsync_treeview.setModel(host.nextsync_model)
    host.nextsync_treeview.setSortingEnabled(True)
    root_tree_at(host.nextsync_treeview, host.nextsync_model,
                 host.nextsync_filesystem_model, available_drives[0])
    host.nextsync_model.sort(0, QtCore.Qt.AscendingOrder)

    host.nextsync_treeview.show()
    host.nextsync_treeview.setColumnWidth(0, 250)
    # Name / Type / Size / Modified, like the other two local trees -
    # QFileSystemModel's native order is Name(0), Size(1), Type(2),
    # Modified(3), so swap Size and Type visually. MUST come after
    # setModel(): with no model the header has no sections and this is a
    # silent no-op.
    #
    # VISUAL ONLY. swapSections moves the header's visual<->logical mapping
    # and nothing else, so every logical index used against this tree -
    # selectedRows(0) in the shared clipboard, set_treeview_properties'
    # sortByColumn(0), and every indexAt -> mapToSource -> fileName /
    # filePath / isDir read below and in zxnu_nextsync_ops (which answer the
    # same for any column of a row) - keeps meaning what it meant. Unlike
    # the SD pane this tree persists no column widths, so there is nothing
    # saved to migrate either.
    host.nextsync_treeview.header().swapSections(1, 2)
    host.nextsync_treeview.setColumnWidth(3, 130)
    # No in-place editing, and uniform rows, matching the other two local
    # trees. A safeguard, not a fix: QFileSystemModel is read-only by
    # default, so no editor opens today. Rename is F2, which the key handler
    # below catches before QTreeView's own edit trigger sees it, or the
    # context menu's Rename (nextsync_on_treeview_context_menu); both end in
    # nextsync_rename_explorer_item's input dialog, never an in-place editor.
    host.nextsync_treeview.setEditTriggers(QAbstractItemView.NoEditTriggers)
    host.nextsync_treeview.setUniformRowHeights(True)
    # Ctrl + mouse-wheel zooms the item font (9.7.39), exactly as on the
    # SD Card and Remote Explorer trees: one point per notch, clamped, a
    # plain wheel still scrolls. Every applied change persists at once; the
    # restore half runs in load_configuration_file beside the SD Card pair,
    # because this tree - unlike the lazily-built Remote Explorer - already
    # exists by then.
    def _nextsync_tree_font_persist(pt):
        configuration_dictionary[SETTING_NEXTSYNC_TREE_FONT] = str(pt)
        save_configuration_file()
    bind_tree_font_zoom(host.nextsync_treeview, _nextsync_tree_font_persist)

    host.nextsync_treeview.doubleClicked.connect(nextsync_on_treeview_double_clicked)
    host.nextsync_treeview.setContextMenuPolicy(Qt.CustomContextMenu)
    host.nextsync_treeview.customContextMenuRequested.connect(nextsync_on_treeview_context_menu)

    def _nextsync_tree_key_press(event):
        # Ctrl+C / Ctrl+X / Ctrl+V copy, cut & paste via the shared clipboard.
        if event.matches(QKeySequence.StandardKey.Copy):
            _nextsync_explorer_copy_selection()
            return
        if event.matches(QKeySequence.StandardKey.Cut):
            _nextsync_explorer_copy_selection(mode="cut")
            return
        if event.matches(QKeySequence.StandardKey.Paste):
            _explorer_paste_into_local(_nextsync_explorer_paste_target_dir(),
                                       nextsync_refresh_explorer, add_nextsync_log_window)
            return
        # Delete key / F2 mirror the context-menu "Delete" / "Rename" actions.
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_F2):
            ix = host.nextsync_treeview.currentIndex()
            if ix.isValid():
                source_ix = host.nextsync_model.mapToSource(ix)
                name = host.nextsync_filesystem_model.fileName(source_ix)
                if name != "..":
                    file_path = host.nextsync_filesystem_model.filePath(source_ix)
                    is_dir = host.nextsync_filesystem_model.isDir(source_ix)
                    if event.key() == Qt.Key.Key_Delete:
                        nextsync_delete_explorer_item(file_path, name, is_dir)
                    else:
                        nextsync_rename_explorer_item(file_path, name, is_dir)
                    return
        QTreeView.keyPressEvent(host.nextsync_treeview, event)

    host.nextsync_treeview.keyPressEvent = _nextsync_tree_key_press

    # --- Drag & drop into the NextSync (classic) local explorer ---------
    # Dropping files/folders from the OS file manager onto the explorer
    # imports (copies) them into the folder the drop lands on (its parent
    # if the item is a file), or the current root when dropped on empty
    # space. Dragging WITHIN the explorer works the same way, mirroring
    # the Remote Explorer's local pane: the dragged file/folder is COPIED
    # into the folder it is dropped on, and dropping it back into its own
    # folder is a no-op (a deliberate duplicate is Copy/Paste's job, never
    # a drag's side effect).
    #
    # 9.7.39 swapped the MODEL under this tree; these drop handlers did not
    # change: they are assigned to the VIEW, so the painted model rides under
    # them unchanged. (The same release gave the tree its own copy-only
    # startDrag and fixed the register_drag_view order - both further down.)
    # Offscreen phase 4 drives the drop paths below through Qt's real event
    # delivery: empty space, a folder row, a file row inside an expanded
    # subfolder, the ".." row, an intra-tree copy, the same-folder no-op, a
    # drag of non-local URLs and one carrying no URLs at all.
    def _nextsync_drop_target_dir(pos):
        index = host.nextsync_treeview.indexAt(pos)
        if index.isValid():
            source_ix = host.nextsync_model.mapToSource(index)
            if host.nextsync_filesystem_model.fileName(source_ix) != "..":
                path = host.nextsync_filesystem_model.filePath(source_ix)
                if host.nextsync_filesystem_model.isDir(source_ix):
                    return path
                return os.path.dirname(path)
        # Fall back to the directory currently shown at the tree root.
        root_src = host.nextsync_model.mapToSource(host.nextsync_treeview.rootIndex())
        return host.nextsync_filesystem_model.filePath(root_src)

    def _nextsync_drag_enter(event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def _nextsync_drag_move(event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def _nextsync_drop(event):
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        paths = [u.toLocalFile() for u in event.mimeData().urls()
                 if u.isLocalFile() and u.toLocalFile()]
        if not paths:
            event.ignore()
            return
        dest_dir = _nextsync_drop_target_dir(event.position().toPoint())
        if event.source() is host.nextsync_treeview:
            # Intra-explorer drag: dropping an item into the folder it is
            # already in is a no-op, not a "-(copy)" duplicate. (Importing
            # a folder into itself is guarded inside the import helper.)
            dest_abs = os.path.normcase(os.path.abspath(dest_dir))
            paths = [p for p in paths
                     if os.path.normcase(os.path.abspath(
                         os.path.dirname(p.rstrip("/\\")))) != dest_abs]
            if not paths:
                event.ignore()
                return
        event.acceptProposedAction()
        nextsync_import_external_paths(paths, dest_dir)

    # Drag OUT: this tree's own drag start (9.7.39), like the other four
    # explorer views. Until now it ran Qt's DEFAULT startDrag, which did two
    # things the others never do: it offered the model's Copy|Move|Link, so
    # a drop on a Windows Explorer folder on the SAME drive could be carried
    # out as a MOVE - silently taking the file out of the sync root - and it
    # did not skip the ".." row, whose URL "<dir>/.." names the PARENT
    # folder, so a drop target would copy that whole folder. Only real
    # selected rows travel, and only as a copy. The intra-tree no-op above
    # still recognises the drag as its own: a QDrag's source is its parent.
    def _nextsync_drag_paths():
        # Rows ON SCREEN only (9.7.42, tree_row_on_screen): the selection
        # survives a re-root, and a Ctrl-press on a visible row keeps it.
        paths = []
        for ix in host.nextsync_treeview.selectionModel().selectedRows(0):
            if not tree_row_on_screen(host.nextsync_treeview, ix):
                continue
            source_ix = host.nextsync_model.mapToSource(ix)
            if host.nextsync_filesystem_model.fileName(source_ix) == "..":
                continue
            paths.append(host.nextsync_filesystem_model.filePath(source_ix))
        return paths

    def _nextsync_start_drag(supported_actions):
        paths = _nextsync_drag_paths()
        if not paths:
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(p) for p in paths])
        drag = QDrag(host.nextsync_treeview)
        drag.setMimeData(mime)
        drag.exec(Qt.CopyAction)

    host.nextsync_treeview.setAcceptDrops(True)
    host.nextsync_treeview.setDragDropMode(QAbstractItemView.DragDrop)
    # AFTER setDragDropMode, never before (9.7.39): setDragDropMode(DragDrop)
    # calls setDragEnabled(True) itself, so the other order silently undid
    # the startup disarm on this tree from 9.7.29 on. See register_drag_view.
    register_drag_view(host.nextsync_treeview)   # armed after startup (9.7.29)
    # Kept for parity with the other trees. It decided the proposed action
    # while this tree ran Qt's default startDrag (the one reader of it, with
    # the base dragMove/drop this tree replaces); since 9.7.39 the tree's own
    # startDrag offers CopyAction only, so no drag from here can propose a
    # move with or without it.
    host.nextsync_treeview.setDefaultDropAction(Qt.CopyAction)
    host.nextsync_treeview.setDropIndicatorShown(True)
    host.nextsync_treeview.dragEnterEvent = _nextsync_drag_enter
    host.nextsync_treeview.dragMoveEvent = _nextsync_drag_move
    host.nextsync_treeview.dropEvent = _nextsync_drop
    host.nextsync_treeview.startDrag = _nextsync_start_drag

    set_treeview_properties()

    host.nextsync_container_fileexplorer_and_buttons_buttons.addWidget(host.nextsync_treeview)

    # Sync-root box + "Set current folder as new sync root folder" button.
    # The box shows the committed Classic sync root; it no longer follows
    # clicks in the explorer above (navigating and choosing the sync root
    # are separate actions). The button appears only while browsing a
    # different folder than the sync root and asks for confirmation before
    # committing.

    host.nextsync_file_explorer_path = QLineEdit()
    host.nextsync_file_explorer_path.setText("-")
    host.nextsync_file_explorer_path.setPlaceholderText("Sync root folder...")
    host.nextsync_file_explorer_path.setToolTip(
        "Sync root: the folder the Classic NextSync server syncs from.\n"
        "Type a folder path here, or navigate the explorer above and press\n"
        "'Set current folder as new sync root folder'.")
    host.nextsync_file_explorer_path.editingFinished.connect(on_nextsync_file_explorer_path_edited)

    host.nextsync_set_syncroot_button = QPushButton("Set current folder as new sync root folder", host)
    host.nextsync_set_syncroot_button.setToolTip(
        "Make the folder currently shown in the explorer above the new sync root.")
    host.nextsync_set_syncroot_button.clicked.connect(_nextsync_on_set_syncroot_clicked)
    host.nextsync_set_syncroot_button.setVisible(False)

    host.nextsync_syncroot_row = QHBoxLayout()
    host.nextsync_syncroot_row.setContentsMargins(0, 0, 0, 0)
    host.nextsync_syncroot_row.addWidget(host.nextsync_file_explorer_path, 1)
    host.nextsync_syncroot_row.addWidget(host.nextsync_set_syncroot_button)

    # Green "pick me" pulse while the set-sync-root offer is on screen — the
    # same treatment as the Remote Explorer start-button pulses below, so the
    # suggested next step is always the one that glows. Driven by
    # _nextsync_update_set_syncroot_button in the monolith, which owns the
    # button's visibility.
    host._nextsync_syncroot_pulse_timer = None

    def _nextsync_syncroot_pulse_set(on):
        if not on:
            if host._nextsync_syncroot_pulse_timer is not None:
                host._nextsync_syncroot_pulse_timer.stop()
                host._nextsync_syncroot_pulse_timer = None
            try:
                host.nextsync_set_syncroot_button.setStyleSheet("")
            except RuntimeError:
                pass
            return
        if host._nextsync_syncroot_pulse_timer is not None:
            return                       # already pulsing
        steps = 22
        phase = {"n": 0}
        r, g, b, fg = 46, 204, 113, "#eafff0"

        def _tick():
            phase["n"] = (phase["n"] + 1) % (2 * steps)
            pos = phase["n"]
            tri = pos / steps if pos <= steps else (2 * steps - pos) / steps
            a = int(70 + 150 * tri)
            try:
                host.nextsync_set_syncroot_button.setStyleSheet(
                    "QPushButton { color: %s; font-weight: bold;"
                    " padding: 4px 10px; border-radius: 6px;"
                    " background-color: rgba(%d,%d,%d,%d);"
                    " border: 1px solid rgba(%d,%d,%d,%d); }" % (
                        fg, r, g, b, a, r, g, b, min(a + 60, 255)))
            except RuntimeError:
                pass
        timer = QTimer(host)
        timer.setInterval(55)
        timer.timeout.connect(_tick)
        timer.start()
        host._nextsync_syncroot_pulse_timer = timer
    host._nextsync_syncroot_pulse_set = _nextsync_syncroot_pulse_set
    host.nextsync_container_fileexplorer_and_buttons_buttons.addLayout(host.nextsync_syncroot_row)


    host.horizontal12.addWidget(host.nextsync_fileexplorer_and_buttons_container)


    host.nextsync_button_create_syncignore = QPushButton("Create SyncIgnore File", host)
    host.nextsync_button_create_syncignore.setText("Create SyncIgnore File")
    host.nextsync_button_create_syncignore.clicked.connect(nextsync_create_syncingore_button)
    host.nextsync_button_create_syncignore.setVisible(False)

    host.nextsync_container_fileexplorer_and_buttons_buttons.addWidget(host.nextsync_button_create_syncignore)

    host.nextsync_button_delete_syncignore = QPushButton("Delete SyncIgnore File", host)
    host.nextsync_button_delete_syncignore.setText("Delete SyncIgnore File")
    host.nextsync_button_delete_syncignore.clicked.connect(nextsync_delete_syncingore_button)
    host.nextsync_button_delete_syncignore.setVisible(False)

    host.nextsync_container_fileexplorer_and_buttons_buttons.addWidget(host.nextsync_button_delete_syncignore)

    host.nextsync_button_delete_syncpointfile = QPushButton("Delete SyncPoint File", host)
    host.nextsync_button_delete_syncpointfile.setText("Delete SyncPoint File")
    host.nextsync_button_delete_syncpointfile.clicked.connect(nextsync_delete_syncpoint_button)
    host.nextsync_button_delete_syncpointfile.setVisible(False)

    host.nextsync_container_fileexplorer_and_buttons_buttons.addWidget(host.nextsync_button_delete_syncpointfile)

    host.nextsync_form.addRow(host.horizontal12)


    # Add NextSync Log Window

    host.nextsync_log = QListWidget(host)
    host.nextsync_log.setMinimumHeight(NEXTSYNC_UI_HEIGTH)
    #self.nextsync_log.setMaximumHeight(NEXTSYNC_UI_HEIGTH)

    # Same welcome banner the SD Card log opens with, as the first line.
    add_nextsync_log_window(WELCOME_BANNER)

    # Classic / Pygame toggle for the log window (mirrors the Unite! tab).
    # Pygame is optional: the button stays disabled with an install hint when
    # pygame-ce is missing. When on, the log becomes a retro 8-bit display —
    # the animated $/£/€ starfield with green Consolas text (see
    # zxnu_pygame.RetroLogWidget).
    host._nextsync_retro_log = None
    host._nextsync_pygame_on = False
    if not hasattr(host, "_nextsync_pygame_anim"):
        host._nextsync_pygame_anim = True

    host.nextsync_pygame_button = QPushButton("🎮 Retro")
    host.nextsync_pygame_button.setCheckable(True)
    host.nextsync_pygame_button.setToolTip(
        "Switch the NextSync log window to a retro 8-bit pygame display:\n"
        "an animated starfield with green Consolas text.\n"
        "Requires the optional 'pygame-ce' package.")
    host.nextsync_container_log_and_sync_buttons.addWidget(host.nextsync_pygame_button)

    # The merged Transfer tools tab's experience selector. It began as two
    # tabs replacing a checkable "Remote Explorer" toggle button, and took a
    # third in 9.7.38 when the SD Card Utility stopped being a main tab of
    # its own:
    #   TRANSFER_SUBTAB_SDCARD  "SD Card Utility" - the whole former
    #       "TOOL: SD Card Utility" tab, shown as page 0 of
    #       host.transfer_stack (assembled in zxnu_main).
    #   TRANSFER_SUBTAB_REMOTE  "Remote Explorer" - flips the log window into
    #       a dual-pane local <-> Next file explorer driven by
    #       ".sync5 -listen" (built lazily the first time it is shown).
    #   TRANSFER_SUBTAB_CLASSIC "Legacy NextSync" - the traditional one-way
    #       NextSync push (PC -> Next). Titled "Classic sync" until 9.7.80,
    #       which also HIDES it unless Settings -> "Enable legacy NextSync
    #       tab" is on (_legacy_nextsync_tab_set_visible, further down).
    # Two settings are persisted, and they mean different things ON PURPOSE:
    # SETTING_TRANSFER_SUBTAB is which of the three is open, while
    # SETTING_NEXTSYNC_REMOTE_EXPLORER stays exactly what it always was -
    # which NextSync experience to return to - so a user parked on the SD
    # Card page still comes back to the one they chose. currentChanged drives
    # the stack, the persist and the same show/hide logic the toggle button
    # used to (connected below, once the mode widgets exist).
    #
    # The attribute keeps its historical `nextsync_mode_tabs` name although
    # it is no longer only about NextSync: five modules, the offscreen UI
    # suite and extra/tour_capture.py address it by that name, and renaming
    # it would have been the largest and least interesting part of the merge.
    host.nextsync_mode_tabs = QTabBar(host)
    host.nextsync_mode_tabs.setExpanding(False)
    host.nextsync_mode_tabs.addTab("💾 SD Card Utility")  # ..._SDCARD
    # "(NextSync)" since 9.7.84 (Julien): the tab says which protocol it is.
    host.nextsync_mode_tabs.addTab("🗂 Remote Explorer (NextSync)")  # ..._REMOTE
    host.nextsync_mode_tabs.addTab(TRANSFER_SUBTAB_LEGACY_TITLE)  # ..._CLASSIC
    host.nextsync_mode_tabs.setToolTip(
        "SD Card Utility: mount an HDF/IMG disk image and move files in and out of it.\n"
        "Remote Explorer: a dual-pane file explorer (local <-> Next).\n"
        "Run '.sync5' on your Next, then transfer files with ->: / :<-,\n"
        "drag & drop, or the right-click menu (New Folder / Rename / Delete).\n"
        "Legacy NextSync: the traditional one-way NextSync push (PC -> Next),\n"
        "shown only while Settings -> 'Enable legacy NextSync tab' is on.")
    # Built on the Legacy tab (the historical default, and the state the
    # controls below are built in); load_configuration_file then restores the
    # SD Card page or the Remote Explorer - and, since 9.7.80, hides this tab
    # and moves to the Remote Explorer unless the legacy setting is on, on a
    # first run included. Set before currentChanged is connected so it does
    # not fire the handler while the mode widgets are still being
    # constructed. The tab is NOT hidden here: hiding the current tab makes
    # Qt pick another one on the spot, before the views it would show exist.
    host.nextsync_mode_tabs.setCurrentIndex(TRANSFER_SUBTAB_CLASSIC)
    # Placed at the very top of the Transfer tools tab page (added to
    # grid_tab_transfer in zxnu_main), so it sits right under the main tab
    # strip and spans the full width, rather than being buried in the log
    # column.

    # Stack: page 0 = the classic list log, page 1 = the retro pygame log
    # (built lazily the first time the user switches it on).
    host.nextsync_log_stack = QStackedWidget(host)
    host.nextsync_log_stack.setMinimumHeight(NEXTSYNC_UI_HEIGTH)
    host.nextsync_log_stack.addWidget(host.nextsync_log)
    host.nextsync_container_log_and_sync_buttons.addWidget(host.nextsync_log_stack)

    # --- remote file explorer (dual-pane) ------------------------------
    host._re_widget = None
    host._re_thread = None
    host._re_stop = None
    host._re_queue = None
    host._re_sig = None
    host._re_mini_log = None       # Remote Explorer mini log (list side)
    host._re_mini_retro = None     # ...and its lazy retro sibling
    host._re_mini_stack = None
    host._re_container = None      # RE widget + mini log, one stack entry
    host._re_running = False
    host._re_pulse_timer = None            # green "running" pulse (play label)
    host._re_start_btn_pulse_timer = None  # yellow "start me" pulse (start button)
    # The Remote Explorer's chosen local "sync root". "" until the user picks
    # a folder in its left file explorer; the 'Start Remote Explorer
    # NextSync server' button
    # stays disabled (with a prompt) until then. Mirrored from the widget via
    # _re_on_sync_root_changed.
    host._re_sync_root = ""

    def _re_enqueue(cmd):
        if host._re_queue is not None:
            host._re_queue.put(cmd)

    def _re_drain():
        # Remove every still-queued command (used by the explorer's Cancel to
        # stop after the in-flight transfer). Returns how many were dropped —
        # the widget COUNTS them as reported, so anything dropped here must be
        # in the number or its operation ends one step short.
        # A link-loss retry the worker holds (9.7.20) goes with them: it is
        # part of the operation being cancelled, and left in place it would
        # resurrect that transfer when the Next dials back in. It counts too:
        # it was popped from the queue long ago and its ONE report is still
        # owed, so dropping it uncounted left the cancel waiting out the full
        # 60 s grace (RE_CANCEL_GRACE_MS) instead of ending at once.
        n = 1 if host._re_control.pop('retry', None) is not None else 0
        q = host._re_queue
        if q is not None:
            while True:
                try:
                    q.get_nowait()
                    n += 1
                except Exception:   # queue.Empty (or anything) -> stop
                    break
        return n

    # ---- NextSync HTTP bridge (Settings → "Enable NextSync HTTP bridge").
    # A Flask web server (zxnu_http_bridge) that republishes the -listen
    # session as HTTP routes, so a Next running the .http dot command (or
    # curl / a browser) can drive the connected Next's file system. The
    # bridge's commands ride the same worker queue as the Remote Explorer,
    # carrying a BridgeReply the worker fills INSTEAD of emitting signals —
    # so bridge traffic never touches the Remote Explorer panes.
    host._re_bridge = None
    # Live session state for the bridge's /status route, maintained from
    # the worker's signals with DirectConnection (plain field writes from
    # the worker thread — no Qt event loop involvement needed).
    host._re_bridge_state = {"connected": False, "current": "", "drives": None}
    # The worker's control surface, ONE dict for the whole app run: the
    # worker seeds its sid counter from control['seq'] (so sids never
    # restart across the routine last-Next-leaves/relisten cycle — a stale
    # HTTP session id must mean "gone", never "another machine") and
    # installs 'roster'/'enqueue_to'/'max_peers' for the bridge's
    # session-targeted routes each time it starts.
    host._re_control = {"seq": 0}

    def _re_bridge_make_cmd(op, a1, a2, reply):
        # Canonical bridge op -> the worker's command-tuple dialect, with
        # the reply sink riding as the LAST element.
        if op == "ls":
            return ("ls", a1, reply)
        if op == "get":
            return ("get", a1, a2, reply)          # a2 = bridge temp dir
        if op == "put":
            return ("put", a2, a1, reply)          # worker: (local, remote)
        if op in ("mkdir", "rmdir", "rm", "rmtree"):
            return (op, a1, reply)
        if op == "ren":
            return ("rename", a1, a2, reply)
        if op == "rcpy":
            return ("rcpy", a1, a2, reply)
        if op == "rfsize":
            return ("fsize", a1, reply)
        if op == "free":
            return ("free", a1, reply)
        if op == "drives":
            return ("drives", reply)
        if op == "version":
            return ("version", reply)
        if op == "crc":
            return ("crc", a1, reply)
        if op == "forceexit":
            # The dot leaves -listen and exits to BASIC; ZX Next Remote
            # 0.9.47+ reads the marker and exits its application too
            # (older builds just leave the session, as they always did).
            return ("quit_app", reply)
        return None

    def _re_bridge_enqueue(cmd):
        q = host._re_queue
        if q is None or not host._re_running:
            return False
        q.put(cmd)
        return True

    def _re_bridge_session_state():
        st = host._re_bridge_state
        return {"listening": bool(host._re_running),
                "connected": bool(st["connected"]),
                "current": st["current"] or "",
                "drives": list(st["drives"]) if st["drives"] else None}

    def _re_bridge_sessions():
        # Roster snapshot for GET /sessions: worker sids + addresses,
        # decorated with the same address-keyed friendly names the Remote
        # Explorer combo shows. Reading the name map from an HTTP thread is
        # safe: it is a plain dict-backed config read, never written here.
        roster = host._re_control.get('roster')
        active, plist = roster() if roster is not None else (None, [])
        if not host._re_running:
            active, plist = None, []
        # max_peers straight from the setting (9.7.20): the worker reads
        # the same toggle per dial, so this is what the NEXT dialer meets —
        # control['max_peers'] would lag a Settings flip until that dial,
        # and /sessions must never promise four seats a single-seat server
        # is about to refuse (or one seat a four-seat server will exceed).
        return (active,
                [(sid, addr, _re_machine_name_for(addr) or "")
                 for sid, addr in plist],
                RE_MAX_PEERS if nextsync_sessions_enabled(
                    configuration_dictionary) else 1)

    def _re_emulator_launchers():
        # The Remote Explorer's left-hand strip. The rule itself lives in
        # zxnu_workers.emulator_launch_entries, shared with the SD Card
        # tab's identical strip so the two can never disagree.
        return emulator_launch_entries(host)

    def _re_refresh_emulators():
        # Detection is not a signal in this app: it changes when the
        # startup scan lands, when an itch.io install/uninstall finishes,
        # when MAME is installed in-app and when the Flatpak toggle flips.
        # Each of those calls this; the widget also refreshes on show, so
        # a missed notification costs a stale strip only while it is
        # hidden. Safe before the (lazily built) widget exists.
        _w = host._re_widget
        if _w is None:
            return
        try:
            _w.refresh_emulator_strip()
        except RuntimeError:
            pass                      # widget torn down mid-shutdown
    host._re_refresh_emulators = _re_refresh_emulators

    def _re_bridge_forget_idents():
        # Every roster event drops the bridge's per-seat ident cache
        # (9.7.20): a Next dialing back in under Sessions Off keeps its sid,
        # so the key alone cannot tell the returning build from the one
        # that left. Safe before the bridge exists or after it stopped.
        b = host._re_bridge
        if b is None:
            return
        try:
            b.forget_idents()
        except Exception:                                    # noqa: BLE001
            logging.exception("HTTP bridge: forget_idents failed")
    host._re_bridge_forget_idents = _re_bridge_forget_idents

    def _re_bridge_body_at():
        # 9.7.47: the worker's bridge_xfer_at hook - when the bridge last
        # moved a client's HTTP body over the air (now while one moves),
        # so a Controller's paste holds the idle Wi-Fi Next seats it may
        # starve on the 620 s path. None before the bridge exists or
        # after it stopped; anything it raises reaches the worker, which
        # counts it as moving (held) and logs it once.
        b = host._re_bridge
        if b is None:
            return None
        return b.body_moving_at()
    host._re_bridge_body_at = _re_bridge_body_at

    def _re_bridge_enqueue_to(sid, cmd):
        # Targeted delivery for ?session=N — the session's own queue, the
        # baton untouched. The worker's closure validates sid under its
        # roster lock; False (gone / not running) maps to HTTP 410.
        fn = host._re_control.get('enqueue_to')
        if fn is None or not host._re_running:
            return False
        return bool(fn(sid, cmd))
    # The bridge host contract as plain callables (9.7.57), for a SECOND
    # consumer of the -listen worker: the MCP server (zxnu_mcp_ops) builds
    # its own BridgeReply commands from exactly these, so an agent's traffic
    # is as silent to the Remote Explorer pane as the HTTP bridge's, and the
    # two can never disagree on the command dialect or the roster.
    host._re_bridge_callables = {
        "enqueue": _re_bridge_enqueue,
        "make_cmd": _re_bridge_make_cmd,
        "state": _re_bridge_session_state,
        "sessions": _re_bridge_sessions,
        "enqueue_to": _re_bridge_enqueue_to,
    }

    def _re_drop_silent(sid):
        # 9.7.45: Disconnect's second half - mark seat `sid` so a SILENT
        # QLNextRemote seat (a reset QL core whose ESP still holds the
        # link) ends now instead of after its silence limit; since 9.7.47
        # a silent ZX Spectrum Next dialing from another machine too (a
        # hard-reset Next leaves its ESP holding the link the same way),
        # while Settings → "Drop a silent Next after 2 minutes" is on. The
        # worker's session decides on its own ident and silence; every
        # other seat ignores the mark. False when the server is not
        # running or the sid has left - same shape as the targeted enqueue
        # above.
        fn = host._re_control.get('drop_silent')
        if fn is None or not host._re_running:
            return False
        return bool(fn(sid))

    def _re_seat_updating(sid):
        # 9.7.89: is an update running on seat `sid`, or queued for it? The
        # widget asks before it queues another (the worker's
        # control['updating']). False when the server is not running.
        fn = host._re_control.get('updating')
        if fn is None or not host._re_running:
            return False
        return bool(fn(sid))

    def _re_cancel_xfer():
        # 9.7.73: Cancel's second half - the worker's session ends the pane
        # put or get in flight (the queue has been drained by then). False
        # when the server is not running: the widget then says it waits.
        fn = host._re_control.get('cancel_xfer')
        if fn is None or not host._re_running:
            return False
        return bool(fn())

    # ---- one operation per seat (9.8.4) ----------------------------
    # The widget keeps an operation per seated Next and shows its progress
    # in a panel of the Next pane, so the user can switch to another Next
    # while one works. These three are the worker's half of that, reached
    # like the hooks above: the function is read from host._re_control at
    # each call (the worker installs it when it starts), a server that is
    # not running answers "nothing done", and nothing here raises - they
    # are called from a click, a roster event and a timer.

    def _re_detach(sid, to_sid=None):
        # The operation of seat `sid` carries on while the pane drives
        # another Next: the worker moves the pane's queued commands from
        # the shared queue to that seat's own queue and, when `to_sid` is
        # given, hands the baton to it. The number of commands moved, or
        # None when it could not (the widget then refuses the switch).
        fn = host._re_control.get('bench_work')
        if fn is None or not host._re_running:
            return None
        try:
            return fn(sid, to_sid)
        except Exception:                                    # noqa: BLE001
            logging.exception("Remote Explorer: bench_work failed")
            return None

    def _re_drain_seat(sid):
        # Cancel of an operation that was detached: drop what is still
        # queued for it on ITS seat's queue (None = every seat's). Returns
        # how many commands were dropped - the widget counts them as
        # reported, as it does for _re_drain.
        fn = host._re_control.get('drain_seat')
        if fn is None or not host._re_running:
            return 0
        try:
            return int(fn(sid) or 0)
        except Exception:                                    # noqa: BLE001
            logging.exception("Remote Explorer: drain_seat failed")
            return 0

    def _re_cancel_xfer_for(sid):
        # _re_cancel_xfer for ONE seat: the put or get in flight on seat
        # `sid` ends, and no other seat's transfer does.
        fn = host._re_control.get('cancel_xfer')
        if fn is None or not host._re_running:
            return False
        try:
            return bool(fn(sid))
        except Exception:                                    # noqa: BLE001
            logging.exception("Remote Explorer: cancel_xfer failed")
            return False

    # ---- the bridge's bearer token, asked by a machine (9.7.83) ----------
    # ZX Next Remote's Settings -> Token asks GET /asktoken; the bridge
    # (zxnu_http_bridge.TokenAsk) calls _token_question on ITS thread and
    # the person answers one or two questions on screen. One TokenAsk for
    # the app's run, like the catalogue service below: a question outlives
    # a bridge restart.
    class _UiPost(QtCore.QObject):
        """Run a callable on the UI thread from the bridge's thread."""
        job = QtCore.Signal(object)

        def __init__(self, parent=None):
            super().__init__(parent)
            self.job.connect(self._run, Qt.QueuedConnection)

        @QtCore.Slot(object)
        def _run(self, fn):
            try:
                fn()
            except Exception:                              # noqa: BLE001
                logging.exception("a job the bridge posted to the UI thread "
                                  "(the token question, a favourite) failed")

    host._token_ask_ui = _UiPost(host)

    def _token_now():
        on = configuration_dictionary.get(
            SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED, "").strip().lower() in (
                "true", "1", "yes", "on")
        return on, (configuration_dictionary.get(
            SETTING_NEXTSYNC_HTTP_TOKEN) or "").strip()

    def _token_turn_on():
        # "Require bearer token" on, and a token made if there is none: what
        # ticking the Settings box does, without bouncing the bridge (the
        # machine that asked is asking again every two seconds).
        _on, tok = _token_now()
        if not tok:
            tok = generate_bridge_token()
            configuration_dictionary[SETTING_NEXTSYNC_HTTP_TOKEN] = tok
        configuration_dictionary[SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED] = "true"
        save_configuration_file()
        box = getattr(host, "settings_http_token_checkbox", None)
        if box is not None:
            for w, set_it in ((host.settings_http_token_edit,
                               lambda: host.settings_http_token_edit.setText(tok)),
                              (box, lambda: box.setChecked(True))):
                w.blockSignals(True)
                set_it()
                w.blockSignals(False)
            host.settings_http_token_edit.setEnabled(True)
            host.settings_http_token_generate_btn.setEnabled(True)
        if host._re_bridge is not None and host._re_bridge.running:
            host._re_bridge.set_auth_token(tok)
            add_nextsync_log_window(ui_tr_now(
                "NextSync HTTP bridge: bearer-token protection is ON "
                "(requests must carry the {header} header; others get "
                "HTTP 401)").format(header=NEXTSYNC_BRIDGE_TOKEN_HEADER))

    def _token_question_ui(addr, reply):
        add_nextsync_log_window(ui_tr_now(
            "NextSync HTTP bridge: {ip} is asking for the bearer token - "
            "answer the question on screen").format(ip=addr))

        def _no():
            add_nextsync_log_window(ui_tr_now(
                "NextSync HTTP bridge: the bearer token was NOT sent to "
                "{ip}").format(ip=addr))
            reply(None)

        def _share():
            def _yes():
                on, tok = _token_now()
                if not (on and tok):
                    _no()              # switched off while the question was up
                    return
                add_nextsync_log_window(ui_tr_now(
                    "NextSync HTTP bridge: bearer token sent to {ip}, "
                    "unencrypted").format(ip=addr))
                reply(tok)
            host._show_toast(
                "Bearer token requested",
                ui_tr_now(
                    "Machine IP address {ip} is asking for the bearer token, "
                    "would you like to send it over the network UNENCRYPTED?"
                ).format(ip=addr),
                variant="yellow", duration_ms=60000,
                action=("Yes", _yes), cancel_label="No", on_dismiss=_no)

        on, tok = _token_now()
        if on and tok:
            _share()
            return

        def _enable():
            _token_turn_on()
            _share()
        # The first question: the protection itself. Two wordings, since a
        # token may be stored with the box unticked - it is then kept.
        host._show_toast(
            "HTTP bridge bearer token",
            # ui_tr_now on each: the i18n tripwire reads literal arguments.
            ui_tr_now(
                "The HTTP bridge bearer token has not been turned on to "
                "authenticate remote clients through the HTTP bridge. Would "
                "you like to turn on that security feature now, with the "
                "token already stored? Every client will then need the token "
                "(each can ask for it this way). Important note: the content "
                "sent over the network remains unencrypted.")
            if tok else ui_tr_now(
                "The HTTP bridge bearer token has not been configured to "
                "authenticate remote clients through the HTTP bridge. Would "
                "you like to turn on that security feature now and generate "
                "a new random token? Every client will then need the token "
                "(each can ask for it this way). Important note: the content "
                "sent over the network remains unencrypted."),
            variant="yellow", duration_ms=60000,
            action=("Yes", _enable), cancel_label="No", on_dismiss=_no)

    def _token_question(addr, reply):
        # On the bridge's thread: hand the question to the UI thread.
        host._token_ask_ui.job.emit(lambda: _token_question_ui(addr, reply))

    host._token_ask = TokenAsk(_token_question)
    # For the tests, which answer the question without a mouse.
    host._token_question_ui = _token_question_ui

    def _nextsync_http_bridge_start():
        if host._re_bridge is not None and host._re_bridge.running:
            return
        try:
            port = int(configuration_dictionary.get(
                SETTING_NEXTSYNC_HTTP_PORT) or 80)
        except (TypeError, ValueError):
            port = 80
        try:
            conn_limit = int(configuration_dictionary.get(
                SETTING_NEXTSYNC_HTTP_CONNECTION_LIMIT) or 1)
        except (TypeError, ValueError):
            conn_limit = 1
        # Optional bearer-token protection: only enforce when the toggle is
        # on AND a token is actually persisted.
        _token_on = configuration_dictionary.get(
            SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED, "").strip().lower() in (
                "true", "1", "yes", "on")
        _token = (configuration_dictionary.get(
            SETTING_NEXTSYNC_HTTP_TOKEN) or "").strip()
        # The catalogue service behind the bridge's /u/ routes (ZX Next
        # Remote's Unite! browser). One for the app's run, so a result a Next
        # holds outlives a bridge restart. Built here, on first start, and
        # never a reason for the bridge not to start: without it the /u/
        # routes answer 501.
        # A Search also lists the user's itch.io library while the app is
        # connected to itch.io. The service runs on the bridge's threads,
        # so it is not given the window: ItchioApp gets the dict of the
        # window's attributes (taken here, on the UI thread) and the
        # configuration dictionary, reads the plain values the itch.io tab
        # keeps there (_itchio_connected, _itchio_library, ...) and calls
        # nothing of Qt.
        # The same service answers a ZX Next Remote that asks for a newer
        # build of itself (/u/update, 9.7.85): ZxnrUpdateSource reads the
        # newest package on this PC and, with an itch.io API key set, what
        # itch.io lists - from the configuration dictionary and the disk
        # alone, like ItchioApp. The question is asked on the Next.
        if getattr(host, "_browse_service", None) is None:
            try:
                from zxnu_browse import BrowseService, ItchioApp
                from zxnu_browse import ZxnrUpdateSource, FavoritesApp
                # The favourites (9.7.96): the Favorites tab's own list.
                # A heart a Next sets runs the tab's toggle on the UI
                # thread, which the token question's poster reaches.
                host._browse_service = BrowseService(
                    itchio=ItchioApp(vars(host), configuration_dictionary),
                    update_source=ZxnrUpdateSource(configuration_dictionary),
                    favorites=FavoritesApp(
                        vars(host), configuration_dictionary,
                        post=host._token_ask_ui.job.emit,
                        save=save_configuration_file))
            except Exception:                        # noqa: BLE001
                logging.exception("the catalogue service (zxnu_browse) "
                                  "could not be built; /u/ routes answer 501")
                host._browse_service = None
        host._re_bridge = NextSyncHttpBridge(
            QueueBridgeHost(_re_bridge_enqueue, _re_bridge_make_cmd,
                            _re_bridge_session_state,
                            sessions=_re_bridge_sessions,
                            enqueue_to=_re_bridge_enqueue_to),
            port=port, connection_limit=conn_limit,
            auth_token=_token if (_token_on and _token) else None,
            verbose=(configuration_dictionary.get(
                SETTING_NEXTSYNC_HTTP_VERBOSE, "").strip().lower()
                in ("true", "1", "yes", "on")),
            log=lambda s: add_nextsync_log_window(str(s)),
            browse_service=host._browse_service,
            token_ask=host._token_ask)
        ok, err = host._re_bridge.start()
        if ok:
            add_nextsync_log_window(
                # The route list is an API contract, not prose: it stays
                # verbatim outside the translated sentence.
                ui_tr_now("NextSync HTTP bridge listening on port {port}"
                          ).format(port=port)
                + " (routes: /status /sessions /drives /free /ls /get "
                  "/put /mkdir /rmdir /rmtree /rm /ren /rcpy /rfsize /sum "
                  "/crc /forceexit)")
            if _token_on and _token:
                add_nextsync_log_window(ui_tr_now(
                    "NextSync HTTP bridge: bearer-token protection is ON "
                    "(requests must carry the {header} header; others get "
                    "HTTP 401)").format(header=NEXTSYNC_BRIDGE_TOKEN_HEADER))
            host._show_toast(
                "NextSync HTTP bridge started",
                ui_tr_now(
                    "Serving on port {port}. A Next with the .http dot "
                    "command (or curl) can now drive the Next connected with "
                    "'.sync5'.").format(port=port),
                variant="green", duration_ms=6000)
        elif host._re_bridge.port_in_use:
            # Something (IIS? another server instance?) already owns the
            # port: a targeted red error, exactly what happened and that
            # nothing was started.
            host._re_bridge = None
            add_nextsync_log_window(ui_tr_now(
                "NextSync HTTP bridge NOT started: {error}").format(error=err))
            host._show_toast(
                "NextSync HTTP bridge not started",
                ui_tr_now(
                    "You have specified to start the flask integration "
                    "server but port {port} is already in use, the web "
                    "server has not been started.").format(port=port),
                variant="red", duration_ms=12000)
        else:
            host._re_bridge = None
            add_nextsync_log_window(ui_tr_now(
                "NextSync HTTP bridge NOT started: {error}").format(error=err))
            host._show_toast("NextSync HTTP bridge not started", err,
                             variant="yellow", duration_ms=12000)

    def _nextsync_http_bridge_stop():
        bridge, host._re_bridge = host._re_bridge, None
        if bridge is not None:
            bridge.stop()
            add_nextsync_log_window(ui_tr_now("NextSync HTTP bridge stopped."))
    host._nextsync_http_bridge_start = _nextsync_http_bridge_start
    host._nextsync_http_bridge_stop = _nextsync_http_bridge_stop

    def _re_apply_item_colors():
        # Repaint the Classic sync tree FIRST (9.7.39). It reads the same
        # host.img_color_* live through ColoredFileSystemModel, so there is
        # nothing to push - it only needs telling to paint again. It must sit
        # ABOVE the early return below: the Remote Explorer widget is built
        # lazily and may never exist, and a user who only ever uses Classic
        # sync would otherwise never get the repaint. A safeguard rather than
        # a fix today - every colour change comes from the Settings tab, and
        # a page coming back on screen repaints in full - and guarded on its
        # own because the colour picker calls this with no try around it.
        try:
            host.nextsync_treeview.viewport().update()
        except Exception:
            pass
        # Push the SD Card Utility's live item colours into the Remote
        # Explorer so its two panes are tinted the same way as the image tree
        # (dir/file name, type, size, up-dir). Safe to call before the widget
        # exists (lazy build) — it's a no-op then, and the build applies the
        # current colours itself.
        widget = getattr(host, "_re_widget", None)
        if widget is None:
            return
        try:
            widget.set_item_colors({
                "up_directory": host.img_color_up_directory,
                "dir_name":     host.img_color_dir_name,
                "dir_type":     host.img_color_dir_type,
                "file_name":    host.img_color_file_name,
                "file_ext":     host.img_color_file_ext,
                "file_size":    host.img_color_file_size,
                "general_text": host.img_color_general_text,
            })
            # The idle host/IP panel follows the retro (Consolas) log
            # COLOUR setting only; its font size stays at the widget's
            # normal 10pt — inheriting the log font size blew the block up
            # until it overlapped the pane's header/footer (reverted).
            col = (configuration_dictionary.get(SETTING_COLOR_RETRO_LOG)
                   or "").strip() or "#33ff33"
            widget.set_idle_details_style(col)
        except Exception:
            pass
    host._re_apply_item_colors = _re_apply_item_colors

    # 'Start Remote Explorer NextSync server' button text shown once a sync
    # root is chosen.
    _RE_START_TEXT = "▶ Start Remote Explorer NextSync server"
    # No sync root: there is no button to set one any more, the sync root
    # FOLLOWS the local pane - so the text says what to do about it now.
    _RE_NO_ROOT_TEXT = "Browse to a folder on the left: it becomes the sync root"

    def _re_update_start_button():
        # Reflect the current state on the Remote Explorer's server button
        # (pulses only run while the Remote Explorer view is in front):
        #   running        -> "Stop", clickable, no pulse
        #   sync root set  -> "Start", clickable, yellow "start me" pulse
        #   no sync root   -> prompt text, disabled, green "pick one" pulse
        btn = host.nextsync_re_start_button
        if host._re_running:
            _re_stop_startbtn_pulse()
            btn.setEnabled(True)
            btn.setText(ui_tr_now("⏹ Stop Remote Explorer NextSync server"))
            return
        in_view = (host.nextsync_mode_tabs.currentIndex()
                   == TRANSFER_SUBTAB_REMOTE)
        if getattr(host, "_re_sync_root", ""):
            btn.setEnabled(True)
            btn.setText(ui_tr_now(_RE_START_TEXT))
            _re_start_startbtn_pulse("yellow") if in_view else _re_stop_startbtn_pulse()
        else:
            btn.setEnabled(False)
            btn.setText(ui_tr_now(_RE_NO_ROOT_TEXT))
            _re_start_startbtn_pulse("green") if in_view else _re_stop_startbtn_pulse()
    def _re_update_start_button_and_status():
        _re_update_start_button_inner()
        # Mirror the same state onto the Remote Explorer's "Next:" label
        # (only shown while disconnected) so it never claims to be waiting
        # for .sync5 before the server is even running.
        if host._re_widget is not None:
            host._re_widget.refresh_idle_status()
    _re_update_start_button_inner = _re_update_start_button
    _re_update_start_button = _re_update_start_button_and_status
    host._re_update_start_button = _re_update_start_button

    def _re_idle_status():
        """The "Next:" pane label while DISCONNECTED, mirroring the start
        button's three states."""
        if host._re_running:
            return "Next: (waiting for .sync5 …)"
        if not getattr(host, "_re_sync_root", ""):
            return "Next: Browse to a folder on the left"
        return "Next: Start NextSync server"

    # Cache the host/IP block briefly: refresh_idle_status fires on every
    # start-button state churn and the (time-bounded) hostname resolution
    # is not free. Addresses can change (Wi-Fi roaming), hence the expiry.
    _re_ip_info_cache = {"t": 0.0, "text": ""}

    def _re_idle_details():
        """Multi-line host/IP block for the EMPTY Next pane while
        disconnected — the same information the Classic sync log prints,
        because the server address to type into '.sync5' on the Next is
        exactly what the user needs while setting the link up."""
        now = time.monotonic()
        if now - _re_ip_info_cache["t"] > 30 or not _re_ip_info_cache["text"]:
            try:
                hostname, _aliases, ips, primary = detect_local_ipv4()
            except Exception:
                return ""
            lines = ["The Next's files will appear here.",
                     "Run '.sync5' on your Next "
                     "to connect.", ""]
            if hostname:
                lines += ["Running on host:", f"    {hostname}"]
            if ips:
                lines.append("IP addresses:")
                lines += [f"    {x}" for x in ips]
            if primary:
                lines += ["Primary IP:", f"    {primary}"]
            if not (ips or primary):
                lines += ["No network detected — connect to Wi-Fi/Ethernet",
                          "to see the address your Next should sync to."]
            else:
                lines += ["",
                          "The first '.sync5' run asks which server to talk "
                          "to — give it the",
                          "Primary IP (or whichever address is on the same "
                          "network as the Next)."]
                addr = primary or next(
                    (x for x in ips if not x.startswith("127")), None)
                if addr:
                    lines += ["",
                              "Example — on the Next, type this once to save "
                              "the address:",
                              f"    .sync5 {addr}",
                              "then start the remote session any time with:",
                              "    .sync5",
                              "or a ZX Next Remote listener."]
            _re_ip_info_cache["text"] = "\n".join(lines)
            _re_ip_info_cache["t"] = now
        return _re_ip_info_cache["text"]

    # ONE navigation step of the local pane reports up to three things, one
    # after the other in the same call: the folder browsed, the sync root
    # that followed it and (a typed or picked path) the remembered list.
    # Each handler used to rewrite the whole hdfg.cfg by itself: two or
    # three writes of the file for one double-click. They set their key in
    # the dictionary at once, as before, and the FILE is written once, on
    # the next turn of the event loop (the splitters' rule below, with no
    # delay: nothing here repeats while a mouse moves). A quit in that turn
    # loses nothing: every quit path closes the window, and the closeEvent
    # save writes the dictionary.
    _re_nav_flush = QTimer(host)
    _re_nav_flush.setSingleShot(True)
    _re_nav_flush.setInterval(0)
    _re_nav_flush.timeout.connect(save_configuration_file)

    def _re_save_soon():
        # A timer belongs to its thread, the UI's: anything reporting from
        # another one (none does today) gets the plain save it always had.
        if threading.current_thread() is threading.main_thread():
            _re_nav_flush.start()
        else:
            save_configuration_file()

    def _re_on_local_dir_changed(path):
        # The widget reports the folder its LOCAL pane is now browsing
        # (9.7.62), the twin of _re_on_remote_cwd_changed below for the
        # Next pane: persisted (_re_save_soon), so the next build reopens
        # on it. The sync root is not written here: it follows the same
        # folder when that one may be a sync root, and
        # SETTING_NEXTSYNC_EXPLORERPATH is written by
        # _re_on_sync_root_changed alone. The widget reports only a CHANGE
        # and never during its own restore, so a build rewrites nothing.
        try:
            configuration_dictionary[SETTING_NEXTSYNC_RE_LOCAL_DIR] = (
                path or "")
            _re_save_soon()
        except Exception:
            logging.exception("could not persist the Remote Explorer's "
                              "local folder")

    def _re_on_sync_root_changed(root):
        # The widget reports the local sync root: the folder its local pane
        # is showing, which the sync root FOLLOWS (there is no 'Set current
        # folder as new sync root folder' button any more) - when that
        # folder may be one: the widget keeps the last suitable root on a
        # drive root, the home folder and the like, and reports nothing
        # then. Persisted (_re_save_soon), as a click on that button was -
        # unless it is the very value already on record: the widget also
        # reports the root it opens on, and a build must not rewrite
        # hdfg.cfg on every launch. (A first run's default is on record
        # with its trailing "/", so this report IS what writes it to disk.)
        # Quiet: the file log only, never the console, never a toast.
        host._re_sync_root = (root or "").strip()
        if host._re_sync_root and str(configuration_dictionary.get(
                SETTING_NEXTSYNC_EXPLORERPATH) or "") != host._re_sync_root:
            try:
                configuration_dictionary[SETTING_NEXTSYNC_EXPLORERPATH] = host._re_sync_root
                _re_save_soon()
                logging.info("NextSync: the sync root follows the Remote "
                             f"Explorer's local pane: {host._re_sync_root}")
            except Exception:
                pass
        _re_update_start_button()

    def _re_adopt_sync_root():
        """The Remote Explorer's sync root, ADOPTED SILENTLY when none is
        set - and "" only when no folder at all can be one.

        Every guard that used to refuse without a sync root ("Set a sync
        root folder first…", "Please select a sync root first…", "Define a
        sync root folder first…") asks here before it refuses, so a user
        who has never heard of a sync root is never sent to look for one
        (Julien: "I don't want to annoy the user with that sync root folder
        the first time he uses the app since he likely doesn't know what
        that is"). In order: the folder the local pane is showing; the
        saved root, when this pane has not been built yet; the default one
        (default_nextsync_sync_root: the folder the app was started from,
        else its data folder), which the pane is then moved to. No question,
        no toast, no console line. What is left for the callers to report
        is the real error: nothing here is a folder that can be used.

        A root that is NO LONGER A FOLDER is no root: the one in hand was
        deleted, renamed or unplugged since it was set, and every caller
        would hand it to a server or a copy that then fails on it. It is
        forgotten here (the saved setting is left alone: the folder may
        come back, a removable drive does) and the adoption below runs as
        if none had been set."""
        if getattr(host, "_re_sync_root", ""):
            if os.path.isdir(host._re_sync_root):
                return host._re_sync_root
            host._re_sync_root = ""

        def _spelled(path):
            return (normalize_history_folder(path)
                    or str(path).replace("\\", "/").rstrip("/"))

        widget = getattr(host, "_re_widget", None)
        if widget is not None:
            shown = widget.sync_root()      # the pane's folder, when usable
            if shown and os.path.isdir(shown):
                _re_on_sync_root_changed(shown)
        else:
            saved = str(configuration_dictionary.get(
                SETTING_NEXTSYNC_EXPLORERPATH) or "").strip()
            if saved and os.path.isdir(saved):
                _re_on_sync_root_changed(_spelled(saved))
        if not getattr(host, "_re_sync_root", ""):
            root = default_nextsync_sync_root()
            if root and widget is not None:
                widget.set_local_dir(root)  # the pane goes there, the root follows
            if root and not getattr(host, "_re_sync_root", ""):
                _re_on_sync_root_changed(_spelled(root))
        return getattr(host, "_re_sync_root", "") or ""
    host._re_adopt_sync_root = _re_adopt_sync_root

    def _re_on_local_history_changed(raw):
        # The Remote Explorer's sync-root box reports its remembered list
        # (9.7.22). Its own key, distinct from the SD Card tab's: the two
        # panes browse for different reasons and one shared list would
        # drop a sync root into the other tab's box. Written only from
        # here - the widget is built lazily and may never exist, so
        # save_configuration_file must never try to scrape it.
        try:
            configuration_dictionary[
                SETTING_NEXTSYNC_EXPLORERPATH_HISTORY] = raw
            _re_save_soon()
        except Exception:
            logging.exception(
                "NextSync: saving the sync-root history failed")

    def _re_on_remote_cwd_changed(path, addr=None):
        # The widget reports the Next-side folder it's now showing. Persist it
        # so the next (re)connect jumps straight back to it (fires only when
        # the folder — or the machine — actually changes, so this stays
        # cheap). Since 9.5.14 the report carries the active peer's ADDRESS:
        # each machine gets its own entry in a JSON map, so the Next that
        # lived in /A and the N-Go that lived in /SYS each come back to
        # their own folder (a vanished folder fails its first listing and
        # the widget drops to root by itself). The generic key stays as the
        # fallback for machines never seen before.
        try:
            configuration_dictionary[SETTING_NEXTSYNC_REMOTE_CWD] = (path or "/")
            if addr:
                try:
                    _map = json.loads(str(configuration_dictionary.get(
                        SETTING_RE_REMOTE_CWDS, "") or "{}"))
                    if not isinstance(_map, dict):
                        _map = {}
                except (ValueError, TypeError):
                    _map = {}
                _map.pop(str(addr), None)      # re-insert = newest
                _map[str(addr)] = (path or "/")
                while len(_map) > 24:          # keep the cfg tidy: oldest out
                    _map.pop(next(iter(_map)))
                configuration_dictionary[SETTING_RE_REMOTE_CWDS] = (
                    json.dumps(_map, separators=(",", ":")))
            save_configuration_file()
        except Exception:
            pass

    def _re_remote_cwd_for(addr):
        # The restore half: this machine's remembered folder, or None so the
        # widget falls back to the generic last-folder.
        try:
            _map = json.loads(str(configuration_dictionary.get(
                SETTING_RE_REMOTE_CWDS, "") or "{}"))
            _v = _map.get(str(addr), "") if isinstance(_map, dict) else ""
            return _v if isinstance(_v, str) and _v else None
        except (ValueError, TypeError):
            return None

    def _re_machine_name_for(addr):
        # The machine combo's friendly name for an address (9.5.18), or
        # None — same JSON-map shape as the per-machine folders above.
        try:
            _map = json.loads(str(configuration_dictionary.get(
                SETTING_RE_MACHINE_NAMES, "") or "{}"))
            _v = _map.get(str(addr), "") if isinstance(_map, dict) else ""
            return _v if isinstance(_v, str) and _v else None
        except (ValueError, TypeError):
            return None

    def _re_on_machine_name_changed(addr, name):
        # The ✎ button's report: remember (or forget, on empty) the name
        # for this address. Mirrors the per-machine folder map: re-insert
        # = newest, capped so the cfg stays tidy.
        if not addr:
            return
        try:
            try:
                _map = json.loads(str(configuration_dictionary.get(
                    SETTING_RE_MACHINE_NAMES, "") or "{}"))
                if not isinstance(_map, dict):
                    _map = {}
            except (ValueError, TypeError):
                _map = {}
            _map.pop(str(addr), None)
            if name:
                _map[str(addr)] = str(name)
                while len(_map) > 24:          # oldest out
                    _map.pop(next(iter(_map)))
            configuration_dictionary[SETTING_RE_MACHINE_NAMES] = (
                json.dumps(_map, separators=(",", ":")))
            save_configuration_file()
        except Exception:
            pass

    def _re_machine_color_for(addr):
        # The machine's picked tint for an address (9.5.27) as "#rrggbb",
        # or None - the exact twin of the name map above, deliberately a
        # SEPARATE cfg key: the name map's values are plain strings and
        # every cfg already in the field holds them that way.
        try:
            _map = json.loads(str(configuration_dictionary.get(
                SETTING_RE_MACHINE_COLORS, "") or "{}"))
            _v = _map.get(str(addr), "") if isinstance(_map, dict) else ""
            return _v if isinstance(_v, str) and _v else None
        except (ValueError, TypeError):
            return None

    def _re_on_machine_color_changed(addr, color):
        # The colour editor's report: remember (or forget, on empty) the
        # tint for this address. Same LRU cap as the names, so the two maps
        # age out together rather than one keeping ghosts the other dropped.
        if not addr:
            return
        try:
            try:
                _map = json.loads(str(configuration_dictionary.get(
                    SETTING_RE_MACHINE_COLORS, "") or "{}"))
                if not isinstance(_map, dict):
                    _map = {}
            except (ValueError, TypeError):
                _map = {}
            _map.pop(str(addr), None)
            if color:
                _map[str(addr)] = str(color)
                while len(_map) > 24:          # oldest out
                    _map.pop(next(iter(_map)))
            configuration_dictionary[SETTING_RE_MACHINE_COLORS] = (
                json.dumps(_map, separators=(",", ":")))
            save_configuration_file()
        except Exception:
            pass

    def _re_on_sort_changed(which, value):
        # The widget reports a new column sort ("<key>:<asc|desc>") for one of
        # its panes; persist it so both panes reopen sorted the same way.
        key = (SETTING_NEXTSYNC_RE_LOCAL_SORT if which == "local"
               else SETTING_NEXTSYNC_RE_NEXT_SORT)
        try:
            configuration_dictionary[key] = value
            save_configuration_file()
        except Exception:
            pass

    # splitterMoved fires on every mouse-move of a drag, and the cfg writer
    # rewrites the whole file each time - so the dictionary is updated at
    # once and the FILE once the drag pauses (review, 9.7.2). A quit in
    # that window loses nothing: every quit path closes the window, and
    # the closeEvent save writes the dictionary.
    _re_splitter_flush = QTimer(host)
    _re_splitter_flush.setSingleShot(True)
    _re_splitter_flush.setInterval(300)
    _re_splitter_flush.timeout.connect(save_configuration_file)

    def _re_on_splitter_moved(value):
        # The widget reports its local ⇄ Next pane widths ("left,right" px)
        # on every drag; persist them so the split reopens where it was.
        try:
            configuration_dictionary[SETTING_NEXTSYNC_RE_SPLITTER] = value
            _re_splitter_flush.start()
        except Exception:
            pass

    def _re_on_zxnr_update_path_changed(path):
        # The widget reports the full Next-side path a ZX Next Remote
        # self-update just swapped; persist it so the next update's
        # confirm dialog opens on what worked last time.
        try:
            configuration_dictionary[SETTING_ZXNR_UPDATE_PATH] = path or ""
            save_configuration_file()
        except Exception:
            pass

    def _re_on_qlnr_update_path_changed(path):
        # The QLNextRemote twin: the full QL-side path of the swapped job.
        try:
            configuration_dictionary[SETTING_QLNR_UPDATE_PATH] = path or ""
            save_configuration_file()
        except Exception:
            pass

    # ── ZX Next Remote: the build picker, one for both doors (9.7.11) ──
    # Asked by the session tab's "Update ZX Next Remote on this Next…" (via
    # the widget's zxnr_choose_package hook) AND by the itch.io tab's "Send
    # via NextSync" (via host._re_zxnr_choose_package), so the two can never
    # offer different builds or warn differently about a downgrade. English
    # throughout: an itch.io picker dialog and a self-update advisory are both
    # documented untranslated (CLAUDE.md's zxnu_i18n row), which is also why
    # nothing here goes through ui_tr_now.
    _RE_ZXNR_DLG = "Send ZX Next Remote"

    def _re_zxnr_ver_key(text):
        """A comparable tuple for a dotted version, ``()`` when it cannot be
        read (the picker then simply asks nothing extra)."""
        try:
            return tuple(int(part) for part
                         in str(text or "").strip().split(".") if part != "")
        except ValueError:
            return ()

    def _re_zxnr_choose_package(flavor="", running_version=""):
        """Ask which installed ZX Next Remote build to send.

        *flavor* non-empty means the Next on the line is RUNNING ZX Next
        Remote and the send will be its self-update: only COMPLETE packages
        are offered — one holding the running flavor's .nex plus every
        flavor its version is due (zxnextremote_flavors_due: httpbridge and
        n2n always, zxnt from 1.6.0; a card whose .nex files disagree on
        version is a support call — the 9.7.7 rule the macro enforces
        anyway, three flavors since 9.7.49), and a pick that is not newer
        than *running_version* asks for confirmation first. An empty
        *flavor* is a plain copy to some other listener, where neither
        applies.

        Returns ``(folder, version)``, or ``("", "")`` when the user cancels
        or nothing suitable is installed (having said so). The newest build is
        preselected; with exactly one installed nothing is asked, matching the
        itch.io tab's other two pickers."""
        rows = find_installed_zxnextremote_versions(ZXNU_DATA_ROOT)
        if flavor:
            # r[2] is the folder's bare version ("" when unreadable, which
            # is due EVERY flavor — unknown is never "old"), r[3] the
            # flavors it holds.
            rows = [r for r in rows
                    if flavor in r[3]
                    and all(f in r[3] for f in zxnextremote_flavors_due(r[2]))]
        if not rows:
            QMessageBox.warning(
                host, _RE_ZXNR_DLG,
                "No complete ZX Next Remote package is installed on this PC "
                "— an update needs one holding the .nex this Next runs ("
                + flavor + ") and every flavor its release ships: httpbridge "
                "and n2n always, zxnt from 1.6.0. Fetch one from the itch.io "
                "tab first."
                if flavor else
                "No ZX Next Remote build is installed on this PC yet — "
                "install it from the itch.io tab first.")
            return ("", "")
        if len(rows) == 1:
            row = rows[0]
        else:
            names = ["{}   ({})".format(r[0], " + ".join(r[3])) for r in rows]
            picked, okd = QInputDialog.getItem(
                host, _RE_ZXNR_DLG,
                "Several ZX Next Remote builds are installed on this PC.\n"
                "Choose which one to send to the Next\n"
                "(the newest is selected by default):",
                names, 0, False)
            if not okd:
                return ("", "")
            row = rows[names.index(picked)]
        _name, folder, version, _flavors = row
        if flavor:
            # The macro's confirm reads "v{old} → v{new}" and calls the file
            # "the new build". The picker can choose one that is NOT newer, so
            # say what this actually is BEFORE that dialog — here, in English,
            # rather than by prepending a paragraph into an already-translated
            # body the suite pins line by line.
            new_key = _re_zxnr_ver_key(version)
            old_key = _re_zxnr_ver_key(running_version)
            warn = ""
            if new_key and old_key and new_key < old_key:
                warn = (
                    "ZX Next Remote {} is OLDER than the {} now running on "
                    "the Next.\n\n"
                    "Sending it is a downgrade: the running build is renamed "
                    "aside as a .bak and this older one takes its place, "
                    "together with the package's other builds and the files "
                    "its deploypak.txt lists.\n\n"
                    "Send {} anyway?".format(version, running_version,
                                             version))
            elif new_key and old_key and new_key == old_key:
                warn = (
                    "The Next is already running ZX Next Remote {}.\n\n"
                    "Sending it again re-writes the same build over itself "
                    "(the current one is kept as a .bak), which is worth "
                    "doing to repair a bad copy but changes nothing "
                    "otherwise.\n\n"
                    "Send {} anyway?".format(version, version))
            if warn and QMessageBox.question(
                    host, _RE_ZXNR_DLG, warn,
                    QMessageBox.StandardButton.Yes
                    | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No
                    ) != QMessageBox.StandardButton.Yes:
                return ("", "")
        return (folder, version)
    host._re_zxnr_choose_package = _re_zxnr_choose_package

    def _re_on_extra_drives_changed(letters):
        # The widget reports the user-declared extra Next drives (e.g. "DE"
        # for additional SD readers); persist so they reappear next session.
        try:
            configuration_dictionary[SETTING_NEXTSYNC_EXTRA_DRIVES] = letters or ""
            save_configuration_file()
        except Exception:
            pass

    def _re_mini_sync_mode():
        # Keep the Remote Explorer's mini log on the same Classic/Retro
        # side as the big log window. The retro sibling is built lazily
        # (pygame only spins up if the user actually uses Retro mode) and
        # seeded from the mini list, newest-first source read bottom-up.
        stack = getattr(host, "_re_mini_stack", None)
        if stack is None:
            return
        if getattr(host, "_nextsync_pygame_on", False):
            if host._re_mini_retro is None:
                try:
                    from zxnu_pygame import RetroLogWidget
                    mini_r = RetroLogWidget(
                        scrollable=True, follow_tail=True, context_copy=True,
                        font_px=getattr(host, "_retro_log_font_size",
                                        DEFAULT_RETRO_LOG_FONT_SIZE))
                    mini_r.set_font_step_cb(
                        lambda d: host._step_retro_log_font(d))
                    try:
                        mini_r.enable_background(
                            getattr(host, "_nextsync_pygame_anim", True))
                        mini_r.set_text_color(
                            qcolor_to_hex(host.img_color_retro_log))
                    except Exception:
                        pass
                    for i in range(host._re_mini_log.count() - 1, -1, -1):
                        mini_r.append(host._re_mini_log.item(i).text())
                    host._re_mini_retro = mini_r
                    stack.addWidget(mini_r)
                except Exception:
                    logging.exception("Remote Explorer mini retro log failed")
                    return                    # pygame missing: stay classic
            stack.setCurrentWidget(host._re_mini_retro)
            host._re_mini_retro.start()
        else:
            if getattr(host, "_re_mini_retro", None) is not None:
                host._re_mini_retro.stop()
            stack.setCurrentWidget(host._re_mini_log)

    def _nextsync_on_dot_update(ok, message, brand="NextSync"):
        # The ("update_dot", …) macro's one terminal outcome, success or
        # failure: into the NextSync log (the durable record — progress
        # lines already ride sig.log into the same window) AND a toast so
        # the verdict is seen from whichever tab is in front. The body is
        # already translated at its emit site in zxnu_workers; the static
        # title goes through the _show_toast chokepoint like every other —
        # and follows the FLAVOR the signal carries (9.7.10): a ZX Next
        # Remote verdict used to toast under the dot's title while its body
        # named zxnextremote-*.nex.
        add_nextsync_log_window(str(message))
        host._show_toast(dot_update_toast_title(brand), str(message),
                         variant=("green" if ok else "red"),
                         duration_ms=12000)

    def _nextsync_on_put_verify_failed(message):
        # The verify-after-put verdict (9.7.3): RED in the NextSync log (the
        # durable record - the Classic list and the RE mini list colour the
        # item, the retro mirrors print it plain) AND a red toast, whatever
        # tab is in front. The message arrives already translated (emit-site
        # ui_tr_now in zxnu_workers). The widget's own on_put_done(False)
        # follows in emission order and adds "Upload failed: <name>" to the
        # batch's end-of-op summary toast; this one outlives it (12 s vs
        # 9 s) since every toast shares the same corner.
        add_nextsync_log_window(str(message), color=FONT_RED)
        host._show_toast("❌  NextSync CRC-32 verification failed",
                         str(message), variant="red", duration_ms=12000)

    def _nextsync_build_remote_explorer():
        if host._re_widget is not None:
            return host._re_widget
        start_dir = configuration_dictionary.get(SETTING_NEXTSYNC_EXPLORERPATH) or None
        local_dir = configuration_dictionary.get(SETTING_NEXTSYNC_RE_LOCAL_DIR) or None
        # Neither the saved sync root nor the folder the pane was last in
        # is there any more (both are usually filled or repaired when the
        # cfg loads - _fill_default_nextsync_root - but this widget is built
        # lazily, and a folder can go in between): open on the default sync
        # root rather than on nothing, so the pane - and with it the sync
        # root, which follows the pane - starts somewhere sensible without
        # a word to the user.
        if not ((start_dir and os.path.isdir(start_dir))
                or (local_dir and os.path.isdir(
                    normalize_history_folder(local_dir) or ""))):
            start_dir = default_nextsync_sync_root() or start_dir
        local_hist = configuration_dictionary.get(
            SETTING_NEXTSYNC_EXPLORERPATH_HISTORY) or ""
        remote_cwd = configuration_dictionary.get(SETTING_NEXTSYNC_REMOTE_CWD) or None
        local_sort = configuration_dictionary.get(SETTING_NEXTSYNC_RE_LOCAL_SORT) or None
        next_sort = configuration_dictionary.get(SETTING_NEXTSYNC_RE_NEXT_SORT) or None
        extra_drives = configuration_dictionary.get(SETTING_NEXTSYNC_EXTRA_DRIVES) or ""
        widget = RemoteExplorerWidget(
            _re_enqueue, local_start_dir=start_dir,
            # The sync roots this box remembers (9.7.22): restored here for
            # the same reason as splitter_sizes below - this widget is
            # built lazily, after load_configuration_file has run.
            local_history=local_hist,
            on_local_history_changed=_re_on_local_history_changed,
            # The folder the local pane was browsing when the app last
            # closed (9.7.62), restored on top of the sync root and
            # reported back on every change.
            local_browse_dir=local_dir,
            on_local_dir_changed=_re_on_local_dir_changed,
            log=lambda s: add_nextsync_log_window(str(s)),
            drain=_re_drain, on_sync_root_changed=_re_on_sync_root_changed,
            remote_start_dir=remote_cwd,
            on_remote_cwd_changed=_re_on_remote_cwd_changed,
            remote_cwd_for=_re_remote_cwd_for,
            machine_name_for=_re_machine_name_for,
            on_machine_name_changed=_re_on_machine_name_changed,
            machine_color_for=_re_machine_color_for,
            on_machine_color_changed=_re_on_machine_color_changed,
            # The session strip's right-click Disconnect targets the machine
            # that was clicked, which may not be the one holding the baton -
            # so it needs the same per-session queue the HTTP bridge's
            # ?session=N routes use, not the shared one.
            enqueue_to=_re_bridge_enqueue_to,
            # Disconnect also marks the seat it aimed at (9.7.45), so a QL
            # that went silent (its core reset under a live ESP link) is
            # dropped instead of holding the seat until its silence limit.
            drop_silent=_re_drop_silent,
            cancel_transfer=_re_cancel_xfer,
            # One operation per seat: move a running operation's queued
            # commands to its own seat when the pane switches to another
            # Next, and cancel / drain that one seat only.
            detach=_re_detach,
            drain_to=_re_drain_seat,
            cancel_transfer_for=_re_cancel_xfer_for,
            seat_updating=_re_seat_updating,
            emulator_launchers=_re_emulator_launchers,
            # Right-click on a strip tab also offers the remembered disk
            # images that are writable right now (9.6.2) - the same list
            # and the same effect as on the SD Card tab.
            emulator_images=(lambda: host.writable_image_choices()),
            on_emulator_image_picked=(
                lambda path: host.select_emulator_image(path)),
            # Per-emulator colour (9.6.0): the host owns ONE map, so a
            # colour picked on this strip is the colour the SD Card tab's
            # strip and its Launch buttons wear too.
            emulator_color_for=lambda n: host.emulator_color_for(n),
            # A hover on a greyed strip tab re-probes that emulator's image
            # (9.7.2); looked up at call time, the closure is installed by
            # zxnu_emulator_ops after this pane is wired.
            on_emulator_recheck=lambda n: getattr(
                host, "_recheck_emulator_launchability",
                lambda *_a: False)(n),
            # The connect-time update offer (9.7.2): a 10-second yellow
            # toast with an "Update now" button; the Settings toggle is
            # read per connection, so a change needs no restart.
            update_prompt_enabled=lambda: (configuration_dictionary.get(
                SETTING_RE_UPDATE_PROMPT, "") or "").strip().lower()
                not in ("false", "0", "no"),
            on_update_prompt=lambda body, accept: host._show_toast(
                "⚠  Update available for this Next", body,
                variant="yellow", duration_ms=10000,
                action=("Update now", accept)),
            on_emulator_color_changed=lambda n, c: host.set_emulator_color(n, c),
            # The dotN build behind the session tabs' "Update .sync5"
            # action: resolved by zxnu_emulator_ops (source checkout, or
            # this release's own 'sync5' asset) on CLICK only, and on a
            # worker thread (the widget's _Sync5ResolveTask — the resolve
            # can be two sequential network requests) — the menu itself
            # must never touch the network.
            sync5_update_source=(lambda: host._resolve_sync5_update_binary()),
            # The ZX Next Remote twin behind the "Update ZX Next Remote"
            # session-tab entry and top-bar link: resolved by
            # zxnu_emulator_ops from the newest extracted itch.io folder.
            # LOCAL FILESYSTEM ONLY — no network — so unlike the dot's
            # resolver the widget may call it on the UI thread (it still
            # caches the answer per label refresh).
            zxnr_update_source=(
                lambda flavor: host._resolve_zxnr_update_binary(flavor)),
            zxnr_update_path=configuration_dictionary.get(
                SETTING_ZXNR_UPDATE_PATH) or "",
            on_zxnr_update_path_changed=_re_on_zxnr_update_path_changed,
            # The build picker (9.7.11): the session tab's update action
            # and the itch.io tab's "Send via NextSync" ask the SAME
            # closure, so they can never disagree about what is on offer.
            zxnr_choose_package=_re_zxnr_choose_package,
            # QLNextRemote (the QL port): the same affordances for a
            # 'qlnextremote' or (9.7.50, QL Next Transfer) 'qlnt' seat, from
            # the newest installed QL package (zxnu_emulator_ops'
            # _resolve_qlnr_update_binary, disk-only) - asked per flavor,
            # like the ZXNR source: one package holds both jobs.
            qlnr_update_source=(
                lambda flavor: host._resolve_qlnr_update_binary(flavor)),
            qlnr_update_path=configuration_dictionary.get(
                SETTING_QLNR_UPDATE_PATH) or "",
            on_qlnr_update_path_changed=_re_on_qlnr_update_path_changed,
            # The local ⇄ Next split (9.7.2): restored from the cfg here -
            # this widget is built lazily, after load_configuration_file's
            # splitter restore has run - and persisted by the move callback.
            splitter_sizes=configuration_dictionary.get(
                SETTING_NEXTSYNC_RE_SPLITTER) or None,
            on_splitter_moved=_re_on_splitter_moved,
            # The local drive switcher lives IN this widget's nav row now
            # (9.6.0). It used to be the classic tab's combo, left behind
            # on a full-width row above the whole view: it stretched across
            # the window, cost a row of height and pushed the local pane out
            # of line with the Next pane (reported).
            local_drives=(available_drives if platform.system() == "Windows"
                          else None),
            local_sort=local_sort, next_sort=next_sort,
            on_sort_changed=_re_on_sort_changed,
            extra_drives=extra_drives,
            on_extra_drives_changed=_re_on_extra_drives_changed,
            # Same "Start <emulator> with <file>" entries as the SD Card tab and
            # the classic explorer; the widget itself knows nothing about which
            # emulators are installed.
            emulator_entries=lambda path: emulator_autostart_entries(host, path),
            image_write_blocker=lambda path: (
                getattr(host, "_image_write_blocker", None)
                or (lambda _p: ""))(path),
            on_toast=lambda title, msg, variant="red": host._show_toast(
                title, msg, variant=variant, duration_ms=9000))
        host._re_widget = widget
        # The last-look UX restore (9.5.14) for these lazily-built panes:
        # config_io's startup restore cannot reach them (they may not be
        # created for hours, or ever), so the saved column widths apply
        # here, the moment the trees exist. Capture stays central — the
        # save hook reads the live trees whenever the widget exists.
        apply_tree_column_widths(
            widget.local_view,
            configuration_dictionary.get(SETTING_RE_LOCAL_COLS, ""))
        apply_tree_column_widths(
            widget.next_view,
            configuration_dictionary.get(SETTING_RE_NEXT_COLS, ""))
        # Ctrl+wheel font zoom on both panes: restored here like the column
        # widths above; every applied change persists immediately.
        def _re_tree_font_persist(_key):
            def _p(_pt):
                configuration_dictionary[_key] = str(_pt)
                save_configuration_file()
            return _p
        apply_tree_font_pt(
            widget.local_view,
            configuration_dictionary.get(SETTING_RE_LOCAL_FONT, ""))
        apply_tree_font_pt(
            widget.next_view,
            configuration_dictionary.get(SETTING_RE_NEXT_FONT, ""))
        bind_tree_font_zoom(widget.local_view,
                            _re_tree_font_persist(SETTING_RE_LOCAL_FONT))
        bind_tree_font_zoom(widget.next_view,
                            _re_tree_font_persist(SETTING_RE_NEXT_FONT))
        # ---- mini log under the explorer panes (2026-08-07): tracing the
        # bridge/server activity used to require flipping to the Classic
        # tab — which, before the same-day fix, even stopped the server.
        # This is the same stream (add_nextsync_log_window mirrors into
        # it), newest first like the classic list, right-click to copy,
        # with a retro sibling that follows the Classic/Retro toggle.
        container = QWidget()
        _lay = QVBoxLayout(container)
        _lay.setContentsMargins(0, 0, 0, 0)
        _lay.setSpacing(4)
        mini = QListWidget(container)
        mini.setContextMenuPolicy(Qt.CustomContextMenu)

        def _re_mini_menu(pos):
            menu = QMenu(mini)
            item = mini.itemAt(pos)
            if item is not None:
                menu.addAction(
                    ui_tr_now("Copy"),
                    lambda: QApplication.clipboard().setText(item.text()))
            menu.addAction(
                ui_tr_now("Copy all text"),
                lambda: QApplication.clipboard().setText("\n".join(
                    mini.item(i).text() for i in range(mini.count()))))
            menu.exec(mini.mapToGlobal(pos))
        mini.customContextMenuRequested.connect(_re_mini_menu)
        # Seed with the classic log's story so far (it shows newest-first;
        # same order here).
        for i in range(min(host.nextsync_log.count(), 200)):
            mini.addItem(host.nextsync_log.item(i).text())
        mini_stack = QStackedWidget(container)
        # Was setFixedHeight(110) - three lines, and nothing the user could
        # do about it while a transfer filled the console. It is the bottom
        # half of a splitter now (9.7.21), so it needs a floor rather than a
        # ceiling: small enough to tuck the log away, never zero (with
        # setChildrenCollapsible(False) the handle always has something to
        # grab on both sides).
        mini_stack.setMinimumHeight(44)
        mini_stack.addWidget(mini)
        # The explorers ⇄ log split, the twin of the SD Card tab's. Qt.Vertical
        # so the HANDLE is horizontal: the user drags it up and down to trade
        # height between the file panes and the console.
        re_log_splitter = QSplitter(Qt.Vertical, container)
        re_log_splitter.addWidget(widget)
        re_log_splitter.addWidget(mini_stack)
        re_log_splitter.setChildrenCollapsible(False)
        re_log_splitter.setStretchFactor(0, 1)   # the panes take new height
        re_log_splitter.setStretchFactor(1, 0)   # the log keeps its own
        re_log_splitter.setHandleWidth(10)
        # The shared grab-pill style. Safe over the widget's own horizontal
        # local ⇄ Next splitter nested below: that one carries
        # SPLITTER_HANDLE_QSS_HORIZONTAL, whose trailing ':vertical' override
        # wins the cascade (see the constant's note in zxnu_config).
        re_log_splitter.setStyleSheet(SPLITTER_HANDLE_QSS)
        re_log_splitter.setSizes([500, 110])     # today's look, until dragged
        # The same sentence the SD Card tab's handle carries - one string,
        # already in all six catalogs, describing the same gesture.
        #
        # Set in ENGLISH and translated by the walk below, NOT through
        # ui_tr_now: translate_widget_tree caches whatever text a widget
        # already has as its English SOURCE the first time it visits. This
        # container is built lazily, so on a Spanish session an ui_tr_now
        # tooltip would be cached as Spanish-is-the-source and could never
        # match a catalog key again - frozen in that language for the rest
        # of the session while every tooltip around it switched. The local
        # keeps tests/test_i18n.py's runtime sweep happy, which flags a
        # catalogued literal handed straight to setToolTip in a closure.
        _re_log_tip = "Drag to resize the file explorers / log window split."
        re_log_splitter.handle(1).setToolTip(_re_log_tip)
        # Restored HERE, not in load_configuration_file's splitter loop: this
        # whole container is built lazily, the first time the Remote Explorer
        # view is shown, which is long after that loop has run (the same
        # reason the widget's own local ⇄ Next split is passed in).
        _re_log_pref = str(configuration_dictionary.get(
            SETTING_NEXTSYNC_RE_LOG_SPLITTER, "")).strip()
        if _re_log_pref:
            try:
                _top, _bot = (int(_v) for _v in _re_log_pref.split(",")[:2])
                # BOUNDED, not merely positive: a pane size past a few
                # thousand pixels can only be corruption, and Qt answers a
                # value over a C int with OverflowError - an
                # ArithmeticError, which the clause below would NOT catch.
                # Escaping here would abandon the rest of this lazy build
                # and leave the Remote Explorer view half-made for the
                # session. (OverflowError is in the clause too, for a
                # number that clears the bound on some future Qt.)
                if 0 < _top < SPLITTER_MAX_PANE_PX and \
                        0 < _bot < SPLITTER_MAX_PANE_PX:
                    re_log_splitter.setSizes([_top, _bot])
            except (TypeError, ValueError, OverflowError):
                pass

        def _re_on_log_splitter_moved(_pos, _index):
            # splitterMoved fires only for real drags, never for the setSizes
            # above, so a restore can never echo back into the file. The
            # dictionary is updated per move and the FILE once the drag pauses
            # (the 300 ms flush the local ⇄ Next split already shares).
            configuration_dictionary[SETTING_NEXTSYNC_RE_LOG_SPLITTER] = ",".join(
                str(_s) for _s in re_log_splitter.sizes())
            _re_splitter_flush.start()
        re_log_splitter.splitterMoved.connect(_re_on_log_splitter_moved)
        _lay.addWidget(re_log_splitter, 1)
        host._re_mini_log = mini
        host._re_mini_stack = mini_stack
        host._re_log_splitter = re_log_splitter
        host._re_container = container
        host.nextsync_log_stack.addWidget(container)
        _re_mini_sync_mode()
        _re_apply_item_colors()          # tint to the user's configured colours
        # Sync the cached sync root with the folder the widget opened on (it
        # is the sync root, and enables Start - on a first run too).
        host._re_sync_root = widget.sync_root() or ""
        widget.set_idle_status_provider(_re_idle_status)
        widget.set_idle_details_provider(_re_idle_details)
        _re_update_start_button()
        # Built after the UI language is known: walk it once so its
        # catalogued texts and tooltips are translated now AND their
        # English sources cached for the next language switch (the same
        # step the gallery takes for its lazily built pages).
        try:
            # The whole CONTAINER, not just the widget: the splitter, its
            # handle's tooltip and the mini log's stack are lazily built
            # too, and this is the walk that both translates them now and
            # caches their English sources for the next language switch.
            # (The walk swaps label/button/placeholder/tooltip texts; it
            # never touches QListWidget item text, so the mini log's lines
            # are left exactly as the console wrote them.)
            translate_widget_tree(container, current_ui_language())
        except Exception:                       # noqa: BLE001
            logging.exception("Remote explorer: initial translation failed")
        return widget

    # Soft green "breathing" pulse on the running indicator (same idea as the
    # SD-card transfer-arrow pulse) so it's obvious the server is live.
    def _re_start_play_pulse():
        _re_stop_play_pulse()
        steps = 22
        phase = {"n": 0}

        def _tick():
            phase["n"] = (phase["n"] + 1) % (2 * steps)
            pos = phase["n"]
            tri = pos / steps if pos <= steps else (2 * steps - pos) / steps
            a = int(70 + 150 * tri)
            try:
                host.nextsync_re_play_label.setStyleSheet(
                    "QLabel { color: #eafff0; font-weight: bold; padding: 4px 10px;"
                    " border-radius: 6px;"
                    f" background-color: rgba(46,204,113,{a});"
                    f" border: 1px solid rgba(46,204,113,{min(a + 60, 255)}); }}")
            except RuntimeError:
                pass
        timer = QTimer(host)
        timer.setInterval(55)
        timer.timeout.connect(_tick)
        timer.start()
        host._re_pulse_timer = timer

    def _re_stop_play_pulse():
        if host._re_pulse_timer is not None:
            host._re_pulse_timer.stop()
            host._re_pulse_timer = None
        try:
            host.nextsync_re_play_label.setStyleSheet("")
        except RuntimeError:
            pass

    # Soft yellow "breathing" pulse on the Start button while the Remote
    # Explorer is open but the server has not been started yet — the amber
    # counterpart to the green "running" pulse above, so it's obvious the
    # next step is to start the server.
    def _re_start_startbtn_pulse(color="yellow"):
        _re_stop_startbtn_pulse()
        steps = 22
        phase = {"n": 0}
        # Pulse colour encodes what the button is asking for:
        #   green  -> no sync root yet, prompting the user to pick a folder
        #   yellow -> sync root chosen, server not started ("start me")
        (r, g, b), fg = ((46, 204, 113), "#eafff0") if color == "green" \
            else ((241, 196, 15), "#3a2e00")

        def _tick():
            phase["n"] = (phase["n"] + 1) % (2 * steps)
            pos = phase["n"]
            tri = pos / steps if pos <= steps else (2 * steps - pos) / steps
            a = int(70 + 150 * tri)
            try:
                host.nextsync_re_start_button.setStyleSheet(
                    "QPushButton { color: %s; font-weight: bold;"
                    " padding: 4px 10px; border-radius: 6px;"
                    " background-color: rgba(%d,%d,%d,%d);"
                    " border: 1px solid rgba(%d,%d,%d,%d); }" % (
                        fg, r, g, b, a, r, g, b, min(a + 60, 255)))
            except RuntimeError:
                pass
        timer = QTimer(host)
        timer.setInterval(55)
        timer.timeout.connect(_tick)
        timer.start()
        host._re_start_btn_pulse_timer = timer

    def _re_stop_startbtn_pulse():
        if host._re_start_btn_pulse_timer is not None:
            host._re_start_btn_pulse_timer.stop()
            host._re_start_btn_pulse_timer = None
        try:
            host.nextsync_re_start_button.setStyleSheet("")
        except RuntimeError:
            pass

    def _re_auto_relisten():
        """Deferred restart of the listen server after the Next hung up
        (see _nextsync_on_re_disconnected). Skipped if the user restarted
        it themselves or left Remote Explorer mode in the meantime.

        "Left Remote Explorer mode" means CHOSE CLASSIC, and nothing else
        (9.7.51). This tested `currentIndex() != TRANSFER_SUBTAB_REMOTE`,
        which before the 9.7.38 merge meant exactly that - the bar held only
        the two NextSync experiences. The merge put the SD Card Utility in
        front of them, and since then a Next hanging up while the user was
        on the SD Card page (launching CSpect, say) never got its listener
        back: the console still said "restarting the listen server", and
        nothing listened. The SD Card page leaves the NextSync experience
        untouched (see _nextsync_on_mode_tab_changed), so on it the choice
        is the one last made between the other two."""
        if host._re_running:
            return
        try:
            index = host.nextsync_mode_tabs.currentIndex()
        except RuntimeError:
            return
        if not transfer_relisten_allowed(
                index, getattr(host, "_nextsync_last_experience", "remote")):
            return
        _nextsync_start_listen_server()

    def _nextsync_on_re_disconnected():
        # The -listen session ended. If _re_running is already False we
        # stopped it ourselves (the Stop button / closing the view already
        # reset the state) - nothing to do. Otherwise the Next hung up on its
        # own: it pressed BREAK / sent "Bye", or the link dropped. The worker
        # thread has now exited (it emits disconnected from its finally), so
        # nothing is listening on the socket any more; a restarted
        # '.sync5 -listen' would just get "connection refused".
        if not host._re_running:
            return
        host._re_thread = None
        host._re_stop = None
        host._re_queue = None
        # Leave self._re_sig alone: we're running inside its own
        # disconnected() slot, and the next Start reassigns it anyway.
        host._re_running = False
        _re_stop_play_pulse()          # green "running" pulse off
        try:
            host.nextsync_re_play_label.setVisible(False)
        except RuntimeError:
            pass
        if getattr(host, "_re_had_connection", False):
            # A Next was connected and hung up on its own: relisten
            # automatically so the next '.sync5 -listen' just works — no
            # button press needed. Deferred so this slot (owned by the old
            # session's signals) unwinds first; the old worker closed its
            # socket before emitting disconnected, so the port is free.
            # Gated on a real prior connection so a session that never got
            # one (e.g. a failing bind emitting disconnected) can't loop.
            add_nextsync_log_window(
                # '.sync5' is a literal the Next must receive verbatim,
                # so it is interpolated rather than left inside the translation.
                ui_tr_now("Remote explorer: the Next disconnected (BREAK / Bye) "
                          "— restarting the listen server; run {command} on "
                          "your Next to reconnect.").format(
                              command="'.sync5'"))
            QTimer.singleShot(250, _re_auto_relisten)
            return
        add_nextsync_log_window(ui_tr_now(
            "Remote explorer: the Next disconnected (BREAK / Bye). "
            "Press 'Start Remote Explorer NextSync server' to accept a new "
            "connection."))
        # Restore the button to "Start" (and pulse it, if still in view and a
        # sync root is set) so the user can accept a fresh connection.
        _re_update_start_button()

    def _re_notify_session_toast(connected):
        """5 s toast whenever the Next connects to / disconnects from the
        Remote Explorer '.sync5 -listen' session. The session lives on the
        NextSync tab but the user may be anywhere in the app (the SD Card
        explorers' 'Send via NextSync' actions hinge on this state), so
        the state change is announced wherever they are. The worker also
        emits 'disconnected' from its finally when a listener that never
        saw a Next winds down (manual stop, failed bind) — gating on
        _re_had_connection filters those out, exactly as the
        auto-relisten does."""
        if connected:
            host._show_toast(
                "Next connected",
                "A Next is now connected to the NextSync Remote Explorer.",
                variant="green", duration_ms=5000)
        elif getattr(host, "_re_had_connection", False):
            host._show_toast(
                "Next disconnected",
                "The Next disconnected from the NextSync Remote Explorer.",
                variant="yellow", duration_ms=5000)

    def _nextsync_on_re_port_in_use(port):
        # The listen server could not bind: the port is already held, almost
        # always by another running ZX-Next-Unite (or a standalone NextSync
        # server). Reset to "not started" and warn with a yellow toast.
        # Clearing _re_running here also makes the disconnected() slot that
        # follows (emitted from the worker's finally) skip its misleading
        # "the Next disconnected" message.
        host._re_thread = None
        host._re_stop = None
        host._re_queue = None
        host._re_running = False
        _re_stop_play_pulse()
        try:
            host.nextsync_re_play_label.setVisible(False)
        except RuntimeError:
            pass
        add_nextsync_log_window(ui_tr_now(
            "Remote explorer: port {port} is already in use — is another "
            "ZX-Next-Unite (or NextSync server) already running?").format(
                port=port))
        host._show_toast(
            "NextSync server not started",
            ui_tr_now(
                "Port {port} is already in use.\nIs another ZX-Next-Unite "
                "instance (or a standalone NextSync server) already "
                "running?").format(port=port),
            variant="yellow", duration_ms=12000)
        _re_update_start_button()

    def _nextsync_start_listen_server():
        if host._re_running:
            return
        # A sync root is needed - and is never asked for: it is the folder
        # the left local pane shows, adopted here when a direct/programmatic
        # call arrives before one is on record. Only a real failure is left
        # to report: no folder at all can be used.
        if not _re_adopt_sync_root():
            add_nextsync_log_window(ui_tr_now(
                "No folder can be the sync root yet: browse to a folder in "
                "the left local file explorer, it becomes the sync root."))
            return
        # Can't run the listen server while a normal sync is in progress —
        # both servers bind port 2048. Cancel with a clear advisory.
        t = getattr(host, "_nextsync_thread", None)
        if t is not None and t.is_alive():
            add_nextsync_log_window(ui_tr_now(
                "Stop the running sync before starting the remote server."))
            host._show_toast(
                "Remote Explorer NextSync server not started",
                "You have already started a Classic nextsync server, "
                "please stop it first.",
                variant="yellow", duration_ms=10000)
            return
        widget = host._re_widget or _nextsync_build_remote_explorer()
        import queue as _queue_mod
        host._re_queue = _queue_mod.Queue()
        host._re_stop = threading.Event()
        host._re_sig = RemoteExplorerSignals()
        # Whether this session ever saw a Next connect — the automatic
        # relisten on disconnect is gated on it (see
        # _nextsync_on_re_disconnected).
        host._re_had_connection = False
        host._re_sig.connected.connect(
            lambda: setattr(host, "_re_had_connection", True))
        host._re_sig.connected.connect(widget.on_connected)
        host._re_sig.disconnected.connect(widget.on_disconnected)
        # Reset the pane's server state when the Next hangs up on its own
        # (BREAK / Bye / dropped link), so the user must press Start again.
        host._re_sig.disconnected.connect(_nextsync_on_re_disconnected)
        # Session toasts (5 s, every tab). AFTER _nextsync_on_re_disconnected:
        # that handler only reads _re_had_connection, and the auto-relisten
        # that resets it runs deferred — so the flag is still valid here.
        host._re_sig.connected.connect(
            lambda: _re_notify_session_toast(True))
        host._re_sig.disconnected.connect(
            lambda: _re_notify_session_toast(False))
        # Every report of a command (listing, got, put_done, op_done,
        # xfer_progress, drives, ident, error ...) reaches the widget
        # through ONE signal that names the seat it comes from: the widget
        # keeps an operation per seat, so a report must find the operation
        # of ITS Next whichever Next the pane shows by then. The worker
        # still emits each legacy signal first, byte for byte: the console,
        # the toasts and the bridge state below stay on those. Never
        # connect a per-command slot of the widget to its legacy signal as
        # well - the report would be handled twice.
        host._re_sig.seat_event.connect(widget.on_seat_event)
        # Terminal verdict of the remote .sync5 self-update macro: the log
        # is the durable record, the toast reaches the user whatever tab
        # is in front. The message arrives already translated (emit-site
        # ui_tr_now in zxnu_workers), so it passes through untouched; the
        # static title translates inside the _show_toast chokepoint.
        host._re_sig.dot_update.connect(_nextsync_on_dot_update)
        # The verify-after-put verdict (9.7.3): red log line + red toast.
        host._re_sig.put_verify_failed.connect(_nextsync_on_put_verify_failed)
        # Keep the HTTP bridge's /status state fresh. DirectConnection:
        # these run on the worker thread and only write plain fields, so
        # the bridge (its own threads) sees them without any event loop.
        _bst = host._re_bridge_state
        host._re_sig.connected.connect(
            lambda: _bst.update(connected=True), Qt.DirectConnection)
        host._re_sig.disconnected.connect(
            lambda: _bst.update(connected=False, current="", drives=None),
            Qt.DirectConnection)
        host._re_sig.drives.connect(
            lambda cur, ls: _bst.update(current=cur or "",
                                        drives=list(ls) if ls else None),
            Qt.DirectConnection)
        # Multi-Next roster (option B): the machine combo + switch refresh.
        host._re_sig.peers.connect(widget.on_peers)
        # 9.7.20: the roster changed (or a Next re-seated under its old sid
        # with Sessions Off): the bridge's cached /version-* answer for that
        # sid may now name a build that left.
        host._re_sig.peers.connect(lambda _p: _re_bridge_forget_idents())
        host._re_sig.log.connect(lambda s: add_nextsync_log_window(str(s)))
        # The widget's half of an error rides seat_event (above).
        host._re_sig.error.connect(lambda s: add_nextsync_log_window("Remote explorer: " + str(s)))
        host._re_sig.port_in_use.connect(_nextsync_on_re_port_in_use)
        host._re_thread = threading.Thread(
            target=run_remote_listen_server,
            args=(host._re_sig, host._re_queue, host._re_stop),
            # verify_crc (9.7.3): the Settings toggle, read by the worker
            # PER PUT — a flip applies to the next file, no restart (the
            # update_prompt_enabled shape above; the lambda runs on the
            # worker thread: a GIL-atomic dict.get of a whole string).
            # sessions (9.7.20): Settings → "NextSync — Sessions", read by
            # the worker PER DIAL — a flip applies to the next Next that
            # connects, no restart. Off = ONE seat, a newcomer replaces the
            # held link as the same machine coming back.
            # drop_silent_next (9.7.47): Settings → "Drop a silent Next
            # after 2 minutes", read by the worker at every idle tick of a
            # Next seat dialing from another machine — a flip applies at
            # once. Off = such a seat keeps the 620 s limit, no drop.
            # bridge_xfer_at (9.7.47): the HTTP bridge's bodies in motion,
            # one input of those seats' transfer hold.
            kwargs={"control": host._re_control,
                    "verify_crc": lambda: nextsync_verify_crc_enabled(configuration_dictionary),
                    "sessions": lambda: nextsync_sessions_enabled(configuration_dictionary),
                    "drop_silent_next": lambda: nextsync_drop_silent_next_enabled(configuration_dictionary),
                    "bridge_xfer_at": _re_bridge_body_at},
            daemon=True)
        host._re_thread.start()
        host._re_running = True
        _re_stop_startbtn_pulse()   # started now: drop the yellow "start me" pulse
        host.nextsync_re_start_button.setText(
            ui_tr_now("⏹ Stop Remote Explorer NextSync server"))
        host.nextsync_re_play_label.setText("▶  Remote Explorer NextSync server running")
        host.nextsync_re_play_label.setVisible(True)
        _re_start_play_pulse()
        # 3 s confirmation (also the QMenu start path on the SD Card tab):
        # the {command} is a Next-side literal, so it is interpolated rather
        # than sitting inside the translatable template.
        host._show_toast("NextSync server started",
                         ui_tr_now("You can now start your Next {command} "
                                   "dot command.").format(
                             command="'.sync5'"),
                         variant="green", duration_ms=3000)

    def _nextsync_stop_listen_server():
        # Ask the Next to leave -listen first: the worker delivers "Q" (quit)
        # on the Next's next poll, so the Next tears down its own connection
        # and returns to BASIC instead of sitting there waiting on the socket.
        # Give it a moment to be sent BEFORE forcing the socket shut with the
        # stop event (which would drop the link without saying goodbye).
        q = host._re_queue
        t = host._re_thread
        # Is a Next actually on the line? The 10 s goodbye grace below only
        # makes sense for a CONNECTED session: while merely listening the
        # worker sits in accept() and never polls the command queue, so the
        # "Q" cannot be delivered and there is no dot to say goodbye to —
        # waiting used to make Ctrl-C take ~11 s on an idle listener.
        connected = bool(getattr(getattr(host, "_re_widget", None),
                                 "_connected", False))
        if q is not None:
            try:
                # Drop everything still queued first: the transfer currently
                # in flight (if any) completes untouched, and "quit" becomes
                # the very next command the Next polls — so it leaves listen
                # mode at a clean file boundary instead of the stop event
                # below forcing the socket shut mid-batch (a half-written
                # file on the Next).
                _re_drain()
                # ...and what a seat still holds on its OWN queue: the
                # rest of an operation that carried on while the pane
                # drove another Next. A seat serves its own queue before
                # the shared one, so the goodbye would wait behind that
                # whole batch.
                _re_drain_seat(None)
                q.put(("quit",))
            except Exception:
                # Load-bearing: if the goodbye can't be queued the Next is
                # left waiting (the dotN-hang class of bug), so make it
                # visible in the log rather than swallowing it silently.
                logging.exception("Remote Explorer: failed to queue the quit command")
        if connected and t is not None and t.is_alive():
            # Generous bound: the in-flight file must finish before the Next
            # polls again and receives the "Q" (slow Wi-Fi links move tens
            # of KB/s). Only after this do we force the socket shut.
            t.join(timeout=10.0)        # worker sends "Q", then exits cleanly
        # Fallback (and the whole path while unconnected): end the loop —
        # the accept() poll notices the stop event within its 1 s timeout.
        if host._re_stop is not None:
            host._re_stop.set()
        if t is not None and t.is_alive():
            t.join(timeout=1.0 if connected else 2.0)
        host._re_thread = None
        host._re_stop = None
        host._re_queue = None
        host._re_sig = None
        host._re_running = False
        _re_stop_play_pulse()
        try:
            host.nextsync_re_play_label.setVisible(False)
        except RuntimeError:
            pass
        # Back to "not started": restore the button (Start + pulse if a sync
        # root is set and we're still in view, else the disabled prompt).
        _re_update_start_button()
    # Exposed so app-exit paths (window close / Ctrl-C) can say goodbye to a
    # connected Next before the process dies. Safe/idempotent to call twice.
    host._nextsync_stop_listen_server_fn = _nextsync_stop_listen_server

    _RE_SEND_SWITCH_WAIT_S = 20

    def _re_pick_send_session(then):
        """Ask WHICH connected Next a gallery "Send via NextSync" goes to,
        then run *then()* with the Remote Explorer driving that machine.

        The send lands in the folder the Next pane shows, i.e. on the DRIVEN
        machine. With two or more Nexts seated the user is asked (the driven
        one preselected, the session tabs' own labels). Picking another one
        asks the worker for the baton - the same request the machine combo
        and the session tabs make - and *then* runs once that machine's
        listing has landed, so remote_cwd() is ITS folder. With fewer than
        two Nexts, or no live widget, *then* runs at once. Cancel sends
        nothing; so does a switch that gets no listing in time."""
        widget = getattr(host, "_re_widget", None)
        if (widget is None or not getattr(host, "_re_running", False)
                or not getattr(widget, "_connected", False)):
            then()
            return
        peers = list(getattr(widget, "_peer_map", []) or [])
        if len(peers) < 2:
            then()
            return
        # Each Next has its own operation now (9.8.4): a busy one is
        # never offered - a send to it could only answer "busy", and the
        # pane, once there, lists nothing until its operation ends.
        seat_busy = getattr(widget, "seat_busy", None)
        shown_busy = (getattr(widget, "_op_active", False)
                      or getattr(widget, "_precheck", None) is not None)

        def _busy(sid):
            if seat_busy is not None:
                return bool(seat_busy(sid))
            return sid == widget._peer_active and shown_busy

        shown_busy = _busy(widget._peer_active)
        if shown_busy:
            can_leave = getattr(widget, "can_show_another", None)
            if can_leave is None or not can_leave():
                # The pane cannot leave the Next it shows (a paste check,
                # a chain that reads the pane later): the switch would be
                # refused; let the send report "busy".
                then()
                return
        idle = [(sid, addr) for sid, addr in peers if not _busy(sid)]
        if not idle or (not shown_busy and len(idle) < 2):
            # Nothing to choose between: the Next on show, or - every Next
            # at work - the send's own "busy".
            then()
            return
        labels = [widget._machine_label(sid, addr) for sid, addr in idle]
        current = 0
        for i, (sid, _addr) in enumerate(idle):
            if sid == widget._peer_active:
                current = i
                break
        picked, okd = QInputDialog.getItem(
            host, ui_tr_now("Choose the Next"),
            (ui_tr_now("Several Nexts are connected to the Remote Explorer.\n"
                       "Choose the one to send to\n"
                       "(the Next the Remote Explorer shows is busy, so it "
                       "is not in the list):")
             if shown_busy else
             ui_tr_now("Several Nexts are connected to the Remote Explorer.\n"
                       "Choose the one to send to\n"
                       "(the one the Remote Explorer shows is selected by "
                       "default):")),
            labels, current, False)
        if not okd or picked not in labels:
            return
        sid = idle[labels.index(picked)][0]
        if sid == widget._peer_active:
            then()
            return
        seq0 = widget._listing_seq
        deadline = time.monotonic() + _RE_SEND_SWITCH_WAIT_S
        add_nextsync_log_window(ui_tr_now(
            "Send via NextSync: switching the Remote Explorer to "
            "{machine} …").format(machine=picked))
        widget._request_machine(sid)

        def _wait():
            w = getattr(host, "_re_widget", None)
            if w is not widget:
                return
            try:
                ready = (w._connected and w._peer_active == sid
                         and w._listing_seq != seq0)
            except RuntimeError:
                return                  # widget torn down
            if ready:
                then()
                return
            if time.monotonic() > deadline:
                host._show_toast(
                    "Could not switch to that Next",
                    ui_tr_now("The Remote Explorer got no listing from "
                              "{machine} in time, so nothing was "
                              "sent.").format(machine=picked),
                    variant="yellow", duration_ms=10000)
                return
            QTimer.singleShot(150, _wait)

        QTimer.singleShot(150, _wait)

    host._re_pick_send_session = _re_pick_send_session

    def _re_try_send_folder(folder):
        """The gallery panes' "Send via NextSync" door: with two or more
        Nexts seated the user first picks the one to send to
        (_re_pick_send_session), then _re_send_folder_now does the send.
        Returns what _re_send_folder_now documents; a send waiting on the
        picker counts as handled (True)."""
        widget = getattr(host, "_re_widget", None)
        if (getattr(host, "_re_running", False) and widget is not None
                and getattr(widget, "_connected", False)
                and folder and os.path.isdir(folder)
                and len(getattr(widget, "_peer_map", []) or []) >= 2):
            _re_pick_send_session(lambda: _re_send_folder_now(folder))
            return True
        return _re_send_folder_now(folder)

    def _re_send_folder_now(folder):
        """Route a gallery-pane "Send via NextSync" through the live Remote
        Explorer '.sync5 -listen' session instead of the classic one-shot
        sync server.

        Handles the send only when the Remote Explorer server is running —
        the classic server could never even bind then, the listen session
        already holds port 2048. With a Next connected, *folder* (the
        downloaded per-item folder / itch.io install dir) is recreated
        under the Remote Explorer's current Next directory: each
        sub-directory is made with "mkdir" before its files are "put", so
        the item lands with the same relative layout a classic sync of that
        folder's parent would create. A green toast confirms success; Next-
        side failures are red-toasted (with descriptions) by the widget's
        operation tracker. Returns True when the send was handled here
        (including the advisory cases), False -> caller runs classic sync."""
        if not getattr(host, "_re_running", False):
            return False
        widget = getattr(host, "_re_widget", None)
        if widget is None:
            return False
        if not getattr(widget, "_connected", False):
            # Server up but no Next yet: cancel the send (a classic sync
            # would just die on the taken port) and tell the user how to
            # proceed. 30 s so it survives the walk to the Next.
            host._show_toast(
                "You have started a Remote Explorer nextsync server already",
                "Start '.sync5' on your Next and retry "
                "again (canceling the upload / send process for now).",
                variant="yellow", duration_ms=30000)
            return True
        if not (folder and os.path.isdir(folder)):
            return False
        # The remote paths the widget's folder upload will create (kept in
        # step with RemoteExplorerWidget._enqueue_dir_upload), for the log
        # line and the success toast.
        cwd = widget.remote_cwd()
        base = cwd if cwd.endswith("/") else cwd + "/"
        top = os.path.basename(os.path.normpath(folder).rstrip("/\\")) or "dir"
        sent = []
        for _root, _dirs, _files in os.walk(folder):
            _dirs.sort()
            rel = os.path.relpath(_root, folder).replace(os.sep, "/")
            rdir = base + top if rel in (".", "") else base + top + "/" + rel
            for _name in sorted(_files):
                sent.append(rdir + "/" + _name)
        if not sent:
            add_nextsync_log_window(ui_tr_now(
                "Send via NextSync: nothing to send in {folder}.").format(
                    folder=folder))
            return True

        def _done(ok, fails):
            if not ok:
                # Failures were already red-toasted (with the per-file
                # descriptions) by the Remote Explorer; a user cancel or a
                # disconnect needs no success banner either way.
                return
            if len(sent) == 1:
                body = ui_tr_now("file {path}").format(path=sent[0])
            else:
                body = (ui_tr_now("{n} files:").format(n=len(sent))
                        + "\n" + "\n".join(sent[:5]))
                if len(sent) > 5:
                    body += "\n" + ui_tr_now("…and {n} more").format(
                        n=len(sent) - 5)
            host._show_toast("✅  Sent via Remote Explorer", body,
                             variant="green", duration_ms=8000)

        state = widget.send_local_paths(
            [folder], title="Sending via Remote Explorer…", on_done=_done)
        if state == "busy":
            host._show_toast(
                "Remote Explorer is busy",
                "Another transfer is still running — wait for it to "
                "finish, then try again.",
                variant="yellow", duration_ms=8000)
            return True
        if state != "queued":
            return False
        add_nextsync_log_window(ui_tr_now(
            "Sending {folder} via Remote Explorer (-listen) → {target} …"
        ).format(folder=folder, target=cwd))
        return True


    def _re_zxnr_route():
        """How a ZX Next Remote package can reach the Next right now: the
        widget's own classifier, plus the state that exists BEFORE the widget
        does (9.7.11). Kinds: "no-server", "offline", "blocked", "upgrade",
        "flat" — see RemoteExplorerWidget.zxnr_send_route. The tuple is
        (kind, sid, flavor, detail, default_dir)."""
        if not getattr(host, "_re_running", False):
            return ("no-server", None, "", "", "")
        widget = getattr(host, "_re_widget", None)
        if widget is None:
            return ("no-server", None, "", "", "")
        return widget.zxnr_send_route()
    host._re_zxnr_route = _re_zxnr_route

    def _re_zxnr_send_package(folder, version, remote_dir="",
                              expect=""):
        """Send ONE chosen ZX Next Remote package folder to the Next on the
        line (9.7.11): through the self-update macro when the Next is RUNNING
        ZX Next Remote — the other flavors' builds and deploypak.txt's files
        first, then stage/verify/swap and the marked quit that soft-resets it
        — otherwise as a plain FLAT send into *remote_dir*.

        The route is classified AGAIN here: the caller's pickers are modal and
        the baton can move — or the Next go away — while one is open (the rule
        _accept_update_offer follows, 9.7.2). *expect* is the kind the caller
        classified BEFORE those dialogs, and a route that changed is REFUSED,
        never silently swapped for the other one — the two are not
        interchangeable in either direction. An upgrade that degraded to a
        flat send would arrive with no destination (the caller only prompts
        for one on the flat route) and drop the whole package in the drive
        root; a flat send that became an upgrade would swap the .nex a Next is
        running, having skipped the complete-package filter and the downgrade
        confirmation that only the upgrade picker applies.

        Returns ``(ok, message)``; *message* is an English reason the caller
        shows (a self-update advisory, documented untranslated), empty on
        success. On the upgrade route ok=True only means the macro was handed
        to the session: it never runs under the operation tracker, so there is
        no on_done — its verdict arrives later as the worker's
        dot_update(ok, message, brand) toast, titled after the brand
        (9.7.10)."""
        widget = getattr(host, "_re_widget", None)
        kind, sid, flavor, detail, _dflt = _re_zxnr_route()
        if widget is None or kind in ("no-server", "offline"):
            return (False, "No Next is on the line any more — press "
                           "“Send via NextSync” again.")
        if kind == "blocked":
            return (False, "The Next on the line is running ZX Next Remote, "
                           "but this app cannot update it: " + detail + ".")
        if expect and kind != expect:
            return (False, "The Next on the line changed while you were "
                           "choosing — press “Send via NextSync” again.")
        if kind == "upgrade":
            # False = a refusal or the user's Cancel inside the macro's own
            # confirm. Those all speak for themselves (a QMessageBox, or a
            # line in this widget's log), so the message is empty: the caller
            # only needs to stop saying "Sending…".
            started = widget._update_zxnr_on_session(sid, flavor, detail,
                                                    package=folder)
            return (True, "") if started else (False, "")
        plan, problems = zxnextremote_package_plan(folder)
        if problems:
            return (False, "Could not send the ZX Next Remote package: "
                           + "; ".join(problems) + ".")
        if not (remote_dir or "").strip():
            # An UNSET destination must never quietly become "/" (which is
            # what _norm_remote_dir makes of it) — that would drop the whole
            # package in the root of the Next's drive. A "/" the user typed
            # on purpose is honoured; only a missing one is refused.
            return (False, "No folder on the Next was chosen — press "
                           "“Send via NextSync” again.")
        # ONE composition of the destination, so the toast and the log name
        # exactly where the files went: send_package_plan normalises through
        # _norm_remote_dir (a missing leading slash, "..", a drive-relative
        # path, the drive letter's case), and a raw echo of what was typed
        # would name a path that does not exist on the card.
        remote_dir = _norm_remote_dir(remote_dir)
        base = remote_dir.rstrip("/")
        sent = [base + "/" + step[-1] for step in plan if step[0] == "put"]

        def _done(ok, fails):
            if not ok:
                # Failures were already red-toasted per file by the widget's
                # operation tracker; a user cancel needs no banner either way.
                return
            if len(sent) == 1:
                body = ui_tr_now("file {path}").format(path=sent[0])
            else:
                body = (ui_tr_now("{n} files:").format(n=len(sent))
                        + "\n" + "\n".join(sent[:5]))
                if len(sent) > 5:
                    body += "\n" + ui_tr_now("…and {n} more").format(
                        n=len(sent) - 5)
            host._show_toast("✅  Sent via Remote Explorer", body,
                             variant="green", duration_ms=8000)

        state = widget.send_package_plan(
            plan, remote_dir, title="Sending via Remote Explorer…",
            on_done=_done)
        if state == "queued":
            add_nextsync_log_window(ui_tr_now(
                "Sending {folder} via Remote Explorer (-listen) → {target} …"
            ).format(folder=folder, target=remote_dir))
            return (True, "")
        if state == "busy":
            return (False, "The Remote Explorer is still running another "
                           "transfer — wait for it to finish and try again.")
        if state == "too-long":
            return (False, "That folder makes at least one path on the Next "
                           "longer than the {} bytes a listener accepts (the "
                           "NextSync console names it) — choose a shorter "
                           "folder. Nothing was sent.".format(
                               RE_MAX_REMOTE_PATH))
        return (False, "Nothing in that package could be sent.")
    host._re_zxnr_send_package = _re_zxnr_send_package

    def _nextsync_re_toggle_server():
        if host._re_running:
            _nextsync_stop_listen_server()
        else:
            _nextsync_start_listen_server()
    host._nextsync_re_toggle_server = _nextsync_re_toggle_server

    def _re_confirm_stop():
        """True when a Stop asked for by the USER may go ahead: at once
        with no operation running, else after a question (default No).

        The modal progress dialog used to make the Stop button unreachable
        during a transfer; with the progress in a panel it is live, and the
        stop cuts the file in flight after its ten-second goodbye. Asked at
        the user's two doors only (the Start / Stop button, the SD Card
        tab's menu entry): the stop closure itself stays unquestioned for
        the app's exit, the auto-relisten and the MCP server's tool."""
        widget = getattr(host, "_re_widget", None)
        try:
            busy = bool(widget is not None and widget.any_op_active())
        except Exception:                               # noqa: BLE001
            busy = False
        if not busy:
            return True
        return QMessageBox.question(
            host, ui_tr_now("Transfer in progress"),
            ui_tr_now("A transfer with a Next is still running. Stop the "
                      "Remote Explorer server anyway? The transfer will be "
                      "stopped."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes
    host._re_confirm_stop = _re_confirm_stop

    def _nextsync_re_start_button_clicked(*_args):
        # The button: Stop asks first while a transfer runs. Through the
        # host attribute, so what a caller (or a test) put there is what
        # the click runs.
        if host._re_running and not _re_confirm_stop():
            return
        host._nextsync_re_toggle_server()

    def _nextsync_toggle_remote_explorer(checked):
        # The NextSync experience last shown, in memory and whatever the
        # restore flags say (the persisted setting is skipped while one is
        # set): _re_auto_relisten reads it when the user is on the SD Card
        # page, which leaves the experience as it was (9.7.51).
        host._nextsync_last_experience = "remote" if checked else "classic"
        if checked:
            _nextsync_build_remote_explorer()
            # The stack entry is the container (explorer + mini log).
            host.nextsync_log_stack.setCurrentWidget(host._re_container)
            _re_mini_sync_mode()
            # Swap the normal sync controls for the dedicated server control.
            host.nextsync_prepare_server.setVisible(False)
            host.nextsync_start_server.setVisible(False)
            host.nextsync_cancel_server.setVisible(False)
            host.nextsync_sync_mode_group.setVisible(False)
            host.nextsync_slowtransfer_checkbox.setVisible(False)
            # The retro-log toggle ("🎮 Retro" / "🖼 Switch to 'Classic' view
            # mode") is meaningless
            # here — the log window is replaced by the file explorer — so hide
            # it in Remote Explorer mode (restored on the Classic tab).
            host.nextsync_pygame_button.setVisible(False)
            host.nextsync_re_start_button.setVisible(True)
            host.nextsync_re_play_label.setVisible(host._re_running)
            # Set the button state: disabled with a "browse to a folder"
            # prompt while no folder can be the sync root, else "Start"
            # (pulsing yellow).
            _re_update_start_button()
            # Give the Remote Explorer the full width AND the full height:
            # hide the local file explorer column (with its SyncIgnore /
            # SyncPoint buttons), the name filter and — since 9.6.0 — the
            # classic drive switcher. That combo used to be left behind
            # here as the Remote Explorer's way to change drive, alone on
            # its row: it stretched across the entire window, cost a row of
            # height and pushed the local pane out of line with the Next
            # pane (reported). The Remote Explorer carries its own drive
            # combo in its nav row now, where the SD Card tab's local pane
            # has always had one, so this row can empty out completely.
            host.nextsync_fileexplorer_and_buttons_container.setVisible(False)
            # setRowVisible, not three setVisible calls: hiding the widgets
            # leaves a zero-height row that still takes the form's vertical
            # spacing, which is part of the dead band this removes.
            host.nextsync_form.setRowVisible(
                host._nextsync_classic_bar_row, False)
            # The full walkthrough is for the EMPTY state only: with a sync
            # root already set (or the server already running) it read like
            # the app had forgotten the root it was actively using.
            if (not getattr(host, "_re_sync_root", "")
                    and not getattr(host, "_re_running", False)):
                add_nextsync_log_window(
                    ui_tr_now(
                        "Remote explorer: navigate to a folder in the left file "
                        "explorer, click 'Start Remote Explorer NextSync server', "
                        "then run {command} on your Next.").format(
                            command="'.sync5'"))
        else:
            # The listen server SURVIVES leaving the Remote Explorer view
            # (2026-08-07). Stopping it here sent a protocol 'Q' — or, with
            # a transfer in flight, a force-close after the goodbye grace —
            # every time the user flipped to the Classic tab to watch the
            # console… which is exactly where the HTTP bridge lines print.
            # The bridge rides this same session, so a peek at the log
            # killed the peer's connection ("Server quit." / "put FAIL
            # link down r1" on the Next) and every later bridge call
            # answered 503, looking like a phantom server crash. Stopping
            # is now only ever explicit: the Start/Stop button, the SD
            # tab's context menu, or app exit.
            _re_stop_startbtn_pulse()   # leaving the RE view: drop the pulse
            if getattr(host, "_re_running", False):
                add_nextsync_log_window(ui_tr_now(
                    "Remote explorer: server keeps running in the "
                    "background — stop it from the Remote Explorer view."))
            # Restore the log view that matches the current retro/classic
            # choice — NOT always the classic list. Forcing the list here
            # while retro mode is on desyncs the retro toggle: the button
            # still reads "🖼 Switch to 'Classic' view mode" (checked) but the
            # plain list shows, so
            # the user's next press merely unchecks it with no visible change
            # ("Retro doesn't switch on the first press").
            if getattr(host, "_nextsync_pygame_on", False) and \
                    host._nextsync_retro_log is not None:
                host.nextsync_log_stack.setCurrentWidget(host._nextsync_retro_log)
                host._nextsync_retro_log.start()
            else:
                host.nextsync_log_stack.setCurrentWidget(host.nextsync_log)
            host.nextsync_re_start_button.setVisible(False)
            host.nextsync_re_play_label.setVisible(False)
            # Restore the normal sync controls.
            host.nextsync_prepare_server.setVisible(True)
            host.nextsync_sync_mode_group.setVisible(True)
            host.nextsync_slowtransfer_checkbox.setVisible(True)
            # Bring the retro-log toggle back (hidden in Remote Explorer mode).
            host.nextsync_pygame_button.setVisible(True)
            # Restore the local file explorer column, the name filter and
            # the classic drive switcher (Windows only — there is no drive
            # letter to switch on the other platforms, and it has been
            # hidden since construction there).
            host.nextsync_fileexplorer_and_buttons_container.setVisible(True)
            host.nextsync_form.setRowVisible(
                host._nextsync_classic_bar_row, True)
            # setRowVisible shows EVERY widget in the row, the drive combo
            # included — and there is no drive letter to switch outside
            # Windows, where it has been hidden since construction.
            host.nextsync_diskdrive.setVisible(platform.system() == "Windows")
            nextsync_hide_start_cancel_buttons()
        # Persist the open/closed choice so the NextSync tab reopens in the
        # same view next launch. Skipped while restoring the saved choice at
        # startup (and save_configuration_file is a no-op during _initialising).
        if not getattr(host, "_re_open_restoring", False):
            try:
                configuration_dictionary[SETTING_NEXTSYNC_REMOTE_EXPLORER] = (
                    "true" if checked else "false")
                save_configuration_file()
            except Exception:
                pass

    def _transfer_sync_stack(index=None):
        """Show the page the sub-tab bar is pointing at.

        The bar is built here but the stack it drives is assembled later, in
        zxnu_main, so this getattr-guards it and zxnu_main calls it once by
        hand after adding the pages. Only the SD Card sub-tab has a page of
        its own: Remote Explorer and Classic sync are both the NextSync page,
        which switches between them internally.
        """
        stack = getattr(host, "transfer_stack", None)
        if stack is None:
            return
        if index is None:
            try:
                index = host.nextsync_mode_tabs.currentIndex()
            except RuntimeError:
                return
        stack.setCurrentIndex(0 if index == TRANSFER_SUBTAB_SDCARD else 1)
    host._transfer_sync_stack = _transfer_sync_stack

    def _nextsync_on_mode_tab_changed(index):
        """The merged Transfer tools tab's sub-tab bar changed.

        TRANSFER_SUBTAB_SDCARD / _REMOTE / _CLASSIC. Reuse the toggle logic
        for the two NextSync experiences: `checked` there means "Remote
        Explorer active".

        Moving to the SD Card page deliberately does NOT call that toggle.
        It persists SETTING_NEXTSYNC_REMOTE_EXPLORER on every call, so
        running it here would rewrite the user's Remote-Explorer-vs-Classic
        choice to "classic" every time they merely glanced at the SD card -
        and that choice is precisely what they must come back to. The
        NextSync page simply stays as it was, off screen.
        """
        _transfer_sync_stack(index)
        # Persist which sub-tab is open. Gated on its OWN flag, NOT on
        # _re_open_restoring: that one means "do not rewrite which NextSync
        # experience the user chose", and the two are set in different
        # places for different reasons. Starting the Remote Explorer server
        # from the SD Card pane sets only the old flag - it must not rewrite
        # the experience, but it DOES move the user to the Remote Explorer
        # sub-tab deliberately, and that is worth remembering.
        _restoring = getattr(host, "_transfer_subtab_restoring", False)
        if not _restoring:
            try:
                configuration_dictionary[SETTING_TRANSFER_SUBTAB] = \
                    TRANSFER_SUBTAB_TOKENS.get(index, "classic")
            except Exception:
                pass
        if index == TRANSFER_SUBTAB_SDCARD:
            # The toggle normally does the saving; it is not running here.
            if not _restoring:
                try:
                    save_configuration_file()
                except Exception:
                    pass
        else:
            _nextsync_toggle_remote_explorer(index == TRANSFER_SUBTAB_REMOTE)
        # Per-tool entry side effects (the SD card's idle glow and explorer
        # refresh, the NextSync auto-prepare and sub-tab animation). These
        # used to be main-tab work in on_tab_changed; they belong to the
        # sub-tab now, and that one helper is what all THREE entry paths
        # call - here, on_tab_changed and the deferred startup activation -
        # so they can never drift apart.
        _activate = getattr(host, "_activate_transfer_subtab", None)
        if _activate is not None:
            try:
                _activate(index)
            except Exception:
                logging.exception("transfer sub-tab activation failed")
    host.nextsync_mode_tabs.currentChanged.connect(_nextsync_on_mode_tab_changed)

    def _legacy_nextsync_tab_set_visible(on):
        """Show or hide the Legacy NextSync sub-tab (9.7.80).

        The tab is hidden unless Settings -> "Enable legacy NextSync tab" is
        on: the one-way push stays available, but the Remote Explorer is the
        NextSync a new user should meet. Hiding it also LEAVES that view,
        because a NextSync page still in its legacy state with no tab leading
        to it cannot be left again: from the tab itself the bar moves to the
        Remote Explorer (the handler persists both choices, as for a click),
        and from the SD Card page only the experience behind it is switched.

        Returns False - and changes nothing - when asked to hide the tab
        while its server runs: the Stop button lives on that tab, and the
        Remote Explorer's server cannot start beside it (both bind 2048).
        The index stays TRANSFER_SUBTAB_CLASSIC either way; setTabVisible
        moves no index.
        """
        tabs = host.nextsync_mode_tabs
        on = bool(on)
        if not on:
            t = getattr(host, "_nextsync_thread", None)
            if t is not None and t.is_alive():
                return False
            if tabs.currentIndex() == TRANSFER_SUBTAB_CLASSIC:
                tabs.setCurrentIndex(TRANSFER_SUBTAB_REMOTE)
            elif (host._re_container is None
                    or host.nextsync_log_stack.currentWidget()
                    is not host._re_container):
                _nextsync_toggle_remote_explorer(True)
        tabs.setTabVisible(TRANSFER_SUBTAB_CLASSIC, on)
        return True
    host._legacy_nextsync_tab_set_visible = _legacy_nextsync_tab_set_visible

    def _nextsync_build_retro_log():
        if host._nextsync_retro_log is not None:
            return host._nextsync_retro_log
        from zxnu_pygame import RetroLogWidget
        # scrollable live log: auto-follows the newest line, but the user can
        # scroll up (scrollbar / wheel) to read the history.
        widget = RetroLogWidget(
            scrollable=True, follow_tail=True, context_copy=True,
            font_px=getattr(host, "_retro_log_font_size",
                            DEFAULT_RETRO_LOG_FONT_SIZE))
        # Right-click font stepping (persisted via the Settings combo).
        widget.set_font_step_cb(lambda d: host._step_retro_log_font(d))
        widget.setMinimumHeight(NEXTSYNC_UI_HEIGTH)
        try:
            widget.enable_background(getattr(host, "_nextsync_pygame_anim", True))
        except Exception:
            pass
        # Seed the user's retro-log text color (Settings color picker).
        try:
            widget.set_text_color(qcolor_to_hex(host.img_color_retro_log))
        except Exception:
            pass
        # Seed it with the existing classic-log contents. The list shows
        # newest-first, so iterate bottom-up for chronological order.
        for i in range(host.nextsync_log.count() - 1, -1, -1):
            widget.append(host.nextsync_log.item(i).text())
        host._nextsync_retro_log = widget
        host.nextsync_log_stack.addWidget(widget)
        return widget

    def _nextsync_pygame_disable(reason=""):
        btn = host.nextsync_pygame_button
        btn.blockSignals(True)
        btn.setChecked(False)
        btn.setText(ui_tr_now("🎮 Retro"))
        btn.blockSignals(False)
        btn.setEnabled(False)
        if reason:
            btn.setToolTip(reason)

    def _nextsync_pygame_persist(enabled):
        # Skip writing while restoring the saved choice at startup so a
        # transient "pygame unavailable" never clobbers the user's pref.
        if getattr(host, "_nextsync_pygame_restoring", False):
            return
        try:
            configuration_dictionary[SETTING_NEXTSYNC_PYGAME_MODE] = (
                "true" if enabled else "false")
            save_configuration_file()
        except Exception:
            pass

    def _classic_log_showing():
        """Is the shared log stack showing the CLASSIC log (either of its two
        faces) rather than the Remote Explorer's container? The Retro toggle
        must only swap the Classic log's face: switching the stack while the
        Remote Explorer view is up replaced that whole view with the Classic
        retro log (9.7.52: reachable on a first run started with
        -start-remote-explorer-listener, where the first-run pygame default
        flips the toggle after the view opened). The Classic switch picks the
        right face itself when the user goes back there."""
        re_c = getattr(host, "_re_container", None)
        return re_c is None or host.nextsync_log_stack.currentWidget() is not re_c

    def _nextsync_on_pygame_toggled(checked):
        if checked:
            try:
                from zxnu_pygame import pygame_available
                ok, why = pygame_available()
            except Exception as exc:
                ok, why = False, str(exc)
            if not ok:
                _nextsync_pygame_disable(
                    f"{why}\nInstall with: pip install pygame-ce")
                add_nextsync_log_window(
                    ui_tr_now(
                        "Pygame mode unavailable — run: pip install pygame-ce"))
                return
            try:
                widget = _nextsync_build_retro_log()
            except Exception as exc:
                _nextsync_pygame_disable(f"Pygame init failed: {exc}")
                return
            host._nextsync_pygame_on = True
            host.nextsync_pygame_button.setText(ui_tr_now("🖼 Switch to 'Classic' view mode"))
            if _classic_log_showing():
                host.nextsync_log_stack.setCurrentWidget(widget)
            widget.start()
            _re_mini_sync_mode()       # the RE view's mini log follows
            _nextsync_pygame_persist(True)
        else:
            host._nextsync_pygame_on = False
            host.nextsync_pygame_button.setText(ui_tr_now("🎮 Retro"))
            if host._nextsync_retro_log is not None:
                host._nextsync_retro_log.stop()
            if _classic_log_showing():
                host.nextsync_log_stack.setCurrentWidget(host.nextsync_log)
            _re_mini_sync_mode()       # the RE view's mini log follows
            _nextsync_pygame_persist(False)

    host.nextsync_pygame_button.toggled.connect(_nextsync_on_pygame_toggled)


    # Sync mode — three mutually-exclusive radio buttons in a titled group.
    # The two original boolean settings are kept for backward compatibility:
    #   Incremental  -> SYNCONCE=false, ALWAYSSYNC=false  (continuous, skip known)
    #   Sync once    -> SYNCONCE=true,  ALWAYSSYNC=false  (one-shot)
    #   Always sync  -> SYNCONCE=false, ALWAYSSYNC=true   (continuous, send all)
    # The radios keep the historical attribute names so the server loop's
    # `.isChecked()` reads (sync-once / always-sync) work unchanged.
    host.nextsync_sync_mode_group = QGroupBox("Sync mode")
    _sync_mode_layout = QVBoxLayout(host.nextsync_sync_mode_group)
    _sync_mode_layout.setContentsMargins(8, 4, 8, 4)
    _sync_mode_layout.setSpacing(2)

    host.nextsync_syncincremental_radio = QRadioButton("Sync changed files (continuous)")
    host.nextsync_syncincremental_radio.setToolTip(
        "Keep listening and send only files that are new or changed since the\n"
        "last sync (skips files recorded in the sync point). The default mode.")
    host.nextsync_synconce_checkbox = QRadioButton("Sync once")
    host.nextsync_synconce_checkbox.setToolTip(
        "Perform a single sync and then stop the server.")
    host.nextsync_alwayssync_checkbox = QRadioButton("Always sync (send everything)")
    host.nextsync_alwayssync_checkbox.setToolTip(
        "Keep listening and send every file each time, ignoring the sync point.")

    host.nextsync_syncincremental_radio.setChecked(True)   # default mode

    _sync_mode_layout.addWidget(host.nextsync_syncincremental_radio)
    _sync_mode_layout.addWidget(host.nextsync_synconce_checkbox)
    _sync_mode_layout.addWidget(host.nextsync_alwayssync_checkbox)

    # An exclusive button group enforces "one or the other" automatically.
    host._nextsync_sync_mode_btngroup = QButtonGroup(host)
    host._nextsync_sync_mode_btngroup.setExclusive(True)
    host._nextsync_sync_mode_btngroup.addButton(host.nextsync_syncincremental_radio)
    host._nextsync_sync_mode_btngroup.addButton(host.nextsync_synconce_checkbox)
    host._nextsync_sync_mode_btngroup.addButton(host.nextsync_alwayssync_checkbox)

    def _on_sync_mode_toggled(_btn, checked):
        # Only the newly-selected radio drives a persist (avoids a double
        # save for the paired off/on toggles), and transient overrides from
        # the gallery "Send via NextSync" path are not written to config.
        if checked and not getattr(host, "_nextsync_sync_mode_transient", False):
            nextsync_sync_mode_changed()
    host._nextsync_sync_mode_btngroup.buttonToggled.connect(_on_sync_mode_toggled)

    host.nextsync_container_log_and_sync_buttons.addWidget(host.nextsync_sync_mode_group)


    host.nextsync_slowtransfer_checkbox = QCheckBox("Slow transfer")
    host.nextsync_slowtransfer_checkbox.setText("Slow transfer")
    #self.nextsync_alwayssync_checkbox.setChecked(True)
    host.nextsync_slowtransfer_checkbox.stateChanged.connect(nextsync_slowtransfer_checkbox_statechanged)
    host.nextsync_container_log_and_sync_buttons.addWidget(host.nextsync_slowtransfer_checkbox)


    host.nextsync_prepare_server = QPushButton("Prepare Server", host)
    host.nextsync_prepare_server.setText("Prepare Classic NextSync server")
    host.nextsync_prepare_server.clicked.connect(nextsync_perform_checks_and_prepare_server_start)

    host.nextsync_container_log_and_sync_buttons.addWidget(host.nextsync_prepare_server)



    host.nextsync_start_server = QPushButton("▶ Start Classic NextSync server", host)
    host.nextsync_start_server.setText("▶ Start Classic NextSync server")
    host.nextsync_start_server.clicked.connect(nextsync_start_server)

    # Cancel button is kept as a hidden widget (so the existing show/hide and
    # handler wiring stays valid) but is no longer added to the pane layout.
    # Cancelling an in-progress sync is done via the progress dialog's Stop.
    host.nextsync_cancel_server = QPushButton("Cancel NextSync Server", host)
    host.nextsync_cancel_server.setText("Cancel sync")
    host.nextsync_cancel_server.clicked.connect(nextsync_cancel_server_job)
    host.nextsync_cancel_server.setVisible(False)


    host.nextsync_container_log_and_sync_buttons.addWidget(host.nextsync_start_server)

    # Remote-explorer server control (shown only in Remote Explorer mode,
    # in place of the Prepare/Start buttons and the Sync mode group).
    host.nextsync_re_start_button = QPushButton("▶ Start Remote Explorer NextSync server", host)
    host.nextsync_re_start_button.setVisible(False)
    host.nextsync_re_start_button.clicked.connect(
        _nextsync_re_start_button_clicked)
    host.nextsync_container_log_and_sync_buttons.addWidget(host.nextsync_re_start_button)

    host.nextsync_re_play_label = QLabel("▶  Remote Explorer NextSync server running", host)
    host.nextsync_re_play_label.setAlignment(Qt.AlignCenter)
    host.nextsync_re_play_label.setVisible(False)
    host.nextsync_container_log_and_sync_buttons.addWidget(host.nextsync_re_play_label)




    host.horizontal12.addWidget(host.nextsync_log_and_sync_buttons_container)


    host.nextsync_form.addRow(host.horizontal14)

    nextsync_hide_start_cancel_buttons()

    host.nextsync_progressbar = QProgressBar()
    host.nextsync_progressbar.setGeometry(QRect(20, 10, 361, 23))
    host.nextsync_progressbar.setProperty("value", 0)
    host.nextsync_progressbar.setObjectName("progressBar")
    host.nextsync_progressbar.setVisible(False)

    host.horizontal15.addWidget(host.nextsync_progressbar)


    host.nextsync_form.addRow(host.horizontal15)

    # Read back by MainWindow.__init__ (see module docstring).
    host.nextsync_container = nextsync_container
    host._re_try_send_folder = _re_try_send_folder
