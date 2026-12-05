# Catalog page

Source lives in `web/catalog/`. It reads the raw `catalog/` files of
`main-marek` from GitHub (`apps.yaml` first, then one `repositories/<name>.yaml`
per app opened, and `status/` for catalog health) and parses them with the
contract's reader, `tools/catalog-contract/parse.mjs` and `schema.mjs`. There
is no generated index and nothing names a catalog commit.

Reader and transport checks:

```
node tools/catalog-browser/test_catalog.mjs
```

## Staging and deployment

Stage the public artifact into a **new** directory (staging refuses an existing one):

```
python3 tools/catalog-browser/stage.py /tmp/am-catalog-public
```

The artifact is the allowlist in `stage.py` (the page, its stylesheet and
modules, `parse.mjs`, `schema.mjs`, `platforms.json`) at their source paths,
plus a root redirect keeping query and hash, and `.nojekyll`.

`.github/workflows/catalog-pages.yml` runs the browser checks on pushes to
`browser-review` that touch the catalog page or its inputs, and on dispatch
from `browser-review` or `main-marek`. It stages and uploads the Pages bundle
for deployment to https://mareklangiewicz.pl/AM/ when dispatched on
`main-marek` with `deploy=true` and `CATALOG_BROWSER_ENABLED=true`:

```
gh workflow run catalog-pages.yml --ref main-marek -f deploy=true
```

`tools/release/release.py plan` says whether the deployed `schema.mjs` matches
HEAD's, so a contract change is not left with an old page.

## Browser smoke suite

```
cd tools/catalog-browser
npm ci
npx playwright install chromium
npm run test:e2e
```

Nine journeys (`e2e/`) run in headless Chromium at desktop 1280×900 and mobile
390×844 against the staged public artifact. Playwright intercepts catalog requests
and responds with the checked-in YAML examples from the catalog contract. The
suite exercises browsing, search, keyboard navigation, layout, release links,
and browser history. It also checks fetch failure and retry, obsolete requests,
Git refs and file contents, recipe labels, shared apps, catalog health, and how
the page displays stale and never-collected repositories. The suite keeps
screenshots and traces on failure.

Against the public site after a deployment:

```
CATALOG_BASE_URL=https://mareklangiewicz.pl/AM CATALOG_APP=0x808 npm run test:e2e
```

Desktop Firefox, optional: `npx playwright install firefox` then
`CATALOG_FIREFOX=1 npm run test:e2e -- --project=firefox`. Mobile emulation is
not a physical-device or screen-reader check; Marek's steering (November 8,
2026) puts a pleasant practical UI first, WCAG advisory.
