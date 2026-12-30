# Changelog

## Unreleased

### Fixed

- An unknown path or a wrong method of the public API now answers with the documented error shape: `code`, `message` and `request_id`, instead of `{"detail": ...}`. A `405` keeps its `Allow` header.
- A click on a form button that goes to a site off the list now returns the refusal: HTTP 403 with the name of the refused site, the same as for a link click. Before, the page read that follows the click could fail first. The client then got HTTP 500 `internal_error` instead. The refused server still gets no request. A page read that fails with no refused site stays an error.
- An action on a marked element that fails after a refused site is recorded now returns that refusal: HTTP 403 with the name of the site, instead of `action_failed`.

### Changed

- A long process no longer keeps one lock per site it ever saw. The per-host throttle dicts and the robots lock dict are pruned while the process runs. A lock that is held, or that has waiters, stays.

## 0.1.5 - 2026-12-28

A page that never answers no longer stops the browser pool. A run no longer works on a site outside its list of allowed origins. The stack refuses to start while the database address or the search secret still holds an example value. If yours does, change it before you upgrade. The steps for the database password are in the Fixed section below.

### Fixed

- LeashByte now refuses to start while the database DSN or the SearXNG secret still holds the example placeholder. Compose refused only an empty value, so a partly edited `.env` could run a live stack with a public placeholder password. The refusal names the setting to replace. The API container now carries the SearXNG secret, so the check reaches the stack.
- If your database volume already holds the placeholder password, change it in three steps, while the stack runs. Choose a hex value from `openssl rand -hex 32`: the password goes into the database address exactly as you type it. First, run `docker compose exec run-store psql -U leashbyte -c '\password leashbyte'` in the stack folder. It asks for the new password twice. Second, put the same value in `.env` as `LEASHBYTE_POSTGRES_PASSWORD`. Third, run `docker compose up -d` so the containers use it.
- A site that is slow to send its `robots.txt` no longer locks the `robots.txt` checks for other sites. Each site now has its own lock. LeashByte keeps the rules for one hour, for a maximum of 1,000 sites.
- A page that never answers, such as one with an endless script loop, no longer blocks the browser pool. Page reads had no time limit, and they held the locks that `DELETE`, the lease clean-up and other clients needed, so any site an agent visited could take the pool down until a restart. Now the call returns HTTP 504 with the code `page_unresponsive` after about 10 seconds, and the session is closed. If Chrome doesn't close within 5 seconds, we kill it.
- `DELETE` and the end of a lease close the browser right away, even while an action is running. That action returns an error.
- Opening a session no longer makes other clients wait until its start page has loaded.
- Node names, roles and input types survive a page that rewrites them: the browser reads them through its own protocol instead of the page's scripts. `role` is now bounded and redacted like names, and an input type reads as the browser reads it.
- A credential fill that starts while a navigation is still pending waits for that navigation, instead of closing the session at the read limit.
- A CDP connect that lands while the session is closing returns HTTP 503 with the code `cdp_unavailable`, instead of an internal error.
- A popup that closes before its server answers no longer delays the snapshots that follow it.
- A cancelled session open checks for a leftover Chrome a second time, after a short wait, so most browsers that finish starting late do not survive.
- A relative `LEASHBYTE_BROWSER_PROFILE_ROOT` is made absolute when the settings load, so the cleanup that stops Chrome can always see it.
- The page title takes the same path as the page text: we redact secret values from it, and we cut it at 300 characters.
- The address guard now denies three more destinations that are not public web addresses. They are Azure's platform service (`168.63.129.16`), the retired 6to4 relay anycast range (`192.88.99.0/24`) and the old site-local IPv6 range (`fec0::/10`).
- An agent run no longer works on a site outside its list of allowed origins. A click on a link to such a site was sent first, and the run only stopped when the worker read the page it landed on. Now a navigation to such a site stops before the request goes out, and a redirect that lands on such a site is sent and then refused. Every refusal names the origin.
- The run now counts the tokens of a model reply that fails the action schema. Before, the reply spent its tokens and the run recorded none of them.
- A wait or a scroll offset that arrives as a float or as a string is clamped like an integer, so `"5000"`, `"5000.9"` and `5000.9` all become 2000. A value that is not a number still fails. The clamp reads its bounds from the field declarations, so one place holds them.
- The worker now waits for the vault and the browser pool to answer before it claims a run. The wait is bounded at two minutes. A run queued before a reboot is less likely to fail while Chrome is still starting. If one of them does not answer in time, the worker names it in its log and claims runs anyway.
- A run store that cannot be reached, or a database address the store cannot read, reports "not ready" instead of raising an error that reaches the client.

### Added

- `POST /v1/browser/sessions` takes an `allowed_origins` field. A main-page navigation to an origin outside that list is stopped before the request is sent, and the action that carried it reports `origin_not_allowed` with the origin it refused. The browser follows a redirect on its own, so a redirect that lands outside the list is sent, and the page is then refused. Images, scripts and frames are not held to the list. An empty list sets no limit. Both SDKs carry the field.

### Changed

- The design document now states the credential-fill limit: after a fill, scripts on the allowed site can read the value and send it anywhere. The roadmap carries the same limit. Two stale roadmap lines are gone: the SearXNG secret is validated at start, and mail to the leashbyte.com addresses is verified.
- The agent worker configures logging at start, so its own log lines reach `docker logs`. Before, only WARNING and above did, and the start and the service wait were invisible.
- A page that blocks its main thread for more than 10 seconds, or that needs more than 20 seconds for a snapshot, now loses its session. Before, the call waited. A server that is slow to respond to a navigation still gets the full navigation timeout.

## 0.1.4 - 2026-12-04

A dependency update for two security advisories.

### Security

- The locked `lxml-html-clean` moves from 0.4.6 to 0.4.7, which fixes GHSA-vfhw-gfwp-vxfj and GHSA-5gvf-7wqf-r4cv. It comes in through `trafilatura` and `justext`, but the cleaner never runs in LeashByte: our code doesn't call it, and the only call on that path is inside `justext`'s own `justext()` function, which `trafilatura` doesn't use. So we don't believe LeashByte was exploitable through either advisory. The update still takes the old version out of the lock file and the Docker images. Nothing in the dependency chain pins `lxml-html-clean`, so a fresh `pip install` of `leashbyte` already resolves the newest version. To update an existing environment, run `pip install -U lxml-html-clean`. If you run the Docker stack, rebuild it with `docker compose up --build -d`.

### Notes

- There are no code changes. The Python and TypeScript SDKs get the new version number only, to keep all the packages in step.

## 0.1.3 - 2026-11-11

The whole stack now comes back after a reboot.

### Fixed

- Every service in the default `compose.yaml` stack has `restart: unless-stopped`. Before, only the agent worker and the model relay had a restart policy, so after Docker or the host restarted, the API, the MCP server, the browser pool, the vault, PostgreSQL and SearXNG stayed down until you started them by hand. A service you stop yourself still stays stopped.

### Notes

- Docker doesn't apply `depends_on` when it restarts containers, so the services can start in any order. The API and the MCP server connect to their dependencies on each request, and the agent worker exits and is restarted until PostgreSQL is ready, so the stack settles by itself.
- A `git pull` alone doesn't change a running stack. Run `docker compose up -d` again and Compose recreates the containers with the new policy. A stack you brought up once to try LeashByte will now start at every boot too, so take it down with `docker compose down` if you don't want that.
- There are no code changes. The Python and TypeScript SDKs get the new version number only, to keep all the packages in step.

## 0.1.2 - 2026-11-10

Agents can now read the page they are on.

### Added

- Snapshots and agent observations carry the rendered text of the page in reading order, as `text`, cut at 4,000 characters, with `text_truncated` set when we cut it. Secret values are redacted from it the same way as element names. Before, the model only saw the title and the names of links, buttons and form fields, so it could not answer a question about a paragraph or a price.

### Changed

- The agent prompt tells the model to answer only from the observation and to fail when the answer isn't there, rather than guess.
- The schema we send to Claude now states the numeric and length limits in the field descriptions, since the API doesn't accept them as constraints. Waits and scroll offsets outside their limits are clamped instead of failing the run.
- When a model reply fails validation, the run error now says which check failed (for example `string_too_long at result`), without any of the reply text.
- An Anthropic key file that the worker can't read now gives a clear run error and a warning at start. The README explains the access the file needs.
- Element names are redacted before they are cut, so a secret can't show up in part at the cut.
- README links point at the release tag, so the PyPI page doesn't change under you.

## 0.1.1 - 2026-11-10

The first release on PyPI, as `leashbyte` and `leashbyte-sdk`. 0.1.0 was a GitHub-only release and was never uploaded to a package registry. There are no code changes.

### Changed

- The READMEs and the project site now give the PyPI install lines.
- `leashbyte` now requires `leashbyte-sdk>=0.1.1,<0.2`. Before, it accepted any version.
- The TypeScript SDK is on npm as `leashbyte` 0.1.1. Its code is the same as the `v0.1.1` tag. We published it from a later commit that only changes the docs, so the README in the package gives the npm install line.

## 0.1.0 - 2026-11-10

First public source release.

### Added

- Web search through a separate SearXNG service.
- Page fetch with Markdown, cleaned HTML and parsed JSON output, with time, size and redirect limits.
- Destination checks on fetch and browser traffic, so neither can reach internal addresses by default.
- Isolated Chrome sessions with named profiles, page actions and short-lived CDP access.
- An encrypted credential vault that only fills a credential on the exact origins it's granted to.
- Goal-driven agent runs with limits, cancellation, run records and artifacts.
- A local run viewer.
- An MCP server with stable search, fetch, browser and run tools.
- Python and TypeScript SDKs.
- A Docker Compose stack for local use, and a static project site.
- API key authentication, a security policy and Apache-2.0 licensing.

### Notes

LeashByte is pre-alpha. Install it from GitHub and run it with Docker Compose. The PyPI and npm packages aren't published yet and the project site isn't deployed. [Known limits and next steps](docs/ROADMAP.md) lists what's still open.
