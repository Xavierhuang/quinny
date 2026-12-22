class Store:
    def __init__(self):
        self.items = {}

    def add(self, text):
        # Deliberate bug for the demo. Deleting a todo shrinks the count.
        item_id = len(self.items) + 1
        self.items[item_id] = text
        return item_id

    def remove(self, item_id):
        del self.items[item_id]
