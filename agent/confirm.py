"""Keep the original import path for shared tools and evaluation workers."""

import sys

from agent.safety import confirm

# Both paths share the module-level default confirmer and its history.
sys.modules[__name__] = confirm
