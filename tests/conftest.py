"""Shared test environment."""

import os

# Background thumbnail pre-generation reads projects outside the request that a test
# drives; tests opt in explicitly (tests/test_thumbnail_pregeneration.py).
os.environ.setdefault("GDP_THUMBNAIL_PREGENERATE", "0")
