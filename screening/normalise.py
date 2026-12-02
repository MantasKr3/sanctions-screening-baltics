"""Turn a name into comparable tokens.

Each token keeps a set of alternative forms. Two tokens match when any pair of their forms is close,
so romanisation schemes, Baltic grammatical endings and spelling variants never multiply into
whole-name variants.

  "Mihails Ivanovs"          -> [{mihail, mihails}, {ivanov, ivanovs}]
  "Mikhail Ivanovich IVANOV" -> [{mihail}, {ivanovic, ivanovih}, {ivanov}]
"""

import re
import unicodedata
from dataclasses import dataclass, field

VERSION = "baltic-v3"

# Cyrillic romanisation. The eval generator uses other tables on purpose.
_ICAO = dict(zip("абвгдезийклмнопрстуфыэ", "abvgdeziiklmnoprstufye")) | {
    "ё": "e", "ж": "zh", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "ie", "ь": "",
    "ю": "iu", "я": "ia", "і": "i", "ї": "i", "є": "ie", "ґ": "g", "ў": "u",
}
_BGN = _ICAO | {"ё": "yo", "й": "y", "ъ": "", "ю": "yu", "я": "ya", "є": "ye", "ї": "yi"}
# German-style romanisation (ц -> z, в -> w, ш -> sch), as German registers spell Russian names (Zibisow).
_GERMAN = _ICAO | {"в": "w", "ж": "sch", "з": "s", "й": "j", "х": "ch", "ц": "z", "ч": "tsch", "ш": "sch", "щ": "schtsch",
                   "ю": "ju", "я": "ja", "ё": "jo", "ъ": "", "ь": ""}
SCHEMES = {"icao": _ICAO, "bgn": _BGN, "german": _GERMAN}

# Letters with no accent to drop, mapped by sound. Baltic letters need no entry because their accents drop.
# Any other letter that does not reduce to a-z sends the name to review.
_SPECIAL = str.maketrans({"ł": "l", "ø": "o", "đ": "d", "ð": "d", "ß": "ss", "æ": "ae", "œ": "oe", "þ": "th", "ı": "i", "ə": "e"})

# Spelling differences between Baltic, Russian-English and German-style romanisation.
# Applied in order; "ch" is ambiguous (х in LT/DE, ч in EN), so it yields both readings.
_SKELETON = [("shch", "sc"), ("tsch", "c"), ("sch", "s"), ("kh", "h"), ("zh", "z"), ("sh", "s"),
             ("ts", "c"), ("tz", "c"), ("ph", "f"), ("w", "v"), ("y", "i"), ("j", "i"), ("q", "k"), ("x", "ks")]

# Baltic grammatical endings on person names, longest first: (ending, replacements).
_ENDINGS = [
    ("iene", ("", "a")), ("aite", ("", "a")), ("ute", ("", "a")), ("yte", ("", "a")),
    ("as", ("",)), ("is", ("", "i")), ("ys", ("",)), ("us", ("",)), ("s", ("",)), ("e", ("", "a")),
]

_PUNCT = re.compile(r"[^\w\s]|_", re.UNICODE)
# An apostrophe inside a word marks a sound, not a break: Sha'ar, U’n So’ng, O'Brien. Modifier-letter marks always go.
_MARKS = re.compile(r"[ʼʻʿʾ]")
_APOSTROPHE = re.compile(r"(?<=\w)['’‘`´′＇](?=\w)")
_HYPHEN = re.compile(r"(?<=\w)[-‐‑](?=\w)")
_LETTERS = [(a, b) for a, b in _SKELETON if len(a) == 1]
_CYRILLIC = re.compile(r"[Ѐ-ӿ]")

# Greek and Cyrillic letters that look like Latin ones. Used only on words that mix alphabets
# (Рutin, Υevgeniy); a word written wholly in Cyrillic is romanised by sound instead.
_SHAPES = str.maketrans(
    "АВЕКМНОРСТУХІЈЅаеорсухіјѕһԁкмтнв" "ΑΒΕΖΗΙΚΜΝΟΡΤΥΧαικνορτυχεγ",
    "ABEKMHOPCTYXIJSaeopcyxijshdkmthb" "ABEZHIKMNOPTYXaikvoptuxey",
)


# Invisible characters that count as letters or marks (Unicode default-ignorables and the Braille blank).
_IGNORABLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f"
    "\u2800\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufff8\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff]"
)


def _script(c: str) -> str:
    return unicodedata.name(c, "?").split(" ", 1)[0] if c.isalpha() else ""


def _mixed(word: str) -> bool:
    scripts = {_script(c) for c in word} - {""}
    return "GREEK" in scripts or ("LATIN" in scripts and "CYRILLIC" in scripts)


def _plain(c: str) -> bool:
    """After folding, a letter is plain a-z or Cyrillic; anything else is a letter we cannot compare."""
    return not c.isalpha() or "a" <= c <= "z" or _script(c) == "CYRILLIC"


def strip_hidden(text: str) -> str:
    """Invisible characters go; control characters become spaces."""
    text = _IGNORABLE.sub("", text)
    return "".join("" if unicodedata.category(c) == "Cf" else " " if unicodedata.category(c) == "Cc" else c for c in text)


def unusual(text: str) -> list[str]:
    """What a reviewer should know about a name before trusting how it reads."""
    found = []
    if _IGNORABLE.search(text) or any(unicodedata.category(c) in ("Cf", "Cc") for c in text):
        found.append("invisible or control characters")
    if re.search(r"[<>]", unicodedata.normalize("NFKC", text)):
        found.append("angle brackets (< >)")
    words = re.findall(r"\w+", unicodedata.normalize("NFKC", strip_hidden(text)))
    if any(_mixed(w) for w in words):
        found.append("letters from more than one alphabet in one word")
    elif {"LATIN", "CYRILLIC"} <= {_script(c) for w in words for c in w}:
        found.append("words in different alphabets")
    if not all(_plain(c) for c in fold(text)):
        found.append("letters that do not reduce to a-z")
    return found


def fold(text: str) -> str:
    """Case, punctuation, quotation marks and diacritics folded; Cyrillic kept as is."""
    text = _APOSTROPHE.sub("", _MARKS.sub("", strip_hidden(unicodedata.normalize("NFKC", text))))
    text = re.sub(r"\w+", lambda m: m.group().translate(_SHAPES) if _mixed(m.group()) else m.group(), text)
    # Dotted acronyms become one word: S.R.L. -> SRL, d.o.o. -> doo. "A.Petrov" keeps its initial apart.
    text = re.sub(r"\b(\w)\.(?=\w\b)", r"\1", text).casefold().translate(_SPECIAL)
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c) or _CYRILLIC.match(c))
    text = unicodedata.normalize("NFC", text)
    return re.sub(r"\s+", " ", _PUNCT.sub(" ", text)).strip()


def romanise(token: str, scheme: str) -> str:
    table = SCHEMES[scheme]
    return "".join(table.get(c, c) for c in token)


def skeleton(token: str) -> set[str]:
    """Phonetic skeleton forms of a folded Latin token."""
    results = {token}
    if "ch" in token:
        results = {token.replace("ch", "c"), token.replace("ch", "h")}
    if "kh" in token:
        # Khalid / Halid / Kalid: kh is read as h or k.
        results = {r.replace("kh", "k") for r in results} | results
    out = set()
    for form in results:
        for a, b in _SKELETON:
            form = form.replace(a, b)
        # Doubled letters collapse (Mihhail -> Mihail); the uncollapsed form stays for typos like Aangard.
        out |= {form, re.sub(r"(.)\1+", r"\1", form)}
    return out


def literal(token: str) -> str:
    """The token with single-letter rules only. A digraph rule can turn a one-letter typo into a
    two-letter gap (Zhrani -> zrani against zahrani), so this form keeps digraphs as written."""
    for a, b in _LETTERS:
        token = token.replace(a, b)
    return token


def joined(text: str) -> str | None:
    """The name with hyphenated words joined (Agha-Jani -> AghaJani), or None when it has no hyphen."""
    out = _HYPHEN.sub("", text)
    return out if out != text else None


def ending_stems(token: str) -> set[str]:
    """The token and its forms without a Baltic grammatical ending."""
    forms = {token}
    for ending, replacements in _ENDINGS:
        if token.endswith(ending) and len(token) - len(ending) >= 3:
            stem = token[: -len(ending)]
            forms |= {stem + r for r in replacements}
            break
    return forms


def _latin(word: str) -> str:
    return romanise(word, "icao") if _CYRILLIC.search(word) else word


def _skel(word: str) -> str:
    return min(skeleton(word)) if word else word


def _form_key(word: str) -> str:
    """Legal-form words of three letters or fewer match exactly, so "IQ" is not the Latvian "IK"."""
    return word if len(word) <= 3 else _skel(word)


@dataclass(frozen=True)
class Token:
    text: str
    forms: frozenset[str]
    primary: str


@dataclass(frozen=True)
class Name:
    original: str
    tokens: tuple[Token, ...]
    key: str = field(default="")
    words: frozenset[str] = field(default=frozenset())


@dataclass(frozen=True)
class Normaliser:
    legal_forms: tuple[tuple[str, ...], ...]
    stopwords: frozenset[str]
    aliases: dict = field(default_factory=dict, hash=False, compare=False)

    @classmethod
    def from_config(cls, matching) -> "Normaliser":
        # Longer legal-form words compare by skeleton, so "Akcionernoe Obščestvo" meets "aktsionernoe obshchestvo".
        forms = {tuple(_form_key(w) for w in _latin(fold(f)).split()) for f in matching.legal_forms if fold(f)}
        return cls(
            legal_forms=tuple(sorted(forms, key=len, reverse=True)),
            stopwords=frozenset(fold(w) for w in matching.stopwords),
            aliases={fold(k): fold(v) for k, v in matching.aliases.items()},
        )

    def _strip_legal_forms(self, words: list[str]) -> list[str]:
        skels = [_form_key(_latin(w)) for w in words]
        out, i = [], 0
        while i < len(words):
            for form in self.legal_forms:
                if tuple(skels[i : i + len(form)]) == form:
                    i += len(form)
                    break
            else:
                out.append(words[i])
                i += 1
        return out or words

    def words(self, text: str, entity_type: str) -> list[str]:
        words = [w for w in " ".join(self.aliases.get(w, w) for w in fold(text).split()).split() if w not in self.stopwords]
        return self._strip_legal_forms(words) if entity_type != "person" else words

    def name(self, text: str, entity_type: str) -> Name:
        words = self.words(text, entity_type)
        # In a name that also has Latin words, a Cyrillic word may be Latin letters in disguise (Ѕһеікһ), so it is
        # read by shape as well as by sound.
        mixed_name = any(not _CYRILLIC.search(w) for w in words) and any(_CYRILLIC.search(w) for w in words)
        tokens = []
        for word in words:
            latin = {romanise(word, s) for s in SCHEMES} if _CYRILLIC.search(word) else {word}
            if mixed_name and _CYRILLIC.search(word) and not _CYRILLIC.search(shaped := word.translate(_SHAPES)):
                latin.add(shaped)
            stems = set().union(*(ending_stems(w) for w in latin)) if entity_type == "person" else latin
            forms = set().union(*(skeleton(s) | {literal(s)} for s in stems))
            primary = min(skeleton(sorted(latin)[0]))
            tokens.append(Token(text=word, forms=frozenset(forms), primary=primary))
        key = " ".join(sorted(words))
        return Name(original=text, tokens=tuple(tokens), key=key, words=frozenset(words))
