"""What is inside an image: its container header, partition table and the
filesystems on it — read without a VM, a mount or root.

Two read-only VBoxManage calls do the reading:

- `internalcommands dumphdinfo <file>` prints the container's own header
  (block size, allocation, geometry, UUIDs) for VDI, VMDK and VHD alike. It
  opens the file read-only and needs no registration.
- `mediumio --disk=<uuid> cat --output=-` reads guest-visible bytes: the
  first megabyte for the partition table, then the start of each partition
  to recognise its filesystem by its magic number.

The partition table and filesystem parsing is plain Python over those bytes,
so it is tested without VirtualBox. The point of knowing the filesystem is
practical: it decides how to zero free space in the guest so that compacting
pays off — and tells you when it never will (an encrypted volume's free
space is indistinguishable from data).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import html
import re
import shlex
import struct
import subprocess
import uuid as uuidlib

from .commands import mediumio_cat_args
from .domain import format_bytes

SECTOR = 512
#: Enough for the MBR, the GPT header and 128 entries of 128 bytes.
TABLE_BYTES = 1024 * 1024
#: Enough for every superblock below (btrfs is at 64 KiB, ISO 9660 at 32 KiB).
PROBE_BYTES = 128 * 1024
MAX_PARTITIONS = 16
TIMEOUT = 60

MBR_TYPES = {
    0x01: "FAT12", 0x04: "FAT16 <32M", 0x05: "Extended", 0x06: "FAT16",
    0x07: "NTFS/exFAT/HPFS", 0x0B: "FAT32 (CHS)", 0x0C: "FAT32 (LBA)",
    0x0E: "FAT16 (LBA)", 0x0F: "Extended (LBA)", 0x11: "Hidden FAT12",
    0x12: "Recovery/diagnostic", 0x17: "Hidden NTFS", 0x1B: "Hidden FAT32",
    0x27: "Windows RE", 0x42: "Windows dynamic disk", 0x82: "Linux swap",
    0x83: "Linux", 0x85: "Linux extended", 0x8E: "Linux LVM", 0xA5: "FreeBSD",
    0xA6: "OpenBSD", 0xA8: "Apple UFS", 0xAF: "Apple HFS/HFS+", 0xEE: "GPT protective",
    0xEF: "EFI system", 0xFD: "Linux RAID",
}
EXTENDED_TYPES = {0x05, 0x0F, 0x85}

GPT_TYPES = {
    "c12a7328-f81f-11d2-ba4b-00a0c93ec93b": "EFI system",
    "21686148-6449-6e6f-744e-656564454649": "BIOS boot",
    "e3c9e316-0b5c-4db8-817d-f92df00215ae": "Microsoft reserved",
    "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7": "Microsoft basic data",
    "de94bba4-06d1-4d40-a16a-bfd50179d6ac": "Windows recovery",
    "5808c8aa-7e8f-42e0-85d2-e1e90434cfb3": "Windows LDM metadata",
    "af9b60a0-1431-4f62-bc68-3311714a69ad": "Windows LDM data",
    "0fc63daf-8483-4772-8e79-3d69d8477de4": "Linux filesystem",
    "0657fd6d-a4ab-43c4-84e5-0933c84b4f4f": "Linux swap",
    "e6d6d379-f507-44c2-a23c-238f2a3df928": "Linux LVM",
    "a19d880f-05fc-4d3b-a006-743f0f84911e": "Linux RAID",
    "4f68bce3-e8cd-4db1-96e7-fbcaf984b709": "Linux root (x86-64)",
    "933ac7e1-2eb4-4f13-b844-0e14e2aef915": "Linux /home",
    "bc13c2ff-59e6-4262-a352-b275fd6f7172": "Linux extended boot",
    "ca7d7ccb-63ed-4c53-861c-1742536059cc": "LUKS",
    "516e7cb4-6ecf-11d6-8ff8-00022d09712b": "FreeBSD data",
    "48465300-0000-11aa-aa11-00306543ecac": "Apple HFS+",
    "7c3457ef-0000-11aa-aa11-00306543ecac": "Apple APFS",
    "6a898cc3-1dd2-11b2-99a6-080020736631": "ZFS",
}

#: How to make compacting pay off, by filesystem.
ZEROING_ADVICE = {
    "ext2": "zerofree on the unmounted filesystem",
    "ext3": "zerofree on the unmounted filesystem, or fstrim with discard on",
    "ext4": "fstrim -v <mountpoint> with the disk attached with --discard on, "
            "or zerofree on the unmounted filesystem",
    "xfs": "fstrim -v <mountpoint> with the disk attached with --discard on",
    "btrfs": "fstrim -v <mountpoint> with the disk attached with --discard on",
    "NTFS": "sdelete -z <drive>: inside Windows, or Optimize-Volume -ReTrim "
            "with the disk attached with --discard on",
    "exFAT": "sdelete -z <drive>: inside Windows",
    "FAT32": "sdelete -z <drive>: inside Windows, or fill the free space with a "
             "file of zeros and delete it",
    "FAT16": "fill the free space with a file of zeros and delete it",
    "FAT12": "fill the free space with a file of zeros and delete it",
    "ReFS": "Optimize-Volume -ReTrim with the disk attached with --discard on",
    "LVM2 PV": "fstrim on each logical volume, with issue_discards = 1 in lvm.conf",
    "Linux swap": "swapoff, overwrite the partition with zeros, mkswap and swapon",
    "LUKS": "nothing: an encrypted volume's free space looks like data, so "
            "compacting cannot reclaim it (unless discards are passed through "
            "with allow-discards and --discard on)",
    "BitLocker": "nothing: an encrypted volume's free space looks like data, so "
                 "compacting cannot reclaim it",
}


@dataclass
class Partition:
    number: int
    type_name: str
    start: int  # bytes from the start of the disk
    size: int  # bytes
    name: str = ""
    filesystem: str = ""
    type_id: str = ""
    bootable: bool = False


@dataclass
class PartitionTable:
    scheme: str  # "GPT", "MBR" or "none"
    partitions: list[Partition] = field(default_factory=list)
    disk_id: str = ""
    note: str = ""

    def summary(self) -> str:
        if self.scheme == "none":
            return "No partition table." + (f" {self.note}" if self.note else "")
        text = f"{self.scheme} partition table, {len(self.partitions)} partition(s)."
        return text + (f" {self.note}" if self.note else "")


def _gpt_guid(raw: bytes) -> str:
    return str(uuidlib.UUID(bytes_le=bytes(raw)))


def parse_partition_table(data: bytes, sector: int = SECTOR) -> PartitionTable:
    """The partition table at the start of `data` (the first MiB of a disk)."""
    if len(data) < 512 or data[510:512] != b"\x55\xaa":
        return PartitionTable("none")
    entries = [struct.unpack_from("<B3sB3sII", data, 446 + 16 * i) for i in range(4)]
    if any(e[2] == 0xEE for e in entries):
        gpt = _parse_gpt(data, sector)
        if gpt is not None:
            return gpt
    # A FAT or NTFS boot sector also ends in 55 AA; its "entries" are code.
    if data[3:11] in (b"NTFS    ", b"EXFAT   ", b"-FVE-FS-") or data[82:87] == b"FAT32" \
            or data[54:59] in (b"FAT12", b"FAT16"):
        return PartitionTable("none")
    table = PartitionTable("MBR", disk_id=f"{struct.unpack_from('<I', data, 440)[0]:08x}")
    for number, (status, _chs1, ptype, _chs2, lba, count) in enumerate(entries, 1):
        if ptype == 0 or count == 0:
            continue
        if status not in (0x00, 0x80):
            return PartitionTable("none", note="the boot sector holds no valid partition entries")
        part = Partition(number, MBR_TYPES.get(ptype, f"type 0x{ptype:02x}"),
                         lba * sector, count * sector, type_id=f"0x{ptype:02x}",
                         bootable=status == 0x80)
        table.partitions.append(part)
        if ptype in EXTENDED_TYPES:
            table.note = "Logical partitions inside the extended partition are not listed."
    return table


def _parse_gpt(data: bytes, sector: int) -> PartitionTable | None:
    header = data[sector:sector + 92]
    if len(header) < 92 or header[:8] != b"EFI PART":
        return None
    entry_lba, = struct.unpack_from("<Q", header, 72)
    count, entry_size = struct.unpack_from("<II", header, 80)
    disk_guid = _gpt_guid(header[56:72])
    table = PartitionTable("GPT", disk_id=disk_guid)
    if entry_size < 128:
        table.note = "The GPT header names an invalid entry size."
        return table
    start = entry_lba * sector
    for index in range(min(count, 256)):
        offset = start + index * entry_size
        raw = data[offset:offset + 128]
        if len(raw) < 128:
            table.note = "Some GPT entries lie past the part of the disk that was read."
            break
        type_guid = _gpt_guid(raw[0:16])
        if type_guid == "00000000-0000-0000-0000-000000000000":
            continue
        first, last = struct.unpack_from("<QQ", raw, 32)
        name = raw[56:128].decode("utf-16-le", errors="replace").split("\0", 1)[0]
        table.partitions.append(Partition(
            index + 1, GPT_TYPES.get(type_guid, type_guid), first * sector,
            (last - first + 1) * sector if last >= first else 0, name=name,
            type_id=type_guid))
    return table


def detect_filesystem(data: bytes) -> str:
    """The filesystem or volume whose superblock starts `data`, or ""."""
    def at(offset: int, magic: bytes) -> bool:
        return data[offset:offset + len(magic)] == magic

    if at(0, b"LUKS\xba\xbe"):
        return "LUKS"
    if at(3, b"-FVE-FS-"):
        return "BitLocker"
    if at(3, b"NTFS    "):
        return "NTFS"
    if at(3, b"EXFAT   "):
        return "exFAT"
    if at(3, b"ReFS\0\0\0\0"):
        return "ReFS"
    if at(0, b"XFSB"):
        return "xfs"
    if at(0x10040, b"_BHRfS_M"):
        return "btrfs"
    if at(0x438, b"\x53\xef"):
        compat, incompat = struct.unpack_from("<II", data, 0x45C)
        if incompat & 0x2C0:  # extents, 64bit or flex_bg
            return "ext4"
        return "ext3" if compat & 0x4 else "ext2"
    if at(0x218, b"LVM2 001"):
        return "LVM2 PV"
    if at(4086, b"SWAPSPACE2") or at(4086, b"SWAP-SPACE"):
        return "Linux swap"
    if at(0x8001, b"CD001"):
        return "ISO 9660"
    if at(1024, b"H+") or at(1024, b"HX"):
        return "HFS+"
    if at(32, b"NXSB"):
        return "APFS"
    if at(82, b"FAT32   "):
        return "FAT32"
    if at(54, b"FAT16   "):
        return "FAT16"
    if at(54, b"FAT12   "):
        return "FAT12"
    if len(data) >= 512 and not data.strip(b"\0"):
        return "empty (all zeros)"
    return ""


_PAIR_RE = re.compile(r"([A-Za-z][\w/]*)=(\{[^}]*\}|\S+)")
_BACKEND_RE = re.compile(r'Dumping VD image "(.*)" \(Backend=(\w+)\)')
_FRIENDLY = {
    "Version": "VDI version", "Type": "Image type", "Size": "Capacity",
    "cbBlock": "Block size", "cbBlockExtra": "Block extra", "cBlocks": "Blocks",
    "cBlocksAllocated": "Allocated blocks", "offBlocks": "Block map offset",
    "offData": "Data offset", "uuidCreation": "UUID", "uuidModification": "Modification UUID",
    "uuidParent": "Parent UUID", "uuidParentModification": "Parent modification UUID",
    "PCHS": "Physical geometry (C/H/S)", "LCHS": "Logical geometry (C/H/S)",
    "C/H/S": "Geometry (C/H/S)", "cbSector": "Sector size", "Flags": "Flags",
}
_VDI_TYPES = {"1": "dynamic", "2": "fixed", "3": "undo", "4": "differencing"}


def parse_dumphdinfo(text: str) -> list[tuple[str, str]]:
    """The header fields `internalcommands dumphdinfo` prints, readable."""
    rows: list[tuple[str, str]] = []
    seen = set()
    backend = ""
    for line in text.splitlines():
        found = _BACKEND_RE.search(line)
        if found:
            backend = found.group(2)
            rows.append(("Format", backend))
            continue
        if not line.startswith("Header:"):
            continue
        for key, value in _PAIR_RE.findall(line[len("Header:"):]):
            if key in seen:
                continue
            seen.add(key)
            value = value.strip("{}")
            if key == "Version" and backend == "VDI" and re.fullmatch(r"[0-9a-fA-F]{8}", value):
                value = f"{int(value[:4], 16)}.{int(value[4:], 16)}"
            elif key == "Type" and backend == "VDI":
                value = _VDI_TYPES.get(value, value)
            elif key in ("Size", "cbBlock") and value.isdigit():
                value = f"{format_bytes(int(value))} ({value} bytes)"
            rows.append((_FRIENDLY.get(key, key), value))
    return rows


@dataclass
class ImageReport:
    header: list[tuple[str, str]] = field(default_factory=list)
    table: PartitionTable | None = None
    #: Filesystem found at the start of an unpartitioned disk.
    whole_disk: str = ""
    advice: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)


def zeroing_advice(filesystems: list[str]) -> list[str]:
    lines = []
    for fs in dict.fromkeys(f for f in filesystems if f):
        tip = ZEROING_ADVICE.get(fs)
        if tip:
            # Rich text in the dialog: "<drive>" would vanish as a tag.
            lines.append(f"<b>{html.escape(fs)}</b>: to make compacting pay off — "
                         f"{html.escape(tip)}.")
    return lines


def _run(vbm: str, args: list[str], stdin: bytes | None, commands: list[str]):
    commands.append(shlex.join(["VBoxManage", *args]))
    try:
        done = subprocess.run([vbm, *args], input=stdin or b"", capture_output=True,
                              timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return 124, b"", f"no answer within {TIMEOUT}s"
    except OSError as e:
        return 126, b"", str(e)
    return done.returncode, done.stdout, done.stderr.decode(errors="replace")


def inspect_image(vbm: str, kind: str, medium: str, path: str, *,
                  capacity: int = 0, password: str = "", encrypted: bool = False,
                  cancelled=None) -> ImageReport:
    """Read the header and the partition layout of one image.

    `medium` is what `mediumio` is given (a UUID, or the file itself);
    `path` is the backing file for `dumphdinfo`. Read-only throughout.
    """
    report = ImageReport()
    if path:
        code, out, err = _run(vbm, ["internalcommands", "dumphdinfo", path], None, report.commands)
        report.header = parse_dumphdinfo(out.decode(errors="replace"))
        if code or not report.header:
            report.problems.append("The header could not be read: "
                                   + (err.strip().splitlines() or [f"exit {code}"])[-1])
    if encrypted and not password:
        report.problems.append("Encrypted: the contents need the password to be read.")
        return report
    if cancelled and cancelled():
        return report

    def read(offset: int, size: int) -> bytes | None:
        if capacity:
            size = min(size, max(0, capacity - offset))
            if size <= 0:
                return None
        args, stdin = mediumio_cat_args(kind, medium, offset=offset, size=size,
                                        hex_dump=False, output="-", password=password)
        code, out, err = _run(vbm, args, stdin, report.commands)
        if code:
            report.problems.append(f"Reading at offset {offset} failed: "
                                   + (err.strip().splitlines() or [f"exit {code}"])[-1])
            return None
        return out

    head = read(0, TABLE_BYTES)
    if head is None:
        return report
    report.table = parse_partition_table(head)
    found = []
    if report.table.scheme == "none":
        report.whole_disk = detect_filesystem(head)
        if report.whole_disk:
            report.table.note = f"The whole disk holds {report.whole_disk}."
            found.append(report.whole_disk)
    for part in report.table.partitions[:MAX_PARTITIONS]:
        if cancelled and cancelled():
            report.problems.append("Stopped before every partition was read.")
            break
        if part.type_id in ("0x05", "0x0f", "0x85", "0xee") or not part.size:
            continue
        if part.start + PROBE_BYTES <= len(head):
            probe = head[part.start:part.start + PROBE_BYTES]
        else:
            probe = read(part.start, PROBE_BYTES)
        if probe:
            part.filesystem = detect_filesystem(probe)
            found.append(part.filesystem)
    if len(report.table.partitions) > MAX_PARTITIONS:
        report.problems.append(f"Only the first {MAX_PARTITIONS} partitions were probed.")
    report.advice = zeroing_advice(found)
    return report


def report_text(report: ImageReport) -> str:
    """The report as plain text, for the clipboard or the CLI."""
    lines = [f"{key}: {value}" for key, value in report.header]
    if report.table:
        lines += ["", report.table.summary()]
        for p in report.table.partitions:
            lines.append(f"  {p.number}: {p.type_name}  start {format_bytes(p.start) or '0 B'}  "
                         f"size {format_bytes(p.size) or '0 B'}"
                         + (f"  [{p.filesystem}]" if p.filesystem else "")
                         + (f"  \"{p.name}\"" if p.name else ""))
    for line in report.advice:
        lines.append(html.unescape(re.sub(r"</?b>", "", line)))
    lines += report.problems
    if report.commands:
        lines += ["", "# read-only commands run:"] + report.commands
    return "\n".join(lines) + "\n"
