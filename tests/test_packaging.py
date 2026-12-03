"""The Windows build, checked from any OS.

PyInstaller does not cross-compile, so the exe and installer themselves are
built only on Windows (CI's build-desktop job). What can be checked anywhere:
the script parses, refuses politely off Windows, the Makefile and CI reach it,
and the Inno Setup script takes its version from the build instead of
restating it.
"""
import os
import pathlib
import re
import shutil
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "build-windows.sh"
ISS = ROOT / "scripts" / "windows" / "vboxfront.iss"


@unittest.skipUnless(shutil.which("bash"), "bash not available")
class WindowsScriptTest(unittest.TestCase):
    def run_script(self, *args, **env):
        return subprocess.run(["bash", str(SCRIPT), *args], cwd=ROOT, capture_output=True,
                              text=True, timeout=60,
                              env={**{k: v for k, v in os.environ.items() if k != "OS"}, **env})

    def test_parses(self):
        done = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_is_executable(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    @unittest.skipIf(sys.platform == "win32", "this is the refusal on other systems")
    def test_refuses_off_windows_without_building(self):
        for mode in ("exe", "installer"):
            with self.subTest(mode=mode):
                done = self.run_script(mode)
                self.assertEqual(done.returncode, 1)
                self.assertIn("must run on Windows", done.stderr)
                self.assertIn("does not cross-compile", done.stderr)
        self.assertFalse((ROOT / ".venv-windows").exists(), "a venv was made before refusing")

    def test_rejects_an_unknown_mode(self):
        done = self.run_script("msi")
        self.assertEqual(done.returncode, 2)
        self.assertIn("usage", done.stderr)

    def test_passes_the_version_and_finds_the_setup_file(self):
        text = SCRIPT.read_text()
        self.assertIn("/DAppVersion=$VERSION", text)
        self.assertIn("/DAppNumericVersion=$NUMERIC", text)
        self.assertIn("$APP-$NUMERIC-setup.exe", text)
        self.assertIn("vboxfront_app/version.py", text)
        # MSYS would rewrite /DName=value into a path without this.
        self.assertIn("MSYS2_ARG_CONV_EXCL", text)


class InnoSetupScriptTest(unittest.TestCase):
    text = ISS.read_text()

    def test_version_comes_from_the_build(self):
        self.assertIn("#error AppVersion is not defined", self.text)
        self.assertRegex(self.text, r"(?m)^AppVersion=\{#AppVersion\}$")
        self.assertRegex(self.text, r"(?m)^VersionInfoVersion=\{#AppNumericVersion\}$")
        self.assertIsNone(re.search(r"\d+\.\d+\.\d+", self.text.split("[Setup]")[1]),
                          "the [Setup] section hardcodes a version")

    def test_output_name_matches_the_script(self):
        self.assertIn("OutputBaseFilename=vboxfront-{#AppNumericVersion}-setup", self.text)
        self.assertIn("OutputDir={#SourceDir}\\dist", self.text)

    def test_packages_the_pyinstaller_exe_and_its_icon(self):
        self.assertIn('Source: "{#SourceDir}\\dist\\{#AppExe}"', self.text)
        self.assertIn('#define AppExe "vboxfront.exe"', self.text)
        self.assertIn("SetupIconFile={#SourceDir}\\build\\icon.ico", self.text)
        self.assertIn("build/icon.ico", SCRIPT.read_text())

    def test_upgrades_in_place_and_installs_without_admin(self):
        self.assertRegex(self.text, r"(?m)^AppId=\{\{[0-9A-F-]{36}\}$")
        self.assertIn("PrivilegesRequired=lowest", self.text)

    def test_warns_when_virtualbox_is_missing(self):
        self.assertIn("function InitializeSetup(): Boolean;", self.text)
        self.assertIn("VBoxManage.exe", self.text)
        self.assertIn("Result := True;", self.text, "a missing VirtualBox must not block install")


class WiringTest(unittest.TestCase):
    def test_makefile_targets(self):
        text = (ROOT / "Makefile").read_text()
        self.assertRegex(text, r"(?m)^windows-exe:\n\t\$\(WINDOWS\) exe$")
        self.assertRegex(text, r"(?m)^windows-installer:\n\t\$\(WINDOWS\) installer$")
        self.assertIn("WINDOWS  := ./scripts/build-windows.sh", text)
        self.assertRegex(text, r"(?m)^\.PHONY:.*\bwindows-exe\b.*\bwindows-installer\b")

    @unittest.skipUnless((ROOT / ".github" / "workflows" / "ci.yml").exists(),
                         "no CI workflow here (the e2e image leaves .github out)")
    def test_ci_builds_and_uploads_the_installer(self):
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        self.assertIn("bash scripts/build-windows.sh installer", text)
        self.assertIn("dist/vboxfront-*-setup.exe", text)

    def test_venv_is_ignored(self):
        self.assertIn("/.venv-windows/", (ROOT / ".gitignore").read_text())


if __name__ == "__main__":
    unittest.main()
