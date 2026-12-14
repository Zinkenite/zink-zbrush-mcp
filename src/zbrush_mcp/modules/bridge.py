"""Bridge module for communication between MCP server and ZBrush.

Supports multiple communication modes:
- Socket: Async TCP socket connection to ZBrush plugin (with auto-reconnect)
- File: File-based polling for command/response
- Batch: Launch ZBrush in batch mode for each command
"""

import asyncio
import json
import os
import subprocess
import tempfile
import time
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, Optional

from ..models import BridgeMode, ConnectionConfig


class BridgeError(Exception):
    """Exception raised for bridge communication errors."""


class ZBrushBridge(ABC):
    """Abstract base class for ZBrush communication bridges."""

    @abstractmethod
    async def connect(self) -> bool:
        """Establish connection to ZBrush."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Close connection to ZBrush."""

    @abstractmethod
    async def send_command(
        self,
        command_type: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Send a command to ZBrush and return the response."""

    @abstractmethod
    def is_connected(self) -> bool:
        """Check if connection is active."""


class SocketBridge(ZBrushBridge):
    """Async TCP socket communication with the ZBrush bridge plugin."""

    def __init__(self, host: str = "localhost", port: int = 9877, timeout: float = 60.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._connected = False
        self._lock = asyncio.Lock()

    async def connect(self) -> bool:
        """Connect to the ZBrush socket server."""
        await self._close_stream()
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                timeout=min(self.timeout, 10.0),
            )
            self._connected = True
            return True
        except Exception as e:
            self._connected = False
            raise BridgeError(f"Failed to connect to ZBrush at {self.host}:{self.port}: {e}")

    async def _close_stream(self) -> None:
        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass
        self._reader = None
        self._writer = None
        self._connected = False

    async def disconnect(self) -> None:
        """Close socket connection."""
        await self._close_stream()

    async def _send_once(
        self,
        command_type: str,
        params: Dict[str, Any],
        effective_timeout: float,
    ) -> Dict[str, Any]:
        if not self._connected or self._reader is None or self._writer is None:
            await self.connect()

        assert self._reader is not None and self._writer is not None
        request_id = uuid.uuid4().hex
        command = {
            "id": request_id,
            "type": command_type,
            "params": params,
        }
        message = (json.dumps(command) + "\n").encode("utf-8")

        self._writer.write(message)
        await asyncio.wait_for(self._writer.drain(), timeout=effective_timeout)

        decoder = json.JSONDecoder()
        response_buffer = ""
        deadline = time.monotonic() + effective_timeout

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()

            chunk = await asyncio.wait_for(self._reader.read(65536), timeout=remaining)
            if not chunk:
                raise EOFError("Connection closed before complete response")

            response_buffer += chunk.decode("utf-8", errors="replace")

            while response_buffer:
                if "\n" in response_buffer:
                    line, rest = response_buffer.split("\n", 1)
                    line = line.strip()
                    if not line:
                        response_buffer = rest
                        continue
                    try:
                        response = json.loads(line)
                        response_buffer = rest
                    except json.JSONDecodeError:
                        break
                else:
                    stripped = response_buffer.lstrip()
                    if not stripped:
                        response_buffer = ""
                        break
                    try:
                        response, end_idx = decoder.raw_decode(stripped)
                        response_buffer = stripped[end_idx:].lstrip()
                    except json.JSONDecodeError:
                        break

                resp_id = response.get("id")
                if resp_id is None or resp_id == request_id:
                    return response

    async def send_command(
        self,
        command_type: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Send command over socket, transparently reconnecting once on stale socket."""
        effective_timeout = float(timeout) if timeout is not None else self.timeout
        payload = params or {}

        async with self._lock:
            for attempt in range(2):
                try:
                    return await self._send_once(command_type, payload, effective_timeout)
                except asyncio.TimeoutError:
                    await self._close_stream()
                    raise BridgeError(
                        f"Command '{command_type}' timed out after {effective_timeout}s"
                    )
                except (ConnectionResetError, BrokenPipeError, EOFError, OSError) as e:
                    await self._close_stream()
                    if attempt == 0:
                        try:
                            await self.connect()
                            continue
                        except BridgeError:
                            pass
                    raise BridgeError(f"Command '{command_type}' failed: {e}")
                except BridgeError:
                    raise
                except Exception as e:
                    await self._close_stream()
                    raise BridgeError(f"Command '{command_type}' failed: {e}")

        raise BridgeError(f"Command '{command_type}' failed after reconnect")

    def is_connected(self) -> bool:
        """Check if socket is connected."""
        return (
            self._connected
            and self._writer is not None
            and not self._writer.is_closing()
        )


class FileBridge(ZBrushBridge):
    """File-based communication with ZBrush plugin."""

    def __init__(
        self,
        file_dir: Optional[str] = None,
        timeout: float = 60.0,
        poll_interval: float = 0.1,
    ):
        self.file_dir = Path(file_dir) if file_dir else Path(tempfile.gettempdir()) / "zbrush_mcp"
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._connected = False

        self.command_file = self.file_dir / "command.json"
        self.response_file = self.file_dir / "response.json"
        self.status_file = self.file_dir / "status.json"

    async def connect(self) -> bool:
        try:
            self.file_dir.mkdir(parents=True, exist_ok=True)
            for f in (self.command_file, self.response_file):
                if f.exists():
                    f.unlink()

            status = {"mcp_ready": True, "timestamp": time.time()}
            self.status_file.write_text(json.dumps(status), encoding="utf-8")

            start = time.monotonic()
            while time.monotonic() - start < self.timeout:
                if self._check_zbrush_ready():
                    self._connected = True
                    return True
                await asyncio.sleep(self.poll_interval)

            raise BridgeError("ZBrush plugin not responding")
        except BridgeError:
            raise
        except Exception as e:
            raise BridgeError(f"Failed to initialize file bridge: {e}")

    def _check_zbrush_ready(self) -> bool:
        try:
            if self.status_file.exists():
                status = json.loads(self.status_file.read_text(encoding="utf-8"))
                return bool(status.get("zbrush_ready", False))
        except Exception:
            pass
        return False

    async def disconnect(self) -> None:
        try:
            status = {"mcp_ready": False, "timestamp": time.time()}
            self.status_file.write_text(json.dumps(status), encoding="utf-8")
        except Exception:
            pass
        self._connected = False

    async def send_command(
        self,
        command_type: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not self._connected:
            await self.connect()

        effective_timeout = float(timeout) if timeout is not None else self.timeout
        command_id = str(uuid.uuid4())

        try:
            command = {
                "id": command_id,
                "type": command_type,
                "params": params or {},
                "timestamp": time.time(),
            }
            self.command_file.write_text(json.dumps(command), encoding="utf-8")

            start = time.monotonic()
            while time.monotonic() - start < effective_timeout:
                if self.response_file.exists():
                    try:
                        response = json.loads(self.response_file.read_text(encoding="utf-8"))
                        if response.get("id") == command_id:
                            self.response_file.unlink()
                            self.command_file.unlink()
                            return response
                    except json.JSONDecodeError:
                        pass
                await asyncio.sleep(self.poll_interval)

            raise BridgeError(f"Command '{command_type}' timed out after {effective_timeout}s")
        except BridgeError:
            raise
        except Exception as e:
            raise BridgeError(f"Command '{command_type}' failed: {e}")

    def is_connected(self) -> bool:
        return self._connected and self._check_zbrush_ready()


class BatchBridge(ZBrushBridge):
    """Batch mode communication - launches ZBrush for each command."""

    def __init__(self, zbrush_path: Optional[str] = None, timeout: float = 60.0):
        self.zbrush_path = zbrush_path or self._find_zbrush()
        self.timeout = timeout
        self._connected = False
        self._temp_dir = Path(tempfile.gettempdir()) / "zbrush_mcp_batch"

    def _find_zbrush(self) -> str:
        if os.name == "nt":
            candidates = [
                r"C:\Program Files\Maxon ZBrush 2026\ZBrush.exe",
                r"C:\Program Files\Maxon ZBrush 2025\ZBrush.exe",
                r"C:\Program Files\Maxon ZBrush 2024\ZBrush.exe",
                r"C:\Program Files\Pixologic\ZBrush 2022\ZBrush.exe",
            ]
        else:
            candidates = [
                "/Applications/Maxon ZBrush 2026/ZBrush.app/Contents/MacOS/ZBrush",
                "/Applications/Maxon ZBrush 2025/ZBrush.app/Contents/MacOS/ZBrush",
                "/Applications/Maxon ZBrush 2024/ZBrush.app/Contents/MacOS/ZBrush",
                "/Applications/ZBrush 2022/ZBrush.app/Contents/MacOS/ZBrush",
            ]

        for path in candidates:
            if os.path.exists(path):
                return path

        env_path = os.environ.get("ZBRUSH_PATH")
        if env_path and os.path.exists(env_path):
            return env_path

        raise BridgeError(
            "Could not find ZBrush. Set ZBRUSH_PATH environment variable "
            "or pass zbrush_path to configuration."
        )

    async def connect(self) -> bool:
        if not os.path.exists(self.zbrush_path):
            raise BridgeError(f"ZBrush not found at: {self.zbrush_path}")
        self._temp_dir.mkdir(parents=True, exist_ok=True)
        self._connected = True
        return True

    async def disconnect(self) -> None:
        self._connected = False

    async def send_command(
        self,
        command_type: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not self._connected:
            await self.connect()

        effective_timeout = float(timeout) if timeout is not None else self.timeout
        command_id = str(uuid.uuid4())
        script_path = self._temp_dir / f"cmd_{command_id}.py"
        result_path = self._temp_dir / f"result_{command_id}.json"

        try:
            script = self._generate_script(command_type, params or {}, str(result_path))
            script_path.write_text(script, encoding="utf-8")

            process = await asyncio.create_subprocess_exec(
                self.zbrush_path,
                "-batch",
                "-script",
                str(script_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            try:
                await asyncio.wait_for(process.wait(), timeout=effective_timeout)
            except asyncio.TimeoutError:
                process.kill()
                raise BridgeError(f"Command '{command_type}' timed out after {effective_timeout}s")

            if result_path.exists():
                return json.loads(result_path.read_text(encoding="utf-8"))
            raise BridgeError(f"Command '{command_type}' did not produce result")
        finally:
            for f in (script_path, result_path):
                if f.exists():
                    try:
                        f.unlink()
                    except Exception:
                        pass

    def _generate_script(self, command_type: str, params: Dict[str, Any], result_path: str) -> str:
        bridge_file = str(
            Path(__file__).resolve().parents[3] / "zbrush_plugin" / "mcp_bridge.py"
        )
        return f'''
import importlib.util
import json

def execute_command():
    command = {{"id": "batch", "type": {repr(command_type)}, "params": {json.dumps(params)}}}
    result_path = {repr(result_path)}
    try:
        spec = importlib.util.spec_from_file_location("zbrush_mcp_bridge", {repr(bridge_file)})
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        bridge = mod.ZBrushMCPBridge()
        resp = bridge._execute_command(command)
        with open(result_path, "w", encoding="utf-8") as f:
            json.dump(resp, f)
    except Exception as e:
        with open(result_path, "w", encoding="utf-8") as f:
            json.dump({{"status": "error", "message": str(e)}}, f)

execute_command()
'''

    def is_connected(self) -> bool:
        return self._connected


def create_bridge(config: ConnectionConfig) -> ZBrushBridge:
    """Factory function to create appropriate bridge based on config."""
    if config.bridge_mode == BridgeMode.SOCKET:
        return SocketBridge(
            host=config.host,
            port=config.port,
            timeout=config.timeout,
        )
    if config.bridge_mode == BridgeMode.FILE:
        return FileBridge(
            file_dir=config.file_dir,
            timeout=config.timeout,
        )
    if config.bridge_mode == BridgeMode.BATCH:
        return BatchBridge(
            zbrush_path=config.zbrush_path,
            timeout=config.timeout,
        )
    raise ValueError(f"Unknown bridge mode: {config.bridge_mode}")
