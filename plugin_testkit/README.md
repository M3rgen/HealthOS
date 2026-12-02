# HealthOS plugin test kit

Install this developer package alongside the HealthOS wheel in your separate test environment.
From a HealthOS checkout, `python -m pip install ./plugin_testkit` installs the kit there.
Enable `healthos_plugin_testkit.pytest_plugin` in the plugin project's `tests/conftest.py`.

`await plugin_host.load(".")` executes trusted local plugin code. Use
`await host.request("GET", "/status")`, `await host.run_job("refresh")` and
`await host.stop()` to exercise registered callbacks. Set up synthetic outbound responses
using `plugin_host.http.respond("GET", "https://example.org/a", body=b"ok")`. Pass
`settings={...}` and `secrets={...}` to load. Secret files live under pytest's private temporary
directory. The archive retains versioned synthetic records across host restarts.
Register `daily_metrics=("steps",)` with a daily callback to declare its scope.
Use `DailyValue(..., definition="RMSSD")` for an HRV observation. HRV accepts
`RMSSD` or `SDNN` and SpO₂ accepts `daily_average` or `mean_distinct_timestamps`.
Omit `definition` for other measures. A combined health read requires the definition
when an HRV or SpO₂ plugin value wins.
Use `await host.read_daily(window)` to run matching daily readers against synthetic
data and inspect the cells accepted by the host.
`plugin_host.health.reader_day(origin, observation, registration=registration)` builds a daily
row with a host-generated reader witness. Supply a synthetic `ReaderOrigin` and the matching
`ReaderDailyValue` and `VerifiedDailyReader` from the host's `health_evidence` module.
Add the row to a daily fixture, or supply it as an underlying row when adding a coverage fixture.
`plugin_frontend.render(".", locale="tr")` runs an approved ES module in a small Node
fixture, checking mount, translation, updates and cleanup. Node must be installed for this fixture.

Use a real PostgreSQL instance for migration, role and locking tests and a browser for
viewport, keyboard and accessibility checks. The in-memory fixtures cover author-side logic.
