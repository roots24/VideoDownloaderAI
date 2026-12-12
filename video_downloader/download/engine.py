"""Livello yt-dlp (adapter): opzioni del motore, naming dell'output, hook, download.

Contiene tutta la conoscenza di yt-dlp e dei suoi requisiti anti-bot:

* runtime JavaScript (`js_runtimes`) e componenti EJS — senza di essi YouTube
  consegna URL non autorizzati e ogni chunk risponde 403;
* cookie dal browser con la chiave API corretta (`cookiesfrombrowser`, tupla) e
  varianti ordinate, per riprovare automaticamente senza cookie se il browser le
  nega (Chrome/Windows App-Bound Encryption);
* template dell'output deciso PER SINGOLA entry tramite sottoclasse di
  `YoutubeDL.prepare_filename`, invece di mutare `ydl.params['outtmpl']` a job
  avviato (il trucco del codice precedente, fragile a ogni rilascio di yt-dlp);
* cancellazione cooperativa con `yt_dlp.utils.DownloadCancelled`, sollevato
  dentro l'hook: è il meccanismo ufficiale e lascia i file `.part` riprendibili.

Il core (`service.py`) non importa yt-dlp: parla solo con il protocollo `Backend`.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import threading
from dataclasses import dataclass, field
from typing import Protocol

import yt_dlp
from yt_dlp.utils import DownloadCancelled

from .errors import JobCancelled, classify
from .events import JobState, ProgressSnapshot, ThrottledNotifier

# Priorità ufficiale yt-dlp: deno è raccomandato, gli altri funzionano
JS_RUNTIME_PRIORITY = ('deno', 'node', 'bun', 'quickjs')
_DISATTIVI = ('none', 'off', 'false', '0', 'no')


@dataclass(frozen=True)
class EngineSettings:
    """Tutte le leve del motore, passate esplicitamente (niente `config` globale)."""
    js_runtime: str = 'auto'          # 'auto' | nome runtime | 'none'
    js_runtime_path: str = ''
    allow_remote_ejs: bool = True
    retries: int = 10
    verify_tls: bool = True
    socket_timeout: float = 30.0
    quiet: bool = True
    download_archive: str | None = None   # file di testo: salta già scaricati
    progress_interval: float = 0.15

    @classmethod
    def from_config(cls, cfg) -> EngineSettings:
        """Costruisce le impostazioni dal modulo `config` dell'app."""
        g = lambda nome, default: getattr(cfg, nome, default)
        return cls(
            js_runtime=str(g('YOUTUBE_JS_RUNTIME', 'auto') or 'auto'),
            js_runtime_path=str(g('YOUTUBE_JS_RUNTIME_PATH', '') or ''),
            allow_remote_ejs=bool(g('YOUTUBE_ALLOW_REMOTE_EJS', True)),
            retries=int(g('DOWNLOADER_RETRIES', 10)),
            socket_timeout=float(g('DOWNLOADER_SOCKET_TIMEOUT', 30.0)),
            verify_tls=not bool(g('DOWNLOAD_NO_CHECK_CERTIFICATE', False)),
            download_archive=g('DOWNLOAD_ARCHIVE_FILE', None) or None,
        )


def ejs_package_available() -> bool:
    """True se i componenti JavaScript della challenge sono installati in locale."""
    return importlib.util.find_spec('yt_dlp_ejs') is not None


def detect_js_runtimes(settings: EngineSettings) -> dict | None:
    """`{runtime: {'path': ...}}` oppure `None` (disattivazione esplicita).

    Con `'auto'` raccoglie tutti i runtime presenti nel PATH; un valore singolo
    può indicare il binario anche fuori PATH via `js_runtime_path`, che può essere
    il percorso dell'eseguibile oppure la cartella che lo contiene. Se non si trova
    nulla ritorna `{}` e `build_engine_opts` OMETTE la chiave, per non cancellare
    il default di yt-dlp (deno)."""
    scelto = (settings.js_runtime or 'auto').strip().lower() or 'auto'
    if scelto in _DISATTIVI:
        return None

    candidati = [scelto] if scelto != 'auto' else list(JS_RUNTIME_PRIORITY)
    trovati: dict[str, dict] = {}
    for nome in candidati:
        percorso = settings.js_runtime_path.strip() if (scelto != 'auto'
                                                       and settings.js_runtime_path.strip()) else ''
        if percorso and os.path.isdir(percorso):
            # La config ammette anche la cartella di installazione: il binario
            # viene cercato al suo interno (su Windows `which` risolve il .exe).
            percorso = os.path.join(percorso, nome)
        risolto = shutil.which(percorso) if percorso else shutil.which(nome)
        if risolto:
            trovati[nome] = {'path': risolto}
    return trovati


def build_engine_opts(settings: EngineSettings) -> dict:
    """Opzioni trasversali a ogni job (formato/output/naming sono aggiunti dopo)."""
    opts: dict = {
        'quiet': settings.quiet,
        'no_warnings': settings.quiet,
        'retries': settings.retries,
        'fragment_retries': settings.retries,
        'socket_timeout': settings.socket_timeout,
        # La verifica TLS resta attiva: i token PO sono legati alla sessione e una
        # connessione intercettata li invalida.
        'nocheckcertificate': not settings.verify_tls,
    }

    runtimes = detect_js_runtimes(settings)
    if runtimes is not None:
        if runtimes:
            opts['js_runtimes'] = runtimes
    else:
        opts['js_runtimes'] = {}

    if not ejs_package_available() and settings.allow_remote_ejs:
        opts['remote_components'] = {'ejs:github'}

    if settings.download_archive:
        opts['download_archive'] = settings.download_archive

    return opts


def cookie_variants(browser_choice: str | None) -> list[dict]:
    """Varianti di opzioni cookie, in ordine di tentativi.

    La chiave `cookies_from_browser` (forma da CLI) veniva silenziosamente ignorata
    dall'API Python: qui si usa `cookiesfrombrowser` con tupla. Se il browser non
    espone i cookie si riprova senza, perché nella maggior parte dei casi il video
    non è affatto protetto."""
    if not browser_choice:
        return [{}]
    return [{'cookiesfrombrowser': (browser_choice,)}, {}]


def diagnose(settings: EngineSettings) -> list[str]:
    """Avvisi sullo stato del motore per la GUI (lista vuota = tutto a posto)."""
    avvisi: list[str] = []
    runtimes = detect_js_runtimes(settings)
    if runtimes is not None and not runtimes:
        avvisi.append("Nessun runtime JavaScript trovato (Deno/Node/Bun): YouTube "
                      "risponde 403 perché la firma dei formati non è decifrabile.")
    if not ejs_package_available():
        avvisi.append("Componenti 'yt-dlp-ejs' non installati: verranno scaricati da "
                      "GitHub al primo utilizzo."
                      if settings.allow_remote_ejs else
                      "Né 'yt-dlp-ejs' né componenti remoti abilitati: la challenge JS "
                      "di YouTube non è risolvibile.")
    try:
        import datetime
        anno = int(str(yt_dlp.version.__version__)[:4])
        if datetime.date.today().year - anno >= 1:
            avvisi.append(f"yt-dlp {yt_dlp.version.__version__}: YouTube cambia spesso, "
                          "consigliato 'pip install -U yt-dlp'.")
    except Exception:
        pass
    return avvisi


class OutputNaming:
    """Decide il nome file per la singola entry (video vs voce di playlist)."""

    def __init__(self, save_path: str):
        self.save_path = save_path

    @property
    def single(self) -> str:
        return f"{self.save_path}/%(title)s.%(ext)s"

    @property
    def playlist(self) -> str:
        return (f"{self.save_path}/%(playlist_title)s/"
                f"%(playlist_index)s - %(title)s.%(ext)s")

    def template_for(self, info: dict) -> str:
        """Voce di playlist se l'entry ha indice/genitore, altrimenti file singolo."""
        if info.get('playlist_index') is not None or info.get('playlist_id'):
            return self.playlist
        return self.single


class _ProgressBridge:
    """Ponte yt-dlp -> eventi, con controllo annullamento su ogni callback."""

    def __init__(self, notifier: ThrottledNotifier, job, cancel_event: threading.Event,
                 files: list[str]):
        self._notifier = notifier
        self._job = job
        self._cancel = cancel_event
        self._files = files

    def __call__(self, d: dict) -> None:
        if self._cancel.is_set():
            # Meccanismo ufficiale: yt-dlp interrompe il lavoro e propaga l'eccezione
            raise DownloadCancelled('Annullato dall\'utente')

        stato = d.get('status')
        if stato == 'downloading':
            self._notifier.progress(self._job, ProgressSnapshot.from_hook(d))
        elif stato == 'finished':
            nome = d.get('filename')
            if nome and nome not in self._files:
                self._files.append(nome)
            self._notifier.progress(
                self._job,
                ProgressSnapshot(downloaded_bytes=0, total_bytes=None, ratio=1.0,
                                 text='100%', speed=''),
                terminal=True)

    def on_postprocessor(self, d: dict) -> None:
        """Traduce l'avvio di un post-processore in `JobState.PROCESSING`.

        yt-dlp chiama gli `postprocessor_hooks` con status 'started'/'finished'
        per ogni post-processore (merge, remux, estrazione audio). Il primo
        'started' è il momento in cui il download è finito e FFmpeg inizia a
        lavorare: la GUI lo usa per l'animazione di merge, altrimenti mai visibile.
        Idempotente: i post-processori successivi non ripetono la transizione."""
        if self._cancel.is_set():
            raise DownloadCancelled('Annullato dall\'utente')
        if d.get('status') != 'started' or self._job is None:
            return
        job = self._job
        # CAS protetto da lock: PROCESSING solo partendo da RUNNING —
        # idempotente sui post-processori successivi e inerte se il job è
        # già terminato (l'hook puo' arrivare dopo un annullamento).
        if job.set_state(JobState.PROCESSING, only_if=JobState.RUNNING) is not None:
            self._notifier.state(job, JobState.RUNNING, JobState.PROCESSING)


class DownloaderAdapter(yt_dlp.YoutubeDL):
    """`YoutubeDL` con il ponte degli hook gia' collegato (progresso + annullamento).

    Il naming dell'output NON passa di qui: `prepare_filename(info, dir_type=...)`
    viene invocato da yt-dlp anche con `dir_type='temp'`, `'pl_infojson'`, ecc. e la
    sua API vieta esplicitamente di passare insieme `dir_type` e `outtmpl`
    ("outtmpl and dir_type are mutually exclusive"). Un override dell'outtmpl rompe
    quindi i percorsi interni (file temporanei, infojson della playlist): il template
    viene infatti assegnato a `params['outtmpl']` dopo l'estrazione dei metadati, che
    e' il momento in cui yt-dlp lo legge per calcolare i nomi."""

    def __init__(self, params: dict, *, notifier: ThrottledNotifier, job,
                 cancel_event: threading.Event, files: list[str]):
        params = dict(params)
        ponte = _ProgressBridge(notifier, job, cancel_event, files)
        params['progress_hooks'] = [*(params.get('progress_hooks') or []), ponte]
        # L'avvio del merge/remux (post-processore FFmpeg) diventa PROCESSING:
        # è l'unico punto in cui il motore sa che il download puro è terminato.
        params['postprocessor_hooks'] = [*(params.get('postprocessor_hooks') or []),
                                         ponte.on_postprocessor]
        super().__init__(params)


@dataclass
class ExecutionResult:
    """Esito di un tentativo: file prodotti e titolo leggibile."""
    files: list[str] = field(default_factory=list)
    title: str = ''


def _finali(info: dict) -> list[str]:
    """Percorsi FINALI (post post-processori) dal risultato dell'estrazione.

    yt-dlp popola `requested_downloads` dentro `process_info`, cioe' per la
    singola entry video: il dizionario di una playlist NON ce l'ha, sta dentro
    le singole `entries`. senza questa raccolta una playlist ripiegava sui file
    raccolti dagli hook di progresso, che sono quelli INTERMEDI del singolo
    stream (`.f140.m4a`, `.f251.webm`), non quelli dopo merge/estratto audio
    (bug B6)."""
    def da_entry(d):
        return [r.get('filepath') for r in (d.get('requested_downloads') or [])
                if r.get('filepath')]

    voci = info.get('entries')
    if isinstance(voci, list):            # playlist: un elenco per entry
        out = [p for v in voci if isinstance(v, dict) for p in da_entry(v)]
        if out:
            return out
    return da_entry(info)


class Backend(Protocol):
    """Contratto del motore di download (permette backend finti nei test)."""

    def execute(self, url: str, *, profile_opts: dict, settings: EngineSettings,
                cookie_opts: dict, naming: OutputNaming, notifier: ThrottledNotifier,
                job, cancel_event: threading.Event) -> ExecutionResult:
        ...


class YtdlpBackend:
    """Backend reale: estrae i metadati una volta sola e scarica con quel risultato."""

    def execute(self, url: str, *, profile_opts: dict, settings: EngineSettings,
                cookie_opts: dict, naming: OutputNaming, notifier: ThrottledNotifier,
                job, cancel_event: threading.Event) -> ExecutionResult:
        files: list[str] = []
        opts = build_engine_opts(settings)
        opts.update(profile_opts)
        opts.update(cookie_opts)

        # Valore iniziale (necessario per costruire un'istanza valida); verra' sostituito dopo
        # l'estrazione con il template corretto per il tipo di entry
        opts.setdefault('outtmpl', {'default': naming.single})

        try:
            with DownloaderAdapter(opts, notifier=notifier, job=job,
                                   cancel_event=cancel_event, files=files) as ydl:
                info = ydl.extract_info(url, download=False)
                if info is None:
                    raise ValueError("Nessun risultato dall'estrazione dei metadati")

                # Un'estrazione sola: il tipo dell'entry (video o playlist) decide il
                # template, che yt-dlp leggera' da params quando calcolera' i nomi
                # (compresi quelli temporanei .part).
                ydl.params['outtmpl'] = {'default': naming.template_for(info)}

                titolo = info.get('title') or ''
                notifier.title(job, titolo)

                if cancel_event.is_set():
                    raise JobCancelled()

                ydl.process_ie_result(info, download=True)

                # `requested_downloads` è la fonte autoritativa dei percorsi FINALI
                # (dopo i post-processori: es. m4a -> mp3); per le playlist vive
                # dentro le singole entry (`_finali` le raccoglie entrambe).
                finali = _finali(info)
                return ExecutionResult(files=finali or files, title=titolo)
        except DownloadCancelled as exc:
            raise JobCancelled(str(exc) or 'Download annullato') from exc
        except JobCancelled:
            raise
        except Exception as exc:
            # Un solo punto di traduzione yt-dlp -> errori tipati dell'app
            raise classify(exc) from exc
