#!/usr/bin/python3
"""Organize cmux workspaces into sidebar groups. Read-only unless --apply.

In cmux each coding agent usually lives in its own workspace, so the Ardia
model maps over directly: a workspace is a "tab", a workspace group is a
"folder" (name + SF Symbol icon, collapsible).

  cmux_tabs.py ai        group loose workspaces by subject (gpt-6-luna-fast via
                         the local CLIProxyAPI); joins existing groups first
  cmux_tabs.py sort      order by title (project prefix): pinned first, then each group
                         (groups by name, members by title), then loose workspaces
  cmux_tabs.py recent    order by when you last sent a message, newest first (a group
                         sits where its newest member would, and stays together)
  cmux_tabs.py ungroup   dissolve every group (members stay); undoable
  cmux_tabs.py undo      restore the state before the last ai/sort/recent/ungroup
  cmux_tabs.py move      move the selected workspace into a group you pick
  cmux_tabs.py rename    AI-name the selected workspace from what its thread is about
  cmux_tabs.py close-empty  close workspaces whose terminals only hold an idle shell
  cmux_tabs.py dump      print what the LLM would see

Same key again within 60 s, with nothing changed since = undo (as in Ardia).
cmux must allow this user's tools on its socket: cmux.json
automation.socketControlMode = "automation".
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

CLI = os.environ.get('CMUX_BIN') or '/Applications/cmux Smooth Next.app/Contents/Resources/bin/cmux'
STATE = Path.home() / 'Library/Application Support/KarabinerScripts/cmux'
TOGGLE_SECONDS = 60
PROXY = 'http://127.0.0.1:8317/v1/chat/completions'
PROXY_CONFIG = Path.home() / '.cli-proxy-api/config.yaml'
LLM_MODEL = 'gpt-6-luna-fast'
LLM_EXTRA = {'reasoning_effort': 'low'}
# SF Symbols the model may pick from; anything else falls back to a folder.
ICONS = ('folder terminal hammer wrench.and.screwdriver gamecontroller globe doc.text book '
         'graduationcap brain cpu server.rack network desktopcomputer laptopcomputer iphone '
         'keyboard paintbrush photo film music.note chart.line.uptrend.xyaxis dollarsign.circle '
         'cart heart bed.double figure.run fork.knife airplane car house person.2 '
         'bubble.left.and.bubble.right envelope calendar checklist magnifyingglass shield lock key '
         'cloud bolt ant sparkles gearshape externaldrive memorychip puzzlepiece leaf flag star '
         'macwindow mic camera').split()


class Stop(Exception):
    pass


def cmux(*args, parse=True):
    proc = subprocess.run([CLI, *args], capture_output=True, timeout=10,
                          env=dict(os.environ, CMUX_QUIET='1'))
    out = proc.stdout.decode()
    if proc.returncode:
        err = (proc.stderr.decode() or out).strip()
        if 'Access denied' in err:
            raise Stop('cmux 拒絕連線：請確認 cmux.json 的 socketControlMode 是 automation。')
        raise Stop(f'cmux {args[0]} 失敗：{err[:160]}')
    return json.loads(out) if parse and out.strip().startswith(('{', '[')) else out


def snapshot():
    """Workspaces in sidebar order plus groups, in cmux's own refs."""
    # Groups first: that call is live and refreshes cmux's mirrored snapshot, which
    # `workspace list` answers from (otherwise order/selection can be stale).
    groups = cmux('workspace-group', 'list', '--json').get('groups') or []
    ws = cmux('workspace', 'list', '--json')['workspaces']
    member = {}
    for g in groups:
        for ref in g.get('member_workspace_refs') or []:
            member[ref] = g['ref']
    for w in ws:
        w['group'] = member.get(w['ref'])
    return ws, groups


def layout(ws, groups):
    """Structure only (order + membership): titles change all the time."""
    return {'order': [w['ref'] for w in ws],
            'groups': sorted([g['ref'], sorted(g.get('member_workspace_refs') or [])] for g in groups)}


def clean(title):
    # Drop Nerd Font private-use glyphs and agent prefixes like "π >".
    t = ''.join(c for c in str(title or '') if not (0xE000 <= ord(c) <= 0xF8FF or ord(c) >= 0xF0000))
    t = re.sub(r'^\s*(π\s*>|>|[✳◐◑◒◓⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏*·•])\s*', '', t)
    return ' '.join(t.split())


def describe(w):
    bits = [clean(w.get('title'))[:100] or '(untitled)']
    prompt = ' '.join(str(w.get('latest_submitted_message') or '').split())[:80]
    if prompt:
        bits.append(f'last ask: {prompt}')
    d = str(w.get('current_directory') or '')
    tail = d.rstrip('/').rsplit('/', 1)[-1]
    if tail and d.rstrip('/') != str(Path.home()):
        bits.append(f'dir: {tail}')
    return ' | '.join(bits)


def proxy_key():
    try:
        m = re.search(r'api-keys:\s*\n\s*-\s*["\']?([^"\'\n]+)', PROXY_CONFIG.read_text())
    except OSError:
        m = None
    if not m:
        raise Stop('找不到 CLIProxyAPI 的 key（~/.cli-proxy-api/config.yaml）。')
    return m.group(1)


def llm_groups(loose, existing, ws):
    """Ask luna which loose workspaces join an existing group or form new ones."""
    import urllib.request
    titles = {w['ref']: clean(w.get('title'))[:50] for w in ws}
    lines = '\n'.join(f'{i}: {describe(w)}' for i, w in enumerate(loose))
    folders = ''.join(
        f"E{i}: {g.get('name') or '(unnamed)'} — e.g. "
        f"{'; '.join(titles.get(r, '') for r in (g.get('member_workspace_refs') or [])[:4])}\n"
        for i, g in enumerate(existing))
    prompt = (
        "These are terminal workspaces, mostly coding-agent chats titled by topic; an UPPERCASE "
        'prefix like "DRG:" names the project. Group them by subject/project. '
        "Each new group needs at least 2 workspaces; leave ones that fit nothing out. "
        "Group names: short, in Traditional Chinese as used in Taiwan (繁體中文, never Simplified); "
        "keep proper nouns (DRG, Minecraft, Claude, OMP...) as they are. "
        f"Give each new group one icon from this SF Symbols list only: {' '.join(ICONS)}. "
        + ("Existing groups are listed first (E0, E1...). Put a workspace into an existing group "
           'when it fits ("add"); only make new groups for subjects no group covers. ' if existing else '')
        + 'Reply only JSON: {' + ('"add":[{"group":"E0","items":[3]}],' if existing else '')
        + '"groups":[{"name":"...","icon":"hammer","items":[0,1]}]}\n\n'
        + folders + ('\nLoose workspaces:\n' if existing else '') + lines)
    key = proxy_key()
    body = json.dumps({'model': LLM_MODEL, 'messages': [{'role': 'user', 'content': prompt}],
                       'response_format': {'type': 'json_object'}, **LLM_EXTRA}).encode()
    req = urllib.request.Request(PROXY, body, {'Authorization': f'Bearer {key}',
                                               'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = json.loads(json.load(resp)['choices'][0]['message']['content'])

    def items(raw):
        return [i for i in dict.fromkeys(raw or []) if isinstance(i, int) and 0 <= i < len(loose)]
    norm = lambda s: ''.join(str(s).split()).casefold()
    by_name = {norm(g.get('name')): g['ref'] for g in existing if norm(g.get('name') or '')}
    used, adds, new, made = set(), [], [], {}
    for a in data.get('add') or []:
        m = re.fullmatch(r'E?(\d+)', str(a.get('group', '')).strip())
        idx = [i for i in items(a.get('items')) if i not in used]
        if m and int(m.group(1)) < len(existing) and idx:
            used.update(idx)
            adds.append((existing[int(m.group(1))]['ref'], [loose[i]['ref'] for i in idx]))
    for g in data.get('groups') or []:
        name = ' '.join(str(g.get('name') or '').split())[:40]
        idx = [i for i in items(g.get('items')) if i not in used]
        if not name or not idx:
            continue
        refs = [loose[i]['ref'] for i in idx]
        if norm(name) in by_name:  # same name as an existing group: join it
            used.update(idx)
            adds.append((by_name[norm(name)], refs))
        elif norm(name) in made:
            used.update(idx)
            new[made[norm(name)]]['refs'].extend(refs)
        elif len(idx) >= 2:
            used.update(idx)
            icon = str(g.get('icon') or '')
            made[norm(name)] = len(new)
            new.append({'name': name, 'icon': icon if icon in ICONS else 'folder', 'refs': refs})
    return adds, new


def thread_text(w, limit=3500):
    """The end of the workspace's focused terminal: the latest turns of the chat."""
    try:
        screen = cmux('read-screen', '--workspace', w['ref'], '--scrollback', '--lines', '200', parse=False)
    except Stop:
        screen = ''
    keep = []
    for line in screen.splitlines():
        t = ' '.join(line.split())
        if not t or not re.search(r'\w', t):  # rules, borders, blank lines
            continue
        keep.append(t[:200])
    return '\n'.join(keep)[-limit:]


SECRET = re.compile(
    r'(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|AKIA[0-9A-Z]{16}'
    r'|Bearer\s+\S+|(?i:(?:password|passwd|token|secret|api[_-]?key)\s*[=:]\s*)\S+'
    r'|\b[0-9a-fA-F]{32,}\b|\b[A-Za-z0-9+/]{40,}={0,2})')


def redact(text):
    return SECRET.sub('[redacted]', text)


def llm_name(w):
    """Ask luna for a short name for this thread."""
    import urllib.request
    prompt = (
        "Name this coding-agent chat for a sidebar. Read what it is actually about.\n"
        "Format: an UPPERCASE project tag, a colon, then 4-14 characters of Traditional Chinese as used "
        "in Taiwan (繁體中文, never Simplified) saying what this thread does, e.g. "
        '"DRG: 更新 Anti-Lag 模組" or "OMP: 推送客製分支". Keep product names in English. '
        "If the current title already has a fitting tag, reuse it.\n"
        'Reply only JSON: {"name":"..."}\n\n'
        f"Current title: {clean(w.get('title'))}\n"
        f"Last thing the user asked: {redact(' '.join(str(w.get('latest_submitted_message') or '').split())[:300])}\n"
        + (f"End of the conversation:\n{redact(thread_text(w))}" if w.get('latest_submitted_message') else ''))
    key = proxy_key()
    body = json.dumps({'model': LLM_MODEL, 'messages': [{'role': 'user', 'content': prompt}],
                       'response_format': {'type': 'json_object'}, **LLM_EXTRA}).encode()
    req = urllib.request.Request(PROXY, body, {'Authorization': f'Bearer {key}',
                                               'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=12) as resp:
        name = json.loads(json.load(resp)['choices'][0]['message']['content']).get('name')
    name = ' '.join(str(name or '').split())[:40].lstrip('-').strip()
    if not name:
        raise Stop('AI 沒有給出名稱。')
    return name


SHELLS = {'fish', 'zsh', 'bash', 'sh', 'login', '-fish', '-zsh', '-bash'}


def empty_workspaces():
    """Refs of workspaces where every terminal is just an idle shell (or never started).

    Anything else keeps the workspace: an agent or any other program under the
    shell, a browser or other non-terminal surface, a pinned workspace.
    """
    cmux('workspace-group', 'list', '--json')  # refreshes cmux's mirrored snapshot
    current = cmux('workspace', 'list', '--json')['workspaces']  # this window only
    keep = {w['ref'] for w in current if w.get('pinned') or w.get('selected')}  # never the one you're on
    mine = {w['ref'] for w in current}
    top = cmux('top', '--processes', '--json')
    out = []
    for win in top.get('windows', []):
        for w in win.get('workspaces', []):
            if w['ref'] not in mine or w['ref'] in keep:
                continue
            surfaces = [s for p in w.get('panes', []) for s in p.get('surfaces', [])]
            def idle(s):
                if s.get('browser_web_content_pid') or s.get('type', 'terminal') != 'terminal':
                    return False
                if s.get('unattributed_tty_process_pids'):  # processes cmux couldn't place
                    return False
                procs = s.get('processes') or []
                return all(str(p.get('name', '')).lower() in SHELLS and not p.get('children') for p in procs)
            if surfaces and all(idle(s) for s in surfaces):
                out.append((w['ref'], w.get('title') or ''))
    return out


def group_info(groups):
    return [{'ref': g['ref'], 'name': g.get('name') or '', 'icon': g.get('icon_symbol'),
             'color': g.get('custom_color'), 'collapsed': bool(g.get('is_collapsed')),
             'pinned': bool(g.get('is_pinned')), 'anchor': g.get('anchor_workspace_ref'),
             'members': list(g.get('member_workspace_refs') or [])} for g in groups]


def recreate(g):
    """Rebuild a dissolved group around its old members, anchor first."""
    members = [g['anchor']] + [m for m in g['members'] if m != g['anchor']] if g['anchor'] in g['members'] \
        else g['members']
    out = cmux('workspace-group', 'create', '--name', g['name'] or '分組', '--from', ','.join(members), '--json')
    ref = out['group']['ref']
    if g.get('icon'):
        cmux('workspace-group', 'set-icon', ref, '--symbol', g['icon'], parse=False)
    if g.get('color'):
        cmux('workspace-group', 'set-color', ref, '--hex', g['color'], parse=False)
    if g.get('pinned'):
        cmux('workspace-group', 'pin', ref, parse=False)
    if g.get('collapsed'):
        cmux('workspace-group', 'collapse', ref, parse=False)
    return ref


def load_history(path):
    try:
        h = json.loads(path.read_text())
        return h if isinstance(h, list) else []
    except (OSError, ValueError):
        return []


def write_json(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(path)


def safe_layout(before=None, want=None, wait=1.5):
    """The layout after a change, once cmux has settled.

    `workspace list` answers from a mirrored snapshot that lags socket mutations,
    while `workspace-group list` is live, so a read right after a change can mix new
    groups with the old order. Accept a read only when the order equals `want`, or
    when it differs from `before` and three reads in a row agree (cmux also
    normalizes order itself, so `want` may never match exactly)."""
    deadline = time.monotonic() + wait
    seen = []
    while True:
        try:
            now = layout(*snapshot())
        except Exception:
            return None
        if want is not None and now['order'] == want:
            return now
        seen = (seen + [now])[-3:]
        if len(seen) == 3 and seen[0] == seen[1] == seen[2] and (before is None or now != before):
            return now
        if time.monotonic() >= deadline:
            return now
        time.sleep(0.08)


def notify(msg):
    subprocess.run(['/usr/bin/osascript', '-e', 'on run argv', '-e',
                    'display notification (item 1 of argv) with title "cmux"', '-e', 'end run', msg])


def detach(ref, groups):
    """Take a workspace out of its group without dissolving the group.

    cmux dissolves the whole group when its anchor is removed, and refuses to add
    another group's anchor elsewhere, so hand the anchor to the next member first."""
    for g in groups:
        members = g.get('member_workspace_refs') or []
        if ref not in members:
            continue
        others = [m for m in members if m != ref]
        if g.get('anchor_workspace_ref') == ref and others:
            cmux('workspace-group', 'set-anchor', '--group', g['ref'], '--workspace', others[0], parse=False)
        cmux('workspace-group', 'remove', '--workspace', ref, parse=False)
        return


def sorted_order(ws, groups):
    """Title order that cmux will accept: pinned groups, then groups by name, each
    with its anchor first (cmux enforces it) and the rest by title, then ungrouped
    workspaces (pinned ones first) by title."""
    key = lambda w: clean(w.get('title')).casefold()
    by_ref = {w['ref']: w for w in ws}
    blocks = []
    for g in groups:
        members = [by_ref[m] for m in g.get('member_workspace_refs') or [] if m in by_ref]
        if not members:
            continue
        anchor = g.get('anchor_workspace_ref')
        head = [w for w in members if w['ref'] == anchor]
        tail = sorted((w for w in members if w['ref'] != anchor), key=lambda w: (not w.get('pinned'), key(w)))
        blocks.append((bool(g.get('is_pinned')), (g.get('name') or '').casefold(), head + tail))
    # cmux puts every pinned top-level row (pinned groups and pinned loose workspaces)
    # before the unpinned ones, and pinned members first inside a group.
    loose = sorted((w for w in ws if not w['group']), key=key)
    order = []
    for pinned in (True, False):
        for _, _, members in sorted((b for b in blocks if b[0] == pinned), key=lambda b: b[1]):
            order += [w['ref'] for w in members]
        order += [w['ref'] for w in loose if bool(w.get('pinned')) == pinned]
    return order


def recent_order(ws, groups):
    """(order, anchors): newest `latest_submitted_at` first. Groups stay together and
    rank by their newest member, mixed with the loose workspaces; pinned rows stay on
    top. `anchors` lists (group, new anchor, old anchor) hand-overs, needed because
    cmux always shows a group's anchor first. Never-messaged ones keep their order last."""
    at = lambda w: w.get('latest_submitted_at') or ''  # ISO 8601 UTC, so text order = time order
    newest = lambda items: sorted(sorted(items, key=at, reverse=True), key=lambda w: not w.get('pinned'))
    by_ref = {w['ref']: w for w in ws}
    pos = {w['ref']: i for i, w in enumerate(ws)}
    anchors = []
    rows = [(bool(w.get('pinned')), at(w), pos[w['ref']], [w['ref']]) for w in ws if not w['group']]
    for g in groups:
        members = newest(sorted((by_ref[m] for m in g.get('member_workspace_refs') or [] if m in by_ref),
                                key=lambda w: pos[w['ref']]))
        if not members:
            continue
        head, old = members[0]['ref'], g.get('anchor_workspace_ref')
        if head != old:
            anchors.append((g['ref'], head, old))
        rows.append((bool(g.get('is_pinned')), max(at(w) for w in members),
                     min(pos[w['ref']] for w in members), [w['ref'] for w in members]))
    rows.sort(key=lambda r: r[2])
    rows.sort(key=lambda r: (r[0], r[1]), reverse=True)  # stable: ties keep the current order
    return [ref for r in rows for ref in r[3]], anchors


def record(history, hist_file, rec, before):
    """Append what really happened (even after a partial failure) for undo."""
    after = safe_layout(before, want=rec.pop('want', None))
    if after is not None and after != before:
        rec['after'] = after
        if rec['action'] == 'ai':
            # Groups this run made (also one whose create timed out on our side but
            # happened in cmux). Fixed now: a partly failed undo rewrites 'after'.
            rec['created'] = sorted({g for g, _ in after['groups']} - {g for g, _ in before['groups']})
        history.append(rec)
        write_json(hist_file, history[-12:])
    return after


def run(action, apply, started=None):
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    hist_file = STATE / 'history.json'
    history = [r for r in load_history(hist_file) if r.get('action') != 'rename']
    ws, groups = snapshot()
    before = layout(ws, groups)
    last = history[-1] if history else None
    if (action in ('ai', 'ungroup', 'sort', 'recent') and apply and last and last.get('action') == action
            and last.get('after') == before and time.time() - last.get('at', 0) < TOGGLE_SECONDS):
        action = 'undo'

    if action == 'dump':
        loose = [w for w in ws if not w['group']]
        return '\n'.join(f'{w["ref"]}  {describe(w)}' for w in loose) + \
            f'\n({len(loose)} 個未分組，{len(groups)} 個分組)'

    if action == 'undo':
        if not history:
            raise Stop('沒有上一筆 cmux 整理紀錄。')
        rec = history[-1]
        if 'after' not in rec:
            raise Stop('上一筆整理紀錄不完整，無法還原。')
        if rec['after'] != before:
            raise Stop('側欄在整理後有變動（新增、關閉或搬動），為避免弄亂，未還原。')
        if not apply:
            return '預覽：還原上次整理'
        live = {g['ref'] for g in groups}
        ok = False
        try:
            for g in list(rec.get('created', [])):  # groups the AI run made
                if g in live:
                    cmux('workspace-group', 'ungroup', g, parse=False)
                rec['created'].remove(g)
            for ref in list(rec.get('added', [])):  # workspaces it put into existing groups
                detach(ref, snapshot()[1])
                rec['added'].remove(ref)
            remaining = list(rec.get('dissolved', []))
            for g in remaining:  # groups an ungroup removed
                if g['ref'] not in live:  # skip ones a partial ungroup left in place
                    recreate(g)
                rec['dissolved'].remove(g)
            for gref, old in rec.get('anchors', []):  # group heads a recency sort changed
                cmux('workspace-group', 'set-anchor', '--group', gref, '--workspace', old, parse=False)
            cmux('reorder-workspaces', '--order', ','.join(rec['before']['order']), parse=False)
            ok = True
        finally:
            after = safe_layout(before, want=rec['before']['order'])
            if ok:
                history.pop()
            elif after is not None:
                rec['after'] = after  # partly restored: Caps+Shift+U continues from here
                rec['at'] = 0
            write_json(hist_file, history[-12:])
        return '已還原上次的 cmux 整理'

    if action == 'ai':
        loose = [w for w in ws if not w['group']]
        existing = [g for g in groups if g.get('member_workspace_refs')]
        if not loose or (len(loose) < 2 and not existing):
            return '看起來已經分類好了' if existing else '沒有可分組的 workspace'
        if apply and started:
            started('AI 分組中…')
        adds, new = llm_groups(loose, existing, ws)
        names = {g['ref']: g.get('name') for g in groups}
        if not adds and not new:
            return '看起來已經分類好了' if existing else '沒有可分組的 workspace'
        plan = [f'放進「{names.get(g)}」：{len(r)} 個' for g, r in adds] + \
               [f'新分組「{g["name"]}」（{g["icon"]}）：{len(g["refs"])} 個' for g in new]
        if not apply:
            return '預覽：\n' + '\n'.join(plan)
        if layout(*snapshot()) != before:
            raise Stop('側欄剛有變動，請重試。')
        rec = {'action': 'ai', 'before': before, 'at': time.time(), 'added': []}
        try:
            for gref, refs in adds:
                for ref in refs:
                    cmux('workspace-group', 'add', '--group', gref, '--workspace', ref, parse=False)
                    rec['added'].append(ref)
            for g in new:
                out = cmux('workspace-group', 'create', '--name', g['name'], '--from', ','.join(g['refs']), '--json')
                cmux('workspace-group', 'set-icon', out['group']['ref'], '--symbol', g['icon'], parse=False)
        finally:
            after = record(history, hist_file, rec, before)
        if after == before:
            return 'AI 分組：沒有變更'
        added = sum(len(r) for _, r in adds)
        parts = ([f'新建 {len(new)} 組'] if new else []) + ([f'{added} 個放進現有分組'] if added else [])
        return 'AI 分組：' + '，'.join(parts) + '（再按一次還原）'

    if action == 'ungroup':
        info = [g for g in group_info(groups) if g['members']]
        if not info:
            return '沒有分組'
        if not apply:
            return f'預覽：解散 {len(info)} 個分組'
        rec = {'action': 'ungroup', 'before': before, 'at': time.time(), 'dissolved': []}
        try:
            for g in info:
                cmux('workspace-group', 'ungroup', g['ref'], parse=False)
                rec['dissolved'].append(g)  # only groups that really went away
        finally:
            after = record(history, hist_file, rec, before)
        if after == before:
            return '沒有變更'
        return f'解散 {len(rec["dissolved"])} 個分組（再按一次還原）'

    if action == 'sort':
        order = sorted_order(ws, groups)
        if order == before['order']:
            return '已經排好了'
        if not apply:
            title = {w['ref']: clean(w.get('title'))[:20] for w in ws}
            return '預覽：' + ' / '.join(title[r] for r in order)
        rec = {'action': 'sort', 'before': before, 'at': time.time(), 'want': order}
        try:
            cmux('reorder-workspaces', '--order', ','.join(order), parse=False)
        finally:
            after = record(history, hist_file, rec, before)
        if after == before:
            return '已經排好了'
        return '依標題排序（再按一次還原）'

    if action == 'recent':
        order, anchors = recent_order(ws, groups)
        if order == before['order'] and not anchors:
            return '已經照最近使用排好了'
        if not apply:
            title = {w['ref']: clean(w.get('title'))[:20] for w in ws}
            return '預覽：' + ' / '.join(title[r] for r in order)
        rec = {'action': 'recent', 'before': before, 'at': time.time(), 'want': order, 'anchors': []}
        try:
            for gref, new, old in anchors:
                cmux('workspace-group', 'set-anchor', '--group', gref, '--workspace', new, parse=False)
                if old:
                    rec['anchors'].append([gref, old])
            cmux('reorder-workspaces', '--order', ','.join(order), parse=False)
        finally:
            after = record(history, hist_file, rec, before)
        if after == before:
            return '已經照最近使用排好了'
        return '依最近使用排序（再按一次還原）'

    if action == 'rename':
        cur = next((w for w in ws if w.get('selected')), None)
        if not cur:
            raise Stop('找不到目前的 workspace。')
        # Names live in their own file so they never block the layout undo (and vice versa).
        name_file = STATE / 'rename.json'
        names = load_history(name_file)
        prev = next((r for r in reversed(names) if r.get('ref') == cur['ref']), None)
        # Same key again within 60 s on the same, untouched workspace = put the old name back.
        if (apply and prev and cur.get('custom_title') == prev.get('name')
                and time.time() - prev.get('at', 0) < TOGGLE_SECONDS):
            if prev.get('old'):
                cmux('workspace-action', '--action', 'rename', '--workspace', cur['ref'],
                     '--title', prev['old'], parse=False)
            else:
                cmux('workspace-action', '--action', 'clear-name', '--workspace', cur['ref'], parse=False)
            names.remove(prev)
            write_json(name_file, names[-12:])
            return '已還原原本的名稱'
        if apply and started:
            started('AI 命名中…')
        name = llm_name(cur)
        if not apply:
            return f'預覽：{clean(cur.get("title"))} → {name}'
        cmux('workspace-action', '--action', 'rename', '--workspace', cur['ref'], '--title', name, parse=False)
        names.append({'ref': cur['ref'], 'name': name, 'at': time.time(),
                      'old': cur.get('custom_title') if cur.get('has_custom_title') else None})
        write_json(name_file, names[-12:])
        return f'改名：{name}（再按一次還原）'

    if action == 'close-empty':
        empty = empty_workspaces()
        if not empty:
            return '沒有空的 workspace'
        if not apply:
            return '預覽：會關閉 ' + '、'.join(clean(t)[:20] or r for r, t in empty)
        closed = 0
        for ref, _ in empty:
            try:
                # No --force: cmux itself refuses to close a workspace with a running
                # process, so anything that started since the check survives.
                cmux('workspace', 'close', ref, parse=False)
                closed += 1
            except Stop:
                pass
        skipped = len(empty) - closed
        return f'關閉 {closed} 個空的 workspace' + (f'（{skipped} 個有程式在跑，略過）' if skipped else '')
    raise Stop('不支援的指令')


def osa(script, args, timeout=60):
    """Run an AppleScript dialog in front of everything; '' when cancelled or timed out."""
    try:
        out = subprocess.run(['/usr/bin/osascript', '-e', script, *args], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return ''
    if out.returncode:
        err = out.stderr.decode()
        if '-128' in err:  # user cancelled
            return ''
        raise Stop(f'無法顯示選單：{err.strip()[:120]}')
    return out.stdout.decode().strip()


def choose(items, prompt):
    """Native list picker; returns the chosen string or None if cancelled."""
    script = ('on run argv\n'
              'tell me to activate\n'
              'set picked to choose from list (items 2 thru -1 of argv) with prompt (item 1 of argv) '
              'with title "cmux"\n'
              'if picked is false then return ""\n'
              'return item 1 of picked\nend run')
    return osa(script, [prompt, *items]) or None


def ask(prompt, default=''):
    script = ('on run argv\n'
              'tell me to activate\n'
              'set r to display dialog (item 1 of argv) default answer (item 2 of argv) with title "cmux"\n'
              'return text returned of r\nend run')
    return osa(script, [prompt, default])


def move_pick():
    """Ask where the selected workspace goes. Runs WITHOUT the lock (a dialog can
    stay open for a while); returns (workspace ref, choice) for move_apply()."""
    ws, groups = snapshot()
    cur = next((w for w in ws if w.get('selected')), None)
    if not cur:
        raise Stop('找不到目前的 workspace。')
    named = [g for g in groups if g.get('member_workspace_refs')]
    labels = [f'{i}. {g.get("name") or "(未命名)"}  ·  {len(g["member_workspace_refs"])} 個'
              for i, g in enumerate(named, 1)]
    extra = ['＋ 新分組…'] + (['－ 移出分組'] if cur['group'] else [])
    pick = choose(labels + extra, f'把「{clean(cur.get("title"))[:40]}」放到：')
    if not pick:
        return None
    if pick == '－ 移出分組':
        return cur['ref'], ('remove', None)
    if pick == '＋ 新分組…':
        name = ask('新分組名稱：')
        return (cur['ref'], ('new', name)) if name else None
    return cur['ref'], ('group', named[int(pick.split('.', 1)[0]) - 1]['ref'])


def move_apply(ref, choice):
    ws, groups = snapshot()  # fresh: things may have changed while the picker was open
    cur = next((w for w in ws if w['ref'] == ref), None)
    if not cur:
        raise Stop('那個 workspace 已經不在了。')
    kind, value = choice
    if kind == 'remove':
        if cur['group']:
            detach(ref, groups)
        return '已移出分組'
    if kind == 'new':
        if cur['group']:
            detach(ref, groups)
        cmux('workspace-group', 'create', '--name', value, '--from', ref, '--json')
        return f'已建立「{value}」'
    target = next((g for g in groups if g['ref'] == value), None)
    if not target:
        raise Stop('那個分組已經不在了。')
    if cur['group'] == value:
        return '已經在這個分組裡'
    if cur['group']:
        detach(ref, groups)
    cmux('workspace-group', 'add', '--group', value, '--workspace', ref, parse=False)
    return f'已放進「{target.get("name")}」'


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('action', choices=['ai', 'sort', 'recent', 'ungroup', 'undo', 'move', 'rename', 'close-empty', 'dump'])
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--notify', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    rc = 0

    def started(text):
        if args.notify:
            subprocess.Popen(['/usr/bin/osascript', '-e', 'on run argv', '-e',
                              'display notification (item 1 of argv) with title "cmux"', '-e', 'end run', text])
    try:
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.action == 'move':
            picked = move_pick() if args.apply else None
            if not args.apply:
                raise Stop('move 需要 --apply（會跳出選單）')
        with (STATE / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.action == 'move':
                msg = move_apply(*picked) if picked else ''
            else:
                msg = run(args.action, args.apply, started)
    except BlockingIOError:
        msg, rc = '上一個整理還在進行，請稍候再按。', 1
    except Stop as exc:
        msg, rc = str(exc), 1
    except Exception as exc:  # proxy down, bad JSON, cmux timeout...
        msg, rc = f'中斷：{type(exc).__name__}: {exc}', 1
    if msg:
        print(msg, file=sys.stderr if rc else sys.stdout)
        if args.notify:
            notify(msg.splitlines()[0])
    return rc


if __name__ == '__main__':
    sys.exit(main())
