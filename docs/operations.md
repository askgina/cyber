# Operating the hosted Cyber instance

This runbook is for maintainers with access to the hosted service. For a credential-free checkout, start with the [local quickstart](../README.md#local-quickstart). For how the build and the Worker fit together, read [how Cyber works](architecture.md).

## Deploy and publish are separate

- **Worker deploy:** [`deploy.yml`](../.github/workflows/deploy.yml) deploys from `main` for changes under `site/`, `worker/`, `container/`, and to `wrangler.jsonc` or package files. GitHub Actions uses `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`.
- **Hourly publication:** the Cloudflare Worker triggers Builder at `:07` UTC. Builder downloads `main`, restores caches from `state.tar.gz`, and generates the data, pages and search documents. The Worker writes the generated output to R2 (`breach-ledger-state` for site data and `breach-ledger-ai-search` for search documents). Generated pages become visible when the Worker publishes the pages manifest. A pipeline-only merge does not deploy the Worker; it takes effect on the next successful hourly build.
- **Gates:** merging requires a PR and the `check` job. It validates curated input, generates committed-snapshot fixtures and exercises the local Worker. This does not validate each hourly publication candidate. [Post-deploy verification](../.github/workflows/post-deploy.yml) checks the live service after a successful deployment. [Build freshness](../.github/workflows/build-freshness.yml) is scheduled at `:43` UTC and fails if the served build is over 75 minutes old when the workflow runs.

## Diagnose a stale build

1. Check the timestamp: `curl -fsSI https://cyber.askgina.ai/data-hot.json`. Compare `Last-Modified` with the expected hourly generation. If the timestamp advances but a page is stale, probe the affected route itself; data freshness alone doesn't verify page publication.
2. Inspect the **Deploy**, **Post-deploy verification**, and **Build freshness** runs in [GitHub Actions](https://github.com/askgina/cyber/actions). If the scheduled freshness workflow did not run, dispatch it manually: `gh workflow run "Build freshness" -R askgina/cyber`.
3. In Cloudflare Worker observability, inspect `breach-ledger` around the expected `:07` tick. Look for the cron invocation, `builder/run`, page bundle upload failures, and `build ok`. Compare `state.tar.gz`, `data.json`, and `pages-manifest.json` upload times in R2 to distinguish a missing build from an incomplete page publish.
4. If a rerun is needed and no build is active, an authorized operator can send `POST /__build` to the hosted Worker with the `BUILD_TOKEN` bearer credential. Keep the token in approved secret storage. Verify the timestamp and affected route after completion; a successful trigger alone is not proof of publication.

`VISITOR_SECRET` and `POSTHOG_KEY` are optional analytics bindings, not local setup inputs. Production bindings are defined in [`wrangler.jsonc`](../wrangler.jsonc); do not point a contributor preview at those resources.

## Incidents added automatically

The hourly build adds an incident when no curated record explains a story that three or more outlets covered, a company's own notice, or an official notice. `pipeline/autocurate.py` asks Workers AI whether it reports a specific cyber incident at a named organisation. It asks at most 25 questions per build and asks about each story or notice only once.

- **Proxy:** the Builder container cannot use Worker bindings. The Worker therefore gives it `CYBER_AI_URL` (`https://cyber.askgina.ai/__ai`) and `CYBER_AI_TOKEN` (the `BUILD_TOKEN`) when it starts. `POST /__ai` accepts only that bearer credential. The model is fixed in `worker/index.js`; Workers AI usage is billed to the Cloudflare account.
- **State:** accepted incidents are in `pipeline/auto_incidents.json` and the questions already asked are in `pipeline/auto_cache.json`. Both travel in `state.tar.gz`, like the caches.
- **On the site:** automatic incidents carry `"auto": true`. The 7D list marks them "auto", and their pages say "Added automatically from press coverage; not yet reviewed."
- **Curated records win:** when a curated record in `pipeline/incidents.json` covers the same organisation, the build drops the automatic record. To review one, copy it into `pipeline/incidents.json`, remove `"auto": true` and correct it. Keep its `id` so its page address stays the same. Automatic records also expire 90 days after they were first reported.
- **Failures:** if the proxy fails or does not answer within the time limit, the build continues, keeps the automatic incidents it has, asks again next hour and reports the failure in the `errors` of `/data.json`.

## X signals added automatically

Every hourly build reads the public X profile page of each security firm, investigator and media account in `pipeline/x_accounts.json` (`pipeline/xfetch.py`), about one page a second, while the other feeds load. Official accounts belong to the affected organisations and are not read. A logged-out profile page shows the account's 5 newest original posts, without replies or reposts. `pipeline/xcurate.py` skips the posts that have no word about an attack, and asks Workers AI, through the same `/__ai` proxy, whether each of the others reports a specific cyber incident at a named organisation or project. It asks at most 60 questions of up to 4 posts per build and asks about each post only once.

- **X can break this without notice:** the build reads X's logged-out web pages, the pages a browser without an X account gets. It needs no X account, key or payment, but X can change these pages, limit them, or block the Builder's Cloudflare addresses at any time. When more than half of the accounts give no posts, the build adds a line that starts with `xfetch:` to the `errors` of `/data.json` and keeps the signals it has. X's guest API for timelines (`UserTweets`) gives an account's most-liked posts, not its newest, so the build does not use it.
- **Missed posts:** an account that posts more than 5 times between two builds loses the oldest of those posts. `pipeline/x_fetch_state.json` keeps the newest post seen for each account and counts these gaps. The build log names the accounts with a gap and the accounts that gave no posts.
- **Grouping:** a post about an incident joins the signal, curated or automatic, whose project or aliases name the same organisation or project and whose posts are no more than 90 days away from it. Otherwise it starts a new signal. The role of each post comes from `pipeline/x_accounts.json`, not from the model.
- **State:** automatic signals are in `pipeline/x_auto_signals.json`, and the posts already checked or still waiting for a check are in `pipeline/x_cache.json`. Both travel in `state.tar.gz` with `x_fetch_state.json`, like the caches.
- **On the site:** automatic signals carry `"auto": true`. The X panel marks them "auto", and their pages say "Added automatically from X posts; not yet reviewed."
- **Curated signals win:** the build adds posts about the project of a signal in `pipeline/x_signals.json` to that signal when it scores it, and never changes the file. To review an automatic signal, copy it into `pipeline/x_signals.json`, remove `"auto": true` and correct it. Automatic signals expire 90 days after their newest post.
- **Failures:** if the pages or the proxy fail, or a time limit runs out, the build continues with the signals it has, checks the waiting posts next hour and reports the failure in the `errors` of `/data.json`.

## Refresh live feeds in a maintainer checkout

Use `python3 pipeline/build_data.py` only when intentionally refreshing from upstream feeds. Run it in a disposable worktree or separate clone: it makes network calls, can be slow or rate-limited, and rewrites the tracked snapshots (`site/data.json`, `site/archive.json`), `pipeline/archive_cache/` and other build state. Review the diff before committing any refreshed artifacts. This command is **not** required for a local preview or a PR check.

The news, translation and ransomware-victim caches (`pipeline/news_cache.json`, `translate_cache.json`, `victims_cache.json`), the automatic incidents (`auto_incidents.json`, `auto_cache.json`) and the automatic X signals (`x_auto_signals.json`, `x_cache.json`, `x_fetch_state.json`) are not in Git. Production carries them between builds in `state.tar.gz`; a local refresh creates them, ignored, starting empty. A local refresh reads the X profile pages too, but adds no automatic incidents or X signals unless `CYBER_AI_URL` and `CYBER_AI_TOKEN` are set. `pipeline/archive_cache/` stays tracked because page generation and the checks read it.

[`docs/baselines/`](baselines/) contains historical measurements and proposals, not current setup or operating instructions.
