"""Blender MCP bridge: lets the blender-mcp server run Python inside this open Blender.

Start Blender with:  blender [file.blend] --python /path/to/blender_bridge.py
(or run this file from Blender's Text Editor).

Security:
  - listens on 127.0.0.1 only (never on the network);
  - every request must carry a random token, freshly made on each start and
    written to a file only your user account can read (see token_dir());
  - stop it any time: 3D Viewport sidebar (N) > MCP tab > Stop.
Anything that can read the token file can run Python in this Blender, which
is the same trust as running a script yourself.

Protocol: one JSON line in, one JSON line out, then the connection closes.
  {"token", "op": "status"}
  {"token", "op": "exec", "code": "..."}
  {"token", "op": "run",  "path": "/abs/script.py", "args": [...]}
  {"token", "op": "shot", "path": "/abs/out.png", "max_width": 1600}
"""
import bpy
import atexit
import contextlib
import gc
import io
import json
import os
import queue
import runpy
import secrets
import socket
import sys
import threading
import traceback

PORT = int(os.environ.get("BLENDER_MCP_PORT", "52770"))
MAX_REQUEST = 8 * 1024 * 1024        # bytes; a request is one JSON line


def token_dir():
    """Per-user folder for the token (same rule as server.py)."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "blender-mcp")


TOKEN_FILE = os.path.join(token_dir(), "blender.token")

_jobs = queue.Queue()
_state = {"server": None, "running": False, "token": None, "last": "idle",
          "ns": {"bpy": bpy}, "bridge": "blender-mcp"}


def _write_token(token):
    """Write the token readable by this user only (0600 on macOS/Linux; on
    Windows the per-user LOCALAPPDATA folder is already private)."""
    os.makedirs(token_dir(), mode=0o700, exist_ok=True)
    tmp = TOKEN_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    os.replace(tmp, TOKEN_FILE)


def _view3d():
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == 'VIEW_3D':
                return win, area
    return None, None


def _sync():
    """Bring every depsgraph up to date. Drawing right after a script deleted
    and rebuilt objects, before this, can read freed memory and crash Blender."""
    for sc in bpy.data.scenes:
        for vl in sc.view_layers:
            try:
                vl.update()
            except Exception:
                pass
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            area.tag_redraw()


def _repaint():
    """Blender only repaints on window events; force one so changes show.
    Only call after _sync() and a pass through the main loop."""
    _sync()
    sink = io.StringIO()  # redraw_timer prints a timing line; keep it out of results
    for win in bpy.context.window_manager.windows:
        try:
            with bpy.context.temp_override(window=win), contextlib.redirect_stdout(sink):
                bpy.ops.wm.redraw_timer(type='DRAW_WIN_SWAP', iterations=1)
        except Exception:
            pass
    return None  # one-shot when used as a timer


def _purge_modules(folder):
    """Drop cached modules from the script's folder so edits reload."""
    folder = os.path.normcase(os.path.abspath(folder))
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None)
        if f and os.path.normcase(os.path.abspath(f)).startswith(folder):
            del sys.modules[name]


def _do(req):
    op = req.get("op")
    if op == "status":
        print(json.dumps({"version": bpy.app.version_string,
                          "file": bpy.data.filepath or "(unsaved)",
                          "objects": len(bpy.data.objects),
                          "scene": bpy.context.scene.name}))
    elif op == "exec":
        exec(compile(req["code"], "<blender-mcp>", "exec"), _state["ns"])
    elif op == "run":
        path = os.path.abspath(req["path"])
        here = os.path.dirname(path)
        _purge_modules(here)
        for p in (os.path.dirname(here), here):
            if p not in sys.path:
                sys.path.insert(0, p)
        old_argv = sys.argv
        sys.argv = [path, "--"] + [str(a) for a in req.get("args", [])]
        try:
            runpy.run_path(path, run_name="__main__")
        finally:
            sys.argv = old_argv
    elif op == "shot":
        win, area = _view3d()
        if area is None:
            raise RuntimeError("no 3D viewport open")
        _sync()
        with bpy.context.temp_override(window=win, area=area):
            bpy.ops.screen.screenshot_area(filepath=req["path"])
        mw = int(req.get("max_width", 0))
        img = bpy.data.images.load(req["path"], check_existing=False)
        w, h = img.size
        if mw and w > mw:
            img.scale(mw, max(1, h * mw // w))
            img.save()
        bpy.data.images.remove(img)
        print("IMAGE:", req["path"])
    else:
        raise ValueError("unknown op %r" % op)


def _drain():
    """Runs on Blender's main thread (bpy is not thread-safe)."""
    did = False
    while True:
        try:
            req, box, done = _jobs.get_nowait()
        except queue.Empty:
            break
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                _do(req)
            box.update(ok=True)
            _state["last"] = "ok: %s" % os.path.basename(str(req.get("path", req.get("op", ""))))
        except Exception:
            box.update(ok=False, err=traceback.format_exc())
            _state["last"] = "error: %s" % req.get("op")
        box["out"] = out.getvalue()
        done.set()
        did = True
    if did:
        _sync()
        # Repaint later, after the main loop has processed the rebuild.
        if not bpy.app.timers.is_registered(_repaint):
            bpy.app.timers.register(_repaint, first_interval=0.3)
    return 0.05 if _state["running"] else None


def _handle(conn):
    with conn:
        conn.settimeout(10)
        data = b""
        while not data.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk:
                return
            data += chunk
            if len(data) > MAX_REQUEST:
                return          # oversized: drop without reading more
        try:
            req = json.loads(data.decode("utf-8"))
        except ValueError:
            return
        token = _state["token"]
        if not isinstance(req, dict) or token is None or \
                not secrets.compare_digest(str(req.get("token", "")), token):
            conn.sendall(b'{"ok": false, "err": "bad token"}\n')
            return
        box, done = {}, threading.Event()
        _jobs.put((req, box, done))
        try:
            wait = min(max(float(req.get("timeout", 600)), 1.0), 3600.0)
        except (TypeError, ValueError):
            wait = 600.0
        if not done.wait(timeout=wait):
            box = {"ok": False, "err": "timed out waiting for Blender"}
        conn.settimeout(None)
        conn.sendall((json.dumps(box) + "\n").encode("utf-8"))


def _serve(srv):
    while _state["running"]:
        try:
            conn, _ = srv.accept()
        except OSError:
            break
        threading.Thread(target=_handle, args=(conn,), daemon=True).start()


def start():
    if _state["running"]:
        return
    _state["token"] = secrets.token_hex(32)
    _write_token(_state["token"])
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", PORT))      # loopback only, never the network
    srv.listen(4)
    _state.update(server=srv, running=True, last="listening")
    threading.Thread(target=_serve, args=(srv,), daemon=True).start()
    bpy.app.timers.register(_drain, persistent=True)
    print("[blender-mcp] listening on 127.0.0.1:%d" % PORT)


def stop():
    if not _state["running"]:
        return
    _state["running"] = False
    _state["server"].close()
    _state["token"] = None
    _state["last"] = "stopped"
    if os.path.exists(TOKEN_FILE):
        os.remove(TOKEN_FILE)
    print("[blender-mcp] stopped")


class BLENDERMCP_OT_toggle(bpy.types.Operator):
    bl_idname = "blender_mcp.toggle"
    bl_label = "Toggle MCP bridge"

    def execute(self, context):
        stop() if _state["running"] else start()
        return {'FINISHED'}


class BLENDERMCP_PT_panel(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "MCP"
    bl_label = "MCP bridge"

    def draw(self, context):
        col = self.layout.column()
        on = _state["running"]
        col.label(text=("Listening on 127.0.0.1:%d" % PORT) if on else "Stopped",
                  icon='LINKED' if on else 'UNLINKED')
        col.label(text=_state["last"][:40])
        col.operator("blender_mcp.toggle", text="Stop" if on else "Start")


def _retire_older_bridge():
    """Re-running this script (or swapping versions) stops the old listener."""
    for obj in gc.get_objects():
        if callable(obj) and getattr(obj, "__name__", "") == "stop":
            g = getattr(obj, "__globals__", {})
            st = g.get("_state")
            if isinstance(st, dict) and st is not _state and st.get("running"):
                obj()
    for name in ("BLENDERMCP_PT_panel", "BLENDERMCP_OT_toggle"):
        cls = getattr(bpy.types, name, None)
        if cls is not None:
            bpy.utils.unregister_class(cls)


_retire_older_bridge()
for _cls in (BLENDERMCP_OT_toggle, BLENDERMCP_PT_panel):
    bpy.utils.register_class(_cls)
atexit.register(stop)       # quitting Blender removes the token file
start()
