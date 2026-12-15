from __future__ import annotations

import os

# Tests never call a live model provider unless a test sets a key explicitly.
os.environ.pop("GOOGLE_API_KEY", None)
os.environ.pop("GEMINI_API_KEY", None)

import tests.support  # noqa: E402,F401  (applies the test PBKDF2 work factor)
