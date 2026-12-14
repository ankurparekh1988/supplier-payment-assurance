"""Display names for data sources, so no screen holds council-specific text.

Payments carry their source's code (``leeds-spending``); people see the publisher's
name. Every council adapter registers its name here (a unit test checks), and an
unregistered code is shown as itself rather than refused.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

SOURCE_NAMES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "leeds-spending": "Leeds City Council",
    }
)


def source_name(code: str) -> str:
    """Return a source's display name.

    Args:
        code (str): The source code stored on each payment.

    Returns:
        str: The registered name, or the code itself when none is registered.
    """
    return SOURCE_NAMES.get(code, code)
