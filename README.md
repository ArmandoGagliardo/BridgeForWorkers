# Bridge

Infrastruttura che collega qualsiasi modello AI alle macchine su cui deve lavorare. Gli agenti decidono, programmano ed eseguono; il Bridge fornisce solo le primitive, il catalogo delle azioni e la memoria.

Obiettivi e roadmap: vedi il documento di progetto "Universal AI Execution Bridge — Obiettivi e Roadmap".

Stato: **Fase 1 in corso**. Il runtime espone le primitive della macchina (`env_info`, `exec_run`, `exec_stop`, `fs_read`, `fs_write`, `fs_list`, `fs_move`, `fs_delete`, `proc_list`, `proc_kill`), il ciclo delle azioni (`action_search`, `action_get`, `action_create`, `action_test`, `action_register`, `action_run`) e la memoria (`memory_write`, `memory_search`). Ogni passo del ciclo delle azioni finisce nel log eventi in `bridge.db`.

## Ciclo di un'azione

1. `action_search`: l'agente cerca se la capacita' esiste gia'.
2. `action_create`: scrive manifest e file; nasce una bozza.
3. `action_test`: il runtime crea un ambiente Python isolato con uv, installa le dipendenze ed esegue il comando di verifica. L'esito viene registrato per versione e macchina.
4. `action_register`: solo una versione con almeno una verifica superata diventa cercabile da tutti. Da quel momento e' immutabile.
5. `action_run`: parametri e risultato vengono validati contro il contratto dell'azione.

Un'azione Python `file.py:funzione` riceve i parametri come argomenti e restituisce un dict. Gli altri tipi leggono i parametri dal file JSON in `BRIDGE_PARAMS_FILE` e scrivono il risultato in `BRIDGE_RESULT_FILE`. Per comporre azioni, un'azione ne chiama un'altra con `"$BRIDGE_PYTHON" -m bridge_actions --store "$BRIDGE_ACTIONS_STORE" run <id> --params '<json>'`.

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
  bridge-actions/     Dynamic Action Engine e Action Repository (SQLite FTS5, embedding facoltativi)
  bridge-memory/      Event Log (CloudEvents append-only) e memoria persistente degli agenti
  bridge-server/      Bridge Server: obiettivi, ciclo minimo degli agenti, direttive, stop, ripresa, API HTTP
  bridge-gateway/     AI Provider Gateway: interfaccia unica, implementazione LiteLLM
examples/actions/     azioni d'esempio conformi al contratto
tests/                test di contratti, runtime, gateway ed end-to-end con modello reale
```


## Installazione (Windows 11)

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
cd bridge
uv sync
```

Su Linux e macOS: `curl -LsSf https://astral.sh/uv/install.sh | sh`, poi `uv sync`.

## Avviare il Bridge

```powershell
$env:OPENAI_API_KEY = "sk-..."
uv run python -m bridge_server --model openai/gpt-4o-mini     # API su http://127.0.0.1:8780, runtime locale avviato in automatico
uv run python -m bridge_server --model ollama_chat/qwen2.5:7b --api-base http://localhost:11434
uv run python -m bridge_server --model openai/gpt-4o-mini --runtime http://workstation:8765/mcp   # runtime gia' avviato altrove
```

L'interfaccia web e' su http://127.0.0.1:8780: obiettivi con allegati, cronologia in tempo reale di messaggi e chiamate agli strumenti, direttive, stop del singolo obiettivo o di tutto, elenco e dettaglio delle azioni con file e verifiche.

Da riga di comando: `curl -F "text=Converti le PNG in D:\foto in WebP" http://127.0.0.1:8780/api/goals`. Le API principali sono `POST /api/goals` (testo, modello, allegati), `GET /api/goals`, `POST /api/goals/{id}/directives`, `POST /api/goals/{id}/stop`, `POST /api/stop` (ferma tutto), `GET /api/events` e il WebSocket `/api/events/stream`, `GET /api/actions`, `GET /api/machines` e `/api/machines/tokens`.

Il ciclo dell'agente non contiene strategie: chiede al modello il passo successivo, esegue gli strumenti scelti e registra tutto nel log. Si ferma quando il modello risponde senza strumenti, quando l'utente lo ferma o dopo `--max-steps` passi. Dopo un riavvio, gli obiettivi rimasti in corso riprendono dal log senza ripetere i passi completati; una chiamata interrotta a meta' viene segnalata al modello invece di essere rieseguita.

## Collegare altre macchine

Il modello e il lavoro possono stare su macchine diverse. Su ogni macchina da usare si installa il Bridge e si avvia il runtime, che apre lui la connessione verso il server: funziona dietro NAT e firewall senza aprire porte sulla macchina.

1. Avvia il server in ascolto sulla rete: `uv run python -m bridge_server --model openai/gpt-4.1 --host 0.0.0.0`.
2. Nell'interfaccia, scheda **Macchine**, genera un token di abbinamento (oppure `POST /api/machines/tokens`). Il token si vede una sola volta; il server ne conserva solo l'hash.
3. Sulla macchina da collegare:

```powershell
uv run python -m bridge_runtime --connect ws://SERVER:8780/api/machines/connect --token bft_... --name workstation-render
```

La macchina compare nella scheda Macchine e gli agenti la vedono con `machines_list`. Ogni strumento ha un argomento facoltativo `machine` per scegliere dove agire; senza, agisce sulla macchina del server (o sulla prima collegata se il server non ha un runtime locale: `--runtime none`). Il repository delle azioni e' uno solo, sulla macchina del server: le azioni si cercano, creano e registrano li'. Quando un agente esegue o verifica un'azione su un'altra macchina, il server vi installa una copia della versione (con le azioni da cui dipende) e riporta l'esito della verifica nel repository, che cosi' sa su quali macchine e sistemi un'azione funziona. Per spostare dati tra macchine gli agenti usano `fs_transfer`, che copia file o cartelle intere (anche binari, a pezzi da 4 MiB) passando per il server: le macchine non devono vedersi tra loro. Se la connessione cade il runtime si ricollega da solo; revocando il token la macchina viene scollegata e smette di riprovare.

### Runtime come servizio

Per non doverlo riavviare a mano, il runtime si installa come servizio dell'utente: parte al login, si riavvia se cade e si ricollega da solo.

```powershell
uv run python -m bridge_runtime service install --connect ws://SERVER:8780/api/machines/connect --token bft_... --name workstation-render
uv run python -m bridge_runtime service status
uv run python -m bridge_runtime service uninstall
```

- **Windows**: attivita' dell'Utilita' di pianificazione all'accesso dell'utente, senza finestra (`pythonw`). Gira nella sessione dell'utente, quindi vede desktop e applicazioni, cosa che un servizio di Windows non potrebbe fare.
- **Linux**: unita' `systemctl --user`. Per farla partire all'avvio anche senza login: `loginctl enable-linger $USER`.
- **macOS**: LaunchAgent dell'utente (`launchctl`).

Il token non compare nella riga di comando del servizio: sta in `~/.bridge/connection.json`, leggibile solo dall'utente. Il log e' in `~/.bridge/runtime.log`. `--dry-run` mostra file e comandi senza cambiare nulla.

## Avviare solo il runtime

```powershell
uv run python -m bridge_runtime                    # MCP su http://127.0.0.1:8765/mcp
uv run python -m bridge_runtime --transport stdio  # per client MCP che avviano il processo
uv run python -m bridge_runtime --workspace D:\Lavoro  # base dei percorsi relativi (default ~/BridgeWorkspace)
uv run python -m bridge_runtime --data D:\BridgeData    # eventi, memoria e azioni (default ~/.bridge)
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
