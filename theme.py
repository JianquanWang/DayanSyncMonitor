"""Application theme; data-series and tactile intensity encodings stay independent."""
from __future__ import annotations

from string import Template

from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import QApplication

THEME_NAME = '暖白琥珀'
THEME = {
    'window': '#FAF7F1', 'surface': '#FFFFFF', 'input': '#FFFFFF',
    'text': '#33291F', 'muted': '#71604D', 'accent': '#9B5C00',
    'on_accent': '#FFFFFF', 'accent_hover': '#824D00', 'accent_pressed': '#6A3E00',
    'hover': '#F1E6D5', 'pressed': '#E8D8BE', 'border': '#D8CBB8',
    'alternate': '#F6F0E7', 'disabled': '#EBE5DB', 'disabled_text': '#817465',
    'track': '#DED3C2', 'warning': '#865308', 'danger': '#A52C21', 'success': '#376143',
    'plot_bg': '#282A2B', 'plot_grid': '#414342', 'plot_text': '#F0ECE5',
    'plot_muted': '#C0BCB4', 'plot_border': '#555851',
    'plot_warning': '#F0BC79', 'plot_reference': '#B48B63',
}

STYLE = Template(r'''
QWidget { background: $window; color: $text; font-size: 13px; }
QLabel { background: transparent; }
QLabel#title { font-size: 25px; font-weight: 700; color: $text; }
QLabel#eyebrow { color: $accent; font-size: 11px; font-weight: 700; }
QLabel#subtle { color: $muted; }
QLabel#time, QLabel#timeDisplay { font-size: 21px; font-weight: 600; color: $accent; }
QWidget#videoCanvas { background: $plot_bg; border: 1px solid $plot_border; }
QFrame#panel, QGroupBox { background: $surface; border: 1px solid $border; border-radius: 7px; }
QGroupBox { margin-top: 13px; padding: 12px 8px 8px; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: $muted; }
QPushButton, QToolButton { background: $surface; color: $text; border: 1px solid $border;
    border-radius: 5px; padding: 7px 12px; min-height: 22px; }
QPushButton:hover, QToolButton:hover { background: $hover; border-color: $accent; }
QPushButton:pressed, QToolButton:pressed { background: $pressed; }
QPushButton:checked, QToolButton:checked { background: $hover; color: $accent; border-color: $accent; }
QPushButton#danger { color: $danger; }
QPushButton:default, QPushButton#primary { background: $accent; color: $on_accent; border-color: $accent; }
QPushButton:default:hover, QPushButton#primary:hover { background: $accent_hover; }
QPushButton:default:pressed, QPushButton#primary:pressed { background: $accent_pressed; }
QPushButton:disabled, QToolButton:disabled { background: $disabled; color: $disabled_text; border-color: $border; }
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QAbstractSpinBox, QTextEdit, QPlainTextEdit {
    background: $input; color: $text; border: 1px solid $border; border-radius: 4px;
    padding: 5px 7px; min-height: 22px; selection-background-color: $accent; selection-color: $on_accent; }
QLineEdit:focus, QAbstractSpinBox:focus, QComboBox:focus { border-color: $accent; }
QLineEdit:disabled, QAbstractSpinBox:disabled, QComboBox:disabled { background: $disabled; color: $disabled_text; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox QAbstractItemView { background: $surface; color: $text; selection-background-color: $accent; selection-color: $on_accent; }
QTableWidget, QTableView, QTreeView, QListView { background: $surface; color: $text; alternate-background-color: $alternate;
    border: 1px solid $border; gridline-color: $border; selection-background-color: $accent; selection-color: $on_accent; }
QHeaderView::section { background: $hover; color: $muted; border: none; border-right: 1px solid $border;
    border-bottom: 1px solid $border; padding: 7px 8px; }
QTableCornerButton::section { background: $hover; border: none; }
QTabWidget::pane { border: 1px solid $border; background: $surface; }
QTabBar::tab { background: $alternate; color: $muted; padding: 9px 15px; border-bottom: 2px solid transparent; }
QTabBar::tab:selected { background: $surface; color: $accent; border-bottom-color: $accent; }
QSlider::groove:horizontal { height: 5px; background: $track; border-radius: 2px; }
QSlider::sub-page:horizontal { background: $accent; border-radius: 2px; }
QSlider::handle:horizontal { width: 15px; margin: -5px 0; background: $accent; border-radius: 7px; }
QProgressBar { background: $alternate; color: $text; border: 1px solid $border; border-radius: 4px; text-align: center; min-height: 20px; }
QProgressBar::chunk { background: $hover; }
QToolTip { background: $surface; color: $text; border: 1px solid $border; padding: 6px; }
QStatusBar { background: $alternate; color: $muted; }
QMenuBar, QMenu { background: $surface; color: $text; }
QMenu::item:selected { background: $accent; color: $on_accent; }
QCheckBox, QRadioButton { spacing: 6px; background: transparent; }
QCheckBox:disabled, QRadioButton:disabled { color: $disabled_text; }
QSplitter::handle { background: $border; }
QScrollArea, QAbstractScrollArea::corner { background: $window; }
''').substitute(THEME)


def palette() -> QPalette:
    """Supply native controls, dialogs and painter fallbacks with the same colors."""
    result = QPalette()
    roles = {
        'Window': 'window', 'WindowText': 'text', 'Base': 'surface',
        'AlternateBase': 'alternate', 'Text': 'text', 'Button': 'surface',
        'ButtonText': 'text', 'ToolTipBase': 'surface', 'ToolTipText': 'text',
        'BrightText': 'on_accent', 'Highlight': 'accent', 'HighlightedText': 'on_accent',
        'Link': 'accent', 'LinkVisited': 'accent_hover', 'PlaceholderText': 'muted',
        'Light': 'surface', 'Midlight': 'hover', 'Mid': 'border', 'Dark': 'muted',
        'Shadow': 'text',
    }
    for role, token in roles.items():
        result.setColor(getattr(QPalette.ColorRole, role), QColor(THEME[token]))
    if hasattr(QPalette.ColorRole, 'Accent'):
        result.setColor(QPalette.ColorRole.Accent, QColor(THEME['accent']))
    for role in ('WindowText', 'Text', 'ButtonText', 'PlaceholderText'):
        result.setColor(QPalette.ColorGroup.Disabled, getattr(QPalette.ColorRole, role), QColor(THEME['disabled_text']))
    for role in ('Base', 'Button'):
        result.setColor(QPalette.ColorGroup.Disabled, getattr(QPalette.ColorRole, role), QColor(THEME['disabled']))
    return result


def apply_theme(app: QApplication) -> None:
    """Use Fusion on every platform to keep controls and dialogs consistent."""
    app.setStyle('Fusion')
    app.setPalette(palette())
    app.setStyleSheet(STYLE)
