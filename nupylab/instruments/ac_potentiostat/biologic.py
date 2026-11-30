"""Adapts Biologic driver to NUPylab instrument class for use with NUPyLab GUIs."""
from __future__ import annotations
import importlib
import re
import logging
import time
from typing import Sequence, Union, TYPE_CHECKING, Optional, List, Type, Callable

import numpy as np
from nupylab.drivers.biologic import BiologicPotentiostat, OCV
from nupylab.utilities import DataTuple, NupylabError
from nupylab.utilities.nupylab_instrument import NupylabInstrument

if TYPE_CHECKING:
    from nupylab.drivers.biologic import Technique

_control_log = logging.getLogger('nupylab.instrument_control')

#: Impedance techniques, which sweep frequency about a bias.
AC_TECHNIQUES: tuple = ("PEIS", "SPEIS", "GEIS", "SGEIS")
#: Steady techniques, which hold a potential (CA) or a current (CP).
DC_TECHNIQUES: tuple = ("CA", "CP")
#: Every technique this class can run.
TECHNIQUES: tuple = AC_TECHNIQUES + DC_TECHNIQUES
#: Techniques controlled by potential. The rest are controlled by current.
POTENTIAL_CONTROLLED: tuple = ("PEIS", "SPEIS", "CA")

#: Current ranges offered on screen, largest first, mapped to the names the
#: EC-Lab library takes. `Auto` lets the instrument choose. The ranges below
#: 1 uA that the hardware also has are left off: they are for currents a
#: solid-state cell on this station does not reach.
I_RANGE_CHOICES: dict = {
    "Auto": "KBIO_IRANGE_AUTO",
    "1 A": "KBIO_IRANGE_1A",
    "100 mA": "KBIO_IRANGE_100mA",
    "10 mA": "KBIO_IRANGE_10mA",
    "1 mA": "KBIO_IRANGE_1mA",
    "100 uA": "KBIO_IRANGE_100uA",
    "10 uA": "KBIO_IRANGE_10uA",
    "1 uA": "KBIO_IRANGE_1uA",
}

#: Bandwidths offered on screen, 1 slowest and 9 fastest.
BANDWIDTH_CHOICES: dict = {str(n): f"KBIO_BW_{n}" for n in range(1, 10)}

#: What the two settings do, shown on hover wherever they are offered.
I_RANGE_TOOLTIP: str = (
    "Full scale of the current measurement.\n\n"
    "Auto lets the instrument pick a range per point, which suits a cell "
    "whose current is unknown or changes by decades, at the cost of a "
    "settling glitch each time it switches.\n\n"
    "Fixing the range removes those glitches and gives the steadiest, "
    "lowest-noise reading, but a current above the range is clipped and "
    "recorded wrongly, so pick one above the largest current expected. "
    "A range far above it wastes resolution.\n\n"
    "In CP the applied current is produced from this range, so a fixed "
    "range near the current being applied gives the most accurate control."
)
BANDWIDTH_TOOLTIP: str = (
    "Speed of the control loop that holds the applied potential or "
    "current, 1 slowest and 9 fastest.\n\n"
    "A higher bandwidth settles faster and follows quick changes, which "
    "a fast measurement needs, but on a cell with high impedance or a lot "
    "of stray capacitance it can ring or oscillate.\n\n"
    "A lower bandwidth is stable on those cells and quieter, but it is "
    "slow to settle and will round off the start of a step.\n\n"
    "8 suits most solid-state cells. Drop it if the measurement is noisy "
    "or unstable."
)
E_RANGE_TOOLTIP: str = (
    "Full scale of the potential measurement, set in code per technique.\n\n"
    "A narrower range resolves a small potential more finely, but a "
    "potential outside it is clipped and recorded wrongly. The impedance "
    "techniques use +/-2.5 V, which covers a solid-state cell; a cell "
    "driven further than that needs a wider range."
)


class Biologic(NupylabInstrument):
    """Biologic instrument class. Abstracts driver for NUPyLab procedures.

    Attributes:
        data_label: labels for DataTuples.
        name: name of instrument.
        lock: thread lock for preventing simultaneous calls to instrument.
        biologic: Biologic driver class.
        channels: active measurement channels.
    """

    def __init__(
        self,
        port: str,
        model: str,
        channels: Union[int, Sequence[int]],
        data_label: Sequence[str],
        name: str = "Biologic",
        eclib_path: Optional[str] = None,
    ) -> None:
        """Initialize Biologic data labels, name, and connection parameters.

        Args:
            port: string name of port, e.g. `USB0` or IP address.
            model: Biologic model, e.g. `SP200` or `SP300`.
            channels: Biologic channels to measure, zero-based.
            data_label: labels for DataTuples. :meth:`get_data` returns seven results
                for each channel (E_we, I, frequency, Z_re, -Z_im, |Z|, and Phase), and corresponding
                labels should match entries in DATA_COLUMNS.
            name: name of instrument.
            eclib_path: path to the directory containing the EClib DLL. If None, default
                is used.

        Raises:
            ValueError: if `data_label` does not contain 7 entries per channel.
        """
        if not hasattr(channels, "__len__"):
            channels = (channels,)
        if len(channels) * 7 != len(data_label):
            raise ValueError("data_label must contain 7 entries per channel.")
        model = model.replace("-", "").replace(" ", "").upper()
        self.biologic: BiologicPotentiostat = BiologicPotentiostat(
            model, port, eclib_path
        )
        self.ocv = None
        self.channels = channels
        self._chan_bool: List[int] = [
            0,
        ] * 16  # for multi-channel operations
        for c in self.channels:
            self._chan_bool[c] = 1
        self._measuring_ocv: bool = False
        self._finished: bool = False
        self._eis_condition = None
        self._technique: Optional[str] = None
        self._port = port
        self._model = model
        self._eclib_path = eclib_path
        self._panel = None
        # Set by the control panel, so that a disconnection from elsewhere,
        # e.g. when an experiment is queued, reaches its button. Emitting a Qt
        # signal is safe from any thread; touching widgets is not.
        self._disconnected = None
        super().__init__(data_label, name)

    def set_connection(self, port: str, model: str) -> None:
        """Set port and model used by the next call to :meth:`connect`.

        Args:
            port: string name of port, e.g. `USB0` or IP address.
            model: Biologic model, e.g. `SP200` or `SP300`.
        """
        self._port = port
        self._model = model.replace("-", "").replace(" ", "").upper()

    def connect(self) -> None:
        """Connect to Biologic."""
        with self.lock:
            # Rebuild driver if port or model changed since it was created
            if (
                self.biologic.address != self._port
                or self.biologic.model != "KBIO_DEV_" + self._model
            ):
                self.biologic = BiologicPotentiostat(
                    self._model, self._port, self._eclib_path
                )
            self.biologic.connect()
            self.biologic.load_firmware(self._chan_bool)
            self._connected = True

    def disconnect(self) -> None:
        """Stop any running measurement and disconnect from Biologic."""
        if self._panel is not None and self._connected:
            try:
                self._panel.timer.stop()
                self._panel.monitor_timer.stop()
                for worker in (self._panel._worker, self._panel._monitor_worker):
                    if worker and worker.isRunning():
                        worker.wait(100)
            except Exception:
                pass
        with self.lock:
            if self._connected:
                try:
                    if len(self.channels) == 1:
                        self.biologic.stop_channel(self.channels[0])
                    else:
                        self.biologic.stop_channels(self._chan_bool)
                except Exception:
                    pass
                try:
                    self.biologic.disconnect()
                except Exception:
                    pass
            self._measuring_ocv = False
            self._connected = False
        if self._disconnected is not None:
            try:
                self._disconnected()
            except Exception:
                pass

    def _initialize_eis(
        self,
        step_0: float, #the initial voltage or current step (bias)
        dur_0: float, #how long to hold step_0 before starting EIS
        max_freq: float,
        min_freq: float,
        amp: float,
        ppd: int,
        record_time: float,
        technique: str,
        eis: Type[Technique],
        **kwargs,
    ) -> None:
        freq_steps: int = round((np.log10(max_freq) - np.log10(min_freq)) * ppd) + 1
        technique_dict: dict = globals()[technique + "_DICT"].copy()
        technique_dict.update(
            {
                "duration_step": dur_0*60,
                "initial_frequency": max_freq,
                "final_frequency": min_freq,
                "frequency_number": freq_steps,
                "record_every_dt": record_time
            }
        )
        if technique in ("PEIS", "SPEIS"):
            technique_dict.update({"amplitude_voltage": amp})
            technique_dict.update({"initial_voltage_step": step_0})
        else:
            technique_dict.update({"amplitude_current": amp})
            technique_dict.update({"initial_current_step": step_0})
        for key in kwargs.keys():
            if key not in technique_dict:
                raise KeyError(
                    f"Biologic technique {technique} does not contain "
                    f"keyword argument {key}"
                )
        # Checking the keys and then dropping them would silently ignore
        # anything a caller set, the current range and bandwidth included
        technique_dict.update(kwargs)
        self._eis = eis(**technique_dict)

    def _initialize_dc(
        self,
        applied_step: float,
        duration_step: float,
        record_time: float,
        technique: str,
        dc: Type[Technique],
        **kwargs,
    ) -> None:
        """Build the CA or CP technique to run once the condition is met.

        Args:
            applied_step: potential in V for CA, or current in A for CP.
            duration_step: how long to hold it, in minutes.
            record_time: time between recording events, in seconds.
            technique: `CA` or `CP`.
            dc: the driver technique class to build.
            **kwargs: overrides for that technique's parameters.

        Raises:
            KeyError: if a keyword is not one of the technique's parameters.
        """
        technique_dict: dict = globals()[technique + "_DICT"].copy()
        # Held in minutes here, as the impedance hold is, and passed to the
        # instrument in seconds
        technique_dict.update(
            {
                "duration_step": [duration_step * 60],
                "record_every_dt": record_time,
            }
        )
        if technique == "CP":
            technique_dict.update({"current_step": [applied_step]})
        else:
            technique_dict.update({"voltage_step": [applied_step]})
        for key in kwargs.keys():
            if key not in technique_dict:
                raise KeyError(
                    f"Biologic technique {technique} does not contain "
                    f"keyword argument {key}"
                )
        technique_dict.update(kwargs)
        self._eis = dc(**technique_dict)

    def set_parameters(
        self,
        record_time: float,
        initial_step: float,
        duration_step: float,
        maximum_frequency: float,
        minimum_frequency: float,
        amplitude: float,
        points_per_decade: int,
        technique: str,
        eis_condition: Callable[[], bool],
        **kwargs,
    ) -> None:
        """Set measurement parameters and prepare eis technique.

        Args:
            record_time: time between recording events.
            maximum_frequency: maximum eis frequency in Hz.
            minimum_frequency: minimum eis frequency in Hz.
            amplitude: eis amplitude in Volt or Amp, depending on whether technique is
                PEIS or GEIS.
            points_per_decade: eis frequency points per decade.
            technique: technique to run, one of :data:`TECHNIQUES`. The
                impedance techniques sweep frequency about `initial_step`;
                `CA` holds a potential and `CP` a current, for
                `duration_step`, and ignore the frequency, amplitude and
                points per decade arguments.
            eis_condition: function indicating whether to begin the
                measurement, which is held off in OCV until it is true.
            **kwargs: additional kwargs to pass to `technique`, such as
                `i_range` and `bandwidth`.

        Raises:
            KeyError: if `technique` is not supported.
        """
        technique = technique.upper()
        if technique not in TECHNIQUES:
            raise KeyError(
                f"Technique {technique} must be one of {', '.join(TECHNIQUES)}."
            )
        technique_class: Type[Technique] = getattr(
            importlib.import_module("nupylab.drivers.biologic"), technique
        )
        self.ocv: OCV = OCV(
            duration=24 * 60 * 60,
            record_every_de=0.1,
            record_every_dt=record_time,
            e_range="KBIO_ERANGE_AUTO",
        )
        self._eis_condition = eis_condition
        self._technique = technique
        if technique in DC_TECHNIQUES:
            self._initialize_dc(
                initial_step,
                duration_step,
                record_time,
                technique,
                technique_class,
                **kwargs,
            )
        else:
            self._initialize_eis(
                initial_step,
                duration_step,
                maximum_frequency,
                minimum_frequency,
                amplitude,
                points_per_decade,
                record_time,
                technique,
                technique_class,
                **kwargs,
            )
        self._finished = False
        self._parameters = True  # Placeholder just to indicate parameters are set.

    def start(self) -> None:
        """Start OCV measurement on Biologic channel(s).

        Raises:
            NupylabError: if `start` method is called before `set_parameters`.
        """
        if self._parameters is None:
            raise NupylabError(
                f"`{self.__class__.__name__}` method `set_parameters` "
                "must be called before calling its `start` method."
            )
        with self.lock:
            for c in self.channels:
                self.biologic.load_technique(c, self.ocv, first=True, last=True)
            if len(self.channels) == 1:
                self.biologic.start_channel(self.channels[0])
            else:
                self.biologic.start_channels(self._chan_bool)
        self._measuring_ocv = True
        self._parameters = None

    def get_data(self) -> List[DataTuple]:
        """Get OCV or eis data for each channel.

        Returns:
            DataTuples in the order E_we, frequency, Z_re, and -Z_im for each
            channel if measuring eis, E_we only if measuring OCV.
        """
        with self.lock:
            all_data = [self.biologic.get_data(c) for c in self.channels]
            if not self._measuring_ocv:
                self._finished = all(
                    self.biologic.get_channel_infos(c)["State"] == 0 for c in self.channels
                )
            # Switch from OCV to eis upon external condition, like furnace program complete
            if self.eis_condition:
                if len(self.channels) == 1:
                    channel = self.channels[0]
                    self.biologic.stop_channel(channel)
                    self.biologic.load_technique(channel, self._eis, first=True, last=True)
                    self.biologic.start_channel(channel)
                else:
                    self.biologic.stop_channels(self._chan_bool)
                    for c in self.channels:
                        self.biologic.load_technique(c, self._eis, first=True, last=True)
                    self.biologic.start_channels(self._chan_bool)
                self._measuring_ocv = False

        data = []
        for kbio_data, c in zip(all_data, self.channels):
            if kbio_data is None:
                continue

            if "I" in kbio_data.data_field_names and (
                "freq" not in kbio_data.data_field_names
            ):  # Measuring CA or CP, which report Ewe and I and no impedance
                data.append((
                    DataTuple(self.data_label[0], kbio_data.Ewe),
                    DataTuple(self.data_label[1], kbio_data.I),)
                )
            elif "freq" in kbio_data.data_field_names:  # Measuring PEIS
                abs_z = kbio_data.abs_Ewe_numpy / kbio_data.abs_I_numpy
                z_phase = kbio_data.Phase_Zwe_numpy
                z_re = abs_z * np.cos(z_phase)
                z_im = abs_z * np.sin(z_phase)
                theta = np.arctan(z_im/z_re)*180/np.pi
                data.append((
                    DataTuple(self.data_label[0], kbio_data.Ewe),
                    DataTuple(self.data_label[1], kbio_data.I),
                    DataTuple(self.data_label[2], kbio_data.freq),
                    DataTuple(self.data_label[3], z_re),
                    DataTuple(self.data_label[4], -z_im),
                    DataTuple(self.data_label[5], np.abs(abs_z)),
                    DataTuple(self.data_label[6], theta),)
                )
            else:
                data.append(DataTuple(self.data_label[0], kbio_data.Ewe))
        return data

    def get_current_values(self) -> tuple:
        """Read present Ewe and I on the first channel without loading a technique.

        Returns:
            Tuple of Ewe in V and I in A.
        """
        with self.lock:
            values = self.biologic.get_current_values(self.channels[0])
        return values["Ewe"], values["I"]

    @property
    def eis_condition(self) -> bool:
        """Get whether to begin eis measurement."""
        if not self._measuring_ocv:  # Prevents unnecessary function calls
            return False
        return self._eis_condition()

    @property
    def finished(self) -> bool:
        """Get whether Biologic channels are finished."""
        if self._measuring_ocv:  # Never finished if measuring OCV
            return False
        return self._finished

    def stop_measurement(self) -> None:
        """Stop measurement on all Biologic channels."""
        with self.lock:
            if len(self.channels) == 1:
                self.biologic.stop_channel(self.channels[0])
            else:
                self.biologic.stop_channels(self._chan_bool)

    def shutdown(self) -> None:
        """Disconnect from Biologic."""
        with self.lock:
            self.biologic.disconnect()

    def control_widget(self, abort_callback=None):
        """Return a Qt control panel for this instrument."""
        from pymeasure.display.Qt import QtWidgets, QtCore
        from nupylab.utilities.instrument_control import (
            CURRENT_UNITS,
            FREQUENCY_UNITS,
            POTENTIAL_UNITS,
            LivePlotWidget,
            UnitEntry,
        )

        instrument = self

        class Worker(QtCore.QThread):
            # rows of [freq, Z_re, -Z_im, |Z|, phase, Ewe, I], latest Ewe
            result = QtCore.Signal(list, float)
            error = QtCore.Signal(str)

            def run(self):
                try:
                    data = instrument.get_data()
                    rows = []
                    ewe = float("nan")
                    for channel_data in data:
                        if isinstance(channel_data, DataTuple):  # Ewe only
                            values = np.atleast_1d(channel_data.value)
                            if values.size:
                                ewe = float(values[-1])
                            continue
                        columns = [np.atleast_1d(d.value) for d in channel_data]
                        if len(columns) == 2:  # CA or CP: Ewe and I, no sweep
                            e_we, i = columns
                            for n in range(len(i)):
                                # Same width as an EIS row, so that a column
                                # means the same thing whichever ran
                                rows.append([
                                    "", "", "", "", "",
                                    float(e_we[n]), float(i[n]),
                                ])
                            if e_we.size:
                                ewe = float(e_we[-1])
                            continue
                        e_we, i, freq, z_re, z_im, abs_z, phase = columns
                        for n in range(len(freq)):
                            rows.append([
                                float(freq[n]), float(z_re[n]), float(z_im[n]),
                                float(abs_z[n]), float(phase[n]),
                                float(e_we[n]), float(i[n]),
                            ])
                        if e_we.size:
                            ewe = float(e_we[-1])
                    self.result.emit(rows, ewe)
                except Exception as e:
                    self.error.emit(str(e))

        class MonitorWorker(QtCore.QThread):
            result = QtCore.Signal(float, float)

            def run(self):
                try:
                    ewe, i = instrument.get_current_values()
                    self.result.emit(ewe, i)
                except Exception:
                    pass

        class BiologicPanel(QtWidgets.QGroupBox):
            plot_title = "EIS — Nyquist"
            instrument_name = "Biologic"
            CONNECT_TEXT = "Connect"
            DISCONNECT_TEXT = "Disconnect"
            # A double click would otherwise connect and disconnect again; a
            # second toggle this soon after one lands is ignored
            TOGGLE_GUARD_S = 1.0
            #: Emitted when the potentiostat is closed from anywhere, so that
            #: the button says so even when the panel did not do it
            connection_closed = QtCore.Signal()
            record_columns = [
                "Frequency (Hz)",
                "Z_re (ohm)",
                "-Z_im (ohm)",
                "|Z| (ohm)",
                "Phase (degrees)",
                "Ewe (V)",
                "I (A)",
            ]
            data_recorded = QtCore.Signal(list)

            def __init__(self):
                super().__init__("Biologic — Potentiostat")
                self._worker = None
                self._monitor_worker = None
                self._running = False
                self._final_poll = False
                self._abort_callback = abort_callback
                self._last_toggle = 0.0
                self._started_at: Optional[float] = None
                self._z_re: List[float] = []
                self._z_im: List[float] = []
                # CA and CP plot current over time where EIS plots a Nyquist
                self._dc_times: List[float] = []
                self._dc_current: List[float] = []
                self.live_plot = LivePlotWidget(
                    "Nyquist Plot", "-Z_im (Ω)", n_traces=1
                )
                self._setup_ui()
                self.timer = QtCore.QTimer()
                self.timer.timeout.connect(self.update_data)
                # Ewe/I readout while connected, independent of EIS runs
                self.monitor_timer = QtCore.QTimer()
                self.monitor_timer.timeout.connect(self.update_monitor)
                self.connection_closed.connect(
                    lambda: self._set_connected(False)
                )
                instrument._panel = self
                instrument._disconnected = self.connection_closed.emit

            def _setup_ui(self):
                layout = QtWidgets.QFormLayout()

                self.technique = QtWidgets.QComboBox()
                self.technique.addItems(list(TECHNIQUES))
                self.technique.setToolTip(
                    "Impedance sweeps (PEIS, SPEIS, GEIS, SGEIS) hold the "
                    "initial value and then sweep frequency about it. CA "
                    "holds a potential and CP a current for the hold time, "
                    "recording Ewe and I."
                )
                self.technique.currentTextChanged.connect(self._on_technique_changed)
                layout.addRow("Technique:", self.technique)

                # Every value is held in the unit the instrument is given it
                # in, whichever unit it is read in on screen: volts, hertz,
                # minutes and seconds, as before
                self.initial_step = UnitEntry(
                    POTENTIAL_UNITS, -10, 10, 0, decimals=4, default="mV"
                )
                self._labelled_row(layout, "Initial:", self.initial_step, "Initial Ewe for PEIS and SPEIS, or initial I for GEIS and SGEIS")

                self.duration_step = UnitEntry(
                    (("min", 1.0),), 0, 9999, 0, decimals=2
                )
                self._labelled_row(layout, "Hold:", self.duration_step, "How long to hold the initial value before EIS")

                self.max_freq = UnitEntry(
                    FREQUENCY_UNITS, 1e-5, 7e6, 1e6, decimals=5, default="Hz"
                )
                layout.addRow("Max freq:", self.max_freq)

                self.min_freq = UnitEntry(
                    FREQUENCY_UNITS, 1e-5, 7e6, 1, decimals=5, default="Hz"
                )
                layout.addRow("Min freq:", self.min_freq)

                self.amplitude = UnitEntry(
                    POTENTIAL_UNITS, 0.0001, 1.0, 0.01, decimals=4, default="mV"
                )
                layout.addRow("Amplitude:", self.amplitude)

                self.ppd = QtWidgets.QSpinBox()
                self.ppd.setRange(1, 100)
                self.ppd.setValue(10)
                layout.addRow("Points/decade:", self.ppd)

                self.record_time = UnitEntry(
                    (("s", 1.0),), 0.01, 3600, 1, decimals=2
                )
                self._labelled_row(layout, "Record every:", self.record_time, "How often a point is recorded")

                self.i_range = QtWidgets.QComboBox()
                self.i_range.addItems(list(I_RANGE_CHOICES))
                self.i_range.setCurrentText("Auto")
                self._labelled_row(
                    layout, "I range:", self.i_range, I_RANGE_TOOLTIP
                )

                self.bandwidth = QtWidgets.QComboBox()
                self.bandwidth.addItems(list(BANDWIDTH_CHOICES))
                self.bandwidth.setCurrentText("8")
                self._labelled_row(
                    layout, "Bandwidth:", self.bandwidth, BANDWIDTH_TOOLTIP
                )

                # E range is not offered, being fixed per technique, but what
                # it does belongs beside the two that are
                self.e_range_label = QtWidgets.QLabel("E range: set in code")
                self.e_range_label.setStyleSheet("color: gray;")
                self.e_range_label.setToolTip(E_RANGE_TOOLTIP)
                layout.addRow(self.e_range_label)

                # How long the settings above will take, so that a sweep down
                # to millihertz is seen for what it is before it is started
                self.estimate_label = QtWidgets.QLabel("")
                self.estimate_label.setStyleSheet("color: gray;")
                self.estimate_label.setWordWrap(True)
                self.estimate_label.setToolTip(
                    "Roughly how long one scan takes, from the periods the "
                    "instrument waits and averages at each frequency plus a "
                    "fixed cost per point. The hold before the scan is "
                    "counted separately. What a scan really took is written "
                    "to the log as it finishes."
                )
                layout.addRow(self.estimate_label)
                for field in (self.max_freq, self.min_freq, self.duration_step):
                    field.value_changed.connect(self._update_estimate)
                self.ppd.valueChanged.connect(self._update_estimate)

                btn_layout = QtWidgets.QHBoxLayout()
                btn_layout.setSpacing(4)
                self.connect_btn = QtWidgets.QPushButton(self.CONNECT_TEXT)
                self.connect_btn.setToolTip(
                    "Open the potentiostat, or close it if it is already open."
                )
                self.run_btn = QtWidgets.QPushButton("Run EIS")
                self.stop_btn = QtWidgets.QPushButton("Stop")
                self.connect_btn.clicked.connect(self.toggle_connection)
                self.run_btn.clicked.connect(self.run_eis)
                self.stop_btn.clicked.connect(self.stop_eis)
                btn_layout.addWidget(self.connect_btn)
                btn_layout.addWidget(self.run_btn)
                btn_layout.addWidget(self.stop_btn)
                layout.addRow(btn_layout)

                self.ewe_label = QtWidgets.QLabel("Ewe: —    I: —")
                self.status_label = QtWidgets.QLabel("Status: Not connected")
                # An error message is as long as it is, and this panel sits
                # beside three others, so it wraps rather than widening it
                self.status_label.setWordWrap(True)
                self.status_label.setMinimumHeight(
                    2 * self.status_label.fontMetrics().height()
                )
                layout.addRow(self.ewe_label)
                layout.addRow(self.status_label)
                self.setLayout(layout)
                self._form = layout
                # Shown only for the impedance techniques, which are what
                # sweeps a frequency range at an amplitude
                self._sweep_fields = (
                    self.max_freq, self.min_freq, self.amplitude, self.ppd
                )
                self._on_technique_changed(self.technique.currentText())

            def _set_field_visible(self, field, visible):
                """Show or hide a form row, label and all.

                Args:
                    field: the input widget whose row to show or hide.
                    visible: whether the row should be shown.
                """
                form = self._form
                if hasattr(form, "setRowVisible"):
                    try:
                        form.setRowVisible(field, visible)
                        return
                    except Exception:
                        pass
                # Qt before 6.4 has no setRowVisible, so hide both halves.
                # The row then collapses to its spacing rather than away.
                label = form.labelForField(field)
                if label is not None:
                    label.setVisible(visible)
                field.setVisible(visible)

            @staticmethod
            def _labelled_row(layout, title, field, tip):
                """Add a form row whose label carries an explanation.

                The labels are short, to keep the panel narrow, so what each
                one means goes in a tooltip on both halves of the row rather
                than in the label itself.

                Args:
                    layout: the form layout to add to.
                    title: the label text.
                    field: the input widget.
                    tip: what to say about it on hover.
                """
                label = QtWidgets.QLabel(title)
                label.setToolTip(tip)
                field.setToolTip(tip)
                layout.addRow(label, field)

            def _set_connected(self, connected):
                """Keep the single button in step with the instrument."""
                self.connect_btn.setText(
                    self.DISCONNECT_TEXT if connected else self.CONNECT_TEXT
                )

            def toggle_connection(self):
                """Open the potentiostat, or close it if it is already open.

                Ignores a repeat click that lands within
                :attr:`TOGGLE_GUARD_S` of the previous one finishing, so that
                a double click cannot connect and disconnect again. The
                window is measured from the end of the previous action, since
                connecting blocks the event loop while it runs.
                """
                now = time.monotonic()
                if now - self._last_toggle < self.TOGGLE_GUARD_S:
                    _control_log.info(
                        "Ignoring repeat click on the Biologic connect button"
                    )
                    return
                try:
                    if instrument.connected:
                        self.disconnect_instrument()
                    else:
                        self.connect_instrument()
                finally:
                    self._last_toggle = time.monotonic()

            def _on_technique_changed(self, technique):
                # PEIS/SPEIS/CA are potential controlled, the rest current
                # controlled. The entry stays on the same step of the set it
                # is given, so mV becomes mA rather than A.
                units = (
                    POTENTIAL_UNITS
                    if technique in POTENTIAL_CONTROLLED
                    else CURRENT_UNITS
                )
                self.initial_step.set_units(units)
                self.amplitude.set_units(units)

                # CA and CP apply a value and hold it, so there is no sweep
                # to configure and the four sweep rows would only mislead
                sweeping = technique in AC_TECHNIQUES
                for field in self._sweep_fields:
                    self._set_field_visible(field, sweeping)

                applied = "Ewe" if technique in POTENTIAL_CONTROLLED else "I"
                if sweeping:
                    step_tip = (
                        f"Initial {applied} held before the sweep, which is "
                        "then run about it"
                    )
                    hold_tip = "How long to hold the initial value before EIS"
                else:
                    step_tip = f"{applied} to apply and hold"
                    hold_tip = f"How long to hold {applied} for"
                self._retip(self.initial_step, step_tip)
                self._retip(self.duration_step, hold_tip)
                self.run_btn.setText(
                    "Run EIS" if sweeping else f"Run {technique}"
                )
                self._update_estimate()

            def _update_estimate(self, *_):
                """Say how long the settings as they stand would take."""
                technique = self.technique.currentText()
                try:
                    seconds = estimate_scan_seconds(
                        technique,
                        self.duration_step.value(),
                        self.max_freq.value(),
                        self.min_freq.value(),
                        self.ppd.value(),
                    )
                except Exception:
                    seconds = None
                if technique in DC_TECHNIQUES:
                    self.estimate_label.setText(
                        f"~{format_duration(seconds)} to run"
                    )
                    return
                if seconds is None:
                    self.estimate_label.setText("Scan time: set the frequencies")
                    return
                text = f"~{format_duration(seconds)} / scan"
                hold = self.duration_step.value()
                if hold > 0:
                    text += f" after a {format_duration(hold * 60)} hold"
                self.estimate_label.setText(text)

            def _retip(self, field, tip):
                """Change a row's explanation on both halves of the row."""
                field.setToolTip(tip)
                label = self._form.labelForField(field)
                if label is not None:
                    label.setToolTip(tip)

            def _abort_if_needed(self):
                if self._abort_callback:
                    self._abort_callback()

            def connect_instrument(self):
                self._abort_if_needed()
                try:
                    instrument.connect()
                    self.monitor_timer.start(2000)
                    self._set_connected(True)
                    self.status_label.setText("Status: Connected")
                    _control_log.info(
                        "Biologic %s connected on %s",
                        instrument._model, instrument._port
                    )
                except Exception as e:
                    self.status_label.setText(f"Status: Error — {e}")
                    _control_log.error("Biologic connect failed: %s", e)

            def disconnect_instrument(self):
                self._abort_if_needed()
                try:
                    self.timer.stop()
                    self.monitor_timer.stop()
                    for worker in (self._worker, self._monitor_worker):
                        if worker and worker.isRunning():
                            worker.wait(2000)
                    instrument.disconnect()
                    self._set_running(False)
                    self._set_connected(False)
                    self.status_label.setText("Status: Disconnected")
                    self.ewe_label.setText("Ewe: —    I: —")
                    _control_log.info("Biologic disconnected")
                except Exception as e:
                    self.status_label.setText(f"Status: Error — {e}")

            def _set_running(self, running):
                self._running = running
                self._final_poll = False
                self.run_btn.setEnabled(not running)
                self.technique.setEnabled(not running)

            def run_eis(self):
                self._abort_if_needed()
                technique = self.technique.currentText()
                sweeping = technique in AC_TECHNIQUES
                try:
                    if sweeping and self.min_freq.value() >= self.max_freq.value():
                        raise ValueError(
                            "Min frequency must be less than max frequency"
                        )
                    if not instrument.connected:
                        instrument.connect()
                    if not self.monitor_timer.isActive():
                        self.monitor_timer.start(2000)
                    instrument.set_parameters(
                        self.record_time.value(),
                        self.initial_step.value(),
                        self.duration_step.value(),
                        self.max_freq.value(),
                        self.min_freq.value(),
                        self.amplitude.value(),
                        self.ppd.value(),
                        technique,
                        lambda: True,  # Skip OCV wait, begin measuring at once
                        i_range=I_RANGE_CHOICES[self.i_range.currentText()],
                        bandwidth=BANDWIDTH_CHOICES[self.bandwidth.currentText()],
                    )
                    instrument.start()
                    self._z_re, self._z_im = [], []
                    self._dc_times, self._dc_current = [], []
                    self._started_at = time.monotonic()
                    self.live_plot.clear()
                    self._set_running(True)
                    self.timer.start(1000)
                    self.status_label.setText(f"Status: {technique} running...")
                    if sweeping:
                        _control_log.info(
                            "Biologic %s started: %.4g–%.4g Hz, amplitude %.4g, "
                            "hold %.1f min, I range %s, bandwidth %s",
                            technique, self.max_freq.value(),
                            self.min_freq.value(), self.amplitude.value(),
                            self.duration_step.value(),
                            self.i_range.currentText(),
                            self.bandwidth.currentText(),
                        )
                    else:
                        _control_log.info(
                            "Biologic %s started: applying %.4g for %.1f min, "
                            "I range %s, bandwidth %s",
                            technique, self.initial_step.value(),
                            self.duration_step.value(),
                            self.i_range.currentText(),
                            self.bandwidth.currentText(),
                        )
                except Exception as e:
                    self.status_label.setText(f"Status: Error — {e}")
                    _control_log.error("Biologic %s start failed: %s", technique, e)

            def stop_eis(self):
                self._abort_if_needed()
                try:
                    self.timer.stop()
                    if self._worker and self._worker.isRunning():
                        self._worker.wait(2000)
                    if instrument.connected:
                        instrument.stop_measurement()
                    self._set_running(False)
                    self.status_label.setText("Status: Stopped")
                    _control_log.info("Biologic measurement stopped")
                except Exception as e:
                    self.status_label.setText(f"Status: Error — {e}")

            def update_data(self):
                if not instrument.connected or not self._running:
                    return
                if self._worker and self._worker.isRunning():
                    return
                self._worker = Worker()
                self._worker.result.connect(self._on_result)
                self._worker.error.connect(self._on_error)
                self._worker.start()

            def update_monitor(self):
                if not instrument.connected:
                    return
                if self._monitor_worker and self._monitor_worker.isRunning():
                    return
                self._monitor_worker = MonitorWorker()
                self._monitor_worker.result.connect(self._on_monitor)
                self._monitor_worker.start()

            def _on_monitor(self, ewe, i):
                self.ewe_label.setText(f"Ewe: {ewe:.4f} V    I: {i:.4e} A")

            def _on_result(self, rows, ewe):
                technique = self.technique.currentText()
                sweeping = technique in AC_TECHNIQUES
                if rows:
                    for row in rows:
                        if sweeping:
                            self._z_re.append(row[1])
                            self._z_im.append(row[2])
                        else:
                            # The instrument records every `record_time`, so
                            # counting points gives the time each was taken.
                            # It is the live view only; the recorded file is
                            # stamped by the recorder itself.
                            self._dc_times.append(
                                len(self._dc_times) * self.record_time.value()
                            )
                            self._dc_current.append(row[6])
                        self.data_recorded.emit(row)
                    try:
                        if sweeping:
                            self.live_plot.set_xy(self._z_re, self._z_im)
                            self.live_plot.set_labels("Z_re (Ω)", "-Z_im (Ω)")
                        else:
                            self.live_plot.set_xy(self._dc_times, self._dc_current)
                            self.live_plot.set_labels("Time (s)", "I (A)")
                    except Exception:
                        pass
                    self.status_label.setText(
                        f"Status: {technique} running... {self._point_count()} points"
                    )
                if instrument.finished:
                    # Poll once more after channel stops to collect buffered data
                    if self._final_poll:
                        self.timer.stop()
                        self._set_running(False)
                        points = self._point_count()
                        self.status_label.setText(
                            f"Status: {technique} complete ({points} points)"
                        )
                        # What it really took, which is what to set
                        # SWEEP_POINT_OVERHEAD_S from if the estimate is off
                        if self._started_at is None:
                            _control_log.info("Biologic %s complete", technique)
                        else:
                            elapsed = time.monotonic() - self._started_at
                            _control_log.info(
                                "Biologic %s complete: %s for %d points, "
                                "the hold included",
                                technique, format_duration(elapsed), points,
                            )
                            self._started_at = None
                    else:
                        self._final_poll = True

            def _point_count(self):
                """Get how many points the running technique has returned."""
                if self.technique.currentText() in AC_TECHNIQUES:
                    return len(self._z_re)
                return len(self._dc_current)

            def _on_error(self, e):
                self.timer.stop()
                self._set_running(False)
                self.status_label.setText(f"Status: Error — {e}")
                _control_log.error("Biologic data error: %s", e)

        return BiologicPanel()


PEIS_DICT = {
    "initial_voltage_step": 0,
    "duration_step": 5.0,
    "vs_initial": False,
    "initial_frequency": 100.0e3,
    "final_frequency": 1.0,
    "logarithmic_spacing": True,
    "amplitude_voltage": 0.01,
    "frequency_number": 51,
    "average_n_times": 1,
    "wait_for_steady": 1.0,
    "drift_correction": False,
    "record_every_dt": 0.1,
    "record_every_di": 0.1,
    "i_range": "KBIO_IRANGE_AUTO",
    "e_range": "KBIO_ERANGE_2_5",
    "bandwidth": "KBIO_BW_5",
}

SPEIS_DICT = {
    "initial_voltage_step": 0.0,
    "duration_step": 10.0,
    "final_voltage_step": 0.1,
    "vs_initial": False,
    "step_number": 10,
    "initial_frequency": 100.0e3,
    "final_frequency": 1.0,
    "logarithmic_spacing": True,
    "amplitude_voltage": 0.01,
    "frequency_number": 51,
    "average_n_times": 1,
    "wait_for_steady": 1.0,
    "drift_correction": False,
    "record_every_dt": 0.1,
    "record_every_di": 0.1,
    "i_range": "KBIO_IRANGE_AUTO",
    "e_range": "KBIO_ERANGE_2_5",
    "bandwidth": "KBIO_BW_5",
}

GEIS_DICT = {
    "initial_current_step": 0.0,
    "duration_step": 5.0,
    "vs_initial": False,
    "initial_frequency": 100.0e3,
    "final_frequency": 1.0,
    "logarithmic_spacing": True,
    "amplitude_current": 50.0e-3,
    "frequency_number": 51,
    "average_n_times": 1,
    "wait_for_steady": 1.0,
    "drift_correction": False,
    "record_every_dt": 0.1,
    "record_every_de": 0.1,
    "i_range": "KBIO_IRANGE_1mA",
    "e_range": "KBIO_ERANGE_AUTO",
    "bandwidth": "KBIO_BW_5",
}

SGEIS_DICT = {
    "initial_current_step": 0.0,
    "duration_step": 10.0,
    "final_current_step": 0.1,
    "vs_initial": False,
    "step_number": 10,
    "initial_frequency": 100.0e3,
    "final_frequency": 1.0,
    "logarithmic_spacing": True,
    "amplitude_current": 0.01,
    "frequency_number": 51,
    "average_n_times": 1,
    "wait_for_steady": 1.0,
    "drift_correction": False,
    "record_every_dt": 0.1,
    "record_every_de": 0.1,
    "i_range": "KBIO_IRANGE_1mA",
    "e_range": "KBIO_ERANGE_AUTO",
    "bandwidth": "KBIO_BW_5",
}

CA_DICT = {
    "voltage_step": [0.0],
    "duration_step": [5.0],
    "vs_initial": False,
    "n_cycles": 0,
    "record_every_dt": 0.1,
    "record_every_di": 5.0e-6,
    "i_range": "KBIO_IRANGE_AUTO",
    "e_range": "KBIO_ERANGE_2_5",
    "bandwidth": "KBIO_BW_8",
}

CP_DICT = {
    "current_step": [0.0],
    "duration_step": [5.0],
    "vs_initial": False,
    "n_cycles": 0,
    "record_every_dt": 0.1,
    "record_every_de": 0.001,
    "i_range": "KBIO_IRANGE_AUTO",
    "e_range": "KBIO_ERANGE_2_5",
    "bandwidth": "KBIO_BW_8",
}

#: Fixed cost per frequency point, in seconds: the instrument settling and
#: the data coming back, neither of which scales with the frequency. It
#: dominates the high-frequency end of a sweep, where a period is microseconds
#: and the point still takes a moment. Measured against a real sweep it would
#: be exact; until then it is an educated figure, and a sweep that is mostly
#: high-frequency points is where it matters. :meth:`control_widget` logs the
#: measured time of every sweep it runs, which is what to set this from.
SWEEP_POINT_OVERHEAD_S: float = 0.3


def sweep_frequencies(
    maximum_frequency: float, minimum_frequency: float, points_per_decade: int
) -> List[float]:
    """Get the frequencies a sweep visits, highest first.

    Spaced as :meth:`Biologic._initialize_eis` asks the instrument for them.

    Args:
        maximum_frequency: frequency the sweep starts at, in Hz.
        minimum_frequency: frequency it ends at, in Hz.
        points_per_decade: points per decade of frequency.

    Returns:
        List of frequencies in Hz, or empty if the arguments make no sweep.
    """
    if not (maximum_frequency > 0 and minimum_frequency > 0):
        return []
    if minimum_frequency >= maximum_frequency or points_per_decade <= 0:
        return []
    decades = np.log10(maximum_frequency) - np.log10(minimum_frequency)
    count = round(decades * points_per_decade) + 1
    return list(np.logspace(
        np.log10(maximum_frequency), np.log10(minimum_frequency), count
    ))


def estimate_scan_seconds(
    technique: str,
    duration_step: float,
    maximum_frequency: float = 0.0,
    minimum_frequency: float = 0.0,
    points_per_decade: int = 0,
) -> Optional[float]:
    """Estimate how long one run of a technique takes.

    A sweep spends, at each frequency, the periods it waits to settle plus the
    periods it averages over, so the low-frequency end costs far more than the
    high. A fixed cost per point, :data:`SWEEP_POINT_OVERHEAD_S`, covers what
    does not scale with frequency. SPEIS and SGEIS repeat the sweep once per
    step, which is counted. The initial hold is not: it is reported beside
    this rather than folded into it.

    CA and CP have no sweep, so their time is the hold itself.

    Args:
        technique: one of :data:`TECHNIQUES`.
        duration_step: hold in minutes, which for `CA` and `CP` is the whole
            measurement.
        maximum_frequency: frequency a sweep starts at, in Hz.
        minimum_frequency: frequency it ends at, in Hz.
        points_per_decade: points per decade of frequency.

    Returns:
        Seconds for one scan, or None if the arguments do not describe one.
    """
    technique = technique.upper()
    if technique in DC_TECHNIQUES:
        return max(duration_step, 0.0) * 60
    if technique not in AC_TECHNIQUES:
        return None
    frequencies = sweep_frequencies(
        maximum_frequency, minimum_frequency, points_per_decade
    )
    if not frequencies:
        return None
    technique_dict = globals()[technique + "_DICT"]
    periods = (
        technique_dict.get("wait_for_steady", 1.0)
        + technique_dict.get("average_n_times", 1)
    )
    seconds = sum(periods / f + SWEEP_POINT_OVERHEAD_S for f in frequencies)
    # A staircase technique runs the whole sweep at each step
    steps = technique_dict.get("step_number", 0)
    return seconds * max(steps, 1)


def format_duration(seconds: Optional[float]) -> str:
    """Write a number of seconds the way a user would say it.

    Args:
        seconds: a duration, or None if it is not known.

    Returns:
        Text such as `45s`, `1m06s` or `2h14m`, or `—` for None.
    """
    if seconds is None or seconds != seconds or seconds < 0:
        return "—"
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


_RANGE_UNITS = {"pA": 1e-12, "nA": 1e-9, "uA": 1e-6, "mA": 1e-3, "A": 1.0}


def _range_limit(range_name: str) -> Optional[float]:
    """Convert a range name, e.g. `KBIO_IRANGE_1mA` or `KBIO_ERANGE_2_5`, to its
    full-scale value in A or V. Returns None for auto or unrecognized ranges."""
    match = re.fullmatch(r"KBIO_IRANGE_(\d+)(pA|nA|uA|mA|A)", range_name)
    if match:
        return int(match.group(1)) * _RANGE_UNITS[match.group(2)]
    match = re.fullmatch(r"KBIO_ERANGE_(\d+(?:_\d+)?)", range_name)
    if match:
        return float(match.group(1).replace("_", "."))
    return None


def eis_value_errors(
    technique: str,
    initial_step: float,
    amplitude: float,
    i_range: Optional[str] = None,
) -> dict:
    """Check an applied value, and an EIS amplitude, against their range.

    Args:
        technique: one of :data:`TECHNIQUES`.
        initial_step: applied potential (V) or current (A). For `CA` and `CP`
            this is the value held rather than a bias beneath a sweep.
        amplitude: EIS amplitude in V or A, depending on technique. Ignored
            for `CA` and `CP`, which have no amplitude.
        i_range: current range in use, as a key or a value of
            :data:`I_RANGE_CHOICES`. Defaults to the technique's own.

    Returns:
        Dict mapping `initial_step` and/or `amplitude` to an error message. Empty if
        both values are valid.
    """
    technique = technique.upper()
    technique_dict = globals()[technique + "_DICT"]
    if technique in POTENTIAL_CONTROLLED:
        quantity, unit = "potential", "V"
        limit = _range_limit(technique_dict["e_range"])
    else:
        quantity, unit = "current", "A"
        chosen = I_RANGE_CHOICES.get(i_range, i_range) or technique_dict["i_range"]
        limit = _range_limit(chosen)

    errors = {}
    if technique in DC_TECHNIQUES:
        # No sweep, so no amplitude to check, and the applied value is the
        # whole of what the technique does
        if limit is not None and abs(initial_step) > limit:
            errors["initial_step"] = (
                f"{technique} {quantity} {initial_step:g} {unit} is outside the "
                f"±{limit:g} {unit} {quantity} range"
            )
        return errors
    if amplitude <= 0:
        errors["amplitude"] = f"{technique} amplitude must be greater than 0 {unit}"
    elif limit is not None and amplitude > limit:
        errors["amplitude"] = (
            f"{technique} amplitude {amplitude:g} {unit} exceeds the "
            f"{limit:g} {unit} {quantity} range"
        )
    if limit is not None and abs(initial_step) > limit:
        errors["initial_step"] = (
            f"{technique} initial {quantity} {initial_step:g} {unit} is outside the "
            f"±{limit:g} {unit} {quantity} range"
        )
    return errors
