"""Operations, the controller that runs them, persistent batch reports,
the menu registry and the command palette."""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import QApplication, QMenuBar

from vboxfront_app.batches import BATCH_SETTINGS_KEY, BatchReport, BatchStore
from vboxfront_app.feature_dialogs import BatchResultsDialog
from vboxfront_app.menus import MenuRegistry
from vboxfront_app.operations import Operation, OperationController, as_operation
from vboxfront_app.palette import CommandPalette, clean_label, palette_score
from vboxfront_app.persistence import get_settings, load_library, save_library, set_plan_mode
from tests.test_window import FakeVBoxManageTest, wait_until


class FakeRunner(QObject):
    """Just the CommandRunner surface the controller uses; finishes on demand."""

    finished = pyqtSignal(int)
    skip_requested = pyqtSignal()

    def __init__(self, busy=False):
        super().__init__()
        self.before_run = None
        self.started = []
        self.notes = []
        self.queue_shown = []
        self.last_command = ""
        self.busy = busy
        self.running = False

    def is_busy(self):
        return self.busy or self.running

    def run(self, args, stdin_data=None, secret_files=None, stdin_stream=None, stdin_total=0):
        if self.is_busy():
            return False
        if self.before_run:
            try:
                self.before_run(args)
            except (OSError, ValueError):
                self.finished.emit(126)
                return False
        self.started.append(list(args))
        self.last_command = "VBoxManage " + " ".join(args)
        self.running = True
        return True

    def finish(self, code=0):
        self.running = False
        self.finished.emit(code)

    def note(self, text):
        self.notes.append(text)

    def show_queue(self, pending):
        self.queue_shown.append(list(pending))


class ControllerTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        get_settings().remove(BATCH_SETTINGS_KEY)
        get_settings().remove("history")
        set_plan_mode(False)
        self.addCleanup(set_plan_mode, False)
        self.runner = FakeRunner()
        self.controller = OperationController(self.runner)


class OperationTest(unittest.TestCase):
    def test_tuple_entries_become_operations(self):
        follow = lambda: None  # noqa: E731
        op = as_operation((["a", "b"], b"pw", follow))
        self.assertEqual((op.args, op.stdin_data, op.followup), (["a", "b"], b"pw", follow))
        self.assertIs(as_operation(op), op)

    def test_discard_removes_password_files_and_closes_streams(self):
        handle, path = tempfile.mkstemp()
        os.close(handle)
        stream = io.BytesIO(b"image")
        Operation(["x"], secret_files=[path], stdin_stream=stream).discard()
        self.assertFalse(os.path.exists(path))
        self.assertTrue(stream.closed)

    def test_destructive_and_secret_classification(self):
        self.assertTrue(Operation(["modifymedium", "disk", "u", "--resize", "10"]).is_destructive())
        self.assertFalse(Operation(["showmediuminfo", "disk", "u"]).is_destructive())
        self.assertTrue(Operation(["encryptmedium"], stdin_data=b"pw").has_secret())
        self.assertFalse(Operation(["list", "hdds"]).has_secret())


class OperationControllerTest(ControllerTestBase):
    def test_followup_runs_only_for_its_own_command(self):
        ran = []
        self.controller.run_batch([Operation(["one"], followup=lambda: ran.append(1)),
                                   Operation(["two"], followup=lambda: ran.append(2))])
        self.runner.finish(0)
        self.assertEqual(ran, [1])
        self.assertEqual(self.runner.started, [["one"], ["two"]])
        self.runner.finish(0)
        self.assertEqual(ran, [1, 2])

    def test_a_failure_drops_the_queue_and_skips_the_rest(self):
        drained = []
        self.controller.drained.connect(drained.append)
        handle, secret = tempfile.mkstemp()
        os.close(handle)
        self.controller.run_batch([Operation(["one"]), Operation(["two"], secret_files=[secret])],
                                  "two things")
        self.runner.finish(3)
        self.assertEqual(self.runner.started, [["one"]])
        self.assertEqual(self.controller.queue, [])
        self.assertEqual([i.state for i in self.controller.report.items], ["failed", "skipped"])
        self.assertFalse(os.path.exists(secret), "a dropped command kept its password file")
        self.assertEqual(drained, [True])

    def test_library_add_happens_only_on_success(self):
        save_library("disk", [])
        handle, path = tempfile.mkstemp(suffix=".vdi")
        os.close(handle)
        self.controller.run(Operation(["convertfromraw"], library_add=("disk", path)))
        self.runner.finish(1)
        self.assertNotIn(path, load_library("disk"))
        self.controller.run(Operation(["convertfromraw"], library_add=("disk", path)))
        self.runner.finish(0)
        self.assertIn(path, load_library("disk"))

    def test_plan_mode_declined_single_discards_and_does_not_run(self):
        set_plan_mode(True)
        asked = []
        self.controller.confirm_plan = lambda ops, title, note: asked.append((ops, note)) or False
        handle, secret = tempfile.mkstemp()
        os.close(handle)
        started = self.controller.run(Operation(["encryptmedium", "u"], secret_files=[secret]))
        self.assertFalse(started)
        self.assertEqual(self.runner.started, [])
        self.assertIn("not part of the script", asked[0][1])
        self.assertFalse(os.path.exists(secret))

    def test_plan_mode_skips_read_only_and_plan_false(self):
        set_plan_mode(True)
        self.controller.confirm_plan = lambda *a: self.fail("asked about a read-only command")
        self.assertTrue(self.controller.run(Operation(["showmediuminfo", "disk", "u"])))
        self.runner.finish(0)
        self.assertTrue(self.controller.run(Operation(["clonemedium", "--existing"]), plan=False))

    def test_busy_runner_refuses_and_releases_the_operation(self):
        self.runner.busy = True
        stream = io.BytesIO(b"x")
        self.assertFalse(self.controller.run(Operation(["x"], stdin_stream=stream)))
        self.assertTrue(stream.closed)
        self.assertIsNone(self.controller.current)

    def test_before_start_sees_the_operation_and_can_refuse(self):
        seen = []

        def before(op):
            seen.append(op)
            raise OSError("journal unavailable")

        self.controller.before_start = before
        op = Operation(["clonemedium", "disk", "u", "/t.vdi"], archive=("/a.gz", 5))
        self.assertFalse(self.controller.run(op))
        self.assertIs(seen[0], op)
        self.assertIsNone(self.controller.current)

    def test_preparation_failure_aborts_without_launching(self):
        self.assertFalse(self.controller.run_batch(
            [Operation(["a"]), Operation(["b"])], before_each=lambda args: False))
        self.assertEqual(self.runner.started, [])
        self.assertEqual([i.state for i in self.controller.report.items], ["failed", "skipped"])

    def test_skip_rest_leaves_the_running_command(self):
        self.controller.run_batch([Operation(["a"]), Operation(["b"]), Operation(["c"])])
        self.controller.skip_rest()
        self.assertEqual(self.controller.queue, [])
        self.assertTrue(self.runner.is_busy())
        self.runner.finish(0)
        self.assertEqual([i.state for i in self.controller.report.items],
                         ["succeeded", "skipped", "skipped"])

    def test_history_records_each_command(self):
        from vboxfront_app.persistence import load_history
        self.controller.run(Operation(["showmediuminfo", "disk", "u"]))
        self.runner.finish(4)
        self.assertEqual(load_history()[-1]["exit"], 4)


class BatchPersistenceTest(ControllerTestBase):
    def test_reports_are_saved_as_they_progress(self):
        self.controller.run_batch([Operation(["a"]), Operation(["b"])], "pair")
        saved = BatchStore().load()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].title, "pair")
        self.runner.finish(0)
        self.runner.finish(0)
        saved = BatchStore().load()[0]
        self.assertTrue(saved.finished)
        self.assertEqual([i.state for i in saved.items], ["succeeded", "succeeded"])

    def test_a_batch_cut_short_reads_back_as_interrupted(self):
        self.controller.run_batch([Operation(["a"]), Operation(["b"]), Operation(["c"])])
        self.runner.finish(0)
        # The app dies here: "b" is running, "c" is waiting, nothing finished.
        restored = BatchStore().load()[0]
        self.assertTrue(restored.restored)
        self.assertEqual([i.state for i in restored.items],
                         ["succeeded", "interrupted", "skipped"])
        self.assertIn("1 interrupted", restored.summary())

    def test_secret_commands_stay_marked_after_restore(self):
        report = BatchReport([Operation(["encryptmedium", "u"], stdin_data=b"pw")])
        BatchStore().save(report)
        self.assertNotIn("pw", get_settings().value(BATCH_SETTINGS_KEY, "", str).replace("\"pw\"", ""))
        restored = BatchStore().load()[0]
        self.assertTrue(restored.items[0].needs_secret())

    def test_the_store_keeps_the_newest_reports(self):
        store = BatchStore(limit=3)
        for i in range(5):
            store.save(BatchReport([Operation([str(i)])], f"b{i}"))
        self.assertEqual([r.title for r in store.load()], ["b2", "b3", "b4"])

    def test_corrupt_settings_read_as_empty(self):
        get_settings().setValue(BATCH_SETTINGS_KEY, "{not json")
        self.assertEqual(BatchStore().load(), [])
        get_settings().setValue(BATCH_SETTINGS_KEY, json.dumps([{"id": "x", "items": [{"args": "bad"}]}]))
        self.assertEqual(BatchStore().load()[0].items, [])

    def test_restored_reports_offer_copy_not_retry(self):
        report = BatchReport([Operation(["a"])], "old")
        report.items[0].state = "failed"
        BatchStore().save(report)
        restored = BatchStore().load()[0]
        dlg = BatchResultsDialog([restored])
        self.assertFalse(dlg.retry_btn.isEnabled())
        dlg.tree.topLevelItem(0).setSelected(True)
        dlg.retry_failed()
        self.assertEqual(dlg.retry, [])
        dlg.copy_unfinished()
        script = QApplication.clipboard().text()
        self.assertTrue(script.startswith("#!/bin/sh"))
        self.assertTrue(script.rstrip().endswith(" a"))

    def test_dialog_switches_between_reports(self):
        first = BatchReport([Operation(["first"])], "one")
        second = BatchReport([Operation(["second"]), Operation(["third"])], "two")
        dlg = BatchResultsDialog([second, first])
        self.assertEqual(dlg.tree.topLevelItemCount(), 2)
        dlg.picker.setCurrentIndex(1)
        self.assertEqual(dlg.tree.topLevelItemCount(), 1)
        self.assertIs(dlg.selected_report(), first)


class WindowBatchHistoryTest(FakeVBoxManageTest):
    def setUp(self):
        super().setUp()
        get_settings().remove(BATCH_SETTINGS_KEY)

    def test_batch_results_list_earlier_sessions(self):
        BatchStore().save(BatchReport([Operation(["earlier"])], "from yesterday"))
        w = self.make_window()
        w._run_queue([Operation(["modifymedium", "disk", "x", "--compact"])], "compact now")
        self.assertTrue(wait_until(lambda: not w.operations.busy and not w._refreshing))
        reports = w.batch_reports()
        self.assertEqual([r.title for r in reports], ["compact now", "from yesterday"])
        self.assertFalse(reports[0].restored, "the live report lost its operations")
        self.assertTrue(reports[1].restored)


class MenuRegistryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def test_sections_order_actions_and_separate_only_non_empty_ones(self):
        layout = [("m", "&Menu", ["a", "b", "c"])]
        reg = MenuRegistry(layout)
        x, y, z = (QAction(t) for t in "xyz")
        reg.add("m", "c", z)
        reg.add("m", "a", x, y)
        bar = QMenuBar()
        menus = reg.build(bar)
        texts = [a.text() or "---" for a in menus["m"].actions()]
        self.assertEqual(texts, ["x", "y", "---", "z"])
        self.assertEqual([a.text() for _m, a in reg.actions()], ["x", "y", "z"])

    def test_unknown_section_is_an_error(self):
        with self.assertRaises(KeyError):
            MenuRegistry([("m", "M", ["a"])]).add("m", "nope", QAction("x"))


class WindowMenuTest(FakeVBoxManageTest):
    def test_every_menu_action_appears_once_and_in_the_palette(self):
        w = self.make_window()
        seen = []
        for top in w.menuBar().actions():
            seen += [a for a in top.menu().actions() if not a.isSeparator()]
        self.assertEqual(len(seen), len(set(map(id, seen))), "an action is in two menus")
        titles = [a.text() for a in w.menuBar().actions()]
        self.assertEqual(titles, ["&File", "&View", "&Media", "Mai&ntenance", "&Backup"])
        palette_actions = {id(a) for _m, a in w.menu_registry.actions()}
        self.assertTrue({id(a) for a in seen} <= palette_actions)

    def test_palette_runs_the_chosen_action(self):
        w = self.make_window()
        fired = []
        w.act_space.triggered.disconnect()
        w.act_space.triggered.connect(lambda: fired.append(True))

        def pick(dlg):
            dlg.search.setText("disk space")
            dlg._choose(dlg.list.currentItem())
            return 1

        with mock.patch.object(CommandPalette, "exec", pick):
            w.open_palette()
        self.assertTrue(wait_until(lambda: fired))


class PaletteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def test_subsequence_scoring_prefers_word_starts(self):
        self.assertIsNone(palette_score("xyz", "Compact all VDIs"))
        self.assertIsNotNone(palette_score("cmpall", "Compact all VDIs"))
        self.assertGreater(palette_score("ca", "Compact all"), palette_score("ca", "Recalculate"))
        self.assertEqual(palette_score("", "anything"), 0)

    def test_labels_drop_mnemonics_and_ellipses(self):
        self.assertEqual(clean_label("&Resize…"), "Resize")
        self.assertEqual(clean_label("Save && run"), "Save & run")

    def test_disabled_actions_are_listed_but_not_chosen(self):
        on, off = QAction("Compact"), QAction("Compact all VDIs")
        off.setEnabled(False)
        dlg = CommandPalette([("Maintenance", off), ("Maintenance", on)])
        dlg.search.setText("compact")
        self.assertEqual(dlg.list.count(), 2)
        self.assertEqual(dlg.list.currentItem().text().split()[0], "Compact")
        dlg._choose(dlg.list.item([dlg.list.item(i).text().startswith("Compact all")
                                   for i in range(2)].index(True)))
        self.assertIsNone(dlg.chosen)

    def test_menu_name_widens_the_match(self):
        act = QAction("Resolve…")
        dlg = CommandPalette([("Maintenance", act)])
        self.assertEqual([a for _m, a in dlg.matches("maint resolve")], [act])


if __name__ == "__main__":
    unittest.main()
