# Gizlilik ve tıbbi kapsam: Türkçe özet

Tam metin İngilizcedir: [PRIVACY.md](PRIVACY.md).

**HealthOS tıbbi cihaz değildir;** teşhis veya tedavi için kullanılmaz. **HRV ve SpO₂ değerleri
cihaz tahminidir;** klinik ölçüm değildir. Uyku evreleri, dinlenik nabız, stres ve beden pili de
cihazın tahminidir. Umay yalnız bilgilendirir; teşhis koymaz, ilaç ya da doz önermez.

**Veri yalnız senin sunucunda kalır:** veritabanını sen işletirsin; barındırılan bir hizmet,
proje hesabı ya da telemetri yoktur. Google ve Garmin'den yalnız okunur, hiçbir şey geri
yazılmaz.

**Paket içe aktarma makbuzları yerelde kalır.** Arşiv ve yeniden hesaplanan sonuçlar eşleşip
denetimler geçtikten sonra geri yükleme bir makbuz ekleyecek. Veritabanı ve sonraki şifresiz
ZIP paketleri yerel makbuz kimliğini, içe aktarma zamanını, bildirim dosyasının SHA-256 özetini,
biçim ve kaynak yazılım/şema sürümlerini, sıfır olanlar dâhil karşılaştırılan tablo satır
sayılarını ve başarı sonucunu taşır. Bu bilgiler paketler arasında bağ kurmaya ve hangi veri
türlerinin bulunduğunu anlamaya olanak verebilir. Makbuzda ölçüm, kaynak satır kimliği,
kullanıcı, cihaz veya hesap kimliği, konum, dosya adı ya da yolu, paket ya da bildirim içeriği,
sır, çalıştırma belirteci, serbest metin, hata veya kayıt başına özet bulunmaz. Makbuz başka
bir yere gönderilmez ve otomatik silinmez. Planlama, dışa aktarma ve çevrimdışı doğrulama
makbuz oluşturmaz. Makbuz varsa göç geri alınamaz.

**Konum verisi depoya girmez:** antrenman izi en hassas kayıttır. Gerçek koordinat, iz,
FIT/GPX/TCX dosyası, antrenman zaman serisi ya da yer adı koda, testlere, belgelere veya commit
mesajlarına girmez; günlüklere koordinat yazılmaz. Testler 0° K 0° D çevresinde, açık denizdeki
küçük bir kutuda uydurma konumlar kullanır. GitHub'a giden anlık görüntü ve `make verify`, metin
dosyalarında bu kutunun dışında bir koordinat bulursa durur.

**Umay açıksa OpenAI'ye giden:** Umay'ın kişilik ve kural talimatları; mesajın (saat dilimin,
yerel tarih ve saatle); aynı bağlantıda yazdıklarından, o anki mesaj da dahil, en fazla 8 KiB
alıntı (konular, açık tercihler, son ve yanıtsız istekler; her isteğin sonucu, örneğin yanıtlandı,
yanıt gelmedi, kesildi ya da başarısız oldu, ve bir alıntının kısaltılıp kısaltılmadığı);
`health_archive` aracının sonuçları (veri türleri ve sayıları, en fazla 366 günün günlük özeti,
en fazla 31 günlük aralıktan sayfa başına 200 özgün Google kaydı, kapsama, cihazların,
bağlam günlüğü beyanları (yazdığın ilaç etiket adları dahil) ve yorum
özetleri). Veritabanının kendisi, tablolar, OAuth anahtarları, Garmin anahtarı, erişim
anahtarları, `.env`, yedekler ve loglar asla gönderilmez. Her turun aktarım fişi neyin
gönderildiğini gösterir. Umay tek bir soru için birkaç sorgu yapabilir.

## Etkin eklenti araçları

Açıklamaları OpenAI'ye iletilen sohbet aracı listesine girer.
İsteğe bağlı Umay köprüsü bağlıyken sen bir soru sorduğunda, okuma araçları her çağrı için
ayrı onay almadan çalışabilir. Sonuçları, çağrı başına en fazla 64 KiB olmak üzere, OpenAI'ye
gider. Sonuçlar seçilmiş sağlık verilerini ve onaylı dış kaynaktan gelen zaman aralıklarını veya
etiketleri olduğu gibi içerebilir. OpenAI'nin saklama süresi kendi koşullarına tabidir. Araç
kaynağı kullanırsa çağrı başına en fazla bir sınırlandırılmış HTTPS GET isteği gider. Onaylı
kaynak, eklentinin sorguya eklediği değerleri (örneğin tarih aralığını) istek sırasında alır.
Araç sonucu daha sonra reddedilse bile bu değerler kaynağa ulaşır. Kaynak anahtarını sunucu
isteğe ekler ve araç bağlamına ya da sonucuna koymaz. Sunucunun sağlık okumalarının o çağrıya
verdiği bir kayıt kimliğini, özeti ya da uyku oturum kimliğini (harf büyüklüğü fark etmeksizin,
daha uzun bir metnin içinde de) içeren sonuç reddedilir: OpenAI'ye onun yerine sabit
`plugin_result_evidence_refused` reddi gider, yerel günlük yalnız aracın adını yazar. Bu ret
yalnız başka bakımdan geçerli ve 64 KiB sınırı içindeki sonuca verilir. Eklentinin dönüştürdüğü
(özetlediği, yeniden kodladığı ya da kırptığı) ya da çağrı dışında edindiği bir değer güvenilir
biçimde fark edilmez: sonuç, bu çağrıda verilen bir değerin 64 onaltılık çekirdeğini herhangi
bir yerde taşıdığında (öneki değiştirilmiş olsa ya da aynı değer yeniden verilmiş olsa da) yine
reddedilir; aksi halde eklentiye güvenilen davranıştır. Eklenti sayfasını açmak tek başına
OpenAI'ye soru göndermez. Bellekteki aktarım fişi aracın adını, çağrının sonucunu, hedefi ve yerel
köprüye verilen yanıtın bayt sayısını gösterir. İşletim günlüğünde yalnız sayısal toplamlar yer alır.

**Umay'ın arşive erişiminde sınır yoktur.** Bu, bakımcının bilinçli tercihidir (3 Aralık 2026);
gözden kaçan bir şey değildir. Umay kapalıyken hiçbir şey göndermez ve HealthOS'un kendi
bağlantılarından (yukarıdaki tablo) sağlık kaydın çıkmaz. Umay açıkken hangi `health_archive`
çağrılarının yapılacağına model karar verir ve sorduğun soruya cevap için okunan her şey
OpenAI'ye gider: günlük değerler, tam içerikleriyle özgün kayıtlar, cihaz adları, içe aktarılan
FIT etkinlik ile nabız kayıtlarının içeriği ve içe aktarılan FIT dosyalarının izleri, **antrenman
rotası (GPS konumları) dahil**. Dışarıda bırakılan bir veri listesi, alan süzgeci ya
da çağrıdan önce onay adımı yoktur. Tek güvence, Umay'ın isteğe bağlı olması ve her turun
fişinde neyin verildiğini görebilmendir. OpenAI'nin veriyi sonradan nasıl işlediği ve ne kadar
sakladığı OpenAI'nin kendi koşullarına tabidir.

Hangi eylem neyi gönderir (en fazla): İşaretsiz `inventory` veri türü adları, sayılar ve ilk/son tarih
(FIT dosyası türü yalnız adı ve sayısıyla, içeriksiz); `daily` günlük değerler, saatlik grafikler
ve gözlemleri, uyku zaman çizelgelerini ve her kaydın veri kaynağını (cihaz ve uygulama adı) içeren
`derived` kartı, 366 gün, seçim özetleriyle `derived` kartı birlikte en fazla 64 KiB; işaretsiz `records` tam içerikli özgün kayıtlar ve
veri kaynağı, 31 gün ve sayfa başına 200 kayıt, kendi bayt sınırı yok (köprü çerçeve sınırı
8 MiB); `coverage` metrik başına gün sayıları ve boşluk dönemleri, 366 gün; `devices` cihaz
adları (eski adlar da), üretici, platform, uygulama paketi, veri türleri ve son görülme
zamanları; `context_journal` [güncel bağlam beyanları](#bağlam-günlüğü-aktarımı), 31 günlük arama
aralığı ve sayfa başına 200 kayıt; yorum eylemleri özetler ve dayanak satırları, en fazla 90 gün (`relationship`: 180)
artı en fazla 90 günlük önceki taban, sayfa başına 64 KiB.

`baseline`, `analyze` ve `relationship` varsayılan özetlerle birlikte önbellekteki pano seçimini
de OpenAI'ye gönderebilir. Yeniden üretilebilen her hücrede tarih, ölçüt, değer, kaynak, sağlayıcı, ölçüm tanımı,
kanıt özeti ve kanıt sayısı bulunur. Bu alan seçim anahtarını ve sağlayıcı kapsamını da taşır.
`basis=selected` ile taban çizgisi ve analiz için geçmiş pencerenin tamamında kaynak seçimi doğrulanır.
Bir günün seçimi doğrulanamadığında veya canlı eklenti ölçümü seçildiğinde dönem sona erer.
Değerlendirilen günün geçmiş penceresinde kazanabilecek bir girdinin reddi, seçilebilecek bir okuyucunun erişilememesi
veya doğrulanamayan kanıt varsa o günün tarihi, ölçütü ve nedeni sayı olmadan gönderilir.
`basis=streams` sağlayıcı serilerini ayrı tutar. Her iki kipte de dayanak kayıtların kimlikleri ve
ilişki çiftinin iki tarafına ait dayanak özetleri gönderilebilir. Canlı eklenti ölçümü seçilirse,
seçilebilecek bir eklenti zaman aşımına uğrarsa veya girdi sınırı seçimi yeniden üretmeyi engellerse
hücre yalnızca tarih, ölçüt ve neden taşır. `basis=selected` yanıtı da bu hücreleri gönderebilir.
Seçim bilgileri 64 KiB yanıt sınırına dahildir ve sayfa dolduğunda atlanabilir.

Varsayılan `sleep` eylemi Google kaynaklarının uyku zaman çizelgelerini gönderir.
`sleep` ile birlikte `basis=selected` istendiğinde Umay, doğrulanan ana ve ek uyku
aralıklarını senin konuşma turun sırasında OpenAI'ye gönderir. Yanıt uyku saatlerini ve
ana uykuyu senin seçip seçmediğini gösterebilir. Yerel uyanma tarihi, saat dilimi, seçim
anahtarı, kaynak, sağlayıcı, ölçüm tanımı, uyanma gününün toplamı ve dayanağı ayrı verilir.
Her aralık kesin UTC başlangıç ve bitiş saatlerini, varsa tahmini uyku süresini, yöntemi,
varsayımları, rolü, seçim anahtarını, oturum kimliğini ve o aralıkla eşleşen zamanlı evreleri
taşıyabilir. Dayanakta en fazla 64 kayıt kimliği, tam kümenin sayısı ve özeti ile listenin
tamlık bilgisi bulunur. Yanıt seçimin güncelliğini de gösterebilir. Seçim geçmişi ve olay
kimlikleri cihazda kalır. Aralıklar çekirdek arşivlerden gelir. Uyku verisi sağlayabilen
eklentilere yalnızca kaynak seçimini doğrulamak için başvurulur ve bu okuma ayrı kapsamda
gösterilir. Eklenti öne geçtiğinde ya da seçim veya dayanak doğrulanamadığında yalnızca
uyanma tarihi ve neden gönderilir. Boş, yalnızca toplamı bulunan ve aralık sınırını aşan günler
kendi durumuyla gösterilir. Boş günlerde `summaries[].sessions_state` alanı `none` değerini,
aralık sınırını aşan günlerde `summaries[].session_limit` alanı `256` değerini taşır.
İstek en fazla 90 günü kapsar. Sayfa başına 1–200 gün ve en fazla 64 KiB,
gün başına en fazla 256 aralık, isteğin tamamında en fazla 50.000 girdi satırı ve 16 MiB kullanılır.

**Sınırlı arşiv sayfaları.** Umay açıksa senin konuşma turun sırasında
`archive_protocol="bounded/1"` yanıtının tamamı yerel köprü üzerinden OpenAI'ye gider.
Yanıtta `action`, `timezone` (varsayılan UTC), tür (`data_type`, büyük-küçük harfe duyarlı
1–128 karakter), sağlayıcı (`provider`), kapsam (`provider_scope`) ve devam alanları
(`next_offset`, `next_cursor`) bulunur. Süzgeç seçilmezse değeri null olur. Varsayılan kapsam
Google ve aktarılan kayıtlarını, Garmin Connect'i, FIT içe aktarımlarını, doğrudan Apple dışa
aktarım ve HAE kayıtlarını, elle girilen kayıtları, örnek ölçümleri ve saklanan eklenti
kayıtlarını içerir. Alım ayarları ve pano seçimi bu okumayı kısıtlamaz. Sağlayıcıyla tek kanal
seçilir. Beş ortak ölçütün eş adları doğrudan ve örnek girdi türlerini de arar. Elle girilen ve
eklenti türleri özgün adla eşleşir. `type_match="native"` yalnız özgün adı arar ve istenirse
yanıta eklenir. Açık Google ve FIT süzgeçleri özgün adla eşleşir.

Envanter yerel bugünü (`today`), sağlayıcı ve özgün türe göre sayıları, UTC kaynak başlangıçlarının
ilk ve son değerlerini, tarihsiz kayıt sayısını, geniş kapsamda ölçüt eş adlarını ve doğrudan
kayıtların varsa ilk ve son kaynak takvim günlerini gönderir. Kayıt sayfasında `date_basis`,
bugüne kadar iki ucu dahil 1–31 takvim günü ya da tarihsiz okumada null sınırlar bulunur.
Her kayıt sağlayıcı, tür, mikrosaniye hassasiyetli UTC başlangıç/bitiş veya null, kayıtlı kaynak
saat dilimi veya null, dayanak kimliği, gösterim ve gövde taşır. Doğrudan kayıtlar ayrıca
`source_day` ve `projection_quarantined` taşır. Apple için arşiv kanalı ve kayıt çeşidi de
gönderilir. Karantinadaki bir türetilmiş kaydın birden çok olası sahibi varsa hepsi saklı
kalır. Tek bir doğrudan arşiv sahibi varsa ham kayıt karantina bilgisiyle listelenir.

İstekle eşleşen karantina hücresi çoksa HealthOS sahipliği veritabanı sorgusunda denetler. Okuma
daha uzun sürebilir. Okunabilecek kayıtlar aynı kalır. Tek bir doğrudan kayda bağlanabilen
izdüşümün karantina işareti gösterilebilir. Sahiplik belirsizse olası sahiplerin kayıtları
verilmez. Yalnızca karantinadaki hücre sayısı yüzünden okuma reddedilmez.

Özgün JSON ölçümleri, birimleri, null değerleri, cihaz ve uygulama kimliklerini, kaynak
bilgilerini ve varsa konumu içerebilir. Yapılandırma, bağlantı, hesap ve paket tablolarından
veri eklenmez. Apple dışa aktarım dosyalarının adları ve yolları yerelde kalır. Temizlenen
gövde `filtered_json` olarak gösterilir. Gövdede, büyük kayıt bilgisinde ve parçalarda
`payload_policy="apple_file_references_omitted"` yer alır. Aktarım özeti gönderilen izinli
baytları doğrular. Dayanak kimliği saklanan ham sürüme aittir. Bir Apple dışa aktarım kaydında
512'den fazla dosya başvurusu varsa, bir başvuru 640 UTF-8 baytından uzunsa ya da türü veya
çeşidi bir başvuruyu açığa vuruyorsa, o kaydı içeren sayfanın ve envanterin tamamı
`archive_record_unavailable` ile reddedilir; o sayfadan hiçbir şey gönderilmez. Kaydın iç dışa
aktarım anahtarı içeriğinden türetilebilir ve yerelde kalır. Ret yanıtı yalnız
`archive_protocol`, `error` ve sabit `code` alanlarını gönderir.
[Alanlar ve örnekler](UMAY_TRANSFER.md#bounded-archive-pages)

**Korumalı dayanak.** Filtrelenmiş Garmin ve Apple kayıtlarında ve her eklenti kaydında dayanak
kimliği kaydın sayı ya da UUID kimliğini korur, son parçası ise saklanan özet yerine anahtarlı bir
etikettir (HMAC-SHA-256). Anahtar arayüz erişim anahtarından ve bu veritabanından türetilir.
OpenAI bu etiketle aynı saklı sürümün sayfalarını ve parçalarını eşleştirebilir. Anahtar olmadan
çıkarılan bir dosya adını, hesap kimliğini ya da özel eklenti etiketini tahmin edip bu etikete
karşı sınayamaz. Eklentinin özel tür ve kanal adları da aynı nedenle anahtarlı kodlarla gönderilir.
Etiketi aynı erişim anahtarıyla arşivdeki sürümden yerelde yeniden üretebilirsin. Erişim anahtarı
değişince yeni bir anahtar dönemi başlar: etiketler ve kodlar değişir, eski etiket yalnız eski
anahtarla doğrulanabilir. Tam gönderilen kayıt saklanan gövde SHA-256 özetini taşır; bu özet
yalnız gönderilen gövdeyi kapsar. `daily` ve yorum dayanakları da aynı anahtarı kullanır: Garmin
ve Apple katkı kimliği saklı sürümün korumalı tanığıdır, her dayanak özeti, birden çok katkılı
akışın `record` alanı ve uyku oturum kimliği aynı uzunlukta anahtarlı bir etikettir. Bu
yanıtlardaki her üye, `record`, oturum `overlaps` girdisi, dayanak özeti, oturum kimliği ve uyku
seçim anahtarı HealthOS'un ürettiği biçimlerle denetlenir ve başka biçimdeki bir değer gönderilmez.
HealthOS her uyku seçim anahtarının biçimini denetler. Umay’a `sleep.` önekinden sonra kuruluma
özgü anahtarla hesaplanan HMAC’in ilk 32 onaltılık basamağını küçük harflerle gönderir. Aynı
anahtar kullanıldıkça aynı seçim farklı sohbetlerde eşleştirilebilir. Etiket tek başına tahmin
edilen başlangıç ve bitiş saatlerini doğrulamaz. Ayrıntılı yanıtlar bu saatleri gösterir. Anahtar
yoksa okuma reddedilir.
Bu yanıtlardaki öteki özetler denetlenmez, anahtarlanmaz ve düz kalır: öncelik politikasının
16 onaltılık `selection_key` özeti, `kaynak-` ve
`cihaz-` kaynak parmak izleri (ikincisi bağlı cihaz kararı ve kayıt yöntemi üzerinden) ve bir
`definition` alanının sonuna eklenebilen yöntem özeti; her biri özetlediği şeyin tahmin edilen bir
değerini doğrulayabilir. Başka biçimdeki bir değer için okumanın tamamı sabit
bir `form_category` ve "Okuma yapıldı ama sonucu gönderilmedi: bu aralıkta, bu sürümün güvenle
gönderemeyeceği biçimde bir arşiv kaydı var (türü form_category alanında)." metniyle
`evidence_form_unsupported` yanıtını verir; yerel günlüğe yalnız alan, biçimin türü ve eylem
yazılır, değer ve uzunluğu yazılmaz. Yükseltmeden önce `healthos umay-readiness`, tarama süresince tutulan tek
bir salt okunur anlık görüntüde, biçimini seçimin gönderemediği etkin Google kayıt kimliklerini
(seçimin kendi sınıflandırıcısı ve sınırıyla, hangi okumaların onları içerdiğini tahmin etmeden;
türünün bir okuyucusu sayıyorsa satır etkindir) ve kimliği bu sınırın dışında kalan her Garmin ya
da Apple ham satırını, hiçbir okuyucunun kullanmadığını bile, sayar. Çıkış 0 hiçbir seçim okumasının bir kimliğin biçimi yüzünden reddedilemeyeceğini
kanıtlar; "gönderilemez" diye işaretli bir kimliği içerecek bir okuma reddedilir. Okunamayan bir
kimlik bilinmiyordur, bilinen bir ret değildir; başka retler (eksik anahtar, bütçe) bu komutun
denetlediği şey değildir. Google'ın `synthetic:v2s:`
kayıt kimliği kaydı ilk saklayan veri kaynağını özetler; cihaz yeniden adlandırılınca tahmin
edilen eski cihaz adı bu kimlikle sınanabilir (bu değişikliklerden önce de böyleydi). Katkı kimliğindeki tam sayı kayıt
numarası açık gider. Aynı küme bir anahtar döneminde aynı etiketi verir;
OpenAI aynıyı farklıdan ayırabilir ama tahmin ettiği hesap kimliğini ya da dosya adını bir
etikete karşı sınayamaz. Bu, HealthOS'un kendi kurduğu alanlar için geçerlidir. Etkin bir okuma
eklentisi düz değerleri yine alır (arayüzü değişmedi); HealthOS, araç sonucu o çağrıya verilmiş
bir kayıt kimliğini, özeti ya da uyku oturum kimliğini, harf büyüklüğü fark etmeksizin ya da
daha uzun bir metnin içinde içeriyorsa sonucu reddeder. Ama okuduğunu dönüştüren (özetleyen,
yeniden kodlayan ya da kırpan) ya da çağrı dışında edindiği bir değeri döndüren eklentiye
güvenilir; böyle bir değer güvenilir biçimde fark edilmez ve böyle bir sonuç alıcıya yine bir
tahmini sınatabilir. Google,
izdüşüm, örnek veri ve elle girilen kayıtların kimlikleri olduğu gibi kalır: içerikleri zaten
gönderilir ya da Umay'ın okuyabileceği normalleştirilmiş değerlerdir (tahmin edilen bir değer ya
da zaman böyle bir özete karşı sınanabilir, ama Umay değeri zaten okuyabilir). Bu değişiklikten
önce ya da başka bir erişim anahtarıyla verilmiş yorum sayfası imleci bir kez `stale_cursor`
döndürür. Pano, CSV dışa aktarımı ve yerel önbellek düz değerleri korur.
[Seçim dayanakları](UMAY_TRANSFER.md#selection-evidence)
Seçili değeri bir eklenti okuyucusu veriyorsa ve
kaynak ya da sağlayıcı adını HealthOS tanımıyorsa, seçim bu adı `OTHER.` ve adın anahtarsız
SHA-256 özetinin ilk 16 onaltılık karakteriyle gösterir. Özetlenen yalnız ad değil, alanı, sürümü ve
adı tutan kanonik JSON dizisidir (sıralı anahtarlar, boşluksuz, UTF-8): `["source",1,"<ad>"]` ya da
`["provider",1,"<ad>"]`. Kaynak kodu hiçbir şeyi gizlemez: aynı yanıt kaynak adını açıkça da
gönderir (`days[].sources.<metrik>.source`, tanınmayan Google platformu için
`source_metadata.platform`), yani böyle bir kaynak adı OpenAI'ye olduğu gibi gider. Eklentinin
kendi sağlayıcı adı da açıkça gidebilir: aynı hücre için bir Apple değeri yarıştığında
`days[].sources.<metrik>.provider` alanında ve eklenti okuyucusunun `devices` girdisinde. Açıkça
gönderilmediği yerde tahmin edilen bir sağlayıcı adı sağlayıcı koduyla sınanabilir (açık bir sahip
kararı). Sınırlı sayfalar içe aktarılan
FIT dosyasını yalnız anahtarlı `file_id` ile gönderir. Dosyadan çıkarılan FIT kaydı kaynak paket adını
`fit.` ya da `garmin.fit.` ve ardından cihaz kimliğinin anahtarsız özetiyle saklar: FIT üreticisinin,
ürününün ve seri numarasının (yoksa `null`) bulunduğu nesnenin kanonik JSON'unun SHA-256 özeti. Seri
numarası yoksa nesne dosyanın FIT oluşturma zamanını, o da yoksa FIT dosyasının SHA-256 özetini de
tutar. Bu ad saklandığı gibi hiç gönderilmez: sınırlı sayfalar, işaretsiz `records` ve `devices` onu
yalnız anahtarlı `device-` koduyla gönderir; anahtar malzemesi yoksa `records` adı bırakır
(`records` `packageName` üyesini göndermez), `devices` ise `archive_record_unavailable` ile reddedilir. FIT
cihazının `devices` içindeki `id` ve `fingerprints` alanları bu adı tutan bir tanımın özetidir; bu
yüzden Umay'a onlar da anahtarlı gider: adın değil, `fingerprint:` ile kaynak parmak izinin tamamının
anahtarlı kodundan; `fingerprints` içindeki her değer bu kodun ilk 12 onaltılık karakteridir, `id` de
öyle, iki cihazın ilk 12 karakteri aynıysa daha uzun. Bir anahtar döneminde aynı kalır (arayüz erişim anahtarı değişince yeni dönem başlar ve her kod değişir); `id` cihazın en küçük anahtarlı parmak izidir, bu yüzden cihaza bir biçim katılınca ya da ayrılınca değişebilir, uzunluğu da ön ek çakışmalarına bağlıdır. Panonun kendi cihaz kimlikleri değişmez. Google ya da Health Connect cihazının `id` ve `fingerprints` alanları saklı `dataSource` nesnesinin tamamının, yanıtta görünmeyen üyeleri de dahil, özetidir; bu yüzden Umay'a onlar da aynı biçimde anahtarlı gider. Anahtarlama bir Google ya da Health Connect kaynak parmak izini yalnız `devices` ve `coverage` okumalarında gizler (`coverage` içinde `metrics[].source_regimes[].source`, `kaynak-` ve aynı anahtarlı kodun 8 karakteridir; anahtar malzemesi yoksa `coverage` `archive_record_unavailable` ile reddedilir). Umay'dan bütünüyle gizli değildir: işaretsiz `records` yanıtı Google ya da Health Connect kaydının gövdesini bütün gönderir, aynı parmak izi bundan hesaplanabilir (`dataSource` nesnesinin SHA-256 özeti); tam `daily` yanıtı da düz kaynak özetini (`kaynak-` ve parmak izinin tamamı) `streams[].source` alanında, `source_metadata` yanında gönderir. Apple, Garmin ve eklenti cihaz kimlikleri gönderilmeyen bir şeyi özetlemez. Umay'ın `devices` listesini panonun kendi kodu, girdileri önce dönüştürerek kurar: her kaynak parmak izi ve FIT cihaz adı anahtarlı biçimine çevrilir, yanıtta görünmeyen diğer `dataSource` üyeleri atılır; cihazlar ancak bundan sonra gruplanır, adlandırılır, kimlik alır (en küçük anahtarlı parmak izi), eklenti raporlarıyla birleştirilir ve sıralanır. Böylece hiçbir seçim gizli bir değere dayanmaz. Her değer yalnız boş olmayan bir metinse alınır; bu normalleştirme panoyla ortaktır (yok, null, boş ya da metin olmayan değerler aynı görünür). Yerel bir FIT kaynağının paket adı ve içinde (büyük-küçük harf fark etmeksizin, herhangi bir yerinde) FIT cihaz adı geçen her yerel değer, kaynak hakkında başka ne bilinirse bilinsin, bütünüyle anahtarlı koda çevrilir. Hiçbir veri türünde görülmemiş bir biçime giden ya da ondan gelen bağ ve bir biçimden kendisine giden bağ yok sayılır; böyle bir bağa dayanan öncül geçersiz olur. Diğer her bağ, sahip kararı, çürütme ve öncül anahtarlı biçimlere saklandığı gibi taşınır. Parmak izleri bütün hâliyle anahtarlanır; kimlik 12 karakter gösterilir, iki cihazın ilk 12 karakteri aynıysa daha fazlası: ilk 12 karakteri ortak olan cihazların hepsi aynı uzunlukta, hepsini ayıran en kısa uzunlukta gösterilir. Okumanın tamamı tek bir veritabanı anlık görüntüsünde yapılır. Kurulumun dayanak anahtarı yoksa (üretimde arayüz erişim anahtarı yoksa ya da anahtar türetilemezse) Umay cihaz listesi almaz: `devices` eylemi hiçbir veri okunmadan `archive_record_unavailable` ile reddedilir; yanıt, aktarım fişi ve günlük hiçbir cihaz adı, sayısı ya da kimliği taşımaz. Panonun kendi cihaz listesi etkilenmez. Anahtarlı bağlar sahibin ayrı dediği iki biçimi tek cihazda birleştirecekse ya da veri türleri arasında canlı bağlardan bir döngü kuracaksa `devices` böyle bir cihazı adlandırmaz, sabit `device_chains_inconsistent` koduyla reddedilir; pano kendi listesini göstermeye devam eder. Veritabanı ve tanılama çıktıları, veritabanının kendi sakladığı
veriler için
kurulumun güven sınırı içindedir; bir kaydı kabul etmek için bağlanan saklı gövde özeti böyle bir
veridir. Dayanak anahtarı malzemesi veritabanına gönderilmez.

**Yerel doğrulama ve sınırları.** Teslim edilen bir dayanağı yerelde denetlemek iki sonucu ayrı
bildirir: etiketin saklı sürümü doğrulayıp doğrulamadığı ve saklı gövdenin o sürümün özetini hâlâ
üretip üretmediği. Doğrulama yalnız ikisi birlikteyken geçer. Gövde denetimi saklı JSON metnini
okur: kesirli ya da üslü bir sayının ondalık değeri, yazanın yazdığı çift duyarlıklı değerinkiyle
tam aynı olmalı, tamsayılar tam olarak karşılaştırılır ve hiçbir nesne bir üyeyi tekrarlamamalıdır.
Okuma ise eski eklenti tablolarından devralınan (retained) bir gövdeyi çözülmüş değeriyle kanıtlar
(kesirli ya da üslü sayılar çift duyarlıklı değere çevrilir, tamsayılar tam olarak kalır,
tekrarlanan üyenin sonuncusu geçerlidir). İkisi de aynı değeri teslim eder ya da onaylar;
düzenlenmiş bir sayı hiçbir zaman başka bir sayı olarak sunulmaz. Ama normal okunan devralınan bir
gövde, saklı yazımı yazanınki değilse (aynı çift duyarlıklı değere yuvarlanan farklı bir ondalık
değer ya da tekrarlanan bir üye) doğrulamada gövde uyuşmazlığı bildirir. Metin çözücünün hiç
okuyamadığı bir gövde (çok derin iç içelik, 4.300 basamaktan uzun bir tamsayı) doğru etiketle
birlikte gövde uyuşmazlığı bildirir. Dönen bir eklenti kaydını kabul etmek o kaydın kendi saklı
sürümlerini sıralar; bu tek sorgunun veritabanı işi, sana gelen bir kaydın eski sürümleriyle büyür.
Aynısı, bütçesi dolduğu için bir sayfanın deneyip döndürmediği ilk kayıt ve kaydını yeniden
sıralayan her parça okuması için de geçerlidir. Bu sıralama işi istenen türe ya da okumanın ne
döndürdüğü ne de denediği kayıtların sürümlerine bağlı değildir. Devralınan gövdeleri kanıtlamak ise
bu sınırın dışında kalan ortak bir iştir: her böyle sorgu yalnız o kaydın sürümlerini değil,
devralınan bütün kayıtları da özetler; bu iş devralınan arşivle büyür.
Nasıl çalıştırılacağı [aktarım kılavuzunda](UMAY_TRANSFER.md) yazar
(`check_archive_evidence`; FIT dosyası için `fit_file`).

Garmin kayıtları ölçümleri, konumu ve sağlık kaydında bulunan cihaz, uygulama veya kaynak
kimliklerini içerebilir. HealthOS, kaydı göndermeden önce Garmin hesap ve profil kimliği alanlarını,
etkinlik sahibinin görünen adını, tam adını ve profil resmi bağlantılarını çıkarır. Değişen gövde
hem doğrudan gönderildiğinde hem de parça tanımında ve her parçada filtrelenmiş olarak işaretlenir.
Dayanak kimliği saklanan sürümü korumalı bir etiketle belirtir. Aktarım özeti ve bayt sayısı
gönderilen baytları tanımlar.

Elle girilen ölçümün türü, sabit ondalık basamaklı değeri ve birimi gönderilir. Antrenmanda
zaman aralığı, senin yazdığın etkinlik adı, kalori ve mesafe gider. İşaretleme nedenleri ve
geçmişi yerelde kalır. Her örnek grubunda ve kaydında `synthetic: true` bulunur. Bu kayıtlar
kurgusal bir kişiye aittir. Aktarım fişi onların tarihlerini, kaynak saat dilimlerini ve kayıt
bilgisi sayısını seninkilerden ayrı gösterir: senin saat dilimi listende yalnız senin kayıtların
bulunur, kayıt bilgisi toplamı iki kaynağı da kapsar ve senin payın bu toplamdan örnek payının
çıkarılmasıyla bulunur. Cihaz kimliği ve örnek üreticisinin kayıt anahtarı gönderilmez.

Saklanan eklenti kayıtları eklenti kapatıldıktan, yayından çekildikten veya kaldırıldıktan sonra
da okunabilir. Yalnız uygulamanın onayladığı biçimdeki sonlu sayısal değer, sayılardan oluşan
sıralı örnekler ve izinli birim gönderilir. Diğer kayıtlarda gövde null olur. Kayıt bilgisi
sahip kimliğini, onaylı ya da anahtarlı kodlarla gösterilen kanal ve türü, kaynak zamanlarını,
varsa geçerli IANA saat dilimini, korumalı dayanak kimliğini ve aktarım kuralını taşır. Ayarlar, erişim anahtarları, kaynak
adresleri, kullanıcı notları, cihaz etiketleri, alım gövdeleri ve içe aktarma fişleri yerelde
kalır. Bu yanıtlar yalnız Umay'ı kullandığında yerel köprü üzerinden OpenAI'ye gider.

Bir sayfada 1–200 öğe (varsayılan 100) ve devam alanları dahil en fazla 65.536 UTF-8
baytı bulunur. Köprü çerçevesi 8 MiB'nin altında kalır. Aynı süzgeçlerle en çok 2.048
ASCII karakterli kapalı imleç ya da 0–1.000.000 aralığında değişken sıra numarası
kullanılır. Dış imleç listedeki öğenin tamamını geçer ve null olduğunda liste biter.
Kullanıcı arayüzü erişim anahtarı veya uygun kayıt kümesi değişirse liste baştan açılır.
Kimliği doğrulanamayan imleç `invalid_cursor` döndürür. Büyük JSON kaydı için
`json_descriptor` içinde `record_id` (sürümlü dayanak kimliği), `content_sha256`,
`total_bytes`, `byte_offset` ve `chunk_cursor` gönderilir. İç imleç aynı alanlara
`chunk_base64` ekleyen `json_chunk` kaydını getirir. Bir parça çözüldüğünde en fazla
24.576 bayttır ve iç imleç null olduğunda aktarım biter. OpenAI parçaları birleştirerek
gönderilen JSON'u okuyabilir. Yerel aktarım fişi sağlayıcı ve gösterim başına öğe
sayılarını, yanıt baytlarını ve çözülen parça baytlarını gösterir.

**Elle içe aktardığın FIT dosyaları ve antrenman rotaları:** Dosya arşivde bütün olarak saklanır
ve bir FIT dosyası GPS izi taşıyabilir. Tarihsiz arşiv sayfasındaki `fit_file` kaydı kuruluma özgü
anahtarlı dosya kimliğini (`file_id`) ve ayrıştırıcı sürümünü (`parser_version`) gönderir; dosyanın
SHA-256 parmak izi gönderilmez, başlangıç zamanı uydurulmaz. Dosyadan çıkarılan etkinlik ve nabız
kayıtları (spor türü, zamanlar, süre, mesafe, kalori, nabız örnekleri) özgün kayıtla gönderilebilir;
sınırlı sayfalarda cihaz adı anahtarlı bir kodla değiştirilir
(`payload_policy="fit_device_names_keyed"`).

**Antrenman rotaların OpenAI'ye gidebilir.** Umay açıkken model, içe aktarılan bir FIT dosyasının
izini dosya kimliğiyle ya da FIT antrenman kaydının dayanak kimliğiyle okuyabilir: bir özet (süreler,
mesafe, hızlar, tırmanış, iniş, örnek sayısı, dosya boyutu ve rotanın sınır kutusu) ile seyreltilmemiş
örnek (zaman, **enlem ve boylam**, yükseklik, hız, nabız, mesafe, ritim, güç, sıcaklık), tur ve
duraklat/sürdür sayfaları. Okunan her şey senin turunda OpenAI'ye gider; yani antrenman rotaların ve
geçtikleri yerler makineden çıkabilir. Sağlık değerlerini gönderip rotayı yerelde tutan bir ayar
yoktur: tek anahtar Umay'ı kapatmaktır. Dosyanın kendisi (ikili baytlar) gönderilmez. Dosyanın zaman
aralığına karantinadaki FIT ile ilgili bir antrenman ya da nabız kaydı denk geliyorsa iz hiç
gönderilmez. Her turun fişi gönderilen iz satırlarını ve konum taşıyan satırları sayar, konum gittiyse
"Konum (GPS rotası) gönderildi" der.

Umay'ın `daily` yanıtı Google, arşivdeki Garmin, etkinse desteklenen doğrudan Apple ve örnek
veri akışlarını, seçilen değerleri ve alternatifleri, dayanak kimliklerini, uyku aralıklarını ve
rollerini, ayrıca son elle girilen profil ölçümlerini OpenAI'ye gönderebilir. Kart, girdi satırı
sayısını ve yuvarlanmış girdi boyutunu, ayrıca sağlayıcı kapsamını bildirir. Gün başına girdi sınırı 50.000 satır ve
16 MiB'dir. Bir seçimin dayanak listesi en çok 64 kimlik gösterir ve özet tüm kümeyi kapsar.
Seçilen uyku listesi en çok 256 oturum içerir. Seçim özeti kaynak,
sağlayıcı, değer, birim, tanım, yöntem, eksiklik nedeni, dayanak sayısı ve özetini OpenAI'ye
gönderebilir.
`selection_key` kaynak önceliğini ve çekirdek arşiv sırasını özetleyen 16 karakterli anahtardır.
FIT arşivinin günlük okuyucusu yoktur. Canlı eklenti değeri pano alanında kalır ve seçim özeti
`plugin_reader_not_cached` koduyla çekirdek dayanak bulunmadığını bildirir. Seçim özetleriyle
türetilmiş kart birlikte 64 KiB'ı aşarsa ayrıntı özetlenir veya daha dar bir aralık önerilir.
Tek günün mevcut dayanak özetleri kart çıkarılsa da kalır. Umay yeni yöntemle seçilen günlük
sonuçları okur. Önceki `source-daily/12` ve `source-daily/13` önbellek kayıtları cihazda kalır ve
güncel okumalara ya da yeniden üretime katılmaz. CSV dosyası yerelde kalır.
HealthOS'un `daily` ve yorum eylemleri için kendi kurduğu alanlarda Garmin ve Apple katkı
kimlikleri, dayanak özetleri, birden çok katkılı akışın `record` alanı ve uyku oturum kimlikleri
OpenAI'ye yalnız kuruluma özgü anahtarlı, aynı uzunlukta etiketler olarak gider; CSV'nin düz
dayanak özetleri gönderilmez, ikisini yerel doğrulayıcı eşleştirir. Bir eklenti aracının sonucunu
eklentinin kendisi kurar (bkz. Etkin eklenti araçları).
Umay’a gönderilen `derived.days[].result.input_bytes` değeri 65.536 baytın katına yukarı
yuvarlanır. Sıfır ve tam katlar değişmez. Diğer girdileri bilen bir alıcı, farklı uzunluktaki
tahminleri farklı aralıklara düştüklerinde hâlâ ayırt edebilir. Yerel sayım kesinliğini korur.
Yuvarlama, 64 KiB yanıt sınırına hangi ayrıntıların sığacağını değiştirebilir.
[Aktarım fişleri](UMAY_TRANSFER.md) · [Apple Sağlık verilerinin aktarımı](reference/apple.tr.md)

**Umay'ın yanıtlarındaki bağlantılar:** Bir veri kaynağından gelen metin modelin yanıtını
yönlendirebilir ve bir bağlantı veriyi dışarı taşıyabilir. Bu yüzden sohbet yalnız bu HealthOS
sitesinin kendi sayfalarına giden bağlantıları tıklanabilir bırakır (yeni sekmede açılır); başka bir
siteye giden bağlantı tıklanamaz, düz metin olarak kalır.

**KVKK/GDPR:** Sağlık verisi özel nitelikli kişisel veridir. Kurulumu işleten kişi içindeki
veriden sorumludur. Kendi verini kişisel amaçla tutman öngörülen kullanımdır; Umay'ı açmak,
sağlık verisini yurt dışında işlenebilecek bir üçüncü tarafa (OpenAI) aktarma kararıdır. Bu not
hukuki görüş değildir.

## Bağlam günlüğü aktarımı

`entries` sayfasındaki her güncel beyanın türü (`kind`), değer, olmadı veya bilinmiyor
yanıtı (`answer`), varsa 1–5 arası dinçlik puanı (`score`) ve yazdığın
ilaç etiket adı (`label`) gönderilir. Olayın UTC zamanı (`event_at`) veya özgün zaman
aralığının UTC başlangıcı (`window_start`) ve sonu (`window_end`) gönderilir. Açık
aralığın sonu boştur. Olay zamanının kesin ya da yaklaşık oluşu (`precision`), kayıtta
belirtilen saat dilimi (`entry_timezone`), beyanın dayandığı andaki dakika cinsinden UTC
farkı (`utc_offset_minutes`), bu sürümün UTC kayıt zamanı (`entered_at`) ve kaydın bir
düzeltme olup olmadığı (`corrected`) da gönderilir.

Yanıt, aramanın iki ucu da dahil tarihlerini (`start_date`, `end_date`), sorgunun saat
dilimini (`timezone`), varsa sonraki sayfanın başlangıç sırasını (`next_offset`), sabit
bir açıklamayı (`note`) ve `provider_scope` alanını da gönderir. Sağlayıcı kapsamı,
şema sürümünü (`version`) ve her okuma bölümünü (`parts`) içerir. Her bölüm neyin
okunduğunu (`surface`), dahil edilen sağlayıcıları (`included`) ve hariç tutulanları
(`excluded`), sağlayıcı adı (`provider`) ve gerekçesiyle (`reason`) belirtir.

31 gün arama sınırıdır. Aralığın özgün uçları ve kayıt zamanı arama günlerinin dışında
olabilir. Eski sürümler, geri alınmış beyanlar, geri alma işaretleri, kayıt ve etiket
kimlikleri ile kayıtlar arasındaki bağlantılar yerelde kalır. İlaç etiket adı, senin
yazdığın tek metin alanıdır. Düzeltme ve geri alma sonraki okumaları etkiler. Daha önce
gönderilen veri süren konuşmanın bağlamında kalabilir.
