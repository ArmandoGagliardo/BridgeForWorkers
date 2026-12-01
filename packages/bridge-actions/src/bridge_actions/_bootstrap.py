"""Avvio di un'azione Python 'file.py:funzione' dentro il suo ambiente isolato.

Eseguito per percorso con l'interprete dell'ambiente dell'azione, quindi usa solo
la libreria standard. argv: action_dir entry_file function params_file result_file
"""

import importlib.util
import json
import sys
from pathlib import Path


def main() -> int:
    action_dir, entry, func_name, params_file, result_file = sys.argv[1:6]
    sys.path.insert(0, action_dir)
    path = Path(action_dir) / entry
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        print(f"impossibile caricare {path}", file=sys.stderr)
        return 2
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    func = getattr(module, func_name, None)
    if not callable(func):
        print(f"{entry} non definisce la funzione {func_name}", file=sys.stderr)
        return 2
    params = json.loads(Path(params_file).read_text(encoding="utf-8"))
    result = func(**params)
    Path(result_file).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
