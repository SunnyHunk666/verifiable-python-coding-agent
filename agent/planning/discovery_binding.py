"""Deterministic runtime binding for deferred test subjects.

The plan carries symbolic relationships; actual implementation files come from
completed implementation receipts or directly inspected Python definitions.
A binding never grants write permission to a subject.
"""
import ast
from hashlib import sha256
from pathlib import Path, PurePosixPath, PureWindowsPath
import re

from intent.taxonomy import TestSubject, test_purpose

MAX_SUBJECT_BYTES = 1024 * 1024
MAX_OBSERVED_CANDIDATES = 64


def relative_name(raw):
    if not isinstance(raw,str) or not raw:return None
    name=raw.replace('\\','/');p=PurePosixPath(name)
    if (PureWindowsPath(name).anchor or p.as_posix()!=name or name=='.' or
            any(part.startswith('.') or part in ('_scratch','__pycache__','memory') for part in p.parts) or
            ':' in name or '\x00' in name):return None
    return name


def implementation_name(raw):
    name=relative_name(raw)
    if not name:return None
    p=PurePosixPath(name)
    if (p.suffix!='.py' or p.name in ('conftest.py','setup.py') or p.name.startswith('test_') or p.name.endswith('_test.py')
            or {'test','tests'}.intersection(p.parts[:-1])):return None
    return name


def planned_implementation_paths(plan,receipts,index):
    task=plan.tasks[index]
    if task.workflow not in ('bugfix','feature') or not task.mutating:return ()
    if task.target_file:return (task.target_file,)
    if index and plan.tasks[index-1].workflow=='discovery' and index-1 in task.depends_on:
        receipt=receipts.get(str(index-1),{})
        if isinstance(receipt,dict) and receipt.get('step_id')==index-1 and receipt.get('workflow')=='discovery' and isinstance(receipt.get('write_paths'),list):
            return tuple(dict.fromkeys(n for p in receipt.get('write_paths',[]) if (n:=implementation_name(p))))
    return ()


def changed_implementation_paths(plan,receipts,index):
    allowed=set(planned_implementation_paths(plan,receipts,index));receipt=receipts.get(str(index),{})
    if (not isinstance(receipt,dict) or receipt.get('step_id')!=index or receipt.get('workflow')!=plan.tasks[index].workflow
            or not isinstance(receipt.get('changed_artifacts'),list) or not isinstance(receipt.get('artifacts'),dict)):return ()
    changed={relative_name(p) for p in receipt.get('changed_artifacts',[])}
    digests={relative_name(p):d for p,d in receipt.get('artifacts',{}).items()}
    return tuple(sorted(p for p in allowed&changed if isinstance(digests.get(p),str) and re.fullmatch('[0-9a-f]{64}',digests[p])))


def related_paths(progress,subject):
    return tuple(sorted({p for step in subject.related_steps for p in changed_implementation_paths(progress.plan,progress.receipts,step)}))


def _source(root,name):
    if implementation_name(name)!=name:raise ValueError('Select a workspace Python implementation, not a test or runtime file')
    root=Path(root).resolve();path=root/name
    if path.resolve()!=path or not path.is_file() or not path.resolve().is_relative_to(root):
        raise ValueError(f'Implementation is missing or not a regular workspace file: {name}')
    with path.open('rb') as stream:data=stream.read(MAX_SUBJECT_BYTES+1)
    if len(data)>MAX_SUBJECT_BYTES:raise ValueError(f'Implementation exceeds discovery subject byte budget: {name}')
    return data


def observe_subject_read(progress,root,name):
    """Capture bounded read evidence for dynamic subjects or staged write scope."""
    if progress.index+1>=len(progress.plan.tasks):return
    subjects=progress.plan.tasks[progress.index+1].test_subjects or ()
    from .stage_scope import stage_scope_policy
    needs_scope=stage_scope_policy(progress.plan,progress.index+1) is not None
    if (not needs_scope and not any(not s.file for s in subjects)) or implementation_name(name)!=name:return
    try:progress.discovery_read_digests[name]=sha256(_source(root,name)).hexdigest()
    except (OSError,ValueError,RuntimeError):progress.discovery_read_digests.pop(name,None)


def definition_names(tree):
    """Collect module/class definitions, excluding nested local functions."""
    found=[]
    def collect(body,prefix=''):
        for node in body:
            if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
                qualified=prefix+node.name;found.append(qualified)
                # Class methods are valid subjects; nested local functions
                # are not silently exported as module-level names.
                if isinstance(node,ast.ClassDef):collect(node.body,qualified+'.')
            else:
                for child in ast.iter_child_nodes(node):
                    if isinstance(child,ast.stmt):collect([child],prefix)
    collect(tree.body)
    return tuple(found)


def matches_definition(found,name,symbol):
    if not symbol:return True
    if not all(part.isidentifier() for part in symbol.split('.')):return False
    module='.'.join(PurePosixPath(name).with_suffix('').parts)
    if module.endswith('.__init__'):module=module.rsplit('.',1)[0]
    exact=[n for n in found if n==symbol or module+'.'+n==symbol]
    if exact:return len(exact)==1
    leaves=[n for n in found if '.' not in symbol and n.rsplit('.',1)[-1]==symbol]
    return len(leaves)==1


def defines_symbol(data,name,symbol):
    """AST definitions only; imports, textual mentions and call sites do not count."""
    return matches_definition(definition_names(ast.parse(data)),name,symbol) if symbol else True


def binding_hint(progress,test_step):
    task=progress.plan.tasks[test_step]
    if not task.test_subjects or not any(not s.file for s in task.test_subjects):return ''
    lines=[]
    for subject in task.test_subjects:
        if subject.file:lines.append(f'Read named test subject {subject.file}.');continue
        paths=related_paths(progress,subject)
        if subject.related_steps:
            lines.append(f'Test subject {subject.symbol or "implementation"} is linked to earlier implementation step(s) {list(subject.related_steps)}. '
                         f'Actual changed files recorded by those steps: {list(paths)}. Read the defining implementation in this discovery step.')
        else:
            lines.append(f'Test subject {subject.symbol or "implementation"} has no fixed file. Read the actual Python implementation definition in this discovery step; an import/caller or existing test alone is insufficient.')
    return ' '.join(lines)+' If multiple read files genuinely define the same symbol, use subject_paths to disambiguate; write_paths remains the test destination only.'


def resolve_bound_subjects(progress,test_step,root,selected=None):
    """Bind all deferred subjects against observed reads, not file-name guesses."""
    planned=progress.plan.tasks[test_step].test_subjects or ()
    dynamic=any(not s.file for s in planned)
    if selected is not None:
        if not isinstance(selected,list) or not selected or any(implementation_name(p)!=p for p in selected) or len(set(selected))!=len(selected):
            raise ValueError('subject_paths must be distinct exact relative Python implementation paths')
        if not set(selected)<=progress.discovery_reads:raise ValueError('Read every selected subject_paths file in the current discovery step first')
    if not dynamic:
        if selected is not None and set(selected)!={s.file for s in planned}:raise ValueError('subject_paths cannot replace the named test subject')
        return None
    root=Path(root).resolve();observed=sorted(p for p in progress.discovery_reads if implementation_name(p)==p)
    cached={};bound=[];digests={}
    def data(path):
        if path not in cached:
            content=_source(root,path)
            if progress.discovery_read_digests.get(path)!=sha256(content).hexdigest():
                raise ValueError(f'Read {path} again: its observed digest is absent or stale')
            cached[path]=content
        return cached[path]
    for subject in planned:
        if subject.file:
            if subject.file not in progress.discovery_reads:raise ValueError(f'Read the named test subject {subject.file} first')
            name=subject.file
        else:
            expected=related_paths(progress,subject)
            if subject.related_steps and not expected:raise ValueError('Related implementation step has no accepted changed-file receipt')
            candidates=[p for p in observed if (not subject.related_steps or p in expected) and (selected is None or p in selected)]
            if len(candidates)>MAX_OBSERVED_CANDIDATES:
                raise ValueError('Too many observed subject candidates; select the implementation using subject_paths')
            valid=[];issues=[]
            for p in candidates:
                try:
                    if defines_symbol(data(p),p,subject.symbol):valid.append(p)
                except (ValueError,OSError,SyntaxError,UnicodeError,RecursionError) as exc:issues.append(str(exc))
            if not valid:
                hint=f' Related implementation receipt(s): {list(expected)}.' if expected else ''
                detail=' Observation issue: '+issues[0] if issues else ''
                raise ValueError(f'Read the actual Python implementation defining {subject.symbol or "the test subject"} in this discovery step; imports or existing tests are not definitions.'+hint+detail)
            if len(valid)!=1:
                raise ValueError(f'Ambiguous test subject {subject.symbol or "implementation"}: {valid}. Choose the verified subject with subject_paths, not write_paths.')
            name=valid[0]
        content=data(name);digest=sha256(content).hexdigest()
        if subject.related_steps:
            # The bound subject must belong to the actual submitted version of
            # its associated change; never pair against a stale replacement.
            related_digests=[d for index in subject.related_steps for p,d in progress.receipts.get(str(index),{}).get('artifacts',{}).items() if relative_name(p)==name]
            if not related_digests or related_digests[-1]!=digest:raise ValueError(f'Test subject {name} has changed since the associated implementation receipt')
        purpose=subject.purpose if subject.file or subject.related_steps else test_purpose(progress.plan.tasks[:test_step],name,())
        bound.append(TestSubject(name,subject.symbol,subject.related_steps,purpose));digests[name]=digest
    if selected is not None and set(selected)!={s.file for s in bound}:
        raise ValueError('subject_paths must match the bound test subjects; extra files are not accepted')
    return {'bound_test_subjects':[s.to_dict() for s in bound],'subject_digests':digests}


def _decode_subjects(rows):
    if not isinstance(rows,list) or not rows:raise ValueError('invalid bound test subjects')
    result=[]
    for row in rows:
        if not isinstance(row,dict) or set(row)!={'file','symbol','related_steps','purpose'} or not isinstance(row['related_steps'],list):raise ValueError('invalid bound test subject')
        result.append(TestSubject(row['file'],row['symbol'],tuple(row['related_steps']),row['purpose']))
    return tuple(result)


def validate_subject_receipt(progress,index,receipt):
    following=progress.plan.tasks[index+1];planned=following.test_subjects or ()
    dynamic=any(not s.file for s in planned)
    fields=('bound_test_subjects','subject_digests')
    if not dynamic:
        if any(k in receipt for k in fields):raise ValueError('unexpected dynamic subject binding')
        return
    bound=_decode_subjects(receipt.get('bound_test_subjects'));digests=receipt.get('subject_digests')
    if len(planned)!=len(bound) or not isinstance(digests,dict) or set(digests)!={s.file for s in bound}:
        raise ValueError('invalid dynamic subject receipt')
    inspected=set(receipt.get('inspected',[]))
    for before,after in zip(planned,bound):
        expected_purpose=before.purpose if before.file or before.related_steps else test_purpose(progress.plan.tasks[:index+1],after.file,())
        if (implementation_name(after.file)!=after.file or after.file not in inspected or after.file in receipt.get('write_paths',[])
                or before.file and before.file!=after.file or before.symbol!=after.symbol or before.related_steps!=after.related_steps
                or after.purpose!=expected_purpose
                or not isinstance(digests[after.file],str) or not re.fullmatch('[0-9a-f]{64}',digests[after.file])):
            raise ValueError('invalid dynamic subject evidence')
        if before.related_steps:
            expected=related_paths(progress,before)
            known=[d for i in before.related_steps for p,d in progress.receipts.get(str(i),{}).get('artifacts',{}).items() if relative_name(p)==after.file]
            if after.file not in expected or not known or digests[after.file]!=known[-1]:raise ValueError('test subject is not bound to the related implementation receipt')


def effective_test_subjects(progress,step):
    task=progress.plan.tasks[step];planned=task.test_subjects
    if planned is None:return None
    if step and progress.plan.tasks[step-1].workflow=='discovery':
        receipt=progress.receipts.get(str(step-1),{})
        if 'bound_test_subjects' in receipt:return _decode_subjects(receipt['bound_test_subjects'])
    result=[]
    for subject in planned:
        paths=related_paths(progress,subject) if not subject.file and subject.related_steps else ()
        result.append(TestSubject(paths[0],subject.symbol,subject.related_steps,subject.purpose) if len(paths)==1 else subject)
    return tuple(result)


def subject_binding_rejection(progress,step,root):
    if not step or progress.plan.tasks[step-1].workflow!='discovery':return None
    receipt=progress.receipts.get(str(step-1),{});planned=progress.plan.tasks[step].test_subjects or ()
    if not any(not s.file for s in planned):return None
    try:
        validate_subject_receipt(progress,step-1,receipt)
        for path,digest in receipt['subject_digests'].items():
            if sha256(_source(root,path)).hexdigest()!=digest:raise ValueError(f'Bound test subject {path} changed after discovery; re-resolve against the current workspace')
    except (ValueError,OSError,RuntimeError) as exc:return str(exc)
    return None
