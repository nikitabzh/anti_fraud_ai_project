"""Лабораторная 14. Локальная кооперация антифрод-агентов по проекту лабораторной 13."""
import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from importlib import import_module
import json
import platform
import sqlite3
from statistics import median, mean
from time import perf_counter, time
from uuid import uuid4

engine = import_module('06_inference_engine')
DB = engine.ROOT / 'data/anti_fraud_dwh.db'

@dataclass(frozen=True)
class Message:
    sender: str
    receiver: str
    performative: str
    content: dict
    conversation_id: str
    msg_id: str = field(default_factory=lambda: uuid4().hex)
    timestamp: float = field(default_factory=time)

class BaseAgent:
    def __init__(self, name, bus):
        self.name = name
        self.bus = bus
        self.inbox = asyncio.Queue()
        self.outbox = asyncio.Queue()
        self.work_ms = defaultdict(float)
        bus.agents[name] = self

    async def send_message(self, receiver, performative, content, conversation_id):
        message = Message(self.name, receiver, performative, content, conversation_id)
        self.outbox.put_nowait(message)
        await self.bus.deliver(self.outbox.get_nowait())

    async def listen(self):
        while True:
            msg = await self.inbox.get()
            self.bus.log.append(('RECV', self.name, time(), msg))
            start = perf_counter()
            try:
                await self.handle_message(msg)
            except Exception as exc:
                if self.name == 'UserAgent':
                    self.finish(msg.conversation_id, {'error': str(exc)})
                else:
                    await self.send_message('UserAgent', 'FAILURE',
                                            {'reason': str(exc)}, msg.conversation_id)
            finally:
                self.work_ms[msg.conversation_id] += (perf_counter() - start) * 1000

    async def handle_message(self, msg):
        raise NotImplementedError

class Bus:
    def __init__(self):
        self.agents = {}
        self.log = []

    async def deliver(self, msg):
        self.log.append(('SEND', msg.sender, msg.timestamp, msg))
        await self.agents[msg.receiver].inbox.put(msg)

class UserAgent(BaseAgent):
    def __init__(self, bus):
        super().__init__('UserAgent', bus)
        self.pending = {}

    async def request(self, ids):
        cid = uuid4().hex
        result = self.pending[cid] = asyncio.get_running_loop().create_future()
        try:
            await self.send_message('DataAgent', 'REQUEST', {'ids': ids}, cid)
            return cid, await asyncio.wait_for(result, timeout=5)
        except TimeoutError:
            return cid, {'error': 'Превышено время ожидания'}
        finally:
            self.pending.pop(cid, None)

    def finish(self, cid, result):
        future = self.pending.get(cid)
        if future and not future.done():
            future.set_result(result)

    async def handle_message(self, msg):
        if msg.performative == 'FAILURE':
            self.finish(msg.conversation_id, {'error': msg.content['reason']})
        else:
            self.finish(msg.conversation_id, msg.content)

class DataAgent(BaseAgent):
    def __init__(self, bus):
        super().__init__('DataAgent', bus)

    @staticmethod
    def fetch(ids):
        if not ids or len(ids) > 500 or any(type(i) is not int or i <= 0 for i in ids):
            raise ValueError('Ожидается список из 1–500 положительных идентификаторов')
        # Повторный ID запрашивается один раз. Литералы передаются параметрами.
        ids = list(dict.fromkeys(ids))
        placeholders = ','.join('?' for _ in ids)
        query = engine.QUERY.split('ORDER BY')[0] + (
            f' WHERE f.transaction_id IN ({placeholders}) ORDER BY f.transaction_id')
        with sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = sqlite3.Row
            rows = {r['transaction_id']: dict(r) for r in db.execute(query, ids)}
        missing = [i for i in ids if i not in rows]
        if missing:
            raise ValueError(f'Транзакции отсутствуют: {missing}')
        for row in rows.values():
            row.pop('is_fraud', None)
        return [rows[i] for i in ids]

    async def handle_message(self, msg):
        rows = await asyncio.to_thread(self.fetch, msg.content['ids'])
        await self.send_message('RuleAgent', 'INFORM', {'facts': rows}, msg.conversation_id)

class RuleAgent(BaseAgent):
    def __init__(self, bus):
        super().__init__('RuleAgent', bus)
        self.rules = json.loads((engine.ROOT / 'data/rules.json').read_text(encoding='utf-8'))

    async def handle_message(self, msg):
        decisions = []
        for row in msg.content['facts']:
            state, trace = engine.infer(row, self.rules)
            decisions.append({'id': row['transaction_id'], 'decision': state['decision'],
                              'risk_score': state['risk_score'], 'trace': trace})
        await self.send_message('ExplainAgent', 'INFORM', {'decisions': decisions},
                                msg.conversation_id)

class ExplainAgent(BaseAgent):
    def __init__(self, bus):
        super().__init__('ExplainAgent', bus)

    async def handle_message(self, msg):
        decisions = [
            {**decision, 'explanation': engine.explain(decision['trace'])}
            for decision in msg.content['decisions']
        ]
        await self.send_message('UserAgent', 'INFORM', {'decisions': decisions},
                                msg.conversation_id)

def sent_messages(bus, cid):
    return [msg for direction, _, _, msg in bus.log
            if direction == 'SEND' and msg.conversation_id == cid]

async def run():
    bus = Bus()
    user = UserAgent(bus)
    DataAgent(bus)
    RuleAgent(bus)
    ExplainAgent(bus)
    tasks = [asyncio.create_task(agent.listen()) for agent in bus.agents.values()]
    scenarios = [
        ('Одобрение', [3000001], ['Approve']),
        ('Дополнительная проверка', [3000007], ['Challenge_2FA']),
        ('Ручной разбор', [3000000], ['Investigate_SOC']),
        ('Пакет из трех операций', [3000001, 3000007, 3000000],
         ['Approve', 'Challenge_2FA', 'Investigate_SOC']),
        ('Отсутствующая транзакция', [99999999], 'Транзакции отсутствуют'),
        ('Некорректный ID', [0], 'Ожидается список'),
    ]
    tests, trace, benchmark, example_decisions = [], [], [], []
    try:
        for title, ids, expected in scenarios:
            start = perf_counter()
            cid, result = await user.request(ids)
            elapsed = (perf_counter() - start) * 1000
            messages = sent_messages(bus, cid)
            decisions = result.get('decisions', [])
            actual = [d['decision'] for d in decisions] if 'decisions' in result else result['error']
            if isinstance(expected, list):
                ok = expected == actual and [d['id'] for d in decisions] == ids
                ok = ok and all(d['explanation'] for d in decisions) and len(messages) == 4
            else:
                ok = isinstance(actual, str) and actual.startswith(expected) and len(messages) == 2
            tests.append({'name': title, 'ids': ids, 'actual': actual,
                          'messages': len(messages), 'ms': elapsed, 'ok': ok})
            if len(ids) == 3:
                example_decisions = decisions
                trace = [{
                    'time': msg.timestamp, 'sender': msg.sender, 'receiver': msg.receiver,
                    'performative': msg.performative, 'keys': list(msg.content),
                    'msg_id': msg.msg_id, 'conversation_id': msg.conversation_id
                } for msg in messages]
        assert all(t['ok'] for t in tests), tests

        # Прогрев и семь последовательных измерений на пакет. Вывод вне замера.
        with sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True) as db:
            ids = [row[0] for row in db.execute(
                'SELECT transaction_id FROM fact_transactions ORDER BY transaction_id LIMIT 500')]
        for size in (1, 10, 100, 500):
            await user.request(ids[:size])
            durations = []
            agents = {name: [] for name in bus.agents}
            for _ in range(7):
                start = perf_counter()
                cid, result = await user.request(ids[:size])
                durations.append((perf_counter() - start) * 1000)
                assert len(result['decisions']) == size
                for name, agent in bus.agents.items():
                    agents[name].append(agent.work_ms[cid])
            benchmark.append({'size': size, 'median_ms': median(durations),
                              'agents': {name: median(samples) for name, samples in agents.items()}})
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return {'python': platform.python_version(), 'tests': tests, 'trace': trace,
            'example_decisions': example_decisions, 'benchmark': benchmark,
            'mean_messages': mean(t['messages'] for t in tests)}

if __name__ == '__main__':
    print(json.dumps(asyncio.run(run()), ensure_ascii=False, indent=2))
