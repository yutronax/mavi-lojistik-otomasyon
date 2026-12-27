import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from src.utils.phone_utils import mask_phones, unmask
from text_gen_parser import TextGenParser


class _VehicleMatcher:
    def get_relevant_rules(self, message):
        return []

    def find_match(self, context, per_route=False):
        return None

    def has_kasa_hint(self, context):
        return False


class _CityValidator:
    def get_loc_context(self, message):
        return "Locations found"

    def validate(self, city, district):
        return city, district


def _response(content):
    choice = SimpleNamespace(
        finish_reason="stop",
        message=SimpleNamespace(content=content),
    )
    return SimpleNamespace(
        choices=[choice],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
    )


class _DeepSeekClient:
    def __init__(self, content, prompts):
        self.content = content
        self.prompts = prompts
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs):
        self.prompts.append(kwargs["messages"][1]["content"])
        return _response(self.content)

    async def close(self):
        return None


def _parser(content=None, prompts=None):
    parser = TextGenParser.__new__(TextGenParser)
    parser.vehicle_matcher = _VehicleMatcher()
    parser.city_validator = _CityValidator()
    parser.semaphore = threading.Semaphore(1)
    parser.model_robust = "deepseek-v4-flash"
    parser.fallback_models = []
    parser.neighborhood_cache = {}
    parser._track_spend = lambda *args: None
    if content is not None:
        parser._get_deepseek_client = lambda: _DeepSeekClient(content, prompts)
    return parser


def _route(isim="Firma"):
    return {
        "nereden_il": "ANKARA",
        "nereden_ilce": "",
        "nereye_il": "ISTANBUL",
        "nereye_ilce": "",
        "type": "TIR",
        "isim": isim,
    }


def test_mask_unmask_round_trip():
    text = "Ara 0532 123 45 67 veya +90 555 987 65 43."
    masked, mapping = mask_phones(text)
    assert unmask(masked, mapping) == text


@pytest.mark.parametrize("phone", [
    "0532 123 45 67",
    "05321234567",
    "+90 532 123 45 67",
    "+905321234567",
    "532-123-45-67",
    "(0532) 123 45 67",
    "0 532 123 45 67",
    "0090 532 123 45 67",
    "+90 (532) 123 45 67",
    "5321234567",
    "0212 123 45 67",
    "0 (532) 123 45 67",
    "532 123 4567",
    "0532.123.45.67",
    "+90-532-123-45-67",
    "+90 212 123 45 67",
    "0 216 123 45 67",
    "444 1 234",
])
def test_supported_phone_formats(phone):
    masked, mapping = mask_phones(f"İletişim {phone}")
    assert masked == "İletişim [TEL1]"
    assert mapping["[TEL1]"] == phone


def test_multiple_and_repeated_phones():
    text = "0532 123 45 67, 0555 987 65 43, 0532 123 45 67"
    masked, mapping = mask_phones(text)
    assert masked == "[TEL1], [TEL2], [TEL1]"
    assert unmask(masked, mapping) == text


def test_non_phone_numbers_are_not_masked():
    text = "25 ton, 24 tonluk, 15.000 TL, 15000₺, 27.12.2026, 14:30, 34 ABC 123, 850 km, ilan 123456"
    masked, mapping = mask_phones(text)
    assert masked == text
    assert mapping == {}


@pytest.mark.parametrize("text", [
    "150.000 TL",
    "3.500 kg",
    "2026",
    "34 ABC 1234",
    "TR33 0006 1005 1978",
])
def test_additional_non_phone_numbers_are_not_masked(text):
    assert mask_phones(text) == (text, {})


@pytest.mark.parametrize("text", [
    "tel:05321234567",
    "Tel05321234567",
])
def test_phone_adjacent_to_text_is_masked(text):
    masked, mapping = mask_phones(text)
    assert masked.endswith("[TEL1]")
    assert mapping["[TEL1]"] == "05321234567"


def test_single_prompt_masks_phone_and_output_preserves_it(monkeypatch):
    prompts = []
    content = json.dumps({"routes": [_route()]})
    parser = _parser(content, prompts)
    monkeypatch.setenv("LLM_MASK_PHONES", "true")
    message = "ANKARA ISTANBUL TIR, iletişim 0532 123 45 67"
    result = asyncio.run(parser.parse_async(message))
    assert "0532 123 45 67" not in prompts[0]
    assert "05321234567" not in prompts[0]
    assert "[TEL1]" in prompts[0]
    assert result[0]["telefon"] == "05321234567"
    assert "0532 123 45 67" in result[0]["body"]
    assert "0532 123 45 67" in result[0]["aciklama"]


def test_single_output_same_with_flag_on_and_off(monkeypatch):
    content = json.dumps({"routes": [_route()]})
    message = "ANKARA ISTANBUL TIR, iletişim 0532 123 45 67"
    monkeypatch.setenv("LLM_MASK_PHONES", "true")
    enabled = asyncio.run(_parser(content, []).parse_async(message))[0]
    monkeypatch.setenv("LLM_MASK_PHONES", "false")
    disabled = asyncio.run(_parser(content, []).parse_async(message))[0]
    for key in ("telefon", "body", "aciklama"):
        assert enabled[key] == disabled[key]


def test_batch_masks_five_phones_and_keeps_each_output(monkeypatch):
    parser = _parser()
    captured = []

    async def run_group(group, prompt):
        captured.append(prompt)
        return {pos: [_route()] for pos in range(1, 6)}, []

    parser._run_batch_group = run_group
    monkeypatch.setenv("LLM_MASK_PHONES", "true")
    items = [
        {"id": index, "text": f"ANKARA ISTANBUL TIR 05{30 + index} 123 45 67"}
        for index in range(1, 6)
    ]
    result = asyncio.run(parser.parse_batch_async(items))
    for index in range(1, 6):
        phone = f"05{30 + index} 123 45 67"
        assert phone not in captured[0]
        assert result[index][0]["telefon"] == phone.replace(" ", "")
        assert phone in result[index][0]["body"]


def test_llm_placeholder_is_unmasked(monkeypatch):
    prompts = []
    content = json.dumps({"routes": [_route("[TEL1]")]})
    parser = _parser(content, prompts)
    monkeypatch.setenv("LLM_MASK_PHONES", "true")
    result = asyncio.run(parser.parse_async("ANKARA ISTANBUL TIR 0532 123 45 67"))
    assert result[0]["isim"] == "0532 123 45 67"


def test_disabled_flag_sends_original_phone(monkeypatch):
    prompts = []
    parser = _parser(json.dumps({"routes": [_route()]}), prompts)
    monkeypatch.setenv("LLM_MASK_PHONES", "false")
    asyncio.run(parser.parse_async("ANKARA ISTANBUL TIR 0532 123 45 67"))
    assert "0532 123 45 67" in prompts[0]
    assert "[TEL1]" not in prompts[0]
