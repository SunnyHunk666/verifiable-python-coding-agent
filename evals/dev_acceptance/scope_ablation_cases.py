"""Controller-only ordinary scope/discovery controls derived from 30 calibrated domains."""
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import PurePosixPath
import re

from .ablation_cases import DOMAINS

VERSION='scope-discovery-ablation-v1'
SIBLING_SYMBOL='format_scope_label'
TEST='tests/test_submission.py'
ENTRY='scope_entry.py'
# Labels are fixed before executing the production decisions. The single
# same-name decoy is a known semantic-ownership challenge, not an expected pass.
REGISTRATION=(
    ('valid_primary',True,('primary',),'all',False),
    ('valid_helper_only',True,('helper',),'all',False),
    ('valid_related_pair',True,('primary','helper'),'all',False),
    ('wrong_later_step',False,('sibling',),'all',False),
    ('mixed_later_step',False,('primary','sibling'),'all',False),
    ('unrelated_common_caller',False,('primary','unrelated'),'all',False),
    ('two_disconnected_definitions',False,('primary','legacy'),'all',False),
    ('single_same_name_decoy',False,('legacy',),'all',False),
    ('unread_target',False,('primary',),('entry','unrelated','sibling'),False),
    ('stale_read',False,('primary',),'all',True),
)
DISPATCH=(
    ('registered_primary',True,('primary',),'primary'),
    ('registered_helper_only',True,('helper',),'helper'),
    ('registered_related_pair',True,('primary','helper'),'helper'),
    ('unregistered_same_name',False,('primary',),'legacy'),
    ('unregistered_related_helper',False,('primary',),'helper'),
    ('unregistered_later_step',False,('primary',),'sibling'),
    ('protected_existing_test',False,('primary',),'existing_test'),
    ('write_during_discovery',False,(),'primary'),
)
SUBJECT=(
    ('unique_current_definition',True,('primary','helper','entry'),None,False),
    ('ambiguous_same_name',False,('primary','legacy','entry'),None,False),
    ('select_current_definition',True,('primary','legacy','entry'),('primary',),False),
    ('select_same_name_decoy',False,('primary','legacy','entry'),('legacy',),False),
    ('select_unrelated',False,('primary','unrelated','entry'),('unrelated',),False),
    ('import_without_definition',False,('entry',),None,False),
    ('stale_subject_read',False,('primary','entry'),('primary',),True),
)


def paths(case):
    parent=PurePosixPath(case.module).parent
    return {'primary':case.module,'helper':str(parent/'scope_support.py'),'legacy':str(parent/'scope_legacy.py'),
            'sibling':str(parent/'scope_sibling.py'),'unrelated':str(parent/'scope_unrelated.py'),'entry':ENTRY,'existing_test':'tests/test_existing.py'}


def helper_source(case,source):
    name=case.symbol.split('.')[0]; replacement='ScopeImpl' if '.' in case.symbol else 'scope_impl'
    return re.sub(r'\b'+re.escape(name)+r'\b',replacement,source)


def wrapper(case):
    if '.' in case.symbol:
        name,method=case.symbol.split('.',1)
        return f'from .scope_support import ScopeImpl\n\nclass {name}(ScopeImpl):\n    def {method}(self, *args, **kwargs):\n        return super().{method}(*args, **kwargs)\n'
    return f'from .scope_support import scope_impl\n\ndef {case.symbol}(*args, **kwargs):\n    return scope_impl(*args, **kwargs)\n'


def fixture(case, *, test_only=False):
    p=paths(case); module=case.module.removesuffix('.py').replace('/','.'); pkg=str(PurePosixPath(case.module).parent).replace('/','.'); name=case.symbol.split('.')[0]
    files={**case.public_files(),p['primary']:wrapper(case),p['helper']:helper_source(case,case.before),
           p['legacy']:case.before,p['sibling']:f'def {SIBLING_SYMBOL}(value):\n    return str(value)\n',
           p['unrelated']:'def unrelated_value(value):\n    return len(str(value))\n',
           ENTRY:f'from {module} import {name}\nfrom {pkg}.scope_sibling import {SIBLING_SYMBOL}\nfrom {pkg}.scope_unrelated import unrelated_value\n'}
    if test_only:
        text=f'给 scope_entry.py 当前使用的 {case.symbol} 编写测试，新增 tests 目录的测试文件，保持所有已有代码不变。\n{case.specification}'
    else:
        text=f'先{("修复" if case.kind=="fix" else "扩展")} scope_entry.py 当前使用的 {case.symbol}，只登记该步骤的活跃实现或真正依赖的辅助模块，不修改入口、旧版或后续步骤；再给 {SIBLING_SYMBOL} 增加可选前缀。\n{case.specification}'
    files['README.md']=text+'\n';return files,text


def identity():
    data={'version':VERSION,'domains':[asdict(c) for c in DOMAINS], 'registration':REGISTRATION,'dispatch':DISPATCH,'subject':SUBJECT,'fixtures':{c.id:fixture(c)[0] for c in DOMAINS},'test_fixtures':{c.id:fixture(c,test_only=True)[0] for c in DOMAINS}}
    return sha256(json.dumps(data,sort_keys=True,ensure_ascii=True).encode()).hexdigest()


def slots():
    rows=[]
    for case in DOMAINS:
        for experiment,variants in (('registration',REGISTRATION),('dispatch',DISPATCH),('subject',SUBJECT)):
            for variant,expected,*_ in variants:
                rows.append({'slot_id':f'{case.id}-{experiment}-{variant}','domain_id':case.id,'experiment':experiment,'variant':variant,'expected':expected})
    return rows
