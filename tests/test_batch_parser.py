#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Toplu (5'li grup) ayrıştırma testleri. Ağ YOK: sağlayıcı çağrısı (_batch_call) mock'lanır.
Async testler asyncio.run ile senkron yazılır (pytest-asyncio yok).
"""

import os
import sys
import json
from unittest.mock import MagicMock, patch, AsyncMock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Ağır bağımlılıkları modül seviyesinde mock'la (tests/test_stage_merge_call_count.py ile aynı desen)
_mock = MagicMock()
sys.modules['google.genai'] = _mock
sys.modules['google'] = _mock
sys.modules['dotenv'] = _mock
_pymongo_mock = MagicMock()
_pymongo_mock.MongoClient = MagicMock()
_pymongo_mock.UpdateOne = MagicMock()
_pymongo_mock.DESCENDING = MagicMock()
_pymongo_errors_mock = MagicMock()
_pymongo_mock.errors = _pymongo_errors_mock
sys.modules['pymongo'] = _pymongo_mock
sys.modules['pymongo.errors'] = _pymongo_errors_mock

import asyncio  # noqa: E402
import text_gen_parser as tgp  # noqa: E402
from text_gen_parser import TextGenParser, _decode_batch_response  # noqa: E402
from src.utils.micro_batcher import MicroBatcher  # noqa: E402

ORIGINS = ["ANKARA", "ADANA", "BURSA", "KONYA", "SAMSUN"]
DESTS = ["İZMİR", "MERSİN", "ANTALYA", "ORDU", "SİVAS"]
ITEMS = [
    {"id": f"hid-{i}", "text": f"{o} YÜKLER\n{d}\n+905550000{i}"}
    for i, (o, d) in enumerate(zip(ORIGINS, DESTS), 1)
]
TEKLI_KEYS = {"isim", "nereden_il", "nereden_ilce", "nereye_il", "nereye_ilce", "arac_tipi",
              "kasa_tipi", "yuk_tipi", "fiyat", "telefon", "aciklama", "createdAt", "body"}


def _resp(obj):
    return json.dumps(obj, ensure_ascii=False)


def _ok_items(order=(1, 2, 3, 4, 5)):
    return {"items": [
        {"id": str(k), "akil_yurutme": "x", "shipments": [
            {"nereden_il": ORIGINS[k - 1], "nereye_il": DESTS[k - 1], "type": "TIR", "isim": f"F{k}"}]}
        for k in order
    ]}


@pytest.fixture
def parser(monkeypatch):
    for var in ("GEMINI_API_KEY", "GLM_API_KEY", "LLM_PROVIDER_ORDER"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test_key")
    return TextGenParser()


def _patch_call(parser, responder):
    """_batch_call'ı responder(provider, sys, user, schema) ile değiştirir (async)."""
    async def fake(provider, system_prompt, user_prompt, schema):
        return responder(provider, system_prompt, user_prompt, schema)
    return patch.object(parser, "_batch_call", side_effect=fake)


# 1. 5 ilan doğru ID eşleşmesi + çıktı biçimi tekli ile aynı anahtarlar
def test_five_items_mapping_and_single_output_keys(parser):
    with _patch_call(parser, lambda p, s, u, sc: _resp(_ok_items())):
        out = asyncio.run(parser.parse_batch_async(ITEMS))
    assert set(out.keys()) == {it["id"] for it in ITEMS}
    for k, it in enumerate(ITEMS, 1):
        routes = out[it["id"]]
        assert len(routes) == 1
        keys = set(routes[0].keys())
        assert TEKLI_KEYS <= keys <= TEKLI_KEYS | {"kasa_tipi_belirsiz", "kasa_tipi_belirsiz_sebep"}
        assert routes[0]["nereden_il"] == ORIGINS[k - 1]


# 2. Karışık sıralı yanıt -> ID'ye göre doğru eşleme
def test_shuffled_response_maps_by_id(parser):
    with _patch_call(parser, lambda p, s, u, sc: _resp(_ok_items(order=(3, 1, 5, 2, 4)))):
        out = asyncio.run(parser.parse_batch_async(ITEMS))
    for k, it in enumerate(ITEMS, 1):
        assert out[it["id"]][0]["nereden_il"] == ORIGINS[k - 1]


# 3. Eksik ID -> yalnız o ilan tekli yolla yeniden işlenir
def test_missing_id_reprocessed_individually(parser):
    obj = _ok_items(order=(1, 2, 3, 5))
    single = AsyncMock(return_value=[{"marker": "tekli"}])
    with _patch_call(parser, lambda p, s, u, sc: _resp(obj)), \
            patch.object(parser, "parse_async", single):
        out = asyncio.run(parser.parse_batch_async(ITEMS))
    assert out["hid-4"] == [{"marker": "tekli"}]
    single.assert_awaited_once()
    assert single.await_args.args[0] == ITEMS[3]["text"]
    assert out["hid-1"][0]["nereden_il"] == "ANKARA"


# 4. Mükerrer / aralık dışı ID
def test_duplicate_and_out_of_range_ids():
    dup = {"items": [
        {"id": "1", "shipments": []}, {"id": "1", "shipments": []},
        {"id": "2", "shipments": []}, {"id": "3", "shipments": []},
        {"id": "4", "shipments": []}, {"id": "5", "shipments": []}]}
    good, bad = _decode_batch_response(_resp(dup), 5)
    assert 1 in bad and 1 not in good
    assert set(good) == {2, 3, 4, 5}

    oor = {"items": [{"id": str(k), "shipments": []} for k in (1, 2, 3, 4, 9)]}
    good, bad = _decode_batch_response(_resp(oor), 5)
    assert 5 in bad  # eksik kabul edilir
    assert set(good) == {1, 2, 3, 4}


# 5. Bozuk JSON -> sıradaki sağlayıcı
def test_broken_json_moves_to_next_provider(parser, monkeypatch):
    monkeypatch.setenv("GLM_API_KEY", "glm_test")
    monkeypatch.setenv("LLM_PROVIDER_ORDER", "deepseek,glm")
    calls = []

    def responder(provider, s, u, sc):
        calls.append(provider)
        return "{bozuk json" if provider == "deepseek" else _resp(_ok_items())

    with _patch_call(parser, responder):
        out = asyncio.run(parser.parse_batch_async(ITEMS))
    assert calls == ["deepseek", "glm"]
    assert all(out[it["id"]][0]["nereden_il"] == ORIGINS[k] for k, it in enumerate(ITEMS))


# 6. 429 -> bekleme + sonra sıradaki sağlayıcı (sleep mock'lanır)
class _RateLimit(Exception):
    status_code = 429


def test_429_backoff_then_next_provider(parser, monkeypatch):
    monkeypatch.setenv("GLM_API_KEY", "glm_test")
    monkeypatch.setenv("LLM_PROVIDER_ORDER", "deepseek,glm")
    calls = []

    def responder(provider, s, u, sc):
        calls.append(provider)
        if provider == "deepseek":
            raise _RateLimit("429 rate limited")
        return _resp(_ok_items())

    sleeps = []

    async def fake_sleep(d):
        sleeps.append(d)

    with _patch_call(parser, responder), patch("text_gen_parser.asyncio.sleep", side_effect=fake_sleep):
        out = asyncio.run(parser.parse_batch_async(ITEMS))
    assert calls == ["deepseek"] * 3 + ["glm"]
    assert len(sleeps) == 2  # 3 deneme arasında 2 bekleme
    assert all(d > 0 for d in sleeps)
    assert out["hid-1"][0]["nereden_il"] == "ANKARA"


def test_retry_after_header_is_honored(parser, monkeypatch):
    class _Resp:
        headers = {"retry-after": "7"}

    class _Err(Exception):
        status_code = 429
        response = _Resp()

    monkeypatch.setenv("LLM_PROVIDER_ORDER", "deepseek")
    sleeps = []

    async def fake_sleep(d):
        sleeps.append(d)

    def responder(provider, s, u, sc):
        raise _Err("429")

    single = AsyncMock(return_value=[])
    with _patch_call(parser, responder), patch("text_gen_parser.asyncio.sleep", side_effect=fake_sleep), \
            patch.object(parser, "parse_async", single):
        out = asyncio.run(parser.parse_batch_async(ITEMS[:1]))
    assert sleeps and sleeps[0] == 7.0
    single.assert_awaited_once()  # zincir bitti -> tekli yola düşer
    assert out["hid-1"] == []


# 7. "bilinmiyor" -> None; yazılmamış alan -> None
def test_bilinmiyor_and_missing_fields_become_none():
    obj = {"items": [{"id": "1", "shipments": [
        {"nereden_il": "ANKARA", "nereye_il": "bilinmiyor", "nereye_ilce": "bilinmiyor"}]}]}
    good, bad = _decode_batch_response(_resp(obj), 1)
    assert bad == []
    r = good[1][0]
    assert r["nereden_il"] == "ANKARA"
    assert r["nereye_il"] is None
    assert r["nereye_ilce"] is None
    assert r["nereden_ilce"] is None  # yazılmamış
    assert r["type"] is None


# 8. Bayrak kapalıyken toplu yol çağrılmaz (ProductionParser/orchestrator tarafı: varsayılan false)
def test_batch_flag_default_is_off():
    src = open(os.path.join(os.path.dirname(__file__), "..", "src", "parsers",
                            "veri_cekici_ayristirici.py"), encoding="utf-8").read()
    assert "LLM_BATCH_ENABLED', 'false'" in src
    assert "batcher = MicroBatcher(LLM_BATCH_SIZE, LLM_BATCH_WINDOW_SEC) if LLM_BATCH_ENABLED else None" in src


# 9. Mikro-toplu: eksik grup pencere dolunca gönderilir; grup dolunca hemen
def test_microbatch_full_group_and_window_flush():
    now = [0.0]
    b = MicroBatcher(5, 60, clock=lambda: now[0])
    for i in range(3):
        assert b.add(i) is None
    assert b.due() is False
    now[0] = 61.0
    assert b.due() is True
    batch = b.flush()
    assert batch == [0, 1, 2]
    assert b.items == [] and b.due() is False

    b2 = MicroBatcher(5, 60, clock=lambda: now[0])
    out = None
    for i in range(5):
        out = b2.add(i)
    assert out == [0, 1, 2, 3, 4]


# 10. Harcama toplu çağrıda kaydedilir
def test_batch_spend_recorded(parser, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER_ORDER", "deepseek")
    usage = MagicMock(prompt_tokens=1000, completion_tokens=200)
    choice = MagicMock(finish_reason="stop")
    choice.message.content = _resp(_ok_items())
    response = MagicMock(choices=[choice], usage=usage)
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=response)
    client.close = AsyncMock()
    with patch("text_gen_parser.AsyncOpenAI", return_value=client), \
            patch.object(parser, "_track_spend") as track:
        out = asyncio.run(parser.parse_batch_async(ITEMS))
    track.assert_called_once_with(parser.model_robust, 1000, 200)
    assert len(out) == 5


# 11. Boş shipments geçerli sonuç (hata değil, tekli yola düşmez)
def test_empty_shipments_is_valid(parser):
    obj = {"items": [{"id": str(k), "shipments": []} for k in range(1, 6)]}
    single = AsyncMock(return_value=[{"marker": "tekli"}])
    with _patch_call(parser, lambda p, s, u, sc: _resp(obj)), patch.object(parser, "parse_async", single):
        out = asyncio.run(parser.parse_batch_async(ITEMS))
    assert all(out[it["id"]] == [] for it in ITEMS)
    single.assert_not_awaited()


# Ek: tekli yolla aynı şehir/ilçe doğrulaması + boş ilan koruması (AI çağrısı yok)
def test_no_location_short_message_skips_ai(parser):
    items = [{"id": "x1", "text": "merhaba nasılsınız"}]
    with _patch_call(parser, lambda *a: pytest.fail("AI çağrılmamalı")) as call:
        out = asyncio.run(parser.parse_batch_async(items))
    assert out == {"x1": []}
    call.assert_not_called()


# Ek: harici ID'ler istemde kullanılmaz; sabit önek ilana göre değişmez
def test_prompt_has_no_external_ids_and_fixed_prefix(parser):
    g1 = [{"id": "SECRET-1", "msg": "ANKARA YÜKLER", "rules_context": "", "loc_context": "L1"}]
    g2 = [{"id": "SECRET-2", "msg": "ADANA YÜKLER", "rules_context": "", "loc_context": "L2"}]
    p1 = parser._build_batch_user_prompt(g1)
    p2 = parser._build_batch_user_prompt(g2)
    assert "SECRET" not in p1 and "SECRET" not in p2
    marker = "\nİLANLAR:\n"
    assert p1.split(marker)[0] == p2.split(marker)[0]
    assert "[ID:1]" in p1


def test_provider_chain_skips_missing_keys(parser, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER_ORDER", "glm,gemini,deepseek")
    monkeypatch.delenv("GLM_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "AIza_test")
    assert parser._batch_provider_chain() == ["gemini", "deepseek"]


# --- Düzeltme turu 1 ---
import threading  # noqa: E402
import time  # noqa: E402
import queue  # noqa: E402
import itertools  # noqa: E402


# D1. Kesilen (finish_reason=length) ücretli çağrı harcamaya yazılır, sonra hata
def test_truncated_call_records_spend_before_error(parser, monkeypatch):
    usage = MagicMock(prompt_tokens=100, completion_tokens=50)
    choice = MagicMock(finish_reason="length")
    choice.message.content = "{}"
    resp = MagicMock(choices=[choice], usage=usage)
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=resp)
    client.close = AsyncMock()
    monkeypatch.setattr(tgp, "AsyncOpenAI", MagicMock(return_value=client))
    spend = MagicMock()
    monkeypatch.setattr(parser, "_track_spend", spend)
    with pytest.raises(ValueError, match="truncated_at_max_tokens"):
        asyncio.run(parser._batch_call("deepseek", "s", "u", {}))
    spend.assert_called_once_with(parser.model_robust, 100, 50)


# D2. Saatlik limit her sağlayıcı denemesinden önce yeniden kontrol edilir; limitte zincir durur
def test_hourly_cap_rechecked_before_each_provider_attempt(parser, monkeypatch):
    monkeypatch.setenv("GLM_API_KEY", "glm_test")
    monkeypatch.setenv("LLM_PROVIDER_ORDER", "deepseek,glm")
    checks = iter([False, True])
    monkeypatch.setattr(tgp, "is_hourly_cap_exceeded", lambda: next(checks))
    single = AsyncMock(return_value=[])
    monkeypatch.setattr(parser, "parse_async", single)
    calls = []

    def responder(provider, s, u, sc):
        calls.append(provider)
        return "{bozuk json"

    with _patch_call(parser, responder):
        out = asyncio.run(parser.parse_batch_async(ITEMS))
    assert calls == ["deepseek"]  # glm'e geçilmedi
    assert out == {it["id"]: [] for it in ITEMS}  # limit aşıldı sonucu
    single.assert_not_called()  # tekli yola düşmedi


# D2b. Limit baştan doluysa hiç çağrı yapılmaz
def test_hourly_cap_exceeded_blocks_all_calls(parser, monkeypatch):
    monkeypatch.setattr(tgp, "is_hourly_cap_exceeded", lambda: True)
    with _patch_call(parser, lambda p, s, u, sc: _resp(_ok_items())) as m:
        out = asyncio.run(parser.parse_batch_async(ITEMS))
    m.assert_not_called()
    assert out == {it["id"]: [] for it in ITEMS}


# D3. ID yalnız tam sayı ya da yalnız rakamlı string kabul edilir
def test_batch_id_strict_validation():
    shipment = {"nereden_il": "ANKARA", "nereye_il": "ADANA", "type": "TIR", "isim": "F"}
    items = [
        {"id": "1-2", "shipments": [shipment]},
        {"id": "1.5", "shipments": [shipment]},
        {"id": "-1", "shipments": [shipment]},
        {"id": "abc1", "shipments": [shipment]},
        {"id": " 2", "shipments": [shipment]},
        {"id": True, "shipments": [shipment]},
        {"id": 3, "shipments": [shipment]},
        {"id": "4", "shipments": [shipment]},
    ]
    good, bad = _decode_batch_response(_resp({"items": items}), 5)
    assert set(good) == {3, 4}
    assert {1, 2, 5} <= set(bad)


# D4. Semaphore: threading.Semaphore event loop'u bloklamaz (async beklemede tick'ler ilerler)
def test_semaphore_wait_does_not_block_event_loop(parser):
    assert isinstance(parser.semaphore, type(threading.Semaphore()))
    parser.semaphore.acquire()  # başka bir çağıran tutuyor
    threading.Timer(0.3, parser.semaphore.release).start()
    ticks = [0]

    async def run():
        task = asyncio.ensure_future(parser._run_batch_group(
            [{"id": "x", "raw": "", "msg": "", "rules_context": "", "loc_context": ""}], "prompt"))
        while not task.done():
            ticks[0] += 1
            await asyncio.sleep(0.01)
        return task.result()

    with _patch_call(parser, lambda p, s, u, sc: _resp(_ok_items((1,)))):
        good, bad = asyncio.run(run())
    assert ticks[0] >= 5  # bekleme sırasında loop serbest kaldı
    assert set(good) == {1} and bad == []
    assert parser.semaphore.acquire(blocking=False)  # sayaç dengeli: geri alındı
    parser.semaphore.release()


def _bare_orchestrator(vc):
    orch = object.__new__(vc.OrchestratorSDK)
    orch.processing_queue = queue.Queue()
    orch.active_lock = threading.Lock()
    orch.active_ids = set()
    orch.active_body_hashes = set()
    orch.data_service = MagicMock()
    orch.executor = MagicMock()
    orch.stop_event = threading.Event()
    orch.api_key_cycle = itertools.cycle(["k"])
    orch.max_parallel_workers = 1
    return orch


# D5. Kapanışta bekleyen eksik grup gönderilir (mesaj kaybı yok)
def test_worker_flushes_partial_group_on_stop(monkeypatch):
    import src.parsers.veri_cekici_ayristirici as vc
    monkeypatch.setattr(vc, "LLM_BATCH_ENABLED", True)
    monkeypatch.setattr(vc, "LLM_BATCH_SIZE", 5)
    monkeypatch.setattr(vc, "LLM_BATCH_WINDOW_SEC", 1000)
    orch = _bare_orchestrator(vc)
    msgs = [{"id": "m1", "body": "a"}, {"id": "m2", "body": "b"}]
    for m in msgs:
        orch.processing_queue.put(m)
    t = threading.Thread(target=orch._background_worker_loop, daemon=True)
    t.start()
    time.sleep(0.3)
    orch.stop_event.set()
    t.join(6)
    assert not t.is_alive()
    orch.executor.submit.assert_called_once()
    fn, batch = orch.executor.submit.call_args[0]
    assert fn == orch._batch_task_wrapper
    assert [m for m, _ in batch] == msgs


# D6. Executor kapalıyken grup gönderilemezse her mesaj için task_done tam bir kez (join takılmaz)
def test_failed_batch_submit_releases_each_message_once(monkeypatch):
    import src.parsers.veri_cekici_ayristirici as vc
    orch = _bare_orchestrator(vc)
    orch.executor.submit.side_effect = RuntimeError("shutdown")
    msgs = [{"id": f"m{i}", "body": f"b{i}"} for i in range(3)]
    for m in msgs:
        orch.processing_queue.put(m)
        orch.processing_queue.get()  # worker kuyruktan almış gibi
    assert orch._submit_batch([(m, "k") for m in msgs]) is False
    assert orch.processing_queue.unfinished_tasks == 0


# --- Düzeltme turu 2: iptal güvenli semafor edinme (yalnız toplu yol) ---
_GROUP = [{"id": "x", "raw": "", "msg": "", "rules_context": "", "loc_context": ""}]


# (a) Semafor doluyken bekleyen görev iptal edilirse semafor sızmaz
def test_cancelled_waiting_batch_does_not_leak_semaphore(parser):
    parser.semaphore.acquire()  # başka çağıran tutuyor
    called = []

    async def run():
        task = asyncio.ensure_future(parser._run_batch_group(_GROUP, "prompt"))
        await asyncio.sleep(0.15)  # görev edinme döngüsünde bekliyor
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with _patch_call(parser, lambda p, s, u, sc: called.append(p) or _resp(_ok_items((1,)))):
        asyncio.run(run())
    parser.semaphore.release()  # tutan çağıran bırakır
    assert called == []  # iptal edilen görev sağlayıcıya ulaşmadı
    assert parser.semaphore.acquire(blocking=False)  # sızıntı yok: hemen alınabilir
    parser.semaphore.release()


# (b) Normal akışta istek sonrası semafor serbest kalır
def test_semaphore_released_after_normal_batch(parser):
    with _patch_call(parser, lambda p, s, u, sc: _resp(_ok_items((1,)))):
        good, bad = asyncio.run(parser._run_batch_group(_GROUP, "prompt"))
    assert set(good) == {1} and bad == []
    assert parser.semaphore.acquire(blocking=False)
    parser.semaphore.release()


# (c) İstek hata fırlatsa da semafor serbest kalır
def test_semaphore_released_after_batch_error(parser, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER_ORDER", "deepseek")

    def responder(provider, s, u, sc):
        raise RuntimeError("boom")

    async def fake_sleep(d):
        return None

    with _patch_call(parser, responder), patch("text_gen_parser.asyncio.sleep", side_effect=fake_sleep), \
            patch.object(parser, "parse_async", AsyncMock(return_value=[])):
        asyncio.run(parser._run_batch_group(_GROUP, "prompt"))
    assert parser.semaphore.acquire(blocking=False)
    parser.semaphore.release()


# 14. LLM_BATCH_WINDOW_SEC geçersiz değerleri varsayılana döner (NaN/inf/0/negatif/sayı değil)
@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "0", "-5", "abc", "", None])
def test_invalid_batch_window_falls_back_to_default(raw):
    from src.utils.micro_batcher import parse_window_sec, DEFAULT_WINDOW_SEC
    assert parse_window_sec(raw) == DEFAULT_WINDOW_SEC == 60.0


def test_valid_batch_window_is_kept():
    from src.utils.micro_batcher import parse_window_sec
    assert parse_window_sec("30") == 30.0
    assert parse_window_sec(" 12.5 ") == 12.5


# 15. Sağlayıcı çağrısı sırasında iptal: rezervasyon başlangıca döner, CancelledError yayılır
def test_cancel_during_provider_call_releases_reservation(parser, monkeypatch):
    monkeypatch.setattr(tgp, "_current_hour_key", tgp._get_current_hour_key())
    monkeypatch.setattr(tgp, "_current_hour_cost_try", 0.0)
    monkeypatch.setattr(tgp, "_current_hour_reserved_try", 0.0)
    monkeypatch.setattr(parser, "_batch_provider_chain", lambda: ["deepseek"])
    started = {}

    async def hanging_call(provider, s, u, sc):
        started["ok"] = True
        await asyncio.sleep(30)  # iptal edilene kadar bekler

    monkeypatch.setattr(parser, "_batch_call", hanging_call)

    async def run():
        task = asyncio.ensure_future(parser._run_batch_group(_GROUP, "prompt"))
        while not started:
            await asyncio.sleep(0.01)
        assert tgp._current_hour_reserved_try == pytest.approx(tgp.ESTIMATED_COST_PER_CALL_TRY)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert tgp._current_hour_reserved_try == 0.0  # rezervasyon serbest bırakıldı
    assert parser.semaphore.acquire(blocking=False)  # semafor da bırakıldı
    parser.semaphore.release()
