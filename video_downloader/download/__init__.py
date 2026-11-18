"""`download` — core di download indipendente dall'interfaccia.

Architettura (dipendenze rivolte verso l'interno):

    GUI / CLI  ──►  service.DownloadService  ──►  engine.YtdlpBackend  ──►  yt-dlp
        ▲                    │      ▲
        └── events.JobListener       profiles.Profile / errors.*

Regole del pacchetto:
* nessun import di Tk/CustomTkinter qui dentro (i test girano headless);
* l'unico punto che conosce yt-dlp è `engine.py`;
* gli errori escono sempre tipizzati (`errors.DownloadError`) con messaggio e
  rimedio già in italiano;
* lo stato del lavoro osservabile è il `Job` del servizio, mai un widget.

Uso minimo:

    from download import DownloadService, Job, profiles, EngineSettings

    svc = DownloadService(max_parallel=3, settings=EngineSettings.from_config(config))
    job = svc.submit(Job(url=url, profile=profiles.get('Risoluzione', 'HD (720p MP4)'),
                         save_path=r'C:\\video'))
    job = svc.wait(job.id)              # oppure ascolta gli eventi con un listener
"""
from .engine import (
                     Backend,
                     DownloaderAdapter,
                     EngineSettings,
                     ExecutionResult,
                     OutputNaming,
                     YtdlpBackend,
                     build_engine_opts,
                     cookie_variants,
                     detect_js_runtimes,
                     diagnose,
                     ejs_package_available,
)
from .errors import (
                     AuthorizationError,
                     BotCheckError,
                     CookieUnavailableError,
                     DnsResolutionError,
                     DownloadError,
                     EngineOutdatedError,
                     FormatUnavailableError,
                     JobCancelled,
                     MissingDependencyError,
                     NetworkError,
                     OutputCollisionError,
                     RateLimitedError,
                     RuntimeMissingError,
                     VideoUnavailableError,
                     classify,
)
from .events import (
                     JobListener,
                     JobState,
                     NullListener,
                     ProgressSnapshot,
                     ThrottledNotifier,
)
from .profiles import (
                     PROFILES,
                     Profile,
                     UnknownProfileError,
                     categories,
                     default_for,
                     get,
                     labels,
)
from .service import DownloadService, Job, RetryPolicy
from .urls import is_valid_url

__all__ = [
    # servizio e stato
    'DownloadService', 'Job', 'RetryPolicy', 'JobState',
    # profili
    'Profile', 'PROFILES', 'categories', 'labels', 'get', 'default_for',
    'UnknownProfileError',
    # motore
    'EngineSettings', 'YtdlpBackend', 'Backend', 'DownloaderAdapter', 'OutputNaming',
    'ExecutionResult', 'build_engine_opts', 'cookie_variants', 'diagnose',
    'detect_js_runtimes', 'ejs_package_available',
    # eventi
    'JobListener', 'NullListener', 'ProgressSnapshot', 'ThrottledNotifier',
    # errori
    'DownloadError', 'JobCancelled', 'classify', 'AuthorizationError', 'BotCheckError',
    'OutputCollisionError',
    'CookieUnavailableError', 'DnsResolutionError', 'EngineOutdatedError',
    'FormatUnavailableError', 'MissingDependencyError', 'NetworkError',
    'RateLimitedError', 'RuntimeMissingError', 'VideoUnavailableError',
    # utilità
    'is_valid_url',
]
