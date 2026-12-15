"""Write the entity translations into custom_components/rusthinq from the installed ildevice-homeassistant.

usage: python tools/sync_translations.py [--check]

Entity names and states come from ildevice-translations, which `ildevice_ha.entity_translations` (the version this
repository pins) turns into Home Assistant's `entity` section. This integration's own entities, the `status_*` keys,
stay as they are in its files. strings.json and translations/en.json get the English section, and
translations/<lang>.json the one of its language; their other sections are kept. With --check nothing is written,
and the exit status says whether a file is out of date.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from ildevice_ha.entity_translations import entity_translations

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "rusthinq"
OWN = "status_"


def own_entities(entity: dict) -> dict:
    """This integration's own entries of an `entity` section."""
    return {platform: {key: value for key, value in keys.items() if key.startswith(OWN)}
            for platform, keys in entity.items()}


def merged(language: str, current: dict) -> dict:
    entity = entity_translations(language)
    for platform, keys in own_entities(current).items():
        for key, value in keys.items():
            if key in entity.get(platform, {}):
                sys.exit(f"ildevice-translations now has entity.{platform}.{key}: rename this integration's entity")
            entity.setdefault(platform, {})[key] = value
    return {platform: dict(sorted(keys.items())) for platform, keys in sorted(entity.items()) if keys}


def render(path: Path, language: str) -> str:
    document = json.loads(path.read_text(encoding="utf-8"))
    document["entity"] = merged(language, document.get("entity", {}))
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def main(argv: list[str]) -> int:
    check = argv == ["--check"]
    if argv and not check:
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    targets = [(COMPONENT / "strings.json", "en")]
    targets += [(path, path.stem) for path in sorted((COMPONENT / "translations").glob("*.json"))]
    stale = []
    for path, language in targets:
        text = render(path, language)
        if path.read_text(encoding="utf-8") != text:
            stale.append(path.relative_to(ROOT))
            if not check:
                path.write_text(text, encoding="utf-8")
    for path in stale:
        print(f"{'out of date' if check else 'updated'}: {path}")
    return 1 if check and stale else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
