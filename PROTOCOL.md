# Open Blender Scene Bridge Protocol (`open-blender-scene-bridge/1.0`)

A minimal, documented, DCC-agnostic loopback HTTP/1.1 JSON-RPC 2.0 protocol for driving Blender 4.2-5.2 without arbitrary `execute_code`.

## Transport & Security

- **Bind address:** Loopback only (`127.0.0.1`, `localhost`, or `::1`). Non-loopback binds raise `ValueError`.
- **Authentication:** Every request (`GET /health`, `POST /rpc`) requires `Authorization: Bearer <token>` verified in constant time (`HTTP 401` on failure).
- **Owner-instance protection:** Requests targeting port `18831` are rejected with `HTTP 403` (`code: -32003`) unless the server was started with `--allow-owner-instance` AND the client sends `owner_instance: true` (or header `X-Pipe-Owner-Instance: true`).
- **No `execute_code`:** `execute_code`, `exec`, `eval`, and `run_python` are unconditionally rejected with `HTTP 403` (`code: -32601`).
- **Main-thread safety:** GUI sessions dispatch through `bpy.app.timers.register`; headless `blender -b` sessions run a persistent blocking main-thread loop.

## Endpoints

### `GET /health`
Returns `{ "ok": true, "running": true, "pid": <int>, "port": <int>, "is_owner_port": <bool>, "requests": <int> }`.

### `POST /rpc`
Standard JSON-RPC 2.0 envelope: `{ "jsonrpc": "2.0", "id": 1, "method": "<verb>", "params": { ... } }`.

## The 6 Generic Verbs

1. **`probe`** (`params: {}`) — Returns Blender version, `pid`, `blend_path`, `is_dirty`, `scene_name`, `render_engine`, `mode`, `active_object`, `selected_objects`, `object_count`, `undo_available`.
2. **`snapshot_scene`** (`params: { collection?, scope_objects?, include_mesh_stats?, include_materials? }`) — Returns plain JSON inventory of collections, objects (transforms, world bbox, modifiers, mesh stats, keyframes), materials, node groups, images, selection, and render settings.
3. **`apply_ops`** (`params: { ops: [...], undo_message? }`) — Executes declarative operations (`create_object`, `set_transform`, `add_modifier`, `set_modifier_params`, `assign_material`, `set_shader_params`, `set_keyframe`, `link_collection`, `delete_object`, `set_render_settings`, `restore_object`, `restore_material_nodes`) inside one `bpy.ops.ed.undo_push`.
4. **`configure_and_render`** (`params: { out_dir, frames?, engine?, width?, height? }`) — Configures 32-bit multilayer EXR passes (Beauty, Position, Cryptomatte Object, `pipe_instance_id` AOV) and renders requested frames via `bpy.ops.render.render(write_still=True)`.
5. **`export_file`** (`params: { filepath, format: "BLEND"|"USD"|"GLB", redirect_outputs_dir? }`) — Saves `.blend` or exports standard `.usd`/`.glb` files on disk.
6. **`open_file`** (`params: { filepath }`) — Opens a `.blend` file via `bpy.ops.wm.open_mainfile`.
