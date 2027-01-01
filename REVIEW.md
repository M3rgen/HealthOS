# Review instructions

Failure in this repository means that real health data, a secret or a personal detail leaves the
machine it belongs on, or that a record received from a source is lost or overwritten. A finding
that can lead there is always Important.

## What Important means here

- Real health data, a secret, a personal path, an address or a host name in a commit, a test, a
  fixture, a log line or anything the public snapshot receives (rule 7 of the agent instructions).
- A raw record deleted or overwritten, or a migration that destroys data outside `downgrade()`
  (rule 3).
- The interface or the private API reachable beyond loopback, or a public receiver wider than its
  configured host, method and path (rule 4).
- A new external service, or data sent to one without being documented (rule 6).
- A check, limit, guard or test removed, skipped or loosened so that something passes.

## How to report

- A claim about behavior needs a file and a line as evidence.
- If a bug is part of a pattern, say so and name the other places, so every case gets fixed.
- When you review a change again, look at what changed since the last review.

## Always check

- A migration or a module move: does it hold on PostgreSQL (`make test-postgres`), not only in the
  unit suite?
- A value in a test or a fixture that looks measured, such as a sleep time, a workout duration or a
  heart rate series: it must be invented, never copied from a device.
- A new field in an API response: is it in `frontend/preview/fixtures.cjs`, or in `NOT_IN_FIXTURE`?
- An interface change: does the main page still fit the viewport without scrolling (rule 2)?
- A change to `uv.lock`, an image digest or a pinned Action inside a change about something else
  (rule 9).

## Do not report

- The contents of a lockfile, generated files, and what `make verify` or CI already checks:
  formatting, lint, types and function length.

## Cap the nits

Style and naming are a Nit. Report five of those at most.
