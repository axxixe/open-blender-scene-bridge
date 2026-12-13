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

## License

Licensed under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)**. See [LICENSE](LICENSE).
