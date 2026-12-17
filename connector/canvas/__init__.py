"""Canvas integration: the REST client, job state and conversion steps.

The client wraps only the Canvas endpoints the connector uses, one method
per endpoint, so a failure maps straight onto the Canvas API docs.
"""

from .client import CanvasClient
from .errors import CanvasApiError

__all__ = ["CanvasClient", "CanvasApiError"]
