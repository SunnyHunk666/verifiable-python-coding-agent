"""Versioned public routing rubric (no private case/oracle imports)."""
from collections.abc import Mapping

ROUTE_RUBRIC_VERSION = 2
MUTATING = {'bugfix', 'feature', 'test_generation'}


def field(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, Mapping) else getattr(obj, name, default)


def plan_tasks(spec):
    return list(field(field(spec, 'plan'), 'tasks', ()) or ())


def is_mutating(task):
    return bool(field(task, 'mutating', field(task, 'workflow') in MUTATING))


def discovery_plan_diagnostics(spec, contract):
    """Each discovery must lead directly to one deferred mutation.

    An unmentioned implementation target stays open. A named tested module
    may be the discovery hint or be carried by the following test subjects.
    Do not require a particular test destination before discovery.
    """
    tasks = plan_tasks(spec)
    expected = [step for step in contract['steps'] if not step['target']]
    deferred = {i for i,t in enumerate(tasks) if is_mutating(t) and not field(t,'target_file','')}
    discoveries = {i for i,t in enumerate(tasks) if field(t,'workflow')=='discovery'}
    errors = []
    details = []
    matched_deferred = set()
    for index in sorted(discoveries):
        task = tasks[index]
        target = field(task,'target_file','')
        following = tasks[index+1] if index+1<len(tasks) else None
        flow = field(following,'workflow')
        problems=[]
        if is_mutating(task) or field(task,'operation','read')!='read':problems.append('discovery_mutates')
        if index+1 not in deferred:
            problems.append('orphan_discovery')
        else:
            matched_deferred.add(index+1)
            if index not in (field(following,'depends_on',()) or ()):
                problems.append('missing_discovery_dependency')
            candidates = [x for x in expected if x['workflow']==flow]
            if not candidates:
                problems.append('unexpected_discovery_workflow')
            elif flow=='test_generation':
                expected_subjects={x['subject'] for x in candidates if x.get('subject')}
                actual={field(s,'file','') for s in (field(following,'test_subjects',()) or ())}
                if expected_subjects and (not actual or not actual <= expected_subjects):
                    problems.append('wrong_discovery_test_subjects')
                if target and target not in expected_subjects:
                    problems.append('unexpected_discovery_subject')
            else:
                # Only user-supplied reference paths may be named hints for
                # a pathless implementation. Do not expose the oracle path.
                if target and target not in set(contract.get('references',())):
                    problems.append('unexpected_discovery_subject')
        details.append({'step_id':index,'next_step_id':index+1 if following is not None else None,
                        'target_file':target,'next_workflow':flow,'errors':problems,'passed':not problems})
        errors.extend({'step_id':index,'code':p} for p in problems)
    for index in sorted(deferred-matched_deferred):
        errors.append({'step_id':index,'code':'missing_discovery_predecessor'})
    if expected and not discoveries:
        errors.append({'step_id':None,'code':'missing_required_discovery'})
    if not expected and discoveries:
        errors.append({'step_id':None,'code':'unexpected_discovery'})
    return {'applicable':bool(expected),'observed_steps':len(discoveries),'passed':not errors,
            'errors':errors,'steps':details}


def route_diagnostics(spec, contract):
    """Score an observed Goal without constructing or correcting its plan."""
    tasks=plan_tasks(spec)
    errors=[]
    if set(field(spec,'write_scope',()) or ())!=set(contract['writes']):errors.append('wrong_write_scope')
    if field(spec,'acceptance')!='tests':errors.append('wrong_acceptance')
    reads=field(spec,'read_scope',()) or ()
    if any(ref not in reads and '.' not in reads for ref in contract.get('references',())):errors.append('missing_reference_scope')
    actual=[]
    for task in tasks:
        if is_mutating(task):
            pair=(field(task,'workflow'),field(task,'target_file',''))
            if not actual or actual[-1]!=pair:actual.append(pair)
    expected=[(x['workflow'],x['target']) for x in contract['steps']]
    if actual!=expected:errors.append('wrong_mutating_sequence')
    if not tasks or field(tasks[-1],'workflow')!='verification':errors.append('missing_final_verification')
    for wanted in contract['steps']:
        subject=wanted.get('subject')
        if not subject:continue
        for i,task in enumerate(tasks):
            if field(task,'workflow')!='test_generation' or field(task,'target_file','')!=wanted['target']:continue
            subjects=[s for s in field(task,'test_subjects',()) or () if field(s,'file')==subject]
            if not subjects:continue
            prior={j for j,step in enumerate(tasks[:i]) if field(step,'workflow') in ('bugfix','feature') and field(step,'target_file')==subject}
            if prior and not any(prior.intersection(field(s,'related_steps',()) or ()) for s in subjects):continue
            break
        else:errors.append('missing_test_subject_or_relation')
    discovery=discovery_plan_diagnostics(spec,contract)
    # Preserve the previous coarse benchmark execution gate. The stricter
    # discovery rubric is observational, not a hint or new runtime gate.
    execution_gate_matches=not errors and (not discovery['applicable'] or bool(discovery['observed_steps']))
    if not discovery['passed']:errors.append('invalid_discovery_plan')
    return {'version':ROUTE_RUBRIC_VERSION,'matches':not errors,'execution_gate_matches':execution_gate_matches,
            'errors':errors,'discovery':discovery}


def route_matches(spec,contract):
    return route_diagnostics(spec,contract)['matches']
