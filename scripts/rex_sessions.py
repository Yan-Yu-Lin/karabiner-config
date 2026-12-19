#!/usr/bin/python3
"""AI-organize the Rex sidebar. Read-only preview unless --apply is given.

Rex (0.1.0-preview.21) has no folders/groups: the sidebar's only grouping is
the session (bold header) with its tabs under it, in the server's session
order. So "grouping" here = reorder sessions so related ones sit together,
and optionally (--rename) give vague sessions (floral-tundra...) a real label.
Tabs that sit in the wrong session are only reported: the server API cannot
move a tab between sessions.

  rex_sessions.py ai            preview groups / new order / renames
  rex_sessions.py ai --apply    reorder (+ --rename to relabel)
  rex_sessions.py undo --apply  restore the previous order and labels
  rex_sessions.py dump          print the compact LLM input only
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

CLI = (Path.home() / 'Library/Application Support/com.superlogical.rex/RexServer'
       / 'Versions/Current/Rex Server.app/Contents/MacOS/rex')
STATE = Path.home() / 'Library/Application Support/KarabinerScripts/Rex'
HOME = str(Path.home())
SHELLS = {'fish', 'zsh', 'bash', 'sh', 'login', '-fish', '-zsh'}
# Rex names unnamed sessions "<adjective>-<noun>" from word lists built into the server
# binary (read with `strings`, Rex server 0.1.0-preview.21). Only those count as random:
# a two-word label like "claude-bridge" that a person or agent chose must never be renamed.
RANDOM_ADJ = set('amber brave crisp dusty eager lunar misty solar still tidal wispy cosmic '
                 'fading floral gentle hidden lively silent sunlit humming morning rolling'.split())
RANDOM_NOUN = set('atoll basin brook cedar cliff ember fjord glade ridge river shoal spire bluff '
                  'creek delta marsh oasis canyon forest hollow lagoon meadow sierra steppe summit '
                  'tundra valley willow alcove grotto quarry strait harbour orchard prairie '
                  'thicket narrows savanna terrace'.split())
TOGGLE_SECONDS = 60  # "same key again = undo" only shortly after the first press


def is_random(label):
    a, _, b = label.partition('-')
    return a in RANDOM_ADJ and b in RANDOM_NOUN


class Stop(Exception):
    pass


def rex(*args, data=None):
    proc = subprocess.run([str(CLI), *args], capture_output=True, timeout=10,
                          input=data.encode() if data else None)
    if proc.returncode:
        raise Stop(f'rex {args[0]} 失敗：{proc.stderr.decode().strip()[:200]}')
    out = proc.stdout.decode()
    return json.loads(out) if out.strip().startswith(('{', '[')) else out


def call(method, args=None):
    return rex('api', 'call', method, *([json.dumps(args)] if args else []))


def block_info(sid, bid):
    def method(name):
        try:
            return call('block.method', {'session_id': sid, 'block_id': bid, 'method': name})
        except Stop:
            return {}
    title = method('title').get('title', '')
    fg = method('process').get('foreground') or {}
    return {'title': title, 'program': fg.get('name', ''), 'cwd': fg.get('cwd', '')}


def clean_title(t):
    # Drop Nerd Font private-use glyphs, emoji and agent prefixes like "π >" / "✳".
    t = ''.join(c for c in t if not (0xE000 <= ord(c) <= 0xF8FF or ord(c) >= 0xF0000
                                     or 0x1F000 <= ord(c) <= 0x1FAFF or 0x2700 <= ord(c) <= 0x27BF))
    t = re.sub(r'^\s*(π\s*>|>)\s*', '', t)
    return ' '.join(t.split())[:90]


def snapshot():
    """Sessions in sidebar order, each with its tabs (windows) and their panes."""
    sessions = call('session.list')['sessions']
    with ThreadPoolExecutor(8) as pool:
        views = list(pool.map(lambda s: call('session.view', {'session_id': s['session_id']}), sessions))
        jobs = []
        for s, v in zip(sessions, views):
            s['tabs'] = []
            for w in v.get('windows', []):
                blocks = [b for layer in w.get('layers', []) for b in layer.get('blocks', [])
                          if b.get('creator_name') == 'com.superlogical.terminal']
                tab = {'window_id': w['window_id'], 'label': w.get('label', ''), 'panes': []}
                s['tabs'].append(tab)
                for b in blocks:
                    pane = {'block_id': b['block_id']}
                    tab['panes'].append(pane)
                    jobs.append((pane, pool.submit(block_info, s['session_id'], b['block_id'])))
        for pane, fut in jobs:
            pane.update(fut.result())
    return sessions


def describe_pane(p):
    title = clean_title(p['title'])
    prog = p['program']
    cwd = p['cwd'].replace(HOME, '~', 1) if p['cwd'] else ''
    bits = [title if len(title) > 2 else f'{prog} {title}'.strip()]
    if prog and prog not in SHELLS and prog.lower() not in title.lower():
        bits.append(f'[{prog}]')
    if cwd and cwd != '~':
        bits.append(f'@{cwd}')
    return ' '.join(bits)


def compact(sessions):
    """One line per session: S<i> "label" | tab1 ; tab2 ...  (~40 tokens each)."""
    lines = []
    for i, s in enumerate(sessions):
        tabs = []
        for t in s['tabs']:
            panes = [describe_pane(p) for p in t['panes']]
            name = t['label'] if not t['label'].startswith('Window ') else ''
            tabs.append((name + ': ' if name else '') + ' + '.join(dict.fromkeys(panes)))
        mark = ' (random name)' if is_random(s['label']) else ''
        lines.append(f'S{i} "{s["label"]}"{mark} | ' + ' ; '.join(tabs or ['(empty)']))
    return '\n'.join(lines)


PROXY = 'http://127.0.0.1:8317/v1/chat/completions'
PROXY_CONFIG = Path.home() / '.cli-proxy-api/config.yaml'
LLM_MODEL = 'gpt-6-luna-fast'
LLM_EXTRA = {'reasoning_effort': 'low'}


def llm_plan(sessions, tabs=False):
    """Ask luna (via local CLIProxyAPI) which sessions belong together.

    The answer is cached by prompt hash, so "preview, then --apply" asks once.
    """
    import hashlib
    import urllib.request
    prompt = (
        "Terminal sessions in a sidebar. Each line: session id, label, then its tabs "
        "(title [program] @dir). Tabs are mostly coding-agent chats titled by topic; an UPPERCASE "
        'prefix like "DRG:" names the project. The label is a strong hint too.\n'
        "Group sessions by project/topic (e.g. a game and its mods, a machine like Omarchy or a "
        "Windows VM, a tool like Claude Bridge or Ardia, YouTube/X research). A session with mixed "
        "tabs goes with its main topic. Each group >= 2 sessions; prefer few singletons. "
        "Group names: 1-3 words, English.\n"
        'For sessions marked "(random name)" only, give a lowercase kebab-case label '
        "(2-4 words, <=30 chars) describing their tabs.\n"
        + ("Also list tabs that clearly belong to another topic than the rest of their session: "
           'session, tab number (0-based), and the session it fits better (or null).\n' if tabs else '')
        + 'Reply only JSON: {"groups":[{"name":"...","sessions":["S0","S3"]}],"labels":{"S5":"new-label"}'
        + (',"misfiled":[{"session":"S2","tab":1,"better":"S7"}]' if tabs else '') + '}\n\n'
        + compact(sessions))
    cache = STATE / 'llm-cache.json'
    digest = hashlib.sha256((LLM_MODEL + prompt).encode()).hexdigest()
    try:
        hit = json.loads(cache.read_text())
        if hit['digest'] == digest and time.time() - hit['at'] < 600:
            return hit['reply'], len(prompt), True
    except (OSError, ValueError, KeyError):
        pass
    key = re.search(r'api-keys:\s*\n\s*-\s*["\']?([^"\'\n]+)', PROXY_CONFIG.read_text()).group(1)
    body = json.dumps({'model': LLM_MODEL, 'messages': [{'role': 'user', 'content': prompt}],
                       'response_format': {'type': 'json_object'}, **LLM_EXTRA}).encode()
    req = urllib.request.Request(PROXY, body, {'Authorization': f'Bearer {key}',
                                               'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=45) as resp:
        reply = json.loads(json.load(resp)['choices'][0]['message']['content'])
    write_json(cache, {'digest': digest, 'at': time.time(), 'reply': reply})
    return reply, len(prompt), False


def llm_misfiled(sessions):
    """Second, separate LLM call: tabs that sit in the wrong session.

    Kept out of llm_plan(): one combined prompt was 11-14s and grouped worse.
    """
    import urllib.request
    prompt = (
        "Terminal sessions in a sidebar. Each line: session id, label, then its tabs separated by ' ; ' "
        "(tab numbers start at 0). Tabs are coding-agent chats titled by topic; an UPPERCASE prefix "
        "like \"DRG:\" names the project.\n"
        "List only tabs that clearly belong to a different project than the rest of their session, "
        "and the session that fits them better (or null if none does). Be conservative.\n"
        'Reply only JSON: {"misfiled":[{"session":"S2","tab":1,"better":"S7"}]}\n\n'
        + compact(sessions))
    key = re.search(r'api-keys:\s*\n\s*-\s*["\']?([^"\'\n]+)', PROXY_CONFIG.read_text()).group(1)
    body = json.dumps({'model': LLM_MODEL, 'messages': [{'role': 'user', 'content': prompt}],
                       'response_format': {'type': 'json_object'}, **LLM_EXTRA}).encode()
    req = urllib.request.Request(PROXY, body, {'Authorization': f'Bearer {key}',
                                               'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=45) as resp:
        return json.loads(json.load(resp)['choices'][0]['message']['content'])


def misfiled_lines(sessions, raw):
    _, _, misfiled = validate(raw, sessions)
    out = []
    for i, t, better in misfiled:
        if better is None or better == i:
            continue  # "fits nowhere" is noise in a notification; only report a real destination
        out.append(f'{sessions[i]["label"]} #{t + 1}「{pane_title(sessions, i, t)[:40]}」→ {sessions[better]["label"]}')
    return out


def notify(msg):
    subprocess.run(['/usr/bin/osascript', '-e', 'on run argv', '-e',
                    'display notification (item 1 of argv) with title "Rex"', '-e', 'end run', msg])


def sid_index(token, n):
    m = re.fullmatch(r'S?(\d+)', str(token).strip())
    return int(m.group(1)) if m and int(m.group(1)) < n else None


def validate(raw, sessions):
    n = len(sessions)
    used, groups = set(), []
    for g in raw.get('groups', []):
        idx = [i for i in dict.fromkeys(sid_index(x, n) for x in g.get('sessions', []))
               if i is not None and i not in used]
        if len(idx) >= 2:
            used.update(idx)
            groups.append((' '.join(str(g.get('name', '')).split())[:30] or 'group', sorted(idx)))
    labels = {}
    taken = {s['label'] for s in sessions}
    for k, v in (raw.get('labels') or {}).items():
        i = sid_index(k, n)
        v = re.sub(r'[^a-z0-9-]+', '-', str(v).lower()).strip('-')[:30]
        # Only Rex's random labels are replaced; names Arthur or an agent chose stay.
        if (i is not None and is_random(sessions[i]['label']) and v
                and v != sessions[i]['label'] and v not in taken):
            labels[i] = v
            taken.add(v)
    misfiled = []
    for m in raw.get('misfiled') or []:
        i = sid_index(m.get('session'), n)
        t = m.get('tab')
        if i is not None and isinstance(t, int) and 0 <= t < len(sessions[i]['tabs']):
            misfiled.append((i, t, sid_index(m.get('better'), n)))
    return groups, labels, misfiled


def target_order(n, groups):
    """Stable: each group is pulled up to where its first member already is."""
    member = {i: g for g, (_, idx) in enumerate(groups) for i in idx}
    order, done = [], set()
    for i in range(n):
        if i in done:
            continue
        idx = groups[member[i]][1] if i in member else [i]
        order += idx
        done.update(idx)
    return order


def apply_order(ids):
    """Chain moves from the end: last to the end, then each before its successor."""
    current = [s['session_id'] for s in call('session.list')['sessions']]
    if current == ids:
        return 0
    rex('session', 'move', ids[-1], '--index', '999')
    for a, b in zip(reversed(ids[:-1]), reversed(ids[1:])):
        rex('session', 'move', a, '--before', b)
    return len(ids)


def state():
    return [(s['session_id'], s['label']) for s in call('session.list')['sessions']]


def pane_title(sessions, i, t):
    return ' + '.join(dict.fromkeys(clean_title(p['title']) for p in sessions[i]['tabs'][t]['panes']))


def write_json(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data))
    tmp.replace(path)  # atomic: a kill mid-write never leaves a broken file


def load_history(path):
    try:
        history = json.loads(path.read_text())
        return history if isinstance(history, list) else []
    except (OSError, ValueError):
        return []


def safe_state():
    try:
        return state()
    except Exception:
        return None


def run(action, apply, rename, tabs=False, started=None):
    """Returns (message, followup). followup, if any, runs after the lock is released."""
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    hist_file = STATE / 'history.json'
    history = load_history(hist_file)
    before = state()
    last = history[-1] if history else None
    # Same key again shortly after it ran, with nothing changed since = undo it.
    if (action == 'ai' and apply and last and last.get('action') == 'ai'
            and [tuple(x) for x in last.get('after', [])] == before
            and time.time() - last.get('at', 0) < TOGGLE_SECONDS):
        action = 'undo'
    if action == 'undo':
        if not history:
            raise Stop('沒有上一筆 Rex 整理紀錄。')
        rec = history[-1]
        if [tuple(x) for x in rec['after']] != before:
            raise Stop('session 在整理後有變動（新增/關閉/改名/移動），為避免弄亂，未還原。')
        if not apply:
            return '預覽：還原上次整理（順序＋名稱）', None
        target = [tuple(x) for x in rec['before']]
        try:
            now = dict(before)
            for sid, label in target:
                if sid in now and now[sid] != label:
                    rex('session', 'rename', sid, label)
            apply_order([sid for sid, _ in target if sid in now])
        finally:
            after = safe_state()
            if after == target:
                history.pop()
            elif after is not None and after != before:
                rec['after'] = after  # partly restored: pressing again continues from here
            write_json(hist_file, history[-12:])
        if after != target:
            raise Stop('還原沒有完全成功，請再按一次或檢查側欄。')
        return '已還原上次整理', None

    if action == 'ai' and apply and started:
        started()  # only now: not when busy, not when this press is an undo
    t0 = time.monotonic()
    sessions = snapshot()
    t1 = time.monotonic()
    if action == 'dump':
        text = compact(sessions)
        return f'{text}\n\n({len(sessions)} sessions, {len(text)} chars, 讀取 {t1 - t0:.2f}s)', None
    # On --apply the misfiled check runs as its own call after reordering (faster, better groups).
    raw, plen, cached = llm_plan(sessions, tabs and not apply)
    t2 = time.monotonic()
    groups, labels, misfiled = validate(raw, sessions)
    order = target_order(len(sessions), groups)
    member = {i: name for name, idx in groups for i in idx}

    if not apply:
        llm = '快取' if cached else f'{t2 - t1:.2f}s'
        out = ['預覽（沒有變更）。加 --apply 套用順序' + ('、--rename 一併改名' if labels else '') + '。',
               f'讀取 {len(sessions)} 個 session：{t1 - t0:.2f}s；LLM（{LLM_MODEL}, prompt {plen} 字元）：{llm}',
               '', '分組：']
        for name, idx in groups:
            out.append(f'  [{name}] ' + ', '.join(sessions[i]['label'] for i in idx))
        out += ['', '新順序（→ 為改名建議）：']
        for pos, i in enumerate(order, 1):
            moved = '' if pos - 1 == i else f'  (原 #{i + 1})'
            new = f' → {labels[i]}' if i in labels else ''
            tag = f'[{member[i]}] ' if i in member else ''
            out.append(f'  {pos:2}. {tag}{sessions[i]["label"]}{new}{moved}')
        if misfiled:
            out += ['', '放錯 session 的分頁（只回報，Rex API 不能跨 session 搬分頁）：']
            out += ['  ' + line for line in misfiled_lines(sessions, raw)]
        return '\n'.join(out), None

    if state() != before:
        raise Stop('session 剛有變動，請重試。')
    rec = {'action': 'ai', 'before': before, 'at': time.time()}
    try:
        if rename:
            for i, label in labels.items():
                rex('session', 'rename', sessions[i]['session_id'], label)
                sessions[i]['label'] = label  # later messages use the name the sidebar shows
        apply_order([sessions[i]['session_id'] for i in order])
    finally:
        # Always record what really happened, even after a partial failure, so it can be undone.
        after = safe_state()
        if after is not None and after != before:
            rec['after'] = after
            history.append(rec)
            write_json(hist_file, history[-12:])
    if after == before:
        msg = 'Rex：已經排好了'
    else:
        msg = f'Rex：{len(groups)} 組' + (f'，改名 {len(labels)} 個' if rename and labels else '') + '（再按一次還原）'
    if not tabs:
        return msg, None

    def followup():
        try:
            lines = misfiled_lines(sessions, llm_misfiled(sessions))
        except Exception as exc:
            return f'分頁檢查失敗（整理已完成）：{type(exc).__name__}'
        if after is not None and safe_state() != after:
            return None  # the sidebar changed meanwhile (e.g. undone): the report would be stale
        return ('放錯 session 的分頁：\n' + '\n'.join(lines)) if lines else '沒有放錯 session 的分頁'
    return msg, followup


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('action', choices=['ai', 'undo', 'dump'])
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--rename', action='store_true', help='with --apply: also relabel vague sessions')
    parser.add_argument('--tabs', action='store_true', help='also report tabs sitting in the wrong session (slower)')
    parser.add_argument('--notify', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    rc, followup = 0, None

    def started():
        if args.notify:
            subprocess.Popen(['/usr/bin/osascript', '-e', 'display notification "AI 整理中…" with title "Rex"'])
    try:
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (STATE / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            msg, followup = run(args.action, args.apply, args.rename, args.tabs, started)
    except BlockingIOError:
        msg, rc = '上一個整理還在進行，請稍候再按。', 1
    except Stop as exc:
        msg, rc = str(exc), 1
    except Exception as exc:  # proxy down, bad JSON, rex timeout...
        msg, rc = f'中斷：{type(exc).__name__}: {exc}', 1
    print(msg, file=sys.stderr if rc else sys.stdout)
    if args.notify and msg:
        notify(msg.splitlines()[0])
    if followup:  # the lock is free again: an undo press now works
        extra = followup()
        if extra:
            print(extra)
            if args.notify:
                notify(extra)
    return rc


if __name__ == '__main__':
    sys.exit(main())
