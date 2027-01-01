// What the page says while its address leaves out the stored theme (theme-skipped.js).
import { language } from './index.js';

const skippedTexts = {
  tr: { text: 'Sayfa Nil temasıyla açıldı; kayıtlı seçimin değişmedi.', choose: 'Tema seç' },
  en: { text: 'The page opened with the Nile theme; your saved choice has not changed.', choose: 'Choose a theme' },
};
export const words = skippedTexts[language];
