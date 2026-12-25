"""Parse ThoughtSpot search-token strings, e.g.

    [revenue] [region] [year] = '2025' [channel] != 'store'
    top 5 [product] [revenue] [order date].'last year'

The parser keeps each token's original text so probes can be rebuilt by
dropping or keeping tokens, never by rewriting them.
"""
import re
from dataclasses import dataclass

_TOKEN_RE = re.compile(
    r"""
    (?P<cmp>\[(?P<ccol>[^\]]+)\]\s*(?P<op>!=|>=|<=|=|>|<|\bnot\s+contains\b|\bcontains\b)\s*
        (?P<val>'[^']*'|"[^"]*"|\{[^}]*\}|-?\d+(?:\.\d+)?))
  | (?P<dated>\[(?P<dcol>[^\]]+)\]\.(?P<dval>'[^']*'|\w+))
  | (?P<col>\[(?P<cname>[^\]]+)\])
  | (?P<top>\b(?:top|bottom)\s+\d+\b)
  | (?P<sort>\bsort\s+by\b)
  | (?P<bare>'[^']*')
  | (?P<word>[^\s\[\]']+)
    """,
    re.VERBOSE | re.IGNORECASE,
)


@dataclass
class Token:
    kind: str           # column | filter | date_filter | bare_value | top | sort | word
    text: str
    column: str = ""
    op: str = ""
    value: str = ""

    @property
    def is_filter(self):
        return self.kind in ("filter", "date_filter", "bare_value")


def _unquote(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    return v


def parse(query):
    out = []
    for m in _TOKEN_RE.finditer(query or ""):
        if m.group("cmp"):
            out.append(Token("filter", m.group(0).strip(), m.group("ccol").strip(),
                             m.group("op").lower(), _unquote(m.group("val"))))
        elif m.group("dated"):
            out.append(Token("date_filter", m.group(0), m.group("dcol").strip(),
                             "=", _unquote(m.group("dval"))))
        elif m.group("col"):
            out.append(Token("column", m.group(0), m.group("cname").strip()))
        elif m.group("top"):
            out.append(Token("top", m.group(0), value=m.group(0).split()[-1]))
        elif m.group("sort"):
            out.append(Token("sort", m.group(0)))
        elif m.group("bare"):
            out.append(Token("bare_value", m.group(0), value=_unquote(m.group(0))))
        else:
            out.append(Token("word", m.group(0)))
    return out


def join(tokens):
    return " ".join(t.text for t in tokens)


_STOP = {"the", "a", "an", "of", "by", "in", "for", "and", "to", "on", "what", "is", "was", "show", "me"}


def _norm_words(s):
    return [w for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in _STOP]


def squash(q):
    """Collapse repeated characters at the START of a word so typo'd intent
    words still match: 'tTop' -> 'top'. Mid-word doubles are legitimate
    ('bottom', 'full'), so they are left alone."""
    return re.sub(r"\b([A-Za-z])\1+", r"\1", q or "", flags=re.I)


def named_in_question(token, question):
    """Did the question name this filter? Matches on the filter value (or,
    for date filters with a relative value, the phrase). Column names alone
    don't count: "revenue by region" names region as a grouping, not a filter.
    """
    q = " " + " ".join(_norm_words(question)) + " "
    val_words = _norm_words(token.value)
    if not val_words:
        return False
    if token.value.strip().startswith("{"):
        # set value {a, b, c}: every item must appear (order-independent)
        return all((" " + w + " ") in q for w in val_words)
    return (" " + " ".join(val_words) + " ") in q
