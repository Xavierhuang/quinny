"""One test per line of the test block in todo.qn, in declaration order."""
from todo import Store


def test_c01():
    store = Store()
    first = store.add("milk")
    second = store.add("milk")
    assert isinstance(first, int) and isinstance(second, int)
    assert first != second


def test_c02():
    store = Store()
    first = store.add("milk")
    second = store.add("bread")
    store.remove(first)
    assert store.items == {second: "bread"}


def test_c03():
    store = Store()
    first = store.add("milk")
    second = store.add("bread")
    store.remove(second)
    replacement = store.add("coffee")
    assert replacement not in {first, second}
