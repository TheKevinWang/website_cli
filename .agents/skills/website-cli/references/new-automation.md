# Create or extend a Website CLI automation

Define the CLI and Python inputs, typed results, errors, effects, and resource
needs for one operation. For an existing integration, extend its registered
client and dispatcher. For a new package, depend on `website-cli-community` and
register a factory in its metadata.

```toml
[project.entry-points."website_cli.sites"]
example = "example_cli.module:definition"
```

Return a `SiteDefinition` with the client factory, CLI registration, and operation
bindings. Have the CLI call the registered client through `execute_site` and have
the Python method call the same binding through its runtime. Keep backend imports
out of help and browserless command paths. The complete Community checkout contains
both patterns in `examples/src/website_cli_examples/__init__.py`. Hacker News
uses HTTP and Quotes to Scrape uses a browser. [CLI dispatch](../../../../src/website_cli/cli.py)

Give argument validation to the binding so invalid input fails before dispatch or
resource acquisition. Declare browser requirements consistently in
`requires_browser` and `resource_needs`. Use the resources available through
`OperationContext`. Keep operation deadlines and individual website step
deadlines separate. If adding a stream, define how resources are cleaned up when
the consumer stops early. [Operation bindings](../../../../src/website_cli/operations.py)

For a new browser interaction, inspect it with a disposable profile and a local
fixture or an authorized test environment. Identify stable selectors, navigation
and readiness conditions, and visible outcomes. Capture only the evidence needed
and keep sensitive values out of traces. If direct observation is unavailable,
use fixtures or existing snapshots and record which behavior remains unverified.

For an operation that changes remote state, verify the outcome before retrying
after a timeout or a failure to extract or deliver the result. Keep named action
logs and optional output in the shared facilities when the workflow needs them.
[Action logs](../../../../src/website_cli/run_logging.py) · [Execution artifacts](../../../../src/website_cli/artifacts.py)

Exercise the affected CLI and Python paths on the same controlled inputs. Cover
invalid arguments, results and errors, and the relevant lifecycle or cancellation
boundaries. For a new or changed distribution, install it in a clean environment
and run `website-cli modules list` and the delivered command from outside the source
tree. The complete checkout includes controlled CLI tests in
`tests/test_example_cli.py`.
