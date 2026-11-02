"""Index all recovered R225 commands without equating references with support."""
from __future__ import annotations

import argparse
import ast
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def build_report(root: Path = ROOT) -> dict:
    table = json.loads((root / 'docs/command_ids_rel225_13.json').read_text())
    serializers = json.loads((root / 'docs/client_rel225_13_serializers.json').read_text())
    identity = json.loads((root / 'docs/client_rel225_13_audit.json').read_text())
    references: dict[str, list[dict]] = {}
    for folder in ('protocol', 'services', 'runtime', 'gameplay'):
        for path in sorted((root / folder).rglob('*.py')):
            tree = ast.parse(path.read_text(encoding='utf-8-sig'))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                if not isinstance(node.func, ast.Name) or node.func.id != 'command_id':
                    continue
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    references.setdefault(arg.value.split('::')[-1], []).append({
                        'file': path.relative_to(root).as_posix(), 'line': node.lineno,
                        'requested_name': arg.value,
                    })
    commands = []
    for name, entry in sorted(table.items(), key=lambda pair: pair[1]['id']):
        native = serializers.get(name, {})
        refs = references.get(name.split('::')[-1], [])
        commands.append({
            'name': name, 'id': entry['id'], 'opcode': f"0x{entry['id']:04x}",
            'client_encode': native.get('encode', {}).get('address'),
            'client_decode': native.get('decode', {}).get('address'),
            'server_resolution_sites': refs,
            'status': 'source_reference_only' if refs else 'no_resolution_site_found',
            'wire_layout_verified': False, 'native_session_verified': False,
        })
    names = {name.split('::')[-1] for name in table}
    return {
        'client_sha256': identity['sha256'], 'revision': identity['revision'],
        'limitations': [
            'Resolution sites are AST command_id calls, not proof of dispatch or feature completion.',
            'Numeric opcodes, aliases, imported constants and indirect routing require manual tracing.',
            'Serializer addresses identify static evidence; field schemas need independent review.',
            'Verification flags remain false until per-command evidence is recorded.',
        ],
        'summary': dict(Counter(c['status'] for c in commands)),
        'commands': commands,
        'absent_in_client': {name: refs for name, refs in sorted(references.items()) if name not in names},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'docs/rel225_command_coverage.json')
    args = parser.parse_args()
    report = build_report()
    args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report['summary']))
    print(args.output)


if __name__ == '__main__':
    main()
