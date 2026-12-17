# HealthOS reference — Analytics compatibility

Part of the [technical reference](../REFERENCE.md).

## Analytics compatibility

Connect read-only analytics tools to the `analytics_*` views, such as
`analytics_heart_rate`, `analytics_sleep_sessions`, `analytics_energy_expenditure`, and
`analytics_scalar_metrics`. These views expose projections backed by the Google archive.
Since `20261024_0013` (PostgreSQL), a projection needs a live, unquarantined
`raw_health_data` row with its key, must be unquarantined itself and must pass Google
supersession checks. [Derived tables](data-safety.md#derived-tables) ·
[Record identity](identity-and-versions.md#record-identity)

The current scope includes Apple and Garmin readings relayed by Google through that archive.
Direct [Apple Health](apple.md#apple-health) and [Garmin](garmin.md#garmin-connect-personal-api)
records have separate archives. The dashboard can count their projections, so its value for a
day can differ from a query of these views. The views deliberately retain their Google archive
scope for now.

### Providers each view reads

The [`provider_scope` codes](../../app/core/provider_scope.py) identify the channel through which a provider's records enter HealthOS.

| View | Normalized table | Providers read |
| --- | --- | --- |
| `analytics_active_zone_minutes` | `active_zone_minutes` | `google` |
| `analytics_distance` | `distance` | `google` |
| `analytics_energy_expenditure` | `energy_expenditure` | `google` |
| `analytics_exercise_sessions` | `exercise_sessions` | `google` |
| `analytics_heart_rate` | `heart_rate` | `google` |
| `analytics_heart_rate_variability` | `heart_rate_variability` | `google` |
| `analytics_oxygen_saturation` | `oxygen_saturation` | `google` |
| `analytics_respiratory_rate` | `respiratory_rate` | `google` |
| `analytics_resting_heart_rate` | `resting_heart_rate` | `google` |
| `analytics_scalar_metrics` | `scalar_metrics` | `google` |
| `analytics_sleep_sessions` | `sleep_sessions` | `google` |
| `analytics_steps` | `steps` | `google` |
| `analytics_temperature` | `temperature` | `google` |
| `analytics_vo2_max` | `vo2_max` | `google` |
| `analytics_weight` | `weight` | `google` |

Google relays of Apple and Garmin count as `google`, and the views exclude direct Garmin, FIT, direct Apple, sample, manual and plugin records.

In `analytics_sleep_sessions`, `duration_seconds` is the provider's stated duration when the record supplies one and otherwise the end time minus the start time, whereas the dashboard shows time asleep.

Before, `20261021_0012` left out only quarantined rows
and rows whose raw record was marked deleted or superseded, so a normalized row without a raw row,
or one whose raw row alone was quarantined, still counted in the views (and on the dashboard,
though not in its history). The underlying normalized tables keep every row for auditing, and the
raw JSON remains available for future Pandas/Jupyter, SQL, Grafana, n8n, or
local-agent pipelines. The archive itself has no AI layer; the optional Umay chat reads it only
on request.

### Quarantined rollup records

No raw health record is deleted during quarantine. Migration `20260818_0002` preserves every raw
and normalized row, adds `is_quarantined` and `quarantine_reason`, and creates an analytics-safe
view for every normalized table. Future UPSERTs deliberately do not overwrite quarantine metadata.

The live archive contains 20,165 rollups produced before request windows were fixed to canonical
UTC-minute boundaries. They are identified by all of these conditions:

```sql
data_type IN ('calories-in-heart-rate-zone', 'total-calories')
AND (
  extract(second FROM source_start_time) <> 0
  OR extract(microseconds FROM source_start_time) <> 0
)
```

Their stable reason code is `pre_fix_rollup_non_minute_boundary_v1`. The raw rows remain in
`raw_health_data`; corresponding rows remain in `energy_expenditure` or `scalar_metrics` for audit
purposes. Use the `analytics_*` views for future analysis. If a base normalized table must be queried
directly, add `WHERE is_quarantined = false`.
