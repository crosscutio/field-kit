# Publishing match-bot at healthcampaigns.org/match-bot: technical plan

Crosscut's plan for hosting the Community Geocoder (match-bot) as a public web app under healthcampaigns.org. It's written so the ICR team, or an agent working in `recodelabs/icr`, can check each request against how the ICR is actually set up. Section 9 lists the asks. Section 8 lists what we haven't verified yet.

- match-bot code: `crosscutio/field-kit`, folder `match-bot/` (MIT licence)
- ICR code referenced below: `recodelabs/icr`

## 1. Goal and decisions

- **Access:** anyone can use match-bot at `https://healthcampaigns.org/match-bot` with no login.
- **Retention:** uploaded files and session data are deleted after 7 days.
- **Push to ICR:** stays available. The tool ships with no credentials. Users enter their own for the ICR server they write to, so each ICR's server decides who may edit. The write path is described in `match-bot/ARCHITECTURE.md` ("Writing back to the ICR"); the open questions about it are in `match-bot/ICR_WRITE_BACK.md`.
- **Hosting:** the app runs on Cloud Run in the ICR's GCP project. Cloudflare forwards `/match-bot` to it.

## 2. What we found in `recodelabs/icr`

| Fact | Source |
|---|---|
| `healthcampaigns.org` and `www.` are the Cloudflare Pages project `healthcampaigns`, deployed from `site/` | `.github/workflows/publish-site.yml` (`pages deploy site --project-name=healthcampaigns --branch=main`) |
| `site/` is plain HTML/CSS/JS with no Functions, `_redirects` or `_routes.json` | `site/` |
| `docs.` and `icr.` are also Pages projects. Their workflows also run `pages deploy` from the repo root. | `publish-docs.yml:61`, `publish-ig.yml:108,132` |
| `sdi.`, `dashboards.` and `odklocations.` are Workers on their own hostnames (`custom_domain = true`). No Worker routes on a path of the main domain. | `tools/sdi/wrangler.toml`, `campaignhq/wrangler.toml`, `tools/odklocations/wrangler.toml` |
| The only server is GCP VM `icr-hapi` (project `icr-registry`, e2-highmem-2, 16 GB). Caddy routes by hostname to HAPI, Keycloak and the gateway, and about 11-12 GB is already reserved. | `tools/hapi/gcp/README.md`, `docker-compose.yml`, `Caddyfile` |
| `hapi.healthcampaigns.org/fhir` is open for reads and writes. `gateway.` requires a Keycloak API key. | `tools/hapi/gcp/README.md` |
| SOW §2.6: the community identifier / de-duplicator tools are "open components usable independently of the Crosscut platform" | `project/crosscut-sow.md` |

Checked live on 2026-10-21: `https://healthcampaigns.org/` and `https://www.healthcampaigns.org/` both return 200 from Cloudflare. `/match-bot` also returns 200 today, presumably Pages' fallback.

Pages can't run a Python app, and the VM has no spare memory and can't serve a path on the main domain. So the app needs its own runtime, plus a forwarder on the Pages site.

## 3. Request flow

```
browser ──https://healthcampaigns.org/match-bot/…──▶ Cloudflare Pages (project healthcampaigns)
                                                       site/functions/match-bot/[[path]].js
                                                       strips /match-bot, sets X-Forwarded-Prefix
                                                              │
                                                              ▼
                                                   Cloud Run service match-bot (europe-west1)
                                                       gunicorn + Flask, sessions on /data
                                                              │
                     outbound: sdi.healthcampaigns.org, the user's FHIR server,
                     geoBoundaries, GeoNames, Overpass (OSM)
```

## 4. Cloudflare: the `/match-bot` forwarder

A Pages Function in `recodelabs/icr`, delivered as a PR.

**File:** `site/functions/match-bot/[[path]].js`

```js
// Forward /match-bot/* to the match-bot Cloud Run service.
const ORIGIN = 'https://match-bot-XXXXXXXX-ew.a.run.app';   // filled in after the first deploy

export async function onRequest({ request }) {
  const url = new URL(request.url);
  const target = new URL(url.pathname.replace(/^\/match-bot/, '') || '/', ORIGIN);
  target.search = url.search;
  const headers = new Headers(request.headers);
  headers.set('X-Forwarded-Prefix', '/match-bot');
  headers.set('X-Forwarded-Host', url.host);
  headers.set('X-Forwarded-Proto', 'https');
  return fetch(target, {
    method: request.method, headers, redirect: 'manual',
    body: ['GET', 'HEAD'].includes(request.method) ? undefined : request.body,
  });
}
```

**Deploy change in `publish-site.yml`:** run wrangler from inside `site/`, so the `functions/` folder is found there and not at the repo root:

```yaml
        with:
          apiToken: ${{ secrets.CLOUDFLARE_API_TOKEN }}
          accountId: ${{ secrets.CLOUDFLARE_ACCOUNT_ID }}
          workingDirectory: site
          command: pages deploy . --project-name=healthcampaigns --branch=main
```

`wrangler pages deploy` looks for `functions/` in the directory it runs from. The docs and IG workflows also run from the repo root, so a root-level `functions/` folder could get attached to those Pages projects too. Running from `site/` keeps the function on `healthcampaigns` only.

**If a subdomain is acceptable instead:** use `match-bot.healthcampaigns.org`, pointed at a Cloud Run domain mapping (a DNS-only CNAME to `ghs.googlehosted.com`). No function, no workflow change, and match-bot doesn't need sub-path handling. The cost is one DNS record added in the Cloudflare dashboard.

## 5. GCP: runtime

| Setting | Value | Why |
|---|---|---|
| Project | `icr-registry`, or a new project if the ICR team prefers | the ICR team owns it |
| Service | Cloud Run `match-bot`, region `europe-west1`, second-generation runtime | same region as the VM |
| Access | allow unauthenticated (`roles/run.invoker` for `allUsers`) | public, no login. Org policy may forbid `allUsers`: see section 8. |
| Scaling | min 0, max **1** instance, session affinity on | sessions are files on disk; a single instance avoids two copies of the same session |
| Size | 2 vCPU, 4 GiB, request timeout 3600 s, concurrency 20 | matching and gazetteer builds are CPU- and memory-heavy, and some requests run for minutes |
| Storage | Cloud Storage bucket `…-match-bot-sessions` mounted at `/data` (gcsfuse), lifecycle rule deleting objects after 7 days | sessions survive restarts and expire on their own |
| Gazetteer cache | `/data/gazetteer` (`MATCH_BOT_GAZETTEER_DIR`) | shared download cache for geoBoundaries, GeoNames and Overpass |
| Secrets | Secret Manager: `MATCH_BOT_SECRET_KEY` (session cookies), `MATCH_BOT_CREDENTIAL_KEY` (encrypts user-entered ICR credentials) | nothing secret lives in the image |
| Runtime service account | `match-bot-run@…`, with only `roles/storage.objectUser` on the bucket and `roles/secretmanager.secretAccessor` on the two secrets | least privilege |
| Image | Artifact Registry docker repo `match-bot`, same region | |

The app can't use more than one instance until sessions move to a shared store. Traffic for a tool like this doesn't need more.

## 6. Deploy: GitHub Actions in `crosscutio/field-kit`

The workflow uses `google-github-actions/auth` with Workload Identity Federation, then builds and pushes the image and runs `gcloud run deploy`. There are no long-lived keys.

One-off setup by the ICR team. This is a sketch: replace `PROJECT_NUMBER`, and adjust the names if needed.

```sh
P=icr-registry
gcloud iam workload-identity-pools create github --project=$P --location=global
gcloud iam workload-identity-pools providers create-oidc field-kit --project=$P --location=global \
  --workload-identity-pool=github --issuer-uri=https://token.actions.githubusercontent.com \
  --attribute-mapping=google.subject=assertion.sub,attribute.repository=assertion.repository \
  --attribute-condition="assertion.repository=='crosscutio/field-kit'"
gcloud iam service-accounts create match-bot-deploy --project=$P
for r in roles/run.admin roles/artifactregistry.writer; do
  gcloud projects add-iam-policy-binding $P --role=$r \
    --member=serviceAccount:match-bot-deploy@$P.iam.gserviceaccount.com
done
gcloud iam service-accounts add-iam-policy-binding match-bot-run@$P.iam.gserviceaccount.com --project=$P \
  --role=roles/iam.serviceAccountUser --member=serviceAccount:match-bot-deploy@$P.iam.gserviceaccount.com
gcloud iam service-accounts add-iam-policy-binding match-bot-deploy@$P.iam.gserviceaccount.com --project=$P \
  --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/projects/PROJECT_NUMBER/locations/global/workloadIdentityPools/github/attribute.repository/crosscutio/field-kit"
```

Instead, the ICR team could grant named Crosscut people the same roles and let us deploy by hand.

## 7. Changes on the match-bot side (Crosscut, before launch)

match-bot is a single-user localhost tool today. These changes are switched on by `MATCH_BOT_PUBLIC=1`, so the desktop tool keeps working as before. The paths below are in `match-bot/`.

1. **Sub-path support.**
   - `werkzeug.middleware.proxy_fix.ProxyFix(x_prefix=1, x_proto=1, x_host=1)`.
   - The front end prefixes every call with `request.script_root`. Today it hard-codes `/api/…` in `match_bot/gui/static/geocoder.js`.
   - Session cookie: `Path=/match-bot`, `Secure`, `SameSite=Lax`.
2. **File paths built from user input.** Admin-level labels from `/api/state` become lookup file names (`match_bot/core/links.py`, `match_bot/scripts/generate_lookups.py`). They'll be checked against `^[A-Za-z0-9_-]{1,40}$`, and country codes against the known list.
3. **Outbound requests.** Only http(s) is allowed, and redirects are re-checked. Hosts resolving to loopback, private, link-local or metadata addresses are refused. This applies to the catalog and FHIR clients (`match_bot/icr_sdi.py`, `match_bot/icr_fhir.py`, `match_bot/icr_write.py`) and to every parquet URL before DuckDB reads it. `file://` is disabled.
4. **Sessions and uploads.**
   - An upload size limit (`MAX_CONTENT_LENGTH`).
   - A session folder is created only on the first write.
   - A per-session size cap.
   - A sweeper for anything older than 7 days, in addition to the bucket rule.
5. **Credentials.** User-entered ICR and FHIR credentials are encrypted at rest with `MATCH_BOT_CREDENTIAL_KEY` and deleted with the session. A stored credential is never sent to a different server URL.
6. **Server.**
   - gunicorn with threads, behind a Dockerfile with `duckdb` `httpfs` pre-installed.
   - The secret key comes from the environment.
   - State-changing requests must be JSON or carry a custom header (CSRF).
   - Error messages don't expose server paths.
7. **Concurrency.** The process-wide `stdout` redirect in `match_bot/gui/project.py` is replaced with a per-request logger. Gazetteer downloads get unique temp files and a lock.
8. **Long requests.** If Cloudflare caps forwarded requests (section 8), matching, OSM builds and large pulls become background jobs that the page polls.
9. **Privacy note** on the page: what is stored, where, and for how long.

## 8. Not yet verified

| Item | What it changes |
|---|---|
| Does Cloudflare's ~100 s response limit apply to a Pages Function's `fetch` to Cloud Run? | If yes, the long-request change in section 7 item 8 is needed before launch |
| Does `site/functions/match-bot/[[path]].js` also match the bare `/match-bot` (no trailing slash), and does it take priority over the static fallback? | Possibly a second route file or a redirect |
| Do org policies on `icr-registry` block `allUsers` invokers (domain-restricted sharing)? | We'd need a policy exception, or a different project |
| What is the Pages Functions request quota on the account's plan? | Every request to `/match-bot`, including static assets, counts as a Function invocation |
| Is the OSM tile usage policy acceptable at public scale? | We may need a different basemap provider |

## 9. Requests to the ICR team

1. Approve running match-bot on Cloud Run in `icr-registry` (or name another project), and confirm who pays.
2. Set up Workload Identity Federation for `crosscutio/field-kit` (section 6), or grant Crosscut people the same roles.
3. Choose the address:
   - `/match-bot`: review and merge the PR in section 4;
   - `match-bot.healthcampaigns.org`: add one DNS record.
4. Confirm whether `hapi.healthcampaigns.org` stays open for writes once a public tool exists, or whether writes should require gateway API keys, and who issues them.
5. Tell us whether the page needs a privacy notice or terms, and confirm 7-day retention.
6. Name a basemap provider if OSM tiles aren't acceptable.
7. Say who receives downtime alerts, and what uptime you expect.
8. Allow a link to match-bot from the healthcampaigns.org homepage.
