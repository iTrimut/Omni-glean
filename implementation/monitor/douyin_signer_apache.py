"""Offline adapter for the separately licensed, pinned Apache-2.0 signer.

No browser state, credentials, network, or logging is used by this module. The
caller is responsible for using the same query, UA and screen profile in the
HTTP request, and for handling source access and licensing appropriately.
The upstream component and its required notices are in ``dtk/``.
"""
from __future__ import annotations

import random
from dtk.signing.native.abogus import ABogus, browser_info_from_screen


def sign_query(query: str, user_agent: str, *, screen_width: int = 2560,
               screen_height: int = 1440, browser_platform: str = "MacIntel",
               now_ms: int | None = None, rng: random.Random | None = None) -> str:
    """Generate a signature for an already URL-encoded query; do not log it.

    ``now_ms`` and ``rng`` are optional deterministic test hooks; normal callers
    should omit them. The underlying upstream signer remains Apache-2.0.
    """
    if not isinstance(query, str) or not isinstance(user_agent, str) or not user_agent:
        raise ValueError("A URL-encoded query and non-empty user agent are required.")
    if (type(screen_width) is not int or type(screen_height) is not int or
        not 1 <= screen_width <= 16384 or not 1 <= screen_height <= 16384 or
        not isinstance(browser_platform, str) or not browser_platform or
        len(browser_platform) > 128):
        raise ValueError("Invalid browser screen profile.")
    profile=browser_info_from_screen(screen_width, screen_height, browser_platform)
    signer=ABogus(user_agent, browser_info=profile, rng=rng)
    return signer.get_value(query, now_ms=now_ms)
