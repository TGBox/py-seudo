"""Fallakte: Zuordnungen eines Falls verschluesselt aufbewahren.

Eine Fallakte enthaelt Klardaten und wird deshalb nur verschluesselt gespeichert,
und zwar mit der Windows-Datenschutz-API (DPAPI) an das angemeldete Benutzerkonto
gebunden: ohne Passwort, aber auch nur auf diesem PC und fuer dieses Konto lesbar.
Auf Systemen ohne DPAPI wird das Speichern verweigert, nicht unverschluesselt
nachgeholt.
"""
from __future__ import annotations

import base64
import json
import os
import re
from datetime import datetime
from pathlib import Path

from py_seudo.models import CaseState, MappingEntry
from py_seudo.translation import secret_store

SUFFIX = ".pseudofall"
FORMAT = "py-seudo-fallakte"
VERSION = 1
_ENTROPY = b"py-seudo case file"


class CaseFileError(RuntimeError):
    """Fallakte kann nicht gespeichert oder gelesen werden."""


def default_dir() -> Path:
    """Lokaler, nicht synchronisierter Ordner im Benutzerprofil."""
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / ".local" / "share"
    return root / "py-seudo" / "Faelle"


def is_available() -> bool:
    return secret_store.is_secure()


def _protect(data: bytes) -> bytes:
    return secret_store._dpapi(data, protect=True, entropy_bytes=_ENTROPY)


def _unprotect(data: bytes) -> bytes:
    return secret_store._dpapi(data, protect=False, entropy_bytes=_ENTROPY)


def save(state: CaseState, path: Path) -> Path:
    """Fallakte schreiben. Eine bestehende bleibt bei einem Fehler unversehrt."""
    if not is_available():
        raise CaseFileError(
            "Fallakten werden mit dem Windows-Konto verschlüsselt und lassen sich nur unter Windows speichern."
        )
    path = Path(path)
    if path.suffix.lower() != SUFFIX:
        path = path.with_name(path.name + SUFFIX)
    payload = {
        "mappings": [m.to_dict() for m in state.mappings],
        "practice_iks": state.practice_iks,
        "kassen_iks": state.kassen_iks,
        "counters": state.counters,
        "patient_ids": state.patient_ids,
    }
    try:
        encrypted = _protect(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    except OSError as exc:
        raise CaseFileError(f"Verschlüsselung mit dem Windows-Konto fehlgeschlagen: {exc}") from exc
    envelope = {
        "format": FORMAT,
        "version": VERSION,
        "protection": "dpapi",
        "saved": datetime.now().isoformat(timespec="seconds"),
        "data": base64.b64encode(encrypted).decode("ascii"),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    try:
        temp.write_text(json.dumps(envelope, indent=1), encoding="ascii")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return path


def load(path: Path) -> CaseState:
    path = Path(path)
    try:
        envelope = json.loads(path.read_text(encoding="ascii"))
        if envelope["format"] != FORMAT:
            raise ValueError
        version, blob = int(envelope["version"]), base64.b64decode(envelope["data"])
    except (ValueError, KeyError, TypeError) as exc:
        raise CaseFileError(f"„{path.name}“ ist keine Fallakte von py-seudo.") from exc
    if version > VERSION:
        raise CaseFileError("Die Fallakte stammt aus einer neueren Version von py-seudo.")
    if not is_available():
        raise CaseFileError("Fallakten sind mit einem Windows-Konto verschlüsselt und nur dort lesbar.")
    try:
        data = json.loads(_unprotect(blob).decode("utf-8"))
        return CaseState(
            mappings=[MappingEntry.from_dict(m) for m in data["mappings"]],
            practice_iks=[str(v) for v in data["practice_iks"]],
            kassen_iks=[str(v) for v in data["kassen_iks"]],
            counters={str(k): int(v) for k, v in data["counters"].items()},
            patient_ids={str(k): int(v) for k, v in data["patient_ids"].items()},
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise CaseFileError(
            f"„{path.name}“ lässt sich nicht entschlüsseln. Fallakten sind nur mit dem Windows-Konto "
            "und auf dem PC lesbar, mit dem sie gespeichert wurden."
        ) from exc


def free_name(folder: Path, stem: str) -> Path:
    """Noch nicht vergebener Dateiname fuer eine neue Fallakte."""
    stem = re.sub(r"[^\w-]+", "_", stem).strip("_") or "fall"
    path, n = folder / f"{stem}{SUFFIX}", 2
    while path.exists():
        path, n = folder / f"{stem}_{n}{SUFFIX}", n + 1
    return path
