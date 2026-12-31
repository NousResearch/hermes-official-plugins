"""Date memory for per-call replay and live date rows native may supply."""
import json
import random

import pytest

import admission
import directsdk

DAY_ONE, DAY_TWO, DAY_THREE = '2031-02-01', '2031-02-02', '2031-02-03'


def said(*texts, day=DAY_ONE, live=()):
    """A request as native builds it: texts take turns (user first), the environment behind the first one. `day` is the
    environment's date; `live` holds (texts before it, day) of the rows a running native adds itself."""
    rows = [{'role': 'assistant' if i % 2 else 'user', 'content': [{'type': 'text', 'text': text}]} for i, text in enumerate(texts)]
    for at, new in reversed(live):
        rows.insert(at, {'role': 'system', 'content': f"The date has changed. Today's date is now {new}. No need to announce it."})
    rows.insert(1, {'role': 'system', 'content': f"Env\n\nToday's date is {day}."})
    return rows


def send(memory, rows, arrives=True):
    """What goes upstream for `rows`, as text; `arrives` False is a request that never left."""
    _, record = admission._replay_dates(rows, memory)
    if arrives and record:
        admission.remember_dates(type('Gate', (), {'staged_dates': (memory, record)})())
    return [row['content'] if isinstance(row['content'], str) else row['content'][0]['text'] for row in rows]


def days(sent):
    return [text[-11:-1] if text.startswith('Env') else text.split('date is ')[1].removeprefix('now ')[:10] for text in sent if 'date is' in text]


def test_dates_follow_only_as_far_as_the_history_repeats():
    memory = admission.DateMemory()
    send(memory, said('open'))
    send(memory, said('open', 'a', 'yes', day=DAY_TWO))
    long = send(memory, said('open', 'a', 'yes', 'b', 'ok', day=DAY_THREE))
    assert days(long) == [DAY_ONE, DAY_TWO, DAY_THREE]
    # The old "yes" is edited and said again later: its date must not follow it behind the newer one.
    edited = send(memory, said('open', 'a', 'no', 'b', 'ok', 'c', 'yes', day=DAY_THREE))
    assert days(edited) == [DAY_ONE, DAY_THREE] and DAY_THREE in edited[-1]
    more = send(memory, said('open', 'a', 'no', 'b', 'ok', 'c', 'yes', 'd', 'on', day=DAY_THREE))
    assert more[:len(edited)] == edited and days(more) == [DAY_ONE, DAY_THREE]


@pytest.mark.parametrize('live', [True, False], ids=['announced by a running native', 'brought by a new one'])
def test_a_date_can_go_back(live):
    memory = admission.DateMemory()
    send(memory, said('open'))
    there = send(memory, said('open', 'a', 'flying west', day=DAY_TWO))
    back = (said('open', 'a', 'flying west', 'b', 'landed', live=((3, DAY_TWO), (5, DAY_ONE))) if live
            else said('open', 'a', 'flying west', 'b', 'landed', day=DAY_ONE))
    sent = send(memory, back)
    assert days(sent) == [DAY_ONE, DAY_TWO, DAY_ONE] and sent[-1].endswith((f'{DAY_ONE}.', 'announce it.'))
    if not live:
        assert sent[:len(there)] == there


def test_chats_that_open_alike_do_not_disturb_each_other():
    memory = admission.DateMemory()
    send(memory, said('daily report'))
    first = send(memory, said('daily report', 'a', 'more', day=DAY_TWO))
    assert days(send(memory, said('daily report', day=DAY_THREE))) == [DAY_THREE]
    assert days(send(memory, said('daily report', 'other answer', 'more', day=DAY_THREE))) == [DAY_THREE]
    again = send(memory, said('daily report', 'a', 'more', 'b', 'and', day=DAY_THREE))
    assert again[:len(first)] == first and days(again) == [DAY_ONE, DAY_TWO, DAY_THREE]


def test_a_job_that_opens_and_answers_alike_continues_todays_run():
    memory = admission.DateMemory()
    for day in (DAY_ONE, DAY_TWO, DAY_THREE):
        assert days(send(memory, said('report', day=day))) == [day]
        assert days(send(memory, said('report', 'OK', 'next', day=day))) == [day]
        assert days(send(memory, said('report', 'OK', 'next', 'OK', 'last', day=day))) == [day]


def test_a_reminder_of_the_moment_is_no_part_of_the_history():
    """On some models native ends each request with a reminder of its own, which the next request doesn't repeat."""
    def reminded(*texts, day):
        return said(*texts, day=day) + [{'role': 'system', 'content': '<system-reminder>step</system-reminder>'}]
    memory = admission.DateMemory()
    for day in (DAY_ONE, DAY_TWO, DAY_THREE):  # the same job every day
        for texts in (('report',), ('report', 'OK', 'next'), ('report', 'OK', 'next', 'OK', 'last')):
            assert days(send(memory, reminded(*texts, day=day))) == [day]
    chat = admission.DateMemory()
    send(chat, reminded('open', day=DAY_ONE))
    first = send(chat, reminded('open', 'a', 'more', day=DAY_TWO))
    later = send(chat, reminded('open', 'a', 'more', 'b', 'on', day=DAY_TWO))
    assert days(first) == days(later) == [DAY_ONE, DAY_TWO] and first[-1] == later[-1] == '<system-reminder>step</system-reminder>'
    assert later[:len(first) - 1] == first[:-1] and len(chat.sent) == 1


@pytest.mark.parametrize('between', [('open',), ('open', 'a', 'x')], ids=['an opening', 'a shorter request'])
def test_a_retry_of_the_same_request_keeps_its_dates_whatever_was_sent_meanwhile(between):
    memory = admission.DateMemory()
    for texts in (('open',), ('open', 'a', 'x')):
        send(memory, said(*texts))
    gate = type('Gate', (), {'date_memory': staticmethod(lambda: memory)})()

    def attempt():
        rows = said('open', 'a', 'x', 'b', 'y', day=DAY_TWO)
        body = admission.pin_message_breakpoint(json.dumps({'messages': rows}).encode(), rows[-1]['content'], gate=gate)
        admission.remember_dates(gate)
        return body
    first = attempt()
    send(memory, said(*between, day=DAY_TWO))
    assert attempt() == first and first.count(b'date is') == 2


def test_a_retry_is_not_taken_for_another_chat_that_opened_alike():
    memory = admission.DateMemory()
    send(memory, said('report'))
    send(memory, said('report', 'a', 'x'))
    send(memory, said('report', day=DAY_TWO))
    resumed = send(memory, said('report', 'a', 'x', 'b', 'y', day=DAY_TWO))
    assert days(resumed) == [DAY_ONE, DAY_TWO]
    assert send(memory, said('report', 'a', 'x', 'b', 'y', day=DAY_TWO)) == resumed


def test_a_shortened_retry_keeps_its_date():
    memory = admission.DateMemory()
    send(memory, said('open', 'a', 'x'))
    send(memory, said('open', 'a', 'x', 'b', 'y'))
    retried = send(memory, said('open', 'a', 'x', day=DAY_TWO))
    on = send(memory, said('open', 'a', 'x', 'b', 'z', day=DAY_TWO))
    assert on[:len(retried)] == retried and days(on) == [DAY_ONE, DAY_TWO] and on[-1] == 'z'


def test_a_day_already_said_is_not_announced_twice():
    memory = admission.DateMemory()
    send(memory, said('open', 'a', 'x'))
    replaced = send(memory, said('open', 'a', 'x', 'b', 'y', day=DAY_TWO))
    live = send(memory, said('open', 'a', 'x', 'b', 'y', 'c', 'z', live=((7, DAY_TWO),)))
    assert live[:len(replaced)] == replaced and days(live) == [DAY_ONE, DAY_TWO]


def test_an_unusual_layout_of_the_same_day_is_left_alone():
    memory = admission.DateMemory()
    send(memory, said('open'))
    rows = said('open', 'a', 'x') + [{'role': 'system', 'content': f"Today's date is {DAY_ONE}."}]
    changed, _ = admission._replay_dates(rows, memory)
    assert not changed and rows == said('open', 'a', 'x') + [{'role': 'system', 'content': f"Today's date is {DAY_ONE}."}]


def test_same_day_date_format_keeps_native_bytes():
    import json
    from types import SimpleNamespace

    memory = admission.DateMemory()
    send(memory, said('open'))
    rows = said('open', 'a', 'x')
    rows[1]['content'] = f"Env\n\n<system-reminder>\nToday's date is {DAY_ONE}.\n</system-reminder>"
    payload = json.dumps({'messages': rows}).encode()
    gate = SimpleNamespace(date_memory=lambda: memory)
    queried = rows[-1]['content']
    assert admission.pin_message_breakpoint(payload, queried, gate=gate) == payload


def test_a_branch_keeps_its_own_dates():
    memory = admission.DateMemory()
    send(memory, said('open', 'a', 'left', 'b', 'yes'))
    send(memory, said('open', 'a', 'right', 'b'))
    right = send(memory, said('open', 'a', 'right', 'b', 'yes', day=DAY_TWO))
    left = send(memory, said('open', 'a', 'left', 'b', 'yes', 'c', 'go', live=((7, DAY_TWO),)))
    assert days(right) == days(left) == [DAY_ONE, DAY_TWO]
    assert DAY_TWO in left[-1] and left[-2] == 'go' and DAY_TWO not in left[6]


def test_a_request_that_never_left_is_not_remembered():
    memory = admission.DateMemory()
    send(memory, said('open', 'a', 'more'))
    send(memory, said('open', 'a', 'more', 'b', 'on', day=DAY_TWO), arrives=False)
    assert days(send(memory, said('open', 'a', 'more', 'b', 'on', day=DAY_THREE))) == [DAY_ONE, DAY_THREE]


def test_random_chats_repeat_what_they_sent_and_end_with_today():
    """Days that pass or go back, replaced processes, edits, retries and requests that never left, in any order."""
    def date(day):
        return f'2031-{1 + day // 28:02}-{1 + day % 28:02}'
    for seed in range(300):
        draw, memory, today = random.Random(seed), admission.DateMemory(), 0
        texts, started, live, before = ['open'], 0, [], None
        for step in range(40):
            act = draw.random()
            if act < .12:
                today = max(0, today + draw.choice((1, 1, 1, 2, -1)))
            if act > .93 and len(texts) > 1:
                started, live = today, []
            if .85 < act < .9 and len(texts) > 4:
                texts[draw.randrange(3, len(texts))] += '!'
                started, live, before = today, [], None
            if before and draw.random() > .1:
                texts += [f'a{len(texts)}', draw.choice(('yes', 'ok', f'u{len(texts)}'))]
            if date(today) != (live[-1][1] if live else date(started)):
                live.append((len(texts), date(today)))
            sent = send(memory, said(*texts, day=date(started), live=live), arrives=(arrives := draw.random() > .05))
            assert days(sent)[-1] == date(today), (seed, step)
            assert before is None or sent[:len(before)] == before, (seed, step)
            before = sent if arrives else before


def test_a_text_and_its_block_list_are_the_same_row():
    result = {'type': 'tool_result', 'tool_use_id': 't'}
    rows = [{'role': 'user', 'content': [{**result, 'content': form, 'cache_control': {'type': 'ephemeral'}}]}
            for form in ('out', [{'type': 'text', 'text': 'out'}])] + [{'role': 'user', 'content': [{**result, 'content': 'out', 'is_error': False}]}] + [{'role': 'user', 'content': 'out'}, {'role': 'user', 'content': [{'type': 'text', 'text': 'out'}]}]
    keys = [admission._row_key(row) for row in rows]
    assert keys[0] == keys[1] == keys[2] != keys[3] == keys[4]
    assert admission._row_key({'role': 'user', 'content': [{**result, 'content': 'out', 'is_error': True}]}) != keys[0]


def test_a_chat_in_use_keeps_its_date_memory():
    memory = directsdk._date_memory('used', 'sonnet', '1h')
    for i in range(600):
        directsdk._date_memory(f'other-{i}', 'sonnet', '1h')
        if i % 100 == 0:
            assert directsdk._date_memory('used', 'sonnet', '1h') is memory


def test_date_memory_is_bounded():
    memory = directsdk._date_memory('bounded-chat', 'sonnet', '1h')
    for i in range(1000):
        directsdk._date_memory(f'fixture-{i}', 'sonnet', '1h')
    assert len(directsdk._DATE_MEMORIES) <= 256
    assert directsdk._date_memory('bounded-chat', 'sonnet', '1h') is not memory
