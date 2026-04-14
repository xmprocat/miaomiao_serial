#!/usr/bin/env python3
"""
Serial MCP Server - Claude Code Integration
Provides stdio-based MCP protocol for serial port communication
Compatible with Claude Code MCP add command

Usage:
    claude mcp add --transport stdio miaomiao_serial -- python "D:/miaomiao_serial/miaomiao_serial/serial_stdio_server.py"

Or with custom port/baudrate:
    claude mcp add --transport stdio miaomiao_serial -- python "D:/miaomiao_serial/miaomiao_serial/serial_stdio_server.py" -- --port COM17 --baudrate 115200
"""

import sys
import os
import json
import asyncio
import argparse
import threading
import time
from typing import Dict, Any, List, Optional
from datetime import datetime

# === SETUP VENDORED PACKAGES ===
def setup_vendored_packages():
    """Add vendored packages to Python path"""
    # Get the directory where this script is located
    script_dir = os.path.dirname(os.path.abspath(__file__))
    pyserial_path = os.path.join(script_dir, 'pyserial')

    if os.path.exists(pyserial_path) and pyserial_path not in sys.path:
        sys.path.insert(0, pyserial_path)

setup_vendored_packages()

try:
    import serial
    import serial.tools.list_ports
except ImportError as e:
    print(f"Error: Could not import serial: {e}", file=sys.stderr)
    sys.exit(1)


class SerialPort:
    """Thread-safe serial port wrapper with robust error handling"""

    def __init__(self, port: str, baudrate: int = 115200, timeout: float = 1.0):
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self._serial: Optional[serial.Serial] = None
        self._lock = threading.Lock()
        self._read_thread: Optional[threading.Thread] = None
        self._running = False
        self._buffer: List[Dict[str, Any]] = []
        self._buffer_lock = threading.Lock()
        self._max_buffer = 10000  # Keep last 10k lines
        self._bytes_read = 0
        self._bytes_written = 0
        self._read_errors = 0
        self._write_errors = 0
        self._last_error: Optional[str] = None
        self._reconnect_attempts = 0
        self._max_reconnect = 3
        self._partial_line: str = ""  # Store incomplete lines

    def open(self) -> bool:
        """Open the serial port"""
        with self._lock:
            try:
                self._serial = serial.Serial(
                    port=self.port,
                    baudrate=self.baudrate,
                    timeout=self.timeout,
                    write_timeout=1.0,
                    bytesize=serial.EIGHTBITS,
                    parity=serial.PARITY_NONE,
                    stopbits=serial.STOPBITS_ONE,
                    xonxoff=False,
                    rtscts=False,
                    dsrdtr=False
                )
                self._running = True
                self._bytes_read = 0
                self._bytes_written = 0
                self._read_errors = 0
                self._write_errors = 0
                self._reconnect_attempts = 0

                # Start read thread
                self._read_thread = threading.Thread(target=self._read_loop, daemon=True)
                self._read_thread.start()
                return True
            except serial.SerialException as e:
                self._last_error = f"Failed to open port: {e}"
                print(f"ERROR: {self._last_error}", file=sys.stderr)
                return False
            except Exception as e:
                self._last_error = f"Unexpected error opening port: {e}"
                print(f"ERROR: {self._last_error}", file=sys.stderr)
                return False

    def close(self):
        """Close the serial port gracefully"""
        self._running = False
        with self._lock:
            if self._serial:
                try:
                    if self._serial.is_open:
                        self._serial.close()
                except Exception as e:
                    print(f"Error closing port: {e}", file=sys.stderr)
                finally:
                    self._serial = None

    def is_open(self) -> bool:
        """Check if port is open and healthy"""
        if self._serial is None:
            return False
        try:
            return self._serial.is_open
        except Exception:
            return False

    def check_health(self) -> Dict[str, Any]:
        """Get port health statistics"""
        with self._buffer_lock:
            buffer_size = len(self._buffer)
        return {
            "connected": self.is_open(),
            "port": self.port,
            "baudrate": self.baudrate,
            "bytes_read": self._bytes_read,
            "bytes_written": self._bytes_written,
            "read_errors": self._read_errors,
            "write_errors": self._write_errors,
            "buffer_size": buffer_size,
            "last_error": self._last_error,
            "reconnect_attempts": self._reconnect_attempts
        }

    def _read_loop(self):
        """Background thread to read serial data with error handling"""
        while self._running:
            try:
                if not self.is_open():
                    time.sleep(0.1)
                    continue

                # Check if there's data waiting
                try:
                    waiting = self._serial.in_waiting
                except serial.SerialException:
                    self._handle_disconnect()
                    continue

                if waiting > 0:
                    # Read available data (limit to prevent blocking)
                    to_read = min(waiting, 4096)
                    try:
                        data = self._serial.read(to_read)
                        self._bytes_read += len(data)

                        # Process line by line with robust newline handling
                        text = self._decode_data(data)
                        if text:
                            # Get partial line with lock protection
                            with self._buffer_lock:
                                partial = self._partial_line
                                self._partial_line = ""

                            # Combine with any partial line from previous read
                            text = partial + text

                            # Normalize all line endings to \n
                            # Handle \r\n (Windows), \r (old Mac), \n (Unix)
                            text = text.replace('\r\n', '\n').replace('\r', '\n')

                            lines = text.split('\n')
                            with self._buffer_lock:
                                # Process all lines except the last one (which may be incomplete)
                                for i, line in enumerate(lines[:-1]):
                                    line = line.strip('\r')
                                    if line:
                                        self._buffer.append({
                                            'timestamp': datetime.now().isoformat(),
                                            'data': line,
                                            'raw_length': len(line)
                                        })
                                # Keep the last part as partial line if it doesn't end with newline
                                if lines and not text.endswith('\n'):
                                    self._partial_line = lines[-1]
                                elif lines and text.endswith('\n'):
                                    # Last line was empty (trailing newline), process it
                                    if lines[-1]:
                                        self._buffer.append({
                                            'timestamp': datetime.now().isoformat(),
                                            'data': lines[-1],
                                            'raw_length': len(lines[-1])
                                        })
                                    self._partial_line = ""

                                # Trim buffer if needed (FIFO - keep newest)
                                if len(self._buffer) > self._max_buffer:
                                    # Remove oldest entries
                                    excess = len(self._buffer) - self._max_buffer
                                    self._buffer = self._buffer[excess:]
                    except serial.SerialException as e:
                        self._read_errors += 1
                        self._last_error = f"Read error: {e}"
                        if "disconnected" in str(e).lower() or "permission" in str(e).lower():
                            self._handle_disconnect()
                else:
                    time.sleep(0.01)  # Small sleep to prevent CPU spinning

            except Exception as e:
                self._read_errors += 1
                self._last_error = f"Read loop error: {e}"
                print(f"Read loop error: {e}", file=sys.stderr)
                time.sleep(0.1)

    def _decode_data(self, data: bytes) -> str:
        """Decode binary data with multiple encoding fallback"""
        # Try UTF-8 first
        try:
            return data.decode('utf-8')
        except UnicodeDecodeError:
            pass
        # Try latin-1 (ISO-8859-1)
        try:
            return data.decode('latin-1')
        except UnicodeDecodeError:
            pass
        # Fallback: replace errors
        return data.decode('utf-8', errors='replace')

    def _handle_disconnect(self):
        """Handle unexpected disconnection"""
        print(f"WARNING: Port {self.port} disconnected", file=sys.stderr)
        self._running = False
        if self._reconnect_attempts < self._max_reconnect:
            self._reconnect_attempts += 1
            print(f"Attempting reconnect {self._reconnect_attempts}/{self._max_reconnect}...", file=sys.stderr)
            time.sleep(1)
            if self.open():
                print("Reconnected successfully", file=sys.stderr)

    def write(self, data: str) -> bool:
        """Write data to serial port with error handling"""
        with self._lock:
            try:
                if not self.is_open():
                    self._last_error = "Port not open"
                    return False

                # Convert to bytes and write
                encoded = (data + '\n').encode('utf-8')
                bytes_written = self._serial.write(encoded)
                self._serial.flush()
                self._bytes_written += bytes_written
                return True

            except serial.SerialException as e:
                self._write_errors += 1
                self._last_error = f"Write error: {e}"
                print(f"Write error: {e}", file=sys.stderr)
                if "disconnected" in str(e).lower():
                    self._handle_disconnect()
                return False
            except Exception as e:
                self._write_errors += 1
                self._last_error = f"Unexpected write error: {e}"
                print(f"Unexpected write error: {e}", file=sys.stderr)
                return False

    def read_buffer(self, lines: int = 100) -> List[Dict[str, Any]]:
        """Read from internal buffer (non-destructive), includes partial line if any"""
        with self._buffer_lock:
            # Return newest lines
            result = self._buffer[-lines:]
            # Also include partial line if exists
            if self._partial_line:
                result.append({
                    'timestamp': datetime.now().isoformat(),
                    'data': self._partial_line,
                    'raw_length': len(self._partial_line),
                    'partial': True  # Mark as partial/incomplete
                })
            return result

    def clear_buffer(self):
        """Clear the read buffer"""
        with self._buffer_lock:
            self._buffer.clear()
            self._partial_line = ""


class SerialMCPServer:
    """MCP Server for Serial Communication"""

    def __init__(self, default_port: str = "COM17", default_baudrate: int = 115200):
        self.default_port = default_port
        self.default_baudrate = default_baudrate
        self.serial_port: Optional[SerialPort] = None
        self.protocol_version = "2024-11-05"
        self.server_name = "serial-mcp-server"
        self.server_version = "1.0.0"

    def get_tools(self) -> List[Dict[str, Any]]:
        """Get MCP tool definitions"""
        return [
            {
                "name": "serial_connect",
                "description": "Connect to a serial port. Must be called before other serial operations.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "port": {
                            "type": "string",
                            "description": "Serial port (e.g., COM17, /dev/ttyUSB0). Default: COM17"
                        },
                        "baudrate": {
                            "type": "integer",
                            "description": "Baud rate (default: 115200)",
                            "default": 115200
                        }
                    }
                }
            },
            {
                "name": "serial_disconnect",
                "description": "Disconnect from the serial port",
                "inputSchema": {
                    "type": "object",
                    "properties": {}
                }
            },
            {
                "name": "serial_send",
                "description": "Send data to the connected serial device",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "data": {
                            "type": "string",
                            "description": "Data to send to the device (newline is automatically appended)"
                        }
                    },
                    "required": ["data"]
                }
            },
            {
                "name": "serial_read",
                "description": "Read recent data from serial port buffer",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "lines": {
                            "type": "integer",
                            "description": "Number of lines to read (default: 50)",
                            "default": 50
                        }
                    }
                }
            },
            {
                "name": "serial_list_ports",
                "description": "List all available serial ports on the system",
                "inputSchema": {
                    "type": "object",
                    "properties": {}
                }
            },
            {
                "name": "serial_status",
                "description": "Get connection status and information",
                "inputSchema": {
                    "type": "object",
                    "properties": {}
                }
            },
            {
                "name": "serial_clear_buffer",
                "description": "Clear the serial data buffer",
                "inputSchema": {
                    "type": "object",
                    "properties": {}
                }
            }
        ]

    def send_response(self, response: Dict[str, Any]):
        """Send JSON-RPC response to stdout"""
        print(json.dumps(response), flush=True)

    async def handle_tool_call(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Handle a tool call"""

        if tool_name == "serial_connect":
            port = arguments.get("port", self.default_port)
            baudrate = arguments.get("baudrate", self.default_baudrate)

            # Close existing connection if any
            if self.serial_port:
                self.serial_port.close()

            self.serial_port = SerialPort(port, baudrate)
            success = self.serial_port.open()

            if success:
                return {
                    "success": True,
                    "message": f"Connected to {port} at {baudrate} baud",
                    "port": port,
                    "baudrate": baudrate
                }
            else:
                return {
                    "success": False,
                    "message": f"Failed to connect to {port}",
                    "error": "CONNECTION_FAILED"
                }

        elif tool_name == "serial_disconnect":
            if self.serial_port:
                self.serial_port.close()
                self.serial_port = None
                return {
                    "success": True,
                    "message": "Disconnected from serial port"
                }
            return {
                "success": True,
                "message": "No connection to close"
            }

        elif tool_name == "serial_send":
            if not self.serial_port or not self.serial_port.is_open():
                return {
                    "success": False,
                    "message": "Not connected to any serial port",
                    "error": "NOT_CONNECTED"
                }

            data = arguments.get("data", "")
            success = self.serial_port.write(data)

            if success:
                return {
                    "success": True,
                    "message": f"Sent: {data}",
                    "data": data
                }
            else:
                return {
                    "success": False,
                    "message": "Failed to send data",
                    "error": "WRITE_FAILED"
                }

        elif tool_name == "serial_read":
            if not self.serial_port or not self.serial_port.is_open():
                return {
                    "success": False,
                    "message": "Not connected to any serial port",
                    "error": "NOT_CONNECTED"
                }

            lines = arguments.get("lines", 50)
            buffer_data = self.serial_port.read_buffer(lines)

            return {
                "success": True,
                "data": buffer_data,
                "count": len(buffer_data)
            }

        elif tool_name == "serial_list_ports":
            try:
                ports = []
                for port in serial.tools.list_ports.comports():
                    ports.append({
                        "device": port.device,
                        "description": port.description,
                        "manufacturer": port.manufacturer or "Unknown",
                        "vid": port.vid,
                        "pid": port.pid
                    })
                return {
                    "success": True,
                    "ports": ports,
                    "count": len(ports)
                }
            except Exception as e:
                return {
                    "success": False,
                    "message": f"Failed to list ports: {e}",
                    "error": str(e)
                }

        elif tool_name == "serial_status":
            if not self.serial_port:
                return {
                    "connected": False,
                    "message": "Not connected"
                }

            health = self.serial_port.check_health()
            return health

        elif tool_name == "serial_clear_buffer":
            if not self.serial_port or not self.serial_port.is_open():
                return {
                    "success": False,
                    "message": "Not connected to any serial port",
                    "error": "NOT_CONNECTED"
                }

            self.serial_port.clear_buffer()
            return {
                "success": True,
                "message": "Buffer cleared"
            }

        else:
            return {
                "success": False,
                "message": f"Unknown tool: {tool_name}",
                "error": "UNKNOWN_TOOL"
            }

    async def handle_request(self, request: Dict[str, Any]):
        """Handle an MCP request"""
        try:
            method = request.get("method")
            request_id = request.get("id")

            if method == "initialize":
                self.send_response({
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": self.protocol_version,
                        "capabilities": {
                            "tools": {}
                        },
                        "serverInfo": {
                            "name": self.server_name,
                            "version": self.server_version
                        }
                    }
                })

            elif method == "notifications/initialized":
                pass  # Server is ready

            elif method == "tools/list":
                tools = self.get_tools()
                self.send_response({
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"tools": tools}
                })

            elif method == "tools/call":
                params = request.get("params", {})
                tool_name = params.get("name")
                arguments = params.get("arguments", {})

                result = await self.handle_tool_call(tool_name, arguments)

                self.send_response({
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(result, indent=2)
                            }
                        ]
                    }
                })

            else:
                self.send_response({
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {
                        "code": -32601,
                        "message": f"Method not found: {method}"
                    }
                })

        except Exception as e:
            print(f"Error handling request: {e}", file=sys.stderr)
            self.send_response({
                "jsonrpc": "2.0",
                "id": request.get("id"),
                "error": {
                    "code": -32603,
                    "message": f"Internal error: {e}"
                }
            })

    async def run(self):
        """Run the MCP server"""
        print("Serial MCP Server started", file=sys.stderr)

        buffer = ""

        for line in sys.stdin:
            buffer += line

            try:
                request = json.loads(buffer)
                buffer = ""
                await self.handle_request(request)
            except json.JSONDecodeError:
                continue
            except Exception as e:
                print(f"Error: {e}", file=sys.stderr)
                buffer = ""


async def main():
    """Main entry point"""
    parser = argparse.ArgumentParser(description="Serial MCP Server")
    parser.add_argument("--port", default="COM17", help="Default serial port")
    parser.add_argument("--baudrate", type=int, default=115200, help="Default baud rate")
    args = parser.parse_args()

    server = SerialMCPServer(default_port=args.port, default_baudrate=args.baudrate)
    await server.run()


if __name__ == "__main__":
    asyncio.run(main())