"""Proofreading exercises: "mark every word with a mistake" (Umíme's Označování, and the like).

The page shows an instruction and a passage whose every word can be clicked; nothing in the
passage is a gap. Found from plain text lines, so page code and screenshots both work: in a
screenshot the passage can wrap over several lines.
"""
import re

from .analyze import MAX_LINE

# "Označte všechna slova, ve kterých je pravopisná chyba." / "Vyberte slova s chybou." /
# "Najděte chyby v textu." / "Klikněte na chybně napsaná slova."
_INSTRUCTION = re.compile(
    r"^(?:označ|vyber|najd|najdi|klikn|oprav)\w*\b.{0,120}?\b(?:chyb\w*|chybn\w*|nesprávn\w*|špatn\w*)",
    re.I)
# Buttons and page parts that end the passage.
_STOP = re.compile(r"^(?:vyhodno\w*|zkontroluj\w*|kontrola|odeslat|hotovo|další|pokračovat|nápověda|"
                   r"o projektu|shrnutí a návody)\b", re.I)
_WORD = re.compile(r"[^\W\d_]+")
MAX_PASSAGE_LINES = 20

TITLE = {"cs": "Korektura: označte chyby", "en": "Proofreading: mark the mistakes"}
TEXT = {
    "cs": ("Projděte text slovo po slovu. Nejčastější chyby: i/y po obojetných souhláskách (vyjmenovaná "
           "slova), shoda přísudku s podmětem (kamínky odletovaly, psi běhali, města úpěla), mě/mně, "
           "s/z, velká písmena a čárky před vedlejšími větami (že, který, protože, když, aby). Chybí-li "
           "čárka, označte slovo před ní. Se zapnutými odpověďmi AI dostanete seznam slov k označení."),
    "en": ("Go through the text word by word. The usual mistakes: i/y after the 'either' consonants (listed "
           "words), past-tense agreement with the subject (kamínky odletovaly, psi běhali, města úpěla), "
           "mě/mně, s/z, capital letters, and commas before subordinate clauses (že, který, protože, když, "
           "aby). Where a comma is missing, mark the word before it. With AI answers on, you get the list "
           "of words to mark."),
}


def _prose(line):
    return len(_WORD.findall(line)) >= 3


def find(lines, lang="en"):
    """The proofreading item for a page, or None if the page isn't one."""
    clean = [" ".join(raw.split()) for raw in lines]
    for n, line in enumerate(clean):
        if not _INSTRUCTION.match(line):
            continue
        passage = []
        for nxt in clean[n + 1:n + 1 + MAX_PASSAGE_LINES]:
            if not nxt:
                continue
            if _STOP.match(nxt) or (passage and not _prose(nxt)):
                break
            if _prose(nxt):
                passage.append(nxt)
        text = " ".join(passage)
        if len(_WORD.findall(text)) < 4:
            continue
        if len(text) > MAX_LINE:
            text = text[:MAX_LINE].rsplit(" ", 1)[0]
        words = text.split()
        return {"kind": "proofread", "snippet": " ".join(words[:8]) + (" …" if len(words) > 8 else ""),
                "line": text, "instruction": line, "topic": "", "suggest": None,
                "title": TITLE[lang], "text": TEXT[lang], "hint": ""}
    return None
