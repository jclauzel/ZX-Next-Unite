#!/usr/bin/env python3
"""run_dot_mame.py - run a .sync5 dot build on MAME's Next and take shots.

    python extra/dot-mame/run_dot_mame.py <dot file> <work folder> [options]

Copies the SD image into <work folder>/card.img (never touches the original),
puts the dot in as /dot/sync5 with hdfmonkey, writes a Lua autoboot script
that types the given NextZXOS lines once NextZXOS is up (the app's own
mame_nextzxos_autostart_lua, so the keys are typed exactly as "Start MAME
with file" types them), then takes a snapshot every --every frames from
--shots-from for --shots frames, and starts MAME headless (-video none) with
the RS232 ESP on null_modem -> the app's ESP emulation at --esp-port.

The ESP emulation and the NextSync listener are the app's (start them first,
e.g. the MCP tools esp_emulation_start / nextsync_listener_start). The dot
dials the server saved in c:/sys/config/nextsync.cfg, so the default lines
save 127.0.0.1 first and then start -listen.

Options:
  --image PATH       SD image to copy (default C:\\temp\\nextzxos-2gb-custom.img)
  --line TEXT        a line to type (repeatable; default the two below)
  --shots-from N     first shot, frames after the typing ends (default 100)
  --shots N          how many frames to cover (default 1500)
  --every N          one shot every N frames (default 5)
  --seconds N        MAME's run time limit (-str, default 90)
  --esp-port N       the app's ESP emulation port (default 2222)
  --line-wait N      frames to wait after each typed line (default 250)
  --shots-while-typing  count --shots-from from the first typed key, not
                     the last, so the shots show each line's output
  --keep-image       keep card.img afterwards (default: deleted)

Output: <work>/snap/specnext_ks3/NNNN.png and <work>/mame.log; the Lua
prints "shot N at frame F" for each.
"""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)
from zxnu_config import mame_nextzxos_autostart_lua  # noqa: E402

MAME = os.path.join(REPO, "downloads", "mame", "mame.exe")
ROMS = os.path.join(REPO, "downloads", "mame", "roms")
HDFMONKEY_GLOB = os.path.join(REPO, "downloads")

SHOTS_LUA = r'''
-- run_dot_mame.py: shots once the typing above has finished.
local SH_FROM, SH_LEN, SH_EVERY, SH_EARLY = @@FROM@@, @@LEN@@, @@EVERY@@, @@EARLY@@
local sh = { after = 0, n = 0 }
local function shots()
  local st = _G.zxnu_nexload
  if not (st and (st.finished or (SH_EARLY and st.started))) then return end
  sh.after = sh.after + 1
  local k = sh.after - SH_FROM
  if k >= 0 and k < SH_LEN and k % SH_EVERY == 0 then
    manager.machine.video:snapshot()
    print("shot " .. sh.n .. " at frame " .. sh.after)
    sh.n = sh.n + 1
  end
end
if emu.add_machine_frame_notifier then
  _G.run_dot_sub = emu.add_machine_frame_notifier(shots)
else
  emu.register_frame_done(shots)
end
'''


def find_hdfmonkey():
    for root, _dirs, files in os.walk(HDFMONKEY_GLOB):
        if "hdfmonkey.exe" in files and "windows" in root:
            return os.path.join(root, "hdfmonkey.exe")
    sys.exit("hdfmonkey.exe not found under downloads/")


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dot")
    ap.add_argument("work")
    ap.add_argument("--image", default=r"C:\temp\nextzxos-2gb-custom.img")
    ap.add_argument("--line", action="append")
    ap.add_argument("--shots-from", type=int, default=100)
    ap.add_argument("--shots", type=int, default=1500)
    ap.add_argument("--every", type=int, default=5)
    ap.add_argument("--seconds", type=int, default=90)
    ap.add_argument("--esp-port", type=int, default=2222)
    ap.add_argument("--line-wait", type=int, default=250)
    ap.add_argument("--shots-while-typing", action="store_true")
    ap.add_argument("--keep-image", action="store_true")
    a = ap.parse_args()
    lines = a.line or [".sync5 127.0.0.1", ".sync5 -l"]

    os.makedirs(a.work, exist_ok=True)
    card = os.path.join(a.work, "card.img")
    shutil.copyfile(a.image, card)
    if md5(card) != md5(a.image):
        sys.exit("the image copy differs from the original")
    print("roms/tbblue.zip md5", md5(os.path.join(ROMS, "tbblue.zip")))

    hm = find_hdfmonkey()
    stage = os.path.join(a.work, "put")
    os.makedirs(stage, exist_ok=True)
    shutil.copyfile(a.dot, os.path.join(stage, "sync5"))
    subprocess.run([hm, "rm", card, "/dot/sync5"], check=False)
    subprocess.run([hm, "put", card, os.path.join(stage, "sync5"), "/dot"], check=True)
    print("dot md5", md5(a.dot))

    lua = mame_nextzxos_autostart_lua(lines, "the dot")
    # A dot run takes longer than a .nexload line: keys typed while it is
    # still busy are lost, so wait --line-wait frames after each ENTER.
    old = "MENU_WAIT, LINE_WAIT = 2, 2, 6, 25, 30"
    if old not in lua:
        sys.exit("the app's autostart Lua changed: update run_dot_mame.py")
    lua = lua.replace(old, old[:-2] + str(a.line_wait)) + (
        SHOTS_LUA.replace("@@FROM@@", str(a.shots_from))
                 .replace("@@LEN@@", str(a.shots))
                 .replace("@@EVERY@@", str(a.every))
                 .replace("@@EARLY@@", "true" if a.shots_while_typing else "false"))
    script = os.path.join(a.work, "run.lua")
    with open(script, "w", encoding="utf-8") as f:
        f.write(lua)

    for d in ("cfg", "nvram", "snap"):
        os.makedirs(os.path.join(a.work, d), exist_ok=True)
    argv = [MAME, "specnext_ks3", "-rompath", ROMS, "-hard1", card,
            "-rs232_esp", "null_modem", "-bitb", f"socket.127.0.0.1:{a.esp_port}",
            "-video", "none", "-sound", "none", "-str", str(a.seconds),
            "-cfg_directory", os.path.join(a.work, "cfg"),
            "-nvram_directory", os.path.join(a.work, "nvram"),
            "-snapshot_directory", os.path.join(a.work, "snap"),
            "-skip_gameinfo", "-autoboot_delay", "0", "-autoboot_script", script]
    with open(os.path.join(a.work, "mame.log"), "w", encoding="utf-8") as log:
        rc = subprocess.run(argv, stdout=log, stderr=subprocess.STDOUT).returncode
    print("MAME exit", rc)
    if not a.keep_image:
        os.remove(card)


if __name__ == "__main__":
    main()
