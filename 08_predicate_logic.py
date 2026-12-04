"""Лабораторная 12. Предикатный вывод (python -m pip install pyDatalog)."""
from collections import Counter
from importlib.metadata import version
import json
from pathlib import Path
import sqlite3
from pyDatalog import pyDatalog

DB = Path(__file__).resolve().parent / 'data/anti_fraud_dwh.db'
PREDICATES = {
    'transaction': (1, 'Транзакция T'),
    'amount': (2, 'Сумма A транзакции T в единицах набора'),
    'band': (2, 'Категория суммы B транзакции T'),
    'uses_device': (2, 'Транзакция T относится к категории оборудования D'),
    'uses_card': (2, 'Транзакция T относится к профилю карты C'),
    'product': (2, 'Продукт P транзакции T'),
    'night': (1, 'Транзакция T проведена ночью'),
    'unknown_geo': (1, 'Регион транзакции T отсутствует'),
    'outlier': (1, 'Сумма транзакции T помечена как выброс'),
}
RULES = [
    ('L01', 'Крупная по порогу сумма', 'high(T) <= amount(T,A) & (A >= 100)'),
    ('L02', 'Ночная операция с крупной суммой', 'night_high(T) <= night(T) & high(T)'),
    ('L03', 'Выброс с неизвестным регионом', 'geo_outlier(T) <= outlier(T) & unknown_geo(T)'),
    ('L04', 'Разные платежи с общей категорией оборудования',
     'shared_device(T,U) <= uses_device(T,D) & uses_device(U,D) & (T != U)'),
    ('L05', 'Связь платежа с крупной операцией через оборудование',
     'linked_high(T) <= shared_device(T,U) & high(U)'),
    ('L06', 'Продукт W с крупной суммой', 'high_w(T) <= product(T,"W") & high(T)'),
    ('L07', 'Две операции одного карточного профиля',
     'shared_card(T,U) <= uses_card(T,C) & uses_card(U,C) & (T != U)'),
    ('L08', 'Карточный профиль использовался с указанным оборудованием',
     'card_device(C,D) <= uses_card(T,C) & uses_device(T,D)'),
    ('L09', 'Направление на проверку по ночной сумме', 'review(T) <= night_high(T)'),
    ('L10', 'Направление на проверку по региону и выбросу', 'review(T) <= geo_outlier(T)'),
]

def load_facts():
    sql = """SELECT transaction_id, amount, amt_bin, device_dim_id, card_dim_id,
                    product_code, is_night_flag, is_unknown_geo, is_outlier
             FROM fact_transactions
             JOIN dim_product USING(product_dim_id)
             JOIN dim_time USING(time_dim_id)
             JOIN dim_location USING(location_dim_id)
             ORDER BY transaction_id LIMIT 200"""
    facts = []
    with sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True) as db:
        for t, a, b, d, c, p, n, g, o in db.execute(sql):
            facts.extend([('transaction', t), ('amount', t, a), ('band', t, b),
                          ('uses_device', t, d), ('uses_card', t, c), ('product', t, p)])
            for predicate, flag in [('night', n), ('unknown_geo', g), ('outlier', o)]:
                if flag:
                    facts.append((predicate, t))
    return facts

def run():
    pyDatalog.clear()
    facts = load_facts()
    for predicate, *args in facts:
        pyDatalog.assert_fact(predicate, *args)
    pyDatalog.load('\n'.join(clause for _, _, clause in RULES))

    def ask(goal):
        answer = pyDatalog.ask(goal)
        return sorted(answer.answers) if answer else []

    tx = next(fact[1] for fact in facts if fact[0] == 'transaction')
    queries = [
        ('Крупные суммы', 'high(T)', 'L01'), ('Ночные крупные суммы', 'night_high(T)', 'L02'),
        ('Выбросы с неизвестным регионом', 'geo_outlier(T)', 'L03'),
        ('Платежи с общей категорией оборудования', f'shared_device({tx},U)', 'L04'),
        ('Связь с крупным платежом', 'linked_high(T)', 'L05'),
        ('Крупные операции продукта W', 'high_w(T)', 'L06'),
        ('Пары одного карточного профиля', 'shared_card(T,U)', 'L07'),
        ('Пары профиля карты и оборудования', 'card_device(C,D)', 'L08'),
        ('Кандидаты на проверку', 'review(T)', 'L09, L10'),
    ]
    results = []
    for label, goal, rule in queries:
        rows = ask(goal)
        results.append([label, goal, rule, len(rows), rows[:5]])
    amounts = {fact[1]: fact[2] for fact in facts if fact[0] == 'amount'}
    night = {t for name, t, *_ in facts if name == 'night'}
    geo = {t for name, t, *_ in facts if name == 'unknown_geo'}
    outliers = {t for name, t, *_ in facts if name == 'outlier'}
    expected = {t for t in night if amounts[t] >= 100} | (geo & outliers)
    answers = {t for t, in ask('review(T)')}
    assert answers == expected

    # Диагностическое разложение запроса на подцели PyDatalog.
    # Это отчет о проверках двух ветвей, а не стек внутреннего интерпретатора.
    witness = min(answers - (geo & outliers))
    trace = [(goal, bool(ask(goal))) for goal in (
        f'night({witness})', f'high({witness})', f'night_high({witness})',
        f'outlier({witness})', f'unknown_geo({witness})',
        f'geo_outlier({witness})', f'review({witness})')]
    return {'version': version('pyDatalog'), 'counts': dict(Counter(f[0] for f in facts)),
            'facts': facts, 'predicates': PREDICATES, 'rules': RULES,
            'queries': results, 'witness': witness, 'witness_amount': amounts[witness],
            'trace': trace}

if __name__ == '__main__':
    print(json.dumps(run(), ensure_ascii=False, indent=2))
