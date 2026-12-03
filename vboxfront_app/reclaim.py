"""How much `modifymedium --compact` would give back, before running it.

Compacting a VDI drops the blocks that are allocated in the file but hold
nothing but zeros, then moves the remaining blocks down and truncates the
file. The listing cannot predict that: the gap between capacity and size on
disk is space never allocated, not space compact can free. This module reads
the image itself — the header, the block map, and the allocated blocks — and
counts what compacting would actually drop. No VBoxManage call and no VBoxSVC
are involved, and nothing is written.

The VDI layout (checked against `internalcommands dumphdinfo` on 7.2.22,
which prints these fields by name):

- 0x40 signature 0xbeda107f, 0x44 version (major 1).
- 0x4c image type: 1 dynamic, 2 fixed, 3 undo, 4 differencing.
- 0x154 offBlocks, 0x158 offData: where the block map and the data start.
- 0x170 cbDisk (u64), 0x178 cbBlock, 0x17c cbBlockExtra, 0x180 cBlocks,
  0x184 cBlocksAllocated.
- The block map is cBlocks little-endian u32 entries: 0xffffffff for a block
  never allocated, 0xfffffffe for one already known to be zero, otherwise the
  index of the block in the data area. Block *i*'s data starts at
  offData + i * (cbBlockExtra + cbBlock) + cbBlockExtra.

Caveats the result reports rather than hides:

- Fixed images are never shrunk by compacting.
- An encrypted image's blocks are ciphertext: zeros in the guest are not
  zeros in the file, so it cannot be estimated this way.
- A differencing image's zero block may be hiding data in its parent, and
  then it is kept. The count is an upper bound there.
- A disk a running VM writes changes while it is read.

Domain-level: no Qt, so the CLI and tests can use it directly.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import struct

from .locate import VDI_SIGNATURE

VDI_TYPE_NAMES = {1: "dynamic", 2: "fixed", 3: "undo", 4: "differencing"}
VDI_BLOCK_FREE = 0xFFFFFFFF
VDI_BLOCK_ZERO = 0xFFFFFFFE
#: Read this much of a block first: most data blocks are told apart from
#: zero blocks within it, and the rest of the block is then skipped.
PROBE_BYTES = 64 * 1024
READ_CHUNK = 1024 * 1024
_ZEROS = bytes(READ_CHUNK)


@dataclass
class VdiLayout:
    path: str
    version: int
    image_type: int
    off_blocks: int
    off_data: int
    disk_size: int
    block_size: int
    block_extra: int
    blocks: int
    allocated: int

    @property
    def type_name(self) -> str:
        return VDI_TYPE_NAMES.get(self.image_type, f"type {self.image_type}")

    @property
    def stride(self) -> int:
        return self.block_extra + self.block_size


def read_vdi_layout(path: str) -> VdiLayout:
    """The header fields compacting depends on; ValueError if not a VDI 1.x."""
    with open(path, "rb") as handle:
        head = handle.read(0x188)
    if len(head) < 0x188:
        raise ValueError("too short to be a VDI image")
    signature, version = struct.unpack_from("<II", head, 0x40)
    if signature != VDI_SIGNATURE:
        raise ValueError("not a VDI image")
    if version >> 16 != 1:
        raise ValueError(f"VDI version {version >> 16}.{version & 0xffff} is not supported")
    image_type, = struct.unpack_from("<I", head, 0x4C)
    off_blocks, off_data = struct.unpack_from("<II", head, 0x154)
    disk_size, = struct.unpack_from("<Q", head, 0x170)
    block_size, block_extra, blocks, allocated = struct.unpack_from("<IIII", head, 0x178)
    if block_size == 0 or off_data < off_blocks + 4 * blocks:
        raise ValueError("inconsistent VDI header")
    return VdiLayout(path, version, image_type, off_blocks, off_data, disk_size,
                     block_size, block_extra, blocks, allocated)


@dataclass
class ReclaimEstimate:
    path: str
    image_type: str = ""
    block_size: int = 0
    blocks: int = 0
    #: Blocks the map points into the data area.
    allocated: int = 0
    #: Of those, how many held only zeros.
    zero_blocks: int = 0
    #: How many allocated blocks were read before stopping.
    scanned: int = 0
    file_size: int = 0
    #: Bytes past the last block the map can reach (left by earlier writes).
    slack_bytes: int = 0
    cancelled: bool = False
    error: str = ""
    note: str = ""

    @property
    def reclaimable_bytes(self) -> int:
        if self.image_type == "fixed" or self.error:
            return 0
        return self.zero_blocks * self.block_size + self.slack_bytes

    @property
    def complete(self) -> bool:
        return not self.cancelled and not self.error and self.scanned == self.allocated

    def to_dict(self) -> dict:
        return {
            "path": self.path, "type": self.image_type, "block_size": self.block_size,
            "blocks": self.blocks, "allocated": self.allocated,
            "zero_blocks": self.zero_blocks, "scanned": self.scanned,
            "file_size": self.file_size, "slack_bytes": self.slack_bytes,
            "reclaimable_bytes": self.reclaimable_bytes, "complete": self.complete,
            "error": self.error, "note": self.note,
        }


def _block_is_zero(handle, offset: int, length: int) -> bool:
    """True when `length` bytes at `offset` are all zero (or past the end)."""
    handle.seek(offset)
    probe = handle.read(min(PROBE_BYTES, length))
    if probe != _ZEROS[:len(probe)]:
        return False
    remaining = length - len(probe)
    if len(probe) < min(PROBE_BYTES, length):
        return True  # the file ends here; the missing bytes read as zeros
    while remaining > 0:
        chunk = handle.read(min(READ_CHUNK, remaining))
        if not chunk:
            return True
        if chunk != _ZEROS[:len(chunk)]:
            return False
        remaining -= len(chunk)
    return True


def estimate_reclaim(path: str, progress=None, cancelled=None,
                     encrypted: bool = False) -> ReclaimEstimate:
    """Count the zero blocks compacting `path` would drop.

    `progress(scanned, allocated)` is called now and then; `cancelled()` is
    polled between blocks, and a cancelled scan returns what it has counted.
    """
    result = ReclaimEstimate(path)
    if encrypted:
        result.error = ("encrypted: the file holds ciphertext, so its free space "
                        "cannot be told apart from data")
        return result
    try:
        layout = read_vdi_layout(path)
        result.file_size = os.path.getsize(path)
    except (OSError, ValueError) as e:
        result.error = str(e.strerror if isinstance(e, OSError) and e.strerror else e)
        return result
    result.image_type = layout.type_name
    result.block_size = layout.block_size
    result.blocks = layout.blocks
    if layout.image_type == 2:
        result.allocated = result.scanned = layout.allocated
        result.note = "fixed-size image: compacting never shrinks it"
        return result
    try:
        with open(path, "rb") as handle:
            handle.seek(layout.off_blocks)
            raw = handle.read(4 * layout.blocks)
            if len(raw) < 4 * layout.blocks:
                result.error = "the block map is truncated"
                return result
            entries = struct.unpack(f"<{layout.blocks}I", raw)
            indices = [e for e in entries if e not in (VDI_BLOCK_FREE, VDI_BLOCK_ZERO)]
            result.allocated = len(indices)
            highest = max(indices, default=-1)
            reach = layout.off_data + (highest + 1) * layout.stride
            result.slack_bytes = max(0, result.file_size - max(reach, layout.off_data))
            for count, index in enumerate(indices, 1):
                if cancelled and cancelled():
                    result.cancelled = True
                    break
                offset = layout.off_data + index * layout.stride + layout.block_extra
                if _block_is_zero(handle, offset, layout.block_size):
                    result.zero_blocks += 1
                result.scanned = count
                if progress and (count % 64 == 0 or count == len(indices)):
                    progress(count, len(indices))
    except OSError as e:
        result.error = e.strerror or str(e)
        return result
    if layout.image_type == 4:
        result.note = ("differencing image: a zero block that hides data in the "
                       "parent is kept, so this is an upper bound")
    return result


def reclaim_advice(estimate: ReclaimEstimate) -> str:
    """One line on what to do with an estimate."""
    if estimate.error:
        return f"Cannot estimate: {estimate.error}."
    if estimate.image_type == "fixed":
        return "Fixed-size image: compacting never shrinks it."
    if estimate.cancelled:
        return "Stopped before the end; the figure covers the blocks read so far."
    if estimate.reclaimable_bytes == 0:
        return ("Nothing to gain yet. Zero the free space inside the guest first — "
                "Linux: fstrim with discard on, or zerofree on an unmounted ext "
                "filesystem; Windows: sdelete -z — then estimate again.")
    return "Compact would give this back."
