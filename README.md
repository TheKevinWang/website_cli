# Website CLI

Website CLI is a Python framework for automating tasks across multiple websites,
especially when you need to sign in with different accounts. It gives you one
place to manage account selection, browser sessions, proxies, and batch jobs
so you don’t have to rebuild that logic for every site.
The companion [`$website-cli` agent skill](.agents/skills/website-cli/SKILL.md)
helps coding agents build and extend site integrations and migrate existing
automations to the framework. 

In each site module, you write the steps for signing in and performing tasks
using the site’s API or a browser. You implement each task once and can run it
from the command line or from Python. For example, the included Hacker News
module uses the same Python code to fetch top stories whether you run
`website-cli hn top --limit 5` or call `await client.run(limit=5)`. See [github-cli](https://github.com/TheKevinWang/github_cli) for a more realistic example. 

## Install

Website CLI requires Python 3.11 or newer. You can install site integrations,
browser backends, and resource providers as ordinary Python packages.

Use the complete source checkout for the example and plugin paths below. The
core source archive includes the framework and the agent skill. The distribution is named
`website-cli-community` and provides the `website_cli` Python package and
`website-cli` command. Use a dedicated virtual environment because other
editions can provide the same files. The examples and plugins install separately.

From the checkout root in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install . .\examples
website-cli --help
website-cli --json modules list
website-cli --json hn top --limit 5
```

Hacker News uses its public API. The other example reads a JavaScript-rendered
list from the Quotes to Scrape sandbox.

```powershell
python -m pip install .\plugins\zendriver
website-cli --session demo --json quotes list --limit 25
website-cli --session demo sessions close quotes
```

The Zendriver backend uses locally installed Chrome or Chromium. Launching an
owned Chrome process requires Windows or Linux with pidfd and procfs support. Normal
operations can reuse a named browser until it is closed. For an existing browser,
`--cdp http://127.0.0.1:9222` accepts a loopback Chrome DevTools endpoint and
detaches when the command finishes. A borrowed browser stays open.

For Camoufox, install the Python package and fetch its browser:

```powershell
python -m pip install .\plugins\camoufox
camoufox fetch
$env:WEBSITE_CLI_BROWSER_BACKEND = 'camoufox'
$env:WEBSITE_CLI_BROWSER_KIND = 'camoufox'
website-cli --session firefox-demo --json quotes list --limit 25
Remove-Item Env:WEBSITE_CLI_BROWSER_BACKEND, Env:WEBSITE_CLI_BROWSER_KIND
```

Camoufox opens a browser for each operation and reuses the named profile on disk.
It supports main-world evaluation through Playwright. Chrome supports both
main-world and isolated evaluation. The public snapshots cover visible controls
in the main document. Use browser-specific commands only where their capabilities
are documented.

Chrome is the default. Camoufox shutdown can depend on the browser build.
The Windows profile reuse fixture passed with Camoufox 159.0 beta 43.

## Configure optional Spinneret leases

Install the SDK from TikHub's public tag along with the provider. This selects
the correct project even though the SDK's package name is already used on PyPI.

```powershell
python -m pip install "spinneret @ git+https://github.com/TikHub/Spinneret@v0.1.5#subdirectory=sdk/python" .\plugins\spinneret
```

Use a running [TikHub Spinneret server](https://github.com/TikHub/Spinneret)
and set `SPINNERET_URL` and `SPINNERET_TOKEN` in the environment. For a site such
as the Quotes example, configure a matching Spinneret site and client, and
configure its identity and proxy pools. The earliest allowed lease expiry is
the operation timeout plus 15 seconds for cleanup.

```toml
[providers.spinneret]
client = "website-cli"
# Optional fields: url, token_env, node, endpoint_group

[sites.quotes]
proxy_source = "spinneret"
timeout = 30
```

Save the configuration under `WEBSITE_CLI_CONFIG` or the default user config
directory. Use `account_source = "spinneret"` for a site that consumes a managed
account. Deliver the optional `key` and `login` fields and a `secrets` object of
string values in Spinneret's credential values. A proxy-only configuration
still consumes a scheduling identity on the server. Configure a pool of
placeholder identities without account secrets for that use.

The provider releases leases after normal operation cleanup. Deadlines and lease
expiry bound the allocation. Persistent managed browser hosting and crash fencing
require server capabilities outside the public lease API.

## Development

The public edition uses `website-cli-public` for its default user data and
configuration directories. `WEBSITE_CLI_DATA_DIR` and `WEBSITE_CLI_CONFIG` can
select independent test locations. Install the examples as shown above and the dependencies from the `dev`
group in pyproject.toml. Run `python -m pytest` from the checkout root. Browser development uses dedicated
loopback fixtures and disposable profiles.

[Third-party notices](THIRD_PARTY_NOTICES.md)
