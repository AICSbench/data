# Pull request previews

Every pull request to `aicsbench/data` that passes both `validate` and the
trusted `guard` check for its exact head gets a preview of
the **actual AICSbench website built from the prospective merge**, so a
maintainer can open the submitted run pages before merging. It is a data
preview: the site is rendered from a trusted `aicsbench/web` revision, the
unprivileged build job has no secrets and read-only permissions, and the
trusted deploy requires `guard` to pass before a fork's build can be served.

The preview is separate from production. It is `noindex`, never marks a run
Verified, and does not touch the `export` branch, GitHub Pages, or the
`data-published` dispatch.

## How to open it

- **Live preview:** the bot posts one comment on the PR titled
  `AICSbench data preview`. The comment links the stable preview URL
  `https://pr-<number>.<project>.pages.dev/`, every run page the PR adds or
  changes, the relevant task page, and the compare view.
- **Artifact fallback:** if Cloudflare Pages is not configured or a deployment
  fails, the same comment links an Actions artifact instead. It is labelled
  "artifact only" and is **not** a hosted site. Download it, unpack it, and
  open `index.html` (or serve the folder with any static file server). If the
  live deploy succeeds, the full site is in the `preview-<head-sha>` artifact
  attached to the `validate` run, under `site/index.html`.
- **Failed or blocked:** the comment links the failed validation run and says
  that any earlier preview is stale. A conflicting PR, a failed `validate`,
  or a failed `guard` check cannot publish a current preview.

The preview URL is stable for the life of the PR. A new push rebuilds it and
updates the same comment; the URL does not change.

If a preview was blocked by a transient `guard` or hosting problem, a
maintainer can re-run the `preview` workflow with the completed `validate` run
ID and its PR number (`workflow_dispatch`) to promote the existing build without
a new push.

## What the comment shows

- the tested head, its base, and the prospective merge commit;
- the pinned `aicsbench` and `web` revisions used to build it;
- one row per affected run with model/harness, task and version, stack count,
  passed/total, timeouts, and Community/Verified tier;
- direct links to each run page, the task page, and the compare view;
- desktop screenshots of the leaderboard at the tested base and prospective
  merge, and up to six new run detail screenshots, embedded when Cloudflare
  hosting is available. Without live hosting, open `pr-screenshots/` in the
  downloadable site artifact. The leaderboard shows verified data only, so
  community submissions alone may not change it;
- a manual review checklist and the retention policy.

A `verified-runs.txt`-only PR previews the changed tier with no new bundles;
the table shows the old tier → new tier.

## How it is built

Two trust domains, matching the existing `validate`/`guard` split:

| Workflow | Trigger | Permissions | What it does |
| --- | --- | --- | --- |
| `validate.yml` job `preview-build` | `pull_request` | `contents: read`, no secrets | Checks out the PR's merge commit (the prospective dataset), the pinned `aicsbench` task catalog, and a pinned `aicsbench/web` revision. Runs `aicsbench site export`, builds the site, makes it `noindex`, writes `preview.json`, and uploads `preview-<head-sha>`. |
| `preview.yml` | `workflow_run` of `validate`, completed | `actions: read`, `checks: read`, `contents: read`, `pull-requests: write` | Runs from the base branch. Resolves the open PR whose **current head** is the run's head, requires a successful `guard` check, downloads and verifies the artifact, deploys it, and updates the one comment. |
| `preview-cleanup.yml` | `pull_request_target` closed | `contents: read`, `pull-requests: write` | Deletes the `pr-<number>` Cloudflare deployments and marks the comment expired. Never checks out the PR. |

The build job never receives secrets and runs with `contents: read`. It uses
the PR's merge commit as data and builds the site only from the pinned
`aicsbench/web` checkout. The trusted workflow never checks out the PR head
and only serves the downloaded site as static files on a separate origin. It
verifies the repository, PR number, exact head SHA, validation run, `guard`
result, `preview.json`, and the `noindex` markers before promoting a build. A
run for an older head finds no open PR with that head and exits without
deploying.

The site is built at the host root (`BASE_PATH` is empty) because each PR gets
its own Cloudflare Pages branch alias. The export's `--base-url` is the preview
alias, so canonical URLs point at the preview, not production.

## Setup

The preview works without any setup through the artifact fallback. To enable
live previews, a maintainer does this once:

1. Create a **separate** Cloudflare Pages project. Do not reuse the production
   project:

   ```bash
   npx wrangler@4.169.0 pages project create aicsbench-data-preview \
     --production-branch main
   ```

2. Create a Cloudflare API token with **Account → Cloudflare Pages → Edit** for
   this account. Add these repository secrets in `AICSbench/data`:

   | Secret | Value |
   | --- | --- |
   | `CLOUDFLARE_API_TOKEN` | the token above |
   | `CLOUDFLARE_ACCOUNT_ID` | the Cloudflare account ID |

3. The project name is `aicsbench-data-preview`. It is set as
   `PREVIEW_PROJECT` in `validate.yml`, `preview.yml`, and
   `preview-cleanup.yml`; if you rename the project, change all three. The name
   lives in the workflows rather than in a repository variable because GitHub
   does not pass variables to pull request workflows from forks, and the build
   and deploy must agree on the canonical preview URL.

4. Keep `WEB_REF` in `.github/workflows/validate.yml` at the trusted
   `aicsbench/web` commit previews should render. Bump it with the website;
   it is intentionally independent of the submission PR.

If the secrets are absent or the deploy fails, the trusted workflow uploads
the full site as `preview-site-pr-<number>-<head-sha>` and labels the comment
"artifact only". If a live deployment succeeds, the full site is in the
`preview-<head-sha>` artifact from the `validate` run, with `index.html` at
`site/index.html`; the separate `preview-site-pr-*` artifact is only uploaded
for an artifact fallback.

### Cloudflare Pages project settings

- Set **Preview deployments retention** to 30 days as a backstop for previews
  whose cleanup did not run. The cleanup workflow is the primary expiry.
- Treat the preview as maintainer-only. The pages are `noindex`; if the data
  must not be public before merge, put the Cloudflare Pages project behind
  Cloudflare Access.
- Do not attach the production custom domain to this project. The branch
  aliases stay on `*.pages.dev`.

### Cloudflare Pages size limit

Cloudflare Pages rejects any single asset over **25 MiB**. The website's
DuckDB-WASM bundle is about 40 MiB, so the live deploy omits files over that
limit. The Compare page then shows its static fallback ("Could not load the
comparison engine"); task and run pages are unaffected. The full site,
including the WASM files, remains available in the `validate` run's
`preview-<head-sha>` artifact under `site/` (or in the `preview-site-pr-*`
artifact when live hosting fails). Serve that folder locally if you need the
interactive Compare view.

## Retention

- The hosted `pr-<number>` deployments are deleted when the PR closes or
  merges (`preview-cleanup.yml`).
- The artifact fallback is kept for 14 days (`retention-days: 14`).
- The build artifact that transfers the site to the trusted workflow is also
  kept for 14 days.
- Cloudflare's preview deployment retention (30 days) removes anything the
  close hook misses.
- A closed PR can be reopened; the next `validate` run recreates the preview
  and updates the comment.

## Manual review checklist

- Open each submitted run page and confirm model, harness, task/version,
  stack versions, and the expected trial count.
- Compare pass/fail/timeout totals and tier against the submitted bundle.
  Unknown metrics must show as unavailable, not zero.
- Open the task page or Compare view and confirm the submitted runs are
  discoverable under the appropriate Community or Verified filters.
- Check links and layout at desktop and mobile sizes.

The preview supplements CI and maintainer review. It never marks a run
Verified automatically; that still requires a maintainer edit to
`verified-runs.txt`.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| No preview comment | The PR's `validate` run may not have completed, or the PR is from a fork and the run's head is no longer current. Open the `validate` run. |
| "guard has not passed" | The `guard` check for the exact head SHA must succeed. Re-run it if it was cancelled. |
| "artifact only" | Cloudflare secrets are absent or the deploy failed. The comment gives the deploy reason when available; otherwise inspect the `preview` workflow log. The artifact is still usable. |
| "Any earlier preview is stale" | Validation or the build failed for the current head. Fix the bundle and push; the comment updates in place. |
| Base moved warning | Another PR merged after the build. Push an update to rebuild against the new base. The preview still shows the exact tested merge. |
| Preview URL 404 | The PR was closed and the deployment was deleted, or the Cloudflare project has not been created yet. |

## Limits

- The preview is data-only. UI changes come from `aicsbench/web` and its pinned
  `WEB_REF`; a Web PR is not previewed here (see `aicsbench/web#11`).
- Live previews omit files over Cloudflare Pages' 25 MiB limit, so the
  interactive Compare page shows its static fallback. The artifact fallback
  includes the full site for the interactive Compare view.
- A conflicting PR has no merge commit, so there is nothing to build.
- The preview is not a substitute for `validate`, `guard`, or maintainer
  review, and it never changes production.
- Live hosting requires the Cloudflare setup above; the artifact fallback is
  the supported no-setup path.
