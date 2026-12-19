# SPDX-FileCopyrightText: 2026 BlenderX / AssassinGhostYT
# SPDX-License-Identifier: GPL-2.0-or-later
"""Blender Android AI bridge.

Runs inside Blender's embedded Python (loaded as a startup module on Android).
Opens 127.0.0.1:47321 for the Java side. Java relays AI tool calls from the
Lumina/Nebulon Cloudflare Worker over WebSocket; commands run on Blender's
main thread through a timer so bpy is safe to use.
"""

import base64
import json
import math
import os
import queue
import re
import shutil
import socket
import struct
import sys
import tempfile
import threading
import traceback
import zlib

_BRIDGE = None
_PORT = 47321


def _j(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return str(value)
        return round(value, 6)
    if isinstance(value, dict):
        return {str(k): _j(v) for k, v in value.items()}
    try:
        if hasattr(value, "__len__") and not isinstance(value, (bytes, bytearray)):
            return [_j(v) for v in list(value)]
    except Exception:
        pass
    try:
        return round(float(value), 6)
    except Exception:
        return str(value)


def _json(obj):
    return json.dumps(_j(obj), ensure_ascii=False, separators=(",", ":"))


def _ok(text):
    return ([{"type": "text", "text": str(text)}], False)


def _err(text):
    return ([{"type": "text", "text": "Error: " + str(text)}], True)


def _vec3(value, default=(0.0, 0.0, 0.0)):
    if isinstance(value, dict):
        return (float(value.get("x", default[0])), float(value.get("y", default[1])),
                float(value.get("z", default[2])))
    if isinstance(value, (list, tuple)):
        vals = [float(v) for v in value[:3]]
        while len(vals) < 3:
            vals.append(default[len(vals)])
        return tuple(vals)
    v = float(value)
    return (v, v, v)


def _color(value):
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("#"):
            h = s[1:]
            if len(h) == 3:
                h = "".join(c * 2 for c in h)
            if len(h) == 6:
                return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0,
                        int(h[4:6], 16) / 255.0, 1.0)
            if len(h) == 8:
                return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0,
                        int(h[4:6], 16) / 255.0, int(h[6:8], 16) / 255.0)
        named = {"red": (1, 0, 0, 1), "green": (0, 1, 0, 1), "blue": (0, 0, 1, 1),
                 "white": (1, 1, 1, 1), "black": (0, 0, 0, 1), "yellow": (1, 1, 0, 1),
                 "orange": (1, 0.5, 0, 1), "gray": (0.5, 0.5, 0.5, 1), "grey": (0.5, 0.5, 0.5, 1)}
        if s.lower() in named:
            return named[s.lower()]
        return None
    if isinstance(value, dict):
        return (float(value.get("r", 0)), float(value.get("g", 0)),
                float(value.get("b", 0)), float(value.get("a", 1)))
    if isinstance(value, (list, tuple)):
        vals = [float(x) for x in value]
        if len(vals) == 3:
            vals.append(1.0)
        if len(vals) >= 4:
            return tuple(vals[:4])
    return None


def _scene(name=None):
    import bpy
    if name:
        sc = bpy.data.scenes.get(str(name))
        if sc is not None:
            return sc
    sc = getattr(bpy.context, "scene", None)
    if sc is None and len(bpy.data.scenes):
        sc = bpy.data.scenes[0]
    return sc


def _activate(sc):
    import bpy
    if sc is None:
        return
    try:
        win = bpy.context.window
        if win is not None and win.scene != sc:
            win.scene = sc
    except Exception:
        pass


def _find(name):
    import bpy
    if not name:
        return None
    n = str(name)
    obj = bpy.data.objects.get(n)
    if obj is not None:
        return obj
    low = n.lower()
    for o in bpy.data.objects:
        if o.name.lower() == low:
            return o
    return None


def _look_at(obj, target=(0.0, 0.0, 0.0)):
    from mathutils import Vector
    direction = Vector(target) - obj.location
    if direction.length > 1e-8:
        obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()


def _set_color(obj, rgba):
    import bpy
    if rgba is None:
        return
    if obj.type == "LIGHT":
        obj.data.color = rgba[:3]
        return
    data = getattr(obj, "data", None)
    if data is None or not hasattr(data, "materials"):
        return
    mat = data.materials[0] if len(data.materials) > 0 else None
    if mat is None:
        mat = bpy.data.materials.new(name="AI_Material")
        try:
            mat.use_nodes = True
        except Exception:
            pass
        data.materials.append(mat)
    try:
        mat.diffuse_color = rgba
    except Exception:
        pass
    try:
        if mat.use_nodes and mat.node_tree:
            for node in mat.node_tree.nodes:
                if node.type == "BSDF_PRINCIPLED":
                    inp = node.inputs.get("Base Color")
                    if inp is not None:
                        inp.default_value = rgba
                    break
    except Exception:
        pass


def _assign_material(obj, name):
    import bpy
    data = getattr(obj, "data", None)
    if data is None or not hasattr(data, "materials"):
        return
    mat = bpy.data.materials.get(name) or bpy.data.materials.new(name=name)
    try:
        mat.use_nodes = True
    except Exception:
        pass
    data.materials.clear()
    data.materials.append(mat)


def _material_color(obj):
    data = getattr(obj, "data", None)
    if data is not None and hasattr(data, "materials") and len(data.materials):
        mat = data.materials[0]
        if mat is None:
            return None
        try:
            return [round(c, 4) for c in mat.diffuse_color]
        except Exception:
            return None
    if obj.type == "LIGHT":
        try:
            return [round(c, 4) for c in obj.data.color]
        except Exception:
            return None
    return None


def _get_prop(obj, key):
    import bpy
    k = str(key).lower().replace(" ", "_").replace("-", "_")
    if k in ("name", "id"):
        return obj.name
    if k == "type":
        return obj.type
    if k == "ai_type":
        return obj.get("ai_type", obj.type)
    if k in ("x", "location_x"):
        return round(obj.location.x, 6)
    if k in ("y", "location_y"):
        return round(obj.location.y, 6)
    if k in ("z", "location_z"):
        return round(obj.location.z, 6)
    if k in ("location", "position", "pos"):
        return _j(obj.location)
    if k in ("rotation", "rotation_deg", "rotation_euler"):
        return [round(math.degrees(a), 3) for a in obj.rotation_euler]
    if k in ("rotation_rad", "rotation_radians"):
        return _j(obj.rotation_euler)
    if k == "scale":
        return _j(obj.scale)
    if k in ("width", "dimensions_x"):
        return round(obj.dimensions.x, 6)
    if k in ("depth", "dimensions_y"):
        return round(obj.dimensions.y, 6)
    if k in ("height", "dimensions_z"):
        return round(obj.dimensions.z, 6)
    if k == "dimensions":
        return _j(obj.dimensions)
    if k in ("color", "colour", "color_rgba", "base_color"):
        return _material_color(obj)
    if k in ("material", "materials"):
        data = getattr(obj, "data", None)
        if data is not None and hasattr(data, "materials"):
            return [m.name for m in data.materials if m is not None]
        return []
    if k == "parent":
        return obj.parent.name if obj.parent else None
    if k in ("visible", "visibility"):
        return (not obj.hide_viewport) and (not obj.hide_render)
    if k == "hide_render":
        return obj.hide_render
    if k == "hide_viewport":
        return obj.hide_viewport
    if k == "selected":
        try:
            return obj.select_get()
        except Exception:
            return False
    if k == "active":
        try:
            return bpy.context.view_layer.objects.active == obj
        except Exception:
            return False
    if k == "modifiers":
        return [{"name": m.name, "type": m.type} for m in obj.modifiers]
    if k == "constraints":
        return [{"name": c.name, "type": c.type} for c in obj.constraints]
    if k == "vertices":
        return len(obj.data.vertices) if obj.type == "MESH" else None
    if k in ("frame", "frame_current"):
        return bpy.context.scene.frame_current
    if hasattr(obj, k):
        try:
            return _j(getattr(obj, k))
        except Exception:
            pass
    try:
        if k in obj.keys():
            return _j(obj[k])
    except Exception:
        pass
    try:
        return _j(obj[key])
    except Exception:
        return "<unknown>"


def _apply_props(obj, props):
    changed = []
    if not isinstance(props, dict):
        return changed
    for key, value in props.items():
        k = str(key)
        kl = k.lower().replace(" ", "_").replace("-", "_")
        try:
            if kl == "name":
                continue
            if kl in ("x", "location_x", "pos_x"):
                obj.location.x = float(value)
            elif kl in ("y", "location_y", "pos_y"):
                obj.location.y = float(value)
            elif kl in ("z", "location_z", "pos_z"):
                obj.location.z = float(value)
            elif kl in ("location", "position", "pos"):
                obj.location = _vec3(value)
            elif kl in ("rotation", "rotation_deg", "rotation_euler"):
                obj.rotation_euler = tuple(math.radians(float(a)) for a in _vec3(value))
            elif kl in ("rotation_rad", "rotation_radians"):
                obj.rotation_euler = _vec3(value)
            elif kl == "rotation_x":
                obj.rotation_euler.x = math.radians(float(value))
            elif kl == "rotation_y":
                obj.rotation_euler.y = math.radians(float(value))
            elif kl == "rotation_z":
                obj.rotation_euler.z = math.radians(float(value))
            elif kl == "scale":
                if isinstance(value, (int, float)):
                    v = float(value)
                    obj.scale = (v, v, v)
                else:
                    obj.scale = _vec3(value)
            elif kl == "width":
                obj.dimensions.x = float(value)
            elif kl == "depth":
                obj.dimensions.y = float(value)
            elif kl == "height":
                obj.dimensions.z = float(value)
            elif kl == "dimensions":
                obj.dimensions = _vec3(value)
            elif kl == "size":
                v = float(value)
                obj.dimensions = (v, v, v)
            elif kl == "radius":
                v = float(value) * 2.0
                obj.dimensions = (v, v, v)
            elif kl in ("color", "colour", "color_rgba", "base_color"):
                rg = _color(value)
                if rg is None:
                    raise ValueError("bad color " + str(value))
                _set_color(obj, rg)
            elif kl in ("material", "material_name"):
                _assign_material(obj, str(value))
            elif kl == "parent":
                obj.parent = _find(value) if value else None
            elif kl in ("visible", "visibility"):
                vis = bool(value)
                obj.hide_viewport = not vis
                obj.hide_render = not vis
                try:
                    obj.hide_set(not vis)
                except Exception:
                    pass
            elif kl == "hide_render":
                obj.hide_render = bool(value)
            elif kl == "hide_viewport":
                obj.hide_viewport = bool(value)
            elif kl == "smooth" and obj.type == "MESH":
                for p in obj.data.polygons:
                    p.use_smooth = bool(value)
            elif kl == "lens" and obj.type == "CAMERA":
                obj.data.lens = float(value)
            elif kl == "energy" and obj.type == "LIGHT":
                obj.data.energy = float(value)
            elif kl == "light_type" and obj.type == "LIGHT":
                obj.data.type = str(value).upper()
            elif kl in ("text", "body") and obj.type == "FONT":
                obj.data.body = str(value)
            elif kl == "text_body":
                if obj.type == "FONT":
                    obj.data.body = str(value)
            elif kl == "custom":
                if isinstance(value, dict):
                    for ck, cv in value.items():
                        obj[str(ck)] = cv
            else:
                try:
                    setattr(obj, k, value)
                except Exception:
                    obj[k] = value
            changed.append(k)
        except Exception as ex:
            changed.append("%s(ERROR: %s)" % (k, ex))
    return changed


def _obj_full(obj, only=None):
    if only:
        return {p: _get_prop(obj, p) for p in only}
    return {
        "name": obj.name,
        "type": obj.type,
        "ai_type": obj.get("ai_type", obj.type),
        "location": _j(obj.location),
        "rotation_deg": [round(math.degrees(a), 3) for a in obj.rotation_euler],
        "scale": _j(obj.scale),
        "dimensions": _j(obj.dimensions),
        "materials": [m.name for m in getattr(obj.data, "materials", []) if m is not None]
        if getattr(obj, "data", None) is not None and hasattr(obj.data, "materials") else [],
        "color": _material_color(obj),
        "parent": obj.parent.name if obj.parent else None,
        "hidden": bool(obj.hide_render or obj.hide_viewport),
        "selected": _get_prop(obj, "selected"),
        "active": _get_prop(obj, "active"),
        "modifiers": [m.name for m in obj.modifiers],
        "constraints": [c.name for c in obj.constraints],
        "vertices": len(obj.data.vertices) if obj.type == "MESH" else None,
    }


def _obj_brief(obj):
    loc = _j(obj.location)
    rot = [round(math.degrees(a), 1) for a in obj.rotation_euler]
    dim = [round(float(v), 3) for v in obj.dimensions]
    return "%s [%s] loc=%s rot=%s dims=%s" % (
        obj.name, obj.get("ai_type", obj.type), loc, rot, dim)


def _scene_summary(sc):
    import bpy
    r = sc.render
    cam = sc.camera.name if sc.camera else None
    world = None
    if sc.world:
        try:
            world = [round(c, 4) for c in sc.world.color]
        except Exception:
            world = None
    return {
        "name": sc.name,
        "objects": len(sc.objects),
        "camera": cam,
        "engine": r.engine,
        "resolution": [r.resolution_x, r.resolution_y, r.resolution_percentage],
        "fps": r.fps,
        "frame": sc.frame_current,
        "frame_range": [sc.frame_start, sc.frame_end],
        "world_color": world,
        "unit_scale": sc.unit_settings.scale_length,
        "gravity": _j(getattr(sc, "gravity", None)),
        "active": bool(getattr(bpy.context, "scene", None) == sc),
    }


_GUIDE = {
    "overview": (
        "Blender 5.3 Android remote control (aliases of the Nebulon tool names).\n"
        "This IS Blender, not Nebulon Engine. Coordinates are meters, X right, Y depth, Z up.\n"
        "The open .blend file is the project. Use status first. Call read_docs with a topic.\n"
        "Tools: status, project_info, scene_dump, get_elements, scenes, elements, files, editor,\n"
        "events (arbitrary Python in the 'java' field!), screenshot, variables, joints, build,\n"
        "import_asset, create_image, physics_info, layout_check, game_state; read_docs for help.\n"
        "To do ANYTHING not covered by a tool, run Python: events {\"ops\":[{\"op\":\"set\","
        "\"event\":\"script\",\"java\":\"import bpy\\nprint(len(bpy.data.objects))\"}]}."),
    "elements": (
        "elements ops in one call: add, set, delete, duplicate, rename, select, order.\n"
        "add types: CUBE/BOX, SPHERE, ICO_SPHERE, PLANE, CIRCLE, CYLINDER, CONE, TORUS, MONKEY,\n"
        "EMPTY, CAMERA, LIGHT (props.light_type SUN/POINT/SPOT/AREA), TEXT, MODEL (props.path).\n"
        "props: name, x,y,z or location:[x,y,z], rotation:[rx,ry,rz] DEGREES, scale, width (X),\n"
        "depth (Y), height (Z), dimensions:[x,y,z], size, radius, color '#RRGGBB' or [r,g,b,a],\n"
        "material 'Name', parent 'Name', visible true/false, hide_render, smooth, lens, energy,\n"
        "text (for TEXT). Custom props go under custom:{key:value}.\n"
        "set: {op:'set', name:'Cube', props:{location:[1,2,3], color:'#ff0000'}}.\n"
        "delete/duplicate/rename take name (+ new_name). select takes name. Batch everything."),
    "scenes": (
        "scenes action list|open|create|rename|copy|delete|configure. create takes name and\n"
        "type:'3D' (ground plane, cube, sun, camera) or '2D' (ortho camera + plane). configure\n"
        "accepts resolution_x/y, logicWidth/logicHeight, orientation landscape|portrait, engine\n"
        "(EEVEE|WORKBENCH|CYCLES), sceneColor, frame_start/end, fps, camera, gravity."),
    "files": (
        "files ops: list, read, search, edit, write, delete, move, copy, mkdir. Paths are relative\n"
        "to the open .blend folder (or absolute). read {path, from_line, to_line}. search {path,\n"
        "pattern, regex, context, max}. edit {path, edits:[{old,new,all}]} (exact matches, applied\n"
        "atomically). write {path, content}. delete/mkdir/move(to)/copy(to)."),
    "events": (
        "events ops: set, edit, get, delete, list. In Blender there are no Nebulon blocks:\n"
        "the 'java' field (or code/python) is executed as PYTHON with bpy, scene, obj, math in\n"
        "scope. Example: {op:'set', scope:'scene', event:'script', java:'print(len(bpy.data.objects))'}.\n"
        "stdout/stderr is returned. Text blocks are saved as bpy.data.texts 'AI_...'.\n"
        "Events named OnStep/OnUpdate/onFrameChange run every frame via bpy.app.handlers.\n"
        "This is the universal escape hatch: bpy has complete control over Blender."),
    "screenshot": (
        "screenshot {target:'scene', max_width:512} renders the active scene camera to PNG and\n"
        "returns the image to the AI plus a text summary. It temporarily resizes render settings,\n"
        "restores them afterwards, and auto-creates a camera if the scene has none. Use it to SEE\n"
        "your work. editor {action:'save'} saves the .blend (to /sdcard/Download/Blender/untitled.blend\n"
        "if never saved). build checks AI text scripts for Python syntax errors."),
    "editor": (
        "editor actions: save, undo, redo, select (name), open_scene (name), focus (name, selects),\n"
        "center, camera, set_tool. select uses the object name. save writes the .blend file."),
    "variables": (
        "variables ops add/set/delete/list on scene custom properties (stored as 'var_<name>').\n"
        "game_state returns object transforms/visibility/custom vars of the scene."),
    "joints": (
        "joints ops add/set/delete/list. bodyA/bodyB object names. type 'parent' parents bodyA to\n"
        "bodyB; other types become Constraints on bodyA (COPY_ROTATION, TRACK_TO, ...)."),
}


def _read_docs(args):
    topic = str(args.get("topic") or "").strip().lower()
    search = str(args.get("search") or "").strip().lower()
    section = str(args.get("section") or "").strip().lower()
    if search:
        hits = []
        for k, v in _GUIDE.items():
            if search in v.lower() or search in k:
                hits.append(k + ":\n" + v)
        return "\n\n".join(hits) if hits else "No docs match '%s'. Topics: %s" % (search, ", ".join(_GUIDE))
    if not topic:
        return "Blender remote guide topics: " + ", ".join(_GUIDE) + "\nCall read_docs {topic:'overview'} first."
    topics = [t.strip() for t in re.split(r"[,\s]+", topic) if t.strip()]
    out = []
    for t in topics:
        if t in _GUIDE:
            v = _GUIDE[t]
            if section:
                lines = [l for l in v.splitlines() if section in l.lower()]
                v = "\n".join(lines) if lines else v
            out.append(t + ":\n" + v)
        elif t in ("blocks", "ui", "assets", "recipes", "pitfalls"):
            out.append("Topic '" + t + "' is Nebulon-specific; in Blender use events with java=Python, "
                       "files and elements. Call read_docs {topic:'overview'}.")
        else:
            out.append("Unknown topic '" + t + "'. Topics: " + ", ".join(_GUIDE))
    return "\n\n".join(out)


def _cmd_status(args):
    import bpy
    sc = _scene()
    filepath = bpy.data.filepath or ""
    active = None
    selected = []
    try:
        active = bpy.context.view_layer.objects.active.name
        selected = [o.name for o in bpy.context.selected_objects]
    except Exception:
        pass
    mode = "OBJECT"
    try:
        if bpy.context.object is not None:
            mode = bpy.context.object.mode
    except Exception:
        pass
    data = {
        "app": "Blender Android " + bpy.app.version_string,
        "connected": True,
        "note": "Blender, not Nebulon. Tool names are aliases. Call read_docs {topic:'overview'}; "
                "use events with java=<Python code> for any bpy operation.",
        "file": filepath or "(unsaved)",
        "scenes": [s.name for s in bpy.data.scenes],
        "scene": sc.name if sc else None,
        "scene_info": _scene_summary(sc) if sc else None,
        "object_count": len(bpy.data.objects),
        "materials": len(bpy.data.materials),
        "images": len(bpy.data.images),
        "active": active,
        "selected": selected,
        "mode": mode,
        "frame": sc.frame_current if sc else 0,
    }
    return _ok(_json(data))


def _cmd_project_info(args):
    import bpy
    sc = _scene()
    by_type = {}
    for o in bpy.data.objects:
        by_type[o.type] = by_type.get(o.type, 0) + 1
    filepath = bpy.data.filepath or ""
    size = os.path.getsize(filepath) if filepath and os.path.isfile(filepath) else 0
    data = {
        "file": filepath or "(unsaved)",
        "file_size": size,
        "blender": bpy.app.version_string,
        "scenes": [dict(_scene_summary(s), name=s.name) for s in bpy.data.scenes],
        "current_scene": sc.name if sc else None,
        "objects": len(bpy.data.objects),
        "objects_by_type": by_type,
        "collections": [c.name for c in bpy.data.collections],
        "materials": [m.name for m in bpy.data.materials][:200],
        "worlds": [w.name for w in bpy.data.worlds],
        "cameras": [c.name for c in bpy.data.cameras],
        "lights": [l.name for l in bpy.data.lights],
        "images": [{"name": i.name, "filepath": i.filepath, "packed": bool(i.packed_file)}
                   for i in bpy.data.images][:100],
        "texts": [t.name for t in bpy.data.texts],
        "actions": [a.name for a in bpy.data.actions][:100],
        "render": {
            "engine": sc.render.engine, "resolution": [sc.render.resolution_x, sc.render.resolution_y],
            "fps": sc.render.fps, "frame": sc.frame_current,
            "frame_start": sc.frame_start, "frame_end": sc.frame_end,
        } if sc else None,
    }
    return _ok(_json(data))


def _cmd_scene_dump(args):
    import bpy
    sc = _scene(args.get("scene"))
    if sc is None:
        return _err("no such scene")
    brief = bool(args.get("brief"))
    objs = sorted(sc.objects, key=lambda o: o.name)
    limit = 350
    if brief:
        items = [_obj_brief(o) for o in objs[:limit]]
    else:
        items = [_obj_full(o) for o in objs[:limit]]
    data = {
        "scene": sc.name,
        "summary": _scene_summary(sc),
        "total_objects": len(objs),
        "truncated": len(objs) > limit,
        "elements": items,
    }
    return _ok(_json(data))


def _cmd_get_elements(args):
    sc = _scene(args.get("scene"))
    if sc is None:
        return _err("no such scene")
    names = args.get("names")
    typ = args.get("type")
    props = args.get("props")
    full = bool(args.get("full"))
    objs = []
    if names:
        wanted = list(names) if isinstance(names, (list, tuple)) else [names]
        for n in wanted:
            o = _find(n)
            if o is not None:
                objs.append(o)
    else:
        objs = list(sc.objects)
    if typ:
        tl = str(typ).lower()
        objs = [o for o in objs if o.type.lower() == tl or o.get("ai_type", "").lower() == tl]
    out = []
    for o in objs[:350]:
        if props:
            out.append(_obj_full(o, only=list(props)))
        else:
            out.append(_obj_full(o))
    data = {"scene": sc.name, "count": len(out), "elements": out}
    if not full and not props:
        data["note"] = "full:true or props:[...] for extra properties"
    return _ok(_json(data))


def _ensure_object_mode():
    import bpy
    try:
        if bpy.context.object is not None and bpy.context.object.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
    except Exception:
        pass


def _add_element(op, sc):
    import bpy
    typ = str(op.get("type") or op.get("element_type") or "CUBE").upper().strip()
    props = dict(op.get("props") or {})
    name = op.get("name") or props.get("name")
    props.pop("name", None)
    loc = (float(props.get("x", 0.0) or 0.0), float(props.get("y", 0.0) or 0.0),
           float(props.get("z", 0.0) or 0.0))
    if "location" in props:
        loc = _vec3(props["location"])
    size = float(props.get("size", 1.0) or 1.0)
    _activate(sc)
    _ensure_object_mode()
    created = []
    if typ in ("MODEL", "IMPORT", "GLB", "GLTF", "OBJ", "FBX", "STL", "PLY"):
        path = props.get("path") or props.get("file") or op.get("path")
        if not path:
            raise ValueError("MODEL add needs props.path")
        path = _resolve_path(path)
        ext = os.path.splitext(path)[1].lower()
        before = set(bpy.data.objects)
        if ext in (".glb", ".gltf"):
            bpy.ops.import_scene.gltf(filepath=path)
        elif ext == ".obj":
            bpy.ops.wm.obj_import(filepath=path)
        elif ext == ".fbx":
            bpy.ops.import_scene.fbx(filepath=path)
        elif ext == ".stl":
            bpy.ops.wm.stl_import(filepath=path)
        elif ext == ".ply":
            bpy.ops.wm.ply_import(filepath=path)
        else:
            raise ValueError("unsupported model format " + ext)
        created = [o for o in bpy.data.objects if o not in before]
        for o in created:
            o["ai_type"] = "MODEL"
            if o.name in sc.collection.objects:
                pass
        if name and created:
            created[0].name = str(name)
        for pkey, pval in props.items():
            if pkey not in ("path", "file"):
                for o in created:
                    _apply_props(o, {pkey: pval})
        return {"op": "add", "type": typ, "names": [o.name for o in created],
                "location": _j(created[0].location) if created else None}
    if typ in ("BOX", "CUBE"):
        bpy.ops.mesh.primitive_cube_add(size=size, location=loc)
        kind = "CUBE"
    elif typ in ("SPHERE", "UV_SPHERE", "BALL"):
        bpy.ops.mesh.primitive_uv_sphere_add(radius=float(props.get("radius", 1.0)),
                                             segments=int(props.get("segments", 32)),
                                             ring_count=int(props.get("rings", 16)), location=loc)
        kind = "SPHERE"
    elif typ in ("ICO_SPHERE", "ICOSPHERE"):
        bpy.ops.mesh.primitive_ico_sphere_add(radius=float(props.get("radius", 1.0)),
                                              subdivisions=int(props.get("subdivisions", 2)), location=loc)
        kind = "ICO_SPHERE"
    elif typ in ("PLANE", "GROUND"):
        bpy.ops.mesh.primitive_plane_add(size=size, location=loc)
        kind = "PLANE"
    elif typ in ("CIRCLE",):
        bpy.ops.mesh.primitive_circle_add(radius=float(props.get("radius", 1.0)),
                                          vertices=int(props.get("vertices", 32)), fill_type="NGON", location=loc)
        kind = "CIRCLE"
    elif typ in ("CYLINDER",):
        bpy.ops.mesh.primitive_cylinder_add(radius=float(props.get("radius", 1.0)),
                                            depth=float(props.get("depth", 2.0)),
                                            vertices=int(props.get("vertices", 32)), location=loc)
        kind = "CYLINDER"
    elif typ in ("CONE",):
        bpy.ops.mesh.primitive_cone_add(radius1=float(props.get("radius", 1.0)),
                                        radius2=float(props.get("radius2", 0.0)),
                                        depth=float(props.get("depth", 2.0)), location=loc)
        kind = "CONE"
    elif typ in ("TORUS", "DONUT"):
        bpy.ops.mesh.primitive_torus_add(major_radius=float(props.get("major_radius", 1.0)),
                                         minor_radius=float(props.get("minor_radius", 0.25)),
                                         location=loc)
        kind = "TORUS"
    elif typ in ("MONKEY", "SUZANNE"):
        bpy.ops.mesh.primitive_monkey_add(size=size, location=loc)
        kind = "MONKEY"
    elif typ in ("EMPTY",):
        bpy.ops.object.empty_add(type=str(props.get("empty_type", "PLAIN_AXES")).upper(), location=loc)
        kind = "EMPTY"
    elif typ in ("CAMERA",):
        bpy.ops.object.camera_add(location=loc)
        kind = "CAMERA"
    elif typ in ("LIGHT", "SUN", "POINT", "SPOT", "AREA"):
        lt = typ if typ in ("SUN", "POINT", "SPOT", "AREA") else str(props.get("light_type", "POINT")).upper()
        if lt not in ("SUN", "POINT", "SPOT", "AREA"):
            lt = "POINT"
        bpy.ops.object.light_add(type=lt, location=loc)
        kind = "LIGHT"
    elif typ in ("TEXT", "FONT", "LABEL"):
        bpy.ops.object.text_add(location=loc)
        kind = "TEXT"
    else:
        raise ValueError("unknown element type '%s' (use CUBE, SPHERE, PLANE, CYLINDER, CONE, TORUS, "
                         "MONKEY, EMPTY, CAMERA, LIGHT, TEXT, MODEL)" % typ)
    obj = getattr(bpy.context, "object", None)
    if obj is None:
        raise RuntimeError("Blender did not create an object")
    if name:
        obj.name = str(name)
        try:
            if obj.data is not None and obj.data.name == obj.name:
                pass
        except Exception:
            pass
    obj["ai_type"] = kind
    if typ == "TEXT" and "text" not in props and "body" not in props:
        props["body"] = "Text"
    _apply_props(obj, props)
    if kind == "CAMERA":
        try:
            if sc.camera is None:
                sc.camera = obj
        except Exception:
            pass
    if op.get("parent"):
        p = _find(op.get("parent"))
        if p is not None:
            obj.parent = p
    return {"op": "add", "name": obj.name, "type": kind}


def _cmd_elements(args):
    import bpy
    sc = _scene(args.get("scene"))
    if sc is None:
        return _err("no such scene")
    ops = args.get("ops")
    if not isinstance(ops, list):
        return _err("ops must be a list")
    results = []
    for op in ops:
        if not isinstance(op, dict):
            continue
        action = str(op.get("op") or "").lower()
        try:
            if action == "add":
                results.append(_add_element(op, sc))
            elif action == "set":
                obj = _find(op.get("name"))
                if obj is None:
                    results.append({"op": "set", "error": "object not found: %s" % op.get("name")})
                    continue
                props = dict(op.get("props") or {})
                new_name = props.pop("name", None) or op.get("new_name")
                changed = _apply_props(obj, props)
                if new_name:
                    obj.name = str(new_name)
                results.append({"op": "set", "name": obj.name, "changed": changed})
            elif action == "delete":
                names = []
                if op.get("name"):
                    names.append(op.get("name"))
                if isinstance(op.get("names"), list):
                    names.extend(op.get("names"))
                deleted = []
                for n in names:
                    obj = _find(n)
                    if obj is None:
                        results.append({"op": "delete", "name": n, "error": "not found"})
                        continue
                    deleted.append(obj.name)
                    data = obj.data
                    bpy.data.objects.remove(obj, do_unlink=True)
                    try:
                        if data is not None and data.users == 0 and hasattr(data, "name"):
                            if isinstance(data, bpy.types.Mesh):
                                bpy.data.meshes.remove(data)
                            elif isinstance(data, bpy.types.Light):
                                bpy.data.lights.remove(data)
                            elif isinstance(data, bpy.types.Camera):
                                bpy.data.cameras.remove(data)
                            elif isinstance(data, bpy.types.Curve):
                                bpy.data.curves.remove(data)
                    except Exception:
                        pass
                results.append({"op": "delete", "deleted": deleted})
            elif action == "duplicate":
                obj = _find(op.get("name"))
                if obj is None:
                    results.append({"op": "duplicate", "error": "object not found: %s" % op.get("name")})
                    continue
                new = obj.copy()
                if obj.data is not None and hasattr(obj.data, "copy"):
                    new.data = obj.data.copy()
                new.name = str(op.get("new_name") or (obj.name + "_copy"))
                coll = obj.users_collection[0] if obj.users_collection else sc.collection
                coll.objects.link(new)
                if op.get("props"):
                    _apply_props(new, op.get("props"))
                results.append({"op": "duplicate", "from": obj.name, "name": new.name})
            elif action == "rename":
                obj = _find(op.get("name"))
                if obj is None:
                    results.append({"op": "rename", "error": "not found: %s" % op.get("name")})
                    continue
                old = obj.name
                obj.name = str(op.get("new_name") or op.get("name"))
                results.append({"op": "rename", "from": old, "name": obj.name})
            elif action == "select":
                obj = _find(op.get("name"))
                if obj is None:
                    results.append({"op": "select", "error": "not found: %s" % op.get("name")})
                    continue
                if op.get("deselect"):
                    for o in bpy.context.view_layer.objects:
                        try:
                            o.select_set(False)
                        except Exception:
                            pass
                try:
                    obj.select_set(True)
                    bpy.context.view_layer.objects.active = obj
                except Exception as ex:
                    results.append({"op": "select", "name": obj.name, "warning": str(ex)})
                    continue
                results.append({"op": "select", "name": obj.name})
            elif action == "order":
                results.append({"op": "order", "note": "Blender has no z order; use collections/camera"})
            else:
                results.append({"op": action, "error": "unknown op"})
        except Exception as ex:
            results.append({"op": action, "error": str(ex), "detail": traceback.format_exc(limit=2)})
    return _ok(_json({"scene": sc.name, "results": results}))


def _cmd_scenes(args):
    import bpy
    action = str(args.get("action") or "list").lower()
    try:
        if action == "list":
            cur = _scene()
            return _ok(_json({"scenes": [dict(_scene_summary(s), active=(s == cur))
                                         for s in bpy.data.scenes], "current": cur.name if cur else None}))
        if action == "open":
            sc = _scene(args.get("name"))
            if sc is None or (args.get("name") and sc.name != str(args.get("name"))):
                return _err("scene not found: %s" % args.get("name"))
            _activate(sc)
            return _ok(_json({"opened": sc.name, "summary": _scene_summary(sc)}))
        if action == "create":
            name = str(args.get("name") or ("Scene_%d" % (len(bpy.data.scenes) + 1)))
            if bpy.data.scenes.get(name):
                return _err("scene already exists: " + name)
            sc = bpy.data.scenes.new(name)
            _activate(sc)
            try:
                win = bpy.context.window
                if win is not None:
                    win.scene = sc
            except Exception:
                pass
            kind = str(args.get("type") or "3D").upper()
            bpy.context.window_manager  # touch context
            try:
                if kind == "2D":
                    bpy.ops.object.camera_add(location=(0.0, -10.0, 0.0))
                    cam = bpy.context.object
                    cam.name = "Camera"
                    cam.data.type = "ORTHO"
                    cam.data.ortho_scale = 10.0
                    sc.camera = cam
                    bpy.ops.mesh.primitive_plane_add(size=10.0, location=(0, 0, 0))
                    bpy.context.object.name = "Ground"
                    bpy.ops.object.light_add(type="SUN", location=(4, -4, 6))
                else:
                    bpy.ops.mesh.primitive_plane_add(size=10.0, location=(0, 0, 0))
                    bpy.context.object.name = "Ground"
                    bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0, 0, 0.5))
                    bpy.context.object.name = "Cube"
                    bpy.ops.object.light_add(type="SUN", location=(4, -4, 8))
                    bpy.ops.object.camera_add(location=(7.0, -7.0, 5.0))
                    cam = bpy.context.object
                    cam.name = "Camera"
                    _look_at(cam, (0, 0, 0.5))
                    sc.camera = cam
            except Exception as ex:
                print("[AI] default scene content:", ex)
            return _ok(_json({"created": sc.name, "summary": _scene_summary(sc)}))
        if action == "rename":
            sc = _scene(args.get("name"))
            if sc is None:
                return _err("scene not found")
            old = sc.name
            sc.name = str(args.get("new_name") or old)
            return _ok(_json({"renamed": old, "to": sc.name}))
        if action == "copy":
            sc = _scene(args.get("name"))
            if sc is None:
                return _err("scene not found")
            new = sc.copy()
            new.name = str(args.get("new_name") or (sc.name + "_copy"))
            return _ok(_json({"copied": sc.name, "to": new.name}))
        if action == "delete":
            sc = _scene(args.get("name"))
            if sc is None:
                return _err("scene not found")
            if len(bpy.data.scenes) <= 1:
                return _err("cannot delete the only scene")
            name = sc.name
            bpy.data.scenes.remove(sc)
            return _ok(_json({"deleted": name}))
        if action == "configure":
            sc = _scene(args.get("name"))
            if sc is None:
                return _err("scene not found")
            cfg = dict(args.get("config") or {})
            for k, v in args.items():
                if k not in ("action", "name", "config") and k not in cfg:
                    cfg[k] = v
            applied = {}
            for key, value in cfg.items():
                kl = str(key).lower().replace(" ", "_")
                try:
                    if kl in ("resx", "resolution_x", "logicwidth", "width"):
                        sc.render.resolution_x = int(float(value)); applied[key] = value
                    elif kl in ("resy", "resolution_y", "logicheight", "height"):
                        sc.render.resolution_y = int(float(value)); applied[key] = value
                    elif kl == "orientation":
                        if str(value).lower() == "portrait" and sc.render.resolution_x > sc.render.resolution_y:
                            sc.render.resolution_x, sc.render.resolution_y = sc.render.resolution_y, sc.render.resolution_x
                        elif str(value).lower() == "landscape" and sc.render.resolution_y > sc.render.resolution_x:
                            sc.render.resolution_x, sc.render.resolution_y = sc.render.resolution_y, sc.render.resolution_x
                        applied[key] = value
                    elif kl in ("engine", "render_engine", "render_mode"):
                        _set_engine(sc, str(value)); applied[key] = sc.render.engine
                    elif kl in ("scenecolor", "background", "world_color"):
                        rg = _color(value) or (0.05, 0.05, 0.05, 1.0)
                        if sc.world is None:
                            sc.world = bpy.data.worlds.new("World")
                        sc.world.color = rg[:3]
                        applied[key] = value
                    elif kl in ("ambient_light",):
                        if sc.world is None:
                            sc.world = bpy.data.worlds.new("World")
                        rg = _color(value) or (1, 1, 1, 1)
                        sc.world.color = rg[:3]
                        applied[key] = value
                    elif kl == "fps":
                        sc.render.fps = int(float(value)); applied[key] = sc.render.fps
                    elif kl == "frame_start":
                        sc.frame_start = int(float(value)); applied[key] = sc.frame_start
                    elif kl == "frame_end":
                        sc.frame_end = int(float(value)); applied[key] = sc.frame_end
                    elif kl == "camera":
                        cam = _find(value)
                        if cam is not None:
                            sc.camera = cam; applied[key] = cam.name
                    elif kl == "unit_scale":
                        sc.unit_settings.scale_length = float(value); applied[key] = value
                    elif kl in ("gravity", "gravity_y"):
                        if hasattr(sc, "gravity"):
                            g = _vec3(sc.gravity)
                            setattr(sc, "gravity", (g[0], g[1], float(value)))
                        sc["Gravity Y"] = float(value)
                        applied[key] = value
                    elif kl == "film_transparent":
                        sc.render.film_transparent = bool(value); applied[key] = bool(value)
                    else:
                        sc[str(key)] = value
                        applied[key] = value
                except Exception as ex:
                    applied[key] = "ERROR: " + str(ex)
            return _ok(_json({"scene": sc.name, "applied": applied, "summary": _scene_summary(sc)}))
        return _err("unknown action: " + action)
    except Exception as ex:
        return _err(str(ex) + "\n" + traceback.format_exc(limit=3))


def _set_engine(sc, name):
    n = str(name).upper().strip()
    mapping = {
        "EEVEE": ["BLENDER_EEVEE_NEXT", "BLENDER_EEVEE"],
        "BLENDER_EEVEE": ["BLENDER_EEVEE_NEXT", "BLENDER_EEVEE"],
        "BLENDER_EEVEE_NEXT": ["BLENDER_EEVEE_NEXT", "BLENDER_EEVEE"],
        "WORKBENCH": ["BLENDER_WORKBENCH"],
        "BLENDER_WORKBENCH": ["BLENDER_WORKBENCH"],
        "CYCLES": ["CYCLES"],
    }
    last = None
    for cand in mapping.get(n, [n]):
        try:
            sc.render.engine = cand
            return cand
        except Exception as ex:
            last = ex
    raise ValueError("cannot set engine %s: %s" % (name, last))


def _coerce(value, typ):
    t = str(typ or "").lower()
    if t in ("int", "integer"):
        return int(float(value))
    if t in ("float", "number", "double"):
        return float(value)
    if t in ("bool", "boolean"):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if t in ("string", "str"):
        return str(value)
    return value


def _cmd_variables(args):
    import bpy
    sc = _scene(args.get("scene"))
    if sc is None:
        return _err("no such scene")
    ops = args.get("ops") or []
    results = []
    prefix = "var_"
    for op in ops:
        action = str(op.get("op") or "").lower()
        name = str(op.get("name") or "")
        key = prefix + name
        try:
            if action == "add" or action == "set":
                val = _coerce(op.get("value"), op.get("type"))
                if action == "add" and key in sc:
                    results.append({"op": action, "name": name, "error": "exists"})
                    continue
                sc[key] = val
                results.append({"op": action, "name": name, "value": _j(val)})
            elif action == "delete":
                if key in sc:
                    del sc[key]
                results.append({"op": "delete", "name": name})
            elif action == "list":
                results.append({k[len(prefix):]: _j(v) for k, v in sc.items() if str(k).startswith(prefix)})
            else:
                results.append({"op": action, "error": "unknown op"})
        except Exception as ex:
            results.append({"op": action, "name": name, "error": str(ex)})
    return _ok(_json({"scene": sc.name, "variables": results}))


def _cmd_joints(args):
    import bpy
    sc = _scene(args.get("scene"))
    if sc is None:
        return _err("no such scene")
    ops = args.get("ops") or []
    results = []
    for op in ops:
        action = str(op.get("op") or "").lower()
        try:
            if action == "list":
                joints = []
                for o in sc.objects:
                    if o.parent:
                        joints.append({"type": "parent", "bodyA": o.name, "bodyB": o.parent.name})
                    for c in o.constraints:
                        joints.append({"type": c.type, "name": c.name, "bodyA": o.name})
                results.append({"op": "list", "joints": joints})
            elif action == "add":
                a = _find(op.get("bodyA"))
                b = _find(op.get("bodyB"))
                if a is None or b is None:
                    results.append({"op": "add", "error": "bodyA/bodyB not found"})
                    continue
                jt = str(op.get("type") or "parent").lower()
                if jt in ("parent", "child", "weld", "fixed"):
                    mw = a.matrix_world.copy()
                    a.parent = b
                    a.matrix_parent_inverse = b.matrix_world.inverted()
                    a.matrix_world = mw
                else:
                    con = a.constraints.new(jt.upper())
                    if op.get("name"):
                        con.name = str(op.get("name"))
                    if b is not None and hasattr(con, "target"):
                        con.target = b
                results.append({"op": "add", "type": jt, "bodyA": a.name, "bodyB": b.name})
            elif action == "delete":
                a = _find(op.get("bodyA"))
                if a is None:
                    results.append({"op": "delete", "error": "bodyA not found"})
                    continue
                if op.get("name"):
                    c = a.constraints.get(op.get("name"))
                    if c is not None:
                        a.constraints.remove(c)
                else:
                    a.parent = None
                    for c in list(a.constraints):
                        a.constraints.remove(c)
                results.append({"op": "delete", "bodyA": a.name})
            elif action == "set":
                a = _find(op.get("bodyA"))
                props = op.get("props") or {}
                if a is None:
                    results.append({"op": "set", "error": "bodyA not found"})
                    continue
                if "name" in op:
                    c = a.constraints.get(op.get("name"))
                    if c is not None:
                        for pk, pv in props.items():
                            try:
                                setattr(c, pk, pv)
                            except Exception:
                                pass
                results.append({"op": "set", "bodyA": a.name})
            else:
                results.append({"op": action, "error": "unknown op"})
        except Exception as ex:
            results.append({"op": action, "error": str(ex)})
    return _ok(_json({"scene": sc.name, "results": results}))


def _project_root():
    import bpy
    fp = bpy.data.filepath
    if fp:
        return os.path.dirname(os.path.abspath(fp))
    out = os.environ.get("BLENDER_ANDROID_OUTPUT_DIR") or "/sdcard/Download/Blender"
    try:
        os.makedirs(out, exist_ok=True)
    except Exception:
        pass
    return out


def _resolve_path(path):
    if path is None:
        return None
    p = os.path.expanduser(str(path))
    if os.path.isabs(p):
        return os.path.normpath(p)
    return os.path.normpath(os.path.join(_project_root(), p))


def _cmd_files(args):
    ops = args.get("ops") or []
    if not isinstance(ops, list):
        return _err("ops must be a list")
    results = []
    for op in ops:
        action = str(op.get("op") or "").lower()
        try:
            path = _resolve_path(op.get("path"))
            if action == "list":
                if not path or not os.path.isdir(path):
                    results.append({"op": "list", "path": path, "error": "not a directory"})
                    continue
                entries = []
                for name in sorted(os.listdir(path))[:400]:
                    full = os.path.join(path, name)
                    try:
                        st = os.stat(full)
                        entries.append({"name": name, "type": "dir" if os.path.isdir(full) else "file",
                                        "size": st.st_size})
                    except Exception:
                        entries.append({"name": name, "type": "unknown"})
                results.append({"op": "list", "path": path, "entries": entries})
            elif action == "read":
                if not os.path.isfile(path):
                    results.append({"op": "read", "path": path, "error": "file not found"})
                    continue
                with open(path, "rb") as f:
                    raw = f.read()
                if b"\x00" in raw[:4096]:
                    results.append({"op": "read", "path": path, "error": "binary file",
                                    "size": len(raw)})
                    continue
                lines = raw.decode("utf-8", errors="replace").splitlines()
                start = max(1, int(op.get("from_line") or 1))
                end = int(op.get("to_line") or (start + 199))
                end = min(len(lines), start + 399, end)
                text = "\n".join("%d: %s" % (i, lines[i - 1]) for i in range(start, end + 1))
                results.append({"op": "read", "path": path, "total_lines": len(lines),
                                "from_line": start, "to_line": end, "content": text})
            elif action == "search":
                pattern = str(op.get("pattern") or "")
                if not pattern:
                    results.append({"op": "search", "error": "pattern required"})
                    continue
                use_re = bool(op.get("regex"))
                rx = re.compile(pattern if use_re else re.escape(pattern))
                ctx = max(0, min(5, int(op.get("context") or 0)))
                limit = max(1, min(200, int(op.get("max") or 40)))
                roots = [path] if path and os.path.exists(path) else [_project_root()]
                matches = []
                files_checked = 0
                for root in roots:
                    if os.path.isfile(root):
                        filelist = [root]
                    else:
                        filelist = []
                        for dp, dns, fns in os.walk(root):
                            dns[:] = [d for d in dns if d not in (".git", "__pycache__", "node_modules")]
                            for fn in fns:
                                filelist.append(os.path.join(dp, fn))
                                if len(filelist) > 3000:
                                    break
                            if len(filelist) > 3000:
                                break
                    for fp in filelist:
                        if len(matches) >= limit or files_checked > 1500:
                            break
                        try:
                            if os.path.getsize(fp) > 3_000_000:
                                continue
                            with open(fp, "rb") as f:
                                raw = f.read()
                            if b"\x00" in raw[:4096]:
                                continue
                            lines = raw.decode("utf-8", errors="replace").splitlines()
                            files_checked += 1
                            for idx, line in enumerate(lines, 1):
                                if rx.search(line):
                                    item = {"path": fp, "line": idx, "text": line[:500]}
                                    if ctx:
                                        lo = max(0, idx - 1 - ctx)
                                        hi = min(len(lines), idx + ctx)
                                        item["context"] = ["%d: %s" % (i + 1, lines[i][:500])
                                                           for i in range(lo, hi)]
                                    matches.append(item)
                                    if len(matches) >= limit:
                                        break
                        except Exception:
                            continue
                results.append({"op": "search", "count": len(matches), "matches": matches})
            elif action == "write":
                if not path:
                    results.append({"op": "write", "error": "path required"})
                    continue
                parent = os.path.dirname(path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                content = op.get("content")
                if content is None:
                    content = ""
                data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
                with open(path, "wb") as f:
                    f.write(data)
                results.append({"op": "write", "path": path, "bytes": len(data)})
            elif action == "edit":
                if not os.path.isfile(path):
                    results.append({"op": "edit", "path": path, "error": "file not found"})
                    continue
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
                newtext = text
                edits = op.get("edits") or []
                counts = []
                for ed in edits:
                    old = str(ed.get("old") or "")
                    new = str(ed.get("new") or "")
                    if not old:
                        raise ValueError("empty old string in edit")
                    n = newtext.count(old)
                    if n == 0:
                        raise ValueError("old text not found: %r" % old[:80])
                    if n > 1 and not ed.get("all"):
                        raise ValueError("old text matches %d times (set all:true): %r" % (n, old[:80]))
                    newtext = newtext.replace(old, new)
                    counts.append(n)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(newtext)
                results.append({"op": "edit", "path": path, "replacements": counts})
            elif action == "delete":
                if not path or not os.path.exists(path):
                    results.append({"op": "delete", "path": path, "error": "not found"})
                    continue
                if os.path.isdir(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
                results.append({"op": "delete", "path": path, "deleted": True})
            elif action in ("move", "copy"):
                to = _resolve_path(op.get("to"))
                if not path or not to or not os.path.exists(path):
                    results.append({"op": action, "error": "source or target missing"})
                    continue
                parent = os.path.dirname(to)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                if action == "move":
                    shutil.move(path, to)
                else:
                    if os.path.isdir(path):
                        shutil.copytree(path, to)
                    else:
                        shutil.copy2(path, to)
                results.append({"op": action, "from": path, "to": to})
            elif action == "mkdir":
                if not path:
                    results.append({"op": "mkdir", "error": "path required"})
                    continue
                os.makedirs(path, exist_ok=True)
                results.append({"op": "mkdir", "path": path})
            else:
                results.append({"op": action, "error": "unknown op"})
        except Exception as ex:
            results.append({"op": action, "path": op.get("path"), "error": str(ex)})
    return _ok(_json({"root": _project_root(), "results": results}))


_FRAME_HANDLER_REGISTERED = False
_FRAME_RUNNING = False


def _sanitize(s):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(s or "script"))[:80]


def _exec_python(code, scene=None, element=None, filename="<ai>"):
    import bpy
    import io
    import contextlib
    g = {
        "__name__": "__ai__",
        "bpy": bpy,
        "scene": scene if scene is not None else _scene(),
        "obj": _find(element) if element else None,
        "math": math,
        "os": os,
        "json": json,
    }
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        exec(compile(code, filename, "exec"), g)
    return out.getvalue()


def _frame_handler(scene, depsgraph=None):
    global _FRAME_RUNNING
    if _FRAME_RUNNING:
        return
    _FRAME_RUNNING = True
    try:
        import bpy
        cur = getattr(bpy.context, "scene", None) or _scene()
        for text in list(bpy.data.texts):
            if not text.name.startswith("AI_frame_"):
                continue
            try:
                _exec_python(text.as_string(), scene=cur, filename=text.name)
            except Exception:
                traceback.print_exc()
    finally:
        _FRAME_RUNNING = False


def _ensure_frame_handler():
    global _FRAME_HANDLER_REGISTERED
    if _FRAME_HANDLER_REGISTERED:
        return
    import bpy
    try:
        bpy.app.handlers.frame_change_post.append(_frame_handler)
        _FRAME_HANDLER_REGISTERED = True
    except Exception:
        traceback.print_exc()


def _cmd_events(args):
    import bpy
    sc = _scene(args.get("scene"))
    ops = args.get("ops") or []
    if not isinstance(ops, list):
        return _err("ops must be a list")
    results = []
    for op in ops:
        action = str(op.get("op") or "set").lower()
        scope = str(op.get("scope") or "scene").lower()
        element = op.get("element")
        event = str(op.get("event") or "script")
        ev_low = event.lower().replace(" ", "").replace("_", "")
        frame_event = ev_low in ("onstep", "onupdate", "onframechange", "framechange")
        try:
            if action == "list":
                texts = []
                for t in bpy.data.texts:
                    if t.name.startswith("AI_"):
                        body = t.as_string()
                        texts.append({"name": t.name, "lines": len(body.splitlines()),
                                      "first_line": body.splitlines()[0][:120] if body.splitlines() else ""})
                results.append({"op": "list", "texts": texts})
                continue
            prefix = "AI_frame_" if frame_event else "AI_"
            base = "%s%s_%s_%s" % (prefix, _sanitize(scope), _sanitize(element or "scene"), _sanitize(event))
            if action == "set":
                code = op.get("java")
                if code is None:
                    code = op.get("code", op.get("python"))
                if code is None:
                    if op.get("blocks"):
                        results.append({"op": "set", "error": "Nebulon blocks do not exist in Blender; "
                                        "put Python code in the 'java' (or code/python) field"})
                        continue
                    code = ""
                code = str(code)
                text = bpy.data.texts.get(base)
                if text is None:
                    text = bpy.data.texts.new(base)
                else:
                    text.clear()
                text.write(code)
                output = ""
                if op.get("run", True):
                    output = _exec_python(code, scene=sc, element=element, filename=base)
                if frame_event:
                    _ensure_frame_handler()
                results.append({"op": "set", "name": text.name, "executed": bool(op.get("run", True)),
                                "per_frame": frame_event, "output": output})
            elif action == "get":
                text = bpy.data.texts.get(base)
                if text is None:
                    # return the latest matching text
                    cands = [t for t in bpy.data.texts if t.name.startswith(prefix)]
                    text = cands[-1] if cands else None
                results.append({"op": "get", "name": text.name if text else None,
                                "content": text.as_string() if text else ""})
            elif action == "edit":
                text = bpy.data.texts.get(base)
                if text is None:
                    cands = [t for t in bpy.data.texts if t.name.startswith(prefix)]
                    text = cands[-1] if cands else None
                if text is None:
                    results.append({"op": "edit", "error": "text not found"})
                    continue
                body = text.as_string()
                counts = []
                for ed in (op.get("edits") or []):
                    old = str(ed.get("old") or "")
                    new = str(ed.get("new") or "")
                    n = body.count(old)
                    if not old or n == 0 or (n > 1 and not ed.get("all")):
                        raise ValueError("edit old must match exactly once: %r (matches %d)" % (old[:60], n))
                    body = body.replace(old, new)
                    counts.append(n)
                text.clear()
                text.write(body)
                out = _exec_python(body, scene=sc, element=element, filename=text.name) if op.get("run") else ""
                results.append({"op": "edit", "name": text.name, "replacements": counts, "output": out})
            elif action == "delete":
                text = bpy.data.texts.get(base)
                if text is None:
                    cands = [t for t in bpy.data.texts if t.name.startswith(prefix)]
                    text = cands[-1] if cands else None
                if text is not None:
                    name = text.name
                    bpy.data.texts.remove(text)
                    results.append({"op": "delete", "deleted": name})
                else:
                    results.append({"op": "delete", "deleted": None})
            else:
                results.append({"op": action, "error": "unknown op"})
        except Exception as ex:
            results.append({"op": action, "error": str(ex), "detail": traceback.format_exc(limit=3)})
    return _ok(_json({"results": results}))


def _cmd_editor(args):
    import bpy
    action = str(args.get("action") or "").lower()
    sc = _scene()
    try:
        if action in ("save", "save_as"):
            fp = bpy.data.filepath
            if action == "save_as" or not fp:
                outdir = os.environ.get("BLENDER_ANDROID_OUTPUT_DIR") or "/sdcard/Download/Blender"
                os.makedirs(outdir, exist_ok=True)
                fp = _resolve_path(args.get("path") or os.path.join(outdir, args.get("name") or "untitled.blend"))
                if not fp.lower().endswith(".blend"):
                    fp += ".blend"
                os.makedirs(os.path.dirname(fp), exist_ok=True)
                bpy.ops.wm.save_as_mainfile(filepath=fp)
            else:
                if args.get("path"):
                    fp = _resolve_path(args.get("path"))
                    if not fp.lower().endswith(".blend"):
                        fp += ".blend"
                    bpy.ops.wm.save_as_mainfile(filepath=fp)
                else:
                    bpy.ops.wm.save_mainfile()
            return _ok(_json({"saved": True, "file": bpy.data.filepath}))
        if action == "undo":
            bpy.ops.ed.undo()
            return _ok("undo ok")
        if action == "redo":
            bpy.ops.ed.redo()
            return _ok("redo ok")
        if action in ("select", "focus"):
            obj = _find(args.get("name"))
            if obj is None:
                return _err("object not found: %s" % args.get("name"))
            try:
                for o in bpy.context.view_layer.objects:
                    o.select_set(False)
                obj.select_set(True)
                bpy.context.view_layer.objects.active = obj
            except Exception as ex:
                return _err("select failed: " + str(ex))
            return _ok(_json({"selected": obj.name}))
        if action == "open_scene":
            sc = _scene(args.get("name"))
            if sc is None:
                return _err("scene not found")
            _activate(sc)
            return _ok(_json({"opened": sc.name}))
        if action in ("center", "camera", "set_tool"):
            return _ok(_json({"action": action, "note": "viewport gesture accepted (no-op in headless bridge)",
                              "scene": sc.name if sc else None}))
        return _err("unknown editor action: " + action)
    except Exception as ex:
        return _err(str(ex) + "\n" + traceback.format_exc(limit=3))


def _cmd_screenshot(args):
    import bpy
    sc = _scene(args.get("scene"))
    if sc is None:
        return _err("no scene")
    _activate(sc)
    cam = sc.camera
    if cam is None:
        cam = next((o for o in sc.objects if o.type == "CAMERA"), None)
    try:
        if cam is None:
            bpy.ops.object.camera_add(location=(7.0, -7.0, 5.0))
            cam = bpy.context.object
            cam.name = "AI_Camera"
            _look_at(cam, (0, 0, 0.5))
        sc.camera = cam
    except Exception as ex:
        return _err("no camera and could not create one: " + str(ex))
    r = sc.render
    img = r.image_settings
    old = (r.resolution_x, r.resolution_y, r.resolution_percentage, r.filepath,
           img.file_format, img.color_mode, r.engine)
    max_dim = int(args.get("max_width") or 480)
    max_dim = max(128, min(720, max_dim))
    tmp = None
    last_err = None
    try:
        for attempt_dim in ([max_dim] if max_dim <= 256 else [max_dim, 256]):
            try:
                src_w = max(1, int(old[0]))
                src_h = max(1, int(old[1]))
                if src_w >= src_h:
                    rx = attempt_dim
                    ry = max(64, int(round(attempt_dim * src_h / src_w)))
                else:
                    ry = attempt_dim
                    rx = max(64, int(round(attempt_dim * src_w / src_h)))
                r.resolution_x = rx
                r.resolution_y = ry
                r.resolution_percentage = 100
                img.file_format = "PNG"
                img.color_mode = "RGB"
                fd, tmp = tempfile.mkstemp(prefix="ai_shot_", suffix=".png")
                os.close(fd)
                os.unlink(tmp)
                r.filepath = tmp
                try:
                    bpy.ops.render.render(write_still=True, scene=sc.name)
                except Exception as e1:
                    last_err = str(e1)
                    try:
                        _set_engine(sc, "BLENDER_WORKBENCH")
                        bpy.ops.render.render(write_still=True, scene=sc.name)
                    except Exception as e2:
                        last_err = "%s / %s" % (e1, e2)
                        continue
                if not os.path.isfile(tmp):
                    last_err = "render produced no file"
                    continue
                with open(tmp, "rb") as f:
                    data = f.read()
                b64 = base64.b64encode(data).decode("ascii")
                if len(b64) > 820000:
                    last_err = "image too large (%d base64 bytes)" % len(b64)
                    continue
                blocks = [
                    {"type": "text", "text": "Rendered scene '%s' with camera '%s' (%dx%d, %d bytes PNG)."
                     % (sc.name, cam.name, rx, ry, len(data))},
                    {"type": "image", "data": b64, "mimeType": "image/png"},
                ]
                return (blocks, False)
            except Exception as ex:
                last_err = str(ex)
        return _err("screenshot failed: " + str(last_err))
    finally:
        try:
            r.resolution_x, r.resolution_y, r.resolution_percentage, r.filepath = old[0], old[1], old[2], old[3]
            img.file_format = old[4]
            img.color_mode = old[5]
            if sc.render.engine != old[6]:
                try:
                    sc.render.engine = old[6]
                except Exception:
                    pass
        except Exception:
            pass
        if tmp:
            try:
                os.remove(tmp)
            except Exception:
                pass


def _cmd_build(args):
    import bpy
    errors = []
    checked = 0
    for t in bpy.data.texts:
        if not t.name.startswith("AI_"):
            continue
        checked += 1
        try:
            compile(t.as_string(), t.name, "exec")
        except SyntaxError as ex:
            errors.append("%s line %s: %s" % (t.name, ex.lineno, ex.msg))
    if errors:
        return _err("Python syntax errors:\n" + "\n".join(errors))
    sc = _scene()
    return _ok(_json({"ok": True, "texts_checked": checked,
                      "objects": len(sc.objects) if sc else 0, "file": bpy.data.filepath}))


def _cmd_run_game(args):
    import bpy
    try:
        bpy.ops.screen.animation_play()
        return _ok("Timeline playback started (Blender has no game runtime).")
    except Exception as ex:
        return _err("playback failed: " + str(ex))


def _cmd_stop_game(args):
    import bpy
    try:
        bpy.ops.screen.animation_cancel(restore_frame=False)
    except Exception:
        pass
    return _ok("Stopped.")


def _cmd_physics(args):
    sc = _scene(args.get("scene"))
    data = {"scene": sc.name if sc else None,
            "units": sc.unit_settings.scale_length if sc else None,
            "fps": sc.render.fps if sc else None,
            "gravity": _j(getattr(sc, "gravity", None)) if sc else None}
    try:
        g = float(args.get("gravity") or 9.81)
        if args.get("jump_speed") is not None:
            v = float(args["jump_speed"])
            data["jump_height"] = (v * v) / (2.0 * g)
            data["air_time"] = 2.0 * v / g
        if args.get("jump_height") is not None:
            h = float(args["jump_height"])
            data["needed_jump_speed"] = math.sqrt(2.0 * g * h)
    except Exception:
        pass
    return _ok(_json(data))


def _cmd_layout(args):
    sc = _scene(args.get("scene"))
    if sc is None:
        return _err("no scene")
    hidden = [o.name for o in sc.objects if o.hide_render or o.hide_viewport]
    huge = [o.name for o in sc.objects if max(o.dimensions, default=0) > 1000]
    at_origin = [o.name for o in sc.objects if o.type == "MESH" and o.location.length < 1e-6]
    return _ok(_json({"scene": sc.name, "objects": len(sc.objects), "hidden": hidden[:50],
                      "huge_objects": huge[:50], "mesh_at_origin": at_origin[:50]}))


def _cmd_game_state(args):
    import bpy
    sc = _scene(args.get("scene"))
    if sc is None:
        return _err("no scene")
    names = args.get("names")
    objs = []
    for o in sc.objects:
        if names and o.name not in names:
            continue
        objs.append({"name": o.name, "type": o.type,
                     "location": _j(o.location),
                     "rotation_deg": [round(math.degrees(a), 2) for a in o.rotation_euler],
                     "scale": _j(o.scale), "visible": not (o.hide_viewport or o.hide_render),
                     "custom": {k: _j(o[k]) for k in o.keys() if k != "_RNA_UI"}})
    vars_ = {k[4:]: _j(v) for k, v in sc.items() if str(k).startswith("var_")}
    return _ok(_json({"scene": sc.name, "frame": sc.frame_current, "objects": objs[:300],
                      "variables": vars_}))


def _cmd_import_asset(args):
    import urllib.request
    path = _resolve_path(args.get("path"))
    if not path:
        return _err("path required")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if args.get("base64"):
        data = base64.b64decode(str(args["base64"]))
        with open(path, "wb") as f:
            f.write(data)
        return _ok(_json({"path": path, "bytes": len(data)}))
    url = args.get("url")
    if not url:
        return _err("url or base64 required")
    req = urllib.request.Request(str(url), headers={"User-Agent": "Mozilla/5.0 BlenderAndroidAI"})
    with urllib.request.urlopen(req, timeout=60) as r, open(path, "wb") as f:
        total = 0
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            f.write(chunk)
            total += len(chunk)
            if total > 200_000_000:
                raise ValueError("asset too large")
    return _ok(_json({"path": path, "bytes": os.path.getsize(path), "url": url}))


def _png_bytes(width, height, rows):
    raw = b"".join(b"\x00" + bytes(row) for row in rows)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)

    return (b"\x89PNG\r\n\x1a\n" +
            chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _cmd_create_image(args):
    path = _resolve_path(args.get("path"))
    if not path:
        return _err("path required")
    kind = str(args.get("kind") or "pixels").lower()
    if kind == "pixels":
        palette = args.get("palette") or {".": "transparent", "#": "#000000"}
        scale = max(1, min(16, int(args.get("scale") or 1)))
        rows = args.get("rows") or []
        if not rows:
            return _err("rows required")
        w = max(len(r) for r in rows)
        h = len(rows)
        px = []
        for row in rows:
            row = row.ljust(w, ".")
            for ch in row:
                c = palette.get(ch, "#000000")
                if c in ("transparent", "none", ""):
                    px.append((0, 0, 0, 0))
                else:
                    rgba = _color(c) or (0, 0, 0, 1)
                    px.append(tuple(int(max(0, min(1, v)) * 255) for v in rgba))
        out_rows = []
        for y in range(h):
            line = bytearray()
            for chp in range(w):
                line.extend(bytes(px[y * w + chp]) * scale)
            for _ in range(scale):
                out_rows.append(line)
        png = _png_bytes(w * scale, h * scale, out_rows)
    elif kind == "gradient":
        w = max(1, min(2048, int(args.get("width") or 128)))
        h = max(1, min(2048, int(args.get("height") or 128)))
        cols = [_color(c) or (0, 0, 0, 1) for c in (args.get("colors") or ["#FF0000", "#0000FF"])]
        rows = []
        for y in range(h):
            line = bytearray()
            for x in range(w):
                t = x / max(1, w - 1)
                pos = t * (len(cols) - 1)
                i = min(len(cols) - 2, int(pos)) if len(cols) > 1 else 0
                f = pos - i if len(cols) > 1 else 0
                a = cols[i]
                b = cols[i + 1] if len(cols) > 1 else cols[i]
                c = [int(max(0, min(1, a[k] * (1 - f) + b[k] * f)) * 255) for k in range(4)]
                line.extend(c)
            rows.append(line)
        png = _png_bytes(w, h, rows)
    else:
        return _err("create_image supports pixels and gradient in Blender")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(png)
    return _ok(_json({"path": path, "bytes": len(png), "kind": kind}))


def _dispatch(tool, args):
    if not isinstance(args, dict):
        args = {}
    if tool == "status":
        return _cmd_status(args)
    if tool in ("get_guide", "read_docs"):
        return _ok(_read_docs(args))
    if tool == "project_info":
        return _cmd_project_info(args)
    if tool == "scene_dump":
        return _cmd_scene_dump(args)
    if tool == "get_elements":
        return _cmd_get_elements(args)
    if tool == "scenes":
        return _cmd_scenes(args)
    if tool == "elements":
        return _cmd_elements(args)
    if tool == "files":
        return _cmd_files(args)
    if tool == "editor":
        return _cmd_editor(args)
    if tool == "events":
        return _cmd_events(args)
    if tool == "variables":
        return _cmd_variables(args)
    if tool == "joints":
        return _cmd_joints(args)
    if tool == "screenshot":
        return _cmd_screenshot(args)
    if tool == "build":
        return _cmd_build(args)
    if tool == "run_game":
        return _cmd_run_game(args)
    if tool == "stop_game":
        return _cmd_stop_game(args)
    if tool == "physics_info":
        return _cmd_physics(args)
    if tool == "layout_check":
        return _cmd_layout(args)
    if tool == "game_state":
        return _cmd_game_state(args)
    if tool == "game_logs":
        return _ok("No game runtime in Blender. Use print() inside events java=Python; output is returned there.")
    if tool == "import_asset":
        return _cmd_import_asset(args)
    if tool == "create_image":
        return _cmd_create_image(args)
    if tool in ("set_plan", "update_task", "finish_work"):
        return _ok(_json({"ok": True, "tool": tool, "note": "plan acknowledged"}))
    if tool == "wait_for_app":
        return _ok(_json({"connected": True}))
    if tool in ("templates", "buttons", "fonts", "icons", "ui", "behaviors", "block_catalog",
                "define_blocks", "prefabs", "run_test", "game_input", "create_sound", "git"):
        return _ok(_json({"ok": False, "applicable": False, "tool": tool,
                          "hint": "This is Blender Android, not Nebulon Engine. Use elements for objects, "
                                  "events with java=<Python code> for arbitrary bpy scripting, files for "
                                  "project files, screenshot to see the render, editor save to save the .blend."}))
    return _err("unknown tool '%s'. Use status/read_docs/elements/files/events/screenshot." % tool)


class _Bridge:
    def __init__(self):
        self.jobs = queue.Queue()
        self.stop_evt = False
        self.server = None
        self.thread = None

    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return
        self.stop_evt = False
        self.thread = threading.Thread(target=self._accept_loop, name="BlenderAI", daemon=True)
        self.thread.start()
        import bpy
        try:
            bpy.app.timers.register(self._drain, first_interval=0.25, persistent=True)
        except Exception:
            traceback.print_exc()
        print("[AI] Blender AI bridge listening on 127.0.0.1:%d" % _PORT, flush=True)

    def _accept_loop(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", _PORT))
            s.listen(4)
            s.settimeout(0.5)
            self.server = s
        except Exception as ex:
            print("[AI] bridge bind failed: %s" % ex, flush=True)
            try:
                s.close()
            except Exception:
                pass
            return
        while not self.stop_evt:
            try:
                conn, _addr = s.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._serve, args=(conn,), name="BlenderAI-conn", daemon=True).start()
        try:
            s.close()
        except Exception:
            pass

    def _serve(self, conn):
        try:
            conn.settimeout(300)
            f = conn.makefile("r", encoding="utf-8", newline="\n")
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except Exception as ex:
                    resp = {"id": None, "content": [{"type": "text", "text": "bad json: %s" % ex}], "isError": True}
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                    continue
                ev = threading.Event()
                box = {}
                self.jobs.put((req, ev, box))
                if not ev.wait(280):
                    resp = {"id": req.get("id"), "content": [{"type": "text", "text": "Blender main thread timed out"}], "isError": True}
                else:
                    resp = box.get("resp", {"id": req.get("id"), "content": [{"type": "text", "text": "no response"}], "isError": True})
                data = json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n"
                conn.sendall(data.encode("utf-8"))
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _drain(self):
        if self.stop_evt:
            return None
        try:
            for _ in range(8):
                try:
                    req, ev, box = self.jobs.get_nowait()
                except queue.Empty:
                    break
                try:
                    content, is_err = _dispatch(str(req.get("tool") or ""), req.get("args") or {})
                except Exception as ex:
                    content, is_err = _err(str(ex) + "\n" + traceback.format_exc(limit=3))
                box["resp"] = {"id": req.get("id"), "content": content, "isError": bool(is_err)}
                ev.set()
        except Exception:
            traceback.print_exc()
        return 0.1

    def stop(self):
        self.stop_evt = True
        try:
            import bpy
            bpy.app.timers.unregister(self._drain)
        except Exception:
            pass
        if self.server is not None:
            try:
                self.server.close()
            except Exception:
                pass
            self.server = None
        while True:
            try:
                req, ev, box = self.jobs.get_nowait()
            except queue.Empty:
                break
            box["resp"] = {"id": req.get("id"), "content": [{"type": "text", "text": "bridge stopping"}], "isError": True}
            ev.set()


def register():
    global _BRIDGE
    if not (hasattr(sys, "getandroidapilevel") or os.environ.get("BLENDER_ANDROID_AI") == "1"):
        return
    if _BRIDGE is None:
        _BRIDGE = _Bridge()
    _BRIDGE.start()


def unregister():
    global _BRIDGE
    if _BRIDGE is not None:
        _BRIDGE.stop()
        _BRIDGE = None
