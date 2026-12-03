import builtins
import importlib.util
import struct
import sys
from pathlib import Path
from types import ModuleType


COMMON_DIR = Path(__file__).resolve().parent.parent / "alpaca" / "common"


def _load_link_modules(monkeypatch):
  micropython = ModuleType("micropython")
  micropython.const = lambda x: x
  micropython.native = lambda fn: fn

  now = [0]
  utime = ModuleType("utime")
  utime.ticks_ms = lambda: now[0]
  utime.ticks_diff = lambda a, b: a - b
  utime.sleep = lambda _s: None

  monkeypatch.setitem(sys.modules, "micropython", micropython)
  monkeypatch.setitem(sys.modules, "utime", utime)
  monkeypatch.setitem(sys.modules, "ustruct", struct)
  monkeypatch.setattr(builtins, "const", lambda x: x, raising=False)

  cmd_spec = importlib.util.spec_from_file_location("command", COMMON_DIR / "command.py")
  cmd_mod = importlib.util.module_from_spec(cmd_spec)
  monkeypatch.setitem(sys.modules, "command", cmd_mod)
  cmd_spec.loader.exec_module(cmd_mod)

  link_spec = importlib.util.spec_from_file_location("link", COMMON_DIR / "link.py")
  link_mod = importlib.util.module_from_spec(link_spec)
  monkeypatch.setitem(sys.modules, "link", link_mod)
  link_spec.loader.exec_module(link_mod)
  return cmd_mod, link_mod


class _FakeUART:
  def __init__(self, stale_chunks=(), reply=b""):
    self._stale = [bytearray(c) for c in stale_chunks]
    self._reply = bytearray(reply)
    self._written = bytearray()
    self.read_calls = []

  def any(self):
    if self._stale:
      return len(self._stale[0])
    return len(self._reply)

  def read(self, n=None):
    self.read_calls.append(n)
    if n is None:
      raise AssertionError("unbounded uart.read() blocks for full UART timeout when RX is empty")
    if self._stale:
      chunk = self._stale[0]
      take = bytes(chunk[:n])
      del chunk[:n]
      if not chunk:
        self._stale.pop(0)
      return take
    take = bytes(self._reply[:n])
    del self._reply[:n]
    return take

  def write(self, data):
    self._written += data


def test_call_skips_blocking_read_when_rx_empty(monkeypatch):
  cmd, link_mod = _load_link_modules(monkeypatch)
  # Reply frame: OK (0x00), length 1, payload 0x01
  uart = _FakeUART(reply=bytes((link_mod.OK, 1, 1)))
  link = link_mod.Link(uart)

  # Only expose the reply once the request frame is written, mirroring real hardware.
  pending_reply = bytes((link_mod.OK, 1, 1))
  uart._reply = bytearray()
  orig_write = uart.write
  def write_and_reply(data):
    orig_write(data)
    uart._reply.extend(pending_reply)
  uart.write = write_and_reply

  assert link.call(cmd.PING) == 1
  assert None not in uart.read_calls


def test_call_drains_stale_bytes_without_blocking(monkeypatch):
  cmd, link_mod = _load_link_modules(monkeypatch)
  uart = _FakeUART(stale_chunks=(b"\xaa\xbb", b"\xcc"))
  orig_write = uart.write
  def write_and_reply(data):
    assert not uart._stale, "stale RX bytes must be drained before writing request"
    orig_write(data)
    uart._reply.extend(bytes((link_mod.OK, 1, 42)))
  uart.write = write_and_reply

  link = link_mod.Link(uart)
  assert link.call(cmd.PING) == 42
  assert None not in uart.read_calls
  assert uart.read_calls[:2] == [2, 1]
