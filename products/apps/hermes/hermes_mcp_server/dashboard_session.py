"""Use HTTPX's scoped Dashboard session state. Never reconstruct a Cookie header."""
import re

import httpx

from . import errors


def login_state(response: httpx.Response) -> httpx.Cookies:
    response.raise_for_status()
    data = errors.dashboard_json(response, require_object=True)
    errors.dashboard_shape(response.status_code == 200 and data.get("ok") is True)
    # Only an acknowledgement from the password endpoint. A protected read
    # must still succeed before the connection can be reported as working.
    state = response.cookies
    errors.dashboard_shape(any(
        re.fullmatch(r"(?:__Host-|__Secure-)?hermes_session_at(?:_[A-Za-z0-9_-]+)?", item.name)
        and item.value and not item.is_expired()
        for item in state.jar
    ))
    return state
