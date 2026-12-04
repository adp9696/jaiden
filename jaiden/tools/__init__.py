"""Importing this package registers every tool."""
from jaiden.tools import account, sports  # noqa: F401
from jaiden.tools.registry import TOOLS, definitions, run  # noqa: F401
