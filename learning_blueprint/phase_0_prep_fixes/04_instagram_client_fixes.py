"""
===============================================================================
LEARNING BLUEPRINT — PHASE 0, STEP 4
===============================================================================
WHERE TO ADD / UPDATE:
    app/integrations/instagram/client.py

WHAT THIS CODE DOES:
    Two targeted bug fixes on the existing `InstagramClient` before we extend
    it with `reply_to_comment()`, `list_media()`, and `get_comment()` in Phase 5.

WHY IT EXISTS & BUGS FIXED:
    1. Line 51 typo: `def __repre__(self)` -> `def __repr__(self)`.
       WHY it matters: `__repr__` ensures if the client object is ever inspected
       in a debugger or log, it prints ONLY account_id + setup and NEVER exposes
       `self._token`.
    2. Line 123 typo: `params={"grand_type": "ig_refresh_token", ...}` -> `"grant_type"`.
       WHY it matters: Meta rejects `"grand_type"` with HTTP 400, silently
       breaking automatic 60-day Instagram Login token refresh!

HOW TO APPLY MANUALLY:
    Make these two exact edits in `app/integrations/instagram/client.py`:
===============================================================================
"""

# -----------------------------------------------------------------------------
# EDIT 1 — In app/integrations/instagram/client.py (around line 51)
# -----------------------------------------------------------------------------
# BEFORE:
#     def __repre__(self) -> str:
#         return f"InstagramClient(account_id={self._account_id!r}), setup={self._setup.value!r}"
#
# AFTER:
def __repr__(self) -> str:
    return (
        f"InstagramClient(account_id={self._account_id!r}, "
        f"setup={self._setup.value!r})"
    )


# -----------------------------------------------------------------------------
# EDIT 2 — In app/integrations/instagram/client.py (around line 123)
# -----------------------------------------------------------------------------
# BEFORE:
#         result = await graph_request(
#             "GET",
#             f"{c.INSTAGRAM_GRAPH_BASE_URL}/refresh_access_token",
#             params={"grand_type": "ig_refresh_token", "access_token": self._token},
#         )
#
# AFTER:
#         result = await graph_request(
#             "GET",
#             f"{c.INSTAGRAM_GRAPH_BASE_URL}/refresh_access_token",
#             params={"grant_type": "ig_refresh_token", "access_token": self._token},
#         )
