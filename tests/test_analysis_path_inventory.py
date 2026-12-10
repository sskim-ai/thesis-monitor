"""AST coverage and unresolved callbacks are explicit, without importing code."""
import ast

from scripts.analysis_path_inventory import inventory, write_inventory


def put(root, relative, source):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)


def test_all_definitions_import_closure_and_callbacks_are_reported(tmp_path):
    put(tmp_path, 'app/jobs/unified_market_snapshot.py', '''
from app.services.example import run as execute
def main(callback):
    def nested():
        return execute()
    callback()
    return nested()
''')
    put(tmp_path, 'app/jobs/exact_research.py', 'from app.services.example import Worker\n')
    put(tmp_path, 'app/jobs/production_model_worker.py', 'from app.services.example import run\n')
    put(tmp_path, 'scripts/quality_comparison.py', 'import importlib\nimportlib.import_module("app.services.example")\n')
    put(tmp_path, 'app/services/example.py', '''
def run():
    raise RuntimeError('Inventory must never execute application code')
class Worker:
    def accept(self):
        return self.finish()
    def finish(self):
        return run()
''')
    put(tmp_path, 'app/services/unused.py', 'def old_path():\n    return 1\n')
    data = inventory(tmp_path)
    assert data['totals']['parse_errors'] == 0
    assert data['totals']['functions'] == 6
    assert data['totals']['import_closure_functions'] == 5
    files = {row['module']: row for row in data['files']}
    root = files['app.jobs.unified_market_snapshot']
    assert [row['qualname'] for row in root['functions']] == ['main', 'main.nested']
    call = next(call for call in root['calls'] if call['call'] == 'execute')
    assert call['target'] == 'app.services.example.run'
    unresolved = next(call for call in data['unresolved_closure_calls'] if call['call'] == 'callback')
    assert unresolved['resolution'] == 'UNRESOLVED_PARAMETER_OR_CALLBACK'
    assert not files['app.services.unused']['in_entry_import_closure']
    assert 'app.services.example' in data['import_edges']['scripts.quality_comparison']
    write_inventory(data, tmp_path / 'out')
    assert (tmp_path / 'out/ALL_FUNCTIONS.csv').read_text().count('main.nested') >= 1


def test_parse_failure_is_not_silently_counted_complete(tmp_path):
    put(tmp_path, 'app/jobs/unified_market_snapshot.py', 'def broken(:\n')
    data = inventory(tmp_path)
    assert data['totals']['parse_errors'] == 1
    assert data['parse_errors'][0]['path'] == 'app/jobs/unified_market_snapshot.py'
    assert 'app.jobs.unified_market_snapshot' in data['missing_entry_modules']


def test_lambdas_annotations_decorators_and_defaults_keep_all_call_sites(tmp_path):
    source = '''
@decorator()
def typed(value: annotation() = default()) -> result_annotation():
    callback = lambda item=seed(): finish(item)
    return callback(value)
'''
    put(tmp_path, 'app/services/example.py', source)
    row, = inventory(tmp_path)['files']
    assert len(row['calls']) == sum(isinstance(node, ast.Call) for node in ast.walk(ast.parse(source)))
    assert len(row['functions']) == 2
    assert row['functions'][1]['kind'] == 'lambda'
