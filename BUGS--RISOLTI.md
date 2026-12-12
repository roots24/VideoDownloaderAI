# 🐞 BUGS — registro dei bug da risolvere

Audit manuale dell'8 dicembre 2026 su `video_downloader/`.
**Stato: B1→B14 tutti risolti** — ogni fix è accompagnato dal test nuovo indicato
in «Test da aggiungere», ora presente nella suite headless (`pytest` non è più
verde sopra un bug vivo). Il file resta come storico dei fix e delle prove
eseguite. B10→B14 aggiungono un secondo audit successivo sulle stesse aree.

Gravità: 🔴 critico · 🟠 alto (funzione visibile rotta) · 🟡 medio · ⚪ basso (robustezza/doc).

Le righe di codice citate fanno riferimento alla versione in `config.APP_VERSION` = **1.10.0**
(all'audit dell'8/12/2026): dopo un fix slittano, quindi andare sempre verificato col nome della
funzione, non solo col numero di riga.

| ID | Gravità | Modulo | Sintomo per l'utente | Stato |
| --- | --- | --- | --- | --- |
| [B1](#b1--ffmpeg-riscaricato-e-sovrascritto-a-ogni-avvio) | 🔴 | `config.py` | Riscarica ~90 MB di FFmpeg a ogni avvio e sostituisce il binario dell'utente | ✅ risolto |
| [B2](#b2--barra-progresso-ferma-a-0-per-quasi-tutto-il-download) | 🟠 | `download/events.py` | Barra sempre a 0%, schiaccio a 100% solo alla fine | ✅ risolto |
| [B3](#b3--da-un-video-dentro-una-playlist-parte-lintera-playlist) | 🟠 | `app.py` | Incollando un video dentro una playlist scarica tutta la playlist | ✅ risolto |
| [B4](#b4--in-cartella-sola-lettura-il-programma-non-parte) | 🟡 | `config.py` | Installazione in cartella sola lettura: l'app non si avvia proprio | ✅ risolto |
| [B5](#b5--race-sullassegnazione-della-future-e-flicker-in-coda) | 🟡 | `download/service.py` | Righe della coda che restano su «⏳ In coda…» dopo che il download è partito | ✅ risolto |
| [B6](#b6--percorsi-dei-file-sbagliati-per-le-playlist) | 🟡 | `download/engine.py` | `job.files` di una playlist contiene i file intermedi (`.f###.m4a`) | ✅ risolto |
| [B7](#b7--pop-up-di-errore-ffmpeg-a-ogni-avvio-senza-rete) | 🟡 | `app.py` | Senza rete: finestrella «Errore FFmpeg» a ogni avvio | ✅ risolto |
| [B8](#b8--righe-della-coda-mai-liberate) | ⚪ | `app.py` | Le righe dei job conclusi restano in memoria per tutta la sessione | ✅ risolto |
| [B9](#b9--documentazione-divergente-sul-numero-di-test) | ⚪ | `README.md` / `ci.yml` | README dichiara 143 test, la CI 137 | ✅ risolto |
| [B10](#b10--profilo-avi-rotto-per-i-codec-soliti-di-youtube) | 🟠 | `download/profiles.py` | «Formato AVI» fallisce al merge finale dopo l'intero download | ✅ risolto |
| [B11](#b11--job-conclusi-mai-liberati-dai-registri-del-servizio) | 🟡 | `download/service.py` | Memoria che cresce senza limite nelle sessioni lunghe | ✅ risolto |
| [B12](#b12--etichetta-del-motore-sovrascrive-la-riga-ffmpeg--puntini-fissi) | ⚪ | `app.py` | La riga «🎬 FFmpeg:» sparisce; «…» su titoli corti | ✅ risolto |
| [B13](#b13--dns-google-senza-cache-negativa-lento-su-porta-53-bloccata) | 🟡 | `google_dns.py` | Con DNS Google attivo su rete corporate ~6 s extra per hostname | ✅ risolto |
| [B14](#b14--la-ci-non-testa-il-python-minimo-dichiarato) | ⚪ | `ci.yml` | `requires-python >=3.10` dichiarato ma la matrice parte da 3.12 | ✅ risolto |

Ordine di risoluzione consigliato: **B1 → B2 → B3 → B7 → B4 → B5 → B6 → B8 → B9**
(prima ciò che costa banda e può sovrascrivere l'installazione, poi ciò che si vede a schermo);
secondo audit eseguito e risolto in blocco: **B10 → B14**.

---

## B1 — FFmpeg riscaricato (e sovrascritto) a ogni avvio

**Gravità:** 🔴 critico · **Dove:** `video_downloader/config.py:117` e `146-156`

### Causa

```python
FFMPEG_MIN_BUILD_YEAR = 2024                            # config.py:117
...
res = subprocess.run([local_ffmpeg_exe, '-version'], ...)          # config.py:148
version_match = re.search(r'20\d{2}', res.stdout)       # config.py:151  ← guarda TUTTO l'output
if version_match and int(version_match.group()) < FFMPEG_MIN_BUILD_YEAR:    # config.py:153
    is_old = True
```

`re.search` restituisce il **primo** anno trovato nell'intero stdout, ma la prima riga di ogni
`ffmpeg -version` è `Copyright (c) 2000-<anno> the FFmpeg developers`: il primo anno è sempre
**2000**, qualunque sia la build. `is_old` diventa quindi `True` anche per FFmpeg recentissimo.

### Prova (eseguita sulla macchina di sviluppo, con il FFmpeg reale del PATH)

```
ffmpeg version 9.0.2-full_build-www.gyan.dev Copyright (c) 2000-2026 the FFmpeg developers
anno colto dal regex = 2000 -> is_old = True          # build 9.0.2 giudicata "obsoleta"
```

### Conseguenze

1. `check_and_update_ffmpeg()` scarica `ffmpeg-master-latest-win64-gpl-shared.zip` (≈90 MB) e
   **copia i binari sopra quelli dell'utente** (`shutil.copy2`, `config.py:167-171`).
2. Il README promette l'opposto — «è sostituibile a mano e persiste tra gli aggiornamenti»
   (`README.md:92`): un FFmpeg messo lì a mano viene sostituito in silenzio al primo avvio.
3. Il docstring di `check_ffmpeg_on_startup` dice «nessun alert se già aggiornato»
   (`app.py:429`) ma esce comunque `messagebox.showinfo("Successo", …)` a ogni avvio
   (`app.py:389-390`).
4. Banda e 20-60 s di I/O a ogni lancio, con rischio di intercettazione antivirus.
5. Il build BtbN scaricato riporta `git-2026-…` **prima** del copyright: dopo il primo falso
   allarme non è più giudicato vecchio. Il bug colpisce quindi chi usa un FFmpeg **proprio**
   (gyan.dev/winget, static build, copia manuale in `ffmpeg_persistent/`).

### Fix proposto

Leggere l'anno **solo dalla riga della versione**, prendendo il più recente:

```python
prima_riga = (res.stdout or '').splitlines()[0] if res.stdout else ''
anni = [int(a) for a in re.findall(r'(?:19|20)\d{2}', prima_riga)]
# Il copyright di FFmpeg parte sempre dal 2000: l'anno della build è il più alto
# presente nella riga della versione (git-YYYY-MM-DD, 7.1-YYYY-…), mai il primo
# dell'intervallo di copyright che sta più in basso nell'output.
is_old = bool(anni) and max(anni) < FFMPEG_MIN_BUILD_YEAR
```

Da valutare insieme: non sovrascrivere l'installazione quando il binario **non** è stato messo
lì dal programma (es. marker `.vdai-managed` scritto dopo un download riuscito), così la
sostituzione manuale resta davvero rispettata.

### Test da aggiungere (`tests/test_config_ffmpeg.py`)

- [x] stdout `ffmpeg version 9.0.2-full_build-www.gyan.dev Copyright (c) 2000-2026 …` → **nessun download** (mock di `urllib.request.urlopen` che solleva se invocato)
- [x] stdout `ffmpeg version git-2019-…` → download eseguito
- [x] stdout senza anni (`ffmpeg version N-12345-gabc`) → nessun download (comportamento attuale da preservare)

---

## B2 — Barra progresso ferma a 0% per quasi tutto il download

**Gravità:** 🟠 alto · **Dove:** `video_downloader/download/events.py:47-53`

### Causa

```python
total = d.get('total_bytes') or d.get('final_filesize')          # events.py:49
ratio = (downloaded / total) if (downloaded and total) else 0.0  # events.py:50
```

Manca `total_bytes_estimate`, la chiave che yt-dlp usa quando la dimensione totale non è nota
in anticipo — cioè quasi sempre su flussi DASH/HLS/frammentati, lo standard di YouTube.
yt-dlp la documenta (`yt_dlp/YoutubeDL.py:409-410`) e la popola in `common.py`, `fragment.py`,
`rtmp.py`.

### Prova

```python
ProgressSnapshot.from_hook({'status': 'downloading', 'downloaded_bytes': 5_000_000,
                            'total_bytes_estimate': 40_000_000, '_percent_str': ' 12.5% '})
# => BARRA = 0.0 | testo = 12.5% | total_bytes = None
```

L'utente legge solo il testo percentuale; la barra resta a zero e schizza a 100% sul `finished`
(`engine.py:206-210`).

### Fix proposto

```python
total = (d.get('total_bytes') or d.get('final_filesize')
         or d.get('total_bytes_estimate'))     # la stima è meglio di niente
ratio = (downloaded / total) if (downloaded and total) else 0.0
ratio = min(max(ratio, 0.0), 1.0)              # la stima può essere bassa: mai oltre il 100%
```

Il clamp è obbligatorio: con una `total_bytes_estimate` sottostimata il rapporto può superare 1
e `CTkProgressBar.set()` accetta solo valori in `0..1`.

### Test da aggiungere (`tests/test_download_core.py`)

- [x] snapshot con soli `total_bytes_estimate` → `ratio == 0.125`
- [x] `downloaded_bytes > total` (stima bassa) → `ratio <= 1.0`
- [x] `total_bytes` continua ad avere la precedenza sulla stima

---

## B3 — Da un video dentro una playlist parte l'intera playlist

**Gravità:** 🟠 alto · **Dove:** `video_downloader/app.py:352-353` (creazione del `Job`)

### Causa

```python
job = Job(url=url, profile=profilo, save_path=save_path,
          browser=browser, preset=self.preset_var.get())     # app.py:352-353
```

Il campo `Job.noplaylist` esiste (`service.py:68`) e viene onorato dal core
(`service.py:284-285`), ma la GUI non lo passa mai: resta `False`, che per yt-dlp significa
«in caso di dubbio scarica la playlist» (docstring di `YoutubeDL.params`: *noplaylist: Download
single video instead of a playlist if in doubt*).

### Sintomo

Incollare `youtube.com/watch?v=XXXX&list=PL…` — il modo normale con cui si condivide un video —
scarica **tutti** i video della playlist, non quello scelto. L'utente non ha modo di dirlo
all'app: non esiste alcun controllo.

### Fix proposto

1. Checkbox in `setup_ui`, vicino all'URL: `self.noplaylist_var = ctk.BooleanVar(value=True)`
   con etichetta «Solo questo video (ignora la playlist se l'URL ne fa parte)».
2. Passarlo al job: `Job(..., noplaylist=self.noplaylist_var.get())`.
3. Default `True` quando l'URL contiene `v=` **e** `list=`, `False` quando è solo `list=`
   (così un URL di playlist puro continua a scaricare la playlist).

### Test da aggiungere (`tests/test_gui_download_glue.py`)

- [x] con checkbox attivo il `Job` arrivato al servizio ha `noplaylist is True`
- [x] con checkbox spento il backend riceve `noplaylist` assente in `profile_opts`
      (già coperto in parte da `test_playlist_items_e_noplaylist_passano_al_backend`: estenderlo
      al percorso GUI, che oggi non lo esercita mai)

---

## B4 — In cartella sola lettura il programma non parte

**Gravità:** 🟡 medio · **Dove:** `video_downloader/config.py:102-104`, eseguito all'import da `config.py:188`

### Causa

```python
default_dir = os.path.join(app_dir(), 'ffmpeg_persistent')
os.makedirs(default_dir, exist_ok=True)      # config.py:103-104  ← nessun try/except
...
FFMPEG_BIN = get_ffmpeg_path()               # config.py:188: invoca tutto ciò all'IMPORT
```

`import video_downloader.config` ha un effetto collaterale sul filesystem (crea la cartella).
Se la cartella casa non è scrivibile — exe installato in `C:\Program Files`, checkout in sola
lettura, AV che blocca la scrittura — il `PermissionError` propagato all'import impedisce
l'avvio dell'app **senza alcun messaggio**: con `console=False` (`build.spec:91`) l'utente vede
solo un doppio click senza risposta.

### Fissaggio

- `get_ffmpeg_install_dir(): try/except OSError` → in caso di fallimento ritornare una cartella
  scrivibile (`tempfile.gettempdir()/ffmpeg_persistent`) oppure `%LOCALAPPDATA%`;
- verificare che anche `_settings_path()` e `user_settings_path` restino coerenti;
- opzione più pulita: spostare la creazione della cartella all'interno di
  `check_and_update_ffmpeg()`, lasciandola fuori dall'import.

### Test da aggiungere (`tests/test_config_ffmpeg.py`)

- [x] `os.makedirs` che solleva `PermissionError` → l'import di `config` riesce e
      `FFMPEG_BIN` vale `'ffmpeg'` (fallback nel PATH)
- [x] nessun tentativo di scrittura fuori dalla cartella casa in condizioni normali

---

## B5 — Race sull'assegnazione della future (e flicker «In coda…»)

**Gravità:** 🟡 medio · **Dove:** `video_downloader/download/service.py:192-200`

### Causa

```python
        self._jobs[job.id] = job                  # dentro "with self._lock"
        self._cancel_events[job.id] = threading.Event()
        ...
                                                    # ← il lock viene rilasciato QUI
        self._futures[job.id] = self._pool.submit(self._run_job, job, notifier)   # service.py:200
```

Il worker può partire (e concludere) **prima** che `self._futures[job.id]` sia popolato:
`cancel()` (`service.py:211`) e `wait()` (`service.py:233`) leggono `_futures` e, non
trovandola, rinunciano a qualunque azione sull'future. Con la GUI moderna (tutto sul thread Tk)
l'effetto visibile è solo estetico, ma il core è pubblico e riutilizzabile da CLI/thread propri.

Effetto collateral visibile: la GUI crea la riga, abilita «Annulla» e scrive
`update_progress(0.0, "⏳ In coda…")` (`app.py:355-358`) **dopo** il `submit`, quindi su un job
che parte subito gli eventi reali di progresso vengono dipinti prima e la scritta «In coda…»
li sovrascrive per un istante.

### Fissaggio

1. Assegnare la future **dentro** il blocco `with self._lock` (nessuna chiamata bloccante:
   `ThreadPoolExecutor.submit` non attende l'inizio del lavoro).
2. In `app.py`, scrivere «⏳ In coda…» **prima** di `service.submit(...)`.

### Test da aggiungere (`tests/test_download_service.py`)

- [x] `submit` + `cancel` immediato da un thread diverso, ripetuto N volte: nessun job resta
      `QUEUED` per sempre e `futuro.cancel()` viene effettivamente tentato
- [x] dopo `submit` `service._futures[job.id]` è già presente (invariante)

---

## B6 — Percorsi dei file sbagliati per le playlist

**Gravità:** 🟡 medio (nessun effetto sulla GUI, uno forte su chi usa il core) ·
**Dove:** `video_downloader/download/engine.py:305-309`

### Causa

```python
finali = [r.get('filepath') for r in (info.get('requested_downloads') or [])
          if r.get('filepath')]
return ExecutionResult(files=finali or files, title=titolo)
```

yt-dlp imposta `info_dict['requested_downloads']` **dentro `process_info`**, cioè per la
singola entry video (`yt_dlp/YoutubeDL.py:3146`): il dizionario di una playlist non ce l'ha.
Per le playlist `finali` è quindi vuoto e si ripiega su `files`, raccolta dagli hook di
progresso allo stato `finished`: sono i file **intermedi** del singolo stream
(`Titolo [id].f140.m4a`, `.f251.webm`), non quelli finali dopo merge/estratto audio.

### Fissaggio

Raccogliere i percorsi delle entry:

```python
def _finali(info: dict) -> list[str]:
    def da_entry(d):
        return [r.get('filepath') for r in (d.get('requested_downloads') or [])
                if r.get('filepath')]
    voci = info.get('entries')
    if isinstance(voci, list):                      # playlist: un elenco per entry
        out = [p for v in voci if isinstance(v, dict) for p in da_entry(v)]
        if out:
            return out
    return da_entry(info)
```

### Test da aggiungere (`tests/test_download_core.py`)

- [x] backend con `info` di playlist (2 entry con `requested_downloads`) → due percorsi finali,
      non i file `.f###` degli hook
- [x] video singolo: comportamento invariato (già coperto da
      `test_backend_restituisce_i_percorsi_finali_di_yt_dlp`)

---

## B7 — Pop-up di errore FFmpeg a ogni avvio senza rete

**Gravità:** 🟡 medio · **Dove:** `video_downloader/app.py:384-395` (worker) e `428-430`

### Causa del pop-up ad ogni avvio

```python
def worker():
    success, message = config.check_and_update_ffmpeg()
    if success and notify_on_success:
        self.after(0, lambda: messagebox.showinfo("Successo", message))
    elif not success and "già aggiornato" not in message:      # app.py:391
        self.after(0, lambda: messagebox.showerror("Errore", message))
```

Il check di avvio (`check_ffmpeg_on_startup`) non distingue tra «l'ho chiesto io» e «lo fa il
programma da solo»: un utente offline (o dietro firewall che blocca GitHub) riceve un
`showerror` modale **a ogni avvio**, prima ancora di poter premere START.
Il confronto sul testo (`"già aggiornato" not in message`) è inoltre fragile: basta ritoccare la
stringa in `config.py:179` perché l'avviso torni a comparire sempre.

### Fissaggio

- far tornare da `check_and_update_ffmpeg()` un terzo stato (es. `("skipped", …)` o un flag
  `aggiornabile`) invece di riconoscere il caso dal testo;
- al avvio automatico: mai `showerror`, semmai una riga nell'etichetta di stato in basso
  (`lbl_engine_health` è già lì per quello); pop-up solo quando l'utente preme
  «Update FFmpeg Engine».

### Test da aggiungere (`tests/test_gui_download_glue.py`)

- [x] esito `(False, "Errore FFmpeg: …")` chiamato all'avvio → nessun `messagebox` invocato
      (monkeypatch di `app.messagebox`)
- [x] stesso esito dal pulsante → `showerror` invocato una volta

---

## B8 — Righe della coda mai liberate

**Gravità:** ⚪ basso · **Dove:** `video_downloader/app.py:184` (`self._rows = {}`)

### Causa

Ogni job creato aggiunge una riga a `downloads_frame` e una voce in `self._rows`; nessuno le
toglie quando il job arriva a uno stato terminale. In una sessione lunga (playlist spezzate in
più invii, downloader lasciato aperto) crescono senza limite widget Tk **e** oggetti `Job`
trattenuti dal dizionario; lo scroll della coda peggiora visibilmente.

### Fissaggio

- pulsante «Svuota conclusi» nella intestazione della coda;
- oppure, nello stato terminale (`JobRowListener.on_state`), programmare la rimozione:
  `self._rows.pop(job.id, None)` + `row.destroy()` dopo qualche secondo sui soli `COMPLETED`;
- se si introduce la rimozione, l'annullamento di un job già rimosso dalla UI non deve sollevare:
  `annulla_job` usa `self._rows.get(...)` e tollera già `None`.

### Test da aggiungere (`tests/test_gui_download_glue.py`)

- [x] la pulizia rimuove la voce da `_rows` **e** chiama `destroy()` sulla riga
- [x] `annulla_job` su un id inesistente non solleva (invariante già vera, da bloccare con test)

---

## B9 — Documentazione divergente sul numero di test

**Gravità:** ⚪ basso · **Dove:** `README.md`, sezione «🧪 Test» (oggi riga 102: «**143 test**») vs
`.github/workflows/ci.yml:3` («la suite headless del programma (137 test)»)

Il numero reale è 143 (verificato con `python -m pytest tests/ -q`). Due numeri diversi nella
stessa repo sono l'anticamera di una terza versione; il conteggio inoltre cambia a ogni test
aggiunto (e i fix di questo file ne aggiungono parecchi).

### Fissaggio

Non scrivere il conteggio da nessuna parte, oppure generarlo:

```bash
python -m pytest tests/ -q --collect-only 2>&1 | Select-String 'tests collected'
```

- [x] `README.md` (sezione «🧪 Test») e `ci.yml:3` allineati (o numeri rimossi da entrambi)

---

## B10 — Profilo AVI rotto per i codec soliti di YouTube

**Gravità:** 🟠 alto · **Dove:** `download/profiles.py`, voce «Formato AVI (Compatibilità Vecchia)»

### Causa

Il profilo usava `_BEST` + `merge_output_format='avi'` **senza ricodifica**: FFmpeg fa
`-c copy` di VP9/AV1/Opus (i codec consegnati da YouTube) dentro un container AVI che non
li supporta → «Codec ... not supported in container» al merge finale, dopo aver scaricato
l'intero video. L'errore non è classificato da `classify()` → messaggio generico.

### Fissaggio

`postprocessor_args=('-c:v','mpeg4','-q:v','5','-c:a','mp3')`: gli unici codec sempre
scrivibili in AVI. Test: `test_ydl_opts_avi_ricodifica_nei_codec_del_container`.

- [x] Profilo AVI con codec validi per il container — ✅

---

## B11 — Job conclusi mai liberati dai registri del servizio

**Gravità:** 🟡 medio · **Dove:** `download/service.py`, dizionari `_jobs`/`_futures`/`_notifiers`/`_cancel_events`

B8 liberava i widget Tk con «Svuota conclusi», ma il core tratteneva Job, Future, notifier e
snapshot di progresso per tutta la vita del processo.

### Fissaggio

`DownloadService.forget_terminal()` (deduplica di `submit` già ignora i terminali: nessuna
semantica cambiata) + chiamata in fondo a `svuota_conclusi`. Test:
`test_forget_terminal_libera_i_registri_dei_job_conclusi` e versione estesa del test B8.

- [x] Registri del core liberati insieme alle righe Tk — ✅

---

## B12 — Etichetta del motore sovrascrive la riga FFmpeg + puntini fissi

**Gravità:** ⚪ basso · **Dove:** `app.py`, `check_engine_on_startup`/`_riga_stato_ffmpeg`/`on_title`

I due check di avvio scrivono la stessa etichetta con `configure` secchi: se il check FFmpeg
finisce prima, la sua riga «🎬 FFmpeg:» veniva cancellata da quella del motore. Inoltre
`on_title` appendeva «…» sempre, anche su titoli corti.

### Fissaggio

L'esito FFmpeg è memorizzato in `_stato_ffmpeg` e ricomposto da `_applica_etichetta_motore`
in qualunque ordine arrivino i due check; truncation con puntini solo oltre 40 caratteri.
Test: `test_la_riga_ffmpeg_sopravvive_alletichetta_del_motore`, test titolo esteso.

- [x] Etichetta corretta in entrambi gli ordini di arrivo — ✅

---

## B13 — DNS Google senza cache negativa: lento su porta 53 bloccata

**Gravità:** 🟡 medio · **Dove:** `google_dns.py`, `resolve()`

In cache finivano solo i successi. Su reti con porta 53 bloccata verso 8.8.8.8 — il caso in
cui il fallback «trasparente» verso il DNS di sistema deve restare indolore — ogni nuovo
hostname ripagava 2 server × `DOWNLOAD_GOOGLE_DNS_TIMEOUT` (6 s) a ogni risoluzione, a ogni
tentativo.

### Fissaggio

Voce negativa `((), scadenza)` con TTL 30 s: secondo tentativo sullo stesso nome = zero
query, si ricade subito sul resolver di sistema. Test:
`test_resolve_cache_negativa_non_ripaga_i_timeout`. Rimosso anche il codice morto
`want_canon` (qualsiasi flag non nullo è già delegato sopra, quindi lì è sempre False).

- [x] Cache negativa memoizzata e testata — ✅

---

## B14 — La CI non testa il Python minimo dichiarato

**Gravità:** ⚪ basso · **Dove:** `.github/workflows/ci.yml`, matrice `python-version`

`requires-python = '>=3.10'` e il commento in ci.yml citava «3.10 = minimo dichiarato», ma la
matrice partiva da 3.12: il supporto del minimo non era mai verificato da nessuno.

### Fissaggio

Matrice `['3.10', '3.12', '3.13']`.

- [x] 3.10 nella matrice CI — ✅

---

## Come verificare

```bash
python -m pytest tests/ -q                 # suite headless (deve restare verde)
python -m PyInstaller build.spec           # solo dopo fix che toccano config.py/build.spec
```

Riprodurre B1 senza scaricare nulla (usa il FFmpeg del PATH, nessuna scrittura nel repo):

```bash
python -c "import re,shutil,subprocess as s; out=s.run([shutil.which('ffmpeg'),'-version'],capture_output=True,text=True,errors='replace').stdout; m=re.search(r'20\d{2}',out); print(out.splitlines()[0]); print('anno colto:',m.group(),'-> is_old:',int(m.group())<2024)"
```

Riprodurre B2 (nessuna rete richiesta):

```bash
python -c "from video_downloader.download import ProgressSnapshot as P; print(P.from_hook({'downloaded_bytes':5_000_000,'total_bytes_estimate':40_000_000,'_percent_str':' 12.5% '}))"
```

## Verificato invece OK (per non rincorrere falsi positivi)

| Area | Esito |
| --- | --- |
| Varianti cookie con/senza (`engine.cookie_variants`) | corrette: chiave `cookiesfrombrowser` a tupla, catena con budget di retry pieno per variante (`service.py:289-326`) |
| Refcount dello scope DNS (`google_dns._GoogleDNSScope`) | corretto e thread-safe; la patch viene rimossa solo all'uscita dell'ultimo job, anche in caso di eccezione |
| Parsing RFC-1035 (`_build_query`/`_parse_response`/`_skip_name`) | header e offset corretti, pointer di compressione gestiti, risposte malformate inghiottite con fallback di sistema |
| Throttling eventi (`ThrottledNotifier`) | progressi compressi, stati mai persi, `terminal=True` consegna sempre l'ultimo valore |
| Annullamento cooperativo | `DownloadCancelled` sollevato negli hook (progresso **e** postprocessori): i `.part` restano riprendibili |
| Transizioni di stato (`_chiudi`) | idempotenti e riportano lo stato precedente reale, anche con `PROCESSING` in mezzo |
| `js_runtimes` | omesso (non vuoto) quando nessun runtime è trovato: non cancella il default di yt-dlp |
