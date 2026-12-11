"""zxnu_mcp_ops.py — the app side of the MCP server (9.7.57).

``build_mcp_ops(host, …)`` gives MainWindow the MCP server's lifecycle
(``host._mcp_server_start`` / ``_mcp_server_stop`` /
``_mcp_server_restart_if_running``, driven by Settings → "Enable MCP server"
and by the startup restore) and the HOST ADAPTER the tools in zxnu_mcp call:
``_AppMcpHost``, one method per entry of the protocol listed in zxnu_mcp.py.

Every adapter method runs on an HTTP thread of the MCP server. What it may
touch from there is decided per method, and the rule is the one the rest of
the app follows:

* anything that reads or writes a Qt widget, calls an operation closure
  (``load_image``, ``launch_mame``, the listener start/stop, the Settings
  handlers) or creates a QObject goes through ``_UiInvoker.call`` — a
  queued signal carrying the job to the UI thread, the HTTP thread blocked
  on an Event until it returns (or a bounded timeout, so an agent waiting
  on a tool while a modal dialog holds the UI gets an answer rather than a
  hang);
* hdfmonkey runs INLINE on the HTTP thread with ``silent=True`` — exactly
  how the transfer workers call ``execute_hdf_monkey`` off the UI thread —
  under one lock, so two tool calls never write the same image at once;
* the Nexts seated on the ``-listen`` worker are driven through the SAME
  callables the HTTP bridge is built on (``host._re_bridge_callables``, the
  pane's enqueue / make_cmd / state / sessions / enqueue_to): a command
  carrying a ``BridgeReply`` is silent to the Remote Explorer pane and
  answers only through its reply, which is what makes an agent's traffic
  invisible to a user browsing the same Next.

Nothing here changes what the GUI does: the launchers, the image loader and
the servers are the existing closures, called with the arguments their
buttons pass, so an agent can do exactly what a user can and nothing more.
"""

import logging
import os
import subprocess
import sys
import threading
import time

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

import zxnu_api
import zxnu_itchio
from zxnu_config import *                                   # noqa: F401,F403
from zxnu_docker import DockerError, ZxnuDocker
from zxnu_http_bridge import BridgeReply, flask_available
from zxnu_i18n import ui_tr_now
from zxnu_nextzxos_image import (NEXTZXOS_CACHE_DIRNAME, create_nextzxos_image_task,
                                 human_size, image_bytes_in_use,
                                 make_image_mame_bootable_task, mame_bootable_verdict,
                                 size_choice, size_fits)
from zxnu_mcp import (LAUNCH_TIMEOUT, MCP_INSTRUCTIONS, MCP_PATH, McpHttpServer,
                      McpServer, McpToolError, build_mcp_tools)
from zxnu_sdcard_ops import (NEXTZXOS_IMAGE_EXTENSIONS, download_nextzxos_archive,
                             extract_nextzxos_image, nextzxos_download_occupied,
                             nextzxos_image_url)
from zxnu_workers import emulator_launch_entries

UI_CALL_TIMEOUT = 30.0        # a plain widget read / a closure that returns at once
STOP_WAIT_S = 3.0             # how long emulator_stop waits for the tree to end


class _UiInvoker(QObject):
    """Run a callable on the UI thread from any thread.

    Created ON the UI thread (the builder runs in MainWindow.__init__), so
    its queued signal delivers the job there. ``call`` blocks the caller
    until the job returns and re-raises what it raised; ``post`` just
    schedules it. On the UI thread itself ``call`` runs the job inline — a
    queued round trip from the thread that drains the queue would wait on
    itself for ever."""

    request = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.request.connect(self._run, Qt.QueuedConnection)

    @Slot(object)
    def _run(self, job):
        try:
            job()
        except Exception:                                  # noqa: BLE001
            logging.exception("MCP: UI job failed")

    def call(self, fn, timeout=UI_CALL_TIMEOUT):
        if threading.current_thread() is threading.main_thread():
            return fn()
        done = threading.Event()
        box = {}

        def job():
            try:
                box["r"] = fn()
            except BaseException as ex:                    # noqa: BLE001
                box["e"] = ex
            finally:
                done.set()
        self.request.emit(job)
        if not done.wait(timeout):
            raise McpToolError(
                "the app's window did not answer within %d s (a dialog may be "
                "open on it - close it and retry)" % int(timeout))
        if "e" in box:
            raise box["e"]
        return box.get("r")

    def post(self, fn):
        self.request.emit(fn)


def _emulator_label(proc):
    """"MAME" / "CSpect": which emulator a recorded process is.

    The word of the launcher that started it (``zxnu_emulator``, stamped by
    launch_mame and launch_cspect), never a guess from the command line. The
    guess was wrong for the commonest launch there is: the stock NextZXOS
    images are named cspect-next-*.img, so a MAME booting one has "cspect" in
    its own arguments and was listed as CSpect (found 2026-11-05). A process
    nobody stamped is an "emulator": unknown, and said to be.
    """
    label = getattr(proc, "zxnu_emulator", "")
    return label if label and isinstance(label, str) else "emulator"


def _existing_file_words(path):
    """"name (size, modified when)" for a file a refusal names, so whoever
    reads it can tell a stale download from a card with work on it."""
    name = os.path.basename(path)
    try:
        st = os.stat(path)
    except OSError:
        return name
    size = (f"{st.st_size / 1048576:.0f} MB" if st.st_size >= 1048576
            else f"{st.st_size} bytes")
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
    return f"{name} ({size}, modified {when})"


def nextzxos_overwrite_refusal(taken):
    """What image_download_nextzxos answers when its download would write
    over ``taken`` (nextzxos_download_occupied's list, never empty): what is
    there, that nothing was fetched, and the three ways on."""
    folder = os.path.dirname(taken[0]) or "."
    listed = " and ".join(_existing_file_words(p) for p in taken)
    images = [p for p in taken if p.lower().endswith(NEXTZXOS_IMAGE_EXTENSIONS)]
    ways = []
    if images:
        ways.append(f"image_load {images[0]} to use the image that is there")
    ways.append("another dest_dir to keep " + ("them" if len(taken) > 1 else "it")
                + " and download a fresh image")
    ways.append("overwrite=true to replace " + ("them" if len(taken) > 1 else "it")
                + " (only when the user asked for that)")
    return (f"nothing was downloaded: {folder} already holds {listed}, which "
            "this download would replace. Use " + "; or ".join(ways) + ".")


def build_mcp_ops(host, *, configuration_dictionary, save_configuration_file,
                  add_main_log_window, add_nextsync_log_window,
                  _right_disk_content):
    """Define the MCP server's lifecycle and host adapter on ``host``."""
    ui = _UiInvoker(host)
    host._mcp_server = None
    host._mcp_ui_invoker = ui          # keep the QObject alive

    def _log(line):
        # From an HTTP thread: the NextSync console is a QListWidget (UI
        # thread only), the file log is thread-safe.
        logging.info("%s", line)
        ui.post(lambda: add_nextsync_log_window(str(line)))

    # ------------------------------------------------------------------
    class _AppMcpHost:
        """The zxnu_mcp host protocol, over the running MainWindow."""

        def __init__(self):
            self._cmd_lock = threading.Lock()
            self._img_lock = threading.Lock()
            self._catalog_lock = threading.Lock()   # one catalogue query at a time
            self._docker = ZxnuDocker()

        # ---- app ---------------------------------------------------
        def version(self):
            return ZX_NEXT_UNITE_VERSION

        def status(self):
            def on_ui():
                srv = host._mcp_server
                return {
                    "version": ZX_NEXT_UNITE_VERSION,
                    "data_root": ZXNU_DATA_ROOT,
                    "platform": sys.platform,
                    "image": self._image_status_ui(),
                    "tools": self._tools_ui(),
                    "emulators": self._emulators_ui(),
                    "processes": self._processes_ui(),
                    "esp_emulation": self._esp_status_ui(),
                    "nextsync": self._nextsync_status_ui(),
                    "mcp": {"url": srv.url if srv is not None else "",
                            "calls": srv.server.calls if srv is not None else 0,
                            "client": srv.server.last_client if srv is not None else ""},
                }
            return ui.call(on_ui)

        def log_tail(self, console, lines):
            n = max(1, int(lines))
            if console == "file":
                path = ""
                for h in logging.getLogger().handlers:
                    base = getattr(h, "baseFilename", "")
                    if base:
                        path = base
                        break
                if not path or not os.path.isfile(path):
                    return []
                with open(path, "rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    fh.seek(max(0, size - 256 * 1024))
                    text = fh.read().decode("utf-8", "replace")
                return text.splitlines()[-n:]

            def on_ui():
                widget = host.nextsync_log if console == "nextsync" else host.listWidgetLog
                count = widget.count()
                # Newest at index 0 (inserted at the top): answer oldest first.
                rows = [widget.item(i).text() for i in range(min(n, count) - 1, -1, -1)]
                return rows
            return ui.call(on_ui)

        # ---- disk image -------------------------------------------
        def _image_status_ui(self):
            path = host.right_disk_image_path or ""
            loaded = bool(_right_disk_content())
            d = {"path": path, "loaded": loaded,
                 "exists": bool(path) and os.path.isfile(path)}
            if d["exists"]:
                try:
                    d["bytes"] = os.path.getsize(path)
                except OSError:
                    pass
                usage = read_image_fat_usage(path)
                if usage is not None:
                    total = usage.total_clusters * usage.cluster_bytes
                    free = usage.free_clusters * usage.cluster_bytes
                    d["usage"] = {"fat": "FAT%d" % usage.fat_bits,
                                  "total_bytes": total, "free_bytes": free,
                                  "used_percent": round(100.0 * (total - free) / total, 1)
                                  if total else None}
                blocker = getattr(host, "_image_write_blocker", None)
                d["write_blocked"] = blocker(path) if blocker is not None else ""
                key = host._image_state_key(path)
                d["write_state"] = (getattr(host, "_image_write_state", {}) or {}).get(key, "")
            return d

        def image_status(self):
            return ui.call(self._image_status_ui)

        def image_path(self):
            return host.right_disk_image_path or ""

        def image_load(self, path, timeout):
            done = threading.Event()
            box = {}

            def on_ui():
                if path:
                    clean = normalize_sd_image_path(path)
                    host.imageinput.setCurrentText(clean)
                    configuration_dictionary[SETTING_HDDFILE] = clean
                else:
                    host.imageinput.blockSignals(True)
                    host.imageinput.setCurrentText("")
                    host.imageinput.blockSignals(False)
                    configuration_dictionary[SETTING_HDDFILE] = ""
                    save_configuration_file()

                def _cb(success):
                    box["ok"] = bool(success)
                    done.set()
                host.load_image(_cb)
            ui.call(on_ui)
            if not done.wait(timeout):
                return False, "timed out waiting for hdfmonkey to list the image"
            if not path:
                return True, "image unloaded"
            if box.get("ok"):
                return True, "loaded"
            return False, ("hdfmonkey could not list the image (see the SD Card "
                           "console: app_log_tail console=sdcard)")

        def image_recent(self):
            def on_ui():
                combo = host.imageinput
                state = getattr(host, "_image_write_state", {}) or {}
                out = []
                for i in range(combo.count()):
                    p = combo.itemText(i)
                    if not p:
                        continue
                    out.append({"path": p, "exists": os.path.isfile(p),
                                "write_state": state.get(host._image_state_key(p), ""),
                                "loaded": p == (host.right_disk_image_path or "")
                                and bool(_right_disk_content())})
                return out
            return ui.call(on_ui)

        def image_download(self, size, dest_dir, load, overwrite=False):
            url = nextzxos_image_url(size)
            if not url:
                raise McpToolError(f"unknown image size {size!r}")
            dest = dest_dir or os.path.join(ZXNU_DATA_ROOT, "downloads", "nextzxos")
            save_path = os.path.join(dest, os.path.basename(url.rsplit("/", 1)[-1]))
            # Nothing is replaced unless the caller said so. The download is
            # always saved under the archive's own name, so a second one into
            # the same folder used to write over the first - and over the
            # image extracted from it, with whatever had been put on that
            # card since (noticed 2026-11-05, before it cost anything). The
            # wizard's save dialog asks its user; nobody is asked here.
            # Checked before a byte is fetched; the two overwrite=False calls
            # below are what make it certain.
            if not overwrite:
                taken = nextzxos_download_occupied(save_path)
                if taken:
                    raise McpToolError(nextzxos_overwrite_refusal(taken))
            os.makedirs(dest, exist_ok=True)
            ui.post(lambda: add_main_log_window(ui_tr_now(
                "Downloading {name} from {url}").format(name=size, url=url)))
            try:
                download_nextzxos_archive(url, save_path, overwrite=overwrite)
            except FileExistsError as ex:
                raise McpToolError(
                    f"nothing was downloaded: {save_path} appeared as the "
                    "download started and was not replaced") from ex
            except Exception as ex:                        # noqa: BLE001
                logging.error("MCP: NextZXOS download failed: %s", ex)
                raise McpToolError(f"download failed: {ex}") from ex
            blocker = getattr(host, "_image_write_blocker", None)
            try:
                image = extract_nextzxos_image(save_path, refuse=blocker,
                                               overwrite=overwrite)
            except FileExistsError as ex:
                raise McpToolError(
                    f"downloaded to {save_path} but not extracted: "
                    f"{ex.filename or 'the image'} appeared during the "
                    "download and was not replaced") from ex
            except Exception as ex:                        # noqa: BLE001
                logging.error("MCP: NextZXOS extraction failed: %s", ex)
                raise McpToolError(f"downloaded to {save_path} but could not extract: {ex}") from ex
            out = {"ok": True, "zip": save_path, "image": image, "loaded": False}
            ui.post(lambda: add_main_log_window(ui_tr_now(
                "Extracted disk image: {path}").format(path=image)))
            if load and image.lower().endswith((".img", ".hdf")):
                ok, msg = self.image_load(image, 180.0)
                out["loaded"] = ok
                out["message"] = msg
            return out

        # ── Create NextZXOS Image / MAME-bootable rebuild (9.7.65) ──────
        # The tasks the SD Card tab runs (zxnu_nextzxos_image), on this HTTP
        # thread, hdfmonkey under the image lock. The target is any path, so
        # they go to host.execute_hdf_monkey directly rather than through
        # hdfmonkey() below, which is bound to the LOADED image.
        def _hdfmonkey_or_raise(self):
            found = getattr(host, "_hdfmonkey_binary_found", None)
            if found is not None and not found():
                raise McpToolError("hdfmonkey is not installed (SD Card tab -> "
                                   "'Download and install HDF Monkey')")

        def _execute_any(self, command, image, additional_args="", silent=True,
                         extra_argv=None, prompt_if_missing=False, options=None):
            with self._img_lock:
                return host.execute_hdf_monkey(
                    command, image, extra_argv=list(extra_argv or []),
                    options=list(options or []), silent=True,
                    prompt_if_missing=False)

        def _log(self, line):
            ui.post(lambda: add_main_log_window(line))

        @staticmethod
        def _size(size_label):
            choice = size_choice(size_label)
            if choice is None:
                raise McpToolError(f"unknown image size {size_label!r}: 2 GB, 4 GB or 8 GB")
            return choice

        def image_create(self, path, size_label, load, overwrite=False):
            self._hdfmonkey_or_raise()
            size_label, token, _bytes = self._size(size_label)
            target = os.path.abspath(path)
            # Nothing is replaced unless the caller said so (the 9.7.60 rule
            # of image_download, for the same reason: nobody is asked here).
            if os.path.lexists(target) and not overwrite:
                raise McpToolError(f"{target} exists and was not replaced: pass "
                                   "another path, or overwrite: true to replace it")
            self._log(ui_tr_now("Creating a {size} NextZXOS image: {path}").format(
                size=size_label, path=target))
            try:
                info = create_nextzxos_image_task(
                    execute=self._execute_any, target=target, size_token=token,
                    cache_dir=os.path.join(ZXNU_DATA_ROOT, "downloads", NEXTZXOS_CACHE_DIRNAME),
                    progress=lambda _p: None, status=lambda _s: None,
                    cancel_event=threading.Event(), log=self._log,
                    blocker=getattr(host, "_image_write_blocker", None))
            except Exception as ex:                        # noqa: BLE001
                logging.error("MCP: NextZXOS image creation failed: %s", ex)
                self._log(ui_tr_now("Failed creating the NextZXOS image: {error}").format(
                    error=ex))
                raise McpToolError(f"image not created: {ex}") from ex
            self._log(ui_tr_now(
                "NextZXOS image created: {path} (System/Next {version}, {size})").format(
                    path=target, version=info.version, size=size_label))
            out = {"ok": True, "image": target, "version": info.version,
                   "distribution": info.name, "size": size_label, "loaded": False}
            if load:
                ok, msg = self.image_load(target, 180.0)
                out["loaded"] = ok
                out["message"] = msg
            return out

        def image_mame_check(self, path):
            p = path or host.right_disk_image_path or ""
            if not p:
                raise McpToolError("no image loaded and no path given")
            p = os.path.abspath(p)
            if not os.path.isfile(p):
                raise McpToolError(f"no such file: {p}")
            usage = read_image_fat_usage(p)
            verdict = mame_bootable_verdict(usage)
            out = {"path": p, "verdict": verdict, "mame_bootable": verdict == "ok"}
            if usage is not None:
                out.update(fat_bits=int(usage.fat_bits), total_clusters=int(usage.total_clusters),
                           free_clusters=int(usage.free_clusters),
                           cluster_bytes=int(usage.cluster_bytes),
                           bytes_in_use=image_bytes_in_use(usage))
            out["reason"] = {
                "ok": "the Next firmware under MAME reads this FAT layout",
                "fat32-small": "FAT32 with fewer than 65,525 clusters: the Next firmware's "
                               "card driver reads it as FAT16 under MAME and boots nothing "
                               "(CSpect boots it); rebuild it with image_make_mame_bootable",
                "unknown": "not a FAT volume this app can read",
            }[verdict]
            return out

        def image_rebuild(self, source, target, size_label, load, overwrite=False):
            self._hdfmonkey_or_raise()
            src = source or host.right_disk_image_path or ""
            if not src:
                raise McpToolError("no image loaded and no source given")
            src = os.path.abspath(src)
            if not os.path.isfile(src):
                raise McpToolError(f"no such file: {src}")
            size_label, token, size_bytes = self._size(size_label)
            tgt = os.path.abspath(target)
            keyer = getattr(host, "_image_state_key", None) or os.path.normcase
            if keyer(tgt) == keyer(src):
                raise McpToolError("target must not be the source image")
            if os.path.lexists(tgt) and not overwrite:
                raise McpToolError(f"{tgt} exists and was not replaced: pass another "
                                   "target, or overwrite: true to replace it")
            usage = read_image_fat_usage(src)
            if not size_fits(usage, size_bytes):
                raise McpToolError(
                    f"a {size_label} image cannot hold the "
                    f"{human_size(image_bytes_in_use(usage))} in use on {src}: pick a larger size")
            self._log(ui_tr_now("Rebuilding {source} as a {size} FAT32 image: {path}").format(
                source=src, size=size_label, path=tgt))
            try:
                count = make_image_mame_bootable_task(
                    execute=self._execute_any, source=src, target=tgt, size_token=token,
                    work_dir=os.path.join(ZXNU_DATA_ROOT, "downloads", NEXTZXOS_CACHE_DIRNAME),
                    progress=lambda _p: None, status=lambda _s: None,
                    cancel_event=threading.Event(), log=self._log,
                    blocker=getattr(host, "_image_write_blocker", None))
            except Exception as ex:                        # noqa: BLE001
                logging.error("MCP: image rebuild failed: %s", ex)
                self._log(ui_tr_now("Failed rebuilding the image: {error}").format(error=ex))
                raise McpToolError(f"image not rebuilt: {ex}") from ex
            self._log(ui_tr_now(
                "Image rebuilt for MAME: {path} ({count} files, {size})").format(
                    path=tgt, count=count, size=size_label))
            out = {"ok": True, "source": src, "target": tgt, "files": count,
                   "size": size_label, "loaded": False}
            if load:
                ok, msg = self.image_load(tgt, 180.0)
                out["loaded"] = ok
                out["message"] = msg
            return out

        def hdfmonkey(self, verb, argv):
            image = host.right_disk_image_path or ""
            if not image or not _right_disk_content():
                raise McpToolError("no disk image is loaded: image_load (or "
                                   "image_download_nextzxos) first")
            with self._img_lock:
                res = host.execute_hdf_monkey(verb, image, extra_argv=list(argv),
                                              silent=True, prompt_if_missing=False)
            if res.returncode == -1 and res.stdout is None and res.stderr is None:
                raise McpToolError("hdfmonkey is not installed (SD Card tab -> "
                                   "'Download and install HDF Monkey')")
            return res.returncode, res.stdout, res.stderr

        def image_refresh(self, path):
            def on_ui():
                try:
                    host.image_reload_dir(path or "/")
                except Exception:                          # noqa: BLE001
                    logging.exception("MCP: image tree refresh failed")
                gauge = getattr(host, "_update_image_usage_gauge", None)
                if gauge is not None:
                    gauge(None)
            ui.post(on_ui)

        # ---- emulators --------------------------------------------
        def _tools_ui(self):
            hdf = getattr(host, "_hdfmonkey_executable_path", None)
            found = getattr(host, "_hdfmonkey_binary_found", None)
            return {"hdfmonkey": hdf or ("hdfmonkey" if (found and found()) else ""),
                    "cspect": getattr(host, "_cspect_executable_path", None) or "",
                    "cspect_mcp": {"enabled_in_settings": cspect_mcp_enabled(configuration_dictionary),
                                   "port": cspect_mcp_port(configuration_dictionary)},
                    "mame": getattr(host, "_mame_executable_path", None) or "",
                    "mame_flatpak": bool(host._mame_flatpak_enabled())
                    if hasattr(host, "_mame_flatpak_enabled") else False}

        def _emulators_ui(self):
            rows = {}
            for e in emulator_launch_entries(host):
                name = "MAME" if e.name.lower().startswith("mame") else e.name
                rows[name] = {"name": name, "installed": True,
                              "blocked": e.blocked or ""}
            for name in ("MAME", "CSpect"):
                rows.setdefault(name, {"name": name, "installed": False,
                                       "blocked": "not installed"})
            return [rows["MAME"], rows["CSpect"]]

        def emulators(self):
            return ui.call(self._emulators_ui)

        def launch(self, emulator, file, card_path, cspect_mcp=None,
                   cspect_mcp_port=None):
            def on_ui():
                host._last_launch_failure = None
                if emulator == "MAME":
                    fn = getattr(host, "_launch_mame_fn", None)
                    if fn is None:
                        return False, "MAME is not available", None, {}
                    proc = fn(file, card_path=card_path) if file else fn()
                elif emulator == "CSpect":
                    fn = getattr(host, "_launch_cspect_fn", None)
                    if fn is None:
                        return False, "CSpect is not available", None, {}
                    kw = {"mcp": cspect_mcp, "mcp_port": cspect_mcp_port}
                    proc = fn(file, **kw) if file else fn(**kw)
                else:
                    return False, f"unknown emulator {emulator!r}", None, {}
                if proc is None:
                    why = getattr(host, "_last_launch_failure", None)
                    return False, (why[1] if why else f"{emulator} did not start"), None, {}
                extra = {}
                port = int(getattr(proc, "zxnu_mcp_port", 0) or 0)
                if port:
                    extra["cspect_mcp_port"] = port
                    extra["cspect_mcp_note"] = ("CSpect was started with -mcp=%d: its own "
                                                "MCP server (CSpect 4.2.0+, see its "
                                                "ReadMe.txt) listens there" % port)
                return True, f"{emulator} started (pid {proc.pid})", proc.pid, extra
            return ui.call(on_ui, LAUNCH_TIMEOUT)

        def _processes_ui(self):
            out = []
            held = getattr(host, "_images_held_by_us", {}) or {}
            for key, procs in list(held.items()):
                for p in list(procs):
                    if p.poll() is None:
                        row = {"pid": p.pid, "emulator": _emulator_label(p),
                               "image": key}
                        port = int(getattr(p, "zxnu_mcp_port", 0) or 0)
                        if port:
                            row["cspect_mcp_port"] = port
                        out.append(row)
            return out

        def processes(self):
            return ui.call(self._processes_ui)

        def stop_process(self, pid):
            def on_ui():
                held = getattr(host, "_images_held_by_us", {}) or {}
                for procs in held.values():
                    for p in procs:
                        if p.pid == pid and p.poll() is None:
                            return p
                return None
            proc = ui.call(on_ui)
            if proc is None:
                return False, f"no running emulator started from the app has pid {pid}"
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                   capture_output=True, timeout=15)
                else:
                    subprocess.run(["pkill", "-TERM", "-P", str(pid)],
                                   capture_output=True, timeout=15)
                    proc.terminate()
                proc.wait(timeout=STOP_WAIT_S)
            except subprocess.TimeoutExpired:
                return True, f"pid {pid} was told to stop but is still exiting"
            except Exception as ex:                        # noqa: BLE001
                return False, f"could not stop pid {pid}: {ex}"
            return True, f"pid {pid} stopped"

        # ---- RS232 ESP emulation --------------------------------------
        def _esp_status_ui(self):
            server = getattr(host, "_esp_emu", None)
            running = bool(server is not None and server.running)
            try:
                cfg_port = int(configuration_dictionary.get(SETTING_MAME_RS232_ESP_PORT) or 2222)
            except (TypeError, ValueError):
                cfg_port = 2222
            d = {"running": running,
                 "port": server.port if running else cfg_port,
                 "sessions": server.session_count if running else 0,
                 "station_ip": (server.station_ip or server.resolve_station_ip())
                 if running else esp_station_ip_setting(
                     configuration_dictionary.get(SETTING_MAME_RS232_ESP_IP, "")),
                 "verbose": server.verbose if running else str(configuration_dictionary.get(
                     SETTING_MAME_RS232_ESP_VERBOSE, "")).strip().lower() in ("true", "1", "yes", "on"),
                 # Every emulator holding the worker: MAMEs on the null_modem
                 # path and, since 9.7.58, CSpects through the UARTRS232
                 # plugin. The key keeps its name - agents read it.
                 "mame_users": int(getattr(host, "_esp_emu_users", 0) or 0),
                 "enabled_in_settings": str(configuration_dictionary.get(
                     SETTING_MAME_RS232_ESP, "")).strip().lower() in ("true", "1", "yes", "on"),
                 # The CSpect twin of that toggle (9.7.58): a CSpect launch
                 # then installs the UARTRS232 plugin and joins this worker.
                 "cspect_enabled_in_settings": cspect_rs232_esp_enabled(
                     configuration_dictionary)}
            return d

        def esp_status(self):
            return ui.call(self._esp_status_ui)

        def esp_start(self, port, verbose):
            def on_ui():
                starter = getattr(host, "_start_esp_emulation", None)
                if starter is None:
                    return False, "the RS232 ESP emulation is not available in this build", None
                cb = getattr(host, "settings_rs232_esp_checkbox", None)
                if cb is not None and not cb.isChecked():
                    cb.setChecked(True)          # persists; MAME launches wire to it
                if port is not None:
                    spin = getattr(host, "settings_rs232_esp_port_spinbox", None)
                    if spin is not None and spin.value() != int(port):
                        spin.setValue(int(port))   # persists through its handler
                    else:
                        configuration_dictionary[SETTING_MAME_RS232_ESP_PORT] = str(int(port))
                if verbose is not None:
                    vb = getattr(host, "settings_rs232_esp_verbose_checkbox", None)
                    if vb is not None and vb.isChecked() != bool(verbose):
                        vb.setChecked(bool(verbose))
                host._last_launch_failure = None
                server = starter()
                if server is None:
                    why = getattr(host, "_last_launch_failure", None)
                    return False, (why[1] if why else "the RS232 ESP emulation did not start"), None
                note = ""
                if port is not None and server.port != int(port):
                    note = (" (a running MAME holds the worker on port %d; port %d "
                            "applies once every MAME has exited)" % (server.port, int(port)))
                return True, "RS232 ESP emulation running on port %d%s" % (server.port, note), server.port
            return ui.call(on_ui)

        def esp_stop(self, force):
            def on_ui():
                server = getattr(host, "_esp_emu", None)
                if server is None or not server.running:
                    return True, "the RS232 ESP emulation is not running"
                users = int(getattr(host, "_esp_emu_users", 0) or 0)
                if users > 0 and not force:
                    return False, ("%d MAME(s) started from the app still use it; "
                                   "stop them (emulator_stop) or pass force=true" % users)
                host._stop_esp_emulation()
                return True, "RS232 ESP emulation stopped"
            return ui.call(on_ui)

        # ---- NextSync -------------------------------------------------
        def _nextsync_status_ui(self):
            parts = getattr(host, "_re_bridge_callables", None)
            st = parts["state"]() if parts else {}
            roster = self.next_sessions()
            active, rows, maxp = roster if roster else (None, [], 0)
            t = getattr(host, "_nextsync_thread", None)
            bridge = getattr(host, "_re_bridge", None)
            return {
                "listener": {"running": bool(getattr(host, "_re_running", False)),
                             "port": PORT,
                             "sync_root": getattr(host, "_re_sync_root", "") or "",
                             "connected": bool(st.get("connected")),
                             "current_drive": st.get("current") or "",
                             "drives": list(st.get("drives") or []),
                             "active": active, "max_sessions": maxp,
                             "sessions": [{"sid": s, "addr": a, "name": n,
                                           "active": s == active} for s, a, n in rows]},
                "classic": {"running": bool(t is not None and t.is_alive()),
                            "sync_root": configuration_dictionary.get(
                                SETTING_NEXTSYNC_EXPLORERPATH, "") or ""},
                "http_bridge": self._bridge_status_ui(),
            }

        def _bridge_status_ui(self):
            """The HTTP bridge as nextsync_status and nextsync_browser_info
            show it. 9.7.83 adds what a Next's Unite! browser depends on:
            whether the bearer token is asked, whether the catalogue routes
            answer, and who is asking for the token (never the token)."""
            bridge = getattr(host, "_re_bridge", None)
            running = bool(bridge is not None and bridge.running)
            token_on = (configuration_dictionary.get(
                SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED) or "").strip().lower() in (
                    "true", "1", "yes", "on")
            token = (configuration_dictionary.get(
                SETTING_NEXTSYNC_HTTP_TOKEN) or "").strip()
            asker = getattr(host, "_token_ask", None)
            return {"running": running,
                    "port": bridge.port if running
                    else int(configuration_dictionary.get(SETTING_NEXTSYNC_HTTP_PORT) or 80),
                    "flask_installed": flask_available(),
                    "token_required": bool(token_on and token),
                    "token_stored": bool(token),
                    "catalogue_routes": bool(
                        running and getattr(host, "_browse_service", None) is not None),
                    "token_ask": asker.status() if asker is not None else None}

        def nextsync_status(self):
            return ui.call(self._nextsync_status_ui)

        def browser_bridge_status(self):
            return ui.call(self._bridge_status_ui)

        def browser_list(self, mode, query, source, page, t, kind=0):
            """The page of twelve a Next's Unite! browser is shown for this
            question: the catalogue service's own answer, the one its
            /u/list route gives with &json=1. `kind` is that route's k=
            (zxArt's three lists: 0 productions, 1 By letter, 2 Pictures).
            On the caller's thread, as the bridge calls it on its own: the
            service asks no Qt."""
            def ask(svc):
                if source:
                    snap = svc.query(mode, query, t=t or None, src=source,
                                     kind=kind)
                else:
                    snap = svc.query(mode, query, t=t or None)
                return svc.page_json(snap, page, 12)
            return self._ask_browse(ask)

        @staticmethod
        def _ask_browse(ask):
            """What ask(the catalogue service) returns, or why it cannot."""
            svc = getattr(host, "_browse_service", None)
            if svc is None:
                raise McpToolError(
                    "the catalogue service is built when the HTTP bridge "
                    "first starts: call nextsync_http_bridge_start")
            try:
                return ask(svc)
            except McpToolError:
                raise
            except Exception as ex:                        # noqa: BLE001
                raise McpToolError(str(ex) or type(ex).__name__) from ex

        def browser_item(self, t, i):
            """Entry `i` of the result `t` as a Next's detail view has it:
            the route /u/item's answer with p=1, x=1 and &json=1."""
            return self._ask_browse(lambda svc: svc.item_json(
                svc.item(t, i, props=True, web=True)))

        def browser_files(self, t, i, first):
            """The manifest of that entry's download, which the first call
            starts: the route /u/files's answer with &json=1."""
            def ask(svc):
                got = svc.files(t, i, first)
                for line in got["news"]:       # once, as the bridge logs it
                    _log(f"MCP: nextsync_browser_files: {line}")
                return svc.files_json(got)
            return self._ask_browse(ask)

        def browser_update(self, flavor, version):
            """Whether a newer build of that ZX Next Remote can be had: the
            route /u/update's answer with &json=1, and why not."""
            def ask(svc):
                got = svc.update(flavor, version)
                out = svc.update_json(got)
                if not got["update"]:
                    out["why"] = got.get("why") or "up to date"
                return out
            return self._ask_browse(ask)

        def browser_feedback(self, t, i):
            """What people wrote about entry `i` of the result `t` (GetIt's
            reviews, zxArt's comments): the catalogue service's own answer,
            the one its /u/feedback route gives with &json=1, plus `text`,
            every line a Next prints. On the caller's thread, like
            browser_list."""
            def ask(svc):
                out = svc.feedback_json(svc.feedback(t, i))
                # The wait for the source, if any, is behind: hold=0.
                out["text"] = svc.feedback_text(t, i, hold=0)
                return out
            return self._ask_browse(ask)

        # ---- the app in Docker (zxnu_docker): no Qt, the caller's thread
        @staticmethod
        def _ask_docker(ask, *args):
            try:
                return ask(*args)
            except DockerError as ex:
                raise McpToolError(str(ex)) from ex

        def docker_status(self):
            return self._docker.status()

        def docker_build(self, wait):
            _log("MCP: building the Docker image")
            return self._ask_docker(self._docker.build, wait)

        def docker_start(self, name, servers, bridge_port, nextsync_port,
                         bearer_token, itchio, keep_running, auto_update):
            key = self._itch_key() if itchio else ""
            if itchio and not key:
                raise McpToolError("no itch.io API key is saved in the app "
                                   "(the itch.io tab)")
            out = self._ask_docker(
                self._docker.start, name, servers, bridge_port, nextsync_port,
                bearer_token, key, keep_running, auto_update)
            _log(f"MCP: the Docker container {name} is started")
            return out

        def docker_stop(self, name, remove):
            out = self._ask_docker(self._docker.stop, name, remove)
            _log(f"MCP: the Docker container {name} is stopped")
            return out

        def docker_logs(self, name, lines):
            return self._ask_docker(self._docker.logs, name, lines)

        def set_sync_root(self, path):
            def on_ui():
                asked = (path or "").replace("\\", "/")
                # "/" itself is a folder (the filesystem root on Linux and
                # macOS): stripped to "" it was answered "not a folder",
                # where the rule below has the true reason (9.7.85's first
                # CI run, both legs).
                norm = asked.rstrip("/") or ("/" if asked.startswith("/") else "")
                if len(norm) == 2 and norm[1] == ":":
                    norm += "/"         # a bare "C:" is drive-relative
                if not norm or not os.path.isdir(norm):
                    return False, f"not a folder: {path}"
                norm = os.path.abspath(norm).replace("\\", "/")
                # The rule the default sync root is chosen by, and (minus
                # its write test) the one the pane's own walk is held to: a
                # drive root, the home folder, a system folder or one that
                # cannot be written to is refused, with the reason, and
                # nothing moves. Said here rather than left to the pane,
                # which would go there, keep the previous sync root without
                # a word - its rule for a walk - and leave this tool
                # answering "set" for a root that was not.
                why = nextsync_root_unsuitable(norm)
                if why:
                    return False, (f"{norm} cannot be the sync root ({why}): "
                                   "the sync root stays "
                                   + (getattr(host, "_re_sync_root", "")
                                      or "unset"))
                widget = getattr(host, "_re_widget", None)
                if widget is not None:
                    # The sync root IS the folder the Remote Explorer's
                    # local pane shows (it follows that pane), so the pane
                    # is what moves: the widget then notifies the host,
                    # which persists it.
                    widget.set_local_dir(norm)
                    now = widget.sync_root() or ""
                    if os.path.normcase(now.rstrip("/")) != os.path.normcase(
                            norm.rstrip("/")):
                        return False, (f"the pane is on {norm}, but the sync "
                                       f"root stays {now or 'unset'}")
                else:
                    # Not built yet: it opens on the saved sync root.
                    configuration_dictionary[SETTING_NEXTSYNC_EXPLORERPATH] = norm
                    host._re_sync_root = norm
                    save_configuration_file()
                return True, f"sync root set to {norm}"
            return ui.call(on_ui)

        def listener_start(self, sync_root):
            def on_ui():
                if getattr(host, "_re_running", False):
                    return True, "the listener is already running"
                if not getattr(host, "_re_sync_root", ""):
                    # Never asked for: the folder the Remote Explorer's local
                    # pane shows, the saved root while that pane is not built
                    # yet, or the default one (host._re_adopt_sync_root).
                    adopt = getattr(host, "_re_adopt_sync_root", None)
                    if adopt is not None:
                        adopt()
                    else:
                        root = configuration_dictionary.get(SETTING_NEXTSYNC_EXPLORERPATH, "") or ""
                        if root and os.path.isdir(root):
                            host._re_sync_root = root.replace("\\", "/").rstrip("/")
                if not getattr(host, "_re_sync_root", ""):
                    return False, ("no folder can be used as the sync root: pass "
                                   "sync_root=<local folder> (or nextsync_set_sync_root)")
                t = getattr(host, "_nextsync_thread", None)
                if t is not None and t.is_alive():
                    return False, "the classic NextSync server is running: nextsync_classic_stop first"
                tabs = getattr(host, "nextsync_mode_tabs", None)
                if tabs is not None and tabs.currentIndex() != TRANSFER_SUBTAB_REMOTE:
                    # This run only, like -start-remote-explorer-listener: the
                    # experience choice and the saved sub-tab stay as they were.
                    host._re_open_restoring = True
                    host._transfer_subtab_restoring = True
                    try:
                        tabs.setCurrentIndex(TRANSFER_SUBTAB_REMOTE)
                    finally:
                        host._re_open_restoring = False
                        host._transfer_subtab_restoring = False
                host._nextsync_re_toggle_server()
                if getattr(host, "_re_running", False):
                    return True, "listening on port %d; run `.sync5` (or ZX Next Remote's Listener) on the Next" % PORT
                return False, "the listener did not start (see app_log_tail console=nextsync)"
            return ui.call(on_ui)

        def listener_stop(self):
            def on_ui():
                if not getattr(host, "_re_running", False):
                    return True, "the listener was not running"
                host._nextsync_stop_listen_server_fn()
                return True, "listener stopped"
            return ui.call(on_ui, 30.0)

        def classic_start(self, mode):
            def on_ui():
                if getattr(host, "_re_running", False):
                    return False, "the Remote Explorer listener is running: nextsync_listener_stop first"
                t = getattr(host, "_nextsync_thread", None)
                if t is not None and t.is_alive():
                    return False, "the classic NextSync server is already running"
                root = configuration_dictionary.get(SETTING_NEXTSYNC_EXPLORERPATH, "") or ""
                if not root or not os.path.isdir(root):
                    return False, "no sync root is set: nextsync_set_sync_root first"
                if mode == "always":
                    host.nextsync_alwayssync_checkbox.setChecked(True)
                else:
                    host.nextsync_synconce_checkbox.setChecked(True)
                # The start opens a MODAL progress dialog and blocks until the
                # sync ends: posted, so this tool answers at once.
                ui.post(host._nextsync_start_server_fn)
                return True, ("classic NextSync server starting on port %d (%s); run "
                              "`.sync5` on the Next" % (PORT, mode))
            return ui.call(on_ui)

        def classic_stop(self):
            def on_ui():
                t = getattr(host, "_nextsync_thread", None)
                flag = getattr(host, "_nextsync_cancel_flag", None)
                if t is None or not t.is_alive() or flag is None:
                    return True, "the classic NextSync server was not running"
                flag.set()
                return True, "stop requested; the current file finishes first"
            return ui.call(on_ui)

        def bridge_start(self, port):
            def on_ui():
                if not flask_available():
                    return False, "the HTTP bridge needs the optional 'flask' package"
                b = getattr(host, "_re_bridge", None)
                if b is not None and b.running:
                    return True, "the HTTP bridge is already running on port %d" % b.port
                if port is not None:
                    spin = getattr(host, "settings_http_port_spinbox", None)
                    if spin is not None:
                        spin.blockSignals(True)
                        spin.setValue(int(port))
                        spin.blockSignals(False)
                    configuration_dictionary[SETTING_NEXTSYNC_HTTP_PORT] = str(int(port))
                    save_configuration_file()
                host._nextsync_http_bridge_start()
                b = getattr(host, "_re_bridge", None)
                if b is not None and b.running:
                    return True, "HTTP bridge listening on port %d" % b.port
                return False, "the HTTP bridge did not start (see app_log_tail console=nextsync)"
            return ui.call(on_ui)

        def bridge_stop(self):
            def on_ui():
                b = getattr(host, "_re_bridge", None)
                if b is None or not b.running:
                    return True, "the HTTP bridge was not running"
                host._nextsync_http_bridge_stop()
                return True, "HTTP bridge stopped"
            return ui.call(on_ui)

        # ---- the seated Nexts ------------------------------------------
        def next_sessions(self):
            parts = getattr(host, "_re_bridge_callables", None)
            if not parts:
                return None
            try:
                active, rows, maxp = parts["sessions"]()
            except Exception:                              # noqa: BLE001
                logging.exception("MCP: roster read failed")
                return None
            return (active, [(int(s), str(a), str(n or "")) for s, a, n in rows], int(maxp))

        def next_cmd(self, op, a1, a2, session, timeout):
            parts = getattr(host, "_re_bridge_callables", None)
            if not parts or not getattr(host, "_re_running", False):
                raise McpToolError("the NextSync listener is not running: "
                                   "nextsync_listener_start first")
            st = parts["state"]()
            if not st.get("connected"):
                raise McpToolError("no Next is seated on the listener: on the Next run "
                                   "`.sync5` (or ZX Next Remote's Listener) pointed at "
                                   "this PC, then retry")
            reply = BridgeReply()
            cmd = parts["make_cmd"](op, a1, a2, reply)
            if cmd is None:
                raise McpToolError(f"'{op}' is not supported by this server")
            with self._cmd_lock:
                if session is not None:
                    if not parts["enqueue_to"](int(session), cmd):
                        raise McpToolError(f"session {session} is gone - next_sessions "
                                           "for the live list")
                elif not parts["enqueue"](cmd):
                    raise McpToolError("the listener stopped")
                res = reply.wait(timeout)
            if res is None:
                raise McpToolError("timed out after %d s waiting for the Next to answer %s"
                                   % (int(timeout), op))
            return res

        def next_select(self, sid):
            parts = getattr(host, "_re_bridge_callables", None)
            if not parts or not getattr(host, "_re_running", False):
                return False, "the NextSync listener is not running"
            roster = self.next_sessions()
            sids = [s for s, _a, _n in (roster[1] if roster else [])]
            if sid not in sids:
                return False, f"no seated Next has sid {sid} (seated: {sids})"
            if not parts["enqueue"](("select_next", sid)):
                return False, "the listener stopped"
            return True, f"session {sid} is now the active one"

        # ---- the online catalogues (9.7.58) ---------------------------
        # A search is the TAB'S OWN handler - the function its Search /
        # Latest / Random button is wired to - run on the UI thread and
        # waited for here, so an agent gets exactly the list the tab shows
        # (and the user sees it arrive). Nothing about how a source is
        # queried is re-derived at this layer. Two things the tabs do not
        # give a caller are handled here: a search that the user replaces
        # in the same moment never reports back (the panes drop a
        # superseded run's callback), hence the timeout; and the Unite!
        # handlers take no callback at all, so their end is read off the
        # bulk flag they set and clear.
        _CATALOG_LAST = {"getit": "_getit_last_entries",
                         "zxdb": "_zxdb_last_entries",
                         "zxart": "_zxart_last_entries",
                         "itchio": "_itchio_last_entries"}

        def _catalog_sources_ui(self):
            getit = callable(getattr(host, "getit_run_search", None))
            zxdb = bool(ZX_NEXT_UNITE_SHOW_ZXDB_PANE) and callable(
                getattr(host, "zxdb_run_search", None))
            zxart = bool(ZX_NEXT_UNITE_SHOW_ZXART_PANE) and callable(
                getattr(host, "zxart_run_search", None))
            itch_built = callable(getattr(host, "_itchio_cross_search", None))
            itch_on = itch_built and bool(getattr(host, "_itchio_connected", False))
            unite = getit and callable(getattr(host, "_allinone_on_search", None))
            hidden = "this tab is hidden in this build of the app"
            no_dl = ("the app does not offer downloads from this catalogue "
                     "(they are switched off in this build); open the entry's "
                     "page instead")
            return [
                {"source": "unite", "available": unite,
                 "reason": "" if unite else "the Unite! tab is not available",
                 "search": unite, "latest": unite, "random": unite,
                 "download": False,
                 "note": "a view over the sources below: download an entry "
                         "through the source it came from"},
                {"source": "getit", "available": getit,
                 "reason": "" if getit else "the GetIt tab is not available",
                 "search": getit, "latest": getit, "random": getit,
                 "download": getit},
                {"source": "zxdb", "available": zxdb,
                 "reason": "" if zxdb else hidden,
                 "search": zxdb, "latest": zxdb, "random": zxdb,
                 "download": False, "note": no_dl},
                {"source": "zxart", "available": zxart,
                 "reason": "" if zxart else hidden,
                 "search": zxart, "latest": zxart, "random": zxart,
                 "download": False, "note": no_dl},
                {"source": "itchio", "available": itch_on,
                 "reason": "" if itch_on else (
                     "not connected: enter your itch.io API key in the "
                     "itch.io tab" if itch_built else
                     "the optional itch-dl package is not installed, so the "
                     "itch.io tab is not built"),
                 "search": itch_on, "latest": False, "random": False,
                 "download": itch_on,
                 "note": "your own library (collections, purchases, your "
                         "projects), not the whole site"},
            ]

        def catalog_sources(self):
            return ui.call(self._catalog_sources_ui)

        @staticmethod
        def _catalog_copy(entries, source):
            """The tab's entries, safe to hand to another thread: copies,
            without zxArt's whole server payload, tagged with their source
            and - where the source has one - their web page."""
            out = []
            for e in entries or []:
                if not isinstance(e, dict):
                    continue
                src = e.get("_fav_source") or source or e.get("source") or ""
                row = {k: v for k, v in e.items() if k != "_source"}
                row["_fav_source"] = src
                try:
                    if src == "zxdb":
                        row["_url"] = zxnu_api.zxdb_entry_website_url(e.get("id"))
                    elif src == "zxart":
                        row["_url"] = zxnu_api.zxart_entry_website_url(e)
                except Exception:                              # noqa: BLE001
                    pass
                out.append(row)
            return out

        def catalog_query(self, kind, source, query, timeout):
            if not self._catalog_lock.acquire(timeout=timeout):
                return False, "another catalogue request is still running", []
            try:
                done = threading.Event()
                box = {}

                def on_ui():
                    rows = {r["source"]: r for r in self._catalog_sources_ui()}
                    row = rows.get(source)
                    if row is None:
                        raise McpToolError(f"unknown catalogue: {source}")
                    if not row["available"]:
                        raise McpToolError(f"{source}: {row['reason']}")
                    if not row.get(kind):
                        raise McpToolError(f"{source} has no '{kind}'")
                    if source == "unite":
                        if getattr(host, "_allinone_bulk_active", False):
                            raise McpToolError(
                                "a Unite! search is already running in the "
                                "app - retry in a moment")
                        if kind == "search":
                            host.allinone_search_input.setText(query)
                            host._allinone_on_search()
                        elif kind == "latest":
                            host._allinone_on_latest()
                        else:
                            host._allinone_on_random()
                        deadline = time.monotonic() + timeout

                        def poll():
                            # The fan-out raises this flag when it starts
                            # and clears it - after one merged rebuild -
                            # when every source has answered.
                            if not getattr(host, "_allinone_bulk_active", False):
                                box["entries"] = self._catalog_copy(
                                    getattr(host, "_allinone_all_entries", None), None)
                                done.set()
                            elif time.monotonic() < deadline:
                                QTimer.singleShot(150, poll)
                        QTimer.singleShot(150, poll)
                        return

                    def finished():
                        # The pane fills its list BEFORE it calls back.
                        box["entries"] = self._catalog_copy(
                            getattr(host, self._CATALOG_LAST[source], None), source)
                        done.set()
                    if kind == "search":
                        if source == "itchio":
                            host._itchio_cross_search(query, finished)
                        else:
                            getattr(host, "_cross_search_" + source)(query, finished)
                    else:
                        getattr(host, f"{source}_on_{kind}")(finished)

                ui.call(on_ui)
                if not done.wait(timeout):
                    return False, (
                        f"the {source} {kind} did not finish within "
                        f"{int(timeout)} s: the catalogue did not answer, or "
                        "a search started in the app at the same moment "
                        "replaced this one"), []
                return True, "", box.get("entries") or []
            finally:
                self._catalog_lock.release()

        def _catalog_known_entry(self, source, item_id):
            """The entry the tabs last listed under this id - its title, and
            for itch.io the whole game record the API calls need."""
            def on_ui():
                pools = [getattr(host, self._CATALOG_LAST.get(source, ""), None) or [],
                         getattr(host, "_allinone_all_entries", None) or []]
                if source == "itchio":
                    pools.append(getattr(host, "_itchio_library", None) or [])
                for pool in pools:
                    for e in pool:
                        if (isinstance(e, dict) and str(e.get("id")) == str(item_id)
                                and (e.get("_fav_source") or source) == source):
                            return dict(e)
                return None
            return ui.call(on_ui)

        def _itch_key(self):
            return str(configuration_dictionary.get(SETTING_ITCHIO_API_KEY, "") or "").strip()

        def _itch_game(self, item_id):
            if not self._itch_key():
                raise McpToolError("no itch.io API key is configured: enter "
                                   "it in the itch.io tab")
            game = self._catalog_known_entry("itchio", item_id)
            if not game or not game.get("url"):
                raise McpToolError(
                    f"itch.io entry {item_id} is not in the app's lists: find "
                    "it first with catalog_search (source itchio)")
            return game

        def catalog_detail(self, source, item_id):
            try:
                if source == "getit":
                    d = zxnu_api.getit_parse_detail(
                        zxnu_api.getit_fetch(f"/nx/{item_id}/f/"))
                    if not (d.get("TITL") or d.get("LINK")):
                        raise McpToolError(f"GetIt has no entry {item_id}")
                    out = {"source": "getit", "id": item_id,
                           "title": d.get("TITL", ""), "author": d.get("AUTH", ""),
                           "file": d.get("LINK", ""), "size": d.get("FSIZ", ""),
                           "version": d.get("VER", ""), "date": d.get("DATE", ""),
                           "downloaded_times": d.get("HITS", ""),
                           "md5": d.get("MD5", ""),
                           "description": d.get("DESC", ""),
                           "url": d.get("URL", ""), "download": True}
                    return {k: v for k, v in out.items() if v not in ("", None)}
                if source == "zxdb":
                    d = zxnu_api.zxdb_parse_game_detail(
                        zxnu_api.zxdb_fetch_json(f"/entries/{item_id}"))
                    files = zxnu_api._filter_download_urls(d.get("downloads") or [])
                    out = {"source": "zxdb", "id": item_id,
                           "url": zxnu_api.zxdb_entry_website_url(item_id),
                           "download": False,
                           "download_note": "the app does not offer ZXDB "
                                            "downloads; the files are listed "
                                            "for reference"}
                    for key in ("title", "year", "authors", "publishers", "machine",
                                "genre", "language", "description", "remarks"):
                        if d.get(key) not in ("", None, []):
                            out[key] = d[key]
                    out["files"] = [
                        {k: f.get(k) for k in ("filename", "type", "format", "size", "url")
                         if f.get(k) not in ("", None)} for f in files[:60]]
                    return out
                if source == "zxart":
                    known = self._catalog_known_entry("zxart", item_id) or {"id": item_id}
                    out = {"source": "zxart", "id": item_id, "download": False,
                           "download_note": "the app does not offer zxArt "
                                            "downloads; open the entry's page"}
                    for key in ("title", "year", "author", "machine", "genre"):
                        if known.get(key) not in ("", None, []):
                            out[key] = known[key]
                    try:
                        out["url"] = zxnu_api.zxart_entry_website_url(known)
                    except Exception:                          # noqa: BLE001
                        pass
                    return out
                game = self._itch_game(item_id)
                dest = os.path.join(ZXNU_DATA_ROOT, DOWNLOADS_CSPECT_DIRNAME)
                listed = zxnu_itchio.list_installable_uploads(game, self._itch_key())
                out = {"source": "itchio", "id": item_id,
                       "title": game.get("title", ""), "author": game.get("author", ""),
                       "url": game.get("url", ""),
                       "description": game.get("short_text", ""),
                       "download": listed is not None,
                       "installed_path": zxnu_itchio.installed_path(game, dest) or ""}
                if listed is None:
                    out["download_note"] = ("your account has no download for "
                                            "this item (not owned, or no key)")
                else:
                    out["uploads"] = [
                        {"filename": u.get("filename"), "size": u.get("size"),
                         "version": u.get("version_name")} for u in listed[2][:40]]
                return {k: v for k, v in out.items() if v not in ("", None)}
            except McpToolError:
                raise
            except Exception as ex:                            # noqa: BLE001
                raise McpToolError(
                    f"{source} did not answer for {item_id}: {ex}") from ex

        def catalog_download(self, source, item_id, dest_dir):
            if source in ("zxdb", "zxart"):
                raise McpToolError(
                    "the app does not offer downloads from "
                    + ("ZXDB" if source == "zxdb" else "zxArt")
                    + " (they are switched off in this build); catalog_detail "
                      "gives the entry's page")
            try:
                if source == "getit":
                    d = zxnu_api.getit_parse_detail(
                        zxnu_api.getit_fetch(f"/nx/{item_id}/f/"))
                    title, link = d.get("TITL", ""), d.get("LINK", "")
                    if not (title or link):
                        raise McpToolError(f"GetIt has no entry {item_id}")
                    root = dest_dir or os.path.join(ZXNU_DATA_ROOT, DOWNLOADS_ROOT_DIRNAME)
                    folder = os.path.join(
                        root, zxnu_api.getit_safe_folder_name(title or link, item_id))
                    os.makedirs(folder, exist_ok=True)
                    path = zxnu_api.getit_download_entry(
                        item_id, folder, os.path.basename(link) if link else "")
                    _log(f"MCP: downloaded GetIt entry {item_id} "
                         f"({title or link}) to {path}")
                    return {"source": "getit", "id": item_id, "title": title,
                            "folder": folder, "files": [path],
                            "bytes": os.path.getsize(path)}
                game = self._itch_game(item_id)
                text = (str(game.get("url") or "") + " "
                        + str(game.get("title") or "")).lower()
                if "cspect" in text or zxnu_itchio.is_zxnextremote_entry(game):
                    raise McpToolError(
                        "install CSpect and ZX Next Remote from the itch.io "
                        "tab: the app sets them up there (emulator detection, "
                        "the plugin offer, the update checks), which a plain "
                        "download would skip")
                key = self._itch_key()
                dest = os.path.join(ZXNU_DATA_ROOT, DOWNLOADS_CSPECT_DIRNAME)
                os.makedirs(dest, exist_ok=True)
                listed = zxnu_itchio.list_installable_uploads(game, key)
                if listed is None:
                    ok, message = zxnu_itchio.install_game(game, key, dest, log_cb=_log)
                    if not ok:
                        raise McpToolError(str(message))
                else:
                    uploads = listed[2]
                    if not uploads:
                        raise McpToolError("itch.io lists no download for this item")
                    zxnu_itchio.download_owned_upload(
                        game, key, dest, uploads[0], listed[1], log_cb=_log)
                install = zxnu_itchio.installed_path(game, dest)
                if not install:
                    raise McpToolError("the download finished but its folder "
                                       "was not found under " + dest)
                folder = install
                zips = zxnu_itchio.find_extractable_zips(install)
                if zips:
                    folder = zxnu_itchio.extract_zip(zips[0])
                files = []
                for dirpath, _dirs, names in os.walk(folder):
                    for name in sorted(names):
                        files.append(os.path.join(dirpath, name))
                        if len(files) >= 500:
                            break
                _log(f"MCP: downloaded itch.io entry {item_id} "
                     f"({game.get('title', '')}) to {folder}")
                return {"source": "itchio", "id": item_id,
                        "title": game.get("title", ""), "folder": folder,
                        "files": files}
            except McpToolError:
                raise
            except Exception as ex:                            # noqa: BLE001
                raise McpToolError(
                    f"the {source} download of {item_id} failed: {ex}") from ex

    adapter = _AppMcpHost()
    host._mcp_host_adapter = adapter

    # ------------------------------------------------------------------
    def _mcp_port():
        return mcp_server_port(configuration_dictionary)

    def _mcp_token():
        if not mcp_token_enabled(configuration_dictionary):
            return None
        return (configuration_dictionary.get(SETTING_MCP_TOKEN) or "").strip() or None

    def _mcp_connect_hint():
        """The one-line client setup for the CURRENT settings (shown in
        Settings, logged at start): Claude Code's `claude mcp add`."""
        srv = host._mcp_server
        url = srv.url if srv is not None and srv.running else \
            "http://127.0.0.1:%d%s" % (_mcp_port(), MCP_PATH)
        cmd = "claude mcp add --transport http zx-next-unite " + url
        tok = _mcp_token()
        if tok:
            cmd += ' --header "Authorization: Bearer %s"' % tok
        return cmd
    host._mcp_connect_hint = _mcp_connect_hint

    def _refresh_hint():
        fn = getattr(host, "_mcp_refresh_hint", None)
        if fn is not None:
            try:
                fn()
            except Exception:                              # noqa: BLE001
                logging.exception("MCP: hint refresh failed")

    def _mcp_server_start():
        if host._mcp_server is not None and host._mcp_server.running:
            return
        port = _mcp_port()
        token = _mcp_token()
        mcp = McpServer(build_mcp_tools(adapter), ZX_NEXT_UNITE_VERSION,
                        instructions=MCP_INSTRUCTIONS, log=_log)
        srv = McpHttpServer(mcp, port=port, auth_token=token, log=_log)
        try:
            srv.start()
        except OSError as ex:
            host._mcp_server = None
            logging.error("MCP server failed to start: %s", ex)
            add_nextsync_log_window(ui_tr_now(
                "MCP server NOT started: {error}").format(error=ex))
            if srv.port_in_use:
                host._show_toast(
                    "MCP server not started",
                    ui_tr_now("Port {port} is already in use; the MCP server has "
                              "not been started.").format(port=port),
                    variant="red", duration_ms=12000)
            else:
                host._show_toast("MCP server not started", str(ex),
                                 variant="yellow", duration_ms=12000)
            _refresh_hint()
            return
        host._mcp_server = srv
        add_nextsync_log_window(ui_tr_now(
            "MCP server listening on {url}").format(url=srv.url))
        if token:
            add_nextsync_log_window(ui_tr_now(
                "MCP server: bearer-token protection is ON (requests must carry "
                "Authorization: Bearer <token>; others get HTTP 401)"))
        add_nextsync_log_window("MCP: " + _mcp_connect_hint())
        host._show_toast(
            "MCP server started",
            ui_tr_now("Serving on {url}. An AI agent (Claude Code, Claude Desktop...) "
                      "can now drive ZX Next Unite: connect it with the command "
                      "shown in Settings.").format(url=srv.url),
            variant="green", duration_ms=6000)
        _refresh_hint()

    def _mcp_server_stop():
        srv, host._mcp_server = host._mcp_server, None
        if srv is not None:
            srv.stop()
            add_nextsync_log_window(ui_tr_now("MCP server stopped."))
        _refresh_hint()

    def _mcp_server_restart_if_running():
        if host._mcp_server is not None and host._mcp_server.running:
            _mcp_server_stop()
            _mcp_server_start()
        else:
            _refresh_hint()

    def _mcp_status():
        srv = host._mcp_server
        return {"running": bool(srv is not None and srv.running),
                "url": srv.url if srv is not None else "",
                "port": srv.port if srv is not None else _mcp_port(),
                "token_required": bool(_mcp_token())}

    host._mcp_server_start = _mcp_server_start
    host._mcp_server_stop = _mcp_server_stop
    host._mcp_server_restart_if_running = _mcp_server_restart_if_running
    host._mcp_status = _mcp_status
    # The Settings hint line shows the connect command from the first frame,
    # server on or off (a first run has no cfg, so the restore's own refresh
    # never happens there).
    _refresh_hint()
