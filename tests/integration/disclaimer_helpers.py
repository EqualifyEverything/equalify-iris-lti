"""Recording the Iris disclaimer for a test user.

Course staff use the tool only after accepting the current disclaimer, so
tests that act as an instructor accept it first, the way a real instructor
does at their first launch.
"""

from __future__ import annotations

import time

from connector.canvas.state import CURRENT_CONSENT_VERSION, ConsentRecord, put_consent


async def accept_disclaimer(redis, user_id: str, *, course_id: str = "c1",
                            version: str = CURRENT_CONSENT_VERSION) -> None:
    await put_consent(redis, ConsentRecord(
        user_id=user_id, user_name=None, user_email=None, course_id=course_id,
        version=version, agreed_at=time.time(),
    ))
