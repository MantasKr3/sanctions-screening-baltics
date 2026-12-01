"""Realistic variants of listed names: the positives of the eval.

This module must not import the normaliser (a test checks it). Its romanisation and ending tables
are deliberately different, so the eval does not test the matcher against its own rules.
"""

import random
import re
import unicodedata

_BASE = dict(zip("абвгдезиклмнопрстуф", "abvgdeziklmnoprstuf"))
# Romanisations the normaliser does not use: Latvian, Lithuanian, German (Duden), Polish, ISO 9.
TABLES = {
    "latvian": _BASE | {"ж": "ž", "х": "h", "ц": "c", "ч": "č", "ш": "š", "щ": "šč", "й": "j", "ю": "ju", "я": "ja", "ё": "jo", "ы": "i", "э": "e", "ь": "", "ъ": ""},
    "lithuanian": _BASE | {"ж": "ž", "х": "ch", "ц": "c", "ч": "č", "ш": "š", "щ": "šč", "й": "j", "ю": "ju", "я": "ja", "ё": "jo", "ы": "y", "э": "e", "ь": "", "ъ": ""},
    "german": _BASE | {"в": "w", "ж": "sch", "з": "s", "х": "ch", "ц": "z", "ч": "tsch", "ш": "sch", "щ": "schtsch", "й": "i", "ю": "ju", "я": "ja", "ё": "jo", "ы": "y", "э": "e", "ь": "", "ъ": ""},
    "polish": _BASE | {"в": "w", "ж": "ż", "х": "ch", "ц": "c", "ч": "cz", "ш": "sz", "щ": "szcz", "й": "j", "ю": "ju", "я": "ja", "ё": "jo", "ы": "y", "э": "e", "ь": "", "ъ": ""},
    "iso9": _BASE | {"ж": "ž", "х": "h", "ц": "c", "ч": "č", "ш": "š", "щ": "ŝ", "й": "j", "ю": "û", "я": "â", "ё": "ë", "ы": "y", "э": "è", "ь": "", "ъ": ""},
}
# Latin respellings that Latvian and Lithuanian writers apply to Russian names written in English.
LATVIANISE = [("kh", "h"), ("zh", "ž"), ("shch", "šč"), ("sh", "š"), ("ch", "č"), ("ts", "c"), ("yu", "ju"), ("ya", "ja"), ("iy", "ij"), ("y", "j")]
LITHUANIANISE = [("zh", "ž"), ("shch", "šč"), ("sh", "š"), ("ch", "č"), ("kh", "ch"), ("ts", "c"), ("yu", "ju"), ("ya", "ja"), ("iy", "ij")]
GENERATOR_FORMS = ["ooo", "oao", "zao", "pao", "ao", "llc", "ltd", "jsc", "pjsc", "cjsc", "ojsc", "limited", "gmbh", "uab", "sia", "as", "oü"]
BALTIC_FORMS = ["UAB {}", "{} UAB", "SIA {}", "{} SIA", "{} OÜ", "AS {}"]
ABBREVIATIONS = {"international": "Intl", "company": "Co", "corporation": "Corp", "industries": "Ind", "industrial": "Ind",
                 "group": "Gr", "holding": "Hldg", "trading": "Trdg", "limited": "Ltd", "management": "Mgmt"}
KEYBOARD = "qwertyuiopasdfghjklzxcvbnm"
PATRONYMIC = re.compile(r"(vich|vych|vitj|vytj|vna|ivna|ich|ych)$")


def is_latin(text: str) -> bool:
    return all(c.isascii() or not c.isalpha() for c in strip_marks(text))


def is_cyrillic(text: str) -> bool:
    return bool(re.search(r"[Ѐ-ӿ]", text))


def strip_marks(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def romanise(text: str, table: str) -> str:
    out = []
    for c in text:
        low = c.lower()
        r = TABLES[table].get(low, c)
        out.append(r.capitalize() if c != low and r else r)
    return "".join(out)


def respell(text: str, rules) -> str:
    low = text.lower()
    for a, b in rules:
        low = low.replace(a, b)
    return " ".join(w.capitalize() for w in low.split())


def latvian_endings(name: str) -> str:
    """Latvian nominative: masculine words gain -s, -ij becomes -ijs."""
    words = respell(name, LATVIANISE).split()
    return " ".join(w if w[-1] in "aesš" else w + "s" for w in words)


def lithuanian_endings(name: str) -> str:
    """Lithuanian nominative: masculine words gain -as, -ij becomes -ijus."""
    words = respell(name, LITHUANIANISE).split()
    out = []
    for w in words:
        if w.endswith("ij"):
            out.append(w + "us")
        elif w[-1] in "ae":
            out.append(w)
        else:
            out.append(w + "as")
    return " ".join(out)


def typo(name: str, rng: random.Random) -> str:
    words = name.split()
    i = max(range(len(words)), key=lambda k: len(words[k]))
    w = words[i]
    if len(w) < 5:
        return name
    pos = rng.randrange(1, len(w) - 1)
    kind = rng.choice(["substitute", "delete", "transpose"])
    if kind == "substitute":
        w = w[:pos] + rng.choice(KEYBOARD) + w[pos + 1 :]
    elif kind == "delete":
        w = w[:pos] + w[pos + 1 :]
    else:
        w = w[:pos] + w[pos + 1] + w[pos] + w[pos + 2 :]
    words[i] = w
    return " ".join(words)


# Keys next to each other on a QWERTY keyboard, the usual source of a wrong letter.
_ROWS = ["qwertyuiop", "asdfghjkl", "zxcvbnm"]


def _neighbours(row: int, col: int) -> str:
    """The keys left and right, and the two nearest on the rows above and below (each row sits half a key right)."""
    near = [(row, col - 1), (row, col + 1), (row - 1, col), (row - 1, col + 1), (row + 1, col - 1), (row + 1, col)]
    return "".join(_ROWS[r][c] for r, c in near if 0 <= r < len(_ROWS) and 0 <= c < len(_ROWS[r]))


NEIGHBOURS = {key: _neighbours(r, c) for r, row in enumerate(_ROWS) for c, key in enumerate(row)}
# Spellings people write for the same sound.
SOUND_ALIKE = [("ph", "f"), ("th", "t"), ("ks", "x"), ("ck", "k"), ("w", "v"), ("v", "w"), ("y", "i"), ("i", "y"),
               ("ou", "u"), ("ee", "i"), ("c", "k"), ("k", "c"), ("z", "s"), ("s", "z"), ("j", "y")]


def human_errors(name: str, entity_type: str, rng: random.Random) -> list[tuple[str, str]]:
    """(error kind, variant) pairs, one realistic slip of each kind on one word of the name.

    Most misspellings are one wrong, missing, extra or swapped letter, often a neighbouring key.
    Spacing, sound-alike spelling and lost diacritics come from names being copied and spoken.
    """
    words = name.split()
    candidates = [k for k, w in enumerate(words) if sum(ch.isalpha() for ch in w) >= 4]
    if not candidates:
        return []
    k = rng.choice(candidates)
    w = words[k]
    letters = [i for i, ch in enumerate(w) if ch.lower() in NEIGHBOURS]
    inner = [i for i in letters if i > 0]
    put = lambda new: " ".join(words[:k] + [new] + words[k + 1:])  # noqa: E731
    out = []
    if inner:
        i = rng.choice(inner)
        out.append(("neighbouring_key", put(w[:i] + rng.choice(NEIGHBOURS[w[i].lower()]) + w[i + 1:])))
        out.append(("missing_letter", put(w[:i] + w[i + 1:])))
    swaps = [i for i in inner if i + 1 < len(w) and w[i + 1].isalpha() and w[i].lower() != w[i + 1].lower()]
    if swaps:
        i = rng.choice(swaps)
        out.append(("swapped_letters", put(w[:i] + w[i + 1] + w[i] + w[i + 2:])))
    doubles = [i for i in range(1, len(w)) if w[i].lower() == w[i - 1].lower() and w[i].isalpha()]
    if doubles:
        i = rng.choice(doubles)
        out.append(("doubled_letter", put(w[:i] + w[i + 1:])))
    elif inner:
        i = rng.choice(inner)
        out.append(("doubled_letter", put(w[:i] + w[i] + w[i:])))
    if len(words) >= 2:
        j = rng.randrange(len(words) - 1)
        out.append(("spacing", " ".join(words[:j] + [words[j] + words[j + 1]] + words[j + 2:])))
    elif len(w) >= 6:
        out.append(("spacing", put(w[: len(w) // 2] + " " + w[len(w) // 2:])))
    low = name.lower()
    pairs = [(a, b) for a, b in SOUND_ALIKE if a in low]
    if pairs:
        a, b = rng.choice(pairs)
        at = low.index(a)
        out.append(("sound_alike", name[:at] + (b.upper() if name[at].isupper() else b) + name[at + len(a):]))
    if strip_marks(name) != name:
        out.append(("lost_diacritics", strip_marks(name)))
    if letters and letters[0] == 0:
        out.append(("first_letter", put(rng.choice(NEIGHBOURS[w[0].lower()]).upper() + w[1:])))
    if entity_type == "company":
        # How a buyer types a company: the legal form at the end, with a comma ("Foo Žvaigždė, UAB")
        # or without one, in lower case and without accents ("foo zvaigzde uab").
        core, form = strip_forms(name), rng.choice(["UAB", "SIA", "OÜ", "AS"])
        out.append(("legal_form_moved", f"{core}, {form}"))
        out.append(("lower_case_no_comma", f"{strip_marks(core).lower()} {strip_marks(form).lower()}"))
    return [(kind, v) for kind, v in out if v != name]


def strip_forms(name: str) -> str:
    words = re.sub(r"[\"'“”„«»]", " ", name).split()
    kept = [w for w in words if strip_marks(w).lower().strip(".,") not in GENERATOR_FORMS]
    return " ".join(kept) or name


def variants(name: str, entity_type: str, cyrillic: str | None, rng: random.Random) -> list[tuple[str, str]]:
    """(change_type, variant) pairs for one listed name."""
    out = []
    if entity_type == "company":
        core = strip_forms(name)
        out.append(("legal_form", rng.choice(BALTIC_FORMS).format(core)))
        abbreviated = " ".join(ABBREVIATIONS.get(w.lower(), w) for w in core.split())
        if abbreviated != core:
            out.append(("abbreviation", abbreviated))
        out.append(("typo", typo(core, rng)))
    else:
        words = name.split()
        if len(words) >= 2:
            out.append(("word_order", " ".join(reversed(words))))
            # Baltic records usually drop a Slavic patronymic; other middle names stay.
            short = " ".join(w for i, w in enumerate(words) if i in (0, len(words) - 1) or not PATRONYMIC.search(w.lower()))
            out.append(("baltic_ending", rng.choice([latvian_endings, lithuanian_endings])(short)))
        out.append(("typo", typo(name, rng)))
    if strip_marks(name) != name:
        out.append(("diacritics", strip_marks(name)))
    if cyrillic:
        table = rng.choice(sorted(TABLES))
        out.append((f"romanisation_{table}", romanise(cyrillic, table)))
    return [(kind, v) for kind, v in out if v.strip() and v != name]
