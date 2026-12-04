#!/usr/bin/env python3
"""Decide whether a regenerated stats card is worth a commit.

The cards are SVG snapshots of live GitHub numbers. Regenerating them
almost always produces slightly different bytes (language shares drift by
a fraction of a point and every bar width follows), so a plain `git add`
+ commit would leave one "chore" commit per day.

This gate compares what the cards actually display instead:

* stats card     -> any change to the numbers or the rank is worth a commit;
* languages card -> a commit only when the language set changes or a share
                    moves by at least LANG_PCT_EPSILON percentage points.

It writes exactly one `changed=true|false` line to stdout (so the workflow
can feed it to $GITHUB_OUTPUT). Human-readable reasons go to stderr.
Exits non-zero when a card is missing or cannot be read.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

STATS_PATH = Path("infos/stats.svg")
LANGS_PATH = Path("infos/top-langs.svg")

# A language share must move by at least this many percentage points before
# it counts as a real change. Fractions of a point are noise.
LANG_PCT_EPSILON = 1.0

_LANG_TEXT_RE = re.compile(
    r'<text[^>]*data-testid="lang-name"[^>]*>(.*?)</text>', re.DOTALL
)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL)
_DESC_RE = re.compile(r"<desc[^>]*>(.*?)</desc>", re.DOTALL)
_LANG_LINE_RE = re.compile(r"^(?P<name>.+?)\s+(?P<pct>\d+(?:\.\d+)?)%$")


def _collapse(text: str) -> str:
    """Flatten whitespace so formatting churn alone never counts as a change."""
    return re.sub(r"\s+", " ", text).strip()


def stats_signature(svg: str) -> str:
    """Everything a reader can see on the card: title (rank) + stats line."""
    text = [_collapse(match.group(1)) for match in _TITLE_RE.finditer(svg)]
    text += [_collapse(match.group(1)) for match in _DESC_RE.finditer(svg)]
    return "\n".join(text)


def lang_shares(svg: str) -> dict[str, float]:
    """Map language name -> displayed percentage."""
    shares: dict[str, float] = {}
    for raw in _LANG_TEXT_RE.findall(svg):
        match = _LANG_LINE_RE.match(_collapse(raw))
        if match:
            shares[match.group("name").strip()] = float(match.group("pct"))
    return shares


def langs_changed(old: dict[str, float], new: dict[str, float]) -> tuple[bool, str]:
    if not old or not new:
        # An unparsable card means the output format changed; commit rather
        # than silently freezing the card forever.
        return True, "languages card could not be parsed"

    if set(old) != set(new):
        added = sorted(set(new) - set(old))
        removed = sorted(set(old) - set(new))
        return True, f"language set changed (+{added} / -{removed})"

    drift = max(abs(new[name] - old[name]) for name in old)
    if drift >= LANG_PCT_EPSILON:
        return True, f"language share drifted {drift:.2f} pp"
    return False, f"language shares stable (max drift {drift:.2f} pp)"


def head_version(path: Path) -> str | None:
    """The committed version of a card, or None when not tracked yet."""
    result = subprocess.run(
        ["git", "show", f"HEAD:{path.as_posix()}"],
        capture_output=True,
        text=True,
    )
    return result.stdout if result.returncode == 0 else None


def main() -> int:
    try:
        new_stats = STATS_PATH.read_text(encoding="utf-8")
        new_langs = LANGS_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read generated card: {exc}", file=sys.stderr)
        return 1

    reasons: list[str] = []

    old_stats = head_version(STATS_PATH)
    if old_stats is None:
        reasons.append("stats card is newly tracked")
    elif stats_signature(old_stats) != stats_signature(new_stats):
        reasons.append("stats numbers or rank changed")

    old_langs = head_version(LANGS_PATH)
    if old_langs is None:
        reasons.append("languages card is newly tracked")
    else:
        changed, why = langs_changed(lang_shares(old_langs), lang_shares(new_langs))
        if changed:
            reasons.append(why)
        else:
            print(f"# {why}", file=sys.stderr)

    print(f"changed={'true' if reasons else 'false'}")
    for reason in reasons:
        print(f"# commit because {reason}", file=sys.stderr)
    if not reasons:
        print("# nothing meaningful changed; skipping commit", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
