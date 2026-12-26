"""Pure-stdlib PCAP/PCAPNG wire protocol decoder for StowageTussle (异象竞逐).

Decodes all verified UE bit-shifted (0..7) structures without external dependencies:
- FStowageTussleShopData: 4-slot normal shop + 8-slot free-choose shop (item_id, quality, sold, is_free)
- FStowageTussleItemData: single item updates (36B) and full board snapshots (4 + 36*N bytes)
- FLatticeWarehouseItemData: item placement/move/rotate events (35B)
- StowageTussleGold: exact gold balance updates & round gold grant deltas
- FStowageTussleItemCoolDownData: base CD, haste, and effective CD tuples

Supports dynamic NTE dedicated server UDP ports (e.g. 30132, 30230, ...) and O(new-bytes)
incremental live reading via `IncrementalPcapReader`.
"""

from __future__ import annotations

import struct
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

from .data import INT_TO_QUALITY, normalize_item_id
from .geometry import PlacedItem
from .shop import ShopOffer


@dataclass
class BoardSnapshot:
    pkt_index: int
    timestamp: float
    direction: str
    items: List[PlacedItem]


@dataclass
class ItemUpdateEvent:
    pkt_index: int
    timestamp: float
    direction: str
    kind: str  # 'item_data' or 'lattice_move'
    item: PlacedItem


@dataclass
class CooldownEntry:
    base_cd: float
    haste: float
    actual_cd: float
    extra_haste: float
    internal_id: int


@dataclass
class ProgressState:
    pkt_index: int
    timestamp: float
    round_num: int
    wins: int
    retries: int
    last_result: str
    mode: int  # 1=常规赛, 2=竞技赛


@dataclass
class PcapStateSummary:
    pcap_path: str
    udp_packets: int
    latest_gold: Optional[int] = None
    gold_history: List[Tuple[int, float, int]] = field(default_factory=list)
    latest_shop: List[ShopOffer] = field(default_factory=list)
    latest_free_offers: List[ShopOffer] = field(default_factory=list)
    shop_events: int = 0
    latest_refresh_count: Optional[int] = None
    latest_refresh_cost: Optional[int] = None
    latest_progress: Optional[ProgressState] = None
    progress_events: int = 0
    board_snapshots: List[BoardSnapshot] = field(default_factory=list)
    item_updates: List[ItemUpdateEvent] = field(default_factory=list)
    latest_cooldowns: List[CooldownEntry] = field(default_factory=list)
    detected_server_ports: List[int] = field(default_factory=list)


def _is_private_ipv4(b0: int, b1: int) -> bool:
    return b0 == 10 or (b0 == 192 and b1 == 168) or (b0 == 172 and 16 <= b1 <= 31) or b0 == 127


def _extract_udp_info(pkt: bytes) -> Optional[Tuple[int, int, str, bytes]]:
    """Return (sport, dport, direction, udp_payload) from Ethernet or raw IPv4 frame."""
    if len(pkt) <= 42:
        return None
    ip_off = -1
    if pkt[12:14] == b"\x08\x00" and pkt[23] == 17:
        ip_off = 14
    elif len(pkt) > 32 and (pkt[4] >> 4) == 4 and pkt[13] == 17:
        ip_off = 4
    if ip_off < 0:
        return None

    ihl = (pkt[ip_off] & 0x0F) * 4
    uoff = ip_off + ihl
    if uoff + 8 > len(pkt):
        return None
    sport, dport, ulen = struct.unpack_from(">HHH", pkt, uoff)
    end = min(len(pkt), uoff + ulen)
    src_priv = _is_private_ipv4(pkt[ip_off + 12], pkt[ip_off + 13])
    dst_priv = _is_private_ipv4(pkt[ip_off + 16], pkt[ip_off + 17])
    if dst_priv and not src_priv:
        direction = "s2c"
    elif src_priv and not dst_priv:
        direction = "c2s"
    else:
        direction = "s2c" if sport < dport else "c2s"
    return sport, dport, direction, pkt[uoff + 8 : end]


def iter_pcap_udp(path: Path | str, server_port: int = 0) -> Iterator[Tuple[int, float, str, bytes]]:
    """Yield (pkt_index, timestamp, direction, udp_payload) from a .pcap or .pcapng file using pure stdlib.

    When `server_port == 0` (default), accepts ALL captured UDP packets (works with dynamic DS ports
    like 30132, 30230, etc.) and infers `s2c` vs `c2s` from RFC1918 LAN IP direction.
    """
    data = Path(path).read_bytes()
    if len(data) < 24:
        return
    magic = struct.unpack_from("<I", data, 0)[0]
    idx = 0

    if magic in (0xA1B2C3D4, 0xA1B23C4D):
        off = 24
        nano = magic == 0xA1B23C4D
        while off + 16 <= len(data):
            ts_s, ts_sub, incl, _orig = struct.unpack_from("<IIII", data, off)
            if off + 16 + incl > len(data):
                break
            pkt = data[off + 16 : off + 16 + incl]
            off += 16 + incl
            res = _extract_udp_info(pkt)
            if res is not None:
                sport, dport, direction, pay = res
                if server_port == 0 or sport == server_port or dport == server_port:
                    if server_port > 0:
                        direction = "s2c" if sport == server_port else "c2s"
                    ts = ts_s + ts_sub * (1e-9 if nano else 1e-6)
                    yield idx, ts, direction, pay
                idx += 1
    elif magic == 0x0A0D0D0A:
        off = 0
        while off + 12 <= len(data):
            btype, blen = struct.unpack_from("<II", data, off)
            if blen < 12 or off + blen > len(data):
                break
            if btype == 6 and off + 28 <= len(data):  # Enhanced Packet Block
                ts_hi, ts_lo, caplen = struct.unpack_from("<III", data, off + 12)
                pkt = data[off + 28 : off + 28 + caplen]
                res = _extract_udp_info(pkt)
                if res is not None:
                    sport, dport, direction, pay = res
                    if server_port == 0 or sport == server_port or dport == server_port:
                        if server_port > 0:
                            direction = "s2c" if sport == server_port else "c2s"
                        ts = ((ts_hi << 32) | ts_lo) * 1e-6
                        yield idx, ts, direction, pay
                    idx += 1
            off += blen


def shift_bytes(data: bytes, shift: int) -> bytes:
    """Bit-shift a byte stream right by `shift` bits (0..7) at C speed, matching UE NetBitWriter alignment."""
    if shift == 0:
        return data
    n = len(data) - 1
    if n <= 0:
        return b""
    val = int.from_bytes(data, "little") >> shift
    return (val & ((1 << (n * 8)) - 1)).to_bytes(n, "little")


def _is_valid_item_name(name: str) -> bool:
    if name == "None":
        return True
    return name.startswith("StowageTussleItem_") and 20 <= len(name) <= 24


def _parse_shop_body(body: bytes) -> Tuple[List[ShopOffer], List[ShopOffer]]:
    """Parse FStowageTussleShopData payload into (normal_offers, free_offers)."""
    if len(body) < 4:
        return [], []
    cnt = struct.unpack_from("<I", body, 0)[0]
    if not (1 <= cnt <= 12):
        return [], []
    off = 4
    normal: List[ShopOffer] = []
    free: List[ShopOffer] = []
    for _ in range(cnt):
        if off + 4 > len(body):
            break
        nl = struct.unpack_from("<I", body, off)[0]
        if not (4 <= nl <= 32) or off + 4 + nl + 22 > len(body):
            break
        name = body[off + 4 : off + 4 + nl - 1].decode("ascii", "replace")
        rem = body[off + 4 + nl : off + 4 + nl + 22]
        off += 4 + nl + 22
        if not _is_valid_item_name(name):
            continue
        if name == "None":
            continue
        qual_int = rem[9]
        if qual_int > 4:
            continue
        is_free = rem[14] == 1
        sold = rem[18] == 1
        iid = normalize_item_id(name)
        q = INT_TO_QUALITY[qual_int]
        if is_free:
            free.append(ShopOffer(len(free), iid, q, sold=sold, is_free=True))
        else:
            normal.append(ShopOffer(len(normal), iid, q, sold=sold, is_free=False))
    return normal, free


def _parse_item_data_body(body: bytes) -> Tuple[List[PlacedItem], bool]:
    """Parse FStowageTussleItemData payload. Returns (items, is_array_snapshot)."""
    if len(body) < 16:
        return [], False
    first_u32 = struct.unpack_from("<I", body, 0)[0]
    if 18 <= first_u32 <= 28 and 4 + first_u32 + 10 <= len(body):
        raw_name = body[4 : 4 + first_u32 - 1]
        if raw_name.startswith(b"StowageTussleItem_"):
            name = raw_name.decode("ascii", "replace")
            x, y = struct.unpack_from("<ii", body, 4 + first_u32)
            rot = body[4 + first_u32 + 8]
            qual = body[4 + first_u32 + 9]
            if 0 <= x <= 10 and 0 <= y <= 10 and rot <= 3 and qual <= 4:
                return [PlacedItem(name, qual, x, y, rot)], False

    if 1 <= first_u32 <= 35:
        cnt = first_u32
        off = 4
        out: List[PlacedItem] = []
        for _ in range(cnt):
            if off + 4 > len(body):
                break
            nl = struct.unpack_from("<I", body, off)[0]
            if not (18 <= nl <= 28) or off + 4 + nl + 10 > len(body):
                break
            raw_name = body[off + 4 : off + 4 + nl - 1]
            if not raw_name.startswith(b"StowageTussleItem_"):
                break
            name = raw_name.decode("ascii", "replace")
            x, y = struct.unpack_from("<ii", body, off + 4 + nl)
            rot = body[off + 4 + nl + 8]
            qual = body[off + 4 + nl + 9]
            off += 4 + nl + 10
            if 0 <= x <= 10 and 0 <= y <= 10 and rot <= 3 and qual <= 4:
                out.append(PlacedItem(name, qual, x, y, rot))
        if out:
            return out, True
    return [], False


def _parse_lattice_body(body: bytes) -> Optional[PlacedItem]:
    if len(body) < 30:
        return None
    nl = struct.unpack_from("<I", body, 0)[0]
    if not (18 <= nl <= 28) or 4 + nl + 9 > len(body):
        return None
    raw_name = body[4 : 4 + nl - 1]
    if not raw_name.startswith(b"StowageTussleItem_"):
        return None
    name = raw_name.decode("ascii", "replace")
    x, y = struct.unpack_from("<ii", body, 4 + nl)
    rot = body[4 + nl + 8]
    if 0 <= x <= 10 and 0 <= y <= 10 and rot <= 3:
        return PlacedItem(name, "WHITE", x, y, rot)
    return None


def _parse_cooldown_body(body: bytes) -> List[CooldownEntry]:
    if len(body) < 4:
        return []
    cnt = struct.unpack_from("<I", body, 0)[0]
    if not (1 <= cnt <= 30) or 4 + cnt * 37 > len(body):
        return []
    out: List[CooldownEntry] = []
    for i in range(cnt):
        o = 4 + i * 37
        f0, f1, f2, f3, f4, f5, f6 = struct.unpack_from("<7f", body, o)
        iid = struct.unpack_from("<I", body, o + 28)[0]
        if 0.5 <= f0 <= 60.0 and 0.5 <= f2 <= 60.0:
            out.append(CooldownEntry(base_cd=f0, haste=f1, actual_cd=f2, extra_haste=f5, internal_id=iid))
    return out


def _parse_progress_body(body: bytes) -> Optional[Tuple[int, int, int, str, int]]:
    """Parse FStowageTussleProgressData payload into (round, wins, retries, last_result, mode)."""
    if len(body) < 24:
        return None
    rnd, wins, retries, slen = struct.unpack_from("<4I", body, 0)
    if not (1 <= rnd <= 20 and 0 <= wins <= 20 and 0 <= retries <= 10 and 16 <= slen <= 64):
        return None
    if 16 + slen > len(body):
        return None
    raw_s = body[16 : 16 + slen - 1]
    if not raw_s.startswith(b"EStowageTussleRoundResult::"):
        return None
    res_str = raw_s.decode("ascii", "replace").split("::", 1)[1]
    mode = 0
    tail_off = 16 + slen
    if tail_off + 5 <= len(body):
        mode = struct.unpack_from("<I", body, tail_off + 1)[0]
    return rnd, wins, retries, res_str, mode


TAG_SHOP = b"FStowageTussleShopData\x00"
TAG_ITEM = b"FStowageTussleItemData\x00"
TAG_LATTICE = b"FLatticeWarehouseItemData\x00"
TAG_CD = b"FStowageTussleItemCoolDownData\x00"
TAG_GOLD = b"StowageTussleGold\x00"
TAG_PROGRESS = b"FStowageTussleProgressData\x00"


def _process_udp_payload(summary: PcapStateSummary, pkt_idx: int, ts: float, direction: str, pay: bytes) -> bool:
    """Decode one UDP packet payload into `summary`. Returns True if any StowageTussle event was decoded."""
    summary.udp_packets += 1
    if len(pay) < 40:
        return False

    matched = False
    for sh in range(8):
        sb = shift_bytes(pay, sh)

        if direction == "s2c":
            pos = sb.find(TAG_SHOP)
            while pos >= 0:
                after = pos + len(TAG_SHOP)
                if after + 8 <= len(sb):
                    sz = struct.unpack_from("<I", sb, after + 4)[0]
                    if 40 <= sz <= 1024 and after + 8 + sz <= len(sb):
                        normal, free = _parse_shop_body(sb[after + 8 : after + 8 + sz])
                        if normal or free:
                            summary.shop_events += 1
                            if normal:
                                summary.latest_shop = normal
                                if pos >= 20:
                                    hdr = sb[pos - 20 : pos]
                                    if hdr[6:8] == b"\x03\x02" and hdr[15:20] == b"\x12\x17\x00\x00\x00":
                                        rcnt = (struct.unpack_from("<I", hdr, 0)[0] >> 15) & 0xFF
                                        rcost = (struct.unpack_from("<I", hdr, 8)[0] >> 15) & 0xFF
                                        if 0 <= rcnt <= 50 and 0 <= rcost <= 20:
                                            summary.latest_refresh_count = rcnt
                                            summary.latest_refresh_cost = rcost
                            summary.latest_free_offers = free
                            matched = True
                pos = sb.find(TAG_SHOP, pos + len(TAG_SHOP))

            ppos = sb.find(TAG_PROGRESS)
            while ppos >= 0:
                after = ppos + len(TAG_PROGRESS)
                if after + 8 <= len(sb):
                    sz = struct.unpack_from("<I", sb, after + 4)[0]
                    if 24 <= sz <= 256 and after + 8 + sz <= len(sb):
                        pr = _parse_progress_body(sb[after + 8 : after + 8 + sz])
                        if pr is not None:
                            rnd, wins, retries, res_str, mode = pr
                            summary.latest_progress = ProgressState(
                                pkt_index=pkt_idx,
                                timestamp=ts,
                                round_num=rnd,
                                wins=wins,
                                retries=retries,
                                last_result=res_str,
                                mode=mode,
                            )
                            summary.progress_events += 1
                            matched = True
                ppos = sb.find(TAG_PROGRESS, ppos + len(TAG_PROGRESS))

            gpos = sb.find(TAG_GOLD)
            while gpos >= 0:
                after = gpos + len(TAG_GOLD)
                if after + 16 <= len(sb) and sb[after : after + 4] == b"\x00\x00\x00\x00":
                    bal = struct.unpack_from("<I", sb, after + 12)[0]
                    if 0 <= bal <= 5000:
                        summary.latest_gold = bal
                        summary.gold_history.append((pkt_idx, ts, bal))
                        matched = True
                gpos = sb.find(TAG_GOLD, gpos + len(TAG_GOLD))

            cpos = sb.find(TAG_CD)
            while cpos >= 0:
                after = cpos + len(TAG_CD)
                if after + 8 <= len(sb):
                    sz = struct.unpack_from("<I", sb, after + 4)[0]
                    if 41 <= sz <= 2048 and after + 8 + sz <= len(sb):
                        cds = _parse_cooldown_body(sb[after + 8 : after + 8 + sz])
                        if cds:
                            summary.latest_cooldowns = cds
                            matched = True
                cpos = sb.find(TAG_CD, cpos + len(TAG_CD))

        ipos = sb.find(TAG_ITEM)
        while ipos >= 0:
            after = ipos + len(TAG_ITEM)
            if after + 8 <= len(sb):
                sz = struct.unpack_from("<I", sb, after + 4)[0]
                if 20 <= sz <= 2048 and after + 8 + sz <= len(sb):
                    items, is_arr = _parse_item_data_body(sb[after + 8 : after + 8 + sz])
                    if items:
                        if is_arr:
                            summary.board_snapshots.append(BoardSnapshot(pkt_idx, ts, direction, items))
                        else:
                            summary.item_updates.append(
                                ItemUpdateEvent(pkt_idx, ts, direction, "item_data", items[0])
                            )
                        matched = True
            ipos = sb.find(TAG_ITEM, ipos + len(TAG_ITEM))

        lpos = sb.find(TAG_LATTICE)
        while lpos >= 0:
            after = lpos + len(TAG_LATTICE)
            if after + 8 <= len(sb):
                sz = struct.unpack_from("<I", sb, after + 4)[0]
                if 25 <= sz <= 128 and after + 8 + sz <= len(sb):
                    it = _parse_lattice_body(sb[after + 8 : after + 8 + sz])
                    if it is not None:
                        summary.item_updates.append(
                            ItemUpdateEvent(pkt_idx, ts, direction, "lattice_move", it)
                        )
                        matched = True
            lpos = sb.find(TAG_LATTICE, lpos + len(TAG_LATTICE))

    return matched


def parse_pcap_state(pcap_path: Path | str, server_port: int = 0) -> PcapStateSummary:
    """Scan a PCAP/PCAPNG capture and extract latest shop, free offers, gold, boards, and cooldowns."""
    summary = PcapStateSummary(pcap_path=str(pcap_path), udp_packets=0)
    for pkt_idx, ts, direction, pay in iter_pcap_udp(pcap_path, server_port=server_port):
        _process_udp_payload(summary, pkt_idx, ts, direction, pay)
    return summary


class IncrementalPcapReader:
    """O(new-bytes) live tail reader for a growing classic `.pcap` file written with `sync=True`."""

    def __init__(self, pcap_path: Path | str, server_port: int = 0) -> None:
        self.pcap_path = Path(pcap_path)
        self.server_port = server_port
        self.summary = PcapStateSummary(pcap_path=str(self.pcap_path), udp_packets=0)
        self._offset = 0
        self._nano = False
        self._header_parsed = False
        self._pkt_idx = 0
        self._seen_ports: set[int] = set()
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self.summary = PcapStateSummary(pcap_path=str(self.pcap_path), udp_packets=0)
            self._offset = 0
            self._header_parsed = False
            self._pkt_idx = 0
            self._seen_ports.clear()

    def poll(self) -> Tuple[PcapStateSummary, bool]:
        """Thread-safe read of newly appended packets since last poll. Returns (summary, had_new_game_event)."""
        with self._lock:
            if not self.pcap_path.exists():
                return self.summary, False
            size = self.pcap_path.stat().st_size
            if size < self._offset:
                self.summary = PcapStateSummary(pcap_path=str(self.pcap_path), udp_packets=0)
                self._offset = 0
                self._header_parsed = False
                self._pkt_idx = 0
                self._seen_ports.clear()
            if size <= self._offset:
                return self.summary, False

            had_event = False
            with self.pcap_path.open("rb") as f:
                if not self._header_parsed:
                    if size < 24:
                        return self.summary, False
                    hdr = f.read(24)
                    magic = struct.unpack_from("<I", hdr, 0)[0]
                    if magic not in (0xA1B2C3D4, 0xA1B23C4D):
                        self.summary = parse_pcap_state(self.pcap_path, server_port=self.server_port)
                        self._offset = size
                        return self.summary, True
                    self._nano = magic == 0xA1B23C4D
                    self._offset = 24
                    self._header_parsed = True

                f.seek(self._offset)
                chunk = f.read()

            off = 0
            n = len(chunk)
            while off + 16 <= n:
                ts_s, ts_sub, incl, _orig = struct.unpack_from("<IIII", chunk, off)
                # Guard against partial/zeroed frames so _offset never skips unread regions
                if incl == 0 or incl > 65535 or off + 16 + incl > n:
                    break
                pkt = chunk[off + 16 : off + 16 + incl]
                off += 16 + incl
                res = _extract_udp_info(pkt)
                if res is not None:
                    sport, dport, direction, pay = res
                    if self.server_port == 0 or sport == self.server_port or dport == self.server_port:
                        if self.server_port > 0:
                            direction = "s2c" if sport == self.server_port else "c2s"
                        ts = ts_s + ts_sub * (1e-9 if self._nano else 1e-6)
                        matched = _process_udp_payload(self.summary, self._pkt_idx, ts, direction, pay)
                        if matched:
                            had_event = True
                            srv_port = sport if direction == "s2c" else dport
                            if srv_port not in self._seen_ports:
                                self._seen_ports.add(srv_port)
                                self.summary.detected_server_ports = sorted(self._seen_ports)
                    self._pkt_idx += 1

            self._offset += off
            return self.summary, had_event
