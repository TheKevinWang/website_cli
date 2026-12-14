# Migrate or audit an existing automation

Record the compatibility scope before replacing an implementation. Capture the
supported CLI and Python paths, help and argument handling, exit codes and
outputs, saved sessions and profiles, resource ownership, timeout behavior, and
cleanup. Include only the paths affected by a scoped change. Exercise the old
and new entry points with the same controlled inputs and record deliberate
behavior changes.

Map responsibilities to the framework components that will actually perform
them. Share one command implementation and typed operation path. Use the
runtime's selected runner, browser lifecycle, and account or proxy provider where
appropriate. Keep site-specific policy in the integration. Shut down a duplicate
mechanism only after verifying that the framework path has taken over its work.
For a full migration or audit, record affected entry points, delegated
responsibilities, evidence, and remaining gaps. [Runtime](../../../../src/website_cli/runtime.py)

Preserve access to existing saved sessions and use one authoritative repository.
Keep account selection explicit. Test that borrowed sessions detach and owned
sessions stop through their selected lifecycle. Check what happens to stored
records, browser profiles, and recovery information on close, deletion, and
cleanup failure. Use strict fakes to check that resources are usable for the
declared lifetime and that early stream exit or cancellation settles cleanup.
[Session repository](../../../../src/website_cli/sessions/browser_repository.py) · [Browser lifecycle](../../../../src/website_cli/browser/lifecycle.py)

Check the integration using the Community packages and backends it declares.
Verify installed discovery and affected entry points. Report which checks used
fixtures, installed packages, local browsers, or authorized live environments,
and record any relevant cases that remain unverified.
