class Store:
    def __init__(self):
        self.items = {}
        self._next_id = 1

    def add(self, text):
        item_id = self._next_id
        self._next_id += 1
        self.items[item_id] = text
        return item_id

    def remove(self, item_id):
        del self.items[item_id]
