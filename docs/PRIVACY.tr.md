# Gizlilik ve tıbbi kapsam: Türkçe özet

Tam metin İngilizcedir: [PRIVACY.md](PRIVACY.md).

**HealthOS tıbbi cihaz değildir;** teşhis veya tedavi için kullanılmaz. **HRV ve SpO₂ değerleri
cihaz tahminidir;** klinik ölçüm değildir. Uyku evreleri, dinlenik nabız, stres ve beden pili de
cihazın tahminidir. Umay yalnız bilgilendirir; teşhis koymaz, ilaç ya da doz önermez.

**Veri yalnız senin sunucunda kalır:** veritabanını sen işletirsin; barındırılan bir hizmet,
proje hesabı ya da telemetri yoktur. Google ve Garmin'den yalnız okunur, hiçbir şey geri
yazılmaz.

**Konum verisi depoya girmez:** antrenman izi en hassas kayıttır. Gerçek koordinat, iz,
FIT/GPX/TCX dosyası, antrenman zaman serisi ya da yer adı koda, testlere, belgelere veya commit
mesajlarına girmez; günlüklere koordinat yazılmaz. Testler 0° K 0° D çevresinde, açık denizdeki
küçük bir kutuda uydurma konumlar kullanır. GitHub'a giden anlık görüntü ve `make verify`, metin
dosyalarında bu kutunun dışında bir koordinat bulursa durur.

**Umay açıksa OpenAI'ye giden:** Umay'ın kişilik ve kural talimatları; mesajın (saat dilimin,
yerel tarih ve saatle); aynı bağlantıda daha önce yazdıklarından en fazla 8 KiB alıntı;
`health_archive` aracının sonuçları (veri türleri ve sayıları, en fazla 366 günün günlük özeti,
en fazla 31 günlük aralıktan sayfa başına 200 özgün Google kaydı, kapsama, cihazların ve yorum
özetleri). Veritabanının kendisi, tablolar, OAuth anahtarları, Garmin anahtarı, erişim
anahtarları, `.env`, yedekler ve loglar asla gönderilmez. Her turun aktarım fişi neyin
gönderildiğini gösterir. Umay tek bir soru için birkaç sorgu yapabilir.

Umay'ın `daily` yanıtındaki üst düzey pano değerleri Google ve arşivdeki Garmin verilerini,
Apple etkinse desteklenen doğrudan Apple verilerini de içerebilir. `inventory`, `records`
ve `daily.derived` içindeki sağlayıcı kanıtları şimdilik bilinçli olarak Google ham arşiviyle
sınırlıdır. Google üzerinden gelen Apple kayıtları bu arşive dahildir. Aynı günün pano değerinde
doğrudan Apple verisi görünürken analitik görünümlerde ve Umay'ın kanıt yanıtlarında bu kayıt
yer almayabilir. [Aktarım fişleri](UMAY_TRANSFER.md)

**Umay'ın yanıtlarındaki bağlantılar:** Bir veri kaynağından gelen metin modelin yanıtını
yönlendirebilir ve bir bağlantı veriyi dışarı taşıyabilir. Bu yüzden sohbet yalnız bu HealthOS
sitesinin kendi sayfalarına giden bağlantıları tıklanabilir bırakır (yeni sekmede açılır); başka bir
siteye giden bağlantı tıklanamaz, düz metin olarak kalır.

**KVKK/GDPR:** Sağlık verisi özel nitelikli kişisel veridir. Kurulumu işleten kişi içindeki
veriden sorumludur. Kendi verini kişisel amaçla tutman öngörülen kullanımdır; Umay'ı açmak,
sağlık verisini yurt dışında işlenebilecek bir üçüncü tarafa (OpenAI) aktarma kararıdır. Bu not
hukuki görüş değildir.
