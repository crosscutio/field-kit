# Hosting match-bot at matchbot.healthcampaigns.org

The Community Geocoder (match-bot) runs as a hosted web app at
https://matchbot.healthcampaigns.org, deployed by Matt Berg (ICR) in early November
2026. This page records how that deployment looks, what match-bot needs from it, and
what is still open.

- match-bot code: `crosscutio/field-kit`, folder `match-bot/` (MIT licence)
- ICR code referenced below: `recodelabs/icr`
- The questions about writing coordinates back to the ICR are in `ICR_WRITE_BACK.md`.

## 1. The deployment

Seen from outside on 2026-11-04 (the deployment files themselves are not in either
repo yet):

| What | How it's set up |
|---|---|
| Address | `matchbot.healthcampaigns.org`, its own subdomain (no path under healthcampaigns.org) |
| Server | The ICR's GCP VM `icr-hapi` (`35.187.76.240`), behind the same Caddy as `hapi.`, `auth.` and `gateway.`, as a Docker container |
| Login | oauth2-proxy in front of the app. Visitors sign in through Keycloak at `auth.healthcampaigns.org`, realm `matchbot`, client `matchbot` |
| Accounts | Created by the ICR team (invitations) |

This replaces the earlier plan (Cloud Run in `icr-registry`, with a Cloudflare Pages
function forwarding `healthcampaigns.org/match-bot`). That plan and its requests to the
ICR team are no longer needed.

## 2. Settings match-bot needs on a hosted instance

| Setting | Value | Why |
|---|---|---|
| `MATCH_BOT_PUBLIC` | `1` | Every address the app fetches for a user (catalog, parquet files, FHIR reads and writes, redirects) must be http(s) to a public IP. Without it, a signed-in user can make the app fetch from the VM's own network: the other containers and the GCP metadata service. See `ARCHITECTURE.md`, "Running it for other people". Needs match-bot at commit `4c88bbb` or later. |

Changes already in match-bot for hosting (commit `4c88bbb`, in every mode):

- Admin level names are limited to letters, digits, spaces, `_` and `-`. They become
  file names, and a name like `../../x` could write a file anywhere the app could write.
- Sign-in headers that only unlock cloud metadata services (`Metadata-Flavor`,
  `Metadata`, `Host`) are refused.

## 3. Open items

| # | Item | Status |
|---|---|---|
| 1 | Matt's write access to `crosscutio/field-kit`, so his Docker and deploy files live with the code | Invitation being sent to `mberg` |
| 2 | Deploy match-bot `4c88bbb` or later with `MATCH_BOT_PUBLIC=1` | Code done and tested; not pushed or deployed |
| 3 | Record who pushed each coordinate change: the match-bot login (who used the tool) and/or the ICR credential (what authorized the write). Today every Provenance names only "match-bot community geocoder" (`ICR_WRITE_BACK.md`, A8) | On hold, to discuss with Matt |
| 4 | Which uses need login. Matt suggested allowing some without login, and requiring it to connect to a server and push. Recording who pushed (item 3) relies on a login header, which can only be trusted on paths where login is always enforced | To discuss with Matt |
| 5 | How future deploys happen: from which branch of `crosscutio/field-kit`, and who runs them | To discuss with Matt |

Still to do on match-bot before heavy public use. None of these blocks the current,
login-only deployment:

- Expire session folders (each browser session keeps its uploads and results on disk,
  and nothing deletes them), and cap upload sizes.
- Keep users' ICR and FHIR credentials encrypted on disk, and never resend a stored
  credential to a different server address.
- Run under a production web server (gunicorn) instead of Flask's development server,
  with the secret key from an environment variable and `Secure`/`SameSite` session
  cookies.
- Replace the process-wide output capture in `project.run_lookups`, and the shared
  gazetteer download names, which can mix up concurrent users.
- Steps that call OpenStreetMap or build large matches can take minutes inside one
  request. Check the Caddy and oauth2-proxy timeouts, or move those steps to
  background jobs.
- The basemap uses OpenStreetMap's tile servers, whose usage policy discourages heavy
  use from public sites.
