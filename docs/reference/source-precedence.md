# HealthOS reference — Source precedence

Part of the [technical reference](../REFERENCE.md).

## Source precedence

When two sources report the same data, the interface shows one and keeps the other visible;
nothing is summed or averaged across sources, so nothing is counted twice. The rule is the
maintainer's decision of 7 November 2026, reviewed after a week:

| Category | What it holds | Default order (`.env`) |
|---|---|---|
| `activity` | workouts (`exercise_sessions`, Garmin activities, Fitbit exercises) and the heart rate, calories and distance measured *inside* a selected workout window | `SOURCE_PRECEDENCE_ACTIVITY=GARMIN,FITBIT,HEALTH_KIT` |
| `health` | everything else: daily steps, sleep, resting heart rate, HRV, SpO₂, continuous heart rate outside a workout, stress, body battery, weight and the other body measurements | `SOURCE_PRECEDENCE_HEALTH=FITBIT,GARMIN,HEALTH_KIT` |

A *source code* is the device platform a record came from, whatever delivered it: Google
records carry `dataSource.platform` (`FITBIT`, `HEALTH_KIT`, `HEALTH_CONNECT`; `GOOGLE` when it is
missing or a value was made from records of several platforms), Garmin rows are `GARMIN`,
direct Apple rows are `HEALTH_KIT`, and owner-entered rows are `MANUAL`. A source the policy does
not list ranks after every listed one
(`GOOGLE` right after them). **To reverse a rule, reorder its line** (`GARMIN,FITBIT` →
`FITBIT,GARMIN`) and restart; the stored rows do not change. Manual entries are never resolved
against device records: the owner typed them, they are shown as they are.

A *conflict* is the same metric from two sources over an overlapping time: the same calendar
day for a daily value, the same minute for a sample, overlapping start/end for a session
(`app/services/identities/source_precedence.py`: `resolve`, `resolve_samples`, `resolve_sessions`). The
observations of a conflict are ordered by the category's list; the first is *selected*, the rest
are *alternatives*, and all of them are returned. Only eligible readings compete for a daily value
([which daily values count](data-safety.md#derived-tables)). A rejected reading leaves the next
eligible source available. A correction replaces its earlier version even when the corrected
value is unusable.

- `GET /api/dashboard` and Umay's `health_archive daily`: each day's `steps`, `sleep_seconds`,
  `resting_bpm`, `hrv_ms` and `spo2` hold the selected source's value (a day only Garmin
  measured shows Garmin's), and `sources[metric]` gives `source`, `label` and `alternatives`
  (`[{source, label, value}]`). A day's `hrv_definition` identifies the selected HRV value
  as `SDNN` or `RMSSD` when known. Each HRV alternative carries its own definition when known.
  The hourly heart chart takes, per minute, the health policy's
  source outside and the activity policy's source inside a Garmin workout window
  (`charts.sources.heart_rate`: `source`, `alternatives`, `activity_windows`,
  `minutes_by_source`). The response carries the policy as `precedence`.
- `GET /api/dashboard/workouts`: every row has `source` (the label: Fitbit, Garmin, Apple Sağlık,
  Manuel), `source_code`, `provider`, `priority` (`primary`/`secondary`), `group` (on a secondary
  row: the id of the primary it overlaps) and `alternatives` (on a primary row: the overlapping
  secondary sessions). A Fitbit auto-detected walk inside a Garmin run is the run's alternative;
  a reversed policy makes the Fitbit session primary. Every alternative overlaps its own
  primary directly. A third source cannot join two otherwise separate workouts.
- `GET /api/devices` and Umay's `devices`: every device has `source_code`, `provider` and
  `precedence` (`{"activity": primary|secondary|unranked, "health": …}`); the response carries
  `precedence` (the policy) and `garmin` (`ok` when the archive holds Garmin records, else `off`).
- `GET /api/garmin/daily`: `precedence` per metric and `policy`.

The interface shows the primary source as a text badge (never colour alone) and the secondary
sources in a collapsed row or "diğer kaynaklar"; the **Cihazlarım** entry of every device says in
which category it is primary. The policy is read from the configuration on every request; tests
pass a `Policy` explicitly.

The history table labels SDNN values in the HRV column and under other sources because they
cannot be compared directly with RMSSD values.

### Apple Health

`HEALTH_KIT` ranks third by default for both categories. The provider identifies how the
record arrived. A Google relay uses `GOOGLE`. Apple file imports and phone deliveries both
use `APPLE`. When both providers
report a daily metric, the Google relay supplies the selected `HEALTH_KIT` value and the
direct Apple value remains an alternative. When the relay has no value, Apple can supply it.
For heart rate, Apple fills minutes with no relayed `HEALTH_KIT` samples. For workouts,
an Apple session that overlaps a relayed `HEALTH_KIT` session by at least half the shorter
duration is attached to it as a secondary copy. If the relay also overlaps a higher-ranked
workout which does not overlap the copy, the relay remains the copy's primary.

Apple is also a candidate for the dashboard profile's weight when enabled. A selected
Google, manual or sample value wins on an equal timestamp, and a newer Apple measurement
can fill the profile. For example, Apple at 09:00 supersedes Google at 08:00. A manual
measurement at 09:00 still wins. The profile labels direct weight as `Apple Sağlık`.

Google can deliver a weight, height or body fat measurement of several sources for the same
instant. The `health` order then decides which one the profile and the body series show:
with the default order the Fitbit's, else Garmin's, else that of `HEALTH_KIT`. A source without a valid
value at that instant leaves the next one available. Two devices of the same platform have no
order; the one whose record name sorts last counts. The others stay in the archive, are not
listed as alternatives and are not mixed in: `conflicting_values` means that the counted
source itself gave different values for that instant. A newer measurement always comes before the
order, whatever its source.

Within the direct Apple steps candidate, nonoverlapping intervals from different devices
can fill one hour. Two 1,000-step half-hours that meet at 08:30 total 2,000. When two
devices overlap, only the largest competing device total contributes. An hourly bucket
without within-hour timing uses the largest device total for that hour. The two channels
also compete within each hour. When the export contributes 1,000 at 08:00 and Health
Auto Export contributes 1,500 at 10:00, both hours contribute to a 2,500-step day. With
a daily bucket, channels still compete for the whole day. A daily bucket without
within-day timing cannot add to a competing 1,000-step interval on that day.

For direct Apple sleep, the reader groups fragments in the same source and channel into a
session when the gap is less than one hour. A gap of one hour or more starts a new session.
Awake fragments can extend the session, and only the union of asleep intervals contributes
sleep time. In-bed fragments are excluded.
The session is assigned to the local calendar day it ends, including daytime sleep.
Disjoint sessions can contribute across devices, channels and representations. A
00:00–07:00 Watch sleep and 13:00–14:00 phone nap contribute eight hours. If the phone
instead reports 06:00–08:00, the overlapping representations contribute seven hours.
Overlapping summary revisions with the same ending instant and provenance contribute only
the latest archived value. A summary needs a reported asleep quantity to contribute.
Garmin and Fitbit through Google also use the local ending day. They assign each
provider-supplied session to that day. For example, Apple treats 21:00–23:00 and
01:00–03:00 as two sessions, one on each ending day. Garmin and Fitbit give the same
daily totals when the source reports those two sessions. With a thirty-minute gap between
21:30–23:30 and 00:00–05:30, Apple joins the fragments and counts all the sleep on the
second day. If Garmin or Fitbit reports these intervals as two sessions, each counts on
its own ending day.
[Apple Health](apple.md#apple-health)

### Sleep sessions and the main sleep

The sleep session view groups whole intervals by the local date of their end, including
daytime sleep and sessions that cross midnight. It uses the dashboard's selected source
for each wake date. Other sources appear with their own daily values and session counts
when available. The day's total comes from the selected source's daily reader.

The `main_sleep/1` rule ranks sessions with a known asleep duration first. It then ranks
by the largest asleep duration (elapsed duration when asleep duration is missing),
largest elapsed duration, latest end, and smallest session key. The first session is
main if its ranking duration is at least three hours. All other sessions are additional,
including every session on a day without a main sleep. Additional sessions that
overlap the main sleep are marked. A session whose end is not after its start never
takes part in the rule.

Elapsed duration and overlap use UTC instants, so a daylight-saving change affects
the displayed local times and offsets without changing how elapsed time is measured.

A user can select a listed session as the main sleep, including sessions shorter than three
hours, or restore automatic selection. Each change appends a choice event and leaves the
archive unchanged. A choice names one session by provider, source, method (`method_version`)
and UTC bounds. For each wake date, only the latest event for the selected source whose session
ends on that date decides: `main` makes its session the main sleep and `auto` applies the rule.
When the latest event is `main` and its session is no longer listed exactly once (its times
changed, or another session of the day now has the same key), the rule applies and the day
reports `choice_stale: true`. An earlier event never takes its place. A session cannot be
chosen when its end is not after its start, when another listed session of the day has the
same key (two Apple devices can report identical bounds), or when its source name is longer
than 128 characters; the view lists it with `choosable: false` and `unchoosable_reason`.
A day with a stale choice and no choosable session keeps its stale mark until a session can be chosen again.
