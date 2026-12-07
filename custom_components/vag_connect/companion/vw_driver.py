# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Navigation and command flows for the verified Volkswagen Android app."""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from .screen import UiNode, parse_ui_dump
from .transport import CompanionAutomationPaused, CompanionTransportError, NetworkAdbTransport
from .vw_screen import (
    FIND_VEHICLE_DESC,
    charge_limit_gesture,
    find_by_desc,
    find_by_label,
    find_by_rid,
    find_by_text,
    centered_vehicle_marker_point,
    map_details_close,
    overview_vehicle_name,
    parse_climate,
    parse_climate_settings,
    parse_shared_location,
    parse_vehicle_health,
    parse_vehicle_settings,
    parse_zones,
    row_toggle,
    vertical_scroll_gesture,
    vehicle_map_share,
    zones_navigation_node,
)

_LOGGER = logging.getLogger(__name__)

# Find vehicle -> centre tap attempts, and the base wait for the map camera.
_MARKER_ATTEMPTS = 3
_CAMERA_SETTLE_S = 0.75
_CARD_TIMEOUT_S = 4.0

_VW_PACKAGE = "com.volkswagen.weconnect"
# Google Play's in-app update sheet is drawn in a Play-owned window on top of
# the VW app. While it is up the VW-only snapshot is empty and relaunching the
# app does not remove it, so every route failed with "could not return to
# overview" until someone closed it by hand.
_PLAY_PACKAGE = "com.android.vending"


class VolkswagenAppDriver:
    """Drive We Connect 4.3.2 through grounded accessibility identifiers."""

    def __init__(
        self,
        transport: NetworkAdbTransport,
        *,
        settle_s: float = 0.25,
    ) -> None:
        self._t = transport
        self._settle_s = settle_s
        self._foregrounded = False

    async def _settle(self) -> None:
        if self._settle_s:
            await asyncio.sleep(self._settle_s)

    async def _nodes(self) -> list[UiNode]:
        return parse_ui_dump(await self._t.dump_ui())

    async def _wait_for_nodes(
        self,
        predicate: Callable[[list[UiNode]], bool],
        *,
        reason: str,
        active_window: bool = False,
        require_stable: bool = True,
        timeout_s: float = 4.0,
    ) -> list[UiNode]:
        """Poll the fast agent until the destination screen is actually ready."""
        deadline = asyncio.get_running_loop().time() + timeout_s
        last_error: CompanionTransportError | None = None
        last_signature: tuple[object, ...] | None = None
        while asyncio.get_running_loop().time() < deadline:
            try:
                xml = await (
                    self._t.dump_active_ui()
                    if active_window
                    else self._t.dump_ui()
                )
                nodes = parse_ui_dump(xml)
                if predicate(nodes):
                    if not require_stable:
                        return nodes
                    signature: tuple[object, ...] = tuple(
                        (
                            node.resource_id,
                            node.text,
                            node.content_desc,
                            node.bounds,
                            node.clickable,
                            node.checked,
                        )
                        for node in nodes
                    )
                    if signature == last_signature:
                        return nodes
                    last_signature = signature
                else:
                    last_signature = None
            except CompanionAutomationPaused:
                raise
            except CompanionTransportError as err:
                last_error = err
            await asyncio.sleep(0.15)
        suffix = f": {last_error}" if last_error else ""
        raise CompanionTransportError(
            f"Volkswagen app: timed out waiting for {reason}{suffix}"
        )

    async def _tap(
        self, node: UiNode | None, *, reason: str,
        validate_screen: Callable[[list[UiNode]], bool] | None = None,
        allow_clipped: bool = False,
        packages: frozenset[str] = frozenset({"", _VW_PACKAGE}),
        active_window: bool = False,
    ) -> None:
        if (node is None or node.tap_point is None
                or (node.visible_bounds != node.bounds and not allow_clipped)):
            raise CompanionTransportError(f"Volkswagen app: could not find {reason}")
        if allow_clipped:
            # The map card's Close icon slightly overlaps its ScrollView edge.
            # Only explicitly opted-in controls may use their visible centre,
            # and a mostly hidden control is still not a safe target.
            assert node.bounds is not None and node.visible_bounds is not None
            left, top, right, bottom = node.bounds
            vl, vt, vr, vb = node.visible_bounds
            if (vr - vl) * (vb - vt) < (right - left) * (bottom - top) / 2:
                raise CompanionTransportError(f"Volkswagen app: {reason} is mostly clipped; no tap sent")
        # A layout transition between locating and tapping must not send a tap
        # to whatever happens to occupy the old coordinates.
        current = (
            parse_ui_dump(await self._t.dump_active_ui())
            if active_window
            else await self._nodes()
        )
        if validate_screen is not None and not validate_screen(current):
            raise CompanionTransportError(f"Volkswagen app: screen verification failed before {reason}; no tap sent")
        if not any(
            n.enabled and n.bounds == node.bounds and n.visible_bounds == node.visible_bounds
            and (n.resource_id, n.text, n.content_desc, n.clazz, n.checkable, n.checked)
            == (node.resource_id, node.text, node.content_desc, node.clazz, node.checkable, node.checked)
            and n.package in packages
            for n in current
        ):
            raise CompanionTransportError(f"Volkswagen app: layout changed before {reason}; no tap sent")
        await self._t.tap(*node.tap_point)
        await self._settle()

    async def _tap_rid(self, nodes: list[UiNode], rid: str) -> None:
        await self._tap(find_by_rid(nodes, rid), reason=f"resource-id {rid}")

    async def _tap_desc(self, nodes: list[UiNode], pattern: str) -> None:
        await self._tap(find_by_desc(nodes, pattern), reason=f"description {pattern}")

    async def _tap_text(self, nodes: list[UiNode], pattern: str) -> None:
        await self._tap(find_by_text(nodes, pattern), reason=f"text {pattern}")

    @staticmethod
    def _is_synchronising(nodes: list[UiNode]) -> bool:
        return any(
            re.search(r"Currently synchronising", node.content_desc or node.text)
            for node in nodes
        )

    @staticmethod
    def _has_charge_limit_notice(nodes: list[UiNode]) -> bool:
        return any(
            re.search(r"You have increased the target charge level", node.text or node.content_desc)
            for node in nodes
        )

    async def _dismiss_charge_limit_notice(self, nodes: list[UiNode]) -> list[UiNode]:
        if self._has_charge_limit_notice(nodes):
            # Only acknowledge the identified Battery Care information sheet.
            # Never click a generic confirmation on an unknown dialog. The
            # Compose button exposes "Got it" as content-desc, not text.
            await self._tap(find_by_label(nodes, r"^Got it$"), reason="Battery Care notice Got it")
            return await self._wait_for_nodes(
                lambda current: not self._has_charge_limit_notice(current)
                and parse_vehicle_settings(current).get("target_soc") is not None,
                reason="charge-limit settings after Battery Care notice",
                timeout_s=10.0,
            )
        return nodes

    @staticmethod
    def _play_update_dismiss(nodes: list[UiNode]) -> UiNode | None:
        """The close (X) control of Google Play's "Update available" sheet.

        Only a window that belongs entirely to Google Play and is identified
        as the update sheet qualifies; "Update" itself is never tapped.
        """
        if not nodes or not any(n.package == _PLAY_PACKAGE for n in nodes):
            return None
        if any(n.package not in {"", _PLAY_PACKAGE} for n in nodes):
            return None
        if find_by_desc(nodes, r"^\s*Update available") is None:
            return None
        dismiss = find_by_desc(nodes, r"^Dismiss update dialog$")
        return dismiss if dismiss is not None and dismiss.clickable else None

    async def _dismiss_play_update_sheet(self) -> bool:
        """Close a Google Play update sheet covering the VW app, if present."""
        try:
            nodes = parse_ui_dump(await self._t.dump_active_ui())
        except CompanionAutomationPaused:
            raise
        except CompanionTransportError:
            return False
        dismiss = self._play_update_dismiss(nodes)
        if dismiss is None:
            return False
        _LOGGER.info("Companion: closing the Google Play update sheet over the Volkswagen app")
        await self._tap(
            dismiss, reason="Google Play update sheet close",
            packages=frozenset({"", _PLAY_PACKAGE}), active_window=True,
        )
        await self._wait_for_nodes(
            lambda current: self._play_update_dismiss(current) is None,
            reason="Google Play update sheet to close",
            active_window=True,
        )
        return True

    @staticmethod
    def _safe_navigation_node(nodes: list[UiNode]) -> UiNode | None:
        """Find a VW-owned close/up control without ever using global Back."""
        for resource_id in (
            "vwd_navigation_button",
            "vehicleHealthBack",
            "climatisationSettingsLeading",
        ):
            node = find_by_rid(nodes, resource_id)
            if node is not None and node.tap_point is not None:
                return node
        # Bottom sheets (e.g. the range/charging detail) expose their X only
        # as content-desc "Close" next to a "Close sheet" scrim.
        if find_by_desc(nodes, r"^Close sheet$") is not None:
            close = find_by_desc(nodes, r"^Close$")
            if close is not None and close.tap_point is not None:
                return close
        return zones_navigation_node(nodes)

    async def ensure_overview(self) -> list[UiNode]:
        """Return through VW-owned controls; never global-BACK out of the app."""
        for _ in range(12):
            if (
                not self._foregrounded
                or not await self._t.is_foreground(_VW_PACKAGE)
            ):
                if await self._dismiss_play_update_sheet():
                    continue
                await self._t.foreground_app(_VW_PACKAGE)
                self._foregrounded = True
                # Foreground becomes true while the splash/Compose tree may
                # still be empty. Do not interpret that loading window as a
                # nested screen and immediately BACK out of the app.
                await self._settle()
            try:
                nodes = await self._nodes()
            except CompanionAutomationPaused:
                raise
            except CompanionTransportError:
                # The update sheet may pop up right after (re)launching.
                if await self._dismiss_play_update_sheet():
                    continue
                raise
            if self._has_charge_limit_notice(nodes):
                await self._dismiss_charge_limit_notice(nodes)
                continue
            if find_by_rid(nodes, "rangeTile") and find_by_rid(nodes, "climateTile"):
                return nodes
            vehicle_tab = find_by_rid(nodes, "vehicle_tab_navigation")
            if vehicle_tab is not None and vehicle_tab.clickable:
                await self._tap(vehicle_tab, reason="Vehicle tab")
                continue
            # VW detail sheets expose their own X/up button. Tapping it is
            # bounded to the app; unlike GLOBAL_ACTION_BACK it can never reveal
            # Android Settings when the Compose navigation stack is shallow.
            navigation = self._safe_navigation_node(nodes)
            if navigation is not None and navigation.tap_point is not None:
                await self._tap(navigation, reason="Volkswagen navigation button")
                continue
            # Splash/loading/animation: wait for a known safe control. On an
            # unknown redesign, fail visibly after the cap instead of guessing.
            await self._settle()
        raise CompanionTransportError("Volkswagen app: could not return to overview")

    @staticmethod
    def _fully_visible(node: UiNode | None) -> bool:
        return node is not None and node.visible_bounds is not None and node.visible_bounds == node.bounds

    async def _scroll_to(
        self, nodes: list[UiNode], selector: Callable[[list[UiNode]], UiNode | None],
        *, reason: str,
    ) -> list[UiNode]:
        for attempt in range(7):
            if self._fully_visible(selector(nodes)):
                return nodes
            gesture = vertical_scroll_gesture(nodes)
            if attempt == 6 or gesture is None:
                break
            # Re-evaluate the container before moving; its viewport may resize
            # when system bars, text scaling or a sheet changes.
            latest = await self._nodes()
            if vertical_scroll_gesture(latest) != gesture:
                raise CompanionTransportError(f"Volkswagen app: layout changed before scrolling to {reason}")
            await self._t.swipe(*gesture, 500)
            after = await self._wait_for_nodes(bool, reason=f"scroll to {reason}")
            if after == nodes:
                break  # end of list: no repeated swipes into unrelated controls
            nodes = after
        raise CompanionTransportError(f"Volkswagen app: {reason} is not fully visible; unsupported layout")

    async def _overview_scrolled(
        self, target: str = r"^Settings\. Open details$"
    ) -> list[UiNode]:
        return await self._scroll_to(
            await self.ensure_overview(), lambda nodes: find_by_desc(nodes, target),
            reason=target,
        )

    async def _read_climate(self) -> dict[str, object]:
        try:
            nodes = await self.ensure_overview()
            await self._tap_rid(nodes, "climateTile")
            detail = await self._wait_for_nodes(
                lambda current: find_by_rid(current, "clima_compose_view") is not None,
                reason="climate detail",
            )
            out = parse_climate(detail)
            await self._tap_rid(detail, "clima_settings_compose_view")
            settings = await self._wait_for_nodes(
                lambda current: (
                    find_by_rid(current, "climatisationSettingsLeading") is not None
                    or find_by_rid(current, "ClimatisationAtUnlockEnabled") is not None
                ),
                reason="climate settings",
            )
            out.update(parse_climate_settings(settings))
            if find_by_text(settings, r"^Zones$") is not None:
                await self._tap_text(settings, r"^Zones$")
                zones = await self._wait_for_nodes(
                    lambda current: find_by_text(current, r"^Front left$") is not None,
                    reason="climate zones",
                )
                out.update(parse_zones(zones))
            return out
        finally:
            await self.ensure_overview()

    async def _read_vehicle_settings(self) -> dict[str, object]:
        opened = False
        try:
            nodes = await self._overview_scrolled()
            await self._tap_desc(nodes, r"^Settings\. Open details$")
            opened = True
            settings = await self._wait_for_nodes(
                lambda current: find_by_rid(current, "subtitle") is not None,
                reason="vehicle settings",
            )
            return parse_vehicle_settings(settings)
        finally:
            if opened:
                await self.ensure_overview()

    async def _read_health(self) -> dict[str, object]:
        opened = False
        try:
            nodes = await self._overview_scrolled(r"^Vehicle Health Report\. Open details$")
            await self._tap_desc(nodes, r"^Vehicle Health Report\. Open details$")
            opened = True
            health = await self._wait_for_nodes(
                lambda current: find_by_rid(current, "vehicleHealthBack") is not None,
                reason="vehicle health report",
            )
            return parse_vehicle_health(health)
        finally:
            if opened:
                await self.ensure_overview()

    async def _close_map_card(self, nodes: list[UiNode]) -> list[UiNode]:
        """Close an open map details card (vehicle or POI); no-op when none."""
        if find_by_desc(nodes, r"^Close details view$") is None:
            return nodes
        await self._tap(
            map_details_close(nodes), reason="map details card Close", allow_clipped=True,
            validate_screen=lambda current: map_details_close(current) is not None,
        )
        return await self._wait_for_nodes(
            lambda current: find_by_desc(current, FIND_VEHICLE_DESC) is not None
            and find_by_desc(current, r"^Close details view$") is None
            and find_by_text(current, r"^Share$") is None,
            reason="map details card to close",
        )

    async def _read_location(self) -> dict[str, object]:
        nodes = await self.ensure_overview()
        vehicle_name = overview_vehicle_name(nodes)
        if vehicle_name is None:
            raise CompanionTransportError("Volkswagen app: vehicle name unavailable; cannot verify map card")
        await self._tap_rid(nodes, "cat_nav_map_tab_navigation")
        map_nodes = await self._wait_for_nodes(
            lambda current: find_by_desc(current, FIND_VEHICLE_DESC) is not None,
            reason="vehicle map",
        )
        vehicle_card: list[UiNode] | None = None
        wrong_card: CompanionTransportError | None = None
        for attempt in range(_MARKER_ATTEMPTS):
            # VW can update an open card's address while its Share action
            # retains the previous parking coordinates, and a POI card selected
            # by a previous attempt hides the marker. Always start from a map
            # without any details card and select the centred marker afresh.
            map_nodes = await self._close_map_card(map_nodes)
            await self._tap_desc(map_nodes, FIND_VEHICLE_DESC)
            # Map camera animation is not represented in accessibility node
            # bounds. After the car moved far away, the camera may still show
            # the old parking place (often a charger POI) when the first wait
            # elapses, so later attempts wait longer.
            await asyncio.sleep(_CAMERA_SETTLE_S * (attempt + 1))
            map_nodes = await self._wait_for_nodes(
                lambda current: centered_vehicle_marker_point(current) is not None,
                reason="centred vehicle map (viewport/card cannot be verified)",
            )
            marker = centered_vehicle_marker_point(map_nodes)
            if marker is None or centered_vehicle_marker_point(await self._nodes()) != marker:
                raise CompanionTransportError("Volkswagen app: map layout changed; no marker tap sent")
            await self._t.tap(*marker)
            try:
                vehicle_card = await self._wait_for_nodes(
                    lambda current: vehicle_map_share(current, vehicle_name) is not None,
                    reason="fresh matching vehicle parking card (name, Parked since, Share)",
                    timeout_s=_CARD_TIMEOUT_S,
                )
                break
            except CompanionAutomationPaused:
                raise
            except CompanionTransportError as error:
                wrong_card = error
                _LOGGER.debug(
                    "Volkswagen map centre did not select the vehicle (attempt %d/%d)",
                    attempt + 1, _MARKER_ATTEMPTS,
                )
                map_nodes = await self._nodes()
        if vehicle_card is None:
            try:
                # Do not leave a POI card that would hide the marker next time.
                await self._close_map_card(await self._nodes())
            except CompanionAutomationPaused:
                raise
            except CompanionTransportError:
                pass
            assert wrong_card is not None
            raise wrong_card
        await self._tap(
            vehicle_map_share(vehicle_card, vehicle_name), reason="verified vehicle Share",
            validate_screen=lambda current: vehicle_map_share(current, vehicle_name) is not None,
        )
        share_sheet = await self._wait_for_nodes(
            lambda current: bool(parse_shared_location(current)),
            reason="shared Google Maps URL",
            active_window=True,
            require_stable=False,
        )
        return parse_shared_location(share_sheet)

    async def read_extended(self) -> dict[str, object]:
        """Read every confirmed multi-screen ID.3 value, failure-soft per route."""
        out: dict[str, object] = {}
        routes: tuple[Callable[[], Awaitable[dict[str, object]]], ...] = (
            self._read_climate,
            self._read_vehicle_settings,
            self._read_health,
            self._read_location,
        )
        for route in routes:
            try:
                out.update(await route())
            except CompanionAutomationPaused:
                raise
            except CompanionTransportError as error:
                # One redesigned screen must not discard values from the other
                # three; the channel's overview read remains authoritative.
                _LOGGER.warning("Companion optional route %s skipped: %s", route.__name__, error)
            finally:
                try:
                    await self.ensure_overview()
                except CompanionTransportError:
                    pass
        return out

    async def _open_climate(self) -> list[UiNode]:
        nodes = await self.ensure_overview()
        await self._tap_rid(nodes, "climateTile")
        return await self._wait_for_nodes(
            lambda current: find_by_rid(current, "clima_compose_view") is not None,
            reason="climate detail",
        )

    async def start_climate(self) -> None:
        nodes = await self._open_climate()
        button = find_by_rid(nodes, "cta_start") or find_by_text(nodes, r"^Start$")
        await self._tap(button, reason="Start climate button")
        await self.ensure_overview()

    async def stop_climate(self) -> None:
        nodes = await self._open_climate()
        button = find_by_rid(nodes, "cta_stop") or find_by_text(nodes, r"^Stop$")
        await self._tap(button, reason="Stop climate button")
        await self.ensure_overview()

    async def _charging_action(self, label: str) -> None:
        nodes = await self.ensure_overview()
        await self._tap_rid(nodes, "rangeTile")
        try:
            await self._charging_action_on_sheet(label)
        except CompanionAutomationPaused:
            raise
        except CompanionTransportError:
            # Never leave the range sheet open after a failure: ensure_overview
            # of every later command would otherwise start from it.
            try:
                await self.ensure_overview()
            except CompanionTransportError:
                pass
            raise
        await self.ensure_overview()

    async def _charging_action_on_sheet(self, label: str) -> None:
        # The sheet slides in; reading it immediately missed the button.
        detail = await self._wait_for_nodes(
            lambda current: find_by_desc(current, r"^(?:Start|Stop) charging\b") is not None,
            reason="charging button on the range sheet",
        )
        button = find_by_desc(detail, rf"^{re.escape(label)}")
        if button is None and label == "Start charging":
            # The app keeps the charging request enabled after the target is
            # reached and therefore only offers Stop. Turning the HA switch on
            # again is already satisfied and must be a no-op, not an error.
            already_enabled = find_by_desc(
                detail,
                r"^Stop charging\..*Target charge level reached",
            )
            if already_enabled is not None:
                return
        if button is None and label == "Stop charging":
            already_stopped = find_by_desc(
                detail,
                r"^Start charging\..*(?:not charging|not connected)",
            )
            if already_stopped is not None:
                return
        await self._tap(button, reason=f"{label} button")

    async def start_charging(self) -> None:
        await self._charging_action("Start charging")

    async def stop_charging(self) -> None:
        await self._charging_action("Stop charging")

    @staticmethod
    def _temperature_nodes(nodes: list[UiNode]) -> tuple[float, list[tuple[float, UiNode]]]:
        container = find_by_rid(nodes, "clima_compose_view")
        if container is None or container.bounds is None:
            raise CompanionTransportError("Volkswagen app: temperature picker missing")
        left, top, right, bottom = container.bounds
        centre_x = (left + right) / 2
        values: list[tuple[float, UiNode]] = []
        for node in nodes:
            if not node.text or node.bounds is None:
                continue
            match = re.fullmatch(r"\d{1,2}(?:[.,]\d)?", node.text.strip())
            nleft, ntop, nright, nbottom = node.bounds
            if (
                match
                and left <= nleft <= nright <= right
                and top <= ntop <= nbottom <= bottom
            ):
                values.append((float(match.group().replace(",", ".")), node))
        if not values:
            raise CompanionTransportError("Volkswagen app: temperature values missing")
        current, _ = min(
            values,
            key=lambda pair: abs((pair[1].bounds[0] + pair[1].bounds[2]) / 2 - centre_x),  # type: ignore[index]
        )
        return current, values

    async def _set_temperature_on_open_climate(
        self, nodes: list[UiNode], target: float
    ) -> list[UiNode]:
        """Adjust the already-open climate wheel and keep the detail open."""
        target = round(float(target) * 2) / 2
        if not 16 <= target <= 30:
            raise CompanionTransportError("Volkswagen app: temperature must be 16-30 °C")
        for _ in range(30):
            current, _ = self._temperature_nodes(nodes)
            if current == target:
                return nodes
            container = find_by_rid(nodes, "clima_compose_view")
            if container is None or container.bounds is None:
                raise CompanionTransportError(
                    "Volkswagen app: temperature picker missing"
                )
            if container.visible_bounds != container.bounds:
                raise CompanionTransportError("Volkswagen app: temperature picker is clipped; no swipe sent")
            left, top, right, bottom = container.bounds
            y = (top + bottom) // 2
            width = right - left
            if target > current:
                x1, x2 = round(left + width * 0.72), round(left + width * 0.28)
            else:
                x1, x2 = round(left + width * 0.28), round(left + width * 0.72)
            latest = await self._nodes()
            latest_container = find_by_rid(latest, "clima_compose_view")
            latest_temperature, _ = self._temperature_nodes(latest)
            if (latest_container is None or latest_container.visible_bounds != container.bounds
                    or latest_temperature != current):
                raise CompanionTransportError("Volkswagen app: temperature layout changed; no swipe sent")
            await self._t.swipe(x1, y, x2, y, 350)
            await self._settle()
            nodes = await self._nodes()
            updated, _ = self._temperature_nodes(nodes)
            moved_correctly = updated > current if target > current else updated < current
            if not moved_correctly:
                raise CompanionTransportError(
                    f"Volkswagen app: temperature swipe moved {current:g} → "
                    f"{updated:g} °C in the wrong direction"
                )
        raise CompanionTransportError(
            f"Volkswagen app: temperature did not reach {target:g} °C"
        )

    async def set_temperature(self, target: float) -> None:
        nodes = await self._open_climate()
        await self._set_temperature_on_open_climate(nodes, target)
        await self.ensure_overview()

    async def apply_climate(self, target: float | None, enabled: bool) -> None:
        """Apply a staged target and HVAC mode in one climate-detail visit."""
        nodes = await self._open_climate()
        if target is not None:
            nodes = await self._set_temperature_on_open_climate(nodes, target)
        start = find_by_rid(nodes, "cta_start") or find_by_text(nodes, r"^Start$")
        stop = find_by_rid(nodes, "cta_stop") or find_by_text(nodes, r"^Stop$")
        if enabled:
            # Moving the wheel may itself start climate. If Stop is now shown,
            # the requested final state is already satisfied.
            if stop is None:
                await self._tap(start, reason="Start climate button")
        elif start is None:
            await self._tap(stop, reason="Stop climate button")
        await self.ensure_overview()

    async def _open_climate_settings(self) -> list[UiNode]:
        detail = await self._open_climate()
        await self._tap_rid(detail, "clima_settings_compose_view")
        return await self._wait_for_nodes(
            lambda current: (
                find_by_rid(current, "climatisationSettingsLeading") is not None
                or find_by_rid(current, "ClimatisationAtUnlockEnabled") is not None
            ),
            reason="climate settings",
        )

    async def _set_rid_toggle(self, rid: str, desired: bool) -> None:
        nodes = await self._open_climate_settings()
        nodes = await self._scroll_to(
            nodes, lambda current: find_by_rid(current, rid), reason=rid,
        )
        toggle = find_by_rid(nodes, rid)
        if toggle is None or not toggle.checkable:
            raise CompanionTransportError(f"Volkswagen app: toggle {rid} missing")
        if toggle.checked != desired:
            await self._tap(toggle, reason=f"toggle {rid}")
            updated = find_by_rid(await self._nodes(), rid)
            if updated is None or updated.checked != desired:
                raise CompanionTransportError(
                    f"Volkswagen app: toggle {rid} did not reach {desired}"
                )
        await self.ensure_overview()

    async def set_auxiliary_at_unlock(self, enabled: bool) -> None:
        await self._set_rid_toggle("ClimatisationAtUnlockEnabled", enabled)

    async def set_automatic_window_heating(self, enabled: bool) -> None:
        await self._set_rid_toggle("WindowHeatingEnabled", enabled)

    async def set_zone(self, label: str, enabled: bool) -> None:
        settings = await self._open_climate_settings()
        settings = await self._scroll_to(
            settings, lambda current: find_by_text(current, r"^Zones$"), reason="Zones",
        )
        await self._tap_text(settings, r"^Zones$")
        nodes = await self._wait_for_nodes(
            lambda current: find_by_desc(current, r"^Zones$") is not None,
            reason="Zones screen",
        )
        nodes = await self._scroll_to(
            nodes, lambda current: row_toggle(current, rf"^{re.escape(label)}$"), reason=label,
        )
        toggle = row_toggle(nodes, rf"^{re.escape(label)}$")
        if toggle is None:
            raise CompanionTransportError(f"Volkswagen app: zone {label} missing")
        if toggle.checked != enabled:
            await self._tap(toggle, reason=f"zone {label}")
            updated = row_toggle(await self._nodes(), rf"^{re.escape(label)}$")
            if updated is None or updated.checked != enabled:
                raise CompanionTransportError(
                    f"Volkswagen app: zone {label} did not reach {enabled}"
                )
        await self.ensure_overview()

    async def _open_vehicle_settings(self) -> list[UiNode]:
        overview = await self._overview_scrolled()
        await self._tap_desc(overview, r"^Settings\. Open details$")
        return await self._wait_for_nodes(
            lambda current: find_by_rid(current, "subtitle") is not None,
            reason="vehicle settings",
        )

    async def _set_vehicle_toggle(self, label: str, enabled: bool) -> None:
        nodes = await self._open_vehicle_settings()
        nodes = await self._scroll_to(
            nodes, lambda current: row_toggle(current, rf"^{re.escape(label)}$"), reason=label,
        )
        toggle = row_toggle(nodes, rf"^{re.escape(label)}$")
        if toggle is None:
            raise CompanionTransportError(f"Volkswagen app: setting {label} missing")
        if toggle.checked != enabled:
            await self._tap(toggle, reason=label)
            updated = row_toggle(await self._nodes(), rf"^{re.escape(label)}$")
            if updated is None or updated.checked != enabled:
                raise CompanionTransportError(
                    f"Volkswagen app: setting {label} did not reach {enabled}"
                )
        await self.ensure_overview()

    async def set_battery_care(self, enabled: bool) -> None:
        await self._set_vehicle_toggle("Battery Care Mode", enabled)

    async def set_reduced_ac_current(self, enabled: bool) -> None:
        await self._set_vehicle_toggle("Reduced AC charging current", enabled)

    async def set_auto_release_connector(self, enabled: bool) -> None:
        await self._set_vehicle_toggle("Automatically release AC connector", enabled)

    async def set_target_soc(self, target: int) -> None:
        if not 50 <= target <= 100 or target % 10:
            raise CompanionTransportError(
                "Volkswagen app: charging limit must be 50-100% in 10% steps"
            )
        nodes = await self._open_vehicle_settings()
        current = parse_vehicle_settings(nodes).get("target_soc")
        if current == target and find_by_rid(nodes, "vwd_save_button") is None:
            await self.ensure_overview()
            return
        if current != target:
            gesture = charge_limit_gesture(nodes, target)
            if gesture is None:
                raise CompanionTransportError("Volkswagen app: charge-limit slider geometry unavailable")
            if charge_limit_gesture(await self._nodes(), target) != gesture:
                raise CompanionTransportError("Volkswagen app: charge-limit layout changed; no swipe sent")
            await self._t.swipe(*gesture, 350)
            nodes = await self._wait_for_nodes(
                lambda current_nodes: self._has_charge_limit_notice(current_nodes)
                or (parse_vehicle_settings(current_nodes).get("target_soc") is not None
                    and find_by_rid(current_nodes, "vwd_save_button") is not None),
                reason="charge-limit draft or Battery Care notice",
            )
        nodes = await self._dismiss_charge_limit_notice(nodes)
        actual = parse_vehicle_settings(nodes).get("target_soc")
        if actual != target:
            raise CompanionTransportError(
                f"Volkswagen app: charge-limit draft is {actual!r}, expected {target}; not saved"
            )
        await self._tap_rid(nodes, "vwd_save_button")
        # Save navigates away. Wait for that transition before reopening: a
        # draft value alone is not proof the setting persisted.
        await self._wait_for_nodes(
            lambda current_nodes: find_by_rid(current_nodes, "rangeTile") is not None
            and find_by_rid(current_nodes, "climateTile") is not None,
            reason="overview after saving charge limit",
            # The overview's charging status is a marquee whose bounds change
            # on every frame, so it never looks "stable". Reopening the
            # settings below verifies the saved value anyway.
            require_stable=False,
            timeout_s=15.0,
        )
        # Saving starts a vehicle sync (spinner next to the vehicle name).
        # Settings reopened before it finishes still show the old limit.
        await self._wait_for_nodes(
            lambda current_nodes: find_by_rid(current_nodes, "rangeTile") is not None
            and not self._is_synchronising(current_nodes),
            reason="vehicle sync after saving charge limit",
            require_stable=False,
            timeout_s=90.0,
        )
        saved = await self._open_vehicle_settings()
        actual = parse_vehicle_settings(saved).get("target_soc")
        if actual != target:
            raise CompanionTransportError(
                f"Volkswagen app: saved charge limit is {actual!r}, expected {target}"
            )
        await self.ensure_overview()

    async def start_climate_control(self, **kwargs: Any) -> None:
        """Apply the optional temperature and start in one detail visit."""
        requested = {
            key: value
            for key, value in kwargs.items()
            if value is not None and key not in {"climatisation_mode", "temp_c"}
        }
        if requested:
            raise CompanionTransportError(
                "Volkswagen companion: set temperature, automatic window "
                "heating, auxiliary conditioning and zones with their own HA "
                "entities first; one rich command may not send several app "
                "requests inside the 60-second safety interval"
            )
        temp = kwargs.get("temp_c")
        await self.apply_climate(float(temp) if temp is not None else None, True)

    async def execute(self, action: str, **kwargs: Any) -> None:
        """Dispatch a version-gated companion action onto the grounded flow."""
        if action == "start_climate":
            await self.start_climate()
        elif action == "stop_climate":
            await self.stop_climate()
        elif action == "start_charging":
            await self.start_charging()
        elif action == "stop_charging":
            await self.stop_charging()
        elif action == "start_climate_control":
            await self.start_climate_control(**kwargs)
        elif action == "apply_climate":
            temp = kwargs.get("temp_c")
            await self.apply_climate(
                float(temp) if temp is not None else None,
                bool(kwargs["enabled"]),
            )
        elif action == "set_climate_temperature":
            await self.set_temperature(float(kwargs["temp_c"]))
        elif action == "set_target_soc":
            await self.set_target_soc(int(kwargs["target"]))
        elif action == "set_battery_care":
            await self.set_battery_care(bool(kwargs["enabled"]))
        elif action == "set_auxiliary_at_unlock":
            await self.set_auxiliary_at_unlock(bool(kwargs["enabled"]))
        elif action == "set_automatic_window_heating":
            await self.set_automatic_window_heating(bool(kwargs["enabled"]))
        elif action == "set_zone_front_left":
            await self.set_zone("Front left", bool(kwargs["enabled"]))
        elif action == "set_zone_front_right":
            await self.set_zone("Front right", bool(kwargs["enabled"]))
        elif action == "set_auto_unlock_plug":
            mode = str(kwargs.get("mode", "OFF")).upper()
            await self.set_auto_release_connector(mode not in {"OFF", "FALSE", "0"})
        elif action == "update_charging_settings":
            requested = [
                key
                for key in ("target_soc", "max_charge_current", "auto_unlock_charge")
                if kwargs.get(key) is not None
            ]
            if len(requested) > 1:
                raise CompanionTransportError(
                    "Volkswagen app: change one charging setting per command"
                )
            if kwargs.get("target_soc") is not None:
                await self.set_target_soc(int(kwargs["target_soc"]))
            if kwargs.get("max_charge_current") is not None:
                reduced = str(kwargs["max_charge_current"]).upper() == "REDUCED"
                await self.set_reduced_ac_current(reduced)
            if kwargs.get("auto_unlock_charge") is not None:
                await self.set_auto_release_connector(bool(kwargs["auto_unlock_charge"]))
        else:
            raise CompanionTransportError(f"Volkswagen app: unsupported action {action}")


VW_DRIVER_ACTIONS = frozenset(
    {
        "start_climate",
        "stop_climate",
        "start_climate_control",
        "apply_climate",
        "start_charging",
        "stop_charging",
        "set_climate_temperature",
        "set_target_soc",
        "set_battery_care",
        "set_auxiliary_at_unlock",
        "set_automatic_window_heating",
        "set_zone_front_left",
        "set_zone_front_right",
        "set_auto_unlock_plug",
        "update_charging_settings",
    }
)
