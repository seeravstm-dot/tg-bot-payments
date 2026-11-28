.PHONY: install test lint demo run clean

install:
	python -m pip install -r requirements-dev.txt

test:
	python -m pytest

lint:
	python -m ruff check .

# The whole subscription lifecycle, including the ways it breaks.
# No Telegram token and no payment provider needed.
demo:
	python -m demo.flow

run:
	python -m bot.main

clean:
	rm -rf data .pytest_cache .ruff_cache
