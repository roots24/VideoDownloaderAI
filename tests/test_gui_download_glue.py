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
