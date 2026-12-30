"""Pure title normalisation helpers for the identity pipeline.

Extracted from ``identity.py`` in v0.1.204 to shrink the monolith and isolate
string-only, memoized helpers from DB / network / CatalogItem orchestration.

All public names are re-exported from ``app.services.identity`` for backward
compatibility with existing imports and tests.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from app.catalog import clean_base_title
from app.memo import memoize, memoize_list

__all__ = [
    '_release_year_hint',
    '_BINDING_VERSION',
    '_DISPLAY_CLOSERS',
    '_DISPLAY_STRUCTURED_CLASSES',
    '_EDITION_TAIL',
    '_IGDB_METADATA_SCHEMA_VERSION',
    '_LOCAL_BARE_EDITION_TAIL',
    '_LOCAL_CHILLAS_PREFIX',
    '_LOCAL_COMPLETE_PACK_TAIL',
    '_LOCAL_DIGITAL_DELUXE_TAIL',
    '_LOCAL_DOWNLOAD_SIZE_TAIL',
    '_LOCAL_EDITION_PROTECTED',
    '_LOCAL_EMULATOR_TAIL',
    '_LOCAL_LATEST_TAIL',
    '_LOCAL_MONKEY_REPACK_TAIL',
    '_LOCAL_MULTI_TAIL',
    '_LOCAL_NAMED_EDITION_TAIL',
    '_LOCAL_REPACK_TAIL',
    '_LOCAL_SAFE_ADDON_MARKER',
    '_LOCAL_SAFE_PLUS_ADDON',
    '_LOCAL_SEASON_PARENT_ALLOWLIST',
    '_LOCAL_SINGLE_WORD_PARENT_ALLOWLIST',
    '_LOCAL_SMP_TECH_PAREN_TAIL',
    '_LOCAL_TECH_PAREN_TAIL',
    '_LOOKUP_ABBREVIATION_RULES',
    '_LOOKUP_ADULT_MARKER_TAIL',
    '_LOOKUP_ANCILLARY_PLUS_TAIL',
    '_LOOKUP_ANY_DLC_BUNDLE_MARKER',
    '_LOOKUP_AOE3_BUNDLE',
    '_LOOKUP_AOE_HD_REORDER',
    '_LOOKUP_AOE_HD_RISE',
    '_LOOKUP_BARE_BUILD_TAIL',
    '_LOOKUP_BARE_SEMVER_TAIL',
    '_LOOKUP_BLOCKED_PARENT_SUFFIX',
    '_LOOKUP_BRACKET_NOISE',
    '_LOOKUP_BUILDS_TAIL',
    '_LOOKUP_BUILD_TAIL',
    '_LOOKUP_B_PREFIX_BUILD_TAIL',
    '_LOOKUP_COLLECTION_TAIL',
    '_LOOKUP_COMMA_VERSION_REMAINDER',
    '_LOOKUP_COMPLETE_SEASON_EPISODES_TAIL',
    '_LOOKUP_COMPLETE_SET_TAIL',
    '_LOOKUP_DANGLING_BUILD_GROUP',
    '_LOOKUP_DANGLING_LANGUAGE_WORDS',
    '_LOOKUP_DANGLING_LANG_GROUP',
    '_LOOKUP_DANGLING_MIXED_LANGUAGE_GROUP',
    '_LOOKUP_DANGLING_OPENXCOM',
    '_LOOKUP_DANGLING_SIZE',
    '_LOOKUP_DANGLING_TECH_BRACKET',
    '_LOOKUP_DANGLING_TECH_TAG',
    '_LOOKUP_DASH_VERSION_TAIL',
    '_LOOKUP_DEDICATED_SERVER_TAIL',
    '_LOOKUP_DIAGNOSTIC_PARENT_RULES',
    '_LOOKUP_DLC_TAIL',
    '_LOOKUP_DUPLICATE_NUMERAL',
    '_LOOKUP_EDITION_SHORT_TAIL',
    '_LOOKUP_EDITION_TAIL',
    '_LOOKUP_EMU_MARKER',
    '_LOOKUP_EXACT_FAMILY_ALIAS_RULES',
    '_LOOKUP_FALLBACK_ACRONYM_GROUP',
    '_LOOKUP_FALLBACK_BUNDLE',
    '_LOOKUP_FALLBACK_COMPLETE_SEASON_TAIL',
    '_LOOKUP_FALLBACK_CONTENT_SUFFIX',
    '_LOOKUP_FALLBACK_EDITION',
    '_LOOKUP_FALLBACK_NONDIGIT_VERSION_GROUP',
    '_LOOKUP_FALLBACK_PACK_GROUP',
    '_LOOKUP_FALLBACK_PC_TAIL',
    '_LOOKUP_FALLBACK_UPDATE_TAIL',
    '_LOOKUP_FALLBACK_VR_TAIL',
    '_LOOKUP_FINAL_STATE_GROUP',
    '_LOOKUP_FITGIRL_FIRST_REPACK_GROUP',
    '_LOOKUP_FITGIRL_FIX_SUFFIX',
    '_LOOKUP_FITGIRL_GAME_SUFFIX',
    '_LOOKUP_FREE_DOWNLOAD_TAIL',
    '_LOOKUP_FULL_GAME_BUNDLE_MARKER',
    '_LOOKUP_FUZZY_PROTECTED_MARKERS',
    '_LOOKUP_HASH_BUILD_GROUP',
    '_LOOKUP_INLINE_ACRONYM_MARKER',
    '_LOOKUP_LANGUAGE_ADDED_GROUP',
    '_LOOKUP_LEADING_ACRONYM_PREFIX',
    '_LOOKUP_LEADING_COLLECTION_TAG',
    '_LOOKUP_MARKETING_EDITION_TAIL',
    '_LOOKUP_NONSEP_ANCILLARY_TAIL',
    '_LOOKUP_NORMALIZER_VERSION',
    '_LOOKUP_NUMERIC_BUILD_REMAINDER',
    '_LOOKUP_ONLINEFIX_BUILD_TAIL',
    '_LOOKUP_ONLINEFIX_DOTTED_TAIL',
    '_LOOKUP_ONLINEFIX_PREFIXED_BUILD_TAIL',
    '_LOOKUP_PARENT_CONTENT_SUFFIX',
    '_LOOKUP_PARENT_MARKETING_SUFFIX',
    '_LOOKUP_PAREN_VERSION',
    '_LOOKUP_PAREN_VERSION_ANY',
    '_LOOKUP_PAREN_YEAR',
    '_LOOKUP_PLAIN_BUNDLE_TAIL',
    '_LOOKUP_PLAY_INSTALL_TAIL',
    '_LOOKUP_PLUS_PACKAGE_TAIL',
    '_LOOKUP_PLUS_REMASTERED_VERSION_TAIL',
    '_LOOKUP_PRD_BUILD_TAIL',
    '_LOOKUP_PROVIDER_ALL_EPISODES_SUFFIX',
    '_LOOKUP_PROVIDER_DASH_STORE_SUFFIX',
    '_LOOKUP_PROVIDER_RERELEASE_GROUP',
    '_LOOKUP_RELEASE_GROUP_TOKEN',
    '_LOOKUP_REVERSE_DUPLICATE_NUMERAL',
    '_LOOKUP_RUSSIAN_VERSION_GROUP',
    '_LOOKUP_SAFE_PARENT_SUFFIX',
    '_LOOKUP_SCENE_TAIL',
    '_LOOKUP_SELECTIVE_DOWNLOAD_TAIL',
    '_LOOKUP_SERIES_COLLECTION',
    '_LOOKUP_SOUNDTRACK_BUNDLE_TAIL',
    '_LOOKUP_STORE_ONLY_GROUP',
    '_LOOKUP_STORE_VERSION_GROUP',
    '_LOOKUP_SUPPORTER_CONTENT_TAIL',
    '_LOOKUP_TECH_BRACKET',
    '_LOOKUP_TECH_TOKEN',
    '_LOOKUP_TRAILING_ALIAS_GROUP',
    '_LOOKUP_TRAILING_BETA',
    '_LOOKUP_TRAILING_BUILD_ALNUM',
    '_LOOKUP_TRAILING_DUP_MARKER',
    '_LOOKUP_TRAILING_HASH_VERSION',
    '_LOOKUP_TRAILING_PLUS_HD',
    '_LOOKUP_TRAILING_STORE_MARKER',
    '_LOOKUP_TRAILING_UNDEFINED',
    '_LOOKUP_TRAILING_YEAR',
    '_LOOKUP_ULTIMATE_SURVIVOR_TAIL',
    '_LOOKUP_VERSION_PACKAGE_TAIL',
    '_LOOKUP_VERSION_TAIL',
    '_LOOKUP_V_BUILDSTAMP_TAIL',
    '_LOOKUP_WITH_ACHIEVEMENTS_TAIL',
    '_NOISE_BRACKETS',
    '_ROMAN_TO_DIGIT',
    '_SPACE',
    '_TRAILING_VERSION',
    '_V50_SEMANTIC_NUMERIC_TITLES',
    '_balanced_display',
    '_compact_equivalent_norm',
    '_connector_equivalent_norm',
    '_display_title_cached',
    '_display_tokens',
    '_exact_family_alias_target',
    '_fuzzy_protected_markers',
    '_identity_numeric_signature',
    '_item_source_title',
    '_local_identity_variants',
    '_looks_like_release_group',
    '_lookup_allows_non_pc',
    '_lookup_title_variants_for_source',
    '_match_normalized_title',
    '_numeric_equivalent_norm',
    '_provider_compact_title_key',
    '_provider_equivalent_title_key',
    '_strip_dangling_duplicate_alias',
    '_strip_display_noise',
    '_strip_lookup_release_groups',
    '_strip_lookup_technical_brackets',
    '_strip_trailing_orphan_delimiters',
    '_v50_semantic_numeric_title',
    'canonical_title',
    'display_title_for',
    'lookup_normalized_title',
    'lookup_title',
    'lookup_title_variants',
    'merge_match_method',
    'normalized_title',
]

_BINDING_VERSION = 1
_LOOKUP_NORMALIZER_VERSION = 59
_IGDB_METADATA_SCHEMA_VERSION = 2
_NOISE_BRACKETS = re.compile(r"\s*[\[(](?:fitgirl|dodi|repack|portable|multi\d+|selective download|bonus content|crack|empress|goldberg|online[- ]?fix)[^\])]*[\])]\s*", re.I)
_TRAILING_VERSION = re.compile(r"\s+(?:v(?:ersion)?\.?\s*)?\d+(?:[._-]\d+){1,5}(?:\s*[-+]\s*\w+)?\s*$", re.I)
_EDITION_TAIL = re.compile(r"\s+(?:\+\s*\d+\s*DLCs?|\+\s*Bonus Content)\s*$", re.I)
_SPACE = re.compile(r"\s+")

# v50: a tiny allowlist of product names where a trailing semantic ``2.0`` is
# part of the official title, not a release version. Generic version stripping used
# to collapse these sequels into their predecessors and contaminate positive groups.
# Keep this list exact and small: it is a canonicalisation safety rail, not a fuzzy rule.
_V50_SEMANTIC_NUMERIC_TITLES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^City\s+Car\s+Driving\s+2\.0(?=$|[\s:–—\-\[(])", re.I), "City Car Driving 2.0"),
    (re.compile(r"^DiRT\s+Rally\s+2\.0(?=$|[\s:–—\-\[(])", re.I), "DiRT Rally 2.0"),
)


def _v50_semantic_numeric_title(value: str) -> str | None:
    raw = clean_base_title(value)
    for pattern, canonical in _V50_SEMANTIC_NUMERIC_TITLES:
        if pattern.search(raw):
            return canonical
    return None

_LOOKUP_EDITION_TAIL = re.compile(
    r"\s*(?:[-–—:]\s*)?(?:the\s+)?(?:digital\s+)?(?:deluxe|ultimate|complete|gold|premium|collector'?s?|"
    r"special|standard|goty|game\s+of\s+the\s+year)\s+edition\s*$",
    re.I,
)
_LOOKUP_EDITION_SHORT_TAIL = re.compile(
    r"\s*[-–—:]\s*(?:deluxe|ultimate|complete|gold|premium|special|goty)\s*$",
    re.I,
)
_LOOKUP_SCENE_TAIL = re.compile(
    r"\s*[-–—]\s*(?:rune|tenoke|flt|codex|plaza|skidrow|empress|goldberg|fitgirl|dodi|"
    r"elamigos|kaos|gog|steamrip|linuxrulez|online[- ]?fix)(?:\b.*)?$",
    re.I,
)


# 0.1.456: scene release names (« Dead.Space.MULTi9-RELOADED », « Diablo_II_GERMAN-GENESIS »,
# « Prodeus.v1.0.2.READNFO-RUNE ») arrive in every PC source with the group already cut, but
# their packaging words stay at the end of the title. These words are tags of the release,
# never part of a game's name. Case-sensitive on purpose: scene names write them in capitals
# (or « MULTi », « iNTERNAL »); « Retail » (« King of Retail ») and « Repack » (FitGirl's
# « DOOM – Final Repack ») are names, not tags. « UNRATED » stays: « Agony UNRATED » is its own
# Steam product, and a bare « RIP » too (« Project RIP »). « GOG » stays: it marks the
# classic release (« Resident Evil 3 GOG Version » is the 1999 game, not the 2020 remake). Matching keys only: item titles, release titles and versions are never
# rewritten.
_LOOKUP_SCENE_RELEASE_TAG_TAIL = re.compile(
    r"(?<=\S)\s+(?:"
    r"MULT[Ii](?:[\s-]?\d{1,2})?|Multi\d{1,2}|Multilingual|"
    r"[Ii]NTERNAL|PROPER|REPACK|READ[\s.]?NFO|Read\s+NFO|"
    r"DVD\d?R[Ii]P|CLONEDVD|"
    r"GERMAN|German|DEUTSCH|Deutsch|FRENCH|ITALIAN|SPANISH|POLISH|RUSSIAN|ENGLISH|"
    r"UNCUT|RETAIL|x64|x86|ISO|"
    r"Early\s+Access|EARLY\s+ACCESS|Hypervisor|HYPERVISOR|"
    r"Sammleredition|Sammler[\s-]Edition"
    r")\s*$"
)
# « Thief.Simulator.2.v1.27c » reaches the title as « Thief Simulator 2 v1.27 c »: the
# version letter or patch mark (« c », « p3 ») is split off by the dot-to-space conversion.
_LOOKUP_SPLIT_VERSION_LETTER_TAIL = re.compile(r"\s+v(?:\d+(?:\.\d+)+|\d{3,})\s+[A-Za-z]\d?\s*$")
# « LEGO STAR WARS The Force Awakens v1.03 incl DLC », « Warcraft 2 inkl Expansion »: what the
# release bundles with the game, never part of its name.
_LOOKUP_INCLUDED_CONTENT_TAIL = re.compile(
    r"\s+(?:incl|inkl)\.?\s+(?=[^\n]{0,80}\b(?:dlcs?|updates?|patch(?:es)?|crack|fix|bonus|expansions?|add-?ons?)\b).*$",
    re.I,
)

# 0.1.461 (Hydra comparison): release tags of disc images and regional dumps. Matching keys
# only: published titles stay as the source gives them.
# Whole bracket/parenthesis groups that hold only regions, media or a disc number.
_LOOKUP_REGION_WORD = (
    r"(?:PAL|NTSC(?:[-/ ]?(?:U|J|UC|E))?|USA|EUR|EU|Europe|Asia|AUS|Australia|BR|Brazil|"
    r"Germany|Italy|Japan|JP|RUS)"
)
_LOOKUP_REGION_MEDIA_GROUP = re.compile(
    r"\s*[\[(]\s*(?:" + _LOOKUP_REGION_WORD + r"(?:\s*[,/+&]\s*" + _LOOKUP_REGION_WORD + r")*"
    r"|DVD[59]|(?:Disc|Disk)\s*\d{1,2}(?:\s*(?:of|/)\s*\d{1,2})?)\s*[\])]\s*",
    re.I,
)
# Trailing unbracketed tag form. Case-sensitive: scene names write these in capitals, while
# « Zombieville USA » or « World Quest 4: USA Trip » are names, so plain region words are
# only removed inside brackets.
_LOOKUP_REGION_MEDIA_TAIL = re.compile(
    r"(?<=\S)\s+(?:PAL|NTSC(?:-[UJ])?|DVD[59]|FULL)\s*$"
)
_LOOKUP_DANGLING_REGION_GROUP = re.compile(
    r"\s*[\[(]\s*" + _LOOKUP_REGION_WORD + r"(?:\s*[,/+&]\s*" + _LOOKUP_REGION_WORD + r")*\s*$", re.I,
)
_LOOKUP_DISC_TAIL = re.compile(r"(?<=\S)\s+(?:Disc|Disk)\s*\d{1,2}\s*(?:of|/)\s*\d{1,2}\s*$", re.I)
# « + 2 OSTs », « + 5 Bonuses », « + 3 content », « + Crackfix », trailing « Bonuses ».
_LOOKUP_PLUS_EXTRAS_TAIL = re.compile(
    r"\s*\+\s*(?:\d{1,3}\s+(?:bonus(?:es)?|osts?|soundtracks?|contents?|extras?)|osts|bonuses|crack\s*fix)\s*$",
    re.I,
)
_LOOKUP_BARE_EXTRAS_TAIL = re.compile(r"(?<=\S)\s+(?:Bonuses|Crack\s*fix)\s*$", re.I)
# « Witcher, The » is how some catalogues sort; providers list « The Witcher ».
_LOOKUP_TRAILING_ARTICLE = re.compile(r"^(?P<title>.+?\S)\s*,\s*(?P<article>The|A|An)\s*$", re.I)
# RuTracker Russian « Коллекция » (collection) as a word.
_LOOKUP_RUSSIAN_COLLECTION = re.compile(r"(?<!\w)([Кк])оллекция(?!\w)")

# 0.1.461: ``str.strip`` with bracket characters cuts only one side of a balanced group, so
# ``Hades (USA)`` reached providers as the half-open ``Hades (USA`` and ``[3 in 1] Doom, Quake``
# as ``3 in 1] Doom, Quake``. The historical strip is kept (later rules expect its dangling
# forms), and the partner it cut is put back when the original text has it right there.
# Punctuation-folded keys (``normalized_title``, ``lookup_normalized_title``) ignore brackets,
# so binding keys do not change.
def _edge_strip(value: str, chars: str) -> str:
    original = str(value or "")
    s = original.strip(chars)
    if not s:
        return s
    for opener, closer in (("(", ")"), ("[", "]")):
        if s.count(opener) > s.count(closer) and (s + closer) in original:
            s = s + closer
        if s.count(closer) > s.count(opener) and (opener + s) in original:
            s = opener + s
    return s


@memoize()
def canonical_title(title: str) -> str:
    semantic = _v50_semantic_numeric_title(title)
    if semantic:
        # The semantic product number is itself the stable identity delimiter. Source
        # packaging after it (GOTY/build/version/etc.) belongs to the same game.
        return semantic
    s = clean_base_title(title)
    s = _NOISE_BRACKETS.sub(" ", s)
    s = _EDITION_TAIL.sub("", s)
    s = _TRAILING_VERSION.sub("", s)
    s = re.sub(r"\s*\[(?:UPDATE ONLY|UPDATE|HOTFIX)\]\s*", " ", s, flags=re.I)
    s = _edge_strip(_SPACE.sub(" ", s), " -_|[]()")
    return s or clean_base_title(title)


@memoize()
def normalized_title(title: str) -> str:
    s = canonical_title(title).casefold()
    s = re.sub(r"[^\w]+", " ", s, flags=re.UNICODE)
    return _SPACE.sub(" ", s).strip()


# Matching must be more aggressive than the stable binding key.  Source titles can
# legitimately include build/version/engine/provider noise (notably LinuxRuleZ).
# Keep ``normalized_title`` stable so existing manual bindings/review keys are not
# invalidated, and derive a separate clean lookup title for Steam/IGDB searches.
_LOOKUP_BRACKET_NOISE = re.compile(
    r"\s*[\[(](?:linuxrulez|linux\s*rulez|unity3d|unity|unreal(?:\s+engine)?(?:\s*\d+)?|"
    r"steamrip|online[- ]?fix(?:\.me)?|fitgirl|dodi|gog(?:\.com)?|gog[- ]?revived|"
    r"repack|portable|crack|goldberg|empress|rune|codex|tenoke|plaza|flt|skidrow|"
    r"x64|x86|win64|win32|windows|linux)[^\])]*[\])]\s*",
    re.I,
)
_LOOKUP_PAREN_VERSION = re.compile(
    r"\s*[\[(]\s*(?:v(?:ersion)?\.?\s*)?\d+(?:[._-]\d+){1,8}"
    r"(?:\s*/\s*v?\d+(?:[._-]\d+)*)?\s*[\])]\s*",
    re.I,
)
_LOOKUP_PAREN_VERSION_ANY = re.compile(
    r"\s*\(\s*\bv(?:ersion)?\.?\s*(?=[^)]{0,80}\d)[^)]{1,120}\)\s*", re.I
)
# v0.1.101 / v25: a few visual-novel/repack feeds use final-state markers as
# pseudo versions. Keep this deliberately narrow: only whole trailing groups such as
# ``(v.Final)``, ``(v.Finished)`` or a numeric version wrapping ``(Final Version)``.
# Generic words like Final/Finished elsewhere in a real game title are untouched.
_LOOKUP_FINAL_STATE_GROUP = re.compile(
    r"\s*\((?:v\.?\s*(?:final|finished)|(?:v\.?\s*)?\d+(?:[._-][0-9a-z]+){1,8}\s*\(\s*(?:final\s+version|finished)\s*\))\)\s*$",
    re.I,
)
_LOOKUP_PAREN_YEAR = re.compile(r"\s*\((?:19|20)\d{2}\)\s*", re.I)
_LOOKUP_BUILD_TAIL = re.compile(r"\s*(?:[-–—:]\s*)?\bbuild\s*[:#._-]?\s*\d{4,}\b.*$", re.I)
_LOOKUP_VERSION_TAIL = re.compile(
    r"\s*(?:[-–—:]\s*)?\bv(?:ersion)?\.?\s*\d+(?:[._-]?(?:\d+|[a-z]{1,4}\d*)){0,10}"
    r"(?:\s*/\s*v?\d+(?:[._-]\d+)*)?"
    r"(?:\s+(?:(?:cl|build)\s*#?\s*\d+|fixed|hotfix|hf\d*|full\s+release|final\s+release))?\s*$",
    re.I,
)
_LOOKUP_DLC_TAIL = re.compile(r"\s*\+\s*(?:\d+\s+)?(?:dlcs?|bonus content)\s*$", re.I)
_LOOKUP_DEDICATED_SERVER_TAIL = re.compile(r"\s*(?:[-–—:]|\+)?\s*dedicated\s+server\b.*$", re.I)
_LOOKUP_TECH_BRACKET = re.compile(r"\[([^\[\]]{1,160})\]")
_LOOKUP_TECH_TOKEN = re.compile(
    r"(?:linuxrulez|steamrip|online[- ]?fix|unity3d?|unreal(?:\s+engine)?|dxvk|vkd3d|"
    r"wine|proton|fsync|goldberg|activated|denuvo|rune|codex|tenoke|plaza|flt|"
    r"skidrow|empress|reloaded|fairlight|originrip|elamigos|fitgirl|dodi|doge|tinyiso|darkzer0|ali213|cpy|anomaly|tnoke|theta|vace|outlaws|wagner|griddle|hheretic|vsetop|"
    r"prophet|unleashed|enigma|chronos|mkdev|deviance|anadius|p2p|egsrip|egs[- ]?rip|steam[- ]?rip|steamless|"
    r"blizzless|3dm|nemirtingas|smart\s+steam\s+emu|coldberg|repack|portable|crack|voices?\d+|multi(?:\d+)?|mult\d+|\bflash\b|\brg\b|"
    r"java|nw[./]?js|node\.js|mono|adobe\s*air|air|fna|love2d?|love|html|renpy|rpgm|libgdx|ags|swf|source(?:\s+engine)?|cryengine|gamemaker|g[аa]memaker|godot|pyxel|visiona(?:i|)re\s+studio(?:\s+\d+)?|bio|"
    r"kex\s+engine|bevy\s+engine|itch\.io|native(?:/experimental)?|4k\s+resolutions?|ultra\s*hd\s+resolutions?|"
    r"full\s*hd|widescreen\s+fix|hd\s+textures?|multiplayer|proper|nogrp|full\s+version|unlocker(?:[-_][a-z0-9]+)?|dzmr|rarkzer0|muilt?t|eng|en|ger|de|rus|ru|fre|fra|fr|spa|es|esp|ita|it|por|pt|bra|chi|chn|jap|jp|tur|pol|cze|swe|nor|kor|ukr|hun|ara|tha|vie|ind|"
    r"x64|x86|amd64|arm64|win64|win32|gzdoom|dotnet|\.net|unuty3d?|gpldberg|zloemu|coldapi|"
    r"battle[.-]?net[- ]?rip|uplay[- ]?rip|steampunks|hoodlum|postmortem|lanternjoe|smartsteamemu)", re.I
)
_LOOKUP_EMU_MARKER = re.compile(
    r"(?:yuzu|ryujinx|rpcs3|pcsx2|cemu|xenia|ksenia|sudachi|dolphin|epsxe|duckstation|"
    # 0.1.398: Gnarly Repacks and FitGirl name these too.
    r"vita3k|ppsspp|switch\s+2\s+emulators?|"
    r"emus?\s+for\s+pc|switch\s+emulators?|switch\s+emus?)",
    re.I,
)
_LOOKUP_RELEASE_GROUP_TOKEN = re.compile(
    r"(?:\bv(?:ersion)?[.\s_-]*(?:build[.\s_-]*)?\d|\bbuild[.\s_-]*\d|\brev(?:ision)?[.\s_-]*\d|"
    r"\bb[-_]?\d{4,}\b|\bmulti(?:\d+)?\b|\bmult\d+\b|\bflash\b|\brg\b|\bdev\s+build\b|\bdenuvoless\b|\bdlcs?\b|\bbonus\b|\bsoundtrack\b|\bost\b|"
    r"\bfrom\s+\d+(?:[.,]\d+)?\s*(?:gb|mb|gib|mib)\b|\bwindows\s*[0-9]+\s*fix\b|"
    r"\bcontroller\s*fix\b|\bproper\s*crack\b|\bcrack\b|\bfixed\b|\bfinal\s*release\b|"
    r"\b(?:yuzu|ryujinx|rpcs3|pcsx2|cemu|xenia|ksenia|sudachi|dolphin|epsxe|duckstation)\b|\bemus?\s+for\s+pc\b|"
    r"\b(?:dxvk|vkd3d|wine|proton|fsync|esync|goldberg|activated|denuvo|rune|codex|tenoke|plaza|flt|"
    r"skidrow|empress|reloaded|fairlight|originrip|elamigos|fitgirl|dodi|doge|tinyiso|darkzer0|ali213|cpy|anomaly|tnoke|theta|vace|outlaws|wagner|griddle|hheretic|vsetop|"
    r"prophet|unleashed|enigma|chronos|mkdev|deviance|anadius|p2p|egsrip|egs[- ]?rip|steamless|blizzless|3dm|"
    r"nemirtingas|linuxrulez|steamrip|online[- ]?fix|darksiders|razor(?:1911)?|sse|gzdoom|dotnet|\.net|"
    r"unuty3d?|gpldberg|zloemu|coldapi|battle[.-]?net[- ]?rip|uplay[- ]?rip|steampunks|hoodlum|postmortem|lanternjoe|smartsteamemu)\b|"
    r"\b(?:java|nw\.js|node\.js|mono|adobe\s*air|fna|love2d?|libgdx|ags|swf|source\s+engine|cryengine|"
    r"kex\s+engine|bevy\s+engine|itch\.io)\b|"
    r"\b(?:russian|english|german|french|spanish|italian)\s+language\s+added\b|"
    r"\bобновлено\s+до\s+версии\b|"
    r"\bmain\s+game\s*\+\b|\bfast\s+install\b|\bselective(?:\s+download)?\b|"
    r"\ball\s+packs?\b|\bgoodies\b|\bpatch\s*\d*\b|\bupdate\s*\w*\b|\breupload\b|\bupdated\b|\bimproved\b|"
    r"\b(?:slow|fast)\s+install\b|\boffline\s+mode\b|\bonline\s*(?:&|and)\s*offline\b|"
    r"\bfrom\s*\d+(?:[.,]\d+)?(?:\s*(?:gb|mb|gib|mib))?\b|\b\d+(?:[.,]\d+)?\s*(?:gb|mb|gib|mib)(?:\s+gb)?\b|"
    r"\bartifact\s*\+\s*brcly\b|"
    r"\b(?:unity3d?|unreal(?:\s+engine)?(?:\s*\d+)?|gamemaker|godot|love2d?|renpy|rpgm)\b|\b(?:eng|ger|rus|fre|spa|ita)(?:[/,+ ]+(?:eng|ger|rus|fre|spa|ita))+\b)",
    re.I,
)
_LOOKUP_STORE_ONLY_GROUP = re.compile(
    r"^\s*(?:steam(?:[- ]?rip)?|uwp|gog|epic|egs|ms(?:\s*store)?|microsoft\s*store)"
    r"(?:\s*(?:&|and|/|\+)\s*(?:steam(?:[- ]?rip)?|uwp|gog|epic|egs|ms(?:\s*store)?|microsoft\s*store))*\s*$",
    re.I,
)
_LOOKUP_HASH_BUILD_GROUP = re.compile(r"^\s*#?\d{5,}\s*$", re.I)
_LOOKUP_DASH_VERSION_TAIL = re.compile(
    # v58: residual feeds also use technical prefixes such as vR26..., vEA 0.3
    # and vCL386500.  They are release/build markers, not product-title tokens.
    r"\s+[–—-]\s*(?:v(?:ersion)?[.\s_-]*|v(?:r|ea|cl)[.\s_-]*|build[.\s_-]*|rev(?:ision)?[.\s_-]*|b(?=\d{4,}))\d.*$",
    re.I,
)
_LOOKUP_PLUS_PACKAGE_TAIL = re.compile(
    r"\s+\+\s+(?=[^\n]{0,180}(?:\bdlcs?\b|\bbonus\b|\bsoundtrack\b|\bost\b|\bupdate\b|\bpatch\b|"
    r"\bwindows\s*[0-9]+\s*fix\b|\bcontroller\s*fix\b|\b(?:yuzu|ryujinx|rpcs3|pcsx2|cemu|xenia)\b)).*$",
    re.I,
)
_LOOKUP_FREE_DOWNLOAD_TAIL = re.compile(r"\s+Free\s+Download(?:\s+(?:Anniversary|Edition|Version))?(?=\s|$)", re.I)
_LOOKUP_DANGLING_SIZE = re.compile(r"\s*[([]\s*From\s+\d+(?:[.,]\d+)?\s*(?:GB|MB|GiB|MiB)\b.*$", re.I)
_LOOKUP_VERSION_PACKAGE_TAIL = re.compile(
    r"\s*[,;/–—-]*\s*\bv(?:(?:ersion)?\.?\s*|(?:r|ea|cl)[.\s_-]*)\d[\w.()_-]{0,40}\s*"
    r"(?:\+\s*(?:all\s+)?(?:dlcs?|add[- ]?ons?|bonus(?:\s+content)?|hd\s+texture\s+pack).*)?$",
    re.I,
)
_LOOKUP_TRAILING_PLUS_HD = re.compile(r"\s*\+\s*HD\s*$", re.I)
_LOOKUP_COMMA_VERSION_REMAINDER = re.compile(
    r"\s*,\s*v(?:(?:ersion)?\.?\s*|(?:r|ea|cl)[.\s_-]*)\d[^,;]{0,180}(?:$|[([])", re.I
)
_LOOKUP_NUMERIC_BUILD_REMAINDER = re.compile(
    # Technical release tails may use short build numbers (e.g. ``Build 393``),
    # but ``Build`` can also be part of a real title such as ``Demolish & Build 3``.
    # Preserve the latter by refusing the generic tail rule when Build is directly
    # joined to an ampersand title phrase.
    r"(?<!&)\s+(?:[–—-]\s*)?Build\s*#?\s*\d+(?:[/._-]\d+)*(?:\b.*)?$", re.I
)
_LOOKUP_B_PREFIX_BUILD_TAIL = re.compile(r"\s+\bB[-_]?\d{4,}\b.*$", re.I)
_LOOKUP_PRD_BUILD_TAIL = re.compile(r"\s+\bprd[-_][a-z0-9-]{5,}\s*$", re.I)
_LOOKUP_V_BUILDSTAMP_TAIL = re.compile(r"\s+v\d{2,}(?:[._-]\d+)*\s+\d{8,}\s*$", re.I)
_LOOKUP_DANGLING_LANG_GROUP = re.compile(
    r"\s*\((?:ENG|EN|GER|DE|RUS|RU|FRE|FRA|FR|SPA|ES|ESP|ITA|IT|POR|PT|BRA|"
    r"CHI|CHN|JAP|JP|TUR|POL|CZE|SWE|NOR|KOR|UKR|HUN|ARA|THA|THAI|VIE|IND)"
    r"(?:[/,+| ]+(?:ENG|EN|GER|DE|RUS|RU|FRE|FRA|FR|SPA|ES|ESP|ITA|IT|POR|PT|BRA|"
    r"CHI|CHN|JAP|JP|TUR|POL|CZE|SWE|NOR|KOR|UKR|HUN|ARA|THA|THAI|VIE|IND))+\s*\)?\s*$", re.I
)
_LOOKUP_LEADING_COLLECTION_TAG = re.compile(r"^\s*(?:Сборник|Collection)\s*[]}]\s*", re.I)
_LOOKUP_DANGLING_TECH_TAG = re.compile(
    r"\s*\[(?:ИКХЕ|RebPy|GOG[}]?|bADkARMA|Dolphin|GZDoom|ZloEmU|Unuty3D|Unity3D|DXVK|VKD3D|Wine|Proton|FSync|ESync|Recomp)\s*$", re.I
)
_LOOKUP_LANGUAGE_ADDED_GROUP = re.compile(
    r"\s*\((?:russian|english|german|french|spanish|italian)\s+language\s+added\)\s*",
    re.I,
)
_LOOKUP_RUSSIAN_VERSION_GROUP = re.compile(r"\s*\(\s*v?\.?\s*обновлено\s+до\s+версии\s+[^)]*\)\s*", re.I)
_LOOKUP_AOE_HD_RISE = re.compile(r"^(Age\s+of\s+Empires\s+(?:II|2))\s+HD\s+Complete\s*\+\s*The\s+Rise\s+of\s+the\s+Rajas.*$", re.I)
_LOOKUP_AOE_HD_REORDER = re.compile(r"^Age\s+of\s+Empires\s+HD\s+(II|2)\s+Complete(?:\b.*)?$", re.I)
_LOOKUP_AOE3_BUNDLE = re.compile(r"^(Age\s+of\s+Empires\s+(?:III|3)\s+Complete)\s*\(\s*Main\s+Game\s*\+.*\)\s*$", re.I)

_LOOKUP_TRAILING_DUP_MARKER = re.compile(r"\s*[\[(]\s*\d{1,3}\s*[\])]?\s*$")
_LOOKUP_ADULT_MARKER_TAIL = re.compile(r"\s*18\+\s*$", re.I)
_LOOKUP_FALLBACK_PACK_GROUP = re.compile(
    r"\s*\((?:enhanced\s+graphics\s+pack|4k\s+hdr\s+video\s+pack|hd\s+textures?\s+pack|"
    r"fast\s+install|slow\s+install|all\s+extras|bonus\s+content|digital\s+content)\)\s*$", re.I
)
_LOOKUP_FALLBACK_EDITION = re.compile(
    r"\s*(?:[-–—:]\s*)?(?:digital\s+)?(?:deluxe|ultimate|complete|gold|premium|collector'?s?|"
    r"supporter|founder'?s?|champion|anniversary|definitive|remaster(?:ed)?|special|launch|legendary|limited|elite|steam|master\s+assassin)\s+edition\s*$", re.I
)
_LOOKUP_FALLBACK_BUNDLE = re.compile(
    r"\s*(?:[-–—:]\s*)?(?:complete|family|founder'?s?|supporter|extra\s+tidy)\s+bundle\s*$", re.I
)
_LOOKUP_FALLBACK_CONTENT_SUFFIX = re.compile(
    r"\s*(?:[-–—:]\s*)(?:4k\s+hdr\s+video\s+pack|enhanced\s+graphics\s+pack|hd\s+textures?\s+pack|"
    r"expansion\s+pass(?:\s+\d+)?|season\s+pass|supporter\s+pack|digital\s+content|bonus\s+content)\s*$", re.I
)
_LOOKUP_DUPLICATE_NUMERAL = re.compile(r"\b(II|III|IV|V|VI|VII|VIII|IX|X)\s*\(\s*(2|3|4|5|6|7|8|9|10)\s*\)", re.I)
_LOOKUP_PLAY_INSTALL_TAIL = re.compile(
    r"(?:\s*[-–—:]\s*)+(?:(?:direct\s+play|no\s+install|pre[- ]?installed|"
    r"fast\s+install|slow\s+install)(?:\s*[-–—:]\s*)*)+$", re.I
)
_LOOKUP_TRAILING_YEAR = re.compile(r"\s+(?:19|20)\d{2}\s*$")
_LOOKUP_BARE_SEMVER_TAIL = re.compile(
    # Releases from Online-Fix/SteamRIP frequently append a version without a
    # leading ``v`` (``20XX 1.42.12.b0``, ``7 Days To Die 1.0.b333``).  Require at
    # least one dot so ordinary numbered game titles are not truncated.
    r"\s+\d{1,4}(?:\.\d{1,8})+(?:\.[a-z][a-z0-9-]*|[a-z]\d*)?(?:[-_][a-z][a-z0-9-]*)?\s*$",
    re.I,
)
_LOOKUP_BARE_BUILD_TAIL = re.compile(
    # Bare 5-10 digit build ids are common in imported feeds (``63 Days 11237``).
    # Four-digit suffixes are intentionally preserved because they are often years.
    r"\s+\d{5,10}\s*$",
    re.I,
)
_LOOKUP_FALLBACK_UPDATE_TAIL = re.compile(r"\s+(?:update|hotfix|patch)(?:\s+\d+)?\s*$", re.I)
_LOOKUP_FALLBACK_VR_TAIL = re.compile(r"\s+VR\s*$", re.I)
_LOOKUP_FALLBACK_PC_TAIL = re.compile(r"\s+PC\s*$", re.I)
_LOOKUP_FALLBACK_COMPLETE_SEASON_TAIL = re.compile(r"\s*[-–—:]?\s*complete\s+season(?:\s*[-–—:]?\s*episodes?\s*\d+(?:\s*[-–—]\s*\d+)?)?\s*$", re.I)
_LOOKUP_FALLBACK_ACRONYM_GROUP = re.compile(r"\s*\(\s*(GTA|NFS)\s*\)?\s*$", re.I)
_LOOKUP_LEADING_ACRONYM_PREFIX = re.compile(r"^\s*(?:GTA|NFS)\s*/\s*", re.I)
_LOOKUP_INLINE_ACRONYM_MARKER = re.compile(r"\s*\(\s*(?:GTA|NFS)\s*\)\s*", re.I)
_LOOKUP_TRAILING_STORE_MARKER = re.compile(r"\s+(?:GOG|Steam|UWP|EGS|Epic)\s*$", re.I)
# v58: provider-query-only cleanup learned from the 2026-11-01 residual export.
# These patterns never rewrite the stable binding key; they merely add an exact
# second-chance provider query after the precise noisy title misses.
_LOOKUP_PROVIDER_DASH_STORE_SUFFIX = re.compile(
    r"\s*[–—-]\s*(?:MS\s+Store|Microsoft\s+Store|Steam|GOG|Epic(?:\s+Games)?|EGS)\s*$", re.I
)
_LOOKUP_PROVIDER_RERELEASE_GROUP = re.compile(
    r"\s*[–—-]?\s*\(\s*(?:(?:19|20)\d{2}\s+)?Re[- ]?release\s*\)?\s*$", re.I
)
_LOOKUP_PROVIDER_ALL_EPISODES_SUFFIX = re.compile(r"\s*[–—:-]\s*All\s+Episodes\s*$", re.I)
_LOOKUP_FITGIRL_GAME_SUFFIX = re.compile(r"\s*[–—:-]\s*Game\s*$", re.I)
_LOOKUP_FITGIRL_FIX_SUFFIX = re.compile(r"\s*[–—:-]\s*Fix\s*$", re.I)
_LOOKUP_FITGIRL_FIRST_REPACK_GROUP = re.compile(r"\s*\(\s*My\s+first\s+repack!?\b.*$", re.I)
_LOOKUP_COMPLETE_SET_TAIL = re.compile(r"\s*[-–—:]\s*Complete\s+Set\s*$", re.I)
_LOOKUP_TRAILING_BETA = re.compile(r"\s*/\s*Beta\s*/?\s*$", re.I)
_LOOKUP_ONLINEFIX_BUILD_TAIL = re.compile(r"^(?P<base>.+?)\s+(?P<build>\d{2,14}[A-Za-z]?)\s*$", re.I)
_LOOKUP_ONLINEFIX_DOTTED_TAIL = re.compile(
    r"^(?P<base>.+?)\s+(?P<build>\d+(?:\.\d+[A-Za-z0-9]*)+(?:[._-][A-Za-z0-9]+)*(?:\s+Hotfix\s*\d+)?)\s*$",
    re.I,
)
_LOOKUP_ONLINEFIX_PREFIXED_BUILD_TAIL = re.compile(
    r"^(?P<base>.+?)\s+(?P<build>(?:B\.)\d+(?:\.\d+)+|EA\s+\d{1,4}|Update\s+\d+[A-Za-z]?)\s*$",
    re.I,
)
_LOOKUP_TRAILING_UNDEFINED = re.compile(r"\s+undefined\s*$", re.I)
_LOOKUP_SELECTIVE_DOWNLOAD_TAIL = re.compile(r"\s*[-–—:]?\s*selective(?:\s+download)?(?:\s+from\s+\d+(?:[.,]\d+)?\s*(?:gb|mb|gib|mib))?\s*$", re.I)
_LOOKUP_STORE_VERSION_GROUP = re.compile(r"\s*\(\s*(?:steam|uwp|gog|egs|epic)\s+version\s*\)\s*$", re.I)
_LOOKUP_DANGLING_BUILD_GROUP = re.compile(
    r"\s*[([]\s*(?:builds?\s*(?:#?\d+[\s/,+-]*)+|b[-_]?\d{2,}(?:\.\d+)?|"
    r"release|explore\s+update|update\s*\d*(?:\s*/\s*\d+)?|campaign|"
    r"all\s+episodes?(?:\s*[,/-]\s*\d+)*|episodes?\s*\d+(?:\s*[-–—]\s*\d+)?|"
    r"contains\s+\d+\s+games?(?:\s+total)?|out\s+of\s+\d+|mult\s*i?\s*\d+)\s*$", re.I
)
_LOOKUP_DANGLING_LANGUAGE_WORDS = re.compile(
    r"\s*[([]\s*(?:english|german|french|spanish|italian|portuguese|brazilian|polish|"
    r"russian|ukrainian|czech|turkish|japanese|chinese|korean|thai|vietnamese|hungarian)"
    r"(?:\s*[/|,+]\s*(?:english|german|french|spanish|italian|portuguese|brazilian|polish|"
    r"russian|ukrainian|czech|turkish|japanese|chinese|korean|thai|vietnamese|hungarian))+\s*[\])]?\s*$", re.I
)
_LOOKUP_DANGLING_MIXED_LANGUAGE_GROUP = re.compile(
    r"\s*\((?:(?:ENG|EN|GER|DE|RUS|RU|FRE|FRA|FR|SPA|ES|ESP|ITA|IT|POR|PT|BRA|CHI|CHN|JAP|JP|TUR|POL|CZE|SWE|NOR|KOR|UKR|HUN|ARA|THA|THAI|VIE|IND)|"
    r"(?:english|german|french|spanish|italian|portuguese|brazilian|polish|russian|ukrainian|czech|turkish|japanese|chinese|korean|thai|vietnamese|hungarian))"
    r"(?:\s*[/|,+]\s*(?:(?:ENG|EN|GER|DE|RUS|RU|FRE|FRA|FR|SPA|ES|ESP|ITA|IT|POR|PT|BRA|CHI|CHN|JAP|JP|TUR|POL|CZE|SWE|NOR|KOR|UKR|HUN|ARA|THA|THAI|VIE|IND)|"
    r"(?:english|german|french|spanish|italian|portuguese|brazilian|polish|russian|ukrainian|czech|turkish|japanese|chinese|korean|thai|vietnamese|hungarian)))+\s*\)?\s*$", re.I
)
_LOOKUP_DANGLING_TECH_BRACKET = re.compile(
    r"\s*\[(?:pyxel|full\s+version|g[аa]memaker|gamemaker|proper|muilt?t|dzmr|rarkzer0|"
    r"nw[./]?js|visiona(?:i|)re\s+studio(?:\s+\d+)?|bio|nogrp|source|jp|jap|"
    r"unlocker(?:[-_][a-z0-9]+)?)\s*$", re.I
)
_LOOKUP_BUILDS_TAIL = re.compile(r"\s+(?:builds?\s*)?#?\d{5,}(?:\s*[/,+-]\s*#?\d{5,})+\s*$", re.I)
_LOOKUP_TRAILING_BUILD_ALNUM = re.compile(r"\s+\d{4,8}[A-Za-z]\s*$", re.I)
_LOOKUP_TRAILING_HASH_VERSION = re.compile(r"\s+[-–—]\s+Version\s+[A-F0-9]{7,}\s*$", re.I)
_LOOKUP_COMPLETE_SEASON_EPISODES_TAIL = re.compile(
    r"\s+Complete\s+Season\s*\(\s*Episodes?\s+\d+\s*[-–—]\s*\d+\s*\)\s*$", re.I
)
_LOOKUP_PLUS_REMASTERED_VERSION_TAIL = re.compile(r"\s*\+\s*Remastered\s+version\s*$", re.I)
_LOOKUP_REVERSE_DUPLICATE_NUMERAL = re.compile(
    r"\b(?P<digit>2|3|4|5|6|7|8|9|10)\s*\(\s*(?P<roman>II|III|IV|V|VI|VII|VIII|IX|X)\s*\)\s*$",
    re.I,
)
_LOOKUP_FALLBACK_NONDIGIT_VERSION_GROUP = re.compile(
    r"\s*\(\s*v(?:ersion)?\.?\s*[A-Za-z][^()]{0,60}\)\s*$", re.I
)
_LOOKUP_PARENT_CONTENT_SUFFIX = re.compile(
    # Generate a provider-query *variant* only.  Do not rewrite the persistent
    # identity key: source feeds often publish DLC/anniversary/package names as if
    # they were standalone games (``112 Operator: 2nd Year Anniversary``).
    # A plain ``-`` inside a word is never a title separator (Half-Life, X-COM).
    r"^(?P<base>.+?)(?:(?:\s*:\s*)|(?:\s+[\-–—]\s+))(?P<suffix>[^:]+(?:anniversary|season\s+pack|"
    r"expansion\s+pack|content\s+pack|dlc\s+pack|supporter\s+pack|soundtrack\s+pack)[^:]*)$",
    re.I,
)
_LOOKUP_MARKETING_EDITION_TAIL = re.compile(
    r"\s+(?:ultimate|explorer'?s?|founder'?s?|collector'?s?|definitive|premium|complete|deluxe|gold|special)"
    r"(?:\s+[\w'’+.-]+){0,3}\s+edition\s*$", re.I
)
_LOOKUP_ULTIMATE_SURVIVOR_TAIL = re.compile(r"\s+ultimate\s+survivor(?:\s+edition)?\s*$", re.I)
_LOOKUP_COLLECTION_TAIL = re.compile(r"\s+(?:collector'?s?\s+edition\s+)?collection\s*$", re.I)
_LOOKUP_SERIES_COLLECTION = re.compile(r"\bparts?\s+[ivx]+\s*[-–—]\s*[ivx]+\b", re.I)
_LOOKUP_PARENT_MARKETING_SUFFIX = re.compile(
    # Colons may be tight (Foo: Deluxe Edition); dashes must be surrounded by spaces
    # so lexical hyphens never become a fake parent boundary.
    r"^(?P<base>.+?)(?:(?:\s*:\s*)|(?:\s+[-–—]\s+))[^:]{1,100}\b(?:edition|collection|bundle|pack)\b.*$", re.I
)
_LOOKUP_FULL_GAME_BUNDLE_MARKER = re.compile(
    r"(?:\+\s*(?:all\s+)?(?:\d+\s+)?dlcs?\b|\ball\s+dlcs?\b|\bcomplete\s+bundle\b|"
    r"\bultimate\s+survivor(?:\s+edition)?\b|\bexplorer'?s?\s+edition\b|\bpremium\s+edition\b)", re.I
)
_LOOKUP_ANY_DLC_BUNDLE_MARKER = re.compile(
    r"(?:\+\s*[^+\[\]()]{0,60}\bdlcs?\b|\ball\s+dlcs?\b|\bcomplete\s+bundle\b)", re.I
)
_LOOKUP_SUPPORTER_CONTENT_TAIL = re.compile(
    r"\s*\+\s*(?:digital\s+)?supporter(?:\s+pack)?(?:\s+content)?\s*$", re.I
)
_LOOKUP_PLAIN_BUNDLE_TAIL = re.compile(r"\s+(?:complete\s+)?bundle\s*$", re.I)
_LOOKUP_ANCILLARY_PLUS_TAIL = re.compile(
    r"\s+\+\s+(?:achiev(?:e)?ments?|pre[- ]?purchase\s+entitlements?|pre[- ]?order(?:\s+bonus|\s+content)?|"
    r"linux\s+native|golden\s+scale\s+set|enhanced\s+settings\s+manager|hot\s*fix|art\s*book|artbook|bomus|"
    r"(?:free\s+)?(?:online\s+)?(?:multiplayer|co[- ]?op)|lan\s+multiplayer|vulkan\s+mode|"
    r"(?:bonus\s+)?soundtrack|ost|mods?|serial|in[- ]?game\s+editor|add[- ]?on)\b.*$", re.I
)
_LOOKUP_WITH_ACHIEVEMENTS_TAIL = re.compile(r"\s+with\s+achiev(?:e)?ments?\s*$", re.I)
_LOOKUP_SAFE_PARENT_SUFFIX = re.compile(
    r"\b(?:hot\s*fix|hotfix|multiplayer|co[- ]?op|online|soundtrack|ost|bonus|supporter|"
    r"dlcs?|expansion|season|skins?|textures?|packs?|bundles?|edition|anniversary|update|"
    r"mode|fix|mods?|add[- ]?ons?|new\s+stage|upgrade|achiev(?:e)?ments?|vulkan|"
    r"artbook|campaign|chapter|maps?|weapons?|armor|cosmetic)\b",
    re.I,
)
_LOOKUP_FUZZY_PROTECTED_MARKERS = re.compile(
    r"\b(?:remake|remaster(?:ed)?|definitive|enhanced|vr|classic|redux)\b", re.I
)
_LOOKUP_BLOCKED_PARENT_SUFFIX = re.compile(
    r"^(?:(?:the\s+)?final\s+season\b|season\s+\d+\b|(?:remake|remaster(?:ed)?|redux)\b)",
    re.I,
)
_LOOKUP_DIAGNOSTIC_PARENT_RULES = (
    (re.compile(r"^No\s+Man['’]?s\s+Sky\s*:\s*.+$", re.I), "No Man's Sky"),
    (re.compile(r"^Green\s+Hell\s*:\s*The\s+Spirits\s+of\s+Amazonia\b.*$", re.I), "Green Hell"),
    (re.compile(r"^Alan\s+Wake\s+(?:II|2)\s*:\s*(?:Night\s+Springs|The\s+Lake\s+House)\b.*$", re.I), "Alan Wake II"),
    (re.compile(r"^Afterimage\s*:\s*Trial\s+of\s+Soul\b.*$", re.I), "Afterimage"),
    (re.compile(r"^Medieval\s+Dynasty\s*\+\s*Digital\s+Supporter\s+Pack\s+Content$", re.I), "Medieval Dynasty"),
    (re.compile(r"^Oxygen\s+Not\s+Included\s+Bundle(?:\b.*)?$", re.I), "Oxygen Not Included"),
    (re.compile(r"^Stellaris\s+Ultimate\s+Bundle(?:\b.*)?$", re.I), "Stellaris"),
    # v0.1.95: residual-export exact aliases. These are known package/DLC labels or
    # source naming variants observed against an already trusted base identity. They
    # only generate a second-chance exact query/local-reuse candidate; they never bind
    # by the regex alone.
    (re.compile(r"^Age\s+of\s+Mythology\s*:\s*Extended\s+Edition\s*[-–—]\s*Tale\s+of\s+the\s+Dragon$", re.I), "Age of Mythology Extended Edition"),
    (re.compile(r"^American\s+Theft\s+80s\s*:\s*Rich\s+Neighborhood$", re.I), "American Theft 80s"),
    (re.compile(r"^Animal\s+Shelter\s*:\s*Puppies\s+and\s+Kittens$", re.I), "Animal Shelter"),
    (re.compile(r"^Autobahn\s+Police\s+Simulator\s+3\s*:\s*Off[- ]Road$", re.I), "Autobahn Police Simulator 3"),
    (re.compile(r"^Barony\s*:\s*Legends\s*&\s*Pariahs(?:\s*[-–—].*)?$", re.I), "Barony"),
    (re.compile(r"^Blasphemous\s*:\s*Strife\s+and\s+Ruin(?:\s*[-–—].*)?$", re.I), "Blasphemous"),
    (re.compile(r"^Caesar\s+(?:III|3)\s*:\s*(?:Julius|Augustus)(?:\b.*)?$", re.I), "Caesar III"),
    (re.compile(r"^Chorus\s*:\s*The\s+Elder\s+Armor\s+Skin\s+Set$", re.I), "Chorus"),
    (re.compile(r"^Citadelum\s*:\s*(?:The\s+Gallic\s+Wars|The\s+Lost\s+Eagles\s+of\s+Germania|The\s+Third\s+Punic\s+War)$", re.I), "Citadelum"),
    (re.compile(r"^CrossCode\s*:\s*Manlea$", re.I), "CrossCode"),
    (re.compile(r"^Darkest\s+Dungeon\s+(?:II|2)\s*:\s*Chirurgeon['’]s\s+Table$", re.I), "Darkest Dungeon II"),
    (re.compile(r"^Disciples\s*:\s*Liberation\s*:\s*Paths\s+To\s+Madnes(?:s)?$", re.I), "Disciples: Liberation"),
    (re.compile(r"^Dispatch\s*:\s*Deluxe\s+Edition\s*[-–—]\s*Complete\s*\(Episodes\s*1\s*[-–—]\s*8\)$", re.I), "Dispatch"),
    (re.compile(r"^Drug\s+Dealer\s+Simulator\s+2\s*:\s*New\s+Life\s*[-–—]\s*A\s+Comic\s+Book\s+Prequel$", re.I), "Drug Dealer Simulator 2"),
    (re.compile(r"^Dying\s+Light\s*:?\s*The\s+Beast\s+Restored\s+Land$", re.I), "Dying Light: The Beast"),
    (re.compile(r"^Eldest\s+Souls\s*:\s*Depths\s+of\s+the\s+Forgotten$", re.I), "Eldest Souls"),
    (re.compile(r"^Escape\s+the\s+Ayuwoki\s*:\s*Horror\s+Night$", re.I), "Escape the Ayuwoki"),
    (re.compile(r"^Fae\s+Farm\s*:\s*Skies\s+of\s+Azoria$", re.I), "Fae Farm"),
    (re.compile(r"^Field\s+of\s+Glory\s*:\s*Kingdoms\s*[-–—]\s*Rajas\s+And\s+Tribes$", re.I), "Field of Glory: Kingdoms"),
    (re.compile(r"^Human\s+Fall\s+Flat\s*:\s*(?:Candyland|Steampunk\s+Party!?)$", re.I), "Human Fall Flat"),
    (re.compile(r"^Highrise\s+City\s*:\s*Metro\s+And\s+Planes$", re.I), "Highrise City"),
    (re.compile(r"^House\s+Builder\s*:\s*The\s+Atomic\s+Age$", re.I), "House Builder"),
    (re.compile(r"^Kingdom\s+Rush\s+5\s+Alliance\s+TD\s*:\s*Colossal\s+Dwarfare$", re.I), "Kingdom Rush 5 Alliance TD"),
    (re.compile(r"^Kingdoms\s+and\s+Castles\s*:\s*Dragon\s+Taming$", re.I), "Kingdoms and Castles"),
    (re.compile(r"^LEGO\s+Builder['’]s\s+Journey\s*:\s*Robot['’]s\s+Adventure$", re.I), "LEGO Builder's Journey"),
    (re.compile(r"^Millennia\s*:\s*Atomic\s+Ambitions$", re.I), "Millennia"),
    (re.compile(r"^My\s+Dream\s+Setup\s*:\s*Color\s+Selection$", re.I), "My Dream Setup"),
    (re.compile(r"^Overcooked!?\s*2\s*:\s*Suns\s+Out\s+Buns\s+Out$", re.I), "Overcooked! 2"),
    (re.compile(r"^Parkitect\s*:\s*(?:Booms\s+and\s+Blooms|Dinos\s*&\s*Dynasties)$", re.I), "Parkitect"),
    (re.compile(r"^PixARK\s*:\s*The\s+Legacy\s+of\s+Ancient\s+Egypt$", re.I), "PixARK"),
    (re.compile(r"^Prison\s+Simulator\s*:\s*Power\s+Wash$", re.I), "Prison Simulator"),
    (re.compile(r"^Ranch\s+Simulator\s*[-:]\s*Build,?\s+Farm,?\s+Hunt$", re.I), "Ranch Simulator"),
    (re.compile(r"^Roboquest\s*:\s*Endless\s+Deluxe\s+Edition$", re.I), "Roboquest"),
    (re.compile(r"^Ship\s+Graveyard\s+Simulator\s+2\s*:\s*Warships$", re.I), "Ship Graveyard Simulator 2"),
    (re.compile(r"^SnowRunner\s*:\s*(?:Lights\s+and\s+Cameras|Mercedes[- ]Benz\s+Trucks\s+Dual\s+Pack\s+2(?:\s+Premium\s+Edition)?|Oil\s+and\s+Dirt)$", re.I), "SnowRunner"),
    (re.compile(r"^SpellForce\s*:\s*Conquest\s+of\s+EO\s*:\s*Weavers\s+Realms$", re.I), "SpellForce: Conquest of EO"),
    (re.compile(r"^Squirrel\s+with\s+a\s+Gun\s*[-–—]\s*Pride\s+Month$", re.I), "Squirrel with a Gun"),
    (re.compile(r"^Stargate\s*:\s*Timekeepers\s*[-–—]\s*Part\s+2$", re.I), "Stargate: Timekeepers"),
    (re.compile(r"^Strategic\s+Command\s*:\s*American\s+Civil\s+War\s*[-–—]\s*1904\s+Imperial\s+Sunrise$", re.I), "Strategic Command: American Civil War"),
    (re.compile(r"^Stronghold\s*:\s*Definitive\s+Edition\s*[-–—]\s*Swines\s+Bay$", re.I), "Stronghold: Definitive Edition"),
    (re.compile(r"^SubwaySim\s+2\s*:\s*Hamburg\s+Akkulok\s+AL1$", re.I), "SubwaySim 2"),
    (re.compile(r"^Succubus\s*:\s*Tormentress$", re.I), "Succubus"),
    (re.compile(r"^Trailmakers\s*:\s*The\s+Mod\s+Makers$", re.I), "Trailmakers"),
    (re.compile(r"^Vox\s+Machinae\s*:\s*Hostile\s+Conditions$", re.I), "Vox Machinae"),
    (re.compile(r"^Wartales\s*:\s*(?:The\s+Beast\s+Hunt|The\s+Curse\s+of\s+Rigel|The\s+Fief)$", re.I), "Wartales"),
    (re.compile(r"^Weird\s+West\s*\+\s*Unique\s+Horse\s+Calamity$", re.I), "Weird West"),
    (re.compile(r"^Wildermyth\s*:\s*Armors\s+and\s+Skins$", re.I), "Wildermyth"),
    (re.compile(r"^art\s+of\s+rally\s+Indonesia$", re.I), "art of rally"),
    (re.compile(r"^Estranged\s*:\s*The\s+Departure\s*\(Act\s+II\)$", re.I), "Estranged: The Departure"),
    (re.compile(r"^Prince\s+of\s+Persia\s*:\s*The\s+Forgotten\s+Sands\s*[-–—]\s*Remastered$", re.I), "Prince of Persia: The Forgotten Sands"),
    (re.compile(r"^Dead\s+Space\s+Remake(?:\s*:\s*Digital\s+Deluxe\s+Edition)?$", re.I), "Dead Space"),
    (re.compile(r"^Resident\s+Evil\s+4\s+Remake$", re.I), "Resident Evil 4"),
    (re.compile(r"^Flashing\s+Lights(?:\s*[-:]\s*(?:Police,?\s*Firefighting,?\s*Emergency\s+Services\s+Simulator|Chief\s+Edition|Beast\s+Swat\s+Truck|BUCK\s*[-–—]\s*Police,?\s*Fire,?\s*Rescue\s+Pack|Interceptor\s+SUV\s+Pack))$", re.I), "Flashing Lights – Police Fire EMS"),
    # The 2024 Bethesda re-release has its own trusted identity; never flatten it to
    # DOOM (2016) simply because the package title begins with "DOOM +".
    (re.compile(r"^DOOM\s*\+\s*DOOM\s+(?:II|2)\s+Definitive\s+and\s+Enhanced(?:\s*\+\s*Classic)?(?:\s*\([^)]*maps?\s+added\))?$", re.I), "DOOM + DOOM II"),
    (re.compile(r"^DOOM\s+(?:I|1)\s*\+\s*(?:II|2)(?:\s*:\s*Enhanced)?(?:\b.*)?$", re.I), "DOOM + DOOM II"),
    (re.compile(r"^Fae\s+Farm\s*:\s*Skies\s+of\s+Azoria(?:\s*\([^)]*\))?$", re.I), "Fae Farm"),
    (re.compile(r"^Roboquest\s*:\s*Endless(?:\s+Deluxe\s+Edition)?$", re.I), "Roboquest"),
    # v0.1.97: exact rename/marketing aliases from the 2026-10-15 residual export.
    # These only create exact provider/local-reuse candidates; a regex match alone
    # never fabricates a Steam/IGDB id.
    (re.compile(r"^Airport\s+Firefighters$", re.I), "Airport Firefighters – The Simulation"),
    (re.compile(r"^Arctico\s*\(\s*Eternal\s+Winter\s*\)$", re.I), "Arctico"),
    (re.compile(r"^Brain\s+Show\s+Party\s+Quiz$", re.I), "Brain Show: Party Game"),
    (re.compile(r"^ClueCluedo\s+The\s+Classic\s+Mystery\s+Game$", re.I), "Clue/Cluedo: The Classic Mystery Game"),
    (re.compile(r"^Colin\s+McRae\s+Rally\s+Remastered$", re.I), "Colin McRae Rally"),
    (re.compile(r"^Desperados\s*:\s*Wanted\s+Dead\s+or\s+Alive\s+Re[- ]modernized$", re.I), "Desperados: Wanted Dead or Alive"),
    (re.compile(r"^DRIFT21(?:\s*:\s*Haruna)?$", re.I), "DRIFT CE"),
    (re.compile(r"^Dungeons\s+and\s+Dragons\s+Lords\s+of\s+Waterdeep$", re.I), "D&D Lords of Waterdeep"),
    (re.compile(r"^Grand\s+Theft\s+Auto\s+San\s+Andreas\s+Definitive\s+Remastered\s+Edition$", re.I), "Grand Theft Auto: San Andreas - The Definitive Edition"),
    (re.compile(r"^Isonzo\s*:\s*Italian\s+Front$", re.I), "Isonzo"),
    (re.compile(r"^Layers\s+of\s+Fear\s*:\s*Inh(?:e|t)ritance$", re.I), "Layers of Fear"),
    (re.compile(r"^Lords\s+of\s+the\s+Fallen\s*:\s*Master\s+of\s+Fate$", re.I), "Lords of the Fallen"),
    (re.compile(r"^Mario\s+vs\.?\s+Donkey\s+Kong\s*[-–—]\s*Remake$", re.I), "Mario vs. Donkey Kong"),
    (re.compile(r"^Might\s+and\s+Magic\s+9\s*:\s*Writ\s+of\s+Fate(?:\s*\([^)]*FullHD[^)]*\))?$", re.I), "Might and Magic IX"),
    (re.compile(r"^Need\s+for\s+Speed\s*:\s*Undercover\s+Remastered$", re.I), "Need for Speed Undercover"),
    (re.compile(r"^Olympic\s+Games\s+Tokyo\s+2020$", re.I), "Olympic Games Tokyo 2020: The Official Video Game"),
    (re.compile(r"^Open\s+Tyrian\s+2000$", re.I), "Tyrian 2000"),
    (re.compile(r"^Pronty\s*:\s*Fishy\s+Adventure$", re.I), "Pronty"),
    (re.compile(r"^Shadow\s+Corridor\s+2$", re.I), "Shadow Corridor 2 雨ノ四葩"),
    (re.compile(r"^Slender\s*:\s*The\s+Arrival\s*[-–—]\s*Remake$", re.I), "Slender: The Arrival"),
    (re.compile(r"^Spintires\s*:\s*The\s+Original\s+Game$", re.I), "Spintires"),
    (re.compile(r"^SWORD\s+ART\s+ONLINE\s+Alicization\s+Lycoris\s+Month\s+1\s+Edition\s+Deluxe$", re.I), "SWORD ART ONLINE Alicization Lycoris"),
    (re.compile(r"^The\s+Death$", re.I), "The Death | Thần Trùng"),
    (re.compile(r"^Timeflow\s+Time\s*&\s*Money\s+Sim$", re.I), "Timeflow - Time and Money Simulator"),
    (re.compile(r"^Tin\s+Hearts\s+Play\s+Hard$", re.I), "Tin Hearts"),
    (re.compile(r"^Tomb\s+Raider\s+1\s*:\s*Adventures\s+Of\s+Lara\s+Croft$", re.I), "Tomb Raider 1"),
    (re.compile(r"^TRAIL\s+OUT\s*:\s*Wild\s+Roads$", re.I), "TRAIL OUT"),
    (re.compile(r"^Will\s+Fight\s+for\s+Food$", re.I), "Will Fight for Food: Super Actual Sellout: Game of the Hour"),
    # v0.1.98: exact aliases/packages remaining in the 414-group residual export.
    (re.compile(r"^Anno\s+1404\s*:\s*Dawn\s+Of\s+Discovery$", re.I), "Anno 1404"),
    (re.compile(r"^Borderlands\s+GOTY\s+Enhanced\s+GOTY\s+Enhanced$", re.I), "Borderlands Game of the Year Enhanced"),
    (re.compile(r"^Cooking\s+Simulator\s+Beta$", re.I), "Cooking Simulator"),
    (re.compile(r"^Cricket\s+24\s*:\s*Official\s+Game\s+of\s+The\s+Ashes$", re.I), "Cricket 24"),
    (re.compile(r"^Devil\s+May\s+Cry\s+3\s+Dantes?\s+Awakening$", re.I), "Devil May Cry 3"),
    (re.compile(r"^Hades\s*:\s*Battle\s+Out\s+of\s+Hell$", re.I), "Hades"),
    (re.compile(r"^Half[- ]Life\s+25th\s+Anniversary$", re.I), "Half-Life"),
    (re.compile(r"^Hearts\s+of\s+Iron\s+II\s+Complete\s*\([^)]*Doomsday[^)]*Armageddon[^)]*\)$", re.I), "Hearts of Iron II Complete"),
    (re.compile(r"^HELLCARD\s*&\s*DLC\s+Bundle$", re.I), "HELLCARD"),
    (re.compile(r"^Helldorado\s*\(\s*aka\s+Desperados\s+3\s*\)(?:\s*\([^)]*\))?$", re.I), "Helldorado"),
    (re.compile(r"^HITMAN2016$", re.I), "Hitman"),
    (re.compile(r"^House\s+Flipper\s+2\s+Spring\s+Update$", re.I), "House Flipper 2"),
    (re.compile(r"^Human\s*:\s*Fall\s+Flat\s+TOWER$", re.I), "Human Fall Flat"),
    (re.compile(r"^Life\s+Is\s+Strange\s*:\s*Episodes\s+1\s*[-–—]\s*5$", re.I), "Life is Strange Complete Season"),
    (re.compile(r"^Love\s+of\s+Magic\s+Book\s+3\s+Act\s+XI\s*[-–—]\s*XVI\s*:\s*The\s+Return$", re.I), "Love of Magic Book 3: The Return"),
    (re.compile(r"^Might\s+and\s+Magic\s+Heroes\s+VII\s*\+\s*Lost\s+Tales\s+of\s+Axeoth$", re.I), "Might & Magic: Heroes VII"),
    (re.compile(r"^Midnight\s+Paradise\s*\+\s*Incest\s+and\s+Sleep\s+Stuf+$", re.I), "Midnight Paradise"),
    (re.compile(r"^NARUTO\s+SHIPPUDEN\s*:\s*Ultimate\s+Ninja\s+STORM\s+4\s+Road\s+to\s+Boruto\s+Bundle$", re.I), "NARUTO SHIPPUDEN Ultimate Ninja Storm 4"),
    (re.compile(r"^NOBUNAGA[’']S\s+AMBITION\s*:\s*Shinsei$", re.I), "NOBUNAGA'S AMBITION: Awakening"),
    (re.compile(r"^POSTAL\s+4\s*:\s*No\s+Regerts\s+Let['’]?s\s+Get\s+Physical$", re.I), "POSTAL 4: No Regerts"),
    (re.compile(r"^Rally\s+Mechanic\s+Simulator\s+Complete\s+Garage$", re.I), "Rally Mechanic Simulator"),
    (re.compile(r"^Ravenswatch\s+Hourglass\s+of\s+Dreams$", re.I), "Ravenswatch"),
    (re.compile(r"^Ready\s+or\s+Not\s*:\s*Dark\s+Waters\s*\+\s*4$", re.I), "Ready or Not: Dark Waters"),
    (re.compile(r"^Resident\s+Evil\s+2\s+Remake\s*\(\s*Deluxe\s+Edition\s*\)$", re.I), "Resident Evil 2"),
    (re.compile(r"^Resident\s+Evil\s+3(?:\s+Remake)?\s*\(\s*RTX\s+Version\s*\)$", re.I), "Resident Evil 3"),
    (re.compile(r"^Samurai\s+Gunn\s+2\s+7$", re.I), "Samurai Gunn 2"),
    (re.compile(r"^shapez\.io(?:\s*\(\s*Size\s+Optimised\s*\))?$", re.I), "shapez"),
    (re.compile(r"^Tales\s+from\s+the\s+Borderlands\s*:\s*Episodes$", re.I), "Tales from the Borderlands Complete"),
    (re.compile(r"^The\s+Catch\s*:\s*Carp\s*&\s*Coarse$", re.I), "The Catch: Carp & Coarse Fishing"),
    (re.compile(r"^The\s+Walking\s+Dead\s+Season\s+1$", re.I), "The Walking Dead"),
    (re.compile(r"^Thief\s*:\s*Master\s+Thief\s+Edition$", re.I), "THIEF: Definitive Edition"),
    (re.compile(r"^TIEBREAK\s+Official\s+Game\s+of\s+the\s+ATP\s+and\s+WTA$", re.I), "TIEBREAK+: Official Game of the ATP and WTA"),
    (re.compile(r"^Unreal\s+Lust\s+Theory$", re.I), "Unreal Lust Theory"),
    (re.compile(r"^Warcraft\s+I\s+and\s+II\s*:\s*Remastered$", re.I), "Warcraft I & II Bundle"),
    (re.compile(r"^Warhammer\s+40,?000\s*:\s*Gladius$", re.I), "Warhammer 40000 Gladius - Relics of War"),
    (re.compile(r"^ΔV\s*\(DeltaV\)\s*:\s*Rings\s+of\s+Saturn\s*[-–—]\s*Space\s+Furry\s+Edition$", re.I), "ΔV: Rings of Saturn"),
    # v0.1.99: exact aliases from the 2026-10-16 residual set. As with the earlier
    # rules these only expose a conservative exact candidate; the candidate still has
    # to resolve uniquely through live/local trusted evidence before any ID is written.
    (re.compile(r"^Assassin[’']s\s+Creed$", re.I), "Assassin's Creed: Director's Cut Edition"),
    (re.compile(r"^Batman\s+The\s+Enemy\s+Within\s*[-–—]\s*Complete\s+Season$", re.I), "Batman: The Enemy Within - The Telltale Series"),
    (re.compile(r"^BioShock\s+2\s+Remastered\s*\+\s*Minerva[’']s\s+Den\s+Remastered$", re.I), "BioShock 2 Remastered"),
    (re.compile(r"^ClueCluedo\s+The\s+Classic\s+Mystery\s+Game$", re.I), "Clue/Cluedo: Classic Edition"),
    (re.compile(r"^Command\s*(?:&|and)\s*Conquer\s*:\s*Red\s+Alert\s+3\s*\+\s*Uprising\s+Add[- ]on(?:\b.*)?$", re.I), "Command & Conquer: Red Alert 3 - Uprising"),
    (re.compile(r"^DOOM\s+3\s+BFG\s+Edition(?:\s*\([^)]*\))?$", re.I), "DOOM 3 BFG Edition"),
    (re.compile(r"^Europa\s+Universalis\s+IV\s+Golden\s+Century(?:\s*\+.*)?$", re.I), "Europa Universalis IV"),
    (re.compile(r"^Fallout\s+London\s*\(\s*Fallout\s+4\s+Total\s+Conversion\s+Mod\s*\)$", re.I), "Fallout London"),
    (re.compile(r"^Farmer[’']s\s+Life\s+Harvester$", re.I), "Farmer's Life"),
    (re.compile(r"^Fetish\s+Locator\s+Extended$", re.I), "Fetish Locator"),
    (re.compile(r"^FIFA\s+17\s+Super(?:\s+Deluxe(?:\s+Edition)?)?$", re.I), "FIFA 17"),
    (re.compile(r"^Grand\s+Theft\s+Auto\s+San\s+Andreas\s+With\s+Cleo$", re.I), "Grand Theft Auto: San Andreas"),
    (re.compile(r"^Guilty\s+Gear\s*[-–—]?Strive[-–—]?\s+DAREDEVIL\s+EDITION$", re.I), "GUILTY GEAR -STRIVE-: Daredevil Edition"),
    (re.compile(r"^Helldorado\s*\(\s*aka\s+Desperados\s+3\s*\)$", re.I), "Helldorado"),
    (re.compile(r"^La[- ]Mulana\s+Remake$", re.I), "La-Mulana"),
    (re.compile(r"^Man\s+O[’']?\s*War\s+Corsair$", re.I), "Man O' War: Corsair - Warhammer Naval Battles (Classic)"),
    (re.compile(r"^Neckbreak\s*\(\s*ex\s+Project\s+Downfall\s*\)$", re.I), "Neckbreak"),
    (re.compile(r"^Reigns\s+Collector[’']s\s+Edition$", re.I), "Reigns"),
    (re.compile(r"^Severed\s+Steel\s+Rogue\s+Steel\s*:\s*Rogue\s+Edition$", re.I), "Severed Steel"),
    (re.compile(r"^Surgeon\s+Simulator\s+2013\s+Anniversary\s+Edition\s*\+\s*Inside\s+Donald\s+Trump$", re.I), "Surgeon Simulator"),
    (re.compile(r"^Syndicate\s+Plus\s*\(\s*Syndicate\s+and\s+the\s+American\s+Revolt\s+Expansion\s*\)$", re.I), "Syndicate Plus™"),
    (re.compile(r"^Wing\s+Commander\s+Privateer\s*\+\s*Righteous\s+Fire\s+addon$", re.I), "Wing Commander ®: Privateer ™"),
    # v0.1.99b: aliases aligned to identities that are already present in the same
    # matched export.  These remain query/local-reuse candidates only.
    (re.compile(r"^Batman\s+The\s+Enemy\s+Within\s*[-–—]\s*Complete\s+Season$", re.I), "Batman: The Enemy Within – The Telltale Series – Shadows Edition"),
    (re.compile(r"^ClueCluedo\s+The\s+Classic\s+Mystery\s+Game$", re.I), "ClueCluedo"),
    (re.compile(r"^Grand\s+Theft\s+Auto\s*:\s*San\s+Andreas\s+With\s+Cleo(?:\s*\(GTA)?$", re.I), "GTA/Grand Theft Auto: San Andreas"),
    (re.compile(r"^Guilty\s+Gear\s*[-–—]?Strive[-–—]?\s+Lucy$", re.I), "GUILTY GEAR -STRIVE-: Daredevil Edition"),
    (re.compile(r"^Helldorado\s*\(\s*aka\s+Desperados\s+3\s*\)(?:\s*\(.*)?$", re.I), "Helldorado"),
    (re.compile(r"^Fallout\s+London(?:\s*\([^)]*Enhanced\s+Settings\s+Manager\s+Added[^)]*\))?$", re.I), "Fallout London"),
    (re.compile(r"^Wing\s+Commander\s*:\s*Privateer\s*\+\s*Privateer\s*:\s*Righteous\s+Fire\s+addon$", re.I), "Wing Commander ®: Privateer ™"),
    (re.compile(r"^Commandos\s*:\s*Beyond\s+the\s+Call\s+of\s+Duty\s*\(\s*Up\s+to\s+2K\s+Resolutions\s+Added\s*\)$", re.I), "Commandos: Beyond the Call of Duty"),
    (re.compile(r"^Drill\s+Core\s+Goldberg$", re.I), "Drill Core"),
    (re.compile(r"^s\.p\.l\.i\.t\s*\(\s*split$", re.I), "s.p.l.i.t"),
    (re.compile(r"^Summer[’']s\s+Gone$", re.I), "Summer’s Gone: Season 1"),
    (re.compile(r"^Barotrauma\s*:\s*Calm\s+Before\s+the\s+Storm\s*[-–—]\s*Supporter\s+Bundle$", re.I), "Barotrauma: Supporter Bundle"),
    (re.compile(r"^F\.E\.A\.R\.\s*2\s+Complete\s+Pack$", re.I), "F.E.A.R. 2: Project Origin + Reborn"),
    # v0.1.100 / v24: exact residual aliases from the 2026-10-17 export. Every
    # target below is either already present as one unique trusted identity in the
    # same matched export or is the exact official/base title used for provider
    # lookup. These rules only add candidates; they never assign IDs by themselves.
    (re.compile(r"^Anno\s+1404\s+Gold\s+Edition\s*\+\s*Anno\s+1404\s*:\s*Venice$", re.I), "Anno 1404"),
    (re.compile(r"^Anno\s+1701\s+A\.D\.\s*\+\s*Anno\s+1701\s*:\s*The\s+Sunken\s+Dragon$", re.I), "Anno 1701 A.D."),
    (re.compile(r"^Dishonored\s+GOTY$", re.I), "Dishonored: Definitive Edition"),
    (re.compile(r"^Dishonored\s*:\s*Game\s+of\s+the\s+Year\s*/\s*Definitive\s+Edition$", re.I), "Dishonored: Definitive Edition"),
    (re.compile(r"^Monster\s+Energy\s+Supercross\s+2\s*[-–—]\s*Complete\s+BUNDLE$", re.I), "Monster Energy Supercross: The Official Videogame 2"),
    (re.compile(r"^Pixel\s+Cup\s+Soccer\s+Ultimate\s+Edition\s+World\s+Champions$", re.I), "Pixel Cup Soccer"),
    (re.compile(r"^Heroes\s+of\s+Might\s+and\s+Magic\s+III(?:\s*\(3\))?\s+Complete\s+Edition\s*\+\s*Horn\s+of\s+The\s+Abyss(?:\s*\(HoTA\))?$", re.I), "Heroes of Might and Magic III: Horn of the Abyss"),
    (re.compile(r"^Rage\s+Anarchy\s+Edition$", re.I), "RAGE"),
    (re.compile(r"^SPAZ\s+Space\s+Pirates\s+and\s+Zombies$", re.I), "Space Pirates and Zombies"),
    (re.compile(r"^Dark\s+Souls\s+Prepare\s+to\s+Die\s+Edition$", re.I), "Dark Souls"),
    (re.compile(r"^Forza\s+Horizon\s+2\s*\(\s*XBOX\s+360\s+Classics\s*\)$", re.I), "Forza Horizon 2"),
    (re.compile(r"^Fleeting\s+Iris\s*:\s*Alansya\s+Chronicles(?:\s*\(v\.Final\))?$", re.I), "Alansya Chronicles: Fleeting Iris"),
    (re.compile(r"^Hood\s+Outlaws\s+Legends$", re.I), "Hood: Outlaws & Legends"),
    (re.compile(r"^Grand\s+Theft\s+Auto(?:\s*\(GTA\))?\s+III\s*:\s*Liberty\s+City\s+Stories(?:\b.*)?$", re.I), "Grand Theft Auto: Liberty City Stories"),
    (re.compile(r"^Lara\s+Croft\s+GO\s*\+\s*The\s+Mirror\s+of\s+Spirits$", re.I), "Lara Croft GO"),
    (re.compile(r"^IL[- ]2\s+Sturmovik\s*:\s*Desert\s+Wings\s*[-–—]\s*Tobruk$", re.I), "IL-2 Sturmovik: Desert Wings - Tobruk"),
    (re.compile(r"^Ball\s+3D\s+Soccer\s+Online$", re.I), "Soccer Online: Ball 3D"),
    (re.compile(r"^Dance\s+of\s+Death\s*:\s*Du\s+Lac\s*&\s*Fey\s*:\s*Directors\s+Cut$", re.I), "Dance of Death: Du Lac & Fey"),
    (re.compile(r"^Dark\s+Rose\s+Valkyrie\s*:\s*Complete\s+Deluxe\s+Set$", re.I), "Dark Rose Valkyrie"),
    (re.compile(r"^DRIV3R\s*\(\s*Driver\s+3\s*\)$", re.I), "DRIV3R"),
    (re.compile(r"^Homefront\s*:\s*The\s+Revolution\s*[-–—]\s*Freedom\s+Fighter\s+Bundle$", re.I), "Homefront: The Revolution"),
    (re.compile(r"^London\s+2012\s+The\s+Official\s+Video\s+Game\s+of\s+the\s+Olympic\s+Games$", re.I), "London 2012: The Official Video Game of the Olympic Games"),
    (re.compile(r"^Ni\s+no\s+Kuni\s+2\s*:\s*Revenant\s+Kingdom\s*[-–—]\s*The\s+Prince[’']s\s+Edition$", re.I), "Ni no Kuni II: Revenant Kingdom"),
    (re.compile(r"^PAC[- ]MAN\s+Championship\s+Edition\s+DX\+\s+All\s+You\s+Can\s+Eat\s+Edition$", re.I), "PAC-MAN Championship Edition DX+"),
    (re.compile(r"^Plants\s+vs\.?\s+Zombies\s*:\s*Game\s+of\s+the\s+Year$", re.I), "Plants vs. Zombies"),
    (re.compile(r"^Remothered\s*:\s*Tormented\s+Fathers\s+HD$", re.I), "Remothered: Tormented Fathers"),
    (re.compile(r"^Rome\s+Total\s+War\s+Collection(?:\s+\d+(?:[./]\d+)*)?$", re.I), "Rome: Total War"),
    (re.compile(r"^Saints\s+Row\s+IV\s+Game\s+Of\s+The\s+Century\s+Edition$", re.I), "Saints Row IV: Re-Elected"),
    (re.compile(r"^Second\s+Hand\s+Frankies\s+Revenge$", re.I), "Second Hand: Frankie's Revenge"),
    (re.compile(r"^SENRAN\s+KAGURA\s+Burst\s+Re:Newal\s*[-–—]\s*Tailor[- ]Made\s+Limited\s+Edition$", re.I), "SENRAN KAGURA Burst Re:Newal"),
    (re.compile(r"^Sniper\s*:\s*Ghost\s+Warrior\s+3\s*[-–—]\s*Season\s+Pass\s+Edition$", re.I), "Sniper Ghost Warrior 3"),
    (re.compile(r"^Stubbs\s+the\s+Zombie\s+in\s+Rebel\s+Without\s+a\s+Pulse\s*[-–—]\s*2021\s+Re[- ]release$", re.I), "Stubbs the Zombie in Rebel Without a Pulse"),
    (re.compile(r"^Terminator\s+Salvation\s*:\s*The\s+Video\s+game$", re.I), "Terminator Salvation"),
    # v0.1.101 / v25: exact legacy/delisted naming variants observed in the
    # 2026-10-17 v24 residual export. They remain second-chance exact candidates only.
    (re.compile(r"^Fallout\s+4\s*\(\s*Game\s+of\s+the\s+Year\s+Edition\s*\)$", re.I), "Fallout 4"),
    (re.compile(r"^Dune\s*\(\s*CD\s+Version\s*\)$", re.I), "Dune"),
    (re.compile(r"^Need\s+For\s+Speed\s+ProStreet(?:\s*\(\s*Pro\s+Street\s*\))?$", re.I), "Need for Speed: ProStreet"),
    (re.compile(r"^Guns[,]?\s*Gore\s*(?:&|and)\s*Cannoil$", re.I), "Guns, Gore & Cannoli"),
    (re.compile(r"^Panzer\s+General\s+3\s*:\s*Scorched\s+Earth$", re.I), "Panzer General III: Scorched Earth"),
    (re.compile(r"^The\s+Legend\s+of\s+Kyrandia\s*\(\s*Book\s+One\s*\)$", re.I), "The Legend of Kyrandia"),
    (re.compile(r"^The\s+Legend\s+of\s+Kyrandia\s*:\s*Malcolm['’]s\s+Revenge\s*\(\s*Book\s+Three\s*\)$", re.I), "The Legend of Kyrandia: Malcolm's Revenge"),
    (re.compile(r"^Terminator\s+Salvation(?:\s*:\s*The\s+Video\s+game)?$", re.I), "Terminator: Salvation"),
    (re.compile(r"^The\s+Long\s+Dark\s+Redux$", re.I), "The Long Dark"),
    (re.compile(r"^Pro\s+Evolution\s+Soccer\s*\(\s*PES\s*\)\s*2013$", re.I), "Pro Evolution Soccer 2013"),
    (re.compile(r"^Warhammer\s+40[,]?000\s+Herald\s+of\s+Oblivion$", re.I), "Warhammer 40,000: Legacy of Dorn: Herald of Oblivion"),
    (re.compile(r"^Diablo\s+II\s*:\s*Lord\s+of\s+Destruction\s*\+\s*Optional\s+Glide\s+Wrapper$", re.I), "Diablo II: Lord of Destruction"),
    (re.compile(r"^Diablo\s+II\s*:\s*Lord\s+of\s+Destruction\s*\(\s*HD\s+Resolutions\s*\)$", re.I), "Diablo II: Lord of Destruction"),
    (re.compile(r"^To\s+The\s+Moon\s*\+\s*To\s+The\s+Moon\s*:\s*Holiday\s+Special\s+Minisode\s+1\s*(?:&|and)\s*2$", re.I), "To the Moon"),
    (re.compile(r"^Stationmaster\s*\+\s*Extreme\s+Content$", re.I), "Stationmaster"),
    (re.compile(r"^Pharaoh\s+Gold\s*\+\s*Wide\s+Screen\s+Fix$", re.I), "Pharaoh Gold"),
    (re.compile(r"^South\s+Scrimshaw[,]?\s*Part\s+One\s*\+\s*The\s+Art\s+of\s+South\s+Scrimshaw[,]?\s*Part\s+One$", re.I), "South Scrimshaw, Part One"),
    (re.compile(r"^DOOM\s*\+\s*DOOM\s+(?:II|2)\s+Definitive\s+and\s+Enhanced(?:\s*\([^)]*maps?\s+added\))?\s+Maps\s+included\s*:?$", re.I), "DOOM + DOOM II"),
    (re.compile(r"^Sim\s*City\s+2013\s*\+\s*Cities\s+of\s+Tomorrow\s+Expansion\s+Pack$", re.I), "Sim City 2013"),
    (re.compile(r"^Darkseed\s*\(\s*Dark\s+Seed\s*\)$", re.I), "Dark Seed"),
    (re.compile(r"^Darkseed\s+II(?:\s*\(\s*2\s*\))?\s*\(\s*Dark\s+Seed\s*\)?$", re.I), "Dark Seed II"),
    # v0.1.102 / v26: exact residual aliases from the 2026-10-18 v25 export.
    # They are candidates only: local/provider evidence must still converge uniquely.
    (re.compile(r"^Antivirus\s+Survivors\s+2003\s+Professional\s*\+\s*1$", re.I), "Antivirus Survivors 2003 Professional"),
    (re.compile(r"^BROKE\s+PROTOCOL\s+Online\s+City\s+RPG$", re.I), "Broke Protocol"),
    (re.compile(r"^BROKE\s+PROTOCOL\s+Online\s+City\s+RPG$", re.I), "BROKE PROTOCOL: Online City RPG"),
    (re.compile(r"^London\s+2012\s+The\s+Official\s+Video\s+Game\s+of\s+the\s+Olympic\s+Games$", re.I), "London 2012"),
    (re.compile(r"^Need\s+for\s+Speed\s+(?:II|2)\s*:\s*Special\s+Edition\s*\+\s*TCP\s+Multiplayer$", re.I), "Need for Speed II"),
    (re.compile(r"^Lord\s+of\s+the\s+Rings\s*:\s*The\s+Return\s+of\s+the\s+King$", re.I), "The Lord of the Rings: The Return of the King"),
    (re.compile(r"^Disney\s+Pixar\s+Toy\s+Story\s+3\s*:\s*The\s+Video\s+Game$", re.I), "Toy Story 3: The Video Game"),
    (re.compile(r"^Master\s+of\s+Orion\s*\(\s*\d+(?:\.\d+)+(?:\s+\d+(?:\.\d+)+)+\s*\)$", re.I), "Master of Orion: Conquer the Stars"),
    (re.compile(r"^Master\s+of\s+Orion\s*\(\s*\d+(?:\.\d+)+(?:\s+\d+(?:\.\d+)+)+\s*\)$", re.I), "Master of Orion (2016)"),
    (re.compile(r"^Minecraft\s*\(\s*Trails\s*&\s*Tales\s*\)$", re.I), "Minecraft"),
    (re.compile(r"^Minecraft\s*\(\s*Tricky\s+Trials\s*\)(?:\s*\([^)]*NeoForge[^)]*\))?$", re.I), "Minecraft"),
    (re.compile(r"^Minecraft\s+Story\s+Mode\s+A\s+Telltale\s+Games\s+Series$", re.I), "Minecraft: Story Mode - A Telltale Games Series"),
    (re.compile(r"^Minecraft\s*:\s*Story\s+Mode\s*[-–—]\s*Season\s+2\s*:\s*The\s+Telltale\s+Series\s*[-–—]\s*All\s+Episodes\s*\(\s*1\s*[-–—]\s*5\s*$", re.I), "Minecraft Story Mode - Season Two"),
    (re.compile(r"^RUNNING\s+TRAIN\s*\|\s*走ル列車！\s*Free$", re.I), "RUNNING TRAIN | 走ル列車！"),
    (re.compile(r"^World\s+War\s+Z\s+The\s+Holy\s+Terror$", re.I), "World War Z"),
    (re.compile(r"^Pinball\s+Arcade\s*:\s*Season\.?\s*1\s*[-–—]\s*7\s+Pro\s+Packs$", re.I), "The Pinball Arcade"),
    (re.compile(r"^WarcraftIII$", re.I), "Warcraft III: Reign of Chaos"),
    (re.compile(r"^Pharaoh\s+Gold(?:\s*\+\s*(?:FullHD|Wide\s+Screen\s+Fix|Bonus).*)?$", re.I), "Pharaoh Cleopatra"),
    # v0.1.104 / v28: exact official naming variants from the 186-residual pass.
    # These are discovery/local-reuse candidates only; the regex never assigns an ID.
    (re.compile(r"^Better\s+Mart$", re.I), "Better Mart Simulator"),
    (re.compile(r"^Ball\s+3D\s+Soccer\s+Online$", re.I), "Soccer Online: Ball 3D"),
    (re.compile(r"^PAC[- ]MAN\s+Mega\s+Tunnel\s+Battle\s+Chomp\s+Champs$", re.I), "PAC-MAN Mega Tunnel Battle: Chomp Champs"),
    (re.compile(r"^Last\s+Year\s+The\s+Nightmare$", re.I), "Last Year: The Nightmare"),
    (re.compile(r"^MythBusters\s*:\s*The\s+Game\s*[-–—]\s*Crazy\s+Experiments\s+Simulator$", re.I), "MythBusters: The Game - Crazy Experiments Simulator"),
    (re.compile(r"^剑魄\s+JianPo$", re.I), "JianPo"),
    (re.compile(r"^The\s+Legend\s+of\s+Zelda\s*:\s*Skyward\s+Sword\s+HD\+\s*Yuzu/Ryujinx\s+Emus\s+for\s+PC$", re.I), "The Legend of Zelda: Skyward Sword HD"),
    # v0.1.106 / v29: exact residual naming repairs. Candidate generation only.
    (re.compile(r"^Hood\s+Outlaws\s+Legends$", re.I), "Hood: Outlaws & Legends"),
    (re.compile(r"^DRIV3R\s*\(\s*Driver\s+3\s*\)$", re.I), "DRIV3R"),
    (re.compile(r"^FIFA\s*:\s*Road\s+to\s+the\s+World\s+Cup\s+98$", re.I), "FIFA: Road to World Cup 98"),
    (re.compile(r"^Terminator\s+Salvation\s*:\s*The\s+Video\s+game$", re.I), "Terminator Salvation"),
    (re.compile(r"^God\s+of\s+War\s+III\s+Remastered$", re.I), "God of War III: Remastered"),
    (re.compile(r"^PETER\s+JACKSON[’']S\s+KING\s+KONG\s+GAMER[’']S\s+EDITION$", re.I), "Peter Jackson's King Kong: The Official Game of the Movie"),
    (re.compile(r"^EvilVEvil\s+S01\s+Bundle$", re.I), "EvilVEvil"),
    (re.compile(r"^Disciples\s+2\s+Gold$", re.I), "Disciples II: Gallean's Return"),
    (re.compile(r"^Disciples\s+III\s+Reincarnation$", re.I), "Disciples III: Reincarnation"),
    (re.compile(r"^Disciples\s+III\s+Renaissance$", re.I), "Disciples III: Renaissance"),
    (re.compile(r"^Disciples\s+III\s+Resurrection$", re.I), "Disciples III: Resurrection"),
    # v0.1.103 / v27: exact aliases from the 207-residual pass. They remain
    # candidate generation only; IDs still require unique local/provider evidence.
    (re.compile(r"^The\s+Hand\s+of\s+Glory\s*[-–—]\s*Part\s+1\s*\+\s*Part\s+2[,]?$", re.I), "The Hand of Glory"),
    (re.compile(r"^Game\s+and\s+Watch\s+Popeye\s+Nintendo$", re.I), "Game and Watch Popeye"),
    (re.compile(r"^Riverside\s+Cabin\s+18$", re.I), "Riverside Cabin"),
)
_LOOKUP_EXACT_FAMILY_ALIAS_RULES = (
    (re.compile(r"^Fleeting\s+Iris\s*:\s*Alansya\s+Chronicles$", re.I), "Alansya Chronicles: Fleeting Iris"),
    (re.compile(r"^Grand\s+Theft\s+Auto(?:\s*\(GTA\))?\s+III\s*:\s*Liberty\s+City\s+Stories(?:\b.*)?$", re.I), "Grand Theft Auto: Liberty City Stories"),
    (re.compile(r"^Stationmaster\s*\+\s*Extreme\s+Content$", re.I), "Stationmaster"),
    (re.compile(r"^Warhammer\s+40[,]?000\s+Herald\s+of\s+Oblivion$", re.I), "Warhammer 40,000: Legacy of Dorn: Herald of Oblivion"),
    (re.compile(r"^Game\s+and\s+Watch\s+Popeye\s+Nintendo$", re.I), "Game and Watch Popeye"),
    (re.compile(r"^DRIV3R\s*\(\s*Driver\s+3\s*\)$", re.I), "DRIV3R"),
    (re.compile(r"^TIEBREAK\s+Official\s+Game\s+of\s+the\s+ATP\s+and\s+WTA$", re.I), "TIEBREAK+: Official Game of the ATP and WTA"),
    (re.compile(r"^Hood\s+Outlaws\s+Legends$", re.I), "Hood: Outlaws & Legends"),
    (re.compile(r"^剑魄\s+JianPo$", re.I), "JianPo"),
    (re.compile(r"^TIEBREAK\s+Official\s+Game\s+of\s+the\s+ATP\s+and\s+WTA$", re.I), "TIEBREAK+: Official Game of the ATP and WTA"),
    (re.compile(r"^REDACTED\s*/\s*\[?REDACTED\]?$", re.I), "[REDACTED]"),
    (re.compile(r"^REDACTED$", re.I), "[REDACTED]"),
    (re.compile(r"^Mass\s+Effect\s+1\s+LE$", re.I), "Mass Effect 1: Legendary Edition"),
    # v0.1.107 / v31: residual exact-equivalence names. These never assign IDs;
    # they only let local/provider exact evidence converge on the same identity.
    (re.compile(r"^God\s+of\s+War\s+III\s+Remastered$", re.I), "God of War III: Remastered"),
    (re.compile(r"^Terminator\s+Salvation\s*:\s*The\s+Video\s+game$", re.I), "Terminator Salvation"),
    (re.compile(r"^Need\s+For\s+Speed\s*:\s*Nitro$", re.I), "Need for Speed: Nitro"),
    (re.compile(r"^PETER\s+JACKSON[’']S\s+KING\s+KONG\s+GAMER[’']S\s+EDITION$", re.I), "Peter Jackson's King Kong: The Official Game of the Movie"),
    (re.compile(r"^PAC[- ]MAN\s+Mega\s+Tunnel\s+Battle\s+Chomp\s+Champs$", re.I), "PAC-MAN Mega Tunnel Battle: Chomp Champs"),
    (re.compile(r"^Last\s+Year\s+The\s+Nightmare$", re.I), "Last Year: The Nightmare"),
)


def _exact_family_alias_target(title: str) -> str | None:
    """Return one curated identity-equivalent alias target or ``None``.

    Unlike the broader diagnostic alias table, this table deliberately excludes DLC,
    expansion and package-to-parent relationships.  It is therefore safe for exact
    local sibling consolidation as long as all matching rules converge to one target.
    """
    clean = lookup_title(title)
    targets: dict[str, str] = {}
    for pattern, alias in _LOOKUP_EXACT_FAMILY_ALIAS_RULES:
        if pattern.fullmatch(clean):
            key = _provider_equivalent_title_key(lookup_title(alias))
            if key:
                targets.setdefault(key, alias)
    return next(iter(targets.values())) if len(targets) == 1 else None


_LOCAL_SINGLE_WORD_PARENT_ALLOWLIST = {"stellaris", "icarus", "northgard", "humankind", "zephon"}
_LOCAL_SEASON_PARENT_ALLOWLIST = {"snowrunner"}
_LOOKUP_TRAILING_ALIAS_GROUP = re.compile(r"^(.*?)\s+\(([^()]*)\)\s*$")
_LOOKUP_ABBREVIATION_RULES = (
    (re.compile(r"\bSOTFS\b", re.I), "Scholar of the First Sin"),
    (re.compile(r"\bGOTY\b", re.I), "Game of the Year Edition"),
    (re.compile(r"\bSE\s*$", re.I), "Special Edition"),
)


def _looks_like_release_group(content: str) -> bool:
    text = _SPACE.sub(" ", str(content or "")).strip(" -_|[]()")
    if not text:
        return False
    if _LOOKUP_STORE_ONLY_GROUP.match(text) or _LOOKUP_HASH_BUILD_GROUP.match(text):
        return True
    if re.fullmatch(r"(?:19|20)\d{2}", text):
        return True
    if re.fullmatch(r"(?:0?[1-9]|[12]\d|3[01])[./-](?:0?[1-9]|1[0-2])[./-](?:19|20)\d{2}", text):
        return True
    # Truncated scraper groups are common in the residual export.  Accept only
    # strongly release-like whole tails; meaningful subtitles remain untouched.
    if re.fullmatch(
        r"(?:update(?:\s+\w+)?|chapter\s+\d+(?:[-–]\d+)?|campaign|latest|non[- ]?vr|"
        r"playable|not\s+cracked|no\s+install|early\s+access|arcade\s+version|"
        r"single[- ]player\s+re[- ]release|inclu(?:des?|ding)?\b.*|release[-_]?\d+|"
        r"cs\d{3,}|b\d{2,}(?:\.\d+)?|v\.?|build\s*#?\s*\d+)",
        text, re.I,
    ):
        return True
    if re.fullmatch(r"[0-9a-f]{7,40}(?:-git)?", text, re.I):
        return True
    if re.fullmatch(
        r"(?:ENG|EN|GER|DE|RUS|RU|FRE|FRA|FR|SPA|ES|ESP|ITA|IT|POR|PT|BRA|"
        r"CHI|CHN|JAP|JP|TUR|POL|CZE|SWE|NOR|KOR|UKR|HUN|ARA|THA|THAI|VIE|IND)"
        r"(?:\s*[/|,+]\s*(?:ENG|EN|GER|DE|RUS|RU|FRE|FRA|FR|SPA|ES|ESP|ITA|IT|POR|PT|BRA|"
        r"CHI|CHN|JAP|JP|TUR|POL|CZE|SWE|NOR|KOR|UKR|HUN|ARA|THA|THAI|VIE|IND))+",
        text, re.I,
    ):
        return True
    if re.fullmatch(
        r"(?:english|german|french|spanish|italian|portuguese|brazilian|polish|russian|ukrainian|"
        r"czech|turkish|japanese|chinese|korean|thai|vietnamese|hungarian)"
        r"(?:\s*[/|,+]\s*(?:english|german|french|spanish|italian|portuguese|brazilian|polish|"
        r"russian|ukrainian|czech|turkish|japanese|chinese|korean|thai|vietnamese|hungarian))+",
        text, re.I,
    ):
        return True
    if re.fullmatch(
        r"(?:builds?\s*(?:#?\d+[\s/,+-]*)+|b[-_]?\d{2,}(?:\.\d+)?|release|"
        r"explore\s+update|update\s*\d*(?:\s*/\s*\d+)?|campaign|all\s+episodes?.*|"
        r"contains\s+\d+\s+games?(?:\s+total)?|out\s+of\s+\d+|mult\s*i?\s*\d+)",
        text, re.I,
    ):
        return True
    return bool(_LOOKUP_RELEASE_GROUP_TOKEN.search(text))


def _strip_lookup_release_groups(value: str) -> str:
    """Strip bounded release metadata groups without touching meaningful subtitles.

    Real feeds contain nested or occasionally unbalanced ``(...)``/``[...]`` groups.
    We only delete groups that carry a strong packaging/runtime signal, so title
    parentheses such as ``(3D Remake)`` remain available to provider matching.
    """
    s = str(value or "")
    # Peel innermost balanced groups first so nested DODI/FitGirl specs converge.
    for _ in range(10):
        before = s
        s = re.sub(r"\(([^()]*)\)", lambda m: " " if _looks_like_release_group(m.group(1)) else m.group(0), s)
        s = re.sub(r"\[([^\[\]]*)\]", lambda m: " " if _looks_like_release_group(m.group(1)) else m.group(0), s)
        if s == before:
            break
    # Some scraped titles are cut before the final bracket. If the dangling tail is
    # clearly packaging metadata, drop it instead of poisoning every provider query.
    for opener in ("(", "["):
        pos = s.rfind(opener)
        if pos >= 0:
            closer = ")" if opener == "(" else "]"
            tail = s[pos + 1:]
            dangling_release = _looks_like_release_group(tail)
            if opener == "[" and _LOOKUP_TECH_TOKEN.search(tail):
                dangling_release = True
            if closer not in tail and dangling_release:
                s = s[:pos]
    return _SPACE.sub(" ", s).strip()


def _strip_lookup_technical_brackets(value: str) -> str:
    """Remove release/runtime tags while preserving meaningful title brackets."""
    def repl(match: re.Match) -> str:
        content = str(match.group(1) or "")
        return " " if _LOOKUP_TECH_TOKEN.search(content) else match.group(0)
    return _LOOKUP_TECH_BRACKET.sub(repl, value)


def _lookup_allows_non_pc(title: str) -> bool:
    """Emulated PC packages may legitimately map to a console-only IGDB game."""
    return bool(_LOOKUP_EMU_MARKER.search(str(title or "")))


def _item_source_title(item: Any) -> str:
    """Return the unmodified provider title when CatalogItem preserved one.

    v31 keeps release evidence separate from the cleaned display title. Older items
    without the field remain fully compatible and simply fall back to ``item.title``.
    """
    extra = getattr(item, "extra", None)
    if isinstance(extra, dict):
        raw = str(extra.get("source_title") or "").strip()
        if raw:
            return raw
    return str(getattr(item, "title", "") or "")



def _strip_trailing_orphan_delimiters(value: str) -> str:
    s = str(value or "")
    while s.endswith(")") and s.count(")") > s.count("("):
        s = s[:-1].rstrip()
    while s.endswith("]") and s.count("]") > s.count("["):
        s = s[:-1].rstrip()
    return s


def _strip_dangling_duplicate_alias(value: str) -> str:
    """Drop an identical balanced alias or a demonstrably repeated truncated alias.

    LinuxRuleZ contains rows such as ``Mafia III ... (Mafia 3``.  Treating any
    unclosed parenthesis as noise would be unsafe, so require the short tail to be
    mostly composed of tokens already present in the main title after Roman/digit
    folding.
    """
    s = str(value or "")
    if s.count("(")==s.count(")"):
        duplicate=re.fullmatch(r"(.+?)\s*\(([^()]+)\)",s.strip())
        if duplicate:
            main,alias=duplicate[1].strip(),duplicate[2].strip()
            def alias_key(text):
                # Dotted acronyms are equivalent; ordinary word boundaries are
                # semantic (Darkseed / Dark Seed retain their curated alias).
                text=re.sub(r'(?i)(?<!\w)(?:[a-z]\.){2,}(?:[a-z](?!\w))?',lambda m:m[0].replace('.',''),text)
                return ' '.join(re.findall(r'[^\W_]+',text.casefold()))
            key=alias_key(main)
            if len(key.replace(' ',''))>=4 and any(ch.isalpha() for ch in key) and key==alias_key(alias):
                return main
    if s.count("(") <= s.count(")"):
        return s
    pos = s.rfind("(")
    if pos < 1:
        return s
    main = s[:pos].strip()
    tail = s[pos + 1:].strip()
    if not main or not tail or len(tail) > 80:
        return s
    roman = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6",
             "vii": "7", "viii": "8", "ix": "9", "x": "10"}
    def tokens(text: str) -> set[str]:
        text = text.replace("’", "'").casefold().replace("'", "")
        raw = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE).split()
        return {roman.get(tok, tok) for tok in raw if tok}
    main_tokens = tokens(main)
    tail_tokens = tokens(tail)
    if not tail_tokens or len(tail_tokens) > 8:
        return s
    if len(main_tokens & tail_tokens) / len(tail_tokens) >= 0.60:
        return main
    return s


@memoize()
def lookup_title(title: str) -> str:
    """Return a search-friendly game title without changing the stable binding key.

    Real source releases often append build/version/runtime/provider tags.  Matching
    strips only known technical packaging noise, while the original title and stable
    binding key remain untouched for provenance/manual overrides.
    """
    original = clean_base_title(title)
    semantic = _v50_semantic_numeric_title(original)
    if semantic:
        return semantic
    s = original
    linuxrulez_bare_adult_18 = bool(re.search(r"\[\s*LinuxRuleZ!\s*\]\s*18\s*$", original, re.I))
    # Repeat because removing one trailing token can expose another one.
    for _ in range(10):
        before = s
        s = _strip_lookup_release_groups(s)
        s = _strip_dangling_duplicate_alias(s)
        s = _strip_lookup_technical_brackets(s)
        s = _LOOKUP_BRACKET_NOISE.sub(" ", s)
        s = _LOOKUP_DANGLING_SIZE.sub("", s)
        s = _LOOKUP_DASH_VERSION_TAIL.sub("", s)
        s = _LOOKUP_ANCILLARY_PLUS_TAIL.sub("", s)
        s = _LOOKUP_WITH_ACHIEVEMENTS_TAIL.sub("", s)
        s = _LOOKUP_PLUS_PACKAGE_TAIL.sub("", s)
        s = _LOOKUP_VERSION_PACKAGE_TAIL.sub("", s)
        s = _LOOKUP_COMMA_VERSION_REMAINDER.sub("", s)
        s = _LOOKUP_NUMERIC_BUILD_REMAINDER.sub("", s)
        s = _LOOKUP_B_PREFIX_BUILD_TAIL.sub("", s)
        s = _LOOKUP_PRD_BUILD_TAIL.sub("", s)
        s = _LOOKUP_V_BUILDSTAMP_TAIL.sub("", s)
        s = _LOOKUP_DANGLING_LANG_GROUP.sub("", s)
        s = _LOOKUP_LEADING_COLLECTION_TAG.sub("", s)
        s = _LOOKUP_DANGLING_TECH_TAG.sub("", s)
        s = _LOOKUP_TRAILING_PLUS_HD.sub("", s)
        s = _LOOKUP_FREE_DOWNLOAD_TAIL.sub(" ", s)
        s = _LOOKUP_LANGUAGE_ADDED_GROUP.sub(" ", s)
        s = _LOOKUP_RUSSIAN_VERSION_GROUP.sub(" ", s)
        s = _LOOKUP_TRAILING_DUP_MARKER.sub("", s)
        s = _LOOKUP_TRAILING_UNDEFINED.sub("", s)
        s = _LOOKUP_SELECTIVE_DOWNLOAD_TAIL.sub("", s)
        s = _LOOKUP_STORE_VERSION_GROUP.sub("", s)
        s = _LOOKUP_DANGLING_BUILD_GROUP.sub("", s)
        s = _LOOKUP_DANGLING_LANGUAGE_WORDS.sub("", s)
        s = _LOOKUP_DANGLING_MIXED_LANGUAGE_GROUP.sub("", s)
        s = _LOOKUP_DANGLING_TECH_BRACKET.sub("", s)
        s = _LOOKUP_BUILDS_TAIL.sub("", s)
        s = _LOOKUP_TRAILING_BUILD_ALNUM.sub("", s)
        s = _LOOKUP_ADULT_MARKER_TAIL.sub("", s)
        s = _LOOKUP_FINAL_STATE_GROUP.sub(" ", s)
        # Real LinuxRuleZ emulation packages commonly use e.g.
        # ``(v1.10 + Yuzu/Ryujinx Emus for PC, MULTi5)``. The whole parenthetical
        # is release metadata when it starts with a version token.
        s = _LOOKUP_PAREN_VERSION_ANY.sub(" ", s)
        s = _LOOKUP_PAREN_VERSION.sub(" ", s)
        s = _LOOKUP_PAREN_YEAR.sub(" ", s)
        s = _LOOKUP_BUILD_TAIL.sub("", s)
        s = _LOOKUP_VERSION_TAIL.sub("", s)
        s = _LOOKUP_BARE_SEMVER_TAIL.sub("", s)
        s = _LOOKUP_BARE_BUILD_TAIL.sub("", s)
        s = _LOOKUP_DLC_TAIL.sub("", s)
        s = _LOOKUP_DEDICATED_SERVER_TAIL.sub("", s)
        s = _LOOKUP_EDITION_TAIL.sub("", s)
        s = _LOOKUP_EDITION_SHORT_TAIL.sub("", s)
        s = _LOOKUP_PLAY_INSTALL_TAIL.sub("", s)
        s = _LOOKUP_SCENE_TAIL.sub("", s)
        s = _LOOKUP_INCLUDED_CONTENT_TAIL.sub("", s)
        s = _LOOKUP_SPLIT_VERSION_LETTER_TAIL.sub("", s)
        s = _LOOKUP_SCENE_RELEASE_TAG_TAIL.sub("", s)
        s = _LOOKUP_REGION_MEDIA_GROUP.sub(" ", s)
        s = _LOOKUP_REGION_MEDIA_TAIL.sub("", s)
        s = _LOOKUP_DANGLING_REGION_GROUP.sub("", s)
        s = _LOOKUP_DISC_TAIL.sub("", s)
        s = _LOOKUP_PLUS_EXTRAS_TAIL.sub("", s)
        s = _LOOKUP_BARE_EXTRAS_TAIL.sub("", s)
        s = _strip_trailing_orphan_delimiters(s)
        s = re.sub(r"\s*\[(?:UPDATE ONLY|UPDATE|HOTFIX)\]\s*", " ", s, flags=re.I)
        s = _SPACE.sub(" ", s).strip(" -–—_|[],;/")
        if s == before:
            break
    # A handful of long-lived Age of Empires repack conventions reorder the HD
    # marker or append bundled expansion names. Preserve the actual store identity
    # instead of querying IGDB with the packaging title.
    m = _LOOKUP_AOE_HD_RISE.match(s)
    if m:
        s = f"{m.group(1)} HD"
    m = _LOOKUP_AOE_HD_REORDER.match(s)
    if m:
        s = f"Age of Empires {m.group(1)} HD"
    m = _LOOKUP_AOE3_BUNDLE.match(s)
    if m:
        s = m.group(1)
    s = _LOOKUP_RUSSIAN_COLLECTION.sub(lambda m: "Collection" if m.group(1) == "К" else "collection", s)
    m = _LOOKUP_TRAILING_ARTICLE.match(s)
    if m and not re.search(r"[,(\[]", m.group("title")):
        s = f"{m.group('article').capitalize()} {m.group('title')}"
    if linuxrulez_bare_adult_18:
        s = re.sub(r"\s+18\s*$", "", s).strip(" -–—_|[],;/")
    s = _edge_strip(s, " ")
    for opener, closer in (("(", ")"), ("[", "]")):
        if s.count(opener) > s.count(closer) and (s + closer) in original:
            s = s + closer
        if s.count(closer) > s.count(opener) and (opener + s) in original:
            s = opener + s
    return s or original



@memoize()
def safe_parent_suffix(suffix: str) -> bool:
    """Only leading packaging wording can justify a title-prefix fallback."""
    value=str(suffix or '').strip()
    if re.match(r"^(?:\d{1,3}(?:st|nd|rd|th)\s+(?:year\s+)?anniversary|(?:golden|silver|platinum)\s+season\s+(?:pack|bundle)|(?:the\s+)?final\s+chapter)\b",value,re.I):return True
    return bool(re.match(r"^(?:(?:digital|ultimate|complete|deluxe|gold|premium|special|collector'?s?|anniversary)\s+)*(?:edition|bundle|pack|upgrade|hotfix|update|multiplayer|co[- ]?op|soundtrack|ost|bonus|supporter|dlcs?|expansion|skin|texture|content|campaign|chapter|artbook|toolkit|mods?|add[- ]?ons?|fix|new\s+stage|season|map|weapon|armor|cosmetic|vulkan|achievement)\b",str(suffix or '').strip(),re.I))

@memoize_list()
def lookup_title_variants(title: str, source: str | None = None) -> list[str]:
    """Ordered conservative provider queries for one noisy release title.

    Variants are only used after the precise lookup failed.  Besides release/edition
    packaging, real feeds also use aliases (``Grand Theft Auto V / GTA V``), common
    store abbreviations (``SOTFS``, ``GOTY``, trailing ``SE``), duplicate aliases in
    parentheses and a release year appended to the display name.  These are generated
    as alternatives instead of rewriting the stable/manual binding key.
    """
    primary = lookup_title(title)
    out: list[str] = []

    def add(value: str) -> None:
        value = _edge_strip(_SPACE.sub(" ", str(value or "")), " -–—_|[],;/")
        if value and value not in out:
            out.append(value)

    add(primary)

    # v58: source-aware exact provider fallbacks derived from the real residual
    # export.  They intentionally do not change ``lookup_title`` or the persistent
    # binding key: the precise source spelling remains authoritative, while providers
    # get a clean second query for obvious storefront/repack wrappers.
    source_key = re.sub(r"[^a-z0-9]+", " ", str(source or "").casefold()).strip()
    for seed in list(out):
        cleaned = _LOOKUP_PROVIDER_DASH_STORE_SUFFIX.sub("", seed)
        if cleaned != seed:
            add(cleaned)
        cleaned = _LOOKUP_PROVIDER_RERELEASE_GROUP.sub("", seed)
        if cleaned != seed:
            add(cleaned)
        cleaned = _LOOKUP_PROVIDER_ALL_EPISODES_SUFFIX.sub("", seed)
        if cleaned != seed:
            add(cleaned)
        if "fitgirl" in source_key:
            cleaned = _LOOKUP_FITGIRL_GAME_SUFFIX.sub("", seed)
            if cleaned != seed:
                add(cleaned)
            cleaned = _LOOKUP_FITGIRL_FIX_SUFFIX.sub("", seed)
            if cleaned != seed:
                add(cleaned)
            cleaned = _LOOKUP_FITGIRL_FIRST_REPACK_GROUP.sub("", seed)
            if cleaned != seed:
                add(cleaned)

    # 0.1.324: a localized title appended in parentheses (« GUN (Оружие) », « Etherlords 2
    # (Демиурги II) ») is an alias of the release, not part of the game name. Provider-only
    # query; the binding key keeps the source spelling.
    for seed in list(out):
        cleaned = re.sub(r"\s*\((?=[^()]*[\u0400-\u04ff])(?![^()]*[a-z]{3})[^()]*\)\s*$", "", seed, flags=re.I)
        if cleaned != seed:
            add(cleaned)

    # Re-run the re-release/store cleanup on newly-created candidates so
    # ``FINAL FANTASY VII (2026 Re-release) – Steam`` reaches the base title in one
    # provider pass without a fuzzy match.
    for seed in list(out):
        cleaned = _LOOKUP_PROVIDER_DASH_STORE_SUFFIX.sub("", seed)
        cleaned = _LOOKUP_PROVIDER_RERELEASE_GROUP.sub("", cleaned)
        if cleaned != seed:
            add(cleaned)

    # v0.1.104: the official game title literally includes square brackets. Generic
    # query normalization strips brackets, so preserve this one verified spelling as
    # a provider-only exact candidate. PCGamingWiki keeps its older narrow candidate
    # policy and therefore does not inherit this exception.
    if re.fullmatch(r"(?:REDACTED\s*/\s*)?\[?REDACTED\]?$", primary, re.I) or re.fullmatch(r"REDACTED\s*/\s*\[REDACTED", primary, re.I):
        if "[REDACTED]" not in out:
            out.append("[REDACTED]")
    # Preserve the useful intermediate “official edition without optional pack” before
    # trying the more aggressive base-game fallback.  This keeps exact store editions
    # (e.g. Age of Empires II: Definitive Edition) ahead of the parent/base candidate.
    pack_only = _LOOKUP_FALLBACK_PACK_GROUP.sub("", primary)
    pack_only = _SPACE.sub(" ", pack_only).strip(" -–—_|[],;/")
    if pack_only and pack_only != primary:
        add(pack_only)
    current = primary
    for _ in range(6):
        before = current
        current = _LOOKUP_TRAILING_DUP_MARKER.sub("", current)
        current = _LOOKUP_ADULT_MARKER_TAIL.sub("", current)
        current = _LOOKUP_PLAY_INSTALL_TAIL.sub("", current)
        current = _LOOKUP_FALLBACK_PACK_GROUP.sub("", current)
        current = _LOOKUP_FALLBACK_CONTENT_SUFFIX.sub("", current)
        current = _LOOKUP_FALLBACK_BUNDLE.sub("", current)
        current = _LOOKUP_FALLBACK_EDITION.sub("", current)
        current = _LOOKUP_MARKETING_EDITION_TAIL.sub("", current)
        current = _LOOKUP_ULTIMATE_SURVIVOR_TAIL.sub("", current)
        # Removing “The Definitive Edition” can leave a dangling “: The”. Drop that
        # orphan article only when it is the complete trailing segment.
        current = re.sub(r"\s*[-–—:]\s*the\s*$", "", current, flags=re.I)
        # A plain “Collection” is usually store/repack packaging.  Preserve explicit
        # multi-game ranges such as “Collection (Parts I-XV)” because those really are
        # anthologies and must stay manual/reviewable rather than being guessed.
        if not _LOOKUP_SERIES_COLLECTION.search(current):
            current = _LOOKUP_COLLECTION_TAIL.sub("", current)
        current = _LOOKUP_DUPLICATE_NUMERAL.sub(lambda m: m.group(1), current)
        current = _SPACE.sub(" ", current).strip(" -–—_|[],;/")
        add(current)
        if current == before:
            break

    # Expand provider/store abbreviations without making them canonical.  They are
    # especially common in SteamRIP titles and otherwise poison exact Steam/IGDB hits.
    for seed in list(out):
        for pattern, replacement in _LOOKUP_ABBREVIATION_RULES:
            expanded = pattern.sub(replacement, seed)
            if expanded != seed:
                add(expanded)

    # ``A / B`` is very commonly a long title plus acronym/alternate store title.
    # Query each side, but never collapse the stable release title itself.
    for seed in list(out):
        parts = [x.strip() for x in re.split(r"\s+/\s+", seed) if x.strip()]
        if 2 <= len(parts) <= 3:
            for part in parts:
                if len(part) >= 3 and not re.fullmatch(r"v?\d[\d._-]*", part, re.I):
                    add(part)

    # LinuxRuleZ often adds a duplicate textual alias after the real title, e.g.
    # ``Assassin's Creed III (3) (Assassins Creed)``.  Remove the final group only
    # when most of its words are already present in the main title.
    for seed in list(out):
        match = _LOOKUP_TRAILING_ALIAS_GROUP.match(seed)
        if not match:
            continue
        main, alias = match.group(1).strip(), match.group(2).strip()
        main_key = _numeric_equivalent_norm(_match_normalized_title(main))
        alias_key = _numeric_equivalent_norm(_match_normalized_title(alias))
        main_tokens = set(main_key.split())
        alias_tokens = set(alias_key.split())
        overlap = (len(main_tokens & alias_tokens) / len(alias_tokens)) if alias_tokens and main_tokens else 0.0
        alias_compact = _compact_equivalent_norm(alias_key)
        main_compact = _compact_equivalent_norm(main_key)
        compact_duplicate = len(alias_compact) >= 5 and alias_compact in main_compact
        if overlap >= 0.60 or compact_duplicate:
            add(main)
            add(_LOOKUP_DUPLICATE_NUMERAL.sub(lambda m: m.group(1), main))

    # A bare trailing year is useful as a tie-break hint but is almost never part of
    # the official provider name (``Dead Space 2008``).  The raw source title is still
    # passed to the IGDB picker so 2008/2023 homonyms remain distinguishable.
    for seed in list(out):
        without_year = _LOOKUP_TRAILING_YEAR.sub("", seed).strip()
        if without_year != seed:
            add(without_year)

    # Provider/store titles normally omit marketing/runtime suffixes that some
    # scrapers append to the visible name.  Keep these as second-chance variants so
    # a real game that officially contains “VR” or a parenthetical subtitle is never
    # rewritten in the durable catalogue merely because a broad rule exists.
    for seed in list(out):
        without_vr = _LOOKUP_FALLBACK_VR_TAIL.sub("", seed).strip()
        if without_vr != seed:
            add(without_vr)
        without_pc = _LOOKUP_FALLBACK_PC_TAIL.sub("", seed).strip()
        if without_pc != seed:
            add(without_pc)
        without_complete_season = _LOOKUP_FALLBACK_COMPLETE_SEASON_TAIL.sub("", seed).strip()
        if without_complete_season != seed:
            add(without_complete_season)
        without_complete_season_episodes = _LOOKUP_COMPLETE_SEASON_EPISODES_TAIL.sub("", seed).strip()
        if without_complete_season_episodes != seed:
            add(without_complete_season_episodes)
        without_hash_version = _LOOKUP_TRAILING_HASH_VERSION.sub("", seed).strip()
        if without_hash_version != seed:
            add(without_hash_version)
        without_remastered_version = _LOOKUP_PLUS_REMASTERED_VERSION_TAIL.sub("", seed).strip()
        if without_remastered_version != seed:
            add(without_remastered_version)
        without_acronym = _LOOKUP_FALLBACK_ACRONYM_GROUP.sub("", seed).strip()
        if without_acronym != seed:
            add(without_acronym)
        without_update = _LOOKUP_FALLBACK_UPDATE_TAIL.sub("", seed).strip()
        if without_update != seed:
            add(without_update)
        without_named_version = _LOOKUP_FALLBACK_NONDIGIT_VERSION_GROUP.sub("", seed).strip()
        if without_named_version != seed:
            add(without_named_version)
        without_store = _LOOKUP_TRAILING_STORE_MARKER.sub("", seed).strip()
        if without_store != seed:
            add(without_store)
        without_prefix_acronym = _LOOKUP_LEADING_ACRONYM_PREFIX.sub("", seed).strip()
        if without_prefix_acronym != seed:
            add(without_prefix_acronym)
        without_inline_acronym = _LOOKUP_INLINE_ACRONYM_MARKER.sub(" ", seed)
        without_inline_acronym = _SPACE.sub(" ", without_inline_acronym).strip(" -–—_|[],;/")
        if without_inline_acronym != seed:
            add(without_inline_acronym)
        without_complete_set = _LOOKUP_COMPLETE_SET_TAIL.sub("", seed).strip()
        if without_complete_set != seed:
            add(without_complete_set)
        without_beta = _LOOKUP_TRAILING_BETA.sub("", seed).strip()
        if without_beta != seed:
            add(without_beta)
        reverse_dup = _LOOKUP_REVERSE_DUPLICATE_NUMERAL.sub(
            lambda m: m.group("digit") if {
                "II": "2", "III": "3", "IV": "4", "V": "5", "VI": "6",
                "VII": "7", "VIII": "8", "IX": "9", "X": "10",
            }.get(m.group("roman").upper()) == m.group("digit") else m.group(0),
            seed,
        ).strip()
        if reverse_dup != seed:
            add(reverse_dup)

    # Online-Fix appends several build/version syntaxes after the real title:
    # ``Lethal Company 68``, ``Arctico 1.0ac``, ``MetaPhysical B.10.2.4``,
    # ``Ravenfield EA 26`` or timestamp builds.  These are source-aware second-chance
    # variants only.  A provider/local exact hit is still required, and plausible
    # four-digit calendar years are never removed.
    if "online-fix" in str(source or "").casefold():
        for seed in list(out):
            for pattern in (_LOOKUP_ONLINEFIX_DOTTED_TAIL, _LOOKUP_ONLINEFIX_PREFIXED_BUILD_TAIL, _LOOKUP_ONLINEFIX_BUILD_TAIL):
                match = pattern.match(seed)
                if not match:
                    continue
                base = match.group("base").strip(" -–—_|[],;/")
                token = match.group("build")
                words = _match_normalized_title(base).split()
                if pattern is _LOOKUP_ONLINEFIX_BUILD_TAIL:
                    digits = re.match(r"\d+", token)
                    digit_text = digits.group(0) if digits else ""
                    number = int(digit_text) if digit_text else 0
                    if len(digit_text) == 4 and 1970 <= number <= 2100:
                        continue
                    # Multi-word game names safely tolerate 2+ digit opaque counters;
                    # single-word names require 3+ digits to avoid chopping numbered
                    # official titles such as ``Portal 2``.
                    if len(words) >= 2 and len(digit_text) >= 2:
                        add(base)
                    elif len(words) == 1 and len(digit_text) >= 3:
                        add(base)
                elif words:
                    add(base)
                break

    # LinuxRuleZ occasionally emits a broken adult marker *after* the closing source
    # tag (``[LinuxRuleZ!]18``, ``[LinuxRuleZ!] +18`` or ``[LinuxRuleZ!]189``).
    # Only strip the numeric tail when the raw source text proves this exact scraper
    # corruption, so legitimate year/numbered game titles such as FIFA 18 are safe.
    raw_title = str(title or "")
    source_lc = str(source or "").casefold()
    if "linuxrulez" in source_lc and re.search(r"\[LinuxRuleZ!\]\s*(?:\+?18|189)\s*$", raw_title, re.I):
        for seed in list(out):
            cleaned = re.sub(r"\s*(?:\+?18|189)\s*$", "", seed, flags=re.I).strip(" -–—_|[],;/")
            if cleaned and cleaned != seed:
                add(cleaned)

    # A malformed closing technical bracket can leave ``DXVK/Wine/FSync`` in the
    # lookup title. Restrict this repair to LinuxRuleZ-labelled input and exact
    # technical token sequences.
    if "linuxrulez" in source_lc:
        for seed in list(out):
            cleaned = re.sub(
                r"\s+(?:DXVK|VKD3D|Proton)(?:/(?:Wine|Proton|ESync|FSync)){1,3}\s*$",
                "", seed, flags=re.I,
            ).strip(" -–—_|[],;/")
            if cleaned and cleaned != seed:
                add(cleaned)

    # DLC/anniversary/package parent fallbacks are useful for a single product, but
    # they are unsafe for explicit multi-game series collections (``Parts I-XVIII``).
    # A collection may contain a component whose parent title exists uniquely at a
    # provider; querying that parent would then bind the whole anthology to one game.
    # Keep the collection's precise/full-title queries, but never generate parent/base
    # fallbacks from an explicit series range.
    series_collection = bool(_LOOKUP_SERIES_COLLECTION.search(str(title or "")))

    # DLC/anniversary package releases should be allowed to discover their base game
    # when the precise provider title has no hit.  Exact provider uniqueness is still
    # required by the Steam/IGDB acceptance path, so this broadens discovery without
    # turning an arbitrary subtitle into an automatic match.
    if not series_collection:
        for seed in list(out):
            match = _LOOKUP_PARENT_CONTENT_SUFFIX.match(seed)
            if match and safe_parent_suffix(seed[len(match.group("base")):].strip(" -–—:+,;/")):
                add(match.group("base"))

    # Edition/package suffixes can identify the base game even when the source uses a
    # marketing name that is absent from Steam/IGDB.  This remains a second-chance
    # provider query: the base title itself must exist uniquely at the provider.
    if not series_collection:
        for seed in list(out):
            m = _LOOKUP_PARENT_MARKETING_SUFFIX.match(seed)
            if m and len(_match_normalized_title(m.group("base")).split()) >= 2 and safe_parent_suffix(seed[len(m.group("base")):].strip(" -–—:+,;/")):
                add(m.group("base"))

    # Full-game repacks are often titled after the newest DLC (“Age of Wonders 4:
    # Empires and Ashes + 8 DLC”).  Only allow a colon-parent query when the raw source
    # title carries strong full-bundle evidence; this avoids flattening ordinary
    # subtitle games merely because they contain a colon. Explicit series collections
    # stay reviewable instead of inheriting one component's identity.
    if not series_collection and _LOOKUP_FULL_GAME_BUNDLE_MARKER.search(str(title or "")):
        for seed in list(out):
            if ":" not in seed:
                continue
            base, subtitle = (part.strip() for part in seed.split(":", 1))
            # A DLC count elsewhere in the release name does *not* prove that an
            # arbitrary subtitle is DLC.  Older builds could flatten genuine games
            # such as ``Resident Evil 4: Remake`` or ``...: Durins Folk`` to their
            # franchise/base title merely because ``+ 8 DLC`` was appended.  Only
            # collapse when the subtitle itself is explicit package/content wording,
            # and never through protected remake/remaster/VR markers.
            if _LOOKUP_FUZZY_PROTECTED_MARKERS.search(subtitle):
                continue
            if not _LOOKUP_SAFE_PARENT_SUFFIX.search(subtitle) or not safe_parent_suffix(subtitle):
                continue
            if len(_match_normalized_title(base).split()) >= 2:
                add(base)

    # Diagnostic-derived compatibility aliases.  These are exact, conservative
    # provider aliases/renames observed across common stores.
    for seed in list(out):
        if re.fullmatch(r"The\s+Elder\s+Scrolls\s*:\s*Skyrim", seed, re.I):
            add("The Elder Scrolls V: Skyrim")
        if re.fullmatch(r"(?:The\s+)?Elder\s+Scrolls\s+(?:5|V)\s*:\s*Skyrim", seed, re.I):
            add("The Elder Scrolls V: Skyrim")
        if "linuxrulez" in source_key and re.fullmatch(r"God\s+of\s+War\s+(?:II|2)\s+HD", seed, re.I):
            add("God of War II")
        if re.fullmatch(r"20\s+Minute\s+Till\s+Dawn", seed, re.I):
            add("20 Minutes Till Dawn")
        if re.fullmatch(r"Age\s+of\s+Civilizations\s+(?:II|2)", seed, re.I):
            add("Age of History II")
        if re.fullmatch(r"Age\s+of\s+Empires\s+(?:II|2)\s+HD", seed, re.I):
            add("Age of Empires II (2013)")
        if re.fullmatch(r"Kingdom\s+Hearts\s*:\s*Memory\s+of\s+Melody", seed, re.I):
            add("Kingdom Hearts: Melody of Memory")
        if re.fullmatch(r"Guns[,]?\s*Gore\s*(?:&|and)\s*Cannoil\s+2", seed, re.I):
            add("Guns, Gore & Cannoli 2")
        if re.fullmatch(r"Yakuza\s+[ØO]", seed, re.I):
            add("Yakuza 0")
        if re.fullmatch(r"Death\s+or\s+Threat", seed, re.I):
            add("Death or Treat")
        if re.fullmatch(r"The\s+Complex\s*:\s*Expeditition", seed, re.I):
            add("The Complex: Expedition")
        if re.fullmatch(r"Attack\s+on\s+Titan\s*:\s*Wings\s+of\s+Freedom", seed, re.I):
            add("Attack on Titan A.O.T. Wings of Freedom")
        if re.fullmatch(r"Outlaws\s+Plus\s+Handful\s+of\s+Missions\s+Remaster", seed, re.I):
            add("Outlaws + Handful of Missions: Remaster")
        if re.fullmatch(r"Fast\s+and\s+Furious\s+Spy\s+Racers\s+Rise\s+of\s+Shifter", seed, re.I):
            add("Fast & Furious: Spy Racers Rise of SH1FT3R")
        if re.fullmatch(r"Metal\s+Gear\s+Solid\s+2\s*:\s*Sons\s+of\s+Liberty\s*-\s*HD\s+Master\s+Collection\s+Edition", seed, re.I):
            add("METAL GEAR SOLID 2: Sons of Liberty - Master Collection Version")
        if re.fullmatch(r"Metal\s+Gear\s+Solid\s+3\s*:\s*Snake\s+Eater\s*[-–—]\s*(?:HD\s+)?Master\s+Collection(?:\s+Edition)?", seed, re.I):
            add("METAL GEAR SOLID 3: Snake Eater - Master Collection Version")
        if re.fullmatch(r"Automation\s+The\s+Car\s+Company\s+Tycoon", seed, re.I):
            add("Automation: The Car Company Tycoon Game")
        if re.fullmatch(r"Herald\s*:\s*An\s+Interactive\s+Period\s+Drama", seed, re.I):
            add("Herald: The Interactive Period Drama")
        if re.fullmatch(r"Metal\s+Gear\s+Solid\s+2\s*:\s*Sons\s+of\s+Liberty\s*[-–—]\s*Master\s+Collection", seed, re.I):
            add("METAL GEAR SOLID 2: Sons of Liberty - Master Collection Version")
        if re.fullmatch(r"Assassin['’]?s\s+Creed\s+Director['’]?s\s+Cut", seed, re.I):
            add("Assassin's Creed: Director's Cut Edition")
        if re.fullmatch(r"Minecraft\s*:?\s*Story\s+Mode\s+Complete", seed, re.I):
            add("Minecraft: Story Mode Complete Season")
        if re.fullmatch(r"Minecraft\s*:?\s*Story\s+Mode\s+Season\s+Two\s+Complete", seed, re.I):
            add("Minecraft: Story Mode – Season Two")
        if re.fullmatch(r"WorldBox\s*-\s*God\s+Simulator\s+Image", seed, re.I):
            add("WorldBox - God Simulator")
        if re.fullmatch(r"Dead\s+Cell", seed, re.I):
            add("Dead Cells")
        if re.fullmatch(r"The\s+Walking\s+Dead\s+A\s+New\s+Frontier\s+The\s+Complete\s+Season", seed, re.I):
            add("The Walking Dead A New Frontier Complete Season")
        if re.fullmatch(r"GreedFall\s+(?:II|2)\s*:\s*The\s+Dying\s+World", seed, re.I):
            add("GreedFall: The Dying World")
        if re.fullmatch(r"Carmageddon\s+1\s+Max\s+Pack", seed, re.I):
            add("Carmageddon Max Pack")
        if re.fullmatch(r"Carmageddon\s+Max\s+Pack\s*\(Deathrace\)", seed, re.I):
            add("Carmageddon Max Pack")
        if re.fullmatch(r"The\s+Walking\s+Dead\s+Michonne\s+Complete\s+Season", seed, re.I):
            add("The Walking Dead: Michonne")
        # These are known Age of Wonders 4 expansion/package labels observed in the
        # source exports. Keep them as narrow aliases instead of restoring the old
        # generic "any subtitle + DLCs -> base game" rule.
        if re.fullmatch(r"Age\s+of\s+Wonders\s+4\s*:\s*Empires\s+and\s+Ashes", seed, re.I):
            add("Age of Wonders 4")
        if re.fullmatch(r"Age\s+of\s+Wonders\s+4\s*:\s*Singer\s+of\s+Storms(?:\s*-\s*Premium\s+Edition)?", seed, re.I):
            add("Age of Wonders 4")

    # v45 residual-export discovery aliases. These are provider-query variants only;
    # the exact reviewed AppID bridge above remains the authoritative fail-closed
    # fallback when a renamed title is absent from the current provider index.
    for seed in list(out):
        if re.fullmatch(r"1492\s*[-–—]\s*Colonization\s+of\s+the\s+New\s+World", seed, re.I):
            add("1492: A New World")
            add("Royal West India Company")
        if re.fullmatch(r"CreeperWorld", seed):
            add("Creeper World: Anniversary Edition")
        if re.fullmatch(r"Defense\s+Tactics\s*[-–—]\s*Tactical\s+Advantage", seed, re.I):
            add("Line Of Defense Tactics - Tactical Advantage")
        if re.fullmatch(r"Drink\s+More\s+Gulp", seed, re.I):
            add("Drink More Glurp")
        if re.fullmatch(r"EFGH\s*:\s*Escape\s+from\s+Garbage\s+House", seed, re.I):
            add("EFGH Escape from Garbage House")
        if re.fullmatch(r"FOOTAGE\s+REC\s*\(\s*FOOTAGE\s+BODYCAM\s*\)", seed, re.I):
            add("FOOTAGE BODYCAM")
        if re.fullmatch(r"Kind\s+Words\s+1", seed, re.I):
            add("Kind Words (lo fi chill beats to write to)")
            add("Kind Words")
        if re.fullmatch(r"Nero\s*[-–—]\s*The\s+Sniper", seed, re.I):
            add("NIRO")
        if re.fullmatch(r"Radium\s+2\s*\(\s*Ra2\s*\)", seed, re.I):
            add("Radium 2")
        if re.fullmatch(r"Silicon\s+Dreams\s*:\s*Fatality\s+and\s+Fame", seed, re.I):
            add("Silicon Dreams | cyberpunk interrogation")
            add("Silicon Dreams")
        if re.fullmatch(r"SpyFall", seed, re.I):
            add("SpyHunt")
        if re.fullmatch(r"The\s+Lord\s+of\s+the\s+Rings\s*:\s*Durins\s+Folk", seed, re.I):
            add("The Lord of the Rings: Return to Moria")
        if re.fullmatch(r"The\s+Movies\s*:\s*Stunts\s*(?:&|and)\s*Effects", seed, re.I):
            add("The Movies: Stunts and Effects")

    # v48 post-v47 residual aliases. Keep provider aliases narrow: only the
    # compressed historical title LodeRunnerTLR is globally safe to expand. The
    # Star Trek residual is intentionally NOT aliased globally because several
    # distinct products share that short title; its v48 bridge below requires the
    # Online-Fix source plus the observed 16062014 build/version evidence.
    for seed in list(out):
        if re.fullmatch(r"LodeRunnerTLR", seed, re.I):
            add("Lode Runner: The Legend Returns")

    # v47 post-v46 residual aliases.  These only broaden provider discovery; the
    # reviewed exact Steam bridge remains the authority for assigning an AppID.
    for seed in list(out):
        if re.fullmatch(r"Love\s+of\s+Magic\s+Book\s+1", seed, re.I):
            add("Love of Magic")
        if re.fullmatch(r"METATRON\s+CUBE", seed, re.I):
            add("NeuroMatrix")
        if re.fullmatch(r"MWNeus\s*\(\s*1\.0\s+Fix\s*\)", seed, re.I):
            add("MWNeus")
        if re.fullmatch(r"Royal\s+Roads\s+Portal", seed, re.I):
            add("Royal Roads 3 Portal")
        if re.fullmatch(r"Slave\s+Lord\s*:\s*Realms\s+of\s+Bondage", seed, re.I):
            add("Realms Of Bondage")

    # v46 post-v45 export aliases. These are discovery-only names for the exact
    # verified AppID bridge above; they never create an identity by themselves.
    for seed in list(out):
        if re.fullmatch(r"Coins\s+and\s+Wishpalm", seed, re.I):
            add("Coins & Wishpalm")
            add("硬币与仙人掌 (Coins & Wishpalm)")
        if re.fullmatch(r"eBaseball\s*:\s*Pro\s+Spirit\s+and\s+World\s+Baseball\s+Classic", seed, re.I):
            add("eBaseball™: PRO SPIRIT")
            add("eBaseball™: PRO SPIRIT 2026")
        if re.fullmatch(r"JianPo", seed, re.I):
            add("剑魄 JianPo")
        if re.fullmatch(r"New\s+Lands\s+5\s*:\s*The\s+Shadow\s+of\s+Alvaria", seed, re.I):
            add("New Lands: The Shadow of Alvaria")
        if re.fullmatch(r"Not\s+GTA\s+V", seed, re.I):
            add("NotTheNameWeWanted")
        if re.fullmatch(r"Nuwa", seed, re.I):
            add("女娲号 Nuwa")
        if re.fullmatch(r"STRANGER\s*\+\s*VR", seed, re.I):
            add("STRANGER")

    # Full-game packages often append a technical fix, soundtrack, DLC/expansion or
    # bonus payload after `` + ``.  Stripping that tail is a second-chance query only
    # and requires an explicit packaging marker, so anthologies such as ``DOOM + DOOM
    # II`` / ``Mega Man 1 + 2`` are left untouched.
    for seed in list(out):
        plus = _LOCAL_SAFE_PLUS_ADDON.match(seed)
        if plus and _LOCAL_SAFE_ADDON_MARKER.search(plus.group("addon")):
            base = plus.group("base").strip(" -–—_|[],;/")
            if base and (len(_match_normalized_title(base).split()) >= 2 or len(base) >= 5):
                add(base)
        openxcom = _LOOKUP_DANGLING_OPENXCOM.sub("", seed).strip()
        if openxcom and openxcom != seed:
            add(openxcom)

        # Obvious source/repack suffixes that are not part of a store game name.
        release_tail = re.sub(r"\s*[-–—]\s*(?:BuildID|Build\s+[A-Za-z0-9._-]+|Dev\s+Build|Final\s+Repack|Portable(?:\s*[-–—]\s*By\s+DODI)?)\s*$", "", seed, flags=re.I).strip()
        if release_tail and release_tail != seed:
            add(release_tail)
        activated = re.sub(r"\s+ACTiVATED\s*$", "", seed, flags=re.I).strip()
        if activated and activated != seed:
            add(activated)
        dangling_plus = re.sub(r"\s*\(\s*plus\s*$", "", seed, flags=re.I).strip()
        if dangling_plus and dangling_plus != seed:
            add(dangling_plus)

        ancillary = _LOOKUP_NONSEP_ANCILLARY_TAIL.match(seed)
        if ancillary:
            add(ancillary.group("base"))
        soundtrack = _LOOKUP_SOUNDTRACK_BUNDLE_TAIL.match(seed)
        if soundtrack:
            base = re.sub(r"\s+Game\s*$", "", soundtrack.group("base"), flags=re.I).strip()
            add(base)

        # Residual-export aliases/reorders whose target is an already-established
        # official identity.  These remain provider variants, not durable renames.
        if re.fullmatch(r"Divinity\s*:\s*Original\s+Sin\s+(?:II|2)\s*[-–—]\s*Definitive\s+Edition", seed, re.I):
            add("Divinity Original Sin 2 Definitive Edition")
        if re.fullmatch(r"The\s+Leviathan['’]s\s+Fantasy\s*\(\s*Leviatans?\s*\)", seed, re.I):
            add("The Leviathan's Fantasy")
        if re.fullmatch(r"Senua['’]s\s+Saga\s*:\s*Hellblade\s+(?:II|2)(?:\s+Enhanced)?", seed, re.I):
            add("Senua’s Saga: Hellblade II")
        if re.fullmatch(r"Rugby\s+League\s*/\s*Union\s+Team\s+Manager\s+3", seed, re.I):
            add("Rugby Union Team Manager 3")
        if re.fullmatch(r"Medieval\s+(?:II|2)\s*:\s*Total\s+War(?:\s*[-–—]?\s*Definitive\s+Edition)?", seed, re.I):
            add("Total War MEDIEVAL II Definitive Edition")
        if re.fullmatch(r"Empire\s*:\s*Total\s+War(?:\s*[-–—]?\s*Definitive\s+Edition)?", seed, re.I):
            add("Total War EMPIRE Definitive Edition")
        if re.fullmatch(r"Loco\s+Motive\s*:\s*Game", seed, re.I):
            add("Loco Motive")
        if re.fullmatch(r"WRC\s+8", seed, re.I):
            add("WRC 8 FIA World Rally Championship")
        if re.fullmatch(r"WRC\s+9", seed, re.I):
            add("WRC 9 FIA World Rally Championship")
        # "Pile Up!" is no longer an alias of "Pile Up! Box by Box" (2021): Steam
        # 2094910 "Pile Up!" (2025) is a different game with exactly that name.
        if re.fullmatch(r"ASTRONEER\s*:\s*(?:Custom\s+Games|Xenobiology)", seed, re.I):
            add("ASTRONEER")

        if re.fullmatch(r"Senua['’]s\s+Saga\s*:\s*Hellblade\s+(?:II|2)\s*\(\s*Senuas?\s*2\s*\)", seed, re.I):
            add("Senua’s Saga: Hellblade II")
        if re.fullmatch(r"Walkabout\s+Mini\s+Golf", seed, re.I):
            add("Walkabout Mini Golf VR")
        if re.fullmatch(r"Resident\s+Evil\s+2\s+Remake", seed, re.I):
            add("Resident Evil 2")
        if re.fullmatch(r"Resident\s+Evil\s+3\s+Remake", seed, re.I):
            add("Resident Evil 3")
        if re.fullmatch(r"The\s+Witcher\s+3", seed, re.I):
            add("The Witcher 3 Wild Hunt")

    # v0.1.82 export-driven cleanup: these are query variants only, never durable
    # renames.  They cover recurring full-game package naming seen in the user's
    # matched/unmatched exports while preserving multi-game collection safeguards.
    for seed in list(out):
        supporter = _LOOKUP_SUPPORTER_CONTENT_TAIL.sub("", seed).strip()
        if supporter and supporter != seed:
            add(supporter)
        # A bare Bundle is packaging when a provider has no such exact title. Keep it
        # behind the precise query so official bundle products still win first.
        plain_bundle = _LOOKUP_PLAIN_BUNDLE_TAIL.sub("", seed).strip()
        if plain_bundle and plain_bundle != seed and len(_match_normalized_title(plain_bundle).split()) >= 2:
            add(plain_bundle)
        for pattern, parent in _LOOKUP_DIAGNOSTIC_PARENT_RULES:
            if pattern.match(seed):
                add(parent)

    # v30 diagnostic-derived discovery aliases. These only add provider queries;
    # they never assign an ID and therefore still require the normal strict picker.
    _V30_EXACT_DISCOVERY_ALIASES = {'god of war iii remastered': ['God of War III: Remastered'], 'hood outlaws legends': ['Hood: Outlaws & Legends'], 'driv3r driver 3': ['DRIV3R', 'Driver 3'], 'peter jackson s king kong gamer s edition': ["Peter Jackson's King Kong: The Official Game of the Movie", "Peter Jackson's King Kong"], 'terminator salvation the video game': ['Terminator Salvation'], 'need for speed nitro': ['Need for Speed: Nitro'], 'the legend of zelda link s awakening': ["The Legend of Zelda: Link's Awakening", 'The Legend of Zelda: Link’s Awakening'], 'paper mario the thousand year door': ['Paper Mario: The Thousand-Year Door'], 'pokemon legends arceus': ['Pokémon Legends: Arceus', 'Pokemon Legends: Arceus'], 'cruis n blast': ["Cruis'n Blast"], 'disciples ii rise of the elves': ['Disciples II: Rise of the Elves'], 'disciples iii reincarnation': ['Disciples III: Reincarnation'], 'disciples iii renaissance': ['Disciples III: Renaissance'], 'disciples iii resurrection': ['Disciples III: Resurrection'], 'mass effect 1 le': ['Mass Effect Legendary Edition', 'Mass Effect'], 'mass effect 2 enhanced edition': ['Mass Effect 2'], 'laura bow 2 the dagger of amon ra': ['The Dagger of Amon Ra', 'Laura Bow 2: The Dagger of Amon Ra'], 'minecraft story mode a telltale games series': ['Minecraft: Story Mode - A Telltale Games Series', 'Minecraft: Story Mode'], 'the bard s tale iv barrows deep': ["The Bard's Tale IV: Barrows Deep"], 'thief of thieves season one volumes 1 2': ['Thief of Thieves: Season One'], 'tiebreak official game of the atp and wta': ['TIEBREAK: Official game of the ATP and WTA', 'TIEBREAK'], 'ufo2 extraterrestrials battle for mercury': ['UFO2: Extraterrestrials - Battle for Mercury'], 'warhammer 40 000 herald of oblivion': ['Warhammer 40,000: Legacy of Dorn - Herald of Oblivion', 'Warhammer 40,000: Legacy of Dorn: Herald of Oblivion']}
    # v37 residual aliases: official/provider spellings confirmed by the current
    # residual export.  These remain discovery-only aliases: they never assign an
    # ID unless IGDB returns a row that the strict picker accepts.
    _V37_EXACT_DISCOVERY_ALIASES = {
        'alansya chronicles fleeting iris': ['Fleeting Iris: Alansya Chronicles'],
        'infinitode 2': ['Infinitode 2: Infinite Tower Defense'],
        'suspects mystery mansion': ['Suspects: Mystery Mansion'],
        'the uncertain the last quiet day': ['The Uncertain: Last Quiet Day'],
        'uncharted the nathan drake collection': ['Uncharted: The Nathan Drake Collection'],
        'radiohead kid a mnesia exhibition': ['Kid A Mnesia Exhibition'],
        'pro cycling manager season 2017': ['Pro Cycling Manager 2017'],
        'the bard s tale iv barrows deep': ["The Bard's Tale IV"],
    }
    _V39_EXACT_DISCOVERY_ALIASES = {
        'brazilian drug dealer 3': ['BRAZILIAN DRUG DEALER 3: I OPENED A PORTAL TO HELL IN THE FAVELA TRYING TO REVIVE MIT AIA I NEED TO CLOSE IT'],
        'magicbook autobattler': ['Magicbook AutoBattler: Contract'],
        'sword of wonder': ["Sword of Wonder: It's Good to be a King"],
    }
    # v43 export-driven exact commercial-name aliases.  Every target below is an
    # official/current store spelling of the same game/package, not a fuzzy guess.
    # They only create provider/local lookup variants; normal uniqueness checks still
    # decide whether an identity may be persisted.
    _V43_EXACT_DISCOVERY_ALIASES = {
        'chessarama grandmaster edition': ['Chessarama'],
        'guilty gear strive unika blazing edition': ['GUILTY GEAR -STRIVE-'],
        'helldivers a new hell edition': ['HELLDIVERS Dive Harder Edition', 'HELLDIVERS'],
        'just ride apparent horizon': ['Just Ride：Apparent Horizon 狂飙：极限视界'],
        'kingdom wars the plague': ['Kingdom Wars 4'],
        'ufo2 extraterrestrials battle for mercury': ['UFO2: Extraterrestrials'],
        'whisper trip chapter 1': ['Whisper Trip'],
    }
    # v44 residual aliases verified against authoritative Steam app metadata.
    # Like previous discovery aliases, these only broaden the exact provider query;
    # the separate verified residual hint layer below is what can assign a Steam ID.
    _V44_EXACT_DISCOVERY_ALIASES = {
        'bubble bobble sugar dungeons': ['Bubble Bobble Sugar Dungeons Boosted'],
        'food truck renovation': ['Food Truck Simulator'],
        'lust academy season 4': ['Lust Academy Final'],
        'napoleon s eagles': ["Napoleon's Eagles: Game of the Napoleonic Wars"],
        'philna fanstasy': ['Philna Fantasy'],
        'polynomial': ['The Polynomial - Space of the music'],
        'warhammer 40 000 herald of oblivion': ['Legacy of Dorn: Herald of Oblivion', 'Legacy of Dorn: Herald of Oblivion (Classic)'],
    }
    _v30_key = _match_normalized_title(primary)
    for _v30_alias in _V30_EXACT_DISCOVERY_ALIASES.get(_v30_key, []):
        add(_v30_alias)
    for _v37_alias in _V37_EXACT_DISCOVERY_ALIASES.get(_v30_key, []):
        add(_v37_alias)
    for _v39_alias in _V39_EXACT_DISCOVERY_ALIASES.get(_v30_key, []):
        add(_v39_alias)
    for _v43_alias in _V43_EXACT_DISCOVERY_ALIASES.get(_v30_key, []):
        add(_v43_alias)
    # v44 keys are stored with lookup-normalization because apostrophe splitting is
    # significant for a couple of exact commercial names (e.g. Napoleon's Eagles).
    _v44_key = lookup_normalized_title(primary)
    for _v44_alias in _V44_EXACT_DISCOVERY_ALIASES.get(_v44_key, []):
        add(_v44_alias)

    for seed in list(out):
        for cleaned in _v398_note_variants(seed, source_key):
            add(cleaned)

    return out


# 0.1.398 — packaging notes of the sources added after the previous tuning (Gnarly Repacks,
# Appnetica, Game PC ISO). Measured on the 871 unmatched games of 29 November 2026: 150 of
# them sent a note with their name to the providers (« Sonic Unleashed (UnleashedRecomp »,
# « Enderal Forgotten Stories (MOD) », « Delta V Rings of Saturn Tungsten Edition »).
# These are extra provider queries only: the lookup title and the binding key keep the
# source spelling, and a provider still has to answer with that exact name.
_V398_TRAILING_GROUP = re.compile(r"\s*(?:\([^()]*\)?|\[[^\[\]]*\]?)\s*$")
_V398_MOD_MARK = re.compile(r"\s*\(\s*mod\s*\)?\s*$", re.I)
# Only wording that is edition vocabulary may be dropped, and only when some of it is
# there: « Fallout London One click Edition » must never be asked as « Fallout », nor
# « Blaster Master Edition » as « Blaster Master » (another game).
_V398_EDITION_WORD = (r"(?:digital|deluxe|ultimate|complete|gold|premium|special|standard|enhanced|definitive|"
                      r"collector['’]?s?|drm|free|full|dlcs?|extras?|bonus|soundtrack|ost|and|&)")
_V398_EDITION_TAIL = re.compile(
    r"^(?P<base>.{3,}?)[\s(]+(?P<label>(?:" + _V398_EDITION_WORD + r"\s+)*)"
    r"(?P<term>editions?|editon|version|set|bundle|pack|complete|goty)(?:\s+legacy)?\s*\)?\s*$", re.I)
_V398_PERCENT = re.compile(r"(?<=\d)\s+percent\b", re.I)
_V398_NOTE_SOURCES = ("gnarly", "appnetica")


def _v398_note_variants(seed: str, source_key: str) -> list[str]:
    out: list[str] = []
    text = _SPACE.sub(" ", str(seed or "")).strip()
    # « 100 Percent Orange Juice » is sold as « 100% Orange Juice ».
    percent = _V398_PERCENT.sub("%", text)
    if percent != text:
        out.append(percent)
    # A cut title can end on a bare bracket: « A.I.M. Artificial Intelligence Machine ( ».
    bare = re.sub(r"\s*[\(\[]\s*$", "", text)
    if bare != text:
        out.append(bare)
    noted = any(marker in source_key for marker in _V398_NOTE_SOURCES)
    if noted:
        # On these indexes a trailing group is always a note of the repack (patch, mod,
        # emulator, storefront, size), closed or cut: peel them one at a time.
        current = _V398_MOD_MARK.sub("", text)
        if current != text:
            out.append(current)
        for _ in range(4):
            shorter = _V398_TRAILING_GROUP.sub("", current).strip(" -–—_|,;/")
            if not shorter or shorter == current or len(shorter) < 3:
                break
            out.append(shorter)
            current = shorter
    if noted or "game pc iso" in source_key or "gamepciso" in source_key:
        # A named edition, bundle or pack of a game is that game for the providers.
        for candidate in [text] + list(out):
            match = _V398_EDITION_TAIL.match(candidate)
            if not match:
                continue
            base = match.group("base").strip(" -–—_|,;/:(")
            bare_tail = match.group("term").casefold() in {"complete", "goty"}
            if (match.group("label").strip() or bare_tail) and not re.search(r"(?i)\b(?:the|a|an|of|and)$", base):
                out.append(base)
    return [value for value in dict.fromkeys(out) if value and value != text]


def _lookup_title_variants_for_source(title: str, source: str | None = None) -> list[str]:
    """Compatibility wrapper for source-aware variants.

    A few integrations/tests monkeypatch ``lookup_title_variants`` with the historical
    one-argument callable.  Preserve that extension point while letting the built-in
    implementation use source-specific cleanup.
    """
    if source:
        try:
            return lookup_title_variants(title, source=source)
        except TypeError as exc:
            if "unexpected keyword argument" not in str(exc):
                raise
    return lookup_title_variants(title)



# Extra transformations used **only** for local identity reuse.  They never become
# provider queries: a variant is useful only when it lands exactly on one trusted
# Steam/IGDB signature already present in the current catalog/history.  This lets us
# repair aggressive scene/repack packaging without making Steam/IGDB fuzzy matching
# more permissive.
_LOCAL_EDITION_PROTECTED = {
    "remake", "remastered", "remaster", "definitive", "enhanced", "redux",
    "classic", "vr", "anniversary", "hd", "director", "directors",
}
_LOCAL_COMPLETE_PACK_TAIL = re.compile(r"\s+(?:the\s+)?complete\s+pack\s*$", re.I)
_LOCAL_DIGITAL_DELUXE_TAIL = re.compile(r"\s+(?:digital\s+)?deluxe\s*$", re.I)
_LOCAL_BARE_EDITION_TAIL = re.compile(r"\s+edition\s*$", re.I)
_LOCAL_NAMED_EDITION_TAIL = re.compile(r"^(?P<base>.+?)\s+(?P<label>[\w’'\-]{3,})\s+edition\s*$", re.I)
_LOCAL_MULTI_TAIL = re.compile(r"\s+multi\s*\d+\s*$", re.I)
_LOCAL_CHILLAS_PREFIX = re.compile(r"^\s*\[?chilla['’]s\s+art\]?\s*", re.I)
_LOCAL_SAFE_PLUS_ADDON = re.compile(r"^(?P<base>.+)\s+\+\s+(?P<addon>[^+]+)$", re.I)
_LOCAL_SAFE_ADDON_MARKER = re.compile(
    r"\b(?:dlcs?|expansions?|soundtracks?|ost|bonus|content|support|mods?|fix|crackfix|crashfix|"
    r"widescreen|resolutions?|textures?|patreon|pets?|pack|skins?|artbook)\b",
    re.I,
)
_LOOKUP_DANGLING_OPENXCOM = re.compile(r"\s*\(\s*OpenXcom\s*$", re.I)
_LOOKUP_NONSEP_ANCILLARY_TAIL = re.compile(
    r"^(?P<base>.+?)\s+(?P<suffix>(?:digital\s+)?artbook|toolkit|redkit|season\s+pass|"
    r"supporter\s+pack|4k\s+(?:movies?|textures?)\s+pack)\s*$", re.I
)
_LOOKUP_SOUNDTRACK_BUNDLE_TAIL = re.compile(
    r"^(?P<base>.+?)(?:\s+(?:and|&)\s+|\s+)(?P<suffix>soundtrack(?:\s+bundle)?)\s*$", re.I
)
_LOCAL_DOWNLOAD_SIZE_TAIL = re.compile(r"\s+From\s+\d+(?:\.\d+)?\s*(?:KB|MB|GB|TB)\s*$", re.I)
_LOCAL_TECH_PAREN_TAIL = re.compile(
    r"\s*\((?:FullHD[^)]*|Widescreen[^)]*|Added\s+Game\s+Settings[^)]*|"
    r"Uncensored|Epic\s+Games|The\s+Original\s+Rockstar\s+Title|"
    r"Mouse\s+Fixed|Updated|Fixed\s+for\s+Modern[^)]*|BetterRepack[^)]*)\)\s*$", re.I
)
# One observed technical suffix contains a nested '(SMP)' parenthesis. Keep this
# deliberately narrow instead of making the generic parenthetical cleaner greedy.
_LOCAL_SMP_TECH_PAREN_TAIL = re.compile(
    r"\s*\(Symmetric\s+MultiProcessing(?:\s*\(SMP\))?[^)]*\)\s*$", re.I
)
_LOCAL_REPACK_TAIL = re.compile(
    r"\s*[-–—]?\s*(?:Compressed\s+)?BetterRepack(?:\s+Release)?\s+[A-Za-z0-9._-]+"
    r"(?:\s+Hotfix\s+\d+)?\s*$", re.I
)
_LOCAL_MONKEY_REPACK_TAIL = re.compile(r"\s*[-–—]?\s*Monkey\s+Repack\s*$", re.I)
_LOCAL_LATEST_TAIL = re.compile(r"\s*\(?Latest\)?\s*$", re.I)
_LOCAL_EMULATOR_TAIL = re.compile(
    r"\s*(?:\([^)]*(?:Yuzu|Ryujinx|RPCS3|PCSX2|ePSXe)[^)]*\)|"
    r"\+\s*[^+]*(?:Yuzu|Ryujinx|RPCS3|PCSX2|ePSXe|Switch\s+Emulators?)[^+]*)\s*$", re.I
)


_STATED_YEAR_TAIL = re.compile(r"\(((?:19|20)\d{2})\)\s*$")


@memoize()
def _release_year_hint(title: str) -> int | None:
    """Extract a plausible release year from noisy source titles for disambiguation only.

    0.1.398: a year in parentheses at the very end is the release year the source states;
    it wins over a number that belongs to the name (« Cyberpunk 2077 (2020) » → 2020).
    """
    text = str(title or "")
    stated = _STATED_YEAR_TAIL.search(text)
    if stated and 1970 <= int(stated.group(1)) <= 2100:
        return int(stated.group(1))
    years = [int(x) for x in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", text)]
    years = [y for y in years if 1970 <= y <= 2100]
    return years[0] if years else None


@memoize_list()
def _local_identity_variants(title: str, source: str | None = None) -> list[str]:
    """Return conservative local-only exact-reuse variants.

    These variants are intentionally broader than provider queries because they are
    never accepted by themselves.  Callers must require an *exact* hit against
    trusted evidence and consensus on one core Steam/IGDB signature.
    """
    out: list[str] = []

    def add(value: str) -> None:
        value = _edge_strip(_SPACE.sub(" ", str(value or "")), " -–—_|[],;/")
        if value and value not in out:
            out.append(value)

    primary_local = lookup_title(title)
    explicit_year = _release_year_hint(title)
    yearless_local = _LOOKUP_TRAILING_YEAR.sub("", primary_local).strip() if explicit_year else primary_local
    for value in _lookup_title_variants_for_source(title, source=source):
        # Provider search may drop a trailing year and still use the raw-title year as
        # a disambiguation hint. Local evidence has no provider result context, so that
        # transformation is unsafe for official year-named products (sports games,
        # Microsoft Flight Simulator 2024, etc.). Keep the year in local reuse.
        if explicit_year and yearless_local != primary_local and _match_normalized_title(value) == _match_normalized_title(yearless_local):
            continue
        add(value)

    family_alias = _exact_family_alias_target(primary_local)
    if family_alias:
        add(family_alias)

    # Work from every normal provider variant so cleanup can compose, e.g.
    # ``Foo Complete Pack MULTi8`` -> ``Foo``.
    for _ in range(3):
        before_len = len(out)
        for seed in list(out):
            add(_LOCAL_MULTI_TAIL.sub("", seed))
            add(_LOCAL_COMPLETE_PACK_TAIL.sub("", seed))
            add(_LOCAL_DIGITAL_DELUXE_TAIL.sub("", seed))

            # ``SpellForce 3 Reforced Edition`` -> ``SpellForce 3 Reforced``.  This
            # is local-only because "Edition" can be meaningful at providers.
            bare = _LOCAL_BARE_EDITION_TAIL.sub("", seed)
            if bare != seed and len(_match_normalized_title(bare).split()) >= 2:
                add(bare)

            # One-word marketing labels (Gaia/Fancy/Mega/Platinum/Komplete...) are
            # safe only as exact local reuse.  Never flatten protected remaster/VR
            # markers that may represent a different product.
            m = _LOCAL_NAMED_EDITION_TAIL.match(seed)
            if m:
                label = _match_normalized_title(m.group("label"))
                base = m.group("base").strip()
                if label not in _LOCAL_EDITION_PROTECTED and len(_match_normalized_title(base).split()) >= 2:
                    add(base)

            # Exact repeated-title scrape corruption: ``Slay the Spire 2 Slay the
            # Spire 2``.  Require both halves to be character-for-character equal
            # after comparison normalization.
            words = seed.split()
            if len(words) >= 4 and len(words) % 2 == 0:
                half = len(words) // 2
                left, right = " ".join(words[:half]), " ".join(words[half:])
                if _match_normalized_title(left) == _match_normalized_title(right):
                    add(left)

            plus = _LOCAL_SAFE_PLUS_ADDON.match(seed)
            if plus and _LOCAL_SAFE_ADDON_MARKER.search(plus.group("addon")):
                base = plus.group("base").strip(" -–—_|[],;/")
                if base:
                    add(base)

            # Pure release/technical decorations.  These are local-only variants: they
            # can inherit an identity only after exact convergence on one trusted core
            # Steam/IGDB signature, so official subtitles/remasters are never guessed.
            for pattern in (
                _LOCAL_DOWNLOAD_SIZE_TAIL, _LOCAL_TECH_PAREN_TAIL, _LOCAL_SMP_TECH_PAREN_TAIL,
                _LOCAL_REPACK_TAIL, _LOCAL_MONKEY_REPACK_TAIL, _LOCAL_LATEST_TAIL,
                _LOCAL_EMULATOR_TAIL,
            ):
                cleaned = pattern.sub("", seed).strip(" -–—_|[],;/")
                if cleaned and cleaned != seed:
                    add(cleaned)

            # Broken scraper/studio prefix observed in the residual export.
            if _LOCAL_CHILLAS_PREFIX.match(seed):
                add(_LOCAL_CHILLAS_PREFIX.sub("", seed))

            # A few stable store/translation aliases seen repeatedly in the export.
            if re.fullmatch(r"Deliver\s+Us\s+The\s+Moon\s+Fortuna", seed, re.I):
                add("Deliver Us The Moon")
            if re.fullmatch(r"shapez\.io", seed, re.I):
                add("shapez")
            if re.fullmatch(r"Fl[åa]klypa\s*/?\s*Pinchcliffe\s+Grand\s+Prix", seed, re.I):
                add("Pinchcliffe Grand Prix")
        if len(out) == before_len:
            break
    return out


@memoize()
def lookup_normalized_title(title: str) -> str:
    s = lookup_title(title).casefold()
    s = re.sub(r"[^\w]+", " ", s, flags=re.UNICODE)
    return _SPACE.sub(" ", s).strip()


@memoize()
def _match_normalized_title(title: str) -> str:
    """More tolerant normalization used only to compare provider search results.

    Binding keys intentionally keep the historical Unicode normalization so saved
    manual mappings stay stable. Provider result comparison can safely fold accents,
    trademark symbols and punctuation because it never becomes a persistent key.
    """
    s = lookup_title(title)
    # Stylized store names use × while scene/source titles frequently use ASCII x.
    # This is comparison-only and never changes the durable display/binding key.
    s = s.replace("×", "x").replace("✕", "x").casefold()
    s = s.replace("™", " ").replace("®", " ").replace("©", " ")
    # Provider feeds disagree on apostrophes and thousands separators.  These are
    # comparison-only folds: persisted binding keys/display titles stay untouched.
    # ``Don't``/``Dont`` and ``40,000``/``40000`` therefore compare identically
    # without making broader fuzzy matching more permissive.
    s = s.replace("’", "'").replace("‘", "'")
    s = re.sub(r"(?<=\d),(?=\d)", "", s)
    s = s.replace("'", "")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^\w]+", " ", s, flags=re.UNICODE)
    s = _SPACE.sub(" ", s).strip()
    # IGDB aliases are inconsistent about apostrophes ("Veti’s" vs "Vetis").
    # Folding the possessive separator only in provider comparison broadens exact
    # matching without touching persisted binding keys.
    s = re.sub(r"\b([\w]+)\s+s\b", r"\1s", s)
    return s


_ROMAN_TO_DIGIT = {"ii":"2", "iii":"3", "iv":"4", "v":"5", "vi":"6", "vii":"7", "viii":"8", "ix":"9", "x":"10"}


@memoize()
def _numeric_equivalent_norm(value: str) -> str:
    tokens = str(value or "").split()
    return " ".join(_ROMAN_TO_DIGIT.get(tok, tok) for tok in tokens)


def _connector_equivalent_norm(value: str) -> str:
    """Comparison-only fold for provider punctuation/connectors (``and`` vs ``&``)."""
    tokens = [tok for tok in str(value or "").split() if tok not in {"and"}]
    return " ".join(tokens)


def _compact_equivalent_norm(value: str) -> str:
    """Comparison-only key ignoring separators/spacing, never used as a stable ID.

    Source feeds frequently glue store words/numbers (``FarCry``, ``MotoGP18``,
    ``Girls2``) while Steam/IGDB insert spaces or punctuation.  Exact compact
    equality is substantially safer than lowering the fuzzy threshold because the
    full alphanumeric sequence still has to match.
    """
    base = str(value or "").replace("_", "")
    return re.sub(r"\s+", "", base)


@memoize()
def _provider_compact_title_key(title: str) -> str:
    base = _provider_equivalent_title_key(title)
    compact = _compact_equivalent_norm(base)
    if len(compact) >= 6:
        return compact
    # Five-character letter+digit keys are useful for punctuated acronyms such as
    # ``F.E.A.R. 3`` <-> ``FEAR 3`` while remaining much safer than accepting all
    # short compact words.
    if len(compact) == 5 and any(ch.isalpha() for ch in compact) and any(ch.isdigit() for ch in compact):
        return compact
    return ""


@memoize()
def _provider_equivalent_title_key(title: str) -> str:
    """Strong local-reuse key without dropping editions/subtitles.

    It only folds punctuation, Roman numerals and the word ``and``.  This is much
    narrower than lookup variants, so e.g. ``Alan Wake II`` can reuse ``Alan Wake 2``
    while ``Alan Wake II: Night Springs`` cannot silently collapse to the base game.
    """
    base = _numeric_equivalent_norm(_match_normalized_title(title))
    return _connector_equivalent_norm(base)


def merge_match_method(existing: Any, *tokens: str) -> str:
    """Append provenance tokens to a ``+``-joined match method, never twice.

    Identity passes re-run on every reindex; a plain string append made methods grow
    by one token per pass (``...+igdb_steam_crosswalk`` x20 in the 26/10 export).
    First occurrence order is kept so ``startswith``/``in`` checks are unchanged.
    """
    out: list[str] = []
    for raw in (existing, *tokens):
        for part in str(raw or "").split("+"):
            part = part.strip()
            if part and part not in out:
                out.append(part)
    return "+".join(out)


_DISPLAY_CLOSERS = {"(": ")", "[": "]"}
_DISPLAY_STRUCTURED_CLASSES = {"composite", "mod", "auxiliary"}


def _display_tokens(title: str) -> list[str]:
    return re.sub(r"[^\w]+", " ", str(title or "").casefold(), flags=re.UNICODE).split()


def _balanced_display(text: str) -> str:
    """Trim dangling separators and close brackets left open by ``canonical_title``."""
    s = _SPACE.sub(" ", str(text or "")).strip()
    s = re.sub(r"(?:\s*[-–—:|,+/])+\s*$", "", s).strip()
    stack: list[str] = []
    kept: list[str] = []
    for ch in s:
        if ch in _DISPLAY_CLOSERS:
            stack.append(ch)
        elif ch in (")", "]"):
            if not stack or _DISPLAY_CLOSERS[stack[-1]] != ch:
                continue  # closer whose opener was stripped (``HERROR] Gas Station``)
            stack.pop()
        kept.append(ch)
    s = _SPACE.sub(" ", "".join(kept)).strip()
    return s + "".join(_DISPLAY_CLOSERS[c] for c in reversed(stack))


def _strip_display_noise(text: str) -> str:
    """Remove release tags but keep every word that names content (``A + B``)."""
    s = re.sub(r"(\])\s*18\+\s*$", r"\1", str(text or ""))  # ``[LinuxRuleZ!]18+`` adult marker
    s = _balanced_display(s)
    # ``– v09.26.2019``, ``, v1.0.6``, ``– v312.21382/v312.21390`` version clauses.
    s = re.sub(r"(?:\s+[-–—]|,)\s*v\d[\w./]*(?:\s*/\s*v?\d[\w./]*)*", " ", s, flags=re.I)
    # ``[GOG] [Unity3D] [LinuxRuleZ!]`` — never a leading bracket (``[PROTOTYPE] 2``).
    s = re.sub(r"(?<=\S)\s*\[[^\[\]]*\]", " ", s)
    # ``(v.1.0 build 28044)``, ``(Build 21253550)``, ``(v1.0.0 rev. 3066, MULTi6)``.
    s = re.sub(r"\s*\((?:v\s*\.?\s*\d|v\.|build\b|rev\.?\s*\d)(?:[^()]|\([^()]*\))*\)", " ", s, flags=re.I)
    s = re.sub(r",?\s*\bmulti\s*\d+\b", " ", s, flags=re.I)
    # Trailing packaging clauses: ``- Selective Repack``, ``– Build Feb 26 2024``.
    s = re.sub(r"\s+[-–—]\s+(?:selective\s+)?repack\b.*$", "", s, flags=re.I)
    s = re.sub(r"\s+[-–—]\s+build\b[^-–—]*$", "", s, flags=re.I)
    return _balanced_display(s) or _balanced_display(text)


@memoize()
def _display_title_cached(canonical: str, igdb_name: str, identity_class: str) -> str:
    base = _SPACE.sub(" ", canonical).strip()
    name = _SPACE.sub(" ", igdb_name).strip()
    if not base:
        return name
    structured = identity_class in _DISPLAY_STRUCTURED_CLASSES
    # Mods, bundles and bonus-only packages keep their own words: the lookup title
    # deliberately reduces them to a base game/component for provider matching.
    clean = "" if structured else _SPACE.sub(" ", lookup_title(base)).strip()
    stripped = _strip_display_noise(base)
    if name and not structured:
        key = _provider_equivalent_title_key(name)
        candidates = {
            _provider_equivalent_title_key(clean or base), _provider_equivalent_title_key(base),
            _provider_equivalent_title_key(stripped), _provider_equivalent_title_key(lookup_title(stripped)),
        }
        # Display-only: ``Kemono_Teatime`` (source slug style) names IGDB's
        # ``Kemono Teatime``. Binding keys keep the underscore untouched.
        if "_" in base and " " not in base.strip():
            spaced = base.replace("_", " ")
            candidates.add(_provider_equivalent_title_key(spaced))
            candidates.add(_provider_equivalent_title_key(lookup_title(spaced)))
        if key and key in candidates:
            return name
    if clean and clean != base:
        clean_tokens, base_tokens = _display_tokens(clean), _display_tokens(base)
        if clean_tokens and base_tokens[:len(clean_tokens)] == clean_tokens:
            return _balanced_display(clean)
    return stripped or base


def display_title_for(canonical: str | None, *, igdb_name: str | None = None, identity_class: str | None = None) -> str:
    """Human-facing game name, *additive* to ``canonical_title``.

    ``canonical_title`` is part of the binding key (``normalized_title``) and cannot
    change without orphaning manual corrections, so it keeps release noise such as
    ``Bleed (v.1.7.0) [FNA-XNA] [LinuxRuleZ!`` or ``Dead Space (2008``.  The display
    title is, in order: the IGDB name when it is provider-equivalent to the cleaned
    title (fixes case/punctuation/™), the cleaned lookup title when it is a strict
    prefix of the canonical words (drops versions/builds/tags), otherwise the canonical
    title with its brackets balanced.  Composite/mod/auxiliary groups never take the
    lookup title, which deliberately reduces them to one component or the base game.
    """
    return _display_title_cached(
        str(canonical or ""), str(igdb_name or ""), str(identity_class or "").strip().lower(),
    )


@memoize()
def _identity_numeric_signature(title: str) -> tuple[str, ...]:
    """Numbers that must survive near-exact local reuse.

    This is the main guard against dangerous fuzzy sequel matches such as
    ``Sword and Fairy 7`` -> ``Sword and Fairy 6`` or ``Season 1`` -> ``Season 2``.
    Roman numerals are folded through the same comparison key used elsewhere.
    """
    # Include Roman ``I`` here even though the general provider-equivalence fold
    # intentionally does not (``I`` is also a common English pronoun).  For a fuzzy
    # guard, treating it as a number is safer: it prevents composite titles such as
    # ``Warcraft I and II`` from collapsing to ``Warcraft II``.
    roman = {"i": "1", **_ROMAN_TO_DIGIT}
    out: list[str] = []
    for token in _match_normalized_title(title).split():
        if token.isdigit():
            out.append(str(int(token)))
        elif token in roman:
            out.append(roman[token])
    return tuple(out)


@memoize()
def _fuzzy_protected_markers(title: str) -> tuple[str, ...]:
    return tuple(sorted({m.group(0).casefold() for m in _LOOKUP_FUZZY_PROTECTED_MARKERS.finditer(str(title or ""))}))




# v0.1.205: preserve late-defined exact residual aliases from the original
# v0.1.203 identity monolith that were omitted during the 0.1.204 split.
# v0.1.106 / v29: exact residual candidates from the v28 export.
# Candidate generation only; normal unique/convergent provider evidence is still required.
_LOOKUP_DIAGNOSTIC_PARENT_RULES += (
    (re.compile(r"^Arcade\s+Tycoon\s*:\s*Simulation$", re.I), "Arcade Tycoon"),
    (re.compile(r"^Blood\s+Bond\s*:\s*Into\s+the\s+Shroud\s*[-–—]\s*Enhanced\s+Edition$", re.I), "Blood Bond: Into the Shroud"),
    (re.compile(r"^Clara[’']s\s+Love\s+Hotel\s*:\s*Special\s+Edition(?:\s*\([^)]*\))?$", re.I), "Clara's Love Hotel"),
    (re.compile(r"^Darker\s+Skies\s*:\s*Remastered$", re.I), "Darker Skies"),
    (re.compile(r"^Lurking\s+Danger\s+Crackfix$", re.I), "Lurking Danger"),
    (re.compile(r"^Rend\s*[-–—]\s*Early\s+Access$", re.I), "Rend"),
    (re.compile(r"^Soldier\s+of\s+Fortune\s+Gold$", re.I), "Soldier of Fortune"),
    (re.compile(r"^PETER\s+JACKSON[’']S\s+KING\s+KONG\s+GAMER[’']S\s+EDITION$", re.I), "Peter Jackson's King Kong: The Official Game of the Movie"),
    (re.compile(r"^Total\s+Overdose\s*:\s*A\s+Gunslinger[’']s\s+Tale\s+in\s+Mexico$", re.I), "Total Overdose"),
    (re.compile(r"^Need\s+For\s+Speed\s*:\s*Nitro$", re.I), "Need for Speed: Nitro"),
    (re.compile(r"^FIFA\s*:\s*Road\s+to\s+the\s+World\s+Cup\s+98$", re.I), "FIFA: Road to World Cup 98"),
    (re.compile(r"^Koikatsu\s+Sunshine\s+EX\s*[–—-]\s*Compressed\s+BetterRepack\s+Release\s+R\d+(?:\.\d+)?$", re.I), "Koikatsu Sunshine"),
    (re.compile(r"^RoomGirl\s+Paradise\s*[–—-]\s*Compressed\s+BetterRepack\s+Release\s+R\d+(?:\.\d+)?$", re.I), "RoomGirl Paradise"),
    (re.compile(r"^The\s+Chaos\s+Engine\s+Remastered$", re.I), "The Chaos Engine"),
    (re.compile(r"^Game\s+and\s+Watch\s+Popeye$", re.I), "Popeye"),
    (re.compile(r"^Cruis['’]n\s+Blast$", re.I), "Cruis'n Blast"),
    (re.compile(r"^God\s+of\s+War\s+III\s+Remastered$", re.I), "God of War III Remastered"),
    (re.compile(r"^Kirby\s+and\s+the\s+Forgotten\s+Land$", re.I), "Kirby and the Forgotten Land"),
    (re.compile(r"^Pok[eé]mon\s+Legends\s*:\s*Arceus$", re.I), "Pokémon Legends: Arceus"),
    (re.compile(r"^Paper\s+Mario\s*:\s*The\s+Thousand[- ]Year\s+Door$", re.I), "Paper Mario: The Thousand-Year Door"),
    (re.compile(r"^The\s+Legend\s+of\s+Zelda\s*:\s*Link[’']s\s+Awakening$", re.I), "The Legend of Zelda: Link's Awakening"),
    # v0.1.161: exact residual aliases derived from the v0.1.160 identity export.
    # These are provider/local-exact candidates only: the regex itself never assigns
    # an ID.  Each alias must still converge on one trusted Steam/IGDB identity.
    (re.compile(r"^Bloodborne\s*:\s*GOTY\s*\(\s*Recompiled\s*\)$", re.I), "Bloodborne"),
    (re.compile(r"^God\s+of\s+War\s+III\s+Remastered\s*\(\s*Recompiled\s*\)$", re.I), "God of War III Remastered"),
    (re.compile(r"^Kingdoms\s+of\s+Amalur\s*:\s*Re[-–— ]Reckoning\s+Remastered$", re.I), "Kingdoms of Amalur: Re-Reckoning"),
    (re.compile(r"^Yonder\s+The\s+Cloud\s+Catcher\s+Chronicles\s+Knots\s+That\s+Bind$", re.I), "Yonder: The Cloud Catcher Chronicles"),
    (re.compile(r"^UNDER\s+NIGHT\s+IN[- ]BIRTH\s+ExeLate\[st\]?$", re.I), "UNDER NIGHT IN-BIRTH Exe:Late[cl-r]"),
    (re.compile(r"^Fallout\s+Classic$", re.I), "Fallout"),
    (re.compile(r"^Ghostboy\s*:\s*Collector[’']s\s+Edition$", re.I), "Ghostboy"),
    (re.compile(r"^KARM\s*:\s*Headbang\s+Edition$", re.I), "KARM"),
    (re.compile(r"^Quake\s+Full\s*\(\s*All\s+official\s+and\s+unofficial\s+mods\s*\)$", re.I), "Quake"),
)

