# Codex Auto-Resume

Resumes your **Codex** sessions automatically when a usage limit resets — the Codex equivalent
of Claude Code's "continue when the limit resets".

[English](#english) · [Italiano](#italiano)

> **macOS status: untested.** Developed and tested on Linux. The macOS path (launchd agent) is
> covered by unit tests only. If you use a Mac (e.g. MacBook Air), please follow
> [Testing on macOS](#testing-on-macos) and report what works or breaks.

---

## English

### How it works

A small background service (plain Python, no model calls while waiting):

1. reads the new lines of the Codex rollouts in `~/.codex/sessions`;
2. when a turn ends with `usage_limit_exceeded`, schedules the resume one minute after the latest
   reset among the exhausted rate-limit windows (fallbacks: the "try again at" time in the error,
   then one hour);
3. at that time it queues this prompt in the session through the local Codex app-server and
   starts it:
   > Continue from where you left off: the usage limit has reset. Do not repeat commands or steps
   > that were already completed. Re-verify anything time-sensitive (branch state, running
   > processes, prior partial work) before continuing.

Rules: subagent sessions are skipped (they continue with their parent); a resume is cancelled if a
turn succeeds in the meantime; if a turn is already running nothing is added; a leftover prompt is
reused, never doubled; if the session is blocked again right after a resume the service waits at
least 15 minutes, and gives up after 12 attempts.

**Open vs closed chats.** The Codex app-server unloads a chat one minute after its last client
(terminal, VS Code) disconnects, and an unloaded chat does not run queued messages. A chat is
*open* only while a Codex client is attached to it: a terminal or tmux pane that is still open
but where Codex has exited (or now runs something else) does not count.
- Open chats are always resumed.
- Closed chats are resumed only with `--resume-closed` (the service reloads them in the
  app-server). Without it, nothing is queued and you only get a notice.

The helper never approves or declines commands. If your Codex `approval_policy` asks for approval,
open a normal client to handle it; automatic resume does not bypass that policy.

Existing queued work keeps FIFO order (including paginated queues); a new resume prompt is added
only to an empty queue. The scheduler, `now` and `cancel` share a per-session lock. Success requires
a confirmed turn start, not just an item disappearing from the queue. `cancel` and `now` require a
full UUID or a unique prefix of at least eight characters.

### Requirements

- Linux with systemd (user services) **or** macOS.
- Python **3.10+** (macOS ships 3.9: `brew install python@3.12`).
- [Codex CLI](https://github.com/openai/codex) with its local app-server (started automatically
  by recent versions; otherwise `codex app-server daemon start`).
- Optional: [agents-telegram-discord-bridge](https://github.com/andrea-barbato/agents-telegram-discord-bridge) for
  Telegram notices (in Italian: "bloccata… ripresa automatica alle 13:05", "sessione ripresa").

### Install (step by step)

1. **Optional, for Telegram notices:** install
   [agents-telegram-discord-bridge](https://github.com/andrea-barbato/agents-telegram-discord-bridge) first, following
   its quick start.
2. **Check the computer:** `python3 --version` (3.10 or newer), `git --version` and `codex --version`.
3. **Download this project:**
   ```bash
   git clone https://github.com/andrea-barbato/agents-codex-autoresume.git
   cd agents-codex-autoresume
   ```
4. **Install**, choosing whether closed chats are resumed too:
   ```bash
   ./install.sh                    # resume open chats only
   ./install.sh --resume-closed    # also resume closed chats
   ```
   It runs the tests, starts the service and ends with `==> Done`. If the bridge is installed it
   finds it by itself and sends the notices with its `telegram-bridge` executable (the older Python
   version of the bridge works too). Installing the bridge later is enough: no need to reinstall this.
5. **Check:** `python3 ~/.codex/skills/codex-autoresume/scripts/autoresume.py status` prints the
   blocked sessions and when they will resume (`[]` until a usage limit is hit).

Other options: `--since YYYY-MM-DD` (ignore older limits, default today), `--telegram-config PATH`
(default: the bridge config, if exactly one is installed), `--no-telegram`, `--skill-only`,
`--no-tests`. The skill goes to `~/.codex/skills/codex-autoresume` (previous copy backed up in
`~/.local/state/codex-autoresume/backups/`). To update: `git pull && ./install.sh` with the same
options.

Tests run against the candidate source before any installed files are replaced; a failure stops
installation explicitly, including on Bash 3.2. Installer tests mock all writes and services:
`python3 -m unittest discover -s tests`; set `AUTORESUME_TEST_BASH=/path/to/bash-3.2` to test that shell.
Tested with Bash 3.2 on Linux; this does not validate launchd on a real Mac.

### Commands

`install.sh` adds the `codex-autoresume` command to `~/.local/bin`:

```bash
codex-autoresume --list        # the latest auto-resumes, numbered; in a terminal it asks which one to switch
codex-autoresume off 2         # switch number 2 off (or a session UUID / prefix)
codex-autoresume on 2          # switch it on again, with its time (a time already past: within seconds)
codex-autoresume status        # recent blocks and their state (JSON)
codex-autoresume plan          # dry run: what would be scheduled now
codex-autoresume cancel ID     # same as off, by UUID or prefix
codex-autoresume now ID        # resume right away (also a closed chat)
```

Only a resume switched off can go on again: one whose chat went on by itself is done. With
agents-telegram-discord-bridge 0.5.21 or later the notice "blocked… automatic resume at 13:05" has two buttons,
⏸ Disattiva and ▶️ Riattiva (both, so a tap by mistake is undone with the other): the bridge runs
`codex-autoresume off|on` for that chat in code, with no model. `/autoresume` in the bot lists them too.

Logs: `journalctl --user -u codex-autoresume.service -f` (Linux),
`tail -f ~/Library/Logs/local.codex-autoresume.log` (macOS). State:
`~/.local/state/codex-autoresume/state.sqlite3`.

To uninstall: Linux `systemctl --user disable --now codex-autoresume.service`; macOS
`launchctl bootout gui/$(id -u)/local.codex-autoresume`; then delete the skill folder.

### Testing on macOS

Please try this on a Mac and report what you ran and what you saw:

1. `./install.sh --skill-only`: the unit tests must pass.
2. `./install.sh`: `launchctl print gui/$(id -u)/local.codex-autoresume` shows `state = running`
   and the log has `autoresume started`.
3. `autoresume.py plan` and `autoresume.py status` run without errors.
4. Log out and back in: the service starts again by itself.
5. When you next hit a Codex usage limit: `status` shows it scheduled, and the chat resumes at
   the reset (try once with the chat open and once closed with `--resume-closed`).

### License

MIT, see [LICENSE](LICENSE). Copyright (c) 2026 Andrea Barbato ([@andrea-barbato](https://github.com/andrea-barbato)).

---

## Italiano

### Come funziona

Un piccolo servizio in background (solo Python, nessuna chiamata a modelli durante l'attesa):

1. legge le righe nuove dei rollout di Codex in `~/.codex/sessions`;
2. quando un turno termina con `usage_limit_exceeded`, programma la ripresa un minuto dopo il
   reset più tardo tra le finestre di limite esaurite (in mancanza: l'orario "try again at"
   dell'errore, poi un'ora);
3. a quell'ora mette in coda nella sessione questo prompt tramite l'app-server locale di Codex e
   lo avvia:
   > Continue from where you left off: the usage limit has reset. Do not repeat commands or steps
   > that were already completed. Re-verify anything time-sensitive (branch state, running
   > processes, prior partial work) before continuing.

Regole: le sessioni dei sotto-agenti sono escluse (riprendono con la principale); la ripresa si
annulla se nel frattempo un turno va a buon fine; se un turno è già in corso non si aggiunge nulla;
un prompt rimasto in coda viene riusato, mai duplicato; se la sessione si riblocca subito dopo una
ripresa, il servizio aspetta almeno 15 minuti e si ferma dopo 12 tentativi.

**Chat aperte e chiuse.** L'app-server di Codex scarica una chat un minuto dopo che l'ultimo client
(terminale, VS Code) si è scollegato, e una chat scaricata non esegue i messaggi in coda. Una chat
è *aperta* solo se un client Codex è collegato: un terminale o un pannello tmux ancora aperto, ma
in cui Codex è uscito (o ora gira altro), non conta.
- Le chat aperte vengono sempre riprese.
- Le chat chiuse solo con `--resume-closed` (il servizio le ricarica nell'app-server). Senza,
  non mette nulla in coda e ricevi solo un avviso.

Il servizio non approva né rifiuta comandi. Se il tuo `approval_policy` di Codex richiede
approvazioni, apri un client normale per gestirle: la ripresa automatica non aggira questa policy.

I messaggi già in coda mantengono l'ordine FIFO, anche su più pagine; un nuovo prompt di ripresa
viene aggiunto solo a una coda vuota. Scheduler, `now` e `cancel` condividono un lock per sessione.
La ripresa è confermata solo dall'avvio di un turno, non dalla scomparsa di un elemento dalla coda.
`cancel` e `now` richiedono un UUID completo o un prefisso univoco di almeno otto caratteri.

### Requisiti

- Linux con systemd (servizi utente) **oppure** macOS.
- Python **3.10+** (macOS ha la 3.9: `brew install python@3.12`).
- [Codex CLI](https://github.com/openai/codex) con il suo app-server locale (le versioni recenti lo
  avviano da sole; altrimenti `codex app-server daemon start`).
- Facoltativo: [agents-telegram-discord-bridge](https://github.com/andrea-barbato/agents-telegram-discord-bridge)
  per gli avvisi su Telegram ("bloccata, ripresa alle 13:05", "ripresa").

### Installazione (passo passo)

1. **Facoltativo, per gli avvisi su Telegram:** installa prima
   [agents-telegram-discord-bridge](https://github.com/andrea-barbato/agents-telegram-discord-bridge) seguendo la
   sua guida rapida.
2. **Controlla il computer:** `python3 --version` (3.10 o più recente), `git --version` e `codex --version`.
3. **Scarica questo progetto:**
   ```bash
   git clone https://github.com/andrea-barbato/agents-codex-autoresume.git
   cd agents-codex-autoresume
   ```
4. **Installa**, scegliendo se riprendere anche le chat chiuse:
   ```bash
   ./install.sh                    # riprende solo le chat aperte
   ./install.sh --resume-closed    # riprende anche le chat chiuse
   ```
   Esegue i test, avvia il servizio e finisce con `==> Done`. Se il bridge è installato lo trova da
   solo e manda gli avvisi con il suo eseguibile `telegram-bridge` (va bene anche la vecchia versione
   Python del bridge). Se installi il bridge dopo, non serve reinstallare questo.
5. **Verifica:** `python3 ~/.codex/skills/codex-autoresume/scripts/autoresume.py status` mostra le
   sessioni bloccate e quando ripartiranno (`[]` finché non si raggiunge un limite d'uso).

Altre opzioni: `--since AAAA-MM-GG` (ignora i limiti precedenti, default oggi), `--telegram-config
PERCORSO` (default: la config del bridge, se ce n'è esattamente una), `--no-telegram`,
`--skill-only`, `--no-tests`. La skill va in `~/.codex/skills/codex-autoresume` (la copia
precedente finisce in `~/.local/state/codex-autoresume/backups/`). Per aggiornare:
`git pull && ./install.sh` con le stesse opzioni.

I test vengono eseguiti sul sorgente candidato prima di sostituire i file installati; un errore
interrompe esplicitamente l'installazione anche con Bash 3.2. I test dell'installer simulano tutte
le scritture e i servizi: `python3 -m unittest discover -s tests`;
`AUTORESUME_TEST_BASH=/percorso/bash-3.2` verifica quell'interprete. Provato su Linux con Bash 3.2,
non equivale a una prova di launchd su un Mac vero.

### Comandi

`install.sh` aggiunge il comando `codex-autoresume` in `~/.local/bin`:

```bash
codex-autoresume --list        # le ultime riprese automatiche, numerate; in un terminale chiede quale cambiare
codex-autoresume off 2         # disattiva la numero 2 (o un UUID / prefisso di sessione)
codex-autoresume on 2          # la riattiva, con il suo orario (un orario già passato: entro pochi secondi)
codex-autoresume status        # ultimi blocchi e stato (JSON)
codex-autoresume plan          # prova a secco: cosa programmerebbe ora
codex-autoresume cancel ID     # come off, con UUID o prefisso
codex-autoresume now ID        # riprende subito (anche una chat chiusa)
```

Si riattiva solo una ripresa disattivata: quella di una chat che è ripartita da sola è conclusa. Con
agents-telegram-discord-bridge 0.5.21 o successivo l'avviso "bloccata… ripresa automatica alle 13:05" ha due pulsanti,
⏸ Disattiva e ▶️ Riattiva (entrambi, così un tocco sbagliato si annulla con l'altro): il bridge esegue
`codex-autoresume off|on` per quella chat in codice, senza modello. Anche `/autoresume` nel bot le elenca.

Log: `journalctl --user -u codex-autoresume.service -f` (Linux),
`tail -f ~/Library/Logs/local.codex-autoresume.log` (macOS). Stato:
`~/.local/state/codex-autoresume/state.sqlite3`.

Disinstallazione: Linux `systemctl --user disable --now codex-autoresume.service`; macOS
`launchctl bootout gui/$(id -u)/local.codex-autoresume`; poi cancella la cartella della skill.

### Test su macOS

**La versione macOS non è ancora stata provata su un Mac vero** (solo test automatici). Se usi un
Mac (es. MacBook Air), provala e riporta cosa hai lanciato e cosa hai visto:

1. `./install.sh --skill-only`: i test devono passare.
2. `./install.sh`: `launchctl print gui/$(id -u)/local.codex-autoresume` mostra `state = running`
   e nel log c'è `autoresume started`.
3. `autoresume.py plan` e `autoresume.py status` girano senza errori.
4. Esci e rientra: il servizio riparte da solo.
5. Alla prossima volta che raggiungi il limite di Codex: `status` la mostra programmata e la chat
   riprende al reset (prova una volta con la chat aperta e una chiusa con `--resume-closed`).

### Licenza

MIT, vedi [LICENSE](LICENSE). Copyright (c) 2026 Andrea Barbato ([@andrea-barbato](https://github.com/andrea-barbato)).
