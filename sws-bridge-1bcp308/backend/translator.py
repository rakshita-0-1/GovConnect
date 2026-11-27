"""Translate SWS canonical fields using the adjacent rules.json contract."""
from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

RULES_PATH = Path(__file__).resolve().with_name("rules.json")


def _rules() -> dict[str, Any]:
    with RULES_PATH.open(encoding="utf-8-sig") as file:
        rules = json.load(file)
    if not isinstance(rules, dict):
        raise ValueError("rules.json must contain a JSON object")
    return rules


def _department(rules: dict, dept_code: str) -> tuple[str, dict]:
    code = dept_code.strip().upper()
    config = rules.get("departments", {}).get(code)
    if not isinstance(config, dict):
        raise ValueError(f"Unknown department: {dept_code!r}")
    return code, config


def _mappings(rules: dict, code: str, config: dict) -> dict:
    mappings = rules.get("field_mappings", {}).get(code)
    if mappings is None:
        mappings = config.get("field_mappings", config.get("mappings"))
    if not isinstance(mappings, dict):
        raise ValueError(f"Missing field mappings for {code}")
    for legacy, spec in mappings.items():
        if not isinstance(legacy, str) or not isinstance(spec, dict) or not isinstance(spec.get("canonical"), str):
            raise ValueError(f"Invalid mapping for {code}.{legacy}")
    return mappings


def _convert(value: Any, spec: dict, reverse: bool) -> Any:
    if "multiplier" not in spec:
        return value
    try:
        if isinstance(value, bool):
            raise ValueError("Boolean is not a numeric field")
        number = Decimal(str(value))
        multiplier = Decimal(str(spec["multiplier"]))
        digits = spec.get("round_digits", 2)
        if not number.is_finite() or not multiplier.is_finite() or multiplier <= 0:
            raise ValueError("Invalid number or multiplier")
        if type(digits) is not int or not 0 <= digits <= 12:
            raise ValueError("Invalid round_digits")
        result = number / multiplier if reverse else number * multiplier
        return float(result.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, OverflowError) as exc:
        raise ValueError(f"Cannot convert numeric value {value!r}") from exc


def to_legacy(dept_code: str, canonical_data: dict) -> dict:
    rules = _rules()
    code, config = _department(rules, dept_code)
    return {
        legacy: _convert(canonical_data[spec["canonical"]], spec, False)
        for legacy, spec in _mappings(rules, code, config).items()
        if spec["canonical"] in canonical_data
    }


def to_canonical(dept_code: str, legacy_payload: dict) -> dict:
    rules = _rules()
    code, config = _department(rules, dept_code)
    return {
        spec["canonical"]: _convert(legacy_payload[legacy], spec, True)
        for legacy, spec in _mappings(rules, code, config).items()
        if legacy in legacy_payload
    }


def get_affected_departments(changed_fields: list[str]) -> list[str]:
    rules = _rules()
    result = []
    for field in changed_fields:
        for code in rules.get("routing_rules", {}).get(field, []):
            _department(rules, code)
            if code not in result:
                result.append(code)
    return result


def get_prerequisites(dept_code: str) -> list[str]:
    rules = _rules()
    _, config = _department(rules, dept_code)
    return list(config.get("prerequisites", []))


def get_department_endpoint(dept_code: str) -> str:
    rules = _rules()
    code, config = _department(rules, dept_code)
    endpoint = config.get("submit_endpoint")
    if not isinstance(endpoint, str) or not endpoint:
        raise ValueError(f"Missing submit_endpoint for {code}")
    return endpoint


def _self_test() -> None:
    sample = {
        "enterprise_name": "Demo Works", "manager_name": "Ravi",
        "power_kw": 10, "risk_category": "Green", "plot_area_sqm": 1200,
    }
    expected = {
        "KSPCB": {"unit_title": "Demo Works", "occupier_name": "Ravi",
                  "emission_grade": "Green", "site_area": 1200},
        "BESCOM": {"consumer_firm": "Demo Works", "authorized_signatory": "Ravi",
                   "sanctioned_load_kw": 10},
        "FACTORIES": {"factory_name": "Demo Works", "person_looking_over": "Ravi",
                      "hazard_level": "Green", "floor_area_sqm": 1200,
                      "installed_hp": 13.41},
    }
    for code, payload in expected.items():
        assert to_legacy(code, sample) == payload, code
        restored = to_canonical(code, {**payload, "extra": "ignored"})
        assert restored == {key: sample[key] for key in restored}
        assert len(restored) == len(payload)
    assert to_legacy("FACTORIES", {"power_kw": 10}) == {"installed_hp": 13.41}
    assert get_affected_departments(["power_kw", "risk_category"]) == [
        "BESCOM", "FACTORIES", "KSPCB"
    ]
    for code, port in (("KSPCB", 8001), ("BESCOM", 8002), ("FACTORIES", 8003)):
        assert get_department_endpoint(code) == f"http://127.0.0.1:{port}/mock/{code}/submit"
        assert get_prerequisites(code) == ([] if code == "KSPCB" else ["KSPCB"])
    print("Translator self-test passed.")


if __name__ == "__main__":
    _self_test()
