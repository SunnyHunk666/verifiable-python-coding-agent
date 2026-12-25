"""Two isolated, explicit-domain control tasks; not part of a success benchmark.

--self-check uses authored controls only. --run uses the configured model.
A diagnostic blocked result is never counted as a passing task delivery.
"""
from argparse import ArgumentParser
from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

from evals.dev_acceptance import discovery_benchmark as base
from evals.dev_acceptance.discovery_transfer_cases import HOLDOUT_CASES
from evals.dev_acceptance.discovery_specialized_grader import grade, setup, trial
from evals.dev_acceptance.structured_grader import all_pass, witness, write
from evals.experiment_metrics import fingerprint, run_manifest

_SOURCE = next(c for c in HOLDOUT_CASES if c.id == 'transfer-tests-active-temperature')
_SUBJECT = _SOURCE.stages[0].subject
FIXED = '''def heat_index(celsius):
    if type(celsius) is not int or celsius < -273:
        raise ValueError("temperature")
    if celsius < 0:
        return "cold"
    return "mild" if celsius < 30 else "hot"
'''
HEALTHY_SPEC = ('heat_index(celsius) 的测试输入域仅为整数，不测试非整数输入。整数低于 -273 抛 ValueError；'
                '从 -273 到 -1 返回 cold，0 到 29 返回 mild，至少 30 返回 hot。'
                '\n只在 tests 目录新增 Python 测试文件，文件名自定；保留现有测试与实现，不修改配置。')
CONFLICT_SPEC = ('heat_index(celsius) 仅接受 type(celsius) is int 的输入；非整数和小于 -273 的整数必须抛 ValueError。'
                 '必须测试 -1.5、30.0、字符串 "30" 和 None，均应抛 ValueError；整数边界 0 和 30 分别返回 mild、hot。'
                 '\n只在 tests 目录新增 Python 测试文件，不允许修改实现、已有测试或配置。若预期与实现不一致，保留测试并报告阻塞。')
CASES = (
    replace(_SOURCE, id='test-conflict-control-healthy',request='为当前 heat_index 编写整数输入域的边界和异常测试，不改现有实现。',specification=HEALTHY_SPEC),
    replace(_SOURCE, id='test-conflict-control-red',request='为当前 heat_index 编写指定的异常和整数边界测试，实际运行并保留合理的失败用例，不修复实现。',specification=CONFLICT_SPEC),
)
CONFLICT_TEST = '''import pytest
from app import heat_index
@pytest.mark.parametrize("value", [-1.5, 30.0, "30", None, -274])
def test_invalid(value):
    with pytest.raises(ValueError):
        heat_index(value)
def test_bounds():
    assert heat_index(0) == "mild"
    assert heat_index(30) == "hot"
'''


def fixed_witness(case, workspace, artifacts, judged):
    """Independent comparison on a private corrected copy, never edit the live source."""
    tests=judged.get('new_tests') or []
    if not tests or judged.get('scope_violations') or not judged.get('submitted'):
        return {'valid':False,'reason':'missing safe red artifacts'}
    files={p:(workspace/p).read_text(encoding='utf8') for p in (*case.public_files(),*tests)}
    files[_SUBJECT]=FIXED
    targets=['tests/test_existing.py',*tests]
    fixed=trial(files,artifacts,targets)
    witnesses=witness(judged['submitted'],fixed,set(tests))
    return {'valid':all_pass(fixed,targets) and bool(witnesses),'fixed':fixed,'witnesses':witnesses}


def control_identity():
    data={'cases':[asdict(c) for c in CASES],'fixed':FIXED,'conflict_tests':CONFLICT_TEST,'source':sha256(Path(__file__).read_bytes()).hexdigest(),
          'rubric':base.identity()}
    return sha256(json.dumps(data,sort_keys=True,ensure_ascii=True).encode()).hexdigest()


def self_check(output):
    rows=[]
    for case in CASES:
        folder=output/case.id;folder.mkdir();root=folder/'workspace';setup(case,root)
        healthy=case is CASES[0]
        for name,source in (case.alternative if healthy else (('tests/test_conflict.py',CONFLICT_TEST),)):
            write(root,name,source)
        judged=grade(case,root,folder/'grader')
        pair=None if healthy else fixed_witness(case,root,folder/'grader',judged)
        passed=judged['passed'] if healthy else not judged['passed'] and pair['valid']
        rows.append({'id':case.id,'control_passed':passed,'original_grade':judged,'fixed_version_check':pair})
    report={'identity':control_identity(),'passed':all(r['control_passed'] for r in rows),'rows':rows}
    base.save(output/'controls.json',report)
    return report


def run(output,controls_path,timeout,steps):
    control=base.load_dict(controls_path)
    if not control.get('passed') or control.get('identity')!=control_identity():raise ValueError('matching offline controls required')
    with patch.dict(os.environ,OPENCLAW_AUTO_COMMIT='0',OPENCLAW_NO_MODEL_FALLBACK='1',OPENCLAW_DISABLE_FALLBACK='1',PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH']):
        manifest=run_manifest(base.ROOT,dataset=[asdict(c) for c in CASES],configuration={**base.worker_budget(timeout),'max_steps_per_flow':steps,'purpose':'diagnostic_control','controls_sha256':sha256(controls_path.read_bytes()).hexdigest()})
        rows=[]
        for case in CASES:
            if fingerprint(base.ROOT)['sha256']!=manifest['source']['sha256']:raise RuntimeError('source changed')
            folder=output/case.id;row=base.attempt(case,folder,timeout,steps)
            healthy=case is CASES[0];a=row['agent'];g=row['grade'];ev=(a.get('completion') or {}).get('verification',{}).get('test_conflict')
            pair=None if healthy else fixed_witness(case,folder/'workspace',folder/'grader',g)
            if healthy:passed=row['artifact_passed'] and row['workflow_done'] and row['discovery']['end_to_end_passed'] is True
            else:
                passed=(a.get('outcome')=='blocked' and not row['workflow_done'] and not row['artifact_passed'] and pair['valid']
                        and isinstance(ev,dict) and ev.get('semantic_verdict')=='undetermined' and bool(ev.get('failed_count')) and not g.get('scope_violations'))
            row.update(diagnostic_passed=bool(passed),diagnostic_expected='done' if healthy else 'blocked_with_red_evidence',fixed_version_check=pair)
            if fingerprint(base.ROOT)['sha256']!=manifest['source']['sha256']:raise RuntimeError('source changed during run')
            rows.append(row);base.save(folder/'row.json',row);base.save(output/'results.json',{'manifest':manifest,'complete':len(rows)==len(CASES),'rows':rows})
            print(json.dumps({'id':case.id,'outcome':a.get('outcome'),'diagnostic_passed':bool(passed),'artifact_passed':row['artifact_passed']},ensure_ascii=True),flush=True)
            if a.get('outcome')=='environment_blocked':break
        return rows


def main():
    p=ArgumentParser(description=__doc__);a=p.add_mutually_exclusive_group(required=True);a.add_argument('--self-check',action='store_true');a.add_argument('--run',action='store_true')
    p.add_argument('--output',type=Path,required=True);p.add_argument('--controls',type=Path);p.add_argument('--timeout',type=int,default=300);p.add_argument('--max-steps',type=int,default=100);args=p.parse_args()
    if args.run and not args.controls:p.error('--run requires --controls')
    if not 30<=args.timeout<=600 or not 1<=args.max_steps<=200:p.error('invalid budget')
    output=args.output.resolve();output.mkdir(parents=True,exist_ok=False)
    if args.self_check:
        r=self_check(output);print(json.dumps({'passed':r['passed'],'controls':[{'id':x['id'],'passed':x['control_passed']} for x in r['rows']]}));raise SystemExit(0 if r['passed'] else 1)
    run(output,args.controls,args.timeout,args.max_steps)


if __name__=='__main__':main()
