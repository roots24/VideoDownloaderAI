"""Test di orchestrazione (`DownloadService`) e dell'adapter yt-dlp.

Il backend e' sostituito ai confini del pacchetto (iniezione di dipendenza), non
monkeypatchando moduli globali: i test descrivono il comportamento del servizio,
indipendentemente da yt-dlp. Nessuna rete.
"""
import threading
import time

import pytest

from yt_dlp.utils import DownloadCancelled

from video_downloader.download import (DownloadService, EngineSettings, Job, JobState, NullListener,
                      RetryPolicy, ThrottledNotifier, profiles)
from video_downloader.download.engine import (ExecutionResult, OutputNaming, YtdlpBackend,
                             build_engine_opts, cookie_variants, detect_js_runtimes)
from video_downloader.download.errors import AuthorizationError, CookieUnavailableError, NetworkError


HD = profiles.get("Risoluzione", "HD (720p MP4)")


def nuovo_job(tmp_path, url="https://example.com/v", browser=None, **kw):
    return Job(url=url, profile=HD, save_path=str(tmp_path / 'out'),
               browser=browser, **kw)


class RecordingListener:
    def __init__(self):
        self.states = []
        self.progress = []

    def on_state(self, job, previous, current):
        self.states.append(current.value)

    def on_progress(self, job, snapshot):
        self.progress.append(snapshot.text)


class FakeBackend:
    """Backend finto configurabile con una lista di comportamenti."""

    def __init__(self, comportamenti=(None,), ritardo=0.0):
        self.comportamenti = list(comportamenti)
        self.chiamate = []
        # segnalazione di inizio trasferimento reale: i test di annullamento non
        # devono affidarsi allo stato del job, che diventa RUNNING prima che il
        # backend venga chiamato (e l'annullamento in quella finestra e' legittimo)
        self.iniziato = threading.Event()
        self.concurrenti = 0
        self.picco = 0
        self._ritardo = ritardo
        self._lock = threading.Lock()

    def execute(self, url, *, profile_opts, settings, cookie_opts, naming, notifier,
                job, cancel_event):
        with self._lock:
            self.chiamate.append({'cookie_opts': dict(cookie_opts),
                                  'profile_opts': dict(profile_opts)})
            self.concurrenti += 1
            self.picco = max(self.picco, self.concurrenti)
        self.iniziato.set()
        try:
            if self._ritardo:
                # attende l'annullamento, come un download reale in corso
                cancel_event.wait(self._ritardo)
                if cancel_event.is_set():
                    from video_downloader.download.errors import JobCancelled
                    raise JobCancelled()
            comportamento = self.comportamenti.pop(0) if self.comportamenti else None
        finally:
            with self._lock:
                self.concurrenti -= 1

        if isinstance(comportamento, BaseException):
            raise comportamento
        return comportamento or ExecutionResult(files=[f"/tmp/{job.id}.mp4"], title='Titolo')


def servizio(backend=None, tmp_path=None, attempts=3, max_parallel=2, listener=None,
             dns=False):
    return DownloadService(max_parallel=max_parallel,
                           settings=EngineSettings(progress_interval=0.0),
                           backend=backend or FakeBackend(),
                           retry_policy=RetryPolicy(attempts=attempts, base_delay=0.0),
                           listener=listener,
                           dns_scope_factory=(lambda: threading.Condition()) if dns else None)


# ----------------------------------------------------------------------
# Percorso normale
# ----------------------------------------------------------------------

def test_download_completato_con_file_titolo_e_stati(tmp_path):
    listener = RecordingListener()
    backend = FakeBackend([ExecutionResult(files=['/x/filmato.mp4'], title='Filmato')])
    svc = servizio(backend, listener=listener)

    job = svc.submit(nuovo_job(tmp_path))
    job = svc.wait(job.id, timeout=10)

    assert job.state.value == 'completed'
    assert job.files == ['/x/filmato.mp4'] and job.title == 'Filmato'
    assert listener.states == ['running', 'completed']
    assert job.error is None and job.attempts == 1
    assert job.elapsed is not None and job.finished_at >= job.started_at
    svc.shutdown()


def test_la_cartella_di_destinazione_viene_creata(tmp_path):
    destinazione = tmp_path / 'una' / 'cartella' / 'nuova'
    svc = servizio()
    job = svc.wait(svc.submit(Job(url="https://example.com/v", profile=HD,
                                  save_path=str(destinazione))).id, timeout=10)
    assert destinazione.is_dir() and job.state.value == 'completed'
    svc.shutdown()


def test_percorso_non_valido_da_errore_con_rimedio(tmp_path):
    file_reale = tmp_path / 'sono_un_file.txt'
    file_reale.write_text('x', encoding='utf-8')

    svc = servizio()
    job = svc.wait(svc.submit(Job(url="https://example.com/v", profile=HD,
                                  save_path=str(file_reale / 'sottocartella'))).id,
                   timeout=10)
    assert job.state.value == 'failed'
    assert 'destinazione' in job.error.user_message.lower()
    assert job.error.hint
    svc.shutdown()


def test_il_profilo_arriva_al_backend_con_le_sue_opzioni(tmp_path):
    backend = FakeBackend()
    svc = servizio(backend)
    profilo_audio = profiles.get("Audio", "Solo Audio (MP3 320kbps High Quality)")
    svc.wait(svc.submit(Job(url="https://example.com/v", profile=profilo_audio,
                            save_path=str(tmp_path / 'o'))).id, timeout=10)

    inviati = backend.chiamate[0]['profile_opts']
    assert inviati['postprocessors'][0]['preferredcodec'] == 'mp3'
    svc.shutdown()


def test_playlist_items_e_noplaylist_passano_al_backend(tmp_path):
    backend = FakeBackend()
    svc = servizio(backend)
    job = nuovo_job(tmp_path, playlist_items='1-5', noplaylist=True)
    svc.wait(svc.submit(job).id, timeout=10)
    assert backend.chiamate[0]['profile_opts']['playlist_items'] == '1-5'
    assert backend.chiamate[0]['profile_opts']['noplaylist'] is True
    svc.shutdown()


def test_forget_terminal_libera_i_registri_dei_job_conclusi(tmp_path):
    """B11: «Svuota conclusi» deve poter liberare anche Job, Future, notifier e
    cancel-event del servizio, non solo i widget Tk: prima il core accumulava
    job terminali per tutta la vita del processo."""
    svc = servizio()
    a = svc.submit(nuovo_job(tmp_path, url='https://example.com/a'))
    b = svc.submit(nuovo_job(tmp_path, url='https://example.com/b'))
    svc.wait(a.id, timeout=10); svc.wait(b.id, timeout=10)

    assert svc.forget_terminal() == 2
    assert svc.get(a.id) is None and svc.jobs() == []

    # un job ancora attivo (in coda: max_parallel = 2, il terzo non parte) non
    # viene mai dimenticato
    c = svc.submit(nuovo_job(tmp_path, url='https://example.com/c'))
    assert svc.forget_terminal() == 0
    assert svc.get(c.id) is not None
    svc.wait(c.id, timeout=10)
    svc.shutdown()


# ----------------------------------------------------------------------
# Riprovazioni: solo sugli errori transitori
# ----------------------------------------------------------------------

def test_errore_strutturale_non_viene_ritentato(tmp_path):
    backend = FakeBackend([AuthorizationError("HTTP Error 403: Forbidden")])
    listener = RecordingListener()
    svc = servizio(backend, attempts=5, listener=listener)

    job = svc.wait(svc.submit(nuovo_job(tmp_path)).id, timeout=10)
    assert len(backend.chiamate) == 1, "il 403 strutturale non va ritentato"
    assert job.state.value == 'failed' and job.error.code == 'authorization'
    assert listener.states[-1] == 'failed'
    svc.shutdown()


def test_errore_transitorio_ritenta_fino_esaurimento(tmp_path):
    backend = FakeBackend([NetworkError("timed out"), NetworkError("timed out"),
                           NetworkError("timed out")])
    svc = servizio(backend, attempts=3)

    job = svc.wait(svc.submit(nuovo_job(tmp_path)).id, timeout=15)
    assert len(backend.chiamate) == 3 and job.attempts == 3
    assert job.state.value == 'failed' and job.error.retryable is True
    svc.shutdown()


def test_il_ritentativo_puo_andare_a_buon_fine(tmp_path):
    backend = FakeBackend([NetworkError("timed out"),
                           ExecutionResult(files=['/ok.mp4'], title='Ok')])
    svc = servizio(backend, attempts=3)
    job = svc.wait(svc.submit(nuovo_job(tmp_path)).id, timeout=15)
    assert job.state.value == 'completed' and len(backend.chiamate) == 2
    svc.shutdown()


# ----------------------------------------------------------------------
# Cookie: catena di varianti
# ----------------------------------------------------------------------

def test_cookie_negati_si_riprova_senza_cookie(tmp_path):
    backend = FakeBackend([CookieUnavailableError("Could not copy Chrome cookie database"),
                           ExecutionResult(files=['/senza_cookie.mp4'], title='Ok')])
    svc = servizio(backend)

    job = svc.wait(svc.submit(nuovo_job(tmp_path, browser='chrome')).id, timeout=10)
    assert job.state.value == 'completed'
    assert backend.chiamate[0]['cookie_opts'] == {'cookiesfrombrowser': ('chrome',)}
    assert backend.chiamate[1]['cookie_opts'] == {}
    svc.shutdown()


def test_senza_browser_una_sola_variante(tmp_path):
    backend = FakeBackend([CookieUnavailableError("keyring non disponibile")])
    svc = servizio(backend, attempts=1)
    job = svc.wait(svc.submit(nuovo_job(tmp_path)).id, timeout=10)
    assert len(backend.chiamate) == 1 and job.state.value == 'failed'
    svc.shutdown()


def test_cookie_variants_in_ordine_di_tentativo():
    assert cookie_variants(None) == [{}]
    assert cookie_variants('firefox') == [{'cookiesfrombrowser': ('firefox',)}, {}]


def test_la_variante_senza_cookie_ha_il_budget_pieno(tmp_path):
    """Regressione: il contatore dei tentativi era condiviso tra le varianti, così
    dopo i fallimenti con cookie la variante senza cookie partiva a budget esaurito
    e il job falliva senza aver davvero riprovato pulito."""
    backend = FakeBackend([CookieUnavailableError("cookie bloccati"),
                           NetworkError("timed out"),
                           NetworkError("timed out"),
                           ExecutionResult(files=['/ok.mp4'], title='Ok')])
    svc = servizio(backend, attempts=3)

    job = svc.wait(svc.submit(nuovo_job(tmp_path, browser='chrome')).id, timeout=15)
    assert job.state.value == 'completed'
    assert [c['cookie_opts'] for c in backend.chiamate] == [
        {'cookiesfrombrowser': ('chrome',)}, {}, {}, {}]
    assert job.attempts == 3
    svc.shutdown()


# ----------------------------------------------------------------------
# Annullamento cooperativo
# ----------------------------------------------------------------------

def test_annullare_un_job_in_esecuzione_lo_chiude_comme_annullato(tmp_path):
    backend = FakeBackend(ritardo=5.0)
    listener = RecordingListener()
    svc = servizio(backend, max_parallel=2, listener=listener)

    job = svc.submit(nuovo_job(tmp_path))
    assert backend.iniziato.wait(5), "il backend non ha mai iniziato il trasferimento"

    assert svc.cancel(job.id) is True
    job = svc.wait(job.id, timeout=15)
    assert job.state.value == 'cancelled'
    assert listener.states[-1] == 'cancelled'
    assert len(backend.chiamate) == 1         # nessun nuovo tentativo dopo il cancel
    svc.shutdown()


def test_stato_running_non_garantisce_il_trasferimento_inizio(tmp_path):
    """Finestra tra 'running' e la chiamata al backend: annullare qui deve chiudere
    come ANNULLATO senza aver tocco la rete. E' il motivo per cui i test di
    annullamento si sincronizzano su `backend.iniziato`."""
    class RitardaTutto(FakeBackend):
        def execute(self, url, **kw):
            time.sleep(0.4)              # amplia la finestra critica
            return super().execute(url, **kw)

    backend = RitardaTutto(ritardo=5.0)
    svc = servizio(backend, max_parallel=1)
    job = svc.submit(nuovo_job(tmp_path))

    for _ in range(400):
        if svc.get(job.id).state.value == 'running':
            break
        time.sleep(0.005)
    assert svc.cancel(job.id) is True

    conclusso = svc.wait(job.id, timeout=15)
    assert conclusso.state.value == 'cancelled'
    assert len(backend.chiamate) == 0
    svc.shutdown(wait=False)


def test_annullare_un_job_in_coda_non_lo_esegue_proprio(tmp_path):
    blocco = FakeBackend([ExecutionResult()], ritardo=3.0)

    class Inoltrato:
        """Proxy del backend con la stessa firma, per contare le esecuzioni."""
        def execute(self, url, **kw):
            return blocco.execute(url, **kw)

    svc = DownloadService(max_parallel=1, settings=EngineSettings(progress_interval=0.0),
                          backend=Inoltrato(), retry_policy=RetryPolicy(attempts=1))
    # Il primo job occupa l'unico worker: il secondo resta davvero in coda
    svc.submit(Job(url="https://example.com/1", profile=HD, save_path=str(tmp_path)))
    secondo = svc.submit(Job(url="https://example.com/2", profile=HD, save_path=str(tmp_path)))

    assert svc.cancel(secondo.id) is True
    svc.wait(secondo.id, timeout=10)
    assert svc.get(secondo.id).state.value == 'cancelled'
    assert len(blocco.chiamate) <= 1, "il job annullato in coda non deve essere eseguito"
    svc.shutdown(wait=False)


def test_annullare_job_inesistente_o_concluso_ritorna_false(tmp_path):
    svc = servizio()
    assert svc.cancel('id-che-non-esiste') is False
    job = svc.wait(svc.submit(nuovo_job(tmp_path)).id, timeout=10)
    assert svc.cancel(job.id) is False
    svc.shutdown()


def test_spegnere_senza_attendere_annulla_quello_che_gira(tmp_path):
    backend = FakeBackend(ritardo=5.0)
    svc = servizio(backend, max_parallel=1)
    svc.submit(nuovo_job(tmp_path))
    assert backend.iniziato.wait(5)

    t0 = time.monotonic()
    svc.shutdown(wait=False)
    assert time.monotonic() - t0 < 3.0, "shutdown non deve bloccare sui job attivi"
    assert svc.is_shutdown is True


def test_dopo_shutdown_sottoporre_e_ignorato(tmp_path):
    svc = servizio()
    svc.shutdown()
    with pytest.raises(RuntimeError):
        svc.submit(nuovo_job(tmp_path))


# ----------------------------------------------------------------------
# Concorrenza e osservabilita
# ----------------------------------------------------------------------

def test_il_limite_di_parallelismo_e_rispettato(tmp_path):
    backend = FakeBackend(ritardo=0.25)
    svc = servizio(backend, max_parallel=2)

    jobs = [svc.submit(nuovo_job(tmp_path, url=f"https://example.com/{i}")) for i in range(6)]
    for j in jobs:
        svc.wait(j.id, timeout=30)

    assert backend.picco <= 2, f"picco {backend.picco} oltre il limite"
    assert all(svc.get(j.id).state.value == 'completed' for j in jobs)
    svc.shutdown()


def test_in_coda_i_job_risultano_visibili_prima_di_partire(tmp_path):
    backend = FakeBackend(ritardo=1.0)
    svc = servizio(backend, max_parallel=1)
    bloccante = svc.submit(nuovo_job(tmp_path, url='https://example.com/lento'))
    in_coda = svc.submit(nuovo_job(tmp_path, url='https://example.com/coda'))

    time.sleep(0.2)
    assert svc.get(bloccante.id).state.value == 'running'
    assert svc.get(in_coda.id).state.value == 'queued'
    assert len(svc.jobs()) == 2
    svc.shutdown(wait=False)


def test_stesso_url_due_volte_non_viene_accettato(tmp_path):
    """Due writer concorrenti sullo stesso file .part collidevano sul rinomina finale
    su Windows (WinError 32): il secondo invio viene rifiutato invece di sprecare banda."""
    svc = servizio(FakeBackend(ritardo=1.0), max_parallel=2)
    job = svc.submit(nuovo_job(tmp_path))

    with pytest.raises(ValueError) as e:
        svc.submit(nuovo_job(tmp_path))                       # stesso URL, stessa cartella
    assert 'già in coda' in str(e.value).lower() or 'gia in coda' in str(e.value).lower()

    # stesso URL ma cartella diversa -> legittimo
    altro = svc.submit(Job(url=job.url, profile=HD, save_path=str(tmp_path / 'diversa')))
    assert svc.get(altro.id) is not None
    svc.shutdown(wait=False)


def test_dopo_la_conclusione_lo_stesso_url_puo_essere_rilanciato(tmp_path):
    svc = servizio()
    primo = svc.wait(svc.submit(nuovo_job(tmp_path)).id, timeout=10)
    assert primo.state.value == 'completed'
    secondo = svc.wait(svc.submit(nuovo_job(tmp_path)).id, timeout=10)
    assert secondo.state.value == 'completed' and secondo.id != primo.id
    svc.shutdown()


def test_wait_su_job_sconosciuto_solleva_keyerror():
    svc = servizio()
    with pytest.raises(KeyError):
        svc.wait('nessuno')
    svc.shutdown()


# ----------------------------------------------------------------------
# B5 — race sull'assegnazione della future: il worker poteva partire (e
# concludersi) prima che `_futures[job.id]` fosse popolato; `cancel()` e
# `wait()` non la trovavano e rinunciavano a qualunque azione sul lavoro.
# ----------------------------------------------------------------------

def test_la_future_e_gia_presente_appena_submit_ritorna(tmp_path):
    """Invariante: dopo `submit` la future deve essere gia' registrata."""
    svc = servizio(FakeBackend(ritardo=5.0), max_parallel=1)
    try:
        job = svc.submit(nuovo_job(tmp_path))
        assert job.id in svc._futures
    finally:
        svc.shutdown(wait=False)


def test_cancel_immediato_dopo_submit_non_lascia_il_job_in_coda(tmp_path):
    """La finestra della race e' di microsecondi: submit+cancel ripetuti da un
    thread diverso devono portare il job a uno stato terminale sempre, mai
    lasciarlo `QUEUED` per sempre."""
    for i in range(25):
        svc = servizio(FakeBackend(ritardo=0.2), max_parallel=1)
        try:
            job = svc.submit(nuovo_job(tmp_path, url=f'https://example.com/gara-{i}'))
            svc.cancel(job.id)
            conclusso = svc.wait(job.id, timeout=10)
            assert conclusso.state.terminal, f"giro {i}: job fermo a {conclusso.state}"
        finally:
            svc.shutdown(wait=False)


def test_dls_scope_iniettato_quando_richiesto(tmp_path):
    assert servizio(dns=True).dns_scope_enabled is True
    assert servizio(dns=False).dns_scope_enabled is False


# ----------------------------------------------------------------------
# Opzioni del motore (anti-403)
# ----------------------------------------------------------------------

def base_settings(**kw):
    return EngineSettings(allow_remote_ejs=False, **kw)


def test_js_runtimes_omesso_se_nessuno_trovato_non_per_cancellare_il_default(monkeypatch):
    monkeypatch.setattr('video_downloader.download.engine.shutil.which', lambda p: None)
    monkeypatch.setattr('video_downloader.download.engine.ejs_package_available', lambda: True)
    assert 'js_runtimes' not in build_engine_opts(base_settings())


def test_js_runtimes_passano_al_motore(monkeypatch):
    monkeypatch.setattr('video_downloader.download.engine.shutil.which', lambda p: r'C:\n\node.exe')
    monkeypatch.setattr('video_downloader.download.engine.ejs_package_available', lambda: True)
    assert build_engine_opts(base_settings())['js_runtimes'] == {
        'deno': {'path': r'C:\n\node.exe'}, 'node': {'path': r'C:\n\node.exe'},
        'bun': {'path': r'C:\n\node.exe'}, 'quickjs': {'path': r'C:\n\node.exe'}}


def test_runtime_disattivato_esplicitamente_passa_dict_vuoto(monkeypatch):
    monkeypatch.setattr('video_downloader.download.engine.shutil.which', lambda p: '/usr/bin/deno')
    monkeypatch.setattr('video_downloader.download.engine.ejs_package_available', lambda: True)
    assert build_engine_opts(base_settings(js_runtime='none'))['js_runtimes'] == {}


def test_componenti_remoti_solo_se_servono_e_permessi(monkeypatch):
    monkeypatch.setattr('video_downloader.download.engine.shutil.which', lambda p: '/usr/bin/deno')
    monkeypatch.setattr('video_downloader.download.engine.ejs_package_available', lambda: False)

    permessi = EngineSettings(allow_remote_ejs=True)
    assert build_engine_opts(permessi)['remote_components'] == {'ejs:github'}
    assert 'remote_components' not in build_engine_opts(base_settings())  # vietati


def test_tls_verificato_per_default(monkeypatch):
    monkeypatch.setattr('video_downloader.download.engine.ejs_package_available', lambda: True)
    assert build_engine_opts(base_settings())['nocheckcertificate'] is False
    assert build_engine_opts(base_settings(verify_tls=False))['nocheckcertificate'] is True


def test_archive_e_timeout_socket_finiscono_nelle_opzioni(monkeypatch):
    monkeypatch.setattr('video_downloader.download.engine.ejs_package_available', lambda: True)
    opts = build_engine_opts(base_settings(download_archive='già.txt', socket_timeout=12.5))
    assert opts['download_archive'] == 'già.txt' and opts['socket_timeout'] == 12.5


def test_runtime_path_puo_indicare_la_cartella_del_binario(monkeypatch, tmp_path):
    """`YOUTUBE_JS_RUNTIME_PATH` documenta anche la cartella di installazione:
    il binario va cercato al suo interno, non passato a `which` come se fosse
    l'eseguibile."""
    cartella = tmp_path / 'node'
    cartella.mkdir()
    visto = {}

    def finto_which(percorso):
        visto['percorso'] = percorso
        return str(cartella / 'node.exe')

    monkeypatch.setattr('video_downloader.download.engine.shutil.which', finto_which)
    trovati = detect_js_runtimes(EngineSettings(js_runtime='node',
                                                js_runtime_path=str(cartella)))
    assert trovati == {'node': {'path': str(cartella / 'node.exe')}}
    assert visto['percorso'] == str(cartella / 'node')


def test_diagnose_elenco_avvisi_senza_rete(monkeypatch):
    from video_downloader.download.engine import diagnose
    monkeypatch.setattr('video_downloader.download.engine.shutil.which', lambda p: None)
    monkeypatch.setattr('video_downloader.download.engine.ejs_package_available', lambda: False)

    avvisi = ' '.join(diagnose(base_settings()))
    assert '403' in avvisi and 'yt-dlp-ejs' in avvisi

    monkeypatch.setattr('video_downloader.download.engine.shutil.which', lambda p: '/usr/bin/deno')
    monkeypatch.setattr('video_downloader.download.engine.ejs_package_available', lambda: True)
    assert diagnose(base_settings()) == []


# ----------------------------------------------------------------------
# Naming dell'output (nessuna mutazione di params a job avviato)
# ----------------------------------------------------------------------

def test_naming_sceglie_il_template_per_la_singola_entry():
    naming = OutputNaming('/video')
    assert naming.template_for({'title': 'v'}) == '/video/%(title)s.%(ext)s'
    assert '%(playlist_index)s' in naming.template_for({'playlist_index': 3})
    assert '%(playlist_title)s' in naming.template_for({'playlist_id': 'PL1'})


def test_adapter_non_rompe_i_percorsi_interni_di_yt_dlp():
    """Regressione del bug trovato nel test funzionale: un override di `outtmpl` in
    `prepare_filename` fa scattare 'outtmpl and dir_type are mutually exclusive' perche'
    yt-dlp chiama prepare_filename anche con dir_type='temp' (file .part) e
    'pl_infojson'. L'adapter deve quindi limitarsi agli hook."""
    from video_downloader.download.engine import DownloaderAdapter

    naming = OutputNaming('/video')
    adapter = DownloaderAdapter({'quiet': True, 'no_warnings': True,
                                 'outtmpl': {'default': naming.single}},
                                notifier=ThrottledNotifier(NullListener()), job=None,
                                cancel_event=threading.Event(), files=[])
    try:
        info = {'title': 'Filmato', 'ext': 'mp4', 'id': 'abc'}
        finale = adapter.prepare_filename(info)
        temporaneo = adapter.prepare_filename(dict(info), 'temp')
    finally:
        adapter.close()

    assert finale.replace('\\', '/').endswith('/video/Filmato.mp4')
    # 'temp' risolve allo stesso template base: lo suffisso '.part' lo aggiunge il
    # downloader in scrittura. Qui cio' che importa e' che il percorso interno sia
    # calcolabile senza sollevare l'errore di mutua esclusione.
    assert temporaneo.endswith('Filmato.mp4')


def test_backend_applica_il_template_dopo_lestrrazione(monkeypatch, tmp_path):
    """Video singolo -> file nella cartella; entry di playlist -> sottocartella.
    La decisione avviene sul risultato dell'estrazione (una sola richiesta)."""
    usa_adapter_finta(monkeypatch, info={'title': 'Ep1', 'ext': 'mp4',
                                         'playlist_title': 'Serie', 'playlist_index': 1})
    YtdlpBackend().execute('https://example.com/v', profile_opts={},
                           settings=base_settings(), cookie_opts={},
                           naming=OutputNaming(str(tmp_path)),
                           notifier=ThrottledNotifier(NullListener()),
                           job=None, cancel_event=threading.Event())

    applicato = AdapterFinta.istanza.params['outtmpl']['default']
    assert '%(playlist_title)s' in applicato and '%(playlist_index)s' in applicato

    usa_adapter_finta(monkeypatch, info={'title': 'Solo video', 'ext': 'mp4'})
    YtdlpBackend().execute('https://example.com/v', profile_opts={},
                           settings=base_settings(), cookie_opts={},
                           naming=OutputNaming(str(tmp_path)),
                           notifier=ThrottledNotifier(NullListener()),
                           job=None, cancel_event=threading.Event())
    assert AdapterFinta.istanza.params['outtmpl']['default'] == \
        OutputNaming(str(tmp_path)).single


# ----------------------------------------------------------------------
# Ponte degli hook: progresso, file, annullamento
# ----------------------------------------------------------------------

def test_bridge_raccoglie_file_e_interrombe_su_cancel(tmp_path):
    from video_downloader.download.engine import _ProgressBridge

    listener = RecordingListener()
    notifier = ThrottledNotifier(listener, min_interval=0.0)
    cancel, files = threading.Event(), []
    bridge = _ProgressBridge(notifier, None, cancel, files)

    bridge({'status': 'downloading', 'downloaded_bytes': 1, 'total_bytes': 2,
            '_percent_str': '50%'})
    assert listener.progress == ['50%']

    bridge({'status': 'finished', 'filename': '/x/parte.mp4'})
    assert files == ['/x/parte.mp4'] and listener.progress[-1] == '100%'

    # L'annullamento deve uscire come DownloadCancelled: e' il segnale che yt-dlp
    # riconosce per fermarsi in modo pulito (il servizio poi lo traduce)
    cancel.set()
    with pytest.raises(DownloadCancelled):
        bridge({'status': 'downloading'})


def test_il_postprocessor_emette_processing_una_sola_volta(tmp_path):
    """`PROCESSING` era referenziato solo dalla GUI: il servizio non lo emetteva mai
    e l'animazione di merge restava codice morto. Ora nasce dal primo 'started' dei
    post-processori (FFmpeg) ed è idempotente sui successivi."""
    from video_downloader.download.engine import _ProgressBridge

    listener = RecordingListener()
    notifier = ThrottledNotifier(listener, min_interval=0.0)
    job = Job(url='https://example.com/v', profile=HD, save_path=str(tmp_path / 'o'))
    job.state = JobState.RUNNING
    bridge = _ProgressBridge(notifier, job, threading.Event(), [])

    bridge.on_postprocessor({'status': 'started', 'postprocessor': 'Merger'})
    bridge.on_postprocessor({'status': 'started', 'postprocessor': 'FFmpegExtractAudio'})
    bridge.on_postprocessor({'status': 'finished', 'postprocessor': 'Merger'})

    assert listener.states == ['processing']
    assert job.state is JobState.PROCESSING


def test_l_adapter_collega_gli_hook_dei_postprocessor():
    from video_downloader.download.engine import DownloaderAdapter

    adapter = DownloaderAdapter({'quiet': True, 'no_warnings': True},
                                notifier=ThrottledNotifier(NullListener()), job=None,
                                cancel_event=threading.Event(), files=[])
    try:
        assert len(adapter.params['postprocessor_hooks']) == 1
    finally:
        adapter.close()


def test_la_chiusura_riporta_lo_stato_precedente_reale(tmp_path):
    """Dopo PROCESSING la transizione finale deve dichiarare `processing` come
    precedente: il vecchio `da=RUNNING` fisso mentiva al listener."""
    class ListenerCoppie:
        def __init__(self):
            self.states = []

        def on_state(self, job, previous, current):
            self.states.append((previous.value, current.value))

    class BackendCheElabora:
        def execute(self, url, *, profile_opts, settings, cookie_opts, naming,
                    notifier, job, cancel_event):
            job.state = JobState.PROCESSING
            notifier.state(job, JobState.RUNNING, JobState.PROCESSING)
            return ExecutionResult(files=['/merge.mp4'], title='M')

    listener = ListenerCoppie()
    svc = servizio(BackendCheElabora(), listener=listener)
    job = svc.wait(svc.submit(nuovo_job(tmp_path)).id, timeout=10)

    assert job.state.value == 'completed'
    assert listener.states == [('queued', 'running'), ('running', 'processing'),
                               ('processing', 'completed')]
    svc.shutdown()


# ----------------------------------------------------------------------
# Job: transizioni di stato protette da lock (scritte da servizio e hook)
# ----------------------------------------------------------------------

def test_job_set_state_restituisce_il_precedente(tmp_path):
    job = nuovo_job(tmp_path)
    assert job.set_state(JobState.RUNNING) is JobState.QUEUED
    assert job.state is JobState.RUNNING


def test_job_set_state_only_if_vale_come_cas(tmp_path):
    """PROCESSING si applica solo partendo da RUNNING: idempotente sui
    post-processori successivi, inerte su un job gia' terminato."""
    job = nuovo_job(tmp_path)
    job.set_state(JobState.RUNNING)
    assert job.set_state(JobState.PROCESSING, only_if=JobState.RUNNING) is JobState.RUNNING
    assert job.set_state(JobState.PROCESSING, only_if=JobState.RUNNING) is None
    job.close_state(JobState.COMPLETED)
    assert job.set_state(JobState.RUNNING, only_if=JobState.QUEUED) is None
    assert job.state is JobState.COMPLETED


def test_job_close_state_idempotente(tmp_path):
    """Un doppio close non deve resuscitare il job ne' mentire al listener."""
    job = nuovo_job(tmp_path)
    job.set_state(JobState.RUNNING)
    job.set_state(JobState.PROCESSING)
    transitato, precedente = job.close_state(JobState.COMPLETED)
    assert transitato and precedente is JobState.PROCESSING
    transitato, precedente = job.close_state(JobState.FAILED)
    assert not transitato and precedente is JobState.COMPLETED
    assert job.state is JobState.COMPLETED


# ----------------------------------------------------------------------
# YtdlpBackend con adapter finto: orchestrazione e traduzione errori
# ----------------------------------------------------------------------

class AdapterFinta:
    """Sostituisce `DownloaderAdapter`: contesto + estrazione/processore pilotabili."""
    istanza = None

    def __init__(self, params, **kw):
        # copia come fa yt-dlp: i params sono un dizionario leggibile/modificabile
        self.params = dict(params)
        self.kw = kw
        AdapterFinta.istanza = self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        return getattr(self, '_info', {'title': 'Titolo Prova'})

    def process_ie_result(self, info, download=True):
        if getattr(self, '_solleva', None):
            raise self._solleva


DEFAULT_INFO = {'title': 'Titolo Prova',
                'requested_downloads': [{'filepath': '/fine/filmato.mp3'}]}


def usa_adapter_finta(monkeypatch, *, info=DEFAULT_INFO, solleva=None):
    monkeypatch.setattr('video_downloader.download.engine.DownloaderAdapter', AdapterFinta)
    AdapterFinta._info = info
    AdapterFinta._solleva = solleva


def test_backend_restituisce_i_percorsi_finali_di_yt_dlp(monkeypatch, tmp_path):
    usa_adapter_finta(monkeypatch)
    notifier = ThrottledNotifier(RecordingListener(), min_interval=0.0)

    risultato = YtdlpBackend().execute('https://example.com/v', profile_opts={},
                                       settings=base_settings(), cookie_opts={},
                                       naming=OutputNaming('/v'), notifier=notifier,
                                       job=None, cancel_event=threading.Event())
    assert risultato.files == ['/fine/filmato.mp3'] and risultato.title == 'Titolo Prova'


def test_il_backend_raccoglie_i_percorsi_finali_dei_voci_di_playlist(monkeypatch, tmp_path):
    """B6: il dizionario di una playlist NON ha `requested_downloads` (yt-dlp lo
    popola dentro la singola entry): il vecchio codice ripiegava sui file raccolti
    dagli hook di progresso, che sono gli INTERMEDI dei singoli stream
    (`.f140.m4a`, `.f251.webm`), non i finali dopo merge/estratto audio."""
    usa_adapter_finta(monkeypatch, info={
        'title': 'Serie',
        'entries': [
            {'title': 'Ep1', 'requested_downloads': [{'filepath': '/fine/ep1.mp4'}]},
            {'title': 'Ep2', 'requested_downloads': [{'filepath': '/fine/ep2.mp3'}]},
        ]})

    def raccogli_intermedi(self, info, download=True):
        self.kw['files'].extend(['/x/ep1.f140.m4a', '/x/ep2.f251.webm'])

    monkeypatch.setattr(AdapterFinta, 'process_ie_result', raccogli_intermedi)
    risultato = YtdlpBackend().execute('https://example.com/playlist', profile_opts={},
                                       settings=base_settings(), cookie_opts={},
                                       naming=OutputNaming('/v'),
                                       notifier=ThrottledNotifier(NullListener()),
                                       job=None, cancel_event=threading.Event())
    assert risultato.files == ['/fine/ep1.mp4', '/fine/ep2.mp3']
    assert risultato.title == 'Serie'


def test_playlist_senza_requested_downloads_ripiega_sui_file_degli_hook(monkeypatch, tmp_path):
    """Il fallback sui file degli hook resta per le entry senza percorsi finali
    (estrazione parziale): meglio un'informazione approssimativa di nessuna."""
    usa_adapter_finta(monkeypatch, info={'title': 'Serie', 'entries': [{'title': 'Ep1'}]})

    def raccogli(self, info, download=True):
        self.kw['files'].append('/x/ep1.f140.m4a')

    monkeypatch.setattr(AdapterFinta, 'process_ie_result', raccogli)
    risultato = YtdlpBackend().execute('https://example.com/playlist', profile_opts={},
                                       settings=base_settings(), cookie_opts={},
                                       naming=OutputNaming('/v'),
                                       notifier=ThrottledNotifier(NullListener()),
                                       job=None, cancel_event=threading.Event())
    assert risultato.files == ['/x/ep1.f140.m4a']


def test_backend_usa_i_file_degli_hook_se_manca_requested_downloads(monkeypatch):
    usa_adapter_finta(monkeypatch, info={'title': 't'})

    def finto_process(self, info, download=True):
        self.kw['files'].append('/hook/parte.mp4')

    monkeypatch.setattr(AdapterFinta, 'process_ie_result', finto_process)
    risultato = YtdlpBackend().execute('https://example.com/v', profile_opts={},
                                       settings=base_settings(), cookie_opts={},
                                       naming=OutputNaming('/v'),
                                       notifier=ThrottledNotifier(NullListener()),
                                       job=None, cancel_event=threading.Event())
    assert risultato.files == ['/hook/parte.mp4']


def test_backend_traduce_gli_errori_di_yt_dlp(monkeypatch):
    usa_adapter_finta(monkeypatch,
                      solleva=RuntimeError('ERROR: unable to download video data: '
                                           'HTTP Error 403: Forbidden'))
    with pytest.raises(AuthorizationError) as e:
        YtdlpBackend().execute('https://example.com/v', profile_opts={},
                               settings=base_settings(), cookie_opts={},
                               naming=OutputNaming('/v'),
                               notifier=ThrottledNotifier(NullListener()),
                               job=None, cancel_event=threading.Event())
    assert e.value.code == 'authorization'


def test_backend_interrompe_se_il_cancel_arriva_dopo_lestrazione(monkeypatch):
    usa_adapter_finta(monkeypatch)
    cancel = threading.Event()
    cancel.set()

    from video_downloader.download.errors import JobCancelled
    with pytest.raises(JobCancelled):
        YtdlpBackend().execute('https://example.com/v', profile_opts={},
                               settings=base_settings(), cookie_opts={},
                               naming=OutputNaming('/v'),
                               notifier=ThrottledNotifier(NullListener()),
                               job=None, cancel_event=cancel)


def test_backend_se_non_c_e_nulla_da_scrivere_e_un_errore_tipizzato(monkeypatch):
    from video_downloader.download.errors import DownloadError
    usa_adapter_finta(monkeypatch, info=None)
    with pytest.raises(DownloadError) as e:
        YtdlpBackend().execute('https://example.com/v', profile_opts={},
                               settings=base_settings(), cookie_opts={},
                               naming=OutputNaming('/v'),
                               notifier=ThrottledNotifier(NullListener()),
                               job=None, cancel_event=threading.Event())
    assert 'estrazione' in e.value.details.lower()
