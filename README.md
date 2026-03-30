# slack-to-pumble

Migrate media files from Slack to Pumble after a workspace import.

When you import a Slack workspace into Pumble, message history is preserved but private file attachments (`files.slack.com/files-pri/...`) remain hosted on Slack and will eventually become inaccessible. This script re-downloads those files from Slack and re-uploads them to Pumble as threaded replies on the original messages.

## Features

- Scans all Pumble channels and DMs for Slack file URLs
- Downloads files from Slack using your user token
- Uploads to Pumble via the 3-step SDK upload flow (get token, upload binary, complete)
- Posts threaded replies with the re-uploaded file attached
- Idempotent: tracks processed files in a local log so re-runs skip already-migrated files
- Handles thread replies (scans thread children, replies to the correct root)
- Rate-limit-aware with configurable delays

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (dependencies are declared inline via PEP 723 -- no `pip install` needed)

## Setup

1. Copy the example env file and fill in your tokens:

   ```sh
   cp .env.example .env
   ```

2. Get your **Slack user token** (`xoxp-...`) with `files:read` scope from [Slack API](https://api.slack.com/apps).

3. Get your **Pumble API key** from the Pumble Marketplace addon settings.

4. (Optional) For file upload support, get your **Pumble session token** from browser DevTools: open any request to `api-ga.pumble.com` and copy the `authToken` header value. Without this, the script falls back to text-only replies.

## Usage

```sh
# With uv (recommended -- dependencies auto-install)
./migrate_media.py

# Or explicitly
uv run migrate_media.py
```

Progress is logged to stdout. Already-processed files are tracked in `processed_files.log` so you can safely re-run the script if it's interrupted.

## How it works

1. Lists all channels/DMs via the Pumble addon API
2. Paginates through every message looking for `files.slack.com/files-pri/` URLs
3. For each URL found:
   - Downloads the file from Slack (using Bearer token auth)
   - Uploads to Pumble via the 3-step flow (upload token -> binary upload -> complete)
   - Posts a threaded reply with the file attached
4. If upload fails, posts a text-only fallback reply with the original Slack URL
5. Records each processed file so re-runs are safe

## Disclaimer

This is an unofficial tool, not affiliated with or endorsed by Slack or Pumble. The file upload feature uses undocumented Pumble internal APIs (reverse-engineered from the Pumble SDK source) and a session token extracted from browser DevTools. This may not comply with Pumble's Terms of Service. Use at your own risk and verify compliance with both platforms' terms before running.

Without the session token, the script uses only the official Pumble addon API and falls back to text-only replies (no file re-uploads).

## License

MIT
