"""Tests for optional-dependency helpers in easycat._internal.extras."""

from __future__ import annotations

import sys
import types

import pytest

from easycat._internal.extras import require_module


def _assert_extra_hint(message: str, extra: str) -> None:
    assert f"uv add 'easycat[{extra}]'" in message
    assert f"From the EasyCat repo, use: uv sync --extra {extra} --group dev" in message


def test_require_module_returns_installed_module() -> None:
    assert require_module("json").__name__ == "json"


def test_require_module_missing_top_level_raises_with_hint() -> None:
    with pytest.raises(ImportError) as exc_info:
        require_module(
            "easycat_definitely_missing_pkg",
            extra="browser",
            purpose="WebRTC transport",
        )
    msg = str(exc_info.value)
    assert "WebRTC transport requires" in msg
    _assert_extra_hint(msg, "browser")


def test_require_module_missing_dotted_parent_raises_with_hint() -> None:
    with pytest.raises(ImportError) as exc_info:
        require_module(
            "easycat_definitely_missing_pkg.web",
            extra="browser",
            purpose="WebRTC signaling",
        )
    msg = str(exc_info.value)
    assert "WebRTC signaling requires" in msg
    _assert_extra_hint(msg, "browser")
    assert exc_info.value.code == "EASYCAT_E202"  # type: ignore[attr-defined]


def test_require_module_dotted_name_with_broken_parent_dependency(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An installed parent whose own import fails is not reported as missing."""
    pkg = tmp_path / "easycat_fake_parent_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("import easycat_fake_native_dep\n", encoding="utf-8")
    (pkg / "web.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    with pytest.raises(ImportError) as exc_info:
        require_module("easycat_fake_parent_pkg.web", extra="browser", purpose="WebRTC")
    msg = str(exc_info.value)
    assert "could not import easycat_fake_parent_pkg.web" in msg
    assert "easycat_fake_native_dep" in msg
    _assert_extra_hint(msg, "browser")
    assert exc_info.value.code == "EASYCAT_E202"  # type: ignore[attr-defined]


def test_require_module_transitive_import_error_wrapped_with_hint(monkeypatch) -> None:
    """A present module whose own import raises ModuleNotFoundError must still
    surface the helpful extra hint rather than propagating the raw error."""
    mod_name = "easycat_fake_extra_module"

    # Make find_spec see the module as present.
    spec = types.SimpleNamespace(name=mod_name)
    monkeypatch.setattr(
        "easycat._internal.extras.importlib.util.find_spec",
        lambda name: spec if name == mod_name else None,
    )

    def fake_import_module(name: str):
        if name == mod_name:
            raise ModuleNotFoundError("No module named 'native_dep'")
        raise AssertionError(name)

    monkeypatch.setattr(
        "easycat._internal.extras.importlib.import_module",
        fake_import_module,
    )

    with pytest.raises(ImportError) as exc_info:
        require_module(mod_name, extra="browser", purpose="WebRTC transport")

    msg = str(exc_info.value)
    assert "WebRTC transport could not import" in msg
    assert "dependency failed to load" in msg
    _assert_extra_hint(msg, "browser")
    assert isinstance(exc_info.value.__cause__, ModuleNotFoundError)


def test_require_module_os_error_wrapped(monkeypatch) -> None:
    mod_name = "easycat_fake_oserror_module"
    spec = types.SimpleNamespace(name=mod_name)
    monkeypatch.setattr(
        "easycat._internal.extras.importlib.util.find_spec",
        lambda name: spec if name == mod_name else None,
    )

    def fake_import_module(name: str):
        raise OSError("cannot load shared object")

    monkeypatch.setattr(
        "easycat._internal.extras.importlib.import_module",
        fake_import_module,
    )

    with pytest.raises(ImportError) as exc_info:
        require_module(mod_name, extra="browser")
    msg = str(exc_info.value)
    assert "could not load" in msg
    _assert_extra_hint(msg, "browser")

    # Avoid leaking the fake module into sys.modules for other tests.
    sys.modules.pop(mod_name, None)


def test_sounddevice_load_error_names_portaudio_system_package(monkeypatch) -> None:
    def raise_portaudio_error(_name: str) -> None:
        raise OSError("PortAudio library not found")

    monkeypatch.setattr(
        "easycat._internal.extras.importlib.util.find_spec",
        lambda name: types.SimpleNamespace(name=name),
    )
    monkeypatch.setattr(
        "easycat._internal.extras.importlib.import_module",
        raise_portaudio_error,
    )

    with pytest.raises(ImportError) as exc_info:
        require_module("sounddevice", extra="local", purpose="LocalTransport audio I/O")

    message = str(exc_info.value)
    assert "PortAudio library not found" in message
    assert "sudo apt-get install libportaudio2" in message
    assert "brew install portaudio" in message
    assert "uv add 'easycat[local]'" not in message


# ── a missing extra raises a coded error ──────────────────────────────


def test_require_module_missing_extra_carries_e202(monkeypatch) -> None:
    """The error is a plain ``ImportError`` that also carries ``EASYCAT_E202``.

    Every ``except ImportError`` keeps working; ``code``, ``context`` and a note
    lead the reader to ``easycat explain E202``.
    """
    monkeypatch.setattr("easycat._internal.extras.importlib.util.find_spec", lambda _name: None)

    with pytest.raises(ImportError) as exc_info:
        require_module("easycat_missing_aiortc_probe", extra="browser", purpose="WebRTC transport")

    assert type(exc_info.value) is ImportError
    assert exc_info.value.code == "EASYCAT_E202"
    assert exc_info.value.context["extra"] == "browser"
    assert "EASYCAT_E202" in " ".join(getattr(exc_info.value, "__notes__", ()))
    _assert_extra_hint(str(exc_info.value), "browser")


def test_require_module_without_an_extra_is_not_coded(monkeypatch) -> None:
    """No extra is named, so there is nothing to install and nothing to code."""
    monkeypatch.setattr("easycat._internal.extras.importlib.util.find_spec", lambda _name: None)

    with pytest.raises(ImportError) as exc_info:
        require_module("easycat_missing_uncoded_probe")

    assert not hasattr(exc_info.value, "code")


def test_sounddevice_load_error_is_not_tagged_as_a_missing_extra(monkeypatch) -> None:
    """The ``local`` extra IS installed; doctor reports this as EASYCAT_E209."""
    monkeypatch.setattr(
        "easycat._internal.extras.importlib.util.find_spec",
        lambda name: types.SimpleNamespace(name=name),
    )

    def raise_portaudio_error(_name: str) -> None:
        raise OSError("PortAudio library not found")

    monkeypatch.setattr("easycat._internal.extras.importlib.import_module", raise_portaudio_error)

    with pytest.raises(ImportError) as exc_info:
        require_module("sounddevice", extra="local", purpose="LocalTransport audio I/O")

    assert not hasattr(exc_info.value, "code")
    assert "sudo apt-get install libportaudio2" in str(exc_info.value)
