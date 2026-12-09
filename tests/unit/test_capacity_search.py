from collections import Counter
from pathlib import Path


def test_failing_confirmation_falls_back_to_three_verified_windows(monkeypatch):
    # Хостові драйвери імпортуються відносно load/, як у команді `python load/capacity.py`.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/'load'))
    from capacity import locate

    calls=Counter()
    def noisy(rate):
        calls[rate]+=1
        return rate<=80 and not (rate==80 and calls[rate]==3)
    assert locate(noisy,10,250)==(70,80)
    assert calls[70]==3 and calls[80]==3


def test_capacity_reports_only_a_lower_bound_at_the_search_ceiling(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/'load'))
    from capacity import locate
    assert locate(lambda _:True,10,100)==(100,None)
    assert locate(lambda _:False,10,100)==(None,10)
