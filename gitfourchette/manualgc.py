# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

"""
Qt objects should always be collected on the main thread. However, Python's
automatic garbage collector may kick in at any time, including on a background
thread - possibly causing Qt to crash.

Import this module to turn off automatic GC and call gcHint() to collect the
garbage at opportune times.
"""

import gc
import warnings
import weakref

from gitfourchette.appconsts import APP_DEBUG, APP_VERBOSEDEL, logger
from gitfourchette.qt import QCoreApplication, QThread

gc.disable()

_gcLocks: weakref.WeakSet[object] = weakref.WeakSet()

if APP_DEBUG:
    def checkSafeGC(phase, _info):
        if phase == 'start':
            if QCoreApplication.instance() is not None and not QThread.isMainThread():
                warnings.warn("!!!DANGER!!! GC on non-UI thread!")
            elif _gcLocks:
                warnings.warn(f"!!!DANGER!!! GC with {len(_gcLocks)} background threads!")

    gc.callbacks.append(checkSafeGC)


def gcPushLock(owner: object):
    _gcLocks.add(owner)


def gcPopLock(owner: object):
    _gcLocks.remove(owner)
    if not _gcLocks:
        gcHint()


def gcHint():
    assert QThread.isMainThread(), "garbage collection should only occur on UI thread"

    if _gcLocks:
        warnings.warn(f"GC lock held by other threads: {_gcLocks}")
        return

    # Work out oldest generation worth collecting
    gen = -1
    for g, c, t in zip(range(3), gc.get_count(), gc.get_threshold(), strict=True):
        if c <= t:
            break
        gen = g

    if gen >= 0:
        num = gc.collect(gen)
        if APP_VERBOSEDEL:
            logger.debug(f"GC gen {gen}: {num}")
