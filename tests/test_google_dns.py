"""Test di google_dns.py: risolutore DNS Google (8.8.8.8/8.8.4.4) per i download.

ZERO rete: le risposte DNS sono pacchetti RFC-1035 sintetici costruiti nei test
e il trasporto UDP e' sostituito da un socket finto installato via monkeypatch.

Copertura:
- _build_query: header RD=1, QD=1 e QTYPE A/AAAA
- _parse_response: record A/AAAA, CNAME ignorata, NXDOMAIN, ident mismatch,
  pacchetto malformato, nomi compressi (pointer 0xC0)
- _query_udp (socket finto): risposta troncata (TC) -> server successivo,
  NXDOMAIN definitivo, timeout su entrambi i server -> ([], 0, 0)
- resolve: cache con TTL clampato ([30, DOWNLOAD_GOOGLE_DNS_CACHE_TTL])
- _resolved_getaddrinfo: risultati per famiglie AF_INET/AF_INET6, filtering,
  e tutti i casi delegati al DNS di sistema (IP letterali, 'localhost',
  porta non numerica, flags!=0, resolver ko, NXDOMAIN)
- scope(): patch/unpatch reference-counted di socket.getaddrinfo (anche tra thread)
- DownloadService con dns_scope_factory=google_dns.scope: avvolge l'esecuzione e
  config.DOWNLOAD_GOOGLE_DNS_ENABLED e non entra quando False
"""
import ipaddress
import socket
import threading
import time
import types

import pytest

from video_downloader import config
from video_downloader import google_dns


# ----------------------------------------------------------------------
# Costruzione pacchetti DNS sintetici (RFC 1035)
# ----------------------------------------------------------------------

def _qbytes(name):
    """Nome in formato DNS: labels <len><bytes> + terminatore 0x00."""
    out = bytearray()
    for label in name.split('.'):
        out.append(len(label))
        out.extend(label.encode())
    out.append(0)
    return bytes(out)


def _dns_resp(ident, qname='cdn.example.com', entries=(('A', '203.0.113.7', 120),),
              rcode=0, tc=False):
    """Risposta standard: header 12B + question (offset 12, per i pointer) + answers."""
    question = _qbytes(qname) + (1).to_bytes(2, 'big') + (1).to_bytes(2, 'big')
    flags0 = 0x80 | (0x02 if tc else 0)          # QR=1; RD=0 (replica server)
    pkt = bytearray()
    pkt += ident.to_bytes(2, 'big') + bytes([flags0, 0x80 | rcode])
    # NSCOUNT + ARCOUNT = 4 byte di zero: l'header completo e' esattamente 12 byte
    pkt += (1).to_bytes(2, 'big') + len(entries).to_bytes(2, 'big') + b'\x00' * 4
    pkt += question
    for kind, val, ttl in entries:
        pkt += b'\xc0\x0c'                        # nome risposta = pointer alla question
        if kind == 'A':
            pkt += (1).to_bytes(2, 'big') + (1).to_bytes(2, 'big')
            pkt += ttl.to_bytes(4, 'big') + (4).to_bytes(2, 'big')
            pkt += ipaddress.IPv4Address(val).packed
        elif kind == 'AAAA':
            pkt += (28).to_bytes(2, 'big') + (1).to_bytes(2, 'big')
            pkt += ttl.to_bytes(4, 'big') + (16).to_bytes(2, 'big')
            pkt += ipaddress.IPv6Address(val).packed
        elif kind == 'CNAME':
            target = _qbytes(val)
            pkt += (5).to_bytes(2, 'big') + (1).to_bytes(2, 'big')
            pkt += ttl.to_bytes(4, 'big') + len(target).to_bytes(2, 'big')
            pkt += target
    return bytes(pkt)


class _FakeModuleSocket:
    """Sostituto del modulo socket per _query_udp: nessuna rete reale."""
    sent = []          # [(pkt, addr)]
    timeouts = []
    last = None

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def settimeout(self, t):
        self.timeouts.append(t)

    def sendto(self, pkt, addr):
        self.sent.append((pkt, addr))
        self.last = pkt

    def recvfrom(self, n):
        if not self.queue:
            raise OSError("rete KO (simulata: coda esaurita)")
        builder = self.queue.pop(0)
        if isinstance(builder, Exception):
            raise builder
        ident = int.from_bytes(self.last[:2], 'big')
        return builder(ident), ('8.8.8.8', 53)


def _tcp_non_disponibile(*args, **kwargs):
    """Default del fake: il retry TCP (RFC 7766) sulle risposte troncate trova
    la porta 53/TCP chiusa e si passa al server successivo."""
    raise OSError("TCP non disponibile (simulato)")


def _install_fake_dns(monkeypatch, builders):
    """Attiva il socket finto con una coda di builder (pkt o exception per server).
    I builder ricevono l'ident della query effettiva (la verifica anti-spoofing
    del modulo deve superarla)."""
    _FakeModuleSocket.sent = []
    _FakeModuleSocket.timeouts = []
    _FakeModuleSocket.last = None
    _FakeModuleSocket.queue = list(builders)
    fake = types.SimpleNamespace(AF_INET=socket.AF_INET, SOCK_DGRAM=socket.SOCK_DGRAM,
                                 timeout=socket.timeout, socket=_FakeModuleSocket,
                                 create_connection=_tcp_non_disponibile)
    monkeypatch.setattr(google_dns, 'socket', fake)
    return _FakeModuleSocket


def _valid_builder(ident):
    return _dns_resp(ident)


@pytest.fixture(autouse=True)
def _dns_env(monkeypatch):
    """Servitori testati: config server DNS attendibile + cache DNS pulita."""
    google_dns.clear_cache()
    monkeypatch.setattr(config, 'DOWNLOAD_GOOGLE_DNS_SERVERS', ('8.8.8.8', '8.8.4.4'))
    monkeypatch.setattr(config, 'DOWNLOAD_GOOGLE_DNS_TIMEOUT', 1.0)
    yield
    google_dns.clear_cache()


# ----------------------------------------------------------------------
# _build_query
# ----------------------------------------------------------------------

def test_build_query_a_e_aaaa():
    for qtype, expected in ((1, b'\x00\x01'), (28, b'\x00\x1c')):
        pkt = google_dns._build_query('cdn.example.com', qtype, ident=0x1234)
        assert pkt[:2] == b'\x12\x34'          # ident
        assert pkt[2:4] == b'\x01\x00'          # RD=1
        assert pkt[4:12] == b'\x00\x01\x00\x00\x00\x00\x00\x00'  # QD=1
        assert pkt[12:] == (b'\x03cdn\x07example\x03com\x00' + expected
                            + b'\x00\x01')      # QNAME + QTYPE + QCLASS=IN


# ----------------------------------------------------------------------
# _parse_response
# ----------------------------------------------------------------------

def test_parse_response_record_a():
    resp = _dns_resp(77, entries=(('A', '203.0.113.7', 120),))
    assert google_dns._parse_response(resp, 77) == (['203.0.113.7'], 120, 0)


def test_parse_response_record_aaaa():
    resp = _dns_resp(9, entries=(('AAAA', '2001:db8::1', 60),))
    assert google_dns._parse_response(resp, 9) == (['2001:db8::1'], 60, 0)


def test_parse_response_cname_ignorata_con_a():
    # CNAME + A incompatibili nonostante? no: il resolver ricorsivo include entrambi
    resp = _dns_resp(10, entries=(('CNAME', 'target.example.net', 60),
                                  ('A', '198.51.100.9', 60)))
    ips, ttl, rcode = google_dns._parse_response(resp, 10)
    assert ips == ['198.51.100.9'] and ttl == 60 and rcode == 0


def test_parse_response_nxdomain():
    resp = _dns_resp(3, entries=(), rcode=3)
    assert google_dns._parse_response(resp, 3) == ([], 0, 3)


def test_parse_response_ident_mismatch():
    resp = _dns_resp(1)
    assert google_dns._parse_response(resp, 2) == ([], 0, None)


def test_parse_response_malformato():
    resp = _dns_resp(5)[:-6]                # troncamento netto dentro l'ultimo RR
    ips, ttl, rcode = google_dns._parse_response(resp, 5)
    assert ips == [] and rcode == 0


# ----------------------------------------------------------------------
# _query_udp (socket finto)
# ----------------------------------------------------------------------

def test_query_udp_tc_passa_al_server_successivo(monkeypatch):
    """TC sul server 1: il retry TCP (RFC 7766) trova la porta chiusa (fake di
    default) e si passa al server successivo, come prima del retry TCP."""
    sock = _install_fake_dns(monkeypatch, [
        lambda ident: _dns_resp(ident, tc=True, entries=()),   # server 1: troncato
        _valid_builder,                                        # server 2: A record
    ])
    ips, ttl, rcode = google_dns._query_udp('cdn.example.com', 1)
    assert (ips, ttl, rcode) == (['203.0.113.7'], 120, 0)
    assert [addr for _p, addr in sock.sent] == [('8.8.8.8', 53), ('8.8.4.4', 53)]


def test_query_udp_tc_riprova_su_tcp_stesso_server(monkeypatch):
    """TC sul server 1 e TCP disponibile: la stessa query viene ripetuta su
    TCP e la risposta completa arriva DALLO STESSO server (un solo UDP)."""
    ident_holder = {}

    def udp_builder(ident):
        ident_holder['id'] = ident
        return _dns_resp(ident, tc=True, entries=())     # server 1: troncato

    sock = _install_fake_dns(monkeypatch, [udp_builder])

    class _TcpFinto:
        def __init__(self, packet):
            # RFC 7766: prefisso di 2 byte con la lunghezza, poi il pacchetto
            self._buf = len(packet).to_bytes(2, 'big') + packet

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def sendall(self, data):
            pass

        def recv(self, n):
            chunk = self._buf[:n]
            self._buf = self._buf[n:]
            return chunk

    def create_connection(addr, timeout=None):
        return _TcpFinto(_dns_resp(ident_holder['id']))

    monkeypatch.setattr(google_dns.socket, 'create_connection', create_connection)

    ips, ttl, rcode = google_dns._query_udp('cdn.example.com', 1)
    assert (ips, ttl, rcode) == (['203.0.113.7'], 120, 0)
    assert [addr for _p, addr in sock.sent] == [('8.8.8.8', 53)]


def test_query_udp_nxdomain_fermata_immediata(monkeypatch):
    sock = _install_fake_dns(monkeypatch, [lambda ident: _dns_resp(ident, rcode=3, entries=())])
    assert google_dns._query_udp('inutile.example.com', 1) == ([], 0, 3)
    assert len(sock.sent) == 1                 # un solo server interrogato


def test_query_udp_timeout_entrambi_i_server(monkeypatch):
    sock = _install_fake_dns(monkeypatch, [socket.timeout("bloccato"), socket.timeout("bloccato 2")])
    assert google_dns._query_udp('cdn.example.com', 1) == ([], 0, 0)
    assert len(sock.sent) == 2


def test_query_udp_risposta_ident_sbagliata_scarta(monkeypatch):
    sock = _install_fake_dns(monkeypatch, [
        lambda _ident: _dns_resp(0xBEEF),      # ident sbagliato: scartata
        _valid_builder,
    ])
    assert google_dns._query_udp('cdn.example.com', 1)[0] == ['203.0.113.7']
    assert len(sock.sent) == 2


# ----------------------------------------------------------------------
# resolve + cache
# ----------------------------------------------------------------------

def test_resolve_cache_con_clamp_ttl(monkeypatch):
    calls = []

    def builder(ident):
        calls.append(ident)
        return _dns_resp(ident, entries=(('A', '203.0.113.5', 9999),))  # TTL enorme

    _install_fake_dns(monkeypatch, [builder] * 99)

    clock = [100.0]
    monkeypatch.setattr(google_dns.time, 'monotonic', lambda: clock[0])

    assert google_dns.resolve('cdn.example.com') == ['203.0.113.5']
    assert google_dns.resolve('cdn.example.com') == ['203.0.113.5']   # cache
    assert len(calls) == 1                                            # niente seconda query

    clock[0] = 100 + config.DOWNLOAD_GOOGLE_DNS_CACHE_TTL + 1        # scavalcato il TTL
    assert google_dns.resolve('cdn.example.com') == ['203.0.113.5']
    assert len(calls) == 2                                            # ri-interrogato

    # Il TTL servito (9999) deve restare clampato al valore di config anche
    # al secondo riempimento (l'expiry e' clock corrente + TTL clampato)
    key = ('cdn.example.com', 1)
    assert google_dns._CACHE[key][1] == clock[0] + config.DOWNLOAD_GOOGLE_DNS_CACHE_TTL


def test_resolve_cache_indipendente_per_famiglia(monkeypatch):
    calls = []

    def builder(ident):
        calls.append(1)
        return _dns_resp(ident, entries=(('A', '203.0.113.8', 300),))

    _install_fake_dns(monkeypatch, [builder] * 99)
    assert google_dns.resolve('cdn.example.com') == ['203.0.113.8']
    assert calls == [1]
    # AAAA non e' in cache (chiave distinta): andrebbe in query; senza risposte -> []
    assert google_dns.resolve('cdn.example.com', qtype=28) == []


def test_cache_limitata_evicta_le_voci_piu_vecchie():
    """La cache e' process-wide: senza tetto crescerebbe all'infinito in un
    processo long-lived. Piena, la nuova voce entra scartando la piu' vecchia."""
    google_dns.clear_cache()
    adesso = time.monotonic()
    for i in range(google_dns._CACHE_MAX):
        google_dns._cache_put((f'host{i}.example.com', 1), ('1.2.3.4',), adesso + 100 + i)
    google_dns._cache_put(('nuova.example.com', 1), ('5.6.7.8',), adesso + 200)
    assert len(google_dns._CACHE) <= google_dns._CACHE_MAX
    assert ('nuova.example.com', 1) in google_dns._CACHE
    assert ('host0.example.com', 1) not in google_dns._CACHE   # la piu' vecchia
    google_dns.clear_cache()


def test_resolve_cache_negativa_non_ripaga_i_timeout(monkeypatch):
    """B13: su reti con porta 53 bloccata verso 8.8.8.8 ogni nuovo hostname
    ripagava 2 x timeout a OGNI risoluzione (il fallback «trasparente» costava
    caro). L'esito negativo ora e' memoizzato con TTL breve."""
    fake = _install_fake_dns(monkeypatch, [])      # coda vuota: timeout su entrambi
    assert google_dns.resolve('ko.example.com') == []
    assert len(fake.sent) == 2                     # interrogati entrambi i server
    assert google_dns._CACHE[('ko.example.com', 1)][0] == ()   # voce negativa in cache

    assert google_dns.resolve('ko.example.com') == []
    assert len(fake.sent) == 2                     # secondo giro: zero query nuove

    # voce negativa cancellata: una risposta buona torna a funzionare
    google_dns.clear_cache()
    _install_fake_dns(monkeypatch, [_valid_builder])
    assert google_dns.resolve('ko.example.com') == ['203.0.113.7']


# ----------------------------------------------------------------------
# _resolved_getaddrinfo (fallback e famiglie)
# ----------------------------------------------------------------------

def _patch_original(monkeypatch):
    """Rimpiazza l'original getaddrinfo con un finto che registra le chiamate."""
    calls = []
    sentinel = [('sentinella',)]
    fake = lambda *args: calls.append(args) or sentinel
    monkeypatch.setattr(google_dns, '_ORIGINAL_GETADDRINFO', fake)
    return calls, sentinel


def test_getaddrinfo_risultati_af_inet(monkeypatch):
    calls, sentinel = _patch_original(monkeypatch)
    monkeypatch.setattr(google_dns, 'resolve', lambda host, qtype: ['93.184.216.34'])
    got = google_dns._resolved_getaddrinfo('cdn.example.com', 443)
    assert (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('93.184.216.34', 443)) in got
    assert (socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, '', ('93.184.216.34', 443)) in got
    assert calls == []                          # il sistema NON e' stato interrogato


def test_getaddrinfo_filtro_famiglia_inet6(monkeypatch):
    monkeypatch.setattr(google_dns, 'resolve', lambda host, qtype: ['2001:db8::10'])
    got = google_dns._resolved_getaddrinfo('cdn.example.com', 443, family=socket.AF_INET6,
                                           type=socket.SOCK_STREAM)
    assert got == [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                    '', ('2001:db8::10', 443, 0, 0))]


def test_getaddrinfo_famiglia_senza_record_fallback(monkeypatch):
    # A-only (IPv4): richiesta AF_INET6 -> niente risultati -> fallback di sistema
    calls, _ = _patch_original(monkeypatch)
    monkeypatch.setattr(google_dns, 'resolve', lambda host, qtype: [])

    got = google_dns._resolved_getaddrinfo('v6-solo.example.com', 443, family=socket.AF_INET6)
    assert len(calls) == 1                      # esattamente una delega
    assert got == [('sentinella',)]


@pytest.mark.parametrize("host,port,fn,ptype,proto", [
    (None, 80, 0, 0, 0),                                 # bind passivo
    (b'\xff\xfe', 443, 0, 0, 0),                         # bytes non-ASCII
    ('localhost', 80, 0, 0, 0),                          # senza punto (hosts file)
    ('cdn.example.com', 'http', 0, 0, 0),                # porta non numerica
    ('1.2.3.4', 443, 0, 0, 0),                           # IP letterale
    ('host-' + 'x' * 250 + '.tld', 443, 0, 0, 0),        # nome oltre i limiti
])
def test_getaddrinfo_deleghe_senza_dns(monkeypatch, host, port, fn, ptype, proto):
    """Nessuna query al resolver in tutti i casi speciali (costo zero)."""
    calls, sentinel = _patch_original(monkeypatch)
    resolver_calls = []
    monkeypatch.setattr(google_dns, 'resolve',
                        lambda h, qtype: resolver_calls.append(h) or [])
    assert google_dns._resolved_getaddrinfo(host, port, fn, ptype, proto, 0) == sentinel
    assert resolver_calls == []                          # mai interrogato Google DNS


def test_getaddrinfo_famiglia_non_standard_fallback(monkeypatch):
    calls, sentinel = _patch_original(monkeypatch)
    got = google_dns._resolved_getaddrinfo('cdn.example.com', 80, family=socket.AF_INET6,
                                           type=socket.SOCK_STREAM, proto=socket.IPPROTO_UDP)
    assert got == sentinel


def test_getaddrinfo_proto_non_mappato_fallback(monkeypatch):
    calls, sentinel = _patch_original(monkeypatch)
    monkeypatch.setattr(google_dns, 'resolve', lambda h, qtype: ['203.0.113.5'])
    got = google_dns._resolved_getaddrinfo('cdn.example.com', 443,
                                           type=0, proto=socket.IPPROTO_ICMP)
    assert got == sentinel


def test_getaddrinfo_fallback_su_resolver_ko(monkeypatch):
    calls, sentinel = _patch_original(monkeypatch)
    monkeypatch.setattr(google_dns, 'resolve', lambda host, qtype: [])
    got = google_dns._resolved_getaddrinfo('cdn.example.com', 443, family=socket.AF_INET)
    assert calls == [('cdn.example.com', 443, socket.AF_INET, 0, 0, 0)]
    assert got == sentinel


def test_getaddrinfo_eccezione_resolver_fallback(monkeypatch):
    """Un eccezione nel resolver gira comunque verso il fallback (mai al chiamante)."""
    calls, sentinel = _patch_original(monkeypatch)
    def boom(host, qtype=1):
        raise RuntimeError("mini-bomba")
    monkeypatch.setattr(google_dns, 'resolve', boom)
    got = google_dns._resolved_getaddrinfo('cdn.example.com', 443)
    assert got == sentinel and len(calls) == 1


# ----------------------------------------------------------------------
# scope(): patch refcounted di socket.getaddrinfo
# ----------------------------------------------------------------------

def test_scope_patch_e_restore_semplice():
    orig = google_dns._ORIGINAL_GETADDRINFO
    assert socket.getaddrinfo is orig           # pre-condizione (nessun scope attivo)
    with google_dns.scope():
        assert socket.getaddrinfo is google_dns._resolved_getaddrinfo
    assert socket.getaddrinfo is orig


def test_scope_nested_refcount():
    orig = google_dns._ORIGINAL_GETADDRINFO
    with google_dns.scope():
        with google_dns.scope():
            assert socket.getaddrinfo is google_dns._resolved_getaddrinfo
        assert socket.getaddrinfo is google_dns._resolved_getaddrinfo  # ancora patchato
    assert socket.getaddrinfo is orig


def test_scope_refcount_tra_thread():
    """Un job parallelo tiene la patch viva anche se il primo scope esce prima."""
    entered = threading.Event()
    done = threading.Event()
    orig = google_dns._ORIGINAL_GETADDRINFO

    def worker():
        with google_dns.scope():
            entered.set()
            done.wait(2)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    assert entered.wait(2)
    with google_dns.scope():
        pass                                    # l'altro core tiene il refcount > 0
    assert socket.getaddrinfo is google_dns._resolved_getaddrinfo
    done.set()
    t.join(2)
    assert socket.getaddrinfo is orig


# ---------------------------------------------------------------------------
# Integrazione con il core `download` (dalla v1.9: lo scope DNS e' iniettato nel
# DownloadService come factory, quindi si verifica l'interazione reale con
# google_dns.scope() invece di mockare YoutubeDL).
# ---------------------------------------------------------------------------

from video_downloader.download import DownloadService, EngineSettings, Job, RetryPolicy, profiles

HD = profiles.get("Risoluzione", "HD (720p MP4)")


class _BackendSonda:
    """Backend finto che registra la profondita' dello scope DNS durante l'esecuzione."""

    def __init__(self, errore=None):
        self.osservata = None
        self.titoli = []
        self.errore = errore

    def execute(self, url, *, profile_opts, settings, cookie_opts, naming, notifier,
                job, cancel_event):
        self.osservata = google_dns._DEPTH
        if self.errore:
            raise self.errore
        from video_downloader.download.engine import ExecutionResult
        return ExecutionResult(files=['/x/v.mp4'], title='v')


def _servizio(monkeypatch, enabled, backend):
    monkeypatch.setattr(config, 'DOWNLOAD_GOOGLE_DNS_ENABLED', enabled)
    return DownloadService(
        max_parallel=1,
        settings=EngineSettings(progress_interval=0.0),
        backend=backend,
        retry_policy=RetryPolicy(attempts=1, base_delay=0.0),
        dns_scope_factory=(google_dns.scope if enabled else None),
    )


def _esegui(monkeypatch, tmp_path, enabled, backend):
    svc = _servizio(monkeypatch, enabled, backend)
    try:
        job = svc.wait(svc.submit(Job(url="https://example.com/v", profile=HD,
                                      save_path=str(tmp_path / 'out'))).id, timeout=15)
    finally:
        svc.shutdown(wait=False)
    return job


def test_download_attivo_avvolge_esecuzione_nello_scope_dns(monkeypatch, tmp_path):
    assert google_dns._DEPTH == 0
    backend = _BackendSonda()
    job = _esegui(monkeypatch, tmp_path, enabled=True, backend=backend)

    assert job.state.value == 'completed'
    assert backend.osservata == 1, "durante il download lo scope DNS deve essere attivo"


def test_download_senza_flag_non_usa_lo_scope(monkeypatch, tmp_path):
    def scope_che_esploderebbe():
        raise AssertionError("Lo scope DNS non deve essere creato col flag disabilitato")

    monkeypatch.setattr(config, 'DOWNLOAD_GOOGLE_DNS_ENABLED', False)
    svc = DownloadService(max_parallel=1, settings=EngineSettings(progress_interval=0.0),
                          backend=_BackendSonda(), retry_policy=RetryPolicy(attempts=1),
                          dns_scope_factory=None)
    assert svc.dns_scope_enabled is False

    job = svc.wait(svc.submit(Job(url="https://example.com/v", profile=HD,
                                  save_path=str(tmp_path / 'out'))).id, timeout=15)
    svc.shutdown(wait=False)
    assert job.state.value == 'completed' and google_dns._DEPTH == 0


def test_interruttore_gui_accende_e_spegne_lo_scope_sul_servizio_esistente(tmp_path):
    """`set_dns_scope_factory` (interruttore DNS della GUI) vale subito, senza
    ricostruire il servizio: il job successivo passa (o non passa) dallo scope."""
    backend = _BackendSonda()
    svc = DownloadService(max_parallel=1, settings=EngineSettings(progress_interval=0.0),
                          backend=backend, retry_policy=RetryPolicy(attempts=1, base_delay=0.0),
                          dns_scope_factory=None)
    try:
        assert svc.dns_scope_enabled is False

        svc.set_dns_scope_factory(google_dns.scope)
        primo = svc.wait(svc.submit(Job(url="https://example.com/v1", profile=HD,
                                        save_path=str(tmp_path / 'out1'))).id, timeout=15)
        assert primo.state.value == 'completed'
        assert backend.osservata == 1

        svc.set_dns_scope_factory(None)
        backend.osservata = None
        secondo = svc.wait(svc.submit(Job(url="https://example.com/v2", profile=HD,
                                          save_path=str(tmp_path / 'out2'))).id, timeout=15)
        assert secondo.state.value == 'completed'
        assert backend.osservata == 0
        assert google_dns._DEPTH == 0
    finally:
        svc.shutdown(wait=False)


def test_job_in_parallelo_condivide_lo_scope_senza_andarlo_a_zero(monkeypatch, tmp_path):
    """Il refcount dello scope regge piu' download simultanei: il secondo non deve
    sbloccare il primo, e al termine di entrambi si torna a zero."""
    barriera = threading.Barrier(2, timeout=10)
    profondita = []
    lock = threading.Lock()

    class SondaBarriera:
        def execute(self, url, *, profile_opts, settings, cookie_opts, naming, notifier,
                    job, cancel_event):
            with lock:
                profondita.append(google_dns._DEPTH)
            barriera.wait()          # forza la sovrapposizione dei due job
            from video_downloader.download.engine import ExecutionResult
            return ExecutionResult(files=['/x.mp4'], title='t')

    svc = DownloadService(max_parallel=2, settings=EngineSettings(progress_interval=0.0),
                          backend=SondaBarriera(), retry_policy=RetryPolicy(attempts=1),
                          dns_scope_factory=google_dns.scope)
    jobs = [svc.submit(Job(url=f"https://example.com/{i}", profile=HD,
                           save_path=str(tmp_path / 'out'))) for i in (1, 2)]
    for j in jobs:
        svc.wait(j.id, timeout=20)
    svc.shutdown(wait=False)

    assert sorted(profondita) == [1, 2], f"refcount errato: {profondita}"
    assert google_dns._DEPTH == 0


def test_errore_del_download_lascia_la_patch_di_sistema(monkeypatch, tmp_path):
    """Anche fallendo il job la patch di socket.getaddrinfo deve essere rimossa."""
    from video_downloader.download.errors import AuthorizationError

    assert socket.getaddrinfo is google_dns._ORIGINAL_GETADDRINFO
    job = _esegui(monkeypatch, tmp_path, enabled=True,
                  backend=_BackendSonda(errore=AuthorizationError('HTTP Error 403')))

    assert job.state.value == 'failed'
    assert google_dns._DEPTH == 0
    assert socket.getaddrinfo is google_dns._ORIGINAL_GETADDRINFO,         "lo scope deve rilasciare la patch anche in caso di errore"
