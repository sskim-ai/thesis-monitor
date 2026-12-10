"""Inventory all app/scripts definitions and conservatively trace analysis paths.

Pure AST inspection: this command never imports application code, opens a Source,
or executes a model/financial request. Import reachability is a static superset;
unresolved callbacks and dynamic imports are reported rather than called proven.
"""
from __future__ import annotations

import argparse
import ast
import builtins
import csv
import gzip
import hashlib
import json
from pathlib import Path


ENTRY_MODULES = (
    'app.jobs.unified_market_snapshot', 'app.jobs.exact_research',
    'scripts.quality_comparison', 'app.jobs.production_model_worker',
)
STAGE_MODULES = {
    'ENTRY_AND_SOURCE': (
        'app.jobs.unified_market_snapshot', 'app.jobs.exact_research',
        'app.services.research_no_send_run', 'app.services.canonical_monitoring_owner',
        'app.services.canonical_monitoring_source', 'app.services.canonical_source_replay',
        'app.services.quality_comparison_origin', 'app.services.quality_comparison_owned_read',
        'app.services.quality_comparison_run', 'scripts.quality_comparison',
    ),
    'MODEL_PLAN_AND_TRANSPORT': (
        'app.services.analysis_topology', 'app.services.model_execution_plan',
        'app.services.analysis_execution_policy', 'app.services.vnext_execution_profile',
        'app.services.production_model_profile', 'app.services.codex_runtime_binding',
        'scripts.prepare_model_policy_v2',
        'app.services.production_monitoring_session', 'app.services.production_runtime_bridge',
        'app.services.integrated_monitoring_session', 'app.services.integrated_runtime',
        'app.services.integrated_readback',
        'app.services.production_model_transport', 'app.jobs.production_model_worker',
        'app.services.model_timeout_retry',
    ),
    'MARKET': ('scripts.m12ds_r4_r4_market',),
    'BUSINESS_CORE': ('app.services.integrated_business_core',),
    'BACKEND_CALCULATION': (
        'app.services.integrated_valuation_policy', 'app.services.valuation_method_owner',
        'app.services.valuation_method_scenarios', 'app.services.canonical_monitoring_input',
        'app.services.canonical_monitoring_domain', 'app.services.entry_structure_comparison',
    ),
    'INVESTMENT_DECISION': (
        'app.services.integrated_investment_decision', 'app.services.new_buyer_input_owner',
        'app.services.integrated_decision_guidance',
        'app.services.new_buyer_request_owner', 'app.services.new_buyer_v2_contract',
        'app.services.new_buyer_v2_policy', 'app.services.new_buyer_compact_output',
    ),
    'VALIDATE_AND_RENDER': (
        'app.services.integrated_render_receipt', 'app.services.production_message_renderer',
        'app.services.production_b2_execution', 'app.services.detailed_stock_message_v2',
        'app.services.monitoring_summary', 'app.services.regular_summary_compact',
        'app.services.regular_summary_presentation', 'app.services.quality_comparison_render',
        'app.services.quality_comparison_report',
    ),
}
CALLBACK_BOUNDARIES = (
    ('Prepared research', 'run_prepared_research / prepared session stage methods',
     'Runtime objects bind stage builders, validators and acceptors; AST import reachability does not prove dispatch.'),
    ('Model transport', 'production_runtime_bridge / production_model_transport / production_model_worker',
     'Bound worker subprocess, approved slot and accepted predecessor hashes require runtime receipts.'),
    ('Domain owner', 'ProductionMonitoringSession / canonical_monitoring_domain',
     'self.domain and stored factory callbacks are dynamic; function inventory retains their unresolved call sites.'),
    ('Source owner', 'canonical_source_replay / quality_comparison_owned_read',
     'Actual owner instance, retained seal membership and file admission remain normal runtime checks.'),
    ('Provider schema', 'new_buyer_request_owner / integrated_investment_decision',
     'The exact schema depends on admitted evidence and backend candidate catalog; static edges alone do not prove it.'),
)


def module_name(path: Path, root: Path) -> str:
    parts = list(path.relative_to(root).with_suffix('').parts)
    if parts[-1] == '__init__':
        parts.pop()
    return '.'.join(parts)


def call_text(node: ast.AST) -> str:
    """Names only; omit argument values and source literals from inventory."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return call_text(node.value) + '.' + node.attr
    if isinstance(node, ast.Call):
        return '<call-result>.' + call_text(node.func)
    if isinstance(node, ast.Subscript):
        return call_text(node.value) + '[<dynamic-key>]'
    if isinstance(node, ast.Lambda):
        return '<lambda>'
    return '<dynamic-expression>'


class InventoryVisitor(ast.NodeVisitor):
    def __init__(self, module, *, is_package=False):
        self.module, self.is_package = module, is_package
        self.scopes = []
        self.classes = []
        self.functions, self.class_definitions, self.imports, self.calls = [], [], [], []
        self.bindings = {}

    def scope(self):
        return '.'.join(self.scopes)

    def visit_FunctionDef(self, node):
        # Defaults/decorators execute in the outer lexical scope.
        for value in (*node.decorator_list, *node.args.defaults,
                      *(v for v in node.args.kw_defaults if v is not None)):
            self.visit(value)
        for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
                         *(a for a in (node.args.vararg, node.args.kwarg) if a)):
            if argument.annotation is not None:
                self.visit(argument.annotation)
        if node.returns is not None:
            self.visit(node.returns)
        for value in getattr(node, 'type_params', ()):
            self.visit(value)
        self.scopes.append(node.name)
        arguments = [a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)]
        arguments += [a.arg for a in (node.args.vararg, node.args.kwarg) if a]
        self.functions.append(dict(qualname=self.scope(), line=node.lineno,
            end_line=node.end_lineno, kind='async_function' if isinstance(node, ast.AsyncFunctionDef) else 'function',
            class_qualname=self.classes[-1] if self.classes else None, arguments=arguments))
        for value in node.body:
            self.visit(value)
        self.scopes.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node):
        for value in (*node.args.defaults, *(v for v in node.args.kw_defaults if v is not None)):
            self.visit(value)
        self.scopes.append(f'<lambda@{node.lineno}:{node.col_offset}>')
        arguments = [a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)]
        arguments += [a.arg for a in (node.args.vararg, node.args.kwarg) if a]
        self.functions.append(dict(qualname=self.scope(), line=node.lineno,
            end_line=node.end_lineno, kind='lambda',
            class_qualname=self.classes[-1] if self.classes else None, arguments=arguments))
        self.visit(node.body)
        self.scopes.pop()

    def visit_ClassDef(self, node):
        for value in (*node.decorator_list, *node.bases, *(k.value for k in node.keywords)):
            self.visit(value)
        for value in getattr(node, 'type_params', ()):
            self.visit(value)
        self.scopes.append(node.name)
        self.classes.append(self.scope())
        self.class_definitions.append(dict(qualname=self.scope(), line=node.lineno,
                                           end_line=node.end_lineno))
        for value in node.body:
            self.visit(value)
        self.classes.pop()
        self.scopes.pop()

    def _import(self, node, module, name, alias):
        self.imports.append(dict(scope=self.scope(), line=node.lineno, module=module,
                                 name=name, alias=alias))
        if alias != '*':
            self.bindings.setdefault(self.scope(), {})[alias] = module + ('.' + name if name else '')

    def visit_Import(self, node):
        for item in node.names:
            # ``import a.b`` binds a; ``import a.b as c`` binds a.b.
            target = item.name if item.asname else item.name.split('.')[0]
            self._import(node, item.name, None, item.asname or item.name.split('.')[0])
            self.bindings[self.scope()][item.asname or item.name.split('.')[0]] = target

    def visit_ImportFrom(self, node):
        module = node.module or ''
        if node.level:
            package = self.module if self.is_package else self.module.rpartition('.')[0]
            parts = package.split('.')
            prefix = parts[:len(parts) - node.level + 1]
            module = '.'.join([*prefix, *([module] if module else [])])
        for item in node.names:
            self._import(node, module, item.name, item.asname or item.name)

    def visit_Call(self, node):
        row = dict(scope=self.scope(), line=node.lineno, call=call_text(node.func))
        if row['call'] in {'__import__', 'importlib.import_module'}:
            row['dynamic_import'] = (node.args[0].value if node.args and isinstance(node.args[0], ast.Constant)
                                     and isinstance(node.args[0].value, str) else None)
        self.calls.append(row)
        self.generic_visit(node)


def _prefixes(scope):
    parts = scope.split('.') if scope else []
    return ['.'.join(parts[:n]) for n in range(len(parts), -1, -1)]


def resolve_calls(record, known_modules, symbols):
    module = record['module']
    functions = {row['qualname']: row for row in record['functions']}
    for call in record['calls']:
        spelling, scope = call['call'], call['scope']
        head, *tail = spelling.split('.')
        function = functions.get(scope) or {}
        candidates = []
        if head in {'self', 'cls'} and function.get('class_qualname') and tail:
            candidates = [module + '.' + function['class_qualname'] + '.' + '.'.join(tail)]
        elif head in function.get('arguments', ()):
            call.update(resolution='UNRESOLVED_PARAMETER_OR_CALLBACK', target=None)
            continue
        else:
            for prefix in _prefixes(scope):
                aliases = record['bindings'].get(prefix, {})
                if head in aliases:
                    candidates.append('.'.join([aliases[head], *tail]))
                    break
                candidates.append('.'.join(filter(None, (module, prefix, spelling))))
        target = next((candidate for candidate in candidates if candidate in symbols), None)
        if target:
            call.update(resolution='STATIC_SYMBOL_CANDIDATE', target=target)
        elif any(candidate in known_modules or candidate.rpartition('.')[0] in known_modules
                 for candidate in candidates):
            call.update(resolution='UNRESOLVED_LOCAL_ATTRIBUTE', target=None,
                        candidate_references=candidates[:3])
        elif head in dir(builtins):
            call.update(resolution='BUILTIN', target='builtins.' + spelling)
        elif any(record['bindings'].get(prefix, {}).get(head) for prefix in _prefixes(scope)):
            call.update(resolution='EXTERNAL_OR_DYNAMIC_IMPORT_ATTRIBUTE', target=None,
                        candidate_references=candidates[:3])
        else:
            call.update(resolution='UNRESOLVED_INSTANCE_OR_DYNAMIC_CALL', target=None)


def inventory(root: Path):
    files, errors = [], []
    for path in sorted(p for base in ('app', 'scripts') for p in (root / base).rglob('*.py')
                       if '__pycache__' not in p.parts):
        raw = path.read_bytes()
        module = module_name(path, root)
        try:
            tree = ast.parse(raw, filename=str(path.relative_to(root)))
        except (SyntaxError, UnicodeError) as error:
            errors.append(dict(path=str(path.relative_to(root)), error=type(error).__name__,
                               line=getattr(error, 'lineno', None), reason=str(error)))
            continue
        visitor = InventoryVisitor(module, is_package=path.name == '__init__.py')
        visitor.visit(tree)
        files.append(dict(path=str(path.relative_to(root)), module=module,
            sha256=hashlib.sha256(raw).hexdigest(), functions=visitor.functions,
            classes=visitor.class_definitions, imports=visitor.imports, calls=visitor.calls,
            bindings=visitor.bindings,
            stage_groups=[name for name, modules in STAGE_MODULES.items() if module in modules]))
    modules = {row['module']: row for row in files}
    symbols = {row['module'] + '.' + symbol['qualname']
               for row in files for symbol in (*row['functions'], *row['classes'])}
    edges = {}
    for row in files:
        resolve_calls(row, modules, symbols)
        targets = set()
        for item in row['imports']:
            for candidate in (item['module'], item['module'] + '.' + (item['name'] or '')):
                if candidate in modules:
                    targets.add(candidate)
        for call in row['calls']:
            if call.get('dynamic_import') in modules:
                targets.add(call['dynamic_import'])
        edges[row['module']] = sorted(targets)
        row.pop('bindings')
    reachable, waiting = set(), list(ENTRY_MODULES)
    while waiting:
        module = waiting.pop()
        if module in reachable or module not in modules:
            continue
        reachable.add(module)
        waiting.extend(edges[module])
    for row in files:
        row['in_entry_import_closure'] = row['module'] in reachable
    unresolved = [dict(path=row['path'], module=row['module'], **call)
        for row in files if row['module'] in reachable for call in row['calls']
        if call['resolution'].startswith(('UNRESOLVED', 'EXTERNAL_OR_DYNAMIC'))]
    return dict(contract='analysis-path-inventory-v1',
        scope='ALL_PYTHON_FUNCTIONS_UNDER_APP_AND_SCRIPTS',
        interpretation='Static import closure is a conservative superset, not a runtime call proof.',
        entry_modules=list(ENTRY_MODULES), missing_entry_modules=sorted(set(ENTRY_MODULES) - modules.keys()),
        stage_modules=STAGE_MODULES, explicit_dynamic_boundaries=CALLBACK_BOUNDARIES,
        totals=dict(files=len(files), functions=sum(len(row['functions']) for row in files),
            calls=sum(len(row['calls']) for row in files), import_closure_modules=len(reachable),
            import_closure_functions=sum(len(row['functions']) for row in files
                                         if row['module'] in reachable),
            unresolved_closure_calls=len(unresolved), parse_errors=len(errors)),
        parse_errors=errors, import_edges=edges, files=files, unresolved_closure_calls=unresolved)


def write_inventory(data, output: Path):
    output.mkdir(parents=True, exist_ok=True)
    # Full call-site detail can exceed Git's single-file size limit. Compression
    # preserves every row; the human-readable CSV remains a compact function list.
    with (output / 'ALL_FUNCTIONS.json.gz').open('wb') as raw:
        with gzip.GzipFile(filename='', fileobj=raw, mode='wb', mtime=0) as stream:
            stream.write((json.dumps(data, ensure_ascii=False, separators=(',', ':')) + '\n').encode())
    with (output / 'ALL_FUNCTIONS.csv').open('w', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(('path', 'module', 'qualname', 'line', 'end_line', 'kind',
                         'in_entry_import_closure', 'stage_groups', 'direct_call_count',
                         'unresolved_call_count', 'file_sha256'))
        for row in data['files']:
            for function in row['functions']:
                calls = [c for c in row['calls'] if c['scope'] == function['qualname']]
                writer.writerow((row['path'], row['module'], function['qualname'], function['line'],
                    function['end_line'], function['kind'], row['in_entry_import_closure'],
                    ';'.join(row['stage_groups']), len(calls),
                    sum(c['target'] is None for c in calls), row['sha256']))
    unresolved = dict(interpretation=data['interpretation'], boundaries=data['explicit_dynamic_boundaries'],
                      calls=data['unresolved_closure_calls'])
    with (output / 'UNRESOLVED_CALLS.json.gz').open('wb') as raw:
        with gzip.GzipFile(filename='', fileobj=raw, mode='wb', mtime=0) as stream:
            stream.write((json.dumps(unresolved, ensure_ascii=False, separators=(',', ':')) + '\n').encode())
    lines = ['# Three-stage analysis function inventory', '', data['interpretation'], '',
        'The JSON.gz and CSV list every parsed function/lambda under `app/` and `scripts/`, including legacy code.',
        'The compressed JSON retains every import and call site without truncation; the CSV lists definitions and call counts.',
        'The closure flag follows all static imports (including conditional/function-local imports).',
        'It does not assert that every reachable function executes in one run.', '',
        '## Counts', '', '```json', json.dumps(data['totals'], indent=2), '```', '',
        '## Stage-to-module mapping', '', '| Stage | Modules |', '|---|---|']
    for stage, modules in data['stage_modules'].items():
        lines.append('| ' + stage + ' | ' + ', '.join('`' + module + '`' for module in modules) + ' |')
    lines += ['', '## Dynamic boundaries requiring runtime evidence', '']
    for name, path, note in data['explicit_dynamic_boundaries']:
        lines.append(f'- **{name}:** `{path}`. {note}')
    lines += ['', '## Parse status', '', 'Complete only when parse_errors is zero and all entry modules exist.',
              'Unknown instance/callback resolution remains listed in `UNRESOLVED_CALLS.json.gz`.', '']
    (output / 'README.md').write_text('\n'.join(lines))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    output = args.output or root / 'docs/architecture/three_stage_function_inventory'
    data = inventory(root)
    write_inventory(data, output)
    print(json.dumps(dict(output=str(output), **data['totals'],
                          missing_entry_modules=data['missing_entry_modules']), ensure_ascii=False))
    return int(bool(data['parse_errors'] or data['missing_entry_modules']))


if __name__ == '__main__':
    raise SystemExit(main())
