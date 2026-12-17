"""Write a full-period v1 ZIP64 sequentially to a binary stream."""

import hashlib
import re
import sys
from collections.abc import AsyncGenerator, Callable, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, ExitStack, aclosing, nullcontext
from dataclasses import asdict, dataclass
from functools import partial
from typing import BinaryIO, TextIO, TypedDict, cast
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

from .catalog import (
    CHUNK_STREAM_COLUMNS,
    GARMIN_EXCHANGES,
    TABLE_CATALOG,
    TableClass,
    binary_columns,
    garmin_exchange_has_content,
    project_row,
    row_class,
    row_columns,
)
from .encode import (
    DIGEST_MODULUS,
    BodyRef,
    BodyValue,
    ByteSource,
    EncodedRow,
    Member,
    TableSchema,
    compact_json,
    decode_json_text,
    encode_row,
)
from .options import DERIVED_LIMIT, OMIT_GPS_HELP, resolve_exclusions
from .privacy import CredentialScanner, ExportSecrets
from .rebuild_contract import (
    DERIVED_DIGESTS,
    PLUGIN_INPUTS,
    REBUILD_KEYS,
    RETAINABLE_DERIVED,
    SAMPLE_RECIPE,
    Limitations,
    limitation_entry,
)

_LINE_BYTES = 1024**3
_BODY_READ_BYTES = 1024**2
_SEGMENT_BYTES = 256 * 1024**2
MANIFEST_BYTES = 8 * 1024**2
_MAX_MEMBERS = 32_768
_TABLE_NAME = re.compile(r"[a-z][a-z0-9_]*\Z")
_AUXILIARY = (
    "schema/plugin-owners.jsonl",
    "tables/provenance/normalized_quarantine.jsonl",
    PLUGIN_INPUTS,
    SAMPLE_RECIPE,
    REBUILD_KEYS,
    DERIVED_DIGESTS,
)
_README = f"""HealthOS full-period export · v1
This package contains all your personal data. / Bu paket tüm kişisel verilerinizi içerir.
This ZIP is unencrypted. MANIFEST.json lists included and excluded data and the checksums.
Table rows are UTF-8 JSON Lines. Binary fields point into files under bodies/.
Credential checks cover known values in raw bytes, standard and URL-safe base64
(with or without padding, all three alignments), lower and upper hex, and JSON escapes.
They also inspect decoded JSON strings (including one nested serialization and UTF-8/16/32).
They cannot inspect compressed or encrypted payloads. Unknown secrets may still be present.
Only credentials of at least 12 UTF-8 bytes are scanned, including their encoded forms.
The export summary lists the settings with shorter credentials by name.
{OMIT_GPS_HELP}
This option also omits rows that depend on the removed evidence, including plugin
projections and their normalized rows. Plugin projection receipts match by plugin_id
and record_id against plugin_records.id or plugin_legacy_archives.canonical_record_id.
The projection's kind and row_id identify its normalized row. See residual_location
for counts of retained rows with recognised position fields. Arbitrary content may
contain more locations.
Exclusions count rows removed by each switch. Fully disabled derived tables are counted
under derived; remaining GPS-dependent rows are counted under omit_gps_files_and_tracks.
When replay inputs are present, disabling derived snapshots retains recorded plugin projection
inputs, sample recipes, rebuild keys and semantic digests. Plugin inputs can contain personal
values. See replay_inputs in MANIFEST.json. If exact replay input is unavailable, the
stored rows are included in both modes and named by replay_limitations.
Daily checks use offline core readers. The package still carries durable plugin data.
Run the standalone verifier with Python 3.12 or later:
  python verify_package.py PACKAGE.zip --manifest-sha256 HEX
Supply the digest saved separately at export to check the original manifest. Without it,
exit 3 reports that the package is self-consistent. Exit 0 means the supplied digest matched.
Exit 1 means verification failed or could not be completed. Exit 2 means invalid arguments.
Sample recipes use IANA time zone data for named zones.

What a successful verification proves
- ZIP member checksums, supported schemas, table counts and digests, and binary extents.
- Archive references, retained source evidence, and declared exclusions and limitations.
- Daily coverage, quarantine decisions, and replay keys and inputs where present.
- A match to the supplied manifest digest in pinned mode.

What it does not prove
- The package's origin or identity without an independently trusted manifest digest.
- That every derived value will rebuild identically. The import compares rebuilt values.
- The contents of original uploads or responses that the package records as unavailable.

HealthOS tüm dönem dışa aktarma paketi · v1
Bu paket tüm kişisel verilerinizi içerir.
Bu ZIP şifrelenmemiştir. MANIFEST.json paketin kapsamını ve sağlama toplamlarını listeler.
Tablo satırları UTF-8 JSON Lines biçimindedir. İkili alanlar bodies/ altındaki dosyalara bağlanır.
Kimlik bilgisi denetimi bilinen değerleri ham baytlarda, standart ve URL güvenli base64
biçiminde (dolgulu ve dolgusuz, üç hizalamada), küçük ve büyük harfli onaltılık biçimde
ve JSON kaçışlarıyla arar. Çözümlenen JSON dizgileri de taranır (bir iç içe kodlama
ve UTF-8/16/32 dahil). Sıkıştırılmış veya şifrelenmiş içerik taranamaz.
Bilinmeyen sırlar pakette kalabilir.
Yalnızca UTF-8 olarak en az 12 bayt uzunluğundaki kimlik bilgileri
ve bunların kodlanmış biçimleri taranır. Dışa aktarma özeti daha kısa kimlik bilgileri
içeren ayarların adlarını listeler.
Seçenek, eklenti izdüşümleri ve normalleştirilmiş satırları dahil, çıkarılan kanıtlara
bağlı satırları da çıkarır. Eklenti izdüşümünde plugin_id sahibini, record_id ise
plugin_records.id veya plugin_legacy_archives.canonical_record_id makbuzunu gösterir.
kind ve row_id normalleştirilmiş satırı belirtir. residual_location, bilinen konum
alanları içeren ve pakette kalan satırları sayar. Serbest içerikte başka konumlar bulunabilir.
Hariç tutulan satırlar, onları çıkaran seçeneğe yazılır. Tamamen kapatılan türetilmiş
tablolar derived, kalan GPS bağımlı satırlar omit_gps_files_and_tracks altında sayılır.
Yeniden üretim girdileri varsa türetilmiş kopyalar kapatıldığında kaydedilmiş eklenti izdüşüm
girdileri, örnek veri tarifleri, mantıksal anahtarlar ve anlamsal özetler pakette kalır.
Eklenti girdileri kişisel değerler içerebilir. MANIFEST.json içindeki replay_inputs bölümüne bakın.
Kesin yeniden oynatma girdisi yoksa kayıtlı satırlar iki kipte de yer alır ve replay_limitations
bölümünde belirtilir.
Günlük denetimler çevrimdışı çekirdek okuyucuları kullanır. Kalıcı eklenti verileri pakete girer.
Bağımsız doğrulayıcıyı Python 3.12 veya sonrasıyla çalıştırın:
  python verify_package.py PAKET.zip --manifest-sha256 HEX
Dışa aktarımda ayrı kaydettiğiniz özeti verirseniz özgün bildirim doğrulanır. Özet verilmezse
çıkış kodu 3 paketin kendi içinde tutarlı olduğunu bildirir. Çıkış kodu 0 verilen özetin
eşleştiğini, 1 doğrulamanın başarısız olduğunu veya tamamlanamadığını, 2 komut seçeneklerinin
geçersiz olduğunu bildirir. Örnek veri tarifleri, adlandırılmış saat dilimleri için IANA
verisini kullanır.

Başarılı doğrulama neyi kanıtlar?
- ZIP dosyalarının sağlama toplamlarını, desteklenen şemaları, tablo satır sayılarını ve
  özetlerini, ikili veri aralıklarını.
- Arşiv başvurularının, saklanan kaynak kanıtlarının ve bildirilen kapsam dışı kayıtlarla
  sınırlamaların tutarlılığını.
- Günlük kapsamın, karantina kararlarının ve varsa yeniden üretim anahtarlarıyla girdilerinin
  tutarlılığını.
- Özet verilmişse, paket bildiriminin o özetle eşleştiğini.

Neyi kanıtlamaz?
- Bağımsız bir kaynaktan alınan güvenilir bildirim özeti yoksa paketin kökenini veya kimliğini.
- Her türetilmiş değerin aynı şekilde yeniden üretileceğini. İçe aktarma yeniden üretilen
  değerleri karşılaştırır.
- Paketin erişilemez olarak bildirdiği özgün yükleme veya yanıtların içeriğini.
""".encode()


class Snapshot(TypedDict):
    isolation: str
    began_at: str


class Application(TypedDict):
    version: str
    alembic_heads: list[str]
    plugin_revisions: list[dict[str, str]]


class Database(TypedDict):
    engine: str
    server_version: str


class Options(TypedDict):
    omit_gps_files_and_tracks: bool
    derived: bool


@dataclass(frozen=True, slots=True)
class ManifestMetadata:
    created_at: str
    snapshot: Snapshot
    application: Application
    database: Database
    source_precedence: Mapping[str, object]
    provider_scope: Mapping[str, object]
    read_context: Mapping[str, object]
    options: Options
    excluded: tuple[Mapping[str, object], ...]
    not_held_at_source: tuple[str, ...]
    residual_location: Mapping[str, int] | None = None
    replay_inputs: Mapping[str, str] | None = None
    replay_limitations: Limitations | None = None


@dataclass(frozen=True, slots=True)
class BodyRow:
    """First-pass row in PK and binary-column order, with the original Garmin kind for content."""

    key: tuple[object, ...]
    bodies: tuple[ByteSource | None, ...]
    exchange_kind: str | None = None


@dataclass(frozen=True, slots=True)
class TableStream:
    """Binary rows come from a repeatable factory in snapshot order, keyed by the full PK."""

    schema: TableSchema
    rows: (
        AsyncGenerator[Mapping[str, object], None]
        | Callable[[], AsyncGenerator[Mapping[str, object], None]]
    )
    bodies: AsyncGenerator[BodyRow, None] | None = None
    retained: bool = False


@dataclass(frozen=True, slots=True)
class Auxiliary:
    name: str
    rows: AsyncGenerator[EncodedRow, None]


@dataclass(frozen=True, slots=True)
class Package:
    metadata: ManifestMetadata
    tables: tuple[TableStream, ...]
    daily: AsyncGenerator[EncodedRow, None]
    auxiliary: tuple[Auxiliary, ...] = ()


class _Pipe:
    """Expose a write-only sink so even seekable destinations use data descriptors."""

    def __init__(self, sink: BinaryIO) -> None:
        self.sink = sink

    def write(self, data: bytes) -> int:
        remaining = memoryview(data)
        while remaining:
            written = self.sink.write(remaining)
            if not written:
                raise OSError("ZIP write made no progress / ZIP yazımı ilerlemedi")
            remaining = remaining[written:]
        return len(data)

    def flush(self) -> None:
        self.sink.flush()


class _MemberSink:
    def __init__(self, name: str, file: BinaryIO) -> None:
        self.name = name
        self.file = file
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, data: bytes) -> None:
        if data:
            self.file.write(data)
            self.size += len(data)
            self.digest.update(data)

    def close(self) -> Member:
        self.file.close()
        return Member(self.name, self.size, self.digest.hexdigest())


class _ZipStream:
    def __init__(self, zip_file: ZipFile, scanner: CredentialScanner) -> None:
        self.zip_file = zip_file
        self.scanner = scanner
        self.members: dict[str, Member] = {}
        self.oversized: list[str] = []
        self.active: _MemberSink | None = None

    def finish_member(self) -> None:
        if self.active is not None:
            current, self.active = self.active, None
            self.members[current.name] = current.close()

    def open(self, name: str, *, binary: bool = False) -> _MemberSink:
        self.finish_member()
        limit = _MAX_MEMBERS if name == "MANIFEST.json" else _MAX_MEMBERS - 1
        if name in self.members or len(self.members) >= limit:
            raise ValueError("Invalid ZIP member set / Geçersiz ZIP dosya listesi")
        path = ZipInfo(name) if binary else name
        if isinstance(path, ZipInfo):
            path.compress_type = ZIP_STORED
        file = cast(BinaryIO, self.zip_file.open(path, "w", force_zip64=True))
        self.active = _MemberSink(name, file)
        return self.active

    def document(self, name: str, data: bytes) -> None:
        if self.scanner.pattern is not None:
            self.scanner.stream(name).feed(data, final=True)
        self.open(name).write(data)
        self.finish_member()


class _BodyLayout:
    def __init__(self) -> None:
        self.segment = 1
        self.offset = 0

    def extents(self, size: int) -> Iterator[tuple[int, int, int]]:
        if size == 0:
            yield self.segment, self.offset, 0
        while size > 0:
            if self.offset == _SEGMENT_BYTES:
                self.segment += 1
                self.offset = 0
            length = min(size, _SEGMENT_BYTES - self.offset)
            yield self.segment, self.offset, length
            self.offset += length
            size -= length


async def _place_body(
    archive: _ZipStream | None,
    table: str,
    layout: _BodyLayout,
    body: ByteSource,
    scan: Callable[[bytes], None] | None,
) -> BodyValue:
    if body.size < 0:
        raise ValueError("Invalid body length / Geçersiz gövde uzunluğu")
    parts = []
    digest = hashlib.sha256()
    read_all = archive is not None or not body.verified_sha256 or body.size == 0
    start = 0
    for segment, offset, length in layout.extents(body.size):
        name = f"bodies/{table}/segment-{segment:04d}.bin"
        sink = None
        if archive is not None:
            sink = archive.active
            if sink is None or sink.name != name:
                sink = archive.open(name, binary=True)
        if read_all or length != body.size:
            extent_digest = hashlib.sha256()
            async for chunk in body.chunks(start, length, block_bytes=_BODY_READ_BYTES):
                if scan is not None:
                    scan(chunk)
                if sink is not None:
                    sink.write(chunk)
                extent_digest.update(chunk)
                digest.update(chunk)
            sha256 = extent_digest.hexdigest()
        else:
            sha256 = cast(str, body.verified_sha256)
        parts.append(BodyRef(name, offset, length, sha256))
        start += length
    sha256 = digest.hexdigest() if read_all or len(parts) != 1 else parts[0].sha256
    if body.verified_sha256 is not None and body.verified_sha256 != sha256:
        raise ValueError("Body digest differs / Gövde özeti uyuşmuyor")
    return BodyValue(tuple(parts), body.size, sha256)


class _BodyPass:
    """A rolling proof catches changed key order, nulls or bytes without keeping per-row refs."""

    def __init__(self, table: TableSchema) -> None:
        self.layout = _BodyLayout()
        self.table = table.name
        spec = TABLE_CATALOG.get(table.name)
        self.garmin_exchange = spec is not None and spec.column_policy == GARMIN_EXCHANGES
        self.key = tuple(
            sorted(
                (column for column in table.columns if column.pk_position is not None),
                key=lambda column: cast(int, column.pk_position),
            )
        )
        self.binary = tuple(
            sorted(column.name for column in table.columns if column.type == "bytes")
        )
        self.digest = hashlib.sha256()
        chunk_columns = CHUNK_STREAM_COLUMNS.get(table.name)
        self.chunk_column = chunk_columns[2] if chunk_columns else None
        if chunk_columns and tuple(column.name for column in self.key) != chunk_columns[:2]:
            raise ValueError("Invalid chunk order / Geçersiz parça sırası")
        self.stream_key: tuple[object, ...] | None = None
        self.chunk_scan = None

    def finish_scan(self) -> None:
        if self.chunk_scan is not None:
            self.chunk_scan.feed(b"", final=True)
            self.chunk_scan = None

    async def _body(
        self, archive: _ZipStream | None, row: BodyRow, name: str, body: ByteSource
    ) -> BodyValue:
        if archive is None or archive.scanner.pattern is None:
            return await _place_body(archive, self.table, self.layout, body, None)
        if name != self.chunk_column:
            scan = archive.scanner.stream(self.table)
            value = await _place_body(archive, self.table, self.layout, body, scan.feed)
            scan.feed(b"", final=True)
            return value
        key = row.key[:-1]
        if key != self.stream_key:
            self.finish_scan()
            self.stream_key = key
        if self.chunk_scan is None:
            self.chunk_scan = archive.scanner.stream(self.table)
        return await _place_body(archive, self.table, self.layout, body, self.chunk_scan.feed)

    async def place(self, archive: _ZipStream | None, row: BodyRow) -> dict[str, BodyValue | None]:
        if not self.key or len(row.bodies) != len(self.binary):
            raise ValueError("Invalid body pass row / Geçersiz gövde geçiş satırı")
        bodies = row.bodies
        if self.garmin_exchange:
            if garmin_exchange_has_content(row.exchange_kind):
                self.digest.update(compact_json(row.exchange_kind))
            else:
                if row.exchange_kind is None and any(body is not None for body in bodies):
                    raise ValueError("Missing exchange kind / Alışveriş türü eksik")
                bodies = (None,) * len(self.binary)
                self.digest.update(b"null")
        key = dict(zip((column.name for column in self.key), row.key, strict=True))
        async for part, _ in encode_row(self.key, key).chunks():
            self.digest.update(part)
        values = {}
        for name, body in zip(self.binary, bodies, strict=True):
            value = None if body is None else await self._body(archive, row, name, body)
            self.digest.update(compact_json(value.logical() if value is not None else None))
            values[name] = value
        return values

    def describe(self, values: Mapping[str, object]) -> BodyRow:
        bodies = []
        for name in self.binary:
            body = values[name]
            if body is not None and not isinstance(body, ByteSource):
                raise ValueError("Invalid body source / Geçersiz gövde kaynağı")
            bodies.append(body)
        key = tuple(values[column.name] for column in self.key)
        kind = cast(str | None, values.get("kind")) if self.garmin_exchange else None
        return BodyRow(key, tuple(bodies), kind)

    async def replay(self, values: Mapping[str, object]) -> dict[str, object]:
        return {**values, **await self.place(None, self.describe(values))}

    async def write(
        self,
        archive: _ZipStream,
        rows: AsyncGenerator[Mapping[str, object], None],
        bodies: AsyncGenerator[BodyRow, None] | None,
    ) -> None:
        async with aclosing(rows):
            if bodies is None:
                async for values in rows:
                    await self.place(archive, self.describe(values))
                return
            async with aclosing(bodies):
                async for values in rows:
                    projected = self.describe(values)
                    body = await anext(bodies, None)
                    if body is None:
                        raise ValueError("Body passes differ / Gövde geçişleri uyuşmuyor")
                    if self.garmin_exchange and body.exchange_kind is None and any(body.bodies):
                        raise ValueError("Missing exchange kind / Alışveriş türü eksik")
                    if (body.key, body.exchange_kind) != (projected.key, projected.exchange_kind):
                        raise ValueError("Body passes differ / Gövde geçişleri uyuşmuyor")
                    await self.place(archive, body)
                if await anext(bodies, None) is not None:
                    raise ValueError("Body passes differ / Gövde geçişleri uyuşmuyor")


async def _encode_table(
    table: TableStream, replay: _BodyPass, *, include_derived: bool
) -> AsyncGenerator[EncodedRow, None]:
    source = table.rows() if callable(table.rows) else table.rows
    async with aclosing(source) as rows:
        async for supplied in rows:
            values = project_row(
                table.schema.name,
                supplied,
                include_derived=include_derived,
                decode_json=decode_json_text,
            )
            if values is None:
                continue
            if replay.binary:
                values = await replay.replay(values)
            yield encode_row(table.schema.columns, values)


@dataclass(frozen=True, slots=True)
class _RowTotals:
    rows: int
    content_digest: str


async def _write_line(sink: _MemberSink, row: EncodedRow, size: int) -> int:
    digest = hashlib.sha256()
    offset = sink.size
    async for wire, logical in row.chunks():
        sink.write(wire)
        digest.update(wire if logical is None else logical)
    sink.write(b"\n")
    if sink.size - offset != size:
        raise ValueError("Row length changed / Satır uzunluğu değişti")
    return int.from_bytes(digest.digest(), "big")


async def _write_rows(
    archive: _ZipStream,
    rows: AsyncGenerator[EncodedRow, None],
    name: Callable[[int], str],
    *,
    keep_empty: bool = False,
    table: str | None = None,
) -> _RowTotals:
    sink = None
    part = count = total = 0
    async with aclosing(rows):
        async for row in rows:
            if archive.scanner.pattern is None:
                size = await row.size_with_lf()
            else:
                scan = archive.scanner.stream(table or name(part or 1))
                size = 1  # LF
                async for wire, _ in row.chunks():
                    scan.feed(wire)
                    size += len(wire)
                scan.feed(b"", final=True)
            if sink is None or sink.size + size > _LINE_BYTES:
                part += 1
                sink = archive.open(name(part))
            total = (total + await _write_line(sink, row, size)) % DIGEST_MODULUS
            count += 1
            if size > _LINE_BYTES:
                archive.oversized.append(sink.name)
    if keep_empty and not count:
        archive.open(name(1))
    archive.finish_member()
    return _RowTotals(count, f"{total:064x}")


async def _write_table(
    archive: _ZipStream, table: TableStream, *, include_derived: bool
) -> dict[str, object]:
    first = len(archive.members)
    replay = _BodyPass(table.schema)
    if table.bodies is not None and not replay.binary:
        raise ValueError("Missing or unexpected body pass / Eksik veya beklenmeyen gövde geçişi")
    body_digest = None
    if replay.binary:
        writer = _BodyPass(table.schema)
        if not callable(table.rows):
            raise ValueError("Body pass requires replay / Gövde geçişi yineleme gerektirir")
        await writer.write(archive, table.rows(), table.bodies)
        writer.finish_scan()
        archive.finish_member()
        body_digest = writer.digest.digest()
    schema = table.schema
    prefix = "derived" if schema.category == TableClass.DERIVED else f"tables/{schema.category}"
    totals = await _write_rows(
        archive,
        _encode_table(table, replay, include_derived=include_derived),
        lambda part: f"{prefix}/{schema.name}/part-{part:04d}.jsonl",
        table=schema.name,
    )
    if body_digest is not None and body_digest != replay.digest.digest():
        raise ValueError("Body passes differ / Gövde geçişleri uyuşmuyor")
    return {
        "name": schema.name,
        "class": schema.category,
        "rows": totals.rows,
        "content_digest": totals.content_digest,
        "members": list(archive.members)[first:],
    }


def _auxiliary_part(name: str, part: int) -> str:
    return name if part == 1 else f"{name.removesuffix('.jsonl')}.part-{part:04d}.jsonl"


def _schema_document(package: Package) -> bytes:
    names = set()
    tables = []
    for table in package.tables:
        schema = table.schema
        if (
            not _TABLE_NAME.fullmatch(schema.name)
            or schema.name in names
            or schema.category in (TableClass.SECRET, TableClass.OPERATIONAL)
            or (
                schema.category == TableClass.DERIVED
                and not package.metadata.options["derived"]
                and not (
                    table.retained
                    and package.metadata.replay_inputs is not None
                    and schema.name in RETAINABLE_DERIVED
                )
            )
        ):
            raise ValueError("Invalid export table / Geçersiz dışa aktarma tablosu")
        if schema.name in TABLE_CATALOG and (
            schema.category
            != row_class(
                schema.name, include_derived=table.retained or package.metadata.options["derived"]
            )
            or tuple(column.name for column in schema.columns) != row_columns(schema.name)
            or {column.name for column in schema.columns if column.type == "bytes"}
            != binary_columns(schema.name)
        ):
            raise ValueError("Invalid table projection / Geçersiz tablo izdüşümü")
        names.add(schema.name)
        fields = asdict(schema)
        fields["class"] = fields.pop("category")
        tables.append(fields)
    return compact_json({"tables": tables})


async def _write_payload(
    archive: _ZipStream, package: Package, schema_document: bytes
) -> list[dict[str, object]]:
    readme = _README
    if package.metadata.replay_inputs is None and not package.metadata.options["derived"]:
        readme += f"\n{DERIVED_LIMIT}\n".encode()
    archive.document("README.txt", readme)
    archive.document("schema/tables.json", schema_document)
    tables = [
        await _write_table(archive, table, include_derived=package.metadata.options["derived"])
        for table in package.tables
    ]
    seen = set()
    for auxiliary in package.auxiliary:
        if auxiliary.name not in _AUXILIARY or auxiliary.name in seen:
            raise ValueError("Invalid auxiliary member / Geçersiz ek dosya")
        seen.add(auxiliary.name)
        await _write_rows(
            archive, auxiliary.rows, partial(_auxiliary_part, auxiliary.name), keep_empty=True
        )
    await _write_rows(
        archive, package.daily, partial(_auxiliary_part, "checks/daily.jsonl"), keep_empty=True
    )
    return tables


async def write_package(
    sink: BinaryIO,
    package: Package,
    *,
    diagnostics: TextIO | None = None,
    secrets: ExportSecrets | None = None,
) -> str:
    """Leave the sink open. Publish the detached hash only after ZIP finalization."""
    return await write_scoped_package(
        sink, nullcontext(package), diagnostics=diagnostics, secrets=secrets
    )


async def write_scoped_package(
    sink: BinaryIO,
    source: AbstractAsyncContextManager[Package],
    *,
    diagnostics: TextIO | None = None,
    secrets: ExportSecrets | None = None,
) -> str:
    """Keep the manifest private until the payload's source has closed successfully."""
    secrets = secrets or ExportSecrets()
    with ExitStack() as stack:
        async with source as package:
            schema_document = _schema_document(package)
            zip_file = stack.enter_context(
                ZipFile(cast(BinaryIO, _Pipe(sink)), "w", ZIP_DEFLATED, compresslevel=1)
            )
            archive = _ZipStream(zip_file, CredentialScanner(secrets))
            stack.callback(archive.finish_member)
            tables = await _write_payload(archive, package, schema_document)
            metadata = asdict(package.metadata)
            limitations = metadata.pop("replay_limitations") or {}
            if limitations:
                metadata["replay_limitations"] = [
                    limitation_entry(table, reason, count)
                    for (table, reason), count in sorted(limitations.items())
                ]
            metadata["excluded"] = resolve_exclusions(
                package.metadata.excluded,
                {cast(str, table["name"]): cast(int, table["rows"]) for table in tables},
            )
            metadata["omit_gps_help"] = OMIT_GPS_HELP
            if package.metadata.replay_inputs is None:
                metadata.pop("replay_inputs")
                if not package.metadata.options["derived"]:
                    metadata["recovery_limit"] = DERIVED_LIMIT
            manifest = compact_json(
                {
                    "format": "healthos-export",
                    "format_version": 1,
                    **metadata,
                    "tables": tables,
                    "members": [asdict(member) for member in archive.members.values()],
                    "oversized_members": archive.oversized,
                }
            )
            if len(manifest) > MANIFEST_BYTES:
                raise ValueError("Manifest too large / Bildirim dosyası çok büyük")
        archive.document("MANIFEST.json", manifest)
    sha256 = archive.members["MANIFEST.json"].sha256
    summary = diagnostics if diagnostics is not None else sys.stderr
    if package.metadata.residual_location is not None:
        count = sum(package.metadata.residual_location.values())
        print(
            f"{count} exported records still contain recognised positions. See MANIFEST.json "
            f"(residual_location). / Dışa aktarılan {count} kayıt hâlâ bilinen konum alanları "
            "içeriyor. Ayrıntılar MANIFEST.json (residual_location) bölümünde.",
            file=summary,
        )
    for name in secrets.too_short:
        print(
            f"Credential too short to scan / Kimlik bilgisi tarama için çok kısa | {name}",
            file=summary,
        )
    print(
        f"MANIFEST.json SHA-256 {sha256}",
        file=summary,
    )
    return sha256
