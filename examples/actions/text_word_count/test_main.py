import tempfile
from pathlib import Path

from main import run

with tempfile.TemporaryDirectory() as d:
    p = Path(d) / "sample.txt"
    p.write_text("Ciao mondo\nciao Bridge\n", encoding="utf-8")
    result = run(str(p), top=1)
    assert result["words"] == 4, result
    assert result["lines"] == 2, result
    assert result["most_common"] == [{"word": "ciao", "count": 2}], result
print("ok")
