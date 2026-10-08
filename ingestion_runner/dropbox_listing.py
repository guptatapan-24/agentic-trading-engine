"""The one place that touches DropboxAcquirer internals.

`nfo_pipeline` is a snapshot we must not edit and it has no read-only listing call, so this subclass exposes one
public `list_sessions()` on top of the package's `_token()` and `_list()`. Nothing else may call those two names;
`runner_tests/test_loops_cli_guards.py` fails loudly if the package renames them.
"""
from __future__ import annotations

from datetime import date

from nfo_pipeline.acquire import DropboxAcquirer, daily_session


class ListingDropboxAcquirer(DropboxAcquirer):
    def list_sessions(self) -> dict[date, dict]:
        """{session date: Dropbox entry} for every GFDLNFO_CONTRACT_DDMMYYYY.zip. Dates come from file names.

        Read-only: one token call and the folder listing, no download.
        """
        link = self._need("GDF_DROPBOX_SHARED_LINK")
        headers = {"Authorization": f"Bearer {self._token()}"}
        sessions: dict[date, dict] = {}
        for entry in self._list(headers, link):
            session = daily_session(entry["name"])
            if session is not None:
                sessions[session] = entry
        return sessions
