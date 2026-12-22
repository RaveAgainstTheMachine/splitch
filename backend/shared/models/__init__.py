"""
Canonical cross-boundary schemas shared across:
  splitch-agent (:8090) -> splitch-router (:8080) -> dashboard (TypeScript).
Keep field names strictly mirrored in dashboard/src/types.ts.
"""

from .chat import *
from .media import *
from .platform import *
from .review import *
from .strata import *
from .telemetry import *
