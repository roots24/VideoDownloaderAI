"""Risoluzione del percorso FFmpeg nella config.

Vincolo che qui non era bloccato da nessun test: nella build .exe il binario deve
stare in `ffmpeg_persistent/` ACCANTO all'eseguibile (cartella visibile e
sostituibile a mano), non dentro `_internal/`, dove nessuno lo cercherebbe per
cambiarlo. Le due cartelle erano entrambe presenti con due build diverse di FFmpeg.
"""
import importlib
import io
import logging
import logging.handlers
import os
import sys
import types
import zipfile

import pytest

from video_downloader import config


@pytest.fixture
def congelato(monkeypatch, tmp_path):
    """Finge la build onedir: exe in una cartella, `_MEIPASS` nel bundle accanto."""
    cartella_exe = tmp_path / 'VideoDownloaderAI'
    (cartella_exe / 'ffmpeg_persistent').mkdir(parents=True)
    monkeypatch.setattr(sys, '_MEIPASS', str(cartella_exe / '_internal'), raising=False)
    monkeypatch.setattr(sys, 'executable', str(cartella_exe / 'VideoDownloaderAI.exe'),
                        raising=True)
    return cartella_exe


def test_in_sviluppo_la_cartella_casa_e_la_root_del_progetto(monkeypatch):
    monkeypatch.delattr(sys, '_MEIPASS', raising=False)
    assert config.is_frozen() is False
    assert config.app_dir() == config.PROJECT_ROOT


def test_da_congelato_la_cartella_casa_e_quella_dell_eseguibile(congelato):
    assert config.is_frozen() is True
    assert config.app_dir() == str(congelato)


def test_ffmpeg_si_installa_accanto_all_eseguibile_non_nel_bundle(congelato):
    """Il default non deve cadere dentro `_internal/` (dove PyInstaller scrive tutto)."""
    dir = config.get_ffmpeg_install_dir()
    assert dir == str(congelato / 'ffmpeg_persistent')
    assert '_internal' not in dir


def test_la_preferenza_salvata_vince_sul_default(congelato, monkeypatch, tmp_path):
    altra = tmp_path / 'ffmpeg_utente'
    altra.mkdir()
    (congelato / 'ffmpeg_settings.txt').write_text(str(altra), encoding='utf-8')
    assert config.get_ffmpeg_install_dir() == str(altra)


def test_get_ffmpeg_path_prende_il_binario_nella_cartella_di_installazione(congelato):
    exe = congelato / 'ffmpeg_persistent' / 'ffmpeg.exe'
    exe.write_text('binario finto', encoding='utf-8')
    assert config.get_ffmpeg_path() == str(exe)


def test_in_assenza_di_binari_il_fallback_e_il_comando_del_path(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'get_ffmpeg_install_dir', lambda: str(tmp_path / 'vuoto'))
    monkeypatch.chdir(tmp_path)          # nemmeno ./bin/ffmpeg.exe esiste
    assert config.get_ffmpeg_path() == 'ffmpeg'


# ----------------------------------------------------------------------
# B1 — check di obsolescenza: l'anno si legge SOLO dalla riga della versione
# (il primo anno dell'output e' sempre il 2000 d'inizio copyright: le build
# recenti venivano giudicate vecchie e FFmpeg riscaricato/sovrascritto a ogni
# avvio).
# ----------------------------------------------------------------------

VERSIONE_RECENTE = ('ffmpeg version 9.0.2-full_build-www.gyan.dev Copyright (c) 2000-2026 '
                    'the FFmpeg developers\nbuilt with gcc 15.0.0\nlibavutil    60.  1.100\n')
VERSIONE_VECCHIA = ('ffmpeg version git-2019-11-27-8a2c3f1 Copyright (c) 2000-2019 '
                    'the FFmpeg developers\nbuilt with gcc 8.1.0\n')
VERSIONE_SENZA_ANNI = 'ffmpeg version N-12345-gabc\nlibavutil    59.  8.100\n'


def _run_che_risponde(stdout):
    return lambda *a, **kw: types.SimpleNamespace(stdout=stdout, stderr='')


def _urlopen_boom(*a, **kw):
    raise AssertionError('download non dovuto partire')


def _zip_ffmpeg() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as zf:
        zf.writestr('ffmpeg-master-win64/bin/ffmpeg.exe', 'binario nuovo')
        zf.writestr('ffmpeg-master-win64/bin/ffprobe.exe', 'sonda nuova')
    return buffer.getvalue()


def _urlopen_zip(chiamate):
    def urlopen(url, timeout=None):
        chiamate.append(url)
        return io.BytesIO(_zip_ffmpeg())
    return urlopen


@pytest.fixture
def win32(monkeypatch):
    """Il check e' Windows-only: i test valgono su qualunque piattaforma."""
    monkeypatch.setattr(sys, 'platform', 'win32')


@pytest.fixture
def installazione(tmp_path, monkeypatch):
    """Cartella di installazione finta con ffmpeg.exe dentro; le preferenze
    salvate finiscono in tmp_path (la cwd viene patchata)."""
    cartella = tmp_path / 'ffmpeg_persistent'
    cartella.mkdir()
    (cartella / 'ffmpeg.exe').write_text('binario attuale', encoding='utf-8')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, 'set_ffmpeg_bin', lambda percorso: None)
    return cartella


def test_build_gyan_recente_non_fa_ripartire_il_download(win32, installazione, monkeypatch):
    """B1: `Copyright (c) 2000-2026` nella PRIMA riga — il regex vecchio prendeva
    il 2000 e giudicava obsoleta anche la 9.0.2. Ora si prende il max degli anni
    della riga della versione."""
    monkeypatch.setattr(config, 'subprocess',
                        types.SimpleNamespace(run=_run_che_risponde(VERSIONE_RECENTE)))
    monkeypatch.setattr('urllib.request.urlopen', _urlopen_boom)
    successo, messaggio, genere = config.check_and_update_ffmpeg(
        custom_install_dir=str(installazione))
    assert (successo, genere) == (False, 'uptodate')
    assert 'aggiornato' in messaggio
    assert not (installazione / config.FFMPEG_MANAGED_MARKER).exists()


def test_build_senza_anni_non_forza_il_download(win32, installazione, monkeypatch):
    """`ffmpeg version N-12345-gabc` non dichiara anni: comportamento storico da
    preservare, nessun re-download."""
    monkeypatch.setattr(config, 'subprocess',
                        types.SimpleNamespace(run=_run_che_risponde(VERSIONE_SENZA_ANNI)))
    monkeypatch.setattr('urllib.request.urlopen', _urlopen_boom)
    successo, _, genere = config.check_and_update_ffmpeg(custom_install_dir=str(installazione))
    assert (successo, genere) == (False, 'uptodate')


def test_build_vecchia_gestita_viene_sostituita(win32, installazione, monkeypatch):
    """Un FFmpeg scaricato dal programma (marker presente) e vecchio viene
    aggiornato: e' il caso d'uso legittimo del check."""
    monkeypatch.setattr(config, 'subprocess',
                        types.SimpleNamespace(run=_run_che_risponde(VERSIONE_VECCHIA)))
    (installazione / config.FFMPEG_MANAGED_MARKER).write_text('1.9.0', encoding='utf-8')
    chiamate = []
    monkeypatch.setattr('urllib.request.urlopen', _urlopen_zip(chiamate))

    successo, messaggio, genere = config.check_and_update_ffmpeg(
        custom_install_dir=str(installazione))
    assert (successo, genere) == (True, 'updated')
    assert (installazione / 'ffmpeg.exe').read_text(encoding='utf-8') == 'binario nuovo'
    assert (installazione / 'ffprobe.exe').exists()
    assert (installazione / config.FFMPEG_MANAGED_MARKER).exists()   # marker rinnovato
    assert chiamate and 'ffmpeg-master-latest-win64-gpl-shared.zip' in chiamate[0]


def test_ffmpeg_installato_a_mano_non_viene_mai_sostituito_in_silenzio(
        win32, installazione, monkeypatch):
    """B1: il README promette «sostituibile a mano e persiste tra gli
    aggiornamenti»: senza marker `.vdai-managed` il check automatico segnala
    (`skipped`) ma non tocca il binario dell'utente."""
    monkeypatch.setattr(config, 'subprocess',
                        types.SimpleNamespace(run=_run_che_risponde(VERSIONE_VECCHIA)))
    monkeypatch.setattr('urllib.request.urlopen', _urlopen_boom)

    successo, messaggio, genere = config.check_and_update_ffmpeg(
        custom_install_dir=str(installazione))
    assert (successo, genere) == (False, 'skipped')
    assert (installazione / 'ffmpeg.exe').read_text(encoding='utf-8') == 'binario attuale'
    assert 'mano' in messaggio


def test_il_pulsante_forza_anche_sul_binario_installato_a_mano(win32, installazione, monkeypatch):
    """La richiesta esplicita (force=True dal pulsante «Update FFmpeg Engine»)
    e' l'unica che puo' sostituire un FFmpeg senza marker."""
    monkeypatch.setattr(config, 'subprocess',
                        types.SimpleNamespace(run=_run_che_risponde(VERSIONE_VECCHIA)))
    monkeypatch.setattr('urllib.request.urlopen', _urlopen_zip([]))
    successo, _, genere = config.check_and_update_ffmpeg(
        custom_install_dir=str(installazione), force=True)
    assert (successo, genere) == (True, 'updated')
    assert (installazione / 'ffmpeg.exe').read_text(encoding='utf-8') == 'binario nuovo'


# ----------------------------------------------------------------------
# B4 — `import config` non deve mai fallire su cartella casa non scrivibile
# (exe in Program Files, checkout in sola lettura, antivirus): con
# console=False l'utente vedeva solo un doppio click senza risposta.
# ----------------------------------------------------------------------

def test_cartella_casa_sola_lettura_non_blocca_l_import(monkeypatch, tmp_path):
    def negata(percorso, *a, **kw):
        raise PermissionError(13, 'read-only', str(percorso))

    monkeypatch.setattr(os, 'makedirs', negata)
    monkeypatch.chdir(tmp_path)                # nemmeno ./bin/ffmpeg.exe
    try:
        importlib.reload(config)               # l'import NON deve sollevare
        assert config.FFMPEG_BIN == 'ffmpeg'   # fallback nel PATH di sistema
    finally:
        monkeypatch.undo()
        importlib.reload(config)               # stato reale ripristinato


# ----------------------------------------------------------------------
# Scritture atomiche, zip-slip e logging (audit dei difetti residui)
# ----------------------------------------------------------------------

def test_save_ffmpeg_install_dir_atomico(tmp_path, monkeypatch):
    """Scrittura su .tmp + os.replace: un processo morto a meta' scrittura non
    deve lasciare un file di preferenze troncato (come per user_settings)."""
    preferenze = tmp_path / 'ffmpeg_settings.txt'
    monkeypatch.setattr(config, '_settings_path', lambda: str(preferenze))
    destinazione = str(tmp_path / 'ffmpeg_persistent')
    config.save_ffmpeg_install_dir(destinazione)
    assert preferenze.read_text(encoding='utf-8') == destinazione
    assert not (tmp_path / 'ffmpeg_settings.txt.tmp').exists()


def test_member_sicuro_rifiuta_assoluti_e_parentesi():
    """Zip-slip: un membro dell'archivio FFmpeg va estratto solo se resta
    dentro la cartella di destinazione."""
    assert config._member_sicuro('bin/ffmpeg.exe')
    assert config._member_sicuro('bin\\ffmpeg.exe')
    assert not config._member_sicuro('../evil.exe')
    assert not config._member_sicuro('..\\evil.exe')
    assert not config._member_sicuro('/evil.exe')
    assert not config._member_sicuro('C:\\evil.exe')


def test_zip_con_percorsi_maligni_restano_dentro_la_cartella(win32, tmp_path, monkeypatch):
    """Il download FFmpeg estrae membro per membro scartando i percorsi che
    escono dalla cartella: `../evil.exe` non deve mai materializzarsi."""
    installazione = tmp_path / 'ffmpeg_persistent'
    installazione.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, 'set_ffmpeg_bin', lambda percorso: None)
    monkeypatch.setattr(config, '_settings_path',
                        lambda: str(tmp_path / 'ffmpeg_settings.txt'))

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as zf:
        zf.writestr('ffmpeg-master-win64/bin/ffmpeg.exe', 'binario nuovo')
        zf.writestr('../evil.exe', 'zingara')
    monkeypatch.setattr('urllib.request.urlopen',
                        lambda url, timeout=None: io.BytesIO(buffer.getvalue()))

    successo, messaggio, genere = config.check_and_update_ffmpeg(
        custom_install_dir=str(installazione))
    assert genere == 'updated'
    assert (installazione / 'ffmpeg.exe').exists()
    assert not (tmp_path / 'evil.exe').exists()


def test_setup_logging_crea_file_rotante_e_non_duplica_handler(tmp_path, monkeypatch):
    """I moduli loggavano senza handler: nell'exe windowed i log non arrivavano
    da nessuna parte. setup_logging() installa un RotatingFileHandler nella
    cartella casa ed e' idempotente."""
    monkeypatch.setattr(config, 'app_dir', lambda: str(tmp_path))
    root = logging.getLogger()
    handler_prima = list(root.handlers)
    try:
        percorso = config.setup_logging()
        assert percorso == str(tmp_path / 'videodownloader.log')
        assert (tmp_path / 'videodownloader.log').exists()
        rotanti = [h for h in root.handlers
                   if isinstance(h, logging.handlers.RotatingFileHandler)]
        assert len(rotanti) == 1
        config.setup_logging()          # seconda chiamata: non duplica
        rotanti = [h for h in root.handlers
                   if isinstance(h, logging.handlers.RotatingFileHandler)]
        assert len(rotanti) == 1
    finally:
        for h in root.handlers:
            if h not in handler_prima:
                h.close()
                root.removeHandler(h)


def test_import_non_scrive_fuori_dalla_cartella_casa(monkeypatch, tmp_path):
    """L'unico effetto sul filesystem dell'import e' la creazione di
    `ffmpeg_persistent/` dentro `app_dir()`: nessun'altra cartella toccata.
    (Tema ctk e timeout socket sono side-effect di `app.py`, non di config.)"""
    cartelle = []
    reale = os.makedirs

    def origina(percorso, *a, **kw):
        cartelle.append(os.path.normcase(os.path.abspath(str(percorso))))
        return reale(percorso, *a, **kw)

    monkeypatch.setattr(os, 'makedirs', origina)
    monkeypatch.chdir(tmp_path)
    try:
        importlib.reload(config)
        casa = os.path.normcase(os.path.abspath(config.app_dir()))
        assert cartelle, 'l’import deve creare ffmpeg_persistent (comportamento attuale)'
        for cartella in cartelle:
            assert cartella == casa or cartella.startswith(casa + os.sep), cartella
    finally:
        monkeypatch.undo()
        importlib.reload(config)
