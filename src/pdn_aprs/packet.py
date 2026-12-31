"""A decoded packet: its header, its raw information field, the data decoded from it, and the
diagnostics the decoder raised."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING

from . import _util
from .diagnostics import Diagnostic, DiagnosticCode, Severity
from .errors import EncodeError, RefusalCode

if TYPE_CHECKING:
    from .devices import Device
    from .model import AprsData

__all__ = ["Packet", "PathEntry", "QConstruct"]


def _is_q_construct(call: str) -> bool:
    """``qA`` and a letter: a q-construct, whether or not the APRS-IS algorithm defines it."""
    return len(call) == 3 and call.startswith("qA") and call[2].isascii() and call[2].isalpha()


def _mark_agreed(packet: Packet) -> Packet:
    """Remember that ``packet``'s data was decoded from its info under its destination.

    Writing it then need not decode it again to check the data still reads as given,
    unless its info, data or destination is replaced.
    """
    object.__setattr__(packet, "_agreed", (packet.info, packet.data, packet.destination))
    return packet


def _reads_as_given(packet: Packet) -> str | None:
    """Why the information field of ``packet`` read under its destination is not the data held with
    it, or None when it is. The header changes a reading only through a Mic-E destination, but data,
    header and information field held apart may disagree in any way (a position whose latitude was
    changed, an inner packet whose destination was changed at any depth, other text, other bytes), so
    every field is read again and compared with the held data (the read-back's comparison, exact for a
    packet decoded from bytes, with its rounding allowance only for one built from values). Nothing
    computed is put in place of a value held. A third-party packet held as unrecognized for an unread
    fifth ``}`` matches whatever its field decodes to on its own."""
    from ._readback import held_mismatch
    from .model import Unrecognized, UnrecognizedReason

    # A packet the decoder marked agreed still holds the info, data and destination it was
    # decoded from, so reading it again would only repeat the decoder's own work.
    agreed = packet._agreed
    if (
        agreed is not None
        and agreed[0] is packet.info
        and agreed[1] is packet.data
        and agreed[2] == packet.destination
    ):
        return None

    data = packet.data
    if (
        packet.third_party
        and packet.info.startswith(b"}")
        and isinstance(data, Unrecognized)
        and data.reason is UnrecognizedReason.MALFORMED
        and any(
            d.code is DiagnosticCode.INVALID_THIRD_PARTY and d.severity is Severity.ERROR for d in packet.diagnostics
        )
    ):
        return None
    try:
        return held_mismatch(data, packet.info, packet.destination, built=packet._built)
    except (TypeError, ValueError, ArithmeticError):
        return "the data cannot be read back"


def _tnc2_path(path: tuple[PathEntry, ...]) -> str:
    """A path as TNC2 writes it: a ``*`` after the last entry used, which implies the ones
    before it."""
    last = max((i for i, p in enumerate(path) if p.used), default=-1)
    return ",".join(p.address + ("*" if i == last else "") for i, p in enumerate(path))


def _skips_a_used_entry(path: tuple[PathEntry, ...]) -> bool:
    """Whether an entry not marked used comes before one that is: a line and a frame both read the
    entry used (an entry before a used one is used), so neither can carry such a path as given."""
    seen_used = False
    for entry in reversed(path):
        if entry.used:
            seen_used = True
        elif seen_used:
            return True
    return False


@dataclass(frozen=True, slots=True)
class PathEntry:
    """One digipeater path entry. ``used``: the packet has been through it (``*`` in TNC2)."""

    address: str
    used: bool = False

    def __str__(self) -> str:
        return self.address + ("*" if self.used else "")


@dataclass(frozen=True, slots=True)
class QConstruct:
    """An APRS-IS q-construct in the path (``qAR``) and the station named after it."""

    construct: str
    station: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class Packet:
    """A decoded APRS packet.

    ``info`` is the information field exactly as received. ``data`` is what was decoded from
    it: always present, an :class:`~pdn_aprs.model.Unrecognized` when nothing could be.
    ``diagnostics`` lists everything the decoder noticed, header included. ``third_party`` is
    true for the packet inside a third-party packet (``}``), whose path is kept as sent.

    ``str(packet)`` and ``repr(packet)`` are for display, not for sending: they show the packet as
    held, are never read back and never raise. Only :attr:`header`, :meth:`to_tnc2`,
    :meth:`to_ax25` and :meth:`to_kiss` write, and only they can raise :class:`EncodeError`.
    """

    source: str
    destination: str
    path: tuple[PathEntry, ...]
    info: bytes
    data: AprsData
    diagnostics: tuple[Diagnostic, ...] = ()
    third_party: bool = False
    _built: bool = field(default=False, repr=False, compare=False, kw_only=True)
    # The (info, data, destination) the decoder read this packet from, when it marked
    # the packet agreed; writing need not decode it again while they are still held.
    _agreed: tuple[bytes, AprsData, str] | None = field(
        default=None, repr=False, compare=False, kw_only=True
    )

    @property
    def q_construct(self) -> QConstruct | None:
        """The q-construct in the path, when the packet came through APRS-IS. It is only read in
        an outer header: a third-party packet's path is kept as sent, and has none."""
        if self.third_party:
            return None
        for i, entry in enumerate(self.path):
            if _is_q_construct(entry.address):
                station = self.path[i + 1].address if i + 1 < len(self.path) else None
                return QConstruct(entry.address, station)
        return None

    @property
    def errors(self) -> tuple[Diagnostic, ...]:
        return tuple(d for d in self.diagnostics if d.severity is Severity.ERROR)

    @property
    def warnings(self) -> tuple[Diagnostic, ...]:
        return tuple(d for d in self.diagnostics if d.severity is Severity.WARNING)

    @property
    def device(self) -> Device | None:
        """The sending device, from the aprs-deviceid database: by Mic-E type code and suffix,
        or else by the destination address (the "tocall")."""
        from .devices import _identify

        return _identify(self)

    @property
    def header(self) -> str:
        """The TNC2 header, ``SOURCE>DEST,PATH``, with a ``*`` on the last used entry.

        This writes a header, so it is read back as a user's ``decode_tnc2`` of it would read it, by
        the outer header rules, whatever the packet's origin (a third-party packet's inner packet
        with a source such as ``a b`` is ``invalid-address``). A header that does not read back as
        this packet's source, destination and path raises :class:`EncodeError`: ``invalid-address``,
        ``invalid-path`` for a path with an entry not marked used before one that is, or
        ``does-not-read-back``."""
        self._check_header_given()
        text = self._display_header()
        self._read_back_tnc2_header(text)
        return text

    def _display_header(self) -> str:
        """The header as held, with no check: for display."""
        path = _tnc2_path(self.path)
        return f"{self.source}>{self.destination}" + ("," + path if path else "")

    def _check_header_given(self) -> None:
        """The faults of the header as given, whichever form is written: an address the outer rules
        do not hold (``invalid-address``), then a path no line or frame reads back as given
        (``invalid-path``). An empty destination is a defect a decoded packet may carry, judged by the
        read-back of the form written."""
        from ._decode import _ADDRESS

        why = _reads_as_given(self)
        if why is not None:
            raise EncodeError(
                f"the data and the information field disagree under this header: {why}", RefusalCode.NOT_ENCODABLE
            )
        calls = (self.source, *(p.address for p in self.path))
        if not all(_ADDRESS.match(call) for call in calls) or (
            self.destination and not _ADDRESS.match(self.destination)
        ):
            raise EncodeError("an address is not 1-9 letters, digits or -", RefusalCode.INVALID_ADDRESS)
        if _skips_a_used_entry(self.path):
            raise EncodeError(
                "a path entry not marked used before one that is would read back used", RefusalCode.INVALID_PATH
            )

    def _read_back_tnc2_header(self, text: str) -> None:
        """The header written, read back by the outer rules: the same source, destination and path
        (entry by entry, each used exactly when this packet's is) and no diagnostic the packet does
        not already carry. A q-construct is read from the path, so it is not compared."""
        from ._decode import Ctx, RejectedError, parse_tnc2_header
        from .errors import HeaderError
        from .options import _LENIENT

        ctx = Ctx(_LENIENT)
        try:
            source, destination, path = parse_tnc2_header(text, ctx)
        except (HeaderError, RejectedError):
            raise EncodeError(
                f"the header {text!r} is not one a TNC2 line can carry", RefusalCode.INVALID_ADDRESS
            ) from None
        # a defect the packet already carries (an empty destination it was decoded with) is its data
        new = [d for d in ctx.diags if d not in self.diagnostics]
        if (source, destination, path) != (self.source, self.destination, self.path) or new:
            # the one diagnostic a header this method writes can read back with is an empty destination
            code = RefusalCode.INVALID_ADDRESS if not self.destination else RefusalCode.DOES_NOT_READ_BACK
            raise EncodeError(f"the header {text!r} would not read back as this packet's", code)

    def to_tnc2(self) -> bytes:
        """The packet as a TNC2 / APRS-IS line (without a line terminator).

        This writes out a packet the program already holds, so it is not an encoder: the information
        field goes through as it stands (a ``Packet`` built by hand has its information field written
        as held), with no size check. The header it writes is read back (see :attr:`header`), and
        a line ends at a CR or LF, so an information field holding one other than at its very end
        (which a decoder takes off) is ``tnc2-cannot-carry``."""
        header = self.header
        body = self.info.rstrip(b"\r\n")
        if b"\r" in body or b"\n" in body:
            raise EncodeError(
                "a CR or LF inside the information field would end the line", RefusalCode.TNC2_CANNOT_CARRY
            )
        return header.encode("ascii") + b":" + self.info

    def to_ax25(self) -> bytes:
        """The packet as an AX.25 UI frame without flags or FCS (a KISS payload).

        Every address must be a valid AX.25 address (1-6 upper-case letters and digits, SSID
        0-15, never empty), so an APRS-IS path with a q-construct cannot be written
        (``ax25-cannot-carry``). The information field goes through as it stands: this is not an
        encoder, and does not check its size. A frame carries a CR or LF in it.
        """
        self._check_header_given()
        path = self.path
        if len(path) > 8:
            raise EncodeError("an AX.25 frame has at most 8 digipeaters", RefusalCode.AX25_CANNOT_CARRY)
        frame = bytearray(_ax25_address(self.destination, command=True))
        frame += _ax25_address(self.source, last=not path)
        for i, entry in enumerate(path):
            frame += _ax25_address(entry.address, last=i == len(path) - 1, repeated=entry.used)
        frame += b"\x03\xf0"
        self._read_back_ax25_header(bytes(frame))
        return bytes(frame) + self.info

    def _read_back_ax25_header(self, frame: bytes) -> None:
        """The addresses written, read back: the same source, destination and path (the H bit set on
        exactly the entries this packet has used) and no diagnostic the packet does not already carry."""
        from ._decode import decode_ax25
        from .errors import HeaderError

        try:
            again = decode_ax25(frame)
        except HeaderError:
            raise EncodeError(
                "the addresses are not ones an AX.25 frame can carry", RefusalCode.AX25_CANNOT_CARRY
            ) from None
        new = [d for d in again.diagnostics if d not in self.diagnostics]
        if (again.source, again.destination, again.path) != (self.source, self.destination, self.path) or new:
            raise EncodeError("the addresses would not read back as this packet's", RefusalCode.DOES_NOT_READ_BACK)

    def to_kiss(self, port: int = 0) -> bytes:
        """The packet as a KISS data frame, with ``FEND`` delimiters, for a KISS TNC.

        Like :meth:`to_ax25` it writes the information field as it stands, with no size check.
        """
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 15:
            raise ValueError("a KISS port is a whole number 0-15")
        body = self.to_ax25().replace(b"\xdb", b"\xdb\xdd").replace(b"\xc0", b"\xdb\xdc")
        return b"\xc0" + bytes([port << 4]) + body + b"\xc0"

    @_util.depth_capped
    def __repr__(self) -> str:
        """The packet as held, for display: total, showing ``...`` for third-party nesting thousands deep."""
        shown = ", ".join(f"{f.name}={getattr(self, f.name)!r}" for f in fields(self) if f.repr)
        return f"Packet({shown})"

    def __str__(self) -> str:
        """The packet as a line, for display only, not for sending: it shows the header and the
        information field as held, is never read back and never raises. Use :meth:`to_tnc2` to write
        a line."""
        return (self._display_header().encode("ascii", "backslashreplace") + b":" + self.info).decode(
            "utf-8", "backslashreplace"
        )


def _ax25_address(name: str, *, last: bool = False, command: bool = False, repeated: bool = False) -> bytes:
    call, dash, ssid_text = name.partition("-")
    if dash and not ssid_text:
        # a dash with no SSID would come back from the frame as no dash
        raise EncodeError(
            f"{name!r} is not an AX.25 address as sent: a dash with no SSID", RefusalCode.AX25_CANNOT_CARRY
        )
    if not 1 <= len(call) <= 6 or not all("A" <= c <= "Z" or "0" <= c <= "9" for c in call):
        raise EncodeError(
            f"{name!r} is not an AX.25 address: 1-6 upper-case letters and digits", RefusalCode.AX25_CANNOT_CARRY
        )
    if ssid_text and not (ssid_text.isascii() and ssid_text.isdigit() and int(ssid_text) <= 15):
        raise EncodeError(f"{name!r} is not an AX.25 address: the SSID is 0-15", RefusalCode.AX25_CANNOT_CARRY)
    if ssid_text and (ssid_text != str(int(ssid_text)) or ssid_text == "0"):
        # -00 or -0 would come back from the frame as no SSID, so AX.25 cannot carry it as sent
        raise EncodeError(
            f"{name!r} is not an AX.25 address as sent: the SSID has a leading zero", RefusalCode.AX25_CANNOT_CARRY
        )
    ssid = int(ssid_text) if ssid_text else 0
    flag = 0x80 if (command or repeated) else 0
    return bytes(ord(c) << 1 for c in call.ljust(6)) + bytes([0x60 | flag | (ssid << 1) | (1 if last else 0)])
