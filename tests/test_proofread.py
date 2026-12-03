"""Proofreading exercises ("mark every word with a mistake"): finding them, and what the AI is asked."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from czgram import ai, proofread  # noqa: E402
from czgram.analyze import analyze  # noqa: E402
from czgram.htmlread import to_lines  # noqa: E402
from czgram.watch import Bulk, Watcher  # noqa: E402

PAGE = open(os.path.join(HERE, "proofread_page.html"), encoding="utf-8").read()
PASSAGE = "Děti si hráli na zahradě a psy štěkali na kolemjdoucí. Maminka řekla že oběd bude brzy."


class Finding(unittest.TestCase):
    def test_page_code(self):
        item = proofread.find(to_lines(PAGE), "cs")
        self.assertEqual(item["kind"], "proofread")
        self.assertEqual(item["line"], PASSAGE)
        self.assertTrue(item["instruction"].startswith("Označte všechna slova"))
        self.assertEqual(item["title"], proofread.TITLE["cs"])

    def test_the_analyzer_returns_it_alone(self):
        items = analyze(to_lines(PAGE), "en")
        self.assertEqual([i["kind"] for i in items], ["proofread"])

    def test_wrapped_screenshot_lines(self):
        lines = ["Umímeto Čeština", "Označte slova s chybou.", "Děti si hráli na zahradě a psy",
                 "štěkali na kolemjdoucí. Maminka řekla že", "oběd bude brzy.", "Vyhodnoť"]
        self.assertEqual(proofread.find(lines)["line"], PASSAGE)

    def test_other_wordings(self):
        for instruction in ("Najděte chyby v textu.", "Vyberte chybně napsaná slova.",
                            "Klikněte na slova, která jsou napsaná nesprávně."):
            self.assertIsNotNone(proofread.find([instruction, PASSAGE]), instruction)

    def test_not_a_proofreading_page(self):
        for lines in (["Označte správnou odpověď.", "Maminka b_dlí doma."],
                      ["Kde je chyba? Doplňte i/y.", "Maminka b_dlí doma."],
                      ["Označte slova s chybou.", "Vyhodnoť"]):
            self.assertIsNone(proofread.find(lines), lines)

    def test_quick_mode_shows_it_once(self):
        w = Watcher("cs")
        reply = {"frames": [PAGE], "title": "Korektury"}
        self.assertIsNone(w.feed(reply))  # must hold for a second poll
        self.assertEqual([i["kind"] for i in w.feed(reply)], ["proofread"])
        self.assertIsNone(w.feed(reply))  # unchanged: nothing new

    def test_not_a_bulk_set(self):
        self.assertEqual(Bulk("cs").look({"url": "u", "frames": [PAGE]}), [])


class Prompt(unittest.TestCase):
    def test_instruction_and_passage_reach_the_ai(self):
        item = proofread.find(to_lines(PAGE), "en")
        prompt, system = ai.build_proofread(dict(item, exercise="Korektury"), "cs")
        self.assertIn("Instruction: Označte všechna slova", prompt)
        self.assertIn("Passage: " + PASSAGE, prompt)
        self.assertIn("mark the word just before the missing comma", system)
        self.assertIn("shoda přísudku s podmětem", system)
        self.assertIn("Write the rules in Czech", system)


if __name__ == "__main__":
    unittest.main()
