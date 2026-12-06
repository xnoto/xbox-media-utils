"""Plex API client for library scans and explicit metadata edits."""

from __future__ import annotations

import json
import os
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import (
    HTTPDefaultErrorHandler,
    HTTPErrorProcessor,
    HTTPHandler,
    HTTPSHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
    urlopen,
)

from xbox_media_utils.core.config import DEFAULT_PLEX_URL, DEFAULT_PREFS_PATH


class PlexError(Exception):
    """Base exception for Plex API errors."""

    pass


class PlexAuthError(PlexError):
    """Raised when authentication fails."""

    pass


class PlexConnectionError(PlexError):
    """Raised when connection to Plex fails."""

    pass


def _metadata_opener() -> OpenerDirector:
    # Never redirect a token-bearing metadata write to an unverified URL.
    opener = OpenerDirector()
    for handler in (
        ProxyHandler(),
        HTTPHandler(),
        HTTPSHandler(),
        HTTPDefaultErrorHandler(),
        HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


class PlexScanner:
    """Client for Plex library scans and explicit metadata edits."""

    def __init__(self, token: Optional[str] = None, base_url: str = DEFAULT_PLEX_URL):
        """Initialize scanner with optional token and base URL.

        Args:
            token: Plex authentication token. If not provided, attempts to
                   resolve from XBOX_PLEX_TOKEN, PLEX_TOKEN env vars, or
                   Preferences.xml file.
            base_url: Plex server URL (default from XBOX_PLEX_URL env var).

        Raises:
            PlexAuthError: If no token can be resolved.
        """
        self.base_url = base_url.rstrip("/")
        resolved_token = token or self._resolve_token()
        if not resolved_token:
            raise PlexAuthError(
                "No Plex token found. Set XBOX_PLEX_TOKEN or PLEX_TOKEN env var, "
                "or ensure Preferences.xml is readable."
            )
        self.token = resolved_token
        self._sections: Optional[list[dict]] = None

    @staticmethod
    def _resolve_token() -> Optional[str]:
        """Resolve token from environment or Preferences.xml.

        Resolution order:
        1. XBOX_PLEX_TOKEN environment variable
        2. PLEX_TOKEN environment variable (for backwards compatibility)
        3. Preferences.xml on disk
        """
        for env_var in ("XBOX_PLEX_TOKEN", "PLEX_TOKEN"):
            env_token = os.environ.get(env_var)
            if env_token:
                return env_token

        prefs_path = Path(DEFAULT_PREFS_PATH)
        if not prefs_path.exists():
            return None
        try:
            tree = ET.parse(prefs_path)
            return tree.getroot().get("PlexOnlineToken")
        except (ET.ParseError, PermissionError, OSError):
            return None

    def _api_get(self, path: str) -> Optional[dict]:
        """GET request to Plex API.

        Args:
            path: API endpoint path (e.g., "/library/sections").

        Returns:
            Parsed JSON response or None for empty responses.

        Raises:
            PlexError: On HTTP errors.
            PlexConnectionError: On connection failures.
        """
        url = f"{self.base_url}{path}"
        separator = "&" if "?" in url else "?"
        url = f"{url}{separator}X-Plex-Token={self.token}"
        req = Request(url, headers={"Accept": "application/json"})
        try:
            with urlopen(req, timeout=10) as resp:
                body = resp.read()
                if not body or not body.strip():
                    return None
                try:
                    return json.loads(body)
                except json.JSONDecodeError as e:
                    raise PlexError(f"Plex API returned invalid JSON: {path}") from e
        except HTTPError as e:
            raise PlexError(f"Plex API HTTP {e.code}: {path}") from e
        except URLError as e:
            raise PlexConnectionError(f"Plex API unreachable: {e.reason}") from e

    def _get_sections(self) -> list[dict]:
        """Fetch and cache library sections."""
        if self._sections is None:
            data = self._api_get("/library/sections")
            if data:
                self._sections = data.get("MediaContainer", {}).get("Directory", [])
            else:
                self._sections = []
        return self._sections

    def get_sessions(self) -> list[dict]:
        """Return the current Plex playback sessions."""
        data = self._api_get("/status/sessions")
        if not data:
            return []
        if not isinstance(data, dict):
            raise PlexError("Plex sessions response is not an object")
        container = data.get("MediaContainer")
        if not isinstance(container, dict):
            raise PlexError("Plex sessions response has no MediaContainer")
        sessions = container.get("Metadata", [])
        if not isinstance(sessions, list):
            raise PlexError("Plex sessions response has invalid Metadata")
        return sessions

    def _resolve_section_for_path(
        self, target: Path, *, require_unique: bool = False
    ) -> Optional[dict]:
        """Find library section containing the target path.

        Args:
            target: Filesystem path to locate.

        Returns:
            Section dict with longest matching path prefix, or None.
        """
        target_str = str(target.resolve())
        best_match = None
        best_len = 0
        best_keys: set[str] = set()

        for section in self._get_sections():
            for loc in section.get("Location", []):
                loc_path = loc["path"]
                # target must be under (or equal to) this location
                if target_str == loc_path or target_str.startswith(loc_path + "/"):
                    if len(loc_path) > best_len:
                        best_len = len(loc_path)
                        best_match = section
                        best_keys.clear()
                    if len(loc_path) == best_len:
                        best_keys.add(section["key"])
        if require_unique and len(best_keys) > 1:
            raise PlexError("Multiple Plex sections contain the imported file")
        return best_match

    def _find_movie_by_path(self, section_path: str, target: str) -> Optional[str]:
        page_size = 100
        offset = 0
        keys = set()
        for _ in range(100):
            params = urlencode(
                {
                    "type": 1,
                    "includeMedia": 1,
                    "X-Plex-Container-Start": offset,
                    "X-Plex-Container-Size": page_size,
                }
            )
            data = self._api_get(f"{section_path}?{params}")
            if not isinstance(data, dict) or not isinstance(data.get("MediaContainer"), dict):
                raise PlexError("Plex library response has no MediaContainer")
            container = data["MediaContainer"]
            items = container.get("Metadata", [])
            if not isinstance(items, list):
                raise PlexError("Plex library response has invalid Metadata")

            for item in items:
                if any(
                    part.get("file") == target
                    for media in item.get("Media", [])
                    for part in media.get("Part", [])
                ):
                    key = str(item.get("ratingKey", ""))
                    if item.get("type") != "movie" or not key.isascii() or not key.isdigit():
                        raise PlexError("Plex returned an invalid movie for the imported path")
                    keys.add(key)
                    if len(keys) > 1:
                        raise PlexError("Multiple Plex items reference the imported file")

            offset += len(items)
            total = container.get("totalSize")
            if total is None:
                if len(items) < page_size:
                    return next(iter(keys), None)
            elif not isinstance(total, int) or total < 0:
                raise PlexError("Plex library response has invalid totalSize")
            elif offset >= total:
                return next(iter(keys), None)
            elif not items:
                raise PlexError("Plex library pagination ended before totalSize")
        raise PlexError("Plex library exceeded the metadata lookup limit")

    def _write_metadata(
        self, path: str, method: str, *, data: bytes = b"", content_type: str = ""
    ) -> None:
        headers = {"X-Plex-Token": self.token}
        if content_type:
            headers["Content-Type"] = content_type
        request = Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with _metadata_opener().open(request, timeout=10):
                pass
        except HTTPError as error:
            raise PlexError(f"Plex {method} metadata failed with HTTP {error.code}") from error
        except (URLError, TimeoutError) as error:
            raise PlexConnectionError(f"Plex {method} metadata connection failed") from error

    def update_movie_metadata(
        self,
        target: Path,
        *,
        title: Optional[str] = None,
        summary: Optional[str] = None,
        poster: Optional[tuple[bytes, str]] = None,
        wait_for_index: bool = False,
    ) -> None:
        section = self._resolve_section_for_path(target, require_unique=True)
        if not section:
            raise PlexError(f"No Plex library section contains the file: {target}")
        if section.get("type") != "movie":
            raise PlexError("Metadata edits require a movie or Other Videos section")
        section_key = str(section.get("key", ""))
        if not section_key.isascii() or not section_key.isdigit():
            raise PlexError("Plex returned an invalid library section key")

        section_path = f"/library/sections/{section_key}/all"
        target_path = str(target.resolve())
        attempts = 5 if wait_for_index else 1
        for attempt in range(attempts):
            if attempt:
                time.sleep(2)
            key = self._find_movie_by_path(section_path, target_path)
            if key is not None:
                break
        else:
            raise PlexError(f"Plex has not indexed the exact file: {target}")

        fields = {}
        for name, value in (("title", title), ("summary", summary)):
            if value is not None:
                fields[f"{name}.value"] = value
                fields[f"{name}.locked"] = "1"
        if fields:
            params = urlencode({"type": "1", "id": key, **fields})
            self._write_metadata(f"{section_path}?{params}", "PUT")
        if poster is not None:
            data, content_type = poster
            self._write_metadata(
                f"/library/metadata/{key}/posters",
                "POST",
                data=data,
                content_type=content_type,
            )

    def scan_path(self, target: Path) -> dict:
        """Trigger partial scan on library section containing target.

        Args:
            target: Filesystem path to scan.

        Returns:
            Dict with 'success', 'section', and 'message' keys.
        """
        section = self._resolve_section_for_path(target)
        if not section:
            return {
                "success": False,
                "section": None,
                "message": f"No library section found for: {target}",
            }

        key = section["key"]
        title = section["title"]
        target_resolved = str(target.resolve())

        # Partial scan: pass the specific path (URL-encoded for spaces etc.)
        encoded_path = quote(target_resolved, safe="")
        path = f"/library/sections/{key}/refresh?path={encoded_path}"
        try:
            self._api_get(path)
            return {
                "success": True,
                "section": {"key": key, "title": title},
                "message": f"Triggered partial scan: {title} (section {key}) -> {target}",
            }
        except PlexError as e:
            return {
                "success": False,
                "section": {"key": key, "title": title},
                "message": str(e),
            }

    def scan_sections(self, keys: list[int]) -> dict[int, dict]:
        """Trigger full scan on specified section keys.

        Args:
            keys: List of section keys to scan.

        Returns:
            Dict mapping section key to result dict with 'success' and 'message'.
        """
        valid_keys = {int(s["key"]) for s in self._get_sections()}
        results = {}

        for key in keys:
            if key not in valid_keys:
                results[key] = {
                    "success": False,
                    "message": f"Section {key} does not exist",
                }
                continue

            title = next(
                (s["title"] for s in self._get_sections() if int(s["key"]) == key),
                f"section {key}",
            )
            try:
                self._api_get(f"/library/sections/{key}/refresh")
                results[key] = {
                    "success": True,
                    "message": f"Triggered scan: {title} (section {key})",
                }
            except PlexError as e:
                results[key] = {
                    "success": False,
                    "message": str(e),
                }

        return results

    def list_sections(self) -> list[dict]:
        """Get all library sections.

        Returns:
            List of section dicts with key, type, title, and locations.
        """
        sections = []
        for section in self._get_sections():
            locs = [loc["path"] for loc in section.get("Location", [])]
            sections.append(
                {
                    "key": section["key"],
                    "type": section["type"],
                    "title": section["title"],
                    "locations": locs,
                }
            )
        return sections
