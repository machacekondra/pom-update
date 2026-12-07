"""One module per repairable failure category.

Each exposes a single function taking the graph state and returning a state
delta. The graph wires one node per function, so the compiled graph shows
exactly these paths.
"""

from .compilation import repair_compilation
from .java_version import repair_java_version
from .werror import repair_werror

__all__ = ["repair_compilation", "repair_java_version", "repair_werror"]
