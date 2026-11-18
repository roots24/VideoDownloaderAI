"""Validazione degli URL (nessuna dipendenza dal resto del pacchetto)."""
from __future__ import annotations

from urllib.parse import urlsplit


def is_valid_url(url: str) -> bool:
    """Schema HTTP(S) esplicito e almeno un host.

    I domini restano liberi: yt-dlp supporta centinaia di siti, quindi limitare la
    lista a YouTube sarebbe un errore funzionale. La vecchia regex `https?://.+`
    accettava anche `'httpx://abc'` e URL senza host, rinviando l'errore a yt-dlp."""
    try:
        parti = urlsplit(url)
    except ValueError:
        return False
    return parti.scheme in ('http', 'https') and bool(parti.netloc)
