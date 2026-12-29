# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Local user skill folders. Never execute a skill or erase a source."""
import hashlib
import os
from pathlib import Path
import shutil
import stat
import tempfile
import threading
import time
import uuid

LOCK = threading.Lock()
REPORTS = {}
SHARED = 'Shared (.agents)'
LIBRARY = 'Shared library'
BUNDLED = 'Comes with Relay'
KNOWN = {
    '.claude': ('Claude Code', 'claude'), '.codex': ('Codex', 'codex'),
    '.gemini': ('Gemini CLI', 'gemini'), '.cursor': ('Cursor', 'cursor'),
    '.gemini/antigravity': ('Antigravity', 'antigravity'),
    '.config/opencode': ('OpenCode', 'opencode'), '.pi/agent': ('Pi', 'pi'),
    '.qwen': ('Qwen Code', 'qwen'), '.grok': ('Grok', 'grok'),
    '.copilot': ('Copilot', 'copilot'), '.hermes': ('Hermes', 'hermes'),
    '.openclaw': ('OpenClaw', 'openclaw'), '.config/goose': ('Goose', 'goose'),
    '.agents': (SHARED, ''),
}


def report(agent, session, names):
    if (not isinstance(names, list) or len(names) > 4096 or
            any(not isinstance(s, str) or not 0 < len(s.strip()) <= 180 for s in names)):
        raise ValueError('Expected a list of loaded skill names')
    with LOCK:
        REPORTS[agent, session] = (time.time(), list(dict.fromkeys(names)))
        if len(REPORTS) > 128:
            REPORTS.pop(min(REPORTS, key=lambda k: REPORTS[k][0]))


def linked(path):
    if not os.path.lexists(path):
        return False
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 1024)


def safe_parent(home, path):
    while path != home:
        if linked(path) or path == path.parent:
            raise ValueError('Linked parent folder. No changes made.')
        path = path.parent


def roots(home):
    result = {}
    for folder, (name, exe) in KNOWN.items():
        base = home / folder
        if base.is_dir() or (exe and shutil.which(exe)):
            result[name] = base / 'skills'
    for base in [*home.glob('.*'), *(home / '.config').glob('*')]:
        path = base / 'skills'
        if path not in result.values() and path.is_dir():
            result[base.relative_to(home).as_posix().replace('/', ' · ')] = path
    return result


def copy_package(source, dest):
    """Refuse embedded links, including Windows junctions, before descending."""
    for child in source.iterdir():
        target = dest / child.name
        if linked(child):
            raise ValueError('Package contains a nested link. Copy canceled.')
        if child.is_dir():
            target.mkdir()
            copy_package(child, target)
        elif child.is_file():
            shutil.copy2(child, target)
        else:
            raise ValueError('Unsupported package entry')


class Catalog:
    def __init__(self, home, library=None):
        self.home = home
        self.archive = home / '.relay-skill-archive'
        safe_parent(home, self.archive)
        self.roots = roots(home)
        self.items = {}
        self.duplicates = set()
        self.warnings = []
        for agent, root in list(self.roots.items()):
            try:
                safe_parent(home, root)
            except ValueError:
                del self.roots[agent]
                self.warnings.append(f'Skipped linked folder for {agent}')
                continue
            self.scan(agent, root)
        self.scan(BUNDLED, Path(__file__).with_name('skills'))
        if library:
            self.scan(LIBRARY, library)
        if self.archive.exists():
            for place in self.archive.iterdir():
                if linked(place) or not place.is_dir():
                    continue
                for variant in sorted(place.iterdir(), key=lambda p: p.lstat().st_mtime_ns, reverse=True):
                    if variant.name.startswith('.') or linked(variant) or not variant.is_dir():
                        continue
                    for path in variant.iterdir():
                        if not path.name.startswith('.') and not linked(path) and (path / 'SKILL.md').is_file():
                            entry = self.items.setdefault(path.name, {})
                            entry.setdefault('Archived · ' + place.name, path)

    def scan(self, agent, root, depth=0):
        if not root.is_dir():
            return
        try:
            for path in root.iterdir():
                if path.name == '.system' and not linked(path):
                    self.scan(agent, path, depth + 1)
                if path.name.startswith('.'):
                    continue
                if (path / 'SKILL.md').is_file():
                    key = agent + ' (built-in)' if root.name == '.system' else agent
                    group = self.items.setdefault(path.name, {})
                    if key in group:
                        self.warnings.append(f'{agent} / {path.name} (duplicate name)')
                        self.duplicates.add(path.name)
                    else:
                        group[key] = path
                elif linked(path) and not path.exists():
                    self.warnings.append(f'{agent} / {path.name} (broken link)')
                elif depth < 2 and path.is_dir() and not linked(path):
                    self.scan(agent, path, depth + 1)
        except OSError:
            self.warnings.append(f'Could not read {agent}')

    def active(self, item):
        return sorted(a for a in item if a in self.roots)

    def revision(self, item):
        parts = [(a, str(p), p.lstat().st_mtime_ns, (p/'SKILL.md').stat().st_mtime_ns)
                 for a, p in sorted(item.items())]
        return hashlib.sha256(repr(parts).encode()).hexdigest()[:20]

    def view(self):
        now = time.time()
        reports = [dict(agent=a, session=s, loaded=names, at=t)
                   for (a, s), (t, names) in REPORTS.items() if now - t < 300]
        return dict(agents=sorted(self.roots), reports=reports, warnings=self.warnings,
                    skills=[dict(name=name, assigned=self.active(item), sources=list(item),
                                 revision=self.revision(item))
                            for name, item in sorted(self.items.items(), key=lambda pair: pair[0].lower())])

    def change(self, data):
        name, action, agent, source = (data.get(k, '') for k in ('name', 'action', 'agent', 'source'))
        if not all(isinstance(v, str) for v in (name, action, agent, source)):
            raise ValueError('Invalid skill selection')
        item = self.items.get(name)
        if not item or self.revision(item) != data.get('revision'):
            raise ValueError('Skill changed. Refresh and review the assignments.')
        if name in self.duplicates:
            raise ValueError('Resolve duplicate skill folders in this agent first.')
        active = self.active(item)
        if action == 'add' and agent in self.roots and agent not in active and source in item:
            target = self.roots[agent] / name
            self.install(item[source], target)
            return
        if action == 'addAll' and source in item:
            # Every agent's own folder. The shared folder is left out, or agents that read both would see it twice.
            failed = []
            for other in sorted(set(self.roots) - set(active) - {SHARED}):
                try:
                    self.install(item[source], self.roots[other] / name)
                except (OSError, ValueError) as exc:
                    failed.append(f'{other} ({exc})')
            if failed:
                raise ValueError('Added to the other agents, but not to ' + ', '.join(failed))
            return
        if action == 'remove' and agent in active:
            selected = [agent]
        elif action == 'removeAll' and active:
            selected = active
        else:
            raise ValueError('Invalid skill action or agent')
        self.remove(item, selected)

    def install(self, source, target):
        safe_parent(self.home, target.parent)
        if os.path.lexists(target):
            raise ValueError('Destination exists. Nothing overwritten.')
        target.parent.mkdir(parents=True, exist_ok=True)
        self.archive.mkdir(exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=self.archive) as tmp:
            stage = Path(tmp) / 'copy'
            stage.mkdir()
            copy_package(source.resolve(strict=True), stage)
            if os.path.lexists(target):
                raise ValueError('Destination changed')
            stage.rename(target)

    def remove(self, item, selected):
        paths = [item[a] for a in selected]
        paths.sort(key=lambda p: not linked(p))
        # A junction in a different agent may point to a folder being removed.
        # Give it its own copy first. Keep the old link for rollback.
        affected = {p.resolve() for p in paths if not linked(p)}
        keep = [p for group in self.items.values() for a, p in group.items()
                if a in self.roots and p not in paths and linked(p) and p.resolve() in affected]
        affected_sources = {p: p.resolve(strict=True) for p in keep}
        undo = []
        self.archive.mkdir(exist_ok=True, mode=0o700)
        try:
            sources = {p: p.resolve(strict=True) for p in paths if linked(p)}
            for path in keep + paths:
                safe_parent(self.home, path.parent)
                label = next(a for a, root in self.roots.items() if root in path.parents)
                base = self.archive / label / uuid.uuid4().hex
                safe_parent(self.home, base)
                base.mkdir(parents=True)
                saved = base / path.name
                if linked(path):
                    if path in paths:
                        with tempfile.TemporaryDirectory(dir=self.archive) as temp:
                            stage = Path(temp) / 'snapshot'
                            stage.mkdir()
                            copy_package(sources[path], stage)
                            stage.rename(saved)
                    link = base / '.original'
                    path.rename(link)
                    undo.append((link, path))
                    if path in keep:
                        self.install(affected_sources[path], path)
                        undo.append((path, base / '.copy'))
                else:
                    path.rename(saved)
                    undo.append((saved, path))
        except Exception:
            for src, dest in reversed(undo):
                src.rename(dest)
            raise


def handle(data=None, library=None):
    with LOCK:
        library = os.getenv('KINESTRAND_RELAY_SKILL_LIBRARY') or library
        catalog = Catalog(Path.home(), Path(library) if library else None)
        if data is None:
            return catalog.view()
        catalog.change(data)
        return {'ok': True}
