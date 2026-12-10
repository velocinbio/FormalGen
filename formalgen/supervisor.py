"""Supervise a composition run or a simulation test: restart it, repair workflow code or prompts, or correct a model record."""

import ast
import difflib
import json
from pathlib import Path
import subprocess
import sys

from formalgen.composition import MODEL, ROOT, ask, case_path, digest, result_records, save
from formalgen import verification  # loaded before any edit, so acceptance uses the original checks
from formalgen.simulation import judge

EDITABLE = {'formalgen/composition.py', 'formalgen/prompts.py', 'formalgen/diagram.py', 'formalgen/simulation.py'}
FIXED = {'audit_errors', 'audit_passed', 'evidence_errors', 'align_reviewed_provenance',
         'result_records', 'EXPERT', 'REVIEW', 'evaluate_path', 'judge'}


def load(path):
    return json.loads(path.read_text()) if path.exists() else None


def fixed_parts(code):
    parts = {}
    for node in ast.parse(code).body:
        name = node.targets[0].id if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) else getattr(node, 'name', None)
        if name in FIXED:
            parts[name] = ast.dump(node)
    return parts


def start(papers, goal, study, llm_model):
    """Run in a new process, so repaired code and prompts take effect."""
    code = ('import json,sys; from formalgen import CodexCLI; from formalgen.composition import run; '
            'papers,goal,study,model=json.loads(sys.argv[1]); run(CodexCLI(),papers,goal,study,llm_model=model)')
    process = subprocess.run([sys.executable, '-c', code, json.dumps([papers, goal, study, llm_model])],
                             cwd=ROOT, capture_output=True, text=True)
    return dict(returncode=process.returncode, output=(process.stdout + process.stderr)[-6000:])


def importable():
    """Load the workflow modules in a new process, so an edit that breaks one is seen before the next run."""
    process = subprocess.run([sys.executable, '-c', 'import formalgen.composition, formalgen.diagram, formalgen.simulation'],
                             cwd=ROOT, capture_output=True, text=True)
    return process.returncode == 0, process.stderr[-4000:]


def read(path, study):
    target = (ROOT/path).resolve()
    root = study if target.is_relative_to(study) else ROOT
    if not target.is_relative_to(root) or not target.is_file() or any(p.startswith('.') for p in target.relative_to(root).parts):
        return 'Not available.'
    return target.read_text()[:60000]


def edit(path, old, new):
    if path not in EDITABLE or (ROOT/path).read_text().count(old) != 1:
        return dict(done=False, detail='The path is not editable or old does not occur exactly once.')
    target, before = ROOT/path, (ROOT/path).read_text()
    after = before.replace(old, new)
    try:
        kept = fixed_parts(after) == fixed_parts(before)
    except SyntaxError as error:
        return dict(done=False, detail=str(error))
    if not kept:
        return dict(done=False, detail='The edit changes a fixed gate or the review prompt.')
    target.write_text(after)
    passed, output = importable()
    if not passed:
        target.write_text(before)
    return dict(done=passed, detail=output, diff=''.join(difflib.unified_diff(
        before.splitlines(True), after.splitlines(True), path, path)))


def correct(case, record, value):
    """Save a corrected record. The run then reviews it against the sources and checks it in Lean."""
    if record not in ('reference', 'mathematical_reference', 'candidate'):
        return dict(done=False, detail='Unknown record.')
    progress = load(case/'progress.json') or dict(previous=None, feedback=None)
    before = progress['previous'] if record == 'candidate' else load(case/(record+'.json'))
    if record == 'candidate':
        progress['previous'] = value
    else:
        save(case/(record+'.json'), value)
        progress['feedback'] = None
    if record == 'reference':
        progress['previous'] = None
        save(case/'reference_audit.json', None)
        save(case/'mathematical_reference.json', None)
    save(case/'progress.json', progress)
    text = lambda row: json.dumps(row, indent=1, sort_keys=True, ensure_ascii=False).splitlines(True)
    return dict(done=True, before_sha256=digest(before), after_sha256=digest(value),
                diff=''.join(difflib.unified_diff(text(before), text(value), record, record)))


def revisit(case, agent, report, instruction):
    """Return a tested model to one agent of the compose loop, with the test result as its diagnostics."""
    if agent not in ('reference', 'mathematical_reference', 'composition'):
        return dict(done=False, detail='The agent is reference, mathematical_reference, or composition.')
    result = load(case/'result.json')
    candidate = load(Path(result['folder'])/'candidate.json')
    save(case/'progress.json', dict(previous=candidate, feedback=dict(owner=agent, simulation_test=report, instruction=instruction)))
    save(case/'result.json', result | dict(accepted=False, reason='Returned by the simulation test.'))
    return dict(done=True, agent=agent)


def return_miss(api, case, goal, study, report, llm_model=MODEL, max_actions=40):
    """Ask which agent of the compose loop revisits a model that missed its simulation test. Return a stop reason or None."""
    study, folder = Path(study).resolve(), Path(load(case/'result.json')['folder'])
    state = dict(stage='test_result', goal=goal, report=report, reference=load(case/'reference.json'),
                 mathematical_reference=load(case/'mathematical_reference.json'), candidate=load(folder/'candidate.json'))
    actions = load(study/'supervisor/actions.json') or []
    return advise(api, load(case/'sources.json') or {}, state, study, actions, ['read', 'revisit', 'stop'], llm_model, max_actions, case)


def start_test(output):
    """Run the simulation test in a new process, so repaired code and prompts take effect."""
    code = ('import json,sys; from formalgen import CodexCLI; from formalgen.simulation import test; '
            'options=json.load(open(sys.argv[1])); '
            'test(CodexCLI(), options.pop("candidate"), options.pop("output"), **options)')
    process = subprocess.run([sys.executable, '-c', code, str(output/'input.json')], cwd=ROOT, capture_output=True, text=True)
    return dict(returncode=process.returncode, output=(process.stdout + process.stderr)[-6000:])


def advise(api, sources, state, study, actions, allowed, llm_model, max_actions, case=None):
    """Ask the supervisory agent until it restarts the run or stops it. Return the stop reason, or None for a restart."""
    instructions, files = (ROOT/'formalgen/supervisor.md').read_text(), {}
    while True:
        if len(actions) >= max_actions:
            return f'Stopped after {max_actions} supervisor actions.'
        row = ask(api, sources, 'supervisor', state | dict(actions=actions, files=files, allowed_actions=allowed),
                  instructions, study/'supervisor', llm_model=llm_model, allow_empty_sources=True)
        entry, done = {k: v for k, v in row.items() if k != 'value'}, False
        if row['action'] not in allowed:
            entry['outcome'] = dict(done=False, detail='This action is not available at this stage.')
        elif row['action'] == 'read':
            files[row['path']] = read(row['path'], study)
        elif row['action'] == 'restart':
            done = True
        elif row['action'] == 'edit':
            entry['outcome'] = edit(row['path'], row['old'], row['new'])
            done = entry['outcome']['done']
        elif row['action'] == 'correct':
            entry['outcome'] = correct(case, row['record'], row['value'])
            done = entry['outcome']['done']
        elif row['action'] == 'revisit':
            entry['outcome'] = revisit(case, row['agent'], state['report'], row['reason'])
            done = entry['outcome']['done']
        actions.append(entry)
        save(study/'supervisor/actions.json', actions)
        if row['action'] == 'stop':
            return row['reason']
        if done:
            return None


def supervise(api, papers, goal, study, llm_model=MODEL, max_actions=40):
    """Return the accepted result, or the last result with the reason the supervisor stopped."""
    study = Path(study).resolve()
    papers = [str(Path(p).resolve()) for p in ([papers] if isinstance(papers, (str, Path)) else papers)]
    case, actions = case_path(papers, goal, study, llm_model=llm_model), load(study/'supervisor/actions.json') or []
    while True:
        process = start(papers, goal, str(study), llm_model)
        result = load(case/'result.json')
        if result and result['accepted']:
            result_records(result)
            return result
        state = dict(stage='compose', goal=goal, process=process, result=result, progress=load(case/'progress.json'),
                     reference=load(case/'reference.json'), mathematical_reference=load(case/'mathematical_reference.json'),
                     study_files=sorted(map(str, case.rglob('*.json'))))
        reason = advise(api, load(case/'sources.json') or {}, state, study, actions,
                        ['read', 'restart', 'edit', 'correct', 'stop'], llm_model, max_actions, case)
        if reason:
            return (result or dict(accepted=False)) | dict(reason=reason)


def supervise_test(api, candidate, output, llm_model=MODEL, max_actions=20, **options):
    """Run the simulation test under supervision. The plan, its criteria, and a completed result stay as they are."""
    output = Path(output).resolve()
    save(output/'input.json', dict(candidate=candidate, output=str(output), llm_model=llm_model, **options))
    actions = load(output/'supervisor/actions.json') or []
    while True:
        process = start_test(output)
        report = load(output/'report.json') if process['returncode'] == 0 else None
        if report and report['status'] in ('passed', 'numerical_mismatch'):
            rows = judge(load(output/'plan.json'), load(output/'expected.json'), [m['readouts'] for m in report['meshes']])
            assert all(row['passed'] for row in rows.values()) == (report['status'] == 'passed'), 'Verdict differs from the saved criteria'
        if report and report['status'] != 'test_failed':
            return report
        last = max(output.glob('attempt_*'), default=None)
        state = dict(stage='test', process=process, report=report, plan=load(output/'plan.json'),
                     last_script=(last/'test.py').read_text()[:60000] if last else None,
                     last_log=(last/'run.log').read_text()[-6000:] if last and (last/'run.log').exists() else None,
                     study_files=sorted(str(p) for p in output.rglob('*') if p.is_file())[:200])
        reason = advise(api, {}, state, output, actions, ['read', 'restart', 'edit', 'stop'], llm_model, max_actions)
        if reason:
            return (report or dict(status='test_failed', target_stage='test')) | dict(reason=reason)
