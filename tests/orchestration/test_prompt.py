"""The model plane's table of cases for the prompt and the citations, run whole. The file is theirs, unchanged."""

import json
import os
import unittest

import place
from planeon_execution.orchestration import prompt


class PromptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(place.FIXTURES, "prompt-cases.json"), encoding="utf-8") as text:
            cls.table = json.load(text)

    def test_messages(self):
        self.assertEqual(len(self.table["messages"]), 10)
        for case in self.table["messages"]:
            passages = [(p["id"], p["text"] if "text" in p else p["repeat"][0] * p["repeat"][1]) for p in case["passages"]]
            with self.subTest(case["name"]):
                if "fails" in case:
                    with self.assertRaises(prompt.Refused) as no:
                        prompt.messages(case["question"], passages)
                    self.assertEqual(str(no.exception), case["fails"])
                    continue
                system, user = prompt.messages(case["question"], passages)
                self.assertEqual(system, {"role": "system", "content": self.table["system"]})
                self.assertEqual(user["role"], "user")
                self.assertEqual(len(user["content"]), case.get("userCharacters", len(user["content"])))
                self.assertEqual(user["content"], case.get("user", user["content"]))

    def test_cited(self):
        self.assertEqual(len(self.table["cited"]), 16)
        for case in self.table["cited"]:
            with self.subTest(case["answer"]):
                if "fails" in case:
                    with self.assertRaises(prompt.Refused) as no:
                        prompt.cited(case["answer"], self.table["citedPassages"])
                    self.assertEqual(str(no.exception), case["fails"])
                else:
                    self.assertEqual(prompt.cited(case["answer"], self.table["citedPassages"]), case["ids"])

    def test_the_limits_come_in_their_order(self):
        with self.assertRaisesRegex(prompt.Refused, "NO_QUESTION"):
            prompt.messages("", [])
        with self.assertRaisesRegex(prompt.Refused, "TOO_MANY_PASSAGES"):
            prompt.messages("Q", [("a", "")] * 6)
        with self.assertRaisesRegex(prompt.Refused, "PASSAGE_TWICE"):
            prompt.messages("Q", [("a", "")] * 2)


if __name__ == "__main__":
    unittest.main()
