# SPDX-License-Identifier: GPL-3.0-or-later
"""Blender workfile hooks for an external pipeline tray (bridge contract v1, stdlib + `bpy`).

Armed only when `PIPE_BLENDER_WORKFILE=1`. Every decision and every path comes from
`$PIPE_TRAY_BIN wf <verb>` (JSON on stdout): this module relays the facts Blender reports
(the open file, the file a save goes to) and applies the answer. It never builds a path.

Blender cannot rename an open file without writing it (`bpy.data.filepath` is read-only), so a
retarget is held here as a pending plan (0 writes) and applied by `pipe.save`, which takes
Ctrl+S: it claims the planned number first and then saves to the claimed target, or to the
plan's fallback when the claim fails, never to the unclaimed number.

Install: put this file in Blender's `scripts/startup/` folder (or run it with `--python`).
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import bpy

CONTRACT_VERSION = 1
CONTRACT_VERBS = ("plan-open", "claim", "saved", "save-version", "freeze", "autosave-place", "harvest", "versions")
WF_TIMEOUT_S = 20.0
TICK_S = 1.0
AUTOSAVE_SCAN_S = 20.0
AUTOSAVE_SETTLE_S = 2.0

_S = {"session": uuid.uuid4().hex, "plan": None, "status": "Pipe", "bg": None, "installed": False,
      "plans": 0, "fallback_used": False, "last_scan": 0.0, "auto_seen": {}, "errors": [], "keymaps": [], "classes": [], "pick": []}
_LOCK = threading.Lock()


def enabled():
    return os.environ.get("PIPE_BLENDER_WORKFILE") == "1"


# --- tray calls -------------------------------------------------------------------------------

def wf(verb, *args):
    """Run `pipe-tray wf <verb>`; the JSON reply, or {"ok": False, "error"} on any failure."""
    if verb not in CONTRACT_VERBS:
        return {"ok": False, "error": "not a contract verb: " + verb}
    exe = os.environ.get("PIPE_TRAY_BIN", "")
    if not exe:
        return {"ok": False, "error": "PIPE_TRAY_BIN is not set"}
    try:
        p = subprocess.run([exe, "wf", verb, *args], capture_output=True, text=True, timeout=WF_TIMEOUT_S,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": "wf " + verb + ": " + str(exc)}
    try:
        res = json.loads(p.stdout or "null")
    except ValueError:
        res = None
    if not isinstance(res, dict):
        err = (p.stderr or p.stdout or "").strip()[-300:] or "exit code %d" % p.returncode
        return {"ok": False, "error": "wf " + verb + ": " + err}
    if p.returncode != 0:
        res["ok"] = False
        res.setdefault("error", "wf " + verb + ": exit code %d" % p.returncode)
    return res


def _status_from(res):
    """Keep the reply's status; a failure is shown to the artist (never retried silently)."""
    if res.get("ok"):
        _S["status"] = res.get("status") or _S["status"]
    else:
        _S["status"] = "Pipe: " + str(res.get("error"))[:80]
        _notify(str(res.get("error")))
    return res


def _notify(msg):
    print("[pipe] " + msg, file=sys.stderr)
    with _LOCK:
        _S["errors"].append(msg)  # shown by the main-thread tick: popups are not thread-safe


def _bg(verb, *args):
    """Fire-and-forget call after a save: Pipe is never in the save path."""
    t = threading.Thread(target=lambda: _status_from(wf(verb, *args)), daemon=True, name="pipe-wf-" + verb)
    if verb == "saved":
        _S["bg"] = t  # the one a freeze must wait for
    t.start()
    return t


def _join_bg(timeout=25.0):
    t = _S["bg"]
    if t is not None and t.is_alive():
        t.join(timeout)


def _flags():
    return ["--session", _S["session"], "--dcc-build", bpy.app.version_string]


def _same(a, b):
    return bool(a) and bool(b) and os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _current():
    return bpy.data.filepath or ""


def status():
    return _S["status"]


def pending_target():
    return (_S["plan"] or {}).get("target", "")


# --- the open / save loop ---------------------------------------------------------------------

def plan_open(path=None):
    """load_post (and startup with no file): read-only plan, 0 writes. Holds a retarget pending."""
    _S["plans"] += 1
    _S["fallback_used"] = False
    path = _current() if path is None else path
    res = _status_from(wf("plan-open", "--path", path, *_flags()))
    _S["plan"] = res if res.get("ok") and res.get("retarget") and res.get("target") else None
    return res


def _claim(plan):
    """Claim the planned number. Returns where the save must go, or "" when it must not happen."""
    args = ["--target", plan["target"], "--parent", plan.get("parent") or "", *_flags()]
    if plan.get("fallback"):
        args += ["--fallback", plan["fallback"]]
    res = _status_from(wf("claim", *args))
    _S["fallback_used"] = not res.get("ok")
    if res.get("ok"):
        return res.get("target") or plan["target"]  # a lost race comes back as the next free number
    return plan.get("fallback") or ""  # never the unclaimed number


def _save_as(path):
    try:
        bpy.ops.wm.save_as_mainfile(filepath=path)
    except RuntimeError as exc:  # missing folder, locked file: Blender wrote nothing
        _notify("save to " + path + " failed: " + str(exc))
        return ""
    return path


def save():
    """Ctrl+S: a pending retarget is claimed and saved to its target; otherwise Blender's own save."""
    plan = _S["plan"]
    if plan is None:
        if _current():
            bpy.ops.wm.save_mainfile()
            return _current()
        if not bpy.app.background:
            bpy.ops.wm.save_mainfile("INVOKE_DEFAULT")  # untitled outside Pipe: the artist picks the path
        return ""
    _S["plan"] = None
    dest = _claim(plan)
    if not dest:
        _S["plan"] = plan  # nothing written; the next Ctrl+S tries the claim again
        return ""
    if not _save_as(dest):
        _S["plan"] = plan
        return ""
    return dest


def save_version():
    plan = _S["plan"] or {}
    src = plan.get("parent") or _current()
    if not src:
        return {"ok": bool(save()), "path": _current()}  # first save of a new family
    res = _status_from(wf("save-version", "--path", src, *_flags()))
    if res.get("ok") and res.get("target"):
        _S["plan"], _S["fallback_used"] = None, False
        if not _save_as(res["target"]):
            _S["plan"] = plan or None
            return {"ok": False, "error": "save version did not write " + res["target"]}
    return res


def send_to_review(reason="review"):
    """Save, freeze the saved version, then hold the next number pending (0 writes)."""
    if _S["plan"] is not None or bpy.data.is_dirty or not _current():
        save()
    if not _current() or _S["plan"] is not None or _S["fallback_used"]:
        res = {"ok": False, "error": "send to review needs a saved, claimed version"}
        return _status_from(res)
    _join_bg()  # the async `saved` must not rewrite the sidecar after the freeze
    res = _status_from(wf("freeze", "--path", _current(), "--reason", reason, *_flags()))
    if res.get("ok") and res.get("target"):
        _S["plan"] = {"target": res["target"], "parent": res.get("path") or _current(), "fallback": res.get("fallback")}
    return res


def version_rows():
    res = wf("versions", "--path", _current()) if _current() else {"ok": False, "error": "the scene is not saved"}
    _status_from(res)
    return [r for r in res.get("versions") or [] if r.get("exists") and r.get("path")]


def crash_rows():
    args = ["--scene", _current()] if _current() else []
    res = _status_from(wf("harvest", *args))
    return [r for r in res.get("crashes") or [] if r.get("path")]


def recover(crash):
    res = _status_from(wf("harvest", "--recover", crash, *_flags()))
    if res.get("ok") and res.get("target"):
        open_path(res["target"])
    return res


def open_path(path):
    if bpy.app.background:
        bpy.ops.wm.open_mainfile(filepath=path)
        return
    try:  # asks to save unsaved changes first, like File > Open
        bpy.ops.wm.open_mainfile("INVOKE_DEFAULT", filepath=path, display_file_selector=False)
    except TypeError:
        bpy.ops.wm.open_mainfile(filepath=path)


# --- handlers ---------------------------------------------------------------------------------

@bpy.app.handlers.persistent
def on_load_post(*_):
    plan_open()


@bpy.app.handlers.persistent
def on_save_pre(filepath="", *_):
    plan = _S["plan"]
    dest = filepath or _current()
    _S["pre_save"] = _current()  # the file the session had before this save
    if plan is None or not dest:
        return
    if _same(dest, plan["target"]):
        _S["plan"] = None  # a save that reaches the target without pipe.save still claims it
        got = _claim(plan)
        if not _same(got, dest):
            _notify("this save writes " + dest + " but Pipe answered " + (got or "no target") + "; use Pipe > Save")
    elif _same(dest, _current()):
        _notify("saving over the opened version; Pipe > Save (Ctrl+S) writes " + plan["target"])


@bpy.app.handlers.persistent
def on_save_post(filepath="", *_):
    path = filepath or _current()
    if not path or not _same(path, _current()):
        return  # Save Copy: the session stays on its file, nothing to record
    plan = _S["plan"]
    if plan is not None and not _same(path, plan["target"]) and not _same(path, _S.get("pre_save")):
        _S["plan"] = None  # Save As elsewhere: the artist chose the path, drop the planned version
    _bg("saved", "--path", path, *_flags())


def _own_autosaves():
    """Blender's own autosave files of this process (`<stem>_<pid>_autosave.blend`, `<pid>_autosave.blend`)."""
    pid = str(os.getpid())
    dirs = []
    try:
        dirs.append(bpy.context.preferences.filepaths.temporary_directory)
    except AttributeError:
        pass
    dirs.append(tempfile.gettempdir())
    seen = set()
    for d in dirs:
        if not d or os.path.normcase(os.path.normpath(d)) in seen or not os.path.isdir(d):
            continue
        seen.add(os.path.normcase(os.path.normpath(d)))
        try:
            for e in os.scandir(d):
                n = e.name.lower()
                if e.is_file() and (n == pid + "_autosave.blend" or n.endswith("_" + pid + "_autosave.blend")):
                    yield e.path, e.stat().st_mtime
        except OSError:
            continue  # a file moved or locked mid-scan: the next scan sees it


def autosave_scan(now=None):
    """After Blender writes its own autosave: hand it to the tray, which moves and prunes it."""
    now = time.time() if now is None else now
    placed = []
    for src, mtime in _own_autosaves():
        if _S["auto_seen"].get(src) == mtime or now - mtime < AUTOSAVE_SETTLE_S:
            continue
        _S["auto_seen"][src] = mtime
        placed.append(_bg("autosave-place", "--scene", _current(), "--src", src))
    return placed


def _tick():
    if not _S["installed"]:
        return None
    if _S["plans"] == 0:
        plan_open()  # startup with no file and no load_post yet
    now = time.time()
    if now - _S["last_scan"] >= AUTOSAVE_SCAN_S:
        _S["last_scan"] = now
        try:
            autosave_scan(now)
        except Exception as exc:  # an exception would unregister this timer for good
            _notify("autosave scan: " + str(exc))
    with _LOCK:
        errors, _S["errors"] = _S["errors"], []
    if errors and not bpy.app.background:
        _popup("Pipe", [e[:200] for e in errors[-3:]], "ERROR")
    return TICK_S


# --- UI ---------------------------------------------------------------------------------------

def _popup(title, lines, icon="INFO"):
    def draw(menu, _ctx):
        for line in lines:
            menu.layout.label(text=line)
    try:
        bpy.context.window_manager.popup_menu(draw, title=title, icon=icon)
    except (AttributeError, RuntimeError):
        pass


def _pick(title, op, rows, label):
    """A popup list of rows; each entry runs `op` with the row's path (taken from a wf reply)."""
    if not rows:
        _popup(title, ["Nothing to show"])
        return

    def draw(menu, _ctx):
        for r in rows:
            menu.layout.operator(op, text=label(r)).path = r["path"]
    bpy.context.window_manager.popup_menu(draw, title=title)


def _report(op, res):
    if isinstance(res, dict) and not res.get("ok", True):
        op.report({"ERROR"}, str(res.get("error")))
    return {"FINISHED"}


def _make_classes():
    T = bpy.types

    class PIPE_OT_save(T.Operator):
        bl_idname, bl_label, bl_description = "pipe.save", "Save", "Save; a pending Pipe version is claimed first"

        def execute(self, _ctx):
            save()
            return {"FINISHED"}

    class PIPE_OT_save_version(T.Operator):
        bl_idname, bl_label = "pipe.save_version", "Save Version"

        def execute(self, _ctx):
            return _report(self, save_version())

    class PIPE_OT_send_to_review(T.Operator):
        bl_idname, bl_label = "pipe.send_to_review", "Send to Review"

        def execute(self, _ctx):
            return _report(self, send_to_review())

    class PIPE_OT_open_version(T.Operator):
        bl_idname, bl_label = "pipe.open_version", "Open Version..."

        def execute(self, _ctx):
            _pick("Open version", "pipe.open_path", version_rows(),
                  lambda r: os.path.basename(r["path"]) + ("  " + r["note"] if r.get("note") else ""))
            return {"FINISHED"}

    class PIPE_OT_recover(T.Operator):
        bl_idname, bl_label = "pipe.recover", "Recover..."

        def execute(self, _ctx):
            _pick("Recover", "pipe.recover_path", crash_rows(),
                  lambda r: os.path.basename(r["path"]) + "  -> " + os.path.basename(r.get("matched") or "?"))
            return {"FINISHED"}

    class PIPE_OT_open_path(T.Operator):
        bl_idname, bl_label, bl_options = "pipe.open_path", "Open", {"INTERNAL"}
        path: bpy.props.StringProperty(options={"HIDDEN", "SKIP_SAVE"})

        def execute(self, _ctx):
            open_path(self.path)
            return {"FINISHED"}

    class PIPE_OT_recover_path(T.Operator):
        bl_idname, bl_label, bl_options = "pipe.recover_path", "Recover", {"INTERNAL"}
        path: bpy.props.StringProperty(options={"HIDDEN", "SKIP_SAVE"})

        def execute(self, _ctx):
            return _report(self, recover(self.path))

    class TOPBAR_MT_pipe(T.Menu):
        bl_idname, bl_label = "TOPBAR_MT_pipe", "Pipe"

        def draw(self, _ctx):
            lay = self.layout
            lay.label(text=status())
            if pending_target():
                lay.label(text="Next save: " + os.path.basename(pending_target()))
            lay.separator()
            lay.operator("pipe.save", icon="FILE_TICK")
            lay.operator("pipe.save_version")
            lay.operator("pipe.open_version")
            lay.operator("pipe.recover")
            lay.separator()
            lay.operator("pipe.send_to_review")

    return [PIPE_OT_save, PIPE_OT_save_version, PIPE_OT_send_to_review, PIPE_OT_open_version, PIPE_OT_recover,
            PIPE_OT_open_path, PIPE_OT_recover_path, TOPBAR_MT_pipe]


def _draw_topbar(menu, _ctx):
    menu.layout.menu("TOPBAR_MT_pipe")


def _draw_file_hint(menu, _ctx):
    if pending_target():
        menu.layout.operator("pipe.save", text="Save as " + os.path.basename(pending_target()), icon="FILE_TICK")
        menu.layout.separator()


HANDLERS = (("load_post", on_load_post), ("save_pre", on_save_pre), ("save_post", on_save_post))


def _drop_handlers():
    for name, fn in HANDLERS:
        lst = getattr(bpy.app.handlers, name)
        for h in list(lst):
            if getattr(h, "__name__", "") == fn.__name__ and getattr(h, "__module__", "") == fn.__module__:
                lst.remove(h)


def register():
    """Arm the hooks when Pipe launched Blender. Idempotent; False when not armed."""
    if _S["installed"] or not enabled():
        return False
    if bpy.app.background and os.environ.get("PIPE_WORKFILE_HEADLESS") != "1":
        return False  # farm and batch `blender -b` runs never touch versions
    _S["classes"] = _make_classes()
    for cls in _S["classes"]:
        bpy.utils.register_class(cls)
    _drop_handlers()
    for name, fn in HANDLERS:
        getattr(bpy.app.handlers, name).append(fn)
    bpy.types.TOPBAR_MT_editor_menus.append(_draw_topbar)
    bpy.types.TOPBAR_MT_file.prepend(_draw_file_hint)
    kc = bpy.context.window_manager.keyconfigs.addon if not bpy.app.background else None
    if kc is not None:
        km = kc.keymaps.new(name="Window", space_type="EMPTY")
        mods = [{"ctrl": True}] + ([{"oskey": True}] if sys.platform == "darwin" else [])  # macOS binds both
        for m in mods:  # addon keymap items win over Blender's own Ctrl+S / Cmd+S
            _S["keymaps"].append((km, km.keymap_items.new("pipe.save", "S", "PRESS", **m)))
    _S["installed"] = True
    try:
        path = bpy.data.filepath  # restricted while startup scripts register: load_post follows
    except AttributeError:
        path = None
    if path is not None:
        plan_open(path)
    if not bpy.app.background:
        bpy.app.timers.register(_tick, first_interval=TICK_S, persistent=True)
    return True


def unregister():
    if not _S["installed"]:
        return
    _S["installed"] = False
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    for km, kmi in _S["keymaps"]:
        try:
            km.keymap_items.remove(kmi)
        except (RuntimeError, ReferenceError, ValueError):
            pass  # the artist already removed or reset it
    _S["keymaps"] = []
    for menu, fn in ((bpy.types.TOPBAR_MT_file, _draw_file_hint), (bpy.types.TOPBAR_MT_editor_menus, _draw_topbar)):
        try:
            menu.remove(fn)
        except (RuntimeError, ValueError):
            pass
    _drop_handlers()
    for cls in reversed(_S["classes"]):
        bpy.utils.unregister_class(cls)
    _S["classes"], _S["plan"], _S["plans"] = [], None, 0


if __name__ == "__main__":
    register()
