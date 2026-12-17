"""Keep stage-I claims and operator examples aligned between languages."""

from pathlib import Path

from app.cli.package_commands import WARNING

ROOT = Path(__file__).resolve().parents[1]


def test_warning_and_stage_claims():
    page = (ROOT / "docs/reference/export.md").read_text()
    english, turkish = page.split("## Türkçe ·", 1)
    for section in (english, turkish):
        assert WARNING in section
        assert "scripts/export_package.sh /private/export/history.zip\n" in section
        assert (
            "scripts/export_package.sh /private/export/history.zip.age "
            "--age-recipient AGE_PUBLIC_RECIPIENT" in section
        )
        assert (
            "python3 scripts/verify_package.py /private/export/history.zip --manifest-sha256 HEX"
            in section
        )
        assert (
            "healthos verify-package /private/export/history.zip --manifest-sha256 HEX" in section
        )
        assert (
            "age --decrypt" in section and "data-safety.md#database-backup-and-restore" in section
        )
    assert (
        "Stage II import into an empty installation" in english and "values are pending" in english
    )
    assert "Boş kuruluma Aşama II" in turkish and "eşitliği beklemede" in turkish
    assert "8 December 2026" in english and "8 Aralık 2026" in turkish
    assert "(docs/reference/export.md)" in (ROOT / "README.md").read_text()


def test_host_verification_exit_codes_and_interrupted_export_cleanup():
    page = (ROOT / "docs/reference/export.md").read_text()
    english, turkish = (" ".join(section.split()) for section in page.split("## Türkçe ·", 1))
    for section, statements in (
        (
            english,
            (
                "For a Compose deployment, run the standalone verifier on the host.",
                "where `healthos` runs on the host with access to the file",
                "The `healthos` commands use exit 2 for invalid arguments, while the standalone "
                "verifier returns exit 1 for a malformed `--manifest-sha256`.",
                "If the script is killed with `kill -9`, the export keeps writing in the "
                "background and a `.healthos-export.partial.*` file in the destination directory "
                "can become the complete unencrypted archive. Wait until `docker compose top app` "
                "no longer lists `healthos export-package`, then delete that file.",
                "On cancellation, the script attempts to stop the export inside the app container.",
                "It refuses a terminal only when it can see one, and through "
                "`docker compose exec -T` it cannot.",
                "the package was 6.7 to 9.4 times smaller than the estimate",
                "The export holds one database transaction throughout its reads.",
                "On macOS, `/usr/bin/python3` is too old",
            ),
        ),
        (
            turkish,
            (
                "Compose kurulumunda bağımsız doğrulayıcıyı ana makinede çalıştırın.",
                "`healthos` komutu ana makinede çalışıyor ve dosyaya erişebiliyorsa",
                "Geçersiz komut seçeneklerinde `healthos` komutları 2, bağımsız doğrulayıcı ise "
                "geçersiz bir `--manifest-sha256` değeri için 1 döndürür.",
                "Betik `kill -9` ile sonlandırılırsa dışa aktarım arka planda yazmaya devam eder "
                "ve hedef dizindeki `.healthos-export.partial.*` dosyası şifrelenmemiş arşivin "
                "tamamı olabilir. `docker compose top app` çıktısında `healthos export-package` "
                "kalmayınca bu dosyayı silin.",
                "Betik iptal edildiğinde uygulama kapsayıcısındaki dışa aktarımı "
                "durdurmaya çalışır.",
                "Terminali yalnızca görebildiğinde reddeder; "
                "`docker compose exec -T` üzerinden göremez.",
                "paket tahminden 6,7 ile 9,4 kat küçüktü",
                "Dışa aktarım, veritabanını okuduğu süre boyunca tek bir işlemi açık tutar.",
                "macOS'taki `/usr/bin/python3` bu iş için eskidir",
            ),
        ),
    ):
        for statement in statements:
            assert statement in section


def test_restore_omissions_are_recorded_by_the_import_not_the_manifest():
    page = (ROOT / "docs/reference/export.md").read_text()
    english, turkish = (" ".join(section.split()) for section in page.split("## Türkçe ·", 1))
    assert "Scope and omissions follow the manifest." not in english
    assert "Kapsam ve eksiltmeler bildirim dosyasında yer alır." not in turkish
    for section, statements in (
        (
            english,
            (
                "The manifest gives export scope.",
                "masked Garmin token-exchange traces and plugin webhook delivery traces, which "
                "the import will skip and list by table, count and reason as “not restored” in "
                "its receipt and report.",
                "After a plugin is re-enabled, a delivery that the sender repeats can be "
                "processed again.",
            ),
        ),
        (
            turkish,
            (
                "Bildirim dosyası dışa aktarma kapsamını gösterir.",
                "atlanan satırları her tablo için sayısı ve gerekçesiyle hem makbuzda hem "
                "raporda “geri yüklenmedi” olarak gösterecek.",
                "Eklenti yeniden etkinleştirildikten sonra gönderenin tekrarladığı bir teslimat "
                "yeniden işlenebilir.",
            ),
        ),
    ):
        for statement in statements:
            assert statement in section
    changelog = (ROOT / "CHANGELOG.md").read_text()
    unreleased = changelog.split("## [0.3.1] - ", 1)[1].split("\n## [", 1)[0]
    english, turkish = (" ".join(part.split()) for part in unreleased.split("### Türkçe ·", 1))
    assert "will not be restored" in english and "plugin webhook delivery traces" in english
    assert "“geri yüklenmedi”" in turkish and "webhook teslimat izleri" in turkish


def test_import_journal_distinguishes_a_crash_from_a_handled_interrupt():
    page = (ROOT / "docs/reference/export.md").read_text()
    english, turkish = (" ".join(section.split()) for section in page.split("## Türkçe ·", 1))
    assert "An interruption after the target was reserved leaves a record" not in english
    assert "Hedef ayrıldıktan sonraki bir kesinti bir kayıt bırakır" not in turkish
    for section, statements in (
        (
            english,
            (
                "A crash after the target was reserved (the process is killed, including by "
                "SIGTERM, the host stops, or the reservation's database session is lost) leaves "
                "a durable record, and every retry is refused until it is resolved",
                "An interrupt the command handles, such as Ctrl-C, retires its own record "
                "during orderly cleanup, and a retry is accepted.",
            ),
        ),
        (
            turkish,
            (
                "Hedef ayrıldıktan sonraki bir çökme (süreç SIGTERM dahil öldürülür, sunucu "
                "durur ya da ayırmanın veritabanı oturumu kaybedilir) kalıcı bir kayıt bırakır "
                "ve yeniden deneme",
                "Komutun ele aldığı bir kesinti, örneğin Ctrl-C, düzenli temizlik sırasında "
                "kendi kaydını kaldırır ve yeniden deneme kabul edilir.",
            ),
        ),
    ):
        for statement in statements:
            assert statement in section


def test_import_target_threat_model_is_stated():
    page = (ROOT / "docs/reference/export.md").read_text()
    english, turkish = (" ".join(section.split()) for section in page.split("## Türkçe ·", 1))
    assert (
        "The target PostgreSQL server and its superuser are trusted. The target preflight "
        "protects against accidents (a used or modified installation, competing importers, "
        "crashes); it is not a defence against an attacker who is already superuser on the "
        "target server."
    ) in english
    assert (
        "Hedef PostgreSQL sunucusuna ve onun süper kullanıcısına güvenilir. Hedef ön denetimi "
        "kazalara karşı korur (kullanılmış ya da değiştirilmiş bir kurulum, aynı hedefi ayırmaya "
        "çalışan içe aktarıcılar, çökmeler); hedef sunucuda zaten süper kullanıcı olan bir "
        "saldırgana karşı bir savunma değildir."
    ) in turkish


def test_import_schema_references_must_be_recaptured_after_upgrade():
    page = (ROOT / "docs/reference/export.md").read_text()
    english, turkish = (" ".join(section.split()) for section in page.split("## Türkçe ·", 1))
    assert (
        "When upgrading from an earlier revision of this tool, recapture both the blank and the "
        "supported-head schema references independently with this revision on the designated "
        "installation. The schema digests must match exactly."
    ) in english
    assert (
        "Aracın önceki bir sürümünden geçerken, belirlenen kurulumda bu sürümü kullanarak hem boş "
        "şema örneğini hem desteklenen son şema sürümünün örneğini bağımsız olarak yeniden alın. "
        "Şema özetleri bire bir eşleşmelidir."
    ) in turkish
    changelog = (ROOT / "CHANGELOG.md").read_text()
    unreleased = changelog.split("## [0.3.1] - ", 1)[1].split("\n## [", 1)[0]
    english, turkish = (" ".join(part.split()) for part in unreleased.split("### Türkçe ·", 1))
    assert (
        "Upgrade note: recapture the blank and supported-head Stage II schema references "
        "independently with this revision on the designated installation; references captured "
        "with an earlier revision cannot be reused, and digests must still match exactly."
    ) in english
    assert (
        "Yükseltme notu: Aşama II'nin boş ve desteklenen son şema örneklerini belirlenen kurulumda "
        "bu sürümle bağımsız olarak yeniden al; önceki bir sürümle alınan örnekler yeniden "
        "kullanılamaz ve özetler yine bire bir eşleşmelidir."
    ) in turkish


def test_import_inspection_limits_are_stated():
    page = (ROOT / "docs/reference/export.md").read_text()
    english, turkish = (" ".join(section.split()) for section in page.split("## Türkçe ·", 1))
    for section, statements in (
        (
            english,
            (
                "A target is refused if it is busy, shows evidence of prior use, or has its own "
                "database or per-role settings or a login event trigger.",
                "Planner statistics reveal a target that was used and emptied only while samples "
                "of its earlier rows remain; they cannot prove that a target was never used.",
                "A full table rewrite of a clean target, such as `VACUUM FULL`, can cause refusal "
                "if it changes the catalogue state that inspection compares.",
                "In the `public.weight` test, `VACUUM FULL` cleared missing-value metadata on two "
                "columns and the target was refused.",
                "Recreate a rewritten target from clean migrations.",
                "Inspection stops with a fixed refusal after 200,000 catalogue rows or 64 MiB of "
                "raw values it has accepted; this bounds what it accepts, not the memory of the "
                "process.",
            ),
        ),
        (
            turkish,
            (
                "Kullanımda olan ya da önceki kullanıma ait iz taşıyan hedef reddedilir.",
                "Planlayıcı istatistikleri, kullanılıp boşaltılmış bir hedefi yalnız önceki "
                "satırlardan alınmış örnekler durdukça gösterir; hedefin hiç kullanılmadığını "
                "kanıtlayamaz.",
                "Temiz bir hedefte bir tablonun `VACUUM FULL` gibi bir işlemle tamamen yeniden "
                "yazılması, denetimin karşılaştırdığı katalog durumunu değiştirirse hedef "
                "reddedilebilir.",
                "`public.weight` testinde `VACUUM FULL` iki sütunun eksik değer üstverisini "
                "kaldırdı ve hedef reddedildi.",
                "Tablosu yeniden yazılmış bir hedefi temiz göçlerden yeniden oluşturun.",
                "Denetim, kabul ettiği 200.000 katalog satırından ya da 64 MiB ham değerden sonra "
                "sabit bir retle durur; bu sınır sürecin belleğini değil, kabul edilen miktarı "
                "sınırlar.",
            ),
        ),
    ):
        for statement in statements:
            assert statement in section


def _flat(text):
    return " ".join(text.split())


def test_internal_load_states_cleanup_recovery_and_json_form_in_both_languages():
    page = (ROOT / "docs/reference/export.md").read_text()
    english, turkish = (_flat(part) for part in page.split("## Türkçe ·", 1))
    # The old promise of cleanup after every handled failure is gone in both languages.
    assert "are removed after every handled failure" not in english
    assert "ele alınan her hatadan sonra kaldırılır" not in turkish
    for sentence in (
        "removed after a handled failure while the reservation still holds its lock",
        "If the lock is lost, or the process dies, they stay recorded",
        "A name collision keeps the other object and removes only this run's own role.",
        "a crash between creating the database or role and recording its identity",
        "Recovery is one internal step for both journal phases",
        "it also removes the dead run's private scratch directory",
        "refuses when it is missing or has been replaced",
        "Journal records written before records carried the scratch root",
        "records that carry the root (`scratch`) without its identity (`scratch_identity`)",
        "Never add the missing identity from the directory found at the recorded path today",
        "uses the reserved target's locale",
        "a json column holds the compacted text",
        "refused before anything is loaded",
        "JSONB keys of equal length over 4,096 bytes that share their first 4,096 bytes",
        "more than 4,096 plugin owners",
        "with the builtin locale provider or with ICU rules is refused",
    ):
        assert sentence in english, sentence
    for sentence in (
        "ayırma kilidini hâlâ tutarken ele alınan bir hatadan sonra kaldırılır",
        "Kilit kaybedilirse ya da süreç ölürse kayıtlı kalır",
        "Ad çakışmasında öbür nesne korunur ve yalnız bu çalışmanın kendi rolü kaldırılır.",
        "Veritabanını ya da rolü oluşturmakla kimliğini kaydetmek arasındaki bir çökme",
        "Kurtarma, iki günlük aşaması için tek bir iç adımdır",
        "ölen çalışmanın özel çalışma dizinini de kaldırır",
        "kök yoksa ya da değiştirilmişse reddeder",
        "yazılmış günlük kayıtlarını kurtarma reddeder",
        "Çalışma kökünü (`scratch`) kimliği (`scratch_identity`) olmadan taşıyan",
        "Eksik kimliği, kayıtlı yolda bugün bulunan dizinden asla eklemeyin",
        "ayrılmış hedefin yerel ayarlarını kullanan",
        "json sütunu sıkıştırılmış metni tutar",
        "hiçbir şey yüklenmeden reddedilir",
        "4.096 baytı aşan eşit uzunluktaki JSONB anahtarları",
        "4.096'dan fazla eklenti sahibi",
        "builtin olan ya da ICU kuralları tanımlanmış bir hedef de reddedilir",
    ):
        assert sentence in turkish, sentence
