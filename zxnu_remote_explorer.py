"""Remote file-explorer widget for the NextSync tab.

A dual-pane file manager modelled on the SD Card Utility tab, but the right
("Next") pane is driven by the NextSync ``.sync5 -listen`` protocol
(zxnu_workers.run_remote_listen_server) instead of hdfmonkey:

    [ local file explorer ] [ ->:  :<- ] [ Next file explorer ]

Commands are pushed onto a queue.Queue the listen worker drains; results arrive
through RemoteExplorerSignals and are applied here on the UI thread.
"""

import html
import logging
import math
import os
import posixpath
import random
import shutil
import sys
import tempfile
import textwrap
import time

from zxnu_http_bridge import session_label   # stdlib-only at import
from zxnu_i18n import ui_tr_now

from PySide6.QtCore import (
    Qt, QCoreApplication, QDir, QEvent, QEventLoop, QItemSelection,
    QItemSelectionModel, QModelIndex, QMimeData,
    QObject, QRect, QRunnable, QThreadPool, QUrl, QSize, QTimer, Signal,
)
from PySide6.QtGui import (
    QBrush, QColor, QDrag, QFontMetrics, QGuiApplication, QKeySequence,
    QPainter, QPalette, QPen, QStandardItem, QStandardItemModel,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QColorDialog, QComboBox, QDialog,
    QDialogButtonBox, QFileSystemModel, QGridLayout, QHBoxLayout,
    QFrame, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox,
    QProgressBar, QPushButton,
    QSizePolicy, QSplitter, QStyle, QTreeView, QVBoxLayout, QWidget,
)

from zxnu_config import (
    register_drag_view,     # drag is armed after startup (9.7.29)
    DEFAULT_COLOR_UP_DIRECTORY, DEFAULT_COLOR_DIR_NAME, DEFAULT_COLOR_DIR_TYPE,
    DEFAULT_COLOR_FILE_NAME, DEFAULT_COLOR_FILE_EXT, DEFAULT_COLOR_FILE_SIZE,
    DEFAULT_COLOR_GENERAL_TEXT, MAX_PATH_HISTORY,
    FILTER_TEXT_WIDTH,
    SPLITTER_HANDLE_QSS_HORIZONTAL, SPLITTER_MAX_PANE_PX,
    ZX_NEXT_UNITE_DOTN_VERSION,
    ZXNR_NEX_FLAVORS, QLNR_FLAVORS, QLNR_FLAVOR_JOBS,
    deploypak_counts, hex_to_qcolor,
    normalize_history_folder,
    open_path_with_system_shell, qcolor_to_hex, read_deploypak,
    readable_text_color, qlnextremote_blob_has_header,
    qlnextremote_exe_banner, qlnextremote_flavors_due,
    zxnextremote_flavors_due,
    zxnextremote_package_binary,
)
from zxnu_pathhistorycombo import FolderHistoryCombo
from zxnu_workers import (
    RE_CANCEL_GRACE_MS, RE_MAX_REMOTE_PATH, RE_UPD_EXTRA_RETRIES,
    CompactButton, DotDotFirstProxyModel,
    as_emulator_launch, root_tree_at, tree_row_on_screen,
    expanded_dirs, local_model_idle_root, rescan_local_dir,
    bind_select_all_except_updir, os_clipboard_files, os_clipboard_is_cut,
    zip_create_with_dialog, zip_extract_with_dialog, zip_unique_name,
)

# Roles carrying the remote entry's full posix path and its directory flag.
RE_PATH_ROLE = Qt.UserRole + 1
RE_ISDIR_ROLE = Qt.UserRole + 2
# Resolved ONCE at import: PySide6 materialises enum members lazily, and
# a first-touch inside a hot repaint path has been seen crashing when it
# lands mid garbage-collection (the machine-colour suite reproduced it).
RE_BG_ROLE = Qt.ItemDataRole.BackgroundRole
RE_FG_ROLE = Qt.ItemDataRole.ForegroundRole
# Same rule, for the roles ColoredFileSystemModel's sort/paint reads use.
_FS_NAME_ROLE = QFileSystemModel.Roles.FileNameRole
_DISPLAY_ROLE = Qt.ItemDataRole.DisplayRole


# CompactButton (imported above from zxnu_workers) backs the Up / Refresh /
# + Drive buttons in both navigation bars — it is shared with the SD Card
# tab's explorer pair, whose rows mirror these.

ARROW_BTN_W = 40

# Sort persistence. Each pane's sort is stored as "<key>:<asc|desc>" where key is
# name/size/type (+ modified, local pane only). The two panes place those columns
# differently, so the key<->visible-column mappings differ: the local
# (QFileSystemModel) columns are Name(0)/Size(1)/Type(2)/Modified(3); the Next
# (QStandardItemModel) columns are Name(0)/Type(1)/Size(2) — the wire listing
# carries no timestamp, so the Next pane has no Modified column and a stray
# "modified" in its saved sort falls back to name via the .get() lookups.
RE_SORT_KEYS = ("name", "size", "type", "modified")
RE_LOCAL_SORT_COL = {"name": 0, "size": 1, "type": 2, "modified": 3}
RE_LOCAL_SORT_KEY = {v: k for k, v in RE_LOCAL_SORT_COL.items()}
RE_NEXT_SORT_COL = {"name": 0, "type": 1, "size": 2}
RE_NEXT_SORT_KEY = {v: k for k, v in RE_NEXT_SORT_COL.items()}


def _parse_re_sort(s):
    """Parse a saved "<key>:<asc|desc>" sort string to (key, Qt.SortOrder).

    Anything unrecognised falls back to the default: Name, ascending (A first).
    """
    key, _, order = (s or "").partition(":")
    key = key.strip().lower()
    if key not in RE_SORT_KEYS:
        key = "name"
    order = (Qt.DescendingOrder if order.strip().lower() == "desc"
             else Qt.AscendingOrder)
    return (key, order)


def _re_sort_to_str(key, order):
    return f"{key}:{'desc' if order == Qt.DescendingOrder else 'asc'}"


def _wrap_dialog_text(text, width=76):
    """Hard-wrap *text* for a QInputDialog label, paragraph by paragraph.

    The label is a plain QLabel without word wrap, so a long paragraph is
    ONE line and the dialog grows to fit it - past the right edge of a
    laptop screen, input box and all (9.7.2). 76 columns of the app's
    monospace font sit comfortably inside any display the app runs on.
    Hyphens are not break points: the text names files such as
    zxnextremote-httpbridge.nex, which three of the translations placed
    exactly where the default rule cut them in two (review).
    """
    return "\n\n".join(
        textwrap.fill(par, width, break_on_hyphens=False,
                      break_long_words=False) if par.strip() else par
        for par in str(text).split("\n\n"))


def _parse_dot_version(s):
    """Parse a dot version string ("5.8.0") to an int tuple for ordering.

    None for anything that does not split into plain integers: the session
    tabs' update action enables on "remote is OLDER", and an unreadable
    remote version must count as UNKNOWN, never as older — offering a
    confident update off a garbled 'Y' reply would be a lie.
    """
    try:
        parts = tuple(int(p) for p in str(s).strip().split("."))
    except (TypeError, ValueError):
        return None
    return parts or None


# ZX Next Remote listener ident types (the 'Y' reply), spelled exactly like
# the artifact names — zxnextremote-<type>.nex, the 1.0.2 changelog's own
# spelling rule; three since 9.7.49 (zxnt, ZX Next Transfer) — and the
# version floor for the self-update: the swap runs through the far side's
# 'U' release op, which ZXNR grew in 1.0.3 (older builds answer 'U' with
# silence; the zxnt build, first shipped in 1.6.0, has always had it).
ZXNR_IDENT_TYPES = ZXNR_NEX_FLAVORS
ZXNR_SELF_UPDATE_FLOOR = (1, 0, 3)
# Where a .sync5 dot lives on every Next: NextZXOS's dot-command folder,
# the only place ".sync5" resolves from the command line. The remote
# update therefore never asks (9.7.2) - it used to prompt for a target
# directory that had exactly one right answer.
SYNC5_DOT_DIR = "c:/dot"
# Where a ZX Next Remote .nex is recommended to live; the update prompt's
# default, still editable because a user may keep the app elsewhere.
ZXNR_HOME_DIR = "c:/home"
# QLNextRemote, the Sinclair QL port: its 'Y' ident type, and the version
# floor for its self-update. A 0.4.0 job answers 'U' with 'O' and would
# accept the swap, but it neither sets the QDOS header on the staged file
# nor relaunches itself, so the swapped file would not run: only 0.5.0+ is
# offered. The job lives in the QL's HOME folder, which its OS protection
# does not cover, so the swap never meets a refusal there.
QLNR_IDENT_TYPE = "qlnextremote"
# Every QL job's ident (9.7.50): QLNextRemote and QL Next Transfer ("qlnt",
# QLNextRemote 1.7.0's landing-screen job; its job file is
# qlnexttransfer_exe - QLNR_FLAVOR_JOBS, never formatted from the ident).
# An alias of zxnu_config's tuple, like ZXNR_IDENT_TYPES above; every reader
# iterates it, and the floor below holds for both (QL Next Transfer starts
# at 1.7.0).
QLNR_IDENT_TYPES = QLNR_FLAVORS
QLNR_SELF_UPDATE_FLOOR = (0, 5, 0)
QLNR_HOME_DIR = "W:/HOME"


def _default_item_colors():
    """The SD Card Utility's image-tree item colours as a fresh dict of QColor.

    Keys mirror the SETTING_COLOR_* families used by the SD-card explorer so the
    host can push its live ``img_color_*`` values straight in (see
    RemoteExplorerWidget.set_item_colors). Used until the host supplies the
    user's configured colours.
    """
    return {
        "up_directory": hex_to_qcolor(DEFAULT_COLOR_UP_DIRECTORY),
        "dir_name":     hex_to_qcolor(DEFAULT_COLOR_DIR_NAME),
        "dir_type":     hex_to_qcolor(DEFAULT_COLOR_DIR_TYPE),
        "file_name":    hex_to_qcolor(DEFAULT_COLOR_FILE_NAME),
        "file_ext":     hex_to_qcolor(DEFAULT_COLOR_FILE_EXT),
        "file_size":    hex_to_qcolor(DEFAULT_COLOR_FILE_SIZE),
        "general_text": hex_to_qcolor(DEFAULT_COLOR_GENERAL_TEXT),
    }


class HostItemColors:
    """The item colours for a LOCAL file tree, read live off the host.

    Used by the two local trees that live on the host rather than inside
    this widget: the SD Card Utility's local pane (9.7.37) and the NextSync
    tab's Classic sync tree (9.7.39). It moved here from zxnu_sdcard_explorer
    when the second one needed it, so it sits beside the one model it feeds.

    ColoredFileSystemModel only ever subscripts what it is handed, so a
    mapping is enough and a plain dict is not what we want here. The Remote
    Explorer can afford a dict because the host PUSHES into it
    (set_item_colors mutates it in place on every Settings change); these two
    trees have no such push, and a dict snapshotted at construction would be
    wrong twice over:

      * both trees are built long before the config file is read, so a
        snapshot holds the DEFAULT colours - and it would keep holding them
        for exactly the user who bothered to pick their own; and
      * Settings REBINDS host.img_color_* to brand-new QColor objects rather
        than mutating them, so even a later-seeded snapshot would go stale on
        the first colour change.

    Reading through on every access sidesteps both: there is no moment at
    which this can be out of date, and no new startup hook to forget. The
    keys are already an exact 1:1 match for the host attribute names.

    NEVER RAISES. data() subscripts this inside Qt's paint path with no
    guard, so a missing attribute (a host still being built, a key added to
    the model later) must fall back rather than throw an exception through
    the painter.
    """

    __slots__ = ("_host",)

    def __init__(self, host):
        self._host = host

    def __getitem__(self, key):
        col = getattr(self._host, "img_color_" + key, None)
        if col is None:
            col = getattr(self._host, "img_color_general_text", None)
        # None, NOT an invalid QColor. data() hands whatever this returns
        # straight back as the ForegroundRole, and QStyledItemDelegate turns a
        # QColor into a QBrush - an INVALID one paints BLACK, which on the dark
        # ground these explorers use would be an invisible row rather than the
        # "no opinion" it looks like in the source. Returning None leaves the
        # role unset, which is what an unpainted row was before this model
        # took over these trees (9.7.37 / 9.7.39) and lets the view use its
        # own palette.
        return col


class ColoredFileSystemModel(QFileSystemModel):
    """QFileSystemModel that tints each column with the SD-card explorer's
    configurable item colours, so every local file tree matches the look of
    the SD Card Utility's image tree.

    ``colours`` is anything subscriptable by the seven keys below, and it is
    re-queried on every paint rather than cached — so a colour change needs a
    repaint, never a re-listing of the folder. Two shapes are in use across
    three trees: the Remote Explorer's local pane passes a live dict (see
    _default_item_colors) that the host mutates in place via set_item_colors,
    while the SD Card Utility's local pane (9.7.37) and the NextSync tab's
    Classic sync tree (9.7.39) each pass a HostItemColors that reads straight
    through to host.img_color_* on each lookup. A lookup may return None,
    meaning "no opinion" — leave the role unset rather than substituting an
    invalid QColor, which paints black.

    QFileSystemModel's native column order is 0=Name, 1=Size, 2=Type, so the
    colour mapping is keyed off that (the view re-orders them visually to
    Name/Type/Size to mirror the image tree).

    SORTING (9.7.39): DotDotFirstProxyModel compares the Name and Type
    columns through this model's sort_text() rather than through data(),
    and reads names with the base-class call - a Python data() override is
    a C++->Python crossing per read, and painting the trees had made a Type
    sort of 5,223 entries 0.58 s against 0.09 s on a plain model (0.19 s
    now). sort_text must stay equal to data(DisplayRole) for those columns;
    tests/test_proxy_sort_fastpath.py pins that and the resulting order.

    ONLY data() IS OVERRIDDEN among Qt's virtuals (the helpers below are
    plain Python), and that is what makes this safe to drop under a tree's
    existing drag & drop. flags(), mimeData()/mimeTypes() and the
    supported drag/drop actions are QFileSystemModel's own - measured
    identical to a plain model, through DotDotFirstProxyModel, when the
    Classic sync tree moved onto this class (9.7.39). Keep it that way. All
    three trees on this class assign their own startDrag (the Classic tree
    since 9.7.39: copy only, never the ".." row), so the drag PAYLOAD and
    ACTIONS are theirs - but Qt still starts a drag only on rows the MODEL
    flags ItemIsDragEnabled (selectedDraggableIndexes), so flags() stays
    load-bearing. And the model stays read-only (QFileSystemModel's
    default): every tree takes drops through its own assigned
    dragEnter/dragMove/drop handlers, never through
    ItemIsDropEnabled/dropMimeData, which setReadOnly(False) would switch on.
    Two guards keep that path dead today: the read-only flag itself
    (dropMimeData returns False on a read-only model - measured, although
    canDropMimeData still says True) and each assigned dropEvent REPLACING
    QAbstractItemView.dropEvent, the one caller of dropMimeData. Lose BOTH -
    a writable model AND a handler that falls through to the base - and Qt
    performs a real file move (dropMimeData renames on MoveAction) behind
    the app's back. Never override the FileNameRole either: fileName()
    reads it through this method, and the ".." guards, the name filter, the
    sort and every drop target resolve rows by it.
    """

    def __init__(self, colours, parent=None):
        super().__init__(parent)
        self._colours = colours
        self._recheck = set()       # folders whose sizes the next listing checks
        self._sizes = {}            # path -> (mtime in ms, size) where Qt is wrong
        self.directoryLoaded.connect(self._check_sizes)

    # ---- the sizes Qt misses (9.8.5) --------------------------------------
    # Re-reading a folder, Qt takes a file for unchanged when its name, type,
    # permissions and mtime are (QExtendedInformation::operator==): its SIZE is
    # not compared. A file listed while empty and filled within one step of the
    # disk's clock - 2 s on FAT, some ms on older Linux kernels - stayed at
    # "0 B" through every Refresh. So a Refresh (zxnu_workers.rescan_local_dir)
    # has the folder's sizes read here once Qt has listed it, and size()
    # answers with those that differ, for as long as the mtime is that one.
    def recheck_sizes(self, folders):
        """Check the sizes in *folders* when Qt has next listed each."""
        self._recheck.update(QDir.cleanPath(f) for f in folders)

    def _check_sizes(self, folder):
        folder = QDir.cleanPath(folder)
        if folder not in self._recheck:
            return
        self._recheck.discard(folder)
        prefix = folder.rstrip("/") + "/"
        self._sizes = {p: v for p, v in self._sizes.items()
                       if p[:p.rfind("/") + 1] != prefix}
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        if not entry.is_file():
                            continue
                        st = entry.stat()
                    except OSError:
                        continue
                    index = self.index(prefix + entry.name)
                    ms = st.st_mtime_ns // 1_000_000
                    if (index.isValid() and self._mtime_ms(index) == ms
                            and QFileSystemModel.size(self, index) != st.st_size):
                        self._sizes[prefix + entry.name] = (ms, st.st_size)
                        cell = index.siblingAtColumn(1)
                        self.dataChanged.emit(cell, cell)
        except OSError:
            pass                    # gone or unreadable: Qt's own answer stands

    def _mtime_ms(self, index):
        return self.lastModified(index).toMSecsSinceEpoch()

    def size(self, index):
        if self._sizes:
            ms, size = self._sizes.get(self.filePath(index), (None, 0))
            if ms is not None and ms == self._mtime_ms(index):
                return size
        return QFileSystemModel.size(self, index)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if (role == Qt.ItemDataRole.DisplayRole and index.isValid()
                and index.column() == 1):
            # Size column: one unified human-readable unit (blank for folders and
            # the ".." row), so it matches the Next pane instead of the OS-localised
            # "octets/Kio". The real byte count is still used for sorting (see
            # DotDotFirstProxyModel.lessThan).
            if self.isDir(index) or self._name(index) == "..":
                return ""
            return _human_size(self.size(index))
        if (role == Qt.ItemDataRole.DisplayRole and index.isValid()
                and index.column() == 2):
            # Type column: mirror the Next pane / SD-card image tree ("DIR" for
            # folders and the ".." row, the file's extension otherwise) instead
            # of the OS-localised description ("File folder", "Compressed
            # archived file", "text/plain", ...).
            return self._type_text(index)
        if (role == Qt.ItemDataRole.DisplayRole and index.isValid()
                and index.column() == 3):
            # Modified column: a fixed ISO-style stamp instead of the OS-locale
            # short form, so a column of dates lines up and reads at a glance
            # (the whole point is spotting which files a sync just touched).
            # Blank for the ".." row; folders keep their real mtime. Sorting
            # compares the actual QDateTime (DotDotFirstProxyModel.lessThan),
            # never this string.
            #
            # toLocalTime() is load-bearing: QDateTime.toString() prints the
            # time in whatever spec the QDateTime CARRIES, and Qt has shipped
            # file-time stamps in both LocalTime and UTC specs across
            # versions/platforms (Windows file times are UTC FILETIMEs
            # underneath). Displaying a UTC-spec'd stamp raw shifts every
            # date by the timezone offset — hours off, silently. Converting
            # explicitly is a no-op when the stamp is already local and the
            # correct wall-clock everywhere else.
            if self._name(index) == "..":
                return ""
            return (self.lastModified(index)
                    .toLocalTime().toString("yyyy-MM-dd HH:mm"))
        if role == Qt.ItemDataRole.ForegroundRole and index.isValid():
            c = self._colours
            if self._name(index) == "..":     # the parent ".." up-entry
                return c["up_directory"]
            is_dir = self.isDir(index)
            col = index.column()
            if col == 0:                       # Name
                return c["dir_name"] if is_dir else c["file_name"]
            if col == 2:                       # Type
                return c["dir_type"] if is_dir else c["file_ext"]
            if col == 1 and not is_dir:        # Size (blank for folders)
                return c["file_size"]
            if col == 3:                       # Modified (same tint as Size)
                return c["file_size"]
            return None                        # let the view use its default
        return super().data(index, role)

    # ---- reads that never re-enter data() (9.7.39) ------------------------
    # fileName() is QFileSystemModel's INLINE index.data(FileNameRole): a
    # call back through the virtual data(), i.e. into this Python override
    # again - a second C++->Python crossing for every one this method is
    # already serving. The sort proxy asks for names on every comparison, so
    # those crossings were most of what painting the trees made sorting cost
    # (measured: a Type sort of System32's 5,223 entries 0.09 s on a plain
    # model -> 0.58 s on this one). The base-class call answers the same
    # string - FileNameRole is not overridden here, and must not be - with
    # no crossing. isDir()/size()/lastModified() read the file node directly
    # and never go through data(), so they need nothing.
    def _name(self, index):
        return QFileSystemModel.data(self, index, _FS_NAME_ROLE) or ""

    def _type_text(self, index, name=None):
        """The Type column's text: "DIR" for a folder or the ".." row, else
        the extension after the last dot - what data() shows AND what sort_text
        sorts by, from this one place, so the two cannot drift apart. *name*
        is the row's file name when the caller already has it (the sort
        proxy reads it for its ".." test); None reads it here."""
        if self.isDir(index):
            return "DIR"
        if name is None:
            name = self._name(index)
        if name == "..":
            return "DIR"
        return _ext_type_text(name)

    def sort_text(self, index, name=None):
        """The DisplayRole text of *index* for the columns the sort proxy
        compares as TEXT (Name = 0, Type = 2), computed without re-entering
        data(); None for any other column, which sends the proxy back to
        Qt's own comparison. *name*, when given, must be the row's file name
        (the FileNameRole), and only spares the Type column a second read.

        DotDotFirstProxyModel.lessThan duck-types this (zxnu_workers cannot
        import this module - the import runs the other way). It must equal
        data(index, DisplayRole) exactly for those two columns, which is
        why column 2 goes through _type_text, and why column 0's display
        text must stay QFileSystemModel's own: override it in data() and
        this hook has to follow, or the sort would order by one text while
        showing another. tests/test_proxy_sort_fastpath.py pins the
        equality on every row it generates."""
        col = index.column()
        if col == 0:
            return QFileSystemModel.data(self, index, _DISPLAY_ROLE)
        if col == 2:
            return self._type_text(index, name)
        return None


def _human_size(n):
    """One unified, human-readable size string used by BOTH Remote Explorer panes
    and, through ColoredFileSystemModel, by the SD Card Utility's local pane
    (9.7.37) and the NextSync Classic sync tree (9.7.39):
    exact bytes under 1 KiB, then one decimal in K/M/G (e.g. "512 B", "6.8 K",
    "4.0 M"). Replaces the OS-localised "octets/Kio" text on the local side and the
    terse "1B/10K" on the Next side. Sorting always uses the real byte count, never
    this text, so mixed magnitudes still order correctly.

    n is scaled down by 1024 each loop iteration, so once we stop the value is
    already in the current unit - format it as-is.

    Deliberately NOT what the NextSync console uses for its transfer lines
    (zxnu_config.log_size, 9.7.21): a column has room for "6.8 K" and wants
    every row the same width, a log line has room to spell out kilobytes and
    add megabytes beside them.
    """
    if n is None:
        return ""
    n = float(n)
    for unit in ("B", "K", "M", "G"):
        if n < 1024 or unit == "G":
            return f"{int(n)} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} G"


def _ext_type_text(name):
    """Type text for a file entry, used by BOTH Remote Explorer panes and,
    through ColoredFileSystemModel, by the SD Card Utility's local pane
    (9.7.37), the NextSync Classic sync tree (9.7.39) and the SD-card image
    tree: what follows the LAST dot. Until 9.7.78 it was the FIRST dot's
    segment, so "santamagicwagon-0.15.0-rc1.nex" showed "15" and
    "a.tap.zip" showed "tap"."""
    return name.rsplit(".", 1)[1] if "." in name else ""


def _posix_join(base, name):
    base = base or "/"
    if not base.endswith("/"):
        base += "/"
    return posixpath.normpath(base + name)


#: Where a Next pane starts when the folder it remembers is on any other
#: drive: C: is the boot SD card, the one drive every Next always has. A
#: second card (a KS3's D:) or an extra reader can be gone at the next
#: connection, and opening a path on a missing drive hangs the Next.
RE_SAFE_START_DIR = "C:/"


#: The first .sync5 dot whose getdrives ('W') PROBES the letters D..P the
#: way the NextZXOS Browser does (5.9.15): its list is what NextZXOS has
#: mapped, so the user-declared "+ Drive" letters are not added to it.
RE_SYNC_PROBED_DRIVES = (5, 9, 15)

#: The first ZX Next Remote whose Listener does the same (1.12.0, all three
#: flavors: httpbridge, n2n, zxnt). Up to 1.11.0 its answer was a list the
#: user typed under its Settings -> Drives, which could name a drive that
#: is not there, so those builds keep the extras like an old dot.
RE_ZXNR_PROBED_DRIVES = (1, 12, 0)


def _re_drive_of(path):
    """Drive letter of a remote path ("M:/games" -> "M"), "" when unprefixed.

    An unprefixed path ("/games") lands on the dot's current drive, exactly as
    it always did; a prefixed one targets that drive explicitly (esxDOS
    resolves "m:/..." natively, so the dot needs no translation)."""
    p = path or ""
    return p[0].upper() if len(p) >= 2 and p[1] == ":" and p[0].isalpha() else ""


def _re_norm_dir(p):
    """Normalise a remote directory path: a bare drive ("M:", as
    posixpath.dirname yields for "M:/x") becomes that drive's root ("M:/"),
    and empty becomes "/"."""
    if not p:
        return "/"
    if _re_drive_of(p) and len(p) == 2:
        return p + "/"
    return p


def _same_local_dir(a, b):
    """Whether two spellings name the same LOCAL folder: slashes unified,
    a trailing slash ignored, case folded where the file system folds it
    (os.path.normcase). Empty or None on either side is never a match."""
    if not a or not b:
        return False

    def _norm(p):
        return os.path.normcase(p.replace("\\", "/").rstrip("/"))
    return _norm(a) == _norm(b)


def sync_root_may_not_follow(path, home=None, env=None):
    """Why the sync root must not FOLLOW the local pane to *path*, or ""
    when it may: a drive root, the home folder, a folder above it or a
    system folder never becomes the sync root because the pane was walked
    there (a Classic sync sends everything under its root).

    These are the rules of zxnu_config.nextsync_root_unsuitable, the one
    the default sync root is chosen by, WITHOUT its last one, the write
    test. On Windows that test creates and removes a file in the folder,
    and that changes the folder's modified date (measured: it does, in
    under a millisecond). Once, for a default being chosen, nobody sees it;
    here it would run at every step of a walk through the disk and stamp
    today's date on every folder merely looked at. A folder that cannot be
    written to may therefore become the sync root by being browsed, as it
    could with the button this replaced: a sync that needs to write there
    says so then. tests/test_remote_explorer_widget.py holds the two
    functions to the same answers on everything but that test.

    *home* and *env* are for tests (default: the real home folder and
    ``os.environ``)."""
    if not path:
        return "no folder"
    try:
        real = os.path.realpath(os.path.abspath(path))
    except (OSError, ValueError):
        return "unresolvable"
    if not os.path.isdir(real):
        return "not a folder"
    if os.path.dirname(real) == real:
        return "a drive or filesystem root"
    key = os.path.normcase(real)
    try:
        home_dir = os.path.realpath(home if home is not None
                                    else os.path.expanduser("~"))
    except (OSError, ValueError):
        home_dir = ""
    if home_dir:
        home_key = os.path.normcase(home_dir)
        if key == home_key:
            return "the home folder itself"
        if home_key.startswith(key.rstrip("\\/") + os.sep):
            return "a folder above the home folder"
    env = os.environ if env is None else env
    for var in ("SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)",
                "ProgramW6432"):
        base = (env.get(var) or "").strip()
        if not base:
            continue
        try:
            base_key = os.path.normcase(os.path.realpath(base))
        except (OSError, ValueError):
            continue
        if key == base_key or key.startswith(base_key.rstrip("\\/") + os.sep):
            return "a system folder"
    return ""


def _norm_remote_dir(p):
    """Normalise a saved Next-side folder path to an absolute posix dir.

    Blank/invalid restores to "/". Keeps an optional drive prefix ("M:/games")
    so a session on a secondary drive restores to that drive. Used when
    restoring the last-browsed remote folder from the config file (see
    RemoteExplorerWidget.on_connected).
    """
    p = (p or "").replace("\\", "/").strip()
    if not p:
        return "/"
    drive = _re_drive_of(p)
    if drive:
        rest = p[2:]
        if not rest.startswith("/"):
            rest = "/" + rest
        return drive + ":" + posixpath.normpath(rest)
    if not p.startswith("/"):
        p = "/" + p
    return posixpath.normpath(p)


def _drag_button_down():
    """True while a physical mouse button is still held — i.e. the drag is
    still HOVERING, no drop has happened yet. Windows drop targets are
    documented to call IDataObject::GetData mid-hover (CFSTR_INDRAGLOOP
    exists precisely because of that), and blocking there would freeze the
    drag cursor for the whole download; the real drop's data extraction
    only ever runs after the button was released, so the button state IS
    the hover/drop discriminator. GetAsyncKeyState is used because Qt's
    own mouseButtons() goes stale once the OLE drag loop owns the mouse.
    Non-Windows platforms request drag data at drop time, so they never
    need the distinction (False). Both buttons are checked: VK_LBUTTON /
    VK_RBUTTON are PHYSICAL buttons for GetAsyncKeyState, so a swapped-
    buttons primary drag holds VK_RBUTTON."""
    if sys.platform == "win32":
        try:
            import ctypes
            state = ctypes.windll.user32.GetAsyncKeyState
            return bool((state(0x01) | state(0x02)) & 0x8000)
        except Exception:
            return False
    return False


class _StagedDragMime(QMimeData):
    """Drag payload for Next-pane entries whose local copies are still
    DOWNLOADING when the drag starts.

    Two hard requirements pull in opposite directions, and both are
    field-proven:

    1. The drag must start the INSTANT the gesture does. The first cut
       downloaded first and called QDrag.exec() after: over a real UART the
       fetch takes seconds, the user releases over Explorer long before it
       ends, and a drag exec'd after the release drops nothing.
    2. The file URLs must be advertised — non-empty — from that same
       instant. Windows decides the drop-allowed cursor DURING hover, by
       asking the data object whether it can produce CF_HDROP, which Qt
       answers by calling urls() on this object. The second cut withheld
       the URLs until the download finished, and Explorer showed the
       red "no drop" cursor (the field report: "it becomes a red circle
       that clearly says I won't be able to paste here").

    Both are satisfied by naming the staged paths UP FRONT: the staging
    folder and the file names inside it are known as soon as the drag
    starts (``stage['expect']``), long before the bytes arrive, and the
    URLs are stored on this object immediately. Only the CONTENT has to
    wait — so retrieveData blocks just once, at the real drop, until the
    background download has actually written those files. That is the
    delayed-rendering shape WinSCP/7-Zip/Outlook use; Explorer imposes no
    timeout on a GetData that keeps pumping.

    A request is treated as the real drop only when no mouse button is
    held and the cursor is not over our own panes — Explorer and our own
    drag handlers both ask this question repeatedly mid-hover, and
    blocking there would stall the gesture the user is still making."""

    def __init__(self, widget, stage):
        super().__init__()
        self._widget = widget
        self._stage = stage
        self._waited = False

    def retrieveData(self, fmt, preferred):
        if (fmt == "text/uri-list" and not self._waited
                and self._stage is not None
                and not self._stage.get('done')
                and not self._widget._drag_over_own_panes()
                and not _drag_button_down()):
            # The real drop, with the download still in flight: hold the
            # target here until the files this payload NAMES exist.
            self._waited = True
            staged = self._widget._await_drag_stage(self._stage)
            if staged:
                # Serve exactly what landed (a folder download can differ
                # from the predicted top-level names).
                self.setUrls([QUrl.fromLocalFile(p) for p in staged])
        return super().retrieveData(fmt, preferred)


class SessionTab(QWidget):
    """One connected Next as a vertical tab down the side of the Next pane.

    The machine combo tells you which machine you drive, but switching
    through it costs a click, a read and a second click. With two or more
    Nexts on the line the roster is small and fixed, so it can simply BE
    on screen: one tab per machine, piled top-down, the driven one lit.
    Clicking a tab is the combo pick it stands for — same request, same
    guards (RemoteExplorerWidget._request_machine).

    Text runs bottom-to-top like every side tab (IDE tabs, browser
    sidebars): a horizontal label wide enough for "10.0.0.7 #1 - N-GO"
    would eat ~140px of the listing, and the listing is the point of the
    pane. Colours come from the PALETTE rather than the app's hardcoded
    chrome so the tab follows whatever theme is live.

    Two opt-in channels ride on top of that (9.5.27):

    * ``tint`` - the user's per-machine colour (the same one the machine
      combo wears), painted INSTEAD of the palette background so a Next
      is recognisable by colour alone. The active/inactive distinction
      survives it: the driven machine gets the tint at full strength
      plus a bright rim, a benched one a darkened wash. The label flips
      between black and white to stay readable on whatever was picked
      (``readable_text_color``) - a fixed foreground is invisible on
      half the colour wheel.
    * ``on_menu`` - a right-click handler, called with the GLOBAL
      position, so the strip can offer the same per-machine actions the
      top bar offers for the driven one (switch / name+colour /
      disconnect). Tabs are rebuilt wholesale on every roster change, so
      the handler is re-bound with the tab and can never outlive its sid.
    """

    W = 26                       # strip width; the text is what is tall
    _PAD = 10                    # end padding, both ends of the label

    def __init__(self, text, active, on_click, parent=None, *,
                 tint=None, on_menu=None):
        super().__init__(parent)
        self._text = text or ""
        self._active = bool(active)
        self._on_click = on_click
        # QColor or None. Kept as a plain attribute rather than widget
        # state to restyle later: _rebuild_session_strip throws every tab
        # away on each roster/name change, so the tint has to arrive with
        # the constructor or it would be lost on the next repaint.
        self._tint = tint if (tint is not None and tint.isValid()) else None
        self._on_menu = on_menu
        # "Shown, but cannot be used right now" (9.6.2). A plain attribute
        # rather than setEnabled(False): paintEvent below never consults
        # isEnabled(), so a disabled tab with a user-picked tint would look
        # exactly like a working one - dead to clicks and silent about it.
        # Staying enabled also keeps tooltip delivery entirely in our hands,
        # which is where the reason for the block is shown.
        self._blocked = False
        # An operation running on this Next (see set_busy): None = idle,
        # -1 = busy with no figure, 0..100 = how far it has got.
        self._busy = None
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(self._text)
        fm = QFontMetrics(self.font())
        want = fm.horizontalAdvance(self._text) + self._PAD * 2
        # Capped so one long name cannot push the others off a short pane;
        # the full text is always in the tooltip.
        self.setFixedSize(self.W, max(56, min(200, want)))

    def set_active(self, active):
        active = bool(active)
        if active != self._active:
            self._active = active
            self.update()

    def set_busy(self, value):
        """Show that an operation runs on this Next: None = idle, -1 = busy
        with no figure to give, 0..100 = its percentage. Painted as a thin
        line along the tab's inner edge (the one next to the listing), so a
        Next that works while another one is on show can be told at a
        glance. No text: the tab's label stays the machine's name."""
        if value is not None:
            try:
                value = int(value)
            except (TypeError, ValueError):
                value = -1
            value = -1 if value < 0 else min(100, value)
        if value != self._busy:
            self._busy = value
            self.update()

    def busy(self):
        """What set_busy was last given (None = idle)."""
        return self._busy

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self._blocked:
            event.accept()             # greyed out: the tooltip says why
        elif event.button() == Qt.LeftButton and self._on_click is not None:
            self._on_click()
        else:
            super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        """Swallow doubles: QWidget's default re-dispatches a double click
        into mousePressEvent, so without this a fast double click fired
        _on_click TWICE - harmless on a session tab (switching to the
        machine already driven is a no-op) but an EmulatorTab's click
        LAUNCHES, and two launches mount one disk image twice. The first
        press of the pair has already acted; the double adds nothing."""
        if event.button() == Qt.LeftButton:
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event):
        """Right-click: hand the GLOBAL position to the host's builder.

        contextMenuEvent rather than the CustomContextMenu policy the two
        views use: this is a hand-painted QWidget with no viewport to map
        through, and the event already carries the screen position a
        QMenu wants.
        """
        if self._on_menu is None:
            super().contextMenuEvent(event)
            return
        event.accept()
        self._on_menu(event.globalPos())

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pal = self.palette()
        if self._tint is not None:
            # The machine's own colour. Active = as picked; benched = the
            # same hue, dimmed - so "which one is lit" stays a brightness
            # difference (the palette's own signal) and never depends on
            # telling two hues apart.
            bg = self._tint if self._active else self._tint.darker(190)
            fg = readable_text_color(bg)
        elif self._active:
            bg = pal.color(QPalette.ColorRole.Highlight)
            fg = pal.color(QPalette.ColorRole.HighlightedText)
        else:
            bg = pal.color(QPalette.ColorRole.Button).darker(115)
            fg = pal.color(QPalette.ColorRole.ButtonText)
        rimmed = self._tint is not None and self._active
        dashed = False
        if self._blocked:
            # Three cues, because one is not enough at 26px. Draining the
            # SATURATION carries the tinted case on its own (a green tab
            # becomes a grey one), but an untinted tab is already grey, so
            # darkening alone moved it only ~19% and read as a rendering
            # artefact. The dashed outline and the translucent label are
            # what make the untinted case unmistakable.
            grey = QColor(bg).toHsv()
            grey.setHsv(grey.hue(), 0, max(70, grey.value() - 40))
            bg = grey
            fg = readable_text_color(bg)
            fg.setAlpha(130)
            rimmed, dashed = False, True
        if rimmed:
            # A rim in the readable foreground: on a dark tint the dimmed
            # and the full shade can sit close together, and the driven
            # machine must never be ambiguous.
            p.setPen(QPen(fg, 2))
        elif dashed:
            _dash = QPen(fg, 1, Qt.PenStyle.DashLine)
            p.setPen(_dash)
        else:
            p.setPen(Qt.NoPen)
        p.setBrush(bg)
        # Rounded on the OUTER edge only would need a path; a plain
        # rounded rect reads as a tab well enough and costs one call.
        # The rim needs a pixel of room for the pen (drawn centred on the
        # path); everything else keeps the original geometry exactly.
        box = (self.rect().adjusted(1, 1, -2, -2) if (rimmed or dashed)
               else self.rect().adjusted(0, 0, -1, -1))
        p.drawRoundedRect(box, 6, 6)
        if self._busy is not None:
            # The busy line: a 3px track down the inner edge, filled from
            # the bottom (the way the label reads) up to the percentage; a
            # busy tab with no figure shows the whole line, half lit.
            track = QRect(1, 5, 3, max(1, self.height() - 10))
            ink = QColor(fg)
            ink.setAlpha(70)
            p.fillRect(track, ink)
            ink.setAlpha(140 if self._busy < 0 else 255)
            if self._busy < 0:
                p.fillRect(track, ink)
            else:
                done = (track.height() * self._busy) // 100
                p.fillRect(QRect(track.x(), track.bottom() + 1 - done,
                                 track.width(), done), ink)
        # Bottom-to-top: put the origin at the bottom-left and turn left,
        # which makes the drawing rect (height x width).
        p.translate(0, self.height())
        p.rotate(-90)
        p.setPen(fg)
        box = QRect(self._PAD, 0, self.height() - self._PAD * 2, self.W)
        text = QFontMetrics(self.font()).elidedText(
            self._text, Qt.TextElideMode.ElideRight, box.width())
        p.drawText(box, int(Qt.AlignmentFlag.AlignVCenter
                            | Qt.AlignmentFlag.AlignLeft), text)
        p.end()


class EmulatorTab(SessionTab):
    """One INSTALLED emulator as a vertical tab down the LEFT edge of the
    local pane - the mirror of the session strip on the Next side.

    Same 26px strip, same bottom-to-top label, same the-whole-widget-is-
    the-button. What differs is semantic: an emulator is never "the one
    this pane drives", so there is no active state to light, and a click
    LAUNCHES instead of switching. The tab exists only while its emulator
    is detected, which is the same rule the SD Card tab's Launch buttons
    follow (they are hidden, not disabled, when nothing was found) - so
    the strip answers "what can I boot from here?" just by existing.

    A right-click carries the same ``on_menu`` channel a SessionTab has,
    and the ``tint`` the same meaning (9.6.0): the user's picked colour
    for THAT emulator, painted instead of the palette background. There
    is no active/inactive here, so the tint is simply the colour as
    picked. One colour per emulator, shared by both strips and by the SD
    Card tab's Launch buttons — see emulator_color_menu below.
    """

    def __init__(self, text, on_click, parent=None, *, tooltip="",
                 tint=None, on_menu=None, blocked=False,
                 on_hover_blocked=None):
        super().__init__(text, False, on_click, parent,
                         tint=tint, on_menu=on_menu)
        # *blocked*: the emulator is installed but cannot start right now
        # (no disk image, or another emulator still holds it). The tab stays
        # in the strip - dropping it would read as "MAME is gone", which is
        # a different and wrong answer - but is greyed and inert, with the
        # reason as its tooltip. Tabs are rebuilt wholesale on every
        # refresh, so this arrives with the constructor exactly like *tint*.
        self._blocked = bool(blocked)
        # *on_hover_blocked* (9.7.2): pointing at a GREYED tab re-asks the
        # host whether its image is still busy. The busy verdict is a cache
        # (zxnu_emulator_ops._image_busy_reason), and an emulator that went
        # away on its own - killed from outside, or never started by this
        # app - leaves it stale, so the tab stayed grey until the next load
        # or launch. A tab that is not blocked never calls it.
        self._on_hover_blocked = on_hover_blocked
        if self._blocked:
            self.setCursor(Qt.ForbiddenCursor)
        if tooltip:
            self.setToolTip(tooltip)

    def enterEvent(self, event):
        """Hover on a greyed tab: hand the re-check to the host, DEFERRED.

        A zero-timer rather than a direct call: when the verdict has
        changed the host re-gates every surface, which rebuilds this very
        strip - and deleting the tab from inside its own event delivery
        is not something Qt forgives. The callback belongs to the pane,
        not to this tab, so it is safe to fire after the tab is gone.
        """
        super().enterEvent(event)
        if self._blocked and self._on_hover_blocked is not None:
            QTimer.singleShot(0, self._on_hover_blocked)


def emulator_color_menu(parent, label, current, on_picked, global_pos,
                        image_choices=None, on_image_picked=None):
    """THE right-click menu for an emulator surface.

    One function so the three surfaces that wear an emulator's colour —
    the SD Card tab's strip, the Remote Explorer's strip and the SD Card
    tab's Launch buttons — offer the same actions and write the same
    value. *current* is a QColor or None; *on_picked* takes "#rrggbb" (or
    "" to reset) and is responsible for persisting and repainting.

    *image_choices* / *on_image_picked* add the disk-image section on top
    (9.6.2). ``image_choices`` is ``[(path, is_current), ...]`` — the
    remembered images that are writable RIGHT NOW, already probed by the
    caller — and picking one loads it. That is the way out of a greyed-out
    launch: the button is dead precisely because its image is held by
    another emulator, and this is where the user learns which of their
    images are not. The section is omitted entirely when no handler is
    given, so a caller that only wants the colour editor is unaffected.

    menu.exec() RETURNS the chosen action rather than firing a triggered
    handler, so the colour dialog opens after the menu's input grab has
    already been released — the rule the NextSync explorer menu learned
    the hard way (a QMessageBox opened from inside menu.exec() fights it
    and can hang the UI). The image pick obeys it for the same reason:
    loading an image can raise the missing-hdfmonkey prompt.
    """
    menu = QMenu(parent)
    image_actions = {}
    if on_image_picked is not None:
        choices = list(image_choices or ())
        for path, is_current in choices:
            act = menu.addAction(ui_tr_now(
                "Select emulator image file: {path}").format(
                    path=_elide_image_path(path)))
            # A check mark on the one already loaded: the list is most
            # useful when it says which image you are on as well as which
            # you could move to.
            act.setCheckable(True)
            act.setChecked(bool(is_current))
            image_actions[act] = path
        if not choices:
            # Right-clicking a greyed-out button and finding only a colour
            # picker is a dead end; say why there is nothing to offer.
            act_none = menu.addAction(
                ui_tr_now("No writable disk image available."))
            act_none.setEnabled(False)
        menu.addSeparator()
    act_set = menu.addAction(
        ui_tr_now("Set the {emulator} color…").format(emulator=label))
    act_reset = menu.addAction(
        ui_tr_now("Reset the {emulator} color").format(emulator=label))
    act_reset.setEnabled(current is not None)
    chosen = menu.exec(global_pos)
    if chosen in image_actions:
        on_image_picked(image_actions[chosen])
    elif chosen is act_set:
        # Same 3-arg house form as the Settings colour rows and the
        # machine-colour picker: the platform's native dialog, English
        # title (the app deliberately leaves the colour dialog alone).
        picked = QColorDialog.getColor(
            current if current is not None else QColor("#3cd8e8"),
            parent, f"Choose color - {label}")
        if picked.isValid():
            on_picked(qcolor_to_hex(picked))
    elif chosen is act_reset:
        on_picked("")


def _elide_image_path(path, limit=58):
    """A disk-image path short enough for a context-menu row.

    Trimmed from the LEFT: the file name is the part that identifies the
    image, and several of a user's images can share a parent folder. Short
    paths are returned untouched.
    """
    text = str(path or "")
    return text if len(text) <= limit else "…" + text[-(limit - 1):]


class MachineIdentityDialog(QDialog):
    """The "Name this Next" editor: friendly name AND machine colour.

    Was a bare QInputDialog.getText until 9.5.27. A name tells two Nexts
    apart once you READ the combo; a colour tells them apart at a glance,
    on the combo and on the session tabs at the same time - which is the
    whole job of the strip. Both are keyed by ADDRESS and persisted by
    the host, so they survive whatever session id the machine is dealt
    next.

    The colour is optional and stays optional: no colour means the tab
    and the combo keep the palette/chrome look they always had, so
    nobody who never opens this dialog sees a change.
    """

    def __init__(self, addr, name="", color=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(ui_tr_now("Name this Next"))
        self._color = color if (color is not None and color.isValid()) else None

        box = QVBoxLayout(self)
        box.addWidget(QLabel(
            ui_tr_now("Friendly name for {addr} (empty removes it):").format(
                addr=addr), self))
        self.name_edit = QLineEdit(str(name or ""), self)
        self.name_edit.selectAll()
        box.addWidget(self.name_edit)

        row = QHBoxLayout()
        row.addWidget(QLabel(ui_tr_now("Color:"), self))
        self.color_btn = QPushButton(self)
        self.color_btn.setFixedSize(80, 22)
        self.color_btn.setToolTip(ui_tr_now(
            "Pick a color for this Next. It tints the machine list and "
            "this machine's tab in the session strip."))
        self.color_btn.clicked.connect(self._pick_color)
        row.addWidget(self.color_btn)
        self.color_clear = QPushButton("✕", self)
        self.color_clear.setFixedSize(22, 22)
        self.color_clear.setToolTip(ui_tr_now("Clear the color"))
        self.color_clear.clicked.connect(self._clear_color)
        row.addWidget(self.color_clear)
        row.addStretch(1)
        box.addLayout(row)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, parent=self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)
        self._paint_swatch()

    def _paint_swatch(self):
        """The swatch shows the colour, or a dashed outline for "none" -
        an empty solid button would read as black on a dark theme."""
        if self._color is None:
            self.color_btn.setStyleSheet(
                "QPushButton { background: transparent;"
                " border: 1px dashed #888; border-radius: 3px; }")
        else:
            self.color_btn.setStyleSheet(
                f"QPushButton {{ background-color: {qcolor_to_hex(self._color)};"
                " border: 1px solid #888; border-radius: 3px; }")
        self.color_clear.setEnabled(self._color is not None)

    def _pick_color(self):
        # Same 3-arg house form as the Settings colour rows: the platform's
        # native picker where there is one, and an English title (the app
        # deliberately leaves the colour dialog untranslated).
        chosen = QColorDialog.getColor(
            self._color if self._color is not None else QColor("#3cd8e8"),
            self, f"Choose color - {self.windowTitle()}")
        if chosen.isValid():
            self._color = chosen
            self._paint_swatch()

    def _clear_color(self):
        self._color = None
        self._paint_swatch()

    def result_values(self):
        """(name, colour-or-None) as edited. The caller decides what an
        empty name or a missing colour means - this dialog only reports."""
        return self.name_edit.text(), self._color


class IdleStarfieldOverlay(QWidget):
    """The idle-details panel shown over the empty Next pane while
    disconnected: a soft 8-bit starfield (chunky parallax pixel stars plus
    the occasional comet) painted behind the host/IP guidance text.

    Replaces the transparent QLabel the pane used before, whose text sat
    directly over the disabled Next tree and collided with its header row
    and footer buttons — this widget paints its own deep-space backdrop, so
    nothing bleeds through. It keeps the tiny API the pane drives
    (text()/setText(), set_label_stylesheet) and stays mouse-transparent
    like the label it replaces. Stars are plain bright dots ON PURPOSE —
    never the Sinclair rainbow stripes (trade-dress rule; see the sprite
    conventions in zxnu_wizard.py).
    """

    _TICK_MS = 40                     # 25 fps — a soft drift, cheap to paint
    _BACKDROP = (6, 9, 26, 238)       # deep-space blue-black, near opaque
    # Bright 8-bit dot palette, weighted towards white so the field reads as
    # stars with just a sprinkle of colour.
    _STAR_COLORS = (
        (245, 245, 245), (245, 245, 245), (245, 245, 245),
        (140, 224, 255), (255, 224, 140), (170, 170, 255), (255, 140, 224),
    )

    def __init__(self, parent=None):
        super().__init__(parent)
        # Purely informational, like the label it replaces: never intercept
        # the pane's mouse events.
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._label = QLabel(self)
        self._label.setAlignment(Qt.AlignCenter)
        self._label.setWordWrap(True)
        self._label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.addWidget(self._label)
        self._stars = []          # dicts: x/y px, size, speed, colour, twinkle
        self._comets = []         # dicts: x/y, vx/vy, trail [(x, y), ...]
        self._frame = 0
        self._next_comet_at = self._comet_delay()
        self._timer = QTimer(self)
        self._timer.setInterval(self._TICK_MS)
        self._timer.timeout.connect(self._tick)

    # ---- the tiny API the pane drives (QLabel-compatible) ----------------

    def text(self):
        return self._label.text()

    def setText(self, text):
        self._label.setText(text)

    def set_label_stylesheet(self, css):
        self._label.setStyleSheet(css)

    # ---- animation lifecycle: only tick while actually on screen ---------

    def showEvent(self, event):
        super().showEvent(event)
        self._timer.start()

    def hideEvent(self, event):
        # The NextSync tab going to the back hides this child too — stop
        # burning frames until it comes forward again.
        super().hideEvent(event)
        self._timer.stop()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_star_count()

    # ---- the field --------------------------------------------------------

    def _comet_delay(self):
        return random.randint(160, 400)           # ~6-16 s between comets

    def _make_star(self, anywhere):
        w = max(1, self.width())
        size = random.choice((1, 1, 1, 2, 2, 3))  # mostly tiny: depth illusion
        return {
            "x": float(random.randrange(w) if anywhere
                       else w + random.randint(0, 24)),
            "y": float(random.randrange(max(1, self.height()))),
            "size": size,
            # Bigger (nearer) stars drift faster: cheap parallax.
            "speed": (0.10 + 0.16 * size) * random.uniform(0.75, 1.3),
            "color": random.choice(self._STAR_COLORS),
            "phase": random.uniform(0.0, 2 * math.pi),
            "rate": random.uniform(0.03, 0.10),   # twinkle speed, rad/frame
        }

    def _sync_star_count(self):
        """Keep the star density proportional to the pane area (resize adds
        or culls stars instead of reseeding, so nothing visibly jumps)."""
        if self.width() <= 0 or self.height() <= 0:
            return
        want = max(24, min(140, (self.width() * self.height()) // 4200))
        while len(self._stars) < want:
            self._stars.append(self._make_star(anywhere=True))
        del self._stars[want:]

    def _spawn_comet(self):
        h = max(2, self.height())
        return {
            "x": float(self.width() + 8),
            "y": float(random.randint(h // 12, h // 2)),
            "vx": -random.uniform(3.0, 5.0),
            "vy": random.uniform(0.6, 1.6),
            "trail": [],
        }

    def _tick(self):
        self._frame += 1
        w, h = self.width(), self.height()
        for s in self._stars:
            s["x"] -= s["speed"]
            if s["x"] < -3:           # wrapped: re-enter on the right edge
                s["x"] = w + random.randint(0, 24)
                s["y"] = float(random.randrange(max(1, h)))
        if self._frame >= self._next_comet_at and len(self._comets) < 2:
            self._comets.append(self._spawn_comet())
            self._next_comet_at = self._frame + self._comet_delay()
        for c in self._comets:
            c["trail"].insert(0, (c["x"], c["y"]))
            del c["trail"][14:]
            c["x"] += c["vx"]
            c["y"] += c["vy"]
        self._comets = [c for c in self._comets
                        if c["x"] > -40 and c["y"] < h + 40]
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        # Chunky pixels on purpose: no antialiasing anywhere.
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(*self._BACKDROP))
        p.drawRoundedRect(self.rect(), 8, 8)
        for s in self._stars:
            r, g, b = s["color"]
            # Soft twinkle: each star breathes on its own phase and rate.
            base = 120 + 36 * s["size"]
            a = int(base * (0.6 + 0.4 * math.sin(s["phase"]
                                                 + s["rate"] * self._frame)))
            p.fillRect(int(s["x"]), int(s["y"]), s["size"], s["size"],
                       QColor(r, g, b, max(0, min(255, a))))
        for c in self._comets:
            # Tail first (newest chunk brightest), then the head over it.
            n = len(c["trail"])
            for i, (tx, ty) in enumerate(c["trail"]):
                fade = 1.0 - (i + 1) / (n + 1)
                sz = 2 if i < 5 else 1
                p.fillRect(int(tx), int(ty), sz, sz,
                           QColor(150, 220, 255, int(200 * fade)))
            p.fillRect(int(c["x"]) - 1, int(c["y"]) - 1, 3, 3,
                       QColor(255, 255, 255, 235))
        p.end()


class _Sync5ResolveSignals(QObject):
    """Marshals a sync5_update_source result back to the UI thread — the
    same Signal/Slot idiom as zxnu_workers' signal classes. The payload is
    one tuple, (sid, old_version, path, version, reason), so the slot gets
    the click's context back alongside the resolver's answer."""
    resolved = Signal(object)


class _Sync5ResolveTask(QRunnable):
    """Runs the host's sync5_update_source hook OFF the UI thread.

    The resolver can make TWO sequential network requests (the release-tag
    API, then the asset download) whose timeouts apply per SOCKET
    OPERATION, not per request — a synchronous call from the menu action
    froze the whole app for however long a slow server dripped. Follows
    the app-wide threading pattern: QRunnable on the global QThreadPool,
    the result emitted through _Sync5ResolveSignals, which Qt delivers
    queued on the UI thread (where the confirm dialog and the enqueue
    belong — see _on_sync5_resolved)."""

    def __init__(self, source, sid, old_version, signals):
        super().__init__()
        self._source = source
        self._sid = sid
        self._old_version = old_version
        self.signals = signals

    def run(self):
        try:
            path, version, reason = self._source()
        except Exception:                       # noqa: BLE001
            logging.exception("Remote explorer: sync5 resolve failed")
            path, version, reason = None, None, "internal error (see the log)"
        # The signals object is the RemoteExplorerWidget's (its
        # _sync5_resolve_signals). Quit the app while a resolve is still in
        # flight and the widget - the QObject with it - is destroyed before
        # this thread gets here, so the emit raises "Signal source has been
        # deleted", which PySide prints as an unhandled error out of
        # QRunnable::run. Nobody is left to tell: swallow it. A live owner
        # is notified exactly as before. Same shutdown race, same answer as
        # HdfTaskWorker._emit in zxnu_workers (9.7.2).
        try:
            self.signals.resolved.emit(
                (self._sid, self._old_version, path, version, reason or ""))
        except RuntimeError:
            pass


def _parse_splitter_sizes(value):
    """``"left,right"`` (px, as the cfg stores it) or a 2-sequence -> a
    ``[left, right]`` list QSplitter.setSizes accepts, or None when absent or
    malformed (a bad value must never keep the pane from opening).

    BOUNDED, not merely positive - the 9.7.21 rule the mini-log splitter
    beside this one already carries, and this restore was the one place
    left without it. A pane size past a few thousand pixels can only be
    corruption, and Qt answers a value over a C int with OverflowError
    (measured: 2**31 raises, 2**31-1 does not), which is an
    ArithmeticError that a TypeError/ValueError clause does not catch.

    THE BOUND IS THE GUARD, and it is the only one here: nothing in the
    try below can raise OverflowError - Python ints are arbitrary
    precision, so int() of a huge decimal string simply succeeds - so
    listing it in this clause would be dead code that reads like
    protection. That was the first cut, copied from the twin in
    zxnu_nextsync_pane where the clause genuinely wraps setSizes; the
    comment travelled across a seam the try did not. The real Qt call is
    guarded at its own site instead (see the setSizes below).
    """
    try:
        parts = value.split(",") if isinstance(value, str) else list(value or ())
        left, right = (int(str(v).strip()) for v in parts[:2])
        return ([left, right]
                if 0 < left < SPLITTER_MAX_PANE_PX
                and 0 < right < SPLITTER_MAX_PANE_PX else None)
    except (TypeError, ValueError):
        return None


def _local_move_manifest(path):
    """What a move of local *path* to the Next sends, noted when it is
    queued: ``{"files": [(path, size, mtime_ns)], "dirs": [deepest first]}``
    - the same walk as _enqueue_dir_upload's. None when *path* cannot be
    read (the caller then removes nothing but the path itself, as before)."""
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            top = os.path.normpath(path)
            files, dirs = [], []
            for root, _dirs, names in os.walk(top):
                dirs.append(root)
                for name in names:
                    fpath = os.path.join(root, name)
                    st = os.stat(fpath)
                    files.append((fpath, st.st_size, st.st_mtime_ns))
            dirs.sort(key=len, reverse=True)
            return {"files": files, "dirs": dirs}
        st = os.stat(path)
        return {"files": [(path, st.st_size, st.st_mtime_ns)], "dirs": []}
    except OSError:
        return None


class RemoteOpPanel(QFrame):
    """The progress of ONE Next's running operation, embedded at the bottom
    of the Next pane: the non-modal twin of zxnu_workers.HdfProgressDialog.

    The dialog it replaces was modal, so nothing else could be done while a
    transfer ran - in particular not switching to another seated Next to
    start a second one. This panel blocks nothing: it belongs to the
    operation of the session on show, appears with it and goes with it, and
    the widget re-renders it (reset + the stored status) whenever another
    session's operation takes its place.

    It keeps the dialog's surface on purpose - the same attribute names,
    the same methods, the same Escape rule (Escape ASKS, in the Cancel
    button's place, and never closes anything) - so every caller and every
    test written against the dialog reads the same against the panel.
    """

    cancel_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._esc_asks = True
        self._cancellable = True
        self._cancelled = False
        self.setFrameShape(QFrame.Shape.StyledPanel)
        # Escape and the Y / N answers arrive as key presses, so the panel
        # must be able to hold the focus.
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        # Never taller than it needs: it appears under the tree and must
        # not push the path and navigation rows around.
        self.setSizePolicy(QSizePolicy.Policy.Preferred,
                           QSizePolicy.Policy.Maximum)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(3)

        # Spinner + the operation's title (bold) + the status, on one row.
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        self._spinner_label = QLabel("", self)
        self._spinner_label.setFixedWidth(18)
        top.addWidget(self._spinner_label)
        self._title_label = QLabel("", self)
        _bold = self._title_label.font()
        _bold.setBold(True)
        self._title_label.setFont(_bold)
        # A QLabel's minimum size IS its text width (the 9.7.2 trap of
        # next_path_label): an explicit minimum lets the title clip instead
        # of setting the Next pane's floor, and the two status labels take
        # whatever the row has left.
        self._title_label.setMinimumWidth(1)
        top.addWidget(self._title_label)
        self._action_label = QLabel("", self)
        self._action_label.setSizePolicy(QSizePolicy.Policy.Ignored,
                                         QSizePolicy.Policy.Preferred)
        top.addWidget(self._action_label, 1)
        layout.addLayout(top)

        # Current file name (smaller).
        self._file_label = QLabel("", self)
        self._file_label.setSizePolicy(QSizePolicy.Policy.Ignored,
                                       QSizePolicy.Policy.Preferred)
        _font = self._file_label.font()
        _ps = _font.pointSize()
        if _ps <= 0:
            _ps = 9
        _font.setPointSize(max(_ps - 1, 8))
        self._file_label.setFont(_font)
        layout.addWidget(self._file_label)

        # The file being moved: a second bar ABOVE the batch's own, hidden
        # until a caller drives it (set_file_progress).
        self._file_bar = QProgressBar(self)
        self._file_bar.setRange(0, 100)
        self._file_bar.setValue(0)
        self._file_bar.setTextVisible(True)
        self._file_bar.hide()
        layout.addWidget(self._file_bar)

        # The batch bar, with Cancel at its end.
        bar_row = QHBoxLayout()
        bar_row.setContentsMargins(0, 0, 0, 0)
        self._bar = QProgressBar(self)
        self._bar.setRange(0, 100)
        self._bar.setValue(0)
        self._bar.setTextVisible(True)
        bar_row.addWidget(self._bar, 1)
        self._cancel_btn = CompactButton("Cancel", self, floor=64)
        self._cancel_btn.clicked.connect(self._on_cancel_clicked)
        bar_row.addWidget(self._cancel_btn)
        layout.addLayout(bar_row)

        # The Escape question: hidden until asked, in the Cancel button's
        # place.
        self._ask_row = QWidget(self)
        ask_lay = QHBoxLayout(self._ask_row)
        ask_lay.setContentsMargins(0, 0, 0, 0)
        self._ask_label = QLabel("", self._ask_row)
        self._ask_label.setSizePolicy(QSizePolicy.Policy.Ignored,
                                      QSizePolicy.Policy.Preferred)
        ask_lay.addWidget(self._ask_label, 1)
        self._ask_yes = QPushButton("", self._ask_row)
        self._ask_no = QPushButton("", self._ask_row)
        for _b in (self._ask_yes, self._ask_no):
            _b.setMinimumWidth(56)
            ask_lay.addWidget(_b)
        self._ask_yes.clicked.connect(lambda: self._ask_answer(True))
        self._ask_no.clicked.connect(lambda: self._ask_answer(False))
        self._ask_row.hide()
        layout.addWidget(self._ask_row)

        self._spinner_frames = ["\u25f4", "\u25f7", "\u25f6", "\u25f5"]
        self._spinner_idx = 0
        # Runs only while the panel is on screen (showEvent / hideEvent).
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(120)
        self._anim_timer.timeout.connect(self._tick_spinner)
        self.hide()

    # ---- what the widget drives ----------------------------------------
    def reset(self, title, cancellable=True, esc_asks=None):
        """Back to a fresh state, for an operation: its title, bars at
        zero, no question, Cancel enabled - and shown only when the
        operation can be cancelled (a copy made ON the Next cannot)."""
        self._cancelled = False
        self._cancellable = bool(cancellable)
        self._esc_asks = (self._cancellable if esc_asks is None
                          else bool(esc_asks))
        self._title_label.setText(title or "")
        self._action_label.setText("")
        self._file_label.setText("")
        self._file_bar.hide()
        self._file_bar.setRange(0, 100)
        self._file_bar.setValue(0)
        self._file_bar.setFormat("%p%")
        self._bar.setRange(0, 100)
        self._bar.setValue(0)
        self._bar.setFormat("%p%")
        self._ask_row.hide()
        self._cancel_btn.setEnabled(self._cancellable)
        self._cancel_btn.setVisible(self._cancellable)

    def title(self):
        return self._title_label.text()

    def set_cancelled(self, note=None):
        """The "Cancel was pressed" look, for an operation that is already
        being cancelled when the panel is rendered for it (or that was
        cancelled without the button: BREAK on the Next)."""
        self._keep_focus()
        self._cancelled = True
        self._cancel_btn.setEnabled(False)
        self._ask_row.hide()
        self._cancel_btn.setVisible(self._cancellable)
        self._action_label.setText("Cancelling\u2026")
        self._file_label.setText("")
        if note:
            self.set_cancel_note(note)

    def isVisible(self):
        """Shown by its owner. The panel is embedded, so Qt's own answer
        also asks whether the WINDOW is on screen - which says nothing
        about the operation, and is never true for a widget the tests
        build without showing it."""
        return not self.isHidden()

    # ---- Escape asks ---------------------------------------------------
    def asking(self):
        """The Escape question is on screen."""
        return not self._ask_row.isHidden()

    def _ask_abort(self):
        if (self._cancelled or not self._cancellable
                or not self._cancel_btn.isEnabled()):
            return                     # nothing to ask
        self._ask_label.setText(ui_tr_now("Abort the operation in progress?"))
        self._ask_yes.setText(ui_tr_now("Yes"))
        self._ask_no.setText(ui_tr_now("No"))
        self._cancel_btn.hide()
        self._ask_row.show()
        self._ask_no.setFocus()        # Enter is the safe answer

    def _keep_focus(self):
        """Before one of the panel's own buttons is hidden or disabled
        while it holds the focus: take the focus onto the panel itself. Qt
        would otherwise hand it to the next widget in the tab order - the
        machine list, where an arrow key shows another Next - and Escape
        would stop reaching the panel."""
        held = QApplication.focusWidget()
        if held is not None and held is not self and self.isAncestorOf(held):
            self.setFocus(Qt.FocusReason.OtherFocusReason)

    def _ask_answer(self, yes):
        self._keep_focus()
        self._ask_row.hide()
        self._cancel_btn.setVisible(self._cancellable)
        if yes:
            self._on_cancel_clicked()

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            # Asks, never closes: the operation would carry on unseen.
            event.accept()
            if self.asking():
                self._ask_answer(False)
            elif self._esc_asks:
                self._ask_abort()
            return
        if self.asking() and key in (Qt.Key.Key_Y, Qt.Key.Key_N):
            event.accept()
            self._ask_answer(key == Qt.Key.Key_Y)
            return
        if self.asking() and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            # Enter answers with the button that holds the focus - No, when
            # it was not moved. (A QPushButton outside a dialog ignores
            # Enter, so the key arrives here.)
            event.accept()
            self._ask_answer(self._ask_yes.hasFocus())
            return
        super().keyPressEvent(event)

    def _on_cancel_clicked(self):
        if self._cancelled or not self._cancellable:
            return
        self._keep_focus()
        self._cancelled = True
        self._cancel_btn.setEnabled(False)
        self._action_label.setText("Cancelling\u2026")
        self._file_label.setText("")
        self.cancel_requested.emit()

    # ---- spinner -------------------------------------------------------
    def showEvent(self, event):
        super().showEvent(event)
        self._anim_timer.start()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._anim_timer.stop()

    def _tick_spinner(self):
        if not QWidget.isVisible(self):
            return
        self._spinner_idx = (self._spinner_idx + 1) % len(self._spinner_frames)
        self._spinner_label.setText(self._spinner_frames[self._spinner_idx])

    # ---- progress ------------------------------------------------------
    def set_progress(self, value):
        """value < 0 is the busy bar."""
        if value < 0:
            self._bar.setRange(0, 0)
        else:
            if self._bar.maximum() == 0:
                self._bar.setRange(0, 100)
            self._bar.setValue(int(value))

    def set_bar_text(self, text=None):
        """The text drawn on the main bar: a QProgressBar format ('%p%' is
        the percentage), or None for the plain percentage."""
        self._bar.setFormat(text or "%p%")

    def set_file_progress(self, value, text=None):
        """Drive the per-file bar: 0..100, -1 for the busy bar (the size is
        not known), or None to hide it. *text* is its format."""
        if value is None:
            self._file_bar.hide()
            return
        if value < 0:
            self._file_bar.setRange(0, 0)
        else:
            if self._file_bar.maximum() == 0:
                self._file_bar.setRange(0, 100)
            self._file_bar.setValue(int(value))
        self._file_bar.setFormat(text or "%p%")
        if self._file_bar.isHidden():
            self._file_bar.show()

    def file_progress(self):
        """(shown, value, busy) of the per-file bar - for the tests."""
        return (not self._file_bar.isHidden(), self._file_bar.value(),
                self._file_bar.maximum() == 0)

    def set_status(self, text):
        """Expects 'Action description\\nFilename or detail'. Muted once
        Cancel was pressed, like the dialog's."""
        if self._cancelled:
            return
        lines = str(text or "").split("\n", 1)
        # An action that only repeats the title beside it is left out (the
        # dialog's title sat in its window frame; here the two would read
        # "Uploading… Uploading…" on one row).
        self._action_label.setText(
            "" if lines[0] == self._title_label.text() else lines[0])
        self._file_label.setText(lines[1] if len(lines) > 1 else "")

    def set_cancel_note(self, text):
        """Post-cancel status line ('Explanation\\nDetail'): what
        'Cancelling…' is waiting for."""
        lines = str(text or "").split("\n", 1)
        self._action_label.setText(lines[0])
        self._file_label.setText(lines[1] if len(lines) > 1 else "")


# ---------------------------------------------------------------------------
#  One operation per Next (9.8.4)
# ---------------------------------------------------------------------------
# Everything that is one-operation-at-a-time state, per SEAT: name -> default
# (a callable default is a factory, called per bag). The widget exposes each
# name as a property reading the CURRENT bag (see _seat_bag_property), so
# ``self._op_active`` / ``self._precheck`` / ``self._cut_jobs`` mean "of the
# seat this code is running for": the driven one for a user action, the
# reporting one while a worker report is dispatched (on_seat_event).
_SEAT_BAG_FIELDS = {
    # A remote "operation" is a batch of commands the user shouldn't
    # interrupt (except via Cancel): transfers, mkdir/rename/delete, moves.
    # Plain directory listings (ls) are NOT operations.
    "_op_active": False,
    "_op_total": 0,            # commands queued so far for this op
    "_op_completed": 0,        # commands finished so far
    "_op_cancelled": False,
    "_op_determinate": True,   # False -> busy bar (totals may grow)
    "_op_title": "",
    # Failures ('F' replies / abandoned transfers) seen during the running
    # operation, toasted as one summary when it ends. ``_op_toast_mkdir``
    # lets a deliberate New Folder report a failed mkdir, while the many
    # mkdirs of a recursive upload stay quiet (a failed one there just
    # means "exists").
    "_op_failures": list,
    "_op_toast_mkdir": False,
    "_op_on_done": None,
    "_op_quiet_failures": False,
    "_op_quiet_ui": False,
    # Heartbeat-driven progress (rcpy): the Next pushes a named 'D' block
    # as each file copy starts and an empty one per 64 KB inside big files.
    "_op_bytes_total": 0,      # precheck total bytes (0 = untracked)
    "_op_files_total": 0,      # precheck total files (0 = untracked)
    "_op_bytes_est": 0,        # 64 KB per empty keepalive seen
    "_op_files_seen": 0,       # named 'D' blocks seen
    "_op_last_name": "",       # last item name the Next reported
    "_op_file": None,          # (name, done, total) of the file moving
    "_op_file_name": None,
    "_op_cancel_mark": 0,      # _op_completed when the cancel grace began
    # Free-space precheck state for a Next->Next paste (rfsize each source
    # + a fresh free-space read of the destination drive BEFORE the rcpy is
    # allowed to start). None when no precheck is pending.
    "_precheck": None,
    # In-flight cut/move jobs, oldest first. Each is a dict:
    #   {token, src_kind, src_path, is_dir, local_copy, ok}
    # The source is deleted only once its marker confirms a clean transfer.
    "_cut_jobs": list,
    # The download leg of a paste whose source is ANOTHER seated Next
    # (9.7.61, see _xnext_begin). None when no such leg is running.
    "_xnext": None,
    # ---- one operation per Next -----------------------------------------
    "_op_sid": None,           # the bag key the operation was started under
    "_op_detachable": False,   # it may carry on while another Next is shown
    "_op_detached": False,     # ...and it does: its work is on its own queue
    "_op_cancellable": True,   # False: no Cancel (a copy made ON the Next)
    "_op_status": "",          # last status text shown, to render it again
    "_op_note": None,          # the cancel note, or None
    "_op_panel_armed": False,  # the panel has been shown for this operation
    "_op_t0": 0.0,             # time.monotonic() at its start
    "_op_interrupted": False,  # ended because its Next left / server stopped
    "_op_seq": 0,              # counts this seat's operations (stale timers)
    # What the pane showed of this Next when it was left with its operation
    # still running (folder, listing, drives, free space): put back when
    # the pane comes back to it mid-operation - nothing can be listed then.
    "_view": None,
}


class _SeatBag:
    """One seat's operation state (see _SEAT_BAG_FIELDS)."""

    __slots__ = tuple(_SEAT_BAG_FIELDS)

    def __init__(self):
        for _name, _default in _SEAT_BAG_FIELDS.items():
            setattr(self, _name, _default() if callable(_default) else _default)


def _seat_bag_property(name):
    """``self.<name>`` on the widget = that field of the CURRENT seat bag."""
    def _get(self):
        return getattr(self._cur_bag(), name)

    def _set(self, value):
        setattr(self._cur_bag(), name, value)
    return property(_get, _set)


# "No seat context": user actions, and everything else that is not the
# dispatch of one seat's report, act on the DRIVEN seat. A sentinel, because
# None is a seat key of its own (the bag of a widget no roster reached yet).
_NO_SEAT = object()

# Reports that describe the VIEW (what the pane shows), not an operation:
# from a seat that is not the driven one they are dropped - a late answer
# from the Next the pane just left must not be adopted by the pane now on
# show.
# (invalid_drive is not one of them: it explains a failure of that seat's
# own command, and its slot leaves the pane alone for a seat off show.)
_SEAT_VIEW_EVENTS = frozenset({"listing", "ls_failed", "drives", "free_space",
                               "ident"})


class RemoteExplorerWidget(QWidget):
    """Dual-pane local <-> Next file manager.

    enqueue(cmd_tuple) is the single channel to the listen worker; the host wires
    the worker's signals to on_connected/on_disconnected/on_listing/on_got/
    on_put_done/on_op_done.  `log` is an optional callable(str) for status lines.
    `on_sync_root_changed` is an optional callable(str) fired whenever the local
    "sync root" folder changes - it follows the folder the local pane shows - so
    the host can persist it and enable the 'Start NextSync server' button.
    """

    def __init__(self, enqueue, local_start_dir=None, log=None, parent=None,
                 drain=None, on_sync_root_changed=None, remote_start_dir=None,
                 on_remote_cwd_changed=None, local_sort=None, next_sort=None,
                 on_sort_changed=None, on_toast=None, extra_drives=None,
                 on_extra_drives_changed=None, emulator_entries=None,
                 remote_cwd_for=None, machine_name_for=None,
                 on_machine_name_changed=None, machine_color_for=None,
                 on_machine_color_changed=None, enqueue_to=None,
                 emulator_launchers=None, emulator_color_for=None,
                 emulator_images=None, on_emulator_image_picked=None,
                 on_emulator_color_changed=None, local_drives=None,
                 sync5_update_source=None, zxnr_update_source=None,
                 zxnr_update_path=None, on_zxnr_update_path_changed=None,
                 zxnr_choose_package=None,
                 qlnr_update_source=None, qlnr_update_path=None,
                 on_qlnr_update_path_changed=None,
                 splitter_sizes=None, on_splitter_moved=None,
                 on_emulator_recheck=None, update_prompt_enabled=None,
                 on_update_prompt=None,
                 local_history=None, on_local_history_changed=None,
                 drop_silent=None, image_write_blocker=None,
                 local_browse_dir=None, on_local_dir_changed=None,
                 cancel_transfer=None, seat_updating=None,
                 detach=None, drain_to=None, cancel_transfer_for=None):
        super().__init__(parent)
        # ONE OPERATION PER NEXT (9.8.4). The operation state lives in
        # a bag per seat (_SeatBag, keyed by sid; None until a roster names
        # one) and every ``self._op_*`` / ``_precheck`` / ``_cut_jobs`` /
        # ``_xnext`` name is a property reading the CURRENT bag: the driven
        # seat's, or - while one seat's report is being dispatched, or one
        # of its timers runs - that seat's (_in_seat). These three must
        # exist before anything below touches such a name.
        self._seat_bags = {}
        self._seat_ctx = _NO_SEAT
        self._peer_active = None     # the driven sid (see on_peers)
        # The bag whose operation the embedded panel is rendering, or None.
        self._panel_bag = None
        # The widget the block took the keyboard focus off (it gets it back
        # when the block lifts): see _apply_next_enabled.
        self._block_focus_back = None
        # Whether the Next pane's working widgets are blocked by the
        # operation of the seat on show (op_blocked).
        self._block_on = False
        self._drive_combo_on = False   # the drive combo's own rule says "enabled"
        self._gone_labels = {}         # sid -> label, for seats that just left
        self._session_tab_by_sid = {}
        # host closure: detach(sid, to_sid) -> int | None. "Carry on with
        # seat *sid*'s queued work on its OWN queue" - the worker moves what
        # the pane queued for it off the shared queue - "and, when *to_sid*
        # is given, hand the baton to that seat". The number of commands
        # moved, or None when it could not (no server, a seat that left).
        # Absent: a switch of Next mid-operation is refused, as before.
        self._detach_raw = detach
        # host closure: drain_to(sid) -> int. Cancel's drain for an
        # operation whose work is on its seat's own queue.
        self._drain_to_raw = drain_to
        # host closure: cancel_transfer_for(sid) -> bool. Ends the put or
        # get in flight on THAT seat only; without it Cancel uses
        # cancel_transfer, which names no seat.
        self._cancel_transfer_for_raw = cancel_transfer_for
        # host closure: cancel_transfer() -> bool (9.7.73). Cancel calls it
        # after dropping what was queued: the worker's session then ends the
        # put or get in flight instead of serving it to its last byte (see
        # zxnu_workers.RE_PUT_ABORT_FRAME). Absent (None), Cancel waits for
        # the file in flight as it always did.
        self._cancel_transfer_raw = cancel_transfer
        self._enqueue_raw = enqueue          # host closure: put one command
        # host closure: enqueue_to(sid, cmd) -> bool, delivering ONE command
        # to a NAMED session's own queue instead of the shared one the baton
        # holder drains. The HTTP bridge has had this since ?session=N; the
        # session strip's right-click menu needs it for the same reason -
        # "disconnect THAT Next" must not mean "disconnect whichever Next
        # this pane happens to drive". Without the hook the menu simply
        # offers nothing for a benched machine.
        self._enqueue_to_raw = enqueue_to
        # host closure: drop_silent(sid) -> bool (9.7.45). Disconnect calls
        # it with the seat it aimed at, after the quit went out as always.
        # It only MARKS the seat: the worker's session decides on its OWN
        # 'Y' answer and silence, and drops nothing but a QLNextRemote seat
        # that has stopped polling (a QL core reset under a live ESP link
        # can never collect the quit) or, since 9.7.47, a silent ZX
        # Spectrum Next dialing from another machine (Settings → "Drop a
        # silent Next after 2 minutes"). The widget makes no ident judgement
        # of its own here - its caches can be stale across a re-seat.
        # Absent (None) means Disconnect does exactly what it always did.
        self._drop_silent_raw = drop_silent
        self._drain_raw = drain              # host closure: empty the queue, -> count
        self._log = log or (lambda s: None)
        # host closure: path -> [EmulatorAutostart] for the emulators that are
        # installed and can boot that file, so both panes can offer the same
        # "Start <emulator> with <file>" entries as the SD Card tab. The widget
        # deliberately does not know which emulators exist; without the hook it
        # simply offers nothing.
        self._emulator_entries = emulator_entries or (lambda path: [])
        # host closure: path -> "" or why that file must not be WRITTEN now
        # (a disk image an emulator the app started still holds - 9.7.51).
        # The local pane's Unzip asks it per member before truncating one.
        self._image_write_blocker = image_write_blocker or (lambda path: "")
        # host closure: () -> [(name, launch_callable)] for the emulators
        # that are INSTALLED right now, newest detection wins. Drives the
        # left-hand emulator strip. The widget deliberately knows nothing
        # about which emulators exist or how one is started - same seam as
        # _emulator_entries above; without the hook the strip never shows.
        self._emulator_launchers = emulator_launchers or (lambda: [])
        # host closure: name -> None, "re-probe THAT emulator's image and
        # re-gate if it changed" (9.7.2). Fired by a hover on a greyed
        # strip tab; the host rebuilds the strip itself when anything
        # changed. Same seam as the hooks around it - absent means a hover
        # does nothing.
        self._on_emulator_recheck = on_emulator_recheck
        # The connect-time update offer (9.7.2): ``on_update_prompt(body,
        # accept)`` shows the toast (the host owns toasts), *accept* being
        # the zero-argument callable that starts the update; ``update_
        # prompt_enabled()`` is read at ident time so the Settings toggle
        # applies to the next connection without a restart. Hooks, not a
        # host reference, like every channel into this widget.
        self._on_update_prompt = on_update_prompt
        self._update_prompt_enabled = update_prompt_enabled
        self._update_prompted = set()   # (sid, kind, old): once per session+version
        self._update_prompt_retry = False   # a modal deferred the offer; one retry chain
        # 9.7.89: WHICH offers that chain owes - None is the driven Next's,
        # a sid a seated Next's that is not driven.
        self._update_prompt_wait = set()
        # 9.7.89: the seats asked for their own 'Y' answer on their own
        # queue (on_peers -> ("seat_version",) -> on_seat_ident), so a Next
        # that is seated but not driven is offered its update too - the
        # driven one's query rides the shared queue, which a baton holder
        # running an update does not serve.
        self._ident_asked = set()
        # host closure (sid) -> bool: an update is running on that seat, or
        # queued for it (the worker's control['updating']). A second one
        # could only wait behind the first and die with the session its
        # swap ends, so it is refused before any dialog. Absent = never.
        self._seat_updating = seat_updating
        # The writable-image picks its strip tabs offer on right-click, and
        # what to do with one. Hooks rather than a host reference, matching
        # every other channel into this widget; absent means the menu keeps
        # to the colour editor it has always had.
        self._emulator_images = emulator_images
        self._on_emulator_image_picked = on_emulator_image_picked
        # host closure: () -> (path, version, "") or (None, None, reason) —
        # the CURRENT .sync5 dotN build as a local file (zxnu_emulator_ops'
        # _resolve_sync5_update_binary; may hit the network — up to two
        # sequential requests with per-socket-operation timeouts — so it
        # runs on a WORKER thread, and on CLICK only, never while a menu
        # merely opens). Drives the session tabs' "Update .sync5" action;
        # absent means the menu keeps to the entries it has always had.
        self._sync5_update_source = sync5_update_source
        # One resolve at a time: a click starts the worker-thread resolve
        # (_update_dot_on_session) and this guard swallows further clicks
        # until the result lands. The signals object is parked here so the
        # queued connection cannot be garbage-collected mid-flight.
        self._sync5_resolving = False
        self._sync5_resolve_signals = None
        # host closure: (flavor) -> (path, version, "") or (None, None,
        # reason) — the newest installed ZX Next Remote .nex for a
        # "httpbridge"/"n2n"/"zxnt" ident (zxnu_emulator_ops'
        # _resolve_zxnr_update_binary). LOCAL FILESYSTEM ONLY, so unlike
        # the dot's resolver it may run on the UI thread — but its answer
        # is still CACHED per flavor (_zxnr_resolve): the top-bar label
        # re-renders on every free-space report, and even a disk probe has
        # no place in a repaint path. Absent means the session tabs and
        # the top bar keep to the dot-only affordances.
        self._zxnr_update_source = zxnr_update_source
        self._zxnr_resolve_cache = {}        # flavor -> (path, ver, reason)
        # Last-used full Next-side path of the swapped .nex, persisted by
        # the host (SETTING_ZXNR_UPDATE_PATH) so the confirm dialog opens
        # on what worked last time; empty => "c:/<flavor file name>".
        self._zxnr_update_path = str(zxnr_update_path or "").strip()
        self._on_zxnr_update_path_changed = (on_zxnr_update_path_changed
                                             or (lambda p: None))
        # host closure choose(flavor, running_version) -> (folder, version):
        # the ZX Next Remote BUILD PICKER (9.7.11). Every version installed on
        # this PC is offered, an older one included — a bad build is rolled
        # back over the wire the same way it was pushed. It lives on the host
        # because it raises a QInputDialog and this widget must stay dialog-
        # light enough for the offscreen suite; absent (or answering None) it
        # falls back to the newest complete install, which is what this macro
        # did before the picker existed.
        self._zxnr_choose_package = zxnr_choose_package
        # host closure: (flavor) -> (path, version, "") or (None, None,
        # reason): the newest installed QLNextRemote package's qemulator/
        # job for that QL flavor - qlnextremote_exe for a "qlnextremote"
        # seat, qlnexttransfer_exe for a "qlnt" one (9.7.50, QL Next
        # Transfer; zxnu_emulator_ops' _resolve_qlnr_update_binary). NO
        # default flavor: a call left unchanged must fail (TypeError,
        # caught below as "internal error"), never quietly resolve the
        # qlnextremote job for a QL Next Transfer machine. Disk-only like
        # the ZXNR resolver, cached the same way: a dict keyed by flavor,
        # cleared in place on every ident (and by zxnu_emulator_ops when a
        # package lands) - never rebound to None, which .clear() would
        # then trip over. Absent means a QL seat gets no update affordance
        # at all - the dot and ZXNR paths are untouched.
        self._qlnr_update_source = qlnr_update_source
        self._qlnr_resolve_cache = {}        # flavor -> (path, ver, reason)
        # Last-used full QL-side path of the swapped job, persisted by the
        # host (SETTING_QLNR_UPDATE_PATH); empty => "W:/HOME/<the seat's
        # job>". ONE global string for both QL jobs, like the ZXNR one: the
        # name guard in _update_qlnr_on_session keeps it only for its own
        # job, so a QL Next Transfer update replaces a custom QLNextRemote
        # path (and the next QLNextRemote update falls back to HOME).
        self._qlnr_update_path = str(qlnr_update_path or "").strip()
        self._on_qlnr_update_path_changed = (on_qlnr_update_path_changed
                                             or (lambda p: None))
        self._on_sync_root_changed = on_sync_root_changed or (lambda p: None)
        # The sync-root box's remembered folders (9.7.22). Passed in and
        # reported back rather than read from the cfg here, like the
        # splitter sizes above: this widget is built lazily, long after
        # load_configuration_file has run.
        self._on_local_history_changed = (
            on_local_history_changed or (lambda _raw: None))
        # The folder the local pane is BROWSING (9.7.62), handed in
        # (local_browse_dir) and reported back (on_local_dir_changed) the
        # same way. It dates from when browsing left the sync root alone:
        # every restart then put the pane back on the sync root - reported
        # by a user who had browsed elsewhere and found the previous folder
        # on the next launch. The sync root follows the pane now, so the
        # two are the same folder at every close and this one is only the
        # fallback the build opens on when the saved sync root is gone. The
        # hook fires on every CHANGE of the browsed folder once the startup
        # restore is over, never during it: a build must rewrite nothing
        # (the rule the history list above was built under).
        self._on_local_dir_changed = (on_local_dir_changed
                                      or (lambda _p: None))
        self._local_dir_reported = None      # last folder handed to the hook
        self._local_dir_restoring = True     # until the startup restore ends
        # Surface Next-side failures ('F' replies / abandoned transfers) to the
        # user: on_toast(title, message, variant) pops a host toast.
        self._on_toast = on_toast or (lambda title, msg, variant="red": None)
        # Persist/restore the Next-side folder across (re)connections: on connect
        # we jump back to the last folder browsed, and every listing reports the
        # new folder to the host so it can save it (see on_connected/on_listing).
        # Since 9.5.14 both directions are PER-MACHINE: the report carries the
        # active peer's address, and remote_cwd_for(addr) answers with that
        # machine's remembered folder (the generic remote_start_dir stays as
        # the fallback for a machine never seen before).
        self._on_remote_cwd_changed = (on_remote_cwd_changed or
                                       (lambda p, a=None: None))
        self._remote_cwd_for = remote_cwd_for
        # Friendly machine names (9.5.18): machine_name_for(addr) answers
        # the saved name for an ADDRESS (None/"" = none) and the ✎ button
        # reports edits through on_machine_name_changed(addr, name) — the
        # host persists the map, so a machine that reconnects (whatever
        # session id the new worker deals it) greets by name in the combo:
        # "10.0.0.185 #1 - N-Go". Keyed by address on purpose: session ids
        # restart at 1 with every worker and would forget the name.
        self._machine_name_for = machine_name_for or (lambda a: None)
        self._on_machine_name_changed = (on_machine_name_changed or
                                         (lambda a, n: None))
        # Per-machine COLOUR (9.5.27), the exact twin of the name pair above
        # and keyed by the same ADDRESS: machine_color_for(addr) answers a
        # "#rrggbb" string (None/"" = untinted) and edits are reported through
        # on_machine_color_changed(addr, hex) for the host to persist. Kept as
        # a separate map from the names on purpose - the existing cfg entries
        # are plain strings, and widening them would break every cfg already
        # in the field.
        self._machine_color_for = machine_color_for or (lambda a: None)
        self._on_machine_color_changed = (on_machine_color_changed or
                                          (lambda a, c: None))
        # Per-EMULATOR colour (9.6.0): the same shape again, keyed by the
        # emulator instead of the machine. The colour a user picks here is
        # deliberately the SAME one the SD Card tab's strip and its Launch
        # buttons wear - the host owns one map for all three, so "CSpect
        # is green" is true everywhere in the app or nowhere.
        self._emulator_color_for = emulator_color_for or (lambda n: None)
        self._on_emulator_color_changed = (on_emulator_color_changed or
                                           (lambda n, c: None))
        self._remote_cwd_addr = None         # last addr a folder was reported for
        self._remote_start_dir = _norm_remote_dir(remote_start_dir)
        # Per-pane sort (column + direction), restored from the config and saved
        # via on_sort_changed(which, "<key>:<asc|desc>") whenever the user clicks
        # a column header. Defaults to Name ascending in both panes.
        self._on_sort_changed = on_sort_changed or (lambda which, value: None)
        self._local_sort = _parse_re_sort(local_sort)
        self._next_sort = _parse_re_sort(next_sort)
        self._restoring_sort = False         # guard: don't re-save while restoring
        self._next_entries = []              # last Next listing, for re-sorting
        self._cwd = "/"                      # current Next directory
        self._connected = False
        # Drives on the Next, from the dot's getdrives ('W') reply: the dot
        # reports {C, M, current} only - it can never PROBE other letters
        # (any file call on an unmounted drive crashes a dotN, learned on real
        # hardware). Empty until known (or when the dot predates v5.1, in
        # which case everything stays on the dot's current drive as before).
        self._drives = []
        self._default_drive = ""             # the dot's current drive letter
        self._drive_combo_guard = False      # ignore programmatic combo changes
        # A remembered folder on a drive other than C: (see on_connected):
        # never listed at connect, used when the user picks that drive.
        self._parked_dir = None
        # 9.7.69, a (re)connection's folder restore: the folder waiting for
        # the drives answer, the one being tried, and the drive letters the
        # Next refused ('F'+DRV) during this connection.
        self._resume_pending = None
        self._resume_try = None
        self._invalid_drives = set()
        # Free space per drive letter, from the dot's 'Z' reply (v5.2+):
        # letter -> free bytes (int), or None when the query failed / the dot
        # predates 'Z'. Free space is the ONLY storage metric a dotN can
        # obtain safely (total partition size needs +3DOS/IDEDOS calls that
        # crash a dotN), so the pane shows "free" alone, never a percentage.
        self._free_space = {}
        # The far responder's identity from the 'Y' version query -
        # ("httpbridge", "1.0.2"), ("n2n", ...), ("zxnt", ...), ("sync", ...) - or
        # ("", "") while unknown / when the far build predates it.
        self._next_ident = ("", "")
        # Per-SESSION ident: sid -> (type, number), filed by on_ident under
        # the sid the pane was driving when the 'Y' reply landed (the query
        # rides the shared queue, which only the baton holder drains, so
        # the answer is always the DRIVEN machine's). The session tabs'
        # per-machine update action reads it for the CLICKED sid; entries
        # leave with their session (pruned against every roster the peers
        # signal delivers) and the whole map dies with the listen session.
        # _next_ident above stays the driven machine's DISPLAY tuple for
        # the top bar, untouched by any of this.
        self._peer_idents = {}
        # Extra drive letters the USER declared (additional SD readers /
        # partitions the dot cannot discover), persisted by the host via
        # on_extra_drives_changed (SETTING_NEXTSYNC_EXTRA_DRIVES, e.g. "DE").
        self._on_extra_drives_changed = on_extra_drives_changed or (lambda s: None)
        self._extra_drives = sorted({c.upper() for c in (extra_drives or "")
                                     if c.upper() in "CDEFGHIJKLMNOP"})
        # The local folder the Remote Explorer works in. "" until the user picks
        # one (first run); a folder must be chosen before the server can start.
        self._sync_root = ""
        self._browse_root = ""               # folder the local tree is rooted at
        # Internal copy/paste buffer shared between the two panes, as
        # (kind, items, mode) where kind is "local"/"next", mode is "copy"/"cut"
        # and items is [local_path, …] or [(remote_path, is_dir), …].
        self._clip = None
        # FILES COPIED IN THE OPERATING SYSTEM PASTE TOO (9.7.73), as they
        # always have on the SD Card tab. The system clipboard is the paste
        # source whenever it holds files and has changed since the last Copy
        # or Cut made in these panes (or nothing was copied here at all).
        self._os_clip_newer = True
        try:
            QGuiApplication.clipboard().dataChanged.connect(
                self._on_os_clipboard_changed)
        except Exception:
            logging.exception("could not watch the system clipboard")
        # WHICH machine a "next" clipboard was filled on (9.7.61): the paths
        # alone do not say whose SD card they are on, and with two Nexts
        # seated the pane can drive another one by the time Paste is
        # pressed. (the clip tuple itself, connection epoch, sid, address) -
        # see _clip_source. None = unknown, read as "the driven machine".
        self._clip_origin = None
        # The cut/move jobs, the paste check, the paste leg from another
        # Next and every ``_op_*`` field are PER SEAT: see _SEAT_BAG_FIELDS
        # (their defaults and what each one is) and the properties at the
        # foot of this class. While a seat's operation runs, only that
        # seat's Next pane is blocked - when it is the one on show - and
        # its progress is the embedded panel (op_panel): nothing is modal,
        # so the user can show another Next and start a second operation
        # there (_request_machine).
        self._cut_seq = 0
        # Drag-out staging state (see _begin_drag_stage): the current stage
        # dict, the retired-but-not-yet-deletable stage folders, whether this
        # session already swept old runs' leftovers, and how long a drop may
        # wait for a still-running staging download inside the drag mime's
        # retrieveData (test-tunable).
        self._drag_stage = None
        self._drag_stage_hist = []
        self._drag_swept = False
        self._drag_stage_wait_ms = 60000
        # >0 while a drag hovers one of our own panes (see
        # _drag_over_own_panes): counted up by their drag handlers, cleared
        # on leave/drop.
        self._drag_hover = 0

        # Per-item font colours, mirroring the SD Card Utility's image tree. The
        # host pushes the user's configured colours in via set_item_colors(); the
        # dict is mutated in place so ColoredFileSystemModel (which holds the same
        # reference) always sees the current values.
        self._colors = _default_item_colors()

        # ---- left: local file explorer ------------------------------------
        self.local_model = ColoredFileSystemModel(self._colors, self)
        # Never "" (9.7.84): that roots the model at the drive level, and
        # Qt's QDir.drives() then holds the listing thread for as long as
        # the PC's empty card-reader slots take to answer - 19 s on a
        # four-slot reader, the pane empty all that time
        # (zxnu_workers.local_model_idle_root).
        self.local_model.setRootPath(local_model_idle_root())
        # Emit a ".." parent-directory row (like the SD Card tab's local tree and
        # the Next pane): clear NoDotAndDotDot to show it, keep NoDot to hide ".".
        # DotDotFirstProxyModel pins that ".." entry to the top of the list.
        self.local_model.setFilter(~QDir.NoDotAndDotDot | QDir.NoDot)
        # Reads the folder again behind a download - see on_got.
        self._got_rescan_timer = QTimer(self)
        self._got_rescan_timer.setSingleShot(True)
        self._got_rescan_timer.setInterval(300)
        self._got_rescan_timer.timeout.connect(self._local_refresh)
        # Name-filter proxy, mirroring the classic sync local explorer: it filters
        # by file name and keeps any ".." entry on top. The per-item foreground
        # colours pass straight through to the source model.
        self.local_proxy = DotDotFirstProxyModel(
            recursiveFilteringEnabled=True,
            filterRole=QFileSystemModel.FileNameRole)
        self.local_proxy.setSourceModel(self.local_model)
        self.local_proxy.setSortCaseSensitivity(Qt.CaseInsensitive)
        self.local_proxy.setDynamicSortFilter(True)

        self.local_view = QTreeView(self)
        self.local_view.setModel(self.local_proxy)
        self.local_view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.local_view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.local_view.setUniformRowHeights(True)
        self.local_view.setSortingEnabled(True)
        # Ctrl-A selects the folder's contents, never the ".." parent row.
        bind_select_all_except_updir(self.local_view, self._is_local_updir)
        # Show Name / Type / Size / Modified, ordering the first three like the
        # SD-card image tree — QFileSystemModel's native order is Name(0),
        # Size(1), Type(2), Date Modified(3), so swap Size/Type visually and let
        # Modified sit last. The Modified column is the point of the local pane
        # during a sync session: it shows at a glance which files just changed
        # on this side (the Next pane cannot mirror it — the wire listing
        # carries no timestamp).
        self.local_view.header().swapSections(1, 2)
        self.local_view.setColumnWidth(0, 250)
        self.local_view.setColumnWidth(3, 130)
        # Persist the chosen sort: react to header clicks, and apply the saved one
        # now (guarded so applying it doesn't count as a user change).
        self.local_view.header().sortIndicatorChanged.connect(self._on_local_sort_changed)
        self._apply_local_sort()
        register_drag_view(self.local_view)   # armed after startup (9.7.29)
        self.local_view.setAcceptDrops(True)
        self.local_view.setDropIndicatorShown(True)
        # A drag within the local pane proposes a COPY (we perform the copy
        # ourselves in _local_drop); without this Qt would propose an internal
        # move for same-view drags.
        self.local_view.setDefaultDropAction(Qt.CopyAction)
        self.local_view.doubleClicked.connect(self._local_double_clicked)
        self.local_view.dragEnterEvent = self._local_drag_enter
        self.local_view.dragMoveEvent = self._local_drag_enter
        self.local_view.dragLeaveEvent = self._pane_drag_leave
        self.local_view.dropEvent = self._local_drop
        self.local_view.startDrag = self._local_start_drag
        self.local_view.keyPressEvent = self._local_key_press
        self.local_view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.local_view.customContextMenuRequested.connect(self._local_context_menu)

        # Top bar: Up / Refresh / the drive switcher + the name filter
        # ("Search: … Filter by name…"), mirroring the classic sync local
        # explorer AND the SD Card tab's local pane, whose nav rows carry
        # their drive combo in exactly this slot.
        #
        # The drive combo used to be the NextSync tab's classic one, left
        # alone on a full-width row above the whole widget when the Remote
        # Explorer view took over: it stretched across the entire window,
        # cost a row of height, and pushed this pane out of line with the
        # Next pane beside it (reported). Owning one here puts it back in
        # the row it belongs to and lets that row go away entirely.
        local_up = CompactButton("Up", self)
        local_up.clicked.connect(self._local_up)
        local_refresh = CompactButton("Refresh", self, floor=72)
        # The trailing period is not a typo: all six catalogs key this
        # string WITH it (the spelling zxnu_sdcard_explorer uses), so
        # without it ui_tr found no entry and the tooltip stayed English
        # in every language - silently, because an uncatalogued string
        # is a coverage gap the suite deliberately does not police.
        local_refresh.setToolTip("Re-read the current local folder from disk.")
        local_refresh.clicked.connect(self._local_refresh)
        self.local_drive_combo = QComboBox(self)
        self.local_drive_combo.setToolTip(
            "The local drive this pane is browsing.")
        for _letter in (local_drives or []):
            self.local_drive_combo.addItem(str(_letter))
        # One drive (or a POSIX host, where there is only "/") is nothing to
        # switch between, so the combo stays out of the way entirely.
        self.local_drive_combo.setVisible(
            self.local_drive_combo.count() > 1)
        self.local_drive_combo.activated.connect(self._on_local_drive_picked)
        # "Filter: ", not "Search: " - the word the SD Card tab's
        # image tree has always used, and now the word BOTH panes here
        # use, so one box cannot read as a different kind of thing
        # from the one beside it.
        self.local_filter_label = QLabel("Filter: ", self)
        self.local_filter_edit = QLineEdit(self)
        self.local_filter_edit.setPlaceholderText("Filter by name...")
        self.local_filter_edit.setClearButtonEnabled(True)
        self.local_filter_edit.textChanged.connect(self._local_filter_changed)
        local_bar = QHBoxLayout()
        local_bar.setContentsMargins(0, 0, 0, 0)
        local_bar.addWidget(local_up)
        local_bar.addWidget(local_refresh)
        local_bar.addWidget(self.local_drive_combo)
        local_bar.addWidget(self.local_filter_label)
        local_bar.addWidget(self.local_filter_edit, 1)

        # Above the tree: the path box. It shows the folder the pane is in,
        # and THAT FOLDER IS THE SYNC ROOT: the sync root follows this pane
        # (see _follow_sync_root). There used to be a 'Set current folder as
        # new sync root folder' button beside it, shown while the two
        # differed; Julien had it removed - "we set automatically for the
        # user the sync root folder to the root folder he is in" - so there
        # is nothing to press and no state where the two differ.
        # A history combo since 9.7.22 (it was a plain QLineEdit), so moving
        # between a handful of projects is a pick rather than a retype.
        # The QLineEdit call sites below - .text() / .setText() - keep
        # working through FolderHistoryCombo's compatibility surface.
        # offer_remember is ON, as on the SD Card tab's twin: this box
        # follows the tree, so nothing would enter the list by
        # double-clicking around - a typed or picked path is remembered,
        # and the menu entry is the way in for the folder the pane is in.
        self.local_path_edit = FolderHistoryCombo(
            self, cap=MAX_PATH_HISTORY,
            on_changed=lambda raw: self._on_local_history_changed(raw),
            current_path=lambda: self._sync_root,
            log=lambda msg: self._log(msg),
            offer_remember=True)
        self.local_path_edit.setPlaceholderText("Sync root folder...")
        # Its tooltip says what the sync root IS, and is rewritten whenever
        # that changes (_show_sync_root_hint): on a folder that cannot be a
        # sync root - a drive root, the home folder - the pane and the root
        # are two folders, and this is where the real one is to be read.
        self.local_path_edit.setToolTip(self.LOCAL_PATH_TIP)
        self.local_path_edit.editingFinished.connect(self._on_path_edit)
        # activated, NEVER currentIndexChanged: the pane writes this box on
        # every move, and through currentIndexChanged each of those writes
        # would re-enter the navigation.
        self.local_path_edit.pathActivated.connect(self._on_local_history_picked)
        self.local_path_edit.rememberRequested.connect(
            self._on_local_remember_requested)
        self.local_path_clear = self.local_path_edit.clear_button
        # BEFORE the startup _set_local_dir ~50 lines below, so the restore
        # never runs over a list the build has already touched: a build
        # must not rewrite hdfg.cfg.
        self.local_path_edit.set_history_from_cfg(local_history or "")

        self.local_path_row_container = QWidget(self)
        local_path_row = QHBoxLayout(self.local_path_row_container)
        local_path_row.setContentsMargins(0, 0, 0, 0)
        local_path_row.addWidget(self.local_path_edit, 1)
        local_path_row.addWidget(self.local_path_clear)

        # Emulator strip (9.5.27): the session strip's mirror image, down
        # the OUTER left edge. Margin on the right only, so the tabs sit
        # flush with the pane's edge exactly as the session tabs do on
        # theirs. Hidden whenever no emulator is installed, so a machine
        # without one loses no width at all.
        self.local_emulator_strip = QWidget(self)
        self._emulator_strip_box = QVBoxLayout(self.local_emulator_strip)
        self._emulator_strip_box.setContentsMargins(0, 0, 3, 0)
        self._emulator_strip_box.setSpacing(4)
        self._emulator_strip_box.addStretch(1)   # tabs pile from the TOP
        self.local_emulator_strip.setVisible(False)
        self._emulator_tabs = []

        local_tree_row = QHBoxLayout()
        local_tree_row.setContentsMargins(0, 0, 0, 0)
        local_tree_row.setSpacing(0)
        local_tree_row.addWidget(self.local_emulator_strip, 0)
        local_tree_row.addWidget(self.local_view, 1)

        local_box = QVBoxLayout()
        local_box.setContentsMargins(0, 0, 0, 0)
        local_box.setSpacing(2)
        # 9.7.73: the path row is the pane's FIRST row, above Up / Refresh
        # (it was the last, under the tree), on both panes.
        local_box.addWidget(self.local_path_row_container)
        local_box.addLayout(local_bar)
        local_box.addLayout(local_tree_row)
        local_container = QWidget(self)
        local_container.setLayout(local_box)

        # Where the pane opens, and with it what the sync root is - ONE
        # folder, since the sync root follows this pane. Nothing is asked and
        # nothing is refused: a first run, or a saved root that is gone,
        # still ends with a sync root and a Start button that works.
        #   1. the saved sync root (SETTING_NEXTSYNC_EXPLORERPATH; since
        #      9.7.52 a run with none saved is given a default one before
        #      this widget is built - zxnu_config_io
        #      ._fill_default_nextsync_root);
        #   2. else the folder the pane was in when the app last closed
        #      (9.7.62, SETTING_NEXTSYNC_RE_LOCAL_DIR);
        #   3. else the home folder.
        # The saved sync root goes FIRST on purpose. A cfg written before
        # the sync root followed the pane can hold two different folders
        # (a root the user confirmed, and one merely browsed), and opening
        # on the browsed one would make it the sync root with no action of
        # the user's at all - the folder a Classic sync sends. From this
        # build on the two differ at a close in one case only: the pane was
        # left on a folder the sync root does not follow to (a drive root,
        # the home folder: sync_root_may_not_follow). The pane comes back
        # THERE, where it was left, and the sync root stays the saved one.
        # The saved root is taken as it is (saved=True): the user chose it,
        # or the app's own default chooser did. The rule that keeps a drive
        # root or the home folder from BECOMING the sync root is for the
        # folders the pane walks to afterwards (and for the two fallbacks).
        browse = normalize_history_folder(local_browse_dir or "")
        if local_start_dir and os.path.isdir(local_start_dir):
            self._set_local_dir(local_start_dir, saved=True)
            if (browse and os.path.isdir(browse)
                    and not _same_local_dir(browse, local_start_dir)
                    and sync_root_may_not_follow(browse)):
                self._set_local_dir(browse)     # the root stays where it is
        elif browse and os.path.isdir(browse):
            self._set_local_dir(browse)
        else:
            self._set_local_dir(QDir.homePath())
        self._local_dir_restoring = False
        self._local_dir_reported = normalize_history_folder(
            self._browse_root or "")

        # ---- centre: transfer buttons -------------------------------------
        self.btn_to_next = QPushButton("->:", self)
        self.btn_to_next.setMaximumWidth(ARROW_BTN_W)
        self.btn_to_next.setToolTip("Upload the selected local file(s) to the Next folder (put)")
        self.btn_to_next.clicked.connect(self._put_selected)

        self.btn_to_local = QPushButton(":<-", self)
        self.btn_to_local.setMaximumWidth(ARROW_BTN_W)
        self.btn_to_local.setToolTip("Download the selected Next item(s) to the local folder (get)")
        self.btn_to_local.clicked.connect(self._get_selected)

        # QTimer driving the soft green "breathing" glow on the two transfer
        # arrow buttons while the Remote Explorer view is visible, mirroring the
        # SD Card tab's transfer-arrow pulse (_start_transfer_idle_animation).
        # Started/stopped from showEvent/hideEvent; None while stopped.
        self._arrow_pulse_timer = None

        centre_box = QVBoxLayout()
        centre_box.setAlignment(Qt.AlignCenter)
        centre_box.addWidget(self.btn_to_next)
        centre_box.addWidget(self.btn_to_local)
        centre_container = QWidget(self)
        centre_container.setLayout(centre_box)

        # ---- right: Next file explorer ------------------------------------
        self._dir_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        self._file_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)

        self.next_model = QStandardItemModel(self)
        self.next_model.setHorizontalHeaderLabels(["Name", "Type", "Size"])
        self.next_view = QTreeView(self)
        self.next_view.setModel(self.next_model)
        self.next_view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.next_view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.next_view.setUniformRowHeights(True)
        self.next_view.setRootIsDecorated(False)
        self.next_view.setColumnWidth(0, 250)
        # Ctrl-A selects the listing's contents, never the ".." parent row.
        bind_select_all_except_updir(
            self.next_view, lambda ix: ix.data(RE_PATH_ROLE) == "..")
        # The Next model is rebuilt on every listing, so instead of Qt's view sort
        # (which would sort the Size column as text and unpin "..") we sort the
        # entries ourselves in _rebuild_next_rows and just drive the header: make
        # the sections clickable and show the indicator. sectionClicked toggles /
        # switches the sort; the saved one is shown via the indicator.
        next_header = self.next_view.header()
        next_header.setSectionsClickable(True)
        next_header.setSortIndicatorShown(True)
        next_header.sectionClicked.connect(self._on_next_header_clicked)
        self._apply_next_sort_indicator()
        self.next_view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.next_view.customContextMenuRequested.connect(self._next_context_menu)
        self.next_view.doubleClicked.connect(self._next_double_clicked)
        self.next_view.setAcceptDrops(True)
        register_drag_view(self.next_view)   # armed after startup (9.7.29)
        self.next_view.setDropIndicatorShown(True)
        self.next_view.dragEnterEvent = self._next_drag_enter
        self.next_view.dragMoveEvent = self._next_drag_enter
        self.next_view.dragLeaveEvent = self._pane_drag_leave
        self.next_view.dropEvent = self._next_drop
        self.next_view.startDrag = self._next_start_drag
        self.next_view.keyPressEvent = self._next_key_press

        # Idle-status provider: the host app can plug in a callable that
        # returns the "Next: …" text to show while DISCONNECTED, so the
        # label reflects the real setup stage ("Browse to a folder on the
        # left", "Start NextSync server", "waiting for .sync5 …") instead
        # of always claiming to be waiting for the dot.
        self._idle_status_provider = None
        # Idle-DETAILS provider: a second host callable whose multi-line text
        # (the host/IP block the Classic log prints) is shown INSIDE the empty
        # Next pane while disconnected — the address the user must give
        # '.sync5' is the one thing they need while setting the link up.
        self._idle_details_provider = None
        self._idle_info_overlay = None
        # Style for the idle-details overlay's text; the host pushes the
        # user's retro-log (Consolas) COLOUR through set_idle_details_style
        # so it follows the setting live. The size stays at the pane's
        # normal 10pt — inheriting the log font size blew the block up until
        # it overlapped the pane's header and footer (reverted).
        self._idle_info_color = "#a6f0a6"
        self._idle_info_pt = 10
        # Top-bar label: the idle status while disconnected, the drive's free
        # space while connected. The PATH itself lives in next_path_edit at
        # the bottom of the pane since the UX pass that aligned it with the
        # local pane's sync-root box (both panes: bar / tree / path row).
        self.next_path_label = QLabel("Next: (not connected)", self)
        # Its text grows once a Next connects ("Next: 7.9 GB free  sync
        # 5.9.1"), and a QLabel's minimum size IS its text width - which
        # made the whole Next pane refuse to shrink below that and stopped
        # the local ⇄ Next splitter dead once connected (9.7.2). Ignored:
        # the label takes whatever the bar has left (it already carries the
        # stretch) and clips, rather than dictating the pane's floor.
        self.next_path_label.setSizePolicy(QSizePolicy.Ignored,
                                           QSizePolicy.Preferred)
        # The top bar's "sync 5.8.0  Update to 5.9.0" link (rendered by
        # _update_next_path_label when the DRIVEN dot is older): the label
        # is the one place the version already shows, and with a single
        # Next connected the session-tab strip — the other update
        # affordance — is not even rendered (it needs two sessions), so
        # this link is the primary way to reach the one-click update.
        self.next_path_label.linkActivated.connect(self._on_sync5_update_link)
        next_up = CompactButton("Up", self)
        next_up.clicked.connect(self._next_up_clicked)
        refresh = CompactButton("Refresh", self, floor=72)
        refresh.clicked.connect(self._next_refresh_clicked)
        # Kept: both are blocked while an operation runs on the Next on
        # show (_apply_next_enabled).
        self._next_up_btn = next_up
        self._next_refresh_btn = refresh
        # Drive switcher: populated from the dot's getdrives reply on connect
        # (e.g. C and M). Disabled until the drives are known; stays a single
        # "C" with an explanatory tooltip when the dot predates getdrives.
        self.next_drive_combo = QComboBox(self)
        self.next_drive_combo.setToolTip(
            "Next drive to browse (from '.sync5'). Switching drives "
            "jumps to that drive's root; all transfers and file operations "
            "then target it. The Next reports C, M and its current drive; "
            "use + to add drives from extra SD readers/partitions.")
        self.next_drive_combo.setEnabled(False)
        self.next_drive_combo.currentTextChanged.connect(self._on_drive_changed)
        # "+": declare an extra drive letter the dot cannot discover on its
        # own (additional SD card readers / partitions). Only ever probed by
        # the USER switching to it - see _add_drive_clicked.
        self.next_drive_add = CompactButton("+ Drive", self, floor=64)
        self.next_drive_add.setToolTip(
            "Add a Next drive letter (D..P) for an additional SD card "
            "reader/partition the Next cannot report by itself. The drive is "
            "remembered and offered automatically next time.")
        self.next_drive_add.setEnabled(False)
        self.next_drive_add.clicked.connect(self._add_drive_clicked)
        # Machine switcher (multi-Next, option B): WHICH connected Next this
        # pane drives. Hidden until a second Next joins; fed by the worker's
        # peers signal (on_peers). Every other connected Next stays on the
        # line, idling, and keeps its place.
        self._peer_active = None
        self._peer_map = []            # [(sid, addr)] — the last roster; MUST
                                       # exist from birth: on_connected reads
                                       # it via _active_addr, and only the
                                       # live app guarantees a roster arrived
                                       # first (the widget test calls
                                       # on_connected directly — the missing
                                       # init was CI failure #31717960490)
        # 9.7.47: bumped by every on_disconnected. The auto-relisten's new
        # worker deals sids from 1 again, so a sid alone cannot tell the
        # machine a modal confirm named from the one seated since; the
        # epoch can (see _disconnect_session).
        self._conn_epoch = 0
        # Bumped by every listing that lands: how a caller that asked for
        # a baton move (the gallery sends' Next picker) knows the pane now
        # shows the NEW machine's folder.
        self._listing_seq = 0
        self._peer_guard = False
        self.next_machine_combo = QComboBox(self)
        self.next_machine_combo.setToolTip(
            "Which connected Next this pane drives. Other connected Nexts "
            "stay on the line (idling) and keep their place; switching "
            "re-reads the chosen machine's drives and listing.")
        self.next_machine_combo.setVisible(False)
        self.next_machine_combo.activated.connect(self._on_machine_pick)
        # Re-measure on EVERY content change, not just the first show (the
        # Qt default): a freshly assigned " - <name>" must widen the combo
        # right away, not sit clipped until the next restart (9.5.18 field
        # report).
        self.next_machine_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        # ...for its PREFERRED width. AdjustToContents also makes the longest
        # item ("192.168.18.147 #1 - Mame") the combo's MINIMUM, which became
        # part of the Next pane's floor and stopped the local ⇄ Next splitter
        # once connected (9.7.2). An explicit minimum wins over that hint in
        # the layout's arithmetic, so the combo still widens to its content
        # when there is room and simply clips when the pane is dragged narrow.
        self.next_machine_combo.setMinimumWidth(96)
        # The small round ✎ next to the machine combo (9.5.18): name the
        # machine the combo shows. Hidden/shown together with the combo.
        self.next_machine_name_btn = QPushButton("✎", self)
        self.next_machine_name_btn.setFixedSize(18, 18)
        self.next_machine_name_btn.setStyleSheet(
            "QPushButton { border-radius: 9px; border: 1px solid #888; }")
        self.next_machine_name_btn.setToolTip(
            "Give this Next a friendly name (shown in the machine list, "
            "remembered for its address across sessions). Empty removes "
            "the name.")
        self.next_machine_name_btn.setVisible(False)
        self.next_machine_name_btn.clicked.connect(self._on_machine_name_edit)
        # Disconnect (9.5.24): the HTTP bridge's /forceexit as a button —
        # tell the Next this pane drives to leave listen mode AND end its
        # application. Sits between the machine's name and its drive
        # because that is the row that identifies the machine: everything
        # left of it says WHICH Next, everything right of it says what is
        # on it. Enabled only while connected (see _set_connected), and
        # never a broadcast — the marked quit reaches the driven seat
        # alone, so other connected Nexts keep their place.
        self.btn_disconnect = CompactButton("Disconnect", self, floor=72)
        self.btn_disconnect.setToolTip(
            "Tell the Next shown here to leave listen mode and exit its "
            "application (the HTTP bridge's /forceexit). The server keeps "
            "listening, so the same machine — or another — can connect "
            "again straight away.")
        self.btn_disconnect.setEnabled(False)
        self.btn_disconnect.clicked.connect(self._disconnect_peer)
        # Name filter for the listing on screen (9.7.33) - the local
        # pane's Search box mirrored onto this side, because the left
        # pane could be narrowed to a name and the right one could not
        # (reported). It hides rows in the VIEW and leaves the model
        # whole; _apply_next_filter says why that is load-bearing
        # rather than an implementation detail.
        #
        # A "Filter: " QLabel, like the local pane and like the SD Card
        # tab's image tree. The first cut shipped the box BARE, on the
        # argument that a QLabel's minimum size IS its text width - the
        # trap next_path_label's own 9.7.2 comment documents - and that
        # one here would cost this bar 96px, 132-168px translated.
        #
        # THOSE NUMBERS WERE WRONG, and the way they were wrong is worth
        # keeping: they were taken under the offscreen platform with no
        # QT_QPA_FONTDIR, where Qt measures a fallback face and every
        # string comes out roughly four times too wide. Measured again
        # with real fonts the label is ~23px in English and ~28px at its
        # worst translation - noise on a bar that carries a machine
        # combo, four buttons and a drive list. A layout decision taken
        # on tofu metrics is not a measured decision.
        #
        # It was reported the moment it shipped, and the report was
        # right on its own terms too: beside the SD Card tab's labelled
        # box an unlabelled one does not read as the same control, and a
        # placeholder is the one label that vanishes exactly when you
        # are typing into it.
        self.next_filter_label = QLabel("Filter: ", self)
        self.next_filter_edit = QLineEdit(self)
        # Name, Type OR Size - the SD Card image tree's rule (see
        # _apply_next_filter), and this placeholder is that tree's
        # wording verbatim so the two boxes promise the same thing.
        self.next_filter_edit.setPlaceholderText(
            "Filter by name, type or size...")
        self.next_filter_edit.setClearButtonEnabled(True)
        # Plain English literals, never ui_tr_now - the splitter
        # handle's rule below, for the same reason: this widget is built
        # lazily and translate_widget_tree caches the text it FIRST
        # sees as the English source, so a pre-translated string has
        # none and freezes in whatever language happened to be active.
        self.next_filter_edit.setToolTip(
            "Show only the entries whose Name, Type or Size contains "
            "this text. The filter applies to the Next folder shown "
            "here and is re-applied to every new listing \u2014 "
            "including the one that arrives when you switch to "
            "another Next.")
        # A maximum, never a minimum, and that asymmetry is the whole
        # trick: a maximum cannot raise the layout's floor (qSmartMinSize
        # bounds by it last) while a minimum is added straight onto it -
        # measured, setMinimumWidth(80) costs this bar 62px and
        # setFixedWidth(150) costs it 152. So the cap can be generous for
        # free. It is FILTER_TEXT_WIDTH, the SD Card tab's own number for
        # this very placeholder: at 180 the text was ELIDED in all seven
        # languages (measured - English alone wants ~212px of box, French
        # and Polish ~270), and a truncated placeholder is the one label
        # this box has when it is empty. Unlike the SD Card tab, which
        # pins min AND max to this number because its filter row sits
        # OUTSIDE the splitter, only the MAX is set here - so the box
        # still shrinks to nothing rather than forcing the pane wide, and
        # next_path_label (Ignored, and the row's only stretch) is what
        # gives way first on a narrow window, exactly as 9.7.2 intended.
        self.next_filter_edit.setMaximumWidth(FILTER_TEXT_WIDTH)
        # Never added to _set_connected's enable list, and not an
        # oversight: the machine switch runs _set_connected(False) +
        # on_connected(), so a box greyed (or cleared) there would be
        # wiped by the exact event it exists to survive. The local box
        # is likewise never disabled, and a filter sends nothing over
        # the wire.
        self.next_filter_edit.textChanged.connect(self._next_filter_changed)
        next_bar = QHBoxLayout()
        next_bar.setContentsMargins(0, 0, 0, 0)
        next_bar.addWidget(next_up)
        next_bar.addWidget(refresh)
        next_bar.addWidget(self.next_machine_combo)
        next_bar.addWidget(self.next_machine_name_btn)
        next_bar.addWidget(self.btn_disconnect)
        next_bar.addWidget(self.next_drive_combo)
        next_bar.addWidget(self.next_drive_add)
        next_bar.addWidget(self.next_path_label, 2)
        # BOTH stretch, 2 parts label to 1 part box, and the ratio is the
        # whole point. The first cut gave the box stretch 0 so it would
        # keep its width - which it did, by taking the status label's:
        # next_path_label is QSizePolicy.Ignored (hint AND minimum 0, the
        # 9.7.2 fix that lets the splitter move), so qGeomCalc serves the
        # box's whole hint before the label sees a pixel. Measured on the
        # real widget with a Next connected, label/box in px:
        #
        #   stretch 0:      2560 412/210   1920  58/210   1600   0/150
        #   label 2, box 1: 2560 415/207   1920 179/ 89   1600  60/ 30
        #
        # i.e. the free-space figure, the build version and the one-click
        # update link were being clipped away to feed a filter box that
        # already has a QLabel of its own saying what it is. The label is
        # this pane's ONLY status readout and, with a single Next
        # connected, its update link is the primary route to the update
        # (the session strip needs two machines) - so it gets the larger
        # share, and neither is evicted before the other any more.
        next_bar.addWidget(self.next_filter_label, 0)
        next_bar.addWidget(self.next_filter_edit, 1)

        # The session strip (9.5.25): one SessionTab per connected Next,
        # down the pane's outer edge, shown only when there are at least
        # TWO machines — with one there is nothing to switch between and
        # the combo already names it. Rebuilt from the roster, so it is
        # always the same truth the combo shows.
        self.next_session_strip = QWidget(self)
        self._session_strip_box = QVBoxLayout(self.next_session_strip)
        self._session_strip_box.setContentsMargins(3, 0, 0, 0)
        self._session_strip_box.setSpacing(4)
        self._session_strip_box.addStretch(1)   # tabs pile from the TOP
        self.next_session_strip.setVisible(False)
        self._session_tabs = []

        next_tree_row = QHBoxLayout()
        next_tree_row.setContentsMargins(0, 0, 0, 0)
        next_tree_row.setSpacing(0)
        next_tree_row.addWidget(self.next_view, 1)
        next_tree_row.addWidget(self.next_session_strip, 0)

        next_box = QVBoxLayout()
        next_box.setContentsMargins(0, 0, 0, 0)
        next_box.setSpacing(2)
        next_box.addLayout(next_bar)
        next_box.addLayout(next_tree_row)

        # Above the nav bar, mirroring the local pane's sync-root row: the Next
        # path box (type a folder, ENTER lists it) with the New Folder /
        # Rename / Delete toolbar to its right.
        self.next_path_edit = QLineEdit(self)
        self.next_path_edit.setPlaceholderText("Next folder...")
        self.next_path_edit.setToolTip(
            "The Next folder shown above. Type a path (e.g. /games or "
            "m:/data) and press Enter to jump to it.")
        self.next_path_edit.setEnabled(False)
        self.next_path_edit.returnPressed.connect(self._on_next_path_edit)
        self.btn_new_folder = QPushButton("New Folder", self)
        self.btn_new_folder.clicked.connect(self._new_folder)
        self.btn_rename = QPushButton("Rename", self)
        self.btn_rename.clicked.connect(self._rename_selected)
        self.btn_delete = QPushButton("Delete", self)
        self.btn_delete.clicked.connect(self._delete_selected)
        # Their translated labels ("Nouveau dossier") would otherwise fix the
        # pane's floor at ~350px of buttons (9.7.2): an explicit minimum lets
        # the row give way to the splitter, the labels clipping past it.
        for _b in (self.btn_new_folder, self.btn_rename, self.btn_delete):
            _b.setMinimumWidth(56)
        next_tools = QHBoxLayout()
        next_tools.setContentsMargins(0, 0, 0, 0)
        next_tools.addWidget(self.next_path_edit, 1)
        next_tools.addWidget(self.btn_new_folder)
        next_tools.addWidget(self.btn_rename)
        next_tools.addWidget(self.btn_delete)
        next_box.insertLayout(0, next_tools)       # the pane's first row (9.7.73)
        # The pane's LAST row, under the tree: the progress of the operation
        # running on the Next on show (RemoteOpPanel), hidden while there is
        # none. It appears and disappears without moving the rows above it.
        self.op_panel = RemoteOpPanel(self)
        self.op_panel.cancel_requested.connect(self._on_op_cancel_clicked)
        next_box.addWidget(self.op_panel)
        next_container = QWidget(self)
        next_container.setLayout(next_box)
        # Kept for the idle-details overlay, which covers the whole pane
        # while no Next is connected.
        self.next_container = next_container
        next_container.installEventFilter(self)   # keep the overlay sized

        # ---- assemble: [ local ] | [ arrows | Next ] behind a splitter -----
        # The transfer-arrow column travels with the Next pane, so the ONE
        # handle sits between the local explorer and everything to its right;
        # the split is the user's to drag (9.7.2), exactly like the SD Card
        # tab's, and the host restores it through splitter_sizes ("left,right"
        # px from the cfg) and persists every drag through on_splitter_moved.
        right_side = QWidget(self)
        right_box = QHBoxLayout(right_side)
        right_box.setContentsMargins(0, 0, 0, 0)
        right_box.addWidget(centre_container, 0)
        right_box.addWidget(next_container, 1)
        self.hsplitter = QSplitter(Qt.Horizontal, self)
        self.hsplitter.addWidget(local_container)
        self.hsplitter.addWidget(right_side)
        self.hsplitter.setChildrenCollapsible(False)
        self.hsplitter.setStretchFactor(0, 1)
        self.hsplitter.setStretchFactor(1, 1)
        self.hsplitter.setHandleWidth(10)
        self.hsplitter.setStyleSheet(SPLITTER_HANDLE_QSS_HORIZONTAL)
        # The English literal, NOT ui_tr_now: this widget is built lazily,
        # after the UI language is known, and the tree walk that translates
        # tooltips caches the English source the first time it sees one -
        # a pre-translated text has none and freezes in that language
        # (review). The NextSync pane walks the widget once it is built.
        self.hsplitter.handle(1).setToolTip(
            "Drag to resize the local / Next explorers split.")
        _sizes = _parse_splitter_sizes(splitter_sizes)
        if _sizes:
            # The one call that can actually raise: Qt answers a value over
            # a C int with OverflowError, an ArithmeticError. The bound in
            # _parse_splitter_sizes keeps such a value away from here, so
            # this is the belt to that braces - but it belongs HERE, at the
            # Qt call, and not in that function's clause where it could
            # never fire. Escaping would abandon the rest of this lazy build
            # and leave the Remote Explorer half-made for the session.
            try:
                self.hsplitter.setSizes(_sizes)
            except (TypeError, ValueError, OverflowError):
                logging.exception(
                    "Remote Explorer: refusing saved splitter sizes %r",
                    _sizes)
        else:
            # No saved split (every first open, and a corrupt value too):
            # share the width EVENLY. Left to itself Qt weighs the two
            # sides by their size hints, and since the Next pane grew its
            # own Filter box (9.7.33) the right-hand side's hint is nearly
            # twice the local one's - measured with real fonts, 471/899 px
            # of a 1380 px view, the local tree's Modified column clipped
            # to "202" under a horizontal scrollbar and the sync-root box
            # losing its leading "C".
            #
            # These are WEIGHTS, not pixels. Both sides carry a stretch
            # factor, so QSplitter shares out the whole width in proportion
            # to them, before the first layout as much as after it and at
            # every window size, and only a side's minimum can overrule
            # them. Nothing needs deferring to a showEvent. The one rule is
            # that the value must not be below either side's minimum when
            # it is set: setSizes raises such a value to that minimum, and
            # the weights would then be the two floors (167/433 px), which
            # are anything but even. Hence the largest hint of the pair.
            #
            # Never persisted: splitterMoved fires for real drags only, so
            # a user who never drags keeps no split in hdfg.cfg at all and
            # goes on getting this default.
            _even = max(_w_hint for _side in (local_container, right_side)
                        for _w_hint in (_side.sizeHint().width(),
                                        _side.minimumSizeHint().width()))
            self.hsplitter.setSizes([_even, _even])
        if on_splitter_moved is not None:
            # splitterMoved fires for real drags only, never for the
            # setSizes above, so a restore can't echo back into the cfg.
            self.hsplitter.splitterMoved.connect(
                lambda _pos, _idx: on_splitter_moved(
                    ",".join(str(_s) for _s in self.hsplitter.sizes())))
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.addWidget(self.hsplitter, 0, 0)
        grid.setRowStretch(0, 1)

        self._set_connected(False)

    # ==================================================================
    #  transfer-arrow "breathing" pulse (mirrors the SD Card tab)
    # ==================================================================
    def showEvent(self, event):
        # The view became visible (Remote Explorer sub-view selected and the
        # NextSync tab in front): start the green pulse, exactly like the SD
        # Card tab kicks its transfer-arrow glow when it becomes the active tab.
        super().showEvent(event)
        self._start_arrow_pulse()
        # Emulator detection may have changed while this pane was on
        # another tab (an itch.io install finishing, the startup scan
        # landing). The host refreshes the strip at each of those points
        # too; this is the safety net, and rebuilding a list of at most
        # two tabs is cheaper than tracking who missed a notification.
        self.refresh_emulator_strip()

    def hideEvent(self, event):
        # Hidden (returned to classic sync, or switched to another tab): stop
        # the pulse and restore the buttons' normal look.
        super().hideEvent(event)
        self._stop_arrow_pulse()

    def _start_arrow_pulse(self):
        """Start a soft, continuously-looping green 'breathing' background pulse
        on the two transfer-arrow buttons (Send '->:' / Get ':<-'), matching the
        SD Card tab's _start_transfer_idle_animation. The pulse rewrites each
        button's background colour on a QTimer (always visible, unlike a
        QGraphicsEffect, and it leaves the tiny arrow text untouched). Safe to
        call repeatedly; it restarts cleanly."""
        self._stop_arrow_pulse()

        # Triangle wave over (2*steps) ticks -> a smooth fade up and down. The
        # two buttons are offset by half a cycle so they breathe out of phase.
        steps = 22
        phase = {"n": 0}

        def _alpha_for(pos):
            pos %= (2 * steps)
            tri = pos / steps if pos <= steps else (2 * steps - pos) / steps
            return int(150 * tri)

        def _tick():
            phase["n"] = (phase["n"] + 1) % (2 * steps)
            for btn, off in ((self.btn_to_next, 0), (self.btn_to_local, steps)):
                a = _alpha_for(phase["n"] + off)
                try:
                    btn.setStyleSheet(
                        "QPushButton { "
                        f"background-color: rgba(46,204,113,{a}); "
                        f"border: 1px solid rgba(46,204,113,{min(a + 60, 255)}); "
                        "border-radius: 4px; }")
                except RuntimeError:
                    pass

        timer = QTimer(self)
        timer.setInterval(55)
        timer.timeout.connect(_tick)
        timer.start()
        self._arrow_pulse_timer = timer

    def _stop_arrow_pulse(self):
        """Stop the breathing pulse and restore the buttons' normal appearance."""
        timer = getattr(self, "_arrow_pulse_timer", None)
        if timer is not None:
            timer.stop()
            self._arrow_pulse_timer = None
        for btn in (self.btn_to_next, self.btn_to_local):
            try:
                btn.setStyleSheet("")
            except RuntimeError:
                pass

    # ==================================================================
    #  command queue  (counts toward the running operation, if any)
    # ==================================================================
    def _enqueue(self, cmd):
        # Every remote command except a plain refresh (ls) is enqueued here.
        # While an operation runs, refresh() is suppressed, so anything queued
        # during one is genuine operation work and counts toward its progress.
        if self._op_active:
            self._op_total += 1
        if not (self._op_detached or self._seat_off_show()):
            # The shared queue: the driven Next serves it. With one Next, or
            # as long as nobody shows another one mid-operation, this is the
            # only route there is.
            self._enqueue_raw(cmd)
            return
        # The operation carries on while another Next is on show (or this
        # is a later step of it, queued from one of its own reports): its
        # work goes to ITS seat's own queue, which that seat serves whether
        # it is driven or not - never to the shared one, where the Next now
        # on show would run it on its card.
        if self._enqueue_to(self._bag_key(), cmd):
            return
        # Nothing was sent (that Next left, or no targeted channel): the
        # command can never report, so it is counted now.
        self._log(f"Not sent, that Next is no longer on the line: "
                  f"{cmd[0] if cmd else ''}")
        if self._op_active:
            self._record_op_failure(ui_tr_now(
                "That Next is no longer on the line."))
            self._op_completed += 1

    # ==================================================================
    #  one operation per Next: the seat bags and their context
    # ==================================================================
    def _bag_key(self):
        """The seat the running code acts for: the context's while one is
        set (_in_seat), else the driven one."""
        ctx = self._seat_ctx
        return self._peer_active if ctx is _NO_SEAT else ctx

    def _cur_bag(self):
        """That seat's operation state (made on first use)."""
        key = self._bag_key()
        bag = self._seat_bags.get(key)
        if bag is None:
            bag = self._seat_bags[key] = _SeatBag()
        return bag

    def _in_seat(self, key, fn, *args):
        """Call ``fn(*args)`` with seat *key* as the context: every
        ``self._op_*`` / ``_precheck`` / ``_cut_jobs`` / ``_xnext`` it reads
        is that seat's. Strictly nested. Set ONLY while a worker report is
        dispatched (on_seat_event) and inside a timer that belongs to an
        operation (_op_timer)."""
        prev = self._seat_ctx
        self._seat_ctx = key
        try:
            return fn(*args)
        finally:
            self._seat_ctx = prev

    def _out_of_seat(self, fn, *args):
        """Call ``fn(*args)`` with NO seat context (= the driven seat),
        whatever context the caller runs in. For what belongs to the pane
        on show - a roster change, the panel - and for a modal dialog
        raised from a report: its event loop runs other handlers, which
        must not inherit the context of the report that raised it."""
        prev = self._seat_ctx
        self._seat_ctx = _NO_SEAT
        try:
            return fn(*args)
        finally:
            self._seat_ctx = prev

    def _in_bag(self, bag, fn, *args):
        """_in_seat for the seat that holds *bag* NOW (a bag can change key:
        the None bag of a roster-less start is re-keyed by the first roster).
        Nothing is called when the bag is gone - its seat left, or the
        server stopped."""
        for key, held in list(self._seat_bags.items()):
            if held is bag:
                return self._in_seat(key, fn, *args)
        return None

    def _op_timer(self, ms, fn, *args):
        """A timer that belongs to the CURRENT seat's operation: it fires in
        that seat's context, or not at all once the seat is gone."""
        bag = self._cur_bag()
        try:
            QTimer.singleShot(ms, self, lambda: self._in_bag(bag, fn, *args))
        except TypeError:
            # A PySide6 without the (ms, context, callable) overload.
            QTimer.singleShot(ms, lambda: self._in_bag(bag, fn, *args))

    def _seat_off_show(self):
        """True when the running code acts for a seat that is NOT the one
        the pane shows: it must then leave the pane alone (no listing, no
        free-space read, no move)."""
        ctx = self._seat_ctx
        return ctx is not _NO_SEAT and ctx != self._peer_active

    def _driven_bag(self):
        """The bag of the seat on show, or None when it has none yet."""
        return self._seat_bags.get(self._peer_active)

    def _seat_on_line(self, sid):
        return any(s == sid for s, _addr in self._peer_map)

    def _seat_text(self, key):
        """How to name seat *key* in a toast or a log line - also just after
        it left the roster."""
        return (self._machine_text_for(key)
                or self._gone_labels.get(key) or "?")

    def any_op_active(self):
        """True when ANY seat has an operation running (the quiet staging
        downloads of a drag do not count)."""
        return any(bag._op_active and not bag._op_quiet_ui
                   for bag in self._seat_bags.values())

    def seat_busy(self, sid=None):
        """True when that seat's (None = the driven one's) operation is
        running, or its paste check is pending."""
        sid = self._peer_active if sid is None else sid
        bag = self._seat_bags.get(sid)
        return ((bag is not None and (bag._op_active
                                      or bag._precheck is not None))
                or self._seat_claimed(sid))

    def can_show_another(self):
        """Whether the pane may show another Next right now: yes when the
        one on show is idle, or when what it runs carries on without the
        pane (_request_machine's own rule, for a caller that wants to know
        before it asks - the gallery sends' picker)."""
        bag = self._driven_bag()
        if bag is None:
            return True
        if bag._precheck is not None:
            return False
        if not bag._op_active:
            return True
        return (bag._op_detachable and not bag._op_quiet_ui
                and bag._xnext is None and self._detach_raw is not None)

    def _seat_claimed(self, sid):
        """True while ANOTHER Next's paste is fetching from seat *sid*
        (_xnext: the paste is an operation of the Next pasted into, its
        gets run on this one). That seat is at work too: its reports are
        the paste's (on_seat_event), so nothing else may be started on it,
        and an update or a Disconnect would end the paste."""
        for key, bag in self._seat_bags.items():
            job = bag._xnext
            if (key != sid and job is not None and bag._op_active
                    and job.get("src_sid") == sid):
                return True
        return False

    def _seat_op_running(self, sid):
        bag = self._seat_bags.get(sid)
        return ((bag is not None and bag._op_active)
                or self._seat_claimed(sid))

    def op_blocked(self):
        """True while the Next pane's working widgets are blocked by the
        operation of the Next on show."""
        return self._block_on

    def _block_wanted(self):
        bag = self._driven_bag()
        return (bag is not None and bag._op_active
                and not bag._op_quiet_ui)

    def _apply_next_enabled(self):
        """THE place the Next pane's working widgets are enabled or not, so
        the block and the sites that enable them can never disagree: each
        widget gets what its own rule says, AND nothing while an operation
        runs on the Next on show.

        Blocked: the listing, the path box, New Folder / Rename / Delete,
        Up, Refresh, the drive list, + Drive, Disconnect and the two
        transfer arrows. Never: the machine list, its name button, the
        session tabs, the panel, the local pane, the filter boxes - which
        is what lets the user show another Next meanwhile."""
        blocked = self._block_wanted()
        on = bool(self._connected) and not blocked
        working = (self.btn_to_next, self.btn_to_local, self.btn_new_folder,
                   self.btn_rename, self.btn_delete, self.next_view,
                   self.next_path_edit, self.btn_disconnect)
        if blocked and not self._block_on:
            # A widget about to be greyed holds the keyboard focus: Qt
            # would hand it to the next one in the tab order, which is the
            # machine list - where the next arrow key shows another Next
            # (reported in review). The focus is taken off instead, and
            # given back when the block lifts (below).
            held = QApplication.focusWidget()
            if held is not None and any(
                    held is w or w.isAncestorOf(held)
                    for w in working + (self._next_up_btn,
                                        self._next_refresh_btn,
                                        self.next_drive_combo,
                                        self.next_drive_add)):
                self._block_focus_back = held
                held.clearFocus()
        for w in working:
            w.setEnabled(on)
        self._next_up_btn.setEnabled(not blocked)
        self._next_refresh_btn.setEnabled(not blocked)
        self.next_drive_combo.setEnabled(on and self._drive_combo_on)
        self.next_drive_add.setEnabled(on and bool(self._drives))
        if self._block_on and not blocked:
            back, self._block_focus_back = self._block_focus_back, None
            held = QApplication.focusWidget()
            panel = getattr(self, "op_panel", None)
            if back is not None and (held is None or (
                    panel is not None
                    and (held is panel or panel.isAncestorOf(held)))):
                # Nobody took the focus meanwhile (or only the panel did):
                # a keyboard user is back where they were.
                try:
                    if back.isEnabled() and not back.isHidden():
                        back.setFocus(Qt.FocusReason.OtherFocusReason)
                except RuntimeError:
                    pass                        # that widget is gone
        self._block_on = blocked

    def _sync_op_ui(self):
        """Make the view match the Next on show: the block and the panel
        for ITS operation, or neither. Called at an operation's start and
        end, after every baton move or roster change, and wherever the
        Next-pane widgets are (re)enabled."""
        if getattr(self, "op_panel", None) is None:
            return                         # still being built
        self._apply_next_enabled()
        bag = self._driven_bag()
        busy = self._block_on
        panel = self.op_panel
        if busy and (bag._op_panel_armed
                     or time.monotonic() - bag._op_t0 > 0.25):
            if self._panel_bag is not bag or panel.isHidden():
                self._out_of_seat(self._render_op_panel, bag)
        elif not busy or self._panel_bag is not bag:
            self._panel_bag = None
            if not panel.isHidden():
                # (The focus the panel held went back where the block took
                # it from: _apply_next_enabled, just above.)
                panel.hide()
        self._refresh_tab_busy()

    def _render_op_panel(self, bag):
        """Show the panel for the operation of the Next on show, from what
        its bag holds - at first (the 250 ms timer), or again after another
        Next's operation, or none, was on show."""
        panel = self.op_panel
        bag._op_panel_armed = True
        self._panel_bag = bag
        panel.reset(bag._op_title, cancellable=bag._op_cancellable,
                    esc_asks=bag._op_cancellable)
        panel.set_progress(0 if bag._op_determinate else -1)
        if not bag._op_status:
            bag._op_status = "Transfer/Operation in progress…"
        panel.set_status(bag._op_status)
        if bag._op_cancelled:
            panel.set_cancelled(bag._op_note)
        if panel.isHidden():
            # Escape and its Y / N answers are key presses, so the panel
            # takes the focus as the modal dialog did - but only the focus
            # the block took off the Next pane (_apply_next_enabled), and
            # only while nobody else holds it: never from the local list,
            # which stays in use, nor from a box the user is typing in.
            panel.show()
            if (self._block_focus_back is not None
                    and QApplication.focusWidget() is None
                    and self.window().isActiveWindow()):
                panel.setFocus(Qt.FocusReason.OtherFocusReason)
        self._update_op_progress()

    def _set_op_status(self, text):
        """The status line of the current seat's operation: kept in its bag
        (to render it again) and written to the panel when it is the one on
        show."""
        self._op_status = text
        dlg = self._op_dialog
        if dlg is not None:
            dlg.set_status(text)

    @property
    def _op_dialog(self):
        """The panel, when it is rendering the CURRENT seat's operation and
        that seat is the one on show; else None - so no caller can write
        one Next's progress into the panel while another Next is shown.
        Assigning None disarms it."""
        bag = self._cur_bag()
        if (bag._op_panel_armed and self._panel_bag is bag
                and self._bag_key() == self._peer_active):
            return self.op_panel
        return None

    @_op_dialog.setter
    def _op_dialog(self, _value):
        bag = self._cur_bag()
        bag._op_panel_armed = False
        if self._panel_bag is bag:
            self._panel_bag = None

    def _op_busy_value(self):
        """The current seat's operation as a session tab shows it: None
        (idle), -1 (busy, no figure) or its percentage."""
        if not self._op_active or self._op_quiet_ui:
            return None
        if self._op_file is not None and self._op_total <= 1:
            _name, done, total = self._op_file
            return min(100, int(100 * done / total)) if total > 0 else -1
        pct = self._op_hb_percent()
        if pct is not None:
            return pct
        if not self._op_determinate or self._op_total <= 0:
            return -1
        return int(100 * self._op_completed / self._op_total)

    def _refresh_tab_busy(self, sid=None):
        """Put each session tab's busy line (one seat's, or all) in step
        with its seat's operation."""
        tabs = getattr(self, "_session_tab_by_sid", None) or {}
        for key, tab in tabs.items():
            if sid is not None and key != sid:
                continue
            value = (self._in_seat(key, self._op_busy_value)
                     if key in self._seat_bags else None)
            if value is None and self._seat_claimed(key):
                value = -1          # the source of another Next's paste
            try:
                tab.set_busy(value)
            except RuntimeError:
                pass

    # ==================================================================
    #  operation progress / blocking / cancel
    # ==================================================================
    def _run_op(self, title, enqueue_fn, determinate=True, toast_mkdir_fail=False,
                on_done=None, quiet_failures=False,
                bytes_total=0, files_total=0, quiet_ui=False,
                detachable=False, cancellable=True):
        """Run a batch of remote commands as one operation of the Next on
        show.

        ``enqueue_fn`` queues the commands (via _enqueue). The Next pane's
        working widgets are blocked and, after a short delay, the progress
        panel appears under the listing; both are lifted once every queued
        command has reported back. Nothing is modal: the local pane, the
        session tabs and the rest of the app stay usable.
        ``toast_mkdir_fail`` opts a single deliberate mkdir (New Folder)
        into failure toasts. ``on_done`` (optional) is called on the UI
        thread when the operation ends, as ``on_done(ok, failures)`` — see
        _end_operation.

        ``detachable``: the operation may carry on while ANOTHER Next is on
        show (_request_machine) - true for the plain transfers, moves,
        deletes, renames and copies, whose every later step is queued from
        their own reports; false for the chains that read the pane at a
        later stage (the paste check, a paste between Nexts, the remote zip
        and unzip, an emulator start, a size measure). ``cancellable``
        False gives the panel no Cancel button (rcpy: a copy made ON the
        Next cannot be stopped). ``quiet_failures`` keeps failures out of
        the end-of-op toast (the paste precheck treats a failed rfsize as
        "size unknown", not something to alarm about).
        ``bytes_total``/``files_total`` (from that precheck) arm the
        heartbeat-driven progress percentage — see on_op_progress.
        ``quiet_ui`` runs the operation WITHOUT the block and without the
        panel (the drag staging download: the drag gesture and both panes
        must stay alive while it runs). The queue accounting is unchanged,
        and it stays safe with the pane enabled because every user entry
        point either goes through this method's no-nesting guard or through
        refresh(), which no-ops during an op.
        """
        if (self._op_active or not self._connected
                or self._precheck is not None or self._seat_off_show()
                or self._seat_claimed(self._bag_key())):
            # Never nest, never start without a live server (with no queue the
            # commands would silently vanish and the op could never end), and
            # never start while a paste precheck is still waiting for its
            # free-space reply — its evaluation launches the rcpy op itself.
            # (The precheck's own stage-1 op sets _precheck inside enqueue_fn,
            # after this guard has passed.) And only ever for the Next on
            # show: what an operation queues is built from the pane's folder.
            return
        self._op_active = True
        self._op_total = 0
        self._op_completed = 0
        self._op_cancelled = False
        self._op_determinate = determinate
        self._op_title = title
        self._op_dialog = None
        self._op_failures = []
        self._op_toast_mkdir = toast_mkdir_fail
        self._op_on_done = on_done
        self._op_quiet_failures = quiet_failures
        self._op_quiet_ui = quiet_ui
        self._op_bytes_total = int(bytes_total or 0)
        self._op_files_total = int(files_total or 0)
        self._op_bytes_est = 0
        self._op_files_seen = 0
        self._op_last_name = ""
        self._op_file = None             # (name, done, total) of the file moving
        self._op_file_name = None
        self._op_cancel_mark = 0
        self._op_sid = self._bag_key()
        self._op_detachable = bool(detachable) and not quiet_ui
        self._op_detached = False
        self._op_cancellable = bool(cancellable)
        self._op_status = ""
        self._op_note = None
        self._op_interrupted = False
        self._op_t0 = time.monotonic()
        self._op_seq += 1
        self._view = None
        if not quiet_ui:
            # Any real operation may WRITE what a cached drag stage holds
            # pre-write copies of, so the reuse cache dies with the op start.
            self._invalidate_drag_stage()
            self._sync_op_ui()           # block this Next's pane
            # Delay the panel so instant operations (a quick mkdir/rename)
            # don't flash it on screen.
            QTimer.singleShot(250, self._show_op_dialog_if_running)
        enqueue_fn()
        if self._op_active and self._op_completed >= self._op_total:
            self._end_operation()        # nothing actually queued
        elif not quiet_ui:
            # A paste fetching from ANOTHER Next names its source seat only
            # now (_xnext_begin, inside enqueue_fn): that tab is busy too.
            self._refresh_tab_busy()

    def _busy_refused(self):
        """True when an operation (or the paste precheck) is still running
        on the Next on show — the caller must then do NOTHING and return.
        The local pane and the menus stay usable while one runs, so user
        actions arrive mid-op; _run_op would refuse those silently, so this
        guard says why up front — BEFORE a confirm dialog is shown, a cut
        clipboard is consumed, or a drop is accepted."""
        if (self._op_active or self._precheck is not None
                or self._seat_claimed(self._bag_key())):
            self._log("Busy - another operation is still running; "
                      "try again when it finishes.")
            return True
        return False

    def _show_op_dialog_if_running(self):
        """Show the progress panel for the operation of the Next on show,
        if one is running and it is not shown yet (the 250 ms timer of
        _run_op; the name dates from the modal dialog the panel replaced)."""
        self._out_of_seat(self._arm_op_panel)

    def _arm_op_panel(self):
        # _op_quiet_ui also guards a stale timer here: a fast NON-quiet op can
        # end and a quiet one start inside the same 250 ms window.
        if (not self._op_active or self._op_dialog is not None
                or self._op_quiet_ui):
            return
        self._render_op_panel(self._cur_bag())
        self._sync_op_ui()

    def _op_step_done(self, label=None):
        """One queued command reported back (success or failure)."""
        if not self._op_active:
            return
        self._op_completed += 1
        if label:
            self._set_op_status(f"Transfer/Operation in progress…\n{label}")
        self._update_op_progress()
        if self._op_completed >= self._op_total:
            self._end_operation()

    def _op_hb_percent(self):
        """Heartbeat-driven percentage, or None when the op isn't armed with
        precheck totals. The max of three estimators — 64 KB per in-file
        keepalive vs total bytes (right for a few big files), files started vs
        total files (right for many small files), commands completed vs queued
        (a coarse floor) — capped at 99 until the op really ends."""
        if not (self._op_bytes_total or self._op_files_total):
            return None
        bp = (100 * self._op_bytes_est // self._op_bytes_total) \
            if self._op_bytes_total else 0
        fp = (100 * self._op_files_seen // self._op_files_total) \
            if self._op_files_total else 0
        cp = (100 * self._op_completed // self._op_total) if self._op_total else 0
        return min(99, max(bp, fp, cp))

    def on_op_progress(self, op, name):
        """A 'D' heartbeat arrived while a long command runs (rcpy: named =
        one file copy starting, empty = 64 KB copied inside the current file;
        rfsize: named = the directory now being scanned). Drives the progress
        panel instead of leaving the bar at 0% for the whole copy."""
        if not self._op_active:
            return
        if name:
            self._op_files_seen += 1
            self._op_last_name = name
            self._set_op_status(f"{self._op_title}\n{name}")
        else:
            self._op_bytes_est += 65536
        self._update_op_progress()

    def on_xfer_progress(self, kind, path, done, total):
        """How far the file a put or get is moving has got (9.7.73, the
        worker's xfer_progress): the progress dialog's per-file figure.

        One command (one file): the dialog's ONE bar is this figure. More
        than one: a second bar appears above the batch's own. A get whose
        listener does not say the size (every one before .sync5 5.9.18)
        takes it from the listing on show when the file is in it; failing
        that the bar is busy and the bytes received are written out."""
        if not self._op_active or getattr(self, "_op_quiet_ui", False):
            return
        try:
            done, total = int(done or 0), int(total or 0)
        except (TypeError, ValueError):
            return
        path = str(path or "").replace("\\", "/")
        if total <= 0 and kind == "get":
            total = self._listed_size(path)
        name = posixpath.basename(path.rstrip("/")) or path
        self._op_file = (name, done, total)
        if name != self._op_file_name or total <= 0:
            self._set_op_status(
                f"{self._op_title}\n{name}" if total > 0 else
                f"{self._op_title}\n{name}  —  {_human_size(done)}")
        self._op_file_name = name
        self._update_op_progress()

    def _listed_size(self, path):
        """The size the Next listing on show gives for the file at *path*,
        or 0 when it is not a file of the folder on show - or when the
        listing on show is another Next's."""
        if self._seat_off_show():
            return 0
        want = str(path or "").replace("\\", "/").rstrip("/").lower()
        base = self._cwd_base().lower()
        for is_dir, size, name in self._next_entries:
            if not is_dir and (base + str(name).lower()) == want:
                try:
                    return max(0, int(size))
                except (TypeError, ValueError):
                    return 0
        return 0

    def _update_op_progress(self):
        # This seat's session tab follows its operation whether or not the
        # panel is showing it.
        self._refresh_tab_busy(self._bag_key())
        if self._op_dialog is None:
            return
        if self._op_file is not None:
            _name, done, total = self._op_file
            fpct = min(100, int(100 * done / total)) if total > 0 else -1
            ftext = (f"%p%   {_human_size(done)} / {_human_size(total)}"
                     if total > 0 else None)
            if self._op_total <= 1:
                # One file: one bar, and it is the file's own progress.
                self._op_dialog.set_file_progress(None)
                self._op_dialog.set_progress(fpct)
                self._op_dialog.set_bar_text(ftext)
                return
            self._op_dialog.set_file_progress(fpct, ftext)
        pct = self._op_hb_percent()
        if pct is not None:
            self._op_dialog.set_progress(pct)
            return
        if not self._op_determinate:
            return
        if self._op_total > 0:
            self._op_dialog.set_progress(
                int(100 * self._op_completed / self._op_total))

    def _on_op_cancel_clicked(self):
        # The panel's Cancel button (and Escape's Yes): the operation of the
        # Next on show. An operation that cannot be cancelled (rcpy: a copy
        # made ON the Next) has no button, and this does nothing for it.
        self._out_of_seat(self._cancel_shown_op)

    def _cancel_shown_op(self):
        if self._op_active and self._op_cancellable:
            self._on_op_cancel()

    def _drain_op_queue(self):
        """Drop what the current seat's operation still has queued and
        answer how many commands that was (they will never report)."""
        if self._op_detached:
            # Its work is on its seat's own queue: only that is dropped,
            # never the shared queue - by now another Next's operation may
            # be queued there.
            if self._drain_to_raw is None:
                return 0
            try:
                return int(self._drain_to_raw(self._bag_key()) or 0)
            except Exception:                   # noqa: BLE001
                logging.exception("Remote explorer: drain_to hook failed")
                return 0
        if self._seat_off_show():
            # Not detached and not on show (a paste between Nexts whose
            # destination lost the baton): nothing of it is on the shared
            # queue, which belongs to the Next on show now.
            return 0
        return int((self._drain_raw() if self._drain_raw else 0) or 0)

    def _on_op_cancel(self):
        # Stop after the current file: drop everything still queued (the in-flight
        # transfer finishes on its own so nothing is left half-written), and don't
        # delete any further move sources.
        # Acts on the CURRENT seat's operation: the one on show for the
        # panel's button, the reporting seat's for a BREAK on that Next.
        if not self._op_active or self._op_cancelled:
            return
        self._op_cancelled = True
        drained = self._drain_op_queue()
        # ...and the transfer in flight is ended, not waited for (9.7.73).
        # After the drain, so nothing queued can start in its place.
        stopping = self._cancel_transfer_in_flight()
        # Drained commands will never report back, so count them as done.
        # So are the gets a paste from another Next had not sent yet
        # (9.7.61): one is out at a time, the rest sit in no queue at all.
        self._op_completed += int(drained or 0) + self._xnext_drop_pending()
        self._cut_jobs.clear()
        # The dialog froze its status at a bare "Cancelling…" when the button
        # was pressed (set_status is muted once cancelled), so spell out WHAT
        # is happening. With the hook: the file in flight is stopped where it
        # is and what was written of it removed. Without it (no server-side
        # support wired): the old wait, so nothing lands half-written.
        if stopping:
            self._log("Cancelling remote operation — stopping the transfer "
                      "in flight…")
            note = ui_tr_now(
                "Cancelling — stopping the transfer in flight; a file cut "
                "short is removed, never left half written…")
        else:
            self._log("Cancelling remote operation after the current transfer…")
            note = ui_tr_now(
                "Cancelling — will stop once the current file has finished "
                "transferring, to avoid file corruption…")
        # Kept in the bag as well: the panel is rendered again from it when
        # this Next comes back on show mid-cancel.
        self._op_note = note
        if self._op_dialog is not None:
            self._op_dialog.set_cancelled(note)
        # If nothing was in flight, we're already finished.
        if self._op_completed >= self._op_total:
            self._end_operation()
            return
        # 9.7.12: "waits for the in-flight transfer" USED TO MEAN FOREVER.
        # Waiting is right — a half-written file on the card is worse than a
        # slow cancel — but only while the Next is still answering. A Next
        # that has stopped talking mid-put (the 5.9.2 flush_uart_hard hang:
        # the machine sat draining its UART, polled nothing and ignored
        # BREAK) never reports that put done, so _op_completed never reached
        # _op_total and the operation, the Next pane's overlay and the
        # progress dialog were all wedged until the app was killed. The
        # worker gives up on a silent peer after PEER_SILENCE_LIMIT and ends
        # the session, which does end the op — 45 s when this was written,
        # 400 s at 9.7.18 (paired with ZX Next Remote 1.2.0's guard) and
        # 620 s since 9.7.24 (to outlast one relayed bridge op); a
        # QLNextRemote seat has its own QLNR_PEER_SILENCE_LIMIT, 120 s since
        # 9.7.45, and a Next dialing from another machine
        # NEXT_PEER_SILENCE_LIMIT, 120 s since 9.7.47. All sit above this
        # grace, so it fires FIRST and is what
        # releases the UI; the worker's verdict follows later. Cancel is
        # bounded either way: ask, wait, and if nothing has moved, let go.
        self._op_cancel_mark = self._op_completed
        # Bound to THIS seat's operation: by the time it fires another Next
        # may be on show, with an operation of its own.
        self._op_timer(RE_CANCEL_GRACE_MS, self._op_cancel_timeout,
                       self._op_seq)

    def _op_cancel_timeout(self, seq=None):
        """The cancel grace period expired: stop WAITING (9.7.12).

        What this measures is deliberately modest, and the wording has to
        match it. ``_op_completed`` counts finished COMMANDS, not bytes
        (_op_step_done is the only thing that raises it), so a single large
        file is one command and shows no progress until it lands. This timer
        therefore cannot tell "the Next died" from "this file is just big" —
        and it does not need to, because it does not abort anything:
        _end_operation only releases the UI (dialog, overlay, panes). A put
        already in flight keeps running in the worker and normally still
        lands; a genuinely dead peer is caught separately by the worker's
        PEER_SILENCE_LIMIT (620 s since 9.7.24; a QLNextRemote seat's
        QLNR_PEER_SILENCE_LIMIT is 120 s since 9.7.45, a Next dialing from
        another machine's NEXT_PEER_SILENCE_LIMIT 120 s since 9.7.47 — all
        later than this timer, by design), which ends the session and the
        operation with it.

        So: no claim about WHY, and no claim that the file was lost."""
        if not self._op_active or not self._op_cancelled:
            return
        if seq is not None and seq != self._op_seq:
            # Armed for an EARLIER operation of this seat, which ended in
            # time: the one running now has its own timer.
            return
        if self._op_completed > getattr(self, "_op_cancel_mark", 0):
            # Something finished since the cancel: the batch is still landing
            # files, so leave it alone and look again later.
            self._op_cancel_mark = self._op_completed
            self._op_timer(RE_CANCEL_GRACE_MS, self._op_cancel_timeout,
                           self._op_seq)
            return
        self._log(ui_tr_now(
            "Cancelled: stopped waiting for the transfer in flight after "
            "{seconds}s. It was not aborted — if the Next is still "
            "answering it will finish on its own. Refresh the Next pane to "
            "check.").format(seconds=int(RE_CANCEL_GRACE_MS / 1000)))
        self._end_operation()

    def eventFilter(self, obj, event):
        # Keep the idle-details overlay covering the Next pane through
        # resizes / splitter drags.
        if (obj is getattr(self, "next_container", None)
                and event.type() == QEvent.Type.Resize):
            if self._idle_info_overlay is not None:
                self._idle_info_overlay.setGeometry(self.next_container.rect())
        return super().eventFilter(obj, event)

    def _end_operation(self):
        """The CURRENT seat's operation is over (every command reported, a
        cancel ran out, or its Next left). Runs in that seat's context: the
        seat on show for most, a benched one for an operation that carried
        on while another Next was shown."""
        key = self._bag_key()
        on_show = not self._seat_off_show()
        title = self._op_title
        cancelled = self._op_cancelled
        interrupted = self._op_interrupted
        quiet_ui = self._op_quiet_ui
        detachable = self._op_detachable
        self._op_active = False
        self._op_detached = False
        self._op_detachable = False
        self._op_interrupted = False
        self._op_dialog = None           # disarm the panel for this seat
        self._op_status = ""
        self._op_note = None
        self._view = None
        # The block and the panel follow the Next on show: lifted when this
        # was its operation, untouched when it was another Next's.
        self._sync_op_ui()
        machine = "" if on_show else self._seat_text(key)
        # Tell the user about any Next-side failures this operation hit (one toast
        # for the whole batch). A user cancel is expected, so don't cry failure.
        fails, self._op_failures = self._op_failures, []
        if fails and not cancelled and not self._op_quiet_failures:
            self._toast_failures(fails, machine)
        # An operation that ends while ANOTHER Next is on show has no panel
        # to announce it, so the outcome arrives as a toast naming its
        # machine (failures already toasted red above).
        if not on_show and not cancelled and not quiet_ui:
            if interrupted:
                self._on_toast(
                    "⚠  Operation interrupted",
                    ui_tr_now("{machine}: the connection ended before "
                              "{operation} finished.").format(
                                  machine=machine, operation=title),
                    "red")
            elif not fails:
                self._on_toast(
                    "✅  Operation finished on another Next",
                    ui_tr_now("{machine}: {operation} - finished.").format(
                        machine=machine, operation=title),
                    "green")
        # Report the batch outcome to an interested caller (see send_local_paths).
        # ok requires every queued command to have reported back with no failure
        # and no cancel; a mid-batch disconnect ends the op early with
        # _connected already False, so it can never masquerade as success.
        # Nor can an operation whose Next left, or one that was not built to
        # carry on unseen and ended while another Next was on show: its next
        # stage would read that other Next's pane.
        cb, self._op_on_done = getattr(self, "_op_on_done", None), None
        if cb is not None:
            ok = (self._connected and not interrupted and not cancelled
                  and not fails and (on_show or detachable)
                  and self._op_completed >= self._op_total)
            try:
                cb(ok, fails)
            except Exception:
                pass
        if on_show:
            # One listing now that the batch is done (suppressed during the op).
            self.refresh()
            # Transfers/deletes changed the drive's fill level: re-read it so the
            # free-space figure in the path label stays honest.
            self._query_free()

    # ==================================================================
    #  failure reporting  (toast the user, with context)
    # ==================================================================
    def _record_op_failure(self, desc):
        """Note one failed command during the running operation (deduped, capped),
        to be toasted as a summary when the operation ends."""
        if desc and desc not in self._op_failures and len(self._op_failures) < 100:
            self._op_failures.append(desc)

    def _toast_failures(self, fails, machine=""):
        """Toast a summary of the failures collected during an operation.
        *machine* names the Next, for an operation that ended while another
        one was on show."""
        shown = fails[:5]
        body = "\n".join(shown)
        if len(fails) > len(shown):
            body += "\n" + ui_tr_now("…and {n} more").format(
                n=len(fails) - len(shown))
        if machine:
            body = f"{machine}\n{body}"
        title = ("A Next operation failed" if len(fails) == 1
                 else ui_tr_now("{n} Next operations failed").format(
                     n=len(fails)))
        self._on_toast(title, body, "red")

    # ==================================================================
    #  connection state
    # ==================================================================
    def _idle_status_text(self):
        if self._idle_status_provider is not None:
            try:
                text = self._idle_status_provider()
                if text:
                    return text
            except Exception:
                pass
        return "Next: (waiting for .sync5 …)"

    def set_idle_status_provider(self, provider):
        """Install the host's disconnected-state status callable (0-arg,
        returns the full "Next: …" text) and apply it right away."""
        self._idle_status_provider = provider
        self.refresh_idle_status()

    def set_idle_details_provider(self, provider):
        """Install the host's disconnected-state DETAILS callable (0-arg,
        returns the multi-line host/IP block for the empty Next pane, "" for
        none) and apply it right away."""
        self._idle_details_provider = provider
        self._update_idle_info_overlay()

    def _update_idle_info_overlay(self):
        """Show the idle-details text over the (empty, disabled) Next pane
        while disconnected — on the animated 8-bit starfield
        (IdleStarfieldOverlay); remove it when connected or without text."""
        text = ""
        if not self._connected and self._idle_details_provider is not None:
            try:
                text = self._idle_details_provider() or ""
            except Exception:
                text = ""
        if not text:
            if self._idle_info_overlay is not None:
                self._idle_info_overlay.deleteLater()
                self._idle_info_overlay = None
            return
        if self._idle_info_overlay is None:
            ov = IdleStarfieldOverlay(self.next_container)
            ov.set_label_stylesheet(self._idle_info_stylesheet())
            ov.setGeometry(self.next_container.rect())
            ov.show()
            ov.raise_()
            self._idle_info_overlay = ov
        self._idle_info_overlay.setText(text)

    def _idle_info_stylesheet(self):
        return ("QLabel { background: transparent;"
                f" color: {self._idle_info_color};"
                " font-family: Consolas, 'Courier New', monospace;"
                f" font-size: {self._idle_info_pt}pt; }}")

    def set_idle_details_style(self, color=None, point_size=None):
        """Restyle the idle-details overlay (the host pushes the retro-log
        Consolas colour and font-size settings here, live)."""
        if color:
            self._idle_info_color = color
        if point_size:
            self._idle_info_pt = int(point_size)
        if self._idle_info_overlay is not None:
            self._idle_info_overlay.set_label_stylesheet(
                self._idle_info_stylesheet())

    def refresh_idle_status(self):
        """Re-evaluate the idle status (host state changed: sync root set,
        server started/stopped). No-op while connected."""
        if not self._connected:
            self.next_path_label.setText(self._idle_status_text())
        self._update_idle_info_overlay()

    def _set_connected(self, on):
        self._connected = on
        # Any connection transition invalidates the drag-stage reuse cache:
        # after a disconnect/reconnect (or the multi-Next baton move, which
        # is _set_connected(False) + on_connected) the same remote path can
        # name DIFFERENT content — even another machine's SD card.
        self._invalidate_drag_stage()
        if not on:
            self.next_model.removeRows(0, self.next_model.rowCount())
            self.next_path_label.setText(self._idle_status_text())
            self.next_path_label.setToolTip("")
            self.next_path_edit.setText("")
            self.next_path_edit.setModified(False)
            self._free_space.clear()   # a reconnect re-reads it
            self._drives = []
            self._default_drive = ""
            self._parked_dir = None
            self._resume_pending = None
            self._resume_try = None
            self._invalid_drives = set()
            self._drive_combo_on = False
            self._drive_combo_guard = True
            try:
                self.next_drive_combo.clear()
            finally:
                self._drive_combo_guard = False
        # The pane's working widgets: enabled while connected - and not
        # while an operation runs on the Next on show, which a baton move
        # back to a busy Next reaches through here (_apply_next_enabled).
        self._sync_op_ui()
        self._update_idle_info_overlay()

    # ---- worker signal slots (UI thread) ------------------------------
    def _active_addr(self):
        """The ACTIVE peer's address, from the worker's roster (multi-Next).
        None while no roster arrived — the worker emits the roster before
        connected, so on_connected always has it."""
        for _sid, _addr in self._peer_map:
            if _sid == self._peer_active:
                return _addr
        return None

    def _seat_slot_table(self):
        """The worker's report names -> the slot each one is for. Built
        once; the slots themselves stay public (the tests, and a host that
        wires the per-report signals, call them directly)."""
        table = getattr(self, "_seat_slots", None)
        if table is None:
            table = self._seat_slots = {
                "listing": self.on_listing,
                "ls_failed": self.on_ls_failed,
                "got": self.on_got,
                "put_done": self.on_put_done,
                "op_done": self.on_op_done,
                "os_protected": self.on_os_protected,
                "invalid_drive": self.on_invalid_drive,
                "next_aborted": self.on_next_aborted,
                "xfer_progress": self.on_xfer_progress,
                "drives": self.on_drives,
                "free_space": self.on_free_space,
                "ident": self.on_ident,
                "seat_ident": self.on_seat_ident,
                "fsize": self.on_fsize,
                "op_progress": self.on_op_progress,
                "marked": self.on_marked,
                "error": self.on_error,
            }
        return table

    def on_seat_event(self, sid, name, args):
        """ONE report of the worker, with the seat it comes from (the
        worker's seat_event): *name* is the report's signal name, *args*
        its arguments, *sid* the seat - None for one that names no seat.

        This is where several Nexts at work are told apart. A report about
        an OPERATION (a put landed, a step done, an error...) is handed to
        its slot in the context of the seat it came from, so it counts
        toward THAT seat's operation - whichever Next the pane shows. A
        report about the VIEW (a listing, the drives, the free space, the
        ident) is the pane's: it is taken from the Next on show and dropped
        from any other, since a late answer from the Next the pane just
        left must not be adopted by the pane now showing another one."""
        slot = self._seat_slot_table().get(name)
        if slot is None:
            return None
        args = tuple(args or ())
        if sid is None or self._peer_active is None or name == "seat_ident":
            # No particular seat (or no roster yet): the driven one's, as
            # the plain signals always meant. seat_ident names its seat in
            # its own arguments.
            return self._out_of_seat(slot, *args)
        if name in _SEAT_VIEW_EVENTS:
            if sid != self._peer_active:
                return None
            return self._out_of_seat(slot, *args)
        key = sid
        for other, bag in self._seat_bags.items():
            job = bag._xnext
            if (other != sid and job is not None
                    and job.get("src_sid") == sid):
                # A paste between Nexts runs as an operation of the Next
                # pasted INTO, with its gets on this seat: what this seat
                # reports meanwhile is that paste's.
                key = other
                break
        fresh = key not in self._seat_bags
        try:
            return self._in_seat(key, slot, *args)
        finally:
            if fresh and not self._seat_on_line(key):
                # A last word from a seat that already left: no bag is
                # kept for it.
                self._seat_bags.pop(key, None)

    def on_connected(self):
        self._set_connected(True)
        # Jump straight back to the folder we were last browsing. Per-machine
        # first (9.5.14): THIS Next's remembered folder — keyed by its
        # address, fed by the host — wins; the generic last-folder covers a
        # machine never seen before. If the folder is gone, the listing
        # fails and on_ls_failed() drops us back to the root.
        _addr = self._active_addr()
        _saved = (self._remote_cwd_for(_addr)
                  if (_addr and self._remote_cwd_for) else None)
        self._cwd = _saved or self._remote_start_dir or "/"
        # A folder on any drive but C: is NEVER listed at connect: a second
        # SD card (a KS3's D:) or an extra reader can be gone since the last
        # connection, and opening a path on a missing drive hangs the Next.
        # The pane starts on C: and keeps the folder for the drive combo,
        # for this connection only (the C: start is what gets remembered):
        # picking that drive - the user saying it is there - goes back to it.
        #
        # 9.7.69: the Next is asked for its drives FIRST and nothing is
        # listed until it has answered (on_drives -> _resume_after_drives).
        # A drive the Next reports is tried: the folder if it is still
        # there, C:/ if it is not (on_ls_failed) or if the Next refuses
        # the drive (on_invalid_drive, a .sync5 dot 5.9.16+). A drive it
        # does not report is never touched: the pane starts on C:/ and the
        # folder is parked for the drive combo, as since 9.7.66.
        self._parked_dir = None
        self._resume_pending = None
        self._resume_try = None
        self._invalid_drives = set()
        _drv = _re_drive_of(self._cwd)
        if _drv and _drv != "C":
            self._resume_pending = _norm_remote_dir(self._cwd)
            self._cwd = RE_SAFE_START_DIR
        # Ask which drives are mounted (dot v5.1+) before the first listing so
        # the drive switcher fills in as the pane appears. RAW on purpose (the
        # _query_free rule): its reply emits no op_done, so counting it while
        # an operation runs — reachable since quiet staging ops stopped
        # disabling the panes, e.g. the multi-Next baton moving here mid-drag
        # — would leave the operation one step short FOREVER.
        # Who is serving, and which build? BEFORE drives/ls/free, so the
        # top bar can name the machine while the listing still loads. RAW
        # for the same op_done rule as drives; an old listener answers
        # nothing and the pane simply shows no version (the worker
        # degrades, never kills the session).
        self._enqueue_raw(("version",))
        self._enqueue_raw(("drives",))
        if self._resume_pending is None:
            self.refresh()

    def _resume_after_drives(self):
        """The drives answer of a (re)connection whose remembered folder is
        on a drive other than C: (9.7.69). Reported -> list the folder;
        not reported (or no answer at all: a listener too old for the
        command) -> start on C:/ and park the folder for the drive combo."""
        target = self._resume_pending
        self._resume_pending = None
        if not target or not self._connected:
            return
        drive = _re_drive_of(target)
        if drive in (self._drives or []):
            self._log(f"Drive {drive}: is there - going back to {target}.")
            self._resume_try = target
            self._cwd = target
        else:
            self._parked_dir = target
            self._cwd = RE_SAFE_START_DIR
            self._log(f"Last folder was {target}: the Next does not report "
                      f"drive {drive}:, so the pane starts on C:. Pick "
                      f"{drive} in the drive list to go back to it.")
            self._on_toast(
                "Folder not restored",
                ui_tr_now("The last folder was {path}. Drive {drive}: may "
                          "not be there any more, so the pane started on "
                          "C: - pick {drive} in the drive list to go back "
                          "to it.").format(path=target, drive=drive),
                "yellow")
        self.refresh()

    def on_disconnected(self):
        # A roster event is the pane's business, whatever report was being
        # dispatched when it arrived (a modal raised from one runs this).
        self._out_of_seat(self._on_disconnected)

    def _on_disconnected(self):
        self._conn_epoch += 1      # 9.7.47: see _disconnect_session
        self._set_connected(False)
        self._next_ident = ("", "")
        # The per-session idents die with the session, exactly like the
        # roster below: a fresh worker deals fresh sids.
        self._peer_idents.clear()
        self._update_prompted.clear()      # a new connection may be offered again
        self._update_prompt_wait.clear()
        self._ident_asked.clear()          # a fresh worker deals fresh sids
        # EVERY seat's work ended with the server, not only the one on
        # show's: an operation may be running on a Next that is not shown.
        for key in sorted(self._seat_bags,
                          key=lambda k: (k != self._peer_active, str(k))):
            if key in self._seat_bags:
                self._in_seat(key, self._seat_disconnected)
        self._seat_bags.clear()
        self._panel_bag = None
        # The roster died with the worker: forget it, so a fresh worker's
        # sids can never collide with stale ones (the auto-relisten spins
        # a new worker whose sequence restarts at 1).
        self._peer_map = []
        self._peer_active = None
        self._gone_labels = {}
        self._sync_op_ui()

    def _seat_disconnected(self):
        """on_disconnected's half for ONE seat (run in its context)."""
        # A pending paste precheck can never complete now.
        self._precheck = None
        # Abandon any in-flight moves: their transfers can't complete, so their
        # sources must stay put.
        if self._cut_jobs:
            self._log("Connection ended; unfinished moves kept their sources.")
            self._cut_jobs.clear()
        # A running operation can never report back now -- release the UI so the
        # window doesn't stay blocked.
        if self._op_active:
            self._log("Connection ended; stopped the running operation.")
            self._op_interrupted = True
            self._end_operation()

    def _seat_left(self, was_shown=False):
        """on_peers' half for a seat that is no longer on the roster (run
        in its context): nothing of it can complete now. *was_shown*: it
        was the Next on show until this roster, so what the shared queue
        still holds is its."""
        if self._precheck is not None:
            self._precheck = None
            self._log("A Next left mid-check; the paste was not started.")
        if self._cut_jobs:
            self._log("Connection ended; unfinished moves kept their "
                      "sources.")
            self._cut_jobs.clear()
        if not self._op_active:
            return
        if was_shown and not self._op_detached and self._drain_raw:
            # The rest of its batch is still on the SHARED queue: dropped,
            # so it can never be served to another Next's card. (Only for
            # the seat that was on show: any other seat has nothing there,
            # and the queue holds the work of the one that is.)
            try:
                self._drain_raw()
            except Exception:                   # noqa: BLE001
                logging.exception("Remote explorer: drain hook failed")
        self._log(f"{self._seat_text(self._bag_key())} left; stopped its "
                  f"running operation.")
        self._op_interrupted = True
        self._end_operation()

    def _seat_benched(self, prev):
        """on_peers' half for the seat the baton just LEFT while it is still
        on the roster (run in its context)."""
        if self._precheck is not None:
            # 9.7.47: finished on the Next now on show, the check would
            # start the copy on ITS card.
            self._precheck = None
            self._log("A Next left mid-check; the paste was not started.")
        if self._op_active and not self._op_detached:
            # The baton was moved by somebody else (the MCP server's
            # next_select; _request_machine detaches before it asks): the
            # operation's queued work must follow its own Next.
            moved = self._detach(prev, None)
            if moved is not None:
                self._op_detached = True
                self._log(f"{self._op_title} carries on on "
                          f"{self._seat_text(prev)} while another Next is "
                          f"shown.")
            elif self._xnext is None:
                # It cannot: what it still has queued would be run by the
                # Next now on show, on that Next's card. Dropped, and the
                # operation ends here (a paste between Nexts has nothing on
                # the shared queue - it waits for its source seat's answer).
                if self._drain_raw:
                    try:
                        self._drain_raw()
                    except Exception:           # noqa: BLE001
                        logging.exception(
                            "Remote explorer: drain hook failed")
                self._log(f"Another Next is shown now and {self._op_title} "
                          f"could not carry on without the pane; it was "
                          f"stopped.")
                self._op_interrupted = True
                self._end_operation()
        if self._cut_jobs and not (self._op_active and self._op_detached):
            # 9.7.47: a move's mark answered by another Next would delete
            # THAT Next's file. Kept only for an operation that carries on
            # on its own seat, whose marks come back under its own sid.
            self._log("Connection ended; unfinished moves kept their "
                      "sources.")
            self._cut_jobs.clear()

    def _detach(self, sid, to_sid):
        """The host's detach hook: seat *sid*'s queued work onto its own
        queue and, with *to_sid*, the baton to that seat. The number of
        commands moved, or None when it could not (or no hook is wired);
        never raises."""
        if self._detach_raw is None or sid is None:
            return None
        try:
            moved = self._detach_raw(sid, to_sid)
        except Exception:                       # noqa: BLE001
            logging.exception("Remote explorer: detach hook failed")
            return None
        return None if moved is None else int(moved or 0)

    def on_peers(self, payload):
        self._out_of_seat(self._on_peers, payload)

    def _on_peers(self, payload):
        """The worker's connected-Nexts roster (multi-Next, option B):
        ``(active_sid, [(sid, address), ...])``. Rebuilds the machine combo
        (hidden below two Nexts) and, when the ACTIVE session changed — a
        user pick answered, or the active Next left and the worker handed
        the baton on — drops the pane content and re-reads the new
        machine's drives and listing: what was on screen belonged to a
        different SD card."""
        try:
            active, plist = payload
        except (TypeError, ValueError):
            return
        prev = self._peer_active
        # The baton is leaving `prev` (a user pick answered, or that Next
        # just disconnected): persist the folder ON SCREEN under the OLD
        # machine's address RIGHT NOW, from the roster we still hold —
        # the listing-time save covers confirmed navigations, this covers
        # the departure itself, so a machine that leaves mid-browse still
        # comes back to where it was.
        if prev is not None and active != prev and self._connected:
            _old_addr = None
            for _sid, _addr in self._peer_map:
                if _sid == prev:
                    _old_addr = _addr
                    break
            if _old_addr:
                self._on_remote_cwd_changed(_norm_remote_dir(self._cwd),
                                            _old_addr)
        # KEEP the roster: _active_addr() answers from it, which is what
        # keys every per-machine folder save and restore. The assignment
        # must sit exactly here — after the departure-save (which resolves
        # the OLD active sid against the roster we held until now) and
        # before the baton-move reconnect below (whose on_connected looks
        # up the NEW active machine's folder).
        # How the seats on the roster we held were named: a seat that just
        # left can still be named in the toast about its operation.
        self._gone_labels = {sid: self._machine_label(sid, addr)
                             for sid, addr in self._peer_map}
        self._peer_map = [(sid, addr) for sid, addr in plist]
        self._peer_active = active
        # A widget driven with no roster keeps its state under the key None
        # (the tests do exactly that; the app's worker sends the roster
        # before anything else). The first roster names the seat it was.
        if active is not None and None in self._seat_bags:
            none_bag = self._seat_bags.pop(None)
            held = self._seat_bags.get(active)
            if held is None or not (held._op_active or held._precheck
                                    or held._cut_jobs):
                self._seat_bags[active] = none_bag
                if none_bag._op_active:
                    none_bag._op_sid = active
        # A session that left the roster takes its remembered ident with
        # it: within one worker the sid sequence never repeats, but a
        # stale entry would still offer a dot update for a machine that
        # is no longer there to receive it.
        self._peer_idents = {s: v for s, v in self._peer_idents.items()
                             if any(s == _sid for _sid, _a in plist)}
        self._ask_benched_idents()
        self._peer_guard = True
        try:
            self.next_machine_combo.clear()
            for sid, addr in plist:
                self.next_machine_combo.addItem(
                    self._machine_label(sid, addr), sid)
                if sid == active:
                    self.next_machine_combo.setCurrentIndex(
                        self.next_machine_combo.count() - 1)
            # Visible whenever ANY Next is on the line (field request: a
            # lone machine still shows WHO the pane drives); hidden only
            # while the roster is empty. The ✎ name button rides along.
            self.next_machine_combo.setVisible(len(plist) >= 1)
            self.next_machine_name_btn.setVisible(len(plist) >= 1)
            self._apply_machine_colors()
        finally:
            self._peer_guard = False
        self._rebuild_session_strip()
        on_line = {sid for sid, _addr in self._peer_map}
        # 9.7.61: a paste fetching from ANOTHER seated Next cares about the
        # roster itself, not only the baton - its source may be the seat
        # that just left, with a get still parked on its queue. Every seat
        # with such a paste is asked, in its own context.
        for key, bag in list(self._seat_bags.items()):
            if bag._xnext is not None and self._seat_bags.get(key) is bag:
                self._in_seat(key, self._xnext_roster_changed)
        # (a) The seats that LEFT the roster: nothing of theirs can complete
        # now - the paste check, the unfinished moves, the operation.
        for key in [k for k in self._seat_bags
                    if k is not None and k not in on_line]:
            bag = self._seat_bags.get(key)
            if bag is None:
                continue
            if not on_line and key == prev and None not in self._seat_bags:
                # The roster is EMPTY and no `disconnected` came with it:
                # the worker is still listening for this Next to dial back
                # in - Sessions Off holds the command its link died under
                # (9.7.20) and re-runs it on the seat that returns, which
                # is given a NEW sid. Nothing of the operation is over, so
                # it is neither ended nor drained (the drain would drop the
                # held retry): it waits under the roster-less key, where
                # the give-up report (it names no seat) finds it, and the
                # roster of the returning seat names it again, as for a
                # widget driven with no roster at all. When nobody comes
                # back, `disconnected` follows and ends it.
                del self._seat_bags[key]
                self._seat_bags[None] = bag
                if bag._op_active:
                    bag._op_sid = None
                continue
            job = bag._xnext
            if (bag._op_active and job is not None
                    and job.get("inflight") is not None
                    and job.get("src_sid") in on_line):
                # A paste between Nexts whose DESTINATION left while a get
                # is out on the source seat (_xnext_roster_changed above
                # stopped everything else of it): that get still reports,
                # and ends the operation. It waits under the SOURCE seat,
                # where the report will arrive - ended here, its stage
                # folder would be removed under a download still writing
                # into it.
                src = job["src_sid"]
                held = self._seat_bags.get(src)
                if held is None or not (held._op_active or held._precheck
                                        or held._cut_jobs):
                    del self._seat_bags[key]
                    bag._op_sid = src
                    self._seat_bags[src] = bag
                    continue
            self._in_seat(key, self._seat_left, key == prev)
            self._seat_bags.pop(key, None)
        moved = active is not None and prev is not None and active != prev
        # (b) The baton left a seat that is STILL on the roster: its paste
        # check is dropped, and an operation still running there carries on
        # on its own queue (_request_machine arranged that for a switch the
        # user asked for; anybody else's is caught up with here).
        if moved and prev in on_line and prev in self._seat_bags:
            self._in_seat(prev, self._seat_benched, prev)
            left = self._seat_bags.get(prev)
            if left is not None and left._op_active and self._connected:
                # Its operation carries on: keep what the pane shows of it,
                # for when the pane comes back before it ends.
                left._view = self._busy_view_snapshot()
        if moved:
            # (c) The baton moved: this pane now shows a DIFFERENT machine.
            self._set_connected(False)     # drop the old card's listing
            self.on_connected()            # drives + listing of the new one
            back = self._driven_bag()
            if (back is not None and back._op_active
                    and not back._op_quiet_ui):
                self._show_busy_view(back)
        self._sync_op_ui()

    def _busy_view_snapshot(self):
        """What the pane shows of the Next on show, to put back later
        (_show_busy_view)."""
        return {"cwd": self._cwd,
                "entries": list(self._next_entries),
                "drives": list(self._drives or []),
                "default_drive": self._default_drive,
                "free": dict(self._free_space),
                "ident": self._next_ident}

    def _show_busy_view(self, bag):
        """The pane is back on a Next whose operation is still running.
        Nothing can be listed now - refresh() is held until the operation
        ends, and the Next serves its own batch before anything asked of
        the pane - so the pane shows this Next as it was left: its folder,
        its listing, its drives. Without this it stayed empty under the
        "waiting for .sync5" line of a Next that is not there (reported in
        review), and a folder on another drive than C: was forgotten. The
        version and drives asked by on_connected still arrive, after the
        batch; the listing is read again when the operation ends."""
        view, bag._view = bag._view, None
        self._resume_pending = None
        self._resume_try = None
        self._parked_dir = None
        if view:
            self._cwd = view["cwd"]
            self._drives = list(view["drives"])
            self._default_drive = view["default_drive"]
            self._free_space = dict(view["free"])
            self._next_ident = view["ident"]
            self._next_entries = list(view["entries"])
            self._rebuild_drive_combo()
            self._sync_drive_combo()
            self._rebuild_next_rows()
        else:
            self._next_entries = []
        self._update_next_path_label()

    def _ask_benched_idents(self):
        """Ask every seated Next that is NOT driven, once, who it is
        (9.7.89): ("seat_version",) on that seat's OWN queue, answered
        through on_seat_ident. The driven one is asked by on_connected, on
        the shared queue - which only the baton holder serves, and a holder
        running an update does not serve at all: a second Next seated
        meanwhile was never asked, so it was never offered its update and
        its tab's menu could only say "switch to this Next first". A seat
        whose ident is known, or already asked, is left alone; a host with
        no targeted channel asks nobody."""
        on_line = {sid for sid, _addr in self._peer_map}
        self._ident_asked &= on_line
        if self._enqueue_to_raw is None:
            return
        for sid in sorted(on_line):
            if (sid == self._peer_active or sid in self._peer_idents
                    or sid in self._ident_asked):
                continue
            if self._enqueue_to(sid, ("seat_version",)):
                self._ident_asked.add(sid)

    def on_seat_ident(self, sid, rtype, number):
        """One seat's own 'Y' answer (9.7.89, the worker's seat_ident): file
        it under THAT seat - on_ident's reply names no seat and belongs to
        the driven one - refresh the tab strip's knowledge of it, and offer
        its update. A seat that left meanwhile is ignored."""
        if not any(s == sid for s, _addr in self._peer_map):
            return
        self._peer_idents[sid] = (rtype or "", number or "")
        self._maybe_prompt_update(sid)

    def _refuse_if_updating(self, sid):
        """True (and says so, log + toast) when an update is already running
        on seat *sid* or queued for it (9.7.89). Every door into the update
        macro asks first: a second update for a seat that is mid-update
        could only wait behind the first one and be dropped when its swap
        ends the session - the request that "did nothing"."""
        if self._seat_updating is None:
            return False
        try:
            busy = bool(self._seat_updating(sid))
        except Exception:                       # noqa: BLE001
            logging.exception("Remote explorer: seat_updating failed")
            return False
        if not busy:
            return False
        msg = ui_tr_now(
            "An update is already running on {machine} - nothing new was "
            "started. To update another Next, use its own update offer, or "
            "right-click its tab.").format(
                machine=self._machine_text_for(sid) or "?")
        self._log(msg)
        self._on_toast("Update already running", msg, "yellow")
        return True

    def _refuse_if_seat_busy(self, sid):
        """True (and says so) when an operation is running on seat *sid*.
        Every door into the update macro asks, before any dialog: an
        update's swap ends that Next's session, and the transfer running
        on it would die with it."""
        if not self._seat_op_running(sid):
            return False
        self._log("Busy - another operation is still running; "
                  "try again when it finishes.")
        # On screen too: these doors are reached from a toast, a tab's menu
        # and the itch.io tab, none of which shows the NextSync console.
        self._on_toast(
            "Remote Explorer is busy",
            ui_tr_now("Another transfer is still running — wait for it to "
                      "finish, then try again."),
            "yellow")
        return True

    def refresh_emulator_strip(self):
        """Rebuild the left-hand emulator tabs from the host's detection.

        Public and idempotent: emulator detection is not a Qt signal in
        this app - it changes when the startup scan finishes, when an
        itch.io install or uninstall lands, when MAME is installed
        in-app, and when the Linux Flatpak toggle flips - so the host
        calls this at each of those points, and showEvent calls it as
        the safety net for anything that changed while the tab was away.

        Tabs are rebuilt rather than patched, exactly as the session
        strip does: the list is at most two entries and MAME's label can
        change under it (the "(flatpak)" suffix), so an in-place update
        would be the harder thing to get right.
        """
        for tab in self._emulator_tabs:
            self._emulator_strip_box.removeWidget(tab)
            tab.setParent(None)
            tab.deleteLater()
        self._emulator_tabs = []
        try:
            entries = list(self._emulator_launchers() or [])
        except Exception:                       # noqa: BLE001
            logging.exception("Remote explorer: emulator lookup failed")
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
        changed - which rebuilds this strip - so nothing is touched here.
        """
        if self._on_emulator_recheck is None:
            return
        try:
            self._on_emulator_recheck(name)
        except Exception:                       # noqa: BLE001
            logging.exception("Remote explorer: emulator re-check failed")

    def _emulator_color(self, name):
        """This emulator's picked colour as a QColor, or None.

        Forgiving in the same way _machine_color is: the host stores
        "#rrggbb" and anything unparseable is read as "no colour", so a
        hand-edited cfg can never make the strip unpaintable.
        """
        raw = self._emulator_color_for(name)
        if not raw:
            return None
        col = QColor(str(raw))
        return col if col.isValid() else None

    def _emulator_tab_menu(self, name, global_pos):
        """Right-click on an emulator tab: choose a disk image, or its colour."""
        choices = []
        if self._emulator_images is not None:
            try:
                choices = list(self._emulator_images() or [])
            except Exception:                   # noqa: BLE001
                logging.exception("Remote explorer: image choices failed")
        emulator_color_menu(
            self, str(name), self._emulator_color(name),
            (lambda hexval, n=name: self._on_emulator_color_changed(n, hexval)),
            global_pos,
            image_choices=choices,
            on_image_picked=self._on_emulator_image_picked)

    def _launch_emulator(self, fn):
        """Run one emulator launcher, called with NO arguments - the bare
        launch the SD Card tab's button makes. Deferred by a zero-timer so
        the click that started it has finished delivering first: a launch
        re-gates every launch surface (9.7.51: it records the image it
        holds the moment the emulator starts), which rebuilds this very
        strip, and doing that from inside its own mouse handler deletes the
        tab under the event being delivered to it."""
        QTimer.singleShot(0, lambda: self._run_emulator_launcher(fn))

    def _run_emulator_launcher(self, fn):
        try:
            fn()
        except Exception:                       # noqa: BLE001
            logging.exception("Remote explorer: emulator launch failed")

    def _machine_color(self, addr):
        """This address's picked colour as a QColor, or None.

        The host stores "#rrggbb"; anything it cannot parse is treated as
        "no colour" rather than as an error - a hand-edited cfg must not
        be able to make the pane unpaintable.
        """
        raw = self._machine_color_for(addr)
        if not raw:
            return None
        col = QColor(str(raw))
        return col if col.isValid() else None

    def _apply_machine_colors(self):
        """Push the per-machine tints onto the machine combo.

        TWO surfaces, because the combo has two: the popup ENTRIES take
        Background/Foreground roles, and the CLOSED field - the part that
        is on screen the other 99% of the time, and the one the request
        was actually about - takes a widget stylesheet for the machine
        currently driven.

        The stylesheet restates the whole app-chrome combo rule
        (NEXT_CHROME_QSS in zxnu_config) rather than just the background:
        a partial widget rule leaves the app's border/padding in force and
        the two disagree about the frame. ``::drop-down`` is deliberately
        NOT restated - the chrome never styles it either, so the arrow
        keeps the platform's own rendering.
        """
        for i in range(self.next_machine_combo.count()):
            sid = self.next_machine_combo.itemData(i)
            addr = None
            for _sid, _addr in self._peer_map:
                if _sid == sid:
                    addr = _addr
                    break
            col = self._machine_color(addr) if addr else None
            if col is None:
                self.next_machine_combo.setItemData(i, None, RE_BG_ROLE)
                self.next_machine_combo.setItemData(i, None, RE_FG_ROLE)
            else:
                self.next_machine_combo.setItemData(
                    i, QBrush(col), RE_BG_ROLE)
                self.next_machine_combo.setItemData(
                    i, QBrush(readable_text_color(col)), RE_FG_ROLE)
        active_col = None
        _addr = self._active_addr()
        if _addr:
            active_col = self._machine_color(_addr)
        if active_col is None:
            self.next_machine_combo.setStyleSheet("")
            return
        self.next_machine_combo.setStyleSheet(
            "QComboBox {"
            f" background-color: {qcolor_to_hex(active_col)};"
            f" color: {qcolor_to_hex(readable_text_color(active_col))};"
            " border: 1px solid #4a4a8a; border-radius: 3px;"
            " padding: 2px 8px; }"
            "QComboBox:hover { border-color: #ff3cff; }")

    def _rebuild_session_strip(self):
        """Repaint the side tabs from the roster we hold.

        Called wherever the roster or a NAME changes, so the strip can
        never disagree with the combo — they are two renderings of one
        list. Tabs are rebuilt rather than patched: the roster is at most
        four entries (SESS_MAX), and a machine leaving mid-list would make
        an in-place update the harder thing to get right.
        """
        for tab in self._session_tabs:
            self._session_strip_box.removeWidget(tab)
            tab.setParent(None)
            tab.deleteLater()
        self._session_tabs = []
        # sid -> tab, beside the list: an operation's progress refreshes
        # its own seat's tab (_refresh_tab_busy).
        self._session_tab_by_sid = {}
        show = len(self._peer_map) >= 2
        self.next_session_strip.setVisible(show)
        if not show:
            return
        for i, (sid, addr) in enumerate(self._peer_map):
            # The NAME if the user gave this address one, else the plain
            # address — the tab is for recognising a machine at a glance,
            # so the friendly name earns the space when it exists — with
            # the session id on the tail, the way the combo composes it
            # (session_label). The id is not decoration: one machine can
            # hold several '.sync5 -L' sessions at once, and now that a
            # MAME per disk image is a normal setup they arrive under the
            # SAME address and the SAME name — two identical "Mame" tabs
            # with nothing to tell them apart (reported). The tooltip
            # carries the full combo label so the address is one hover
            # away when the name took its place.
            label = (self._machine_name_for(addr) or "").strip() or str(addr)
            tab = SessionTab(f"{label} #{sid}", sid == self._peer_active,
                             (lambda s=sid: self._request_machine(s)),
                             self.next_session_strip,
                             tint=self._machine_color(addr),
                             on_menu=(lambda pos, s=sid:
                                      self._session_tab_menu(s, pos)))
            tab.setToolTip(self._machine_label(sid, addr))
            self._session_strip_box.insertWidget(i, tab)
            self._session_tabs.append(tab)
            self._session_tab_by_sid[sid] = tab
        # The tabs are new: which Next is busy is put back from the bags.
        self._refresh_tab_busy()

    def _machine_label(self, sid, addr):
        """One combo entry: "addr #sid", plus " - Name" when the host
        remembers a friendly name for that address. Delegates to the ONE
        composer (zxnu_http_bridge.session_label, stdlib-only) so the
        combo, GET /sessions and ZXNextRemote's title line can never
        drift apart."""
        return session_label(sid, addr, self._machine_name_for(addr) or "")

    def _disconnect_peer(self):
        """The Disconnect button: the DRIVEN Next (see _disconnect_session)."""
        if not self._connected or self._nav_refused():
            return
        self._disconnect_session(None)

    def _disconnect_session(self, sid=None):
        """Ask a Next to leave listen mode and end its application - the
        bridge's /forceexit, on a button (``sid=None``, the driven one) or
        from a session tab's right-click menu (``sid=<that machine>``).

        Sends the MARKED quit ('Q' + the exit marker, zxnu_workers): a bare
        quit is what a server SHUTTING DOWN sends, and the far side must be
        able to tell the two apart or stopping our own server would kill the
        operator's app. Fire-and-forget rather than a tracked operation -
        the command's whole point is that the peer stops answering, so there
        is no completion to wait for; the worker's disconnect signal repaints
        the pane when the link drops.

        A NAMED session is delivered on that session's OWN queue rather than
        the shared one, because the shared queue is drained by whoever holds
        the baton: routing a targeted quit through it would send the wrong
        machine away. That also keeps it off _enqueue, whose job is to count
        commands toward the RUNNING operation - an operation that belongs to
        a different Next entirely.
        """
        machine = self._machine_text_for(sid)
        # 9.7.47: the confirm below is modal, and Qt delivers the worker's
        # roster and disconnect signals while it is open - with a dead Next
        # reaped at 120 s, "wait two minutes, then press Disconnect" makes
        # the two overlap. Note what the dialog names, and re-check after.
        before_active = self._peer_active
        before_epoch = self._conn_epoch
        if QMessageBox.question(
                self, ui_tr_now("Disconnect"),
                ui_tr_now("Tell this Next to leave listen mode and exit? "
                          "ZX Next Remote closes its application; a "
                          "'.sync5' dot returns to BASIC. The server keeps "
                          "listening, so it can connect again.")
                + (f"\n\n{machine}" if machine else ""),
                QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Cancel) != QMessageBox.Yes:
            return
        if (not self._connected or self._conn_epoch != before_epoch
                or (sid is None and self._peer_active != before_active)):
            # The machine the dialog named left while it was open: the
            # baton moved (the button's quit would go to whoever holds it
            # now) or the worker ended and the pane relistened (a fresh
            # queue the relaunched Next would pop first, its sids dealt
            # from 1 again). Send nothing. A NAMED sid still in this
            # worker is checked by _enqueue_to below as before.
            self._log(ui_tr_now("That Next is no longer on the line."))
            return
        if sid is None or sid == self._peer_active:
            # RAW, as the docstring above promises: fire-and-forget with no
            # completion reply, so it must never count toward a running
            # operation (a quiet staging op leaves this button clickable).
            self._enqueue_raw(("quit_app",))
        elif not self._enqueue_to(sid, ("quit_app",)):
            # That Next left between the right-click and the answer, or the
            # host wired no targeted channel. Either way nothing was sent,
            # and saying so beats a silent no-op.
            self._log(ui_tr_now("That Next is no longer on the line."))
            return
        # 9.7.45: the quit above only ever reaches a seat that POLLS. Also
        # mark the seat it aimed at (the driven one for the button), and
        # let the worker decide: it drops only a QLNextRemote seat (or,
        # since 9.7.47, a ZX Spectrum Next dialing from another machine,
        # while Settings → "Drop a silent Next after 2 minutes" is on) that
        # has given no sign of life since this press, sits idle with the
        # quit next in line and has been silent for QLNR_DROP_SILENCE /
        # NEXT_DROP_SILENCE - every other seat ignores the mark, and a seat
        # that polls collects the quit as before.
        self._drop_if_silent(sid if sid is not None else self._peer_active)
        self._log(ui_tr_now("Asked the Next to leave listen mode and exit."))

    def _cancel_transfer_in_flight(self):
        """Ask the host to end the put or get in flight (9.7.73). False when
        no hook is wired or the server is not running; never raises.

        The CURRENT seat's transfer, through cancel_transfer_for(sid) when
        the host wired it and the seat has a sid: with several Nexts at
        work, cancelling one's transfer must not end another's. Otherwise
        the hook that names no seat, as before."""
        key = self._bag_key()
        job = self._xnext
        if job is not None and job.get("inflight") is not None:
            # A paste between Nexts: the transfer in flight is the get on
            # its SOURCE seat.
            key = job.get("src_sid")
        if self._cancel_transfer_for_raw is not None and key is not None:
            try:
                return bool(self._cancel_transfer_for_raw(key))
            except Exception:                   # noqa: BLE001
                logging.exception(
                    "Remote explorer: cancel_transfer_for hook failed")
                return False
        if self._cancel_transfer_raw is None:
            return False
        try:
            return bool(self._cancel_transfer_raw())
        except Exception:                       # noqa: BLE001
            logging.exception("Remote explorer: cancel_transfer hook failed")
            return False

    def _drop_if_silent(self, sid):
        """Hand Disconnect's target to the host's drop_silent hook (9.7.45).
        False when no hook is wired, no seat is known, or the worker no
        longer has that sid; never raises (Disconnect has already gone out
        by the time this runs)."""
        if self._drop_silent_raw is None or sid is None:
            return False
        try:
            return bool(self._drop_silent_raw(sid))
        except Exception:                       # noqa: BLE001
            logging.exception("Remote explorer: drop_silent hook failed")
            return False

    def _enqueue_to(self, sid, cmd):
        """One command to a NAMED session's queue. False when the host wired
        no targeted channel, or the worker no longer knows that sid."""
        if self._enqueue_to_raw is None:
            return False
        try:
            return bool(self._enqueue_to_raw(sid, cmd))
        except Exception:                       # noqa: BLE001
            logging.exception("Remote explorer: targeted enqueue failed")
            return False

    def _machine_text_for(self, sid=None):
        """How to NAME a machine in a dialog: the combo's own label for it,
        falling back to the bare address. ``sid=None`` means the driven one,
        which is what the top Disconnect button has always shown."""
        if sid is None:
            machine = (self.next_machine_combo.currentText().strip()
                       if self.next_machine_combo.isVisible() else "")
            if machine:
                return machine
            _addr = self._active_addr()
            return str(_addr) if _addr else ""
        for _sid, _addr in self._peer_map:
            if _sid == sid:
                return self._machine_label(_sid, _addr)
        return ""

    def _session_tab_menu(self, sid, global_pos):
        """Right-click on a session tab: the per-machine actions.

        The top bar has always acted on the DRIVEN Next only - to name or
        disconnect a benched one you had to switch to it first, which is a
        listing round-trip for something you only wanted to name or send
        away. The strip already knows which machine was clicked, so every
        entry here acts on THAT one.

        Dialogs are raised after menu.exec() returns, so the menu's modal
        grab is already released (both view menus do the same).
        """
        addr = None
        for _sid, _addr in self._peer_map:
            if _sid == sid:
                addr = _addr
                break
        if addr is None:
            return                    # the machine left mid right-click
        menu = QMenu(self)
        act_switch = menu.addAction(ui_tr_now("Switch to this Next"))
        act_switch.setEnabled(sid != self._peer_active)
        act_name = menu.addAction(ui_tr_now("Name and color…"))
        # Remote .sync5 self-update, offered per the CLICKED session's
        # remembered ident ('Y' reply). The shapes: a dot that reported an
        # OLDER version gets the confident update entry only when it is
        # v5.9+ — the swap runs through the far dot's 'U' release op,
        # introduced in v5.9, so an older dot would refuse it: those get a
        # DISABLED entry saying the one hand-copy that makes them
        # updatable forever is still needed. A CONFIRMED ident-less far
        # side (sid present, mapped to ("", "") — a pre-5.8 dot or an old
        # ZXNR build, indistinguishable) gets a "push" entry whose confirm
        # dialog warns the version is unknown. A session that never held
        # the baton (sid ABSENT from _peer_idents — the 'Y' query rides
        # the shared queue, which only the baton holder drains) gets a
        # DISABLED "switch first" entry instead: its version is simply
        # not known yet, and a modern far side must not be offered a push
        # it does not need; switching moves the baton, which re-asks (see
        # on_connected). A ZX Next Remote listener (ZXNR_IDENT_TYPES:
        # "httpbridge"/"n2n"/"zxnt") follows the same shapes since the
        # macro was generalized: a 1.0.3+
        # ident with a NEWER build installed under downloads/itchio gets
        # the confident entry, a pre-1.0.3 ident a disabled "predates
        # self-update" one (its 'U' release op is missing), and no
        # installed build a disabled entry naming the itch.io route — the
        # resolver is disk-only, so asking it while the menu builds is
        # fine. A dot or ZXNR already at this build (or newer) gets
        # nothing: there is nothing to update.
        act_update = None
        known_old = None
        act_zxnr = None
        zxnr_flavor = None
        zxnr_old = None
        act_qlnr = None
        qlnr_old = None
        if (self._sync5_update_source is not None
                or self._zxnr_update_source is not None
                or self._qlnr_update_source is not None):
            ident = self._peer_idents.get(sid)
            local_ver = _parse_dot_version(ZX_NEXT_UNITE_DOTN_VERSION)
            if ident is None:
                act_ask = menu.addAction(ui_tr_now(
                    ".sync5 version unknown — switch to this Next first"))
                act_ask.setEnabled(False)
            elif (ident[0] == "sync"
                    and self._sync5_update_source is not None):
                rver = ident[1]
                remote_ver = _parse_dot_version(rver)
                if remote_ver is not None and remote_ver < (5, 9):
                    # Predates the 'U' release op the swap runs through: a
                    # confident entry would promise an update the far dot
                    # refuses. Disabled and honest instead — one hand
                    # copy of the new build and it self-updates forever.
                    act_hand = menu.addAction(ui_tr_now(
                        ".sync5 v{old} predates self-update — copy the "
                        "new dot to the Next by hand once").format(old=rver))
                    act_hand.setEnabled(False)
                elif (remote_ver is not None and local_ver is not None
                        and remote_ver < local_ver):
                    known_old = rver
                    act_update = menu.addAction(ui_tr_now(
                        "Update .sync5 on this Next ({old} → {new})").format(
                            old=rver, new=ZX_NEXT_UNITE_DOTN_VERSION))
                elif remote_ver is None:
                    # A "sync" ident whose version does not parse counts as
                    # UNKNOWN, never as older: offer the warning push, not
                    # the confident update.
                    act_update = menu.addAction(ui_tr_now(
                        "Push new .sync5 to this Next…"))
            elif (ident[0] in ZXNR_IDENT_TYPES
                    and self._zxnr_update_source is not None):
                rver = ident[1]
                remote_ver = _parse_dot_version(rver)
                if (remote_ver is not None
                        and remote_ver < ZXNR_SELF_UPDATE_FLOOR):
                    # Predates the 'U' release op (ZXNR 1.0.3): a confident
                    # entry would promise an update the far side answers
                    # with silence. One hand copy and it self-updates
                    # forever — the dot's disabled-and-honest shape.
                    act_hand = menu.addAction(ui_tr_now(
                        "ZX Next Remote {old} predates self-update — copy "
                        "a new build to the Next by hand once").format(
                            old=rver))
                    act_hand.setEnabled(False)
                elif remote_ver is not None:
                    # An unparseable ZXNR version counts as UNKNOWN, never
                    # as older (same rule as the dot) — no entry then.
                    path, new_ver, _reason = self._zxnr_resolve(
                        ident[0], fresh=True)
                    new_parsed = (_parse_dot_version(new_ver)
                                  if path else None)
                    if not path:
                        act_none = menu.addAction(ui_tr_now(
                            "No ZX Next Remote build installed on this PC "
                            "— fetch one via the itch.io tab or the "
                            "Settings update check first"))
                        act_none.setEnabled(False)
                    elif new_parsed is not None:
                        # NOT gated on "strictly newer" since 9.7.11: the
                        # action opens a BUILD PICKER offering every version
                        # installed here, so a same-version re-flash and a
                        # deliberate downgrade (rolling a bad build back over
                        # the wire) are both reachable. The label still names
                        # the newest install as the destination because that
                        # is what the picker preselects; the macro's own
                        # confirm then states the version actually chosen.
                        zxnr_flavor = ident[0]
                        zxnr_old = rver
                        act_zxnr = menu.addAction(ui_tr_now(
                            "Update ZX Next Remote on this Next "
                            "({old} → {new})…").format(
                                old=rver, new=new_ver))
            elif (ident[0] in QLNR_IDENT_TYPES
                    and self._qlnr_update_source is not None):
                # A QLNextRemote seat (the Sinclair QL port; either job
                # since 9.7.50, QL Next Transfer's "qlnt" resolving its
                # own qlnexttransfer_exe): the dot's
                # shapes - a confident entry only for a job at or above
                # the self-update floor with a NEWER package installed
                # here, a disabled-and-honest one below the floor or with
                # no package at all, nothing when it is up to date.
                rver = ident[1]
                remote_ver = _parse_dot_version(rver)
                if (remote_ver is not None
                        and remote_ver < QLNR_SELF_UPDATE_FLOOR):
                    act_hand = menu.addAction(ui_tr_now(
                        "QLNextRemote {old} predates self-update — install "
                        "0.5.0 or newer on the QL by hand once").format(
                            old=rver))
                    act_hand.setEnabled(False)
                elif remote_ver is not None:
                    path, new_ver, _reason = self._qlnr_resolve(
                        ident[0], fresh=True)
                    new_parsed = (_parse_dot_version(new_ver)
                                  if path else None)
                    if not path:
                        act_none = menu.addAction(ui_tr_now(
                            "No QLNextRemote package on this PC — drop a "
                            "qlnextremote-X.Y.Z.zip into the downloads "
                            "folder first"))
                        act_none.setEnabled(False)
                    elif new_parsed is not None and new_parsed > remote_ver:
                        qlnr_old = rver
                        act_qlnr = menu.addAction(ui_tr_now(
                            "Update QLNextRemote on this QL "
                            "({old} → {new})…").format(
                                old=rver, new=new_ver))
            elif (not ident[0] and not ident[1]
                    and self._sync5_update_source is not None):
                act_update = menu.addAction(ui_tr_now(
                    "Push new .sync5 to this Next…"))
        menu.addSeparator()
        act_disc = menu.addAction(ui_tr_now("Disconnect"))
        chosen = menu.exec(global_pos)
        if chosen == act_switch:
            self._request_machine(sid)
        elif chosen == act_name:
            self._edit_machine_identity(addr)
        elif act_update is not None and chosen == act_update:
            self._update_dot_on_session(sid, known_old)
        elif act_zxnr is not None and chosen == act_zxnr:
            # The picker first (9.7.11), so this door and the itch.io tab's
            # "Send via NextSync" offer the same builds under the same
            # downgrade warning. No hook wired -> the newest install, which
            # is what this action always sent.
            pkg = ""
            if (self._refuse_if_updating(sid)
                    or self._refuse_if_seat_busy(sid)):
                return             # said so before the build is asked for
            if self._zxnr_choose_package is not None:
                pkg, _ver = (self._zxnr_choose_package(zxnr_flavor, zxnr_old)
                             or ("", ""))
                if not pkg:
                    return
            self._update_zxnr_on_session(sid, zxnr_flavor, zxnr_old,
                                         package=pkg or None)
        elif act_qlnr is not None and chosen == act_qlnr:
            self._update_qlnr_on_session(sid, qlnr_old)
        elif chosen == act_disc:
            # Not while that Next works, like the Disconnect button: its
            # quit would wait behind the batch. Cancel first.
            if not self._refuse_if_seat_busy(sid):
                self._disconnect_session(sid)

    def _update_dot_on_session(self, sid, old_version):
        """Kick off the resolve of the current dotN build for ONE session's
        ("update_dot", …) macro — the confirm dialog and the enqueue happen
        in _on_sync5_resolved, back on the UI thread.

        ``old_version`` is the version that machine reported, or None when
        the far side confirmed itself ident-less (pre-5.8 dot / old ZXNR
        build) — the confirm text then says the version is unknown and that
        the swap itself needs a v5.9+ dot on the far side.

        The resolve runs on a WORKER thread (_Sync5ResolveTask on the
        global pool — the app-wide QRunnable/Signal pattern): the source
        hook can make two sequential network requests whose timeouts apply
        per socket operation, which froze the whole app when it was called
        here directly. The wait cursor and the log line mark the wait, and
        _sync5_resolving swallows a second click until the result lands.
        """
        if self._sync5_update_source is None:
            return
        if self._refuse_if_updating(sid) or self._refuse_if_seat_busy(sid):
            return
        if self._sync5_resolving:
            self._log(ui_tr_now(
                "Still locating the .sync5 build to send — one moment."))
            return
        self._sync5_resolving = True
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        self._log(ui_tr_now("Locating the .sync5 build to send…"))
        signals = _Sync5ResolveSignals()
        signals.resolved.connect(self._on_sync5_resolved)
        self._sync5_resolve_signals = signals
        QThreadPool.globalInstance().start(
            _Sync5ResolveTask(self._sync5_update_source, sid, old_version,
                              signals))

    def _on_sync5_resolved(self, payload):
        """The resolve worker's answer, on the UI thread: queue the whole
        ("update_dot", …) macro for that session, into SYNC5_DOT_DIR.

        No target prompt since 9.7.2: a dot command lives in c:/dot or it
        is not a dot command, so the question had one answer. Only the
        unknown-version push still asks a yes/no (see below).

        Delivery follows _disconnect_session's rule: the TARGET session's
        OWN queue, never the shared one — the baton can move while the
        confirm dialog sits open, and the shared queue feeds whoever holds
        it by then. The raw-queue fallback exists ONLY for hosts that never
        wired a targeted channel (and then only for the driven machine, the
        one draining the shared queue). A WIRED targeted enqueue answering
        False means the worker REAPED that sid — falling back would land
        the macro on whichever machine holds the (possibly moved) baton
        now, so the refusal log line is the only honest answer there.
        """
        sid, old_version, path, version, reason = payload
        self._sync5_resolving = False
        self._sync5_resolve_signals = None
        QApplication.restoreOverrideCursor()
        machine = self._machine_text_for(sid)
        if not path:
            # The reason string stays English on purpose (self-update
            # advisories are documented untranslated); the frame around
            # it is a template like every composed dialog line.
            QMessageBox.warning(
                self, ui_tr_now("Remote .sync5 update"),
                ui_tr_now("Could not obtain the .sync5 build to send: "
                          "{reason}").format(reason=reason))
            return
        target = SYNC5_DOT_DIR
        if old_version:
            # A known, older dot: no dialog at all (9.7.2). The target has
            # exactly one right answer, and the reassurance the old prompt
            # carried goes to the log instead, where it stays readable
            # after the session ends.
            self._log(ui_tr_now(
                "Updating .sync5 on {machine}: v{old} → v{new}, in {target} "
                "(the previous dot is kept as sync5.bak). The session ends "
                "when the update completes — run {command} on the Next "
                "again afterwards.").format(
                    machine=machine, old=old_version, new=version,
                    target=target, command="'.sync5'"))
        else:
            # Version unknown: still a yes/no, because the swap silently
            # does nothing on a dot older than v5.9 and the user should
            # know that before the session is spent on it. No path entry:
            # the target is stated, not asked.
            body = ui_tr_now(
                "Push the new .sync5 (v{new}) to {machine}?\n\n"
                "This machine's version is unknown (an older dot, or an "
                "old ZX Next Remote build — the two cannot be told "
                "apart), and the swap itself only works when the far "
                "side is a .sync dot v5.9 or newer: on anything older "
                "the staged sync5.new is left on the card and nothing is "
                "swapped. The previous dot is kept as sync5.bak "
                "(renaming it back to sync5 is the one-step recovery). "
                "The session ends when the update completes — run "
                "{command} on the Next again afterwards.\n\n"
                "Target directory on the Next:").format(
                    machine=machine, new=version,
                    command="'.sync5'") + " " + target
            if QMessageBox.question(
                    self, ui_tr_now("Remote .sync5 update"), body,
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No) != QMessageBox.Yes:
                return
        if self._refuse_if_seat_busy(sid):
            return                 # it started working while we asked
        cmd = ("update_dot", path, target, version)
        if self._enqueue_to_raw is None:
            if sid == self._peer_active:
                # No targeted channel wired at all: the shared queue still
                # reaches the DRIVEN session (it is the one draining it).
                self._enqueue_raw(cmd)
                return
            self._log(ui_tr_now("That Next is no longer on the line."))
            return
        if self._enqueue_to(sid, cmd):
            return
        # The wired targeted channel refused the sid: the worker reaped
        # that session. NEVER fall back to the shared queue here — even
        # for a sid that MATCHES the driven one, because that record can
        # be just as stale, and the macro would land on whichever machine
        # drains the shared queue now.
        self._log(ui_tr_now("That Next is no longer on the line."))

    def _zxnr_resolve(self, flavor, fresh=False):
        """The ZXNR update source's answer for one flavor, cached.

        The resolver is disk-only (the newest extracted itch.io folder),
        so calling it while a menu builds is fine — but the top-bar label
        re-renders on every free-space report, and even an os.listdir has
        no place in a repaint path, so label renders read the cache. A
        user gesture passes ``fresh=True`` to re-read the disk (the menu
        open doubles as the manual "did my itch.io fetch land?" check),
        and on_ident clears the cache so a fresh connection re-probes."""
        if self._zxnr_update_source is None:
            return (None, None, "no update source wired")
        if not fresh and flavor in self._zxnr_resolve_cache:
            return self._zxnr_resolve_cache[flavor]
        try:
            path, version, reason = self._zxnr_update_source(flavor)
        except Exception:                       # noqa: BLE001
            logging.exception("Remote explorer: ZXNR resolve failed")
            path, version, reason = None, None, "internal error (see the log)"
        res = (path, version, reason or "")
        self._zxnr_resolve_cache[flavor] = res
        return res

    def _qlnr_resolve(self, flavor, fresh=False):
        """The QLNextRemote update source's answer for one QL flavor,
        cached: the ZXNR helper's twin. Per flavor since 9.7.50 - one
        package holds two jobs (qlnextremote_exe, QL Next Transfer's
        qlnexttransfer_exe), and a single cached tuple would serve one
        job's answer to the other's ident (the top-bar link reads the
        cache, not fresh). Disk-only, so a menu open may re-read it
        (``fresh=True``); the top-bar label reads the cache, cleared on
        every ident."""
        if self._qlnr_update_source is None:
            return (None, None, "no update source wired")
        if not fresh and flavor in self._qlnr_resolve_cache:
            return self._qlnr_resolve_cache[flavor]
        try:
            path, version, reason = self._qlnr_update_source(flavor)
        except Exception:                       # noqa: BLE001
            logging.exception("Remote explorer: QLNR resolve failed")
            path, version, reason = None, None, "internal error (see the log)"
        res = (path, version, reason or "")
        self._qlnr_resolve_cache[flavor] = res
        return res

    def _update_zxnr_on_session(self, sid, flavor, old_version, *,
                                package=None):
        """Confirm + enqueue the ("update_dot", …) macro in its ZX Next
        Remote flavor for ONE session: the staged/verified/swapped file is
        ``zxnextremote-<flavor>.nex`` and the success step's marked quit
        (Q + the exit mark) has the .nex save its settings and soft-reset
        the Next into NextZXOS.

        Unlike the dot's path there is no worker-thread resolve: the ZXNR
        source is LOCAL FILESYSTEM ONLY, so it runs right here on the UI
        thread. Delivery follows _on_sync5_resolved's rule to the letter —
        the TARGET session's OWN queue, and a wired targeted channel's
        refusal is final (never the shared-queue fallback).

        Returns True only when the macro was ENQUEUED — every refusal and the
        user's own Cancel answer False (9.7.11). The session-tab callers
        discard it; the itch.io tab's send needs it, because this method is
        the one arm of that send with no operation tracker behind it: without
        a verdict its status line would sit on "Sending…" forever after a
        refusal that only wrote to this widget's log.

        *package* (an extracted ``zxnextremote-X.Y.Z`` folder) pins the build
        to one the CALLER chose — both doors into this macro offer every
        version installed on this PC, an older one included (9.7.11).
        Everything downstream is derived from the resolved path's DIRECTORY
        (the sibling, deploypak.txt, the path bounds), so pinning the file
        pins the whole package. It deliberately does NOT go through
        _zxnr_resolve: that helper CACHES its answer per flavor and the cache
        is the sole input to _zxnr_update_offer(), which drives the top-bar
        "Update to X" link, its click re-check and the connect-time toast — a
        deliberately older pick filed there would have the app offer a
        downgrade as an upgrade until the next ident cleared it."""
        if self._zxnr_update_source is None and package is None:
            return False
        if self._refuse_if_updating(sid) or self._refuse_if_seat_busy(sid):
            return False
        if package:
            path, version, reason = zxnextremote_package_binary(package,
                                                                flavor)
        else:
            path, version, reason = self._zxnr_resolve(flavor, fresh=True)
        machine = self._machine_text_for(sid)
        if not path:
            # The reason string stays English on purpose (self-update
            # advisories are documented untranslated), framed by a
            # template like every composed dialog line.
            QMessageBox.warning(
                self, ui_tr_now("ZX Next Remote update"),
                ui_tr_now("Could not obtain the ZX Next Remote build to "
                          "send: {reason}").format(reason=reason))
            return False
        base_default = f"zxnextremote-{flavor}.nex"
        # The OTHER flavors' builds (9.7.7; three flavors since 9.7.49): a
        # ZXNR package ships every transport, and a card whose .nex files
        # disagree on version is a support call — so each sibling goes
        # alongside, FIRST, into the same folder under its own canonical
        # name, in ZXNR_NEX_FLAVORS order, crc-checked like every
        # companion. A sibling the package lacks makes it incomplete ONLY
        # when the package's version is due that flavor
        # (zxnextremote_flavors_due): a 1.5.x package has no zxnt build and
        # is whole without it, a 1.6.0 one without it is a half extract —
        # refuse, like a broken manifest (the reason stays English like the
        # resolver's). The worker checks each sibling's own banner.
        sibs = []                  # [(flavor, local path, canonical name)]
        due = zxnextremote_flavors_due(version)
        for other in ZXNR_NEX_FLAVORS:
            if other == flavor:
                continue
            sib_name = f"zxnextremote-{other}.nex"
            sib_path = os.path.join(os.path.dirname(path), sib_name)
            if os.path.isfile(sib_path):
                sibs.append((other, sib_path, sib_name))
            elif other in due:
                QMessageBox.warning(
                    self, ui_tr_now("ZX Next Remote update"),
                    ui_tr_now("Could not obtain the ZX Next Remote build to "
                              "send: {reason}").format(
                                  reason=f"the package has no {sib_name} to "
                                         "send alongside (every flavor a "
                                         "release ships is kept in step) — "
                                         "re-fetch it via the Settings tab's "
                                         "ZX Next Remote update check or the "
                                         "itch.io tab"))
                return False
        # deploypak.txt (9.7.6): the package's extra files (.nxi menus,
        # .spr banks, whole folders), sent to the .nex's folder on the Next
        # BEFORE the build is staged — the swap ends the session. A broken
        # manifest refuses here, before a byte moves (the macro's rule for
        # a wrong blob); the reason stays English like the resolver's. Every
        # flavor's canonical name is a skip name: the siblings already ride
        # first, so listing one in the manifest sends nothing twice.
        extras, problems = read_deploypak(
            os.path.dirname(path),
            (base_default, base_default + ".new", base_default + ".bak")
            + tuple(f"zxnextremote-{f}.nex" for f in ZXNR_NEX_FLAVORS))
        if problems:
            QMessageBox.warning(
                self, ui_tr_now("ZX Next Remote update"),
                ui_tr_now("Could not obtain the ZX Next Remote build to "
                          "send: {reason}").format(
                              reason="its deploypak.txt is broken — "
                                     + "; ".join(problems)))
            return False
        n_files, n_dirs = deploypak_counts(extras)
        extras = [("sibling", p, n) for _f, p, n in sibs] + extras
        # The remembered path is ONE global string; pre-filling it for a
        # session of ANOTHER flavor would swap the right build over the
        # WRONG file (the httpbridge and n2n builds embed the same
        # banner+version bytes, so the staged-blob verify cannot catch it).
        # A remembered path only survives as the default when its file
        # name matches this session's flavor.
        remembered = (self._zxnr_update_path or "").replace("\\", "/")
        if remembered.rpartition("/")[2] != base_default:
            remembered = ""
        default_path = remembered or (ZXNR_HOME_DIR + "/" + base_default)
        body = ui_tr_now(
            "Update ZX Next Remote on {machine}: v{old} → v{new}.\n\n"
            "The new build is staged on the Next's SD card, verified, "
            "then swapped in; the previous build is kept "
            "next to it with a .bak ending (renaming it back is the "
            "one-step recovery). The Next's OS protection (on by default "
            "over apps/, dot/ and sys/) refuses the swap inside a "
            "protected folder — the failure message will say so. On "
            "success the Next soft-resets to NextZXOS — relaunch {file} "
            "from there afterwards.\n\n"
            "Full path of the .nex on the Next:").format(
                machine=machine, old=old_version, new=version,
                file=base_default)
        # Their own paragraph(s), slotted in before the closing prompt line
        # (every catalog keeps that final "\n\n" paragraph): the sibling
        # builds that go alongside (one paragraph naming them all, 9.7.49),
        # then what the manifest adds — AND the consequence: companions
        # overwrite in place, so the .bak revert promised above does not
        # cover them.
        head, _sep, tail = body.rpartition("\n\n")
        paras = [ui_tr_now(
            "The package's other build(s) — {files} — are sent into the "
            "same folder FIRST, each checked against the CRC-32 the Next "
            "computes and re-sent up to {retries} times, so every flavor on "
            "the card stays in step — written in place, so the .bak revert "
            "does not cover them.").format(
                files=", ".join(f"{f} ({n})" for f, _p, n in sibs),
                retries=RE_UPD_EXTRA_RETRIES)]
        if n_files or n_dirs:
            paras.append(ui_tr_now(
                "Its deploypak.txt lists {files} file(s) and {folders} "
                "folder(s): they are sent into the same folder FIRST, each "
                "checked against the CRC-32 the Next computes and re-sent "
                "up to {retries} times — and written in place, so the .bak "
                "revert does not cover them.").format(
                    files=n_files, folders=n_dirs,
                    retries=RE_UPD_EXTRA_RETRIES))
        body = head + "\n\n" + "\n\n".join(paras) + "\n\n" + tail
        # QInputDialog's label does not wrap: one long paragraph made the
        # dialog wider than a laptop screen, its input box off the right
        # edge (9.7.2). Wrapped here, paragraph by paragraph, AFTER
        # translation so every language gets the same treatment.
        body = _wrap_dialog_text(body)
        target, okd = QInputDialog.getText(
            self, ui_tr_now("ZX Next Remote update"), body,
            QLineEdit.EchoMode.Normal, default_path)
        if not okd:
            return False
        target = str(target).strip().replace("\\", "/")
        rdir, _, base = target.rpartition("/")
        if not rdir or not base:
            self._log(ui_tr_now(
                "ZX Next Remote update: enter the FULL path of the .nex "
                "on the Next (e.g. {example}).").format(
                    example=ZXNR_HOME_DIR + "/" + base_default))
            return False
        # The sibling follows the session's IDENT flavor, the target is what
        # was TYPED: the other flavor's name typed here would have its
        # build sent, then renamed aside and overwritten by itself. A
        # companion can never be the build being swapped (nor its
        # .new/.bak); the worker refuses this too, this is the one that can
        # point at the typed path.
        _taken = {base.lower(), (base + ".new").lower(), (base + ".bak").lower()}
        clash = next((s[-1] for s in extras if s[-1].lower() in _taken), "")
        if clash:
            self._log(ui_tr_now(
                "ZX Next Remote update: {path} is the name of a file sent "
                "alongside the build ({file}) — this session runs a {flavor} "
                "build, so its .nex cannot be that file; nothing was "
                "sent.").format(path=target, file=clash, flavor=flavor))
            return False
        # The listener copies a command's path into a 254-byte buffer and
        # TRUNCATES a longer one (the file then lands under a different
        # name — and the crc check would "verify" it there): refuse every
        # composed name that could not fit, before a byte moves. The worker
        # checks again; this is the one that can point at the typed folder.
        too_long = next(
            (p for p in ([rdir + "/" + base + ".new",
                          rdir + "/" + base + ".bak"]
                         + [rdir + "/" + s[-1] for s in extras])
             if len(p.encode("utf-8", "replace")) > RE_MAX_REMOTE_PATH), "")
        if too_long:
            self._log(ui_tr_now(
                "ZX Next Remote update: {path} is longer than the {limit} "
                "bytes a path on the Next may have — choose a shorter "
                "folder; nothing was sent.").format(
                    path=too_long, limit=RE_MAX_REMOTE_PATH))
            return False
        # The swap's renames carry BOTH names in one command ("<cur>\0
        # <cur>.bak" = 2·len + 5 bytes) through the same buffer: a .nex
        # path that fits alone can still be swapped onto a chopped name.
        if 2 * len((rdir + "/" + base).encode("utf-8", "replace")) + 5 > RE_MAX_REMOTE_PATH:
            self._log(ui_tr_now(
                "ZX Next Remote update: swapping {path} would need a rename "
                "command longer than the {limit} bytes a listener accepts — "
                "choose a shorter folder; nothing was sent.").format(
                    path=rdir + "/" + base, limit=RE_MAX_REMOTE_PATH))
            return False
        self._zxnr_update_path = target
        self._on_zxnr_update_path_changed(target)
        for other, _p, sib_name in sibs:
            self._log(ui_tr_now(
                "ZX Next Remote update: the {other} build {file} goes "
                "alongside into {dir} first.").format(
                    other=other, file=sib_name, dir=rdir))
        if n_files or n_dirs:
            self._log(ui_tr_now(
                "ZX Next Remote update: deploypak.txt lists {files} file(s) "
                "and {folders} folder(s) for {dir}: {items}").format(
                    files=n_files, folders=n_dirs, dir=rdir,
                    items=", ".join(s[-1] for s in extras
                                    if s[0] != "sibling")))
        # cmd[7]: the companions plan — the sibling builds, then the
        # manifest's steps (9.7.6 sent the 7-tuple when there was no
        # manifest; since 9.7.7 a ZXNR update always has a companion: the
        # httpbridge and n2n builds are due from 0.8.0, so at least one of
        # them is always a sibling).
        if self._refuse_if_seat_busy(sid):
            return False           # it started working while we asked
        cmd = ("update_dot", path, rdir, version, base,
               "ZXNextRemote", True, extras)
        if self._enqueue_to_raw is None:
            if sid == self._peer_active:
                # No targeted channel wired at all: the shared queue still
                # reaches the DRIVEN session (it is the one draining it).
                self._enqueue_raw(cmd)
                return True
            self._log(ui_tr_now("That Next is no longer on the line."))
            return False
        if self._enqueue_to(sid, cmd):
            return True
        # The wired targeted channel refused the sid: the worker reaped
        # that session — never fall back to the shared queue (see
        # _on_sync5_resolved).
        self._log(ui_tr_now("That Next is no longer on the line."))
        return False

    def _update_qlnr_on_session(self, sid, old_version):
        """Confirm + enqueue the ("update_dot", …) macro in its QLNextRemote
        flavor for ONE session: the staged/verified/swapped file is the
        package's ``qemulator/<job>`` of the seat's OWN QL flavor -
        ``qlnextremote_exe``, or (9.7.50) ``qlnexttransfer_exe`` for a QL
        Next Transfer ("qlnt") seat - the form whose 30-byte QDOS header
        travels in the bytes (the QL job turns it into the real file header
        on the put). The companions are the package's OTHER job, sent into
        the same folder FIRST (from QLNextRemote 1.7.0 both jobs are kept in
        step, the ZXNR sibling doctrine), then what the package's
        deploypak.txt lists (README.md, the launchers); the success step's
        marked quit (Q + the exit mark) has the job save its settings, start
        the new build from HOME and exit. The default target is
        ``W:/HOME/<job>``, remembered per cfg under qlnr_update_path. A QL
        that runs its job from somewhere the update cannot reach (QPC2's
        dos1_, the root of sQLux's win1) has no job at that path: the worker
        then INSTALLS the new build there (9.7.46), and the prompt says so
        beforehand. Delivery follows _update_zxnr_on_session's rule to the
        letter: the TARGET session's OWN queue, a wired channel's refusal
        final. Returns True only when the macro was ENQUEUED.

        The flavor is DERIVED from the session's own ident
        (``_peer_idents[sid]``), never passed and never defaulted (9.7.50):
        every caller (the session menu, the toast, the top-bar link) keeps
        its (sid, old) call, and a session whose ident is not a QL job's any
        more gets the "no longer applies" line instead of a guess - a
        default would send qlnextremote_exe to a QL Next Transfer machine."""
        if self._qlnr_update_source is None:
            return False
        if self._refuse_if_updating(sid) or self._refuse_if_seat_busy(sid):
            return False
        _sid_ident = self._peer_idents.get(sid)
        flavor = (str(_sid_ident[0] or "").strip().lower()
                  if _sid_ident else "")
        if flavor not in QLNR_IDENT_TYPES:
            self._log(ui_tr_now(
                "The update offer no longer applies: the Next "
                "disconnected, or another Next is driven now."))
            return False
        path, version, reason = self._qlnr_resolve(flavor, fresh=True)
        machine = self._machine_text_for(sid)
        if not path:
            QMessageBox.warning(
                self, ui_tr_now("QLNextRemote update"),
                ui_tr_now("Could not obtain the QLNextRemote package to "
                          "send: {reason}").format(reason=reason))
            return False
        base = QLNR_FLAVOR_JOBS[flavor]
        # The OTHER QL job (9.7.50): from QLNextRemote 1.7.0 a package ships
        # both qlnextremote_exe and QL Next Transfer's qlnexttransfer_exe,
        # and the two in the QL's folder are kept in step - the sibling goes
        # alongside, FIRST, into the folder typed below, under its own job
        # name, crc-checked like every companion. One the package lacks
        # makes it incomplete ONLY when its version is due that job
        # (qlnextremote_flavors_due): a 1.3.x package has no qlnt job and is
        # whole without it, a 1.7.0 one without it is a half extract -
        # refuse, like a broken manifest (the reason stays English, through
        # the resolver's own key). Its QDOS header is checked HERE, before
        # the prompt, as well as in the worker: the QL stores a headerless
        # put whole and its CRC then matches, so a headerless sibling would
        # replace the user's WORKING other job with a data file.
        sibs = []                  # [(flavor, local path, job name)]
        due = qlnextremote_flavors_due(version)
        for other in QLNR_FLAVORS:
            if other == flavor:
                continue
            sib_name = QLNR_FLAVOR_JOBS[other]
            sib_path = os.path.join(os.path.dirname(path), sib_name)
            sib_why = ""
            if os.path.isfile(sib_path):
                try:
                    with open(sib_path, "rb") as fh:
                        head = fh.read(64)
                except OSError as ex:
                    head, sib_why = b"", f"reading {sib_path} failed: {ex}"
                if not sib_why and not qlnextremote_blob_has_header(head):
                    sib_why = (f"the package's qemulator/{sib_name} does not "
                               "start with the QDOS executable header (type "
                               "1) — sent alongside, it would replace the "
                               f"QL's working {sib_name} with a data file")
                if not sib_why:
                    sibs.append((other, sib_path, sib_name))
            elif other in due:
                sib_why = (f"the package has no qemulator/{sib_name} to send "
                           "alongside (both QL jobs are kept in step from "
                           "QLNextRemote 1.7.0) — re-fetch it via the "
                           "itch.io tab or the Settings tab's QLNextRemote "
                           "update check")
            if sib_why:
                QMessageBox.warning(
                    self, ui_tr_now("QLNextRemote update"),
                    ui_tr_now("Could not obtain the QLNextRemote package to "
                              "send: {reason}").format(reason=sib_why))
                return False
        # The manifest sits at the PACKAGE root, one level above the
        # qemulator/ folder the build is read from: that is where the README
        # it lists lives. Every job's name and its .new/.bak are skip names
        # (the sibling already rides first; defence in depth - the jobs live
        # under qemulator/, the manifest's names at the root).
        pkg_dir = os.path.dirname(os.path.dirname(path))
        extras, problems = read_deploypak(
            pkg_dir, (base, base + ".new", base + ".bak")
            + tuple(j + s for j in QLNR_FLAVOR_JOBS.values()
                    for s in ("", ".new", ".bak")))
        if problems:
            QMessageBox.warning(
                self, ui_tr_now("QLNextRemote update"),
                ui_tr_now("Could not obtain the QLNextRemote package to "
                          "send: {reason}").format(
                              reason="its deploypak.txt is broken — "
                                     + "; ".join(problems)))
            return False
        n_files, n_dirs = deploypak_counts(extras)
        # The siblings lead the plan - BEFORE the clash check below, so a
        # typed target named for the OTHER job (W:/HOME/qlnexttransfer_exe
        # on a QLNextRemote seat) is refused here, not swapped over it.
        extras = [("sibling", p, n) for _f, p, n in sibs] + extras
        remembered = (self._qlnr_update_path or "").replace("\\", "/")
        if remembered.rpartition("/")[2] != base:
            remembered = ""
        default_path = remembered or (QLNR_HOME_DIR + "/" + base)
        body = ui_tr_now(
            "Update QLNextRemote on {machine}: v{old} → v{new}.\n\n"
            "The new job is staged in the QL's HOME folder, verified, then "
            "swapped in; the previous job is kept next to it with a .bak "
            "ending (renaming it back is the one-step recovery). The QL's "
            "OS protection does not cover HOME, so the swap never meets a "
            "refusal there. On success the running job starts the new "
            "build and exits, and the new build seats itself again.\n\n"
            "Full path of the job on the QL:").format(
                machine=machine, old=old_version, new=version)
        # Their own paragraphs, slotted in before the closing prompt line
        # (every catalog keeps that final "\n\n" paragraph): the other QL
        # job that goes alongside (9.7.50) - AND the consequence: a QL's put
        # deletes the old file first, so a failed send leaves that app
        # missing until the update runs again - then what the manifest
        # adds, then (9.7.46) what happens when no job is at the
        # path at all - a QL that runs its job from QPC2's dos1_ (or the
        # root of sQLux's win1) gets the new build INSTALLED there, and must
        # be started from there from then on.
        head, _sep, tail = body.rpartition("\n\n")
        paras = []
        if sibs:
            paras.append(ui_tr_now(
                "The package's other QL job(s) — {files} — are sent into "
                "the same folder FIRST, each checked against the CRC-32 the "
                "QL computes and re-sent up to {retries} times, so both jobs "
                "stay in step — written in place, so the .bak revert does "
                "not cover them, and a send that fails leaves that job "
                "missing until the update is run again.").format(
                    files=", ".join(
                        f"{qlnextremote_exe_banner(n)} ({n})"
                        for _f, _p, n in sibs),
                    retries=RE_UPD_EXTRA_RETRIES))
        if n_files or n_dirs:
            paras.append(ui_tr_now(
                "Its deploypak.txt lists {files} file(s) and {folders} "
                "folder(s): they are sent into HOME FIRST, each checked "
                "against the CRC-32 the QL computes and re-sent up to "
                "{retries} times — and written in place, so the .bak "
                "revert does not cover them.").format(
                    files=n_files, folders=n_dirs,
                    retries=RE_UPD_EXTRA_RETRIES))
        paras.append(ui_tr_now(
            "If this QL runs QLNextRemote from somewhere else — QPC2's dos1_ "
            "drive, say, which the update cannot reach — there is no job at "
            "this path to swap: the new build is then installed here, the QL "
            "starts it, and from then on QLNextRemote must be started from "
            "this path."))
        body = head + "\n\n" + "\n\n".join(paras) + "\n\n" + tail
        body = _wrap_dialog_text(body)
        target, okd = QInputDialog.getText(
            self, ui_tr_now("QLNextRemote update"), body,
            QLineEdit.EchoMode.Normal, default_path)
        if not okd:
            return False
        target = str(target).strip().replace("\\", "/")
        rdir, _, tbase = target.rpartition("/")
        if not rdir or not tbase:
            self._log(ui_tr_now(
                "QLNextRemote update: enter the FULL path of the job on "
                "the QL (e.g. {example}).").format(
                    example=QLNR_HOME_DIR + "/" + base))
            return False
        base = tbase
        _taken = {base.lower(), (base + ".new").lower(), (base + ".bak").lower()}
        clash = next((s[-1] for s in extras if s[-1].lower() in _taken), "")
        if clash:
            self._log(ui_tr_now(
                "QLNextRemote update: {path} is the name of a file sent "
                "alongside the build ({file}); nothing was sent.").format(
                    path=target, file=clash))
            return False
        # The same 254-byte bounds as the ZXNR path (the QL Listener copies
        # a command's path into the same sized buffer).
        too_long = next(
            (p for p in ([rdir + "/" + base + ".new",
                          rdir + "/" + base + ".bak"]
                         + [rdir + "/" + s[-1] for s in extras])
             if len(p.encode("utf-8", "replace")) > RE_MAX_REMOTE_PATH), "")
        if too_long:
            self._log(ui_tr_now(
                "QLNextRemote update: {path} is longer than the {limit} "
                "bytes a path on the QL may have — choose a shorter "
                "folder; nothing was sent.").format(
                    path=too_long, limit=RE_MAX_REMOTE_PATH))
            return False
        if 2 * len((rdir + "/" + base).encode("utf-8", "replace")) + 5 > RE_MAX_REMOTE_PATH:
            self._log(ui_tr_now(
                "QLNextRemote update: swapping {path} would need a rename "
                "command longer than the {limit} bytes a listener accepts — "
                "choose a shorter folder; nothing was sent.").format(
                    path=rdir + "/" + base, limit=RE_MAX_REMOTE_PATH))
            return False
        self._qlnr_update_path = target
        self._on_qlnr_update_path_changed(target)
        for _f, _p, sib_name in sibs:
            self._log(ui_tr_now(
                "QLNextRemote update: the other QL job {file} goes "
                "alongside into {dir} first.").format(
                    file=sib_name, dir=rdir))
        if n_files or n_dirs:
            self._log(ui_tr_now(
                "QLNextRemote update: deploypak.txt lists {files} file(s) "
                "and {folders} folder(s) for {dir}: {items}").format(
                    files=n_files, folders=n_dirs, dir=rdir,
                    items=", ".join(s[-1] for s in extras
                                    if s[0] != "sibling")))
        if self._refuse_if_seat_busy(sid):
            return False           # it started working while we asked
        cmd = ("update_dot", path, rdir, version, base,
               "QLNextRemote", True, extras)
        if self._enqueue_to_raw is None:
            if sid == self._peer_active:
                self._enqueue_raw(cmd)
                return True
            self._log(ui_tr_now("That Next is no longer on the line."))
            return False
        if self._enqueue_to(sid, cmd):
            return True
        self._log(ui_tr_now("That Next is no longer on the line."))
        return False

    def _on_machine_name_edit(self):
        """The ✎ button: name/colour the machine the combo currently shows."""
        ix = self.next_machine_combo.currentIndex()
        sid = self.next_machine_combo.itemData(ix)
        addr = None
        for _sid, _addr in self._peer_map:
            if _sid == sid:
                addr = _addr
                break
        if not addr:
            return
        self._edit_machine_identity(addr)

    def _edit_machine_identity(self, addr):
        """Name (or rename) and colour ONE machine.

        Both are keyed by the machine's ADDRESS and persisted by the host,
        so they survive reconnects and restarts whatever session id the
        machine is dealt next. An empty name removes it; a cleared colour
        removes the tint. Reached from the ✎ button (the driven machine)
        and from a session tab's right-click menu (any machine on the
        line) - one editor, so the two entry points cannot drift.
        """
        dlg = MachineIdentityDialog(
            addr, self._machine_name_for(addr) or "",
            self._machine_color(addr), self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        name, color = dlg.result_values()
        # Collapse whitespace and cap the length: the combo shares its row
        # with the drive switcher, and " - <name>" must leave it room.
        name = " ".join(str(name).split())[:24].strip()
        self._on_machine_name_changed(addr, name)
        self._on_machine_color_changed(
            addr, qcolor_to_hex(color) if color is not None else "")
        # Relabel in place - every session of that address adopts the name
        # (two '.sync5 -L' sessions from one machine share one entry name).
        for i in range(self.next_machine_combo.count()):
            _s = self.next_machine_combo.itemData(i)
            for _sid, _addr in self._peer_map:
                if _sid == _s and _addr == addr:
                    self.next_machine_combo.setItemText(
                        i, self._machine_label(_s, _addr))
                    break
        self._apply_machine_colors()
        # The side tabs show the NAME when there is one and now the COLOUR
        # too, so an edit has to reach them - otherwise the tab would still
        # read the bare address the user just replaced.
        self._rebuild_session_strip()

    def _on_machine_pick(self, index):
        """User picked a Next in the machine combo: hand the baton over.
        The switch is applied by the worker and confirmed back through the
        peers signal, which is where the refresh happens — this only sends
        the request (and refuses it mid-operation: the commands still
        queued belong to the machine they were built for)."""
        if self._peer_guard:
            return
        self._request_machine(self.next_machine_combo.itemData(index))

    def _request_machine(self, sid):
        """Ask the worker to hand the baton to `sid` — the one path both
        switchers take, so the combo and the session strip can never grow
        different rules about when a switch is allowed."""
        if sid is None or sid == self._peer_active:
            return
        self._out_of_seat(self._request_machine_now, sid)

    def _request_machine_now(self, sid):
        if not (self._op_active or self._precheck is not None):
            self._enqueue_raw(("select_next", sid))
            return
        # An operation is running on the Next on show. A plain transfer,
        # move, delete, rename or copy carries on without the pane: the host
        # moves what is queued for it onto that seat's OWN queue and hands
        # the baton over in one step (so nothing queued here can be served
        # to the other Next in between), and the roster that follows shows
        # the other Next. Anything else - the paste check, a chain that
        # reads the pane at a later stage, a paste between Nexts, a drag's
        # staging - has to finish first, as before.
        if (self._precheck is None and self._op_active
                and self._op_detachable and not self._op_quiet_ui
                and self._xnext is None):
            # Marked BEFORE the hook is called, on the bag itself: the
            # worker's hook emits the new roster from THIS thread, so
            # on_peers runs to its end inside the call - by the time it
            # returns the pane shows the other Next, and "the current
            # seat" is no longer the one that was detached (reported in
            # review: the flag landed on the other Next's bag, and
            # _seat_benched asked for a second detach).
            bag = self._cur_bag()
            shown, title = self._peer_active, self._op_title
            name = self._seat_text(shown)
            bag._op_detached = True
            moved = self._detach(shown, sid)
            if moved is not None:
                self._log(f"{title} carries on on {name} while another "
                          f"Next is shown.")
                return
            bag._op_detached = False
        self._log("Finish the running operation before switching Next.")
        self._peer_guard = True
        try:
            for i in range(self.next_machine_combo.count()):
                if (self.next_machine_combo.itemData(i)
                        == self._peer_active):
                    self.next_machine_combo.setCurrentIndex(i)
                    break
        finally:
            self._peer_guard = False

    def on_ident(self, rtype, number):
        """The 'Y' version reply: remember it and refresh the top bar, which
        shows it after the free-space figure. ("", "") = the far build
        predates the query - show nothing, the pre-ident look."""
        self._next_ident = (rtype or "", number or "")
        # A fresh ident is a user-visible moment: drop the cached ZXNR
        # resolver answers so the label's update link re-reads the disk
        # (an itch.io fetch may have landed since the last connection).
        self._zxnr_resolve_cache.clear()
        self._qlnr_resolve_cache.clear()     # per QL flavor since 9.7.50
        # File it under the DRIVEN session too: the query rides the shared
        # queue (on_connected / every baton move re-asks), which only the
        # baton holder drains, so this reply is that machine's answer. The
        # session tabs' update action reads the per-sid copy.
        if self._peer_active is not None:
            self._peer_idents[self._peer_active] = self._next_ident
        # The drive list depends on the build (a 5.9.15+ dot's list is what
        # NextZXOS has mounted, see _drives_probed): rebuild it when the
        # answer can have changed it - e.g. a Sessions Off re-seat, which
        # re-asks the version but not the drives.
        if self._drives:
            self._rebuild_drive_combo()
        self._update_next_path_label()
        self._maybe_prompt_update()

    def _maybe_prompt_update(self, sid=None):
        """A fresh ident: if this PC can update that binary, say so once -
        a 10-second offer the host shows as a toast (9.7.2).

        ``sid=None`` is the DRIVEN Next (on_ident); a sid is ONE seated
        Next's own answer (on_seat_ident, 9.7.89) - a machine that is on
        the line but not driven is offered its update as well, with the
        machine named in the offer, so several Nexts can be updated at the
        same time without switching the pane.

        Once per session AND version: the query is re-asked on every baton
        move, and a Next the user chose not to update must not be nagged
        each time the baton comes back; a NEW version (it was updated, or
        a different build now answers) is a new offer, as is a new
        connection (on_disconnected clears the set). Honours the Settings
        toggle at this moment, so flipping it needs no restart. Accepting
        updates the session the offer was made for (_accept_update_offer).
        """
        if self._on_update_prompt is None:
            return
        try:
            if (self._update_prompt_enabled is not None
                    and not self._update_prompt_enabled()):
                return
        except Exception:                       # noqa: BLE001
            return
        driven = sid is None or sid == self._peer_active
        if (QApplication.activeModalWidget() is not None
                or self._seat_op_running(self._peer_active if driven
                                         else sid)):
            # A dialog holds the UI (a colour picker, an earlier accept's
            # target prompt): a toast under it cannot be clicked and would
            # expire unseen. Or an operation is running on the Next the
            # offer is for: an update's swap ends its session, and the
            # transfer with it (the modal progress box used to cover this
            # case by being a dialog). Deferred, not
            # dropped - on a single Next no further ident would ever come
            # to offer it again (review). One retry chain at a time; each
            # retry re-reads every gate. The offer owed names its SEAT, the
            # driven one's too: by the retry another Next may be on show,
            # and "the driven one" would then be the wrong machine.
            self._update_prompt_wait.add(self._peer_active if driven else sid)
            if not self._update_prompt_retry:
                self._update_prompt_retry = True
                QTimer.singleShot(1000, self._retry_prompt_update)
            return
        if driven:
            sid, ident, gate = self._peer_active, self._next_ident, None
        else:
            ident = self._peer_idents.get(sid)
            if ident is None or not any(s == sid for s, _a in self._peer_map):
                return
            gate = ident
        offer = self._sync5_update_offer(gate)
        if offer is not None:
            old, new = offer
            kind, href = ".sync5", "sync5-update"
        else:
            offer = self._zxnr_update_offer(gate)
            if offer is not None:
                flavor, old, new = offer
                kind, href = f"ZX Next Remote {flavor}", "zxnr-update"
            else:
                # A QL seat (QLNextRemote): its own gate, its own door. The
                # kind names the JOB (9.7.50): "QLNextTransfer" for a QL
                # Next Transfer seat - its banner, qlnextremote_exe_banner
                # by its job name - so the once-per-version key (sid,
                # kind, old) never folds the two QL jobs together.
                offer = self._qlnr_update_offer(gate)
                if offer is None:
                    return
                old, new = offer
                kind = qlnextremote_exe_banner(QLNR_FLAVOR_JOBS.get(
                    str(ident[0]).strip().lower(), ""))
                href = "qlnr-update"
        key = (sid, kind, old)
        if key in self._update_prompted:
            return
        self._update_prompted.add(key)
        if driven:
            body = ui_tr_now(
                "This version {old} of {flavor} is obsolete, would you like to "
                "update now to version {new}?").format(old=old, flavor=kind, new=new)
        else:
            # Not the machine the pane shows: the offer has to say which.
            body = ui_tr_now(
                "{machine}: this version {old} of {flavor} is obsolete, would "
                "you like to update now to version {new}?").format(
                    machine=self._machine_text_for(sid), old=old,
                    flavor=kind, new=new)
        try:
            self._on_update_prompt(
                body, lambda s=sid, i=ident, h=href:
                self._accept_update_offer(s, i, h))
        except Exception:                       # noqa: BLE001
            logging.exception("Remote explorer: update prompt failed")

    def _accept_update_offer(self, sid, ident, href):
        """The toast's "Update now": update the session the offer was MADE
        for - not whichever Next happens to be driven when the button is
        clicked, which can differ once a toast has sat there a while with
        two Nexts on the line (review, 9.7.2). The session must still be
        on the roster with the same ident; otherwise the offer no longer
        applies and the log says so.
        """
        on_line = any(s == sid for s, _addr in self._peer_map)
        if not on_line or self._peer_idents.get(sid) != ident:
            self._log(ui_tr_now(
                "The update offer no longer applies: the Next "
                "disconnected, or another Next is driven now."))
            return
        if href == "sync5-update":
            self._update_dot_on_session(sid, ident[1])
        elif href == "qlnr-update":
            self._update_qlnr_on_session(sid, ident[1])
        else:
            self._update_zxnr_on_session(sid, ident[0], ident[1])

    def _retry_prompt_update(self):
        """The deferred offer (a modal was up at ident time): try again,
        every gate re-read - the Next may be gone, or updated meanwhile."""
        self._update_prompt_retry = False
        waiting, self._update_prompt_wait = (self._update_prompt_wait
                                             or {None}), set()
        if not self._connected:
            return
        for sid in sorted(waiting, key=lambda s: (s is not None, s or 0)):
            self._maybe_prompt_update(sid)

    def on_drives(self, current, letters):
        """getdrives result: ``current`` is the dot's default drive letter and
        ``letters`` the drives it vouches for — always {C, M, current}; the
        dot can never PROBE other letters (a file call on an unmounted drive
        crashes a dotN). Both empty when the dot predates the command (pre
        v5.1) — then the switcher shows a lone entry for the drive in use and
        stays disabled, and every path keeps riding the dot's current drive
        exactly as before. User-declared extra drives (additional SD readers)
        are merged in from the saved config."""
        self._default_drive = (current or "").strip().upper()[:1]
        self._drives = sorted({(l or "").strip().upper()[:1]
                               for l in (letters or []) if (l or "").strip()})
        if self._drives and self._default_drive not in self._drives:
            # Distrust a current-drive letter that isn't in the reported list
            # (a mis-decoded M_GETDRV byte must not become a bogus combo entry).
            self._default_drive = "C" if "C" in self._drives else self._drives[0]
        if self._drives and self._drives_probed():
            self._log("Next drives: " + " ".join(self._known_drives())
                      + (f" (current: {self._default_drive})"
                         if self._default_drive else "")
                      + " — the drives NextZXOS has mounted.")
        elif self._drives:
            self._log("Next drives: " + " ".join(self._known_drives())
                      + (f" (current: {self._default_drive})"
                         if self._default_drive else "")
                      + " — use '+ Drive' to add extra SD reader/partition "
                        "letters (they are remembered).")
        # A connection waiting for this answer before its first listing
        # (9.7.69): decide where the pane goes BEFORE the combo and the
        # free-space query read the cwd.
        self._resume_after_drives()
        self._rebuild_drive_combo()
        # Ask for the current drive's free space (dot v5.2+; older dots
        # degrade with a log line, exactly like getdrives itself).
        self._query_free()

    # ---- free space (psize/pfull, dot v5.2+) --------------------------
    @staticmethod
    def _fmt_free(nbytes):
        """Human-readable free space (the pfull view): 512 -> '512 bytes',
        1572864 -> '1.5 MB'."""
        if nbytes < 1024:
            return f"{nbytes} bytes"
        v = float(nbytes)
        for unit in ("KB", "MB", "GB", "TB"):
            v /= 1024.0
            if v < 1024.0 or unit == "TB":
                return f"{v:.1f} {unit}"

    def _query_free(self, drive=""):
        """Ask the Next for a drive's free space ('Z', dot v5.2+). Read-only
        and tiny, so it rides _enqueue_raw: it must never count toward a
        running operation's progress (its reply emits no op_done). The
        figure is the pane's: nothing is asked on behalf of a Next that is
        not the one on show."""
        if self._connected and not self._seat_off_show():
            self._enqueue_raw(("free", drive or self._cwd_drive()))

    def on_free_space(self, drive, nbytes):
        """'Z' result: cache it and refresh the path label. ``nbytes`` is None
        when the query failed on the Next ('F') or the dot predates v5.2 (the
        worker's log line says which); then any stale figure is dropped so the
        label never shows a wrong number. Also feeds a pending paste precheck
        waiting on the destination drive's fresh figure."""
        drive = (drive or "").strip().upper()[:1] or self._cwd_drive()
        self._free_space[drive] = nbytes
        if nbytes is not None:
            self._log(f"Drive {drive}: {self._fmt_free(nbytes)} free "
                      f"({nbytes} bytes)")
        self._update_next_path_label()
        pc = self._precheck
        if pc is not None and not pc["free_seen"] and drive == pc["drive"]:
            pc["free_seen"] = True
            pc["free"] = nbytes
            if pc["sizes_done"]:
                self._precheck_evaluate()

    @staticmethod
    def _free_color(nbytes):
        """Traffic-light colour for the free-space figure: green above
        200 MB, yellow between 100 and 200 MB, red below 100 MB. Shades
        picked to stay readable on both light and dark backgrounds."""
        mb = nbytes / (1024.0 * 1024.0)
        if mb > 200:
            return "#2fb344"       # green: comfortable
        if mb >= 100:
            return "#dd9c07"       # yellow/amber: getting tight
        return "#e03131"           # red: nearly full

    def _sync5_update_offer(self, ident=None):
        """``(old, new)`` when this PC can update the DRIVEN dot - the
        confident case only (it reported an older, v5.9+ version, so the
        'U'-based swap will actually work), exactly the session-tab menu's
        enabled-entry gate; None otherwise. The top-bar link, the
        connect-time offer (9.7.2) and the link's click all read THIS, so
        there is one gate to keep right."""
        if self._sync5_update_source is None or self._peer_active is None:
            return None
        # ident=None: the DRIVEN Next's (the top bar, its link, its offer);
        # a tuple: ONE seat's own answer (9.7.89, a Next not driven).
        ident = self._next_ident if ident is None else ident
        if ident[0] != "sync":
            return None
        remote_ver = _parse_dot_version(ident[1])
        local_ver = _parse_dot_version(ZX_NEXT_UNITE_DOTN_VERSION)
        if (remote_ver is None or local_ver is None
                or remote_ver < (5, 9) or remote_ver >= local_ver):
            return None
        return (ident[1], ZX_NEXT_UNITE_DOTN_VERSION)

    def _sync5_update_link_html(self):
        """The "Update to x.y.z" link appended after the top bar's ident
        span, rendered only when _sync5_update_offer says so. Everything
        else keeps its menu-side affordance: the link is the single-session
        path, where the tab strip (two-session minimum) does not exist to
        be right-clicked."""
        offer = self._sync5_update_offer()
        if offer is None:
            return ""
        text = html.escape(ui_tr_now("Update to {new}").format(new=offer[1]))
        return ("&nbsp;&nbsp;<a href=\"sync5-update\" style=\"color: "
                f"#7fe3a8;\">{text}</a>")

    def _zxnr_update_offer(self, ident=None):
        """``(flavor, old, new)`` when this PC can update the DRIVEN ZX Next
        Remote listener: a ZXNR build (ZXNR_IDENT_TYPES) that reported
        1.0.3+ (the 'U' release-op floor) and the newest installed itch.io
        build parses NEWER; None otherwise. Reads the CACHED resolver
        answer (refreshed on ident arrival and whenever a session-tab menu
        opens - see _zxnr_resolve), so it is cheap enough for every label
        render. The sync5 twin's note applies: one gate, three readers."""
        if self._zxnr_update_source is None or self._peer_active is None:
            return None
        ident = self._next_ident if ident is None else ident   # see the dot's
        if ident[0] not in ZXNR_IDENT_TYPES:
            return None
        remote_ver = _parse_dot_version(ident[1])
        if remote_ver is None or remote_ver < ZXNR_SELF_UPDATE_FLOOR:
            return None
        path, new_ver, _reason = self._zxnr_resolve(ident[0])
        new_parsed = _parse_dot_version(new_ver) if path else None
        if new_parsed is None or new_parsed <= remote_ver:
            return None
        return (ident[0], ident[1], new_ver)

    def _zxnr_update_link_html(self):
        """The ZX Next Remote twin of _sync5_update_link_html."""
        offer = self._zxnr_update_offer()
        if offer is None:
            return ""
        text = html.escape(ui_tr_now("Update to {new}").format(new=offer[2]))
        return ("&nbsp;&nbsp;<a href=\"zxnr-update\" style=\"color: "
                f"#7fe3a8;\">{text}</a>")

    def _qlnr_update_offer(self, ident=None):
        """``(old, new)`` when this PC can update the DRIVEN QLNextRemote
        job: a QL ident (QLNR_IDENT_TYPES - 'qlnextremote', or 9.7.50's
        'qlnt' for QL Next Transfer) at or above QLNR_SELF_UPDATE_FLOOR
        (0.5.0: the first build that sets the QDOS header on a staged put
        and relaunches itself) and an installed package whose job for THAT
        flavor parses NEWER; None otherwise. Reads the cached resolver
        answer, like the ZXNR twin. Still ``(old, new)`` - the flavor is
        read from the driven ident, never added to the tuple: the top-bar
        link reads offer[1] as the new version, and a third field in front
        would have made it show the OLD one."""
        if self._qlnr_update_source is None or self._peer_active is None:
            return None
        ident = self._next_ident if ident is None else ident   # see the dot's
        flavor = ident[0]
        if flavor not in QLNR_IDENT_TYPES:
            return None
        remote_ver = _parse_dot_version(ident[1])
        if remote_ver is None or remote_ver < QLNR_SELF_UPDATE_FLOOR:
            return None
        path, new_ver, _reason = self._qlnr_resolve(flavor)
        new_parsed = _parse_dot_version(new_ver) if path else None
        if new_parsed is None or new_parsed <= remote_ver:
            return None
        return (ident[1], new_ver)

    def _qlnr_update_link_html(self):
        """The QLNextRemote twin of _sync5_update_link_html."""
        offer = self._qlnr_update_offer()
        if offer is None:
            return ""
        text = html.escape(ui_tr_now("Update to {new}").format(new=offer[1]))
        return ("&nbsp;&nbsp;<a href=\"qlnr-update\" style=\"color: "
                f"#7fe3a8;\">{text}</a>")

    def _ident_update_link_html(self):
        """Whichever top-bar update link the DRIVEN ident earns: a "sync"
        ident can only earn the dot's, a ZXNR ident only its own, a QL
        ident only QLNextRemote's, so at most one is ever non-empty."""
        return (self._sync5_update_link_html()
                or self._zxnr_update_link_html()
                or self._qlnr_update_link_html())

    def _on_sync5_update_link(self, href):
        """The top bar's update links: the one-click update for the DRIVEN
        session, in either flavor. Re-checks the clicked link's gate — the
        label could be a stale render clicked mid-refresh — then rides the
        same confirm/enqueue path as the session-tab menu entry."""
        if href == "sync5-update":
            if self._sync5_update_link_html() == "":
                # The offer (link or toast) outlived its gate: the Next
                # disconnected, or another one is driven now. Say so - an
                # accepted offer that silently does nothing reads as a
                # broken button (review, 9.7.2).
                self._log(ui_tr_now(
                    "The update offer no longer applies: the Next "
                    "disconnected, or another Next is driven now."))
                return
            self._update_dot_on_session(
                self._peer_active, self._next_ident[1])
        elif href == "zxnr-update":
            if self._zxnr_update_link_html() == "":
                # The offer (link or toast) outlived its gate: the Next
                # disconnected, or another one is driven now. Say so - an
                # accepted offer that silently does nothing reads as a
                # broken button (review, 9.7.2).
                self._log(ui_tr_now(
                    "The update offer no longer applies: the Next "
                    "disconnected, or another Next is driven now."))
                return
            self._update_zxnr_on_session(
                self._peer_active, self._next_ident[0], self._next_ident[1])
        elif href == "qlnr-update":
            if self._qlnr_update_link_html() == "":
                self._log(ui_tr_now(
                    "The update offer no longer applies: the Next "
                    "disconnected, or another Next is driven now."))
                return
            self._update_qlnr_on_session(
                self._peer_active, self._next_ident[1])

    def _update_next_path_label(self):
        """Top label = the cached free space of the cwd's drive (if known);
        bottom path box = the cwd itself (mirroring the local pane's row).
        The free-space figure is bold and traffic-light coloured (see
        _free_color) so a filling-up card is visible at a glance."""
        free = self._free_space.get(self._cwd_drive())
        if free is not None:
            # Rich text so only the free-space part is coloured; the label
            # auto-detects HTML.
            _ident = ""
            if self._next_ident[0]:
                _ident = ("&nbsp;&nbsp;<span style=\"color: #9cd2ff;\">"
                          f"{html.escape(self._next_ident[0])} "
                          f"{html.escape(self._next_ident[1])}</span>"
                          + self._ident_update_link_html())
            self.next_path_label.setText(
                f"Next: <b><span style=\"color: {self._free_color(free)};\">"
                f"{html.escape(self._fmt_free(free))} free</span></b>"
                + _ident)
            self.next_path_label.setToolTip(
                f"Free space on drive {self._cwd_drive()}: {free} bytes "
                "(reported by the Next via F_GETFREE; NextZXOS exposes no "
                "safe way for a dot command to read the total partition "
                "size).\nGreen: more than 200 MB free · yellow: 100–200 MB "
                "· red: below 100 MB.\nRe-read after every transfer, "
                "delete, rename or copy, so the figure tracks the card.")
        else:
            if self._next_ident[0]:
                self.next_path_label.setText(
                    "Next: connected&nbsp;&nbsp;<span style=\"color: "
                    f"#9cd2ff;\">{html.escape(self._next_ident[0])} "
                    f"{html.escape(self._next_ident[1])}</span>"
                    + self._ident_update_link_html())
            else:
                self.next_path_label.setText("Next: connected")
            self.next_path_label.setToolTip("")
        # Never stomp a path the user is midway through typing: setText only
        # while the box carries no uncommitted edit (isModified is cleared by
        # setText and by _on_next_path_edit committing).
        if not self.next_path_edit.isModified():
            self.next_path_edit.setText(self._cwd)

    def _drives_probed(self):
        """Whether the DRIVEN Next's drive list is what NextZXOS has mapped:
        a .sync5 dot 5.9.15+ probes D..P (see RE_SYNC_PROBED_DRIVES), and so
        does a ZX Next Remote Listener 1.12.0+, whichever flavor answers
        (RE_ZXNR_PROBED_DRIVES). Any other answer - an older dot, an older
        ZX Next Remote, another listener, no ident, a version that does not
        parse - is the old guarantee and keeps the user's extras: unknown
        is never "probed"."""
        rtype, number = self._peer_idents.get(self._peer_active, ("", ""))
        rtype = (rtype or "").strip().lower()
        if rtype == "sync":
            floor = RE_SYNC_PROBED_DRIVES
        elif rtype in ZXNR_IDENT_TYPES:
            floor = RE_ZXNR_PROBED_DRIVES
        else:
            return False
        ver = _parse_dot_version(number)
        return bool(ver) and ver >= floor

    def _known_drives(self):
        """Every drive the combo offers: the dot-reported set plus the
        user-declared extras (only once the dot reported anything — an old
        dot gives us no safe way to know extras will even parse). A
        listener that probes its drives (the dot 5.9.15+, ZX Next Remote
        1.12.0+) reports exactly what NextZXOS has mapped, so the extras
        are left out: a declared D: that is not mapped is the letter that
        hangs the Next."""
        if not self._drives:
            return []
        if self._drives_probed():
            return list(self._drives)
        return sorted(set(self._drives) | set(self._extra_drives))

    def _rebuild_drive_combo(self):
        """(Re)fill the drive switcher from _known_drives(), keeping the
        current selection pointed at the cwd's drive."""
        known = self._known_drives()
        self._drive_combo_guard = True
        try:
            self.next_drive_combo.clear()
            if known:
                self.next_drive_combo.addItems(known)
                self._drive_combo_on = len(known) > 1
            else:
                # Old dot: show the one drive we're implicitly on.
                self.next_drive_combo.addItem(self._cwd_drive())
                self._drive_combo_on = False
        finally:
            self._drive_combo_guard = False
        # The combo is enabled with more than one drive to pick from and
        # '+ Drive' once the Next reported its drives - and neither while an
        # operation runs on the Next on show: on_drives can land during one.
        self._apply_next_enabled()
        self._sync_drive_combo()

    def _add_drive_clicked(self):
        """Declare an extra drive letter (additional SD reader/partition).

        The Next cannot discover these itself — and it must never guess:
        merely opening a path on an unmounted drive crashes the dot, which is
        why adding one is an explicit, warned, user decision."""
        if self._nav_refused():
            return
        letter, ok = QInputDialog.getText(
            self, ui_tr_now("Add Next drive"),
            ui_tr_now("Drive letter of the additional SD reader/partition (D..P):"))
        letter = (letter or "").strip().rstrip(":").upper()
        if not ok or not letter:
            return
        if len(letter) != 1 or letter not in "CDEFGHIJKLMNOP":
            self._log("Add drive: enter a single letter C..P (A/B are the "
                      "floppy drives and cannot be used).")
            return
        if letter in self._known_drives():
            self._select_drive(letter)
            return
        if self._drives_probed():
            # The dot asked NextZXOS: this letter is not mapped, and opening
            # a path on it hangs the Next. Nothing to declare.
            self._log(f"Drive {letter}: is not mounted on this Next (it "
                      "reports " + " ".join(self._drives) + "). Mount it on "
                      "the Next, then reconnect.")
            self._on_toast(
                "Drive not mounted",
                ui_tr_now("Drive {letter}: is not mounted on this Next.\n"
                          "Mount it on the Next, then reconnect.").format(
                              letter=letter),
                "yellow")
            return
        if QMessageBox.warning(
                self, ui_tr_now("Add Next drive"),
                ui_tr_now("Add drive {letter}: to the list?").format(
                    letter=letter) + "\n\n"
                + ui_tr_now("Only add a drive that really exists on your "
                            "Next (an extra SD card reader or partition). "
                            "Selecting a drive that is not mounted CRASHES "
                            "the Next."),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) != QMessageBox.Yes:
            return
        self._add_drive_letter(letter)

    def _add_drive_letter(self, letter):
        """Add a confirmed extra drive, persist it, and switch to it."""
        if letter not in self._extra_drives:
            self._extra_drives = sorted(set(self._extra_drives) | {letter})
            self._on_extra_drives_changed("".join(self._extra_drives))
        self._rebuild_drive_combo()
        self._select_drive(letter)

    def _select_drive(self, letter):
        """Point the combo at ``letter`` as a user action (switches drive)."""
        ix = self.next_drive_combo.findText(letter)
        if ix >= 0:
            self.next_drive_combo.setCurrentIndex(ix)

    def _cwd_drive(self):
        """The drive the pane is effectively on: the cwd's prefix if it has
        one, else the dot's reported current drive, else "C"."""
        return _re_drive_of(self._cwd) or self._default_drive or "C"

    def _sync_drive_combo(self):
        """Point the drive switcher at the drive the cwd is on (guarded, so it
        never fires _on_drive_changed)."""
        want = self._cwd_drive()
        ix = self.next_drive_combo.findText(want)
        if ix >= 0 and self.next_drive_combo.currentIndex() != ix:
            self._drive_combo_guard = True
            try:
                self.next_drive_combo.setCurrentIndex(ix)
            finally:
                self._drive_combo_guard = False

    def _on_drive_changed(self, text):
        """User picked a drive: jump to that drive's root and list it. Every
        later command (ls/get/put/mkdir/rm/rmdir/rename/rmtree, drag-drops
        included) builds its paths from the cwd, so the drive prefix rides
        along automatically."""
        if (self._drive_combo_guard or not self._connected
                or self._nav_refused()):
            return
        drive = (text or "").strip().upper()[:1]
        if not drive or drive == _re_drive_of(self._cwd):
            return
        self._cwd = f"{drive}:/"
        parked = self._parked_dir
        if parked and _re_drive_of(parked) == drive:
            # The folder a reconnect did not dare restore: the user now
            # says the drive is there. A folder that is gone falls back to
            # the drive root (on_ls_failed).
            self._cwd = parked
            self._parked_dir = None
        self.refresh()
        self._query_free(drive)   # free space of the newly selected drive

    def on_listing(self, path, entries):
        self._resume_try = None      # 9.7.69: the resumed folder answered
        self._listing_seq += 1
        self._cwd = (path if (path.startswith("/") or _re_drive_of(path))
                     else "/" + path)
        self._update_next_path_label()
        self._sync_drive_combo()
        # Remember this (confirmed-good) folder so a later reconnect returns here.
        self._remember_remote_cwd(self._cwd)
        # Cache the entries so a later header click can re-sort without a re-listing.
        self._next_entries = [(bool(is_dir), size, name)
                              for is_dir, size, name in entries
                              if name not in (".", "..")]
        self._rebuild_next_rows()

    def _rebuild_next_rows(self):
        """(Re)populate the Next pane from the cached listing in the current sort
        order, always keeping ".." pinned at the top."""
        self.next_model.removeRows(0, self.next_model.rowCount())
        if not self._at_drive_root():
            self._add_next_row("..", True, None, is_updir=True)
        for is_dir, size, name in self._sorted_next_entries():
            self._add_next_row(name, is_dir, size)
        # MEASURE FIRST, THEN HIDE, and that order is a fix rather than a
        # preference. resizeColumnToContents walks the VIEW's rows, so
        # filtering first sized the Name column to whatever survived the
        # filter - 70px, the bare "Name" header, when nothing matched -
        # and nothing ever measured it again, because the box's own
        # handler only hides. Clearing the filter then brought the whole
        # folder back into a column sized for the matches, every name
        # elided, until the next listing happened to arrive. Measuring
        # the full listing first is also why this is not done from
        # _next_filter_changed: that would re-measure on every keystroke
        # and make the column jitter as the user types.
        self.next_view.resizeColumnToContents(0)
        self._apply_next_filter()

    def _next_filter_changed(self, _text=None):
        self._apply_next_filter()

    def _apply_next_filter(self):
        """Hide the Next rows whose name does not contain the Search text.

        A QSortFilterProxyModel is not an option on this side. Nearly
        every operation in this file indexes ``next_model`` DIRECTLY -
        the selection, the drag payload, the zip name-collision walk -
        so a proxy would renumber every index in sight. The SD Card
        tab's disk-image tree has the same shape and filters the same
        way: hide in the VIEW, leave the model whole (apply_image_filter
        in zxnu_sdcard_explorer).

        Three Qt behaviours shape this method, all measured rather than
        recalled:

        * A row's hidden flag is a QPersistentModelIndex and does NOT
          survive the model being emptied and refilled - after any
          rebuild every row comes back VISIBLE. That is why this runs
          from the tail of _rebuild_next_rows rather than once when the
          box is typed into, and it is what makes the filter survive a
          Refresh, a re-sort, and the machine switch the feature was
          asked for: on_peers -> _set_connected(False) + on_connected()
          -> ls -> on_listing -> _rebuild_next_rows -> here.
        * Every row therefore has its state SET on every pass, hidden or
          shown. A hide-only loop would leave a CLEARED filter showing
          nothing, because nothing is rebuilt on that path.
        * Hiding a row does NOT deselect it. _selected_next_entries
          reads the selection model, which knows nothing about
          view-level hiding, so without the Deselect below a
          filtered-away file would still be handed to Delete, Rename,
          Download and drag-out - destroying something the user cannot
          see. That method carries the same guard again; this is the one
          invariant worth stating twice.

        The ".." row is never filtered out, exactly as the local pane's
        DotDotFirstProxyModel.filterAcceptsRow accepts the SHOWN folder's
        ".." whatever the filter: a filter narrows what is IN a folder, it
        never takes away the way out of one. (This pane is flat, so its one
        ".." is always the shown folder's.)

        Matching is a case-insensitive substring of the row's joined
        Name + Type + Size text - the SD Card tab's image tree rule,
        which is the tree this pane was asked to mirror. The first cut
        matched the NAME alone, copying the local box beside it, and
        the report was immediate and correct: the placeholder offered
        "name, type or size" on the tab this one echoes, and filtering
        by size did nothing. Typing DIR now lists the folders and a
        size fragment finds the big files, exactly as it does one tab
        over. The LOCAL box keeps matching names only, because that is
        all a QFileSystemModel proxy on FileNameRole can do, and its
        placeholder says so - the same honest asymmetry the SD Card tab
        has always had between its two boxes.
        """
        text = (self.next_filter_edit.text() or "").strip().lower()
        model = self.next_model
        root = QModelIndex()
        sel = self.next_view.selectionModel()
        last_col = max(0, model.columnCount() - 1)
        for row_i in range(model.rowCount()):
            item = model.item(row_i, 0)
            if item is None:
                continue
            if bool(text) and item.data(RE_PATH_ROLE) != "..":
                row = " ".join(
                    (model.item(row_i, c).text()
                     if model.item(row_i, c) is not None else "")
                    for c in range(model.columnCount())).lower()
                hide = text not in row
            else:
                hide = False
            self.next_view.setRowHidden(row_i, root, hide)
            if hide and sel is not None and sel.isRowSelected(row_i, root):
                sel.select(QItemSelection(model.index(row_i, 0),
                                          model.index(row_i, last_col)),
                           QItemSelectionModel.Deselect)

    def _sorted_next_entries(self):
        """The cached Next entries ordered by the current sort key/direction.

        Size sorts numerically (not as the "12K"/"1M" display text); Type and
        Size group folders together (they carry no extension or size)."""
        key, order = self._next_sort
        reverse = (order == Qt.DescendingOrder)

        def sort_key(e):
            is_dir, size, name = e
            if key == "size":
                return (0 if is_dir else 1, size or 0, name.lower())
            if key == "type":
                return (0 if is_dir else 1, self._next_type_text(name).lower(),
                        name.lower())
            return (name.lower(),)      # name: plain alphabetical, A first
        return sorted(self._next_entries, key=sort_key, reverse=reverse)

    def on_ls_failed(self, path):
        """A listing could not be opened on the Next: the folder is gone.

        Happens when the folder we tried to restore on reconnect (or navigated
        into) no longer exists. Drop back to the root of the same drive so the
        pane recovers (and a missing drive root falls back to the default "/").
        """
        drive = _re_drive_of(path)
        if drive and drive in self._invalid_drives:
            # The Next refused the DRIVE (9.7.69): on_invalid_drive, which
            # the worker reports first, already took the pane to C:/.
            self._resume_try = None
            return
        if (self._resume_try and drive and drive != "C"
                and _norm_remote_dir(path) == self._resume_try):
            # The folder a reconnection tried to go back to is gone
            # (9.7.69): C:/, not that drive's root.
            self._resume_try = None
            self._log(f"{path}: no such folder on the Next — returning to "
                      f"{RE_SAFE_START_DIR}.")
            self._on_toast("Folder unavailable",
                           ui_tr_now("{path} no longer exists on the Next.\n"
                                     "Returned to {root}.").format(
                                         path=path, root=RE_SAFE_START_DIR),
                           "yellow")
            self._cwd = RE_SAFE_START_DIR
            self.refresh()
            return
        root = f"{drive}:/" if drive else "/"
        if (path or "/") in ("/", root):
            if (path or "/") == "/" or not drive:
                return               # root itself failed: nothing better to do
            root = "/"               # a drive root failed: back to the default
        self._log(f"{path}: no such folder on the Next — returning to {root}.")
        self._on_toast("Folder unavailable",
                       ui_tr_now("{path} no longer exists on the Next.\n"
                                 "Returned to {root}.").format(
                                     path=path, root=root),
                       "yellow")
        self._cwd = root
        self.refresh()

    def _remember_remote_cwd(self, path):
        """Record the current Next folder for restore-on-reconnect, notifying the
        host (which persists it, per machine since 9.5.14) only when the folder
        — or the MACHINE it belongs to — actually changes: two Nexts sitting on
        the same path must still each get their own entry."""
        norm = _norm_remote_dir(path)
        addr = self._active_addr()
        if norm != self._remote_start_dir or addr != self._remote_cwd_addr:
            self._remote_start_dir = norm
            self._remote_cwd_addr = addr
            self._on_remote_cwd_changed(norm, addr)

    # ==================================================================
    #  column sort (persisted per pane; default Name ascending)
    # ==================================================================
    def _save_sort(self, which, key, order):
        self._on_sort_changed(which, _re_sort_to_str(key, order))

    def _apply_local_sort(self):
        """Apply the restored local-pane sort without it counting as a user edit."""
        key, order = self._local_sort
        self._restoring_sort = True
        try:
            self.local_view.sortByColumn(RE_LOCAL_SORT_COL.get(key, 0), order)
        finally:
            self._restoring_sort = False

    def _on_local_sort_changed(self, column, order):
        # Fired by the header on every sort change; ignore the programmatic one we
        # trigger while restoring, persist the rest.
        if self._restoring_sort:
            return
        key = RE_LOCAL_SORT_KEY.get(column, "name")
        self._local_sort = (key, order)
        self._save_sort("local", key, order)

    def _apply_next_sort_indicator(self):
        key, order = self._next_sort
        self.next_view.header().setSortIndicator(RE_NEXT_SORT_COL.get(key, 0), order)

    def _on_next_header_clicked(self, column):
        # Clicking the current column flips direction; a different column starts
        # ascending. We sort the cached listing ourselves and repaint.
        key = RE_NEXT_SORT_KEY.get(column, "name")
        cur_key, cur_order = self._next_sort
        if key == cur_key:
            order = (Qt.AscendingOrder if cur_order == Qt.DescendingOrder
                     else Qt.DescendingOrder)
        else:
            order = Qt.AscendingOrder
        self._next_sort = (key, order)
        self._apply_next_sort_indicator()
        self._save_sort("next", key, order)
        self._rebuild_next_rows()

    def on_got(self, remote, local_path):
        self._log(f"Downloaded {remote} -> {local_path}")
        # The pane saw the file created, not grown: read the folder again, or
        # it stays "0 B" (rescan_local_dir). At most once per interval, never
        # restarted, so a batch of hundreds of files re-lists a few times and
        # the last file is always followed by one.
        if (self._under_browse_dir(local_path)
                and not self._got_rescan_timer.isActive()):
            self._got_rescan_timer.start()
        # a paste from another Next (9.7.61)
        self._xnext_step(True, remote, local_path)
        self._op_step_done(f"Downloaded {posixpath.basename(remote.rstrip('/')) or remote}")

    def on_put_done(self, ok, remote):
        self._log(f"Uploaded -> {remote}" if ok else f"Upload failed: {remote}")
        if not ok:
            self._cut_fail_head()
            # The Next abandoned the pull (e.g. locked/read-only destination).
            self._record_op_failure(
                f"Upload failed: {posixpath.basename(remote.rstrip('/')) or remote}")
        # Only refresh when the file landed in the folder we're looking at, so a
        # recursive folder upload doesn't fire one listing per file.
        if self._in_cwd(remote):
            self.refresh()
        self._op_step_done(f"Uploaded {posixpath.basename(remote.rstrip('/')) or remote}")

    # The exact guidance the user sees when a remote write is refused by the
    # far side's OS protection. A constant so the toast, the log and the tests
    # speak with one voice.
    OSP_TITLE = "🛡  Remote OS protection"
    OSP_MESSAGE = (
        "Write access appears to be blocked in the remote operating system. "
        "If you are using ZX Next Remote as the listener, please check its "
        "\"OS protection\" setting and customise the restricted directory "
        "list if appropriate."
    )

    def on_os_protected(self, op, path):
        """A remote WRITE (mkdir/rmdir/rm/rename/copy — or an upload: a
        put refused with the marked 'F'+OSP block) was refused by the far
        side's OS protection. Retrying — or grinding through the rest of a
        batch — would only repeat the refusal, so stop the operation and say
        exactly what to check: the block is on the OTHER machine's settings,
        not here."""
        self._log(f"{op} {path}: BLOCKED by remote OS protection")
        self._on_toast(self.OSP_TITLE, self.OSP_MESSAGE, "red")
        self._record_op_failure(
            f"{op} blocked by remote OS protection: "
            f"{posixpath.basename(path.rstrip('/')) or path}")
        # Stop the batch like a user cancel: drop what is still queued (an
        # in-flight transfer finishes on its own) and delete no further move
        # sources. Force _op_quiet_failures off so the end-of-op toast lists
        # this even inside the paste precheck.
        if self._op_active and not self._op_cancelled:
            self._op_cancelled = True
            self._op_quiet_failures = False
            drained = self._drain_op_queue()
            # + the gets a paste from another Next had not sent yet (9.7.61):
            # they sit in no queue, so the drain cannot count them.
            self._op_completed += (int(drained or 0)
                                   + self._xnext_drop_pending())
            self._cut_jobs.clear()
        self._xnext_step(False)
        self._op_step_done()

    def on_next_aborted(self, kind, path):
        """The user of a ZX Next Remote 1.14.0+ pressed BREAK during a
        transfer and answered Yes. The Next already removed its partial
        file (a put) or the worker removed this PC's (a get); the command
        gets its own failure report as usual. This stops what is still
        queued - the Cancel button's own path - and says why."""
        self._log(f"{kind} {path}: aborted on the Next (BREAK).")
        self._on_toast(
            "Transfer aborted on the Next",
            ui_tr_now("The transfer of {name} was stopped on the Next "
                      "(BREAK). The partial file was removed.").format(
                          name=posixpath.basename(str(path).rstrip("/"))
                          or str(path)),
            "yellow")
        self._on_op_cancel()

    def on_invalid_drive(self, letters):
        """A .sync5 dot 5.9.16+ refused a command because its path names a
        drive NextZXOS has not mounted ('F'+DRV). The command gets its own
        failure report as usual; this says WHY, with the toast the drive
        combo already uses for a letter the dot did not report."""
        letters = [c for c in str(letters or "") if c.isalpha()]
        if not letters:
            return
        unknown = [c for c in letters if c not in (self._drives or [])]
        letter = (unknown or letters)[0]
        self._log(f"Drive {letter}: is not mounted on this Next - the Next "
                  "refused the command (invalid drive).")
        self._on_toast(
            "Drive not mounted",
            ui_tr_now("Drive {letter}: is not mounted on this Next.\n"
                      "Mount it on the Next, then reconnect.").format(
                          letter=letter),
            "yellow")
        # A Next that is NOT the one on show said so (its operation carries
        # on while another Next is shown): the pane, its folder and its
        # drive memory are the other Next's - left alone. Tolerant of a
        # bare stand-in object (the tests drive this method on one).
        _off_show = getattr(self, "_seat_off_show", None)
        if _off_show is not None and _off_show():
            return
        # 9.7.69: a pane sitting on that drive always goes back to C:/ and
        # its root. The letter is remembered for this connection so the
        # listing failure that follows the same refusal does not send the
        # pane to that drive's root (on_ls_failed).
        self._invalid_drives.add(letter)
        if self._connected and _re_drive_of(self._cwd) == letter:
            self._resume_try = None
            self._parked_dir = None
            self._cwd = RE_SAFE_START_DIR
            self._log(f"Returning to {RE_SAFE_START_DIR}.")
            self.refresh()
            self._query_free("C")

    def on_op_done(self, ok, op, path):
        self._log(f"{op} {path}: {'ok' if ok else 'FAILED'}")
        # A failed mkdir usually just means the folder already exists, so the many
        # mkdirs of a recursive upload stay quiet; a deliberate New Folder opts in
        # via _op_toast_mkdir. rmdir/rm/rename failures are always real.
        if not ok and (op != "mkdir" or self._op_toast_mkdir):
            self._record_op_failure(
                f"{op} failed: {posixpath.basename(path.rstrip('/')) or path}")
        if self._in_cwd(path):
            self.refresh()
        self._op_step_done(f"{op} {posixpath.basename(path.rstrip('/')) or path}")

    def on_error(self, msg=None):
        # Any error while a move's transfer is draining means we must not delete
        # its source. It also counts as that command reporting back, and (during an
        # operation) is worth surfacing to the user - e.g. a failed/dropped get.
        self._cut_fail_head()
        if msg and self._op_active:
            self._record_op_failure(str(msg))
        self._xnext_step(False)            # a paste from another Next (9.7.61)
        self._op_step_done()

    def on_marked(self, token):
        """A queued move barrier was reached: the head job's transfer is done.

        Any follow-on deletes are queued *before* this marker is counted, so the
        operation stays active until they too complete.
        """
        job = None
        if self._cut_jobs:
            head = self._cut_jobs[0]
            if str(head.get("token")) == str(token):
                job = self._cut_jobs.pop(0)
        if job is None:
            # Cancelled, out of step, or not a move marker: just count it.
            self._op_step_done()
            return
        if not job.get("ok", False):
            self._log(f"Move: transfer failed, kept {job['src_path']}")
        elif job["src_kind"] == "local":
            self._delete_local_after_move(job["src_path"],
                                          job.get("manifest"))
        else:
            self._delete_remote_after_move(job)
        self._op_step_done()

    def _in_cwd(self, path):
        """True if ``path``'s parent is the directory currently shown.

        Drive-aware on both sides: dirname("M:/x") yields the bare "M:", which
        _re_norm_dir turns back into the "M:/" root form the cwd uses."""
        parent = _re_norm_dir(posixpath.dirname(path.rstrip("/")) or "/")
        cwd = self._cwd
        if not (cwd.startswith("/") or _re_drive_of(cwd)):
            cwd = "/" + cwd
        return parent == _re_norm_dir(cwd.rstrip("/") or "/")

    # ==================================================================
    #  Next pane
    # ==================================================================
    @staticmethod
    def _next_type_text(name):
        # Mirror the SD-card image tree: the "type" is the extension after
        # the last dot (shared with the local pane's Type column).
        return _ext_type_text(name)

    def _add_next_row(self, name, is_dir, size, is_updir=False):
        name_item = QStandardItem(self._dir_icon if is_dir else self._file_icon, name)
        name_item.setData(".." if is_updir else _posix_join(self._cwd, name), RE_PATH_ROLE)
        name_item.setData(bool(is_dir), RE_ISDIR_ROLE)
        name_item.setEditable(False)
        if is_updir:
            type_item = QStandardItem("")
            size_item = QStandardItem("")
        elif is_dir:
            type_item = QStandardItem("DIR")
            size_item = QStandardItem("")
        else:
            type_item = QStandardItem(self._next_type_text(name))
            size_item = QStandardItem(_human_size(size))
        type_item.setEditable(False)
        size_item.setEditable(False)
        self.next_model.appendRow([name_item, type_item, size_item])
        self._color_next_row(name_item, type_item, size_item)

    def _color_next_row(self, name_item, type_item, size_item):
        """Tint one Next row's items with the configured SD-card item colours."""
        c = self._colors
        if name_item.data(RE_PATH_ROLE) == "..":
            name_item.setForeground(c["up_directory"])
            return
        if bool(name_item.data(RE_ISDIR_ROLE)):
            name_item.setForeground(c["dir_name"])
            type_item.setForeground(c["dir_type"])
        else:
            name_item.setForeground(c["file_name"])
            type_item.setForeground(c["file_ext"])
            size_item.setForeground(c["file_size"])

    def _recolor_next(self):
        """Re-tint every row already shown in the Next pane, in place (used when
        the user changes the item colours in Settings — no re-listing needed)."""
        model = self.next_model
        for r in range(model.rowCount()):
            name_item = model.item(r, 0)
            if name_item is None:
                continue
            self._color_next_row(name_item, model.item(r, 1), model.item(r, 2))

    def set_item_colors(self, colors):
        """Push the SD Card Utility's live item colours into both panes.

        ``colors`` maps the keys up_directory/dir_name/dir_type/file_name/
        file_ext/file_size/general_text to QColor (the host's ``img_color_*``
        values). Missing keys keep their current value. The shared ``_colors``
        dict is mutated in place so the local model repaints in the new colours
        and the Next rows are re-tinted immediately.
        """
        if not colors:
            return
        for key, value in colors.items():
            if key in self._colors and value is not None:
                self._colors[key] = QColor(value)
        self._recolor_next()
        # The local model reads _colors live in data(); a repaint re-queries it.
        self.local_view.viewport().update()

    def refresh(self):
        # The listing is the pane's: nothing is asked on behalf of a Next
        # that is not the one on show (a report of its operation, which
        # carries on while another Next is shown, lands here too).
        if self._seat_off_show():
            return
        # Suppressed while an operation runs on the Next on show (a single
        # listing happens when it ends), so mid-batch completions don't
        # flood the queue with listings. An operation on ANOTHER Next
        # suppresses nothing: the Next on show lists normally.
        if self._connected and not self._block_refresh():
            self._enqueue_raw(("ls", self._cwd))

    def _block_refresh(self):
        bag = self._driven_bag()
        return bag is not None and bag._op_active

    def _next_refresh_clicked(self):
        """The Next pane's Refresh button."""
        if not self._nav_refused():
            self.refresh()

    def _next_up_clicked(self):
        """The Next pane's Up button."""
        if not self._nav_refused():
            self._next_up()

    def _nav_refused(self):
        """True while an operation runs on the Next on show: the pane's
        navigation is blocked with its widgets (_apply_next_enabled), and
        the entry points that have no guard of their own ask here as well -
        what a running operation queues is built from the folder shown."""
        return self._block_wanted()

    def _at_drive_root(self):
        """True when the cwd is a root ("/" or "X:/") — nowhere further up."""
        rest = self._cwd[2:] if _re_drive_of(self._cwd) else self._cwd
        return rest in ("/", "")

    def _next_up(self):
        if not self._at_drive_root():
            self._cwd = _re_norm_dir(
                posixpath.dirname(self._cwd.rstrip("/")) or "/")
            self.refresh()

    def _on_next_path_edit(self):
        """ENTER in the Next path box: jump the pane to the typed folder.

        A typed drive letter is checked against the known set first —
        merely opening a path on an unmounted drive CRASHES the dot (the
        hardware rule '+ Drive' warns about), so an unknown letter is
        refused with a pointer at '+ Drive' instead of being probed. A
        folder that turns out not to exist is handled like any dead
        listing (on_listing_failed backs off to the drive root)."""
        if not self._connected or self._nav_refused():
            return
        raw = (self.next_path_edit.text() or "").strip().strip('"')
        self.next_path_edit.setModified(False)
        if not raw:
            self.next_path_edit.setText(self._cwd)
            return
        path = _norm_remote_dir(raw)
        drive = _re_drive_of(path)
        known = self._known_drives()
        if drive and known and drive not in known:
            if self._drives_probed():
                self._log(f"Drive {drive}: is not mounted on this Next (it "
                          "reports " + " ".join(known) + ").")
            else:
                self._log(f"Unknown Next drive {drive}: — use '+ Drive' to "
                          "add an extra SD reader/partition letter first.")
            self.next_path_edit.setText(self._cwd)
            return
        self._cwd = path
        self.refresh()

    def _next_double_clicked(self, index):
        item = self.next_model.itemFromIndex(index.siblingAtColumn(0))
        if item is None or self._nav_refused():
            return
        if item.data(RE_PATH_ROLE) == "..":
            self._next_up()
            return
        if bool(item.data(RE_ISDIR_ROLE)):
            self._cwd = item.data(RE_PATH_ROLE)
            self.refresh()

    def _selected_next_entries(self):
        out = []
        # ROW order, not selection order: selectedRows answers in RANGE
        # order, and once the Search filter has punched holes in the
        # selection a Ctrl-A comes back as (measured) gamma, epsilon,
        # alpha - which _remote_zip would then name the archive after.
        # Sorting by row is simply what the user sees.
        for ix in sorted(self.next_view.selectionModel().selectedRows(0),
                         key=lambda ix: ix.row()):
            # A row the Search filter has hidden is not a target,
            # however it came to be selected: the selection model knows
            # nothing about view-level hiding (measured), and every
            # caller of this method deletes, renames, downloads or drags
            # what it returns. _apply_next_filter deselects as it hides;
            # this holds even if some later path hides a row without
            # going through it.
            if self.next_view.isRowHidden(ix.row(), ix.parent()):
                continue
            item = self.next_model.itemFromIndex(ix)
            if item is None:
                continue
            path = item.data(RE_PATH_ROLE)
            if not path or path == "..":
                continue
            out.append((path, bool(item.data(RE_ISDIR_ROLE))))
        return out

    def _next_context_menu(self, pos):
        if not self._connected:
            return
        menu = QMenu(self)
        # "Start <emulator> with <file>" at the top, mirroring the SD Card tab's
        # image pane: the file lives on the Next, so it is downloaded to the PC
        # first and the emulator started on that copy (see
        # _emulator_start_from_next). Offered for a single selected file only.
        emu_next = []
        _sel_now = self._selected_next_entries()
        if len(_sel_now) == 1 and not _sel_now[0][1]:
            for entry in self._emulator_entries(_sel_now[0][0]):
                emu_next.append((menu.addAction(entry.label), entry))
            if emu_next:
                menu.addSeparator()
        act_new = menu.addAction(ui_tr_now("New Folder…"))
        act_get = menu.addAction(ui_tr_now("Download (:<-)"))
        act_size = menu.addAction(ui_tr_now("Get size"))
        act_unzip = menu.addAction(ui_tr_now("Remote Unzip file"))
        act_rzip = menu.addAction(ui_tr_now("Remote Zip"))
        act_copy = menu.addAction(ui_tr_now("Copy"))
        act_cut = menu.addAction(ui_tr_now("Cut"))
        act_paste = menu.addAction(ui_tr_now("Paste"))
        act_ren = menu.addAction(ui_tr_now("Rename…"))
        act_del = menu.addAction(ui_tr_now("Delete"))
        act_ref = menu.addAction(ui_tr_now("Refresh"))
        sel = self._selected_next_entries()
        # Rename and Get size act on exactly one item.
        act_ren.setEnabled(len(sel) == 1)
        act_size.setEnabled(len(sel) == 1)
        # "Remote Unzip file" only appears for a single selected .zip FILE;
        # "Remote Zip" whenever something is selected. Both work PC-side
        # (download -> unzip/zip -> upload): the dot cannot run .unzip
        # itself while .sync occupies the dot page.
        act_unzip.setVisible(len(sel) == 1 and not sel[0][1]
                             and sel[0][0].lower().endswith(".zip"))
        act_rzip.setVisible(bool(sel))
        act_copy.setEnabled(bool(sel))
        act_cut.setEnabled(bool(sel))
        # Paste: a local clipboard uploads here; a copied Next clipboard is
        # duplicated ON the Next itself via the dot's rcpy (v5.2+) - or,
        # when it was filled on ANOTHER seated Next, fetched from that
        # machine and uploaded here (9.7.61, _paste_other_next_into_next).
        act_paste.setEnabled(bool(self._clip) or self._os_clip() is not None)
        chosen = menu.exec(self.next_view.viewport().mapToGlobal(pos))
        for act, entry in emu_next:
            if chosen == act:
                self._emulator_start_from_next(_sel_now[0][0], entry)
                return
        if chosen == act_new:
            self._new_folder()
        elif chosen == act_get:
            self._get_selected()
        elif chosen == act_size:
            self._get_size_selected()
        elif chosen == act_unzip:
            self._remote_unzip(sel[0][0])
        elif chosen == act_rzip:
            self._remote_zip(sel)
        elif chosen == act_copy:
            self._copy_next("copy")
        elif chosen == act_cut:
            self._copy_next("cut")
        elif chosen == act_paste:
            self._paste_into_next()
        elif chosen == act_ren:
            self._rename_selected()
        elif chosen == act_del:
            self._delete_selected()
        elif chosen == act_ref:
            self.refresh()

    def _new_folder(self):
        if not self._connected or self._busy_refused():
            return
        name, ok = QInputDialog.getText(self, ui_tr_now("New Folder"), ui_tr_now("New folder in {path}:").format(path=self._cwd))
        if ok and name.strip():
            target = _posix_join(self._cwd, name.strip())
            self._run_op("Creating folder on the Next…",
                         lambda: self._enqueue(("mkdir", target)),
                         toast_mkdir_fail=True, detachable=True)

    def _rename_selected(self):
        if not self._connected or self._busy_refused():
            return
        entries = self._selected_next_entries()
        if len(entries) != 1:
            self._log("Select exactly one Next item to rename.")
            return
        path, _is_dir = entries[0]
        old_name = posixpath.basename(path.rstrip("/")) or path
        new_name, ok = QInputDialog.getText(
            self, ui_tr_now("Rename"), ui_tr_now("Rename '{name}' to:").format(name=old_name), text=old_name)
        new_name = new_name.strip()
        if not ok or not new_name or new_name == old_name:
            return
        if "/" in new_name or "\\" in new_name:
            self._log("Rename: enter a name only, not a path.")
            return
        parent = _re_norm_dir(posixpath.dirname(path.rstrip("/")) or "/")
        target = _posix_join(parent, new_name)
        self._run_op("Renaming on the Next…",
                     lambda: self._enqueue(("rename", path, target)),
                     detachable=True)

    def _get_size_selected(self):
        """rfsize: measure the selected file or whole folder ON the Next
        ('S', dot v5.2+) - rcpy's "will the copy fit" companion. Runs as an
        indeterminate operation so the busy animation shows while the Next
        walks the tree (that can take a while on big folders); the worker's
        op_done closes the op, then on_fsize pops the result dialog."""
        if not self._connected or self._busy_refused():
            return
        entries = self._selected_next_entries()
        if len(entries) != 1:
            self._log("Select exactly one Next item to measure.")
            return
        path, _is_dir = entries[0]
        self._run_op("Measuring size on the Next…",
                     lambda: self._enqueue(("fsize", path)),
                     determinate=False)

    def on_fsize(self, path, data):
        """rfsize result. A pending paste precheck consumes its own paths
        silently (a failed measure there just means "size unknown"). Otherwise
        it is the user's Get Size: pop the result dialog (data = None needs no
        second report — the op_done(False, "size", path) that preceded it
        already raised the standard failure toast)."""
        pc = self._precheck
        if pc is not None and path in pc["paths"]:
            if data is None:
                pc["unknown"] = True
            else:
                pc["bytes"] += int(data.get("bytes", 0))
                pc["files"] += int(data.get("files", 0))
            return
        if data is None:
            return
        n = int(data.get("bytes", 0))
        # Out of the seat context: the dialog's event loop runs other
        # handlers, which must not inherit this report's seat.
        self._out_of_seat(
            QMessageBox.information,
            self, ui_tr_now("Size on the Next"),
            f"{path}\n\n"
            + ui_tr_now("Files:  {files}\nFolders:  {folders}\n"
                        "Total size:  {size} bytes  ({pretty})").format(
                files=f"{int(data.get('files', 0)):,}",
                folders=f"{int(data.get('dirs', 0)):,}",
                size=f"{n:,}", pretty=self._fmt_free(n)))

    def _delete_selected(self):
        entries = self._selected_next_entries()
        if not entries or self._busy_refused():
            return
        names = "\n".join(p for p, _ in entries)
        if QMessageBox.question(
                self, ui_tr_now("Delete"),
                ui_tr_now("Delete on the Next? Folders are deleted "
                          "with everything inside them.")
                + f"\n\n{names}") != QMessageBox.Yes:
            return

        # Folders go through the worker's recursive rmtree walk: esxDOS rmdir
        # only removes *empty* folders, so a bare rmdir on a folder with content
        # fails and deletes nothing.
        def go():
            for path, is_dir in entries:
                self._enqueue(("rmtree" if is_dir else "rm", path))
        self._run_op("Deleting on the Next…", go, detachable=True)

    def _next_key_press(self, event):
        # Ctrl+C / Ctrl+X copy or cut the Next selection; Ctrl+V pastes local
        # clipboard items here (upload). Delete / F2 mirror the context-menu
        # Delete / Rename.
        if event.matches(QKeySequence.StandardKey.Copy):
            self._copy_next("copy")
            return
        if event.matches(QKeySequence.StandardKey.Cut):
            self._copy_next("cut")
            return
        if self._connected:
            if event.matches(QKeySequence.StandardKey.Paste):
                self._paste_into_next()
                return
            if event.key() == Qt.Key.Key_Delete:
                self._delete_selected()
                return
            if event.key() == Qt.Key.Key_F2:
                self._rename_selected()
                return
        QTreeView.keyPressEvent(self.next_view, event)

    # ==================================================================
    #  copy / cut / paste (internal buffer shared between the two panes)
    # ==================================================================
    def _on_os_clipboard_changed(self):
        self._os_clip_newer = True

    def _os_clip(self):
        """(paths, mode) when files copied in the operating system are what
        a Paste should take, else None. They win over this widget's own
        clipboard only when they are the more recent copy."""
        if self._clip and not self._os_clip_newer:
            return None
        paths = [p for p in os_clipboard_files() if os.path.exists(p)]
        if not paths:
            return None
        return paths, ("cut" if os_clipboard_is_cut() else "copy")

    def _os_clip_taken(self, mode):
        """A cut is consumed by its paste: empty the system clipboard so a
        second Paste cannot move files that are no longer there."""
        if mode == "cut":
            try:
                QGuiApplication.clipboard().clear()
            except Exception:
                pass

    def _copy_next(self, mode="copy"):
        entries = self._selected_next_entries()
        if entries:
            self._os_clip_newer = False
            self._clip = ("next", entries, mode)
            # Remember the machine these paths are ON (9.7.61). Tied to
            # this very clip tuple, so a clipboard put there any other way
            # reads as "origin unknown" instead of inheriting this one.
            self._clip_origin = (self._clip, self._conn_epoch,
                                 self._peer_active, self._active_addr())
            verb = "Cut" if mode == "cut" else "Copied"
            if mode == "cut":
                self._log(f"{verb} {len(entries)} Next item(s). Paste in the "
                          "local pane to move them to the PC.")
            else:
                self._log(f"{verb} {len(entries)} Next item(s). Paste in the "
                          "local pane to download, or in a Next folder to "
                          "duplicate them ON the Next (dot v5.2+, works "
                          "across partitions)"
                          + (" - or switch to another connected Next and "
                             "paste there to copy them across."
                             if len(self._peer_map) > 1 else "."))

    def _copy_local(self, mode="copy"):
        paths = [p for p in self._selected_local_paths() if os.path.exists(p)]
        if paths:
            self._os_clip_newer = False
            self._clip = ("local", paths, mode)
            self._clip_origin = None
            verb = "Cut" if mode == "cut" else "Copied"
            self._log(f"{verb} {len(paths)} local item(s). Paste in the Next "
                      "pane to " + ("move" if mode == "cut" else "upload")
                      + ", or in a local folder to "
                      + ("move" if mode == "cut" else "copy") + " it there.")

    def _paste_into_next(self):
        # Paste into the current Next directory. Local clipboard: copy =
        # upload, cut = upload then delete the local source once confirmed.
        # NEXT clipboard (copy): duplicate the items ON the Next itself via
        # the dot's rcpy command (v5.2+) - no data crosses the wire, and it
        # works across partitions (paste under a different drive's cwd).
        os_clip = self._os_clip()
        if not self._connected or not (self._clip or os_clip):
            return
        if self._busy_refused():   # BEFORE any branch can consume a cut clip
            return
        if os_clip is not None:
            # Files copied (or cut) in the operating system: an upload, or a
            # move, exactly as for items copied in the local pane.
            paths, mode = os_clip
            self._log(f"Pasting {len(paths)} item(s) "
                      f"{'cut' if mode == 'cut' else 'copied'} in the "
                      "operating system into the Next folder.")
            self._os_clip_taken(mode)
            if mode == "cut":
                self._run_op("Moving to the Next…",
                             lambda: self._move_local_paths_to_next(paths),
                             determinate=False, detachable=True)
            else:
                self._run_op("Uploading to the Next…",
                             lambda: self._put_paths(paths),
                             detachable=True)
            return
        if self._clip[0] == "next":
            _kind, entries, mode = self._clip
            if mode == "cut":
                # A within-Next move isn't offered: cut Next items paste into
                # the LOCAL pane (move to the PC); same-drive moves are what
                # Rename is for.
                self._log("Cut Next items paste into the local pane (move to "
                          "the PC). To duplicate on the Next use Copy; to "
                          "move/rename use Rename.")
                return
            # WHOSE card are these paths on (9.7.61)? Copied on one Next and
            # pasted after the pane switched to another, they used to be
            # handed to the dot's rcpy on the machine driven NOW - which
            # looked for the first Next's paths on its own card ("rcpy:
            # files only" on the far screen) and pasted nothing.
            where, src_sid = self._clip_source()
            if where == "gone":
                self._clip_source_gone()
                return
            if where == "other":
                self._paste_other_next_into_next(src_sid, list(entries))
                return
            base = self._cwd
            jobs = []
            for path, _is_dir in entries:
                name = posixpath.basename(path.rstrip("/")) or path
                dst = _posix_join(base, name)
                # Guard rcpy's infinite trap (folder into itself: the Next-side
                # walk would re-read its own growing output forever) and the
                # pointless self-overwrite. FAT is case-insensitive -> lower().
                s = path.rstrip("/").lower()
                d = dst.rstrip("/").lower()
                if d == s or d.startswith(s + "/"):
                    self._log(f"copy: skipped {path} (destination equals or "
                              "is inside the source)")
                    continue
                jobs.append((path, dst))
            if not jobs:
                return
            # Will it fit? Measure every source (rfsize) and re-read the
            # destination drive's free space BEFORE any rcpy is allowed to
            # start; _precheck_evaluate then blocks the copy with a clear
            # message when it cannot fit, or launches it (with the measured
            # totals driving the progress bar).
            self._start_rcpy_precheck(jobs)
            return
        _kind, paths, mode = self._clip
        paths = list(paths)
        if mode == "cut":
            self._clip = None            # a cut is consumed by its paste
            self._run_op("Moving to the Next…",
                         lambda: self._move_local_paths_to_next(paths),
                         determinate=False, detachable=True)
        else:
            self._run_op("Uploading to the Next…",
                         lambda: self._put_paths(paths), detachable=True)

    # ==================================================================
    #  Next -> Next paste: free-space precheck, then the rcpy itself
    # ==================================================================
    def _start_rcpy_precheck(self, jobs):
        """Stage 1 of a Next->Next paste: rfsize every source, then re-read
        the DESTINATION drive's free space (queued after the sizes, so it is
        the freshest figure the Next can give). on_fsize/on_free_space feed
        the results in; _precheck_evaluate decides."""
        pc = {
            "jobs": jobs,
            "paths": {p for p, _ in jobs},
            "bytes": 0, "files": 0,
            "unknown": False,       # any rfsize failed -> sizes unreliable
            "free": None, "free_seen": False,
            "sizes_done": False,
            "drive": self._cwd_drive(),
        }

        def go():
            # Set inside the op (i.e. after _run_op's guards passed): a
            # pending precheck blocks _run_op, so it must never be armed for
            # an op that was refused.
            self._precheck = pc
            for path, _ in jobs:
                self._enqueue(("fsize", path))
            # The free-space query rides _enqueue_raw (its reply emits no
            # op_done, so it must not count toward the op) and is queued
            # AFTER the sizes: the worker answers in order, so the figure
            # arrives last — a true last-moment reading.
            self._enqueue_raw(("free", pc["drive"]))
        self._run_op("Checking space on the Next…", go, determinate=False,
                     quiet_failures=True, on_done=self._precheck_sizes_done)

    def _precheck_sizes_done(self, _ok, _fails):
        """Stage 1's operation ended (every rfsize replied). The free-space
        figure normally arrives just after (queued behind the sizes); a guard
        timer makes sure a lost reply can't strand the paste silently."""
        pc = self._precheck
        if pc is None:
            return
        if not self._connected:
            self._precheck = None
            return
        pc["sizes_done"] = True
        if pc["free_seen"]:
            self._precheck_evaluate()
        else:
            # Bound to this seat: it reads THIS seat's pending check.
            self._op_timer(20000, self._precheck_free_timeout, pc)

    def _precheck_free_timeout(self, pc):
        if self._precheck is pc and not pc["free_seen"]:
            self._log("Free-space reply never arrived; copying without the "
                      "space check.")
            pc["free_seen"] = True          # proceed with free unknown (None)
            self._precheck_evaluate()

    def _precheck_evaluate(self):
        """Stage 2: sizes and free space are in. Refuse the paste outright when
        the copy cannot fit; otherwise launch the rcpy operation, armed with
        the measured totals so its progress bar tracks the heartbeats."""
        pc, self._precheck = self._precheck, None
        if pc is None or not self._connected:
            return
        total, files, free = pc["bytes"], pc["files"], pc["free"]
        drive = pc["drive"]
        if free is not None and not pc["unknown"] and total > free:
            over = total - free
            self._log(f"rcpy refused: needs {total:,} bytes but drive {drive} "
                      f"has only {free:,} free ({over:,} bytes short).")
            # Out of the seat context, like every dialog raised from a
            # report (see _out_of_seat).
            self._out_of_seat(
                QMessageBox.critical,
                self, ui_tr_now("Not enough space on the Next"),
                ui_tr_now("This copy needs {need} bytes ({need_h}), "
                          "but drive {drive}: only has {free} bytes "
                          "({free_h}) free.\n\nIt exceeds the available "
                          "remote space by {over} bytes ({over_h}).\n\n"
                          "The copy was not started.").format(
                    need=f"{total:,}", need_h=self._fmt_free(total),
                    drive=drive, free=f"{free:,}",
                    free_h=self._fmt_free(free), over=f"{over:,}",
                    over_h=self._fmt_free(over)),
                QMessageBox.StandardButton.Close)
            return
        if pc["unknown"] or free is None:
            self._log("Could not verify the copy's size against the free "
                      "space; copying anyway.")
            total = files = 0               # no totals -> marquee progress
        self._start_rcpy(pc["jobs"], total, files)

    def _start_rcpy(self, jobs, bytes_total, files_total):
        """The rcpy operation proper. With totals from the precheck the
        progress bar is driven by the Next's 'D' heartbeats (see
        on_op_progress); without them it shows the busy bar. Its panel has
        no Cancel button — a Next-side copy can't be interrupted. Nothing
        else is blocked meanwhile but this Next's pane: the local pane stays
        usable and another Next can be shown (the "continue in the
        background" button the modal dialog needed is gone with it)."""
        def go():
            for path, dst in jobs:
                self._enqueue(("rcpy", path, dst))
            self._log(f"Copying {len(jobs)} item(s) on the Next …")
        self._run_op(
            "Copying on the Next…", go,
            determinate=bool(bytes_total or files_total),
            bytes_total=bytes_total, files_total=files_total,
            detachable=True, cancellable=False)

    # ==================================================================
    #  a Next clipboard pasted while ANOTHER Next is driven (9.7.61)
    # ==================================================================
    def _clip_source(self):
        """Where a "next" clipboard's items live, relative to the machine
        the pane drives NOW: ``("here", None)``, ``("other", sid)`` -
        another SEATED Next, reachable through its own queue - or
        ``("gone", None)``.

        The sid is exact while the connection the copy was made under still
        stands. Once it ended, or that session left the roster, the machine
        may be back under a new sid, so the ADDRESS decides - the key the
        per-machine folders, names and colours already use - but only when
        exactly ONE seat has it: two emulators on this PC share an address,
        and guessing between two cards is how files get copied from the
        wrong one. An origin nobody recorded (a clipboard filled before any
        roster arrived, a bare widget) reads as "here", which is what every
        paste meant before 9.7.61."""
        origin = self._clip_origin
        if origin is None or origin[0] is not self._clip:
            return ("here", None)
        _clip, epoch, sid, addr = origin
        if sid is None:
            return ("here", None)
        if epoch == self._conn_epoch and any(
                s == sid for s, _a in self._peer_map):
            return (("here", None) if sid == self._peer_active
                    else ("other", sid))
        same = [s for s, a in self._peer_map if addr and a == addr]
        if len(same) == 1:
            return (("here", None) if same[0] == self._peer_active
                    else ("other", same[0]))
        return ("gone", None)

    def _clip_source_gone(self):
        """The machine a Next clipboard was filled on is not on the line (or
        cannot be told apart from another one): say so and touch nothing.
        Running the paste against the driven machine instead is the bug
        this replaced."""
        self._log("Paste: the Next these items were copied from is no "
                  "longer connected. Copy them again.")
        self._on_toast("Paste refused",
                       "The Next these items were copied from is no longer "
                       "connected. Copy them again.", "yellow")

    def _xnext_begin(self, src_sid, entries, dest_dir, to_next):
        """Arm the DOWNLOAD leg of a paste whose source is another seated
        Next; called from inside the operation, so it is never armed for an
        op _run_op refused.

        The gets go to THAT machine's own queue - the targeted channel the
        session tabs' Disconnect and the remote updates use. A benched
        session serves its own queue at every Poll and reports through the
        same signals, so the baton, and the pane with it, never moves.

        They are sent ONE AT A TIME, each when the one before it reported
        back, for two reasons. Cancel can only drain the SHARED queue, so
        anything already parked on the other machine's would still run. And
        a session that leaves takes its queued commands with it, unreported:
        with a single command out there is exactly one report to give up on
        (_xnext_roster_changed), where a parked batch would leave the
        operation short for good."""
        job = {"src_sid": src_sid,
               "source": self._machine_text_for(src_sid) or "the other Next",
               "dst_sid": self._peer_active, "epoch": self._conn_epoch,
               "to_next": bool(to_next), "dest": dest_dir,
               "pending": list(entries), "inflight": None,
               "done": [], "failed": [], "aborted": ""}
        self._xnext = job
        # Planned now, sent one by one: the operation must not end at the
        # first report just because nothing else is queued yet.
        self._op_total += len(job["pending"])
        self._xnext_feed()
        return job

    def _xnext_feed(self):
        """Send the next get of the download leg, if it is time to."""
        job = self._xnext
        if (job is None or job["inflight"] is not None or job["aborted"]
                or not job["pending"] or self._op_cancelled):
            return
        path, is_dir = job["pending"][0]
        self._prepare_local_download_dir(job["dest"], path, is_dir)
        if self._enqueue_to(job["src_sid"], ("get", path, job["dest"])):
            job["inflight"] = job["pending"].pop(0)
            return
        # The worker no longer knows that session (or no targeted channel
        # is wired): nothing was sent, so nothing will report.
        self._xnext_abort(f"{job['source']} is no longer connected")

    def _xnext_step(self, ok, remote=None, local_path=None):
        """A command reported back while the download leg runs: settle the
        get that is out, then send the next one. ``remote`` (a success
        only) must name that get - any other download's report is not
        ours. ``local_path`` is where the worker says it landed."""
        job = self._xnext
        if job is None or job["inflight"] is None:
            return
        if ok and remote is not None and remote != job["inflight"][0]:
            return
        entry, job["inflight"] = job["inflight"], None
        if ok:
            job["done"].append(entry + (local_path,))
        else:
            job["failed"].append(entry)
        self._xnext_feed()

    def _xnext_drop_pending(self):
        """Cancel's half: the gets not sent yet never will be. Returns how
        many, for the caller to count as reported - the shared-queue drain
        cannot see them, they were never queued."""
        job = self._xnext
        if job is None:
            return 0
        n = len(job["pending"])
        job["failed"].extend(job["pending"])
        job["pending"] = []
        return n

    def _xnext_abort(self, why, lost_inflight=False):
        """Stop the download leg: nothing more is sent, and every step that
        can no longer report is counted, so the operation ends instead of
        waiting for it. ``lost_inflight``: the get that is out will never
        report either (its session left the roster)."""
        job = self._xnext
        if job is None or job["aborted"]:
            return
        job["aborted"] = why
        n = self._xnext_drop_pending()
        if lost_inflight and job["inflight"] is not None:
            job["failed"].append(job["inflight"])
            job["inflight"] = None
            n += 1
        self._log(f"Copy between Nexts stopped: {why}.")
        if self._op_active:
            self._record_op_failure(why)
            self._op_completed += n
            if self._op_completed >= self._op_total:
                self._end_operation()

    def _xnext_roster_changed(self):
        """on_peers' half of the download leg. The source session left: its
        queue went with it, so the get that is out (if any) and the ones
        not sent will never report. The baton moved off the machine the
        paste was made on: what is staged must not be uploaded to another
        card - the get that is out still reports, from the source's own
        seat, and ends the operation."""
        job = self._xnext
        if job is None or job["aborted"]:
            return
        if not any(s == job["src_sid"] for s, _a in self._peer_map):
            self._xnext_abort(
                f"{job['source']} left before the copy finished",
                lost_inflight=True)
        elif job["to_next"] and self._peer_active != job["dst_sid"]:
            self._xnext_abort("the Next the paste was made on is no longer "
                              "the driven one")

    def _xnext_source_busy(self, src_sid):
        """True (and says so) when the Next a paste would fetch FROM has an
        operation of its own running. The paste runs as an operation of the
        Next on show, with its gets on the source seat - whose reports are
        then this paste's (on_seat_event): two operations reporting from
        one seat could not be told apart."""
        if not self._seat_op_running(src_sid):
            return False
        self._log("Busy - another operation is still running; "
                  "try again when it finishes.")
        return True

    def _paste_other_next_into_local(self, src_sid, entries):
        """Paste (copy) a clipboard filled on ANOTHER seated Next into the
        local pane: a download from that machine, the pane staying on the
        one it drives."""
        if not self._connected or self._xnext_source_busy(src_sid):
            return
        dest = self._local_dir()
        source = self._machine_text_for(src_sid) or "the other Next"

        def go():
            self._xnext_begin(src_sid, entries, dest, to_next=False)

        def done(_ok, _fails):
            self._xnext = None

        self._log(f"Downloading {len(entries)} item(s) from {source} "
                  f"to {dest} …")
        self._run_op("Downloading from the other Next…", go, on_done=done)

    def _paste_other_next_into_next(self, src_sid, entries):
        """Paste a clipboard filled on ANOTHER seated Next into the folder
        shown on the driven one. No Next can read another's card, so the PC
        carries the files: stage 1 downloads them from the source machine
        into a temp folder (the sequenced, targeted gets of _xnext_begin),
        stage 2 uploads that folder's content here (_xnext_upload). The
        destination folder and machine are fixed NOW; every abort path
        removes the stage and leaves the destination untouched."""
        if self._xnext_source_busy(src_sid):
            return
        dst_dir = self._cwd
        base = self._cwd_base()
        tmp = tempfile.mkdtemp(prefix="zxnu_xnext_")
        stage = os.path.join(tmp, "dl")
        os.makedirs(stage, exist_ok=True)
        source = self._machine_text_for(src_sid) or "the other Next"

        def go():
            self._xnext_begin(src_sid, entries, stage, to_next=True)

        def stage2(_ok, _fails):
            job, self._xnext = self._xnext, None
            cancelled = self._op_cancelled
            # Deferred so _end_operation fully unwinds before the next stage.
            QTimer.singleShot(0, lambda: self._xnext_upload(
                job, cancelled, tmp, base, dst_dir))

        self._log(f"Copy between Nexts: fetching {len(entries)} item(s) "
                  f"from {source} …")
        self._run_op("Copying between Nexts: downloading…", go,
                     on_done=stage2)

    def _xnext_upload(self, job, cancelled, tmp, base, dst_dir):
        """Stage 2 of a Next -> other Next paste: upload what the download
        leg staged into the folder the paste was made in."""
        def drop(msg):
            shutil.rmtree(tmp, ignore_errors=True)
            self._log("Copy between Nexts: " + msg)

        if job is None or cancelled:
            drop("cancelled — nothing was pasted.")
            return
        if job["aborted"]:
            drop("nothing was pasted.")       # the reason is already logged
            return
        if (not self._connected or self._op_active
                or self._precheck is not None
                or self._conn_epoch != job["epoch"]
                or self._peer_active != job["dst_sid"]):
            # The machine the user pasted INTO is the one thing this stage
            # may write to. Anything else on the line now is another card.
            drop("the Next the paste was made on is no longer the driven "
                 "one — nothing was pasted.")
            return
        staged = []
        for path, is_dir, got_path in job["done"]:
            local = os.path.join(job["dest"],
                                 os.path.basename(path.rstrip("/")))
            # A file lands under the name the NEXT reported, which a
            # case-sensitive disk does not let us guess from the listing's
            # spelling: take the worker's word for it - but only for a file
            # sitting directly in the stage (for a folder that path is just
            # the last file inside it).
            if (not is_dir and got_path and os.path.isfile(got_path)
                    and os.path.normcase(os.path.abspath(
                        os.path.dirname(got_path)))
                    == os.path.normcase(os.path.abspath(job["dest"]))):
                local = got_path
            if os.path.exists(local):
                staged.append(local)
        if not staged:
            drop(f"nothing could be downloaded from {job['source']} — "
                 "nothing was pasted.")
            return
        if job["failed"]:
            self._log(f"Copy between Nexts: {len(job['failed'])} item(s) "
                      f"could not be downloaded from {job['source']}; "
                      "pasting the rest.")
        # Will it fit? The sizes are exact now (the files are here); the
        # free-space figure is the driven drive's freshest cached one.
        total = 0
        for local in staged:
            if os.path.isdir(local):
                for root, _dirs, files in os.walk(local):
                    for name in files:
                        try:
                            total += os.path.getsize(os.path.join(root, name))
                        except OSError:
                            pass
            else:
                try:
                    total += os.path.getsize(local)
                except OSError:
                    pass
        drive = _re_drive_of(dst_dir) or self._default_drive or "C"
        free = self._free_space.get(drive)
        if free is not None and total > free:
            shutil.rmtree(tmp, ignore_errors=True)
            self._log(f"Copy between Nexts refused: needs {total:,} bytes "
                      f"but drive {drive} has only {free:,} free.")
            self._on_toast(
                "Paste refused",
                ui_tr_now("This copy needs {need}, but drive {drive}: only "
                          "has {free} free.").format(
                              need=self._fmt_free(total), drive=drive,
                              free=self._fmt_free(free)),
                "red")
            return

        def go():
            for local in staged:
                if os.path.isdir(local):
                    self._enqueue_dir_upload(local, base)
                else:
                    self._enqueue(("put", local, base))

        def done(ok2, _fails2):
            shutil.rmtree(tmp, ignore_errors=True)
            if ok2:
                self._on_toast(
                    "✅  Copy between Nexts complete",
                    ui_tr_now("Copied {n} item(s) from {source} to "
                              "{dest}.").format(
                                  n=len(staged), source=job["source"],
                                  dest=dst_dir),
                    "green")

        self._log(f"Copy between Nexts: uploading {len(staged)} item(s) "
                  f"to {dst_dir} …")
        self._run_op("Copying between Nexts: uploading…", go, on_done=done)

    def _paste_into_local(self):
        # Paste the clipboard into the current local directory. Next items:
        # copy = download, cut = download then delete the Next source once
        # confirmed. Local items: copy = duplicate here, cut = move here.
        os_clip = self._os_clip()
        if os_clip is not None:
            # Files copied (or cut) in the operating system land in the
            # folder this pane shows, like a drop.
            paths, mode = os_clip
            self._log(f"Pasting {len(paths)} item(s) "
                      f"{'cut' if mode == 'cut' else 'copied'} in the "
                      "operating system into the local folder.")
            self._os_clip_taken(mode)
            self._copy_paths_into_local(paths, self._local_dir(),
                                        move=(mode == "cut"), dup_in_place=True)
            return
        if not self._clip:
            return
        if self._clip[0] == "local":
            _kind, paths, mode = self._clip
            paths = [p for p in paths if os.path.exists(p)]
            if mode == "cut":
                self._clip = None            # a cut is consumed by its paste
            self._copy_paths_into_local(paths, self._local_dir(),
                                        move=(mode == "cut"), dup_in_place=True)
            return
        if self._busy_refused():   # BEFORE the Next branch can consume a cut
            return
        _kind, entries, mode = self._clip
        entries = list(entries)
        # The items may be on ANOTHER seated Next than the one driven now
        # (9.7.61, see _clip_source). A plain get would then fetch the
        # driven machine's same-named paths, and a Cut would go on to DELETE
        # them there.
        where, src_sid = self._clip_source()
        if where == "gone":
            self._clip_source_gone()
            return
        if where == "other":
            if mode == "cut":
                # The move's delete half is built for the driven machine
                # (its marks and rm/rmdir ride the shared queue), so a move
                # off a machine the pane does not drive is not offered. The
                # clipboard is kept: switching back makes the paste work.
                source = self._machine_text_for(src_sid)
                self._log(f"These items were cut on another Next ({source}). "
                          "Switch back to it to move them to the PC, or use "
                          "Copy to copy them from here.")
                self._on_toast(
                    "Paste refused",
                    ui_tr_now("These items were cut on another Next "
                              "({source}). Switch back to it to move them "
                              "to the PC, or use Copy instead.")
                    .format(source=source), "yellow")
                return
            self._paste_other_next_into_local(src_sid, entries)
            return
        if mode == "cut":
            self._clip = None
            self._run_op("Moving from the Next…",
                         lambda: self._move_next_entries_to_local(entries),
                         determinate=False, detachable=True)
        else:
            dest = self._local_dir()

            def go():
                for path, is_dir in entries:
                    self._prepare_local_download_dir(dest, path, is_dir)
                    self._enqueue(("get", path, dest))
                self._log(f"Downloading {len(entries)} item(s) to {dest} …")
            self._run_op("Downloading from the Next…", go, detachable=True)

    # ==================================================================
    #  cut / move (transfer, then delete the source only once confirmed)
    # ==================================================================
    def _new_cut_token(self):
        self._cut_seq += 1
        return f"cut{self._cut_seq}"

    def _cut_head(self):
        return self._cut_jobs[0] if self._cut_jobs else None

    def _cut_fail_head(self):
        head = self._cut_head()
        if head is not None:
            head["ok"] = False

    def _move_local_paths_to_next(self, paths):
        """Upload each local file/folder, then delete it locally once its
        marker confirms the whole item transferred cleanly."""
        base = self._cwd if self._cwd.endswith("/") else self._cwd + "/"
        n = 0
        for p in paths:
            # What exactly is being sent, noted BEFORE it is queued: the
            # source is deleted from this note, never by its folder (see
            # _delete_local_after_move).
            manifest = _local_move_manifest(p)
            if os.path.isdir(p):
                self._enqueue_dir_upload(p, base)
            elif os.path.isfile(p):
                self._enqueue(("put", p, base))
            else:
                continue
            token = self._new_cut_token()
            self._cut_jobs.append({"token": token, "src_kind": "local",
                                   "src_path": p, "is_dir": os.path.isdir(p),
                                   "local_copy": None, "ok": True,
                                   "manifest": manifest})
            self._enqueue(("mark", token))
            n += 1
        if n:
            self._log(f"Moving {n} item(s) to {self._cwd} …")

    def _move_next_entries_to_local(self, entries):
        """Download each Next file/folder, then delete it on the Next once its
        marker confirms the download completed."""
        dest = self._local_dir()
        n = 0
        for path, is_dir in entries:
            self._prepare_local_download_dir(dest, path, is_dir)
            self._enqueue(("get", path, dest))
            local_copy = (os.path.join(dest, os.path.basename(path.rstrip("/")))
                          if is_dir else None)
            token = self._new_cut_token()
            self._cut_jobs.append({"token": token, "src_kind": "next",
                                   "src_path": path, "is_dir": bool(is_dir),
                                   "local_copy": local_copy, "ok": True})
            self._enqueue(("mark", token))
            n += 1
        if n:
            self._log(f"Moving {n} item(s) to {dest} …")

    def _delete_local_after_move(self, path, manifest=None):
        """Remove the local source of a move whose upload landed.

        With *manifest* (_local_move_manifest, taken when the move was
        queued) ONLY what was sent goes: each file as it was then - one
        that changed size or date since is kept, the Next holds the older
        content - and each folder once it is empty. The local pane stays
        in use while a move runs, so a file put into the folder meanwhile
        was never uploaded: removing the folder as a whole deleted it
        (reported in review). Without a manifest: the path itself, as
        before."""
        if manifest is None:
            try:
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
                self._log(f"Moved (removed local {path})")
            except OSError as ex:
                self._log(f"Move: uploaded but could not remove local "
                          f"{path}: {ex}")
            return
        kept = 0
        for fpath, size, mtime in manifest["files"]:
            try:
                st = os.stat(fpath)
                if st.st_size != size or st.st_mtime_ns != mtime:
                    kept += 1                   # changed since it was sent
                    continue
                os.remove(fpath)
            except FileNotFoundError:
                pass                            # already gone: nothing to do
            except OSError as ex:
                kept += 1
                self._log(f"Move: uploaded but could not remove local "
                          f"{fpath}: {ex}")
        for dpath in manifest["dirs"]:          # deepest first
            try:
                os.rmdir(dpath)                 # only when it is empty
            except FileNotFoundError:
                pass
            except OSError:
                kept += 1                       # something new is in it
        if kept or os.path.lexists(path):
            self._log(f"Moved; kept what changed or was added in {path} "
                      f"meanwhile (it was not sent).")
        else:
            self._log(f"Moved (removed local {path})")

    def _delete_remote_after_move(self, job):
        path = job["src_path"]
        if not job.get("is_dir"):
            self._enqueue(("rm", path))
            self._log(f"Moved (removing {path} on the Next)")
            return
        # esxDOS rmdir only removes empty folders, so delete the tree from the
        # bottom up. We just downloaded an exact copy, so mirror its layout
        # instead of re-listing the Next.
        local_copy = job.get("local_copy")
        if not local_copy or not os.path.isdir(local_copy):
            # Nothing to mirror from; try a plain rmdir (works if it was empty).
            self._enqueue(("rmdir", path))
            self._log(f"Moved (removing {path} on the Next)")
            return
        for root, _dirs, files in os.walk(local_copy, topdown=False):
            rel = os.path.relpath(root, local_copy)
            rdir = path if rel in (".", "") else _posix_join(
                path, rel.replace(os.sep, "/"))
            for name in sorted(files):
                self._enqueue(("rm", _posix_join(rdir, name)))
            self._enqueue(("rmdir", rdir))
        self._log(f"Moved (removing {path} tree on the Next)")

    # ==================================================================
    #  transfers
    # ==================================================================
    def _prepare_local_download_dir(self, dest, path, is_dir):
        """For a folder download, create the destination folder up front.

        The Next only streams the files inside a folder, so without this an
        *empty* folder would leave no local trace at all ("nothing happens"),
        and a folder's own entry would only ever appear once a file landed in
        it. Creating it here makes the folder show immediately.
        """
        if not is_dir:
            return
        try:
            os.makedirs(os.path.join(dest, os.path.basename(path.rstrip("/"))),
                        exist_ok=True)
        except OSError as ex:
            self._log(f"Could not create local folder for {path}: {ex}")

    def _get_selected(self):
        entries = self._selected_next_entries()
        if not entries or self._busy_refused():
            return
        dest = self._local_dir()

        def go():
            for path, is_dir in entries:
                self._prepare_local_download_dir(dest, path, is_dir)
                self._enqueue(("get", path, dest))
            self._log(f"Downloading {len(entries)} item(s) to {dest} …")
        self._run_op("Downloading from the Next…", go, detachable=True)

    def _put_selected(self):
        paths = [p for p in self._selected_local_paths() if os.path.exists(p)]
        if not paths:
            self._log("Select local file(s) or folder(s) to upload.")
            return
        if self._busy_refused():
            return
        self._run_op("Uploading to the Next…", lambda: self._put_paths(paths),
                     detachable=True)

    def _put_paths(self, paths):
        """Upload files and/or whole folders to the current Next directory.

        Folders are recreated on the Next: each sub-directory is made with
        ``mkdir`` and every file is ``put`` into it, in top-down order so a
        directory always exists before files land in it (the listen worker
        processes the queue strictly in order).
        """
        base = self._cwd if self._cwd.endswith("/") else self._cwd + "/"
        n_files = 0
        n_dirs = 0
        for p in paths:
            if os.path.isdir(p):
                n_files += self._enqueue_dir_upload(p, base)
                n_dirs += 1
            elif os.path.isfile(p):
                self._enqueue(("put", p, base))
                n_files += 1
        if n_files or n_dirs:
            what = f"{n_files} file(s)"
            if n_dirs:
                what += f" in {n_dirs} folder(s)"
            self._log(f"Uploading {what} to {self._cwd} …")

    def _enqueue_dir_upload(self, local_dir, remote_base):
        """Queue mkdir/put commands to copy ``local_dir`` under ``remote_base``.

        Returns the number of files queued.
        """
        local_dir = os.path.normpath(local_dir)
        top = os.path.basename(local_dir.rstrip("/\\")) or "dir"
        remote_top = _posix_join(remote_base, top)
        self._enqueue(("mkdir", remote_top))
        n = 0
        for root, dirs, files in os.walk(local_dir):
            dirs.sort()
            rel = os.path.relpath(root, local_dir)
            if rel in (".", ""):
                remote_dir = remote_top
            else:
                remote_dir = _posix_join(remote_top, rel.replace(os.sep, "/"))
                self._enqueue(("mkdir", remote_dir))
            for name in sorted(files):
                self._enqueue(("put", os.path.join(root, name), remote_dir + "/"))
                n += 1
        return n

    # Back-compat alias: earlier code/tests referenced _put_files.
    def _put_files(self, files):
        self._put_paths(files)

    def send_local_paths(self, paths, title="Sending to the Next…", on_done=None):
        """Public: upload local files/folders into the current Next directory as
        one tracked, cancellable operation — the host's gallery panes use this
        to route 'Send via NextSync' through a live '.sync5 -listen' session.

        Folders are recreated top-down (mkdir before the puts into it), same as
        a drag-and-drop upload. Returns "queued" once the batch is enqueued,
        "busy" while another operation is still running, "offline" when no Next
        is connected, or "empty" when nothing in *paths* exists. *on_done*
        (optional) fires on the UI thread when the batch ends, as
        ``on_done(ok, failures)``; failures have already been red-toasted by
        the widget, so callers typically only act on ok."""
        if not self._connected:
            return "offline"
        if self.seat_busy():
            # _run_op's own rule, said here: an operation on the Next on
            # show, its paste check still pending, or another Next's paste
            # fetching from it. _run_op refuses those without a word, and
            # "queued" for a batch that was not would leave the caller
            # waiting for an on_done that never comes.
            return "busy"
        paths = [p for p in (paths or []) if p and os.path.exists(p)]
        if not paths:
            return "empty"
        self._run_op(title, lambda: self._put_paths(paths), on_done=on_done,
                     detachable=True)
        return "queued"

    def send_package_plan(self, plan, remote_dir,
                          title="Sending to the Next…", on_done=None):
        """Public: upload a read_deploypak-shaped PLAN into ONE Next folder,
        FLAT (9.7.11).

        *plan* is the step list ``zxnu_config.zxnextremote_package_plan``
        builds — ``("mkdir", rel)`` / ``("put", local_abs, rel)``, *rel*
        relative to *remote_dir* — so what lands on the card is the package's
        own layout and NOTHING else. Unlike :meth:`send_local_paths`, which
        recreates a folder as a directory named after it (``top = basename``,
        see _enqueue_dir_upload), this lands the files directly in
        *remote_dir*. That method is deliberately left alone: its callers
        (paste, cut/paste move, drag-and-drop, remote unzip, the gallery
        sends) all depend on that nesting.

        Returns "queued", "busy", "offline", "empty", or "too-long" when a
        composed path exceeds the RE_MAX_REMOTE_PATH bytes a listener's
        command buffer holds (it TRUNCATES a longer one, so the file would
        land under a different name — and the 9.7.3 put verify would then
        "verify" it there). *on_done* fires as ``on_done(ok, failures)``
        exactly like :meth:`send_local_paths`."""
        if not self._connected:
            return "offline"
        if self.seat_busy():
            # _run_op's own rule, said here: an operation on the Next on
            # show, its paste check still pending, or another Next's paste
            # fetching from it. _run_op refuses those without a word, and
            # "queued" for a batch that was not would leave the caller
            # waiting for an on_done that never comes.
            return "busy"
        steps = [st for st in (plan or [])
                 if st and st[0] in ("mkdir", "put") and st[-1]]
        if not any(st[0] == "put" for st in steps):
            return "empty"
        base = _norm_remote_dir(remote_dir)
        base = base if base.endswith("/") else base + "/"
        for st in steps:
            rem = base + str(st[-1]).replace("\\", "/").strip("/")
            if len(rem.encode("utf-8", "replace")) > RE_MAX_REMOTE_PATH:
                self._log("{} is longer than the {} bytes a path on the Next "
                          "may have — nothing sent.".format(
                              rem, RE_MAX_REMOTE_PATH))
                return "too-long"
        self._run_op(title, lambda: self._put_plan(steps, base),
                     on_done=on_done, detachable=True)
        return "queued"

    def _put_plan(self, steps, base):
        """Enqueue one send_package_plan batch: the target folder, then the
        plan's steps, each put carrying its FULL remote path."""
        # The target folder first: ONE esx_f_mkdir (the dot cannot create a
        # nested path in one command), and silent when it already exists — a
        # failed mkdir is not recorded as an operation failure (on_op_done,
        # unless _op_toast_mkdir) — so naming a folder one level deeper than
        # an existing one works, and anything deeper fails loudly on the puts,
        # which is the honest outcome.
        target = base.rstrip("/")
        if target and not target.endswith(":"):
            self._enqueue(("mkdir", target))
        n = 0
        for st in steps:
            remote = base + str(st[-1]).replace("\\", "/").strip("/")
            if st[0] == "mkdir":
                self._enqueue(("mkdir", remote))
                continue
            # The FULL remote path, never "<dir>/": the worker appends
            # basename(local) only to a trailing-slash target, and a plan's
            # rel is the authority on the name.
            self._enqueue(("put", st[1], remote))
            n += 1
        self._log("Uploading {} file(s) to {} …".format(
            n, base.rstrip("/") or "/"))

    def zxnr_send_route(self):
        """How a ZX Next Remote package should reach the Next on the line
        RIGHT NOW — ONE classifier (9.7.11), so the itch.io tab's "Send via
        NextSync" and this widget's own update action can never grow different
        ideas about when a running build may be swapped.

        Returns ``(kind, sid, flavor, detail, default_dir)`` for the DRIVEN
        session (the baton holder; a benched machine is never sent to):
          "offline"  nothing on the line; sid None.
          "upgrade"  a ZX Next Remote listener at or above
                     ZXNR_SELF_UPDATE_FLOOR — the package goes through
                     _update_zxnr_on_session, which sends the OTHER flavor's
                     build and deploypak.txt's files FIRST, then stages,
                     verifies and swaps the .nex and ends with the marked quit
                     that soft-resets the Next. *detail* is the running
                     version, for the confirm dialog.
          "blocked"  a ZX Next Remote listener that cannot do that (below the
                     floor, or a version that does not parse): *detail* is an
                     English reason. A plain send is NOT the fallback — it
                     would overwrite the .nex the Next is running, which is
                     exactly what the 'U' release op exists to make safe.
          "flat"     anything else on the line (a .sync5 dot, or an ident that
                     never arrived): a plain flat send into a folder the
                     caller chooses. *detail* is the reported version.

        The ident comes from _peer_idents under the ACTIVE sid, never from
        _next_ident (the top bar's DISPLAY tuple): with two Nexts on the line
        those two diverge. *default_dir* pre-fills a destination prompt."""
        if not self._connected or self._peer_active is None:
            return ("offline", None, "", "", ZXNR_HOME_DIR)
        sid = self._peer_active
        ident = self._peer_idents.get(sid) or ("", "")
        if ident[0] not in ZXNR_IDENT_TYPES:
            return ("flat", sid, "", ident[1] or "", ZXNR_HOME_DIR)
        floor = ".".join(str(x) for x in ZXNR_SELF_UPDATE_FLOOR)
        ver = _parse_dot_version(ident[1])
        if ver is None:
            return ("blocked", sid, ident[0],
                    "the version it reports ({}) cannot be read, so this app "
                    "cannot tell whether it can swap its own .nex — copy a "
                    "build over by hand once".format(ident[1] or "none"),
                    ZXNR_HOME_DIR)
        if ver < ZXNR_SELF_UPDATE_FLOOR:
            return ("blocked", sid, ident[0],
                    "ZX Next Remote {} on the Next predates self-update ({}), "
                    "so it cannot swap its own .nex — copy a new build to the "
                    "Next by hand once and it updates itself from then "
                    "on".format(ident[1], floor), ZXNR_HOME_DIR)
        return ("upgrade", sid, ident[0], ident[1], ZXNR_HOME_DIR)

    def remote_cwd(self):
        """The Next directory currently shown ("/" until a listing arrived).
        Gallery sends land here, so the host reports it in logs/toasts."""
        return self._cwd or "/"

    # ==================================================================
    #  remote zip / unzip  (PC-side: the Next only moves the bytes)
    # ==================================================================
    # A dot command cannot run another dot (.unzip would be loaded over the
    # running .sync's own $2000 page, and the launch call itself is the
    # M_P3DOS crash trap), so both actions do the zip work ON THE PC with
    # the existing protocol verbs: download -> zipfile -> upload. The wire
    # carries the data twice; the dotN needs zero new bytes.

    def _next_listing_names(self):
        """Lower-cased entry names currently listed in the Next pane (to
        pick a zip name that doesn't collide with an existing one).

        Deliberately the MODEL, not the view: a row the Search box has
        filtered out is still a file on the Next, and a zip named over
        it would destroy it (the put has no overwrite guard and the
        confirm never names the archive). Never narrow this walk to
        visible rows.
        """
        names = set()
        for row in range(self.next_model.rowCount()):
            item = self.next_model.item(row, 0)
            p = item.data(RE_PATH_ROLE) if item is not None else None
            if p and p != "..":
                names.add((posixpath.basename(p.rstrip("/")) or "").lower())
        return names

    def _cwd_base(self):
        return self._cwd if self._cwd.endswith("/") else self._cwd + "/"

    # ---- Remote Unzip file -------------------------------------------
    def _emulator_start_from_next(self, remote_path, entry):
        """Boot a file that lives ON THE NEXT in an emulator.

        The emulator runs on the PC and knows nothing about the Next's storage,
        so the file is downloaded first (same 'get' op as the Download action)
        and the emulator started on that copy — the Next pane's counterpart to
        the SD Card tab extracting from the image with hdfmonkey.

        It lands in the LOCAL pane's current folder — exactly where the
        Download action puts things — so it appears in the left explorer and
        the user keeps it, instead of disappearing into a temp directory. The
        file is deliberately NOT deleted afterwards: it is the user's now, and
        the emulator is launched detached and opens it after we return.

        CSpect needs no disk image: it takes a plain folder as its -mmc root
        (its own sample launchers use `-mmc=./`), so the downloaded file's
        folder serves as the card root. MAME does need one (9.7.55): its
        Next boots NextZXOS from the SD Card tab's image, and the launcher
        puts the file on that card for NextZXOS to start - the entry's
        ``blocked()`` says so before anything is downloaded.
        """
        if not self._connected or self._busy_refused():
            return
        name = posixpath.basename(remote_path.rstrip("/")) or remote_path
        # Only asks about things that genuinely stop a launch — asked BEFORE
        # the download, so a launch that cannot succeed (an image another
        # emulator holds; for MAME, no image at all) costs no transfer.
        blocked = entry.blocked()
        if blocked:
            self._log(blocked)
            self._on_toast(
                ui_tr_now("Could not start {emulator}").format(emulator=entry.name),
                blocked, "red")
            return

        # The local pane's folder, same as Download. Only if it cannot be
        # written to (read-only media, permissions) does this fall back to the
        # emulator's own staging directory.
        dest = self._local_dir()
        scratch = False
        if not (dest and os.path.isdir(dest) and os.access(dest, os.W_OK)):
            try:
                dest = entry.staging_dir()
                scratch = True
            except OSError as exc:
                logging.exception("emulator staging dir unusable")
                self._on_toast(
                    ui_tr_now("Could not start {emulator}").format(emulator=entry.name),
                    ui_tr_now("Could not prepare a folder for {name}: {error}")
                    .format(name=name, error=exc), "red")
                return

        def _started(ok, _fails):
            local = os.path.join(dest, name)
            if ok and not os.path.isfile(local):
                # The worker names the arriving file from what the NEXT
                # reports, not from the path we asked for (_re_relname_under),
                # so a single-file get can land under a sub-path. Look for it
                # by name — never by "the only file here", which was safe in a
                # private staging dir but not in the user's own folder.
                found = [os.path.join(root, f)
                         for root, _dirs, files in os.walk(dest)
                         for f in files if f == name]
                if found:
                    local = max(found, key=os.path.getmtime)
            if not ok or not os.path.isfile(local):
                # Only ever remove a directory WE made. dest is normally the
                # user's own browsing folder, and deleting that would be
                # catastrophic.
                if scratch:
                    shutil.rmtree(dest, ignore_errors=True)
                self._log(ui_tr_now(
                    "Start {emulator}: {name} could not be downloaded from "
                    "the Next, {emulator} was not started.").format(
                        emulator=entry.name, name=name))
                self._on_toast(
                    ui_tr_now("Could not start {emulator}").format(
                        emulator=entry.name),
                    ui_tr_now("Start {emulator}: {name} could not be "
                              "downloaded from the Next, {emulator} was not "
                              "started.").format(emulator=entry.name, name=name),
                    "red")
                return
            self._local_refresh()      # show what just arrived
            # Deferred so _end_operation fully unwinds before the launch.
            QTimer.singleShot(0, lambda: entry.launch(local))

        self._log(ui_tr_now(
            "Downloading {name} from the Next, then starting {emulator}…")
            .format(name=name, emulator=entry.name))
        self._run_op(ui_tr_now("Downloading {name}…").format(name=name),
                     lambda: self._enqueue(("get", remote_path, dest)),
                     on_done=_started)

    def _remote_unzip(self, zip_path):
        """Context menu 'Remote Unzip file' (a single selected remote .zip):
        stage 1 downloads the zip to a temp dir (normal cancellable op),
        stage 2 extracts it locally (own progress dialog + Cancel), stage 3
        uploads the extracted tree back into the zip's folder. Every abort
        path removes the temp dir and leaves the Next untouched."""
        if not self._connected or self._busy_refused():
            return
        tmp = tempfile.mkdtemp(prefix="zxnu_runzip_")
        name = posixpath.basename(zip_path.rstrip("/"))
        self._log(f"Remote unzip: fetching {zip_path} …")

        def stage2(ok, _fails):
            # Deferred so _end_operation fully unwinds before the next stage.
            QTimer.singleShot(0, lambda: self._remote_unzip_extract(
                ok, tmp, os.path.join(tmp, name), name))

        self._run_op("Remote Unzip: downloading the zip…",
                     lambda: self._enqueue(("get", zip_path, tmp)),
                     on_done=stage2)

    def _remote_unzip_extract(self, ok, tmp, local_zip, name):
        if not ok or not os.path.isfile(local_zip):
            shutil.rmtree(tmp, ignore_errors=True)
            self._log("Remote unzip: download failed or was cancelled — "
                      "nothing changed on the Next.")
            return
        extract_dir = os.path.join(tmp, "_extracted")
        os.makedirs(extract_dir, exist_ok=True)
        res = zip_extract_with_dialog(self.window(), local_zip, extract_dir,
                                      log=self._log)
        files, skipped = res["files"], res["skipped"]
        total_bytes = res["bytes"]
        if not res["ok"] or files == 0:
            shutil.rmtree(tmp, ignore_errors=True)
            if res["cancelled"]:
                self._log("Remote unzip: cancelled — nothing changed on "
                          "the Next.")
            elif res["error"]:
                self._on_toast("Remote unzip failed",
                               ui_tr_now("Could not extract {name}: {error}")
                               .format(name=name, error=res["error"]),
                               "red")
            else:
                self._on_toast("Remote unzip",
                               ui_tr_now("{name} contains no extractable "
                                         "files.").format(name=name),
                               "yellow")
            return
        # Will-it-fit guard against the freshest cached free-space figure
        # (re-read at the end of the download op just before this).
        free = self._free_space.get(self._cwd_drive())
        if free is not None and total_bytes > free:
            shutil.rmtree(tmp, ignore_errors=True)
            self._on_toast(
                "Remote unzip refused",
                ui_tr_now("Unzipping needs {need}, but drive {drive}: only "
                          "has {free} free.").format(
                              need=self._fmt_free(total_bytes),
                              drive=self._cwd_drive(),
                              free=self._fmt_free(free)),
                "red")
            return
        base = self._cwd_base()

        def go():
            for entry in sorted(os.listdir(extract_dir)):
                full = os.path.join(extract_dir, entry)
                if os.path.isdir(full):
                    self._enqueue_dir_upload(full, base)
                else:
                    self._enqueue(("put", full, base))

        def done(ok2, _fails2):
            shutil.rmtree(tmp, ignore_errors=True)
            if ok2:
                extra = (" (" + ui_tr_now("{skipped} unsafe entries skipped")
                         .format(skipped=skipped) + ")" if skipped else "")
                self._on_toast("✅  Remote unzip complete",
                               ui_tr_now("Extracted {files} file(s) from "
                                         "{name} into {cwd}.").format(
                                             files=files, name=name,
                                             cwd=self._cwd) + extra,
                               "green")

        self._log(f"Remote unzip: uploading {files} file(s) to {self._cwd} …")
        if not self._connected or self._op_active:
            shutil.rmtree(tmp, ignore_errors=True)
            self._log("Remote unzip: connection lost before the upload — "
                      "nothing changed on the Next.")
            return
        self._run_op("Remote Unzip: uploading to the Next…", go, on_done=done)

    # ---- Remote Zip ---------------------------------------------------
    def _remote_zip(self, entries):
        """Context menu 'Remote Zip': download the selected remote files /
        folders, zip them on the PC, and upload the zip back into the current
        Next folder. The zip is named after the FIRST selected item + '.zip'
        (single or multiple selection alike), uniquified against the current
        listing so nothing is overwritten."""
        if not self._connected or not entries or self._busy_refused():
            return
        first = posixpath.basename(entries[0][0].rstrip("/")) or "archive"
        zip_name = zip_unique_name(first, self._next_listing_names())
        tmp = tempfile.mkdtemp(prefix="zxnu_rzip_")
        dl = os.path.join(tmp, "dl")
        os.makedirs(dl, exist_ok=True)

        def go():
            for path, is_dir in entries:
                self._prepare_local_download_dir(dl, path, is_dir)
                self._enqueue(("get", path, dl))

        def stage2(ok, _fails):
            QTimer.singleShot(0, lambda: self._remote_zip_pack(
                ok, tmp, dl, zip_name))

        self._log(f"Remote zip: fetching {len(entries)} item(s) for "
                  f"{zip_name} …")
        self._run_op("Remote Zip: downloading from the Next…", go,
                     on_done=stage2)

    def _remote_zip_pack(self, ok, tmp, dl, zip_name):
        if not ok:
            shutil.rmtree(tmp, ignore_errors=True)
            self._log("Remote zip: download failed or was cancelled — "
                      "no zip was created.")
            return
        # Everything under dl/ mirrors the selection; zip its top-level
        # entries so the archive holds the items by name (folders recursed).
        src_paths = [os.path.join(dl, e) for e in sorted(os.listdir(dl))]
        zip_local = os.path.join(tmp, zip_name)
        res = zip_create_with_dialog(self.window(), src_paths, zip_local,
                                     log=self._log)
        if not res["ok"]:
            shutil.rmtree(tmp, ignore_errors=True)
            if res["cancelled"]:
                self._log("Remote zip: cancelled — no zip was uploaded.")
            elif res["error"] == "nothing to zip":
                self._on_toast("Remote zip", "Nothing was downloaded — no "
                               "zip was created.", "yellow")
            else:
                self._on_toast("Remote zip failed",
                               ui_tr_now("Could not build {zip_name}: {error}")
                               .format(zip_name=zip_name, error=res["error"]),
                               "red")
            return
        files = res["files"]
        size = os.path.getsize(zip_local)
        free = self._free_space.get(self._cwd_drive())
        if free is not None and size > free:
            shutil.rmtree(tmp, ignore_errors=True)
            self._on_toast(
                "Remote zip refused",
                ui_tr_now("{zip_name} is {size}, but drive {drive}: only "
                          "has {free} free.").format(
                              zip_name=zip_name, size=self._fmt_free(size),
                              drive=self._cwd_drive(),
                              free=self._fmt_free(free)),
                "red")
            return
        base = self._cwd_base()

        def done(ok2, _fails2):
            shutil.rmtree(tmp, ignore_errors=True)
            if ok2:
                self._on_toast("✅  Remote zip complete",
                               ui_tr_now("Created {zip_name} in {dest} "
                                         "({files} file(s), {size}).").format(
                                             zip_name=zip_name, dest=self._cwd,
                                             files=files,
                                             size=self._fmt_free(size)),
                               "green")

        self._log(f"Remote zip: uploading {zip_name} "
                  f"({self._fmt_free(size)}) to {self._cwd} …")
        if not self._connected or self._op_active:
            shutil.rmtree(tmp, ignore_errors=True)
            self._log("Remote zip: connection lost before the upload — "
                      "no zip was created on the Next.")
            return
        self._run_op("Remote Zip: uploading the zip…",
                     lambda: self._enqueue(("put", zip_local, base)),
                     on_done=done)

    # ==================================================================
    #  local pane
    # ==================================================================
    def sync_root(self):
        """The sync-root folder: the folder the local pane is showing (""
        only while that folder cannot be used). The host gates the 'Start
        NextSync server' button on this."""
        return self._sync_root

    def set_local_dir(self, path):
        """Public: point the local pane at `path` (e.g. a drive root from
        the host's drive switcher, or a sync root an MCP client asks for).
        The sync root follows, as for every other move of the pane.
        Ignored if `path` isn't an existing directory.
        """
        if path and os.path.isdir(path):
            self._set_local_dir(path)

    # -- index mapping between the filter proxy (the view) and the file model --
    def _view_ix(self, path):
        return self.local_proxy.mapFromSource(self.local_model.index(path))

    def _path_of(self, view_ix):
        return self.local_model.filePath(self.local_proxy.mapToSource(view_ix))

    def _is_local_updir(self, view_ix):
        """True if the view index is the ".." parent-directory row."""
        return self.local_model.fileName(
            self.local_proxy.mapToSource(view_ix)) == ".."

    def _under_browse_dir(self, path):
        """True when *path* is somewhere under the folder the pane shows (a
        drag or a paste to another Next downloads to a temporary folder)."""
        try:
            top = os.path.normcase(os.path.abspath(self._browse_dir()))
            return os.path.commonpath(
                [top, os.path.normcase(os.path.abspath(path))]) == top
        except (TypeError, ValueError):      # no path, or another drive
            return False

    def _browse_dir(self):
        """The folder the tree is rooted at (used by Up / Refresh / New Folder)."""
        return self._browse_root or QDir.homePath()

    def _local_dir(self):
        """Where local operations land: THE FOLDER THE PANE IS SHOWING.

        It used to read ``self._sync_root or self._browse_dir()`` - "the sync
        root once chosen, else the browse root" - and that was wrong in a way
        that stayed invisible while the two could not diverge.

        9.7.23 let them diverge: the path box FOLLOWED the folder being
        browsed, while plain navigation left the sync root alone (only a
        typed path, the "Set current folder" button of the time or the
        startup restore committed one). From then on, browsing away from the
        sync root silently redirected EVERY local destination back to it.

        Field report 2026-09-17: the pane was pointed at a new folder, a file
        was dragged in from the OS file manager, and it landed in the previous
        folder - "Copied .../Videos/x.mp4 -> .../repos/ZXNextRemote\\x.mp4".
        Drag and drop was how it was noticed, but every caller was affected
        alike: Download, Paste, move-from-Next and the emulator staging
        directory all used this. The comment at the emulator call site had
        already written down the intended contract - "the local pane's folder,
        same as Download" - which is precisely what this now returns.

        The two can no longer diverge: the sync root follows the pane (see
        _follow_sync_root), so this is the sync root as well - but it is
        still read from the pane, which is the truth when the folder shown
        cannot be a sync root (it has just been deleted, say).

        Deliberately the same value as _browse_dir(); the separate name is
        kept because it reads correctly at the call sites."""
        return self._browse_dir()

    def _on_local_drive_picked(self, _index=None):
        """The local drive switcher: browse that drive's root. A move of
        the pane like any other: the sync root follows."""
        letter = self.local_drive_combo.currentText()
        if letter:
            self.set_local_dir(letter)

    def _sync_local_drive_combo(self, path):
        """Keep the drive combo showing the drive actually being browsed,
        however the pane got there (Up, a double-click, a restored path).
        Silent: setCurrentIndex does not emit `activated`, so this cannot
        loop back into _on_local_drive_picked."""
        if self.local_drive_combo.count() < 1 or not path:
            return
        drive = os.path.splitdrive(path.replace("/", os.sep))[0]
        if not drive:
            return
        want = os.path.normcase(drive.rstrip("\\/"))
        for i in range(self.local_drive_combo.count()):
            item = self.local_drive_combo.itemText(i)
            if os.path.normcase(item.rstrip("\\/")) == want:
                if self.local_drive_combo.currentIndex() != i:
                    self.local_drive_combo.setCurrentIndex(i)
                return

    #: The path box's tooltip while the folder shown is the sync root.
    LOCAL_PATH_TIP = (
        "The local folder this pane is showing: it is the NextSync sync root.\n"
        "Type a path here, or pick a remembered one from the arrow, to go\n"
        "there; navigating the explorer below updates it too, and the sync\n"
        "root follows.\n"
        "Right-click to remember this folder and for list options, or press\n"
        "Delete on a dropdown entry.")

    def _set_local_dir(self, path, remember=False, saved=False):
        """Point the pane at `path`: EVERY move of the local pane comes
        through here (a double-click, Up, the ".." row, the drive box, the
        path box, the startup restore, the host's and MCP's set_local_dir),
        and the sync root follows each of them (see _follow_sync_root).

        `remember` puts the folder in the path box's list: a path typed or
        picked in the box does, plain navigation does not - the SD Card
        tab's rule, for the same reason (a list of every folder walked
        through is no list at all). `saved` is for the build alone: the
        folder is the sync root on record, taken as it is.

        The folder is made ABSOLUTE first, before anything reads it: a
        relative path typed in the box ('..', '.') was otherwise shown,
        reported and saved as typed - a sync root of '..', read against
        whatever folder the app is started from next time. A bare drive
        ('C:') is that drive's root, not "the current folder of drive C"."""
        if path:
            path = str(path).replace("\\", "/")
            if len(path) == 2 and path[1] == ":" and path[0].isalpha():
                path += "/"
            path = os.path.abspath(path).replace("\\", "/")
        # root_tree_at keeps the browsed folder past the name filter: a
        # folder whose own name does not match what is typed in the filter
        # box would otherwise map to an invalid index and blank the pane
        # (see DotDotFirstProxyModel.set_keep_path). It also declines to root
        # on a path that no longer resolves, which is this pane's documented
        # rule - "leaves the pane where it is, so it never ends up rooted on
        # nothing".
        root_tree_at(self.local_view, self.local_proxy, self.local_model, path)
        self._browse_root = path
        self._sync_local_drive_combo(path)
        self._report_local_dir()
        self._follow_sync_root(saved=saved)
        if remember:
            self.local_path_edit.remember(path)
        if self._local_dir_restoring:
            # The build: nothing is being typed, so the box is written now
            # and reads right before the first event-loop turn.
            self._show_browse_in_box()
        else:
            # The box follows the folder being browsed (9.7.23) - see
            # _show_browse_in_box for why, and why it is deferred.
            QTimer.singleShot(0, self._show_browse_in_box)

    def _report_local_dir(self):
        """Tell the host the folder the local pane is browsing changed
        (9.7.62), so the next build reopens on it. Silent while the startup
        restore runs - a build must rewrite nothing - and when the folder
        is the one last reported (a re-root onto the same path), since the
        host saves hdfg.cfg on every report. The spelling handed over is
        normalize_history_folder's, the cfg's canonical one, and a folder
        it refuses (a '|' in the name) is simply never remembered, as the
        history list never remembers one."""
        if self._local_dir_restoring:
            return
        key = normalize_history_folder(self._browse_root or "")
        if not key or _same_local_dir(key, self._local_dir_reported):
            return
        self._local_dir_reported = key
        self._on_local_dir_changed(key)

    def _follow_sync_root(self, saved=False):
        """Make the folder the pane is showing THE SYNC ROOT, and tell the
        host when that is a change (it persists it and enables Start).

        NOT EVERY FOLDER MAY BECOME ONE. The sync root is saved, and after a
        restart it is the folder a Classic sync sends, everything under it:
        a drive root, the home folder (or a folder above it) or a system
        folder must not become it just because the pane was walked there
        (sync_root_may_not_follow, the rule the default sync root is chosen
        by minus its write test). On such a folder the pane shows it, every
        local operation
        still lands in it, and the sync root STAYS the last suitable one:
        nothing is said, and the path box's tooltip tells which it is
        (_show_sync_root_hint). `saved` (the build's, for the root on
        record) skips the rule: that folder was chosen before.

        This is what a click on 'Set current folder as new sync root
        folder' did, minus the button and minus its "Set this folder as the
        new sync root?" question (Julien: "I'd like that button to
        disappear and we set automatically for the user the sync root
        folder to the root folder he is in"). The button's handler had no
        other guard - it never looked at a transfer in flight or a running
        server - and none is needed: the listener does not read the sync
        root at all (every local operation lands in the folder the pane is
        showing, see _local_dir), and the Classic server is handed its root
        when it starts.

        Quiet by design: no question, no toast, no console line, and
        nothing at all when the root did not change (a re-root onto the
        same folder, a Refresh). A folder that cannot be a sync root - it
        was deleted or unplugged under the pane - changes nothing either:
        the last usable root stays.

        The spelling is the cfg's canonical one (normalize_history_folder):
        forward slashes, no trailing slash, except on a drive root, which
        keeps it - a bare "C:" is a per-drive RELATIVE path on Windows."""
        folder = self._browse_root or ""
        norm = (normalize_history_folder(folder)
                or folder.replace("\\", "/").rstrip("/"))
        try:
            if not norm or not os.path.isdir(norm):
                return
            if _same_local_dir(norm, self._sync_root):
                return
            if not saved and sync_root_may_not_follow(norm):
                return                  # the last suitable root stays
            self._sync_root = norm
            self._on_sync_root_changed(norm)
        finally:
            self._show_sync_root_hint()

    def _show_sync_root_hint(self):
        """Say in the path box's tooltip what the sync root is: the folder
        shown (the usual text), or - on a folder that cannot be one - the
        folder it stays. The one place on screen the real sync root is read
        when the pane is elsewhere."""
        try:
            shown = self._browse_root or ""
            if not self._sync_root:
                tip = ("The local folder this pane is showing.\n"
                       + self.LOCAL_PATH_TIP.split("\n", 1)[1] + "\n\n"
                       "This folder cannot be the sync root (a drive root, "
                       "the home folder\nor a system folder): browse to "
                       "another folder and it becomes\nthe sync root.")
            elif _same_local_dir(shown, self._sync_root):
                tip = self.LOCAL_PATH_TIP
            else:
                tip = ("The local folder this pane is showing.\n"
                       + self.LOCAL_PATH_TIP.split("\n", 1)[1] + "\n\n"
                       "This folder cannot be the sync root (a drive root, "
                       "the home folder\nor a system folder). The sync root "
                       "stays:\n" + self._sync_root)
            if self.local_path_edit.toolTip() != tip:
                self.local_path_edit.setToolTip(tip)
        except RuntimeError:
            pass                    # widget gone mid-teardown

    def _local_filter_changed(self, text):
        self.local_proxy.setFilterFixedString((text or "").strip())

    def _on_local_history_picked(self, path):
        """A folder picked from the path box's dropdown: go there, exactly
        as a typed path does (see :meth:`_on_path_edit`).

        One that has since been deleted or unplugged leaves the pane where it
        is, so it never ends up rooted on nothing - the row stays for the user
        to forget with the '✕'."""
        clean = normalize_history_folder(path)
        if clean and os.path.isdir(clean):
            self._set_local_dir(clean, remember=True)
        else:
            self._log(ui_tr_now(
                "Remembered folder is no longer there: {path}").format(
                    path=path))
            self._show_browse_in_box()      # put back where we ARE

    def _on_local_remember_requested(self):
        """The path box menu's 'Remember this folder': the way the folder
        the pane is SITTING in enters the list, since plain navigation
        deliberately never puts one there (the SD Card tab's rule)."""
        self.local_path_edit.remember(self._browse_root or "")

    def _show_browse_in_box(self):
        """Keep the path box showing the folder the pane is BROWSING (9.7.23).

        It used to be put back to the committed sync root after every
        uncommitted move, on the reasoning that the box is the sync-root
        display. Reported twice: you pick a folder from the dropdown, the pane
        goes there, and a beat later the box flips back to the previous path -
        which reads as the app undoing your choice. The box is a path box, and
        the SD Card tab's twin has always shown the folder it is in. (The
        sync root follows the pane now, so the box shows that as well.)

        DEFERRED by one event-loop turn by its callers, and that matters: this
        can run from the line edit's editingFinished, which Return emits
        BEFORE QComboBox's own Return handling, and rewriting the text inline
        left that handling to match it against a remembered row and emit a
        phantom `activated`."""
        try:
            shown = (self._browse_root or "").rstrip("/") or self._browse_root
            if shown and self.local_path_edit.text() != shown:
                self.local_path_edit.setText(shown)
        except RuntimeError:
            pass                    # widget gone mid-teardown

    def _on_path_edit(self):
        """A typed or pasted path: the pane goes there (the sync root
        follows, as for any move) and the folder is remembered in the box's
        list - typing one is a deliberate choice.

        A RELATIVE path ('..', '.', 'sub') is read against the folder the
        box was showing, as a shell reads it - not against the folder the
        app happens to have been started from - and _set_local_dir makes
        the result absolute before anything shows, reports or saves it."""
        new = self.local_path_edit.text().strip()
        if new and not os.path.isabs(new) and not os.path.splitdrive(new)[0]:
            new = os.path.join(self._browse_dir(), new)
        if new and os.path.isdir(new):
            self._set_local_dir(new, remember=True)
        else:
            # Nothing there: put back the folder the pane is showing
            # (empty falls back to the placeholder).
            self._show_browse_in_box()

    def _local_up(self):
        cur = self._browse_dir()
        parent = os.path.dirname(cur.rstrip("/\\"))
        if parent and os.path.isdir(parent):
            self._set_local_dir(parent)

    def _local_refresh(self):
        """Force the local pane to re-read the current folder from disk.

        Mirrors the Next pane's Refresh. QFileSystemModel usually auto-updates
        via its file-system watcher, but bouncing the root path guarantees an
        immediate rescan (e.g. right after files land from a download).
        """
        cur = self._browse_dir()
        # Bounced so an unchanged path rescans - through a real folder,
        # not "" (9.7.84: the drive level, 19 s of an empty pane on a PC
        # with empty card-reader slots; zxnu_workers.rescan_local_dir).
        rescan_local_dir(self.local_model, cur, expanded_dirs(
            self.local_view, self.local_proxy, self.local_model))
        if cur and os.path.isdir(cur):
            root_tree_at(self.local_view, self.local_proxy,
                         self.local_model, cur)

    def _local_double_clicked(self, index):
        # Double-clicking a folder (or "..") moves the pane there, and the
        # sync root follows it (_set_local_dir).
        if self._is_local_updir(index):
            self._local_up()             # ".." goes one level up
            return
        path = self._path_of(index)
        if os.path.isdir(path):
            self._set_local_dir(path)

    def _selected_local_paths(self):
        """The local pane's selected paths: rows ON SCREEN only, minus "..".
        _set_local_dir never clears the selection, and a selection survives
        a re-root (9.7.42, tree_row_on_screen) - so without the rule a
        double-click into a folder left that folder selected as the undrawn
        root, and every action here (Delete included) would have taken it."""
        out = []
        for ix in self.local_view.selectionModel().selectedRows(0):
            if not tree_row_on_screen(self.local_view, ix):
                continue
            if self._is_local_updir(ix):     # never act on the ".." up-entry
                continue
            p = self._path_of(ix)
            if p:
                out.append(p)
        return out

    def _local_key_press(self, event):
        # Ctrl+C / Ctrl+X copy or cut the local selection; Ctrl+V pastes the
        # clipboard here (Next items download, local items copy/move). Delete /
        # F2 act on the local pane, mirroring the Next pane.
        if event.matches(QKeySequence.StandardKey.Copy):
            self._copy_local("copy")
            return
        if event.matches(QKeySequence.StandardKey.Cut):
            self._copy_local("cut")
            return
        if event.matches(QKeySequence.StandardKey.Paste):
            self._paste_into_local()
            return
        if event.key() == Qt.Key.Key_Delete:
            self._local_delete_selected()
            return
        if event.key() == Qt.Key.Key_F2:
            self._local_rename_selected()
            return
        QTreeView.keyPressEvent(self.local_view, event)

    def _local_context_menu(self, pos):
        # Right-click menu for the local pane, mirroring the Next pane and the
        # SD Card tab's local explorer: New Folder / Copy / Cut / Paste / Rename
        # / Delete / Refresh. Dialogs are shown after menu.exec() returns, so the
        # menu's modal grab is already released.
        sel = [p for p in self._selected_local_paths() if p]
        has_sel = len(sel) > 0
        menu = QMenu(self)
        # "Start <emulator> with <file>" at the top, for a single selected file
        # the emulator can boot. These paths are already local, so they go
        # straight to the launcher.
        emu_local = []
        if len(sel) == 1 and os.path.isfile(sel[0]):
            for entry in self._emulator_entries(sel[0]):
                emu_local.append((menu.addAction(entry.label), entry))
            if emu_local:
                menu.addSeparator()
        # "Open" hands the item to the OS shell: a .html opens in the
        # browser, a folder in the file manager. The emulator entries above
        # keep the top spot — they are the pane's own, more specific
        # openers; this is the generic one.
        act_open = menu.addAction(ui_tr_now("Open"))
        act_open.setEnabled(len(sel) == 1)
        menu.addSeparator()
        act_new = menu.addAction(ui_tr_now("New Folder…"))
        act_unzip = menu.addAction(ui_tr_now("Unzip file"))
        act_zip = menu.addAction(ui_tr_now("Zip"))
        menu.addSeparator()
        act_copy = menu.addAction(ui_tr_now("Copy"))
        act_cut = menu.addAction(ui_tr_now("Cut"))
        act_paste = menu.addAction(ui_tr_now("Paste"))
        menu.addSeparator()
        act_ren = menu.addAction(ui_tr_now("Rename…"))
        act_del = menu.addAction(ui_tr_now("Delete"))
        menu.addSeparator()
        act_ref = menu.addAction(ui_tr_now("Refresh"))
        act_copy.setEnabled(has_sel)
        act_cut.setEnabled(has_sel)
        act_ren.setEnabled(len(sel) == 1)
        act_del.setEnabled(has_sel)
        # Local zip actions mirror the Next pane's Remote Zip/Unzip: "Unzip
        # file" only for a single selected local .zip, "Zip" for any selection.
        act_unzip.setVisible(len(sel) == 1 and os.path.isfile(sel[0])
                             and sel[0].lower().endswith(".zip"))
        act_zip.setVisible(has_sel)
        # Paste here downloads copied/cut Next items into this local folder, or
        # copies/moves copied/cut LOCAL items into it.
        act_paste.setEnabled(bool(self._clip) or self._os_clip() is not None)
        chosen = menu.exec(self.local_view.viewport().mapToGlobal(pos))
        for act, entry in emu_local:
            if chosen == act:
                QTimer.singleShot(0, lambda e=entry, p=sel[0]: e.launch(p))
                return
        if chosen == act_open:
            self._local_open_selected()
        elif chosen == act_new:
            self._local_new_folder()
        elif chosen == act_unzip:
            self._local_unzip(sel[0])
        elif chosen == act_zip:
            self._local_zip(sel)
        elif chosen == act_copy:
            self._copy_local("copy")
        elif chosen == act_cut:
            self._copy_local("cut")
        elif chosen == act_paste:
            self._paste_into_local()
        elif chosen == act_ren:
            self._local_rename_selected()
        elif chosen == act_del:
            self._local_delete_selected()
        elif chosen == act_ref:
            self._local_refresh()

    def _local_open_selected(self):
        """Context-menu 'Open': the selected local item goes to the OS shell
        (its associated application, or the file manager for a folder)."""
        sel = [p for p in self._selected_local_paths() if p]
        if len(sel) != 1:
            return
        if not open_path_with_system_shell(sel[0]):
            self._log(f"Open: the system could not open {sel[0]}.")

    def _local_unzip(self, zip_path):
        """Local pane 'Unzip file': extract a local .zip into its own folder
        (cancellable, per-file progress; unsafe entries skipped). A cancel
        keeps what was already extracted."""
        name = os.path.basename(zip_path)
        dest = os.path.dirname(zip_path) or "."
        res = zip_extract_with_dialog(self.window(), zip_path, dest,
                                      log=self._log,
                                      refuse=self._image_write_blocker)
        if res["cancelled"]:
            self._log(f"Unzip of {name} cancelled — already-extracted "
                      "files remain.")
        elif res["error"]:
            self._on_toast("Unzip failed",
                           ui_tr_now("Could not extract {name}: {error}")
                           .format(name=name, error=res["error"]), "red")
        else:
            skipped = res["skipped"]
            extra = (" (" + ui_tr_now("{skipped} unsafe entries skipped")
                     .format(skipped=skipped) + ")" if skipped else "")
            self._on_toast("✅  Unzip complete",
                           ui_tr_now("Extracted {files} file(s) from {name} "
                                     "into {cwd}.").format(
                                         files=res["files"], name=name,
                                         cwd=dest) + extra, "green")
        self._local_refresh()

    def _local_zip(self, paths):
        """Local pane 'Zip': zip the selection into <first item's name>.zip
        next to it (uniquified against the folder), cancellable with per-file
        progress."""
        paths = [p for p in paths if p and os.path.exists(p)]
        if not paths:
            return
        first = os.path.basename(paths[0].rstrip("/\\")) or "archive"
        dest = os.path.dirname(os.path.abspath(paths[0].rstrip("/\\"))) or "."
        try:
            taken = {n.lower() for n in os.listdir(dest)}
        except OSError:
            taken = set()
        zip_name = zip_unique_name(first, taken)
        zip_local = os.path.join(dest, zip_name)
        res = zip_create_with_dialog(self.window(), paths, zip_local,
                                     log=self._log)
        if res["cancelled"]:
            self._log(f"Zip cancelled — {zip_name} was not created.")
        elif res["error"]:
            self._on_toast("Zip failed",
                           ui_tr_now("Could not create {zip_name}: {error}")
                           .format(zip_name=zip_name, error=res["error"]),
                           "red")
        else:
            self._on_toast("✅  Zip complete",
                           ui_tr_now("Created {zip_name} in {dest} "
                                     "({files} file(s)).").format(
                                         zip_name=zip_name, dest=dest,
                                         files=res["files"]), "green")
        self._local_refresh()

    def _local_new_folder(self):
        base = self._browse_dir()
        if not base or not os.path.isdir(base):
            return
        name, ok = QInputDialog.getText(self, ui_tr_now("New Folder"), ui_tr_now("New folder in {path}:").format(path=base))
        name = (name or "").strip()
        if not ok or not name:
            return
        if "/" in name or "\\" in name:
            self._log("New folder: enter a name only, not a path.")
            return
        target = os.path.join(base, name)
        if os.path.exists(target):
            self._log(f"New folder: '{name}' already exists.")
            return
        try:
            os.makedirs(target)
            self._log(f"Created folder {target}")
            self._local_refresh()
        except OSError as ex:
            self._log(f"New folder failed: {ex}")

    def _local_delete_selected(self):
        paths = [p for p in self._selected_local_paths()
                 if p and os.path.exists(p)]
        if not paths:
            return
        names = "\n".join(paths)
        if QMessageBox.question(self, ui_tr_now("Delete"),
                                ui_tr_now("Delete from the local disk?") + f"\n\n{names}") != QMessageBox.Yes:
            return
        for p in paths:
            try:
                if os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p)
                else:
                    os.remove(p)
                self._log(f"Deleted {p}")
            except OSError as ex:
                self._log(f"Delete failed: {p}: {ex}")

    @staticmethod
    def _unique_copy_target(dest, name):
        """A free path for ``name`` inside ``dest``: the name itself if unused,
        else "name - Copy", "name - Copy (2)", … (Explorer-style), so a paste
        into the source's own folder duplicates instead of overwriting."""
        target = os.path.join(dest, name)
        if not os.path.exists(target):
            return target
        stem, ext = os.path.splitext(name)
        n = 1
        while True:
            suffix = " - Copy" if n == 1 else f" - Copy ({n})"
            target = os.path.join(dest, stem + suffix + ext)
            if not os.path.exists(target):
                return target
            n += 1

    def _copy_paths_into_local(self, paths, dest, move=False, dup_in_place=False):
        """Copy (or move) local files/folders into the local folder ``dest``.

        Backs both a drag-drop onto a folder and a local Copy/Cut -> Paste.
        Copies colliding with an existing name get an Explorer-style
        " - Copy" name; a same-folder copy only does that when
        ``dup_in_place`` (deliberate paste), a drag there is a no-op. Moves
        never overwrite and a same-folder move is always a no-op. Failures are
        logged and summarised in one toast.
        """
        fails = []
        done = 0
        dest_abs = os.path.normcase(os.path.abspath(dest))
        for src in paths:
            name = os.path.basename(src.rstrip("/\\")) or src
            src_abs = os.path.normcase(os.path.abspath(src))
            src_is_dir = os.path.isdir(src) and not os.path.islink(src)
            if src_is_dir and (dest_abs == src_abs
                               or dest_abs.startswith(src_abs + os.sep)):
                self._log(f"Skipped {name}: cannot copy a folder into itself.")
                fails.append(f"{name}: cannot copy a folder into itself")
                continue
            same_folder = os.path.normcase(
                os.path.dirname(src_abs.rstrip("\\/"))) == dest_abs
            if same_folder and (move or not dup_in_place):
                continue                     # already here: nothing to do
            target = self._unique_copy_target(dest, name)
            if move and os.path.basename(target) != name:
                self._log(f"Skipped {name}: already exists in {dest}.")
                fails.append(f"{name}: already exists")
                continue
            try:
                if move:
                    shutil.move(src, target)
                elif src_is_dir:
                    shutil.copytree(src, target, symlinks=True)
                else:
                    shutil.copy2(src, target)
                done += 1
                self._log(f"{'Moved' if move else 'Copied'} {src} -> {target}")
            except (OSError, shutil.Error) as ex:
                self._log(f"{'Move' if move else 'Copy'} failed: {src}: {ex}")
                fails.append(f"{name}: {ex}")
        if done:
            self._local_refresh()
        if fails:
            self._toast_failures(fails)

    def _local_rename_selected(self):
        paths = self._selected_local_paths()
        if len(paths) != 1:
            self._log("Select exactly one local item to rename.")
            return
        old = paths[0]
        old_name = os.path.basename(old.rstrip("/\\")) or old
        new_name, ok = QInputDialog.getText(
            self, ui_tr_now("Rename"), ui_tr_now("Rename '{name}' to:").format(name=old_name), text=old_name)
        new_name = new_name.strip()
        if not ok or not new_name or new_name == old_name:
            return
        if "/" in new_name or "\\" in new_name:
            self._log("Rename: enter a name only, not a path.")
            return
        new_path = os.path.join(os.path.dirname(old), new_name)
        if os.path.exists(new_path):
            self._log(f"Rename: '{new_name}' already exists.")
            return
        try:
            os.rename(old, new_path)
            self._log(f"Renamed {old_name} -> {new_name}")
        except OSError as ex:
            self._log(f"Rename failed: {ex}")

    # ==================================================================
    #  drag & drop
    # ==================================================================
    def _next_drag_enter(self, event):
        # Refuse the Next pane's own drags: they now ALSO carry staged file
        # URLs (for OS drops - see _next_start_drag), and accepting those here
        # would round-trip the temp copies right back onto the Next.
        #
        # The custom format is tested FIRST and hasUrls() only after: hasUrls
        # is a DATA PULL (it goes through the mime's retrieveData), and this
        # runs on every drag-move event, so asking it about our own staged
        # drag would interrogate a download still in flight from inside the
        # live drag loop. Cheap question first, and the expensive one never
        # asked for our own payload.
        md = event.mimeData()
        self._drag_hover += 1        # our pane owns the cursor right now
        if (self._connected
                and not md.hasFormat("application/x-zxnu-next-entries")
                and md.hasUrls()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def _pane_drag_leave(self, event):
        """The cursor left one of our panes (or a drag ended on it): the
        payload may be asked for its files again, and that question is no
        longer a mid-drag one. See _drag_over_own_panes."""
        self._drag_hover = 0
        event.accept()

    def _drag_over_own_panes(self):
        """True while a drag is hovering one of THIS widget's panes.

        Set from the panes' own drag handlers, so it needs no OS state and
        no guessing: any payload question asked while this holds comes from
        our own hover handling (Qt asks on every move), never from a drop
        being performed — so the lazy mime must answer instantly instead of
        waiting for a staging download."""
        return self._drag_hover > 0

    def _next_drop(self, event):
        # Accept both files and folders dragged from the local pane or the OS
        # file manager; folders are uploaded recursively (see _put_paths).
        # Never the Next pane's own drags (see _next_drag_enter).
        self._drag_hover = 0     # a DROP: payload questions may wait again
        if event.mimeData().hasFormat("application/x-zxnu-next-entries"):
            event.ignore()
            return
        paths = [u.toLocalFile() for u in event.mimeData().urls()
                 if u.isLocalFile() and os.path.exists(u.toLocalFile())]
        if not paths:
            event.ignore()
            return
        if self._busy_refused():
            # Refuse BEFORE accepting: an accepted-then-discarded drop shows
            # the OS a successful copy while nothing was uploaded.
            event.ignore()
            return
        event.acceptProposedAction()
        self._run_op("Uploading to the Next…", lambda: self._put_paths(paths),
                     detachable=True)

    # How long a finished stage stays reusable for a re-drag of the same
    # selection (seconds). Covers "the drop landed before the download
    # finished - drag again" without re-fetching, while keeping the window
    # short enough that a selection changed ON THE NEXT between drags is
    # unlikely to be served stale.
    DRAG_STAGE_REUSE_S = 180
    # How long a RETIRED stage folder is kept before deletion. The OS file
    # manager copies out of the staged folder itself and that copy can still
    # be running - or queued behind other transfers, or sitting in a paused
    # copy dialog - long after the drop, so folders are aged out, never
    # deleted the moment the next drag replaces them.
    DRAG_STAGE_KEEP_S = 1800

    def _begin_drag_stage(self, entries):
        """Start downloading ``entries`` into a fresh temp folder for a drag
        WITHOUT blocking, and return the stage-state dict the drag's mime
        consults ({'done','ok','staged',...}), or None when staging cannot
        run right now (operation active / disconnected / precheck pending).

        The download runs as a quiet operation (no disabled widget, no
        progress dialog - the drag gesture and both panes must stay alive);
        the drag itself starts immediately and _StagedDragMime waits for
        this stage AT DROP TIME if it has to. A just-finished stage of the
        SAME selection is reused instead of re-downloading - that is what
        makes "the drop came too early, drag again" instant - and replaced
        stage folders are retired and AGED OUT (_retire_drag_stages), never
        deleted on the spot, because the OS file manager may still be
        copying out of them long after a drop."""
        key = tuple(entries)
        st = self._drag_stage
        if (st is not None and st.get('done') and st.get('ok')
                and st.get('key') == key
                and time.monotonic() - st.get('ts', 0) < self.DRAG_STAGE_REUSE_S
                and all(os.path.exists(p) for p in st.get('staged', ()))):
            return st
        if self._op_active or not self._connected or self._precheck is not None:
            return None
        self._retire_drag_stages(st)
        tmp = tempfile.mkdtemp(prefix="zxnu_drag_")
        # Where each item WILL land, known before a single byte arrives: the
        # download writes basenames into the stage folder. The drag needs
        # these immediately - a drag advertising no files reads to Windows
        # as "nothing droppable here" and Explorer shows the no-drop cursor
        # long before the user releases (see _StagedDragMime).
        expect = [os.path.join(tmp, posixpath.basename(p.rstrip("/")) or "item")
                  for p, _d in entries]
        st = {'key': key, 'dir': tmp, 'expect': expect, 'staged': [],
              'done': False, 'ok': False, 'ts': 0.0}
        self._drag_stage = st

        def go():
            for path, is_dir in entries:
                self._prepare_local_download_dir(tmp, path, is_dir)
                self._enqueue(("get", path, tmp))
            self._log(f"Drag: fetching {len(entries)} item(s) for the drop …")

        def done(ok, _fails):
            st['staged'] = ([os.path.join(tmp, e) for e in sorted(os.listdir(tmp))]
                            if ok and os.path.isdir(tmp) else [])
            st['ok'] = bool(ok and st['staged'])
            st['ts'] = time.monotonic()
            st['done'] = True
            if not st['ok']:
                self._log("Drag: nothing staged - a drop will carry no files.")

        self._run_op("Downloading from the Next…", go, on_done=done,
                     quiet_ui=True)
        if not self._op_active and not st['done']:
            # _run_op declined to start (raced by another operation): fail the
            # stage so a drop never waits for a download that never began.
            st['done'] = True
        return st

    def _invalidate_drag_stage(self):
        """Drop the drag-stage reuse cache. The staged FOLDER is only retired,
        never deleted here: an in-flight drag's mime resolves from its own
        stage dict, and the OS may still be copying out of a just-dropped
        one. Called whenever staged content could go stale — every
        connection transition, and every non-staging operation (it may have
        written the very files a cached stage holds pre-write copies of)."""
        if self._drag_stage is not None:
            self._retire_drag_stages(self._drag_stage)
            self._drag_stage = None

    def _retire_drag_stages(self, st):
        """Move stage folder ``st`` (may be None) onto the retirement list,
        delete retired folders old enough that no OS-side copy can still be
        reading them, and - once per session - sweep day-old zxnu_drag_
        leftovers of PREVIOUS runs (nothing can clean a stage folder at app
        exit: the shell may still own it)."""
        now = time.monotonic()
        if st is not None and st.get('dir'):
            self._drag_stage_hist.append({'dir': st['dir'], 'ts': now})
        keep = []
        for h in self._drag_stage_hist:
            if now - h['ts'] < self.DRAG_STAGE_KEEP_S:
                keep.append(h)
            else:
                shutil.rmtree(h['dir'], ignore_errors=True)
        self._drag_stage_hist = keep
        if not self._drag_swept:
            self._drag_swept = True
            cutoff = time.time() - 86400
            try:
                for name in os.listdir(tempfile.gettempdir()):
                    if not name.startswith("zxnu_drag_"):
                        continue
                    p = os.path.join(tempfile.gettempdir(), name)
                    try:
                        if os.path.getmtime(p) < cutoff:
                            shutil.rmtree(p, ignore_errors=True)
                    except OSError:
                        logging.exception("drag-stage sweep: %s", p)
            except OSError:
                logging.exception("drag-stage sweep failed")

    def _await_drag_stage(self, st):
        """The staged local paths for ``st``, waiting (bounded) for a staging
        download still in flight. Called from the drag mime's retrieveData -
        i.e. from inside the target's drop - so it pumps queued events (the
        worker's signals, the staging operation's end) but never user input."""
        deadline = time.monotonic() + self._drag_stage_wait_ms / 1000.0
        while not st['done'] and time.monotonic() < deadline:
            QCoreApplication.processEvents(QEventLoop.ExcludeUserInputEvents)
            time.sleep(0.02)
        if not st['done']:
            self._log("Drag: the drop timed out waiting for the download - "
                      "it keeps running; drag again once it has finished.")
            return []
        return list(st['staged']) if st.get('ok') else []

    def _next_start_drag(self, supported):
        # Drag Next entries to the local pane / OS to download them.
        entries = self._selected_next_entries()
        if not entries:
            return
        # The gesture must never wait for the download (the user releases
        # over the target within a second or two; a UART fetch takes longer),
        # so the staging download starts in the background and the drag
        # starts NOW, with _StagedDragMime handing the URLs over lazily at
        # drop time. The custom payload lets the local pane treat a drop as
        # "download here" even when staging could not run.
        st = self._begin_drag_stage(entries)
        mime = _StagedDragMime(self, st) if st is not None else QMimeData()
        mime.setData("application/x-zxnu-next-entries",
                     "\n".join(f"{'D' if d else 'F'}\t{p}" for p, d in entries).encode())
        if st is not None:
            # Name the staged files RIGHT NOW (they may still be downloading
            # - see _StagedDragMime): Windows asks whether we can produce
            # files while the cursor merely hovers a folder, and answers
            # that question with the drop cursor. Serving the finished
            # stage's real paths when we have them keeps a cache re-drag
            # exact.
            paths = st['staged'] if st.get('ok') else st.get('expect', [])
            mime.setUrls([QUrl.fromLocalFile(p) for p in paths])
        drag = QDrag(self.next_view)
        drag.setMimeData(mime)
        self._drag_hover = 0     # never inherit a previous drag's count
        try:
            drag.exec(Qt.CopyAction)
        finally:
            # The gesture is over however it ended (dropped elsewhere,
            # cancelled, or left the window without a leave event).
            self._drag_hover = 0

    def _local_start_drag(self, supported):
        # Explicit drag-out with real text/uri-list URLs (never the ".." row),
        # so the selection can be dropped on the Next pane, the SD Card tab's
        # explorers or the OS file manager - mirroring the SD Card tab's local
        # explorer (_local_start_drag in zxnu_main).
        paths = [p for p in self._selected_local_paths() if os.path.exists(p)]
        if not paths:
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(p) for p in paths])
        drag = QDrag(self.local_view)
        drag.setMimeData(mime)
        self._drag_hover = 0
        try:
            drag.exec(Qt.CopyAction)
        finally:
            self._drag_hover = 0

    def _local_drag_enter(self, event):
        # Next-pane entries (download here) or file URLs -- from the local pane
        # itself or the OS file manager (copy into the folder dropped on).
        # The custom format is tested first on purpose: hasUrls() is a data
        # pull, and short-circuiting keeps our own staged drag from being
        # interrogated mid-hover (see _next_drag_enter).
        self._drag_hover += 1        # our pane owns the cursor right now
        if (event.mimeData().hasFormat("application/x-zxnu-next-entries")
                or event.mimeData().hasUrls()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def _local_drop_dir(self, event):
        """The local folder a drop lands in: the folder row under the cursor,
        else the pane's current folder (the ".." row counts as current too)."""
        ix = self.local_view.indexAt(event.position().toPoint())
        if ix.isValid() and not self._is_local_updir(ix):
            p = self._path_of(ix)
            if p and os.path.isdir(p):
                return p
        return self._local_dir()

    def _local_drop(self, event):
        # A DROP, not a hover: the staged-URL read below is allowed to wait
        # for a staging download again (see _drag_over_own_panes).
        self._drag_hover = 0
        data = event.mimeData().data("application/x-zxnu-next-entries")
        if not data:
            # Local/OS file drag: copy the dropped items into the folder they
            # were dropped on (a drop back into their own folder is a no-op).
            paths = [u.toLocalFile() for u in event.mimeData().urls()
                     if u.isLocalFile() and os.path.exists(u.toLocalFile())]
            if not paths:
                event.ignore()
                return
            event.setDropAction(Qt.CopyAction)
            event.accept()
            self._copy_paths_into_local(paths, self._local_drop_dir(event))
            return
        event.acceptProposedAction()
        # A Next-pane drag also carries file URLs - the selection, staged to
        # a temp folder by a background download (that is what makes OS drops
        # work - see _next_start_drag / _StagedDragMime). Reading urls() here
        # WAITS for that download if it is still running (the lazy mime's
        # retrieveData), then the staged copies are used instead of
        # downloading a second time; the entry payload below stays the
        # fallback for a drag whose staging failed or never started.
        staged = [u.toLocalFile() for u in event.mimeData().urls()
                  if u.isLocalFile() and os.path.exists(u.toLocalFile())]
        if staged:
            self._copy_paths_into_local(staged, self._local_drop_dir(event))
            return
        # The DROP's folder, not the pane's: a drop onto a folder ROW lands in
        # that folder, exactly as the two staged/URL paths above already do
        # (9.7.29). This arm - a Next drag whose staging never started - was
        # the one that still ignored the row under the cursor.
        dest = self._local_drop_dir(event)
        # Each line is "<D|F>\t<path>"; keep the dir flag so folders (empty ones
        # in particular) are recreated locally, not silently dropped.
        entries = []
        for line in bytes(data).decode(errors="replace").splitlines():
            if "\t" in line:
                flag, path = line.split("\t", 1)
                entries.append((path, flag == "D"))
        if not entries:
            return
        if self._busy_refused():
            # Reachable since quiet staging ops (a previous drag's download
            # still running) stopped disabling the panes.
            return

        def go():
            for path, is_dir in entries:
                self._prepare_local_download_dir(dest, path, is_dir)
                self._enqueue(("get", path, dest))
            self._log(f"Downloading {len(entries)} item(s) to {dest} …")
        self._run_op("Downloading from the Next…", go, detachable=True)


# ``w._op_active``, ``w._precheck``, ``w._cut_jobs``, ``w._xnext`` ... : each
# per-seat field as a property of the widget, reading and writing the bag of
# the CURRENT seat (RemoteExplorerWidget._cur_bag). Everything written before
# there was one operation per Next - in this file, in its tests and outside
# (zxnu_retro_ui and extra/tour_capture read ``_op_active``) - keeps reading
# the seat on show under the name it always used.
for _field in _SEAT_BAG_FIELDS:
    setattr(RemoteExplorerWidget, _field, _seat_bag_property(_field))
del _field
