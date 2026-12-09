"""x_unofficial — Python client + event listener for the x.com web API.

Port of the TypeScript XWebClient in this repo (src/web/client.ts).
Stdlib only; no dependencies.
"""
from .client import XWebClient, XApiError, session_for_account, WEB_API
from .listener import Event, Listener

__all__ = ["XWebClient", "XApiError", "session_for_account", "WEB_API", "Event", "Listener"]
__version__ = "0.1.0"
