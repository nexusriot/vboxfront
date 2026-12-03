"""Reclaim estimates from VDI block maps, partition tables, filesystem
signatures, dumphdinfo parsing, and the window actions built on them."""
import io
import os
import struct
import sys
import tempfile
import unittest
import uuid as uuidlib
from unittest import mock

from PyQt6.QtWidgets import QApplication

from vboxfront_app import cli
from vboxfront_app.imageinfo import (
    detect_filesystem,
    inspect_image,
    parse_dumphdinfo,
    parse_partition_table,
    report_text,
    zeroing_advice,
)
from vboxfront_app.inspect_dialogs import ImageInspectorDialog, ReclaimDialog, ReclaimTarget
from vboxfront_app.reclaim import estimate_reclaim, read_vdi_layout, reclaim_advice
from tests.test_window import FakeVBoxManageTest

BLOCK = 64 * 1024
FREE, ZERO = 0xFFFFFFFF, 0xFFFFFFFE


def write_vdi(path, blocks, image_type=1, block_extra=0):
    """A minimal VDI 1.1: `blocks` is a list of None (free), "zero" (known
    zero) or bytes (allocated block contents, padded to BLOCK)."""
    off_blocks = 0x200
    off_data = off_blocks + 4 * len(blocks)
    off_data = (off_data + 511) // 512 * 512
    header = bytearray(off_blocks)
    header[0:40] = b"<<< Oracle VM VirtualBox Disk Image >>>\n"
    struct.pack_into("<II", header, 0x40, 0xBEDA107F, 0x00010001)
    struct.pack_into("<III", header, 0x48, 0x190, image_type, 0)
    struct.pack_into("<II", header, 0x154, off_blocks, off_data)
    struct.pack_into("<Q", header, 0x170, BLOCK * len(blocks))
    allocated = [b for b in blocks if isinstance(b, (bytes, bytearray))]
    struct.pack_into("<IIII", header, 0x178, BLOCK, block_extra, len(blocks), len(allocated))
    header[0x188:0x198] = uuidlib.uuid4().bytes_le
    entries, data, index = [], bytearray(), 0
    for block in blocks:
        if block is None:
            entries.append(FREE)
        elif block == "zero":
            entries.append(ZERO)
        else:
            entries.append(index)
            data += bytes(block_extra) + bytes(block).ljust(BLOCK, b"\0")
            index += 1
    with open(path, "wb") as handle:
        handle.write(header)
        handle.write(struct.pack(f"<{len(entries)}I", *entries))
        handle.seek(off_data)
        handle.write(data)


class ReclaimTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="vboxfront-reclaim-")
        self.path = os.path.join(self.dir, "d.vdi")

    def test_counts_allocated_zero_blocks_only(self):
        data = b"\x01" * 100
        write_vdi(self.path, [data, bytes(BLOCK), None, "zero", bytes(BLOCK), data])
        layout = read_vdi_layout(self.path)
        self.assertEqual((layout.blocks, layout.allocated, layout.type_name), (6, 4, "dynamic"))
        est = estimate_reclaim(self.path)
        self.assertEqual((est.allocated, est.zero_blocks), (4, 2))
        self.assertEqual(est.reclaimable_bytes, 2 * BLOCK)
        self.assertTrue(est.complete)
        self.assertEqual(reclaim_advice(est), "Compact would give this back.")

    def test_data_past_the_probe_is_not_mistaken_for_zero(self):
        late = bytes(BLOCK - 1) + b"\x01"
        write_vdi(self.path, [late])
        self.assertEqual(estimate_reclaim(self.path).zero_blocks, 0)

    def test_block_extra_is_skipped(self):
        write_vdi(self.path, [bytes(BLOCK), b"\x02"], block_extra=512)
        est = estimate_reclaim(self.path)
        self.assertEqual((est.zero_blocks, est.allocated), (1, 2))

    def test_slack_after_the_last_block_counts(self):
        write_vdi(self.path, [b"\x01"])
        with open(self.path, "ab") as handle:
            handle.write(b"\x07" * 4096)
        self.assertEqual(estimate_reclaim(self.path).slack_bytes, 4096)

    def test_fixed_images_never_shrink(self):
        write_vdi(self.path, [bytes(BLOCK)], image_type=2)
        est = estimate_reclaim(self.path)
        self.assertEqual(est.reclaimable_bytes, 0)
        self.assertIn("fixed", reclaim_advice(est).lower())

    def test_differencing_images_are_an_upper_bound(self):
        write_vdi(self.path, [bytes(BLOCK)], image_type=4)
        est = estimate_reclaim(self.path)
        self.assertEqual(est.zero_blocks, 1)
        self.assertIn("upper bound", est.note)

    def test_encrypted_and_foreign_files_are_refused(self):
        write_vdi(self.path, [bytes(BLOCK)])
        self.assertIn("encrypted", estimate_reclaim(self.path, encrypted=True).error)
        other = os.path.join(self.dir, "x.vmdk")
        with open(other, "wb") as handle:
            handle.write(b"KDMV" + bytes(1000))
        self.assertEqual(estimate_reclaim(other).error, "not a VDI image")
        self.assertEqual(estimate_reclaim(other).reclaimable_bytes, 0)

    def test_nothing_to_gain_says_how_to_zero(self):
        write_vdi(self.path, [b"\x01"])
        self.assertIn("sdelete", reclaim_advice(estimate_reclaim(self.path)))

    def test_cancelling_keeps_the_partial_count(self):
        write_vdi(self.path, [bytes(BLOCK)] * 3)
        calls = []
        est = estimate_reclaim(self.path, cancelled=lambda: calls.append(1) or len(calls) > 1)
        self.assertTrue(est.cancelled)
        self.assertEqual(est.scanned, 1)
        self.assertFalse(est.complete)

    def test_cli_reports_files_without_vboxmanage(self):
        write_vdi(self.path, [bytes(BLOCK), b"\x01"])
        out = io.StringIO()
        with mock.patch.object(cli, "require_vbm", side_effect=AssertionError("needed VBoxManage")):
            code = cli.main(["reclaim", "--json", self.path], out=out)
        self.assertEqual(code, 0)
        self.assertIn('"zero_blocks": 1', out.getvalue())


def mbr(entries, signature=b"\x55\xaa"):
    data = bytearray(1024 * 1024)
    for i, (status, ptype, lba, count) in enumerate(entries):
        struct.pack_into("<B3sB3sII", data, 446 + 16 * i, status, b"\0\0\0", ptype, b"\0\0\0", lba, count)
    data[510:512] = signature
    return data


def gpt(parts):
    data = mbr([(0, 0xEE, 1, 0xFFFFFFFF)])
    header = bytearray(92)
    header[:8] = b"EFI PART"
    header[56:72] = uuidlib.UUID("11111111-2222-3333-4444-555555555555").bytes_le
    struct.pack_into("<QII", header, 72, 2, 128, 128)
    data[512:604] = header
    for i, (type_guid, first, last, name) in enumerate(parts):
        entry = bytearray(128)
        entry[0:16] = uuidlib.UUID(type_guid).bytes_le
        entry[16:32] = uuidlib.uuid4().bytes_le
        struct.pack_into("<QQ", entry, 32, first, last)
        encoded = name.encode("utf-16-le")
        entry[56:56 + len(encoded)] = encoded
        data[1024 + 128 * i:1024 + 128 * (i + 1)] = entry
    return data


class PartitionTableTest(unittest.TestCase):
    def test_mbr_partitions(self):
        table = parse_partition_table(mbr([(0x80, 0x07, 2048, 4096), (0, 0x83, 6144, 2048)]))
        self.assertEqual(table.scheme, "MBR")
        self.assertEqual([(p.number, p.type_name, p.start, p.size, p.bootable)
                          for p in table.partitions],
                         [(1, "NTFS/exFAT/HPFS", 2048 * 512, 4096 * 512, True),
                          (2, "Linux", 6144 * 512, 2048 * 512, False)])

    def test_extended_partition_is_noted(self):
        table = parse_partition_table(mbr([(0, 0x05, 2048, 4096)]))
        self.assertIn("Logical partitions", table.note)

    def test_gpt_partitions_with_names(self):
        table = parse_partition_table(gpt([
            ("c12a7328-f81f-11d2-ba4b-00a0c93ec93b", 2048, 34815, "EFI"),
            ("0fc63daf-8483-4772-8e79-3d69d8477de4", 34816, 83967, "root"),
        ]))
        self.assertEqual(table.scheme, "GPT")
        self.assertEqual(table.disk_id, "11111111-2222-3333-4444-555555555555")
        self.assertEqual([(p.type_name, p.name, p.size) for p in table.partitions],
                         [("EFI system", "EFI", 32768 * 512),
                          ("Linux filesystem", "root", 49152 * 512)])

    def test_blank_and_boot_sector_disks_have_no_table(self):
        self.assertEqual(parse_partition_table(bytes(4096)).scheme, "none")
        fat = bytearray(512)
        fat[82:90] = b"FAT32   "
        fat[510:512] = b"\x55\xaa"
        self.assertEqual(parse_partition_table(bytes(fat)).scheme, "none")
        garbage = mbr([(0x13, 0x83, 1, 1)])
        self.assertEqual(parse_partition_table(garbage).scheme, "none")


class FilesystemTest(unittest.TestCase):
    def sample(self, offset, magic, size=128 * 1024):
        data = bytearray(size)
        data[offset:offset + len(magic)] = magic
        return data

    def test_signatures(self):
        cases = {
            "NTFS": self.sample(3, b"NTFS    "),
            "exFAT": self.sample(3, b"EXFAT   "),
            "BitLocker": self.sample(3, b"-FVE-FS-"),
            "LUKS": self.sample(0, b"LUKS\xba\xbe"),
            "xfs": self.sample(0, b"XFSB"),
            "btrfs": self.sample(0x10040, b"_BHRfS_M"),
            "LVM2 PV": self.sample(0x218, b"LVM2 001"),
            "Linux swap": self.sample(4086, b"SWAPSPACE2"),
            "ISO 9660": self.sample(0x8001, b"CD001"),
            "FAT32": self.sample(82, b"FAT32   "),
            "FAT16": self.sample(54, b"FAT16   "),
        }
        for expected, data in cases.items():
            self.assertEqual(detect_filesystem(bytes(data)), expected)

    def test_ext_generations(self):
        data = self.sample(0x438, b"\x53\xef")
        self.assertEqual(detect_filesystem(bytes(data)), "ext2")
        struct.pack_into("<I", data, 0x45C, 0x4)
        self.assertEqual(detect_filesystem(bytes(data)), "ext3")
        struct.pack_into("<I", data, 0x460, 0x40)
        self.assertEqual(detect_filesystem(bytes(data)), "ext4")

    def test_unknown_and_empty(self):
        self.assertEqual(detect_filesystem(bytes(4096)), "empty (all zeros)")
        self.assertEqual(detect_filesystem(b"\x01" * 4096), "")

    def test_advice_warns_that_encrypted_volumes_cannot_shrink(self):
        advice = " ".join(zeroing_advice(["LUKS", "ext4", "ext4", ""]))
        self.assertIn("cannot reclaim", advice)
        self.assertEqual(advice.count("ext4"), 1)


DUMP_VDI = """--- Dumping VD Disk, Images=1
Dumping VD image "/tmp/a.vdi" (Backend=VDI)
Dumping VDI image "/tmp/a.vdi" mode=r/o uOpenFlags=9 File=0x0063e379d965e0
Header: Version=00010001 Type=1 Flags=0 Size=67108864
Header: cbBlock=1048576 cbBlockExtra=0 cBlocks=64 cBlocksAllocated=0
Header: offBlocks=1048576 offData=2097152
Header: Geometry: C/H/S=0/0/0 cbSector=512
Header: uuidCreation={576491f9-1a1c-4dc2-8dc0-3c1587ba1463}
Header: uuidParent={00000000-0000-0000-0000-000000000000}
Image:  fFlags=00000000 offStartBlocks=1048576 offStartData=2097152
"""
DUMP_VHD = """--- Dumping VD Disk, Images=1
Dumping VD image "/tmp/t.VHD" (Backend=VHD)
Header: Geometry PCHS=240/4/17 LCHS=0/0/0 cbSector=512
Header: uuidCreation={b90e918e-5b0a-482a-ad25-4617a5b9741b}
"""


class DumpHdInfoTest(unittest.TestCase):
    def test_vdi_fields_are_named_and_decoded(self):
        rows = dict(parse_dumphdinfo(DUMP_VDI))
        self.assertEqual(rows["Format"], "VDI")
        self.assertEqual(rows["VDI version"], "1.1")
        self.assertEqual(rows["Image type"], "dynamic")
        self.assertIn("67108864 bytes", rows["Capacity"])
        self.assertEqual(rows["Allocated blocks"], "0")
        self.assertEqual(rows["UUID"], "576491f9-1a1c-4dc2-8dc0-3c1587ba1463")
        self.assertNotIn("fFlags", rows, "internal Image: lines leaked into the header")

    def test_vhd_geometry(self):
        rows = dict(parse_dumphdinfo(DUMP_VHD))
        self.assertEqual(rows["Physical geometry (C/H/S)"], "240/4/17")
        self.assertEqual(rows["Format"], "VHD")


class InspectImageTest(unittest.TestCase):
    """inspect_image against a stand-in for VBoxManage that serves bytes."""

    def setUp(self):
        self.disk = bytearray(gpt([
            ("0fc63daf-8483-4772-8e79-3d69d8477de4", 4096, 8191, "root"),
        ]))
        self.disk += bytes(8 * 1024 * 1024 - len(self.disk))
        self.disk[4096 * 512 + 0x438:4096 * 512 + 0x43A] = b"\x53\xef"
        struct.pack_into("<I", self.disk, 4096 * 512 + 0x460, 0x40)

    def fake_run(self, argv, input=b"", capture_output=True, timeout=0):
        args = argv[1:]
        result = mock.Mock(returncode=0, stderr=b"")
        if args[:2] == ["internalcommands", "dumphdinfo"]:
            result.stdout = DUMP_VDI.encode()
        else:
            offset = next((int(a.split("=")[1]) for a in args if a.startswith("--offset=")), 0)
            size = next(int(a.split("=")[1]) for a in args if a.startswith("--size="))
            self.assertIn("--output=-", args)
            self.assertNotIn("--hex", args)
            result.stdout = bytes(self.disk[offset:offset + size])
        return result

    def test_reads_header_table_and_partition_filesystem(self):
        with mock.patch("vboxfront_app.imageinfo.subprocess.run", self.fake_run):
            report = inspect_image("vbm", "disk", "uuid-1", "/tmp/a.vdi",
                                   capacity=len(self.disk))
        self.assertEqual(report.table.scheme, "GPT")
        self.assertEqual(report.table.partitions[0].filesystem, "ext4")
        self.assertTrue(any("fstrim" in a for a in report.advice))
        self.assertEqual(report.commands[0], "VBoxManage internalcommands dumphdinfo /tmp/a.vdi")
        self.assertTrue(all("mediumio --disk=uuid-1 cat" in c for c in report.commands[1:]))
        text = report_text(report)
        self.assertIn("GPT partition table", text)
        self.assertNotIn("<b>", text)
        self.assertIn("fstrim -v <mountpoint>", text)
        self.assertTrue(any("&lt;mountpoint&gt;" in a for a in report.advice),
                        "a placeholder would be eaten as a tag in the rich-text label")

    def test_encrypted_without_password_reads_header_only(self):
        with mock.patch("vboxfront_app.imageinfo.subprocess.run", self.fake_run):
            report = inspect_image("vbm", "disk", "u", "/tmp/a.vdi", encrypted=True)
        self.assertIsNone(report.table)
        self.assertEqual(len(report.commands), 1)
        self.assertTrue(report.header)

    def test_password_goes_over_stdin(self):
        seen = []

        def run(argv, input=b"", **kw):
            seen.append((argv, input))
            return self.fake_run(argv, input)

        with mock.patch("vboxfront_app.imageinfo.subprocess.run", run):
            inspect_image("vbm", "disk", "u", "", capacity=len(self.disk),
                          password="hunter2", encrypted=True)
        argv, stdin = seen[0]
        self.assertIn("--password-file=stdin", argv)
        self.assertNotIn("hunter2", " ".join(argv))
        self.assertEqual(stdin, b"hunter2\n")


class InspectWindowTest(FakeVBoxManageTest):
    def setUp(self):
        super().setUp()
        self.vdi = os.path.join(self.workdir, "real.vdi")
        write_vdi(self.vdi, [bytes(BLOCK), b"\x01"])

    def test_reclaim_dialog_estimates_and_offers_compact(self):
        dlg = ReclaimDialog([ReclaimTarget("real.vdi", self.vdi, "uuid-r")], autostart=False)
        dlg.task.run()  # on this thread: the signals are delivered directly
        self.assertIn("Compacting would give back", dlg.verdict.text())
        self.assertTrue(dlg.compact_btn.isEnabled())
        dlg._compact()
        self.assertEqual(dlg.compact_uuids, ["uuid-r"])

    def test_reclaim_action_queues_compact_for_the_disks_that_gain(self):
        w = self.make_window()
        disk = w.media["disk"][0]
        disk.location, disk.fmt = self.vdi, "VDI"
        w.panes["disk"].select_uuid(disk.uuid)

        def accept(dlg):
            dlg.task.wait(10000)
            QApplication.processEvents()
            dlg.compact_uuids = [t.uuid for t in dlg.targets]
            return 1

        with mock.patch.object(ReclaimDialog, "exec", accept), \
             mock.patch.object(w, "_compact") as compact:
            w.estimate_reclaim_selected()
        compact.assert_called_once()
        self.assertEqual([d.uuid for d in compact.call_args[0][0]], [disk.uuid])

    def test_reclaim_and_inspect_are_in_the_menus_and_disk_only(self):
        w = self.make_window()
        actions = [a for _m, a in w.menu_registry.actions()]
        self.assertIn(w.act_reclaim, actions)
        self.assertIn(w.act_inspect, actions)
        w.tabs.setCurrentIndex(1)
        try:
            self.assertFalse(w.act_reclaim.isEnabled())
            self.assertTrue(w.act_inspect.isEnabled())
        finally:
            # The selected tab is saved on close; leaving the DVD tab would
            # open the next test's window on it.
            w.tabs.setCurrentIndex(0)

    def test_inspector_dialog_shows_a_report(self):
        from vboxfront_app.imageinfo import ImageReport, PartitionTable, Partition
        dlg = ImageInspectorDialog("vbm", "disk", "u", "", "x.vdi", autostart=False)
        report = ImageReport(header=[("Format", "VDI")],
                             table=PartitionTable("MBR", [Partition(1, "Linux", 1048576, 2048, filesystem="ext4")]),
                             advice=["<b>ext4</b>: zerofree"], commands=["VBoxManage x"])
        dlg.show_report(report)
        self.assertEqual(dlg.parts.topLevelItem(0).text(4), "ext4")
        self.assertIn("MBR", dlg.status.text())
        dlg.copy_report()
        self.assertIn("ext4", QApplication.clipboard().text())


if __name__ == "__main__":
    unittest.main()
