"""Entry point: `python -m video_downloader` avvia il Multi-Video Downloader.

Delegare a `app.run_standalone()` permette di eseguire il pacchetto con `-m`
senza mai importarlo come modulo dall'esterno: il programma vive qui e si
avvia solo da qui.
"""
from video_downloader.app import run_standalone

if __name__ == '__main__':
    run_standalone()
