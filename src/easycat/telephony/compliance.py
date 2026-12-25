"""Whom a bot may call, and when: do-not-call lists and calling hours (TCPA, FCC).

Warning: the table of area codes covers only a few US codes, and a number that is not
clearly North American has no timezone, so :func:`check_calling_hours` blocks the call.
For production, use a complete database or a lookup service, or pass
``timezone_override`` or ``current_hour``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from easycat._internal.privacy import redacted_phone_number_label

try:  # Optional; provided by the ``twilio`` extra (phonenumberslite).
    import phonenumbers
except ModuleNotFoundError:  # pragma: no cover - exercised via the fallback path
    _phonenumbers: Any = None
else:
    _phonenumbers = phonenumbers

logger = logging.getLogger(__name__)

_AREA_CODE_TZ: dict[str, str] = {
    "201": "America/New_York",
    "212": "America/New_York",
    "213": "America/Los_Angeles",
    "214": "America/Chicago",
    "312": "America/Chicago",
    "415": "America/Los_Angeles",
    "503": "America/Los_Angeles",
    "602": "America/Phoenix",
    "617": "America/New_York",
    "713": "America/Chicago",
    "808": "Pacific/Honolulu",
    "907": "America/Anchorage",
}


def _strip_to_digits(phone: str) -> str:
    """Return only the digit characters from *phone*."""
    return "".join(c for c in phone if c.isdigit())


def _has_non_ascii_digit(phone: str) -> bool:
    """Whether *phone* holds a digit outside ``0-9``, such as ``²``, which ``isdigit`` accepts."""
    return any(c.isdigit() and not c.isascii() for c in phone)


def _extract_area_code(phone: str) -> str | None:
    """Return the area code of a number that is clearly North American, or ``None``.

    Accepted are 11 digits that start with ``1``, and 10 digits without a ``+``. After a
    ``+`` comes a country code: ``+20 15 178 128`` is in Egypt, not in area code 201.

    Never guess from the first three digits. A wrong timezone could allow a call at night;
    no timezone blocks it.
    """
    if _has_non_ascii_digit(phone):
        # Counted or dropped, such a character could make a malformed number look
        # North American.
        return None
    digits = _strip_to_digits(phone)
    if len(digits) == 11 and digits.startswith("1"):
        return digits[1:4]
    if len(digits) == 10 and not phone.lstrip().startswith("+"):
        return digits[:3]
    return None


def _normalize_dnc_number(phone: str, *, region: str | None = None) -> str:
    """Return the key that a do-not-call list stores a phone number under.

    With the ``phonenumbers`` package (in the ``twilio`` extra) the key is E.164, and
    *region* (``"US"``) says how to read a number without a ``+``. Without a region, a
    number that looks North American counts as ``+1``. Without the package, the key is the
    digits, so a list on disk with numbers of other countries needs the same installation
    each time.

    Raises :class:`ValueError` without a digit, because all such inputs would share one key.
    """
    if _phonenumbers is None:
        normalized = _normalize_digits_fallback(phone)
    else:
        try:
            parsed = _phonenumbers.parse(phone, region)
        except _phonenumbers.NumberParseException:
            national = _bare_nanp_national_digits(phone) if region is None else None
            normalized = (
                f"+1{national}" if national is not None else _normalize_digits_fallback(phone)
            )
        else:
            normalized = _phonenumbers.format_number(parsed, _phonenumbers.PhoneNumberFormat.E164)
    if not _strip_to_digits(normalized):
        raise ValueError("DNC phone number must contain at least one digit")
    return normalized


def _normalize_dnc_lookup_number(phone: str, *, region: str | None = None) -> str | None:
    """Normalize a DNC lookup/removal key, returning ``None`` for no-number values."""
    try:
        return _normalize_dnc_number(phone, region=region)
    except ValueError:
        return None


def _normalize_digits_fallback(phone: str) -> str:
    """Return the digits, without the leading ``1`` of a North American number.

    ``+15551234567`` and ``5551234567`` are one line. As two keys, a call to the second
    form would get past a list that holds the first.
    """
    digits = _strip_to_digits(phone)
    if len(digits) == 11 and digits.startswith("1"):
        return digits[1:]
    return digits


def _bare_nanp_national_digits(phone: str) -> str | None:
    """Return the 10 digits of a number that looks North American and has no ``+``."""
    if phone.lstrip().startswith("+") or _has_non_ascii_digit(phone):
        return None
    digits = _normalize_digits_fallback(phone)
    return digits if len(digits) == 10 else None


def _digit_only_nanp_key(key: str) -> str | None:
    """Return the 10-digit key that a ``+1`` number may be stored under.

    Without the ``phonenumbers`` package, North American numbers are stored as 10
    digits. A store on disk also matches that form, so that installing the
    ``twilio`` extra later does not lose do-not-call entries.
    """
    if len(key) == 12 and key.startswith("+1") and key[2:].isdigit():
        return key[2:]
    return None


def lookup_timezone(phone: str) -> str | None:
    """Return the timezone of a US number by its area code, or ``None`` when it is unknown."""
    area_code = _extract_area_code(phone)
    if area_code:
        tz = _AREA_CODE_TZ.get(area_code)
        if tz is None:
            logger.warning(
                "Area code %s not in timezone mapping — consider using a complete database",
                area_code,
            )
        return tz
    return None


def check_calling_hours(
    phone: str,
    *,
    current_hour: int | None = None,
    timezone_override: str | None = None,
    start_hour: int = 8,
    end_hour: int = 21,
) -> bool:
    """Check if it's within allowed calling hours for the recipient.

    Args:
        phone: Recipient phone number (E.164 format).
        current_hour: Current hour in recipient's timezone (0-23). If None,
            derived from timezone lookup.
        timezone_override: Explicit timezone for the recipient.
        start_hour: Earliest allowed calling hour (default 8 = 8 AM).
        end_hour: Latest allowed calling hour (default 21 = 9 PM).

    Returns:
        True if calling is allowed, False otherwise.
    """
    if current_hour is not None:
        return start_hour <= current_hour < end_hour

    tz_name = timezone_override or lookup_timezone(phone)
    if tz_name is None:
        # The TCPA allows a call only at a decent hour where the phone is.
        logger.warning(
            "Cannot determine timezone for %s, blocking call",
            redacted_phone_number_label(),
        )
        return False

    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(tz_name)
        now = datetime.now(tz)
        return start_hour <= now.hour < end_hour
    except (KeyError, ValueError):
        logger.warning(
            "Invalid or unknown timezone %r for %s, blocking call",
            tz_name,
            redacted_phone_number_label(),
        )
        return False


@runtime_checkable
class DNCStore(Protocol):
    """A do-not-call list, for ``TelephonyConfig(dnc_list=...)``.

    :class:`DNCList` keeps it in memory and :class:`SQLiteDNCList` in a file. Write your own
    to ask a shared database or a vendor.

    EasyCat calls these methods in a worker thread, so they may block. A store with an
    asynchronous client can implement :class:`AsyncDNCStore` as well, and is then called on
    the event loop.
    """

    def add(self, phone: str) -> None: ...

    def remove(self, phone: str) -> None: ...

    def is_on_dnc(self, phone: str) -> bool: ...


@runtime_checkable
class AsyncDNCStore(DNCStore, Protocol):
    """A :class:`DNCStore` that can also be called on the event loop."""

    async def aadd(self, phone: str) -> None: ...

    async def aremove(self, phone: str) -> None: ...

    async def ais_on_dnc(self, phone: str) -> bool: ...


async def _dispatch_dnc_call(store: DNCStore, async_name: str, sync_fn: Any, phone: str) -> Any:
    """Await the asynchronous method of *store*, or run *sync_fn* in a thread.

    ``isinstance(store, AsyncDNCStore)`` would not do: it only asks whether the attributes
    exist, and a proxy or a mock has every attribute.
    """
    method = getattr(store, async_name, None)
    if inspect.iscoroutinefunction(method):
        return await method(phone)
    return await asyncio.to_thread(sync_fn, phone)


async def dnc_add(store: DNCStore, phone: str) -> None:
    """Add *phone* to *store*, natively async when the store supports it."""
    await _dispatch_dnc_call(store, "aadd", store.add, phone)


async def dnc_remove(store: DNCStore, phone: str) -> None:
    """Remove *phone* from *store*, natively async when the store supports it."""
    await _dispatch_dnc_call(store, "aremove", store.remove, phone)


async def dnc_is_on_dnc(store: DNCStore, phone: str) -> bool:
    """Check *phone* against *store*, natively async when the store supports it."""
    return bool(await _dispatch_dnc_call(store, "ais_on_dnc", store.is_on_dnc, phone))


class DNCList:
    """A do-not-call list in memory. A restart empties it.

    *default_region* (``"US"``) says how to read numbers without a ``+``.
    """

    def __init__(self, *, default_region: str | None = None) -> None:
        self._numbers: set[str] = set()
        self._default_region = default_region

    def _normalize(self, phone: str) -> str:
        return _normalize_dnc_number(phone, region=self._default_region)

    def _normalize_lookup(self, phone: str) -> str | None:
        return _normalize_dnc_lookup_number(phone, region=self._default_region)

    def add(self, phone: str) -> None:
        """Add a number to the DNC list."""
        self._numbers.add(self._normalize(phone))

    def remove(self, phone: str) -> None:
        """Remove a number from the DNC list."""
        number = self._normalize_lookup(phone)
        if number is not None:
            self._numbers.discard(number)

    def is_on_dnc(self, phone: str) -> bool:
        """Check if a number is on the DNC list."""
        number = self._normalize_lookup(phone)
        return number is not None and number in self._numbers

    def __len__(self) -> int:
        return len(self._numbers)


class SQLiteDNCList:
    """A do-not-call list in a SQLite file, for every session and process that opens it.

    The file holds personal data, so only its owner may read it (``0o600``). A missing
    parent directory is created. *default_region* (``"US"``) says how to read numbers
    without a ``+``.

    Every method waits for the disk. Call them through :func:`asyncio.to_thread` in
    asynchronous code, as EasyCat does.
    """

    def __init__(self, path: str | Path, *, default_region: str | None = None) -> None:
        self._path = str(path)
        self._default_region = default_region
        self._lock = threading.Lock()
        self._persistent = self._path not in (":memory:", "")
        db_path = Path(self._path)
        if self._persistent:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            from easycat._internal.private_files import touch_private_file

            touch_private_file(db_path)
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("CREATE TABLE IF NOT EXISTS dnc_numbers (number TEXT PRIMARY KEY)")
            self._conn.commit()
            self._harden()
        except Exception:
            self._conn.close()
            raise

    def _normalize(self, phone: str) -> str:
        return _normalize_dnc_number(phone, region=self._default_region)

    def _normalize_lookup(self, phone: str) -> str | None:
        return _normalize_dnc_lookup_number(phone, region=self._default_region)

    def _harden(self) -> None:
        """Force owner-only perms on the DB and any WAL/SHM sidecars."""
        if not self._persistent:
            return
        from easycat._internal.private_files import harden_sqlite_files

        harden_sqlite_files(Path(self._path))

    def add(self, phone: str) -> None:
        """Add a number to the DNC list (idempotent)."""
        number = self._normalize(phone)
        with self._lock:
            self._conn.execute("INSERT OR IGNORE INTO dnc_numbers (number) VALUES (?)", (number,))
            self._conn.commit()
            self._harden()

    def _lookup_keys(self, phone: str) -> tuple[str, str] | None:
        """Return the keys that the number can be stored under."""
        number = self._normalize_lookup(phone)
        if number is None:
            return None
        return number, _digit_only_nanp_key(number) or number

    def remove(self, phone: str) -> None:
        """Remove a number from the DNC list (no-op if absent).

        A row of 10 digits stays, and keeps blocking: without ``phonenumbers`` it can stand for
        ``+1 201 517 8128`` or for ``+20 15 178 128``.
        """
        number = self._normalize_lookup(phone)
        if number is None:
            return
        with self._lock:
            self._conn.execute("DELETE FROM dnc_numbers WHERE number = ?", (number,))
            self._conn.commit()
            self._harden()

    def is_on_dnc(self, phone: str) -> bool:
        """Check if a number is on the DNC list."""
        keys = self._lookup_keys(phone)
        if keys is None:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM dnc_numbers WHERE number IN (?, ?) LIMIT 1", keys
            ).fetchone()
        return row is not None

    def __len__(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM dnc_numbers").fetchone()
        return int(row[0]) if row else 0

    def close(self) -> None:
        """Checkpoint the WAL into the main DB and close the connection."""
        with self._lock:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                logger.debug("DNC store WAL checkpoint on close failed", exc_info=True)
            self._conn.close()
