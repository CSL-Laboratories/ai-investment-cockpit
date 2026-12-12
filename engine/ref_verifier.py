from __future__ import annotations

import datetime
import hashlib
import html
import json
import re
from collections import deque
from dataclasses import dataclass
from decimal import Context, Decimal, Inexact, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, Rounded, localcontext
from fractions import Fraction
from html.parser import HTMLParser
from typing import Any

SUPPORTED_FORMS: frozenset[str] = frozenset({
    "10-K", "10-K/A", "10-Q", "10-Q/A", "8-K", "8-K/A", "20-F", "20-F/A", "6-K"
})
ALLOWED_FEEDS_READ: frozenset[str] = frozenset({"sec:edgar", "edgar-morning-brew"})
FORWARD_FEED_WRITE: str = "sec:edgar"
SINKS_13: tuple[str, ...] = (
    "brief", "notification", "table", "sparkline", "waterfall", "axis",
    "tooltip", "popover", "csv", "clipboard", "a11y", "terminal", "saved_report",
)
CLOSED_AST_OPS: frozenset[str] = frozenset({
    "LEAF", "ADD", "SUB", "MUL", "DIV", "YOY_PCT", "TTM_SUM", "BPS_DIFF", "NEGATE", "Q4_FROM_FY_YTD"
})
_UNIT_PRESERVING_OPS: frozenset[str] = frozenset({
    "LEAF", "ADD", "SUB", "NEGATE", "TTM_SUM", "Q4_FROM_FY_YTD"
})
_ROUNDING_MODES: dict[str, str] = {
    "ROUND_HALF_EVEN": ROUND_HALF_EVEN,
    "ROUND_HALF_UP": ROUND_HALF_UP,
}
_SLOT_RE = re.compile(r"\{\{SLOT:([A-Za-z0-9_.-]{1,96})\}\}")
_DECIMALS_RE = re.compile(r"^(INF|-?[0-9]{1,2})$")
_ISO_DATE_RE = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$")
_CANON_DECIMAL_RE = re.compile(r"^(?:0|-?[1-9][0-9]*(?:\.[0-9]*[1-9])?|0\.[0-9]*[1-9]|-0\.[0-9]*[1-9])$")

# Closed SEC form and Item literal allowlist stripped BEFORE unbound-number scanning (CK-X6).
_SEC_FORM_ITEM_ALLOWLIST_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"Form\s+(?:10-K/A|10-K|10-Q/A|10-Q|8-K/A|8-K|20-F/A|20-F|6-K/A|6-K|13F|4)"
    r"|10-K/A|10-K|10-Q/A|10-Q|8-K/A|8-K|20-F/A|20-F|6-K/A|6-K|DEF\s+14A|13F"
    r"|Item\s+(?:1\.01|1\.02|1\.03|1\.04|1\.05|2\.01|2\.02|2\.03|2\.04|2\.05|2\.06"
    r"|3\.01|3\.02|3\.03|4\.01|4\.02|5\.01|5\.02|5\.03|5\.07|7\.01|8\.01|9\.01"
    r"|1A|1B|1C|7A|9A|9B|1|2|3|4|5|6|7|8|9|10|11|12|13|14|15)"
    r")(?![A-Za-z0-9])"
)
_UNBOUND_NUM_RE = re.compile(
    r"(?:\d|\$|\u20ac|\u00a3|\u00a5|%|(?<![A-Za-z])bps(?![A-Za-z]))"
    r"|\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|"
    r"thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|"
    r"billion|trillion|double|triple|quadruple|half|quarter|dozen)\b",
    re.I,
)
_NUMWORDS_EN: dict[str, int] = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100,
}


class FinancialIntegrityError(ValueError):
    pass


@dataclass(frozen=True)
class EvalResult:
    """Typed AST evaluation value carrying exact Decimal/Fraction, unit, period, and leaf provenance."""

    value: Decimal
    exact_fraction: Fraction
    unit: str
    period_kind: str
    period_start: str | None
    period_end: str
    leaf_digests: frozenset[str]
    leaf_decimals: tuple[str, ...]
    exact_terminating: bool = True


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_iso_date(value: str, label: str) -> datetime.date:
    if type(value) is not str or not _ISO_DATE_RE.fullmatch(value):
        raise FinancialIntegrityError(f"INVALID_ISO_DATE:{label}:{value!r}")
    try:
        return datetime.date.fromisoformat(value)
    except ValueError as exc:
        raise FinancialIntegrityError(f"INVALID_ISO_DATE:{label}:{value!r}") from exc


def format_canonical_decimal(val: Decimal) -> str:
    """Format a finite Decimal canonically: no -0, no leading zeros, no trailing fractional zeros (CK-X11)."""
    if val.is_nan() or val.is_infinite():
        raise FinancialIntegrityError("NON_FINITE_DECIMAL")
    if val == 0:
        return "0"
    with localcontext(Context(prec=60, traps=[Inexact, Rounded])):
        s = format(val, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    if s in ("", "-0", "+0"):
        return "0"
    if not _CANON_DECIMAL_RE.fullmatch(s):
        raise FinancialIntegrityError(f"NON_CANONICAL_DECIMAL:{s!r}")
    return s


def require_canonical_decimal_str(raw: object, label: str = "decimal") -> Decimal:
    if type(raw) is not str or not _CANON_DECIMAL_RE.fullmatch(raw):
        raise FinancialIntegrityError(f"NON_CANONICAL_DECIMAL:{label}:{raw!r}")
    with localcontext(Context(prec=60, traps=[Inexact, Rounded])):
        try:
            d = Decimal(raw)
        except InvalidOperation as exc:
            raise FinancialIntegrityError(f"INVALID_DECIMAL:{label}:{raw!r}") from exc
    return d


def _fraction_to_exact_decimal(frac: Fraction) -> Decimal | None:
    """Return exact Decimal iff reduced fraction denominator is 2^a * 5^b and fits within 60 digits."""
    num, den = frac.numerator, frac.denominator
    n2 = 0
    while den % 2 == 0:
        den //= 2
        n2 += 1
    n5 = 0
    while den % 5 == 0:
        den //= 5
        n5 += 1
    if den != 1:
        return None
    k = max(n2, n5)
    scaled_num = num * (5 ** (k - n2)) * (2 ** (k - n5))
    try:
        with localcontext(Context(prec=60, traps=[Inexact, Rounded])):
            return Decimal(scaled_num).scaleb(-k)
    except (Inexact, Rounded, InvalidOperation):
        return None


def _quantize_fraction(frac: Fraction, display_precision: int, rounding_mode: str) -> Decimal:
    """Quantize an exact Fraction directly to 10^(-display_precision) with zero double rounding (CK-X8)."""
    if type(display_precision) is not int or not (0 <= display_precision <= 12):
        raise FinancialIntegrityError(f"INVALID_DISPLAY_PRECISION:{display_precision!r}")
    scale = 10 ** display_precision
    scaled = frac * scale
    if rounding_mode == "EXACT":
        if scaled.denominator != 1:
            raise FinancialIntegrityError("EXACT_DISPLAY_LOSES_DIGITS")
        q_int = scaled.numerator
    elif rounding_mode in _ROUNDING_MODES:
        sign = -1 if scaled < 0 else 1
        a = abs(scaled)
        q_abs, rem = divmod(a.numerator, a.denominator)
        twice_rem = rem * 2
        if twice_rem > a.denominator:
            q_abs += 1
        elif twice_rem == a.denominator:
            if rounding_mode == "ROUND_HALF_UP" or (rounding_mode == "ROUND_HALF_EVEN" and (q_abs % 2 == 1)):
                q_abs += 1
        q_int = sign * q_abs
    else:
        raise FinancialIntegrityError(f"UNKNOWN_ROUNDING_MODE:{rounding_mode!r}")
    with localcontext(Context(prec=60, traps=[Inexact, Rounded])):
        out = Decimal(q_int).scaleb(-display_precision)
        if out == 0:
            out = Decimal(0).scaleb(-display_precision)
    return out


def render_display(shown: Decimal, unit_canonical: str, sink: str) -> str:
    """Host-owned deterministic numeric display formatter across all 13 sinks (CK-X1)."""
    if sink not in SINKS_13:
        raise FinancialIntegrityError(f"UNKNOWN_SINK:{sink}")
    if shown.is_nan() or shown.is_infinite():
        raise FinancialIntegrityError("NON_FINITE_DISPLAY")
    neg = shown < 0
    mag = abs(shown)
    exp = shown.as_tuple().exponent
    dp = -exp if isinstance(exp, int) and exp < 0 else 0
    if shown == 0:
        neg = False
        mag = Decimal(0).scaleb(-dp)
    if sink == "csv":
        plain = format(mag, f".{dp}f")
        return f"-{plain}" if neg else plain
    num_txt = f"{mag:,.{dp}f}"
    sign_prefix = "-" if neg else ""
    if unit_canonical == "iso4217:USD":
        return f"{sign_prefix}${num_txt}"
    if unit_canonical == "iso4217:USD/xbrli:shares":
        return f"{sign_prefix}${num_txt}/sh"
    if unit_canonical.startswith("iso4217:"):
        ccy = unit_canonical.split(":", 1)[1]
        return f"{sign_prefix}{ccy} {num_txt}"
    if unit_canonical == "percent":
        return f"{sign_prefix}{num_txt}%"
    if unit_canonical == "bps":
        return f"{sign_prefix}{num_txt} bps"
    if unit_canonical == "xbrli:shares":
        return f"{sign_prefix}{num_txt} shares"
    if unit_canonical == "xbrli:pure":
        return f"{sign_prefix}{num_txt}"
    return f"{sign_prefix}{num_txt} {unit_canonical}"


def tap15_bin_for_target_path(
    target_path: str,
    *,
    bit_length: int = 8,
    name_prefix: str = "bin",
) -> tuple[str, str]:
    """Standard TUF TAP 15 path-hash bin routing (bit_length=8, name_prefix='bin') (CK-X10)."""
    if bit_length != 8 or type(name_prefix) is not str or not name_prefix:
        raise FinancialIntegrityError("INVALID_TAP15_PARAMETERS")
    if type(target_path) is not str or not target_path or target_path.startswith("/") or ".." in target_path.split("/"):
        raise FinancialIntegrityError(f"INVALID_TAP15_TARGET_PATH:{target_path!r}")
    bin_hex = sha256_hex(target_path.encode("utf-8"))[:2]
    return bin_hex, f"{name_prefix}-{bin_hex}"


def verify_tap15_target_entry(entry: dict[str, Any], *, bit_length: int = 8, name_prefix: str = "bin") -> str:
    """Verify that stored tap15_bin agrees with standard TAP 15 target_path routing (CK-X10)."""
    tpath = entry.get("target_path")
    stored_bin = entry.get("tap15_bin")
    expected_bin, role_name = tap15_bin_for_target_path(
        tpath, bit_length=bit_length, name_prefix=name_prefix
    )
    if stored_bin != expected_bin:
        raise FinancialIntegrityError(f"TAP15_BIN_MISMATCH:expected={expected_bin}:got={stored_bin!r}")
    return role_name


def filter_poll_forms(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    accepted = SUPPORTED_FORMS  # MUTANT_M1_LINE
    return [r for r in records if r.get("form") in accepted]


def parse_scale_strict(raw_scale: Any) -> int:
    if raw_scale is None or raw_scale == "":
        return 0
    if isinstance(raw_scale, bool):
        raise FinancialIntegrityError("SCALE_BOOL_REJECTED")
    if isinstance(raw_scale, int):
        val = raw_scale
    elif isinstance(raw_scale, str) and re.fullmatch(r"[+-]?[0-9]+", raw_scale.strip()):
        val = int(raw_scale.strip())  # MUTANT_M2_LINE
    else:
        raise FinancialIntegrityError(f"INVALID_SCALE:{raw_scale!r}")
    if not (-18 <= val <= 18):
        raise FinancialIntegrityError(f"SCALE_OUT_OF_RANGE:{val}")
    return val


def _parse_numwords_en(text: str) -> Decimal | None:
    tok = re.sub(r"[^a-z ]+", " ", text.lower()).strip()
    if tok in _NUMWORDS_EN:
        return Decimal(_NUMWORDS_EN[tok])
    parts = tok.split()
    if len(parts) == 2 and parts[0] in _NUMWORDS_EN and parts[1] == "hundred":
        return Decimal(_NUMWORDS_EN[parts[0]] * 100)
    if len(parts) == 2 and parts[0] in _NUMWORDS_EN and parts[1] in _NUMWORDS_EN and _NUMWORDS_EN[parts[0]] >= 20:
        return Decimal(_NUMWORDS_EN[parts[0]] + _NUMWORDS_EN[parts[1]])
    return None


def parse_ix_nonfraction_value(
    displayed: str,
    raw_scale: Any,
    raw_sign: str | None,
    ix_format: str | None,
) -> tuple[Decimal, int, int, bool]:
    scale = parse_scale_strict(raw_scale)
    fmt = (ix_format or "").strip().lower()
    txt = html.unescape(displayed).replace("\xa0", " ").strip()
    presentation_negated = txt.startswith("(") and txt.endswith(")")
    if presentation_negated:
        txt = txt[1:-1].strip()
    xbrl_sign = -1 if (raw_sign or "").strip() == "-" else 1  # MUTANT_M3_LINE
    if fmt in ("ixt:fixed-zero", "ixt:zerodash", "ixt:numdash"):
        return Decimal("0"), scale, 1, presentation_negated
    try:
        with localcontext(Context(prec=60, traps=[Inexact, Rounded])):
            if fmt == "ixt-sec:numwordsen":
                word_val = _parse_numwords_en(txt)
                if word_val is None:
                    raise FinancialIntegrityError(f"UNPARSEABLE_NUMWORDS:{txt!r}")
                base = word_val
            else:
                if fmt == "ixt:num-comma-decimal":
                    cleaned = txt.replace(" ", "").replace(".", "").replace(",", ".")
                else:
                    cleaned = txt.replace(",", "").replace(" ", "")
                if cleaned in ("", "-", "\u2014", "\u2013"):
                    raise FinancialIntegrityError(f"EMPTY_NUMERIC_WITHOUT_ZERO_FMT:{displayed!r}")
                base = Decimal(cleaned)
            if base.is_nan() or base.is_infinite():
                raise FinancialIntegrityError("NON_FINITE_DECIMAL")
            scaled = base.scaleb(scale)
            if xbrl_sign < 0:
                scaled = -abs(scaled)
            out = Decimal("0") if scaled == 0 else scaled
    except (InvalidOperation, Inexact, Rounded) as exc:
        raise FinancialIntegrityError(f"DECIMAL_PRECISION_OR_PARSE_ERROR:{displayed!r}") from exc
    return out, scale, xbrl_sign, presentation_negated


def _parse_units(raw_text: str) -> dict[str, str]:
    units: dict[str, str] = {}
    for m in re.finditer(r"<(?:[A-Za-z0-9_-]+:)?unit\b([^>]*)>(.*?)</(?:[A-Za-z0-9_-]+:)?unit>", raw_text, re.I | re.S):
        id_m = re.search(r"""\bid\s*=\s*["']([^"']+)["']""", m.group(1), re.I)
        if not id_m:
            continue
        uid = id_m.group(1)
        body = m.group(2)
        if re.search(r"<(?:[A-Za-z0-9_-]+:)?divide\b", body, re.I):
            num = re.findall(r"<(?:[A-Za-z0-9_-]+:)?unitNumerator\b[^>]*>(.*?)</(?:[A-Za-z0-9_-]+:)?unitNumerator>", body, re.I | re.S)
            den = re.findall(r"<(?:[A-Za-z0-9_-]+:)?unitDenominator\b[^>]*>(.*?)</(?:[A-Za-z0-9_-]+:)?unitDenominator>", body, re.I | re.S)
            nm = [x.strip() for x in re.findall(r"<(?:[A-Za-z0-9_-]+:)?measure\b[^>]*>\s*([^<]+?)\s*</(?:[A-Za-z0-9_-]+:)?measure>", num[0], re.I | re.S)] if num else []
            dm = [x.strip() for x in re.findall(r"<(?:[A-Za-z0-9_-]+:)?measure\b[^>]*>\s*([^<]+?)\s*</(?:[A-Za-z0-9_-]+:)?measure>", den[0], re.I | re.S)] if den else []
            if nm and dm:
                units[uid] = "*".join(nm) + "/" + "*".join(dm)
        else:
            ms = [x.strip() for x in re.findall(r"<(?:[A-Za-z0-9_-]+:)?measure\b[^>]*>\s*([^<]+?)\s*</(?:[A-Za-z0-9_-]+:)?measure>", body, re.I | re.S)]
            if ms:
                units[uid] = "*".join(ms)
    return units


def _canonicalize_typed_inner_xml(inner: str) -> str:
    collapsed = re.sub(r">\s+<", "><", inner.strip())
    return " ".join(collapsed.split())


def _parse_contexts(raw_text: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for m in re.finditer(r"<(?:[A-Za-z0-9_-]+:)?context\b([^>]*)>(.*?)</(?:[A-Za-z0-9_-]+:)?context>", raw_text, re.I | re.S):
        id_m = re.search(r"""\bid\s*=\s*["']([^"']+)["']""", m.group(1), re.I)
        if not id_m:
            continue
        cid = id_m.group(1)
        body = m.group(2)
        has_forever = bool(re.search(r"<(?:[A-Za-z0-9_-]+:)?forever\b", body, re.I))
        sd = re.search(r"<(?:[A-Za-z0-9_-]+:)?startDate>\s*([0-9-]+)\s*</(?:[A-Za-z0-9_-]+:)?startDate>", body, re.I)
        ed = re.search(r"<(?:[A-Za-z0-9_-]+:)?endDate>\s*([0-9-]+)\s*</(?:[A-Za-z0-9_-]+:)?endDate>", body, re.I)
        inst = re.search(r"<(?:[A-Za-z0-9_-]+:)?instant>\s*([0-9-]+)\s*</(?:[A-Za-z0-9_-]+:)?instant>", body, re.I)

        dim_entries: list[tuple[str, str, str]] = []
        for em in re.finditer(
            r"""<(?:[A-Za-z0-9_-]+:)?explicitMember\b[^>]*\bdimension\s*=\s*["']([^"']+)["'][^>]*>(.*?)</(?:[A-Za-z0-9_-]+:)?explicitMember>""",
            body, re.I | re.S,
        ):
            dim_entries.append(("explicit", em.group(1).strip(), " ".join(em.group(2).split())))
        for tm in re.finditer(
            r"""<(?:[A-Za-z0-9_-]+:)?typedMember\b[^>]*\bdimension\s*=\s*["']([^"']+)["'][^>]*>(.*?)</(?:[A-Za-z0-9_-]+:)?typedMember>""",
            body, re.I | re.S,
        ):
            dim_entries.append(("typed", tm.group(1).strip(), _canonicalize_typed_inner_xml(tm.group(2))))
        dim_entries.sort()

        has_dim = bool(dim_entries) or bool(re.search(r"<(?:[A-Za-z0-9_-]+:)?(?:segment|scenario)\b", body, re.I))
        dim_digest = sha256_hex(canonical_json(dim_entries).encode("ascii")) if has_dim else sha256_hex(b"")

        if has_forever:
            out[cid] = {
                "period_kind": "forever",
                "period_start": None,
                "period_end": None,
                "is_dimensional": has_dim,
                "dimension_digest": dim_digest,
            }
        elif inst:
            out[cid] = {
                "period_kind": "instant",
                "period_start": None,
                "period_end": inst.group(1),
                "is_dimensional": has_dim,
                "dimension_digest": dim_digest,
            }
        elif sd and ed:
            out[cid] = {
                "period_kind": "duration",
                "period_start": sd.group(1),
                "period_end": ed.group(1),
                "is_dimensional": has_dim,
                "dimension_digest": dim_digest,
            }
        else:
            out[cid] = {
                "period_kind": "invalid",
                "period_start": None,
                "period_end": None,
                "is_dimensional": has_dim,
                "dimension_digest": dim_digest,
            }
    return out


class _IxbrlDocumentScanner(HTMLParser):
    """Tag-balanced Inline XBRL scanner handling nested tags, ix:hidden, ix:exclude, and ix:continuation (CK-X9)."""

    def __init__(self, raw_bytes: bytes, raw_text: str) -> None:
        super().__init__(convert_charrefs=True)
        self._raw_bytes = raw_bytes
        self._lines = raw_text.splitlines(keepends=True)
        self._line_start_bytes: list[int] = []
        acc = 0
        for ln in self._lines:
            self._line_start_bytes.append(acc)
            acc += len(ln.encode("utf-8"))
        self._cur_line = 0
        self._cur_col = 0
        self._cur_byte = 0

        self._hidden_depth = 0
        self._exclude_depth = 0
        self._nf_stack: list[dict[str, Any]] = []
        self._nn_stack: list[dict[str, Any]] = []
        self._cont_stack: list[dict[str, Any]] = []

        self.nonfractions: list[dict[str, Any]] = []
        self.nonnumerics: list[dict[str, Any]] = []
        self.continuations: dict[str, tuple[str, str | None]] = {}

    def _pos_to_byte(self, pos: tuple[int, int]) -> int:
        lineno, col = pos
        if lineno < 1 or lineno > len(self._lines):
            return len(self._raw_bytes)
        if lineno != self._cur_line:
            self._cur_line = lineno
            self._cur_col = 0
            self._cur_byte = self._line_start_bytes[lineno - 1]
        if col > self._cur_col:
            self._cur_byte += len(self._lines[lineno - 1][self._cur_col:col].encode("utf-8"))
            self._cur_col = col
        elif col < self._cur_col:
            self._cur_byte = self._line_start_bytes[lineno - 1] + len(self._lines[lineno - 1][:col].encode("utf-8"))
            self._cur_col = col
        return self._cur_byte

    def _end_of_tag_byte(self, start_byte: int) -> int:
        gt = self._raw_bytes.find(b">", start_byte)
        return (gt + 1) if gt != -1 else len(self._raw_bytes)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        bstart = self._pos_to_byte(self.getpos())
        amap = {k.lower(): (v if v is not None else "") for k, v in attrs}
        if t == "ix:hidden":
            self._hidden_depth += 1
        elif t == "ix:exclude":
            self._exclude_depth += 1
        elif t == "ix:nonfraction":
            self._nf_stack.append({
                "attrs": amap,
                "byte_start": bstart,
                "in_hidden": self._hidden_depth > 0,
                "chunks": [],
            })
        elif t == "ix:nonnumeric":
            self._nn_stack.append({
                "attrs": amap,
                "byte_start": bstart,
                "in_hidden": self._hidden_depth > 0,
                "chunks": [],
            })
        elif t == "ix:continuation":
            self._cont_stack.append({
                "attrs": amap,
                "chunks": [],
            })

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        bstart = self._pos_to_byte(self.getpos())
        bend = self._end_of_tag_byte(bstart)
        amap = {k.lower(): (v if v is not None else "") for k, v in attrs}
        if t == "ix:nonfraction" and self._hidden_depth == 0:
            self.nonfractions.append({
                "attrs": amap,
                "byte_start": bstart,
                "byte_end": bend,
                "text": "",
            })
        elif t == "ix:nonnumeric" and self._hidden_depth == 0:
            self.nonnumerics.append({
                "attrs": amap,
                "byte_start": bstart,
                "byte_end": bend,
                "text": "",
            })

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        bpos = self._pos_to_byte(self.getpos())
        bend = self._end_of_tag_byte(bpos)
        if t == "ix:hidden":
            if self._hidden_depth > 0:
                self._hidden_depth -= 1
        elif t == "ix:exclude":
            if self._exclude_depth > 0:
                self._exclude_depth -= 1
        elif t == "ix:nonfraction" and self._nf_stack:
            frame = self._nf_stack.pop()
            if not frame["in_hidden"]:
                self.nonfractions.append({
                    "attrs": frame["attrs"],
                    "byte_start": frame["byte_start"],
                    "byte_end": bend,
                    "text": "".join(frame["chunks"]),
                })
        elif t == "ix:nonnumeric" and self._nn_stack:
            frame = self._nn_stack.pop()
            if not frame["in_hidden"]:
                self.nonnumerics.append({
                    "attrs": frame["attrs"],
                    "byte_start": frame["byte_start"],
                    "byte_end": bend,
                    "text": " ".join("".join(frame["chunks"]).split()),
                })
        elif t == "ix:continuation" and self._cont_stack:
            frame = self._cont_stack.pop()
            cid = frame["attrs"].get("id", "")
            if cid:
                nxt = frame["attrs"].get("continuedat") or None
                self.continuations[cid] = (" ".join("".join(frame["chunks"]).split()), nxt)

    def handle_data(self, data: str) -> None:
        if self._exclude_depth > 0:
            return
        for frame in self._nf_stack:
            frame["chunks"].append(data)
        for frame in self._nn_stack:
            frame["chunks"].append(data)
        for frame in self._cont_stack:
            frame["chunks"].append(data)


def verify_fact_record_invariants(rec: dict[str, Any]) -> None:
    """Verify canonical decimal, period_kind/period_start coupling, decimals grammar, and digest (CK-X4, CK-X11)."""
    pkind = rec.get("period_kind")
    pstart = rec.get("period_start")
    pend = rec.get("period_end")
    _parse_iso_date(pend, "period_end")
    if pkind == "instant":
        if pstart is not None:
            raise FinancialIntegrityError("INSTANT_HAS_PERIOD_START")
    elif pkind == "duration":
        if type(pstart) is not str:
            raise FinancialIntegrityError("DURATION_MISSING_PERIOD_START")
        d_start = _parse_iso_date(pstart, "period_start")
        d_end = _parse_iso_date(pend, "period_end")
        if d_start > d_end:
            raise FinancialIntegrityError("DURATION_INVERTED_PERIOD")
    else:
        raise FinancialIntegrityError(f"INVALID_PERIOD_KIND:{pkind!r}")

    dec = rec.get("decimals")
    if type(dec) is not str or not _DECIMALS_RE.fullmatch(dec):
        raise FinancialIntegrityError(f"INVALID_DECIMALS:{dec!r}")
    require_canonical_decimal_str(rec.get("scaled_decimal"), "scaled_decimal")

    stored_digest = rec.get("fact_digest_sha256")
    without_digest = {k: v for k, v in rec.items() if k != "fact_digest_sha256"}
    recomputed_digest = sha256_hex(canonical_json(without_digest).encode("ascii"))
    if stored_digest != recomputed_digest:
        raise FinancialIntegrityError("FACT_DIGEST_TAMPERED")


def parse_inline_xbrl_facts(
    raw_bytes: bytes,
    *,
    cik: str,
    accession_no: str,
    form_type: str,
    filing_date: str,
    primary_doc: str,
    feed: str = FORWARD_FEED_WRITE,
) -> list[dict[str, Any]]:
    if feed not in ALLOWED_FEEDS_READ:
        raise FinancialIntegrityError(f"UNSUPPORTED_FEED:{feed}")
    doc_sha = sha256_hex(raw_bytes)
    raw_text = raw_bytes.decode("utf-8", errors="strict")
    units = _parse_units(raw_text)
    contexts = _parse_contexts(raw_text)

    scanner = _IxbrlDocumentScanner(raw_bytes, raw_text)
    scanner.feed(raw_text)
    scanner.close()

    # Preserve document opening order
    ordered_nf = sorted(scanner.nonfractions, key=lambda x: (x["byte_start"], x["byte_end"]))
    results: list[dict[str, Any]] = []
    idx = 0
    for item in ordered_nf:
        attrs = item["attrs"]
        concept = attrs.get("name", "")
        if ":" not in concept:
            continue
        if attrs.get("xsi:nil", "").strip().lower() == "true":
            continue
        if "continuedat" in attrs:
            raise FinancialIntegrityError("CONTINUEDAT_FORBIDDEN_ON_NONFRACTION")

        cref = attrs.get("contextref", "").strip()
        if not cref or cref not in contexts:
            raise FinancialIntegrityError(f"UNRESOLVED_CONTEXT:{cref!r}")
        ctx = contexts[cref]
        if ctx["period_kind"] == "forever":
            raise FinancialIntegrityError(f"UNSUPPORTED_FOREVER_CONTEXT:{cref!r}")
        if ctx["period_kind"] not in ("instant", "duration"):
            raise FinancialIntegrityError(f"INVALID_CONTEXT_PERIOD:{cref!r}")

        uref = attrs.get("unitref", "").strip()
        if not uref or uref not in units:
            raise FinancialIntegrityError(f"UNRESOLVED_UNIT:{uref!r}")
        ucan = units[uref]

        raw_decimals = attrs.get("decimals", "").strip()
        if not _DECIMALS_RE.fullmatch(raw_decimals):
            raise FinancialIntegrityError(f"INVALID_DECIMALS:{raw_decimals!r}")

        prefix = concept.split(":", 1)[0].lower()
        taxonomy_map = {
            "us-gaap": "us-gaap-2026",
            "ifrs-full": "ifrs-full-2025",
            "dei": "dei",
            "srt": "srt",
            "ecd": "ecd",
        }
        taxonomy = taxonomy_map.get(prefix, "issuer-extension")
        ext_status = "EXACT_STANDARD" if taxonomy != "issuer-extension" else "EXACT_ISSUER"
        basis = "IFRS" if taxonomy == "ifrs-full-2025" else "US_GAAP"

        inner_txt = item["text"]
        raw_scale = attrs.get("scale")
        raw_sign = attrs.get("sign")
        ix_fmt = attrs.get("format", "raw-decimal")
        scaled_val, scale_int, xbrl_sign, pres_neg = parse_ix_nonfraction_value(
            inner_txt, raw_scale, raw_sign, ix_fmt
        )
        fid = attrs.get("id") or f"f-{idx:05d}"
        idx += 1
        scaled_str = format_canonical_decimal(scaled_val)
        rec = {
            "schema_version": "xbrl_fact_record.v1",
            "feed": feed,
            "cik": cik.zfill(10),
            "accession_no": accession_no,
            "form_type": form_type,
            "filing_date": filing_date,
            "primary_doc": primary_doc,
            "document_sha256": doc_sha,
            "fact_id": fid,
            "taxonomy": taxonomy,
            "concept_qname": concept,
            "extension_status": ext_status,
            "context_ref": cref,
            "period_kind": ctx["period_kind"],
            "period_start": ctx["period_start"],
            "period_end": ctx["period_end"],
            "is_dimensional": ctx["is_dimensional"],
            "dimension_digest": ctx["dimension_digest"],
            "unit_ref": uref,
            "unit_canonical": ucan,
            "reporting_basis": basis,
            "ix_format": ix_fmt,
            "raw_displayed": inner_txt.strip() or "0",
            "scale": scale_int,
            "decimals": raw_decimals,
            "xbrl_sign": xbrl_sign,
            "presentation_negated": pres_neg,
            "analytical_sign": xbrl_sign,
            "scaled_decimal": scaled_str,
            "byte_start": item["byte_start"],
            "byte_end": item["byte_end"],
            "continuation_count": 0,
        }
        rec["fact_digest_sha256"] = sha256_hex(canonical_json(rec).encode("ascii"))
        verify_fact_record_invariants(rec)
        results.append(rec)
    return results


def parse_inline_xbrl_nonnumeric(raw_bytes: bytes) -> list[dict[str, Any]]:
    """Extract displayed ix:nonNumeric disclosures with tag-balanced nesting, ix:exclude drop, and ix:continuation."""
    raw_text = raw_bytes.decode("utf-8", errors="strict")
    contexts = _parse_contexts(raw_text)
    scanner = _IxbrlDocumentScanner(raw_bytes, raw_text)
    scanner.feed(raw_text)
    scanner.close()

    ordered_nn = sorted(scanner.nonnumerics, key=lambda x: (x["byte_start"], x["byte_end"]))
    out: list[dict[str, Any]] = []
    for item in ordered_nn:
        attrs = item["attrs"]
        concept = attrs.get("name", "")
        if ":" not in concept:
            continue
        cref = attrs.get("contextref", "").strip()
        if not cref or cref not in contexts:
            raise FinancialIntegrityError(f"UNRESOLVED_CONTEXT:{cref!r}")
        text = item["text"]
        cont_count = 0
        nxt = attrs.get("continuedat")
        seen_cont: set[str] = set()
        while nxt and nxt in scanner.continuations and nxt not in seen_cont:
            seen_cont.add(nxt)
            ctext, nxt = scanner.continuations[nxt]
            text = f"{text} {ctext}".strip()
            cont_count += 1
        out.append({
            "concept_qname": concept,
            "context_ref": cref,
            "text": " ".join(text.split()),
            "byte_start": item["byte_start"],
            "byte_end": item["byte_end"],
            "continuation_count": cont_count,
        })
    return out


def _require_arity(op: str, args: list[Any], *, exact: int | None = None, minimum: int | None = None) -> None:
    if exact is not None and len(args) != exact:
        raise FinancialIntegrityError(f"AST_ARITY_MISMATCH:{op}:expected={exact}:got={len(args)}")
    if minimum is not None and len(args) < minimum:
        raise FinancialIntegrityError(f"AST_ARITY_MISMATCH:{op}:min={minimum}:got={len(args)}")


def _same_period(a: EvalResult, b: EvalResult) -> bool:
    return (a.period_kind, a.period_start, a.period_end) == (b.period_kind, b.period_start, b.period_end)


def eval_formula_ast(node: dict[str, Any], facts_by_digest: dict[str, dict[str, Any]]) -> EvalResult:
    """Typed closed-AST evaluator enforcing arity, units, periods, digest integrity, and exact arithmetic (CK-X5, CK-X8)."""
    if not isinstance(node, dict):
        raise FinancialIntegrityError("INVALID_AST_NODE")
    op = node.get("op")
    if op not in CLOSED_AST_OPS:
        raise FinancialIntegrityError(f"UNKNOWN_AST_OP:{op!r}")

    if op == "LEAF":
        if "args" in node and node["args"] not in ([], None):
            raise FinancialIntegrityError("AST_ARITY_MISMATCH:LEAF:expected=0")
        fd = node.get("fact_digest")
        if type(fd) is not str or fd not in facts_by_digest:
            raise FinancialIntegrityError(f"UNKNOWN_FACT_DIGEST:{fd!r}")
        rec = facts_by_digest[fd]
        verify_fact_record_invariants(rec)
        if rec["fact_digest_sha256"] != fd:
            raise FinancialIntegrityError("FACT_DIGEST_TAMPERED")
        val = require_canonical_decimal_str(rec["scaled_decimal"], "scaled_decimal")
        return EvalResult(
            value=val,
            exact_fraction=Fraction(val),
            unit=rec["unit_canonical"],
            period_kind=rec["period_kind"],
            period_start=rec["period_start"],
            period_end=rec["period_end"],
            leaf_digests=frozenset({fd}),
            leaf_decimals=(rec["decimals"],),
            exact_terminating=True,
        )

    raw_args = node.get("args")
    if not isinstance(raw_args, list):
        raise FinancialIntegrityError(f"INVALID_AST_ARGS:{op}")
    children = [eval_formula_ast(child, facts_by_digest) for child in raw_args]
    all_leaves = frozenset().union(*(c.leaf_digests for c in children)) if children else frozenset()
    all_decs = tuple(d for c in children for d in c.leaf_decimals)

    if op == "NEGATE":
        _require_arity(op, children, exact=1)
        c0 = children[0]
        return EvalResult(
            value=-c0.value, exact_fraction=-c0.exact_fraction, unit=c0.unit,
            period_kind=c0.period_kind, period_start=c0.period_start, period_end=c0.period_end,
            leaf_digests=c0.leaf_digests, leaf_decimals=c0.leaf_decimals, exact_terminating=c0.exact_terminating,
        )

    if op == "ADD":
        _require_arity(op, children, minimum=2)
        c0 = children[0]
        for c in children[1:]:
            if c.unit != c0.unit:
                raise FinancialIntegrityError(f"AST_UNIT_MISMATCH:ADD:{c0.unit}!={c.unit}")
            if not _same_period(c0, c):
                raise FinancialIntegrityError("AST_PERIOD_MISMATCH:ADD")
        vals = [c.value for c in children]
        with localcontext(Context(prec=60, traps=[Inexact, Rounded])):
            total = sum(vals, Decimal("0"))  # MUTANT_M4_LINE
        frac_total = sum((c.exact_fraction for c in children), Fraction(0))
        return EvalResult(
            value=total, exact_fraction=frac_total, unit=c0.unit,
            period_kind=c0.period_kind, period_start=c0.period_start, period_end=c0.period_end,
            leaf_digests=all_leaves, leaf_decimals=all_decs,
            exact_terminating=all(c.exact_terminating for c in children),
        )

    if op == "SUB":
        _require_arity(op, children, exact=2)
        c0, c1 = children
        if c0.unit != c1.unit:
            raise FinancialIntegrityError(f"AST_UNIT_MISMATCH:SUB:{c0.unit}!={c1.unit}")
        if not _same_period(c0, c1):
            raise FinancialIntegrityError("AST_PERIOD_MISMATCH:SUB")
        with localcontext(Context(prec=60, traps=[Inexact, Rounded])):
            diff = c0.value - c1.value
        return EvalResult(
            value=diff, exact_fraction=c0.exact_fraction - c1.exact_fraction, unit=c0.unit,
            period_kind=c0.period_kind, period_start=c0.period_start, period_end=c0.period_end,
            leaf_digests=all_leaves, leaf_decimals=all_decs,
            exact_terminating=c0.exact_terminating and c1.exact_terminating,
        )

    if op == "MUL":
        _require_arity(op, children, minimum=2)
        c0 = children[0]
        for c in children[1:]:
            if not _same_period(c0, c):
                raise FinancialIntegrityError("AST_PERIOD_MISMATCH:MUL")
        with localcontext(Context(prec=60, traps=[Inexact, Rounded])):
            prod = Decimal("1")
            for c in children:
                prod = prod * c.value
        frac_prod = Fraction(1)
        for c in children:
            frac_prod *= c.exact_fraction
        unit = c0.unit
        for c in children[1:]:
            if c.unit == "xbrli:pure":
                continue
            if unit == "xbrli:pure":
                unit = c.unit
            elif "/" in unit and unit.split("/", 1)[1] == c.unit:
                unit = unit.split("/", 1)[0]
            else:
                unit = f"{unit}*{c.unit}"
        return EvalResult(
            value=prod, exact_fraction=frac_prod, unit=unit,
            period_kind=c0.period_kind, period_start=c0.period_start, period_end=c0.period_end,
            leaf_digests=all_leaves, leaf_decimals=all_decs,
            exact_terminating=all(c.exact_terminating for c in children),
        )

    if op == "DIV":
        _require_arity(op, children, exact=2)
        c0, c1 = children
        if c0.period_end != c1.period_end:
            raise FinancialIntegrityError("AST_PERIOD_MISMATCH:DIV")
        if c1.exact_fraction == 0:
            raise FinancialIntegrityError("NO_VALID_GROWTH_BASE")
        frac = c0.exact_fraction / c1.exact_fraction
        exact_dec = _fraction_to_exact_decimal(frac)
        unit = "xbrli:pure" if c0.unit == c1.unit else (c0.unit if c1.unit == "xbrli:pure" else f"{c0.unit}/{c1.unit}")
        with localcontext(Context(prec=60)):
            approx = Decimal(frac.numerator) / Decimal(frac.denominator)
        return EvalResult(
            value=exact_dec if exact_dec is not None else approx,
            exact_fraction=frac,
            unit=unit,
            period_kind=c0.period_kind,
            period_start=c0.period_start,
            period_end=c0.period_end,
            leaf_digests=all_leaves,
            leaf_decimals=all_decs,
            exact_terminating=exact_dec is not None,
        )

    if op == "YOY_PCT":
        _require_arity(op, children, exact=2)
        c0, c1 = children
        if c0.unit != c1.unit:
            raise FinancialIntegrityError(f"AST_UNIT_MISMATCH:YOY_PCT:{c0.unit}!={c1.unit}")
        if c0.period_kind != c1.period_kind:
            raise FinancialIntegrityError("AST_PERIOD_MISMATCH:YOY_PCT")
        if _parse_iso_date(c0.period_end, "c0.period_end") <= _parse_iso_date(c1.period_end, "c1.period_end"):
            raise FinancialIntegrityError("AST_PERIOD_MISMATCH:YOY_PCT_ORDER")
        if c0.period_kind == "duration":
            d0 = (_parse_iso_date(c0.period_end, "c0e") - _parse_iso_date(c0.period_start or "", "c0s")).days
            d1 = (_parse_iso_date(c1.period_end, "c1e") - _parse_iso_date(c1.period_start or "", "c1s")).days
            if abs(d0 - d1) > 45:
                raise FinancialIntegrityError("AST_PERIOD_MISMATCH:YOY_PCT_DURATION_SCOPE")
        if c1.exact_fraction == 0:
            raise FinancialIntegrityError("NO_VALID_GROWTH_BASE")
        frac = ((c0.exact_fraction - c1.exact_fraction) / abs(c1.exact_fraction)) * 100
        exact_dec = _fraction_to_exact_decimal(frac)
        with localcontext(Context(prec=60)):
            approx = Decimal(frac.numerator) / Decimal(frac.denominator)
        return EvalResult(
            value=exact_dec if exact_dec is not None else approx,
            exact_fraction=frac,
            unit="percent",
            period_kind=c0.period_kind,
            period_start=c0.period_start,
            period_end=c0.period_end,
            leaf_digests=all_leaves,
            leaf_decimals=all_decs,
            exact_terminating=exact_dec is not None,
        )

    if op == "BPS_DIFF":
        _require_arity(op, children, exact=2)
        c0, c1 = children
        if c0.unit != c1.unit or c0.unit != "xbrli:pure":
            raise FinancialIntegrityError(f"AST_UNIT_MISMATCH:BPS_DIFF:{c0.unit}:{c1.unit}")
        if c0.period_kind != c1.period_kind:
            raise FinancialIntegrityError("AST_PERIOD_MISMATCH:BPS_DIFF")
        with localcontext(Context(prec=60, traps=[Inexact, Rounded])):
            bps = (c0.value - c1.value) * Decimal("10000")
        return EvalResult(
            value=bps, exact_fraction=(c0.exact_fraction - c1.exact_fraction) * 10000, unit="bps",
            period_kind=c0.period_kind, period_start=c0.period_start, period_end=c0.period_end,
            leaf_digests=all_leaves, leaf_decimals=all_decs,
            exact_terminating=c0.exact_terminating and c1.exact_terminating,
        )

    if op == "TTM_SUM":
        _require_arity(op, children, exact=4)
        u0 = children[0].unit
        spans: list[tuple[datetime.date, datetime.date, EvalResult]] = []
        for c in children:
            if c.unit != u0:
                raise FinancialIntegrityError(f"AST_UNIT_MISMATCH:TTM_SUM:{u0}!={c.unit}")
            if c.period_kind != "duration" or c.period_start is None:
                raise FinancialIntegrityError("TTM_REQUIRES_QUARTERLY_DURATIONS")
            ds = _parse_iso_date(c.period_start, "ttm.start")
            de = _parse_iso_date(c.period_end, "ttm.end")
            dur = (de - ds).days
            if not (75 <= dur <= 110):
                raise FinancialIntegrityError(f"TTM_REQUIRES_QUARTERLY_DURATIONS:days={dur}")
            spans.append((ds, de, c))
        spans.sort(key=lambda t: (t[0], t[1]))
        for i in range(3):
            gap = (spans[i + 1][0] - spans[i][1]).days
            if not (0 <= gap <= 2):
                raise FinancialIntegrityError(f"TTM_NON_CONTIGUOUS_OR_OVERLAPPING:gap={gap}")
        with localcontext(Context(prec=60, traps=[Inexact, Rounded])):
            total = sum((c.value for c in children), Decimal("0"))
        return EvalResult(
            value=total,
            exact_fraction=sum((c.exact_fraction for c in children), Fraction(0)),
            unit=u0,
            period_kind="duration",
            period_start=spans[0][2].period_start,
            period_end=spans[-1][2].period_end,
            leaf_digests=all_leaves,
            leaf_decimals=all_decs,
            exact_terminating=all(c.exact_terminating for c in children),
        )

    if op == "Q4_FROM_FY_YTD":
        _require_arity(op, children, exact=2)
        fy, ytd = children
        if fy.unit != ytd.unit:
            raise FinancialIntegrityError(f"AST_UNIT_MISMATCH:Q4_FROM_FY_YTD:{fy.unit}!={ytd.unit}")
        if fy.period_kind != "duration" or ytd.period_kind != "duration" or fy.period_start is None or ytd.period_start is None:
            raise FinancialIntegrityError("Q4_REQUIRES_DURATIONS")
        if fy.period_start != ytd.period_start:
            raise FinancialIntegrityError("Q4_PERIOD_START_MISMATCH")
        fy_s = _parse_iso_date(fy.period_start, "fy.start")
        fy_e = _parse_iso_date(fy.period_end, "fy.end")
        ytd_e = _parse_iso_date(ytd.period_end, "ytd.end")
        if not (ytd_e < fy_e):
            raise FinancialIntegrityError("Q4_ENDS_NOT_NESTED")
        fy_days = (fy_e - fy_s).days
        q4_days = (fy_e - ytd_e).days
        if not (340 <= fy_days <= 385) or not (75 <= q4_days <= 110):
            raise FinancialIntegrityError(f"Q4_INVALID_FISCAL_SCOPE:fy={fy_days}:q4={q4_days}")
        q4_start = (ytd_e + datetime.timedelta(days=1)).isoformat()
        with localcontext(Context(prec=60, traps=[Inexact, Rounded])):
            q4_val = fy.value - ytd.value
        return EvalResult(
            value=q4_val, exact_fraction=fy.exact_fraction - ytd.exact_fraction, unit=fy.unit,
            period_kind="duration", period_start=q4_start, period_end=fy.period_end,
            leaf_digests=all_leaves, leaf_decimals=all_decs,
            exact_terminating=fy.exact_terminating and ytd.exact_terminating,
        )

    raise FinancialIntegrityError(f"UNHANDLED_OP:{op}")


def _decimals_rank(dec: str) -> int:
    return 1000 if dec == "INF" else int(dec)


def _values_agree_at_decimals(v1: Decimal, d1: str, v2: Decimal, d2: str) -> bool:
    if v1 == v2:
        return True
    if d1 == "INF" and d2 == "INF":
        return False
    coarse = min(_decimals_rank(d1), _decimals_rank(d2))
    q = Decimal(1).scaleb(-coarse)
    half_ulp = Decimal("0.5").scaleb(-coarse)
    with localcontext(Context(prec=60)):
        return (
            v1.quantize(q, rounding=ROUND_HALF_EVEN) == v2.quantize(q, rounding=ROUND_HALF_EVEN)
            and abs(v1 - v2) <= half_ulp
        )


def resolve_lineage_as_of(
    filings: list[dict[str, Any]],
    *,
    as_of_date: str,
    temporal_view: str = "AS_KNOWN_AT",
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Resolve effective facts and amendment chain using full 6-tuple keys without lookahead (CK-X2, CK-X7)."""
    _parse_iso_date(as_of_date, "as_of_date")
    ordered = sorted(filings, key=lambda f: (f["filing_date"], f["accession_no"]))
    visible = [f for f in ordered if f["filing_date"] <= as_of_date]  # MUTANT_M6_LINE
    if temporal_view == "AS_FILED":
        eligible = visible[:1]
    elif temporal_view == "AS_KNOWN_AT":
        eligible = visible
    elif temporal_view == "LATEST_RECONCILED":
        eligible = ordered
    else:
        raise FinancialIntegrityError(f"INVALID_TEMPORAL_VIEW:{temporal_view}")
    if not eligible:
        raise FinancialIntegrityError("NO_FILINGS_VISIBLE_AT_AS_OF")

    effective: dict[tuple[str, str, str | None, str, str, str], dict[str, Any]] = {}
    root = eligible[0]
    head = eligible[-1]
    non_reliance_active = False
    nr_acc: str | None = None
    nr_date: str | None = None
    rein_acc: str | None = None
    rein_date: str | None = None
    affected: set[str] = set()
    edge_kind = "ORIGIN"
    scope = "NONE"

    for f in eligible:
        fscope = f.get("amendment_scope", "NONE")
        if fscope == "NON_RELIANCE_8K_402":
            non_reliance_active = True
            nr_acc = f["accession_no"]
            nr_date = f["filing_date"]
            edge_kind = "ANNOUNCES_NON_RELIANCE"
            scope = "NON_RELIANCE_8K_402"
            affected.update(f.get("affected_concepts", []))
            continue
        if fscope == "EXHIBIT_ONLY":
            edge_kind = "CORRECTS_EXHIBIT"
            scope = "EXHIBIT_ONLY"
            continue
        if fscope == "RESTATEMENT_SCOPE_UNRESOLVED":
            raise FinancialIntegrityError("RESTATEMENT_SCOPE_UNRESOLVED")
        if fscope == "FINANCIAL_RESTATEMENT":
            edge_kind = "RESTATES_PERIOD"
            scope = "FINANCIAL_RESTATEMENT"
            if non_reliance_active:
                non_reliance_active = False
                rein_acc = f["accession_no"]
                rein_date = f["filing_date"]
        for fact in f.get("facts", []):
            key = (
                fact["concept_qname"],
                fact["period_kind"],
                fact["period_start"],
                fact["period_end"],
                fact["unit_canonical"],
                fact["dimension_digest"],
            )
            if key in effective:
                prev = effective[key]
                if prev["accession_no"] == fact["accession_no"]:
                    # Same accession duplicate mention (e.g. statement + footnote): keep higher precision, never restate.
                    if _decimals_rank(fact["decimals"]) > _decimals_rank(prev["decimals"]):
                        effective[key] = fact
                    continue
                if not _values_agree_at_decimals(
                    Decimal(prev["scaled_decimal"]), prev["decimals"],
                    Decimal(fact["scaled_decimal"]), fact["decimals"],
                ):
                    affected.add(fact["concept_qname"])
            effective[key] = fact

    chain = {
        "schema_version": "filing_amendment_chain.v1",
        "cik": root["cik"].zfill(10),
        "root_accession_no": root["accession_no"],
        "root_form_type": root["form_type"],
        "root_filing_date": root["filing_date"],
        "head_accession_no": head["accession_no"],
        "head_form_type": head["form_type"],
        "head_filing_date": head["filing_date"],
        "edge_kind": edge_kind,
        "amendment_scope": scope,
        "ordered_accessions": [f["accession_no"] for f in eligible],
        "affected_concepts": sorted(affected),
        "non_reliance_active": non_reliance_active,
        "non_reliance_accession": nr_acc,
        "non_reliance_date": nr_date,
        "reinstated_by_accession": rein_acc,
        "reinstated_date": rein_date,
        "revision_count": max(0, len(eligible) - 1),
        "as_of_cutoff_date": as_of_date,
    }
    chain["chain_id"] = sha256_hex(canonical_json(chain).encode("ascii"))
    facts_by_key = {f"{k[0]}|{k[1]}|{k[2] or ''}|{k[3]}|{k[4]}|{k[5]}": v for k, v in effective.items()}
    return chain, facts_by_key


def compile_sink_template(
    template_text: str,
    sink: str,
    proofs_by_slot: dict[str, dict[str, Any]],
    facts_by_digest: dict[str, dict[str, Any]],
) -> str:
    """Deterministic 13-sink host slot compiler verifying AST, decimals, display render, and unbound literals (CK-X1..X8)."""
    if sink not in SINKS_13:
        raise FinancialIntegrityError(f"UNKNOWN_SINK:{sink}")
    prose_without_slots = _SLOT_RE.sub("", template_text)
    prose_sanitized = _SEC_FORM_ITEM_ALLOWLIST_RE.sub(" ", prose_without_slots)
    if _UNBOUND_NUM_RE.search(prose_sanitized):  # MUTANT_M5_LINE
        raise FinancialIntegrityError(f"UNGROUNDED_NUMERIC_LITERAL_IN_SINK:{sink}")

    def _replace(m: re.Match[str]) -> str:
        token = m.group(0)
        if token not in proofs_by_slot:
            raise FinancialIntegrityError(f"UNKNOWN_SLOT_TOKEN:{token}")
        proof = proofs_by_slot[token]
        if proof["sink"] != sink:
            raise FinancialIntegrityError(f"SINK_MISMATCH:{proof['sink']}!={sink}")
        if proof["non_reliance_blocked"]:
            raise FinancialIntegrityError("NON_RELIANCE_BLOCKED")
        ast_obj = json.loads(proof["ast_canonical_json"])
        if ast_obj.get("op") != proof["ast_op"]:
            raise FinancialIntegrityError("AST_OP_MISMATCH")

        eval_res = eval_formula_ast(ast_obj, facts_by_digest)
        if eval_res.leaf_digests != frozenset(proof["leaf_fact_digests"]):
            raise FinancialIntegrityError("LEAF_DIGEST_SET_MISMATCH")
        expected_accs = {facts_by_digest[d]["accession_no"] for d in eval_res.leaf_digests}
        if expected_accs != set(proof["source_accessions"]):
            raise FinancialIntegrityError("SOURCE_ACCESSIONS_MISMATCH")
        if eval_res.unit != proof["unit_canonical"]:
            raise FinancialIntegrityError(f"PROOF_UNIT_MISMATCH:{eval_res.unit}!={proof['unit_canonical']}")

        claimed_exact = require_canonical_decimal_str(proof["exact_decimal"], "exact_decimal")
        if eval_res.exact_terminating:
            if eval_res.value != claimed_exact:
                raise FinancialIntegrityError("PROOF_RECOMPUTATION_MISMATCH")
        else:
            # Non-terminating rational (e.g. DIV / YOY_PCT): exact_decimal must equal exact quantized value at display_precision
            q_check = _quantize_fraction(eval_res.exact_fraction, proof["display_precision"], proof["rounding_mode"])
            if claimed_exact != q_check:
                raise FinancialIntegrityError("PROOF_RECOMPUTATION_MISMATCH")

        # Enforce CK-X4: display_precision must not be finer than leaf reported decimals
        dp = proof["display_precision"]
        if proof["ast_op"] in _UNIT_PRESERVING_OPS:
            finite_decs = [int(d) for d in eval_res.leaf_decimals if d != "INF"]
            if finite_decs:
                coarsest = min(finite_decs)
                max_allowed_dp = max(0, coarsest)
                if dp > max_allowed_dp:
                    raise FinancialIntegrityError(
                        f"DISPLAY_PRECISION_EXCEEDS_DECIMALS:dp={dp}:decimals={coarsest}"
                    )
                if coarsest < 0:
                    q_coarse = Decimal(1).scaleb(-coarsest)
                    with localcontext(Context(prec=60)):
                        if eval_res.value != eval_res.value.quantize(q_coarse, rounding=ROUND_HALF_EVEN):
                            raise FinancialIntegrityError("DISPLAY_PRECISION_EXCEEDS_DECIMALS")

        # Enforce CK-X1: host computes shown value and renders display; proof string is verified only
        shown = _quantize_fraction(eval_res.exact_fraction, dp, proof["rounding_mode"])
        host_text = render_display(shown, proof["unit_canonical"], sink)
        if host_text != proof["rendered_display"]:
            raise FinancialIntegrityError("RENDERED_DISPLAY_MISMATCH")
        return host_text

    return _SLOT_RE.sub(_replace, template_text)


class RollingSecDispatcher:
    """Rolling 1000 ms window dispatcher: 6 req/s nominal, burst 2, hard <= 10/1000ms, 600s halt on 403/429."""

    def __init__(self, *, nominal_rps: int = 6, burst: int = 2, hard_limit: int = 10, halt_seconds: float = 600.0):
        self._nominal = nominal_rps
        self._burst = burst
        self._hard = hard_limit
        self._halt_seconds = halt_seconds
        self._window: deque[float] = deque()
        self._halted_until: float = 0.0

    def record_http_status(self, status: int, now_s: float) -> None:
        if status in (403, 429):
            self._halted_until = max(self._halted_until, now_s + self._halt_seconds)

    def allow_at(self, now_s: float) -> bool:
        if now_s < self._halted_until:
            return False
        cutoff = now_s - 1.0
        while self._window and self._window[0] <= cutoff:
            self._window.popleft()
        if len(self._window) >= self._hard:
            return False
        if len(self._window) >= (self._nominal + self._burst):
            return False
        self._window.append(now_s)
        return True
