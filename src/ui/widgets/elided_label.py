"""A one-line label that shortens its text instead of widening its window."""

import re

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QLabel, QSizePolicy


class ElidedLabel(QLabel):
    """A single-line QLabel that elides with "..." and keeps the full text.

    A plain QLabel reports its whole text as ``minimumSizeHint()``. When such a
    label sits in a row that stretches across the window, a long string raises
    the window's minimum width - the download speed line made the frameless
    window grow for long game names. ``Ignored`` horizontal policy plus a zero
    minimum width removes that pressure, and the text is elided to whatever
    space the layout actually grants. The untruncated text stays available as
    ``full_text`` and in the tooltip.

    Opt-in ``preserve_suffix=True`` (used only by the download speed
    label): the region segment (always final) and the cap segment
    (wherever the shared format placed it — after the speed text, before
    a long phase, or after phase text) are reserved first and the
    variable head (phase/asset path/ETA) is elided instead — right-
    eliding the whole string would remove exactly the cap/region the
    user must always see. Rendered order is head + cap + region; at
    physically tiny widths the region wins over the cap. The default
    (off) keeps plain right-elision for every other label.
    """

    def __init__(
        self,
        text: str = "",
        parent=None,
        enable_tooltip: bool = True,
        preserve_suffix: bool = False,
    ):
        super().__init__(parent)
        self._full_text = ""
        self._enable_tooltip = enable_tooltip
        self._preserve_suffix = bool(preserve_suffix)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)
        self.setText(text)

    @property
    def full_text(self) -> str:
        return self._full_text

    def setText(self, text: str):  # noqa: N802 - Qt naming
        self._full_text = text or ""
        self._update_elided()

    def resizeEvent(self, event):  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        self._update_elided()

    # A formatter region tag is a short code (``maa2``/``Auto``/``N/A``)
    # or the numeric fallback (``cell 77``) — never a phrase with spaces.
    _REGION_TAG_RE = re.compile(r"^(?:[A-Za-z0-9][A-Za-z0-9_-]{0,19}|cell \d+|N/A)$")
    _CAP_RE = re.compile(r"\(cap:\s*[^)]*\)")

    @classmethod
    def _parse_fixed_segments(cls, text: str):
        """(head, cap_inner_or_None, region_tag_or_None) for speed text.

        The region is parsed INDEPENDENTLY as the final ``" | <tag>"``
        segment (recognised tag shape only, so a phase containing pipes
        cannot be mistaken for it). The cap is then extracted from
        wherever the shared format placed it — ``Speed: X (cap: …) |
        <long phase> | <region>`` (cap before phase) and ``<phase>
        (cap: …) | <region>`` (cap after phase) both parse — and removed
        from the head, whose remaining separators are normalised. The
        caller reassembles elided-head + cap + region.
        """
        region_tag = None
        core = text
        region_idx = text.rfind(" | ")
        if region_idx != -1:
            tail = text[region_idx + 3:].strip()
            if cls._REGION_TAG_RE.match(tail):
                region_tag = tail
                core = text[:region_idx]
        cap_inner = None
        matches = list(cls._CAP_RE.finditer(core))
        if matches:
            match = matches[-1]
            cap_inner = match.group(0)
            core = core[:match.start()] + core[match.end():]
            core = re.sub(r"\s+", " ", core).strip().strip("|").strip()
            core = re.sub(r"\s*\|\s*", " | ", core).strip()
        return core, cap_inner, region_tag

    def _render_preserving_suffix(self, metrics, width: int) -> str:
        head, cap, region_tag = self._parse_fixed_segments(self._full_text)
        if region_tag is None and cap is None:
            return metrics.elidedText(
                self._full_text, Qt.TextElideMode.ElideRight, width
            )
        region_seg = f" | {region_tag}" if region_tag else ""
        cap_seg = f" {cap}" if cap else ""
        region_w = metrics.horizontalAdvance(region_seg)
        cap_w = metrics.horizontalAdvance(cap_seg)
        # Priority under physically tiny widths: region first, then cap —
        # never the plain right-elision fallback that loses the region.
        if region_tag and width <= region_w:
            return metrics.elidedText(
                region_tag, Qt.TextElideMode.ElideRight, width
            )
        if cap_seg and region_w + cap_w < width:
            elided_head = metrics.elidedText(
                head, Qt.TextElideMode.ElideRight, width - region_w - cap_w
            )
            return elided_head + cap_seg + region_seg
        if region_seg and region_w < width:
            # Cap does not fit alongside the region: drop the cap, keep
            # the region adjacent to the elided head.
            elided_head = metrics.elidedText(
                head, Qt.TextElideMode.ElideRight, width - region_w
            )
            return elided_head + region_seg
        # No region (cap-only text) or head is empty: reserve the cap.
        fixed = (cap_seg + region_seg) if cap_seg else region_seg
        if fixed and metrics.horizontalAdvance(fixed) < width:
            elided_head = metrics.elidedText(
                head,
                Qt.TextElideMode.ElideRight,
                width - metrics.horizontalAdvance(fixed),
            )
            return elided_head + fixed
        return metrics.elidedText(
            self._full_text, Qt.TextElideMode.ElideRight, width
        )

    def _update_elided(self) -> None:
        width = self.width()
        if width <= 0:
            super().setText(self._full_text)
            if self._enable_tooltip:
                self.setToolTip("")
            return
        metrics = self.fontMetrics()
        if self._preserve_suffix:
            elided = self._render_preserving_suffix(metrics, width)
        else:
            elided = metrics.elidedText(
                self._full_text, Qt.TextElideMode.ElideRight, width
            )
        super().setText(elided)
        if self._enable_tooltip:
            if elided != self._full_text:
                self.setToolTip(self._full_text)
            else:
                self.setToolTip("")
        else:
            self.setToolTip("")
