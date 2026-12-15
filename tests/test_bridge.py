# SPDX-License-Identifier: GPL-3.0-or-later
"""Standalone unit & isolation tests for open-blender-scene-bridge (stdlib only)."""

from __future__ import annotations

import ast
import http.client
import json
import os
import socketserver
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Iterator, List
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parent.parent
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import bpy_compat  # noqa: E402
from bridge_server import BlenderSceneBridgeServer, OWNER_DEFAULT_PORT  # noqa: E402
from scene_handlers import BRIDGE_VERBS, dispatch_verb  # noqa: E402

LOCAL_MODULES = frozenset({"bpy_compat", "scene_handlers", "bridge_server", "workfile_hooks"})
ALLOWED_EXTERNAL = frozenset({"bpy", "mathutils"})
STDLIB_NAMES = set(getattr(sys, "stdlib_module_names", ())) | LOCAL_MODULES | ALLOWED_EXTERNAL


# ---------------------------------------------------------------------------
# Minimal in-file fake bpy (zero external imports!)
# ---------------------------------------------------------------------------

class _Vec3:
    def __init__(self, vals=(0.0, 0.0, 0.0)) -> None:
        self._v = [float(x) for x in vals]

    def __len__(self) -> int:
        return len(self._v)

    def __iter__(self) -> Iterator[float]:
        return iter(self._v)

    def __getitem__(self, i: int) -> float:
        return self._v[i]

    def __setitem__(self, i: int, val: float) -> None:
        self._v[i] = float(val)


class _Matrix:
    def __init__(self, tx: float = 0.0, ty: float = 0.0, tz: float = 0.0) -> None:
        self.translation = _Vec3((tx, ty, tz))

    def __matmul__(self, pt: Any) -> _Vec3:
        return _Vec3((pt[0] + self.translation[0], pt[1] + self.translation[1], pt[2] + self.translation[2]))


class _CollectionMap:
    def __init__(self) -> None:
        self._items: List[Any] = []

    def __iter__(self) -> Iterator[Any]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, name: str) -> bool:
        return any(getattr(x, "name", None) == name for x in self._items)

    def __getitem__(self, name: str) -> Any:
        for x in self._items:
            if x.name == name:
                return x
        raise KeyError(name)

    def get(self, name: str, default: Any = None) -> Any:
        for x in self._items:
            if x.name == name:
                return x
        return default

    def link(self, item: Any) -> None:
        if item not in self._items:
            self._items.append(item)

    def unlink(self, item: Any) -> None:
        if item in self._items:
            self._items.remove(item)

    def remove(self, item: Any, do_unlink: bool = True) -> None:
        _ = do_unlink
        self.unlink(item)


class _FakeMod:
    def __init__(self, name: str, mtype: str) -> None:
        self.name = name
        self.type = mtype
        self.show_viewport = True
        self.show_render = True
        self.width = 0.02
        self.segments = 2
        self.node_group = None
        self._custom: Dict[str, Any] = {}

    def __setitem__(self, k: str, v: Any) -> None:
        self._custom[k] = v

    def items(self):
        return self._custom.items()


class _FakeMods(_CollectionMap):
    def new(self, name: str, mtype: str) -> _FakeMod:
        m = _FakeMod(name, mtype)
        self._items.append(m)
        return m


class _FakeMesh:
    def __init__(self, name: str) -> None:
        self.name = name
        self.vertices: List[Any] = []
        self.edges: List[Any] = []
        self.polygons: List[Any] = []
        self.uv_layers: List[Any] = []
        self.materials: List[Any] = []

    def from_pydata(self, verts, edges, faces) -> None:
        _ = edges
        self.vertices = [type("V", (), {"co": _Vec3(v)})() for v in verts]
        self.polygons = [type("P", (), {"vertices": f, "area": 1.0})() for f in faces]

    def update(self) -> None:
        return None


class _FakeObj:
    def __init__(self, name: str, data: Any = None, otype: str = "MESH") -> None:
        self.name = name
        self.data = data
        self.type = otype
        self.location = _Vec3((0.0, 0.0, 0.0))
        self.rotation_euler = _Vec3((0.0, 0.0, 0.0))
        self.scale = _Vec3((1.0, 1.0, 1.0))
        self.bound_box = [(-1, -1, -1), (1, 1, 1)]
        self.hide_viewport = False
        self.hide_render = False
        self.parent = None
        self.library = None
        self.mode = "OBJECT"
        self.modifiers = _FakeMods()
        self.material_slots: List[Any] = []
        self.users_collection: List[Any] = []
        self.animation_data = None
        self.vertex_groups: List[Any] = []
        self.keyframes: List[Any] = []

    @property
    def matrix_world(self) -> _Matrix:
        return _Matrix(self.location[0], self.location[1], self.location[2])

    def keyframe_insert(self, data_path: str, frame: float = 1.0, index: int = -1) -> None:
        self.keyframes.append((data_path, frame, index))


class _FakeCol:
    def __init__(self, name: str) -> None:
        self.name = name
        self.library = None
        self.objects = _CollectionMap()
        self.children = _CollectionMap()
        orig_link = self.objects.link

        def _link_obj(obj: _FakeObj) -> None:
            orig_link(obj)
            if self not in obj.users_collection:
                obj.users_collection.append(self)

        self.objects.link = _link_obj  # type: ignore[method-assign]


class _FakeNode:
    def __init__(self, name: str, bl_idname: str) -> None:
        self.name = name
        self.bl_idname = bl_idname
        self.mute = False
        self.inputs = _CollectionMap()
        self.directory = ""
        self.format = None


class _FakeNodeTree:
    def __init__(self, name: str, bl_idname: str) -> None:
        self.name = name
        self.bl_idname = bl_idname
        self.nodes = _CollectionMap()
        self.links: List[Any] = []

        def _new(ntype: str) -> _FakeNode:
            n = _FakeNode(ntype, ntype)
            self.nodes._items.append(n)
            return n

        self.nodes.new = _new  # type: ignore[attr-defined]


class _FakeTimers:
    def __init__(self) -> None:
        self._cbs: List[Any] = []

    def register(self, fn: Any, first_interval: float = 0.0, persistent: bool = False) -> None:
        _ = (first_interval, persistent)
        if fn not in self._cbs:
            self._cbs.append(fn)

    def unregister(self, fn: Any) -> None:
        if fn in self._cbs:
            self._cbs.remove(fn)

    def is_registered(self, fn: Any) -> bool:
        return fn in self._cbs

    def pump(self) -> None:
        for fn in list(self._cbs):
            if fn() is None:
                self.unregister(fn)


def _make_fake_bpy(version=(5, 2, 3)) -> Any:
    root_col = _FakeCol("Scene Collection")
    objs = _CollectionMap()
    meshes = _CollectionMap()
    cols = _CollectionMap()
    mats = _CollectionMap()
    ngs = _CollectionMap()

    def _new_mesh(name: str) -> _FakeMesh:
        m = _FakeMesh(name)
        meshes._items.append(m)
        return m

    meshes.new = _new_mesh  # type: ignore[attr-defined]

    def _new_obj(name: str, data: Any = None) -> _FakeObj:
        otype = "EMPTY" if data is None else ("CAMERA" if getattr(data, "_k", "") == "CAM" else "MESH")
        o = _FakeObj(name, data, otype=otype)
        objs._items.append(o)
        return o

    objs.new = _new_obj  # type: ignore[attr-defined]

    def _new_col(name: str) -> _FakeCol:
        c = _FakeCol(name)
        cols._items.append(c)
        return c

    cols.new = _new_col  # type: ignore[attr-defined]

    def _new_ng(name: str, ttype: str) -> _FakeNodeTree:
        ng = _FakeNodeTree(name, ttype)
        ngs._items.append(ng)
        return ng

    ngs.new = _new_ng  # type: ignore[attr-defined]

    cam = _new_obj("Camera", type("CamData", (), {"name": "CamData", "_k": "CAM"})())
    root_col.objects.link(cam)
    cube_m = _new_mesh("CubeMesh")
    cube_m.from_pydata([(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)], [], [(0, 1, 2, 3)])
    cube = _new_obj("Cube", cube_m)
    root_col.objects.link(cube)

    img_settings = type("ImgSet", (), {"media_type": "IMAGE", "file_format": "PNG", "use_exr_interleave": False, "color_depth": "8", "exr_codec": "NONE"})()
    render = type(
        "Render",
        (),
        {"engine": "CYCLES", "resolution_x": 320, "resolution_y": 180, "resolution_percentage": 100, "filepath": "", "fps": 24, "image_settings": img_settings},
    )()
    vl = type("VL", (), {"use_pass_combined": False, "use_pass_position": False, "use_pass_cryptomatte_object": False, "pass_cryptomatte_depth": 6, "aovs": []})()
    scene = type(
        "Scene",
        (),
        {
            "name": "Scene",
            "collection": root_col,
            "camera": cam,
            "render": render,
            "cycles": type("Cyc", (), {"samples": 32, "device": "CPU"})(),
            "view_layers": [vl],
            "frame_start": 1,
            "frame_end": 48,
            "frame_current": 1,
            "compositing_node_group": None,
            "frame_set": lambda self, f: setattr(self, "frame_current", int(f)),
        },
    )()

    history: List[str] = []
    saved: List[str] = []
    rendered: List[str] = []

    def _render_still(write_still: bool = False) -> None:
        _ = write_still
        Path(scene.render.filepath).write_bytes(b"FAKE-EXR")
        rendered.append(scene.render.filepath)

    def _save_main(filepath: str, copy: bool = False) -> None:
        _ = copy
        Path(filepath).write_bytes(b"BLENDER-FAKE")
        saved.append(filepath)

    def _open_main(filepath: str) -> None:
        data.filepath = filepath

    data = type(
        "Data",
        (),
        {
            "filepath": "",
            "is_dirty": False,
            "objects": objs,
            "meshes": meshes,
            "collections": cols,
            "materials": mats,
            "node_groups": ngs,
            "images": [],
            "cameras": type("Cams", (), {"new": lambda self, n: type("C", (), {"name": n, "_k": "CAM"})()})(),
            "lights": type("Lts", (), {"new": lambda self, n, t: type("L", (), {"name": n, "_k": "LT"})()})(),
        },
    )()
    ops = type(
        "Ops",
        (),
        {
            "ed": type("Ed", (), {"history": history, "undo_push": lambda self, message="": history.append(message)})(),
            "render": type("Ren", (), {"render": staticmethod(_render_still)})(),
            "wm": type(
                "Wm",
                (),
                {
                    "save_as_mainfile": staticmethod(_save_main),
                    "open_mainfile": staticmethod(_open_main),
                    "usd_export": staticmethod(lambda filepath: Path(filepath).write_text("#usda 1.0\n", encoding="utf-8")),
                },
            )(),
            "export_scene": type(
                "Exp",
                (),
                {"gltf": staticmethod(lambda filepath, export_format="GLB": Path(filepath).write_bytes(b"glTF"))},
            )(),
        },
    )()
    ctx = type("Ctx", (), {"scene": scene, "mode": "OBJECT", "active_object": cube, "selected_objects": [cube]})()
    app = type("App", (), {"version": version, "version_string": ".".join(str(x) for x in version), "background": False, "timers": _FakeTimers()})()
    return type("FakeBpy", (), {"data": data, "context": ctx, "ops": ops, "app": app, "_rendered": rendered, "_saved": saved})()


class TestOpenBlenderSceneBridge(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        orig_serve = socketserver.BaseServer.serve_forever
        cls._poll_patch = mock.patch.object(
            socketserver.BaseServer,
            "serve_forever",
            lambda self, poll_interval=0.5: orig_serve(self, poll_interval=min(poll_interval, 0.005)),
        )
        cls._poll_patch.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._poll_patch.stop()

    def test_license_spdx_and_100pct_stdlib_isolation(self) -> None:
        lic = BRIDGE_DIR / "LICENSE"
        self.assertTrue(lic.is_file())
        lic_txt = lic.read_text(encoding="utf-8")
        self.assertIn("GNU GENERAL PUBLIC LICENSE", lic_txt)
        self.assertIn("Version 3, 29 June 2007", lic_txt)

        py_files = sorted(BRIDGE_DIR.rglob("*.py"))
        self.assertGreaterEqual(len(py_files), 4)
        for py_file in py_files:
            src = py_file.read_text(encoding="utf-8")
            self.assertIn("SPDX-License-Identifier: GPL-3.0-or-later", "\n".join(src.splitlines()[:3]), str(py_file))
            tree = ast.parse(src, filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(top, STDLIB_NAMES, f"Non-stdlib import '{alias.name}' in {py_file}")
                        self.assertNotIn(top, ("_common", "adapters", "pipe"))
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        continue
                    top = (node.module or "").split(".")[0]
                    self.assertIn(top, STDLIB_NAMES, f"Non-stdlib from-import '{node.module}' in {py_file}")
                    self.assertNotIn(top, ("_common", "adapters", "pipe"))

    def test_loopback_auth_owner_guard_forbid_exec_and_all_6_verbs(self) -> None:
        bpy = _make_fake_bpy((5, 2, 3))
        with self.assertRaises(ValueError):
            BlenderSceneBridgeServer(bpy, host="0.0.0.0", port=0)

        srv = BlenderSceneBridgeServer(bpy, host="127.0.0.1", port=0, token="bridge-secret", auto_pump_mock=True)
        host, port = srv.start(start_timers=True)
        try:
            def _rpc(method: str, params: Dict[str, Any], token: str = "bridge-secret", extra_headers: Dict[str, str] | None = None):
                conn = http.client.HTTPConnection(host, port, timeout=5)
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8")
                hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
                if extra_headers:
                    hdrs.update(extra_headers)
                conn.request("POST", "/rpc", body=body, headers=hdrs)
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                conn.close()
                return resp.status, data

            # 1. Auth required
            st_401, _ = _rpc("probe", {}, token="wrong")
            self.assertEqual(st_401, 401)

            # 2. execute_code hard-blocked
            st_403, _ = _rpc("execute_code", {"code": "1+1"})
            self.assertEqual(st_403, 403)

            # 3. All 6 verbs
            self.assertEqual(len(BRIDGE_VERBS), 6)
            st, r_probe = _rpc("probe", {})
            self.assertEqual(st, 200)
            self.assertEqual(r_probe["result"]["blender_version"], [5, 2, 3])

            st, r_snap = _rpc("snapshot_scene", {})
            self.assertEqual(st, 200)
            self.assertIn("Cube", r_snap["result"]["objects"])

            undo_before = len(bpy.ops.ed.history)
            st, r_ops = _rpc(
                "apply_ops",
                {
                    "ops": [
                        {"op": "create_object", "name": "BridgeBox", "primitive": "CUBE", "location": [1.0, 2.0, 3.0]},
                        {"op": "set_render_settings", "engine": "EEVEE"},
                    ]
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(r_ops["result"]["ok"])
            self.assertEqual(bpy.context.scene.render.engine, "BLENDER_EEVEE")
            self.assertGreater(len(bpy.ops.ed.history), undo_before)

            with tempfile.TemporaryDirectory() as tmp:
                st, r_ren = _rpc("configure_and_render", {"out_dir": tmp, "frames": [1], "engine": "CYCLES"})
                self.assertEqual(st, 200)
                self.assertTrue(r_ren["result"]["ok"])
                self.assertEqual(bpy.context.scene.render.image_settings.media_type, "MULTI_LAYER_IMAGE")
                self.assertTrue(bpy.context.scene.render.image_settings.use_exr_interleave)
                self.assertIsNone(bpy.context.scene.compositing_node_group)

                blend_out = str(Path(tmp) / "saved.blend")
                st, r_exp = _rpc("export_file", {"filepath": blend_out, "format": "BLEND", "redirect_outputs_dir": str(Path(tmp) / "out")})
                self.assertEqual(st, 200)
                self.assertTrue(Path(blend_out).is_file())
                self.assertEqual(r_exp["result"]["format"], "BLEND")

                st, r_open = _rpc("open_file", {"filepath": blend_out})
                self.assertEqual(st, 200)
                self.assertEqual(bpy.data.filepath, blend_out)
        finally:
            srv.stop()

    def test_owner_port_18831_guard(self) -> None:
        bpy = _make_fake_bpy()
        srv = BlenderSceneBridgeServer(
            bpy,
            host="127.0.0.1",
            port=0,
            token="owner-tok",
            is_owner_port=True,
            allow_owner_instance=False,
            auto_pump_mock=True,
        )
        host, port = srv.start(start_timers=True)
        try:
            conn = http.client.HTTPConnection(host, port, timeout=5)
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "probe", "params": {}}).encode("utf-8")
            conn.request("POST", "/rpc", body=body, headers={"Content-Type": "application/json", "Authorization": "Bearer owner-tok"})
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 403)
            conn.close()
            self.assertEqual(OWNER_DEFAULT_PORT, 18831)
        finally:
            srv.stop()

    def test_blender5_slotted_actions_and_eevee_compat(self) -> None:
        bpy42 = _make_fake_bpy((4, 2, 0))
        bpy52 = _make_fake_bpy((5, 2, 3))
        self.assertEqual(bpy_compat.normalize_render_engine(bpy42, "EEVEE"), "BLENDER_EEVEE_NEXT")
        self.assertEqual(bpy_compat.normalize_render_engine(bpy52, "EEVEE"), "BLENDER_EEVEE")

        fc = type("FC", (), {"data_path": "location", "array_index": 0, "keyframe_points": [type("KP", (), {"co": [1.0, 2.0]})()]})()
        slot = type("Slot", (), {"handle": 7})()
        bag = type("Bag", (), {"slot": slot, "slot_handle": 7, "fcurves": [fc]})()
        act = type("Action", (), {"layers": [type("L", (), {"strips": [type("S", (), {"channelbags": [bag]})()]})()]})()
        anim = type("Anim", (), {"action": act, "action_slot": slot})()
        self.assertEqual(len(bpy_compat.iter_action_fcurves(anim)), 1)
        self.assertEqual(dispatch_verb(bpy52, "probe", {})["license"], "GPL-3.0-or-later")


if __name__ == "__main__":
    unittest.main()
