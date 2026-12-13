"""Bootstrap: verifica e autoinstallazione di Python e delle dipendenze.

Due scenari di avvio, due responsabilita':

* **da sorgente** (`python -m video_downloader`, o il launcher `avvia.bat`):
  l'interprete c'e' gia' (o lo installa il launcher), possono mancare le
  dipendenze pip di `requirements.txt` — qui si verificano (importabilita' E
  versione minima) e, se serve, si installano con `pip install`;
* **build PyInstaller** (frozen): le dipendenze viaggiano nel bundle, il
  bootstrap si salta.

L'autoinstallazione di PYTHON itself non puo' partire dall'interno del
programma (sta girandoci sopra): vive nel launcher `avvia.bat`, che senza
interprete installa Python con winget (fallback: installer python.org in
modalita' silenziosa) e poi delega a questo modulo per le dipendenze.

Uso tipico (avvio da sorgente, dentro `app.run_standalone`):

    bootstrap.controlla_avvio(notifica=riga_di_stato)
"""
from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass, field

from video_downloader import config

# Minimo dichiarato in pyproject.toml (requires-python): sotto questa versione
# yt-dlp 2026.x non gira.
MIN_PYTHON = (3, 10)

# Versione dell'installer python.org usata dal fallback (winget e' il canale
# primario: qui si finisce solo se winget manca). Da aggiornare di tanto in
# tanto: e' l'unica versione "fissa" del modulo.
PYTHON_FALLBACK_VERSIONE = '3.12.10'

# --------------------------------------------------------------------------
# Requisiti: una sola fonte (requirements.txt, o i metadata del pacchetto)
# --------------------------------------------------------------------------

_REQUISITO_RE = re.compile(r'^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*(.*)$')


def _parse_requisito(linea: str):
    """`'yt-dlp>=2026.6.9  # commento'` -> `('yt_dlp', 'yt-dlp', '>=2026.6.9')`.

    Ritorna `None` per commenti, righe vuote e voci `-r`/opzioni (non sono
    pacchetti). Il nome importabile e' il nome pip con i trattini underscored."""
    linea = linea.split('#', 1)[0].strip()
    if not linea or linea.startswith('-'):
        return None
    m = _REQUISITO_RE.match(linea)
    if not m:
        return None
    nome, spec = m.group(1), m.group(2).strip()
    return (nome.replace('-', '_'), nome, spec)


def requisiti(file=None) -> list[tuple[str, str, str]]:
    """`(modulo_importabile, nome_pip, specifier)` delle dipendenze.

    Fonte: `requirements.txt` alla root del progetto; se il file non c'e'
    (installazione del pacchetto senza il repo accanto) si leggono i metadata
    della distribuzione `videodownloaderai` — che pyproject costruisce proprio
    da requirements.txt: nessuna duplicazione in nessun percorso."""
    percorso = file or os.path.join(config.PROJECT_ROOT, 'requirements.txt')
    if os.path.exists(percorso):
        with open(percorso, encoding='utf-8') as f:
            righe = f.read().splitlines()
    else:
        try:
            righe = importlib.metadata.requires('videodownloaderai') or []
        except (importlib.metadata.PackageNotFoundError, TypeError):
            righe = []
    parsati = [_parse_requisito(linea) for linea in righe]
    return [p for p in parsati if p is not None]


def _versione_soddisfatta(installata: str, specifier: str) -> bool:
    """ Soddisfatta da uno specifier `>=X.Y.Z` (l'unica forma in requirements).

    Confronto per tupla di interi con padding a lunghezza pari: `5.10.0`
    soddisfa `>=5.2.0`, `2025.1.1` no per `>=2026.6.9`. Uno specifier vuoto o
    di forma non riconosciuta non blocca nulla (meglio una verifica che
    funziona che una che falla per una sintassi mai usata)."""
    specifier = (specifier or '').strip()
    if not specifier.startswith('>='):
        return True
    richiesta = tuple(int(p) for p in specifier[2:].strip().split('.'))
    attuale = []
    for parte in re.split(r'[.+-]', installata.strip()):
        m = re.match(r'^(\d+)', parte)
        if not m:
            break
        attuale.append(int(m.group(1)))
    n = max(len(richiesta), len(attuale))
    richiesta += (0,) * (n - len(richiesta))
    attuale += (0,) * (n - len(attuale))
    return tuple(attuale) >= tuple(richiesta)


def dipendenze_mancanti() -> list[str]:
    """Nomi pip delle dipendenze assenti O troppo vecchie rispetto allo
    specifier. `find_spec` dice se il modulo si importa; la versione
    installata (metadata) viene confrontata con il minimo dichiarato."""
    mancanti: list[str] = []
    for modulo, nome, spec in requisiti():
        try:
            presente = importlib.util.find_spec(modulo) is not None
        except (ImportError, ValueError, ModuleNotFoundError):
            presente = False
        if not presente:
            mancanti.append(nome)
            continue
        if not spec:
            continue
        try:
            installata = importlib.metadata.version(nome)
        except importlib.metadata.PackageNotFoundError:
            installata = None      # importabile ma senza metadata: si fida
        if installata and not _versione_soddisfatta(installata, spec):
            mancanti.append(nome)
    return mancanti


# --------------------------------------------------------------------------
# Verifica dell'interprete
# --------------------------------------------------------------------------

def verifica_python(versione=None) -> tuple[bool, str]:
    """`(soddisfatto, '3.13.1')`: l'interprete corrente (o quello passato) e'
    almeno `MIN_PYTHON`? Il minimo e' quello dichiarato in requires-python."""
    v = tuple(versione) if versione is not None else tuple(sys.version_info[:3])
    ok = v[:2] >= MIN_PYTHON
    return ok, '.'.join(str(p) for p in v[:3])


@dataclass
class Report:
    """Esito della verifica: interprete, versione e dipendenze da installare."""
    python_ok: bool
    python_versione: str
    dipendenze: list[str] = field(default_factory=list)
    installato: bool = False


def verifica() -> Report:
    """Verifica completa (interprete + dipendenze): nessuna installazione,
    solo diagnosi. Il launcher e l'app la usano per decidere cosa fare."""
    ok, versione = verifica_python()
    return Report(python_ok=ok, python_versione=versione,
                  dipendenze=dipendenze_mancanti())


# --------------------------------------------------------------------------
# Installazione
# --------------------------------------------------------------------------

def _creationflags() -> int:
    """Nessuna finestra di console anche dalla build windowed."""
    return getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def installa_dipendenze(*, requirements: str | None = None,
                        timeout: float = 600.0) -> tuple[bool, str]:
    """`pip install` delle dipendenze con l'interprete corrente.

    Se pip manca (installazioni Python sparse) si ripara prima con
    `ensurepip --upgrade` e si ritenta una volta. Ritorna `(ok, messaggio)`:
    il messaggio e' mostrabile così com'è (ultima riga del stderr di pip)."""
    py = sys.executable
    req = requirements or os.path.join(config.PROJECT_ROOT, 'requirements.txt')
    if os.path.exists(req):
        cmd = [py, '-m', 'pip', 'install', '-r', req]
    else:
        cmd = [py, '-m', 'pip', 'install', *[nome for _, nome, _ in requisiti()]]

    def _esegui() -> subprocess.CompletedProcess:
        return subprocess.run(cmd, capture_output=True, text=True,
                              creationflags=_creationflags(), timeout=timeout)

    try:
        res = _esegui()
        if res.returncode != 0 and 'no module named pip' in (res.stderr or '').lower():
            ensure = subprocess.run([py, '-m', 'ensurepip', '--upgrade'],
                                    capture_output=True, text=True,
                                    creationflags=_creationflags(), timeout=timeout)
            if ensure.returncode == 0:
                res = _esegui()
    except subprocess.TimeoutExpired:
        return False, "pip install: timeout (600s)."

    if res.returncode == 0:
        return True, 'Dipendenze installate correttamente.'
    coda = (res.stderr or res.stdout or '').strip().splitlines()
    return False, f"pip install fallito: {coda[-1] if coda else 'errore sconosciuto'}"


def installa_python(*, versione: str = PYTHON_FALLBACK_VERSIONE,
                    timeout: float = 900.0) -> tuple[bool, str]:
    """Autoinstallazione di Python 3 su Windows (canale del launcher `avvia.bat`).

    Primario **winget** (presente su Win10 1709+/Win11 con App Installer):
    id `Python.Python.<famiglia>`, scope user, silenzioso. Fallback: installer
    ufficiale python.org in modalita' silenziosa (`InstallAllUsers=0`,
    `PrependPath=1`, `Include_pip=1`, `Include_launcher=1`). Dopo
    l'installazione l'interprete si trova come `py -3` (launcher) o nel PATH
    appena aggiornato: il launcher lo ri-verifica e delega a questo modulo
    per le dipendenze."""
    if sys.platform != 'win32':
        return False, 'Autoinstallazione di Python supportata solo su Windows.'

    if shutil.which('winget'):
        famiglia = '.'.join(versione.split('.')[:2])
        cmd = ['winget', 'install', '-e', '--id', f'Python.Python.{famiglia}',
               '--scope', 'user', '--silent',
               '--accept-package-agreements', '--accept-source-agreements']
        try:
            res = subprocess.run(cmd, capture_output=True, text=True,
                                 creationflags=_creationflags(), timeout=timeout)
        except subprocess.TimeoutExpired:
            return False, "winget: timeout durante l'installazione."
        if res.returncode == 0:
            return True, f'Python {versione} installato con winget.'
        # winget presente ma KO (offline, policy): si prova il fallback

    url = (f'https://www.python.org/ftp/python/{versione}/'
           f'python-{versione}-amd64.exe')
    with tempfile.TemporaryDirectory(prefix='vdai-python-') as tmp:
        exe = os.path.join(tmp, 'python-installer.exe')
        try:
            with urllib.request.urlopen(url, timeout=120) as resp, open(exe, 'wb') as out:
                shutil.copyfileobj(resp, out)
        except OSError as exc:
            return False, f'Download dell\'installer python.org fallito: {exc}'
        try:
            res = subprocess.run([exe, '/quiet', 'InstallAllUsers=0',
                                  'PrependPath=1', 'Include_pip=1',
                                  'Include_launcher=1'],
                                 capture_output=True, text=True,
                                 creationflags=_creationflags(), timeout=timeout)
        except subprocess.TimeoutExpired:
            return False, 'Installer python.org: timeout.'

    if res.returncode == 0:
        return True, f'Python {versione} installato (installer python.org).'
    return False, f'Installer python.org: uscita {res.returncode}.'


# --------------------------------------------------------------------------
# Orchestratore dell'avvio (usato da app.run_standalone)
# --------------------------------------------------------------------------

def controlla_avvio(*, notifica, installa=None) -> Report:
    """Verifica all'avvio dell'app, da chiamare in background (come gli altri
    check di avvio). `notifica(testo)` riceve le righe di stato per la GUI;
    `installa` e' iniettabile nei test.

    * frozen (build .exe): tutto nel bundle, si esce senza toccare nulla;
    * interprete sotto il minimo: si avvisa e basta — pip non risolve una
      versione vecchia di Python;
    * dipendenze mancanti: notifica, `pip install`, esito notificato."""
    if config.is_frozen():
        return Report(True, 'frozen')
    report = verifica()
    if not report.python_ok:
        minimo = '.'.join(str(p) for p in MIN_PYTHON)
        notifica(f"⚠️ Python {report.python_versione} sotto il minimo {minimo}: "
                 "yt-dlp 2026.x potrebbe non girare.")
        return report
    if report.dipendenze:
        notifica(f"📦 Dipendenze mancanti ({', '.join(report.dipendenze)}): "
                 "installazione in corso...")
        ok, messaggio = (installa or installa_dipendenze)()
        notifica(f"📦 {messaggio}")
        report.installato = ok
    return report