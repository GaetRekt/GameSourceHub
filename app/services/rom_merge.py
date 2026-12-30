"""Which console catalogue entries are the same game (0.1.363).

Some games appeared several times on one console because their DAT names differ only by
tags that describe one copy of the game, not another game: TOSEC year and publisher
(« Solaris (1986) (Atari) » / « Solaris »), dump date (« BattleSport (1995-09-22) »),
TV standard (« Alone in the Dark (NTSC Version) »), compilation or budget release,
re-release, crack or alternate dump marks.

Three kinds of evidence join two titles of the same console:

1. ``spelling``: same title, different typography (0.1.324, ``merge_key``);
2. ``copy_tags``: same title once copy tags are removed;
3. ``igdb``: both titles matched to the same IGDB game, and identical once their trailing
   tags are removed.

Never joined: titles matched to different IGDB games, and tags naming another build
(translation, hack, beta, prototype, demo, bootleg, edition, volume…). Those stay distinct
entries, as decided in 0.1.255/0.1.261 and confirmed by the owner on 27 November 2026.

0.1.386: more copy tags (store and dump marks, GoodTools region codes, GoodMSX numbers,
handheld dump groups); the parts of one game (« Side A » / « Side B », « Disk 3 of 3 »,
« Opening », « Data », « - Full Game Files » / « - Info and Codes ») join one game instead
of being split; and two names of one console matched to the same IGDB game join
(``igdb_identity``).
"""
from __future__ import annotations

import re

# 0.1.461: Sony product codes, four letters then five digits (« SLUS-01234 », « BLES01234 »).
# The letters name the machine, the disc or download form and the sales region. Written
# from the public numbering scheme; only codes whose region letter is unambiguous are here.
# A PS4/PS5 « CUSA »/« PPSA » number carries no region (the region is the first letter of the
# content ID, see ``CONTENT_ID_REGIONS``) and is therefore absent. Region values use the
# system-asset vocabulary (``north-america``, ``europe``, ``japan``) plus ``korea``/``asia``.
_NA, _EU, _JP, _KR, _AS = 'north-america', 'europe', 'japan', 'korea', 'asia'
SONY_SERIAL_REGIONS = {
    # PlayStation and PlayStation 2 discs: SC = Sony first party, SL = licensed, SI = internal.
    'SCUS': _NA, 'SLUS': _NA, 'SIUS': _NA, 'SCES': _EU, 'SLES': _EU, 'SIES': _EU,
    'SCPS': _JP, 'SLPS': _JP, 'SLPM': _JP, 'SCPM': _JP, 'SIPS': _JP, 'SIPM': _JP,
    'SCAJ': _AS, 'SLAJ': _AS, 'SCKA': _KR, 'SLKA': _KR,
    # Demo, promotional and Sony Music discs.
    'SCED': _EU, 'SLED': _EU, 'SCUD': _NA, 'SLUD': _NA, 'PAPX': _JP, 'PCPX': _JP, 'SRPM': _JP,
    # PlayStation 3 Blu-ray discs: BC = first party, BL = licensed.
    'BCUS': _NA, 'BLUS': _NA, 'BCES': _EU, 'BLES': _EU, 'BCJS': _JP, 'BLJS': _JP, 'BLJM': _JP,
    'BCJM': _JP, 'BCKS': _KR, 'BLKS': _KR, 'BCAS': _AS, 'BLAS': _AS,
    # PlayStation Network downloads (PS3 A/B, PSP G/H).
    'NPUA': _NA, 'NPUB': _NA, 'NPEA': _EU, 'NPEB': _EU, 'NPJA': _JP, 'NPJB': _JP,
    'NPHA': _AS, 'NPHB': _AS, 'NPKA': _KR, 'NPKB': _KR,
    'NPUG': _NA, 'NPUH': _NA, 'NPEG': _EU, 'NPEH': _EU, 'NPJG': _JP, 'NPJH': _JP,
    'NPHG': _AS, 'NPHH': _AS,
    # PSP UMD discs: UC = first party, UL = licensed.
    'UCUS': _NA, 'ULUS': _NA, 'UCES': _EU, 'ULES': _EU, 'UCJS': _JP, 'ULJS': _JP, 'ULJM': _JP,
    'UCJM': _JP, 'UCKS': _KR, 'ULKS': _KR, 'UCAS': _AS, 'ULAS': _AS,
    # PS Vita cards and downloads.
    'PCSA': _NA, 'PCSE': _NA, 'PCSB': _EU, 'PCSF': _EU, 'PCSC': _JP, 'PCSG': _JP,
    'PCSD': _AS, 'PCSH': _AS,
}
# Content ID (« UP0001-CUSA00001_00-ABCDEFGHIJKLMNOP »): its first letter is the store region.
CONTENT_ID_REGIONS = {'U': _NA, 'E': _EU, 'J': _JP, 'H': _AS, 'K': _KR}
# The product code as written in DAT names and tags, for title cleaning and copy tags.
SONY_SERIAL = r'(?:' + '|'.join(sorted(SONY_SERIAL_REGIONS)) + r')-?\d{5}'

# One copy of a game, never another game.
_COPY_TAG = re.compile(
    r'(?i)^(?:'
    r'(?:19|20)(?:\d{2}|\dx|xx|\?\?)(?:-\d{2,4})?'          # TOSEC year, « 198x », « 1983-84 »
    r'|\d{4}-\d{2}-(?:\d{2}|xx)'                       # dump date
    r'|(?:NTSC|PAL)(?:[- ](?:U|J|E))?(?: Version)?'
    r'|(?:Wii U |Wii |3DS )?Virtual Console|Switch Online|Evercade|Retro-Bit|Limited Run Games'
    r'|Not for Resale|Budget(?: - .+)?|Compilation - .+|Coverdisk - .+|Covertape - .+'
    r'|Namco Museum.*|.*\bCollection(?:, The)?|.*\bCompilation'
    r'|Alt(?:\s*-?\s*[0-9A-Za-z]+)?|Earlier|Later|Final'
    r'|re-?release|cr(?: .+)?|a\d*|b\d*|o\d*|f\d*|!|different \d+|v\d[0-9A-Za-z.]*'
    r'|\d+(?:-\d+)?\s*K'                                # memory model, « [48-128K] »
    r'|(?:SGB|NDSi) Enhanced|GB Compatible|Rumble Version|RE-?\d+|NP|Sega Channel|Sega Reactor'
    r'|(?:Mega Drive|Genesis) Mini(?: 2)?|Latin America|Hong Kong|Taiwan|Korea|Asia|China|Russia|Brazil|Australia|Canada'
    r'|(?:SCUS|SLUS|SCES|SLES|SLPS|SLPM|SIPS|SCPS)-?\d{5}'   # disc serial (0.1.461: wider table kept out of merging until simulated)
    r'|Arcade Audio|Single Sided|Double Sided|DSi?'
    r'|Floppy|Harddisk|Hard Disk|HDD|CD|CD image|CD version'
    r')$')
# 0.1.386: distribution, store and dump marks seen on thousands of titles. Unlike a year or
# a publisher, they never tell two games apart, so the IGDB lookup may drop them too.
_STORE_MARK = re.compile(
    r'(?i)^(?:Jtag/RGH|Indie|XBLA|XBLIG|Arcade|note \d+|WiiWare|Minis|Digital|Cartridge|Disk Writer|eShop|PSN'
    r'|(?:PSP|PlayStation|PS one) the Best|.*\bSuper Price|Major Wave|Shokai Genteiban|Genteiban|Hibaihin|Fukkokuban'
    r'|iQue|Club Nintendo|ModRetro Chromatic|Retron 77 Version|PAL (?:50|60) ?Hz|NTSC-?J|DSi Enhanced|3DS Only'
    r'|MS-DOS|DOS'
    r'|Eurasia|Scandinavia|Sweden|Denmark|Norway|Finland|Portugal|Poland|Belgium|Greece|India|Fr-CA|World'
    r'|M\d+|Req \d+k|No Boot.*|nib|bootfile|k-file|doc|CMD|one disk|original|GoodMSX|m(?: .+)?|RC-\d+|protected'
    r'|Othello Multivision|Sega Card|Sega My Card|My Card|Gold Cartridge|Classics|Player\'s Choice|Platinum|Greatest Hits|Nintendo Selects'
    # Homebrew competitions and builds, NES mappers, Saturn disc ring codes, budget lines.
    r'|(?:[A-Za-z0-9]+ )*(?:Jam|Game Jam|Compo|Competition) \d{4}|NESDev \d{4}|Byte-Off \d{4}|build \w+'
    r'|(?:UN|UO|C|N|A|G|T)?ROM(?: \d+)?|MMC\d|\d{1,2}[SAMR]\d?|R\d?|PSone Books|PS one Books|sedoric|Kixx|Hit Squad'
    r')$')
# 0.1.455: dump-set and file-format labels a listing appends in square brackets (ROMSFUN
# « Type » column: « Final Fantasy IX [CHD Format] », « [Redump] », « [No-Intro (XBLA)] »,
# « [PSV PSN] », an empty « [] »). They name one copy of the game, never another game:
# 4,115 console entries were split only by this label. Translations, hacks, undubs, BIOS,
# repacks and other machines (« [Commodore 64] », « [Amiga CD32] ») are not in the list.
_FORMAT_MARK = re.compile(
    r'(?i)^(?:'
    r'|No-Intro(?: \((?:Decrypted|XBLA|[A-Z0-9]+ Format)\))?|Redump(?: \(CD Format\))?|Redum'
    r'|CHDs? ?(?:F(?:or|o|r)mat|\(Merged\))?|(?:RVZ|FDD|SCP|HFE|CIA|DIM|XISO|ISO|WAD|WUX|Citra|\.DSK|\.ROM) Format|DSK|ISO'
    r'|WUX FILE|BIN File|GB File|ISO (?:Decrypted|Decrypter|DEC)|Decrypted|DSi Decrypted|NoNpDrm'
    r'|PSN \(PKG FILE\)|PSV PSN|PSP-PSN|WiiWare WAD|VPK - (?:Vitamin [0-9.x]+|[0-9.]+ Omega)|Game Folder|zip|MAI Dump'
    r')$')
# GoodTools region codes, upper case only: « (U) », « (G) », « (JUE) ».
_REGION_CODE = re.compile(r'^(?:[UEJGFSIKCAHBW]|UE|EU|JU|JE|JUE|UK)$')
# Dump numbers in brackets: GoodMSX « [814] », Tandy catalogue « [26-3074] ».
_BRACKET_NUMBER = re.compile(r'^\d{1,6}(?:-\d{1,6})?$')
# Release groups of handheld dumps (NDS, GBA, PSP, 3DS): who dumped a copy, never a game.
_DUMP_GROUPS = frozenset(x.casefold() for x in (
    'XenoPhobia', 'BAHAMUT', 'Independent', 'Cezar', 'Supremacy', 'EXiMiUS', 'Eximius', 'Sir VG', 'sUppLeX',
    'Supplex', 'Venom', 'WRG', 'FireX', 'SQUiRE', 'Caravan', 'Legacy', 'Micronauts', 'Suxxors', 'Puppa',
    'Menace', '6rz', 'Psyfer', 'OneUp', '1 Up', 'Endless Piracy', '2CH', 'Rocket', 'Mode7', 'Mode 7',
    'Rising Sun', 'Imagineer', 'IE Institute', 'CoolPoint', 'Coolpoint', 'NEREiD', 'Surplus', 'Rapid Fire',
    'TrashMan', 'SCZ', 'frieNDS', 'MaxG', 'iDS', 'Polla', 'GUARDiAN', 'Diplodocus', 'Dark Eternal Team',
    'TRSI', 'SweeTnDs', 'PYRiDiA', 'Paracox', 'Patience', 'EvlChiken', 'AC8', 'High Road', 'QueLLBRUNN', 'KS'))
# 0.1.386: a class of release, not another build. Two aftermarket copies of one homebrew
# join each other (« Airaki! (Digital) (Aftermarket) »), never the commercial game.
_CLASS_TAG = re.compile(r'(?i)^(?:aftermarket|homebrew)$')
# The console a Virtual Console or compilation title comes from: « Galaga (Arcade) » and
# « Galaga (NES) » on the Wii are two games. Kept like a class.
_ORIGIN_TAG = re.compile(r'^(?:NES|SNES|SMD|SMS|NG|N64|TG16|PCE|MSX|MSX2|C64|C128|GEN|GBA|GB|GBC|FM77AV|Arcade|NeoGeo)$')


def _class(text, bracket):
    return bool(_CLASS_TAG.match(text) or (bracket == '(' and _ORIGIN_TAG.match(text)))
# One part of a game sold on several disks, sides or files: the parts join one game and
# each file says which set it belongs to (``rom_parts``).
_PART_TAG = re.compile(
    r'(?i)^(?:side\s*[a-z0-9]'
    r'|dis[ck]\s*(?:\d{1,2}|[a-h])(?:\s*(?:of|/)\s*\d{1,2})?(?:\s*side\s*[a-z0-9])?'
    r'|tape\s*\d{1,2}(?:\s*(?:of|/)\s*\d{1,2})?(?:\s*side\s*[a-z0-9])?'
    r'|part\s*\d{1,2}\s*(?:of|/)\s*\d{1,2}|file\s*\d{1,2}(?:\s*(?:of|/)\s*\d{1,2})?|\d{1,2}\s*of\s*\d{1,2}'
    r'|(?:data|opening|boot|system|scenario)(?:\s*dis[ck])?(?:\s*\d{1,2})?)$')
# « Battletech 1 - Full Game Files » / « Battletech 1 - Info and Codes » (Infocom packages).
_PART_SUFFIX = re.compile(r'(?i)\s+-\s+(?:full game files|game files|info and codes|codes|feelies)$')
# Another build, another part or another edition: these always stay apart.
_KEEP_APART = re.compile(
    r'(?i)(?:\bhack|\btrans|\bt[+-]|add by|\bmsu\b|\bpatch|\bmod\b|\bbeta|\bproto|\bdemo|\bsample|\bkiosk|preview'
    r'|\bunl\b|pirate|bootleg|\bcd\s*\d'
    r'|\bpart\s*\d|\bvol(?:ume)?\.?\s*\d|bonus|program|soundtrack|edition|\bcut\b|remaster|remix|deluxe|director'
    r'|\bplus\b|\bturbo\b|trainer|\bh\d*\b|\bt\d*\b|\bp\d*\b'
    r'|\bby\b|\bfile\s*\d|\b\d+\s*of\s*\d+'
    r'|\bdlc\b|taikenban|save data|broadcast|\bvideo\b|\bmenu\b|addon|add-on|append|\bcard\s*\d)')
# 0.1.455: a whole tag naming the compilation, budget line or cover disk a copy came from
# (« (Compilation - Award Winners - Platinum Edition) », « (Budget - Black Edition) »,
# « (Namco Museum Archives Vol 2) »). The game title before it is unchanged, so the tag is
# a copy tag even when its name contains « Edition » or « Vol ».
_CONTAINER_TAG = re.compile(r'(?i)^(?:Budget - .+|Compilation - .+|Coverdisk - .+|Covertape - .+|Namco Museum.*)$')
# 0.1.455: the only words that make the TOSEC publisher group (right after the year) name
# another build. The other keep-apart patterns (« t », « p », « plus », « video », « by »)
# were matching publisher names: « (B.I.T.S) », « (Mastertronic Plus) », « (Fox Video Games) ».
_BUILD_WORD = re.compile(r'(?i)\b(?:hack\w*|trans(?:lat\w*)?|beta|proto\w*|demo|sample|kiosk|preview|bootleg|pirate|patch\w*|trainer|cracked|fix(?:ed)?)\b')
# 0.1.455: corporate words that make « Ocean » and « Ocean Software » two spellings of one
# publisher (TOSEC writes both).
_PUBLISHER_SUFFIX = re.compile(r'(?:software|soft|games|game|inc|ltd|corp|corporation|computing|computers|systems|productions|publications|entertainment|international|uk|usa)+$')
_ROMSET_PLATFORMS = frozenset({'arcade', 'mame', 'fbneo', 'neogeo', 'cps1', 'cps2', 'cps3', 'naomi', 'atomiswave', 'model2', 'model3'})
_TAIL = re.compile(r'\s*(\([^()]*\)|\[[^\[\]]*\])\s*$')


def tail_groups(title):
    """Title without its trailing ``(…)``/``[…]`` groups, and those groups as (text, bracket)."""
    work = ' '.join(str(title or '').split())
    groups = []
    while (m := _TAIL.search(work)) and m.start() > 0:
        groups.insert(0, (m[1][1:-1].strip(), m[1][0]))
        work = work[:m.start()].rstrip()
    return work, groups


def tail_tags(title):
    work, groups = tail_groups(title)
    return work, [text for text, _ in groups]


_YEAR = re.compile(r'(?i)(?:19|20)(?:\d{2}|\dx|xx|\?\?)(?:-\d{2,4})?')
_REISSUE = re.compile(r'(?i)^(?:re-?release|cr(?: .+)?)$')


_AKA = re.compile(r'(?i)^a\.?k\.?a\.?\s+(.+)$')


def declared_aliases(title):
    """Titles a DAT declares as the same game: « Alta Tension [aka 007 - The Living Daylights] »."""
    return [m[1].strip() for t in tail_tags(title)[1] if (m := _AKA.match(t))]


def is_copy_tag(text, bracket='('):
    """A tag that names one copy of a game (0.1.363, extended 0.1.386)."""
    return bool(_COPY_TAG.match(text) or is_store_mark(text, bracket) or _AKA.match(text))


def is_store_mark(text, bracket='('):
    return bool(_STORE_MARK.match(text) or _REGION_CODE.match(text) or text.casefold() in _DUMP_GROUPS
                or (bracket == '[' and (_BRACKET_NUMBER.match(text) or _FORMAT_MARK.match(text))))


def lookup_base(title):
    """Title for an IGDB lookup without store, dump and part marks (0.1.386).

    Years, publishers and every other tag stay: « Doom (1993) » is never looked up as
    « Doom ». None when nothing was removed or when the title names another build."""
    work, groups = tail_groups(title)
    if builds_apart(title):
        return None
    plain = without_part_suffix(work)
    kept = [('(' if b == '(' else '[') + t + (')' if b == '(' else ']') for t, b in groups
            if not (is_part_tag(t) or is_store_mark(t, b))]
    if plain == work and len(kept) == len(groups):
        return None
    return ' '.join([plain, *kept])


def is_part_tag(text):
    return bool(_PART_TAG.match(text))


def without_part_suffix(work):
    return _PART_SUFFIX.sub('', work)


def copy_base(title):
    """Title with copy and part tags removed, or None when a tag names another build."""
    work, groups = tail_groups(title)
    work = without_part_suffix(work)
    kept = []
    after_year = False
    for text, bracket in groups:
        # 0.1.386: sides, disks and labelled parts of one set are one game.
        if is_part_tag(text):
            after_year = False
            continue
        if _class(text, bracket):
            after_year = False
            kept.append('(' + text.casefold() + ')')
            continue
        if _CONTAINER_TAG.match(text):
            after_year = False
            continue
        if after_year and bracket == '(' and not _BUILD_WORD.search(text):
            after_year = False  # TOSEC publisher
            continue
        if _KEEP_APART.search(text):
            return None
        # TOSEC: « (1988) (ERE) », the ( ) group right after the year is the publisher.
        if is_copy_tag(text, bracket) or (after_year and bracket == '('):
            after_year = bool(_YEAR.fullmatch(text))
            continue
        after_year = False
        kept.append('(' + text + ')')
    return ' '.join([work, *kept])


def original_publisher(title):
    """TOSEC publisher of a first release, None for a re-release, a crack or no publisher."""
    _, groups = tail_groups(title)
    if any(_REISSUE.match(text) for text, _ in groups):
        return None
    for (year, _), (text, bracket) in zip(groups, groups[1:]):
        if _YEAR.fullmatch(year) and bracket == '(' and text not in {'-', '?'} and not is_copy_tag(text, bracket) and not is_part_tag(text):
            return re.sub(r'[^0-9a-z]+', '', text.casefold()) or None
    return None


def loose_base(title):
    """Title without any trailing tag, or None when a tag names another build."""
    work, tags = tail_tags(title)
    if builds_apart(title):
        return None
    return without_part_suffix(work)


def names_other_build(text, bracket='('):
    """One tag naming another build (hack, translation, beta…) or a class (aftermarket)."""
    return bool(_KEEP_APART.search(text) or _class(text, bracket))


def builds_apart(title):
    """True when the title names another build (hack, beta, prototype, translation…).

    0.1.455: a compilation or budget tag and the TOSEC publisher group are read like in
    ``copy_base``."""
    after_year = False
    for t, b in tail_groups(title)[1]:
        if is_part_tag(t):
            continue
        if _CONTAINER_TAG.match(t):
            after_year = False
            continue
        if after_year and b == '(' and not _BUILD_WORD.search(t):
            after_year = False
            continue
        if _KEEP_APART.search(t) or _class(t, b):
            return True
        after_year = bool(_YEAR.fullmatch(t))
    return False


# One company under two TOSEC names (normalised as original_publisher writes them).
_PUBLISHER_ALIASES = {
    '20thcenturyfox': 'fox', 'foxvideogames': 'fox', 'fox': 'fox',
    'ultimateplaythegame': 'ultimate', 'ultimate': 'ultimate',
}


def _same_publisher(names):
    """One publisher written several ways (« Ocean » / « Ocean Software », « Fox Video Games » /
    « 20th Century Fox »): equal once corporate words are removed or through the alias table.
    0.1.455: a bare prefix is no longer enough (« Data » is not « Datasoft East »)."""
    core = {_PUBLISHER_ALIASES.get(n, _PUBLISHER_SUFFIX.sub('', n) or n) for n in names}
    core = sorted({_PUBLISHER_ALIASES.get(c, c) for c in core}, key=len)
    if len(core) == 1:
        return len(core[0]) >= 3
    # A long name followed by a label or a format note (« Leo Christopherson-80-NW Publishing »,
    # « Peter Trefonas-CLOAD »); a short one (« Data » / « Datasoft East ») is not enough.
    return len(core[0]) >= 8 and all(c.startswith(core[0]) for c in core)


_BARE_YEAR = re.compile(r'(?:19|20)\d{2}')


def bare_years(title):
    """Years written alone, without the TOSEC publisher group after them (« DOOM (1993) »)."""
    groups = tail_groups(title)[1]
    out = set()
    for i, (text, bracket) in enumerate(groups):
        nxt = groups[i + 1] if i + 1 < len(groups) else None
        if bracket == '(' and _BARE_YEAR.fullmatch(text) and not (nxt and nxt[1] == '(' and not is_copy_tag(nxt[0], '(') and not is_part_tag(nxt[0])):
            out.add(int(text))
    return out


def without_parts(title):
    """Title without its part tags and part suffix: the name of the whole set."""
    work, groups = tail_groups(title)
    kept = [('(' if b == '(' else '[') + t + (')' if b == '(' else ']') for t, b in groups if not is_part_tag(t)]
    return ' '.join([without_part_suffix(work), *kept])


def without_format_marks(title):
    """Title without the dump-set/file-format labels of one copy (0.1.455)."""
    work, groups = tail_groups(title)
    kept = [('(' if b == '(' else '[') + t + (')' if b == '(' else ']') for t, b in groups
            if not (b == '[' and _FORMAT_MARK.match(t))]
    if len(kept) == len(groups):
        return title
    return ' '.join([work, *kept])


def _preference(title):
    # Fewest tags first, then the DAT spelling rule of 0.1.324.
    return (len(tail_tags(title)[1]), ':' in title, title.casefold().startswith('the '),
            sum(c.isupper() for c in title), title)


def plan(rows, igdb_of, merge_key, norm):
    """Map (platform, norm(title)) to the representative title of its merged game.

    ``igdb_of(platform, title)`` returns the matched IGDB id or None. Returns the plan and
    a count of joins per kind of evidence.
    """
    titles = {}
    for platform, title in rows:
        if title:
            titles.setdefault((platform, norm(title)), (platform, title))
    parent = {k: k for k in titles}
    igdb = {k: ({igdb_of(*titles[k])} - {None}) for k in titles}
    joins = {'spelling': 0, 'copy_tags': 0, 'igdb': 0, 'igdb_identity': 0, 'declared_alias': 0,
             'refused_igdb_conflict': 0, 'refused_publisher_conflict': 0, 'refused_year_conflict': 0}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    def join(a, b, kind):
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        if len(igdb[ra] | igdb[rb]) > 1:
            joins['refused_igdb_conflict'] += 1
            return
        parent[rb] = ra
        igdb[ra] |= igdb[rb]
        joins[kind] += 1

    def by(keyfn, kind, only_matched=False):
        buckets = {}
        for k, (platform, title) in titles.items():
            ident = igdb_of(platform, title)
            if only_matched and ident is None:
                continue
            base = keyfn(platform, title)
            key = merge_key(base) if base else ''
            if key:
                buckets.setdefault((platform, key, ident if only_matched else None), []).append(k)
        for members in buckets.values():
            publishers = {original_publisher(titles[k][1]) for k in members} - {None}
            if kind == 'copy_tags' and len(publishers) > 1 and not _same_publisher(publishers):
                # Same name, two first publishers: two games (« Reversi (1982) (Sinclair
                # Research) » / « Reversi (1983) (Artic Computing) »).
                joins['refused_publisher_conflict'] += 1
                continue
            if kind == 'copy_tags':
                # 0.1.455: « DOOM (1993) » / « DOOM (1997) »: two years written alone more
                # than two years apart name two games, like two publishers.
                years = set().union(*(bare_years(titles[k][1]) for k in members))
                if years and max(years) - min(years) > 2:
                    joins['refused_year_conflict'] += 1
                    continue
            for other in members[1:]:
                join(members[0], other, kind)

    by(lambda p, t: t, 'spelling')
    by(lambda p, t: copy_base(t), 'copy_tags')
    # Arcade titles name distinct romsets (« set 1 », « bootleg »…): no loose IGDB join.
    by(lambda p, t: None if p in _ROMSET_PLATFORMS else loose_base(t), 'igdb', only_matched=True)
    # 0.1.386: one console, one IGDB game, two names (« BattleTech » / « MechWarrior 3050 »).
    # Only exact IGDB matches reach here; another build (hack, beta…) keeps its own entry.
    by(lambda p, t: None if p in _ROMSET_PLATFORMS or builds_apart(t) else 'igdbidentity', 'igdb_identity', only_matched=True)

    # 0.1.390: a DAT « [aka X] » tag names the same game as X on the same console.
    by_base = {}
    for k, (platform, title) in titles.items():
        base = copy_base(title)
        if base:
            by_base.setdefault((platform, merge_key(base)), []).append(k)
    for k, (platform, title) in titles.items():
        for alias in declared_aliases(title):
            base = copy_base(alias)
            for other in by_base.get((platform, merge_key(base) if base else ''), []):
                if other != k:
                    join(other, k, 'declared_alias')

    groups = {}
    for k in titles:
        groups.setdefault(find(k), []).append(k)
    out = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        # A title IGDB recognises first: its metadata and cover follow the merged game.
        best = min(members, key=lambda k: (igdb_of(*titles[k]) is None, without_parts(titles[k][1]) != titles[k][1],
                                           _preference(titles[k][1])))
        # 0.1.386: the entry of a set is named after the set, not after its first disk.
        # 0.1.455: nor after the file format of one copy (« Gremlin Demo Disk [CHD Format] »).
        chosen = without_parts(titles[best][1])
        plain = without_format_marks(chosen)
        other = (best[0], norm(plain))
        # Never the name of an entry kept apart (another IGDB game, another publisher).
        if plain != chosen and (other not in titles or find(other) == find(best)):
            chosen = plain
        for k in members:
            if k[1] != norm(chosen):
                out[k] = chosen
    return out, joins
