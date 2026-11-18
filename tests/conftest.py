"""Configurazione della suite di test di VideoDownloaderAI.

Il pacchetto e' all'interno di questo repo (stesso nome del package importato:
`video_downloader`): la root va nel sys.path perche' i test importino il
programma completo come `python -m video_downloader`, senza installazione."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
