"""SD Card Utility tab: the dual local ⇄ disk-image explorer pane.

``SdCardExplorerPane`` is the first extraction of the strangler refactor that
shrinks ``MainWindow.__init__``: it owns the explorer pair's WIDGETS and the
navigation / model layer, while the heavy operation layer (hdfmonkey
transfers, deletes, context menus, drag & drop glue, the image load pipeline)
stays in ``zxnu_main.py`` for now and is reached through a small `hooks`
protocol. MainWindow keeps aliases to every widget under its historical
attribute names (``self.treeview``, ``self.image_treeview``, …), so the
remaining monolith code — and the offscreen test suite — keep working
unchanged while later sittings pull more logic across.

Owned by the pane (3-column grid, the pane itself is the grid container):

    row 0: [ Up|Refresh|"Local path:"|box ]   [ Up|Refresh|"Disk Image Explorer:"|box ]
    row 1: [ local file explorer ][ ⇄ buttons ][ disk image explorer + usage gauge ]
    row 2:                                     [ New Folder / Delete… buttons row ]

plus: the local QFileSystemModel/proxy/tree with all navigation (click
persistence, double-click, Up, Refresh, path-box commits, drive switching,
name filter) and the image QStandardItemModel/tree with its lazy "hdfmonkey
ls" population, find/reload/navigate, selection tracking, path box, filter,
recoloring and the usage-gauge widget.

Host protocol (all late-bound, so construction order in MainWindow barely
matters):

* ``host`` — the MainWindow. The pane READS host attributes
  (``threadpool``, ``right_disk_image_path``, ``img_color_*``) and WRITES the
  selection state the operation layer consumes:
  ``left_file_explorer_selection_file_name`` /
  ``left_file_explorer_selection_full_filename_path`` and
  ``image_selected_path`` / ``image_selected_paths`` /
  ``image_selected_is_dir``.
* ``hooks`` — a SimpleNamespace of callables provided by MainWindow:
  ``get_setting(key)->str`` / ``set_setting(key, value)`` / ``save_config()``,
  ``log(msg)``, ``set_treeview_properties()``,
  ``execute_hdf_monkey(cmd, image_path, extra_argv=...)``,
  ``is_image_loaded()->bool``, ``set_image_loaded(entries_or_none)``,
  ``update_usage_gauge(image_path)`` and
  ``on_local_navigate_side_effects()`` (the legacy NextSync prepare-button
  reset a local double-click has always performed).

The custom item-data roles of the image tree live here (single source; the
operation layer imports them from this module).
"""

import logging
import os
import platform

import shiboken6

from PySide6.QtCore import (QItemSelection, QItemSelectionModel,
                            QModelIndex, Qt, QTimer)
from PySide6.QtGui import QColor, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QSizePolicy,
    QSplitter,
    QStyle,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from zxnu_i18n import ui_tr_now
# The strip's tab widget is shared with the NextSync tab's Remote
# Explorer (where it was born) rather than copied: one painted widget
# means the two strips cannot drift apart. ColoredFileSystemModel rides in
# on the same argument (9.7.37): it was written for the Remote Explorer's
# local pane and its own docstring says it exists to "match the look of the
# SD Card Utility's image tree" - and this, the local tree sitting right
# beside that image tree, was one of the last two panes nobody had painted
# (the NextSync Classic sync tree followed in 9.7.39, which is when
# HostItemColors moved over there beside the model, to be shared). The
# import already runs in this direction and zxnu_remote_explorer imports
# nothing back, so there is no cycle and no new module to declare in
# pyproject.
from zxnu_remote_explorer import (ColoredFileSystemModel, EmulatorTab,
                                  HostItemColors, _ext_type_text,
                                  emulator_color_menu)
from zxnu_config import (MAX_PATH_HISTORY, SETTING_EXPLORERPATH,
                         SETTING_IMAGE_EXPLORERPATH,
                         SPLITTER_HANDLE_QSS_HORIZONTAL,
                         is_filetype_a_directory, normalize_history_folder)
from zxnu_pathhistorycombo import FolderHistoryCombo
from zxnu_workers import (CompactButton, DotDotFirstProxyModel, root_tree_at,
                          expanded_dirs, rescan_local_dir,
                          HdfTaskWorker, as_emulator_launch,
                          bind_select_all_except_updir)

# ---------------------------------------------------------------------------
# The disk image explorer is a lazily-populated tree: the image can be listed
# only through hdfmonkey, so every tree item carries its full in-image path
# plus the bookkeeping needed for lazy expansion.
# ---------------------------------------------------------------------------
# The image side's grid, top to bottom since 9.7.73: the path row, the nav
# row (Up / Refresh / filter), the tree. The transfer-arrow buttons sit in
# column 0 beside the tree, so zxnu_main places them by this name.
SDCARD_IMAGE_TREE_ROW = 2

IMG_PATH_ROLE = int(Qt.ItemDataRole.UserRole) + 1  # full path inside the image, e.g. "/games/manic.tap"
IMG_ISDIR_ROLE = int(Qt.ItemDataRole.UserRole) + 2  # bool: is this item a directory
IMG_LOADED_ROLE = int(Qt.ItemDataRole.UserRole) + 3  # bool: have this folder's children been loaded
IMG_LOADING_ROLE = int(Qt.ItemDataRole.UserRole) + 4  # bool: a background "ls" for this folder is in flight
IMG_UPDIR_ROLE = int(Qt.ItemDataRole.UserRole) + 5  # bool: the ".." row of the folder on show (no path of its own)


class SdCardExplorerPane(QWidget):
    """The SD Card tab's explorer pair (see the module docstring)."""

    def __init__(self, host, hooks, drive_combo, initial_root, local_filter_edit, image_filter_edit, transfer_buttons_container=None, image_buttons_container=None, parent=None, *, emulator_launchers=None, local_filter_label=None, image_filter_label=None):
        super().__init__(parent)
        self._host = host
        self._hooks = hooks
        self._drive_combo = drive_combo
        self._local_filter_edit = local_filter_edit
        self._image_filter_edit = image_filter_edit
        # Their labels (9.7.33). The host still CREATES all four widgets -
        # they keep their historical attribute names there and every
        # connection the host made - but this pane owns the two nav rows
        # they now sit on, so it is what places them.
        self._local_filter_label = local_filter_label
        self._image_filter_label = image_filter_label
        # host closure: () -> [(name, launch_callable)] for the emulators
        # that are installed and launchable right now, drawn as the
        # left-hand emulator strip. The pane deliberately knows nothing
        # about which emulators exist or how one is started - the same seam
        # the Remote Explorer's identical strip uses; without the hook the
        # strip never shows.
        self._emulator_launchers = emulator_launchers or (lambda: [])
        self._emulator_tabs = []

        # In-flight "hdfmonkey ls" workers are kept alive here until their
        # finished slot runs (Qt drops queued cross-thread signals when the
        # unparented signals object is GC'd), and the load generation
        # invalidates listings that complete after the tree was wiped.
        self._image_ls_workers = set()
        self._image_load_generation = 0
        # The folder the image explorer SHOWS, which is where uploads / New
        # Folder / paste / Up / Refresh point (9.7.73: the view is flat, one
        # folder at a time). See _image_show and image_dest_dir.
        self._image_anchor_dir = "/"

        # ---- local explorer (left pane) -----------------------------------
        self.model = None  # created below; kept as attributes for host aliases
        self._build_local_pane(initial_root)
        # ---- image explorer (right pane) -----------------------------------
        self._build_image_pane()
        # ---- path rows + grid ----------------------------------------------
        self._build_grid(transfer_buttons_container, image_buttons_container)

        # Seed the local path box with the folder the explorer starts on.
        self.local_sync_path_box()

    # ------------------------------------------------------------------ UI --
    def _build_local_pane(self, initial_root):
        from PySide6.QtWidgets import QFileSystemModel

        # PAINTED LIKE THE IMAGE TREE BESIDE IT (9.7.37). This was a plain
        # QFileSystemModel, and that one word was the whole difference between
        # this pane and the Remote Explorer's local pane: the OS's own
        # localised Size ("36,76 Ko"), its Type descriptions ("Markdo...",
        # "File F...", "text/p..."), its locale date order - and no per-item
        # colour at all, because the colours ARE this model's ForegroundRole,
        # not styling applied over it. Sharing the class gets all four back at
        # once and means the two local panes cannot drift apart again.
        #
        # The colours are read live off the host rather than snapshotted -
        # see HostItemColors for why a dict would be wrong here.
        self.model = ColoredFileSystemModel(HostItemColors(self._host), self)
        self.model.setRootPath("/")
        from PySide6.QtCore import QDir

        self.model.setFilter(~QDir.NoDotAndDotDot | QDir.NoDot)

        self.treeview = QTreeView()
        self.treeview.setSortingEnabled(True)
        # Allow selecting several entries at once so a multi-item drag onto the
        # image explorer uploads them all. Single-target actions (click handler,
        # rename, '->:') still use the current/primary selection.
        self.treeview.setSelectionMode(QAbstractItemView.ExtendedSelection)
        # No in-place editing, matching the Remote Explorer's local pane and
        # the image tree. A safeguard rather than a fix: QFileSystemModel is
        # READ-ONLY by default (measured in 9.7.39 - isReadOnly() True, no
        # ItemIsEditable), so no editor can open today, and this keeps it that
        # way should anything ever call setReadOnly(False). Renaming has its
        # own dialog (F2 / context menu), which is what the key handler in
        # zxnu_main.py calls.
        self.treeview.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.treeview.setUniformRowHeights(True)

        self.proxy_model = DotDotFirstProxyModel(recursiveFilteringEnabled=True, filterRole=QFileSystemModel.FileNameRole)
        self.proxy_model.setSourceModel(self.model)
        self.proxy_model.setSortCaseSensitivity(Qt.CaseInsensitive)
        self.proxy_model.setDynamicSortFilter(True)

        self.treeview.setModel(self.proxy_model)
        root_tree_at(self.treeview, self.proxy_model, self.model, initial_root)
        # Name / Type / Size / Modified, like the image tree on the right and
        # the Remote Explorer's local pane - QFileSystemModel's native order is
        # Name(0), Size(1), Type(2), Modified(3), so swap Size and Type
        # visually. MUST come after setModel(): with no model the header has no
        # sections and this is a silent no-op.
        #
        # VISUAL ONLY. swapSections moves the header's visual<->logical
        # mapping and nothing else, so every logical index the rest of the app
        # uses against this tree - selectedRows(0), sortByColumn(0),
        # setColumnWidth, the saved per-column widths, bind_select_all_except_updir
        # - keeps meaning exactly what it meant. The Remote Explorer has done
        # the same since it was written.
        self.treeview.header().swapSections(1, 2)
        self.treeview.setColumnWidth(0, 250)
        self.treeview.setColumnWidth(3, 130)
        self.treeview.doubleClicked.connect(self._on_local_double_clicked)
        self.treeview.clicked.connect(self._on_local_clicked)
        # Ctrl-A selects the folder's CONTENTS — never the ".." parent row
        # pinned on top (a select-all fed into delete/drag must not smuggle
        # the folder above in).
        bind_select_all_except_updir(
            self.treeview,
            lambda ix: self.model.fileName(
                self.proxy_model.mapToSource(ix)) == "..")
        # Context menu / key handling / drag & drop are operation-layer glue
        # and stay wired by MainWindow onto these widgets (via its aliases).

        if self._drive_combo is not None:
            self._drive_combo.activated.connect(self.update_root_drive)

        if self._local_filter_edit is not None:
            self._local_filter_edit.textChanged.connect(self.apply_local_filter)

    def _build_image_pane(self):
        self._img_folder_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        self._img_file_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)

        self.image_model = QStandardItemModel(self)
        self.image_treeview = QTreeView(self)
        self.image_treeview.setModel(self.image_model)
        self.image_treeview.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.image_treeview.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.image_treeview.setUniformRowHeights(True)
        self.image_treeview.setSortingEnabled(True)
        # FLAT since 9.7.73: one folder at a time, entered with a double-
        # click and left with '..' or Up - the local explorer beside it and
        # the Remote Explorer's Next pane work that way, and this one showed
        # every level at once behind expand arrows. The MODEL is still the
        # nested, lazily listed tree (so every reader that walks it or looks
        # a path up is unchanged); only the view is rooted at one folder.
        self.image_treeview.setRootIsDecorated(False)
        self.image_treeview.setItemsExpandable(False)
        self.image_treeview.setExpandsOnDoubleClick(False)
        self.image_treeview.doubleClicked.connect(self._on_image_double_clicked)
        self.image_model.layoutChanged.connect(self._image_pin_updir)
        self.image_treeview.expanded.connect(self._on_image_expanded)
        self.image_treeview.selectionModel().selectionChanged.connect(self._on_image_selection_changed)
        self.set_table_image_properties()

        if self._image_filter_edit is not None:
            self._image_filter_edit.textChanged.connect(self.apply_image_filter)

        # Usage gauge — sits directly below the image explorer table.
        self.image_usage_gauge = QProgressBar()
        self.image_usage_gauge.setRange(0, 100)
        self.image_usage_gauge.setValue(0)
        self.image_usage_gauge.setFormat("No image loaded")
        self.image_usage_gauge.setFixedHeight(18)
        self.image_usage_gauge.setToolTip("No SD card image is currently loaded.")
        self.image_usage_gauge.setTextVisible(True)

        self.image_explorer_container = QWidget()
        image_explorer_vbox = QVBoxLayout(self.image_explorer_container)
        image_explorer_vbox.setContentsMargins(0, 0, 0, 0)
        image_explorer_vbox.setSpacing(2)
        image_explorer_vbox.addWidget(self.image_treeview)
        image_explorer_vbox.addWidget(self.image_usage_gauge)

    def _build_grid(self, transfer_buttons_container, image_buttons_container):
        # Two bars per explorer, mirroring the NextSync Remote Explorer
        # (9.5.19 field request — the two tabs read the same now): the
        # Up / Refresh buttons stay in a nav bar ABOVE each tree, and the
        # editable path box sits in its own row directly BELOW the tree —
        # the image-side one right above the New Folder / Rename / Delete
        # buttons, exactly where the Remote Explorer keeps its Next path.
        # A history combo since 9.7.22 (it was a plain QLineEdit): the
        # folders reached here are remembered and persisted, the way the
        # image box above has remembered its images since 9.6.0. The
        # QLineEdit call sites below it - setText/text/editingFinished -
        # keep working through FolderHistoryCombo's compatibility surface.
        # No setClearButtonEnabled: the inline "x" would sit ~20px from the
        # new '✕' meaning something else entirely (blank the text vs forget
        # the remembered folder), which is the confusion the image row was
        # built to avoid - and it was inert here anyway, since an emptied
        # box fails os.path.isdir and the mirror puts the path straight back.
        self.local_file_explorer_path = FolderHistoryCombo(
            cap=MAX_PATH_HISTORY,
            on_changed=lambda _raw: self._hooks.save_config(),
            current_path=self.local_current_view_dir,
            log=lambda msg: self._hooks.log(msg),
            # This box FOLLOWS the tree, so nothing would ever enter the
            # list by double-clicking around: the menu entry is the way in.
            offer_remember=True)
        self.local_file_explorer_path.setPlaceholderText("Local folder path...")
        self.local_file_explorer_path.setToolTip(
            "Folder currently shown in the local file explorer below.\nType or paste a folder (or file) path and press Enter to navigate there;\nthe drive selector follows automatically.\nRecently used folders are remembered: pick one from the arrow, right-click\nfor list options, or press Delete on a dropdown entry to forget it."
        )
        self.local_file_explorer_path.editingFinished.connect(self._on_local_path_edited)
        self.local_file_explorer_path.pathActivated.connect(self._on_local_history_picked)
        self.local_file_explorer_path.rememberRequested.connect(
            self._on_local_remember_requested)
        self.local_path_clear = self.local_file_explorer_path.clear_button

        self.local_explorer_up_button = CompactButton("Up", self)
        self.local_explorer_up_button.setToolTip("Go up one folder in the local file explorer\n(same as double-clicking its '..' entry).")
        self.local_explorer_up_button.clicked.connect(self.local_explorer_up)

        self.local_explorer_refresh_button = CompactButton("Refresh", self, floor=72)
        self.local_explorer_refresh_button.setToolTip("Re-read the current local folder from disk.")
        self.local_explorer_refresh_button.clicked.connect(self.local_explorer_refresh)

        self.localexplorerlabel = QLabel()
        self.localexplorerlabel.setText("Local path: ")

        self.local_nav_row_container = QWidget()
        local_nav_row = QHBoxLayout(self.local_nav_row_container)
        local_nav_row.setContentsMargins(0, 0, 0, 0)
        local_nav_row.addWidget(self.local_explorer_up_button)
        local_nav_row.addWidget(self.local_explorer_refresh_button)
        # ONE ROW, the Remote Explorer's local bar exactly (9.7.33):
        # Up / Refresh / drive / Filter label / box. These three used to
        # sit on horizontal2, a full-width form row above the splitter,
        # which cost a whole row of height to carry controls that belong
        # to the pane beneath it - the same thing 9.6.0 fixed on the
        # NextSync tab, where this combo came from in the first place.
        if self._drive_combo is not None:
            local_nav_row.addWidget(self._drive_combo)
        if self._local_filter_label is not None:
            # A CAPTION, NOT A FLOOR - the same rule diskimageexplorerlabel
            # carries below, and for the same reason now that this label is
            # INSIDE the splitter: a QLabel's minimum is its text width, so
            # without this the caption sets how narrow the pane can ever be
            # dragged (measured: the French "Rechercher : " took the local
            # pane's floor from 305 to 418). The Preferred hint still earns
            # it the full text whenever there is room; past that it clips.
            self._local_filter_label.setMinimumWidth(1)
            local_nav_row.addWidget(self._local_filter_label)
        if self._local_filter_edit is not None:
            # Stretch 3 against the trailing stretch of 1: the box reaches
            # its familiar 320px cap on a wide window and gives way first
            # as the pane narrows. The trailing stretch is NOT optional -
            # without a stretchable item Qt hands the slack to the widgets
            # themselves and the drive combo and the label balloon (the
            # same trap zxnu_nextsync_pane's horizontal10 documents).
            local_nav_row.addWidget(self._local_filter_edit, 3)
        local_nav_row.addStretch(1)

        self.local_path_row_container = QWidget()
        local_path_row = QHBoxLayout(self.local_path_row_container)
        local_path_row.setContentsMargins(0, 0, 0, 0)
        local_path_row.addWidget(self.localexplorerlabel)
        local_path_row.addWidget(self.local_file_explorer_path, 1)
        # Stretch 0, so the '✕' stays put while the box takes the slack.
        local_path_row.addWidget(self.local_path_clear)

        self.image_explorer_up_button = CompactButton("Up", self)
        self.image_explorer_up_button.setToolTip("Go up one folder inside the SD card image\n(same as double-clicking its '..' entry).")
        self.image_explorer_up_button.clicked.connect(self.image_explorer_up)

        self.image_explorer_refresh_button = CompactButton("Refresh", self, floor=72)
        self.image_explorer_refresh_button.setToolTip("Re-list the current image folder from the SD card image\n(runs 'hdfmonkey ls' again).")
        self.image_explorer_refresh_button.clicked.connect(self.image_explorer_refresh)

        self.diskimageexplorerlabel = QLabel()
        self.diskimageexplorerlabel.setText("Disk Image Explorer: ")
        # A caption, not a floor (9.7.2): translated it runs ~280px, and a
        # QLabel's minimum is its text width, so with the path box and the
        # button cluster beside it the image side could never shrink past
        # ~600px and the local ⇄ image splitter stopped early. An explicit
        # minimum overrides that text-width minimum (qSmartMinSize), so the
        # row can shrink and the caption clips - while its Preferred hint
        # still earns it the full text whenever there is room. NOT
        # QSizePolicy.Ignored: on a stretch-0 item that resolves to a 0px
        # hint, and the caption vanished at every window size (review).
        self.diskimageexplorerlabel.setMinimumWidth(1)

        self.diskimageexplorerpathinput = QLineEdit()
        self.diskimageexplorerpathinput.setPlaceholderText("Path inside the SD card image...")
        self.diskimageexplorerpathinput.setClearButtonEnabled(True)
        self.diskimageexplorerpathinput.setToolTip(
            "Current target folder inside the SD card image (uploads, New Folder\n"
            "and gallery sends land here). Type or paste an in-image path such as\n"
            "/games and press Enter to navigate the disk image explorer there;\n"
            "an empty path or / selects the image root."
        )
        self.diskimageexplorerpathinput.editingFinished.connect(self._on_image_path_edited)

        self.image_nav_row_container = QWidget()
        image_nav_row = QHBoxLayout(self.image_nav_row_container)
        image_nav_row.setContentsMargins(0, 0, 0, 0)
        image_nav_row.addWidget(self.image_explorer_up_button)
        image_nav_row.addWidget(self.image_explorer_refresh_button)
        # The stretch stays BEFORE the filter here, unlike the local row:
        # that is where this box has always been - hard right, over the
        # image explorer - and it is the Remote Explorer's Next bar minus
        # the widgets this tab has none of.
        image_nav_row.addStretch(1)
        if self._image_filter_label is not None:
            self._image_filter_label.setMinimumWidth(1)   # caption, not a floor
            image_nav_row.addWidget(self._image_filter_label)
        if self._image_filter_edit is not None:
            image_nav_row.addWidget(self._image_filter_edit, 1)

        self.image_path_row_container = QWidget()
        image_path_row = QHBoxLayout(self.image_path_row_container)
        image_path_row.setContentsMargins(0, 0, 0, 0)
        image_path_row.addWidget(self.diskimageexplorerlabel)
        image_path_row.addWidget(self.diskimageexplorerpathinput, 1)

        # Emulator strip (9.5.30): the Remote Explorer's strip, mirrored
        # onto this pane at the user's request - the two local explorers
        # read the same now. Down the OUTER left edge with a margin on the
        # right only, so the tabs sit flush with the pane's edge; hidden
        # whenever no emulator is installed, so a machine without one
        # loses no width at all.
        self.local_emulator_strip = QWidget(self)
        self._emulator_strip_box = QVBoxLayout(self.local_emulator_strip)
        self._emulator_strip_box.setContentsMargins(0, 0, 3, 0)
        self._emulator_strip_box.setSpacing(4)
        self._emulator_strip_box.addStretch(1)   # tabs pile from the TOP
        self.local_emulator_strip.setVisible(False)

        self.local_tree_row_container = QWidget(self)
        local_tree_row = QHBoxLayout(self.local_tree_row_container)
        local_tree_row.setContentsMargins(0, 0, 0, 0)
        local_tree_row.setSpacing(0)
        local_tree_row.addWidget(self.local_emulator_strip, 0)
        local_tree_row.addWidget(self.treeview, 1)

        # 3-column grid; the two explorer columns share the stretch equally
        # so each bar matches its explorer's width. Rows: nav bars, trees,
        # then ONE bottom row per side — the image side's carries the path
        # box AND the New Folder / Rename / Delete buttons together, the
        # Remote Explorer's exact bottom row.
        # Since 9.7.2 the two explorers sit either side of a HORIZONTAL
        # QSplitter, so the local / disk-image split is the user's to drag
        # - exactly like the explorers / log split below it - and persists
        # (SETTING_SDCARD_HSPLITTER, "left,right" px) through the same
        # helper. The LEFT side is the local column (nav bar / tree row /
        # path row stacked); the RIGHT side keeps the grid the image
        # explorer always had, re-indexed: column 0 the transfer-arrow
        # buttons, column 1 the image widgets (nav / explorer / path rows).
        self.local_column = QWidget(self)
        _local_col = QVBoxLayout(self.local_column)
        _local_col.setContentsMargins(0, 0, 0, 0)
        # 9.7.73: the PATH row is the column's first row, right under the
        # image row above the splitter, then Up / Refresh, then the tree
        # (it was the last row, under the tree - Julien: "move the entire
        # PATH bar right under" the image line).
        _local_col.addWidget(self.local_path_row_container)
        _local_col.addWidget(self.local_nav_row_container)
        _local_col.addWidget(self.local_tree_row_container, 1)

        self.image_side = QWidget(self)
        self.sdcard_explorer_grid = QGridLayout(self.image_side)
        self.sdcard_explorer_grid.setContentsMargins(0, 0, 0, 0)
        self.sdcard_explorer_grid.addWidget(self.image_path_row_container, 0, 1)
        self.sdcard_explorer_grid.addWidget(self.image_nav_row_container, 1, 1)
        self.sdcard_explorer_grid.addWidget(self.image_explorer_container, 2, 1)
        self.sdcard_explorer_grid.setColumnStretch(1, 1)
        self.sdcard_explorer_grid.setRowStretch(SDCARD_IMAGE_TREE_ROW, 1)

        self.sdcard_hsplitter = QSplitter(Qt.Horizontal, self)
        self.sdcard_hsplitter.addWidget(self.local_column)
        self.sdcard_hsplitter.addWidget(self.image_side)
        self.sdcard_hsplitter.setChildrenCollapsible(False)
        self.sdcard_hsplitter.setStretchFactor(0, 1)
        self.sdcard_hsplitter.setStretchFactor(1, 1)
        self.sdcard_hsplitter.setHandleWidth(10)
        self.sdcard_hsplitter.setStyleSheet(SPLITTER_HANDLE_QSS_HORIZONTAL)
        # The English literal, NOT ui_tr_now: the startup / language-switch
        # tree walk translates tooltips from the widget catalog, and caches
        # the English source the first time it sees one. A pre-translated
        # text has no source to cache and freezes in that language (review).
        self.sdcard_hsplitter.handle(1).setToolTip(
            "Drag to resize the local / disk image explorers split.")
        _outer = QHBoxLayout(self)
        _outer.setContentsMargins(0, 0, 0, 0)
        _outer.addWidget(self.sdcard_hsplitter)
        # The centre transfer-buttons column (image side, (1,0)) and the New
        # Folder / Rename / Delete cluster are operation-wired widgets: when
        # not handed in here, MainWindow adds them once it has built them
        # (the button cluster goes INTO the image path row, right of the box).
        if transfer_buttons_container is not None:
            self.sdcard_explorer_grid.addWidget(
                transfer_buttons_container, SDCARD_IMAGE_TREE_ROW, 0)
        if image_buttons_container is not None:
            image_path_row.addWidget(image_buttons_container)

    # ------------------------------------------------- emulator strip -------
    def refresh_emulator_strip(self):
        """Rebuild the left-hand emulator tabs from the host's detection.

        Public and idempotent, and the twin of the Remote Explorer method
        of the same name: emulator detection is not a Qt signal in this
        app - it changes when the startup scan finishes, when an itch.io
        install or uninstall lands, when MAME is installed in-app, and
        when the Linux Flatpak toggle flips - so the host calls this at
        each of those points, and showEvent calls it as the safety net for
        anything that changed while the tab was away.
        """
        for tab in self._emulator_tabs:
            self._emulator_strip_box.removeWidget(tab)
            tab.setParent(None)
            tab.deleteLater()
        self._emulator_tabs = []
        try:
            entries = list(self._emulator_launchers() or [])
        except Exception:                       # noqa: BLE001
            logging.exception("SD Card explorer: emulator lookup failed")
            entries = []
        self.local_emulator_strip.setVisible(bool(entries))
        for i, item in enumerate(entries):
            entry = as_emulator_launch(item)
            name, launch, why = entry.name, entry.launch, entry.blocked
            tab = EmulatorTab(
                str(name), (lambda fn=launch: self._launch_emulator(fn)),
                self.local_emulator_strip,
                tooltip=(why or ui_tr_now("Start {emulator}").format(
                    emulator=name)),
                blocked=bool(why),
                tint=self._emulator_color(name),
                on_menu=(lambda pos, n=name: self._emulator_tab_menu(n, pos)),
                on_hover_blocked=(lambda n=name: self._recheck_emulator(n)))
            self._emulator_strip_box.insertWidget(i, tab)
            self._emulator_tabs.append(tab)

    def _recheck_emulator(self, name):
        """A greyed tab was hovered: ask the host to re-probe *name*'s image.

        The host re-gates every launch surface itself when the verdict has
        changed (zxnu_emulator_ops' _recheck_emulator_launchability), which
        rebuilds this strip - so nothing is touched here.
        """
        fn = getattr(self._host, "_recheck_emulator_launchability", None)
        if fn is None:
            return
        try:
            fn(name)
        except Exception:                       # noqa: BLE001
            logging.exception("SD Card explorer: emulator re-check failed")

    def _emulator_color(self, name):
        """This emulator's picked colour as a QColor, or None — read from
        the host, which owns the one map the Remote Explorer's strip and
        the Launch buttons read too (9.6.0). Unparseable values are read
        as "no colour" so a hand-edited cfg cannot break the strip."""
        getter = getattr(self._host, "emulator_color_for", None)
        raw = getter(name) if getter is not None else None
        if not raw:
            return None
        col = QColor(str(raw))
        return col if col.isValid() else None

    def _emulator_tab_menu(self, name, global_pos):
        """Right-click on an emulator tab: choose a disk image, or a colour.

        The colour setter repaints every surface (both strips + the Launch
        buttons); the image picks (9.6.2) are the way out of a tab greyed
        because another emulator holds the selected image.
        """
        setter = getattr(self._host, "set_emulator_color", None)
        if setter is None:
            return
        choices, picker = [], getattr(self._host, "select_emulator_image", None)
        lister = getattr(self._host, "writable_image_choices", None)
        if lister is not None:
            try:
                choices = list(lister() or [])
            except Exception:               # noqa: BLE001
                logging.exception("SD Card explorer: image choices failed")
        emulator_color_menu(self, str(name), self._emulator_color(name),
                            (lambda hexval, n=name: setter(n, hexval)),
                            global_pos,
                            image_choices=choices, on_image_picked=picker)

    def _launch_emulator(self, fn):
        """Run one emulator launcher, called with NO arguments - the bare
        launch this tab's own Launch buttons make. Deferred by a zero-timer
        so the click that started it has finished delivering first: a
        launch re-gates every launch surface (9.7.51: it records the image
        it holds the moment the emulator starts), which rebuilds this very
        strip, and doing that from inside its own mouse handler deletes the
        tab under the event being delivered to it."""
        QTimer.singleShot(0, lambda: self._run_emulator_launcher(fn))

    def _run_emulator_launcher(self, fn):
        try:
            fn()
        except Exception:                       # noqa: BLE001
            logging.exception("SD Card explorer: emulator launch failed")

    def showEvent(self, event):
        super().showEvent(event)
        # Anything detected while this tab was hidden lands now.
        self.refresh_emulator_strip()

    # ------------------------------------------------- local explorer: nav --
    def update_root_drive(self, _index=None):
        drive = (self._drive_combo.currentText() or self._drive_combo.itemText(0)) if self._drive_combo else "/"
        root_tree_at(self.treeview, self.proxy_model, self.model, drive)
        self._hooks.set_treeview_properties()
        self.treeview.show()
        self.local_sync_path_box()

    def apply_local_filter(self, _text=None):
        """Real-time name filter for the local tree (the Search box lives in
        MainWindow's top row; its textChanged is connected here)."""
        if self._local_filter_edit is None:
            return
        self.proxy_model.setFilterWildcard(self._local_filter_edit.text())

    def local_current_view_dir(self):
        """Path of the folder currently shown at the top of the local tree."""
        root_src = self.proxy_model.mapToSource(self.treeview.rootIndex())
        return self.model.filePath(root_src)

    def local_sync_path_box(self):
        """Reflect the folder currently shown in the local explorer into its
        path box, and keep the Windows drive selector on that folder's drive.
        Called after every navigation (double-click, drive change, path-box
        commit, startup restore, post-upload re-root)."""
        path = self.local_current_view_dir() or ""
        if platform.system() == "Windows" and self._drive_combo is not None and len(path) >= 2 and path[1] == ":":
            want = path[0].upper()
            for i in range(self._drive_combo.count()):
                if self._drive_combo.itemText(i)[:1].upper() == want:
                    # setCurrentIndex does not emit activated, so this cannot
                    # re-enter update_root_drive.
                    if self._drive_combo.currentIndex() != i:
                        self._drive_combo.setCurrentIndex(i)
                    break
        self.local_file_explorer_path.setText(path)

    def local_navigate_to_dir(self, dest, *, remember=False):
        """Root the local tree at *dest* (forward slashes, trailing '/'),
        persist it like a double-click navigation, and sync the path box.

        *remember* adds *dest* to the path box's remembered list (9.7.22).
        It defaults to False because most callers are the WALKING TRAIL -
        double-click, Up, Refresh, a drive switch, the startup restore -
        and a 15-entry list of folders merely passed through on the way
        somewhere is worth nothing. Only a deliberate choice sets it: a
        typed or pasted path, a pick from the dropdown, or the menu's
        'Remember this folder'.
        """
        host = self._host
        host.left_file_explorer_selection_file_name = ""
        host.left_file_explorer_selection_full_filename_path = dest
        root_tree_at(self.treeview, self.proxy_model, self.model, dest)
        self._hooks.set_treeview_properties()
        self.treeview.show()
        if remember:
            # Before the save below, so the one save_config call carries it.
            self.local_file_explorer_path.remember(dest)
        self._hooks.set_setting(SETTING_EXPLORERPATH, dest)
        self._hooks.save_config()
        self.local_sync_path_box()

    def _on_local_clicked(self):
        host = self._host
        for ix in self.treeview.selectedIndexes():
            source_ix = self.proxy_model.mapToSource(ix)
            if self.model.fileName(source_ix) == "..":
                # Don't navigate on single-click; navigation happens on
                # double-click. Just clear the current selection so no stale
                # file path is carried.
                host.left_file_explorer_selection_file_name = ""
                host.left_file_explorer_selection_full_filename_path = ""
                break
            host.left_file_explorer_selection_file_name = self.model.fileName(source_ix)
            host.left_file_explorer_selection_full_filename_path = self.model.filePath(source_ix)
            if platform.system() != "Windows":
                host.left_file_explorer_selection_full_filename_path.replace("\\", "/")
            self._hooks.set_setting(SETTING_EXPLORERPATH, host.left_file_explorer_selection_full_filename_path)
            self._hooks.save_config()
            break

    def _on_local_double_clicked(self, ix):
        # ix is the proxy index passed directly by the doubleClicked signal
        if not ix.isValid():
            return
        # Legacy side effect kept from the original handler: reset the
        # NextSync prepare/start buttons (see the hook in MainWindow).
        self._hooks.on_local_navigate_side_effects()

        source_ix = self.proxy_model.mapToSource(ix)
        file_name = self.model.fileName(source_ix)
        file_path = self.model.filePath(source_ix)

        if file_name == "..":
            # Navigate one level up using the current root path as reference.
            parent_path = os.path.dirname(self.local_current_view_dir().rstrip("/\\"))
            if not parent_path:
                return
            dest = parent_path.replace("\\", "/") + "/"
        elif self.model.isDir(source_ix):
            dest = file_path
            if not dest.endswith("/"):
                dest += "/"
        else:
            return
        self.local_navigate_to_dir(dest)

    def _on_local_path_edited(self):
        # Typing or pasting a path into the local path box navigates the left
        # explorer there (a file path lands on its parent folder) and persists
        # it like a double-click navigation would. Anything that isn't an
        # existing path restores the box to the current folder.
        new_path = self.local_file_explorer_path.text().strip().strip('"')
        if os.path.isfile(new_path):
            new_path = os.path.dirname(new_path)
        if new_path and os.path.isdir(new_path):
            norm = new_path.replace("\\", "/")
            if not norm.endswith("/"):
                norm += "/"
            self.local_navigate_to_dir(norm, remember=True)
        else:
            self.local_sync_path_box()

    def _on_local_history_picked(self, path):
        """A folder picked from the path box's dropdown (9.7.22): navigate
        there exactly as a typed path would.

        A remembered folder that has since been deleted or unplugged simply
        fails and leaves the tree where it was - the row stays for the user
        to forget with the '✕' - rather than rooting the explorer on
        nothing."""
        clean = normalize_history_folder(path)
        if clean and os.path.isdir(clean):
            self.local_navigate_to_dir(clean.rstrip("/") + "/", remember=True)
        else:
            self._hooks.log(ui_tr_now(
                "Remembered folder is no longer there: {path}").format(
                    path=path))
            self.local_sync_path_box()

    def _on_local_remember_requested(self):
        """The path box menu's 'Remember this folder' (9.7.22): the only
        way the folder the tree is SITTING in enters the list, since plain
        navigation deliberately never does."""
        if self.local_file_explorer_path.remember(
                normalize_history_folder(self.local_current_view_dir())):
            self._hooks.save_config()

    def local_explorer_up(self):
        """Navigate one folder up — the 'Up' button twin of double-clicking
        the '..' entry (mirrors the Remote Explorer's Up button)."""
        current_root = self.local_current_view_dir()
        parent_path = os.path.dirname((current_root or "").rstrip("/\\"))
        if not parent_path or not os.path.isdir(parent_path):
            return
        dest = parent_path.replace("\\", "/")
        if not dest.endswith("/"):
            dest += "/"
        self.local_navigate_to_dir(dest)

    def local_explorer_refresh(self):
        """Force the local explorer to re-stat the folder currently shown, so
        files just dropped in appear immediately rather than waiting on the
        filesystem watcher."""
        try:
            view_path = self.local_current_view_dir()
            # Clear the filter around the re-listing so it is applied to the
            # freshly read rows rather than to whatever survived the last
            # pass. The re-root itself no longer depends on that: the proxy
            # KEEPS the displayed folder past the filter (set_keep_path), so
            # mapFromSource stays valid whether or not the folder's own name
            # matches. It did not before, and typing a filter that matched
            # nothing lost the pane's folder outright - Refresh could not
            # recover it either, because view_path was already empty by then.
            self.proxy_model.setFilterWildcard("")
            # Through a real folder, never "" (9.7.84): the drive level
            # costs Qt 19 s on a PC with empty card-reader slots, the pane
            # empty meanwhile (zxnu_workers.rescan_local_dir).
            rescan_local_dir(self.model, view_path, expanded_dirs(
                self.treeview, self.proxy_model, self.model))
            if view_path:
                root_tree_at(self.treeview, self.proxy_model, self.model,
                             view_path)
            self.apply_local_filter()
        except Exception as exc:
            self._hooks.log(f"Local explorer refresh failed: {exc}")

    # ---------------------------------------------- image explorer: model --
    def set_table_image_properties(self):
        # Header + column sizing for the image explorer tree. clear() drops
        # the headers, so every reset path re-applies them here.
        self.image_model.setHorizontalHeaderLabels(["Name", "Type", "Size"])
        self.image_treeview.setColumnWidth(0, 250)

    def apply_image_filter(self, _text=None):
        # Filter the folder ON SHOW in real time: a row stays when its own
        # Name/Type/Size text matches. The view is flat since 9.7.73 (one
        # folder at a time, as the local explorer and the Remote Explorer's
        # Next pane), so a folder is matched by its own row like any file -
        # what is inside it is not on screen. ".." is never filtered away.
        text = self._image_filter_edit.text().strip().lower() if self._image_filter_edit is not None else ""

        sel = self.image_treeview.selectionModel()
        cols = self.image_model.columnCount()
        last_col = max(0, cols - 1)
        dropped = []          # rows this pass took out of the selection
        parent_item = self._image_shown_parent()
        parent_ix = self.image_treeview.rootIndex()

        # One pass, then ONE selection-changed run. Deselecting row by row
        # with the signal live re-runs _on_image_selection_changed for every
        # hidden row and walks the whole selection each time; a folder can
        # hold a few thousand rows.
        _blocked = sel.blockSignals(True) if sel is not None else False
        try:
            # EVERY row has its state set on every pass: a hide-only loop
            # leaves a cleared filter showing nothing, and a folder shown
            # earlier under another filter carries that pass's flags.
            for r in range(parent_item.rowCount()):
                name_item = parent_item.child(r, 0)
                if name_item is None:
                    continue
                if name_item.data(IMG_UPDIR_ROLE):
                    visible = True
                else:
                    row_text = " ".join((parent_item.child(r, c).text() if parent_item.child(r, c) else "") for c in range(cols)).lower()
                    visible = (text in row_text) if text else True
                self.image_treeview.setRowHidden(r, parent_ix, not visible)
                # DESELECT as we hide. The selection model knows nothing about
                # view-level hiding (measured), so without this a file the
                # filter has taken off screen is still handed to Delete,
                # Download, the transfer buttons and drag-out - destroying or
                # copying something the user cannot see. The readers carry the
                # same guard again (_selected_image_rows); this is the one
                # invariant worth stating twice, exactly as the Next pane's
                # _apply_next_filter says.
                if (not visible and sel is not None
                        and sel.isRowSelected(r, parent_ix)):
                    sel.select(
                        QItemSelection(self.image_model.index(r, 0, parent_ix),
                                       self.image_model.index(r, last_col, parent_ix)),
                        QItemSelectionModel.Deselect)
                    dropped.append(1)
            # currentIndex is NOT part of the selection and survives a
            # Deselect, and _on_image_selection_changed reads it as the
            # PRIMARY row - so a hidden current would still name the target
            # for Rename, Delete and the single-row menu entries.
            _cur = self.image_treeview.currentIndex()
            if _cur.isValid() and self._image_row_hidden(_cur) and sel is not None:
                sel.clearCurrentIndex()
                dropped.append(1)
        finally:
            if sel is not None:
                sel.blockSignals(_blocked)
        # ONLY when this pass actually narrowed the selection. This method is
        # called from the LOAD pipeline too (image_load_root, navigate, the
        # ops layer's reload), and re-running the handler there recomputes
        # host.image_selected_path from a selection the restore has not made
        # yet (offscreen phase 2 caught it).
        if dropped:
            self._on_image_selection_changed()

    def _image_row_hidden(self, index):
        """True when the view hides *index*'s row (the name filter).

        The row's own flag only. The view is flat, so the rows on screen are
        the direct children of the folder on show; the flags of the folders
        ABOVE it are left over from the pass that last showed their parent,
        and reading them made every row of a folder reached by its typed path
        count as hidden whenever a filter had hidden that folder's own row.
        """
        if not index.isValid():
            return False
        return self.image_treeview.isRowHidden(index.row(), index.parent())

    def _selected_image_rows(self):
        """The selected image rows that are actually ON SCREEN, column 0.

        Every caller acts on what this returns - delete, download, transfer,
        drag-out - so a row is a target only when it is a row of the folder
        on show (the selection model SURVIVES a re-root: a row selected one
        folder up is still in it) and the name filter has not hidden it.
        apply_image_filter deselects as it hides and _image_show clears the
        selection as it moves; this holds even when some later path does
        neither. The ".." row and a folder's placeholder carry no path and
        are dropped by the readers themselves.
        """
        sel = self.image_treeview.selectionModel()
        if sel is None:
            return []
        root = self.image_treeview.rootIndex()
        return [ix for ix in sel.selectedRows(0)
                if ix.parent() == root and not self._image_row_hidden(ix)]

    @staticmethod
    def _dir_of(path, is_dir):
        """The folder *path* targets: itself when a folder, its parent when a
        file, the image root when there is nothing."""
        if not path:
            return "/"
        if is_dir:
            return path or "/"
        parent = path.rstrip("/").rsplit("/", 1)[0]
        return parent if parent else "/"

    def _set_image_anchor(self, dir_path):
        """Record *dir_path* as the folder on show: where uploads, New
        Folder, paste, Up and Refresh point.

        NAVIGATION calls this (_image_show, and wiping the tree for a new
        image). Selecting and filtering never do: clicking a row is not
        moving since 9.7.73, and hiding one never was.
        """
        self._image_anchor_dir = dir_path or "/"

    def image_dest_dir(self):
        """Image directory targeted by uploads / new folders / paste: the
        folder ON SHOW, whatever is selected in it.

        Until 9.7.73 this tree showed every level at once and the selection
        was the navigation state (a selected folder was the target, a
        selected file made its folder the target). The view is flat now, as
        the local explorer beside it and the Remote Explorer's Next pane:
        you move with a double-click, '..' and Up, and the target is the
        folder you are looking at."""
        return getattr(self, "_image_anchor_dir", "/")

    def image_update_path_label(self):
        if self._hooks.is_image_loaded():
            target = self.image_dest_dir().replace("//", "/")
            self.diskimageexplorerpathinput.setText(target)
            # Persist the in-image target folder so the next startup can
            # restore the disk image explorer to it.
            if self._hooks.get_setting(SETTING_IMAGE_EXPLORERPATH) != target:
                self._hooks.set_setting(SETTING_IMAGE_EXPLORERPATH, target)
                self._hooks.save_config()
        else:
            self.diskimageexplorerpathinput.setText("Please load an image.")

    def image_clear_model(self):
        # Wipe the tree and re-apply the column headers (clear() drops them).
        # Bumping the load generation invalidates any in-flight background
        # "hdfmonkey ls" worker: clear() frees every QStandardItem, so a worker
        # that captured one must not repopulate it (see image_populate_item).
        self._image_load_generation += 1
        self.image_model.clear()
        self.set_table_image_properties()
        # A different image starts at its own root. clear() does fire a
        # selection change (measured), but the handler no longer zeroes the
        # anchor on an empty selection, so say it here.
        self._set_image_anchor("/")

    @staticmethod
    def image_parse_ls(ls_stdout):
        """Parse 'hdfmonkey ls' output into a list of (name, is_dir, size)."""
        entries = []
        for line in ls_stdout.splitlines():
            decoded = line.decode(errors="replace") if isinstance(line, bytes) else line
            parts = decoded.split("\t", 1)
            if len(parts) < 2:
                continue
            file_type, file_name = parts[0], parts[1]
            if is_filetype_a_directory(file_type):
                entries.append((file_name, True, ""))
            else:
                try:
                    # file_type is e.g. "[1234 bytes]" – extract the number
                    file_size = file_type.strip("[]").split()[0]
                except Exception:
                    file_size = "0"
                entries.append((file_name, False, file_size))
        return entries

    def image_make_row(self, name, is_dir, size_value, full_path):
        """Build the [name, type, size] QStandardItem row for one entry."""
        host = self._host
        name_item = QStandardItem(self._img_folder_icon if is_dir else self._img_file_icon, str(name))
        name_item.setEditable(False)
        name_item.setData(full_path, IMG_PATH_ROLE)
        name_item.setData(is_dir, IMG_ISDIR_ROLE)
        name_item.setData(False, IMG_LOADED_ROLE)

        if is_dir:
            type_item = QStandardItem("DIR")
            size_item = QStandardItem("")
            name_item.setForeground(host.img_color_dir_name)
            type_item.setForeground(host.img_color_dir_type)
        else:
            type_item = QStandardItem(_ext_type_text(str(name)))
            size_item = QStandardItem()
            # Store the size as an int so the Size column sorts numerically.
            size_item.setData(int(size_value) if str(size_value).isdigit() else str(size_value), Qt.ItemDataRole.DisplayRole)
            name_item.setForeground(host.img_color_file_name)
            type_item.setForeground(host.img_color_file_ext)
            size_item.setForeground(host.img_color_file_size)

        type_item.setEditable(False)
        size_item.setEditable(False)
        return [name_item, type_item, size_item]

    def image_recolor_all(self):
        """Re-apply the configured item colors to every row already shown in
        the image explorer tree, in place (synchronous — no re-listing).
        Used when the user changes the colors in Settings and when returning
        to the SD Card Utility tab."""
        host = self._host

        def _recolor(parent_item):
            for r in range(parent_item.rowCount()):
                name_item = parent_item.child(r, 0)
                if name_item is None:
                    continue
                type_item = parent_item.child(r, 1)
                size_item = parent_item.child(r, 2)
                if name_item.data(IMG_UPDIR_ROLE):
                    up = getattr(host, "img_color_up_directory", host.img_color_dir_name)
                    name_item.setForeground(up)
                    if type_item is not None:
                        type_item.setForeground(up)
                elif bool(name_item.data(IMG_ISDIR_ROLE)):
                    name_item.setForeground(host.img_color_dir_name)
                    if type_item is not None:
                        type_item.setForeground(host.img_color_dir_type)
                else:
                    name_item.setForeground(host.img_color_file_name)
                    if type_item is not None:
                        type_item.setForeground(host.img_color_file_ext)
                    if size_item is not None:
                        size_item.setForeground(host.img_color_file_size)
                if name_item.hasChildren():
                    _recolor(name_item)

        try:
            _recolor(self.image_model.invisibleRootItem())
        except Exception:
            pass

        # The LOCAL tree repaints too (9.7.37). Its colours come from the same
        # host.img_color_* attributes, but through ColoredFileSystemModel's
        # ForegroundRole rather than per-item brushes, so there is nothing to
        # walk - it just has to be told to paint again. This method is already
        # the hook every colour change goes through (the Settings picker, the
        # desktop-theme switch and the return to this tab all call it), which
        # is why the repaint belongs here rather than in a new fan-out of its
        # own. Guarded only because a repaint must never be the thing that
        # takes a colour change down - _build_local_pane is the first call
        # __init__ makes, so self.treeview is in fact always there by now.
        try:
            self.treeview.viewport().update()
        except Exception:
            pass

    # ------------------------------------------- image explorer: population --
    def image_populate_item(self, parent_name_item, dir_path, on_done=None):
        """(Re)load the children of *dir_path* under *parent_name_item*
        (None = the invisible root) without blocking the UI thread.

        The slow part — the "hdfmonkey ls" subprocess — runs on the thread
        pool; the parsed entries are then turned into tree rows back on the UI
        thread (QStandardItem objects must only be created/attached there).
        Folders get a placeholder child so the expand arrow appears; the
        placeholder is replaced on first expand.

        *on_done* (optional) is invoked on the UI thread once population
        finishes, with the parsed entries list, or None on hdfmonkey failure.
        """
        parent = parent_name_item if parent_name_item is not None else self.image_model.invisibleRootItem()
        image_path = self._host.right_disk_image_path
        # Capture the load generation so a listing that completes after the
        # tree was wiped/reloaded is discarded instead of mutating a stale
        # (or freed) model.
        gen = self._image_load_generation
        holder = {}

        def _ls_fn(signals, cancel_event, _img=image_path, _dir=dir_path, _h=holder):
            result = self._hooks.execute_hdf_monkey("ls", _img, extra_argv=[_dir])
            if result.returncode != 0:
                _h["rc"] = result.returncode
            else:
                _h["entries"] = self.image_parse_ls(result.stdout)

        def _finish():
            # Release our keep-alive reference now that the slot is running.
            self._image_ls_workers.discard(worker)
            # A newer load wiped/replaced the tree while we were listing —
            # the captured QStandardItems may already be deleted, so do not
            # touch the model. The newer load owns the final UI state.
            if gen != self._image_load_generation:
                return
            entries = holder.get("entries")
            # The folder being listed can have been freed meanwhile (its
            # parent re-listed): there is nothing left to fill.
            if entries is not None and parent_name_item is not None and not shiboken6.isValid(parent_name_item):
                if on_done is not None:
                    on_done(None)
                return
            if entries is None:
                rc = holder.get("rc", "?")
                self._hooks.log(f"Failed listing image directory: {dir_path} - hdfmonkey result code: {rc}")
                if on_done is not None:
                    on_done(None)
                return

            parent.removeRows(0, parent.rowCount())
            for name, is_dir, size in entries:
                full_path = (dir_path + "/" + name).replace("//", "/")
                row = self.image_make_row(name, is_dir, size, full_path)
                parent.appendRow(row)
                if is_dir:
                    # Placeholder so the expand arrow shows before the folder
                    # is actually listed; replaced on first expand.
                    row[0].appendRow([QStandardItem("")])

            if parent_name_item is not None:
                parent_name_item.setData(True, IMG_LOADED_ROLE)
                # The rows just replaced included the '..' of the folder on
                # show: put it back.
                if self.image_treeview.rootIndex() == parent_name_item.index():
                    self._image_ensure_updir(parent_name_item)
            if on_done is not None:
                on_done(entries)

        worker = HdfTaskWorker(_ls_fn)
        # Keep the worker (and its signals) alive until _finish runs, so the
        # queued cross-thread `finished` slot can't be dropped by GC.
        self._image_ls_workers.add(worker)
        worker.signals.finished.connect(_finish)
        self._host.threadpool.start(worker)

    def _on_image_expanded(self, index):
        # Lazy-load a folder's contents the first time it is expanded. The
        # listing runs on a worker thread; the folder shows its placeholder
        # row until the real children arrive, so expanding never blocks the UI.
        if not index.isValid():
            return
        name_item = self.image_model.itemFromIndex(index.siblingAtColumn(0))
        if name_item is None:
            return
        if name_item.data(IMG_ISDIR_ROLE) and not name_item.data(IMG_LOADED_ROLE) and not name_item.data(IMG_LOADING_ROLE):
            # Guard against a second worker being launched if the user
            # collapses and re-expands before the first listing returns.
            name_item.setData(True, IMG_LOADING_ROLE)

            def _after(_entries, _item=name_item):
                _item.setData(False, IMG_LOADING_ROLE)
                self.apply_image_filter()

            self.image_populate_item(name_item, name_item.data(IMG_PATH_ROLE), _after)

    def image_load_root(self, on_done=None):
        """Build the tree from the image root without blocking the UI thread.

        *on_done* (optional) is invoked on the UI thread with True on success
        or False on hdfmonkey failure once the root listing completes."""
        host = self._host
        self.image_clear_model()
        host.image_selected_path = ""
        host.image_selected_is_dir = False

        def _after(entries):
            if entries is None:
                self._hooks.set_image_loaded(None)
                self._hooks.update_usage_gauge("")
                if on_done is not None:
                    on_done(False)
                return
            # The host keeps the "an image is loaded" flag + the legacy flat
            # item list in sync (they gate the whole operation layer).
            self._hooks.set_image_loaded(entries)
            self.apply_image_filter()
            self._hooks.update_usage_gauge(host.right_disk_image_path)
            if on_done is not None:
                on_done(True)

        self.image_populate_item(None, "/", _after)

    def image_find_item(self, path):
        """Return the column-0 QStandardItem for *path* among already-loaded
        tree nodes, or None (None also means "the root")."""
        if not path or path.rstrip("/") == "":
            return None
        target = path.rstrip("/")
        root = self.image_model.invisibleRootItem()
        stack = [root.child(r, 0) for r in range(root.rowCount())]
        while stack:
            item = stack.pop()
            if item is None:
                continue
            if (item.data(IMG_PATH_ROLE) or "").rstrip("/") == target:
                return item
            for r in range(item.rowCount()):
                stack.append(item.child(r, 0))
        return None

    def image_reload_dir(self, path):
        """Re-list the image directory at *path* and keep the view on the
        folder it shows. The listing runs on a worker thread, so this
        returns immediately.

        A folder that is not materialised in the model (never visited, or
        only just created) is covered by re-listing its nearest folder that
        is - its parent's listing is what shows it. When the folder on show
        sits UNDER the one re-listed its item is freed with the old rows, so
        the view walks back down to it afterwards (or to the deepest folder
        that still exists)."""
        cwd = self.image_dest_dir()
        want = "/" + "/".join(s for s in str(path or "/").replace("\\", "/").split("/") if s)
        item = None
        while want != "/":
            item = self.image_find_item(want)
            if item is not None and bool(item.data(IMG_ISDIR_ROLE)):
                break
            item = None
            want = want.rsplit("/", 1)[0] or "/"

        if item is None:
            # The image root: a full reload, then back to the shown folder.
            def _back(ok, _cwd=cwd):
                if ok and _cwd != "/":
                    self.image_navigate_to_path(_cwd, nearest=True)
            self.image_load_root(_back)
            return

        item_path = (item.data(IMG_PATH_ROLE) or "").rstrip("/")
        under = cwd.lower().startswith(item_path.lower() + "/")

        def _after(_entries, _cwd=cwd, _under=under):
            self.apply_image_filter()
            self._hooks.update_usage_gauge(self._host.right_disk_image_path)
            if _under and _entries is not None:
                self.image_navigate_to_path(_cwd, nearest=True)

        self.image_populate_item(item, item.data(IMG_PATH_ROLE), _after)

    # ------------------------------------------- image explorer: navigation --
    def _image_shown_item(self):
        """The column-0 item of the folder on show; None is the image root."""
        ix = self.image_treeview.rootIndex()
        return self.image_model.itemFromIndex(ix) if ix.isValid() else None

    def _image_shown_parent(self):
        item = self._image_shown_item()
        return item if item is not None else self.image_model.invisibleRootItem()

    @staticmethod
    def _image_updir_row(parent):
        for r in range(parent.rowCount()):
            it = parent.child(r, 0)
            if it is not None and it.data(IMG_UPDIR_ROLE):
                return r
        return -1

    def _image_drop_updir(self, parent):
        r = self._image_updir_row(parent)
        if r >= 0:
            parent.removeRow(r)

    def _image_ensure_updir(self, parent):
        """Keep ONE '..' row, first, in *parent* (a folder on show below the
        image root) - the way up, where the local explorer and the Next pane
        have theirs. It lives in the model only while its folder is shown."""
        host = self._host
        r = self._image_updir_row(parent)
        if r == 0:
            return
        if r > 0:
            row = parent.takeRow(r)
        else:
            name_item = QStandardItem(self._img_folder_icon, "..")
            name_item.setEditable(False)
            name_item.setData("", IMG_PATH_ROLE)
            name_item.setData(True, IMG_ISDIR_ROLE)
            name_item.setData(True, IMG_LOADED_ROLE)
            name_item.setData(True, IMG_UPDIR_ROLE)
            type_item = QStandardItem("DIR")
            size_item = QStandardItem("")
            # the up-directory colour, as on the local explorer's '..'
            up = getattr(host, "img_color_up_directory", host.img_color_dir_name)
            name_item.setForeground(up)
            type_item.setForeground(up)
            for it in (type_item, size_item):
                it.setEditable(False)
            row = [name_item, type_item, size_item]
        parent.insertRow(0, row)

    def _image_pin_updir(self, *_):
        # A sort (the header) orders '..' with the rest; put it back first.
        shown = self._image_shown_item()
        if shown is not None:
            self._image_ensure_updir(shown)

    def _image_show(self, dir_item, select=None, scroll_to=None):
        """Root the view at *dir_item* (None = the image root): the one
        place the folder on show changes. Its rows must be listed already."""
        tv = self.image_treeview
        old_ix = tv.rootIndex()
        new_ix = dir_item.index() if dir_item is not None else QModelIndex()
        if old_ix.isValid() and old_ix != new_ix:
            old_item = self.image_model.itemFromIndex(old_ix)
            if old_item is not None:
                self._image_drop_updir(old_item)
            # Dropping that row moved every row under the old folder up one:
            # ask the item again rather than keep a stale index.
            new_ix = dir_item.index() if dir_item is not None else QModelIndex()
        tv.setRootIndex(new_ix)
        if dir_item is not None:
            self._image_ensure_updir(dir_item)
        self._set_image_anchor((dir_item.data(IMG_PATH_ROLE) or "/") if dir_item is not None else "/")
        # The selection SURVIVES a re-root (measured on the local trees,
        # 9.7.42): a row selected in the folder just left would still be
        # handed to Delete. Moving always starts with nothing selected.
        sel = tv.selectionModel()
        tv.setCurrentIndex(QModelIndex())
        if sel is not None:
            sel.clearSelection()
        self.apply_image_filter()
        if select is not None and not self._image_row_hidden(select.index()):
            tv.setCurrentIndex(select.index())
            tv.scrollTo(select.index())
        elif scroll_to is not None:
            tv.scrollTo(scroll_to.index())
        else:
            tv.scrollToTop()
        # Explicitly: clearSelection() on an already empty selection emits
        # nothing, and the handler is what updates the host and the path box.
        self._on_image_selection_changed()

    def _on_image_double_clicked(self, index):
        """Double-click: '..' goes up, a folder is entered. A file does
        nothing here (its actions are on the right-click menu)."""
        if not index.isValid() or not self._hooks.is_image_loaded():
            return
        item = self.image_model.itemFromIndex(index.siblingAtColumn(0))
        if item is None:
            return
        if item.data(IMG_UPDIR_ROLE):
            self.image_explorer_up()
            return
        path = item.data(IMG_PATH_ROLE) or ""
        if path and bool(item.data(IMG_ISDIR_ROLE)):
            self.image_navigate_to_path(path)

    def image_navigate_to_path(self, path, nearest=False):
        """Show the folder at *path* (an in-image path) in the disk image
        explorer: walk the model down from the root, listing not-yet-loaded
        folders on demand (async, one background "hdfmonkey ls" per level),
        then root the view there - so uploads / New Folder target it.

        A path naming a FILE shows the folder holding it and selects the
        file. "/" (or an empty path) shows the image root. A segment that
        does not exist logs an advisory and leaves the view where it is -
        or, with *nearest* (the walk back after a reload), on the deepest
        folder of the path that does exist."""
        segments = []
        for s in str(path or "").replace("\\", "/").split("/"):
            if not s or s == ".":
                continue
            if s == "..":
                if segments:
                    segments.pop()
                continue
            segments.append(s)
        # A listing finishing after the image was reloaded/cleared must not
        # keep descending into freed items (same guard as image_populate_item).
        gen = self._image_load_generation

        def _find_child(parent_item, name):
            # FAT is case-insensitive, so match the segment likewise.
            parent = parent_item if parent_item is not None else self.image_model.invisibleRootItem()
            for r in range(parent.rowCount()):
                child = parent.child(r, 0)
                if (child is not None and (child.data(IMG_PATH_ROLE) or "")
                        and child.text().lower() == name.lower()):
                    return child
            return None

        def _missing(parent_item):
            if nearest:
                self._image_show(parent_item)
            else:
                self.image_update_path_label()

        def _descend(parent_item, remaining):
            if gen != self._image_load_generation:
                return
            if not remaining:
                self._image_show(parent_item)
                return
            child = _find_child(parent_item, remaining[0])
            if child is None:
                self._hooks.log(f"Image path not found: {path}")
                _missing(parent_item)
                return
            rest = remaining[1:]
            if not child.data(IMG_ISDIR_ROLE):
                if rest:
                    self._hooks.log(f"Not a directory in image: {child.data(IMG_PATH_ROLE)}")
                    _missing(parent_item)
                    return
                # A file: show the folder it is in, with the file selected.
                self._image_show(parent_item, select=child)
                return
            if child.data(IMG_LOADED_ROLE):
                _descend(child, rest)
                return
            if child.data(IMG_LOADING_ROLE):
                # A listing for this folder is already in flight. Launching
                # a second one would race it: whichever "ls" finishes last
                # does removeRows() and wipes the winner's rows. Wait for
                # the in-flight listing instead, then retry this level.
                QTimer.singleShot(50, lambda: _descend(parent_item, remaining))
                return
            # Children not listed yet - list them, then continue the walk.
            child.setData(True, IMG_LOADING_ROLE)

            def _after(entries, _child=child, _rest=rest, _parent=parent_item):
                _child.setData(False, IMG_LOADING_ROLE)
                if gen != self._image_load_generation:
                    return
                if entries is None:
                    _missing(_parent)
                    return
                _descend(_child, _rest)

            self.image_populate_item(child, child.data(IMG_PATH_ROLE), _after)

        _descend(None, segments)

    def _on_image_path_edited(self):
        # Typing or pasting a path into the disk-image path box navigates the
        # image explorer there (expand + select), mirroring the local path box
        # on the left. Without a loaded image the box just falls back to its
        # "Please load an image." text.
        if not self._hooks.is_image_loaded():
            self.image_update_path_label()
            return
        self.image_navigate_to_path(self.diskimageexplorerpathinput.text().strip().strip('"'))

    def image_explorer_up(self):
        """'Up' button of the disk image explorer (and a double-click on the
        '..' row): show the parent of the folder on show. The folder left is
        scrolled into view but NOT selected - a selected row is what Delete
        acts on."""
        if not self._hooks.is_image_loaded():
            return
        shown = self._image_shown_item()
        if shown is None:
            return                      # already at the image root
        self._image_show(shown.parent(), scroll_to=shown)

    def image_explorer_refresh(self):
        """'Refresh' button of the disk image explorer: re-list the folder
        on show via hdfmonkey."""
        if not self._hooks.is_image_loaded():
            return
        self.image_reload_dir(self.image_dest_dir())

    def _on_image_selection_changed(self, *_):
        """Track the selection for the operation layer: every selected row in
        host.image_selected_paths, the primary item in host.image_selected_path
        / image_selected_is_dir, and the legacy name list the host maintains.
        Selecting does not move the target folder (see image_dest_dir).
        """
        host = self._host
        host.image_selected_path = ""
        host.image_selected_is_dir = False
        host.image_selected_paths = []
        selected_names = []

        for col0 in self._selected_image_rows():
            name_item = self.image_model.itemFromIndex(col0)
            if name_item is None:
                continue
            path = name_item.data(IMG_PATH_ROLE) or ""
            if not path:
                continue                # the ".." row, or a placeholder
            is_dir = bool(name_item.data(IMG_ISDIR_ROLE))
            host.image_selected_paths.append((path, is_dir))
            selected_names.append(name_item.text())

        current = self.image_treeview.currentIndex()
        primary_item = None
        # The current row is the primary target only while it is a row of
        # the folder on show that the filter has not hidden: it is what
        # Rename, Delete and the single-row menu entries act on.
        if (current.isValid()
                and current.parent() == self.image_treeview.rootIndex()
                and not self._image_row_hidden(current)):
            primary_item = self.image_model.itemFromIndex(current.siblingAtColumn(0))
        if primary_item is None or not (primary_item.data(IMG_PATH_ROLE) or ""):
            # Fall back to the first selected row.
            if host.image_selected_paths:
                (host.image_selected_path, host.image_selected_is_dir) = host.image_selected_paths[0]
        else:
            host.image_selected_path = primary_item.data(IMG_PATH_ROLE) or ""
            host.image_selected_is_dir = bool(primary_item.data(IMG_ISDIR_ROLE))

        self._hooks.set_selected_names(selected_names)
        self.image_update_path_label()
