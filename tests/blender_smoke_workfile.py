# SPDX-License-Identifier: GPL-3.0-or-later
"""Headless smoke test of workfile_hooks inside real Blender against a real `pipe-tray wf` (CPU only).

    PIPE_BLENDER_WORKFILE=1 PIPE_WORKFILE_HEADLESS=1 PIPE_TRAY_BIN=<pipe-tray> \
    PIPE_NEW_WORKFILE=<v001 path from `pipe-tray wf resolve`> \
    blender -b --factory-startup --python tests/blender_smoke_workfile.py

Prints `SMOKE OK` and exits 0, or exits 1 on the first failed check.
"""

import os
import shutil
import sys
import tempfile
import time

import bpy

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import workfile_hooks as wh  # noqa: E402


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        sys.exit(1)


def wait():
    t = wh._S["bg"]
    if t is not None:
        t.join(20)


def main():
    new = os.environ["PIPE_NEW_WORKFILE"]
    work = os.path.dirname(new)
    check(wh.register(), "register armed (PIPE_BLENDER_WORKFILE=1, headless opt-in)")
    check(wh.pending_target() == new and not os.path.exists(new), "startup plan-open targets the new family, 0 writes")

    bpy.ops.mesh.primitive_cube_add()
    v1 = wh.save()
    wait()
    check(v1 == new and os.path.isfile(v1), "Ctrl+S claims and writes v001: " + os.path.basename(v1))

    res = wh.send_to_review()
    v2 = wh.pending_target()
    check(res.get("ok") and v2 and not os.path.exists(v2), "send to review freezes v001, v002 pending with 0 writes")
    check(not os.access(v1, os.W_OK), "frozen v001 is read-only")
    check(wh.save() == v2 and os.path.isfile(v2), "next Ctrl+S claims and writes " + os.path.basename(v2))
    wait()

    before = sorted(os.listdir(work))
    wh.open_path(v1)  # load_post -> plan-open on a frozen version
    check(wh.pending_target() not in ("", v1) and sorted(os.listdir(work)) == before,
          "open frozen v001: retarget to " + os.path.basename(wh.pending_target()) + ", 0 writes")
    v3 = wh.save()
    wait()
    check(os.path.isfile(v3) and v3 not in (v1, v2), "Ctrl+S writes the retarget " + os.path.basename(v3))

    res = wh.save_version()
    wait()
    check(res.get("ok") and bpy.data.filepath == res.get("target") and os.path.isfile(res["target"]),
          "save version writes " + os.path.basename(bpy.data.filepath))
    rows = wh.version_rows()
    check(len(rows) >= 4, "versions lists %d saved versions" % len(rows))

    # Blender's own autosave name for this process, written where Blender writes it.
    stem = os.path.splitext(os.path.basename(bpy.data.filepath))[0]
    fake_auto = os.path.join(tempfile.gettempdir(), "%s_%d_autosave.blend" % (stem, os.getpid()))
    shutil.copyfile(bpy.data.filepath, fake_auto)
    bpy.data.objects[0].location.x += 1.0
    for t in wh.autosave_scan(now=time.time() + 60):
        t.join(20)
    placed = os.path.join(work, "_autosave")
    check(not os.path.exists(fake_auto) and os.path.isdir(placed) and os.listdir(placed),
          "autosave-place moved Blender's autosave to " + str(os.listdir(placed) if os.path.isdir(placed) else None))

    crashes = wh.crash_rows()
    print("     harvest rows:", [os.path.basename(r["path"]) for r in crashes])
    if crashes:
        res = wh.recover(crashes[0]["path"])
        check(res.get("ok") and bpy.data.filepath == res.get("target"), "recover opens " + os.path.basename(bpy.data.filepath))
    wh.unregister()
    print("SMOKE OK")


main()
