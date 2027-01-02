"""Evidence-based speaking pedagogy helpers: targets, alignment, and session models.

Pure Python standard library — zero external dependencies.
Supports three complementary SLA methods:
  1. Conversation (Swain's Output Hypothesis + Long's Interaction Hypothesis + TBLT)
  2. Shadowing (Kadota's Shadowing + Schmidt's Noticing Hypothesis)
  3. Fluency 3-2-1 (Paul Nation's 4-3-2 shrinking-time technique)
"""

from __future__ import annotations

import difflib
import html
import random
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..i18n import N_

if TYPE_CHECKING:
    from .study_library import StudyLibrary

MODES: tuple[tuple[str, str, str], ...] = (
    ("conversation", N_("Conversa com IA"),
     N_("Diálogo por voz ou texto usando as expressões do seu caderno, com correções naturais e gentis.")),
    ("shadowing", N_("Shadowing"),
     N_("Ouça a frase modelo, grave sua voz e compare palavra por palavra para afiar ritmo e pronúncia.")),
    ("fluency", N_("Fluência 3-2-1"),
     N_("Fale sobre o mesmo tema em 3 rodadas mais curtas (90s, 60s e 45s) para ganhar automaticidade.")),
)

LEVELS: tuple[tuple[str, str], ...] = (
    ("A2", N_("A2 · Básico")),
    ("B1", N_("B1 · Intermediário")),
    ("B2", N_("B2 · Pós-intermediário")),
    ("C1", N_("C1 · Avançado")),
)

FEEDBACK_MODES: tuple[tuple[str, str], ...] = (
    ("immediate", N_("Suave a cada turno")),
    ("delayed", N_("Só no resumo final")),
)

SCENARIOS: tuple[tuple[str, str], ...] = (
    ("notebook", N_("Sobre seu caderno")),
    ("daily", N_("Dia a dia e café")),
    ("work", N_("Trabalho e tecnologia")),
    ("travel", N_("Viagens e imprevistos")),
    ("interview", N_("Apresentação e ideias")),
)

FLUENCY_ROUNDS: tuple[int, ...] = (90, 60, 45)

_STARTER_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("take it one step at a time", "ir um passo de cada vez",
     "We don’t need to rush today, let’s take it one step at a time."),
    ("figure it out", "descobrir como resolver",
     "Don’t worry about the details yet, we’ll figure it out as we go."),
    ("on the other hand", "por outro lado",
     "Working from home saves time; on the other hand, I miss the team."),
    ("make sure", "ter certeza / garantir",
     "Please make sure you listen carefully before you repeat the sentence."),
)


@dataclass(frozen=True)
class SpeakingTarget:
    term: str
    meaning: str = ""
    context: str = ""
    translation: str = ""
    episode_id: str = ""
    start: float = 0.0
    end: float = 0.0
    card_id: int | None = None
    note_id: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "term": self.term,
            "meaning": self.meaning,
            "context": self.context,
            "translation": self.translation,
            "episode_id": self.episode_id,
            "start": self.start,
            "end": self.end,
            "card_id": self.card_id,
            "note_id": self.note_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> SpeakingTarget:
        return cls(
            term=str(data.get("term") or ""),
            meaning=str(data.get("meaning") or ""),
            context=str(data.get("context") or ""),
            translation=str(data.get("translation") or ""),
            episode_id=str(data.get("episode_id") or ""),
            start=float(data.get("start") or 0.0),
            end=float(data.get("end") or 0.0),
            card_id=int(data["card_id"]) if isinstance(data.get("card_id"), int) else None,
            note_id=str(data.get("note_id") or ""),
        )


@dataclass(frozen=True)
class WordDiff:
    kind: str  # "match", "sub", "missing", "extra"
    expected: str = ""
    spoken: str = ""


@dataclass(frozen=True)
class AlignmentResult:
    accuracy: float
    wpm: int
    diffs: tuple[WordDiff, ...]
    markup: str
    expected_count: int
    spoken_count: int
    matched_count: int


@dataclass
class SpeakingTurn:
    id: int = 0
    session_id: str = ""
    role: str = "user"  # "user" | "assistant" | "shadow" | "fluency"
    text: str = ""
    translation: str = ""
    target_text: str = ""
    better_way: str = ""
    feedback_note: str = ""
    save_term: str = ""
    save_meaning: str = ""
    accuracy: float = 0.0
    wpm: float = 0.0
    duration_sec: float = 0.0
    created_at: int = 0


@dataclass
class SpeakingSession:
    id: str
    mode: str
    level: str = "B1"
    feedback_mode: str = "immediate"
    scenario: str = ""
    podcast_id: str = ""
    targets: list[SpeakingTarget] = field(default_factory=list)
    summary: dict[str, object] = field(default_factory=dict)
    turns_count: int = 0
    words_spoken: int = 0
    avg_accuracy: float = 0.0
    avg_wpm: float = 0.0
    duration_sec: float = 0.0
    created_at: int = 0
    updated_at: int = 0


_APOSTROPHES = str.maketrans({
    "\u2019": "'",
    "\u2018": "'",
    "\u02bc": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2014": " ",
    "\u2013": " ",
})
_EDGE_PUNCT = re.compile(r"^[^a-z0-9']+|[^a-z0-9']+$")


def normalize_tokens(text: str) -> list[str]:
    """Lowercase and normalize contractions while removing outer punctuation."""
    cleaned = text.translate(_APOSTROPHES).lower()
    tokens: list[str] = []
    for raw in cleaned.split():
        word = _EDGE_PUNCT.sub("", raw).strip("'")
        if word:
            tokens.append(word)
    return tokens


def word_count(text: str) -> int:
    return len(normalize_tokens(text))


def calculate_wpm(text: str, duration_sec: float) -> int:
    words = word_count(text)
    if not words or duration_sec <= 0.2:
        return 0
    return max(1, round(words * 60.0 / duration_sec))


def _display_tokens(text: str) -> list[str]:
    return [tok for tok in text.strip().split() if tok]


def align_utterance(expected: str, spoken: str, duration_sec: float = 0.0) -> AlignmentResult:
    """Compute a deterministic word-level diff and valid Pango markup for shadowing."""
    exp_display = _display_tokens(expected)
    spk_display = _display_tokens(spoken)
    exp_norm = ["".join(normalize_tokens(t)) for t in exp_display]
    spk_norm = ["".join(normalize_tokens(t)) for t in spk_display]

    # Drop empty punctuation-only display tokens so indices stay aligned.
    exp_pairs = [(d, n) for d, n in zip(exp_display, exp_norm) if n]
    spk_pairs = [(d, n) for d, n in zip(spk_display, spk_norm) if n]
    exp_d = [p[0] for p in exp_pairs]
    exp_n = [p[1] for p in exp_pairs]
    spk_d = [p[0] for p in spk_pairs]
    spk_n = [p[1] for p in spk_pairs]

    matcher = difflib.SequenceMatcher(a=exp_n, b=spk_n, autojunk=False)
    diffs: list[WordDiff] = []
    chunks: list[str] = []
    matched = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for i, j in zip(range(i1, i2), range(j1, j2)):
                matched += 1
                diffs.append(WordDiff("match", exp_d[i], spk_d[j]))
                chunks.append(f'<span foreground="#2ec27e"><b>{html.escape(exp_d[i])}</b></span>')
        elif tag == "replace":
            span = max(i2 - i1, j2 - j1)
            for k in range(span):
                has_e = i1 + k < i2
                has_s = j1 + k < j2
                if has_e and has_s:
                    e_word, s_word = exp_d[i1 + k], spk_d[j1 + k]
                    diffs.append(WordDiff("sub", e_word, s_word))
                    chunks.append(
                        f'<span foreground="#e5a50a"><b>{html.escape(e_word)}</b></span>'
                        f' <span size="small" alpha="70%">(<s>{html.escape(s_word)}</s>)</span>'
                    )
                elif has_e:
                    e_word = exp_d[i1 + k]
                    diffs.append(WordDiff("missing", e_word, ""))
                    chunks.append(f'<span foreground="#e01b24"><u>{html.escape(e_word)}</u></span>')
                else:
                    s_word = spk_d[j1 + k]
                    diffs.append(WordDiff("extra", "", s_word))
                    chunks.append(f'<span alpha="60%"><i>+{html.escape(s_word)}</i></span>')
        elif tag == "delete":
            for i in range(i1, i2):
                diffs.append(WordDiff("missing", exp_d[i], ""))
                chunks.append(f'<span foreground="#e01b24"><u>{html.escape(exp_d[i])}</u></span>')
        elif tag == "insert":
            for j in range(j1, j2):
                diffs.append(WordDiff("extra", "", spk_d[j]))
                chunks.append(f'<span alpha="60%"><i>+{html.escape(spk_d[j])}</i></span>')

    total = len(exp_n)
    accuracy = round((matched / total) * 100.0, 1) if total else (100.0 if not spk_n else 0.0)
    wpm = calculate_wpm(spoken, duration_sec)
    return AlignmentResult(
        accuracy=accuracy,
        wpm=wpm,
        diffs=tuple(diffs),
        markup=" ".join(chunks),
        expected_count=total,
        spoken_count=len(spk_n),
        matched_count=matched,
    )


def detect_used_targets(spoken_text: str, targets: list[SpeakingTarget]) -> list[str]:
    """Return target terms whose normalized token sequence appears in `spoken_text`."""
    spoken = normalize_tokens(spoken_text)
    if not spoken or not targets:
        return []
    hits: list[str] = []
    for target in targets:
        term_tokens = normalize_tokens(target.term)
        if not term_tokens:
            continue
        length = len(term_tokens)
        if any(spoken[i:i + length] == term_tokens for i in range(len(spoken) - length + 1)):
            hits.append(target.term)
            continue
        # Tolerate inflected single words (e.g. "ran" / "running" for phrasal stems? only exact >= 2).
        if length >= 2:
            joined = " ".join(spoken)
            if " ".join(term_tokens) in joined:
                hits.append(target.term)
    return hits


def select_targets(library: StudyLibrary, *, podcast_id: str = "", note_id: str = "",
                   limit: int = 4, shuffle: bool = False) -> list[SpeakingTarget]:
    """Pick speaking targets from the user's notebook, prioritizing difficult and due SRS cards."""
    chosen: list[SpeakingTarget] = []
    seen: set[str] = set()

    def add_card(card) -> None:
        key = " ".join(normalize_tokens(card.front))
        if not key or key in seen or len(chosen) >= limit:
            return
        seen.add(key)
        chosen.append(SpeakingTarget(
            term=card.front.strip(),
            meaning=card.back.strip(),
            context=(card.note.text or card.front).strip(),
            translation=(card.note.translation or "").strip(),
            episode_id=card.note.episode_id,
            start=card.note.start,
            end=card.note.end,
            card_id=card.id,
            note_id=card.note.id,
        ))

    if note_id:
        for card in library.cards(note_id=note_id):
            add_card(card)
        if not chosen:
            note = library.db.get_study_note(note_id)
            if note is not None:
                chosen.append(SpeakingTarget(
                    term=note.text.strip(),
                    meaning=note.translation.strip(),
                    context=note.text.strip(),
                    translation=note.translation.strip(),
                    episode_id=note.episode_id,
                    start=note.start,
                    end=note.end,
                    note_id=note.id,
                ))
        return chosen

    buckets = ("difficult", "due", "new", "")
    for status in buckets:
        if len(chosen) >= limit:
            break
        pool = library.cards(podcast_id=podcast_id, status=status)
        if shuffle:
            pool = list(pool)
            random.shuffle(pool)
        for card in pool:
            add_card(card)
            if len(chosen) >= limit:
                break

    if not chosen:
        starters = list(_STARTER_TARGETS)
        if shuffle:
            random.shuffle(starters)
        for term, meaning, context in starters[:limit]:
            chosen.append(SpeakingTarget(term=term, meaning=meaning, context=context))

    return chosen
