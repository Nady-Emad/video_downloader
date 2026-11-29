"""Download queue tab: one card per download (every playlist track is its own card), with per-card controls
and two global controls (Pause All / Resume All). The cards are thin views; all logic lives in
core/queue_view.py (formatting, counters, allowed actions, quality choices) and core/download_manager.py."""
from __future__ import annotations

from typing import Dict, List, Optional

from PyQt6.QtCore import QSize, Qt, pyqtSignal
from PyQt6.QtGui import QFontMetrics, QPixmap
from PyQt6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLabel, QMenu, QMessageBox, QProgressBar, QPushButton, QScrollArea,
    QSizePolicy, QVBoxLayout, QWidget,
)

from core import queue_view as qv
from core.download_manager import DownloadManager
from core.download_queue import QueueTask, TaskStatus
from gui.i18n import tr
from gui.styles import STATUS_COLORS
from gui.thumbnails import ThumbnailCache

THUMB_W, THUMB_H = 128, 72


class ElidedLabel(QLabel):
    """A label that shows "long title…" instead of forcing the card wider."""

    def __init__(self, text: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._full = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(40)
        self.set_full_text(text)

    def set_full_text(self, text: str) -> None:
        self._full = text or ""
        self.setToolTip(self._full)
        self._elide()

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().resizeEvent(event)
        self._elide()

    def _elide(self) -> None:
        width = max(self.width(), 40)
        super().setText(QFontMetrics(self.font()).elidedText(self._full, Qt.TextElideMode.ElideRight, width))


class QueueCard(QFrame):
    """One download. Layout: thumbnail | title, details, progress | quality, buttons, status."""

    pause_clicked = pyqtSignal(str)
    resume_clicked = pyqtSignal(str)
    retry_clicked = pyqtSignal(str)
    delete_clicked = pyqtSignal(str)
    quality_chosen = pyqtSignal(str, str)         # task id, quality key
    context_requested = pyqtSignal(str, object)   # task id, global position

    def __init__(self, task_id: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.task_id = task_id
        self._thumb_url = ""
        self._quality_signature: tuple = ()
        self.setObjectName("queueCard")
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(lambda pos: self.context_requested.emit(self.task_id, self.mapToGlobal(pos)))

        self.thumb = QLabel()
        self.thumb.setObjectName("cardThumb")
        self.thumb.setFixedSize(QSize(THUMB_W, THUMB_H))
        self.thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.title = ElidedLabel()
        self.title.setObjectName("cardTitle")
        self.meta = ElidedLabel()
        self.meta.setObjectName("cardMeta")
        self.caption = ElidedLabel()
        self.caption.setObjectName("cardMeta")
        self.bar = QProgressBar()
        self.bar.setObjectName("cardBar")
        self.bar.setRange(0, 100)
        self.bar.setTextVisible(False)
        self.percent = QLabel("")
        self.percent.setObjectName("cardMeta")
        self.percent.setMinimumWidth(40)
        self.speed = ElidedLabel()
        self.speed.setObjectName("cardMeta")

        bar_row = QHBoxLayout()
        bar_row.setSpacing(8)
        bar_row.addWidget(self.bar, 1)
        bar_row.addWidget(self.percent)

        centre = QVBoxLayout()
        centre.setSpacing(3)
        for widget in (self.title, self.meta, self.caption):
            centre.addWidget(widget)
        centre.addLayout(bar_row)
        centre.addWidget(self.speed)

        self.quality = QComboBox()
        self.quality.setMinimumWidth(150)
        self.quality.setToolTip(tr("Quality of this video only"))
        self.pause_button = QPushButton(tr("Pause"))
        self.pause_button.setObjectName("cardButton")
        self.resume_button = QPushButton(tr("Resume"))
        self.resume_button.setObjectName("greenPrimary")
        self.retry_button = QPushButton(tr("Retry"))
        self.retry_button.setObjectName("cardButton")
        self.delete_button = QPushButton("✕")
        self.delete_button.setObjectName("cardDanger")
        self.delete_button.setToolTip(tr("Remove from the queue"))
        self.status = QLabel("")
        self.status.setObjectName("cardStatus")
        self.status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        for button in (self.pause_button, self.resume_button, self.retry_button, self.delete_button):
            buttons.addWidget(button)
        right = QVBoxLayout()
        right.setSpacing(6)
        right.addWidget(self.quality)
        right.addLayout(buttons)
        right.addWidget(self.status)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(14)
        layout.addWidget(self.thumb)
        layout.addLayout(centre, 1)
        layout.addLayout(right)

        self.pause_button.clicked.connect(lambda: self.pause_clicked.emit(self.task_id))
        self.resume_button.clicked.connect(lambda: self.resume_clicked.emit(self.task_id))
        self.retry_button.clicked.connect(lambda: self.retry_clicked.emit(self.task_id))
        self.delete_button.clicked.connect(lambda: self.delete_clicked.emit(self.task_id))
        self.quality.activated.connect(self._on_quality_activated)

    # ------------------------------------------------------------------ updates
    def _on_quality_activated(self, _index: int) -> None:
        key = self.quality.currentData()
        if key:
            self.quality_chosen.emit(self.task_id, str(key))

    def apply(self, task: QueueTask, is_running: bool, thumbs: Optional[ThumbnailCache]) -> None:
        """Bring the card in line with the task. Cheap enough to call for every progress update."""
        self.title.set_full_text(task.title or task.url)
        self.meta.set_full_text(qv.info_line(task))
        caption = qv.playlist_caption(task)
        self.caption.set_full_text(caption)
        self.caption.setVisible(bool(caption))

        percent, details = qv.progress_text(task)
        indeterminate = task.status in TaskStatus.ACTIVE and percent is None
        self.bar.setRange(0, 0 if indeterminate else 100)       # busy bar instead of an invented percentage
        if not indeterminate:
            self.bar.setValue(int(percent or 0))
        self.percent.setText(f"{percent:.0f}%" if percent is not None else "")
        self.speed.set_full_text(details)
        self.speed.setVisible(bool(details))

        label = tr(qv.status_label(task))
        if task.error and task.status in (TaskStatus.FAILED, TaskStatus.INTERRUPTED):
            self.status.setToolTip(task.error)
        else:
            self.status.setToolTip("")
        self.status.setText(label)
        color = STATUS_COLORS.get(task.status)
        self.status.setStyleSheet(f"color: {color};" if color else "")

        actions = qv.allowed_actions(task, is_running)
        self.pause_button.setVisible(actions["pause"])
        self.resume_button.setVisible(actions["resume"])
        self.retry_button.setVisible(actions["retry"])
        self.quality.setEnabled(actions["quality"])
        self._fill_quality(task)
        self._apply_thumbnail(task, thumbs)

    def _fill_quality(self, task: QueueTask) -> None:
        options = qv.quality_options(task)
        signature = (tuple(options), task.quality.key)
        if signature == self._quality_signature:
            return
        self._quality_signature = signature
        self.quality.blockSignals(True)
        self.quality.clear()
        for label, key in options:
            self.quality.addItem(tr(label), key)
        index = self.quality.findData(task.quality.key)
        self.quality.setCurrentIndex(max(index, 0))
        self.quality.blockSignals(False)

    def _apply_thumbnail(self, task: QueueTask, thumbs: Optional[ThumbnailCache], force: bool = False) -> None:
        if thumbs is None or not task.thumbnail:
            return
        if task.thumbnail == self._thumb_url and not force:
            return
        pixmap: Optional[QPixmap] = thumbs.pixmap(task.thumbnail, THUMB_W, THUMB_H, 10)
        if pixmap is not None:
            self.thumb.setPixmap(pixmap)
            self._thumb_url = task.thumbnail

    def thumbnail_ready(self, url: str, task: Optional[QueueTask], thumbs: Optional[ThumbnailCache]) -> None:
        if task is not None and task.thumbnail == url:
            self._apply_thumbnail(task, thumbs, force=True)


class QueueWidget(QWidget):
    def __init__(self, manager: DownloadManager, thumbs: Optional[ThumbnailCache] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.thumbs = thumbs
        self.manager = manager
        self._cards: Dict[str, QueueCard] = {}
        self._order: List[str] = []

        # ---- header: global controls + counters
        self.pause_all_button = QPushButton(tr("Pause All"))
        self.pause_all_button.setObjectName("cardButton")
        self.resume_all_button = QPushButton(tr("Resume All"))
        self.resume_all_button.setObjectName("greenPrimary")
        self.retry_failed_button = QPushButton(tr("Retry Failed"))
        self.retry_failed_button.setObjectName("cardButton")
        self.clear_button = QPushButton(tr("Clear Completed"))
        self.clear_button.setObjectName("cardButton")
        self.state_label = QLabel("")
        self.state_label.setObjectName("cardMeta")

        controls = QHBoxLayout()
        for button in (self.pause_all_button, self.resume_all_button, self.retry_failed_button, self.clear_button):
            controls.addWidget(button)
        controls.addStretch(1)
        controls.addWidget(self.state_label)

        self._chips: Dict[str, QLabel] = {}
        chips = QHBoxLayout()
        for key, text in (("total", "Total"), ("downloading", "Downloading"), ("waiting", "Waiting"),
                          ("paused", "Paused"), ("completed", "Completed"), ("failed", "Failed")):
            chip = QLabel("")
            chip.setObjectName("chip")
            self._chips[key] = chip
            chips.addWidget(chip)
        chips.addStretch(1)
        self._chip_names = {"total": "Total", "downloading": "Downloading", "waiting": "Waiting",
                            "paused": "Paused", "completed": "Completed", "failed": "Failed"}

        # ---- list of cards
        self.empty_label = QLabel(tr("The queue is empty.\nAdd a download from the Downloader tab."))
        self.empty_label.setObjectName("emptyHint")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.holder = QWidget()
        self.holder.setObjectName("queueHolder")
        self.cards_layout = QVBoxLayout(self.holder)
        self.cards_layout.setContentsMargins(0, 0, 6, 0)
        self.cards_layout.setSpacing(8)
        self.cards_layout.addStretch(1)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("queueScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(self.holder)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addLayout(controls)
        layout.addLayout(chips)
        layout.addWidget(self.scroll, 1)
        layout.addWidget(self.empty_label, 1)

        self.pause_all_button.clicked.connect(self.manager.pause_all)
        self.resume_all_button.clicked.connect(self.manager.resume_all)
        self.retry_failed_button.clicked.connect(self._retry_failed)
        self.clear_button.clicked.connect(self.manager.clear_completed)

        if self.thumbs is not None:
            self.thumbs.ready.connect(self._on_thumbnail_ready)
        self.manager.queue_changed.connect(self.refresh)
        self.manager.task_updated.connect(self.update_task)
        self.manager.queue_paused_changed.connect(lambda _paused: self._update_header())
        self.refresh()

    # ------------------------------------------------------------------ rendering
    def _sorted_tasks(self) -> List[QueueTask]:
        # Original order is kept (playlist tracks stay in track order); "priority" only moves a task up or down.
        return sorted(self.manager.queue.tasks(), key=lambda t: (-t.priority, t.seq))

    def _make_card(self, task_id: str) -> QueueCard:
        card = QueueCard(task_id)
        card.pause_clicked.connect(self._pause)
        card.resume_clicked.connect(self._resume)
        card.retry_clicked.connect(self._retry)
        card.delete_clicked.connect(self._delete)
        card.quality_chosen.connect(self._change_quality)
        card.context_requested.connect(self._show_menu)
        return card

    def refresh(self) -> None:
        tasks = self._sorted_tasks()
        wanted = [t.id for t in tasks]
        self.holder.setUpdatesEnabled(False)
        try:
            for task_id in [i for i in self._cards if i not in set(wanted)]:      # removed tasks
                card = self._cards.pop(task_id)
                self.cards_layout.removeWidget(card)
                card.deleteLater()
            rebuild_order = wanted != [i for i in self._order if i in self._cards]
            for task in tasks:
                card = self._cards.get(task.id)
                if card is None:
                    card = self._cards[task.id] = self._make_card(task.id)
                    rebuild_order = True
                card.apply(task, self.manager.is_active(task.id), self.thumbs)
            if rebuild_order:
                for position, task_id in enumerate(wanted):
                    self.cards_layout.insertWidget(position, self._cards[task_id])    # moves an existing widget
            self._order = wanted
        finally:
            self.holder.setUpdatesEnabled(True)
        self.scroll.setVisible(bool(tasks))
        self.empty_label.setVisible(not tasks)
        self._update_header(tasks)

    def update_task(self, task_id: str) -> None:
        """Cheap in-place refresh of one card (progress, speed, title, engine)."""
        card, task = self._cards.get(task_id), self.manager.queue.get(task_id)
        if card is not None and task is not None:
            card.apply(task, self.manager.is_active(task_id), self.thumbs)

    def set_progress(self, task_id: str, percent: float) -> None:
        self.update_task(task_id)

    def _on_thumbnail_ready(self, url: str) -> None:
        for task_id, card in self._cards.items():
            card.thumbnail_ready(url, self.manager.queue.get(task_id), self.thumbs)

    def _update_header(self, tasks: Optional[List[QueueTask]] = None) -> None:
        tasks = tasks if tasks is not None else self.manager.queue.tasks()
        counts = qv.summarize(tasks)
        for key, chip in self._chips.items():
            chip.setText(f"{tr(self._chip_names[key])}: {counts[key]}")
        paused = self.manager.paused
        self.pause_all_button.setEnabled(not paused and (counts["downloading"] + counts["waiting"]) > 0)
        self.resume_all_button.setEnabled(paused or counts["paused"] > 0 or counts["waiting"] > 0)
        self.retry_failed_button.setEnabled(counts["failed"] > 0)
        self.clear_button.setEnabled(counts["completed"] + counts["cancelled"] > 0)
        self.state_label.setText(tr("All downloads are paused") if paused and counts["total"] else "")

    # ------------------------------------------------------------------ per-card actions
    def _pause(self, task_id: str) -> None:
        self.manager.pause_task(task_id)

    def _resume(self, task_id: str) -> None:
        self.manager.resume_task(task_id)

    def _retry(self, task_id: str) -> None:
        self.manager.retry_task(task_id)

    def _retry_failed(self) -> None:
        for task in self.manager.queue.tasks():
            if task.status == TaskStatus.FAILED:
                self.manager.retry_task(task.id)

    def _delete(self, task_id: str) -> None:
        task = self.manager.queue.get(task_id)
        if task is None:
            return
        if self.manager.is_active(task_id) or task.progress > 0:
            title = task.title or task.url
            answer = QMessageBox.question(
                self, tr("Remove download"),
                tr("Remove this download from the queue?") + f"\n\n{title}"
                + ("\n\n" + tr("It is downloading now and will be cancelled.") if self.manager.is_active(task_id) else ""))
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.manager.delete_task(task_id)

    def _change_quality(self, task_id: str, key: str) -> None:
        task = self.manager.queue.get(task_id)
        if task is None:
            return
        new_spec = qv.spec_for_key(task, key)
        result = self.manager.change_quality(task_id, new_spec)
        if result == "needs_restart":
            answer = QMessageBox.question(
                self, tr("Change quality"),
                tr("This video is downloading. Changing its quality restarts it from the beginning. Continue?"))
            if answer == QMessageBox.StandardButton.Yes:
                self.manager.change_quality(task_id, new_spec, restart=True)
            else:                                                       # keep the old choice on the card
                card = self._cards.get(task_id)
                if card is not None:
                    card._quality_signature = ()
                    card.apply(task, True, self.thumbs)
        self.update_task(task_id)

    def _show_menu(self, task_id: str, global_pos) -> None:
        menu = QMenu(self)
        up = menu.addAction(tr("Move up"))
        down = menu.addAction(tr("Move down"))
        menu.addSeparator()
        cancel = menu.addAction(tr("Cancel download"))
        chosen = menu.exec(global_pos)
        if chosen is up:
            self.manager.change_priority(task_id, +1)
        elif chosen is down:
            self.manager.change_priority(task_id, -1)
        elif chosen is cancel:
            self.manager.cancel_task(task_id, keep_partial=False)
