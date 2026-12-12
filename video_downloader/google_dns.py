"""
video_downloader/google_dns.py — Risoluzione DNS diretta con i server di Google
(8.8.8.8 / 8.8.4.4) durante i download video.

PROBLEMA:
yt-dlp non ha un'opzione per scegliere il server DNS: le connessioni (pagine video,
playlist e soprattutto i chunk su CDN) risolvono i nomi con il resolver dell'ISP,
configurato dal sistema. Un DNS ISP che filtra, avvelena (DNS poisoning) o smista
male le query causa i sintomi classici dei download bloccati: "403 Forbidden"
sul video data, timeout sui chunk dalle CDN, pagine video irraggiungibili.

SOLUZIONE:
Durante ogni job di download (il `DownloadService` riceve questo modulo come
`dns_scope_factory`, vedi sotto) la funzione
`socket.getaddrinfo` viene patchata (con reference-counting, thread-safe) con
`_resolved_getaddrinfo`, che:
  1. interroga direttamente 8.8.8.8 / 8.8.4.4 via UDP (protocollo RFC-1035
     implementato qui, ZERO dipendenze nuove: nessun dnspython);
  2. filtra le pseudo-query (IP letterali, `localhost`, porte non numeriche,
     IDN non-ASCII, flag AI_* particolari) delegandole all'implementazione
     originale di sistema;
  3. resta in cache (chiave host+famiglia, TTL derivato dalla risposta e clampato
     a `config.DOWNLOAD_GOOGLE_DNS_CACHE_TTL`) per non interrogare su ogni socket;
  4. DELEGA AL FALLBACK L'EVENTUALE FALLIMENTO: risposta vuota, NXDOMAIN o
     errore di rete ritornano alla funzione originale di sistema, cosi un
     file `hosts`, una rete corporate che blocca la porta 53 in uscita o un
     dominio davvero inesistente continuano a funzionare (con l'errore canonico
     di sistema, `socket.gaierror`).

Ambito: SOLO durante i download (lo scope e' applicato da DownloadService attorno
all'esecuzione del backend, e solo se config.DOWNLOAD_GOOGLE_DNS_ENABLED e' vero), non
globalmente all'applicazione; le altre chiamate di rete fuori dallo scope usano
il DNS di sistema senza cambiamenti.

Nota: dentro lo scope la patch e' process-wide (sta su `socket.getaddrinfo`, non
su un singolo socket): anche le chiamate di rete collaterali — check FFmpeg,
componenti EJS remoti — passano dal resolver Google. E' innocuo: tutte hanno
il fallback di sistema, e il refcount tiene la patch finché l'ultimo job è attivo.
"""
import ipaddress
import random
import socket
import threading
import time

from video_downloader import config

# Getaddrinfo di sistema PRIMA della patch: resta il fallback al quale delegare
# tutti i casi non gestiti (costruisce anche i risultati per i casi non replicati)
_ORIGINAL_GETADDRINFO = socket.getaddrinfo

_QTYPE_A = 1      # record IPv4 (RFC 1035)
_QTYPE_AAAA = 28  # record IPv6 (RFC 3596)
_QTYPE_CNAME = 5
_CLASS_IN = 1
_DNS_PORT = 53

# --- Stato condiviso ------------------------------------------------------

_PATCH_LOCK = threading.Lock()
_DEPTH = 0                       # refcount degli scope attivi (download paralleli)

_CACHE_LOCK = threading.Lock()
_CACHE = {}                      # (host minuscolo, qtype) -> (tuple ips, expire monotonic);
                                 # la tupla VUOTA e' una voce negativa memoizzata
# B13: senza cache negativa, su reti con porta 53 bloccata verso 8.8.8.8 ogni
# nuovo hostname ripagava l'intero timeout (2 server x DOWNLOAD_GOOGLE_DNS_TIMEOUT)
# a OGNI risoluzione, ogni tentativo: il fallback "trasparente" costava caro.
# TTL breve: un ripristino del DNS remoto si vede comunque in fretta.
_NEGATIVA_TTL = 30.0
# La cache e' process-wide: senza tetto crescerebbe all'infinito in un processo
# long-lived. 512 voci coprono una sessione di download anche con playlist
# grosse; piena, si evicta la voce con la scadenza piu' vicina.
_CACHE_MAX = 512

# --- Costruzione/parsing pacchetti RFC 1035 -------------------------------


def _build_query(name, qtype, ident):
    """Pacchetto query con bit RD=1: header 12B + QNAME (labels) + QTYPE + QCLASS=IN."""
    header = ident.to_bytes(2, 'big') + b'\x01\x00' + b'\x00\x01\x00\x00\x00\x00\x00\x00'
    body = bytearray()
    for label in name.split('.'):
        lab = label.encode('ascii', 'strict')
        body.append(len(lab))
        body.extend(lab)
    if len(body) > 255:
        raise ValueError("QNAME oltre il limite DNS di 255 byte")
    body += b'\x00' + qtype.to_bytes(2, 'big') + _CLASS_IN.to_bytes(2, 'big')
    return header + bytes(body)


def _skip_name(data, off):
    """Salta un nome (label subset + eventuali pointer di compressione 0xC0xx):
    restituisce l'offset del byte subito dopo il nome."""
    while True:
        length = data[off]
        if length == 0:
            return off + 1
        if (length & 0xC0) == 0xC0:        # parentesi OBBLIGATORIE: `==` lega oltre `&`
            return off + 2
        off += 1 + length


def _parse_response(data, ident, qtype=None):
    """Parsa una risposta UDP: -> (ips, ttl_minimo, rcode).
    Raccoglie SOLO record del qtype richiesto (None = raccogli tutti): evita di
    memorizzare sotto la chiave 'AAAA' eventuali record A extra. Le eventuali
    CNAME nella sezione answer sono ignorate (non serve seguirla: il resolver
    ricorsivo di Google include nella stessa sezione i record del target)."""
    if len(data) < 12 or int.from_bytes(data[:2], 'big') != ident:
        return [], 0, None            # risposta non riconoscibile: si prova il server successivo
    rcode = data[3] & 0x0F
    qdcount = int.from_bytes(data[4:6], 'big')
    ancount = int.from_bytes(data[6:8], 'big')
    ips, ttls = [], []
    try:
        off = 12
        for _ in range(qdcount):
            off = _skip_name(data, off)
            off += 4                   # QTYPE + QCLASS
        for _ in range(ancount):
            off = _skip_name(data, off)
            rtype = int.from_bytes(data[off:off + 2], 'big')
            ttl = int.from_bytes(data[off + 4:off + 8], 'big')
            rdlen = int.from_bytes(data[off + 8:off + 10], 'big')
            rdata = bytes(data[off + 10:off + 10 + rdlen])
            off += 10 + rdlen
            wanted = qtype is None or rtype == qtype
            if wanted and rtype == _QTYPE_A and rdlen == 4:
                ips.append(str(ipaddress.IPv4Address(rdata)))
                ttls.append(ttl)
            elif wanted and rtype == _QTYPE_AAAA and rdlen == 16:
                ips.append(str(ipaddress.IPv6Address(rdata)))
                ttls.append(ttl)
            # CNAME (type 5) e altri tipi: ignorati (vedi docstring)
    except (IndexError, ValueError):
        return [], 0, rcode            # pacchetto malformato: si continua con il dopo
    return ips, (min(ttls) if ttls else 0), rcode


def _udp_exchange(server, packet, timeout_secs):
    """Scambio UDP verso un server: bytes della risposta o `None` (timeout/rete)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout_secs)
            sock.sendto(packet, (server, _DNS_PORT))
            data, _src = sock.recvfrom(4096)
        return bytes(data)
    except OSError:
        return None                    # timeout / rete assente: server successivo


def _recv_esatta(sock, n):
    """Legge esattamente `n` byte (i chunk TCP possono arrivare spezzati)."""
    chunks = []
    while n > 0:
        chunk = sock.recv(min(n, 65536))
        if not chunk:
            return None                # connessione chiusa prima del tutto
        chunks.append(chunk)
        n -= len(chunk)
    return b''.join(chunks)


def _tcp_exchange(server, packet, timeout_secs):
    """Query TCP (RFC 7766): prefisso di 2 byte con la lunghezza, poi il
    pacchetto. Serve per le risposte troncate (bit TC) dell'UDP: senza EDNS0
    il resolver UDP si ferma a 512 byte e le risposte grandi andrebbero perse."""
    try:
        with socket.create_connection((server, _DNS_PORT), timeout=timeout_secs) as sock:
            sock.sendall(len(packet).to_bytes(2, 'big') + packet)
            intestazione = _recv_esatta(sock, 2)
            if intestazione is None:
                return None
            return _recv_esatta(sock, int.from_bytes(intestazione, 'big'))
    except OSError:
        return None


def _query_udp(name, qtype, timeout_secs=None):
    """Query UDP 8.8.8.8/8.8.4.4 (in sequenza, un tentativo per server) -> (ips, ttl, rcode).
    Risposta troncata (bit TC): si ripete la stessa query su TCP (RFC 7766)
    prima di passare al server successivo. NXDOMAIN (rcode 3) e' definitivo:
    si smette subito. Timeout, porta 53 bloccata o risposte non idonee provano
    il server successivo; esauriti i server, il chiamante ricade sul DNS di
    sistema (fallback del wrapper getaddrinfo).
    """
    if timeout_secs is None:
        timeout_secs = config.DOWNLOAD_GOOGLE_DNS_TIMEOUT
    ident = random.randrange(0x10000)
    packet = _build_query(name, qtype, ident)
    for server in config.DOWNLOAD_GOOGLE_DNS_SERVERS:
        data = _udp_exchange(server, packet, timeout_secs)
        if data is None or len(data) < 12:
            continue
        if data[2] & 0x02:             # bit TC: troncata (servirebbe TCP)
            data = _tcp_exchange(server, packet, timeout_secs)
            if data is None or len(data) < 12:
                continue
        ips, ttl, rcode = _parse_response(data, ident, qtype)
        if rcode == 3:                 # NXDOMAIN: l'host non esiste (definitivo)
            return [], 0, rcode
        if ips:
            return ips, ttl, rcode
        # rcode 0 senza record puntati (es. solo CNAME senza A): server successivo
    return [], 0, 0


def resolve(name, qtype=_QTYPE_A):
    """Resolve 'example.com' -> lista di IP via DNS Google.
    Cache con TTL derivato dalla risposta (clampato alla fascia
    [30, DOWNLOAD_GOOGLE_DNS_CACHE_TTL]). Restituisce [] su fallimento: chi
    chiama gestisce da solo il fallback sul DNS di sistema."""
    name = name.rstrip('.').lower()
    key = (name, qtype)
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached and cached[1] > now:
            return list(cached[0])

    try:
        ips, ttl, _rcode = _query_udp(name, qtype)
    except ValueError:                # QNAME oltre i limiti del protocollo: fallback
        return []
    if ips:
        ttl = config.DOWNLOAD_GOOGLE_DNS_CACHE_TTL if not ttl else int(ttl)
        ttl = max(30, min(ttl, config.DOWNLOAD_GOOGLE_DNS_CACHE_TTL))
        _cache_put(key, ips, ttl)
        return list(ips)
    # Esito negativo (NXDOMAIN, timeout, solo CNAME): memoizzato brevemente come
    # voce vuota (B13). Il chiamante ricade comunque sul DNS di sistema, ma il
    # prossimo tentativo sullo STESSO nome non ripaga i timeout del remoto.
    ttl_neg = min(_NEGATIVA_TTL, float(config.DOWNLOAD_GOOGLE_DNS_CACHE_TTL))
    _cache_put(key, (), ttl_neg)
    return []


def _cache_put(key, ips, ttl):
    """Inserisce in cache rispettando `_CACHE_MAX`: prima si scartano le voci
    scadute, poi si evicta quella con la scadenza piu' vicina."""
    adesso = time.monotonic()
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            for k in [k for k, (_, exp) in _CACHE.items() if exp <= adesso]:
                del _CACHE[k]
            while len(_CACHE) >= _CACHE_MAX:
                piu_vecchia = min(_CACHE, key=lambda k: _CACHE[k][1])
                del _CACHE[piu_vecchia]
        _CACHE[key] = (tuple(ips), adesso + ttl)


def clear_cache():
    """Rimuove le entries della cache (soprattutto utile nei test)."""
    with _CACHE_LOCK:
        _CACHE.clear()


# --- getaddrinfo patchato -------------------------------------------------


def _resolved_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """Sostituto di socket.getaddrinfo attivo durante i download.
    Ogni caso non gestibile in modo esplicito DELEGA il comportamento IDENTICO
    all'originale ('fallback di sistema'): nessun caso puo' peggiorare per colpa
    nostra rispetto a prima dell'installazione della patch."""
    try:
        if host is None:                                    # bind passivo: semantica di sistema
            return _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)
        if isinstance(host, (bytes, bytearray)):
            try:
                host = bytes(host).decode('ascii')
            except UnicodeDecodeError:
                return _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)
        if (not isinstance(host, str) or not isinstance(port, int) or flags
                or '.' not in host):                        # 'localhost', nome-NetBIOS, nome host-file
            return _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)

        name_core = host.rstrip('.')
        try:
            ipaddress.ip_address(name_core)                 # IP letterale: l'originale risolve senza DNS
            return _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)
        except ValueError:
            pass

        if (not host.isascii()
                or len(name_core) > 253
                or any(not 1 <= len(label) <= 63 for label in name_core.split('.'))):
            return _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)
        if family not in (0, socket.AF_INET, socket.AF_INET6):
            return _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)

        qtype = _QTYPE_AAAA if family == socket.AF_INET6 else _QTYPE_A
        ips = resolve(name_core, qtype)
        if not ips:                                         # DNS Google ko/vuoto: sistema
            return _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)

        # Nessun canonname da compilare: qualunque flags non nullo (AI_CANONNAME
        # incluso) e' gia' stato delegato al resolver di sistema sopra, quindi
        # qui i flag sono per definizione zero e il quarto campo del risultato
        # e' '' esattamente come nell'originale (want_canon era codice morto).
        results, seen = [], set()
        for ip in ips:
            af = socket.AF_INET6 if ':' in ip else socket.AF_INET
            if family not in (0, af):
                continue
            if type == 0 and proto == 0:
                combos = ((socket.SOCK_STREAM, socket.IPPROTO_TCP),
                          (socket.SOCK_DGRAM, socket.IPPROTO_UDP))
            elif type == 0:
                if proto == socket.IPPROTO_TCP:
                    combos = ((socket.SOCK_STREAM, proto),)
                elif proto == socket.IPPROTO_UDP:
                    combos = ((socket.SOCK_DGRAM, proto),)
                else:
                    return _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)
            elif type in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
                if proto and not ((type == socket.SOCK_STREAM and proto == socket.IPPROTO_TCP) or
                                  (type == socket.SOCK_DGRAM and proto == socket.IPPROTO_UDP)):
                    return _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)
                sproto = proto or (socket.IPPROTO_TCP if type == socket.SOCK_STREAM
                                   else socket.IPPROTO_UDP)
                combos = ((type, sproto),)
            else:                                           # SOCK_RAW ecc.: semantica non replicata → sistema
                return _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)
            sockaddr = (ip, port) if af == socket.AF_INET else (ip, port, 0, 0)
            for stype, sproto in combos:
                rec = (af, stype, sproto, '', sockaddr)
                if rec not in seen:
                    seen.add(rec)
                    results.append(rec)
        return results or _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)
    except Exception:
        return _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)


# --- Scope reference-counted ----------------------------------------------


def _install():
    socket.getaddrinfo = _resolved_getaddrinfo


def _restore():
    socket.getaddrinfo = _ORIGINAL_GETADDRINFO


class _GoogleDNSScope:
    """Context manager reference-counted: i download paralleli (max
    `config.DOWNLOADER_MAX_PARALLEL`) entrano tutti nello stesso scope e la patch
    viene rimossa solo quando termina l'ULTIMO job."""

    def __enter__(self):
        global _DEPTH
        with _PATCH_LOCK:
            if _DEPTH == 0:
                _install()
            _DEPTH += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        global _DEPTH
        with _PATCH_LOCK:
            _DEPTH -= 1
            if _DEPTH == 0:
                _restore()
        return False


def scope():
    """Context manager: durante il `with` tutte le risoluzioni DNS del processo
    (yt-dlp incluso) interrogano il DNS Google con fallback di sistema."""
    return _GoogleDNSScope()
