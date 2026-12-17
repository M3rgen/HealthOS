# Veritabanının yeniden yazmış olabileceği özetler

`healthos verify` komutunun bu sınıfı ve FIT'e ayrılmış adlar altındaki beklenen FIT yapısı
olmayan kayıtları nasıl saydığı. İngilizce asıl metin:
[Integrity verification](data-safety.md#integrity-verification).

**Bir özet denetimi neyi kanıtlar.** Her ham kayıt, yazıcısının saklamadan önce aldığı özeti
taşır. `healthos verify` saklı gövdeyi metninden değerlendirir, veritabanı sürücüsünün çözdüğü
sayılardan değil: bir sayıyı double olarak okuyan sürücü `1.0000000000000003`'ü
`1.0000000000000002` ile aynı değere yuvarlar; double duyarlığının ötesindeki bir basamağı
değişmiş bir gövde böylece özgün gövde gibi özetlenirdi. Saklı bir özeti denetleyen her yer saklı
metni, bir özeti kabul etmeden önce aynı katı biçimde okur (paket doğrulayıcısının akışı, gövdenin
kalanını reddetmeden önce bir bölümünü özetlemiş olabilir): `healthos verify` (Google
kayıtları ve önceki sürümleri, Garmin, Apple ve eklenti kayıtları, benimsenmiş eski eklenti
kanıtı), eski eklenti kayıtlarının yeniden oynatılması ve paket doğrulayıcısı (kayıt ve webhook
bildirimi özetleri, her gövde boyutunda). Hiçbir yazıcının saklamadığı metin reddedilir: bir
double'ın en kısa yazımının tam ondalık değeri olmayan bir kayan noktalı sayı belirteci, kaçış
çözüldükten sonra yinelenen bir üye adı (`{"x": 18, "\u0078": 1.5}`), bir anahtarda ya da
dizgede U+0000 ya da eşsiz bir vekil karakter, `NaN`, `Infinity` ve geçersiz JSON (baştaki
sıfırlar, sondaki fazla içerik). Böyle bir gövde, başka ne taşırsa taşısın uyuşmazlıktır (çıkış 1;
paket doğrulayıcısında `source`, bir paket satırındaki geçersiz JSON için `row`); yeniden yazımla
denenmez, aşağıdaki gibi ayrı sayılmaz ve değeri hiçbir yerde yazdırılmaz. Anahtar sırası, boşluk,
kaçışlar ve eşit bir ondalık yazım (`1.5` yerine `1.50`) bir yazıcı değerinin saklamada
alabileceği biçimlerdir ve o değer olarak okunur.

`healthos verify` çıktısında iki sonuç, uyuşmazlık gibi hatadır (çıkış 1) ama bozulmanın kanıtı
değildir ve sağlayıcının satırında ayrı sayılır:

- "unsupported historical text / desteklenmeyen eski metin": gövde bir dizgede U+0000 taşır,
  bunun dışında katı okumaya uyar ve yalnız bu kural bir yana bırakılınca saklı özeti verir.
  PostgreSQL `jsonb`'den (20261020_0010 göçü) önce SQLite yazıcısı böyle dizgeler saklardı;
  `jsonb` U+0000 tutamaz ve PostgreSQL'e geçiş `raw_json::jsonb` ister, bu yüzden böyle bir gövde
  yalnız o döneme ait bir SQLite arşivinde bulunabilir. Böyle bir kayıt doğrulanmış sayılmaz: bu
  sürüm o metni bilerek reddeder. Paket doğrulayıcısı onu `source` ile reddeder (hiçbir PostgreSQL
  dışa aktarımı onu taşımaz).
- "reader limit / okuyucu sınırı": gövde okuyucunun özyineleme sınırından derin iç içedir (yaklaşık
  on bin dizinin içinde bir değer; derinlik yorumlayıcının yığınına bağlıdır), bu yüzden ne
  okundu ne reddedildi. Paket doğrulayıcısının akış taraması böyle bir sınır taşımaz. Eski eklenti
  kayıtlarının yeniden oynatılması böyle bir gövdeyi ve kodlanamayacak kadar derin bir zarfı
  `archive_replay_record_limit` ile reddeder.

SQLite test motorunda saklı bir gövde baytları olarak okunur ve her satırda katı biçimde çözülür;
geçersiz bir UTF-8 baytı o gövdeyi uyuşmazlık yapar. Başka her sütun sürücünün katı çözümünü
korur; oradaki geçersiz bir bayt komutun tamamını başarısız kılar (çıkış 1). Bir eşleşme, saklı
gövdenin yanında tutulan özetle tutarlı olduğunu gösterir. İkisini kimin yazdığını göstermez: özet
aynı veritabanındadır, ikisine birden yapılan bir değişiklik fark edilmez.

**Veritabanının yeniden yazmış olabileceği özetler.** PostgreSQL `jsonb` sayıları değer olarak
saklar: yazıcının özetini aldığı `-0.0` geri `0.0` okunur, üslü yazılmış bir ondalık sayı
(`1e+16`) ise `10000000000000000` olarak. Özet saklamadan önce alındığı için böyle bir sayı
taşıyan sağlam bir kayıt özetini yeniden üretemez. `healthos verify` kayıt denetiminde böyle bir
kaydı sağlayıcısının satırında ayrı sayar (Google satırı yalnız böyle kayıtlar varken yazılır):
düz doğrulanan sayısına katmaz, bulgu saymaz, çıkış kodu 0 kalır. Saklanan sayıların değeri aynıdır; yalnız özgün yazımları (örneğin `-0.0`'ın işareti)
kaybolmuştur. Hangi kayıtların bu sınıfa girdiği ve nasıl sayıldığı sağlayıcıya göre değişir:

- **Google.** Bu satır `raw_health_data` tablosunun her satırını ve önceki sürümlerini kapsar: Google
  kayıtları, FIT dosyası içe aktarımları ve başka bir HealthOS veritabanından aktarılan kayıtlar.
  Önce her zaman gövde saklandığı haliyle özetlenir; doğrudan eşleşen kayıt düz doğrulanmış sayılır
  ve başka bir şey denenmez. Yalnız bir ıskadan sonra ve yalnız PostgreSQL'de başka yazıcı
  yazımları denenir: her pozitif ondalık sıfır `-0.0` olarak, `|n|` değeri en az 10^16 olan her
  `n` tam sayısı da `float(n)` olarak; ama yalnız o ondalık sayının en kısa yazımının ondalık
  değeri tam olarak `n` ise (`jsonb`'nin saklayacağı yazım). Örneğin `1000000000000000100` bu
  koşulu sağlar (ondalık sayısı `1.0000000000000001e+18` diye yazılır, bunun ondalık değeri `n`'dir),
  oysa en yakın double `1000000000000000128`'dir ve bu sayının kendisi koşulu sağlamaz. Bu
  yazımlardan biri özeti yeniden üretirse kayıt "verified after respelling / yeniden yazımla
  doğrulanan" diye sayılır (yalnız 0 değilse gösterilir, ek not yoktur). Bu, saklı özetle bir
  yazıcının gönderebileceği bir yazım altında tutarlılığı kanıtlar, fazlasını değil: yazıcının o
  yazımı gönderdiğini kanıtlamaz. Başka her fark uyuşmazlıktır; böyle bir sayının yanında değişen bir
  değer de, değişiklikle eklenen böyle bir sayı da buna dahildir. Arama sınırlıdır: kayıt başına en
  çok 8 böyle sayı, yani doğrudan özetin dışında en çok 255 seçenek. Dokuzuncusunu taşıyan bir kayıt
  hiç denenmez; yeniden üretilip üretilemeyeceği karara bağlanmadan kalır ve çıkış 0 ile kendi
  etiketiyle, "not tried, more than 8 respellable numbers / denenmedi, 8'den çok yeniden
  yazılabilir sayı" diye sayılır; ardından kendi notu yazılır. Böyle bir kayıttaki bir değişiklik, dokuz sıfırın
  yanındaki bir değişiklik de, bu yüzden fark edilmez. Koşulu sağlamayan bir tam sayı bu 8'e
  sayılmaz.
- **Garmin ve Apple** (`garmin_raw_records`, `apple_raw_records`). Veritabanı ne olursa olsun, özeti
  tutmayan bir kayıt gövdesinin herhangi bir yerinde ondalık bir sıfır (`0.0`, `-0.0`, `0e0`) ya da
  17 ya da daha çok basamaklı bir tam sayı taşıyorsa "yeniden üretilemez" sayılır; düz tam sayı `0`
  sayılmaz. Hiçbir yeniden yazım denenmez, bu kayıtlar için bir şey kanıtlanmaz. Bedeli: böyle bir
  sayı taşıyan değişmiş bir kayıt, o sayıyı ekleyerek değiştirilmiş olanı da, uyuşmazlık yerine
  orada sayılır.
- Bu tablolar (`raw_health_data`, önceki sürümleri, `garmin_raw_records`, `apple_raw_records`)
  üzerindeki **benimsenmiş eski eklenti kanıtı** ve **paket doğrulayıcısı** doğrudan bir ıskadan
  sonra aynı sınırlı yazıcı yazımlarını dener, ama bir kaydı yalnız biri özetini yeniden
  üretirse geçirir. Kayıt o zaman yeniden yazımla doğrulanmış sayılır: `healthos verify`
  çıktısında eklenti ailesinin satırında, paket doğrulayıcısında da
  `Records verified after respelling / Yeniden yazımla doğrulanan kayıtlar N` satırında (yalnız
  0 değilse yazılır). Orada hiçbir şey yeniden üretilemez diye ayrılmaz: sınırı aşan ya da hiçbir
  yazımın yeniden üretmediği kayıt uyuşmazlıktır (paket doğrulayıcısında `source`). Eklenti
  kayıtları `json` olarak saklanır, metnini korur ve yeniden yazılmaz.
- **Webhook bildirimleri** `jsonb` olarak saklanır ama onlar da yeniden yazılmaz. Paket
  doğrulayıcısı bir bildirimi, saklı özgün toplu gövdedeki öğesiyle iki tarafın ortak saklama
  biçiminde karşılaştırır; bu karşılaştırma `jsonb` yazımını hesaba katar. Özgün toplu gövdenin
  baytları yoksa yalnız bildirimin saklı metninin kendi özeti kalır; `-0.0` ya da `1e+16`
  yazımı değişmiş bir bildirim orada `source` ile başarısız olur.

Geri yükleme tatbikatı ve soğuk kurtarma (`make restore-empty`) `healthos verify` koşar ve böyle
kayıtlarla geçer. "Yeniden üretilemez" ve "denenmedi" sayılarının toplamı 0 değilse `Records not
reproducible / Yeniden üretilemeyen kayıtlar: N` satırını (N bu toplamdır), verify çıktısında
onun yazmadığı bir satır fark ettiklerinde N yerine `unknown / bilinmiyor` yazarlar: dört
sayısının hepsini taşımayan bir özet satırı, 18 basamaktan uzun bir sayı, bilinmeyen, eksik,
yinelenen ya da yeri yanlış bir sağlayıcı satırı (Garmin, Apple ve Plugin/Eklenti her zaman
yazılır, Google yalnız onlardan önce), ya da sağlayıcı satırlarından sonra tam not cümlelerinden
başka bir cümle (önce "yeniden üretilemez" notu, sonra "denenmedi" notu; her biri tam olarak kendi
sayısı 0 değilken). Kesilen ya da başka geçerli bir satıra dönüşen bir
satır (daha kısa bir sayı, isteğe bağlı sayılarının hemen önünden kesilmiş bir satır) fark
edilemez; N yalnız böyle değişikliklere kadar kesindir. Yeniden yazımla doğrulanan kayıtlar N'ye
girmez. Sonuçları, çıkış kodları ve kaydedilen durumları
değişmez. Sağlayıcı başına sayılar için `healthos verify` koşun.

**FIT'e ayrılmış adlar altında beklenen FIT yapısı olmayan kayıtlar.** `healthos verify`, FIT içe
aktarma ad alanındaki bir adla (`garmin-fit`, `garmin-fit-*`) saklanmış ama FIT içe aktarmanın
oraya yazdığı yapıyı taşımayan okunabilir güncel `raw_health_data` satırlarını sayar. Olası
nedenlerden biri, böyle bir adın bir zamanlar `EXTRA_DATA_TYPES` içinde yapılandırılmış olmasıdır
(o yapılandırma artık reddedilir); sayı nedeni söylemez, böyle bir satırın kullanılabilir kanıt
olup olmadığına da bu not değil, kanıtı değerlendiren denetimler karar verir. FIT içe aktarmanın
yapısı `garmin-fit-file` için dosya nesnesidir (onaltılık özet, `base64`
kodlama, gövde metni); `garmin-fit-exercise` ve `garmin-fit-heart-rate` için `FIT` ya da `GARMIN`
platformlu bir `dataSource` ve `interval` ile `exerciseType`, ya da `sampleTime` ile sayısal
`beatsPerMinute` taşıyan bir kayıttır. Bu üç adın her biri için bir sayı, ad alanının başka bütün
adları için tek bir toplam sayı yazılır, her biri yalnız 0 değilse ve stderr'de bir `note:`
satırında. Önceki sürümler sayılmaz; verify'ın okuyamadığı bir gövde kendi başına bir hatadır ve
sayılmaz. Bu not yalnız bu sabit adları ve sayıları taşır, hiçbir satır kimliğini, değeri ya da
başka bir yapılandırılmış adı taşımaz; verify'ın öteki tanı satırları değişmemiştir ve bir kaydı
adlandırabilir (bir `payload hash mismatch` satırı türünü ve kimliğini yazar). Çıkış kodu
değişmez. Satırlar arşivde değişmeden kalır; hiçbir şey onları yeniden türlendirmez.
