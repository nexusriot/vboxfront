"""The contract suite's two safety properties, checked without VirtualBox:

- **Opt-in only.** Without VBOXFRONT_CONTRACT=1, importing the contract
  package changes nothing and no test reaches VBoxManage.
- **Guard on every call.** The harness refuses to run VBoxManage unless
  VBOX_USER_HOME is inside the run's own temporary folder.

Each check runs in a fresh interpreter, because the contract package acts at
import time and this suite has already set VBOX_USER_HOME for itself.
A logging stand-in for VBoxManage records every call it receives.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def logging_fake(folder: str) -> tuple[str, str]:
    """A VBoxManage that logs `VBOX_USER_HOME|args` and fails everything
    except --version."""
    log = os.path.join(folder, "calls.log")
    fake = os.path.join(folder, "VBoxManage")
    with open(fake, "w") as handle:
        handle.write(textwrap.dedent(f"""\
            #!/bin/sh
            echo "$VBOX_USER_HOME|$*" >> "{log}"
            if [ "$1" = "--version" ]; then echo 7.2.22r1; exit 0; fi
            exit 1
            """))
    os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR)
    return fake, log


def clean_env(**extra) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("VBOXFRONT_CONTRACT") and k != "VBOX_USER_HOME"}
    env.update(extra)
    return env


def run_python(code: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=120)


def calls(log: str) -> list[str]:
    if not os.path.exists(log):
        return []
    with open(log) as handle:
        return handle.read().splitlines()


class OptInTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="vboxfront-guard-")
        self.fake, self.log = logging_fake(self.dir)

    def test_importing_without_opt_in_changes_nothing(self):
        code = textwrap.dedent("""\
            import json, os, tempfile
            before = dict(os.environ)
            listed = set(os.listdir(tempfile.gettempdir()))
            import contract, contract.harness, contract.test_contract
            new = [n for n in set(os.listdir(tempfile.gettempdir())) - listed
                   if n.startswith("vboxfront-contract-")]
            print(json.dumps({"same_env": dict(os.environ) == before,
                              "root": contract.ROOT, "new": new,
                              "skip": contract.harness.skip_reason()}))
            """)
        done = run_python(code, clean_env(VBOX_USER_HOME="/home/someone/.config/VirtualBox"))
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertTrue(result["same_env"], "importing the contract package changed os.environ")
        self.assertEqual(result["root"], "")
        self.assertEqual(result["new"], [], "a temporary folder was made without opt-in")
        self.assertIn("VBOXFRONT_CONTRACT=1", result["skip"])

    def test_discovery_without_opt_in_skips_everything_and_runs_nothing(self):
        env = clean_env(VBOXFRONT_CONTRACT_VBM=self.fake)
        done = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "contract",
                               "-t", "."], cwd=ROOT, env=env, capture_output=True, text=True,
                              timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertRegex(done.stderr, r"OK \(skipped=\d+\)")
        self.assertEqual(calls(self.log), [], "VBoxManage ran without opt-in")

    def test_values_other_than_1_do_not_opt_in(self):
        for value in ("", "0", "yes", "true"):
            with self.subTest(value=value):
                done = run_python("import contract; print(contract.OPTED_IN, repr(contract.ROOT))",
                                  clean_env(VBOXFRONT_CONTRACT=value))
                self.assertEqual(done.stdout.strip(), "False ''")


class GuardTest(unittest.TestCase):
    """vbm() against a VBOX_USER_HOME that is not the run's own."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="vboxfront-guard-")
        self.fake, self.log = logging_fake(self.dir)

    def attempt(self, setup: str) -> dict:
        code = textwrap.dedent(f"""\
            import json, os, shutil
            import contract
            from contract import harness
            {setup}
            outcome = {{"problem": harness.isolation_problem()}}
            try:
                harness.vbm(["--version"])
                outcome["ran"] = True
            except harness.IsolationError as e:
                outcome["ran"] = False
                outcome["error"] = str(e)
            shutil.rmtree(contract.ROOT, ignore_errors=True)
            print(json.dumps(outcome))
            """)
        done = run_python(code, clean_env(VBOXFRONT_CONTRACT="1",
                                          VBOXFRONT_CONTRACT_VBM=self.fake,
                                          HOME=self.dir))
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.strip().splitlines()[-1])

    def test_the_run_folder_is_allowed(self):
        outcome = self.attempt("")
        self.assertEqual(outcome["problem"], "")
        self.assertTrue(outcome["ran"])
        home, _args = calls(self.log)[0].split("|", 1)
        self.assertIn("vboxfront-contract-", home)

    def test_unset_home_is_refused(self):
        outcome = self.attempt('del os.environ["VBOX_USER_HOME"]')
        self.assertFalse(outcome["ran"])
        self.assertIn("not set", outcome["error"])
        self.assertEqual(calls(self.log), [])

    def test_the_users_own_virtualbox_folder_is_refused(self):
        outcome = self.attempt(
            'os.environ["VBOX_USER_HOME"] = os.path.expanduser("~/.config/VirtualBox")')
        self.assertFalse(outcome["ran"])
        self.assertIn("own VirtualBox folder", outcome["error"])
        self.assertEqual(calls(self.log), [])

    def test_another_folder_is_refused(self):
        outcome = self.attempt('os.environ["VBOX_USER_HOME"] = "/tmp/elsewhere"')
        self.assertFalse(outcome["ran"])
        self.assertIn("outside the run folder", outcome["error"])
        self.assertEqual(calls(self.log), [])

    def test_a_sibling_with_the_same_prefix_is_refused(self):
        outcome = self.attempt('os.environ["VBOX_USER_HOME"] = contract.ROOT + "-evil/vbox"')
        self.assertFalse(outcome["ran"])
        self.assertEqual(calls(self.log), [])

    def test_an_opted_in_but_unisolated_run_errors_instead_of_skipping(self):
        code = textwrap.dedent("""\
            import os, unittest, shutil
            import contract
            from contract import harness
            os.environ["VBOX_USER_HOME"] = "/tmp/elsewhere"
            class T(harness.ContractTest):
                def test_x(self):
                    pass
            result = unittest.TextTestRunner(verbosity=0).run(
                unittest.defaultTestLoader.loadTestsFromTestCase(T))
            shutil.rmtree(contract.ROOT, ignore_errors=True)
            print(len(result.errors), len(result.skipped))
            """)
        done = run_python(code, clean_env(VBOXFRONT_CONTRACT="1",
                                          VBOXFRONT_CONTRACT_VBM=self.fake))
        self.assertEqual(done.stdout.strip().splitlines()[-1], "1 0")
        self.assertEqual(calls(self.log), [])


if __name__ == "__main__":
    unittest.main()
