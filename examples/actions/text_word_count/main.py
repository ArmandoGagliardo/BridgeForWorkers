import re
from collections import Counter
from pathlib import Path

WORD = re.compile(r"\w+", re.UNICODE)


def run(path: str, top: int = 5) -> dict:
    text = Path(path).read_text(encoding="utf-8")
    words = [w.lower() for w in WORD.findall(text)]
    return {
        "words": len(words),
        "lines": len(text.splitlines()),
        "characters": len(text),
        "most_common": [{"word": w, "count": c} for w, c in Counter(words).most_common(top)],
    }
