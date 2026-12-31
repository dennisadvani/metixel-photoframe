# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Clean Architecture *ports* — contracts for external dependencies.

This module defines the outbound interfaces (ports) that Metixel's core
business logic depends on.  Concrete *adapters* implementing these ports
live in :mod:`metixel.shared.adapters`; they are wired in at the
composition root via dependency injection.

Why :class:`typing.Protocol`?
    Structural (duck) typing — any object that implements the required
    members satisfies the port without inheriting from it.  The core never
    imports third-party libraries (``requests``, ``paho-mqtt``, ``libcec``,
    ...) directly; it only knows these interfaces, and tests can substitute
    lightweight fakes.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

__all__ = [
    "HttpResponse",
    "HttpGateway",
    "MqttGateway",
    "CecController",
    "IrSocket",
    "DisplayDriver",
    "DdcController",
    "MediaPipeline",
    "Ports",
]


# ── HTTP transport ──────────────────────────────────────────────────────────


@runtime_checkable
class HttpResponse(Protocol):
    """Minimal HTTP response contract (structurally satisfied by ``requests.Response``)."""

    @property
    def status_code(self) -> int: ...

    @property
    def ok(self) -> bool: ...

    @property
    def text(self) -> str: ...

    def raise_for_status(self) -> None: ...

    def json(self) -> Any: ...

    def iter_content(self, chunk_size: int = 1) -> Iterator[bytes]: ...

    def __enter__(self) -> HttpResponse: ...

    def __exit__(self, *args: Any) -> None: ...


@runtime_checkable
class HttpGateway(Protocol):
    """HTTP transport port — used by the Immich client and OTA updates."""

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        stream: bool = False,
        timeout: Any = None,
        verify: Any = None,
    ) -> HttpResponse: ...

    def post(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        timeout: Any = None,
        verify: Any = None,
    ) -> HttpResponse: ...


# ── MQTT broker ─────────────────────────────────────────────────────────────


@runtime_checkable
class MqttGateway(Protocol):
    """MQTT broker port — Home Assistant integration."""

    def connect(self, host: str, port: int, *, keepalive: int = 60) -> None: ...

    def disconnect(self) -> None: ...

    def loop_start(self) -> None: ...

    def loop_stop(self) -> None: ...

    def publish(self, topic: str, payload: str, *, retain: bool = False) -> None: ...

    def subscribe(self, topic: str) -> None: ...

    def set_credentials(self, username: str, password: str) -> None: ...

    def set_will(self, topic: str, payload: str, *, retain: bool = False) -> None: ...

    def set_handlers(self, on_connect: Any, on_message: Any) -> None: ...


# ── HDMI-CEC hardware ───────────────────────────────────────────────────────


@runtime_checkable
class CecController(Protocol):
    """HDMI-CEC adapter port — TV remote control via ``libcec``."""

    def set_log_callback(self, fn: Any) -> None: ...

    def set_keypress_callback(self, fn: Any) -> None: ...

    def initialize(self, device_name: str = "Metixel Frame") -> None: ...

    def detect_and_open(self) -> str | None: ...

    def close(self) -> None: ...


# ── IR hardware ─────────────────────────────────────────────────────────────


@runtime_checkable
class IrSocket(Protocol):
    """LIRC Unix-domain socket port — IR remote input."""

    def connect(self, path: str) -> None: ...

    def settimeout(self, timeout: float) -> None: ...

    def recv(self, bufsize: int) -> bytes: ...

    def close(self) -> None: ...


# ── Display hardware ────────────────────────────────────────────────────────


@runtime_checkable
class DisplayDriver(Protocol):
    """Rendering surface port — satisfied by :class:`metixel.display.backend.DisplayBackend`.

    This is the contract the presentation layer renders through; the concrete
    implementation (Qt Quick under cage on a Pi, PyOpenGL on Wayland, tkinter on a
    desktop) is selected by the display factory and injected at the composition
    root.

    Only the members the ABC *requires* are declared.  The optional capabilities
    (``present_overlay``, ``present_transition``, ``play_video``,
    ``warm_backdrop`` …) are deliberately absent: they carry defaults on the ABC,
    so a backend may legitimately omit them, and a port that demanded them would
    misdescribe the contract.  Signatures are deliberately loose — the ABC owns
    the exact types, and this port only needs to say *which* members exist.

    The retired per-primitive surface (``draw_rect`` / ``draw_image`` /
    ``draw_crossfade`` / ``load_texture`` / ``update_texture`` / ``draw_text``)
    was removed in 2.0.0 and is deliberately NOT declared here.  Everything now
    arrives through :meth:`present`.
    """

    width: int
    height: int
    is_running: bool

    def create(self, *args: Any, **kwargs: Any) -> Any: ...

    def destroy(self) -> None: ...

    def loop_running(self) -> bool: ...

    def swap_buffers(self) -> None: ...

    def schedule(self, tick: Any) -> None: ...

    def present(
        self,
        plan: Any,
        image: Any = None,
        alpha: float = 1.0,
        backdrop_source: Any = None,
    ) -> None: ...

    def load_image(self, path: Any) -> Any: ...

    def unload_image(self, handle: Any) -> None: ...

    def set_background(self, color: Any) -> None: ...

    def clear(self) -> None: ...

    def display_power(self, on: bool) -> None: ...


# ── DDC/CI monitor control ──────────────────────────────────────────────────


@runtime_checkable
class DdcController(Protocol):
    """DDC/CI monitor control port — typically backed by ``ddcutil``."""

    def available(self) -> bool:
        """Return True when the underlying tool / bus is usable."""
        ...

    def detect(self) -> list[Any]:
        """Return detected monitors (``DdcMonitor`` instances)."""
        ...

    def capabilities(self, display: int) -> Any:
        """Probe VCP features for *display* (``DdcCapabilities``)."""
        ...

    def get_vcp(self, display: int, code: int) -> Any:
        """Read one VCP feature (``DdcVcpValue``)."""
        ...

    def set_vcp(self, display: int, code: int, value: int) -> None:
        """Write one VCP feature."""
        ...

    def reset_factory(self, display: int) -> None:
        """Restore the monitor to factory defaults (VCP 0x04)."""
        ...


# ── Media pipeline (internal collaborator) ──────────────────────────────────


@runtime_checkable
class MediaPipeline(Protocol):
    """The optimisation pipeline, as the components that *remove* media see it.

    Satisfied by :class:`metixel.backend.processing.optimisation_queue.OptimisationQueue`.
    Not an external-system port — the queue is Metixel's own — but a syncer must not reach
    into queue internals to coordinate with it, and a two-method contract keeps that
    coordination testable.

    The coordination exists because deleting media is not a private act on this device:
    a strict album sync can unlink a photo the pipeline is reading at the same instant.
    """

    def active_paths(self) -> set[Path]:
        """Paths a worker is inside right now — an open file, a live ffmpeg run."""
        ...

    def forget_paths(self, paths: Iterable[Path]) -> int:
        """Drop queued-but-unstarted work for *paths*; returns how many were dropped."""
        ...


# ── Injected dependency bundle ──────────────────────────────────────────────


@dataclass(frozen=True)
class Ports:
    """Bundle of injectable external dependencies (dependency inversion).

    Each field may be left ``None``; the consuming component then resolves
    the real adapter at runtime (default behaviour).  Tests inject fakes.
    """

    http: HttpGateway | None = None
    mqtt: MqttGateway | None = None
    cec: CecController | None = None
    ir: IrSocket | None = None
    display: DisplayDriver | None = None
    ddc: DdcController | None = None
