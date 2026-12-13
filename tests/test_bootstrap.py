"""Bootstrap: verifica dipendenze/Python e autoinstallazione.

Nessuna rete, nessun pip reale: `find_spec`, i metadata, `subprocess.run`,
winget e l'installer python.org sono finti. Il launcher `avvia.bat` e'
verificato per presenza e coerenza (winget + requirements + avvio).
"""
import subprocess
import sys
import types
from pathlib import Path

import pytest

from video_downloader import bootstrap

ROOT = Path(__file__).resolve().parents[1]


def _res(returncode=0, stdout='', stderr=''):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


# ----------------------------------------------------------------------
# Parsing dei requisiti
# ----------------------------------------------------------------------

def test_requisiti_parsa_il_requirements_reale():
    req = bootstrap.requisiti()
    per_nome = {nome: (modulo, spec) for modulo, nome, spec in req}
    assert {'customtkinter', 'yt-dlp', 'yt-dlp-ejs'} <= set(per_nome)
    for modulo, nome, spec in req:
        assert modulo == nome.replace('-', '_')
        assert spec.startswith('>=')          # l'unica forma in requirements


def test_requisiti_ignora_commenti_vuoti_e_voci_non_pacchetto(tmp_path):
    f = tmp_path / 'requirements.txt'
    f.write_text('# commento\n'
                 'customtkinter>=5.2.0  # nota inline\n'
                 'yt-dlp>=2026.6.9\n'
                 '\n'
                 '-r altro.txt\n', encoding='utf-8')
    req = bootstrap.requisiti(file=f)
    assert [nome for _, nome, _ in req] == ['customtkinter', 'yt-dlp']
    assert req[1] == ('yt_dlp', 'yt-dlp', '>=2026.6.9')


# ----------------------------------------------------------------------
# Confronto versioni e verifica interprete
# ----------------------------------------------------------------------

def test_versione_soddisfatta():
    assert bootstrap._versione_soddisfatta('5.2.0', '>=5.2.0')
    assert bootstrap._versione_soddisfatta('5.10.0', '>=5.2.0')      # 10 > 2
    assert not bootstrap._versione_soddisfatta('5.1.9', '>=5.2.0')
    assert bootstrap._versione_soddisfatta('2026.6.9', '>=2026.6.9')
    assert not bootstrap._versione_soddisfatta('2025.1.1', '>=2026.6.9')
    assert bootstrap._versione_soddisfatta('1.0.0', '>=1.0')         # padding
    assert bootstrap._versione_soddisfatta('1.0', '')                # niente spec
    assert bootstrap._versione_soddisfatta('1.0', '~=1.0')           # spec ignota: non blocca


def test_verifica_python():
    ok, v = bootstrap.verifica_python((3, 10, 0))
    assert ok and v == '3.10.0'
    ok, _ = bootstrap.verifica_python((3, 9, 13))
    assert not ok
    ok, v = bootstrap.verifica_python((3, 13, 1))
    assert ok and v == '3.13.1'
    ok, _ = bootstrap.verifica_python()              # interprete corrente
    assert ok                                        # la suite gira su >= 3.10


# ----------------------------------------------------------------------
# Dipendenze mancanti
# ----------------------------------------------------------------------

def test_dipendenze_mancanti_rileva_assenti_e_vecchie(monkeypatch):
    presenti = {'customtkinter': '5.2.0', 'yt_dlp': '2020.1.1'}   # yt-dlp vecchio

    def fake_find_spec(modulo, *a, **kw):
        return object() if modulo in presenti else None

    monkeypatch.setattr(bootstrap.importlib.util, 'find_spec', fake_find_spec)
    monkeypatch.setattr(bootstrap.importlib.metadata, 'version',
                        lambda nome: presenti[nome.replace('-', '_')])

    mancanti = bootstrap.dipendenze_mancanti()
    assert 'yt-dlp' in mancanti          # installato ma sotto il minimo
    assert 'yt-dlp-ejs' in mancanti      # proprio assente
    assert 'customtkinter' not in mancanti


def test_dipendenze_mancanti_importabile_senza_metadata_si_fida(monkeypatch):
    def fake_find_spec(modulo, *a, **kw):
        return object()

    def versiona_boom(nome):
        raise bootstrap.importlib.metadata.PackageNotFoundError(nome)

    monkeypatch.setattr(bootstrap.importlib.util, 'find_spec', fake_find_spec)
    monkeypatch.setattr(bootstrap.importlib.metadata, 'version', versiona_boom)
    assert bootstrap.dipendenze_mancanti() == []


# ----------------------------------------------------------------------
# installa_dipendenze
# ----------------------------------------------------------------------

def test_installa_dipendenze_comando_e_esito(monkeypatch, tmp_path):
    req = tmp_path / 'requirements.txt'
    req.write_text('customtkinter>=5.2.0\n', encoding='utf-8')
    chiamate = []
    monkeypatch.setattr(bootstrap.subprocess, 'run',
                        lambda cmd, **kw: (chiamate.append(cmd), _res())[1])

    ok, messaggio = bootstrap.installa_dipendenze(requirements=str(req))
    assert ok and 'installate' in messaggio
    assert chiamate[0][:4] == [sys.executable, '-m', 'pip', 'install']
    assert chiamate[0][-2:] == ['-r', str(req)]


def test_installa_dipendenze_senza_file_install_a_nomi(monkeypatch, tmp_path):
    chiamate = []
    monkeypatch.setattr(bootstrap.subprocess, 'run',
                        lambda cmd, **kw: (chiamate.append(cmd), _res())[1])
    ok, _ = bootstrap.installa_dipendenze(requirements=str(tmp_path / 'manca.txt'))
    assert ok
    assert '-r' not in chiamate[0]
    assert 'yt-dlp' in chiamate[0]        # nomi pip dichiarati


def test_installa_dipendenze_ripara_pip_mancante(monkeypatch, tmp_path):
    req = tmp_path / 'requirements.txt'
    req.write_text('customtkinter>=5.2.0\n', encoding='utf-8')
    chiamate = []
    tentativi_pip = []

    def fake_run(cmd, **kw):
        chiamate.append(cmd)
        if 'ensurepip' in cmd:
            return _res()
        if 'pip' in cmd:
            tentativi_pip.append(1)
            if len(tentativi_pip) == 1:
                return _res(1, stderr='No module named pip')
        return _res()

    monkeypatch.setattr(bootstrap.subprocess, 'run', fake_run)
    ok, messaggio = bootstrap.installa_dipendenze(requirements=str(req))
    assert ok and 'installate' in messaggio
    assert any('ensurepip' in c for c in chiamate)
    assert len(tentativi_pip) == 2


def test_installa_dipendenze_timeout(monkeypatch, tmp_path):
    req = tmp_path / 'requirements.txt'
    req.write_text('customtkinter>=5.2.0\n', encoding='utf-8')

    def boom(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 600)

    monkeypatch.setattr(bootstrap.subprocess, 'run', boom)
    ok, messaggio = bootstrap.installa_dipendenze(requirements=str(req))
    assert not ok and 'timeout' in messaggio.lower()


# ----------------------------------------------------------------------
# installa_python
# ----------------------------------------------------------------------

def test_installa_python_winget_preferito(monkeypatch):
    monkeypatch.setattr(bootstrap.sys, 'platform', 'win32')
    monkeypatch.setattr(bootstrap.shutil, 'which',
                        lambda nome: r'C:\tools\winget.exe' if nome == 'winget' else None)
    chiamate = []
    monkeypatch.setattr(bootstrap.subprocess, 'run',
                        lambda cmd, **kw: (chiamate.append(cmd), _res())[1])

    ok, messaggio = bootstrap.installa_python()
    assert ok and 'winget' in messaggio
    assert chiamate[0][:2] == ['winget', 'install']
    assert any('Python.Python.3.12' in arg for arg in chiamate[0])
    assert '--silent' in chiamate[0]


def test_installa_python_fallback_installer_python_org(monkeypatch):
    monkeypatch.setattr(bootstrap.sys, 'platform', 'win32')
    monkeypatch.setattr(bootstrap.shutil, 'which', lambda nome: None)   # niente winget

    urls = []

    class _RespFinta:
        def __init__(self, dati):
            self._buf = dati

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            n = n if n and n > 0 else len(self._buf)
            chunk, self._buf = self._buf[:n], self._buf[n:]
            return chunk

    def fake_urlopen(url, timeout=None):
        urls.append(url)
        return _RespFinta(b'MZ\x00\x00installer finto')

    monkeypatch.setattr(bootstrap.urllib.request, 'urlopen', fake_urlopen)
    chiamate = []
    monkeypatch.setattr(bootstrap.subprocess, 'run',
                        lambda cmd, **kw: (chiamate.append(cmd), _res())[1])

    ok, messaggio = bootstrap.installa_python(versione='3.12.10')
    assert ok and 'python.org' in messaggio
    assert urls == ['https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe']
    assert chiamate[0][0].endswith('python-installer.exe')
    assert '/quiet' in chiamate[0] and 'PrependPath=1' in chiamate[0]


def test_installa_python_piattaforma_non_windows(monkeypatch):
    monkeypatch.setattr(bootstrap.sys, 'platform', 'linux')
    ok, messaggio = bootstrap.installa_python()
    assert not ok and 'Windows' in messaggio


# ----------------------------------------------------------------------
# Orchestratore dell'avvio
# ----------------------------------------------------------------------

def test_controlla_avvio_frozen_non_tocca_niente(monkeypatch):
    monkeypatch.setattr(bootstrap.config, 'is_frozen', lambda: True)

    def verifica_boom():
        raise AssertionError('frozen: la verifica non deve partire')

    monkeypatch.setattr(bootstrap, 'verifica', verifica_boom)
    righe = []
    report = bootstrap.controlla_avvio(notifica=righe.append)
    assert report.python_ok and righe == []


def test_controlla_avvio_installa_e_notifica(monkeypatch):
    monkeypatch.setattr(bootstrap.config, 'is_frozen', lambda: False)
    monkeypatch.setattr(
        bootstrap, 'verifica',
        lambda: bootstrap.Report(True, '3.13.0', ['yt-dlp', 'yt-dlp-ejs']))
    righe = []
    report = bootstrap.controlla_avvio(
        notifica=righe.append, installa=lambda: (True, 'Dipendenze installate correttamente.'))
    assert report.installato
    assert any('Dipendenze mancanti' in r for r in righe)
    assert any('installate correttamente' in r for r in righe)


def test_controlla_avvio_python_vecchio_avvisa_senza_installare(monkeypatch):
    """Sotto il minimo pip non risolve: si avvisa e basta."""
    monkeypatch.setattr(bootstrap.config, 'is_frozen', lambda: False)
    monkeypatch.setattr(
        bootstrap, 'verifica',
        lambda: bootstrap.Report(False, '3.9.1', ['yt-dlp']))

    def installa_non_dovuta():
        raise AssertionError('interprete vecchio: pip non deve partire')

    righe = []
    report = bootstrap.controlla_avvio(notifica=righe.append, installa=installa_non_dovuta)
    assert not report.python_ok and not report.installato
    assert any('sotto il minimo' in r for r in righe)


def test_controlla_avvio_tutto_a_posto_silenzioso(monkeypatch):
    monkeypatch.setattr(bootstrap.config, 'is_frozen', lambda: False)
    monkeypatch.setattr(
        bootstrap, 'verifica',
        lambda: bootstrap.Report(True, '3.13.0', []))
    righe = []
    report = bootstrap.controlla_avvio(notifica=righe.append)
    assert not report.dipendenze and not report.installato and righe == []


# ----------------------------------------------------------------------
# Launcher
# ----------------------------------------------------------------------

def test_launcher_avvia_bat_presente_e_coerente():
    bat = ROOT / 'avvia.bat'
    assert bat.exists(), 'il launcher della distribuzione sorgente deve esserci'
    testo = bat.read_text(encoding='utf-8')
    assert 'winget install' in testo          # autoinstallazione Python
    assert 'requirements.txt' in testo        # dipendenze
    assert 'video_downloader' in testo        # avvio del programma