# Gelişmiş Discord YouTube Müzik Botu

YouTube'dan şarkı adı (10 sonuçlu seçim menüsü), video linki veya oynatma listesi (playlist) ile ses kanalında müzik çalabilen Python (`discord.py` + `yt-dlp` + `FFmpeg` + `SQLite`) tabanlı gelişmiş Discord müzik botu.

## Özellikler
- **10 Sonuçlu YouTube Arama Menüsü:** Şarkı adı yazdığında 10 sonucu açılır menüyle sunar; doğrudan link/playlist verirsen beklemeden çalar.
- **Etkileşimli Oynatıcı Butonları:** `Duraklat/Devam`, `Geç`, `Durdur`, `Döngü`, `Otomatik Öneri`, `Ses -/+10%`, `Karıştır`, `Sayfalı Sıra`, `Favori`, `Sözler` ve `Filtre`.
- **İlerleme Çubuğu ve İleri/Geri Sarma:** Çalan şarkıda anlık ilerleme çubuğu (`▬▬▬▬🔘▬▬▬▬▬`) ve `/seek 1:30` desteği.
- **Ses Efektleri (FFmpeg Filtreleri):** `Bass Boost`, `Nightcore`, `Slowed + Reverb`, `8D Audio`, `Karaoke`.
- **Otomatik Öneri (Autoplay / Radyo Modu):** Sıra bittiğinde son çalan şarkıya benzer YouTube önerilerini otomatik çalar.
- **Şarkı Sözleri:** `/lyrics` komutu veya `📝 Sözler` butonuyla şarkı sözlerini getirir.
- **Favoriler ve Özel Çalma Listeleri (SQLite):** Kişisel favorilerini ve özel çalma listelerini kalıcı olarak kaydeder.
- **DJ Rolü ve Oylamalı Geçme:** Sunucuda DJ rolü ayarlandığında diğer kullanıcılar şarkı geçmek için oy kullanır (%50 çoğunluk).
- **Sayfalı Sıra Görünümü:** Uzun kuyruklar için `◀️ Önceki / Sonraki ▶️` butonları.

## Komutlar

| Slash Komutu | Ön Ekli Alternatifler | Açıklama |
|---|---|---|
| `/play <sorgu/link>` | `!play`, `!cal`, `!ara`, `!p` | 10 sonuç arar veya doğrudan link çalar |
| `/pause` / `/resume` | `!durdur`, `!devam` | Müziği duraklatır / devam ettirir |
| `/skip` | `!gec`, `!s`, `!voteskip` | Şarkıyı geçer (DJ rolü varsa oylama yapar) |
| `/seek <zaman>` | `!sar`, `!git` | Belirtilen zamana atlar (ör: `1:30` veya `90`) |
| `/filter <efekt>` | `!filtre`, `!efekt` | Ses efekti uygular (`off`, `bassboost`, `nightcore`, `slowed`, `8d`, `karaoke`) |
| `/autoplay` | `!radyo`, `!oto` | Otomatik öneri / radyo modunu açar/kapatır |
| `/lyrics [şarkı]` | `!sozler`, `!soz` | Çalan veya aranan şarkının sözlerini getirir |
| `/queue` / `/nowplaying` | `!sira`, `!simdi`, `!np` | Sayfalı sırayı veya butonlu çalar kartını gösterir |
| `/volume <1-100>` | `!ses`, `!vol` | Ses seviyesini ayarlar |
| `/loop <mod>` | `!dongu` | Döngü modu (`off`, `track`, `queue`) |
| `/shuffle` / `/remove <no>` | `!karistir`, `!kaldir` | Sırayı karıştırır veya şarkı siler |
| `/favoriler` / `/favori_cal` / `/favori_sil <no>` | `!favlar`, `!favcal`, `!favsil` | Favori şarkıları yönetir ve çalar |
| `/playlist_kaydet <isim>` / `/playlist_cal <isim>` | `!plkaydet`, `!plcal` | Mevcut sırayı kaydeder ve çalar |
| `/playlistler` / `/playlist_sil <isim>` | `!pller`, `!plsil` | Kayıtlı çalma listelerini yönetir |
| `/djrol [rol]` | `!djrol` | DJ rolü belirler veya kısıtlamayı kaldırır |
| `/stop` | `!cik`, `!leave` | Müziği bitirir ve kanaldan ayrılır |
| `/yardim` | `!help` | Komut listesini gösterir |

## Çalıştırma
1. `.env` dosyasını açıp `DISCORD_TOKEN` alanına Discord Developer Portal'dan aldığınız bot tokenini yazın.
2. `baslat.bat` dosyasına çift tıklayın (veya terminalde `.\.venv\Scripts\python.exe bot.py` çalıştırın).
