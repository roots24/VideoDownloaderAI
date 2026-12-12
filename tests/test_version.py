"""Versionamento incrementale: verifica la logica di bump di bump_version.py
(senza toccare i file reali: si opera su copie temporanee) e che il titolo
della finestra derivi davvero da config.APP_VERSION."""
import pytest

import bump_version


CONFIG_SAMPLE = 'x = 1\nAPP_VERSION = "1.10.0"\ny = 2\n'
README_SAMPLE = "# VideoDownloaderAI v1.10.0\n\nContenuti...\n"


def _write_pair(tmp_path, config_text=CONFIG_SAMPLE, readme_text=README_SAMPLE):
    cfg = tmp_path / 'config.py'
    cfg.write_text(config_text, encoding='utf-8')
    rd = tmp_path / 'README.md'
    rd.write_text(readme_text, encoding='utf-8')
    return cfg, rd


def test_next_version_patch():
    assert bump_version.next_version((1, 10, 0), 'patch') == (1, 10, 1)


def test_next_version_minor_azzera_patch():
    assert bump_version.next_version((1, 10, 0), 'minor') == (1, 11, 0)


def test_next_version_major_azzera_tutto():
    assert bump_version.next_version((1, 10, 0), 'major') == (2, 0, 0)


def test_next_version_tipo_invalido():
    with pytest.raises(ValueError):
        bump_version.next_version((1, 10, 0), 'lfg')


def test_read_version(tmp_path):
    cfg, _ = _write_pair(tmp_path)
    assert bump_version.read_version(cfg) == (1, 10, 0)


def test_read_version_mancante(tmp_path):
    cfg = tmp_path / 'config.py'
    cfg.write_text('niente versione qui\n', encoding='utf-8')
    with pytest.raises(ValueError):
        bump_version.read_version(cfg)


def test_bump_patch_aggiorna_config_e_readme(tmp_path):
    cfg, rd = _write_pair(tmp_path)
    old_s, new_s = bump_version.bump('patch', config_file=cfg, readme_file=rd)
    assert (old_s, new_s) == ('1.10.0', '1.10.1')
    assert bump_version.read_version(cfg) == (1, 10, 1)
    assert rd.read_text(encoding='utf-8').startswith('# VideoDownloaderAI v1.10.1')


def test_bump_readme_mancante_non_crasha(tmp_path):
    cfg = tmp_path / 'config.py'
    cfg.write_text(CONFIG_SAMPLE, encoding='utf-8')
    rd = tmp_path / 'README_assente.md'
    old_s, new_s = bump_version.bump('patch', config_file=cfg, readme_file=rd)
    assert (old_s, new_s) == ('1.10.0', '1.10.1')
    assert bump_version.read_version(cfg) == (1, 10, 1)


def test_app_version_esistente_in_config_reale():
    """La fonte di verità esiste davvero nel config del programma."""
    major, minor, patch = bump_version.read_version(bump_version.CONFIG_FILE)
    assert (major, minor) >= (1, 10)
    assert patch >= 0
    assert bump_version.__file__  # modulo importabile dalla root


# ----------------------------------------------------------------------
# Il titolo della finestra deriva da video_downloader/config.APP_VERSION
# (fonte unica: fu hardcoded 'v1.9.1' e divergeva dalla release)
# ----------------------------------------------------------------------

def test_titolo_usa_versione_config():
    """Il titolo ERA hardcode e divergeva dalla versione: ora è costruito
    dalla fonte unica del programma."""
    from video_downloader import config as cfg
    from video_downloader.app import DOWNLOADER_TITLE
    assert cfg.APP_VERSION in DOWNLOADER_TITLE
    assert DOWNLOADER_TITLE.startswith("ꑭ")


def test_app_importabile_senza_gui():
    """Il modulo importa customtkinter/yt_dlp ma è importable in pytest: la GUI
    deve esporre avvio e annullamento, non gestire thread (il limite di
    parallelismo vive nel DownloadService, non nel modulo interfaccia)."""
    from video_downloader import app
    assert not hasattr(app, '_DOWNLOAD_SEMAPHORE')
    assert hasattr(app, 'DownloadJobRow')


# ----------------------------------------------------------------------
# Coerenza della documentazione: il README linka il registro bugs con il
# nome giusto (era `BUGS.md`, il file si chiama `BUGS--RISOLTI.md`: link
# rotto) e il registro copre i bug che il README dichiara risolti
# ----------------------------------------------------------------------

def test_readme_linka_il_registro_bugs_esistente():
    readme = (bump_version.ROOT / 'README.md').read_text(encoding='utf-8')
    assert '](BUGS--RISOLTI.md)' in readme, 'il README deve linkare BUGS--RISOLTI.md'
    assert (bump_version.ROOT / 'BUGS--RISOLTI.md').exists()


def test_registro_bugs_copre_tutti_i_bug_dichiarati():
    """Il README dichiara B1->B14 risolti: il registro deve avere una sezione
    per ciascuno (un numero dichiarato senza sezione e' una promessa rotta)."""
    registro = (bump_version.ROOT / 'BUGS--RISOLTI.md').read_text(encoding='utf-8')
    for n in range(1, 15):
        assert f'## B{n} ' in registro, f'sezione B{n} mancante nel registro'
