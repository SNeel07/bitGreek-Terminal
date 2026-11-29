import os
import urllib.request
import threading
from pathlib import Path
import time

from textual.screen import ModalScreen
from textual.containers import Vertical, Horizontal
from textual.widgets import Static, Button

from rich.markup import escape

import hashlib
import re
from urllib.parse import urlparse

_TRUSTED_HOSTS = ("github.com", "githubusercontent.com")


def _is_trusted_url(url: str) -> bool:
    p = urlparse(url or "")
    host = (p.hostname or "").lower()
    return p.scheme == "https" and any(
        host == h or host.endswith("." + h) for h in _TRUSTED_HOSTS
    )


class _UpdateError(Exception):
    """Carries a message that is safe to show to the user."""

class UpdateModal(ModalScreen):
    """
    Displays release notes and handles background download
    and execution of the new installer.
    """

    CSS = """
    UpdateModal {
        align: center middle;
        background: rgba(0, 0, 0, 0.7);
    }
    #update_dialog {
        width: 60;
        height: auto;
        padding: 1 2;
        background: #161b22;
        border: solid #30363d;
    }
    #release_notes {
        height: auto;
        margin: 1 0;
        color: #c9d1d9;
    }
    #button_container {
        width: 100%;
        height: auto;
        align: center middle;
    }
    Button { margin: 0 1; }
    """

    def __init__(self, version: str, download_url: str, release_notes: str,
                sha256: str | None = None, expected_size: int | None = None):
        super().__init__()
        self.version       = version
        self.download_url  = download_url
        self.release_notes = release_notes
        self.sha256        = sha256
        self.expected_size = expected_size

    def compose(self):
        with Vertical(id="update_dialog"):
            yield Static(
                f"[bold cyan]Update Available: {escape(str(self.version))}[/bold cyan]",
                id="update_title"
            )
            yield Static(self.release_notes, id="release_notes")
            with Horizontal(id="button_container"):
                yield Button("Install Update", variant="success", id="btn_install")
                yield Button("Skip",           variant="error",   id="btn_skip")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_skip":
            self.dismiss()
        elif event.button.id == "btn_install":
            self.install_update()

    def install_update(self):
        self.dismiss()

        # Refuse to run an installer we cannot verify (e.g. an old asset with no digest)
        if not self.sha256:
            self.app.notify(
                "This release has no checksum, so it can't be verified. "
                "Please download it manually from GitHub.",
                severity="error",
                timeout=8,
            )
            return

        # Capture app reference NOW, before the thread starts.
        app_ref = self.app
        threading.Thread(
            target=self._download_and_run,
            args=(app_ref,),
            daemon=True
        ).start()

    def _download_and_run(self, app_ref):
        """
        Background thread. Downloads to a .part file, verifies size and SHA-256,
        and only then renames and launches the installer.
        """

        def set_progress(msg: str):
            try:
                box = app_ref.get_screen("options_display").query_one("#download_progress", Static)
                box.display = True
                box.update(msg)
            except Exception:
                pass

        def hide_progress():
            try:
                app_ref.get_screen("options_display").query_one("#download_progress", Static).display = False
            except Exception:
                pass

        def safe_update(func):
            try:
                if app_ref.is_running:
                    app_ref.call_from_thread(func)
            except RuntimeError:
                pass

        # Version comes from a remote tag: sanitise before using it in a file name
        safe_version   = re.sub(r"[^0-9A-Za-z._-]", "_", str(self.version))
        update_dir     = Path.home() / ".nse_terminal" / "updates"
        installer_path = update_dir / f"bitGreek_Setup_{safe_version}.exe"
        part_path      = update_dir / f"bitGreek_Setup_{safe_version}.exe.part"

        def fail(msg: str):
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass

            def on_error(m=msg):
                app_ref.notify(m, severity="error", timeout=6)
                hide_progress()

            safe_update(on_error)

        try:
            if not _is_trusted_url(self.download_url):
                raise _UpdateError("Update blocked: untrusted download address.")

            safe_update(lambda: set_progress("Connecting..."))
            update_dir.mkdir(parents=True, exist_ok=True)

            req = urllib.request.Request(
                self.download_url,
                headers={'User-Agent': 'BitGreek-Terminal-App'}
            )

            hasher         = hashlib.sha256()
            downloaded     = 0
            last_ui_update = 0

            with urllib.request.urlopen(req, timeout=60) as response, \
                 open(part_path, 'wb') as out_file:

                # GitHub redirects to its CDN; make sure we ended up somewhere trusted
                if not _is_trusted_url(response.geturl()):
                    raise _UpdateError("Update blocked: download was redirected to an untrusted address.")

                header_len = response.headers.get('content-length')
                expected   = int(self.expected_size) if self.expected_size else 0
                total      = expected or (int(header_len) if header_len and header_len.isdigit() else 0)

                safe_update(lambda: set_progress("Downloading... 0%" if total else "Downloading... 0.0 MB"))

                while True:
                    chunk = response.read(64 * 1024)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    out_file.write(chunk)
                    hasher.update(chunk)

                    now = time.time()
                    if now - last_ui_update >= 0.5:
                        last_ui_update = now
                        if total:
                            pct = int(downloaded / total * 100)
                            safe_update(lambda p=pct: set_progress(f"Downloading... {p}%"))
                        else:
                            mb = downloaded / (1024 * 1024)
                            safe_update(lambda m=mb: set_progress(f"Downloading... {m:.1f} MB"))

            # File is closed here. Verify BEFORE anything can run it.
            if total and downloaded != total:
                raise _UpdateError("Download was incomplete. Please try again.")
            if hasher.hexdigest() != self.sha256:
                raise _UpdateError("Update blocked: the file failed its integrity check.")

            os.replace(part_path, installer_path)

            safe_update(lambda: set_progress("Verified! Launching installer..."))
            time.sleep(1)
            os.startfile(installer_path)
            safe_update(app_ref.exit)

        except _UpdateError as e:
            fail(str(e))
        except Exception:
            fail("Update failed. Please check your connection and try again.")