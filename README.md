# Bridge

Infrastruttura che collega qualsiasi modello AI alle macchine su cui deve lavorare. Gli agenti decidono, programmano ed eseguono; il Bridge fornisce solo le primitive, il catalogo delle azioni e la memoria.

Obiettivi e roadmap: vedi il documento di progetto "Universal AI Execution Bridge — Obiettivi e Roadmap".

Stato: **Fase 1 in corso**. Il runtime espone le primitive della macchina: `env_info`, `exec_run`, `exec_stop`, `fs_read`, `fs_write`, `fs_list`, `fs_move`, `fs_delete`, `proc_list`, `proc_kill`.

## Struttura

```
packages/
  bridge-contracts/   contratti condivisi (JSON Schema) e validatori
    src/bridge_contracts/schemas/
      action.schema.json        contratto di un'azione (action.yaml)
      runtime-tools.json        catalogo delle primitive del runtime, con la fase in cui arrivano
      tool-catalog.schema.json  schema del catalogo
      event.schema.json         eventi CloudEvents 1.0 del log
  bridge-runtime/     Execution Runtime: server MCP con le primitive della macchina
  bridge-gateway/     AI Provider Gateway: interfaccia unica, implementazione LiteLLM
examples/actions/     azioni d'esempio conformi al contratto
tests/                test di contratti, runtime, gateway ed end-to-end con modello reale
```

Il Bridge Server (agent loop, Action Engine, repository, memoria, interfaccia) arriva con la Fase 1.

## Installazione (Windows 11)

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
cd bridge
uv sync
```

Su Linux e macOS: `curl -LsSf https://astral.sh/uv/install.sh | sh`, poi `uv sync`.

## Avviare il runtime

```powershell
uv run python -m bridge_runtime                    # MCP su http://127.0.0.1:8765/mcp
uv run python -m bridge_runtime --transport stdio  # per client MCP che avviano il processo
uv run python -m bridge_runtime --workspace D:\Lavoro  # base dei percorsi relativi (default ~/BridgeWorkspace)
```

I comandi girano con i permessi dell'utente che avvia il runtime. `exec_run` usa PowerShell su Windows e bash altrove; timeout e `exec_stop` terminano l'intero albero di processi.

Ascolta solo in locale per default. Qualsiasi client MCP (es. Claude Desktop, MCP Inspector) puo' collegarsi.

## Test

```powershell
uv run pytest                 # tutto; il test con modello reale si salta se manca la chiave
```

Test di chiusura della Fase 0, con un modello reale che chiama `env_info` sul runtime:

```powershell
$env:OPENAI_API_KEY = "sk-..."
$env:BRIDGE_E2E_MODEL = "openai/gpt-4o-mini"   # facoltativo; qualsiasi modello OpenAI con tool calling
uv run pytest -m e2e_model -v
```

Con un modello locale via Ollama:

```powershell
$env:BRIDGE_E2E_MODEL = "ollama_chat/qwen2.5:7b"
$env:BRIDGE_E2E_API_BASE = "http://localhost:11434"
uv run pytest -m e2e_model -v
```

La CI gira su Windows e Linux; il test con modello reale gira se il repository ha il secret `OPENAI_API_KEY`.

## Contratti in breve

- **Azione**: cartella con `action.yaml` + codice + test. `id` in snake_case (diventa il nome dello strumento: le API OpenAI rifiutano i punti), versione semver, parametri e output in JSON Schema, dipendenze (pacchetti Python, programmi di sistema, altre azioni), compatibilita' (sistemi operativi, applicazioni), comando di verifica. I risultati delle verifiche non stanno nel manifest: li registra il repository per versione e macchina.
- **Runtime**: server MCP. Espone solo strumenti presenti in `runtime-tools.json`, con gli schemi del catalogo; valida gli argomenti in ingresso e l'output in uscita.
- **Eventi**: CloudEvents 1.0 in JSON, un tipo per ogni passo (obiettivo, direttiva, messaggio, chiamata e risultato di strumento, output e fine di un comando, ciclo di vita delle azioni, stop, errore).
