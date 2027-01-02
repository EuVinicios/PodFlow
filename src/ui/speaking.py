"""Evidence-based speaking practice dialog: AI Conversation, Shadowing, and Fluency 3-2-1."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from gi.repository import Adw, Gdk, GLib, GObject, Gtk, Pango

from ..core.pronunciation import Pronunciation
from ..core.recorder import RecordingPlayer, VoiceRecorder
from ..core.speaking import (
    FLUENCY_ROUNDS,
    SCENARIOS,
    SpeakingTarget,
    SpeakingTurn,
    align_utterance,
    calculate_wpm,
    detect_used_targets,
    word_count,
)
from ..i18n import _, ngettext
from ..utils.time_format import format_clock
from .helpers import clear, label, reveal_after_layout


def _column(spacing=10, **kwargs):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing, **kwargs)


def _center(text, *classes):
    widget = label(text, classes, xalign=0.5, wrap=True)
    widget.set_justify(Gtk.Justification.CENTER)
    return widget


def _scenario_label(key: str) -> str:
    for item_key, title in SCENARIOS:
        if item_key == key:
            return _(title)
    return _(SCENARIOS[0][1])


@dataclass
class _RecordedEntry:
    wav_bytes: bytes
    duration: float
    transcript: str = ""
    wpm: int = 0
    hits: int = 0


class SpeakingDialog(Adw.Dialog):
    """Unified speaking coach dialog kept separate from podcast queue playback."""

    __gtype_name__ = "PodFlowSpeakingDialog"
    __gsignals__ = {"session-updated": (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(self, app, voice: Pronunciation | None = None):
        super().__init__(
            title=_("Prática de fala"),
            content_width=880,
            content_height=690,
            width_request=320,
            height_request=360,
        )
        self.app = app
        self.voice = voice or Pronunciation(app.playback)
        self.recorder = VoiceRecorder()
        self.player = RecordingPlayer(app.playback)

        self.mode = "conversation"
        self.level = "B1"
        self.scenario = "notebook"
        self.feedback_mode = "immediate"
        self.podcast_id = ""
        self.targets: list[SpeakingTarget] = []
        self.session_id = ""
        self.used_targets: set[str] = set()
        self.history: list[dict[str, str]] = []
        self.turns: list[SpeakingTurn] = []
        self._clips: dict[int, bytes] = {}
        self._busy = False
        self._speaking_btn = None
        self._playing_clip_btn = None
        self._timer_id = 0
        self._last_hint = ""
        self._total_words = 0
        self._total_duration = 0.0
        self._acc_samples: list[float] = []
        self._wpm_samples: list[float] = []
        self._shadow_index = 0
        self._shadow_clip: bytes | None = None
        self._shadow_duration = 0.0
        self._fluency_round = 0
        self._fluency_results: list[_RecordedEntry] = []
        self._fluency_countdown = 0
        self._pending_mode_args: dict[str, object] | None = None

        self._toast = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()
        self._toast.set_child(toolbar)
        self.set_child(self._toast)

        header = Adw.HeaderBar()
        self._summary_btn = Gtk.Button(label=_("Resumo"), css_classes=["pill"], visible=False)
        self._summary_btn.connect("clicked", lambda *_: self._finish_summary())
        header.pack_end(self._summary_btn)
        toolbar.add_top_bar(header)

        self.progress = Gtk.ProgressBar(visible=False, css_classes=["review-progress"])
        toolbar.add_top_bar(self.progress)

        self.body = _column(14, css_classes=["speaking-content"])
        self.scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=self.body)
        toolbar.set_content(self.scroll)

        self.footer = _column(8, css_classes=["speaking-footer"])
        toolbar.add_bottom_bar(self.footer)

        self.level_bar = Gtk.LevelBar(min_value=0.0, max_value=1.0, value=0.0,
                                      css_classes=["speaking-level"])
        self._mic_label = label("", ("caption", "dim-label", "numeric"))
        self._clock_label = label("0:00", ("caption-heading", "numeric"))
        self._mic_button = None
        self._entry = None
        self._hint_revealer = None
        self._hint_label = None
        self._chips_box = None
        self._chat_box = None
        self._shadow_result = None
        self._shadow_replay_btn = None
        self._fluency_result = None
        self._fluency_timer_label = None

        self.recorder.connect("level", self._on_level)
        self.recorder.connect("error", self._on_recorder_error)
        self.recorder.connect("state-changed", self._on_recording_state)

        for condition in ("max-width: 580px or max-height: 600px",):
            bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(condition))
            bp.connect("apply", lambda *_: toolbar.add_css_class("speaking-small"))
            bp.connect("unapply", lambda *_: toolbar.remove_css_class("speaking-small"))
            self.add_breakpoint(bp)

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._key_pressed)
        self.add_controller(keys)

        self.connect("map", self._on_map)
        self.connect("closed", self._closed)

    def start(self, parent, *, mode: str = "conversation",
              targets: list[SpeakingTarget] | None = None,
              level: str = "B1",
              scenario: str = "notebook",
              feedback_mode: str = "immediate",
              podcast_id: str = "") -> None:
        if self.get_mapped():
            return
        self.mode = mode if mode in ("conversation", "shadowing", "fluency") else "conversation"
        self.level = level if level in ("A2", "B1", "B2", "C1") else "B1"
        self.scenario = scenario or "notebook"
        self.feedback_mode = feedback_mode if feedback_mode in ("immediate", "delayed") else "immediate"
        self.podcast_id = podcast_id
        self.targets = list(targets or [])
        self.used_targets.clear()
        self.history.clear()
        self.turns.clear()
        self._clips.clear()
        self._busy = False
        self._last_hint = ""
        self._total_words = 0
        self._total_duration = 0.0
        self._acc_samples.clear()
        self._wpm_samples.clear()
        self._shadow_index = 0
        self._shadow_clip = None
        self._shadow_duration = 0.0
        self._fluency_round = 0
        self._fluency_results.clear()
        self._pending_mode_args = {"fresh": True}

        self.session_id = f"spk_{uuid.uuid4().hex[:16]}"
        self.app.db.create_speaking_session(
            self.session_id,
            self.mode,
            level=self.level,
            feedback_mode=self.feedback_mode,
            scenario=self.scenario,
            podcast_id=self.podcast_id,
            targets=self.targets,
        )
        self.present(parent)

    def _on_map(self, *_args) -> None:
        if not self._pending_mode_args:
            return
        self._pending_mode_args = None
        if self.mode == "conversation":
            self._build_conversation()
        elif self.mode == "shadowing":
            self._build_shadowing()
        else:
            self._build_fluency()

    def _closed(self, *_args) -> None:
        self._stop_timer()
        self.recorder.cancel()
        self.player.stop()
        self.voice.stop()
        self._persist_stats()
        self._busy = False
        self._speaking_btn = None
        self._playing_clip_btn = None
        clear(self.body)
        clear(self.footer)

    def _stop_timer(self) -> None:
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0

    def _start_timer(self, countdown: int = 0) -> None:
        self._stop_timer()
        self._fluency_countdown = countdown

        def tick() -> bool:
            elapsed = self.recorder.elapsed
            if self._fluency_countdown > 0:
                left = max(0, int(round(self._fluency_countdown - elapsed)))
                self._clock_label.set_text(format_clock(left))
                if self._fluency_timer_label is not None:
                    self._fluency_timer_label.set_text(format_clock(left))
                self.progress.set_fraction(min(1.0, elapsed / self._fluency_countdown))
                if elapsed >= self._fluency_countdown and self.recorder.is_recording:
                    self._toggle_record()
                    return GLib.SOURCE_REMOVE
            else:
                self._clock_label.set_text(format_clock(int(elapsed)))
            return GLib.SOURCE_CONTINUE

        self._timer_id = GLib.timeout_add(150, tick)

    def _pause_podcast(self) -> None:
        if self.app.playback and self.app.playback.is_playing:
            self.app.playback.pause()

    def _on_level(self, _recorder, level_value: float) -> None:
        self.level_bar.set_value(level_value)

    def _on_recorder_error(self, _recorder, message: str) -> None:
        self._stop_timer()
        self.toast(message)
        self._sync_mic_ui(False)

    def _on_recording_state(self, _recorder, active: bool) -> None:
        self._sync_mic_ui(active)

    def _sync_mic_ui(self, active: bool) -> None:
        if self._mic_button is None:
            return
        if active:
            self._mic_button.add_css_class("recording")
            self._mic_button.set_child(Adw.ButtonContent(
                icon_name="media-playback-stop-symbolic", label=_("Parar")))
        else:
            self._mic_button.remove_css_class("recording")
            self._mic_button.set_child(Adw.ButtonContent(
                icon_name="audio-input-microphone-symbolic", label=_("Falar")))

    def toast(self, message: str) -> None:
        self._toast.add_toast(Adw.Toast(title=GLib.markup_escape_text(message), timeout=4))

    def _persist_stats(self) -> None:
        if not self.session_id:
            return
        avg_acc = sum(self._acc_samples) / len(self._acc_samples) if self._acc_samples else 0.0
        avg_wpm = sum(self._wpm_samples) / len(self._wpm_samples) if self._wpm_samples else 0.0
        user_turns = sum(1 for t in self.turns if t.role in ("user", "shadow", "fluency"))
        self.app.db.update_speaking_session(
            self.session_id,
            turns_count=user_turns,
            words_spoken=self._total_words,
            avg_accuracy=avg_acc,
            avg_wpm=avg_wpm,
            duration_sec=self._total_duration,
        )
        self.emit("session-updated")

    def _voice_btn(self, text: str, title: str = "", slow: bool = False) -> Gtk.Button:
        icon = "audio-volume-high-symbolic"
        if title:
            btn = Gtk.Button(child=Adw.ButtonContent(icon_name=icon, label=title),
                             css_classes=["review-voice", "review-link"])
        else:
            btn = Gtk.Button(icon_name=icon, css_classes=["flat", "circular"],
                             valign=Gtk.Align.CENTER)
        tip = _("Ouvir devagar") if slow else _("Ouvir pronúncia")
        btn.set_tooltip_text(tip)

        def clicked(_b):
            if self._speaking_btn is btn:
                self.voice.stop()
                return
            self.player.stop()
            content = btn.get_child() if title else btn

            def finished(failed):
                self._speaking_btn = None
                content.set_icon_name(icon)
                btn.remove_css_class("speaking")
                if failed:
                    self.toast(_("Não foi possível reproduzir a voz em inglês neste dispositivo."))

            self.voice.speak(text, slow, finished)
            self._speaking_btn = btn
            content.set_icon_name("media-playback-stop-symbolic")
            btn.add_css_class("speaking")

        btn.connect("clicked", clicked)
        return btn

    def _clip_btn(self, wav_bytes: bytes, title: str = "") -> Gtk.Button:
        icon = "media-playback-start-symbolic"
        label_text = title or _("Minha voz")
        btn = Gtk.Button(
            child=Adw.ButtonContent(icon_name=icon, label=label_text),
            css_classes=["pill", "speaking-replay"],
        )

        def clicked(_b):
            if self._playing_clip_btn is btn:
                self.player.stop()
                return
            self.voice.stop()
            content = btn.get_child()

            def finished(failed):
                self._playing_clip_btn = None
                content.set_icon_name(icon)
                btn.remove_css_class("speaking")
                if failed:
                    self.toast(_("Não foi possível reproduzir a gravação."))

            self.player.play(wav_bytes, finished)
            self._playing_clip_btn = btn
            content.set_icon_name("media-playback-stop-symbolic")
            btn.add_css_class("speaking")

        btn.connect("clicked", clicked)
        return btn

    def _save_card_button(self, term: str, meaning: str, tip: str = "",
                          sentence: str = "", *, episode_id: str = "",
                          start: float = 0.0, end: float = 0.0) -> Gtk.Button:
        btn = Gtk.Button(
            child=Adw.ButtonContent(icon_name="starred-symbolic", label=_("Salvar no caderno")),
            css_classes=["pill", "review-link"],
            halign=Gtk.Align.START,
        )

        def on_click(_b):
            self.app.db.save_speaking_expression(
                term, meaning, tip, sentence,
                episode_id=episode_id, start=start, end=end,
            )
            btn.set_sensitive(False)
            btn.set_css_classes(["pill", "study-saved"])
            btn.set_child(Adw.ButtonContent(
                icon_name="object-select-symbolic", label=_("Salvo no caderno")))
            self.toast(_("Expressão salva no caderno e nos flashcards."))

        btn.connect("clicked", on_click)
        return btn

    def _render_chips(self) -> None:
        if self._chips_box is None:
            return
        clear(self._chips_box)
        for target in self.targets:
            used = target.term in self.used_targets
            box = Gtk.Box(spacing=5, css_classes=["speaking-chip", *(["used"] if used else [])])
            if used:
                box.append(Gtk.Image(icon_name="object-select-symbolic"))
            box.append(label(target.term, ("caption-heading",)))
            if target.meaning:
                box.set_tooltip_text(target.meaning)
            self._chips_box.append(box)

    def _record_target_hits(self, text: str, ai_hits: list[str] | None = None) -> list[str]:
        found = set(detect_used_targets(text, self.targets))
        for item in (ai_hits or []):
            found.add(item)
        new_hits = [t for t in found if t not in self.used_targets]
        if new_hits:
            self.used_targets.update(new_hits)
            self._render_chips()
        return sorted(found)

    def _ai_error_message(self, error: BaseException) -> str:
        status = getattr(error, "status", None)
        if status in (401, 403):
            return _("Confira a chave do OpenRouter nas Preferências.")
        if status == 402:
            return _("Saldo insuficiente no OpenRouter.")
        if status == 429 or isinstance(error, TimeoutError):
            return _("O OpenRouter está ocupado. Tente novamente em instantes.")
        return str(error) or _("Não foi possível obter resposta da IA.")

    def _open_ai_prefs(self) -> None:
        from .preferences import PreferencesDialog

        prefs = PreferencesDialog("ai")
        prefs.present(self)

    def _make_mic_controls(self, include_text: bool = False) -> Gtk.Box:
        wrap = _column(8)
        row = Gtk.Box(spacing=10, valign=Gtk.Align.CENTER)
        self._mic_button = Gtk.Button(
            child=Adw.ButtonContent(icon_name="audio-input-microphone-symbolic", label=_("Falar")),
            css_classes=["pill", "suggested-action", "speaking-mic-btn"],
        )
        self._mic_button.connect("clicked", lambda *_: self._toggle_record())
        row.append(self._mic_button)

        meter = _column(3, hexpand=True, valign=Gtk.Align.CENTER)
        self.level_bar.set_value(0.0)
        meter.append(self.level_bar)
        status_line = Gtk.Box(spacing=8)
        self._mic_label.set_hexpand(True)
        status_line.append(self._mic_label)
        self._clock_label.set_text("0:00")
        status_line.append(self._clock_label)
        meter.append(status_line)
        row.append(meter)
        wrap.append(row)

        if include_text:
            text_row = Gtk.Box(spacing=8)
            self._entry = Gtk.Entry(
                placeholder_text=_("Ou escreva sua resposta em inglês…"),
                hexpand=True,
            )
            self._entry.connect("activate", lambda *_: self._send_text())
            send_btn = Gtk.Button(
                icon_name="mail-send-symbolic",
                tooltip_text=_("Enviar mensagem"),
                css_classes=["pill"],
            )
            send_btn.connect("clicked", lambda *_: self._send_text())
            text_row.append(self._entry)
            text_row.append(send_btn)
            wrap.append(text_row)
        return wrap

    def _toggle_record(self) -> None:
        if self._busy:
            return
        if self.recorder.is_recording:
            self._stop_timer()
            clip = self.recorder.stop()
            if clip is None or clip.duration < 0.25:
                self.toast(_("Gravação muito curta. Segure um pouco mais ao falar."))
                return
            if not clip.has_speech:
                self.toast(_("Pouco áudio detectado. Confira seu microfone e tente novamente."))
            self._handle_recorded_clip(clip)
            return

        self.voice.stop()
        self.player.stop()
        self._pause_podcast()
        if self.recorder.start():
            countdown = FLUENCY_ROUNDS[self._fluency_round] if self.mode == "fluency" else 0
            self._mic_label.set_text(_("Ouvindo… clique em Parar quando terminar."))
            self._start_timer(countdown=countdown)

    def _handle_recorded_clip(self, clip) -> None:
        self._mic_label.set_text("")
        if self.mode == "shadowing":
            self._process_shadow_clip(clip)
        elif self.mode == "fluency":
            self._process_fluency_clip(clip)
        else:
            self._process_conversation_clip(clip)

    # -- Mode 1: AI Conversation -----------------------------------------------------

    def _build_conversation(self) -> None:
        clear(self.body)
        clear(self.footer)
        self.set_title(f"{_('Conversa com IA')}  ·  {self.level}  ·  {_scenario_label(self.scenario)}")
        self.progress.set_visible(False)
        self._summary_btn.set_visible(self.app.ai.configured)

        if not self.app.ai.configured:
            page = Adw.StatusPage(
                icon_name="audio-input-microphone-symbolic",
                title=_("Conecte o OpenRouter para conversar com IA"),
                description=_("A conversa guiada usa sua própria chave do OpenRouter para transcrever "
                              "sua voz e responder em inglês. Sem IA, você pode praticar com "
                              "Shadowing e Fluência 3-2-1 usando áudio offline."),
            )
            actions = Gtk.Box(spacing=10, halign=Gtk.Align.CENTER)
            prefs = Gtk.Button(label=_("Configurações de IA e OpenRouter"),
                               css_classes=["pill", "suggested-action"])
            prefs.connect("clicked", lambda *_: self._open_ai_prefs())
            actions.append(prefs)
            shadow = Gtk.Button(label=_("Ir para Shadowing"), css_classes=["pill"])
            shadow.connect("clicked", lambda *_: self._switch_mode("shadowing"))
            actions.append(shadow)
            page.set_child(actions)
            self.body.append(page)
            self.footer.set_visible(False)
            return

        self.footer.set_visible(True)
        if self.targets:
            header_box = _column(6, css_classes=["card", "speaking-targets-card"])
            header_box.append(label(_("Use estas expressões do seu caderno"), ("caption-heading", "dim-label")))
            self._chips_box = Gtk.FlowBox(
                selection_mode=Gtk.SelectionMode.NONE,
                row_spacing=6, column_spacing=6,
                max_children_per_line=6,
                homogeneous=False,
            )
            self._render_chips()
            header_box.append(self._chips_box)
            self.body.append(header_box)

        self._chat_box = _column(12, css_classes=["speaking-chat"])
        self.body.append(self._chat_box)

        hint_bar = _column(6)
        hint_toggle = Gtk.ToggleButton(
            child=Adw.ButtonContent(icon_name="dialog-information-symbolic",
                                    label=_("Preciso de ajuda")),
            css_classes=["flat", "caption"],
            halign=Gtk.Align.START,
        )
        self._hint_revealer = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        self._hint_label = label("", ("caption", "speaking-hint"), wrap=True, selectable=True)
        self._hint_revealer.set_child(self._hint_label)
        hint_toggle.connect("toggled", lambda btn: self._hint_revealer.set_reveal_child(btn.get_active()))
        hint_bar.append(hint_toggle)
        hint_bar.append(self._hint_revealer)
        self.footer.append(hint_bar)

        self.footer.append(self._make_mic_controls(include_text=True))
        self._request_conversation_turn("")

    def _switch_mode(self, mode: str) -> None:
        self.recorder.cancel()
        self.player.stop()
        self.voice.stop()
        self.mode = mode
        if mode == "shadowing":
            self._build_shadowing()
        elif mode == "fluency":
            self._build_fluency()
        else:
            self._build_conversation()

    def _set_busy(self, busy: bool, text: str = "") -> None:
        self._busy = busy
        if self._mic_button is not None:
            self._mic_button.set_sensitive(not busy)
        if self._entry is not None:
            self._entry.set_sensitive(not busy)
        if self._mic_label is not None:
            self._mic_label.set_text(text)

    def _send_text(self) -> None:
        if self._busy or self._entry is None:
            return
        text = self._entry.get_text().strip()
        if not text:
            return
        self._entry.set_text("")
        self._append_user_bubble(text)
        self._request_conversation_turn(text)

    def _process_conversation_clip(self, clip) -> None:
        self._set_busy(True, _("Transcrevendo sua fala…"))

        def done(result):
            text = " ".join(seg.text for seg in result.segments).strip()
            if not text:
                self._set_busy(False, "")
                self.toast(_("Não foi possível entender o áudio. Tente falar mais perto do microfone."))
                return
            self._append_user_bubble(text, wav_bytes=clip.wav_bytes, duration=clip.duration)
            self._request_conversation_turn(text)

        def failed(error):
            self._set_busy(False, "")
            self.toast(self._ai_error_message(error))

        self.app.transcription.transcribe_voice(
            clip.wav_bytes, language="en", on_done=done, on_error=failed)

    def _append_user_bubble(self, text: str, *, wav_bytes: bytes | None = None,
                            duration: float = 0.0) -> Gtk.Box:
        wpm = calculate_wpm(text, duration) if duration else 0
        self._total_words += word_count(text)
        self._total_duration += duration
        if wpm:
            self._wpm_samples.append(wpm)
        hits = self._record_target_hits(text)
        turn = self.app.db.add_speaking_turn(
            self.session_id, "user", text, wpm=wpm, duration_sec=duration)
        self.turns.append(turn)
        self.history.append({"role": "user", "text": text})
        if wav_bytes:
            self._clips[turn.id] = wav_bytes
        self._persist_stats()

        outer = _column(6, css_classes=["speaking-bubble-wrap", "user"], halign=Gtk.Align.END)
        bubble = _column(6, css_classes=["speaking-bubble", "user"])
        bubble.append(label(text, ("speaking-bubble-text",), wrap=True, selectable=True,
                            max_width_chars=48))
        meta = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        if hits:
            meta.append(label(
                ngettext("1 expressão usada", "{n} expressões usadas", len(hits)).format(n=len(hits)),
                ("caption", "success"),
            ))
        if wpm:
            meta.append(label(_("{n} ppm").format(n=wpm), ("caption", "dim-label", "numeric")))
        if wav_bytes:
            meta.append(self._clip_btn(wav_bytes, _("Minha voz")))
        bubble.append(meta)
        outer.append(bubble)
        self._chat_box.append(outer)
        reveal_after_layout(self.scroll, outer)
        return outer

    def _append_tutor_bubble(self, result) -> None:
        turn = self.app.db.add_speaking_turn(
            self.session_id,
            "assistant",
            result.reply,
            translation=result.reply_translation,
            better_way=result.better_way,
            feedback_note=result.feedback_note,
            save_term=result.save_term,
            save_meaning=result.save_meaning,
        )
        self.turns.append(turn)
        self.history.append({"role": "assistant", "text": result.reply})
        if result.used_targets:
            self._record_target_hits("", result.used_targets)
        if result.hint:
            self._last_hint = result.hint
            if self._hint_label is not None:
                self._hint_label.set_text(_("Sugestão: {hint}").format(hint=result.hint))

        if result.better_way or result.feedback_note or result.save_term:
            fb = _column(6, css_classes=["speaking-feedback"])
            fb.append(label(_("Dica para soar mais natural"), ("caption-heading", "accent")))
            if result.better_way:
                fb.append(label(result.better_way, ("heading",), wrap=True, selectable=True))
            if result.feedback_note:
                fb.append(label(result.feedback_note, ("caption",), wrap=True, selectable=True))
            if result.save_term and result.save_meaning:
                fb.append(self._save_card_button(
                    result.save_term, result.save_meaning,
                    result.feedback_note, result.better_way or result.reply,
                ))
            self._chat_box.append(fb)

        outer = _column(6, css_classes=["speaking-bubble-wrap", "assistant"], halign=Gtk.Align.START)
        bubble = _column(8, css_classes=["speaking-bubble", "assistant"])
        bubble.append(label(result.reply, ("speaking-bubble-text",), wrap=True, selectable=True,
                            max_width_chars=52))

        if result.reply_translation:
            tr_rev = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
            tr_rev.set_child(label(result.reply_translation, ("caption", "dim-label"),
                                   wrap=True, selectable=True))
        else:
            tr_rev = None

        controls = Gtk.Box(spacing=6)
        listen_btn = self._voice_btn(result.reply, _("Ouvir"))
        controls.append(listen_btn)
        controls.append(self._voice_btn(result.reply, _("Devagar"), slow=True))
        if tr_rev is not None:
            tr_btn = Gtk.ToggleButton(label=_("Traduzir"), css_classes=["flat", "caption"])
            tr_btn.connect("toggled", lambda btn: tr_rev.set_reveal_child(btn.get_active()))
            controls.append(tr_btn)
        bubble.append(controls)
        if tr_rev is not None:
            bubble.append(tr_rev)
        outer.append(bubble)
        self._chat_box.append(outer)
        reveal_after_layout(self.scroll, outer)

        if self.app.db.get_setting("speaking_autoplay", True):
            listen_btn.emit("clicked")

    def _request_conversation_turn(self, user_message: str) -> None:
        self._set_busy(True, _("Pensando em uma resposta…"))
        target_terms = [t.term for t in self.targets]

        def done(result):
            self._set_busy(False, "")
            self._append_tutor_bubble(result)

        def failed(error):
            self._set_busy(False, "")
            self.toast(self._ai_error_message(error))

        self.app.transcription.speaking_turn(
            history=self.history[:-1] if user_message else [],
            user_message=user_message,
            targets=target_terms,
            level=self.level,
            scenario=self.scenario,
            feedback_mode=self.feedback_mode,
            on_done=done,
            on_error=failed,
        )

    # -- Mode 2: Guided Shadowing ----------------------------------------------------

    def _build_shadowing(self) -> None:
        clear(self.body)
        clear(self.footer)
        self._summary_btn.set_visible(False)
        if not self.targets:
            self.body.append(Adw.StatusPage(
                icon_name="accessories-dictionary-symbolic",
                title=_("Nenhuma frase selecionada"),
                description=_("Salve frases no caderno ou escolha outro podcast."),
            ))
            self.footer.set_visible(False)
            return

        self.footer.set_visible(True)
        idx = self._shadow_index
        total = len(self.targets)
        target = self.targets[idx]
        phrase = target.context.strip() or target.term.strip()

        self.set_title(f"{_('Shadowing')}  ·  {_('{done} de {total}').format(done=idx + 1, total=total)}")
        self.progress.set_visible(True)
        self.progress.set_fraction((idx + 1) / total)

        card = _column(14, css_classes=["card", "review-face"], vexpand=False)
        card.append(_center(_("Ouça, repita no mesmo ritmo e compare sua fala"), "caption-heading", "dim-label"))
        card.append(_center(phrase, "review-phrase" if len(phrase) > 36 else "review-term"))
        if target.translation:
            tr_rev = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
            tr_rev.set_child(_center(target.translation, "dim-label"))
            tr_btn = Gtk.ToggleButton(label=_("Mostrar tradução"), css_classes=["flat", "caption"],
                                      halign=Gtk.Align.CENTER)
            tr_btn.connect("toggled", lambda btn: tr_rev.set_reveal_child(btn.get_active()))
            card.append(tr_btn)
            card.append(tr_rev)

        audio_row = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        audio_row.append(self._voice_btn(phrase, _("Ouvir")))
        audio_row.append(self._voice_btn(phrase, _("Devagar"), slow=True))
        if target.episode_id and target.end > target.start:
            ep = self.app.db.get_episode(target.episode_id)
            if ep and (ep.audio_url or ep.is_downloaded):
                clip_btn = Gtk.Button(
                    child=Adw.ButtonContent(icon_name="media-playback-start-symbolic",
                                            label=_("Trecho do podcast")),
                    css_classes=["review-voice", "review-link"],
                )
                clip_btn.connect("clicked", lambda *_: self.app.playback.play_episode(ep, start_at=target.start))
                audio_row.append(clip_btn)
        card.append(audio_row)
        self.body.append(card)

        self._shadow_result = _column(10)
        self.body.append(self._shadow_result)

        self.footer.append(self._make_mic_controls(include_text=False))
        nav = Gtk.Box(spacing=8, homogeneous=True)
        prev_btn = Gtk.Button(label=_("Anterior"), css_classes=["pill"], sensitive=idx > 0)
        prev_btn.connect("clicked", lambda *_: self._move_shadow(-1))
        next_btn = Gtk.Button(
            label=_("Próxima frase") if idx + 1 < total else _("Concluir"),
            css_classes=["pill"],
        )
        next_btn.connect("clicked", lambda *_: self._move_shadow(1))
        nav.append(prev_btn)
        nav.append(next_btn)
        self.footer.append(nav)

    def _move_shadow(self, delta: int) -> None:
        self.recorder.cancel()
        self.player.stop()
        self.voice.stop()
        nxt = self._shadow_index + delta
        if nxt < 0:
            return
        if nxt >= len(self.targets):
            self._persist_stats()
            self.toast(_("Sessão de shadowing concluída!"))
            self.close()
            return
        self._shadow_index = nxt
        self._build_shadowing()

    def _process_shadow_clip(self, clip) -> None:
        self._shadow_clip = clip.wav_bytes
        self._shadow_duration = clip.duration
        target = self.targets[self._shadow_index]
        expected = target.context.strip() or target.term.strip()

        clear(self._shadow_result)
        box = _column(10, css_classes=["card", "speaking-shadow-result"])
        top = Gtk.Box(spacing=8, valign=Gtk.Align.CENTER)
        top.append(label(_("Sua tentativa"), ("heading",)))
        top.append(Gtk.Box(hexpand=True))
        self._shadow_replay_btn = self._clip_btn(clip.wav_bytes, _("Ouvir minha gravação"))
        top.append(self._shadow_replay_btn)
        box.append(top)

        if not self.app.ai.configured:
            box.append(label(
                _("Ouça sua gravação e compare o ritmo e a entonação com o modelo. "
                  "Conecte o OpenRouter para receber avaliação palavra por palavra."),
                ("caption", "dim-label"), wrap=True,
            ))
            turn = self.app.db.add_speaking_turn(
                self.session_id, "shadow", "", target_text=expected, duration_sec=clip.duration)
            self.turns.append(turn)
            self._total_duration += clip.duration
            self._persist_stats()
            self._shadow_result.append(box)
            return

        spinner_row = Gtk.Box(spacing=8)
        spinner_row.append(Adw.Spinner(width_request=18, height_request=18))
        spinner_row.append(label(_("Comparando sua pronúncia…"), ("dim-label",)))
        box.append(spinner_row)
        self._shadow_result.append(box)
        self._set_busy(True, _("Analisando…"))

        def done(result):
            self._set_busy(False, "")
            box.remove(spinner_row)
            spoken = " ".join(seg.text for seg in result.segments).strip()
            if not spoken:
                box.append(label(_("Não foi possível identificar palavras no áudio."), ("dim-label",)))
                return
            align = align_utterance(expected, spoken, clip.duration)
            self._total_words += align.spoken_count
            self._total_duration += clip.duration
            self._acc_samples.append(align.accuracy)
            if align.wpm:
                self._wpm_samples.append(align.wpm)
            turn = self.app.db.add_speaking_turn(
                self.session_id, "shadow", spoken, target_text=expected,
                accuracy=align.accuracy, wpm=align.wpm, duration_sec=clip.duration,
            )
            self.turns.append(turn)
            self._persist_stats()

            badges = Gtk.Box(spacing=8)
            acc_cls = "success" if align.accuracy >= 85 else ("warning" if align.accuracy >= 60 else "error")
            badges.append(label(_("{n}% de precisão").format(n=int(round(align.accuracy))),
                                ("transcript-status-pill", acc_cls, "numeric")))
            if align.wpm:
                badges.append(label(_("{n} ppm").format(n=align.wpm),
                                    ("transcript-status-pill", "numeric")))
            box.append(badges)

            diff_label = label("", ("speaking-diff",), wrap=True, selectable=True)
            diff_label.set_markup(align.markup)
            box.append(diff_label)
            box.append(label(_("O que foi ouvido: {text}").format(text=spoken),
                             ("caption", "dim-label"), wrap=True, selectable=True))
            reveal_after_layout(self.scroll, box)

        def failed(error):
            self._set_busy(False, "")
            box.remove(spinner_row)
            box.append(label(self._ai_error_message(error), ("warning", "caption"), wrap=True))

        self.app.transcription.transcribe_voice(
            clip.wav_bytes, language="en", on_done=done, on_error=failed)

    # -- Mode 3: Fluency 3-2-1 -------------------------------------------------------

    def _build_fluency(self) -> None:
        clear(self.body)
        clear(self.footer)
        self._summary_btn.set_visible(self.app.ai.configured and bool(self.turns))
        self.set_title(f"{_('Fluência 3-2-1')}  ·  {self.level}")
        self.progress.set_visible(True)
        self.progress.set_fraction(0.0)
        self.footer.set_visible(True)

        stepper = Gtk.Box(spacing=8, homogeneous=True)
        for i, secs in enumerate(FLUENCY_ROUNDS):
            cls = ["speaking-round"]
            if i == self._fluency_round:
                cls.append("active")
            elif i < len(self._fluency_results):
                cls.append("done")
            pill = _column(2, css_classes=cls)
            pill.append(_center(_("Rodada {n}").format(n=i + 1), "caption-heading"))
            pill.append(_center(format_clock(secs), "title-3", "numeric"))
            if i < len(self._fluency_results) and self._fluency_results[i].wpm:
                pill.append(_center(_("{n} ppm").format(n=self._fluency_results[i].wpm), "caption", "accent"))
            stepper.append(pill)
        self.body.append(stepper)

        prompt_card = _column(10, css_classes=["card", "review-hero"])
        prompt_card.append(label(_("Fale sobre estes trechos dos seus podcasts"), ("heading",)))
        if self.targets:
            prompt_card.append(label(
                _("Explique com suas palavras o que você entendeu, dê um exemplo pessoal e tente usar as expressões abaixo."),
                ("caption", "dim-label"), wrap=True,
            ))
            self._chips_box = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE,
                                          row_spacing=6, column_spacing=6, max_children_per_line=6)
            self._render_chips()
            prompt_card.append(self._chips_box)
        self._fluency_timer_label = _center(format_clock(FLUENCY_ROUNDS[self._fluency_round]),
                                            "review-term", "numeric")
        prompt_card.append(self._fluency_timer_label)
        self.body.append(prompt_card)

        self._fluency_result = _column(10)
        self.body.append(self._fluency_result)
        self._render_fluency_history()

        self.footer.append(self._make_mic_controls(include_text=False))

    def _render_fluency_history(self) -> None:
        clear(self._fluency_result)
        for i, entry in enumerate(self._fluency_results):
            card = _column(6, css_classes=["card", "speaking-shadow-result"])
            top = Gtk.Box(spacing=8)
            top.append(label(_("Rodada {n}").format(n=i + 1), ("heading",)))
            if entry.wpm:
                top.append(label(_("{n} ppm").format(n=entry.wpm), ("transcript-status-pill", "numeric")))
            top.append(Gtk.Box(hexpand=True))
            top.append(self._clip_btn(entry.wav_bytes, _("Ouvir")))
            card.append(top)
            if entry.transcript:
                card.append(label(entry.transcript, ("caption", "dim-label"), wrap=True, selectable=True))
            self._fluency_result.append(card)

    def _process_fluency_clip(self, clip) -> None:
        entry = _RecordedEntry(wav_bytes=clip.wav_bytes, duration=clip.duration)
        round_idx = self._fluency_round
        self._total_duration += clip.duration

        def finish_round() -> None:
            self._fluency_results.append(entry)
            turn = self.app.db.add_speaking_turn(
                self.session_id, "fluency", entry.transcript,
                target_text=f"round-{round_idx + 1}",
                wpm=entry.wpm, duration_sec=clip.duration,
            )
            self.turns.append(turn)
            self._persist_stats()
            if round_idx + 1 < len(FLUENCY_ROUNDS):
                self._fluency_round = round_idx + 1
                self._build_fluency()
            else:
                self._build_fluency_complete()

        if not self.app.ai.configured:
            finish_round()
            return

        self._set_busy(True, _("Transcrevendo rodada…"))

        def done(result):
            self._set_busy(False, "")
            spoken = " ".join(seg.text for seg in result.segments).strip()
            entry.transcript = spoken
            entry.wpm = calculate_wpm(spoken, clip.duration)
            hits = self._record_target_hits(spoken)
            entry.hits = len(hits)
            self._total_words += word_count(spoken)
            if entry.wpm:
                self._wpm_samples.append(entry.wpm)
            finish_round()

        def failed(error):
            self._set_busy(False, "")
            self.toast(self._ai_error_message(error))
            finish_round()

        self.app.transcription.transcribe_voice(
            clip.wav_bytes, language="en", on_done=done, on_error=failed)

    def _build_fluency_complete(self) -> None:
        clear(self.body)
        clear(self.footer)
        self.progress.set_fraction(1.0)
        self.body.append(_center(_("Excelente trabalho!"), "title-1"))
        self.body.append(_center(
            _("Você completou as 3 rodadas de fluência (90s, 60s e 45s)."), "dim-label"))
        self._fluency_result = _column(10)
        self.body.append(self._fluency_result)
        self._render_fluency_history()

        actions = Gtk.Box(spacing=10, homogeneous=True)
        if self.app.ai.configured and any(t.text for t in self.turns):
            summary_btn = Gtk.Button(label=_("Gerar resumo com IA"), css_classes=["pill", "suggested-action"])
            summary_btn.connect("clicked", lambda *_: self._finish_summary())
            actions.append(summary_btn)
        close_btn = Gtk.Button(label=_("Concluir"), css_classes=["pill"])
        close_btn.connect("clicked", lambda *_: self.close())
        actions.append(close_btn)
        self.footer.append(actions)

    # -- AI Summary ------------------------------------------------------------------

    def _finish_summary(self) -> None:
        if self._busy or not self.app.ai.configured:
            return
        if not any(t.text.strip() for t in self.turns if t.role in ("user", "fluency", "shadow")):
            self.toast(_("Fale pelo menos uma frase antes de pedir o resumo."))
            return
        self._summary_btn.set_visible(False)
        clear(self.body)
        clear(self.footer)
        self.progress.set_visible(False)
        wait_box = _column(10, valign=Gtk.Align.CENTER, vexpand=True)
        wait_box.append(Adw.Spinner(width_request=28, height_request=28, halign=Gtk.Align.CENTER))
        wait_box.append(_center(_("Preparando o resumo da sua sessão…"), "dim-label"))
        self.body.append(wait_box)
        self._set_busy(True, "")

        payload = [{"role": t.role, "text": t.text} for t in self.turns if t.text.strip()]

        def done(summary):
            self._set_busy(False, "")
            saved = {
                "overview": summary.overview,
                "strengths": summary.strengths,
                "improvements": summary.improvements,
                "corrections": [list(c) for c in summary.corrections],
                "suggested_cards": [list(c) for c in summary.suggested_cards],
            }
            self.app.db.update_speaking_session(self.session_id, summary=saved)
            self._render_summary(summary)

        def failed(error):
            self._set_busy(False, "")
            self.toast(self._ai_error_message(error))
            self._switch_mode(self.mode)

        self.app.transcription.speaking_summary(
            mode=self.mode,
            level=self.level,
            turns=payload,
            targets=[t.term for t in self.targets],
            on_done=done,
            on_error=failed,
        )

    def _render_summary(self, summary) -> None:
        clear(self.body)
        clear(self.footer)
        self.set_title(_("Resumo da sessão"))

        hero = _column(8, css_classes=["card", "review-hero"])
        hero.append(label(_("Feedback da sua prática"), ("title-2",)))
        hero.append(label(summary.overview, wrap=True, selectable=True))
        self.body.append(hero)

        if summary.strengths:
            s_card = _column(6, css_classes=["card", "review-tools"])
            s_card.append(label(_("Pontos fortes"), ("heading", "success")))
            for item in summary.strengths:
                s_card.append(label(f"• {item}", wrap=True))
            self.body.append(s_card)

        if summary.improvements:
            i_card = _column(6, css_classes=["card", "review-tools"])
            i_card.append(label(_("O que melhorar"), ("heading", "warning")))
            for item in summary.improvements:
                i_card.append(label(f"• {item}", wrap=True))
            self.body.append(i_card)

        if summary.corrections:
            c_card = _column(10, css_classes=["card", "review-tools"])
            c_card.append(label(_("Sugestões de naturalidade"), ("heading", "accent")))
            for said, better, why in summary.corrections:
                row = _column(3, css_classes=["english-term"])
                row.append(label(_("Você disse: {text}").format(text=said), ("caption", "dim-label"), wrap=True))
                row.append(label(_("Mais natural: {text}").format(text=better), ("heading",), wrap=True))
                if why:
                    row.append(label(why, ("caption",), wrap=True))
                c_card.append(row)
            self.body.append(c_card)

        if summary.suggested_cards:
            cards_box = _column(10, css_classes=["card", "review-tools"])
            cards_box.append(label(_("Salvar nos flashcards"), ("heading",)))
            for term, meaning, tip in summary.suggested_cards:
                row = _column(4, css_classes=["english-term"])
                row.append(label(term, ("heading",), wrap=True))
                row.append(label(meaning, wrap=True))
                if tip:
                    row.append(label(tip, ("caption", "dim-label"), wrap=True))
                row.append(self._save_card_button(term, meaning, tip, term))
                cards_box.append(row)
            self.body.append(cards_box)

        done_btn = Gtk.Button(label=_("Concluir"), css_classes=["pill", "suggested-action"])
        done_btn.connect("clicked", lambda *_: self.close())
        self.footer.append(done_btn)

    def _key_pressed(self, _controller, keyval, _code, state) -> bool:
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.META_MASK):
            return False
        focus = self.get_focus()
        if isinstance(focus, (Gtk.Editable, Gtk.Text)):
            return False
        if self.mode == "shadowing" and self.targets and keyval in (Gdk.KEY_r, Gdk.KEY_d):
            target = self.targets[self._shadow_index]
            phrase = target.context.strip() or target.term.strip()
            self.voice.speak(phrase, keyval == Gdk.KEY_d, lambda *_: None)
            return True
        if keyval == Gdk.KEY_Escape and self.recorder.is_recording:
            self.recorder.cancel()
            return True
        return False
