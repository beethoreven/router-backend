"""Whether a link leads to a page of our own: the app's website, or its releases on GitHub.

    if url and not own_links.is_own_page(url, app_repo=cfg.app_repo, origins=cfg.allowed_origins):
        raise ConfigError(...)

For the update link an admin saves. The phone apps check the link themselves and open the website when it is
another one; refusing it here as well tells the admin at once, and keeps a stolen admin session from putting
another address into the answer that every phone gets.

★ The whole address is compared, not its beginning: "..", percent-encoding, a user name or a query can make
  the page that a browser opens differ from the one the text seems to name.
"""

from __future__ import annotations

import re
from typing import Iterable

# Path segments of plain characters that don't start with a dot, so none of them is "." or "..".
_PATH = r"(?:/[A-Za-z0-9_-][A-Za-z0-9._-]*)*/?"


def is_own_page(url: str, *, app_repo: str, origins: Iterable[str]) -> bool:
    """app_repo: "owner/repo" of the phone app ("" when not set up). origins: the website's, as in
    AppSettings.origins(); only https ones count."""
    places = [f"https://github.com/{app_repo}/releases"] if app_repo else []
    places += [origin for origin in origins if origin.startswith("https://")]
    return any(re.fullmatch(re.escape(place) + _PATH, url) for place in places)
