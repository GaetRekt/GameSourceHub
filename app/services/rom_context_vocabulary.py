"""Versioned client vocabulary; accepting an ID never certifies its runtime."""
from app.services.bios_metadata_sources import PROFILES
EMULATOR_ALIASES={'melonDS':'melonds','dolphin-emu':'dolphin','ryubing':'ryujinx','mednafen_pcfx':'beetle_pcfx','cap32':'caprice32',
    'beetle_pce_fast':'mednafen_pce_fast','beetle_supergrafx':'mednafen_supergrafx','mesen2':'mesence','MesenCE':'mesence'}
PACKAGING_ALIASES={'emudeck-appdir':'emudeck','emudeck-appimage':'emudeck','native-appdir':'native','native-appimage':'native','appimage':'native','appdir':'native'}
PACKAGING=('native','flatpak','emudeck','retroarch')
EMULATORS=tuple(sorted(set(PROFILES)|{'gopher64','stella','cemu','eden','yuzu','suyu','sudachi','citron','freeintv','px68k','a5200'}))

def emulator_id(value):
    prefix='libretro:' if value.startswith('libretro:') else ''
    name=value.removeprefix('libretro:')
    name=EMULATOR_ALIASES.get(name,name)
    # 0.1.326 (ROMDeck GSH-ROM-69): libretro core ids « mednafen_* » are profiled as
    # « beetle_* » (Beetle Saturn…) when no profile exists under the core id itself.
    if name.startswith('mednafen_') and name not in PROFILES and 'beetle_'+name.removeprefix('mednafen_') in PROFILES:
        name='beetle_'+name.removeprefix('mednafen_')
    return prefix+name

def packaging_id(value):return PACKAGING_ALIASES.get(value,value)

_KNOWN={'key':None,'value':frozenset()}


def known_emulators():
    """0.1.309: memoised per RetroBIOS cache file and bundle version. ROM bootstrap
    re-read and re-validated that snapshot (~0.45 s on ARM64) on every call."""
    from app.services import rom_system_assets as system
    try:
        cached=system._cache_path('retrobios').stat();cached=(cached.st_mtime_ns,cached.st_size)
    except OSError:cached=None
    try:bundle=system._BUNDLE.stat();bundle=(bundle.st_mtime_ns,bundle.st_size)
    except OSError:bundle=None
    key=(str(system.state_root()),cached,bundle,id(system._snapshot))
    if _KNOWN['key']==key:return set(_KNOWN['value'])
    value=_known_emulators()
    _KNOWN.update(key=key,value=frozenset(value))
    return set(value)


def _known_emulators():
    from app.services import rom_system_assets as system
    snap=system._snapshot(system._source('retrobios'))
    # A documented core with no external BIOS is still a valid client context.
    from app.services.libretro_components import bundle as core_bundle
    return set(EMULATORS)|{emulator_id(r['coreId']) for r in core_bundle()['items']}|{r['id'] for r in snap.get('profileCoverage',[]) if r.get('status')!='metadata_rejected'}


def contract():
    return {'systemContextVocabularyVersion':1,'systemEmulatorIds':sorted(known_emulators()),
            'systemEmulatorAliases':dict(EMULATOR_ALIASES),'systemEmulatorModePrefix':'libretro:',
            'systemPackagingValues':list(PACKAGING),'systemPackagingAliases':dict(PACKAGING_ALIASES),
            'systemContextAcceptanceMeaning':'recognized_identifier_not_runtime_or_dependency_certification',
            'systemProfilesWithoutReferenceMetadata':['gopher64','stella']}
