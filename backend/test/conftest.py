"""Shared pytest setup: make the backend modules importable from every test file."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
