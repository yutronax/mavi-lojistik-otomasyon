# DURUM — mavi-lojistik-otomasyon

Ortak hafıza (YZ akışı). İş başında oku; iş sonunda Görev panosu + Günlük güncelle.
Mimari özet: `artifacts/proje-anlama/mimari-ozet.md`

## Görev panosu

| Görev | Durum | Not |
|---|---|---|
| llm-toplu-istek: 5'li toplu istek + V4 çıktı + sağlayıcı yedek zinciri | COMMIT `aadada0` (dal feat/llm-toplu-istek, push yok) | Haiku yazdı (Codex kota dolu → 27.12; agy izin reddi). 3 inceleme + 3 düzeltme turu. Test 370 geçti / 31 taban hatası, yeni hata yok. `LLM_BATCH_ENABLED=false` varsayılan. Canlı deneme yapılmadı. |
| 31 önceden başarısız parser testi | COMMIT `7b13f52` | Hepsi ORTAM: pytest-asyncio yok, `@pytest.mark.asyncio` testler çalışmıyordu → `asyncio.run` sarmalayıcı (iddialar aynı). Tam takım 401 geçti (2 koşu). |
| Test takımı kapanışta asılı kalıyordu | COMMIT `0ddb47c` | Kök neden: testler OrchestratorSDK'yı kapatmıyordu, executor thread'leri save_results kilidinde bekliyordu. conftest.py autouse fixture ile çözüldü; kanca ortamında EXIT=0. Kancaya ayrıca 10 dk sınır + stdin kapalı eklendi |
| EVREN'i sağlayıcı zincirinin başına ekle | BEKLİYOR | Önce kullanıcı: CR→TL karşılığı + ticari kullanım izni (EVREN panel/destek); isim maskeleme kararı |
| `test_concurrent_requests_with_slow_client` flaky | BEKLİYOR | yük altında 3 sn zamanlama; son koşularda geçti |
| CI `pytest-asyncio` kuruyor; yerelde yok | BİLGİ | 31 "hata" yalnız yerel ortamdı; dönüştürülen testler iki ortamda da geçiyor |
| Test takımı izlenen veri dosyalarını değiştiriyor (data/*.json, basarisiz_gonderimler) | BEKLİYOR | her test sonrası `git restore` gerekiyor |
| `psutil` requirements.txt'de yok | BEKLİYOR | .venv'e elle kuruldu |
| Tekli yolda threading.Semaphore async içinde `with` ile (parse_async, _resolve_neighborhood_async) | BEKLİYOR | event loop'u blokluyor; toplu yolda düzeltildi |
| Gerçek saatlik/aylık ilan hacmini VPS loglarından ölç | BEKLİYOR | Maliyet hesapları 500 ilan/saat varsayımına dayanıyor |
| Elle işaretlenmiş doğru cevap seti (30 ilan) | BEKLİYOR | Şu an kıyas yalnız Gemini↔DeepSeek benzerliği |
| `data/ssh_config.json` herkese açık repoda izleniyor — içerik kontrolü | BEKLİYOR | Gizli bilgi riski |
| Global `web_tarama.py` REPO sabiti `cizgi-kilic` | BEKLİYOR | DeepWiki bu repo için yanlış repoyu tarıyor; repo DeepWiki'de indeksli değil |

## Kararlar

- 2026-12-24: DeepSeek bütçesi yok; hedef 500 ilan/saat (zirve). Çoklu ücretsiz Gemini hesabı ile kota artırma REDDEDİLDİ (Google APIs ToS 2(d) kota aşmayı yasaklıyor; ücretsiz katmanda veri eğitimde kullanılıyor — KVKK riski).
- 2026-12-24: Google Cloud 300$ deneme kredisi Gemini API/Vertex/MaaS'ı kapsamıyor, deneme hesabında GPU yok → kullanılmıyor.
- 2026-12-24: Toplu istek grubu 5 (15'li grup yanlış ID eşleşmesi üretti). Çıktı biçimi V4: uzun alan adları + `akil_yurutme` korunur (sevkiyattan önce) + boş alan yazılmaz + çıkış/varış il zorunlu ("bilinmiyor"). Kısa anahtarlı/muhakemesiz biçimler (V1-V3) kaliteyi 4-10 puan düşürdü.

- 2026-12-25 (finans, `artifacts/finans/`): USD/TRY ≈ 51,6. DeepSeek flash 5'li toplu: ilan başı 1,9–3,8 kuruş; aylık A (gerçek ~220 ham/gün) 57–114 TL, B (5x) 286–572 TL, C (500/saat zirve) 2.078–4.157 TL. Tekli istek ~3 kat pahalı. Önerilen bütçe A 250 / B 1.200 / C 8.500 TL; saatlik tavan A-B için 9 TL yeterli, C için 20 TL. Maliyet iş modelinde belirleyici kalem değil (Perplexity + ChatGPT; ChatGPT cevabı yarım kaldı). Qwen Flash intl ($0,05/$0,40) ve Gemini 2.5 Flash-Lite ($0,10/$0,40) daha ucuz ama KVKK/veri şartı doğrulanmalı.

- 2026-12-25 (gelir, `artifacts/finans/gelir-*.md`): Türk emsaller (kaynaklı): Yükbul nakliyeci ₺1.999/ay; NakliyeBul nakliyeci 499 TL/ay (yük sahibi ücretsiz, ek 10 iletişim 149 TL); TIRport nakliyeciye ücretsiz/%0 komisyon. İki model de öneriyor: önce ücretsiz borsa (likidite), sonra nakliyeci Premium 199-499 TL/ay (anlık yük alarmı, rota/dönüş yükü). Sabit gider ~400-4.000 TL/ay → başabaş 2-22 abone. LLM gelirin <%1-4'ü. EN BÜYÜK RİSK: WhatsApp şartları otomatik veri toplamayı yasaklıyor + KVKK (telefon/isim yayını için hukuki dayanak/açık rıza) — iki model de teyit etti; avukat görüşü gerekli.

- 2026-12-27 (hukuk ön araştırma, `artifacts/hukuk/`; hukuki tavsiye değil): Mevcut grup okuma (Baileys/Whapi) iki modelde de YÜKSEK RİSK — WhatsApp ToS otomatik erişim/scraping yasağı, hesap yasaklanabilir; Groups API yalnız OBA işletmenin kendi gruplarını yönetmesi için, başkasının grubunu okuma yolu yok (DOĞRULANMADI). KVKK: alenileştirilmiş veri amaç dışı kullanılamaz (Kurul yaptırımı, ikincil kaynak); yurt dışı aktarımda açık rıza yolu 1.9.2024'te bitti → standart sözleşme + 5 iş günü bildirim; VERBİS <50 çalışan ve <100 M TL bilanço muaf. 2026 cezaları: Kurul kararına aykırılık 427.263–17.092.242 TL. Önerilen: (1) telefon/adı LLM'e göndermeden yerelde çıkar, (2) telefon yayınını bırak → platform içi aracılı iletişim, (3) orta vadede ilan sahibi Cloud API numarasına/forma kendisi gönderir + açık rıza. Avukat soruları `artifacts/hukuk/perplexity-cevap.md` §5. ChatGPT cevabı yarım kaldı.

- 2026-12-27: Telefon maskeleme (Codex; `artifacts/telefon-maske/`). İlan metnindeki telefonlar LLM'e `[TELn]` olarak gider, ürün çıktısında aynen kalır; `LLM_MASK_PHONES` varsayılan true. Gönderen numarası zaten LLM'e gitmiyordu. KARAR (kullanıcı): genişletilmiş TR telefon tanıma (sabit hat, 444, +90/0090, ayraçsız) bayraktan bağımsız her zaman geçerli — çöp filtresi ve varsayılan telefon da bundan etkilenir. İsimler hâlâ maskesiz → ayrı karar.
- 2026-12-27: EVREN (TÜBİTAK SSYZ) değerlendirmesi: şartlar "tüm işlemler Türkiye'de, yurt dışına aktarım yok, izinsiz eğitimde kullanılmaz" diyor → KVKK md.9 sorunu çözülür; ama 4/g "API'ye kişisel veri gönderilmez" → maskeleme şart. deepseek-v4.1-flash 0,567/2,268 CR per 1M (CR'nin TL karşılığı ve ticari kullanım izni DOĞRULANMADI). Kota 25M token/gün yeter.

## Ölçümler (artifacts/)

- `olcum/olcum-sonuc.md`: birebir tekrar %8-28, çöp %7-12, kuralla çözülebilir %38 (kesinlik %93). 500 ham ilan → ~206-244 LLM ilanı/saat.
- `dogruluk/sonuc2.md`: 5'li toplu, 0 yanlış ID; toplu Gemini↔DeepSeek alan uyuşması %69,7 ≈ tekli %70,4.
- `onbellek/sonuc.md`: istem önbelleği tekli %69 / 5'li %31; maliyetin ~%70'i çıktı. Projede parse sonuç önbelleği yok (`_save_cache` yalnız mahalle).
- `kalite/sonuc_v4.md`: V4 alan uyuşması tekli 81,0 (taban 80,8), DS 69,5 (taban 69,7); çıktı token −%28; gecikme 7→4 sn.

## Günlük

- 2026-12-24: GitHub reposu yeni klasöre klonlandı (eski `maviLojistik` klasörü GitHub ile ortak geçmişe sahip değildi). `.env` kopyalandı. Proje anlama + LLM maliyet araştırması (Perplexity) + ölçüm/doğruluk/kalite testleri (Haiku). Repo YZ akışına bağlandı (`.yz-araclar.json`, `araclar/hooks/proje-pre-commit`, `DURUM.md`).
- 2026-12-24/25: llm-toplu-istek kodu (Haiku): `parse_batch_async`, MicroBatcher, DeepSeek→Gemini→GLM zinciri, V4 çıktı, 35 test. İnceleme engelleri düzeltildi: kesilen çağrı harcaması, her denemede limit kontrolü, katı ID doğrulama, kapanışta flush, iptal güvenli semafor, NaN/inf pencere, iptalde rezervasyon serbest bırakma. DeepSeek URL "Markdown" bulgusu yanlış alarm. Web köprüsü (AI Studio/Gemini/Manus/ChatGPT) sık takıldı.
- 2026-12-25: 31 eski başarısız test düzeltildi (hepsi async işaret/ortam sorunu). Tam takım 401 geçti / 0 başarısız (2 koşu).
- 2026-12-25: Dal `feat/llm-toplu-istek` (push yok): `7b13f52` test async, `aadada0` toplu istek, `0ddb47c` orkestratör kapanış fixture'ı, + YZ akışı commit'i. Asılı kapanış kök nedeni düzeltildi.
