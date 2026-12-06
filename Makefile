# One shared venv for every Python repo: ../.venv (never one per repo).
VENV ?= $(abspath ../.venv)
PY   := $(VENV)/bin/python
IMAGE ?= quantdesk-options-clone:local
CORE_DIR ?= ../quantdesk-core

.PHONY: ci install lint typecheck test contracts doubles image image-check lock

ci: lint typecheck test contracts doubles

# core and research are installed from the commits pinned in core.pin and requirements-dev-extra.txt (no hashes exist for them yet)
install:
	VIRTUAL_ENV=$(VENV) uv pip install --require-hashes -r requirements-dev.txt
	VIRTUAL_ENV=$(VENV) uv pip install --no-deps -r requirements-core.txt
	VIRTUAL_ENV=$(VENV) uv pip install --no-deps -r requirements-dev-extra.txt

lint:
	$(VENV)/bin/ruff check .
	$(VENV)/bin/ruff format --check .

typecheck:
	$(VENV)/bin/mypy

test:
	$(PY) -m pytest

contracts:
	$(PY) scripts/check_contracts.py

doubles:
	$(PY) scripts/check_no_test_doubles.py src/quantdesk_options_clone

lock:
	uv pip compile requirements.in --generate-hashes --universal --python-version 3.12 -o requirements.txt
	uv pip compile requirements-dev.in --generate-hashes --universal --python-version 3.12 -o requirements-dev.txt

# The image needs quantdesk-core at its pinned commit as a named build context.
image:
	test "$$(git -C $(CORE_DIR) rev-parse HEAD)" = "$$(cat core.pin)"
	docker build --build-context core=$(CORE_DIR) -t $(IMAGE) .

image-check: image
	scripts/check_image.sh $(IMAGE)
