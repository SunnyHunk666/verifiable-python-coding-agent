"""Worker-side timing only. No expected task labels or private answers."""
from pathlib import Path
import json
import threading
import time


class StageRecorder:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()

    def emit(self, event, **fields):
        with self.lock, self.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'event': event, 'monotonic_seconds': time.monotonic(), **fields},
                                    ensure_ascii=True) + '\n')
            stream.flush()

    def tool(self, call, result, before, after, started):
        # Retain only exploration arguments, never source code, prompts or credentials.
        args = call.arguments if isinstance(call.arguments, dict) else {}
        keys = ('path', 'cwd') if call.name in ('read', 'ls') else ('step_id', 'write_paths') if call.name=='complete_task' else ()
        safe_args = {k: args[k] for k in keys if k in args}
        receipt = result.metadata.get('step_receipt') or {}
        self.emit('tool_end', name=call.name, arguments=safe_args,
                  step_before=before, step_after=after, started_monotonic_seconds=started,
                  ended_monotonic_seconds=time.monotonic(), is_error=result.is_error,
                  receipt_step=receipt.get('step_id'), receipt_workflow=receipt.get('workflow'),
                  rejected=bool(result.metadata.get('step_rejection')))
