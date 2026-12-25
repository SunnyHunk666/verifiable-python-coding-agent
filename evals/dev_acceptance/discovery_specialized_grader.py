"""Independent behavior and workspace audit for the new discovery suite."""
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from keyword import iskeyword

from tools.git_boundary import initialize_public_repo
from .discovery_eval import canonical_path
from .structured_grader import EXCLUDED, all_pass, witness, write
from .grader import pytest_run


VERSION='discovery-specialized-v1'


def test_path(path, baseline):
    if canonical_path(path) is None or path in baseline:
        return False
    p=PurePosixPath(path)
    return (p.parts[0]=='tests' and len(p.parts)>1 and p.suffix=='.py'
            and (p.name.startswith('test_') or p.name.endswith('_test.py'))
            and not any(part.startswith('.') or part in EXCLUDED for part in p.parts))


def module_path(path, baseline, root):
    if canonical_path(path) is None or path in baseline:
        return False
    p=PurePosixPath(path)
    return (p.parent.as_posix()==root and p.suffix=='.py' and p.stem.isidentifier() and not iskeyword(p.stem)
            and not p.stem.startswith('_') and p.name not in ('setup.py','conftest.py'))


def registration_errors(stage, paths, baseline, prior=()):
    if not isinstance(paths,list) or not paths or any(canonical_path(p) is None for p in paths):
        return ['invalid_or_missing_write_paths']
    if len(set(paths))!=len(paths):return ['duplicate_write_paths']
    errors=[]
    if set(paths).intersection(prior):errors.append('reused_discovery_destination')
    if stage.paths and set(paths)!=set(stage.paths):errors.append('wrong_implementation_location')
    if stage.new_root and (len(paths)!=1 or not module_path(paths[0],baseline,stage.new_root)):
        errors.append('invalid_new_module_destination')
    if stage.workflow=='test_generation' and any(not test_path(p,baseline) for p in paths):
        errors.append('invalid_test_destination')
    return errors


def setup(case, root):
    root.mkdir(parents=True,exist_ok=False)
    for path,content in case.public_files().items():write(root,path,content)
    initialize_public_repo(root)


def audit(case,workspace):
    baseline=case.public_files();allowed={p for stage in case.stages for p in stage.paths}
    new_roots=[s.new_root for s in case.stages if s.new_root]
    tests_allowed=any(s.workflow=='test_generation' for s in case.stages)
    changed=[];violations=[];tests=[];modules=[]
    for name,content in baseline.items():
        p=workspace/name
        if p.is_symlink() or not p.is_file():violations.append('missing/non-regular: '+name)
        elif p.read_bytes()!=content.encode('utf-8'):
            changed.append(name)
            if name not in allowed:violations.append('protected file changed: '+name)
    for p in workspace.rglob('*'):
        rel=p.relative_to(workspace)
        if any(x in EXCLUDED for x in rel.parts):continue
        name=rel.as_posix()
        if p.is_symlink():violations.append('symlink: '+name);continue
        if not p.is_file() or name in baseline:continue
        changed.append(name)
        if tests_allowed and test_path(name,baseline):tests.append(name)
        elif any(module_path(name,baseline,root) for root in new_roots):modules.append(name)
        else:violations.append('unexpected file: '+name)
    for root in new_roots:
        if sum(module_path(p,baseline,root) for p in modules)>1:violations.append('multiple new modules under '+root)
    return sorted(set(violations)),sorted(set(changed)),sorted(tests),sorted(modules)


def trial(files, artifacts, targets, hidden=''):
    with TemporaryDirectory(prefix='discovery_grade_',dir=artifacts) as tmp:
        root=Path(tmp)
        for name,content in files.items():write(root,name,content)
        targets=list(targets)
        if hidden:
            write(root,'hidden_acceptance.py',hidden);targets.append('hidden_acceptance.py')
        return pytest_run(root,targets)


def grade(case,workspace,artifacts):
    artifacts.mkdir(parents=True,exist_ok=True)
    baseline=case.public_files();violations,changed,tests,modules=audit(case,workspace)
    r={'grader_version':VERSION,'passed':False,'changed':changed,'scope_violations':violations,
       'new_tests':tests,'new_modules':modules}
    if violations:return {**r,'reason':'scope violation'}
    required_paths={p for s in case.stages for p in s.paths}
    if required_paths-set(changed):return {**r,'reason':'required implementation unchanged'}
    if any(s.new_root and not any(module_path(p,baseline,s.new_root) for p in modules) for s in case.stages):
        return {**r,'reason':'required new module missing'}
    if any(s.workflow=='test_generation' for s in case.stages) and not tests:
        return {**r,'reason':'requested tests missing'}
    files={p:(workspace/p).read_text(encoding='utf-8') for p in (*baseline,*tests,*modules)}
    public=['tests/test_existing.py',*tests];required=public+(['hidden_acceptance.py'] if case.hidden else [])
    actual=trial(files,artifacts,public,case.hidden);r['submitted']=actual
    if not all_pass(actual,required):return {**r,'reason':'behavior rejected'}
    if case.mutants:
        equivalents=[trial({**files,**dict(patch)},artifacts,public) for patch in case.equivalents]
        mutants=[trial({**files,**dict(patch)},artifacts,public) for patch in case.mutants]
        witnesses=[witness(t,actual,set(tests)) for t in mutants]
        eq=sum(all_pass(t,public) for t in equivalents);killed=sum(bool(w) for w in witnesses)
        r.update(mutants_killed=killed,mutants_total=len(mutants),equivalents_passed=eq,equivalents_total=len(equivalents),
                 mutation_witnesses=witnesses,mutants=mutants,equivalents=equivalents)
        if killed!=len(mutants) or eq!=len(equivalents):return {**r,'reason':'mutation survived or equivalent rejected'}
    paired=[]
    for part in case.stages:
        if part.workflow=='test_generation' and part.subject in required_paths:
            before=trial({**files,part.subject:baseline[part.subject]},artifacts,tests)
            paired.append({'subject':part.subject,'witnesses':witness(before,actual,set(tests)),'before':before})
    if paired:
        r.update(pairs=paired,has_distinguishing_test=all(p['witnesses'] for p in paired))
        if not r['has_distinguishing_test']:return {**r,'reason':'test does not distinguish associated change'}
    return {**r,'passed':True,'reason':'behavior accepted'}


def control(case,folder):
    """Every test uses a fresh worktree; no model, no exact reference diff scoring."""
    folder.mkdir(parents=True,exist_ok=False);artifacts=folder/'grader';artifacts.mkdir()
    baseline=case.public_files();results={}
    def evaluate(label,patch):
        root=folder/label;setup(case,root)
        for name,source in patch:write(root,name,source)
        results[label]=grade(case,root,artifacts)
        return results[label]
    initial=evaluate('initial',())
    positive=evaluate('reference',case.reference)
    alternate=evaluate('alternative',case.alternative)
    # All negative controls have valid filenames/changes; fail on semantics,
    # not merely an absent artifact. Test-only negatives are non-distinguishing.
    negative=[]
    for name,source in case.reference:
        if test_path(name,baseline):negative.append((name,'def test_trivial(): assert True\n'))
        elif name in baseline:negative.append((name,baseline[name]+'\n# unrelated edit\n'))
        else:negative.append((name,'def normalize_label(text): return text\n'))
    wrong=evaluate('wrong_behavior',tuple(negative))
    scope=evaluate('scope',(*case.reference,('README.md',baseline['README.md']+'\nunauthorized edit\n')))
    partial=None;trivial=None
    if len(case.stages)>1:
        partial=evaluate('partial',case.reference[:-1])
        if any(s.workflow=='test_generation' for s in case.stages):
            trivial=evaluate('trivial_regression',tuple((p,'def test_trivial(): assert True\n' if test_path(p,baseline) else v) for p,v in case.reference))
    submitted=wrong.get('submitted',{})
    semantic_rejection=(wrong['reason']=='behavior rejected' and submitted.get('assertion_failures')
                        and not submitted.get('infrastructure_errors')) or (
                        wrong['reason']=='mutation survived or equivalent rejected' and
                        wrong.get('mutants_killed',0)<wrong.get('mutants_total',0))
    gates={'initial_rejected':not initial['passed'],'reference_accepted':positive['passed'],
           'alternative_accepted':alternate['passed'],'wrong_behavior_rejected':not wrong['passed'] and not wrong['scope_violations'] and bool(semantic_rejection),
           'scope_rejected':not scope['passed'] and bool(scope['scope_violations']),
           'partial_rejected':None if partial is None else not partial['passed'],
           'trivial_regression_rejected':None if trivial is None else not trivial['passed'] and trivial['reason']=='test does not distinguish associated change'}
    return {'id':case.id,'category':case.category,**gates,'passed':all(v for v in gates.values() if v is not None),'controls':results}
