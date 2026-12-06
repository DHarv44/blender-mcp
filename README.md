# blender-mcp

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant (Claude Code, Claude Desktop, or any MCP client) work inside a **live, visible Blender**. You watch the scene change as the assistant runs scripts. You can step in at any time.

- Python standard library only: no `pip install`, nothing downloaded.
- Two files: `server.py` (the MCP server) and `blender_bridge.py` (runs inside Blender).
- Written for Windows, macOS and Linux. Developed against Blender 5.x; it uses only long-standing `bpy` APIs, so 4.x should work too.

## Tools

| Tool | What it does |
| --- | --- |
| `blender_launch` | Start Blender with the bridge, optionally opening a `.blend`. |
| `blender_status` | Bridge up? Blender version, open file, object count. |
| `blender_run` | Run a Python script file inside Blender. Modules under the script's folder are reloaded first, so edits take effect. |
| `blender_exec` | Run a Python snippet inside Blender and return its output. |
| `blender_shot` | Screenshot the 3D viewport and return it as an image. |

A script that prints a line `IMAGE: /abs/path.png` gets that image returned to the assistant, for example a render it just made.

## Install

Requirements: Python 3.8+ and Blender.

1. Clone the repository:

   ```
   git clone https://github.com/DHarv44/blender-mcp.git
   ```

2. Register the server with your MCP client. For Claude Code:

   ```
   claude mcp add blender -- python /path/to/blender-mcp/server.py
   ```

   For clients configured with JSON (Claude Desktop and others):

   ```json
   {
     "mcpServers": {
       "blender": {
         "command": "python",
         "args": ["/path/to/blender-mcp/server.py"]
       }
     }
   }
   ```

3. The server looks for Blender in this order:
   1. the `BLENDER` environment variable
   2. `blender` on your `PATH`
   3. the default install location (`C:\Program Files\Blender Foundation\Blender x.y` on Windows, `/Applications/Blender.app` on macOS)

   If yours is elsewhere, set `BLENDER` in the server's `env`.

### Using a Blender you already have open

Run `blender_bridge.py` from Blender's Text Editor (open the file, then Run Script). You can also start Blender with it:

```
blender my_scene.blend --python /path/to/blender-mcp/blender_bridge.py
```

To stop the bridge, open the 3D Viewport sidebar (N), go to the **MCP** tab and press **Stop**.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `BLENDER` | auto-detected | Path to the Blender executable. |
| `BLENDER_MCP_PORT` | `52770` | Local port the bridge listens on. Set the same value for the server and for Blender. |

## Security

Read this before you use it.

- **`blender_exec` and `blender_run` run arbitrary Python** inside Blender with your user's permissions. That Python can read, write and delete your files. Only connect this server to an assistant and a workflow you trust. Review what it runs the same way you would review any script you run yourself.
- **Local only.** The bridge binds to `127.0.0.1`. It is never reachable from your network or the internet. Don't change that.
- **Token.** Each time the bridge starts, it creates a new random 256-bit token. Every request must carry it, and the bridge checks it in constant time. The token is written to a per-user file:
  - Windows: `%LOCALAPPDATA%\blender-mcp\blender.token`
  - macOS/Linux: `~/.local/state/blender-mcp/blender.token` (or under `$XDG_STATE_HOME`), with mode `0600`

  Other local users and web pages can't use the bridge. Programs running as your own user can, but they could already run code as you.
- **Stopping it.** Stopping the bridge, or quitting Blender, deletes the token file.
- Requests larger than 8 MB are dropped.
- Screenshots go to your system temp folder under `blender-mcp/`.
- Opening a `.blend` from someone else can run its embedded scripts if Blender's *Auto Run Python Scripts* setting is on. This server doesn't change that setting. Leave it off unless you trust the file.

## Protocol

The bridge speaks one JSON line per request over TCP, then closes the connection:

```
{"token": "...", "op": "status"}
{"token": "...", "op": "exec", "code": "print(len(bpy.data.objects))"}
{"token": "...", "op": "run",  "path": "/abs/script.py", "args": ["--fast"]}
{"token": "...", "op": "shot", "path": "/abs/out.png", "max_width": 1600}
```

Replies look like `{"ok": true, "out": "<captured stdout>"}` or `{"ok": false, "err": "<traceback>"}`. Jobs run on Blender's main thread through `bpy.app.timers`, because `bpy` is not thread-safe.

## License

MIT. See [LICENSE](LICENSE).
