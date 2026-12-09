"""Contratto di notifica tra core e interfaccia (dipendenza invertita).

Il core non deve conoscere CustomTkinter: emette eventi, è la GUI che si adatta.
Così il motore è testabile senza Tk, usabile da CLI e riutilizzabile altrove.

Il `ThrottledNotifier` risolve anche un difetto del codice precedente: l'hook di
progresso di yt-dlp viene chiamato migliaia di volte e ogni chiamata pianificava
due `widget.after()` sul thread UI, ingolfando la coda di Tk (interfaccia che si
congela nei download veloci). Qui gli aggiornamenti vengono compressi a una
frequenza massima, mentre gli eventi di stato non vengono MAI filtrati.
"""
from __future__ import annotations

import enum
import logging
import threading
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)


class JobState(str, enum.Enum):
    """Stati di un job. Il valore stringa è quello persistibile/visualizzabile."""
    QUEUED = 'queued'
    RUNNING = 'running'
    PROCESSING = 'processing'   # flussi completi: FFmpeg sta unendo/codificando
    COMPLETED = 'completed'
    FAILED = 'failed'
    CANCELLED = 'cancelled'

    @property
    def terminal(self) -> bool:
        return self in (JobState.COMPLETED, JobState.FAILED, JobState.CANCELLED)


@dataclass(frozen=True)
class ProgressSnapshot:
    """Fotografia del progresso, già pronta da mostrare."""
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    ratio: float = 0.0            # 0.0 .. 1.0 (0 se totale ignoto: streaming/live)
    text: str = '0%'              # testo di yt-dlp già formattato, se disponibile
    speed: str = ''

    @classmethod
    def from_hook(cls, d: dict) -> ProgressSnapshot:
        downloaded = d.get('downloaded_bytes') or 0
        # `total_bytes_estimate` e' la chiave che yt-dlp usa quando la dimensione
        # totale non e' nota in anticipo: succede quasi sempre sui flussi
        # DASH/HLS (lo standard di YouTube). Meglio una stima che una barra
        # ferma a zero per tutto il download (bug B2).
        total = (d.get('total_bytes') or d.get('final_filesize')
                 or d.get('total_bytes_estimate'))
        ratio = (downloaded / total) if (downloaded and total) else 0.0
        # Clamp obbligatorio: con una stima sottostimata il rapporto puo'
        # superare 1 e CTkProgressBar.set() accetta solo valori in 0..1.
        ratio = min(max(ratio, 0.0), 1.0)
        return cls(
            downloaded_bytes=downloaded,
            total_bytes=total,
            ratio=ratio,
            text=d.get('_percent_str', '0%').strip(),
            speed=(d.get('_speed_str') or '').strip(),
        )

    @property
    def label(self) -> str:
        return f"{self.text} | {self.speed}" if self.speed else self.text


class JobListener:
    """Interfaccia di ricezione eventi. Tutte le chiamate sono opzionali: il core
    usa `_invoke` e ignora i listener che non implementano un metodo."""

    def on_title(self, job, title: str) -> None:  # pragma: no cover - default vuoto
        pass

    def on_progress(self, job, snapshot: ProgressSnapshot) -> None:  # pragma: no cover
        pass

    def on_state(self, job, previous: JobState, current: JobState) -> None:
        pass


class NullListener(JobListener):
    """Listener che non fa nulla (default nei test e nelle chiamate headless)."""


def _invoke(listener: JobListener, metodo: str, *args) -> None:
    """Chiama `metodo` se esiste, senza far mai fallire il download per un errore UI."""
    fn = getattr(listener, metodo, None)
    if fn is None:
        return
    try:
        fn(*args)
    except Exception:  # la GUI può morire (finestra chiusa): il job deve continuare
        log.exception("listener %s.%s ha sollevato un errore", type(listener).__name__, metodo)


class ThrottledNotifier:
    """Comprime gli eventi di progresso a `min_interval` secondi, passa subito gli stati.

    `terminal=True` su `progress()` forza la consegna dell'ultimo valore, così la
    barra non resta mai ferma sotto il 100% per via del throttling."""

    def __init__(self, listener: JobListener, min_interval: float = 0.15,
                 clock=time.monotonic):
        self._listener = listener
        self._min_interval = max(0.0, float(min_interval))
        self._clock = clock
        self._lock = threading.Lock()
        # None = mai consegnato: il primo aggiornamento passa sempre
        self._ultimo_invio: float | None = None
        self._ultima_istantanea: ProgressSnapshot | None = None

    @property
    def last_snapshot(self) -> ProgressSnapshot | None:
        with self._lock:
            return self._ultima_istantanea

    def title(self, job, title: str) -> None:
        _invoke(self._listener, 'on_title', job, title)

    def progress(self, job, snapshot: ProgressSnapshot, *, terminal: bool = False) -> None:
        with self._lock:
            self._ultima_istantanea = snapshot
            adesso = self._clock()
            if (not terminal and self._ultimo_invio is not None
                    and (adesso - self._ultimo_invio) < self._min_interval):
                return
            self._ultimo_invio = adesso
        _invoke(self._listener, 'on_progress', job, snapshot)

    def state(self, job, previous: JobState, current: JobState) -> None:
        # Gli stati non si perdono mai; dopo un cambio stato il primo progresso va
        # mostrato subito (es. barra che riparte dopo l'animazione di merge)
        with self._lock:
            self._ultimo_invio = None
        _invoke(self._listener, 'on_state', job, previous, current)
