"""Haris Agent Framework harness.

Initialize the shared runner before exposing leaf modules so direct imports of
``services.harness.prompts`` and ``services.harness.tool_registry`` remain safe.
"""

from . import runner
