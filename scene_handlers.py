# SPDX-License-Identifier: GPL-3.0-or-later
"""Six generic stateless Blender scene primitives (stdlib + bpy only).

Verbs:
  1. `probe`                — runtime version, filepath, mode, selection, undo availability
  2. `snapshot_scene`       — plain JSON scene inventory (collections, objects, materials, render)
  3. `apply_ops`            — dumb declarative scene mutations + single `undo_push`
  4. `configure_and_render` — configure 3-pass multilayer EXR + ViewLayer AOVs & render frames
  5. `export_file`          — save `.blend` or export `.usd`/`.glb` to a caller-supplied path
  6. `open_file`            — open a `.blend` file via `bpy.ops.wm.open_mainfile`
"""

from __future__ import annotations

import math
import os
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from bpy_compat import (
    clear_active_object_if_matches,
    ensure_view_layer_aov,
    get_active_object,
    get_compositor_node_tree,
    get_geonodes_instances,
    get_selected_objects,
    iter_action_fcurves,
    normalize_render_engine,
    safe_modifier_items,
    serialize_prop_value,
    set_file_output_dir,
    set_multilayer_exr_format,
    transform_bound_box,
)

BRIDGE_VERBS = frozenset(
    {"probe", "snapshot_scene", "apply_ops", "configure_and_render", "export_file", "open_file"}
)


def _is_linked(db: Any) -> bool:
    if db is None:
        return False
    if getattr(db, "library", None) is not None:
        return True
    data = getattr(db, "data", None)
    return data is not None and getattr(data, "library", None) is not None


def _round_vec(v: Sequence[float], digits: int = 6) -> List[float]:
    return [round(float(x), digits) for x in v]


def handle_probe(bpy_mod: Any, params: Mapping[str, Any]) -> Dict[str, Any]:
    _ = params
    scene = getattr(bpy_mod.context, "scene", None)
    active = get_active_object(bpy_mod)
    selected = [o.name for o in get_selected_objects(bpy_mod)]
    ed_ops = getattr(getattr(bpy_mod, "ops", None), "ed", None)
    undo_hist = getattr(ed_ops, "history", None)
    return {
        "ok": True,
        "protocol": "open-blender-scene-bridge/1.0",
        "license": "GPL-3.0-or-later",
        "blender_version": list(bpy_mod.app.version),
        "blender_version_string": str(bpy_mod.app.version_string),
        "background": bool(getattr(bpy_mod.app, "background", False)),
        "pid": os.getpid(),
        "blend_path": str(getattr(bpy_mod.data, "filepath", "") or ""),
        "is_dirty": bool(getattr(bpy_mod.data, "is_dirty", False)),
        "scene_name": scene.name if scene else None,
        "render_engine": scene.render.engine if scene else None,
        "gpu_device": getattr(getattr(scene, "cycles", None), "device", "CPU") if scene else "CPU",
        "mode": str(getattr(bpy_mod.context, "mode", "OBJECT")),
        "active_object": active.name if active is not None else None,
        "selected_objects": selected,
        "object_count": len(bpy_mod.data.objects),
        "undo_available": hasattr(ed_ops, "undo_push"),
        "undo_steps": len(undo_hist) if isinstance(undo_hist, list) else None,
    }


def _snapshot_mesh_stats(obj: Any) -> Optional[Dict[str, Any]]:
    if obj.type != "MESH" or getattr(obj, "data", None) is None:
        return None
    mesh = obj.data
    verts = getattr(mesh, "vertices", ())
    edges = getattr(mesh, "edges", ())
    polys = getattr(mesh, "polygons", ())
    tris = quads = ngons = zero_area = 0
    edge_uses: Counter[Tuple[int, int]] = Counter()
    for poly in polys:
        n = len(poly.vertices)
        if n == 3:
            tris += 1
        elif n == 4:
            quads += 1
        elif n > 4:
            ngons += 1
        if float(getattr(poly, "area", 1.0)) <= 1e-10:
            zero_area += 1
        for i in range(n):
            a, b = int(poly.vertices[i]), int(poly.vertices[(i + 1) % n])
            edge_uses[(a, b) if a < b else (b, a)] += 1
    nan_verts = sum(1 for v in verts if not (math.isfinite(v.co[0]) and math.isfinite(v.co[1]) and math.isfinite(v.co[2])))
    return {
        "mesh_name": mesh.name,
        "verts": len(verts),
        "edges": len(edges),
        "faces": len(polys),
        "tris": tris,
        "quads": quads,
        "ngons": ngons,
        "non_manifold_edges": sum(1 for c in edge_uses.values() if c > 2),
        "zero_area_faces": zero_area,
        "nan_verts": nan_verts,
        "uv_layers": [uv.name for uv in getattr(mesh, "uv_layers", ())],
        "vertex_groups": [vg.name for vg in getattr(obj, "vertex_groups", ())],
    }


def _snapshot_node_tree(nt: Any, blend_dir: Optional[Path]) -> Tuple[Dict[str, Any], List[str], List[Dict[str, Any]], List[Dict[str, str]]]:
    nodes_map: Dict[str, Any] = {}
    textures: List[Dict[str, Any]] = []
    missing: List[Dict[str, str]] = []
    if nt is None:
        return nodes_map, [], textures, missing
    for node in nt.nodes:
        inp_vals: Dict[str, Any] = {}
        for sock in node.inputs:
            dv = getattr(sock, "default_value", None)
            if dv is not None:
                inp_vals[sock.name] = serialize_prop_value(dv, digits=6)
        nodes_map[node.name] = {"bl_idname": node.bl_idname, "mute": bool(getattr(node, "mute", False)), "inputs": inp_vals}
        if node.bl_idname == "ShaderNodeTexImage":
            img = getattr(node, "image", None)
            if img is None:
                missing.append({"node": node.name, "reason": "unassigned"})
            else:
                packed = getattr(img, "packed_file", None) is not None
                fp = str(getattr(img, "filepath", "") or "")
                exists = packed or (bool(fp) and ((blend_dir / fp[2:]).is_file() if (fp.startswith("//") and blend_dir) else Path(fp).is_file()))
                textures.append({"image": img.name, "filepath": fp, "packed": packed, "exists": exists})
                if not exists:
                    missing.append({"node": node.name, "image": img.name, "filepath": fp})
    links = [
        f"{lk.from_node.name}.{lk.from_socket.name} -> {lk.to_node.name}.{lk.to_socket.name}"
        for lk in nt.links
        if lk.from_node is not None and lk.to_node is not None
    ]
    return nodes_map, links, textures, missing


def handle_snapshot_scene(bpy_mod: Any, params: Mapping[str, Any]) -> Dict[str, Any]:
    scene = getattr(bpy_mod.context, "scene", None)
    blend_fp = str(getattr(bpy_mod.data, "filepath", "") or "")
    blend_dir = Path(blend_fp).parent if blend_fp else None
    scope = set(params.get("scope_objects") or ()) or None
    include_mesh = bool(params.get("include_mesh_stats", True))
    include_mats = bool(params.get("include_materials", True))
    col_filter = params.get("collection")

    root_col = scene.collection if scene is not None else None
    if col_filter:
        root_col = bpy_mod.data.collections.get(col_filter)
        if root_col is None and scene is not None and scene.collection.name == col_filter:
            root_col = scene.collection
        if root_col is None:
            return {"ok": False, "error": f"Collection '{col_filter}' not found"}

    def _walk_col(col: Any) -> Dict[str, Any]:
        return {
            "name": col.name,
            "linked": _is_linked(col),
            "objects": [o.name for o in col.objects],
            "children": [_walk_col(ch) for ch in col.children],
        }

    objects_out: Dict[str, Any] = {}
    for obj in bpy_mod.data.objects:
        if scope is not None and obj.name not in scope:
            continue
        mw = obj.matrix_world
        corners = transform_bound_box(mw, obj.bound_box)
        xs = [float(p[0]) for p in corners]
        ys = [float(p[1]) for p in corners]
        zs = [float(p[2]) for p in corners]
        bmin = [round(min(xs), 5), round(min(ys), 5), round(min(zs), 5)]
        bmax = [round(max(xs), 5), round(max(ys), 5), round(max(zs), 5)]

        mods_out: List[Dict[str, Any]] = []
        for m in getattr(obj, "modifiers", ()):
            mrec: Dict[str, Any] = {
                "name": m.name,
                "type": m.type,
                "show_viewport": bool(getattr(m, "show_viewport", True)),
                "show_render": bool(getattr(m, "show_render", True)),
                "sockets": safe_modifier_items(m),
                "params": {
                    a: serialize_prop_value(getattr(m, a))
                    for a in ("levels", "render_levels", "width", "segments", "count", "thickness", "offset", "ratio", "strength")
                    if hasattr(m, a)
                },
            }
            if m.type == "NODES":
                ng = getattr(m, "node_group", None)
                mrec["node_group"] = ng.name if ng else None
                mrec["instance_count"] = len(get_geonodes_instances(obj))
            mods_out.append(mrec)

        fcurves = iter_action_fcurves(getattr(obj, "animation_data", None))
        kf_map: Dict[str, List[Tuple[float, float]]] = {}
        kf_frames: List[float] = []
        kf_paths: List[str] = []
        for fc in fcurves:
            kf_paths.append(fc.data_path)
            pts = [(round(float(kp.co[0]), 4), round(float(kp.co[1]), 6)) for kp in fc.keyframe_points]
            kf_map[f"{fc.data_path}[{fc.array_index}]"] = pts
            kf_frames.extend(p[0] for p in pts)

        objects_out[obj.name] = {
            "name": obj.name,
            "type": obj.type,
            "data_name": obj.data.name if getattr(obj, "data", None) is not None else None,
            "mode": str(getattr(obj, "mode", "OBJECT")),
            "location": _round_vec(obj.location),
            "rotation_euler": _round_vec(obj.rotation_euler),
            "scale": _round_vec(obj.scale),
            "world_translation": _round_vec(mw.translation, 5),
            "world_bbox": {"min": bmin, "max": bmax, "dimensions": [round(bmax[i] - bmin[i], 5) for i in range(3)]},
            "hide_viewport": bool(getattr(obj, "hide_viewport", False)),
            "hide_render": bool(getattr(obj, "hide_render", False)),
            "parent": obj.parent.name if getattr(obj, "parent", None) is not None else None,
            "linked": _is_linked(obj),
            "linked_library": obj.library.filepath if getattr(obj, "library", None) else None,
            "materials": [s.material.name if s.material is not None else None for s in getattr(obj, "material_slots", ())],
            "collections": sorted(c.name for c in getattr(obj, "users_collection", ())),
            "modifiers": mods_out,
            "geonodes_instances": get_geonodes_instances(obj),
            "mesh_stats": _snapshot_mesh_stats(obj) if include_mesh else None,
            "keyframes": kf_map,
            "keyframes_summary": {
                "count": len(kf_frames),
                "frame_range": [min(kf_frames), max(kf_frames)] if kf_frames else None,
                "channels": sorted(set(kf_paths)),
            },
        }

    materials_out: Dict[str, Any] = {}
    node_groups_out: Dict[str, Any] = {}
    if include_mats:
        for mat in bpy_mod.data.materials:
            nmap, links, texs, miss = _snapshot_node_tree(getattr(mat, "node_tree", None), blend_dir)
            materials_out[mat.name] = {
                "name": mat.name,
                "linked": _is_linked(mat),
                "nodes": nmap,
                "links": links,
                "textures": texs,
                "missing_textures": miss,
            }
        for ng in getattr(bpy_mod.data, "node_groups", ()):
            nmap, links, _, _ = _snapshot_node_tree(ng, blend_dir)
            node_groups_out[ng.name] = {"name": ng.name, "tree_type": getattr(ng, "bl_idname", ""), "nodes": nmap, "links": links}

    images_out = []
    for img in getattr(bpy_mod.data, "images", ()):
        packed = getattr(img, "packed_file", None) is not None
        fp = str(getattr(img, "filepath", "") or "")
        exists = packed or (bool(fp) and ((blend_dir / fp[2:]).is_file() if (fp.startswith("//") and blend_dir) else Path(fp).is_file()))
        images_out.append({"name": img.name, "filepath": fp, "packed": packed, "source": getattr(img, "source", "FILE"), "exists": exists})

    col_members: Dict[str, List[str]] = {}
    if scene is not None:
        col_members[scene.collection.name] = sorted(o.name for o in scene.collection.objects)
    for col in bpy_mod.data.collections:
        col_members[col.name] = sorted(o.name for o in col.objects)

    vl = scene.view_layers[0] if scene and scene.view_layers else None
    active = get_active_object(bpy_mod)
    return {
        "ok": True,
        "blend_path": blend_fp,
        "scene": scene.name if scene else None,
        "objects": objects_out,
        "collection_tree": _walk_col(root_col) if root_col is not None else {},
        "collection_members": col_members,
        "material_names": [m.name for m in bpy_mod.data.materials],
        "materials": materials_out,
        "node_groups": node_groups_out,
        "images": images_out,
        "selection": {
            "mode": str(getattr(bpy_mod.context, "mode", "OBJECT")),
            "active": active.name if active is not None else None,
            "selected": [o.name for o in get_selected_objects(bpy_mod)],
        },
        "render": {
            "engine": scene.render.engine,
            "resolution_x": int(scene.render.resolution_x),
            "resolution_y": int(scene.render.resolution_y),
            "resolution_percentage": int(getattr(scene.render, "resolution_percentage", 100)),
            "filepath": str(scene.render.filepath),
            "fps": int(getattr(scene.render, "fps", 24)),
            "frame_start": int(scene.frame_start),
            "frame_end": int(scene.frame_end),
            "frame_current": int(scene.frame_current),
            "camera": scene.camera.name if scene.camera else None,
            "cycles_samples": int(getattr(getattr(scene, "cycles", None), "samples", 0)),
            "cycles_device": str(getattr(getattr(scene, "cycles", None), "device", "")),
            "use_pass_position": bool(getattr(vl, "use_pass_position", False)) if vl else False,
            "use_pass_cryptomatte_object": bool(getattr(vl, "use_pass_cryptomatte_object", False)) if vl else False,
        }
        if scene
        else {},
    }


def _make_cube_mesh(bpy_mod: Any, name: str, size: float) -> Any:
    mesh = bpy_mod.data.meshes.new(name)
    h = size * 0.5
    verts = [(-h, -h, -h), (h, -h, -h), (h, h, -h), (-h, h, -h), (-h, -h, h), (h, -h, h), (h, h, h), (-h, h, h)]
    faces = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (2, 3, 7, 6), (0, 4, 7, 3), (1, 2, 6, 5)]
    if hasattr(mesh, "from_pydata"):
        mesh.from_pydata(verts, [], faces)
        mesh.update()
    return mesh


def handle_apply_ops(bpy_mod: Any, params: Mapping[str, Any]) -> Dict[str, Any]:
    ops = params.get("ops") or []
    scene = bpy_mod.context.scene
    applied_log: List[Dict[str, Any]] = []

    for idx, raw_op in enumerate(ops):
        op_name = str(raw_op.get("op", ""))
        if op_name == "create_object":
            name = str(raw_op["name"])
            prim = str(raw_op.get("primitive", "CUBE")).upper()
            size = float(raw_op.get("size", 2.0))
            if prim == "CAMERA":
                obj = bpy_mod.data.objects.new(name, bpy_mod.data.cameras.new(f"{name}_Data"))
            elif prim == "LIGHT":
                obj = bpy_mod.data.objects.new(name, bpy_mod.data.lights.new(f"{name}_Data", str(raw_op.get("light_type", "AREA")).upper()))
            elif prim == "EMPTY":
                obj = bpy_mod.data.objects.new(name, None)
            else:
                obj = bpy_mod.data.objects.new(name, _make_cube_mesh(bpy_mod, f"{name}_Mesh", size))
            col_name = raw_op.get("collection")
            if col_name:
                col = bpy_mod.data.collections.get(col_name)
                if col is None:
                    col = bpy_mod.data.collections.new(col_name)
                    scene.collection.children.link(col)
                col.objects.link(obj)
            else:
                scene.collection.objects.link(obj)
            for vf in ("location", "rotation_euler", "scale"):
                if vf in raw_op:
                    vec = getattr(obj, vf)
                    for i in range(3):
                        vec[i] = float(raw_op[vf][i])
            applied_log.append({"step": idx, "op": op_name, "object": obj.name})

        elif op_name == "set_transform":
            obj = bpy_mod.data.objects[str(raw_op["object"])]
            for vf in ("location", "rotation_euler", "scale"):
                if vf in raw_op:
                    vec = getattr(obj, vf)
                    for i in range(3):
                        vec[i] = float(raw_op[vf][i])
            applied_log.append({"step": idx, "op": op_name, "object": obj.name})

        elif op_name == "add_modifier":
            obj = bpy_mod.data.objects[str(raw_op["object"])]
            mtype = str(raw_op["modifier_type"]).upper()
            mod = obj.modifiers.new(str(raw_op.get("name", mtype.title())), mtype)
            for pk, pv in (raw_op.get("params") or {}).items():
                setattr(mod, pk, pv)
            if mtype == "NODES" and raw_op.get("node_group"):
                ng_name = str(raw_op["node_group"])
                mod.node_group = bpy_mod.data.node_groups.get(ng_name) or bpy_mod.data.node_groups.new(ng_name, "GeometryNodeTree")
            for sk, sv in (raw_op.get("sockets") or {}).items():
                mod[sk] = sv
            applied_log.append({"step": idx, "op": op_name, "object": obj.name, "modifier": mod.name})

        elif op_name == "set_modifier_params":
            obj = bpy_mod.data.objects[str(raw_op["object"])]
            mod = obj.modifiers[str(raw_op["modifier"])]
            for pk, pv in (raw_op.get("params") or {}).items():
                setattr(mod, pk, pv)
            for sk, sv in (raw_op.get("sockets") or {}).items():
                mod[sk] = sv
            applied_log.append({"step": idx, "op": op_name, "object": obj.name, "modifier": mod.name})

        elif op_name == "assign_material":
            obj = bpy_mod.data.objects[str(raw_op["object"])]
            mname = str(raw_op["material"])
            mat = bpy_mod.data.materials.get(mname)
            if mat is None and raw_op.get("create_if_missing"):
                mat = bpy_mod.data.materials.new(mname)
            slot_idx = int(raw_op.get("slot_index", 0))
            if hasattr(obj.data, "materials"):
                while len(obj.data.materials) <= slot_idx:
                    obj.data.materials.append(None)
                obj.data.materials[slot_idx] = mat
            applied_log.append({"step": idx, "op": op_name, "object": obj.name, "material": mname})

        elif op_name == "set_shader_params":
            mat = bpy_mod.data.materials[str(raw_op["material"])]
            node = mat.node_tree.nodes[str(raw_op.get("node", "Principled BSDF"))]
            for sname, sval in (raw_op.get("params") or {}).items():
                node.inputs[sname].default_value = tuple(sval) if isinstance(sval, list) else sval
            applied_log.append({"step": idx, "op": op_name, "material": mat.name})

        elif op_name == "set_keyframe":
            obj = bpy_mod.data.objects[str(raw_op["object"])]
            dp = str(raw_op.get("data_path", "location"))
            if "value" in raw_op:
                vec = getattr(obj, dp)
                for i in range(3):
                    vec[i] = float(raw_op["value"][i])
            obj.keyframe_insert(dp, frame=float(raw_op["frame"]), index=int(raw_op.get("index", -1)))
            applied_log.append({"step": idx, "op": op_name, "object": obj.name})

        elif op_name == "link_collection":
            obj = bpy_mod.data.objects[str(raw_op["object"])]
            cname = str(raw_op["collection"])
            col = bpy_mod.data.collections.get(cname)
            if col is None:
                col = bpy_mod.data.collections.new(cname)
                scene.collection.children.link(col)
            if raw_op.get("unlink_others"):
                for old in list(obj.users_collection):
                    if old is not col:
                        old.objects.unlink(obj)
            if obj.name not in col.objects:
                col.objects.link(obj)
            applied_log.append({"step": idx, "op": op_name, "object": obj.name, "collection": col.name})

        elif op_name == "delete_object":
            obj = bpy_mod.data.objects.get(str(raw_op["object"]))
            if obj is not None:
                for col in list(getattr(obj, "users_collection", ())):
                    col.objects.unlink(obj)
                clear_active_object_if_matches(bpy_mod, obj)
                bpy_mod.data.objects.remove(obj, do_unlink=True)
            applied_log.append({"step": idx, "op": op_name, "object": str(raw_op["object"])})

        elif op_name == "set_render_settings":
            if raw_op.get("engine"):
                scene.render.engine = normalize_render_engine(bpy_mod, str(raw_op["engine"]))
            for attr in ("resolution_x", "resolution_y", "resolution_percentage", "fps"):
                if raw_op.get(attr) is not None:
                    setattr(scene.render, attr, int(raw_op[attr]))
            if raw_op.get("samples") is not None and hasattr(scene, "cycles"):
                scene.cycles.samples = int(raw_op["samples"])
            if raw_op.get("frame_start") is not None:
                scene.frame_start = int(raw_op["frame_start"])
            if raw_op.get("frame_end") is not None:
                scene.frame_end = int(raw_op["frame_end"])
            if raw_op.get("frame_current") is not None:
                scene.frame_set(int(raw_op["frame_current"]))
            if raw_op.get("camera"):
                scene.camera = bpy_mod.data.objects[str(raw_op["camera"])]
            applied_log.append({"step": idx, "op": op_name})

        elif op_name == "restore_object":
            st = raw_op.get("state") or {}
            oname = str(st.get("name", ""))
            obj = bpy_mod.data.objects.get(oname)
            if obj is not None:
                for vf in ("location", "rotation_euler", "scale"):
                    if vf in st:
                        vec = getattr(obj, vf)
                        for i in range(3):
                            vec[i] = float(st[vf][i])
                obj.hide_viewport = bool(st.get("hide_viewport", False))
                obj.hide_render = bool(st.get("hide_render", False))
            applied_log.append({"step": idx, "op": op_name, "object": oname})

        elif op_name == "restore_material_nodes":
            mat = bpy_mod.data.materials.get(str(raw_op.get("material", "")))
            if mat is not None and getattr(mat, "node_tree", None) is not None:
                for nname, ndata in (raw_op.get("nodes") or {}).items():
                    node = mat.node_tree.nodes.get(nname)
                    if node is None:
                        continue
                    node.mute = bool(ndata.get("mute", False))
                    for sname, sval in (ndata.get("inputs") or {}).items():
                        sock = node.inputs.get(sname)
                        if sock is not None and hasattr(sock, "default_value"):
                            try:
                                sock.default_value = tuple(sval) if isinstance(sval, list) else sval
                            except (TypeError, ValueError, AttributeError):
                                pass
            applied_log.append({"step": idx, "op": op_name})
        else:
            raise ValueError(f"Unsupported op '{op_name}'")

    undo_pushed = False
    try:
        bpy_mod.ops.ed.undo_push(message=str(params.get("undo_message") or f"bridge:apply_ops({len(applied_log)})"))
        undo_pushed = True
    except Exception:
        pass
    return {"ok": True, "applied": len(applied_log), "undo_pushed": undo_pushed, "ops_log": applied_log}


def handle_configure_and_render(bpy_mod: Any, params: Mapping[str, Any]) -> Dict[str, Any]:
    scene = bpy_mod.context.scene
    out_path = Path(str(params["out_dir"]))
    out_path.mkdir(parents=True, exist_ok=True)
    engine = str(params.get("engine", "CYCLES")).upper()
    width = int(params.get("width", 320))
    height = int(params.get("height", 180))

    scene.render.engine = normalize_render_engine(bpy_mod, engine) if engine in ("EEVEE", "BLENDER_EEVEE", "BLENDER_EEVEE_NEXT") else "CYCLES"
    scene.render.resolution_x = width
    scene.render.resolution_y = height
    scene.render.resolution_percentage = 100
    set_multilayer_exr_format(scene.render.image_settings, color_depth="32", exr_codec="ZIP")

    vl = scene.view_layers[0]
    vl.use_pass_combined = True
    vl.use_pass_position = True
    vl.use_pass_cryptomatte_object = True
    vl.pass_cryptomatte_depth = 6
    ensure_view_layer_aov(vl, name="pipe_instance_id", aov_type="VALUE")

    nt = get_compositor_node_tree(scene, bpy_mod=bpy_mod, create_if_missing=True)
    if nt is not None:
        fo = nt.nodes.get("Bridge_EXR_Out") or nt.nodes.new("CompositorNodeOutputFile")
        fo.name = "Bridge_EXR_Out"
        set_file_output_dir(fo, str(out_path))
        if getattr(fo, "format", None) is not None:
            set_multilayer_exr_format(fo.format, color_depth="32", exr_codec="ZIP")

    frames = [int(f) for f in (params.get("frames") or [scene.frame_current])]
    exr_files: List[str] = []
    for f in frames:
        scene.frame_set(f)
        out_exr = str(out_path / f"proof_f{f:04d}.exr")
        scene.render.filepath = out_exr
        bpy_mod.ops.render.render(write_still=True)
        exr_files.append(out_exr)

    return {
        "ok": True,
        "out_dir": str(out_path),
        "frames": frames,
        "exr_files": exr_files,
        "pass_config": {
            "engine": scene.render.engine,
            "resolution": [width, height],
            "exr_color_depth": str(getattr(scene.render.image_settings, "color_depth", "32")),
        },
    }


def handle_export_file(bpy_mod: Any, params: Mapping[str, Any]) -> Dict[str, Any]:
    filepath = Path(str(params["filepath"]))
    filepath.parent.mkdir(parents=True, exist_ok=True)
    fmt = str(params.get("format", filepath.suffix.lstrip(".") or "BLEND")).upper()
    scene = getattr(bpy_mod.context, "scene", None)

    if fmt == "BLEND":
        old_fp = scene.render.filepath if scene else ""
        redirected: List[Dict[str, str]] = []
        redir_dir = params.get("redirect_outputs_dir")
        if redir_dir and scene is not None:
            rdir = Path(str(redir_dir))
            rdir.mkdir(parents=True, exist_ok=True)
            scene.render.filepath = str(rdir / "render_f####")
            nt = get_compositor_node_tree(scene, bpy_mod=bpy_mod, create_if_missing=False)
            if nt is not None:
                for node in nt.nodes:
                    if getattr(node, "bl_idname", "") == "CompositorNodeOutputFile":
                        new_bp = str(rdir / node.name.replace(" ", "_"))
                        old_bp = set_file_output_dir(node, new_bp)
                        redirected.append({"node": node.name, "old_base_path": old_bp, "new_base_path": new_bp})
        bpy_mod.ops.wm.save_as_mainfile(filepath=str(filepath), copy=False)
        return {
            "ok": True,
            "format": "BLEND",
            "filepath": str(filepath),
            "old_render_filepath": old_fp,
            "new_render_filepath": scene.render.filepath if scene else "",
            "redirected_compositor_outputs": redirected,
        }
    if fmt in ("USD", "USDA", "USDC"):
        bpy_mod.ops.wm.usd_export(filepath=str(filepath))
        return {"ok": True, "format": fmt, "filepath": str(filepath)}
    if fmt in ("GLB", "GLTF"):
        bpy_mod.ops.export_scene.gltf(filepath=str(filepath), export_format="GLB" if fmt == "GLB" else "GLTF_SEPARATE")
        return {"ok": True, "format": fmt, "filepath": str(filepath)}
    raise ValueError(f"Unsupported export format '{fmt}'")


def handle_open_file(bpy_mod: Any, params: Mapping[str, Any]) -> Dict[str, Any]:
    filepath = str(params["filepath"])
    bpy_mod.ops.wm.open_mainfile(filepath=filepath)
    return {"ok": True, "filepath": filepath, "object_count": len(bpy_mod.data.objects)}


_HANDLERS = {
    "probe": handle_probe,
    "snapshot_scene": handle_snapshot_scene,
    "apply_ops": handle_apply_ops,
    "configure_and_render": handle_configure_and_render,
    "export_file": handle_export_file,
    "open_file": handle_open_file,
}


def dispatch_verb(bpy_mod: Any, method: str, params: Mapping[str, Any]) -> Dict[str, Any]:
    handler = _HANDLERS.get(method)
    if handler is None:
        raise KeyError(f"Unknown bridge method '{method}'. Supported: {sorted(BRIDGE_VERBS)}")
    return handler(bpy_mod, params)
