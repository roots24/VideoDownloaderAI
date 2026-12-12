"""Orchestrazione dei download: coda, parallelità, riprovazioni, annullamento.

Sostituisce il pattern "un thread grezzo per URL + semaforo globale definito nel
file della GUI" con un servizio che possiede lo stato dei job e la loro politica:

* `max_parallel` realizza il limite di concorrenza (thread pool, non semaforo);
* ogni job ha un `threading.Event` di annullamento, controllato negli hook: la
  cancellazione è cooperativa e lascia i `.part` riprendibili;
* le riprovazioni riguardano solo gli errori `retryable` (rete/DNS/429) con backoff
  esponenziale, non tutti gli errori come faceva il vecchio `retries=10` di yt-dlp
  applicato anche ai 403 strutturali;
* le varianti cookie (con/senza) sono una catena dichiarativa in `engine`.

Il servizio non tocca Tk: parla con un `JobListener` e con un `Backend`.
"""
from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field

from .engine import (
    Backend,
    EngineSettings,
    ExecutionResult,
    OutputNaming,
    YtdlpBackend,
    cookie_variants,
)
from .errors import CookieUnavailableError, DownloadError, JobCancelled
from .events import (
    JobListener,
    JobState,
    NullListener,
    ProgressSnapshot,
    ThrottledNotifier,
)
from .profiles import Profile

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RetryPolicy:
    """Quante volte e quanto aspettare sui soli errori `retryable`."""
    attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 8.0

    def delay_for(self, tentativo: int) -> float:
        return min(self.max_delay, self.base_delay * (2 ** max(0, tentativo - 1)))


@dataclass
class Job:
    """Unità di lavoro e suo stato osservabile."""
    url: str
    profile: Profile
    save_path: str
    browser: str | None = None
    preset: str = 'medium'
    playlist_items: str | None = None
    noplaylist: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    # Gli stati si scrivono da piu' punti (il servizio, gli hook del motore) e
    # non tutti passano dal lock del servizio: un lock per job rende ogni
    # transizione atomica. `set_state`/`close_state` sono gli unici modi
    # legittimi di cambiare lo stato dopo la creazione.
    _state_lock: threading.Lock = field(default_factory=threading.Lock,
                                        repr=False, compare=False)

    state: JobState = JobState.QUEUED
    progress: ProgressSnapshot | None = None
    title: str = ''
    error: DownloadError | None = None
    files: list[str] = field(default_factory=list)
    attempts: int = 0
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None

    @property
    def ratio(self) -> float:
        return self.progress.ratio if self.progress else 0.0

    @property
    def elapsed(self) -> float | None:
        if self.started_at is None:
            return None
        return (self.finished_at or time.time()) - self.started_at

    # ------------------------------------------------------------------ stato

    def set_state(self, nuovo: JobState, *, only_if: JobState | None = None) -> JobState | None:
        """Transizione protetta da lock. Con `only_if` vale come CAS: applica
        solo se lo stato corrente e' quello atteso (es. PROCESSING solo da
        RUNNING). Ritorna lo stato PRECEDENTE se la transizione e' avvenuta,
        `None` se il CAS non e' soddisfatto."""
        with self._state_lock:
            if only_if is not None and self.state is not only_if:
                return None
            precedente = self.state
            self.state = nuovo
            return precedente

    def close_state(self, nuovo: JobState) -> tuple[bool, JobState]:
        """Transizione terminale idempotente: se il job e' gia' concluso lo
        stato viene conservato (un doppio close non deve resuscitare il job
        ne' mentire al listener). Ritorna `(transito_avvenuto, precedente)`."""
        with self._state_lock:
            if self.state.terminal:
                return False, self.state
            precedente = self.state
            self.state = nuovo
            return True, precedente


class DownloadService:
    """Servizio di download con concorrenza limitata e annullamento cooperativo."""

    def __init__(self, *, max_parallel: int = 3, settings: EngineSettings | None = None,
                 backend: Backend | None = None, retry_policy: RetryPolicy | None = None,
                 listener: JobListener | None = None,
                 dns_scope_factory=None):
        self._max_parallel = max(1, int(max_parallel))
        self._pool = ThreadPoolExecutor(max_workers=self._max_parallel,
                                        thread_name_prefix='dl')
        self._settings = settings or EngineSettings()
        self._backend: Backend = backend or YtdlpBackend()
        self._retry = retry_policy or RetryPolicy()
        self._listener = listener or NullListener()
        self._dns_scope_factory = dns_scope_factory

        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._futures: dict[str, Future] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._notifiers: dict[str, ThrottledNotifier] = {}
        self._shutdown = False

    # ------------------------------------------------------------------ API

    @classmethod
    def from_config(cls, cfg, *, dns_scope_factory=None, backend: Backend | None = None,
                   settings: EngineSettings | None = None, listener: JobListener | None = None):
        """Crea un servizio leggendo i parametri da un oggetto di configurazione.

        Il pacchetto non importa `config.py` dell'app: riceve un oggetto qualsiasi e
        legge solo cio' che gli serve, cosi' resta riutilizzabile e testabile.
        La factory DNS viene accettata solo se il flag corrispondente e' attivo:
        i token PO/googlevideo sono vincolati alla sessione, quindi forzare un resolver
        diverso non e' un buon default. Per cambiarla dopo la creazione (interruttore
        della GUI) c'e' `set_dns_scope_factory`."""
        return cls(
            max_parallel=int(getattr(cfg, 'DOWNLOADER_MAX_PARALLEL', 3)),
            settings=settings or EngineSettings.from_config(cfg),
            backend=backend,
            retry_policy=RetryPolicy(
                attempts=int(getattr(cfg, 'DOWNLOADER_RETRY_ATTEMPTS', 3))),
            listener=listener,
            dns_scope_factory=(dns_scope_factory
                               if getattr(cfg, 'DOWNLOAD_GOOGLE_DNS_ENABLED', False)
                               else None),
        )

    @property
    def max_parallel(self) -> int:
        return self._max_parallel

    @property
    def dns_scope_enabled(self) -> bool:
        """True se ogni esecuzione e' avvolta nello scope DNS iniettato."""
        return self._dns_scope_factory is not None

    def set_dns_scope_factory(self, factory):
        """Attiva/disattiva lo scope DNS anche dopo la creazione del servizio.

        Serve all'interruttore della GUI: `from_config` decide una volta sola, qui
        la scelta si applica ai tentativi successivi. Un job gia' in esecuzione non
        viene interrotto: la factory viene letta all'inizio di ogni tentativo,
        quindi un eventuale retry vede subito il nuovo valore."""
        with self._lock:
            self._dns_scope_factory = factory

    @property
    def is_shutdown(self) -> bool:
        """True dopo `shutdown()`: chi ha un singleton deve ricostruirlo."""
        with self._lock:
            return self._shutdown

    def jobs(self) -> list[Job]:
        """Copia difensiva dei job conosciuti, in ordine di creazione."""
        with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j.created_at)

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def forget_terminal(self) -> int:
        """Rimuove dai registri i job gia' conclusi (B11).

        I job terminali resterebbero in `_jobs`/`_futures`/`_notifiers`/
        `_cancel_events` per tutta la vita del processo (Job, Future, listener
        e snapshot di progresso al seguito): la GUI con "Svuota conclusi"
        libera i widget Tk, qui si libera la memoria del core. La deduplica di
        `submit` ignora gia' i terminali, quindi rimuoverli non cambia la
        politica della coda. Ritorna quanti job sono stati dimenticati."""
        with self._lock:
            conclusi = [jid for jid, job in self._jobs.items() if job.state.terminal]
            for jid in conclusi:
                del self._jobs[jid]
                self._futures.pop(jid, None)
                self._cancel_events.pop(jid, None)
                self._notifiers.pop(jid, None)
        return len(conclusi)

    def submit(self, job: Job, listener: JobListener | None = None) -> Job:
        """Accoda un job e restituisce subito l'oggetto (stato QUEUED).

        Solleva `ValueError` se lo stesso URL verso la stessa cartella è già in coda o
        in corso: due writer concorrenti sullo stesso file `.part` su Windows vanno
        in collisione sul rinomina finale (`WinError 32`) e il job fallisce dopo aver
        scaricato tutto."""
        target = (job.url.strip(), os.path.normcase(os.path.abspath(job.save_path)))
        with self._lock:
            if self._shutdown:
                raise RuntimeError("Il servizio è stato chiuso (shutdown già chiamato)")
            duplicato = next((j for j in self._jobs.values()
                              if not j.state.terminal
                              and (j.url.strip(),
                                   os.path.normcase(os.path.abspath(j.save_path))) == target),
                             None)
            if duplicato is not None:
                raise ValueError(f"URL già in coda o in download (job {duplicato.id})")
            self._jobs[job.id] = job
            self._cancel_events[job.id] = threading.Event()
            notifier = ThrottledNotifier(listener or self._listener,
                                         min_interval=self._settings.progress_interval)
            self._notifiers[job.id] = notifier
            # B5: la future va assegnata DENTRO il lock. Fuori, il worker podia
            # partire e concludersi prima della scrittura: `cancel()` e `wait()`
            # non la trovavano e rinunciavano a qualunque azione sul lavoro.
            # `ThreadPoolExecutor.submit` non attende l'inizio del lavoro, quindi
            # nessuna chiamata bloccante resta sotto lock.
            self._futures[job.id] = self._pool.submit(self._run_job, job, notifier)

        log.info("job %s accodato: %s [%s/%s]", job.id, job.url,
                 job.profile.category, job.profile.label)
        return job

    def cancel(self, job_id: str) -> bool:
        """Richiede l'annullamento. True se il job esiste e non era già concluso."""
        with self._lock:
            job = self._jobs.get(job_id)
            evento = self._cancel_events.get(job_id)
            if job is None or evento is None or job.state.terminal:
                return False
            evento.set()
            futuro = self._futures.get(job_id)

        # In coda e non ancora partito (o già annullato prima di partire): lo
        # chiudiamo qui, altrimenti resterebbe "queued" per sempre
        if futuro is not None and futuro.cancel():
            with self._lock:
                job.finished_at = time.time()
                transitato, _precedente = job.close_state(JobState.CANCELLED)
                notifier = self._notifiers.get(job_id)
            if transitato and notifier is not None:
                notifier.state(job, JobState.QUEUED, JobState.CANCELLED)
            return True

        # Già in esecuzione: si fermerà all'hook successivo (DownloadCancelled)
        log.info("annullamento richiesto per il job %s", job_id)
        return True

    def wait(self, job_id: str, timeout: float | None = None) -> Job:
        """Blocca fino alla conclusione del job (uso CLI/test/shim sincrono)."""
        with self._lock:
            futuro = self._futures.get(job_id)
            job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(f"Job sconosciuto: {job_id}")
        if futuro is not None:
            try:
                futuro.result(timeout=timeout)
            except Exception:  # l'errore è già nel job; qui non deve esplodere
                log.debug("futuro del job %s terminato con eccezione", job_id, exc_info=True)
        return job

    def shutdown(self, wait: bool = True) -> None:
        """Chiude il pool. Con `wait=False` chiede l'annullamento di tutto ciò che corre."""
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            eventi = dict(self._cancel_events)
            attivi = {jid: j for jid, j in self._jobs.items() if not j.state.terminal}
        if not wait:
            for ev in eventi.values():
                ev.set()
            log.info("annullati %d job attivi allo spegnimento", len(attivi))
        self._pool.shutdown(wait=wait, cancel_futures=not wait)

    # ---------------------------------------------------------- esecuzione

    def _run_job(self, job: Job, notifier: ThrottledNotifier) -> None:
        with self._lock:
            cancel_event = self._cancel_events[job.id]
            job.started_at = time.time()

        if cancel_event.is_set():
            self._chiudi(job, notifier, JobState.CANCELLED)
            return

        precedente = job.set_state(JobState.RUNNING)
        notifier.state(job, precedente, JobState.RUNNING)

        try:
            naming = OutputNaming(job.save_path.replace('\\', '/'))
            self._prepara_cartella(job)
        except DownloadError as err:
            self._fallisce(job, notifier, err)
            return

        varianti = cookie_variants(job.browser)
        profilo_opts = job.profile.ydl_opts(job.preset)
        if job.playlist_items:
            profilo_opts['playlist_items'] = job.playlist_items
        if job.noplaylist:
            profilo_opts['noplaylist'] = True

        ultimo_errore: DownloadError | None = None

        for cookie_opts in varianti:
            if cancel_event.is_set():
                self._chiudi(job, notifier, JobState.CANCELLED)
                return

            # Budget pieno per OGNI variante: la variante senza cookie deve avere
            # tutti i tentativi, non solo quelli rimasti dopo i fallimenti con cookie.
            tentativo = 0
            while tentativo < self._retry.attempts:
                tentativo += 1
                job.attempts = tentativo
                try:
                    risultato = self._esegui_tentativo(job, profilo_opts, cookie_opts,
                                                       naming, notifier, cancel_event)
                except JobCancelled:
                    self._chiudi(job, notifier, JobState.CANCELLED)
                    return
                except DownloadError as err:
                    ultimo_errore = err
                    if isinstance(err, CookieUnavailableError) and cookie_opts:
                        # Cookie negati dal browser: passa alla variante senza cookie
                        log.warning("job %s: cookie non disponibili, riprovo senza", job.id)
                        notifier.progress(job, ProgressSnapshot(
                            text='⚠️ Cookie non letti: riprovo senza cookie'), terminal=True)
                        break
                    if err.retryable and tentativo < self._retry.attempts:
                        attesa = self._retry.delay_for(tentativo)
                        log.info("job %s: errore %s, riprovo tra %.1fs (%d/%d)", job.id,
                                 err.code, attesa, tentativo, self._retry.attempts)
                        notifier.progress(job, ProgressSnapshot(
                            text=f'⏳ Riprovo tra {attesa:.0f}s ({tentativo}/{self._retry.attempts})'),
                            terminal=True)
                        if cancel_event.wait(attesa):
                            self._chiudi(job, notifier, JobState.CANCELLED)
                            return
                        continue
                    self._fallisce(job, notifier, err)
                    return

                # successo
                with self._lock:
                    job.files = list(risultato.files)
                    if risultato.title:
                        job.title = risultato.title
                self._chiudi(job, notifier, JobState.COMPLETED)
                return

        # Varianti esaurite senza successo (es. cookie → senza cookie, entrambi KO)
        self._fallisce(job, notifier, ultimo_errore or DownloadError('Tentativi esauriti'))

    def _esegui_tentativo(self, job: Job, profilo_opts: dict, cookie_opts: dict,
                         naming: OutputNaming, notifier: ThrottledNotifier,
                         cancel_event: threading.Event) -> ExecutionResult:
        scope = (self._dns_scope_factory() if self._dns_scope_factory
                 else contextlib.nullcontext())
        with scope:
            return self._backend.execute(
                job.url, profile_opts=profilo_opts, settings=self._settings,
                cookie_opts=cookie_opts, naming=naming, notifier=notifier, job=job,
                cancel_event=cancel_event)

    @staticmethod
    def _prepara_cartella(job: Job) -> None:
        """Crea la destinazione. `exist_ok=True` è obbligatoria: il default della GUI
        è spesso la cartella corrente e senza flag il job fallirebbe subito."""
        try:
            os.makedirs(job.save_path, exist_ok=True)
        except OSError as exc:
            raise DownloadError(
                str(exc),
                message='Percorso di destinazione non utilizzabile',
                hint='Scegli una cartella esistente e scrivibile (evita caratteri non validi).'
            ) from exc

    # ------------------------------------------------------------- chiusura

    def _chiudi(self, job: Job, notifier: ThrottledNotifier, a: JobState,
                da: JobState | None = None) -> None:
        """Transizione terminale idempotente.

        `da` è dedotto dallo stato corrente quando non specificato: con
        `PROCESSING` in mezzo, un valore fisso 'running' mentirebbe al listener.
        L'idempotenza e' di `Job.close_state`: un job gia' concluso conserva
        il suo stato e il listener non viene avvisato due volte."""
        with self._lock:
            job.finished_at = time.time()
        transitato, precedente = job.close_state(a)
        if transitato:
            notifier.state(job, da or precedente, a)
            log.info("job %s concluso: %s", job.id, a.value)

    def _fallisce(self, job: Job, notifier: ThrottledNotifier, errore: DownloadError) -> None:
        with self._lock:
            job.error = errore
        log.warning("job %s fallito (%s): %s", job.id, errore.code, errore.details or errore.user_message)
        self._chiudi(job, notifier, JobState.FAILED)
