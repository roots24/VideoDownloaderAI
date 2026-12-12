"""Profili di qualità: una sola fonte di verità, tipizzata e validata.

In precedenza i profili erano un dizionario annidato di chiavi opzionali (`fmt`,
`ext`, `args`, `preset_support`, `post`) interpretate a mano dentro la funzione di
download: un refuso in una chiave produceva un download silenziosamente diverso,
e la lista visibile nella GUI era accoppiata alla struttura interna.

Qui ogni profilo è un `Profile` immutabile che sa costruire da sé le opzioni
yt-dlp (`ydl_opts`) dato il preset FFmpeg. La vecchia vista a dizionario annidato
(`downloader_config.FORMAT_CONFIG`) e' stata rimossa insieme al modulo: si usa
`profiles.get(categoria, etichetta)`.
"""
from __future__ import annotations

from dataclasses import dataclass

from .errors import DownloadError


class UnknownProfileError(DownloadError):
    """Categoria/etichetta inesistenti (es. profilo rimosso da una GUI vecchia)."""
    code = 'unknown_profile'
    user_message = 'Profilo di download sconosciuto'
    hint = "Riapri il selettore categoria/formato e riprova."


# Selettori yt-dlp condivisi
_AV1_SAFE = "bestvideo[vcodec^=avc1]+bestaudio[ext=m4a]/best[ext=mp4]/best"
_BEST = "bestvideo*+bestaudio/best"
_HEVC_ARGS = ('-c:v', 'libx265', '-crf', '23')
# B10: il container AVI NON accetta VP9/AV1/Opus (i codec soliti di YouTube).
# Senza ricodifica esplicita FFmpeg fa `-c copy` e il merge finale fallisce con
# "Codec ... not supported in container" DOPO aver scaricato tutto: l'utente
# perde l'intero download. mpeg4 + mp3 sono gli unici codec sempre scrivibili
# dentro un AVI.
_AVI_ARGS = ('-c:v', 'mpeg4', '-q:v', '5', '-c:a', 'mp3')


def _height_limited(max_height: int) -> str:
    """Selettore con tetto di altezza, nel formato canonico yt-dlp."""
    return (f"bestvideo[height<={max_height}]+bestaudio/"
            f"best[height<={max_height}]")


@dataclass(frozen=True)
class Profile:
    """Descrizione completa (e valida per costruzione) di un profilo di output."""

    category: str
    label: str
    fmt: str
    ext: str | None = None
    postprocessor_args: tuple[str, ...] = ()
    preset_support: bool = False
    audio_codec: str | None = None      # es. 'mp3': abilita FFmpegExtractAudio
    audio_quality: str | None = None    # es. '320'

    @property
    def key(self) -> tuple[str, str]:
        return (self.category, self.label)

    @property
    def is_audio_only(self) -> bool:
        return self.audio_codec is not None

    def ydl_opts(self, preset: str = 'medium') -> dict:
        """Opzioni yt-dlp del profilo. `preset` viene ignorato se il profilo non
        ricodifica il video (preset_support=False), come faceva il codice precedente."""
        opts: dict = {'format': self.fmt}

        if self.ext and not self.is_audio_only:
            # merge_output_format serve solo quando si uniscono flussi separati;
            # per l'estrazione audio puro pensa il post-processore all'estensione
            opts['merge_output_format'] = self.ext

        args = list(self.postprocessor_args)
        if self.preset_support and preset:
            args += ['-preset', preset]
        if args:
            opts['postprocessor_args'] = args

        if self.audio_codec:
            opts['postprocessors'] = [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': self.audio_codec,
                'preferredquality': self.audio_quality or '192',
            }]
        return opts


def _p(*args, **kwargs) -> Profile:
    return Profile(*args, **kwargs)


# Tabella dei profili. Le etichette sono quelle già note agli utenti: cambiarle
# significa cambiare i valori salvati/attesi dalla GUI, quindi vanno trattate
# come API pubblica.
_REGISTRY: tuple[Profile, ...] = (
    _p("Compatibilità (H.264)", "Android (MP4 H.264 - Compatibile)", _AV1_SAFE,
       ext='mp4', preset_support=True),
    _p("Compatibilità (H.264)", "Apple/iOS (MP4 H.264 - Compatibile)", _AV1_SAFE,
       ext='mp4', preset_support=True),

    _p("Alta Efficienza (HEVC)", "Android High-Eff (H.265 / HEVC)", _BEST,
       ext='mp4', postprocessor_args=_HEVC_ARGS, preset_support=True),
    _p("Alta Efficienza (HEVC)", "iOS High-Eff (H.265 / HEVC)", _BEST,
       ext='mp4', postprocessor_args=_HEVC_ARGS, preset_support=True),

    _p("Risoluzione", "Qualità Massima (Originale 4K/8K)", _BEST),
    _p("Risoluzione", "Professionale (MKV - Best Quality)", _BEST, ext='mkv'),
    _p("Risoluzione", "2K Alta Qualità (1440p MP4)", _height_limited(1440), ext='mp4'),
    _p("Risoluzione", "Full HD (1080p MP4)", _height_limited(1080), ext='mp4'),
    _p("Risoluzione", "HD (720p MP4)", _height_limited(720), ext='mp4'),
    _p("Risoluzione", "SD (480p MP4)", _height_limited(480), ext='mp4'),

    _p("Audio", "Solo Audio (MP3 320kbps High Quality)", "bestaudio/best",
       audio_codec='mp3', audio_quality='320'),
    _p("Audio", "Solo Audio Qualità Media (MP3 192kbps)", "bestaudio/best",
       audio_codec='mp3', audio_quality='192'),

    _p("Legacy / Altri", "Formato AVI (Compatibilità Vecchia)", _BEST, ext='avi',
       postprocessor_args=_AVI_ARGS),
    _p("Legacy / Altri", "Formato AV Universal (MP4 Stable)",
       "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best", ext='mp4'),
)

PROFILES: dict[tuple[str, str], Profile] = {p.key: p for p in _REGISTRY}


def categories() -> list[str]:
    """Categorie nell'ordine di presentazione (deduplicate mantenendo l'ordine)."""
    visti: dict[str, None] = {}
    for p in _REGISTRY:
        visti.setdefault(p.category, None)
    return list(visti)


def labels(category: str) -> list[str]:
    """Etichette di una categoria; solleva `UnknownProfileError` se ignota."""
    if category not in categories():
        raise UnknownProfileError(f"Categoria inesistente: {category!r}")
    return [p.label for p in _REGISTRY if p.category == category]


def get(category: str, label: str) -> Profile:
    """Ritrova un profilo da categoria + etichetta."""
    try:
        return PROFILES[(category, label)]
    except KeyError:
        raise UnknownProfileError(
            f"Profilo inesistente: {category!r} / {label!r}") from None


def default_for(category: str) -> Profile:
    """Primo profilo di una categoria (equivalente del comportamento GUI precedente)."""
    return get(category, labels(category)[0])
