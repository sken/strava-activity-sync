# strava-activity-sync

Flask app on Vercel that receives Strava webhook events for new activities,
fetches each activity from the Strava API and triggers a GitHub Actions
workflow via `repository_dispatch` with a compact payload (name, distance,
sport type, start date, average speed, decoded route).

## Endpoints

| Path | Purpose |
|---|---|
| `GET/POST /strava_webhook` | Strava webhook (subscription validation + events) |
| `GET /health` | Checks Redis, Strava tokens and the webhook subscription (503 if anything is broken) |
| `GET /auth?key=ADMIN_KEY` | (Re)connect your Strava account; stores fresh tokens in Redis |
| `GET /sync?key=ADMIN_KEY&id=ACTIVITY_ID` | Manually send one activity to GitHub (backfill after an outage; send one at a time so the workflow pushes don't collide) |
| `GET /subscribe?key=ADMIN_KEY` | Creates the Strava webhook subscription for this deployment |

## Environment variables

| Name | Notes |
|---|---|
| `REDIS_URL` | Redis used to store the rotating Strava tokens |
| `STRAVA_CLIENT_ID`, `STRAVA_CLIENT_SECRET` | From strava.com/settings/api |
| `STRAVA_VERIFY_TOKEN` | Any secret string, used for webhook validation |
| `STRAVA_INITIAL_ACCESS_TOKEN`, `STRAVA_INITIAL_REFRESH_TOKEN` | Fallback only, when Redis has no tokens |
| `ADMIN_KEY` | Optional; protects `/auth` and `/subscribe` (defaults to `STRAVA_VERIFY_TOKEN`) |
| `STRAVA_ATHLETE_ID` | Optional; only accept events / logins from this athlete |
| `GITHUB_TOKEN`, `GITHUB_REPO_OWNER`, `GITHUB_REPO_NAME`, `GITHUB_EVENT_TYPE` | Target of the `repository_dispatch` |

## Recovering after an outage

1. Make sure the production URL is public (Vercel → Deployment Protection → Standard).
2. Open `/health`.
3. `tokens` broken → open `/auth?key=...` and approve. The Strava app's
   *Authorization Callback Domain* must be the deployment's domain
   (e.g. `strava-activity-sync.vercel.app`).
4. `subscription: missing` → open `/subscribe?key=...`.
5. `redis` broken → reconnect a Redis database in Vercel and update `REDIS_URL`.

## Running locally

```bash
pip install -r requirements.txt
python api/index.py   # http://localhost:5000
```
