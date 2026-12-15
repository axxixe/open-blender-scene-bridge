# Open Blender Scene Bridge

Standalone, stdlib-only **GPL-3.0-or-later** loopback HTTP/1.1 JSON-RPC bridge for Blender 4.2, 4.5, 5.0, 5.1, and 5.2 LTS.

- **Zero dependencies** beyond Python stdlib and Blender's built-in `bpy` / `mathutils`.
- **Works standalone** with any JSON-RPC / MCP client (Claude Code, Claude Desktop, custom scripts, or studio pipeline tools).
- **Safe by default:** loopback-only bind, Bearer token auth, owner-port `18831` guard, `bpy.ops.ed.undo_push` checkpoints, and zero `execute_code`.

## Usage

### Headless persistent worker (`blender -b`)

```bash
blender -b --factory-startup --python bridge_server.py -- \
  --host 127.0.0.1 --port 18832 --token "replace-with-random-token"
```

### Inside Blender GUI

```python
import sys, bpy
sys.path.insert(0, "/path/to/open-blender-scene-bridge")
from bridge_server import BlenderSceneBridgeServer

srv = BlenderSceneBridgeServer(bpy, host="127.0.0.1", port=18832, token="my-token")
srv.start(start_timers=True)
```

### Example JSON-RPC request (`curl` / any MCP client)

```bash
curl -s http://127.0.0.1:18832/rpc \
  -H "Authorization: Bearer my-token" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"probe","params":{}}'
```

See [PROTOCOL.md](PROTOCOL.md) for all 6 verbs (`probe`, `snapshot_scene`, `apply_ops`, `configure_and_render`, `export_file`, `open_file`).

## Pipeline workfile hooks (`workfile_hooks.py`)

Optional Blender side of an external pipeline tray's workfile contract (`BlenderBridgeContract` v1). Armed only when the launcher sets `PIPE_BLENDER_WORKFILE=1`; it calls `$PIPE_TRAY_BIN wf <verb>` and applies the JSON reply. It never builds a path: every file it saves to or opens comes from a reply.

| Blender moment | `wf` verb |
|---|---|
| `load_post`, and startup with no file | `plan-open --path <bpy.data.filepath or ''> --session S` |
| Ctrl+S while a retarget is pending (also `save_pre` when a save reaches the target) | `claim --target T --parent P --session S [--fallback F]` |
| `save_post` (background thread) | `saved --path P --session S --dcc-build B` |
| Pipe > Save Version | `save-version --path P --session S` |
| Pipe > Send to Review (after a save) | `freeze --path P --reason review` |
| After Blender writes its own autosave | `autosave-place --scene P --src <autosave .blend>` |
| Pipe > Recover... | `harvest [--scene P]`, then `harvest --recover <path>` |
| Pipe > Open Version... | `versions --path P` |

Blender cannot rename an open file without writing it (`bpy.data.filepath` is read-only), so a retarget stays pending in the bridge with 0 writes. `pipe.save` takes Ctrl+S (add-on keymap) and the top of File menu: it claims the planned number first, then saves to the claimed target, or to the plan's fallback when the claim fails, never to the unclaimed number. A failed `wf` call is shown to the artist and never retried silently. Background `blender -b` runs stay unarmed unless `PIPE_WORKFILE_HEADLESS=1`.

Install: copy `workfile_hooks.py` into Blender's `scripts/startup/` folder, or run it with `--python`. Headless smoke test against a real tray: see `tests/blender_smoke_workfile.py`.

## License

Licensed under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)**. See [LICENSE](LICENSE).
