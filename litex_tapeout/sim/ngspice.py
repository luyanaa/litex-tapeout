"""Drive libngspice through its shared API as a *slave* of this flow.

The AMS plan needs a real analog solver, not a declaration that a PEX file
exists.  ``sim/ams.py`` decides which ``SimulationProfile`` may claim a verdict;
this module is the piece that can actually produce the numbers behind an
``F3``/``F4`` view, and later behind ``C2``/``C3`` coupling.

Design choices, and why:

* **ngspice is the slave, not the master.**  The flow owns the schedule.  A
  digital-first scheduler finds the next event, asks for analog time up to that
  point, and only then evaluates RTL, so ``ngSpice_SetBkpt`` and a
  ``run``/``resume`` discipline are the primitives exposed here.
* **Vectors are read through ``wrdata``, not through the C vector struct.**
  ``ngSpice_GetVector`` is not exported by every build (it is absent on the
  installed ngspice-44.2), and the ``struct vector_info`` layout is not a stable
  ABI.  A text file is a stable, inspectable interface.
* **Errors are split at the deck boundary.**  The installed ngspice loads a
  ``spinit`` that tries to open PDK ``.osdi`` code models and complains when
  ``PDK_ROOT`` is unset.  That is environment noise, and it must not be
  confused with a deck that failed to converge; anything reported after the
  deck is loaded is a real error.
* **Fail closed.**  A missing library, a rejected deck, an empty result or a
  vector that was not produced raise, instead of returning zeros.

The library is a process-wide singleton with global callbacks, so this module
serialises access with a lock and returns one shared session per process.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "NgSpiceError",
    "NgSpiceUnavailable",
    "TransientResult",
    "available",
    "library_path",
    "NgSpice",
]


class NgSpiceError(RuntimeError):
    """The analog solver was driven into a state it cannot vouch for."""


class NgSpiceUnavailable(NgSpiceError):
    """libngspice cannot be loaded in this environment."""


_SENDCHAR = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)
_CONTROLLED_EXIT = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_void_p)
_SEND_DATA = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_int,
                              ctypes.c_int, ctypes.c_void_p)
_BG_THREAD = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p)

# Global, because the shared library insists on process-wide callbacks.
_LOG: list = []
_LOCK = threading.RLock()
_INSTANCE = None


def library_path():
    """Where the shared library is expected to live, without loading it."""
    return os.environ.get("NGSPICE_LIBRARY") or ctypes.util.find_library("ngspice")


def available(library=None):
    """Whether libngspice can be loaded.  Never raises."""
    path = library or library_path()
    if not path:
        return False
    try:
        ctypes.CDLL(path)
    except OSError:
        return False
    return True


def _record(text, stream):
    _LOG.append((stream, text))


@dataclass
class TransientResult:
    """Whatever the solver produced, plus what it complained about."""

    plot: str
    vectors: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)
    environment_errors: list = field(default_factory=list)
    log: str = ""

    def scale(self, vector=None):
        key = vector or next(iter(self.vectors))
        return self.vectors[key][0]

    def trace(self, vector):
        if vector not in self.vectors:
            raise NgSpiceError(
                f"vector {vector!r} was not produced; available: {sorted(self.vectors)}")
        return self.vectors[vector][1]

    def final(self, vector):
        return self.trace(vector)[-1]

    def at(self, vector, time):
        """Linearly interpolated value, so callers do not depend on the step."""
        times = self.scale(vector)
        values = self.trace(vector)
        if not times:
            raise NgSpiceError(f"vector {vector!r} is empty")
        if time < times[0]:
            return values[0]
        for index in range(1, len(times)):
            if times[index] >= time:
                span = times[index] - times[index - 1]
                if span <= 0:
                    return values[index]
                fraction = (time - times[index - 1]) / span
                return values[index - 1] + fraction * (values[index] - values[index - 1])
        return values[-1]

    def peak(self, vector):
        return max(self.trace(vector))

    def minimum(self, vector):
        return min(self.trace(vector))


class NgSpice:
    """One process-wide ngspice session, used as a slave by the flow."""

    def __new__(cls, library=None, **_):
        global _INSTANCE
        with _LOCK:
            if _INSTANCE is None:
                instance = super().__new__(cls)
                instance._initialised = False
                _INSTANCE = instance
            elif library is not None and getattr(_INSTANCE, "library", None) != library:
                # libngspice is one global solver: a second shared object in the
                # same process would share callbacks and state, so a mismatched
                # request is refused instead of being silently ignored.
                raise NgSpiceError(
                    f"libngspice is already loaded from {getattr(_INSTANCE, 'library', None)!r}; "
                    f"{library!r} cannot be loaded into the same process")
            return _INSTANCE

    def __init__(self, library=None, *, timeout_note=None):
        if self._initialised:
            return
        path = library or library_path()
        if not path:
            raise NgSpiceUnavailable(
                "libngspice was not found; install ngspice (with shared library support) "
                "or set NGSPICE_LIBRARY to the shared object path")
        try:
            self._lib = ctypes.CDLL(path)
        except OSError as error:
            raise NgSpiceUnavailable(
                f"cannot load libngspice from {path}: {error}; install the ngspice shared "
                f"library or point NGSPICE_LIBRARY at the shared object") from None
        self.library = path
        self.timeout_note = timeout_note
        self._callbacks = [
            _SENDCHAR(self._send_char),
            _SENDCHAR(self._send_stat),
            _CONTROLLED_EXIT(self._controlled_exit),
            _SEND_DATA(self._send_data),
            _SEND_DATA(self._send_init_data),
            _BG_THREAD(self._bg_thread),
        ]
        self._lib.ngSpice_Init.argtypes = [_SENDCHAR, _SENDCHAR, _CONTROLLED_EXIT,
                                           _SEND_DATA, _SEND_DATA, _BG_THREAD,
                                           ctypes.c_void_p]
        self._lib.ngSpice_Init.restype = ctypes.c_int
        self._lib.ngSpice_Command.argtypes = [ctypes.c_char_p]
        self._lib.ngSpice_Command.restype = ctypes.c_int
        self._lib.ngSpice_Circ.argtypes = [ctypes.POINTER(ctypes.c_char_p)]
        self._lib.ngSpice_Circ.restype = ctypes.c_int
        self._lib.ngSpice_CurPlot.restype = ctypes.c_char_p
        self._exited = False
        _LOG.clear()
        status = self._lib.ngSpice_Init(*self._callbacks, None)
        if status != 0:
            raise NgSpiceError(f"ngSpice_Init failed with status {status}")
        self.environment_errors = self._split_errors(_LOG)[0]
        self._initialised = True

    # -- callbacks ---------------------------------------------------------
    def _send_char(self, text, ident, _user):
        _record(text.decode(errors="replace") if text else "", "out")
        return 0

    def _send_stat(self, text, ident, _user):
        if text:
            _record(text.decode(errors="replace"), "stat")
        return 0

    def _controlled_exit(self, status, unload, quit_exit, _user):
        self._exited = True
        return 0

    def _send_data(self, data, count, ident, _user):
        return 0

    def _send_init_data(self, data, count, ident, _user):
        return 0

    def _bg_thread(self, running, ident, _user):
        return 0

    # -- low level ---------------------------------------------------------
    @staticmethod
    def _split_errors(entries):
        """Separate spinit/environment noise from deck errors."""
        text = "".join(chunk for _, chunk in entries)
        marker = "Circuit: "
        index = text.find(marker)
        head, tail = (text, "") if index < 0 else (text[:index], text[index:])
        def collect(blob):
            return [line.strip() for line in blob.splitlines()
                    if "Error" in line or "error" in line]
        environment, deck = collect(head), collect(tail)
        return environment, deck, tail

    def command(self, command):
        """Run one ngspice command and return its status."""
        if self._exited:
            raise NgSpiceError("ngspice has exited; create a new process to continue")
        with _LOCK:
            status = self._lib.ngSpice_Command(command.encode())
        if status != 0:
            raise NgSpiceError(f"ngspice command {command!r} failed with status {status}")
        return status

    def vector_names(self):
        """Every vector of the current plot, read through the documented export."""
        if not hasattr(self._lib, "ngSpice_AllVecs"):
            raise NgSpiceError("this libngspice build has no ngSpice_AllVecs")
        self._lib.ngSpice_AllVecs.restype = ctypes.POINTER(ctypes.c_char_p)
        self._lib.ngSpice_AllVecs.argtypes = [ctypes.c_char_p]
        plot = self.plot
        if not plot:
            raise NgSpiceError("no plot is current; nothing to enumerate")
        array = self._lib.ngSpice_AllVecs(plot.encode())
        if not array:
            raise NgSpiceError(f"plot {plot!r} reports no vectors")
        names, index = [], 0
        while array[index]:
            names.append(array[index].decode())
            index += 1
        return names

    def read_vectors(self, vectors, *, workdir=None):
        """Read several vectors with a single wrdata pass (branch/width aware)."""
        vectors = list(vectors)
        if not vectors:
            raise NgSpiceError("no vector was requested")
        tables = Path(workdir) if workdir else _scratch_directory()
        tables.mkdir(parents=True, exist_ok=True)
        target = tables / "vectors.txt"
        if target.exists():
            target.unlink()
        self.command(f"wrdata {target} " + " ".join(vectors))
        return _read_wrdata_table(target, vectors)

    @property
    def plot(self):
        raw = self._lib.ngSpice_CurPlot()
        return raw.decode() if raw else ""

    def load(self, netlist):
        """Load a deck (without running it), replacing the previous circuit."""
        if isinstance(netlist, (str, Path)):
            lines = Path(netlist).read_text(encoding="utf-8").splitlines()
        else:
            lines = [line.rstrip("\n") for line in netlist]
        if not lines:
            raise NgSpiceError("cannot load an empty netlist")
        _LOG.clear()
        with _LOCK:
            array = (ctypes.c_char_p * (len(lines) + 1))(*[line.encode() for line in lines],
                                                           None)
            status = self._lib.ngSpice_Circ(array)
        environment, deck, _ = self._split_errors(_LOG)
        # spinit noise is reported once for the process, not once per deck.
        self.environment_errors = list(dict.fromkeys(self.environment_errors + environment))
        if status != 0:
            raise NgSpiceError(f"ngspice rejected the deck (status {status}): {deck}")
        if deck:
            raise NgSpiceError(f"ngspice reported deck error(s): {deck}")
        self.netlist = lines
        return self

    def set_breakpoint(self, time):
        """Ask the solver to stop exactly at ``time`` (seconds, simulated time).

        The return convention of ``ngSpice_SetBkpt`` is not documented in the
        shared header and ngspice-44.2 answers ``1`` for an accepted breakpoint,
        so the raw status is returned instead of being read as a boolean.  A
        scheduler that depends on the breakpoint must verify the resulting time
        vector, which is what the C2/C3 coupling work will do.
        """
        if not hasattr(self._lib, "ngSpice_SetBkpt"):
            raise NgSpiceError("this libngspice build has no ngSpice_SetBkpt")
        with _LOCK:
            status = self._lib.ngSpice_SetBkpt(ctypes.c_double(time))
        if status < 0:
            raise NgSpiceError(f"ngSpice_SetBkpt({time}) was rejected with status {status}")
        self.last_breakpoint = time
        return status

    def run(self, netlist=None, vectors=("v(out)",), *, workdir=None):
        """Load (optionally) a deck, run it, and read the requested vectors back."""
        tables = Path(workdir) if workdir else None
        if netlist is not None:
            self.load(netlist)
        if not getattr(self, "netlist", None):
            raise NgSpiceError("no deck is loaded")
        if tables is None:
            tables = _scratch_directory()
        tables.mkdir(parents=True, exist_ok=True)
        self.run_directory = tables
        with _LOCK:
            self.command("run")
        _, deck, tail = self._split_errors(_LOG)
        if deck:
            raise NgSpiceError(f"ngspice reported solver error(s): {deck}")
        if not self.plot or self.plot == "const":
            raise NgSpiceError("ngspice produced no analysis plot")
        result = TransientResult(plot=self.plot,
                                 errors=list(deck),
                                 environment_errors=list(getattr(self, "environment_errors", [])),
                                 log=tail)
        for index, vector in enumerate(vectors):
            target = tables / f"vector{index}.txt"
            if target.exists():
                target.unlink()
            try:
                self.command(f"wrdata {target} {vector}")
            except NgSpiceError as error:
                raise NgSpiceError(f"cannot read vector {vector!r}: {error}") from None
            result.vectors[vector] = _read_wrdata(target, vector)
        return result

    def close(self):
        global _INSTANCE
        with _LOCK:
            if not self._exited:
                try:
                    self._lib.ngSpice_Command(b"destroy all")
                except Exception:
                    pass
            _INSTANCE = None
            self._initialised = False

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


def _scratch_directory():
    import tempfile
    return Path(tempfile.mkdtemp(prefix="ngspice-"))


def _read_wrdata_table(path, vectors):
    """One wrdata table -> {vector: (times, values)}.

    wrdata writes a scale column plus one column per value column for *each*
    requested vector, so the columns of vector i are 2i and 2i+1.
    """
    path = Path(path)
    if not path.exists():
        raise NgSpiceError(f"ngspice wrote no data for {vectors}")
    columns = {vector: ([], []) for vector in vectors}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        fields = line.split()
        if not fields:
            continue
        if len(fields) < 2 * len(vectors):
            raise NgSpiceError(
                f"{path}:{number}: expected {2 * len(vectors)} wrdata columns, got {len(fields)}")
        try:
            values = [float(field) for field in fields]
        except ValueError:
            raise NgSpiceError(f"{path}:{number}: non-numeric wrdata row {line!r}") from None
        for index, vector in enumerate(vectors):
            scale, value = values[2 * index], values[2 * index + 1]
            columns[vector][0].append(scale)
            columns[vector][1].append(value)
    for vector, (times, _) in columns.items():
        if not times:
            raise NgSpiceError(f"{path}: vector {vector!r} is empty")
        del times
    return {vector: (times, values) for vector, (times, values) in columns.items()}


def _read_wrdata(path, vector):
    path = Path(path)
    if not path.exists():
        raise NgSpiceError(f"ngspice wrote no data for {vector!r}")
    times, values = [], []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        fields = line.split()
        if not fields:
            continue
        if len(fields) < 2:
            raise NgSpiceError(f"{path}:{number}: unexpected wrdata row {line!r}")
        try:
            times.append(float(fields[0]))
            values.append(float(fields[-1]))
        except ValueError:
            raise NgSpiceError(f"{path}:{number}: non-numeric wrdata row {line!r}") from None
    if not times:
        raise NgSpiceError(f"{path}: vector {vector!r} is empty")
    return times, values
