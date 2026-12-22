# Ship the new site to staging

**Written** 2026-12-22. Goal: the Ink design and everything else on `ink-milestones-1-3` live at
https://staging.materialsdatafacility.org. Production is out of scope; that is
`2026-11-10-production-cutover-checklist.md`.

## Where things stand

| Part | State on 2026-12-22 |
|---|---|
| Website | Staging serves `main` at 4c193bd (2026-09-25). `ink-milestones-1-3` (52d7d42) is 27 commits ahead and 0 behind, so `main` can fast-forward. CI is green. |
| Backend | Nothing to deploy. The stack was updated on 2026-12-20, and the build from that deploy has the same app code as `perf-read-scale`. Health is good and no background jobs have failed. |
| CLI | Not involved. 0.3.0 on PyPI already talks to staging. |

A production build of 52d7d42 with every Ink page on was run locally against the real staging API.
All public pages loaded in Chrome with no script errors and nothing blocked by the new
Content-Security-Policy. Signed-in pages have only been tested with mocked accounts.

Two facts shape the steps:

- **Pushing to `main` is the deploy.** Vercel builds `main` and serves it on the staging domain.
- **The design switch is a build setting.** `NEXT_PUBLIC_INK_ROUTES` is not set in Vercel, so merging
  alone would ship the classic design. The release script sets it first.

## Steps

### 1. Commit the scripts

`scripts/staging.sh` and `scripts/staging-browser-check.mjs` in `mdf-next2`; `aws/staging.sh` in
`connect_server`. Push both branches and wait for CI, because `release` refuses a commit without it.

### 2. Look at a preview (optional)

```bash
cd ~/Desktop/git/mdf-next2 && scripts/staging.sh preview
```

This prints a private Vercel URL that uses the real staging API. Globus sign-in is not expected to
work there, because only the staging domain is a known callback.

### 3. Release

See what it would do:

```bash
cd ~/Desktop/git/mdf-next2 && scripts/staging.sh release --dry-run
```

Then do it:

```bash
cd ~/Desktop/git/mdf-next2 && scripts/staging.sh release
```

It checks CI and the API, lists the commits, and asks you to type `staging`. Then it saves the current
deployment for rollback, turns Ink on, fast-forwards `main`, waits for Vercel, and runs the checks.

### 4. Check the signed-in pages

Only you can do this, on the staging domain, with the browser console open for
`Content-Security-Policy` errors:

- [ ] Sign in and out with Globus.
- [ ] `/publish` as a member of the MDF group: the editor loads, a local file upload finishes, and
      "Files ready" appears. Submit one throwaway dataset (it gets a test DOI), then reject it.
- [ ] `/publish` as someone outside the group: the page asks them to join and does not submit.
- [ ] `/my-datasets`, `/curation` and `/admin` load real data.
- [ ] A restricted dataset opens for an allowed account and stays hidden when signed out.

### 5. If something is wrong

| Problem | Command | Effect |
|---|---|---|
| The Ink design has a problem | `scripts/staging.sh design classic` | Same code, old design. Takes one rebuild. |
| The release is broken | `scripts/staging.sh rollback` | Previous deployment. No rebuild. |

## Later updates

Website, from any branch that is ahead of `main`, pushed and green:

```bash
cd ~/Desktop/git/mdf-next2 && scripts/staging.sh release
```

Backend, when `aws/` has changed:

```bash
cd ~/Desktop/git/connect_server/aws && ./staging.sh deploy
```

When a change needs both, deploy the backend first so the site never calls an endpoint that is missing.
`status` and `verify` are read-only in both scripts and safe to run at any time.

No keys are needed. The website script uses your `vercel` and `gh` logins. The backend script uses the
`mdf-deploy` AWS profile, and `deploy.sh` reads its secrets from SSM.

## Not blocking, but open

- **Access-control backfill on staging: status unknown.** Restricted datasets may still have older
  versions that anyone can read. The `mdf-deploy` profile cannot read the table, so this needs your
  full AWS login. A dry run reports what it would change:

  ```bash
  aws login
  ```

  ```bash
  cd ~/Desktop/git/connect_server/aws && AWS_PROFILE=default PYTHONPATH=. mamba run -n mdf-connect-v2 python v2/scripts/backfill_prior_version_acl.py --env staging
  ```

- **Not yet proven:** `release`, `preview`, `design`, `rollback`, and the backend `plan` and `deploy`
  have not been run. It is also unknown whether `mdf-deploy` has enough rights to deploy. If not, run
  `aws login`, then `MDF_AWS_PROFILE=default ./staging.sh deploy`.
- **Dataset card CDN stays off.** The backend publishes cards to CloudFront, but the site's
  Content-Security-Policy does not allow that host in the browser. Allow it before setting
  `NEXT_PUBLIC_MDF_CARDS_CDN_URL`.
- **`/study` becomes reachable on staging.** It is the internal design study. It is marked `noindex`;
  remove it before production.
- **Known cosmetic issue:** a withdrawn dataset says "Download unavailable" and also "use the download
  options below".
