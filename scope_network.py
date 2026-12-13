"""SCPI transport for a Windows Ethernet connection."""

from __future__ import annotations

import ctypes as C
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Interface
import json
from pathlib import Path
import os
import secrets
import socket
import struct
import subprocess
import time


PORT = 5025
BROADCAST = b"\xff" * 6
NO_MAC = b"\0" * 6
NO_IP = b"\0" * 4
ARP = b"\x08\x06"
IPV4 = b"\x08\x00"
SYN, ACK, FIN, RST, PSH = 2, 16, 1, 4, 8
SEQ_MASK = 0xffffffff


@dataclass(frozen=True)
class Adapter:
    name: str
    guid: str
    mac: bytes
    addresses: tuple[IPv4Interface, ...]


def wired_adapters() -> list[Adapter]:
    script = r"""
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new()
    $result = @(Get-NetAdapter -Physical -ErrorAction Stop |
      Where-Object { $_.Status -eq 'Up' -and $_.MediaType -eq '802.3' } |
      ForEach-Object {
        $adapter = $_
        @{
          name = $adapter.Name
          guid = [string]$adapter.InterfaceGuid
          mac = $adapter.MacAddress
          addresses = @(Get-NetIPAddress -InterfaceIndex $adapter.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.AddressState -eq 'Preferred' } |
            ForEach-Object { "$($_.IPAddress)/$($_.PrefixLength)" })
        }
      })
    ConvertTo-Json -InputObject $result -Compress -Depth 4
    """
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, encoding="utf-8", errors="replace", timeout=6,
            creationflags=subprocess.CREATE_NO_WINDOW, check=True,
        )
        return [
            Adapter(item["name"], item["guid"], bytes.fromhex(item["mac"].replace("-", "")),
                    tuple(IPv4Interface(address) for address in item["addresses"]))
            for item in json.loads(result.stdout)
        ]
    except (subprocess.SubprocessError, OSError, ValueError) as error:
        raise OSError("无法读取 Windows 有线网卡状态") from error


class SocketTransport:
    def __init__(self, ip: str, source: str, timeout: float):
        self.sock = socket.create_connection((ip, PORT), timeout, (source, 0))
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def sendall(self, data: bytes) -> None:
        self.sock.sendall(data)

    def receive(self, timeout: float) -> bytes:
        self.sock.settimeout(timeout)
        data = self.sock.recv(65536)
        if not data:
            raise ConnectionError("示波器已关闭连接")
        return data

    def close(self) -> None:
        self.sock.close()


class PacketHeader(C.Structure):
    _fields_ = [("seconds", C.c_long), ("microseconds", C.c_long),
                ("captured", C.c_uint32), ("length", C.c_uint32)]


class PacketCapture:
    """Read and write frames on one physical wired interface using WinPcap or Npcap."""

    def __init__(self, adapter: Adapter):
        self.adapter = adapter
        try:
            npcap = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "Npcap"
            if npcap.is_dir():
                with os.add_dll_directory(str(npcap)):
                    self.lib = C.CDLL(str(npcap / "wpcap.dll"))
            else:
                self.lib = C.CDLL("wpcap.dll")
        except OSError as error:
            raise OSError("跨网段直连需要可访问的 Npcap 或 WinPcap") from error
        lib = self.lib
        lib.pcap_open_live.argtypes = (C.c_char_p, C.c_int, C.c_int, C.c_int, C.c_char_p)
        lib.pcap_open_live.restype = C.c_void_p
        lib.pcap_next_ex.argtypes = (
            C.c_void_p, C.POINTER(C.POINTER(PacketHeader)), C.POINTER(C.POINTER(C.c_ubyte)),
        )
        lib.pcap_sendpacket.argtypes = (C.c_void_p, C.c_char_p, C.c_int)
        lib.pcap_geterr.argtypes = (C.c_void_p,)
        lib.pcap_geterr.restype = C.c_char_p
        lib.pcap_close.argtypes = (C.c_void_p,)
        lib.pcap_close.restype = None
        lib.pcap_setnonblock.argtypes = (C.c_void_p, C.c_int, C.c_char_p)
        error_buffer = C.create_string_buffer(256)
        device = ("\\Device\\NPF_" + adapter.guid).encode("ascii")
        self.handle = lib.pcap_open_live(device, 1600, 0, 2, error_buffer)
        if not self.handle:
            raise OSError(f"无法打开有线网口 {adapter.name} 的抓包接口")
        if lib.pcap_setnonblock(self.handle, 1, error_buffer):
            self.close()
            raise OSError("无法启用有线网口抓包")
        self.header = C.POINTER(PacketHeader)()
        self.packet = C.POINTER(C.c_ubyte)()

    def close(self) -> None:
        if self.handle:
            self.lib.pcap_close(self.handle)
            self.handle = None

    def frames(self, timeout: float):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = self.lib.pcap_next_ex(self.handle, C.byref(self.header), C.byref(self.packet))
            if result < 0:
                raise OSError("直连网口已不可用")
            if not result:
                time.sleep(0.001)
                continue
            frame = C.string_at(self.packet, self.header.contents.captured)
            if len(frame) >= 14 and frame[6:12] != self.adapter.mac:
                yield frame

    def send(self, mac: bytes, protocol: bytes, payload: bytes) -> None:
        frame = (mac + self.adapter.mac + protocol + payload).ljust(60, b"\0")
        if self.lib.pcap_sendpacket(self.handle, frame, len(frame)):
            raise OSError("有线网口发送失败")

    def arp(self, operation: int, mac: bytes, source: bytes, target: bytes) -> None:
        header = struct.pack("!HHBBH", 1, 0x0800, 6, 4, operation)
        target_mac = mac if operation == 2 else NO_MAC
        self.send(mac, ARP, header + self.adapter.mac + source + target_mac + target)

    def resolve(self, target: IPv4Address) -> bytes:
        for _ in range(2):
            self.arp(1, BROADCAST, NO_IP, target.packed)
            for frame in self.frames(0.55):
                if frame[12:14] == ARP and len(frame) >= 42 and frame[28:32] == target.packed:
                    return frame[6:12]
        raise TimeoutError(f"有线网口未收到 {target} 的 ARP 应答")


def checksum(data: bytes) -> bytes:
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    total = (total & 65535) + (total >> 16)
    return struct.pack("!H", ~(total + (total >> 16)) & 65535)


class DirectTransport:
    """Single TCP stream over the wire when the instrument is outside the host subnet.

    The stream has its own on-link IPv4 address. It does not add addresses or routes
    to Windows. SCPI requests are short, and only one request is in flight.
    """

    def __init__(self, adapter: Adapter, ip: str, mac: bytes | None):
        self.capture = PacketCapture(adapter)
        self.peer_ip = IPv4Address(ip).packed
        self.send_sequence = secrets.randbits(32)
        self.receive_sequence = 0
        self.port = 49152 + secrets.randbelow(16384)
        self.ip_id = secrets.randbits(16)
        self.queued = bytearray()
        self.open = False
        try:
            self.peer_mac = mac or self.capture.resolve(IPv4Address(ip))
            self.local_ip = self.available_address()
            self.connect()
        except Exception:
            self.capture.close()
            raise

    def available_address(self) -> bytes:
        last = self.peer_ip[-1]
        # Try addresses in the peer's own /29 first, avoiding its gateway in most setups.
        for number in sorted(range(1, 255), key=lambda value: (abs(value - last), -value)):
            if number == last or number % 8 in (0, 7):
                continue
            candidate = self.peer_ip[:3] + bytes([number])
            if any(address.ip.packed == candidate for address in self.capture.adapter.addresses):
                continue
            self.capture.arp(1, BROADCAST, NO_IP, candidate)
            in_use = any(
                frame[12:14] == ARP and len(frame) >= 42
                and (frame[28:32] == candidate
                     or (frame[28:32] == NO_IP and frame[38:42] == candidate))
                for frame in self.capture.frames(0.28)
            )
            if not in_use:
                return candidate
        raise OSError("无法选择直连通信使用的临时源地址")

    def send_segment(self, flags: int, data: bytes = b"", options: bytes = b"") -> None:
        fields = ((5 + len(options) // 4) << 12) | flags
        tcp = struct.pack("!HHIIHHHH", self.port, PORT, self.send_sequence,
                          self.receive_sequence, fields, 32768, 0, 0) + options + data
        pseudo = self.local_ip + self.peer_ip + struct.pack("!BBH", 0, 6, len(tcp))
        tcp = tcp[:16] + checksum(pseudo + tcp) + tcp[18:]
        self.ip_id = (self.ip_id + 1) & 65535
        ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(tcp), self.ip_id,
                         0x4000, 64, 6, 0, self.local_ip, self.peer_ip)
        self.capture.send(self.peer_mac, IPV4, ip[:10] + checksum(ip) + ip[12:] + tcp)

    def segments(self, timeout: float):
        for frame in self.capture.frames(timeout):
            if frame[6:12] != self.peer_mac:
                continue
            if frame[12:14] == ARP and len(frame) >= 42:
                if frame[20:22] == b"\0\1" and frame[28:32] == self.peer_ip and frame[38:42] == self.local_ip:
                    self.capture.arp(2, self.peer_mac, self.local_ip, self.peer_ip)
                continue
            if frame[12:14] != IPV4 or len(frame) < 54 or frame[23] != 6 or frame[26:34] != self.peer_ip + self.local_ip:
                continue
            start = 14 + 4 * (frame[14] & 15)
            end = 14 + int.from_bytes(frame[16:18], "big")
            segment = frame[start:end]
            if len(segment) < 20:
                continue
            source, destination, seq, ack, fields = struct.unpack_from("!HHIIH", segment)
            if (source, destination) == (PORT, self.port):
                yield seq, ack, fields & 0x1ff, segment[4 * (fields >> 12):]

    def connect(self) -> None:
        expected = (self.send_sequence + 1) & SEQ_MASK
        for _ in range(2):
            self.send_segment(SYN, options=b"\x02\x04\x05\xb4")
            for sequence, acknowledgement, flags, _ in self.segments(0.8):
                if flags & RST:
                    raise ConnectionRefusedError("对端未启用 SCPI TCP 端口 5025")
                if flags & (SYN | ACK) == SYN | ACK and acknowledgement == expected:
                    self.send_sequence = expected
                    self.receive_sequence = (sequence + 1) & SEQ_MASK
                    self.send_segment(ACK)
                    self.open = True
                    return
        raise TimeoutError("示波器未回应 TCP 连接")

    def accept(self, sequence: int, flags: int, data: bytes) -> None:
        if flags & RST:
            raise ConnectionError("示波器重置了直连连接")
        if data or flags & FIN:
            if sequence == self.receive_sequence:
                self.queued.extend(data)
                self.receive_sequence = (sequence + len(data) + bool(flags & FIN)) & SEQ_MASK
                if flags & FIN:
                    self.open = False
            self.send_segment(ACK)

    def sendall(self, data: bytes) -> None:
        if not self.open or len(data) > 512:
            raise ConnectionError("直连会话不可用")
        initial = self.send_sequence
        expected = (initial + len(data)) & SEQ_MASK
        for _ in range(3):
            self.send_sequence = initial
            self.send_segment(PSH | ACK, data)
            self.send_sequence = expected
            for sequence, acknowledgement, flags, payload in self.segments(0.4):
                self.accept(sequence, flags, payload)
                if flags & ACK and acknowledgement == expected:
                    return
        raise TimeoutError("示波器未确认指令")

    def receive(self, timeout: float) -> bytes:
        if not self.queued and self.open:
            for sequence, _, flags, payload in self.segments(timeout):
                self.accept(sequence, flags, payload)
                if self.queued or not self.open:
                    break
        if self.queued:
            data = bytes(self.queued)
            self.queued.clear()
            return data
        if not self.open:
            raise ConnectionError("示波器已关闭直连会话")
        raise TimeoutError("等待示波器数据超时")

    def close(self) -> None:
        try:
            if self.open:
                self.send_segment(FIN | ACK)
                self.send_sequence = (self.send_sequence + 1) & SEQ_MASK
                for sequence, _, flags, payload in self.segments(0.18):
                    self.accept(sequence, flags, payload)
                    if not self.open:
                        break
        except OSError:
            pass
        finally:
            self.open = False
            self.capture.close()


def open_transport(adapter: Adapter, ip: str, mac: bytes | None = None):
    target = IPv4Address(ip)
    for address in adapter.addresses:
        if target in address.network and target != address.ip:
            return SocketTransport(ip, str(address.ip), 1.1), "TCP/IP"
    return DirectTransport(adapter, ip, mac), "跨网段直连"


def discover(adapter: Adapter, seconds: float = 4.0) -> list[tuple[str, bytes | None]]:
    """Discover neighbors only on the selected, physical Ethernet interface."""
    try:
        capture = PacketCapture(adapter)
    except OSError:
        return socket_discovery(adapter)
    try:
        own_ips = {address.ip for address in adapter.addresses}
        for address in adapter.addresses:
            # Bound active discovery to small on-link networks.
            if address.network.num_addresses <= 256:
                for target in address.network.hosts():
                    if target not in own_ips:
                        capture.arp(1, BROADCAST, address.ip.packed, target.packed)
        found = {}
        for frame in capture.frames(seconds):
            if frame[12:14] == ARP and len(frame) >= 42:
                ip = IPv4Address(frame[28:32])
                if ip.is_unspecified and frame[20:22] == b"\0\1":
                    # A directly attached instrument may probe its own static address.
                    ip = IPv4Address(frame[38:42])
            elif frame[12:14] == IPV4 and len(frame) >= 34:
                ip = IPv4Address(frame[26:30])
            else:
                continue
            if ip.is_unspecified or ip.is_multicast or ip in own_ips or frame[6] & 1:
                continue
            found[str(ip)] = frame[6:12]
            if len(found) >= 32:
                break
        return list(found.items())
    finally:
        capture.close()


def socket_discovery(adapter: Adapter) -> list[tuple[str, None]]:
    def has_scpi(item):
        target, source = item
        try:
            transport = SocketTransport(target, source, 0.36)
        except OSError:
            return None
        transport.close()
        return target

    endpoints = [
        (str(target), str(address.ip))
        for address in adapter.addresses if address.network.num_addresses <= 256
        for target in address.network.hosts() if target != address.ip
    ]
    with ThreadPoolExecutor(max_workers=32) as workers:
        return [(target, None) for target in workers.map(has_scpi, endpoints) if target]
