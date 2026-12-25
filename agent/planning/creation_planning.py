"""Normalize explicitly scoped Python creation before emitting executable steps.

A directory, a module deliverable and the members it exposes are different
roles. Only grounded single-artifact evidence joins those roles. This never
selects a filename or grants write permission before Discovery.
"""
from __future__ import annotations
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
import re

from intent.interpretation import Operand
from intent.signals import instruction_text
from intent.taxonomy import CreationScope, TaskRequirement


_NUMBER = {'一':1,'两':2,'二':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9,'十':10}
_COUNT = re.compile(r'(?P<only>只|仅)?\s*(?:新建|创建|新增|建立|编写|生成|写)\s*(?P<num>[一二两三四五六七八九十]|[1-9]\d*)\s*(?:个|份)\s*(?P<description>[^，,。；;！？!?\n]{0,70}?)(?:模块|文件|脚本)')
_DIR = re.compile(r'(?:在|于|放到|放入|保存到|写入)\s*(?:现有|已有|当前|指定|原有)?\s*(?:(?P<root>项目根目录|根目录)|`?(?P<path>[\w.-]+(?:/[\w.-]+)*/?)`?\s*(?:目录|文件夹))(?:下|内|里|中)?')
_NEGATIVE = re.compile(r'(?:不要|禁止|不必|不用|无需|不允许|不得|别|不)(?:再)?\s*$')
_SAME_MODULE = re.compile(r'^(?:并|再|然后|接着|同时|\s)*(?:新模块|该模块|这个模块|同一模块|同一个模块|模块内)(?:中|内|里)?\s*(?:提供|实现|定义|包含|导出|新增|添加)')
_SEPARATE_ARTIFACTS = re.compile(r'分别|各自|各一个|不同(?:的)?(?:模块|文件)|另一个|另外(?:再)?(?:新建|创建)|独立(?:的)?(?:模块|文件)')
_MEMBER_CLAIM = re.compile(r'(?:提供|定义|导出|实现)\s*`?(?P<symbol>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)`?\s*(?:\(|函数|方法|类)')


def _negative_before(text, start):
    return bool(_NEGATIVE.search(text[max(0,start-12):start]))


def _counts(text):
    rows=[]
    for m in _COUNT.finditer(text):
        if _negative_before(text,m.start()) or re.search(r'测试|用例|\btest\b',m['description'],re.I):
            continue
        num=_NUMBER.get(m['num']) if m['num'] in _NUMBER else int(m['num'])
        if not 1<=num<=32:raise ValueError('请将新建模块数量控制在可明确规划的范围内。')
        rows.append((num,m.group(0).strip(),bool(m['only'])))
    return rows


def _directories(text):
    rows=[]
    for m in _DIR.finditer(text):
        if _negative_before(text,m.start()):continue
        name='.' if m['root'] else m['path'].rstrip('/')
        rows.append((name,m.group(0)))
    return rows


def _fragments(text,action):
    visible=instruction_text(text)
    return tuple(dict.fromkeys(c.quote for c in (action.kind,*action.targets,*action.requirements)
                               if c.turn==0 and c.quote and c.quote in visible))


def _same_artifact(text,first,second):
    if first.kind.turn!=0 or second.kind.turn!=0:return False
    visible=instruction_text(text)
    if first.kind.quote not in visible or second.kind.quote not in visible:return False
    if not any(n==1 for n,_,_ in _counts(first.kind.quote)):return False
    # Repeated model rows citing the identical single-create instruction, or
    # a member clause explicitly referring to its new module. A later
    # independent "再新建一个..." is not a member clause.
    if second.kind.quote!=first.kind.quote and not _SAME_MODULE.match(second.kind.quote.strip()):return False
    files={op.path for op in (*first.targets,*second.targets) if op.path}
    dirs={name for fragment in (*_fragments(text,first),*_fragments(text,second)) for name,_ in _directories(fragment)}
    return len(files)<=1 and len(dirs)<=1


def normalize_creation_actions(text,actions,*,separate_steps=False):
    if separate_steps:return tuple(actions)
    normalized=[]
    for action in actions:
        prev=normalized[-1] if normalized else None
        if (prev and prev.kind.value==action.kind.value=='create' and _same_artifact(text,prev,action)):
            normalized[-1]=replace(prev,targets=tuple(dict.fromkeys((*prev.targets,*action.targets))),
                                   references=tuple(dict.fromkeys((*prev.references,*action.references))),
                                   requirements=tuple(dict.fromkeys((*prev.requirements,*action.requirements))))
        else:normalized.append(action)
    return tuple(normalized)


@dataclass(frozen=True)
class TargetUnit:
    operand: Operand | None
    symbol: str
    requirements: tuple[TaskRequirement,...]
    scope: CreationScope | None


def _directory(text,action,root):
    rows=[(name,cue) for fragment in _fragments(text,action) for name,cue in _directories(fragment)]
    # Models may cite the location as a reference, or shorten the action
    # quote to just "create one module". Recover only an original location
    # phrase immediately governing that exact creation instruction. Do not
    # treat arbitrary reference directories as write destinations.
    if action.kind.turn==0:
        visible=instruction_text(text)
        quote=action.kind.quote.strip()
        if re.match(r'(?:新建|创建|新增|建立|编写|生成|写)',quote):
            for m in _DIR.finditer(visible):
                if not _negative_before(visible,m.start()) and visible[m.end():].lstrip().startswith(quote):
                    rows.append(('.' if m['root'] else m['path'].rstrip('/'),m.group(0)))
    names={n for n,_ in rows}
    if len(names)>1:raise ValueError('同一创建任务出现多个目录，请明确每个模块的位置。')
    if not rows:return '', ''
    name,cue=rows[0]
    # The typed constraint rejects absolute, parent, hidden and runtime paths.
    CreationScope(directory=name,directory_quote=cue)
    path=root/name
    if path.resolve()!=path or not path.is_dir() or not path.resolve().is_relative_to(root):
        raise ValueError(f'创建目录 {name} 不存在或不属于当前工作区，请确认位置。')
    return name,cue


def _is_container(op,directory,action):
    if not directory or op.turn!=0:return False
    if op.value.rstrip('/') not in (directory,'根目录' if directory=='.' else directory):return False
    if any(name==directory for name,_ in _directories(op.quote)):return True
    # A bare citation can identify a directory only when the action itself
    # names that directory; a function-specific quote still denotes a member.
    return op.quote==op.value and any(name==directory for name,_ in _directories(action.kind.quote))


def _member_symbol(op):
    name=op.value
    if not all(part.isidentifier() for part in name.split('.')):return ''
    if op.file and op.value!=op.file:return name
    if op.path:return ''
    token=rf'(?<![A-Za-z0-9_.])`?{re.escape(name)}`?(?![A-Za-z0-9_.])'
    if re.search(rf'{token}\s*(?:\(|函数|方法|类)|(?:函数|方法|类|提供|定义|导出)\s*{token}',op.quote):return name
    return ''


def _labels(members):
    return {label for op in members for label in (op.path,op.value) if label}


def _mentions(quote,labels):
    return {name for name in labels if re.search(rf'(?<![A-Za-z0-9_./-]){re.escape(name)}(?![A-Za-z0-9_./-])',quote)}


def _requirements(action,members,symbols,all_members=None):
    rows=[]
    for claim in action.requirements:
        if all_members is not None:
            named=_mentions(claim.quote,_labels(all_members))
            if named and not named&_labels(members):
                # Explicitly attributed obligation for another artifact.
                # Unattributed/common requirements remain on each unit.
                continue
        hits=[s for s in symbols if re.search(rf'(?<![A-Za-z0-9_.]){re.escape(s)}(?![A-Za-z0-9_.])',claim.quote)]
        symbol=symbols[0] if len(symbols)==1 else hits[0] if len(hits)==1 else ''
        rows.append(TaskRequirement(claim.value,claim.quote,claim.turn,symbol))
    # Preserve each cited member/artefact obligation even if the model did
    # not duplicate it in the requirements array.
    for op in members:
        symbol=_member_symbol(op)
        if not any(symbol and row.target_symbol==symbol for row in rows) or not symbol:
            rows.append(TaskRequirement(op.value,op.quote,op.turn,symbol))
    return tuple(dict.fromkeys(rows))


def _unit(action,members,scope,operand=None,all_members=None):
    symbols=tuple(dict.fromkeys(s for op in members if (s:=_member_symbol(op))))
    return TargetUnit(operand, symbols[0] if len(symbols)==1 else '', _requirements(action,members,symbols,all_members), scope)


def creation_units(text,action,root,*,single_create_action=False,separate_steps=False):
    """Count artifact deliverables, not the number of cited operands."""
    root=Path(root).resolve();directory,dir_quote=_directory(text,action,root)
    members=tuple(dict.fromkeys(op for op in action.targets if not _is_container(op,directory,action)))
    local=[row for fragment in _fragments(text,action) for row in _counts(fragment)]
    if single_create_action:
        visible=instruction_text(text);global_rows=_counts(visible)
        directives=[r for r in global_rows if not r[2]]
        if len(directives)>1:
            # The model compressed distinct create instructions into one
            # action. Do not merge two deliberately separate artifacts.
            raise ValueError('存在多个独立的新建模块指令，请明确各自的交付目标。')
        local.extend(global_rows)
    counts={number for number,_,_ in local}
    if len(counts)>1:raise ValueError('新建文件数量存在冲突，请确认交付数量。')
    count=next(iter(counts),None);count_quote=next((q for n,q,_ in local if n==count),'')
    explicit={op.path for op in members if op.path}
    for path in explicit:
        if directory and PurePosixPath(path).parent.as_posix()!=directory:
            raise ValueError('指定文件与创建目录冲突，请确认位置。')
    def scope(n=None):
        return CreationScope(directory,n,dir_quote,count_quote if n is not None else '') if directory or n is not None else None
    if count==1:
        # In a single artifact, an explicitly cited API is still a member
        # even when the model omitted it from targets (one archived variant
        # listed the directory only). Do not infer arbitrary calls from prose.
        visible=instruction_text(text);known={_member_symbol(op) for op in members}
        inferred=[]
        for claim in action.requirements:
            if claim.turn!=0 or claim.quote not in visible:continue
            for match in _MEMBER_CLAIM.finditer(claim.quote):
                name=match['symbol']
                if name not in known:
                    inferred.append(Operand(name,claim.quote,claim.turn));known.add(name)
        members=(*members,*inferred)
        if len(explicit)>1:
            raise ValueError('要求只新建一个文件，但检测到多个独立文件，请确认。')
        if separate_steps and len({_member_symbol(op) for op in members if _member_symbol(op)})>1:
            raise ValueError('同一新模块包含多个成员且要求分别验收，请明确各阶段的交付方式。')
        if explicit:
            operand=next(op for op in members if op.path)
            return (_unit(action,members,None,operand),)
        return (_unit(action,members,scope(1)),)
    if count and count>1:
        if explicit:
            if len(explicit)!=count or any(not op.path for op in members):
                raise ValueError('多个新模块的文件或成员归属不明确，请分别指定。')
            return tuple(_unit(action,tuple(op for op in members if op.path==path),None,next(op for op in members if op.path==path),members)
                         for path in dict.fromkeys(op.path for op in members))
        if len(members)!=count or not any(_SEPARATE_ARTIFACTS.search(fragment) for fragment in _fragments(text,action)) and not (single_create_action and _SEPARATE_ARTIFACTS.search(instruction_text(text))):
            raise ValueError('多个未命名模块的成员归属不明确，请明确每个模块负责的功能。')
        return tuple(_unit(action,(op,),scope(1),op,members) for op in members)
    if len(explicit)==1 and not separate_steps:
        path=next(iter(explicit));unbound=[op for op in members if not op.path]
        if unbound and all(_member_symbol(op) and (path in op.quote or _SAME_MODULE.match(op.quote.strip()) or
                           path in action.kind.quote and op.quote in action.kind.quote) for op in unbound):
            return (_unit(action,members,None,next(op for op in members if op.path)),)
    # No single-artifact proof: keep separate operands rather than merging by
    # pathlessness or proximity. Strip only a positively identified container.
    return tuple(TargetUnit(op,op.value if op and (op.file or not op.path) else '',
                              tuple(TaskRequirement(c.value,c.quote,c.turn,op.value if op and (op.file or not op.path) else '') for c in action.requirements),
                              scope() if not op or not op.path else None) for op in (members or (None,)))
