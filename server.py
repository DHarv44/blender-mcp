"""Blender MCP server (stdio JSON-RPC, Python standard library only).

Drives a live, visible Blender through blender_bridge.py. The bridge listens on
127.0.0.1 only and every request carries a random token it writes to a
per-user file each time it starts (see token_dir()).
"""
import base64
import glob
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

__version__ = "0.1.0"

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("BLENDER_MCP_PORT", "52770"))
SHOTS = os.path.join(tempfile.gettempdir(), "blender-mcp")
IMAGE_EXTS = (".png", ".jpg", ".jpeg")

INSTRUCTIONS = (
    "Live Blender. blender_launch opens Blender with the bridge; blender_run reruns a build "
    "script inside it (the user watches it rebuild); blender_exec runs a snippet; lines a "
    "script prints as 'IMAGE: <path>' come back as images; blender_shot screenshots the "
    "3D viewport.")


def token_dir():
    """Per-user folder for the token (same rule as blender_bridge.py)."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "blender-mcp")


def find_blender():
    """BLENDER env var, then PATH, then the usual install folders (newest first)."""
    env = os.environ.get("BLENDER")
    if env:
        return env
    on_path = shutil.which("blender")
    if on_path:
        return on_path
    if sys.platform == "win32":
        roots = [os.environ.get("ProgramFiles", r"C:\Program Files")]
        hits = []
        for root in roots:
            hits += glob.glob(os.path.join(root, "Blender Foundation", "Blender*", "blender.exe"))
        if hits:
            return sorted(hits, key=_version_key)[-1]
    elif sys.platform == "darwin":
        app = "/Applications/Blender.app/Contents/MacOS/Blender"
        if os.path.exists(app):
            return app
    raise RuntimeError("Blender not found: set the BLENDER environment variable to blender's path")


def _version_key(path):
    name = os.path.basename(os.path.dirname(path)).replace("Blender", "").strip()
    return tuple(int(p) if p.isdigit() else 0 for p in name.split("."))


def _schema(props=None, required=None):
    return {"type": "object", "properties": props or {}, "required": required or []}


S, A, N = {"type": "string"}, {"type": "array", "items": {"type": "string"}}, {"type": "number"}
TOOLS = [
    ("blender_launch", "Start Blender with the live bridge (optionally opening a .blend).",
     _schema({"file": S})),
    ("blender_status", "Is the Blender bridge up; version, open file, object count.", _schema()),
    ("blender_run", "Run a Python script inside the live Blender (module cache under its "
     "folder is purged first so edits reload). Relative paths resolve against cwd. "
     "Printed 'IMAGE: <path>' lines are returned as images.",
     _schema({"script": S, "args": A, "cwd": S}, ["script"])),
    ("blender_exec", "Execute a Python snippet inside the live Blender; returns stdout.",
     _schema({"code": S}, ["code"])),
    ("blender_shot", "Screenshot the Blender 3D viewport.", _schema({"max_width": N})),
]


def _send(req, timeout=600):
    try:
        with open(os.path.join(token_dir(), "blender.token")) as f:
            req["token"] = f.read().strip()
    except OSError:
        raise RuntimeError("Blender bridge not running (no token file)")
    req["timeout"] = timeout
    try:
        s = socket.create_connection(("127.0.0.1", PORT), timeout=5)
    except OSError:
        raise RuntimeError("Blender bridge not reachable on 127.0.0.1:%d" % PORT)
    with s:
        s.settimeout(timeout + 10)
        s.sendall((json.dumps(req) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(1 << 20)
            if not chunk:
                break
            data += chunk
    if not data:
        raise RuntimeError("Blender bridge closed the connection")
    res = json.loads(data.decode("utf-8"))
    if not res.get("ok"):
        raise RuntimeError(res.get("err", "failed") + "\n" + res.get("out", ""))
    return res


def _image(path):
    mime = "image/png" if path.lower().endswith(".png") else "image/jpeg"
    with open(path, "rb") as f:
        return {"type": "image", "data": base64.b64encode(f.read()).decode("ascii"), "mimeType": mime}


def _text_and_images(out):
    content, lines = [], []
    for line in out.splitlines():
        path = line[6:].strip() if line.startswith("IMAGE:") else ""
        if path and path.lower().endswith(IMAGE_EXTS) and os.path.isfile(path):
            content.append(_image(path))
        else:
            lines.append(line)
    text = "\n".join(lines).strip() or "ok"
    return [{"type": "text", "text": text[-20000:]}] + content


def _shot_path():
    os.makedirs(SHOTS, exist_ok=True)
    return os.path.join(SHOTS, "blender_%d.png" % int(time.time() * 1000))


def _spawn(cmd):
    """Start Blender detached from this server, so it outlives the MCP session."""
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
          "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    return subprocess.Popen(cmd, **kw)


def call(name, a):
    if name == "blender_launch":
        cmd = [find_blender()] + ([a["file"]] if a.get("file") else []) + \
              ["--python", os.path.join(HERE, "blender_bridge.py")]
        proc = _spawn(cmd)
        for _ in range(60):
            time.sleep(1)
            if proc.poll() is not None:
                return [{"type": "text", "text": "Blender exited (code %s)" % proc.returncode}]
            try:
                return _text_and_images(_send({"op": "status"}, timeout=10)["out"])
            except (RuntimeError, ValueError):
                pass
        return [{"type": "text", "text": "launched; bridge not answering yet"}]
    if name == "blender_status":
        return _text_and_images(_send({"op": "status"}, timeout=10)["out"])
    if name == "blender_run":
        path = os.path.join(a.get("cwd") or os.getcwd(), a["script"])
        res = _send({"op": "run", "path": os.path.abspath(path), "args": a.get("args", [])})
        return _text_and_images(res.get("out", ""))
    if name == "blender_exec":
        return _text_and_images(_send({"op": "exec", "code": a["code"]}).get("out", ""))
    if name == "blender_shot":
        res = _send({"op": "shot", "path": _shot_path(), "max_width": a.get("max_width", 1600)})
        return _text_and_images(res.get("out", ""))
    raise RuntimeError("unknown tool " + name)


def handle(msg):
    method, params = msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "blender-mcp", "version": __version__},
                "instructions": INSTRUCTIONS}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [{"name": n, "description": d, "inputSchema": s} for n, d, s in TOOLS]}
    if method == "tools/call":
        try:
            return {"content": call(params["name"], params.get("arguments") or {})}
        except Exception as e:  # tool errors are results, not protocol errors
            return {"content": [{"type": "text", "text": "error: %s" % e}], "isError": True}
    raise KeyError(method)


def main():
    out = sys.stdout.buffer
    for raw in sys.stdin.buffer:
        if not raw.strip():
            continue
        try:
            msg = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        if not isinstance(msg, dict) or "id" not in msg:
            continue  # notification
        try:
            resp = {"jsonrpc": "2.0", "id": msg["id"], "result": handle(msg)}
        except KeyError as e:
            resp = {"jsonrpc": "2.0", "id": msg["id"],
                    "error": {"code": -32601, "message": "method not found: %s" % e}}
        out.write((json.dumps(resp) + "\n").encode("utf-8"))
        out.flush()


if __name__ == "__main__":
    main()
