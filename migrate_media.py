#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "requests",
#   "python-dotenv",
# ]
# ///
"""
Slack → Pumble media migration script.

For each Pumble message that contains a Slack private file URL
(https://files.slack.com/files-pri/…), this script:
  1. Downloads the file from Slack in memory (no disk writes).
  2. Uploads it to Pumble via the 3-step SDK upload flow.
  3. Posts a threaded reply to the original message with the file attached.
  4. Records the (message_id, url) pair in a local log so re-runs are safe.

Requirements:
    uv (https://docs.astral.sh/uv/) — no pip install needed.

Usage:
    Set SLACK_TOKEN and PUMBLE_API_KEY below (or via env vars), then run:
        ./migrate_media.py
    or:
        uv run migrate_media.py
"""

import base64
import io
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path
from typing import cast

import requests
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Configuration – edit here or set environment variables
# ---------------------------------------------------------------------------
SLACK_TOKEN: str = os.getenv("SLACK_TOKEN", "xoxp-YOUR-SLACK-TOKEN")
PUMBLE_API_KEY: str = os.getenv("PUMBLE_API_KEY", "YOUR-PUMBLE-API-KEY")
# Session token from the Pumble web app (required for file uploads).
# Get it from browser DevTools → any request to api-ga.pumble.com → "authToken" header.
PUMBLE_SESSION_TOKEN: str = os.getenv("PUMBLE_SESSION_TOKEN", "")

# How many messages to fetch per page (max Pumble supports is 50)
PAGE_SIZE: int = 50

# Delay between API calls in seconds to respect rate limits
RATE_LIMIT_DELAY: float = 0.2

# Local file that tracks already-processed (message_id, slack_url) pairs
PROCESSED_LOG: Path = Path("processed_files.log")

# ---------------------------------------------------------------------------
# API base URLs (sourced from the official Pumble Node SDK constants)
# ---------------------------------------------------------------------------
PUMBLE_ADDON_BASE = "https://pumble-api-keys.addons.marketplace.cake.com"
PUMBLE_API_BASE = "https://api-ga.pumble.com"       # main REST API
PUMBLE_FILES_BASE = "https://files.pumble.com"       # binary upload endpoint


def _decode_jwt_payload(token: str) -> dict[str, object]:
    """Decode the payload section of a JWT without verifying the signature."""
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    padding = "=" * (4 - len(parts[1]) % 4)
    try:
        return cast(dict[str, object], json.loads(base64.urlsafe_b64decode(parts[1] + padding)))
    except Exception:
        return {}


# Extract workspace and user IDs from the session JWT so we can build the
# correct upload endpoint paths:
# /workspaces/{workspaceId}/workspaceUsers/{workspaceUserId}/files/...
_jwt_payload = _decode_jwt_payload(PUMBLE_SESSION_TOKEN)
PUMBLE_WORKSPACE_ID: str = str(_jwt_payload.get("workspace", ""))
PUMBLE_WORKSPACE_USER_ID: str = str(_jwt_payload.get("workspaceUser", ""))

# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------
SLACK_HEADERS = {"Authorization": f"Bearer {SLACK_TOKEN}"}

# The addon service uses "ApiKey" header for authentication.
PUMBLE_ADDON_HEADERS = {
    "ApiKey": PUMBLE_API_KEY,
    "Content-Type": "application/json",
}

# The main Pumble API (used for the 3-step file upload) uses "authToken" header.
PUMBLE_API_HEADERS = {
    "authToken": PUMBLE_SESSION_TOKEN,
    "Content-Type": "application/json",
} if PUMBLE_SESSION_TOKEN else {
    "ApiKey": PUMBLE_API_KEY,
    "Content-Type": "application/json",
}

# ---------------------------------------------------------------------------
# Regex: matches Slack private file URLs embedded in message text
# ---------------------------------------------------------------------------
SLACK_FILE_RE = re.compile(
    r"https://files\.slack\.com/files-pri/[^\s<>\"')]+",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


# ===========================================================================
# Processed-log helpers
# ===========================================================================

def load_processed() -> set[str]:
    """Return the set of 'message_id::url' keys that were already handled."""
    if PROCESSED_LOG.exists():
        return set(PROCESSED_LOG.read_text(encoding="utf-8").splitlines())
    return set()


def mark_processed(key: str) -> None:
    """Append a key to the processed log."""
    with PROCESSED_LOG.open("a", encoding="utf-8") as fh:
        fh.write(key + "\n")


# ===========================================================================
# Pumble – channel & message helpers
# ===========================================================================

def pumble_list_channels() -> list[dict[str, object]]:
    """
    GET /listChannels
    Returns a list of channel wrapper objects:
        [{"channel": {"id": ..., "name": ..., ...}, "users": [...]}, ...]
    """
    resp = requests.get(
        f"{PUMBLE_ADDON_BASE}/listChannels",
        headers=PUMBLE_ADDON_HEADERS,
        timeout=30,
    )
    resp.raise_for_status()
    return cast(list[dict[str, object]], resp.json())


def pumble_list_messages(
    channel_id: str,
    cursor: str | None = None,
    limit: int = PAGE_SIZE,
) -> list[dict[str, object]]:
    """
    GET /listMessages
    Returns messages BEFORE the given cursor (newest → oldest).
    When cursor is None the most recent messages are returned.
    """
    params: dict = {
        "channelId": channel_id,
        "limit": limit,
        "strategy": "BEFORE",
    }
    if cursor is not None:
        params["cursor"] = cursor

    resp = requests.get(
        f"{PUMBLE_ADDON_BASE}/listMessages",
        headers=PUMBLE_ADDON_HEADERS,
        params=params,
        timeout=30,
    )
    resp.raise_for_status()
    data = cast(dict[str, object] | list[dict[str, object]], resp.json())
    if isinstance(data, dict):
        return cast(list[dict[str, object]], data.get("messages", []))
    return data


# ===========================================================================
# Slack – file download
# ===========================================================================

def slack_download(url: str) -> tuple[bytes, str, str]:
    """
    Download a private Slack file.
    Returns (raw_bytes, filename, content_type).
    The 'Authorization: Bearer xoxp-…' header is required.
    """
    resp = requests.get(url, headers=SLACK_HEADERS, timeout=60)
    resp.raise_for_status()

    content_type = resp.headers.get("Content-Type", "application/octet-stream")
    # Content-Disposition often carries the real filename; fall back to URL path
    cd = resp.headers.get("Content-Disposition", "")
    fname_match = re.search(r'filename="?([^";]+)"?', cd)
    if fname_match:
        filename = fname_match.group(1).strip()
    else:
        filename = url.split("?")[0].rsplit("/", 1)[-1] or "file"

    return resp.content, filename, content_type


# ===========================================================================
# Pumble – 3-step file upload
#
# This mirrors the flow in the official Pumble Node SDK:
#   pumble-sdk/src/api/v1/FilesApiClientV1.ts
#   pumble-sdk/src/api/v1/FileuploadApiClientV1.ts
#
# Step 1: POST /v1/files/upload/token  → upload token + remote product token
# Step 2: POST https://files.pumble.com/upload/files  → internal file ref
# Step 3: POST /v1/files/upload/complete  → Pumble File object with .id
#
# NOTE: The API-key addon service (pumble-api-keys.addons.marketplace.cake.com)
# does not expose file-upload endpoints in its Swagger docs.  We therefore call
# the main Pumble REST API (api-ga.pumble.com) directly.  Pass your API key in
# the same "ApiKey" header; if your workspace setup does not allow this, you
# will receive a 401/403 and the upload step will be skipped – a fallback text
# reply is posted instead.
# ===========================================================================

def _step1_get_upload_token(filename: str, file_size: int) -> dict[str, object]:
    """Request a short-lived upload token from the main Pumble API."""
    resp = requests.post(
        f"{PUMBLE_API_BASE}/workspaces/{PUMBLE_WORKSPACE_ID}/workspaceUsers/{PUMBLE_WORKSPACE_USER_ID}/files/getUploadToken",
        headers=PUMBLE_API_HEADERS,
        json={"filename": filename, "length": file_size},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()  # {"token": "...", "remoteProductToken": "..."}


def _step2_upload_binary(
    file_bytes: bytes,
    filename: str,
    content_type: str,
    upload_token: dict[str, object],
) -> dict[str, object]:
    """
    Upload the raw bytes to files.pumble.com.
    Uses multipart form-data; authentication is via the upload token, NOT the API key.
    """
    raw_token = upload_token.get("token")
    upload_headers: dict[str, str] = {"authtoken": str(raw_token) if raw_token is not None else ""}
    rpt = upload_token.get("remoteProductToken")
    if isinstance(rpt, str):
        upload_headers["Remote-Product-Token"] = rpt

    resp = requests.post(
        f"{PUMBLE_FILES_BASE}/upload/files",
        headers=upload_headers,
        files={"file": (filename, io.BytesIO(file_bytes), content_type)},
        timeout=600,
    )
    resp.raise_for_status()
    return resp.json()  # internal file reference passed to step 3


def _step3_complete_upload(upload_result: dict[str, object]) -> dict[str, object]:
    """Finalise the upload to obtain a permanent Pumble file ID."""
    resp = requests.post(
        f"{PUMBLE_API_BASE}/workspaces/{PUMBLE_WORKSPACE_ID}/workspaceUsers/{PUMBLE_WORKSPACE_USER_ID}/files/completeUpload",
        headers=PUMBLE_API_HEADERS,
        json=upload_result,
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()  # {"id": "<pumble_file_id>", ...}


def pumble_upload_file(
    file_bytes: bytes,
    filename: str,
    content_type: str,
) -> dict[str, object]:
    """
    Full 3-step upload.  Returns the complete Pumble file object (contains id, path, etc.).
    Raises requests.HTTPError on failure.
    """
    log.info("  [upload 1/3] requesting upload token for '%s' (%d bytes)", filename, len(file_bytes))
    token_data = _step1_get_upload_token(filename, len(file_bytes))
    time.sleep(RATE_LIMIT_DELAY)

    log.info("  [upload 2/3] transferring binary to files.pumble.com")
    upload_result = _step2_upload_binary(file_bytes, filename, content_type, token_data)
    time.sleep(RATE_LIMIT_DELAY)

    log.info("  [upload 3/3] completing upload")
    file_obj = _step3_complete_upload(upload_result)
    file_id: str = str(file_obj.get("id", ""))
    log.info("  ✓ file uploaded, pumble_file_id=%s  full_obj=%s", file_id, file_obj)
    return file_obj


# ===========================================================================
# Pumble – post threaded reply
# ===========================================================================

def pumble_fetch_thread_replies(
    channel_id: str,
    root_message_id: str,
    cursor: str | None = None,
    limit: int = PAGE_SIZE,
) -> list[dict[str, object]]:
    """
    GET /fetchThreadReplies
    Returns a bare list of reply message objects for the given thread root.
    """
    params: dict[str, str | int] = {
        "rootMessageId": root_message_id,
        "channelId": channel_id,
        "limit": limit,
        "strategy": "AFTER",
    }
    if cursor is not None:
        params["cursor"] = cursor

    resp = requests.get(
        f"{PUMBLE_ADDON_BASE}/fetchThreadReplies",
        headers=PUMBLE_ADDON_HEADERS,
        params=params,
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, list):
        return data
    return data.get("messages", [])


def pumble_send_reply(
    channel_id: str,
    message_id: str,
    text: str,
    file_obj: dict[str, object] | None = None,
) -> dict[str, object]:
    """
    Post a threaded reply, optionally with a file attachment.

    Primary strategy (requires session token):
      POST /workspaces/{wsId}/workspaceUsers/{userId}/drafts
      Files are bare ID strings: {"files": ["fileId"], "parentId": message_id, ...}
      This is how the Pumble web app sends messages with attachments.

    Fallback (addon, text-only):
      POST /sendReply  body: {channelId, messageId, text}
    """
    file_id: str | None = str(file_obj["id"]) if file_obj and "id" in file_obj else None

    if PUMBLE_SESSION_TOKEN:
        # Web-app send endpoint: POST .../channels/{chId}/workspaceUsers/{wuId}/messages/{threadRootId}
        # This is how the Pumble web app actually posts replies with files.
        p_local_id = secrets.token_hex(12)
        msg_payload: dict[str, object] = {
            "text": text,
            "blocks": None,
            "files": [file_id] if file_id else [],
            "pLocalId": p_local_id,
            "retryNum": 0,
            "alsoSendToChannel": False,
            "quoteId": None,
        }
        msg_url = (
            f"{PUMBLE_API_BASE}/workspaces/{PUMBLE_WORKSPACE_ID}"
            f"/channels/{channel_id}"
            f"/workspaceUsers/{PUMBLE_WORKSPACE_USER_ID}"
            f"/messages/{message_id}"
        )
        log.debug("  send payload: %s", msg_payload)
        resp = requests.post(msg_url, headers=PUMBLE_API_HEADERS, json=msg_payload, timeout=30)
        log.debug("  send response (%s): %s", resp.status_code, resp.text[:500])
        if resp.ok:
            return cast(dict[str, object], resp.json())
        log.warning("  send failed (%s), falling back to addon (text-only)", resp.status_code)

    # Fallback: addon service (text only, no file attachment support)
    addon_payload: dict[str, object] = {
        "channelId": channel_id,
        "messageId": message_id,
        "text": text,
    }
    log.debug("  addon sendReply payload: %s", addon_payload)
    resp = requests.post(
        f"{PUMBLE_ADDON_BASE}/sendReply",
        headers=PUMBLE_ADDON_HEADERS,
        json=addon_payload,
        timeout=30,
    )
    log.debug("  addon sendReply response (%s): %s", resp.status_code, resp.text[:500])
    resp.raise_for_status()
    return cast(dict[str, object], resp.json())


# ===========================================================================
# Core migration logic
# ===========================================================================

def _extract_slack_items(message: dict[str, object]) -> list[tuple[str, str]]:
    """
    Return a list of (url, filename) pairs for every Slack file found in the message.

    Pumble stores Slack-imported files in attachments[].author_link with the
    filename (plus a suffix) in attachments[].author_name.  We also scan the
    text field as a fallback for any inline URLs.
    """
    items: list[tuple[str, str]] = []

    attachments = message.get("attachments")
    if isinstance(attachments, list):
        for att in cast(list[object], attachments):
            if not isinstance(att, dict):
                continue
            att_typed = cast(dict[str, object], att)
            link = att_typed.get("author_link")
            if not isinstance(link, str):
                continue
            if "files.slack.com/files-pri/" not in link:
                continue
            name_raw = att_typed.get("author_name")
            if isinstance(name_raw, str):
                filename = name_raw.replace(" - Imported from Slack (Click to view)", "").strip()
            else:
                filename = link.split("?")[0].rsplit("/", 1)[-1] or "file"
            items.append((link, filename))

    # Fallback: plain-text URLs in the message body
    text = str(message.get("text", ""))
    for url in cast(list[str], SLACK_FILE_RE.findall(text)):
        filename = url.split("?")[0].rsplit("/", 1)[-1] or "file"
        items.append((url, filename))

    return items


def process_message(
    channel_id: str,
    message: dict[str, object],
    processed: set[str],
) -> None:
    """Find every Slack file in a message and migrate it."""
    msg_id: str = str(message.get("id", ""))
    slack_items = _extract_slack_items(message)

    if not slack_items:
        return

    # Fix 1: if this message is itself a thread reply, target the root so our
    # reply lands in the same thread rather than starting a new one.
    thread_reply_info = message.get("threadReplyInfo")
    if isinstance(thread_reply_info, dict):
        root_id = cast(dict[str, object], thread_reply_info).get("rootId")
        reply_target_id: str = root_id if isinstance(root_id, str) else msg_id
    else:
        reply_target_id = msg_id

    for url, filename in slack_items:
        log_key = f"{msg_id}::{url}"
        if log_key in processed:
            log.info("  skip (already done): %s", url)
            continue

        log.info("Processing  msg=%s  url=%s", msg_id, url)

        # --- 1. Download from Slack ----------------------------------------
        try:
            file_bytes, filename, content_type = slack_download(url)
            log.info("  downloaded %d bytes  name=%s  type=%s", len(file_bytes), filename, content_type)
        except requests.HTTPError as exc:
            log.error("  FAILED to download from Slack: %s", exc)
            # Don't mark as processed – allow retry after fixing auth
            time.sleep(RATE_LIMIT_DELAY)
            continue

        time.sleep(RATE_LIMIT_DELAY)

        # --- 2. Upload to Pumble --------------------------------------------
        pumble_file_obj: dict[str, object] | None = None
        try:
            pumble_file_obj = pumble_upload_file(file_bytes, filename, content_type)
        except (requests.HTTPError, requests.ConnectionError) as exc:
            status = exc.response.status_code if isinstance(exc, requests.HTTPError) and exc.response is not None else "connection"
            log.warning(
                "  Upload to Pumble failed (%s). "
                "Falling back to text-only reply.  Detail: %s",
                status, exc,
            )

        time.sleep(RATE_LIMIT_DELAY)

        # --- 3. Post reply ---------------------------------------------------
        if pumble_file_obj:
            reply_text = f"Migrated attachment: {filename}"
        else:
            # Fallback: post a text reply so the migration is still trackable
            reply_text = (
                f"⚠️ File could not be re-uploaded automatically.\n"
                f"Original Slack link: {url}"
            )

        try:
            _ = pumble_send_reply(
                channel_id=channel_id,
                message_id=reply_target_id,
                text=reply_text,
                file_obj=pumble_file_obj,
            )
            log.info("  ✓ reply posted to thread of msg=%s", reply_target_id)
        except requests.HTTPError as exc:
            log.error("  FAILED to post reply: %s", exc)
            time.sleep(RATE_LIMIT_DELAY)
            continue

        mark_processed(log_key)
        processed.add(log_key)
        time.sleep(RATE_LIMIT_DELAY)


def _migrate_thread(
    channel_id: str,
    root_msg: dict[str, object],
    processed: set[str],
) -> None:
    """Paginate through all replies of a thread root and process each one."""
    root_id_raw = root_msg.get("id")
    if not isinstance(root_id_raw, str):
        return
    root_id = root_id_raw

    cursor: str | None = None
    while True:
        replies = pumble_fetch_thread_replies(channel_id, root_id, cursor=cursor)
        if not replies:
            break
        for reply in replies:
            process_message(channel_id, reply, processed)
        if len(replies) < PAGE_SIZE:
            break
        last_id = replies[-1].get("id")
        cursor = last_id if isinstance(last_id, str) else None
        if not cursor:
            break
        time.sleep(RATE_LIMIT_DELAY)


def migrate_channel(channel_info: dict[str, object], processed: set[str]) -> None:
    """Paginate through all messages in one channel and migrate files."""
    channel_raw = channel_info.get("channel")
    channel: dict[str, object] = cast(dict[str, object], channel_raw) if isinstance(channel_raw, dict) else channel_info
    channel_id_raw = channel.get("id")
    if not isinstance(channel_id_raw, str):
        log.warning("Skipping channel with missing id: %s", channel_info)
        return
    channel_id = channel_id_raw
    channel_name_raw = channel.get("name")
    channel_name = channel_name_raw if isinstance(channel_name_raw, str) and channel_name_raw else f"[DM {channel_id}]"
    log.info("=== Channel: %s (%s) ===", channel_name, channel_id)

    cursor: str | None = None
    page = 0

    while True:
        page += 1
        messages = pumble_list_messages(channel_id, cursor=cursor)

        if not messages:
            break

        log.info("  page %d: %d messages", page, len(messages))

        for msg in messages:
            process_message(channel_id, msg, processed)
            # If this root message has thread replies, scan those too —
            # unless we already completed a full scan of this thread.
            if msg.get("threadRootInfo") is not None:
                root_id = msg.get("id")
                thread_done_key = f"{root_id}::thread_scanned"
                if thread_done_key in processed:
                    continue
                try:
                    _migrate_thread(channel_id, msg, processed)
                    mark_processed(thread_done_key)
                    processed.add(thread_done_key)
                except requests.HTTPError as exc:
                    log.warning("  Could not fetch thread replies for msg=%s: %s", root_id, exc)

        # Pumble pagination: pass the ID of the oldest message in this page
        # as the cursor to get the next (older) page.
        if len(messages) < PAGE_SIZE:
            break  # last page

        last_id = messages[-1].get("id")
        cursor = last_id if isinstance(last_id, str) else None
        if not cursor:
            break

        time.sleep(RATE_LIMIT_DELAY)


# ===========================================================================
# Entry point
# ===========================================================================

def main() -> None:
    if SLACK_TOKEN.startswith("xoxp-YOUR"):
        log.error("Set SLACK_TOKEN before running (env var or edit the script).")
        raise SystemExit(1)
    if PUMBLE_API_KEY.startswith("YOUR"):
        log.error("Set PUMBLE_API_KEY before running (env var or edit the script).")
        raise SystemExit(1)

    processed = load_processed()
    log.info("Loaded %d already-processed entries from %s", len(processed), PROCESSED_LOG)

    channels = pumble_list_channels()
    log.info("Found %d channels/DMs in workspace", len(channels))

    for ch in channels:
        try:
            migrate_channel(ch, processed)
        except requests.HTTPError as exc:
            ch_id = ch.get("channel", ch).get("id", "?")
            log.error("Skipping channel %s due to error: %s", ch_id, exc)
        time.sleep(RATE_LIMIT_DELAY)

    log.info("Migration finished.")


if __name__ == "__main__":
    main()
