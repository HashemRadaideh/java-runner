from .script import start


@lambda _: _() if __name__ == "__main__" else _
def main():
    start()
