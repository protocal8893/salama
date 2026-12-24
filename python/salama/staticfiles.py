"""As `fastapi.staticfiles`: `app.mount("/static", StaticFiles(directory="static"))`. Files are served by Rust."""
from pathlib import Path

__all__ = ["StaticFiles"]


class StaticFiles:
    def __init__(self, directory, html: bool = False, check_dir: bool = True):
        # relative to the current folder, as in FastAPI (mount_static: to the calling file)
        self._salama_folder = str(Path(directory).absolute())
