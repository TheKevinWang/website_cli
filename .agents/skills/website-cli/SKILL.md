---
name: website-cli
description: Build, extend, migrate, or review site integrations for Website CLI Community. Use for integration development and migration, including new CLI and Python operations.
---

# Website CLI automation development

Develop against the selected Community checkout or installed version. Check its
package metadata and public APIs before reusing code from another edition. The
distribution is `website-cli-community` and the Python import is `website_cli`.

## Choose the workflow

- For a new integration or operation, follow [Create or extend an automation](references/new-automation.md).
- For framework adoption by an existing integration or a migration audit, follow
  [Migrate an existing automation](references/migration.md).
- For a review, use the relevant workflow for the scope requested. Report findings
  before changing implementation unless fixes were requested.

## Share the execution path

Keep site integrations in their own packages. Give each site one installed
`website_cli.sites` entry point and one authoritative operation path shared by the
unified CLI, any standalone CLI, and Python callers. [Site registration](../../../src/website_cli/registry.py)

Define effects and resource needs with `OperationSpec` and use `OperationBinding`
for argument normalization, handlers, results, and errors. Call
`ExecutionRuntime.execute` or `ExecutionRuntime.stream` from the typed client.
Use normalized arguments and the operation's assigned resources in the handler.
[Operation bindings](../../../src/website_cli/operations.py) · [Runtime](../../../src/website_cli/runtime.py)

Keep selectors, login verification, result extraction, and site-specific retry
decisions in the integration. Delegate jobs, resource allocation, browser
lifecycle, and session storage to the framework when those responsibilities
apply. Select optional plugins to match the integration. Verify the selected
backend's capabilities before requiring browser features. [Community setup](../../../README.md)

Keep borrowed browsers open after detaching and stop owned browsers through the
selected lifecycle. Keep each child operation's account and session explicit.
Consume a stream inside its runtime context so early exit and cancellation can
release its resources. Keep secrets out of fixtures, logs, and browser captures.
[Browser lifecycle](../../../src/website_cli/browser/lifecycle.py)
