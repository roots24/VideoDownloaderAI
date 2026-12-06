"""Risoluzione del percorso FFmpeg nella config.

Vincolo che qui non era bloccato da nessun test: nella build .exe il binario deve
stare in `ffmpeg_persistent/` ACCANTO all'eseguibile (cartella visibile e
sostituibile a mano), non dentro `_internal/`, dove nessuno lo cercherebbe per
cambiarlo. Le due cartelle erano entrambe presenti con due build diverse di FFmpeg.
"""
import os
import sys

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
