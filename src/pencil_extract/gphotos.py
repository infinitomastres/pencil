"""Upload staged photos into a Google Photos album via the Library API.

Uses the `photoslibrary.appendonly` scope, which still allows uploads and
app-created albums after Google's 2025 API restrictions. Uploaded photo IDs
are recorded in `.state/google_photos.json` so re-runs only send new ones.
"""

from __future__ import annotations

import json
import mimetypes
import time
from pathlib import Path
from typing import Any

from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from pencil_extract import photo_dates, photos
from pencil_extract.config import ConfigError
from pencil_extract.paths import (
    GPHOTOS_CLIENT_FILE,
    GPHOTOS_STATE_FILE,
    GPHOTOS_TOKEN_FILE,
    STATE_DIR,
)

SCOPES = ["https://www.googleapis.com/auth/photoslibrary.appendonly"]
API = "https://photoslibrary.googleapis.com/v1"
ALBUM_TITLE = "Pencil – school photos"
BATCH_SIZE = 50  # mediaItems:batchCreate limit
MAX_DESCRIPTION = 1000


def upload(limit: int | None = None, dry_run: bool = False) -> None:
    state = _load_state()
    uploaded: dict[str, str] = state["uploaded"]

    pending = [
        (media, record) for media, record in photos.iter_staged()
        if str(record.get("id") or media.stem) not in uploaded
    ]
    pending.sort(key=lambda item: _sort_key(item[1]))
    if limit is not None:
        pending = pending[:limit]

    print(f"{len(pending)} photo(s) to upload; {len(uploaded)} already in Google Photos.")
    if dry_run or not pending:
        return

    session = _session()
    if not state["album_id"]:
        state["album_id"] = _create_album(session)
        _save_state(state)
        print(f'Created album "{ALBUM_TITLE}".')

    done = failed = 0
    for start in range(0, len(pending), BATCH_SIZE):
        batch = pending[start:start + BATCH_SIZE]
        tokens: list[tuple[str, str, dict[str, Any]]] = []
        for media, record in batch:
            photo_id = str(record.get("id") or media.stem)
            try:
                token = _upload_bytes(session, media)
            except Exception as exc:
                print(f"  {photo_id}: upload failed — {exc}")
                failed += 1
                continue
            tokens.append((photo_id, token, _new_item(media, record, token)))

        if not tokens:
            continue
        results = _batch_create(session, state["album_id"], [t[2] for t in tokens])
        by_token = {r.get("uploadToken"): r for r in results}
        for photo_id, token, _ in tokens:
            item = by_token.get(token, {}).get("mediaItem")
            if item and item.get("id"):
                uploaded[photo_id] = item["id"]
                done += 1
            else:
                status = by_token.get(token, {}).get("status", {})
                print(f"  {photo_id}: not created — {status.get('message', 'no result')}")
                failed += 1
        _save_state(state)
        print(f"  {done}/{len(pending)} uploaded")

    print(f"Done: {done} uploaded, {failed} failed (failures retry on the next run).")


def _sort_key(record: dict[str, Any]) -> float:
    when = photo_dates.upload_time(str(record.get("url") or ""))
    return when.timestamp() if when else 0.0


def _new_item(media: Path, record: dict[str, Any], token: str) -> dict[str, Any]:
    item: dict[str, Any] = {
        "simpleMediaItem": {"uploadToken": token, "fileName": media.name},
    }
    caption = str(record.get("caption") or "").strip()
    if caption:
        item["description"] = caption[:MAX_DESCRIPTION]
    return item


def _session() -> AuthorizedSession:
    creds: Credentials | None = None
    if GPHOTOS_TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(GPHOTOS_TOKEN_FILE), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    elif not creds or not creds.valid:
        if not GPHOTOS_CLIENT_FILE.exists():
            raise ConfigError(
                f"Google OAuth client not found at {GPHOTOS_CLIENT_FILE}. "
                "See README → Google Photos for the one-time setup."
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(GPHOTOS_CLIENT_FILE), SCOPES)
        creds = flow.run_local_server(port=0)
    GPHOTOS_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    GPHOTOS_TOKEN_FILE.write_text(creds.to_json())
    GPHOTOS_TOKEN_FILE.chmod(0o600)
    return AuthorizedSession(creds)


def _request(session: AuthorizedSession, method: str, url: str, **kwargs: Any):
    for attempt in range(5):
        resp = session.request(method, url, timeout=120, **kwargs)
        if resp.status_code != 429 and resp.status_code < 500:
            resp.raise_for_status()
            return resp
        time.sleep(2 ** attempt)
    resp.raise_for_status()
    return resp


def _create_album(session: AuthorizedSession) -> str:
    resp = _request(session, "POST", f"{API}/albums", json={"album": {"title": ALBUM_TITLE}})
    return resp.json()["id"]


def _upload_bytes(session: AuthorizedSession, media: Path) -> str:
    mime = mimetypes.guess_type(media.name)[0] or "application/octet-stream"
    resp = _request(
        session, "POST", f"{API}/uploads",
        data=media.read_bytes(),
        headers={
            "Content-type": "application/octet-stream",
            "X-Goog-Upload-Content-Type": mime,
            "X-Goog-Upload-Protocol": "raw",
        },
    )
    return resp.text


def _batch_create(
    session: AuthorizedSession, album_id: str, items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    resp = _request(
        session, "POST", f"{API}/mediaItems:batchCreate",
        json={"albumId": album_id, "newMediaItems": items},
    )
    return resp.json().get("newMediaItemResults", [])


def _load_state() -> dict[str, Any]:
    if GPHOTOS_STATE_FILE.exists():
        raw = json.loads(GPHOTOS_STATE_FILE.read_text())
        return {"album_id": raw.get("album_id"), "uploaded": raw.get("uploaded", {})}
    return {"album_id": None, "uploaded": {}}


def _save_state(state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"album_id": state["album_id"], "uploaded": dict(sorted(state["uploaded"].items()))}
    GPHOTOS_STATE_FILE.write_text(json.dumps(payload, indent=2) + "\n")
