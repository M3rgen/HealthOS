"""Ordered JSON fragments and fixed-size archive fingerprints at the database boundary."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Select,
    Text,
    bindparam,
    cast,
    func,
    literal,
    literal_column,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Subquery

type ByteOrder = Callable[[ColumnElement], ColumnElement]
type ScalarProjection = Callable[[ColumnElement, tuple[str, ...]], ColumnElement]
type ArchivePayloadPolicy = Literal[
    "apple_file_references_omitted", "garmin_account_fields_omitted", "fit_device_names_keyed"
]

GARMIN_ACCOUNT_MEMBERS = (
    "userProfilePk",
    "userProfilePK",
    "ownerId",
    "ownerDisplayName",
    "ownerFullName",
    "ownerProfileImageUrlSmall",
    "ownerProfileImageUrlMedium",
    "ownerProfileImageUrlLarge",
)


class ArchiveRevisionSQL(Protocol):
    def archive_order(self, column: ColumnElement) -> ColumnElement: ...
    def archive_digest(self, value: ColumnElement) -> ColumnElement: ...
    def archive_digest_join(self, value: ColumnElement, order: ColumnElement) -> ColumnElement: ...
    def archive_text_bytes(self, column: ColumnElement) -> ColumnElement: ...
    def archive_revision_text(self, column: ColumnElement) -> ColumnElement: ...


# Sort the hex-encoded UTF-8 object keys and padded array indices bytewise. The path
# terminator sorts before a hex digit, so a shorter sibling key precedes its extensions.
POSTGRES_FRAGMENTS = """
WITH RECURSIVE tree(path, parent, member, node) AS (
    SELECT ''::text, NULL::text, NULL::text, raw_json FROM archive_admitted
    UNION ALL
    SELECT t.path || '1' || child.ord || '/', t.path, child.member, child.node
    FROM tree t
    CROSS JOIN LATERAL (
        SELECT encode(convert_to(e.key, 'UTF8'), 'hex'), to_jsonb(e.key)::text, e.value
        FROM jsonb_each(
            CASE WHEN jsonb_typeof(t.node) = 'object' THEN t.node ELSE '{}'::jsonb END
        ) e
        UNION ALL
        SELECT lpad(to_hex(e.n), 16, '0'), NULL, e.value
        FROM jsonb_array_elements(
            CASE WHEN jsonb_typeof(t.node) = 'array' THEN t.node ELSE '[]'::jsonb END
        ) WITH ORDINALITY AS e(value, n)
    ) AS child(ord, member, node)
), ordered AS (
    SELECT *, jsonb_typeof(node) AS kind,
           row_number() OVER (PARTITION BY parent ORDER BY path COLLATE "C") AS sibling
    FROM tree
), tokens AS (
    SELECT path || '0' AS sort, false AS number,
           CASE WHEN sibling > 1 THEN ',' ELSE '' END ||
           coalesce(member || ':', '') ||
           CASE kind WHEN 'array' THEN '[' WHEN 'object' THEN '{'
                     WHEN 'number' THEN '' ELSE node::text END AS value,
           (sibling > 1)::int + (member IS NOT NULL)::int AS spaces
    FROM ordered
    UNION ALL SELECT path || '1', true, node::text, 0 FROM ordered WHERE kind = 'number'
    UNION ALL
    SELECT path || '2', false, CASE kind WHEN 'array' THEN ']' ELSE '}' END, 0
    FROM ordered WHERE kind IN ('array', 'object')
), encoded AS (
    SELECT sort, number, spaces, convert_to(value, 'UTF8') AS value FROM tokens
)
SELECT sort, number, n AS part, substring(value FROM n + 1 FOR 4096) AS piece,
       CASE WHEN n = 0 THEN spaces ELSE 0 END AS spaces
FROM encoded CROSS JOIN LATERAL generate_series(0, octet_length(value) - 1, 4096) AS n
"""


# Plugin bodies arrive here after applying the closed quantity view. JSON preserves
# the numeric spelling through fragmentation, including the sign of a floating zero.
POSTGRES_PLUGIN_FRAGMENTS = POSTGRES_FRAGMENTS.replace("jsonb", "json")

# Keep omission markers on the tree edges. The traversal never enters an omitted subtree.
POSTGRES_GARMIN_FRAGMENTS = (
    POSTGRES_FRAGMENTS.replace("member, node) AS (", "member, node, omitted) AS (", 1)
    .replace("NULL::text, raw_json FROM", "NULL::text, raw_json, false FROM", 1)
    .replace("child.member, child.node", "child.member, child.node, child.omitted", 1)
    .replace(
        "to_jsonb(e.key)::text, e.value",
        "to_jsonb(e.key)::text, e.value, e.key = ANY(:archive_omitted_members)",
        1,
    )
    .replace("NULL, e.value\n", "NULL, e.value, false\n", 1)
    .replace(
        "AS child(ord, member, node)",
        "AS child(ord, member, node, omitted)\n    WHERE NOT t.omitted",
        1,
    )
    .replace("FROM tree\n", "FROM tree WHERE NOT omitted\n", 1)
    .replace(
        "AS spaces\nFROM encoded",
        "AS spaces, EXISTS (SELECT 1 FROM tree WHERE omitted) AS payload_filtered\nFROM encoded",
        1,
    )
)


# Retained SQL relations supply their original JSON, including the numeric spelling.
# Unlike native revision reads, a retained row must still prove its full-body digest.
POSTGRES_LEGACY_DIGESTS = """
WITH RECURSIVE tree(id, path, parent, member, node) AS (
    SELECT id, ''::text, NULL::text, NULL::text, body::json FROM p11_legacy_candidates
    UNION ALL
    SELECT t.id, t.path || '1' || child.ord || '/', t.path, child.member, child.node
    FROM tree t
    CROSS JOIN LATERAL (
        SELECT encode(convert_to(e.key, 'UTF8'), 'hex'), to_json(e.key)::text, e.value
        FROM json_each(
            CASE WHEN json_typeof(t.node) = 'object' THEN t.node ELSE '{}'::json END
        ) WITH ORDINALITY AS e(key, value, n)
        WHERE NOT EXISTS (
            SELECT 1 FROM json_each(
                CASE WHEN json_typeof(t.node) = 'object' THEN t.node ELSE '{}'::json END
            ) WITH ORDINALITY AS other(key, value, n)
            WHERE other.key = e.key AND other.n > e.n
        )
        UNION ALL
        SELECT lpad(to_hex(e.n), 16, '0'), NULL, e.value
        FROM json_array_elements(
            CASE WHEN json_typeof(t.node) = 'array' THEN t.node ELSE '[]'::json END
        ) WITH ORDINALITY AS e(value, n)
    ) AS child(ord, member, node)
), ordered AS (
    SELECT *, json_typeof(node) AS kind,
           row_number() OVER (PARTITION BY id, parent ORDER BY path COLLATE "C") AS sibling
    FROM tree
), float_spellings AS (
    SELECT id, path,
           CASE WHEN pg_input_is_valid(node::text, 'double precision')
                THEN ((node::text)::double precision)::text END AS spelling,
           left(node::text, 1) = '-' AS negative
    FROM ordered WHERE kind = 'number' AND node::text ~ '[.eE]'
), float_digits AS (
    SELECT id, path, negative, spelling,
           split_part(ltrim(split_part(spelling, 'e', 1), '-'), '.', 1) AS whole,
           split_part(split_part(spelling, 'e', 1), '.', 2) AS fraction,
           coalesce(nullif(split_part(spelling, 'e', 2), '')::int, 0) AS exponent
    FROM float_spellings
), float_parts AS (
    SELECT id, path, negative, spelling,
           rtrim(ltrim(whole || fraction, '0'), '0') AS digits,
           exponent + length(whole) -
                 (length(whole || fraction) - length(ltrim(whole || fraction, '0'))) - 1 AS power
    FROM float_digits
), numbers AS (
    SELECT id, path, CASE WHEN node::text = '-0' THEN '0' ELSE node::text END AS value
    FROM ordered WHERE kind = 'number' AND node::text !~ '[.eE]'
    UNION ALL
    SELECT id, path, CASE WHEN negative THEN '-' ELSE '' END ||
           CASE WHEN spelling IS NULL THEN NULL
                WHEN digits = '' THEN '0.0'
                WHEN power < -4 OR power >= 16 THEN left(digits, 1) ||
                     CASE WHEN length(digits) > 1 THEN '.' || substr(digits, 2) ELSE '' END ||
                     'e' || CASE WHEN power < 0 THEN '-' ELSE '+' END ||
                     lpad(abs(power)::text, greatest(2, length(abs(power)::text)), '0')
                WHEN power < 0 THEN '0.' || repeat('0', -power - 1) || digits
                WHEN power >= length(digits) - 1 THEN
                     digits || repeat('0', power + 1 - length(digits)) || '.0'
                ELSE left(digits, power + 1) || '.' || substr(digits, power + 2)
           END
    FROM float_parts
), tokens AS (
    SELECT o.id, o.path || '0' AS sort, coalesce(o.member || ':', '') ||
           CASE o.kind WHEN 'array' THEN '[' WHEN 'object' THEN '{'
                       WHEN 'number' THEN n.value
                       WHEN 'string' THEN to_json(o.node #>> '{}')::text
                       ELSE o.node::text END AS value,
           o.sibling
    FROM ordered o LEFT JOIN numbers n ON n.id = o.id AND n.path = o.path
    UNION ALL
    SELECT id, path || '2', CASE kind WHEN 'array' THEN ']' ELSE '}' END, 1
    FROM ordered WHERE kind IN ('array', 'object')
)
SELECT id, encode(sha256(convert_to(string_agg(
    CASE WHEN sibling > 1 THEN ',' ELSE '' END || value, '' ORDER BY sort COLLATE "C"
), 'UTF8')), 'hex') AS digest
FROM tokens GROUP BY id HAVING bool_and(value IS NOT NULL)
"""


# An Apple export record is unsafe when it has more original reference occurrences than
# APPLE_REFERENCE_OCCURRENCES, or one occurrence longer than APPLE_REFERENCE_BYTES UTF-8 bytes.
# Both are counted per occurrence, before deduplication, slash normalization and basename
# extraction; an unsafe record gets no name set at all, so no matcher branch runs for it.
# The byte cap bounds the deepest trie path (a conservative ceiling, not a measured maximum).
APPLE_REFERENCE_OCCURRENCES = 512
APPLE_REFERENCE_BYTES = 640

# Count before deduplication. Strict descendant traversal returns each object once.
POSTGRES_APPLE_REFERENCES = f"""
route_paths AS (
    SELECT r.value #>> '{{}}' AS ref
    FROM archive_apple_candidate c
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN c.kind = 'workout' AND jsonb_typeof(c.raw_json->'routes') = 'array'
             THEN c.raw_json->'routes' ELSE '[]'::jsonb END
    ) AS r(value)
    WHERE c.channel = 'export' AND jsonb_typeof(r.value) = 'string'
    LIMIT {APPLE_REFERENCE_OCCURRENCES + 1}
), reference_paths AS MATERIALIZED (
    SELECT ref FROM route_paths
    UNION ALL
    SELECT r.node->>'path'
    FROM archive_apple_candidate c
    CROSS JOIN LATERAL jsonb_path_query(
        c.raw_json, 'strict $.** ? (@.tag == "FileReference")'::jsonpath
    ) AS r(node)
    WHERE c.channel = 'export' AND r.node->'tag' = '"FileReference"'::jsonb
      AND jsonb_typeof(r.node->'path') = 'string'
    LIMIT {APPLE_REFERENCE_OCCURRENCES + 1}
), reference_limit AS MATERIALIZED (
    SELECT count(*) > {APPLE_REFERENCE_OCCURRENCES} OR coalesce(bool_or(
        octet_length(convert_to(ref, 'UTF8')) > {APPLE_REFERENCE_BYTES}
    ), false) AS exceeded
    FROM reference_paths
), names AS MATERIALIZED (
    SELECT DISTINCT n.name COLLATE "C" AS name
    FROM reference_paths r CROSS JOIN reference_limit cap
    CROSS JOIN LATERAL (VALUES (r.ref), (regexp_replace(replace(r.ref, chr(92), '/'), '^.*/', '')))
        AS n(name)
    WHERE NOT cap.exceeded AND n.name <> ''
), public_conflict AS MATERIALIZED (
    SELECT cap.exceeded OR EXISTS (
        SELECT 1 FROM names CROSS JOIN archive_apple_candidate c
        WHERE strpos(c.type COLLATE "C", names.name) > 0
           OR strpos(c.kind COLLATE "C", names.name) > 0
    ) AS unsafe
    FROM reference_limit cap
)
"""

# Reference matching runs once per distinct key or string of the body: strpos for one name,
# a regular-expression alternation for a small dictionary, a byte trie for a large one.
# The trie walk reads each text's stored UTF-8 bytes, so every step is constant work
# (re-encoding the text inside the walk made it quadratic in the longest string).
_POSTGRES_APPLE_MATCHER = r"""
, pattern_size AS MATERIALIZED (
    SELECT count(*) AS count,
           count(*) > 1 AND sum(octet_length(name) * 2::bigint + 1) > 16384 AS use_trie
    FROM names
), pattern AS MATERIALIZED (
    SELECT p.count, string_agg(
        CASE WHEN p.count = 1 THEN name
             ELSE regexp_replace(name, '([[:punct:]])', '\\\1', 'g') END, '|'
    ) AS value
    FROM names CROSS JOIN pattern_size p
    WHERE NOT p.use_trie GROUP BY p.count
), matcher AS MATERIALIZED (
    SELECT s.count > 0 AS active, s.use_trie, s.count = 1 AS single, p.value AS pattern
    FROM pattern_size s LEFT JOIN pattern p ON true
)
"""

# Sorted adjacent words identify shared prefixes without extracting every prefix string.
_POSTGRES_REFERENCE_TRIE = """
, dictionary AS (
    SELECT convert_to(name, 'UTF8') AS word
    FROM names WHERE (SELECT use_trie FROM pattern_size)
), neighbors AS (
    SELECT word, lag(word) OVER (ORDER BY word) AS previous,
           sum(octet_length(word)) OVER (ORDER BY word) - octet_length(word) AS first_state
    FROM dictionary
), word_lengths AS (
    SELECT word, first_state, octet_length(word) AS length, coalesce(
        (SELECT min(n) FROM generate_series(0,
             least(octet_length(word), coalesce(octet_length(previous), 0)) - 1) AS n
         WHERE get_byte(word, n) <> get_byte(previous, n)),
        least(octet_length(word), coalesce(octet_length(previous), 0))
    ) AS common
    FROM neighbors
), prefixes AS (
    SELECT word, n, length, first_state + n AS proposed, n > common AS is_new
    FROM word_lengths CROSS JOIN LATERAL generate_series(1, length) AS n
), trie_states AS (
    SELECT *, max(CASE WHEN is_new THEN proposed END) OVER (PARTITION BY n ORDER BY word) AS state
    FROM prefixes
), trie_links AS MATERIALIZED (
    SELECT *, lag(state, 1, 0::bigint) OVER (PARTITION BY word ORDER BY n) AS parent
    FROM trie_states
), trie_edges AS MATERIALIZED (
    SELECT state, parent, get_byte(word, n - 1) AS symbol, n AS depth
    FROM trie_links WHERE is_new
), trie AS MATERIALIZED (
    SELECT coalesce(jsonb_object_agg(parent::text || ':' || symbol, state), '{}'::jsonb) AS edges,
           coalesce((SELECT jsonb_object_agg(state, true) FROM trie_links WHERE n = length),
                    '{}'::jsonb) AS terminal,
           coalesce(max(depth), 0) AS depth
    FROM trie_edges
), failure_levels(depth, links) AS (
    SELECT 0, '{}'::jsonb FROM pattern_size WHERE use_trie
    UNION ALL
    SELECT f.depth + 1, f.links || layer.links
    FROM failure_levels f CROSS JOIN trie t
    CROSS JOIN LATERAL (
        SELECT coalesce(jsonb_object_agg(e.state, jsonb_build_array(
                   reached.state, t.terminal ? e.state::text OR
                                  coalesce((f.links->reached.state::text->>1)::boolean, false)
               )), '{}'::jsonb) AS links
        FROM trie_edges e
        CROSS JOIN LATERAL (
            WITH RECURSIVE suffix(state, next) AS (
                SELECT coalesce((f.links->e.parent::text->>0)::bigint, 0),
                       CASE WHEN e.parent = 0 THEN 0::bigint END
                UNION ALL
                SELECT coalesce((f.links->s.state::text->>0)::bigint, 0),
                       coalesce((t.edges->>(s.state::text || ':' || e.symbol))::bigint,
                                CASE WHEN s.state = 0 THEN 0::bigint END)
                FROM suffix s WHERE s.next IS NULL
            )
            SELECT next AS state FROM suffix WHERE next IS NOT NULL
        ) AS reached
        WHERE e.depth = f.depth + 1
    ) AS layer
    WHERE f.depth < t.depth
), automaton AS MATERIALIZED (
    SELECT t.edges, f.links FROM trie t JOIN failure_levels f ON f.depth = t.depth
), text_tree(node, key) AS (
    SELECT c.raw_json, NULL::text FROM archive_apple_candidate c
    WHERE (SELECT active FROM matcher)
    UNION ALL
    SELECT child.node, child.key
    FROM text_tree t
    CROSS JOIN LATERAL (
        SELECT e.key, e.value FROM jsonb_each(
            CASE WHEN jsonb_typeof(t.node) = 'object' THEN t.node ELSE '{}'::jsonb END
        ) e
        UNION ALL
        SELECT NULL, e.value FROM jsonb_array_elements(
            CASE WHEN jsonb_typeof(t.node) = 'array' THEN t.node ELSE '[]'::jsonb END
        ) e
    ) AS child(key, node)
), candidate_text AS MATERIALIZED (
    SELECT key COLLATE "C" AS value FROM text_tree WHERE key IS NOT NULL
    UNION
    SELECT node #>> '{}' COLLATE "C" FROM text_tree WHERE jsonb_typeof(node) = 'string'
), candidate_bytes AS MATERIALIZED (
    SELECT value, convert_to(value, 'UTF8') AS bytes
    FROM candidate_text WHERE (SELECT use_trie FROM matcher)
), trie_matches AS (
    SELECT s.value
    FROM candidate_bytes s CROSS JOIN automaton a
    WHERE EXISTS (
        WITH RECURSIVE walk(pos, state, hit) AS (
            SELECT 0, 0::bigint, false
            UNION ALL
            SELECT w.pos + CASE WHEN step.accept THEN 1 ELSE 0 END,
                   step.state, coalesce((a.links->step.state::text->>1)::boolean, false)
            FROM walk w
            CROSS JOIN LATERAL (
                SELECT CASE WHEN w.pos < octet_length(s.bytes)
                            THEN get_byte(s.bytes, w.pos) END AS symbol
            ) AS item
            CROSS JOIN LATERAL (
                SELECT (a.edges->>(w.state::text || ':' || item.symbol))::bigint AS edge
            ) AS dest
            CROSS JOIN LATERAL (
                SELECT dest.edge IS NOT NULL OR w.state = 0 AS accept,
                       coalesce(dest.edge, (a.links->w.state::text->>0)::bigint, 0) AS state
            ) AS step
            WHERE NOT w.hit AND w.pos < octet_length(s.bytes)
        )
        SELECT 1 FROM walk WHERE hit
    )
), matched AS MATERIALIZED (
    SELECT c.value FROM candidate_text c CROSS JOIN matcher m
    WHERE NOT m.use_trie AND CASE WHEN m.single THEN strpos(c.value, m.pattern) > 0
                                  ELSE c.value COLLATE "C" ~ m.pattern END
    UNION ALL
    SELECT value FROM trie_matches
)
"""

# The output tree decides omission while it is built and never enters an omitted subtree,
# so the retained nodes are a filter of this one traversal. A text is omitted exactly when
# it contains a reference name; the trie's matched set holds every such text of the body.
_POSTGRES_APPLE_TREE = r"""
, tree(path, parent, member, node, omitted) AS (
    SELECT ''::text, NULL::text, NULL::text,
           CASE WHEN p.unsafe THEN 'null'::jsonb ELSE c.raw_json END, false
    FROM archive_apple_candidate c CROSS JOIN public_conflict p
    UNION ALL
    SELECT t.path || '1' || child.ord || '/', t.path, to_jsonb(child.key)::text, child.node,
           coalesce(c.channel = 'export' AND (
               (child.key = 'path' AND t.node->'tag' = '"FileReference"'::jsonb)
               OR (t.parent IS NULL AND child.key = 'routes' AND EXISTS (SELECT 1 FROM route_paths))
           ), false) OR coalesce(m.active AND (
               child.key COLLATE "C" IN (SELECT value FROM matched)
               OR child.string_value COLLATE "C" IN (SELECT value FROM matched)
           ), false)
    FROM tree t CROSS JOIN archive_apple_candidate c CROSS JOIN matcher m
    CROSS JOIN LATERAL (
        SELECT encode(convert_to(e.key, 'UTF8'), 'hex'), e.key, e.value,
               CASE WHEN jsonb_typeof(e.value) = 'string' THEN e.value #>> '{}' END
        FROM jsonb_each(
            CASE WHEN jsonb_typeof(t.node) = 'object' THEN t.node ELSE '{}'::jsonb END
        ) e
        UNION ALL
        SELECT lpad(to_hex(e.n), 16, '0'), NULL, e.value,
               CASE WHEN jsonb_typeof(e.value) = 'string' THEN e.value #>> '{}' END
        FROM jsonb_array_elements(
            CASE WHEN jsonb_typeof(t.node) = 'array' THEN t.node ELSE '[]'::jsonb END
        ) WITH ORDINALITY AS e(value, n)
    ) AS child(ord, key, node, string_value)
    WHERE NOT t.omitted
)
"""

POSTGRES_APPLE_FRAGMENTS = (
    "WITH RECURSIVE archive_apple_candidate AS (SELECT * FROM archive_admitted),"
    + POSTGRES_APPLE_REFERENCES
    + _POSTGRES_APPLE_MATCHER
    + _POSTGRES_REFERENCE_TRIE
    + _POSTGRES_APPLE_TREE
    + ", ordered AS ("
    + POSTGRES_FRAGMENTS.split("), ordered AS (", 1)[1]
    .replace("FROM tree\n", "FROM tree WHERE NOT omitted\n", 1)
    .replace(
        "AS spaces\nFROM encoded",
        "AS spaces, EXISTS (SELECT 1 FROM tree WHERE omitted) AS payload_filtered,"
        " (SELECT unsafe FROM public_conflict) AS payload_unsafe\nFROM encoded",
        1,
    )
)


class InvalidArchiveJSON(ValueError):
    """The stored value has no supported canonical JSON representation."""


@dataclass(frozen=True)
class ArchiveBytes:
    total: int
    wire_total: int
    sha256: str
    piece: bytes
    payload_policy: ArchivePayloadPolicy | None = None


class _Projection:
    def __init__(self, offset: int, length: int):
        self.offset = offset
        self.length = length
        self.total = 0
        self.digest = hashlib.sha256()
        self.piece = bytearray()
        self.number = bytearray()

    def add(self, data: bytes) -> None:
        self.digest.update(data)
        left = max(0, self.offset - self.total)
        right = self.offset + self.length - self.total
        if left < len(data) and right > left:
            self.piece.extend(data[left:right])
        self.total += len(data)

    def finish_number(self) -> None:
        if self.number:
            try:
                value = json.loads(self.number)
                if type(value) not in (int, float):
                    raise ValueError
                self.add(json.dumps(value, allow_nan=False).encode())
            except ValueError:
                raise InvalidArchiveJSON from None
            self.number.clear()

    def accept(self, number: bool, part: int, piece: bytes) -> None:
        if part < 0:
            raise InvalidArchiveJSON
        if part == 0:
            self.finish_number()
        if number:
            # JSONB's full fractional scale plus any finite double's integer
            # digits fits here. A longer integer cannot be decoded by the adapter.
            if len(self.number) + len(piece) > 20_000:
                raise InvalidArchiveJSON
            self.number.extend(piece)
        else:
            self.add(piece)


async def project_archive_json(
    session: AsyncSession,
    admitted: Select,
    fragments: str,
    byte_order: ByteOrder,
    offset: int,
    length: int,
) -> ArchiveBytes | None:
    relation = text(f"({fragments}) AS fragments")
    if fragments == POSTGRES_GARMIN_FRAGMENTS:
        relation = relation.bindparams(
            bindparam("archive_omitted_members", list(GARMIN_ACCOUNT_MEMBERS), type_=ARRAY(Text))
        )
    statement = (
        select(
            literal_column("number"),
            literal_column("part"),
            literal_column("piece"),
            literal_column("spaces"),
        )
        .select_from(relation)
        .add_cte(admitted.cte("archive_admitted"))
        .order_by(byte_order(literal_column("sort")), literal_column("part"))
    )
    policy: ArchivePayloadPolicy | None = None
    if "apple_filtered" in admitted.selected_columns:
        policy = "apple_file_references_omitted"
        columns = (
            ("payload_filtered", "payload_unsafe")
            if fragments == POSTGRES_APPLE_FRAGMENTS
            else (
                "(SELECT apple_filtered FROM archive_admitted)",
                "(SELECT apple_unsafe FROM archive_admitted)",
            )
        )
        statement = statement.add_columns(*(literal_column(column) for column in columns))
    if "garmin_filtered" in admitted.selected_columns:
        policy = "garmin_account_fields_omitted"
        changed = (
            "payload_filtered"
            if fragments == POSTGRES_GARMIN_FRAGMENTS
            else "(SELECT garmin_filtered FROM archive_admitted)"
        )
        statement = statement.add_columns(literal_column(changed), literal(False))
    if "fit_filtered" in admitted.selected_columns:
        # The keyed label already replaced the device name inside the admitted body.
        policy = "fit_device_names_keyed"
        statement = statement.add_columns(
            literal_column("(SELECT fit_filtered FROM archive_admitted)"), literal(False)
        )
    projection = _Projection(offset, length)
    extra_spaces = 0
    filtered = False
    rows = await session.stream(statement, execution_options={"yield_per": 16})
    try:
        async for row in rows:
            if policy:
                filtered, unsafe = row[4:]
                if unsafe:
                    raise InvalidArchiveJSON
            projection.accept(row[0], row[1], row[2])
            extra_spaces += row[3]
        projection.finish_number()
    finally:
        await rows.close()
    if not projection.total:
        return None
    return ArchiveBytes(
        projection.total,
        projection.total + extra_spaces,
        projection.digest.hexdigest(),
        bytes(projection.piece),
        policy if filtered else None,
    )


def _framed(column: ColumnElement, database: ArchiveRevisionSQL):
    value = database.archive_revision_text(column)
    length = func.length(database.archive_text_bytes(value))
    return func.coalesce(cast(length, Text) + ":" + value, literal("-:"))


def _block(database: ArchiveRevisionSQL, leaves: Subquery, level: int):
    group = cast(leaves.c.ordinal, BigInteger) // literal_column("256", BigInteger)
    count = func.count()
    material = (
        literal(f"block/{level}/256/")
        + cast(count, Text)
        + "/"
        + database.archive_digest_join(leaves.c.digest, leaves.c.ordinal)
    )
    return (
        select(
            group.label("ordinal"),
            database.archive_digest(material).label("digest"),
            func.sum(leaves.c.population).label("population"),
        )
        .group_by(group)
        .subquery()
    )


def archive_population_summary(selection: Select, database: ArchiveRevisionSQL):
    """Ordered Merkle reduction with at most 256 fixed-size leaves per SQL aggregate."""
    source = selection.subquery()
    material = literal("row/1/")
    for column in source.c:
        material = material + _framed(column, database)
    order = (database.archive_order(source.c.data_type), source.c.id)
    if "plugin_store" in source.c:
        order += (database.archive_order(source.c.plugin_store),)
    leaves = select(
        (func.row_number().over(order_by=order) - 1).label("ordinal"),
        database.archive_digest(material).label("digest"),
        literal_column("1", BigInteger).label("population"),
    ).subquery()
    # Eight levels cover all nonnegative signed 64-bit row positions.
    for level in range(8):
        leaves = _block(database, leaves, level)
    return select(leaves.c.digest, leaves.c.population)


async def archive_population_digest(
    session: AsyncSession, selection: Select, database: ArchiveRevisionSQL
) -> tuple[str, int]:
    row = (await session.execute(archive_population_summary(selection, database))).one_or_none()
    return (row.digest, int(row.population)) if row else (hashlib.sha256(b"empty/1").hexdigest(), 0)


def archive_fit_scalars(admitted: Select, expression: ScalarProjection, member: str):
    """Project only the three required scalar values with an upper byte bound."""
    row = admitted.cte("archive_admitted")
    return select(
        expression(row.c.raw_json, ("name",)),
        expression(row.c.raw_json, (member, "sha256")),
        expression(row.c.raw_json, (member, "parserVersion")),
    )


def fit_scalar_value(value: str | None):
    if value is None:
        raise InvalidArchiveJSON
    try:
        return json.loads(value)
    except ValueError:
        raise InvalidArchiveJSON from None
