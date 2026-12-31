"""Every translation file must match the English source key for key.

Home Assistant falls back to raw keys when a translation is missing, so a
language file that lags behind en.json shows users broken setup screens.
"""

import ast
import json
import re
from pathlib import Path

import pytest

COMPONENT_DIR = Path(__file__).parent.parent / "custom_components" / "exaviz"
TRANSLATIONS_DIR = COMPONENT_DIR / "translations"
PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")
LANGUAGE_FILES = sorted(TRANSLATIONS_DIR.glob("*.json"))


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _leaves(tree: dict, prefix: str = "") -> dict[str, str]:
    leaves = {}
    for key, value in tree.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            leaves.update(_leaves(value, f"{path}."))
        else:
            leaves[path] = value
    return leaves


EN_LEAVES = _leaves(_load(TRANSLATIONS_DIR / "en.json"))


def test_strings_json_equals_en_json():
    assert _load(COMPONENT_DIR / "strings.json") == _load(TRANSLATIONS_DIR / "en.json")


@pytest.mark.parametrize("path", LANGUAGE_FILES, ids=lambda p: p.stem)
def test_translation_has_same_keys_as_english(path):
    leaves = _leaves(_load(path))
    assert sorted(set(EN_LEAVES) - set(leaves)) == [], "missing keys"
    assert sorted(set(leaves) - set(EN_LEAVES)) == [], "extra keys"


@pytest.mark.parametrize("path", LANGUAGE_FILES, ids=lambda p: p.stem)
def test_translation_keeps_english_placeholders(path):
    leaves = _leaves(_load(path))
    mismatched = {
        key: (sorted(PLACEHOLDER_RE.findall(value)), sorted(PLACEHOLDER_RE.findall(EN_LEAVES[key])))
        for key, value in leaves.items()
        if key in EN_LEAVES
        and set(PLACEHOLDER_RE.findall(value)) != set(PLACEHOLDER_RE.findall(EN_LEAVES[key]))
    }
    assert mismatched == {}


# --- error messages -----------------------------------------------------------

_HA_ERRORS = {
    "HomeAssistantError", "ServiceValidationError", "UpdateFailed",
    "ConfigEntryNotReady", "ConfigEntryError", "ConfigEntryAuthFailed",
}


def _calls(name: str):
    """(file:line, call) for each call of `name` in the integration."""
    for path in sorted(COMPONENT_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == name:
                yield f"{path.name}:{node.lineno}", node


def test_no_error_carries_untranslated_text():
    assert [where for name in _HA_ERRORS for where, _ in _calls(name)] == []


def test_every_error_has_its_message_and_placeholders():
    """HA shows the bare key for a missing message, and the raw {name} for a
    missing placeholder."""
    messages = _load(COMPONENT_DIR / "strings.json")["exceptions"]
    used = set()
    for where, call in _calls("translated_error"):
        key = call.args[1]
        if not isinstance(key, ast.Constant):
            assert where.startswith("coordinator.py"), where  # _contract_lost(key)
            continue
        used.add(key.value)
        wanted = set(PLACEHOLDER_RE.findall(messages[key.value]["message"]))
        assert {k.arg for k in call.keywords} == wanted, where
    for path in COMPONENT_DIR.glob("*.py"):
        used |= set(re.findall(r'_contract_lost\("(\w+)"\)', path.read_text(encoding="utf-8")))
    assert used == set(messages)
