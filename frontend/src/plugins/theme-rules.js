// What each numbered rule of the theme standard asks (docs/plugins/THEMES.md), for the person who installs a
// theme. The English sentences are the server's own (app/core/theme_sheet.py); the Turkish ones say the same
// without CSS words where that is possible.

/** By rule number, 1 first: Turkish, English. @type {readonly (readonly [string, string])[]} */
export const themeRules = [
  ['Tema paketinde istenen bilgilerin hepsi istenen biçimde bulunmalı, başka bilgi olmamalı.',
    'The package has every documented field, each in its documented form, and no other.'],
  ['Tema dosyası en çok 16 KiB olabilir.', 'The sheet is at most 16 KiB.'],
  ['Tema dosyası düzgün bir metin dosyası (UTF-8) olmalı.', 'The sheet is valid UTF-8 text.'],
  ['Dosyada görünmeyen ya da beklenmeyen karakter bulunamaz.', 'Only visible characters, and only the ones the known CSS is written with.'],
  ['Ters eğik çizgi hiçbir yerde kullanılamaz.', 'No backslash, not even in a comment or a string.'],
  ['Açıklama notu bir komutun içinde değil, önünde durmalı.', 'A comment stands before a statement, never inside one.'],
  ['Açılan her not, tırnak ve bölüm kapatılmalı.', 'Every comment, string and block is closed.'],
  ['Her parantezin eşi olmalı, bir kural başka bir kuralın içine yazılmamalı.', 'Every bracket has its pair, and no rule stands inside another rule.'],
  ['Parantezler en çok sekiz kat iç içe olabilir.', 'Brackets are nested at most eight deep.'],
  ['Tema, belirlenen ilk satırla başlamalı ve tümüyle kendi bölümünde kalmalı.', 'The layer order comes first, then one theme layer that holds everything.'],
  ['Tema dışarıdan dosya, yazı tipi ya da hareket ekleyemez. Yalnızca ekran koşulu yazabilir, onu da iç içe yazamaz.',
    'No at-rule inside the theme layer but @media, and no @media inside another.'],
  ['Ekran koşulu yalnızca boyutu, yönü ya da kullanıcının tercihini sorabilir.', 'A media query asks only about the size, the orientation or a stated preference.'],
  ['Tema neyi değiştirdiğini açıkça ve izin verilen yollarla belirtmeli.', 'A selector uses only the listed parts and names what it styles.'],
  ['Ünlem işareti kullanılamaz, çünkü tema HealthOS’un kendi kurallarını geçersiz kılamaz.', 'No exclamation mark outside a comment or a string, so no !important.'],
  ['Tema yalnızca izin verilen görünüm özelliklerini değiştirebilir.', 'Only the listed properties are set.'],
  ['Ortak renk ve ölçülerin yalnızca izin verilenleri, uygun yerde ve uygun değerle değiştirilebilir.',
    'Only the listed tokens are set, on :root, each with its own kind of value.'],
  ['Her özellik yalnızca izin verilen yerlerde değiştirilebilir.', 'A property is set only in the places listed for it.'],
  ['Temanın eklediği çizim tıklamaları engellememeli.', 'A drawing lets clicks through.'],
  ['Sayfanın üstüne yalnızca tek ve neredeyse saydam bir katman çizilebilir.', 'A drawing over the page is a single, nearly clear layer.'],
  ['Her değer izin verilen biçimde ve sınırlar içinde olmalı.', 'A value has the form and stays within the limits of its property.'],
  ['Tema çok kalabalık olamaz: en çok 200 seçici, bir değerde dört katman, bir işlevde on iki parça.',
    'A sheet has at most 200 selectors, a value four layers and a function twelve parts.'],
  ['Yazı rengi saydam olamaz.', 'The colour of text is solid.'],
  ['Görüntü filtresi yalnızca çizimlere ve çok hafif uygulanabilir.', 'A filter changes only a canvas or an svg, and only a little.'],
  ['Yalnızca izin verilen renk ve hesap işlevleri kullanılabilir.', 'Only the listed functions are used.'],
  ['Tırnak içinde yalnızca yazı tipi adı, simge, öznitelik değeri ya da resim bulunabilir.', 'A quoted text is only a font name, a symbol, an attribute value or a picture.'],
  ['Tema dışarıya bağlantı veremez. Tek istisna, seçim kutusunun oku için dosyanın içine yazılan resimdir.',
    'The only address is a picture written out in the background-image of select.'],
  ['Resim, yalnızca basit şekillerden oluşan küçük bir çizim olabilir.', 'A picture is a small SVG drawing made only of plain shapes.'],
];
