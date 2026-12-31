# Full-period archive export

[Türkçe](#türkçe--tüm-dönem-arşivini-dışa-aktarma)

**This package contains all your personal data. / Bu paket tüm kişisel verilerinizi içerir.**

Stage I exports the full period with retained source evidence, record versions, schema revision,
owner inputs and daily checks. The ZIP64 stream is plaintext. Keep the ZIP, plans, verification
scratch and independently stored digest in private local storage outside the checkout. The
manifest describes scope and omissions. Credential tables are excluded. The export can detect
known credential values in supported encodings, subject to the limits in its `README.txt`.
Unknown secrets and sensitive free text may be present.

Packages from revision `20261208_0061_package_imports` include the `package_imports`
provenance table, even when it is empty and with either export opt-out. Use the updated standalone
verifier for these packages. It also verifies older v1 packages, which have no receipt table.
The migration, plan, export and offline verification create no receipts. Stage II will append a
receipt only after the restored archive, rebuilt values and daily checks match and the restored
archive passes `healthos verify`. Once an import has been published, retrying the same package
is refused and adds no second receipt.

Packages from revision `20261227_0064_token_placeholder` also include `archive_redactions`, the list
of Garmin token rows whose stored body a migration replaced
([details](../MIGRATIONS.md#token-body-placeholder--20261227_0064_token_placeholder)). They need the
updated verifier as well.

Each receipt carries a local ID, import time, SHA-256 of the original verified manifest bytes,
package format version, source software and schema versions, counts of the source tables compared
(including zero) and the passed result. A later export carries earlier receipts. Import time, the
fingerprint and counts can link packages or disclose the kinds of data held. Receipts stay local and
have no expiry job. They contain no measurements, source row IDs, owner, device or account
identifiers, locations, names of files or paths, package or manifest bodies, credentials, invocation
tokens, free text, errors or per-record digests. A downgrade stops if receipt history exists.

Internal Stage II preflight checks historical receipts and compatibility after verifying package
integrity, then checks and reserves an empty installation. Save the original manifest digest
separately. Keep the input read-only, use private disk for temporary plaintext, and keep services
stopped. A target is refused if it is busy, shows evidence of prior use, or has its own database or
per-role settings or a login event trigger. The operator path must use a superuser, must exclude
ordinary writers, and the empty-schema reference must come from independent clean migrations on
the designated installation. Inspection trusts the server binaries and the target's bootstrap
catalogue names; create the target from `template0` with UTF-8 encoding and let no other
superuser reach it. Planner statistics reveal a target that was used and emptied only while
samples of its earlier rows remain; they cannot prove that a target was never used. A full table
rewrite of a clean target, such as `VACUUM FULL`, can cause refusal if it changes the catalogue
state that inspection compares. In the `public.weight` test, `VACUUM FULL` cleared missing-value
metadata on two columns and the target was refused. Recreate a rewritten target from clean
migrations. Inspection stops with a fixed refusal after 200,000
catalogue rows or 64 MiB of raw values it has accepted; this bounds what it accepts, not the
memory of the process.

The target PostgreSQL server and its superuser are trusted. The target preflight protects against
accidents (a used or modified installation, competing importers, crashes); it is not a defence
against an attacker who is already superuser on the target server.

The rebuild protects against accidents: an exporter, maintenance or cache state that is inconsistent
with the package's raw rows, a truncated, mixed or split package, a stale or damaged cache packet, a
failed or repeated rebuild. It verifies the candidate's derived state against what the packaged raw rows
produce and compares it with the package's proofs where they exist. It is not a defence against someone
who rewrites a package's rows or proof lines together with its member checksums and manifest digest:
authenticity of the package bytes comes only from the manifest digest the owner kept separately, and a
restore that is to be trusted (K's receipt and publication) requires that digest to be supplied and to
match. The rebuild does not trust stored state: caches, packets, cells, dictionary entries, stored
days, route packs and links on the private copy are verified against the packaged raw rows through
the product's own readers. It does trust the product's code: a defect in a shared function that is
present identically at export and at rebuild is a product defect, covered by that function's own
tests and affecting the live installation in the same way; the rebuild is not a second
implementation of the product.

When upgrading from an earlier revision of this tool, recapture both the blank and the
supported-head schema references independently with this revision on the designated installation.
The schema digests must match exactly.

The private recovery journal is one persistent operator directory per installation (mode 0700,
on the host's disk, outside the checkout, container layers and temporary file systems). It is
bound once to the installation by a store record whose identifier the installation
configuration also holds; a directory without that record, or with another one, is refused. Every
importer of the installation must mount that same directory on the same host, because its lock
file serialises importers there; the code cannot detect two separate directories that both carry a
copy of the record. A crash after the target was reserved (the process is killed, including by
SIGTERM, the host stops, or the reservation's database session is lost) leaves a durable record,
and every retry is refused until it is resolved, whichever scratch directory the retry uses. An
interrupt the command handles, such as Ctrl-C, retires its own record during orderly cleanup, and
a retry is accepted. An interruption before the reservation leaves at most an unused scratch
directory. A complete record from this stage (phase
`reserved`, this project and target) is retired by the internal reconciliation step, which takes
the same target lock. Any other record stays: stop every importer, copy the record and the
store directory aside unchanged, check that the target's identity and emptiness still match and
that no private candidate database or role named in the record exists, and only then move the
record out of the store with a dated note.

Stage II loading will take place in a private database. Within the package’s declared scope, all
health records and other authoritative rows will be restored exactly except for masked Garmin
token-exchange traces and plugin webhook delivery traces, which the import will skip and list by
table, count and reason as “not restored” in its receipt and report. Derived values will be rebuilt
and checked. The manifest gives export scope. The import receipt and report will also record the two
restore omissions. The preflight already counts both traces. The new pass receipt follows
comparison and independent verification. Plugin owners remain disabled. Reconnect providers with
new credentials. Garmin history will remain readable offline. To resume pulls, configure a valid
Garmin Personal API key file on the new installation; the client obtains a fresh access token
itself. Retry and duplicate-recognition state of old webhook deliveries will not be restored.
After a plugin is re-enabled, a delivery that the sender repeats can be processed again. Keep
plugin owners disabled after restore and reconcile uncertain deliveries with the sender before an
intentional redelivery.

Internal Stage II loading, not yet a command, writes nothing to the reserved target. Under the same
reservation it creates a private sibling database named after the invocation, which uses the
reserved target's locale settings and writes no error lines of its own sessions to the server
log (only FATAL and PANIC; failures reach the operator as fixed codes), migrates it to the
package's exact source revision and loads the retained rows insert-only, with their original keys
and times, as an invocation-owned role that cannot log in and cannot update, delete or truncate
archive tables. Source-deleted records keep their archived deletion history exactly; no new
deletion event is created for them. Key sequences continue after the restored keys. The loader then
reads every loaded table back and requires the package's counts and row digests, upgrades only the
private copy to the current schema and checks the same values again. Until publication exists,
the private copy is discarded at the end.

Internal Stage II rebuilding, not yet a command, then derives the core values in that private copy
from its own restored records instead of copying them from the package: normalized measurements
through the same normalizer that ingestion uses, quarantine decisions from the package applied to
them by their full key, FIT routes, the heart-rate, step and coverage hour caches until each is
ready, and every registered day. It runs as the same role, which may now write only derived tables
and their work queues; every archive table stays read-only, and every restored table must read back
unchanged afterwards. With `--no-derived`, measurements the package kept as their only copy are
restored exactly and never overwritten. The private copy's logical keys and value digests are then
compared with the package's for every derived table; a cache that was out of date at export must
now be up to date with the same values. The package's proofs must name the keys rebuilt: every key in a table's semantic digest exactly,
while physical keys (the coverage source list, compared through the cells that name it, and coverage
hours whose cells all retired, listed outside the digest) and the fills below are matched and
counted, not proven one by one. With derived data, they must also agree with the rows the package
carries: normalized measurements, routes, days and heart-rate and step hours are checked against
their packaged rows, coverage hours against their packaged cells and source list, and an entry
marked out of date against the restored records. A readiness label the rebuild cannot establish
(whether a cache was out of date at export can depend on maintenance state no package carries;
without derived data that holds for every cache label except a step hour a step record longer than
31 days reaches) is counted as unverified, never as a confirmed refresh, and so is a proof line no
row or rebuilt key backs. A step hour's label is about the full hour: where a step record longer
than 31 days reaches the hour, the full hour reads the raw records, while a shorter window (a day
ending inside the hour) can still read the hour's packet. With derived data that packet is checked
against the raw records, and the rebuild refuses a package in which it disagrees with them
(`snapshot_proof`; the export itself does not check it); without derived data it is not in the package, so such hours are counted as shorter reads
unverified. A rebuild with any of these counts above zero, or with prefilled hours or unreadable
or unparsed uploads (below), is a partial verification; one without them still does not establish that every
reader window returns the same values. A package whose proofs disagree with its own rows or with the
restored records, that keeps a measurement from a provider this release cannot read, or (with
`--no-location`) leaves the private copy holding rows the omission would hide is refused. Some cases
are counted instead. Route packs and workout links a FIT upload had not derived yet at export are
derived from the retained file and checked against it, and the private copy must then hold exactly
the current packs and links its retained files call for; an upload whose bytes do not read and one
that no longer parses are counted apart, and either makes the result partial.
Step hours a step record longer than 31 days reaches stay read from the raw records, as at the
source. Heart-rate and step hours the package lists but the private copy never touched (an hour
emptied when its only record moved) are built there from the restored records and compared. An hour
only the private copy holds, heart-rate, step or coverage, is left out only if its cache is ready
and gives exactly what the raw records give, and is refused otherwise: an empty one is counted, and
a non-empty one (an archive upgraded with data through the migration that added that cache and
exported before its first fill, so the package has no proof line for it) is counted as prefilled,
its cache state at the source unverified. Independently of the package's lines, every hour the
restored raw records fill must be on the private copy (a heart or step packet, an effective
coverage hour), or the rebuild is refused. For every derived table a reader serves from, what the
reader returns from the private copy's cache must equal what the same reader computes from the
raw records, compared at the reader's output (every ready heart, step and coverage hour and every
canonical day, listed or not), so an error the source's maintenance made too is caught there.
Plugin projections and sample rows come from a separate replay step (part J); without it, a
package that has them is refused. That step starts no plugin, loads no plugin code and grants
nothing: every plugin owner stays the disabled, never-installed row the loader made. Each recorded
plugin output is written again through the installation's own field conversion and projection
writer, bound to the archived receipt it was made from (a stale or corrected output keeps that
historical receipt, never today's newest version). It reproduces the decision the plugin recorded;
it does not run the plugin's algorithm again. Sample rows are regenerated by the sample generator
at the recorded clock and key. An unknown line form, kind, owner, generator or table is refused,
never skipped, and the rebuilt rows and their ownership are then compared like every other derived
table. When it chooses which rows a package without derived data may leave out, the exporter now
compares recorded values by type (JSON `true` is not `1`; numbers as decimals): a row whose replay
would differ only in type is kept. Native Garmin measurements take this
installation's device label: a different label from the source's is reported as a mismatch.

The private database and role are recorded in the recovery journal before they are created and are
removed after a handled failure while the reservation still holds its lock. If the lock is lost,
or the process dies, they stay recorded for recovery. A name collision keeps the other object and
removes only this run's own role. After a crash between creating the database or role and
recording its identity, recovery cannot prove that the object is this run's: it refuses and keeps
the object and the record. Inspect the object, remove it only if it is the invocation's, then run
recovery again. Recovery is one internal step for both journal phases. The journal record names
the run's scratch root and that directory's identity: recovery itself finds the root there, refuses
when it is missing or has been replaced, removes the run's files with its marker last, and only
then retires the record; it also removes the dead run's private scratch directory.

Journal records written before records carried the scratch root (before this release) are refused
by recovery and block a retry. So are records that carry the root (`scratch`) without its identity
(`scratch_identity`), written by earlier builds of this release. Never add the missing identity
from the directory found at the recorded path today: that directory may not be the run's root. To
drain either kind: stop every importer, copy the record and the journal store aside unchanged,
check that the target's identity and emptiness still match, find the run's
`healthos-import-<invocation>` directory under the scratch root that run used (a recorded `scratch`
only says where to look) and delete it, check that no candidate database or role named in the
record exists (or drop it after confirming it is the invocation's), and only then move the record
out of the store with a dated note.

JSON values are restored as the package spells them. The export removes whitespace between JSON
tokens, so a json column holds the compacted text, a format property of version 1. A jsonb value
must be in the form PostgreSQL prints for it (no escaped ordinary characters, numbers without
exponents, keys in stored order, no duplicates); otherwise the package is refused before anything
is loaded. Two limits of this import are explicit refusals, not losses: JSONB keys of equal length
over 4,096 bytes that share their first 4,096 bytes, and more than 4,096 plugin owners. A target
with the builtin locale provider or with ICU rules is refused as well.

From the Compose project directory on the host, use an existing private destination directory.
The host script requires Bash, Python 3 and Docker Compose. Optional encryption requires age.

```sh
docker compose exec -T app healthos export-package --plan
scripts/export_package.sh /private/export/history.zip
scripts/export_package.sh /private/export/history.zip.age --age-recipient AGE_PUBLIC_RECIPIENT
```

The plan prints JSON with eligible row counts, a disk estimate and exclusions. Use the same
options for planning and export. The host script does this automatically and requires free space
strictly above the estimate plus 1 GiB. If the estimate is unknown, provide a positive
`--reserve-bytes N`. A reservation larger than the estimate raises the required space;
it never lowers it. The estimate is deliberately loose. On invented archives the package was
6.7 to 9.4 times smaller than the estimate, so expect the script to ask for free space of roughly
ten times the final package size plus 1 GiB. The script writes a mode-0600
file and publishes it without replacing an existing entry. The destination filesystem must
support hard links. With age, the script encrypts the stream on the host before it reaches disk.
Supply only the public recipient to the export script.

If the script is killed with `kill -9`, the export keeps writing in the background and a
`.healthos-export.partial.*` file in the destination directory can become the complete
unencrypted archive. Wait until `docker compose top app` no longer lists
`healthos export-package`, then delete that file.
On cancellation, the script attempts to stop the export inside the app container.
A closed terminal or SSH disconnect cancels the export. For long exports over SSH, use
`tmux` or `screen`.

`healthos export-package` writes the ZIP to standard output. It refuses a terminal only when it
can see one, and through `docker compose exec -T` it cannot. Use the host script, or always
redirect the output to a file or pipe. The command reports progress and the manifest SHA-256 on
stderr. The plan and export each use a read-only, repeatable-read snapshot. The export holds one
database transaction throughout its reads. Wait for the nightly backup and reconciliation to
finish and avoid the Sunday weekly
reconciliation window. The estimate can change between the two snapshots. [Runbook](../RUNBOOK.md)

- `--no-derived` omits derived snapshots where replay is supported. Daily checks, quarantine
  decisions and replay inputs remain. Some replay inputs contain personal values. The manifest
  lists exceptions where stored rows are retained.
- `--no-location` omits downloaded Garmin FIT files, manually imported FIT files, derived tracks and
  rows that depend on the removed evidence. Google, Apple, Garmin and plugin payloads, notes and
  filenames may still disclose places. The manifest lists the omissions and counts recognized
  positions in retained rows. Treat the result as sensitive.
  Plan and export stop with `plugin_retained_location` if a retained plugin output contains
  recognized position fields and has no replay input. This applies in both export modes.
- Apple import package metadata can include original member names, including names of skipped
  files. Keep those names private. The original Apple upload bytes are unavailable in the archive.

Save the `MANIFEST.json SHA-256` reported on stderr after a successful export in a separate,
trusted location. For an age-encrypted output, decrypt with the matching identity on your own
host. Use a fresh private destination for the decrypted ZIP and a disk-backed temporary
directory for verification. The standalone verifier needs Python 3.12 or later.
On macOS, `/usr/bin/python3` is too old; use a Python 3.12 or later installation.
For a Compose deployment, run the standalone verifier on the host.

```sh
(umask 077; set -C; age --decrypt -i /private/keys/export-identity \
  /private/export/history.zip.age > /private/export/history.zip)
python3 scripts/verify_package.py /private/export/history.zip --manifest-sha256 HEX
```

The next command is for installations where `healthos` runs on the host with access to the file.

```sh
healthos verify-package /private/export/history.zip --manifest-sha256 HEX
```

Replace `HEX` with the separately saved digest. Verification checks the retained data and its
integrity. Supplying the digest also checks that the manifest matches the export you recorded.
Without that digest, a consistent package gives exit 0 from `healthos verify-package` and exit 3
from the standalone verifier. Both use exit 1 for verification failure. The `healthos` commands
use exit 2 for invalid arguments, while the standalone verifier returns exit 1 for a malformed
`--manifest-sha256`. Run verification on a local machine with disk-backed scratch space.
Retained record digests are checked against the stored text read strictly, and a jsonb record
whose `-0.0` or `1e+16` PostgreSQL respelled passes only when a bounded writer spelling
reproduces its digest; such records are counted on a separate line
([what each check proves](data-safety.md#integrity-verification)).

Use the [encrypted whole-database backup and its recovery procedure](data-safety.md#database-backup-and-restore)
for disaster recovery. Stage II import into an empty installation and equality of restored
values are pending.

### Packages written before 0063 (daily context /1)

A package carries two different versions in its `MANIFEST.json`. `format_version` is the layout
of the ZIP and is `1`. `read_context.methods.daily` is the daily check context: this version
writes `dashboard_selected_days/2`, because the daily values it checks follow the validity rules
of migration `20261213_0063_daily_validity`. Read both, and the software that wrote the package,
without unpacking it:

```sh
python3 -c 'import json, sys, zipfile; m = json.loads(zipfile.ZipFile(sys.argv[1]).read("MANIFEST.json")); print(m["format_version"], m["read_context"].get("methods", {}).get("daily"), m["application"]["version"], *m["application"]["alembic_heads"])' /private/export/history.zip
```

A package written by an earlier version, with daily context `dashboard_selected_days/1`, still
passes integrity verification with its original digest. This version refuses to replay it: the
internal Stage II loader rejects any daily context other than the one this version writes
(`replay_unsupported`) before it reserves a target, even when the daily numbers would be the
same. A package with a declared replay limitation is refused the same way. An installation that
holds cached days of the earlier methods `source-daily/12` or `source-daily/13:…`, or of a selected
method `source-daily/15:…`, writes a `/2` package that declares `derived_day_method` for those rows.

Neither this version nor the one before it has a published command that restores a package:
`healthos` offers `export-package` and `verify-package`, and Stage II loading is internal. If a
package is all you hold, keep a way to recover from it:

- Keep the original ZIP read-only, with its `MANIFEST.json SHA-256` saved separately and the exact
  software revision that wrote it: the Git commit of the checkout and its app image. The manifest
  names `application.version`, `application.alembic_heads` and `application.plugin_revisions`,
  not the commit. Verify the
  ZIP against that digest (`--manifest-sha256`). Never edit, relabel or repack it: a changed
  `read_context.methods.daily` changes the manifest digest, and the saved digest no longer
  matches.
- If the source database still exists, keep its whole-database backup, and after the upgrade,
  once the installation has been checked, export a new package. Re-exporting does not guarantee
  a restore: a new package from an installation that still holds `source-daily/12`,
  `source-daily/13:…` or `source-daily/15:…` days declares that limitation and is refused as above.
- Recovery from a `/1` package is a separately reviewed, isolated operation with the software
  revision that wrote it. The whole-database backup remains the disaster recovery path.

Record the software revision before upgrading
([Upgrade to 0063 with services stopped](../RUNBOOK.md#upgrade-to-0063-with-services-stopped)):
the update replaces both the checkout and the app image, and the package does not name the commit.
Today's checkout and image are only candidates for that revision: they wrote the package only if
nothing was pulled or rebuilt between its export and now. Unless you know which revision wrote it
(its provenance), record them as candidates, not as the writer.

Measured on 8 December 2026, before the 0.3.1 release, with invented archives on an Apple silicon
Mac mini (Docker VM with 8 CPUs and 16 GiB; PostgreSQL limited to 2 GiB and to 4 GiB). An archive of
1.6 million rows and 1.2 GB of stored response bodies spanning 20 years took about 8.5 minutes to
plan, 20 minutes to export and 4 minutes to verify, and produced a 1.42 GB package; an archive one
tenth that size took about 1, 1.5 and 0.3 minutes. The exporter process peaked at 139 to 142 MiB, of which
about 111 MiB is the command's import baseline (the fixed cost of loading the application); the engineering
budget is that baseline plus at most 32 MiB, and growth with archive size was at most 1.1 MiB against a
limit of 16 MiB. A unit test holds the package writer itself under 128 MiB. The standalone verifier peaked at
44 MiB at both sizes. The export wrote nothing to temporary storage in
the app container; PostgreSQL wrote 377 MB of temporary files, and the export's database session
stayed below 40 MiB of memory. Cancelling the script stopped the export inside the container within
1.3 seconds.

## Türkçe · Tüm dönem arşivini dışa aktarma

**This package contains all your personal data. / Bu paket tüm kişisel verilerinizi içerir.**

Aşama I tüm dönemi, saklanan kaynak kanıtlarını, kayıt sürümlerini, şema revizyonunu, kullanıcı
girdilerini ve günlük denetimleri dışa aktarır. ZIP64 akışı şifrelenmemiştir. ZIP dosyasını,
planı, doğrulamanın geçici dosyalarını ve ayrı sakladığınız özeti depo dışında, özel bir yerel
alanda tutun. Bildirim dosyası kapsamı ve çıkarılan verileri gösterir. Kimlik bilgisi tabloları
paket dışında tutulur. Tarama, bilinen kimlik bilgilerini `README.txt` dosyasında açıklanan
sınırlar içinde arar. Bilinmeyen sırlar ve hassas serbest metinler pakette bulunabilir.

`20261208_0061_package_imports` revizyonuyla yazılan paketler, tablo boşken ve dışa
aktarma seçeneklerinden biri ya da ikisi kullanıldığında da kaynak kanıtı olarak
`package_imports` tablosunu taşır. Bu paketler için güncel bağımsız doğrulayıcıyı kullanın.
Aynı doğrulayıcı, makbuz tablosu bulunmayan eski v1 paketlerini de doğrular. Göç, plan,
dışa aktarma ve çevrimdışı doğrulama makbuz oluşturmaz. Aşama II, geri yüklenen arşiv,
yeniden hesaplanan değerler ve günlük denetimler eşleşip geri yüklenen arşiv `healthos verify`
denetiminden geçtikten sonra bir makbuz ekleyecek. İçe aktarma yayımlandıktan sonra aynı paketi
yeniden içe aktarma girişimi reddedilir ve ikinci bir makbuz eklenmez.

`20261227_0064_token_placeholder` revizyonuyla yazılan paketler ayrıca `archive_redactions`
tablosunu, yani saklanan gövdesini bir göçün değiştirdiği Garmin belirteç satırlarının listesini
taşır ([ayrıntılar](../MIGRATIONS.md#token-body-placeholder--20261227_0064_token_placeholder)).
Bunlar için de güncel doğrulayıcı gerekir.

Her makbuz yerel kimliği, içe aktarma zamanını, doğrulanmış özgün bildirim dosyasının SHA-256
özetini, paket biçimi sürümünü, kaynak yazılım ve şema sürümlerini, karşılaştırılan kaynak
tabloların sıfır olanlar dâhil satır sayılarını ve başarı sonucunu taşır. Sonraki dışa
aktarımlar önceki makbuzları da taşır. İçe aktarma zamanı, özet ve sayılar paketler arasında
bağ kurmaya veya hangi veri türlerinin bulunduğunu anlamaya olanak verebilir. Makbuzlar yerelde
kalır ve otomatik olarak silinmez. Ölçüm, kaynak satır kimliği, kullanıcı, cihaz veya hesap
kimliği, konum, dosya adı veya yolu, paket ya da bildirim içeriği, kimlik bilgisi, çalıştırma
belirteci, serbest metin, hata ve kayıt başına özet içermez. Makbuz geçmişi varsa göç geri alınamaz.

Aşama II’nin iç ön denetimi, paket bütünlüğünü doğruladıktan sonra geçmiş makbuzları ve
uyumluluğu denetler, ardından kurulumun boş olduğunu doğrular ve kurulumu ayırır. Özgün bildirim
dosyasının özetini ayrı saklayın. Girdiyi salt okunur tutun, geçici açık metin için özel disk alanı
kullanın ve hizmetleri kapalı tutun. Kullanımda olan ya da önceki kullanıma ait iz taşıyan hedef
reddedilir.
Kendi veritabanı ya da rol ayarı veya oturum açma olay tetikleyicisi olan hedef de reddedilir.
İşletmeciye ayrılan bağlantı yolu bir süper kullanıcı kullanmalı ve olağan yazıcıları dışarıda
tutmalı, boş şema örneği ise bu kurulumda bağımsız olarak yürütülen temiz göçlerden alınmalıdır.
Denetim, sunucu ikili dosyalarına ve hedefin önyükleme kataloğu adlarına güvenir; hedefi
`template0` üzerinden UTF-8 kodlamasıyla oluşturun ve başka hiçbir süper kullanıcının ona
erişmesine izin vermeyin. Planlayıcı istatistikleri, kullanılıp boşaltılmış bir hedefi yalnız
önceki satırlardan alınmış örnekler durdukça gösterir; hedefin hiç kullanılmadığını kanıtlayamaz.
Temiz bir hedefte bir tablonun `VACUUM FULL` gibi bir işlemle tamamen yeniden yazılması, denetimin
karşılaştırdığı katalog durumunu değiştirirse hedef reddedilebilir. `public.weight` testinde
`VACUUM FULL` iki sütunun eksik değer üstverisini kaldırdı ve hedef reddedildi. Tablosu yeniden
yazılmış bir hedefi temiz göçlerden yeniden oluşturun. Denetim, kabul ettiği 200.000
katalog satırından ya da 64 MiB ham değerden sonra sabit bir retle durur; bu sınır sürecin
belleğini değil, kabul edilen miktarı sınırlar.

Hedef PostgreSQL sunucusuna ve onun süper kullanıcısına güvenilir. Hedef ön denetimi kazalara karşı
korur (kullanılmış ya da değiştirilmiş bir kurulum, aynı hedefi ayırmaya çalışan içe aktarıcılar,
çökmeler); hedef sunucuda zaten süper kullanıcı olan bir saldırgana karşı bir savunma değildir.

Yeniden kurma kazalara karşı korur: paketin ham satırlarıyla tutarsız bir dışa aktarıcı, bakım ya da
önbellek durumu, kesik, karışık ya da bölünmüş bir paket, eskimiş ya da bozuk bir önbellek paketi,
başarısız ya da yinelenen bir yeniden kurma. Adayın türetilmiş durumunu paketteki ham satırların
ürettiğine karşı doğrular ve paketin kanıtları olan yerde onlarla karşılaştırır. Bir paketin
satırlarını ya da kanıt satırlarını üye sağlama toplamları ve manifest özetiyle birlikte yeniden yazan
birine karşı bir savunma değildir: paket baytlarının özgünlüğü yalnız sahibin ayrıca sakladığı manifest
özetinden gelir ve güvenilecek bir geri yükleme (K'nin makbuzu ve yayını) bu özetin verilmesini ve
eşleşmesini gerektirir. Yeniden kurma saklı duruma güvenmez: özel kopyadaki önbellekler, paketler,
hücreler, sözlük girdileri, saklı günler, rota paketleri ve bağlantılar ürünün kendi okuyucularıyla
paketteki ham satırlara karşı doğrulanır. Ürünün koduna ise güvenir: dışa aktarmada ve yeniden
kurmada aynı biçimde bulunan ortak bir işlevdeki kusur bir ürün kusurudur, o işlevin kendi testlerinin
konusudur ve canlı kurulumu da aynı biçimde etkiler; yeniden kurma ürünün ikinci bir yazımı değildir.

Aracın önceki bir sürümünden geçerken, belirlenen kurulumda bu sürümü kullanarak hem boş şema
örneğini hem desteklenen son şema sürümünün örneğini bağımsız olarak yeniden alın. Şema
özetleri bire bir eşleşmelidir.

Özel kurtarma günlüğü, kurulum başına tek bir kalıcı işletmeci dizinidir (kip 0700; sunucunun
diskinde, kod deposu, kapsayıcı katmanları ve geçici dosya sistemleri dışında). Bu dizin, kimliğini
kurulum yapılandırmasının da tuttuğu bir depo kaydıyla bir kez kuruluma bağlanır; bu kaydı taşımayan
ya da başka bir kayıt taşıyan dizin reddedilir. Kurulumun her içe aktarıcısı aynı sunucuda aynı
dizini bağlamalıdır, çünkü içe aktarıcıları oradaki kilit dosyası sıraya koyar; kaydın bir kopyasını
taşıyan iki ayrı dizini kod ayırt edemez. Hedef ayrıldıktan sonraki bir çökme (süreç SIGTERM dahil
öldürülür, sunucu durur ya da ayırmanın veritabanı oturumu kaybedilir) kalıcı bir kayıt bırakır ve
yeniden deneme hangi çalışma alanını kullanırsa kullansın kayıt çözülene kadar reddedilir. Komutun
ele aldığı bir kesinti, örneğin Ctrl-C, düzenli temizlik sırasında kendi kaydını kaldırır ve yeniden
deneme kabul edilir. Ayırmadan önceki bir kesinti en fazla kullanılmamış bir çalışma dizini bırakır.
Bu aşamaya ait eksiksiz
bir kayıt (`reserved` aşaması, bu proje ve hedef), aynı hedef kilidini alan iç uzlaştırma adımıyla
kaldırılır. Başka her kayıt yerinde kalır: tüm içe aktarıcıları durdurun, kaydı ve depo dizinini
değiştirmeden bir kenara kopyalayın, hedefin kimliğinin ve boşluğunun hâlâ uyduğunu ve kayıtta adı
geçen hiçbir özel aday veritabanı ya da rol bulunmadığını denetleyin; ancak ondan sonra kaydı
tarihli bir notla depodan çıkarın.

Aşama II yüklemesi özel bir veritabanında yapılacak. Paketin bildirdiği kapsamda tüm sağlık
kayıtları ve diğer asıl kayıtlar, maskelenmiş Garmin belirteç alışverişi izleri ile eklenti webhook
teslimat izleri dışında eksiksiz ve aynen geri yüklenecek. İçe aktarma bu izleri atlayacak ve
atlanan satırları her tablo için sayısı ve gerekçesiyle hem makbuzda hem raporda “geri
yüklenmedi” olarak gösterecek. Türetilmiş değerler yeniden oluşturulup denetlenecek. Bildirim
dosyası dışa aktarma kapsamını gösterir. İçe aktarma makbuzu ve raporu ayrıca geri yüklemede
atlanan iki iz sınıfını kaydedecek. Ön denetim bu iki izi şimdiden sayar. Yeni başarı makbuzu,
karşılaştırma ve bağımsız doğrulamadan sonra yazılır. Eklenti sahipleri devre dışı kalır.
Sağlayıcıları yeni kimlik bilgileriyle yeniden bağlayın. Garmin geçmişi çevrimdışı okunabilir
kalacak. Yeni veri almak için yeni kurulumda geçerli Garmin Kişisel API anahtar dosyasını
yapılandırın; istemci yeni erişim belirtecini kendisi alır. Eski webhook teslimatlarının yeniden
deneme ve yinelenen teslimatı tanıma bilgileri geri yüklenmeyecek. Eklenti yeniden
etkinleştirildikten sonra gönderenin tekrarladığı bir teslimat yeniden işlenebilir. Geri
yüklemeden sonra eklenti sahiplerini devre dışı tutun ve bilerek yeniden göndermeden önce durumu
belirsiz teslimatları gönderenle karşılaştırın.

Henüz bir komut olmayan iç Aşama II yüklemesi ayrılmış hedefe hiçbir şey yazmaz. Aynı ayırma altında
çağrının adını taşıyan, ayrılmış hedefin yerel ayarlarını kullanan ve kendi oturumlarının hata
satırlarını sunucu günlüğüne yazmayan (yalnız FATAL ve PANIC; hatalar işletmeciye sabit kodlarla
ulaşır) özel bir kardeş veritabanı oluşturur, onu paketin tam kaynak sürümüne göç
ettirir ve korunan satırları özgün anahtarları ve zamanlarıyla yalnız ekleyerek yükler; bunu oturum
açamayan, arşiv tablolarında güncelleme, silme ve boşaltma yapamayan, çağrıya ait bir rolle yapar.
Kaynakta silinmiş kayıtlar arşivlenmiş silme geçmişini aynen korur; onlar için yeni silme olayı
oluşmaz. Anahtar dizileri geri yüklenen anahtarlardan sonra devam eder. Yükleyici ardından yüklenen
her tabloyu yeniden okur ve paketin sayılarını ve satır özetlerini arar, yalnız özel kopyayı güncel
şemaya yükseltir ve aynı değerleri yeniden denetler. Yayımlama gelene kadar özel kopya sonunda
atılır.

Henüz bir komut olmayan iç Aşama II yeniden kurulumu, temel değerleri bu özel kopyada paketten
kopyalamadan kendi geri yüklenen kayıtlarından yeniden türetir: normalleştirilmiş ölçümleri alımın
kullandığı aynı normalleştiriciyle, paketteki karantina kararlarını tam anahtarlarıyla bu ölçümlere
uygulayarak, FIT rotalarını, nabız, adım ve kapsam saat önbelleklerini her biri hazır olana dek ve
kayıtlı her günü. Aynı rolle çalışır; rol artık yalnız türetilmiş tablolara ve onların iş kuyruklarına
yazabilir, her arşiv tablosu salt okunur kalır ve geri yüklenen her tablo sonrasında değişmeden
okunmalıdır. `--no-derived` ile paketin tek kopya olarak tuttuğu ölçümler aynen geri yüklenir ve asla
üzerine yazılmaz. Ardından özel kopyanın mantıksal anahtarları ve değer özetleri her türetilmiş tablo
için paketinkilerle karşılaştırılır; dışa aktarmada güncel olmayan bir önbellek artık aynı
değerlerle güncel olmalıdır. Paketin kanıtları yeniden kurulan anahtarları adlandırmalıdır: bir tablonun anlamsal özetindeki her
anahtar birebir; fiziksel anahtarlar (onu adlandıran hücreler üzerinden karşılaştırılan kapsam
kaynak listesi ve hücrelerinin hepsi emekliye ayrıldığı için özet dışında listelenen kapsam
saatleri) ve aşağıdaki doldurmalar ise tek tek kanıtlanmaz, eşleştirilip sayılır. Türetilmiş verili
pakette kanıtlar paketin taşıdığı satırlarla da uyuşmalıdır: normalleştirilmiş ölçümler, rotalar,
günler, nabız ve adım saatleri paketteki satırlarıyla, kapsam saatleri paketteki hücreleri ve kaynak
listesiyle, güncel olmadığı işaretlenen bir kayıt da geri yüklenen kayıtlarla denetlenir. Yeniden
kurmanın doğrulayamadığı bir hazır durum etiketi (bir önbelleğin dışa aktarmada güncel olup olmadığı
hiçbir paketin taşımadığı bakım durumuna bağlı olabilir; türetilmiş veri olmadan bu, 31 günden uzun
bir adım kaydının ulaştığı adım saatleri dışındaki her önbellek etiketi için geçerlidir) doğrulanmış
yenileme değil, doğrulanmamış olarak sayılır; hiçbir satırın ya da yeniden kurulan anahtarın
desteklemediği bir kanıt satırı da öyle. Bir adım saatinin etiketi saatin tamamı içindir: 31 günden
uzun bir adım kaydının ulaştığı saatte saatin tamamı ham kayıtlardan okunur, daha kısa bir pencere
(saatin içinde biten bir gün) ise saatin paketini okuyabilir. Türetilmiş verili pakette bu paket ham
kayıtlarla denetlenir ve yeniden kurma paketin onlarla uyuşmadığı bir arşivi reddeder
(`snapshot_proof`; dışa aktarmanın kendisi bunu denetlemez);
türetilmiş veri olmadan paket arşivde yoktur, bu saatler doğrulanmamış kısa okumalar olarak sayılır.
Bu sayılardan biri sıfırdan büyükse ya da önceden dolmuş saatler veya okunamayan ya da
ayrıştırılamayan yüklemeler (aşağıda) varsa yeniden kurma kısmi bir doğrulamadır; bunlar olmadan da her okuyucu penceresinin
aynı değerleri verdiği kanıtlanmış olmaz. Kanıtları kendi satırlarıyla ya da geri yüklenen
kayıtlarla uyuşmayan, bu sürümün okuyamadığı bir sağlayıcının ölçümünü tutan ya da (`--no-location`
ile) özel kopyada çıkarmanın gizleyeceği satırlar bırakan paket reddedilir. Bazı durumlar
reddedilmez, sayılır. Bir FIT yüklemesinin dışa aktarmada henüz türetmediği rota paketleri ve
antrenman bağlantıları saklanan dosyadan türetilip ona karşı denetlenir; özel kopya sonra saklanan
dosyaların gerektirdiği güncel paketleri ve bağlantıları birebir tutmalıdır; baytları okunamayan ve artık
ayrıştırılamayan yüklemeler ayrı ayrı sayılır, her biri sonucu kısmi yapar. 31 günden uzun bir adım kaydının ulaştığı adım saatleri kaynakta olduğu gibi
ham kayıtlardan okunmaya devam eder. Paketin listelediği ama özel kopyanın hiç dokunmadığı nabız ve
adım saatleri (tek kaydı taşınınca boşalan bir saat) orada geri yüklenen kayıtlardan kurulup
karşılaştırılır. Yalnız özel kopyada olan bir nabız, adım ya da kapsam saati, önbelleği hazırsa ve
ham kayıtların verdiğini birebir veriyorsa dışarıda bırakılır, değilse reddedilir: boş olanı
sayılır; boş olmayanı (o önbelleği ekleyen geçişten veriyle yükseltilip ilk dolumundan önce dışa
aktarılan, bu yüzden paketinde kanıt satırı olmayan bir arşiv) önceden dolmuş olarak sayılır ve
kaynaktaki önbellek durumu doğrulanmamış kalır. Paketin satırlarından bağımsız olarak, geri yüklenen
ham kayıtların doldurduğu her saat özel kopyada bulunmalıdır (bir nabız ya da adım paketi, etkin bir
kapsam saati); yoksa yeniden kurma reddedilir. Bir okuyucunun beslendiği her türetilmiş tabloda,
okuyucunun özel kopyanın önbelleğinden döndürdüğü, aynı okuyucunun ham kayıtlardan hesapladığına
okuyucu çıktısı düzeyinde eşit olmalıdır (listelensin ya da listelenmesin hazır her nabız, adım ve
kapsam saati ile her kanonik gün); böylece kaynağın bakımının da yaptığı bir hata orada yakalanır.
Eklenti izdüşümleri ve örnek satırlar ayrı bir yeniden oynatma adımından (J bölümü) gelir; o adım
olmadan bunları taşıyan bir paket reddedilir. Bu adım hiçbir eklentiyi başlatmaz, eklenti kodu
yüklemez ve izin vermez: her eklenti sahibi yükleyicinin oluşturduğu devre dışı, hiç kurulmamış
satır olarak kalır. Kaydedilmiş her eklenti çıktısı kurulumun kendi alan dönüşümü ve izdüşüm
yazıcısıyla yeniden yazılır ve üretildiği arşiv makbuzuna bağlanır (eskimiş ya da düzeltilmiş bir
çıktı bu tarihsel makbuzu korur, bugünün en yeni sürümüne bağlanmaz). Eklentinin kaydettiği kararı
yeniden üretir; eklentinin algoritmasını yeniden çalıştırmaz. Örnek satırlar örnek veri üreteciyle
kaydedilmiş saat ve anahtarda yeniden üretilir. Bilinmeyen bir satır biçimi, türü, sahibi, üreteci ya
da tablosu atlanmaz, reddedilir; yeniden kurulan satırlar ve sahiplikleri sonra her türetilmiş tablo
gibi karşılaştırılır. Dışa aktarıcı, türetilmiş veri içermeyen bir paketin hangi satırları
dışarıda bırakabileceğini seçerken kaydedilmiş değerleri artık türüyle karşılaştırır (JSON `true`
`1` değildir; sayılar ondalık olarak): yeniden oynatması yalnız türce farklı olacak bir satır
pakette kalır. Garmin'in kendi ölçümleri bu
kurulumun cihaz etiketini alır: kaynaktakinden farklı bir etiket uyuşmazlık olarak bildirilir.

Özel veritabanı ve rol oluşturulmadan önce kurtarma günlüğüne yazılır ve ayırma kilidini hâlâ
tutarken ele alınan bir hatadan sonra kaldırılır. Kilit kaybedilirse ya da süreç ölürse kayıtlı
kalır ve kurtarmayı bekler. Ad çakışmasında öbür nesne korunur ve yalnız bu çalışmanın kendi rolü
kaldırılır. Veritabanını ya da rolü oluşturmakla kimliğini kaydetmek arasındaki bir çökmeden sonra
kurtarma nesnenin bu çalışmaya ait olduğunu kanıtlayamaz: reddeder, nesneyi ve kaydı korur. Nesneyi
inceleyin, yalnız çağrıya aitse kaldırın, sonra kurtarmayı yeniden çalıştırın. Kurtarma, iki
günlük aşaması için tek bir iç adımdır. Günlük kaydı çalışmanın özel çalışma kökünü ve o dizinin
kimliğini taşır: kurtarma kökü oradan kendisi bulur, kök yoksa ya da değiştirilmişse reddeder,
çalışmanın dosyalarını işaret dosyası en son olacak biçimde siler ve kaydı ancak ondan sonra
kaldırır; ölen çalışmanın özel çalışma dizinini de kaldırır.

Kayıtlar çalışma kökünü taşımaya başlamadan önce (bu sürümden önce) yazılmış günlük kayıtlarını
kurtarma reddeder ve yeniden denemeyi engeller. Çalışma kökünü (`scratch`) kimliği
(`scratch_identity`) olmadan taşıyan, bu sürümün önceki derlemelerinin yazdığı kayıtlar da öyle.
Eksik kimliği, kayıtlı yolda bugün bulunan dizinden asla eklemeyin: o dizin çalışmanın kökü
olmayabilir. Her iki türden bir kaydı boşaltmak için: tüm içe aktarıcıları durdurun, kaydı ve
günlük deposunu değiştirmeden bir kenara kopyalayın, hedefin kimliğinin ve boşluğunun hâlâ uyduğunu
denetleyin, o çalışmanın kullandığı çalışma kökü altındaki `healthos-import-<invocation>` dizinini
bulup silin (kayıtlı bir `scratch` yalnız nereye bakılacağını söyler), kayıtta adı geçen aday
veritabanı ya da rol kalmadığını denetleyin (varsa çağrıya ait olduğunu doğruladıktan sonra
kaldırın) ve kaydı ancak ondan sonra tarihli bir notla depodan çıkarın.

JSON değerleri paketin yazdığı biçimde geri yüklenir. Dışa aktarma JSON öğeleri arasındaki
boşlukları kaldırır; bu yüzden bir json sütunu sıkıştırılmış metni tutar, bu sürüm 1 biçiminin bir
özelliğidir. Bir jsonb değeri PostgreSQL'in onu yazdırdığı biçimde olmalıdır (sıradan karakterler
kaçışsız, sayılar üssüz, anahtarlar saklanan sırada, yinelenmeden); yoksa paket hiçbir şey
yüklenmeden reddedilir. Bu içe aktarmanın iki sınırı kayıp değil, açık bir rettir: ilk 4.096 baytı
aynı olan, 4.096 baytı aşan eşit uzunluktaki JSONB anahtarları ve 4.096'dan fazla eklenti sahibi. Yerel ayar
sağlayıcısı builtin olan ya da ICU kuralları tanımlanmış bir hedef de reddedilir.

Ana makinedeki Compose proje dizininde çalışın ve önceden oluşturduğunuz özel bir hedef dizin
kullanın. Betik Bash, Python 3 ve Docker Compose gerektirir. Şifreleme için age gerekir.

```sh
docker compose exec -T app healthos export-package --plan
scripts/export_package.sh /private/export/history.zip
scripts/export_package.sh /private/export/history.zip.age --age-recipient AGE_PUBLIC_RECIPIENT
```

Plan, kapsamdaki satır sayılarını, disk tahminini ve çıkarılan verileri JSON olarak yazar.
Planla dışa aktarımda aynı seçenekleri kullanın. Betik bunu kendisi yapar. Boş alan, tahmin ile
1 GiB toplamından büyük olmalıdır. Tahmin bilinmiyorsa pozitif bir `--reserve-bytes N` değeri verin.
Tahminden büyük bir ayırma gereken alanı artırır, hiçbir zaman azaltmaz.
Tahmin bilerek geniş tutulur. Uydurma arşivlerde paket tahminden 6,7 ile 9,4 kat küçüktü;
betiğin, son paket boyutunun yaklaşık on katı artı 1 GiB boş alan istemesini bekleyin.
Betik dosyayı 0600 izinleriyle yazar ve mevcut hedefin
üzerine yazmadan yerleştirir. Hedef dosya sistemi sabit bağlantıları desteklemelidir. age
kullanılırsa akış diske ulaşmadan önce ana makinede şifrelenir. Dışa aktarma betiğine yalnızca açık
alıcı anahtarını verin.

Betik `kill -9` ile sonlandırılırsa dışa aktarım arka planda yazmaya devam eder ve hedef dizindeki
`.healthos-export.partial.*` dosyası şifrelenmemiş arşivin tamamı olabilir. `docker compose top app`
çıktısında `healthos export-package` kalmayınca bu dosyayı silin.
Betik iptal edildiğinde uygulama kapsayıcısındaki dışa aktarımı durdurmaya çalışır.
Terminal kapanırsa veya SSH bağlantısı koparsa dışa aktarım iptal olur. SSH üzerinden uzun
aktarımları `tmux` veya `screen` içinde çalıştırın.

`healthos export-package` ZIP'i standart çıktıya yazar. Terminali yalnızca görebildiğinde
reddeder; `docker compose exec -T` üzerinden göremez. Ana makine betiğini kullanın ya da çıktıyı
her zaman bir dosyaya veya boruya yönlendirin.
İlerleme iletileri ve bildirim dosyasının SHA-256 özeti standart hataya gider. Plan ve dışa
aktarımın her biri tekrarlanabilir okumalı, salt okunur bir anlık görüntü kullanır.
Dışa aktarım, veritabanını okuduğu süre boyunca tek bir işlemi açık tutar. Gece yedeğinin ve
mutabakatın bitmesini bekleyin. Pazar günkü haftalık mutabakat sırasında çalıştırmayın. Tahmin
iki anlık görüntü arasında değişebilir. [İşletim kılavuzu](../RUNBOOK.md)

- `--no-derived` yeniden üretim desteklendiğinde türetilmiş kopyaları çıkarır. Günlük
  denetimler, karantina kararları ve yeniden üretim girdileri kalır. Bazı girdiler kişisel değer
  taşır. Saklanmaya devam eden satırlar bildirim dosyasında belirtilir.
- `--no-location` indirilen Garmin FIT dosyalarını, elle içe aktarılan FIT dosyalarını, türetilmiş rotaları
  ve çıkarılan kanıtlara bağlı satırları çıkarır. Google, Apple, Garmin ve eklenti içerikleri,
  notlar ve dosya adları hâlâ yer bilgisi içerebilir. Bildirim dosyası çıkarılan verileri listeler
  ve kalan satırlarda tanınan konum alanlarını sayar. Sonuç hassas veri taşır.
  Saklanan bir eklenti çıktısı tanınan konum alanları içeriyorsa ve yeniden oynatma girdisi yoksa
  plan ve dışa aktarım `plugin_retained_location` nedeniyle durur. Bu ret iki dışa aktarım biçimi
  için de geçerlidir.
- Apple içe aktarma üst verileri, atlanan dosyalar dahil, özgün üye adlarını içerebilir.
  Bu adları özel tutun. Özgün Apple yüklemesinin baytları arşivde bulunmaz.

Başarılı dışa aktarımdan sonra standart hatadaki `MANIFEST.json SHA-256` özetini ayrı ve
güvenilir bir yerde saklayın. age ile şifrelenmiş dosyayı eşleşen kimlikle kendi makinenizde
açın. Açılan ZIP için yeni ve özel bir hedef seçin. Doğrulamanın geçici dizini disk üzerinde
olmalıdır. Bağımsız doğrulayıcı Python 3.12 veya sonrasını gerektirir.
macOS'taki `/usr/bin/python3` bu iş için eskidir; Python 3.12 veya sonraki bir kurulum kullanın.
Compose kurulumunda bağımsız doğrulayıcıyı ana makinede çalıştırın.

```sh
(umask 077; set -C; age --decrypt -i /private/keys/export-identity \
  /private/export/history.zip.age > /private/export/history.zip)
python3 scripts/verify_package.py /private/export/history.zip --manifest-sha256 HEX
```

`healthos` komutu ana makinede çalışıyor ve dosyaya erişebiliyorsa şu komutu kullanın.

```sh
healthos verify-package /private/export/history.zip --manifest-sha256 HEX
```

`HEX` yerine ayrı sakladığınız özeti yazın. Doğrulama, pakette tutulan verileri ve bütünlüğünü
denetler. Özeti verirseniz bildirim dosyasının kaydettiğiniz dışa aktarımla eşleştiği de
denetlenir. Ayrı özet yoksa tutarlı paket için `healthos verify-package` 0, bağımsız doğrulayıcı
3 döndürür. İkisi de doğrulama başarısız olduğunda 1 döndürür. Geçersiz komut seçeneklerinde
`healthos` komutları 2, bağımsız doğrulayıcı ise geçersiz bir `--manifest-sha256` değeri için
1 döndürür. Doğrulamayı disk üzerinde geçici alanı olan yerel bir makinede çalıştırın.
Saklı kayıt özetleri katı okunan saklı metne göre denetlenir; PostgreSQL'in `-0.0` ya da
`1e+16` yazımını değiştirdiği bir jsonb kaydı, yalnız sınırlı bir yazıcı yazımı özetini yeniden
üretirse geçer ve böyle kayıtlar ayrı bir satırda sayılır
([her denetimin kanıtladığı](data-safety.tr.md)).

Felaket kurtarma için [şifreli tam veritabanı yedeğini ve kurtarma adımlarını](data-safety.md#database-backup-and-restore)
kullanın. Boş kuruluma Aşama II içe aktarımı ve geri yüklenen değerlerin eşitliği beklemede.

### Türkçe · 0063'ten önce yazılan paketler (günlük bağlam /1)

Bir paketin `MANIFEST.json` dosyası iki ayrı sürüm taşır. `format_version` ZIP düzenidir ve `1`
değerindedir. `read_context.methods.daily` günlük denetim bağlamıdır: bu sürüm
`dashboard_selected_days/2` yazar, çünkü denetlediği günlük değerler `20261213_0063_daily_validity`
göçünün geçerlilik kurallarına uyar. İkisini ve paketi yazan yazılımı paketi açmadan okuyun:

```sh
python3 -c 'import json, sys, zipfile; m = json.loads(zipfile.ZipFile(sys.argv[1]).read("MANIFEST.json")); print(m["format_version"], m["read_context"].get("methods", {}).get("daily"), m["application"]["version"], *m["application"]["alembic_heads"])' /private/export/history.zip
```

Önceki bir sürümün yazdığı, günlük bağlamı `dashboard_selected_days/1` olan paket özgün özetiyle
bütünlük doğrulamasından yine geçer. Bu sürüm onu yeniden üretmez: iç Aşama II yükleyicisi, bu
sürümün yazdığından başka her günlük bağlamı, günlük sayılar aynı olsa bile, bir hedef ayırmadan
önce reddeder (`replay_unsupported`). Yeniden üretim kısıtı bildiren bir paket de aynı biçimde
reddedilir. Önceki `source-daily/12` ya da `source-daily/13:…` yöntemlerinin veya seçili
`source-daily/15:…` yönteminin önbellek günlerini tutan bir kurulum, bu satırlar için
`derived_day_method` bildiren bir `/2` paketi yazar.

Ne bu sürümde ne de bir öncekinde bir paketi geri yükleyen yayımlanmış bir komut vardır:
`healthos` yalnız `export-package` ve `verify-package` sunar, Aşama II yüklemesi içtir. Elinizde
yalnız paket varsa ondan kurtarma yolunu koruyun:

- Özgün ZIP'i salt okunur saklayın; yanında ayrıca kaydedilmiş `MANIFEST.json SHA-256` özeti ve
  onu yazan yazılımın tam sürümü (çalışma kopyasının Git commit'i ve uygulama imajı) bulunsun.
  Bildirim dosyası `application.version`, `application.alembic_heads` ve
  `application.plugin_revisions` alanlarını içerir, commit'i içermez. ZIP'i bu özetle doğrulayın (`--manifest-sha256`). Dosyayı hiçbir zaman
  düzenlemeyin, yeniden etiketlemeyin ya da yeniden paketlemeyin: değiştirilmiş bir
  `read_context.methods.daily` bildirim özetini değiştirir ve kaydedilen özet artık eşleşmez.
- Kaynak veritabanı hâlâ duruyorsa tam veritabanı yedeğini saklayın; yükseltmeden sonra, kurulum
  denetlendiğinde yeni bir paket dışa aktarın. Yeniden dışa aktarmak geri yüklemeyi garanti etmez:
  hâlâ `source-daily/12`, `source-daily/13:…` ya da `source-daily/15:…` günleri tutan bir
  kurulumun yeni paketi bu kısıtı bildirir ve yukarıdaki gibi reddedilir.
- `/1` paketten kurtarma, onu yazan yazılım sürümüyle ayrıca incelenen, yalıtılmış bir işlemdir.
  Felaket kurtarma yolu tam veritabanı yedeği olarak kalır.

Yazılım sürümünü yükseltmeden önce kaydedin
([Upgrade to 0063 with services stopped](../RUNBOOK.md#upgrade-to-0063-with-services-stopped)):
güncelleme hem çalışma kopyasını hem uygulama imajını değiştirir ve paket commit'i içermez.
Bugünkü çalışma kopyası ve imaj o sürüm için yalnız birer adaydır: paketi ancak dışa aktarımdan bu
yana hiçbir şey çekilmediyse ya da yeniden derlenmediyse onlar yazmıştır. Paketi hangi sürümün
yazdığını (kökenini) bilmiyorsanız onları yazan olarak değil, aday olarak kaydedin.

8 Aralık 2026'da, 0.3.1 sürümü yayımlanmadan önce, uydurma arşivlerle, Apple silikon bir Mac mini
üzerinde ölçüldü (8 işlemcili, 16 GiB belleğe sahip Docker sanal makinesi; PostgreSQL belleği 2 GiB
ve 4 GiB ile sınırlı). 20 yıla yayılan, 1,6 milyon satır ve 1,2 GB saklanmış yanıt gövdesi içeren
bir arşivin planı yaklaşık 8,5 dakika, dışa aktarımı 20 dakika, doğrulaması 4 dakika sürdü ve 1,42
GB'lık bir paket oluştu; onda biri büyüklükteki arşivde bu süreler yaklaşık 1, 1,5 ve 0,3 dakikaydı.
Dışa aktarma işlemi en fazla 139–142 MiB bellek kullandı; bunun yaklaşık 111 MiB'ı komutun yükleme
tabanıdır (uygulamayı yüklemenin sabit maliyeti). Mühendislik bütçesi bu taban artı en çok 32 MiB'tır ve
arşiv boyutuyla büyüme 16 MiB sınırına karşı en çok 1,1 MiB oldu. Paket yazıcının kendisini bir birim testi
128 MiB'ın altında tutar. Bağımsız doğrulayıcı en fazla 44 MiB bellek kullandı ve bu değerler iki boyutta da
aynı kaldı. Dışa aktarım uygulama kapsayıcısında geçici alana hiçbir şey
yazmadı; PostgreSQL 377 MB geçici dosya yazdı ve dışa aktarımın veritabanı oturumu 40 MiB'ın altında
bellek kullandı. Betiği iptal etmek kapsayıcıdaki dışa aktarımı 1,3 saniye içinde durdurdu.
