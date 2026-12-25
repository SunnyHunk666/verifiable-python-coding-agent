"""Recognize cancellation and follow-ups about the previous task."""

import re


_CANCEL = re.compile(
    r"^\s*(?:算了|不用了|不用改|别改|取消|不做了|cancel|never\s*mind)\s*[。.!！]?\s*$",
    re.IGNORECASE,
)
_LAST_TASK = r"(?:刚才|刚刚|上次(?:任务)?|上一个任务|上一轮)"
_CHANGED_FILE = rf"{_LAST_TASK}(?:你)?(?:修改|改动|改|写)(?:过|了)?的(?:那个)?文件"
_LIST_CHANGES = re.compile(
    rf"(?:你)?{_LAST_TASK}(?:你)?(?:都)?(?:修改|改动|改|写)(?:过|了)?(?:哪些|哪几个|哪个|什么)文件[呢吗？?。！!]*"
    rf"|{_CHANGED_FILE}(?:(?:有|是)(?:哪些|哪个))?[呢？?。！!]*"
    r"|(?:which|what) files? did you (?:just )?(?:edit|change|modify)(?: (?:last time|in the last task))?[?.!]*", re.I
)
_EDIT_LAST_CHANGE = re.compile(
    rf"(?:请|帮我)?(?:继续|再)?(?:修复|修改|优化|改|修)(?:一下)?{_CHANGED_FILE}[。！!]*"
    r"|(?:please )?(?:fix|edit|update) the file you just (?:changed|edited)[.!]*", re.I
)
_READ_LAST_CHANGE = re.compile(
    rf"(?:请|帮我)?(?:(?:再)?(?:打开|看看|解释一下){_CHANGED_FILE}|把{_CHANGED_FILE}打开)[。！!]*"
)
