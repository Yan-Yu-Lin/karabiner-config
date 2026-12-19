#!/usr/bin/python3
"""Plan Ardia sidebar actions. CLI is read-only unless --apply is specified."""
import argparse
from collections import Counter, defaultdict
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlsplit

CLI = Path.home() / '.local/bin/ardia'
STATE = Path.home() / 'Library/Application Support/KarabinerScripts/Ardia'
SECTIONS = ('pinned', 'tabs')
PROFILE = {'next': 'nextProfile', 'prev': 'previousProfile'}
MODES = {'group': '網站', 'smart': '專案', 'ai': '主題'}


class Stop(Exception):
    pass


def ardia(*args, ops=None):
    proc = subprocess.run([CLI, *args, '--json'], timeout=12, capture_output=True,
                          input=json.dumps(ops).encode() if ops else None,
                          env=dict(os.environ, ARDIA_TELEMETRY='0'))
    try:
        result = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except ValueError:
        if not proc.returncode:
            raise
        result = {}
    if proc.returncode or (isinstance(result, dict) and result.get('ok') is False):
        if not ops:
            raise Stop('請確認 Ardia 正在執行且已開放 CLI。')
        error = result.get('error') if isinstance(result, dict) else None
        # `ardia apply` validates every op first; applied == 0 means nothing changed.
        applied = result.get('applied') if isinstance(result, dict) else None
        tail = '側欄沒有變更。' if applied == 0 else '側欄可能已部分變更。'
        if isinstance(error, dict) and isinstance(error.get('index'), int):
            index = error['index']
            if 0 <= index < len(ops):
                op = ops[index]['op']
                detail = str(error.get('message'))
                misplaced = "isn't after" in detail or "isn't before" in detail
                reason = '移動後位置不符' if misplaced else '未完成'
                raise Stop(f'第 {index + 1} 步 {op} {reason}，{tail}')
        raise Stop(f'Ardia apply 未完成（exit {proc.returncode}），{tail}')
    return result


def current():
    windows = [w for w in ardia('tabs')['windows'] if w.get('focused')]
    if len(windows) != 1 or windows[0].get('kind') != 'normal':
        raise Stop('請先選取一般 Ardia 視窗。')
    w = windows[0]
    space = next((s for s in w['spaces'] if s['shown'] and s['profile'] == w['profile']), None)
    if space is None:
        raise Stop('找不到目前的 Space。')
    return [w['id'], w['profile']], space


def space_for(scope):
    """The space of a given [window id, profile], wherever focus has moved since."""
    for w in ardia('tabs')['windows']:
        if w['id'] == scope[0]:
            for s in w['spaces']:
                if s['profile'] == scope[1]:
                    return s
    raise Stop('原本的視窗或 Profile 已經不在了。')


def load_history(file):
    try:
        history = json.loads(file.read_text())
        return history if isinstance(history, list) else []
    except (OSError, ValueError):
        return []  # missing or corrupt: start over instead of breaking every key


def layout(space):
    # Persist only ids and hierarchy, never titles, search terms or URLs.
    def node(entry):
        return [entry['type'], entry['id'], [node(x) for x in entry.get('items', [])]]
    return {k: [node(x) for x in space[k]] for k in SECTIONS}


def site(tab):
    try:
        return urlsplit(tab['url']).netloc.lower().removeprefix('www.')
    except ValueError:
        return ''


def movable(entry):
    if entry.get('split') or entry.get('sharedFolder') or entry.get('sharedFolderId'):
        return False
    if entry['type'] == 'group':
        return all(movable(x) for x in entry.get('items', []))
    return entry['type'] == 'tab'


def loose(space):
    return [x for x in space['tabs'] if x['type'] == 'tab' and movable(x)
            and not x.get('group') and not x.get('pinned') and x.get('url')]


def signature(space, action):
    """What, besides layout(), must not change between planning and applying.

    Grouping only needs the structure (layout() is compared separately): titles of
    tabs that are still loading and clicking another tab during the LLM call must
    not abort it. Sorting is by URL, so a URL that changed (redirect) would make the
    planned order stale.
    """
    if action == 'sort':
        return [(t['id'], t['url']) for t in loose(space)]
    return None


def move_op(item, **pos):
    kind, key = item[0], item[1]
    if kind == 'group':
        return dict(op='group.move', group=key, **pos)
    return dict(op='tab.move', tabs=[key], **pos)


def arrange(order, touched, last=None):
    """Chain single-item moves in one apply; multi-tab moves can retain old order.

    Ardia (CLI 0.9.0) refuses "after <the section's last item>", so only use
    "before": walk from the end and put each item before its successor. If the
    new last item is one we move, first swap it behind the current last item.
    """
    if not order:
        return []
    ops = []
    tail = order[-1]
    if tail[1] in touched and last and last[1] != tail[1]:
        ops += [move_op(tail, before=last[1]), move_op(last, before=tail[1])]
    for i in range(len(order) - 2, -1, -1):
        if order[i][1] in touched or order[i + 1][1] in touched:
            ops.append(move_op(order[i], before=order[i + 1][1]))
    return ops


def sorted_order(space, tabs):
    # Stable, like sort-arc-tabs.py: do not alphabetize titles within a site.
    order = layout(space)['tabs']
    ids = {t['id'] for t in tabs}
    by_id = {x[1]: x for x in order}
    sequence = iter(sorted(tabs, key=site))
    return [by_id[next(sequence)['id']] if x[1] in ids else x for x in order]


PROXY = 'http://127.0.0.1:8317/v1/chat/completions'
PROXY_CONFIG = Path.home() / '.cli-proxy-api/config.yaml'
# gpt-6-luna-fast = luna with service_tier priority (alias in ~/.cli-proxy-api/config.yaml).
# 60-tab bench 2026-12-20: default 10s 60/60, fast 6.8s 60/60, fast+low 3.1s 59/60.
LLM_MODEL = 'gpt-6-luna-fast'
LLM_EXTRA = {'reasoning_effort': 'low'}


def folders(space):
    """Top-level folders in the normal tab list, with a few titles as context."""
    def titles(items):
        for x in items:
            if x['type'] == 'tab':
                yield ' '.join((x.get('title') or '').split())[:60]
            else:
                yield from titles(x.get('items', []))
    return [{'id': g['id'], 'icon': g.get('icon') or '', 'name': g.get('name') or g.get('label') or '',
             'titles': [t for t in titles(g['items']) if t][:4]}
            for g in space['tabs'] if g['type'] == 'group' and movable(g)]  # skip shared folders


def llm_groups(tabs, existing=()):
    """Ask gpt-6-luna through the local CLIProxyAPI to group tabs by subject.

    Sends titles and hostnames (not full URLs). Returns [(name, [ids])]; raises on
    any failure so the caller can fall back to the local classifier.
    """
    import re
    import urllib.request
    key = re.search(r'api-keys:\s*\n\s*-\s*["\']?([^"\'\n]+)', PROXY_CONFIG.read_text()).group(1)
    lines = '\n'.join(f"{i}: {' '.join((t.get('title') or '').split())[:120]} ({site(t)})"
                      for i, t in enumerate(tabs))
    prompt = (
        "Group these browser tabs by subject (what the page is about), not by website. "
        "Use the site name to understand vague titles like 'Homepage'. "
        "Each group needs at least 2 tabs; leave tabs that fit no group out. "
        "Group names: short, in Traditional Chinese as used in Taiwan (繁體中文, never Simplified); "
        "keep proper nouns like Rust or Minecraft in English. "
        "Give each group one fitting emoji as its icon. "
        + ("Existing folders are listed first (E0, E1...). Put a tab into an existing folder when it "
           'fits that folder\'s subject ("add"); only make new groups for subjects no folder covers. '
           if existing else '')
        + 'Reply only JSON: {' + ('"add":[{"folder":"E0","tabs":[3]}],' if existing else '')
        + '"groups":[{"name":"...","icon":"🦀","tabs":[0,1]}]}\n\n'
        + ''.join(f"E{i}: {f['icon']} {f['name']} — e.g. {'; '.join(f['titles'])}\n"
                  for i, f in enumerate(existing))
        + ('\nLoose tabs:\n' if existing else '') + lines)
    body = json.dumps({'model': LLM_MODEL, 'messages': [{'role': 'user', 'content': prompt}],
                       'response_format': {'type': 'json_object'}, **LLM_EXTRA}).encode()
    req = urllib.request.Request(PROXY, body, {'Authorization': f'Bearer {key}',
                                               'Content-Type': 'application/json'})
    # Usually 2-4 s. Past 12 s the local fallback is better than a frozen key.
    with urllib.request.urlopen(req, timeout=12) as resp:
        reply = json.load(resp)['choices'][0]['message']['content']
    data = json.loads(reply)
    used, result, adds = set(), [], []
    for a in data.get('add') or []:
        m = re.fullmatch(r'E?(\d+)', str(a.get('folder', '')).strip())
        if not m or int(m.group(1)) >= len(existing):
            continue
        idx = [i for i in dict.fromkeys(a.get('tabs') or [])
               if isinstance(i, int) and 0 <= i < len(tabs) and i not in used]
        if idx:
            used.update(idx)
            adds.append((existing[int(m.group(1))]['id'], [tabs[i]['id'] for i in idx]))
    def norm(name):
        return ''.join(str(name).split()).casefold()
    by_name = {norm(f['name']): f['id'] for f in existing if norm(f['name'])}
    made = {}  # normalized name -> index in result, to merge same-named new groups
    for g in data.get('groups') or []:
        name = ' '.join(str(g.get('name') or '').split())[:60]
        idx = [i for i in dict.fromkeys(g.get('tabs') or [])
               if isinstance(i, int) and 0 <= i < len(tabs) and i not in used]
        if not name or not idx:
            continue  # nameless groups stay loose
        ids = [tabs[i]['id'] for i in idx]
        if norm(name) in by_name:  # same name as an existing folder: add, don't duplicate
            used.update(idx)
            adds.append((by_name[norm(name)], ids))
        elif norm(name) in made:
            used.update(idx)
            result[made[norm(name)]][1].extend(ids)
        elif len(idx) >= 2:
            used.update(idx)
            icon = str(g.get('icon') or '').strip()
            # One emoji only (a few code points for ZWJ/variation selectors), no plain text.
            if not icon or len(icon) > 8 or any(c.isascii() for c in icon):
                icon = None
            made[norm(name)] = len(result)
            result.append((name, ids, icon))
    return result, adds


def clusters(tabs, mode):
    if mode != 'group':
        from ardia_topics import groups
        return groups(tabs, mode)
    buckets = defaultdict(list)
    for t in tabs:
        host = site(t)
        if host:
            buckets[host].append(t['id'])
    return [(host, ids) for host, ids in buckets.items() if len(ids) > 1]


def pin_ops(section, ids, pin):
    ops = []
    rows = [k for kind, k, _ in section if kind == 'tab' and k in ids]
    if rows:
        ops.append({'op': 'tab.pin', 'tabs': rows, 'as': 'row'} if pin else
                   {'op': 'tab.unpin', 'tabs': rows})
    for kind, key, _ in section:
        if kind == 'group' and key in ids:
            ops.append({'op': 'group.move', 'group': key, 'pinned': pin})
    return ops


def plan(action, space):
    tabs = loose(space)
    ops, touched, extra = [], set(), {}
    if action == 'sort':
        order = sorted_order(space, tabs)
        touched = {t['id'] for t in tabs}
        if order != layout(space)['tabs']:
            current_tabs = layout(space)['tabs']
            ops = arrange(order, touched, current_tabs[-1] if current_tabs else None)
        msg = f'依網域排序 {len(tabs)} 頁' if ops else '分頁已排好'
    elif action in MODES:
        note = ''
        eligible = {t['id'] for t in tabs}
        existing = folders(space)
        adds = []
        if not tabs or (len(tabs) < 2 and not (action == 'ai' and existing)):
            new = []  # nothing to sort: don't spend seconds asking the model
        elif action == 'ai':
            try:
                new, adds = llm_groups(tabs, existing)
            except Exception as exc:  # proxy down, auth expired, bad JSON...
                print(f'LLM 分類失敗，改用本機：{type(exc).__name__}', file=sys.stderr)
                new = clusters(tabs, action)
                note = '（AI 沒回應，改用本機分類）'
        else:
            new = clusters(tabs, action)
        for gid, ids in adds:
            if not set(ids) <= eligible - touched:
                raise Stop('分類結果有誤，未變更分頁。')
            touched.update(ids)
            ops.append({'op': 'tab.move', 'tabs': ids, 'group': gid})
        added = len(touched)
        for label, ids, *icon in new:
            if len(ids) < 2 or len(ids) != len(set(ids)) or not set(ids) <= eligible - touched:
                raise Stop('分類結果有誤，未變更分頁。')
            touched.update(ids)
            ops.append({'op': 'group.create', 'name': ' '.join(label.split())[:60],
                        'tabs': ids, 'pinned': False, 'collapsed': space.get('activeTab') not in ids})
            if icon and icon[0]:
                ops[-1]['icon'] = icon[0]
        made = len(ops) - len(adds)
        parts = ([f'新建 {made} 組（{len(touched) - added} 頁）'] if made else []) + \
                ([f'{added} 頁放進現有資料夾'] if added else [])
        msg = (f'{MODES[action]}分類：' + '，'.join(parts) if ops else
               '看起來已經分類好了' if existing and not tabs else
               '沒有可歸類的分頁' if existing else '沒有可合併的同類分頁') + note
    elif action == 'ungroup':
        # Every folder in the normal tab list, nested ones included; pinned and shared
        # folders untouched. Remember each folder so undo can rebuild it.
        found = []  # pre-order: a parent always comes before its children
        def walk(items, parent):
            for x in items:
                if x['type'] == 'group' and movable(x):
                    found.append({'id': x['id'], 'name': x.get('name') or '', 'icon': x.get('icon'),
                                  'color': x.get('color'), 'collapsed': bool(x.get('collapsed')),
                                  'parent': parent,
                                  'tabs': [t['id'] for t in x['items'] if t['type'] == 'tab']})
                    walk(x['items'], len(found) - 1)
        walk(space['tabs'], None)
        ops = [{'op': 'group.ungroup', 'group': g['id']} for g in found]
        touched = {t for g in found for t in g['tabs']}
        extra = {'groups': found}
        msg = f'解散全部 {len(found)} 個資料夾（再按一次還原）' if found else '一般分頁區沒有資料夾'
    elif action in ('pin', 'unpin'):
        pin = action == 'pin'
        src = 'tabs' if pin else 'pinned'
        touched = {x['id'] for x in space[src] if movable(x)}
        ops = pin_ops(layout(space)[src], touched, pin)
        msg = ('釘選' if pin else '取消釘選') + f' {len(touched)} 個項目（不含 Top Apps）'
    elif action == 'duplicates':
        counts = Counter(t['url'] for t in tabs)
        msg = f'未分組分頁：{sum(v > 1 for v in counts.values())} 組相同網址，多出 {sum(counts.values())-len(counts)} 頁。未關閉。'
    else:
        raise Stop('不支援的指令')
    return ops, touched, msg, extra


TOGGLE_SECONDS = 60  # "same key again = undo" only shortly after the first press


def restore(record):
    """Phase 1 of undo: ops that take things out of (or rebuild) folders.

    The reordering (phase 2) is computed only after these ran, from the real layout:
    planning it up front can anchor a move on a folder phase 1 just dissolved.
    """
    action, original = record['action'], record['before']
    ids = set(record['ids'])
    now = record['after']
    ops = []
    if action in MODES:
        old = {x[1] for x in original['tabs']}
        for kind, key, items in now['tabs']:
            if kind == 'group' and key not in old and items and all(x[1] in ids for x in items):
                ops.append({'op': 'group.ungroup', 'group': key})
            elif kind == 'group' and key in old:
                moved = [x[1] for x in items if x[1] in ids]  # added to an existing folder
                if moved:
                    ops.append({'op': 'tab.move', 'tabs': moved, 'group': None})
    elif action in ('pin', 'unpin'):
        src = 'pinned' if action == 'unpin' else 'tabs'
        ops = pin_ops(original[src], ids, action == 'unpin')
    elif action == 'ungroup':
        def ids_in(nodes):
            for kind, key, items in nodes:
                yield key
                yield from ids_in(items)
        still = set(ids_in(now['tabs']))  # folders a partial ungroup left in place
        made = {}  # index in record['groups'] -> parent reference for its children
        for i, g in enumerate(record['groups']):
            if g['id'] in still:
                made[i] = g['id']  # still there: rebuild children into it, not a copy
                continue
            if not g['tabs']:
                made[i] = made.get(g['parent'])  # nothing to hold: children go one level up
                continue
            op = {'op': 'group.create', 'tabs': g['tabs'], 'pinned': False,
                  'collapsed': g['collapsed']}
            for field in ('name', 'icon', 'color'):
                if isinstance(g.get(field), str) and g[field]:
                    op[field] = g[field]
            parent = made.get(g['parent']) if g['parent'] is not None else None
            if parent is not None:
                op['parent'] = parent
            made[i] = f'${len(ops)}'
            ops.append(op)
    return ops


def lcs(a, b):
    """Keys of a longest common subsequence of two key lists (they stay put)."""
    n, m = len(a), len(b)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            dp[i][j] = dp[i + 1][j + 1] + 1 if a[i] == b[j] else max(dp[i + 1][j], dp[i][j + 1])
    keep, i, j = set(), 0, 0
    while i < n and j < m:
        if a[i] == b[j]:
            keep.add(a[i]); i += 1; j += 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1
    return keep


def save(file, history):
    tmp = file.with_suffix('.tmp')
    tmp.write_text(json.dumps(history[-12:]))
    tmp.replace(file)


def execute(action, apply, started=None):
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (STATE / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _execute(action, apply, started)


def fold_ops(space):
    def groups(items):
        for item in items:
            if item['type'] == 'group':
                yield item
                yield from groups(item['items'])
    # Only folders in the normal tab list; Cmd+Shift+\\ folds the pinned section.
    entries = list(groups(space['tabs']))
    # Mixed state -> expand everything first so no hidden descendants remain.
    collapse = not any(g['collapsed'] for g in entries)
    return [{'op': 'group.update', 'group': g['id'], 'collapsed': collapse}
            for g in entries if g['collapsed'] != collapse]


def _execute(action, apply, started=None):
    scope, space = current()
    if action == 'fold':
        ops = fold_ops(space)
        if not ops:
            return '一般分頁區沒有資料夾'
        msg = ('收合' if ops[0]['collapsed'] else '展開') + f' {len(ops)} 個群組'
        if not apply:
            return '預覽：' + msg
        if len(ops) > 500:
            raise Stop('群組超過單次操作上限，未變更。')
        ardia('apply', ops=ops)
        return msg
    if action in PROFILE:
        if apply:
            ardia('run', PROFILE[action], '--window', scope[0])
        return '' if apply else PROFILE[action]
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:24]
    file = STATE / (key + '.json')
    history = load_history(file)
    before = layout(space)
    last = history[-1] if history else None
    # Same key again shortly after it ran, with nothing changed since = undo it.
    if (action in (*MODES, 'ungroup') and last and last.get('action') == action
            and last.get('after') == before and time.time() - last.get('at', 0) < TOGGLE_SECONDS):
        action = 'undo'
    extra = {}
    if action == 'undo':
        if not history:
            raise Stop('這個 Space 沒有上一筆整理紀錄。')
        record = history[-1]
        if record['after'] != before:
            raise Stop('側欄結構已變，為避免弄亂新分頁，未還原。')
        ops = restore(record)
        touched = set(record['ids'])
        reorder = record['action'] != 'ungroup'  # rebuilt folders get new ids; order stays
        msg = {'ungroup': '還原剛剛解散的資料夾'}.get(
            record['action'], '還原剛剛的分類' if record['action'] in MODES else '還原上次整理')
        if record['action'] == 'ungroup':
            empty = sum(1 for g in record['groups'] if not g['tabs'])
            if empty:
                msg += f'（{empty} 個沒有直屬分頁的資料夾無法重建）'
    else:
        if action == 'ai' and apply and started:
            started()  # only now: not when busy, not when this press is an undo
        ops, touched, msg, extra = plan(action, space)
        reorder = False
    if not apply:
        return f'預覽：{msg}（{len(ops)} 個操作）'
    if not ops and not reorder:
        return msg
    if len(ops) > 500:
        raise Stop('超過 Ardia 單次 500 個操作的限制，未變更。')
    # The LLM may have taken seconds: re-check the same window/profile, wherever focus is now.
    check = space_for(scope)
    if layout(check) != before or signature(check, action) != signature(space, action):
        raise Stop('分頁剛有變動，請重試。')
    undone = ok = False
    try:
        if ops:
            ardia('apply', ops=ops)
        if reorder:
            now_space = space_for(scope)
            now = layout(now_space)
            src = 'pinned' if record['action'] == 'unpin' else 'tabs'
            target = record['before'][src]
            # Move whatever is out of place, not only the tabs we touched: Ardia may shift
            # neighbours (e.g. a folder) when tabs enter or leave folders. What sits in the
            # longest common subsequence of now and target is already in order and stays.
            out_of_place = {x[1] for x in target} - lcs([x[1] for x in now[src]], [x[1] for x in target])
            fixed = {x['id'] for x in now_space[src] if not movable(x)}  # Split View, shared
            more = arrange(target, out_of_place, now[src][-1] if now[src] else None)
            # arrange() also moves untouched neighbours (the item before a moved one, the
            # swapped tail), so check the ops it actually produced, not just out_of_place.
            if any((op.get('tabs') or [op.get('group')])[0] in fixed for op in more):
                raise Stop('分割畫面或共用資料夾的位置變了，無法完全還原，請手動調整。')
            if len(more) > 500:
                raise Stop('還原需要的移動超過 Ardia 單次上限，請手動調整。')
            if more:
                ardia('apply', ops=more)
        ok = True
    finally:
        # Always record what really happened, even after a partial failure, so it can be undone.
        try:
            after = layout(space_for(scope))
        except Exception:  # never let a read failure hide the real error or skip saving
            after = None
        if after is not None:
            if action == 'undo':
                # Rebuilt folders get new ids, so ungroup can't compare layouts: trust apply.
                if (record['action'] == 'ungroup' and ok) or after == record['before']:
                    history.pop()
                    undone = True
                elif after != before:
                    record['after'] = after  # partly restored: Caps+Shift+U retries from here
                    record['at'] = 0  # but the grouping key must not keep turning into undo
            elif after != before:
                history.append(dict(action=action, before=before, after=after,
                                    ids=sorted(touched), at=time.time(), **extra))
            save(file, history)
    if action == 'undo' and not undone:
        raise Stop('側欄與原順序不符，請再按一次還原或檢查側欄。')
    if action == 'sort' and after != dict(before, tabs=sorted_order(space, loose(space))):
        raise Stop('排序結果與預期不同，已保留還原紀錄。')
    if action != 'undo' and after == before:
        raise Stop('瀏覽器未變更側欄。')
    return msg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['sort', *MODES, 'pin', 'unpin', 'undo', 'duplicates', 'fold', 'ungroup', *PROFILE])
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--notify', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    rc = 0

    def started():
        # The LLM takes a few seconds; say it started so the key doesn't feel dead.
        if args.notify:
            subprocess.Popen(['/usr/bin/osascript', '-e',
                              'display notification "AI 分類中…" with title "Ardia"'])
    try:
        msg = execute(args.action, args.apply, started)
    except BlockingIOError:
        msg, rc = '上一個整理還在進行，請稍候再按。', 1
    except Stop as exc:
        msg, rc = str(exc), 1
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        msg, rc = f'操作中斷：{type(exc).__name__}，請確認側欄。', 1
    if args.action == 'fold' and rc == 0:
        args.notify = False  # a fold toggle is visible by itself
    if msg:
        print(msg, file=sys.stderr if rc else sys.stdout)
        if args.notify:
            subprocess.run(['/usr/bin/osascript', '-e', 'on run argv', '-e',
                            'display notification (item 1 of argv) with title "Ardia"',
                            '-e', 'end run', msg])
    return rc


if __name__ == '__main__':
    sys.exit(main())
