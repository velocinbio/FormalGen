"""Derive and verify a composition from source PDFs, saving each model call."""

from pathlib import Path
from functools import lru_cache
import hashlib
import json
import re
import subprocess

from formalgen.prompts import EXPERT
from formalgen.codex_client import MODEL


ROOT = Path(__file__).resolve().parents[1]


def save(path, record):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False, default=str) + "\n")


def digest(value):
    if not isinstance(value, (str, bytes)):
        value = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    if isinstance(value, str):
        value = value.encode()
    return hashlib.sha256(value).hexdigest()


@lru_cache(maxsize=256)
def _map_function(assignments, inputs):
    import sympy as sp
    names = {k: sp.Symbol(k) for k in inputs}
    return sp.lambdify(list(names.values()), [sp.sympify(v, locals=names) for _, v in assignments], 'numpy')


def evaluate_path(candidate, parameters, inputs):
    """Evaluate the stored static maps in their declared order."""
    state = dict(inputs)
    maps = {m['name']: m for m in candidate['maps']}
    for name in candidate['path']:
        point = parameters | state
        assignments = maps[name]['assignments']
        values = _map_function(tuple(assignments.items()), tuple(point))(*point.values())
        state = {k: float(v) for k, v in zip(assignments, values)}
    return state


def evaluate_reference(reference, parameters, inputs):
    """Evaluate the independently frozen terminal expressions."""
    point = parameters | inputs
    outputs = reference['outputs']
    values = _map_function(tuple(outputs.items()), tuple(point))(*point.values())
    return {k: float(v) for k, v in zip(outputs, values)}


def case_path(pdf, goal, study, llm_model=MODEL, required_representation=None):
    """Identify a scientific case by its goal and complete input PDFs."""
    pdfs = [Path(pdf)] if isinstance(pdf, (str, Path)) else list(map(Path, pdf))
    hashes = [digest(path.read_bytes()) for path in pdfs]
    fingerprint = hashes[0] if len(hashes) == 1 else digest(hashes)
    identity = dict(goal=goal, pdf=fingerprint, llm_model=llm_model,
                    required_representation=required_representation)
    return Path(study)/'runs'/digest(identity)[:12]


def pdf_text(pdf):
    """Extract local PDF or UTF-8 reading text and label its source pages."""
    if Path(pdf).suffix.lower() in (".txt", ".md"):
        raw = Path(pdf).read_text(encoding="utf-8")
    else:
        raw = subprocess.run(
            ["pdftotext", "-layout", str(Path(pdf).resolve()), "-"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    pages = raw.rstrip("\f").split("\f")
    return "\n\n".join(f"SOURCE PAGE {i}\n{page}" for i, page in enumerate(pages, 1))


def read_pdf(api, path, paper_id):
    """Retain local source bytes and their exact quotation index; never upload."""
    path = Path(path).resolve()
    text = pdf_text(path)
    return {
        "paper_id": paper_id,
        "pdf_path": str(path),
        "excerpt": text,
        "pdf_sha256": digest(path.read_bytes()),
        "text_sha256": digest(text),
    }


def ask(api, sources, stage, payload, instructions, out, llm_model=MODEL,
        allow_empty_sources=False):
    """Run a local Codex CLI stage, retaining its input, result and event log."""
    from formalgen.codex_client import CodexCLI
    if not sources and not allow_empty_sources:
        raise ValueError("At least one source is required for a composition request")
    client = api if api is not None else CodexCLI()
    return client.generate(sources, stage, payload, EXPERT + "\n\n" + instructions,
                           out, model=llm_model)


def evidence_errors(reference, sources):
    """Check that quotations occur in the PDFs and referenced evidence identifiers exist."""
    errors = []
    evidence = reference['evidence']
    for key, row in evidence.items():
        if row['basis'] != 'printed' and row['source_id'] is None:
            if row['quote']:
                errors.append(f'{key}: an unattributed inference has a quotation')
        else:
            source = sources.get(row['source_id'])
            quote = row['quote'].strip()
            if not source or not quote or not re.search(r'\s+'.join(map(re.escape, quote.split())), source['excerpt']):
                errors.append(f'{key}: quotation is absent from source {row["source_id"]}; copy one contiguous span from the quotation index')
        required = ('law', 'assumptions', 'applicability')
        if row['basis'] in ('derived', 'standard_law'):
            required += ('derivation',)
        if row['basis'] != 'printed' and not all(row[k] for k in required):
            errors.append(f'{key}: {row["basis"]} evidence needs {", ".join(required)}')
    for section in ('relations', 'scales', 'conditions'):
        rows = reference[section]
        if len({r['id'] for r in rows}) != len(rows):
            errors.append(f'{section}: repeated identifiers')
        for row in rows:
            if not row['evidence'] or not set(row['evidence']) <= evidence.keys():
                errors.append(f'{row["id"]}: link existing evidence identifiers')
    return errors


def audit_errors(audit, reference):
    expected = {'relation_checks': [r['id'] for r in reference['relations']],
                'evidence_checks': list(reference['evidence']),
                'scale_checks': [r['id'] for r in reference['scales']],
                'condition_checks': [r['id'] for r in reference['conditions']]}
    errors = [f'{section}: review each supplied identifier exactly once' for section, ids in expected.items()
              if sorted(r['id'] for r in audit[section]) != sorted(ids)]
    for row in audit['evidence_checks']:
        source = row['observed_source_id']
        if not isinstance(source, (str, type(None))):
            errors.append(f'{row["id"]}: observed_source_id is one quotation-source ID or null; explain all derivation premises in reason')
        elif source is not None and not reference['evidence'].get(row['id'], {}).get('quote'):
            errors.append(f'{row["id"]}: no quoted span is supplied, so its quotation-source ID is null; retain premise sources in reason')
    return errors


def audit_passed(audit, reference, representation=None):
    return (bool(reference['relations'] and reference['scales'] and reference['evidence'])
            and not audit_errors(audit, reference) and not audit['issues']
            and all(audit[k] for k in ('accepted', 'complete', 'categorical_valid'))
            and (representation is None or audit['representation'] == representation)
            and all(r['supported'] for r in audit['relation_checks'] + audit['evidence_checks'])
            and all(r['covered'] for r in audit['scale_checks'])
            and all(r['justified'] for r in audit['condition_checks'])
            and all((r['observed_basis'], r['observed_source_id']) ==
                    (reference['evidence'][r['id']]['basis'], reference['evidence'][r['id']]['source_id'])
                    for r in audit['evidence_checks'])
            and not any(g['blocking'] for g in reference['gaps']))


def align_reviewed_provenance(reference, audit, sources):
    """Adopt an accepted reviewer's provenance without changing scientific content."""
    if not audit['accepted'] or audit_errors(audit, reference):
        return None, []
    corrected = reference | {'evidence': {key: dict(row) for key, row in reference['evidence'].items()}}
    changes = []
    for row in audit['evidence_checks']:
        item = corrected['evidence'][row['id']]
        observed = {'basis': row['observed_basis'], 'source_id': row['observed_source_id']}
        if row['supported'] and any(item[key] != value for key, value in observed.items()):
            changes.append({'id': row['id'],
                            'original': {key: item[key] for key in observed},
                            'observed': observed})
            item.update(observed)
    if not changes or evidence_errors(corrected, sources) or not audit_passed(audit, corrected):
        return None, []
    return corrected, changes


def proof_diagnostic(receipt):
    """Include compiler errors in repair prompts and save the full compiler log."""
    output = receipt.get('stdout','')
    chunks = re.split(r'(?m)(?=^.*?\.lean:\d+:\d+: (?:error|warning):)',output)
    errors = [chunk[:3000] for chunk in chunks if ': error:' in chunk.split('\n',1)[0]]
    stderr = receipt.get('stderr','').split('interpreter stacktrace:',1)[0]
    return '\n\n'.join(errors[:8] or [output[:24000]]) + '\n' + stderr[:4000]


def repair_proof_failure(api, candidate, reference, source, verification, folder, study,
                          llm_model=MODEL):
    """Revise proofs until they compile or the same proof and errors recur."""
    from formalgen import prompts

    from formalgen.verification import repair_proof as repair
    failed = [row for row in verification['obligations'] if row['status'] != 'passed']
    if [row['kind'] for row in failed] != ['Lean'] or not verification.get('receipts',{}).get('lean',{}).get('unproved_theorems'):
        return verification
    certificate = Path(verification['receipts']['lean']['file']).read_text()
    payload = dict(lean_certificate=certificate, diagnostic=proof_diagnostic(verification['receipts']['lean']),
                   failed_theorems=verification['receipts']['lean']['unproved_theorems'])
    seen, attempt = set(), 0
    while True:
        attempt += 1
        response = ask(api, {}, 'lean_proof', payload, prompts.LEAN_PROOF, study,
            llm_model=llm_model, allow_empty_sources=True)
        out = Path(folder)/'proof'/f'repair_{attempt:02d}'
        repaired = repair(candidate, reference, source, verification, response, out)
        if repaired['status'] == 'passed':
            return repaired
        verification = repaired
        compiler = repaired['receipts']['lean']
        payload['lean_certificate'] = Path(compiler['file']).read_text()
        payload['failed_theorems'] = compiler['unproved_theorems']
        state = (digest(payload['lean_certificate']), tuple(payload['failed_theorems']))
        if state in seen or not payload['failed_theorems']:
            return repaired
        seen.add(state)
        payload.update(previous_response=response, diagnostic=[error[:4000] for error in repaired['errors'][:1]],
                       previous_compiler_diagnostic=proof_diagnostic(compiler))



def run(api, pdf, goal, study, max_attempts=None, llm_model=MODEL,
        required_representation=None, saved_result=None):
    """Construct a composition from the source PDFs and save each proposal and review."""
    from formalgen import prompts
    from formalgen.verification import SCHEMA, verify, accepted as accept_mathematics
    study = Path(study)
    pdfs = [Path(pdf)] if isinstance(pdf, (str, Path)) else list(map(Path, pdf))
    case = case_path(pdfs, goal, study, llm_model=llm_model,
                     required_representation=required_representation)
    case.mkdir(parents=True, exist_ok=True)
    load = lambda name: json.loads((case/(name+'.json')).read_text()) if (case/(name+'.json')).exists() else None
    if saved_result is not None and load('sources') is None:
        original = json.loads(Path(saved_result).read_text())
        origin = Path(original['folder'])
        records = {name: json.loads((origin/(name+'.json')).read_text()) for name in
                   ('candidate', 'reference', 'mathematical_reference', 'sources', 'audit')}
        prior = json.loads((origin/'verification.json').read_text()) if original.get('accepted') else {}
        if (original.get('accepted') and prior.get('schema') == SCHEMA
                and prior.get('engine') == 'Lean 4 plus mathlib only' and prior.get('categorical')):
            result_records(original)
            records['verification'] = prior
        assert {p.resolve() for p in pdfs} == {Path(s['pdf_path']).resolve() for s in records['sources'].values()}, 'Saved composition uses different PDFs'
        for name in ('reference', 'mathematical_reference', 'sources'):
            save(case/(name+'.json'), records[name])
        reviewed = all(records['audit'].get(name+'_sha256') == digest(records[name])
                       for name in ('candidate', 'reference', 'mathematical_reference', 'sources'))
        save(case/'reference_audit.json', dict(records['audit']) if reviewed else None)
        save(case/'seed.json', dict(origin=str(Path(saved_result).resolve()), **records))
    seed = load('seed')
    inputs = [dict(pdf=str(path.resolve()), pdf_sha256=digest(path.read_bytes())) for path in pdfs]
    save(case/'input.json', dict(goal=goal, llm_model=llm_model,
         required_representation=required_representation,
         **(inputs[0] if len(inputs) == 1 else dict(pdfs=inputs))))
    sources = load('sources') or {
        ('primary' if i == 0 else f'source_{i+1}'): read_pdf(api, path, path.stem)
        for i, path in enumerate(pdfs)}
    save(case/'sources.json', sources)
    reference, reference_audit, mathematical = load('reference'), load('reference_audit'), load('mathematical_reference')
    attempts = sorted(case.glob('attempt_*'))
    latest = lambda name: next((json.loads((p/(name+'.json')).read_text()) for p in reversed(attempts)
                               if (p/(name+'.json')).is_file()), None)
    progress = load('progress')
    previous = progress['previous'] if progress else latest('candidate')
    feedback = progress['feedback'] if progress else latest('feedback')
    last_failure, stalls = None, []
    attempt = len(attempts) - bool(attempts and not (attempts[-1]/'verification.json').is_file())
    saved = load('result')
    if saved and saved['accepted']:
        checked = json.loads((Path(saved['folder'])/'verification.json').read_text())
        if (checked.get('schema') == SCHEMA
                and checked.get('engine') == 'Lean 4 plus mathlib only' and checked.get('categorical')):
            result_records(saved)
            return saved
    def model(stage, data, prompt):
        save(case/'progress.json', dict(previous=previous, feedback=feedback))
        return ask(api, sources, stage, dict(goal=goal, **data), prompt, study, llm_model=llm_model)
    def rounds():
        # One line per earlier composition round, rebuilt from the saved attempts, so a long repair loop recalls what failed.
        rows, before = [], {}
        for folder in sorted(case.glob('attempt_*')):
            if (folder/'candidate.json').is_file() and (folder/'verification.json').is_file():
                maps = {m['name']: m.get('assignments', (m.get('alpha', {}) | m.get('alpha_env', {})))
                        for m in json.loads((folder/'candidate.json').read_text())['maps']}
                checked = json.loads((folder/'verification.json').read_text())
                rows.append(dict(attempt=int(folder.name[-2:]), changed_maps=sorted(k for k in maps if maps[k] != before.get(k)),
                                 failed=[f"{o['kind']} {o['subject']}: {str(o.get('detail', ''))[:400]}" for o in checked.get('obligations', [])
                                         if o['status'] == 'failed'][:8], errors=[e[:400] for e in checked.get('errors', [])][:3]))
                before = maps
        return rows[-12:]
    def review(candidate):
        data = dict(reference=reference, composition=candidate, mathematical_reference=mathematical)
        audit = reference_audit if candidate is None else None
        if candidate is not None and seed and all(seed['audit'].get(name+'_sha256') == digest(value)
                for name,value in [('candidate',candidate),('reference',reference),
                                   ('mathematical_reference',comparison),('sources',sources)]):
            audit = dict(seed['audit'])
        audit = audit or model('reference_review' if candidate is None else 'composition_review', data, prompts.REVIEW)
        if candidate is None:
            save(case/'reference_audit.json', audit)
        errors = audit_errors(audit, reference)
        if errors:
            audit = model('review_format', data | dict(previous=audit, format_errors=errors), prompts.REVIEW)
        corrected, changes = align_reviewed_provenance(reference, audit, sources)
        if corrected is not None:
            audit['reviewed_reference_sha256'] = digest(reference)
            audit['provenance_alignment'] = changes
            reference.update(corrected)
            save(case/'reference.json', reference)
        audit['stage'] = 'reference' if candidate is None else 'composition'
        return audit
    while True:
        attempt += 1
        folder = case/f'attempt_{attempt:02d}'
        folder.mkdir(exist_ok=True)
        repairing_reference = bool(feedback and feedback.get('owner') == 'reference')
        if reference is None or repairing_reference:
            reference = model('reference', dict(previous=reference, diagnostics=feedback), prompts.REFERENCE)
            reference_audit, mathematical, previous = None, None, None
            if repairing_reference:
                feedback = None
            save(case/'reference.json', reference)
            save(case/'reference_audit.json', None)
            save(case/'mathematical_reference.json', None)
            save(case/'progress.json', dict(previous=previous, feedback=feedback))
        alignments = []
        for key, row in reference['evidence'].items():
            if row['source_id'] not in sources or not row['quote']:
                continue
            text = ' '.join(sources[row['source_id']]['excerpt'].split())
            if ' '.join(row['quote'].split()) in text:
                continue
            words = row['quote'].split()
            spans = (' '.join(words[i:i+n]).strip(' ,.;:’\'"')
                     for n in range(len(words), 7, -1) for i in range(len(words)-n+1))
            quote = next((span for span in spans if text.count(span) == 1), None)
            if quote:
                alignments.append(dict(evidence=key, original=row['quote'], contiguous_quote=quote))
                row['quote'] = quote
        if alignments:
            save(folder/'quote_alignment.json', alignments)
            save(case/'reference.json', reference)
            reference_audit = None
            save(case/'reference_audit.json', None)
        errors = evidence_errors(reference, sources)
        bad_links = {(section, row['id']) for section in ('relations', 'scales', 'conditions')
                     for row in reference[section]
                     if not row['evidence'] or not set(row['evidence']) <= reference['evidence'].keys()}
        if bad_links:
            repair = model('evidence_links', dict(reference=reference, diagnostics=sorted(bad_links)), prompts.REFERENCE_LINKS)
            save(folder/'evidence_link_repair.json', repair)
            for fix in repair['repairs']:
                assert (fix['section'], fix['id']) in bad_links and set(fix['evidence']) <= reference['evidence'].keys()
                row = next(r for r in reference[fix['section']] if r['id'] == fix['id'])
                row['evidence'] = fix['evidence']
            reference_audit = None
            save(case/'reference.json', reference)
            save(case/'reference_audit.json', None)
            errors = evidence_errors(reference, sources)
        if errors:
            audit = dict(accepted=False, issues=[], local_evidence_errors=errors)
        else:
            reference_audit = review(None)
            save(case/'reference_audit.json', reference_audit)
            audit = reference_audit
        checked, candidate, accepted = {'status': 'not_run', 'errors': []}, None, False
        route_mismatch = False
        if not errors and audit_passed(reference_audit, reference):
            route_mismatch = (required_representation is not None
                              and reference_audit['representation'] != required_representation)
            if route_mismatch:
                checked = {
                    'status': 'unsupported',
                    'errors': [f"The accepted source model uses {reference_audit['representation']}; "
                               f"this run requires {required_representation}."],
                    'obligations': [],
                }
            elif reference_audit['representation'] in ('static_maps', 'continuous_chain'):
                representation = reference_audit['representation']
                static = representation == 'static_maps'
                repairing_mathematical = bool(feedback and feedback.get('owner') == 'mathematical_reference')
                if mathematical is None or repairing_mathematical:
                    mathematical = model('mathematical_reference',
                        dict(reference=reference, previous=mathematical, diagnostics=feedback),
                        prompts.STATIC_REFERENCE if static else prompts.DYNAMIC_REFERENCE)
                    if repairing_mathematical:
                        feedback = None
                    save(case/'progress.json', dict(previous=previous, feedback=feedback))
                save(case/'mathematical_reference.json', mathematical)
                # Terminal expressions stay hidden until the proposal has been frozen.
                frozen = {k: v for k, v in mathematical.items() if k not in ('outputs', 'endpoint')}
                history = rounds()
                proposal = seed['candidate'] if seed and attempt == 1 else model('composition', dict(reference=reference, interfaces=frozen, previous=previous, diagnostics=feedback)
                                 | (dict(history=history) if history else {}),
                                 prompts.STATIC_COMPOSE if static else prompts.COMPOSE)
                candidate = proposal | {k: mathematical[k] for k in
                    (('objects', 'params', 'conditions') if static else ('objects',))}
                comparison = mathematical | (dict(path=proposal['path']) if static else {})
                save(folder/'mathematical_reference.json', comparison)
                proof_source = {'sources': sources, 'physical_reference': reference}
                prior = seed.get('verification') if seed and attempt == 1 else None
                if prior and not all(prior[name+'_sha256'] == digest(value) for name,value in
                        [('candidate',candidate),('reference',comparison),('source',proof_source)]):
                    prior = None
                checked = verify(candidate, comparison, proof_source, representation, folder/'proof',previous=prior)
                if checked['status'] == 'failed':
                    checked = repair_proof_failure(api, candidate, comparison, proof_source, checked,
                        folder, study, llm_model=llm_model)
            else:
                checked['errors'] = ['The physical reference requires a representation not yet supported by this verifier.']
            if candidate is not None:
                save(folder/'candidate.json', candidate)
                known = {o['name'] for o in candidate['objects']} | {m['name'] for m in candidate['maps']}
                if reference_audit['representation'] == 'continuous_chain':
                    known |= {'object.'+o['name'] for o in candidate['objects']}
                    known |= {f"{kind}.{o['name']}.{name}" for o in candidate['objects']
                              for kind, fields in [('rate', o['state']), ('output', o['outputs'])] for name in fields}
                    known |= {'map.'+m['name'] for m in candidate['maps']}
                    known |= {'route.'+r['name'] for r in candidate.get('routes', [])}
                coverage = candidate['coverage']
                missing = [r['id'] for r in reference['relations'] if not coverage.get(r['id']) or not set(coverage[r['id']]) <= known]
                physical = candidate['physical_diagram']
                components = {p['id'] for p in physical['components']}
                scales = {s for p in physical['components'] for s in p['scale_ids']}
                relations = {r for p in physical['components'] + physical['connections'] for r in p['relation_ids']}
                diagram_errors = ([r['id'] for r in reference['scales'] if r['id'] not in scales]
                                  + [r['id'] for r in reference['relations'] if r['id'] not in relations]
                                  + [str(p) for p in physical['connections'] if p['source'] not in components or p['target'] not in components])
                missing += sorted(set(coverage) - {r['id'] for r in reference['relations']})
                missing_evidence = sorted({k for m in candidate['maps'] for k in m['evidence']} - reference['evidence'].keys())
                gaps = [g for g in candidate['gaps'] + (mathematical or {}).get('gaps', []) if g['kind'] == 'required_relation']
                if mathematical:
                    physical_ids = {r['id'] for r in reference['relations']}
                    math_coverage = mathematical['physical_relation_coverage']
                    object_names = {o['name'] for o in mathematical['objects']}
                    if set(math_coverage) != physical_ids or any(not ids or not set(ids) <= object_names for ids in math_coverage.values()):
                        gaps.append(dict(subject='mathematical_reference', kind='required_relation', reason='Every physical relation needs an existing mathematical interface.'))
                if missing or missing_evidence or gaps or diagram_errors:
                    checked['status'] = 'failed'
                    checked['errors'] += [f'Missing physical relation coverage: {missing}', f'Physical diagram coverage: {diagram_errors}', f'Unknown evidence IDs: {missing_evidence}', f'Required gaps: {gaps}']
                if checked['status'] == 'passed':
                    accept_mathematics(checked, candidate, comparison, proof_source)
                    reviewed_hash = digest(reference)
                    audit = review(candidate)
                    accepted = audit_passed(audit, reference, reference_audit['representation'])
                    if accepted and digest(reference) != reviewed_hash:
                        checked = verify(candidate, comparison, dict(sources=sources, physical_reference=reference),
                                         representation, folder/'proof_reviewed')
                        accepted = checked['status'] == 'passed'
                    audit['candidate_sha256'] = digest(candidate)
                    audit['reference_sha256'] = digest(reference)
                    audit['mathematical_reference_sha256'] = digest(comparison)
                    audit['sources_sha256'] = digest(sources)
                previous = candidate
        save(folder/'reference.json', reference)
        save(folder/'sources.json', sources)
        save(folder/'audit.json', audit)
        save(folder/'verification.json', checked)
        result = dict(accepted=accepted, goal=goal, representation=reference_audit.get('representation') if reference_audit else None,
                      required_representation=required_representation, llm_model=llm_model,
                      mathematics=checked['status'], source_review=audit.get('stage') == 'composition' and accepted, folder=str(folder.resolve()),
                      study=str(study.resolve()), attempt=attempt, mechanism=reference['mechanism'],
                      construction=f'Shared {llm_model} PDF composition and repair workflow', execution_mode='shared_pipeline')
        save(case/'result.json', result); save(study/'result.json', result)
        print('Attempt', attempt, '| mathematics', checked['status'], '| full acceptance', accepted, flush=True)
        if route_mismatch:
            result['reason'] = checked['errors'][0]
            save(case/'result.json', result); save(study/'result.json', result)
            return result
        if candidate is not None and not diagram_errors and checked['status'] == 'passed':
            render_result(result)
        if accepted:
            return result
        owner = 'reference' if errors or not reference_audit or not audit_passed(reference_audit, reference) or any(r['repair_owner'] in ('reference', 'representation') for r in audit.get('issues', [])) else 'composition'
        if audit.get('stage') == 'composition' and audit['representation'] != reference_audit['representation']:
            owner = 'reference'
        if any((r['observed_basis'], r['observed_source_id']) !=
               (reference['evidence'][r['id']]['basis'], reference['evidence'][r['id']]['source_id'])
               for r in audit.get('evidence_checks', [])):
            owner = 'reference'
        if owner == 'composition' and mathematical and (any(g['kind'] == 'required_relation' for g in mathematical['gaps'])
                or any(r['kind'] in ('frozen_contract', 'domain', 'domain_nonempty') and r['status'] != 'passed'
                       for r in checked.get('obligations', []))
                or any(g['subject'] == 'mathematical_reference' for g in gaps)
                or any(r['repair_owner'] == 'mathematical_reference' or r['subject'] == 'mathematical_reference'
                       for r in audit.get('issues', []))):
            owner = 'mathematical_reference'
        diagnostics = dict(status=checked['status'], failed_theorems=checked.get('certificate',{}).get('unproved_theorems',[]), errors=[e[:4000] for e in checked['errors'][:3]],
                           failed_obligations=[{k:v for k,v in row.items() if k != 'detail'} | dict(detail=str(row.get('detail', ''))[:4000])
                                               for row in checked.get('obligations', []) if row['status'] != 'passed'])
        feedback = dict(owner=owner, evidence_errors=errors, source_review=audit, mathematics=diagnostics,
                        required_gaps=gaps if candidate is not None else [])
        save(folder/'feedback.json', feedback)
        save(case/'progress.json', dict(previous=previous, feedback=feedback))
        failure = digest(dict(reference=reference, candidate=candidate, evidence_errors=errors,
                              issues=audit.get('issues'), errors=checked.get('errors')))
        if failure == last_failure or reference_audit and reference_audit.get('representation') == 'unsupported':
            result['reason'] = 'No new supported completion or representation is available for the remaining obligations.'
            save(case/'result.json', result); save(study/'result.json', result)
            return result
        last_failure = failure
        # An unbounded repair loop stops when the same checks fail in three consecutive rounds.
        if candidate is not None:
            stalls.append(sorted((o['kind'], o['subject']) for o in checked.get('obligations', []) if o['status'] == 'failed')
                          + [('theorem',name) for name in checked.get('certificate',{}).get('unproved_theorems',[])])
        if len(stalls) >= 3 and stalls[-1] and stalls[-1] == stalls[-2] == stalls[-3]:
            result['reason'] = 'No progress: the same checks failed in three consecutive rounds.'
            save(case/'result.json', result); save(study/'result.json', result)
            return result
        if max_attempts and attempt >= max_attempts:
            result['reason'] = f'Stopped after {attempt} attempts.'
            save(case/'result.json', result); save(study/'result.json', result)
            return result


def native_diagram(record, sources, evidence):
    """Return the existing Genome, its coverage, its Lift and source record."""
    from formalgen.interpret import interpret
    chunks, offsets, cursor = [], {}, 0
    for key, source in sources.items():
        heading = f'PDF SOURCE {key}\n'
        offsets[key] = cursor + len(heading)
        chunks.append(heading + source['text'] + '\n\n')
        cursor += len(chunks[-1])
    text = ''.join(chunks)
    spans, unresolved = {}, []
    for key, item in evidence.items():
        if item['basis'] != 'printed' and item['source_id'] is None and not item['quote']:
            spans[key] = None
            continue
        source = sources[item['source_id']]
        match = re.search(r'\s+'.join(map(re.escape, item['quote'].split())), source['text']) if item['quote'].strip() else None
        if match is None:
            unresolved.append(dict(subject=key, reason='Quoted evidence is absent from its PDF text'))
            spans[key] = None
        else:
            spans[key] = dict(doi_or_url=item['source_id'], char_start=offsets[item['source_id']]+match.start(),
                              char_end=offsets[item['source_id']]+match.end())
    def span(row):
        return next((spans[key] for key in row.get('evidence', []) if spans[key] is not None), None)
    objects, declared = [], set()
    for obj in record['objects']:
        name = obj['name']
        declared.add('object.'+name)
        declared.update(f'rate.{name}.{k}' for k in obj['state'])
        declared.update(f'output.{name}.{k}' for k in obj['outputs'])
        objects.append(dict(name=name, scale=obj['scale'], template='explicit_ode',
            state=[dict(symbol=k, unit=v['unit'], rate=v['rate'], source_symbol=k, source_span=span(v))
                   for k, v in obj['state'].items()],
            env=[dict(symbol=k, unit=v['unit']) for k, v in obj['inputs'].items()],
            params=[dict(symbol=k, source_symbol=k, unit=v['unit'], value=v.get('value'),
                bounds=v.get('bounds', []), sign=v.get('sign', 'any'), source_span=span(v),
                status='symbolic' if v.get('value') is None else 'paper_value') for k, v in obj['params'].items()],
            bounds=obj.get('domains', {}), domains=[], quantity_roles=[], functions=[], reduction=None,
            field_equations=[], initial=None, step=None, horizon_s=None, experiment_basis='', reason='',
            readout=[dict(symbol=k, expression=v['expression'], source_symbol=k, source_span=span(v))
                     for k, v in obj['outputs'].items()],
            readout_units=[dict(symbol=k, unit=v['unit']) for k, v in obj['outputs'].items()],
            source_relation=obj.get('reason', '')))
    maps = [dict(src=m['src'], dst=m['dst'], alpha=m['alpha'], alpha_env=m['alpha_env'],
                 span=span(m), target_field_declared=True, reason=m.get('reason', ''),
                 source_relation=m.get('reason', '')) for m in record['maps']]
    positions = {o['name']: i for i, o in enumerate(objects)}
    assert len(positions) == len(objects), 'Every object needs a distinct name'
    indices = {m['name']: i for i, m in enumerate(record['maps'])}
    assert len(indices) == len(record['maps']), 'Every map needs a distinct name'
    routes = [dict(start=positions[r['start']], end=positions[r['end']], path=[indices[k] for k in r['path']],
                   source_span=span(r), source_relation=r.get('reason', '')) for r in record.get('routes', [])]
    declared.update('map.'+m['name'] for m in record['maps'])
    declared.update('route.'+r['name'] for r in record.get('routes', []))
    unresolved += [dict(subject=key, reason='Required named relation is absent from the proposed diagram')
                   for key in record.get('required', []) if key not in declared]
    gaps = record.get('gaps', [])
    lift = dict(objects=objects, morphisms=maps, routes=routes, behavior=[], gaps=gaps,
                assumptions=[dict(statement=a['statement'], source_span=span(a)) for a in record.get('assumptions', [])])
    genome, interpretation = interpret(lift)
    for obj in genome.objects:
        obj.provenance['parameter_conditions'] = record.get('parameter_conditions', [])
    interpretation['unresolved'] += unresolved + [g for g in gaps if g['kind'] in ('required_relation', 'unclassified')]
    interpretation['source_gaps'] = [g for g in gaps if g['kind'] != 'numerical_condition']
    interpretation['numerical_conditions'] = [g for g in gaps if g['kind'] == 'numerical_condition']
    # The original scientific record keeps its provenance and names.
    interpretation['canonical_relations'] = sorted(declared)
    interpretation['required_relations'] = record.get('required', [])
    source = dict(paper_id='PDF evidence bundle', text=text, text_sha256=hashlib.sha256(text.encode()).hexdigest(),
                  paper_hashes={k: hashlib.sha256(v['text'].encode()).hexdigest() for k, v in sources.items()})
    return genome, interpretation, lift, dict(source=source, lift=dict(composition=record, evidence=evidence))


def result_records(result):
    """Load the candidate and references, then check the saved verification result."""
    folder = Path(result['folder'])
    load = lambda name: json.loads((folder/(name+'.json')).read_text())
    candidate = load('candidate') if (folder/'candidate.json').exists() else None
    reference, audit, verification = [load(k) for k in ('reference', 'audit', 'verification')]
    bound = audit.get('candidate_sha256') == digest(candidate) and audit.get('reference_sha256') == digest(reference)
    assert not result['accepted'] or bound
    if result['accepted']:
        assert audit_passed(audit, reference, result['representation']), 'Source review did not accept these records'
        assert not evidence_errors(reference, load('sources')), 'Source evidence changed'
    if result['accepted']:
        from formalgen.verification import accepted
        assert audit['mathematical_reference_sha256'] == digest(load('mathematical_reference')), 'Mathematical reference changed after source review'
        assert audit['sources_sha256'] == digest(load('sources')), 'Sources changed after review'
        accepted(verification, candidate, load('mathematical_reference'),
                 dict(sources=load('sources'), physical_reference=reference))
    return candidate, reference, audit, verification, bound


def render_result(result):
    """Draw the saved candidate and include its proof and source-review results."""
    from formalgen import diagram
    folder = Path(result['folder'])
    candidate, reference, audit, verification, bound = result_records(result)
    path = folder/'composition.png'
    if result['representation'] == 'static_maps':
        diagram.static(candidate, reference, verification, audit, path, title='Composition across scales')
        result['diagram_laws_pdf'] = json.loads(path.with_name('composition_key.json').read_text())['appendix_pdf']
    else:
        diagram.dynamic(candidate, verification, path)
        result['diagram_laws_pdf'] = str(path.with_name('composition_laws.pdf').resolve())
    result['diagram'] = str(path.resolve())
    save(folder.parent/'result.json', result)
    save(Path(result['study'])/'result.json', result)
    return path
