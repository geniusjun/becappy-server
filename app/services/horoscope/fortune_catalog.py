"""오늘의 운세 v2 다국어 카탈로그 로드·검증·렌더링."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any, Final, Mapping
import unicodedata

from app.services.horoscope import fortune_rules, fortune_tarot
from app.services.horoscope.fortune_copy_selection import (
    VARIANT_IDS, overall_copy_route, validate_selected, validate_card_selection,
)

_RESOURCE_DIR: Final = Path(__file__).resolve().parents[2] / "resources" / "fortune"
_MANIFEST_PATH: Final = _RESOURCE_DIR / "manifest.v2.json"
_RULES_PATH: Final = _RESOURCE_DIR / "rules.v2.json"
_COPY_FILENAMES: Final = MappingProxyType(
    {
        "ko": "copy.v2.json",
        "en": "copy.v2.en.json",
        "ja": "copy.v2.ja.json",
    }
)
SUPPORTED_LOCALES: Final = tuple(_COPY_FILENAMES)
_DECILES: Final = tuple(f"d{value:02d}" for value in range(0, 100, 10))
_FLOWS: Final = (
    "start",
    "advance",
    "focus",
    "coordinate",
    "change",
    "organize",
    "recover",
    "balance",
)
_CATEGORIES: Final = ("love", "money", "work", "energy")
_COLORS: Final = (
    "red",
    "coral",
    "orange",
    "yellow",
    "green",
    "sky",
    "blue",
    "navy",
    "purple",
    "pink",
    "white",
    "beige",
)
_PLACEHOLDER_RE: Final = re.compile(r"(?:\.\.\.|\{\{|\}\}|\bTODO\b|\bTBD\b)", re.I)
_FORBIDDEN_RE: Final = re.compile(
    r"(?:힘을 써|과욕은 금물|각별히 유의|신호에 가까워|흐름이 열려|자제해야|"
    r"될 수도.{0,80}될 수도|좋을 수도.{0,80}나쁠 수도|하는 일마다|시작하는 일마다|"
    r"무엇을 해도|기대하지 않았던 이득|재물운이 좋아)"
)
_AWKWARD_COPY_RE: Final = re.compile(
    r"(?:앞서가기보다|눈에 띄는 진전|진전을 만들|서로의 의견을 무리 없이|"
    r"판단과 여유가 잘 맞아떨어)"
)
_OVERALL_DOMAIN_RE: Final = re.compile(
    r"(?:금전|지출|결제|연애|업무|과제|최종본|파일 이름|자료 분류)"
)
_OVERALL_DOMAIN_BY_LOCALE: Final = MappingProxyType(
    {
        "ko": _OVERALL_DOMAIN_RE,
        "ja": re.compile(
            r"(?:恋愛|恋人|デート|お金|金銭|出費|支払い|予算|買い物|価格|貯金|収入|"
            r"会社|職場|同僚|上司|業務|勉強|提出|締切|最終版|ファイル名)"
        ),
        "en": re.compile(
            r"\b(?:romance|money|financial|budget|"
            r"income|job|career|workplace|coworker|boss|assignment|study|deadline|filename)\b",
            re.I,
        ),
    }
)
_HANGUL_RE: Final = re.compile(r"[가-힣]")
_CJK_RE: Final = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_HEX_RE: Final = re.compile(r"#[0-9A-F]{6}")

# All locales are revised together for this release. Existing snapshots retain
# their original bundle version and already rendered text.
LEGACY_COPY_VERSIONS = MappingProxyType({
    "ko": "fortune-copy.v3-ko-editorial.1",
    "en": "fortune-copy.v3-editorial.1",
    "ja": "fortune-copy.v3-editorial.1",
})
COPY_VERSION = "fortune-copy.v8-localized.3"
FIRST_VISIT_FILE = "first-visit.v1.json"
FIRST_VISIT_IDENTITY_HASH = "e588974413014dad1c44c07c297043af28dcccbbe41b8eba15b548aa68117bed"
_CARD_COPY_FILENAMES = MappingProxyType({
    "ko": "copy.v3.json", "en": "copy.v3.en.json", "ja": "copy.v3.ja.json",
})
CONTENT_STATUS = "approved_for_production"


class FortuneCatalogError(ValueError):
    """버전 고정 카탈로그가 런타임 계약을 위반했다."""


def _overall_keys() -> set[str]:
    return {f"overall.{decile}.general" for decile in _DECILES}


def _category_keys() -> set[str]:
    return {
        f"category.{category}.{decile}.general" for category in _CATEGORIES for decile in _DECILES
    }


EXPECTED_OVERALL_KEYS = frozenset(_overall_keys())
EXPECTED_CATEGORY_KEYS = frozenset(_category_keys())


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise FortuneCatalogError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _load_json(raw: bytes, filename: str) -> dict[str, Any]:
    try:
        value = json.loads(raw, object_pairs_hook=_reject_duplicate_pairs)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise FortuneCatalogError(f"invalid JSON in {filename}: {exc}") from exc
    if not isinstance(value, dict):
        raise FortuneCatalogError(f"{filename} must contain an object")
    return value


def _exact_keys(value: Mapping[str, Any], expected: set[str], label: str) -> None:
    actual = set(value)
    if actual != expected:
        raise FortuneCatalogError(
            f"{label} keys mismatch: missing={sorted(expected - actual)}, "
            f"extra={sorted(actual - expected)}"
        )


def _text(value: Any, label: str, *, locale: str, overall: bool = False,
          legacy_tone: bool = True) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise FortuneCatalogError(f"{label} must be a trimmed non-empty string")
    if unicodedata.normalize("NFC", value) != value:
        raise FortuneCatalogError(f"{label} must use NFC normalization")
    if _PLACEHOLDER_RE.search(value):
        raise FortuneCatalogError(f"{label} contains a placeholder")
    if legacy_tone and locale == "ko" and _FORBIDDEN_RE.search(value):
        raise FortuneCatalogError(f"{label} contains forbidden fortune wording")
    if locale == "ko" and _AWKWARD_COPY_RE.search(value):
        raise FortuneCatalogError(f"{label} contains awkward Korean fortune wording")
    if "\n" in value or "\r" in value:
        raise FortuneCatalogError(f"{label} must not contain forced line breaks")
    if locale == "ko" and any(token in value for token in ("겠어", "흐름이야", "가능성이 보여", "기운이 모여")):
        raise FortuneCatalogError(f"{label} contains retired fortune tone")
    if overall and _OVERALL_DOMAIN_BY_LOCALE[locale].search(value):
        raise FortuneCatalogError(f"{label} contains category-specific wording")
    if locale != "ko" and _HANGUL_RE.search(value):
        raise FortuneCatalogError(f"{label} contains Korean script")
    if locale == "en" and _CJK_RE.search(value):
        raise FortuneCatalogError(f"{label} contains CJK script")
    return value


@dataclass(frozen=True, slots=True)
class FortuneCatalog:
    overall_by_locale: Mapping[str, Mapping[str, Mapping[str, Any]]]
    categories_by_locale: Mapping[str, Mapping[str, Mapping[str, Any]]]
    colors_by_locale: Mapping[str, Mapping[str, Mapping[str, str]]]
    manifest_hash: str
    asset_hashes: Mapping[str, str]
    readings_by_locale: Mapping[str, Mapping[str, Mapping[str, Any]]]
    first_visit_sets: tuple[Mapping[str, Any], ...]

    def render(
        self, semantic: Mapping[str, Any], locale: str = "ko", *, selected: Mapping[str, str],
    ) -> dict[str, Any]:
        if locale not in SUPPORTED_LOCALES:
            raise FortuneCatalogError(f"unsupported locale: {locale}")
        selected = validate_selected(selected)
        overall_catalog = self.overall_by_locale[locale]
        category_catalog = self.categories_by_locale[locale]
        color_catalog = self.colors_by_locale[locale]
        _exact_keys(
            {k: v for k, v in semantic.items() if k not in {"experience_version", "experience_mode", "astrology", "draw_algorithm_version"}},
            {"schema_version", "overall", "categories", "lucky_color_key"},
            "semantic result",
        )
        if semantic["schema_version"] not in (3, 4):
            raise FortuneCatalogError("semantic result schema must be 3 or 4")
        overall_semantic = semantic.get("overall")
        categories_semantic = semantic.get("categories")
        color_key = semantic.get("lucky_color_key")
        if not isinstance(overall_semantic, Mapping):
            raise FortuneCatalogError("semantic overall is required")
        _exact_keys(
            overall_semantic,
            {"score", "reading_code", "expression_route"},
            "semantic overall",
        )
        if not isinstance(categories_semantic, Mapping) or set(categories_semantic) != set(
            _CATEGORIES
        ):
            raise FortuneCatalogError("semantic categories must contain four categories")
        overall_score = _score(overall_semantic.get("score"), "semantic overall score")
        overall_decile = fortune_rules.decile_for(overall_score)
        overall_route = overall_semantic.get("expression_route")
        if semantic["schema_version"] == 4:
            expected_route = f"overall.{overall_decile}.general"
            if overall_semantic.get("reading_code") != expected_route or overall_route != expected_route:
                raise FortuneCatalogError("semantic overall score and routes do not match")
        else:
            overall_reading = _overall_reading(overall_semantic.get("reading_code"))
            expected_route = f"overall.{overall_decile}.{overall_reading['flow']}.default"
            if overall_reading["decile"] != overall_decile or overall_route != expected_route:
                raise FortuneCatalogError("semantic overall score and routes do not match")
        copy_route = overall_copy_route(overall_route)
        if copy_route not in overall_catalog:
            raise FortuneCatalogError(f"unknown overall route: {overall_route}")
        bundle = overall_catalog[copy_route]["variants"][selected["overall"]]
        rules = fortune_rules.load_rule_assets()
        rendered_categories: dict[str, Any] = {}
        for category in _CATEGORIES:
            item = categories_semantic[category]
            if not isinstance(item, Mapping):
                raise FortuneCatalogError(f"semantic category invalid: {category}")
            _exact_keys(
                item,
                {"score", "reading_code", "expression_route"},
                f"semantic category {category}",
            )
            score = _score(item.get("score"), f"semantic category score {category}")
            decile = fortune_rules.decile_for(score)
            reading = _category_reading(item.get("reading_code"), category)
            route = item.get("expression_route")
            allowed_topics = {str(slot["topic"]) for slot in rules["category_slots"][category]} | {
                "general"
            }
            if (
                reading["decile"] != decile
                or reading["topic"] not in allowed_topics
                or route != f"category.{category}.{decile}.general"
            ):
                raise FortuneCatalogError(
                    f"semantic category score and routes do not match: {category}"
                )
            if route not in category_catalog:
                raise FortuneCatalogError(f"unknown category route: {route}")
            rendered_categories[category] = {
                "text": list(category_catalog[str(route)]["variants"][selected[category]]["text"]),
            }
        if color_key not in color_catalog:
            raise FortuneCatalogError(f"unknown lucky color: {color_key}")
        color_index = min(overall_score // 10, 9)
        if semantic["schema_version"] == 4:
            expected_color = _expected_color(semantic)
        else:
            expected_color = rules["lucky_color_by_flow"][overall_reading["flow"]][color_index]
        if color_key != expected_color:
            raise FortuneCatalogError("lucky color does not match overall flow and score")
        color = color_catalog[str(color_key)]
        return {
            "overall": {
                "headline": bundle["headline"],
                "flow": list(bundle["flow"]),
                "do": bundle["do"],
                "pause": bundle["pause"],
            },
            "categories": rendered_categories,
            "lucky_color": {"key": color_key, "name": color["name"], "hex": color["hex"]},
        }


    def render_cards(
        self, semantic: Mapping[str, Any], locale: str, *, selection: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Render the draw directly: scores never select a reading or a route."""
        if locale not in SUPPORTED_LOCALES:
            raise FortuneCatalogError(f"unsupported locale: {locale}")
        state = validate_card_selection(selection)
        if semantic.get("schema_version") != 4:
            raise FortuneCatalogError("card rendering requires semantic schema 4")
        _score(semantic["overall"]["score"], "semantic overall score")
        if set(semantic["categories"]) != set(_CATEGORIES):
            raise FortuneCatalogError("semantic categories must contain four categories")
        for axis in _CATEGORIES:
            _score(semantic["categories"][axis]["score"], f"semantic category score {axis}")
        if semantic.get("experience_mode") == "first_visit":
            from copy import deepcopy
            matches = [entry for entry in self.first_visit_sets if entry["cards"] == state["cards"]]
            if len(matches) != 1:
                raise FortuneCatalogError("unknown first-visit card set")
            result = deepcopy(matches[0]["copy_by_locale"][locale])
            result["lucky_color"] = self.render_color(semantic, locale)
            return result
        readings = self.readings_by_locale[locale]
        bundles = {
            axis: readings[f"{axis}.{card['card_id']}.{card['orientation']}"]
            for axis, card in state["cards"].items()
        }
        overall = bundles["overall"]
        return {
            "overall": {"headline": overall["headline"], "flow": list(overall["flow"]),
                        "do": overall["do"], "pause": overall["pause"]},
            "categories": {axis: {"text": list(bundles[axis]["text"])} for axis in _CATEGORIES},
            "lucky_color": self.render_color(semantic, locale),
        }

    def render_color(self, semantic: Mapping[str, Any], locale: str) -> dict[str, str]:
        key = semantic["lucky_color_key"]
        if key != _expected_color(semantic):
            raise FortuneCatalogError("lucky color does not match overall score")
        color = self.colors_by_locale[locale][key]
        return {"key": key, "name": color["name"], "hex": color["hex"]}


def _score(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
        raise FortuneCatalogError(f"{label} must be an integer in [0, 100]")
    return value


def _overall_reading(value: Any) -> dict[str, str]:
    if not isinstance(value, str):
        raise FortuneCatalogError("semantic overall reading_code must be a string")
    parts = value.split(".")
    if (
        len(parts) != 4
        or parts[0] != "overall"
        or parts[1] not in _DECILES
        or parts[2] not in _FLOWS
        or parts[3] not in {"clear", "mixed"}
    ):
        raise FortuneCatalogError("invalid semantic overall reading_code")
    return {"decile": parts[1], "flow": parts[2], "context": parts[3]}


def _category_reading(value: Any, category: str) -> dict[str, str]:
    if not isinstance(value, str):
        raise FortuneCatalogError(f"semantic category reading_code must be a string: {category}")
    parts = value.split(".")
    if (
        len(parts) != 5
        or parts[0] != "category"
        or parts[1] != category
        or parts[2] not in _DECILES
        or not parts[3]
        or parts[4] not in {"clear", "mixed"}
    ):
        raise FortuneCatalogError(f"invalid semantic category reading_code: {category}")
    return {"decile": parts[2], "topic": parts[3], "context": parts[4]}


def _validate_copy(
    asset: Mapping[str, Any],
    *,
    locale: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    _exact_keys(
        asset,
        {"schema", "copy_version", "content_status", "locales", "overall", "categories", "colors"},
        "copy asset",
    )
    if asset["schema"] != "fortune-copy-v2" or asset["copy_version"] != LEGACY_COPY_VERSIONS[locale]:
        raise FortuneCatalogError("unexpected copy schema or version")
    if asset["content_status"] != CONTENT_STATUS or asset["locales"] != [locale]:
        raise FortuneCatalogError(f"v2 production catalog approval/locale mismatch: {locale}")

    overall = asset["overall"]
    categories = asset["categories"]
    colors = asset["colors"]
    if (
        not isinstance(overall, dict)
        or not isinstance(categories, dict)
        or not isinstance(colors, dict)
    ):
        raise FortuneCatalogError("copy sections must be objects")
    _exact_keys(overall, set(EXPECTED_OVERALL_KEYS), "overall routes")
    _exact_keys(categories, set(EXPECTED_CATEGORY_KEYS), "category routes")
    _exact_keys(colors, set(_COLORS), "colors")

    validated_overall: dict[str, Any] = {}
    expressions: list[str] = []
    headlines: list[str] = []
    for route, entry in overall.items():
        if not isinstance(entry, dict):
            raise FortuneCatalogError(f"{route} must be an object")
        _exact_keys(entry, {"variants"}, route)
        if not isinstance(entry["variants"], dict):
            raise FortuneCatalogError(f"{route}.variants must be an object")
        _exact_keys(entry["variants"], set(VARIANT_IDS), f"{route}.variants")
        variants = {}
        for variant, bundle in entry["variants"].items():
            validated, texts = _validate_overall_bundle(bundle, f"{route}.{variant}", locale)
            variants[variant] = validated
            # Short action labels can recur naturally; unique readings matter.
            expressions.append("\n".join(texts[:4]))
            headlines.append(texts[0])
        validated_overall[route] = MappingProxyType({"variants": MappingProxyType(variants)})

    validated_categories: dict[str, Any] = {}
    for route, entry in categories.items():
        if not isinstance(entry, dict):
            raise FortuneCatalogError(f"{route} must be an object")
        _exact_keys(entry, {"variants"}, route)
        if not isinstance(entry["variants"], dict):
            raise FortuneCatalogError(f"{route}.variants must be an object")
        _exact_keys(entry["variants"], set(VARIANT_IDS), f"{route}.variants")
        variants = {}
        for variant, block in entry["variants"].items():
            label = f"{route}.{variant}"
            if not isinstance(block, dict):
                raise FortuneCatalogError(f"{label} must be an object")
            _exact_keys(block, {"text"}, label)
            lines = block["text"]
            if not isinstance(lines, list) or len(lines) != 2:
                raise FortuneCatalogError(f"{label}.text must contain exactly two text segments")
            rendered_lines = tuple(
                _text(line, f"{label}.text[{index}]", locale=locale)
                for index, line in enumerate(lines)
            )
            # Repeated short suggestions need not be forced into awkward synonyms.
            # The interpretation and suggestion together must remain distinct.
            if rendered_lines[0] == rendered_lines[1]:
                raise FortuneCatalogError(f"{label} must contain two distinct text segments")
            expressions.append("\n".join(rendered_lines))
            variants[variant] = MappingProxyType({"text": rendered_lines})
        validated_categories[route] = MappingProxyType({"variants": MappingProxyType(variants)})

    if len(expressions) != len(set(expressions)):
        raise FortuneCatalogError(f"all {locale} fortune readings must be unique")
    if len(headlines) != len(set(headlines)):
        raise FortuneCatalogError(f"all {locale} overall headlines must be unique")

    validated_colors: dict[str, Any] = {}
    for key, color in colors.items():
        if not isinstance(color, dict):
            raise FortuneCatalogError(f"color {key} must be an object")
        _exact_keys(color, {"name", "hex"}, f"color {key}")
        name = _text(color["name"], f"color {key}.name", locale=locale)
        hex_value = color["hex"]
        if not isinstance(hex_value, str) or not _HEX_RE.fullmatch(hex_value):
            raise FortuneCatalogError(f"invalid color hex: {key}")
        validated_colors[key] = MappingProxyType({"name": name, "hex": hex_value})
    return validated_overall, validated_categories, validated_colors


def _validate_overall_bundle(
    bundle: Any, route: str, locale: str, *, fortune_tone: bool = False,
    paragraph_copy: bool = False,
) -> tuple[Mapping[str, Any], tuple[str, ...]]:
    if not isinstance(bundle, dict):
        raise FortuneCatalogError(f"{route} must be an object")
    _exact_keys(bundle, {"headline", "flow", "do", "pause"}, route)
    flow = bundle["flow"]
    expected = 2 if paragraph_copy else 3
    if not isinstance(flow, list) or len(flow) != expected:
        raise FortuneCatalogError(f"{route}.flow must contain exactly {'two' if paragraph_copy else 'three'} text segments")
    headline = _text(bundle["headline"], f"{route}.headline", locale=locale, overall=not fortune_tone, legacy_tone=not paragraph_copy)
    rendered_flow = tuple(
        _text(sentence, f"{route}.flow[{index}]", locale=locale, overall=not fortune_tone, legacy_tone=not paragraph_copy)
        for index, sentence in enumerate(flow)
    )
    do = _text(bundle["do"], f"{route}.do", locale=locale, overall=not fortune_tone, legacy_tone=not paragraph_copy)
    pause = _text(bundle["pause"], f"{route}.pause", locale=locale, overall=not fortune_tone, legacy_tone=not paragraph_copy)
    validated = MappingProxyType(
        {
            "headline": headline,
            "flow": rendered_flow,
            "do": do,
            "pause": pause,
        }
    )

    return validated, (headline, *rendered_flow, do, pause)


def _validate_card_copy(asset: Mapping[str, Any], *, locale: str, colors: Mapping[str, Any]) -> dict[str, Any]:
    _exact_keys(asset, {"schema", "copy_version", "content_status", "locales", "readings", "colors"}, "card copy")
    if asset["schema"] != "fortune-copy-v3" or asset["copy_version"] != COPY_VERSION:
        raise FortuneCatalogError("unexpected card copy schema or version")
    if asset["content_status"] != "agent_reviewed" or asset["locales"] != [locale]:
        raise FortuneCatalogError("card copy review/locale mismatch")
    if asset["colors"] != colors:
        raise FortuneCatalogError("card copy must preserve legacy colors")
    if not isinstance(asset["readings"], dict):
        raise FortuneCatalogError("card readings must be an object")
    _exact_keys(asset["readings"], set(fortune_tarot.READING_KEYS), "card readings")
    result = {}
    for key, bundle in asset["readings"].items():
        axis = key.split(".", 1)[0]
        if axis == "overall":
            validated, _ = _validate_overall_bundle(
                bundle, key, locale, fortune_tone=True, paragraph_copy=True,
            )
            segments = validated["flow"]
        else:
            if not isinstance(bundle, dict):
                raise FortuneCatalogError(f"{key}: category bundle must be an object")
            _exact_keys(bundle, {"text"}, key)
            lines = bundle["text"]
            allowed = {3} if axis == "love" else {2} if axis == "work" else {1, 2}
            if not isinstance(lines, list) or len(lines) not in allowed:
                raise FortuneCatalogError(f"{key}: invalid editorial paragraph count")
            segments = tuple(_text(text, key, locale=locale, legacy_tone=False) for text in lines)
            validated = MappingProxyType({"text": segments})
        if any(not paragraph.endswith((".", "!", "?", "。", "！", "？")) for paragraph in segments):
            raise FortuneCatalogError(f"{key}: paragraphs must end with sentence punctuation")
        serialized = json.dumps(bundle, ensure_ascii=False)
        if re.search(r"타로|タロット|tarot|major\.[a-z_]+|(?:cups|swords|wands|pentacles)\.\d", serialized, re.I):
            raise FortuneCatalogError(f"{key}: internal card wording leaked")
        result[key] = validated
    return result


def _load_catalog(resource_dir: Path) -> FortuneCatalog:
    manifest_path = resource_dir / _MANIFEST_PATH.name
    manifest_raw = manifest_path.read_bytes()
    manifest = _load_json(manifest_raw, manifest_path.name)
    _exact_keys(manifest, {"schema", "assets"}, "manifest")
    if manifest["schema"] != "fortune-manifest-v2":
        raise FortuneCatalogError("unexpected manifest schema")
    assets = manifest["assets"]
    if not isinstance(assets, dict):
        raise FortuneCatalogError("manifest assets must be an object")
    expected_assets = {_RULES_PATH.name, *_COPY_FILENAMES.values(),
                       *_CARD_COPY_FILENAMES.values(), fortune_tarot.FILENAME, FIRST_VISIT_FILE}
    _exact_keys(assets, expected_assets, "manifest assets")
    parsed: dict[str, dict[str, Any]] = {}
    hashes: dict[str, str] = {}
    for filename in sorted(expected_assets):
        metadata = assets[filename]
        if not isinstance(metadata, dict):
            raise FortuneCatalogError(f"manifest metadata invalid: {filename}")
        _exact_keys(metadata, {"sha256"}, f"manifest {filename}")
        raw = (resource_dir / filename).read_bytes()
        actual = sha256(raw).hexdigest()
        if metadata["sha256"] != actual:
            raise FortuneCatalogError(f"sha256 mismatch for {filename}")
        parsed[filename] = _load_json(raw, filename)
        hashes[filename] = actual
    overall_by_locale: dict[str, Any] = {}
    categories_by_locale: dict[str, Any] = {}
    colors_by_locale: dict[str, Any] = {}
    for locale, filename in _COPY_FILENAMES.items():
        overall, categories, colors = _validate_copy(parsed[filename], locale=locale)
        overall_by_locale[locale] = MappingProxyType(overall)
        categories_by_locale[locale] = MappingProxyType(categories)
        colors_by_locale[locale] = MappingProxyType(colors)
    readings_by_locale = {
        locale: MappingProxyType(_validate_card_copy(
            parsed[filename], locale=locale, colors=parsed[_COPY_FILENAMES[locale]]["colors"],
        )) for locale, filename in _CARD_COPY_FILENAMES.items()
    }
    try:
        fortune_tarot.validate_editorial(
            parsed[fortune_tarot.FILENAME],
            {locale: parsed[filename] for locale, filename in _CARD_COPY_FILENAMES.items()},
            version=COPY_VERSION,
        )
    except fortune_tarot.TarotEditorialError as exc:
        raise FortuneCatalogError(str(exc)) from exc
    return FortuneCatalog(
        overall_by_locale=MappingProxyType(overall_by_locale),
        categories_by_locale=MappingProxyType(categories_by_locale),
        colors_by_locale=MappingProxyType(colors_by_locale),
        manifest_hash=sha256(manifest_raw).hexdigest(),
        asset_hashes=MappingProxyType(hashes),
        readings_by_locale=MappingProxyType(readings_by_locale),
        first_visit_sets=_validate_first_visit(parsed[FIRST_VISIT_FILE], readings_by_locale),
    )


@lru_cache(maxsize=1)
def _load_default_catalog() -> FortuneCatalog:
    return _load_catalog(_RESOURCE_DIR)


def load_catalog(resource_dir: Path | None = None) -> FortuneCatalog:
    return _load_default_catalog() if resource_dir is None else _load_catalog(Path(resource_dir))


def render_all(
    semantic: Mapping[str, Any], *, selected: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """승인된 카탈로그가 지원하는 모든 언어의 고정 snapshot을 반환한다."""

    catalog = load_catalog()
    return {
        locale: catalog.render(semantic, locale, selected=selected)
        for locale in SUPPORTED_LOCALES
    }


def render_cards_all(
    semantic: Mapping[str, Any], *, selection: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    catalog = load_catalog()
    return {locale: catalog.render_cards(semantic, locale, selection=selection)
            for locale in SUPPORTED_LOCALES}


def recolor_snapshot(
    copies: Mapping[str, Any], semantic: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Preserve all previously displayed prose; recompute only score-derived color."""
    from copy import deepcopy
    if set(copies) != set(SUPPORTED_LOCALES):
        raise FortuneCatalogError("card snapshot requires all three locales")
    catalog = load_catalog()
    result = {}
    for locale in SUPPORTED_LOCALES:
        snapshot = copies[locale]
        if not isinstance(snapshot, Mapping) or set(snapshot) != {"overall", "categories", "lucky_color"}:
            raise FortuneCatalogError("invalid card copy snapshot")
        result[locale] = {"overall": deepcopy(snapshot["overall"]),
                          "categories": deepcopy(snapshot["categories"]),
                          "lucky_color": catalog.render_color(semantic, locale)}
    return result


def _expected_color(semantic: Mapping[str, Any]) -> str:
    from app.services.horoscope.fortune_scores import COLORS, RULE_VERSION
    if "experience_version" in semantic:
        if semantic["experience_version"] != RULE_VERSION:
            raise FortuneCatalogError("unsupported experience version")
        astrology = semantic.get("astrology", {})
        if astrology.get("reference_timezone") != "UTC":
            raise FortuneCatalogError("invalid astrology reference timezone")
        key = astrology.get("semantic", {}).get("lucky_color_key")
        if key not in _COLORS:
            raise FortuneCatalogError("invalid astrology lucky color")
        return "orange" if key == "coral" else key
    score = _score(semantic["overall"]["score"], "semantic overall score")
    return COLORS[min(score // 10, 9)]


def _validate_first_visit(
    asset: Any, readings_by_locale: Mapping[str, Mapping[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
    _exact_keys(asset, {"version", "sets"}, "first visit")
    if asset["version"] != "fortune-first-visit.v1" or not isinstance(asset["sets"], list) or len(asset["sets"]) != 6:
        raise FortuneCatalogError("first visit requires six complete sets")
    seen_ids, seen_cards = set(), set()
    for entry in asset["sets"]:
        _exact_keys(entry, {"id", "cards", "copy_by_locale"}, "first visit set")
        if not isinstance(entry["id"], str) or not entry["id"] or entry["id"] in seen_ids:
            raise FortuneCatalogError("duplicate/invalid first visit id")
        seen_ids.add(entry["id"])
        validate_card_selection({"version": "fortune-selection.v4", "day": "2026-09-12", "cards": entry["cards"]})
        card_key = json.dumps(entry["cards"], sort_keys=True)
        if card_key in seen_cards:
            raise FortuneCatalogError("duplicate first visit card set")
        seen_cards.add(card_key)
        _exact_keys(entry["copy_by_locale"], set(SUPPORTED_LOCALES), "first visit locales")
        for locale, copy in entry["copy_by_locale"].items():
            _exact_keys(copy, {"overall", "categories"}, "first visit copy")
            _validate_overall_bundle(copy["overall"], entry["id"], locale, fortune_tone=True, paragraph_copy=True)
            _exact_keys(copy["categories"], set(_CATEGORIES), "first visit categories")
            for axis, card in entry["cards"].items():
                key = f"{axis}.{card['card_id']}.{card['orientation']}"
                canonical = readings_by_locale[locale][key]
                actual = copy["overall"] if axis == "overall" else copy["categories"][axis]
                expected = {name: list(value) if isinstance(value, tuple) else value
                            for name, value in canonical.items()}
                if actual != expected:
                    raise FortuneCatalogError(f"{entry['id']}/{locale}/{axis}: first visit differs from canonical copy")
    identity = [{"id": entry["id"], "cards": entry["cards"]} for entry in asset["sets"]]
    if sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest() != FIRST_VISIT_IDENTITY_HASH:
        raise FortuneCatalogError("first visit identities differ from the approved six sets")
    return tuple(asset["sets"])


def first_visit_selection(*, birth_date, today) -> dict[str, Any]:
    from copy import deepcopy
    from app.services.horoscope.fortune_copy_selection import DRAW_ALGORITHM_VERSION
    sets = load_catalog().first_visit_sets
    seed = f"{DRAW_ALGORITHM_VERSION}|{birth_date.isoformat()}|{today.isoformat()}|first_visit"
    scale = 1 << 256
    limit = scale - scale % len(sets)
    counter = 0
    while True:
        value = int.from_bytes(sha256(f"{seed}|{counter}".encode("ascii")).digest(), "big")
        if value < limit:
            chosen = sets[value % len(sets)]
            return {"version": "fortune-selection.v4", "day": today.isoformat(), "cards": deepcopy(chosen["cards"])}
        counter += 1
