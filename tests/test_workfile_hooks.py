# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for workfile_hooks (bridge contract v1) with a fake `bpy` and a fake `pipe-tray wf`."""

import ast
import importlib
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parent.parent
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

SRC = BRIDGE_DIR / "workfile_hooks.py"


# ---------------------------------------------------------------------------
# Fake bpy: records every write Blender would make
# ---------------------------------------------------------------------------

class _Hooks(list):
    def remove(self, fn):  # Blender's handler lists behave like lists
        super().remove(fn)


class _Ops:
    def __init__(self, data):
        self.data, self.writes, self.opened, self.invoked = data, [], [], []

    def save_as_mainfile(self, *a, filepath="", copy=False):
        if filepath in getattr(self, "fail", ()):
            raise RuntimeError("Cannot open file " + filepath + "@ for writing")
        self._fire("save_pre", filepath)
        self.writes.append(filepath)
        if not copy:
            self.data.filepath, self.data.is_dirty = filepath, False
        self._fire("save_post", filepath)
        return {"FINISHED"}

    def save_mainfile(self, *a, **kw):
        if a and a[0] == "INVOKE_DEFAULT":
            self.invoked.append("save_mainfile")
            return {"RUNNING_MODAL"}
        return self.save_as_mainfile(filepath=self.data.filepath)

    def open_mainfile(self, *a, filepath="", **kw):
        self.opened.append(filepath)
        self.data.filepath, self.data.is_dirty = filepath, False
        self._fire("load_post", filepath)
        return {"FINISHED"}

    def _fire(self, name, path):
        for fn in list(getattr(self.bpy.app.handlers, name)):
            fn(path, None)


class _MenuType:
    def __init__(self):
        self.appended, self.prepended = [], []

    def append(self, fn):
        self.appended.append(fn)

    def prepend(self, fn):
        self.prepended.append(fn)

    def remove(self, fn):
        for lst in (self.appended, self.prepended):
            if fn in lst:
                lst.remove(fn)


class _KeyItems(list):
    def new(self, idname, key, value, **mods):
        kmi = types.SimpleNamespace(idname=idname, type=key, value=value, **mods)
        self.append(kmi)
        return kmi


class _KeyMaps(list):
    def new(self, name, space_type="EMPTY"):
        km = types.SimpleNamespace(name=name, keymap_items=_KeyItems())
        self.append(km)
        return km


class _Timers:
    def __init__(self):
        self.fns = []

    def register(self, fn, first_interval=0.0, persistent=False):
        self.fns.append(fn)

    def is_registered(self, fn):
        return fn in self.fns

    def unregister(self, fn):
        self.fns.remove(fn)


def make_bpy(background=False, filepath=""):
    bpy = types.ModuleType("bpy")
    handlers = types.SimpleNamespace(load_post=_Hooks(), save_pre=_Hooks(), save_post=_Hooks(), persistent=lambda f: f)
    bpy.app = types.SimpleNamespace(version_string="5.2.3 LTS", background=background, handlers=handlers, timers=_Timers())
    bpy.data = types.SimpleNamespace(filepath=filepath, is_dirty=False)
    bpy.ops = types.SimpleNamespace(wm=_Ops(bpy.data))
    bpy.ops.wm.bpy = bpy
    bpy.types = types.SimpleNamespace(Operator=object, Menu=object, TOPBAR_MT_editor_menus=_MenuType(), TOPBAR_MT_file=_MenuType())
    bpy.props = types.SimpleNamespace(StringProperty=lambda **kw: ("StringProperty", kw))
    bpy.registered = []
    bpy.utils = types.SimpleNamespace(register_class=bpy.registered.append, unregister_class=bpy.registered.remove)
    keyconfigs = types.SimpleNamespace(addon=types.SimpleNamespace(keymaps=_KeyMaps()))
    bpy.popups = []
    wm = types.SimpleNamespace(keyconfigs=keyconfigs, popup_menu=lambda draw, title="", icon="": bpy.popups.append(title))
    prefs = types.SimpleNamespace(filepaths=types.SimpleNamespace(temporary_directory=""))
    bpy.context = types.SimpleNamespace(window_manager=wm, preferences=prefs)
    return bpy


# ---------------------------------------------------------------------------
# Fake pipe-tray: canned JSON per verb, records argv
# ---------------------------------------------------------------------------

class FakeTray:
    def __init__(self, replies=None):
        self.calls, self.replies = [], dict(replies or {})

    def __call__(self, argv, **kw):
        assert argv[0] == "C:/pipe/pipe-tray.exe" and argv[1] == "wf", argv
        verb, args = argv[2], argv[3:]
        self.calls.append((verb, args))
        rep = self.replies.get(verb, {"ok": True})
        if callable(rep):
            rep = rep(args)
        code = 0 if rep.get("ok", True) else 1
        return subprocess.CompletedProcess(argv, code, stdout=json.dumps(rep), stderr="")

    def verbs(self):
        return [v for v, _ in self.calls]

    def args(self, verb):
        return [a for v, a in self.calls if v == verb]


def flag(args, name):
    return args[args.index(name) + 1]


V1, V2, V3 = "P:/proj/02_work/sh010/sh010_v001.blend", "P:/proj/02_work/sh010/sh010_v002.blend", "P:/proj/02_work/sh010/sh010_v003.blend"
Q = "P:/proj/02_work/sh010/_quarantine/sh010_v002_maex.blend"
RETARGET = {"ok": True, "retarget": True, "target": V3, "parent": V1, "fallback": Q, "status": "v001 is frozen: saving goes to v003"}


class WorkfileHooksTest(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"PIPE_BLENDER_WORKFILE": "1", "PIPE_TRAY_BIN": "C:/pipe/pipe-tray.exe"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.tray = FakeTray()
        run = mock.patch("subprocess.run", side_effect=lambda *a, **kw: self.tray(*a, **kw))
        run.start()
        self.addCleanup(run.stop)

    def load(self, background=False, filepath="", register=True):
        self.bpy = make_bpy(background=background, filepath=filepath)
        sys.modules["bpy"] = self.bpy
        self.addCleanup(sys.modules.pop, "bpy", None)
        sys.modules.pop("workfile_hooks", None)
        self.wh = importlib.import_module("workfile_hooks")
        if register:
            self.assertTrue(self.wh.register())
            self.addCleanup(self.wh.unregister)
        return self.wh

    def wait_bg(self):
        t = self.wh._S["bg"]
        if t is not None:
            t.join(5)

    # --- arming -----------------------------------------------------------------------------

    def test_not_armed_without_env_or_in_plain_background(self):
        with mock.patch.dict(os.environ, {"PIPE_BLENDER_WORKFILE": ""}):
            wh = self.load(register=False)
            self.assertFalse(wh.register())
        self.assertEqual(len(self.bpy.app.handlers.load_post), 0)
        wh = self.load(background=True, register=False)
        self.assertFalse(wh.register())  # farm `blender -b` never touches versions
        self.assertEqual(self.tray.calls, [])

    def test_register_installs_handlers_menu_keymap_once(self):
        wh = self.load()
        self.assertFalse(wh.register())  # idempotent
        for name in ("load_post", "save_pre", "save_post"):
            self.assertEqual(len(getattr(self.bpy.app.handlers, name)), 1, name)
        self.assertEqual(self.bpy.types.TOPBAR_MT_editor_menus.appended, [wh._draw_topbar])
        km = self.bpy.context.window_manager.keyconfigs.addon.keymaps[0]
        self.assertEqual((km.name, km.keymap_items[0].idname, km.keymap_items[0].type), ("Window", "pipe.save", "S"))
        ids = {getattr(c, "bl_idname", "") for c in self.bpy.registered}
        self.assertTrue({"pipe.save", "pipe.save_version", "pipe.open_version", "pipe.recover", "pipe.send_to_review",
                         "TOPBAR_MT_pipe"} <= ids)
        self.assertEqual(self.bpy.app.timers.fns, [wh._tick])
        # startup with no file: plan-open --path '' right away (data is readable here)
        self.assertEqual(self.tray.args("plan-open")[0][:2], ["--path", ""])
        wh.unregister()
        self.assertEqual(len(self.bpy.app.handlers.save_post), 0)
        self.assertEqual(self.bpy.registered, [])
        self.assertEqual(km.keymap_items, [])

    def test_reregister_after_reload_does_not_double_handlers(self):
        self.load()
        old = self.wh
        sys.modules.pop("workfile_hooks")
        new = importlib.import_module("workfile_hooks")
        old._S["installed"] = False
        self.assertTrue(new.register())
        self.addCleanup(new.unregister)
        self.assertEqual(len(self.bpy.app.handlers.load_post), 1)

    # --- open / retarget / claim ------------------------------------------------------------

    def test_load_post_retarget_is_zero_writes_and_ctrl_s_claims_then_saves_target(self):
        self.tray.replies.update({"plan-open": RETARGET, "claim": {"ok": True, "target": V3, "status": "claimed v003"}})
        self.load()
        self.bpy.ops.wm.open_mainfile(filepath=V1)
        args = self.tray.args("plan-open")[-1]
        self.assertEqual(flag(args, "--path"), V1)
        self.assertEqual(flag(args, "--session"), self.wh._S["session"])
        self.assertEqual(self.bpy.ops.wm.writes, [])  # peek: 0 writes
        self.assertEqual(self.wh.pending_target(), V3)

        self.wh.save()
        claim = self.tray.args("claim")[0]
        self.assertEqual((flag(claim, "--target"), flag(claim, "--parent"), flag(claim, "--fallback")), (V3, V1, Q))
        self.assertEqual(flag(claim, "--session"), self.wh._S["session"])
        self.assertEqual(self.bpy.ops.wm.writes, [V3])
        self.wait_bg()
        saved = self.tray.args("saved")[0]
        self.assertEqual((flag(saved, "--path"), flag(saved, "--dcc-build")), (V3, "5.2.3 LTS"))
        self.assertEqual(self.tray.verbs().count("claim"), 1)  # save_pre does not claim twice
        self.assertEqual(self.wh.pending_target(), "")

        self.wh.save()  # the next Ctrl+S is Blender's own save in place
        self.assertEqual(self.bpy.ops.wm.writes, [V3, V3])
        self.assertEqual(self.tray.verbs().count("claim"), 1)

    def test_failed_claim_saves_to_fallback_never_to_unclaimed_number(self):
        self.tray.replies.update({"plan-open": RETARGET, "claim": {"ok": False, "error": "v003 claimed by tom@ws2"}})
        self.load(filepath=V1)
        self.wh.save()
        self.assertEqual(self.bpy.ops.wm.writes, [Q])
        self.assertNotIn(V3, self.bpy.ops.wm.writes)
        self.assertIn("claimed by tom", self.wh.status())
        self.wh._tick()
        self.assertEqual(self.bpy.popups, ["Pipe"])  # shown to the artist
        self.assertEqual(self.tray.verbs().count("claim"), 1)  # never retried silently

    def test_failed_claim_without_fallback_writes_nothing_and_keeps_plan(self):
        plan = dict(RETARGET, fallback="")
        self.tray.replies.update({"plan-open": plan, "claim": {"ok": False, "error": "ledger locked"}})
        self.load(filepath=V1)
        self.wh.save()
        self.assertEqual(self.bpy.ops.wm.writes, [])
        self.assertEqual(self.wh.pending_target(), V3)

    def test_claim_race_redirects_to_reply_target(self):
        V4 = V3.replace("v003", "v004")
        self.tray.replies.update({"plan-open": RETARGET, "claim": {"ok": True, "target": V4}})
        self.load(filepath=V1)
        self.wh.save()
        self.assertEqual(self.bpy.ops.wm.writes, [V4])

    def test_save_as_elsewhere_drops_plan_without_claim(self):
        self.tray.replies.update({"plan-open": RETARGET})
        self.load(filepath=V1)
        self.bpy.ops.wm.save_as_mainfile(filepath="D:/elsewhere/mine.blend")
        self.assertNotIn("claim", self.tray.verbs())
        self.assertEqual(self.wh.pending_target(), "")

    def test_save_as_typed_to_target_still_claims_in_save_pre(self):
        self.tray.replies.update({"plan-open": RETARGET, "claim": {"ok": True, "target": V3}})
        self.load(filepath=V1)
        self.bpy.ops.wm.save_as_mainfile(filepath=V3)
        self.assertEqual(flag(self.tray.args("claim")[0], "--target"), V3)
        self.assertEqual(self.wh.pending_target(), "")

    def test_file_save_over_opened_version_warns_and_keeps_plan(self):
        self.tray.replies.update({"plan-open": RETARGET})
        self.load(filepath=V1)
        self.bpy.ops.wm.save_mainfile()  # Blender's File > Save, bypassing pipe.save
        self.assertNotIn("claim", self.tray.verbs())
        self.assertEqual(self.wh.pending_target(), V3)
        self.assertTrue(any("opened version" in e for e in self.wh._S["errors"]))

    def test_new_family_startup_saves_first_version_to_planned_target(self):
        self.tray.replies.update({"plan-open": {"ok": True, "retarget": True, "target": V1, "status": "new"},
                                  "claim": {"ok": True, "target": V1}})
        self.load()
        self.assertEqual(self.bpy.ops.wm.writes, [])
        self.wh.save()
        self.assertEqual(self.bpy.ops.wm.writes, [V1])

    def test_untitled_without_plan_opens_blenders_own_save_dialog(self):
        self.tray.replies.update({"plan-open": {"ok": True, "retarget": False, "status": "not in a project"}})
        self.load()
        self.assertEqual(self.wh.save(), "")
        self.assertEqual(self.bpy.ops.wm.invoked, ["save_mainfile"])
        self.assertEqual(self.bpy.ops.wm.writes, [])

    def test_startup_tick_plans_once_when_no_load_post_came(self):
        self.load(register=False)
        self.bpy.data = types.SimpleNamespace()  # restricted data while startup scripts register
        self.assertTrue(self.wh.register())
        self.addCleanup(self.wh.unregister)
        self.assertEqual(self.tray.calls, [])
        self.bpy.data = types.SimpleNamespace(filepath="", is_dirty=False)
        self.wh._tick()
        self.wh._tick()
        self.assertEqual(self.tray.verbs().count("plan-open"), 1)

    def test_save_copy_keeps_plan_and_records_nothing(self):
        self.tray.replies.update({"plan-open": RETARGET})
        self.load(filepath=V1)
        self.bpy.ops.wm.save_as_mainfile(filepath="D:/elsewhere/copy.blend", copy=True)
        self.assertEqual(self.wh.pending_target(), V3)
        self.assertNotIn("saved", self.tray.verbs())

    def test_failed_write_keeps_plan_and_reports(self):
        self.tray.replies.update({"plan-open": RETARGET, "claim": {"ok": True, "target": V3}})
        self.load(filepath=V1)
        self.bpy.ops.wm.fail = {V3}
        self.assertEqual(self.wh.save(), "")
        self.assertEqual(self.wh.pending_target(), V3)
        self.assertTrue(any("failed" in e for e in self.wh._S["errors"]))

    def test_save_version_after_quarantine_allows_review(self):
        self.tray.replies.update({"plan-open": RETARGET, "claim": {"ok": False, "error": "taken"},
                                  "save-version": {"ok": True, "target": V2}, "freeze": {"ok": True, "target": V3}})
        self.load(filepath=V1)
        self.wh.save()
        self.assertTrue(self.wh._S["fallback_used"])
        self.wh.save_version()
        self.assertTrue(self.wh.send_to_review()["ok"])

    def test_autosave_thread_does_not_hide_saved_thread_from_freeze(self):
        self.tray.replies.update({"plan-open": {"ok": True}})
        self.load(filepath=V1)
        self.wh.on_save_post(V1)
        saved = self.wh._S["bg"]
        self.wh._bg("autosave-place", "--scene", V1, "--src", "x")
        self.assertIs(self.wh._S["bg"], saved)

    def test_unregister_survives_keymap_removed_by_artist(self):
        wh = self.load()
        km = self.bpy.context.window_manager.keyconfigs.addon.keymaps[0]
        km.keymap_items.remove = mock.Mock(side_effect=RuntimeError("removed"))
        wh.unregister()
        self.assertEqual(self.bpy.registered, [])
        self.assertEqual(len(self.bpy.app.handlers.load_post), 0)

    # --- menu verbs -------------------------------------------------------------------------

    def test_save_version_saves_to_reply_target(self):
        self.tray.replies.update({"plan-open": {"ok": True, "retarget": False},
                                  "save-version": {"ok": True, "target": V2, "status": "v002"}})
        self.load(filepath=V1)
        self.wh.save_version()
        self.assertEqual(flag(self.tray.args("save-version")[0], "--path"), V1)
        self.assertEqual(self.bpy.ops.wm.writes, [V2])

    def test_save_version_with_pending_retarget_versions_up_from_parent(self):
        V4 = V3.replace("v003", "v004")
        self.tray.replies.update({"plan-open": RETARGET, "save-version": {"ok": True, "target": V4}})
        self.load(filepath=V1)
        self.wh.save_version()
        self.assertEqual(flag(self.tray.args("save-version")[0], "--path"), V1)
        self.assertEqual(self.bpy.ops.wm.writes, [V4])
        self.assertEqual(self.wh.pending_target(), "")

    def test_send_to_review_saves_freezes_and_holds_next_number_with_zero_writes(self):
        self.tray.replies.update({"plan-open": {"ok": True, "retarget": False},
                                  "freeze": {"ok": True, "path": V1, "target": V2, "fallback": Q, "status": "frozen"}})
        self.load(filepath=V1)
        self.bpy.data.is_dirty = True
        res = self.wh.send_to_review()
        self.assertTrue(res["ok"])
        self.assertEqual(self.bpy.ops.wm.writes, [V1])  # the save before the freeze, nothing after
        fr = self.tray.args("freeze")[0]
        self.assertEqual((flag(fr, "--path"), flag(fr, "--reason")), (V1, "review"))
        verbs = self.tray.verbs()
        self.assertLess(verbs.index("saved"), verbs.index("freeze"))  # async `saved` joined first
        self.assertEqual(self.wh._S["plan"], {"target": V2, "parent": V1, "fallback": Q})
        self.tray.replies["claim"] = {"ok": True, "target": V2}
        self.wh.save()
        self.assertEqual(self.bpy.ops.wm.writes, [V1, V2])

    def test_send_to_review_refuses_after_quarantine_save(self):
        self.tray.replies.update({"plan-open": RETARGET, "claim": {"ok": False, "error": "taken"}})
        self.load(filepath=V1)
        res = self.wh.send_to_review()
        self.assertFalse(res["ok"])
        self.assertNotIn("freeze", self.tray.verbs())

    def test_open_version_lists_existing_versions_and_opens_reply_path(self):
        rows = [{"path": V1, "version": 1, "exists": True}, {"path": V2, "version": 2, "exists": False}]
        self.tray.replies.update({"plan-open": {"ok": True}, "versions": {"ok": True, "versions": rows, "next": 3}})
        self.load(filepath=V1)
        got = self.wh.version_rows()
        self.assertEqual([r["path"] for r in got], [V1])
        self.assertEqual(flag(self.tray.args("versions")[0], "--path"), V1)
        self.wh.open_path(got[0]["path"])
        self.assertEqual(self.bpy.ops.wm.opened, [V1])

    def test_recover_lists_then_recovers_and_opens_target(self):
        crash = "P:/proj/02_work/sh010/_autosave/sh010_v001_auto_20261215T101010.blend"
        self.tray.replies.update({"plan-open": {"ok": True},
                                  "harvest": lambda a: {"ok": True, "target": V2} if "--recover" in a else
                                  {"ok": True, "crashes": [{"path": crash, "matched": V1, "kind": "autosave"}]}})
        self.load(filepath=V1)
        rows = self.wh.crash_rows()
        self.assertEqual(self.tray.args("harvest")[0], ["--scene", V1])
        self.wh.recover(rows[0]["path"])
        self.assertEqual(flag(self.tray.args("harvest")[1], "--recover"), crash)
        self.assertEqual(self.bpy.ops.wm.opened, [V2])

    # --- autosave ---------------------------------------------------------------------------

    def test_autosave_scan_places_only_this_process_settled_autosaves(self):
        self.tray.replies.update({"plan-open": {"ok": True}, "autosave-place": {"ok": True, "path": "x"}})
        self.load(filepath=V1)
        pid = os.getpid()
        with tempfile.TemporaryDirectory() as tmp:
            mine = Path(tmp, "sh010_v001_%d_autosave.blend" % pid)
            untitled = Path(tmp, "%d_autosave.blend" % pid)
            other = Path(tmp, "sh010_v001_%d_autosave.blend" % (pid + 1))
            for p in (mine, untitled, other):
                p.write_bytes(b"BLENDER")
            self.bpy.context.preferences.filepaths.temporary_directory = tmp
            for t in self.wh.autosave_scan(now=time.time() + 60):
                t.join(5)
            srcs = sorted(flag(a, "--src") for a in self.tray.args("autosave-place"))
            self.assertEqual(srcs, sorted([str(mine), str(untitled)]))
            self.assertTrue(all(flag(a, "--scene") == V1 for a in self.tray.args("autosave-place")))
            self.assertEqual(self.wh.autosave_scan(now=time.time() + 60), [])  # same mtime: placed once
            self.assertEqual(self.wh.autosave_scan(now=os.path.getmtime(mine)), [])  # still being written

    # --- tray errors ------------------------------------------------------------------------

    def test_wf_failures_are_reported_never_retried(self):
        wh = self.load(register=False)
        self.tray.replies["versions"] = {"ok": False, "error": "no such family"}
        self.assertEqual(wh.wf("versions", "--path", V1), {"ok": False, "error": "no such family"})
        self.assertEqual(len(self.tray.calls), 1)
        self.assertFalse(wh.wf("rm", "-rf")["ok"])  # only contract verbs
        with mock.patch.dict(os.environ, {"PIPE_TRAY_BIN": ""}):
            self.assertIn("PIPE_TRAY_BIN", wh.wf("plan-open", "--path", "")["error"])
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 2, stdout="panic", stderr="boom")):
            self.assertEqual(wh.wf("saved", "--path", V1), {"ok": False, "error": "wf saved: boom"})
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("pipe-tray", 20)):
            self.assertFalse(wh.wf("saved", "--path", V1)["ok"])
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("missing")):
            self.assertFalse(wh.wf("saved", "--path", V1)["ok"])


class ContractGuardTest(unittest.TestCase):
    """Static guards: zero path building, only contract verbs, only env keys of the contract."""

    tree = ast.parse(SRC.read_text(encoding="utf-8"))

    def test_zero_path_building(self):
        banned_attrs = {"join", "splitext", "with_suffix", "with_name", "makedirs", "mkdir", "abspath", "expanduser",
                        "dirname", "relpath", "joinpath", "replace", "format"}
        docs = {id(n.value) for n in ast.walk(self.tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Attribute) and not (node.attr == "join" and isinstance(node.value, ast.Name)):
                self.assertNotIn(node.attr, banned_attrs, "line %d" % node.lineno)  # Thread.join(t) is fine
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
                self.assertNotIn("pathlib", names)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
                self.assertNotRegex(node.value, r"[\\/]", "literal path piece at line %d" % node.lineno)

    def test_every_save_and_open_path_is_a_plain_value(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in {"save_as_mainfile", "open_mainfile"}:
                for kw in node.keywords:
                    if kw.arg == "filepath":
                        self.assertIsInstance(kw.value, ast.Name, "line %d builds a filepath" % node.lineno)

    def test_only_contract_verbs_and_env(self):
        consts = {n.value for n in ast.walk(self.tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        verbs = ("plan-open", "claim", "saved", "save-version", "freeze", "autosave-place", "harvest", "versions")
        mod_verbs = next(n.value for n in ast.walk(self.tree) if isinstance(n, ast.Assign)
                         and getattr(n.targets[0], "id", "") == "CONTRACT_VERBS")
        self.assertEqual(tuple(e.value for e in mod_verbs.elts), verbs)
        env = {n.args[0].value for n in ast.walk(self.tree) if isinstance(n, ast.Call)
               and getattr(n.func, "attr", "") == "get" and getattr(getattr(n.func, "value", None), "attr", "") == "environ"}
        self.assertEqual(env, {"PIPE_BLENDER_WORKFILE", "PIPE_TRAY_BIN", "PIPE_WORKFILE_HEADLESS"})
        for handler in ("load_post", "save_pre", "save_post"):
            self.assertIn(handler, consts)


if __name__ == "__main__":
    unittest.main()
