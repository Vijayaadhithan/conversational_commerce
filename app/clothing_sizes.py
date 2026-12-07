"""Explicit waist and inseam sizes shared by intent validation and catalog search."""

import re

WAIST_SIZE = re.compile(
    r"(?<![\w.])(?:W\s*(?P<prefix>\d{2,3})|(?P<suffix>\d{2,3})\s*W|"
    r"(?P<inches>\d{2,3})(?:[ -]+inch(?:es)?|\s*\"|\s+in)?\s+waist)"
    r"(?:\s*(?:[x×/-]\s*L?\s*|L\s*)(?P<length>\d{2,3})L?)?(?!\w|[./-]\d)",
    re.I,
)
WAIST_BY_INSEAM = re.compile(r"(?P<waist>\d{2,3})\s*[x×]\s*(?P<length>\d{2,3})", re.I)


def waist_size(value):
    value = str(value).strip()
    if match := WAIST_SIZE.fullmatch(value):
        return (match["prefix"] or match["suffix"] or match["inches"], match["length"])
    if match := WAIST_BY_INSEAM.fullmatch(value):
        return (match["waist"], match["length"])
    return None


def waist_size_pattern(waist, length):
    """Match catalog labels for the requested waist, with the inseam when stated."""
    numbered = rf"(w[[:space:]]*{waist}|{waist}[[:space:]]*w)"
    length_label = r"[[:space:]]*([x×/-][[:space:]]*l?[[:space:]]*|l[[:space:]]*)"
    if length:
        pattern = (
            rf"({numbered}{length_label}{length}l?|{waist}[[:space:]]*[x×][[:space:]]*{length})"
        )
    else:
        pattern = (
            rf"({numbered}({length_label}[0-9]{{2,3}}l?)?|"
            rf"{waist}[[:space:]]*[x×][[:space:]]*[0-9]{{2,3}}|"
            rf"{waist}([ -]+inch(es)?|[[:space:]]*[\" ]|[[:space:]]+in)?[[:space:]]+waist)"
        )
    return r"\m" + pattern + r"\M"
