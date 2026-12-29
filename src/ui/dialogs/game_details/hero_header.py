"""
Hero banner, title, badges, and layout helpers for GameDetailsDialogV2.
"""

import logging
import re
import time
from PyQt6.QtCore import Qt, QSize, QUrl
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QLinearGradient, QPainter, QPixmap, QDesktopServices, QIcon
from PyQt6.sip import delete

logger = logging.getLogger(__name__)
from PyQt6.QtWidgets import (
    QWidget,
    QLabel,
    QPushButton,
    QFrame,
    QHBoxLayout,
    QVBoxLayout,
)

from ui.dialogs.game_details.widgets import HeroBanner
from utils.image_fetcher import ImageFetcher
from utils.paths import Paths
from utils.update_status_cache import get_update_cache


def load_hero_image(dialog) -> None:
    """Asynchronously fetch or load cached hero background image."""
    if not hasattr(dialog.parent_window, "_image_cache"):
        return
    cached = dialog.parent_window._image_cache.get(dialog.appid)
    if cached:
        px = QPixmap()
        px.loadFromData(cached)
        if not px.isNull() and hasattr(dialog, "hero") and dialog.hero:
            dialog.hero.set_pixmap(px)
            from utils.color_utils import extract_dominant_color
            dom_col = extract_dominant_color(px, app_id=str(dialog.appid))
            if dom_col and dom_col.isValid() and hasattr(dialog, "_apply_dynamic_accent"):
                dialog._apply_dynamic_accent(dom_col)
        return
    if dialog.appid not in ("0", "N/A", "unknown") and ImageFetcher:
        url = ImageFetcher.get_header_image_url(dialog.appid)
        fetcher = ImageFetcher(url)

        def _done(data):
            if data:
                px = QPixmap()
                px.loadFromData(data)
                if not px.isNull() and hasattr(dialog, "hero") and dialog.hero:
                    dialog.hero.set_pixmap(px)
                    from utils.color_utils import extract_dominant_color
                    dom_col = extract_dominant_color(px, app_id=str(dialog.appid))
                    if dom_col and dom_col.isValid() and hasattr(dialog, "_apply_dynamic_accent"):
                        dialog._apply_dynamic_accent(dom_col)

        fetcher.finished.connect(_done)
        fetcher.finished.connect(
            lambda _, k=f"hero_{dialog.appid}": dialog._active_fetchers.pop(k, None)
        )
        fetcher.start()
        dialog._active_fetchers[f"hero_{dialog.appid}"] = fetcher


def _svg_icon(path: str, size: QSize, widget=None) -> QIcon:
    """An SVG rendered at the device pixel ratio (QIcon(svg) can come out soft)."""
    from utils.color_utils import render_svg_pixmap

    dpr = max(1.0, widget.devicePixelRatioF()) if widget is not None else 1.0
    px = render_svg_pixmap(path, size.width(), size.height(), dpr=dpr)
    return QIcon(px) if not px.isNull() else QIcon(path)


_PROTONDB_BADGE_QSS = (
    "QPushButton { border: none; border-radius: 8px; padding: 2px 8px;"
    " font-size: 8.5pt; font-weight: bold; letter-spacing: 0.5px; outline: none; }"
)
_badge_size_cache = None


def _protondb_badge_size() -> QSize:
    """Size of the ProtonDB badge showing PLATINUM (its widest common tier)."""
    global _badge_size_cache
    if _badge_size_cache is None:
        probe = QPushButton("PLATINUM")
        probe.setStyleSheet(_PROTONDB_BADGE_QSS)
        probe.ensurePolished()
        _badge_size_cache = probe.sizeHint()
        probe.deleteLater()
    return QSize(_badge_size_cache)


def _is_atom_game(dialog) -> bool:
    gd = dialog.game_data or {}
    return bool(
        gd.get("is_atom") or gd.get("is_vapor") or gd.get("is_plugin_game")
        or gd.get("update_status") in ("vapor", "at0m", "at0-m")
        or gd.get("source") in ("Vapor", "at0-m", "AT0-M")
    )


def _mode_logo_pixmap(is_atom: bool, size: int = 18, dpr: float = 1.0) -> QPixmap:
    """Steam logo for AT0-M games, scalable ASSella SVG logo (with PNG fallback) for ASSella-managed ones."""
    from pathlib import Path
    from utils.color_utils import render_svg_pixmap
    from utils.helpers import get_base_path

    names = ("steam.png",) if is_atom else ("icon.svg", "accela.png")
    res_dir = Path(__file__).resolve().parents[3] / "res" / "logo"
    user_dir = get_base_path() / "Logo"
    for name in names:
        for base_dir in (res_dir, user_dir):
            c = base_dir / name
            if not c.is_file():
                continue
            if c.suffix.lower() == ".svg":
                px = render_svg_pixmap(str(c), size, dpr=dpr)
                if not px.isNull():
                    return px
            else:
                px = QPixmap(str(c))
                if not px.isNull():
                    return px.scaled(
                        size, size, Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
    return QPixmap()


def get_installed_date(dialog) -> str:
    """When the installed build was installed.

    ASSella installs: the newest depot manifest DepotDownloader wrote into
    .DepotDownloader (the same files the update check reads). AT0-M: the
    Steam manifest's LastUpdated. Nothing found: empty (no guessing from
    folder dates, which change for unrelated reasons).
    """
    import os
    import re
    from datetime import datetime

    ts = 0
    path = dialog.game_data.get("install_path")
    if path and not _is_atom_game(dialog):
        ddm = os.path.join(path, ".DepotDownloader")
        try:
            for f in os.listdir(ddm):
                if f.endswith(".manifest"):
                    ts = max(ts, int(os.path.getmtime(os.path.join(ddm, f))))
        except OSError as _silent_err:
            logger.debug("[hero_header] get_installed_date: ignored %s", _silent_err, exc_info=False)
    if not ts:
        try:
            from utils.steam_acf import find_appmanifest_path

            acf = find_appmanifest_path(dialog.game_data, str(dialog.appid))
            if acf and os.path.isfile(acf):
                with open(acf, "r", encoding="utf-8", errors="ignore") as f:
                    m = re.search(r'"LastUpdated"\s+"(\d+)"', f.read())
                if m:
                    ts = int(m.group(1))
        except Exception:
            ts = 0
    if not ts:
        return ""
    return datetime.fromtimestamp(ts).strftime("%d/%m/%y")


SNIPPET_BASE = (
    "QPushButton {{ background: rgba(0,0,0,0.35); border: none; outline: none; border-radius: 8px;"
    " color: {color}; font-size: 8.5pt; font-weight: 600; padding: 2px 8px; text-align: left; }}"
    # Information only: no hover change, so nothing looks clickable ({hover} unused);
    # the update state is still told apart by its orange text.
)


def _snippet(text: str, tip: str = "") -> QPushButton:
    b = QPushButton(text)
    b.setFlat(True)
    b.setToolTip(tip)
    b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    b.setStyleSheet(SNIPPET_BASE.format(color="#E8E8EE", hover="rgba(255,255,255,0.3)"))
    return b


def set_build_snippet(dialog, build: str, state: str, tooltip: str = "") -> None:
    """state: 'ok' | 'update' | 'latest' (not installed) | 'unknown'.

    An update is shown as an orange snippet with "!" after the build ID; the
    Update button below the header does the rest.
    """
    lbl = getattr(dialog, "build_val_lbl", None)
    if lbl is None:
        return
    if state == "update" and _is_atom_game(dialog):
        state = "ok"  # Steam updates AT0-M games; nothing to flag here
    if state == "update":
        lbl.setText(f"{build}  !")
        lbl.setStyleSheet(SNIPPET_BASE.format(color="#FFB74D", hover="#FFB74D"))
    else:
        lbl.setText(build or "—")
        lbl.setStyleSheet(SNIPPET_BASE.format(color="#E8E8EE", hover="rgba(255,255,255,0.3)"))
    lbl.setToolTip(tooltip or "Installed build")
    if state == "update":
        refresh_status_line(dialog, "Update available")
    elif state == "ok":
        refresh_status_line(dialog)


def _clear_hero_layout(dialog):
    if hasattr(dialog, "hero") and dialog.hero and dialog.hero.layout() is not None:
        l = dialog.hero.layout()
        def _drain(lay):
            while lay.count():
                item = lay.takeAt(0)
                sub = item.layout()
                if sub:
                    _drain(sub)
                    delete(sub)
        _drain(l)
        delete(l)


COVER_HEIGHT = 150
# Sliver the cover collapses to on scroll: the window controls stay over art
# and the title row below is never covered.
COLLAPSED_COVER_HEIGHT = 40
# Horizontal room reserved at the cover's top-right for the overlay
# maximize/close panel, so badges never sit underneath it.
TITLEBAR_OVERLAY_RESERVE_W = 88


def _aside_owns_chrome(dialog) -> bool:
    """True once the Info tab has adopted the metadata widgets into its aside.

    The hero is built first and the Info tab immediately relocates AppID,
    size/build/date snippets, the mode logo and the SteamDB button into the
    aside. Delayed hero rebuilds (a SteamGridDB logo landing after the page
    is up) must not steal them back into the cover.
    """
    return bool(getattr(dialog, "_info_aside_owns_chrome", False))


def _dialog_tier(dialog):
    tier = getattr(dialog, "_game_tier", None)
    if tier:
        return tier
    try:
        from utils.game_modes import resolve_game_tier

        return resolve_game_tier(dialog.game_data or {})
    except Exception:
        return None


def _dlc_injection_source(dialog) -> str:
    """Return 'native', 'assella', or '' for a dialog's DLC-only injection source."""
    if _dialog_tier(dialog) != "dlc_only":
        return ""
    if _is_atom_game(dialog):
        return "native"
    appid = str(getattr(dialog, "appid", "") or "").strip()
    settings = getattr(dialog, "settings", None)
    if settings is None:
        try:
            from utils.settings import get_settings

            settings = get_settings()
        except Exception:
            settings = None
    if settings is not None and appid:
        try:
            src = str(settings.value(f"dlc_mode_source/{appid}", "", type=str) or "").strip().lower()
            if src in ("native", "assella"):
                return src
        except Exception as exc:
            logger.debug("[hero_header] Could not read dlc_mode_source for %s: %s", appid, exc)
    return "assella"


def refresh_status_line(dialog, status_text=None) -> None:
    """Hero status line under the title: update state · installed size.

    Steam-owned installs (catalog / AT0-M / AT0-M DLC-only) read as Steam
    managed; ASSella DLC-only installs identify ASSella DLC management so
    the header matches the scoped Verify / Update buttons.
    """
    lbl = getattr(dialog, "_status_lbl", None)
    if lbl is None:
        return
    tier = _dialog_tier(dialog)
    if tier == "dlc_only":
        src = _dlc_injection_source(dialog)
        if src == "native":
            status_text = "Managed by Steam (AT0-M DLC-Only)"
        elif status_text is None:
            status_text = {
                "up_to_date": "Up to date",
                "update_available": "Update available",
                "checking": "Checking…",
            }.get(str(dialog.game_data.get("update_status") or ""), "DLC-Only")
    elif _is_atom_game(dialog) or tier == "catalog":
        status_text = "Managed by Steam"
    elif status_text is None:
        status_text = {
            "up_to_date": "Up to date",
            "update_available": "Update available",
            "checking": "Checking…",
        }.get(str(dialog.game_data.get("update_status") or ""), "")
    size = dialog.size_val_lbl.text() if hasattr(dialog, "size_val_lbl") else ""
    lbl.setText(" · ".join(p for p in (status_text, size) if p))


def _fallback_cover_pixmap(dialog) -> QPixmap:
    """Tasteful gradient cover used until (or unless) real art arrives."""
    base = QColor(getattr(dialog, "background_color", "#111318"))
    accent = QColor(getattr(dialog, "accent_color", "#a1c9fd"))
    eff = accent if accent.isValid() else QColor("#a1c9fd")
    mix = QColor(
        (base.red() + eff.red()) // 2,
        (base.green() + eff.green()) // 2,
        (base.blue() + eff.blue()) // 2,
    )
    px = QPixmap(960, 360)
    grad = QLinearGradient(0, 0, 960, 360)
    grad.setColorAt(0.0, base.darker(115))
    grad.setColorAt(0.55, mix.darker(135))
    grad.setColorAt(0.8, eff.darker(165))
    grad.setColorAt(1.0, base.lighter(125))
    painter = QPainter(px)
    painter.fillRect(px.rect(), grad)
    painter.end()
    return px


def _elided_collapsed_title(dialog, text: str) -> str:
    """Right-elided single-line form of ``text`` fitting the title label width."""
    lbl = dialog.name_lbl
    avail = lbl.width()
    if avail <= 0:
        bar_widget = getattr(dialog, "_title_bar_widget", None)
        avail = (bar_widget.width() if bar_widget is not None else dialog.width()) - 240
    if avail <= 0 or not text:
        return text
    # QWidget.font() ignores the stylesheet's font-size, so take size/weight
    # from the sheet actually in effect (20pt expanded / 16pt collapsed).
    sheet = lbl.styleSheet() or ""
    font = QFont(lbl.font())
    m = re.search(r"font-size:\s*([0-9.]+)pt", sheet)
    if m:
        font.setPointSizeF(float(m.group(1)))
    if "font-weight: bold" in sheet:
        font.setBold(True)
    return QFontMetrics(font).elidedText(text, Qt.TextElideMode.ElideRight, avail)


def apply_name_title_display(dialog) -> None:
    """Show the full game title, or its elided single-line form while collapsed.

    The canonical full text is tracked in ``_name_title_text``: text set on the
    label from outside (``update_title``, tests) differs from the last display
    text we wrote, so it is adopted as the new full text. While collapsed the
    label does not wrap (a wrapped multi-line title overflows the allocated
    title-row height and its first/last lines are clipped by the cover/tab
    bar); the full title stays available as tooltip + accessible name.
    """
    lbl = getattr(dialog, "name_lbl", None)
    if lbl is None:
        return
    full = getattr(dialog, "_name_title_text", None)
    if lbl.text() != getattr(dialog, "_name_title_display_text", None) or full is None:
        full = lbl.text()
    dialog._name_title_text = full
    collapsed = bool(getattr(dialog, "_cover_title_fallback", False))
    text = _elided_collapsed_title(dialog, full) if collapsed else full
    lbl.setText(text)
    dialog._name_title_display_text = text
    truncated = collapsed and text != full
    lbl.setToolTip(full if truncated else "")
    lbl.setAccessibleName(full)


def _cover_layout(dialog, logo_pixmap=None) -> None:
    """Wide cover: badges top, optional title logo bottom-left over the art.

    The game name itself lives in the title row below the cover (see
    init_hero_v2), so the cover is pure art plus badges. When the Info tab
    owns the metadata chrome (aside), those widgets are left where they are.
    """
    _clear_hero_layout(dialog)
    # Honour an in-progress collapse: a logo/theme rebuild while scrolled
    # must not pop the cover back to full height.
    _target_h = int(getattr(dialog, "_cover_target_height", COVER_HEIGHT) or COVER_HEIGHT)
    dialog.hero.setFixedHeight(max(COLLAPSED_COVER_HEIGHT, min(COVER_HEIGHT, _target_h)))
    dialog._has_title_logo = bool(logo_pixmap is not None and not logo_pixmap.isNull())

    # Badges keep their full natural height at every cover height (incl. the
    # 40px collapse, where the logo row would otherwise squeeze them to slits).
    _badge_h = _protondb_badge_size().height()
    for _badge in (
        getattr(dialog, "_denuvo_badge_lbl", None),
        getattr(dialog, "_proton_badge_lbl", None),
    ):
        if _badge is not None:
            _badge.setFixedHeight(_badge_h)

    # Badges live on a dialog-level overlay (see window_style) so they stay
    # fully visible while the cover collapses; the hero only reserves room.
    from ui.dialogs.game_details.window_style import mount_badge_overlay

    mount_badge_overlay(dialog)

    _collapsed_rebuild = _target_h < COVER_HEIGHT * 0.65
    banner_layout = QVBoxLayout(dialog.hero)
    # Top margin matches the overlay window controls' top, so the badges sit
    # on the same line as them.
    banner_layout.setContentsMargins(16, 6, 16, 2 if _collapsed_rebuild else 10)
    banner_layout.setSpacing(0 if _collapsed_rebuild else 6)

    top_row = QHBoxLayout()
    top_row.setContentsMargins(0, 0, 0, 0)
    top_row.setSpacing(8)
    top_row.addStretch(1)
    if not _aside_owns_chrome(dialog):
        top_row.addWidget(dialog._steamdb_btn, 0, Qt.AlignmentFlag.AlignTop)
    # Reserve room at the top-right for the badge overlay cluster plus the
    # overlay maximize/close panel, so hero chrome never slides under them.
    _badge_w = sum(
        b.sizeHint().width()
        for b in (getattr(dialog, "_denuvo_badge_lbl", None),
                  getattr(dialog, "_proton_badge_lbl", None))
        if b is not None and b.text()
    )
    top_row.addSpacing(TITLEBAR_OVERLAY_RESERVE_W + (_badge_w + 8 if _badge_w else 0))
    banner_layout.addLayout(top_row)

    banner_layout.addStretch(1)

    bottom_row = QHBoxLayout()
    bottom_row.setContentsMargins(0, 0, 0, 0)
    bottom_row.setSpacing(6)
    dialog._ratings_row = bottom_row
    if logo_pixmap is not None and not logo_pixmap.isNull():
        dpr = dialog.devicePixelRatioF() if hasattr(dialog, "devicePixelRatioF") else 1.0
        dialog.logo_lbl.setPixmap(fit_logo(logo_pixmap, dpr))
        dialog.logo_lbl.setFixedSize(LOGO_BOX_W, LOGO_BOX_H + 8)
        dialog.logo_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        dialog.logo_lbl.setToolTip(dialog.game_data.get("game_name", ""))
        dialog.logo_lbl.show()
        bottom_row.addWidget(dialog.logo_lbl, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)
        # The logo replaces the text name — unless the cover is collapsed
        # past readability, when the title row takes over (see dialog).
        dialog.name_lbl.setVisible(bool(getattr(dialog, "_cover_title_fallback", False)))
    elif not _aside_owns_chrome(dialog):
        dialog.logo_lbl.hide()
        dialog.name_lbl.show()
        dialog.mode_logo_lbl.show()
        bottom_row.addWidget(dialog.mode_logo_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        dialog.appid_lbl.show()
        bottom_row.addWidget(dialog.appid_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        bottom_row.addStretch(1)
        bottom_row.addWidget(dialog.size_val_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        bottom_row.addWidget(dialog.build_val_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        bottom_row.addWidget(dialog.date_val_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
    else:
        dialog.logo_lbl.hide()
        dialog.name_lbl.show()
    banner_layout.addLayout(bottom_row)
    apply_name_title_display(dialog)

    # A rebuild (logo landing, theme-driven restyle) must not bury or
    # restyle the overlay window controls that float over the cover.
    if hasattr(dialog, "title_bar"):
        from ui.dialogs.game_details.window_style import apply_titlebar_overlay

        apply_titlebar_overlay(dialog)


def apply_classic_header(dialog) -> None:
    """Classic header layout used when SteamGridDB logos are disabled or unavailable."""
    _cover_layout(dialog)


# ── SteamGridDB title logo ───────────────────────────────────────────────
# Logos are cached as <base>/image_cache/logos/<appid>.png. A game SteamGridDB
# has no logo for gets a <appid>.none marker so it is not asked again for a week.
LOGO_BOX_W = 230          # widest a logo may be
LOGO_BOX_H = 84           # tallest a logo may be
LOGO_TARGET_AREA = 230 * 62  # wide and square logos end up with similar visual weight
_LOGO_MISS_TTL = 7 * 86400


def _logo_cache_dir():
    from utils.helpers import get_base_path

    d = get_base_path() / "image_cache" / "logos"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as _silent_err:
        logger.debug("[hero_header] _logo_cache_dir: ignored %s", _silent_err, exc_info=False)
    return d


def _logo_miss_recent(appid: str) -> bool:
    marker = _logo_cache_dir() / f"{appid}.none"
    try:
        return marker.is_file() and (time.time() - marker.stat().st_mtime) < _LOGO_MISS_TTL
    except OSError:
        return False


def cached_logo(appid: str) -> QPixmap:
    f = _logo_cache_dir() / f"{appid}.png"
    if f.is_file():
        px = QPixmap(str(f))
        if not px.isNull():
            return px
    return QPixmap()


def _trim_transparent(px: QPixmap) -> QPixmap:
    """Crop fully transparent margins, so padding in the source does not shrink the logo."""
    img = px.toImage()
    if not img.hasAlphaChannel():
        return px
    w, h = img.width(), img.height()
    step = max(1, max(w, h) // 200)  # ~200 samples across: fast enough for the GUI thread
    left, top, right, bottom = w, h, -1, -1
    for y in range(0, h, step):
        for x in range(0, w, step):
            if (img.pixel(x, y) >> 24) & 0xFF > 12:
                if x < left: left = x
                if x > right: right = x
                if y < top: top = y
                if y > bottom: bottom = y
    if right < 0:
        return px
    left, top = max(0, left - step), max(0, top - step)
    right, bottom = min(w - 1, right + step), min(h - 1, bottom + step)
    if (right - left + 1) >= w - 2 and (bottom - top + 1) >= h - 2:
        return px
    return px.copy(left, top, right - left + 1, bottom - top + 1)


def fit_logo(px: QPixmap, dpr: float = 1.0) -> QPixmap:
    """Trim, then scale so every logo reads at a similar size.

    Fitting into a box alone makes square or tall logos tiny and lets wide ones
    fill everything; scaling to a target area, capped by the box, evens that out.
    Small sources are scaled up as well as down.
    """
    px = _trim_transparent(px)
    w, h = max(1, px.width()), max(1, px.height())
    scale = min(LOGO_BOX_W / w, LOGO_BOX_H / h, (LOGO_TARGET_AREA / (w * h)) ** 0.5)
    tw, th = max(1, round(w * scale)), max(1, round(h * scale))
    out = px.scaled(round(tw * dpr), round(th * dpr), Qt.AspectRatioMode.IgnoreAspectRatio,
                    Qt.TransformationMode.SmoothTransformation)
    out.setDevicePixelRatio(dpr)
    return out


def _pick_logo_asset(assets: list):
    """Highest-scored PNG that is not tiny; else the best of what there is."""
    pngs = [a for a in assets if str(a.get("mime", "")).endswith("png") or str(a.get("url", "")).endswith(".png")]
    pool = pngs or assets
    big = [a for a in pool if int(a.get("width") or 0) >= 300]
    return (big or pool or [None])[0]


def apply_logo_header(dialog, pixmap: QPixmap) -> None:
    """Logo header layout: the SteamGridDB title logo sits over the wide
    cover (bottom-left, replacing the text name as before); the metadata
    chrome moves to the Info aside or the cover's bottom row."""
    _cover_layout(dialog, logo_pixmap=pixmap)


def init_hero_v2(dialog, root) -> None:
    """Header: name with the mode logo, italic clickable AppID, and snippets
    for size, installed build (orange "!" when an update exists) and date."""
    from PyQt6.QtWidgets import QApplication

    is_atom = _is_atom_game(dialog)
    dialog.hero = HeroBanner(bg_hex=dialog.background_color)

    dialog.logo_lbl = QLabel()
    dialog.logo_lbl.setStyleSheet("background: transparent;")
    dialog.logo_lbl.hide()

    from utils.color_utils import get_raised_surface_tokens

    _tokens = get_raised_surface_tokens(getattr(dialog, "background_color", "#111318"))
    dialog.name_lbl = QLabel()
    _name_style = f"font-size: 20pt; font-weight: bold; color: {_tokens['ink']}; background: transparent;"
    dialog.name_lbl.setStyleSheet(_name_style)
    # Slightly smaller while scrolled/collapsed; restored at scroll top (see
    # GameDetailsDialogV2._sync_cover_title_text).
    dialog._name_lbl_full_style = _name_style
    dialog._name_lbl_collapsed_style = _name_style.replace("font-size: 20pt", "font-size: 16pt")
    dialog.name_lbl.setWordWrap(True)

    # Title row below the wide cover: big name + status line on the left,
    # the existing Verify action on the right (the Info tab adopts its
    # validate_btn into _title_actions_layout and folder_tile into the aside).
    dialog._title_bar_widget = QWidget()
    dialog._title_bar_widget.setObjectName("gameTitleBar")
    dialog._title_bar_widget.setStyleSheet("background: transparent;")
    _title_layout = QHBoxLayout(dialog._title_bar_widget)
    _title_layout.setContentsMargins(20, 10, 20, 10)
    _title_layout.setSpacing(16)
    _title_left = QVBoxLayout()
    _title_left.setContentsMargins(0, 0, 0, 0)
    _title_left.setSpacing(2)
    _title_left.addWidget(dialog.name_lbl, 0, Qt.AlignmentFlag.AlignLeft)
    dialog._status_lbl = QLabel()
    dialog._status_lbl.setStyleSheet(
        f"font-size: 10pt; color: {_tokens['ink_muted']}; background: transparent;"
    )
    _title_left.addWidget(dialog._status_lbl, 0, Qt.AlignmentFlag.AlignLeft)
    _title_layout.addLayout(_title_left, 1)
    dialog._title_actions_layout = QHBoxLayout()
    dialog._title_actions_layout.setContentsMargins(0, 0, 0, 0)
    dialog._title_actions_layout.setSpacing(10)
    dialog._title_actions_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
    _title_layout.addLayout(dialog._title_actions_layout, 0)

    dialog.mode_logo_lbl = QLabel()
    dialog.mode_logo_lbl.setStyleSheet("background: transparent;")
    _tier_hdr = _dialog_tier(dialog)
    _dlc_src = _dlc_injection_source(dialog)
    _steam_logo = is_atom or _tier_hdr == "catalog" or (_tier_hdr == "dlc_only" and _dlc_src == "native")
    px = _mode_logo_pixmap(_steam_logo, dpr=max(1.0, dialog.devicePixelRatioF()))
    if not px.isNull():
        dialog.mode_logo_lbl.setPixmap(px)
    dialog.mode_logo_lbl.setToolTip(
        "AT0-M DLC-Only: base game and DLC updates managed by Steam"
        if (_tier_hdr == "dlc_only" and _dlc_src == "native")
        else "ASSella DLC-Only: base game by Steam, DLC depots by ASSella"
        if _tier_hdr == "dlc_only"
        else "AT0-M: installed and updated by the Steam client"
        if is_atom
        else "Managed by Steam"
        if _steam_logo
        else "Managed by ASSella"
    )

    dialog.appid_lbl = QPushButton(str(dialog.appid))
    dialog.appid_lbl.setFlat(True)
    dialog.appid_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
    dialog.appid_lbl.setToolTip("Copy AppID")
    dialog.appid_lbl.setStyleSheet(
        "QPushButton { background: transparent; border: none; padding: 0; text-align: left;"
        " color: rgba(255,255,255,0.55); font-size: 11pt; font-style: italic; }"
        f"QPushButton:hover {{ color: {dialog.accent_color}; text-decoration: underline; }}"
    )

    def _copy_appid():
        QApplication.clipboard().setText(str(dialog.appid))
        dialog.appid_lbl.setText(f"{dialog.appid}  copied")
        from PyQt6 import sip
        from PyQt6.QtCore import QTimer

        def _restore() -> None:
            # The dialog may be closed and freed before the label resets.
            if not sip.isdeleted(dialog):
                dialog.appid_lbl.setText(str(dialog.appid))

        QTimer.singleShot(1200, _restore)

    dialog.appid_lbl.clicked.connect(_copy_appid)

    # Snippets: size · build · installed date
    if dialog.parent_window and hasattr(dialog.parent_window, "_format_size"):
        size_str = dialog.parent_window._format_size(dialog.game_data.get("size_on_disk", 0))
    else:
        sb = float(dialog.game_data.get("size_on_disk", 0) or 0)
        size_str = next(
            (f"{sb / f:.1f} {u}" for f, u in ((1024 ** 3, "GB"), (1024 ** 2, "MB"), (1024, "KB")) if sb >= f),
            f"{int(sb)} B",
        )
    dialog.size_val_lbl = _snippet(size_str, "Size on disk")
    dialog.size_val_lbl.setEnabled(False)

    dialog.build_val_lbl = _snippet("")
    dialog._hero_build_val_lbl = dialog.build_val_lbl
    installed_bid = dialog._get_installed_buildid()
    state = "unknown"
    if installed_bid:
        state = "ok"
        latest = str(dialog.game_data.get("buildid", "") or "")
        try:
            if latest and int(installed_bid) < int(latest):
                state = "update"
        except (ValueError, TypeError) as _silent_err:
            logger.debug("[hero_header] init_hero_v2: ignored %s", _silent_err, exc_info=False)
    set_build_snippet(dialog, installed_bid, state, f"Installed build {installed_bid}" if installed_bid else "")
    dialog.build_val_lbl.setCursor(Qt.CursorShape.ArrowCursor)
    dialog.build_val_lbl.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    dialog.build_val_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)

    date_str = get_installed_date(dialog)
    dialog.date_val_lbl = _snippet(date_str or "--/--/--",
                                   f"Installed build installed on {date_str}" if date_str else "Install date unknown")
    dialog.date_val_lbl.setEnabled(False)
    dialog.date_val_lbl.setVisible(bool(date_str))

    for w in (dialog.size_val_lbl, dialog.date_val_lbl):
        w.setStyleSheet(w.styleSheet() + " QPushButton:disabled { color: #E8E8EE; border: none; outline: none; }")

    _badge_h = _protondb_badge_size().height()
    dialog._denuvo_badge_lbl = QLabel()
    dialog._denuvo_badge_lbl.setFixedHeight(_badge_h)
    dialog._denuvo_badge_lbl.hide()

    dialog._proton_badge_lbl = QPushButton()
    dialog._proton_badge_lbl.setFixedHeight(_badge_h)
    dialog._proton_badge_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
    dialog._proton_badge_lbl.hide()
    dialog._proton_badge_lbl.clicked.connect(
        lambda: QDesktopServices.openUrl(QUrl(f"https://www.protondb.com/app/{dialog.appid}"))
    )
    dialog._proton_badge_btn = dialog._proton_badge_lbl

    dialog._steamdb_btn = QPushButton()
    dialog._steamdb_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    dialog._steamdb_btn.setToolTip(f"Open {dialog.appid} on SteamDB (https://steamdb.info/app/{dialog.appid}/)")
    # Same size as the ProtonDB badge (its "PLATINUM" size), with the white
    # lockup on a solid plate so it stays legible over any hero art.
    dialog._steamdb_btn.setFixedSize(_protondb_badge_size())
    # Plain text label (no wordmark icon): exactly "SteamDB", once.
    dialog._steamdb_btn.setText("SteamDB")

    dialog._steamdb_btn.setStyleSheet("""
        QPushButton {
            background-color: #16191f;
            border: none;
            outline: none;
            border-radius: 8px;
            padding: 2px 8px;
            color: #FFFFFF;
            font-size: 8.5pt;
            font-weight: bold;
        }
        QPushButton:hover {
            background-color: #232833;
            border: none;
            outline: none;
        }
        QPushButton:pressed {
            background-color: #0f1115;
            border: none;
            outline: none;
        }
        QPushButton:focus {
            background-color: #232833;
            border: none;
            outline: none;
        }
    """)
    dialog._steamdb_btn.clicked.connect(
        lambda: QDesktopServices.openUrl(QUrl(f"https://steamdb.info/app/{dialog.appid}/"))
    )

    # A cached logo is a local file read, so it is shown straight away; a
    # download only starts after the page is up (load_title_logo).
    from utils.settings import get_settings
    px_cached = QPixmap()
    if get_settings().value("steamgriddb_fetch_logos", False, type=bool):
        px_cached = cached_logo(str(dialog.appid))
    if not px_cached.isNull():
        apply_logo_header(dialog, px_cached)
    else:
        apply_classic_header(dialog)

    update_title(dialog)
    refresh_status_line(dialog)

    # Kept for older callers; no longer shown.
    dialog.cached_val_lbl = QLabel(get_manifest_age(dialog))
    dialog.lua_val_lbl = QLabel(get_lua_age(dialog))

    dialog.hero.set_pixmap(_fallback_cover_pixmap(dialog))
    load_hero_image(dialog)
    root.addWidget(dialog.hero)
    root.addWidget(dialog._title_bar_widget)
    if hasattr(dialog, "title_bar"):
        from ui.dialogs.game_details.window_style import apply_titlebar_overlay

        apply_titlebar_overlay(dialog)


def init_hero_legacy(dialog, root) -> None:
    """Legacy compact 65px header."""
    dialog._title_actions_layout = None
    dialog._status_lbl = None
    dialog.hero = HeroBanner(bg_hex=dialog.background_color)
    dialog.hero.setMinimumHeight(70)
    banner_layout = QHBoxLayout(dialog.hero)
    banner_layout.setContentsMargins(14, 6, 180, 6)
    banner_layout.setSpacing(0)

    name_col = QVBoxLayout()
    name_col.setSpacing(2)

    dialog._ratings_row = QHBoxLayout()
    dialog._ratings_row.setSpacing(6)
    dialog._ratings_row.setContentsMargins(0, 0, 0, 0)
    dialog._denuvo_badge_lbl = QLabel()
    dialog._denuvo_badge_lbl.hide()
    dialog._ratings_row.addWidget(dialog._denuvo_badge_lbl)
    dialog._ratings_row.addStretch()
    name_col.addLayout(dialog._ratings_row)

    dialog.name_lbl = QLabel()
    dialog.name_lbl.setStyleSheet(
        "font-size: 12.5pt; font-weight: bold; color: #FFFFFF; background: transparent;"
    )
    dialog.name_lbl.setWordWrap(True)
    name_col.addWidget(dialog.name_lbl)

    dialog.appid_lbl = QLabel(f"App ID: {dialog.appid}")
    dialog.appid_lbl.setStyleSheet(
        "font-size: 8pt; color: rgba(255, 255, 255, 0.4); background: transparent;"
    )
    name_col.addWidget(dialog.appid_lbl)
    name_col.addStretch()
    banner_layout.addLayout(name_col, 1)

    dialog._proton_badge_lbl = QPushButton()
    dialog._proton_badge_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
    dialog._proton_badge_lbl.hide()
    dialog._proton_badge_lbl.clicked.connect(
        lambda: QDesktopServices.openUrl(QUrl(f"https://www.protondb.com/app/{dialog.appid}"))
    )
    dialog._proton_badge_btn = dialog._proton_badge_lbl
    banner_layout.addWidget(dialog._proton_badge_lbl, 0, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight)

    update_title(dialog)

    load_hero_image(dialog)
    root.addWidget(dialog.hero)
    if hasattr(dialog, "title_bar"):
        from ui.dialogs.game_details.window_style import apply_titlebar_overlay

        apply_titlebar_overlay(dialog)


def update_title(dialog) -> None:
    """Update the hero banner title; Denuvo + ProtonDB shown as separate pill badges."""
    from utils.dlc_helpers import is_dlc_only_mode

    is_vm = bool(
        dialog.game_data.get("is_atom")
        or dialog.game_data.get("is_vapor")
        or dialog.game_data.get("is_plugin_game")
        or dialog.game_data.get("update_status") in ("vapor", "at0m", "at0-m")
        or dialog.game_data.get("source") in ("Vapor", "at0-m", "AT0-M")
    )
    installed_branch = "public" if is_vm else (
        dialog.settings.value(f"installed_branch/{dialog.appid}", "public", type=str) if dialog.settings else "public"
    )
    display_parts = [dialog.game_data.get("game_name", "Unknown")]
    if installed_branch and installed_branch != "public":
        display_parts.append(f"({installed_branch})")
    if is_dlc_only_mode(dialog.appid):
        display_parts.append("[DLC ONLY]")

    if hasattr(dialog, "name_lbl") and dialog.name_lbl:
        dialog.name_lbl.setText(" ".join(display_parts))
        apply_name_title_display(dialog)

    # --- Denuvo badge ---
    if hasattr(dialog, "_denuvo_badge_lbl") and dialog._denuvo_badge_lbl:
        from core.ratings import get_denuvo_status
        denuvo = get_denuvo_status(dialog.appid)
        if denuvo == "cracked":
            d_color, d_tip = "#81C784", "Denuvo: cracked"
        elif denuvo == "uncracked":
            d_color, d_tip = "#E57373", "Denuvo: not cracked"
        elif denuvo:
            d_color, d_tip = "#FFB74D", f"Denuvo: {denuvo}"
        else:
            d_color = None

        if d_color:
            dialog._denuvo_badge_lbl.setFixedHeight(_protondb_badge_size().height())
            dialog._denuvo_badge_lbl.setText("Denuvo")
            dialog._denuvo_badge_lbl.setToolTip(d_tip)
            dialog._denuvo_badge_lbl.setStyleSheet(
                f"color: {d_color}; background: rgba(0,0,0,0.35); border: none;"
                " border-radius: 8px; padding: 2px 8px; font-size: 8.5pt; font-weight: 600;"
            )
            dialog._denuvo_badge_lbl.show()
        else:
            dialog._denuvo_badge_lbl.hide()

    # --- ProtonDB badge ---
    if hasattr(dialog, "_proton_badge_lbl") and dialog._proton_badge_lbl:
        from core.ratings import get_protondb_tier
        tier = get_protondb_tier(dialog.appid)
        _tier_map = {
            "platinum": ("PLATINUM", "#263238", "#CFD8DC", "#ECEFF1", "#B0BEC5"),
            "gold":     ("GOLD",     "#111111", "#F59E0B", "#FBBF24", "#D97706"),
            "silver":   ("SILVER",   "#FFFFFF", "#546E7A", "#78909C", "#607D8B"),
            "bronze":   ("BRONZE",   "#FFFFFF", "#C2410C", "#FB923C", "#EA580C"),
            "borked":   ("BORKED",   "#FFFFFF", "#DC2626", "#F87171", "#EF4444"),
            "native":   ("NATIVE",   "#FFFFFF", "#16A34A", "#4ADE80", "#22C55E"),
        }
        if tier and tier in _tier_map:
            dialog._proton_badge_lbl.setFixedHeight(_protondb_badge_size().height())
            p_text, p_color, p_bg, p_border, p_hover = _tier_map[tier]
            dialog._proton_badge_lbl.setText(p_text)
            dialog._proton_badge_lbl.setStyleSheet(f"""
                QPushButton {{
                    color: {p_color};
                    background-color: {p_bg};
                    border: none;
                    border-radius: 8px;
                    padding: 2px 8px;
                    font-size: 8.5pt;
                    font-weight: bold;
                    letter-spacing: 0.5px;
                    outline: none;
                }}
                QPushButton:hover {{
                    background-color: {p_hover};
                    border: none;
                    outline: none;
                }}
                QPushButton:pressed {{
                    background-color: {p_bg};
                    border: none;
                    outline: none;
                }}
                QPushButton:focus {{
                    background-color: {p_hover};
                    border: none;
                    outline: none;
                }}
            """)
            dialog._proton_badge_lbl.setToolTip(f"Open {p_text} rating on ProtonDB (https://www.protondb.com/app/{dialog.appid})")
            dialog._proton_badge_lbl.show()
        elif tier is None:
            dialog._proton_badge_lbl.setFixedHeight(_protondb_badge_size().height())
            dialog._proton_badge_lbl.setText("FETCHING...")
            dialog._proton_badge_lbl.setStyleSheet("""
                QPushButton {
                    color: #D1D5DB;
                    background-color: #374151;
                    border: none;
                    border-radius: 8px;
                    padding: 2px 8px;
                    font-size: 8.5pt;
                    font-weight: bold;
                    letter-spacing: 0.5px;
                    outline: none;
                }
                QPushButton:hover {
                    background-color: #4B5563;
                    border: none;
                    outline: none;
                }
                QPushButton:pressed {
                    background-color: #374151;
                    border: none;
                    outline: none;
                }
                QPushButton:focus {
                    background-color: #4B5563;
                    border: none;
                    outline: none;
                }
            """)
            dialog._proton_badge_lbl.setToolTip(f"Checking ProtonDB rating for AppID {dialog.appid}...")
            dialog._proton_badge_lbl.show()
        else:
            dialog._proton_badge_lbl.hide()

    # Sync the dialog-level badge overlay (visibility + position from the
    # badges' own show/hide state). The legacy hero has no overlay.
    if getattr(dialog, "_badge_overlay", None) is not None:
        from ui.dialogs.game_details.window_style import position_badge_overlay

        position_badge_overlay(dialog)


def thin_line() -> QFrame:
    f = QFrame()
    f.setFrameShape(QFrame.Shape.HLine)
    f.setStyleSheet("background: rgba(255, 255, 255, 0.031); border: none; max-height: 1px;")
    return f


def section_title(dialog_or_text, text_or_color=None) -> QLabel:
    if isinstance(dialog_or_text, str):
        text = dialog_or_text
        accent_color = text_or_color or "#a1c9fd"
    else:
        text = text_or_color or ""
        accent_color = getattr(dialog_or_text, "accent_color", "#a1c9fd")
    lbl = QLabel(text.upper())
    lbl.setStyleSheet(
        f"color: {accent_color}; font-size: 8px; font-weight: bold;"
        "letter-spacing: 1px; border: none; background: transparent;"
    )
    return lbl


def card_btn(text: str, tooltip: str = None) -> QPushButton:
    b = QPushButton(text)
    b.setFixedHeight(30)
    if tooltip:
        b.setToolTip(tooltip)
    return b


def get_manifest_age(dialog) -> str:
    if dialog.appid in ("0", "N/A", "unknown"):
        return "N/A"
    from core.morrenus_api import get_manifest_zip_path, get_selected_branch
    fpath = get_manifest_zip_path(dialog.appid, get_selected_branch(dialog.appid))
    if fpath.exists():
        try:
            return format_time_diff(fpath.stat().st_mtime)
        except Exception as _silent_err:
            logger.debug("[hero_header] get_manifest_age: ignored %s", _silent_err, exc_info=False)
    return "Not cached"


def get_lua_age(dialog) -> str:
    if dialog.appid in ("0", "N/A", "unknown"):
        return "N/A"
    try:
        from managers.depot_key_manager import DepotKeyManager
        dkm = DepotKeyManager()
        ts = dkm.get_key_updated_at(dialog.appid)
        if ts:
            return format_time_diff(ts)
    except Exception as _silent_err:
        logger.debug("[hero_header] get_lua_age: ignored %s", _silent_err, exc_info=False)
    return "Not cached"


def get_last_checked(dialog) -> str:
    if dialog.appid in ("0", "N/A", "unknown"):
        return "Never"
    cache = get_update_cache()
    if cache:
        entry = cache._cache.get(str(dialog.appid))
        if entry and entry.get("updated_at"):
            try:
                return format_time_diff(entry.get("updated_at"))
            except Exception as _silent_err:
                logger.debug("[hero_header] get_last_checked: ignored %s", _silent_err, exc_info=False)
    return "Never"


def format_time_diff(ts) -> str:
    diff = int(time.time() - ts)
    if diff < 0:
        diff = 0
    if diff < 60:
        return "just now"
    elif diff < 3600:
        return f"{diff // 60}min ago"
    elif diff < 86400:
        return f"{diff // 3600}hr ago"
    elif diff < 2592000:
        return f"{diff // 86400}d ago"
    elif diff < 31536000:
        return f"{diff // 2592000}mo ago"
    else:
        return f"{diff // 31536000}yr ago"


def load_title_logo(dialog) -> None:
    """Fetch the SteamGridDB title logo once the page is up.

    Called (once) after the details dialog has shown. Does nothing when the
    logo is already on screen from the cache, when the feature is off, or when
    SteamGridDB had no logo recently. The download runs on a worker thread and
    the result is handed to the GUI thread with post_to_main_thread (a QTimer
    started from a plain Python thread never fires).
    """
    from utils.settings import get_settings

    settings = get_settings()
    if not settings.value("steamgriddb_fetch_logos", False, type=bool):
        return
    appid = str(getattr(dialog, "appid", "") or "")
    if not appid or appid in ("0", "N/A", "unknown"):
        return
    from PyQt6 import sip

    if sip.isdeleted(dialog) or getattr(dialog, "_logo_fetch_started", False):
        return
    dialog._logo_fetch_started = True
    if not cached_logo(appid).isNull() or _logo_miss_recent(appid):
        return

    import threading

    from utils.main_thread import post_to_main_thread

    cache_dir = _logo_cache_dir()

    def _apply(data: bytes) -> None:
        if sip.isdeleted(dialog) or not dialog.isVisible() or sip.isdeleted(dialog.hero):
            return
        px = QPixmap()
        if px.loadFromData(data) and not px.isNull():
            apply_logo_header(dialog, px)
            if hasattr(dialog, "_fit_height_for_tab"):
                dialog._fit_height_for_tab(0)

    def _worker() -> None:
        try:
            import requests

            from utils import steamgriddb as sgdb

            asset = _pick_logo_asset(sgdb.get_assets("logos", appid, settings=settings))
            url = asset.get("url") if asset else None
            if not url:
                (cache_dir / f"{appid}.none").touch()
                return
            resp = requests.get(url, timeout=10)
            if resp.status_code != 200 or not resp.content:
                return  # transient; try again next time
            tmp = cache_dir / f"{appid}.png.tmp"
            tmp.write_bytes(resp.content)
            tmp.replace(cache_dir / f"{appid}.png")
            post_to_main_thread(_apply, resp.content)
        except Exception as e:
            logger.debug(f"[HeroHeader] Title logo for {appid} failed: {e}")

    threading.Thread(target=_worker, name=f"sgdb-logo-{appid}", daemon=True).start()
