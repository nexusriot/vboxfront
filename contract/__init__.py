"""Contract tests: VBoxFront's builders and parsers against a real VBoxManage.

Run with `make contract`. Opt-in only: unless VBOXFRONT_CONTRACT=1, importing
this package changes nothing — no environment variable, no temporary folder —
and every test is skipped, so a plain `unittest discover` from the repository
root can never reach VirtualBox.

When opted in, isolation comes first, before anything imports the app:
VirtualBox keeps its registry in VBOX_USER_HOME, and pointing that at a fresh
temporary folder gives this run its own VBoxSVC and its own VirtualBox.xml.
The user's registered media and VMs are never seen, let alone changed.
QSettings and the trash go to the same temporary folder, as in the unit suite.
"""
import os
import tempfile

OPT_IN_VARIABLE = "VBOXFRONT_CONTRACT"
OPTED_IN = os.environ.get(OPT_IN_VARIABLE) == "1"
#: The run's private folder; "" when not opted in.
ROOT = ""

if OPTED_IN:
    ROOT = tempfile.mkdtemp(prefix="vboxfront-contract-")
    os.environ["VBOX_USER_HOME"] = os.path.join(ROOT, "vbox")
    os.environ["XDG_CONFIG_HOME"] = os.path.join(ROOT, "config")
    os.environ["XDG_DATA_HOME"] = os.path.join(ROOT, "data")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    for sub in ("vbox", "config", "data", "images"):
        os.makedirs(os.path.join(ROOT, sub), exist_ok=True)
