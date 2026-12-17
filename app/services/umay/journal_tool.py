"""Read current context journal statements for the health archive tool."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.json_values import json_values
from app.db.dialect import database
from app.services.archive import journal_entries, journal_labels
from app.services.interpretation import ArchiveQuery

NOTE = (
    "Kayıt yoksa girilmemiştir, 'yok' değildir. absent: kullanıcı o aralıkta olmadığını "
    "söyledi; unknown: bilmediğini söyledi. Bunlar kullanıcının kendi beyanıdır, ölçüm "
    "değildir. İlaç satırı yalnız kullanıcının kendi kaydıdır: ilaç hakkında yorum yapma, "
    "etkileşim uyarısı ya da doz önerisi verme."
)


async def journal_page(session: AsyncSession, query: ArchiveQuery) -> dict:
    start_date, end_date = query.date_range()
    zone = ZoneInfo(query.timezone)
    start = datetime.combine(start_date, time.min, zone).astimezone(UTC)
    stop = datetime.combine(end_date + timedelta(days=1), time.min, zone).astimezone(UTC)
    async with database(session).private_sql(session):
        entries, _ = await journal_entries(session, start, stop, history=False)
    next_offset = query.offset + query.limit
    page = entries[query.offset : next_offset]
    labels = (
        {label.id: label.name for label in await journal_labels(session)}
        if any(row.label_id is not None for row in page)
        else {}
    )
    return json_values(
        {
            "timezone": query.timezone,
            "start_date": start_date,
            "end_date": end_date,
            "entries": [
                {
                    "kind": row.kind,
                    "answer": row.answer,
                    "event_at": row.event_at,
                    "window_start": row.window_start,
                    "window_end": row.window_end,
                    "score": row.score,
                    "label": labels.get(row.label_id) if row.label_id is not None else None,
                    "precision": row.precision,
                    "entry_timezone": row.timezone,
                    "utc_offset_minutes": row.utc_offset_minutes,
                    "entered_at": row.entered_at,
                    "corrected": row.supersedes_id is not None,
                }
                for row in page
            ],
            "next_offset": next_offset if len(entries) > next_offset else None,
            "note": NOTE,
        }
    )
