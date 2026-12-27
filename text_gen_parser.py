#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
STANDALONE TEXT GENERATION PARSER
Asynchronous and Parallel implementation using Groq (Llama 3.1)
Optimized with Concurrency Control (Semaphore) to prevent Rate Limits.
"""

import sys
import os
import json
import re
import logging
import asyncio
import threading
import time
import random
import hashlib
from typing import List, Dict, Any
from datetime import datetime

from src.utils.file_operations import save_json_safe, load_json_safe
from src.services.persistence_manager import persistence_manager
from src.utils.api_key_manager import get_default_manager
from src.utils.phone_utils import PHONE_PATTERN, mask_phones, normalize_phone, unmask

# Logging setup
logger = logging.getLogger(__name__)

# Fix Windows encoding
if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except AttributeError:
        pass

sys.path.insert(0, os.getcwd())

from dotenv import load_dotenv
load_dotenv()

from groq import AsyncGroq, Groq
from openai import AsyncOpenAI
from google import genai as google_genai

# Import validators
from src.utils.vehicle_type_matcher import VehicleTypeMatcher
from src.utils.city_district_validator import CityDistrictValidator

# Hourly Spend Cap Implementation (AC-2, AC-4, AC-5, AC-6)
_hourly_lock = threading.Lock()
_current_hour_key = None
_current_hour_cost_try = 0.0
_current_hour_reserved_try = 0.0

# Reservation: Estimated cost per API call (DeepSeek avg: ~5000 input + 2000 output tokens)
# Cost = (5000 * 0.27/1M + 2000 * 1.10/1M) USD * 48.5 TL/USD ≈ 0.17 TL
# Conservative upper bound to account for larger messages: 0.25 TL per call
ESTIMATED_COST_PER_CALL_TRY = 0.25

def _get_current_hour_key() -> str:
    """Returns current hour as YYYY-MM-DD-HH format."""
    return datetime.now().strftime('%Y-%m-%d-%H')

def _init_hourly_counter_from_file():
    """Restart-kurtarma: process başlangıcında bir kez, mevcut saatin geçmiş harcamasını dosyadan topla."""
    global _current_hour_key, _current_hour_cost_try

    # Dosya henüz yok (ilk kurulum veya bu saatte henüz harcama kaydı yok)
    spend_file = os.path.join(os.getcwd(), 'data', 'ai_spend_history.json')
    hour_key = _get_current_hour_key()

    if not os.path.exists(spend_file):
        # Dosya yoksa cost sıfırda kalır (zaten modül seviyesinde 0.0 başlatılmış), sadece hour_key set edilir
        _current_hour_key = hour_key
        return

    # Production mode: dosyadan oku ve cost'ı load et
    total = 0.0
    try:
        history = load_json_safe(spend_file, default=[])
        for entry in history:
            ts = entry.get('timestamp', '')
            try:
                entry_hour_key = datetime.fromisoformat(ts).strftime('%Y-%m-%d-%H')
            except (ValueError, TypeError):
                continue
            if entry_hour_key == hour_key:
                total += entry.get('cost_try', 0.0)
    except Exception as e:
        logger.error(f"Saatlik harcama sayacı ilklendirme hatası (fail-open): {e}")
        total = 0.0
    _current_hour_key = hour_key
    _current_hour_cost_try = total

def is_hourly_cap_exceeded() -> bool:
    """AC-1,2,4,5,6: Saatlik AI harcaması atomik "kontrol+rezerve" ile race condition'ı önler. Fail-open: hata durumunda False döner."""
    global _current_hour_key, _current_hour_cost_try, _current_hour_reserved_try
    try:
        if _current_hour_key is None:
            _init_hourly_counter_from_file()
        with _hourly_lock:
            cap = float(os.getenv('AI_HOURLY_SPEND_CAP_TRY', '9'))
            hour_key = _get_current_hour_key()

            # AC-4: Saat değişimi kontrolü — fresh session veya saat değişimi ise sıfırla
            # Reset tetiklenen bu çağrı için, erken dönüş yap (yeni saate hoş geldin, reserv yapma)
            if not _current_hour_key or _current_hour_key != hour_key:
                _current_hour_key = hour_key
                _current_hour_cost_try = 0.0
                _current_hour_reserved_try = 0.0
                return False  # AC-4: Yeni saate hoş geldin, bu çağrı reserv yapmadan pas geç

            # AC-1,AC-6: Atomik kontrol+rezerve: eğer toplam (cost + reserved) kapı AŞMIŞ ise True döndür
            # AC-6: > kullan, >= değil — eşiğe TAM ulaşan mesaj engellenmemeli
            # Aksi halde bu çağrı için bir rezervasyon ekle ve False döndür
            if _current_hour_cost_try + _current_hour_reserved_try > cap:
                # Kapı aşmış, şu mesaj için rezervasyon yapmadan engelleyelim
                return True

            # Kapı altında: bu mesaj için tahmini maliyeti sayaca ekle (rezervasyon)
            _current_hour_reserved_try += ESTIMATED_COST_PER_CALL_TRY
            return False
    except Exception as e:
        logger.error(f"Saatlik limit kontrolü hatası (fail-open, limit yokmuş gibi devam): {e}")
        return False

def release_hourly_reservation():
    """AC-3: AI çağrısı başarısız olursa (hata/timeout), rezerve edilen tahmini maliyeti geri al."""
    global _current_hour_reserved_try
    try:
        with _hourly_lock:
            _current_hour_reserved_try = max(0.0, _current_hour_reserved_try - ESTIMATED_COST_PER_CALL_TRY)
    except Exception as e:
        logger.error(f"Saatlik rezervasyon geri alma hatası: {e}")
        pass

# Tekli ve toplu yol ortak istem parçaları (text_gen_parser: parse_async / parse_batch_async)
SYSTEM_PROMPT_TR = """You are a Turkish logistics parsing expert. Output ONLY valid JSON.
LOGISTICS ABBREVIATIONS & RULES:
- "İ." or "İZM" followed by "KEMALPAŞA" ALWAYS means "İZMİR / KEMALPAŞA".
- "K.PAŞA" or "K. PASA" usually means "KEMALPAŞA".
- EXTREME PRIORITY: If "BURSA" is mentioned anywhere in the message, "KEMALPAŞA" or "K.PAŞA" MUST be extracted as "BURSA / MUSTAFAKEMALPAŞA". DO NOT extract it as İzmir if Bursa is present.
- "İST" = İSTANBUL, "İZM" = İZMİR, "ANK" = ANKARA, "KOC" = KOCAELİ.
- "M." followed by "YATAĞAN" means "MUĞLA / YATAĞAN".
- "DİLOVASI" is a district in KOCAELİ.
- "GEBZE" is a district in KOCAELİ.
- "X'TEN Y'YE" or "X - Y" patterns: X is ORIGIN, Y is DESTINATION.

VALID TURKISH CITIES: ADANA, ADIYAMAN, AFYONKARAHİSAR, AĞRI, AKSARAY, AMASYA, ANKARA, ANTALYA, ARDAHAN, ARTVİN, AYDIN, BALIKESİR, BARTIN, BATMAN, BAYBURT, BİLECİK, BİNGÖL, BİTLİS, BOLU, BURDUR, BURSA, ÇANAKKALE, ÇANKIRI, ÇORUM, DENİZLİ, DİYARBAKIR, DÜZCE, EDİRNE, ELAZIĞ, ERZİNCAN, ERZURUM, ESKİŞEHİR, GAZİANTEP, GİRESUN, GÜMÜŞHANE, HAKKARİ, HATAY, IĞDIR, ISPARTA, MERSİN, İSTANBUL, İZMİR, KAHRAMANMARAŞ, KARABÜK, KARAMAN, KARS, KASTAMONU, KAYSERİ, KIRIKKALE, KIRKLARELİ, KIRŞEHİR, KİLİS, KOCAELİ, KONYA, KÜTAHYA, MALATYA, MANİSA, MARDİN, MUĞLA, MUŞ, NEVŞEHİR, NİĞDE, ORDU, OSMANİYE, RİZE, SAKARYA, SAMSUN, SİİRT, SİNOP, SİVAS, ŞANLIURFA, ŞIRNAK, TEKİRDAĞ, TOKAT, TRABZON, TUNCELİ, UŞAK, VAN, YALOVA, YOZGAT, ZONGULDAK."""

EXTRACTION_RULES_TR = """EXTRACTION & LOGIC RULES:
5. GLOBAL ORIGIN (HEADER-BASED): If a line contains "LOCATION YÜKLER", "LOCATION YÜKLER:", "LOCATION ÇIKIŞLI", "LOCATION YÜKLEME" or similar, that LOCATION is ALWAYS the ORIGIN (nereden) for ALL subsequent locations until a '---' separator or a new header appears. Words like "ORGANİZE", "ERCİYES", "HAL" are qualifiers (industrial zone, market area), NOT locations.
6. VERTICAL LISTS (MANY-TO-ONE): In a vertical list following an origin header, EVERY line between the header and the next '---' separator is a DESTINATION (nereye) from that header's origin. Even if a line contains a city name like "ORDU merkez" or "Amasya merkez", it is still a DESTINATION, not a new origin. The header is ALWAYS the start, the list items are ALWAYS the ends.
7. MULTI-DESTINATION (X NOKTA): Expressions like "ADANA 3 NOKTA" or "İZMİR 2 NOKTA" indicate that the location mentioned (ADANA, İZMİR) is the DESTINATION.
8. PLUS SIGN IN LIST: If a line in a vertical list is "DÜZCE + İSTANBUL" or "Akhisar + Saruhanlı", it means two separate destinations.
9. VERTICAL LIST RESET (STRICT): If a line contains "ÇIKIŞLI", "YÜKLEME", "KALKIŞ", "YÜKLER", "YÜKLER:" or if a "---" separator appears, the previous global origin is RESET. The NEW location on that line becomes the global origin. EVERY section separated by '---' is INDEPENDENT — origins NEVER carry across '---'.
10. NO CHAINING (ABSOLUTE RULE): In a vertical list under "ORIGIN YÜKLER:", each item is a destination FROM that origin. NEVER create routes from one list item to the next. If the header is "ANKARA YÜKLER:" and items are "Sakarya Ferizli", "İstanbul Tuzla", "İzmir Dikili", the routes are: ANKARA->SAKARYA/FERİZLİ, ANKARA->İSTANBUL/TUZLA, ANKARA->İZMİR/DİKİLİ. NEVER Ferizli->Tuzla or Tuzla->İzmir.
11. MANY-TO-MANY COMBINATIONS: If a message says "X ve Y'den -> A ve B'ye", you MUST create 4 routes: (X->A), (X->B), (Y->A), (Y->B). Combinations are mandatory.
12. MULTI-ROUTE SYMBOLS: 
   - "X'den Y ve Z'ye" = (X->Y) and (X->Z). 
   - "X + Y + Z -> A" or "X/Y/Z -> A" = (X->A), (Y->A), (Z->A).
13. IGNORE NUMBERS IN LISTS (STRICT): If a location is followed by a number (e.g., "KONYA 400+", "BOZKIR 700", "2 ARAÇ"), that number is a price or quantity. It is NOT a district. Use "MERKEZ" as district if no real district name is found.
14. COMPANY NAME: Extract company/person into "isim".
15. NO GUESSING: If a district is not explicitly mentioned, use "MERKEZ". Do NOT use "MALTEPE" or others as default.
16. ISTANBUL DISTRICTS: If you see "AVR", set nereye_ilce="AVR". If you see "AND", set nereye_ilce="AND".
17. GLOBAL DESTINATION: If a message says "X VARIŞLI" at the top, X is the DESTINATION for all origins listed below.
18. PRICE RULE: ALWAYS set "fiyat" to "SORUNUZ" regardless of any numbers in the message.
19. NO HALLUCINATION (CRITICAL): If you cannot find a valid origin or destination, do NOT guess. Return an empty list "routes": [] instead of inventing locations like İstanbul or others.
20. VEHICLE COUNT: "3. Araç Lazım" or "2 Araç" means a single shipment with that quantity. NEVER create multiple duplicate routes because of a vehicle count.
21. "MERKEZ" KEYWORD: When a list item says "Ordu merkez" or "Sivas merkez", "merkez" means the city center district. The city name IS the destination city, and district is "MERKEZ". It does NOT mean a new origin.

EXAMPLE OF MULTI-SECTION MESSAGE (MOST COMMON FORMAT):
Message:
BURSA YÜKLER:
Adana merkez
Mersin Tarsus
13.60 Tır
---
KONYA KARATAY YÜKLER:
İzmir Aliağa
Manisa Akhisar
---
SAMSUN YÜKLER:
Ankara merkez
Expected Logic:
- Section 1 (Origin=BURSA/MERKEZ): BURSA -> ADANA/MERKEZ, BURSA -> MERSİN/TARSUS
- Section 2 (Origin=KONYA/KARATAY): KONYA/KARATAY -> İZMİR/ALİAĞA, KONYA/KARATAY -> MANİSA/AKHİSAR
- Section 3 (Origin=SAMSUN/MERKEZ): SAMSUN -> ANKARA/MERKEZ
CRITICAL: Tarsus->Aliağa is WRONG (chaining). Each section is independent!

EXAMPLE OF VERTICAL LIST RESET:
Message:
İZMİR ÇIKIŞLI
MANİSA
---
BALIKESİR ÇIKIŞLI
İSTANBUL
Expected Logic:
- Route 1: İZMİR -> MANİSA
- Route 2: BALIKESİR -> İSTANBUL (Reset worked!)

EXAMPLE OF MANY-TO-MANY:
Message: "İzmir ve Aydın'dan -> İstanbul ve Ankara'ya"
Expected Routes: (İzmir->İstanbul), (İzmir->Ankara), (Aydın->İstanbul), (Aydın->Ankara)

EXAMPLE OF VERTICAL LIST WITH NUMBERS:
Message:
AKSARAY AK ALÇIDAN YÜKLER
KONYA 400+
ÇUMRA 400+
Expected Logic:
- Origin: AKSARAY
- Route 1: AKSARAY -> KONYA (MERKEZ)
- Route 2: AKSARAY -> ÇUMRA (KONYA)"""


# ---------------- TOPLU (5'li grup) YOL SABİTLERİ ----------------
BATCH_MAX_ITEMS = 5          # Kalite testi: 5'li grupta yanlış ID yok, 15'li grupta var -> üst sınır 5
BATCH_MAX_TOKENS = 4000
PROVIDER_MAX_ATTEMPTS = 3    # Sağlayıcı başına en çok deneme (SDK iç retry'ı kapalı: max_retries=0)
GLM_DEFAULT_BASE_URL = "https://open.bigmodel.cn/api/paas/v4/"
GLM_DEFAULT_MODEL = "glm-4-flash"
GEMINI_BATCH_MODEL = "gemini-flash-lite-latest"
# Tekli çıktıdaki sevkiyat anahtarlarıyla birebir aynı (uzun adlar)
BATCH_ROUTE_KEYS = ["nereden_il", "nereden_ilce", "nereye_il", "nereye_ilce", "type", "isim"]
BATCH_REQUIRED_KEYS = ("nereden_il", "nereye_il")

TOPLU_HEADER_TR = """Aşağıda [ID:n] etiketli birden çok BAĞIMSIZ lojistik ilanı var. Her ilan için AYRI bir nesne üret.
Her ID yalnız kendi metnine dayanır; başka ilanın telefon, güzergâh, tonaj veya fiyatını aktarma.
Harici ID üretme; yalnız verilen [ID:n] etiketlerini kullan. Her ID tam bir kez yer almalı; hiçbir ID atlanmamalı.
Bilgi yoksa o alanı hiç yazma (null, boş metin veya boş liste yazma). Kurallar her ilana tek tek uygulanır.
"""

TOPLU_OUTPUT_TR = """
ÇIKTI BİÇİMİ (YALNIZ JSON, başka metin yok):
{"items": [{"id": "<etiket numarası>", "akil_yurutme": "<kısa muhakeme>", "shipments": [{"nereden_il": "...", "nereden_ilce": "...", "nereye_il": "...", "nereye_ilce": "...", "type": "...", "isim": "..."}]}]}
- "akil_yurutme" her öğede shipments'ten ÖNCE gelir.
- Her shipment'ta nereden_il ve nereye_il zorunludur; ilanda il gerçekten yoksa "bilinmiyor" yaz.
- Bilinmeyen alanı hiç yazma; null üretme.
- İlanda sevkiyat yoksa "shipments": [] (geçerli sonuçtur).
"""


def _batch_response_schema(n):
    """Gemini response_schema: id enum 1..n, shipments zorunlu."""
    ids = [str(k) for k in range(1, n + 1)]
    route = {"type": "OBJECT",
             "properties": {k: {"type": "STRING", "nullable": True} for k in BATCH_ROUTE_KEYS},
             "required": list(BATCH_REQUIRED_KEYS)}
    item = {"type": "OBJECT",
            "properties": {"id": {"type": "STRING", "enum": ids},
                           "akil_yurutme": {"type": "STRING"},
                           "shipments": {"type": "ARRAY", "items": route}},
            "required": ["id", "shipments"]}
    return {"type": "OBJECT", "properties": {"items": {"type": "ARRAY", "items": item}},
            "required": ["items"]}


def _batch_error_info(exc):
    """(yeniden denenebilir mi, Retry-After saniye) — 429, 5xx, timeout yeniden denenir."""
    code = getattr(exc, 'status_code', None)
    if code is None:
        code = getattr(exc, 'code', None)
    response = getattr(exc, 'response', None)
    if code is None and response is not None:
        code = getattr(response, 'status_code', None)
    retry_after = None
    try:
        raw = response.headers.get('retry-after') if response is not None else None
        if raw:
            retry_after = min(60.0, float(raw))
    except Exception:
        retry_after = None
    text = str(exc)
    if not isinstance(code, int):
        m = re.search(r'\b(429|5\d\d)\b', text)
        code = int(m.group(1)) if m else None
    name = type(exc).__name__.lower()
    timeout = isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or 'timeout' in name or 'timed out' in text.lower()
    retryable = timeout or code == 429 or (isinstance(code, int) and code >= 500)
    return retryable, retry_after


class _BatchCapExceeded(Exception):
    """Saatlik harcama limiti aşıldı: toplu sağlayıcı zinciri durdurulur."""


def _decode_batch_response(text, n):
    """Toplu yanıtı çözer. Dönüş: ({pozisyon(1..n): [route, ...]}, [sorunlu pozisyonlar]).
    Bozuk JSON -> ValueError. Mükerrer/aralık dışı/eksik ID, zorunlu alan eksik veya
    Kiril yazım sorunlu sayılır (o ilan tekli yolla yeniden işlenir). Boş shipments geçerli."""
    try:
        obj = json.loads(text)
    except (TypeError, ValueError) as e:
        raise ValueError(f"batch JSON parse hatası: {e}")
    items = obj.get('items') if isinstance(obj, dict) else None
    if not isinstance(items, list):
        raise ValueError("batch yanıtında 'items' listesi yok")

    cyrillic = re.compile(r'[Ѐ-ӿ]')
    good, bad, seen = {}, set(), set()
    for it in items:
        if not isinstance(it, dict):
            continue
        raw_id = it.get('id')
        if isinstance(raw_id, int) and not isinstance(raw_id, bool):
            k = raw_id
        elif isinstance(raw_id, str) and re.fullmatch(r'[0-9]+', raw_id):
            k = int(raw_id)
        else:
            k = None  # tam sayı ya da yalnız rakamlardan oluşan string değilse geçersiz
        if k is None or not (1 <= k <= n):
            continue  # aralık dışı ID: yok say (eksik sayılacak)
        if k in seen:
            bad.add(k)  # mükerrer ID: iki kaydı da güvenilmez say
            good.pop(k, None)
            continue
        seen.add(k)
        shipments = it.get('shipments')
        if not isinstance(shipments, list):
            bad.add(k)
            continue
        routes, item_bad = [], False
        for s in shipments:
            if not isinstance(s, dict):
                item_bad = True
                break
            d = {}
            for key in BATCH_ROUTE_KEYS:
                if key not in s:
                    d[key] = None
                    continue
                v = s.get(key)
                v = None if v is None else str(v).strip()
                if v is not None and v.lower() == 'bilinmiyor':
                    v = None
                if v == '':
                    v = None
                d[key] = v
            if any(s.get(req) is None or str(s.get(req)).strip() == '' for req in BATCH_REQUIRED_KEYS):
                item_bad = True
                break
            if cyrillic.search(str(d.get('nereden_il') or '')) or cyrillic.search(str(d.get('nereye_il') or '')):
                item_bad = True
                break
            routes.append(d)
        if item_bad:
            bad.add(k)
        else:
            good[k] = routes

    missing = [k for k in range(1, n + 1) if k not in seen]
    bad.update(missing)
    bad.update(k for k in list(good) if k in bad)
    for k in list(good):
        if k in bad:
            good.pop(k, None)
    return good, sorted(bad)


class TextGenParser:
    """Async/Parallel Groq (Llama 3.1) based parser with Traffic Control."""
    
    def __init__(self, api_key=None, max_concurrent=1):
        # Initialize API Key Manager for rotation
        self.key_manager = get_default_manager(os.getcwd())
        self.key_manager.load_keys()
        
        # Initialize validators
        self.vehicle_matcher = VehicleTypeMatcher()
        self.city_validator = CityDistrictValidator()
        
        # Traffic Control: Limit concurrent API calls to stay within TPM/RPM limits
        # Using threading.Semaphore because we use ThreadPoolExecutor in Orchestrator
        self.semaphore = threading.Semaphore(max_concurrent)
        
        # Models: DeepSeek primary, Groq fallback
        # DÜZELTME (2026-09-02): Pro model fallback zincirinden kaldırıldı
        # (maliyet nedeniyle). Artık sadece flash + Groq zinciri kullanılıyor.
        self.model_robust = 'deepseek-v4-flash'  # DeepSeek birincil (ucuz, günlük limitsiz)
        self.model_deepseek = 'deepseek-v4-flash'  # Legacy reference
        self.model_gemini = 'deepseek-v4-flash'  # Legacy reference
        self.model_fast = 'openai/gpt-oss-20b'  # Groq primary model
        self.fallback_models = []  # Pro model kaldırıldı (maliyet), sadece flash + Groq fallback zinciri kaldı
        
        # NEIGHBORHOOD CACHE
        self.neighborhood_cache = {}
        self._load_cache()

    def _get_async_client(self):
        """Returns an AsyncGroq client with a rotated API key from the groq pool."""
        api_key = self.key_manager.get_active_key(key_type='groq')
        return AsyncGroq(api_key=api_key)

    def _get_deepseek_client(self):
        """Returns an AsyncOpenAI client for DeepSeek."""
        api_key = os.getenv("DEEPSEEK_API_KEY")
        if not api_key:
            api_key = self.key_manager.get_active_key()
        return AsyncOpenAI(api_key=api_key, base_url="https://api.deepseek.com")

    def _get_gemini_client(self):
        """Returns a modern Gemini client with explicit key."""
        # Force remove GOOGLE_API_KEY from env to prevent confusion if it's set to a Groq key
        if "GOOGLE_API_KEY" in os.environ and os.environ["GOOGLE_API_KEY"].startswith('gsk_'):
            del os.environ["GOOGLE_API_KEY"]
            
        # Re-read from env to be safe against accidental overwrites
        load_dotenv(override=True)
        api_key = os.getenv("GEMINI_API_KEY")
        
        if not api_key or not api_key.startswith('AIza'):
            logger.error("❌ GEMINI_API_KEY is missing or invalid in .env")
            raise ValueError("Invalid Gemini API Key")
            
        return google_genai.Client(api_key=api_key)

    def _track_spend(self, model_name: str, input_tokens: int, output_tokens: int):
        """Estimates, logs and persists spending based on model prices. AC-2,4,5: Reservation resolution + fail-open."""
        try:
            cost = 0.0
            if "deepseek" in model_name:
                cost = (input_tokens * 0.27 / 1_000_000) + (output_tokens * 1.10 / 1_000_000)
            elif "glm" in model_name:
                # GLM-4-Flash tahmini fiyat (kur/fiyat değişebilir): $0.10 / 1M girdi+çıktı
                cost = (input_tokens * 0.10 / 1_000_000) + (output_tokens * 0.10 / 1_000_000)
            elif "flash" in model_name:
                # $0.075 / 1M input, $0.30 / 1M output (Gemini Flash)
                cost = (input_tokens * 0.075 / 1_000_000) + (output_tokens * 0.30 / 1_000_000)
            elif "gpt-oss-20b" in model_name:
                # Groq OpenAI GPT-OSS 20B: $0.075/$0.30 per 1M (estimated cost tracking)
                cost = (input_tokens * 0.075 / 1_000_000) + (output_tokens * 0.30 / 1_000_000)
            elif "llama-3.3-70b" in model_name:
                cost = (input_tokens * 0.59 / 1_000_000) + (output_tokens * 0.79 / 1_000_000)

            # AC-2: Rezervasyon çözme — model bilinsin/bilinmesin, HER ZAMAN çalışır
            global _current_hour_key, _current_hour_cost_try, _current_hour_reserved_try
            with _hourly_lock:
                hour_key = _get_current_hour_key()
                if _current_hour_key != hour_key:
                    # AC-4: saat değişti, pencere kayar, her iki sayaç sıfırlanır
                    _current_hour_key = hour_key
                    _current_hour_cost_try = 0.0
                    _current_hour_reserved_try = 0.0

                # AC-2: Rezervasyon çözme — gerçek maliyeti eklenmeden önce, ön tahmini azalt
                _current_hour_reserved_try = max(0.0, _current_hour_reserved_try - ESTIMATED_COST_PER_CALL_TRY)
                # Gerçek maliyeti sayaca ekle (sadece cost > 0 ise)
                if cost > 0:
                    cost_try = cost * 48.5  # Approx 48.5 TL per USD
                    _current_hour_cost_try += cost_try

            if cost > 0:
                cost_try = cost * 48.5  # Approx 48.5 TL per USD

                # Detect provider from model name
                if "deepseek" in model_name:
                    provider = "deepseek"
                elif "glm" in model_name:
                    provider = "glm"
                elif "gemini" in model_name:
                    provider = "gemini"
                else:
                    provider = "groq"

                # Persist spend data
                spend_file = os.path.join(os.getcwd(), 'data', 'ai_spend_history.json')
                history = load_json_safe(spend_file, default=[])
                entry = {
                    "timestamp": datetime.now().isoformat(),
                    "model": model_name,
                    "provider": provider,
                    "input": input_tokens,
                    "output": output_tokens,
                    "cost_usd": cost,
                    "cost_try": cost_try
                }
                history.append(entry)
                save_json_safe(spend_file, history)

                logger.info(f"💰 SPEND TRACKER [{provider}][{model_name}]: ${cost:.6f} (~{cost_try:.4f} TL)")
                print(f"💰 [AI COST]: ${cost:.6f} (~{cost_try:.4f} TL) | Provider: {provider} | Total Entries: {len(history)}")
        except Exception as e:
            # AC-5: Fail-open — tracking hatası, sistem bozulmasın
            logger.error(f"_track_spend() hatası (fail-open, harcama takibi atlanıyor): {e}")
            pass

    def _get_client(self):
        """Synchronous client for legacy methods."""
        api_key = self.key_manager.get_active_key()
        return Groq(api_key=api_key)

    def _load_cache(self):
        cache_path = os.path.join(os.getcwd(), 'data', 'neighborhood_cache.json')
        self.neighborhood_cache = load_json_safe(cache_path, default={})

    def _save_cache(self):
        cache_path = os.path.join(os.getcwd(), 'data', 'neighborhood_cache.json')
        persistence_manager.queue_write(cache_path, self.neighborhood_cache)

    async def _extract_locations_stage1_async(self, message: str) -> str:
        """
        Stage 1 (Legacy): Fast extraction of just origins and destinations.
        NOTE: This method is no longer called from parse_async() as of AC-1 (Stage merge).
        Kept for backward compatibility and test compatibility.
        Returns empty string (not used).
        """
        return ""

    def _get_model_for_message(self, message: str) -> str:
        """Determines which model to use. Primary: Groq (Llama)."""
        return 'openai/gpt-oss-20b'  # Groq primary model

    def _tag_cities(self, text: str) -> str:
        """Finds all Turkish cities and tags them like [CITY] using safe regex replace."""
        if not text: return ""

        # --- BLACKLIST TRAP (Do not even try to validate these as locations) ---
        forbidden = ["HAFİF", "MADEN", "MERMER", "SOĞAN", "DEMİR", "KÖMÜR", "KARTON",
                     "SUNTA", "BRANDA", "NAKLİYE", "NAK", "LOJİSTİK",
                     "OLUR", "ÖLÜR", "GÜNÜ", "SAAT", "PARÇA", "PARCA"]
        
        # Standard Cities
        cities = ["ADANA", "ADIYAMAN", "AFYON", "AFYONKARAHİSAR", "AĞRI", "AKSARAY", "AMASYA", "ANKARA", "ANTALYA", "ARDAHAN", "ARTVİN", "AYDIN", "BALIKESİR", "BARTIN", "BATMAN", "BAYBURT", "BİLECİK", "BİNGÖL", "BİTLİS", "BOLU", "BURDUR", "BURSA", "ÇANAKKALE", "ÇANKIRI", "ÇORUM", "DENİZLİ", "DİYARBAKIR", "DÜZCE", "EDİRNE", "ELAZIĞ", "ERZİNCAN", "ERZURUM", "ESKİŞEHİR", "GAZİANTEP", "GİRESUN", "GÜMÜŞHANE", "HAKKARİ", "HATAY", "IĞDIR", "ISPARTA", "MERSİN", "İÇEL", "İSTANBUL", "İZMİR", "KAHRAMANMARAŞ", "KARABÜK", "KARAMAN", "KARS", "KASTAMONU", "KAYSERİ", "KIRIKKALE", "KIRKLARELİ", "KIRŞEHİR", "KİLİS", "KOCAELİ", "KONYA", "KÜTAHYA", "MALATYA", "MANİSA", "MARDİN", "MUĞLA", "MUŞ", "NEVŞEHİR", "NİĞDE", "ORDU", "OSMANİYE", "RİZE", "SAKARYA", "SAMSUN", "SİİRT", "SİNOP", "SİVAS", "ŞANLIURFA", "ŞIRNAK", "TEKİRDAĞ", "TOKAT", "TRABZON", "TUNCELİ", "UŞAK", "VAN", "YALOVA", "YOZGAT", "ZONGULDAK"]
        
        # Add Common Aliases & Major Logistics Hubs (Districts that act like Cities in logistics)
        aliases = ["ANTEP", "MARAŞ", "URFA", "GANTEP", "KMARAŞ", "ŞURFA"]
        hubs = ["ALİAĞA", "KIZILTEPE", "GEBZE", "ÇORLU", "İNEGÖL", "İSKENDERUN", "ÇERKEZKÖY", "SİLİVRİ", "TUZLA", "DİLOVASI", "KEMALPAŞA", "MUSTAFAKEMALPAŞA"]
        
        all_locs = list(set(cities + aliases + hubs))
        all_locs.sort(key=len, reverse=True)
        
        tagged_text = text
        for loc in all_locs:
            # Safe regex for each loc: Case insensitive, Word boundary
            pattern = rf'\b{re.escape(loc)}\b'
            # Check if already tagged to avoid [[CITY]]
            if f"[{loc}]" in tagged_text.upper(): continue
            
            tagged_text = re.sub(pattern, lambda m: f"[{m.group(0).upper()}]", tagged_text, flags=re.IGNORECASE)
            
        return tagged_text

    def _clean_message(self, text: str) -> str:
        """Removes sticky emojis and normalizes text for better parsing."""
        if not text: return ""
        
        # --- STEP 0: Detect repeated emoji chains as shipment separators ---
        text = re.sub(r'([\U0001F300-\U0001FFFF])\1{2,}', '\n---\n', text)

        # Remove distracting characters that confuse the AI's structure analysis
        text = text.replace('"', '').replace('!', '').replace('*', '')
        
        # Common logistics symbols to remove if they are at the start of a line (Bullet points)
        # Includes stars, arrows, pins, dots etc.
        text = re.sub(r'^\s*[*📍•●▪▫]\s*', '', text, flags=re.MULTILINE)

        # SECTION SEPARATORS: ⬇️/⬆️ arrows indicate section boundaries between origin groups
        # Must be AFTER bullet cleanup to prevent --- from being eaten
        text = text.replace('⬇️', '\n---\n').replace('⬇', '\n---\n')
        text = text.replace('⬆️', '\n---\n').replace('⬆', '\n---\n')
        
        # Normalize Arrows in the middle of text
        text = text.replace('👉', ' -> ').replace('➡️', ' -> ').replace('👉🏻', ' -> ')
        text = text.replace(' • ', ' -> ').replace('•', ' -> ')
        
        # CRITICAL: If a line starts with an arrow "-> LOCATION", it's just a bullet point.
        # Remove arrows at the start of lines to prevent "X -> Y" confusion where X is missing.
        text = re.sub(r'^\s*->\s*', '', text, flags=re.MULTILINE)
        text = re.sub(r'^\s*=>\s*', '', text, flags=re.MULTILINE)

        # HEADER CLEANUP: "ANKARA -> YÜKLER" should be "ANKARA YÜKLER" (section header, not route)
        text = re.sub(r'->\s*YÜKLER', ' YÜKLER', text, flags=re.IGNORECASE)

        # PRICE CLEANING: Remove price patterns like :600+, :1.150+, :35.000₺ to prevent AI noise
        text = re.sub(r':\s*[\d\.]+\s*\+?\s*₺?(?=\s|$)', '', text)

        # Remove trailing periods at end of location names (e.g. "Ferizli." -> "Ferizli")
        text = re.sub(r'([a-zA-ZİıĞğÜüŞşÖöÇç])\.(?=\s|$)', r'\1', text)

        # Space out joined locations (e.g. İST.ESENYURT -> İST. ESENYURT)
        text = re.sub(r'([a-zA-ZİıĞğÜüŞşÖöÇç])\.([a-zA-ZİıĞğÜüŞşÖöÇç])', r'\1. \2', text)

        # City Abbreviation Normalization (Case-insensitive for İst./İzm./Ank. etc.)
        text = text.replace('İst.', ' İSTANBUL ').replace('İST.', ' İSTANBUL ')
        text = text.replace('Ank.', ' ANKARA ').replace('ANK.', ' ANKARA ')
        text = text.replace('İzm.', ' İZMİR ').replace('İZM.', ' İZMİR ')
        text = text.replace('Koc.', ' KOCAELİ ').replace('KOC.', ' KOCAELİ ')
        text = text.replace('Bur.', ' BURSA ').replace('BUR.', ' BURSA ')
        
        # Separate locations joined by + or /
        text = re.sub(r'([a-zA-ZİıĞğÜüŞşÖöÇç])\+([a-zA-ZİıĞğÜüŞşÖöÇç])', r'\1 + \2', text)
        text = re.sub(r'([a-zA-ZİıĞğÜüŞşÖöÇç])\/([a-zA-ZİıĞğÜüŞşÖöÇç])', r'\1 / \2', text)

        # Collapse multiple spaces but preserve line breaks
        lines = text.split('\n')
        lines = [' '.join(line.split()) for line in lines]
        text = '\n'.join(lines)
        
        return self._tag_cities(text)

    async def parse_async(self, message: str) -> list:
        """Asynchronously parse logistics message with full logic recovery."""
        # 0. Clean Message (Emoji separation, symbol normalization)
        message = self._clean_message(message)
        mask_enabled = os.getenv('LLM_MASK_PHONES', 'true').strip().lower() not in ('0', 'false', 'no', 'off')
        llm_message, phone_mapping = mask_phones(message) if mask_enabled else (message, {})
        
        # 1. Context Preparation
        relevant_rules = self.vehicle_matcher.get_relevant_rules(llm_message)
        rules_context = ""
        if relevant_rules:
            rules_context = "\n\nCRITICAL VEHICLE/LOAD TYPE RULES:\n"
            for rule in relevant_rules:
                out = rule['output']
                rules_context += f"- If '{rule['pattern']}': Set arac_tipi={out.get('ARAÇ TİPİ')}, kasa_tipi={out.get('KASA TİPİ')}\n"
        
        loc_context = self.city_validator.get_loc_context(llm_message)
        
        # --- HALLUCINATION PROTECTION ---
        # If no locations found in registry AND message is short, do NOT call AI.
        if "No specific location matches found" in loc_context and len(llm_message) < 100:
            logger.info(f"🚫 Hallucination protection triggered for: '{message}'")
            release_hourly_reservation()  # AC-3: Rezervasyon yok, reservasyon geri al
            return []

        # 2. Stage 1 integration (merged into Stage 2)
        # Stage 1 is now integrated into Stage 2's prompt via enhanced reasoning.
        # No separate API call needed.

        # 3. Final Parse Call (Stage 2)
        target_model = self._get_model_for_message(llm_message)
        
        system_prompt = SYSTEM_PROMPT_TR

        # Prepare STEP-BY-STEP REASONING instruction for complex messages (150+ chars)
        reasoning_instruction = ""
        if len(llm_message) > 150:
            reasoning_instruction = """
STEP-BY-STEP REASONING (for messages with multiple sections or complex structure):
Before producing the final JSON, first reason through the message in "akil_yurutme":
1. Identify each section (separated by '---' or a new header line).
2. For each section, identify the ORIGIN (from header rules 5 and 9 below) and list all DESTINATIONS.
3. Apply the NO-CHAINING rule (10): list items are destinations FROM the origin, never from each other.
4. Write down each confirmed ORIGIN -> DESTINATION pair as your reasoning in "akil_yurutme".
Then convert this exact reasoning into the "routes" JSON array — the JSON must match what you reasoned, no new routes invented.
"""

        user_prompt = f"""Extract ALL routes from this message.
STRICT RULE: Only extract routes explicitly stated. Do NOT invent locations.
{reasoning_instruction}
{EXTRACTION_RULES_TR}

{loc_context}
{rules_context}

MESSAGE TO PARSE:
{llm_message.strip()}

Return ONLY a JSON object in this format:
{{"akil_yurutme": "Section-by-section reasoning: identify origins/destinations from headers and lists, apply NO-CHAINING rule, confirm ORIGIN -> DESTINATION pairs", "routes": [{{ "nereden_il": "CITY", "nereden_ilce": "DISTRICT", "nereye_il": "CITY", "nereye_ilce": "DISTRICT", "type": "VEHICLE", "isim": "COMPANY" }}]}}"""

        # 413 Payload Too Large protection
        if len(llm_message) > 8000:
            llm_message = llm_message[:8000] + "... [TRUNCATED]"

        # Primary model: DeepSeek (model_robust + fallback_models), Fallback: Groq
        models_to_try = [self.model_robust] + self.fallback_models + ['openai/gpt-oss-20b']
        models_to_try = list(dict.fromkeys(models_to_try))

        last_error = None
        with self.semaphore:
            for model_idx, model_name in enumerate(models_to_try):
                is_last_model = (model_idx == len(models_to_try) - 1)
                for attempt in range(3):
                    is_truncated = False  # Initialize before any model call
                    try:
                        if "gemini" in model_name:
                            client = self._get_gemini_client()
                            response = await asyncio.to_thread(
                                client.models.generate_content,
                                model=model_name,
                                contents=f"{system_prompt}\n\n{user_prompt}"
                            )
                            text = response.text
                            self._track_spend(model_name, response.usage_metadata.prompt_token_count, response.usage_metadata.candidates_token_count)
                        elif "deepseek" in model_name:
                            client = self._get_deepseek_client()
                            try:
                                response = await client.chat.completions.create(
                                    model=model_name,
                                    messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                                    temperature=0.0,
                                    response_format={"type": "json_object"},
                                    max_tokens=1500
                                )
                                is_truncated = response.choices[0].finish_reason == 'length'
                                if is_truncated:
                                    logger.warning(f"truncated_at_max_tokens: {model_name} yanıtı max_tokens=1500 sınırına takıldı")
                                text = response.choices[0].message.content
                                self._track_spend(model_name, response.usage.prompt_tokens, response.usage.completion_tokens)
                            except:
                                await client.close()
                                raise
                            else:
                                await client.close()
                        else:
                            # Groq client (llama model)
                            client = self._get_async_client()
                            try:
                                response = await client.chat.completions.create(
                                    model=model_name,
                                    messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                                    temperature=0.0,
                                    response_format={"type": "json_object"},
                                    reasoning_effort="low",
                                    max_tokens=1500
                                )
                                is_truncated = response.choices[0].finish_reason == 'length'
                                if is_truncated:
                                    logger.warning(f"truncated_at_max_tokens: {model_name} yanıtı max_tokens=1500 sınırına takıldı")
                                text = response.choices[0].message.content
                                self._track_spend(model_name, response.usage.prompt_tokens, response.usage.completion_tokens)
                            except:
                                await client.close()
                                raise
                            else:
                                await client.close()

                        text = text.strip()
                        print(f"\n[DEBUG] AI RESPONSE [{model_name}]:\n{text}\n")

                        # Truncated response: skip the fragile regex-repair path in
                        # _process_raw_json_async (can silently drop routes or raise
                        # an uncaught JSONDecodeError on malformed partial JSON) — treat
                        # like an invalid result and retry with the next model, unless
                        # this is already the last model (then fall through and let
                        # _process_raw_json_async do its best-effort recovery).
                        if is_truncated and not is_last_model:
                            logger.warning(f"[AC-4] {model_name} response truncated at max_tokens. Trying next model...")
                            break  # Break inner attempt loop, continue to next model

                        # Parse JSON and check for empty routes or non-Latin characters (AC-3: fallback on empty/non-Latin)
                        try:
                            data = json.loads(text)
                            routes = data.get('routes', [])

                            # Check for Cyrillic characters in city names (non-Latin script detection)
                            has_non_latin = False
                            if routes:
                                cyrillic_pattern = re.compile(r'[Ѐ-ӿ]')
                                for r in routes:
                                    if cyrillic_pattern.search(str(r.get('nereden_il', ''))) or cyrillic_pattern.search(str(r.get('nereye_il', ''))):
                                        has_non_latin = True
                                        break

                            if (not routes or has_non_latin) and not is_last_model:
                                reason = "empty routes" if not routes else "non-Latin script detected in city name"
                                logger.warning(f"[AC-3] {model_name} returned invalid result ({reason}). Trying next model...")
                                break  # Break inner attempt loop, continue to next model
                            # Otherwise process (either has routes, or is last model with empty/non-Latin)
                        except:
                            # JSON parse error: let _process_raw_json_async handle it
                            pass

                        return await self._process_raw_json_async(unmask(text, phone_mapping), message)
                    except RuntimeError as e:
                        if "interpreter shutdown" in str(e):
                            return []
                        raise
                    except Exception as e:
                        error_str = str(e)
                        last_error = error_str
                        print(f"⚠️ STAGE 2 ERROR [{model_name}] (Attempt {attempt+1}/3): {error_str[:150]}")
                        logger.warning(f"PARSER ERROR: {error_str[:200]}")

                        if "429" in error_str:
                            # --- SMART WAIT LOGIC ---
                            wait_sec = 5 # Default
                            # Try to extract seconds from message: "Try again in 12.5s"
                            match = re.search(r"try again in ([\d\.]+)s", error_str.lower())
                            if match:
                                wait_sec = float(match.group(1)) + 0.5
                                logger.info(f"⏳ Groq requested explicit wait: {wait_sec}s")

                            if "gemini" in model_name:
                                if await self.key_manager.switch_to_next_async(key_type='google', reason=f"Rate Limit {model_name}"):
                                    logger.warning(f"🔄 Gemini Limit. Switching key and waiting {wait_sec}s...")
                                    await asyncio.sleep(wait_sec)
                                    continue
                                else:
                                    break

                            # Rotate Groq/DeepSeek keys
                            if await self.key_manager.switch_to_next_async(key_type='groq', reason=f"Rate Limit {model_name}"):
                                logger.warning(f"🔄 {model_name} Limit. Switching key and waiting {wait_sec}s...")
                                await asyncio.sleep(wait_sec)
                                continue
                            else:
                                # All exhausted, try next model instead
                                logger.warning(f"⚠️ {model_name} keys exhausted, trying next model...")
                                break
                        elif "402" in error_str or "payment" in error_str.lower():
                            logger.error(f"💳 PAYMENT ERROR on {model_name}: {error_str}")
                            break
                        elif "401" in error_str or "400" in error_str:
                            logger.error(f"AUTH/CONFIG ERROR on {model_name}: {error_str}")
                            if not "gemini" in model_name:
                                await self.key_manager.switch_to_next_async(reason=f"Error {model_name}")
                            break

                        await asyncio.sleep(1)
                # If 3 attempts failed for this model, try next model
                continue

        # Return empty list with error context - orchestrator will handle it
        if last_error:
            logger.error(f"🚨 PARSE FAILED: All models exhausted. Last error: {last_error[:200]}")
        release_hourly_reservation()  # AC-3: Tüm modeller başarısız, rezervasyon geri al
        return []

    # ---------------- TOPLU (5'li grup) YOLU ----------------
    def _batch_provider_chain(self) -> list:
        """LLM_PROVIDER_ORDER sırası; anahtarı olmayan sağlayıcılar atlanır."""
        order = os.getenv('LLM_PROVIDER_ORDER', 'deepseek,gemini,glm')
        chain = []
        for name in (p.strip().lower() for p in order.split(',')):
            if not name or name in chain:
                continue
            if name == 'deepseek':
                ok = bool(os.getenv('DEEPSEEK_API_KEY'))
                if not ok:
                    try:
                        ok = bool(self.key_manager.get_active_key())
                    except Exception:
                        ok = False
            elif name == 'gemini':
                ok = bool(os.getenv('GEMINI_API_KEY'))
            elif name == 'glm':
                ok = bool(os.getenv('GLM_API_KEY'))
            else:
                ok = False
            if ok:
                chain.append(name)
        return chain

    def _build_batch_user_prompt(self, group: list) -> str:
        """Sabit kısım (başlık + kurallar + çıktı biçimi) önce; ilana değişen kısım sonra."""
        parts = [TOPLU_HEADER_TR, EXTRACTION_RULES_TR, TOPLU_OUTPUT_TR, "\nİLANLAR:\n"]
        for pos, g in enumerate(group, 1):
            parts.append(f"[ID:{pos}]{g['rules_context']}\n{g['loc_context']}\nMESSAGE TO PARSE:\n{g['msg'].strip()}\n---\n")
        return "".join(parts)

    async def _batch_call(self, provider: str, system_prompt: str, user_prompt: str, schema: dict) -> str:
        """Tek sağlayıcı çağrısı (ham metin döndürür). Harcama _track_spend ile kaydedilir."""
        if provider == 'gemini':
            client = self._get_gemini_client()
            response = await asyncio.to_thread(
                client.models.generate_content,
                model=GEMINI_BATCH_MODEL,
                contents=f"{system_prompt}\n\n{user_prompt}",
                config={"temperature": 0.0, "response_mime_type": "application/json", "response_schema": schema},
            )
            um = response.usage_metadata
            self._track_spend(GEMINI_BATCH_MODEL, um.prompt_token_count, um.candidates_token_count)
            return (response.text or "").strip()

        if provider == 'deepseek':
            model = self.model_robust
            api_key = os.getenv("DEEPSEEK_API_KEY") or self.key_manager.get_active_key()
            base_url = "https://api.deepseek.com"
        elif provider == 'glm':
            model = os.getenv('GLM_MODEL', GLM_DEFAULT_MODEL)
            api_key = os.getenv('GLM_API_KEY')
            base_url = os.getenv('GLM_BASE_URL', GLM_DEFAULT_BASE_URL)
        else:
            raise ValueError(f"bilinmeyen sağlayıcı: {provider}")

        client = AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=0)
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                temperature=0.0,
                response_format={"type": "json_object"},
                max_tokens=BATCH_MAX_TOKENS,
            )
        finally:
            await client.close()
        # Harcama HER ZAMAN önce kaydedilir (kesilen/bozuk yanıt dahil); usage yoksa AttributeError -> çağıran rezervasyonu çözer
        self._track_spend(model, response.usage.prompt_tokens, response.usage.completion_tokens)
        if response.choices[0].finish_reason == 'length':
            err = ValueError("truncated_at_max_tokens")
            err.spend_tracked = True  # harcama zaten kaydedildi
            raise err
        return (response.choices[0].message.content or "").strip()

    async def _acquire_semaphore_async(self):
        """İptal güvenli edinme: blocking=False denenir, bekleme yalnız sleep sırasında yapılır.
        Görev iptal edilirse semafor alınmamış olur (arka plan thread'i sonradan almaz, sızıntı yok).
        Çağıran, dönüşten HEMEN sonra try/finally ile release etmelidir (aralarında await olmamalı)."""
        while not self.semaphore.acquire(blocking=False):
            await asyncio.sleep(0.05)

    async def _run_batch_group(self, group: list, user_prompt: str):
        """Sağlayıcı zinciri: sağlayıcı başına en çok 3 deneme (429/5xx/timeout backoff+jitter,
        Retry-After'a uyar), bozuk JSON ya da kalıcı hata -> sıradaki sağlayıcı.
        Dönüş: (good {pozisyon: routes}, bad [pozisyon]); zincir bitince hepsi bad."""
        n = len(group)
        schema = _batch_response_schema(n)
        # threading.Semaphore: event loop'u bloklamadan, iptal güvenli şekilde edin
        await self._acquire_semaphore_async()
        try:
            for provider in self._batch_provider_chain():
                for attempt in range(PROVIDER_MAX_ATTEMPTS):
                    # Her sağlayıcı denemesi ve retry'dan ÖNCE saatlik limit (kontrol + rezervasyon)
                    if is_hourly_cap_exceeded():
                        logger.warning("[BATCH] Saatlik harcama limiti aşıldı; sağlayıcı zinciri durduruldu.")
                        raise _BatchCapExceeded()
                    try:
                        text = await self._batch_call(provider, SYSTEM_PROMPT_TR, user_prompt, schema)
                    except BaseException as e:
                        # CancelledError (Exception değil) dahil: harcama kaydedilmediyse rezervasyon geri alınır
                        if not getattr(e, 'spend_tracked', False):
                            release_hourly_reservation()
                        if not isinstance(e, Exception):
                            raise  # iptal/çıkış sinyali yutulmaz
                        retryable, retry_after = _batch_error_info(e)
                        logger.warning(f"[BATCH] {provider} hata (deneme {attempt+1}/{PROVIDER_MAX_ATTEMPTS}): {str(e)[:150]}")
                        if retryable and attempt < PROVIDER_MAX_ATTEMPTS - 1:
                            delay = retry_after if retry_after is not None else min(30.0, 2 ** attempt) + random.uniform(0, 1)
                            await asyncio.sleep(delay)
                            continue
                        break  # kalıcı hata: sıradaki sağlayıcı
                    try:
                        good, bad = _decode_batch_response(text, n)
                    except ValueError as e:
                        logger.warning(f"[BATCH] {provider} geçersiz yanıt, sıradaki sağlayıcı: {e}")
                        break
                    return good, bad
        finally:
            self.semaphore.release()
        return {}, list(range(1, n + 1))

    async def parse_batch_async(self, items: list) -> dict:
        """items: [{"id": harici_id, "text": ham_ilan}, ...] -> {harici_id: routes}.
        Her sonuç parse_async ile aynı biçimdedir. Sorunlu ilanlar tekli parse_async ile yeniden işlenir."""
        results = {}
        pending = []
        for it in items or []:
            hid = it.get('id')
            message = self._clean_message(it.get('text', '') or '')
            mask_enabled = os.getenv('LLM_MASK_PHONES', 'true').strip().lower() not in ('0', 'false', 'no', 'off')
            llm_message, phone_mapping = mask_phones(message) if mask_enabled else (message, {})
            relevant_rules = self.vehicle_matcher.get_relevant_rules(llm_message)
            rules_context = ""
            if relevant_rules:
                rules_context = "\n\nCRITICAL VEHICLE/LOAD TYPE RULES:\n"
                for rule in relevant_rules:
                    out = rule['output']
                    rules_context += f"- If '{rule['pattern']}': Set arac_tipi={out.get('ARAÇ TİPİ')}, kasa_tipi={out.get('KASA TİPİ')}\n"
            loc_context = self.city_validator.get_loc_context(llm_message)
            if "No specific location matches found" in loc_context and len(llm_message) < 100:
                logger.info(f"🚫 Hallucination protection triggered for: '{message}'")
                release_hourly_reservation()
                results[hid] = []
                continue
            pending.append({'id': hid, 'raw': it.get('text', '') or '', 'msg': llm_message,
                            'original_msg': message, 'phone_mapping': phone_mapping,
                            'rules_context': rules_context, 'loc_context': loc_context})

        for start in range(0, len(pending), BATCH_MAX_ITEMS):
            group = pending[start:start + BATCH_MAX_ITEMS]
            user_prompt = self._build_batch_user_prompt(group)
            try:
                good, bad = await self._run_batch_group(group, user_prompt)
            except _BatchCapExceeded:
                # Limit aşıldı: tekli yol da aynı limite takılır; ilanlar tekli yola düşmez, "limit aşıldı" (boş) sonucu
                logger.warning("[BATCH] Saatlik limit aşıldı, kalan ilanlar tekli yola alınmadan boş sonuçlandı.")
                for g in pending[start:]:
                    results[g['id']] = []
                    release_hourly_reservation()
                break
            # Reservasyon: her ilan için enqueue'da bir rezervasyon var; başarılı çağrı _track_spend ile birini çözer.
            if good:
                for _ in range(max(0, len(good) - 1)):
                    release_hourly_reservation()
            for pos, routes in good.items():
                g = group[pos - 1]
                message = g['original_msg'][:8000] if len(g['original_msg']) <= 8000 else g['original_msg'][:8000] + "... [TRUNCATED]"
                feed = []
                for r in routes:
                    d = {k: unmask("" if r.get(k) is None else str(r.get(k)), g['phone_mapping']) for k in BATCH_ROUTE_KEYS}
                    if not d['isim']:
                        d['isim'] = 'Bilinmiyor'
                    feed.append(d)
                results[g['id']] = await self._process_raw_json_async(
                    json.dumps({"routes": feed}, ensure_ascii=False), message)
            for pos in bad:
                g = group[pos - 1]
                logger.info(f"[BATCH] Sorunlu ilan tekli yolla yeniden işleniyor: {g['id']}")
                results[g['id']] = await self.parse_async(g['raw'])
        return results

    async def parse_batch(self, messages: List[str]) -> List[List[Dict[str, Any]]]:
        """Processes multiple messages in parallel using asyncio.gather."""
        tasks = [self.parse_async(msg) for msg in messages]
        return await asyncio.gather(*tasks)

    # LEGACY SYNC WRAPPER
    def parse(self, message: str) -> list:
        try:
            return asyncio.run(self.parse_async(message))
        except:
            import nest_asyncio
            nest_asyncio.apply()
            return asyncio.get_event_loop().run_until_complete(self.parse_async(message))

    def _extract_price_regex(self, text: str) -> str:
        """
        Extracts price from a single line or short text using regex rules.
        USER REQUEST: Always return 'SORUNUZ'.
        """
        return "SORUNUZ"
        
        # 1. Clean up and normalize
        clean_text = text.upper().replace('İ', 'I').replace('₺', ' TL ')
        
        # 2. Pattern to find numbers (including decimals/thousands)
        # Simplified pattern: match any number sequence with potential separators
        pattern = r'(?<!\d)(\d{1,3}(?:[\.,]\d{3})*(?:[\.,]\d{1,2})?|\d+)(?!\d)'
        
        matches = list(re.finditer(pattern, clean_text))
        candidates = []
        for m in matches:
            val_str = m.group(1)
            # Remove dots/commas to check digits only
            digits = re.sub(r'\D', '', val_str)
            
            # Normalize for comparison
            val_norm = val_str.replace(',', '.')
            
            # 3. STRICT VALIDATION RULES:
            # - Has decimal/thousands separator (e.g. 15.000)
            # - OR Has price keywords nearby (e.g. 450 TL, 450+KDV)
            has_separator = '.' in val_str or ',' in val_str
            
            # Check surrounding context (15 chars before/after)
            surrounding = clean_text[max(0, m.start()-15):min(len(clean_text), m.end()+15)]
            # Added '+' and 'KDV' variations
            price_keywords = ['TL', 'KDV', 'FIYAT', 'HESAP', 'DAHIL', 'GIRIS', 'CORDER', '+']
            has_keyword = any(kw in surrounding for kw in price_keywords)

            # 4. CRITICAL: 13.60 and 860 are usually vehicle types.
            # Exclude them ONLY IF they don't have price keywords nearby.
            if val_norm in ['13.60', '1360', '860']:
                if not has_keyword:
                    continue
            
            # 5. CRITICAL: Exclude Phone Numbers
            if len(digits) >= 10 and (digits.startswith('05') or digits.startswith('5')):
                continue
            if (len(digits) in [3, 4]) and (digits.startswith('05') or digits.startswith('5')):
                after = clean_text[m.end():m.end()+10]
                if re.search(r'\d', after):
                    continue
            
            if not (has_separator or has_keyword):
                continue

            # Calculate context score
            score = 0
            if has_keyword: score += 10
            if has_separator: score += 5
                
            candidates.append((val_str, score, m.start()))

        if not candidates:
            return "SORUNUZ"
            
        # Sort by score descending, then by position (prefer later in line)
        candidates.sort(key=lambda x: (x[1], x[2]), reverse=True)
        return candidates[0][0]

    async def _process_raw_json_async(self, text, message):
        """Processes raw JSON into validated routes (Async version)."""
        try:
            data = json.loads(text)
        except:
            json_match = re.search(r'\{.*\}|\[.*\]', text, re.DOTALL)
            data = json.loads(json_match.group()) if json_match else {"routes": []}

        # Compute message hash for unique message identification (AC-1: Replace route_idx with stable hash)
        msg_hash = hashlib.md5(message.encode('utf-8'), usedforsecurity=False).hexdigest()[:12]

        raw_routes = data.get('routes', [])
        final_routes = []
        
        # Pre-process message for context
        msg_lines = message.split('\n')
        msg_up = message.upper().replace('İ', 'İ').replace('I', 'I')
        phone_match = PHONE_PATTERN.search(message)
        default_phone = normalize_phone(phone_match.group(0)) if phone_match else ""

        # --- GLOBAL PRICE DETECTION (DISABLED BY USER REQUEST) ---
        global_price = "SORUNUZ"

        for route_idx, r in enumerate(raw_routes):
            # 1. Contextual Corrections
            n_il   = r.get('nereden_il', '') or ''
            n_dist = r.get('nereden_ilce', '') or ''
            ny_il  = r.get('nereye_il', '') or ''
            ny_dist = r.get('nereye_ilce', '') or ''

            # GUARD: Skip routes where AI hallucinated MERKEZ as destination city
            # or produced empty/invalid destinations (common with weak models on vertical lists)
            if ny_il.upper().strip() in ('MERKEZ', '', 'BİLİNMEYEN'):
                logger.info(f"[FILTER] Skipping invalid route: nereye_il='{ny_il}' (hallucination)")
                continue

            # GUARD: Clean slash-formatted values like "SİVAS/GEMEREK" in district fields
            if '/' in n_dist:
                parts = n_dist.split('/')
                if len(parts) == 2:
                    n_il = parts[0].strip() or n_il
                    n_dist = parts[1].strip()
            if '/' in ny_dist:
                parts = ny_dist.split('/')
                if len(parts) == 2:
                    ny_il = parts[0].strip() or ny_il
                    ny_dist = parts[1].strip()

            # 2. Strict Validation via Registry
            n_il, n_dist = self.city_validator.validate(n_il, n_dist)
            ny_il, ny_dist = self.city_validator.validate(ny_il, ny_dist)

            # 3. Neighborhood fallback if still missing district
            if not n_dist and r.get('nereden_ilce'):
                n_il, n_dist = await self._resolve_neighborhood_async(r.get('nereden_ilce'), n_il)
                n_il, n_dist = self.city_validator.validate(n_il, n_dist)

            if not ny_dist and r.get('nereye_ilce'):
                ny_il, ny_dist = await self._resolve_neighborhood_async(r.get('nereye_ilce'), ny_il)
                ny_il, ny_dist = self.city_validator.validate(ny_il, ny_dist)

            # 4. Vehicle & Load Type Matching (Line-by-Line Context)
            # Find the specific line for this route to get accurate local context (metre, etc.)
            search_terms = [r.get('nereye_il', ''), r.get('nereye_ilce', ''), ny_il, ny_dist]
            if ny_dist == 'KAHRAMANKAZAN': search_terms.append('KAZAN')
            if ny_dist == 'MUSTAFAKEMALPAŞA': search_terms.append('KEMALPAŞA')

            found_line = ""
            search_terms = [s for s in search_terms if s and len(s) > 2]

            # Use a normalized search to find the correct line regardless of Turkish chars
            def quick_norm(t):
                return t.upper().replace('İ', 'I').replace('ı', 'I').replace('Ğ', 'G').replace('Ü', 'U').replace('Ş', 'S').replace('Ö', 'O').replace('Ç', 'C')

            for line in msg_lines:
                norm_line = quick_norm(line)
                if any(quick_norm(term) in norm_line for term in search_terms):
                    found_line = line
                    break

            # Match using the specific line context + AI type suggestion
            route_context = f"{found_line} {r.get('type', '')}" if found_line else f"{n_il} {ny_il} {r.get('type', '')}"
            type_match = self.vehicle_matcher.find_match(route_context, per_route=True)

            # Hint detection uses ONLY the real message text (NOT the AI's generic 'type' field,
            # which is almost always present and would make "no hint" nearly unreachable)
            hint_context = found_line if found_line else f"{n_il} {ny_il}"
            has_hint = self.vehicle_matcher.has_kasa_hint(hint_context)

            if type_match:
                arac_tipi = [type_match.get('ARAÇ TİPİ', '1360')]
                kasa_tipi = [k.strip() for k in type_match.get('KASA TİPİ', 'AÇIK KAPALI').split('+')]
                yuk_tipi = [type_match.get('YÜKÜN TİPİ', 'KOMPLE')]
            else:
                arac_tipi = ['1360']
                kasa_tipi = ['AÇIK', 'KAPALI']
                yuk_tipi = ['KOMPLE']

            # Uncertainty is judged purely on whether the REAL message text carries a
            # kasa-tipi hint (has_hint) and whether a rule fired for it (type_match) —
            # NOT on comparing the matched rule's output value to a hardcoded default.
            # (A rule can legitimately output the same value as our fallback default,
            # e.g. an explicit "kapalı açık farketmez" statement — that is a confident,
            # correct match and must NOT be flagged as uncertain.)
            kasa_tipi_belirsiz = False
            kasa_tipi_belirsiz_sebep = None

            if not has_hint:
                # AC-2: No hint found in the real message text at all
                kasa_tipi_belirsiz = True
                kasa_tipi_belirsiz_sebep = "ipucu_yok"
            elif not type_match:
                # AC-3: Hint exists but no rule matched
                kasa_tipi_belirsiz = True
                kasa_tipi_belirsiz_sebep = "kural_eslesmedi"

                # Extract the hint from hint_context for logging
                hint_tokens = self.vehicle_matcher._tokenize(hint_context)
                hint_text = " ".join(hint_tokens) if hint_tokens else hint_context

                # Log unmatched hint to file
                log_file = os.path.join(os.getcwd(), 'data', 'eslesmeyen_kasa_ifadeleri.json')
                existing_logs = load_json_safe(log_file, default=[])

                new_entry = {
                    "timestamp": datetime.now().isoformat(),
                    "msg_id": msg_hash,
                    "ham_metin": hint_text
                }
                existing_logs.append(new_entry)
                persistence_manager.queue_write(log_file, existing_logs)

            # --- PRICE EXTRACTION (DISABLED BY USER REQUEST) ---
            fiyat = "SORUNUZ"

            route = {
                "isim": r.get('isim', 'Bilinmiyor'),
                "nereden_il": n_il,
                "nereden_ilce": n_dist,
                "nereye_il": ny_il,
                "nereye_ilce": ny_dist,
                "arac_tipi": arac_tipi,
                "kasa_tipi": kasa_tipi,
                "yuk_tipi": yuk_tipi,
                "fiyat": fiyat,
                "telefon": r.get('telefon', default_phone) or default_phone,
                "aciklama": message[:100],
                "createdAt": datetime.now().isoformat(),
                "body": message
            }

            # Add uncertainty flags if kasa_tipi is uncertain
            if kasa_tipi_belirsiz:
                route["kasa_tipi_belirsiz"] = kasa_tipi_belirsiz
                route["kasa_tipi_belirsiz_sebep"] = kasa_tipi_belirsiz_sebep

            final_routes.append(route)
            
        return final_routes

    async def _resolve_neighborhood_async(self, term: str, context_city: str = "") -> tuple:
        """Attempts to resolve neighborhood using AI (Async version)."""
        cache_key = f"{term.upper().strip()}|{context_city.upper().strip()}"
        if cache_key in self.neighborhood_cache:
            res = self.neighborhood_cache[cache_key]
            return tuple(res) if res else ("", "")

        with self.semaphore:
            try:
                client = self._get_async_client()
                prompt = f"Target: Find TURKISH CITY/DISTRICT for '{term}'. Context: '{context_city}'. Output ONLY: CITY / DISTRICT"
                response = await client.chat.completions.create(
                    model=self.model_fast,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.0,
                    max_tokens=20
                )
                text = response.choices[0].message.content.strip().upper()
                if "/" in text:
                    parts = text.split("/")
                    city, dist = parts[0].strip(), parts[1].strip()
                    self.neighborhood_cache[cache_key] = [city, dist]
                    self._save_cache()
                    return city, dist
            except: pass
        return "", ""

# Initialize hourly counter at module load (restart recovery, AC-4/AC-5)
_init_hourly_counter_from_file()

if __name__ == "__main__":
    parser = TextGenParser()
    test_msgs = ["ADANA - İZMİR TIR"]
    results = asyncio.run(parser.parse_batch(test_msgs))
    print(json.dumps(results, ensure_ascii=False, indent=2))
