"""Display names for ROM sources whose published name is a technical slug (0.1.306).

Labels are display only: filtering always uses the published source ID.
"""
DISPLAY = {'edge|emulation': 'Edge Emulation'}


def display(raw):
    return DISPLAY.get(raw, raw) if isinstance(raw, str) else raw


def fields(raw):
    """``label`` plus ``sourceName`` only when they differ: unchanged shape for every other source."""
    shown = display(raw)
    return {'label': shown, **({'sourceName': raw} if shown != raw else {})}
