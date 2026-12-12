# Copyright (c) 2026 TechStory Ltd
# MIT License, see the LICENSE file in the repository root

"""The Camera Motion Link Editor Utility Widget. The Blueprint supplies the dockable host."""

import os
import subprocess
import sys

import unreal

import livetracker_setup as link


TEXT = (0.88, 0.90, 0.94)
MUTED = (0.53, 0.59, 0.68)
BLUE = (0.32, 0.52, 0.90)
GREEN = (0.35, 0.72, 0.51)
AMBER = (0.85, 0.64, 0.30)
PANEL = (0.028, 0.031, 0.037)
CARD = (0.047, 0.052, 0.063)
CONTROL_FONT_SIZE = 10  # Unreal's Starship NormalText size.
MARKER_COLORS = (
    (0.90, 0.42, 0.17), BLUE, GREEN, (0.57, 0.35, 0.73),
    (0.81, 0.68, 0.22), (0.83, 0.25, 0.23), TEXT, (0.23, 0.70, 0.61),
)


def color(rgb):
    return unreal.LinearColor(*rgb, 1.0)


def margin(left=0, top=0, right=0, bottom=0):
    return unreal.Margin(left=left, top=top, right=right, bottom=bottom)


class CameraLinkPanel:
    def __init__(self, host):
        anchor = host.get_editor_property("PhoneIP")
        self.outer = anchor.get_outer()
        root = anchor.get_parent()
        while root.get_parent() is not None:
            root = root.get_parent()

        self.editor = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        self.utility = unreal.get_editor_subsystem(unreal.EditorUtilitySubsystem)
        self.delegates = []
        self.marker_delegates = []
        self.active = 0
        self.selected_path = None
        self.actors = {}
        self.marker_signature = None
        self.selected_tags = None
        self.source_probe = unreal.new_object(unreal.LiveLinkPreset, outer=self.outer)
        self.source_ids = None
        cfg, auto = link.load_settings()
        self.config = cfg
        self.pc_address = link.lan_address()

        background = self.create(unreal.Border)
        background.set_brush_color(color(PANEL))
        background.set_padding(margin(14, 12, 14, 12))
        # Finish constructing the panel before replacing the Blueprint's original content.
        content = self.create(unreal.VerticalBox)
        background.set_content(content)
        title = self.row(content)
        self.heading(title, "Camera Motion Link", 17, fill=True)
        self.overall = self.label(title, "", AMBER)
        tabs = self.row(content, gap=6)
        scroll = self.create(unreal.ScrollBox)
        slot = content.add_child_to_vertical_box(scroll)
        slot.set_size(unreal.SlateChildSize(size_rule=unreal.SlateSizeRule.FILL))
        self.pages = self.create(unreal.WidgetSwitcher)
        scroll.add_child(self.pages)
        self.tabs = [self.button(tabs, name, lambda i=i: self.show(i))
                     for i, name in enumerate(("Setup", "Markers", "Settings"))]
        self.build_setup()
        self.build_markers()
        self.build_settings(cfg, auto)
        self.show(0)

        root.clear_children()
        slot = root.add_child(background)
        if isinstance(slot, unreal.CanvasPanelSlot):
            slot.set_anchors(unreal.Anchors(minimum=unreal.Vector2D(0, 0), maximum=unreal.Vector2D(1, 1)))
            slot.set_offsets(margin())
        elif isinstance(slot, (unreal.VerticalBoxSlot, unreal.HorizontalBoxSlot)):
            slot.set_size(unreal.SlateChildSize(size_rule=unreal.SlateSizeRule.FILL))

    def create(self, cls):
        return unreal.new_object(cls, outer=self.outer)

    @staticmethod
    def text(widget, value):
        if str(widget.get_text()) != value:
            widget.set_text(unreal.Text(value))

    def add(self, parent, widget, fill=False, gap=4):
        if isinstance(parent, unreal.VerticalBox):
            slot = parent.add_child_to_vertical_box(widget)
            slot.set_padding(margin(bottom=gap))
        else:
            slot = parent.add_child_to_horizontal_box(widget)
            slot.set_padding(margin(right=gap))
        if fill:
            slot.set_size(unreal.SlateChildSize(size_rule=unreal.SlateSizeRule.FILL))
        return widget

    def row(self, parent, gap=4):
        return self.add(parent, self.create(unreal.HorizontalBox), gap=gap)

    @staticmethod
    def set_font_size(field, size):
        font = field.get_editor_property("font")
        font.set_editor_property("size", size)
        field.set_font(font)

    def label(self, parent, value, ink=TEXT, size=11, fill=False):
        field = self.create(unreal.TextBlock)
        self.text(field, value)
        field.set_color_and_opacity(unreal.SlateColor(specified_color=color(ink)))
        self.set_font_size(field, size)
        if isinstance(parent, unreal.VerticalBox):
            field.set_auto_wrap_text(True)
        return self.add(parent, field, fill=fill)

    def heading(self, parent, value, size=12, fill=False):
        field = self.label(parent, value, size=size, fill=fill)
        font = field.get_editor_property("font")
        font.set_editor_property("typeface_font_name", unreal.Name("Bold"))
        field.set_font(font)
        return field

    def button(self, parent, title, action, *, fill=False, primary=False, delegates=None):
        def clicked():
            action()

        control = self.create(unreal.Button)
        label = self.create(unreal.TextBlock)
        self.text(label, title)
        label.set_color_and_opacity(unreal.SlateColor(specified_color=color(TEXT)))
        self.set_font_size(label, CONTROL_FONT_SIZE)
        # The UMG slot adds its own padding on top of the Slate button style.
        slot = control.set_content(label)
        slot.set_padding(margin(top=1, bottom=1))
        style = control.get_editor_property("widget_style")
        style.set_editor_property("normal_padding", margin(4, 1.5, 4, 1.5))
        style.set_editor_property("pressed_padding", margin(4, 2.5, 4, 0.5))
        control.set_style(style)
        control.set_background_color(color(BLUE if primary else (0.57, 0.62, 0.72)))
        delegate = link._bind_widget_event(control, "on_clicked", clicked)
        (self.delegates if delegates is None else delegates).append((delegate, clicked))
        return self.add(parent, control, fill=fill)

    def section(self, parent, title=None):
        border = self.create(unreal.Border)
        border.set_brush_color(color(CARD))
        border.set_padding(margin(10, 8, 10, 6))
        body = self.create(unreal.VerticalBox)
        border.set_content(body)
        self.add(parent, border, gap=9)
        if title:
            self.heading(body, title)
        return body

    def page(self):
        body = self.create(unreal.VerticalBox)
        self.pages.add_child(body)
        return body

    def show(self, page):
        self.active = page
        self.pages.set_active_widget_index(page)
        for index, tab in enumerate(self.tabs):
            tab.set_background_color(color(BLUE if index == page else (0.57, 0.62, 0.72)))
        self.refresh(force=True)

    def action(self, feedback, callback):
        def run():
            try:
                message = callback()
                self.refresh(force=True)
            except Exception as exc:
                message = str(exc)
                link._warn("Camera Motion Link panel: %s" % message)
            self.text(feedback, message or "")
        return run

    def build_setup(self):
        page = self.page()
        self.setup_feedback = self.create(unreal.TextBlock)
        for title, action, callback, status, button, primary in (
            ("Live Link", "Live Link Setup", self.open_live_link, "source_status", "live_button", True),
            ("Camera rig", "Create Camera Rig", self.rig_action, "rig_status", "rig_button", False),
            ("Phone commands", "Start Listener", self.listener_action, "listener_status", "listener_button", False),
        ):
            section = self.section(page)
            first = self.row(section)
            self.heading(first, title, fill=True)
            setattr(self, button, self.button(first, action, self.action(self.setup_feedback, callback), primary=primary))
            setattr(self, status, self.label(section, "", MUTED))
        phone = self.section(page)
        heading = self.row(phone)
        self.heading(heading, "Phone stream setup", fill=True)
        self.button(heading, "Copy Values", self.action(self.setup_feedback, self.copy_phone_values))
        self.phone_values = self.label(phone, "", MUTED)
        self.setup_feedback.set_auto_wrap_text(True)
        self.add(page, self.setup_feedback)

    def open_live_link(self):
        tab = unreal.Name("LiveLink")
        # The subsystem's return value only guarantees that a utility widget opened.
        opened = self.utility.spawn_registered_tab_by_id(tab)
        if opened or self.utility.does_tab_exist(tab):
            return "Live Link opened."
        cfg = self.config
        if cfg.protocol == link.PROTOCOL_OPENTRACKIO:
            return ("Open Window > Virtual Production > Live Link. Add an OpenTrackIO Source (%s, Subject Name \"%s\") if needed."
                    % ("Multicast " + link.multicast_group(cfg.camera_id) if cfg.otio_multicast else "Unicast port %d" % cfg.otio_port,
                       link.otio_subject(cfg.camera_id)))
        return ("Open Window > Virtual Production > Live Link. Add a LiveLinkFreeD Source at %s:%d if needed."
                % (cfg.freed_ip, cfg.freed_port))

    def rig_action(self):
        cfg = self.config
        rig = self.rig_actor()
        if not self.rig_bound(rig):
            with link._transaction("Set up Camera Motion Link rig"):
                if rig is not None:
                    rig.modify()
                    controller = rig.get_component_by_class(unreal.LiveLinkComponentController)
                    if controller is not None:
                        controller.modify()
                _, rig, _ = link.ensure_rig(cfg.camera_id)
        self.editor.set_selected_level_actors([rig])
        return "Selected %s in the current level." % rig.get_actor_label()

    def rig_actor(self):
        return link._find_actor(self.editor.get_all_level_actors(), link.CAMERA_LABEL, unreal.CineCameraActor)

    def rig_bound(self, rig):
        if rig is None:
            return False
        controller = rig.get_component_by_class(unreal.LiveLinkComponentController)
        if controller is None:
            return False
        subject = controller.get_editor_property("subject_representation").get_editor_property("subject")
        return str(subject.get_editor_property("name")) == "Camera %d" % self.config.camera_id

    def listener_action(self):
        state = link._get_state()
        enable = state is None or state.listener is None
        link.set_command_listener(enable)
        return "OSC command listener started." if enable else "OSC command listener stopped."

    def copy_phone_values(self):
        if sys.platform == "win32":
            command = [os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "clip.exe")]
            data = str(self.phone_values.get_text()).encode("utf-16")
            options = {"creationflags": subprocess.CREATE_NO_WINDOW}
        elif sys.platform == "darwin":
            command, data, options = ["pbcopy"], str(self.phone_values.get_text()).encode(), {}
        else:
            command, data, options = ["xclip", "-selection", "clipboard"], str(self.phone_values.get_text()).encode(), {}
        subprocess.run(command, input=data, check=True, timeout=2, **options)
        return "Phone setup values copied."

    PROTOCOLS = ("FreeD", "OpenTrackIO")

    def new_input(self, parent, title, value):
        self.label(parent, title, MUTED)
        field = self.create(unreal.EditableTextBox)
        self.text(field, str(value))
        return self.add(parent, field)

    def build_settings(self, cfg, auto):
        page = self.page()
        connection = self.section(page, "Connection")
        row = self.row(connection)
        first = self.add(row, self.create(unreal.VerticalBox), fill=True)
        second = self.add(row, self.create(unreal.VerticalBox), fill=True)
        self.label(first, "Live Link source", MUTED)
        self.protocol = self.create(unreal.ComboBoxString)
        for choice in self.PROTOCOLS:
            self.protocol.add_option(choice)
        self.protocol.set_selected_option(self.PROTOCOLS[1] if cfg.protocol == link.PROTOCOL_OPENTRACKIO else self.PROTOCOLS[0])
        self.add(first, self.protocol)
        self.freed_port = self.new_input(first, "Source UDP port", link.stream_port(cfg))
        self.otio_multicast = self.create(unreal.CheckBox)
        self.otio_multicast.set_is_checked(cfg.otio_multicast)
        multicast = self.row(first)
        self.add(multicast, self.otio_multicast)
        self.label(multicast, "OpenTrackIO multicast (239.135.1.<Camera ID>)")
        self.camera_id = self.new_input(second, "Camera ID", cfg.camera_id)
        self.osc_port = self.new_input(first, "OSC command port", cfg.osc_port)
        check = self.row(connection)
        self.auto = self.create(unreal.CheckBox)
        self.auto.set_is_checked(auto)
        self.add(check, self.auto)
        self.label(check, "Start command listener when the editor opens")

        destination = self.section(page, "Marker destination")
        row = self.row(destination)
        self.phone_ip = self.new_input(self.add(row, self.create(unreal.VerticalBox), fill=True), "Phone IPv4 address", cfg.phone_ip)
        self.link_port = self.new_input(self.add(row, self.create(unreal.VerticalBox), fill=True), "Marker link port", cfg.link_port)
        self.label(destination, "On the phone, enable Accept a marker link and check the Scene tab.", MUTED)
        self.settings_feedback = self.label(page, "", MUTED)
        self.button(self.row(page), "Apply Settings", self.action(self.settings_feedback, self.apply_settings), primary=True)
        diagnostics = self.section(page)
        self.button(self.row(diagnostics), "Diagnostics", self.toggle_diagnostics)
        self.diagnostics_body = self.add(diagnostics, self.create(unreal.VerticalBox))
        self.diagnostics = self.label(self.diagnostics_body, "", MUTED)
        self.button(self.row(self.diagnostics_body), "Open Settings File", link.menu_open_settings)
        self.diagnostics_body.set_visibility(unreal.SlateVisibility.COLLAPSED)

    def toggle_diagnostics(self):
        self.toggle_visibility(self.diagnostics_body)
        self.refresh()

    @staticmethod
    def toggle_visibility(widget):
        collapsed = widget.get_visibility() == unreal.SlateVisibility.COLLAPSED
        widget.set_visibility(unreal.SlateVisibility.VISIBLE if collapsed else unreal.SlateVisibility.COLLAPSED)

    def apply_settings(self):
        fields = (self.freed_port, self.osc_port, self.camera_id, self.phone_ip, self.link_port)
        protocol = (link.PROTOCOL_OPENTRACKIO if str(self.protocol.get_selected_option()) == self.PROTOCOLS[1]
                    else link.PROTOCOL_FREED)
        values = [str(field.get_text()) for field in fields]
        if protocol != self.config.protocol and values[0].strip() == str(link.stream_port(self.config)):
            # The port box still holds the other source's port: switching the source brings its own saved port.
            values[0] = str(self.config.otio_port if protocol == link.PROTOCOL_OPENTRACKIO else self.config.freed_port)
        link.apply_panel_settings(*values, self.auto.is_checked(),
                                  protocol=protocol, multicast=self.otio_multicast.is_checked())
        self.config = link.load_settings()[0]
        self.source_ids = None
        return ("Settings applied. If the source, its port or the Camera ID changed, add the matching source in Unreal "
                "Live Link (+ Source) and match the phone.")

    def build_markers(self):
        page = self.page()
        browser = self.section(page)
        title = self.row(browser)
        self.marker_count = self.heading(title, "Scene markers", fill=True)
        self.marker_feedback = self.create(unreal.TextBlock)
        self.add_selected = self.button(title, "Add Selected Actors", self.action(self.marker_feedback, self.add_markers), primary=True)
        marker_actions = self.add(browser, self.create(unreal.VerticalBox))
        self.button(title, "More", lambda: self.toggle_visibility(marker_actions))
        self.button(marker_actions, "Select All Markers", self.action(self.marker_feedback, self.select_all_markers))
        self.button(marker_actions, "Remove Selected Actors", self.action(self.marker_feedback, self.remove_selected_markers))
        self.button(marker_actions, "Remove All Markers", self.action(self.marker_feedback, self.remove_all_markers))
        marker_actions.set_visibility(unreal.SlateVisibility.COLLAPSED)
        self.marker_list = self.add(browser, self.create(unreal.VerticalBox))

        self.marker_editor = self.section(page)
        heading = self.row(self.marker_editor)
        self.marker_name = self.heading(heading, "", fill=True)
        self.button(heading, "Remove Marker", self.action(self.marker_feedback, self.remove_marker))
        fields = self.row(self.marker_editor)
        self.pickers = []
        for label, (_, _, choices) in zip(("Shape", "Colour", "Anchor"), link._PANEL_MARKER_OPTIONS):
            column = self.add(fields, self.create(unreal.VerticalBox), fill=True)
            self.label(column, label, MUTED)
            picker = self.create(unreal.ComboBoxString)
            for choice in choices:
                picker.add_option(choice)
            self.add(column, picker)
            self.pickers.append(picker)
        dimensions = self.row(self.marker_editor)
        self.dimensions = [self.new_input(self.add(dimensions, self.create(unreal.VerticalBox), fill=True), name, "")
                           for name in ("Width (m)", "Depth (m)", "Height (m)")]
        for field in self.dimensions:
            field.set_hint_text(unreal.Text("Actor bounds"))
        self.button(self.row(self.marker_editor), "Apply Marker Properties",
                    self.action(self.marker_feedback, self.apply_marker_properties))
        roles = self.row(self.marker_editor)
        self.label(roles, "Roles", MUTED)
        self.roles = {role: self.button(roles, title, self.action(self.marker_feedback, lambda role=role: self.change_role(role)))
                      for role, title in (("focus", "Focus"), ("aim", "Aim"), ("ref", "Reference"))}
        self.button(roles, "Clear Roles", self.action(self.marker_feedback, self.clear_roles))
        footer = self.row(page)
        self.marker_destination = self.label(footer, "", MUTED, fill=True)
        self.send_roles = self.button(footer, "Send Roles to Phone", self.action(self.marker_feedback, self.send_marker_roles))
        self.marker_feedback.set_auto_wrap_text(True)
        self.add(page, self.marker_feedback)

    @staticmethod
    def tags(actor):
        return tuple(str(tag) for tag in actor.get_editor_property("tags"))

    def require_actor(self):
        actor = self.actors.get(self.selected_path)
        if actor is None or not unreal.SystemLibrary.is_valid(actor) or link.MARKER_TAG not in self.tags(actor):
            raise ValueError("Select a marker from this level.")
        return actor

    def add_markers(self):
        actors = self.editor.get_selected_level_actors()
        changed, notes = link.tag_selection(True, actors)
        if len(actors) == 1 and changed:
            self.selected_path = actors[0].get_path_name()
        return link._marker_report("Marked", changed, notes)

    def remove_marker(self):
        changed, notes = link.tag_selection(False, [self.require_actor()])
        self.selected_path = None
        return link._marker_report("Unmarked", changed, notes)

    def select_all_markers(self):
        actors = list(self.actors.values())
        self.editor.set_selected_level_actors(actors)
        return "Selected %d marker actors." % len(actors)

    def remove_selected_markers(self):
        changed, notes = link.tag_selection(False, self.editor.get_selected_level_actors())
        return link._marker_report("Unmarked", changed, notes)

    def remove_all_markers(self):
        changed, notes = link.tag_selection(False, list(self.actors.values()))
        return link._marker_report("Unmarked", changed, notes)

    def apply_marker_properties(self):
        actor = self.require_actor()
        before = self.tags(actor)
        after = link._marker_property_tags(before, [control.get_selected_option() for control in self.pickers],
                                           [str(control.get_text()).strip() for control in self.dimensions])
        if tuple(after) != before:
            with link._transaction("Edit phone marker properties"):
                link._set_actor_tags(actor, after)
        return "Applied marker properties to %s." % actor.get_actor_label()

    def change_role(self, role):
        actor = self.require_actor()
        changed, notes, gave = link.change_roles_on_selection(role, "toggle", [actor])
        name = "Reference" if role == "ref" else role.capitalize()
        return link._marker_report(("Assigned %s to" if gave else "Removed %s from") % name, changed, notes)

    def clear_roles(self):
        changed, notes, _ = link.change_roles_on_selection("", "take", [self.require_actor()])
        return link._marker_report("Cleared roles on", changed, notes)

    def send_marker_roles(self):
        if not self.actors or not (link._get_state() and link._get_state().markers):
            raise ValueError("Add a marker and configure the phone destination first.")
        link.send_roles_again()
        return "Roles queued for the next marker update. Check the Scene tab on the phone."

    def select_marker(self, path):
        self.selected_path = path
        self.editor.set_selected_level_actors([self.require_actor()])
        self.refresh_markers()

    def refresh_markers(self):
        entries = []
        for actor in self.editor.get_all_level_actors():
            tags = self.tags(actor)
            if link.MARKER_TAG in tags:
                entries.append((actor.get_actor_label(), actor.get_path_name(), tags, actor))
        entries.sort(key=lambda entry: (entry[0].casefold(), entry[1]))
        self.actors = {path: actor for _, path, _, actor in entries}
        if self.selected_path not in self.actors:
            self.selected_path = next(iter(self.actors), None)
        signature = (self.selected_path, tuple((name, path, tags) for name, path, tags, _ in entries))
        if signature != self.marker_signature:
            self.marker_list.clear_children()
            self.marker_delegates.clear()
            if not entries:
                self.label(self.marker_list, "Select actors in the Outliner or viewport, then add them here.", MUTED)
            for name, path, tags, _ in entries:
                options = link.parse_marker_tags(tags, None)
                row = self.row(self.marker_list)
                marker_color = options.get("color")
                self.label(row, "■", MARKER_COLORS[marker_color] if marker_color is not None else MUTED)
                self.button(row, name, self.action(self.marker_feedback, lambda path=path: self.select_marker(path)),
                            fill=True, primary=path == self.selected_path, delegates=self.marker_delegates)
                names = {"focus": "Focus", "aim": "Aim", "ref": "Reference"}
                self.label(row, " · ".join(names[role] for role in options.get("roles", ())), MUTED)
            self.marker_signature = signature

        self.text(self.marker_count, "Scene markers  %d / %d" % (len(entries), link._MAX_MARKERS))
        self.add_selected.set_is_enabled(bool(self.editor.get_selected_level_actors()))
        self.marker_editor.get_parent().set_visibility(unreal.SlateVisibility.VISIBLE if self.selected_path
                                                       else unreal.SlateVisibility.COLLAPSED)
        if self.selected_path is not None:
            actor = self.require_actor()
            signature = (self.selected_path, self.tags(actor))
            if signature != self.selected_tags:
                self.text(self.marker_name, actor.get_actor_label())
                options = link.parse_marker_tags(signature[1], None)
                palette = tuple(link._PANEL_MARKER_OPTIONS[1][2])
                values = (next((name.capitalize() for name, code in link.SHAPES.items() if code == options.get("shape")), "Auto"),
                          palette[options["color"] + 1] if "color" in options else "Auto",
                          ("Base", "Centre", "Top")[options["anchor"]] if "anchor" in options else "Auto")
                for picker, value in zip(self.pickers, values):
                    picker.set_selected_option(value)
                for field, value in zip(self.dimensions, options.get("size", ("", "", ""))):
                    self.text(field, str(value))
                for role, button in self.roles.items():
                    button.set_background_color(color(BLUE if role in options.get("roles", ()) else (0.57, 0.62, 0.72)))
                self.selected_tags = signature
        else:
            self.selected_tags = None

        sender = getattr(link._get_state(), "markers", None)
        target = "Sending to %s:%d" % (self.config.phone_ip, self.config.link_port) if sender else "Marker sending is off"
        self.text(self.marker_destination, target)
        self.send_roles.set_is_enabled(sender is not None and bool(entries))

    def refresh(self, force=False):
        cfg = self.config
        if force or self.source_ids is None or self.active == 0:
            try:
                self.source_ids = link.source_ids(cfg, self.source_probe)
            except Exception:
                self.source_ids = None
        library = unreal.LiveLinkBlueprintLibrary
        query = getattr(library, "get_live_link_subject_state", None)
        state_type = getattr(unreal, "LiveLinkSubjectState", None)
        subject_name = "Camera %d" % cfg.camera_id
        connected = False
        if self.source_ids and query is not None and state_type is not None:
            subject = unreal.LiveLinkSubjectName(subject_name)
            if query(subject) == state_type.CONNECTED:
                connected = any(str(key.get_editor_property("source")) in self.source_ids
                                and str(key.get_editor_property("subject_name").get_editor_property("name")) == subject_name
                                for key in library.get_live_link_subjects(False, False))
        if connected:
            status, ink = "Receiving frames", GREEN
        elif self.source_ids:
            status, ink = "Waiting for frames" if query is not None and state_type is not None else "%s configured" % link.source_name(cfg), AMBER
        elif self.source_ids is None:
            status, ink = "Source status unavailable", MUTED
        else:
            status, ink = "%s source needed" % link.source_name(cfg), AMBER
        self.text(self.overall, status)
        self.overall.set_color_and_opacity(unreal.SlateColor(specified_color=color(ink)))

        listener = getattr(link._get_state(), "listener", None)
        if self.active == 0:
            source = ("Source status unavailable" if self.source_ids is None else
                      "%s source configured" % link.source_name(cfg) if self.source_ids
                      else "%s source required" % link.source_name(cfg))
            self.text(self.source_status, "%s · UDP %d" % (source, link.stream_port(cfg)))
            rig = self.rig_actor()
            ready = self.rig_bound(rig)
            self.text(self.rig_status, "%s · Camera %d" % (
                "Ready in this level" if ready else "Rig needs binding" if rig else "No rig in this level", cfg.camera_id))
            self.text(self.rig_button.get_content(), "Select Rig" if ready else "Bind Camera Rig" if rig else "Create Camera Rig")
            self.text(self.listener_status, "Listening · UDP %d" % listener.port if listener else "Stopped")
            self.text(self.listener_button.get_content(), "Stop Listener" if listener else "Start Listener")
            if cfg.protocol == link.PROTOCOL_OPENTRACKIO and cfg.otio_multicast:
                self.text(self.phone_values, "Protocol: OpenTrackIO\nSend mode: Multicast\nTarget IP: %s\nPort: %d\nCamera ID: %d\nOSC port: %d"
                          % (link.multicast_group(cfg.camera_id), link.DEFAULT_OTIO_PORT, cfg.camera_id, cfg.osc_port))
            else:
                self.text(self.phone_values, "Protocol: %s\nUnreal PC address: %s\nPort: %d\nCamera ID: %d\nOSC port: %d"
                          % (link.source_name(cfg), self.pc_address, link.stream_port(cfg), cfg.camera_id, cfg.osc_port))
        elif self.active == 1:
            self.refresh_markers()
        elif self.diagnostics_body.get_visibility() != unreal.SlateVisibility.COLLAPSED:
            self.text(self.diagnostics, link.status_text() + "\n" + link.default_settings_path())
