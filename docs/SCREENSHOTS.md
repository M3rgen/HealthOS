# Screenshots

The actual application interface, captured with the synthetic preview harness in
[`frontend/preview`](../frontend/preview/) (desktop 1440×900, mobile 390×844). No personal
health records are included; every value comes from `frontend/preview/fixtures.cjs`. The
body figure is a generic athlete. The pictures show the default theme, Nile.

## Desktop

![HealthOS desktop dashboard with profile, data connection, daily cards and the last seven days, all synthetic](media/dashboard-desktop.png)

**Overview.** Profile, data connection, today's cards and the last seven days on one screen.

![Overview with a light on the figure's chest and the resting heart rate trend of 14 days beside it, the previous period dashed](media/region-trend.png)

**Region and trend.** The figure's head opens the sleep trend, the chest the resting heart rate and
the feet the steps, over 7, 14 or 30 days. The card covers the connection panel until it is closed.

![60-day change view: an enlarged figure, an estimated weight marked with ≈, and a slider with dots on the days that have a record](media/change-60-days.png)

**60-day change.** "Change" under the figure walks through the last 60 days. Each value says whether
it was recorded that day, carried from the last record or estimated between two records (≈).

![Umay chat bubble open over the dashboard, answering with a weekly summary and a small table](media/umay-chat-desktop.png)

**Umay.** The optional chat bubble answers from your archive and shows a per-turn receipt of what
was sent.

![Step history dialog with a 30-day bar chart, daily values and pagination](media/metric-history.png)

**Metric history.** Steps, sleep and resting heart rate in 30-day pages; missing days stay empty.

![Date picker open from the header, showing October 2026 with the current day selected](media/date-picker.png)

**Date picker.** Open any earlier day from the header; the cards and the seven-day table follow it.

![Appearance dialog with a live preview, the theme gallery with Nile chosen and one installed theme beside it, and the logo presets](media/appearance-dialog.png)

**Appearance.** The theme gallery, then logo, Umay portrait and background presets or your own
image. HealthOS comes with Nile; the gallery also lists the themes you install from the plugin store.
Paper, beside it here, is invented for the picture. A theme is tried on the page before it is applied. The theme and the presets follow you across
devices; uploads stay in the browser.

![Workout detail: an invented run drawn on an invented basemap beside pace, heart rate and elevation charts, summary cards and a legend](media/workout-detail.png)

**Workout detail.** A workout with a recorded track opens with its route on your own basemap,
charts on a time or distance axis and the summary; the charts and the route share one cursor.
The run and the basemap are both invented around 0° N 0° E ([workout map](reference/maps.md)).

## Mobile

<p><img src="media/dashboard-mobile.png" alt="HealthOS mobile dashboard with synthetic records" width="360" />&nbsp;<img src="media/umay-chat-mobile.png" alt="Umay chat on a phone with a synthetic weekly summary" width="360" /></p>

**Phone layout.** The dashboard and Umay at 390×844.
