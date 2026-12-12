"""Test del core `download`: profili, errori tipati, eventi, validazione URL.

Nessuna rete e nessun thread: qui si verifica la logica pura della riprogettazione
(il pacchetto non importa Tk, quindi i test girano headless).
"""
import pytest

from video_downloader.download import JobState, ProgressSnapshot, ThrottledNotifier, profiles
from video_downloader.download.errors import (AuthorizationError, BotCheckError, CookieUnavailableError,
                             DnsResolutionError, DownloadError, FormatUnavailableError,
                             NetworkError, OutputCollisionError, RateLimitedError,
                             RuntimeMissingError, VideoUnavailableError, classify)
from video_downloader.download.profiles import UnknownProfileError
from video_downloader.download.urls import is_valid_url


# ----------------------------------------------------------------------
# Profili
# ----------------------------------------------------------------------

def test_categorie_ed_etichette_restano_quelle_notate_agli_utenti():
    """Le etichette sono API pubblica: la GUI le mostra e gli utenti le conoscono."""
    assert profiles.categories() == ["Compatibilità (H.264)", "Alta Efficienza (HEVC)",
                                     "Risoluzione", "Audio", "Legacy / Altri"]
    assert "HD (720p MP4)" in profiles.labels("Risoluzione")


def test_get_solleva_profilo_sconosciuto():
    with pytest.raises(UnknownProfileError) as e:
        profiles.get("Risoluzione", "Esistente Solo Nella Mia Immaginazione")
    assert e.value.code == 'unknown_profile'
    with pytest.raises(UnknownProfileError):
        profiles.labels("Categoria Fantasma")


def test_default_for_e_il_primo_di_categoria():
    assert profiles.default_for("Audio").label == "Solo Audio (MP3 320kbps High Quality)"


def test_ydl_opts_audio_produrre_estrazione_mp3():
    opts = profiles.get("Audio", "Solo Audio Qualità Media (MP3 192kbps)").ydl_opts()
    assert opts['format'] == "bestaudio/best"
    assert opts['postprocessors'][0]['preferredcodec'] == 'mp3'
    assert opts['postprocessors'][0]['preferredquality'] == '192'
    # merge_output_format non ha senso per l'estrazione audio pura
    assert 'merge_output_format' not in opts


def test_ydl_opts_hevc_applica_preset_solo_se_supportato():
    profilo = profiles.get("Alta Efficienza (HEVC)", "iOS High-Eff (H.265 / HEVC)")
    assert profilo.ydl_opts('slow')['postprocessor_args'] == [
        '-c:v', 'libx265', '-crf', '23', '-preset', 'slow']

    # un profilo senza preset_support non deve mai ricevere -preset
    semplice = profiles.get("Risoluzione", "HD (720p MP4)")
    assert 'postprocessor_args' not in semplice.ydl_opts('slow')


def test_ydl_opts_estensione_di_merge_e_assente_in_qualita_massima():
    assert profiles.get("Risoluzione", "Professionale (MKV - Best Quality)") \
        .ydl_opts()['merge_output_format'] == 'mkv'
    assert 'merge_output_format' not in profiles \
        .get("Risoluzione", "Qualità Massima (Originale 4K/8K)").ydl_opts()


def test_ydl_opts_avi_ricodifica_nei_codec_del_container():
    """B10: l'AVI non accetta VP9/AV1/Opus (i codec soliti di YouTube): senza
    ricodifica esplicita il merge finale fallisce DOPO tutto il download con
    «Codec ... not supported in container», errore per l'utente inspiegabile."""
    opts = profiles.get("Legacy / Altri",
                        "Formato AVI (Compatibilità Vecchia)").ydl_opts()
    assert opts['merge_output_format'] == 'avi'
    args = opts['postprocessor_args']
    assert args[:2] == ['-c:v', 'mpeg4'] and args[-2:] == ['-c:a', 'mp3']


def test_profili_condivisi_non_mutano_luno_dallaltro():
    """Il preset non deve accumularsi fra due chiamate dello stesso profilo."""
    profilo = profiles.get("Compatibilità (H.264)", "Android (MP4 H.264 - Compatibile)")
    primo = profilo.ydl_opts('fast')['postprocessor_args']
    secondo = profilo.ydl_opts('fast')['postprocessor_args']
    assert primo == secondo == ['-preset', 'fast']


def test_le_etichette_univoche_non_cambiano_per_caso():
    """Ogni etichetta e' unica dentro la categoria: i selettori GUI non devono avere
    ambiguita' (e `profiles.get` non puo' nascondere un profilo duplicato)."""
    for categoria in profiles.categories():
        etichette = profiles.labels(categoria)
        assert len(etichette) == len(set(etichette)), categoria


# ----------------------------------------------------------------------
# Validazione URL
# ----------------------------------------------------------------------

def test_url_validi_ed_invalidi():
    assert is_valid_url("https://www.youtube.com/watch?v=abc") is True
    assert is_valid_url("http://youtu.be/abc") is True
    assert is_valid_url("https://sito-qualunque.tv/v/123") is True   # domini liberi
    assert is_valid_url("https://") is False                          # senza host
    assert is_valid_url("www.youtube.com") is False                    # senza schema
    assert is_valid_url("ftp://example.com/f") is False
    assert is_valid_url("httpx://abc") is False
    assert is_valid_url("") is False


# ----------------------------------------------------------------------
# Classificazione errori: un solo punto che conosce il testo di yt-dlp
# ----------------------------------------------------------------------

CASI = [
    ("ERROR: unable to download video data: HTTP Error 403: Forbidden", AuthorizationError),
    ("Sign in to confirm you're not a bot", BotCheckError),
    ("WARNING: No supported JavaScript runtime could be found", RuntimeMissingError),
    ("ERROR: [youtube] Failed to resolve rr1---sn-abc.googlevideo.com", DnsResolutionError),
    ("HTTP Error 429: Too Many Requests", RateLimitedError),
    ("ERROR: Could not copy Chrome cookie database", CookieUnavailableError),
    ("ERROR: Requested format is not available", FormatUnavailableError),
    ("ERROR: Video unavailable. This video is private", VideoUnavailableError),
    ("HTTPSConnectionPool Read timed out", NetworkError),
    ("ERROR: Unable to rename file: [WinError 32] The process cannot access the file "
     "because it is being used by another process: 'a.part' -> 'a.mp4'",
     OutputCollisionError),
]


@pytest.mark.parametrize("testo, tipo", CASI)
def test_classify_ristituisce_il_tipo_giusto(testo, tipo):
    errore = classify(RuntimeError(testo))
    assert isinstance(errore, tipo)
    assert errore.code == tipo.code
    assert errore.user_message                          # sempre mostrabile
    assert errore.details == testo                      # originale mai perso


def test_errore_sconosciuto_diventa_downloaderror_con_originale():
    errore = classify(RuntimeError("qualcosa di mai visto"))
    assert type(errore) is DownloadError
    assert "qualcosa di mai visto" in errore.as_text()


def test_retryable_solo_per_errori_transitori():
    """I 403 strutturali non vanno ritentati: prima si perdevano minuti così."""
    assert RateLimitedError("x").retryable is True
    assert DnsResolutionError("x").retryable is True
    assert NetworkError("x").retryable is True
    for tipo in (AuthorizationError, FormatUnavailableError, VideoUnavailableError,
                 RuntimeMissingError, BotCheckError):
        assert tipo("x").retryable is False


def test_as_text_unisce_messaggio_originale_e_rimedio():
    errore = AuthorizationError("HTTP Error 403: Forbidden")
    testo = errore.as_text()
    assert "403 Forbidden" in testo
    assert "HTTP Error 403: Forbidden" in testo      # dettagli preservati
    assert "—" in testo                              # rimedio presente


def test_hint_personalizzabile():
    errore = DownloadError("x", hint="Fai così")
    assert errore.hint == "Fai così" and "Fai così" in errore.as_text()


# ----------------------------------------------------------------------
# Eventi: throttle del progresso, stati mai persi, GUI che muore
# ----------------------------------------------------------------------

class Clock:
    """Orologio finto per rendere deterministico il throttling."""
    def __init__(self):
        self.t = 0.0
    def __call__(self):
        return self.t


class RecordingListener:
    def __init__(self):
        self.progress = []
        self.states = []
        self.titles = []
    def on_progress(self, job, snapshot):
        self.progress.append(snapshot.text)
    def on_state(self, job, previous, current):
        self.states.append((previous.value, current.value))
    def on_title(self, job, title):
        self.titles.append(title)


def test_snapshot_da_hook_calcola_percentuale():
    snap = ProgressSnapshot.from_hook({'status': 'downloading', 'downloaded_bytes': 50,
                                       'total_bytes': 100, '_percent_str': ' 50% ',
                                       '_speed_str': ' 1.0MiB/s '})
    assert snap.ratio == 0.5 and snap.text == '50%' and snap.label == '50% | 1.0MiB/s'


def test_snapshot_senza_totale_non_divide_per_zero():
    snap = ProgressSnapshot.from_hook({'status': 'downloading', 'downloaded_bytes': 10})
    assert snap.ratio == 0.0 and snap.total_bytes is None


# ----------------------------------------------------------------------
# B2 — barra progresso sui flussi DASH/HLS: la chiave yt-dlp per la dimensione
# non nota in anticipo e' `total_bytes_estimate`, che il snapshot vecchio non
# leggeva (barra ferma a 0% per quasi tutto il download, poi schiaccio a 100%).
# ----------------------------------------------------------------------

def test_snapshot_usa_la_stima_quando_il_totale_non_e_noto():
    snap = ProgressSnapshot.from_hook({'status': 'downloading',
                                       'downloaded_bytes': 5_000_000,
                                       'total_bytes_estimate': 40_000_000,
                                       '_percent_str': ' 12.5% '})
    assert snap.ratio == pytest.approx(0.125)
    assert snap.total_bytes == 40_000_000 and snap.text == '12.5%'


def test_stima_sottostimata_la_barra_non_supera_il_cento_per_cento():
    """CTkProgressBar.set() accetta solo valori in 0..1: con stima bassa il
    rapporto va clampato, non pode andare a 1.25 e rompere la GUI."""
    snap = ProgressSnapshot.from_hook({'status': 'downloading',
                                       'downloaded_bytes': 50_000_000,
                                       'total_bytes_estimate': 40_000_000})
    assert snap.ratio == 1.0


def test_il_totale_noto_ha_precedenza_sulla_stima():
    snap = ProgressSnapshot.from_hook({'status': 'downloading', 'downloaded_bytes': 25,
                                       'total_bytes': 100, 'total_bytes_estimate': 10})
    assert snap.total_bytes == 100 and snap.ratio == 0.25


def test_throttle_comprime_il_progresso_ma_non_gli_stati():
    clock, listener = Clock(), RecordingListener()
    notifier = ThrottledNotifier(listener, min_interval=0.5, clock=clock)

    for i in range(10):                      # 10 aggiornamenti "istantanei"
        clock.t += 0.01
        notifier.progress('job', ProgressSnapshot(text=str(i)))
    assert len(listener.progress) == 1       # compressi in uno solo

    notifier.state('job', JobState.QUEUED, JobState.RUNNING)
    notifier.state('job', JobState.RUNNING, JobState.PROCESSING)
    assert listener.states == [('queued', 'running'), ('running', 'processing')]


def test_progresso_terminale_arriva_sempre():
    clock, listener = Clock(), RecordingListener()
    notifier = ThrottledNotifier(listener, min_interval=10.0, clock=clock)

    notifier.progress('job', ProgressSnapshot(text='99%'))
    notifier.progress('job', ProgressSnapshot(text='100%'), terminal=True)
    assert listener.progress == ['99%', '100%']


def test_stato_azzera_la_finestra_del_throttle():
    clock, listener = Clock(), RecordingListener()
    notifier = ThrottledNotifier(listener, min_interval=1.0, clock=clock)
    notifier.progress('job', ProgressSnapshot(text='1%'))
    notifier.state('job', JobState.RUNNING, JobState.PROCESSING)
    clock.t += 0.05
    notifier.progress('job', ProgressSnapshot(text='2%'))
    assert listener.progress == ['1%', '2%']


def test_errore_del_listener_non_fa_cadere_il_download():
    class ListenerEsplosivo:
        def on_progress(self, job, snapshot):
            raise RuntimeError("widget distrutto")
        def on_state(self, job, previous, current):
            raise RuntimeError("widget distrutto")

    notifier = ThrottledNotifier(ListenerEsplosivo(), min_interval=0.0)
    notifier.progress('job', ProgressSnapshot(text='10%'))     # non deve sollevare
    notifier.state('job', JobState.RUNNING, JobState.FAILED)
    assert notifier.last_snapshot.text == '10%'


def test_listener_privo_di_metodi_e_accettato():
    """Il core chiama solo cio' che esiste: un listener parziale e' legittimo."""
    class SoloTitoli:
        def __init__(self): self.visti = []
        def on_title(self, job, title): self.visti.append(title)

    listener = SoloTitoli()
    ThrottledNotifier(listener).title('job', 'Titolo')
    assert listener.visti == ['Titolo']
