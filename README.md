# Wedding Radar MVP
Responsive local-first web app for discovering public indexed wedding photography service enquiries. No paid API required by the code. Search engines can rate-limit or return no results.

## Run on Mac / Windows / Linux
Install Docker Desktop, open a terminal in this folder, run `docker compose up --build`, then visit http://localhost:8000. SearXNG is internal to Docker. Search requests use its JSON interface. No fake data is included.

## Phone and remote access
Default binding is localhost only for safety. The app has no authentication and should NOT be exposed directly to the public internet. To use from your own phone/PC remotely, install Tailscale on the host and devices and use Tailscale Serve with `tailscale serve --bg http://127.0.0.1:8000` (check current CLI syntax for your version). Open the private HTTPS URL printed by the CLI. The host must remain running. Public multi-user hosting needs authentication, per-user data isolation, HTTPS and rate limits before deployment.

## Notifications
Set `NTFY_URL` in `.env` to an authorised ntfy topic endpoint, ideally on your own protected instance. Subscribe to the same topic using the ntfy mobile app. Do not use a guessable public topic. Restart Docker. Saved watches run on startup and every 24 hours by default; notifications contain counts, not personal identities. Failed notifications are retried on the next scan. No notifications are sent unless configured.

## Limits
Searches web, Reddit, Instagram, Facebook, forums, wedding marketplaces and matrimonial websites through search indexes only. No authenticated scraping, no private account or tagged-person harvesting, no platform partnerships, no automatic messaging. Explicit photography request wording, city and date hints must occur in the snippet; this is a conservative English-only heuristic, not verification of the original page or customer availability. Some relevant results will be missed and false positives remain possible. Date hints may refer to something other than the wedding. Open the source manually. Canonical URL deduplication only; cross-post deduplication and multilingual AI extraction are future work. Local storage persists via SQLite. No payment integration.

## Tests
`python -m pip install -r requirements.txt pytest` then `python -m pytest -q`. Tests use synthetic search responses and check app routes; they do not prove live provider coverage.
