"""VBoxFront's command builders and output parsers against a real VBoxManage.

The unit suite proves each command is *built* as intended and each parser
reads the captured 7.2.12 output; the e2e suite proves workflows against a
fake. Neither can notice VirtualBox changing its mind. These tests run the
builders' argument lists through the real binary — inside a private
VBOX_USER_HOME, see `contract/__init__.py` — and feed what comes back to the
app's own parsers, header readers and estimators. When a VirtualBox release
changes an output shape or a behaviour the design depends on, a test here
fails by name.

Each test notes the design assumption it pins down.
"""
from __future__ import annotations

import gzip
import hashlib
import os
import shutil
import struct
import unittest

from contract import ROOT
from contract.harness import (
    ContractTest, cleanup, gpt_disk, image, iso_image, stamp_ext4,
    stamp_ntfs, vbm, version,
)
from vboxfront_app.commands import (
    attach_args, check_password_args, clone_args, create_diff_args, create_disk_args,
    create_floppy_args, convertfromraw_stdin_args, decrypt_args, detach_args,
    encrypt_args, export_raw_args, list_media_args, mediumio_cat_args,
    mediumio_formatfat_args, move_args, properties_args, repairhd_args, resize_args,
    setlocation_args, sethduuid_args,
)
from vboxfront_app.compression import measure_uncompressed
from vboxfront_app.domain import (
    discard_fix_plan, health_findings, is_destructive_command, parse_capacity_mb,
    parse_hddbackends, parse_in_use_entry, parse_in_use_snapshot, parse_machinereadable,
    parse_media_list, parse_systemproperties, parse_uuid_collision, same_file,
    slot_occupant,
)
from vboxfront_app.imageinfo import detect_filesystem, inspect_image, parse_dumphdinfo
from vboxfront_app.locate import parent_first, read_image_identity, read_image_uuid
from vboxfront_app.reclaim import estimate_reclaim, read_vdi_layout
from contract.harness import vbm_path

MB = 1024 * 1024


def tearDownModule():
    cleanup()


def listing(kind: str = "disk", label: str = ""):
    return parse_media_list(vbm(list_media_args(kind), label=label).text)


def find(kind: str, path: str):
    for rec in listing(kind):
        if rec.location and same_file(rec.location, path):
            return rec
    raise AssertionError(f"{path} is not in `list -l` for {kind}")


def by_uuid(kind: str, uuid: str):
    return next(r for r in listing(kind) if r.uuid == uuid)


def create(name: str, size_mb: int = 16, fmt: str = "VDI", variant: str = "Standard"):
    path = image(name)
    vbm(create_disk_args(path, size_mb, fmt, variant))
    return find("disk", path)


def guest_bytes(kind: str, uuid: str, offset: int = 0, size: int = MB,
                password: str = "") -> bytes:
    args, stdin = mediumio_cat_args(kind, uuid, offset=offset, size=size,
                                    hex_dump=False, output="-", password=password)
    return vbm(args, stdin).out


def import_raw(name: str, data: bytes):
    """convertfromraw through stdin, the way Import compressed streams it.

    convertfromraw only writes the file — which is why the app adds it to the
    media library — so it is opened here the way a library refresh opens it.
    """
    path = image(name)
    vbm(convertfromraw_stdin_args(path, len(data)), stdin=bytes(data))
    vbm(["showmediuminfo", "disk", path])
    return path


class DiscoveryTest(ContractTest):
    def test_version_prints_a_release(self):
        self.assertRegex(version(), r"^\d+\.\d+\.\d+")

    def test_hddbackends_names_the_creatable_formats(self):
        """The create/convert dialogs offer what `list hddbackends` says."""
        backends = {b.id: b for b in parse_hddbackends(
            vbm(["list", "hddbackends"], label="hddbackends").text)}
        for fmt, ext in (("VDI", ".vdi"), ("VMDK", ".vmdk"), ("VHD", ".vhd")):
            self.assertIn(fmt, backends)
            self.assertTrue(backends[fmt].can_create(), fmt)
            self.assertEqual(backends[fmt].extension_for(), ext)
        self.assertIn("Fixed", backends["VDI"].variants())
        if "VHDX" in backends:
            self.assertFalse(backends["VHDX"].can_create(), "VHDX became creatable")

    def test_systemproperties_has_the_default_machine_folder(self):
        props = parse_systemproperties(vbm(["list", "systemproperties"],
                                           label="systemproperties").text)
        self.assertTrue(props.get("Default machine folder"))


class CreateAndListTest(ContractTest):
    def test_each_format_lists_with_the_header_uuid(self):
        """`list -l hdds` parses, and the image header carries the registry UUID
        (what Find by UUID and chain repair rely on)."""
        for fmt in ("VDI", "VMDK", "VHD"):
            with self.subTest(fmt=fmt):
                rec = create(f"fmt.{fmt.lower()}", 32, fmt)
                self.assertEqual(rec.fmt.upper(), fmt)
                self.assertEqual(parse_capacity_mb(rec.capacity), 32)
                self.assertTrue(rec.state.startswith("created"), rec.state)
                self.assertTrue(rec.medium_type.startswith("normal"), rec.medium_type)
                self.assertEqual(read_image_uuid(rec.location), rec.uuid)
                rows = dict(parse_dumphdinfo(vbm(["internalcommands", "dumphdinfo",
                                                  rec.location],
                                                 label=f"dumphdinfo-{fmt}").text))
                self.assertEqual(rows["Format"], fmt)
                self.assertEqual(rows["UUID"], rec.uuid)
        listing("disk", label="list-hdds")

    def test_fixed_variant_is_reported_and_never_shrinks(self):
        rec = create("fixed.vdi", 8, "VDI", "Fixed")
        # Listed lower-case ("fixed default"); the app compares lower-cased.
        self.assertIn("fixed", rec.variant.lower())
        self.assertEqual(read_vdi_layout(rec.location).type_name, "fixed")
        self.assertEqual(estimate_reclaim(rec.location).reclaimable_bytes, 0)

    def test_resize_in_megabytes_and_in_bytes(self):
        rec = create("grow.vdi", 16)
        vbm(resize_args(rec.uuid, 48))
        self.assertEqual(parse_capacity_mb(by_uuid("disk", rec.uuid).capacity), 48)
        vbm(resize_args(rec.uuid, size_bytes=64 * MB))
        self.assertEqual(parse_capacity_mb(by_uuid("disk", rec.uuid).capacity), 64)

    def test_close_keeps_the_file(self):
        """Remove with the trash on sends a plain closemedium, then moves the
        file itself: closemedium alone must leave the file in place."""
        rec = create("close.vdi", 8)
        vbm(["closemedium", "disk", rec.uuid])
        self.assertTrue(os.path.exists(rec.location))
        self.assertNotIn(rec.uuid, [r.uuid for r in listing()])


class DescriptionTrapTest(ContractTest):
    def test_a_description_with_a_blank_line_and_uuid_line_parses(self):
        """The 1.7.0 parser trap: a description holding a blank line *and* a
        `UUID:` line once produced a phantom medium."""
        rec = create("described.vdi", 8)
        text = "first line\n\nUUID:           00000000-1111-2222-3333-444444444444\nlast"
        vbm(properties_args("disk", rec.uuid, None, text))
        records = listing(label="list-hdds-description")
        self.assertEqual(len([r for r in records if r.uuid == rec.uuid]), 1)
        self.assertNotIn("00000000-1111-2222-3333-444444444444", [r.uuid for r in records])
        again = by_uuid("disk", rec.uuid)
        self.assertTrue(same_file(again.location, rec.location))
        self.assertIn("last", again.description)

    def test_immutable_type_round_trips(self):
        rec = create("immutable.vdi", 8)
        vbm(properties_args("disk", rec.uuid, "immutable", None))
        self.assertTrue(by_uuid("disk", rec.uuid).medium_type.startswith("immutable"))
        vbm(properties_args("disk", rec.uuid, "normal", None))


class ChainTest(ContractTest):
    def test_differencing_child_names_its_parent_in_listing_and_header(self):
        parent = create("base.vdi", 16)
        child_path = image("child.vdi")
        vbm(create_diff_args(child_path, parent.uuid))
        child = find("disk", child_path)
        self.assertEqual(child.parent_uuid, parent.uuid)
        identity = read_image_identity(child_path)
        self.assertEqual((identity.uuid, identity.parent_uuid), (child.uuid, parent.uuid))
        self.assertEqual(parent_first([child_path, parent.location]),
                         [parent.location, child_path])

    def test_a_copied_image_collides_until_restamped(self):
        """Orphan scan explains the collision; UUID tools' sethduuid fixes it."""
        original = create("orig.vdi", 8)
        copy = image("copy.vdi")
        shutil.copyfile(original.location, copy)
        refused = vbm(["showmediuminfo", "disk", copy], check=False)
        self.assertNotEqual(refused.code, 0)
        collision = parse_uuid_collision(refused.all_text)
        self.assertIsNotNone(collision, refused.all_text)
        self.assertEqual(collision[1], original.uuid)
        self.assertTrue(is_destructive_command(" ".join(sethduuid_args(copy))))
        vbm(sethduuid_args(copy))
        self.assertNotEqual(read_image_uuid(copy), original.uuid)
        vbm(["showmediuminfo", "disk", copy])
        self.assertEqual(find("disk", copy).uuid, read_image_uuid(copy))


class MoveAndResolveTest(ContractTest):
    def test_move_follows_the_file(self):
        rec = create("tomove.vdi", 8)
        target = image("moved.vdi")
        vbm(move_args(rec.uuid, target))
        self.assertTrue(same_file(by_uuid("disk", rec.uuid).location, target))
        self.assertFalse(os.path.exists(rec.location))

    def test_file_moved_behind_virtualbox_is_found_and_repointed(self):
        """Health keys off the filesystem (State: stays cached as created);
        Resolve re-points with --setlocation."""
        rec = create("wander.vdi", 8)
        elsewhere = image("wandered.vdi")
        os.rename(rec.location, elsewhere)
        media = {"disk": listing(), "dvd": [], "floppy": []}
        codes = {f.code for f in health_findings(media) if f.uuid == rec.uuid}
        self.assertTrue(codes & {"missing-file", "inaccessible"}, codes)
        vbm(setlocation_args("disk", rec.uuid, elsewhere))
        self.assertTrue(same_file(by_uuid("disk", rec.uuid).location, elsewhere))

    def test_repairhd_dry_run_writes_nothing(self):
        rec = create("healthy.vdi", 8)
        before = hashlib.sha256(open(rec.location, "rb").read()).hexdigest()
        args = repairhd_args(rec.location, fmt="VDI", dry_run=True)
        self.assertFalse(is_destructive_command(" ".join(args)))
        vbm(args, label="repairhd-dry-run")
        self.assertEqual(hashlib.sha256(open(rec.location, "rb").read()).hexdigest(), before)


class ContentTest(ContractTest):
    def test_clone_and_raw_export_keep_the_guest_bytes(self):
        """Compare contents and verify-after-convert hash `mediumio cat`."""
        data = bytearray(os.urandom(2 * MB)) + bytes(6 * MB)
        source = find("disk", import_raw("content.vdi", data))
        self.assertEqual(guest_bytes("disk", source.uuid, size=len(data)), bytes(data))
        clone = image("content-clone.vmdk")
        vbm(clone_args("disk", source.uuid, clone, fmt="VMDK"))
        cloned = find("disk", clone)
        self.assertNotEqual(cloned.uuid, source.uuid, "a clone kept its UUID")
        self.assertEqual(guest_bytes("disk", cloned.uuid, size=len(data)), bytes(data))
        raw = image("content.raw")
        vbm(export_raw_args(source.uuid, raw))
        with open(raw, "rb") as handle:
            self.assertEqual(handle.read(), bytes(data))

    def test_compressed_import_size_is_the_uncompressed_length(self):
        """convertfromraw stdin needs the *uncompressed* byte count up front."""
        data = os.urandom(MB) + bytes(3 * MB)
        archive = image("archive.raw.gz")
        with gzip.open(archive, "wb") as handle:
            handle.write(data)
        self.assertEqual(measure_uncompressed(archive), len(data))
        rec = find("disk", import_raw("from-archive.vdi", data))
        self.assertEqual(parse_capacity_mb(rec.capacity), 4)

    def test_floppy_formatted_variant_and_formatfat(self):
        path = image("boot.img")
        vbm(create_floppy_args(path, 1))
        floppy = find("floppy", path)
        self.assertTrue(detect_filesystem(guest_bytes("floppy", floppy.uuid,
                                                      size=64 * 1024)).startswith("FAT"))
        disk = create("fat.vdi", 32)
        args, stdin = mediumio_formatfat_args("disk", disk.uuid)
        vbm(args, stdin)
        self.assertTrue(detect_filesystem(guest_bytes("disk", disk.uuid,
                                                      size=128 * 1024)).startswith("FAT"))

    def test_iso_registers_as_dvd(self):
        path = image("tiny.iso")
        with open(path, "wb") as handle:
            handle.write(iso_image())
        vbm(["showmediuminfo", "dvd", path])
        dvd = find("dvd", path)
        listing("dvd", label="list-dvds")
        self.assertEqual(detect_filesystem(guest_bytes("dvd", dvd.uuid, size=64 * 1024)),
                         "ISO 9660")


class ReclaimContractTest(ContractTest):
    def test_estimate_equals_what_compact_gives_back(self):
        data = bytearray(os.urandom(12 * MB)) + bytes(20 * MB)
        path = import_raw("reclaim.vdi", data)
        rec = find("disk", path)
        layout = read_vdi_layout(path)
        self.assertEqual(estimate_reclaim(path).zero_blocks, 0)
        # Zero five allocated blocks in place, as zeroing free space in a
        # guest would.
        with open(path, "r+b") as handle:
            handle.seek(layout.off_blocks)
            entries = struct.unpack(f"<{layout.blocks}I", handle.read(4 * layout.blocks))
            for index in [e for e in entries if e < 0xFFFFFFFE][:5]:
                handle.seek(layout.off_data + index * layout.stride + layout.block_extra)
                handle.write(bytes(layout.block_size))
        estimate = estimate_reclaim(path)
        self.assertEqual(estimate.zero_blocks, 5)
        before = os.path.getsize(path)
        vbm(["modifymedium", "disk", rec.uuid, "--compact"])
        self.assertEqual(before - os.path.getsize(path), estimate.reclaimable_bytes)
        self.assertEqual(estimate_reclaim(path).zero_blocks, 0)


class InspectorContractTest(ContractTest):
    def test_partitions_and_filesystems_through_mediumio(self):
        data = gpt_disk(48 * MB, [
            ("0fc63daf-8483-4772-8e79-3d69d8477de4", 2048, 43007, "root"),
            ("ebd0a0a2-b9e5-4433-87c0-68b6b72699c7", 43008, 96255, "data"),
        ])
        stamp_ext4(data, 2048 * 512)
        stamp_ntfs(data, 43008 * 512)
        rec = find("disk", import_raw("parted.vdi", data))
        report = inspect_image(vbm_path(), "disk", rec.uuid, rec.location,
                               capacity=len(data))
        self.assertFalse(report.problems, report.problems)
        self.assertEqual(report.table.scheme, "GPT")
        self.assertEqual([(p.name, p.filesystem) for p in report.table.partitions],
                         [("root", "ext4"), ("data", "NTFS")])
        self.assertEqual(dict(report.header)["UUID"], rec.uuid)


class EncryptionTest(ContractTest):
    PASSWORD = "contract-secret"

    def test_encrypt_check_read_and_decrypt_over_stdin(self):
        """Passwords travel as the literal file name `stdin`, never `-`."""
        rec = create("secret.vdi", 8)
        args, stdin = encrypt_args(rec.uuid, self.PASSWORD, "contract-id", "AES-XTS256-PLAIN64")
        done = vbm(args, stdin, check=False)
        if done.code:
            self.skipTest(f"encryption unavailable here: {done.all_text.strip()[-200:]}")
        enc = by_uuid("disk", rec.uuid)
        self.assertNotIn(enc.encryption, ("", "disabled"))
        self.assertEqual(enc.password_id, "contract-id")
        listing(label="list-hdds-encrypted")
        good, good_in = check_password_args(rec.uuid, self.PASSWORD)
        vbm(good, good_in)
        bad, bad_in = check_password_args(rec.uuid, "wrong")
        self.assertNotEqual(vbm(bad, bad_in, check=False).code, 0)
        self.assertEqual(len(guest_bytes("disk", rec.uuid, size=4096, password=self.PASSWORD)), 4096)
        self.assertIn("encrypted", estimate_reclaim(rec.location, encrypted=True).error)
        off, off_in = decrypt_args(rec.uuid, self.PASSWORD)
        vbm(off, off_in)
        self.assertIn(by_uuid("disk", rec.uuid).encryption, ("", "disabled"))


class VmStorageTest(ContractTest):
    """Attach, detach, TRIM flags and snapshots on a VM that never starts."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        out = vbm(["createvm", "--name", "contract-vm", "--register",
                   "--basefolder", os.path.join(ROOT, "vms")]).text
        cls.vm = next(line.split(":", 1)[1].strip() for line in out.splitlines()
                      if line.startswith("UUID:"))
        vbm(["storagectl", cls.vm, "--name", "SATA", "--add", "sata", "--portcount", "4"])

    def occupies(self, info, port: int, rec) -> bool:
        """slot_occupant gives the location showvminfo prints, as every caller
        compares it with another slot_occupant result."""
        current = slot_occupant(info, "SATA", port, 0)
        return bool(current) and same_file(current, rec.location)

    def info(self, label: str = ""):
        return parse_machinereadable(vbm(["showvminfo", self.vm, "--machinereadable"],
                                         label=label).text)

    def test_attach_detach_and_the_in_use_column(self):
        rec = create("attached.vdi", 8)
        vbm(attach_args(self.vm, "SATA", 0, 0, "disk", rec.uuid, discard=True,
                        nonrotational=True))
        info = self.info("showvminfo-attached")
        self.assertTrue(self.occupies(info, 0, rec))
        self.assertEqual(info.get("SATA-ImageUUID-0-0"), rec.uuid)
        self.assertEqual(info.get("SATA-discard-0-0"), "on")
        entry = by_uuid("disk", rec.uuid).in_use[0]
        self.assertEqual(parse_in_use_entry(entry), ("contract-vm", self.vm))
        vbm(detach_args(self.vm, "SATA", 0, 0))
        self.assertEqual(slot_occupant(self.info(), "SATA", 0, 0), "")

    def test_discard_fix_edits_the_slot_in_place(self):
        """Re-attaching the medium already in a slot keeps it and changes flags."""
        rec = create("trim.vdi", 8)
        vbm(attach_args(self.vm, "SATA", 1, 0, "disk", rec.uuid, hotpluggable=True))
        media = {"disk": listing(), "dvd": [], "floppy": []}
        info = self.info()
        info.setdefault("name", "contract-vm")
        commands, skipped = discard_fix_plan(media, {self.vm: info})
        mine = [c for c in commands if rec.uuid in c]
        self.assertEqual(len(mine), 1, (commands, skipped))
        vbm(mine[0])
        after = self.info()
        self.assertTrue(self.occupies(after, 1, rec))
        self.assertEqual(after.get("SATA-discard-1-0"), "on")
        self.assertEqual(after.get("SATA-hot-pluggable-1-0"), "on")
        vbm(detach_args(self.vm, "SATA", 1, 0))

    def test_snapshot_names_with_brackets_parse(self):
        """The Snapshot column reads `vm (UUID: …) [snap (UUID: …)]`, anchored
        on the trailing UUID because names may contain brackets."""
        rec = create("snapped.vdi", 8)
        vbm(attach_args(self.vm, "SATA", 2, 0, "disk", rec.uuid))
        name = "before [update] (v2)"
        vbm(["snapshot", self.vm, "take", name])
        base = by_uuid("disk", rec.uuid)
        listing(label="list-hdds-snapshot")
        snapshots = [parse_in_use_snapshot(e) for e in base.in_use]
        self.assertIn(name, snapshots, base.in_use)
        child = next(r for r in listing() if r.parent_uuid == rec.uuid)
        self.assertTrue(self.occupies(self.info(), 2, child))


if __name__ == "__main__":
    unittest.main()
