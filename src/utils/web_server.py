import os
import sys
import json
import hmac
import logging
import secrets
import socket
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from pathlib import Path

from utils.depot_selection_store import load_depot_selection
from utils.paths import Paths
from managers.db_manager import DatabaseManager
from utils.settings import get_settings

logger = logging.getLogger(__name__)

# Default bind address is loopback only. Listening on 0.0.0.0 exposes the API to
# every device on the network, so LAN access has to be opted into explicitly.
DEFAULT_HOST = "127.0.0.1"

# POST bodies here are small JSON blobs (appid + depot list). Anything larger is
# rejected outright rather than buffered into memory.
MAX_BODY_BYTES = 1 * 1024 * 1024


def get_local_ip() -> str:
    """Robust way to get the local network IP address."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # Doesn't need to be reachable or send any packet
        s.connect(("10.254.254.254", 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def _validated_local_zip(local_path) -> str | None:
    """Return the resolved ZIP path if it stays inside the manifest cache.

    ``local_path`` comes from the HTTP client, so it must never be able to
    point ``ProcessZipTask`` at an arbitrary on-disk file.
    """
    if not local_path:
        return None
    try:
        resolved = Path(str(local_path)).resolve()
    except (ValueError, OSError) as e:
        logger.debug(f"Web UI: invalid local_path {local_path!r}: {e}")
        return None
    if resolved.suffix.lower() != ".zip" or not resolved.is_file():
        return None
    try:
        from utils.helpers import get_base_path

        manifests_dir = (Path(get_base_path()) / "hubcap_manifests").resolve()
    except (ImportError, OSError, RuntimeError) as e:
        logger.debug(f"Web UI: could not resolve manifest dir: {e}")
        return None
    try:
        resolved.relative_to(manifests_dir)
    except ValueError:
        logger.debug(f"Web UI: local_path outside manifest cache: {local_path!r}")
        return None
    return str(resolved)


def _validated_selected_depots(selected_depots) -> list[str] | None:
    """Return digit-only depot IDs, or None when not provided.

    Raises ValueError when the client supplied something malformed
    (a non-list, or a non-digit entry).
    """
    if selected_depots is None:
        return None
    if not isinstance(selected_depots, (list, tuple)):
        raise ValueError("depots must be a list of digit IDs")
    cleaned: list[str] = []
    for item in selected_depots:
        text = str(item).strip()
        if not text.isdigit():
            raise ValueError(f"depot ID is not a digit string: {item!r}")
        cleaned.append(text)
    return cleaned


def read_progress_snapshot(main_win) -> tuple:
    """Return ``(progress, speed)`` for the web UI.

    The web server answers requests on its own threads, so it must not read
    QWidget state here. The GUI thread publishes a plain snapshot (see
    ``MainWindow._refresh_web_status_snapshot``) and this reads only that.
    """
    progress = 0
    speed = ""

    getter = getattr(main_win, "get_web_status_snapshot", None)
    status = getter() if callable(getter) else {}
    status = status or {}

    if status.get("progress_visible"):
        try:
            progress = int(status.get("progress", 0) or 0)
        except (TypeError, ValueError):
            progress = 0

    if status.get("speed_visible"):
        speed = str(status.get("speed", "") or "")

    return progress, speed


class WebRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Redirect standard http.server logs to python logging framework
        logger.debug("%s - - %s" % (self.address_string(), format % args))

    # -- security helpers ------------------------------------------------
    def _is_authorized(self) -> bool:
        """Constant-time token check against the session token for this server.

        Without this, any web page the user visits can POST to the local API via
        CORS, and anyone on the LAN can hit it directly.
        """
        expected = getattr(self.server, "auth_token", "")
        if not expected:
            return False
        # Header-only: tokens in query strings leak into logs, history and
        # Referer. The bundled UI attaches the header (res/web_ui.html).
        provided = self.headers.get("X-ASSella-Token", "")
        return hmac.compare_digest(str(provided), str(expected))

    def _require_auth(self) -> bool:
        if self._is_authorized():
            return True
        logger.warning(
            "Web UI: rejected unauthorized request from %s for %s",
            self.client_address[0], self.path.split("?")[0],
        )
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"error": "Unauthorized"}).encode("utf-8"))
        return False

    def _read_body(self):
        """Read a POST body, capped at MAX_BODY_BYTES. Returns None if oversized."""
        try:
            content_length = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            content_length = 0
        if content_length > MAX_BODY_BYTES:
            logger.warning("Web UI: rejected oversized body (%s bytes)", content_length)
            return None
        return self.rfile.read(content_length) if content_length > 0 else b""

    def _send_error_safe(self, status: int, message: str, exc: Exception | None = None):
        """Log the real cause but never echo internals back to the client."""
        if exc is not None:
            logger.error("Web UI: %s (%s: %s)", message, type(exc).__name__, exc, exc_info=True)
        else:
            logger.error("Web UI: %s", message)
        self._set_headers(status=status)
        self.wfile.write(json.dumps({"error": message}).encode("utf-8"))

    def _set_headers(self, content_type="application/json", status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        # No Access-Control-Allow-Origin: this API must not be reachable from
        # other origins. The bundled UI is served same-origin.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_OPTIONS(self):
        # Preflight is answered without permissive CORS headers, so browsers
        # block cross-origin calls instead of allowing them.
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        query = parse_qs(parsed_url.query)

        if path == "/":
            # Threat model (accepted): the bind is the defense. The UI shell
            # is public and the session token is injected into the served
            # HTML so the page can authenticate API calls — i.e. anyone who
            # can reach / on a LAN-enabled server can also read the token.
            # LAN access is opt-in (loopback by default); do not enable it
            # on untrusted networks. Header-only API auth is still enforced
            # for direct API calls; it only stops non-browser clients.
            self._serve_web_ui()
            return

        if not self._require_auth():
            return

        try:
            if path == "/api/library":
                self._handle_get_library()
            elif path == "/api/status":
                self._handle_get_status()
            elif path == "/api/search":
                self._handle_get_search(query)
            elif path.startswith("/api/headers/"):
                self._handle_header_redirect(path)
            else:
                self.send_error(404, "File Not Found")
        except Exception as e:
            # Never let an unexpected error kill the connection mid-response.
            self._send_error_safe(500, "Request failed", e)

    def do_POST(self):
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        query = parse_qs(parsed_url.query)

        if not self._require_auth():
            return

        # Enforce the cap centrally so it applies to every endpoint, including
        # ones that never read the body (which would otherwise leave an
        # oversized payload unread on the socket).
        try:
            declared = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            declared = 0
        if declared > MAX_BODY_BYTES:
            logger.warning("Web UI: rejected oversized body (%s bytes)", declared)
            self._set_headers(status=413)
            self.wfile.write(json.dumps({"error": "Request body too large"}).encode("utf-8"))
            self.close_connection = True
            return

        try:
            if path == "/api/update":
                self._handle_post_update(query)
            elif path == "/api/prepare-download":
                self._handle_post_prepare_download()
            elif path == "/api/update-all":
                self._handle_post_update_all()
            elif path == "/api/check-updates":
                self._handle_post_check_updates()
            else:
                self.send_error(404, "Endpoint Not Found")
        except Exception as e:
            self._send_error_safe(500, "Request failed", e)

    def _serve_web_ui(self):
        try:
            ui_path = Paths.resource("web_ui.html")
            if ui_path.exists():
                with open(ui_path, "r", encoding="utf-8") as f:
                    html_content = f.read()
                # Hand the session token to our own page so it can call the API.
                token = getattr(self.server, "auth_token", "")
                html_content = html_content.replace(
                    "__ASSELLA_TOKEN__", token
                )
                self._set_headers("text/html", 200)
                self.wfile.write(html_content.encode("utf-8"))
            else:
                self.send_error(500, "Web UI Resource Missing")
        except Exception as e:
            self._send_error_safe(500, "Failed to serve web UI", e)

    def _handle_get_library(self):
        main_win = self.server.main_window
        if not main_win or not main_win.game_manager:
            self._set_headers()
            self.wfile.write(json.dumps([]).encode("utf-8"))
            return

        try:
            db_mgr = DatabaseManager()
            games = main_win.game_manager.get_all_games()
            res = []
            for g in games:
                appid = str(g.get("appid", "0"))
                header_url = db_mgr.get_header_url(appid) or f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid}/header.jpg"
                
                path = (
                    g.get("accela_marker_path")
                    or g.get("depot_downloader_path")
                    or g.get("appmanifest_path")
                    or g.get("install_path", "")
                )
                install_time = 0
                if path and os.path.exists(path):
                    try:
                        install_time = int(os.path.getmtime(path))
                    except Exception:
                        pass
                
                res.append({
                    "appid": appid,
                    "name": g.get("game_name", "Unknown"),
                    "update_status": g.get("update_status", "cannot_determine"),
                    "header_image_url": header_url,
                    "install_path": g.get("install_path", ""),
                    "size_bytes": g.get("size_on_disk", 0),
                    "install_time": install_time,
                })
            self._set_headers()
            self.wfile.write(json.dumps(res).encode("utf-8"))
        except Exception as e:
            self._send_error_safe(500, "Failed to retrieve library", e)

    def _handle_get_status(self):
        main_win = self.server.main_window
        if not main_win or not main_win.task_manager:
            self._set_headers()
            self.wfile.write(json.dumps({"is_processing": False, "active_job": None, "queue": []}).encode("utf-8"))
            return

        try:
            task_manager = main_win.task_manager
            is_processing = task_manager.is_processing
            active_job = None

            if is_processing:
                metadata = task_manager.current_job_metadata or {}
                progress = 0
                speed = ""
                is_paused = bool(task_manager.is_download_paused)

                # The web server answers requests on its own threads, so it must
                # not read QWidget state here. The GUI thread publishes a plain
                # snapshot that we read instead.
                progress, speed = read_progress_snapshot(main_win)

                # Determine active stage
                stage = "unknown"
                stage_label = "Processing..."
                if task_manager.is_cancelling:
                    stage = "cancelling"
                    stage_label = "Cancelling..."
                elif is_paused:
                    stage = "paused"
                    stage_label = "Paused"
                elif task_manager.zip_task_runner is not None:
                    stage = "processing_zip"
                    stage_label = "Processing manifest..."
                elif task_manager.download_runner is not None:
                    stage = "downloading"
                    stage_label = "Downloading..."
                elif task_manager.achievement_task_runner is not None:
                    stage = "achievements"
                    stage_label = "Generating Achievements..."
                elif task_manager.steamless_task is not None:
                    stage = "removing_drm"
                    stage_label = "Removing DRM..."

                active_job = {
                    "appid": metadata.get("appid"),
                    "name": metadata.get("game_name") or os.path.basename(task_manager.current_job or ""),
                    "progress": progress,
                    "speed": speed,
                    "is_paused": is_paused,
                    "stage": stage,
                    "stage_label": stage_label,
                }

            queue = []
            if main_win.job_queue:
                for job in main_win.job_queue.job_queue:
                    metadata = job.get("metadata", {})
                    name = metadata.get("game_name")
                    if not name:
                        name = os.path.basename(job["path"])
                    queue.append({
                        "appid": metadata.get("appid"),
                        "name": name,
                    })

            res = {
                "is_processing": is_processing,
                "active_job": active_job,
                "queue": queue,
            }
            self._set_headers()
            self.wfile.write(json.dumps(res).encode("utf-8"))
        except Exception as e:
            self._send_error_safe(500, "Failed to retrieve status", e)

    def _handle_get_search(self, query):
        q_list = query.get("q")
        if not q_list or not q_list[0].strip():
            self._set_headers(status=400)
            self.wfile.write(json.dumps({"error": "Missing query parameter 'q'"}).encode("utf-8"))
            return

        q = q_list[0].strip()
        try:
            from core import morrenus_api
            results = morrenus_api.search_games(q)
            if isinstance(results, dict) and "error" in results:
                self._set_headers(status=500)
                self.wfile.write(json.dumps({"error": results["error"]}).encode("utf-8"))
                return

            game_results = results.get("results", []) if isinstance(results, dict) else []
            formatted_results = []
            for g in game_results:
                appid = str(g.get("game_id") or g.get("appid") or g.get("app_id") or g.get("id") or "0")
                name = g.get("game_name") or g.get("name") or g.get("title") or "Unknown"
                formatted_results.append({
                    "appid": appid,
                    "name": name,
                    "manifest_available": g.get("manifest_available", True),
                    "header_image_url": f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid}/header.jpg",
                })
            self._set_headers()
            self.wfile.write(json.dumps(formatted_results).encode("utf-8"))
        except Exception as e:
            self._send_error_safe(500, "Search failed", e)

    def _handle_header_redirect(self, path):
        try:
            # path format: /api/headers/<appid>.jpg
            parts = path.split("/")
            if len(parts) >= 4:
                filename = parts[3]
                appid = filename.split(".")[0]
                db_mgr = DatabaseManager()
                url = db_mgr.get_header_url(appid) or f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid}/header.jpg"
                self.send_response(302)
                self.send_header("Location", url)
                self.end_headers()
                return
            self.send_error(404, "Invalid Header Path")
        except Exception as e:
            self._send_error_safe(500, "Header redirect failed", e)

    def _handle_post_update(self, query):
        post_data = self._read_body()
        if post_data is None:
            self._set_headers(status=413)
            self.wfile.write(json.dumps({"error": "Request body too large"}).encode("utf-8"))
            return
        
        appid = None
        selected_depots = None
        local_path = None
        
        if post_data:
            try:
                data = json.loads(post_data.decode("utf-8"))
                appid = str(data.get("appid", ""))
                selected_depots = data.get("depots")
                local_path = data.get("local_path")
            except Exception:
                pass
                
        if not appid:
            appids = query.get("appid")
            if appids:
                appid = appids[0]
                
        if not appid or not appid.isdigit():
            self._set_headers(status=400)
            self.wfile.write(json.dumps({"error": "Missing or invalid appid parameter"}).encode("utf-8"))
            return

        if local_path is not None:
            validated = _validated_local_zip(local_path)
            if validated is None:
                self._set_headers(status=400)
                self.wfile.write(json.dumps({"error": "Invalid local_path"}).encode("utf-8"))
                return
            local_path = validated

        try:
            depots_check = _validated_selected_depots(selected_depots)
        except ValueError:
            self._set_headers(status=400)
            self.wfile.write(json.dumps({"error": "Invalid depots parameter"}).encode("utf-8"))
            return
        if depots_check is not None:
            selected_depots = depots_check

        # Dedup per AppID: a second concurrent request for the same game
        # is answered as already_queued instead of spawning another sweep.
        with self.server._update_lock:
            if appid in self.server._inflight_appids:
                self._set_headers()
                self.wfile.write(json.dumps({"status": "already_queued", "appid": appid}).encode("utf-8"))
                return
            self.server._inflight_appids.add(appid)

        def _run_update():
            try:
                self.server.download_and_queue_update_sync(appid, selected_depots, local_path)
            finally:
                with self.server._update_lock:
                    self.server._inflight_appids.discard(appid)

        # Start async manifest fetch + queueing in a separate thread so as not to block HTTP requests
        threading.Thread(target=_run_update, daemon=True).start()

        self._set_headers()
        self.wfile.write(json.dumps({"status": "queued_update_job", "appid": appid}).encode("utf-8"))

    def _handle_post_prepare_download(self):
        post_data = self._read_body()
        if post_data is None:
            self._set_headers(status=413)
            self.wfile.write(json.dumps({"error": "Request body too large"}).encode("utf-8"))
            return
        
        appid = None
        if post_data:
            try:
                data = json.loads(post_data.decode("utf-8"))
                appid = str(data.get("appid", ""))
            except Exception:
                pass
        
        if not appid:
            parsed_url = urlparse(self.path)
            query = parse_qs(parsed_url.query)
            appids = query.get("appid")
            if appids:
                appid = appids[0]

        if not appid or not appid.isdigit():
            self._set_headers(status=400)
            self.wfile.write(json.dumps({"error": "Missing or invalid appid parameter"}).encode("utf-8"))
            return

        try:
            from core import morrenus_api as _api
            from core.tasks.process_zip_task import ProcessZipTask

            # Use the bundle for the branch the user selected for this game
            branch = _api.get_selected_branch(appid)
            save_path = _api.get_manifest_zip_path(appid, branch)

            if save_path.exists():
                logger.info(f"Web UI: Using cached manifest ZIP for AppID {appid} at {save_path}")
                local_path = str(save_path)
            else:
                logger.info(f"Web UI: Preparing download (downloading manifest) for AppID {appid} (branch={branch})...")
                fpath, error = _api.download_manifest(appid, branch=branch)
                if error or not fpath:
                    self._set_headers(status=500)
                    self.wfile.write(json.dumps({"error": error or "Failed to download manifest"}).encode("utf-8"))
                    return
                local_path = str(fpath)

            zip_task = ProcessZipTask()
            parsed_data = zip_task.run(local_path)
            if not parsed_data:
                self._set_headers(status=500)
                self.wfile.write(json.dumps({"error": "Failed to parse manifest ZIP"}).encode("utf-8"))
                return

            depots_dict = parsed_data.get("depots") or {}
            depots_list = []
            for depot_id, info in depots_dict.items():
                depots_list.append({
                    "id": depot_id,
                    "desc": info.get("desc", f"Depot {depot_id}"),
                    "size": info.get("size", 0)
                })

            # Load smart selection & auto skip choices
            settings = get_settings()
            smart_active = settings.value("smart_depot_selection", True, type=bool)
            auto_skip = settings.value("auto_skip_single_choice", True, type=bool)
            
            selection = load_depot_selection(appid, settings)
            cached_selected = list(selection.selected)
            cached_all = list(selection.all_available)

            res = {
                "appid": appid,
                "game_name": parsed_data.get("game_name", f"App {appid}"),
                "local_path": local_path,
                "depots": depots_list,
                "smart_depot_selection": smart_active,
                "auto_skip_single_choice": auto_skip,
                "cached_selected": cached_selected,
                "cached_all": cached_all
            }
            self._set_headers()
            self.wfile.write(json.dumps(res).encode("utf-8"))

        except Exception as e:
            self._send_error_safe(500, "Prepare download failed", e)

    def _handle_post_update_all(self):
        with self.server._update_lock:
            if self.server._update_all_running:
                self._set_headers()
                self.wfile.write(json.dumps({"status": "already_running"}).encode("utf-8"))
                return
            self.server._update_all_running = True

        def _run_all():
            try:
                self.server.update_all_flow_sync()
            finally:
                with self.server._update_lock:
                    self.server._update_all_running = False

        threading.Thread(target=_run_all, daemon=True).start()
        self._set_headers()
        self.wfile.write(json.dumps({"status": "queued_update_all_job"}).encode("utf-8"))

    def _handle_post_check_updates(self):
        self.server.web_command_queue.put({"type": "check_updates"})
        self._set_headers()
        self.wfile.write(json.dumps({"status": "queued_check_updates"}).encode("utf-8"))


class WebServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, main_window, web_command_queue, host=DEFAULT_HOST, port=8765, auth_token=""):
        self.main_window = main_window
        self.web_command_queue = web_command_queue
        self.host = host
        self.port = port
        # Per-session shared secret. Regenerated on every start.
        self.auth_token = auth_token or secrets.token_urlsafe(32)
        # Dedup: one in-flight update per AppID, one update-all at a time.
        self._update_lock = threading.Lock()
        self._inflight_appids: set = set()
        self._update_all_running = False
        super().__init__((host, port), WebRequestHandler)


class WebServerManager:
    def __init__(self, main_window, web_command_queue):
        self.main_window = main_window
        self.web_command_queue = web_command_queue
        self.server = None
        self.server_thread = None

    @property
    def auth_token(self) -> str:
        return getattr(self.server, "auth_token", "") if self.server else ""

    def start(self, host=DEFAULT_HOST, port=8765):
        if self.server:
            logger.warning("Web server is already running.")
            return False

        try:
            self.server = WebServer(self.main_window, self.web_command_queue, host, port)
            # Bind helpers for the request handlers to call
            self.server.download_and_queue_update_sync = self.download_and_queue_update_sync
            self.server.update_all_flow_sync = self.update_all_flow_sync
            
            self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            self.server_thread.start()
            # Never log the token: LAN link is shown in the UI (web_bridge)
            # but the token must not land in log files / support bundles.
            logger.info(f"Web server started on http://{host}:{port} (LAN: http://{get_local_ip()}:{port}/?token=<redacted>)")
            logger.info("Web UI requires a per-session token; API calls without it are rejected.")
            return True
        except OSError as e:
            import errno
            if e.errno == errno.EADDRINUSE:
                logger.info(f"Web server port {port} already in use (possibly another instance or background service is running).")
            else:
                logger.error(f"Failed to start web server: {e}", exc_info=True)
            self.server = None
            return False
        except Exception as e:
            logger.error(f"Failed to start web server: {e}", exc_info=True)
            self.server = None
            return False

    def stop(self):
        if not self.server:
            return False

        try:
            logger.info("Stopping web server...")
            self.server.shutdown()
            self.server.server_close()
            if self.server_thread:
                self.server_thread.join(timeout=2.0)
            logger.info("Web server stopped successfully.")
        except Exception as e:
            logger.error(f"Error stopping web server: {e}")
        finally:
            self.server = None
            self.server_thread = None
        return True

    def is_running(self):
        return self.server is not None

    def download_and_queue_update_sync(self, appid, selected_depots=None, local_path=None):
        try:
            from core import morrenus_api as _api
            from core.tasks.process_zip_task import ProcessZipTask

            # Use the bundle for the branch the user selected for this game
            branch = _api.get_selected_branch(appid)
            if local_path is not None:
                local_path = _validated_local_zip(local_path)
                if local_path is None:
                    logger.warning(f"Web UI: rejected invalid local_path for {appid}")
                    return
            if not local_path:
                save_path = _api.get_manifest_zip_path(appid, branch)
                if save_path.exists():
                    logger.info(f"Web UI: Using cached manifest ZIP for AppID {appid} at {save_path}")
                    local_path = str(save_path)
                else:
                    logger.info(f"Web UI: Starting manifest download for AppID {appid} (branch={branch})...")
                    fpath, error = _api.download_manifest(appid, branch=branch)
                    if error or not fpath:
                        logger.warning(f"Web UI: manifest download failed for {appid}: {error}")
                        return
                    local_path = str(fpath)
            else:
                logger.info(f"Web UI: Using pre-downloaded manifest at {local_path} for AppID {appid}")

            # Parse for depots
            zip_task = ProcessZipTask()
            parsed_data = zip_task.run(local_path)
            if not parsed_data:
                logger.warning(f"Web UI: failed to parse manifest ZIP for {appid}")
                return

            depots = parsed_data.get("depots") or {}

            if not selected_depots:
                settings = get_settings()
                selected_depots = list(
                    load_depot_selection(appid, settings).selected
                )

            if not selected_depots:
                # Fallback to all depots
                selected_depots = list(depots.keys())

            # Get game name and paths from current game manager
            game = None
            if self.main_window.game_manager:
                game = self.main_window.game_manager.get_game(appid)

            metadata = {
                "appid": appid,
                "library_path": game.get("library_path") if game else "",
                "install_path": game.get("install_path") if game else "",
                "game_name": game.get("game_name") if game else parsed_data.get("game_name", f"App {appid}"),
                "selected_depots_list": selected_depots,
                "branch": branch,
                "from_web_ui": True,
            }

            # Push to command queue
            self.web_command_queue.put({
                "type": "enqueue_job",
                "path": local_path,
                "metadata": metadata,
            })
            logger.info(f"Web UI: queued update for {metadata['game_name']} (appid={appid})")

        except Exception as e:
            logger.error(f"Web UI: failed to download/queue update for {appid}: {e}", exc_info=True)

    def update_all_flow_sync(self):
        try:
            if not self.main_window or not self.main_window.game_manager:
                return

            games = self.main_window.game_manager.get_all_games()
            settings = get_settings()
            from utils.game_modes import is_atom_managed
            updateable = []
            for g in games:
                if g.get("update_status") == "update_available":
                    appid = str(g.get("appid", ""))
                    if settings and settings.value(f"exclude_from_update_all/{appid}", False, type=bool):
                        continue
                    # Steam-managed games are downloaded by Steam. ASSella only
                    # syncs their decryption keys, which the web UI does not do.
                    if is_atom_managed(g):
                        logger.info(
                            f"Web UI: Skipping {appid} - Steam-managed game, "
                            f"its keys have to be synced from the desktop UI."
                        )
                        continue
                    updateable.append(g)

            if not updateable:
                logger.info("Web UI: Update All triggered, but no games need updates.")
                return

            logger.info(f"Web UI: Starting sequential updates for {len(updateable)} games...")
            for g in updateable:
                appid = str(g.get("appid", "0"))
                if appid not in ("0", "N/A", "unknown"):
                    self.download_and_queue_update_sync(appid)
        except Exception as e:
            logger.error(f"Web UI: failed in update-all flow: {e}")
