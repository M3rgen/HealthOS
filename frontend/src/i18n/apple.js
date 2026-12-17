// Only the file import card loads these strings.
export const tr = {
  title: 'Apple Sağlık’tan içe aktar',
  file: 'Sağlık’tan dışa aktardığın ZIP veya XML dosyası',
  choose: 'Dosya seç',
  noFile: 'Dosya seçilmedi',
  start: 'İçe aktar',
  retry: 'Durumu yeniden al',
  history: 'Son içe aktarmalar',
  empty: 'Henüz içe aktarma yok.',
  unnamed: 'Sağlık dışa aktarması',
  loading: 'İçe aktarma durumu yükleniyor…',
  starting: 'Dosya gönderiliyor…',
  /** @param {string} bytes @param {string} read @param {string} added */
  progress: (bytes, read, added) => `İçe aktarılıyor… ${bytes} okundu · ${read} kayıt incelendi · ${added} yeni`,
  /** @param {string} read @param {string} added */
  counts: (read, added) => `${read} kayıt incelendi · ${added} yeni`,
  receiver: 'Telefon alıcısı',
  /** @param {string} when */
  receiverLast: (when) => `Son alım: ${when}`,
  /** @param {number} _n @param {string} count */
  receiverPending: (_n, count) => `${count} alım işlenmeyi bekliyor`,
  /** @param {string} n */
  received: (n) => `${n} kayıt alındı`,
  /** @param {string} n */
  malformed: (n) => `${n} hatalı parça`,
  /** @param {string} n */
  skippedElements: (n) => `${n} öğe atlandı`,
  /** @param {string} n */
  notProjected: (n) => `${n} kayıt ölçümlere işlenmedi (ham arşivde saklı)`,
  receiverFormat: 'Gövde okunamadı',
  receiverFailed: 'Alım işlenemedi',
  done: 'İçe aktarma tamamlandı.',
  failed: 'İçe aktarma tamamlanamadı. Dosyayı yeniden içe aktarabilirsin.',
  conflict: 'Başka bir içe aktarma sürüyor. Bitince yeniden dene.',
  tooLarge: 'Dosya boyutu veya kayıt sayısı sınırı aşıldı.',
  invalid: 'Dosya okunamadı. Sağlık uygulamasından yeniden dışa aktarmayı dene.',
  wrongType: 'Sağlık uygulamasından dışa aktarılan bir ZIP veya XML dosyası seç.',
  interrupted: 'Bağlantı kesildi. Dosyayı yeniden içe aktarabilirsin.',
  statusFailed: 'İçe aktarma durumu alınamadı.',
  sessionExpired: 'Oturum süresi doldu. Yeniden giriş yap.',
  states: { done: 'Tamamlandı', failed: 'Başarısız', running: 'Sürüyor', unknown: 'Durumu bilinmiyor' },
  packageTitle: 'Dosya içeriği',
  showContents: 'İçeriği göster',
  /** @param {string} short */
  digestShort: (short) => `SHA-256 ${short}…`,
  digestLabel: 'SHA-256 özeti',
  /** @param {number} _n @param {string} count */
  members: (_n, count) => `${count} üye`,
  /** @param {string} list */
  notImported: (list) => `Alınmadı: ${list}`,
  /** @param {string} count */
  routes: (count) => `${count} rota`,
  /** @param {string} count */
  ecgs: (count) => `${count} EKG`,
  /** @param {string} count */
  others: (count) => `${count} diğer dosya`,
  /** @param {number} n @param {string} count @param {string} when */
  sameFile: (n, count, when) => `Aynı dosya daha önce ${n === 1 ? '' : `${count} kez `}yüklendi${when ? ` (ilk: ${when})` : ''}`,
  /** @param {string} when */
  doneSameFile: (when) => `İçe aktarma tamamlandı. Aynı dosya daha önce yüklenmişti${when ? ` (ilk: ${when})` : ''}.`,
  kinds: { main: 'Ana XML', route: 'Rota', ecg: 'EKG', other: 'Diğer' },
  imported: 'İçe aktarıldı',
  memberNotImported: 'Alınmadı',
  /** @param {string} size */
  compressed: (size) => `sıkıştırılmış ${size}`,
  /** @param {string} listed @param {string} total */
  membersCapped: (listed, total) => `Toplam ${total} üyeden ${listed} tanesi kaydedildi.`,
  /** @param {string} count */
  moreMembers: (count) => `${count} üye daha burada gösterilmiyor.`,
  membersTooLarge: 'Üye listesi kaydedilemeyecek kadar uzun. SHA-256 özeti kaydedildi.',
  membersUnreadable: 'ZIP üye listesi okunamadı. SHA-256 özeti kaydedildi.',
  singleXml: 'Tek XML dosyası; üye listesi yok.',
  packageFailed: 'Dosya içeriği alınamadı.',
};

/** @type {typeof tr} */
export const en = {
  title: 'Import from Apple Health',
  file: 'ZIP or XML file exported from the Health app',
  choose: 'Choose file',
  noFile: 'No file selected',
  start: 'Import',
  retry: 'Retry status check',
  history: 'Recent imports',
  empty: 'No imports yet.',
  unnamed: 'Health export',
  loading: 'Loading import status…',
  starting: 'Sending file…',
  progress: (bytes, read, added) => `Importing… ${bytes} read · ${read} records checked · ${added} new`,
  counts: (read, added) => `${read} records checked · ${added} new`,
  receiver: 'Phone receiver',
  /** @param {string} when */
  receiverLast: (when) => `Last delivery: ${when}`,
  /** @param {number} n @param {string} count */
  receiverPending: (n, count) => `${count} ${n === 1 ? 'delivery' : 'deliveries'} waiting to be processed`,
  /** @param {string} n */
  received: (n) => `${n} records received`,
  /** @param {string} n */
  malformed: (n) => `${n} malformed parts`,
  /** @param {string} n */
  skippedElements: (n) => `${n} elements skipped`,
  /** @param {string} n */
  notProjected: (n) => `${n} records not turned into measurements (kept in the raw archive)`,
  receiverFormat: 'The body could not be read',
  receiverFailed: 'The delivery could not be processed',
  done: 'Import complete.',
  failed: 'The import could not finish. You can import the file again.',
  conflict: 'Another import is running. Try again once it finishes.',
  tooLarge: 'The file size or record count limit was exceeded.',
  invalid: 'The file could not be read. Try exporting it again from the Health app.',
  wrongType: 'Choose a ZIP or XML file exported from the Health app.',
  interrupted: 'Connection lost. You can import the file again.',
  statusFailed: 'Could not load import status.',
  sessionExpired: 'Your session expired. Sign in again.',
  states: { done: 'Complete', failed: 'Failed', running: 'In progress', unknown: 'Unknown status' },
  packageTitle: 'File contents',
  showContents: 'Show contents',
  /** @param {string} short */
  digestShort: (short) => `SHA-256 ${short}…`,
  digestLabel: 'SHA-256 digest',
  /** @param {number} n @param {string} count */
  members: (n, count) => `${count} ${n === 1 ? 'member' : 'members'}`,
  /** @param {string} list */
  notImported: (list) => `Not imported: ${list}`,
  /** @param {string} count */
  routes: (count) => `${count} routes`,
  /** @param {string} count */
  ecgs: (count) => `${count} ECGs`,
  /** @param {string} count */
  others: (count) => `${count} other files`,
  /** @param {number} n @param {string} count @param {string} when */
  sameFile: (n, count, when) => `The same file was uploaded ${n === 1 ? '' : `${count} times `}before${when ? ` (first: ${when})` : ''}`,
  /** @param {string} when */
  doneSameFile: (when) => `Import complete. The same file was uploaded before${when ? ` (first: ${when})` : ''}.`,
  kinds: { main: 'Main XML', route: 'Route', ecg: 'ECG', other: 'Other' },
  imported: 'Imported',
  memberNotImported: 'Not imported',
  /** @param {string} size */
  compressed: (size) => `${size} compressed`,
  /** @param {string} listed @param {string} total */
  membersCapped: (listed, total) => `${listed} of ${total} members were recorded.`,
  /** @param {string} count */
  moreMembers: (count) => `${count} more members are not shown here.`,
  membersTooLarge: 'The member list is too long to record. The SHA-256 digest was recorded.',
  membersUnreadable: 'The ZIP member list could not be read. The SHA-256 digest was recorded.',
  singleXml: 'A single XML file; no member list.',
  packageFailed: 'Could not load the file contents.',
};
