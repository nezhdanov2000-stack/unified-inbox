"""Every test run uses a temporary data folder, whatever module is imported first.

Without this, a module that does not set DATA_DIR (e.g. test_mail_move) could load the config
first, and later tests would write to the real data/actions.log and database.
"""
import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="inbox-test-")
