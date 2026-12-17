"""Write and read Apple export file packages without touching historical receipts."""

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime

from sqlalchemy import case, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.apple.package import PackageSummary
from app.core.timeutil import as_utc
from app.models import AppleImport, AppleImportPackage, AppleImportPackageMember
from app.schemas.apple import ApplePackage, ApplePackagePage, ApplePreviousUpload

MEMBER_BATCH = 1_000


async def record_package(
    session: AsyncSession,
    import_id: int,
    summary: PackageSummary,
    skipped_elements: Mapping[str, int],
) -> None:
    package = AppleImportPackage(
        import_id=import_id,
        sha256=summary.sha256,
        byte_size=summary.byte_size,
        format=summary.format,
        member_list=summary.member_list,
        member_count=summary.member_count,
        members_listed=len(summary.members),
        skipped_members=summary.skipped_members,
        skipped_elements=dict(skipped_elements),
    )
    session.add(package)
    await session.flush()
    for start in range(0, len(summary.members), MEMBER_BATCH):
        await session.execute(
            insert(AppleImportPackageMember),
            [
                {
                    "package_id": package.id,
                    "position": member.position,
                    "name": member.name,
                    "kind": member.kind,
                    "compressed_size": member.compressed_size,
                    "uncompressed_size": member.uncompressed_size,
                }
                for member in summary.members[start : start + MEMBER_BATCH]
            ],
        )


def _view(package: AppleImportPackage, previous: ApplePreviousUpload | None) -> ApplePackage:
    return {
        "sha256": package.sha256,
        "byte_size": package.byte_size,
        "format": package.format,
        "member_list": package.member_list,
        "member_count": package.member_count,
        "members_listed": package.members_listed,
        "skipped_members": package.skipped_members,
        "previous": previous,
    }


async def package_views(
    session: AsyncSession, import_ids: Sequence[int]
) -> dict[int, ApplePackage]:
    if not import_ids:
        return {}
    packages = {
        package.import_id: package
        for package in await session.scalars(
            select(AppleImportPackage).where(AppleImportPackage.import_id.in_(import_ids))
        )
    }
    if not packages:
        return {}
    history = await session.execute(
        select(AppleImportPackage.sha256, AppleImportPackage.import_id, AppleImport.started_at)
        .join(AppleImport, AppleImport.id == AppleImportPackage.import_id)
        .where(
            AppleImportPackage.sha256.in_({package.sha256 for package in packages.values()}),
            AppleImportPackage.import_id <= max(packages),
        )
        .order_by(AppleImportPackage.import_id)
    )
    first: dict[str, tuple[int, datetime]] = {}
    counts: Counter[str] = Counter()
    views: dict[int, ApplePackage] = {}
    for digest, import_id, started_at in history:
        first_id, first_started_at = first.setdefault(digest, (import_id, started_at))
        if import_id in packages:
            previous: ApplePreviousUpload | None = None
            if counts[digest]:
                previous = {
                    "import_id": first_id,
                    "started_at": as_utc(first_started_at).isoformat(),
                    "count": counts[digest],
                }
            views[import_id] = _view(packages[import_id], previous)
        counts[digest] += 1
    return views


async def package_page(
    session: AsyncSession, import_id: int, offset: int, limit: int
) -> ApplePackagePage | None:
    receipt = (
        await session.execute(
            select(AppleImport.status, AppleImportPackage.id)
            .join(AppleImportPackage, AppleImportPackage.import_id == AppleImport.id)
            .where(AppleImport.id == import_id)
        )
    ).one_or_none()
    if receipt is None:
        return None
    status, package_id = receipt
    member = AppleImportPackageMember
    rows = await session.scalars(
        select(member)
        .where(member.package_id == package_id)
        .order_by(
            case({"main": 0, "ecg": 1, "other": 2, "route": 3}, value=member.kind), member.position
        )
        .offset(offset)
        .limit(limit)
    )
    return {
        "import_id": import_id,
        "status": status,
        "package": (await package_views(session, [import_id]))[import_id],
        "members": [
            {
                "name": item.name,
                "kind": item.kind,
                "compressed_size": item.compressed_size,
                "uncompressed_size": item.uncompressed_size,
            }
            for item in rows
        ],
        "offset": offset,
        "limit": limit,
    }
