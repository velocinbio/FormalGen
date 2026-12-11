"""Generate Lean obligations and check proofs for static maps and finite ODE systems."""

from copy import deepcopy
import ast
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

from formalgen.composition import ROOT, digest, save

SCHEMA = 'formalgen.composition_verification.v2'


def categorical_contract(contract, representation):
    """Derive the required categorical declaration names from the candidate model."""
    names = [prefix+f'O{i+1}' for i in range(len(contract['objects']))
             for prefix in ('identity_', 'family_')]
    names += [prefix+str(i) for i in range(len(contract['maps']))
              for prefix in ('admissible_map_', 'left_identity_map_', 'right_identity_map_', 'family_map_')]
    names += [f'family_map_{i}_value' for i in range(len(contract['maps']))]
    names += ['composition_associative', 'candidate_equals_reference',
              'candidate_family', 'candidate_family_value', 'reference_family', 'family_commutes']
    declarations = ['LeanStaticComposition.'+name for name in names]
    declarations += ['FormalGen.StaticFamily.'+name for name in
                     ('ofMap_id', 'ofMap_comp', 'ofMap_eq', 'product_fiber', 'copy', 'discard', 'monoidal', 'symmetric')]
    result = dict(objects=[o['name'] for o in contract['objects']],
                  morphisms=[m['name'] for m in contract['maps']],
                  laws=['object_identity', 'left_identity', 'right_identity', 'associativity'],
                  family_category='Discrete Parameters ⥤ Type', declarations=declarations)
    if representation == 'continuous_chain':
        result['dynamic_category'] = 'FormalGen.dynamicCategory'
        declarations += ['FormalGen.'+name for name in
                         ('dynamicCategory', 'dynamic_identity', 'dynamic_associative',
                          'DynMorC.sim', 'DynMorC.tensor_id', 'DynMorC.interchange')]
    return result


def frozen_objects(candidate, reference):
    objects = {o['name']: o for o in candidate['objects']}
    assert len(objects) == len(candidate['objects']), 'Duplicate object names'
    assert all(objects.get(o['name']) == o for o in reference['objects']), 'Frozen interfaces or evolution laws changed'
    frozen_names = [o['name'] for o in reference['objects']]
    assert [o['name'] for o in candidate['objects'] if o['name'] in frozen_names] == frozen_names, 'Frozen object order changed'


def dynamic_record(candidate, reference):
    """Attach the independently derived endpoint map to the proposed chain."""
    frozen_objects(candidate, reference)
    assert candidate['objects'][0]['name'] == reference['src']
    assert candidate['objects'][-1]['name'] == reference['dst']
    assert candidate.get('parameter_conditions', []) == reference.get('parameter_conditions', []), 'Frozen parameter conditions changed'
    record = deepcopy(candidate)
    assert all(m['name'] != 'frozen_endpoint' for m in record['maps'])
    record['maps'].append(dict(name='frozen_endpoint', src=reference['src'],
        dst=reference['dst'], **reference['endpoint'], evidence=[],
        reason='Independent terminal map frozen before factorization'))
    record.setdefault('routes', []).append(dict(name='frozen_endpoint',
        start=reference['src'], end=reference['dst'], path=['frozen_endpoint'], evidence=[]))
    return record


def claim_snapshot(genome, interpretation, source_record):
    """Hash the equations, source evidence, and domains used to identify a model."""
    def obj(o):
        return dict(name=o.name, scale=o.scale, state=list(o.state.items()), env=list(o.env.items()),
                    field=list(o.f.items()), params=list(o.params.items()), functions=o.functions,
                    bounds=o.bounds, quantities=o.quantities, provenance=o.provenance)
    def arrow(m):
        return dict(src=m.src.name, dst=m.dst.name, alpha=list(m.alpha.items()),
                    alpha_env=list(m.alpha_env.items()), provenance=m.provenance, name=m.name)
    source = source_record.get('source', source_record)
    snapshot = dict(source={k: source[k] for k in ('paper_id', 'text_sha256', 'paper_hashes', 'spans') if k in source},
                    lift=source_record.get('lift'),
                    interpretation={k: interpretation.get(k) for k in
                                    ('scope', 'assumptions', 'denominator_conditions', 'unresolved', 'quantities', 'source_gaps', 'numerical_conditions')},
                    genome=None if genome is None else dict(objects=[obj(o) for o in genome.objects],
                        morphisms=[arrow(m) for m in genome.morphisms], routes=genome.routes,
                        observables=[dict(map=arrow(m), target=obj(m.dst)) for m in genome.observables]))
    if 'text' in source:
        snapshot['source']['observed_text_sha256'] = hashlib.sha256(source['text'].encode()).hexdigest()
    return json.loads(json.dumps(snapshot, default=str))


def audit_certificate(path, output, *, standalone=False):
    """Check every emitted declaration for unproved or additional axioms."""
    from formalgen.lean_static import _axioms, ALLOWED_AXIOMS
    code = Path(path).read_text()
    code = re.sub(r'^#print axioms .*\n?', '', code, flags=re.M)
    namespaces, exports, theorems, repairable = [], [], [], []
    current = None
    for line in code.splitlines():
        if line.startswith('namespace '):
            namespaces.append(line.split()[1])
        elif line.startswith('end ') and namespaces and line.split()[1] == namespaces[-1]:
            namespaces.pop()
        else:
            declaration = re.match(r"^(?:theorem|lemma|def|abbrev) ([\w'.]+)", line)
            if declaration:
                exports.append('.'.join(namespaces + [declaration[1]]))
                current = exports[-1] if line.startswith(('theorem ','lemma ')) else None
                if current: theorems.append(current)
            if current and ':= by' in line:
                repairable.append(current); current = None
    assert exports and not re.search(r'\b(sorry|admit|axiom)\b', code)
    if re.search(r'^import Dyn$', code, re.M):
        exports += ['FormalGen.'+name for name in
                    ('dynamicCategory', 'dynamic_identity', 'dynamic_associative',
                     'DynMorC.sim', 'DynMorC.tensor_id', 'DynMorC.interchange')]
    if re.search(r'^import Static$', code, re.M):
        exports += ['FormalGen.StaticFamily.'+name for name in
                    ('ofMap_id', 'ofMap_comp', 'ofMap_eq', 'product_fiber', 'copy', 'discard', 'monoidal', 'symmetric')]
    target = Path(output) / 'certificate.lean'
    target.write_text(code + '\n' + '\n'.join('#print axioms ' + name for name in exports) + '\n')
    command = ['lean'] if standalone else ['lake', 'env', 'lean']
    run = subprocess.run(command + ['-s', '65536', str(target.resolve())],
                         cwd=Path(output) if standalone else ROOT/'lean',
                         capture_output=True, text=True)
    axioms = _axioms(run.stdout + run.stderr, exports)
    passed = (run.returncode == 0 and set(axioms) == set(exports)
              and all(set(values) <= ALLOWED_AXIOMS for values in axioms.values()))
    return dict(file=str(target.resolve()), source_sha256=digest(target.read_bytes()),
                returncode=run.returncode, passed=passed, axioms=axioms, theorems=theorems,
                unproved_theorems=[n for n in repairable if n not in axioms or not set(axioms[n]) <= ALLOWED_AXIOMS],
                stdout=run.stdout, stderr=run.stderr)


def certify(result, path, output):
    """Apply the same kernel audit to generated and repaired proofs."""
    certificate = audit_certificate(path, output)
    result['certificate'] = certificate
    result['obligations'].append(dict(kind='kernel_axioms', subject='all declarations',
        status='passed' if certificate['passed'] else 'failed', detail=certificate['stderr']))
    if not certificate['passed']:
        result['status'] = 'failed'
        result['errors'].append('Lean certificate or axiom audit failed')
    return result


def dynamic_contract(record, reference):
    """Retain original ODE syntax in the shared domain and dimension certificate."""
    from formalgen.lean_static import conditions
    params, objects, checks = {}, [], []
    for o in record['objects']:
        for k,v in o['params'].items():
            entry = {key:v[key] for key in ('unit','bounds','sign') if key in v}
            if not entry.get('bounds') and v.get('value') is not None: entry['bounds'] = [v['value'],v['value']]
            assert k not in params or params[k] == entry, 'Conflicting shared parameter domains'
            params[k] = entry
        fields = {k:v['unit'] for k,v in (o['state'] | o['inputs']).items()}
        objects.append(dict(name=o['name'],fields=fields,conditions=conditions(dict(bounds=o.get('domains',{})),strict=True) + o.get('conditions',[])))
        checks.append(dict(object=o['name'],expressions={k:v['rate'] for k,v in o['state'].items()},
                           units={k:'('+v['unit']+')/s' for k,v in o['state'].items()}))
        pending = {k:v['expression'] for k,v in o['outputs'].items()}; readouts = {}
        while pending:
            ready = [k for k,v in pending.items() if not (set(re.findall(r'\b[A-Za-z_]\w*\b',v)) & (pending.keys()-fields.keys()))]
            assert ready, 'Cyclic readout definitions'
            for k in ready:
                expression = pending.pop(k)
                for name,value in readouts.items():
                    if name not in fields: expression = re.sub(r'\b'+re.escape(name)+r'\b',lambda match:'('+value+')',expression)
                readouts[k] = expression
        checks.append(dict(object=o['name'],expressions=readouts,units={k:v['unit'] for k,v in o['outputs'].items()}))
    maps = [dict(name=m['name'],src=m['src'],dst=m['dst'],assignments=m['alpha'] | m['alpha_env']) for m in record['maps']]
    path = []
    for a,b in zip(objects,objects[1:]):
        path.append(next(m['name'] for m in maps if m['src']==a['name'] and m['dst']==b['name'] and m['name']!='frozen_endpoint'))
    if reference['src'] == reference['dst']:
        path = ['frozen_endpoint']
    candidate = dict(objects=objects,params=params,conditions=record.get('parameter_conditions',[]),maps=maps,path=path,routes=[],expression_checks=checks)
    endpoint = reference['endpoint']['alpha'] | reference['endpoint']['alpha_env']
    return candidate, dict(objects=objects,params=params,conditions=reference.get('parameter_conditions',[]),src=reference['src'],dst=reference['dst'],path=path,outputs=endpoint)


def check(candidate, reference, source, representation, output, previous=None, proofs=None):
    """Generate definitions and theorem statements, then compile their proofs with Lean."""
    from formalgen.lean_static import emit_lean, UnitSyntax, LEAN_MAX_HEARTBEATS
    files = [*sorted((ROOT/'formalgen').glob('*.py')), *sorted((ROOT/'lean').glob('*.lean')),
             ROOT/'formalgen/units.json', ROOT/'pyproject.toml', ROOT/'lean/lean-toolchain',
             ROOT/'lean/lake-manifest.json', ROOT/'lean/.lake/build/lib/Prelude.olean',
             ROOT/'lean/.lake/build/lib/Dyn.olean', ROOT/'lean/.lake/build/lib/Static.olean']
    implementation = {str(p.relative_to(ROOT)): digest(p.read_bytes()) for p in files}
    output = Path(output); output.mkdir(parents=True,exist_ok=True)
    for record in source.get('sources',{}).values():
        assert digest(record['excerpt']) == record['text_sha256'], 'Source text hash changed'
        pdf = Path(record.get('pdf_path',''))
        if pdf.is_file(): assert digest(pdf.read_bytes()) == record['pdf_sha256'], 'Source PDF hash changed'
    diagram_claims, genome_hash = {}, None
    if representation == 'static_maps':
        assert candidate['objects'] == reference['objects'], 'Frozen interfaces or evolution laws changed'
        assert all(set(o.get('types',{}).values()) <= {'Real'} for o in candidate['objects']), 'Static certificate requires explicit real expressions'
        contract = candidate
        try:
            code = emit_lean(candidate,reference)
        except UnitSyntax as error:  # a model-written unit returns to the model as a failed contract check
            result = dict(representation=representation, status='failed', errors=[str(error)],
                obligations=[dict(kind='frozen_contract', subject='units', status='failed', detail=str(error))],
                receipts={}, implementation=implementation,
                candidate_sha256=digest(candidate), reference_sha256=digest(reference))
            save(output/'verification.json', result)
            return result
    elif representation == 'continuous_chain':
        from formalgen.composition import native_diagram
        from formalgen.leangen import lean_genome
        record = dynamic_record(candidate,reference)
        evidence = source['physical_reference']['evidence']
        assert all(isinstance(v['evidence'],list) and set(v['evidence']) <= evidence.keys()
            for o in record['objects'] for group in ('state','inputs','params','outputs') for v in o[group].values()), 'Physical evidence IDs must be declared'
        sources = {k:dict(paper_id=v['paper_id'],text=v['excerpt']) for k,v in source['sources'].items()}
        genome,interpretation,_,_ = native_diagram(record,sources,evidence)
        assert not interpretation['unresolved'], interpretation['unresolved']
        genome_hash = digest(claim_snapshot(genome,{}, {})['genome'])
        diagram_claims = {f'map_{i}':f'Generated.m{i}' for i in range(len(genome.morphisms))}
        diagram_claims.update({m.name:f'Generated.readout{i}' for i,m in enumerate(genome.observables)})
        diagram_claims.update({name:'Generated.'+name for name in genome.route_names})
        original = deepcopy([o.bounds for o in genome.objects])
        dynamics, records = lean_genome(genome)
        assert [o.bounds for o in genome.objects] == original, 'Frozen domains changed during generation'
        assert all(r.get('dynmorc','instantiated').startswith('instantiated') for r in records), records
        contract, endpoint = dynamic_contract(record,reference)
        code = emit_lean(contract,endpoint).replace('import Mathlib','import Mathlib\nimport Dyn',1)+'\n'+dynamics.replace('import Dyn','',1)
    else:
        raise ValueError('Unsupported representation '+representation)
    code = code.replace('import Mathlib', 'import Mathlib\nimport Static', 1)
    # The common parameter subtype fixes the base of the family category.
    objects = {o['name']: f'O{i+1}' for i,o in enumerate(contract['objects'])}
    categorical = categorical_contract(contract, representation)
    extra = ['namespace LeanStaticComposition', 'open CategoryTheory',
             f'set_option maxHeartbeats {LEAN_MAX_HEARTBEATS}',
             'abbrev Parameters := {p : O0 // ValidParameters p}']
    for obj in objects.values():
        extra.append(f'theorem identity_{obj} (p : O0) (x : {obj}) (hx : Valid{obj} p x) : Valid{obj} p (id x) := hx')
        extra.append(f'def family_{obj} : FormalGen.StaticFamily Parameters := FormalGen.StaticFamily.ofFamily (fun p => {{x : {obj} // Valid{obj} p.val x}})')
    for i,m in enumerate(contract['maps']):
        a,b = objects[m['src']],objects[m['dst']]
        extra += [f'def admissible_map_{i} (p : O0) (hp : ValidParameters p) : {{x : {a} // Valid{a} p x}} → {{y : {b} // Valid{b} p y}} := fun x => ⟨map_{i} p x.val, preserves_map_{i} p x.val hp x.property⟩',
                  f'theorem left_identity_map_{i} (p : O0) (hp : ValidParameters p) : (admissible_map_{i} p hp) ∘ id = admissible_map_{i} p hp := rfl',
                  f'theorem right_identity_map_{i} (p : O0) (hp : ValidParameters p) : id ∘ (admissible_map_{i} p hp) = admissible_map_{i} p hp := rfl',
                  f'def family_map_{i} : family_{a} ⟶ family_{b} := FormalGen.StaticFamily.ofMap (fun p => admissible_map_{i} p.val p.property)',
                  f'theorem family_map_{i}_value (p : Parameters) (x : {{x : {a} // Valid{a} p.val x}}) : (family_map_{i}.app ⟨p⟩ x).val = map_{i} p.val x.val := rfl']
    path = contract['path']
    maps = {m['name']: i for i,m in enumerate(contract['maps'])}
    first, last = contract['maps'][maps[path[0]]]['src'], contract['maps'][maps[path[-1]]]['dst']
    a, b = objects[first], objects[last]
    composite = ' ≫ '.join('family_map_'+str(maps[name]) for name in path)
    values = ', '.join(f'family_map_{i}_value' for i in range(len(contract['maps'])))
    extra += [f'def candidate_family : family_{a} ⟶ family_{b} := {composite}',
              f'theorem candidate_family_value (p : Parameters) (x : {{x : {a} // Valid{a} p.val x}}) : (candidate_family.app ⟨p⟩ x).val = Candidate p.val x.val := by\n  simp only [candidate_family, NatTrans.comp_app, types_comp_apply, {values}, Candidate]',
              f'def reference_family : family_{a} ⟶ family_{b} := FormalGen.StaticFamily.ofMap (fun p x => ⟨FrozenReference p.val x.val, by\n  rw [← candidate_equals_reference p.val x.val p.property x.property]\n  rw [← candidate_family_value p x]\n  exact (candidate_family.app ⟨p⟩ x).property⟩)',
              'theorem family_commutes : candidate_family = reference_family := by\n  apply NatTrans.ext\n  funext p x\n  apply Subtype.ext\n  change (candidate_family.app ⟨p.as⟩ x).val = FrozenReference p.as.val x.val\n  rw [candidate_family_value]\n  exact candidate_equals_reference p.as.val x.val p.as.property x.property']
    extra += ['theorem composition_associative {A B C D : Type} (f : A → B) (g : B → C) (h : C → D) : (h ∘ g) ∘ f = h ∘ (g ∘ f) := rfl',
              'end LeanStaticComposition']
    if previous is not None:
        accepted(previous,candidate,reference,source)
        code = Path(previous['certificate']['file']).read_text()
        save(output/'verification.original.json',previous)
    if previous is None:
        code += '\n' + '\n'.join(extra) + '\n'
    preservation = None
    if proofs is not None:
        from formalgen.lean_static import _repair_source
        code, _, preservation = _repair_source(code, proofs, list(proofs['proofs']))
    path = output/'generated.lean'; path.write_text(code)
    certificate = audit_certificate(path,output)
    passed = certificate['passed']
    assert not passed or set(categorical['declarations']) <= certificate['axioms'].keys(), 'Categorical proof coverage is incomplete'
    result = dict(schema=SCHEMA,representation=representation,
        status='passed' if passed else 'failed',errors=[] if passed else [certificate['stdout']+certificate['stderr']],
        obligations=[dict(kind='Lean',subject='complete mathematical contract',status='passed' if passed else 'failed',
            method='Lean kernel',detail='Domains, dimensions, admissible arrows, identities, associativity and composition')],
        receipts={'lean':certificate},certificate=certificate,implementation=implementation,
        categorical=categorical,
        candidate_sha256=digest(candidate),reference_sha256=digest(reference),source_sha256=digest(source),
        claim_hash=digest(dict(candidate=candidate,reference=reference,source=source)),
        engine='Lean 4 plus mathlib only', reference=reference,
        input_genome_hash=genome_hash, diagram_claims=diagram_claims,
        verification_scope='Nonempty declared domains, original expression definedness, dimensions, admissible arrows, identities, associativity and composition'+
            ('; finite ODE derivatives, pointwise vector-field compatibility and trajectory preservation' if representation=='continuous_chain' else ''))
    if previous is not None:
        result['reused_certificate_sha256'] = previous['certificate']['source_sha256']
    if proofs is not None:
        result['supplied_proofs'] = dict(sha256=digest(proofs), **preservation)
    result['obligations'].append(dict(kind='source_identity',subject='input bundle',status='passed',method='SHA256'))
    assert implementation == {str(p.relative_to(ROOT)):digest(p.read_bytes()) for p in files}, 'Implementation changed during verification'
    save(output/'verification.json',result)
    return result


def repair_proof(candidate, reference, source, verification, response, output):
    """Let the agent repair proofs. Definitions, assumptions and theorem statements stay frozen."""
    from formalgen.lean_static import _repair_source
    for name,value in [('candidate',candidate),('reference',reference),('source',source)]:
        assert verification[name+'_sha256'] == digest(value), 'Repair claim changed'
    original = verification['receipts']['lean']; path = Path(original['file'])
    assert digest(path.read_bytes()) == original['source_sha256'], 'Original certificate changed'
    assert verification['status'] == 'failed' and original['unproved_theorems']
    output = Path(output); output.mkdir(parents=True,exist_ok=True)
    assert output.resolve() != path.parent.resolve(), 'Preserve the original certificate'
    save(output/'response.json',response)
    try:
        code,preserved,preservation = _repair_source(path.read_text(),response,original['unproved_theorems'])
    except (KeyError, ValueError, TypeError) as error:
        result = deepcopy(verification); result['errors'] = [str(error)]
        save(output/'verification.json',result)
        return result
    target = output/'generated.lean'; target.write_text(code)
    save(output/'response.json',response); save(output/'verification.original.json',verification)
    certificate = audit_certificate(target,output)
    result = deepcopy(verification)
    result.update(status='passed' if certificate['passed'] else 'failed',certificate=certificate,
                  receipts={'lean':certificate},errors=[] if certificate['passed'] else [certificate['stdout']+certificate['stderr']],
                  proof_repair=dict(original_source_sha256=original['source_sha256'],response_sha256=digest(response),
                                    preserved_theorems=preserved,**preservation))
    for row in result['obligations']:
        if row['kind']=='Lean': row['status']=result['status']
    save(output/'verification.json',result)
    return result


def verify(candidate, reference, source, representation, output, previous=None, proofs=None):
    """Run generation, kernel compilation and the axiom audit without a time cutoff."""
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    inputs = dict(candidate=candidate, reference=reference, source=source,
                  representation=representation, output=str(output), previous=previous, proofs=proofs)
    save(output/'inputs.json', inputs)
    command = ('import json,sys; from formalgen.verification import check; '
               'check(**json.load(open(sys.argv[1])))')
    process = subprocess.Popen([sys.executable, '-c', command, str(output/'inputs.json')],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    stdout, stderr = process.communicate()
    if process.returncode:
        result = dict(status='blocked', errors=[stderr], obligations=[dict(kind='frozen_contract',subject='declarations',status='failed',detail=stderr)], receipts={},
                      candidate_sha256=digest(candidate), reference_sha256=digest(reference))
        save(output/'verification.json', result)
        return result
    return json.loads((output/'verification.json').read_text())


def accepted(result, candidate, reference, source):
    """Check that the saved proof result covers these inputs and all required declarations."""
    assert result['schema'] == SCHEMA, 'Historical certificate needs verification under the current contract'
    assert result['engine'] == 'Lean 4 plus mathlib only', 'Reverify this historical result with the current Lean verifier'
    assert result['status'] == 'passed' and result['obligations']
    assert all(row['status'] == 'passed' for row in result['obligations'])
    assert {'Lean', 'source_identity'} <= {row['kind'] for row in result['obligations']}, 'Incomplete proof obligations'
    for name, value in [('candidate', candidate), ('reference', reference), ('source', source)]:
        assert result[name + '_sha256'] == digest(value), name + ' changed after verification'
    certificate = result['certificate']
    assert certificate['passed'] and certificate['returncode'] == 0
    representation = result['representation']
    assert representation in ('static_maps', 'continuous_chain')
    contract = candidate if representation == 'static_maps' else dynamic_contract(dynamic_record(candidate, reference), reference)[0]
    categorical = categorical_contract(contract, representation)
    assert result.get('categorical') == categorical, 'Categorical contract is missing or incomplete'
    assert set(categorical['declarations']) <= certificate['axioms'].keys(), 'Categorical proof coverage is incomplete'
    from formalgen.lean_static import ALLOWED_AXIOMS
    assert all(set(values) <= ALLOWED_AXIOMS for values in certificate['axioms'].values()), 'Unproved or additional axioms'
    assert result['receipts']['lean'] == certificate, 'Saved Lean result differs from the certificate record'
    assert digest(Path(certificate['file']).read_bytes()) == certificate['source_sha256']
    return True
