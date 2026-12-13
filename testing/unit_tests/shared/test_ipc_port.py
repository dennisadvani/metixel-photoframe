# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""``IPCSender`` port — the interface the input handlers/MQTT client depend on.

This port exists so those components accept a *capability* (something that can
send control messages) rather than the concrete AF_UNIX :class:`IPCClient`,
which cannot even be constructed on Windows.  That lets every handler test
inject a small recording fake.

These tests pin the two things that make the port worth having: the real client
actually satisfies it, and duck-typed fakes are genuinely DRIVEN by the
handlers (messages routed through them reach the fake's ``send``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from metixel.shared.ipc import IPCClient, IPCSender


class _RecordingFake:
    """A fake with no shared base class — the duck-typing case."""

    def __init__(self) -> None:
        self.sent: list[Any] = []

    def send(self, message: Any) -> bool:
        self.sent.append(message)
        return True

    def close(self) -> None:
        pass


class TestPortShape:
    def test_real_client_satisfies_the_port(self) -> None:
        """The concrete client must remain a valid IPCSender."""
        # Constructing is safe off-Pi: AF_UNIX is absent on Windows, and the
        # client degrades to "IPC disabled" rather than raising.
        assert isinstance(IPCClient(), IPCSender)

    def test_recording_fake_satisfies_the_port(self) -> None:
        assert isinstance(_RecordingFake(), IPCSender)

    def test_object_without_send_does_not_satisfy_the_port(self) -> None:
        """The port must be a real constraint, not vacuously true."""
        assert not isinstance(object(), IPCSender)

    def test_object_missing_close_does_not_satisfy_the_port(self) -> None:
        """``send`` AND ``close`` are both required members of the port.

        This is the strongest claim ``@runtime_checkable`` can make: it
        checks attribute PRESENCE only — never signatures or return types.
        A ``send`` with the wrong parameter list or return type still
        passes ``isinstance``; catching those is mypy's job (see
        CONTRIBUTING.md), which is why the fakes here annotate their
        signatures.
        """

        class NoClose:
            def send(self, message: Any) -> bool:
                return True

        assert not isinstance(NoClose(), IPCSender)


class TestHandlersAcceptFakes:
    """Handlers must genuinely RUN with a duck-typed fake, not just accept one.

    Constructing a handler with a fake and asserting it is "not None" proves
    nothing (a constructor either raises or returns an object).  These tests
    drive a control message THROUGH the handler and assert the fake recorded
    it, so the ``IPCSender`` contract is actually exercised.
    """

    def test_keyboard_handler_routes_commands_through_the_fake(self) -> None:
        from metixel.backend.input_handlers.keyboard import KeyboardHandler
        from metixel.shared.ipc import ControlMessage

        fake = _RecordingFake()
        # KeyboardHandler takes a plain config dict, not a StateManager.
        handler = KeyboardHandler({}, fake)

        # _dispatch() is the entry point the evdev key loop calls for every
        # mapped keypress — driving it proves the fake is really used.
        handler._dispatch("next")  # noqa: SLF001

        assert fake.sent == [ControlMessage(cmd="next")]

    def test_mqtt_client_routes_control_messages_through_the_fake(self, tmp_path: Path) -> None:
        from types import SimpleNamespace

        from metixel.backend.mqtt_client import MQTTClient
        from metixel.backend.state import StateManager
        from metixel.shared.config import Config
        from metixel.shared.ipc import ControlMessage

        config_path = tmp_path / "config.json"
        Config().save(config_path)
        state = StateManager(config_path, tmp_path / "run")

        fake = _RecordingFake()
        client = MQTTClient(state, fake)

        # _on_message is the paho on-message callback — feed it a real
        # "/cmd" topic and assert the command reached the IPC port.
        msg = SimpleNamespace(topic="metixel/test-frame/cmd", payload=b"next")
        client._on_message(None, None, msg)  # noqa: SLF001

        assert fake.sent == [ControlMessage(cmd="next")]
