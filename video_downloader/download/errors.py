"""Errori tipati del download.

Il modulo sostituisce il "matcha la stringa e scrivi in italiano" sparpagliato:
ogni condizione che l'utente può incontrare diventa un tipo, con tre informazioni
separate e utilizzabili dal resto dell'app:

* `code`          — stabile, per log/telemetria (mai localizzato)
* `user_message`  — frase breve in italiano, mostrabile così com'è
* `hint`          — rimedio azionabile (può essere vuoto)
* `retryable`     — se true il `DownloadService` riprova con backoff

La funzione `classify()` è l'unico punto che conosce il testo delle eccezioni di
yt-dlp: quando YouTube cambia messaggi si modifica solo lì.
"""
from __future__ import annotations


class DownloadError(Exception):
    """Base di tutti gli errori di download gestiti."""

    code = 'download_error'
    user_message = 'Errore durante il download'
    hint = ''
    retryable = False

    def __init__(self, details: str = '', *, hint: str | None = None,
                 message: str | None = None):
        self.details = (details or '').strip()
        if hint is not None:
            self.hint = hint
        # `message` permette messaggi specifici senza creare una classe per ogni
        # evenienza; l'attributo d'istanza nasconde quello di classe.
        if message is not None:
            self.user_message = message
        super().__init__(self.details or self.user_message)

    def as_text(self) -> str:
        """Riga unica per la GUI: messaggio + originale yt-dlp + rimedio."""
        testo = f"{self.user_message}"
        if self.details and self.details not in testo:
            testo += f" ({self.details[:200]})"
        if self.hint:
            testo += f" — {self.hint}"
        return testo


class RuntimeMissingError(DownloadError):
    """Nessun runtime JavaScript: la firma dei formati non è decifrabile."""
    code = 'js_runtime_missing'
    user_message = 'Manca un runtime JavaScript (Deno o Node)'
    hint = ("Installa Deno ('winget install --id denoland.deno') oppure Node, poi "
            "riavvia l'app: senza, YouTube risponde 403.")


class EngineOutdatedError(DownloadError):
    """yt-dlp troppo vecchio rispetto agli algoritmi di YouTube."""
    code = 'engine_outdated'
    user_message = 'Motore di download obsoleto'
    hint = "Aggiorna con 'pip install -U yt-dlp yt-dlp-ejs'."


class AuthorizationError(DownloadError):
    """403: URL dei formati non autorizzati (firma/PO token) o sessione non valida."""
    code = 'authorization'
    user_message = 'Download bloccato (403 Forbidden)'
    hint = ("Cause tipiche: runtime JS assente, yt-dlp obsoleto o cookie scaduti. "
            "Aggiorna il motore e verifica l'etichetta 'Motore YouTube' nella finestra.")


class BotCheckError(DownloadError):
    """YouTube chiede login o verifica umana."""
    code = 'bot_check'
    user_message = 'YouTube chiede una verifica (login o anti-bot)'
    hint = ("Seleziona un browser con cookie validi (su Windows Edge/Firefox sono più "
            "affidabili di Chrome) oppure riprova più tardi o da un'altra rete.")


class RateLimitedError(DownloadError):
    """429: troppo traffico da questo IP."""
    code = 'rate_limited'
    user_message = 'Troppe richieste a YouTube (429)'
    hint = 'YouTube ha limitato temporaneamente questo IP: attendi qualche minuto.'
    retryable = True


class DnsResolutionError(DownloadError):
    """Il resolver non traduce i CDN video."""
    code = 'dns_resolution'
    user_message = 'Nome del server non risolto (DNS)'
    hint = ("Prova a impostare DOWNLOAD_GOOGLE_DNS_ENABLED = True in config.py "
            "(è il caso per cui serve) oppure cambia DNS di sistema.")
    retryable = True


class NetworkError(DownloadError):
    """Connessione interrotta o timeout."""
    code = 'network'
    user_message = 'Connessione interrotta'
    hint = ('Rete instabile, firewall o proxy che blocca i CDN video: riprova, '
            'controlla la connessione o disattiva momentaneamente il firewall.')
    retryable = True


class FormatUnavailableError(DownloadError):
    """Il profilo scelto non esiste per questo video."""
    code = 'format_unavailable'
    user_message = 'Formato non disponibile per questo video'
    hint = "Scegli un altro profilo (es. 'Qualità Massima') e riprova."


class VideoUnavailableError(DownloadError):
    """Video rimosso, privato, con età limitata o non geograficamente accessibile."""
    code = 'video_unavailable'
    user_message = 'Video non disponibile'
    hint = 'Il video è privato, rimosso, limitato per età o non visibile da questa area.'


class CookieUnavailableError(DownloadError):
    """Cookie del browser illeggibili: NON terminale, innesca la variante senza cookie.

    Su Windows Chrome cifrera il database dei cookie (App-Bound Encryption,
    yt-dlp#7271): il video in sé non è protetto, quindi ha senso riprovare puliti."""
    code = 'cookie_unavailable'
    user_message = 'Cookie del browser illeggibili'
    hint = ("Su Windows Chrome protegge i cookie: usa Edge o Firefox, oppure "
            "imposta 'None'.")


class OutputCollisionError(DownloadError):
    """Due download paralleli hanno scritto/rinominato lo stesso file.

    Succede quando due sorgenti diverse producono lo stesso titolo (quindi lo stesso
    `%(title)s.%(ext)s`) nella stessa cartella: su Windows il rinomina finale del
    `.part` fallisce con WinError 32 perche' l'altro processo ha ancora l'handle aperto.
    Il duplicato dello STESSO URL e' invece bloccato in partenza dal servizio."""
    code = 'output_collision'
    user_message = 'Due download stavano scrivendo lo stesso file'
    hint = ('Scegli una cartella diversa per uno dei due, oppure scaricali in momenti '
            'diversi: i titoli identici generano lo stesso nome file.')


class MissingDependencyError(DownloadError):
    """Pezzo del motore non installato (yt-dlp-ejs e simili)."""
    code = 'missing_dependency'
    user_message = 'Componenti del motore mancanti'
    hint = ("Installa i componenti della challenge: "
            "'pip install -U yt-dlp yt-dlp-ejs'.")


class JobCancelled(Exception):
    """Annullamento cooperativo richiesto dall'utente (non è un errore)."""

    def __init__(self, details: str = 'Download annullato'):
        self.details = details
        super().__init__(details)


# Ordine significativo: i pattern più specifici prima di quelli generici.
_REGOLE = (
    (('sign in to confirm', 'not a bot'), BotCheckError),
    (('no supported javascript runtime', 'js runtime', 'nsig', 'could not decrypt signature'),
     RuntimeMissingError),
    (('failed to resolve', 'getaddrinfo', 'name resolution', 'nodename nor servname'),
     DnsResolutionError),
    (('http error 429', 'too many requests'), RateLimitedError),
    (('could not copy', 'cookie database', 'keyring', 'decryptionkey', 'app-bound'),
     CookieUnavailableError),
    (('yt-dlp-ejs', 'remote components', 'ejs component'), MissingDependencyError),
    (('requested format is not available', 'no formats requested', 'format not available'),
     FormatUnavailableError),
    (('video unavailable', 'private video', 'members-only', 'not available in your country',
      'age restricted', 'age_restricted'), VideoUnavailableError),
    (('unable to rename file', 'being used by another process', 'winerror 32'),
     OutputCollisionError),
    (('http error 403', '403 forbidden', 'forbidden'), AuthorizationError),
    (('timed out', 'connection reset', 'connection aborted', 'failed to establish',
      'connection broken', 'incomplete read'), NetworkError),
)


def classify(exc: BaseException) -> DownloadError:
    """Trasforma un'eccezione qualsiasi (tipicamente di yt-dlp) in un errore tipato.

    Non perde mai l'originale: finisce in `details` e quindi nel testo mostrato,
    così il debug resta possibile anche quando la classificazione è generica."""
    # DownloadCancelled arriva come BaseException: va tradotto prima di tutto
    if type(exc).__name__ == 'DownloadCancelled':
        raise JobCancelled(str(exc) or 'Download annullato')

    testo = str(exc).lower()
    for chiavi, tipo in _REGOLE:
        if any(k in testo for k in chiavi):
            return tipo(str(exc))
    return DownloadError(str(exc))


def from_cancelled_flag() -> JobCancelled:
    """Errore canonico quando l'annullamento viene rilevato fuori da yt-dlp."""
    return JobCancelled()
