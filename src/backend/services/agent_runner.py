"""Backward-compatible import path for the Haris harness.

The implementation and this facade share a module object so existing callers
that patch agent_runner attributes still affect the running harness.
"""

import sys

from services.harness import runner

sys.modules[__name__] = runner
