"""Download manager: concurrent, retrying, atomic downloads through one TDLib client."""

from tgdl.downloader.manager import (
    DownloadEvent,
    DownloadEventKind,
    DownloadJob,
    DownloadManager,
    DownloadReport,
)

__all__ = ["DownloadEvent", "DownloadEventKind", "DownloadJob", "DownloadManager", "DownloadReport"]
