import pytest

from services.ai_model_catalog import build_catalog, parse_meter


@pytest.mark.parametrize("meter, expected", [
    ("5.4 inp Gl 1M Tokens", ("5.4", "global", "input")),
    ("5.4 cd inp Dz 1M Tokens", ("5.4", "datazone", "cached_input")),
    ("Grok-4 Outp glbl Tokens", ("grok 4", "global", "output")),
    ("gpt4omini-rt-txt1217 cchd Inp DZn Tokens", None),
    ("o4-mini 0416 cached Inp regnl Tokens", ("o4 mini 0416", "regional", "cached_input")),
    ("Phi-3-Small-128K-Instruct-Input Tokens", ("phi 3 small 128k instruct", "standard", "input")),
    ("6.1-sol LongCo Opt Std DZ 1M Tokens", None),
    ("GPT 5 Nano Batch Inpt cchd Glbl 1M Tokens", None),
    ("56luna LoCo CdWr12h Dz 1M Tokens", None),
    ("56luna LoCo Cd Inp Fl Gl 1M Tokens", None),
    ("gpt4omini-aud1217-txt Inp glbl Tokens", None),
    ("Llama3.3 70b-IN-FT Tokens", None),
])
def test_parse_meter_handles_real_foundry_names(meter, expected):
    assert parse_meter(meter) == expected


def test_build_catalog_normalizes_units_and_requires_input_and_output():
    items = [
        {"productName": "Azure OpenAI GPT5", "meterName": "5.4 inp Gl 1M Tokens", "unitOfMeasure": "1M", "retailPrice": 2.5},
        {"productName": "Azure OpenAI GPT5", "meterName": "5.4 opt Gl 1M Tokens", "unitOfMeasure": "1M", "retailPrice": 15},
        {"productName": "Azure Phi Models", "meterName": "Phi-4-Input Tokens", "unitOfMeasure": "1K", "retailPrice": 0.000125},
        {"productName": "Azure OpenAI Media", "meterName": "gpt img inp Gl 1M Tokens", "unitOfMeasure": "1M", "retailPrice": 5},
    ]
    assert build_catalog(items) == {("OpenAI GPT5", "5.4", "global"): {"input": 0.0025, "output": 0.015}}
