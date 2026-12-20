#!/usr/bin/python3
"""Organize cmux workspaces into sidebar groups. Read-only unless --apply.

In cmux each coding agent usually lives in its own workspace, so the Ardia
model maps over directly: a workspace is a "tab", a workspace group is a
"folder" (name + SF Symbol icon, collapsible).

  cmux_tabs.py ai        group loose workspaces by subject (gpt-6-luna-fast via
                         the local CLIProxyAPI); joins existing groups first
  cmux_tabs.py sort      order by title (project prefix): pinned first, then each group
                         (groups by name, members by title), then loose workspaces
  cmux_tabs.py ungroup   dissolve every group (members stay); undoable
  cmux_tabs.py undo      restore the state before the last ai/ungroup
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
    ws = cmux('workspace', 'list', '--json')['workspaces']
    groups = cmux('workspace-group', 'list', '--json').get('groups') or []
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
    key = re.search(r'api-keys:\s*\n\s*-\s*["\']?([^"\'\n]+)', PROXY_CONFIG.read_text()).group(1)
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
        f"Last thing the user asked: {' '.join(str(w.get('latest_submitted_message') or '').split())[:300]}\n"
        f"End of the conversation:\n{thread_text(w)}")
    key = re.search(r'api-keys:\s*\n\s*-\s*["\']?([^"\'\n]+)', PROXY_CONFIG.read_text()).group(1)
    body = json.dumps({'model': LLM_MODEL, 'messages': [{'role': 'user', 'content': prompt}],
                       'response_format': {'type': 'json_object'}, **LLM_EXTRA}).encode()
    req = urllib.request.Request(PROXY, body, {'Authorization': f'Bearer {key}',
                                               'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=12) as resp:
        name = json.loads(json.load(resp)['choices'][0]['message']['content']).get('name')
    name = ' '.join(str(name or '').split())[:40]
    if not name:
        raise Stop('AI 沒有給出名稱。')
    return name


SHELLS = {'fish', 'zsh', 'bash', 'sh', 'login', '-fish', '-zsh', '-bash'}


def empty_workspaces():
    """Refs of workspaces where every terminal is just an idle shell (or never started).

    Anything else keeps the workspace: an agent or any other program under the
    shell, a browser or other non-terminal surface, a pinned workspace.
    """
    top = cmux('top', '--processes', '--json')
    pinned = {w['ref'] for w in cmux('workspace', 'list', '--json')['workspaces'] if w.get('pinned')}
    out = []
    for win in top.get('windows', []):
        for w in win.get('workspaces', []):
            if w['ref'] in pinned:
                continue
            surfaces = [s for p in w.get('panes', []) for s in p.get('surfaces', [])]
            def idle(s):
                if s.get('browser_web_content_pid') or s.get('type', 'terminal') != 'terminal':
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
    """The layout after a change. cmux applies socket mutations asynchronously, so
    `workspace list` can still show the old state for a moment: poll until it
    differs from `before` (or its order equals `want`), at most `wait` seconds."""
    # cmux also normalizes order (a group's anchor first, members contiguous), so
    # `want` may never match exactly: changed and stable for two reads also counts.
    deadline = time.monotonic() + wait
    prev = None
    while True:
        try:
            now = layout(*snapshot())
        except Exception:
            return None
        if want is not None and now['order'] == want:
            return now
        if (before is None or now != before) and now == prev:
            return now
        if time.monotonic() >= deadline:
            return now
        prev = now
        time.sleep(0.08)


def notify(msg):
    subprocess.run(['/usr/bin/osascript', '-e', 'on run argv', '-e',
                    'display notification (item 1 of argv) with title "cmux"', '-e', 'end run', msg])


def run(action, apply, started=None):
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    hist_file = STATE / 'history.json'
    history = load_history(hist_file)
    ws, groups = snapshot()
    before = layout(ws, groups)
    last = history[-1] if history else None
    if (action in ('ai', 'ungroup', 'sort') and apply and last and last.get('action') == action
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
        if rec['after'] != before:
            raise Stop('側欄在整理後有變動（新增、關閉或搬動），為避免弄亂，未還原。')
        if not apply:
            return '預覽：還原上次整理'
        old = {g['ref']: g for g in group_info(groups)}
        try:
            for g in rec.get('created', []):  # groups the last run made
                if g in old:
                    cmux('workspace-group', 'ungroup', g, parse=False)
            for ref in rec.get('added', []):  # workspaces it put into existing groups
                cmux('workspace-group', 'remove', '--workspace', ref, parse=False)
            for g in rec.get('dissolved', []):  # groups an ungroup removed
                recreate(g)
            cmux('reorder-workspaces', '--order', ','.join(rec['before']['order']), parse=False)
        finally:
            after = safe_layout(before, want=rec['before']['order'])
            if after is not None and after != before:
                history.pop()  # something was restored; a partial result is not re-undoable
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
        rec = {'action': 'ai', 'before': before, 'at': time.time(), 'created': [], 'added': []}
        try:
            for gref, refs in adds:
                for ref in refs:
                    cmux('workspace-group', 'add', '--group', gref, '--workspace', ref, parse=False)
                    rec['added'].append(ref)
            for g in new:
                out = cmux('workspace-group', 'create', '--name', g['name'], '--from', ','.join(g['refs']), '--json')
                gref = out['group']['ref']
                rec['created'].append(gref)
                cmux('workspace-group', 'set-icon', gref, '--symbol', g['icon'], parse=False)
        finally:
            after = safe_layout(before)
            if after is not None and after != before:
                rec['after'] = after
                history.append(rec)
                write_json(hist_file, history[-12:])
        added = sum(len(r) for _, r in adds)
        parts = ([f'新建 {len(new)} 組'] if new else []) + ([f'{added} 個放進現有分組'] if added else [])
        return 'AI 分組：' + '，'.join(parts) + '（再按一次還原）'

    if action == 'ungroup':
        info = [g for g in group_info(groups) if g['members']]
        if not info:
            return '沒有分組'
        if not apply:
            return f'預覽：解散 {len(info)} 個分組'
        rec = {'action': 'ungroup', 'before': before, 'at': time.time(), 'dissolved': info}
        try:
            for g in info:
                cmux('workspace-group', 'ungroup', g['ref'], parse=False)
        finally:
            after = safe_layout(before)
            if after is not None and after != before:
                rec['after'] = after
                history.append(rec)
                write_json(hist_file, history[-12:])
        return f'解散 {len(info)} 個分組（再按一次還原）'

    if action == 'sort':
        key = lambda w: clean(w.get('title')).casefold()
        names = {g['ref']: (g.get('name') or '').casefold() for g in groups}
        pinned = [w for w in ws if w.get('pinned')]
        rest = [w for w in ws if not w.get('pinned')]
        blocks = {}
        for w in rest:
            if w['group']:
                blocks.setdefault(w['group'], []).append(w)
        order = [w['ref'] for w in pinned]
        for gref in sorted(blocks, key=lambda g: names.get(g, '')):
            order += [w['ref'] for w in sorted(blocks[gref], key=key)]
        order += [w['ref'] for w in sorted((w for w in rest if not w['group']), key=key)]
        if order == before['order']:
            return '已經排好了'
        if not apply:
            return '預覽：' + ' / '.join(clean(next(w['title'] for w in ws if w['ref'] == r))[:20] for r in order)
        rec = {'action': 'sort', 'before': before, 'at': time.time()}
        try:
            cmux('reorder-workspaces', '--order', ','.join(order), parse=False)
        finally:
            after = safe_layout(before, want=order)
            if after is not None and after != before:
                rec['after'] = after
                history.append(rec)
                write_json(hist_file, history[-12:])
        return '依標題排序（再按一次還原）'

    if action == 'rename':
        cur = next((w for w in ws if w.get('selected')), None)
        if not cur:
            raise Stop('找不到目前的 workspace。')
        # Same key again within 60 s on the same, untouched workspace = put the old name back.
        if (apply and last and last.get('action') == 'rename' and last.get('ref') == cur['ref']
                and cur.get('custom_title') == last.get('name')
                and time.time() - last.get('at', 0) < TOGGLE_SECONDS):
            if last.get('old'):
                cmux('workspace-action', '--action', 'rename', '--workspace', cur['ref'],
                     '--title', last['old'], parse=False)
            else:
                cmux('workspace-action', '--action', 'clear-name', '--workspace', cur['ref'], parse=False)
            history.pop()
            write_json(hist_file, history[-12:])
            return '已還原原本的名稱'
        if apply and started:
            started('AI 命名中…')
        name = llm_name(cur)
        if not apply:
            return f'預覽：{clean(cur.get("title"))} → {name}'
        cmux('workspace-action', '--action', 'rename', '--workspace', cur['ref'], '--title', name, parse=False)
        history.append({'action': 'rename', 'ref': cur['ref'], 'name': name, 'at': time.time(),
                        'old': cur.get('custom_title') if cur.get('has_custom_title') else None})
        write_json(hist_file, history[-12:])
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

    if action == 'move':
        return move_selected(ws, groups, apply)
    raise Stop('不支援的指令')


def choose(items, prompt):
    """Native list picker; returns the chosen string or None if cancelled."""
    script = ('on run argv\n'
              'set picked to choose from list (items 2 thru -1 of argv) with prompt (item 1 of argv) '
              'with title "cmux"\n'
              'if picked is false then return ""\n'
              'return item 1 of picked\nend run')
    out = subprocess.run(['/usr/bin/osascript', '-e', script, prompt, *items], capture_output=True)
    return out.stdout.decode().strip() or None


def ask(prompt, default=''):
    script = ('on run argv\n'
              'try\n'
              'set r to display dialog (item 1 of argv) default answer (item 2 of argv) with title "cmux"\n'
              'return text returned of r\n'
              'on error\nreturn ""\nend try\nend run')
    out = subprocess.run(['/usr/bin/osascript', '-e', script, prompt, default], capture_output=True)
    return out.stdout.decode().strip()


def move_selected(ws, groups, apply):
    cur = next((w for w in ws if w.get('selected')), None)
    if not cur:
        raise Stop('找不到目前的 workspace。')
    named = [g for g in groups if g.get('member_workspace_refs')]
    labels = [f'{g.get("name") or "(未命名)"}  ·  {len(g["member_workspace_refs"])} 個' for g in named]
    extra = ['＋ 新分組…'] + (['－ 移出分組'] if cur['group'] else [])
    if not apply:
        return '預覽：' + ' / '.join(labels + extra)
    pick = choose(labels + extra, f'把「{clean(cur.get("title"))[:40]}」放到：')
    if not pick:
        return ''
    if pick == '－ 移出分組':
        cmux('workspace-group', 'remove', '--workspace', cur['ref'], parse=False)
        return '已移出分組'
    if pick == '＋ 新分組…':
        name = ask('新分組名稱：')
        if not name:
            return ''
        if cur['group']:
            cmux('workspace-group', 'remove', '--workspace', cur['ref'], parse=False)
        cmux('workspace-group', 'create', '--name', name, '--from', cur['ref'], '--json')
        return f'已建立「{name}」'
    g = named[labels.index(pick)]
    if cur['group'] == g['ref']:
        return '已經在這個分組裡'
    if cur['group']:
        cmux('workspace-group', 'remove', '--workspace', cur['ref'], parse=False)
    cmux('workspace-group', 'add', '--group', g['ref'], '--workspace', cur['ref'], parse=False)
    return f'已放進「{g.get("name")}」'


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('action', choices=['ai', 'sort', 'ungroup', 'undo', 'move', 'rename', 'close-empty', 'dump'])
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
        with (STATE / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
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
