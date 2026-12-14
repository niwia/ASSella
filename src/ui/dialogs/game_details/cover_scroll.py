"""
Collapsing-cover scroll behaviour for GameDetailsDialogV2.

Extracted as a plain mixin (placed before QDialog in the dialog's bases so
``super().eventFilter`` in the mixin resolves to ``QDialog.eventFilter``).
The dialog owns the hero widget and page stack; this mixin only drives the
cover height from the active page's scrollbar.
"""

import logging

from PyQt6.QtCore import QEvent
from PyQt6.QtWidgets import QScrollArea

from ui.dialogs.game_details.hero_header import (
    COVER_HEIGHT,
    COLLAPSED_COVER_HEIGHT,
    apply_name_title_display,
)
from ui.dialogs.game_details.window_style import position_titlebar_overlay

logger = logging.getLogger(__name__)


class CoverScrollMixin:
    """Collapsing-cover state, scroll binding, and height animation."""

    COVER_COLLAPSED_HEIGHT = COLLAPSED_COVER_HEIGHT
    COVER_ANIM_MS = 160

    def _init_cover_state(self):
        # Collapsing-cover state (see _on_cover_scroll_value): the cover
        # shrinks 1:1 with the active page's absolute scroll value down to a
        # sliver, and restores at scroll top. Absolute (not fraction-of-max)
        # mapping plus an applying-guard keep the scrollbar from feeding
        # back into the animation, and the dialog itself never resizes.
        self._cover_full_height = COVER_HEIGHT if self.USE_V2_HERO else 70
        self._cover_target_height = self._cover_full_height
        self._cover_title_fallback = False
        self._cover_scroll_bar = None
        self._cover_viewport = None
        self._cover_anim = None
        self._cover_applying = False
        # Async-clamp bookkeeping: Qt emits rangeChanged before the
        # valueChanged that clamps a now-too-large value when the viewport
        # grows, possibly a frame after _cover_applying has cleared. The
        # pending-clamp flag distinguishes that automatic clamp (retain the
        # target) from a genuine user scroll; _cover_at_bottom latches the
        # fully-collapsed target while at the bottom through such clamps.
        self._cover_last_value = 0
        self._cover_last_max = 0
        self._cover_expect_clamp = False
        self._cover_expected_clamp_value = 0
        self._cover_at_bottom = False

    # ── Collapsing cover: driven by the active page's vertical scroll ──
    def _cover_hero(self):
        """The widget whose height the cover drives (dialog owns the hero)."""
        return getattr(self, "hero", None)

    def _active_scroll_area(self):
        """The active page's primary scroll area (never a hidden page's)."""
        if not hasattr(self, "stacked"):
            return None
        page = self.stacked.currentWidget()
        if page is None:
            return None
        for attr in ("uninstall_scroll", "builds_scroll", "achievements_scroll"):
            area = getattr(self, attr, None)
            if area is not None:
                w = area
                while w is not None:
                    if w is page:
                        return area
                    w = w.parentWidget()
        areas = page.findChildren(QScrollArea)
        return areas[0] if areas else None

    def _disconnect_cover_bar(self, bar):
        """The single disconnect path for the cover scrollbar binding."""
        if bar is None:
            return
        try:
            bar.valueChanged.disconnect(self._on_cover_scroll_value)
            bar.rangeChanged.disconnect(self._on_cover_range_changed)
        except (RuntimeError, TypeError) as e:
            logger.debug("[GameDetails] Could not disconnect cover scrollbar: %s", e)

    def _clear_cover_viewport_filter(self):
        viewport = getattr(self, "_cover_viewport", None)
        self._cover_viewport = None
        if viewport is not None:
            try:
                viewport.removeEventFilter(self)
            except (RuntimeError, TypeError) as e:
                logger.debug("[GameDetails] Could not detach cover viewport filter: %s", e)

    def eventFilter(self, watched, event):
        # Wheel-up escape for short scroll ranges: when collapsing made the
        # content fit exactly, the scrollbar clamps to 0 and can emit no
        # further valueChanged to restore the cover. The first wheel-ups
        # restore it instead (repeated ticks just retarget the one running
        # animation — no new animation/timer is created while it runs).
        if watched is getattr(self, "_cover_viewport", None) and event.type() == QEvent.Type.Wheel:
            bar = getattr(self, "_cover_scroll_bar", None)
            hero = self._cover_hero()
            full = int(getattr(self, "_cover_full_height", COVER_HEIGHT))
            if bar is not None and hero is not None:
                delta_y = event.angleDelta().y()
                if delta_y > 0 and bar.value() == 0 and hero.height() < full:
                    self._animate_cover_to(full)
                    return True
                # Wheel-down while already at the (clamped) bottom emits no
                # valueChanged, so latch the bottom here instead: further
                # wheel-down completes the collapse a clamped partial
                # scroll left pending. Retargeting only, no new animation.
                if (delta_y < 0 and bar.value() > 0 and bar.value() >= bar.maximum()
                        and hero.height() > self._cover_floor_height()):
                    self._cover_at_bottom = True
                    self._animate_cover_to(self._cover_floor_height())
                    return True
        return super().eventFilter(watched, event)

    def _bind_cover_scroll(self):
        """Bind collapse to the active page's scrollbar, exactly once.

        The previous page's bar is disconnected first, so switching tabs can
        never stack duplicate handlers; hidden (unbuilt) pages are untouched.
        """
        if not self.USE_V2_HERO:
            return None
        area = self._active_scroll_area()
        bar = area.verticalScrollBar() if area is not None else None
        if bar is getattr(self, "_cover_scroll_bar", None):
            return bar
        self._disconnect_cover_bar(getattr(self, "_cover_scroll_bar", None))
        self._clear_cover_viewport_filter()
        self._cover_scroll_bar = bar
        self._cover_expect_clamp = False
        self._cover_at_bottom = bool(bar is not None and bar.value() > 0 and bar.value() >= bar.maximum())
        self._cover_last_value = bar.value() if bar is not None else 0
        self._cover_last_max = bar.maximum() if bar is not None else 0
        if bar is not None:
            bar.valueChanged.connect(self._on_cover_scroll_value)
            bar.rangeChanged.connect(self._on_cover_range_changed)
            viewport = area.viewport() if area is not None else None
            if viewport is not None:
                viewport.installEventFilter(self)
                self._cover_viewport = viewport
        return bar

    def _unbind_cover_scroll(self):
        self._disconnect_cover_bar(getattr(self, "_cover_scroll_bar", None))
        self._cover_scroll_bar = None
        self._cover_expect_clamp = False
        self._clear_cover_viewport_filter()
        anim = getattr(self, "_cover_anim", None)
        if anim is not None:
            anim.stop()
            self._cover_anim = None

    def _cover_target_for_value(self, value: int) -> int:
        full = int(getattr(self, "_cover_full_height", COVER_HEIGHT))
        floor = min(int(self.COVER_COLLAPSED_HEIGHT), full)
        return max(floor, min(full, full - max(0, int(value))))

    def _cover_floor_height(self) -> int:
        full = int(getattr(self, "_cover_full_height", COVER_HEIGHT))
        return min(int(self.COVER_COLLAPSED_HEIGHT), full)

    def _on_cover_range_changed(self, minimum: int, maximum: int):
        # Qt emits rangeChanged immediately before any valueChanged that
        # clamps the value into the new range. If the last known value is
        # now out of range, the next valueChanged is that automatic clamp —
        # not a user scroll — whenever it arrives (the viewport resize that
        # caused it may be applied a frame after _cover_applying clears).
        self._cover_last_max = int(maximum)
        if self._cover_last_value > int(maximum):
            self._cover_expect_clamp = True
            self._cover_expected_clamp_value = int(maximum)
        else:
            self._cover_expect_clamp = False

    def _on_cover_scroll_value(self, value: int):
        # Consume a pending automatic clamp first (retaining the current
        # target / bottom latch), then the synchronous applying-guard, and
        # only then treat the emission as a genuine scroll. Genuine scrolls
        # that reach the bottom latch the fully-collapsed target; scrolling
        # away from the bottom (or to the top) unlatches it, so restoring
        # at the top needs no feedback through the clamped range.
        value = int(value)
        clamped = bool(
            getattr(self, "_cover_expect_clamp", False)
            and value == getattr(self, "_cover_expected_clamp_value", None)
        )
        if clamped:
            self._cover_expect_clamp = False
        self._cover_last_value = value
        if clamped or getattr(self, "_cover_applying", False):
            return
        bar = getattr(self, "_cover_scroll_bar", None)
        maxv = bar.maximum() if bar is not None else 0
        self._cover_last_max = maxv
        if value > 0 and value >= maxv:
            self._cover_at_bottom = True
        elif value < maxv:
            self._cover_at_bottom = False
        if getattr(self, "_cover_at_bottom", False):
            target = self._cover_floor_height()
        else:
            target = self._cover_target_for_value(value)
        self._animate_cover_to(target)

    def _sync_cover_from_scroll(self, animate: bool = True):
        if not self.USE_V2_HERO:
            return
        bar = getattr(self, "_cover_scroll_bar", None)
        value = bar.value() if bar is not None else 0
        if bar is not None:
            self._cover_at_bottom = bool(value > 0 and value >= bar.maximum())
        if getattr(self, "_cover_at_bottom", False):
            target = self._cover_floor_height()
        else:
            target = self._cover_target_for_value(value)
        if animate and self.isVisible():
            self._animate_cover_to(target)
        else:
            # A still-running animation to another page's target must not
            # fight the direct sync that follows a tab switch.
            anim = getattr(self, "_cover_anim", None)
            if anim is not None:
                anim.stop()
                self._cover_anim = None
            self._cover_target_height = target
            self._apply_cover_height(target)

    def _apply_cover_height(self, height: int):
        self._cover_applying = True
        try:
            hero = self._cover_hero()
            if hero is not None and (hero.height() != int(height) or hero.minimumHeight() != int(height)):
                hero.setFixedHeight(int(height))
        finally:
            self._cover_applying = False
        self._sync_cover_title_text()

    def _animate_cover_to(self, target: int):
        full = int(getattr(self, "_cover_full_height", COVER_HEIGHT))
        floor = min(int(self.COVER_COLLAPSED_HEIGHT), full)
        target = max(floor, min(full, int(target)))
        self._cover_target_height = target
        hero = self._cover_hero()
        if hero is None:
            return
        current = hero.height() or hero.minimumHeight() or target
        if abs(target - current) < 2:
            if current != target:
                self._apply_cover_height(target)
            else:
                self._sync_cover_title_text()
            return
        anim = getattr(self, "_cover_anim", None)
        if anim is not None and anim.state() == anim.State.Running:
            anim.setEndValue(target)  # retarget in place; no per-tick restart
            return
        from PyQt6.QtCore import QEasingCurve, QVariantAnimation

        anim = QVariantAnimation(self)
        anim.setStartValue(current)
        anim.setEndValue(target)
        anim.setDuration(int(self.COVER_ANIM_MS))
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.valueChanged.connect(self._on_cover_anim_step)
        anim.finished.connect(self._on_cover_anim_finished)
        self._cover_anim = anim
        anim.start()

    def _on_cover_anim_step(self, value):
        self._apply_cover_height(int(value))

    def _on_cover_anim_finished(self):
        anim = getattr(self, "_cover_anim", None)
        self._cover_anim = None
        if anim is not None:
            anim.deleteLater()  # one animation at a time; none accumulate
        self._sync_cover_title_text()
        position_titlebar_overlay(self)

    def _sync_cover_title_text(self):
        """Swap the clipped logo for the text name once the cover is slim."""
        hero = self._cover_hero()
        if hero is None:
            return
        full = int(getattr(self, "_cover_full_height", COVER_HEIGHT))
        current = hero.height() or hero.minimumHeight() or full
        fallback = current < full * 0.65
        if fallback == getattr(self, "_cover_title_fallback", False):
            return
        self._cover_title_fallback = fallback
        name_lbl = getattr(self, "name_lbl", None)
        if name_lbl is not None:
            name_lbl.setVisible(fallback or not getattr(self, "_has_title_logo", False))
            # Slightly smaller title while scrolled/collapsed, restored at top.
            full_style = getattr(self, "_name_lbl_full_style", None)
            collapsed_style = getattr(self, "_name_lbl_collapsed_style", None)
            if full_style and collapsed_style:
                desired_style = collapsed_style if fallback else full_style
                if name_lbl.styleSheet() != desired_style:
                    name_lbl.setStyleSheet(desired_style)
            # Collapsed: one elided line that fits the allocated title-row
            # height (wrapped multi-line titles overflow and clip through the
            # cover/tab bar); expanded: full wrapped text restored.
            name_lbl.setWordWrap(not fallback)
            apply_name_title_display(self)
