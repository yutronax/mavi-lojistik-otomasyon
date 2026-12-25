"""Mikro-toplu biriktirici: mesajları en çok size adet veya window saniye (hangisi önce) biriktirir."""
import logging
import math
import time

_log = logging.getLogger('MicroBatcher')
DEFAULT_WINDOW_SEC = 60.0


def parse_window_sec(raw, default=DEFAULT_WINDOW_SEC):
    """LLM_BATCH_WINDOW_SEC değerini doğrular: sonlu ve pozitif değilse (NaN/inf/0/negatif/sayı değil) varsayılana döner."""
    try:
        val = float(raw) if raw is not None and str(raw).strip() else default
    except (TypeError, ValueError):
        val = None
    if val is None or not math.isfinite(val) or val <= 0:
        _log.warning(f"[BATCH] Geçersiz LLM_BATCH_WINDOW_SEC={raw!r}; varsayılan {default} sn kullanılıyor.")
        return default
    return val


class MicroBatcher:
    """Mesajları en çok `size` adet veya `window` saniye (hangisi önce olursa) biriktirir.
    Düşük trafikte eksik grup da pencere dolunca gönderilir (sonsuz bekleme yok)."""

    def __init__(self, size, window_sec, clock=time.monotonic):
        self.size = size
        self.window = window_sec
        self.clock = clock
        self.items = []
        self.started = None

    def add(self, item):
        """Öğeyi ekler; grup dolduysa gönderilecek listeyi döndürür, değilse None."""
        if not self.items:
            self.started = self.clock()
        self.items.append(item)
        if len(self.items) >= self.size:
            return self.flush()
        return None

    def due(self):
        return bool(self.items) and (self.clock() - self.started) >= self.window

    def time_left(self, default):
        if not self.items:
            return default
        return max(0.0, self.window - (self.clock() - self.started))

    def flush(self):
        batch, self.items, self.started = self.items, [], None
        return batch
