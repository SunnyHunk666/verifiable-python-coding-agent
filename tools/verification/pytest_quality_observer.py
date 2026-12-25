"""Concatenated into the ordinary pytest observer for bounded line observation."""
import os
import threading


class QualityLineObserver:
    def __init__(self, root, files):
        self.targets = {os.path.normcase(str((root / name).resolve())): name for name in files}
        self.hits = {name: set() for name in files}
        self.code_files = {}
        self.errors = set()
        self.active = False

    def trace(self, frame, event, arg):
        if not self.active:
            return None
        if event == "call":
            code = frame.f_code
            if code not in self.code_files:
                self.code_files[code] = self.targets.get(os.path.normcase(os.path.abspath(code.co_filename)))
            if self.code_files[code] is None:
                return None
            return self.trace
        if event == "line":
            name = self.code_files.get(frame.f_code)
            if name is not None:
                self.hits[name].add(frame.f_lineno)
        return self.trace

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item, nextitem):
        old, old_thread = sys.gettrace(), threading.gettrace()
        if old is not None or old_thread is not None:
            self.errors.add("existing_trace_hook")
            yield
            return
        callback = self.trace
        self.active = True
        sys.settrace(callback)
        threading.settrace(callback)
        try:
            yield
        finally:
            if sys.gettrace() is not callback or threading.gettrace() is not callback:
                self.errors.add("trace_hook_changed")
            self.active = False
            sys.settrace(old)
            threading.settrace(old_thread)


def observe_quality(marker, arguments, files):
    observer = Evidence(Path.cwd())
    lines = QualityLineObserver(Path.cwd(), files)
    code = pytest.main(arguments, plugins=[observer, lines])
    print(marker + json.dumps({"items": list(observer.items.values()),
                               "collection_errors": observer.collection_errors,
                               "line_hits": {name: sorted(values) for name, values in lines.hits.items()},
                               "trace_errors": sorted(lines.errors)}))
    return code
