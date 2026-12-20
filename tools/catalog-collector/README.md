# Catalog collector

The catalog is the `catalog/` directory on `main-marek`
([format](../../docs/catalog-format.md), [schema](../../schemas/catalog.schema.yaml)):
`apps.yaml`, one `repositories/<name>.yaml` per GitHub repository, and
`status/runs.yaml` and `status/statistics.yaml`. Hosts (`modules/catalog-yaml.am`)
and the catalog page read those files raw from GitHub, with no pins, refs or
snapshots between them and `main-marek`
([ticket 24](../../docs/track/catalog-simplification/issues/24-cut-over-to-the-simplified-catalog.md)).
The collector maintains the facts. Hand edits enroll or retire apps.

## A collector run

`.github/workflows/catalog.yml` is scheduled for 00:17 and 12:17 UTC
(`17 0,12 * * *`) and also runs on dispatch. Runs never overlap. One
job invokes `catalog_run.py` with `contents: write`. The command reads the
checkout of `main-marek`'s tip, picks the repositories whose data is oldest
(never-read first, then the newer of `observed_at` and `failed_at`) and reads one
page of releases for each. It writes the changed documents to a temporary directory
on the runner and keeps the deletion list, base index hash and run summary in
memory.

The command checks each candidate document with the host's reader, then commits
`catalog/` on top of `main-marek`'s tip and pushes with the job's `GITHUB_TOKEN`.
A push rejected by a newer commit is redone on the new tip, up to 5 times.
A candidate that fails validation commits only its run summary, with
`stop_reason: internal`.

Locally, against saved GitHub answers and a scratch remote:

```sh
python3 -B tools/catalog-collector/catalog_run.py --checkout . --scratch /tmp/catalog-run \
  --evidence /path/to/saved-responses --remote /tmp/test-remote.git --run-id 1 --attempt 1
```

Use a new scratch directory for each run. Saved answers are
`<repository id>-releases.json` plus `<repository id>-receipt.txt`.
Without `--evidence`, the command reads GitHub (`GH_TOKEN` if set).

Pause collection with `gh workflow disable catalog.yml`.

To roll out the shared observation clock, ship the readers, deploy the catalog
page and update AM on the hosts before setting the Actions repository variable
`CATALOG_SHARED_CLOCK=true`. The next run migrates each repository it successfully
reads. Subsequent runs detect the clock in `apps.yaml` and continue using it.
If enrollment changes while collecting with the shared clock, the publisher
records the run and keeps the tip's facts and index together for the next run.

## What a run reads and writes

`documents.py` turns what was read into documents and their exact bytes, and
applies retention: the kept releases are the 8 newest tags, the newest stable
tag, the newest tag with a Linux download and the newest tag with an AppImage
for each processor type (`tools/catalog-contract/platforms.json`), with every
release under a kept tag. A release a read did not return stays with its
last-seen `observed_at`, unless the read reached the end of the release list.

`host_catalog.py` holds enrollment and the bounded GitHub reads:

- Enrollment is the app set in `catalog/apps.yaml`, at most 9,000
  repositories. Each app's `repository_id` and `repository` come from the
  repository file its entry points to, and that file's name is its
  repository's. Two names for one repository, a missing file, or a pointer to
  a name in `retired-names.yaml` refuses the run. A run rewrites `apps.yaml`
  for its labels and clock while keeping the enrollment.
- `collection-recipes.txt` lists the recipe declarations ready to install from
  the catalog. Each one's app must be in `apps.yaml`, with the identity its
  repository file holds.
- A batch reads at most 500 repositories (`CATALOG_BATCH_SIZE` repository
  variable to change it) within 750 requests (its Git reads take more than one
  each), a 100-request primary rate
  reserve, 512 MiB of response bytes, 16 MiB per response and 900 seconds.
  401/403/429 and the budgets stop the run (`stop_reason`); no redirects or
  retries.
- Named oversized repositories (`PAGE_SIZES`) ask for smaller pages.
- A recipe that selects by Git (`CATALOG_SELECTION=git-tag`, `git-branch` or
  `git-file`) makes its repository's read include those tags or branch files
  (`git_observations.configuration`, derived from the recipes).
- A repository's own failure (`not_found`, `too_large`, `invalid_response`,
  `transport`) adds `failed_at`/`failed_with` to its document and leaves its
  facts as they were; the next success removes them.

To enroll an app, commit its `apps.yaml` entry and a never-read repository
file (`$schema`, `repository_id`, `repository`, `releases: {}`), by hand: the
next run reads it first. To retire a repository, remove the entries that point
to its file (and its recipes from `collection-recipes.txt`); the next run
deletes the file (Git history keeps it). Add the name to `retired-names.yaml`
so no new repository gets it. An edit to `apps.yaml` that lands during a run
wins: that run's publish keeps the tip's `apps.yaml` and removes nothing. Nothing checks that no recipe still selects from
it any more (`retire_sources.py` did, and went with the v3 tools).

## Host runtime

`catalog-yaml.am` (with `catalog-reader.am`, `catalog-parser.am`,
`catalog-tables.am` and `catalog-yaml-policy.am`) reads
`https://raw.githubusercontent.com/<repo>/main-marek/catalog/…` once per file
per command, validates it, and hands the policy the facts it selects from.
When the shared clock in `apps.yaml` is over 36 hours old, the host warns once
per command that updates may be missing. This uses the existing catalog read.
Selected data older than 14 days still warns separately per app (ticket 23).
Neither warning blocks selection. The installed
runtime uses shell, awk, curl and `sha256sum` for the shared clock.

## Tests and shipping

```sh
python3 -B -m unittest discover -s tools/catalog-collector -p 'test_*.py'   # fast tier
python3 -B -m unittest discover -s tools/catalog-collector -p 'tree_*.py'   # whole-tree tier
```

`test_*.py` never reads the live recipe tree; `tree_*.py` walks every live
recipe or runs the real manager for each, so run it before an upstream merge
and on demand. `test_catalog_run.py` is one run end to end (a fixture checkout,
a bare origin, saved GitHub answers); `test_documents.py` is the writer's bytes.
`tools/fast-tests.sh` runs lint and every fast suite; Long tests
(`.github/workflows/long-tests.yml`) run both tiers and the container e2e on a
`ci/<name>` push.

`tools/release/release.py ship --ci <name>` moves `main-marek` once Long tests
passed on that commit (or on an ancestor that HEAD changes only under `docs/`
and `catalog/`). When HEAD changes `catalog/` or the contract, every `catalog/`
file at HEAD must pass HEAD's awk and node readers first. `release.py plan`
prints what `ship` would do and writes nothing; `release.py watch` follows the
runs. A push that changes only `catalog/` starts no Fast tests run.

Code outside this directory imports these modules:
`tools/recipe-conversion/convert.py` and through it
`tools/upstream-merge/merge.py`, `tools/recipe-reconstruction`'s tests,
`test/e2e/scenarios.py` and the one-time seed under
`docs/track/catalog-simplification/scripts/24/`. Find the current list with
`git grep -n "catalog-collector" -- ':!tools/catalog-collector' ':!docs'`.
Other scripts under `docs/track/` are frozen research records, not kept working.

## Recipe conversion helpers

`bulk_recipes.py` converts shared wrappers to recipe declarations with literal
URL predicates; `bulk_recipe_urls.py` keeps long installers' bodies while
replacing recognized release-selection pipelines with the recipe's own
`CATALOG_*` policy lines (`recipe_declarations.policy_lines`, compiled by
`recipe_policy_source.py`). Both preview by default and write only
with `--apply`. `tools/recipe-conversion/convert.py` uses them, and the
[upstream template recognizer](../recipe-reconstruction/README.md) inventories
a pinned upstream recipe tree:

```sh
python3 tools/recipe-reconstruction/reconstruct.py inventory --recipes-revision COMMIT --summary
```
