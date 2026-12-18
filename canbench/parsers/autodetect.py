"""Auto-detection and convenience entry point for CAN log parsing.

Reads the first ~20 non-empty lines of a file, tries each parser's
``detect()`` class method, and returns the appropriate parser instance.
Also provides a convenience ``parse_file()`` function for one-step usage.
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterator

from .base import BaseParser, CANEvent, CANFrame, open_log_text
from ..archive import reader as _archive_reader   # the module, not its names: reader imports this package
from .busmaster import BusmasterParser
from .candump import CandumpParser
from .peak_trc import PeakTrcParser
from .savvycan import SavvyCANParser
from .vector_asc import VectorAscParser

# Ordered list of parsers to try. BUSMASTER first since it is the primary
# format for this project, followed by others in rough likelihood order.
_PARSERS: list[type[BaseParser]] = [
    BusmasterParser,
    CandumpParser,
    PeakTrcParser,
    VectorAscParser,
    SavvyCANParser,
]

_SAMPLE_LINES = 20  # number of non-empty lines to read for detection


def _read_sample(path: Path, max_lines: int = _SAMPLE_LINES) -> list[str]:
    """Read up to *max_lines* non-empty lines from the beginning of *path*."""
    lines: list[str] = []
    with open_log_text(path) as fh:
        for raw_line in fh:
            stripped = raw_line.strip()
            if stripped:
                lines.append(stripped)
            if len(lines) >= max_lines:
                break
    return lines


def detect_format(path: Path | str) -> BaseParser:
    """Detect the log format and return an appropriate parser instance.

    Parameters
    ----------
    path : Path or str
        Path to the CAN log file to examine.

    Returns
    -------
    BaseParser
        An instance of the detected parser.

    Raises
    ------
    ValueError
        If the format could not be identified from the sample lines.
    """
    from ..archive import remote as _remote            # light: imports pyarrow only when an archive is read
    if _remote.is_remote(path):                         # canarchive://<vehicle>/<log>: the remote archive, by name
        return _remote.RemoteArchiveParser()
    path = Path(path)
    if _archive_reader.is_archive(path):                 # a Parquet file: the archive (canbench.archive), by its magic bytes
        return _archive_reader.ArchiveParser()
    sample = _read_sample(path)

    for parser_cls in _PARSERS:
        if parser_cls.detect(sample):
            return parser_cls()

    raise ValueError(
        f"Unable to detect CAN log format for: {path}\n"
        f"First {len(sample)} non-empty lines did not match any known parser.\n"
        f"Supported formats: BUSMASTER, candump/SocketCAN, PEAK TRC, Vector ASC, SavvyCAN CSV"
    )


def parse_file(path: Path | str, *, absolute: bool = False,
               include_errors: bool = False, include_events: bool = False,
               mark_inferred_errors: bool = False,
               ids=None, clock_ids=None, utc: bool = False) -> Iterator[CANFrame | CANEvent]:
    """Auto-detect format and parse a CAN log file, yielding CANFrame objects.

    This is the main convenience entry point. It combines ``detect_format``
    with the detected parser's ``parse_file`` method.

    Parameters
    ----------
    path : Path or str
        Path to the CAN log file to parse.
    absolute : bool
        If True, return absolute timestamps (e.g. seconds from midnight)
        instead of relative to first frame. Useful for chaining T-chunk files.
    include_errors : bool
        If True, also yield error frames (``CANFrame.is_error``). Only the
        BUSMASTER (``ERR`` lines) and candump (CAN_ERR_FLAG ids) parsers have
        them; other formats ignore this.
    include_events : bool
        If True, also yield the log's non-frame lines as ``CANEvent`` records,
        in file order: BUSMASTER and candump ``ERR``; TRC ``ER``, ``ST``, ``EC``, ``EV``
        (1.x ``Error``, ``Warng``).  Takes precedence over *include_errors*
        for an ``ERR`` line.  Formats without such lines ignore this.
    mark_inferred_errors : bool
        If True, set ``CANFrame.inferred_error`` on data frames that the rule
        in ``inferred_errors.py`` identifies as adapter error reports written
        as ordinary frames.  May read the file twice.  Never drops a frame.

    ids, clock_ids : iterables of int, optional
        Keep only frames of *ids*, as if the file had been filtered to them
        first; *clock_ids* (default *ids*) are the frames that define the time
        origin and the BUSMASTER rollover. BUSMASTER and PEAK TRC only; other
        formats raise ``NotImplementedError``. See
        :func:`canbench.parsers.base.id_filter_sets`.

    Yields
    ------
    CANFrame, CANEvent
        Frames (and events, if asked for) in file order.
    """
    parser = detect_format(path)
    if isinstance(parser, _archive_reader.ArchiveParser):
        yield from parser.parse_file(path, absolute=absolute, include_errors=include_errors,
                                     include_events=include_events, mark_inferred_errors=mark_inferred_errors,
                                     ids=ids, clock_ids=clock_ids, utc=utc)
        return
    if utc:
        from .peak_trc import utc_shift
        if absolute:
            raise ValueError("utc and absolute are two meanings of time: ask for one")
        shift = utc_shift(path) if isinstance(parser, PeakTrcParser) else None
        if shift is None:
            raise ValueError(f"utc=True needs a start that is a UTC instant: a TRC written by canbench or the "
                             f"Android loggers, or an archive. {Path(path).name} is {type(parser).__name__}"
                             f"{' with a local start (needs the zone)' if isinstance(parser, PeakTrcParser) else ''}"
                             f"{'; a BUSMASTER start needs session classification (reverse-it canre TimebaseIndex)' if isinstance(parser, BusmasterParser) else ''}")
        for rec in parse_file(path, absolute=True, include_errors=include_errors, include_events=include_events,
                              mark_inferred_errors=mark_inferred_errors, ids=ids, clock_ids=clock_ids):
            rec.timestamp += shift
            yield rec
        return
    if ids is not None or clock_ids is not None:
        if isinstance(parser, BusmasterParser):
            records = parser.parse_file(path, absolute=absolute, include_errors=include_errors,
                                        include_events=include_events,
                                        ids=ids, clock_ids=clock_ids)
        elif isinstance(parser, PeakTrcParser):
            records = parser.parse_file(path, absolute=absolute, include_events=include_events,
                                        ids=ids, clock_ids=clock_ids)
        else:
            raise NotImplementedError(
                "ids=/clock_ids= are implemented for BUSMASTER and PEAK TRC only, not %s"
                % type(parser).__name__)
    elif isinstance(parser, (BusmasterParser, CandumpParser)):
        records = parser.parse_file(path, absolute=absolute, include_errors=include_errors,
                                    include_events=include_events)
    elif isinstance(parser, PeakTrcParser):
        records = parser.parse_file(path, absolute=absolute, include_events=include_events)
    else:
        records = parser.parse_file(path, absolute=absolute)
    marked = None
    if mark_inferred_errors and isinstance(parser, BusmasterParser):
        from .inferred_errors import inferred_error_marker
        marked = inferred_error_marker(path)
    if marked is None:
        yield from records
        return
    for rec in records:
        if isinstance(rec, CANFrame) and not rec.is_error and marked(rec):
            rec.inferred_error = True
        yield rec
