"""Bounded native adapter for user-selected periodic chat messages."""
import argparse
import json
import re
import time
from collections import Counter
from approval_policy import normalize
from automation_policy import (action_block_reason, live_block_reason, idle_seconds,
                               typing_keys_down, background_navigation_block_reason)
from question_desktop import walk, native_controls, desktop_is_unlocked, question_card, chat_content_available
from desktop_identity import app_window_handles,claude_document_session,document_controls,native_document,document_title

from runtime_paths import data_root
ROOT = data_root()
SEND = {"invia", "invia messaggio", "invia prompt", "send", "send message", "submit",
        "reindirizza", "steer", "invia ora", "send now"}


def snapshot(config, app, job=None):
    import psutil
    import uiautomation as auto
    auto.SetGlobalSearchTimeout(1)
    if not desktop_is_unlocked():
        raise RuntimeError("Desktop bloccato o non interattivo")
    expected = config["apps"][app]["process_path"].casefold()
    candidates = []
    errors = []
    deadline = time.monotonic() + 6
    for handle in app_window_handles(expected):
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Scansione delle finestre {app} incompleta: nessun invio")
        try:
            controls = native_controls(auto.ControlFromHandle(handle))
            if chat_content_available(controls):
                candidates.append(controls)
        except Exception as exc:
            errors.append(type(exc).__name__)
    if app == 'codex':
        native = [items for items in candidates if any(c.ControlTypeName=='DocumentControl'
                  and native_document(c,'codex') is not None for c in items)]
        if native:
            candidates = native
    if app == 'claude':
        native = [controls for controls in candidates if document_sessions(controls)]
        if native:
            candidates = native
        target = (job or {}).get('session_id')
        if target:
            matching = [controls for controls in candidates if any(identifier == target for _, identifier in document_sessions(controls))]
            if matching:
                candidates = matching
                composers=[controls for controls in candidates if any(
                    c.ControlTypeName=='EditControl' and c.Name=='Prompt' and c.IsEnabled
                    and (owner:=native_document(c,'claude')) is not None
                    and claude_document_session(owner)==target for c in controls)]
                if composers:candidates=composers
    if len(candidates) != 1:
        raise RuntimeError(f"Finestra chat {app} non univoca o non disponibile ({len(candidates)} chat utilizzabili; {len(errors)} letture fallite)")
    controls = candidates[0]
    if app=='codex':
        # The in-app browser is another DocumentControl. Its page title and
        # buttons must never become the chat identity or composer controls.
        native=[c for c in controls if c.ControlTypeName=='DocumentControl'
                and native_document(c,'codex') is not None]
        if len(native)!=1:
            raise RuntimeError('Documento nativo Codex non univoco: nessun invio')
        controls=document_controls(controls,native[0])
    if app=='claude' and (job or {}).get('session_id'):
        targets=[doc for doc,identifier in document_sessions(controls) if identifier==job['session_id']]
        if targets:
            if len(targets)!=1:raise RuntimeError('Documento della chat non univoco: nessun invio')
            controls=document_controls(controls,targets[0])
    docs = [c for c in controls if c.ControlTypeName == "DocumentControl" and c.Name]
    if app=='claude':
        bound=[control for control,_ in document_sessions(controls) if control.Name]
        if bound:docs=bound
    title = document_title(docs[-1], controls, app) if docs else ""
    return controls, title


def entries(controls, app):
    buttons = [c for c in controls if c.ControlTypeName == "ButtonControl"]
    found = []
    if app == "codex":
        source, row, in_row = "Recenti", None, False
        status = []
        for control in controls:
            if control.ControlTypeName == "ListControl":
                source = control.Name or "Recenti"
                row, in_row, status = None, False, []
            elif control.ControlTypeName == "ListItemControl":
                row, in_row, status = None, True, []
            elif control.ControlTypeName == "ButtonControl" and in_row:
                if control.Name in {"Archivia chat", "Archive chat", "Azioni della chat", "Chat actions"} and row is not None:
                    found.append(({"app": app, "title": row.Name, "group": source, "selector": row.Name, "status": ", ".join(status) or "Disponibile"}, row))
                    row, in_row = None, False
                elif row is None:
                    row = control
            elif control.AriaRole == "status" and control.Name and in_row:
                status.append(control.Name)
        controls = []
    options = {c.Name.removeprefix("Altre opzioni per ") for c in buttons if c.Name.startswith("Altre opzioni per ")}
    group = ""
    for c in controls:
        if app == "claude" and c.AriaRole == "heading" and any(b.Name == c.Name for b in buttons):
            group = c.Name
        if c.ControlTypeName != "ButtonControl" or not c.Name:
            continue
        title = None
        local = []
        if app == "codex":
            # Rows are anchored by their own native Archive/Chat actions control;
            # no scan through the transcript's hundreds of message buttons.
            title = c.Name
            parent = c.GetParentControl()
            source = "Recenti"
            for _ in range(4):
                if parent is None:
                    break
                if parent.ControlTypeName == "ListControl":
                    source = parent.Name or "Recenti"
                    break
                parent = parent.GetParentControl()
        else:
            suffixes = (" Avviata da ", " Bozza", " Unito", " Cloud", " In esecuzione", " Running", " Working",
                        " Aperta", " Aperto", " Open", " Chiusa", " Chiuso", " Closed",
                        " Risposta non letta", " Unread response", " Ha fatto una domanda")
            matches = [n for n in options if c.Name == n
                       or any(c.Name.startswith(n + suffix) for suffix in suffixes)
                       or c.Name.startswith('Bloccata ' + n + ' Ha fatto una domanda')]
            if not matches:
                continue
            title = max(matches, key=len)
            source = group or "Sessioni"
            local = walk(c, limit=20, seconds=0.15, max_depth=4)
        status = ", ".join(dict.fromkeys(n.Name for n in local if (n.ControlTypeName == "StatusControl" or n.AriaRole == "status") and n.Name)) or "Disponibile"
        if app == "claude" and any(c.Name.startswith(title + suffix) for suffix in (" In esecuzione", " Running", " Working")):
            status = "In esecuzione"
        found.append(({"app": app, "title": title, "group": source, "selector": c.Name, "status": status}, c))
    # Repeated Codex rows in project and Recents represent the same chat.
    counts = Counter((r["title"], r["group"]) for r, _ in found)
    groups = {}
    for r, _ in found:
        groups.setdefault(r["title"], set()).add(r["group"])
    result = []
    seen = set()
    for row, control in found:
        non_recent = groups[row["title"]] - {"Recenti"}
        if app == "codex" and row["group"] == "Recenti" and non_recent:
            continue
        key = row["title"], row["group"]
        if key in seen:
            continue
        seen.add(key)
        row["ambiguous"] = counts[key] > 1 or len(non_recent) > 1
        result.append((row, control))
    return result


def inventory(config, app):
    if app == 'codex':
        from chat_catalog import codex_inventory
        current, error, native = '', None, []
        try:
            controls, current = snapshot(config, app)
            native = [r for r, _ in entries(controls, app)]
        except Exception as exc:
            error = f'Interfaccia Codex non disponibile: {exc}. Elenco letto dall’indice locale; invii da verificare.'
        rows, warning = codex_inventory(native, error)
        return {'app':app,'current_title':current,'chats':rows,'metadata_warning':warning,'catalog_source':'local_index'}
    from chat_catalog import claude_index_inventory, enrich
    current = ''
    try:
        controls, current = snapshot(config, app)
        native = [row for row, _ in entries(controls, app)]
    except Exception as exc:
        native = []
        unavailable = str(exc)
    else:
        unavailable = 'Barra laterale Code non rilevata'
    if native:
        rows, warning = enrich(native, app)
        return {'app': app, 'current_title': current, 'chats': rows, 'metadata_warning': warning}
    rows = claude_index_inventory()
    if not rows:
        raise RuntimeError(f'{unavailable}. Nessuna sessione verificabile nell’indice locale Claude.')
    warning = f'{unavailable}. Sessioni lette dall’indice locale; per l’invio serve la sessione Code aperta.'
    return {'app': app, 'current_title': current, 'chats': rows,
            'metadata_warning': warning, 'catalog_source': 'local_index'}


def document_sessions(controls):
    """Exclude embedded browser documents: only Claude's session URL is proof."""
    found=[]
    for control in controls:
        identifier=claude_document_session(control)
        if identifier:found.append((control,identifier))
    return found


def selected_session_id(controls,app):
    """Claude exposes its stable local session in the native document URL."""
    if app!='claude':return None
    found={identifier for _,identifier in document_sessions(controls)}
    return next(iter(found)) if len(found)==1 else None


def selected_matches(controls,current,job):
    if job['app']=='claude' and job.get('session_id'):
        return selected_session_id(controls,'claude')==job['session_id']
    return current==job['title']


def timer_target(rows, job):
    """Pinning moves an existing unique chat between virtual sidebar lists."""
    from chat_identity import key
    app,identifier=key(job)
    if identifier:
        from chat_catalog import enrich
        observed=[(dict(row),control) for row,control in rows]
        missing=[row for row,_ in observed if not key(row)[1]]
        if missing:enrich(missing,app)
        return [(row,control) for row,control in observed if key({**row,'app':app})==(app,identifier)]
    titled = [(row, control) for row, control in rows if row["title"] == job["title"]]
    scoped = [(row, control) for row, control in titled if row["group"] == job["group"]]
    if scoped:
        return scoped
    virtual = {"Recenti", "Recents", "Fissati", "Pinned"}
    if job["app"] == "codex" and job["group"] in virtual and len(titled) == 1:
        row, _ = titled[0]
        if row["group"] in virtual and not row["ambiguous"]:
            return titled
    return []


def invoke_chat_choice(config, app, control, live_guard):
    """Invoke one fresh, exact sidebar choice without focus or input injection."""
    blocked = live_guard()
    if blocked:
        return {'app': app, 'action': 'none', 'reason': blocked}
    invoke = control.GetInvokePattern()
    blocked = live_guard() or background_navigation_block_reason(config, app)
    if blocked:
        return {'app': app, 'action': 'none', 'reason': blocked}
    invoke.Invoke()
    return {'app': app, 'action': 'selected_chat'}


def select_chat(config, app, title, job=None, live_guard=None):
    blocked = action_block_reason(config)
    if blocked:
        return {"app": app, "action": "none", "reason": blocked}
    controls, current = snapshot(config, app, job)
    if job is not None and selected_matches(controls,current,job):
        return {'app':app,'action':'none','current_title':current}
    rows = entries(controls, app)
    choices = timer_target(rows, job) if job is not None else [(row, c) for row, c in rows if row["title"] == title and not row["ambiguous"]]
    if len(choices) != 1 or choices[0][0]['ambiguous']:
        return {"app": app, "action": "none", "reason": "Chat non univoca o non disponibile"}
    if not (selected_matches(controls,current,job) if job is not None else current==title):
        return invoke_chat_choice(config, app, choices[0][1], live_guard or live_block_reason)
    return {"app": app, "action": "none", "current_title": current}


def send_block_reason(controls):
    card = question_card(controls)
    if card:
        return 'Domanda o dialogo aperto: domanda nella chat destinataria'
    for control in controls:
        if control.AriaRole not in {'dialog', 'alertdialog'}:
            continue
        name = control.Name[:160] or 'senza titolo'
        try:
            if control.IsOffscreen is True:
                continue
            properties = control.AriaProperties
            # ARIA values may contain escaped semicolons. Never reinterpret
            # an escaped value or conflicting modal declarations as nonmodal.
            modal = [part.partition('=')[2] for part in re.split(r'(?<!\\);', properties)
                     if part.partition('=')[0] == 'modal'] if isinstance(properties, str) else []
            if control.AriaRole == 'dialog' and modal in ([], ['false']):
                # Claude's Usage hover panel has role=dialog and no modal
                # attribute. Prove its subtree is informational; only its
                # known credit-help button is passive. Requests still block.
                local = native_controls(control, include_inputs=True)
                readonly = {'TextControl', 'HeaderControl', 'GroupControl', 'PaneControl',
                            'CustomControl', 'ProgressBarControl'}
                def passive(child):
                    if child.ControlTypeName in readonly and child.AriaRole not in {'dialog','alertdialog'}:
                        return True
                    return (normalize(control.Name) in {'utilizzo','usage'} and child.ControlTypeName == 'ButtonControl'
                            and normalize(child.Name) in {'informazioni su questo credito','about this credit','information about this credit'})
                if (local and len(local) < 2500
                        and all(passive(c) for c in local)):
                    continue
        except Exception:
            return f'Domanda o dialogo aperto: stato non verificabile ({name})'
        return f'Domanda o dialogo aperto: {name}'
    return None


def inspect_send_state(config, app):
    """Read-only support diagnostic; never reads drafts or invokes controls."""
    controls, current = snapshot(config, app)
    dialogs = []
    for control in controls:
        if control.AriaRole in {'dialog', 'alertdialog'}:
            try:
                dialogs.append({'name': control.Name[:160], 'role': control.AriaRole,
                                'offscreen': control.IsOffscreen,
                                'aria_properties': control.AriaProperties,
                                'controls': [{'kind': child.ControlTypeName, 'role': child.AriaRole,
                                              'name': child.Name[:160]} for child in native_controls(control, include_inputs=True)]})
            except Exception as exc:
                dialogs.append({'name': control.Name[:160], 'error': type(exc).__name__})
    return {'app': app, 'current_title': current, 'blocking_reason': send_block_reason(controls),
            'dialogs': dialogs}


def message_editors(controls, app):
    """Prefer the native composer's semantics over its translated placeholder.

    A new label is accepted only for a visible multiline textbox belonging to
    the native app document, with the Send control in its own bounded subtree.
    Two candidates remain an error; no first-editor or transcript fallback.
    """
    labels = {"Prompt"} if app == "claude" else {"Lavora con Codex", "Ask Codex", "Message Codex"}
    edits = [c for c in controls if c.ControlTypeName == "EditControl" and c.IsEnabled]
    known = [c for c in edits if c.Name in labels]
    if app != 'codex':
        return known
    semantic = []
    for edit in edits:
        if edit in known:
            continue
        try:
            properties = dict(part.split('=', 1) for part in edit.AriaProperties.split(';') if '=' in part)
            if (edit.AriaRole != 'textbox' or properties.get('multiline') != 'true'
                    or properties.get('readonly') == 'true' or edit.IsOffscreen
                    or native_document(edit, app) is None):
                continue
            parent = edit.GetParentControl()
            for _ in range(5):
                if parent is None:
                    break
                local = walk(parent, limit=130, seconds=.5, max_depth=9)
                if len(local) >= 130:
                    break
                # Empty composers show Stop while busy, Voice while idle.
                # These are structural anchors only and are never invoked.
                anchors = SEND | {'interrompi','stop','stop response','interrompi risposta',
                                  'avvia chat vocale','start voice chat','start voice mode','avvia modalità vocale'}
                if any(c.ControlTypeName == 'ButtonControl' and normalize(c.Name) in anchors for c in local):
                    semantic.append(edit)
                    break
                parent = parent.GetParentControl()
        except (AttributeError, TypeError, ValueError):
            continue
    return known + semantic


def step(config, job, delivery, live_guard=None):
    app = job["app"]
    live_guard = live_guard or live_block_reason
    blocked = action_block_reason(config)
    if blocked:
        return {"app": app, "action": "none", "reason": blocked}
    from chat_identity import key, resolve
    if key(job)[1]:
        try:job=resolve(job)
        except (OSError,ValueError) as exc:
            return {'app':app,'action':'none','reason':'ID della chat da verificare: '+str(exc)}
    controls, current = snapshot(config, app, job)
    result = {"app": app, "title": job["title"], "action": "none"}
    matches = timer_target(entries(controls, app), job)
    if app=='claude' and job.get('session_id') and selected_matches(controls,current,job):
        matches=[({**job,'ambiguous':False,'status':'Disponibile'},None)]
    if len(matches) != 1 or matches[0][0]["ambiguous"]:
        return {**result, "reason": "Chat non trovata o titolo ambiguo: aggiorna la selezione"}
    busy_states = {"in elaborazione", "in esecuzione", "running", "working"}
    if not job.get("send_when_active") and any(part.strip().casefold() in busy_states for part in matches[0][0].get("status", "").split(",")):
        return {**result, "reason": "Chat in elaborazione: invio rinviato senza cambiare chat"}
    blocked = live_guard()
    if blocked:
        return {**result, "reason": blocked}
    if not selected_matches(controls,current,job):
        return {**result, **invoke_chat_choice(config, app, matches[0][1], live_guard)}
    buttons = [c for c in controls if c.ControlTypeName == "ButtonControl"]
    if not job.get("send_when_active") and any(normalize(b.Name) in {"interrompi", "stop", "stop response", "interrompi risposta"} for b in buttons):
        return {**result, "reason": "Chat in elaborazione: invio rinviato"}
    blocked = send_block_reason(controls)
    if blocked:
        return {**result, "reason": blocked}
    edits = message_editors(controls, app)
    if len(edits) != 1:
        return {**result, "reason": f"Invio bloccato: interfaccia {app.title()} non riconosciuta ({len(edits)} campi messaggio compatibili). Nessun messaggio inviato; verifica aggiornamenti di Sentinella."}
    edit = edits[0]
    if job.get('send_when_present', True) and getattr(edit, 'HasKeyboardFocus', False) is True and typing_keys_down():
        return {**result, 'reason': 'Digitazione nel campo messaggio: attendo il rilascio della tastiera'}
    value = edit.GetValuePattern().Value
    if not value.strip() or normalize(value) == normalize(edit.Name):
        value = ""
    message = job["message"]
    from claude_delivery import receipt_matches
    matches_message = receipt_matches(message, value) if app == 'claude' else value == message
    if delivery.get('cleanup'):
        if not value:
            return {**result, 'action': 'draft_cleared'}
        if not receipt_matches(message, value):
            return {**result, 'action': 'draft_preserved', 'reason': 'Bozza modificata: conservata integralmente nel campo'}
        # The caller proves ownership and receipt, then fsyncs the exact draft
        # before allowing this one native cleanup. A changed draft is untouched.
        delivery['archive'](value)
        blocked = live_guard()
        if blocked:
            return {**result, 'reason': blocked}
        if edit.GetValuePattern().Value != value:
            return {**result, 'action': 'draft_preserved', 'reason': 'Bozza cambiata durante il controllo: conservata'}
        idle_before = idle_seconds()
        edit.GetValuePattern().SetValue('', waitTime=0)
        if edit.GetValuePattern().Value.strip():
            return {**result, 'reason': 'Ricevuta verificata e bozza salvata; attendo la pulizia del campo'}
        return {**result, 'action': 'draft_cleared', 'idle_before': idle_before, 'idle_after': idle_seconds()}
    if value in job.get("legacy_messages", []) and delivery.get("drafted"):
        blocked = live_guard()
        if blocked:
            return {**result, "reason": blocked}
        edit.GetValuePattern().SetValue(message, waitTime=0)
        return {**result, "action": "drafted"}
    if value and (not matches_message or not delivery.get("drafted")):
        return {**result, "reason": "Bozza presente: non viene sovrascritta né inviata"}
    if not value:
        if delivery.get("drafted") and not delivery.get('can_redraft'):
            return {**result, "action": "uncertain", "reason": "Bozza scomparsa: verifica manuale prima di ripetere"}
        blocked = live_guard()
        if blocked:
            return {**result, "reason": blocked}
        if delivery.get('own_draft'):
            delivery['own_draft']()
        fresh_value = edit.GetValuePattern().Value
        if fresh_value.strip() and normalize(fresh_value) != normalize(edit.Name):
            return {**result, 'action': 'draft_preserved', 'reason': 'Bozza apparsa durante la preparazione: conservata'}
        idle_before = idle_seconds()
        edit.GetValuePattern().SetValue(message, waitTime=0)
        return {**result, "action": "drafted", 'idle_before': idle_before, 'idle_after': idle_seconds()}
    # The action is only the observed Send button beside this composer.
    parent = edit.GetParentControl()
    for _ in range(5):
        if parent is None:
            break
        local = walk(parent, limit=130, seconds=0.5, max_depth=9)
        sends = [c for c in local if c.ControlTypeName == "ButtonControl" and normalize(c.Name) in SEND and c.IsEnabled]
        if len(sends) == 1:
            def validate_draft():
                fresh, selected = snapshot(config, app, job)
                latest=resolve(job) if key(job)[1] else job
                matches = timer_target(entries(fresh, app), latest)
                if not selected_matches(fresh,selected,latest):
                    return False
                if app!='claude' or not job.get('session_id'):
                    if len(matches)!=1 or matches[0][0]['ambiguous']:return False
                if send_block_reason(fresh):
                    return False
                composers = message_editors(fresh, app)
                if len(composers) != 1:
                    return False
                composer = composers[0]
                if job.get('send_when_present', True) and getattr(composer, 'HasKeyboardFocus', False) is True and typing_keys_down():
                    return False
                actual = composer.GetValuePattern().Value
                return receipt_matches(message, actual) if app == 'claude' else actual == message
            return {**result, "action": "ready", "button": sends[0],
                    'validate_draft': validate_draft}
        if len(local) >= 130:
            break
        parent = parent.GetParentControl()
    return {**result, "reason": "Pulsante Invia non disponibile"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", choices=("codex", "claude"), required=True)
    parser.add_argument("--select-title")
    parser.add_argument('--inspect-send-state', action='store_true')
    args = parser.parse_args()
    try:
        config = json.loads((ROOT / "approval-config.json").read_text(encoding="utf-8"))
        result = (inspect_send_state(config, args.app) if args.inspect_send_state else
                  select_chat(config, args.app, args.select_title) if args.select_title else inventory(config, args.app))
        print(json.dumps(result, ensure_ascii=True), flush=True)
    except Exception as exc:
        print(json.dumps({"app": args.app, "error": str(exc)}), flush=True)
        raise SystemExit(2)
