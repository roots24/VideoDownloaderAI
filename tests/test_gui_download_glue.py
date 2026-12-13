"""Test del collante tra interfaccia e core: `JobRowListener` (GUI) e
`DownloadService.from_config`.

Nessuna finestra viene aperta: `video_downloader/app.py` importa customtkinter ma i
suoi componenti istanziano widget solo quando la finestra e' creata, quindi qui si
usa la sola classe dell'ascoltatore con una riga finta.
"""
import subprocess
import sys
import types

import pytest

from video_downloader import config
from video_downloader.download import DownloadService, profiles
from video_downloader.download.errors import AuthorizationError
from video_downloader.app import JobRowListener


class FakeRow:
    """Finta DownloadJobRow: `.after()` esegue subito (senza Tk)."""

    def __init__(self):
        self.lbl_name = types.SimpleNamespace(text='Inizializzazione...')
        self.progress = []
        self.statuses = []
        self.merge = 0

    def after(self, delay, fn):
        fn()

    def update_progress(self, percent, text):
        self.progress.append((percent, text))

    def start_merge_animation(self):
        self.merge += 1

    def set_final_status(self, text, color):
        self.statuses.append((text, color))


# ----------------------------------------------------------------------
# JobRowListener: eventi del core -> riga della coda
# ----------------------------------------------------------------------

def test_il_titolo_arriva_troncato_sulla_riga():
    row = FakeRow()
    JobRowListener(row).on_title(None, 'U' * 90)
    assert row.lbl_name.text.startswith('U' * 40) and row.lbl_name.text.endswith('...')
    # B12: i puntini di sospensione solo con troncamento reale, non sempre
    corta = FakeRow()
    JobRowListener(corta).on_title(None, 'Titolo breve')
    assert corta.lbl_name.text == 'Titolo breve'


def test_progresso_e_fase_di_merge():
    from video_downloader.download import JobState, ProgressSnapshot

    row = FakeRow()
    listener = JobRowListener(row)
    listener.on_progress(None, ProgressSnapshot(ratio=0.5, text='50%', speed='2MiB/s'))
    assert row.progress[-1] == (0.5, '50% | 2MiB/s')

    listener.on_state(None, JobState.RUNNING, JobState.PROCESSING)
    assert row.merge == 1


@pytest.mark.parametrize('stato, parola, colore', [
    ('COMPLETED', 'Completato', 'green'),
    ('CANCELLED', 'Annullato', '#e67e22'),
])
def test_esiti_finali_senza_errore(stato, parola, colore):
    from video_downloader.download import JobState

    row = FakeRow()
    JobRowListener(row).on_state(None, JobState.RUNNING, JobState[stato])
    testo, colore_riga = row.statuses[-1]
    assert parola in testo and colore_riga == colore


def test_esito_fallito_mostra_errore_tipizzato_e_rimedio():
    from video_downloader.download import Job, JobState

    row = FakeRow()
    job = Job(url='https://x/v', profile=profiles.default_for('Risoluzione'),
              save_path='/tmp/x')
    job.error = AuthorizationError('HTTP Error 403: Forbidden')

    JobRowListener(row).on_state(job, JobState.RUNNING, JobState.FAILED)
    testo, colore = row.statuses[-1]
    assert colore == 'red' and 'Errore' in testo and '403' in testo
    assert len(testo) <= 420


def test_riga_distrutta_non_propaga_leccezione():
    """Finestra chiusa mentre un worker notifica: va inghiottita."""
    class RigaMorta:
        def after(self, delay, fn):
            raise RuntimeError('window destroyed')

    JobRowListener(RigaMorta()).on_title(None, 'Titolo')


# ----------------------------------------------------------------------
# DownloadService.from_config: composizione da config.py
# ----------------------------------------------------------------------

def test_il_servizio_legge_parallelita_e_retry_da_config(monkeypatch):
    monkeypatch.setattr(config, 'DOWNLOADER_MAX_PARALLEL', 5)
    monkeypatch.setattr(config, 'DOWNLOADER_RETRY_ATTEMPTS', 7)
    monkeypatch.setattr(config, 'DOWNLOAD_GOOGLE_DNS_ENABLED', False)

    svc = DownloadService.from_config(config)
    try:
        assert svc.max_parallel == 5
        assert svc._retry.attempts == 7
        assert svc.dns_scope_enabled is False
    finally:
        svc.shutdown(wait=False)


def test_lo_scope_dns_e_ammesso_solo_se_il_flag_e_attivo(monkeypatch):
    sentinella = lambda: None

    monkeypatch.setattr(config, 'DOWNLOAD_GOOGLE_DNS_ENABLED', True)
    assert DownloadService.from_config(config, dns_scope_factory=sentinella)         .dns_scope_enabled is True

    monkeypatch.setattr(config, 'DOWNLOAD_GOOGLE_DNS_ENABLED', False)
    assert DownloadService.from_config(config, dns_scope_factory=sentinella)         .dns_scope_enabled is False


def test_le_impostazioni_del_motore_arrivano_da_config(monkeypatch):
    monkeypatch.setattr(config, 'YOUTUBE_JS_RUNTIME', 'node')
    monkeypatch.setattr(config, 'DOWNLOAD_NO_CHECK_CERTIFICATE', True)

    svc = DownloadService.from_config(config)
    try:
        assert svc._settings.js_runtime == 'node'
        assert svc._settings.verify_tls is False      # flag capovolto: verifica disattiva
    finally:
        svc.shutdown(wait=False)


def test_la_gui_espone_il_servizio_e_non_piu_il_semaforo():
    """Struttura della finestra dopo la riprogettazione."""
    from video_downloader import app as v

    assert hasattr(v.YoutubeDownloaderGUI, 'service')
    assert hasattr(v.YoutubeDownloaderGUI, 'annulla_job')
    assert not hasattr(v, '_DOWNLOAD_SEMAPHORE')
    assert not hasattr(v, 'run_download_process')


def test_i_moduli_storici_del_download_non_esistono_piu():
    """`downloader_logic`/`downloader_config` sono stati rimossi: niente import fantasma."""
    for nome in ('downloader_logic', 'downloader_config'):
        with pytest.raises(ModuleNotFoundError):
            __import__(nome)


def test_il_pacchetto_download_non_dipende_da_tk():
    """Vincolo di architettura: il core deve restare utilizzabile senza GUI."""
    esito = subprocess.run([sys.executable, '-c',
                            "import sys, video_downloader.download; print('tk' if any("
                            "m.startswith(('tkinter','customtkinter')) for m in sys.modules)"
                            " else 'pulito')"],
                           capture_output=True, text=True, cwd='.')
    assert 'pulito' in esito.stdout, esito.stdout + esito.stderr


# ----------------------------------------------------------------------
# Interruttore "DNS Google" della GUI
# ----------------------------------------------------------------------

def test_il_toggle_dns_salva_la_scelta_e_aggiorna_la_costante(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'user_settings_path', lambda: str(tmp_path / 'user_settings.json'))
    monkeypatch.setattr(config, 'DOWNLOAD_GOOGLE_DNS_ENABLED', False)

    assert config.set_google_dns_enabled(True) is True
    assert config.DOWNLOAD_GOOGLE_DNS_ENABLED is True
    assert config.load_user_settings() == {'google_dns_enabled': True}

    assert config.set_google_dns_enabled(False) is True
    assert config.load_user_settings() == {'google_dns_enabled': False}


def test_il_toggle_dns_conserva_le_altre_preferenze(monkeypatch, tmp_path):
    percorso = tmp_path / 'user_settings.json'
    percorso.write_text('{"altra": 1}', encoding='utf-8')
    monkeypatch.setattr(config, 'user_settings_path', lambda: str(percorso))
    monkeypatch.setattr(config, 'DOWNLOAD_GOOGLE_DNS_ENABLED', False)

    config.set_google_dns_enabled(True)
    assert config.load_user_settings() == {'altra': 1, 'google_dns_enabled': True}


def test_preferenze_illeggibili_non_rompono_lavvio(monkeypatch, tmp_path):
    percorso = tmp_path / 'user_settings.json'
    percorso.write_text('{ non e json', encoding='utf-8')
    monkeypatch.setattr(config, 'user_settings_path', lambda: str(percorso))
    monkeypatch.setattr(config, 'DOWNLOAD_GOOGLE_DNS_ENABLED', False)

    assert config.load_user_settings() == {}
    assert config.set_google_dns_enabled(True) is True      # sovrascrive il file rotto


def test_salvataggio_impossibile_ritorna_false(monkeypatch, tmp_path):
    """Cartella non scrivibile: la GUI avvisa che la scelta vale solo per la sessione."""
    monkeypatch.setattr(config, 'user_settings_path', lambda: str(tmp_path))   # e' una cartella

    assert config.save_user_setting('google_dns_enabled', True) is False


def test_lo_scope_dns_si_cambia_anche_dopo_la_creazione_del_servizio():
    sentinella = lambda: None
    svc = DownloadService(max_parallel=1)
    try:
        assert svc.dns_scope_enabled is False
        svc.set_dns_scope_factory(sentinella)
        assert svc.dns_scope_enabled is True
        svc.set_dns_scope_factory(None)
        assert svc.dns_scope_enabled is False
    finally:
        svc.shutdown(wait=False)


def _start_senza_tk(monkeypatch, noplaylist, ordine=None):
    """Esegue `start_download` su una finestra finta (nessun Tk): intercetta il
    `Job` arrivato al servizio e la riga creata. Restituisce (finestra, servizio,
    riga)."""
    from video_downloader import app as v

    class ServizioCheRegistra:
        def __init__(self):
            self.sottoposti = []

        def submit(self, job, listener):
            if ordine is not None:
                ordine.append('SUBMIT')
            self.sottoposti.append(job)
            return job

        def cancel(self, job_id):
            return True

    class RigaFinta:
        def __init__(self, master=None, filename=''):
            self.progressi = []
            self.distrutta = False

        def enable_cancel(self, cb):
            self.cancel_cb = cb

        def update_progress(self, percent, text):
            if ordine is not None:
                ordine.append(text)
            self.progressi.append((percent, text))

        def destroy(self):
            self.distrutta = True

    servizio = ServizioCheRegistra()
    monkeypatch.setattr(v, 'DownloadJobRow', RigaFinta)
    finestra = types.SimpleNamespace(
        entry_url=types.SimpleNamespace(get=lambda: 'https://www.youtube.com/watch?v=abc&list=PL1'),
        entry_path=types.SimpleNamespace(get=lambda: ''),
        browser_var=types.SimpleNamespace(get=lambda: 'None'),
        selected_category=types.SimpleNamespace(get=lambda: 'Risoluzione'),
        selected_format=types.SimpleNamespace(get=lambda: 'HD (720p MP4)'),
        preset_var=types.SimpleNamespace(get=lambda: 'medium'),
        noplaylist_var=types.SimpleNamespace(get=lambda: noplaylist),
        downloads_frame=None,               # la riga e' finta, il master non serve
        service=servizio,
        _rows={})
    v.YoutubeDownloaderGUI.start_download(finestra)
    return finestra, servizio, finestra._rows[next(iter(finestra._rows))]


def test_la_gui_passa_noplaylist_al_servizio(monkeypatch):
    """B3: il campo `Job.noplaylist` esisteva ma la GUI non lo passava mai:
    incollare il link normale di un video dentro una playlist scaricava tutta
    la playlist."""
    _, servizio, _ = _start_senza_tk(monkeypatch, noplaylist=True)
    assert servizio.sottoposti[0].noplaylist is True


def test_la_gui_col_checkbox_spento_lascia_scaricare_la_playlist(monkeypatch):
    """Con la checkbox spento `Job.noplaylist` resta False e il servizio omette
    la chiave da `profile_opts` (gia' coperto lato core da
    `test_playlist_items_e_noplaylist_passano_al_backend`: qui si esercita
    infine il percorso GUI, che prima non lo passava mai)."""
    _, servizio, _ = _start_senza_tk(monkeypatch, noplaylist=False)
    assert servizio.sottoposti[0].noplaylist is False


def test_la_scritta_in_coda_e_pianificata_prima_del_submit(monkeypatch):
    """B5 (collante GUI): su un job che parte subito, gli eventi reali di
    progresso devono arrivare DOPO l'etichetta d'attesa, non essere
    sovrascritti da essa."""
    ordine = []
    _start_senza_tk(monkeypatch, noplaylist=True, ordine=ordine)
    assert ordine[:2] == ['⏳ In coda...', 'SUBMIT']


@pytest.mark.parametrize('url, atteso', [
    ('https://www.youtube.com/watch?v=abc&list=PLxyz', True),   # video dentro playlist
    ('https://www.youtube.com/watch?v=abc', True),               # video singolo
    ('https://www.youtube.com/playlist?list=PLxyz', False),      # playlist pura
])
def test_il_default_della_checkbox_segue_l_url(url, atteso):
    from video_downloader import app as v
    assert v.YoutubeDownloaderGUI._default_noplaylist_per(url) is atteso


# ----------------------------------------------------------------------
# B7 — il check FFmpeg all'avvio non apre MAI dialoghi (un utente offline
# riceveva «Errore FFmpeg» modale a ogni avvio, prima di poter premere
# START); i pop-up restano solo per la richiesta esplicita del pulsante.
# B8 — le righe dei job conclusi vanno liberate («Svuota conclusi»).
# ----------------------------------------------------------------------

@pytest.fixture
def popup(monkeypatch):
    """Raccoglie i dialoghi messagebox senza mostrarli."""
    from video_downloader import app as v
    chiami = []
    for nome in ('showerror', 'showinfo', 'showwarning'):
        monkeypatch.setattr(v.messagebox, nome,
                            lambda *a, _n=nome: chiami.append((_n, a[-1] if a else '')))
    return chiami


def _finestra_check():
    """Finestra finta per la presentazione dell'esito FFmpeg: `after()` esegue
    subito, l'etichetta di stato registra le configurazioni."""
    from video_downloader import app as v

    class _F:
        _notifica_esito_ffmpeg = v.YoutubeDownloaderGUI._notifica_esito_ffmpeg
        _riga_stato_ffmpeg = v.YoutubeDownloaderGUI._riga_stato_ffmpeg
        _applica_riga_stato = v.YoutubeDownloaderGUI._applica_riga_stato

        def __init__(self):
            self.settaggi = []
            self.lbl_engine_health = types.SimpleNamespace(
                cget=lambda chiave='text': '⏳ Verifica motore YouTube...',
                configure=lambda **kw: self.settaggi.append(kw))

        def after(self, delay, fn):
            fn()

    return _F()


class _PulsanteFinto:
    def __init__(self):
        self.configurazioni = []

    def configure(self, **kw):
        self.configurazioni.append(kw)


def test_allavvio_offline_apre_solo_letichetta_di_stato(popup):
    finestra = _finestra_check()
    finestra._notifica_esito_ffmpeg((False, 'Errore FFmpeg: rete assente', 'error'),
                                    all_avvio=True)
    assert popup == []                       # nessun dialogo a schermo
    assert any('FFmpeg' in str(s.get('text', '')) for s in finestra.settaggi)


def test_allavvio_nemmeno_il_successo_e_un_dialogo(popup):
    """B1/consequence 3: `showinfo("Successo")` a ogni avvio anche con tutto a
    posto: l'avvio non interrompe mai, al massimo una riga di stato."""
    finestra = _finestra_check()
    finestra._notifica_esito_ffmpeg((True, 'FFmpeg aggiornato correttamente!', 'updated'),
                                    all_avvio=True)
    assert popup == []
    assert finestra.settaggi


def test_check_aggiornato_silenzioso_anche_dal_pulsante(popup):
    finestra = _finestra_check()
    pulsante = _PulsanteFinto()
    finestra._notifica_esito_ffmpeg((False, 'FFmpeg è già aggiornato.', 'uptodate'),
                                    button=pulsante)
    assert popup == []
    assert pulsante.configurazioni           # il pulsante viene comunque riabilitato


def test_il_pulsante_mostra_errore_una_sola_volta(popup):
    finestra = _finestra_check()
    pulsante = _PulsanteFinto()
    finestra._notifica_esito_ffmpeg((False, 'Errore FFmpeg: GitHub irraggiungibile', 'error'),
                                    button=pulsante)
    assert [nome for nome, _ in popup] == ['showerror']
    assert pulsante.configurazioni


def test_il_pulsante_conferma_laggiornamento_riuscito(popup):
    finestra = _finestra_check()
    finestra._notifica_esito_ffmpeg((True, 'FFmpeg aggiornato correttamente!', 'updated'),
                                    button=_PulsanteFinto())
    assert [nome for nome, _ in popup] == ['showinfo']


def _job_con_stato(stato):
    from video_downloader.download import Job, JobState
    job = Job(url='https://x/v', profile=profiles.default_for('Risoluzione'),
              save_path='/tmp/x')
    job.state = JobState[stato]
    return job


def test_svuota_conclusi_rimuove_voce_e_distruge_la_riga():
    """B8: le righe dei job conclusi restavano in memoria e sullo scroll per
    tutta la sessione."""
    from video_downloader import app as v

    class _Riga:
        def __init__(self):
            self.distrutta = False

        def destroy(self):
            self.distrutta = True

    conclusa, viva = _Riga(), _Riga()
    stati = {'finito': _job_con_stato('COMPLETED'), 'vivo': _job_con_stato('RUNNING')}
    obliati = []
    finestra = types.SimpleNamespace(
        _rows={'finito': conclusa, 'vivo': viva},
        _service=types.SimpleNamespace(
            get=stati.get,
            forget_terminal=lambda: (obliati.append(True), 1)[1]))   # B11
    assert v.YoutubeDownloaderGUI.svuota_conclusi(finestra) == 1
    assert list(finestra._rows) == ['vivo']
    assert conclusa.distrutta and not viva.distrutta
    assert obliati == [True]   # liberati anche i registri del core, non solo i widget


def test_la_riga_ffmpeg_sopravvive_alletichetta_del_motore():
    """B12: se il check FFmpeg finisce PRIMA di quello del motore, la riga
    «🎬 FFmpeg:» veniva sovrascritta dalla scrittura finale del motore."""
    from video_downloader import app as v

    def _finestra(stato_ffmpeg, stato_bootstrap=''):
        testi = []
        f = types.SimpleNamespace(
            _stato_ffmpeg=stato_ffmpeg,
            _stato_bootstrap=stato_bootstrap,
            lbl_engine_health=types.SimpleNamespace(
                configure=lambda **kw: testi.append(kw.get('text', ''))))
        return f, testi

    f, testi = _finestra('FFmpeg aggiornato correttamente!')
    v.YoutubeDownloaderGUI._applica_etichetta_motore(
        f, '✅ Motore YouTube: pronto (JavaScript runtime: deno)', '#2ecc71')
    assert testi and 'Motore YouTube' in testi[-1] and '🎬 FFmpeg:' in testi[-1]

    f, testi = _finestra('')          # niente riga FFmpeg: etichetta pulita
    v.YoutubeDownloaderGUI._applica_etichetta_motore(f, '✅ pronto', '#2ecc71')
    assert testi[-1] == '✅ pronto'


def test_la_riga_bootstrap_sopravvive_alletichetta_del_motore():
    """La riga «📦» del bootstrap dipendenze va ricomposta come quella FFmpeg
    quando il check del motore arriva dopo (stessa filosofia di B12)."""
    from video_downloader import app as v

    def _finestra(stato_bootstrap):
        testi = []
        f = types.SimpleNamespace(
            _stato_ffmpeg='', _stato_bootstrap=stato_bootstrap,
            lbl_engine_health=types.SimpleNamespace(
                configure=lambda **kw: testi.append(kw.get('text', ''))))
        return f, testi

    f, testi = _finestra('Dipendenze installate correttamente.')
    v.YoutubeDownloaderGUI._applica_etichetta_motore(f, '✅ pronto', '#2ecc71')
    assert '📦 Dipendenze installate' in testi[-1]

    f, testi = _finestra('')          # bootstrap silenzioso: etichetta pulita
    v.YoutubeDownloaderGUI._applica_etichetta_motore(f, '✅ pronto', '#2ecc71')
    assert testi[-1] == '✅ pronto'


def test_annulla_job_su_id_gia_rimosso_dalla_ui_non_solleva():
    """Dopo la pulizia, annullare un job gia' tolto dalla coda non deve
    esplodere (invariante da bloccare con un test)."""
    from video_downloader import app as v
    finestra = types.SimpleNamespace(
        service=types.SimpleNamespace(cancel=lambda job_id: True),   # job esistente
        _rows={})                                                    # riga gia' rimossa
    v.YoutubeDownloaderGUI.annulla_job(finestra, 'rimosso-dalla-ui')


def test_la_finestra_espone_la_pulizia_dei_conclusi():
    from video_downloader import app as v
    assert hasattr(v.YoutubeDownloaderGUI, 'svuota_conclusi')


def test_linterruttore_dns_aggiorna_il_servizio_gia_creato(monkeypatch, tmp_path):
    """Il servizio non viene ricostruito (perderebbe coda e job in corso)."""
    from video_downloader import app as v

    monkeypatch.setattr(config, 'user_settings_path', lambda: str(tmp_path / 'user_settings.json'))
    monkeypatch.setattr(config, 'DOWNLOAD_GOOGLE_DNS_ENABLED', False)

    class _FinestraFinta:
        def __init__(self, abilitato, service):
            self.google_dns_var = types.SimpleNamespace(get=lambda: abilitato)
            self._service = service

    svc = DownloadService(max_parallel=1)
    try:
        finestra = _FinestraFinta(True, svc)
        v.YoutubeDownloaderGUI.on_google_dns_toggled(finestra)
        assert svc.dns_scope_enabled is True
        assert config.DOWNLOAD_GOOGLE_DNS_ENABLED is True

        finestra.google_dns_var = types.SimpleNamespace(get=lambda: False)
        v.YoutubeDownloaderGUI.on_google_dns_toggled(finestra)
        assert svc.dns_scope_enabled is False
        assert config.load_user_settings() == {'google_dns_enabled': False}
    finally:
        svc.shutdown(wait=False)
