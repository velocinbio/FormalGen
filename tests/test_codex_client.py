import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from formalgen.codex_client import CodexCLI, MODEL
from formalgen.composition import read_pdf, run


class CodexTransport(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.binary = self.root / 'fake-codex'

    def executable(self, body):
        self.binary.write_text('#!' + sys.executable + '\n' + body)
        self.binary.chmod(0o700)
        return str(self.binary)

    def test_local_sources_json_and_cache(self):
        binary = self.executable('''import json,sys
from pathlib import Path
args=sys.argv[1:]
assert args[:1]==['exec'] and args[args.index('--model')+1]=='gpt-6.1-sol'
assert args[args.index('--sandbox')+1]=='read-only'
assert '--ignore-user-config' in args and '--ephemeral' in args
request=json.loads(Path(args[args.index('--cd')+1],'request.json').read_text())
assert request['sources']['primary']['text_file']=='source_001.txt'
assert request['sources']['primary']['source_id']=='primary'
assert 'exact source' in Path(args[args.index('--cd')+1],'source_001.txt').read_text()
assert 'Return only JSON' in sys.stdin.read()
Path(args[args.index('--output-last-message')+1]).write_text(json.dumps({'value':42}))
''')
        source = self.root / 'paper.txt'
        source.write_text('exact source\n')
        sources = {'primary': read_pdf(None, source, 'paper')}
        client = CodexCLI(binary)
        self.assertEqual(MODEL, 'gpt-6.1-sol')
        self.assertEqual(client.generate(sources, 'reference', {}, 'JSON', self.root / 'study'), {'value': 42})
        self.executable('raise SystemExit("cache must avoid another process")\n')
        self.assertEqual(client.generate(sources, 'reference', {}, 'JSON', self.root / 'study'), {'value': 42})
        source.write_text('changed source')
        with self.assertRaisesRegex(ValueError, 'Source file hash changed'):
            client.generate(sources, 'reference', {}, 'JSON', self.root / 'study')

    def test_failure_is_retained_and_not_accepted(self):
        binary = self.executable('raise SystemExit(7)\n')
        with self.assertRaisesRegex(RuntimeError, 'exited 7'):
            CodexCLI(binary).generate({}, 'test', {}, 'JSON', self.root / 'study')
        receipt = json.loads(next((self.root / 'study/calls').glob('*.json')).read_text())
        self.assertEqual(receipt['status'], 'failed')
        self.assertEqual(receipt['returncode'], 7)

    def test_unknown_evidence_source_is_rejected_without_crashing(self):
        source = self.root / 'paper.txt'
        source.write_text('exact source')
        class InvalidSource:
            def generate(self, sources, stage, payload, instructions, out, model):
                assert stage == 'reference', 'Invalid evidence must not reach source review or Lean'
                return dict(mechanism='test', scales=[], relations=[], conditions=[],
                            evidence={'e': dict(basis='printed', source_id='paper', quote='exact source')})
        result = run(InvalidSource(), [source], 'test', self.root / 'study', max_attempts=1)
        self.assertFalse(result['accepted'])
        self.assertEqual(result['mathematics'], 'not_run')
        feedback = json.loads((Path(result['folder']) / 'feedback.json').read_text())
        self.assertIn('quotation is absent from source paper', feedback['evidence_errors'][0])

    def test_timeout_stops_the_process_and_retains_failure(self):
        binary = self.executable('import time\ntime.sleep(30)\n')
        with self.assertRaises(TimeoutError):
            CodexCLI(binary, timeout_s=.2).generate({}, 'test', {}, 'JSON', self.root / 'study')
        receipt = json.loads(next((self.root / 'study/calls').glob('*.json')).read_text())
        self.assertEqual(receipt['status'], 'failed')

    def test_non_object_and_unfinished_calls_are_rejected(self):
        binary = self.executable('''import sys
from pathlib import Path
args=sys.argv[1:]
Path(args[args.index('--output-last-message')+1]).write_text('[]')
''')
        with self.assertRaisesRegex(ValueError, 'JSON object'):
            CodexCLI(binary).generate({}, 'test', {}, 'JSON', self.root / 'study')
        path = next((self.root / 'study/calls').glob('*.json'))
        receipt = json.loads(path.read_text())
        receipt['status'] = 'running'
        path.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(RuntimeError, 'unfinished CLI call'):
            CodexCLI(binary).generate({}, 'test', {}, 'JSON', self.root / 'study')


if __name__ == '__main__':
    unittest.main()
