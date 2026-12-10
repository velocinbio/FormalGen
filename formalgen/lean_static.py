"""Generate and verify Lean proofs for static map compositions."""

import ast
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import textwrap


class _DenyExternalSolvers:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition(".")[0] in {"sympy", "z3"}:
            raise ImportError(f"forbidden proof dependency: {fullname}")


LEAN_TYPE = {"Real": "ℝ", "Nat": "ℕ"}
LEAN_FUNCTION = {
    "abs": "abs", "sqrt": "Real.sqrt", "sin": "Real.sin",
    "cos": "Real.cos", "tan": "Real.tan", "asin": "Real.arcsin",
    "acos": "Real.arccos", "atan": "Real.arctan", "exp": "Real.exp",
    "log": "Real.log",
}
LEAN_KEYWORDS = {"def", "theorem", "structure", "namespace", "section", "end",
                 "where", "by", "let", "in", "if", "then", "else", "match"}
ALLOWED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
LEAN_MAX_HEARTBEATS = 4_000_000
_REPAIR_FORBIDDEN = re.compile(
    r"\b(?:import|namespace|section|end|open|export|local|scoped|notation|syntax|"
    r"macro|elab|elab_rules|run_tac|run_elab|run_cmd|initialize|builtin_initialize|"
    r"axiom|constant|opaque|unsafe|def|abbrev|instance|class|structure|inductive|"
    r"theorem|lemma|attribute|set_option|sorry|sorryAx|admit|native_decide|do)\b"
)


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _digest(value):
    if not isinstance(value, (str, bytes)):
        value = _encoded(value)
    if isinstance(value, str):
        value = value.encode()
    return hashlib.sha256(value).hexdigest()


def _claim_hash(candidate, reference, source):
    value = json.dumps(dict(candidate=candidate, reference=reference, source=source),
                       sort_keys=True, default=str)
    return hashlib.sha256(value.encode()).hexdigest()


def _type_name(text):
    value = "".join(word[:1].upper() + word[1:]
                    for word in re.findall(r"[A-Za-z0-9]+", str(text)))
    return value if value and not value[0].isdigit() else "T" + value


def _identifier(text):
    value = re.sub(r"\W", "_", str(text))
    if not value or value[0].isdigit() or value in LEAN_KEYWORDS:
        value = "v_" + value
    return value


def function_registry(objects):
    """Return one global declaration for each identically carried source function."""
    registry = {}
    for obj in objects:
        field_types = obj.get("types", {field: "Real" for field in obj["fields"]})
        declarations = obj.get("functions", [])
        if not isinstance(declarations, list):
            raise ValueError("Functions need explicit mathematical laws or a list of typed function declarations")
        for function in declarations:
            name, args = function["name"], function["args"]
            if (not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                    or name in LEAN_KEYWORDS or name in LEAN_FUNCTION):
                raise ValueError(f"invalid function name: {name}")
            if not args or any(arg not in obj["fields"] for arg in args):
                raise ValueError(f"function {name} arguments must name fields of {obj['name']}")
            argument_types = [field_types[arg] for arg in args]
            if any(value != "Real" for value in argument_types):
                raise ValueError(f"function {name} supports real arguments only")
            signature = {
                "args": list(args),
                "argument_types": argument_types,
                "argument_units": [obj["fields"][arg] for arg in args],
                "arity": len(args),
                "unit": function.get("unit", "1"),
                "type": function.get("type", "Real"),
            }
            if name not in registry:
                registry[name] = signature | {"declared_on": [obj["name"]]}
                continue
            previous = registry[name]
            if obj["name"] in previous["declared_on"]:
                raise ValueError(f"repeated function declaration for {name} on {obj['name']}")
            if any(previous[key] != value for key, value in signature.items()):
                raise ValueError(
                    f"conflicting function declaration for {name} on {obj['name']}"
                )
            previous["declared_on"].append(obj["name"])
    return registry


def _term(text, names, types, expected="Real", functions=None):
    source = str(text).replace("^", "**")
    functions = functions or {}

    def emit(node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return f"({ast.get_source_segment(source, node)} : {LEAN_TYPE[expected]})"
        if isinstance(node, ast.Name):
            if node.id == "pi":
                return "Real.pi"
            if node.id in functions:
                raise ValueError(f"function {node.id} must be called")
            value = names[node.id]
            return f"({value} : ℝ)" if expected == "Real" and types[node.id] == "Nat" else value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return f"(-{emit(node.operand)})"
        if isinstance(node, ast.BinOp):
            left, right = emit(node.left), emit(node.right)
            operator = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}.get(type(node.op))
            if operator:
                return f"({left} {operator} {right})"
            if isinstance(node.op, ast.Pow):
                power = ast.literal_eval(node.right)
                if not isinstance(power, int): raise ValueError("Power must be an integer")
                return f"({left} ^ ({power} : {'ℕ' if power >= 0 else 'ℤ'}))"
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in LEAN_FUNCTION and len(node.args) == 1):
            return f"{LEAN_FUNCTION[node.func.id]} ({emit(node.args[0])})"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            if name not in functions:
                raise ValueError(f"undeclared function: {name}")
            arity = functions[name]["arity"]
            if node.keywords or len(node.args) != arity:
                raise ValueError(f"function {name} expects {arity} arguments")
            arguments = " ".join(emit(argument) for argument in node.args)
            return f"({functions[name]['lean']} {arguments})"
        raise ValueError(f"unsupported expression syntax: {ast.dump(node)}")

    tree = ast.parse(source, mode="eval")
    called = {node.func.id for node in ast.walk(tree)
              if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
    unknown = called - LEAN_FUNCTION.keys() - functions.keys()
    if unknown:
        raise ValueError(f"undeclared function: {', '.join(sorted(unknown))}")
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)} - called - {"pi"}
    if not used <= names.keys():
        raise ValueError(f"undeclared symbols: {sorted(used - names.keys())}")
    return emit(tree.body)


def _condition(text, names, types, functions=None):
    source = str(text).replace("^", "**")
    tree = ast.parse(source, mode="eval").body
    if not isinstance(tree, ast.Compare) or len(tree.ops) != 1:
        raise ValueError(f"unsupported condition syntax: {text}")
    fields = [node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id in types]
    expected = types[fields[0]] if fields and all(types[name] == types[fields[0]] for name in fields) else "Real"
    operator = {ast.Eq: "=", ast.NotEq: "≠", ast.Lt: "<", ast.LtE: "≤",
                ast.Gt: ">", ast.GtE: "≥"}[type(tree.ops[0])]
    left = _term(ast.get_source_segment(source, tree.left), names, types, expected, functions)
    right = _term(ast.get_source_segment(source, tree.comparators[0]), names, types, expected, functions)
    return f"({left} {operator} {right})"


def conditions(record, strict=False):
    """Retain every finite bound in the proposition checked by Lean."""
    rows = []
    for name, pair in record.get("bounds", {}).items():
        for value, operator in zip(pair, (">" if strict else ">=", "<" if strict else "<=")):
            if str(value) in ("inf", "+inf", "-inf"):
                assert (operator.startswith(">") and str(value)=="-inf") or (operator.startswith("<") and str(value)!="-inf"), "Infinite endpoint points inward"
            else: rows.append(f"{name} {operator} ({value})")
    return rows + list(record.get("conditions", []))


def guards(expression):
    """Read definedness from the original syntax before any algebraic cancellation."""
    rows = []
    source = str(expression).replace("^", "**")
    for node in ast.walk(ast.parse(source, mode="eval")):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            rows.append(f"({ast.get_source_segment(source, node.right)}) != 0")
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            power = ast.literal_eval(node.right)
            if power < 0: rows.append(f"({ast.get_source_segment(source, node.left)}) != 0")
        if isinstance(node, ast.Call) and node.func.id in ("acos", "asin", "sqrt", "log", "tan"):
            argument = ast.get_source_segment(source, node.args[0])
            rows += ({"acos": [f"({argument}) >= -1", f"({argument}) <= 1"],
                      "asin": [f"({argument}) >= -1", f"({argument}) <= 1"],
                      "sqrt": [f"({argument}) >= 0"], "log": [f"({argument}) > 0"],
                      "tan": [f"cos({argument}) != 0"]}[node.func.id])
    return list(dict.fromkeys(rows))


class UnitSyntax(ValueError):
    """A declared unit is not a Python product, quotient or power of SI units."""


def unit_claims(expression, declarations, expected=None, functions=None):
    """Check dimensions over six SI exponents.

    In predicates, numeric terms in sums and comparisons take the adjacent unit.
    Numeric factors and divisors are dimensionless. Map outputs use explicit units.
    """
    units = json.loads(Path(__file__).with_name("units.json").read_text())
    functions = functions or {}
    bases = ("m", "kg", "s", "K", "A", "mol")
    zero = "(0 : Fin 6 → ℚ)"
    source = str(expression).replace("^", "**")
    claims = []
    def unit(text):
        def walk(n):
            if isinstance(n, ast.Constant):
                assert n.value > 0, "Unit coefficient must be positive"
                return zero
            if isinstance(n, ast.Name):
                if n.id in bases: return "(![" + ", ".join("1" if b == n.id else "0" for b in bases) + "] : Fin 6 → ℚ)"
                if n.id not in units:
                    raise UnitSyntax(f"Unknown unit {n.id}")
                return unit(units[n.id])
            if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Pow):
                return f"(({ast.literal_eval(n.right)} : ℚ) • {walk(n.left)})"
            if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Mult, ast.Div)):
                return f"({walk(n.left)} {'+' if isinstance(n.op, ast.Mult) else '-'} {walk(n.right)})"
            raise UnitSyntax(f"Unit {text} is not a Python product, quotient or power of SI units, for example Pa, N*m, kg/m**3 or 1")
        return walk(ast.parse(str(text).replace("^", "**"), mode="eval").body)
    def equal(a, b):
        if a is not None and b is not None: claims.append(f"({a}) = ({b})")
    def walk(n, literal=False):
        if expected is None and literal and not any(
                isinstance(v, (ast.Name, ast.Call)) for v in ast.walk(n)):
            return None
        if isinstance(n, ast.Constant):
            value = n.value if isinstance(n.value, int) else Decimal(ast.get_source_segment(source, n))
            return None if value == 0 else zero
        if isinstance(n, ast.Name): return zero if n.id == "pi" else unit(declarations[n.id])
        if isinstance(n, ast.UnaryOp): return walk(n.operand, literal)
        if isinstance(n, ast.Compare):
            assert len(n.ops) == 1
            equal(walk(n.left, True), walk(n.comparators[0], True))
            return None
        if isinstance(n, ast.BinOp):
            if isinstance(n.op, (ast.Add, ast.Sub)):
                a, b = walk(n.left, True), walk(n.right, True)
                equal(a, b)
                dimension = a if a is not None else b
                return zero if dimension is None and expected is None and not literal else dimension
            a, b = walk(n.left), walk(n.right)
            if isinstance(n.op, ast.Mult): return None if a is None or b is None else f"({a} + {b})"
            if isinstance(n.op, ast.Div): return None if a is None else f"({a} - {b or zero})"
            if isinstance(n.op, ast.Pow): return zero if ast.literal_eval(n.right)==0 else None if a is None else f"(({ast.literal_eval(n.right)} : ℚ) • {a})"
        if isinstance(n, ast.Call) and n.func.id in functions:
            signature = functions[n.func.id]
            assert not n.keywords and len(n.args) == signature["arity"], "Function arity changed"
            for argument, expected_unit in zip(n.args, signature["argument_units"]):
                equal(walk(argument), unit(expected_unit))
            return unit(signature["unit"])
        if isinstance(n, ast.Call) and len(n.args) == 1:
            a = walk(n.args[0])
            if n.func.id == "sqrt": return None if a is None else f"((1/2 : ℚ) • {a})"
            if n.func.id == "abs": return a
            equal(a, zero); return zero
        raise ValueError("Unsupported dimension expression " + expression)
    dimension = walk(ast.parse(source, mode="eval").body)
    if expected is not None: equal(dimension, unit(expected))
    return claims


def witness(fields, rows, constants=()):
    """Propose a point from simple bounds. Lean must prove the complete regime at that point."""
    values = []
    for field in fields:
        lo, hi, fixed = None, None, None
        for row in rows:
            source = str(row).replace("^", "**")
            node = ast.parse(source, mode="eval").body
            if isinstance(node.left, ast.Name) and node.left.id == field and not any(
                    isinstance(n, ast.Name) and n.id not in {"pi", *constants} for n in ast.walk(node.comparators[0])):
                value = ast.get_source_segment(source, node.comparators[0])
                if isinstance(node.ops[0], (ast.Gt, ast.GtE)): lo = value
                if isinstance(node.ops[0], (ast.Lt, ast.LtE)): hi = value
                if isinstance(node.ops[0], ast.Eq): fixed = value
        values.append(fixed or (f"(({lo})+({hi}))/2" if lo is not None and hi is not None else
            f"({lo})+1" if lo is not None else f"({hi})-1" if hi is not None else "0"))
    return values


def emit_lean(candidate, reference):
    """Generate Lean definitions and proof obligations for the static model."""
    objects = {o['name']: o for o in candidate['objects']}
    maps = {m['name']: m for m in candidate['maps']}
    assert len(objects) == len(candidate['objects']) and len(maps) == len(candidate['maps'])
    assert candidate['objects'] == reference.get('objects', candidate['objects'])
    params = candidate.get('params', {})
    assert params == reference.get('params', params)
    assert candidate.get('conditions',[]) == reference.get('conditions',candidate.get('conditions',[])), 'Frozen conditions changed'
    assert 'pi' not in params and all('pi' not in o['fields'] and not o['fields'].keys() & params.keys() for o in objects.values()), 'Coordinates and parameters must be distinct'
    assert not reference.get('regime_predicates'), 'Domain predicates need explicit mathematical laws'
    functions = function_registry(objects.values())
    assert all(f['type'] == 'Real' and set(f['declared_on']) == set(objects)
               for f in functions.values()), 'Functions must be real and shared by every object'
    assert not functions.keys() & (params.keys() | {k for o in objects.values() for k in o['fields']}), 'Function names must be distinct'
    functions = {k: v | {'lean': f'p.f{i}'} for i, (k, v) in enumerate(functions.items())}
    path = candidate['path']; assert path
    assert path == reference['path'], 'Candidate path differs from frozen reference path'
    assert set(reference.get('required_maps', [])) <= maps.keys()
    visited = {maps[m]['src'] for m in path} | {maps[m]['dst'] for m in path}
    assert set(reference.get('required_objects', [])) <= visited
    labels = {name: f'O{i+1}' for i, name in enumerate(objects)}
    pnames = {k: f'p.c{i}' for i, k in enumerate(params)}
    types = {k: 'Real' for o in objects.values() for k in o['fields']} | {k:'Real' for k in params}
    names = lambda o: pnames | {k:f'x.c{i}' for i,k in enumerate(o['fields'])}
    term = lambda text, scope: _term(text, scope, types, functions=functions)
    conjunction = lambda rows: ' ∧ '.join(rows) or 'True'
    param_rows = conditions(dict(bounds={k:v['bounds'] for k,v in params.items() if v.get('bounds')}))
    param_rows += [f'{k} > 0' for k,v in params.items() if v.get('sign') == 'positive']
    param_rows += candidate.get('conditions', [])
    # A partial predicate denotes only points where every subexpression is defined.
    param_rows = list(dict.fromkeys([g for r in param_rows for g in guards(r)] + param_rows))
    text = ['import Mathlib', 'noncomputable section', 'namespace LeanStaticComposition',
            f'set_option maxHeartbeats {LEAN_MAX_HEARTBEATS}', 'set_option linter.unusedVariables false',
            'set_option linter.unusedTactic false', 'set_option linter.unreachableTactic false', 'set_option linter.unnecessarySeqFocus false']
    for name, fields in [('O0', params)] + [(labels[k],o['fields']) for k,o in objects.items()]:
        members = ''.join(f'\n  c{i} : ℝ' for i in range(len(fields)))
        if name == 'O0':
            members += ''.join(f'\n  f{i} : '+ ' → '.join(['ℝ']*(f['arity']+1)) for i,f in enumerate(functions.values()))
        text.append('@[ext] structure '+name+' where'+(members or '\n  unit : Unit'))
    text.append('def ValidParameters (p : O0) : Prop := '+conjunction([_condition(r,pnames,types,functions) for r in param_rows]))
    rows = {k:list(dict.fromkeys([g for r in conditions(o) for g in guards(r)] + conditions(o)))
            for k,o in objects.items()}
    for k,o in objects.items():
        text.append(f'def Valid{labels[k]} (p : O0) (x : {labels[k]}) : Prop := '+conjunction([_condition(r,names(o),types,functions) for r in rows[k]]))
    map_names = {}
    for i,(k,m) in enumerate(maps.items()):
        src, dst = objects[m['src']], objects[m['dst']]
        assert set(m['assignments']) == set(dst['fields'])
        map_names[k] = f'map_{i}'
        values = [term(m['assignments'][f],names(src)) for f in dst['fields']]
        text.append(f'def map_{i} (p : O0) (x : {labels[m["src"]]}) : {labels[m["dst"]]} := ⟨'+', '.join(values)+'⟩')
    def route(route, start):
        call, end = 'x', start
        for k in route:
            assert maps[k]['src'] == end, 'Disconnected path'
            call, end = f'({map_names[k]} p {call})', maps[k]['dst']
        return call, end
    call, end = route(path, reference['src']); assert end == reference['dst']
    src = objects[reference['src']]; scope = names(src)
    assert set(reference['outputs']) == set(objects[end]['fields'])
    target = '⟨'+', '.join(term(reference['outputs'][k],scope) for k in objects[end]['fields'])+'⟩'
    text += [f'def Candidate (p : O0) (x : {labels[reference["src"]]}) : {labels[end]} := {call}',
             f'def FrozenReference (p : O0) (x : {labels[reference["src"]]}) : {labels[end]} := {target}']
    definitions = ['ValidParameters'] + ['Valid'+v for v in labels.values()] + list(map_names.values())
    unfold = ', '.join(definitions)
    def hypotheses(owner, extra=0):
        lines = [f'simp only [{unfold}] at hp hx']
        for name, count in [('hp',len(param_rows)),('hx',len(rows[owner])),('hg',extra)]:
            if count > 1: lines.append(f'rcases {name} with ⟨'+', '.join(f'{name}{i}' for i in range(count))+'⟩')
        return '\n  '.join(lines)
    def proof(owner, expressions=()):
        lines = [hypotheses(owner)]
        small = len(param_rows) + len(rows[owner]) <= 12
        calls = {ast.unparse(n):n for e in expressions for n in ast.walk(ast.parse(str(e).replace('^','**'),mode='eval')) if isinstance(n,ast.Call)}
        if calls:
            lines += ['have hpi := Real.pi_pos', 'have hpi4 := Real.pi_lt_four']
        # Standard range facts seed proof search. Every proposed fact is checked by Lean.
        for i,node in enumerate(calls.values()):
            argument = term(ast.unparse(node.args[0]),names(objects[owner]))
            if node.func.id == 'acos':
                lines += [f'have hf{i}l := Real.arccos_nonneg ({argument})',
                    f'have hf{i}u := Real.arccos_le_pi ({argument})']
                if small: lines += [
                    f'try have hf{i}a : Real.arccos ({argument}) < Real.pi/2 := Real.arccos_lt_pi_div_two.mpr (by linarith)',
                    f'try have hf{i}b : Real.pi/2 < Real.arccos ({argument}) := by apply lt_of_not_ge; simp only [ge_iff_le, Real.arccos_le_pi_div_two]; linarith']
            if node.func.id == 'exp':
                lines += [f'have hf{i}p := Real.exp_pos ({argument})']
                if small: lines += [
                    f'try have hf{i}u : Real.exp ({argument}) ≤ 1 := by rw [Real.exp_le_one_iff]; first | positivity | (apply neg_nonpos.mpr; positivity) | linarith']
        lines += [f"try simp only [{unfold}]", "all_goals repeat' apply And.intro", "all_goals first"]
        tactics = ["assumption", "trivial", "positivity"]
        # Large contexts go to lemma synthesis before blind arithmetic search.
        if small: tactics += [
            "(norm_num at *; done)", "(ring; done)", "(field_simp; ring; done)",
            "linarith", "nlinarith",
            "(simp only [sub_pos, Real.exp_lt_exp, neg_lt_neg_iff]; linarith)",
            "(simp only [gt_iff_lt, ge_iff_le, div_mul_eq_mul_div]; first | (apply (lt_div_iff (by positivity)).2; nlinarith) | (apply (div_lt_iff (by positivity)).2; nlinarith) | (cancel_denoms; nlinarith))",
            "aesop (rule_sets := [Bound, -default]) (config := { enableSimp := false, maxRuleHeartbeats := 10000 })",
        ]
        lines += ['  | '+tactic for tactic in tactics]
        return '\n  '.join(lines)
    parameter_units = {k:v['unit'] for k,v in params.items()}
    units = [claim for row in param_rows for claim in unit_claims(row,parameter_units,functions=functions)]
    units += [claim for k,o in objects.items() for row in rows[k]
              for claim in unit_claims(row,o['fields'] | parameter_units,functions=functions)]
    def expression_checks(label, owner, expressions, expected):
        obj = objects[owner]; ns = names(obj); guard_rows = [r for e in expressions.values() for r in guards(e)]
        claim = conjunction([_condition(r,ns,types,functions) for r in dict.fromkeys(guard_rows)])
        text.append(f'theorem defined_{label} (p : O0) (x : {labels[owner]}) (hp : ValidParameters p) (hx : Valid{labels[owner]} p x) : {claim} := by\n  {proof(owner,expressions.values())}')
        declarations = obj['fields'] | {k:v['unit'] for k,v in params.items()}
        units.extend(r for k,e in expressions.items() for r in unit_claims(e,declarations,expected[k],functions))
    for i,(k,m) in enumerate(maps.items()):
        expression_checks(f'map_{i}',m['src'],m['assignments'],objects[m['dst']]['fields'])
        text.append(f'theorem preserves_map_{i} (p : O0) (x : {labels[m["src"]]}) (hp : ValidParameters p) (hx : Valid{labels[m["src"]]} p x) : Valid{labels[m["dst"]]} p (map_{i} p x) := by\n  {proof(m["src"],m["assignments"].values())}')
    expression_checks('reference',reference['src'],reference['outputs'],objects[end]['fields'])
    for i,row in enumerate(candidate.get('expression_checks', [])):
        expression_checks(f'field_{i}',row['object'],row['expressions'],row['units'])
    # Images of proved maps supply witnesses for all reachable domains.
    parameter_values = {k:term(v,{}) for k,v in zip(params,witness(params,param_rows))}
    parameter_terms = list(parameter_values.values())
    parameter_terms += ['(fun '+ ' '.join('_' for _ in range(f['arity'])) + ' => (0 : ℝ))' for f in functions.values()]
    parameter_point = '⟨'+(', '.join(parameter_terms) or '()')+'⟩'
    reached = set()
    pending = list(objects)
    while pending:
        k = next((k for k in pending if any(m['dst']==k and m['src'] in reached for m in maps.values())), pending[0])
        incoming = next((m for m in maps.values() if m['dst']==k and m['src'] in reached), None)
        statement = f'theorem nonempty_{labels[k]} : ∃ p : O0, ∃ x : {labels[k]}, ValidParameters p ∧ Valid{labels[k]} p x := by'
        if incoming:
            index = list(maps).index(incoming['name'])
            body = f"  obtain ⟨p, x, hp, hx⟩ := nonempty_{labels[incoming['src']]}\n  exact ⟨p, map_{index} p x, hp, preserves_map_{index} p x hp hx⟩"
        else:
            point = '⟨'+(', '.join(term(v,parameter_values) for v in witness(objects[k]['fields'],rows[k],params)) or '()')+'⟩'
            body = f'  refine ⟨{parameter_point}, {point}, ?_⟩\n  norm_num [{unfold}]'
        text.append(statement+'\n'+body)
        reached.add(k); pending.remove(k)
    for i,claim in enumerate(dict.fromkeys(units)):
        text.append(f'theorem units_{i} : {claim} := by\n  ext i\n  fin_cases i <;> norm_num')
    binder = f'(p : O0) (x : {labels[reference["src"]]}) (hp : ValidParameters p) (hx : Valid{labels[reference["src"]]} p x)'
    reference_guards = list(dict.fromkeys(r for e in reference['outputs'].values() for r in guards(e)))
    context = hypotheses(reference['src'],len(reference_guards))
    text.append(f'theorem candidate_equals_reference {binder} : Candidate p x = FrozenReference p x := by\n  have hg := defined_reference p x hp hx\n  {context}\n  apply {labels[end]}.ext <;> dsimp [Candidate, FrozenReference, {", ".join(map_names.values())}] <;> first | rfl | (field_simp <;> ring) | (ring_nf <;> ring)')
    if len(param_rows) + len(rows[reference['src']]) > 12:
        text[-1] = text[-1].split(':= by\n')[0]+':= by\n  fail "Supply a factored composition proof"'
    for i,r in enumerate(candidate.get('routes', [])):
        start = maps[r['left'][0]]['src']; left, dst = route(r['left'], start); right, dst2 = route(r['right'],start); assert dst == dst2
        text.append(f'theorem route_equality_{i} (p : O0) (x : {labels[start]}) (hp : ValidParameters p) (hx : Valid{labels[start]} p x) : {left} = {right} := by\n  apply {labels[dst]}.ext <;> dsimp [{", ".join(map_names.values())}] <;> first | rfl | (field_simp <;> ring)')
        if len(param_rows) + len(rows[start]) > 12:
            text[-1] = text[-1].split(':= by\n')[0]+':= by\n  fail "Supply a factored route proof"'
    # Short initial searches leave difficult proofs to the agent revision loop.
    for i, block in enumerate(text):
        if block.startswith('theorem '):
            statement, body = block.split(':= by\n', 1)
            text[i] = statement+':= by\n  set_option maxHeartbeats 100000 in\n'+textwrap.indent(body, '  ')
    return '\n'.join(text+['end LeanStaticComposition',''])


def verify_static(candidate, reference, source=None, output_root=None):
    """Use the same complete certificate as the composition notebook."""
    from formalgen.verification import check
    if output_root is None: output_root, source = source, {}
    result = check(candidate, reference, source or {}, 'static_maps', output_root)
    result['forbidden_modules_loaded'] = sorted({'sympy','z3'} & {n.partition('.')[0] for n in sys.modules})
    return result


def _repair_snippet(value):
    if (not isinstance(value, str) or not value.strip() or _REPAIR_FORBIDDEN.search(value)
            or any(token in value for token in
                   ('#', '"', '`', '«', '»', '--', '/-', '-/', '\x00'))):
        raise ValueError(
            "Proof snippets must contain terms and tactics without commands, comments, "
            "metaprograms, or unproved axioms"
        )
    return textwrap.dedent(value).strip() + "\n"


def _repair_fragments(response, original, theorem_names):
    if (set(response) != {"helpers", "proofs"} or not isinstance(response["helpers"], list)
            or not isinstance(response["proofs"], dict)):
        raise ValueError(
            "repair JSON must contain helpers and proofs"
        )
    if set(response["proofs"]) != set(theorem_names):
        raise ValueError(
            "repair proof keys must exactly match failed generated theorem names: "
            + ", ".join(theorem_names)
        )
    declarations = []
    names = set()
    for index, helper in enumerate(response["helpers"]):
        if not isinstance(helper, dict) or set(helper) != {"name", "statement", "proof"}:
            raise ValueError(f"helper {index} must contain name, statement, and proof")
        name = helper["name"]
        if not isinstance(name, str) or not re.fullmatch(r"repair_[A-Za-z0-9_]+", name):
            raise ValueError(f"helper {index} needs a fresh repair_ name")
        if name in names or re.search(
                rf"\b(?:def|theorem|structure|lemma)\s+{re.escape(name)}\b", original):
            raise ValueError(f"helper name {name} is already declared")
        names.add(name)
        statement = _repair_snippet(helper["statement"])
        assignment_prefixes = statement.split(":=")[:-1]
        valid_lets = all(re.search(
            r"\blet\s+[A-Za-z_][A-Za-z0-9_']*"
            r"(?:\s*:\s*[^:=;\n]+)?\s*$",
            prefix,
        ) for prefix in assignment_prefixes)
        if not valid_lets or re.search(r":=\s*by\b|\bby\b", statement):
            raise ValueError("Helper statements cannot contain proofs")
        proof = _repair_snippet(helper["proof"])
        declarations.append(
            "theorem " + name + "\n" + textwrap.indent(statement, "  ").rstrip()
            + " := by\n" + textwrap.indent(proof, "  ")
        )
    proofs = {name: _repair_snippet(response["proofs"][name]) for name in theorem_names}
    return declarations, proofs


def _repair_source(original, response, theorem_names):
    """Replace tactic bodies while preserving every definition and theorem statement."""
    namespaces, declarations, offset = [], {}, 0
    for line in original.splitlines(keepends=True):
        if line.startswith('namespace '): namespaces.append(line.split()[1])
        elif line.startswith('end ') and namespaces and line.split()[1] == namespaces[-1]: namespaces.pop()
        match = re.match(r'^(?:theorem|lemma) (\w+)',line)
        if match:
            qualified = '.'.join(namespaces+[match[1]])
            declarations[qualified] = (offset,'.'.join(namespaces),match[1])
        offset += len(line)
    regions = []
    for key in theorem_names:
        matches = [name for name in declarations if name == key or name.rsplit('.',1)[-1] == key]
        if len(matches) != 1: raise ValueError('Missing or ambiguous generated theorem '+key)
        name = matches[0]; start,namespace,bare = declarations[name]
        proof_start = original.index(':= by\n',start)+len(':= by\n')
        next_command = re.search(r'(?m)^\S',original[proof_start:])
        if next_command is None: raise ValueError('Generated theorem has no protected suffix')
        regions.append(dict(key=key,name=name,start=start,proof_start=proof_start,
            proof_end=proof_start+next_command.start(),namespace=namespace,bare=bare))
    regions.sort(key=lambda row:row['start'])
    assert all(a['proof_end'] <= b['start'] for a,b in zip(regions,regions[1:]))
    helpers,proofs = _repair_fragments(response,original,theorem_names)
    pieces, cursor = [], 0
    for i,row in enumerate(regions):
        pieces.append(original[cursor:row['start']])
        if i == 0 and helpers: pieces.append('\n'.join(helpers)+'\n')
        pieces.append(original[row['start']:row['proof_start']])
        pieces.append(textwrap.indent(proofs[row['key']],'  '))
        cursor = row['proof_end']
    pieces.append(original[cursor:]); repaired = ''.join(pieces)
    exports = [r['name'] for r in regions]+['.'.join(filter(None,[regions[0]['namespace'],h['name']])) for h in response['helpers']]
    statements = {r['key']:original[r['start']:r['proof_start']] for r in regions}
    return repaired,exports,dict(definitions_byte_preserved=True,theorem_statement_byte_preserved=True,
        theorem_statements_byte_preserved=dict.fromkeys(statements,True),
        theorem_statements_sha256={k:_digest(v) for k,v in statements.items()},
        theorem_statement_sha256=_digest(''.join(statements.values())))


def _axioms(compiler_output, exports):
    dependencies = {}
    for name in exports:
        matches = re.findall(
            r"'" + re.escape(name)
            + r"' (?:depends on axioms: \[([^]]*)\]|(does not depend on any axioms))",
            compiler_output, re.S,
        )
        if len(matches) == 1:
            dependencies[name] = [
                axiom.strip() for axiom in matches[0][0].split(",") if axiom.strip()
            ]
    return dependencies


def repair_static_proof(candidate, reference, source, verification, response, output_root):
    """Apply proof replacements using the shared verification rules."""
    from formalgen.verification import repair_proof
    return repair_proof(candidate, reference, source or {}, verification, response, output_root)


def verify_static_isolated(candidate, reference, source, output_root):
    """Run the Lean-only verifier in a clean Python process."""
    out = Path(output_root)
    out.mkdir(parents=True, exist_ok=True)
    inputs = {
        "candidate": candidate,
        "reference": reference,
        "source": source,
    }
    paths = {}
    for name, value in inputs.items():
        paths[name] = out / f"{name}.json"
        paths[name].write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    process = subprocess.run(
        [sys.executable, "-I", "-S", str(Path(__file__).resolve()),
         str(paths["candidate"]), str(paths["reference"]), str(out), str(paths["source"])],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
    )
    if process.returncode != 0:
        raise RuntimeError(process.stdout + process.stderr)
    return json.loads((out / "verification.json").read_text())


def _artifact_record(audit, role):
    return next(row for row in audit["artifact_bindings"] if row["role"] == role)


def _artifact_sha(audit, role):
    return _artifact_record(audit, role)["sha256"]


def _artifact_matches(audit, role, value):
    record = _artifact_record(audit, role)
    path = Path(record["path"])
    return (record.get("declared_hash_match") is True and path.is_file()
            and _digest(path.read_bytes()) == record["sha256"]
            and json.loads(path.read_text()) == value)


def repair_failure(api, candidate, reference, source, verification, folder, study,
                   llm_model="gpt-6.1-sol"):
    """Run the shared LLM loop for repairing failed Lean proofs."""
    from formalgen.composition import repair_proof_failure
    return repair_proof_failure(api,candidate,reference,source,verification,folder,study,llm_model)


def main(candidate_path, reference_path, output_root, source_path=None):
    candidate = json.loads(Path(candidate_path).read_text())
    reference = json.loads(Path(reference_path).read_text())
    source = json.loads(Path(source_path).read_text()) if source_path else None
    result = (verify_static(candidate, reference, source, Path(output_root))
              if source_path else verify_static(candidate, reference, Path(output_root)))
    print(json.dumps({"status": result["status"],
                      "forbidden_modules_loaded": result["forbidden_modules_loaded"]}))


if __name__ == "__main__":
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
    sys.meta_path.insert(0,_DenyExternalSolvers())
    main(*sys.argv[1:])
