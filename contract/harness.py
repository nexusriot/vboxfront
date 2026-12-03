"""The real VBoxManage, run inside this run's private VBOX_USER_HOME.

Every call goes through `vbm()`, which refuses to run unless VBOX_USER_HOME
points inside the run's temporary folder — a guard against a test, or a
change to `contract/__init__.py`, ever reaching the user's registry.

With VBOXFRONT_CONTRACT_RECORD=<dir>, the text output of each labelled call
is written to <dir>/<VirtualBox version>/<label>.txt with the temporary paths
replaced by `<tmp>`. That is how parser fixtures and the e2e fake get
refreshed when a new VirtualBox changes an output shape.
"""
from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import unittest
import uuid as uuidlib

import tempfile

from contract import OPTED_IN, ROOT

TIMEOUT = 180
IMAGES = os.path.join(ROOT, "images") if ROOT else ""


class IsolationError(RuntimeError):
    """VBoxManage was about to run against a registry that is not the run's own."""


def skip_reason() -> str:
    """Why the suite is skipped, or "" when it can run."""
    if not OPTED_IN or not ROOT:
        return "contract tests run only with VBOXFRONT_CONTRACT=1 (make contract)"
    if not vbm_path():
        return "no VBoxManage found (set VBOXFRONT_CONTRACT_VBM)"
    return ""


def vbm_path() -> str:
    return os.environ.get("VBOXFRONT_CONTRACT_VBM") or shutil.which("VBoxManage") or ""


def default_homes() -> list[str]:
    """Where VirtualBox keeps the user's own registry when nothing overrides it."""
    home = os.path.expanduser("~")
    return [os.path.realpath(p) for p in (
        os.path.join(home, ".config", "VirtualBox"), os.path.join(home, ".VirtualBox"),
        os.path.join(home, "Library", "VirtualBox"))]


def isolation_problem() -> str:
    """Why running VBoxManage now would not be isolated, or ""."""
    if not OPTED_IN or not ROOT:
        return "not opted in (VBOXFRONT_CONTRACT=1)"
    root = os.path.realpath(ROOT)
    if not root.startswith(os.path.realpath(tempfile.gettempdir()) + os.sep):
        return f"the run folder {root} is not inside the temporary directory"
    raw = os.environ.get("VBOX_USER_HOME", "")
    if not raw:
        return "VBOX_USER_HOME is not set, so VirtualBox would use the user's registry"
    home = os.path.realpath(raw)
    if home in default_homes():
        return f"VBOX_USER_HOME is the user's own VirtualBox folder ({home})"
    if not home.startswith(root + os.sep):
        return f"VBOX_USER_HOME ({home}) is outside the run folder {root}"
    return ""


def _isolated() -> bool:
    return not isolation_problem()


class Result:
    def __init__(self, code: int, out: bytes, err: bytes):
        self.code, self.out, self.err = code, out, err

    @property
    def text(self) -> str:
        return self.out.decode(errors="replace")

    @property
    def all_text(self) -> str:
        return (self.out + self.err).decode(errors="replace")


def vbm(args: list[str], stdin: bytes | None = None, label: str = "",
        check: bool = True) -> Result:
    problem = isolation_problem()
    if problem:
        raise IsolationError(f"refusing to run VBoxManage: {problem}")
    # Passed explicitly as well as inherited: the child gets the run's home
    # even if something rebinds os.environ between the check and the call.
    env = dict(os.environ, VBOX_USER_HOME=os.environ["VBOX_USER_HOME"])
    done = subprocess.run([vbm_path(), *args], input=stdin or b"", capture_output=True,
                          timeout=TIMEOUT, env=env)
    result = Result(done.returncode, done.stdout, done.stderr)
    if check and result.code:
        raise AssertionError(f"VBoxManage {' '.join(args)} exited {result.code}:\n"
                             f"{result.all_text}")
    if label:
        record(label, result.text)
    return result


def version() -> str:
    return vbm(["--version"]).text.strip()


def record(label: str, text: str) -> None:
    target = os.environ.get("VBOXFRONT_CONTRACT_RECORD")
    if not target:
        return
    folder = os.path.join(target, re.sub(r"[^\w.]+", "_", version()))
    os.makedirs(folder, exist_ok=True)
    text = text.replace(os.path.realpath(ROOT), "<tmp>").replace(ROOT, "<tmp>")
    with open(os.path.join(folder, f"{label}.txt"), "w", encoding="utf-8") as handle:
        handle.write(text)


def image(name: str) -> str:
    return os.path.join(IMAGES, name)


def cleanup() -> None:
    """Unregister everything this run registered, then drop the folder.

    VBoxSVC for the private home exits on its own once no client is left.
    """
    if not ROOT:
        return
    if not _isolated() or not vbm_path():
        shutil.rmtree(ROOT, ignore_errors=True)
        return
    for line in vbm(["list", "vms"], check=False).text.splitlines():
        found = re.search(r"\{([0-9a-f-]{36})\}", line)
        if found:
            vbm(["unregistervm", found.group(1), "--delete"], check=False)
    for kind, listing in (("disk", "hdds"), ("dvd", "dvds"), ("floppy", "floppies")):
        text = vbm(["list", listing], check=False).text
        # Children first: a parent with children cannot be closed.
        for uuid in reversed(re.findall(r"^UUID:\s+([0-9a-f-]{36})", text, re.M)):
            vbm(["closemedium", kind, uuid], check=False)
    shutil.rmtree(ROOT, ignore_errors=True)


class ContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reason = skip_reason()
        if reason:
            raise unittest.SkipTest(reason)
        problem = isolation_problem()
        if problem:
            # Not a skip: an opted-in run that is not isolated is a fault.
            raise IsolationError(problem)


# -- raw disk content builders (no external tools needed) -------------------

def gpt_disk(size: int, parts: list[tuple[str, int, int, str]]) -> bytearray:
    """A raw disk with a protective MBR and a GPT; parts are
    (type GUID, first LBA, last LBA, name)."""
    data = bytearray(size)
    struct.pack_into("<B3sB3sII", data, 446, 0, b"\0\0\0", 0xEE, b"\0\0\0", 1,
                     min(size // 512 - 1, 0xFFFFFFFF))
    data[510:512] = b"\x55\xaa"
    header = bytearray(92)
    header[:8] = b"EFI PART"
    header[56:72] = uuidlib.uuid4().bytes_le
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


def stamp_ext4(data: bytearray, offset: int) -> None:
    data[offset + 0x438:offset + 0x43A] = b"\x53\xef"
    struct.pack_into("<I", data, offset + 0x460, 0x40)


def stamp_ntfs(data: bytearray, offset: int) -> None:
    data[offset + 3:offset + 11] = b"NTFS    "
    data[offset + 510:offset + 512] = b"\x55\xaa"


def iso_image(size: int = 64 * 1024) -> bytes:
    data = bytearray(size)
    data[0x8000:0x8006] = b"\x01CD001"
    return bytes(data)
