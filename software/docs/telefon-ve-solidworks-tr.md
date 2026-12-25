# Telefondan robota iş verme (SolidWorks örneği)

Hedef: dışarıdayken telefondan "SolidWorks'te 40x20 mm plaka çiz" yazmak.
Robot (Pi'deki beyin) evdeki bilgisayarına bağlanır ve oradaki SolidWorks
MCP'si ile çizer.

```
telefon (web app) ──Cloudflare aracısı / Wi-Fi──► robot (Pi, beyin) ──► evdeki PC (RobotHead.exe) ──► SolidWorks MCP ──► SolidWorks
```

## 1. Telefon uygulaması (ücretsiz)

1. Telefon robotla aynı Wi-Fi'dayken Safari'de (Android'de Chrome'da)
   `http://robothead.local:8790` adresini aç. Açılmazsa Pi'nin IP adresini
   kullan, örneğin `http://192.168.1.40:8790`.
2. **Hesabını oluştur**: kullanıcı adı ve şifre seç, **Robottan kod iste**'ye bas. Robot 4
   haneli bir kodu sesli söyler, o kodu yaz. İlk hesap robotun sahibi olur.
   Başka bir telefondan sadece **Giriş yap** yeterli (kod gerekmez).
3. iPhone'da Paylaş ⬆️ → **Ana Ekrana Ekle**'ye bas. Artık uygulama gibi
   açılır. Anahtar sadece telefonunda saklanır.

Uygulama hazır işlerle (çizim, baskı, dosya, kod) açılır, yazmaya başlayınca
sohbete döner. Altta Ev, Notlar, Bakım ve Ayarlar sekmeleri var. Bağlı
bilgisayarlar, model seçimi, maliyet ve hesabın **Ayarlar**'da.

Hesaplar sadece robotta saklanır (şifreler karma olarak). Robotun cevabı
yazılırken telefonda kelime kelime görünür. Bilgisayardan gelen görseller
(ör. SolidWorks ekran görüntüsü) sohbette çıkar, dokununca büyür.

## 2. Evden uzaktayken: Cloudflare aracısı (ücretsiz)

Robot, Cloudflare'deki kendi aracısına sürekli bağlı kalır. Telefon de
dışarıdan bu aracıya bağlanır. Port açmana veya telefona bir şey kurmana
gerek yok. Hesaplar, API anahtarı ve sohbet robotta kalır; aracı sadece
mesajları taşır.

**Bir kerelik kurulum** (bilgisayarında, Node.js kurulu olmalı):

1. [dash.cloudflare.com](https://dash.cloudflare.com) adresinden ücretsiz
   hesap aç. **Workers & Pages** sayfasını bir kez açıp bir `workers.dev`
   alt alan adı seç.
2. Projenin `relay` klasöründe şu komutları çalıştır:
   ```bat
   npm install
   npx wrangler login
   npx wrangler deploy
   ```
   `wrangler login` tarayıcıyı açar, Cloudflare'e giriş yaparsın. `deploy`
   sonunda `https://robothead-relay.<senin-adın>.workers.dev` adresini yazar.
3. Bu adresi masaüstü uygulamasında **Ayarlar → Uzaktan erişim** kısmına
   yapıştır (ya da robotun `config.json` dosyasına
   `"relay": {"url": "https://..."}` olarak ekle).
4. Uygulama telefon linkini ve bir QR kod gösterir. Telefonun kamerasıyla
   QR'ı okut, açılan sayfada giriş yap ve **Ana Ekrana Ekle**'ye bas. Bu link
   hem evde hem dışarıda çalışır.

**Hız:** Aracı Doğu Avrupa'da duruyor. Türkiye'den mesaj başına genelde
birkaç on milisaniye ekler. Asıl bekleme Claude'un düşünme süresi; cevap
yazılırken kelime kelime göründüğü için yavaşlık hissedilmez.

**Ücretsiz limit:** Günde 100.000 istek. Robottan gelen sohbet mesajları 20'de
1 sayıldığı için normal bir günde bunun küçük bir kısmı kullanılır.

İstersen Cloudflare yerine Tailscale da kullanabilirsin: Pi'ye ve telefona
Tailscale kur, robotu `http://robothead:8790` adresiyle aç.

## 3. Evdeki bilgisayar

1. **RobotHead.exe** uygulamasını aç ve robotla eşleştir.
2. **Ayarlar → Arka planda çalışma** bölümünde:
   * "Pencereyi kapatınca arka planda çalışmaya devam et" açık kalsın
     (varsayılan böyle).
   * "Windows açılınca otomatik başlat" seçeneğini aç.
3. Bilgisayar uyku moduna geçmemeli: Windows Ayarlar → Sistem → Güç → Uyku:
   **Hiçbir zaman** (en azından prize takılıyken).
4. "Bu bilgisayardaki araçlar için onayı telefondan da verebileyim" açık
   kalsın. Böylece robot bilgisayarında bir şey çalıştırmak istediğinde onay
   kartı telefonuna gelir. İlk cevap geçerli olur, bilgisayardan da
   cevaplayabilirsin.

## 4. SolidWorks MCP

Hazır bir MCP var: [SolidworksMCP-TS](https://github.com/vespo92/SolidworksMCP-TS).
**Uyarı:** proje hâlâ deneme aşamasında (alpha). Taslak çizim ve basit
ekstrüzyon çalışıyor, diğer araçların çoğu henüz test edilmemiş.

Gerekenler: Windows 10/11, lisanslı SolidWorks 2021–2025,
[Node.js 20+](https://nodejs.org) ve Visual Studio Build Tools ("Desktop
development with C++"). Build Tools, `winax` modülünü derlemek için gerekiyor.

```bat
git clone https://github.com/vespo92/SolidworksMCP-TS.git C:\SolidworksMCP-TS
cd C:\SolidworksMCP-TS
npm install
npm run build
```

Sonra RobotHead uygulamasında **MCP'ler → + MCP ekle** ile şunları gir:

| Alan | Değer |
|---|---|
| Ad | `solidworks` |
| Nerede | Bu bilgisayarda |
| Komut | `node` |
| Argümanlar | `C:\SolidworksMCP-TS\dist\index.js` |
| Ortam değişkenleri | `SOLIDWORKS_PATH=C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS`<br>`ADAPTER_TYPE=winax-enhanced` |
| Her kullanımda onay iste | İlk denemelerde açık kalsın |

SolidWorks açık olmalı. MCP satırında "connected, N tools" yazınca hazır.
Telefonda **Ayarlar**'da bilgisayarının yanında araç sayısı görünür.

## 5. Diğer hazır MCP'ler

Masaüstü uygulamasında **MCP'ler → Hazır MCP'ler** kısmında tek tıkla:

* **Claude Code:** "Robot, Claude Code'a sitemde karanlık mod ekletsene"
  dersin. Robot işi bilgisayarındaki Claude Code'a verir, iş bitince sonucu
  söyler. Claude Code kurulu ve giriş yapılmış olmalı. Sadece seçtiğin
  projeler klasöründe çalışır.
* **3D yazıcı:** Bambu Lab, OctoPrint, Klipper, Prusa, Creality… Durum sor,
  dosya gönder, baskı başlat. Node.js 24 gerekir.
* **Outlook:** ekli e-posta gönder, gelen kutusu, takvim. Klasik Outlook ve
  `pip install outlook-desktop-mcp` gerekir.
* **Dosyalar:** seçtiğin klasördeki dosyalar.

## 6. İpuçları

* **Model:** Haiku en ucuzu ama çok adımlı CAD işlerinde zorlanabilir.
  Çizim işleri için **Ayarlar**'dan **Sonnet 5.5**'e geç, iş bitince Haiku'ya dön.
* **Ölçüleri net yaz:** "40x20x5 mm plaka, köşelerden 5 mm içeride 4 adet
  M3 (3.2 mm) delik, ön yüzey XY düzlemi."
* **Uzun işler:** Robot bir mesajda en fazla 60 araç adımı atar
  (`config.json` → `max_steps`). Durursa "devam et" yaz.
* **"Hep izin ver":** bu araç için bir daha sormaz, ama sadece uygulama
  açık kaldığı sürece geçerlidir.
* Maliyet: her istekte SolidWorks araç listesi de gönderiliyor. Bu
  önbelleğe alındığı için ucuz, ama kullanmadığın zamanlarda MCP'yi
  kapatabilirsin ("Açık" kutusu).
