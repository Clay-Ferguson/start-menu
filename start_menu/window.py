"""The main window: menu bar, header, the menu and the footer.

`MainWindow` owns everything that changes the menu or talks to the user in a
dialog. The menu view itself is `tree.MenuTreeView`, which only reports what
was asked for; this module acts on it — launching, editing, cut/paste — and
saves every change straight back to the menu file.
"""

from __future__ import annotations

import os
from functools import partial

from PyQt6.QtCore import QModelIndex, QSize, Qt
from PyQt6.QtGui import QAction, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMenuBar,
    QMessageBox,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from windowchrome import ToggleSwitch, apply_frame, apply_menus

from . import APP_NAME, UI_POINT_SIZE, messages
from .folder_dialog import FolderNameDialog
from .icons import at_size, back_icon, gear_icon
from .item_dialog import ItemEditDialog
from .launcher import (
    TMUX_ABSENT,
    TMUX_ATTACH,
    TMUX_CANCEL,
    TMUX_DEAD,
    TMUX_LIVE,
    TMUX_RESTART,
    TMUX_TERMINATE,
    check_tmux,
    end_tmux_session,
    launch,
    tmux_session_started,
    tmux_session_state,
)
from .menu import (
    TARGET_ANY_TYPE,
    TARGET_FILE_TYPE,
    TARGET_FOLDER_TYPE,
    MenuError,
    MenuNode,
    Options,
    detach_node,
    dump_menu,
    format_errors,
    load_menu,
    nodes_at,
)
from .nautilus import (
    NAUTILUS_FOLDER,
    PublishError,
    clear,
    extensions_dir,
    nautilus_folder,
    nautilus_items,
    publish,
    python_nautilus_available,
    restart_nautilus,
    target_env,
    target_type_label,
    with_target,
)
from .style import ARROW_COLOR, DIVIDER_BORDER, HIGHLIGHT_BG, HIGHLIGHT_FG, HOVER_BG
from .tree import MenuTreeView

HINTS = "⏎ launch    Esc quit"

BACK_ICON_SIZE = 24  # the header's "go up a level" arrow
BACK_BUTTON_SIZE = 36  # the clickable square that arrow sits in


class MainWindow(QWidget):
    def __init__(self, menu_path: str, nodes: list[MenuNode], options: Options) -> None:
        super().__init__()
        self.menu_path = menu_path
        self.nodes = nodes
        self.options = options
        # When the file on disk was last known to match `self.nodes`, so a save
        # can tell whether something else — a text editor, most likely — has
        # rewritten it since. See `_save_and_reload`.
        self._menu_mtime = _mtime(menu_path)
        # Where the last file/folder picked for a Nautilus item was; see
        # `_pick_nautilus_target`.
        self._last_target_dir: str | None = None

        self.setWindowTitle(APP_NAME)

        # The header bar: a back arrow, then the breadcrumb. The arrow is the
        # mouse-only equivalent of Left — the app is keyboard-first, but
        # nothing on screen otherwise says how to get back out of a section
        # you clicked your way into.
        self.back_button = QToolButton()
        self.back_button.setIcon(
            at_size(back_icon(self.style(), BACK_ICON_SIZE), BACK_ICON_SIZE, ARROW_COLOR)
        )
        self.back_button.setIconSize(QSize(BACK_ICON_SIZE, BACK_ICON_SIZE))
        self.back_button.setFixedSize(BACK_BUTTON_SIZE, BACK_BUTTON_SIZE)  # a comfortable target
        self.back_button.setAutoRaise(True)  # flat until hovered
        self.back_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_button.setToolTip("Go back (←)")
        # Never take focus: clicking it must leave the arrow keys driving the
        # tree, exactly as if Left had been pressed.
        self.back_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.back_button.clicked.connect(self._go_back)

        self.header = QLabel()
        self.header.setStyleSheet(f"font-weight: bold; font-size: {UI_POINT_SIZE + 1}pt;")

        # The gray line under the header is what parts it from the list, whose
        # own frame has no top edge (see `MenuTreeView._stylesheet`). A plain
        # QWidget paints a stylesheet only with WA_StyledBackground, and the
        # rule is aimed by object name so it doesn't cascade into the label
        # and the back button.
        self.header_bar = QWidget()
        self.header_bar.setObjectName("header_bar")
        self.header_bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.header_bar.setStyleSheet(f"#header_bar {{ border-bottom: {DIVIDER_BORDER}; }}")
        header_layout = QHBoxLayout(self.header_bar)
        header_layout.setContentsMargins(10, 10, 14, 10)
        header_layout.setSpacing(8)
        header_layout.addWidget(self.back_button)
        header_layout.addWidget(self.header)
        header_layout.addStretch(1)

        self.tree = MenuTreeView(self)
        self.tree.level_changed.connect(self._update_header)
        self.tree.launch_requested.connect(self._launch)
        self.tree.status_requested.connect(self._show_tmux_status)
        self.tree.edit_requested.connect(self._handle_edit_icon)
        self.tree.delete_requested.connect(self._handle_delete_icon)
        self.tree.move_up_requested.connect(lambda index: self._handle_move(index, -1))
        self.tree.move_down_requested.connect(lambda index: self._handle_move(index, 1))

        # Items the user has cut and not yet pasted. Held in memory only: a cut
        # writes nothing to disk, it just hides the rows until they land
        # somewhere (see `_handle_cut`).
        self.cut_nodes: list[MenuNode] = []

        # The Edit menu: New Folder/New Item, then Cut/Undo Cut/Paste. Always
        # listed, so the menu has a fixed shape, but each item is enabled only
        # in edit mode and only when it applies; `_update_edit_actions`
        # decides. The shortcuts are the usual ones and, like the menu items,
        # do nothing while disabled.
        self.new_folder_action = self._edit_action(
            "New &Folder…", QKeySequence("Ctrl+Shift+N"), self._handle_new_folder
        )
        self.new_item_action = self._edit_action(
            "&New Item…", QKeySequence.StandardKey.New, self._handle_new_item
        )
        self.cut_action = self._edit_action("Cu&t", QKeySequence.StandardKey.Cut, self._handle_cut)
        self.undo_cut_action = self._edit_action(
            "&Undo Cut", QKeySequence.StandardKey.Undo, self._handle_undo_cut
        )
        self.paste_action = self._edit_action(
            "&Paste", QKeySequence.StandardKey.Paste, self._handle_paste
        )
        # The File menu: Update Nautilus/Clear Nautilus, then Exit. None of
        # them is an `_edit_action`: none changes the menu file, so all three
        # are enabled in both modes. The Nautilus pair is rare and deliberate,
        # so no shortcut; nor has Exit one of its own — Esc already closes.
        self.update_nautilus_action = QAction("Update &Nautilus", self)
        self.update_nautilus_action.triggered.connect(self._handle_update_nautilus)
        self.clear_nautilus_action = QAction("C&lear Nautilus Items", self)
        self.clear_nautilus_action.triggered.connect(self._handle_clear_nautilus)
        self.exit_action = QAction("E&xit", self)
        self.exit_action.triggered.connect(self.close)
        self.menu_bar = menu_bar = QMenuBar(self)
        # windowchrome's menu look (README §14): the gray edges, the roomy
        # items, and a disabled item never highlighted. Set on the bar, it
        # reaches the drop-downs too: a QMenu made by `addMenu(title)` is the
        # bar's child. The colors are the menu list's own orange rather than
        # the desktop accent, and the type a point under the window's.
        apply_menus(
            menu_bar,
            highlight=HIGHLIGHT_BG,
            highlighted_text=HIGHLIGHT_FG,
            hover=HOVER_BG,
            point_size=UI_POINT_SIZE - 1,
        )
        file_menu = menu_bar.addMenu("&File")
        assert file_menu is not None
        file_menu.addAction(self.update_nautilus_action)
        file_menu.addAction(self.clear_nautilus_action)
        file_menu.addSeparator()
        file_menu.addAction(self.exit_action)
        edit_menu = menu_bar.addMenu("&Edit")
        assert edit_menu is not None
        edit_menu.addAction(self.new_folder_action)
        edit_menu.addAction(self.new_item_action)
        edit_menu.addSeparator()
        edit_menu.addAction(self.cut_action)
        edit_menu.addAction(self.undo_cut_action)
        edit_menu.addAction(self.paste_action)
        # The bar is shown in both modes, since the File menu works in both;
        # outside edit mode the Edit menu's items are simply greyed out.

        self.tree.level_changed.connect(self._update_edit_actions)
        self.tree.selection_changed.connect(self._update_edit_actions)

        self.edit_toggle = ToggleSwitch(self, on_color=HIGHLIGHT_BG)
        self.edit_toggle.toggled.connect(self._handle_edit_toggled)

        edit_label = QLabel("Edit")
        edit_label.setStyleSheet(f"font-size: {UI_POINT_SIZE - 3}pt;")

        hints = QLabel(HINTS)
        hints.setStyleSheet(f"font-size: {UI_POINT_SIZE - 3}pt;")
        hints.setEnabled(False)  # renders in the theme's disabled (dim) color

        footer = QWidget()
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(14, 10, 14, 10)
        footer_layout.setSpacing(8)
        footer_layout.addWidget(self.edit_toggle)
        footer_layout.addWidget(edit_label)
        footer_layout.addStretch(1)
        footer_layout.addWidget(hints)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.setMenuBar(menu_bar)
        layout.addWidget(self.header_bar)
        layout.addWidget(self.tree, 1)
        layout.addWidget(footer)

        # windowchrome draws the title bar and border (README §13) in place of
        # the system's, which on a dark desktop is as dark as the window and
        # sets nothing apart. The bar is inside the window, so it is added to
        # the height: the menu keeps the room it had under the system's bar.
        frame = apply_frame(self)
        self.resize(560, 640 + frame.title_bar.height())

        # A shortcut rather than keyPressEvent, so Esc closes the window
        # whichever widget has the focus.
        QShortcut(QKeySequence("Esc"), self).activated.connect(self.close)

        self.tree.set_nodes(nodes)
        self.tree.setFocus()

    def _edit_action(
        self, text: str, keys: QKeySequence | QKeySequence.StandardKey | None, slot
    ) -> QAction:
        """One item of the Edit menu, disabled until `_update_edit_actions` says otherwise."""
        action = QAction(text, self)
        if keys is not None:
            action.setShortcut(QKeySequence(keys))
        action.setEnabled(False)
        action.triggered.connect(slot)
        return action

    def _handle_edit_toggled(self, enabled: bool) -> None:
        """The Edit switch was flipped: show or hide the row action icons, and
        enable or disable the Edit menu's items.

        Leaving edit mode abandons a pending cut rather than leaving items
        hidden with no visible way to bring them back — nothing is lost, since
        a cut never removed them from the menu file in the first place.
        """
        self.tree.set_edit_mode(enabled)
        if not enabled:
            self._clear_cut()
        self._update_edit_actions()

    def _update_edit_actions(self) -> None:
        """Enable only the Edit menu items that apply to the current state.

        Nothing is enabled outside edit mode, and in it New Folder/New Item
        always are. Cut and Paste are the two halves of one operation and are
        never offered at the same time: Cut until something has been cut, then
        Undo Cut and Paste until those items land somewhere.
        """
        editing = self.edit_toggle.isChecked()
        self.new_folder_action.setEnabled(editing)
        self.new_item_action.setEnabled(editing)
        pending = editing and bool(self.cut_nodes)
        self.undo_cut_action.setEnabled(pending)
        self.paste_action.setEnabled(pending)
        # Folders can't be cut, so a level's folders alone are not something
        # to offer Cut for.
        cuttable = any(not node.is_section for node in self.tree.selected_nodes())
        self.cut_action.setEnabled(editing and not self.cut_nodes and cuttable)

    def _update_header(self) -> None:
        """Show where we are, or nothing at all at the top level.

        The app's name lives in the title bar; inside the window the header
        earns its space only once we've descended into a section, so at the
        top level it disappears entirely rather than leaving a blank strip —
        and with it the back arrow, which has nowhere to go from there.
        """
        crumbs = self.tree.breadcrumb()
        self.header.setText(" / ".join(crumbs))
        self.header_bar.setVisible(bool(crumbs))

    def _go_back(self) -> None:
        """The header's back arrow: go up one level, as Left does."""
        self.tree.ascend()
        self.tree.setFocus()

    def _launch(self, node: MenuNode, answer: str | None = None) -> None:
        """Run a script the tree asked for, and say so if it couldn't be run.

        An item from the Nautilus folder expects the right-clicked file or
        folder that Nautilus would have handed it. Launched from here there is
        none, so the user picks one instead, and it runs exactly as it would
        from Nautilus on that target; cancelling the picker launches nothing.

        `answer` is what to do if the item's tmux session turns out to be live,
        when the user has already said so in the status dialog; left None, a
        live session is asked about (`ask_running_session`).
        """
        exports: dict[str, str] | None = None
        if any(item is node for item in nautilus_items(self.nodes)):
            target = self._pick_nautilus_target(node)
            if target is None:
                return
            exports = target_env(target)
            node = with_target(node, exports)
        def answered(*_) -> str:
            assert answer is not None
            return answer

        error = launch(
            node,
            on_running_session=partial(ask_running_session, self) if answer is None else answered,
            exports=exports,
        )
        if error:
            messages.critical(self, f"{APP_NAME} — launch failed", error)

    def _show_tmux_status(self, node: MenuNode) -> None:
        """A tmux item's gear: say whether its session is running, and act on it.

        The same dialog a launch asks when the session is already live, but
        reachable without launching anything, and so also when it isn't.
        Terminate is done here, since it runs nothing — in particular a
        Nautilus item asks for no target just to be stopped. Attach, Restart
        and Start go through `_launch` with the answer already given, so they
        behave exactly as the same choice made at launch: launch() re-reads
        the session's state and acts only if it is still live, so a session
        that ended while the dialog was up is simply started fresh.
        """
        error = check_tmux(node, "check")
        if error:
            messages.critical(self, f"{APP_NAME} — tmux session status", error)
            return
        session = (node.tmux_session or "").strip()
        state = tmux_session_state(session)
        started = tmux_session_started(session) if state != TMUX_ABSENT else None
        choice = tmux_status_dialog(self, node, session, state, started)
        if choice == TMUX_CANCEL:
            return
        if choice == TMUX_TERMINATE:
            error = end_tmux_session(session)
            if error:
                messages.critical(
                    self,
                    f"{APP_NAME} — terminate failed",
                    f"Cannot terminate '{node.name}':\n\n{error}",
                )
            return
        self._launch(node, answer=choice)

    def _pick_nautilus_target(self, node: MenuNode) -> str | None:
        """Ask for the file or folder a Nautilus item needs. None if cancelled.

        Starts where the last pick ended, so trying an item on a few targets
        in a row doesn't mean navigating back each time.

        A `target_type: any` item asks which kind first: Qt has no one picker
        that chooses either a file or a folder.
        """
        start = self._last_target_dir or os.path.expanduser("~")
        kind = node.target_type
        if kind == TARGET_ANY_TYPE:
            kind = self._ask_target_kind(node)
            if kind is None:
                return None
        if kind == TARGET_FILE_TYPE:
            path, _ = QFileDialog.getOpenFileName(self, "Menu Item requires File", start)
        else:
            path = QFileDialog.getExistingDirectory(self, "Menu Item requires Folder", start)
        if not path:
            return None
        self._last_target_dir = path if os.path.isdir(path) else os.path.dirname(path)
        return path

    def _ask_target_kind(self, node: MenuNode) -> str | None:
        """File or folder, for a Nautilus item offered on both. None if cancelled."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(f"{APP_NAME} — Menu Item requires File or Folder")
        box.setText(f"Run '{node.name}' on a file or on a folder?")
        file_button = box.addButton("File…", QMessageBox.ButtonRole.AcceptRole)
        folder_button = box.addButton("Folder…", QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(file_button)
        apply_frame(box)
        box.exec()
        clicked = box.clickedButton()
        if clicked is file_button:
            return TARGET_FILE_TYPE
        if clicked is folder_button:
            return TARGET_FOLDER_TYPE
        return None  # includes closing the dialog outright

    def _handle_edit_icon(self, index: QModelIndex) -> None:
        """The row's edit icon was clicked: open the dialog for its kind."""
        node = self.tree.node_at(index)
        if node is None:
            return
        if node.is_section:
            dialog = FolderNameDialog(node.name, self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            new_name = dialog.new_name()
            if not new_name or new_name == node.name:
                return
            node.name = new_name
            self._save_and_reload()
            return
        siblings = self._sibling_list(index)
        dialog = ItemEditDialog(
            node,
            self,
            title="Edit Item",
            editor=self.options.resolved_editor(),
            nautilus=self._is_nautilus_level(siblings),
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        edited = dialog.edited_item()
        if not edited.name:
            return
        siblings[index.row()] = edited
        # By name, since the edit may have renamed the very row to highlight.
        self._save_and_reload(select_name=edited.name)

    def _handle_delete_icon(self, index: QModelIndex) -> None:
        """The row's delete icon was clicked; confirm, then remove the item."""
        node = self.tree.node_at(index)
        if node is None:
            return
        siblings = self._sibling_list(index)
        if siblings is self.nodes and len(siblings) == 1:
            # menu.py requires the top-level menu to keep at least one item;
            # a section, unlike the top level, is allowed to end up empty.
            messages.warning(
                self, f"{APP_NAME} — cannot delete", "The menu can't be left with no items at all."
            )
            return
        detail = (
            f" This deletes {len(node.children)} item(s) inside it too."
            if node.is_section and node.children
            else ""
        )
        reply = messages.question(
            self,
            "Delete",
            f'Delete "{node.name}"?{detail}',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        del siblings[index.row()]
        self._save_and_reload()

    def _handle_new_folder(self) -> None:
        """Edit → New Folder was chosen.

        The new folder is appended to whichever level is currently on
        screen — `self.nodes` at the top, or the section we've drilled into
        — starting out empty; the user can descend into it with Right, but
        there's no way to populate it until "New Item" exists.
        """
        dialog = FolderNameDialog("", self, title="New Folder Name")
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        name = dialog.new_name()
        if not name:
            return
        self._current_level_nodes().append(MenuNode(name=name))
        self._save_and_reload(select_name=name)

    def _handle_new_item(self) -> None:
        """Edit → New Item was chosen.

        Same placement rule as "New Folder": the new item is appended to
        whichever level is currently on screen.
        """
        level = self._current_level_nodes()
        dialog = ItemEditDialog(
            parent=self,
            title="Create Item",
            editor=self.options.resolved_editor(),
            nautilus=self._is_nautilus_level(level),
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        created = dialog.edited_item()
        if not created.name:
            return
        level.append(created)
        self._save_and_reload(select_name=created.name)

    def _handle_cut(self) -> None:
        """Edit → Cut was chosen.

        Whatever is selected *right now* becomes the cut set, replacing any
        earlier one — cutting is a reset, not something that accumulates as
        the user walks around the tree. Nothing is written to disk and nothing
        leaves the in-memory tree yet; the items are only hidden, so a cut
        that's never pasted costs nothing.
        """
        selected = self.tree.selected_nodes()
        folders = [node for node in selected if node.is_section]
        if folders:
            names = ", ".join(f'"{node.name}"' for node in folders)
            messages.warning(
                self,
                f"{APP_NAME} — cannot cut",
                f"Folders can't be cut and pasted — only items can.\n\n"
                f"Deselect {names} and try again.",
            )
            return
        if not selected:
            return
        self.cut_nodes = selected
        self.tree.set_hidden_nodes(self.cut_nodes)
        self._update_edit_actions()

    def _handle_undo_cut(self) -> None:
        """Edit → Undo Cut was chosen: unhide the cut items.

        There is nothing else to undo — the cut items never moved.
        """
        self._clear_cut()
        self._update_edit_actions()

    def _handle_paste(self) -> None:
        """Edit → Paste was chosen.

        The cut items are appended to whichever level is currently on screen —
        the same placement rule New Folder/New Item use — and *this* is the
        step that makes the move permanent, since it's the first one to write
        the file.
        """
        if not self.cut_nodes:
            return
        pasted = self.cut_nodes
        target = self._current_level_nodes()
        for node in pasted:
            detach_node(self.nodes, node)  # remove from wherever it was cut from
        target.extend(pasted)  # `target` survives the removals: same list object
        self._clear_cut()
        self._save_and_reload(select_name=pasted[0].name)

    def _clear_cut(self) -> None:
        """Forget any pending cut and put its rows back on screen."""
        if not self.cut_nodes:
            return
        self.cut_nodes = []
        self.tree.set_hidden_nodes([])

    def _current_level_nodes(self) -> list[MenuNode]:
        """The MenuNode list for the level currently shown in the tree.

        `self.nodes` at the top level, or the section's `children` once
        we've drilled in — found by walking `self.nodes` down the same
        row-path `current_path()` describes.
        """
        return nodes_at(self.nodes, self.tree.current_path())

    def _is_nautilus_level(self, siblings: list[MenuNode]) -> bool:
        """Whether `siblings` is the Nautilus folder's own list of items —
        the items that get the item dialog's Nautilus target setting."""
        folder = nautilus_folder(self.nodes)
        return folder is not None and siblings is folder.children

    def _handle_update_nautilus(self) -> None:
        """File → Update Nautilus: offer the Nautilus folder's items in Nautilus.

        Publishes what the file on disk says, since that is what the
        windowless launch Nautilus triggers will read: if it was changed
        behind our back, it's reloaded first, as `_save_and_reload` would.
        """
        if _mtime(self.menu_path) != self._menu_mtime:
            path = self.tree.breadcrumb()
            if not self._reload_from_disk(path, self.tree.current_selection_name()):
                return
        try:
            result = publish(self.menu_path, self.nodes)
        except PublishError as exc:
            messages.warning(self, f"{APP_NAME} — cannot update Nautilus", str(exc))
            return
        except OSError as exc:
            messages.critical(
                self, f"{APP_NAME} — cannot update Nautilus", f"Could not write:\n\n{exc}"
            )
            return

        title = f"{APP_NAME} — Nautilus updated"
        if result.items:
            names = "\n".join(
                f"  • {item.name} ({target_type_label(item.target_type)})" for item in result.items
            )
            summary = f"Nautilus's right-click menu now offers:\n\n{names}"
        elif nautilus_folder(self.nodes) is None:
            summary = (
                f"There is no top-level folder named '{NAUTILUS_FOLDER}', so nothing is "
                "offered in Nautilus. Create one, put the items to offer in it, and "
                "update again."
            )
        else:
            summary = f"The '{NAUTILUS_FOLDER}' folder has no items, so nothing is offered."
        if not python_nautilus_available():
            # Checked last and said anyway: the files are in place, and are
            # picked up as soon as the package is.
            summary += (
                "\n\nNautilus can't load the menu yet: its Python extension support "
                "is not installed. Install it with:\n\n  sudo apt install python3-nautilus\n\n"
                "then restart Nautilus (nautilus -q)."
            )
            messages.warning(self, title, summary)
            return
        if not result.extension_changed:
            messages.information(self, title, summary)
            return

        # A new or changed extension is only loaded when Nautilus starts.
        reply = messages.question(
            self,
            title,
            f"{summary}\n\n"
            f"{APP_NAME}'s extension was installed in {extensions_dir()}, and "
            "Nautilus only loads extensions when it starts.\n\n"
            "Restart Nautilus now? Any open Nautilus windows will close.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if reply == QMessageBox.StandardButton.Yes:
            error = restart_nautilus()
            if error:
                messages.critical(self, f"{APP_NAME} — cannot restart Nautilus", error)
        else:
            messages.information(
                self,
                title,
                "The new menu appears the next time Nautilus starts — after "
                "`nautilus -q`, or logging out and back in.",
            )

    def _handle_clear_nautilus(self) -> None:
        """File → Clear Nautilus: take everything back off Nautilus's menu.

        Leaves the menu file alone — the Nautilus folder and its items stay,
        and Update Nautilus offers them again.
        """
        title = f"{APP_NAME} — Clear Nautilus"
        reply = messages.question(
            self,
            title,
            f"Remove all of {APP_NAME}'s items from Nautilus's right-click menu?\n\n"
            f"The '{NAUTILUS_FOLDER}' folder in this menu is not changed; "
            "Update Nautilus puts its items back.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            removed = clear()
        except OSError as exc:
            messages.critical(self, title, f"Could not remove:\n\n{exc}")
            return
        messages.information(
            self,
            title,
            f"{APP_NAME}'s items were removed from Nautilus's right-click menu."
            if removed
            else f"Nautilus had no {APP_NAME} items to remove.",
        )

    def _handle_move(self, index: QModelIndex, delta: int) -> None:
        """The row's move up/down icon was clicked; `delta` is -1 or +1."""
        siblings = self._sibling_list(index)
        pos = index.row()
        new_pos = self.tree.neighbor_row(index, delta)
        if new_pos is None:
            return  # the icon shouldn't have been shown at all; ignore it
        siblings[pos], siblings[new_pos] = siblings[new_pos], siblings[pos]
        self._save_and_reload()

    def _sibling_list(self, index: QModelIndex) -> list[MenuNode]:
        """The MenuNode list `index`'s node lives in.

        `self.nodes` for a top-level item, or its parent section's
        `children` otherwise — found by walking the same row-path down
        `self.nodes` that the model index describes.
        """
        rows: list[int] = []
        parent = index.parent()
        while parent.isValid():
            rows.insert(0, parent.row())
            parent = parent.parent()
        return nodes_at(self.nodes, rows)

    def _save_and_reload(self, select_name: str | None = None) -> None:
        """Write `self.nodes`/`options` out, then reload from disk.

        Rather than patch the tree view's model in place, this takes the
        same one-way trip through `load_menu` that startup does — simpler
        to get right, and it guarantees the GUI matches what's actually on
        disk. The user's current folder is preserved across the rebuild, and
        so is the highlighted row — `select_name`, when given, picks out a
        row that wasn't already highlighted (e.g. one just created); left
        unset, whatever was highlighted before stays highlighted.

        A pending cut can't survive this: the reload replaces every MenuNode
        object, so the cut list would be pointing at nodes that are no longer
        in the tree. It's dropped instead — the cut items reappear where they
        were, which is where they still are on disk.

        Every caller has already changed `self.nodes` by the time this runs,
        while the view still shows the old rows. So no path out of here may
        leave the two disagreeing: the view maps rows to nodes by row number,
        and a mismatch would aim the next edit at the wrong item. Whatever
        goes wrong, the tree is rebuilt — from disk when the edit was not
        written, and from `self.nodes` when the file won't load back.
        """
        self._clear_cut()
        path = self.tree.breadcrumb()
        if select_name is None:
            select_name = self.tree.current_selection_name()

        # The file was changed behind our back (in a text editor, usually).
        # Saving now would rewrite it from the tree loaded before that edit
        # and silently throw the edit away, so the file wins instead: this
        # change is dropped and the window picks up what's on disk.
        if _mtime(self.menu_path) != self._menu_mtime:
            messages.warning(
                self,
                f"{APP_NAME} — menu file changed",
                f"{self.menu_path} was changed outside {APP_NAME}.\n\n"
                "Your last change was not saved, so as not to overwrite that "
                "edit. The menu has been reloaded from the file; make the "
                "change again if you still want it.",
            )
            if not self._reload_from_disk(path, select_name):
                self.tree.set_nodes(self.nodes, restore_path=path, select_name=select_name)
            return

        try:
            dump_menu(self.menu_path, self.nodes, self.options)
        except OSError as exc:
            messages.critical(
                self,
                f"{APP_NAME} — cannot save menu",
                f"Could not write {self.menu_path}:\n\n{exc}",
            )
            # The write is atomic, so the file still holds the menu as it was
            # before this edit; going back to it undoes the in-memory change.
            if not self._reload_from_disk(path, select_name):
                self.tree.set_nodes(self.nodes, restore_path=path, select_name=select_name)
            return

        self._menu_mtime = _mtime(self.menu_path)
        if not self._reload_from_disk(path, select_name):
            # What we wrote doesn't load back. The file and `self.nodes` agree
            # with each other, so show that rather than the stale rows. (The
            # same last resort as above, where the file couldn't be read.)
            self.tree.set_nodes(self.nodes, restore_path=path, select_name=select_name)

    def _reload_from_disk(self, path: list[str], select_name: str | None) -> bool:
        """Replace the tree with what `menu_path` holds now. False if it can't.

        Reports its own failures. On one, `self.nodes` and the view are left
        exactly as they were, for the caller to decide what to show.
        """
        try:
            nodes, options, errors = load_menu(self.menu_path)
        except MenuError as exc:
            messages.critical(self, f"{APP_NAME} — cannot reload menu", str(exc))
            return False
        if errors:
            messages.critical(
                self, f"{APP_NAME} — cannot reload menu", format_errors(self.menu_path, errors)
            )
            return False
        self.nodes = nodes
        self.options = options
        self._menu_mtime = _mtime(self.menu_path)
        self.tree.set_nodes(nodes, restore_path=path, select_name=select_name)
        return True


def ask_running_session(
    parent: QWidget | None, node: MenuNode, session: str, started: str | None
) -> str:
    """`launch()`'s `on_running_session` hook: the status dialog, session live.

    A function rather than a MainWindow method because the windowless
    `--nautilus` launch (see __main__) asks it too, with no parent.
    """
    return tmux_status_dialog(parent, node, session, TMUX_LIVE, started)


def tmux_status_dialog(
    parent: QWidget | None, node: MenuNode, session: str, state: str, started: str | None
) -> str:
    """Say whether `node`'s tmux session is running, and offer what applies.

    `state` is what `tmux_session_state` found. Opened two ways: by launching
    an item whose session is live (`ask_running_session`), and by the row's
    gear, which can find it in any state — hence one neutral title for both.

    Live: Attach, Restart or Terminate. Attaching is what this mode did
    unconditionally, and it stays the default — but it means the script on
    disk is never read, so an edited script appears to have no effect and the
    session quietly goes on running the version it was started with. Saying
    when it started is the point of the dialog: hours or days ago is the tell.
    Terminate is the only way Start Menu offers to stop a session without
    starting it again; it launches nothing.

    Not live (absent, or dead debris the wrapper clears away on launch): Start
    only — there is nothing to attach to or end. It answers TMUX_ATTACH, which
    is what a plain launch does when no session is running: start one.

    Answers TMUX_ATTACH, TMUX_RESTART, TMUX_TERMINATE or TMUX_CANCEL.
    """
    box = QMessageBox(parent)
    # The gear rather than Qt's question mark: the same picture as the row's
    # button, at the size the style gives a message box's icon.
    size = box.style().pixelMetric(QStyle.PixelMetric.PM_MessageBoxIconSize)
    box.setIconPixmap(gear_icon(size, ARROW_COLOR).pixmap(QSize(size, size)))
    box.setWindowTitle(f"{APP_NAME} — Tmux Session Status")
    buttons: dict[object, str] = {}
    if state == TMUX_LIVE:
        box.setText(f"The tmux session '{session}' is running.")
        detail = f"Started {started}.\n\n" if started else ""
        box.setInformativeText(
            f"{detail}"
            "Attach — reconnect to what's running now.\n"
            f"Restart — end that session and run '{node.name}' again from scratch.\n"
            "Terminate — end that session and run nothing."
        )
        attach = box.addButton("Attach", QMessageBox.ButtonRole.AcceptRole)
        # Terminate is meant to sit furthest from Attach, the default. Qt lays
        # out buttons of one role in reverse order of adding, so it's added
        # *after*.
        restart = box.addButton("Restart", QMessageBox.ButtonRole.DestructiveRole)
        terminate = box.addButton("Terminate", QMessageBox.ButtonRole.DestructiveRole)
        buttons = {attach: TMUX_ATTACH, restart: TMUX_RESTART, terminate: TMUX_TERMINATE}
        default = attach  # the safe one: restarting or terminating stops a process
    else:
        box.setText(f"The tmux session '{session}' is not running.")
        if state == TMUX_DEAD:
            # remain-on-exit left the session behind after its script ended;
            # Start clears it away (see `_build_tmux_wrapper`).
            when = f" (started {started})" if started else ""
            detail = f"Its script has exited{when}.\n\n"
        else:
            detail = ""
        box.setInformativeText(f"{detail}Start — run '{node.name}' in a new session.")
        start = box.addButton("Start", QMessageBox.ButtonRole.AcceptRole)
        buttons = {start: TMUX_ATTACH}
        default = start
    box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(default)
    apply_frame(box)
    box.exec()
    # Cancel, or closing the dialog outright.
    return buttons.get(box.clickedButton(), TMUX_CANCEL)


def _mtime(path: str) -> int | None:
    """`path`'s modification time in ns, or None if it can't be read."""
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None
