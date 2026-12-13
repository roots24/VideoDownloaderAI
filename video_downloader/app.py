"""Multi-Video Downloader — il programma completo, autonomo e indipendente.

Nato come finestra dentro Ultimate Video Translator AI, oggi vive in questo repo
da solo e si avvia da qui:

    python -m video_downloader [--url URL] [--folder CARTELLA] [--start]

o tramite l'eseguibile dedicato `VideoDownloaderAI.exe` (build:
`python -m PyInstaller build.spec`). Nessun altro programma lo lancia o lo
importa.

Il core di download è il sottopacchetto `video_downloader/download/`
(indipendente da Tk); questo file contiene solo l'interfaccia e il collante
verso la config del programma (`video_downloader/config.py`) e `google_dns.py`.
"""
import argparse
import logging
import os
import socket
import threading
import customtkinter as ctk
from tkinter import filedialog, messagebox

from video_downloader import bootstrap
from video_downloader import config
from video_downloader import google_dns
from video_downloader.download import DownloadService, Job, JobState, profiles
from video_downloader.download.engine import EngineSettings, diagnose, detect_js_runtimes
from video_downloader.download.urls import is_valid_url

# Tema dell'interfaccia e timeout socket di processo: erano side-effect
# all'import di config.py, che pero' il core e i test importano headless (e
# google_dns.py lo importa per le costanti). Qui, dove nasce davvero il
# processo dell'app, i side-effect stanno dove appartengono.
ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")
socket.setdefaulttimeout(config.DOWNLOADER_SOCKET_TIMEOUT)

# Titolo unico del downloader (finestra + header): la versione arriva SEMPRE
# da config.APP_VERSION (fonte unica: prima era hardcode "v1.9.1" e divergeva)
DOWNLOADER_TITLE = f"ꑭ 🚀 MULTI-VIDEO DOWNLOADER ULTRA PRO v{config.APP_VERSION} By Banderivez ꑭ"

# Il limite di download simultanei non e' piu' un semaforo globale in questo file:
# lo realizza il thread pool di `download.DownloadService` (config.DOWNLOADER_MAX_PARALLEL),
# che possiede anche la coda, l'annullamento e lo stato osservabile dei job.

class JobRowListener:
    """Traduce gli eventi del core nei metodi di una riga della coda.

    E' l'unico punto in cui il pacchetto `download` incontra l'interfaccia: il core
    emette eventi su un listener generico, quindi resta utilizzabile senza Tk e
    testabile in isolamento. Il contratto della riga (`update_progress`,
    `start_merge_animation`, `set_final_status`) non cambia."""

    _FINALI = {
        JobState.COMPLETED: ('✅ Completato', 'green'),
        JobState.FAILED: (None, 'red'),          # testo preso dall'errore tipizzato
        JobState.CANCELLED: ('⛔ Annullato', '#e67e22'),
    }

    def __init__(self, job_row):
        self._row = job_row

    def on_title(self, job, title):
        t = title or 'Video'
        # I puntini di sospensione solo quando c'e' davvero un troncamento:
        # sui titoli corti erano un artefatto fisso (B12).
        testo = t if len(t) <= 40 else t[:40] + '...'
        try:
            self._row.after(0, lambda t=testo: setattr(self._row.lbl_name, 'text', t))
        except Exception:
            pass          # finestra chiusa mentre un worker stava notificando

    def on_progress(self, job, snapshot):
        self._row.update_progress(snapshot.ratio, snapshot.label)

    def on_state(self, job, previous, current):
        if current is JobState.PROCESSING:
            self._row.start_merge_animation()
            return
        esito = self._FINALI.get(current)
        if esito is None:
            return
        testo, colore = esito
        if testo is None:
            errore = getattr(job, 'error', None)
            testo = f'❌ Errore: {errore.as_text()}' if errore else '❌ Errore'
        self._row.set_final_status(testo[:420], colore)


class DownloadJobRow(ctk.CTkFrame):
    """
    Componente UI per la rappresentazione di un singolo job di download.

    RUOLO TECNICO:
    - Incapsula l'estetica della riga di download (Nome, Barra Progresso, Stato).
    - Gestisce l'animazione a 'impulso' durante la fase di merge (unione audio/video), 
      fornendo un feedback visivo all'utente mentre FFmpeg elabora i file.
    """
    def __init__(self, master, filename="Download in corso..."):
        super().__init__(master)
        self.pack(fill="x", padx=10, pady=5)
        self.is_merging = False
        self.pulse_val = 0
        self.pulse_dir = 1
        self.lbl_name = ctk.CTkLabel(self, text=filename, font=("Roboto", 12), width=200, anchor="w")
        self.lbl_name.pack(side="left", padx=10, pady=5)
        self.progress_bar = ctk.CTkProgressBar(self, width=200)
        self.progress_bar.set(0)
        self.progress_bar.pack(side="left", padx=10, pady=5)
        self.lbl_status = ctk.CTkLabel(self, text="0%", font=("Roboto", 12), width=100)
        self.lbl_status.pack(side="left", padx=10, pady=5)
        # Annullamento cooperativo: l'evento del job viene letto negli hook di yt-dlp,
        # quindi il file .part resta su disco e sara' riprendibile.
        self._on_cancel = None
        self.btn_cancel = ctk.CTkButton(self, text="Annulla", width=70, height=24,
                                        fg_color="#c0392b", hover_color="#922b21",
                                        state="disabled", command=self._click_cancel)
        self.btn_cancel.pack(side="left", padx=(6, 0), pady=5)

    def _click_cancel(self):
        if self._on_cancel:
            self._on_cancel()

    def enable_cancel(self, callback):
        """Abilita il pulsante Annulla legandolo al job corrispondente."""
        self._on_cancel = callback
        self.after(0, lambda: self.btn_cancel.configure(state="normal"))

    def set_cancelling(self):
        """Segnala che l'annullamento e' richiesto (il job chiude al prossimo hook)."""
        self.after(0, lambda: self.lbl_status.configure(text="⏹ Annullamento...",
                                                        text_color="#e67e22"))

    def update_progress(self, percent, text):
        self.after(0, lambda: self.progress_bar.set(percent))
        self.after(0, lambda: self.lbl_status.configure(text=text))

    def start_merge_animation(self):
        self.is_merging = True
        self.after(0, lambda: self.lbl_status.configure(text="⚙️ Merging...", text_color="#3498db"))
        # L'animazione parte dal thread del downloader ma viene eseguita sul main thread
        self.after(0, self._animate_pulse)

    def _animate_pulse(self):
        if not self.is_merging: return
        self.pulse_val += 0.05 * self.pulse_dir
        if self.pulse_val >= 0.9 or self.pulse_val <= 0.1: self.pulse_dir *= -1
        self.progress_bar.set(self.pulse_val)
        self.after(50, self._animate_pulse)

    def stop_merge_animation(self, mark_complete=True):
        self.is_merging = False
        if mark_complete:
            self.after(0, lambda: self.progress_bar.set(1.0))

    def set_final_status(self, text, color="green"):
        # La barra arriva al 100% SOLO in caso di successo: su errore l'animazione
        # si ferma ma la percentuale non deve mostrare un completamento fittizio.
        self.stop_merge_animation(mark_complete=(color == "green"))
        self.after(0, lambda: self.lbl_status.configure(text=text, text_color=color))
        # A job concluso l'annullamento non ha piu' significato
        self.after(0, lambda: self.btn_cancel.configure(state="disabled"))

class YoutubeDownloaderGUI(ctk.CTkToplevel):
    """
    Interfaccia per il modulo di download multi-video.

    ARCHITETTURA TECNICA:
    - Raccoglie i parametri (Browser, Categoria/Formato, Preset FFmpeg, cartella) e
      costruisce un `download.Job`, passato al `DownloadService`.
    - NON crea piu' thread propri: coda, limite di parallelismo e annullamento sono
      responsabilita' del servizio; gli aggiornamenti arrivano tramite
      `JobRowListener`, unico punto che traduce gli eventi del core nei metodi riga.
    - Il motore anti-403 (runtime JavaScript + componenti EJS) viene diagnosticato
      all'avvio e mostrato a schermo: senza, YouTube risponde 403.
    - Integrazione con `config.py` per l'aggiornamento dinamico del motore FFmpeg.

    PREFILL (`--url` / `--folder` della CLI): i campi vengono compilati all'apertura;
    il download parte solo con un click su START (o con `--start`), mai da solo.
    """
    def __init__(self, prefill_url='', prefill_folder=''):
        super().__init__()
        self.title(DOWNLOADER_TITLE)
        # Dimensione ottimizzata per la maggior parte degli schermi
        self.geometry("750x900") 
        # (il tema dark/blue è già impostato da config.py all'import)

        self.browser_var = ctk.StringVar(value="chrome")
        self.selected_category = ctk.StringVar(value="Risoluzione")
        self.selected_format = ctk.StringVar(value="") 
        self.preset_var = ctk.StringVar(value="medium")
        # Interruttore DNS: parte dalla preferenza salvata (config la rilegge
        # all'avvio), non dal default scritto in config.py
        self.google_dns_var = ctk.BooleanVar(value=bool(config.DOWNLOAD_GOOGLE_DNS_ENABLED))

        # Mappa job_id -> riga UI, per l'annullamento mirato
        self._rows = {}
        self._service = None
        # Esito del check FFmpeg all'avvio, ricomposto nell'etichetta del motore
        # quando arriva dopo (B12: in ordine inverso veniva sovrascritto).
        self._stato_ffmpeg = ''
        # Idem per il bootstrap dipendenze (stessa ricomposizione).
        self._stato_bootstrap = ''
        self.protocol("WM_DELETE_WINDOW", self.on_close)

        self.setup_ui()
        # Prefill da riga di comando: la cartella sostituisce il default (cwd),
        # l'URL compila il campo. L'eventuale --start è gestito in run_standalone.
        if prefill_folder:
            self.entry_path.delete(0, "end")
            self.entry_path.insert(0, prefill_folder)
        if prefill_url:
            self.entry_url.insert(0, prefill_url)
            self._aggiorna_default_playlist()
        threading.Thread(target=self.check_ffmpeg_on_startup, daemon=True).start()

    def setup_ui(self):
        # Usiamo un frame principale per gestire meglio i pesi e l'espansione
        self.main_container = ctk.CTkFrame(self, fg_color="transparent")
        self.main_container.pack(fill="both", expand=True, padx=20, pady=10)

        # --- HEADER (Più compatto) ---
        self.header_frame = ctk.CTkFrame(self.main_container, fg_color="transparent")
        self.header_frame.pack(pady=(10, 15), fill="x")
        ctk.CTkLabel(self.header_frame, text=DOWNLOADER_TITLE.replace("DOWNLOADER ", "DOWNLOADER\n", 1), font=("Roboto", 24, "bold"), justify="center").pack()

        # --- PANEL IMPOSTAZIONI (Grid) ---
        self.settings_panel = ctk.CTkFrame(self.main_container)
        self.settings_panel.pack(fill="x", pady=5)
        ctk.CTkLabel(self.settings_panel, text="⚙️ CONFIGURAZIONE", font=("Roboto", 13, "bold"), text_color="gray").grid(row=0, column=0, columnspan=2, pady=(10, 5), padx=20, sticky="w")

        ctk.CTkLabel(self.settings_panel, text="🌐 Browser:", font=("Roboto", 13)).grid(row=1, column=0, padx=20, pady=5, sticky="e")
        self.browser_menu = ctk.CTkOptionMenu(self.settings_panel, values=["chrome", "firefox", "edge", "brave", "safari", "None"], variable=self.browser_var, width=250)
        self.browser_menu.grid(row=1, column=1, padx=20, pady=5, sticky="w")

        ctk.CTkLabel(self.settings_panel, text="📂 Categoria:", font=("Roboto", 13)).grid(row=2, column=0, padx=20, pady=5, sticky="e")
        categories = profiles.categories()
        self.category_menu = ctk.CTkOptionMenu(self.settings_panel, values=categories, command=self.update_format_list, variable=self.selected_category, width=250)
        self.category_menu.grid(row=2, column=1, padx=20, pady=5, sticky="w")

        ctk.CTkLabel(self.settings_panel, text="🎨 Formato:", font=("Roboto", 13)).grid(row=3, column=0, padx=20, pady=5, sticky="e")
        self.sub_format_menu = ctk.CTkOptionMenu(self.settings_panel, values=[], command=self.on_format_selected, variable=self.selected_format, width=250)
        self.sub_format_menu.grid(row=3, column=1, padx=20, pady=5, sticky="w")

        ctk.CTkLabel(self.settings_panel, text="⚡ Preset FFmpeg:", font=("Roboto", 13)).grid(row=4, column=0, padx=20, pady=5, sticky="e")
        self.preset_menu = ctk.CTkOptionMenu(self.settings_panel, values=["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"], variable=self.preset_var, width=250)
        self.preset_menu.grid(row=4, column=1, padx=20, pady=5, sticky="w")

        # DNS Google: default spento (vedi il commento in config.py), ma l'utente
        # puo' accenderlo se il DNS del provider filtra o avvelena le risoluzioni.
        # La scelta vale dai tentativi successivi e viene salvata su disco.
        ctk.CTkLabel(self.settings_panel, text="🌐 DNS Google:", font=("Roboto", 13)).grid(row=5, column=0, padx=20, pady=5, sticky="e")
        self.dns_switch = ctk.CTkSwitch(self.settings_panel, text="8.8.8.8 / 8.8.4.4 nei download",
                                        variable=self.google_dns_var, command=self.on_google_dns_toggled,
                                        font=("Roboto", 12), width=250)
        self.dns_switch.grid(row=5, column=1, padx=20, pady=5, sticky="w")

        self.update_format_list("Risoluzione")

        # --- INPUT PANEL (Più compatto) ---
        self.input_panel = ctk.CTkFrame(self.main_container)
        self.input_panel.pack(fill="x", pady=5)
        
        self.url_frame = ctk.CTkFrame(self.input_panel, fg_color="transparent")
        self.url_frame.pack(padx=20, pady=(15, 5), fill="x")
        ctk.CTkLabel(self.url_frame, text="🔗 URL Video o Playlist:", font=("Roboto", 13, "bold")).pack(anchor="w")
        self.entry_url_container = ctk.CTkFrame(self.url_frame, fg_color="transparent")
        self.entry_url_container.pack(fill="x", pady=5)
        self.entry_url = ctk.CTkEntry(self.entry_url_container, placeholder_text="https://...", height=32)
        self.entry_url.pack(side="left", fill="x", expand=True, padx=(0, 10))
        ctk.CTkButton(self.entry_url_container, text="Incolla", width=80, height=32, command=self.paste_url).pack(side="right")
        # B3: incollare il link "normale" di un video dentro una playlist
        # (watch?v=..&list=PL..) scaricava TUTTA la playlist: `Job.noplaylist`
        # esisteva ma la GUI non lo passava mai. Il default segue l'URL
        # (video singolo -> True, playlist pura -> False) e l'utente puo'
        # sempre correggere con la checkbox.
        self.noplaylist_var = ctk.BooleanVar(value=True)
        self.only_video_check = ctk.CTkCheckBox(
            self.url_frame,
            text="Solo questo video (ignora la playlist se l'URL ne fa parte)",
            variable=self.noplaylist_var, font=("Roboto", 12))
        self.only_video_check.pack(anchor="w", pady=(0, 5))
        self.entry_url.bind('<KeyRelease>', self._aggiorna_default_playlist)

        self.path_frame = ctk.CTkFrame(self.input_panel, fg_color="transparent")
        self.path_frame.pack(padx=20, pady=(5, 15), fill="x")
        ctk.CTkLabel(self.path_frame, text="📁 Cartella di salvataggio:", font=("Roboto", 13, "bold")).pack(anchor="w")
        self.entry_path_container = ctk.CTkFrame(self.path_frame, fg_color="transparent")
        self.entry_path_container.pack(fill="x", pady=5)
        self.entry_path = ctk.CTkEntry(self.entry_path_container, height=32)
        self.entry_path.insert(0, os.getcwd())
        self.entry_path.pack(side="left", fill="x", expand=True, padx=(0, 10))
        ctk.CTkButton(self.entry_path_container, text="Scegli Cartella...", width=120, height=32, command=self.browse_folder).pack(side="right")

        # --- AZIONE PRINCIPALE ---
        self.btn_download = ctk.CTkButton(self.main_container, text="START DOWNLOAD", font=("Roboto", 18, "bold"), height=50, width=300, fg_color="#2ecc71", hover_color="#27ae60", command=self.start_download)
        self.btn_download.pack(pady=15)

        # --- CODA DOWNLOADS (L'unica area che si espande e contrae) ---
        coda_header = ctk.CTkFrame(self.main_container, fg_color="transparent")
        coda_header.pack(pady=(10, 0), fill="x", padx=30)
        ctk.CTkLabel(coda_header, text="📥 CODA DOWNLOAD ATTIVI", font=("Roboto", 15, "bold"), text_color="gray").pack(side="left")
        # B8: le righe dei job conclusi restavano in memoria e sullo scroll per
        # tutta la sessione; questo pulsante le libera.
        self.btn_svuota_conclusi = ctk.CTkButton(coda_header, text="🧹 Svuota conclusi", width=150,
                                                 height=26, fg_color="transparent", border_width=1,
                                                 command=self.svuota_conclusi)
        self.btn_svuota_conclusi.pack(side="right")
        self.downloads_frame = ctk.CTkScrollableFrame(self.main_container, width=650, height=280)
        self.downloads_frame.pack(padx=30, pady=10, fill="both", expand=True)

        # --- FOOTER (Sempre in fondo) ---
        self.btn_update_ffmpeg = ctk.CTkButton(self.main_container, text="Update FFmpeg Engine", font=("Roboto", 12), fg_color="transparent", border_width=1, command=self.check_and_update_ffmpeg)
        self.btn_update_ffmpeg.pack(pady=(0, 6))

        # Stato del motore anti-403 di YouTube: per decifrare gli URL dei formati
        # servono un runtime JavaScript (Deno/Node) e i componenti yt-dlp-ejs.
        # Senza, ogni download fallisce con "403 Forbidden" senza che l'utente
        # capisca perche': la condizione viene mostrata qui all'avvio.
        self.lbl_engine_health = ctk.CTkLabel(self.main_container, text="⏳ Verifica motore YouTube...",
                                              font=("Roboto", 11), wraplength=680, justify="left",
                                              text_color="gray")
        self.lbl_engine_health.pack(pady=(0, 10))
        threading.Thread(target=self.check_engine_on_startup, daemon=True).start()

    def update_format_list(self, category):
        formats = profiles.labels(category)
        self.sub_format_menu.configure(values=formats)
        self.sub_format_menu.set(formats[0])
        self.selected_format.set(formats[0])
        self.on_format_selected(formats[0])

    def on_format_selected(self, choice):
        """Abilita il selettore preset FFmpeg solo per i profili che ricodificano."""
        self.selected_format.set(choice)
        profilo = profiles.get(self.selected_category.get(), choice)
        self.preset_menu.configure(state="normal" if profilo.preset_support else "disabled")

    def on_google_dns_toggled(self):
        """Applica subito la scelta del DNS Google e la salva per i prossimi avvii.

        Il servizio gia' creato viene aggiornato in loco (`set_dns_scope_factory`):
        ricostruirlo butterebbe via coda e job in corso. Se non esiste ancora,
        `from_config` leggera' la costante appena aggiornata."""
        abilitato = bool(self.google_dns_var.get())
        salvato = config.set_google_dns_enabled(abilitato)
        if self._service is not None:
            self._service.set_dns_scope_factory(google_dns.scope if abilitato else None)
        if not salvato:
            messagebox.showwarning(
                "Preferenza non salvata",
                "Il DNS Google e' stato cambiato per questa sessione, ma non e' stato "
                "possibile scriverlo su disco: al prossimo avvio tornera' il valore "
                "precedente.")

    @property
    def service(self) -> DownloadService:
        """Servizio di download della finestra: coda, parallelita' e annullamento.

        Costruito da `config.py` tramite `DownloadService.from_config`; lo scope DNS
        e' offerto ma usato solo se il flag e' attivo (vedi commento in config.py).
        L'interruttore della GUI puo' cambiarlo anche dopo: `on_google_dns_toggled`
        chiama `set_dns_scope_factory`."""
        if self._service is None:
            self._service = DownloadService.from_config(
                config, dns_scope_factory=google_dns.scope)
        return self._service

    @staticmethod
    def _default_noplaylist_per(url: str) -> bool:
        """URL di sola playlist (`list=` senza `v=`) -> scarica la playlist;
        in ogni altro caso (video singolo, video dentro playlist) -> solo il
        video scelto. E' il default della checkbox B3, non un vincolo: l'utente
        puo' cambiarlo a mano."""
        return 'list=' not in url or 'v=' in url

    def _aggiorna_default_playlist(self, *_):
        """Aggiorna il default della checkbox quando cambia l'URL (digitazione,
        Incolla, prefill da CLI)."""
        try:
            self.noplaylist_var.set(self._default_noplaylist_per(self.entry_url.get()))
        except Exception:
            pass          # finestra chiusa durante l'aggiornamento

    def start_download(self):
        """Mette in coda un job: la GUI non gestisce ne' thread ne' concorrenza.

        FLUSSO:
        1. Validazione URL (`is_valid_url`) e del profilo selezionato.
        2. Creazione della riga UI, collegata al job per l'annullamento.
        3. `DownloadService.submit`: il servizio decide quando eseguire in base al
           limite di parallelismo; lo stato arriva dagli eventi del listener.
        """
        url = self.entry_url.get().strip()
        if not is_valid_url(url):
            return messagebox.showerror("Errore", "Inserisci un URL valido!")

        save_path = self.entry_path.get().strip() or os.getcwd()
        browser = None if self.browser_var.get() == "None" else self.browser_var.get()

        try:
            profilo = profiles.get(self.selected_category.get(), self.selected_format.get())
            service = self.service
        except Exception as e:
            return messagebox.showerror("Errore", f"Configurazione di download non valida: {e}")

        job = Job(url=url, profile=profilo, save_path=save_path,
                  browser=browser, preset=self.preset_var.get(),
                  noplaylist=self.noplaylist_var.get())

        # B5: la scritta "In coda..." deve essere dipinta PRIMA del submit:
        # su un job che parte subito, gli eventi reali di progresso arriverebbero
        # prima e verrebbero sovrascritti dall'etichetta di attesa.
        job_row = DownloadJobRow(self.downloads_frame, filename="Inizializzazione...")
        job_row.enable_cancel(lambda: self.annulla_job(job.id))
        self._rows[job.id] = job_row
        job_row.update_progress(0.0, "⏳ In coda...")

        try:
            service.submit(job, JobRowListener(job_row))
        except ValueError as e:
            # URL gia' in coda: si rimuove la riga creata prima di sapere del duplicato
            row_da_rimuovere = self._rows.pop(job.id, None)
            if row_da_rimuovere is not None:
                row_da_rimuovere.destroy()
            return messagebox.showwarning("Gia' in coda", str(e))

    def annulla_job(self, job_id):
        """Richiede l'annullamento cooperativo di un job in coda o in esecuzione."""
        if self.service.cancel(job_id):
            riga = self._rows.get(job_id)
            if riga is not None:
                riga.set_cancelling()

    def paste_url(self):
        try:
            self.entry_url.delete(0, "end"); self.entry_url.insert(0, self.clipboard_get())
            self._aggiorna_default_playlist()
        except Exception as e: messagebox.showerror("Errore", f"Impossibile incollare: {e}")

    def browse_folder(self):
        folder = filedialog.askdirectory()
        if folder: self.entry_path.delete(0, "end"); self.entry_path.insert(0, folder)

    def _run_ffmpeg_check(self, notify_on_success=True, button=None, all_avvio=False,
                          force=False):
        """Esegue config.check_and_update_ffmpeg() in background (mai bloccare la UI)
        e notifica l'esito sul thread UI. `button` (se presente) viene riabilitato a
        fine operazione; `all_avvio` presenta l'esito senza dialoghi (B7); `force`
        sostituisce anche un FFmpeg installato a mano (pulsante)."""
        def worker():
            esito = config.check_and_update_ffmpeg(force=force)
            try:
                self.after(0, lambda: self._notifica_esito_ffmpeg(
                    esito, notify_on_success=notify_on_success, button=button,
                    all_avvio=all_avvio))
            except Exception:
                pass      # finestra chiusa mentre il worker stava notificando

    def _notifica_esito_ffmpeg(self, esito, notify_on_success=True, button=None,
                               all_avvio=False):
        """Presenta l'esito del check FFmpeg senza riconoscerlo dal testo del
        messaggio (B7): e' il terzo valore della terna a dire cosa e' successo
        ('updated' | 'uptodate' | 'skipped' | 'error').

        All'avvio automatico NON si mostra mai un dialogo — un utente offline
        riceveva un `showerror` modale a ogni lancio, prima di poter premere
        START: l'informazione (solo se c'e' qualcosa da dire) finisce
        nell'etichetta di stato del motore. I pop-up restano solo per la
        richiesta esplicita del pulsante "Update FFmpeg Engine"."""
        successo, messaggio, genere = esito
        if all_avvio:
            if genere in ('updated', 'skipped', 'error'):
                self._riga_stato_ffmpeg(messaggio)
        elif genere == 'error':
            messagebox.showerror("Errore", messaggio)
        elif genere in ('updated', 'skipped') and notify_on_success:
            messagebox.showinfo("Successo", messaggio)
        # 'uptodate' resta silenzioso anche dal pulsante (comportamento storico)
        if button is not None:
            button.configure(state="normal", text="Update FFmpeg Engine")

    def _riga_stato_ffmpeg(self, messaggio):
        """Aggiunge una riga all'etichetta di stato del motore (l'avvio non
        interrompe con dialoghi: B7). Il messaggio viene anche memorizzato:
        se il check del motore si concludera' dopo, la riga FFmpeg verra'
        ricomposta da `_applica_etichetta_motore` invece di sparire per
        sovrascrittura (B12)."""
        self._stato_ffmpeg = messaggio
        self._applica_riga_stato('🎬 FFmpeg', messaggio)

    def _riga_stato_bootstrap(self, messaggio):
        """Riga di stato del bootstrap dipendenze (stessa filosofia di FFmpeg:
        memorizzata e ricomposta se il check del motore arriva dopo)."""
        self._stato_bootstrap = messaggio
        self._applica_riga_stato('📦', messaggio)

    def _applica_riga_stato(self, prefisso, messaggio):
        """Aggiunge `prefisso: messaggio` all'etichetta di stato del motore."""
        def applica():
            try:
                corrente = str(self.lbl_engine_health.cget("text"))
                self.lbl_engine_health.configure(text=f"{corrente}\n{prefisso}: {messaggio}")
            except Exception:
                pass      # finestra chiusa mentre il worker stava notificando
        self.after(0, applica)

    def svuota_conclusi(self):
        """Rimuove dalla coda le righe dei job conclusi (B8): libera i widget Tk
        e i riferimenti ai job terminati. I job in coda o in esecuzione restano.
        Ritorna quante righe sono state rimosse."""
        rimossi = 0
        for job_id in list(self._rows):
            job = self._service.get(job_id) if self._service is not None else None
            if job is not None and not job.state.terminal:
                continue
            riga = self._rows.pop(job_id, None)
            if riga is not None:
                try:
                    riga.destroy()
                except Exception:
                    pass  # widget gia' distrutto con la finestra
            rimossi += 1
        if self._service is not None:
            # B11: liberare anche i registri del core (Job, Future, notifier,
            # snapshot), non solo i widget Tk: senza questo il servizio
            # accumula job conclusi per tutta la sessione.
            self._service.forget_terminal()
        return rimossi

    def on_close(self):
        """Chiude la finestra fermando i download in corso.

        Il `DownloadService` usa un ThreadPoolExecutor, le cui NON sono daemon: senza
        questo spegnimento la chiusura dell'app resterebbe bloccata in attesa dei job."""
        try:
            if self._service is not None:
                self._service.shutdown(wait=False)
        except Exception:
            pass
        self.destroy()

    def check_engine_on_startup(self):
        """Verifica in background le condizioni del motore YouTube (runtime JS,
        componenti EJS, versione yt-dlp) e le riporta nell'etichetta di stato."""
        try:
            avvisi = diagnose(EngineSettings.from_config(config))
        except Exception as e:  # la diagnosi non deve mai far cadere l'app
            avvisi = [f"Diagnosi motore non disponibile: {e}"]
        if avvisi:
            testo = "⚠️ Motore YouTube — possibili download bloccati (403):\n" + "\n".join(f"• {a}" for a in avvisi)
            colore = "#e67e22"
        else:
            runtime = ", ".join(detect_js_runtimes(EngineSettings.from_config(config)) or {}) or "nessuno"
            testo = f"✅ Motore YouTube: pronto (JavaScript runtime: {runtime})"
            colore = "#2ecc71"
        try:
            self.after(0, lambda: self._applica_etichetta_motore(testo, colore))
        except Exception:
            pass  # finestra chiusa durante la verifica

    def _applica_etichetta_motore(self, testo, colore):
        """Scrive l'etichetta del motore ricomponendo le righe gia' arrivate
        (FFmpeg, bootstrap dipendenze): un `configure` secco del check motore
        le cancellava quando i check di avvio finivano in ordine inverso
        (B12)."""
        try:
            if self._stato_ffmpeg:
                testo = f"{testo}\n🎬 FFmpeg: {self._stato_ffmpeg}"
            if self._stato_bootstrap:
                testo = f"{testo}\n📦 {self._stato_bootstrap}"
            self.lbl_engine_health.configure(text=testo, text_color=colore)
        except Exception:
            pass      # finestra chiusa durante la verifica

    def check_ffmpeg_on_startup(self):
        """Verifica l'aggiornamento di FFmpeg all'avvio: nessun dialogo, mai —
        neppure su successo o su errore di rete (B7); al massimo una riga
        nell'etichetta di stato."""
        self._run_ffmpeg_check(notify_on_success=False, all_avvio=True)

    def check_and_update_ffmpeg(self):
        """Pulsante "Update FFmpeg Engine": check in background + riabilitazione
        pulsante. `force=True`: la richiesta esplicita sostituisce anche un
        FFmpeg installato a mano senza marker (B1)."""
        self.btn_update_ffmpeg.configure(state="disabled", text="⏳ Aggiornamento...")
        self._run_ffmpeg_check(notify_on_success=True, button=self.btn_update_ffmpeg,
                               force=True)


# ==============================================================================
# APPLICAZIONE AUTONOMA — punto di ingresso proprio
# ==============================================================================

def _bootstrap_avvio(win):
    """Verifica dipendenze all'avvio (solo da sorgente: nella build frozen
    viaggiano nel bundle — la scelta sta in `bootstrap.controlla_avvio`).
    In background come gli altri check di avvio: se mancano, pip install e
    esito nella riga "📦" dell'etichetta di stato, mai un blocco della finestra."""
    def notifica(testo):
        try:
            win.after(0, lambda t=testo: win._riga_stato_bootstrap(t))
        except Exception:
            pass      # finestra chiusa mentre il bootstrap stava notificando

    bootstrap.controlla_avvio(notifica=notifica)


def run_standalone(argv=None):
    """Avvia il downloader come applicazione autonoma (processo proprio).

        python -m video_downloader [--url URL] [--folder CARTELLA] [--start]

    La finestra è un `CTkToplevel`: in standalone viene creata sotto una root Tk
    nascosta e la sua chiusura termina il processo (da Toplevel incorporato
    `on_close` si limitava a distruggere la finestra)."""
    parser = argparse.ArgumentParser(
        prog='VideoDownloaderAI',
        description=f'Multi-Video Downloader — applicazione autonoma v{config.APP_VERSION}')
    parser.add_argument('--url', default='', help='URL del video o playlist da precaricare')
    parser.add_argument('--folder', default='', help='cartella di salvataggio iniziale')
    parser.add_argument('--start', action='store_true',
                        help='avvia subito il download dell\'URL precaricato')
    args = parser.parse_args(argv)

    config.setup_logging()
    logging.getLogger(__name__).info("avvio VideoDownloaderAI v%s", config.APP_VERSION)

    root = ctk.CTk()          # radice nascosta: la finestra visibile è il Toplevel
    root.withdraw()
    win = YoutubeDownloaderGUI(prefill_url=args.url, prefill_folder=args.folder)

    _chiudi_finestra = win.on_close

    def _esci():
        _chiudi_finestra()    # ferma il DownloadService (thread pool non-daemon)
        root.destroy()        # in standalone la finestra è tutta l'app

    win.protocol('WM_DELETE_WINDOW', _esci)

    # Bootstrap dipendenze (no-op nella build frozen): parte in background,
    # come i check FFmpeg e motore YouTube.
    threading.Thread(target=_bootstrap_avvio, args=(win,), daemon=True).start()

    if args.start and args.url:
        # Leggermente dopo il primo giro di mainloop: i check di avvio (FFmpeg,
        # motore YouTube) sono già pianificati e la coda è pronta.
        win.after(300, win.start_download)

    root.mainloop()
    _attendi_worker()


def _attendi_worker(timeout: float = 5.0) -> None:
    """Dopo la chiusura della finestra: i worker del pool non sono daemon e
    l'atexit di ThreadPoolExecutor li attende prima di lasciare il processo.

    `on_close` ha gia' chiesto l'annullamento a tutto (cancellazione
    cooperativa: il job si ferma all'hook successivo), quindi di norma i thread
    muoiono in fretta; ma un chunk appeso puo' trattenere l'uscita fino al
    socket timeout (30 s). Si da' loro un margine breve, e chi resiste viene
    lasciato uscire dal processo — il log e' flushed prima di `os._exit`."""
    worker = [t for t in threading.enumerate() if t.name.startswith('dl')]
    for t in worker:
        t.join(timeout=timeout)
    appesi = [t for t in worker if t.is_alive()]
    if appesi:
        logging.getLogger(__name__).warning(
            "%d worker di download ancora attivi alla chiusura: uscita del processo",
            len(appesi))
        logging.shutdown()      # flush del FileHandler prima di os._exit
        os._exit(0)


if __name__ == '__main__':
    run_standalone()


