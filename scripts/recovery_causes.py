"""Fixed names for why a child of a recovery step failed, read from its error output."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from .recovery_limits import DOCKER_ERROR, FACTOR_OPTION, ErrorLines, Explained

TEMPORARY = "Temporary: a new attempt can pass / Geçici: yeni bir deneme geçebilir"
PERMANENT = (
    "Not temporary: a new attempt fails the same way until this is resolved / "
    "Geçici değil: bu giderilmeden yeni deneme de aynı düşer"
)
OPEN = (
    "Whether a new attempt can pass is not known / Yeni bir denemenin geçip geçmeyeceği bilinmiyor"
)
# Recovery loads and migrates with automatic vacuum off (restore_archive.SERVER_CONFIG).
NOT_AUTOVACUUM = (
    "Recovery keeps automatic vacuum off until the migrations end, so a session opened on this "
    "copy by hand most likely held the lock; open none before the recovery ends / Kurtarma, "
    "göçler bitene kadar otomatik vakumu kapalı tutar; kilidi büyük olasılıkla bu kopyada elle "
    "açılmış bir oturum tutuyordu, kurtarma bitmeden oturum açmayın"
)


@dataclass(frozen=True)
class Cause:
    english: str
    turkish: str
    # What a new attempt of the same recovery can expect.
    nature: str = OPEN
    advice: str = ""

    def explained(self) -> Explained:
        return Explained(f"{self.english} / {self.turkish}", self.nature)


STEP_NAMES = {
    "restore": ("Database restore", "Veritabanını geri yükleme"),
    "analyze": ("Planner statistics", "Planlayıcı istatistikleri"),
    "listing": ("Dump listing", "Döküm listesi"),
    "release": ("Release check", "Sürüm denetimi"),
    "role-check": ("Role settings", "Rol ayarları"),
    "migrate": ("Migration", "Göç"),
    "role": ("Role setup", "Rol kurulumu"),
    "verify": ("Archive verification", "Arşiv doğrulaması"),
}

UNKNOWN = Cause(
    "the cause is not among the known ones",
    "neden bilinenler arasında değil",
)
UNKNOWN_REVISION = Cause(
    "The backup is at a revision this application image does not know; use the image of the "
    "release that made the backup, or a newer one",
    "Yedek, bu uygulama imajının tanımadığı bir göçte; yedeği alan sürümün ya da daha yeni bir "
    "sürümün imajını kullanın",
    PERMANENT,
)
DOCKER = Cause(
    "a Docker command this step needs failed; the step's own program gave no result",
    "bu adımın gerektirdiği bir Docker komutu başarısız oldu; adımın kendi programı sonuç vermedi",
)
AUTOVACUUM_OFF = Cause(
    "Automatic vacuum could not be turned on again after the migrations",
    "Göçlerden sonra otomatik vakum yeniden açılamadı",
)
WRONG_SCHEMA = Cause(
    "The migrated database differs from the release: a table is missing or the revision is not "
    "the newest",
    "Göçten sonra veritabanı sürümle uyuşmuyor: bir tablo eksik ya da göç en yenisi değil",
    PERMANENT,
)

_LOCKED = Cause(
    "a table it needs is locked by another session",
    "gereken bir tablo başka bir oturumda kilitli",
    TEMPORARY,
)
_LOCKED_BY_HAND = replace(_LOCKED, advice=NOT_AUTOVACUUM)
_AUTOVACUUM = Cause(
    "autovacuum was still working when the wait for it ended, although recovery keeps it off",
    "autovacuum için beklenen süre doldu, hâlâ çalışıyordu; oysa kurtarma onu kapalı tutar",
)
_OPEN_TRANSACTION = Cause(
    "another transaction stayed open",
    "başka bir işlem açık kaldı",
    TEMPORARY,
)
_SECOND_MIGRATION = Cause(
    "another migration is running on this database",
    "bu veritabanında başka bir göç çalışıyor",
    TEMPORARY,
)
_DISK = Cause("PostgreSQL ran out of disk space", "PostgreSQL'in disk alanı bitti", PERMANENT)
_SHARED_MEMORY = Cause(
    "PostgreSQL ran out of shared memory (/dev/shm in its container), not of disk space",
    "PostgreSQL'in paylaşımlı belleği (kabındaki /dev/shm) bitti; dolan disk değil",
)
_MEMORY = Cause("PostgreSQL ran out of memory", "PostgreSQL'in belleği yetmedi")
_CONNECTION = Cause(
    "the connection to PostgreSQL was lost or could not be made",
    "PostgreSQL bağlantısı koptu ya da kurulamadı",
)
_CONSTRAINT = Cause(
    "stored rows do not satisfy a constraint",
    "saklı satırlar bir kısıta uymuyor",
    PERMANENT,
)
_PENDING = Cause(
    "the backup holds day invalidations not processed yet, and this migration refuses to run "
    "with them",
    "yedekte henüz işlenmemiş gün geçersizleştirmeleri var; bu göç onlarla koşmaz",
    PERMANENT,
)
_PAYLOADS = Cause(
    "some stored payloads would read back differently after the conversion to jsonb, so nothing "
    "was converted",
    "bazı saklı gövdeler jsonb'ye çevrilince farklı okunacaktı; hiçbiri çevrilmedi",
    PERMANENT,
)
_ISOLATION = Cause(
    "default_transaction_isolation is not read committed",
    "default_transaction_isolation değeri read committed değil",
    PERMANENT,
)
_SCHEMA = Cause(
    "a table, trigger or function of the backup is not as this release expects",
    "yedekteki bir tablo, tetikleyici ya da işlev bu sürümün beklediği gibi değil",
    PERMANENT,
)
_STAMP = Cause(
    "the revision stamp of the backup cannot be used by this release",
    "yedeğin göç damgası bu sürümde kullanılamıyor",
    PERMANENT,
)
_NOT_BUILT = Cause(
    "an index or a table could not be rebuilt",
    "bir dizin ya da tablo yeniden kurulamadı",
)
_NOT_OWNER = Cause(
    "PostgreSQL skipped a rewrite only the table's owner may run",
    "PostgreSQL, yalnız tablonun sahibinin yapabildiği bir yeniden yazmayı atladı",
    PERMANENT,
)


def _psycopg(names: str) -> str:
    """A psycopg error class at the start of a line, alone or wrapped by SQLAlchemy."""
    return rf"(sqlalchemy\.exc\.[A-Za-z]+: \()?psycopg\.({names})(: |\) )"


_LOCK_ERROR = _psycopg(r"errors\.(LockNotAvailable|DeadlockDetected)")
_POSTGRES = (
    (_LOCK_ERROR, _LOCKED),
    (_psycopg(r"errors\.DiskFull") + "could not resize shared memory ", _SHARED_MEMORY),
    (_psycopg(r"errors\.DiskFull"), _DISK),
    (_psycopg(r"errors\.OutOfMemory"), _MEMORY),
    (
        _psycopg(r"OperationalError|errors\.(AdminShutdown|CrashShutdown|CannotConnectNow)"),
        _CONNECTION,
    ),
    (
        _psycopg(r"errors\.(Unique|ForeignKey|Check|NotNull|Exclusion)Violation"),
        _CONSTRAINT,
    ),
)
# A refusal of a migration starts with its revision, whole or short. Its rest can hold a record
# key or a count, so no text of it is kept (tests/test_recovery_causes.py reads them all).
_REFUSAL = r"RuntimeError: (20[0-9]{6}_[0-9]{4}\w*:? )?"
_MIGRATE = (
    (_LOCK_ERROR, _LOCKED_BY_HAND),
    (_REFUSAL + r"could not (lock|replace) ", _LOCKED_BY_HAND),
    (_REFUSAL + r"\w+ could not be (built|rewritten) \((LockNot|Deadlock)", _LOCKED_BY_HAND),
    (_REFUSAL + r"\w+ could not be (built|rewritten) \(", _NOT_BUILT),
    (_REFUSAL + "autovacuum has been working since ", _AUTOVACUUM),
    (_REFUSAL + "another transaction has been open since ", _OPEN_TRANSACTION),
    (_REFUSAL + "PostgreSQL skipped the rewrite of ", _NOT_OWNER),
    (_REFUSAL + "runs under read committed only ", _ISOLATION),
    ("RuntimeError: Another migration is running on this database ", _SECOND_MIGRATION),
    (r"RuntimeError: derived_day_pending holds [0-9]+ row\(s\)", _PENDING),
    ("RuntimeError: raw_json -> jsonb would change ", _PAYLOADS),
    ("RuntimeError: (Apple archive|0063:) ", _SCHEMA),
    (_REFUSAL + r"(the append-only triggers of |\w+ was not restored)", _SCHEMA),
    (_psycopg(r"errors\.RaiseException") + "20261227_0064_token_placeholder: ", _SCHEMA),
    (
        # Alembic's log line; its "FAILED: " line goes to standard output.
        r"ERROR \[alembic\.util\.messaging\] (Can't locate revision |Legacy Apple stamp requires "
        "|Version table changed during |Multiple head revisions )",
        _STAMP,
    ),
    *_POSTGRES,
)
_ROLE_CHECK = (
    (
        "provision-app-role: (managed deployments require a separate "
        "|set POSTGRES_APP_USER and POSTGRES_APP_PASSWORD together)",
        Cause(
            "POSTGRES_APP_USER and POSTGRES_APP_PASSWORD are both needed, for a role of its own",
            "POSTGRES_APP_USER ve POSTGRES_APP_PASSWORD birlikte ve ayrı bir rol için gerekli",
            PERMANENT,
        ),
    ),
    (
        "provision-app-role: POSTGRES_APP_USER must ",
        Cause(
            "POSTGRES_APP_USER is not accepted: a plain lower-case name that is neither the owner "
            "nor postgres is needed",
            "POSTGRES_APP_USER kabul edilmedi: sahip ya da postgres olmayan, küçük harfli yalın "
            "bir ad gerekli",
            PERMANENT,
        ),
    ),
    (
        "provision-app-role: POSTGRES_APP_PASSWORD (must|is weaker) ",
        Cause(
            "POSTGRES_APP_PASSWORD is not accepted: use a generated secret",
            "POSTGRES_APP_PASSWORD kabul edilmedi: üretilmiş bir gizli değer kullanın",
            PERMANENT,
        ),
    ),
)
_ROLE = (
    *_ROLE_CHECK,
    (
        r"provision-app-role: role \w+ is (still privileged|a member of )",
        Cause(
            "the application role holds or can borrow more rights than it may",
            "uygulama rolünün izin verilenden çok yetkisi var ya da böyle bir yetkiyi ödünç "
            "alabiliyor",
            PERMANENT,
        ),
    ),
    (
        "provision-app-role: plugin role, credential, grants or archive guards failed ",
        Cause(
            "the plugin role, its credential, its grants or an archive guard was refused",
            "eklenti rolü, kimlik bilgisi, yetkileri ya da bir arşiv koruması kabul edilmedi",
        ),
    ),
    *_POSTGRES,
)
_RELEASE = (
    (
        "(ModuleNotFoundError|ImportError): ",
        Cause(
            "the application image lacks a module this check needs; the image and this checkout "
            "may be of different releases",
            "uygulama imajında bu denetimin gerektirdiği bir modül yok; imaj ile bu kod ayrı "
            "sürümlerden olabilir",
            PERMANENT,
        ),
    ),
)
# pg_restore stops at its first error; the server's message follows the statement that failed.
_SERVER = (
    r'pg_restore: error: (could not execute query|COPY failed for table "[^"]{1,200}"): ERROR:  '
)
_DAMAGED = Cause(
    "the dump is cut short or damaged; take another copy of it",
    "döküm yarım ya da bozuk; başka bir kopyasını alın",
    PERMANENT,
)
_RESTORE = (
    (
        r"pg_restore: error: unsupported version \(",
        Cause(
            "the dump was made by a newer pg_dump than this PostgreSQL image reads, or is damaged",
            "döküm bu PostgreSQL imajının okuduğundan yeni bir pg_dump ile alınmış ya da bozuk",
            PERMANENT,
        ),
    ),
    (
        "pg_restore: error: (could not read from input file: end of file$"
        "|input file (does not appear to be a valid archive|is too short)"
        "|did not find magic string in file header|could not uncompress data"
        "|found unexpected block ID|unrecognized data block type)",
        _DAMAGED,
    ),
    (
        "(pg_restore: error: )?out of memory$",
        Cause(
            "pg_restore ran out of memory, which a damaged dump also causes",
            "pg_restore'un belleği yetmedi; bozuk bir döküm de buna yol açar",
        ),
    ),
    (_SERVER + "could not resize shared memory ", _SHARED_MEMORY),
    (_SERVER + "could not .{1,300}: No space left on device$", _DISK),
    (_SERVER + "out of memory$", _MEMORY),
    (_SERVER + "(duplicate key value violates |could not create unique index )", _CONSTRAINT),
    (_SERVER + ".{1,300} violates (foreign key|check|not-null) constraint", _CONSTRAINT),
    (
        _SERVER + "unrecognized configuration parameter ",
        Cause(
            "the dump needs a newer PostgreSQL than this image",
            "döküm bu imajdakinden yeni bir PostgreSQL istiyor",
            PERMANENT,
        ),
    ),
    (
        "pg_restore: error: (connection to server "
        "|(could not execute query|error returned by PQputCopy(Data|End)): "
        "(server closed the connection |no connection to the server))",
        _CONNECTION,
    ),
)
# psql with VERBOSITY=sqlstate writes a code and no message text, in any language of the server.
_CODE = r"psql:<stdin>:[0-9]+: \w+:  "
_ANALYZE = (
    (_CODE + "(55P03|40P01)$", _LOCKED_BY_HAND),
    (_CODE + "53100$", _DISK),
    (_CODE + "53200$", _MEMORY),
    (_CODE + "57P0[123]$", _CONNECTION),
    (r"psql:(<stdin>:[0-9]+:| error:) (server closed the |connection to server )", _CONNECTION),
)
_CAUSES = {
    step: tuple((re.compile(pattern), cause) for pattern, cause in (*table, (DOCKER_ERROR, DOCKER)))
    for step, table in {
        "restore": _RESTORE,
        "analyze": _ANALYZE,
        "listing": _RESTORE,
        "release": _RELEASE,
        "role-check": _ROLE_CHECK,
        "migrate": _MIGRATE,
        "role": _ROLE,
    }.items()
}
_TRACEBACK = "Traceback (most recent call last):"
_PROGRESS = "INFO  [alembic.runtime.migration] "


def docker_failure(step: str) -> Explained:
    """Docker failed before the step's own program ran."""
    errors = StepErrors(step)
    errors.cause = DOCKER
    return errors.explained(0)


class StepErrors(ErrorLines):
    """Name the cause in the error output of ``step``; the lines are not kept.

    A chained Python error prints one traceback for each link and the final one last, so a new
    traceback withdraws the name found before it. After it the first known line counts: a
    message can carry stored text, which only follows its own beginning.
    """

    def __init__(self, step: str) -> None:
        super().__init__()
        self.step = step
        self.cause: Cause | None = None

    def known(self, line: str) -> bool:
        if line == _TRACEBACK:
            self.cause = None
            return False
        if line.startswith(_PROGRESS):
            return True
        for pattern, cause in _CAUSES[self.step]:
            if pattern.match(line):
                self.cause = self.cause or cause
                return True
        return False

    def explained(self, code: int) -> Explained:
        cause = self.cause or UNKNOWN
        english, turkish = STEP_NAMES[self.step]
        if cause is not DOCKER:  # Its exit code is the client's, not the program's.
            english, turkish = f"{english}, exit {code}", f"{turkish}, çıkış {code}"
        return Explained(
            f"{english}: {cause.english} / {turkish}: {cause.turkish}",
            cause.nature,
            *([cause.advice] if cause.advice else []),
            *self.hidden(),
        )


# Why `--compare-live` gave no result. The states are the words COMPARE_SQL prints.
COMPARE_LOCK = 3  # seconds
_IDENTITY = ("server identity could not be verified: ", "sunucu kimliği doğrulanamadı: ")
_ACCESS = ("access is not read-only: ", "erişim salt okunur değil: ")
SAME_SERVER = Cause(
    _IDENTITY[0] + "it is the restored copy itself",
    _IDENTITY[1] + "bu, geri yüklenen kopyanın kendisi",
)
COMPARE_STATES = {
    b"same-server": SAME_SERVER,
    b"privileged": Cause(
        _ACCESS[0] + "the login holds a server-wide right such as superuser or CREATEROLE",
        _ACCESS[1] + "kullanıcının superuser ya da CREATEROLE gibi sunucu çapında bir yetkisi var",
    ),
    b"writable": Cause(
        _ACCESS[0] + "the login may change a table",
        _ACCESS[1] + "kullanıcı bir tabloyu değiştirebiliyor",
    ),
}
COMPARE_FILE = Cause(
    "the connection file could not be used; it must be a private regular file with the five "
    "documented fields and a login of its own",
    "bağlantı dosyası kullanılamadı; belgelenen beş alanı ve ayrı bir kullanıcıyı taşıyan, özel "
    "izinli düz bir dosya olmalı",
)
NO_PSQL = Cause(
    "psql could not be started on this machine",
    "bu makinede psql çalıştırılamadı",
)
CERTIFICATE = Cause(
    _IDENTITY[0]
    + "its certificate was not accepted, or the CA certificate is missing or unreadable",
    _IDENTITY[1] + "sertifikası kabul edilmedi ya da CA sertifikası eksik ya da okunamıyor",
)
_NO_IDENTITY = Cause(
    _IDENTITY[0] + "the login may not run pg_control_system()",
    _IDENTITY[1] + "kullanıcının pg_control_system() yetkisi yok",
)
_UNREADABLE = Cause(
    "the login may not read every row of every table",
    "kullanıcı bütün tabloların bütün satırlarını okuyamıyor",
)
_COMPARE_CONNECTION = Cause(
    "the connection to the server could not be made, was refused or was lost",
    "sunucuya bağlanılamadı, bağlantı reddedildi ya da koptu",
)
_COMPARE_LOCKED = Cause(
    f"a table stayed locked for {COMPARE_LOCK} s",
    f"bir tablo {COMPARE_LOCK} saniye boyunca kilitli kaldı",
)
COMPARE_ANSWER = Cause(
    "the server's answer could not be read",
    "sunucunun cevabı okunamadı",
)
COMPARE_INTERRUPTED = Cause(
    "it was interrupted; the result of the drill stands",
    "yarıda kesildi; tatbikatın sonucu geçerli",
)
CANCELLED = Cause("the server cancelled a query", "sunucu bir sorguyu iptal etti")
# With VERBOSITY=sqlstate an error line ends with its code and holds no message text.
_SQLSTATE = re.compile(rb"^psql:.{0,200}:  ([0-9A-Z]{5})\r?$", re.MULTILINE)
# libpq's own words; the recovery runs its children under LC_ALL=C.
_REFUSED_CERTIFICATE = re.compile(
    rb"certificate verify failed|root certificate file .{1,4096} does not exist"
    rb"|could not read root certificate file "
    rb"|does not match host name|server does not support SSL"
)


# The server names a setting it does not know in its own language, but spells it as it was sent.
CONNECTION_CHECK = "client_connection_check_interval"
_OLD_SERVER = Cause(
    f"the server does not know {CONNECTION_CHECK}, which ends a count nobody waits for any more; "
    "PostgreSQL 14 or newer is needed",
    f"sunucu {CONNECTION_CHECK} ayarını tanımıyor; bu ayar artık beklenmeyen sayımı bitirir; "
    "PostgreSQL 14 ya da daha yenisi gerekli",
)


def comparison_timeout(seconds: int) -> Cause:
    return Cause(
        f"the live row counts did not finish in {seconds} s; {FACTOR_OPTION} raises this limit",
        f"canlı satırların sayımı {seconds} saniyede bitmedi; bu sınırı {FACTOR_OPTION} yükseltir",
    )


def comparison_failure(code: int, identified: bool, errors: bytes) -> Cause:
    """Why psql refused; ``identified`` when it had read the server's identity before that."""
    found = _SQLSTATE.findall(errors)
    if b"57014" in found:
        return CANCELLED
    if b"55P03" in found:
        return _COMPARE_LOCKED
    if b"42501" in found:
        return _UNREADABLE if identified else _NO_IDENTITY
    if code == 2:  # psql's own code for a connection that failed or broke
        if CONNECTION_CHECK.encode() in errors:
            return _OLD_SERVER
        return CERTIFICATE if _REFUSED_CERTIFICATE.search(errors) else _COMPARE_CONNECTION
    return UNKNOWN
