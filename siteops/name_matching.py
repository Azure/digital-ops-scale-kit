"""Suggest a declared name only for a misspelling of it.

A suggestion that names a different setting, manifest or feature than the
one meant is worse than none. Names in one family differ by a word, such as
deleteCluster and forceDeleteCluster, or by an action, such as
widget-install and widget-uninstall, or by a version, such as v1 and v2. A
guess that leaves out or rewords a word can mean a broader or more
destructive name, and the engine cannot tell which. So a name matches only
when it differs from a declared name by typing errors that keep every word,
number and punctuation mark, and never edit a version it declares:

- a different case, or a trailing `s` added or removed after two letters,
  when the declared name has 3 characters or more, so `Ids` does not suggest
  `Id`
- otherwise at most two edits in all, and at most a third of the longer
  name's length, each insertion, deletion, substitution or swap of adjacent
  letters charged to the word it falls in: none in a number, a version such
  as `v2`, a punctuation mark or a word of up to 2 letters, only a swap of two
  letters inside a 3 letter word, 1 in a word of 4 to 7 letters, and 2 from 8
  letters. A letter added between two words is charged to the one with the
  smaller allowance, or to both when they allow the same, and a letter added
  next to a punctuation mark is charged to the word beside it. Only a
  letter is added, left out, typed for another letter or swapped. A letter
  that the typed name attaches to a number is edited like any other, so
  `registerV7` can suggest `registerx7`.
- never two edits together at the start or end of a word, other than a
  swap: two letters added, left out or replaced, such as `un` in
  `uninstall`, `er` in `installer` or `in` for `ex` in `internal`, or one
  letter replaced beside one added or left out, such as `pr` for `d` in
  `deactivate` or `x` for `in` in `internal`, in either direction, since
  that makes another word, often the opposite action

Only names of printable ASCII characters are matched by edits or a trailing
`s`. Other names, such as one with a tab or a letter outside ASCII, match
only when they differ in case. Names longer than 256 characters never match.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterable, Sequence

_MAX_LENGTH = 256
# A version (v2), a number, a run of capitals before a capital and a lowercase
# letter (the HTTP in HTTPServer), a word, or one other character.
_TOKEN = re.compile(r"[vV]\d+(?![A-Za-z])|\d+|[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[^A-Za-z\d]")
_RIGID, _SWAP, _PUNCTUATION = "rigid", "swap", "punctuation"
# The typed and declared characters read so far, and the edits charged to the words still open.
_State = tuple[int, int, tuple[tuple[int, str, str], ...]]


def _words(name: str) -> list[tuple[str, int]]:
    """Each character's word, as the word's kind and its index: rigid, swap only, or an edit allowance."""
    owners: list[tuple[str, int]] = []
    for index, match in enumerate(_TOKEN.finditer(name)):
        token = match.group()
        if not token[-1].isalnum():
            kind = _PUNCTUATION
        elif not token[-1].isalpha() or len(token) <= 2 or re.fullmatch(r"[vV]\d+", token):
            kind = _RIGID
        elif len(token) == 3:
            kind = _SWAP
        else:
            kind = "1" if len(token) <= 7 else "2"
        owners.extend((kind, index) for _ in token)
    return owners


def _allowance(kind: str) -> int:
    return int(kind) if kind.isdigit() else 0


def _fits(charges: tuple[tuple[int, str, str], ...]) -> bool:
    """Whether each word's charges stay within what that word allows."""
    per_word: dict[int, list[str]] = {}
    kinds: dict[int, str] = {}
    for word, kind, operation in charges:
        per_word.setdefault(word, []).append(operation)
        kinds[word] = kind
    for word, operations in per_word.items():
        kind = kinds[word]
        if kind in (_RIGID, _PUNCTUATION):
            return False
        if kind == _SWAP:
            if operations != ["swap"]:
                return False
        elif len(operations) > _allowance(kind):
            return False
    return True


def distance(typed: str, declared: str) -> int | None:
    """The number of typing errors between two names under the rules above, or None when they do not match."""
    if max(len(typed), len(declared)) > _MAX_LENGTH:
        return None
    folded, target = typed.casefold(), declared.casefold()
    if folded == target:
        return 0
    if not all(name.isascii() and name.isprintable() for name in (typed, declared)):
        return None
    # Since the declared name has at least 3 characters, the shorter name has at least 2.
    shorter = folded if len(folded) < len(target) else target
    if len(declared) >= 3 and shorter[-2:].isalpha() and (folded + "s" == target or target + "s" == folded):
        return 1
    limit = min(2, max(len(typed), len(declared)) // 3)
    # Each edit changes the length by at most one.
    if (limit == 0 or abs(len(folded) - len(target)) > limit or _changes_a_word_edge(typed, declared)
            or _mixes_edits_at_a_word_edge(typed, declared)):
        return None
    owners = _words(declared)
    start = (0, 0, ())
    seen: dict[_State, int] = {start: 0}
    queue: deque[tuple[int, _State]] = deque([(0, start)])
    while queue:
        cost, state = queue.popleft()
        if seen.get(state, cost) < cost:
            continue
        row, column, charges = state
        if row == len(folded) and column == len(target):
            return cost
        steps = []
        if row < len(folded) and column < len(target) and folded[row] == target[column]:
            steps.append((row + 1, column + 1, ()))
        if cost < limit:
            if column < len(target):
                kind, word = owners[column]
                if row < len(folded) and folded[row].isalpha():
                    steps.append((row + 1, column + 1, ((word, kind, "substitute"),)))
                steps.append((row, column + 1, ((word, kind, "delete"),)))
                if (row + 1 < len(folded) and column + 1 < len(target) and owners[column + 1][1] == word
                        and folded[row] == target[column + 1] and folded[row + 1] == target[column]
                        and target[column] != target[column + 1]):
                    steps.append((row + 2, column + 2, ((word, kind, "swap"),)))
            if row < len(folded) and folded[row].isalpha():
                steps.append((row + 1, column, _insertion(owners, column)))
        for next_row, next_column, charge in steps:
            if charge:
                combined = tuple(sorted(charges + charge))
                if not _fits(combined):
                    continue
                next_cost = cost + 1
            else:
                combined, next_cost = charges, cost
            next_state = (next_row, next_column, _active(combined, owners, next_column))
            if next_cost < seen.get(next_state, limit + 1):
                seen[next_state] = next_cost
                if next_cost == cost:
                    queue.appendleft((next_cost, next_state))
                else:
                    queue.append((next_cost, next_state))
    return None


def _changes_a_word_edge(typed: str, declared: str) -> bool:
    """Whether two letters added, left out or replaced together at the start or end of a word, other than by
    swapping them, turn one name into the other."""
    shorter, longer = sorted((typed, declared), key=len)
    folded, short = longer.casefold(), shorter.casefold()
    if len(longer) - len(shorter) == 2:
        names = (longer,)

        def changed(start: int) -> bool:
            return folded[start:start + 2].isalpha() and folded[:start] + folded[start + 2:] == short
    elif len(longer) == len(shorter):
        names = (longer, shorter)

        def changed(start: int) -> bool:
            old, new = folded[start:start + 2], short[start:start + 2]
            return (len(old) == 2 and old.isalpha() and new.isalpha() and old[0] != new[0] and old[1] != new[1]
                    and old != new[::-1]
                    and folded[:start] == short[:start] and folded[start + 2:] == short[start + 2:])
    else:
        return False
    for name in names:
        for word in _TOKEN.finditer(name):
            if word.group()[-1].isalpha() and any(
                    changed(start) for start in {word.start(), word.end() - 2} if start >= word.start()):
                return True
    return False


def _mixes_edits_at_a_word_edge(typed: str, declared: str) -> bool:
    """Whether one letter replaced beside one letter added or left out, at the start or end of a word, turns one
    name into the other.

    The longer name then holds two letters where the shorter holds one
    other letter, at the start or end of a word of either name, and the
    names agree everywhere else. When the one letter is one of the two, a
    single letter was added or left out, which stays a typing error.
    """
    shorter, longer = sorted((typed, declared), key=len)
    if len(longer) - len(shorter) != 1:
        return False
    folded, short = longer.casefold(), shorter.casefold()
    # A word's first letter, or its last two, in the longer name, and a word's first or last letter in the shorter.
    starts = {start for name, last in ((longer, 2), (shorter, 1)) for word in _TOKEN.finditer(name)
              if word.group()[-1].isalpha() for start in (word.start(), word.end() - last)}
    for start in starts:
        pair, letter = folded[start:start + 2], short[start:start + 1]
        if (len(pair) == 2 and pair.isalpha() and letter.isalpha() and letter not in pair
                and folded[:start] + letter + folded[start + 2:] == short):
            return True
    return False


def _active(charges: tuple[tuple[int, str, str], ...], owners: list[tuple[str, int]],
            column: int) -> tuple[tuple[int, str, str], ...]:
    """The charges that a later step can still add to.

    A step at `column` charges the word there or, for a letter added before
    it, the word just before, so the charges of earlier words are final.
    Leaving them out of the search state keeps it to the words in play.
    """
    if column == 0:
        return charges
    floor = owners[column - 1][1]
    return tuple(charge for charge in charges if charge[0] >= floor)


def _insertion(owners: list[tuple[str, int]], column: int) -> tuple[tuple[int, str, str], ...]:
    """Charge a letter typed before the declared name's character at `column`.

    Inside a word, that word pays. Next to a punctuation mark, the word on
    the other side pays, so `widgets-` can misspell `widget-`. Between two
    words, the word with the smaller allowance pays, and both pay when they
    allow the same, so one added letter cannot borrow a longer neighbor's
    allowance. A word of 8 letters or more can still reach the same name
    with two edits inside itself, an added letter and a replaced one, such as
    `deploymentv2` for `deployment2`.
    """
    before = owners[column - 1] if column > 0 else None
    after = owners[column] if column < len(owners) else None
    if before is not None and after is not None and before[1] == after[1]:
        return ((before[1], before[0], "insert"),)
    neighbors = [owner for owner in (before, after) if owner is not None]
    words = [owner for owner in neighbors if owner[0] != _PUNCTUATION] or neighbors
    smallest = min(_allowance(kind) for kind, _ in words)
    return tuple((word, kind, "insert") for kind, word in words if _allowance(kind) == smallest)


def matches(typed: str, declared: Iterable[str]) -> tuple[str, ...]:
    """The declared names nearest to a typed one that match it, in the order given, without repeats."""
    best: int | None = None
    found: list[str] = []
    for name in declared:
        edits = distance(typed, name)
        if edits is None or name in found:
            continue
        if best is None or edits < best:
            best, found = edits, [name]
        elif edits == best:
            found.append(name)
    return tuple(found)


def suggestion(typed: str, declared: Iterable[str]) -> str | None:
    """The one declared name that a typed one misspells, or None when none does or several do equally."""
    found = matches(typed, declared)
    return found[0] if len(found) == 1 else None


def choices(found: Sequence[str], limit: int = 4) -> Sequence[str]:
    """The names to offer: all of them when there are no more than `limit`, otherwise none."""
    return found if len(found) <= limit else ()
