"""Pin the suite's temp files to /tmp, whatever TMPDIR says.

safety judges a path by where it lives: under a hidden folder of the real home (a tool that
points TMPDIR at e.g. ~/.config/<tool>/tmp) every fixture is "protected", and under /var/ (macOS's default
TMPDIR, /var/folders/...) every fixture is hard-denied. Fixtures made there fail tests that have
nothing to do with TMPDIR. Every test module that uses tempfile imports this module first.

One folder per run, removed at exit, so a fixture a test forgets to clean does not stay behind."""
import atexit
import shutil
import tempfile

if not (tempfile.tempdir or "").startswith("/tmp/maccleaner-tests-"):
    tempfile.tempdir = tempfile.mkdtemp(prefix="maccleaner-tests-", dir="/tmp")
    atexit.register(shutil.rmtree, tempfile.tempdir, True)
