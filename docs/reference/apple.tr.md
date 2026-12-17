# Apple Sağlık verilerinin Umay'a aktarımı

Apple kaynağı etkinken Umay'ın tam `health_archive daily` yanıtı, doğrudan içe aktarılan ve
telefondan gelen desteklenen ölçümleri OpenAI'ye gönderebilir. Bu ölçümler pano değerlerinde ve
grafiklerinde, seçilen değerlerde ve alternatiflerde, ayrı Apple akışlarında ve uyku aralıklarında
yer alabilir. Yanıt ayrıca uyku oturumlarının rollerini, ilgili dayanak kimliklerini, özetlerini
ve sayılarını, son profil ölçümlerini, sağlayıcı kapsamını ve girdi satırı ile bayt sayılarını
içerebilir.

Analitik görünümler Google arşivini kullanır. Umay'ın işaretli `inventory` ve `records`
eylemleri Apple kapalıyken de doğrudan dışa aktarım ve HAE kayıtlarını kapsar. Dosya ve rota
adları JSON parçalarında da yerelde kalır. Filtrelenmiş bir dışa aktarım kaydının dayanak
kimliği saklanan özet yerine kuruluma özgü anahtarlı bir etiketle biter; çıkarılan bir dosya adı
bu etikete karşı sınanamaz. Kaydın iç dışa aktarım anahtarı içeriğinden türetilebilir ve yerelde
kalır. 512'den fazla özgün dosya başvurusu olan, bir başvurusu 640 UTF-8 baytından uzun olan ya da
türü veya çeşidi bir başvuruyu açığa vuran kayıt, kendisini içeren sayfanın ve envanterin
tamamını `archive_record_unavailable` ile reddettirir. `daily` yanıtındaki dayanak özetleri ve
kimlikleri anahtarlı değildir. Google üzerinden gelen Apple ölçümleri Google arşivinin
kurallarına uyar. [Gizlilik](../PRIVACY.tr.md) · [Apple Sağlık kılavuzu (İngilizce)](apple.md)

## Günlük değerlerden önce denetim

HealthOS, cihaz verilerini birleştirmeden veya örneklerin ortalamasını almadan önce Apple
ölçümlerini denetler. Geçersiz günlük adım toplamı, saat bilgisi olan geçerli adımları gizlemez.
Başlangıç ve bitiş saati aynı olan uyku aralığı atlanır. [İngilizce asıl metin](apple.md#apple-health)
