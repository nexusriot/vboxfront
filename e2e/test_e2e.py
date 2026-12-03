"""End-to-end workflows against a stateful fake VBoxManage.

The unit suite checks that each command is *built* correctly; this one checks
that the workflows built out of them *work*. The app is unmodified and real:
a real QApplication, a real MainWindow, real QProcess launches, real files on
a real filesystem. Only VBoxManage is replaced — by e2e/fake_vboxmanage.py,
which keeps a registry and writes actual image files, so every assertion here
can look at what changed rather than at what was printed.

Hermetic by construction: no VirtualBox, no display, no network, no state
outside the per-test temporary directory. Runs in Docker via `make e2e`, and
directly on any host that has PyQt6.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

# The app and the fake live next to each other; importing the app by path
# keeps this suite runnable from anywhere, container included.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QProcess, Qt  # noqa: E402
from PyQt6.QtWidgets import (  # noqa: E402
    QApplication,
    QDialog,
    QFileDialog,
    QInputDialog,
    QMessageBox,
)

import vboxfront  # noqa: E402
import vboxfront_app.media_dialogs as media_dialogs_module
import vboxfront_app.feature_dialogs  # noqa: E402
import vboxfront_app.disk_dialogs  # noqa: E402
from vboxfront_app.locate_dialog import LocateMovedDialog  # noqa: E402
from vboxfront_app.persistence import add_library_path  # noqa: E402
import vboxfront_app.mounts  # noqa: E402
import vboxfront_app.workflows  # noqa: E402
from PyQt6.QtGui import QDesktopServices  # noqa: E402
from e2e import fake_vboxmanage  # noqa: E402
from vboxfront import (  # noqa: E402
    COL_CAPACITY,
    COL_IN_USE,
    COL_NAME,
    COL_STATE,
    KINDS,
    MainWindow,
    get_settings,
    load_history,
    load_library,
    save_library,
)

VM_UUID = "11111111-1111-1111-1111-111111111111"
SECOND_VM_UUID = "22222222-2222-2222-2222-222222222222"

YES = QMessageBox.StandardButton.Yes
NO = QMessageBox.StandardButton.No


def wait_until(cond, timeout=30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    return False


class E2ECase(unittest.TestCase):
    """One window, one registry, one temp directory, torn down completely."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="vboxfront-e2e-")
        data_env = mock.patch.dict(os.environ, {"XDG_DATA_HOME": os.path.join(self.dir, "data")})
        data_env.start()
        self.addCleanup(data_env.stop)
        self.images = os.path.join(self.dir, "images")
        os.makedirs(self.images)
        self.state_path = os.path.join(self.dir, "state.json")
        self.log = os.path.join(self.dir, "calls.log")
        self.write_state(media=[], vms=[self.vm("alpha", VM_UUID)])

        # A tiny shim on PATH rather than the .py itself: the app launches
        # whatever `vboxmanage_path` points at, and this is what a real
        # installation looks like from its side.
        self.fake = os.path.join(self.dir, "VBoxManage")
        real = os.path.join(ROOT, "e2e", "fake_vboxmanage.py")
        with open(self.fake, "w", encoding="utf-8") as handle:
            handle.write(
                "#!/bin/sh\n"
                f'VBOXFRONT_E2E_STATE="{self.state_path}" '
                f'VBOXFRONT_E2E_LOG="{self.log}" '
                f'exec "{sys.executable}" -I "{real}" "$@"\n'
            )
        os.chmod(self.fake, os.stat(self.fake).st_mode | stat.S_IXUSR)

        get_settings().setValue("vboxmanage_path", self.fake)
        get_settings().remove("history")
        get_settings().remove("trash/batches")
        get_settings().remove("trash/enabled")
        get_settings().remove("trash/dir")
        for kind in KINDS:
            save_library(kind, [])
        self.window: MainWindow | None = None

    def tearDown(self):
        if self.window is not None:
            if self.window.runner.is_busy():
                self.window.runner.cancel()
                wait_until(lambda: not self.window.runner.is_busy())
            wait_until(lambda: not self.window._refreshing)
            with mock.patch.object(QMessageBox, "question", return_value=YES):
                self.window.close()
            self.window.deleteLater()
            self.window = None
        QApplication.processEvents()
        get_settings().setValue("vboxmanage_path", "")
        get_settings().remove("trash/batches")
        get_settings().remove("trash/enabled")
        get_settings().remove("trash/dir")

    # ---- registry fixture -------------------------------------------------

    @staticmethod
    def vm(name: str, uuid: str, controller: str = "SATA",
           ctl_type: str = "IntelAhci", ports: int = 4) -> dict:
        return {
            "name": name, "uuid": uuid, "attachments": [],
            "controllers": [{"name": controller, "type": ctl_type, "ports": ports}],
        }

    def write_state(self, **state) -> None:
        with open(self.state_path, "w", encoding="utf-8") as handle:
            json.dump(state, handle)

    def read_state(self) -> dict:
        with open(self.state_path, encoding="utf-8") as handle:
            return json.load(handle)

    def seed_disk(self, name: str, capacity_mb: int = 64, **extra) -> dict:
        """Put an image on disk and in the registry before the window opens."""
        path = os.path.join(self.images, name)
        with open(path, "wb") as handle:
            handle.truncate(capacity_mb * 1024 * 1024)
        state = self.read_state()
        medium = {
            "uuid": extra.pop("uuid", None) or f"{len(state['media']) + 1:08d}"
                    "-0000-0000-0000-000000000000",
            "location": path, "kind": extra.pop("kind", "disk"),
            "format": extra.pop("format", "VDI"), "capacity_mb": capacity_mb,
            "variant": "dynamic default", "type": "normal", "state": "created",
            "parent": "", "encryption": "disabled", "properties": {},
        }
        medium.update(extra)
        # The fake keeps a medium's UUID inside its image, as VirtualBox does;
        # a seeded file has to carry one too, or a copy of it would not be
        # recognised as a copy.
        fake_vboxmanage.stamp_uuid(path, medium["uuid"])
        state["media"].append(medium)
        self.write_state(**state)
        return medium

    def calls(self) -> list[str]:
        try:
            with open(self.log, encoding="utf-8") as handle:
                return [line.rstrip("\n") for line in handle]
        except OSError:
            return []

    # ---- driving the window ----------------------------------------------

    def open_window(self) -> MainWindow:
        self.window = MainWindow()
        self.window.tabs.setCurrentIndex(KINDS.index("disk"))
        self.assertTrue(self.settled(), "the first refresh never finished")
        return self.window

    def settled(self, timeout=30.0) -> bool:
        """Wait until nothing is in flight — captures included.

        Half the work happens through CaptureRunner rather than the visible
        runner: the refresh chain, the attach dialog's controller read, and
        the `showvminfo` a detach needs to locate its slot. Waiting only on
        the runner would look settled while a detach had not started yet.
        """
        return wait_until(
            lambda: not self.window._refreshing
            and not self.window.runner.is_busy()
            and not self.window.operations.queue
            and not self.captures_running(),
            timeout,
        )

    def captures_running(self) -> bool:
        return any(
            capture.state() != QProcess.ProcessState.NotRunning
            for capture in self.window.findChildren(vboxfront.CaptureRunner)
        )

    def rows(self, kind: str = "disk") -> dict[str, object]:
        pane = self.window.panes[kind]
        return {item.text(COL_NAME): item for item in pane._iter_items()}

    def select(self, name: str, kind: str = "disk"):
        pane = self.window.panes[kind]
        self.window.tabs.setCurrentIndex(KINDS.index(kind))
        item = self.rows(kind)[name]
        pane.tree.setCurrentItem(item)
        pane.tree.clearSelection()
        item.setSelected(True)
        return pane.selected_record()

    def select_many(self, names: list[str], kind: str = "disk"):
        pane = self.window.panes[kind]
        self.window.tabs.setCurrentIndex(KINDS.index(kind))
        rows = self.rows(kind)
        # setCurrentItem clears the selection, so it goes first or it undoes
        # everything selected after it.
        pane.tree.setCurrentItem(rows[names[0]])
        pane.tree.clearSelection()
        for name in names:
            rows[name].setSelected(True)
        self.assertEqual(
            {record.location for record in pane.selected_records()},
            {self.rows(kind)[name].text(9) for name in names},
        )

    def run_dialog(self, action, prepare, accept=True, timeout=30.0):
        """Invoke a window action, filling in the dialog it opens.

        `prepare(dlg)` runs on the live dialog instead of exec() blocking on a
        human; whatever it leaves in the widgets is what the app then reads.

        The stand-in has to stay in place while the event loop turns: Attach
        reads `list vms` first and only builds its dialog in the callback, so
        a patch that ended with `action()` would let the real modal exec()
        through and hang the suite.
        """
        captured = {}

        def fake_exec(dlg):
            captured["dlg"] = dlg
            prepare(dlg)
            return QDialog.DialogCode.Accepted if accept else QDialog.DialogCode.Rejected

        with mock.patch.object(QDialog, "exec", fake_exec):
            action()
            self.assertTrue(
                wait_until(lambda: "dlg" in captured, timeout),
                "the action never opened a dialog",
            )
        return captured["dlg"]

    def delete_the_file(self, w):
        """Remove the selected medium, choosing the delete-the-file action."""
        def prepare(dlg):
            dlg.mode.setCurrentIndex(1)  # the delete action, trash or not
            with mock.patch.object(QMessageBox, "warning", return_value=YES):
                dlg._ok()

        self.run_dialog(w.remove_selected, prepare)
        self.assertTrue(self.settled())

    def trash_dir(self) -> str:
        return os.path.join(self.images, vboxfront.TRASH_DIR_NAME)


class CreateAndRemoveTest(E2ECase):
    def test_a_created_disk_reaches_the_registry_the_file_and_the_tree(self):
        w = self.open_window()
        self.assertEqual(self.rows(), {})
        target = os.path.join(self.images, "fresh.vdi")

        def prepare(dlg):
            dlg.path_edit.setText(target)
            dlg.spin.setValue(96)
            dlg.fmt_combo.setCurrentText("VDI")
            dlg._ok()

        self.run_dialog(w.create_disk, prepare)
        self.assertTrue(self.settled())

        self.assertTrue(os.path.isfile(target), "no image file was written")
        registry = [m["location"] for m in self.read_state()["media"]]
        self.assertIn(target, registry)
        row = self.rows()["fresh.vdi"]
        self.assertEqual(row.text(COL_CAPACITY), "96 MB")
        self.assertEqual(row.text(COL_STATE), "created")

    def test_removing_with_delete_moves_the_file_to_the_trash_and_drops_the_row(self):
        self.seed_disk("doomed.vdi")
        w = self.open_window()
        path = self.select("doomed.vdi").location
        self.assertTrue(os.path.exists(path))

        self.delete_the_file(w)

        trashed = os.path.join(self.trash_dir(), "doomed.vdi")
        self.assertFalse(os.path.exists(path), "the file was left where it was")
        self.assertTrue(os.path.exists(trashed), "nothing reached the trash")
        # The point of the trash: VBoxManage must not have been asked to
        # unlink anything, because nothing survives that.
        self.assertNotIn("--delete", " ".join(self.calls()))
        self.assertEqual(self.read_state()["media"], [])
        self.assertNotIn("doomed.vdi", self.rows())

    def test_undo_delete_brings_back_the_file_the_registration_and_the_row(self):
        self.seed_disk("regret.vdi")
        w = self.open_window()
        path = self.select("regret.vdi").location
        before = os.path.getsize(path)
        save_library("disk", [path])

        self.delete_the_file(w)
        self.assertNotIn("regret.vdi", self.rows())
        self.assertEqual(load_library("disk"), [])
        self.assertTrue(w.act_undo_delete.isEnabled())

        w.undo_delete()
        self.assertTrue(self.settled())

        self.assertTrue(os.path.exists(path), "the file never came back")
        self.assertEqual(os.path.getsize(path), before, "a different file came back")
        self.assertEqual(os.listdir(self.trash_dir()), [])
        self.assertIn(path, load_library("disk"))
        # The library entry is re-opened by the refresh, so the medium is
        # registered again and the row is back — under a new UUID, since the
        # old registration really was closed.
        registry = [m["location"] for m in self.read_state()["media"]]
        self.assertEqual(registry, [path])
        self.assertIn("regret.vdi", self.rows())
        self.assertFalse(w.act_undo_delete.isEnabled())

    def test_a_batch_delete_is_undone_as_one(self):
        for name in ("one.vdi", "two.vdi"):
            self.seed_disk(name)
        w = self.open_window()
        self.select_many(["one.vdi", "two.vdi"])
        paths = [os.path.join(self.images, name) for name in ("one.vdi", "two.vdi")]

        self.delete_the_file(w)
        self.assertEqual([p for p in paths if os.path.exists(p)], [])

        # One mistake, one undo: a Remove of two disks puts both back.
        w.undo_delete()
        self.assertTrue(self.settled())

        self.assertEqual([p for p in paths if os.path.exists(p)], paths)
        self.assertEqual(sorted(self.rows()), ["one.vdi", "two.vdi"])
        self.assertFalse(w.act_undo_delete.isEnabled())

    def test_with_the_trash_off_the_file_is_really_unlinked(self):
        get_settings().setValue("trash/enabled", False)
        self.seed_disk("doomed.vdi")
        w = self.open_window()
        path = self.select("doomed.vdi").location

        self.delete_the_file(w)

        self.assertFalse(os.path.exists(path), "the backing file survived --delete")
        self.assertFalse(os.path.isdir(self.trash_dir()))
        self.assertIn("--delete", " ".join(self.calls()))
        self.assertEqual(self.read_state()["media"], [])
        self.assertFalse(w.act_undo_delete.isEnabled())

    def test_unregistering_keeps_the_file(self):
        self.seed_disk("kept.vdi")
        w = self.open_window()
        path = self.select("kept.vdi").location

        self.run_dialog(w.remove_selected, lambda dlg: dlg._ok())
        self.assertTrue(self.settled())

        self.assertTrue(os.path.exists(path), "unregister must not delete")
        self.assertEqual(self.read_state()["media"], [])

    def test_creating_over_an_existing_file_is_refused_before_launching(self):
        taken = os.path.join(self.images, "taken.vdi")
        open(taken, "wb").close()
        w = self.open_window()

        def prepare(dlg):
            dlg.path_edit.setText(taken)
            with mock.patch.object(QMessageBox, "warning") as warn:
                dlg._ok()
            warn.assert_called_once()

        self.run_dialog(w.create_disk, prepare, accept=False)
        self.assertTrue(self.settled())
        self.assertNotIn("createmedium", " ".join(self.calls()))


    def test_a_failed_unregister_never_moves_the_file(self):
        # The move is the follow-up to a command that exited 0, and this is
        # why: a medium the registry no longer has is one closemedium cannot
        # close, and a file moved out from under it would be a second fault
        # on top of the first.
        self.seed_disk("contested.vdi")
        w = self.open_window()
        path = self.select("contested.vdi").location
        # The registry loses it behind the app's back — another client, or a
        # VBoxSVC that restarted between the refresh and the click.
        self.write_state(media=[], vms=[self.vm("alpha", VM_UUID)])

        self.delete_the_file(w)

        self.assertIn("closemedium", " ".join(self.calls()))
        self.assertTrue(os.path.exists(path), "a failed unregister moved the file")
        self.assertFalse(os.path.isdir(self.trash_dir()))
        self.assertFalse(w.act_undo_delete.isEnabled(),
                         "an undo was offered for a delete that never happened")

    def test_the_newest_delete_is_the_one_undone(self):
        for name in ("older.vdi", "newer.vdi"):
            self.seed_disk(name)
        w = self.open_window()
        older = os.path.join(self.images, "older.vdi")
        newer = os.path.join(self.images, "newer.vdi")

        self.select("older.vdi")
        self.delete_the_file(w)
        self.select("newer.vdi")
        self.delete_the_file(w)
        self.assertEqual([p for p in (older, newer) if os.path.exists(p)], [])

        w.undo_delete()
        self.assertTrue(self.settled())
        self.assertTrue(os.path.exists(newer), "the newest delete was not the one undone")
        self.assertFalse(os.path.exists(older), "an older delete came back with it")
        self.assertTrue(w.act_undo_delete.isEnabled(),
                        "the older delete stopped being undoable")

        w.undo_delete()
        self.assertTrue(self.settled())
        self.assertTrue(os.path.exists(older))
        self.assertEqual(sorted(self.rows()), ["newer.vdi", "older.vdi"])
        self.assertFalse(w.act_undo_delete.isEnabled())

    def test_a_medium_whose_file_is_already_gone_is_only_unregistered(self):
        self.seed_disk("ghost.vdi")
        w = self.open_window()
        path = self.select("ghost.vdi").location
        os.remove(path)  # something outside the app took it; the registry has not noticed

        self.delete_the_file(w)

        self.assertEqual(self.read_state()["media"], [])
        self.assertFalse(os.path.isdir(self.trash_dir()),
                         "a trash folder was made for a file that was not there")
        self.assertIn("already gone", w.runner.output.toPlainText())
        self.assertFalse(w.act_undo_delete.isEnabled(),
                         "an undo was offered for a file that never moved")

    def test_a_dvd_goes_to_the_trash_and_comes_back_to_its_own_shelf(self):
        self.seed_disk("install.iso", kind="dvd", format="ISO")
        w = self.open_window()
        path = self.select("install.iso", kind="dvd").location

        self.delete_the_file(w)
        self.assertNotIn("install.iso", self.rows("dvd"))
        self.assertTrue(os.path.exists(os.path.join(self.trash_dir(), "install.iso")))

        w.undo_delete()
        self.assertTrue(self.settled())

        self.assertTrue(os.path.exists(path))
        # The kind travels with the file: put back into the disk library, a
        # DVD would come back on the wrong shelf — or not at all.
        self.assertEqual(load_library("dvd"), [path])
        self.assertEqual(load_library("disk"), [])
        self.assertIn("install.iso", self.rows("dvd"))


class TrashSettingsTest(E2ECase):
    """What Settings says about deleting is what deleting then does.

    The other trash scenarios set the keys directly; these go through the
    dialog the user actually has, because a setting nothing reads is the
    easiest kind of lie to ship.
    """

    def change_settings(self, w, fill):
        self.run_dialog(w.open_settings, lambda dlg: (fill(dlg), dlg._ok()))
        self.assertTrue(self.settled())

    def test_turning_the_trash_off_brings_back_the_real_delete(self):
        self.seed_disk("doomed.vdi")
        w = self.open_window()
        path = self.select("doomed.vdi").location

        self.change_settings(w, lambda dlg: dlg.trash_check.setChecked(False))

        self.select("doomed.vdi")
        self.delete_the_file(w)
        self.assertIn("--delete", " ".join(self.calls()))
        self.assertFalse(os.path.exists(path), "the file was supposed to be erased")
        self.assertFalse(os.path.isdir(self.trash_dir()))
        self.assertFalse(w.act_undo_delete.isEnabled(),
                         "an unlinked file cannot be undone")

    def test_a_trash_folder_set_in_settings_is_where_the_file_lands(self):
        self.seed_disk("doomed.vdi")
        attic = os.path.join(self.dir, "attic")
        w = self.open_window()
        path = self.select("doomed.vdi").location

        self.change_settings(w, lambda dlg: dlg.trash_edit.setText(attic))

        self.select("doomed.vdi")
        self.delete_the_file(w)
        self.assertEqual(os.listdir(attic), ["doomed.vdi"])
        self.assertFalse(os.path.isdir(self.trash_dir()),
                         "the default trash was used although one was configured")

        w.undo_delete()
        self.assertTrue(self.settled())
        self.assertTrue(os.path.exists(path))
        self.assertEqual(os.listdir(attic), [])
        self.assertIn("doomed.vdi", self.rows())

    def test_the_vboxmanage_path_survives_a_trash_change(self):
        # The dialog writes every setting it owns on OK, so a trash edit must
        # not take the fake VBoxManage down with it.
        w = self.open_window()
        self.change_settings(w, lambda dlg: dlg.trash_check.setChecked(False))
        self.assertEqual(get_settings().value("vboxmanage_path", "", str), self.fake)


class ResizeCompactTest(E2ECase):
    def test_growing_a_disk_moves_the_capacity_the_listing_reports(self):
        self.seed_disk("grow.vdi", capacity_mb=64)
        w = self.open_window()
        self.select("grow.vdi")
        self.assertEqual(self.rows()["grow.vdi"].text(COL_CAPACITY), "64 MB")

        def prepare(dlg):
            dlg.spin.setValue(256)
            with mock.patch.object(QMessageBox, "warning", return_value=YES):
                dlg._ok()

        self.run_dialog(w.resize_selected, prepare)
        self.assertTrue(self.settled())

        self.assertEqual(self.rows()["grow.vdi"].text(COL_CAPACITY), "256 MB")
        self.assertEqual(self.read_state()["media"][0]["capacity_mb"], 256)

    def test_compacting_reports_what_it_actually_gave_back(self):
        # Seeded fully allocated; the fake's compact shrinks the file, and the
        # reclaim line is measured across the refresh rather than predicted.
        medium = self.seed_disk("fat.vdi", capacity_mb=64)
        with open(medium["location"], "wb") as handle:
            handle.write(b"\0" * 64 * 1024 * 1024)
        w = self.open_window()
        before = os.stat(medium["location"]).st_blocks
        self.select("fat.vdi")

        with mock.patch.object(QMessageBox, "question", return_value=YES):
            w.compact_selected()
        self.assertTrue(self.settled())

        self.assertLess(os.stat(medium["location"]).st_blocks, before)
        self.assertIn("[compact] fat.vdi: reclaimed",
                      w.runner.output.toPlainText())

    def test_compact_all_vdis_queues_every_one_of_them(self):
        for name in ("one.vdi", "two.vdi", "three.vdi"):
            medium = self.seed_disk(name, capacity_mb=32)
            with open(medium["location"], "wb") as handle:
                handle.write(b"\0" * 32 * 1024 * 1024)
        w = self.open_window()

        with mock.patch.object(QMessageBox, "question", return_value=YES):
            w.compact_all_vdis()
        self.assertTrue(self.settled())

        compacts = [c for c in self.calls() if "--compact" in c]
        self.assertEqual(len(compacts), 3)
        self.assertEqual(w.runner.output.toPlainText().count("reclaimed"), 3)


class CloneTest(E2ECase):
    def test_a_clone_produces_a_second_registered_image(self):
        self.seed_disk("src.vdi", capacity_mb=48)
        w = self.open_window()
        self.select("src.vdi")
        target = os.path.join(self.images, "copy.vmdk")

        def prepare(dlg):
            dlg.fmt.setCurrentText("VMDK")
            dlg.path_edit.setText(target)
            with mock.patch.object(QMessageBox, "warning", return_value=YES):
                dlg._ok()

        self.run_dialog(w.convert_selected, prepare)
        self.assertTrue(self.settled())

        self.assertTrue(os.path.isfile(target))
        rows = self.rows()
        self.assertIn("copy.vmdk", rows)
        self.assertEqual(rows["copy.vmdk"].text(1), "vmdk")
        self.assertTrue(os.path.isfile(os.path.join(self.images, "src.vdi")),
                        "the source must be left alone")

    def test_a_batch_convert_clones_every_selected_disk(self):
        self.seed_disk("a.vdi", capacity_mb=16)
        self.seed_disk("b.vdi", capacity_mb=16)
        out = os.path.join(self.dir, "out")
        os.makedirs(out)
        w = self.open_window()
        self.select_many(["a.vdi", "b.vdi"])

        def prepare(dlg):
            dlg.dir_edit.setText(out)
            dlg.fmt.setCurrentText("VDI")
            with mock.patch.object(QMessageBox, "question", return_value=YES):
                dlg._ok()

        self.run_dialog(w.convert_selected, prepare)
        self.assertTrue(self.settled())

        self.assertEqual(sorted(os.listdir(out)),
                         ["a-converted.vdi", "b-converted.vdi"])

    def test_a_batch_target_that_is_another_source_never_runs(self):
        """Regression: the caller deletes every target before the queue starts.

        A plan that aims one disk's clone at another's backing file therefore
        destroyed that disk before its own turn came round — which is exactly
        what re-running a convert over its own output folder produced.
        """
        self.seed_disk("a.vdi", capacity_mb=16)
        previous = self.seed_disk("a-converted.vdi", capacity_mb=16)
        w = self.open_window()
        self.select_many(["a.vdi", "a-converted.vdi"])

        def prepare(dlg):
            dlg.dir_edit.setText(self.images)
            dlg.fmt.setCurrentText("VDI")
            with mock.patch.object(QMessageBox, "warning") as warn, \
                 mock.patch.object(QMessageBox, "question", return_value=YES):
                dlg._ok()
            self.assertIn("source disk", warn.call_args[0][2])

        self.run_dialog(w.convert_selected, prepare, accept=False)
        self.assertTrue(self.settled())

        self.assertTrue(os.path.exists(previous["location"]),
                        "a selected disk's backing file was destroyed")
        self.assertNotIn("clonemedium", " ".join(self.calls()))


class AttachDetachTest(E2ECase):
    def test_attach_then_detach_round_trips_through_the_vm(self):
        self.seed_disk("guest.vdi")
        w = self.open_window()
        self.select("guest.vdi")
        self.assertEqual(self.rows()["guest.vdi"].text(COL_IN_USE), "")

        def prepare(dlg):
            self.assertTrue(wait_until(lambda: dlg.ctl_combo.count() > 0),
                            "the attach dialog never read the controllers")
            dlg.port_spin.setValue(1)
            dlg._ok()

        self.run_dialog(w.attach_selected, prepare)
        self.assertTrue(self.settled())

        attachments = self.read_state()["vms"][0]["attachments"]
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0]["port"], 1)
        self.assertEqual(self.rows()["guest.vdi"].text(COL_IN_USE), "alpha")

        self.select("guest.vdi")
        with mock.patch.object(QMessageBox, "question", return_value=YES):
            w.detach_selected()
        self.assertTrue(self.settled())

        self.assertEqual(self.read_state()["vms"][0]["attachments"], [])
        self.assertEqual(self.rows()["guest.vdi"].text(COL_IN_USE), "")

    def test_the_dialog_pre_selects_the_first_free_port(self):
        medium = self.seed_disk("second.vdi")
        state = self.read_state()
        state["vms"][0]["attachments"] = [
            {"controller": "SATA", "port": 0, "device": 0,
             "uuid": "ffffffff-0000-0000-0000-000000000000",
             "location": "/elsewhere/other.vdi"}
        ]
        self.write_state(**state)
        w = self.open_window()
        self.select("second.vdi")

        seen = {}

        def prepare(dlg):
            self.assertTrue(wait_until(lambda: dlg.ctl_combo.count() > 0))
            seen["port"] = dlg.port_spin.value()
            seen["device_max"] = dlg.device_spin.maximum()
            dlg._ok()

        self.run_dialog(w.attach_selected, prepare)
        self.assertTrue(self.settled())

        self.assertEqual(seen["port"], 1, "port 0 was already occupied")
        self.assertEqual(seen["device_max"], 0, "SATA has no device 1")
        self.assertEqual(
            {a["port"] for a in self.read_state()["vms"][0]["attachments"]},
            {0, 1},
        )
        self.assertEqual(medium["capacity_mb"], 64)

    def test_an_attached_medium_cannot_be_removed(self):
        self.seed_disk("busy.vdi")
        w = self.open_window()
        self.select("busy.vdi")

        def prepare(dlg):
            self.assertTrue(wait_until(lambda: dlg.ctl_combo.count() > 0))
            dlg._ok()

        self.run_dialog(w.attach_selected, prepare)
        self.assertTrue(self.settled())

        self.select("busy.vdi")
        with mock.patch.object(QMessageBox, "warning") as warn:
            w.remove_selected()
        warn.assert_called_once()
        self.assertIn("attached to alpha", warn.call_args[0][2])
        self.assertNotIn("closemedium", " ".join(self.calls()))

    def test_detaching_a_selection_reads_each_vm_once(self):
        self.seed_disk("d1.vdi")
        self.seed_disk("d2.vdi")
        state = self.read_state()
        state["vms"][0]["attachments"] = [
            {"controller": "SATA", "port": 0, "device": 0,
             "uuid": state["media"][0]["uuid"],
             "location": state["media"][0]["location"]},
            {"controller": "SATA", "port": 1, "device": 0,
             "uuid": state["media"][1]["uuid"],
             "location": state["media"][1]["location"]},
        ]
        self.write_state(**state)
        w = self.open_window()
        self.select_many(["d1.vdi", "d2.vdi"])

        before = len([c for c in self.calls() if c.startswith("showvminfo")])
        with mock.patch.object(QMessageBox, "question", return_value=YES):
            w.detach_selected()
        self.assertTrue(self.settled())

        after = [c for c in self.calls() if c.startswith("showvminfo")]
        self.assertEqual(len(after) - before, 1,
                         "one dump per VM, not one per attachment")
        self.assertEqual(self.read_state()["vms"][0]["attachments"], [])


class DifferencingChainTest(E2ECase):
    def test_a_child_nests_under_its_parent_and_locks_it(self):
        self.seed_disk("base.vdi", capacity_mb=64)
        w = self.open_window()
        self.select("base.vdi")
        child = os.path.join(self.images, "base-diff.vdi")

        def prepare(dlg):
            dlg.path_edit.setText(child)
            dlg._ok()

        self.run_dialog(w.create_diff, prepare)
        self.assertTrue(self.settled())

        pane = w.panes["disk"]
        self.assertEqual(pane.tree.topLevelItemCount(), 1)
        top = pane.tree.topLevelItem(0)
        self.assertEqual(top.text(COL_NAME), "base.vdi")
        self.assertEqual(top.child(0).text(COL_NAME), "base-diff.vdi")

        # The parent is read-only now; the app says so instead of letting
        # VBoxManage answer with VERR_VD_IMAGE_READ_ONLY.
        self.select("base.vdi")
        with mock.patch.object(QMessageBox, "warning") as warn:
            w.resize_selected()
        warn.assert_called_once()
        self.assertIn("base-diff.vdi", warn.call_args[0][2])

        self.select("base.vdi")
        with mock.patch.object(QMessageBox, "warning") as warn:
            w.remove_selected()
        self.assertIn("base-diff.vdi", warn.call_args[0][2])

    def test_a_cycle_in_the_registry_never_hides_a_medium(self):
        """Regression: looping Parent UUIDs left every medium in the loop with
        no root to hang from, so the rows simply vanished while the totals
        line went on counting them. `sethdparentuuid` can stamp exactly that.
        """
        first = self.seed_disk("left.vdi")
        second = self.seed_disk("right.vdi")
        state = self.read_state()
        state["media"][0]["parent"] = second["uuid"]
        state["media"][1]["parent"] = first["uuid"]
        self.write_state(**state)

        w = self.open_window()
        self.assertEqual(set(self.rows()), {"left.vdi", "right.vdi"})
        self.assertNotIn("shown", w.panes["disk"].totals.text())


class EncryptionTest(E2ECase):
    def test_encrypt_check_and_decrypt_round_trip_over_stdin(self):
        self.seed_disk("secret.vdi")
        w = self.open_window()
        self.select("secret.vdi")

        def encrypt(dlg):
            dlg.encrypt_radio.setChecked(True)
            dlg.password.setText("correct horse")
            dlg.confirm.setText("correct horse")
            dlg.pwid.setText("e2e-key")
            dlg._ok()

        self.run_dialog(w.encrypt_selected, encrypt)
        self.assertTrue(self.settled())

        medium = self.read_state()["media"][0]
        self.assertEqual(medium["encryption"], "enabled")
        self.assertEqual(medium["password"], "correct horse")
        self.assertEqual(medium["password_id"], "e2e-key")
        self.assertIn("AES-XTS256-PLAIN64",
                      self.rows()["secret.vdi"].text(6))
        self.assertNotIn("correct horse", " ".join(self.calls()),
                         "the password must never reach the command line")

        # A wrong password is rejected by the command, not by the dialog.
        self.select("secret.vdi")

        def check_wrong(dlg):
            dlg.old_password.setText("wrong")
            dlg._check_password()

        self.run_dialog(w.encrypt_selected, check_wrong)
        self.assertTrue(self.settled())
        self.assertIn("[exit 1]", w.runner.output.toPlainText())

        self.select("secret.vdi")

        def decrypt(dlg):
            dlg.decrypt_radio.setChecked(True)
            dlg.old_password.setText("correct horse")
            dlg._ok()

        self.run_dialog(w.encrypt_selected, decrypt)
        self.assertTrue(self.settled())
        self.assertEqual(self.read_state()["media"][0]["encryption"], "disabled")

    def test_changing_a_password_shreds_both_temp_files(self):
        # Two secrets cannot share one stdin stream, so this path spills them
        # to 0600 files; nothing of them may outlive the command.
        self.seed_disk("rekey.vdi", encryption="enabled", password="old one",
                       cipher="AES-XTS256-PLAIN64", password_id="before")
        w = self.open_window()
        self.select("rekey.vdi")

        written: list[str] = []
        real_write = vboxfront.write_secret_file

        def spy(secret):
            path = real_write(secret)
            written.append(path)
            return path

        def change(dlg):
            dlg.change_radio.setChecked(True)
            dlg.old_password.setText("old one")
            dlg.password.setText("new one")
            dlg.confirm.setText("new one")
            dlg.pwid.setText("after")
            dlg._ok()

        with mock.patch.object(media_dialogs_module, "write_secret_file", spy):
            self.run_dialog(w.encrypt_selected, change)
            self.assertTrue(self.settled())

        self.assertEqual(len(written), 2)
        for path in written:
            self.assertFalse(os.path.exists(path), f"{path} outlived the command")
        medium = self.read_state()["media"][0]
        self.assertEqual(medium["password"], "new one")
        self.assertEqual(medium["password_id"], "after")

    def test_a_replay_of_a_stdin_password_command_is_refused(self):
        self.seed_disk("secret.vdi")
        w = self.open_window()
        self.select("secret.vdi")

        def encrypt(dlg):
            dlg.encrypt_radio.setChecked(True)
            dlg.password.setText("p")
            dlg.confirm.setText("p")
            dlg._ok()

        self.run_dialog(w.encrypt_selected, encrypt)
        self.assertTrue(self.settled())

        recorded = [e["command"] for e in load_history()]
        self.assertTrue(any("encryptmedium" in c for c in recorded))
        blocked = next(c for c in recorded if "encryptmedium" in c)
        self.assertIn("never stored", vboxfront.rerun_blocker(blocked))


class LibraryTest(E2ECase):
    def test_an_added_image_survives_a_window_restart(self):
        # Modern VirtualBox forgets a standalone registration when VBoxSVC
        # exits; the app's own library is what keeps the row on screen.
        path = os.path.join(self.images, "standalone.vdi")
        with open(path, "wb") as handle:
            handle.truncate(32 * 1024 * 1024)

        w = self.open_window()
        with mock.patch.object(QFileDialog, "getOpenFileName",
                               return_value=(path, "")):
            w.add_media_from_file()
        self.assertTrue(self.settled())
        self.assertIn("standalone.vdi", self.rows())
        self.assertIn(path, load_library("disk"))

        # A fresh registry is exactly what a VBoxSVC restart looks like.
        self.write_state(media=[], vms=[self.vm("alpha", VM_UUID)])
        with mock.patch.object(QMessageBox, "question", return_value=YES):
            self.window.close()
        self.window.deleteLater()
        self.window = None
        QApplication.processEvents()

        self.open_window()
        self.assertIn("standalone.vdi", self.rows(),
                      "the library did not re-open the image")

    def test_removing_a_medium_also_prunes_its_library_entry(self):
        path = os.path.join(self.images, "temp.vdi")
        with open(path, "wb") as handle:
            handle.truncate(16 * 1024 * 1024)
        w = self.open_window()
        with mock.patch.object(QFileDialog, "getOpenFileName",
                               return_value=(path, "")):
            w.add_media_from_file()
        self.assertTrue(self.settled())
        self.assertIn(path, load_library("disk"))

        self.select("temp.vdi")
        self.run_dialog(w.remove_selected, lambda dlg: dlg._ok())
        self.assertTrue(self.settled())
        self.assertNotIn(path, load_library("disk"))

    def test_an_orphan_scan_finds_and_adopts_an_unregistered_image(self):
        stray = os.path.join(self.images, "stray.vdi")
        with open(stray, "wb") as handle:
            handle.truncate(8 * 1024 * 1024)
        w = self.open_window()
        self.assertEqual(self.rows(), {})

        def prepare(dlg):
            dlg.folders.clear()
            dlg.folders.addItem(self.images)
            dlg._scan()
            self.assertEqual(dlg.results.count(), 1)
            dlg._ok()

        self.run_dialog(w.open_orphan_scan, prepare)
        self.assertTrue(self.settled())

        self.assertIn(stray, load_library("disk"))
        self.assertIn("stray.vdi", self.rows())

    def test_the_scan_does_not_offer_back_what_was_just_deleted(self):
        self.seed_disk("deleted.vdi")
        w = self.open_window()
        self.select("deleted.vdi")
        self.delete_the_file(w)
        self.assertTrue(os.path.exists(os.path.join(self.trash_dir(), "deleted.vdi")))

        def prepare(dlg):
            dlg.folders.clear()
            dlg.folders.addItem(self.images)
            dlg._scan()
            # The trash is under the folder being scanned; offering to adopt
            # an image the user has just deleted is the opposite of the point.
            self.assertEqual(dlg.results.count(), 0)

        # Closed rather than accepted: with nothing found there is nothing to
        # check, and OK with nothing checked is a modal that says so.
        self.run_dialog(w.open_orphan_scan, prepare, accept=False)
        self.assertTrue(self.settled())
        self.assertEqual(load_library("disk"), [])


class ImportRawTest(E2ECase):
    def test_a_raw_image_is_converted_and_lands_in_the_library(self):
        raw = os.path.join(self.dir, "disk.raw")
        with open(raw, "wb") as handle:
            handle.write(b"\0" * 8 * 1024 * 1024)
        target = os.path.join(self.images, "imported.vdi")
        w = self.open_window()

        with mock.patch.object(QInputDialog, "getItem", return_value=("VDI", True)), \
             mock.patch.object(QFileDialog, "getSaveFileName",
                               return_value=(target, "")):
            w.convert_from_raw(raw)
        self.assertTrue(self.settled())

        self.assertTrue(os.path.isfile(target))
        self.assertIn(target, load_library("disk"))
        self.assertIn("imported.vdi", self.rows())


class HealthAndResolveTest(E2ECase):
    def test_a_file_that_vanished_is_reported_and_can_be_re_pointed(self):
        medium = self.seed_disk("wander.vdi")
        w = self.open_window()
        self.assertIn("wander.vdi", self.rows())

        # Move it behind the app's back: the registry still says it is fine
        # because VBoxSVC caches State until something opens the medium.
        moved = os.path.join(self.dir, "elsewhere.vdi")
        os.replace(medium["location"], moved)

        findings = vboxfront.health_findings({"disk": w.panes["disk"].records,
                                              "dvd": [], "floppy": []})
        self.assertTrue(any("backing file is missing" in f.problem for f in findings))

        self.select("wander.vdi")

        def prepare(dlg):
            dlg.relocate_radio.setChecked(True)
            dlg.path_edit.setText(moved)
            dlg._ok()

        self.run_dialog(w.resolve_selected, prepare)
        self.assertTrue(self.settled())

        self.assertEqual(self.read_state()["media"][0]["location"], moved)
        self.assertIn("elsewhere.vdi", self.rows())

    def test_a_moved_file_is_found_by_its_uuid_and_re_pointed(self):
        medium = self.seed_disk("roam.vdi")
        decoy = self.seed_disk("decoy.vdi")
        w = self.open_window()
        # Renamed and buried two folders down, beside an unregistered copy of
        # another disk that carries the old name: only the UUID can tell.
        moved = os.path.join(self.images, "renamed", "deeper", "kept.vdi")
        os.makedirs(os.path.dirname(moved))
        os.replace(medium["location"], moved)
        lookalike = os.path.join(self.images, "renamed", "roam.vdi")
        shutil.copyfile(decoy["location"], lookalike)
        self.select("roam.vdi")
        searched = {}

        def finder_exec(finder):
            searched["folders"] = finder.folder_paths()
            self.assertTrue(wait_until(lambda: not finder.searching()))
            searched["found"] = [c.path for c in finder.candidates]
            finder._use()
            return QDialog.DialogCode.Accepted

        def prepare(dlg):
            with mock.patch.object(LocateMovedDialog, "exec", finder_exec):
                dlg._find()
            dlg._ok()

        self.run_dialog(w.resolve_selected, prepare)
        self.assertTrue(self.settled())

        self.assertEqual(searched["folders"][0], self.images,
                         "the search starts where the file used to be")
        self.assertEqual(searched["found"], [moved])
        self.assertEqual(self.read_state()["media"][0]["location"], moved)
        self.assertEqual(self.rows()["kept.vdi"].text(COL_STATE), "created")
        # It reads headers itself: no VBoxManage call opened the candidates.
        self.assertFalse(any(lookalike in c for c in self.calls()))

    def test_re_pointing_at_a_different_image_is_refused_before_running(self):
        medium = self.seed_disk("lost.vdi")
        other = self.seed_disk("other.vdi")
        w = self.open_window()
        os.remove(medium["location"])
        impostor = os.path.join(self.dir, "lost.vdi")
        shutil.copyfile(other["location"], impostor)
        self.select("lost.vdi")
        warned = []

        def prepare(dlg):
            dlg.path_edit.setText(impostor)
            with mock.patch.object(QMessageBox, "warning",
                                   side_effect=lambda *a: warned.append(a[2])):
                dlg._ok()

        self.run_dialog(w.resolve_selected, prepare)
        self.assertTrue(self.settled())
        self.assertTrue(warned and other["uuid"] in warned[0])
        self.assertFalse(any("--setlocation" in c for c in self.calls()),
                         "VirtualBox would have accepted it and stayed broken")
        self.assertEqual(self.read_state()["media"][0]["location"], medium["location"])

    def test_a_dry_run_queues_one_read_only_check_per_vdi(self):
        self.seed_disk("check1.vdi")
        self.seed_disk("check2.vdi")
        w = self.open_window()

        def prepare(dlg):
            with mock.patch.object(QMessageBox, "question", return_value=YES):
                dlg._start_dry_run()

        self.run_dialog(w.open_health, prepare)
        self.assertTrue(self.settled())

        repairs = [c for c in self.calls() if "repairhd" in c]
        self.assertEqual(len(repairs), 2)
        self.assertTrue(all("-dry-run" in c for c in repairs),
                        "a health check must never write")
        self.assertIn("writes nothing", w.runner.output.toPlainText())

    def test_stamping_a_registered_image_is_visible_as_damage_afterwards(self):
        medium = self.seed_disk("copy.vdi")
        w = self.open_window()

        def prepare(dlg):
            dlg.path_edit.setText(medium["location"])
            dlg.new_radio.setChecked(True)
            with mock.patch.object(QMessageBox, "warning", return_value=YES):
                dlg._ok()

        self.run_dialog(w.open_uuid_tools, prepare)
        self.assertTrue(self.settled())

        row = self.rows()["copy.vdi"]
        self.assertEqual(row.text(COL_STATE), "inaccessible")
        findings = vboxfront.health_findings({"disk": w.panes["disk"].records,
                                              "dvd": [], "floppy": []})
        self.assertTrue(any(f.level == "error" for f in findings))


class ContentsTest(E2ECase):
    def test_a_byte_range_is_read_straight_out_of_the_image(self):
        medium = self.seed_disk("payload.vdi", capacity_mb=4)
        with open(medium["location"], "r+b") as handle:
            handle.seek(2048)
            handle.write(b"VBOXFRONT-E2E")
        out = os.path.join(self.dir, "range.bin")
        w = self.open_window()
        self.select("payload.vdi")

        def prepare(dlg):
            dlg.offset_edit.setText("0x800")
            dlg.size_edit.setText("16")
            dlg.save_radio.setChecked(True)
            dlg.path_edit.setText(out)
            dlg._ok()

        self.run_dialog(w.show_contents_selected, prepare)
        self.assertTrue(self.settled())

        with open(out, "rb") as handle:
            self.assertTrue(handle.read().startswith(b"VBOXFRONT-E2E"))

    def test_a_hex_dump_lands_in_the_output_panel(self):
        self.seed_disk("hex.vdi", capacity_mb=4)
        w = self.open_window()
        self.select("hex.vdi")

        def prepare(dlg):
            dlg.size_edit.setText("32")
            dlg.hex_radio.setChecked(True)
            dlg._ok()

        self.run_dialog(w.show_contents_selected, prepare)
        self.assertTrue(self.settled())
        self.assertIn("00000000:", w.runner.output.toPlainText())


class PropertiesTest(E2ECase):
    def test_a_type_and_description_change_reaches_the_registry(self):
        self.seed_disk("props.vdi")
        w = self.open_window()
        self.select("props.vdi")

        def prepare(dlg):
            dlg.type_combo.setCurrentText("immutable")
            dlg.desc_edit.setPlainText("built by the e2e suite")
            dlg._ok()

        self.run_dialog(w.edit_properties_selected, prepare)
        self.assertTrue(self.settled())

        medium = self.read_state()["media"][0]
        self.assertEqual(medium["type"], "immutable")
        self.assertEqual(medium["description"], "built by the e2e suite")

    def test_a_multiline_description_still_parses_back_into_one_medium(self):
        """Regression: continuations print flush left, blank lines included.

        A description with a blank line followed by a "UUID:" line used to
        drop the medium from the listing and put a phantom in its place.
        """
        self.seed_disk("notes.vdi")
        w = self.open_window()
        self.select("notes.vdi")
        text = "cloned from\n\nUUID:           not-a-real-record\nand resized"

        def prepare(dlg):
            dlg.desc_edit.setPlainText(text)
            dlg._ok()

        self.run_dialog(w.edit_properties_selected, prepare)
        self.assertTrue(self.settled())

        records = w.panes["disk"].records
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].uuid, self.read_state()["media"][0]["uuid"])
        self.assertNotIn("\n", records[0].uuid)
        self.assertIn("notes.vdi", self.rows())

    def test_a_format_property_is_set_and_deleted(self):
        self.seed_disk("fmt.vdi")
        w = self.open_window()
        self.select("fmt.vdi")

        def set_it(dlg):
            dlg._edits["AllocationBlockSize"].setText("2097152")

        self.run_dialog(w.edit_medium_properties, set_it)
        self.assertTrue(self.settled())
        self.assertEqual(
            self.read_state()["media"][0]["properties"]["AllocationBlockSize"],
            "2097152",
        )

        self.select("fmt.vdi")
        self.run_dialog(w.edit_medium_properties,
                        lambda dlg: dlg._edits["AllocationBlockSize"].setText(""))
        self.assertTrue(self.settled())
        self.assertNotIn("AllocationBlockSize",
                         self.read_state()["media"][0]["properties"])


class MoveTest(E2ECase):
    def test_moving_a_disk_relocates_the_file_and_the_library_entry(self):
        path = os.path.join(self.images, "mover.vdi")
        with open(path, "wb") as handle:
            handle.truncate(16 * 1024 * 1024)
        w = self.open_window()
        with mock.patch.object(QFileDialog, "getOpenFileName",
                               return_value=(path, "")):
            w.add_media_from_file()
        self.assertTrue(self.settled())

        destination = os.path.join(self.dir, "moved.vdi")
        self.select("mover.vdi")
        with mock.patch.object(QFileDialog, "getSaveFileName",
                               return_value=(destination, "")):
            w.move_selected()
        self.assertTrue(self.settled())

        self.assertTrue(os.path.isfile(destination))
        self.assertFalse(os.path.exists(path))
        self.assertIn(destination, load_library("disk"))
        self.assertNotIn(path, load_library("disk"))


class QueueAndHistoryTest(E2ECase):
    def test_a_queue_stops_at_the_first_failure(self):
        self.seed_disk("ok.vdi", capacity_mb=16)
        # A medium whose file is gone: compacting it fails in the fake the way
        # it does for real, and everything queued behind it must be dropped.
        broken = self.seed_disk("broken.vdi", capacity_mb=16)
        os.remove(broken["location"])
        self.seed_disk("never.vdi", capacity_mb=16)
        w = self.open_window()
        self.select_many(["broken.vdi", "never.vdi"])

        with mock.patch.object(QMessageBox, "question", return_value=YES):
            w.compact_selected()
        self.assertTrue(self.settled())

        output = w.runner.output.toPlainText()
        self.assertIn("[queue] aborted", output)
        self.assertNotIn("never.vdi", [c.split()[-2] for c in self.calls()
                                       if "--compact" in c])

    def test_every_mutating_command_is_recorded_with_its_exit_code(self):
        self.seed_disk("hist.vdi")
        w = self.open_window()
        self.select("hist.vdi")

        def prepare(dlg):
            dlg.spin.setValue(256)
            with mock.patch.object(QMessageBox, "warning", return_value=YES):
                dlg._ok()

        self.run_dialog(w.resize_selected, prepare)
        self.assertTrue(self.settled())

        entries = load_history()
        self.assertTrue(entries)
        last = entries[-1]
        self.assertIn("--resize", last["command"])
        self.assertEqual(last["exit"], 0)
        # Refresh traffic must not bury the history under `list` noise.
        self.assertFalse(any("list -l hdds" in e["command"] for e in entries))


class ExportTest(E2ECase):
    def test_a_csv_export_carries_the_real_registry(self):
        self.seed_disk("export1.vdi", capacity_mb=64)
        self.seed_disk("export2.vdi", capacity_mb=128)
        w = self.open_window()
        out = os.path.join(self.dir, "listing.csv")

        with mock.patch.object(QFileDialog, "getSaveFileName",
                               return_value=(out, "CSV (*.csv)")):
            w.export_listing()

        import csv
        with open(out, encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(sorted(r["name"] for r in rows),
                         ["export1.vdi", "export2.vdi"])
        self.assertEqual(
            {r["name"]: r["capacity_mb"] for r in rows},
            {"export1.vdi": "64", "export2.vdi": "128"},
        )

    def test_a_json_name_under_the_csv_filter_still_writes_json(self):
        self.seed_disk("one.vdi")
        w = self.open_window()
        out = os.path.join(self.dir, "listing.json")
        with mock.patch.object(QFileDialog, "getSaveFileName",
                               return_value=(out, "CSV (*.csv)")):
            w.export_listing()
        with open(out, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)[0]["name"], "one.vdi")


class FloppyAndFatTest(E2ECase):
    def test_a_formatted_floppy_is_created_on_its_own_tab(self):
        w = self.open_window()
        target = os.path.join(self.images, "boot.img")

        def prepare(dlg):
            dlg.path_edit.setText(target)
            dlg.spin.setValue(2)
            dlg.format_check.setChecked(True)
            dlg._ok()

        self.run_dialog(w.create_floppy, prepare)
        self.assertTrue(self.settled())

        self.assertTrue(os.path.isfile(target))
        self.assertIn("boot.img", self.rows("floppy"))
        self.assertEqual(self.read_state()["media"][0]["kind"], "floppy")

    def test_formatting_a_disk_as_fat_goes_through_mediumio(self):
        self.seed_disk("fat.vdi")
        w = self.open_window()
        self.select("fat.vdi")
        with mock.patch.object(QMessageBox, "warning", return_value=YES):
            w.formatfat_selected()
        self.assertTrue(self.settled())
        self.assertEqual(self.read_state()["media"][0]["properties"]["Formatted"],
                         "FAT")


class StartupTest(E2ECase):
    def test_a_misconfigured_vboxmanage_is_reported_once_at_startup(self):
        get_settings().setValue("vboxmanage_path", os.path.join(self.dir, "nope"))
        with mock.patch.object(QMessageBox, "warning") as warn:
            self.window = MainWindow()
            QApplication.processEvents()
        warn.assert_called_once()
        self.assertIn("not an executable file", warn.call_args[0][2])
        get_settings().setValue("vboxmanage_path", self.fake)

    def test_the_version_flag_prints_and_exits(self):
        import subprocess
        out = subprocess.run(
            [sys.executable, os.path.join(ROOT, "vboxfront.py"), "--version"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(out.returncode, 0)
        self.assertEqual(out.stdout.strip(),
                         f"vboxfront {vboxfront.APP_VERSION}")


class CompressedImportTest(E2ECase):
    """`convertfromraw stdin` — a compressed image, never unpacked to disk."""

    def _archive(self, name="disk.img.gz", payload=b"\xa5" * (3 << 20)):
        import gzip
        raw = os.path.join(self.dir, name)
        with gzip.open(raw, "wb") as handle:
            handle.write(payload)
        return raw, len(payload)

    def test_an_archive_is_streamed_straight_into_a_managed_image(self):
        archive, size = self._archive()
        target = os.path.join(self.images, "imported.vdi")
        w = self.open_window()

        def prepare(dlg):
            # gzip metadata cannot establish the full length.
            self.assertEqual(dlg.size_edit.text(), "")
            dlg._measure()
            self.assertTrue(wait_until(lambda: dlg._measure_worker is None))
            self.assertEqual(dlg.size_edit.text(), str(size))
            dlg.path_edit.setText(target)
            dlg._ok()

        with mock.patch.object(QFileDialog, "getOpenFileName",
                               return_value=(archive, "")):
            self.run_dialog(w.import_compressed, prepare)
        self.assertTrue(self.settled())

        self.assertTrue(os.path.isfile(target), "no image was written")
        self.assertEqual(os.path.getsize(target), size,
                         "the whole stream did not arrive")
        with open(target, "rb") as handle:
            # Past the header the fake stamps its UUID into, as a real VDI
            # header occupies the start of the file too.
            handle.seek(1 << 20)
            self.assertEqual(handle.read(16), b"\xa5" * 16)
        # No unpacked copy was ever written beside the archive.
        self.assertEqual(
            sorted(f for f in os.listdir(self.dir) if f.startswith("disk.img")),
            ["disk.img.gz"],
        )
        self.assertIn(target, load_library("disk"))
        self.assertIn("imported.vdi", self.rows())

    def test_a_bzip2_archive_is_measured_then_imported(self):
        import bz2
        payload = b"\x5a" * (2 << 20)
        archive = os.path.join(self.dir, "disk.img.bz2")
        with bz2.open(archive, "wb") as handle:
            handle.write(payload)
        target = os.path.join(self.images, "measured.vdi")
        w = self.open_window()

        def prepare(dlg):
            # bzip2 records no length at all, so the field starts empty.
            self.assertEqual(dlg.size_edit.text(), "")
            dlg._measure()
            self.assertTrue(wait_until(lambda: dlg._measure_worker is None))
            self.assertEqual(dlg.size_edit.text(), str(len(payload)))
            dlg.path_edit.setText(target)
            dlg._ok()

        with mock.patch.object(QFileDialog, "getOpenFileName",
                               return_value=(archive, "")):
            self.run_dialog(w.import_compressed, prepare)
        self.assertTrue(self.settled())
        self.assertEqual(os.path.getsize(target), len(payload))

    def test_a_wrong_byte_count_fails_loudly_and_leaves_nothing(self):
        archive, size = self._archive()
        target = os.path.join(self.images, "short.vdi")
        w = self.open_window()

        def prepare(dlg):
            dlg.size_edit.setText(str(size * 2))  # more than the stream holds
            dlg.path_edit.setText(target)
            dlg._ok()

        with mock.patch.object(QFileDialog, "getOpenFileName",
                               return_value=(archive, "")):
            self.run_dialog(w.import_compressed, prepare)
        self.assertTrue(self.settled())
        self.assertIn("[exit 1]", w.runner.output.toPlainText())
        self.assertFalse(os.path.exists(target), "a truncated image was kept")


class ExportRawTest(E2ECase):
    def test_a_disk_exports_to_a_flat_image_that_stays_unregistered(self):
        medium = self.seed_disk("source.vdi", capacity_mb=8)
        target = os.path.join(self.dir, "flat.img")
        w = self.open_window()
        self.select("source.vdi")

        with mock.patch.object(QFileDialog, "getSaveFileName",
                               return_value=(target, "")), \
             mock.patch.object(QMessageBox, "question", return_value=YES), \
             mock.patch.object(QMessageBox, "warning", return_value=YES):
            w.export_raw()
        self.assertTrue(self.settled())

        self.assertTrue(os.path.isfile(target))
        self.assertEqual(os.path.getsize(target), 8 * 1024 * 1024,
                         "a raw image is flat — its whole capacity")
        registered = [m["location"] for m in self.read_state()["media"]]
        self.assertNotIn(target, registered,
                         "RAW cannot be a managed medium and must not register")
        self.assertIn(medium["location"], registered)


class HealthCleanupTest(E2ECase):
    def test_entries_whose_file_is_gone_are_unregistered_in_one_pass(self):
        alive = self.seed_disk("alive.vdi")
        gone_one = self.seed_disk("gone1.vdi")
        gone_two = self.seed_disk("gone2.vdi")
        w = self.open_window()
        for medium in (gone_one, gone_two):
            os.remove(medium["location"])
        w.refresh_media()
        self.assertTrue(self.settled())

        def prepare(dlg):
            with mock.patch.object(QMessageBox, "question", return_value=YES):
                dlg._start_cleanup()

        self.run_dialog(w.open_health, prepare)
        self.assertTrue(self.settled())

        left = [m["location"] for m in self.read_state()["media"]]
        self.assertEqual(left, [alive["location"]])
        closes = [c for c in self.calls() if c.startswith("closemedium")]
        self.assertEqual(len(closes), 2)
        self.assertTrue(all("--delete" not in c for c in closes),
                        "there is no file left to delete")

    def test_a_registry_snapshot_is_written_before_the_cleanup(self):
        medium = self.seed_disk("gone.vdi")
        w = self.open_window()
        os.remove(medium["location"])
        w.refresh_media()
        self.assertTrue(self.settled())

        def prepare(dlg):
            with mock.patch.object(QMessageBox, "question", return_value=YES):
                dlg._start_cleanup()

        self.run_dialog(w.open_health, prepare)
        self.assertTrue(self.settled())

        written = os.listdir(vboxfront.snapshot_dir())
        self.assertTrue(any(f.endswith("-health-cleanup.json") for f in written))


class DiscardScanTest(E2ECase):
    def test_a_disk_attached_without_discard_is_reported(self):
        medium = self.seed_disk("guest.vdi")
        state = self.read_state()
        state["vms"][0]["attachments"] = [{
            "controller": "SATA", "port": 0, "device": 0,
            "uuid": medium["uuid"], "location": medium["location"],
        }]
        self.write_state(**state)
        w = self.open_window()

        seen = {}

        def prepare(dlg):
            seen["findings"] = [
                dlg.list.item(i).text() for i in range(dlg.list.count())
            ]
            dlg.reject()

        with mock.patch.object(QDialog, "exec",
                               lambda dlg: (prepare(dlg), 0)[1]):
            w.scan_attach_flags()
            self.assertTrue(wait_until(lambda: "findings" in seen, 20))
        self.assertTrue(
            any("without --discard" in line for line in seen["findings"]),
            seen["findings"],
        )


class MultiAttachTest(E2ECase):
    def test_a_selection_fills_consecutive_free_slots(self):
        for name in ("one.vdi", "two.vdi", "three.vdi"):
            self.seed_disk(name, capacity_mb=16)
        w = self.open_window()
        self.select_many(["one.vdi", "three.vdi", "two.vdi"])

        def prepare(dlg):
            self.assertTrue(wait_until(lambda: dlg.ctl_combo.count() > 0))
            dlg._ok()

        self.run_dialog(w.attach_selected, prepare)
        self.assertTrue(self.settled())

        attachments = self.read_state()["vms"][0]["attachments"]
        self.assertEqual(len(attachments), 3)
        self.assertEqual(sorted(a["port"] for a in attachments), [0, 1, 2])
        self.assertEqual(len({a["uuid"] for a in attachments}), 3)

    def test_an_occupied_slot_is_stepped_over_not_replaced(self):
        existing = self.seed_disk("resident.vdi", capacity_mb=16)
        self.seed_disk("new1.vdi", capacity_mb=16)
        self.seed_disk("new2.vdi", capacity_mb=16)
        state = self.read_state()
        state["vms"][0]["attachments"] = [{
            "controller": "SATA", "port": 0, "device": 0,
            "uuid": existing["uuid"], "location": existing["location"],
        }]
        self.write_state(**state)
        w = self.open_window()
        self.select_many(["new1.vdi", "new2.vdi"])

        def prepare(dlg):
            self.assertTrue(wait_until(lambda: dlg.ctl_combo.count() > 0))
            dlg._ok()

        self.run_dialog(w.attach_selected, prepare)
        self.assertTrue(self.settled())

        attachments = self.read_state()["vms"][0]["attachments"]
        self.assertEqual(len(attachments), 3, "the resident disk was detached")
        self.assertIn(existing["uuid"], {a["uuid"] for a in attachments})


class MultiPropertiesTest(E2ECase):
    def test_one_type_change_reaches_every_selected_medium(self):
        for name in ("p1.vdi", "p2.vdi"):
            self.seed_disk(name)
        w = self.open_window()
        self.select_many(["p1.vdi", "p2.vdi"])

        def prepare(dlg):
            dlg.type_combo.setCurrentText("writethrough")
            dlg._ok()

        self.run_dialog(w.edit_properties_selected, prepare)
        self.assertTrue(self.settled())

        types = {m["type"] for m in self.read_state()["media"]}
        self.assertEqual(types, {"writethrough"})


class UndoChangeTest(E2ECase):
    def test_a_move_is_undone_file_registry_and_library_alike(self):
        disk = self.seed_disk("mv.vdi")
        old = disk["location"]
        new = os.path.join(self.images, "elsewhere", "mv.vdi")
        save_library("disk", [old])
        w = self.open_window()
        self.select("mv.vdi")
        with mock.patch.object(QFileDialog, "getSaveFileName", return_value=(new, "")):
            w.move_selected()
        self.assertTrue(self.settled())
        self.assertTrue(os.path.isfile(new))
        self.assertEqual(load_library("disk"), [new])
        self.assertTrue(w.act_undo_change.isEnabled())
        self.assertEqual(w.act_undo_change.text(), "Undo move of mv.vdi")

        with mock.patch.object(QMessageBox, "question", return_value=YES):
            w.undo_change()
        self.assertTrue(self.settled())
        self.assertTrue(os.path.isfile(old))
        self.assertFalse(os.path.exists(new))
        self.assertEqual(self.read_state()["media"][0]["location"], old)
        self.assertEqual(load_library("disk"), [old])
        self.assertFalse(w.act_undo_change.isEnabled())

    def test_a_properties_edit_is_undone_for_every_medium(self):
        self.seed_disk("u1.vdi", description="first")
        self.seed_disk("u2.vdi")
        w = self.open_window()
        self.select_many(["u1.vdi", "u2.vdi"])

        def prepare(dlg):
            dlg.type_combo.setCurrentText("writethrough")
            dlg._ok()

        self.run_dialog(w.edit_properties_selected, prepare)
        self.assertTrue(self.settled())
        self.assertEqual({m["type"] for m in self.read_state()["media"]}, {"writethrough"})
        self.assertEqual(w.act_undo_change.text(), "Undo properties of 2 media")
        with mock.patch.object(QMessageBox, "question", return_value=YES):
            w.undo_change()
        self.assertTrue(self.settled())
        media = self.read_state()["media"]
        self.assertEqual({m["type"] for m in media}, {"normal"})
        self.assertEqual(media[0]["description"], "first")

    def test_declining_the_confirmation_keeps_the_undo(self):
        self.seed_disk("keep.vdi")
        w = self.open_window()
        self.select("keep.vdi")
        new = os.path.join(self.images, "keep2.vdi")
        with mock.patch.object(QFileDialog, "getSaveFileName", return_value=(new, "")):
            w.move_selected()
        self.assertTrue(self.settled())
        with mock.patch.object(QMessageBox, "question", return_value=NO):
            w.undo_change()
        self.assertTrue(self.settled())
        self.assertTrue(os.path.isfile(new))
        self.assertTrue(w.act_undo_change.isEnabled())


def write_at(path: str, offset: int, data: bytes) -> None:
    with open(path, "r+b") as handle:
        handle.seek(offset)
        handle.write(data)


def finish_verify(dlg):
    """Stand-in for VerifyDialog.exec: let the hashing finish, then accept."""
    dlg.task.wait(30_000)
    wait_until(lambda: dlg.results is not None, 10)
    finish_verify.last = dlg
    return QDialog.DialogCode.Accepted


class FlattenAndVerifyTest(E2ECase):
    MB = 1024 * 1024

    def seed_chain(self):
        base = self.seed_disk("base.vdi", capacity_mb=8)
        write_at(base["location"], 2 * self.MB, b"base data" * 100)
        child = self.seed_disk("child.vdi", capacity_mb=8, parent=base["uuid"],
                               variant="dynamic differencing")
        write_at(child["location"], 5 * self.MB, b"child data" * 100)
        return base, child

    def test_flattening_a_chain_yields_one_image_with_every_layer(self):
        _base, child = self.seed_chain()
        w = self.open_window()
        self.select("child.vdi")
        target = os.path.join(self.images, "base-flat.vdi")

        def prepare(dlg):
            self.assertEqual(dlg.path_edit.text(), target)
            dlg.verify_check.setChecked(True)
            dlg._ok()

        with mock.patch.object(vboxfront_app.feature_dialogs.VerifyDialog, "exec", finish_verify):
            self.run_dialog(w.flatten_selected, prepare)
            self.assertTrue(self.settled())
            self.assertTrue(wait_until(lambda: getattr(finish_verify, "last", None) is not None
                                       and finish_verify.last.sources[1].medium == target))
        dlg = finish_verify.last
        finish_verify.last = None
        self.assertTrue(dlg.identical, dlg.verdict.text())
        self.assertTrue(self.settled())
        flat = next(m for m in self.read_state()["media"] if m["location"] == target)
        self.assertEqual(flat["parent"], "")
        with open(target, "rb") as handle:
            handle.seek(2 * self.MB)
            self.assertTrue(handle.read(9) == b"base data")
            handle.seek(5 * self.MB)
            self.assertTrue(handle.read(10) == b"child data")
        self.assertTrue(os.path.isfile(child["location"]))
        self.assertTrue(any(c.startswith("clonemedium disk " + child["uuid"]) for c in self.calls()))

    def test_flatten_refuses_a_base_image_and_a_broken_chain(self):
        base, child = self.seed_chain()
        w = self.open_window()
        self.select("base.vdi")
        with mock.patch.object(QMessageBox, "information") as info:
            w.flatten_selected()
        info.assert_called_once()
        os.unlink(base["location"])
        w.refresh_media()
        self.assertTrue(self.settled())
        self.select("child.vdi")
        with mock.patch.object(QMessageBox, "warning") as warn, \
                mock.patch.object(QDialog, "exec") as opened:
            w.flatten_selected()
        warn.assert_called_once()
        opened.assert_not_called()

    def test_compare_contents_tells_a_changed_copy_apart(self):
        a = self.seed_disk("a.vdi", capacity_mb=4)
        b = self.seed_disk("b.vdi", capacity_mb=4)
        w = self.open_window()
        self.select("a.vdi")
        label_b = f"b.vdi  ({b['uuid']})"
        with mock.patch.object(QInputDialog, "getItem", return_value=(label_b, True)), \
                mock.patch.object(vboxfront_app.feature_dialogs.VerifyDialog, "exec", finish_verify):
            w.verify_selected()
            self.assertTrue(finish_verify.last.identical, finish_verify.last.verdict.text())
            write_at(b["location"], 3 * self.MB, b"drift")
            w.verify_selected()
            self.assertFalse(finish_verify.last.identical)
            self.assertIn("differ", finish_verify.last.verdict.text())
        finish_verify.last = None
        self.assertTrue(os.path.isfile(a["location"]))

    def test_compare_against_a_raw_export_file(self):
        disk = self.seed_disk("r.vdi", capacity_mb=4)
        write_at(disk["location"], self.MB, b"payload")
        raw = os.path.join(self.images, "r.img")
        with open(raw, "wb") as handle:
            handle.truncate(4 * self.MB)
        write_at(raw, self.MB, b"payload")
        w = self.open_window()
        self.select("r.vdi")
        with mock.patch.object(QInputDialog, "getItem",
                               return_value=(vboxfront_app.workflows.FLAT_FILE_CHOICE, True)), \
                mock.patch.object(QFileDialog, "getOpenFileName", return_value=(raw, "")), \
                mock.patch.object(vboxfront_app.feature_dialogs.VerifyDialog, "exec", finish_verify):
            w.verify_selected()
        self.assertTrue(finish_verify.last.identical, finish_verify.last.verdict.text())
        finish_verify.last = None


class GoldenImageTest(E2ECase):
    def test_each_vm_gets_its_own_child_of_a_multiattach_base(self):
        state = self.read_state()
        state["vms"].append(self.vm("beta", SECOND_VM_UUID))
        self.write_state(**state)
        base = self.seed_disk("gold.vdi")
        w = self.open_window()
        self.select("gold.vdi")

        def prepare(dlg):
            for i in range(dlg.tree.topLevelItemCount()):
                dlg.tree.topLevelItem(i).setCheckState(0, Qt.CheckState.Checked)
            dlg._ok()

        self.run_dialog(w.golden_image_selected, prepare)
        self.assertTrue(self.settled())
        media = self.read_state()["media"]
        gold = next(m for m in media if m["uuid"] == base["uuid"])
        self.assertEqual(gold["type"], "multiattach")
        children = [m for m in media if m.get("parent") == base["uuid"]]
        self.assertEqual(len(children), 2)
        attached = {a["uuid"] for v in self.read_state()["vms"] for a in v["attachments"]}
        self.assertEqual(attached, {c["uuid"] for c in children})

    def test_a_running_vm_cannot_be_ticked(self):
        state = self.read_state()
        state["running"] = [VM_UUID]
        self.write_state(**state)
        self.seed_disk("gold2.vdi")
        w = self.open_window()
        self.select("gold2.vdi")
        seen = {}

        def prepare(dlg):
            item = dlg.tree.topLevelItem(0)
            seen["enabled"] = bool(item.flags() & Qt.ItemFlag.ItemIsEnabled)
            seen["note"] = item.text(2)

        self.run_dialog(w.golden_image_selected, prepare, accept=False)
        self.assertFalse(seen["enabled"])
        self.assertIn("running", seen["note"])


class BrowseTest(E2ECase):
    def test_mount_shows_the_command_and_unmount_cleans_up(self):
        self.seed_disk("look.vdi")
        tool = os.path.join(self.dir, "vboximg-mount")
        with open(tool, "w", encoding="utf-8") as handle:
            # Like the real tool: daemonises, so the launcher exits 0 at once.
            handle.write("#!/bin/sh\nexit 0\n")
        os.chmod(tool, 0o755)
        w = self.open_window()
        self.select("look.vdi")
        mounted = set()
        with mock.patch.object(vboxfront_app.mounts, "vboximg_mount_path", return_value=tool), \
                mock.patch.object(vboxfront_app.mounts.ImageMounts, "is_mounted",
                                  staticmethod(lambda p: p in mounted)), \
                mock.patch.object(vboxfront_app.mounts, "unmount_command",
                                  return_value=["true"]), \
                mock.patch.object(QDesktopServices, "openUrl") as opened:
            mountpoint = w.image_mounts.mount("look.vdi", "uuid-x")
            mounted.add(mountpoint)
            self.assertTrue(wait_until(lambda: opened.called, 5))
            self.assertTrue(w.act_unmount.isEnabled())
            self.assertIn("--image uuid-x -g", w.runner.output.toPlainText())
            self.assertEqual(w.unmount_browsed(), [])
        self.assertFalse(os.path.exists(mountpoint))
        self.assertFalse(w.act_unmount.isEnabled())

    def test_a_mount_that_never_appears_is_reported(self):
        self.seed_disk("nope.vdi")
        tool = os.path.join(self.dir, "vboximg-mount")
        with open(tool, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\n"
                         "echo 'vboximg-mount: error: Error parsing volumes on disk' >&2\n"
                         "exit 1\n")
        os.chmod(tool, 0o755)
        w = self.open_window()
        with mock.patch.object(vboxfront_app.mounts, "vboximg_mount_path", return_value=tool), \
                mock.patch.object(QMessageBox, "warning") as warn:
            mountpoint = w.image_mounts.mount("nope.vdi", "x")
            self.assertTrue(wait_until(lambda: warn.called, 5))
        self.assertIn("Error parsing volumes on disk", warn.call_args[0][2])
        self.assertIn("never been partitioned", warn.call_args[0][2])
        self.assertFalse(os.path.exists(mountpoint))


class CliTest(E2ECase):
    """The headless subcommands, against the same fake and library."""

    def cli(self, *argv):
        import io
        from vboxfront_app import cli
        out = io.StringIO()
        code = cli.main(list(argv), out=out)
        return code, out.getvalue()

    def test_list_includes_library_entries_as_json(self):
        self.seed_disk("one.vdi")
        code, out = self.cli("list", "--kind", "disk")
        self.assertEqual(code, 0)
        self.assertEqual([row["name"] for row in json.loads(out)], ["one.vdi"])
        code, out = self.cli("list", "--csv")
        self.assertTrue(out.startswith("name,"))

    def test_health_exit_code_reflects_errors(self):
        self.seed_disk("fine.vdi")
        self.assertEqual(self.cli("health")[0], 0)
        self.seed_disk("broken.vdi", state="inaccessible",
                       access_error="Could not open the medium")
        code, out = self.cli("health")
        self.assertEqual(code, 1)
        self.assertIn("broken.vdi", out)

    def test_space_json(self):
        self.seed_disk("s.vdi")
        code, out = self.cli("space", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)[0]["title"], "Totals")

    def test_compact_all_plans_by_default_and_runs_on_request(self):
        disk = self.seed_disk("c.vdi", capacity_mb=64)
        with open(disk["location"], "r+b") as handle:
            handle.write(b"\1" * (8 * 1024 * 1024))
        code, out = self.cli("compact-all")
        self.assertEqual(code, 0)
        self.assertIn(f"modifymedium disk {disk['uuid']} --compact", out)
        self.assertFalse(any("--compact" in c for c in self.calls()))
        code, out = self.cli("compact-all", "--run")
        self.assertEqual(code, 0, out)
        self.assertTrue(any("--compact" in c for c in self.calls()))
        self.assertEqual(load_history()[-1]["exit"], 0)

    def test_verify_exit_codes(self):
        a = self.seed_disk("va.vdi", capacity_mb=2)
        b = self.seed_disk("vb.vdi", capacity_mb=2)
        code, out = self.cli("verify", a["uuid"], b["location"])
        self.assertEqual(code, 0, out)
        self.assertIn("Identical", out)
        with open(b["location"], "r+b") as handle:
            handle.seek(1024 * 1024)
            handle.write(b"x")
        self.assertEqual(self.cli("verify", a["uuid"], b["uuid"])[0], 1)
        self.assertEqual(self.cli("verify", a["uuid"], "/nowhere.vdi")[0], 3)


class OrphanCollisionTest(E2ECase):
    def test_a_copied_image_is_named_as_a_uuid_collision(self):
        original = self.seed_disk("original.vdi", capacity_mb=4)
        copy = os.path.join(self.images, "copy.vdi")
        shutil.copyfile(original["location"], copy)
        w = self.open_window()

        seen = {}

        def prepare(dlg):
            dlg.folders.clear()
            dlg.folders.addItem(self.images)
            dlg._scan()
            self.assertEqual(dlg.results.count(), 1)
            dlg._explain()
            self.assertTrue(wait_until(lambda: dlg.explain_btn.isEnabled(), 20))
            item = dlg.results.item(0)
            seen["text"] = item.text()
            seen["checked"] = item.checkState() == Qt.CheckState.Checked
            dlg.reject()

        self.run_dialog(w.open_orphan_scan, prepare, accept=False)
        self.assertTrue(self.settled())

        self.assertIn("already", seen["text"])
        self.assertIn(original["uuid"], seen["text"])
        self.assertFalse(seen["checked"],
                         "adopting it would only fail on every refresh")


class PlanModeTest(E2ECase):
    def tearDown(self):
        vboxfront.set_plan_mode(False)
        super().tearDown()

    def test_a_batch_shows_its_commands_and_runs_none_of_them(self):
        for name in ("a.vdi", "b.vdi"):
            self.seed_disk(name)
        w = self.open_window()
        vboxfront.set_plan_mode(True)
        self.select_many(["a.vdi", "b.vdi"])
        before = len(self.calls())

        seen = {}

        def prepare(dlg):
            seen["script"] = vboxfront.plan_script(dlg._commands)
            dlg.reject()

        with mock.patch.object(QDialog, "exec",
                               lambda dlg: (prepare(dlg), 0)[1]), \
             mock.patch.object(QMessageBox, "question", return_value=YES):
            w.compact_selected()
        self.assertTrue(self.settled())

        self.assertEqual(seen["script"].count("--compact"), 2)
        self.assertEqual(
            len([c for c in self.calls() if "--compact" in c]), 0,
            "plan mode ran a command",
        )
        self.assertEqual(len(self.calls()), before)


class SinglePlanModeTest(E2ECase):
    """Plan mode also stops single commands that change something."""

    def tearDown(self):
        vboxfront.set_plan_mode(False)
        super().tearDown()

    def plan(self, action, answer):
        seen = {}

        def plan_exec(dlg):
            seen["script"] = vboxfront.plan_script(dlg._commands)
            return answer

        with mock.patch.object(vboxfront.PlanDialog, "exec", plan_exec):
            action()
            self.assertTrue(self.settled())
        return seen.get("script", "")

    def test_resize_is_shown_then_run_only_on_request(self):
        medium = self.seed_disk("grow.vdi", capacity_mb=64)
        w = self.open_window()
        vboxfront.set_plan_mode(True)
        self.select("grow.vdi")

        def resize():
            # The size the dialog returns is pinned by the patch below.
            self.run_dialog(w.resize_selected, lambda dlg: None)

        dialog_cls = vboxfront_app.disk_dialogs.ResizeDialog
        with mock.patch.object(dialog_cls, "args",
                               lambda self_, uuid: ["modifymedium", "disk", uuid,
                                                    "--resize", "128"]):
            script = self.plan(resize, 0)
            self.assertIn("--resize 128", script)
            self.assertEqual(self.read_state()["media"][0]["capacity_mb"], 64)
            self.assertFalse(any("--resize" in c for c in self.calls()))
            self.plan(resize, vboxfront.PlanDialog.RUN)
        self.assertEqual(self.read_state()["media"][0]["capacity_mb"], 128)
        self.assertEqual(medium["uuid"], self.read_state()["media"][0]["uuid"])

    def test_a_declined_move_leaves_file_library_and_followup_alone(self):
        medium = self.seed_disk("stay.vdi")
        add_library_path("disk", medium["location"])
        w = self.open_window()
        vboxfront.set_plan_mode(True)
        self.select("stay.vdi")
        target = os.path.join(self.dir, "moved.vdi")
        with mock.patch.object(QFileDialog, "getSaveFileName", return_value=(target, "")):
            script = self.plan(w.move_selected, 0)
        self.assertIn("--move", script)
        self.assertTrue(os.path.exists(medium["location"]))
        self.assertIsNone(w.operations.current)
        # The next command that does run must not apply the declined move.
        vboxfront.set_plan_mode(False)
        w.show_info_selected()
        self.assertTrue(self.settled())
        self.assertIn(medium["location"], load_library("disk"))
        self.assertNotIn(target, load_library("disk"))

    def test_detach_waits_for_the_plan_and_info_does_not(self):
        medium = self.seed_disk("held.vdi")
        state = self.read_state()
        state["vms"][0]["attachments"].append({"controller": "SATA", "port": 0, "device": 0,
                                               "uuid": medium["uuid"],
                                               "location": medium["location"]})
        self.write_state(**state)
        w = self.open_window()
        vboxfront.set_plan_mode(True)
        self.select("held.vdi")
        with mock.patch.object(QMessageBox, "question", return_value=YES):
            script = self.plan(w.detach_selected, 0)
        self.assertIn("--medium none", script)
        self.assertEqual(len(self.read_state()["vms"][0]["attachments"]), 1)
        with mock.patch.object(QMessageBox, "question", return_value=YES):
            self.plan(w.detach_selected, vboxfront.PlanDialog.RUN)
        self.assertEqual(self.read_state()["vms"][0]["attachments"], [])
        with mock.patch.object(vboxfront.PlanDialog, "exec") as plan:
            w.show_info_selected()
            self.assertTrue(self.settled())
        plan.assert_not_called()


class ReviewSafetyTest(E2ECase):
    def tearDown(self):
        vboxfront.set_plan_mode(False)
        super().tearDown()

    def test_batch_overwrites_work_when_run_from_plan(self):
        self.seed_disk("a.vdi", capacity_mb=2)
        self.seed_disk("b.vdi", capacity_mb=2)
        out = os.path.join(self.dir, "out")
        os.makedirs(out)
        for name in ("a-converted.vdi", "b-converted.vdi"):
            with open(os.path.join(out, name), "wb") as handle:
                handle.write(b"old output")
        w = self.open_window()
        self.select_many(["a.vdi", "b.vdi"])
        vboxfront.set_plan_mode(True)

        def prepare(dlg):
            dlg.dir_edit.setText(out)
            dlg.fmt.setCurrentText("VDI")
            with mock.patch.object(QMessageBox, "question", return_value=YES):
                dlg._ok()

        # Only replace the batch dialog's exec; the plan uses its own Run result.
        with mock.patch.object(vboxfront.PlanDialog, "exec", return_value=vboxfront.PlanDialog.RUN):
            self.run_dialog(w.convert_selected, prepare)
        self.assertTrue(self.settled())
        self.assertEqual(len([c for c in self.calls() if c.startswith("clonemedium ")]), 2)
        for name in ("a-converted.vdi", "b-converted.vdi"):
            self.assertEqual(os.path.getsize(os.path.join(out, name)), 2 << 20)

    def test_first_clone_failure_preserves_later_overwrite_target(self):
        self.seed_disk("a.vdi", capacity_mb=2)
        self.seed_disk("b.vdi", capacity_mb=2)
        out = os.path.join(self.dir, "out")
        os.makedirs(out)
        later = os.path.join(out, "b-converted.vdi")
        with open(later, "wb") as handle:
            handle.write(b"keep this output")
        w = self.open_window()
        self.select_many(["a.vdi", "b.vdi"])

        def prepare(dlg):
            dlg.dir_edit.setText(out)
            dlg.fmt.setCurrentText("VDI")
            with mock.patch.object(QMessageBox, "question", return_value=YES):
                dlg._ok()
            # Simulate the first source disappearing after the listing.
            state = self.read_state()
            state['media'] = [m for m in state['media'] if m['location'].endswith('b.vdi')]
            self.write_state(**state)

        self.run_dialog(w.convert_selected, prepare)
        self.assertTrue(self.settled())
        self.assertEqual(len([c for c in self.calls() if c.startswith("clonemedium ")]), 1)
        with open(later, "rb") as handle:
            self.assertEqual(handle.read(), b"keep this output")


class ModularFeaturesTest(E2ECase):
    def test_overwrite_failure_restores_previous_output(self):
        source = self.seed_disk("source.vdi", capacity_mb=2)
        target = os.path.join(self.dir, "previous.vdi")
        with open(target, "wb") as handle:
            handle.write(b"original output")
        w = self.open_window()
        self.select("source.vdi")

        def prepare(dlg):
            dlg.path_edit.setText(target)
            with mock.patch.object(QMessageBox, "question", return_value=YES):
                dlg._ok()
            state = self.read_state()
            state['media'] = []
            self.write_state(**state)

        self.run_dialog(w.convert_selected, prepare)
        self.assertTrue(self.settled())
        with open(target, "rb") as handle:
            self.assertEqual(handle.read(), b"original output")
        failed = w.operation_journal.unresolved()
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].state, 'failed')
        self.assertFalse(os.path.exists(failed[0].backup))

    def test_successful_overwrite_removes_its_temporary_backup(self):
        self.seed_disk("source.vdi", capacity_mb=2)
        target = os.path.join(self.dir, "previous.vdi")
        with open(target, "wb") as handle:
            handle.write(b"original output")
        w = self.open_window()
        self.select("source.vdi")

        def prepare(dlg):
            dlg.path_edit.setText(target)
            with mock.patch.object(QMessageBox, "question", return_value=YES):
                dlg._ok()

        self.run_dialog(w.convert_selected, prepare)
        self.assertTrue(self.settled())
        self.assertEqual(os.path.getsize(target), 2 << 20)
        self.assertFalse(w.operation_journal.unresolved())
        self.assertFalse(any('.vboxfront-backup-' in f for f in os.listdir(self.dir)))

    def test_delete_undo_survives_window_restart(self):
        original = self.seed_disk("undo.vdi", capacity_mb=2)
        w = self.open_window()
        self.select("undo.vdi")
        self.delete_the_file(w)
        self.assertTrue(self.settled())
        self.assertFalse(os.path.exists(original['location']))
        w.close()
        w.deleteLater()
        QApplication.processEvents()
        self.window = None
        restarted = self.open_window()
        self.assertTrue(restarted.act_undo_delete.isEnabled())
        restarted.undo_delete()
        self.assertTrue(self.settled())
        self.assertTrue(os.path.exists(original['location']))
        self.assertIn('undo.vdi', self.rows())

    def test_failed_batch_can_retry_its_failed_command(self):
        source = self.seed_disk("source.vdi", capacity_mb=2)
        w = self.open_window()
        target = os.path.join(self.dir, 'retried.vdi')
        args = vboxfront.clone_args('disk', 'missing-source', target)
        w._run_queue([(args, None, None)], 'clone')
        self.assertTrue(self.settled())
        report = w.operations.report
        self.assertEqual(report.items[0].state, 'failed')
        # The original UUID becomes available again before the guarded retry.
        state = self.read_state()
        state['media'][0]['uuid'] = 'missing-source'
        self.write_state(**state)
        from vboxfront_app.features import BatchResultsDialog as ActualDialog
        def retry(dlg):
            dlg.tree.topLevelItem(0).setSelected(True)
            with mock.patch.object(QInputDialog, 'getText', return_value=('RUN', True)):
                dlg.retry_failed()
            return 1
        with mock.patch.object(ActualDialog, 'exec', retry):
            w.open_batch_results()
        self.assertTrue(self.settled())
        self.assertTrue(os.path.exists(target))
        self.assertEqual(w.operations.report.items[0].state, 'succeeded')

    def test_vm_storage_view_attaches_and_detaches_a_slot(self):
        medium = self.seed_disk("source.vdi", capacity_mb=2)
        w = self.open_window()
        from vboxfront_app.library_views import StorageSlot
        slot = StorageSlot(VM_UUID, 'alpha', 'SATA', 1, 0, '')
        w._apply_storage_request(('attach', slot, 'disk', medium['uuid']))
        self.assertTrue(self.settled())
        state = self.read_state()
        attachments = state['vms'][0]['attachments']
        self.assertEqual(len(attachments), 1)
        # The display uses the path returned by showvminfo as its occupant.
        occupied = StorageSlot(VM_UUID, 'alpha', 'SATA', 1, 0, medium['location'])
        w._apply_storage_request(('detach', occupied, '', ''))
        self.assertTrue(self.settled())
        self.assertEqual(self.read_state()['vms'][0]['attachments'], [])

    def test_saved_filter_survives_window_restart(self):
        self.seed_disk('keep.vdi', capacity_mb=2)
        w = self.open_window()
        w._filter_store.save('VDIs only', 'fmt:vdi')
        w.close()
        w.deleteLater()
        QApplication.processEvents()
        self.window = None
        restarted = self.open_window()
        index = restarted.saved_filters.findText('VDIs only')
        self.assertGreater(index, 0)
        restarted.apply_saved_filter(index)
        self.assertEqual(restarted.filter_edit.text(), 'fmt:vdi')

    def test_registry_snapshot_comparison_detects_a_move(self):
        medium = self.seed_disk('before.vdi', capacity_mb=2)
        w = self.open_window()
        from vboxfront_app.persistence import write_registry_snapshot
        from vboxfront_app.snapshots import load_snapshot, compare_registry, current_rows
        path = write_registry_snapshot(w.media, 'comparison test')
        state = self.read_state()
        renamed = os.path.join(self.images, 'after.vdi')
        os.rename(medium['location'], renamed)
        state['media'][0]['location'] = renamed
        self.write_state(**state)
        w.refresh_media()
        self.assertTrue(self.settled())
        changes = compare_registry(load_snapshot(path), current_rows(w.media))
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0].change, 'moved')
        self.assertEqual(changes[0].uuid, medium['uuid'])


class ToolsTest(E2ECase):
    """Settings transfer, per-medium history, TRIM fix, chain repair, bundles."""

    def attach(self, medium: dict, port: int = 0, vm: str = VM_UUID, **flags):
        state = self.read_state()
        target = next(v for v in state["vms"] if v["uuid"] == vm)
        target["attachments"].append({"controller": "SATA", "port": port, "device": 0,
                                      "uuid": medium["uuid"],
                                      "location": medium["location"], **flags})
        self.write_state(**state)

    def seed_chain(self, base_name="base.vdi", kid_name="kid.vdi", register=True):
        base = self.seed_disk(base_name)
        kid = self.seed_disk(kid_name, parent=base["uuid"])
        fake_vboxmanage.stamp_uuid(kid["location"], kid["uuid"], base["uuid"])
        if not register:
            state = self.read_state()
            state["media"] = [m for m in state["media"]
                              if m["uuid"] not in (base["uuid"], kid["uuid"])]
            self.write_state(**state)
        return base, kid

    def slot(self, vm: str = VM_UUID, port: int = 0) -> dict:
        target = next(v for v in self.read_state()["vms"] if v["uuid"] == vm)
        return next(a for a in target["attachments"] if a["port"] == port)

    def test_enable_trim_reattaches_in_place_and_skips_running_vms(self):
        disk = self.seed_disk("slow.vdi")
        other = self.seed_disk("busy.vdi")
        self.attach(disk, hotpluggable="on")
        state = self.read_state()
        state["vms"].append(self.vm("beta", SECOND_VM_UUID))
        state["running"] = [SECOND_VM_UUID]
        self.write_state(**state)
        self.attach(other, vm=SECOND_VM_UUID)
        w = self.open_window()
        seen = {}

        def prepare(dlg):
            seen["items"] = [dlg.list.item(i).text() for i in range(dlg.list.count())]

        self.run_dialog(w.fix_discard_flags, prepare)
        self.assertTrue(self.settled())
        self.assertTrue(any("slow.vdi in alpha" in t for t in seen["items"]))
        self.assertTrue(any("Skipped: busy.vdi in beta" in t for t in seen["items"]))
        slot = self.slot()
        self.assertEqual((slot["discard"], slot["nonrotational"], slot["hotpluggable"]),
                         ("on", "on", "on"))
        self.assertEqual(slot["uuid"], disk["uuid"], "the same medium stays attached")
        self.assertNotIn("discard", self.slot(SECOND_VM_UUID))

    def test_health_offers_enable_trim_after_the_scan(self):
        disk = self.seed_disk("scan.vdi")
        self.attach(disk)
        w = self.open_window()
        state = {}

        def prepare(dlg):
            state.setdefault("dialogs", []).append(type(dlg).__name__)
            if type(dlg).__name__ == "HealthDialog":
                if not dlg.fix_trim_btn.isEnabled():
                    dlg._start_discard_scan()
                else:
                    dlg._start_discard_fix()

        with mock.patch.object(QDialog, "exec", lambda dlg: (prepare(dlg), 1)[1]):
            w.open_health()
            self.assertTrue(self.settled())
            self.assertTrue(wait_until(lambda: len(state.get("dialogs", [])) >= 3, 10))
            self.assertTrue(self.settled())
        self.assertEqual(state["dialogs"][:3],
                         ["HealthDialog", "HealthDialog", "DiscardFixDialog"])
        self.assertEqual(self.slot()["discard"], "on")

    def test_chain_repair_repoints_a_moved_parent(self):
        base, kid = self.seed_chain()
        w = self.open_window()
        moved = os.path.join(self.images, "archive", "base.vdi")
        os.makedirs(os.path.dirname(moved))
        os.replace(base["location"], moved)
        self.select("kid.vdi")

        def prepare(dlg):
            self.assertTrue(wait_until(lambda: not dlg.busy()))
            dlg._repair()

        self.run_dialog(w.repair_chain_selected, prepare)
        self.assertTrue(self.settled())
        located = {m["uuid"]: m["location"] for m in self.read_state()["media"]}
        self.assertEqual(located[base["uuid"]], moved)
        self.assertEqual(located[kid["uuid"]], kid["location"])

    def test_chain_repair_registers_an_unknown_chain_parent_first(self):
        base, kid = self.seed_chain(register=False)
        w = self.open_window()
        self.assertNotIn("kid.vdi", self.rows())

        def prepare(dlg):
            self.assertTrue(wait_until(lambda: not dlg.busy()))
            self.assertEqual([link.uuid for link in dlg.links], [base["uuid"], kid["uuid"]])
            dlg._repair()

        with mock.patch.object(QFileDialog, "getOpenFileName",
                               return_value=(kid["location"], "")):
            self.run_dialog(w.repair_chain_from_file, prepare)
        self.assertTrue(self.settled())
        self.assertEqual(load_library("disk"), [base["location"], kid["location"]])
        media = {m["uuid"]: m for m in self.read_state()["media"]}
        self.assertEqual(media[kid["uuid"]]["parent"], base["uuid"],
                         "the registered child keeps the UUID and parent in its header")
        self.assertIn("kid.vdi", self.rows())

    def test_library_refresh_opens_a_parent_before_its_child(self):
        base, kid = self.seed_chain(register=False)
        save_library("disk", [kid["location"], base["location"]])
        self.open_window()
        self.assertIn("kid.vdi", self.rows())
        self.assertIn("base.vdi", self.rows())
        opens = [c for c in self.calls() if c.startswith("showmediuminfo")]
        self.assertLess(opens.index(next(c for c in opens if "base.vdi" in c)),
                        opens.index(next(c for c in opens if "kid.vdi" in c)))

    def test_backup_then_restore_brings_back_the_same_chain(self):
        base, kid = self.seed_chain()
        with open(base["location"], "r+b") as handle:
            handle.seek(4096)
            handle.write(b"precious")
        w = self.open_window()
        self.select("kid.vdi")
        out = os.path.join(self.dir, "backups")
        os.makedirs(out)
        made = {}

        def backup(dlg):
            dlg.dest.setText(out)
            dlg.name.setText("kid-backup")
            dlg._start()
            self.assertTrue(wait_until(lambda: not dlg.busy(), 20))
            made["path"] = dlg.bundle_path

        self.run_dialog(w.backup_selected, backup)
        self.assertTrue(self.settled())
        self.assertTrue(made["path"].endswith("kid-backup.vboxbundle"))

        # Disaster: both files and both registrations gone.
        state = self.read_state()
        state["media"] = []
        self.write_state(**state)
        os.remove(base["location"])
        os.remove(kid["location"])
        w.refresh_media()
        self.assertTrue(self.settled())
        self.assertEqual(self.rows(), {})

        into = os.path.join(self.dir, "restored")

        def restore(dlg):
            dlg.into.setText(into)
            dlg._start()
            self.assertTrue(wait_until(lambda: not dlg.busy(), 20))

        with mock.patch.object(QFileDialog, "getExistingDirectory",
                               return_value=made["path"]):
            self.run_dialog(w.restore_bundle, restore)
        self.assertTrue(self.settled())
        media = {m["uuid"]: m for m in self.read_state()["media"]}
        self.assertEqual(media[base["uuid"]]["location"], os.path.join(into, "base.vdi"))
        self.assertEqual(media[kid["uuid"]]["parent"], base["uuid"])
        with open(os.path.join(into, "base.vdi"), "rb") as handle:
            handle.seek(4096)
            self.assertEqual(handle.read(8), b"precious")

    def test_backup_warns_about_a_running_vm(self):
        disk = self.seed_disk("live.vdi")
        self.attach(disk)
        state = self.read_state()
        state["running"] = [VM_UUID]
        self.write_state(**state)
        w = self.open_window()
        self.select("live.vdi")
        seen = {}

        def prepare(dlg):
            seen["running"] = dlg._running

        self.run_dialog(w.backup_selected, prepare, accept=False)
        self.assertEqual(seen["running"], ["live.vdi (alpha)"])

    def test_medium_history_shows_only_that_medium(self):
        self.seed_disk("one.vdi")
        self.seed_disk("two.vdi")
        w = self.open_window()
        self.select("one.vdi")
        w.compact_selected()
        self.assertTrue(self.settled())
        self.select("two.vdi")
        w.compact_selected()
        self.assertTrue(self.settled())
        self.select("one.vdi")
        seen = {}

        def prepare(dlg):
            seen["lines"] = [dlg.list.item(i).text() for i in range(dlg.list.count())]

        self.run_dialog(w.open_medium_history, prepare, accept=False)
        one = self.rows()["one.vdi"].data(COL_NAME, Qt.ItemDataRole.UserRole)
        self.assertEqual(len(seen["lines"]), 1)
        self.assertIn(one, seen["lines"][0])
        w.act_details.setChecked(True)
        details = w.panes["disk"].details
        labels = [details.topLevelItem(i).text(0) for i in range(details.topLevelItemCount())]
        self.assertIn("History", labels)

    def test_settings_export_and_import_through_the_window(self):
        self.seed_disk("lib.vdi")
        add_library_path("disk", os.path.join(self.images, "lib.vdi"))
        w = self.open_window()
        target = os.path.join(self.dir, "settings.json")
        with mock.patch.object(QFileDialog, "getSaveFileName", return_value=(target, "")):
            self.run_dialog(w.export_settings, lambda dlg: None)
        with open(target, encoding="utf-8") as handle:
            data = json.load(handle)
        self.assertIn(os.path.join(self.images, "lib.vdi"), data["library"]["disk"])

        save_library("disk", [])
        with mock.patch.object(QFileDialog, "getOpenFileName", return_value=(target, "")), \
                mock.patch.object(QMessageBox, "information"):
            self.run_dialog(w.import_settings, lambda dlg: None)
        self.assertTrue(self.settled())
        self.assertEqual(load_library("disk"), [os.path.join(self.images, "lib.vdi")])


class ToolsCliTest(E2ECase):
    """The new headless subcommands against the fake."""

    cli = CliTest.cli

    def test_locate_and_health_fix_moved(self):
        medium = self.seed_disk("gone.vdi")
        moved = os.path.join(self.dir, "away", "renamed.vdi")
        os.makedirs(os.path.dirname(moved))
        os.replace(medium["location"], moved)
        code, out = self.cli("locate", medium["uuid"], "--in", self.dir)
        self.assertEqual((code, out.split("\t")[1].strip()), (0, moved))
        code, out = self.cli("health", "--fix-moved", "--in", self.dir)
        self.assertEqual(code, 0)
        self.assertIn("--setlocation", out)
        self.assertEqual(self.read_state()["media"][0]["location"], medium["location"],
                         "a plan changes nothing")
        code, _out = self.cli("health", "--fix-moved", "--in", self.dir, "--run")
        self.assertEqual(code, 0)
        self.assertEqual(self.read_state()["media"][0]["location"], moved)
        self.assertEqual(self.cli("locate", "00000000-1111-2222-3333-444444444444",
                                  "--in", self.dir)[0], 1)

    def test_chain_fix_run(self):
        base = self.seed_disk("cbase.vdi")
        kid = self.seed_disk("ckid.vdi", parent=base["uuid"])
        fake_vboxmanage.stamp_uuid(kid["location"], kid["uuid"], base["uuid"])
        moved = os.path.join(self.dir, "elsewhere", "cbase.vdi")
        os.makedirs(os.path.dirname(moved))
        os.replace(base["location"], moved)
        code, out = self.cli("chain", kid["uuid"], "--in", self.dir)
        self.assertEqual(code, 0)
        self.assertIn("re-point", out)
        self.assertEqual(self.cli("chain", kid["uuid"], "--in", self.dir, "--fix",
                                  "--run")[0], 0)
        media = {m["uuid"]: m for m in self.read_state()["media"]}
        self.assertEqual(media[base["uuid"]]["location"], moved)

    def test_fix_discard_plans_then_runs(self):
        disk = self.seed_disk("t.vdi")
        state = self.read_state()
        state["vms"][0]["attachments"].append({"controller": "SATA", "port": 1,
                                               "device": 0, "uuid": disk["uuid"],
                                               "location": disk["location"]})
        self.write_state(**state)
        code, out = self.cli("fix-discard")
        self.assertIn("--discard on --nonrotational on", out)
        self.assertNotIn("discard", self.read_state()["vms"][0]["attachments"][0])
        self.assertEqual(self.cli("fix-discard", "--no-ssd", "--run")[0], 0)
        slot = self.read_state()["vms"][0]["attachments"][0]
        self.assertEqual(slot["discard"], "on")
        self.assertNotIn("nonrotational", slot)

    def test_backup_verify_restore(self):
        disk = self.seed_disk("bk.vdi")
        out_dir = os.path.join(self.dir, "bundles")
        os.makedirs(out_dir)
        code, out = self.cli("backup", disk["uuid"], "--to", out_dir, "--name", "bk")
        self.assertEqual(code, 0, out)
        bundle = out.strip()
        self.assertEqual(self.cli("verify-bundle", bundle), (0, "intact\n"))
        code, out = self.cli("restore", bundle, "--into", os.path.join(self.dir, "r"))
        self.assertIn("skipped, already registered", out)
        state = self.read_state()
        state["media"] = []
        self.write_state(**state)
        os.remove(disk["location"])
        code, out = self.cli("restore", bundle, "--into", os.path.join(self.dir, "r"))
        self.assertEqual(code, 0, out)
        restored = os.path.join(self.dir, "r", "bk.vdi")
        self.assertIn(restored, load_library("disk"))
        self.assertEqual(self.read_state()["media"][0]["uuid"], disk["uuid"])

    def test_settings_and_history_round_trip(self):
        target = os.path.join(self.dir, "s.json")
        add_library_path("disk", "/somewhere/x.vdi")
        self.assertEqual(self.cli("settings", "export", target)[0], 0)
        save_library("disk", [])
        code, out = self.cli("settings", "import", target, "--only", "library")
        self.assertEqual(code, 0)
        self.assertIn("Imported: library", out)
        self.assertEqual(load_library("disk"), ["/somewhere/x.vdi"])
        save_library("disk", [])
        disk = self.seed_disk("h.vdi")
        self.cli("compact-all", "--run")
        code, out = self.cli("history", disk["uuid"])
        self.assertEqual(code, 0)
        self.assertIn("--compact", out)



class ContractIsolationTest(unittest.TestCase):
    """The whole contract suite, opted in, against a logging VBoxManage.

    The contract suite talks to the real VirtualBox, so its isolation is the
    one thing that must hold even when everything else goes wrong. Here it
    runs end to end in a child process whose HOME holds a stand-in for the
    user's own registry and whose VBOX_USER_HOME points straight at it — the
    worst case. The stand-in VBoxManage logs the VBOX_USER_HOME of every call
    and fails everything but --version, so most contract tests fail; that is
    expected and not what is checked. What is checked: every call ran inside
    the run's own temporary folder, the folder is gone afterwards, and the
    user's registry was never touched. Without opt-in, nothing runs at all.
    """

    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="vboxfront-isolation-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.home = os.path.join(self.base, "home")
        self.tmp = os.path.join(self.base, "tmp")
        self.registry = os.path.join(self.home, ".config", "VirtualBox")
        os.makedirs(self.registry)
        os.makedirs(self.tmp)
        self.sentinel = os.path.join(self.registry, "VirtualBox.xml")
        with open(self.sentinel, "w") as handle:
            handle.write("<VirtualBox>the user's own registry</VirtualBox>\n")
        self.log = os.path.join(self.base, "calls.log")
        self.fake = os.path.join(self.base, "VBoxManage")
        with open(self.fake, "w") as handle:
            handle.write(
                "#!/bin/sh\n"
                f'echo "$VBOX_USER_HOME|$*" >> "{self.log}"\n'
                'if [ "$1" = "--version" ]; then echo 7.2.22r1; exit 0; fi\n'
                "exit 1\n")
        os.chmod(self.fake, 0o755)

    def run_contract(self, **extra) -> str:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("VBOXFRONT_CONTRACT", "XDG_")) and k != "VBOX_USER_HOME"}
        env.update(HOME=self.home, TMPDIR=self.tmp, VBOX_USER_HOME=self.registry,
                   VBOXFRONT_CONTRACT_VBM=self.fake, QT_QPA_PLATFORM="offscreen", **extra)
        import subprocess
        done = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "contract", "-t", "."],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=600)
        return done.stderr

    def calls(self) -> list[tuple[str, str]]:
        if not os.path.exists(self.log):
            return []
        with open(self.log) as handle:
            return [tuple(line.split("|", 1)) for line in handle.read().splitlines()]

    def assert_registry_untouched(self):
        self.assertEqual(sorted(os.listdir(self.registry)), ["VirtualBox.xml"])
        with open(self.sentinel) as handle:
            self.assertIn("the user's own registry", handle.read())

    def test_opted_in_every_call_stays_in_the_run_folder(self):
        output = self.run_contract(VBOXFRONT_CONTRACT="1")
        calls = self.calls()
        self.assertGreater(len(calls), 10, f"the suite barely ran:\n{output[-2000:]}")
        real_tmp = os.path.realpath(self.tmp)
        roots = set()
        for home, args in calls:
            self.assertTrue(home, f"VBoxManage {args} ran with VBOX_USER_HOME unset")
            resolved = os.path.realpath(home)
            self.assertNotEqual(resolved, os.path.realpath(self.registry),
                                f"VBoxManage {args} ran against the user's registry")
            relative = os.path.relpath(resolved, real_tmp)
            self.assertFalse(relative.startswith(".."), f"{args} ran in {home}")
            self.assertTrue(relative.startswith("vboxfront-contract-"), f"{args} ran in {home}")
            roots.add(relative.split(os.sep)[0])
        self.assertEqual(len(roots), 1, f"calls spread over several run folders: {roots}")
        # The cleanup step ran (it lists what to unregister) and removed the folder.
        self.assertIn("list hdds", [args for _home, args in calls])
        self.assertEqual(os.listdir(self.tmp), [], "the run folder was left behind")
        self.assert_registry_untouched()

    def test_without_opt_in_nothing_runs(self):
        output = self.run_contract()
        self.assertRegex(output, r"OK \(skipped=\d+\)")
        self.assertEqual(self.calls(), [])
        self.assertEqual(os.listdir(self.tmp), [])
        self.assert_registry_untouched()


if __name__ == "__main__":
    unittest.main(verbosity=2)
