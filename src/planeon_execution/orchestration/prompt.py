"""What the model is asked, and which passages its answer names. The rule is the model plane's, given as a table of cases."""

import re

SYSTEM = ("You answer questions of employees from the passages that you are given. Use nothing else. After each statement, name "
          "the passage that it comes from by its number in square brackets, for example [1]. Use square brackets for nothing "
          "else. If the passages do not hold the answer, say so and name no passage.")
MOST_PASSAGES, MOST_CHARACTERS = 5, 32768
_NAMED = re.compile(r"\[( *[0-9]+ *(?:, *[0-9]+ *)*)\]")
_BRACKET = re.compile(r"[\[\u3010\uff3b][^\[\u3010\uff3b\]\u3011\uff3d]*")


class Refused(Exception):
    """One of the rule's own words, and never a text."""


def messages(question, passages):
    """The two messages for a question and its passages, each an id and a text. Nothing is ever cut."""
    if not question:
        raise Refused("NO_QUESTION")
    if not passages:
        raise Refused("NO_PASSAGE")
    if len(passages) > MOST_PASSAGES:
        raise Refused("TOO_MANY_PASSAGES")
    if len({name for name, _ in passages}) != len(passages):
        raise Refused("PASSAGE_TWICE")
    if not all(text for _, text in passages):
        raise Refused("EMPTY_PASSAGE")
    user = "Passages:\n\n" + "".join("[%d]\n%s\n\n" % (n, text) for n, (_, text) in enumerate(passages, 1)) \
        + "Question: " + question
    if len(user) > MOST_CHARACTERS:
        raise Refused("TOO_LONG")
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def unreadable(answer):
    """True if a bracket with a number in it is none of the forms that `cited` reads, such as [2-3], [1; 2] or an open [2.

    `cited` passes over such a form in silence, so the answer would name fewer passages than the model meant.
    """
    return any(sign.isnumeric() for rest in _BRACKET.findall(_NAMED.sub(" ", answer)) for sign in rest)


def cited(answer, ids):
    """The ids of the passages that the answer names, in the order of their first mention."""
    known = {str(n): name for n, name in enumerate(ids, 1)}
    found = []
    for place in _NAMED.findall(answer):
        for number in place.replace(" ", "").split(","):
            if number not in known:
                raise Refused("UNKNOWN_PASSAGE")
            if known[number] not in found:
                found.append(known[number])
    if not found:
        raise Refused("NO_SOURCE")
    return found
