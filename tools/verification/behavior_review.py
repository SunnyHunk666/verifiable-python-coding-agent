"""Compare observed public test behavior, keeping required behaviors explicit."""


XFAIL_BEHAVIORS = {
    "call_xfail": "测试体动态加 xfail，随后失败，预期 XFAIL",
    "call_xpass": "测试体动态加 xfail，随后通过，预期 XPASS",
    "strict_xpass": "严格 xfail 的测试体通过，预期记为失败",
    "fixture_xfail": "setup 阶段动态加 xfail，测试体失败，预期 XFAIL",
    "raises_filter": "动态 xfail 指定 raises，匹配和不匹配的两个异常合计一次 XFAIL、一次失败",
}


def behavior_inventory(observation):
    witnesses = {}
    items = observation.get("items", [])
    complete = bool(items) and not observation.get("collection_errors")
    for item in items:
        review = item.get("behavior_review", {})
        phases = item.get("phases", {})
        usable = (all(phases.get(s) == {"outcome": "passed", "xfail": False} for s in ("setup", "teardown"))
                  and phases.get("call", {}).get("outcome") in ("passed", "failed")
                  and not phases["call"].get("xfail"))
        complete = complete and usable and bool(review.get("complete"))
        if usable:
            for witness in review.get("witnesses", []):
                key = witness["behavior"]
                if key in XFAIL_BEHAVIORS:
                    witnesses.setdefault(key, []).append({"nodeid": item["nodeid"], **witness})
    return {"witnesses": witnesses, "complete": bool(complete)}


def compare_behaviors(before, after, required=()):
    rows = []
    for key, label in XFAIL_BEHAVIORS.items():
        original = before["witnesses"].get(key, [])
        current = after["witnesses"].get(key, [])
        if not original and not current and key not in required:
            continue
        if current:
            status = "retained" if original else "observed"
        else:
            status = "no_longer_observed" if original and after["complete"] else "unconfirmed"
        rows.append({"id": key, "behavior": label, "required": key in required,
                     "status": status, "before": original, "after": current})
    return rows


def receipt_inventory(receipt):
    commands = (receipt or {}).get("verification", {}).get("commands", [])
    runs = [cmd for cmd in commands if "pytest" in cmd]
    if len(runs) == 1 and runs[0].get("exit_code") in (0, 1):
        return behavior_inventory(runs[0]["pytest"])
    return behavior_inventory({})
