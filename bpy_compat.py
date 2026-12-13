# SPDX-License-Identifier: GPL-3.0-or-later
"""Minimal Blender 4.2-5.2 (`bpy`) API compatibility shims (stdlib + bpy/mathutils only)."""

from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Optional

try:
    from mathutils import Vector as _MathutilsVector  # type: ignore[import-not-found]
except ImportError:
    _MathutilsVector = None


def get_active_object(bpy_mod: Any) -> Any:
    ctx = getattr(bpy_mod, "context", None)
    if ctx is None:
        return None
    active = getattr(ctx, "active_object", None)
    if active is not None:
        return active
    vl = getattr(ctx, "view_layer", None)
    return getattr(getattr(vl, "objects", None), "active", None)


def get_selected_objects(bpy_mod: Any) -> List[Any]:
    ctx = getattr(bpy_mod, "context", None)
    if ctx is not None:
        sel = getattr(ctx, "selected_objects", None)
        if sel is not None:
            return list(sel)
    out: List[Any] = []
    for o in getattr(getattr(bpy_mod, "data", None), "objects", ()):
        if hasattr(o, "select_get"):
            try:
                if o.select_get():
                    out.append(o)
            except Exception:
                pass
    return out


def clear_active_object_if_matches(bpy_mod: Any, obj: Any) -> None:
    ctx = getattr(bpy_mod, "context", None)
    if ctx is None or get_active_object(bpy_mod) is not obj:
        return
    try:
        ctx.active_object = None
    except AttributeError:
        vl_objs = getattr(getattr(ctx, "view_layer", None), "objects", None)
        if vl_objs is not None:
            try:
                vl_objs.active = None
            except Exception:
                pass


def transform_bound_box(mw: Any, bound_box: Any) -> List[Any]:
    if _MathutilsVector is not None and not hasattr(mw, "rows"):
        return [mw @ _MathutilsVector(c) for c in bound_box]
    try:
        return [mw @ c for c in bound_box]
    except TypeError:
        if _MathutilsVector is not None:
            return [mw @ _MathutilsVector(c) for c in bound_box]
        raise


def is_bpy_sequence(val: Any) -> bool:
    return hasattr(val, "__len__") and not isinstance(val, (str, bytes, bytearray, dict))


def serialize_prop_value(val: Any, digits: Optional[int] = 6) -> Any:
    if val is None or isinstance(val, (bool, str, int)):
        return val
    if isinstance(val, float):
        return round(val, digits) if (digits is not None and math.isfinite(val)) else val
    if is_bpy_sequence(val):
        try:
            return [serialize_prop_value(x, digits=digits) for x in val]
        except Exception:
            return getattr(val, "name", str(val))
    if isinstance(val, dict):
        return {str(k): serialize_prop_value(v, digits=digits) for k, v in val.items()}
    return getattr(val, "name", str(val))


def safe_modifier_items(mod: Any) -> Dict[str, Any]:
    if not hasattr(mod, "items"):
        return {}
    try:
        raw = list(mod.items())
    except (TypeError, AttributeError):
        return {}
    return {str(k): serialize_prop_value(v) for k, v in raw if isinstance(k, str) and not k.startswith("_")}


def iter_action_fcurves(anim: Any) -> List[Any]:
    """Read FCurves across Blender <5.0 (`action.fcurves`) and 5.0+ Slotted Actions."""
    if anim is None:
        return []
    action = getattr(anim, "action", None)
    if action is None:
        return []
    legacy = getattr(action, "fcurves", None)
    if legacy is not None:
        return list(legacy)
    slot = getattr(anim, "action_slot", None)
    slot_handle = getattr(slot, "handle", None) if slot is not None else None
    out: List[Any] = []
    for layer in getattr(action, "layers", ()) or ():
        for strip in getattr(layer, "strips", ()) or ():
            bags = getattr(strip, "channelbags", None)
            if bags is None and hasattr(strip, "channelbag") and slot is not None:
                try:
                    bag = strip.channelbag(slot)
                    bags = [bag] if bag is not None else []
                except Exception:
                    bags = []
            for bag in bags or ():
                if slot is not None:
                    bs = getattr(bag, "slot", None)
                    bh = getattr(bag, "slot_handle", getattr(bs, "handle", None))
                    if bs is not None and bs is not slot and (slot_handle is None or bh != slot_handle):
                        continue
                    if slot_handle is not None and bh is not None and bh != slot_handle:
                        continue
                out.extend(getattr(bag, "fcurves", ()) or ())
    return out


def set_multilayer_exr_format(img_settings: Any, color_depth: str = "32", exr_codec: str = "ZIP") -> None:
    if img_settings is None:
        return
    if hasattr(img_settings, "media_type"):
        img_settings.media_type = "MULTI_LAYER_IMAGE"
    else:
        img_settings.file_format = "OPEN_EXR_MULTILAYER"
    if hasattr(img_settings, "use_exr_interleave"):
        img_settings.use_exr_interleave = True
    if hasattr(img_settings, "color_depth"):
        img_settings.color_depth = str(color_depth)
    if hasattr(img_settings, "exr_codec"):
        img_settings.exr_codec = str(exr_codec)


def normalize_render_engine(bpy_mod: Any, engine: str) -> str:
    eng = str(engine).strip().upper()
    if eng in ("EEVEE", "BLENDER_EEVEE_NEXT"):
        ver = tuple(getattr(getattr(bpy_mod, "app", None), "version", (4, 3, 0)))
        return "BLENDER_EEVEE_NEXT" if (4, 2, 0) <= ver < (5, 0, 0) else "BLENDER_EEVEE"
    return eng


def get_compositor_node_tree(scene: Any, bpy_mod: Any = None, create_if_missing: bool = False) -> Any:
    if scene is None:
        return None
    if hasattr(scene, "compositing_node_group"):
        nt = scene.compositing_node_group
        if nt is None and create_if_missing and bpy_mod is not None:
            ng_col = getattr(getattr(bpy_mod, "data", None), "node_groups", None)
            if ng_col is not None:
                nt = ng_col.get("Bridge_Compositor") or ng_col.new("Bridge_Compositor", "CompositorNodeTree")
                scene.compositing_node_group = nt
        return nt
    nt = getattr(scene, "node_tree", None)
    if nt is None and create_if_missing and hasattr(scene, "use_nodes"):
        scene.use_nodes = True
        nt = getattr(scene, "node_tree", None)
    return nt


def set_file_output_dir(node: Any, path_str: str) -> str:
    old = str(getattr(node, "directory", getattr(node, "base_path", "")) or "")
    if hasattr(node, "directory"):
        node.directory = str(path_str)
    else:
        node.base_path = str(path_str)
    return old


def ensure_view_layer_aov(view_layer: Any, name: str = "pipe_instance_id", aov_type: str = "VALUE") -> None:
    aovs = getattr(view_layer, "aovs", None)
    if aovs is None:
        return
    if hasattr(aovs, "add"):
        if not any(getattr(a, "name", None) == name for a in aovs):
            aov = aovs.add()
            aov.name = name
            aov.type = aov_type
    elif isinstance(aovs, list):
        if not any(isinstance(a, dict) and a.get("name") == name for a in aovs):
            aovs.append({"name": name, "type": aov_type})


def get_geonodes_instances(obj: Any) -> List[Dict[str, Any]]:
    raw = getattr(obj, "pipe_geonodes_instances", None)
    if raw is None and hasattr(obj, "get"):
        try:
            raw = obj.get("pipe_geonodes_instances")
        except Exception:
            raw = None
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    out: List[Dict[str, Any]] = []
    for rec in raw:
        if isinstance(rec, dict):
            out.append(rec)
        elif hasattr(rec, "to_dict"):
            out.append(rec.to_dict())
    return out
