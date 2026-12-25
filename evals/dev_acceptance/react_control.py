"""Evaluation-only plain ReAct control; no oracle or private grading data."""
from dataclasses import replace
import os

from agent.contracts import tool_guard
from tools.verification.run_tests import make_run_tests_tool
from core.llm import call_llm


def configure(runtime, spec, repository):
    """Keep the repository sandbox and public file policy, not workflow gates."""
    if not repository.get('docker_image') or repository.get('variant') != 'candidate':
        raise ValueError('The ReAct control requires the same isolated repository environment')
    ctx, executor, goal = runtime.context, runtime.executor, runtime.goal
    if not ctx.get('public_validation_runner'):
        raise ValueError('Missing isolated public test runner')
    public_spec = replace(spec, plan=None, acceptance='tests')
    allowed = {'read', 'grep', 'find', 'ls', 'write', 'edit', 'calculate', 'run_tests', 'goal_complete'}
    executor.tools[:] = [t for t in executor.tools if t.name in allowed]
    executor.tool_map = {t.name: t for t in executor.tools}
    def guard(call):
        if not goal.active:
            return '[scope] Task has already ended.'
        if call.name not in allowed:
            return '[scope] Tool is unavailable in the shared repository sandbox.'
        return tool_guard(public_spec, None, call)
    executor.mutation_guard = guard
    # No evidence, staged receipts, cached verification, or automatic closeout.
    executor.before_execute = None
    executor.after_execute = None
    def finish(status='done', reason='', **_ignored):
        if status not in ('done', 'blocked') or (status == 'blocked' and not str(reason).strip()):
            raise ValueError('Use done or blocked with a concrete reason')
        goal.outcome = status
        goal.block_reason = reason if status == 'blocked' else None
        goal.active = False
        return 'Model-reported ' + status + '. Independent evaluation has not run.'
    terminal = executor.tool_map['goal_complete']
    terminal.fn = finish
    terminal.description = 'Report done when you judge the requested work finished, or blocked with a concrete reason. This ends the task; no automatic validation is performed.'
    runner = ctx['public_validation_runner']
    # Tool execution happens on another thread; capture the worker deadline here.
    raw_deadline = os.environ.get('OPENCLAW_EVAL_WORKER_DEADLINE')
    deadline = float(raw_deadline) - 2 if raw_deadline else None
    def bounded(command, cwd, timeout):
        from core.request_budget import closeout_command_timeout
        return runner(command, cwd, closeout_command_timeout(timeout, deadline))
    test = make_run_tests_tool(spec.workspace_root, default_paths=tuple(repository['public_tests']), run_command=bounded)
    executor.tool_map['run_tests'].fn = test.fn
    executor.tool_map['run_tests'].description = ('Execute public Python tests in the registered isolated environment. '
        'Use paths to select pytest files or nodes; omit paths to run the registered public suite. '
        'Every call executes a fresh check and reports the observed result.')
    executor.tool_map['run_tests'].parameters = test.parameters
    ctx['tools'] = [t.to_llm_format() for t in executor.tools]
    ctx['tool_profile'] = 'repository-react-control'
    ctx['system_prompt'] = runtime.system_prompt = (
        f'You are a coding agent working in {spec.workspace_root}. Use repository-relative paths. '
        'Inspect relevant files, make narrowly scoped changes, run relevant tests when useful, '
        'and call goal_complete when you judge the work complete. '
        'Keep existing tests protected and obey the public file policy. '
        f'Allowed write roots: {", ".join(spec.write_scope)}.')


def execute(runtime, objective, collector, progress, max_steps, *, initial_context=None, model_call=None):
    """Model chooses all actions. Same client, memory, executor, and outer budgets."""
    model_call = model_call or call_llm
    ctx, goal, executor = runtime.context, runtime.goal, runtime.executor
    memory = ctx['conv_mem']
    for iteration in range(8):
        message = objective if iteration == 0 else 'Continue the requested task and call goal_complete when ready.\n' + objective
        if iteration == 0 and initial_context:
            message += '\n\n' + initial_context
        memory.add_message({'role': 'user', 'content': message})
        steps = 0
        while steps < max_steps and goal.active:
            memory.maybe_compress(ctx['system_prompt'])
            messages = memory.build_context(ctx['system_prompt'])
            if ctx.get('_get_memory_index') and messages:
                messages = list(messages)
                messages.insert(1, {'role': 'system', 'content': ctx['_get_memory_index']().strip()})
            reply = model_call(messages=messages, tools=ctx['tools'])
            memory.add_message(reply)
            steps += 1
            collector.begin_step(iteration=iteration, content=reply.get('content') or '', reasoning=reply.get('reasoning_content') or '')
            usage = reply.get('usage') or {}
            collector.note_step_usage(usage.get('prompt_tokens', 0), usage.get('completion_tokens', 0))
            calls = executor.parse_tool_calls(reply)
            if not calls or steps >= max_steps:
                collector.end_step()
                progress()
                if calls:
                    goal.outcome, goal.active = 'max_steps', False
                break
            for call, result in zip(calls, executor.execute_all(calls)):
                memory.add_message(result.to_message())
                collector.record_tool_call(call.name, call.arguments, result.is_error, tool_exists=call.name in executor.tool_map, result_content=result.content)
                collector.record_tool_result_step(name=call.name, arguments=collector._canonical_args(call.arguments),
                    is_error=result.is_error, exists=call.name in executor.tool_map, preview=collector._preview(result.content, 600),
                    metadata=result.metadata, duration_ms=result.duration_ms, result_tail=result.content[-400:])
            steps += 1
            collector.end_step()
            progress()
        if not goal.active:
            return
        if steps >= max_steps:
            goal.outcome, goal.active = 'max_steps', False
            return
    goal.outcome, goal.active = 'max_iterations', False
