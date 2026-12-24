# MDF v2: staging to production cutover checklist

**Written** 2026-11-10. Read `plans/mdf-v2-briefing.md` first for layout and hazards; this file supersedes
its "prod prerequisites" list and section 9 "Cutover" of `plans/2026-09-25-beta-launch-plan.md`.

Everything under "State today" was checked on 2026-11-10 by command or live probe unless marked
**UNVERIFIED**. The root AWS session was expired, so AWS facts come from the read-only `mdf-deploy`
profile, which is denied most `describe`/`list` calls.

---

## 1. State today

| Area | Finding |
|---|---|
| Prod backend | **Does not exist.** No `mdf-connect-v2-prod` stack, no `mdf-submissions-prod` table. Prod search index `fed3e94e-…` has 0 entries. |
| Prod secrets | **All missing** from SSM: `/mdf/prod/datacite-username`, `-password`, `-api-url`, `-prefix`, `/mdf/prod/openai-api-key`. `./deploy.sh prod` hard-errors until they exist. |
| Globus client | One confidential client (`/mdf/globus-client-id`) shared by every environment. No per-environment client. |
| `api.materialsdatafacility.org` | Resolves to `18.210.250.94`; HTTPS times out. Nothing serves it. The CLI's `prod` service points here. |
| DNS | `materialsdatafacility.org` is hosted in Route 53 (`awsdns` name servers). Which AWS account holds the zone is **UNVERIFIED**. |
| Staging backend | Stack last updated 2026-09-25. DLQ is 0. GSI swap is done (`curation-queue-index` ACTIVE, `status-submissions` gone). |
| Undeployed backend work | `connect_server` branch `listing-profiles`: 2 commits ahead of `origin/release-burndown-wave1`, unpushed, plus 7 uncommitted files (the async-worker fan-out fix, the `--allow-prod` guard on the sync script, prod `samconfig` notes). |
| Staging data | 952 datasets in the staging index. The v1 index reports 964 dataset entries, so staging is about 12 behind. The `Domains` facet returns no values. |
| Frontend | `origin/main` is at 4c193bd (2026-09-25). `instrument-v3` is 12 commits ahead with no upstream, plus uncommitted work (the `/cli` page and the daily browse cache for `/search`). |
| Public site | `www.materialsdatafacility.org` is still the v1 site, on a different Vercel project (`mdf-next2`, repo `blaiszik/mdf-next2`). Staging is the "Production" target of project `mdf-frontend`. |
| Old URLs | The public sitemap lists 6 URLs. Three return 404 on the new site: `/docs/aggregate`, `/docs/globus`, `/docs/sdk`. |
| CLI | `mdf-cli` 0.3.0 is on PyPI. `DEFAULT_SERVICE` is still `"staging"` (`src/mdf/core/config.py:16`). |
| Foreign gateway | `hjccjf3eqg.execute-api…/staging/health` still answers 200. |
| Token audience (SEC-H3) | Still open. `v2.md` records it as "accepted for the beta; fix before prod cutover". |
| Sync automation | The 6-hourly `sync-v1-to-v2.yml` cron has never run (it is not on the default branch and its secrets are unset). |

---

## 2. Decisions that are yours

Each has a recommendation. Nothing below is started until you choose.

**Decided 2026-11-18:** 1 → one project, two branches; 2 → separate prod Globus client; 3 → skip the
cron, sync by hand; 6 → redirect to `/guides`; canonical host → the apex `materialsdatafacility.org`,
with `www` redirecting to it. Still open: 4 (freeze window), 5 (which real dataset),
7 (staging-native datasets).

1. **How the frontend goes to production.** `NEXT_PUBLIC_*` values are baked in at build time, so staging
   and production need separate builds.
   - *Recommended:* make `www` and the apex domain the Production target of `mdf-frontend` (branch `main`),
     and keep `staging.materialsdatafacility.org` on a `staging` branch with its own branch-scoped
     environment variables.
   - Alternative: a second Vercel project for production. More to keep in sync.
2. **Per-environment Globus confidential client, or keep the shared one.** `deploy.sh` reads
   `/mdf/globus-client-id` for every environment.
   - *Recommended:* a separate prod client, so a staging leak cannot write the prod index. This needs a
     small `deploy.sh` change (mine) and the new client from you (TODO 6).
3. **Skip sync automation.** After v1 is frozen there is nothing left to sync.
   - *Recommended:* do not fix the cron. Run the sync by hand for the initial load and once more after
     the freeze.
4. **The v1 freeze window.** Pick a date and how long v1 publishing stays closed before the DNS flip.
   - *Recommended:* one working day, announced a week ahead.
5. **The first production publish mints a real DOI.** Prod has no test index and rejects test
   submissions, so the end-to-end check on prod cannot use a throwaway record.
   - *Recommended:* pick a real dataset that is waiting to be published and use it as the check.
6. **What to do with the three `/docs/*` pages** that exist on the current site and not the new one.
   - *Recommended:* redirect them to `/guides` (a few lines in `next.config.js`, mine).
7. **Datasets published natively on staging during the beta.** The prod load comes from v1, so anything
   published only on staging (with a `10.23677` test DOI) does not carry over.
   - *Recommended:* leave them behind and ask their owners to republish on prod. I can list them first.

---

## 3. Your TODOs

Ordered so that the long waits start first. "Exact" means I know the steps; "Partly" means some part is
a guess and says which.

### TODO 1. Refresh the root AWS session (exact, 5 min)

Needed before any deploy, backfill or SSM write.

```bash
aws logout
```

```bash
mv ~/.aws/sso/cache ~/.aws/sso/cache.old
```

```bash
aws login
```

Paste the URL into a browser already signed in to account 557062710055. Then confirm:

```bash
aws sts get-caller-identity --query Account --output text
```

Expect `557062710055`.

### TODO 2. Request SES production access (exact; approval takes 1 to 2 business days, so start now)

1. AWS console, region us-east-1, **SES → Verified identities → Create identity → Domain**, enter
   `materialsdatafacility.org`, and add the DKIM records it shows to the Route 53 zone.
2. **SES → Account dashboard → Request production access.** Use case: transactional mail to dataset
   submitters and curators.
3. Check both afterwards:

```bash
aws sesv2 get-account --region us-east-1 --query ProductionAccessEnabled
```

```bash
aws sesv2 get-email-identity --region us-east-1 --email-identity materialsdatafacility.org --query VerifiedForSendingStatus
```

Both should print `true`. Until then prod emails fail and are logged; publishing is unaffected.

### TODO 3. DataCite production credentials into SSM (exact, 5 min)

```bash
cd ~/Desktop/git/connect_server/aws && ./v2/scripts/setup_datacite_ssm.sh prod
```

It prompts for four values:
- repository ID: the production repository account for prefix `10.18126` (the one v1 mints with);
- password;
- API URL: accept the default `https://api.datacite.org`;
- prefix: `10.18126`.

### TODO 4. OpenAI key for prod into SSM (exact, 2 min)

This reads the key without putting it in shell history:

```bash
read -s "K?OpenAI key: " && aws ssm put-parameter --region us-east-1 --name /mdf/prod/openai-api-key --type SecureString --value "$K" && unset K
```

### TODO 5. Rotate the leaked DataCite test credential (partly)

A live DataCite **test** credential is in public git history of `connect_server`
(`648dd9b:aws/samconfig.toml` and four other commits).

1. Sign in to DataCite Fabrica **test** (`doi.test.datacite.org`) as the test repository and change its
   password. *The exact menu path is from memory, not checked.*
2. Store the new password:

```bash
read -s "K?New test password: " && aws ssm put-parameter --region us-east-1 --name /mdf/staging/datacite-password --type SecureString --overwrite --value "$K" && unset K
```

3. Tell me, and I redeploy staging so the Lambda picks it up.

### TODO 6. Globus registrations (partly)

All at `https://app.globus.org/settings/developers`.

- **Frontend client `88166393-89d3-4905-bdba-8759d7ad1f55`:** add redirect URIs
  `https://materialsdatafacility.org/auth` (required: the apex is canonical) and
  `https://www.materialsdatafacility.org/auth` (harmless; `www` redirects before sign-in starts).
  Without the apex one, sign-in on the production domain fails. (Exact.)
- **Prod backend client (if you accept decision 2):** register a new confidential client, create a
  secret, then store both:

```bash
aws ssm put-parameter --region us-east-1 --name /mdf/prod/globus-client-id --type String --value '<client id>'
```

```bash
read -s "K?Client secret: " && aws ssm put-parameter --region us-east-1 --name /mdf/prod/globus-client-secret --type SecureString --value "$K" && unset K
```

- **Give that client the ACL manager role on the NCSA collection `82f1b5c6-6e9b-11e5-ba47-22000b92c6ec`**
  (path `/mdf_open`). Found 2026-11-18: the backend uses this client for more than search;
  `v2/transfer.py` creates directories and ACL rules there with it. Without the role, prod Globus-transfer
  submissions fail. *The steps in the Globus web app are not checked; it is the same role the shared
  client holds today.*
- **Grant that client write access to the prod index.** Run as yourself (the index owner):

```bash
cd ~/Desktop/git/connect_server/aws && PYTHONPATH=. mamba run -n mdf-connect-v2 python v2/scripts/grant_search_index_role.py --index fed3e94e-ddab-4f2d-97fd-8243f36dc676 --client-id <client id>
```

  *I have not run this against the prod index; the flags are from the script's own usage text.*
- **Credentials for the MDF resource-server client `4d5f8e8b-a61d-40d8-bb58-5a3f5d1d200a`.** The token
  audience fix (work item B1 below) needs this client's ID and a secret in SSM. Tell me the parameter
  names you choose, or use `/mdf/resource-server-client-id` and `/mdf/resource-server-client-secret`.

### TODO 7. Certificate for `api.materialsdatafacility.org` (exact for the certificate; the DNS record waits for the prod deploy)

1. Request the certificate. It must be in us-east-1:

```bash
aws acm request-certificate --region us-east-1 --domain-name api.materialsdatafacility.org --validation-method DNS
```

2. Print the validation record and add it to the Route 53 zone:

```bash
aws acm describe-certificate --region us-east-1 --certificate-arn <arn from step 1> --query 'Certificate.DomainValidationOptions[0].ResourceRecord'
```

3. Send me the certificate ARN. I put it and the domain name into the prod block of `samconfig.toml`
   (`ApiCustomDomainName`, `ApiCustomDomainCertArn`).
4. After the prod deploy, replace the current `A` record (`18.210.250.94`) with an alias to the stack
   output `ApiCustomDomainRegionalDomainName`. Before deleting the old record, find out what
   `18.210.250.94` was; it does not answer on 443 today.

### TODO 8. Find and remove the foreign staging gateway `hjccjf3eqg` (partly)

It is not in account 557062710055, shares the staging search index, and still answers. In each other
AWS account you or a collaborator may have deployed from:

```bash
aws apigatewayv2 get-apis --region us-east-1 --query "Items[?ApiId=='hjccjf3eqg'].[Name,ApiId]"
```

When one prints a row, that is the account. Delete its `mdf-connect-v2-staging` stack there. *I do not
know which account it is.*

### TODO 9. Vercel production settings (partly; depends on decision 1)

For the production environment of `mdf-frontend`:

| Variable | Value |
|---|---|
| `NEXT_PUBLIC_SITE_ENV` | `production` (turns off the beta ribbon and `noindex`) |
| `NEXT_PUBLIC_MDF_V2_API_URL` | `https://api.materialsdatafacility.org` |
| `NEXT_PUBLIC_USE_V2_API` | `true` |
| `NEXT_PUBLIC_AUTH_REDIRECT` | leave unset (it derives from the page's origin) |

Then, at the flip, move `www.materialsdatafacility.org` and `materialsdatafacility.org` from project
`mdf-next2` to `mdf-frontend` in **Vercel → Project → Settings → Domains**. There, set
`materialsdatafacility.org` to serve the Production deployment and set `www.materialsdatafacility.org`
to redirect to it (308). *Moving the staging domain to a branch is the part I have not done before on
this project.*

### TODO 10. Approvals and things only you can do

- Approve pushes: `connect_server` `listing-profiles` (never `prod` or `dev`), `mdf-frontend` `main`.
- Review and approve the prod changeset before it executes (work item C1).
- Confirm the SNS subscription email that arrives after the first prod deploy, or no alarm reaches you.
- Announce the v1 freeze and close v1 publishing. *I do not know how v1 publishing is switched off.*
- Run the web publish check on prod while signed in to Globus (decision 5).
- Approve the announcement.

---

## 4. Engineering work (mine, on your go-ahead)

### A. Before production exists

- **A1. Ship the pending backend work to staging.** Commit the fan-out fix, push `listing-profiles`,
  deploy, and prove it: DLQ 0, link health and embeddings complete for every record, and a snapshot
  that includes them.
  - *2026-11-10:* committed as 32e2ebf on `listing-profiles` (backend suite 800 passed, 1 skipped;
    `sam validate --lint` clean). **Not pushed, not deployed**: the deploy waits on TODO 1.
  - *2026-11-18:* 291ed82 (B2, A5) is on top; suite 813 passed, 1 skipped. The branch has no upstream.
- **A2. Catch staging up with v1** (952 vs 964) and run the reconcile, so the sync path is proven
  before it is pointed at prod.
  - *2026-11-10:* not started; waits on TODO 1.
- **A3. Merge the frontend.** `instrument-v3` (12 commits, plus the uncommitted `/cli` and search-cache
  work) into `main`; vitest and build; verify on staging.
  - *2026-11-10:* the search cache is committed as d4ff4cc on `instrument-v3` (vitest 890 passed;
    build passed). The `/cli` page work is still uncommitted. **Not merged, not pushed.**
- **A4. Find out why the `Domains` facet is empty** on staging. The beta exit criterion was five
  non-empty facet groups.
  - *2026-11-10, closed, no fix needed:* 0 of 952 staging entries carry `domains` because the v1
    converter never maps `mdf.domains`. Nothing is lost: only 215 v1 datasets have the field and
    every one of them holds the single value `materials`. The frontend already hides an empty facet
    group. Dropping the facet from `DEFAULT_FACETS` is optional tidying.
- **A5 (new). Duplicate keywords.** 53 of 952 staging index entries list each keyword twice (for
  example `Coherent imaging, BCDI, …` repeated). Dedupe where the search entry is built, then
  re-index. Cosmetic on result rows; it does not change facet counts.
  - *2026-11-18:* committed as 291ed82 on `connect_server` `listing-profiles`. `DatasetMetadata`
    dedupes keywords on load (case-insensitive, first spelling kept), so the prod load and any re-index
    from the store write clean entries with no backfill. The search reader also dedupes old entries, so
    staging rows look right as soon as this is deployed. Not pushed or deployed.

### B. Must land before cutover

- **B1. Token audience check (SEC-H3).** Introspect tokens with the MDF resource-server client and
  require the `connect` scope. Needs the credentials from TODO 6. Cross-family review.
- **B2. Per-environment Globus client in `deploy.sh`** (decision 2).
  - *2026-11-18, done in code:* 291ed82 on `listing-profiles`. Prod reads `/mdf/prod/globus-client-*`,
    never falls back to the shared client, and refuses a prod id equal to the shared one. Staging and dev
    keep the shared client. Checked with a stubbed `aws` for 5 parameter layouts; not yet run for real
    (waits on TODO 1 and TODO 6).
- **B3. Custom domain values in `samconfig.toml`** (TODO 7).
- **B4. Prod capacity.** The API Lambda is 256 MB and cold-starts in about 5.6 s. Raise
  `ApiMemorySizeMb` for prod, and raise `AsyncWorkerReservedConcurrency` from 3.
- **B5. Redirects for `/docs/aggregate`, `/docs/globus`, `/docs/sdk`** (decision 6).
  - *2026-11-18, done:* 56b420d on `mdf-frontend` `instrument-v3`. All three return 308 to `/guides`
    on a local production build.
- **B6. A sitemap.** The new site has none, and prod turns indexing on.
  - *2026-11-18, done:* 56b420d. Correction: the site had a static `public/sitemap.xml` with 6 pages and
    no datasets. `app/sitemap.ts` replaces it and lists the public pages plus every dataset's detail
    page, rebuilt daily. Against staging: 959 URLs, no duplicates, detail pages render. Ships with A3.
- **Canonical host.** *2026-11-18, decided and done in code:* the apex is canonical. 33d8352 on
  `listing-profiles` moves the prod `PortalUrl` and `CurationPortalUrl` (and the code and template
  defaults) to the apex. This matters beyond emails: `PortalUrl` is the DOI landing URL registered with
  DataCite, so every prod DOI now points at the canonical host. `SearchSubjectBase` is unchanged, so
  no search identity moves. `robots.ts`, the sitemap and the CLI already used the apex. The `www` →
  apex redirect is a Vercel domain setting (TODO 9).

### C. Cutover sequence

1. **Deploy prod.** Create the changeset without executing it, review, then deploy:

```bash
cd ~/Desktop/git/connect_server/aws && MDF_CHANGESET_ONLY=1 ./deploy.sh prod
```

```bash
cd ~/Desktop/git/connect_server/aws && ./deploy.sh prod
```

   A new stack creates all its indexes at once, so the two-deploy GSI dance does not apply.
2. **Initial data load** from v1 into prod: sync dry run, then with `--allow-prod`; then the
   record-shape, license and listing-profile backfills; embeddings rebuild; link-health run; reconcile
   with exit 0. **UNVERIFIED:** that `sync_prod_to_v2.py` can do a full first load into an empty
   store. If not, the older extract → convert → ingest pipeline does it.
3. **Smoke test prod** on the execute-api URL: health, search with facets, a legacy-id detail page, a
   citation with its DOI.
4. **Point `api.materialsdatafacility.org` at prod** (TODO 7 step 4).
5. **Freeze v1 publishing.** Final sync. Reconcile must be clean.
6. **First real publish on prod** (decision 5): DOI resolves on doi.org, search hit, card, citation.
7. **Flip the frontend** (TODO 9). Check sign-in on the production domain, a v1 DOI landing URL
   (`/detail/<uuid>-1.0`), and `robots.txt`.
8. **Release the CLI** with `DEFAULT_SERVICE = "prod"` (a new version; PyPI versions are immutable).
   Run foundry's suite against it first.
9. **Watch for a day:** DLQ, alarms, Vercel logs.

### D. After cutover

- Daily reconcile in report-only mode for two weeks, then decommission v1.
- Optional 308 redirects from `publish-prod.materialsdatafacility.org` to the v2 API.
- Retire or rewrite `/beta` (`app/beta/page.tsx`): it calls `www` "the current site", which after the
  flip is this site.
- Delete the v1 code paths in the frontend (`NEXT_PUBLIC_USE_V2_API=false` branch, the legacy index
  UUID in `search-client.tsx` and `detail/[source_id]/page.tsx`, the `publish-prod` proxies).
- Purge the DataCite test credential from `connect_server` history after rotation.
- Remove `mdf_client/context/` (it holds a grant report) before that repo is ever made public.
- Fast-follows that are not blockers: runtime secret reads from SSM instead of Lambda env vars, a WAF or
  shared rate limiter (SEC-M2), a publish-triggered refresh of the `/search` browse cache.

---

## 5. Never-do list (unchanged, repeated because cutover touches all of it)

- Never push or merge to `connect_server` `prod` or `dev`: both redeploy v1.
- Never push to `blaiszik/mdf-next2`: it serves the current public site.
- Never write the legacy index `1a57bbe5-…`.
- Never deploy through `hjccjf3eqg`.
- Never bypass `deploy.sh`; without a terminal it auto-confirms changesets, so review with
  `MDF_CHANGESET_ONLY=1` first.
- Never change `SearchSubjectBase` once the prod index has entries.
