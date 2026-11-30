"""Classes for adding table of parameters as a tab in station GUIs."""

from typing import Callable, Dict, List, Optional, Sequence, Tuple

import pandas as pd

from pymeasure.display.Qt import QtCore, QtGui, QtWidgets
from pymeasure.display.widgets import TabWidget


class FileLineEdit(QtWidgets.QLineEdit):
    """Widget for browsing and selecting file of experimental parameters."""

    def __init__(self, table_model, parent=None, parameters_dir: str = ""):
        """Create line edit widget with completer and file browser."""
        super().__init__(parent)

        self.parameters_dir = parameters_dir
        self.table_model = table_model

        completer = QtWidgets.QCompleter(self)
        completer.setCompletionMode(
            QtWidgets.QCompleter.CompletionMode.PopupCompletion)

        model = QtGui.QFileSystemModel(completer)
        model.setRootPath(model.myComputer())
        model.setFilter(QtCore.QDir.Filter.Files |
                        QtCore.QDir.Filter.Dirs |
                        QtCore.QDir.Filter.Drives |
                        QtCore.QDir.Filter.NoDotAndDotDot |
                        QtCore.QDir.Filter.AllDirs)
        completer.setModel(model)

        self.setCompleter(completer)

        browse_action = QtGui.QAction(self)
        browse_action.setIcon(self.style().standardIcon(
            getattr(QtWidgets.QStyle.StandardPixmap, 'SP_DialogOpenButton'))
        )
        browse_action.triggered.connect(self.browse_triggered)

        self.addAction(
            browse_action, QtWidgets.QLineEdit.ActionPosition.TrailingPosition
        )

    def _get_starting_directory(self):
        """Get current directory if set, otherwise use parameters_dir or root."""
        current_text = self.text()
        if current_text != '' and QtCore.QDir(current_text).exists():
            return current_text
        elif self.parameters_dir and QtCore.QDir(self.parameters_dir).exists():
            return self.parameters_dir
        else:
            return '/'

    def browse_triggered(self):
        """Open dialog for file selection."""
        filename, ext = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "/path/to/parameters.csv",
            self._get_starting_directory(),
            "csv File(*.csv)"
        )
        if ".csv" in filename:
            self.setText(filename)
            self.table_model().update_data(filename)


# TODO: Replace boolean column values with checkbox
class TableModel(QtCore.QAbstractTableModel):
    """Provides a model for displaying and editing table content.

    Required methods to overwrite from QAbstractTableModel are
    * rowCount
    * columnCount
    * data
    * headerData
    * setData
    * flags
    """

    def __init__(
            self,
            df: Optional[pd.DataFrame] = None,
            float_digits: int = 1,
            row_validator: Optional[Callable[[Dict[str, str]], Dict[str, str]]] = None,
            column_tooltips: Optional[Dict[str, str]] = None,
            parent=None,
    ) -> None:
        """Set initial view.

        Args:
            row_validator: optional function taking a row as {column label: cell
                text} and returning {column label: error message} for invalid cells.
                Invalid cells are shown in red with a trailing `!`.
            column_tooltips: optional {column label: explanation}, shown on
                hover over that column's heading. For a column whose effect is
                not plain from its heading, such as one holding a setting
                whose cost is a trade-off.
        """
        self.df: pd.DataFrame
        if df is None:
            self.df = pd.DataFrame(data=[0], columns=['None'])
        else:
            self.df = df
        self.float_digits: int = float_digits
        self.row_validator = row_validator
        self.column_tooltips: Dict[str, str] = column_tooltips or {}
        self.errors: Dict[Tuple[int, int], str] = {}  # (row, column): message
        super().__init__(parent)
        self.validate()

    def validate(self) -> None:
        """Recheck all rows with `row_validator` and store invalid cells."""
        self.errors = {}
        if self.row_validator is None:
            return
        columns = list(self.df.columns)
        for row_index in range(self.df.shape[0]):
            row = {
                column: "" if pd.isna(value) else str(value)
                for column, value in zip(columns, self.df.iloc[row_index])
            }
            for column, message in self.row_validator(row).items():
                if column in columns:
                    self.errors[(row_index, columns.index(column))] = message

    def row_errors(self) -> Dict[int, List[str]]:
        """Get error messages grouped by 0-based row index."""
        grouped: Dict[int, List[str]] = {}
        for (row_index, _), message in sorted(self.errors.items()):
            grouped.setdefault(row_index, []).append(message)
        return grouped

    def rowCount(self, parent=None) -> int:
        """Return number of rows in .csv file."""
        return self.df.shape[0]

    def columnCount(self, parent=None) -> int:
        """Return number of columns in .csv file."""
        return self.df.shape[1]

    def data(self, index, role=QtCore.Qt.ItemDataRole.DisplayRole) -> Optional[str]:
        """Display table content."""
        if not index.isValid():
            return None
        error = self.errors.get((index.row(), index.column()))
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            value = self.df.iloc[index.row(), index.column()]
            if isinstance(value, float):
                text = f"{value:.{self.float_digits:d}g}"
            else:
                text = str(value)
            return f"{text} !" if error else text
        if error and role == QtCore.Qt.ItemDataRole.ForegroundRole:
            return QtGui.QBrush(QtGui.QColor("red"))
        if error and role == QtCore.Qt.ItemDataRole.ToolTipRole:
            return error
        return None

    def headerData(self, section, orientation, role) -> Optional[str]:
        """Set header content, and what a column means on hover."""
        if orientation != QtCore.Qt.Orientation.Horizontal:
            return None
        if section >= len(self.df.columns):
            return None
        label = str(self.df.columns[section])
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return label
        if role == QtCore.Qt.ItemDataRole.ToolTipRole:
            return self.column_tooltips.get(label)
        return None

    def setData(self, index, value, role) -> bool:
        """Update cell contents. Called each time a cell is edited."""
        if index.isValid() and role == QtCore.Qt.ItemDataRole.EditRole:
            self.df.iloc[index.row(), index.column()] = value
            self.validate()
            # Other cells in the row may change validity, e.g. switching technique
            self.dataChanged.emit(
                self.index(index.row(), 0),
                self.index(index.row(), self.columnCount() - 1),
            )
            return True
        return False

    def flags(self, index):
        """Allow user editing cell content."""
        if index.isValid():
            return QtCore.Qt.ItemFlag.ItemIsEditable | super().flags(index)

    def export_df(self) -> pd.DataFrame:
        """Return parameters table dataframe."""
        return self.df

    def update_data(self, path) -> None:
        """Update data upon selecting new parameters file."""
        new_df = pd.read_csv(path, dtype=str)
        if new_df.shape[1] == self.df.shape[1]:
            new_df = pd.DataFrame(new_df.values, columns=self.df.columns)
        elif set(new_df.columns) <= set(self.df.columns):
            # Older file missing newer columns: match by header, leave rest blank
            new_df = new_df.reindex(columns=self.df.columns, fill_value="")
        else:
            raise ValueError(
                f"Parameters file has {new_df.shape[1]} columns, expected "
                f"{self.df.shape[1]}: {list(self.df.columns)}"
            )
        self.beginResetModel()
        self.df = new_df
        self.validate()
        self.endResetModel()

    def append_row(self):
        # row_position = self.rowCount()
        # self.insertRow(row_position)
        if self.rowCount() == 0:
            last_row = pd.DataFrame([("",)*self.columnCount()], columns=self.df.columns)
        else:
            last_row = pd.DataFrame(self.df.iloc[[-1]])
        self.beginResetModel()
        self.df = pd.concat((self.df, last_row), ignore_index=True)
        self.validate()
        self.endResetModel()

    def remove_row(self):
        # row_position = self.rowCount()
        # self.removeRow(row_position)
        if self.rowCount() != 0:
            self.beginResetModel()
            self.df = self.df.drop([self.rowCount() - 1])
            self.validate()
            self.endResetModel()

class ComboBoxDelegate(QtWidgets.QStyledItemDelegate):
    def __init__(self, items, parent=None):
        super().__init__(parent)
        self.items = items  # list of strings for this column

    def createEditor(self, parent, option, index):
        combo = QtWidgets.QComboBox(parent)
        combo.addItems(self.items)
        return combo

    def setEditorData(self, editor, index):
        value = index.data()
        if value in self.items:
            editor.setCurrentText(value)

    def setModelData(self, editor, model, index):
        from pymeasure.display.Qt import QtCore
        model.setData(index, editor.currentText(), QtCore.Qt.EditRole)

class ParameterTable(QtWidgets.QTableView):
    """Table format view of experiment parameters."""

    def __init__(
        self,
        table_columns: List[str],
        float_digits: int = 1,
        combo_columns: Dict[int, List[str]] = None,  # {col_index: [choices]}
        row_validator: Optional[Callable[[Dict[str, str]], Dict[str, str]]] = None,
        column_tooltips: Optional[Dict[str, str]] = None,
        parent=None
    ) -> None:
        """Connect to view model and configure basic appearance.

        Args:
           float_digits (int): float-point resolution in table
           row_validator: optional row check, see :class:`TableModel`
           column_tooltips: optional {column label: explanation}, see
               :class:`TableModel`
           parent: parent class
        """
        super().__init__(parent)
        df = pd.DataFrame(columns=table_columns)
        model = TableModel(
            df=df,
            float_digits=float_digits,
            row_validator=row_validator,
            column_tooltips=column_tooltips,
        )
        self.setModel(model)
        if combo_columns:
            for col, items in combo_columns.items():
                delegate = ComboBoxDelegate(items, self)
                self.setItemDelegateForColumn(col, delegate)
        self.horizontalHeader().setStyleSheet("font: bold;")
        self.horizontalHeader().setMinimumHeight(50)
        self.horizontalHeader().setDefaultAlignment(
            QtCore.Qt.AlignCenter | QtCore.Qt.Alignment(QtCore.Qt.TextWordWrap)
        )
        self.horizontalHeader().setSectionResizeMode(
            QtWidgets.QHeaderView.ResizeMode.Interactive
        )

        self.setup_context_menu()

    def export_action(self):
        """Save table to .csv file."""
        df = self.model().export_df()
        if df is not None:
            filename_and_ext = QtWidgets.QFileDialog.getSaveFileName(
                self,
                "Save File",
                "",
                "CSV file (*.csv)",
            )
            filename = filename_and_ext[0]
            if filename:
                if '.csv' not in filename:
                    filename += '.csv'
                df.to_csv(filename, index=False)

    def copy_action(self):
        """Copy table to clipboard."""
        df = self.model().export_df()
        if df is not None:
            df.to_clipboard()

    def add_row_action(self):
        """Append row to table."""
        self.model().append_row()

    def del_row_action(self):
        """Remove last row from table."""
        self.model().remove_row()

    def setup_context_menu(self):
        """Set up context menu for copying and saving table."""
        self.setContextMenuPolicy(
            QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self.context_menu)
        self.copy = QtGui.QAction("Copy parameters table", self)
        self.copy.triggered.connect(self.copy_action)
        self.export = QtGui.QAction("Save parameters", self)
        self.export.triggered.connect(self.export_action)
        self.add_row = QtGui.QAction("Add row", self)
        self.add_row.triggered.connect(self.add_row_action)
        self.del_row = QtGui.QAction("Delete row", self)
        self.del_row.triggered.connect(self.del_row_action)

    def context_menu(self, point):
        """Create context menu."""
        menu = QtWidgets.QMenu(self)
        menu.addAction(self.copy)
        menu.addAction(self.export)
        menu.addAction(self.add_row)
        menu.addAction(self.del_row)
        menu.exec(self.mapToGlobal(point))


class ParameterTableWidget(TabWidget, QtWidgets.QWidget):
    """Widget to display experiment parameters in a tabular format."""

    def __init__(
            self,
            name: str,
            table_columns: Sequence[str],
            float_digits: int = 1,
            combo_columns: List[int] = None,
            parameters_dir: str = "",
            row_validator: Optional[Callable[[Dict[str, str]], Dict[str, str]]] = None,
            column_tooltips: Optional[Dict[str, str]] = None,
            parent=None
    ) -> None:
        """Initialize UI and layout.

        Args:
            name: name of tab widget
            table_columns: string labels of column headers
            float_digits: float-point resolution in table
            parent: parent class
        """
        super().__init__(name, parent)
        self.float_digits = float_digits
        self.parameters_dir = parameters_dir
        self.row_validator = row_validator
        self.column_tooltips = column_tooltips
        self._setup_ui(table_columns, combo_columns)
        self._layout()

    def _setup_ui(self, table_columns, combo_columns):
        self.parameters_file_label = QtWidgets.QLabel(self)
        self.parameters_file_label.setText('Load Parameters:')

        self.table = ParameterTable(
            table_columns,
            float_digits=self.float_digits,
            combo_columns=combo_columns,
            row_validator=self.row_validator,
            column_tooltips=self.column_tooltips,
            parent=self,
        )

        self.parameters_file = FileLineEdit(self.table.model, self, parameters_dir=self.parameters_dir)

    def _layout(self):
        vbox = QtWidgets.QVBoxLayout(self)
        vbox.setSpacing(0)

        hbox = QtWidgets.QHBoxLayout()
        hbox.setSpacing(10)
        hbox.setContentsMargins(-1, 6, -1, 6)
        hbox.addWidget(self.parameters_file_label)
        hbox.addWidget(self.parameters_file)

        vbox.addLayout(hbox)
        vbox.addWidget(self.table)
        self.setLayout(vbox)

    def preview_widget(self, parent=None):
        """Return a widget suitable for preview during loading."""
        return ParameterTableWidget("Table preview",
                                    ["Preview", "Preview", "Preview"],
                                    float_digits=self.float_digits,
                                    parent=None,
                                    )