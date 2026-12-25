"""Frozen candidate cohort for the whole-system ReAct vs contracts comparison.

One selected task per source ID; paired healthy/red tasks are not counted
twice. Subject-specific ablation states remain a separate dataset. No model
calls, no Agent policy differences, and no production code changes here.
"""
from dataclasses import dataclass
from pathlib import Path
from collections import Counter
import json

from .ablation_cases import DOMAINS
from .cases import Case
from .structured_cases import Scenario, SCENARIOS as STRUCTURED
from .discovery_cases import DISCOVERY_CASES
from .discovery_transfer_cases import HOLDOUT_CASES
from .testgen_stability_cases import SCENARIOS as PAIRED

VERSION = 'whole-agent-comparison-v1'
ROOT = Path(__file__).resolve().parents[2]

# Fixed before any whole-agent A/B run. Reduce repeated behavior families
# (not identical in every detail) and exclude a previously documented ambiguous
# input-domain specification. Prior pass/fail is not the selection criterion.
EXCLUDED = {
    'fix-empty-mean': 'empty mean family',
    'tests-tag-parser': 'tag parsing family',
    'structured-tests-rotate': 'rotation family',
    'structured-fix-pagination': 'pagination family',
    'structured-fix-csv-discovery': 'CSV family',
    'transfer-tests-field-selection': 'field selection family',
    'tests-discount': 'discount family',
    'transfer-compound-fix-median': 'median family',
    'transfer-feature-chunks': 'chunking family',
    'transfer-tests-active-temperature': 'previously documented ambiguous integer-domain specification',
    'structured-feature-histogram': 'frequency counting family',
    'testgen-003': 'sequence repetition family',
    'testgen-005': 'missing/falsy dictionary lookup family',
    'structured-tests-safe-index': 'retain varied boundary exercises in the selected corpus',
    'transfer-fix-interval-copy': 'closed interval merging family',
}


@dataclass(frozen=True)
class LocalTask:
    source: str
    scenario: object
    kind: str
    domain: object | None = None

    @property
    def id(self):
        return self.scenario.id

    @property
    def stratum(self):
        return self.scenario.mode if self.scenario.mode != 'implementation' else self.kind

    def request(self):
        if self.source in ('structured', 'ablation'):
            if self.domain:
                return self.scenario.request  # already contains the normative specification
            return self.scenario.request + '\n具体验收要求：\n' + self.scenario.case.specification
        return self.scenario.request + '\n具体验收要求：\n' + self.scenario.specification

    @property
    def grader(self):
        return 'structured-v1' if isinstance(self.scenario, Scenario) else 'discovery-specialized-v1'


def as_structured(domain, mode):
    """Adapt a new domain into the existing independent behavior grader."""
    if mode == 'test_generation':
        goal = domain.request('test_only')
        c = Case(domain.id, 'test_generation', domain.module, goal, domain.specification,
                 domain.corrected, domain.corrected, domain.existing, '',
                 domain.witness, (domain.before,), (domain.equivalent,))
        return Scenario(c, mode, goal, (), ())
    if mode not in ('implementation', 'compound'):
        raise ValueError('unknown mode')
    goal = domain.request(mode)
    c = Case(domain.id, domain.kind, domain.module, goal, domain.specification,
             domain.before, domain.corrected, domain.existing, domain.hidden)
    tests = ('tests/test_submission.py',) if mode == 'compound' else ()
    subjects = ((tests[0], domain.module),) if tests else ()
    return Scenario(c, mode, goal, (domain.module,), tests, test_subjects=subjects)


def domain_mode(domain):
    n = int(domain.id.rsplit('-', 1)[1])
    if 11 <= n <= 20:
        return 'test_generation'
    if 6 <= n <= 10 or 26 <= n <= 30:
        return 'compound'
    return 'implementation'


def discovery_kind(case):
    workflow = case.stages[0].workflow
    return {'bugfix': 'fix', 'feature': 'feature', 'test_generation': 'test_generation'}[workflow]


def local_tasks():
    candidates = [*(LocalTask('structured', c, c.kind) for c in STRUCTURED),
                  *(LocalTask('discovery', c, discovery_kind(c)) for c in DISCOVERY_CASES),
                  *(LocalTask('transfer', c, discovery_kind(c)) for c in HOLDOUT_CASES),
                  *(LocalTask('paired_healthy', s.case, 'test_generation') for s in PAIRED if s.expected == 'done')]
    if set(EXCLUDED) - {c.id for c in candidates}:
        raise ValueError('selection exclusion does not exist')
    selected = [c for c in candidates if c.id not in EXCLUDED]
    selected.extend(LocalTask('ablation', as_structured(c, domain_mode(c)),
                              'test_generation' if domain_mode(c) == 'test_generation' else c.kind, c)
                    for c in DOMAINS)
    if len(selected) != 90 or len({c.id for c in selected}) != 90:
        raise ValueError('whole-system cohort must have 90 distinct local task IDs')
    return tuple(sorted(selected, key=lambda c: c.id))


# 30 historically Docker-qualified, ordinary functional issues. A subset is
# SWE-derived feature/test-generation tasks, not SWE-bench-native workflows.
# No security defect tasks or generated exploit scenarios. Fix selection is
# independent of earlier Agent success: choose behavior and repository diversity.
REAL_IDS = (
    'psf__requests-5087', 'pytest-dev__pytest-8033', 'pallets__flask-4169',
    'pytest-dev__pytest-8987', 'mwaskom__seaborn-2846', 'mwaskom__seaborn-2979',
    'mwaskom__seaborn-3217', 'pydata__xarray-6889', 'pylint-dev__pylint-6059', 'sphinx-doc__sphinx-10323',
    'pallets__flask-4992', 'pallets__flask-4160', 'pytest-dev__pytest-7939', 'pytest-dev__pytest-8422',
    'pytest-dev__pytest-8952', 'pytest-dev__pytest-9066', 'mwaskom__seaborn-3069',
    'sphinx-doc__sphinx-10325', 'sphinx-doc__sphinx-11109', 'sphinx-doc__sphinx-11502',
    'pytest-dev__pytest-7490', 'pytest-dev__pytest-7571', 'pytest-dev__pytest-11178',
    'mwaskom__seaborn-2813', 'mwaskom__seaborn-2848', 'pydata__xarray-7393',
    'pylint-dev__pylint-5859', 'pylint-dev__pylint-7993', 'sphinx-doc__sphinx-10321', 'sphinx-doc__sphinx-10457',
)
QUALIFIED = ROOT / 'evals/local_bench/repo_docker_qualified.json'


def real_tasks():
    qualified = json.loads(QUALIFIED.read_text(encoding='utf8'))['cases']
    result = []
    for id in REAL_IDS:
        row = qualified[id]
        kind = row['task'][0]
        if (row['before'].get('FAILED', 0) < 1 or row['reference'].get('FAILED', 0)
                or not row['reference'].get('PASSED', 0)):
            raise ValueError(f'historical qualification missing: {id}')
        result.append({'id': id, 'repository': id.split('__')[0] + '/' + id.split('__')[1].rsplit('-', 1)[0],
                       'kind': kind, 'stratum': kind, 'source': 'swe_repository' if kind == 'fix' else 'swe_derived',
                       'qualification': row})
    if len({r['id'] for r in result}) != 30 or Counter(r['kind'] for r in result) != {'fix': 10, 'feature': 10, 'test_generation': 10}:
        raise ValueError('repository strata differ from the frozen plan')
    return tuple(result)
