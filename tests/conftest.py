"""Shared pytest setup.

The services live in folders with dashes (services/sample-app), so their packages are put on
sys.path via `pythonpath` in pyproject.toml. Here we only make sure the sample app writes its
log file into a temporary directory instead of /data.
"""

import os
import tempfile

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="pmims-test-"))
