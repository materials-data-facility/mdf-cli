# Deploying `security-ux-hardening` to production: your manual steps

**Written** 2026-11-19. This adds to `plans/2026-11-10-production-cutover-checklist.md` ("the cutover
checklist"); it does not replace it. Production does not exist yet, so this work ships *with* the
cutover rather than as a separate deploy. Every step below needs you: an approval, a credential, a
console, a decision, or a check while signed in.

## Where things stand

| Repo | Branch | Commits on top of its base | Base branch | Pushed |
|---|---|---|---|---|
| `connect_server` | `security-ux-hardening` | 6366a39 (hardening + backfill), 18d4d10 (D3 + NCSA guard + backfill safety) | `listing-profiles` (fast-forward) | no |
| `mdf_client` | `security-ux-hardening` | 8a424e8 (cli-styling WIP), b12f7a4 (hardening), f0e5b77 (cutover checklist), 85c2013 (cutover blockers + redirects + JSON errors) | `cli-styling` (fast-forward) | no |
| `mdf-next2` | `security-ux-hardening` | 8b8db4d (instrument-v3 `/cli` WIP), f605584 (hardening), f5dcbbb (D1/D2 + v2 publish gating + SSR hydration + `/cli` polish) | `instrument-v3` (fast-forward) | no |

Tests on the committed trees: backend 883 passed / 1 skipped; CLI 731 passed; frontend `tsc` clean,
vitest 964 passed (77/77 files), `next build` passed (20/20 static pages). The WIP commits were also
checked on their own (CLI 626, frontend 899 tests + `tsc`).

---

## 1. Decisions (decided 2026-11-19)

- **D1. HSTS: drop `preload` and `includeSubDomains`** until every `*.materialsdatafacility.org` host
  is confirmed to serve HTTPS. *Implemented and committed in `mdf-next2` (`f5dcbbb`).*
- **D2. Restricted datasets that already have a public DOI: accept and document.** Restricting a
  dataset does not change its DataCite record, so the title, authors and abstract already sent to
  DataCite stay public there and on doi.org. Say so in the curator and submitter guidance
  (`/guides`) and in the restriction notice. *Implemented and committed in `mdf-next2` (`f5dcbbb`).*
- **D3. Restriction takes effect at once on both paths.** `mdf publish --update` / `POST /submit
  (update)` with a stricter ACL must hide older versions when it is submitted, not when the curator
  approves, as the edit path already does; it stays even if the curator rejects the update.
  *Implemented and committed in `connect_server` (`18d4d10`).*
- **D4. CLI release `0.4.0`**, together with the cutover's `DEFAULT_SERVICE = "prod"` (C8).
  When cutting `0.4.0`, also remove the hardcoded prod-unavailable block at
  `mdf_client/src/mdf/core/backend_client.py:811-819` alongside flipping `DEFAULT_SERVICE = "prod"`
  (`src/mdf/core/config.py:16`) and bumping `__version__ = "0.4.0"` (`src/mdf/version.py:1`).

## 2. Approve the merges and pushes

All three fast-forward onto their base branches; nothing needs a merge commit.

- [ ] Approve fast-forwarding `listing-profiles` to `security-ux-hardening` in `connect_server`, and
  pushing it (never `prod` or `dev`, per the cutover checklist).
- [ ] Approve fast-forwarding `instrument-v3` to `security-ux-hardening` in `mdf-next2`. This then
  rides the cutover checklist's A3 (merge `instrument-v3` into `main`).
- [ ] Approve fast-forwarding `cli-styling` to `security-ux-hardening` in `mdf_client` and pushing it
  (`cli-styling` already tracks `origin/cli-styling`), then merging into `master` before the release.

## 3. Staging first (after cutover TODO 1, the root AWS session)

- [ ] Deploy the backend to staging (cutover A1 covers this branch now). Approve the changeset.
- [ ] **Run the ACL backfill on staging**, right after the deploy and not before. A dry run first:

```bash
cd ~/Desktop/git/connect_server/aws && python v2/scripts/backfill_prior_version_acl.py --env staging
```

  Read the report. Any `unreadable_source_ids` need fixing by hand. Then write:

```bash
cd ~/Desktop/git/connect_server/aws && python v2/scripts/backfill_prior_version_acl.py --env staging --execute
```

  Exit 1 means some datasets were `locked` by a running publish; run it again.
- [ ] Deploy the frontend to staging. Then check, **signed in to Globus**, that the new
  Content-Security-Policy breaks nothing:
  - [ ] sign in and sign out (the URL loses `?code=&state=`, and the publish draft is cleared);
  - [ ] `/publish`: the description editor toolbar shows icons (inline SVG, no Font Awesome), preview
    renders, and a local file upload to Globus HTTPS completes;
  - [ ] `/my-datasets`, `/curation` and `/admin` load data (Globus Groups is reached);
  - [ ] a dataset detail page for a public, a restricted (signed in as an allowed identity) and a
    legacy-id dataset;
  - [ ] the browser console shows **no** `Content-Security-Policy` violations on these pages.
- [ ] Spot-check access control on staging with a restricted dataset that has an older public version:
  signed out, `/card/<id>?version=1.0`, `/versions/<id>` and `/stats/<id>` must all return 404.

## 4. Production (inside the cutover sequence, section C)

- [ ] **C2 (initial data load): add the ACL backfill** after the record-shape, license and
  listing-profile backfills, while the store is still private:

```bash
cd ~/Desktop/git/connect_server/aws && python v2/scripts/backfill_prior_version_acl.py --env prod
```

```bash
cd ~/Desktop/git/connect_server/aws && python v2/scripts/backfill_prior_version_acl.py --env prod --execute --allow-prod
```

- [ ] **C3 smoke test: add** a signed-out request for an old version of a restricted dataset (404).
  Also check `/card/<id>?format=agent`.
- [ ] **C7 (frontend flip): add** the same CSP checks as in section 3 on the production domain.
  Sign-in there also proves `form-action` allows `auth.globus.org`.
- [ ] **C8 (CLI `0.4.0` cutover):** When flipping `DEFAULT_SERVICE = "prod"`
  (`src/mdf/core/config.py:16`) and bumping `__version__ = "0.4.0"` (`src/mdf/version.py:1`),
  **remove the hardcoded prod-unavailable block** in `src/mdf/core/backend_client.py:811-819`
  (which skips retries on prod connect errors and tells users prod is not available yet).
- [ ] Watch the API's 429 rate in the first day (C9). Anonymous Vercel SSR requests
  (`GET /card/{id}?track=false` without an `Authorization` header) hit the per-route anonymous
  bucket `RATE_LIMIT_DEFAULT_PER_MIN` (**120/min**), NOT `RATE_LIMIT_IP_PER_MIN` (600/min).
  If SSR 429s occur, raise `RATE_LIMIT_DEFAULT_PER_MIN` for prod (and `RATE_LIMIT_IP_PER_MIN` only
  if aggregate per-IP traffic across routes hits 600/min).

## 5. Tell people (before the CLI release and the cutover)

These change behavior for existing users and scripts:

- [ ] **Scripts and CI:** `mdf dataset withdraw/resubmit` and `mdf admin approve/reject/delete/...`
  now exit 2 without `--yes` when not run in a terminal.
- [ ] **Custom API hosts:** `MDF_CONNECT_TOKEN` and `MDF_CLIENT_ID`/`MDF_CLIENT_SECRET` are refused
  for an `--api-url` that is not a known MDF service; use `--token` or `MDF_TRUST_API_URL=1`.
  Plain `http://` API URLs are refused except on localhost.
- [ ] **Restricted datasets** can no longer use local file uploads (which stage to public NCSA
  storage) or `globus://` sources outside MDF (the data would be copied into public storage);
  both the CLI preflight/publish path and the API now block them. Point restricted datasets at an
  external `https://` location or keep them public until private storage exists.
- [ ] **Manifests:** `dataset_acl`, an empty `acl`, or `public` mixed with identities are now errors.
  `--acl` takes Globus identity ids; a group must be written `urn:globus:groups:id:<uuid>` (a bare
  group UUID is read as an identity, so the group's members would not see the dataset).
- [ ] **Restricting a dataset that already has a DOI** does not withdraw what DataCite already shows
  publicly (title, authors, abstract) — decision D2.
- [ ] Run foundry's test suite against the new CLI (`0.4.0`) before publishing it to PyPI (cutover C8).

## 6. Known gaps shipped as they are (no action needed to deploy)

Fix later, or say if any should block:

- The CSP still allows `'unsafe-inline'` scripts (Next.js needs it without nonces), so it limits where
  data can be sent but does not stop injected scripts. `connect-src` also allows all of
  `*.amazonaws.com`.
- `mdf list` stops at 1,000 records in counts mode.
- `/related` (author index) uses the `latest` flag, so a dataset with a pending update drops out of
  related-dataset results until the update is published.
