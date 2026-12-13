# SPDX-License-Identifier: GPL-3.0-or-later
"""Standalone GPL-3.0-or-later loopback HTTP/1.1 JSON-RPC scene bridge for Blender 4.2-5.2.

100% Python stdlib + `bpy` only (zero third-party or commercial dependencies).
Works standalone with any MCP/JSON-RPC client (Claude Code, Claude Desktop, scripts):
  - Loopback-only HTTP/1.1 Keep-Alive server (`127.0.0.1` / `localhost` / `::1`)
  - Constant-time Bearer token auth (HTTP 401 without valid token)
  - Owner-instance guard on port `18831` (HTTP 403 without explicit opt-in)
  - Hard-blocks arbitrary `execute_code` / `exec` / `eval` / `run_python` (HTTP 403)
  - GUI Blender: marshals calls onto main thread via `bpy.app.timers.register`
  - Headless `blender -b`: runs persistent blocking loop on main thread cleanly
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import queue
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from scene_handlers import dispatch_verb  # noqa: E402

OWNER_DEFAULT_PORT = 18831
AGENT_PORT_START = 18832
ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
FORBIDDEN_METHODS = frozenset({"execute_code", "exec", "eval", "run_python"})
MUTATING_METHODS = frozenset({"apply_ops", "export_file", "open_file"})


class _MainThreadTask:
    __slots__ = ("method", "params", "event", "result", "error", "push_undo")

    def __init__(self, method: str, params: Dict[str, Any], push_undo: bool = False) -> None:
        self.method = method
        self.params = params
        self.push_undo = push_undo
        self.event = threading.Event()
        self.result: Any = None
        self.error: Optional[Exception] = None


class MainThreadDispatcher:
    """Marshals JSON-RPC calls onto Blender's main thread (GUI `bpy.app.timers` or `-b` pump)."""

    def __init__(
        self,
        bpy_mod: Any,
        dispatch_fn: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
        poll_interval_s: float = 0.005,
    ) -> None:
        self.bpy = bpy_mod
        self._dispatch_fn = dispatch_fn or (lambda m, p: dispatch_verb(bpy_mod, m, p))
        self.poll_interval_s = float(poll_interval_s)
        self._queue: queue.Queue[_MainThreadTask] = queue.Queue()
        self._wake = threading.Event()
        self._bg_lock = threading.Lock()
        self._running = False
        self._pump_thread: Optional[threading.Thread] = None
        self.tasks_dispatched = 0
        self.undo_pushes = 0

    def _run_one(self, task: _MainThreadTask) -> None:
        try:
            res = self._dispatch_fn(task.method, task.params)
            if task.push_undo and isinstance(res, dict) and res.get("ok") and not res.get("undo_pushed"):
                try:
                    self.bpy.ops.ed.undo_push(message=f"bridge:{task.method}")
                    self.undo_pushes += 1
                except Exception:
                    pass
            task.result = res
        except Exception as exc:
            task.error = exc
        finally:
            self.tasks_dispatched += 1
            task.event.set()

    def _timer_callback(self) -> Optional[float]:
        if not self._running:
            return None
        while not self._queue.empty():
            self._run_one(self._queue.get_nowait())
        return self.poll_interval_s

    def start(self, auto_pump_mock: bool = False) -> None:
        self._running = True
        timers = getattr(getattr(self.bpy, "app", None), "timers", None)
        if timers is not None:
            timers.register(self._timer_callback, first_interval=0.0, persistent=True)
        if auto_pump_mock and timers is not None and hasattr(timers, "pump"):
            def _loop() -> None:
                while self._running:
                    self._wake.wait(timeout=self.poll_interval_s)
                    self._wake.clear()
                    timers.pump()

            self._pump_thread = threading.Thread(target=_loop, name="blender-bridge-timer-pump", daemon=True)
            self._pump_thread.start()

    def run_blocking_loop(self, stop_event: threading.Event) -> None:
        """Blocking main-thread pump for persistent `blender -b` headless workers."""
        self._running = True
        while self._running and not stop_event.is_set():
            try:
                task = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            self._run_one(task)

    def stop(self) -> None:
        self._running = False
        self._wake.set()
        timers = getattr(getattr(self.bpy, "app", None), "timers", None)
        if timers is not None and hasattr(timers, "is_registered") and timers.is_registered(self._timer_callback):
            try:
                timers.unregister(self._timer_callback)
            except Exception:
                pass
        if self._pump_thread is not None:
            self._pump_thread.join(timeout=1.0)
            self._pump_thread = None
        while not self._queue.empty():
            pending = self._queue.get_nowait()
            pending.error = RuntimeError("Bridge dispatcher stopped")
            pending.event.set()

    def submit(self, method: str, params: Dict[str, Any], timeout_s: float = 120.0) -> Dict[str, Any]:
        if not self._running:
            raise RuntimeError("Bridge dispatcher is not running")
        push_undo = method in MUTATING_METHODS
        timers = getattr(getattr(self.bpy, "app", None), "timers", None)
        is_bg = bool(getattr(getattr(self.bpy, "app", None), "background", False))
        if is_bg and not hasattr(timers, "pump") and self._pump_thread is None and threading.current_thread() is not threading.main_thread():
            task = _MainThreadTask(method, params, push_undo=push_undo)
            self._queue.put(task)
            if not task.event.wait(timeout=timeout_s):
                raise TimeoutError(f"Main thread did not finish '{method}' within {timeout_s}s")
            if task.error is not None:
                raise task.error
            return task.result
        task = _MainThreadTask(method, params, push_undo=push_undo)
        self._queue.put(task)
        self._wake.set()
        if not task.event.wait(timeout=timeout_s):
            raise TimeoutError(f"Blender main-thread timer did not finish '{method}' within {timeout_s}s")
        if task.error is not None:
            raise task.error
        return task.result


class _ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], RequestHandlerClass: type[BaseHTTPRequestHandler]) -> None:
        self._active_lock = threading.Lock()
        self._active_socks: Set[Any] = set()
        super().__init__(server_address, RequestHandlerClass)

    def get_request(self) -> Tuple[Any, Any]:
        sock, addr = super().get_request()
        with self._active_lock:
            self._active_socks.add(sock)
        return sock, addr

    def shutdown_request(self, request: Any) -> None:
        with self._active_lock:
            self._active_socks.discard(request)
        super().shutdown_request(request)

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError)):
            return
        super().handle_error(request, client_address)

    def close_active_connections(self) -> None:
        import socket

        with self._active_lock:
            socks = list(self._active_socks)
            self._active_socks.clear()
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass


class BlenderSceneBridgeServer:
    """Loopback HTTP/1.1 Keep-Alive JSON-RPC server running inside Blender."""

    def __init__(
        self,
        bpy_mod: Any,
        host: str = "127.0.0.1",
        port: int = AGENT_PORT_START,
        token: Optional[str] = None,
        allow_owner_instance: bool = False,
        is_owner_port: Optional[bool] = None,
        auto_pump_mock: bool = False,
        dispatch_fn: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> None:
        if host not in ALLOWED_LOOPBACK_HOSTS:
            raise ValueError(f"Security refusal: bridge MUST bind to loopback only (got '{host}')")
        self.host = host
        self.requested_port = int(port)
        self.port = self.requested_port
        self.token = token or secrets.token_urlsafe(32)
        self.allow_owner_instance = bool(allow_owner_instance)
        self.is_owner_port = bool(is_owner_port) if is_owner_port is not None else (self.requested_port == OWNER_DEFAULT_PORT)
        self._auto_pump_mock = auto_pump_mock
        self.dispatcher = MainThreadDispatcher(bpy_mod=bpy_mod, dispatch_fn=dispatch_fn)
        self._httpd: Optional[_ReusableHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.request_count = 0

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, status: int, obj: Dict[str, Any], close: bool = False) -> None:
                raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
                if close:
                    self.close_connection = True
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close" if close else "keep-alive")
                self.end_headers()
                self.wfile.write(raw)

            def _authed(self) -> bool:
                auth = self.headers.get("Authorization", "")
                return auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip(), srv.token)

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/health":
                    if not self._authed():
                        self._send(401, {"ok": False, "error": "Unauthorized"})
                        return
                    self._send(
                        200,
                        {
                            "ok": True,
                            "running": srv.is_alive(),
                            "pid": os.getpid(),
                            "port": srv.port,
                            "is_owner_port": srv.is_owner_port,
                            "allow_owner_instance": srv.allow_owner_instance,
                            "requests": srv.request_count,
                        },
                    )
                    return
                self._send(404, {"ok": False, "error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._authed():
                    self._send(401, {"ok": False, "error": "Unauthorized: invalid or missing Bearer token"}, close=True)
                    return
                if self.path not in ("/rpc", "/"):
                    self._send(404, {"ok": False, "error": "Unknown endpoint; POST /rpc"}, close=True)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 16 * 1024 * 1024:
                    self._send(400, {"ok": False, "error": "Invalid Content-Length"})
                    return
                try:
                    req = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception as exc:
                    self._send(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
                    return

                srv.request_count += 1
                rpc_id = req.get("id")
                method = str(req.get("method", ""))
                params = req.get("params") or {}

                if method in FORBIDDEN_METHODS:
                    self._send(
                        403,
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "error": {"code": -32601, "message": "Arbitrary execute_code is forbidden in open-blender-scene-bridge."},
                        },
                    )
                    return

                owner_flag = bool(
                    req.get("owner_instance")
                    or params.get("owner_instance")
                    or self.headers.get("X-Pipe-Owner-Instance", "").lower() == "true"
                )
                if srv.is_owner_port and not (owner_flag and srv.allow_owner_instance):
                    self._send(
                        403,
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "error": {
                                "code": -32003,
                                "message": f"Owner Blender port {srv.port} guard: refused without explicit owner_instance=True opt-in.",
                            },
                        },
                    )
                    return

                try:
                    clean_params = {k: v for k, v in params.items() if k != "owner_instance"}
                    result = srv.dispatcher.submit(method, clean_params)
                    self._send(200, {"jsonrpc": "2.0", "id": rpc_id, "result": result})
                except Exception as exc:
                    self._send(200, {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32000, "message": str(exc)}})

        return Handler

    def is_alive(self) -> bool:
        return bool(self._httpd is not None and self._thread is not None and self._thread.is_alive())

    def start(self, start_timers: bool = True) -> Tuple[str, int]:
        if start_timers:
            self.dispatcher.start(auto_pump_mock=self._auto_pump_mock)
        else:
            self.dispatcher._running = True
        self._httpd = _ReusableHTTPServer((self.host, self.requested_port), self._make_handler())
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            name=f"blender-bridge-http-{self.port}",
            daemon=True,
        )
        self._thread.start()
        return self.host, self.port

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.close_active_connections()
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self.dispatcher.stop()


def main(argv: Optional[List[str]] = None) -> int:
    raw = list(argv) if argv is not None else sys.argv[1:]
    if "--" in raw:
        raw = raw[raw.index("--") + 1 :]
    parser = argparse.ArgumentParser(description="Open Blender Scene Bridge (GPL-3.0-or-later)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=AGENT_PORT_START)
    parser.add_argument("--token", default=os.environ.get("BLENDER_BRIDGE_TOKEN", ""))
    parser.add_argument("--allow-owner-instance", action="store_true")
    args = parser.parse_args(raw)

    import bpy  # type: ignore[import-not-found]

    srv = BlenderSceneBridgeServer(
        bpy,
        host=args.host,
        port=args.port,
        token=args.token or secrets.token_urlsafe(32),
        allow_owner_instance=args.allow_owner_instance,
    )
    is_bg = bool(getattr(bpy.app, "background", False))
    host, port = srv.start(start_timers=not is_bg)
    sys.stderr.write(json.dumps({"listening": f"http://{host}:{port}/rpc", "pid": os.getpid(), "background": is_bg}) + "\n")
    sys.stderr.flush()
    if is_bg:
        stop_ev = threading.Event()
        try:
            srv.dispatcher.run_blocking_loop(stop_ev)
        except KeyboardInterrupt:
            pass
        finally:
            stop_ev.set()
            srv.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
